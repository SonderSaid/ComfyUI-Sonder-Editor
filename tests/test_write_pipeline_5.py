"""Write pipeline Phase 5: browser writes go through the shared conflict handling.

The browser now retries a version conflict once on every gallery write. The server side
of that: a retried permanent delete acts only on what its dialog confirmed (still in
Trash, used nowhere its dialog did not show), bulk move and folder rename answer with the
committed records the galleries fold in instead of re-reading, Add Frame to Guides codes
a conflict raised after its image was published (never retried), and the two queue
DELETE routes are gone.
"""

import os
from pathlib import Path

import pytest

from server import project_manager as pm
from server.timeline_state import GuideFrame

from test_project_write_registry import P, _Request, _arm, _payload, _run, _setup, _write_concurrently
from test_write_pipeline_1c import _DERIVED, _media_files, _staged_files


def _post(dir_name, body, *, method="POST", match=None):
    return _Request(match_info={"project_id": dir_name, **(match or {})}, body=body, method=method)


def _restore(asset_id):
    def mutate(other):
        asset = other.get_asset(asset_id)
        asset.folder = asset.trash_previous_folder or ""
        asset.trashed_at = ""
        asset.trash_previous_folder = ""
    return mutate


def _use_as_guide(asset_id, frame=4):
    def mutate(other):
        other.get_scene("s1").guide_frames.append(
            GuideFrame(frame_index=frame, asset_id=asset_id, strength=1.0))
    return mutate


_PERMANENT = [
    (f"POST {P}/assets/permanent", lambda keys: {"asset_id": "gone-1", "confirmed_usage_keys": keys}),
    (f"POST {P}/assets/bulk-permanent-delete",
     lambda keys: {"asset_ids": ["gone-1", "gone-2"], "confirmed_usage_keys": keys}),
]


def _usage_keys(routes, project_dir, asset_id="gone-1"):
    """The keys a dialog for `asset_id` would show now (Rollback Phase 3)."""
    project = pm.load_project(project_dir)
    return [row["usage_key"] for row in routes._find_asset_usages(project, project.get_asset(asset_id))["usages"]]


# -- permanent delete acts on what was confirmed --------------------------------------

