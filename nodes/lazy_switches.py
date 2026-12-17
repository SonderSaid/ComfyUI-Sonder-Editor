"""Lazy Sonder switch nodes using ComfyUI's V3 schema."""

from __future__ import annotations

import numbers
import os
import time
from typing import Any

try:
    from comfy_api.v0_0_2 import io
except ImportError as exc:  # pragma: no cover - depends on installed ComfyUI version
    # Only a missing versioned API falls back; an unrelated broken import inside
    # ComfyUI must surface instead of being masked by the fallback.
    if exc.name not in {"comfy_api.v0_0_2", "comfy_api.latest", "comfy_api"}:
        raise
    from comfy_api.latest import io

from .cache_policy import LAZY_REQUESTS, keys_literal_types

# Each router's ``requested_lazy_inputs`` is the one rule for which lazy inputs it
# asks for: ``check_lazy_status`` calls it when the scheduler asks, and the cache
# pipeline calls it with values it knows before cache keys exist, to tell which
# branch stock ComfyUI will certainly run (``SONDER_CACHE_LAZY``). Two properties
# keep the two answers equal: it returns only names in ``connected``, and it
# decides each lazy input from ``deciding`` alone, never from another lazy input.


def _clamp_int(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


def _validate_count(name: str, value: int, lo: int, hi: int) -> bool | str:
    if value < lo or value > hi:
        return f"Error: {name} must be between {lo} and {hi}, got {value}."
    return True


def _fingerprint_value(value: Any) -> Any:
    return "__linked_input__" if value is None else value


def _literal_types(values: dict) -> tuple[tuple[str, str], ...]:
    """The Python type of every literal input, by input path, sorted.

    A router passes a literal on as it came, but ComfyUI keys ``24`` and
    ``24.0``, and ``True`` and ``1``, alike. The cache pipeline substitutes the
    Editor's and the bridges' literals into a router's wildcard inputs, so a
    router's fingerprint must tell them apart, or a branch rewired from an INT
    to an equal FLOAT would replay the INT. Linked inputs reach a fingerprint
    as None and are left out; nested inputs (an Autogrow's) get dotted paths.
    """
    found: list[tuple[str, str]] = []

    def walk(path: str, value: Any) -> None:
        if isinstance(value, dict):
            for name, inner in value.items():
                walk(f"{path}.{name}" if path else str(name), inner)
        elif value is not None:
            kind = type(value)
            found.append((path, f"{kind.__module__}.{kind.__qualname__}"))

    walk("", values)
    return tuple(sorted(found))


_DEFAULT_MAX_BRANCHES = int(os.environ.get("SONDER_LAZY_MAX_BRANCHES", "32"))
_DEFAULT_MAX_LANES = int(os.environ.get("SONDER_LAZY_MAX_LANES", "8"))

MAX_BRANCHES = _clamp_int(_DEFAULT_MAX_BRANCHES, 2, 100)
MAX_LANES = _clamp_int(_DEFAULT_MAX_LANES, 1, 32)

CATEGORY = "Sonder/Logic"
PACK_PREFIX = "SONDER"


def _lane_label(lane_idx: int) -> str:
    if 0 <= lane_idx < 26:
        return chr(ord("A") + lane_idx)
    return f"L{lane_idx + 1}"


class _LazySelectionMixin:
    @classmethod
    def _selected_index(cls, *, select: int) -> int:
        return int(select)

    @classmethod
    def _validate_index_max(cls, idx: int, max_exclusive: int) -> bool | str:
        if idx < 0:
            return "Error: Selected index must be >= 0."
        if idx >= max_exclusive:
            return f"Error: Selected index {idx} must be < {max_exclusive}."
        return True

    @classmethod
    def _selection_fingerprint(cls, *, select: int | None) -> tuple[Any, ...]:
        if select is not None:
            return ("resolved", cls._selected_index(select=int(select)))
        return ("linked", _fingerprint_value(select))


class SonderLazySwitch(io.ComfyNode, _LazySelectionMixin):
    """Universal lazy switch with autogrowing generic inputs."""

    _AUTOGROW_ID = "branches"
    _PREFIX = "item"

    @classmethod
    def define_schema(cls) -> io.Schema:
        template = io.MatchType.Template(f"{PACK_PREFIX}_lazy_switch_any")
        autogrow_template = io.Autogrow.TemplatePrefix(
            input=io.MatchType.Input(
                cls._PREFIX,
                template=template,
                optional=True,
                lazy=True,
                tooltip="Lazy branch input. Only the selected branch is evaluated.",
            ),
            prefix=cls._PREFIX,
            min=2,
            max=MAX_BRANCHES,
        )

        return io.Schema(
            node_id="SonderLazySwitch",
            display_name="Sonder Switch",
            category=CATEGORY,
            description=(
                "Routes any one data type across all branches and only "
                "evaluates the selected branch."
            ),
            inputs=[
                io.Int.Input(
                    "select",
                    default=0,
                    min=0,
                    max=MAX_BRANCHES - 1,
                    step=1,
                    display_mode=io.NumberDisplay.number,
                    tooltip="Zero-based selected branch index.",
                ),
                io.Autogrow.Input(
                    cls._AUTOGROW_ID,
                    template=autogrow_template,
                    tooltip="Autogrowing branch inputs. All branches must resolve to the same type.",
                ),
            ],
            outputs=[
                io.MatchType.Output(template=template, display_name="item"),
            ],
        )

    @classmethod
    def _branch_key(cls, idx: int) -> str:
        return f"{cls._PREFIX}{idx}"

    @classmethod
    def _flat_key(cls, inner: str) -> str:
        return f"{cls._AUTOGROW_ID}.{inner}"

    @classmethod
    @keys_literal_types
    def fingerprint_inputs(cls, select: int | None = None, **kwargs):
        return (
            "sonder_lazy_switch",
            *cls._selection_fingerprint(select=select),
            MAX_BRANCHES,
            _literal_types({"select": select, **kwargs}),
        )

    SONDER_CACHE_LAZY = LAZY_REQUESTS(method="requested_lazy_inputs", deciding=("select",))

    @classmethod
    def requested_lazy_inputs(cls, deciding: dict, connected: frozenset) -> list[str]:
        """The selected branch's input, when it is still unevaluated (``connected``)."""
        idx = cls._selected_index(select=deciding["select"])
        if cls._validate_index_max(idx, MAX_BRANCHES) is not True:
            return []
        key = cls._flat_key(cls._branch_key(idx))
        return [key] if key in connected else []

    @classmethod
    def check_lazy_status(cls, select: int, branches: io.Autogrow.Type, **kwargs) -> list[str]:
        # The rule works on flat prompt names (``branches.itemN``); the request is
        # made under the name the executor supplied for that branch.
        request_name: dict[str, str] = {}
        if isinstance(branches, dict):
            for branch_key, entry in branches.items():
                # Native Autogrow wraps hook values with their original input key.
                # Unwrap only this metadata pair; execute receives the payload itself.
                if isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[1], str):
                    if entry[0] is None:
                        request_name[cls._flat_key(branch_key)] = entry[1]
                # Retain bare-None hook compatibility while that shape is supported;
                # this does not repair eager scheduling in older ComfyUI cores.
                elif entry is None:
                    request_name[cls._flat_key(branch_key)] = cls._flat_key(branch_key)
        names = cls.requested_lazy_inputs({"select": select}, frozenset(request_name))
        return [request_name[name] for name in names]

    @classmethod
    def validate_inputs(
        cls,
        select: int | None = 0,
        branches: io.Autogrow.Type | None = None,
        **kwargs,
    ) -> bool | str:
        if select is None:
            # 'select' is driven by a link (e.g. Sonder Selector); its value is
            # not resolved at prompt-validation time on newer ComfyUI, which
            # passes None. Defer index validation to check_lazy_status/execute.
            return True
        idx = cls._selected_index(select=select)
        idx_ok = cls._validate_index_max(idx, MAX_BRANCHES)
        if idx_ok is not True:
            return idx_ok

        branch_key = cls._branch_key(idx)
        if not isinstance(branches, dict) or branch_key not in branches:
            return f"Error: Selected branch '{branch_key}' is not connected."
        return True

    @classmethod
    def execute(cls, select: int, branches: io.Autogrow.Type, **kwargs) -> io.NodeOutput:
        idx = cls._selected_index(select=select)
        branch_key = cls._branch_key(idx)
        if not isinstance(branches, dict) or branch_key not in branches:
            raise ValueError(f"Selected branch '{branch_key}' is missing or not connected.")

        value = branches[branch_key]
        if value is None:
            raise ValueError(
                f"Selected branch '{branch_key}' is not available (None). "
                f"Lazy evaluation may not have requested '{cls._flat_key(branch_key)}'."
            )
        return io.NodeOutput(value)


