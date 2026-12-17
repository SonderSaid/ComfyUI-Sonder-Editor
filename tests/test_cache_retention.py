"""What a partial run keeps (cache gaps Phase 2, ``server/cache_retention.py``), without ComfyUI.

Keys here are built the way ComfyUI's ``to_hashable`` builds them (frozensets of
pairs, plain scalars); the executor cases run the real caches.
"""

import gc
import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEST_PACKAGE = "sonder_cache_retention_test_pkg"


def _module(name):
    if TEST_PACKAGE not in sys.modules:
        package = types.ModuleType(TEST_PACKAGE)
        package.__path__ = [str(ROOT)]
        sys.modules[TEST_PACKAGE] = package
    return importlib.import_module(f"{TEST_PACKAGE}.{name}")


retention = _module("server.cache_retention")


class Cache:
    """Stands for an outputs cache object: identity and weak references only."""


class Unhashable:
    """ComfyUI's stand-in for a value it cannot hash: equal only to itself."""

    def __init__(self):
        self.value = float("nan")


@pytest.fixture(autouse=True)
def _clean():
    retention.reset_for_tests()
    yield
    retention.reset_for_tests()


def key(*parts):
    return frozenset(enumerate(parts))


def node(class_type, **inputs):
    return {"class_type": class_type, "inputs": inputs}


def graph(text="a cat", width=64):
    """Editor 1 -> encode 2 (text) -> sample 3; 4 loads an image on its own; 5 previews 3."""
    return {
        "1": {**node("SonderEditor", project="P"), "_meta": {"sonder_cutoff": {"id": "x", "p": 1}}},
        "2": node("Encode", text=["1", 4]),
        "3": node("Sample", cond=["2", 0], width=width),
        "4": node("LoadImage", image="cat.png"),
        "5": node("Preview", images=["3", 0]),
    }


KEYS = {"1": key("SonderEditor", float("nan")), "2": key("Encode", "a cat"), "3": key("Sample", 2, 64),
        "4": key("LoadImage", "cat.png"), "5": key("Preview", 3)}
CARRIER = "sonder-media:1:0"
CARRIER_KEY = key("SonderMediaCarrier", "sonder-media:v1:abc")


def remembered(cache, prompt=None, keys=None, carriers=None):
    retention.remember(cache, prompt or graph(), dict(KEYS if keys is None else keys),
                       {CARRIER: ("1", CARRIER_KEY)} if carriers is None else carriers)


def partial_keys():
    """A partial run: the consumers of the Editor are keyed with its NaN."""
    nan = key("SonderEditor", float("nan"))
    return {"1": nan, "2": key("Encode", nan), "3": key("Sample", nan), "4": KEYS["4"], "5": key("Preview", nan)}


RESIDENT = {*KEYS.values(), CARRIER_KEY}


def test_reusable_refuses_nan_and_unhashable_leaves_at_any_depth():
    assert retention.reusable(key("Encode", "a", 1, 2.5, True, None, b"x", key("inner", 3)))
    assert not retention.reusable(None)
    assert not retention.reusable(key("Editor", float("nan")))
    assert not retention.reusable(key("Encode", key("deep", key("deeper", float("nan")))))
    assert not retention.reusable(key("Encode", Unhashable()))
    assert not retention.reusable(key("Encode", object()))


def test_the_memo_answers_equal_signatures_and_never_a_nan():
    memo = {}
    clean = key(key("Encode", "a"), key("Sample", 2))
    assert retention.reusable(clean, memo) and key("Encode", "a") in memo
    # An equal, separately built key is answered from the memo; the answer is the same.
    assert retention.reusable(key(key("Encode", "a"), key("Sample", 2)), memo)
    nan_key = key(key("Encode", "a"), key("Editor", float("nan")))
    assert not retention.reusable(nan_key, memo) and not retention.reusable(nan_key, memo)
    assert not any(isinstance(item, frozenset) and key("Editor", float("nan")) == item for item in memo)
    assert not retention.reusable(key(key("Encode", "a"), key("Load", Unhashable())), memo)


