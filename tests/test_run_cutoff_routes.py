"""Run Marks the Cutoff, Part 1.1: the route side.

* the registry classification (``run_reads`` on every route, `SDK_ROUTES` complete);
* the middleware binds a run-reading write's logical edit and records the attempt's end
  with the status the client sees (M12);
* the 2xx inventory (M2): every 2xx path of every run-reading route records a commit,
  a verified no-op or a receipt replay for the edit it carries;
* release of cutoff bindings from the queue hooks.

Plan: `Memories/plans/run-cutoff-phase1-2026-12.md`, Part 1.1.
"""

import asyncio
import json
import re
import types
import uuid
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from server import project_manager as pm
from server import project_write_registry as registry
from server import sdk_routes, sdk_templates, write_request
from server import sdk_runs as runs
from server.project_file_lock import ProjectBusyError

from test_project_write_registry import (
    HELPER_ROUTES, P, SCENE, _ROUTE_CASES, _load_route_module, _payload, _request, _run, _setup,
)
from test_sdk_controls_routes import headers as sdk_headers
from test_sdk_controls_routes import world  # noqa: F401 - the fixture

ROOT = Path(__file__).resolve().parents[1]
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _page():
    return runs.cutoff_hello("", "", ())["page_id"]


def _edit(page):
    return write_request.parse_edit(str(uuid.uuid4()), page)


def _fact(edit):
    return runs._CUTOFF_PAGES[edit["page_id"]]["facts"].get(edit["edit_id"])


def _commits(edit):
    fact = _fact(edit)
    return dict(fact["commits"]) if fact else {}


class _Bound:
    """Bind a logical edit around a call, as the route middleware does."""

    def __init__(self, edit):
        self.edit, self.token = edit, None

    def __enter__(self):
        self.token = write_request.bind_edit(self.edit)
        return self.edit

    def __exit__(self, *exc):
        write_request.reset_edit(self.token)


@pytest.fixture(autouse=True)
def _fresh_runs():
    runs.reset_for_tests()
    yield
    runs.reset_for_tests()


# -- classification ---------------------------------------------------------------------

def test_every_route_states_run_reads_and_the_field_has_no_default():
    import dataclasses
    field = next(f for f in dataclasses.fields(registry.WriteRoute) if f.name == "run_reads")
    assert field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
    for table in (registry.ROUTES, registry.SDK_ROUTES):
        assert all(isinstance(record.run_reads, bool) for record in table.values())


def _sdk_decorated_routes():
    source = (ROOT / "server" / "sdk_routes.py").read_text(encoding="utf-8")
    found = set()
    for method, path in re.findall(r'@routes\.(post|put|patch|delete)\(\s*"([^"]+)"', source):
        found.add(f"{method.upper()} {path}")
    return found


def test_every_mutating_sdk_route_is_classified():
    found = _sdk_decorated_routes()
    assert found, "the decorator scan found nothing"
    assert found == set(registry.SDK_ROUTES)


def test_the_sdk_routes_classify_only_the_app_edits_as_run_reading():
    reading = {key for key, record in registry.SDK_ROUTES.items() if record.run_reads}
    assert reading == {
        "POST /sonder-editor/sdk/session/{session_id}/workflow",
        "PUT /sonder-editor/sdk/session/{session_id}/controls",
        "PUT /sonder-editor/sdk/session/{session_id}/values",
    }
    assert {record.commit for record in registry.SDK_ROUTES.values()} == {"none"}
    assert registry.run_reads("PUT /sonder-editor/sdk/session/{session_id}/values") is True
    assert registry.run_reads(f"POST {P}/assets/bulk-delete") is False
    assert registry.run_reads("POST /nowhere") is False


# -- middleware ---------------------------------------------------------------------------

def _middleware_app(monkeypatch, handlers):
    routes = _load_route_module(monkeypatch)
    app = web.Application(middlewares=[routes._project_error_middleware, routes._route_timing_middleware])
    for method, path, handler in handlers:
        app.router.add_route(method, path, handler)
    return routes, app


def _edit_headers(edit):
    return {write_request.EDIT_HEADER: edit["edit_id"], write_request.PAGE_HEADER: edit["page_id"]}


