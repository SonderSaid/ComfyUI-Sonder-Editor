"""A mounted tab belongs to one canvas node in one workflow, and follows that
workflow to a reopened canvas (Run cutoff Phase 1b.1, bugs A, B and C)."""

import asyncio
import copy

import pytest

from server import session_registry as sr

PID, NODE, ROOT = "ZZ-rehome", "1", "root-graph-1"
SECRET = "s" * 64


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    for name in ("_sessions", "_canvas_hosts", "_handoffs", "_tab_reclaims", "_widget_state",
                 "_widget_sources", "_controls_relay", "_run_requests", "_last_release",
                 "_page_first_seen", "_page_last_seen", "_page_seen_at"):
        monkeypatch.setattr(sr, name, {})
    monkeypatch.setattr(sr, "_lock", asyncio.Lock())
    monkeypatch.setattr(sr, "_sdk_secret_for_host", None)
    events = []
    monkeypatch.setattr(sr, "schedule_project_event", lambda p, e: events.append((p, copy.deepcopy(e))))

    async def broadcast(p, e):
        events.append((p, copy.deepcopy(e)))

    monkeypatch.setattr(sr, "broadcast_project_event", broadcast)
    return events


def run(coro):
    return asyncio.run(coro)


def host_id(page, wf):
    return f"{page}:{wf}:{NODE}"


def wf_info(page, wf, path, open_tabs=None):
    return {"workflow_path": path, "canvas_instance_id": page, "workflow_tab_id": wf,
            "open_workflow_tab_ids": list(open_tabs if open_tabs is not None else [wf])}


async def register(page, wf, path, session=None, open_tabs=None, project=PID, root=ROOT):
    return await sr.register_canvas_host(project, NODE, session or f"fs-{page}-{wf}", root, "label",
                                         host_id=host_id(page, wf),
                                         workflow_info=wf_info(page, wf, path, open_tabs))


async def mount(page, wf, path, tab_session="tab-1", open_tabs=None, secret=SECRET):
    """A canvas registers, opens the editor, seeds, hands off; the tab claims."""
    hid = host_id(page, wf)
    await register(page, wf, path, open_tabs=open_tabs)
    fs = f"fs-{page}-{wf}"
    assert (await sr.claim_session(PID, fs, "fullscreen", {"host_id": hid, "source_node_id": NODE}))["ok"]
    await sr.seed_widget_state(PID, NODE, fs, {"scene_id": "s1", "selection_start": 4}, host_id=hid)
    token = (await sr.create_handoff(PID, fs, host_id=hid))["token"]
    claim = await sr.claim_session(PID, tab_session, "tab",
                                   {"host_id": hid, "source_node_id": NODE, "browser_instance_id": "w"},
                                   handoff_token=token, reclaim_secret=secret)
    assert claim["ok"]
    return hid


async def owner_at(hid):
    return await sr.get_owner(PID, host_id=hid)


def of_type(events, kind):
    return [e for _, e in events if e.get("type") == kind]


# ── C: the tab follows its workflow to a reopened canvas ───────────────────

def test_one_candidate_moves_everything_it_owns(registry):
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        sr._run_requests[(PID, old)] = {"r1": {"state": "pending"}}
        await sr.update_widget_state(PID, NODE, "tab-1", {"selection_end": 9}, host_id=old)
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        registry.clear()
        await register("pageB", "wf9", "workflows/a.json")
        new = host_id("pageB", "wf9")
        owner = await owner_at(new)
        assert owner and owner["host_mode"] == "tab" and owner["session_tag"] == sr.session_tag("tab-1")
        assert await owner_at(old) is None
        assert (await sr.get_widget_state(PID, NODE, host_id=new))["state"]["selection_end"] == 9
        assert (PID, new) in sr._tab_reclaims and (PID, old) not in sr._tab_reclaims
        assert sr._run_requests[(PID, new)] == {"r1": {"state": "pending"}}
        assert sr._sessions[(PID, new)]["former_host_ids"] == [old]
        assert sr._sessions[(PID, new)]["anchor"]["canvas_instance_id"] == "pageB"
        moved = of_type(registry, "session_rehomed")
        assert moved == [{"type": "session_rehomed", "project_id": PID, "old_host_id": old,
                          "new_host_id": new, "source_node_id": NODE}]
        # The tab hears the move first, then the owner at its new key.
        kinds = [e.get("type") for _, e in registry]
        assert kinds.index("session_rehomed") < kinds.index("session_changed")
    run(scenario())


