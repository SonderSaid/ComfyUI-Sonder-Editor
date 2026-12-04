"""Rollback Phase 4a, server side: an opted-in scene mutation keeps a receipt.

The route begins a receipt on the loop, the pool worker starts and finishes it, and a
page that lost the reply asks `GET .../mutation-receipts/{request_id}`. The middleware
is not in this harness, so each test binds the request id itself
(`write_request.bind_request_id`), as the route-timing middleware does.
Plan: Memories/plans/write-pipeline-part2-4a-2026-12.md.
"""

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from _lane_evidence import with_evidence
from server import project_manager, write_request
from server.project_file_lock import PROJECT_BUSY_MESSAGE, ProjectBusyError
from server.project_manager import ProjectVersionConflict
from server.project_storage_lifecycle import ProjectExecutorStopped
from server.timeline_state import ClipReference, Scene
from test_phase43_routes import DummyRequest, _load_route_module, _mutations_handler, _response_json

RID = "1b4e28ba-2fa1-41d2-883f-0016d3cca427"
SCENE = "scene-1"
PROJECT_ID = "ZZ-p4a"
RECEIPT_ROUTE = ("/sonder-editor/project/{project_id}/scenes/{scene_id}"
                 "/mutation-receipts/{request_id}")


@pytest.fixture
def project_dir(tmp_path):
    created = project_manager.create_project(PROJECT_ID, base_dir=str(tmp_path))
    scene = Scene.from_dict({"scene_id": SCENE, "duration_frames": 600, "fps": 24.0})
    scene.clips = [ClipReference(clip_id="c0", source_path="media/v.mp4",
                                 timeline_start_frame=0, timeline_end_frame=48,
                                 source_out_frame=48, total_source_frames=48, track_index=0)]
    scene.identify_new_lanes()
    created.scenes = [scene]
    project_manager.save_project(created)
    return created.project_dir


@pytest.fixture
def route_module(monkeypatch, project_dir):
    module = _load_route_module(monkeypatch)
    monkeypatch.setattr(module, "_load_project_from_request",
                        lambda request, **_k: project_manager.load_project(project_dir))
    return module


@pytest.fixture
def bound_id():
    token = write_request.bind_request_id(RID)
    yield RID
    write_request.reset_request_id(token)


def _load(project_dir):
    return project_manager.load_project(project_dir)


def _mute_ops(project_dir, clip_id="c0"):
    scene = _load(project_dir).get_scene(SCENE)
    return with_evidence(scene, [{"type": "update_clip", "clip_id": clip_id,
                                  "fields": {"muted": True}}])


def _request(body, *, receipt=True):
    headers = {write_request.RECEIPT_HEADER: "1"} if receipt else {}
    return DummyRequest(match_info={"project_id": PROJECT_ID, "scene_id": SCENE},
                        body=body, headers=headers, method="POST",
                        path=f"/sonder-editor/project/{PROJECT_ID}/scenes/{SCENE}/mutations")


def _post(route_module, body, *, receipt=True):
    return asyncio.run(_mutations_handler(route_module)(_request(body, receipt=receipt)))


def _query(route_module, request_id=RID, *, abandon=False, scene_id=SCENE):
    handler = None
    for route in route_module.routes:
        if route.method == "GET" and route.path == RECEIPT_ROUTE:
            handler = route.handler
    assert handler is not None
    request = DummyRequest(
        match_info={"project_id": PROJECT_ID, "scene_id": scene_id, "request_id": request_id},
        query={"abandon": "1"} if abandon else {})
    return asyncio.run(handler(request))


def _muted(project_dir):
    return _load(project_dir).get_scene(SCENE).clips[0].muted


# -- the success path ----------------------------------------------------------------

def test_without_the_header_there_is_no_receipt_and_the_reply_is_unchanged(
        route_module, project_dir, bound_id):
    response = _post(route_module, {"operations": _mute_ops(project_dir)}, receipt=False)
    assert response.status == 200
    assert response.content_type == "application/json"
    assert response.charset == "utf-8"
    assert route_module._REQUEST_RECEIPTS.status(RID) == ""
    assert _response_json(response)["scene"]["clips"][0]["muted"] is True


