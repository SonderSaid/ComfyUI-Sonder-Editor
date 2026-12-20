"""Rollback Phase 3, server side: derived media and confirmed usages.

- Derived audio: extracted into upload staging, published under a fresh name in the
  video's name family before the commit, removed when the commit does not reference
  it, and reused only from that family (`_prepare_video_audio_asset`,
  `derived_media`, `_discard_unreferenced_files`).
- A dual drop whose audio cannot be placed places the video only (`audio_dropped`);
  an audio-only drop with nothing extracted is a definite 422.

Every batch here goes through the real `_apply_scene_mutations_sync`, the real
creates and a real on-disk project; only ffmpeg and the duration probe are stubbed.
Plan: Memories/plans/write-pipeline-part2-3-2026-12.md.
"""

import asyncio
import copy
import os
import re
import threading
from pathlib import Path

import pytest

import server.routes as routes
from _lane_evidence import with_evidence
from server import derived_media, project_manager
from server.project_manager import ProjectVersionConflict
from server.timeline_state import Asset, ClipReference, AudioTrack, Scene
from test_phase43_routes import DummyRequest, _load_route_module, _mutations_handler, _response_json

SCENE = "scene-1"
OTHER = "scene-2"
STAGING = ".sonder_upload_staging"


# --------------------------------------------------------------------------
# Fixture: an on-disk project, ffmpeg and the probe stubbed
# --------------------------------------------------------------------------

class Media:
    """The stubbed extraction: what it writes and how long the probe says it is."""

    def __init__(self):
        self.duration = 2.0
        self.extract = True
        self.calls = 0
        self.on_extract = None

    def extract_audio(self, _video_path, output_path):
        self.calls += 1
        if self.on_extract:
            self.on_extract(output_path)
        if not self.extract:
            return False
        Path(output_path).write_bytes(b"w" * 4096)
        return True


@pytest.fixture
def media(monkeypatch):
    stub = Media()
    monkeypatch.setattr(routes, "_extract_audio_from_video", stub.extract_audio)
    monkeypatch.setattr(routes, "_get_audio_duration", lambda *_a, **_k: stub.duration)
    # The stub writes the thumbnail it is asked for, as the real one does, so a check
    # on `cache/thumbnails` sees what a production commit would leave (implementation
    # audit: a stub that wrote nothing made those checks vacuous).
    def thumbnail(_asset_type, _source_path, output_path, *_a, **_k):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"thumb")
        return True

    monkeypatch.setattr(routes, "ensure_thumbnail", thumbnail)
    return stub


def _scene(scene_id=SCENE) -> Scene:
    scene = Scene.from_dict({
        "scene_id": scene_id, "duration_frames": 600, "fps": 24.0,
        "video_lane_count": 2, "audio_lane_count": 1, "motion_driver_lane_count": 1,
    })
    scene.clips = [
        ClipReference(clip_id="c0", source_path="media/v.mp4", timeline_start_frame=200,
                      timeline_end_frame=248, source_out_frame=48, total_source_frames=48,
                      track_index=0),
        ClipReference(clip_id="drv", source_path="media/v.mp4", timeline_start_frame=0,
                      timeline_end_frame=48, source_out_frame=48, total_source_frames=48,
                      track_index=0, role="motion_driver"),
    ]
    scene.audio_tracks = [AudioTrack(track_id="a0", source_path="media/v.mp4",
                                     timeline_start_frame=300, timeline_end_frame=348,
                                     total_source_frames=48, lane_index=0)]
    scene.identify_new_lanes()
    return scene


@pytest.fixture
def project(tmp_path, monkeypatch, media):
    created = project_manager.create_project("ZZ-p23", base_dir=str(tmp_path))
    media_dir = Path(created.project_dir) / "media"
    media_dir.mkdir(exist_ok=True)
    (media_dir / "v.mp4").write_bytes(b"video" * 400)
    created.scenes = [_scene(SCENE), _scene(OTHER)]
    created.assets = [Asset(asset_id="vid", name="v.mp4", asset_type="video", path="media/v.mp4",
                            frame_count=48, fps=24.0, duration_sec=2.0, has_audio=True)]
    project_manager.save_project(created)
    monkeypatch.setattr(routes, "_load_project_from_request",
                        lambda request, **_k: project_manager.load_project(created.project_dir))
    return created.project_dir


def _load(project_dir):
    return project_manager.load_project(project_dir)


def _sync(project_dir, scene_id, operations):
    """One batch through `_apply_scene_mutations_sync`, with the evidence an editor that
    read the stored scene would send."""
    scene = _load(project_dir).get_scene(scene_id)
    request = DummyRequest(match_info={"project_id": "project", "scene_id": scene_id})
    return routes._apply_scene_mutations_sync(
        request, scene_id, with_evidence(scene, list(operations)))


def _refused(project_dir, scene_id, operations):
    with pytest.raises(routes.ProjectMutationRequestError) as caught:
        _sync(project_dir, scene_id, operations)
    return caught.value


def _media_files(project_dir):
    """Files in `media/`, after checking upload staging holds nothing."""
    media_dir = Path(project_dir) / "media"
    staging = media_dir / STAGING
    assert not staging.exists() or not any(staging.iterdir()), list(staging.iterdir())
    return sorted(path.name for path in media_dir.iterdir() if path.is_file())


def _thumbnails(project_dir):
    folder = Path(project_dir) / "cache" / "thumbnails"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def _family(name, key="vid"):
    return re.fullmatch(rf"{re.escape(key)}_audio_[0-9a-f]{{8}}-[0-9a-f]{{8}}\.wav", name)


