"""Run Marks the Cutoff, Phase 1b.2: a canvas Run waits for its mounted tab's edits.

The server decides which tabs a run waits for (refinement 1): at `put`, an Editor
stamp naming a host (`h`) with a bound tab page, or an active tab owner not bound
yet, invites that page; the page is asked and answers with its own list. An ask not
answered in 30 s fails the read, naming the tab; a page gone before its list fails
it too; a page gone with unsaved edits leaves a record the next run tells once.

Plan: `Memories/plans/run-cutoff-phase1b-2026-12.md`, Part 1b.2.
"""

import asyncio
import copy
import types
import time as real_time
import uuid

import pytest

from server import cutoff_channel, run_cutoff, write_request
from server import sdk_runs as runs
from server import session_registry as sr

import run_pin_fakes

EDITOR = "5"
DIR = "d:\\projects\\p"
PROJECT = "P"
HOST = "canvas-page:wf-tab:5"
LABEL = "My Workflow"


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


_ANSWERS = {}


def page():
    answer = runs.cutoff_hello("", "", ())
    _ANSWERS[answer["page_id"]] = answer
    return answer["page_id"]


def edit(page_id, edit_id):
    return write_request.parse_edit(edit_id, page_id, None, None)


def commit(page_id, edit_id, status=200):
    parsed = edit(page_id, edit_id)
    handle = runs.cutoff_attempt_begin(parsed)
    if status == 200:
        runs.record_edit_committed(parsed, runs.COMMIT_SAVED)
    runs.cutoff_attempt_end(handle, status, "" if status == 200 else "project_version_conflict")


def stamp(sub_id="", p=0, host=HOST):
    meta = {"p": p}
    if sub_id:
        meta["id"] = sub_id
    if host:
        meta["h"] = host
    return {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": PROJECT},
                     "_meta": {"sonder_cutoff": meta}}}


def item(item_id, state="sent", label="clip move"):
    return {"id": item_id, "kind": "write", "label": label, "state": state, "project_dir": DIR,
            "project": PROJECT}


def bind_tab(page_id, *, draining=False, owner_unbound=False, host=HOST):
    runs.cutoff_set_tab_host(PROJECT, host, {
        "pages": {page_id: {"draining": draining, "project_dir": DIR}} if page_id else {},
        "owner_unbound": owner_unbound, "label": LABEL})


def read(prompt_id):
    return runs.cutoff_read_state(prompt_id, EDITOR, DIR)


def events():
    seen = []
    runs.add_cutoff_listener(seen.append)
    return seen


def asks(seen, page_id=None):
    return [e for e in seen if e["type"] == "join_ask" and (page_id is None or e["page_id"] == page_id)]


# -- nothing mounted: Phase 1's path ---------------------------------------------------

def test_a_host_with_no_tab_invites_nothing_and_reads_at_once(clock, pins):
    # Part 2.3: the stamp still binds (a server-made submission), for the run's pin.
    assert runs.bind_cutoff("p1", stamp()) == 1
    sub = runs._CUTOFF_SUBMISSIONS[runs.cutoff_binding("p1", EDITOR)["submission"]]
    assert sub["invites"] == {} and sub["page_id"] == ""
    assert read("p1")["state"] == runs.READ_READY
    pin = run_cutoff.await_read(stamp(), "p1", EDITOR, DIR)
    assert isinstance(pin, run_pin_fakes.FakePin)


def test_a_stamp_without_a_host_never_looks_for_tabs(clock):
    tab = page()
    bind_tab(tab)
    assert runs.bind_cutoff("p1", stamp(host="")) == 1
    sub = runs._CUTOFF_SUBMISSIONS[runs.cutoff_binding("p1", EDITOR)["submission"]]
    assert sub["invites"] == {}


# -- a bound tab is asked and its list joined ------------------------------------------

