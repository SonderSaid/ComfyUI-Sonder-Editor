"""Run Marks the Cutoff, Phase 1b.3: a mounted tab's own View pane Run.

The tab names what the run needs (the Controls changes it posted, the widget
revision it reached) and the cutoff submission it sealed its edits under. The
server holds the request, and the submission, until the canvas has what it needs;
it never times a request out. The canvas page that claims it is invited into the
tab's submission and joins it with its own edits when it posts the run. An owner
change refuses a waiting request; the tab's own reload, a duplicate of it and a
re-home keep it. Only the claiming page reports; only the owner tab cancels.

Plan: `Memories/plans/run-cutoff-phase1b-2026-12.md`, Part 1b.3.
"""

import asyncio
import copy
import types
import time as real_time
import uuid

import pytest

from server import sdk_runs as runs
from server import write_request
from server import session_registry as sr
from test_control_descriptors import describe
from test_sdk_controls_routes import prompt

PID, NODE = "ZZ-mounted-run-20261208", "7"
HID = "canvas-page:wf-tab:7"
CANVAS, TAB, SECRET = "canvas-1", "tab-1", "s" * 64
REQ = "aaaaaaaa-1111-4111-8111-00000000000{}"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    runs.reset_for_tests()
    c = Clock()
    monkeypatch.setattr(runs, "time", types.SimpleNamespace(time=c.time, monotonic=c.time, sleep=real_time.sleep))
    yield c
    runs.reset_for_tests()


@pytest.fixture
def registry(monkeypatch, clock):
    for name in ("_sessions", "_canvas_hosts", "_handoffs", "_tab_reclaims", "_widget_state", "_widget_sources",
                 "_controls_relay", "_tab_pages", "_run_requests", "_tab_gone_sessions", "_widget_revs",
                 "_controls_confirmed"):
        monkeypatch.setattr(sr, name, {})
    monkeypatch.setattr(sr, "_lock", asyncio.Lock())
    monkeypatch.setattr(sr, "_sdk_secret_for_host", None)
    events = []
    monkeypatch.setattr(sr, "schedule_project_event", lambda p, e: events.append(copy.deepcopy(e)))

    async def broadcast(p, e):
        events.append(copy.deepcopy(e))

    monkeypatch.setattr(sr, "broadcast_project_event", broadcast)
    return events


def run(coro):
    return asyncio.run(coro)


def page():
    return runs.cutoff_hello("", "", ())["page_id"]


async def mount(session=TAB, secret=SECRET):
    assert (await sr.register_canvas_host(PID, NODE, CANVAS, host_id=HID))["ok"]
    info = {"host_id": HID, "source_node_id": NODE, "browser_instance_id": "w"}
    assert (await sr.claim_session(PID, "fs", "fullscreen", info))["ok"]
    token = (await sr.create_handoff(PID, "fs", host_id=HID))["token"]
    assert (await sr.claim_session(PID, session, "tab", info, handoff_token=token, reclaim_secret=secret))["ok"]


async def tab_submission(session=TAB):
    """The tab's page, bound, and a cutoff id issued to it (what `seal()` names)."""
    tab_page = runs.cutoff_hello("", "", ())
    assert await sr.bind_tab_page(PID, HID, session, tab_page["page_id"], "d:\\p") == "ok"
    return tab_page["page_id"], tab_page["ids"][0]


def post(n, session=TAB, needs=None, cutoff=None):
    return sr.post_run_request(PID, HID, session, REQ.format(n), "4", needs=needs, cutoff=cutoff)


def claim(canvas_page, rev=0, **kw):
    return sr.claim_run_requests(PID, HID, CANVAS, page_id=canvas_page, widget_rev=rev, **kw)


def publication(seq, applied=(), rejected=()):
    return {"view": describe(prompt()), "view_seq": seq, "prompt_hash": f"hash-{seq}",
            "applied": list(applied), "rejected": list(rejected)}


# -- what the run needs -----------------------------------------------------------------