def test_the_middleware_records_the_converted_status_of_each_attempt(monkeypatch):
    async def busy(request):
        raise ProjectBusyError()

    async def conflict(request):
        raise pm.ProjectVersionConflict(project_dir="x", expected_modified_at="a", actual_modified_at="b",
                                        current_data={})

    async def missing(request):
        raise web.HTTPNotFound()

    async def crash(request):
        raise RuntimeError("boom")

    async def saves(request):
        assert write_request.current_edit()["edit_id"] == request.headers[write_request.EDIT_HEADER]
        runs.record_edit_committed(write_request.current_edit())
        return web.json_response({"ok": True})

    async def not_run_reading(request):
        assert write_request.current_edit() is None
        return web.json_response({"ok": True})

    _routes, app = _middleware_app(monkeypatch, [
        ("POST", f"{SCENE}/mutations", busy),
        ("PUT", P, conflict),
        ("POST", f"{SCENE}/duplicate", missing),
        ("DELETE", SCENE, crash),
        ("POST", f"{P}/scenes", saves),
        ("POST", f"{P}/assets/bulk-delete", not_run_reading),
        ("PUT", "/sonder-editor/sdk/session/{session_id}/values", saves),
    ])
    page = _page()
    edits = {name: _edit(page) for name in ("busy", "conflict", "missing", "crash", "saves", "other", "sdk")}

    async def go():
        async with TestClient(TestServer(app)) as client:
            statuses = {}
            for name, method, url in [
                    ("busy", "POST", "/sonder-editor/project/p/scenes/s/mutations"),
                    ("conflict", "PUT", "/sonder-editor/project/p"),
                    ("missing", "POST", "/sonder-editor/project/p/scenes/s/duplicate"),
                    ("crash", "DELETE", "/sonder-editor/project/p/scenes/s"),
                    ("saves", "POST", "/sonder-editor/project/p/scenes"),
                    ("other", "POST", "/sonder-editor/project/p/assets/bulk-delete"),
                    ("sdk", "PUT", "/sonder-editor/sdk/session/abc/values")]:
                response = await client.request(method, url, headers=_edit_headers(edits[name]), json={})
                statuses[name] = response.status
            return statuses

    statuses = asyncio.run(go())
    assert statuses == {"busy": 503, "conflict": 409, "missing": 404, "crash": 500, "saves": 200, "other": 200,
                        "sdk": 200}
    assert _fact(edits["busy"])["ended"] == {1: (503, "project_busy")}
    assert _fact(edits["conflict"])["ended"] == {1: (409, "project_version_conflict")}
    assert _fact(edits["missing"])["ended"] == {1: (404, "")}
    assert _fact(edits["crash"])["ended"] == {1: (500, "")}
    assert _commits(edits["saves"]) == {1: "commit"} and _fact(edits["saves"])["active"] == 0
    assert _commits(edits["sdk"]) == {1: "commit"}
    assert _fact(edits["other"]) is None  # not run-reading: nothing bound, nothing recorded
    for name in ("busy", "conflict", "missing", "crash"):
        runs.cutoff_item_state(page, edits[name]["edit_id"], "sent_ended")
    assert runs.edit_outcome(page, edits["busy"]["edit_id"]) == ("refused", "project_busy")
    assert runs.edit_outcome(page, edits["missing"]["edit_id"]) == ("refused", "http_404")


def test_malformed_edit_headers_bind_nothing(monkeypatch):
    async def handler(request):
        assert write_request.current_edit() is None
        return web.json_response({"ok": True})

    _routes, app = _middleware_app(monkeypatch, [("POST", f"{P}/scenes", handler)])

    async def go():
        async with TestClient(TestServer(app)) as client:
            for bad in ({write_request.EDIT_HEADER: "nope", write_request.PAGE_HEADER: str(uuid.uuid4())},
                        {write_request.EDIT_HEADER: str(uuid.uuid4())},
                        {write_request.EDIT_HEADER: str(uuid.uuid4()), write_request.PAGE_HEADER: str(uuid.uuid4()),
                         write_request.WRITE_HEADER: "0"}):
                assert (await client.post("/sonder-editor/project/p/scenes", headers=bad, json={})).status == 200

    asyncio.run(go())
    assert runs._CUTOFF_PAGES == {}