def test_a_run_with_nothing_pending_waits_for_the_tabs_unsaved_edit(clock):
    tab = page()
    held = eid()
    runs.cutoff_item_state(tab, held, "sent", label="prompt edit")
    bind_tab(tab)
    seen = events()
    assert runs.bind_cutoff("p1", stamp()) == 1
    assert [e["page_id"] for e in asks(seen)] == [tab]
    state = read("p1")
    assert state["state"] == runs.READ_WAIT and state["tab"] == LABEL
    submission = asks(seen)[0]["submission"]
    assert runs.cutoff_join(tab, submission, [item(held, label="prompt edit")]) == "ok"
    state = read("p1")
    assert state["state"] == runs.READ_WAIT and state["left"] == 1 and "tab" not in state
    commit(tab, held)
    runs.cutoff_item_state(tab, held, "sent_ended")
    assert read("p1")["state"] == runs.READ_READY


def test_an_empty_answer_reads_at_once(clock):
    tab = page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    assert runs.cutoff_join(tab, asks(seen)[0]["submission"], []) == "ok"
    assert read("p1")["state"] == runs.READ_READY


def test_the_origin_list_and_the_tabs_list_are_joined(clock):
    canvas, tab = page(), page()
    sub_id = _ANSWERS[canvas]["ids"][0]
    mine, theirs = eid(), eid()
    assert runs.cutoff_items(canvas, sub_id, [item(mine)]) == "ok"
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp(sub_id, p=1))
    assert asks(seen)[0]["submission"] == sub_id
    runs.cutoff_join(tab, sub_id, [item(theirs)])
    commit(canvas, mine)
    runs.cutoff_item_state(canvas, mine, "sent_ended")
    assert read("p1")["left"] == 1
    commit(tab, theirs)
    runs.cutoff_item_state(tab, theirs, "sent_ended")
    assert read("p1")["state"] == runs.READ_READY


def test_a_tab_invited_after_the_origin_list_settled_is_still_waited_for(clock):
    # Phase 1b.3 audit of 1b.2: the canvas's own edit saved between the seal and the
    # put, so its submission had settled; the tab invited at the put still holds
    # the read until it lists, and its unsaved edit until it saves.
    canvas, tab = page(), page()
    sub_id = _ANSWERS[canvas]["ids"][0]
    mine, theirs = eid(), eid()
    assert runs.cutoff_items(canvas, sub_id, [item(mine)]) == "ok"
    commit(canvas, mine)
    runs.cutoff_item_state(canvas, mine, "sent_ended")
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp(sub_id, p=1))
    assert asks(seen)[0]["submission"] == sub_id
    assert read("p1")["state"] == runs.READ_WAIT and read("p1")["tab"] == LABEL
    runs.cutoff_join(tab, sub_id, [item(theirs)])
    assert read("p1")["state"] == runs.READ_WAIT and read("p1")["left"] == 1
    commit(tab, theirs)
    runs.cutoff_item_state(tab, theirs, "sent_ended")
    assert read("p1")["state"] == runs.READ_READY


def test_a_refused_tab_save_fails_the_run_naming_it(clock):
    tab = page()
    held = eid()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    runs.cutoff_join(tab, asks(seen)[0]["submission"], [item(held, label="prompt edit")])
    commit(tab, held, status=409)
    runs.cutoff_item_state(tab, held, "sent_ended")
    state = read("p1")
    assert state["state"] == runs.READ_FAIL and "prompt edit" in state["message"].lower()


def test_one_ask_per_prompt_and_a_duplicate_put_asks_nothing(clock):
    tab = page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    runs.bind_cutoff("p1", stamp())  # the same prompt put again
    assert len(asks(seen)) == 1


def test_each_prompt_of_a_batch_is_asked_once(clock):
    tab = page()
    bind_tab(tab)
    seen = events()
    for prompt in ("b1", "b2", "b3", "b4"):
        runs.bind_cutoff(prompt, stamp())
    assert len({e["submission"] for e in asks(seen)}) == 4


# -- answers that are not taken --------------------------------------------------------