def test_a_run_waits_for_its_controls_changes_then_claims(registry):
    async def scenario():
        await mount()
        canvas = page()
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(1)))["ok"]
        rid = (await sr.post_control_changes(PID, HID, TAB, {"binding:steps:value": "30"}))["request_id"]
        posted = await post(1, needs={"widget_rev": 0, "controls": [rid]})
        held = await claim(canvas)
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(2, [rid])))["ok"]
        # The tab's receipt consumes the relay outcome; the ring still answers.
        sr._controls_relay[(PID, HID)]["outcomes"].clear()
        claimed = await claim(canvas)
        return posted, held, claimed

    posted, held, claimed = run(scenario())
    assert posted["state"] == "pending" and posted["waiting"] == "changes"
    assert held == {"ok": True, "requests": [], "relay_now": [REQ.format(1)]}
    assert [r["request_id"] for r in claimed["requests"]] == [REQ.format(1)]


def test_a_refused_lost_or_unapplied_change_refuses_the_run_with_its_reason(registry):
    async def scenario():
        await mount()
        canvas = page()
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(1)))["ok"]
        refused = (await sr.post_control_changes(PID, HID, TAB, {"binding:steps:value": "30"}))["request_id"]
        stuck = (await sr.post_control_changes(PID, HID, TAB, {"binding:steps:value": "31"}))["request_id"]
        await post(1, needs={"widget_rev": 0, "controls": [refused]})
        await post(2, needs={"widget_rev": 0, "controls": ["f" * 32]})
        await post(3, needs={"widget_rev": 0, "controls": [stuck]})
        rows = [{"request_id": refused, "target": "binding:steps:value", "reason": "Out of range"}]
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(2, rejected=rows)))["ok"]
        first = await claim(canvas)
        last = await claim(canvas, not_applied=REQ.format(3))
        answers = [await post(n, needs={"widget_rev": 0, "controls": []}) for n in (1, 2, 3)]
        other = await sr.post_run_request(PID, HID, "someone", REQ.format(1), "4")
        return first, last, answers, other

    first, last, answers, other = run(scenario())
    assert first["requests"] == [] and first["relay_now"] == [REQ.format(3)]
    assert last == {"ok": True, "requests": []}
    assert answers[0]["code"] == "controls_rejected"
    assert answers[0]["change"] == {"target": "binding:steps:value", "reason": "Out of range"}
    assert answers[1]["code"] == "controls_unknown" and answers[2]["code"] == "controls_not_applied"
    assert other["code"] == "not_owner"


def test_needs_are_validated():
    async def scenario():
        return [await sr.post_run_request(PID, HID, TAB, REQ.format(1), "4", needs=needs)
                for needs in ({"widget_rev": -1, "controls": []}, {"widget_rev": 0, "controls": ["nope"]},
                              {"widget_rev": 0, "controls": ["a" * 32] * 129}, "x")]

    assert {r["code"] for r in run(scenario())} == {"invalid_needs"}


def test_a_claim_behind_the_needed_revision_brings_the_whole_widget_state(registry):
    async def scenario():
        await mount()
        canvas = page()
        await sr.update_widget_state(PID, NODE, TAB, {"selection_end": 9}, host_id=HID)
        rev = sr._widget_revs[(PID, HID)]
        await post(1, needs={"widget_rev": rev, "controls": []})
        await post(2, needs={"widget_rev": rev, "controls": []})
        behind = await claim(canvas, rev=rev - 1)
        await sr.report_run_request(PID, HID, CANVAS, REQ.format(1), {"state": "refused", "code": "x"}, page_id=canvas)
        current = await claim(canvas, rev=rev)
        return rev, behind, current

    rev, behind, current = run(scenario())
    assert rev >= 1
    state = behind["requests"][0]["widget_state"]
    assert state["rev"] == rev and state["values"]["selection_end"] == 9
    assert "widget_state" not in current["requests"][0]


# -- the cutoff submission --------------------------------------------------------------