def test_with_the_header_the_reply_is_the_stored_bytes(route_module, project_dir, bound_id):
    response = _post(route_module, {"operations": _mute_ops(project_dir)})
    assert response.status == 200
    assert response.content_type == "application/json"
    assert response.charset == "utf-8"
    store = route_module._REQUEST_RECEIPTS
    assert store.status(RID) == "committed"
    answer = store.query(RID, PROJECT_ID, SCENE)
    assert answer["body"] == response.body
    assert answer["committed_version"] == _load(project_dir).modified_at
    certificate = answer["certificate"]
    assert certificate and certificate["modified_at"] == answer["committed_version"]
    assert route_module.change_certificates.HEADER in response.headers
    assert _muted(project_dir) is True


def test_both_replies_have_the_same_shape(route_module, project_dir, monkeypatch, bound_id):
    plain = _response_json(_post(route_module, {"operations": _mute_ops(project_dir)},
                                 receipt=False))
    token = write_request.bind_request_id("6fa459ea-ee8a-4ca4-894e-db77e160355e")
    try:
        ops = with_evidence(_load(project_dir).get_scene(SCENE), [
            {"type": "update_clip", "clip_id": "c0", "fields": {"muted": False}}])
        receipted = _response_json(_post(route_module, {"operations": ops}))
    finally:
        write_request.reset_request_id(token)
    assert sorted(plain) == sorted(receipted)


def test_the_receipt_is_committed_before_the_thumbnails(route_module, project_dir, monkeypatch,
                                                         bound_id):
    real = route_module._apply_scene_mutations_sync

    def with_thumbnail(request, scene_id, operations):
        project, payload = real(request, scene_id, operations)
        payload[route_module.DERIVED_THUMBNAILS_KEY] = [("asset-x", "/abs/x.wav", "sig")]
        return project, payload
    monkeypatch.setattr(route_module, "_apply_scene_mutations_sync", with_thumbnail)
    seen = []

    async def thumbnail(_project, asset_id, *_a):
        seen.append((asset_id, route_module._REQUEST_RECEIPTS.status(RID)))
    monkeypatch.setattr(route_module, "_write_derived_thumbnail_best_effort", thumbnail)
    response = _post(route_module, {"operations": _mute_ops(project_dir)})
    assert response.status == 200
    assert seen == [("asset-x", "committed")]
    assert route_module.DERIVED_THUMBNAILS_KEY.encode() not in response.body
    stored = route_module._REQUEST_RECEIPTS.query(RID, PROJECT_ID, SCENE)["body"]
    assert route_module.DERIVED_THUMBNAILS_KEY.encode() not in stored


# -- recorded refusals and failures -----------------------------------------------------

def test_a_refusal_is_recorded_with_its_answer(route_module, project_dir, bound_id):
    ops = _mute_ops(project_dir)
    ops[0]["clip_id"] = "missing"
    response = _post(route_module, {"operations": ops})
    assert response.status == 404
    answer = route_module._REQUEST_RECEIPTS.query(RID, PROJECT_ID, SCENE)
    assert answer == {"status": "refused", "answer_status": 404,
                      "answer": _response_json(response)}


def test_a_version_conflict_is_recorded_with_the_middlewares_body(route_module, project_dir,
                                                                   monkeypatch, bound_id):
    stored = _load(project_dir)
    conflict = ProjectVersionConflict(
        project_dir=project_dir, expected_modified_at="old", actual_modified_at=stored.modified_at,
        current_data=stored.to_dict())

    def raise_conflict(*_a):
        raise conflict
    monkeypatch.setattr(route_module, "_apply_scene_mutations_sync", raise_conflict)
    request = _request({"operations": _mute_ops(project_dir)})
    response = asyncio.run(route_module._project_error_middleware(
        request, _mutations_handler(route_module)))
    assert response.status == 409
    answer = route_module._REQUEST_RECEIPTS.query(RID, PROJECT_ID, SCENE)
    assert answer["status"] == "refused" and answer["answer_status"] == 409
    assert answer["answer"] == _response_json(response)
    assert answer["answer"]["project"]["modified_at"] == stored.modified_at