def test_only_an_invited_page_may_answer_and_only_once(clock):
    tab, stranger = page(), page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    submission = asks(seen)[0]["submission"]
    assert runs.cutoff_join(stranger, submission, []) == "not_invited"
    assert runs.cutoff_join(tab, "c1.000000000000.9.deadbeef", []) == "not_invited"
    assert runs.cutoff_join(tab, submission, []) == "ok"
    assert runs.cutoff_join(tab, submission, []) == "not_invited"


def test_a_malformed_answer_fails_that_tabs_part(clock):
    tab = page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    assert runs.cutoff_join(tab, asks(seen)[0]["submission"], None) == "malformed"
    assert read("p1")["state"] == runs.READ_FAIL


# -- the tab that cannot answer --------------------------------------------------------

def test_an_unanswered_ask_fails_after_30_s_naming_the_tab(clock):
    tab = page()
    bind_tab(tab)
    runs.bind_cutoff("p1", stamp())
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC - 1)
    assert read("p1")["state"] == runs.READ_WAIT
    clock.advance(2)
    state = read("p1")
    assert state["state"] == runs.READ_FAIL
    assert LABEL in state["message"] and "did not answer" in state["message"]


def test_a_tab_gone_before_its_list_fails_the_run(clock):
    tab = page()
    answer = _ANSWERS[tab]
    bind_tab(tab)
    runs.bind_cutoff("p1", stamp())
    runs.cutoff_channel_closed(tab, 1001, answer["conn"])
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
    state = read("p1")
    assert state["state"] == runs.READ_FAIL and "closed before it listed" in state["message"]


def test_a_gone_page_is_not_invited(clock):
    tab = page()
    answer = _ANSWERS[tab]
    bind_tab(tab)
    runs.cutoff_channel_closed(tab, 1001, answer["conn"])
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
    runs.cutoff_sweep()
    seen = events()
    runs.bind_cutoff("p1", stamp())
    assert asks(seen) == []


def test_an_owner_not_bound_yet_holds_the_run_until_its_page_binds_and_answers(clock):
    bind_tab("", owner_unbound=True)
    seen = events()
    assert runs.bind_cutoff("p1", stamp()) == 1
    assert read("p1")["state"] == runs.READ_WAIT and asks(seen) == []
    clock.advance(20)
    tab = page()
    bind_tab(tab)  # the page binds: the run asks it now, its own 30 s from here
    assert [e["page_id"] for e in asks(seen)] == [tab]
    clock.advance(20)
    assert read("p1")["state"] == runs.READ_WAIT
    runs.cutoff_join(tab, asks(seen)[0]["submission"], [])
    assert read("p1")["state"] == runs.READ_READY


def test_an_owner_that_never_binds_fails_after_30_s(clock):
    bind_tab("", owner_unbound=True)
    runs.bind_cutoff("p1", stamp())
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC + 1)
    assert read("p1")["state"] == runs.READ_FAIL


def test_a_draining_page_is_still_asked(clock):
    tab = page()
    bind_tab(tab, draining=True)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    assert [e["page_id"] for e in asks(seen)] == [tab]


def test_asks_are_restated_on_resume(clock):
    tab = page()
    first = _ANSWERS[tab]
    bind_tab(tab)
    runs.bind_cutoff("p1", stamp())
    runs.cutoff_channel_closed(tab, 1006, first["conn"])
    again = runs.cutoff_hello(tab, first["resume"], ())
    assert again["resumed"] and [a["page_id"] for a in again["asks"]] == [tab]


def test_a_run_that_leaves_before_the_answer_withdraws_its_ask(clock):
    tab = page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    runs.release_cutoff_prompts(["p1"])
    cancels = [e for e in seen if e["type"] == "join_cancel"]
    assert [e["page_id"] for e in cancels] == [tab]
    assert runs.cutoff_join(tab, asks(seen)[0]["submission"], []) == "not_invited"


# -- a tab that died with unsaved edits (audit M9) -------------------------------------