# -- the 2xx inventory (M2) -----------------------------------------------------------------

RUN_READING = {key for key, record in registry.ROUTES.items() if record.run_reads}
SDK_RUN_READING = {key for key, record in registry.SDK_ROUTES.items() if record.run_reads}
HELPER_RUN_READING = sorted(set(HELPER_ROUTES) & RUN_READING)

# Run-reading routes no page seals in Phase 1, with when that ends.
EXEMPT = {
    # Refinement 5: on the canvas page the graph widget is the run's input; these only
    # publish it. A mounted tab's publishes stay unsealed too (Phase 1b.2 refinement
    # 6): the canvas applies them through its relay, a canvas Run waits for a relay
    # cycle in flight (`controls_run_wait.js`), and the run reads the canvas widget.
    f"PUT {P}/widget_state": "mirror; the canvas widget is the run's input",
    f"POST {P}/control_changes": "mirror; the canvas relay cycle is waited for",
    # A deferred job: accepted is not committed, and a run never waits on an export.
    f"POST {P}/render_timeline": "never sealed",
}
# Each covered by a test below, by name.
EXPLICIT = {
    "POST /sonder-editor/project": "test_create_records_its_last_save_or_a_no_op",
    f"POST {P}/assets/sync": "test_sync_records_its_end",
    f"POST {P}/storage/repair": "test_repair_records_its_root_write",
    f"PUT {SCENE}/restore": "test_restore_records_its_save_and_every_receipt_replay",
    f"POST {P}/assets/{{asset_id}}/replace": "test_replace_records_its_armed_save",
}


def test_every_run_reading_route_is_covered_or_exempt():
    assert RUN_READING == set(HELPER_RUN_READING) | set(EXEMPT) | set(EXPLICIT)
    assert SDK_RUN_READING == {
        "POST /sonder-editor/sdk/session/{session_id}/workflow",
        "PUT /sonder-editor/sdk/session/{session_id}/controls",
        "PUT /sonder-editor/sdk/session/{session_id}/values",
    }  # covered by the App tests below


