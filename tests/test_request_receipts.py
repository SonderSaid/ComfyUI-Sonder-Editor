"""The request receipt store (Rollback Phase 4a): a lost reply keeps its Undo step."""

from __future__ import annotations

import json
import threading

import pytest

from server.request_receipts import (
    COMMITTED, FAILED, PENDING, REFUSED, RUNNING, TOMBSTONED, UNKNOWN,
    RequestReceiptStore,
)

RID = "1b4e28ba-2fa1-41d2-883f-0016d3cca427"
RID2 = "6fa459ea-ee8a-4ca4-894e-db77e160355e"
PROJECT = "proj"
SCENE = "scene-a"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _store(**kwargs):
    clock = Clock()
    return RequestReceiptStore(clock=clock, **kwargs), clock


def _rid(index: int) -> str:
    return f"00000000-0000-4000-8000-{index:012d}"


# -- transitions -------------------------------------------------------------------

def test_begin_start_commit_and_query_answer_the_stored_reply():
    store, _ = _store()
    assert store.begin(RID, PROJECT, SCENE)
    assert store.query(RID, PROJECT, SCENE) == {"status": PENDING}
    assert store.start(RID)
    assert store.status(RID) == RUNNING
    assert store.query(RID, PROJECT, SCENE) == {"status": PENDING}
    certificate = {"schema": 1, "scene_id": SCENE}
    assert store.finish_committed(RID, b'{"scene": {}}', version="v2",
                                  certificate=certificate) == COMMITTED
    answer = store.query(RID, PROJECT, SCENE)
    assert answer == {"status": COMMITTED, "body": b'{"scene": {}}',
                      "committed_version": "v2", "certificate": certificate}
    # A copy: the asker cannot change the record.
    answer["certificate"]["scene_id"] = "other"
    assert store.query(RID, PROJECT, SCENE)["certificate"]["scene_id"] == SCENE


def test_a_refusal_keeps_its_status_and_body():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    body = {"error": "Clip not found", "code": "item_not_found"}
    assert store.finish_refused(RID, 404, body) == REFUSED
    assert store.query(RID, PROJECT, SCENE) == {
        "status": REFUSED, "answer_status": 404, "answer": body}


def test_a_refusal_is_stored_as_its_own_copy():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    body = {"error": "Clip not found", "details": {"ids": ["a"]}}
    store.finish_refused(RID, 404, body)
    body["details"]["ids"].append("b")  # the handler's payload changes afterwards
    assert store.query(RID, PROJECT, SCENE)["answer"] == {
        "error": "Clip not found", "details": {"ids": ["a"]}}


def test_a_failure_answers_failed():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    assert store.finish_failed(RID) == FAILED
    assert store.query(RID, PROJECT, SCENE) == {"status": FAILED}


@pytest.mark.parametrize("second", ["committed", "refused", "failed"])
@pytest.mark.parametrize("first", ["committed", "refused", "failed"])
def test_a_second_finish_is_ignored(first, second):
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    finishers = {
        "committed": lambda: store.finish_committed(RID, b"{}", version="v"),
        "refused": lambda: store.finish_refused(RID, 409, {"code": "x"}),
        "failed": lambda: store.finish_failed(RID),
    }
    assert finishers[first]()
    assert finishers[second]() == ""
    assert store.status(RID) == {"committed": COMMITTED, "refused": REFUSED,
                                 "failed": FAILED}[first]


def test_a_finish_also_moves_a_pending_entry():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    assert store.finish_committed(RID, b"{}", version="v") == COMMITTED


def test_abandon_fails_only_a_pending_entry():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    assert store.abandon(RID)
    assert store.status(RID) == FAILED
    assert not store.start(RID), "a worker that comes late applies nothing"

    store.begin(RID2, PROJECT, SCENE)
    store.start(RID2)
    assert not store.abandon(RID2), "a running worker finishes its own receipt"
    assert store.status(RID2) == RUNNING
    store.finish_committed(RID2, b"{}", version="v")
    assert not store.abandon(RID2)
    assert store.status(RID2) == COMMITTED


def test_start_moves_only_a_pending_entry():
    store, _ = _store()
    assert not store.start(RID), "an id never begun"
    store.begin(RID, PROJECT, SCENE)
    assert store.start(RID)
    assert not store.start(RID), "already running"


def test_a_duplicate_begin_is_refused_and_changes_nothing():
    store, _ = _store()
    assert store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    assert not store.begin(RID, PROJECT, SCENE)
    assert store.status(RID) == RUNNING


def test_an_empty_id_is_never_begun():
    store, _ = _store()
    assert not store.begin("", PROJECT, SCENE)


# -- tombstones and the asker -------------------------------------------------------

def test_an_unseen_id_is_tombstoned_and_a_late_copy_is_refused():
    store, _ = _store()
    assert store.query(RID, PROJECT, SCENE) == {"status": UNKNOWN}
    assert store.status(RID) == TOMBSTONED
    assert store.query(RID, PROJECT, SCENE) == {"status": UNKNOWN}, "idempotent"
    assert not store.begin(RID, PROJECT, SCENE)


def test_a_mismatched_query_answers_unknown_and_leaves_the_entry_alone():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    assert store.query(RID, PROJECT, "scene-b") == {"status": UNKNOWN}
    assert store.query(RID, "other", SCENE, abandon=True) == {"status": UNKNOWN}
    assert store.status(RID) == PENDING
    assert store.start(RID)


def test_query_with_abandon_fails_only_a_pending_entry():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    assert store.query(RID, PROJECT, SCENE, abandon=True) == {"status": FAILED}
    assert not store.start(RID)

    store.begin(RID2, PROJECT, SCENE)
    store.start(RID2)
    assert store.query(RID2, PROJECT, SCENE, abandon=True) == {"status": PENDING}
    assert store.status(RID2) == RUNNING


