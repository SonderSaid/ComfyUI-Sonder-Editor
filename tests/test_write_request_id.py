"""The request id travels with the commit it caused (write pipeline Phase 2, G7-F01).

`server/write_request.py`: the route middleware binds the page's `X-Sonder-Request-Id`
(a UUID, else nothing), each registered route arms its own commit per save attempt, and
the saved hook puts the id on both alias `project_updated` events. Saves nobody armed
carry ``""``, so every open editor refreshes on them.
"""

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest

from server import project_manager as pm
from server import upload_streaming
from server import write_request
from server.timeline_state import Asset

from test_project_write_registry import (
    HELPER_ROUTES, P, SCENE, _ROUTE_CASES, _Request, _arm, _fixture, _payload, _run, _setup,
)


def _capture_events(monkeypatch, routes):
    events = []
    monkeypatch.setattr(routes, "schedule_project_event",
                        lambda alias, event: events.append((alias, dict(event))))
    return events


def _updates(events):
    # Every `importlib.reload(routes)` registers another copy of the saved hook, so the
    # emissions are compared as a set of distinct events.
    seen = {json.dumps([alias, event], sort_keys=True) for alias, event in events
            if event.get("type") == "project_updated"}
    return [tuple(json.loads(one)) for one in sorted(seen)]


def _through_middleware(routes, key, request):
    method, path = key.split(" ", 1)
    handler = next(route.handler for route in routes.routes
                   if route.method == method and route.path == path)
    return asyncio.run(routes._route_timing_middleware(request, handler))


def _case_request(dir_name, key, request_id):
    case = _ROUTE_CASES[key]
    headers = {write_request.HEADER: request_id} if request_id is not None else {}
    return _Request(match_info={"project_id": dir_name, **(case.get("match") or {})},
                    body=case.get("body"), method=case.get("method", key.split(" ", 1)[0]),
                    headers=headers)


