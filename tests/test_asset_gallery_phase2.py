"""Tests for asset gallery Phase 2 plan-aligned semantics."""

import asyncio
import importlib
import json
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

from aiohttp import web
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server
import server.routes as routes
import server.media_helpers as media_helpers
import server.thumbnail_service as thumbnail_service
from server.project_manager import create_project, load_project, save_project
from server.timeline_state import Asset, AudioTrack, ClipReference, GenerationJob, GuideFrame, PromptSection, Scene, TimelineProject


class DummyRequest:
    def __init__(self, *, match_info=None, query=None, body=None):
        self.match_info = match_info or {}
        self.query = query or {}
        self._body = body
        self.content_length = 0 if body is None else len(json.dumps(body).encode("utf-8"))

    async def json(self):
        return self._body


def _make_project(tmp_path):
    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True)
    (project_dir / "cache" / "waveforms").mkdir(parents=True)
    return TimelineProject(project_dir=str(project_dir), name="Phase 2")


def _write_project_file(project, relative_path, content=b"x"):
    absolute = os.path.join(project.project_dir, relative_path)
    os.makedirs(os.path.dirname(absolute), exist_ok=True)
    with open(absolute, "wb") as handle:
        handle.write(content)
    return absolute


def _write_asset_cache(project, asset_id):
    thumb = os.path.join(project.project_dir, "cache", "thumbnails", f"{asset_id}.png")
    strip = os.path.join(project.project_dir, "cache", "thumbnails", f"{asset_id}_strip.jpg")
    strip_info = strip + ".json"
    waveform = os.path.join(project.project_dir, "cache", "waveforms", f"{asset_id}.json")
    for path in [thumb, strip, strip_info, waveform]:
        with open(path, "wb") as handle:
            handle.write(b"cache")
    return [thumb, strip, strip_info, waveform]


def _response_json(response):
    return json.loads(response.body.decode("utf-8"))


def test_discovery_includes_only_direct_exports_and_media_root(tmp_path):
    from PIL import Image
    from pathlib import Path
    project = _make_project(tmp_path)
    expected = {"media/root.png", "media/Exports/retained.png"}
    excluded = {"media/Exports/deeper/frame.png", "media/sequence/frame.png",
                "media/Exports/_tmp_work.png", "media/Exports/encode.tmp.png"}
    for relative in expected | excluded:
        path = Path(project.project_dir) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (2, 2)).save(path)
    assert routes._sync_media_folder(project)
    assert {asset.path.replace("\\", "/") for asset in project.assets} == expected
    assert all(asset.folder == "" and not asset.generation_params for asset in project.assets)
    assert not routes._sync_media_folder(project)


def test_discovered_export_conflict_merge_preserves_provenance_and_placeholder_id(tmp_path):
    from PIL import Image
    from pathlib import Path
    from server.project_commit import save_generated_project, snapshot_item_ids, created_ids_since
    from server.project_storage import has_generation_provenance
    project = _make_project(tmp_path)
    save_project(project, notify=False)
    produced = load_project(project.project_dir)
    base = produced.modified_at
    before = snapshot_item_ids(produced)
    path = Path(project.project_dir) / "media/Exports/export.png"
    path.parent.mkdir(exist_ok=True)
    Image.new("RGB", (4, 4)).save(path)
    produced.add_asset(Asset(asset_id="export-created", name="Export", asset_type="image",
        path="media/Exports/export.png", folder="Exports", width=4, height=4,
        generation_params={"editor_export": {"scene_id": "scene", "diagnostic": "must survive merge"}}))
    discovery = load_project(project.project_dir)
    assert routes._sync_media_folder(discovery)
    placeholder_id = discovery.assets[0].asset_id
    assert not discovery.assets[0].folder and not has_generation_provenance(discovery.assets[0])
    # A concurrent authoring write forces the established conflict/merge path.
    discovery.name = "Concurrent edit"
    save_project(discovery, notify=False)
    committed = save_generated_project(produced, base, created_ids=created_ids_since(before, produced))
    assert committed._asset_id_remap == {"export-created": placeholder_id}
    saved = load_project(project.project_dir)
    assert saved.name == "Concurrent edit" and len(saved.assets) == 1
    asset = saved.assets[0]
    assert asset.asset_id == placeholder_id and asset.folder == "Exports"
    assert has_generation_provenance(asset)
    assert asset.generation_params["editor_export"]["diagnostic"] == "must survive merge"
    raw = json.loads((Path(project.project_dir) / "project.json").read_text(encoding="utf-8"))
    assert raw["assets"][0]["has_frozen_provenance"] is True


def _load_route_module(monkeypatch):
    fake_prompt_server = SimpleNamespace(instance=SimpleNamespace(routes=web.RouteTableDef()))
    monkeypatch.setattr(server, "PromptServer", fake_prompt_server, raising=False)
    return importlib.reload(routes)


def _route_handler(route_module, method, path):
    for route in route_module.routes:
        if route.method == method and route.path == path:
            return route.handler
    raise AssertionError(f"Route not found: {method} {path}")


def test_asset_payload_marks_missing_from_disk(tmp_path):
    project = _make_project(tmp_path)
    existing_path = tmp_path / "project" / "media" / "clip.mp4"
    existing_path.write_bytes(b"video")

    existing = Asset(asset_id="vid1", asset_type="video", path="media/clip.mp4")
    missing = Asset(asset_id="img1", asset_type="image", path="media/missing.png")

    assert routes._asset_payload(project, existing)["missing"] is False
    assert routes._asset_payload(project, missing)["missing"] is True


def test_asset_payloads_use_shared_media_and_thumbnail_snapshots(tmp_path):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/existing.png", b"image-bytes")
    _write_project_file(project, "cache/thumbnails/img1.png", b"thumb")
    existing = Asset(asset_id="img1", asset_type="image", path="media/existing.png")
    missing = Asset(asset_id="img2", asset_type="image", path="media/missing.png")

    payloads = {
        payload["asset_id"]: payload
        for payload in routes._asset_payloads(project, [existing, missing])
    }

    assert payloads["img1"]["missing"] is False
    assert payloads["img1"]["has_thumbnail"] is True
    assert payloads["img1"]["size_bytes"] == len(b"image-bytes")
    assert payloads["img2"]["missing"] is True
    assert payloads["img2"]["has_thumbnail"] is False
    assert payloads["img2"]["size_bytes"] == 0


def test_fast_cached_asset_response_serves_direct_cache_hit(tmp_path, monkeypatch):
    base_dir = tmp_path / "projects"
    project_dir = base_dir / "Project A"
    cache_dir = project_dir / "cache" / "thumbnails"
    cache_dir.mkdir(parents=True)
    cached_file = cache_dir / "asset123.png"
    cached_file.write_bytes(b"thumb")
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(base_dir))

    request = DummyRequest(
        match_info={"project_id": "Project A", "asset_id": "asset123"},
        query={},
    )

    response = routes._fast_cached_asset_response(request, "thumbnails", "asset123.png")

    assert isinstance(response, web.FileResponse)
    assert response.headers["Cache-Control"] == "public, max-age=0, must-revalidate"


def test_fast_cached_asset_response_falls_back_for_path_query(tmp_path, monkeypatch):
    base_dir = tmp_path / "projects"
    project_dir = base_dir / "Project A"
    (project_dir / "cache" / "thumbnails").mkdir(parents=True)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(base_dir))
    request = DummyRequest(
        match_info={"project_id": "Project A", "asset_id": "asset123"},
        query={"path": str(project_dir)},
    )

    assert routes._fast_cached_asset_response(request, "thumbnails", "asset123.png") is None