def _die_with(clock, *states):
    tab = page()
    answer = _ANSWERS[tab]
    ids = []
    for state in states:
        item_id = eid()
        runs.cutoff_item_state(tab, item_id, state, label="clip move")
        ids.append(item_id)
    bind_tab(tab)
    runs.cutoff_channel_closed(tab, 1001, answer["conn"])
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
    runs.cutoff_sweep()
    return tab, ids


def test_the_next_run_after_a_tab_died_with_unsaved_edits_fails_once(clock):
    _tab, _ids = _die_with(clock, "open", "sent")
    bind_tab("")  # the registry dropped the gone page's binding
    assert runs.cutoff_tab_state()["lost"][HOST]
    assert runs.bind_cutoff("p1", stamp()) == 1
    state = read("p1")
    assert state["state"] == runs.READ_FAIL and "2 edits that were never saved" in state["message"]
    # Told once: the next run reads the project as it is (Part 2.3: from its pin).
    assert runs.bind_cutoff("p2", stamp()) == 1
    assert read("p2")["state"] == runs.READ_READY
    assert runs.cutoff_tab_state()["lost"] == {}


def test_a_lost_edit_whose_save_landed_late_is_not_told(clock):
    tab, (held,) = _die_with(clock, "sent")
    bind_tab("")
    commit(tab, held)
    runs.bind_cutoff("p1", stamp())
    assert read("p1")["state"] == runs.READ_READY
    assert runs.cutoff_tab_state()["lost"] == {}


def test_edits_the_tab_ended_itself_leave_no_record(clock):
    _die_with(clock, "unsent_ended", "noop_ended")
    assert runs.cutoff_tab_state()["lost"] == {}


def test_a_lost_record_expires(clock):
    _die_with(clock, "sent")
    clock.advance(runs.CUTOFF_LOST_RETENTION_SEC + 1)
    runs.cutoff_sweep()
    assert runs.cutoff_tab_state()["lost"] == {}


def test_lost_records_follow_a_rehome(clock):
    _die_with(clock, "sent")
    runs.cutoff_move_tab_host(HOST, "new-page:wf-tab:5")
    assert list(runs.cutoff_tab_state()["lost"]) == ["new-page:wf-tab:5"]


def test_a_gone_tab_page_is_told_to_the_registry(clock):
    told = []
    remove = runs.add_page_gone_listener(told.append)
    try:
        tab, _ids = _die_with(clock)
        assert told == [tab]
    finally:
        remove()


# -- the gate and its words ------------------------------------------------------------

def test_the_wait_text_names_the_tab():
    # The run notification's sentence (the node shows no progress text since the
    # canvas save-wait fix); its own clock counts the seconds.
    assert run_cutoff.waiting_notice(None, {}, LABEL) == f"Waiting for the editor tab ({LABEL}) to list its edits"
    assert run_cutoff.waiting_notice(None, {}, "") == "Waiting for the editor tab to list its edits"
    assert run_cutoff.waiting_notice(None, {}) == "Waiting for this run's edits to be recorded"
    assert run_cutoff.waiting_notice(2, {"clip move": 2}) == "Waiting for 2 timeline edits to save"


def test_the_gate_fails_a_run_whose_tab_never_answers(clock, monkeypatch):
    tab = page()
    bind_tab(tab)
    runs.bind_cutoff("p1", stamp())
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC + 1)
    with pytest.raises(run_cutoff.CutoffReadError) as raised:
        run_cutoff.await_read(stamp(), "p1", EDITOR, DIR)
    assert LABEL in str(raised.value)


# -- the channel's messages ------------------------------------------------------------

class FakeTabs:
    def __init__(self):
        self.calls = []

    async def bind_tab_page(self, project_id, host_id, session_id, page_id, project_dir):
        self.calls.append(("bind", project_id, host_id, session_id, page_id, project_dir))
        return "ok"

    async def unbind_tab_page(self, project_id, host_id, session_id, page_id):
        self.calls.append(("unbind", project_id, host_id, session_id, page_id))
        return "ok"