class SonderLazyCluster(io.ComfyNode, _LazySelectionMixin):
    """Universal multi-lane lazy cluster with a shared selected branch."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        lane_templates = [
            io.MatchType.Template(f"{PACK_PREFIX}_cluster_lane_{lane_idx}")
            for lane_idx in range(MAX_LANES)
        ]

        branch_inputs: list[io.Input] = []
        for branch_idx in range(MAX_BRANCHES):
            for lane_idx, template in enumerate(lane_templates):
                branch_inputs.append(
                    io.MatchType.Input(
                        cls._input_name(branch_idx, lane_idx),
                        template=template,
                        optional=True,
                        lazy=True,
                        tooltip=(
                            f"Generic branch input for branch {branch_idx}, lane {lane_idx}. "
                            "Only the selected branch is evaluated."
                        ),
                    )
                )

        return io.Schema(
            node_id="SonderLazyCluster",
            display_name="Sonder Cluster",
            category=CATEGORY,
            description=(
                "Routes a shared selected branch across multiple lanes. "
                "Each lane can carry any type, but all branches within a lane "
                "must match that lane's type."
            ),
            inputs=[
                io.Int.Input(
                    "select",
                    default=0,
                    min=0,
                    max=MAX_BRANCHES - 1,
                    step=1,
                    display_mode=io.NumberDisplay.number,
                    tooltip="Zero-based selected branch index.",
                ),
                io.Int.Input(
                    "branches",
                    default=2,
                    min=2,
                    max=MAX_BRANCHES,
                    step=1,
                    display_mode=io.NumberDisplay.number,
                    tooltip="Number of visible branches in the cluster.",
                ),
                io.Int.Input(
                    "lanes",
                    default=2,
                    min=1,
                    max=MAX_LANES,
                    step=1,
                    display_mode=io.NumberDisplay.number,
                    tooltip="Number of visible lanes in the cluster.",
                ),
                *branch_inputs,
            ],
            outputs=[
                io.MatchType.Output(
                    template=template,
                    display_name=cls._output_name(lane_idx),
                )
                for lane_idx, template in enumerate(lane_templates)
            ],
        )

    @classmethod
    def _input_name(cls, branch_idx: int, lane_idx: int) -> str:
        return f"b{branch_idx}_l{lane_idx}"

    @classmethod
    def _output_name(cls, lane_idx: int) -> str:
        return _lane_label(lane_idx)

    @classmethod
    def _validate_cluster_state(cls, idx: int, branches: int, lanes: int) -> bool | str:
        branches_ok = _validate_count("branches", int(branches), 2, MAX_BRANCHES)
        if branches_ok is not True:
            return branches_ok
        lanes_ok = _validate_count("lanes", int(lanes), 1, MAX_LANES)
        if lanes_ok is not True:
            return lanes_ok
        idx_ok = cls._validate_index_max(idx, int(branches))
        if idx_ok is not True:
            return f"Error: Selected index {idx} is outside active branches ({branches})."
        return True

    @classmethod
    @keys_literal_types
    def fingerprint_inputs(cls, select: int | None = None, branches: int = 2, lanes: int = 2, **kwargs):
        return (
            "sonder_lazy_cluster",
            *cls._selection_fingerprint(select=select),
            int(branches),
            int(lanes),
            MAX_BRANCHES,
            MAX_LANES,
            _literal_types({"select": select, **kwargs}),
        )

    SONDER_CACHE_LAZY = LAZY_REQUESTS(method="requested_lazy_inputs", deciding=("select", "branches", "lanes"))

    @classmethod
    def requested_lazy_inputs(cls, deciding: dict, connected: frozenset) -> list[str]:
        """The selected branch's unevaluated lanes, when the cluster's state is valid."""
        idx = cls._selected_index(select=deciding["select"])
        lanes = int(deciding["lanes"])
        state_ok = cls._validate_cluster_state(idx, int(deciding["branches"]), lanes)
        if state_ok is not True:
            return []
        return [key for lane_idx in range(lanes) if (key := cls._input_name(idx, lane_idx)) in connected]

    @classmethod
    def check_lazy_status(cls, select: int, branches: int, lanes: int, **kwargs) -> list[str]:
        connected = frozenset(key for key, value in kwargs.items() if value is None)
        return cls.requested_lazy_inputs({"select": select, "branches": branches, "lanes": lanes}, connected)

    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        select_raw = kwargs.get("select", 0)
        branches_raw = kwargs.get("branches", 2)
        lanes_raw = kwargs.get("lanes", 2)
        if select_raw is None or branches_raw is None or lanes_raw is None:
            # One or more control inputs (select/branches/lanes) are driven by a
            # link and unresolved at prompt-validation time on newer ComfyUI,
            # which passes None. Defer validation to check_lazy_status/execute.
            return True
        select = int(select_raw)
        branches = int(branches_raw)
        lanes = int(lanes_raw)

        idx = cls._selected_index(select=select)
        state_ok = cls._validate_cluster_state(idx, branches, lanes)
        if state_ok is not True:
            return state_ok

        for lane_idx in range(lanes):
            key = cls._input_name(idx, lane_idx)
            if key not in kwargs:
                return f"Error: Selected branch {idx} is missing active lane {lane_idx} ('{key}')."
        return True

    @classmethod
    def execute(cls, select: int, branches: int, lanes: int, **kwargs) -> io.NodeOutput:
        idx = cls._selected_index(select=select)
        state_ok = cls._validate_cluster_state(idx, int(branches), int(lanes))
        if state_ok is not True:
            raise ValueError(state_ok)

        outputs: list[Any] = []
        for lane_idx in range(int(lanes)):
            key = cls._input_name(idx, lane_idx)
            if key not in kwargs:
                raise ValueError(f"Selected branch {idx} is missing active lane {lane_idx} ('{key}').")

            value = kwargs[key]
            if value is None:
                raise ValueError(f"Selected branch {idx} lane {lane_idx} ('{key}') is not available (None).")
            outputs.append(value)

        outputs.extend([None] * (MAX_LANES - int(lanes)))
        return io.NodeOutput(*outputs)


MAX_GATE_LANES = 16
_UNWIRED = object()


def _gate_open(condition: Any = _UNWIRED) -> bool:
    """Whether a Gate lane passes its value.

    Unwired, None, False and a zero number close the lane, including a numpy
    or tensor scalar. Anything else opens it: strings, containers and
    multi-element tensors are presence, so bool() never touches them.
    """
    if condition is _UNWIRED or condition is None:
        return False
    if getattr(condition, "ndim", None) == 0 and callable(getattr(condition, "item", None)):
        condition = condition.item()
    if isinstance(condition, bool):
        return condition
    if isinstance(condition, numbers.Number):
        return condition != 0
    return True


class SonderGate(io.ComfyNode):
    """Per-lane lazy gate: an open lane evaluates and passes its value, a closed one emits nothing."""

    SONDER_CACHE_LAZY = LAZY_REQUESTS(method="requested_lazy_inputs",
                                      deciding=tuple(f"when_{_lane_label(i)}" for i in range(MAX_GATE_LANES)))

    @classmethod
    def define_schema(cls) -> io.Schema:
        lane_templates = [
            io.MatchType.Template(f"{PACK_PREFIX}_gate_lane_{lane_idx}")
            for lane_idx in range(MAX_GATE_LANES)
        ]
        lane_inputs: list[io.Input] = []
        for lane_idx, template in enumerate(lane_templates):
            lane_inputs.append(
                io.AnyType.Input(
                    cls._when_name(lane_idx),
                    optional=True,
                    tooltip=(
                        "Lane condition. Unwired, None, false or a zero number closes the lane; anything else, "
                        "including any string or image, opens it. "
                        "Wire the source (a Reference Bridge slot set to 'nothing', or has_reference), "
                        "never the chain feeding 'value' — that would run the chain first."
                    ),
                )
            )
            lane_inputs.append(
                io.MatchType.Input(
                    cls._value_name(lane_idx),
                    template=template,
                    optional=True,
                    lazy=True,
                    tooltip="Evaluated only while this lane is open. Everything feeding it is skipped when closed.",
                )
            )

        return io.Schema(
            node_id="SonderGate",
            display_name="Sonder Gate",
            category=CATEGORY,
            description=(
                "Per-lane lazy gate. An open lane evaluates its value and passes it on; a closed lane "
                "skips everything feeding its value and emits nothing, so an optional input ignores it. "
                "Place the gate directly in front of the optional input: nodes after it still run, and "
                "fail if they need a value. Pair with Reference Bridge unused_slots = 'nothing'. Lanes "
                "share one node, so a list-valued or blocked lane affects them all; use one gate per "
                "consumer when lanes come from unrelated sources."
            ),
            inputs=lane_inputs,
            outputs=[
                io.MatchType.Output(template=template, display_name=_lane_label(lane_idx))
                for lane_idx, template in enumerate(lane_templates)
            ],
        )

    @classmethod
    def _when_name(cls, lane_idx: int) -> str:
        return f"when_{_lane_label(lane_idx)}"

    @classmethod
    def _value_name(cls, lane_idx: int) -> str:
        return f"value_{_lane_label(lane_idx)}"

    @classmethod
    def _lane_open(cls, lane_idx: int, kwargs: dict[str, Any]) -> bool:
        return _gate_open(kwargs.get(cls._when_name(lane_idx), _UNWIRED))

    @classmethod
    @keys_literal_types
    def fingerprint_inputs(cls, **kwargs):
        # The lane values are ComfyUI's to key; this adds each literal's type (24 is not 24.0).
        return ("sonder_gate", _literal_types(kwargs))

    @classmethod
    def requested_lazy_inputs(cls, deciding: dict, connected: frozenset) -> list[str]:
        """Each unevaluated value whose own lane is open. An absent ``when`` is unwired."""
        return [key for lane_idx in range(MAX_GATE_LANES)
                if (key := cls._value_name(lane_idx)) in connected and cls._lane_open(lane_idx, deciding)]

    @classmethod
    def check_lazy_status(cls, **kwargs) -> list[str]:
        # 'when' is non-lazy, so it is already evaluated here: its None is a real
        # None. A connected lazy value that has not run yet arrives as None.
        whens = {cls._when_name(lane_idx) for lane_idx in range(MAX_GATE_LANES)}
        deciding = {key: value for key, value in kwargs.items() if key in whens}
        connected = frozenset(key for key, value in kwargs.items() if value is None and key not in whens)
        return cls.requested_lazy_inputs(deciding, connected)

    @classmethod
    def execute(cls, **kwargs) -> io.NodeOutput:
        return io.NodeOutput(*(
            kwargs.get(cls._value_name(lane_idx)) if cls._lane_open(lane_idx, kwargs) else None
            for lane_idx in range(MAX_GATE_LANES)
        ))


class SonderLazyDebugSleep(io.ComfyNode):
    """Sleeps for N seconds then passes the value through."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        template = io.MatchType.Template(f"{PACK_PREFIX}_debug_sleep")
        return io.Schema(
            node_id="SonderLazyDebugSleep",
            display_name="Sonder Lazy Debug Sleep",
            category=f"{CATEGORY}/tests",
            description="Sleeps for N seconds then returns the input value. Useful to test lazy skipping.",
            is_dev_only=True,
            inputs=[
                io.Float.Input(
                    "seconds",
                    default=1.0,
                    min=0.0,
                    max=60.0,
                    step=0.1,
                    tooltip="Sleep duration in seconds.",
                ),
                io.MatchType.Input(
                    "value",
                    template=template,
                    tooltip="Value to pass through after sleeping.",
                ),
            ],
            outputs=[
                io.MatchType.Output(template=template, display_name="value"),
            ],
        )

    @classmethod
    def execute(cls, seconds: float, value: Any) -> io.NodeOutput:
        print(f"[SonderLazyDebugSleep] sleeping {float(seconds):.2f}s")
        time.sleep(float(seconds))
        return io.NodeOutput(value)


LAZY_NODE_CLASS_MAPPINGS = {
    "SonderLazySwitch": SonderLazySwitch,
    "SonderLazyCluster": SonderLazyCluster,
    "SonderGate": SonderGate,
    "SonderLazyDebugSleep": SonderLazyDebugSleep,
}

LAZY_NODE_DISPLAY_NAME_MAPPINGS = {
    "SonderLazySwitch": "Sonder Switch",
    "SonderLazyCluster": "Sonder Cluster",
    "SonderGate": "Sonder Gate",
    "SonderLazyDebugSleep": "Sonder Lazy Debug Sleep",
}