# -- limits ------------------------------------------------------------------------

def test_finished_entries_expire_by_ttl_and_open_ones_never_do():
    store, clock = _store(ttl_seconds=10)
    store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    store.finish_committed(RID, b"{}", version="v")
    store.begin(RID2, PROJECT, SCENE)
    clock.now += 11
    store.query(_rid(1), PROJECT, SCENE)  # any call prunes
    assert store.status(RID) == ""
    assert store.status(RID2) == PENDING
    assert store.stored_bytes() == 0


def test_tombstones_expire_by_ttl():
    store, clock = _store(ttl_seconds=10)
    store.query(RID, PROJECT, SCENE)
    clock.now += 5
    assert store.status(RID) == TOMBSTONED
    clock.now += 6
    store.query(_rid(1), PROJECT, SCENE)
    assert store.status(RID) == ""


def test_count_eviction_takes_the_oldest_finished_and_keeps_open_entries():
    store, clock = _store(max_finished=2)
    store.begin(RID, PROJECT, SCENE)  # stays pending throughout
    for index in range(1, 4):
        clock.now += 1
        store.begin(_rid(index), PROJECT, SCENE)
        store.start(_rid(index))
        store.finish_committed(_rid(index), b"{}", version=f"v{index}")
    assert store.status(_rid(1)) == TOMBSTONED, "evicted ids stay known"
    assert store.query(_rid(1), PROJECT, SCENE) == {"status": UNKNOWN}
    assert not store.begin(_rid(1), PROJECT, SCENE)
    assert store.status(_rid(2)) == COMMITTED
    assert store.status(_rid(3)) == COMMITTED
    assert store.status(RID) == PENDING


def test_byte_eviction_takes_the_oldest_finished():
    store, _ = _store(max_bytes=10)
    for index in range(1, 4):
        store.begin(_rid(index), PROJECT, SCENE)
        store.start(_rid(index))
        store.finish_committed(_rid(index), b"x" * 4, version="v")
    assert store.status(_rid(1)) == TOMBSTONED
    assert store.status(_rid(2)) == COMMITTED
    assert store.status(_rid(3)) == COMMITTED
    assert store.stored_bytes() == 8


def test_tombstones_are_not_evicted_by_count_or_bytes():
    store, _ = _store(max_finished=1, max_bytes=4)
    store.query(RID, PROJECT, SCENE)
    for index in range(1, 6):
        store.begin(_rid(index), PROJECT, SCENE)
        store.start(_rid(index))
        store.finish_committed(_rid(index), b"xxxx", version="v")
    assert store.status(RID) == TOMBSTONED


def test_the_tombstone_cap_drops_the_oldest_and_expiry_prunes_from_the_front():
    store, clock = _store(max_tombstones=3, ttl_seconds=10)
    for index in range(1, 5):
        clock.now += 1
        store.query(_rid(index), PROJECT, SCENE)
    assert store.status(_rid(1)) == "", "past the cap, the oldest is forgotten"
    assert [store.status(_rid(i)) for i in (2, 3, 4)] == [TOMBSTONED] * 3
    clock.now += 8.5  # _rid(2) was tombstoned 10.5 s ago, _rid(3) 9.5 s ago
    store.query(_rid(4), PROJECT, SCENE)
    assert store.status(_rid(2)) == ""
    assert store.status(_rid(3)) == TOMBSTONED


def test_a_reply_over_the_whole_budget_is_recorded_failed():
    store, _ = _store(max_bytes=8)
    store.begin(RID, PROJECT, SCENE)
    store.start(RID)
    assert store.finish_committed(RID, b"x" * 9, version="v") == FAILED
    assert store.query(RID, PROJECT, SCENE) == {"status": FAILED}
    assert store.stored_bytes() == 0


def test_a_refusal_counts_its_body_toward_the_budget():
    store, _ = _store()
    store.begin(RID, PROJECT, SCENE)
    body = {"error": "x" * 100}
    store.finish_refused(RID, 400, body)
    assert store.stored_bytes() == len(json.dumps(body))


# -- the two pairs that really race --------------------------------------------------

def test_abandon_against_start_settles_exactly_one_side():
    store, _ = _store()
    for index in range(200):
        rid = _rid(index)
        store.begin(rid, PROJECT, SCENE)
        barrier = threading.Barrier(2)
        results = {}

        def abandon():
            barrier.wait()
            results["abandoned"] = store.abandon(rid)

        def start():
            barrier.wait()
            results["started"] = store.start(rid)

        threads = [threading.Thread(target=abandon), threading.Thread(target=start)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert results["abandoned"] != results["started"]
        assert store.status(rid) == (FAILED if results["abandoned"] else RUNNING)


def test_query_against_finish_sees_open_or_the_whole_record():
    store, _ = _store()
    for index in range(200):
        rid = _rid(index)
        store.begin(rid, PROJECT, SCENE)
        store.start(rid)
        barrier = threading.Barrier(2)
        results = {}

        def query():
            barrier.wait()
            results["answer"] = store.query(rid, PROJECT, SCENE)

        def finish():
            barrier.wait()
            store.finish_committed(rid, b'{"ok": true}', version="v9",
                                   certificate={"schema": 1})

        threads = [threading.Thread(target=query), threading.Thread(target=finish)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        answer = results["answer"]
        assert answer in ({"status": PENDING},
                          {"status": COMMITTED, "body": b'{"ok": true}',
                           "committed_version": "v9", "certificate": {"schema": 1}})