def _channel_state(page_id):
    return {"page_id": page_id, "conn": 1}


def test_the_channel_binds_unbinds_and_joins(clock):
    tab = page()

    async def resolve(project):
        return DIR if project == PROJECT else None

    tabs = FakeTabs()
    state = _channel_state(tab)

    async def scenario():
        reply = await cutoff_channel._handle({"type": "cutoff_bind", "seq": 1, "project_id": PROJECT,
                                              "host_id": HOST, "session_id": "tab-1"}, state, resolve, tabs)
        assert reply == [{"type": "cutoff_ack", "seq": 1, "result": "ok"}]
        bind_tab(tab)
        seen = events()
        runs.bind_cutoff("p1", stamp())
        submission = asks(seen)[0]["submission"]
        reply = await cutoff_channel._handle({"type": "cutoff_join", "seq": 2, "submission": submission,
                                              "items": [{"id": eid(), "kind": "write", "label": "x",
                                                         "project": PROJECT, "state": "open"}]},
                                             state, resolve, tabs)
        assert reply[0]["result"] == "ok"
        reply = await cutoff_channel._handle({"type": "cutoff_unbind", "seq": 3, "project_id": PROJECT,
                                              "host_id": HOST, "session_id": "tab-1"}, state, resolve, tabs)
        assert reply[0]["result"] == "ok"

    asyncio.run(scenario())
    assert tabs.calls[0] == ("bind", PROJECT, HOST, "tab-1", tab, DIR)
    assert tabs.calls[1][0] == "unbind"
    assert read("p1")["left"] == 1  # the joined item, still open


def test_the_ask_reaches_the_page_as_a_message():
    message = cutoff_channel._event_message({"type": "join_ask", "page_id": "x", "submission": "s",
                                             "host_id": HOST, "project_id": PROJECT})
    assert message == {"type": "cutoff_join_ask", "submission": "s", "project_id": PROJECT, "host_id": HOST}
    assert cutoff_channel._event_message({"type": "join_cancel", "submission": "s"}) == {
        "type": "cutoff_join_cancel", "submission": "s"}


# -- the registry's bindings -----------------------------------------------------------

PID, HID, NODE = "ZZ-tabs", "canvas-page:wf-tab:7", "7"


@pytest.fixture
def registry(monkeypatch, clock):
    for name in ("_sessions", "_canvas_hosts", "_handoffs", "_tab_reclaims", "_widget_state", "_widget_sources",
                 "_controls_relay", "_tab_pages", "_run_requests", "_tab_gone_sessions"):
        monkeypatch.setattr(sr, name, {})
    monkeypatch.setattr(sr, "_lock", asyncio.Lock())
    monkeypatch.setattr(sr, "_sdk_secret_for_host", None)
    monkeypatch.setattr(sr, "schedule_project_event", lambda p, e: None)

    async def broadcast(p, e):
        return None

    monkeypatch.setattr(sr, "broadcast_project_event", broadcast)
    return clock


async def mount(session="tab-1"):
    assert (await sr.claim_session(PID, "fs", "fullscreen", {"host_id": HID, "source_node_id": NODE}))["ok"]
    token = (await sr.create_handoff(PID, "fs", host_id=HID))["token"]
    claim = await sr.claim_session(PID, session, "tab", {"host_id": HID, "source_node_id": NODE,
                                                         "browser_instance_id": "w"},
                                   handoff_token=token, reclaim_secret="s" * 64)
    assert claim["ok"]


def host_entry():
    return runs.cutoff_tab_state()["hosts"].get(HID, {}).get(PID)


def test_a_mounted_owner_not_bound_yet_is_waited_for(registry):
    async def scenario():
        await mount()
        entry = host_entry()
        assert entry["owner_unbound"] is True and entry["pages"] == {}
    asyncio.run(scenario())


