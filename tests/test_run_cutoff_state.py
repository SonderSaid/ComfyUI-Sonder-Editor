"""Run Marks the Cutoff, Part 1.1: the facts, outcomes, submissions and bindings in
`sdk_runs`, the read gate (`run_cutoff`) and the page channel's message handling.

Plan: `Memories/plans/run-cutoff-phase1-2026-12.md`, Part 1.1 section 7.
"""

import ast
import asyncio
import re
import threading
import time as real_time
import types
import uuid
from pathlib import Path

import pytest

from server import cutoff_channel, run_cutoff, run_scope, write_request
from server import sdk_runs as runs

import run_pin_fakes

ROOT = Path(__file__).resolve().parents[1]
EDITOR = "5"
DIR = "d:\\projects\\p"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def pins(monkeypatch):
    """Since Part 2.3 a ready read waits for its run pin: a fake store and worker."""
    fakes = run_pin_fakes.install(monkeypatch)
    yield fakes
    fakes.stop()


@pytest.fixture
def clock(monkeypatch):
    runs.reset_for_tests()
    c = Clock()
    monkeypatch.setattr(runs, "time", types.SimpleNamespace(time=c.time, monotonic=c.time, sleep=real_time.sleep))
    yield c
    runs.reset_for_tests()


def eid():
    return str(uuid.uuid4())


def hello(page_id="", resume="", open_sent=()):
    return runs.cutoff_hello(page_id, resume, open_sent)


def edit(page, edit_id, write=None, last=None):
    return write_request.parse_edit(edit_id, page, write, last)


def attempt(page, edit_id, status=None, code="", commit=False, write=None, last=None, how=runs.COMMIT_SAVED):
    parsed = edit(page, edit_id, write, last)
    handle = runs.cutoff_attempt_begin(parsed)
    if commit:
        runs.record_edit_committed(parsed, how)
    if status is not None:
        runs.cutoff_attempt_end(handle, status, code)
    return handle


def stamped(sub_id, p=1, project="P", child=None, editor=EDITOR):
    meta = {"id": sub_id, "p": p}
    if child is not None:
        meta["child"] = child
    return {editor: {"class_type": "SonderEditor", "inputs": {"project": project},
                     "_meta": {"sonder_cutoff": meta}}}


def item(item_id, state="sent", kind="write", label="clip move", project_dir=DIR, project="P"):
    return {"id": item_id, "kind": kind, "label": label, "state": state, "project_dir": project_dir,
            "project": project}


def read(prompt_id, directory=DIR, editor=EDITOR):
    return runs.cutoff_read_state(prompt_id, editor, directory)


def events():
    seen = []
    runs.add_cutoff_listener(seen.append)
    return seen


# -- outcomes: refinement 12's table, row by row ---------------------------------------

def test_a_commit_or_a_verified_no_op_is_committed_whatever_the_page_says(clock):
    page = hello()["page_id"]
    saved, noop, replay = eid(), eid(), eid()
    attempt(page, saved, 200, commit=True)
    attempt(page, noop, 200, commit=True, how=runs.COMMIT_NOOP)
    runs.record_edit_committed(edit(page, replay), runs.COMMIT_RECEIPT)  # a receipt replay
    for item_id in (saved, noop, replay):
        for state in ("sent", "sent_ended", "unsent_ended"):
            runs.cutoff_item_state(page, item_id, state)
            assert runs.edit_outcome(page, item_id) == ("committed", "")


def test_ended_attempts_without_a_commit_are_refused_with_the_last_code_once_the_page_ends_them(clock):
    page = hello()["page_id"]
    item_id = eid()
    attempt(page, item_id, 409, "project_version_conflict")
    attempt(page, item_id, 503, "project_busy")
    assert runs.edit_outcome(page, item_id) == ("wait", "")  # a retry may still come
    runs.cutoff_item_state(page, item_id, "sent_ended")
    assert runs.edit_outcome(page, item_id) == ("refused", "project_busy")


def test_an_attempt_with_no_code_is_refused_by_its_status(clock):
    page = hello()["page_id"]
    item_id = eid()
    attempt(page, item_id, 500)
    runs.cutoff_item_state(page, item_id, "sent_ended")
    assert runs.edit_outcome(page, item_id) == ("refused", "http_500")


def test_a_write_never_sent_is_refused_and_a_released_reservation_is_skipped(clock):
    ids = hello()
    page = ids["page_id"]
    plain = eid()
    runs.cutoff_item_state(page, plain, "unsent_ended")
    assert runs.edit_outcome(page, plain) == ("refused", "not_sent")
    reservation = eid()
    assert runs.cutoff_items(page, ids["ids"][0], [item(reservation, "unsent_ended", "unit")]) == "ok"
    assert runs.edit_outcome(page, reservation) == ("skipped", "not_sent")


def test_an_active_attempt_waits_even_when_the_page_ended_it_or_left(clock):
    answer = hello()
    page = answer["page_id"]
    item_id = eid()
    handle = attempt(page, item_id)
    runs.cutoff_item_state(page, item_id, "sent_ended")
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(3600)
    assert runs.edit_outcome(page, item_id) == ("wait", "")  # never failed for slowness
    runs.record_edit_committed(edit(page, item_id))
    runs.cutoff_attempt_end(handle, 200)
    assert runs.edit_outcome(page, item_id) == ("committed", "")


def test_a_gone_page_makes_an_unfinished_item_unknown_unless_it_was_ended(clock):
    answer = hello()
    page = answer["page_id"]
    no_attempt, ended, refused = eid(), eid(), eid()
    runs.cutoff_item_state(page, no_attempt, "sent")
    attempt(page, ended, 409, "x")
    attempt(page, refused, 409, "x")
    runs.cutoff_item_state(page, refused, "sent_ended")
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(runs.CUTOFF_GRACE_SEC - 1)
    assert runs.edit_outcome(page, no_attempt) == ("wait", "")
    clock.advance(2)
    assert runs.edit_outcome(page, no_attempt) == ("unknown", "page_gone")
    assert runs.edit_outcome(page, ended) == ("unknown", "page_gone")
    assert runs.edit_outcome(page, refused) == ("refused", "x")


def test_a_dropped_fact_or_lost_evidence_is_unknown(clock):
    page = hello()["page_id"]
    old = eid()
    attempt(page, old, 200, commit=True)
    clock.advance(runs.CUTOFF_FACT_RETENTION_SEC + 1)
    hello()  # any hello sweeps
    assert runs.edit_outcome(page, old) == ("unknown", "evicted")
    assert runs.edit_outcome(str(uuid.uuid4()), old) == ("unknown", "evidence_lost")


# -- units ------------------------------------------------------------------------------

def test_a_unit_with_a_refused_middle_ordinal_is_refused(clock):
    page = hello()["page_id"]
    unit = eid()
    attempt(page, unit, 200, commit=True, write=1)
    attempt(page, unit, 409, "evidence_changed", write=2)
    attempt(page, unit, 200, commit=True, write=3, last="1")
    assert runs.edit_outcome(page, unit) == ("wait", "")
    runs.cutoff_item_state(page, unit, "sent_ended")
    assert runs.edit_outcome(page, unit) == ("refused", "evidence_changed")


def test_a_unit_commits_only_when_every_ordinal_to_the_last_has(clock):
    page = hello()["page_id"]
    unit = eid()
    attempt(page, unit, 200, commit=True, write=1)
    attempt(page, unit, 200, commit=True, write=3, last="1")
    assert runs.edit_outcome(page, unit) == ("wait", "")
    attempt(page, unit, 200, commit=True, write=2)
    assert runs.edit_outcome(page, unit) == ("committed", "")


def test_a_unit_closed_without_a_last_write_is_what_it_sent(clock):
    page = hello()["page_id"]
    unit = eid()
    attempt(page, unit, 200, commit=True, write=1)
    attempt(page, unit, 200, commit=True, write=2)
    assert runs.edit_outcome(page, unit) == ("wait", "")
    runs.cutoff_item_state(page, unit, "sent_ended")
    assert runs.edit_outcome(page, unit) == ("committed", "")


# -- observe or subscribe, project scoping ----------------------------------------------

def test_a_commit_recorded_before_the_list_and_a_list_before_the_commit_both_settle(clock):
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    early, late = eid(), eid()
    attempt(page, early, 200, commit=True)
    assert runs.bind_cutoff("pr-1", stamped(ids[0]), "client-1") == 1
    assert runs.cutoff_items(page, ids[0], [item(early)]) == "ok"
    assert read("pr-1")["state"] == "ready"

    assert runs.bind_cutoff("pr-2", stamped(ids[1]), "client-1") == 1
    waiting = read("pr-2")
    assert waiting["state"] == "wait" and waiting["left"] is None
    assert runs.cutoff_items(page, ids[1], [item(late)]) == "ok"
    waiting = read("pr-2")
    assert waiting["state"] == "wait" and waiting["left"] == 1 and waiting["kinds"] == {"clip move": 1}
    assert waiting["client_id"] == "client-1"
    attempt(page, late, 200, commit=True)
    assert read("pr-2")["state"] == "ready"