@pytest.mark.parametrize("key", HELPER_RUN_READING)
def test_a_helper_route_records_its_commit(key, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    case = _ROUTE_CASES[key]
    edit = _edit(_page())
    with _Bound(edit):
        response = _run(routes, key, _request(dir_name, match=case.get("match"), body=case.get("body"),
                                              method=case.get("method", "POST")))
    assert response.status in (200, 201), _payload(response)
    assert _commits(edit) == {1: "commit"}


@pytest.mark.parametrize("key, match, body", [
    (f"POST {SCENE}/mutations", {"scene_id": "s1"},
     {"operations": [{"type": "update_scene_fields", "fields": {"name": "One"}}]}),
    (f"POST {P}/queue/mutations", None, {"operations": [{"type": "delete_job", "job_id": "missing"}]}),
])
def test_a_no_op_records_a_no_op(key, match, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = pm.load_project(project_dir).modified_at
    edit = _edit(_page())
    with _Bound(edit):
        response = _run(routes, key, _request(dir_name, match=match, body=body))
    assert response.status == 200
    assert pm.load_project(project_dir).modified_at == before
    assert _commits(edit) == {1: "noop"}


def test_create_records_its_last_save_or_a_no_op(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    monkeypatch.setattr(routes, "_configured_base_dir", lambda: str(tmp_path))
    page = _page()
    created, reopened = _edit(page), _edit(page)
    with _Bound(created):
        response = _run(routes, "POST /sonder-editor/project", _request("", body={"name": "Fresh"}))
    assert response.status == 201 and _commits(created) == {1: "commit"}
    with _Bound(reopened):
        response = _run(routes, "POST /sonder-editor/project", _request("", body={"name": "Fresh"}))
    assert response.status == 201 and _commits(reopened) == {1: "noop"}


def test_sync_records_its_end(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    edit = _edit(_page())
    with _Bound(edit):
        response = _run(routes, f"POST {P}/assets/sync", _request(dir_name))
    assert response.status == 200
    assert _commits(edit) == {1: "commit"}


def test_repair_records_its_root_write_and_not_a_refusal(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(routes, "_storage_project_dir", lambda request: project_dir)
    page = _page()
    repaired, stale = _edit(page), _edit(page)
    monkeypatch.setattr(routes.project_repair, "repair_storage", lambda d, digest: {"repaired": 1})
    with _Bound(repaired):
        assert _run(routes, f"POST {P}/storage/repair", _request(dir_name, body={"digest": "x"})).status == 200

    def refuse(d, digest):
        raise routes.project_repair.RepairPlanStale()

    monkeypatch.setattr(routes.project_repair, "repair_storage", refuse)
    with _Bound(stale):
        assert _run(routes, f"POST {P}/storage/repair", _request(dir_name, body={"digest": "x"})).status == 409
    assert _commits(repaired) == {1: "commit"} and _commits(stale) == {}


test_repair_records_its_root_write = test_repair_records_its_root_write_and_not_a_refusal


def test_restore_records_its_save_and_every_receipt_replay(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    issued = _run(routes, f"POST {SCENE}/restore-token", _request(dir_name, match={"scene_id": "s1"}))
    token = _payload(issued)["restore_token"]
    base = pm.load_project(project_dir).get_scene("s1").to_dict()
    target = {**base, "name": "Restored"}
    body = {"base_scene": base, "target_scene": target, "restore_token": token}
    page = _page()
    saved, durable_replay, receipt_replay, loop_replay = _edit(page), _edit(page), _edit(page), _edit(page)
    key = f"PUT {SCENE}/restore"
    with _Bound(saved):
        response = _run(routes, key, _request(dir_name, match={"scene_id": "s1"}, body=body, method="PUT"))
    assert response.status == 200, _payload(response)
    assert pm.load_project(project_dir).get_scene("s1").name == "Restored"
    assert _commits(saved) == {1: "commit"}
    # The durable marker answers a replay of the same step.
    with _Bound(durable_replay):
        assert _run(routes, key, _request(dir_name, match={"scene_id": "s1"}, body=body, method="PUT")).status == 200
    assert _commits(durable_replay) == {1: "receipt"}
    # The in-memory receipt answers when the marker is not found.
    monkeypatch.setattr(routes, "has_durable_scene_restore_receipt", lambda *a: False)
    with _Bound(receipt_replay):
        assert _run(routes, key, _request(dir_name, match={"scene_id": "s1"}, body=body, method="PUT")).status == 200
    assert _commits(receipt_replay) == {1: "receipt"}
    # The marker found inside the commit loop (another request committed the step first).
    checks = iter([False, True])
    monkeypatch.setattr(routes, "has_durable_scene_restore_receipt", lambda *a: next(checks))
    pending = types.SimpleNamespace(status="pending", payload=None)
    monkeypatch.setattr(routes._SCENE_RESTORE_RECEIPTS, "get", lambda *a: pending)
    with _Bound(loop_replay):
        assert _run(routes, key, _request(dir_name, match={"scene_id": "s1"}, body=body, method="PUT")).status == 200
    assert _commits(loop_replay) == {1: "receipt"}


def test_replace_records_its_armed_save(tmp_path, monkeypatch):
    from server import routes, upload_streaming
    from server.timeline_state import Asset
    from test_streamed_media_uploads import _saved_project, _valid_video_metadata

    asset = Asset(asset_id="asset-1", name="Clip", asset_type="video", path="media/clip.mp4")
    project = _saved_project(tmp_path, asset=asset)
    source = Path(project.project_dir) / asset.path
    source.write_bytes(b"old-video")
    project = pm.load_project(project.project_dir)
    project.assets[0].media_probe_signature = routes._media_probe_signature(str(source))
    pm.save_project(project)
    staging_dir = source.parent / upload_streaming.UPLOAD_STAGING_DIRNAME
    staging_dir.mkdir()
    staged = staging_dir / ("1" * 32 + ".part.mp4")
    staged.write_bytes(b"new-video")
    monkeypatch.setattr(routes, "_extract_asset_media_metadata", lambda *_a, **_k: _valid_video_metadata())
    edit = _edit(_page())
    with _Bound(edit):
        routes._streamed_replace_commit(project.project_dir, "asset-1", "video", asset.path,
                                        routes._media_probe_signature(str(source)), str(staged), "new.mp4")
    assert _commits(edit) == {1: "commit"}


# -- the Sonder App's run-reading routes -------------------------------------------------

def _app_client(world, monkeypatch):
    routes = _load_route_module(monkeypatch)
    monkeypatch.setattr(sdk_routes, "get_runner", lambda *a, **kw: world.runner)
    table = web.RouteTableDef()
    sdk_routes.register_sdk_routes(table, resolve_project=world.resolve, remember_event_loop=lambda: None,
                                   projects_dir=lambda: "")
    app = web.Application(middlewares=[routes._project_error_middleware, routes._route_timing_middleware])
    app.add_routes(table)
    return TestClient(TestServer(app))


def test_the_app_routes_record_their_commits_and_a_stale_value_write_as_a_no_op(world, monkeypatch):
    page = _page()
    values, stale, controls, switch, refused = (_edit(page) for _ in range(5))

    async def go():
        session = await world.open()
        base = f"/sonder-editor/sdk/session/{session.session_id}"
        async with _app_client(world, monkeypatch) as client:
            def with_edit(edit, owner=True):
                return {**sdk_headers(session, owner), **_edit_headers(edit)}
            response = await client.put(f"{base}/values", headers=with_edit(values),
                                        json={"values": {"selection_start": 40}, "seq": 2})
            assert response.status == 200 and (await response.json())["stale"] is False
            response = await client.put(f"{base}/values", headers=with_edit(stale),
                                        json={"values": {"selection_start": 20}, "seq": 1})
            assert response.status == 200 and (await response.json())["stale"] is True
            response = await client.put(f"{base}/controls", headers=with_edit(controls),
                                        json={"changes": {"binding:seed:value": "7"}})
            assert response.status == 200, await response.text()
            response = await client.put(f"{base}/controls", headers=with_edit(refused, owner=False),
                                        json={"changes": {"binding:seed:value": "8"}})
            assert response.status == 409
            response = await client.post(f"{base}/workflow", headers=with_edit(switch),
                                         json={"template_id": world.template_id,
                                               "expected_template_id": world.template_id})
            assert response.status == 200, await response.text()

    asyncio.run(go())
    assert _commits(values) == {1: "commit"}
    assert _commits(stale) == {1: "noop"}
    assert _commits(controls) == {1: "commit"}
    assert _commits(switch) == {1: "commit"}
    assert _commits(refused) == {} and _fact(refused)["ended"] == {1: (409, "not_owner")}


# -- release from the queue hooks ----------------------------------------------------------

def _io_nodes(tmp_path, monkeypatch):
    from test_editor_node import _import_io_nodes
    return _import_io_nodes(tmp_path, monkeypatch)


class _Queue:
    def __init__(self):
        self.queued, self.currently_running = [], {}
        self.done = []

    def get_current_queue_volatile(self):
        return list(self.currently_running.values()), list(self.queued)

    def put(self, item):
        self.queued.append(item)

    def get(self, timeout=None):
        item = self.queued.pop(0)
        self.currently_running[7] = item
        return item, 7

    def task_done(self, item_id, history_result, status=None, process_item=None):
        self.done.append(self.currently_running.pop(item_id)[1])

    def delete_queue_item(self, function):
        self.queued = [item for item in self.queued if not function(item)]
        return True

    def wipe_queue(self):
        self.queued = []


def test_bindings_are_released_on_delete_wipe_task_done_and_never_skipped_at_put(tmp_path, monkeypatch):
    io_nodes = _io_nodes(tmp_path, monkeypatch)
    cutoff = io_nodes.sdk_runs
    cutoff.reset_for_tests()
    queue = _Queue()
    monkeypatch.setattr(io_nodes, "_load_prompt_server_instance", lambda: types.SimpleNamespace(prompt_queue=queue))
    monkeypatch.setattr(io_nodes, "_BRIDGE_HOOKED_PROMPT_QUEUE_ID", None)
    assert io_nodes._install_bridge_prompt_queue_hooks()
    # `bind_queued` failing must not skip the cutoff binding (H4).
    monkeypatch.setattr(cutoff, "bind_queued", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    ids = cutoff.cutoff_hello("", "", ())["ids"]

    def stamped_item(number, prompt_id, sub):
        prompt = {"5": {"class_type": "SonderEditor", "inputs": {"project": "P"},
                        "_meta": {"sonder_cutoff": {"id": sub, "p": 1}}}}
        return (number, prompt_id, prompt, {"client_id": "c"}, ["5"])

    queue.put(stamped_item(0, "deleted", ids[0]))
    queue.put(stamped_item(1, "ran", ids[1]))
    assert cutoff.cutoff_binding_count() == 2
    queue.delete_queue_item(lambda item: item[1] == "deleted")
    assert cutoff.cutoff_binding("deleted", "5") is None
    assert queue.get()[0][1] == "ran"  # running: a wipe leaves it
    queue.put(stamped_item(2, "wiped", ids[2]))
    queue.wipe_queue()
    assert cutoff.cutoff_binding("wiped", "5") is None
    assert cutoff.cutoff_binding("ran", "5")["verdict"] == "ok"
    queue.task_done(7, {}, status=types.SimpleNamespace(status_str="success", completed=True, messages=[]))
    assert queue.done == ["ran"]
    assert cutoff.cutoff_binding_count() == 0
    cutoff.reset_for_tests()


def test_the_put_sweep_releases_prompts_comfy_dropped(tmp_path, monkeypatch):
    io_nodes = _io_nodes(tmp_path, monkeypatch)
    cutoff = io_nodes.sdk_runs
    cutoff.reset_for_tests()
    ids = cutoff.cutoff_hello("", "", ())["ids"]
    cutoff.bind_cutoff("vanished", {"5": {"class_type": "SonderEditor", "inputs": {},
                                          "_meta": {"sonder_cutoff": {"id": ids[0], "p": 1}}}}, "")
    cutoff._CUTOFF_BINDINGS[("vanished", "5")]["bound_at"] -= 60
    monkeypatch.setattr(io_nodes, "_last_run_reap", 0.0)
    io_nodes._reap_removed_runs(_Queue())
    assert cutoff.cutoff_binding_count() == 0
    cutoff.reset_for_tests()


# -- audit findings (2026-12-06) ----------------------------------------------------------

def test_only_an_attempt_has_its_error_body_read(monkeypatch):
    """Audit L-3: the error middleware parses a body only for a run-reading attempt."""
    async def refuse(request):
        return web.json_response({"code": "nope"}, status=409)

    routes, app = _middleware_app(monkeypatch, [
        ("POST", f"{P}/scenes", refuse), ("POST", f"{P}/assets/bulk-delete", refuse)])
    parsed = []
    original = routes._response_refusal_code
    monkeypatch.setattr(routes, "_response_refusal_code", lambda response: parsed.append(1) or original(response))
    edit = _edit(_page())

    async def go():
        async with TestClient(TestServer(app)) as client:
            await client.post("/sonder-editor/project/p/assets/bulk-delete", headers=_edit_headers(edit), json={})
            assert parsed == []
            await client.post("/sonder-editor/project/p/scenes", headers=_edit_headers(edit), json={})

    asyncio.run(go())
    assert parsed == [1] and _fact(edit)["ended"] == {1: (409, "nope")}


def test_the_saved_hook_records_the_commit_before_anything_that_can_raise(monkeypatch):
    """Audit L-4."""
    routes = _load_route_module(monkeypatch)
    edit = _edit(_page())
    monkeypatch.setattr(routes.write_request, "edit_for_saved", lambda project: edit)

    def broken(project):
        raise RuntimeError("certificate failed")

    monkeypatch.setattr(routes.change_certificates, "certificate_for_saved", broken)
    project = types.SimpleNamespace(project_id="p", project_dir="d", modified_at="m")
    with pytest.raises(RuntimeError):
        routes._project_saved_event(project)
    assert _commits(edit) == {1: "commit"}