@pytest.mark.parametrize("key, body", _PERMANENT)
def test_a_permanent_delete_re_applied_after_another_window_restored_the_asset_deletes_nothing(
        key, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = _media_files(project_dir)
    # The first attempt conflicts with the restore and re-applies on its document.
    _arm(monkeypatch, routes, project_dir, mutate=_restore("gone-1"))

    response = _run(routes, key, _post(dir_name, body([])))

    assert response.status == 409
    payload = _payload(response)
    assert payload["code"] == "not_in_trash" and payload["asset_ids"] == ["gone-1"]
    disk = pm.load_project(project_dir)
    assert disk.get_asset("gone-1") is not None and not disk.get_asset("gone-1").trashed_at
    assert disk.get_asset("gone-2") is not None, "nothing of a refused bulk delete is deleted"
    assert _media_files(project_dir) == before


@pytest.mark.parametrize("key, body", _PERMANENT)
def test_a_permanent_delete_of_an_asset_already_out_of_trash_is_refused(key, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "restored", _restore("gone-1"))

    response = _run(routes, key, _post(dir_name, body([])))

    assert response.status == 409 and _payload(response)["code"] == "not_in_trash"
    assert pm.load_project(project_dir).get_asset("gone-1") is not None


@pytest.mark.parametrize("key, body", _PERMANENT)
def test_a_use_the_dialog_did_not_show_is_refused_and_keeps_the_asset(key, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _arm(monkeypatch, routes, project_dir, mutate=_use_as_guide("gone-1"))

    response = _run(routes, key, _post(dir_name, {**body([]), "force": True}))

    assert response.status == 409
    payload = _payload(response)
    assert payload["code"] == "usages_changed" and payload["usage_count"] == 1
    assert [row["usage_key"] for row in payload["usages"]] == _usage_keys(routes, project_dir)
    assert pm.load_project(project_dir).get_asset("gone-1") is not None


@pytest.mark.parametrize("key, body", _PERMANENT)
def test_the_confirmed_uses_delete_with_force(key, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "used", _use_as_guide("gone-1"))

    response = _run(routes, key, _post(dir_name, {**body(_usage_keys(routes, project_dir)), "force": True}))

    assert response.status == 200, _payload(response)
    assert pm.load_project(project_dir).get_asset("gone-1") is None


@pytest.mark.parametrize("key, body", _PERMANENT)
def test_fewer_usages_than_confirmed_pass(key, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    response = _run(routes, key, _post(dir_name, {**body(['["clip","gone-1","s1","gone"]']), "force": True}))

    assert response.status == 200, _payload(response)
    assert pm.load_project(project_dir).get_asset("gone-1") is None


@pytest.mark.parametrize("key, body", _PERMANENT)
@pytest.mark.parametrize("keys", [None, 0, "[]", [1], [None], {"k": 1}])
def test_a_permanent_delete_without_its_confirmed_keys_is_refused(key, body, keys, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    request_body = body([])
    if keys is None:
        request_body.pop("confirmed_usage_keys")
        request_body["expected_usage_count"] = 0  # the Phase 5 body is not read
    else:
        request_body["confirmed_usage_keys"] = keys

    response = _run(routes, key, _post(dir_name, request_body))

    assert response.status == 400 and _payload(response)["code"] == "confirmed_set_required"
    assert pm.load_project(project_dir).get_asset("gone-1") is not None


def test_a_usage_refusal_without_a_code_still_asks_for_confirmation(tmp_path, monkeypatch):
    """Confirmed usages without `force` keep the code-less 409 the gallery confirms."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "used", _use_as_guide("gone-1"))

    response = _run(routes, f"POST {P}/assets/permanent",
                    _post(dir_name, {"asset_id": "gone-1",
                                     "confirmed_usage_keys": _usage_keys(routes, project_dir)}))

    assert response.status == 409 and "code" not in _payload(response)


# -- bulk move and folder rename answer with the committed records ---------------------

def _trash(asset_id):
    def mutate(other):
        asset = other.get_asset(asset_id)
        asset.trash_previous_folder = asset.folder
        asset.folder = ""
        asset.trashed_at = "2026-11-30T10:00:00"
    return mutate


def test_bulk_move_answers_the_records_and_folders_it_committed_after_a_re_application(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    # Another window trashes shot-1 between the load and the save: the re-applied move
    # retargets its Restore folder, and the answer says so.
    _arm(monkeypatch, routes, project_dir, mutate=_trash("shot-1"))

    response = _run(routes, f"PUT {P}/assets/bulk-move",
                    _post(dir_name, {"asset_ids": ["shot-1", "gone-2"], "folder": "Moved"}, method="PUT"))

    assert response.status == 200, _payload(response)
    payload = _payload(response)
    disk = pm.load_project(project_dir)
    assert "Moved" in payload["folders"] and payload["folders"] == routes._collect_asset_folders(disk)
    records = {record["asset_id"]: record for record in payload["assets"]}
    assert set(records) == {"shot-1", "gone-2"}
    for asset_id, record in records.items():
        asset = disk.get_asset(asset_id)
        assert record["folder"] == (asset.folder or "")
        assert record["trash_previous_folder"] == (asset.trash_previous_folder or "")
        assert record["trashed_at"] == (asset.trashed_at or "")
        assert record["name"] == asset.name and record["favorite"] == bool(asset.favorite)
    assert records["shot-1"]["trash_previous_folder"] == "Moved" and records["shot-1"]["folder"] == ""


def test_a_bulk_move_into_a_new_folder_lists_it(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    response = _run(routes, f"PUT {P}/assets/bulk-move",
                    _post(dir_name, {"asset_ids": ["shot-1"], "folder": "Fresh/Sub"}, method="PUT"))

    payload = _payload(response)
    assert "Fresh/Sub" in payload["folders"]
    assert payload["assets"][0]["folder"] == "Fresh/Sub"


def _trash_from_shots(other):
    asset = other.get_asset("gone-1")
    asset.trash_previous_folder = "Shots/Close"


def test_a_folder_rename_renames_the_restore_folder_of_assets_in_trash(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "trashed-from-shots", _trash_from_shots)

    response = _run(routes, f"PUT {P}/assets/folders",
                    _post(dir_name, {"old_folder": "Shots", "new_folder": "Takes"}, method="PUT"))

    assert response.status == 200, _payload(response)
    payload = _payload(response)
    disk = pm.load_project(project_dir)
    assert disk.get_asset("gone-1").trash_previous_folder == "Takes/Close"
    assert disk.get_asset("gone-1").trashed_at, "it stays in Trash"
    assert payload["assets_moved"] == 1, "a live asset count, as before"
    records = {record["asset_id"]: record for record in payload["assets"]}
    assert set(records) == {"shot-1", "gone-1"}
    assert records["shot-1"]["folder"] == "Takes"
    assert records["gone-1"]["trash_previous_folder"] == "Takes/Close"
    # Restore puts it in the renamed folder, not the old name.
    restored = _run(routes, f"POST {P}/assets/restore", _post(dir_name, {"asset_id": "gone-1"}))
    assert _payload(restored)["folder"] == "Takes/Close"
    assert "Shots" not in pm.load_project(project_dir).metadata.get("asset_folders", [])


def test_a_folder_rename_leaves_assets_outside_the_folder_as_stored(tmp_path, monkeypatch):
    """Found by the "before" run: every asset's folder was rewritten in its normalized
    spelling, so a stored `"Takes/Soundtrack "` became `"Takes/Soundtrack"`."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "odd-spelling",
                        lambda other: setattr(other.get_asset("gone-2"), "folder", "Takes/Soundtrack "))
    _write_concurrently(project_dir, "live",
                        lambda other: (setattr(other.get_asset("gone-2"), "trashed_at", ""),))

    response = _run(routes, f"PUT {P}/assets/folders",
                    _post(dir_name, {"old_folder": "Shots", "new_folder": "Takes2"}, method="PUT"))

    assert response.status == 200, _payload(response)
    disk = pm.load_project(project_dir)
    assert disk.get_asset("gone-2").folder == "Takes/Soundtrack ", "untouched, spelling and all"
    assert [r["asset_id"] for r in _payload(response)["assets"]] == ["shot-1"]


def test_a_folder_rename_answers_the_records_of_the_attempt_that_committed(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    # Another window favorites shot-1 meanwhile: both changes survive and the record
    # carries the committed favorite.
    _arm(monkeypatch, routes, project_dir,
         mutate=lambda other: setattr(other.get_asset("shot-1"), "favorite", True))

    response = _run(routes, f"PUT {P}/assets/folders",
                    _post(dir_name, {"old_folder": "Shots", "new_folder": "Takes"}, method="PUT"))

    payload = _payload(response)
    disk = pm.load_project(project_dir)
    assert disk.get_asset("shot-1").folder == "Takes" and disk.get_asset("shot-1").favorite
    assert payload["assets"] == [{**payload["assets"][0], "asset_id": "shot-1", "folder": "Takes",
                                  "favorite": True}]


# -- Add Frame to Guides: a conflict after the publish is coded --------------------------

@pytest.mark.parametrize("key, make_request", _DERIVED)
def test_a_conflict_after_the_publish_is_derived_image_conflict_and_leaves_nothing(
        key, make_request, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = _media_files(project_dir)
    assets_before = len(pm.load_project(project_dir).assets)
    real = routes.save_project

    def always_beaten(project, **kwargs):
        _write_concurrently(project_dir, "beaten")
        return real(project, **kwargs)

    monkeypatch.setattr(routes, "save_project", always_beaten)

    response = _run(routes, key, make_request(dir_name))

    assert response.status == 409
    assert _payload(response) == {"code": "derived_image_conflict",
                                  "error": "The project changed while the frame was saved. Try again."}
    assert _media_files(project_dir) == before
    assert _staged_files(project_dir) == []
    assert len(pm.load_project(project_dir).assets) == assets_before


@pytest.mark.parametrize("key, make_request", _DERIVED)
def test_a_stale_if_match_is_still_the_retryable_version_conflict(key, make_request, tmp_path, monkeypatch):
    """Refused at the route's validated load, before anything is read or staged."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    before = _media_files(project_dir)
    stale = pm.load_project(project_dir).modified_at
    _write_concurrently(project_dir, "moved-on")
    request = make_request(dir_name)
    request.headers["If-Match"] = stale

    with pytest.raises(pm.ProjectVersionConflict):
        _run(routes, key, request)
    assert _media_files(project_dir) == before
    assert _staged_files(project_dir) == []


# -- the queue DELETE routes are gone -----------------------------------------------------

def test_the_queue_delete_routes_are_gone(monkeypatch):
    from test_project_write_registry import _load_route_module
    routes = _load_route_module(monkeypatch)
    deletes = {route.path for route in routes.routes if route.method == "DELETE"}
    assert f"{P}/queue" not in deletes
    assert f"{P}/queue/{{job_id}}" not in deletes


def test_clear_completed_through_queue_mutations(tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    response = _run(routes, f"POST {P}/queue/mutations",
                    _post(dir_name, {"operations": [{"type": "clear_completed"}]}))

    assert response.status == 200
    assert [job["job_id"] for job in _payload(response)["queue"]] == ["waiting"]
    assert [job.job_id for job in pm.load_project(project_dir).generation_queue] == ["waiting"]
