"""What a partial run keeps: earlier cache entries of nodes it does not run (cache gaps Phase 2, D3).

ComfyUI keeps an outputs-cache entry only while a key of a live prompt equals
it. A partial run submits the whole graph, so a node after the Sonder Editor
that the run does not reach is keyed with the Editor's raw link (its NaN), and
the entry its last prepared run stored is released. The next full run then
recomputes it, though nothing it depends on changed.

This module remembers, after a prepared run's keys settled, what each submitted
node was and the key it got; a later run on the same outputs cache asks which of
those keys it should keep alive (``select``). ``executor_hook`` keeps them
through the cache's own keep set and generation marks, never through a node id,
so no node ever reads or replays an entry under a key it was not given. An entry
is content-addressed: a node whose own stock key equals a kept key hits it, as
in stock ComfyUI.

A key is kept for a node only while the node and every node it depends on are
unchanged since that key was remembered (``class_type`` and ``inputs``, the
fields ComfyUI keys; ``_meta`` is not compared, since Sonder stamps the Editor's
on every run), and only while this run's stock keying gave the node no reusable
key of its own: a node keyed for real now (in the run, or not after the Editor)
has that key, and its remembered one is obsolete even when its own fields are
unchanged, since a timeline change reaches it only through the Editor's media
content. So retention keeps what the same graph without an Editor would keep,
and never holds a previous render while the next one runs (the Editor
re-render early release). A key that holds a NaN or an unhashable leaf is never
equal to another and is not remembered.

Derived and bounded: never read as a value, bound to the outputs cache object it
was taken from (a new cache after ComfyUI resets or frees it clears it), at most
``MAX_ENTRIES`` node and carrier ids, oldest dropped first. Expiry: goes when
ComfyUI keeps entries for nodes a prompt does not execute, or offers a hook to
retain them.
"""

from __future__ import annotations

import copy
import math
import threading
import weakref
from collections import OrderedDict
from typing import Any, Callable, Iterable, Mapping

MAX_ENTRIES = 4096

_LOCK = threading.Lock()
# node id -> (what the node was: {"class_type", "inputs"}, its remembered key or None)
_NODES: "OrderedDict[str, tuple[dict, Any]]" = OrderedDict()
# carrier id -> (its Editor's node id, its remembered key)
_CARRIERS: "OrderedDict[str, tuple[str, Any]]" = OrderedDict()
_BOUND: list = [None]  # a weak reference to the outputs cache the store belongs to


def _identity(node: Any) -> Any:
    """The fields of a submitted node that ComfyUI keys, or None for a node it cannot key."""
    if not isinstance(node, dict):
        return None
    return {"class_type": node.get("class_type"), "inputs": node.get("inputs")}


def _is_link(value: Any) -> bool:
    return (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
            and isinstance(value[1], (int, float)) and not isinstance(value[1], bool))


def reusable(key: Any, memo: dict | None = None) -> bool:
    """Whether ``key`` can ever equal a key built later: no NaN, no unhashable leaf.

    ComfyUI's ``to_hashable`` builds keys from frozensets of pairs and plain
    scalars, and puts an ``Unhashable`` (equal only to itself) where it cannot
    hash; ``IS_CHANGED`` NaN is the Editor's. Anything else is not reusable.

    A key holds the immediate signature of the node and of every ancestor, so
    the keys of one prompt repeat the same signatures (a chain's keys hold
    quadratically many). ``memo`` (one dict per call site and run) records each
    frozenset found reusable; an equal one is then answered by its cached hash
    and a C-level comparison instead of another walk. A frozenset holding a NaN
    never equals another, so it is never answered from the memo.
    """
    if key is None:
        return False
    memo = {} if memo is None else memo
    stack: list = [(key, False)]
    while stack:
        item, walked = stack.pop()
        if walked:
            memo[item] = True  # every item below it was reusable, or the walk returned
        elif isinstance(item, frozenset):
            if item not in memo:
                stack.append((item, True))
                stack.extend((child, False) for child in item)
        elif isinstance(item, tuple):
            stack.extend((child, False) for child in item)
        elif isinstance(item, float):
            if math.isnan(item):
                return False
        elif not isinstance(item, (int, str, bytes, type(None))):  # bool is an int
            return False
    return True


def _bind(cache: Any, clear_other: bool) -> bool:
    """Whether the store belongs to ``cache``; with ``clear_other`` it is cleared and rebound."""
    current = _BOUND[0]() if _BOUND[0] is not None else None
    if current is cache and cache is not None:
        return True
    if not clear_other:
        return False
    _NODES.clear()
    _CARRIERS.clear()
    try:
        _BOUND[0] = weakref.ref(cache)
    except TypeError:
        _BOUND[0] = None
        return False
    return True


