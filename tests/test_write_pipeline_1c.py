"""Write pipeline 1c: the last bare route writes commit through the registered helper.

The inventory test (`test_project_write_registry.py`) proves every converted route keeps
a header-less concurrent writer's change and re-applies its own. These tests pin what
each route checks on the re-applied attempt, the `PUT /project` heal guards, Add Frame
to Guides' file ownership, the runtime floor, and the read-shaped routes writing nothing.
"""

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest

from server import project_manager as pm
from server import upload_streaming
from server.timeline_state import ClipReference

from test_project_write_registry import (
    P, SCENE, _Request, _arm, _arm_after_fresh_load, _payload, _png_bytes, _run, _setup,
    _write_concurrently,
)


def _put_request(dir_name, body, *, method="PUT", match=None, headers=None):
    return _Request(match_info={"project_id": dir_name, **(match or {})}, body=body,
                    method=method, headers=headers)


def _media_files(project_dir):
    media = Path(project_dir) / "media"
    return sorted(entry.name for entry in media.iterdir() if entry.is_file())


def _staged_files(project_dir):
    staging = Path(project_dir) / "media" / upload_streaming.UPLOAD_STAGING_DIRNAME
    return sorted(entry.name for entry in staging.iterdir()) if staging.is_dir() else []


# -- each route's checks run on the re-applied attempt ----------------------------------

def _favorite_shot(other):
    other.get_asset("shot-1").favorite = True


@pytest.mark.parametrize("key, match, body, method", [
    (f"POST {P}/assets/bulk-delete", None, {"asset_ids": ["shot-1"]}, "POST"),
    (f"DELETE {P}/assets/{{asset_id}}", {"asset_id": "shot-1"}, {"force": False}, "DELETE"),
])
def test_a_trash_re_applied_after_another_writer_favorited_the_asset_is_refused(
        key, match, body, method, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=_favorite_shot)

    response = _run(routes, key, _put_request(dir_name, body, method=method, match=match))

    assert response.status == 409
    assert _payload(response)["favorite_asset_ids"] == ["shot-1"]
    disk = pm.load_project(project_dir)
    assert disk.get_asset("shot-1").favorite and not disk.get_asset("shot-1").trashed_at


def _restore_and_move(other):
    asset = other.get_asset("gone-1")
    asset.trashed_at = ""
    asset.trash_previous_folder = ""
    asset.folder = "Elsewhere"


def test_a_restore_re_applied_after_another_window_restored_and_moved_leaves_it(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=_restore_and_move)

    response = _run(routes, f"POST {P}/assets/restore",
                    _put_request(dir_name, {"asset_id": "gone-1"}, method="POST"))

    assert response.status == 200
    payload = _payload(response)
    assert payload["restored"] is False and payload["folder"] == "Elsewhere"
    assert payload["asset"]["folder"] == "Elsewhere"
    assert pm.load_project(project_dir).get_asset("gone-1").folder == "Elsewhere"


def test_a_bulk_restore_answers_what_another_window_already_restored(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=_restore_and_move)

    response = _run(routes, f"POST {P}/assets/bulk-restore",
                    _put_request(dir_name, {"asset_ids": ["gone-1", "gone-2"]}, method="POST"))

    payload = _payload(response)
    assert {k: v for k, v in payload.items() if k != "assets"} == {
        "restored": ["gone-2"], "unchanged": [{"asset_id": "gone-1", "folder": "Elsewhere"}]}
    # The committed records name both, as the project now holds them.
    assert {r["asset_id"]: r["folder"] for r in payload["assets"]} == {"gone-2": "", "gone-1": "Elsewhere"}
    disk = pm.load_project(project_dir)
    assert disk.get_asset("gone-1").folder == "Elsewhere" and not disk.get_asset("gone-2").trashed_at


def _trash_shot(other):
    asset = other.get_asset("shot-1")
    asset.trash_previous_folder = asset.folder
    asset.folder = ""
    asset.trashed_at = "2026-11-27T10:00:00"