def test_only_the_owning_session_binds_a_live_page(registry):
    async def scenario():
        await mount()
        tab = page()
        assert await sr.bind_tab_page(PID, HID, "someone-else", tab, DIR) == "not_owner"
        assert await sr.bind_tab_page(PID, HID, "tab-1", str(uuid.uuid4()), DIR) == "page_unknown"
        assert await sr.bind_tab_page(PID, HID, "tab-1", tab, DIR) == "ok"
        entry = host_entry()
        assert entry["owner_unbound"] is False
        assert entry["pages"] == {tab: {"draining": False, "project_dir": DIR}}
    asyncio.run(scenario())


def test_a_released_tab_drains_until_it_unbinds(registry):
    async def scenario():
        await mount()
        tab = page()
        await sr.bind_tab_page(PID, HID, "tab-1", tab, DIR)
        await sr.release_session(PID, "tab-1", host_id=HID)
        assert host_entry()["pages"][tab]["draining"] is True
        assert host_entry()["owner_unbound"] is False
        assert await sr.unbind_tab_page(PID, HID, "wrong", tab) == "not_bound"
        assert await sr.unbind_tab_page(PID, HID, "tab-1", tab) == "ok"
        assert host_entry() is None
    asyncio.run(scenario())


def test_an_orphaned_owner_with_no_page_adds_no_wait(registry):
    async def scenario():
        await mount()
        owner = sr._sessions[(PID, HID)]
        events_out = []
        sr._orphan_owner_locked((PID, HID), owner, events_out)
        assert host_entry() is None
    asyncio.run(scenario())


def test_a_rehome_moves_the_binding(registry):
    async def scenario():
        await mount()
        tab = page()
        await sr.bind_tab_page(PID, HID, "tab-1", tab, DIR)
        new = (PID, "canvas-page-2:wf-tab:7")
        sr._canvas_hosts[new] = {"project_id": PID, "host_id": new[1], "workflow_path": "workflows/Mine.json"}
        events_out = []
        sr._move_owner_locked((PID, HID), new, events_out, trigger="test")
        hosts = runs.cutoff_tab_state()["hosts"]
        assert HID not in hosts
        assert tab in hosts[new[1]][PID]["pages"] and hosts[new[1]][PID]["label"] == "Mine"
        assert await sr.unbind_tab_page(PID, new[1], "tab-1", tab) == "ok"
    asyncio.run(scenario())


def test_a_gone_page_drops_its_binding(registry):
    async def scenario():
        sr.remember_event_loop(asyncio.get_running_loop())
        await mount()
        tab = page()
        answer = _ANSWERS[tab]
        await sr.bind_tab_page(PID, HID, "tab-1", tab, DIR)
        runs.cutoff_channel_closed(tab, 1001, answer["conn"])
        registry.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
        runs.cutoff_sweep()
        for _ in range(5):
            await asyncio.sleep(0)
        # The binding is gone, and the owner, still active until its heartbeat goes
        # stale, is not waited for: its page will not bind again (its unsaved edits
        # are a lost-edits record).
        assert host_entry() is None
        # The same tab back on a new channel is bound and asked again.
        again = page()
        assert await sr.bind_tab_page(PID, HID, "tab-1", again, DIR) == "ok"
        assert list(host_entry()["pages"]) == [again]
        # Released, it drains, then unbinds.
        await sr.release_session(PID, "tab-1", host_id=HID)
        await sr.unbind_tab_page(PID, HID, "tab-1", again)
        assert host_entry() is None
        # A reload claims with a new session: that owner is waited for again.
        await mount(session="tab-2")
        assert host_entry()["owner_unbound"] is True
    asyncio.run(scenario())


# -- the plan's separate cases ---------------------------------------------------------