def _ruler_dual(start=10, **fields):
    """The ruler drop: a new video lane and a new audio lane, then the dual create."""
    return [
        {"type": "set_lane_count", "lane_type": "video", "count": 3},
        {"type": "set_lane_count", "lane_type": "audio", "count": 2},
        {"type": "create_clip", "fields": {
            "asset_id": "vid", "track_index": 2, "audio_lane_index": 1,
            "timeline_start_frame": start, "dual_drop": True, "link_video_audio": True,
            **fields}},
    ]


def _ruler_audio(start=10):
    return [
        {"type": "set_lane_count", "lane_type": "audio", "count": 2},
        {"type": "create_audio_track", "fields": {
            "asset_id": "vid", "lane_index": 1, "timeline_start_frame": start}},
    ]


# --------------------------------------------------------------------------
# Nothing left behind
# --------------------------------------------------------------------------

def _later_404():
    return [{"type": "update_clip", "clip_id": "missing", "fields": {"muted": True}}]


def _driver_refusal():
    return [{"type": "create_clip", "fields": {"asset_id": "vid", "role": "motion_driver",
                                               "track_index": 0, "timeline_start_frame": 100}}]


def _bounds_refusal():
    # Moves c0 onto the new clip's lane and frames, judged after the batch.
    return [{"type": "update_clip", "clip_id": "c0", "validate_lane_collision_after_batch": True,
             "fields": {"track_index": 2, "timeline_start_frame": 10, "timeline_end_frame": 58}}]


@pytest.mark.parametrize("branch", ["dual", "audio_only"])
@pytest.mark.parametrize("refusal", ["later_404", "driver", "bounds"])
def test_a_refused_batch_leaves_no_derived_file(project, media, branch, refusal):
    if branch == "audio_only" and refusal == "bounds":
        pytest.skip("the bounds refusal moves a clip onto the dual drop's new video lane")
    before = _load(project).to_dict()
    ops = (_ruler_dual() if branch == "dual" else _ruler_audio()) + {
        "later_404": _later_404, "driver": _driver_refusal, "bounds": _bounds_refusal}[refusal]()
    error = _refused(project, SCENE, ops)
    assert error.status in {404, 409}
    assert media.calls == 1, "the refusal came after the extraction"
    assert _media_files(project) == ["v.mp4"]
    assert _thumbnails(project) == []
    assert _load(project).to_dict()["scenes"] == before["scenes"]
    assert [asset.asset_id for asset in _load(project).assets] == ["vid"]


def test_an_audio_only_drop_with_sub_frame_audio_is_refused_and_leaves_no_file(project, media):
    media.duration = 0.01
    error = _refused(project, SCENE, _ruler_audio())
    assert (error.status, error.code) == (400, "invalid_media_duration")
    assert _media_files(project) == ["v.mp4"]


def test_an_audio_only_drop_with_nothing_extracted_is_a_definite_refusal(project, media):
    media.extract = False
    error = _refused(project, SCENE, _ruler_audio())
    assert (error.status, error.code) == (422, "audio_extraction_failed")
    assert error.message == "Failed to extract audio from video"
    assert _media_files(project) == ["v.mp4"]


@pytest.mark.parametrize("branch", ["dual", "audio_only"])
def test_a_version_conflict_leaves_no_derived_file(project, media, monkeypatch, branch):
    real_save = routes.save_project
    raced = []

    def racing_save(current, **kwargs):
        if not raced:
            raced.append(True)
            other = _load(project)
            other.get_scene(OTHER).clips[0].muted = True
            project_manager.save_project(other)
        return real_save(current, **kwargs)

    monkeypatch.setattr(routes, "save_project", racing_save)
    with pytest.raises(ProjectVersionConflict):
        _sync(project, SCENE, _ruler_dual() if branch == "dual" else _ruler_audio())
    assert _media_files(project) == ["v.mp4"]
    assert [asset.asset_id for asset in _load(project).assets] == ["vid"]