def test_a_move_re_applied_after_another_writer_trashed_the_asset_keeps_it_in_trash(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=_trash_shot)

    response = _run(routes, f"PUT {P}/assets/bulk-move",
                    _put_request(dir_name, {"asset_ids": ["shot-1"], "folder": "Moved"}))

    assert response.status == 200
    asset = pm.load_project(project_dir).get_asset("shot-1")
    # Still in Trash, with no live folder; Restore now puts it where it was moved.
    assert asset.trashed_at == "2026-11-27T10:00:00"
    assert asset.folder == "" and asset.trash_previous_folder == "Moved"


def test_a_folder_edit_of_an_asset_in_trash_retargets_its_restore(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    response = _run(routes, f"PUT {P}/assets/{{asset_id}}", _put_request(
        dir_name, {"folder": "Later", "name": "Renamed"}, match={"asset_id": "gone-1"}))

    assert response.status == 200
    asset = pm.load_project(project_dir).get_asset("gone-1")
    assert asset.trashed_at and asset.folder == "" and asset.trash_previous_folder == "Later"
    assert asset.name == "Renamed"


def test_a_folder_rename_onto_one_another_writer_created_is_the_merge_refusal(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir,
         mutate=lambda other: other.metadata.__setitem__("asset_folders", ["Shots", "Takes"]))

    response = _run(routes, f"PUT {P}/assets/folders", _put_request(
        dir_name, {"old_folder": "Shots", "new_folder": "Takes"}))

    assert response.status == 409 and _payload(response)["code"] == "folder_exists"
    assert pm.load_project(project_dir).get_asset("shot-1").folder == "Shots"


def test_a_folder_rename_whose_source_another_writer_removed_is_404(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    def remove_shots(other):
        other.get_asset("shot-1").folder = ""
        other.metadata["asset_folders"] = []

    _arm(monkeypatch, routes, project_dir, mutate=remove_shots)
    response = _run(routes, f"PUT {P}/assets/folders", _put_request(
        dir_name, {"old_folder": "Shots", "new_folder": "Takes"}))
    assert response.status == 404


def test_creating_a_folder_that_exists_is_a_verified_no_op(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = pm.load_project(project_dir).modified_at

    response = _run(routes, f"POST {P}/assets/folders",
                    _put_request(dir_name, {"folder": "Shots"}, method="POST"))

    assert response.status == 200 and "Shots" in _payload(response)["folders"]
    assert pm.load_project(project_dir).modified_at == before


def test_a_saved_selection_re_applied_takes_its_name_and_index_from_the_committed_list(
        tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=lambda other: other.get_scene("s1")
         .saved_selections.append({"name": "Theirs", "start": 1, "end": 2}))

    response = _run(routes, f"POST {SCENE}/saved_selections", _put_request(
        dir_name, {"start": 5, "end": 9}, method="POST", match={"scene_id": "s1"}))

    payload = _payload(response)
    assert payload["index"] == 3 and payload["entry"]["name"] == "Selection 4"
    names = [row["name"] for row in pm.load_project(project_dir).get_scene("s1").saved_selections]
    assert names == ["Keep", "Drop", "Theirs", "Selection 4"]


def test_a_scene_create_re_applied_creates_one_scene(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir,
         mutate=lambda other: setattr(other.get_scene("s2"), "order", 9))

    response = _run(routes, f"POST {P}/scenes", _put_request(
        dir_name, {"name": "Three", "duration_frames": 48}, method="POST"))

    assert response.status == 201
    disk = pm.load_project(project_dir)
    assert [scene.name for scene in disk.scenes] == ["One", "Two", "Three"]
    # Its order comes from the document it committed to.
    assert disk.get_scene(_payload(response)["scene_id"]).order == 10


def test_a_bad_body_is_refused_before_any_load(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    loads = []
    real = routes._load_project_from_request
    monkeypatch.setattr(routes, "_load_project_from_request",
                        lambda *a, **k: loads.append(1) or real(*a, **k))
    for key, body in ((f"PUT {P}", {"fps": "fast"}), (f"PUT {P}", {"metadata": "x"}),
                      (f"POST {P}/assets/folders", {"folder": " "}),
                      (f"PUT {P}/assets/bulk-move", {"asset_ids": "shot-1"})):
        method = key.split(" ", 1)[0]
        assert _run(routes, key, _put_request(dir_name, body, method=method)).status == 400
    assert loads == []


# -- PUT /project ---------------------------------------------------------------------

@pytest.mark.parametrize("field", ["frame_constraint", "dimension_constraint", "audio_constraint"])
def test_a_heal_skips_when_another_window_switched_the_template_between_attempts(
        field, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=lambda other: setattr(other, "template_id", "ltx-2.3"))

    response = _run(routes, f"PUT {P}", _put_request(
        dir_name, {field: {"step": 8, "offset": 1}, f"{field}_template_id": "free"}))

    assert response.status == 200
    disk = pm.load_project(project_dir)
    assert disk.template_id == "ltx-2.3" and getattr(disk, field) is None
    assert disk.metadata["concurrent"] == ["after-first-load"]


def test_a_mismatched_guard_drops_only_its_own_field(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    response = _run(routes, f"PUT {P}", _put_request(dir_name, {
        "name": "Kept", "frame_constraint": {"step": 8, "offset": 1},
        "frame_constraint_template_id": "ltx-2.3",
        "audio_constraint": {"rate": 48000, "block": 1920}, "audio_constraint_template_id": "free"}))

    assert response.status == 200
    disk = pm.load_project(project_dir)
    assert disk.name == "Kept" and disk.frame_constraint is None
    assert disk.audio_constraint == {"rate": 48000, "block": 1920}


def test_a_heal_that_changes_nothing_is_a_verified_no_op(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = pm.load_project(project_dir).modified_at
    verified = []
    real = routes.verify_project_version
    monkeypatch.setattr(routes, "verify_project_version",
                        lambda project, **kw: verified.append(kw) or real(project, **kw))

    response = _run(routes, f"PUT {P}", _put_request(
        dir_name, {"frame_constraint": None, "frame_constraint_template_id": "free"}))

    assert response.status == 200 and len(verified) == 1
    assert pm.load_project(project_dir).modified_at == before


def test_a_profile_in_use_keeps_its_top_level_usages(tmp_path, monkeypatch):
    from server import prompt_context
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    project = pm.load_project(project_dir)
    profile = prompt_context.normalize_profile({
        "profile_id": "custom", "version": "1", "template_id": "standard",
        "capabilities": {}, "writing_aids": []})
    project.prompt_context_profiles = [profile]
    project.get_scene("s1").prompt_context_profile_id = "custom@1"
    pm.save_project(project, notify=False)

    response = _run(routes, f"PUT {P}", _put_request(dir_name, {"prompt_context_profiles": []}))

    assert response.status == 409
    payload = _payload(response)
    assert payload["code"] == "prompt_context_profile_in_use"
    assert payload["usages"][0]["type"] == "scene"


def test_a_proxy_timing_change_tells_the_worker_once(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(routes.proxy_media, "worker",
                        lambda: type("W", (), {"settings_changed": lambda self, d: calls.append(d)})())
    _arm(monkeypatch, routes, project_dir)

    response = _run(routes, f"PUT {P}", _put_request(dir_name, {
        "metadata": {routes.proxy_media.METADATA_TIMING_KEY: routes.proxy_media.TIMING_MANUAL}}))

    assert response.status == 200
    assert calls == [project_dir]


# -- Add Frame to Guides --------------------------------------------------------------

def _snapshot_request(dir_name):
    return _Request(match_info={"project_id": dir_name}, body={"multipart": {
        "file": _png_bytes(), "metadata": json.dumps({"source_path": "media/clip-1.mp4"})}})


def _extract_request(dir_name):
    return _Request(match_info={"project_id": dir_name}, body={"asset_id": "clip-1", "frame_index": 2})


_DERIVED = [
    (f"POST {P}/assets/viewport_snapshot", _snapshot_request),
    (f"POST {P}/assets/extract_frame", _extract_request),
]

_OUTPUT_FRAME = f"POST {P}/assets/output-frame"


def _output_frame_request(dir_name):
    return _Request(match_info={"project_id": dir_name}, body={"multipart": {
        "file": _png_bytes(), "metadata": json.dumps({"item": {"prompt_id": "p1", "source": "9"},
                                                      "position": 1, "frame": 4, "media_time": 0.2})}})


# A View pane's frame (Plan A Phase 2) commits through the same helper; it has no
# source asset, so the source-removed case does not apply to it.
_DERIVED_ALL = _DERIVED + [(_OUTPUT_FRAME, _output_frame_request)]


def _prepare(key, routes, monkeypatch):
    """The output-frame route checks its run output (`_check_output_item`, tested in
    test_view_output_frame.py): stubbed to a published output here."""
    if key != _OUTPUT_FRAME:
        return
    monkeypatch.setattr(routes, "_check_output_item", lambda _raw: {
        "code": "", "revision": "3:4", "resolved": routes.output_assets.Resolved(
            prompt_id="p1", source="9", real_node="9", found_in="run", title="Hero",
            entry={"channel": "gifs", "file": {"filename": "a.mp4", "subfolder": "", "type": "temp"}})})


def _publish_hook(monkeypatch, routes, after_publish):
    """Run ``after_publish(final_path)`` right after the image is published to Media."""
    real = routes.atomic_replace

    def replace(src, dst, *args, **kwargs):
        result = real(src, dst, *args, **kwargs)
        if upload_streaming.UPLOAD_STAGING_DIRNAME in str(src):
            after_publish(dst)
        return result

    monkeypatch.setattr(routes, "atomic_replace", replace)


@pytest.mark.parametrize("key, make_request", _DERIVED_ALL)
def test_a_sync_placeholder_for_the_published_image_is_upgraded_in_place(
        key, make_request, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _prepare(key, routes, monkeypatch)
    discovered = []

    def sync_discovers(final_path):
        # The real discovery phase: a silent, non-bumping save of a placeholder.
        project = pm.load_project(project_dir)
        routes._save_versioned_sync_phase(
            project, routes._sync_media_folder, lambda: pm.load_project(project_dir))
        stored = pm.load_project(project_dir)
        discovered.append(next(asset.asset_id for asset in stored.assets
                               if os.path.basename(asset.path) == os.path.basename(final_path)))

    _publish_hook(monkeypatch, routes, sync_discovers)

    response = _run(routes, key, make_request(dir_name))

    assert response.status == 201, _payload(response)
    payload = _payload(response)
    assert payload["asset_id"] == discovered[0], "the placeholder's id is kept"
    disk = pm.load_project(project_dir)
    same_path = [asset for asset in disk.assets if asset.path == payload["path"]]
    assert len(same_path) == 1 and same_path[0].name != os.path.basename(payload["path"])


@pytest.mark.parametrize("key, make_request", _DERIVED)
def test_a_source_removed_between_attempts_is_409_and_leaves_no_file(
        key, make_request, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = _media_files(project_dir)
    real = routes._commit_registered_write
    armed = {"left": 1}

    def remove_source(request, route_key, apply_fn, **kwargs):
        if kwargs.get("first_project") is not None and armed["left"]:
            armed["left"] -= 1
            _write_concurrently(project_dir, "removed", lambda other: other.assets.remove(
                other.get_asset("clip-1")))
        return real(request, route_key, apply_fn, **kwargs)

    monkeypatch.setattr(routes, "_commit_registered_write", remove_source)

    response = _run(routes, key, make_request(dir_name))

    assert response.status == 409 and _payload(response)["code"] == "source_changed"
    assert _media_files(project_dir) == before
    assert _staged_files(project_dir) == []


@pytest.mark.parametrize("key, make_request", _DERIVED_ALL)
def test_a_failed_save_removes_the_published_and_staged_files(key, make_request, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _prepare(key, routes, monkeypatch)
    before = _media_files(project_dir)

    def failing_save(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(routes, "save_project", failing_save)

    response = _run(routes, key, make_request(dir_name))

    assert response.status == 500
    assert _media_files(project_dir) == before
    assert _staged_files(project_dir) == []
    assert not upload_streaming._ACTIVE_PATHS


@pytest.mark.parametrize("key, make_request", _DERIVED_ALL)
def test_a_version_conflict_on_every_attempt_is_a_conflict_not_a_500(
        key, make_request, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _prepare(key, routes, monkeypatch)
    before = _media_files(project_dir)
    real = routes.save_project

    def always_beaten(project, **kwargs):
        _write_concurrently(project_dir, "beaten")
        return real(project, **kwargs)

    monkeypatch.setattr(routes, "save_project", always_beaten)

    # Coded since write pipeline Phase 5, so the browser never retries it: the image
    # was published, and a resend could make a second asset.
    response = _run(routes, key, make_request(dir_name))
    assert response.status == 409 and _payload(response)["code"] == "derived_image_conflict"
    assert _media_files(project_dir) == before
    assert _staged_files(project_dir) == []


@pytest.mark.parametrize("key, make_request", _DERIVED_ALL)
def test_a_failed_thumbnail_still_answers_the_committed_asset(key, make_request, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _prepare(key, routes, monkeypatch)

    def broken(*args, **kwargs):
        raise RuntimeError("thumbnailer broke")

    monkeypatch.setattr(routes, "ensure_thumbnail", broken)

    response = _run(routes, key, make_request(dir_name))

    assert response.status == 201
    assert pm.load_project(project_dir).get_asset(_payload(response)["asset_id"]) is not None


@pytest.mark.parametrize("stage", ["produce", "commit"])
def test_a_cancelled_request_leaves_the_worker_to_finish_and_clean_up(stage, tmp_path, monkeypatch):
    """The request is cancelled while the worker decodes or commits: the worker still
    owns the file, finishes (here: commits), and leaves no orphan; while it runs, the
    stale-part sweep leaves its staged file alone."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    swept = []
    if stage == "produce":
        real_write = routes.write_png

        def slow_write(path, *args, **kwargs):
            # The staged file exists; the worker is still producing it.
            real_write(path, *args, **kwargs)
            started.set()
            release.wait(10)

        monkeypatch.setattr(routes, "write_png", slow_write)
    else:
        real_save = routes.save_project

        def slow_save(project, **kwargs):
            started.set()
            release.wait(10)
            return real_save(project, **kwargs)

        monkeypatch.setattr(routes, "save_project", slow_save)
    monkeypatch.setattr(upload_streaming, "UPLOAD_STALE_AGE_SEC", -1)
    staging = Path(project_dir) / "media" / upload_streaming.UPLOAD_STAGING_DIRNAME
    handler = next(route.handler for route in routes.routes
                   if route.method == "POST" and route.path.endswith("/assets/extract_frame"))

    async def scenario():
        task = asyncio.create_task(handler(_extract_request(dir_name)))
        await asyncio.to_thread(started.wait, 10)
        if stage == "produce":
            upload_streaming._sweep_stale_parts(str(staging))
            swept.append(_staged_files(project_dir))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        for _ in range(200):
            with pm.allow_project_lock_on_loop("the test polls what the cancelled route committed"):
                landed = any(a.name == "Frame 2" for a in pm.load_project(project_dir).assets)
            if not upload_streaming._ACTIVE_PATHS and not _staged_files(project_dir) and landed:
                break
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    if stage == "produce":
        assert swept and len(swept[0]) == 1, "the sweep left the live staged file"
    disk = pm.load_project(project_dir)
    frames = [asset for asset in disk.assets if asset.name == "Frame 2"]
    registered = {os.path.basename(asset.path) for asset in disk.assets}
    assert all(name in registered for name in _media_files(project_dir)), "no unregistered file"
    assert len(frames) == 1, "the worker the request started still committed, once"
    assert _staged_files(project_dir) == [] and not upload_streaming._ACTIVE_PATHS


# -- the runtime floor ------------------------------------------------------------------

def test_a_request_loaded_project_saved_bare_loses_to_a_concurrent_writer(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    project = routes._load_project_from_request(_put_request(dir_name, None, method="POST"))
    _write_concurrently(project_dir, "other")
    project.name = "would overwrite"

    with pytest.raises(pm.ProjectVersionConflict):
        pm.save_project(project)

    assert pm.load_project(project_dir).metadata["concurrent"] == ["other"]


def test_a_versionless_request_load_is_guarded_on_its_empty_version(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    path = Path(project_dir) / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["modified_at"] = ""
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    project = routes._load_project_from_request(_put_request(dir_name, None, method="POST"))
    assert project._expected_modified_at == ""
    first = pm.load_project(project_dir)
    pm.save_project(first, expected_modified_at="", notify=False)  # another writer's first version

    with pytest.raises(pm.ProjectVersionConflict):
        pm.save_project(project)


def test_a_read_load_arms_no_floor(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    project = routes._load_project_from_request(_put_request(dir_name, None, method="GET"))
    assert not hasattr(project, "_expected_modified_at")


# -- read-shaped routes write nothing ---------------------------------------------------

def _needs_backfill(project_dir):
    project = pm.load_project(project_dir)
    project.get_scene("s1").clips.append(ClipReference(
        clip_id="old-clip", source_path="media/shot-1.png", timeline_start_frame=0,
        timeline_end_frame=10, source_in_frame=0, source_out_frame=10, total_source_frames=0))
    pm.save_project(project, notify=False)
    return (Path(project_dir) / "project.json").read_bytes()


def test_bulk_usages_and_reveal_never_write_the_project(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    stored = _needs_backfill(project_dir)
    monkeypatch.setattr(routes, "_reveal_in_file_manager", lambda path: (True, ""))
    stale = {"If-Match": '"not-the-version"'}

    usages = _run(routes, f"POST {P}/assets/bulk-usages", _Request(
        match_info={"project_id": dir_name}, body={"asset_ids": ["shot-1"]}, headers=stale))
    reveal = _run(routes, f"POST {P}/reveal", _Request(match_info={"project_id": dir_name}, headers=stale))

    assert usages.status == 200 and reveal.status == 200
    assert (Path(project_dir) / "project.json").read_bytes() == stored


def test_a_mutating_helper_route_still_repairs_on_its_load(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _needs_backfill(project_dir)

    _run(routes, f"POST {P}/assets/folders", _put_request(dir_name, {"folder": "New"}, method="POST"))

    clip = pm.load_project(project_dir).get_scene("s1").clips[-1]
    assert clip.total_source_frames == 10


def test_a_sync_phase_on_a_versionless_project_is_guarded_on_its_empty_version(tmp_path, monkeypatch):
    """Bug tracker, re-checked for 1c: `_save_versioned_sync_phase` passes `""` through,
    and `""` is a precondition, so a sync that loaded before another writer's first
    version reloads onto it instead of overwriting it."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    path = Path(project_dir) / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["modified_at"] = ""
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    stale = pm.load_project(project_dir)
    _write_concurrently(project_dir, "first-version")  # the other writer's guarded first save
    attempts = []

    def touch(project):
        attempts.append(project.modified_at)
        project.metadata["synced"] = True
        return True

    routes._save_versioned_sync_phase(stale, touch, lambda: pm.load_project(project_dir))

    assert attempts[0] == "" and attempts[1] != ""
    stored = pm.load_project(project_dir)
    assert stored.metadata["concurrent"] == ["first-version"] and stored.metadata["synced"] is True


def test_an_unreadable_project_is_a_server_fault_not_a_bad_request(tmp_path, monkeypatch):
    """Audit 1c, finding 4: the route arms answer a request's `ValueError` with 400, but
    an unreadable `project.json` (a `JSONDecodeError`) is the server's, so it escapes."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    (Path(project_dir) / "project.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _run(routes, f"PUT {P}/assets/{{asset_id}}",
             _put_request(dir_name, {"favorite": True}, match={"asset_id": "shot-1"}))