def test_an_unchanged_graph_keeps_the_keys_it_does_not_hold():
    cache = Cache()
    remembered(cache)
    held = set(partial_keys().values())
    kept = retention.select(cache, graph(), held, RESIDENT)
    # The Editor's key holds a NaN and is never remembered; LoadImage holds its own key.
    assert set(kept) == {KEYS["2"], KEYS["3"], KEYS["5"], CARRIER_KEY}
    assert len(kept) == len(set(kept))


def test_meta_is_not_compared_and_the_editor_stamp_changes_every_run():
    cache = Cache()
    remembered(cache)
    prompt = graph()
    prompt["1"]["_meta"] = {"sonder_cutoff": {"id": "y", "p": 1}, "sonder_receipt": "r2"}
    assert CARRIER_KEY in retention.select(cache, prompt, (), RESIDENT)


def test_a_changed_node_and_everything_after_it_are_not_kept():
    cache = Cache()
    remembered(cache)
    kept = retention.select(cache, graph(width=96), (), RESIDENT)
    assert KEYS["3"] not in kept and KEYS["5"] not in kept
    assert {KEYS["2"], KEYS["4"], CARRIER_KEY} <= set(kept)


def test_a_changed_editor_drops_its_consumers_and_carriers():
    cache = Cache()
    remembered(cache)
    prompt = graph()
    prompt["1"]["inputs"]["project"] = "Q"
    kept = retention.select(cache, prompt, (), RESIDENT)
    assert kept == [KEYS["4"]]


def test_ids_absent_from_the_prompt_are_not_kept():
    cache = Cache()
    remembered(cache)
    prompt = {node_id: value for node_id, value in graph().items() if node_id not in {"3", "5"}}
    kept = retention.select(cache, prompt, (), RESIDENT)
    assert KEYS["3"] not in kept and KEYS["5"] not in kept and KEYS["2"] in kept


def test_a_link_to_a_missing_node_is_a_change():
    cache = Cache()
    remembered(cache)
    prompt = graph()
    prompt["3"]["inputs"]["cond"] = ["9", 0]
    assert KEYS["3"] not in retention.select(cache, prompt, (), RESIDENT)


def test_keys_not_resident_or_already_held_are_skipped():
    cache = Cache()
    remembered(cache)
    kept = retention.select(cache, graph(), {KEYS["2"]}, RESIDENT - {KEYS["3"]})
    assert KEYS["2"] not in kept and KEYS["3"] not in kept and KEYS["5"] in kept


def test_nan_keys_are_never_remembered():
    cache = Cache()
    remembered(cache, keys=partial_keys(), carriers={CARRIER: ("1", key("carrier", float("nan")))})
    assert retention.select(cache, graph(), (), RESIDENT | set(partial_keys().values())) == [KEYS["4"]]


def test_a_prepared_partial_run_keeps_what_it_keyed_with_the_nan():
    """A prepared run that keys an Editor consumer with the NaN (out of its scope) keeps the earlier key."""
    cache = Cache()
    remembered(cache)
    remembered(cache, keys=partial_keys(), carriers={})
    kept = retention.select(cache, graph(), set(partial_keys().values()), RESIDENT)
    assert set(kept) == {KEYS["2"], KEYS["3"], KEYS["5"], CARRIER_KEY}


def test_an_id_keyed_for_real_now_keeps_no_earlier_key():
    """A timeline change reaches the Editor's consumers only through its media content: their
    fields and the Editor's are unchanged, but stock keying gives them (and the carrier) new
    reusable keys. The earlier ones are obsolete and are not kept, so a re-render never runs
    with the previous render resident (the Editor re-render early release)."""
    cache = Cache()
    remembered(cache)
    new_carrier = key("SonderMediaCarrier", "sonder-media:v1:def")
    now = {"1": KEYS["1"], "2": KEYS["2"], "3": key("Sample", 9, 64), "4": KEYS["4"], "5": key("Preview", 9),
           CARRIER: new_carrier}
    kept = retention.select(cache, graph(), set(now.values()), RESIDENT, now.get)
    assert kept == []
    # The same graph in a partial run (the consumers keyed with the NaN, no carrier): kept.
    partial = partial_keys()
    kept = retention.select(cache, graph(), set(partial.values()), RESIDENT, partial.get)
    assert set(kept) == {KEYS["2"], KEYS["3"], KEYS["5"], CARRIER_KEY}