def test_fast_cached_asset_response_rejects_traversal(tmp_path, monkeypatch):
    base_dir = tmp_path / "projects"
    project_dir = base_dir / "Project A"
    (project_dir / "cache" / "thumbnails").mkdir(parents=True)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(base_dir))
    request = DummyRequest(
        match_info={"project_id": "Project A", "asset_id": "asset123"},
        query={},
    )

    with pytest.raises(ValueError):
        routes._fast_cached_asset_response(request, "thumbnails", "../asset123.png")


def test_video_has_audio_returns_false_when_probe_fails(tmp_path, monkeypatch):
    video_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"video")

    class FailedProbe:
        returncode = 1
        stdout = ""
        stderr = ""

    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: FailedProbe())
    monkeypatch.setitem(sys.modules, "mutagen", SimpleNamespace(File=lambda filepath: None))
    monkeypatch.setitem(sys.modules, "torchaudio", SimpleNamespace(info=lambda filepath: (_ for _ in ()).throw(RuntimeError("probe failed"))))

    assert routes._video_has_audio(str(video_path)) is False


def test_ffmpeg_stderr_summary_omits_banner():
    stderr = "\n".join([
        "ffmpeg version 4.2.2 Copyright (c) 2000-2019 the FFmpeg developers",
        "  built with gcc 9.2.1",
        "  configuration: --enable-gpl",
        "Output file #0 does not contain any stream",
    ])

    assert routes._summarize_ffmpeg_stderr(stderr) == "Output file #0 does not contain any stream"
    assert routes._ffmpeg_no_audio_stderr(stderr) is True