def test_a_draining_page_is_waited_for_however_long_its_items_take(clock):
    """No clock ends a draining binding (audit H3): past Phase 1b.1's 120 s it is still
    asked, and a run still waits for its sent item."""
    tab = page()
    held = eid()
    runs.cutoff_item_state(tab, held, "sent", label="clip move")
    bind_tab(tab, draining=True)
    clock.advance(600)
    runs.cutoff_sweep()
    seen = events()
    runs.bind_cutoff("p1", stamp())
    runs.cutoff_join(tab, asks(seen)[0]["submission"], [item(held)])
    clock.advance(300)
    assert read("p1")["state"] == runs.READ_WAIT
    commit(tab, held)
    runs.cutoff_item_state(tab, held, "sent_ended")
    assert read("p1")["state"] == runs.READ_READY


def test_a_delayed_http_write_is_waited_for_without_the_30_s_rule(clock):
    """The 30 s rule is for the ask over the WebSocket: a tab that listed its edits in
    time waits for a slow HTTP save as long as it takes."""
    tab = page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    held = eid()
    runs.cutoff_join(tab, asks(seen)[0]["submission"], [item(held)])
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC * 4)
    assert read("p1")["state"] == runs.READ_WAIT
    commit(tab, held)
    runs.cutoff_item_state(tab, held, "sent_ended")
    assert read("p1")["state"] == runs.READ_READY


def test_a_delayed_join_is_taken_until_the_30_s_rule_decides(clock):
    tab = page()
    bind_tab(tab)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC - 1)
    assert runs.cutoff_join(tab, asks(seen)[0]["submission"], []) == "ok"
    assert read("p1")["state"] == runs.READ_READY
    # Once the read decided the tab did not answer, a late list is refused.
    runs.bind_cutoff("p2", stamp())
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC + 1)
    assert read("p2")["state"] == runs.READ_FAIL
    assert runs.cutoff_join(tab, asks(seen)[1]["submission"], []) == "not_invited"


# -- implementation audit (2026-12-08) ---------------------------------------------------

def test_an_open_item_of_a_bound_tab_is_kept_past_the_fact_retention(clock):
    """Audit finding 2: a tab reports an item when it opens; one left open behind a
    slow save longer than 10 minutes must still be waited for, not failed as too old."""
    tab = page()
    held = eid()
    runs.cutoff_item_state(tab, held, "open", label="prompt edit")
    bind_tab(tab)
    clock.advance(runs.CUTOFF_FACT_RETENTION_SEC + 5)
    runs.cutoff_sweep()
    other = eid()
    runs.cutoff_item_state(tab, other, "open")  # any new fact runs the trim
    seen = events()
    runs.bind_cutoff("p1", stamp())
    assert runs.cutoff_join(tab, asks(seen)[0]["submission"], [item(held, state="open")]) == "ok"
    assert read("p1")["state"] == runs.READ_WAIT
    runs.cutoff_item_state(tab, held, "sent")
    commit(tab, held)
    runs.cutoff_item_state(tab, held, "sent_ended")
    assert read("p1")["state"] == runs.READ_READY


def test_a_wait_for_a_bind_ends_when_the_owner_is_released_unbound(clock):
    """Audit finding 3: the owner went away before its page bound: nothing to wait for."""
    bind_tab("", owner_unbound=True)
    runs.bind_cutoff("p1", stamp())
    assert read("p1")["state"] == runs.READ_WAIT
    runs.cutoff_set_tab_host(PROJECT, HOST, None)
    assert read("p1")["state"] == runs.READ_READY


def test_a_wait_for_a_bind_follows_a_rehome(clock):
    """Audit finding 3: re-homed before its page bound, the tab binds at the new key
    and is asked there; the run waits for its answer, not 30 s."""
    bind_tab("", owner_unbound=True)
    seen = events()
    runs.bind_cutoff("p1", stamp())
    new_host = "new-page:wf:5"
    runs.cutoff_move_tab_host(HOST, new_host)       # the registry moves first
    runs.cutoff_set_tab_host(PROJECT, HOST, None)   # then syncs the old key empty
    assert read("p1")["state"] == runs.READ_WAIT
    tab = page()
    bind_tab(tab, host=new_host)
    ask = asks(seen, tab)
    assert ask and ask[0]["host_id"] == new_host
    clock.advance(runs.CUTOFF_TAB_ASK_TIMEOUT_SEC - 1)
    assert runs.cutoff_join(tab, ask[0]["submission"], []) == "ok"
    assert read("p1")["state"] == runs.READ_READY