def test_the_tabs_submission_is_held_while_the_request_waits_and_joined_by_the_claimer(registry):
    async def scenario():
        await mount()
        canvas = page()
        _tab_page, sub = await tab_submission()
        posted = await post(1, cutoff={"submission": sub})
        held = runs.cutoff_held(sub)
        claimed = await claim(canvas)
        joined = runs.cutoff_join(canvas, sub, [])
        again = runs.cutoff_join(canvas, sub, [])
        await sr.report_run_request(PID, HID, CANVAS, REQ.format(1), {"state": "refused", "code": "x"}, page_id=canvas)
        return sub, posted, held, claimed, joined, again, runs.cutoff_held(sub)

    sub, posted, held, claimed, joined, again, after = run(scenario())
    assert posted["state"] == "pending" and held == 1
    assert claimed["requests"][0]["cutoff"] == {"submission": sub}
    assert joined == "ok" and again == "not_invited"
    assert after == 0


def test_a_submission_not_issued_to_the_tabs_bound_page_is_refused(registry):
    async def scenario():
        await mount()
        await tab_submission()
        stranger = runs.cutoff_hello("", "", ())["ids"][0]
        return await post(1, cutoff={"submission": stranger}), await post(2, cutoff={"submission": "bad"})

    stranger, bad = run(scenario())
    assert stranger["code"] == "cutoff_not_issued" and bad["code"] == "cutoff_not_issued"


def test_a_claimer_that_never_lists_fails_the_read_after_30_s_with_canvas_words(registry, clock):
    async def scenario():
        await mount()
        canvas = page()
        tab_page, sub = await tab_submission()
        # The tab's own list, sealed before the post; its edit then saves.
        edit_id = str(uuid.uuid4())
        assert runs.cutoff_items(tab_page, sub, [{"id": edit_id, "kind": "write", "label": "clip move",
                                                  "state": "sent", "project_dir": "d:/p", "project": PID}]) == "ok"
        parsed = write_request.parse_edit(edit_id, tab_page, None, None)
        runs.cutoff_attempt_end(runs.cutoff_attempt_begin(parsed), 200)
        runs.record_edit_committed(parsed, runs.COMMIT_SAVED)
        await post(1, cutoff={"submission": sub})
        await claim(canvas)
        return sub, canvas

    sub, canvas = run(scenario())
    stamp = {"5": {"class_type": "SonderEditor", "inputs": {"project": PID},
                   "_meta": {"sonder_cutoff": {"id": sub, "p": 1, "h": HID}}}}
    runs.bind_cutoff("p1", stamp)
    clock.now += runs.CUTOFF_TAB_ASK_TIMEOUT_SEC - 1
    assert runs.cutoff_read_state("p1", "5", "d:/p")["state"] == runs.READ_WAIT
    clock.now += 2
    state = runs.cutoff_read_state("p1", "5", "d:\\p")
    assert state["state"] == runs.READ_FAIL
    assert "ComfyUI page did not list its edits" in state["message"]


def test_a_claimer_invite_is_never_asked_or_restated(registry):
    seen = []
    runs.add_cutoff_listener(seen.append)

    async def scenario():
        await mount()
        canvas = page()
        _tab_page, sub = await tab_submission()
        await post(1, cutoff={"submission": sub})
        await claim(canvas)
        return canvas

    canvas = run(scenario())
    assert not [e for e in seen if e["type"] == "join_ask" and e["page_id"] == canvas]
    assert runs._open_asks_locked(canvas) == []


# -- owners -----------------------------------------------------------------------------