def test_sync_media_folder_repairs_false_video_has_audio_flags(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/clip.mp4", b"video")
    project.assets = [
        Asset(asset_id="vid-1", asset_type="video", path="media/clip.mp4", has_audio=False),
    ]

    monkeypatch.setattr(routes, "_extract_asset_media_metadata", lambda *args, **kwargs: {
        "width": 640,
        "height": 360,
        "frame_count": 48,
        "fps": 24.0,
        "duration_sec": 2.0,
        "sample_rate": 0,
        "has_audio": True,
    })

    assert routes._sync_media_folder(project) is True
    assert project.assets[0].has_audio is True
    assert project.assets[0].has_audio_checked is True
    assert project.assets[0].media_probe_signature


def test_sync_media_folder_caches_no_audio_video_probe(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/silent.mp4", b"video")
    project.assets = [
        Asset(asset_id="vid-1", asset_type="video", path="media/silent.mp4", has_audio=False),
    ]

    calls = []

    def fake_probe(filepath, *_args, **_kwargs):
        calls.append(filepath)
        return {
            "width": 640,
            "height": 360,
            "frame_count": 48,
            "fps": 24.0,
            "duration_sec": 2.0,
            "sample_rate": 0,
            "has_audio": False,
        }

    monkeypatch.setattr(routes, "_extract_asset_media_metadata", fake_probe)

    assert routes._sync_media_folder(project) is True
    assert project.assets[0].has_audio is False
    assert project.assets[0].has_audio_checked is True
    assert project.assets[0].media_probe_signature
    assert routes._sync_media_folder(project) is False
    assert len(calls) == 1


def test_audio_duration_falls_back_to_ffmpeg_duration_when_ffprobe_missing(monkeypatch):
    calls = []

    class Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "missing-ffprobe":
            raise FileNotFoundError("ffprobe")
        return Result(
            returncode=1,
            stderr="Input #0, mp3\n  Duration: 00:00:16.69, start: 0.025057, bitrate: 192 kb/s\n  Stream #0:0: Audio: mp3, 48000 Hz, stereo\n",
        )

    monkeypatch.setattr(media_helpers, "_mutagen_audio_metadata", lambda _path: (0.0, 0))
    monkeypatch.setattr(media_helpers, "get_ffprobe_path", lambda: "missing-ffprobe")
    monkeypatch.setattr(media_helpers, "get_ffmpeg_path", lambda: "bundled-ffmpeg")
    monkeypatch.setattr(media_helpers.subprocess, "run", fake_run)

    assert media_helpers.probe_audio_duration("sound.mp3") == pytest.approx(16.69)
    assert calls[0][0] == "missing-ffprobe"
    assert calls[1][0] == "bundled-ffmpeg"


def test_waveform_generation_uses_ffmpeg_when_torchaudio_unavailable(tmp_path, monkeypatch):
    audio_path = tmp_path / "sound.mp3"
    audio_path.write_bytes(b"fake")
    output_path = tmp_path / "waveform.png"

    def fake_decode(path, *, sample_rate=44100, channels=1, timeout=60):
        assert str(path) == str(audio_path)
        return np.linspace(-1.0, 1.0, sample_rate // 10, dtype=np.float32), sample_rate

    monkeypatch.setattr(thumbnail_service, "decode_audio_samples", fake_decode)

    assert thumbnail_service.generate_audio_waveform(str(audio_path), str(output_path)) is True
    assert output_path.is_file()


def test_sync_media_folder_reprobes_failed_audio_duration_probe(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/no-duration.wav", b"audio")
    project.assets = [
        Asset(
            asset_id="aud-1",
            asset_type="audio",
            path="media/no-duration.wav",
            duration_sec=0,
            duration_checked=True,
        ),
    ]

    calls = []

    def fake_get_audio_duration(filepath):
        calls.append(filepath)
        return 0

    monkeypatch.setattr(routes, "_get_audio_duration", fake_get_audio_duration)

    assert routes._sync_media_folder(project) is True
    assert project.assets[0].duration_sec == 0
    assert project.assets[0].duration_checked is False
    assert project.assets[0].media_probe_signature
    assert routes._sync_media_folder(project) is False
    assert len(calls) == 2


def test_sync_media_folder_repairs_zero_duration_audio_and_one_frame_track(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/sound.mp3", b"audio")
    project.assets = [
        Asset(
            asset_id="aud-1",
            asset_type="audio",
            path="media\\sound.mp3",
            duration_sec=0,
            duration_checked=True,
        ),
    ]
    scene = Scene(scene_id="scene-1")
    scene.audio_tracks = [
        AudioTrack(source_path="media/sound.mp3", timeline_start_frame=10, timeline_end_frame=11, total_source_frames=1),
    ]
    project.scenes = [scene]

    monkeypatch.setattr(routes, "_get_audio_duration", lambda _filepath: 2.0)

    assert routes._sync_media_folder(project) is True
    assert project.assets[0].duration_sec == 2.0
    assert project.assets[0].duration_checked is True
    assert scene.audio_tracks[0].timeline_end_frame == 58
    assert scene.audio_tracks[0].total_source_frames == 48


def test_sync_media_folder_repairs_corrupt_video_metadata(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/bad.webm", b"video")
    project.assets = [
        Asset(
            asset_id="vid-1",
            asset_type="video",
            path="media/bad.webm",
            width=864,
            height=480,
            frame_count=-221360928884514624,
            fps=24.0,
            duration_sec=-9223372036854776.0,
            has_audio=True,
            has_audio_checked=True,
        ),
    ]

    monkeypatch.setattr(routes, "_extract_asset_media_metadata", lambda *args, **kwargs: {
        "width": 864,
        "height": 480,
        "frame_count": 313,
        "fps": 24.0,
        "duration_sec": 313 / 24.0,
        "sample_rate": 0,
        "has_audio": True,
    })

    assert routes._sync_media_folder(project) is True
    assert project.assets[0].frame_count == 313
    assert project.assets[0].duration_sec == pytest.approx(313 / 24.0)


def test_sync_media_folder_skips_new_unprobeable_media(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    _write_project_file(project, "media/broken.mp3", b"not-media")

    def fail_probe(*_args, **_kwargs):
        raise media_helpers.MediaProbeError("bad media")

    monkeypatch.setattr(routes, "_extract_asset_media_metadata", fail_probe)

    assert routes._sync_media_folder(project) is False
    assert project.assets == []


def test_import_rejects_unprobeable_media_and_removes_the_upload(tmp_path, monkeypatch):
    """A multipart import whose media cannot be probed answers 400 and leaves no
    asset, no published file and no staged upload behind."""
    from aiohttp import FormData
    from aiohttp.test_utils import TestClient, TestServer
    from server import upload_streaming

    route_module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    save_project(project)
    monkeypatch.setattr(upload_streaming, "UPLOAD_DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(route_module, "_load_project_from_request",
                        lambda _request, **_kwargs: load_project(project.project_dir))

    def fail_probe(*_args, **_kwargs):
        raise route_module.MediaProbeError("Could not probe audio metadata")

    monkeypatch.setattr(route_module, "_extract_asset_media_metadata", fail_probe)
    handler = _route_handler(route_module, "POST", "/sonder-editor/project/{project_id}/assets/import")

    async def scenario():
        app = web.Application()
        app.router.add_post("/sonder-editor/project/{project_id}/assets/import", handler)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            form = FormData()
            form.add_field("file", b"not-media", filename="source.mp3", content_type="audio/mpeg")
            response = await client.post("/sonder-editor/project/project/assets/import", data=form)
            return response.status, await response.json()
        finally:
            await client.close()

    status, payload = asyncio.run(scenario())

    assert status == 400
    assert payload["error"] == "Could not probe audio metadata"
    assert load_project(project.project_dir).assets == []
    media_dir = tmp_path / "project" / "media"
    assert [entry.name for entry in media_dir.rglob("*") if entry.is_file()] == []
    staging_dir = media_dir / upload_streaming.UPLOAD_STAGING_DIRNAME
    assert not staging_dir.exists() or not list(staging_dir.iterdir())

def test_sync_media_folder_reprobes_when_media_signature_changes(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    media_path = _write_project_file(project, "media/changing.mp4", b"video")
    project.assets = [
        Asset(asset_id="vid-1", asset_type="video", path="media/changing.mp4", has_audio=False),
    ]

    calls = []

    def fake_probe(filepath, *_args, **_kwargs):
        calls.append(routes._media_probe_signature(filepath))
        return {
            "width": 640,
            "height": 360,
            "frame_count": 48,
            "fps": 24.0,
            "duration_sec": 2.0,
            "sample_rate": 0,
            "has_audio": len(calls) == 2,
        }

    monkeypatch.setattr(routes, "_extract_asset_media_metadata", fake_probe)

    assert routes._sync_media_folder(project) is True
    first_signature = project.assets[0].media_probe_signature
    assert project.assets[0].has_audio is False

    with open(media_path, "wb") as handle:
        handle.write(b"video-with-new-audio-stream")

    assert routes._sync_media_folder(project) is True
    assert project.assets[0].has_audio is True
    assert project.assets[0].media_probe_signature != first_signature
    assert len(calls) == 2


def test_versioned_media_sync_does_not_stale_overwrite_generated_registration(tmp_path, monkeypatch):
    base_dir = tmp_path / "projects"
    project = create_project("Asset Sync Race", base_dir=str(base_dir))
    media_rel_path = os.path.join("media", "bridge.png")
    _write_project_file(project, media_rel_path, b"image")

    monkeypatch.setattr(routes, "ensure_thumbnail", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "_extract_asset_media_metadata", lambda *args, **kwargs: {
        "width": 64,
        "height": 64,
        "frame_count": 0,
        "fps": 0.0,
        "duration_sec": 0.0,
        "sample_rate": 0,
        "has_audio": False,
    })

    stale = load_project(project.project_dir)
    base_version = stale.modified_at
    real_save = routes.save_project
    injected = {"done": False}

    def racing_save(project_to_save, *args, **kwargs):
        if not injected["done"]:
            injected["done"] = True
            current = load_project(project.project_dir)
            current.assets.append(Asset(
                asset_id="bridge-asset",
                name="bridge.png",
                asset_type="image",
                path=media_rel_path,
                folder="Test Transfer",
                generation_params={"editor_export": {"produced_by": {"node": "SonderSaveBridge"}}},
            ))
            real_save(current, expected_modified_at=base_version)
        return real_save(project_to_save, *args, **kwargs)

    monkeypatch.setattr(routes, "save_project", racing_save)

    result = routes._sync_media_folder_versioned(
        stale,
        reload_project=lambda: load_project(project.project_dir),
    )
    restored = load_project(project.project_dir)

    same_path = [
        asset for asset in restored.assets
        if asset.path.replace("\\", "/") == "media/bridge.png"
    ]
    assert [asset.asset_id for asset in same_path] == ["bridge-asset"]
    assert same_path[0].folder == "Test Transfer"
    from server.project_storage import hydrate_asset
    assert hydrate_asset(same_path[0]).generation_params["editor_export"]["produced_by"]["node"] == "SonderSaveBridge"
    assert result.get_asset("bridge-asset") is not None


def test_versioned_media_sync_saves_fresh_repairs_after_conflict(tmp_path, monkeypatch):
    base_dir = tmp_path / "projects"
    project = create_project("Asset Sync Repair Race", base_dir=str(base_dir))
    _write_project_file(project, "media/new.png", b"image")
    _write_project_file(project, "media/clip.mp4", b"video")

    monkeypatch.setattr(routes, "ensure_thumbnail", lambda *args, **kwargs: None)
    def fake_metadata(_path, asset_type, **_kwargs):
        if asset_type == "video":
            return {
                "width": 640,
                "height": 360,
                "frame_count": 48,
                "fps": 24.0,
                "duration_sec": 2.0,
                "sample_rate": 0,
                "has_audio": True,
            }
        return {
            "width": 64,
            "height": 64,
            "frame_count": 0,
            "fps": 0.0,
            "duration_sec": 0.0,
            "sample_rate": 0,
            "has_audio": False,
        }

    monkeypatch.setattr(routes, "_extract_asset_media_metadata", fake_metadata)

    stale = load_project(project.project_dir)
    base_version = stale.modified_at
    real_save = routes.save_project
    injected = {"done": False}

    def racing_save(project_to_save, *args, **kwargs):
        if not injected["done"]:
            injected["done"] = True
            current = load_project(project.project_dir)
            current.assets.append(Asset(
                asset_id="video-asset",
                name="clip.mp4",
                asset_type="video",
                path=os.path.join("media", "clip.mp4"),
                has_audio=False,
                has_audio_checked=False,
            ))
            real_save(current, expected_modified_at=base_version)
        return real_save(project_to_save, *args, **kwargs)

    monkeypatch.setattr(routes, "save_project", racing_save)

    routes._sync_media_folder_versioned(
        stale,
        reload_project=lambda: load_project(project.project_dir),
    )
    restored = load_project(project.project_dir)

    assert restored.get_asset("video-asset").has_audio is True
    assert restored.get_asset("video-asset").has_audio_checked is True
    assert any(asset.path.replace("\\", "/") == "media/new.png" for asset in restored.assets)


def test_versioned_media_sync_purges_trash_only_after_reloading_current_project(tmp_path):
    base_dir = tmp_path / "projects"
    project = create_project("Asset Sync Trash Race", base_dir=str(base_dir))
    media_rel_path = os.path.join("media", "keep.mp4")
    media_abs_path = _write_project_file(project, media_rel_path, b"video")
    project.assets.append(Asset(
        asset_id="keep-asset",
        name="keep.mp4",
        asset_type="video",
        path=media_rel_path,
        trashed_at=(datetime.now() - timedelta(days=10)).isoformat(),
        trash_previous_folder="Shots",
    ))
    save_project(project)

    stale = load_project(project.project_dir)
    current = load_project(project.project_dir)
    current.assets[0].trashed_at = ""
    current.assets[0].trash_previous_folder = ""
    current.assets[0].folder = "Shots"
    save_project(current, expected_modified_at=stale.modified_at)

    routes._sync_media_folder_versioned(
        stale,
        trash_retention_days=7,
        reload_project=lambda: load_project(project.project_dir),
    )
    restored = load_project(project.project_dir)

    assert os.path.exists(media_abs_path)
    assert restored.get_asset("keep-asset").trashed_at == ""
    assert restored.get_asset("keep-asset").folder == "Shots"


def test_find_asset_usages_returns_unified_usage_list(tmp_path):
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="Clip")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [
        ClipReference(clip_id="clip-1", source_path="media/clip.mp4", timeline_start_frame=0, timeline_end_frame=24, track_index=2),
    ]
    scene.audio_tracks = [
        AudioTrack(track_id="audio-1", source_path="media/clip.mp4", timeline_start_frame=5, timeline_end_frame=30, lane_index=1),
    ]
    scene.guide_frames = [GuideFrame(frame_index=12, asset_id="asset-1")]
    project.scenes = [scene]
    project.generation_queue = [
        GenerationJob(job_id="job-1", scene_id="scene-1", scene_name="Opening", status="pending", result_asset_id="asset-1"),
    ]

    usage = routes._find_asset_usages(project, asset)

    assert usage["asset_id"] == "asset-1"
    assert usage["usage_count"] == 4
    assert [entry["type"] for entry in usage["usages"]] == [
        "clip",
        "audio_track",
        "guide_frame",
        "generation_job",
    ]
    assert usage["usages"][0]["clip_id"] == "clip-1"
    assert usage["usages"][1]["track_id"] == "audio-1"
    assert usage["usages"][2]["frame_index"] == 12
    assert usage["usages"][3]["job_id"] == "job-1"


def test_pending_reference_snapshot_is_an_authoritative_asset_usage(tmp_path):
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="image", path="media/ref.png", name="Ref")
    project.assets = [asset]
    project.generation_queue = [GenerationJob(
        job_id="job-1", scene_id="scene-1", scene_name="Opening", status="pending",
        reference_input_snapshots=[{"kind": "asset", "value": asset.to_dict()}],
    )]

    usage = routes._find_asset_usages(project, asset)

    assert [entry["type"] for entry in usage["usages"]] == ["queued_reference_input"]
    assert routes._has_pending_frozen_input_usage(usage) is True


def test_pending_reference_snapshot_blocks_delete_and_replace_even_with_force(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="image", path="media/ref.png", name="Ref")
    project.assets = [asset]
    project.generation_queue = [GenerationJob(
        job_id="job-1", scene_id="scene-1", scene_name="Opening", status="running",
        reference_input_snapshots=[{"kind": "asset", "value": asset.to_dict()}],
    )]
    _write_project_file(project, asset.path, b"original")
    monkeypatch.setattr(module, "_load_project_from_request", lambda request, **_kwargs: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    delete_request = DummyRequest(
        match_info={"project_id": "phase-2", "asset_id": "asset-1"},
        body={"force": True},
    )
    delete_response = asyncio.run(module.api_delete_asset(delete_request))
    # The multipart replace refuses a frozen asset before it reads the upload.
    replace_request = DummyRequest(match_info={"project_id": "phase-2", "asset_id": "asset-1"})
    replace_request.content_type = "multipart/form-data"
    replace_response = asyncio.run(module.api_replace_asset(replace_request))

    assert delete_response.status == 409
    assert _response_json(delete_response)["code"] == "queued_reference_input"
    assert replace_response.status == 409
    assert _response_json(replace_response)["error"] == "Asset is frozen by a pending Reference generation"
    assert project.get_asset("asset-1") is asset
    assert asset.trashed_at == ""
    assert (tmp_path / "project" / "media" / "ref.png").read_bytes() == b"original"


def test_rename_project_asset_folder_updates_assets_and_returns_assets_moved(tmp_path):
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots"),
        Asset(asset_id="a2", folder="Shots/Cutaways"),
        Asset(asset_id="a3", folder="Other"),
    ]
    project.metadata["asset_folders"] = ["Shots", "Shots/Cutaways", "Other", "Unused"]

    folders, assets_moved = routes._rename_project_asset_folder(project, "Shots", "Footage")

    assert project.assets[0].folder == "Footage"
    assert project.assets[1].folder == "Footage/Cutaways"
    assert project.assets[2].folder == "Other"
    assert folders == ["Footage", "Footage/Cutaways", "Other", "Unused"]
    assert assets_moved == 2


def test_the_trash_purge_removes_the_record_and_its_media_and_leaves_references(tmp_path):
    from server import project_manager as pm
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="Clip",
                  trashed_at=(datetime.now() - timedelta(days=40)).isoformat())
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/clip.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    scene.guide_frames = [GuideFrame(frame_index=12, asset_id="asset-1")]
    project.assets = [asset]
    project.scenes = [scene]
    pm.save_project(project, notify=False)
    loaded = pm.load_project(project.project_dir)
    base = loaded.modified_at

    source_path = _write_project_file(project, "media/clip.mp4", b"video")
    cache_paths = _write_asset_cache(project, asset.asset_id)

    purged = routes._commit_sync_purge(
        loaded, 30, None, reload_project=lambda: pm.load_project(project.project_dir))

    disk = pm.load_project(project.project_dir)
    assert purged.get_asset("asset-1") is None and disk.get_asset("asset-1") is None
    assert disk.modified_at > base, "the purge is a real deletion: it bumps the version"
    assert disk.get_scene("scene-1").clips[0].source_path == "media/clip.mp4"
    assert disk.get_scene("scene-1").guide_frames[0].asset_id == "asset-1"
    assert not os.path.exists(source_path)
    assert all(not os.path.exists(path) for path in cache_paths)
    assert not os.path.exists(os.path.join(project.project_dir, "media", routes.TRASH_STAGING_DIRNAME))


def test_delete_project_asset_folder_removes_contained_assets_and_files(tmp_path):
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots", path="media/a1.mp4"),
        Asset(asset_id="a2", folder="Shots/Cutaways", path="media/a2.png", asset_type="image"),
        Asset(asset_id="a3", folder="Other", path="media/a3.wav", asset_type="audio"),
    ]
    project.metadata["asset_folders"] = ["Shots", "Shots/Cutaways", "Other"]

    removed_a1 = _write_project_file(project, "media/a1.mp4", b"a1")
    removed_a2 = _write_project_file(project, "media/a2.png", b"a2")
    kept_a3 = _write_project_file(project, "media/a3.wav", b"a3")
    _write_asset_cache(project, "a1")
    _write_asset_cache(project, "a2")
    kept_cache = _write_asset_cache(project, "a3")

    folders, deleted_assets = routes._delete_project_asset_folder(project, "Shots")

    assert folders == ["Other"]
    assert {asset.asset_id for asset in deleted_assets} == {"a1", "a2"}
    assert [asset.asset_id for asset in project.assets] == ["a3"]
    assert not os.path.exists(removed_a1)
    assert not os.path.exists(removed_a2)
    assert os.path.exists(kept_a3)
    assert all(os.path.exists(path) for path in kept_cache)


def test_streamed_replace_updates_references_when_path_changes(tmp_path, monkeypatch):
    from server import upload_streaming

    project = _make_project(tmp_path)
    media_dir = tmp_path / "project" / "media"
    old_path = media_dir / "clip.mp4"
    old_path.write_bytes(b"old")

    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="clip.mp4")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/clip.mp4")]
    scene.audio_tracks = [AudioTrack(track_id="audio-1", source_path="media/clip.mp4")]
    project.assets = [asset]
    project.scenes = [scene]
    save_project(project)
    staging_dir = media_dir / upload_streaming.UPLOAD_STAGING_DIRNAME
    staging_dir.mkdir()
    staged = staging_dir / ("2" * 32 + ".part.mov")
    staged.write_bytes(b"new")

    monkeypatch.setattr(
        "server.routes._extract_asset_media_metadata",
        lambda path, asset_type, **_kwargs: {
            "width": 1280,
            "height": 720,
            "frame_count": 48,
            "fps": 24.0,
            "duration_sec": 2.0,
            "sample_rate": 0,
            "has_audio": True,
        },
    )

    committed, updated = routes._streamed_replace_commit(
        project.project_dir, "asset-1", "video", "media/clip.mp4",
        routes._media_probe_signature(str(old_path)), str(staged), "replacement.mov")
    normalized_path = updated.path.replace("\\", "/")
    saved_scene = load_project(project.project_dir).get_scene("scene-1")

    assert normalized_path.startswith("media/")
    assert normalized_path.endswith("_replacement.mov")
    assert (updated.width, updated.height, updated.frame_count) == (1280, 720, 48)
    assert saved_scene.clips[0].source_path == updated.path
    assert saved_scene.audio_tracks[0].source_path == updated.path
    assert committed.get_scene("scene-1").clips[0].source_path == updated.path
    assert not old_path.exists()
    assert os.path.isfile(os.path.join(project.project_dir, updated.path))

def test_rename_project_asset_folder_rejects_conflicting_merge(tmp_path):
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots"),
        Asset(asset_id="a2", folder="Archive"),
    ]
    project.metadata["asset_folders"] = ["Shots", "Archive"]

    with pytest.raises(FileExistsError):
        routes._rename_project_asset_folder(project, "Shots", "Archive")


def test_collect_asset_folders_excludes_trashed_assets(tmp_path):
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots"),
        Asset(asset_id="a2", folder="", trashed_at="2026-04-05T12:00:00", trash_previous_folder="Archive"),
    ]
    project.metadata["asset_folders"] = ["Shots"]

    assert routes._collect_asset_folders(project) == ["Shots"]


def test_list_dormant_assets_filters_trashed_by_default(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", path="media/a1.mp4", asset_type="video"),
        Asset(asset_id="a2", path="media/a2.png", asset_type="image", trashed_at="2026-04-05T12:00:00", trash_previous_folder="Archive"),
    ]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)

    hidden_request = DummyRequest(match_info={"project_id": "phase-4"}, query={})
    hidden_response = asyncio.run(module.api_list_dormant_assets(hidden_request))
    hidden_payload = _response_json(hidden_response)

    shown_request = DummyRequest(match_info={"project_id": "phase-4"}, query={"include_trashed": "true"})
    shown_response = asyncio.run(module.api_list_dormant_assets(shown_request))
    shown_payload = _response_json(shown_response)

    assert [asset["asset_id"] for asset in hidden_payload["assets"]] == ["a1"]
    assert {asset["asset_id"] for asset in shown_payload["assets"]} == {"a1", "a2"}