def test_project_busy_is_recorded_as_its_503(route_module, project_dir, monkeypatch, bound_id):
    def busy(*_a):
        raise ProjectBusyError("held")
    monkeypatch.setattr(route_module, "_apply_scene_mutations_sync", busy)
    with pytest.raises(ProjectBusyError):
        _post(route_module, {"operations": _mute_ops(project_dir)})
    assert route_module._REQUEST_RECEIPTS.query(RID, PROJECT_ID, SCENE) == {
        "status": "refused", "answer_status": 503,
        "answer": {"error": PROJECT_BUSY_MESSAGE, "code": "project_busy"}}


@pytest.mark.parametrize("message,status", [
    ("Project not found: x", 404),
    ("__sonder_bad_project_request__:Bad project id", 400),
])
def test_a_missing_project_is_recorded_as_answered(route_module, project_dir, monkeypatch,
                                                    bound_id, message, status):
    def missing(*_a):
        raise FileNotFoundError(message)
    monkeypatch.setattr(route_module, "_apply_scene_mutations_sync", missing)
    response = _post(route_module, {"operations": _mute_ops(project_dir)})
    assert response.status == status
    assert route_module._REQUEST_RECEIPTS.query(RID, PROJECT_ID, SCENE) == {
        "status": "refused", "answer_status": status, "answer": _response_json(response)}


def test_any_other_exception_is_recorded_failed(route_module, project_dir, monkeypatch, bound_id):
    def broken(*_a):
        raise RuntimeError("boom")
    monkeypatch.setattr(route_module, "_apply_scene_mutations_sync", broken)
    with pytest.raises(RuntimeError):
        _post(route_module, {"operations": _mute_ops(project_dir)})
    assert route_module._REQUEST_RECEIPTS.status(RID) == "failed"


# -- nothing recorded, nothing applied -------------------------------------------------

def test_a_bad_body_records_nothing(route_module, bound_id):
    response = _post(route_module, {"operations": "not a list"})
    assert response.status == 400
    assert route_module._REQUEST_RECEIPTS.status(RID) == ""


def test_a_late_request_after_a_tombstone_is_superseded_and_writes_nothing(
        route_module, project_dir, bound_id):
    before = _load(project_dir).modified_at
    assert _response_json(_query(route_module)) == {"status": "unknown"}
    response = _post(route_module, {"operations": _mute_ops(project_dir)})
    assert response.status == 409
    assert _response_json(response)["code"] == "request_superseded"
    assert _load(project_dir).modified_at == before
    assert _muted(project_dir) is False


def test_a_duplicate_of_a_received_request_is_superseded(route_module, project_dir, bound_id):
    assert _post(route_module, {"operations": _mute_ops(project_dir)}).status == 200
    after = _load(project_dir).modified_at
    response = _post(route_module, {"operations": _mute_ops(project_dir)})
    assert response.status == 409
    assert _response_json(response)["code"] == "request_superseded"
    assert _load(project_dir).modified_at == after
    assert route_module._REQUEST_RECEIPTS.status(RID) == "committed"


# -- the handler ends without its worker -------------------------------------------------

def test_a_handler_cancelled_while_its_job_is_queued_fails_the_receipt(
        route_module, project_dir, monkeypatch, bound_id):
    async def queued_forever(*_a, **_k):
        await asyncio.sleep(3600)
    monkeypatch.setattr(route_module, "run_project_io", queued_forever)
    request = _request({"operations": _mute_ops(project_dir)})

    async def scenario():
        task = asyncio.create_task(_mutations_handler(route_module)(request))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    assert route_module._REQUEST_RECEIPTS.status(RID) == "failed"
    # The worker, should it still run, applies nothing.
    with pytest.raises(route_module.ProjectMutationRequestError) as caught:
        route_module._apply_scene_mutations_with_receipt(
            request, SCENE, _mute_ops(project_dir), RID)
    assert caught.value.code == "request_superseded"
    assert _muted(project_dir) is False