def test_an_exception_after_the_publish_leaves_no_derived_file(project, media, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("after the publish")
    monkeypatch.setattr(routes, "_validate_single_driver_per_lane", boom)
    with pytest.raises(RuntimeError, match="after the publish"):
        _sync(project, SCENE, _ruler_dual())
    assert _media_files(project) == ["v.mp4"]


# --------------------------------------------------------------------------
# What lands, and errors that propagate
# --------------------------------------------------------------------------

def test_a_dual_drop_publishes_a_fresh_family_name_and_commits_it(project, media):
    _committed, payload = _sync(project, SCENE, _ruler_dual())
    result = payload["results"][-1]
    files = [name for name in _media_files(project) if name != "v.mp4"]
    assert len(files) == 1 and _family(files[0])
    assert result["audio_asset"]["path"].replace("\\", "/") == f"media/{files[0]}"
    assert "audio_dropped" not in result
    assert routes.DERIVED_THUMBNAILS_KEY in payload
    stored = _load(project)
    derived = stored.get_asset(result["audio_asset"]["asset_id"])
    assert derived.media_probe_signature == routes._media_probe_signature(
        str(Path(project) / "media" / files[0]))
    # The same drop again reuses it: one family, one extraction.
    _sync(project, SCENE, _ruler_dual(start=400))
    assert media.calls == 1
    assert [name for name in _media_files(project) if name != "v.mp4"] == files


def test_a_publish_error_commits_nothing_and_is_not_no_audio(project, media, monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("disk says no")
    monkeypatch.setattr(routes, "atomic_replace", refuse)
    before = _load(project).to_dict()
    error = _refused(project, SCENE, _ruler_dual())
    # Coded and path-free: never a `FileNotFoundError` the handler answers as a 404
    # carrying absolute paths (implementation audit).
    assert (error.status, error.code) == (500, "derived_audio_publish_failed")
    assert project not in str(error) and "disk says no" not in str(error)
    assert _load(project).to_dict()["scenes"] == before["scenes"]
    assert _media_files(project) == ["v.mp4"]


def test_a_video_changed_during_extraction_refuses_source_changed(project, media):
    media.on_extract = lambda _out: (Path(project) / "media" / "v.mp4").write_bytes(b"other" * 500)
    error = _refused(project, SCENE, _ruler_dual())
    assert (error.status, error.code) == (409, "source_changed")
    assert _media_files(project) == ["v.mp4"]


def test_publishing_outside_a_ledger_is_an_error_not_no_audio(project, media):
    loaded = _load(project)
    with pytest.raises(RuntimeError, match="derived_media_ledger"):
        routes._prepare_video_audio_asset(loaded, loaded.get_asset("vid"), 24.0)
    assert media.calls == 0


def test_the_ledger_is_its_own_module_and_resets():
    with derived_media.derived_media_ledger() as outer:
        assert derived_media.current_ledger() is outer
        with derived_media.derived_media_ledger() as inner:
            assert derived_media.current_ledger() is inner
        assert derived_media.current_ledger() is outer
    with pytest.raises(RuntimeError):
        derived_media.current_ledger()


# --------------------------------------------------------------------------
# A dual drop whose audio cannot be placed places the video only
# --------------------------------------------------------------------------

@pytest.mark.parametrize("cause,reason", [
    ("no_audio", "no_audio"), ("sub_frame", "invalid_duration"), ("server_silent", "no_audio")])
def test_a_ruler_dual_drop_without_audio_places_the_video_and_removes_its_lane(
        project, media, cause, reason):
    if cause == "no_audio":
        media.extract = False
    elif cause == "sub_frame":
        media.duration = 0.01
    else:
        stored = _load(project)
        stored.get_asset("vid").has_audio = False
        project_manager.save_project(stored)
    _committed, payload = _sync(project, SCENE, _ruler_dual())
    result = payload["results"][-1]
    assert result["audio_dropped"] == {"reason": reason, "removed_audio_lane": True}
    assert result["audio_track"] is None and result["audio_asset"] is None
    assert result["group_id"] == ""
    scene = _load(project).get_scene(SCENE)
    assert scene.video_lane_count == 3 and scene.audio_lane_count == 1
    assert [clip.clip_id for clip in scene.clips][-1] == result["clip_id"]
    assert scene.linked_item_groups == []
    assert [asset.asset_id for asset in _load(project).assets] == ["vid"]
    assert _media_files(project) == ["v.mp4"]
    assert routes.DERIVED_THUMBNAILS_KEY not in payload


def test_a_dual_drop_onto_an_existing_audio_lane_keeps_the_lane(project, media):
    media.duration = 0.01
    _committed, payload = _sync(project, SCENE, [{"type": "create_clip", "fields": {
        "asset_id": "vid", "track_index": 1, "audio_lane_index": 0,
        "timeline_start_frame": 10, "dual_drop": True}}])
    assert payload["results"][0]["audio_dropped"] == {
        "reason": "invalid_duration", "removed_audio_lane": False}
    assert _load(project).get_scene(SCENE).audio_lane_count == 1


# --------------------------------------------------------------------------
# Dedupe by name family
# --------------------------------------------------------------------------

def test_a_planted_legacy_file_adopted_by_sync_is_never_reused(project, media, monkeypatch):
    legacy = Path(project) / "media" / "vid_audio.wav"
    legacy.write_bytes(b"planted" * 100)
    # The planted file probes as a 0.5 s tone (the pre-plan probe planted a real one).
    monkeypatch.setattr(routes, "_extract_asset_media_metadata", lambda *_a, **_k: {
        "width": 0, "height": 0, "frame_count": 0, "fps": 0.0, "duration_sec": 0.5,
        "sample_rate": 48000, "has_audio": True})
    stored = _load(project)
    assert routes._sync_media_folder(stored)
    project_manager.save_project(stored)
    adopted = next(asset for asset in _load(project).assets
                   if asset.path.replace("\\", "/") == "media/vid_audio.wav")
    _committed, payload = _sync(project, SCENE, _ruler_dual())
    assert media.calls == 1
    used = payload["results"][-1]["audio_asset"]
    assert used["asset_id"] != adopted.asset_id and _family(Path(used["path"]).name)
    assert legacy.read_bytes() == b"planted" * 100
    after = _load(project).get_asset(adopted.asset_id)
    assert after is not None and after.path == adopted.path


def _digest(project_dir, video):
    """The family digest for `video` as its file is on disk now."""
    return routes._derived_audio_digest(
        video, routes._media_probe_signature(str(Path(project_dir) / video.path)))


def _family_record(project_dir, suffix, *, signature=None, name_key="vid", video=None):
    stored = _load(project_dir)
    video = video or stored.get_asset("vid")
    digest = _digest(project_dir, video)
    path = Path(project_dir) / "media" / f"{name_key}_audio_{digest}-{suffix}.wav"
    path.write_bytes(b"f" * 2048)
    asset = Asset(asset_id=f"fam-{suffix}", name="fam", asset_type="audio",
                  path=f"media/{path.name}", duration_sec=2.0,
                  media_probe_signature=(routes._media_probe_signature(str(path))
                                         if signature is None else signature))
    stored.assets.append(asset)
    project_manager.save_project(stored)
    return asset


def test_a_family_record_whose_file_changed_is_not_reused(project, media):
    stale = _family_record(project, "00000000", signature="1:1")
    _committed, payload = _sync(project, SCENE, _ruler_dual())
    assert media.calls == 1
    assert payload["results"][-1]["audio_asset"]["asset_id"] != stale.asset_id


def test_of_two_family_records_the_first_that_matches_wins(project, media):
    _family_record(project, "00000000", signature="1:1")
    good = _family_record(project, "11111111")
    _committed, payload = _sync(project, SCENE, _ruler_dual())
    assert media.calls == 0
    assert payload["results"][-1]["audio_asset"]["asset_id"] == good.asset_id


def test_a_record_with_no_signature_is_never_reused(project, media):
    _family_record(project, "22222222", signature="")
    _sync(project, SCENE, _ruler_dual())
    assert media.calls == 1


def test_a_key_with_regex_characters_matches_only_its_own_family(project):
    stored = _load(project)
    video = Asset(asset_id="v.1(", name="odd", asset_type="video", path="media/v.mp4",
                  frame_count=48, duration_sec=2.0, has_audio=True)
    digest = _digest(project, video)
    # Unescaped, `.` would match `x` and `(` would open a group.
    lookalike = Path(project) / "media" / f"vx1(_audio_{digest}-33333333.wav"
    lookalike.write_bytes(b"l" * 2048)
    stored.assets.append(Asset(asset_id="look", asset_type="audio", path=f"media/{lookalike.name}",
                               duration_sec=2.0,
                               media_probe_signature=routes._media_probe_signature(str(lookalike))))
    assert routes._reusable_derived_audio(stored, "v.1(", digest) is None
    assert routes._derived_audio_family("v.1(", digest).fullmatch(
        os.path.normcase(f"media/v.1(_audio_{digest}-33333333.wav"))


def test_a_sonder_replacement_names_a_new_family(project, media):
    _sync(project, SCENE, _ruler_dual())
    stored = _load(project)
    stored.get_asset("vid").media_replaced_at = "2026-12-03T10:00:00"
    project_manager.save_project(stored)
    _sync(project, SCENE, _ruler_dual(start=400))
    assert media.calls == 2
    assert len([name for name in _media_files(project) if _family(name)]) == 2


def test_a_video_overwritten_at_the_same_length_is_extracted_again(project, media):
    """Found by the implementation audit: a file rewritten outside Sonder keeps every
    recorded field (a sync re-probes the same frame count), so only the live file
    signature in the digest keeps its old audio from being reused."""
    _sync(project, SCENE, _ruler_dual())
    video = Path(project) / "media" / "v.mp4"
    video.write_bytes(b"remix" * 400)
    os.utime(video, ns=(video.stat().st_atime_ns, video.stat().st_mtime_ns + 10_000_000))
    _committed, payload = _sync(project, SCENE, _ruler_dual(start=400))
    assert media.calls == 2
    placed = payload["results"][-1]["audio_asset"]["path"]
    assert len([name for name in _media_files(project) if _family(name)]) == 2
    assert Path(placed).name in _media_files(project)


# --------------------------------------------------------------------------
# Two drops at once
# --------------------------------------------------------------------------

def test_two_drops_from_one_version_publish_distinct_names_and_keep_only_the_winner(
        project, media):
    barrier = threading.Barrier(2, timeout=30)
    media.on_extract = lambda _out: barrier.wait()
    outcomes = {}

    def drop(scene_id):
        try:
            outcomes[scene_id] = _sync(project, scene_id, _ruler_dual())[1]
        except Exception as exc:  # noqa: BLE001 - the loser's error is the subject
            outcomes[scene_id] = exc

    threads = [threading.Thread(target=drop, args=(scene_id,)) for scene_id in (SCENE, OTHER)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    winners = [value for value in outcomes.values() if isinstance(value, dict)]
    losers = [value for value in outcomes.values() if not isinstance(value, dict)]
    assert len(winners) == 1 and len(losers) == 1
    assert isinstance(losers[0], ProjectVersionConflict)
    assert media.calls == 2
    kept = [name for name in _media_files(project) if name != "v.mp4"]
    assert len(kept) == 1
    assert winners[0]["results"][-1]["audio_asset"]["path"].replace("\\", "/") == f"media/{kept[0]}"
    derived = [asset for asset in _load(project).assets if asset.asset_type == "audio"]
    assert len(derived) == 1


# --------------------------------------------------------------------------
# The cleanup helper
# --------------------------------------------------------------------------

def test_cleanup_keeps_a_file_referenced_under_another_spelling(project):
    stored = _load(project)
    target = Path(project) / "media" / "Kept.wav"
    target.write_bytes(b"k" * 2048)
    stored.assets.append(Asset(asset_id="kept", asset_type="audio", path="media\\KEPT.wav"
                               if os.name == "nt" else "media/./Kept.wav"))
    project_manager.save_project(stored)
    routes._discard_unreferenced_files(project, [("media/Kept.wav", str(target))])
    assert target.exists()
    orphan = Path(project) / "media" / "orphan.wav"
    orphan.write_bytes(b"o" * 2048)
    routes._discard_unreferenced_files(project, [("media/orphan.wav", str(orphan))])
    assert not orphan.exists()


def test_cleanup_keeps_the_file_when_the_project_cannot_be_read(project, monkeypatch):
    orphan = Path(project) / "media" / "orphan.wav"
    orphan.write_bytes(b"o" * 2048)

    def unreadable(_project_dir):
        raise OSError("unreadable")
    monkeypatch.setattr(routes, "load_project", unreadable)
    routes._discard_unreferenced_files(project, [("media/orphan.wav", str(orphan))])
    assert orphan.exists()


# --------------------------------------------------------------------------
# Thumbnails after the commit, from the handler
# --------------------------------------------------------------------------

def test_the_handler_writes_the_waveform_after_the_commit_and_never_replies_paths(
        project, media, monkeypatch):
    route_module = _load_route_module(monkeypatch)
    monkeypatch.setattr(route_module, "_extract_audio_from_video", media.extract_audio)
    monkeypatch.setattr(route_module, "_get_audio_duration", lambda *_a, **_k: 2.0)
    monkeypatch.setattr(route_module, "_load_project_from_request",
                        lambda request, **_k: project_manager.load_project(project))
    written = []

    def thumbnail(asset_type, source, destination):
        written.append((asset_type, os.path.basename(source)))
        Path(destination).write_bytes(b"png")
        return True
    monkeypatch.setattr(route_module, "ensure_thumbnail", thumbnail)
    scene = _load(project).get_scene(SCENE)
    response = asyncio.run(_mutations_handler(route_module)(DummyRequest(
        match_info={"project_id": "project", "scene_id": SCENE},
        body={"operations": with_evidence(scene, _ruler_dual())}, method="POST")))
    assert response.status == 200
    payload = _response_json(response)
    assert route_module.DERIVED_THUMBNAILS_KEY not in payload
    assert str(project) not in response.body.decode("utf-8")
    derived = payload["results"][-1]["audio_asset"]
    assert written == [("audio", Path(derived["path"]).name)]
    assert _thumbnails(project) == [f"{derived['asset_id']}.png"]


# --------------------------------------------------------------------------
# Take restoration: the same family, the same cleanup
# --------------------------------------------------------------------------

from test_take_restoration import _expected as _take_expected, _geometry, take_project  # noqa: E402,F401

TAKE_GEOMETRY = [17, 30, 40, 20, 33]


@pytest.fixture
def take_dir(take_project, monkeypatch):
    project, calls = take_project
    project.assets.remove(project.get_asset("a1"))
    project_manager.save_project(project)
    monkeypatch.setattr(routes, "_load_project_from_request",
                        lambda request, **_k: project_manager.load_project(project.project_dir))
    return project.project_dir, calls


def _restore_ops(project_dir, *, dual=True):
    stored = _load(project_dir)
    scene = stored.get_scene("s1")
    geometry = _geometry(TAKE_GEOMETRY)
    expected = _take_expected(stored, scene, stored.get_asset("v1"), geometry)
    if not dual:
        return [{"type": "create_audio_track", "fields": {
            "asset_id": "v1", "timeline_start_frame": 20, "lane_index": 0, "restore_take": True},
            "expected": expected}]
    return [
        {"type": "set_lane_count", "lane_type": "video", "count": scene.video_lane_count + 1},
        {"type": "set_lane_count", "lane_type": "audio", "count": scene.audio_lane_count + 1},
        {"type": "create_clip", "fields": {
            "asset_id": "v1", "timeline_start_frame": 20, "track_index": scene.video_lane_count,
            "audio_lane_index": scene.audio_lane_count, "dual_drop": True,
            "link_video_audio": True, "restore_take": True},
         "expected": expected},
    ]


@pytest.mark.parametrize("dual", [True, False], ids=["restore_dual", "restore_audio_only"])
def test_a_refused_restore_leaves_no_derived_file(take_dir, dual):
    project_dir, calls = take_dir
    error = _refused(project_dir, "s1", _restore_ops(project_dir, dual=dual) + _later_404())
    assert error.status == 404
    assert calls["extract"] == 1
    assert _media_files(project_dir) == ["take.mp4", "take_audio.wav"]


def test_a_restore_publishes_into_the_family_and_every_drop_reuses_it(take_dir):
    project_dir, calls = take_dir
    _committed, payload = _sync(project_dir, "s1", _restore_ops(project_dir))
    first = payload["results"][-1]
    assert first["take_restoration"]["audio_source"] == "extracted"
    name = Path(first["audio_asset"]["path"]).name
    assert _family(name, key="v1")
    _committed, again = _sync(project_dir, "s1", _restore_ops(project_dir))
    assert again["results"][-1]["audio_asset"]["asset_id"] == first["audio_asset"]["asset_id"]
    scene = _load(project_dir).get_scene("s1")
    _committed, plain = _sync(project_dir, "s1", [
        {"type": "set_lane_count", "lane_type": "video", "count": scene.video_lane_count + 1},
        {"type": "set_lane_count", "lane_type": "audio", "count": scene.audio_lane_count + 1},
        {"type": "create_clip", "fields": {
            "asset_id": "v1", "timeline_start_frame": 60, "track_index": scene.video_lane_count,
            "audio_lane_index": scene.audio_lane_count, "dual_drop": True}}])
    assert plain["results"][-1]["audio_asset"]["asset_id"] == first["audio_asset"]["asset_id"]
    assert calls["extract"] == 1
    assert [n for n in _media_files(project_dir) if _family(n, key="v1")] == [name]


# --------------------------------------------------------------------------
# Permanent delete acts on the uses its dialog showed, by key
# --------------------------------------------------------------------------

from server.timeline_state import GenerationJob, GuideFrame, ReferenceEntity, ReferenceMember, TimelineProject  # noqa: E402
from test_project_write_registry import P, _run as _run_route, _setup, _write_concurrently  # noqa: E402

_DELETE_ROUTES = [
    (f"POST {P}/assets/permanent", lambda keys, force: {"asset_id": "gone-1",
                                                        "confirmed_usage_keys": keys, "force": force}),
    (f"POST {P}/assets/bulk-permanent-delete",
     lambda keys, force: {"asset_ids": ["gone-1", "gone-2"], "confirmed_usage_keys": keys, "force": force}),
]


def _delete(route_module, dir_name, key, body):
    return _run_route(route_module, key, DummyRequest(match_info={"project_id": dir_name}, body=body))


def _keys_now(route_module, project_dir, asset_id="gone-1"):
    project = project_manager.load_project(project_dir)
    return [row["usage_key"] for row in
            route_module._find_asset_usages(project, project.get_asset(asset_id))["usages"]]


def _clip(clip_id, path="media/gone-1.png", start=0):
    return ClipReference(clip_id=clip_id, source_path=path, timeline_start_frame=start,
                         timeline_end_frame=start + 24, source_out_frame=24, total_source_frames=24)


def _place(*clips, scene_id="s1"):
    def mutate(other):
        other.get_scene(scene_id).clips.extend(clips)
    return mutate


def _unplace(clip_id, scene_id="s1"):
    def mutate(other):
        scene = other.get_scene(scene_id)
        scene.clips = [clip for clip in scene.clips if clip.clip_id != clip_id]
    return mutate


def _both(*mutations):
    def mutate(other):
        for mutation in mutations:
            mutation(other)
    return mutate


@pytest.mark.parametrize("key, body", _DELETE_ROUTES)
@pytest.mark.parametrize("change", ["swap", "add_and_remove"])
def test_a_use_swapped_for_another_since_the_dialog_is_refused(key, body, change, tmp_path, monkeypatch):
    """The Phase 5 count would pass both: one use removed and one added keeps the
    count, but the new use is not the one the dialog showed."""
    route_module, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "used", _place(_clip("c-seen"), _clip("c-kept", start=48)))
    confirmed = _keys_now(route_module, project_dir)
    if change == "swap":
        _write_concurrently(project_dir, "swapped", _both(_unplace("c-seen"), _place(_clip("c-new", start=96))))
    else:
        _write_concurrently(project_dir, "moved", _both(
            _unplace("c-seen"), _place(_clip("c-new", start=96), scene_id="s2")))
    assert len(_keys_now(route_module, project_dir)) == len(confirmed)

    response = _delete(route_module, dir_name, key, body(confirmed, True))

    assert response.status == 409, _response_json(response)
    payload = _response_json(response)
    assert payload["code"] == "usages_changed"
    new = [row for row in payload["usages"] if row["usage_key"] not in confirmed]
    assert [row["clip_id"] for row in new] == ["c-new"]
    assert project_manager.load_project(project_dir).get_asset("gone-1") is not None

    # The re-ask's resend, with the refusal's keys, deletes.
    response = _delete(route_module, dir_name, key, body([row["usage_key"] for row in payload["usages"]], True))
    assert response.status == 200, _response_json(response)
    assert project_manager.load_project(project_dir).get_asset("gone-1") is None


@pytest.mark.parametrize("key, body", _DELETE_ROUTES)
def test_an_empty_list_deletes_an_unused_asset(key, body, tmp_path, monkeypatch):
    route_module, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    response = _delete(route_module, dir_name, key, body([], False))

    assert response.status == 200, _response_json(response)
    assert project_manager.load_project(project_dir).get_asset("gone-1") is None


def test_two_assets_sharing_a_path_keep_distinct_keys(tmp_path, monkeypatch):
    route_module, project_dir, dir_name = _setup(tmp_path, monkeypatch)

    def share(other):
        other.get_asset("gone-2").path = "media/gone-1.png"
        other.get_scene("s1").clips.append(_clip("c-shared"))
    _write_concurrently(project_dir, "shared", share)
    first, second = _keys_now(route_module, project_dir, "gone-1"), _keys_now(route_module, project_dir, "gone-2")
    assert len(first) == len(second) == 1 and first != second

    # Confirming one asset's use does not confirm the other's.
    response = _delete(route_module, dir_name, _DELETE_ROUTES[1][0], _DELETE_ROUTES[1][1](first, True))
    assert response.status == 409 and _response_json(response)["code"] == "usages_changed"
    response = _delete(route_module, dir_name, _DELETE_ROUTES[1][0], _DELETE_ROUTES[1][1](first + second, True))
    assert response.status == 200, _response_json(response)


def _every_kind_of_use(project):
    scene = project.get_scene("s1")
    scene.clips.append(_clip("c1"))
    scene.audio_tracks.append(AudioTrack(track_id="a1", source_path="media/gone-1.png", timeline_start_frame=0,
                                         timeline_end_frame=24, total_source_frames=24))
    scene.guide_frames.append(GuideFrame(frame_index=4, asset_id="gone-1", strength=1.0))
    project.references = [ReferenceEntity(reference_id="ref-1", name="Hero",
                                    members=[ReferenceMember(member_id="m1", asset_id="gone-1", order=0)])]
    project.generation_queue.append(GenerationJob(job_id="made-it", scene_id="s1", status="completed",
                                                  result_asset_id="gone-1"))


def test_every_usage_row_carries_its_key_and_a_guide_its_id(tmp_path, monkeypatch):
    route_module, project_dir, _dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "used", _every_kind_of_use)
    project = project_manager.load_project(project_dir)

    rows = route_module._find_asset_usages(project, project.get_asset("gone-1"))["usages"]

    guide = project.get_scene("s1").guide_frames[-1]
    assert {row["type"]: row["usage_key"] for row in rows} == {
        "clip": '["clip","gone-1","s1","c1"]',
        "audio_track": '["audio_track","gone-1","s1","a1"]',
        "guide_frame": f'["guide_frame","gone-1","s1","{guide.guide_id}"]',
        "reference_member": '["reference_member","gone-1","",["ref-1","m1"]]',
        "generation_job": '["generation_job","gone-1","s1","made-it"]',
    }
    assert [row["guide_id"] for row in rows if row["type"] == "guide_frame"] == [guide.guide_id]
    bulk = route_module._aggregate_asset_usages(project, [project.get_asset("gone-1")])["usages"]
    assert sorted(row["usage_key"] for row in bulk) == sorted(row["usage_key"] for row in rows)


def test_a_queued_input_and_a_member_without_an_id_have_keys_of_their_own():
    rows = [{"type": "queued_reference_input", "asset_id": "x", "scene_id": "s1", "job_id": "j1"},
            {"type": "generation_job", "asset_id": "x", "scene_id": "s1", "job_id": "j1"},
            {"type": "reference_member", "asset_id": "x", "scene_id": "", "reference_id": "r",
             "member_id": "", "order": 2}]
    keys = [routes._usage_key(row) for row in rows]
    assert keys == ['["queued_reference_input","x","s1","j1"]', '["generation_job","x","s1","j1"]',
                    '["reference_member","x","",["r",null,2]]']


def test_two_loads_of_rows_stored_without_ids_give_equal_keys(tmp_path, monkeypatch):
    """Clips, audio tracks and jobs stored without an id get a deterministic one at load,
    so the keys a dialog confirmed name the same rows when the delete reads again."""
    route_module, project_dir, _dir_name = _setup(tmp_path, monkeypatch)
    _write_concurrently(project_dir, "used", _every_kind_of_use)
    data = project_manager.load_project(project_dir).to_dict()
    for scene in data["scenes"]:
        for row in scene.get("clips", []):
            row.pop("clip_id", None)
        for row in scene.get("audio_tracks", []):
            row["track_id"] = ""
    for job in data["generation_queue"]:
        job["job_id"] = None

    def keys_of(project):
        return [row["usage_key"] for row in
                route_module._find_asset_usages(project, project.get_asset("gone-1"))["usages"]]

    first, second = (keys_of(TimelineProject.from_dict(copy.deepcopy(data))) for _ in range(2))
    assert first == second
    items = [json_item for json_item in (key.rsplit(",", 1)[-1] for key in first)]
    assert all(item not in {'""]', "null]"} for item in items), first


# --------------------------------------------------------------------------
# The aiohttp loop never takes the project write lock
# --------------------------------------------------------------------------

def test_the_suite_runs_with_the_loop_lock_check_armed():
    assert os.environ.get(project_manager.LOCK_OFF_LOOP_ENV) == "1"


def test_the_loop_thread_taking_the_write_lock_raises(tmp_path):
    async def on_the_loop():
        project_manager._project_write_lock(str(tmp_path))

    with pytest.raises(RuntimeError, match="event loop thread must not take the project write lock"):
        asyncio.run(on_the_loop())


def test_off_the_loop_and_on_a_worker_threads_own_loop_the_lock_is_taken(tmp_path):
    with project_manager._project_write_lock(str(tmp_path)):
        pass
    errors = []

    def prompt_worker():
        # The ComfyUI prompt worker's shape: `asyncio.run` in a thread of its own.
        async def run():
            with project_manager._project_write_lock(str(tmp_path)):
                pass
        try:
            asyncio.run(run())
        except Exception as error:  # noqa: BLE001 - reported below
            errors.append(error)

    worker = threading.Thread(target=prompt_worker)
    worker.start()
    worker.join(10)
    assert errors == []


def test_run_project_io_takes_the_lock_off_the_loop(tmp_path):
    async def through_the_worker():
        def locked():
            with project_manager._project_write_lock(str(tmp_path)):
                return "held"
        return await routes.run_project_io(locked)

    assert asyncio.run(through_the_worker()) == "held"


def test_an_allowance_needs_a_reason_and_ends_with_its_block(tmp_path):
    async def on_the_loop():
        with project_manager.allow_project_lock_on_loop("this test"):
            project_manager._project_write_lock(str(tmp_path))
        project_manager._project_write_lock(str(tmp_path))

    with pytest.raises(RuntimeError):
        asyncio.run(on_the_loop())
    with pytest.raises(ValueError):
        with project_manager.allow_project_lock_on_loop("  "):
            pass


# Every test that lets the loop take the lock, and why: storage code called directly
# inside an `async def` test, never a route. A new use is added here with its reason.
_ALLOWED_LOCK_ON_LOOP = {
    # Stand-in handlers that call storage to raise through the error middleware.
    "test_project_cross_process.py": ['"a stand-in handler raises busy through the middleware"'],
    "test_project_mutation_pipeline_backend.py": [
        '"a stand-in handler raises a version conflict through the middleware"'],
    # The test's own reads of what the route committed; the route stays checked.
    "test_streamed_media_uploads.py": ['"the test reads what the route committed"'],
    "test_write_pipeline_1c.py": ['"the test polls what the cancelled route committed"'],
    "test_write_pipeline_part2_3.py": ['"this test"'],
}


def test_every_allowance_is_listed_with_its_reason():
    """Every use, in the tests and in shipped code, is a call listed above. Shipped code
    has none: the only mention outside the tests is the definition itself."""
    repo = Path(__file__).resolve().parent.parent
    definition = repo / "server" / "project_manager.py"
    found = {}
    for folder in ("tests", "server", "nodes"):
        for path in sorted((repo / folder).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if path == definition:
                # The `def` and its own error message; nothing in it calls it.
                assert len(re.findall(r"\ballow_project_lock_on_loop\(", text)) == 1
                assert re.search(r"^def allow_project_lock_on_loop\b", text, re.M)
                continue
            reasons = [reason.strip() for reason in
                       re.findall(r"allow_project_lock_on_loop\(([^)]*)\)", text)]
            if path.name == Path(__file__).name:
                # This file names it in the pattern strings above too.
                reasons = [reason for reason in reasons if reason != '"  "']
            else:
                # A mention that is neither an import nor a call (an alias, a
                # getattr) would hide a use from this list.
                mentions = text.count("allow_project_lock_on_loop")
                imports = len(re.findall(r"import[^\n]*\ballow_project_lock_on_loop\b", text))
                assert mentions == imports + len(reasons), path.name
            if reasons:
                found[f"{folder}/{path.name}" if folder != "tests" else path.name] = reasons
    assert found == _ALLOWED_LOCK_ON_LOOP


# The five routes the bug tracker named (*Lazy provenance hydration takes the project
# write lock through plain attribute access*), driven with assets whose provenance is
# still on disk: building their payload hydrates it, which takes the lock, so it must
# run off the loop. The armed check raises if it does not.

from server import project_storage  # noqa: E402
from test_project_write_registry import _ROUTE_CASES, _Request, _png_bytes  # noqa: E402

_HYDRATING_ROUTES = [f"POST {P}/assets/restore", f"PUT {P}/assets/{{asset_id}}",
                     f"POST {P}/assets/viewport_snapshot", f"POST {P}/assets/extract_frame",
                     f"POST {P}/assets/output-frame"]


def _split_provenance(project_dir):
    project = project_manager.load_project(project_dir)
    for asset in project.assets:
        asset.generation_params = {"prompt": f"made {asset.asset_id}", "seed": 7}
    project_manager.save_project(project, notify=False)
    assert all(asset._generation_unhydrated for asset in project_manager.load_project(project_dir).assets)


@pytest.fixture
def hydrations(monkeypatch):
    seen = []
    real = project_storage.hydrate_asset

    def counted(asset):
        if getattr(asset, "_generation_unhydrated", False):
            on_loop = (threading.current_thread() is threading.main_thread()
                       and asyncio._get_running_loop() is not None)
            seen.append((asset.asset_id, on_loop))
        return real(asset)

    monkeypatch.setattr(project_storage, "hydrate_asset", counted)
    return seen


@pytest.mark.parametrize("key", _HYDRATING_ROUTES)
def test_a_route_answering_an_unhydrated_asset_hydrates_it_off_the_loop(key, tmp_path, monkeypatch, hydrations):
    route_module, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _split_provenance(project_dir)
    case = _ROUTE_CASES[key]
    if case.get("prepare"):
        case["prepare"](route_module, monkeypatch)

    response = _run_route(route_module, key, _Request(
        match_info={"project_id": dir_name, **(case.get("match") or {})},
        body=copy.deepcopy(case.get("body")), method=case.get("method", "POST")))

    assert response.status in (200, 201), _response_json(response)
    if key in {f"POST {P}/assets/restore", f"PUT {P}/assets/{{asset_id}}"}:
        # These answer a stored asset; the three frame routes answer the one they made.
        assert hydrations, "the answer read an unhydrated asset's provenance"
    assert not [asset_id for asset_id, on_loop in hydrations if on_loop]


def test_an_import_beside_unhydrated_assets_reads_them_off_the_loop(tmp_path, monkeypatch, hydrations):
    from aiohttp import FormData, web
    from aiohttp.test_utils import TestClient, TestServer
    from server import upload_streaming

    route_module, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    _split_provenance(project_dir)
    monkeypatch.setattr(upload_streaming, "UPLOAD_DISK_RESERVE_BYTES", 0)
    path = "/sonder-editor/project/{project_id}/assets/import"
    handler = next(route.handler for route in route_module.routes
                   if route.method == "POST" and route.path == path)

    async def scenario():
        app = web.Application()
        app.router.add_post(path, handler)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            form = FormData()
            form.add_field("file", _png_bytes(), filename="imported.png", content_type="image/png")
            response = await client.post(f"/sonder-editor/project/{dir_name}/assets/import", data=form)
            return response.status, await response.json()
        finally:
            await client.close()

    status, payload = asyncio.run(scenario())

    assert status == 201, payload
    assert not [asset_id for asset_id, on_loop in hydrations if on_loop]