def test_add_queue_job_route_persists_snapshot_fields(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    scene = Scene(scene_id="scene-1", name="Opening", duration_frames=96)
    scene.prompt_sections = [PromptSection(
        0, 96, channels={"visual": "section prompt"})]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-4"}, body={
        "scene_id": "scene-1",
        "scene_name": "Opening",
        "selection_start": 24,
        "selection_end": 72,
        "batch_id": "batch-123",
        "batch_total": 3,
        "batch_index": 1,
        "prompt": "queued prompt",
        "context_frames": 12,
        "pre_context_frames": 8,
        "post_context_frames": 12,
        "mask_pre_offset": 2,
        "mask_post_offset": 3,
        "guide_frame_snapshots": [
            {"frame_index": 20, "asset_id": "guide-1", "source": "asset", "strength": 0.7, "muted": True},
        ],
        "driver_clip_snapshots": [
            {
                "clip_id": "driver-1",
                "source_path": "media/driver.mp4",
                "timeline_start_frame": 18,
                "timeline_end_frame": 64,
                "track_index": 1,
                "role": "motion_driver",
                "strength": 0.55,
            },
        ],
        "driver_lane_count": 2,
        "driver_lane_configs": [
            {"name": "Canny", "hidden": True},
            {"name": "Depth", "hidden": False},
        ],
        "prompt_sections": [
            {"start_frame": 0, "end_frame": 96, "prompt": "section prompt"},
        ],
        "scene_width": 1024,
        "scene_height": 576,
        "scene_fps": 30.0,
        "template_id": "ltx-2.3",
        "frame_constraint": {"step": 8, "offset": 1, "min": 1, "max": 257},
        "take_placement_mode": "untrimmed",
        "take_placement_linked": False,
        "take_placement_muted": True,
        "params": {"prompt_context_format": "prompt_context_v1"},
    })
    response = asyncio.run(module.api_add_queue_job(request))
    payload = _response_json(response)

    assert response.status == 200
    assert len(project.generation_queue) == 1
    assert payload["batch_id"] == "batch-123"
    assert payload["batch_total"] == 3
    assert payload["batch_index"] == 1
    assert payload["pre_context_frames"] == 8
    assert payload["post_context_frames"] == 12
    assert payload["mask_pre_offset"] == 2
    assert payload["mask_post_offset"] == 3
    assert payload["guide_frame_snapshots"][0]["asset_id"] == "guide-1"
    assert payload["guide_frame_snapshots"][0]["muted"] is True
    assert payload["driver_clip_snapshots"][0]["clip_id"] == "driver-1"
    assert payload["driver_clip_snapshots"][0]["strength"] == 0.55
    assert payload["driver_lane_count"] == 2
    assert payload["driver_lane_configs"][0]["name"] == "Canny"
    assert payload["driver_lane_configs"][0]["hidden"] is True
    assert payload["prompt_sections"][0]["prompt"] == "section prompt"
    assert payload["scene_width"] == 1024
    assert payload["scene_height"] == 576
    assert payload["scene_fps"] == 30.0
    assert payload["template_id"] == "ltx-2.3"
    assert payload["frame_constraint"] == {"step": 8, "offset": 1, "min": 1, "max": 257}
    assert payload["take_placement_mode"] == "untrimmed"
    # take_placement_linked / take_placement_muted are NOT frozen per job
    # (2026-06-11): the route ignores the body values and the job keeps the
    # neutral defaults; execution resolves them from live widgets/settings.
    assert payload["take_placement_linked"] is True
    assert payload["take_placement_muted"] is False
    assert payload["params"]["prompt_context_format"] == "prompt_context_v1"
    assert project.generation_queue[0].frame_constraint == {"step": 8, "offset": 1, "min": 1, "max": 257}
    assert project.generation_queue[0].take_placement_mode == "untrimmed"
    assert project.generation_queue[0].take_placement_linked is True
    assert project.generation_queue[0].take_placement_muted is False
    assert project.generation_queue[0].mask_pre_offset == 2
    assert project.generation_queue[0].mask_post_offset == 3
    assert project.generation_queue[0].driver_clip_snapshots[0]["clip_id"] == "driver-1"
    assert project.generation_queue[0].driver_lane_count == 2
    assert project.generation_queue[0].driver_lane_configs[1]["name"] == "Depth"
    assert payload["params"]["snapshot_version"] == 1