def test_the_tabs_reload_keeps_a_waiting_request_and_another_owner_refuses_it(registry):
    async def scenario():
        await mount()
        await post(1)
        # A plain release of a tab keeps its reload window.
        assert (await sr.release_session(PID, TAB, host_id=HID))["ok"]
        during = sr._run_requests[(PID, HID)][REQ.format(1)]["state"]
        info = {"host_id": HID, "source_node_id": NODE, "browser_instance_id": "w"}
        reloaded = await sr.claim_session(PID, "tab-2", "tab", info, reclaim_secret=SECRET)
        kept = await sr.post_run_request(PID, HID, "tab-2", REQ.format(1), "4")
        # The user opens the Editor on the canvas: another owner.
        assert (await sr.release_session(PID, "tab-2", host_id=HID))["ok"]
        assert (await sr.claim_session(PID, "fs-2", "fullscreen", info))["ok"]
        refused = sr._run_requests[(PID, HID)][REQ.format(1)]["outcome"]
        return during, reloaded, kept, refused

    during, reloaded, kept, refused = run(scenario())
    assert during == "pending" and reloaded["ok"] and kept["state"] == "pending"
    assert refused == {"state": "refused", "code": "owner_changed"}


def test_cancel_is_the_owner_tabs_and_only_while_waiting(registry):
    async def scenario():
        await mount()
        canvas = page()
        _tab_page, sub = await tab_submission()
        await post(1, cutoff={"submission": sub})
        await post(2)
        stranger = await sr.cancel_run_request(PID, HID, CANVAS, REQ.format(1))
        cancelled = await sr.cancel_run_request(PID, HID, TAB, REQ.format(1))
        again = await sr.cancel_run_request(PID, HID, TAB, REQ.format(1))
        await claim(canvas)
        late = await sr.cancel_run_request(PID, HID, TAB, REQ.format(2))
        answer = await post(1)
        return stranger, cancelled, again, late, answer, runs.cutoff_held(sub)

    stranger, cancelled, again, late, answer, held = run(scenario())
    assert stranger["code"] == "not_owner"
    assert cancelled["ok"] and again["code"] == "already_ended" and late["code"] == "already_claimed"
    assert answer["state"] == "cancelled" and held == 0


def test_only_the_claiming_page_reports(registry):
    async def scenario():
        await mount()
        canvas, other = page(), page()
        await post(1)
        await claim(canvas)
        wrong = await sr.report_run_request(PID, HID, CANVAS, REQ.format(1), {"state": "queued", "prompt_id": "p"},
                                            page_id=other)
        right = await sr.report_run_request(PID, HID, CANVAS, REQ.format(1), {"state": "queued", "prompt_id": "p"},
                                            page_id=canvas)
        return wrong, right

    wrong, right = run(scenario())
    assert wrong["code"] == "not_claimer" and right == {"ok": True}


def test_a_waiting_request_never_ages_out_and_says_what_it_waits_for(registry, monkeypatch):
    async def scenario():
        await mount()
        await post(1)
        sr._run_requests[(PID, HID)][REQ.format(1)]["created"] -= sr.RUN_REQUESTS_RETENTION_SEC * 10
        sr._sweep_run_requests_locked([])
        turn = await post(1)
        monkeypatch.setattr(sr, "_host_gone", lambda host: True)
        gone = await post(1)
        # Found live: the canvas switched to another workflow. The waiting request
        # is still answered; only a new one needs a connected canvas.
        sr._canvas_hosts.pop((PID, HID))
        away = await post(1)
        new = await post(2)
        stranger = await sr.post_run_request(PID, HID, "someone", REQ.format(1), "4")
        return turn, gone, away, new, stranger

    turn, gone, away, new, stranger = run(scenario())
    assert turn["state"] == "pending" and turn["waiting"] == "turn"
    assert gone["waiting"] == "canvas"
    assert away["state"] == "pending" and away["waiting"] == "canvas"
    assert new["code"] == "canvas_host_disconnected" and stranger["code"] == "canvas_host_disconnected"


# -- audit fixes (2026-12-08) -------------------------------------------------------------