def _unchanged(prompt: Mapping[str, Any]) -> set[str]:
    """The ids of ``prompt`` whose node and every ancestor are as remembered (the store's view)."""
    state: dict[str, bool] = {}
    for root in prompt:
        if root in state:
            continue
        # Iterative post-order: a long chain never meets the recursion limit.
        stack: list[tuple[str, bool]] = [(root, False)]
        while stack:
            node_id, expanded = stack.pop()
            if node_id in state and not expanded:
                continue
            node = prompt.get(node_id)
            remembered = _NODES.get(node_id)
            if not isinstance(node, dict) or remembered is None or remembered[0] != _identity(node):
                state[node_id] = False
                continue
            parents = [str(value[0]) for value in (node.get("inputs") or {}).values() if _is_link(value)]
            if not expanded:
                state.setdefault(node_id, True)  # provisional: a cycle cannot pass validation
                stack.append((node_id, True))
                stack.extend((parent, False) for parent in parents if parent not in state)
                continue
            state[node_id] = all(state.get(parent, False) for parent in parents)
    return {node_id for node_id, same in state.items() if same}


def select(cache: Any, prompt: Mapping[str, Any], held: Iterable[Any], resident: Any,
           current: Callable[[str], Any] = lambda node_id: None) -> list:
    """The remembered keys this run on ``cache`` keeps alive. Reads only; never raises on its own.

    A node's key is kept when its id is in ``prompt``, it and every node it
    depends on are unchanged since it was remembered, this run's stock keying
    gave the id no reusable key (``current``: a reusable key is the node's real
    key now, so the remembered one is obsolete; this is how a change that
    reaches a node only through the Editor's content releases its old entry),
    no id of this prompt already holds the key (``held``), and the entry is
    still in ``resident``. A carrier's key is kept when its Editor is in
    ``prompt`` and unchanged and the carrier id has no reusable key now.
    """
    with _LOCK:
        if not (_NODES or _CARRIERS) or not _bind(cache, clear_other=False):
            return []
        held = set(held)
        same = _unchanged(prompt)
        kept: list = []
        seen: set = set()
        memo: dict = {}

        def keep(key: Any) -> None:
            if key is None or key in held or key in seen or key not in resident:
                return
            seen.add(key)
            kept.append(key)

        for node_id in same:
            if not reusable(current(node_id), memo):
                keep(_NODES[node_id][1])
        for carrier_id, (editor_id, key) in _CARRIERS.items():
            if editor_id in same and not reusable(current(carrier_id), memo):
                keep(key)
        return kept


def remember(cache: Any, prompt: Mapping[str, Any], keys: Mapping[str, Any],
             carriers: Mapping[str, tuple[str, Any]]) -> None:
    """Record what a prepared run on ``cache`` submitted and the keys it got.

    ``keys`` maps each submitted id to its data key; ``carriers`` each carrier
    keyed this run to ``(Editor id, key)``. A key that is not ``reusable`` is
    not recorded; a node that is unchanged, with every ancestor, keeps the key
    remembered before (this run keyed it with the Editor's NaN, as a partial run
    does). A changed node forgets its key; a carrier whose Editor changed is dropped.
    """
    with _LOCK:
        if not _bind(cache, clear_other=True):
            return
        same = _unchanged(prompt)
        memo: dict = {}
        for node_id, node in prompt.items():
            identity = _identity(node)
            if identity is None:
                continue
            key = keys.get(node_id)
            previous = _NODES.get(node_id)
            if not reusable(key, memo):
                key = previous[1] if previous is not None and node_id in same else None
            stored = previous[0] if previous is not None and previous[0] == identity else copy.deepcopy(identity)
            _NODES[node_id] = (stored, key)
            _NODES.move_to_end(node_id)
        for carrier_id, (editor_id, key) in list(_CARRIERS.items()):
            if editor_id in prompt and editor_id not in same:
                del _CARRIERS[carrier_id]
        for carrier_id, (editor_id, key) in carriers.items():
            if reusable(key, memo):
                _CARRIERS[carrier_id] = (editor_id, key)
                _CARRIERS.move_to_end(carrier_id)
        while len(_NODES) + len(_CARRIERS) > MAX_ENTRIES:
            if _CARRIERS and len(_CARRIERS) >= len(_NODES):
                _CARRIERS.popitem(last=False)
            else:
                _NODES.popitem(last=False)


def worth_arming(cache: Any, prompt: Mapping[str, Any]) -> bool:
    """Cheap: whether a run on ``cache`` could keep anything (a remembered id is in ``prompt``)."""
    with _LOCK:
        if not (_NODES or _CARRIERS) or not _bind(cache, clear_other=False):
            return False
        return any(node_id in _NODES for node_id in prompt) or any(
            editor_id in prompt for editor_id, _key in _CARRIERS.values())


def size() -> tuple[int, int]:
    """``(node ids, carrier ids)`` remembered: tests and kits."""
    with _LOCK:
        return len(_NODES), len(_CARRIERS)


def reset_for_tests() -> None:
    with _LOCK:
        _NODES.clear()
        _CARRIERS.clear()
        _BOUND[0] = None