def test_a_nan_key_after_a_change_forgets_the_earlier_key():
    cache = Cache()
    remembered(cache)
    changed = graph(width=96)
    remembered(cache, prompt=changed, keys=partial_keys(), carriers={})
    # 3 changed: its old key is gone, and 5 (after it) is stale too, even with 3 changed back.
    kept = retention.select(cache, graph(), (), RESIDENT)
    assert KEYS["3"] not in kept and KEYS["5"] not in kept
    assert KEYS["2"] in kept


def test_a_carrier_whose_editor_changed_is_dropped_when_remembered():
    cache = Cache()
    remembered(cache)
    prompt = graph()
    prompt["1"]["inputs"]["project"] = "Q"
    remembered(cache, prompt=prompt, keys=partial_keys(), carriers={})
    assert CARRIER_KEY not in retention.select(cache, prompt, (), RESIDENT)
    assert retention.size()[1] == 0


def test_a_new_cache_object_clears_the_store():
    first, second = Cache(), Cache()
    remembered(first)
    assert retention.select(second, graph(), (), RESIDENT) == []
    assert retention.worth_arming(second, graph()) is False
    remembered(second, keys={"4": KEYS["4"]}, carriers={})
    assert retention.select(first, graph(), (), RESIDENT) == []
    assert retention.size() == (5, 0)


def test_a_freed_cache_object_unbinds_the_store():
    cache = Cache()
    remembered(cache)
    del cache
    gc.collect()
    other = Cache()
    assert retention.select(other, graph(), (), RESIDENT) == []


def test_worth_arming_only_when_a_remembered_id_is_in_the_prompt():
    cache = Cache()
    assert retention.worth_arming(cache, graph()) is False
    remembered(cache)
    assert retention.worth_arming(cache, graph()) is True
    assert retention.worth_arming(cache, {"90": node("Other")}) is False


def test_the_store_is_bounded_and_drops_the_oldest_first(monkeypatch):
    monkeypatch.setattr(retention, "MAX_ENTRIES", 10)
    cache = Cache()
    for index in range(8):
        prompt = {f"n{index}-{j}": node("Text", value=f"{index}-{j}") for j in range(3)}
        keys = {node_id: key("Text", node_id) for node_id in prompt}
        retention.remember(cache, prompt, keys, {})
    nodes, carriers = retention.size()
    assert nodes + carriers <= 10
    newest = {f"n7-{j}": node("Text", value=f"7-{j}") for j in range(3)}
    assert len(retention.select(cache, newest, (), {key("Text", node_id) for node_id in newest})) == 3
    oldest = {f"n0-{j}": node("Text", value=f"0-{j}") for j in range(3)}
    assert retention.select(cache, oldest, (), {key("Text", node_id) for node_id in oldest}) == []


def test_a_long_chain_never_meets_the_recursion_limit():
    cache = Cache()
    prompt = {"0": node("Start", value=0)}
    for index in range(1, 3000):
        prompt[str(index)] = node("Step", previous=[str(index - 1), 0])
    keys = {node_id: key("Step", node_id) for node_id in prompt}
    retention.remember(cache, prompt, keys, {})
    assert len(retention.select(cache, prompt, (), set(keys.values()))) == 3000


def test_remembered_nodes_are_copies():
    cache = Cache()
    prompt = graph()
    remembered(cache, prompt=prompt)
    prompt["3"]["inputs"]["width"] = 96  # the caller's dict changes after the run
    assert KEYS["3"] in retention.select(cache, graph(), (), RESIDENT)
