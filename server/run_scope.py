"""What a prompt can execute: the static upstream closure of its execution roots.

ComfyUI runs only the output nodes it queued (``outputs_to_execute``, which a
partial run narrows) and whatever they depend on. Sonder's helpers and its output
observer read that closure instead of the whole prompt.

The closure over-approximates: lazy inputs a run never requests are inside it. It
is only a safe bound while no node can add links at run time to nodes outside it,
so a prompt holding a node that sees the dynamic prompt or the execution list has
an unknown scope (None), with two exceptions: the expanders listed below, whose
expansions only clone their own contained body, and ComfyUI's own graph readers
(``GRAPH_READERS``), which read the dynamic prompt and never change it. Callers
treat None as the whole prompt.

Pure except ``_class_sees_runtime_graph``, which asks ComfyUI's node definitions
lazily, once per class, and only for classes the prompt uses.
"""

from __future__ import annotations

import inspect
import logging
from pathlib import Path
import threading
from typing import Any

from .prompt_graph import upstream_set

logger = logging.getLogger(__name__)

# Expansions that link only inside their own contained body (Guides Bridge loops).
CONTAINED_EXPANDERS = frozenset({"SonderGuidesBridgeEnd"})
_RUNTIME_GRAPH_HIDDEN = frozenset({"DYNPROMPT", "EXECUTION_LIST"})

# ComfyUI's own nodes that take the dynamic prompt only to read it (Generate Text
# looks up its upstream nodes; the API nodes find their price badge), checked by
# reading their code on ComfyUI 0.47.0 and 0.49.0 (Chat Input and the Kling 4.5
# nodes from 0.49.0 on). A listed id counts only while
# ``_reads_graph_only`` finds the class it names is still that kind of node: V3,
# not expandable, no execution list, and every class it is built from defined
# under ComfyUI's ``comfy_extras`` or ``comfy_api_nodes`` folders. Anything else
# keeps the scope unknown. tests/test_run_scope_reader.py checks each id on the
# ComfyUI under test and trips when a listed module gains a graph-editing call.
GRAPH_READERS = frozenset({
    "ByteDance2FirstLastFrameNode", "ByteDance2ReferenceNodeV2", "ByteDance2TextToVideoNode",
    "ChatInput",
    "Kling45ImageToVideoNode", "Kling45TextToVideoNode",
    "MeshyImageToReliefNode",
    "TextGenerate", "TextGenerateLTX2Prompt", "TextGenerateV2",
    "TripoPSeriesImageToModelNode", "TripoPSeriesMultiviewToModelNode", "TripoPSeriesTextToModelNode",
})
_READER_FOLDERS = ("comfy_extras", "comfy_api_nodes")

_LOCK = threading.Lock()
_EXPANDER_BY_CLASS: dict[str, bool] = {}


def _hidden_name(value: Any) -> str:
    """A hidden input's type name. V1 nodes write ``"DYNPROMPT"``; V3's ``INPUT_TYPES``
    writes a one-element tuple, ``("DYNPROMPT",)``; either may be a str Enum."""
    if isinstance(value, (tuple, list)):
        value = value[0] if value else ""
    return str(getattr(value, "value", value))


def _hidden_names(class_def: Any) -> set[str]:
    hidden = (class_def.INPUT_TYPES() or {}).get("hidden") or {}
    return {_hidden_name(value) for value in hidden.values()}


def _defined_under(path: str, folders: list[Path]) -> bool:
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError):
        return False
    return any(resolved.is_relative_to(folder) for folder in folders)


def _reads_graph_only(class_type: str, class_def: Any) -> bool:
    """Whether a listed id names one of ComfyUI's own graph readers, as it was checked.

    False, so the scope stays unknown, for anything not listed and anything that
    is listed but no longer passes: a class that is not V3, a schema that may
    expand, a hidden execution list, or a class in its MRO defined outside
    ComfyUI's ``comfy_extras`` and ``comfy_api_nodes`` folders (a custom node
    registered under a listed id, or subclassing one). ``object`` and the base
    classes in files under ComfyUI's ``comfy_api`` folder are skipped, found by
    file like the rest. The check catches mistakes, not intent: a class that
    fakes its ``__module__`` passes, as any custom node could patch Sonder
    itself. Any error answers False.
    """
    if class_type not in GRAPH_READERS:
        return False
    try:
        import nodes as comfy_nodes
        from comfy_api.latest import io
        if not (isinstance(class_def, type) and issubclass(class_def, io.ComfyNode)):
            return False
        if class_def.GET_SCHEMA().enable_expand:
            return False
        hidden = _hidden_names(class_def)
        if "EXECUTION_LIST" in hidden or "DYNPROMPT" not in hidden:
            return False
        root = Path(comfy_nodes.__file__).resolve().parent
        folders = [root / name for name in _READER_FOLDERS]
        bases = [root / "comfy_api"]
        for klass in class_def.__mro__:
            if klass is object:
                continue
            path = inspect.getfile(klass)
            if not (_defined_under(path, folders) or _defined_under(path, bases)):
                return False
        # The listed class itself must be one of ComfyUI's nodes, not one of its bases.
        return _defined_under(inspect.getfile(class_def), folders)
    except Exception:
        logger.debug("Graph reader check failed for %s", class_type, exc_info=True)
        return False


def _class_sees_runtime_graph(class_type: str) -> bool:
    with _LOCK:
        known = _EXPANDER_BY_CLASS.get(class_type)
    if known is not None:
        return known
    answer = False
    try:
        import nodes as comfy_nodes  # ComfyUI's module; absent in plain unit tests
        class_def = comfy_nodes.NODE_CLASS_MAPPINGS.get(class_type)
        if class_def is not None:
            answer = bool(_hidden_names(class_def) & _RUNTIME_GRAPH_HIDDEN)
            if answer and _reads_graph_only(class_type, class_def):
                answer = False
    except ImportError:
        answer = False
    except Exception:
        # A definition that cannot describe itself is treated as able to expand.
        logger.warning("Could not read node definition %s; its prompt's scope is unknown", class_type, exc_info=True)
        answer = True
    with _LOCK:
        _EXPANDER_BY_CLASS[class_type] = answer
    return answer


def compute(prompt: Any, roots: Any) -> frozenset | None:
    """The execution scope, or None when it cannot be bounded statically."""
    if not isinstance(prompt, dict) or roots is None:
        return None
    for node in prompt.values():
        class_type = str(node.get("class_type") or "") if isinstance(node, dict) else ""
        if class_type and class_type not in CONTAINED_EXPANDERS and _class_sees_runtime_graph(class_type):
            return None
    return frozenset(upstream_set(prompt, roots))


def for_prompt(prompt: Any) -> frozenset | None:
    """The execution scope of the prompt ComfyUI is running now, or None (unknown).

    Read through the prompt's open release record, so it needs no registration:
    any prompt, from any client, gets it. Unknown means the whole prompt.
    """
    from . import sdk_runs
    key = sdk_runs.trusted_key_for_prompt(prompt)
    return sdk_runs.execution_scope(key, compute) if key else None


def reset_for_tests(known: dict[str, bool] | None = None) -> None:
    with _LOCK:
        _EXPANDER_BY_CLASS.clear()
        _EXPANDER_BY_CLASS.update(known or {})
