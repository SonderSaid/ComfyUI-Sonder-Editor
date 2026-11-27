"""The media sync's Trash purge is its own commit, and the sync's phases each commit
against the version they loaded (write pipeline 1b).

Before 1b the purge unlinked media inside the scan, then saved without a version bump:
a restore racing it kept its record and lost its bytes, and an older writer could pass
the compare-and-swap and republish a record whose media was gone.
"""
import asyncio
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from test_project_mutation_pipeline_backend import (
    DummyRequest, _load_route_module, _route_handler)
from server import project_manager as pm
from server.timeline_state import Asset


def _png(path, colour=(10, 20, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), colour).save(buffer, "PNG")
    path.write_bytes(buffer.getvalue())


def _project(tmp_path, assets):
    """A project on disk holding `assets` ({id: trashed}), each with real media."""
    project = pm.create_project("Purge", 24, 512, 512, "free", str(tmp_path))
    loaded = pm.load_project(project.project_dir)
    for index, (asset_id, trashed) in enumerate(assets.items()):
        _png(Path(project.project_dir) / "media" / f"{asset_id}.png", (index * 40, 10, 10))
        loaded.assets.append(Asset(asset_id=asset_id, name=asset_id, asset_type="image",
                                   path=f"media/{asset_id}.png",
                                   trashed_at="2000-01-01T00:00:00" if trashed else ""))
    pm.save_project(loaded, notify=False)
    return Path(project.project_dir)


def _purge(routes, project_dir):
    return routes._commit_sync_purge(
        pm.load_project(str(project_dir)), 30, None,
        reload_project=lambda: pm.load_project(str(project_dir)))


def _media(project_dir, asset_id):
    return project_dir / "media" / f"{asset_id}.png"


def test_a_restore_landing_while_the_purge_is_staged_keeps_its_record_and_bytes(
        tmp_path, monkeypatch):
    """The restore commits between the purge's staging and its save: the purge's
    compare-and-swap fails, its staged bytes go back, and the retry no longer chooses
    the restored asset."""
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"old": True})
    real_save = routes.save_project
    saves = []

    def restore_wins_first(project, **kwargs):
        saves.append(kwargs)
        if len(saves) == 1:
            assert not _media(project_dir, "old").exists(), "staged by now"
            other = pm.load_project(str(project_dir))
            other.get_asset("old").trashed_at = ""
            pm.save_project(other, notify=False)
        return real_save(project, **kwargs)

    monkeypatch.setattr(routes, "save_project", restore_wins_first)

    _purge(routes, project_dir)

    disk = pm.load_project(str(project_dir))
    assert disk.get_asset("old") is not None and disk.get_asset("old").trashed_at == ""
    assert _media(project_dir, "old").exists(), "the restored asset lost its media"
    assert not (project_dir / "media" / routes.TRASH_STAGING_DIRNAME).exists()
    assert len(saves) == 1, "the retry chose nothing, so it saved nothing"


def test_a_restore_after_the_purge_committed_finds_the_asset_gone(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"old": True})
    base = pm.load_project(str(project_dir)).modified_at

    _purge(routes, project_dir)

    disk = pm.load_project(str(project_dir))
    assert disk.get_asset("old") is None and not _media(project_dir, "old").exists()
    assert disk.modified_at > base, "a deletion bumps the version like any other"
    late_restore = pm.load_project(str(project_dir))
    assert late_restore.get_asset("old") is None


def test_the_purge_saves_with_a_bump_and_a_notify_and_unlinks_only_after(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"old": True, "kept": False})
    real_save = routes.save_project
    seen = []

    def spy(project, **kwargs):
        seen.append({"kwargs": dict(kwargs), "media_at_save": _media(project_dir, "old").exists(),
                     "staged_at_save": any((project_dir / "media" / routes.TRASH_STAGING_DIRNAME).glob("*"))})
        return real_save(project, **{**kwargs, "notify": False})  # no subscribers in a test

    monkeypatch.setattr(routes, "save_project", spy)

    _purge(routes, project_dir)

    [save] = seen
    assert save["kwargs"].get("bump_modified_at", True) is True
    assert "notify" not in save["kwargs"] or save["kwargs"]["notify"] is True
    assert save["media_at_save"] is False and save["staged_at_save"] is True
    assert not _media(project_dir, "old").exists()
    assert _media(project_dir, "kept").exists()


def test_a_purge_that_loses_every_attempt_puts_everything_back(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"old": True})

    def always_conflicts(project, **kwargs):
        raise pm.ProjectVersionConflict(project_dir=str(project_dir), expected_modified_at="x",
                                        actual_modified_at="y", current_data={})

    monkeypatch.setattr(routes, "save_project", always_conflicts)

    _purge(routes, project_dir)

    disk = pm.load_project(str(project_dir))
    assert disk.get_asset("old") is not None
    assert _media(project_dir, "old").exists()
    assert not (project_dir / "media" / routes.TRASH_STAGING_DIRNAME).exists()