def test_update_asset_route_accepts_favorite_without_disturbing_name_folder(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(
        asset_id="asset-1",
        name="Clip",
        asset_type="video",
        path="media/clip.mp4",
        folder="Shots",
    )
    project.assets = [asset]
    project.metadata["asset_folders"] = ["Shots"]
    save_calls = []

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: save_calls.append(project))

    request = DummyRequest(
        match_info={"project_id": "phase-2", "asset_id": "asset-1"},
        body={"favorite": True},
    )
    response = asyncio.run(module.api_update_asset(request))
    payload = _response_json(response)

    assert response.status == 200
    assert asset.favorite is True
    assert asset.name == "Clip"
    assert asset.folder == "Shots"
    assert payload["favorite"] is True
    assert save_calls == [project]

    request = DummyRequest(
        match_info={"project_id": "phase-2", "asset_id": "asset-1"},
        body={"favorite": False},
    )
    response = asyncio.run(module.api_update_asset(request))
    payload = _response_json(response)

    assert response.status == 200
    assert asset.favorite is False
    assert asset.name == "Clip"
    assert asset.folder == "Shots"
    assert payload["favorite"] is False


def test_delete_asset_route_returns_409_for_in_use_soft_delete(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="Clip")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/clip.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    project.assets = [asset]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2", "asset_id": "asset-1"}, body={"force": False})
    response = asyncio.run(module.api_delete_asset(request))
    payload = _response_json(response)

    assert response.status == 409
    assert payload["error"] == "Asset is used or favorited"
    assert payload["usage_count"] == 1
    assert payload["favorite_count"] == 0
    assert project.get_asset("asset-1") is asset
    assert asset.trashed_at == ""
    assert asset.folder == ""
    assert scene.clips[0].source_path == "media/clip.mp4"