def test_the_tabs_own_row_answers_whatever_the_owner_gate_says(registry, monkeypatch):
    """Audit M1: a laptop that slept orphans the tab's owner, or a duplicate of the
    tab took over; the row still waits, so the tab's follow-up reads it."""
    async def scenario():
        await mount()
        await post(1)
        monkeypatch.setattr(sr, "_controls_gate_locked", lambda *a, **k: "session_orphaned")
        own = await sr.post_run_request(PID, HID, TAB, REQ.format(1), "4", follow=True)
        stranger = await sr.post_run_request(PID, HID, "someone", REQ.format(1), "4", follow=True)
        new = await post(2)
        return own, stranger, new

    own, stranger, new = run(scenario())
    assert own["ok"] and own["state"] == "pending"
    assert stranger == {"ok": False, "code": "session_orphaned"}
    assert new == {"ok": False, "code": "session_orphaned"}


def test_a_duplicate_tab_that_takes_over_keeps_the_waiting_run(registry):
    """Audit L4: the duplicate shares the reload secret, so the same lineage."""
    async def scenario():
        await mount()
        await post(1)
        info = {"host_id": HID, "source_node_id": NODE, "browser_instance_id": "w"}
        took = await sr.claim_session(PID, "tab-dup", "tab", info, reclaim_secret=SECRET)
        old_tab = await sr.post_run_request(PID, HID, TAB, REQ.format(1), "4", follow=True)
        return took, old_tab, sr._run_requests[(PID, HID)][REQ.format(1)]["state"]

    took, old_tab, state = run(scenario())
    assert took["ok"]
    assert state == "pending" and old_tab["state"] == "pending"


def test_a_follow_up_never_creates_a_row(registry):
    """Audit L5: a row pruned before the follow-up does not run a second time."""
    async def scenario():
        await mount()
        lost = await sr.post_run_request(PID, HID, TAB, REQ.format(1), "4", follow=True)
        return lost, dict(sr._run_requests)

    lost, rows = run(scenario())
    assert lost == {"ok": False, "code": "unknown_request"} and rows == {}


def test_a_report_after_a_rehome_finds_the_row_where_it_moved(registry):
    """Audit L1: Save As after the claim moves the row; the canvas reports under
    the key it claimed from."""
    async def scenario():
        await mount()
        canvas = page()
        await post(1)
        await claim(canvas)
        new = (PID, "canvas-page-2:wf-tab:7")
        sr._canvas_hosts[new] = {"project_id": PID, "host_id": new[1], "workflow_path": "workflows/Mine.json"}
        sr._move_owner_locked((PID, HID), new, [], trigger="test")
        reported = await sr.report_run_request(PID, HID, CANVAS, REQ.format(1),
                                               {"state": "refused", "code": "workflow_changed"}, page_id=canvas)
        return reported, sr._run_requests[new][REQ.format(1)]["outcome"]

    reported, outcome = run(scenario())
    assert reported == {"ok": True}
    assert outcome == {"state": "refused", "code": "workflow_changed"}


def test_a_rehome_raises_a_waiting_runs_widget_need_and_moves_the_ring(registry):
    """Audit L4: the moved values are a new revision at the new key."""
    async def scenario():
        await mount()
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(1)))["ok"]
        rid = (await sr.post_control_changes(PID, HID, TAB, {"binding:steps:value": "30"}))["request_id"]
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(2, [rid])))["ok"]
        await sr.update_widget_state(PID, NODE, TAB, {"scene_id": "s1"}, host_id=HID)
        before = sr._widget_revs[(PID, HID)]
        await post(1, needs={"widget_rev": before, "controls": [rid]})
        new = (PID, "canvas-page-2:wf-tab:7")
        sr._canvas_hosts[new] = {"project_id": PID, "host_id": new[1], "workflow_path": "workflows/Mine.json"}
        sr._move_owner_locked((PID, HID), new, [], trigger="test")
        return before, sr._widget_revs[new], sr._run_requests[new][REQ.format(1)]["needs"], sr._controls_confirmed

    before, after, needs, ring = run(scenario())
    assert after == before + 1 and needs["widget_rev"] == after
    assert (PID, HID) not in ring and list(ring[(PID, "canvas-page-2:wf-tab:7")]) == needs["controls"]