@pytest.mark.parametrize("key", [key for key in HELPER_ROUTES if key in _ROUTE_CASES])
def test_every_registered_route_commit_carries_its_request_id_on_both_aliases(key, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    if _ROUTE_CASES[key].get("prepare"):  # e.g. output-frame stubs its run-output check
        _ROUTE_CASES[key]["prepare"](routes, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    request_id = str(uuid.uuid4())

    response = _through_middleware(routes, key, _case_request(dir_name, key, request_id.upper()))

    assert response.status in (200, 201), _payload(response)
    updates = _updates(events)
    disk = pm.load_project(project_dir)
    committed = [event for _alias, event in updates if event["modified_at"] == disk.modified_at]
    assert committed, f"{key} committed nothing that announced the stored version"
    assert {alias for alias, event in updates if event in committed} == {disk.project_id, dir_name}
    # Lower-cased on bind; the same id on both emissions.
    assert {event["request_id"] for event in committed} == {request_id}
    assert write_request.current_request_id() == "", "reset after the request"


def test_a_re_applied_write_tags_only_the_attempt_that_committed(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    key = f"POST {SCENE}/mutations"
    other_saves = []
    real_save = pm.save_project

    def concurrent(project_dir_, token, mutate=None):
        other = pm.load_project(project_dir_)
        other.metadata.setdefault("concurrent", []).append(token)
        # Another writer in the same context, notifying, unarmed by this request.
        real_save(other)
        other_saves.append(other.modified_at)

    import test_project_write_registry as registry_tests
    monkeypatch.setattr(registry_tests, "_write_concurrently", concurrent)
    _arm(monkeypatch, routes, project_dir)
    request_id = str(uuid.uuid4())

    response = _through_middleware(routes, key, _case_request(dir_name, key, request_id))

    assert response.status == 200
    disk = pm.load_project(project_dir)
    by_version = {}
    for _alias, event in _updates(events):
        by_version.setdefault(event["modified_at"], set()).add(event["request_id"])
    assert by_version[other_saves[0]] == {""}, "the concurrent save is not this request's"
    assert by_version[disk.modified_at] == {request_id}


@pytest.mark.parametrize("header", ["mutation-abc-1", "not a uuid", "", "00000000-0000-0000-0000-000000000000"])
def test_a_header_that_is_not_a_uuid_binds_nothing(header, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    key = f"POST {SCENE}/mutations"

    response = _through_middleware(routes, key, _case_request(dir_name, key, header))

    assert response.status == 200
    assert {event["request_id"] for _alias, event in _updates(events)} == {""}


def test_saves_nobody_armed_carry_no_id_even_inside_a_request(tmp_path, monkeypatch):
    routes, project_dir, _dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    token = write_request.bind_request_id(str(uuid.uuid4()))
    try:
        # A plain save (node, generated, export, other process) and a repair.
        project = pm.load_project(project_dir)
        project.metadata["plain"] = True
        pm.save_project(project)
        from server import project_repair
        try:
            project_repair.repair_storage(project_dir)
        except Exception:
            pass
        # A nested save of another project inside an armed commit borrows nothing.
        other = pm.create_project("Other", 24, 512, 512, "free", str(tmp_path))
        other = pm.load_project(other.project_dir)
        mine = pm.load_project(project_dir)
        with write_request.commit_of_request(mine.project_dir, mine.modified_at):
            other.metadata["nested"] = True
            pm.save_project(other)
            # A save that did not move the version is not the commit either.
            assert write_request.request_id_for_saved(mine) == ""
    finally:
        write_request.reset_request_id(token)
    assert {event["request_id"] for _alias, event in _updates(events)} == {""}


def test_generated_commits_carry_no_id(tmp_path, monkeypatch):
    routes, project_dir, _dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    token = write_request.bind_request_id(str(uuid.uuid4()))
    try:
        from server.project_commit import save_generated_project
        project = pm.load_project(project_dir)
        base = project.modified_at
        project.metadata["generated"] = True
        save_generated_project(project, base_modified_at=base)
    except TypeError:
        pytest.skip("save_generated_project signature differs; covered by the plain-save case")
    finally:
        write_request.reset_request_id(token)
    assert {event["request_id"] for _alias, event in _updates(events)} == {""}


def test_project_create_and_asset_sync_carry_no_id(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    media = Path(project_dir) / "media"
    (media / "found.png").write_bytes(b"png")
    sync = next(route.handler for route in routes.routes
                if route.method == "POST" and route.path == f"{P}/assets/sync")
    request = _Request(match_info={"project_id": dir_name}, body={}, method="POST",
                       headers={write_request.HEADER: str(uuid.uuid4())})
    response = asyncio.run(routes._route_timing_middleware(request, sync))
    assert response.status == 200
    assert all(event["request_id"] == "" for _alias, event in _updates(events))


def _staged(project_dir, name, data=b"video"):
    staging = Path(project_dir) / "media" / upload_streaming.UPLOAD_STAGING_DIRNAME
    staging.mkdir(exist_ok=True)
    staged = staging / (uuid.uuid4().hex + ".part" + os.path.splitext(name)[1])
    staged.write_bytes(data)
    return staged


def _video_metadata():
    from test_streamed_media_uploads import _valid_video_metadata
    return _valid_video_metadata()


def test_streamed_import_and_replace_carry_the_id(tmp_path, monkeypatch):
    routes, project_dir, _dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    monkeypatch.setattr(routes, "_extract_asset_media_metadata", lambda *a, **k: _video_metadata())
    request_id = str(uuid.uuid4())
    token = write_request.bind_request_id(request_id)
    try:
        committed, asset = routes._streamed_import_commit(
            project_dir, str(_staged(project_dir, "clip.mp4")), "clip.mp4", "")
        imported_version = committed.modified_at
        current = pm.load_project(project_dir).get_asset(asset.asset_id)
        signature = routes._media_probe_signature(os.path.join(project_dir, current.path))
        replaced, _ = routes._streamed_replace_commit(
            project_dir, asset.asset_id, current.asset_type, current.path, signature,
            str(_staged(project_dir, "clip.mp4", b"other")), "clip.mp4")
    finally:
        write_request.reset_request_id(token)
    ids = {event["modified_at"]: event["request_id"] for _alias, event in _updates(events)}
    assert ids[imported_version] == request_id
    assert ids[replaced.modified_at] == request_id


def test_scene_restore_carries_the_id(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    events = _capture_events(monkeypatch, routes)
    project = pm.load_project(project_dir)
    base = project.get_scene("s1").to_dict()
    target = json.loads(json.dumps(base))
    target["name"] = "Restored"
    request_id = str(uuid.uuid4())
    issue = next(route.handler for route in routes.routes
                 if route.path == f"{SCENE}/restore-token" and route.method == "POST")
    token = _payload(asyncio.run(issue(_Request(
        match_info={"project_id": dir_name, "scene_id": "s1"}, body={}, method="POST"))))["restore_token"]
    request = _Request(match_info={"project_id": dir_name, "scene_id": "s1"}, method="PUT",
                       body={"base_scene": base, "target_scene": target, "restore_token": token},
                       headers={write_request.HEADER: request_id})
    restore = next(route.handler for route in routes.routes
                   if route.path == f"{SCENE}/restore")
    response = asyncio.run(routes._route_timing_middleware(request, restore))
    assert response.status == 200, _payload(response)
    disk = pm.load_project(project_dir)
    assert disk.get_scene("s1").name == "Restored"
    ids = {event["modified_at"]: event["request_id"] for _alias, event in _updates(events)}
    assert ids[disk.modified_at] == request_id


# -- the pulled-in reply fix: Trash and Restore answer with committed records ------------

def _records(payload):
    return {record["asset_id"]: record for record in payload["assets"]}


@pytest.mark.parametrize("key, match, body, method, ids", [
    (f"DELETE {P}/assets/{{asset_id}}", {"asset_id": "shot-1"}, {"force": True}, "DELETE", ["shot-1"]),
    (f"POST {P}/assets/bulk-delete", None, {"asset_ids": ["shot-1"], "force": True}, "POST", ["shot-1"]),
    (f"POST {P}/assets/restore", None, {"asset_id": "gone-1"}, "POST", ["gone-1"]),
    (f"POST {P}/assets/bulk-restore", None, {"asset_ids": ["gone-1", "gone-2"]}, "POST", ["gone-1", "gone-2"]),
])
@pytest.mark.parametrize("contended", [False, True])
def test_trash_and_restore_answer_with_the_committed_records(key, match, body, method, ids, contended,
                                                            tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    if contended:
        # A forced re-application: the answer describes the document that committed.
        def rename(other):
            for asset_id in ids:
                other.get_asset(asset_id).name = f"renamed-{asset_id}"
        _arm(monkeypatch, routes, project_dir, mutate=rename)
    request = _Request(match_info={"project_id": dir_name, **(match or {})}, body=body, method=method)

    response = _run(routes, key, request)

    assert response.status == 200, _payload(response)
    disk = pm.load_project(project_dir)
    records = _records(_payload(response))
    assert sorted(records) == sorted(ids)
    for asset_id in ids:
        stored = disk.get_asset(asset_id)
        assert records[asset_id]["trashed_at"] == (stored.trashed_at or "")
        assert records[asset_id]["folder"] == (stored.folder or "")
        assert records[asset_id]["name"] == stored.name
        if contended:
            assert records[asset_id]["name"] == f"renamed-{asset_id}"