def test_the_old_key_answers_rehomed_not_released():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a.json")
        new = host_id("pageB", "wf9")
        beat = await sr.heartbeat_session(PID, "tab-1", host_id=old, source_node_id=NODE)
        assert beat["code"] == "rehomed" and beat["host_id"] == new
        publish = await sr.update_widget_state(PID, NODE, "tab-1", {"selection_end": 3}, host_id=old)
        assert publish["ok"] is False and publish["code"] == "rehomed" and publish["rehomed_host_id"] == new
        assert (await sr.heartbeat_session(PID, "tab-1", host_id=new, source_node_id=NODE))["ok"]
    run(scenario())


def test_a_live_old_host_keeps_its_tab():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await register("pageB", "wf9", "workflows/a.json")
        assert (await owner_at(old))["host_mode"] == "tab"
        assert await owner_at(host_id("pageB", "wf9")) is None
    run(scenario())


def test_a_host_in_its_departure_grace_counts_as_gone(monkeypatch):
    async def scenario():
        monkeypatch.setattr(sr, "CANVAS_HOST_DEPARTURE_GRACE_SECONDS", 0.2)
        old = await mount("pageA", "wf1", "workflows/a.json")
        leaving = asyncio.create_task(sr.unregister_departed_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old))
        await asyncio.sleep(0.05)
        await register("pageB", "wf9", "workflows/a.json")
        assert (await owner_at(host_id("pageB", "wf9")))["host_mode"] == "tab"
        await leaving
    run(scenario())


def test_the_same_page_reregistering_in_its_grace_keeps_the_tab(monkeypatch):
    async def scenario():
        monkeypatch.setattr(sr, "CANVAS_HOST_DEPARTURE_GRACE_SECONDS", 0.2)
        old = await mount("pageA", "wf1", "workflows/a.json")
        leaving = asyncio.create_task(sr.unregister_departed_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old))
        await asyncio.sleep(0.05)
        await register("pageA", "wf1", "workflows/a.json", session="fs-pageA-wf1-b")
        await leaving
        assert (await owner_at(old))["host_mode"] == "tab"
        stored = sr._canvas_hosts[(PID, old)]
        assert stored["session_id"] == "fs-pageA-wf1-b" and not stored.get("departing")
    run(scenario())