def test_items_of_another_project_never_hold_a_read(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    other = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    runs.cutoff_items(page, sub, [item(other, project_dir="d:\\projects\\other", project="other")])
    assert read("pr-1")["state"] == "ready"
    assert read("pr-1", directory="d:\\projects\\other")["state"] == "wait"


def test_an_unresolved_item_holds_every_editor_whatever_it_is_named(clock):
    """Audit H-3: a failed resolution (a canonical id whose project.json could not be
    read, the 33rd project of a list) never narrows what a read waits for."""
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    named, anonymous = eid(), eid()
    runs.bind_cutoff("pr-1", stamped(ids[0], project="P"), "")
    runs.cutoff_items(page, ids[0], [item(named, project_dir="", project="3f2a-canonical-id-of-P")])
    assert read("pr-1")["state"] == "wait"
    assert read("pr-1", directory="d:\\projects\\other")["state"] == "wait"
    runs.bind_cutoff("pr-2", stamped(ids[1], project="P"), "")
    runs.cutoff_items(page, ids[1], [item(anonymous, project_dir="", project="")])
    assert read("pr-2")["state"] == "wait"
    # Settled as a failure, it fails every Editor too.
    attempt(page, named, 409, "x")
    runs.cutoff_item_state(page, named, "sent_ended")
    assert read("pr-1", directory="d:\\projects\\other")["state"] == "fail"


def test_a_refused_item_fails_only_reads_of_its_own_project_and_names_the_edit(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    bad = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    # The page says *sent_ended* only after the reply, so the attempt is recorded first.
    attempt(page, bad, 409, "project_version_conflict")
    runs.cutoff_items(page, sub, [item(bad, state="sent_ended", label="clip move")])
    state = read("pr-1")
    assert state["state"] == "fail"
    assert state["message"].startswith("Clip move made before this run was refused (the project changed)")
    assert read("pr-1", directory="d:\\projects\\other")["state"] == "ready"


# -- channel lifetime: 1001, grace and resume ---------------------------------------------

def test_a_1001_close_waits_for_a_request_still_in_transit(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    in_transit = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    runs.cutoff_items(page, sub, [item(in_transit)])
    runs.cutoff_channel_closed(page, 1001, answer["conn"])
    clock.advance(2)
    assert read("pr-1")["state"] == "wait"
    handle = attempt(page, in_transit)  # arrives: every sent item has an attempt
    assert read("pr-1")["state"] == "wait"  # gone now, but the attempt is active
    runs.record_edit_committed(edit(page, in_transit))
    runs.cutoff_attempt_end(handle, 200)
    assert read("pr-1")["state"] == "ready"


def test_a_1001_close_whose_request_never_arrives_is_unknown_after_five_seconds(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    lost = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    runs.cutoff_items(page, sub, [item(lost)])
    runs.cutoff_channel_closed(page, 1001, answer["conn"])
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 0.1)
    state = read("pr-1")
    assert state["state"] == "fail" and state["verdict"] == "unknown"


def test_grace_resume_and_a_wrong_secret(clock):
    answer = hello()
    page, resume, sub = answer["page_id"], answer["resume"], answer["ids"][0]
    pending = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    runs.cutoff_items(page, sub, [item(pending)])
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(80)
    assert read("pr-1")["state"] == "wait"
    again = hello(page, resume)
    assert again["resumed"] is True and again["page_id"] == page and again["resume"] == resume
    # A close of the superseded connection changes nothing.
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(200)
    assert read("pr-1")["state"] == "wait"
    stranger = hello(page, "not-the-secret")
    assert stranger["resumed"] is False and stranger["page_id"] != page
    runs.cutoff_channel_closed(page, 1006, again["conn"])
    clock.advance(runs.CUTOFF_GRACE_SEC + 1)
    assert read("pr-1")["state"] == "fail"


def test_messages_are_taken_once_by_sequence_number_across_a_resume(clock):
    answer = hello()
    page = answer["page_id"]
    assert runs.cutoff_accept_seq(page, 1) == "ok"
    assert runs.cutoff_accept_seq(page, 1) == "duplicate"
    assert runs.cutoff_accept_seq(page, 3) == "gap"  # not taken: 2 must come first (audit L-2)
    assert runs.cutoff_accept_seq(page, 2) == "ok"
    assert runs.cutoff_accept_seq(page, True) == "gap"
    again = hello(page, answer["resume"])
    assert again["seq"] == 2  # the page resends what follows
    assert runs.cutoff_accept_seq(page, 2) == "duplicate"
    assert runs.cutoff_accept_seq(page, 3) == "ok"
    runs.cutoff_rewind_seq(page, 3)  # its message failed to apply: the resend is taken
    assert runs.cutoff_accept_seq(page, 3) == "ok"


def test_outcomes_are_pushed_for_reported_items_and_restated_on_resume(clock):
    seen = events()
    answer = hello()
    page = answer["page_id"]
    reported, quiet, old = eid(), eid(), eid()
    runs.cutoff_item_state(page, reported, "sent")
    attempt(page, quiet, 200, commit=True)  # never reported: nothing pushed
    attempt(page, reported, 200, commit=True)
    assert [(e["id"], e["outcome"]) for e in seen if e["type"] == "outcome"] == [(reported, "committed")]
    attempt(page, old, 200, commit=True)
    clock.advance(runs.CUTOFF_FACT_RETENTION_SEC + 1)
    attempt(page, reported, 200, commit=True)  # touched again: kept
    again = hello(page, answer["resume"], [reported, old])
    assert {(o["id"], o["outcome"], o["code"]) for o in again["outcomes"]} == {
        (reported, "committed", ""), (old, "unknown", "evicted")}


def test_an_evicted_item_asked_about_answers_unknown(clock):
    seen = events()
    page = hello()["page_id"]
    old = eid()
    attempt(page, old, 200, commit=True)
    clock.advance(runs.CUTOFF_FACT_RETENTION_SEC + 1)
    hello()
    runs.cutoff_item_state(page, old, "sent")
    assert seen[-1] == {"type": "outcome", "page_id": page, "id": old, "outcome": "unknown", "code": "evicted"}


def test_a_lost_reply_then_fifteen_minutes_then_a_run_does_not_fail(clock):
    """H3: the commit is recorded whether or not the page hears it. The page learns the
    outcome (asked, or pushed), settles the item, and a Run fifteen minutes later seals
    nothing; and a referenced fact is never aged out while its submission waits."""
    seen = events()
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    lost = eid()
    attempt(page, lost, 200, commit=True)  # its reply never reached the page
    runs.cutoff_item_state(page, lost, "sent")  # the page asks
    assert seen[-1]["outcome"] == "committed"
    clock.advance(15 * 60)
    # Nothing pending: since Part 2.3 the id binds a submission with no items, and the
    # read goes ahead at once (to its pin).
    assert runs.bind_cutoff("pr-late", stamped(ids[0], p=0), "") == 1
    assert read("pr-late")["state"] == runs.READ_READY

    held = eid()
    runs.bind_cutoff("pr-held", stamped(ids[1]), "")
    runs.cutoff_items(page, ids[1], [item(held)])
    attempt(page, held, 200, commit=True)
    other = eid()
    runs.bind_cutoff("pr-held-2", stamped(ids[2]), "")
    runs.cutoff_items(page, ids[2], [item(held), item(other)])
    clock.advance(15 * 60)
    hello()
    assert read("pr-held-2")["left"] == 1  # `held` is still known committed


# -- freshness at put -------------------------------------------------------------------

def test_freshness_issued_ids(clock):
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    assert runs.bind_cutoff("pr-ok", stamped(ids[0]), "") == 1
    assert runs.cutoff_binding("pr-ok", EDITOR)["verdict"] == "ok"
    # issued, unused, p = 0 (Part 2.3): a submission with no items, ready at once.
    assert runs.bind_cutoff("pr-zero", stamped(ids[1], p=0), "") == 1
    assert runs.cutoff_binding("pr-zero", EDITOR)["verdict"] == "ok"
    assert runs._CUTOFF_SUBMISSIONS[ids[1]]["items_known"] is True
    assert read("pr-zero")["state"] == runs.READ_READY
    # Released with its run; replayed with p = 1, it binds as legacy and reads live (audit H-1).
    runs.release_cutoff_prompts(["pr-zero"])
    assert ids[1] in runs._CUTOFF_RELEASED and ids[1] not in runs._CUTOFF_SUBMISSIONS
    assert runs.bind_cutoff("pr-zero-again", stamped(ids[1], p=1), "") == 1
    assert runs.cutoff_binding("pr-zero-again", EDITOR)["verdict"] == "legacy"
    assert run_cutoff.await_read(stamped(ids[1], p=1), "pr-zero-again", EDITOR, DIR) is None  # live


def test_freshness_a_live_id_is_a_duplicate_except_an_app_child(clock):
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    runs.bind_cutoff("pr-1", stamped(ids[0]), "")
    runs.bind_cutoff("pr-2", stamped(ids[0]), "")
    assert runs.cutoff_binding("pr-2", EDITOR)["verdict"] == "duplicate"
    assert runs.cutoff_items(page, ids[1], [], kind="sdk") == "ok"
    runs.bind_cutoff("app-1", stamped(ids[1], child=0), "")
    runs.bind_cutoff("app-2", stamped(ids[1], child=1), "")
    runs.bind_cutoff("app-3", stamped(ids[1], child=1), "")
    assert [runs.cutoff_binding(p, EDITOR)["verdict"] for p in ("app-1", "app-2", "app-3")] == [
        "ok", "ok", "duplicate"]


def test_freshness_a_prompt_id_bound_twice_is_a_duplicate(clock):
    ids = hello()["ids"]
    runs.bind_cutoff("pr-1", stamped(ids[0]), "")
    runs.bind_cutoff("pr-1", stamped(ids[1]), "")
    assert runs.cutoff_binding("pr-1", EDITOR)["verdict"] == "duplicate"


def test_freshness_released_and_abandoned_ids(clock):
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    runs.bind_cutoff("pr-1", stamped(ids[0]), "")
    runs.release_cutoff_prompts(["pr-1"])
    for p in (0, 1):  # released: legacy, whatever p says; both bind as legacy (audit H-1, Part 2.3)
        assert runs.bind_cutoff(f"replay-{p}", stamped(ids[0], p=p), "") == 1
        assert runs.cutoff_binding(f"replay-{p}", EDITOR)["verdict"] == "legacy"
        assert run_cutoff.await_read(stamped(ids[0], p=p), f"replay-{p}", EDITOR, DIR) is None  # reads live
    assert runs.cutoff_items(page, ids[1], [item(eid())]) == "ok"  # sealed, never bound
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(runs.CUTOFF_GRACE_SEC + 1)
    hello()
    clock.advance(runs.CUTOFF_ABANDON_AFTER_GONE_SEC + 1)
    hello()
    assert ids[1] in runs._CUTOFF_TOMBSTONES
    runs.bind_cutoff("late", stamped(ids[1]), "")
    assert runs.cutoff_binding("late", EDITOR)["verdict"] == "abandoned"
    assert runs.bind_cutoff("late-0", stamped(ids[1], p=0), "") == 1
    assert runs.cutoff_binding("late-0", EDITOR)["verdict"] == "ok"  # Part 2.3, audit #1: a server-made
    assert runs.cutoff_binding("late-0", EDITOR)["submission"] != ids[1]  # submission, so it gets a pin


def test_freshness_other_processes_and_unknown_ids(clock):
    ids = hello()["ids"]
    foreign = "c1.0123456789ab.7.deadbeef"
    assert runs.bind_cutoff("foreign-0", stamped(foreign, p=0), "") == 1
    assert runs.cutoff_binding("foreign-0", EDITOR)["verdict"] == "ok"  # Part 2.3, audit #1: a server-made
    assert runs.cutoff_binding("foreign-0", EDITOR)["submission"] != foreign  # submission, so it gets a pin
    runs.bind_cutoff("foreign-1", stamped(foreign, p=1), "")
    assert runs.cutoff_binding("foreign-1", EDITOR)["verdict"] == "expired"
    beyond = f"c1.{runs.CUTOFF_INCARNATION}.999999.deadbeef"
    runs.bind_cutoff("beyond", stamped(beyond), "")
    assert runs.cutoff_binding("beyond", EDITOR)["verdict"] == "never_issued"
    garbage = "not-an-id"
    runs.bind_cutoff("garbage", stamped(garbage), "")
    assert runs.cutoff_binding("garbage", EDITOR)["verdict"] == "never_issued"
    assert runs.bind_cutoff("garbage-0", stamped(garbage, p=0), "") == 1
    assert runs.cutoff_binding("garbage-0", EDITOR)["verdict"] == "ok"  # Part 2.3, audit #1: a server-made
    assert runs.cutoff_binding("garbage-0", EDITOR)["submission"] != garbage  # submission, so it gets a pin
    # Issued here, then pushed out of the page's pool unused: expired.
    page = hello()
    first = page["ids"][0]
    for _ in range(runs.CUTOFF_MAX_ISSUED_PER_PAGE // runs.CUTOFF_ID_BATCH + 1):
        runs.cutoff_refill(page["page_id"])
    runs.bind_cutoff("old", stamped(first), "")
    assert runs.cutoff_binding("old", EDITOR)["verdict"] == "expired"
    assert ids  # the first page's pool is untouched


def test_a_malformed_stamp_reads_as_pending():
    assert runs.cutoff_stamp({"_meta": {"sonder_cutoff": {"id": "x", "p": "0"}}}) == ("x", 1, None)
    assert runs.cutoff_stamp({"_meta": {"sonder_cutoff": {"id": "x", "p": False}}}) == ("x", 1, None)
    assert runs.cutoff_stamp({"_meta": {"sonder_cutoff": {"id": 4, "p": 0}}}) == ("", 0, None)
    assert runs.cutoff_stamp({"_meta": {}}) is None


# -- caps -------------------------------------------------------------------------------

def _bind_many(page_id, count, prefix):
    bound = 0
    while bound < count:
        for sub in runs.cutoff_refill(page_id):
            if bound == count:
                break
            runs.bind_cutoff(f"{prefix}-{bound}", stamped(sub), "")
            bound += 1


def test_the_per_page_cap_fails_visibly_and_settled_submissions_do_not_count(clock):
    answer = hello()
    page = answer["page_id"]
    _bind_many(page, runs.CUTOFF_MAX_UNSETTLED_PER_PAGE, "a")
    assert {runs.cutoff_binding(f"a-{i}", EDITOR)["verdict"] for i in range(256)} == {"ok"}
    over = runs.cutoff_refill(page)[0]
    runs.bind_cutoff("over", stamped(over), "")
    assert runs.cutoff_binding("over", EDITOR)["verdict"] == "capped"  # still bound: fails visibly
    assert read("over")["verdict"] == "capped" and read("over")["state"] == "fail"
    # Settle one: an empty list settles at once and no longer counts.
    runs.cutoff_items(page, runs._CUTOFF_BINDINGS[("a-0", EDITOR)]["submission"], [])
    fits = runs.cutoff_refill(page)[0]
    runs.bind_cutoff("fits", stamped(fits), "")
    assert read("fits")["state"] == "wait"


def test_the_global_cap(clock):
    pages = [hello()["page_id"] for _ in range(runs.CUTOFF_MAX_UNSETTLED_TOTAL // runs.CUTOFF_MAX_UNSETTLED_PER_PAGE)]
    for index, page in enumerate(pages):
        _bind_many(page, runs.CUTOFF_MAX_UNSETTLED_PER_PAGE, f"p{index}")
    extra = hello()
    runs.bind_cutoff("extra", stamped(extra["ids"][0]), "")
    assert read("extra")["verdict"] == "capped"
    # A list that arrives before its put is capped the same way.
    assert runs.cutoff_items(extra["page_id"], extra["ids"][1], [item(eid())]) == "ok"
    runs.bind_cutoff("extra-2", stamped(extra["ids"][1]), "")
    assert read("extra-2")["verdict"] == "capped"


def test_batch_count_100_with_one_pending_edit(clock):
    answer = hello()
    page = answer["page_id"]
    pending = eid()
    prompts = []
    while len(prompts) < 100:
        for sub in runs.cutoff_refill(page):
            if len(prompts) == 100:
                break
            prompt_id = f"batch-{len(prompts)}"
            runs.bind_cutoff(prompt_id, stamped(sub), "")
            runs.cutoff_items(page, sub, [item(pending)])
            prompts.append(prompt_id)
    assert {read(p)["state"] for p in prompts} == {"wait"}
    attempt(page, pending, 200, commit=True)
    assert {read(p)["state"] for p in prompts} == {"ready"}
    assert not [s for s in runs._CUTOFF_SUBMISSIONS.values() if s["settled"] is None]


# -- release of bindings ----------------------------------------------------------------

def test_release_on_finish_drops_the_binding_and_the_id_replays_as_legacy(clock):
    ids = hello()["ids"]
    runs.bind_cutoff("pr-1", stamped(ids[0]), "")
    assert runs.release_cutoff_prompts(["pr-1"]) == 1
    assert runs.cutoff_binding_count() == 0 and ids[0] not in runs._CUTOFF_SUBMISSIONS
    assert runs.bind_cutoff("pr-1-again", stamped(ids[0]), "") == 1
    assert read("pr-1-again") == {"submission": ids[0], "page_id": "", "client_id": "",
                                  "state": "ready", "verdict": "legacy"}


def test_the_sweep_releases_only_what_comfy_no_longer_holds_after_the_grace(clock):
    ids = hello()["ids"]
    runs.bind_cutoff("held", stamped(ids[0]), "")
    runs.bind_cutoff("gone", stamped(ids[1]), "")
    assert runs.sweep_cutoff_bindings({"held"}) == 0  # inside the grace
    assert runs.sweep_cutoff_bindings(None, grace=0) == 0  # unknown queue: nothing
    clock.advance(runs.CUTOFF_BINDING_SWEEP_GRACE_SEC + 1)
    assert runs.sweep_cutoff_bindings({"held"}) == 1
    assert runs.cutoff_binding("held", EDITOR) is not None and runs.cutoff_binding("gone", EDITOR) is None


def test_only_the_cutoff_functions_touch_the_binding_table():
    """The bound-run cap (`MAX_UNFINISHED_BOUND`) never evicts a cutoff binding: nothing
    but binding and release writes `_CUTOFF_BINDINGS`."""
    tree = ast.parse((ROOT / "server" / "sdk_runs.py").read_text(encoding="utf-8"))
    writers = set()
    for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(function):
            target = None
            if isinstance(node, (ast.Assign, ast.Delete)):
                targets = node.targets
                target = next((t for t in targets if isinstance(t, ast.Subscript)
                               and getattr(t.value, "id", "") == "_CUTOFF_BINDINGS"), None)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and getattr(node.func.value, "id", "") == "_CUTOFF_BINDINGS" \
                    and node.func.attr in ("pop", "clear", "update", "setdefault", "popitem"):
                target = node
            if target is not None:
                writers.add(function.name)
    assert writers == {"bind_cutoff", "release_cutoff_prompts", "reset_for_tests"}


# -- the read gate ------------------------------------------------------------------------

class FakeInterrupt:
    def __init__(self, after=None):
        self.after, self.calls = after, 0

    def raise_if_set(self):
        self.calls += 1
        if self.after is not None and self.calls > self.after:
            raise KeyboardInterrupt("interrupted")  # stands in for ComfyUI's interrupt


def test_no_stamp_returns_at_once_and_costs_a_lookup():
    runs.reset_for_tests()
    plain = {EDITOR: {"class_type": "SonderEditor", "inputs": {}}}
    resolved = []
    started = real_time.perf_counter()
    for _ in range(4000):
        assert run_cutoff.await_read(plain, lambda: resolved.append(1), EDITOR, DIR) is None
    per_call = (real_time.perf_counter() - started) / 4000
    assert resolved == []  # the prompt id is never even resolved
    assert per_call < 0.0005


def test_a_stamp_with_nothing_pending_and_no_binding_raises():
    """Part 2.3: every stamp binds at put, so an unbound one never reads live (H4)."""
    runs.reset_for_tests()
    with pytest.raises(run_cutoff.CutoffReadError, match="did not record this run when it was queued"):
        run_cutoff.await_read(stamped("c1.x", p=0), "pr-none", EDITOR, DIR)


def test_a_stamp_with_pending_edits_and_no_binding_raises():
    runs.reset_for_tests()
    with pytest.raises(run_cutoff.CutoffReadError, match="were not recorded"):
        run_cutoff.await_read(stamped("c1.x"), "pr-none", EDITOR, DIR)


def test_a_verdict_that_is_not_ok_raises_its_reason(clock):
    ids = hello()["ids"]
    runs.bind_cutoff("pr-1", stamped(ids[0]), "")
    runs.bind_cutoff("pr-2", stamped(ids[0]), "")
    with pytest.raises(run_cutoff.CutoffReadError, match="queued twice"):
        run_cutoff.await_read(stamped(ids[0]), "pr-2", EDITOR, DIR)


def _gate_in_thread(prompt, prompt_id, **kwargs):
    outcome = {}

    def go():
        try:
            run_cutoff.await_read(prompt, prompt_id, EDITOR, DIR, **kwargs)
            outcome["ok"] = True
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            outcome["error"] = exc
    thread = threading.Thread(target=go)
    thread.start()
    return thread, outcome


def test_the_gate_waits_notes_its_wait_and_reads_once_committed():
    runs.reset_for_tests()
    seen = events()
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    pending = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "client-1")
    runs.cutoff_items(page, sub, [item(pending, label="clip move")])
    stages = []
    thread, outcome = _gate_in_thread(stamped(sub), "pr-1", interrupt=FakeInterrupt(),
                                      stage=lambda left, kinds, text: stages.append((left, kinds, text)))
    real_time.sleep(0.3)
    assert thread.is_alive()
    attempt(page, pending, 200, commit=True)
    thread.join(2)
    assert outcome == {"ok": True}
    # "clip move" is outside the vocabulary: an edit (validation fixes Phase 2.2).
    assert stages[:1] == [(1, {"clip move": 1}, "Waiting for the timeline edit to save")]
    waits = [e for e in seen if e["type"] == "wait"]
    assert waits and waits[0]["left"] == 1 and waits[0]["kinds"] == {"clip move": 1}
    assert waits[0]["text"] == "Waiting for the timeline edit to save"
    assert waits[0]["page_id"] == page and waits[0]["prompt_id"] == "pr-1"


@pytest.mark.parametrize("left, kinds, text", [
    (1, {"media sync": 1}, "Waiting for the media sync to save"),
    (2, {"timeline edit": 2}, "Waiting for 2 timeline edits to save"),
    (2, {"timeline edit": 1, "media drop": 1}, "Waiting for 2 timeline edits to save"),
    (1, {"prompt settings": 1}, "Waiting for the prompt edit to save"),
    (3, {"scene create": 1, "scene delete": 1, "scene duplicate": 1}, "Waiting for 3 scene changes to save"),
    (1, {"reference framing": 1}, "Waiting for the Reference edit to save"),
    (2, {"queue edit": 2}, "Waiting for 2 queue edits to save"),
    (1, {"Controls change": 1}, "Waiting for the Controls change to save"),
    (1, {"undo": 1}, "Waiting for the Undo to save"),
    (2, {"redo": 2}, "Waiting for 2 Redos to save"),
    (1, {"clip move": 1}, "Waiting for the timeline edit to save"),
    (1, {"Move Item To  New Lane": 1}, "Waiting for the timeline edit to save"),
    (1, {"move reference lane": 1}, "Waiting for the Reference edit to save"),
    (1, {"restore failed redo identity cleanup": 1}, "Waiting for the Redo to save"),
    (1, {"scene fps": 1}, "Waiting for the scene change to save"),
    (1, {"Mode choice": 1}, "Waiting for the Controls change to save"),
    (1, {"project open": 1}, "Waiting for the edit to save"),
    (1, {"edit": 1}, "Waiting for the edit to save"),
    (3, {"media sync": 1, "timeline edit": 2}, "Waiting for 3 edits to save"),
    (2, {"timeline edit": 1, "edit": 1}, "Waiting for 2 edits to save"),
    (2, None, "Waiting for 2 edits to save"),
    (None, {"media sync": 1}, ""),
    (0, {}, ""),
    (True, {"undo": 1}, ""),
])
def test_the_wait_names_its_kind_from_one_vocabulary(left, kinds, text):
    """Validation fixes Phase 2.2 (528): one kind is named, several are counted."""
    assert run_cutoff.waiting_text(left, kinds) == text


def _labels_the_page_sends():
    """Every literal label the page can give a run cutoff item: gesture labels in the
    editor, Controls writes, prompt drafts and the run-reading route categories."""
    import re as _re
    labels = set()
    for path in sorted((ROOT / "web" / "js").glob("*.js")):
        source = path.read_text(encoding="utf-8")
        if path.name in {"editor_widget.js", "prompt_edit_intent.js", "project_mutation_queue.js"}:
            # Gesture labels are lowercase; capitalized ones there are menu items.
            labels |= set(_re.findall(r'label: "([a-z][A-Za-z0-9 -]*)"', source))
        labels |= set(_re.findall(r'runWrite\("([A-Za-z][A-Za-z0-9 -]*)"', source))
        labels |= set(_re.findall(r'runCutoffLabel\([^,]+, "([A-Za-z][A-Za-z0-9 -]*)"\)', source))
    routes = (ROOT / "web" / "js" / "run_reading_routes.js").read_text(encoding="utf-8")
    labels |= set(_re.findall(r'\[\s*"(?:GET|POST|PUT|DELETE)",[^\]]*?"([a-z][a-z ]*)"\]', routes))
    labels |= set(_re.findall(r'SDK_VALUES_CATEGORY = "([a-z ]+)"', routes))
    return labels


def test_every_label_the_page_sends_has_a_kind():
    """Audit L3 (validation fixes Phase 2.2): a waiting edit reads as a bare "edit" only
    for a label with no kind at all; every gesture and route label the page sends is
    named. A new label is named by its keyword; one this test lists needs a keyword."""
    labels = _labels_the_page_sends()
    assert {"move item", "item property", "scene fps", "Mode choice", "media sync",
            "editor values"} <= labels, sorted(labels)
    unnamed = sorted(label for label in labels
                     if run_cutoff.waiting_text(1, {label: 1}) == "Waiting for the edit to save")
    # Opening a project is not an edit a user made; it stays generic.
    assert unnamed == ["project open"], unnamed


def test_the_read_state_counts_its_waiting_edits_per_kind(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    sync, first, second, bare = eid(), eid(), eid(), eid()
    runs.bind_cutoff("pr-1", stamped(sub), "client-1")
    runs.cutoff_items(page, sub, [item(sync, label="media sync"), item(first, label="timeline edit"),
                                  item(second, label="timeline edit"), item(bare, label="")])
    state = read("pr-1")
    assert state["left"] == 4 and state["kinds"] == {"edit": 1, "media sync": 1, "timeline edit": 2}
    assert runs.waiting_kinds(["a", "", "a", None]) == {"a": 2, "edit": 2}


def test_a_run_without_a_page_re_notes_the_stage_when_its_kinds_change(monkeypatch):
    """The stage is re-noted when what it waits for changes, for every run: before Phase
    2.2 only a run with a page re-noted it. The progress text names the kind."""
    runs.reset_for_tests()
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    sync, edit = eid(), eid()
    runs.bind_cutoff("pr-1", stamped(sub), "client-1")
    runs.cutoff_items(page, sub, [item(sync, label="media sync"), item(edit, label="timeline edit")])
    real_read = runs.cutoff_read_state
    monkeypatch.setattr(runs, "cutoff_read_state",
                        lambda *args: {**real_read(*args), "page_id": ""})
    stages = []
    thread, outcome = _gate_in_thread(stamped(sub), "pr-1", interrupt=FakeInterrupt(),
                                      stage=lambda left, kinds, text: stages.append((left, dict(kinds), text)))
    real_time.sleep(0.3)
    attempt(page, edit, 200, commit=True)
    real_time.sleep(0.5)
    attempt(page, sync, 200, commit=True)
    thread.join(3)
    assert outcome == {"ok": True}
    assert stages[0] == (2, {"media sync": 1, "timeline edit": 1}, "Waiting for 2 edits to save")
    assert (1, {"media sync": 1}, "Waiting for the media sync to save") in stages, stages


def test_the_gate_sends_no_node_progress_text(monkeypatch):
    """The canvas save-wait fix (maintainer decision 2026-12-11): ComfyUI drew the
    gate's progress text inside the Editor node and it clipped the card. The wait is
    told on the run's notification only, so the gate never calls send_progress_text."""
    sent = []
    fake_server = types.SimpleNamespace(instance=types.SimpleNamespace(
        send_progress_text=lambda *a, **k: sent.append(a)))
    import server as server_package
    monkeypatch.setattr(server_package, "PromptServer", fake_server, raising=False)
    runs.reset_for_tests()
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    pending = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "client-1")
    runs.cutoff_items(page, sub, [item(pending, label="clip move")])
    stages = []
    thread, outcome = _gate_in_thread(stamped(sub), "pr-1", interrupt=FakeInterrupt(),
                                      stage=lambda *a: stages.append(a))
    real_time.sleep(0.3)
    attempt(page, pending, 200, commit=True)
    thread.join(2)
    assert outcome == {"ok": True} and stages
    assert sent == []
    assert not hasattr(run_cutoff, "_send_progress_text")


def _scripted_gate(monkeypatch, script, pins=None):
    """The gate against a scripted read state (the last one repeats) and a fake clock
    that moves 0.1 s per wake: what it notes and what it tells the page."""
    seq = list(script)
    pin_answers = list(pins or [{"state": runs.PIN_READY, "pin": "PIN"}])
    now, events, stages = [0.0], [], []

    def wake(_sec):
        now[0] += 0.1
    monkeypatch.setattr(runs, "cutoff_stamp", lambda node: ("sub", 1))
    monkeypatch.setattr(runs, "cutoff_read_state", lambda *a: seq.pop(0) if len(seq) > 1 else seq[0])
    monkeypatch.setattr(runs, "cutoff_read_pin", lambda *a: pin_answers.pop(0) if len(pin_answers) > 1 else pin_answers[0])
    monkeypatch.setattr(runs, "emit_cutoff_event", lambda event: events.append((event["left"], event["kinds"])))
    monkeypatch.setattr(runs, "wait_for_cutoff_change", wake)
    monkeypatch.setattr(run_cutoff, "ensure_pin_worker", lambda: None)
    pin = run_cutoff.await_read({EDITOR: {}}, "pr", EDITOR, DIR,
                                stage=lambda left, kinds, text: stages.append((left, text)), clock=lambda: now[0])
    return pin, events, stages


_WAIT = {"state": runs.READ_WAIT, "page_id": "pg", "submission": "sub"}
_READY = {"state": runs.READ_READY}


def test_the_stage_names_the_tab_and_is_re_noted_when_only_the_tab_changes(monkeypatch):
    """While an invited tab has not listed its edits the notice names it. Another tab at
    the same count re-notes the stage, but the page's wait event is not sent again."""
    pin, events, stages = _scripted_gate(monkeypatch, [{**_WAIT, "left": None, "kinds": {}, "tab": "Shot A"}] * 3
                                         + [{**_WAIT, "left": None, "kinds": {}, "tab": "Shot B"}] * 5 + [_READY])
    assert pin == "PIN"
    assert stages[:2] == [(None, "Waiting for the editor tab (Shot A) to list its edits"),
                          (None, "Waiting for the editor tab (Shot B) to list its edits")]
    assert events == [(None, {})]


def test_the_notice_moves_on_at_once_when_the_wait_ends(monkeypatch):
    """Audit, Low 1: once the edits saved the record never keeps naming them while the
    pin is taken and the project read; a slow pin is not told a second time."""
    _pin, _events, stages = _scripted_gate(
        monkeypatch, [{**_WAIT, "left": None, "kinds": {}, "tab": "Shot A"}, _READY],
        pins=[{"state": "waiting"}] * 25 + [{"state": runs.PIN_READY, "pin": "PIN"}])
    assert stages == [(None, "Waiting for the editor tab (Shot A) to list its edits"),
                      (0, "Keeping this run's project state")]


def test_a_count_that_bounces_back_inside_the_throttle_is_not_told_twice(monkeypatch):
    """Audit, Nit 1: the page is compared with what it was told, not with the queue."""
    two = {**_WAIT, "left": 2, "kinds": {"clip move": 2}}
    one = {**_WAIT, "left": 1, "kinds": {"clip move": 1}}
    _pin, events, _stages = _scripted_gate(monkeypatch, [two, one, two, two, two, two, two, _READY])
    assert events == [(2, {"clip move": 2})]


def test_the_editor_passes_the_gate_sentence_to_the_run_notice():
    """Audit, Low 4: the Editor's stage callback hands all three values to
    `run_feedback.note_waiting`, whose fifth parameter is the sentence (a wrong arity
    would be swallowed by `_note_run_feedback` and warned once)."""
    import inspect
    from server import run_feedback
    source = (ROOT / "nodes" / "editor_node.py").read_text(encoding="utf-8")
    assert re.search(r'stage=lambda left, kinds, text: _note_run_feedback\(\s*"note_waiting", prompt, unique_id, '
                     r'left, kinds, text\)', source)
    assert list(inspect.signature(run_feedback.note_waiting).parameters) == ["prompt", "node_id", "left", "kinds", "text"]
def test_the_gate_raises_the_native_interrupt_while_waiting():
    runs.reset_for_tests()
    answer = hello()
    runs.bind_cutoff("pr-1", stamped(answer["ids"][0]), "")
    thread, outcome = _gate_in_thread(stamped(answer["ids"][0]), "pr-1", interrupt=FakeInterrupt(after=2))
    thread.join(3)
    assert isinstance(outcome.get("error"), KeyboardInterrupt)


def test_the_gate_fails_on_a_refusal_and_tells_the_page():
    runs.reset_for_tests()
    seen = events()
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    bad = eid()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    runs.cutoff_items(page, sub, [item(bad, label="scene delete")])
    thread, outcome = _gate_in_thread(stamped(sub), "pr-1")
    attempt(page, bad, 409, "project_version_conflict")
    runs.cutoff_item_state(page, bad, "sent_ended")
    thread.join(2)
    assert isinstance(outcome.get("error"), run_cutoff.CutoffReadError)
    assert "Scene delete made before this run was refused" in str(outcome["error"])
    failed = [e for e in seen if e["type"] == "failed"]
    assert failed and failed[0]["submission"] == sub and failed[0]["prompt_id"] == "pr-1"


def test_the_gate_fails_when_its_binding_is_released_while_waiting():
    runs.reset_for_tests()
    answer = hello()
    runs.bind_cutoff("pr-1", stamped(answer["ids"][0]), "")
    thread, outcome = _gate_in_thread(stamped(answer["ids"][0]), "pr-1")
    real_time.sleep(0.2)
    runs.release_cutoff_prompts(["pr-1"])
    thread.join(2)
    assert isinstance(outcome.get("error"), run_cutoff.CutoffReadError)


def test_canonical_dirs_compare_case_and_separator_insensitively_where_the_platform_does(tmp_path):
    a = run_cutoff.canonical_dir(str(tmp_path))
    assert a == run_cutoff.canonical_dir(str(tmp_path) + "/")
    assert run_cutoff.canonical_dir("") == ""


# -- the page channel's messages --------------------------------------------------------

def test_the_channel_refuses_before_hello_acks_and_drops_duplicates():
    runs.reset_for_tests()
    state = {"page_id": "", "conn": None}

    async def resolve(project):
        return None

    async def go():
        refused = await cutoff_channel._handle({"type": "cutoff_refill", "seq": 1}, state, resolve)
        ready = await cutoff_channel._handle({"type": "cutoff_hello"}, state, resolve)
        first = await cutoff_channel._handle({"type": "cutoff_refill", "seq": 1}, state, resolve)
        again = await cutoff_channel._handle({"type": "cutoff_refill", "seq": 1}, state, resolve)
        bad = await cutoff_channel._handle({"type": "cutoff_refill", "seq": "1"}, state, resolve)
        return refused, ready, first, again, bad

    refused, ready, first, again, bad = asyncio.run(go())
    assert refused == [{"type": "cutoff_error", "code": "no_hello"}]
    assert ready[0]["type"] == "cutoff_ready" and len(ready[0]["ids"]) == runs.CUTOFF_ID_BATCH
    assert first[0] == {"type": "cutoff_ack", "seq": 1, "result": "ok"}
    assert first[1]["type"] == "cutoff_ids" and len(first[1]["ids"]) == runs.CUTOFF_ID_BATCH
    assert again == [{"type": "cutoff_ack", "seq": 1, "result": "duplicate"}]
    assert bad == [{"type": "cutoff_ack", "seq": "1", "result": "invalid_seq"}]


def test_the_channel_resolves_item_projects_and_accepts_lists_only_from_their_page(tmp_path):
    runs.reset_for_tests()
    mine = {"page_id": "", "conn": None}
    theirs = {"page_id": "", "conn": None}
    project_dir = tmp_path / "Proj"
    project_dir.mkdir()

    async def resolve(project):
        return str(project_dir) if project == "Proj" else None

    async def go():
        ready = await cutoff_channel._handle({"type": "cutoff_hello"}, mine, resolve)
        await cutoff_channel._handle({"type": "cutoff_hello"}, theirs, resolve)
        sub = ready[0]["ids"][0]
        items = [{"id": eid(), "kind": "write", "label": "clip move", "project": "Proj", "state": "sent"},
                 {"id": eid(), "kind": "write", "label": "trim", "project": "Gone", "state": "sent"}]
        stolen = await cutoff_channel._handle(
            {"type": "cutoff_items", "seq": 1, "submission": sub, "items": items}, theirs, resolve)
        taken = await cutoff_channel._handle(
            {"type": "cutoff_items", "seq": 1, "submission": sub, "items": items}, mine, resolve)
        return sub, stolen, taken

    sub, stolen, taken = asyncio.run(go())
    assert stolen == [{"type": "cutoff_ack", "seq": 1, "result": "other_page"}]
    assert taken == [{"type": "cutoff_ack", "seq": 1, "result": "ok"}]
    kinds = runs._CUTOFF_SUBMISSIONS[sub]["item_kinds"]
    assert sorted(kinds.values()) == sorted([(run_cutoff.canonical_dir(str(project_dir)), "Proj"), ("", "Gone")])
    runs.reset_for_tests()


def test_channel_events_become_page_messages():
    assert cutoff_channel._event_message({"type": "outcome", "id": "a", "outcome": "committed", "code": ""}) == {
        "type": "cutoff_outcome", "id": "a", "outcome": "committed", "code": ""}
    assert cutoff_channel._event_message({"type": "wait", "submission": "s", "prompt_id": "p", "left": 2,
                                          "kinds": {"timeline edit": 2, "bad": True},
                                          "text": "Waiting for 2 timeline edits to save"}) == {
        "type": "cutoff_wait", "submission": "s", "prompt_id": "p", "left": 2,
        "kinds": {"timeline edit": 2}, "text": "Waiting for 2 timeline edits to save"}
    assert cutoff_channel._event_message({"type": "failed", "reason": "r"})["reason"] == "r"
    assert cutoff_channel._event_message({"type": "other"}) is None


# -- inventories --------------------------------------------------------------------------

def _calls_named(path, name):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    stack = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        def visit_Call(self, node):
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if called == name:
                found.append(".".join(stack))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


# The one render read is the Editor's; every other read is a write-side reload.
LOAD_PROJECT_SITES = {
    ("editor_node.py", "_load_read_model"): "the render read, behind the read gate: the pin, or live",
    ("io_nodes.py", "_return_leased_job_to_pending"): "write-side reload: returns a leased job",
    ("io_nodes.py", "_finalize_bridge_entry"): "write-side reload: commits a bridge's take",
    ("io_nodes.py", "_finalize_bridge_group"): "write-side reload: commits a bridge group",
    ("io_nodes.py", "_finalize_staged_bridge_alone"): "write-side reload: commits a staged bridge",
}


def test_the_only_render_read_in_nodes_is_behind_the_gate():
    found = {(path.name, site) for path in sorted((ROOT / "nodes").glob("*.py"))
             for site in _calls_named(path, "load_project")}
    assert found == set(LOAD_PROJECT_SITES)
    gate = _calls_named(ROOT / "nodes" / "editor_node.py", "await_read")
    assert gate == ["SonderEditor._execute_once"]
    # The render read takes what the gate returned, right after it (Part 2.3).
    assert _calls_named(ROOT / "nodes" / "editor_node.py", "_load_read_model") == ["SonderEditor._execute_once"]
    source = (ROOT / "nodes" / "editor_node.py").read_text(encoding="utf-8")
    gate_at = source.index("pin = run_cutoff.await_read(")
    assert 0 < source.index("proj = _load_read_model(project_dir, pin)", gate_at) - gate_at < 400


# The live reads the Editor makes through server helpers (Run cutoff Phase 2, Part
# 2.2): its queue writes, and the new-take join of a pinned read. None of them is the
# render read; the join is the only one that adds to what a run renders.
EDITOR_HELPER_LIVE_READS = {
    ("project_commit.py", "claim_queue_job"): "write-side: claims the job on live",
    ("project_commit.py", "fail_queue_job"): "write-side: fails the job on live",
    ("project_commit.py", "save_generated_project"): "write-side: the save nodes' generated commit merges onto live",
    ("run_takes.py", "join_new_takes"): "the takes that landed since a pin (C2)",
}


def test_the_editors_helper_live_reads_are_inventoried_and_the_join_is_pinned_only():
    """Audit 2.2, finding 4: a live read moved into a server helper stays visible."""
    found = set()
    for name in ("project_commit.py", "run_takes.py"):
        found |= {(name, site) for site in _calls_named(ROOT / "server" / name, "load_project")}
    assert found == set(EDITOR_HELPER_LIVE_READS)
    callers = {(path.name, site) for path in sorted((ROOT / "nodes").glob("*.py"))
               for site in _calls_named(path, "join_new_takes")}
    assert callers == {("editor_node.py", "SonderEditor._execute_once")}
    source = (ROOT / "nodes" / "editor_node.py").read_text(encoding="utf-8")
    call = source.index("run_takes.join_new_takes(")
    guard = source.rindex("if scene_id and getattr(proj, \"_sonder_run_pin\", None) is not None:", 0, call)
    assert call - guard < 600, "the join must stay behind the pinned-read guard"


def test_no_save_route_reaches_the_prompt_worker_wait():
    """Umbrella *Never*: only the Editor's read gate waits for edits; no server route
    or writer waits on it, so a save can never queue behind a waiting prompt."""
    waits = {}
    for path in [*(ROOT / "server").glob("*.py"), *(ROOT / "nodes").glob("*.py")]:
        for name in ("await_read", "wait_for_cutoff_change"):
            for site in _calls_named(path, name):
                waits.setdefault(name, set()).add((path.name, site))
    assert waits == {"await_read": {("editor_node.py", "SonderEditor._execute_once")},
                     "wait_for_cutoff_change": {("run_cutoff.py", "await_read"),
                                                ("run_cutoff.py", "_await_pin")}}


def test_the_execution_scope_ignores_the_cutoff_stamp():
    plain = {"1": {"class_type": "SonderEditor", "inputs": {"project": "P"}},
             "2": {"class_type": "SonderSaveVideo", "inputs": {"images": ["1", 0]}}}
    stamped_prompt = {**plain, "1": {**plain["1"], "_meta": {"sonder_cutoff": {"id": "c1.x", "p": 1}}}}
    run_scope.reset_for_tests({"SonderEditor": False, "SonderSaveVideo": False})
    assert run_scope.compute(plain, ["2"]) == run_scope.compute(stamped_prompt, ["2"])


def test_sonders_cache_pipeline_never_reads_node_meta():
    """The cache pipeline keys on inputs (ComfyUI's own signature reads ``class_type``,
    ``IS_CHANGED`` and ``inputs`` only), so a cutoff stamp never splits a cache entry."""
    for name in ("server/cache_pipeline.py", "server/executor_hook.py", "nodes/cache_identity.py",
                 "nodes/cache_policy.py"):
        source = (ROOT / name).read_text(encoding="utf-8")
        assert "_meta" not in source and "sonder_cutoff" not in source, name


# -- audit findings (2026-12-06) ----------------------------------------------------------

@pytest.mark.parametrize("items", [
    [item(str(uuid.uuid4())) for _ in range(runs.CUTOFF_MAX_ITEMS_PER_SUBMISSION + 1)],
    [item("NOT-A-UUID")],
    [item(str(uuid.uuid4())), "junk"],
    {"id": str(uuid.uuid4())},
    None,
], ids=["over_bound", "bad_id", "not_an_object", "not_a_list", "missing"])
def test_a_list_that_cannot_be_taken_whole_fails_every_editor(clock, items):
    """Audit H-2: nothing is dropped silently, so no read proceeds without an item."""
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    runs.bind_cutoff("pr-1", stamped(sub), "")
    assert runs.cutoff_items(page, sub, items) == "malformed"
    for directory in (DIR, "d:\\projects\\other"):
        state = read("pr-1", directory=directory)
        assert state["state"] == "fail"
        assert "list of edits could not be read" in state["message"]
    assert runs.cutoff_items(page, sub, [item(eid())]) == "duplicate_list"


def test_the_channel_passes_a_damaged_list_on_whole(clock):
    async def resolve(project):
        return None

    assert asyncio.run(cutoff_channel.resolve_items({"id": eid()}, resolve)) is None
    entries = asyncio.run(cutoff_channel.resolve_items(
        ["junk"] + [{"id": eid()} for _ in range(runs.CUTOFF_MAX_ITEMS_PER_SUBMISSION + 5)], resolve))
    assert entries[0] is None and len(entries) == runs.CUTOFF_MAX_ITEMS_PER_SUBMISSION + 1


def test_a_unit_cut_off_mid_gesture_is_refused_and_one_never_started_is_skipped(clock):
    """Audit M-1 (refinement 12): `unsent_ended` after a write was sent is refused,
    even when every write it sent committed."""
    page = hello()["page_id"]
    cut, idle = eid(), eid()
    attempt(page, cut, 200, commit=True, write=1)
    runs.cutoff_item_state(page, cut, "unsent_ended")
    assert runs.edit_outcome(page, cut) == ("refused", "incomplete")
    runs.cutoff_item_state(page, idle, "open")
    runs._CUTOFF_PAGES[page]["facts"][idle]["kind"] = "unit"
    runs.cutoff_item_state(page, idle, "unsent_ended")
    assert runs.edit_outcome(page, idle) == ("skipped", "not_sent")
    # Marked last and fully committed, it is committed whatever the page says.
    done = eid()
    attempt(page, done, 200, commit=True, write=1)
    attempt(page, done, 200, commit=True, write=2, last="1")
    runs.cutoff_item_state(page, done, "unsent_ended")
    assert runs.edit_outcome(page, done) == ("committed", "")


def test_an_evicted_item_sealed_into_a_run_stays_unknown(clock):
    """Audit M-2: past retention, an item is never re-sealed as a fresh pending one."""
    seen = events()
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    old = eid()
    attempt(page, old, 200, commit=True)
    clock.advance(runs.CUTOFF_FACT_RETENTION_SEC + 1)
    hello()
    runs.bind_cutoff("pr-1", stamped(sub), "")
    assert runs.cutoff_items(page, sub, [item(old)]) == "ok"
    assert runs.edit_outcome(page, old) == ("unknown", "evicted")
    state = read("pr-1")
    assert state["state"] == "fail" and "too old to confirm" in state["message"]
    assert any(e["type"] == "outcome" and e["id"] == old and e["code"] == "evicted" for e in seen)
    # A new commit of it still counts.
    attempt(page, old, 200, commit=True)
    assert runs.edit_outcome(page, old) == ("committed", "")


def test_a_second_hello_on_one_socket_puts_the_first_identity_in_its_grace(clock):
    """Audit M-3: the first identity can still end; it is never left open forever."""
    runs.reset_for_tests()
    state = {"page_id": "", "conn": None}

    async def resolve(project):
        return None

    async def go():
        first = await cutoff_channel._handle({"type": "cutoff_hello"}, state, resolve)
        second = await cutoff_channel._handle({"type": "cutoff_hello"}, state, resolve)
        return first[0]["page_id"], second[0]["page_id"]

    first, second = asyncio.run(go())
    assert first != second
    assert runs._CUTOFF_PAGES[first]["channel"] == "grace"
    assert runs._CUTOFF_PAGES[second]["channel"] == "open"
    clock.advance(runs.CUTOFF_GRACE_SEC + 1)
    assert runs._page_gone_locked(runs._CUTOFF_PAGES[first], clock.now)


def test_a_sealed_submission_nobody_binds_is_abandoned_while_its_page_stays_open(clock):
    """Audit M-4: an open page cannot grow submissions without bound."""
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    assert runs.cutoff_items(page, sub, [item(eid())]) == "ok"
    clock.advance(runs.CUTOFF_UNBOUND_TTL_SEC - 1)
    hello(page, answer["resume"])
    assert sub in runs._CUTOFF_SUBMISSIONS
    clock.advance(2)
    hello(page, answer["resume"])
    assert sub not in runs._CUTOFF_SUBMISSIONS and sub in runs._CUTOFF_TOMBSTONES
    runs.bind_cutoff("late", stamped(sub), "")
    assert runs.cutoff_binding("late", EDITOR)["verdict"] == "abandoned"


def test_an_app_submission_whose_first_put_lands_before_its_list_binds_every_child(clock):
    """Audit M-5: the child index makes it a Sonder App submission."""
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    runs.bind_cutoff("app-1", stamped(sub, child=0), "")
    runs.bind_cutoff("app-2", stamped(sub, child=1), "")
    assert runs.cutoff_items(page, sub, [], kind="sdk") == "ok"
    assert [runs.cutoff_binding(p, EDITOR)["verdict"] for p in ("app-1", "app-2")] == ["ok", "ok"]


def test_a_page_with_an_attempt_in_flight_is_never_trimmed(clock, monkeypatch):
    """Audit L-1."""
    monkeypatch.setattr(runs, "CUTOFF_MAX_PAGES", 2)
    busy_page, quiet_page = eid(), eid()
    handle = attempt(busy_page, eid())
    attempt(quiet_page, eid(), 200, commit=True)  # ended: nothing in flight
    hello()  # a third page: one must go
    assert busy_page in runs._CUTOFF_PAGES and quiet_page not in runs._CUTOFF_PAGES
    runs.cutoff_attempt_end(handle, 200)


def test_a_message_that_fails_to_apply_is_answered_error_and_its_resend_is_taken(clock, monkeypatch):
    """Audit L-2."""
    state = {"page_id": "", "conn": None}
    calls = []

    def flaky(page_id, item_id, item_state, writes=None, label=None):
        calls.append(item_id)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return True

    async def resolve(project):
        return None

    async def go():
        await cutoff_channel._handle({"type": "cutoff_hello"}, state, resolve)
        message = {"type": "cutoff_state", "seq": 1, "id": eid(), "state": "sent"}
        failed = await cutoff_channel._handle(message, state, resolve)
        retried = await cutoff_channel._handle(message, state, resolve)
        skipped = await cutoff_channel._handle({**message, "seq": 3}, state, resolve)
        return failed, retried, skipped

    monkeypatch.setattr(runs, "cutoff_item_state", flaky)
    failed, retried, skipped = asyncio.run(go())
    assert failed == [{"type": "cutoff_ack", "seq": 1, "result": "error"}]
    assert retried == [{"type": "cutoff_ack", "seq": 1, "result": "ok"}]
    assert skipped == [{"type": "cutoff_ack", "seq": 3, "result": "gap"}]


def test_labels_keep_only_a_gesture_kind(clock):
    """Audit L-7: a label reaches an error ComfyUI keeps in history."""
    assert runs._clean_label("clip move") == "clip move"
    assert runs._clean_label("<img src=x onerror=alert(1)>\nscene") == "img srcx onerroralert1scene"
    assert len(runs._clean_label("a" * 500)) == runs.CUTOFF_LABEL_MAX


def test_the_sweep_compares_prompt_ids_as_bindings_store_them(clock):
    """Audit L-11: a client prompt id with surrounding whitespace is not released while queued."""
    ids = hello()["ids"]
    runs.bind_cutoff(" spaced ", stamped(ids[0]), "")
    clock.advance(runs.CUTOFF_BINDING_SWEEP_GRACE_SEC + 1)
    assert runs.sweep_cutoff_bindings({" spaced "}) == 0
    assert runs.cutoff_binding("spaced", EDITOR) is not None


def test_serve_page_maps_close_codes_and_delivers_events(clock):
    """The real socket: a 1001 close is the going-away window, another close the grace,
    and an outcome event for the page arrives as `cutoff_outcome`."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    async def resolve(project):
        return None

    async def handler(request):
        return await cutoff_channel.serve_page(request, resolve)

    app = web.Application()
    app.router.add_get("/ws", handler)

    async def wait_until(predicate):
        for _ in range(100):
            if predicate():
                return True
            await asyncio.sleep(0.02)
        return False

    async def go():
        async with TestClient(TestServer(app)) as client:
            ws = await client.ws_connect("/ws")
            await ws.send_json({"type": "cutoff_hello"})
            ready = await ws.receive_json()
            page = ready["page_id"]
            item_id = eid()
            await ws.send_json({"type": "cutoff_state", "seq": 1, "id": item_id, "state": "sent"})
            ack = await ws.receive_json()
            attempt(page, item_id, 200, commit=True)
            pushed = await ws.receive_json()
            await ws.close(code=1001)
            assert await wait_until(lambda: runs._CUTOFF_PAGES[page]["channel"] != "open")
            first = runs._CUTOFF_PAGES[page]["channel"]
            ws2 = await client.ws_connect("/ws")
            await ws2.send_json({"type": "cutoff_hello"})
            other = (await ws2.receive_json())["page_id"]
            await ws2.close(code=4000)
            assert await wait_until(lambda: runs._CUTOFF_PAGES[other]["channel"] != "open")
            return ack, pushed, first, runs._CUTOFF_PAGES[other]["channel"]

    ack, pushed, first, second = asyncio.run(go())
    assert ack == {"type": "cutoff_ack", "seq": 1, "result": "ok"}
    assert pushed["type"] == "cutoff_outcome" and pushed["outcome"] == "committed"
    assert first == "going_away" and second == "grace"


# -- Part 1.2: verified no-ops and a unit's write count ----------------------------------

def test_a_noop_ended_item_is_committed_as_a_verified_no_op_only_from_its_own_page(clock):
    page = hello()["page_id"]
    other = hello()["page_id"]
    noop = eid()
    assert runs.cutoff_item_state(page, noop, "noop_ended")
    assert runs.edit_outcome(page, noop) == ("committed", "verified_noop")
    # Another page naming the same id holds no fact for it.
    assert runs.edit_outcome(other, noop) != ("committed", "verified_noop")
    # A refused attempt the page later verified as already held is still a no-op.
    refused = eid()
    attempt(page, refused, 409, code="version_conflict")
    runs.cutoff_item_state(page, refused, "noop_ended")
    assert runs.edit_outcome(page, refused) == ("committed", "verified_noop")


def test_a_unit_ended_with_writes_needs_every_ordinal_to_n(clock):
    page = hello()["page_id"]
    unit = eid()
    attempt(page, unit, 200, commit=True, write=1)
    attempt(page, unit, 200, commit=True, write=3)
    # The page made three writes: the server saw 1 and 3, so 2 is still needed.
    runs.cutoff_item_state(page, unit, "sent_ended", 3)
    assert runs.edit_outcome(page, unit)[0] == "refused"
    later = eid()
    attempt(page, later, 200, commit=True, write=1)
    attempt(page, later, 200, commit=True, write=2)
    runs.cutoff_item_state(page, later, "sent_ended", 2)
    assert runs.edit_outcome(page, later) == ("committed", "")


def test_writes_is_ignored_unless_a_unit_ends_sent_and_is_bounded(clock):
    page = hello()["page_id"]
    unit = eid()
    attempt(page, unit, 200, commit=True, write=1)
    runs.cutoff_item_state(page, unit, "sent", 5)
    assert runs.edit_outcome(page, unit) == ("wait", "")
    runs.cutoff_item_state(page, unit, "sent_ended", runs.MAX_UNIT_WRITES + 1)
    # An out-of-range count is not recorded: what the server saw is the unit.
    assert runs.edit_outcome(page, unit) == ("committed", "")
    plain = eid()
    attempt(page, plain, 200, commit=True)
    runs.cutoff_item_state(page, plain, "sent_ended", 4)
    assert runs.edit_outcome(page, plain) == ("committed", "")


def test_an_edit_ended_unsent_reads_not_saved_never_refused():
    """A draft whose save the server refused earlier is listed again at the next Run
    and ended unsent: the node error must not claim it "was never sent"."""
    message = runs._failure_message([("prompt edit", runs.OUTCOME_REFUSED, "not_sent")])
    assert message == "Prompt edit made before this run was not saved; the Editor did not read the project."
    skipped = runs._failure_message([("scene create", runs.OUTCOME_SKIPPED, "not_sent"),
                                     ("clip move", runs.OUTCOME_REFUSED, "project_version_conflict")])
    assert skipped == ("Scene create made before this run was not saved, and 1 more edit did not save; "
                       "the Editor did not read the project.")
    conflict = runs._failure_message([("clip move", runs.OUTCOME_REFUSED, "project_version_conflict")])
    assert conflict.startswith("Clip move made before this run was refused (the project changed)")


def test_the_channel_keeps_a_listed_units_write_count():
    """Audit L1: `resolve_items` rebuilds each entry; a unit's `writes` (R8) must
    survive it, or the server judges a re-listed unit on the ordinals it saw."""
    import asyncio
    from server import cutoff_channel

    async def resolve(_project):
        return None

    out = asyncio.run(cutoff_channel.resolve_items(
        [{"id": "00000000-0000-4000-8000-000000000001", "kind": "unit", "label": "x",
          "state": "sent_ended", "project": "", "writes": 3},
         {"id": "00000000-0000-4000-8000-000000000002", "kind": "write", "label": "y",
          "state": "open", "project": ""}], resolve))
    assert out[0]["writes"] == 3
    assert "writes" not in out[1]


# -- Part 1.4: the Sonder App's Generate waits for its session items --------------------
# Plan: `Memories/plans/run-cutoff-phase1-part4-2026-12.md`, sections 1-2.

def session_item(item_id, category="controls", state="sent", label="Controls change"):
    return {**item(item_id, state=state, label=label, project_dir="", project=""),
            "scope": "session", "category": category}


def test_session_state_waits_for_the_list_then_for_each_session_item(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    # Issued, no list yet: wait (left unknown).
    assert runs.cutoff_session_state(sub) == {"state": "wait", "left": None, "kinds": {}}
    controls, project_edit = eid(), eid()
    assert runs.cutoff_items(page, sub, [session_item(controls), item(project_edit)], kind="sdk") == "ok"
    state = runs.cutoff_session_state(sub)
    assert state["state"] == "wait" and state["left"] == 1 and state["kinds"] == {"Controls change": 1}
    # Only the session item counts: the project item is each child's Editor's to wait for.
    attempt(page, controls, 200, commit=True)
    assert runs.cutoff_session_state(sub) == {"state": "ready"}


def test_a_list_without_session_items_is_ready_at_once(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    assert runs.cutoff_items(page, sub, [item(eid())], kind="sdk") == "ok"
    assert runs.cutoff_session_state(sub) == {"state": "ready"}


@pytest.mark.parametrize("category, code", [("controls", "controls_not_saved"), ("workflow switch", "edits_not_saved")])
def test_a_refused_session_item_fails_the_generate_naming_it(clock, category, code):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    refused = eid()
    label = "Controls change" if category == "controls" else "workflow switch"
    runs.cutoff_items(page, sub, [session_item(refused, category=category, label=label)], kind="sdk")
    attempt(page, refused, 409, "not_owner")
    runs.cutoff_item_state(page, refused, "sent_ended")
    state = runs.cutoff_session_state(sub)
    assert state["state"] == "fail" and state["code"] == code and state["label"] == label
    assert state["message"].startswith(label[:1].upper() + label[1:] + " made before this Generate")
    assert "nothing was generated" in state["message"]


def test_a_session_item_never_sent_fails_as_not_saved(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    unsent = eid()
    runs.cutoff_items(page, sub, [session_item(unsent, state="unsent_ended")], kind="sdk")
    state = runs.cutoff_session_state(sub)
    assert state["state"] == "fail" and state["reason"] == "not_sent"
    assert state["message"].startswith("Controls change made before this Generate was not saved")


@pytest.mark.parametrize("make", ["page_id", "never_issued", "released"])
def test_an_id_that_is_not_live_fails_at_once(clock, make):
    answer = hello()
    page, ids = answer["page_id"], answer["ids"]
    if make == "page_id":
        sub = "page.0f0f"
    elif make == "never_issued":
        sub = ids[-1][:-6] + "999999"
    else:
        sub = ids[0]
        runs.cutoff_items(page, sub, [], kind="sdk")
        assert runs.cutoff_release_submission(page, sub)
    state = runs.cutoff_session_state(sub)
    assert state["state"] == "fail" and state["code"] == "edits_not_saved"
    assert "nothing was generated" in state["message"]


def test_a_page_gone_before_its_list_fails_the_wait(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(runs.CUTOFF_GRACE_SEC + 1)
    state = runs.cutoff_session_state(sub)
    assert state["state"] == "fail" and state["reason"] == "page_gone_before_list"


def test_a_held_submission_survives_release_the_sweep_and_the_pages_release(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    runs.cutoff_items(page, sub, [item(eid())], kind="sdk")
    assert runs.cutoff_hold(sub, 2) and runs.cutoff_held(sub) == 2
    # The page's release of a refused post is ignored while a Generate holds it.
    assert runs.cutoff_release_submission(page, sub) is False
    # The unbound TTL and an abandoned page never drop it either.
    runs.cutoff_channel_closed(page, 1006, answer["conn"])
    clock.advance(runs.CUTOFF_GRACE_SEC + runs.CUTOFF_ABANDON_AFTER_GONE_SEC + 3600)
    hello()
    assert sub in runs._CUTOFF_SUBMISSIONS and sub not in runs._CUTOFF_TOMBSTONES
    runs.cutoff_unhold(sub)
    assert sub in runs._CUTOFF_SUBMISSIONS
    # The last unhold releases a submission no prompt was bound to.
    runs.cutoff_unhold(sub)
    assert runs.cutoff_held(sub) == 0 and sub not in runs._CUTOFF_SUBMISSIONS


def test_the_last_unhold_keeps_a_submission_a_child_was_bound_to(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    runs.cutoff_items(page, sub, [item(eid())], kind="sdk")
    runs.cutoff_hold(sub, 2)
    runs.bind_cutoff("app-1", stamped(sub, child=0), "")
    runs.cutoff_unhold(sub, 2)
    assert sub in runs._CUTOFF_SUBMISSIONS
    assert runs.cutoff_binding("app-1", EDITOR)["verdict"] == "ok"


def test_release_of_a_bound_prompt_waits_for_the_holds(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    runs.cutoff_items(page, sub, [item(eid())], kind="sdk")
    runs.cutoff_hold(sub, 2)
    runs.bind_cutoff("app-1", stamped(sub, child=0), "")
    runs.release_cutoff_prompts(["app-1"])
    # Child 2 may still be put: the submission stays.
    assert sub in runs._CUTOFF_SUBMISSIONS


def test_an_issued_id_never_sealed_is_released_on_the_last_unhold(clock):
    answer = hello()
    sub = answer["ids"][0]
    runs.cutoff_hold(sub)
    runs.cutoff_unhold(sub)
    assert runs.cutoff_session_state(sub)["reason"] == "released"


def test_wakers_hear_every_cutoff_change(clock):
    answer = hello()
    page, sub = answer["page_id"], answer["ids"][0]
    woken = []
    remove = runs.add_cutoff_waker(lambda: woken.append(1))
    # A list holding only open items emits no outcome event, but wakes the waiters.
    runs.cutoff_items(page, sub, [session_item(eid(), state="open")], kind="sdk")
    assert woken
    remove()
    count = len(woken)
    runs.cutoff_items(page, answer["ids"][1], [], kind="sdk")
    assert len(woken) == count