def test_a_need_above_the_servers_revision_is_clamped(registry):
    """A server restart resets revisions while the tab keeps its highest."""
    async def scenario():
        await mount()
        await post(1, needs={"widget_rev": 50, "controls": []})
        return sr._run_requests[(PID, HID)][REQ.format(1)]["needs"]["widget_rev"], sr._widget_revs.get((PID, HID), 0)

    need, current = run(scenario())
    assert need == current


def test_a_claim_in_the_tabs_reload_window_brings_the_tabs_values(registry):
    """Audit M2(d): the release cleared the shared state; the values wait in the
    reclaim record, and the run needs them."""
    async def scenario():
        await mount()
        canvas = page()
        await sr.update_widget_state(PID, NODE, TAB, {"scene_id": "s1"}, host_id=HID)
        await post(1, needs={"widget_rev": sr._widget_revs[(PID, HID)], "controls": []})
        assert (await sr.release_session(PID, TAB, host_id=HID))["ok"]
        return await claim(canvas)

    claimed = run(scenario())
    state = claimed["requests"][0]["widget_state"]
    assert state["values"].get("scene_id") == "s1" and state["rev_epoch"] == sr.WIDGET_REV_EPOCH


def test_a_relay_outcome_a_waiting_run_needs_wakes_the_canvas_and_follow_ups_nudge_it(registry):
    """Audit L2."""
    async def scenario():
        await mount()
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(1)))["ok"]
        rid = (await sr.post_control_changes(PID, HID, TAB, {"binding:steps:value": "30"}))["request_id"]
        await post(1, needs={"widget_rev": 0, "controls": [rid]})
        registry.clear()
        assert (await sr.publish_controls_view(PID, HID, CANVAS, publication(2, [rid])))["ok"]
        woke = [e["type"] for e in registry]
        registry.clear()
        await sr.post_run_request(PID, HID, TAB, REQ.format(1), "4", follow=True)
        early = [e["type"] for e in registry]
        sr._run_requests[(PID, HID)][REQ.format(1)]["created"] -= sr.RUN_REQUEST_NUDGE_SEC
        await sr.post_run_request(PID, HID, TAB, REQ.format(1), "4", follow=True)
        nudged = [e["type"] for e in registry]
        return woke, early, nudged

    woke, early, nudged = run(scenario())
    assert "run_requests_pending" in woke
    assert "run_requests_pending" not in early and "run_requests_pending" in nudged


def test_the_cancel_route_is_origin_guarded_and_the_owner_tabs(registry, monkeypatch):
    """Audit L4: the DELETE route itself, through the real security middleware."""
    import importlib
    from types import SimpleNamespace

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    import server
    from server import routes

    monkeypatch.setattr(server, "PromptServer", SimpleNamespace(instance=SimpleNamespace(routes=web.RouteTableDef())),
                        raising=False)
    module = importlib.reload(routes)
    monkeypatch.setattr(module, "remember_event_loop", lambda: None)
    app = web.Application(middlewares=[module._sonder_security_middleware])
    for route in module.routes:
        if route.path.startswith("/sonder-editor/project/{project_id}/runs/requests"):
            app.router.add_route(route.method, route.path, route.handler)

    async def scenario():
        await mount()
        await post(1)
        path = f"/sonder-editor/project/{PID}/runs/requests/{REQ.format(1)}"
        async with TestClient(TestServer(app)) as client:
            evil = await client.delete(path, params={"host_id": HID, "session_id": TAB},
                                       headers={"Origin": "https://evil.invalid"})
            stranger = await client.delete(path, params={"host_id": HID, "session_id": "someone"})
            owner = await client.delete(path, params={"host_id": HID, "session_id": TAB})
            again = await client.delete(path, params={"host_id": HID, "session_id": TAB})
            return evil.status, stranger.status, owner.status, await owner.json(), again.status

    evil, stranger, owner, body, again = run(scenario())
    assert evil == 403 and stranger == 403
    assert owner == 200 and body["ok"] and again == 409