def test_eviction_retries_the_rehome(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        old = await mount("pageA", "wf1", "workflows/a.json")
        # Page A stops answering (a crash, a sleeping laptop); page B opens later.
        clock[0] += 5
        await register("pageB", "wf9", "workflows/a.json")
        assert await owner_at(host_id("pageB", "wf9")) is None
        clock[0] += sr.CANVAS_HOST_TTL_SECONDS - 5
        await sr.refresh_canvas_host(PID, host_id("pageB", "wf9"), NODE, "fs-pageB-wf9")
        await sr.heartbeat_session(PID, "tab-1", host_id=old, source_node_id=NODE)
        clock[0] += 10
        await sr.sweep_stale_sessions_once()
        assert (await owner_at(host_id("pageB", "wf9")))["host_mode"] == "tab"
    run(scenario())


def test_an_owner_at_the_new_key_blocks_the_move():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        new = host_id("pageB", "wf9")
        await register("pageB", "wf9", "workflows/a.json")
        assert (await sr.claim_session(PID, "fs-pageB-wf9", "fullscreen", {"host_id": new, "source_node_id": NODE}))["ok"]
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        assert (await owner_at(old))["host_mode"] == "tab"
        assert (await owner_at(new))["host_mode"] == "fullscreen"
    run(scenario())


def test_another_graph_or_node_never_takes_the_tab():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a.json", root="another-graph")
        assert await owner_at(host_id("pageB", "wf9")) is None
        assert (await owner_at(old))["host_mode"] == "tab"
    run(scenario())


# ── B: a tab never moves into another workflow ─────────────────────────────

def test_a_workflow_still_open_on_its_own_page_holds_its_tab():
    async def scenario():
        # The same JSON opened twice on one page: one root graph id, two workflow tabs.
        old = await mount("pageA", "wf1", "workflows/a.json", open_tabs=["wf1", "wf2"])
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageA", "wf2", "workflows/b.json", open_tabs=["wf1", "wf2"])
        assert await owner_at(host_id("pageA", "wf2")) is None
        assert (await owner_at(old))["host_mode"] == "tab"
        assert await sr.get_stranded_tabs(PID, host_id("pageA", "wf2"), NODE) == []
    run(scenario())


def test_a_page_showing_another_projects_editor_still_holds_the_tab(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        old = await mount("pageA", "wf1", "workflows/a.json", open_tabs=["wf1", "wf5"])
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageA", "wf5", "workflows/other.json", project="ZZ-other", open_tabs=["wf1", "wf5"])
        # Another page with the same file: still not taken, its own page has it open.
        clock[0] += 1
        await register("pageB", "wf9", "workflows/a.json")
        assert await owner_at(host_id("pageB", "wf9")) is None
        # The workflow tab closes on page A. Page B was open all along: it offers the
        # tab, it does not take it.
        clock[0] += 1
        await sr.refresh_canvas_host("ZZ-other", host_id("pageA", "wf5"), NODE, "fs-pageA-wf5",
                                     workflow_info=wf_info("pageA", "wf5", "workflows/other.json", ["wf5"]))
        assert await owner_at(host_id("pageB", "wf9")) is None
        assert len(await sr.get_stranded_tabs(PID, host_id("pageB", "wf9"), NODE)) == 1
        # The file opened again on page A itself: the tab follows it there.
        clock[0] += 1
        await register("pageA", "wf6", "workflows/a.json", open_tabs=["wf5", "wf6"])
        assert (await owner_at(host_id("pageA", "wf6")))["host_mode"] == "tab"
    run(scenario())


def test_a_copy_saved_under_another_name_is_offered_not_taken():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a-copy.json")
        new = host_id("pageB", "wf9")
        assert await owner_at(new) is None
        stranded = await sr.get_stranded_tabs(PID, new, NODE)
        assert [t["workflow_label"] for t in stranded] == ["a"]
        assert (await sr.reconnect_tab(PID, new, "fs-pageB-wf9"))["ok"]
        owner = await owner_at(new)
        assert owner["host_mode"] == "tab" and owner["workflow_path"] == "workflows/a-copy.json"
    run(scenario())


def test_an_older_page_without_workflow_tabs_never_takes_a_tab():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        legacy = "uuid-1:" + NODE
        await sr.register_canvas_host(PID, NODE, "fs-legacy", ROOT, "label", host_id=legacy)
        assert await owner_at(legacy) is None
        assert await sr.get_stranded_tabs(PID, legacy, NODE) == []
    run(scenario())


def test_the_path_breaks_a_tie_and_reconnect_chooses_otherwise():
    async def scenario():
        one = await mount("pageA", "wf1", "workflows/one.json", tab_session="tab-1", open_tabs=["wf1", "wf2"])
        two = await mount("pageA", "wf2", "workflows/two.json", tab_session="tab-2", open_tabs=["wf1", "wf2"])
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=one)
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf2", host_id=two)
        # Page A is gone; page B shows "two": the file decides.
        await register("pageB", "wfB", "workflows/two.json")
        assert (await owner_at(host_id("pageB", "wfB")))["session_tag"] == sr.session_tag("tab-2")
        # Page C shows an unsaved copy: nothing moves, the card lists the one left.
        await register("pageC", "wfC", "workflows/Unsaved Workflow.json")
        c = host_id("pageC", "wfC")
        assert await owner_at(c) is None
        assert [t["workflow_label"] for t in await sr.get_stranded_tabs(PID, c, NODE)] == ["one"]
    run(scenario())


def test_reconnect_with_two_stranded_tabs_needs_the_users_choice():
    async def scenario():
        one = await mount("pageA", "wf1", "workflows/one.json", tab_session="tab-1", open_tabs=["wf1", "wf2"])
        two = await mount("pageA", "wf2", "workflows/two.json", tab_session="tab-2", open_tabs=["wf1", "wf2"])
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=one)
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf2", host_id=two)
        await register("pageC", "wfC", "workflows/Unsaved Workflow.json")
        c = host_id("pageC", "wfC")
        assert len(await sr.get_stranded_tabs(PID, c, NODE)) == 2
        assert (await sr.reconnect_tab(PID, c, "fs-pageC-wfC"))["code"] == "choose_tab"
        assert (await sr.reconnect_tab(PID, c, "someone-else", sr.session_tag("tab-1")))["code"] == "not_canvas_host"
        chosen = await sr.reconnect_tab(PID, c, "fs-pageC-wfC", sr.session_tag("tab-1"))
        assert chosen["ok"] and chosen["owner"]["session_tag"] == sr.session_tag("tab-1")
        assert (await sr.reconnect_tab(PID, c, "fs-pageC-wfC", sr.session_tag("tab-2")))["code"] == "owner_exists"
        assert (await owner_at(two))["session_tag"] == sr.session_tag("tab-2")
    run(scenario())