def test_a_handler_cancelled_while_its_job_runs_leaves_it_to_commit(
        route_module, project_dir, monkeypatch, bound_id):
    real = route_module._apply_scene_mutations_sync
    started, release = threading.Event(), threading.Event()

    def held(*args):
        started.set()
        release.wait(10)
        return real(*args)
    monkeypatch.setattr(route_module, "_apply_scene_mutations_sync", held)
    request = _request({"operations": _mute_ops(project_dir)})

    async def scenario():
        task = asyncio.create_task(_mutations_handler(route_module)(request))
        while not started.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert route_module._REQUEST_RECEIPTS.status(RID) == "running"
        release.set()
        deadline = time.monotonic() + 10
        while route_module._REQUEST_RECEIPTS.status(RID) == "running" \
                and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    asyncio.run(scenario())
    assert route_module._REQUEST_RECEIPTS.status(RID) == "committed"
    assert _muted(project_dir) is True


def test_a_stopped_pool_at_submission_fails_the_receipt(route_module, project_dir, monkeypatch,
                                                         bound_id):
    async def stopped(*_a, **_k):
        raise ProjectExecutorStopped("stopping")
    monkeypatch.setattr(route_module, "run_project_io", stopped)
    with pytest.raises(ProjectExecutorStopped):
        _post(route_module, {"operations": _mute_ops(project_dir)})
    assert route_module._REQUEST_RECEIPTS.status(RID) == "failed"


# -- the query route --------------------------------------------------------------------

def test_the_query_answers_the_committed_reply_spliced_in(route_module, project_dir, bound_id):
    response = _post(route_module, {"operations": _mute_ops(project_dir)})
    answer = _query(route_module)
    assert answer.status == 200
    assert answer.headers["Cache-Control"] == "no-store"
    body = _response_json(answer)
    assert body["status"] == "committed"
    assert body["reply"] == _response_json(response)
    assert body["committed_version"] == _load(project_dir).modified_at
    assert body["certificate"]["modified_at"] == body["committed_version"]


def test_the_query_answers_a_refusal(route_module, project_dir, bound_id):
    ops = _mute_ops(project_dir)
    ops[0]["clip_id"] = "missing"
    refused = _post(route_module, {"operations": ops})
    body = _response_json(_query(route_module))
    assert body == {"status": "refused", "answer_status": 404,
                    "answer": _response_json(refused)}


def test_abandon_on_a_queued_request_stops_its_worker(route_module, project_dir):
    store = route_module._REQUEST_RECEIPTS
    store.begin(RID, PROJECT_ID, SCENE)
    answer = _query(route_module, abandon=True)
    assert answer.headers["Cache-Control"] == "no-store"
    assert _response_json(answer) == {"status": "failed"}
    request = _request({"operations": _mute_ops(project_dir)})
    with pytest.raises(route_module.ProjectMutationRequestError):
        route_module._apply_scene_mutations_with_receipt(
            request, SCENE, _mute_ops(project_dir), RID)
    assert _muted(project_dir) is False


def test_a_pending_request_answers_pending(route_module):
    route_module._REQUEST_RECEIPTS.begin(RID, PROJECT_ID, SCENE)
    assert _response_json(_query(route_module)) == {"status": "pending"}


def test_a_new_store_answers_unknown(route_module, project_dir, monkeypatch, bound_id):
    assert _post(route_module, {"operations": _mute_ops(project_dir)}).status == 200
    restarted = _load_route_module(monkeypatch)  # a restart: a fresh store
    assert _response_json(_query(restarted)) == {"status": "unknown"}


def test_another_scene_answers_unknown(route_module, project_dir, bound_id):
    assert _post(route_module, {"operations": _mute_ops(project_dir)}).status == 200
    assert _response_json(_query(route_module, scene_id="scene-2")) == {"status": "unknown"}
    assert route_module._REQUEST_RECEIPTS.status(RID) == "committed"


def test_a_request_id_that_is_not_a_uuid_is_refused(route_module):
    assert _query(route_module, request_id="not-a-uuid").status == 400