def test_delete_asset_route_force_soft_deletes_in_use_asset(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="Clip")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/clip.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    project.assets = [asset]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2", "asset_id": "asset-1"}, body={"force": True})
    response = asyncio.run(module.api_delete_asset(request))
    payload = _response_json(response)

    assert response.status == 200
    assert payload["trashed"] is True
    assert payload["asset_id"] == "asset-1"
    assert project.get_asset("asset-1") is asset
    assert asset.trashed_at
    assert scene.clips[0].source_path == "media/clip.mp4"


def test_delete_asset_route_returns_409_for_favorite_soft_delete(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="image", path="media/ref.png", name="Ref", favorite=True)
    project.assets = [asset]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2", "asset_id": "asset-1"}, body={"force": False})
    response = asyncio.run(module.api_delete_asset(request))
    payload = _response_json(response)

    assert response.status == 409
    assert payload["usage_count"] == 0
    assert payload["favorite_count"] == 1
    assert payload["favorite_asset_ids"] == ["asset-1"]
    assert asset.trashed_at == ""


def test_delete_asset_route_force_soft_deletes_favorite_asset(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="image", path="media/ref.png", name="Ref", favorite=True)
    project.assets = [asset]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2", "asset_id": "asset-1"}, body={"force": True})
    response = asyncio.run(module.api_delete_asset(request))

    assert response.status == 200
    assert asset.trashed_at
    assert asset.favorite is True


def test_bulk_delete_assets_route_returns_409_for_used_or_favorite_assets(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    used = Asset(asset_id="used", asset_type="video", path="media/used.mp4", name="Used")
    favorite = Asset(asset_id="fav", asset_type="image", path="media/fav.png", name="Fav", favorite=True)
    plain = Asset(asset_id="plain", asset_type="audio", path="media/plain.wav", name="Plain")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/used.mp4")]
    project.assets = [used, favorite, plain]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"}, body={"asset_ids": ["used", "fav", "plain"], "force": False})
    response = asyncio.run(module.api_bulk_delete_assets(request))
    payload = _response_json(response)

    assert response.status == 409
    assert payload["usage_count"] == 1
    assert payload["favorite_count"] == 1
    assert payload["favorite_asset_ids"] == ["fav"]
    assert all(asset.trashed_at == "" for asset in [used, favorite, plain])


def test_bulk_delete_assets_route_force_soft_deletes_protected_selection(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    used = Asset(asset_id="used", asset_type="video", path="media/used.mp4", name="Used")
    favorite = Asset(asset_id="fav", asset_type="image", path="media/fav.png", name="Fav", favorite=True)
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/used.mp4")]
    project.assets = [used, favorite]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"}, body={"asset_ids": ["used", "fav"], "force": True})
    response = asyncio.run(module.api_bulk_delete_assets(request))
    payload = _response_json(response)

    assert response.status == 200
    assert payload["trashed"] == ["used", "fav"]
    assert used.trashed_at
    assert favorite.trashed_at


def test_restore_asset_route_restores_previous_folder(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(
        asset_id="asset-1",
        asset_type="video",
        path="media/clip.mp4",
        name="Clip",
        folder="",
        trashed_at="2026-04-05T12:00:00",
        trash_previous_folder="Shots",
    )
    project.assets = [asset]
    project.metadata["asset_folders"] = ["Shots"]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"}, body={"asset_id": "asset-1"})
    response = asyncio.run(module.api_restore_asset(request))
    payload = _response_json(response)

    assert response.status == 200
    assert payload["restored"] is True
    assert asset.trashed_at == ""
    assert asset.trash_previous_folder == ""
    assert asset.folder == "Shots"
    assert payload["asset"]["folder"] == "Shots"


def test_permanent_delete_asset_route_returns_409_for_in_use_asset(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="Clip", trashed_at="2026-04-05T12:00:00")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/clip.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    project.assets = [asset]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"}, body={"asset_id": "asset-1", "force": False,
                                                                              "confirmed_usage_keys": [
                                                                                  '["clip","asset-1","scene-1","clip-1"]']})
    response = asyncio.run(module.api_permanent_delete_asset(request))
    payload = _response_json(response)

    assert response.status == 409
    assert payload["error"] == "Asset is in use"
    assert payload["usage_count"] == 1
    assert payload["usages"][0]["asset_id"] == "asset-1"
    assert project.get_asset("asset-1") is asset


def test_permanent_delete_asset_route_force_removes_asset_from_registry(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    asset = Asset(asset_id="asset-1", asset_type="video", path="media/clip.mp4", name="Clip", trashed_at="2026-04-05T12:00:00")
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/clip.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    scene.guide_frames = [GuideFrame(frame_index=12, asset_id="asset-1")]
    project.assets = [asset]
    project.scenes = [scene]
    _write_project_file(project, "media/clip.mp4", b"video")
    _write_asset_cache(project, asset.asset_id)

    monkeypatch.setattr(module, "_load_project_from_request", lambda request: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"}, body={"asset_id": "asset-1", "force": True,
                                                                              "confirmed_usage_keys": [
                                                                                  '["clip","asset-1","scene-1","clip-1"]',
                                                                                  json.dumps(["guide_frame", "asset-1", "scene-1",
                                                                                              scene.guide_frames[0].guide_id],
                                                                                             separators=(",", ":"))]})
    response = asyncio.run(module.api_permanent_delete_asset(request))
    payload = _response_json(response)

    assert response.status == 200
    assert payload["deleted"] is True
    assert payload["asset_id"] == "asset-1"
    assert payload["usages_orphaned"] == 2
    assert project.get_asset("asset-1") is None
    assert scene.clips[0].source_path == "media/clip.mp4"
    assert scene.guide_frames[0].asset_id == "asset-1"


def test_delete_asset_folder_route_soft_deletes_contained_assets(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots", path="media/a1.mp4"),
        Asset(asset_id="a2", folder="Shots/Cutaways", path="media/a2.png", asset_type="image"),
        Asset(asset_id="a3", folder="Other", path="media/a3.wav", asset_type="audio"),
    ]
    project.metadata["asset_folders"] = ["Shots", "Shots/Cutaways", "Other"]
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/a1.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request, **kwargs: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"},
                           body={"folder": "Shots", "force": True, "asset_ids": ["a1", "a2"]})
    response = asyncio.run(module.api_delete_asset_folder(request))
    payload = _response_json(response)

    assert response.status == 200
    assert payload["trashed_folder"] == "Shots"
    assert payload["trashed_assets"] == 2
    assert sorted(payload["trashed_asset_ids"]) == ["a1", "a2"]
    assert project.get_asset("a1").trashed_at
    assert project.get_asset("a2").trashed_at
    assert project.get_asset("a1").folder == ""
    assert project.get_asset("a2").folder == ""
    assert project.get_asset("a3").trashed_at == ""