def test_reconnect_with_nothing_stranded_says_so():
    async def scenario():
        await register("pageC", "wfC", "workflows/a.json")
        assert (await sr.reconnect_tab(PID, host_id("pageC", "wfC"), "fs-pageC-wfC"))["code"] == "no_tab"
    run(scenario())


def test_a_tab_reloading_after_its_canvas_reopened_claims_and_follows():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        # The tab reloads (its beacon releases) while page A closes and page B opens.
        await sr.release_session(PID, "tab-1", host_id=old)
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a.json")
        claim = await sr.claim_session(PID, "tab-2", "tab", {"host_id": old, "source_node_id": NODE},
                                       reclaim_secret=SECRET)
        assert claim["ok"] and claim["host_id"] == host_id("pageB", "wf9")
        assert (await owner_at(host_id("pageB", "wf9")))["session_tag"] == sr.session_tag("tab-2")
    run(scenario())


def test_a_rename_on_the_live_page_moves_the_anchor():
    async def scenario():
        hid = await mount("pageA", "wf1", "workflows/a.json")
        await sr.refresh_canvas_host(PID, hid, NODE, "fs-pageA-wf1",
                                     workflow_info=wf_info("pageA", "wf1", "workflows/renamed.json"))
        assert sr._sessions[(PID, hid)]["anchor"]["workflow_path"] == "workflows/renamed.json"
        assert (await owner_at(hid))["workflow_path"] == "workflows/renamed.json"
    run(scenario())


# ── A: a released tab is told why ───────────────────────────────────────────

def test_force_release_names_its_reason_to_the_tab(registry):
    async def scenario():
        hid = await mount("pageA", "wf1", "workflows/a.json")
        registry.clear()
        await sr.release_session(PID, "fs-pageA-wf1", force=True, host_id=hid, source_node_id=NODE)
        changed = of_type(registry, "session_changed")
        assert changed and changed[-1]["owner"] is None and changed[-1]["reason"] == "force_release"
        beat = await sr.heartbeat_session(PID, "tab-1", host_id=hid, source_node_id=NODE)
        assert beat["code"] == "no_owner" and beat["reason"] == "force_release"
        # A new owner ends the reason.
        assert (await sr.claim_session(PID, "fs-pageA-wf1", "fullscreen", {"host_id": hid, "source_node_id": NODE}))["ok"]
        assert sr._last_release.get((PID, hid)) is None
    run(scenario())