def test_an_asset_staging_cannot_take_or_a_pending_generation_holds_stays_in_trash(
        tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"long-path": True, "frozen": True, "gone": True})
    real_stage = routes._StagedMediaBatch.stage

    def stage(self, project, asset, *args, **kwargs):
        if asset.asset_id == "long-path":
            raise OSError("The filename or extension is too long")
        return real_stage(self, project, asset, *args, **kwargs)

    real_usages = routes._aggregate_asset_usages

    def usages(project, assets):
        if [asset.asset_id for asset in assets] == ["frozen"]:
            return {"usages": [{"type": "queued_reference_input"}], "usage_count": 1}
        return real_usages(project, assets)

    monkeypatch.setattr(routes._StagedMediaBatch, "stage", stage)
    monkeypatch.setattr(routes, "_aggregate_asset_usages", usages)

    _purge(routes, project_dir)

    disk = pm.load_project(str(project_dir))
    assert disk.get_asset("long-path") is not None and _media(project_dir, "long-path").exists()
    assert disk.get_asset("frozen") is not None and _media(project_dir, "frozen").exists()
    assert disk.get_asset("gone") is None and not _media(project_dir, "gone").exists()


def test_a_media_replacement_is_announced_once_and_the_next_sync_saves_nothing(
        tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"clip": False})
    passes = iter([True, False])

    def scan(project):
        if next(passes):
            project.get_asset("clip").media_replaced_at = "2026-11-27T00:00:00"
            return True
        return False

    saves = []
    real_save = routes.save_project

    def spy(project, **kwargs):
        saves.append({key: kwargs.get(key) for key in ("bump_modified_at", "notify")})
        return real_save(project, **{**kwargs, "notify": False})

    monkeypatch.setattr(routes, "_sync_media_folder", scan)
    monkeypatch.setattr(routes, "save_project", spy)
    reload = lambda: pm.load_project(str(project_dir))  # noqa: E731

    routes._sync_media_folder_versioned(reload(), reload_project=reload)
    routes._sync_media_folder_versioned(reload(), reload_project=reload)

    assert saves == [{"bump_modified_at": True, "notify": True}]


def test_a_discovery_scan_is_silent(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {})
    saves = []
    real_save = routes.save_project
    monkeypatch.setattr(routes, "save_project", lambda project, **kwargs: (
        saves.append({key: kwargs.get(key) for key in ("bump_modified_at", "notify")})
        or real_save(project, **kwargs)))
    _png(project_dir / "media" / "found.png")
    reload = lambda: pm.load_project(str(project_dir))  # noqa: E731

    routes._sync_media_folder_versioned(reload(), reload_project=reload)

    assert saves == [{"bump_modified_at": False, "notify": False}]
    assert any(asset.path == "media/found.png" for asset in reload().assets)


def test_a_sync_whose_scan_saves_is_not_refused_by_its_own_version(tmp_path, monkeypatch):
    """Phase 2 used to reload through the request's `If-Match`, which the scan's own
    save had just made stale: the sync answered 409 to itself."""
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {})
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    _png(project_dir / "media" / "found.png")
    version = pm.load_project(str(project_dir)).modified_at
    handler = _route_handler(routes, "POST", "/sonder-editor/project/{project_id}/assets/sync")

    response = asyncio.run(handler(DummyRequest(
        match_info={"project_id": project_dir.name}, method="POST",
        headers={"If-Match": version})))

    assert response.status == 200, response.body
    payload = json.loads(response.body)
    assert any(asset["path"] == "media/found.png" for asset in payload["assets"])


def _staging_is_empty(routes, project_dir):
    staging = project_dir / "media" / routes.TRASH_STAGING_DIRNAME
    return not staging.exists() or not any(staging.iterdir())


def test_a_reload_that_fails_after_a_conflict_puts_the_staged_media_back_first(
        tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"old": True})

    def conflict(project, **kwargs):
        raise pm.ProjectVersionConflict(project_dir=str(project_dir), expected_modified_at="x",
                                        actual_modified_at="y", current_data={})

    monkeypatch.setattr(routes, "save_project", conflict)

    def unreadable():
        raise routes.ProjectStorageError("component unreadable")

    with pytest.raises(routes.ProjectStorageError):
        routes._commit_sync_purge(pm.load_project(str(project_dir)), 30, None,
                                  reload_project=unreadable)

    assert pm.load_project(str(project_dir)).get_asset("old") is not None
    assert _media(project_dir, "old").exists()
    assert _staging_is_empty(routes, project_dir)


def test_a_usage_scan_that_fails_mid_purge_puts_the_staged_media_back(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _project(tmp_path, {"first": True, "second": True})
    real_scan = routes._aggregate_asset_usages
    scanned = []

    def scan_then_fail(project, assets):
        scanned.append(assets[0].asset_id)
        if len(scanned) > 1:
            raise routes.ProjectStorageError("component unreadable")
        return real_scan(project, assets)

    monkeypatch.setattr(routes, "_aggregate_asset_usages", scan_then_fail)

    with pytest.raises(routes.ProjectStorageError):
        _purge(routes, project_dir)

    assert len(scanned) == 2, "the first asset was staged before the second scan failed"
    for asset_id in ("first", "second"):
        assert _media(project_dir, asset_id).exists()
    assert _staging_is_empty(routes, project_dir)