def test_delete_asset_folder_route_returns_409_for_used_or_favorite_contents(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots", path="media/a1.mp4", asset_type="video"),
        Asset(asset_id="a2", folder="Shots/Cutaways", path="media/a2.png", asset_type="image", favorite=True),
        Asset(asset_id="a3", folder="Other", path="media/a3.wav", asset_type="audio"),
    ]
    project.metadata["asset_folders"] = ["Shots", "Shots/Cutaways", "Other"]
    scene = Scene(scene_id="scene-1", name="Opening", order=1)
    scene.clips = [ClipReference(clip_id="clip-1", source_path="media/a1.mp4", timeline_start_frame=0, timeline_end_frame=24)]
    project.scenes = [scene]

    monkeypatch.setattr(module, "_load_project_from_request", lambda request, **kwargs: project)
    monkeypatch.setattr(module, "save_project", lambda project, **kwargs: None)

    request = DummyRequest(match_info={"project_id": "phase-2"},
                           body={"folder": "Shots", "force": False, "asset_ids": ["a1", "a2"]})
    response = asyncio.run(module.api_delete_asset_folder(request))
    payload = _response_json(response)

    assert response.status == 409
    assert payload["usage_count"] == 1
    assert payload["favorite_count"] == 1
    assert payload["favorite_asset_ids"] == ["a2"]
    assert project.get_asset("a1").trashed_at == ""
    assert project.get_asset("a2").trashed_at == ""
    assert project.get_asset("a3").trashed_at == ""


def _folder_delete(module, project, body):
    request = DummyRequest(match_info={"project_id": "phase-2"}, body=body)
    response = asyncio.run(module.api_delete_asset_folder(request))
    return response, _response_json(response)