def test_orphan_expiry_names_its_reason(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        hid = await mount("pageA", "wf1", "workflows/a.json")
        clock[0] += sr.SESSION_TTL_SECONDS + 1
        await sr.get_owner(PID, host_id=hid)
        assert sr._sessions[(PID, hid)]["status"] == "orphaned"
        clock[0] += sr.ORPHAN_TTL_SECONDS + 1
        beat = await sr.heartbeat_session(PID, "tab-1", host_id=hid, source_node_id=NODE)
        assert beat["code"] == "no_owner" and beat["reason"] == "orphan_expired"
    run(scenario())


# ── The seed rule: a canvas that (re)opens never seeds over a tab ──────────

def test_a_seed_never_replaces_a_tabs_values(registry):
    async def scenario():
        hid = await mount("pageA", "wf1", "workflows/a.json")
        await sr.update_widget_state(PID, NODE, "tab-1", {"scene_id": "s7", "selection_end": 30}, host_id=hid)
        registry.clear()
        # The canvas reloads: its graph still holds what the workflow saved.
        answer = await sr.seed_widget_state(PID, NODE, "fs-reloaded", {"scene_id": "s1", "selection_end": 0}, host_id=hid)
        assert answer["kept"] is True
        assert answer["state"]["scene_id"] == "s7" and answer["state"]["selection_end"] == 30
        assert (await sr.get_widget_state(PID, NODE, host_id=hid))["state"]["scene_id"] == "s7"
        assert of_type(registry, "widget_state_changed") == []
    run(scenario())


def test_without_a_tab_the_seed_replaces_as_before(registry):
    async def scenario():
        hid = host_id("pageA", "wf1")
        await register("pageA", "wf1", "workflows/a.json")
        await sr.seed_widget_state(PID, NODE, "fs", {"scene_id": "s1"}, host_id=hid)
        answer = await sr.seed_widget_state(PID, NODE, "fs", {"scene_id": "s2"}, host_id=hid)
        assert "kept" not in answer and answer["state"]["scene_id"] == "s2"
        assert of_type(registry, "widget_state_changed")
    run(scenario())


# ── What leaves the server ──────────────────────────────────────────────────

def test_no_rehome_answer_names_a_live_session(registry):
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json", tab_session="tab-secret-id")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a-copy.json", session="canvas-secret-id")
        new = host_id("pageB", "wf9")
        answers = [await sr.get_stranded_tabs(PID, new, NODE)]
        answers.append(await sr.reconnect_tab(PID, new, "canvas-secret-id"))
        answers.append(await sr.heartbeat_session(PID, "tab-secret-id", host_id=old, source_node_id=NODE))
        answers.append(await sr.update_widget_state(PID, NODE, "tab-secret-id", {"selection_end": 1}, host_id=old))
        answers.append(await sr.get_owner(PID, host_id=new))
        return answers

    answers = run(scenario())
    text = repr(answers) + repr([event for _, event in registry])
    for raw in ("tab-secret-id", "canvas-secret-id", SECRET):
        assert raw not in text, raw
    assert any(e.get("type") == "session_rehomed" for _, e in registry)


class _Request:
    def __init__(self, body=None, query=None):
        self.match_info = {"project_id": PID}
        self.query = query or {}
        self.remote = "127.0.0.1"
        self.headers = {"Host": "127.0.0.1:8188"}
        self._body = body or {}

    async def json(self):
        return self._body


def _route(monkeypatch, method, path):
    import importlib
    from types import SimpleNamespace

    from aiohttp import web

    import server
    from server import routes
    fake = SimpleNamespace(instance=SimpleNamespace(routes=web.RouteTableDef()))
    monkeypatch.setattr(server, "PromptServer", fake, raising=False)
    for route in importlib.reload(routes).routes:
        if route.method == method and route.path == path:
            return route.handler
    raise AssertionError(f"Route not found: {method} {path}")


def test_the_card_reads_stranded_tabs_and_reconnects_through_the_routes(monkeypatch):
    import json as _json
    read = _route(monkeypatch, "GET", "/sonder-editor/session/{project_id}")
    reconnect = _route(monkeypatch, "POST", "/sonder-editor/session/{project_id}/reconnect")

    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a-copy.json")
        new = host_id("pageB", "wf9")
        listed = _json.loads((await read(_Request(query={"host_id": new, "source_node_id": NODE}))).body)
        refused = await reconnect(_Request({"host_id": new, "session_id": "not-the-canvas"}))
        done = await reconnect(_Request({"host_id": new, "session_id": "fs-pageB-wf9",
                                         "owner_tag": listed["stranded"][0]["session_tag"]}))
        after = _json.loads((await read(_Request(query={"host_id": new, "source_node_id": NODE}))).body)
        return listed, refused, done, after

    listed, refused, done, after = run(scenario())
    assert listed["owner"] is None and [t["workflow_label"] for t in listed["stranded"]] == ["a"]
    assert refused.status == 409 and _json.loads(refused.body)["code"] == "not_canvas_host"
    assert done.status == 200
    assert after["owner"]["host_mode"] == "tab" and "stranded" not in after