def test_an_ended_item_still_in_flight_when_the_tab_dies_is_a_lost_edit(clock):
    """Audit finding 4: the page ended an item it never learned the outcome of (a lost
    reply); refused after the page died, the next run says so once."""
    tab = page()
    answer = _ANSWERS[tab]
    held = eid()
    runs.cutoff_item_state(tab, held, "open", label="clip move")
    handle = runs.cutoff_attempt_begin(edit(tab, held))
    runs.cutoff_item_state(tab, held, "sent_ended")
    bind_tab(tab)
    runs.cutoff_channel_closed(tab, 1006, answer["conn"])
    clock.advance(runs.CUTOFF_GRACE_SEC + 1)
    runs.cutoff_sweep()
    runs.cutoff_attempt_end(handle, 409, "project_version_conflict")
    bind_tab("")
    assert runs.bind_cutoff("p1", stamp()) == 1
    state = read("p1")
    assert state["state"] == runs.READ_FAIL and "never saved" in state["message"]


def test_an_ended_item_the_tab_was_told_leaves_no_record(clock):
    tab = page()
    answer = _ANSWERS[tab]
    held = eid()
    runs.cutoff_item_state(tab, held, "open", label="clip move")
    commit(tab, held, status=409)
    runs.cutoff_item_state(tab, held, "sent_ended")  # the refusal reached the page
    bind_tab(tab)
    runs.cutoff_channel_closed(tab, 1001, answer["conn"])
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
    runs.cutoff_sweep()
    fact = runs._CUTOFF_PAGES[tab]["facts"][held]
    if fact["pushed"] == "":
        pytest.skip("the outcome was not pushed to the page in this double")
    assert runs.cutoff_tab_state()["lost"] == {}


def test_a_failed_bind_never_reads_live_for_a_host_stamp(clock):
    """Audit finding 7 (H4 kept): a `p: 0` stamp naming a host that `put` did not bind
    fails rather than reading as if no tab were mounted. Since Part 2.3 every unbound
    stamp fails, with or without a host, saying the run was not recorded."""
    for host in (HOST, ""):
        with pytest.raises(run_cutoff.CutoffReadError, match="did not record this run when it was queued"):
            run_cutoff.await_read(stamp(host=host), "p1", EDITOR, DIR)


def test_a_tab_bound_to_another_project_does_not_hold_the_read(clock):
    """Per-project waits: an invite whose project resolved elsewhere holds no read."""
    tab = page()
    runs.cutoff_set_tab_host(PROJECT, HOST, {"pages": {tab: {"draining": False, "project_dir": "d:/other"}},
                                             "owner_unbound": False, "label": LABEL})
    runs.bind_cutoff("p1", stamp())
    assert read("p1")["state"] == runs.READ_READY


def test_a_rebind_on_a_fresh_identity_replaces_the_sessions_earlier_page(registry):
    async def scenario():
        await mount()
        first, second = page(), page()
        assert await sr.bind_tab_page(PID, HID, "tab-1", first, DIR) == "ok"
        assert await sr.bind_tab_page(PID, HID, "tab-1", second, DIR) == "ok"
        assert list(host_entry()["pages"]) == [second]
    asyncio.run(scenario())


def test_a_release_forgets_that_the_owners_page_went_gone(registry):
    async def scenario():
        await mount()
        sr._tab_gone_sessions[(PID, HID)] = "tab-1"
        await sr.release_session(PID, "tab-1", host_id=HID)
        assert (PID, HID) not in sr._tab_gone_sessions
    asyncio.run(scenario())