def _folder_project(module, tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    project.assets = [
        Asset(asset_id="a1", folder="Shots", path="media/a1.mp4"),
        Asset(asset_id="a2", folder="Shots/Cutaways", path="media/a2.png", asset_type="image"),
    ]
    project.metadata["asset_folders"] = ["Shots", "Shots/Cutaways"]
    saves = []
    monkeypatch.setattr(module, "_load_project_from_request", lambda request, **kwargs: project)
    monkeypatch.setattr(module, "save_project", lambda saved, **kwargs: saves.append(saved))
    return project, saves


def test_a_folder_delete_refuses_an_asset_added_after_the_confirmation(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project, saves = _folder_project(module, tmp_path, monkeypatch)
    project.assets.append(Asset(asset_id="late", folder="Shots", path="media/late.png",
                                asset_type="image"))

    response, payload = _folder_delete(module, project,
                                       {"folder": "Shots", "force": True, "asset_ids": ["a1", "a2"]})

    assert response.status == 409
    assert payload["code"] == "confirmed_set_changed"
    assert payload["conflict"] == {"asset_ids": ["a1", "a2", "late"], "count": 3}
    assert saves == []
    assert all(not asset.trashed_at for asset in project.assets)


def test_a_folder_delete_acts_on_what_is_left_of_the_confirmed_set(tmp_path, monkeypatch):
    """An asset moved away since the confirmation is simply not trashed: everything
    the delete does touch was confirmed."""
    module = _load_route_module(monkeypatch)
    project, saves = _folder_project(module, tmp_path, monkeypatch)
    project.get_asset("a2").folder = ""

    response, payload = _folder_delete(module, project,
                                       {"folder": "Shots", "force": True, "asset_ids": ["a1", "a2"]})

    assert response.status == 200
    assert payload["trashed_asset_ids"] == ["a1"]
    assert project.get_asset("a1").trashed_at and not project.get_asset("a2").trashed_at
    assert len(saves) == 1


@pytest.mark.parametrize("body", [
    {"folder": "Shots", "force": True},
    {"folder": "Shots", "force": True, "asset_ids": "a1"},
    {"folder": "Shots", "force": True, "asset_ids": [1]},
])
def test_a_folder_delete_without_its_confirmed_set_changes_nothing(body, tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project, saves = _folder_project(module, tmp_path, monkeypatch)

    response, payload = _folder_delete(module, project, body)

    assert response.status == 400
    assert payload["code"] == "confirmed_set_required"
    assert saves == []
    assert all(not asset.trashed_at for asset in project.assets)


def test_a_folder_delete_leaves_an_asset_already_in_trash_alone(tmp_path, monkeypatch):
    """The dialog counts the folder's untrashed assets, so a trashed one that still
    names the folder (a bulk move can do that) is neither a reason to refuse nor
    re-trashed, which would restart its retention."""
    module = _load_route_module(monkeypatch)
    project, saves = _folder_project(module, tmp_path, monkeypatch)
    project.assets.append(Asset(asset_id="old", folder="Shots", path="media/old.png",
                                asset_type="image", trashed_at="2000-01-01T00:00:00"))

    response, payload = _folder_delete(module, project,
                                       {"folder": "Shots", "force": True, "asset_ids": ["a1", "a2"]})

    assert response.status == 200, payload
    assert sorted(payload["trashed_asset_ids"]) == ["a1", "a2"]
    assert project.get_asset("old").trashed_at == "2000-01-01T00:00:00"
    assert len(saves) == 1


def test_a_folder_delete_of_a_missing_folder_names_it(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project, saves = _folder_project(module, tmp_path, monkeypatch)

    response, payload = _folder_delete(module, project,
                                       {"folder": "Gone", "force": True, "asset_ids": []})

    assert response.status == 404
    assert payload["code"] == "folder_not_found"
    assert saves == []


def test_render_cache_routes_list_and_delete_project_cache_files(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    cache_dir = os.path.join(project.project_dir, "cache", "renders")
    os.makedirs(cache_dir, exist_ok=True)
    old_path = os.path.join(cache_dir, "scene-old.pt")
    new_path = os.path.join(cache_dir, "scene-new.pt")
    with open(old_path, "wb") as handle:
        handle.write(b"old")
    with open(new_path, "wb") as handle:
        handle.write(b"newer")
    store_token = f"rc3_{'a' * 32}.cache"
    store_path = os.path.join(cache_dir, store_token)
    os.makedirs(store_path)
    with open(os.path.join(store_path, "block_00000000.pt"), "wb") as handle:
        handle.write(b"block")
    with open(os.path.join(cache_dir, "not-render.txt"), "wb") as handle:
        handle.write(b"ignore")
    os.utime(old_path, (100, 100))
    os.utime(new_path, (200, 200))

    # Folder requests must resolve storage without loading a project model.
    _write_project_file(project, "project.json", b"{}")
    monkeypatch.setattr(module, "_get_base_dir", lambda: str(tmp_path))
    threaded_calls = []

    async def tracked_to_thread(function, *args, **kwargs):
        threaded_calls.append(function)
        return function(*args, **kwargs)

    # Off-loop work is split across two pools now: project reads go to the dedicated
    # project pool, ffmpeg and render-cache work stays on the default one. Record
    # both, so this still asserts the ORDER of the off-loop steps rather than which
    # pool happened to run them.
    monkeypatch.setattr(module.asyncio, "to_thread", tracked_to_thread)
    monkeypatch.setattr(module, "run_project_io", tracked_to_thread)

    response = asyncio.run(module.api_list_render_cache(DummyRequest(match_info={"project_id": "project"})))
    payload = _response_json(response)

    assert response.status == 200
    assert [entry["filename"] for entry in payload[:2]] == ["scene-old.pt", "scene-new.pt"]
    assert payload[2]["filename"] == store_token
    assert payload[2]["size_bytes"] == 5
    assert payload[0]["size_bytes"] == 3
    assert threaded_calls[-2:] == [module._project_dir_without_model, module._list_render_cache_entries]

    delete_response = asyncio.run(module.api_delete_render_cache_entry(DummyRequest(
        match_info={"project_id": "project", "filename": "scene-old.pt"},
    )))
    assert delete_response.status == 200
    assert not os.path.exists(old_path)
    assert os.path.exists(new_path)
    assert threaded_calls[-2:] == [module._project_dir_without_model, module.delete_render_cache_entry]

    store_delete_response = asyncio.run(module.api_delete_render_cache_entry(DummyRequest(
        match_info={"project_id": "project", "filename": store_token},
    )))
    assert store_delete_response.status == 200
    assert not os.path.exists(store_path)

    missing_response = asyncio.run(module.api_delete_render_cache_entry(DummyRequest(
        match_info={"project_id": "project", "filename": "missing.pt"},
    )))
    assert missing_response.status == 404

    invalid_response = asyncio.run(module.api_delete_render_cache_entry(DummyRequest(
        match_info={"project_id": "project", "filename": "..\\escape.pt"},
    )))
    assert invalid_response.status == 400


def test_render_cache_sweep_route_validates_budget_and_runs_off_loop(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    cache_dir = os.path.join(project.project_dir, "cache", "renders")
    os.makedirs(cache_dir, exist_ok=True)
    old_path = os.path.join(cache_dir, "old.pt")
    new_path = os.path.join(cache_dir, "new.pt")
    with open(old_path, "wb") as handle:
        handle.write(b"old")
    with open(new_path, "wb") as handle:
        handle.write(b"newer")
    os.utime(old_path, (100, 100))
    os.utime(new_path, (200, 200))
    # Folder requests must resolve storage without loading a project model.
    _write_project_file(project, "project.json", b"{}")
    monkeypatch.setattr(module, "_get_base_dir", lambda: str(tmp_path))
    threaded_calls = []

    async def tracked_to_thread(function, *args, **kwargs):
        threaded_calls.append(function)
        return function(*args, **kwargs)

    # Off-loop work is split across two pools now: project reads go to the dedicated
    # project pool, ffmpeg and render-cache work stays on the default one. Record
    # both, so this still asserts the ORDER of the off-loop steps rather than which
    # pool happened to run them.
    monkeypatch.setattr(module.asyncio, "to_thread", tracked_to_thread)
    monkeypatch.setattr(module, "run_project_io", tracked_to_thread)
    response = asyncio.run(module.api_sweep_render_cache(DummyRequest(
        match_info={"project_id": "project"},
        body={"max_size_bytes": 5},
    )))
    payload = _response_json(response)

    assert response.status == 200
    assert payload["deleted"] == ["old.pt"]
    assert payload["deleted_bytes"] == 3
    assert payload["entry_count"] == 1
    assert payload["size_bytes"] == 5
    assert payload["over_budget_bytes"] == 0
    assert threaded_calls[-2:] == [module._project_dir_without_model, module.enforce_render_cache_budget]

    for invalid in [True, -1, 1.5, 9_007_199_254_740_992]:
        invalid_response = asyncio.run(module.api_sweep_render_cache(DummyRequest(
            match_info={"project_id": "project"},
            body={"max_size_bytes": invalid},
        )))
        assert invalid_response.status == 400
    missing_response = asyncio.run(module.api_sweep_render_cache(DummyRequest(
        match_info={"project_id": "project"},
        body={},
    )))
    assert missing_response.status == 400


def test_render_cache_delete_route_reports_active_conflict(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    # Folder requests must resolve storage without loading a project model.
    _write_project_file(project, "project.json", b"{}")
    monkeypatch.setattr(module, "_get_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(
        module,
        "delete_render_cache_entry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(module.RenderCacheActiveError("active")),
    )

    response = asyncio.run(module.api_delete_render_cache_entry(DummyRequest(
        match_info={"project_id": "project", "filename": f"rc3_{'a' * 32}.cache"},
    )))
    assert response.status == 409


def test_trash_purge_honors_retention_days_and_decimal_mb_cap(tmp_path):
    project = _make_project(tmp_path)
    old_asset = Asset(
        asset_id="old",
        asset_type="video",
        path="media/old.mp4",
        trashed_at=(datetime.now() - timedelta(days=10)).isoformat(),
    )
    recent_oldest = Asset(
        asset_id="recent-oldest",
        asset_type="video",
        path="media/recent-oldest.mp4",
        trashed_at=(datetime.now() - timedelta(days=3)).isoformat(),
    )
    recent_middle = Asset(
        asset_id="recent-middle",
        asset_type="video",
        path="media/recent-middle.mp4",
        trashed_at=(datetime.now() - timedelta(days=2)).isoformat(),
    )
    recent_newest = Asset(
        asset_id="recent-newest",
        asset_type="video",
        path="media/recent-newest.mp4",
        trashed_at=(datetime.now() - timedelta(days=1)).isoformat(),
    )
    project.assets = [old_asset, recent_oldest, recent_middle, recent_newest]
    _write_project_file(project, "media/old.mp4", b"x" * 10)
    recent_oldest_path = _write_project_file(project, "media/recent-oldest.mp4", b"x" * 200)
    recent_middle_path = _write_project_file(project, "media/recent-middle.mp4", b"x" * 100)
    recent_newest_path = _write_project_file(project, "media/recent-newest.mp4", b"x" * 50)

    chosen = routes._expired_trashed_assets(project, retention_days=7, max_size_mb=0.00025)

    # Past retention first, then the oldest of the rest until Trash fits the cap.
    assert [asset.asset_id for asset in chosen] == ["old", "recent-oldest"]
    # Choosing deletes nothing: `_commit_sync_purge` does, after its commit.
    assert [asset.asset_id for asset in project.assets] == [
        "old", "recent-oldest", "recent-middle", "recent-newest"]
    assert os.path.exists(recent_oldest_path)
    assert os.path.exists(recent_middle_path)
    assert os.path.exists(recent_newest_path)


def test_asset_list_route_is_read_only_and_does_not_sync(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    called = []
    load_repair_flags = []

    def fake_sync(*_args, **_kwargs):
        called.append(True)
        return project

    def fake_load(_request, *, repair_missing_frames=True):
        load_repair_flags.append(repair_missing_frames)
        return project

    monkeypatch.setattr(module, "_load_project_from_request", fake_load)
    monkeypatch.setattr(module, "_sync_media_folder_versioned", fake_sync)

    request = DummyRequest(
        match_info={"project_id": "phase-2"},
        query={"include_trashed": "true", "retention_days": "7", "max_size_mb": "1.5"},
    )
    response = asyncio.run(module.api_list_assets(request))

    assert response.status == 200
    assert load_repair_flags == [False]
    assert called == []


def test_asset_sync_route_forwards_trash_retention_query_params(tmp_path, monkeypatch):
    module = _load_route_module(monkeypatch)
    project = _make_project(tmp_path)
    captured = {}

    loads = []

    def fake_purge(purge_project, retention_days, max_size_mb, *, reload_project):
        captured["project"] = purge_project
        captured["retention_days"] = retention_days
        captured["max_size_mb"] = max_size_mb
        return purge_project

    def fake_load(request, **kwargs):
        loads.append(kwargs)
        return project

    monkeypatch.setattr(module, "_load_project_from_request", fake_load)
    monkeypatch.setattr(module, "_sync_media_folder", lambda sync_project: False)
    monkeypatch.setattr(module, "_commit_sync_purge", fake_purge)

    handler = _route_handler(module, "POST", "/sonder-editor/project/{project_id}/assets/sync")
    request = DummyRequest(
        match_info={"project_id": "phase-2"},
        query={"include_trashed": "true", "retention_days": "7", "max_size_mb": "1.5"},
    )
    response = asyncio.run(handler(request))

    assert response.status == 200
    assert captured == {"project": project, "retention_days": 7, "max_size_mb": 1.5}
    # The first load checks the client's version; the phases' reloads do not, and
    # none of them runs the loader's repair save.
    assert loads == [{"repair_missing_frames": False},
                     {"repair_missing_frames": False, "version_checked": False}]