# ── Audit fixes ─────────────────────────────────────────────────────────────

def test_a_page_already_open_does_not_take_the_tab_while_its_page_reloads(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        old = await mount("pageA", "wf1", "workflows/a.json")
        clock[0] += 1
        await register("pageB", "wf9", "workflows/a.json")
        new = host_id("pageB", "wf9")
        clock[0] += 1
        await sr.refresh_canvas_host(PID, old, NODE, "fs-pageA-wf1")
        # Page A reloads: its host leaves; an unrelated host leaves meanwhile.
        clock[0] += 1
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await sr.register_canvas_host("ZZ-other", NODE, "fs-x", "g", "label", host_id="pageX:wx:1",
                                      workflow_info=wf_info("pageX", "wx", "workflows/x.json"))
        await sr.unregister_canvas_host("ZZ-other", NODE, "fs-x", host_id="pageX:wx:1")
        assert await owner_at(new) is None and (await owner_at(old))["host_mode"] == "tab"
        # Page B can still take it on the user's click.
        assert len(await sr.get_stranded_tabs(PID, new, NODE)) == 1
        # Page A comes back with the same key: its tab is still there.
        clock[0] += 2
        await register("pageA", "wf1", "workflows/a.json", session="fs-pageA-wf1-reloaded")
        assert (await owner_at(old))["session_tag"] == sr.session_tag("tab-1")
    run(scenario())


def test_an_already_open_page_does_not_take_an_evicted_pages_tab(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        old = await mount("pageA", "wf1", "workflows/a.json")
        clock[0] += 1
        await register("pageB", "wf9", "workflows/a.json")
        clock[0] += 1
        await sr.refresh_canvas_host(PID, old, NODE, "fs-pageA-wf1")
        # Page A stops answering; page B keeps refreshing until A is evicted.
        for _ in range(4):
            clock[0] += sr.CANVAS_HOST_TTL_SECONDS / 3
            await sr.refresh_canvas_host(PID, host_id("pageB", "wf9"), NODE, "fs-pageB-wf9")
            await sr.heartbeat_session(PID, "tab-1", host_id=old, source_node_id=NODE)
        await sr.sweep_stale_sessions_once()
        assert (PID, old) not in sr._canvas_hosts
        assert await owner_at(host_id("pageB", "wf9")) is None
        assert len(await sr.get_stranded_tabs(PID, host_id("pageB", "wf9"), NODE)) == 1
    run(scenario())


def test_the_opening_page_stays_the_tabs_page_after_a_move():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a.json")
        owner = await owner_at(host_id("pageB", "wf9"))
        # Page B does not hold the tab's window: its card says Switch to the editor tab.
        assert owner["canvas_instance_id"] == "pageA"
        assert sr._sessions[(PID, host_id("pageB", "wf9"))]["anchor"]["canvas_instance_id"] == "pageB"
    run(scenario())


def test_a_tab_reloading_before_it_hears_of_its_move_reclaims_at_the_new_key():
    async def scenario():
        old = await mount("pageA", "wf1", "workflows/a.json")
        await sr.update_widget_state(PID, NODE, "tab-1", {"selection_end": 9}, host_id=old)
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old)
        await register("pageB", "wf9", "workflows/a.json")
        new = host_id("pageB", "wf9")
        assert (await owner_at(new))["host_mode"] == "tab"
        # The tab reloads: its beacon goes to the old key (nothing there), its claim too.
        await sr.release_session(PID, "tab-1", host_id=old)
        claim = await sr.claim_session(PID, "tab-2", "tab", {"host_id": old, "source_node_id": NODE},
                                       reclaim_secret=SECRET)
        assert claim["ok"] and claim["host_id"] == new
        assert (await owner_at(new))["session_tag"] == sr.session_tag("tab-2")
        assert sr._sessions[(PID, new)]["former_host_ids"] == [old]
        assert (await sr.get_widget_state(PID, NODE, host_id=new))["state"]["selection_end"] == 9
        # A wrong secret finds nothing.
        refused = await sr.claim_session(PID, "tab-3", "tab", {"host_id": old, "source_node_id": NODE},
                                         reclaim_secret="x" * 64)
        assert refused["ok"] is False and refused["code"] == "invalid_handoff"
    run(scenario())


def test_a_key_whose_tab_is_reloading_is_not_taken(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        old = await mount("pageA", "wf1", "workflows/a.json")
        # Page A stops answering; page B opens later and mounts its own tab.
        clock[0] += 5
        new = await mount("pageB", "wf9", "workflows/a.json", tab_session="tab-b", secret="b" * 64)
        await sr.release_session(PID, "tab-b", host_id=new)
        assert (PID, new) not in sr._sessions and sr._tab_reclaims[(PID, new)]["released_at"] is not None
        clock[0] += sr.CANVAS_HOST_TTL_SECONDS
        await sr.refresh_canvas_host(PID, new, NODE, "fs-pageB-wf9")
        await sr.sweep_stale_sessions_once()
        assert (PID, old) not in sr._canvas_hosts
        # Tab B's reload record holds its key: tab A is not moved into it.
        assert await sr.get_stranded_tabs(PID, new, NODE) == []
        assert sr._sessions[(PID, old)]["host_mode"] == "tab"
        claim = await sr.claim_session(PID, "tab-b2", "tab", {"host_id": new, "source_node_id": NODE},
                                       reclaim_secret="b" * 64)
        assert claim["ok"] and (await owner_at(new))["session_tag"] == sr.session_tag("tab-b2")
    run(scenario())


def test_former_ids_never_name_the_current_key():
    async def scenario():
        a = await mount("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=a)
        await register("pageB", "wf9", "workflows/a.json")
        b = host_id("pageB", "wf9")
        assert (await owner_at(b))["host_mode"] == "tab"
        await sr.unregister_canvas_host(PID, NODE, "fs-pageB-wf9", host_id=b)
        await register("pageA", "wf1", "workflows/a.json", session="fs-pageA-wf1-back")
        if not sr._sessions.get((PID, a)):
            assert (await sr.reconnect_tab(PID, a, "fs-pageA-wf1-back"))["ok"]
        assert sr._sessions[(PID, a)]["former_host_ids"] == [b]
    run(scenario())


def test_an_unrelated_trigger_during_a_pages_reconfigure_grace_moves_nothing(monkeypatch):
    async def scenario():
        monkeypatch.setattr(sr, "CANVAS_HOST_DEPARTURE_GRACE_SECONDS", 0.2)
        old = await mount("pageA", "wf1", "workflows/a.json")
        await register("pageB", "wf9", "workflows/a.json")
        await sr.register_canvas_host("ZZ-other", "7", "other", "g2", "label", host_id="pageC:wfX:7",
                                      workflow_info=wf_info("pageC", "wfX", "workflows/x.json"))
        # Page A rebuilds its graph (a native Undo); a host elsewhere leaves meanwhile.
        leaving = asyncio.create_task(sr.unregister_departed_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=old))
        await asyncio.sleep(0.05)
        await sr.unregister_canvas_host("ZZ-other", "7", "other", host_id="pageC:wfX:7")
        await asyncio.sleep(0.05)
        await register("pageA", "wf1", "workflows/a.json", session="fs-pageA-wf1-b")
        await leaving
        assert (await owner_at(old))["host_mode"] == "tab"
        assert await owner_at(host_id("pageB", "wf9")) is None
    run(scenario())


def test_a_page_nobody_names_is_forgotten_after_the_orphan_window(monkeypatch):
    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(sr, "_now", lambda: clock[0])
        await register("pageA", "wf1", "workflows/a.json")
        await sr.unregister_canvas_host(PID, NODE, "fs-pageA-wf1", host_id=host_id("pageA", "wf1"))
        await sr.sweep_stale_sessions_once()
        assert "pageA" in sr._page_last_seen
        clock[0] += sr.ORPHAN_TTL_SECONDS + 1
        await sr.sweep_stale_sessions_once()
        assert "pageA" not in sr._page_last_seen and "pageA" not in sr._page_first_seen
    run(scenario())
