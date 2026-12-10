"""New takes join a pinned run (Run Marks the Cutoff, Phase 2, Part 2.2, C2).

Real projects and real pins: a run reads the project as it was at its cutoff, plus the
takes that landed since, each the way the live timeline has it when the run starts.
"""
import gc

import pytest

from server import project_commit as pc, project_manager as pm, project_run_pins as pins
from server import run_takes
from server.timeline_state import Asset, AudioTrack, ClipReference, LaneConfig, Scene


@pytest.fixture(autouse=True)
def fresh_store(monkeypatch):
    monkeypatch.setattr(pins, "_PROJECTS", {})
    monkeypatch.setattr(pins, "_NAMES_CACHE", {})
    yield
    gc.collect()
    pins.release_all()


def _take(asset_id, path, **params):
    """A Save Video Take's asset: its provenance carries `take_placement_policy`."""
    return Asset(asset_id=asset_id, name=asset_id, asset_type="video", path=path,
                 generation_params={"prompt": asset_id, "take_placement_policy": "authored_v1", **params})


def _project(tmp_path):
    project = pm.create_project("Takes", base_dir=str(tmp_path))
    scene = Scene(scene_id="s", duration_frames=240, video_lane_count=2, audio_lane_count=1,
                  video_lane_configs=[LaneConfig(lane_id="v0"), LaneConfig(lane_id="v1")],
                  audio_lane_configs=[LaneConfig(lane_id="a0")])
    project.add_scene(scene)
    project.add_scene(Scene(scene_id="other", duration_frames=240, video_lane_count=1,
                            video_lane_configs=[LaneConfig(lane_id="o0")]))
    project.assets.append(_take("old", "media/old.mp4"))
    scene.clips.append(ClipReference(clip_id="c-old", source_path="media/old.mp4", track_index=0,
                                     timeline_start_frame=0, timeline_end_frame=48, is_generated=True))
    pm.save_project(project, notify=False)
    return project.project_dir


def _pinned(project_dir, owner="run-1"):
    return pm.load_pinned_project(project_dir, pins.take(project_dir, owner))


def _edit_live(project_dir, change):
    live = pm.load_project(project_dir)
    change(live)
    pm.save_project(live, notify=False)


def _land_take(live, asset_id="t1", *, lane=1, start=48, end=96, clip_id=None, audio=False, scene_id="s"):
    """What a take commit does on live: a generated asset and its clip (and audio)."""
    path = f"media/{asset_id}.mp4"
    live.assets.append(_take(asset_id, path))
    scene = live.get_scene(scene_id)
    scene.clips.append(ClipReference(clip_id=clip_id or f"c-{asset_id}", source_path=path, track_index=lane,
                                     timeline_start_frame=start, timeline_end_frame=end, is_generated=True))
    if audio:
        scene.audio_tracks.append(AudioTrack(track_id=f"a-{asset_id}", source_path=path, lane_index=0,
                                             timeline_start_frame=start, timeline_end_frame=end))


def _clips(project, scene_id="s"):
    return {clip.clip_id: clip for clip in project.get_scene(scene_id).clips}


def test_nothing_committed_since_the_pin_reads_no_live(tmp_path, monkeypatch):
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)
    monkeypatch.setattr(run_takes, "load_project", lambda _dir: pytest.fail("read live"))
    assert run_takes.join_new_takes(pinned, "s") == {"read": False, "clips": 0, "audio": 0, "assets": 0}


def test_a_new_take_joins_on_its_lane_with_its_asset_audio_and_link(tmp_path):
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)

    def land(live):
        _land_take(live, audio=True)
        live.get_scene("s").linked_item_groups.append(
            {"group_id": "g1", "items": [{"type": "clip", "id": "c-t1"}, {"type": "audio", "id": "a-t1"}]})

    _edit_live(project_dir, land)
    counts = run_takes.join_new_takes(pinned, "s")

    assert counts == {"read": True, "clips": 1, "audio": 1, "assets": 1}
    scene = pinned.get_scene("s")
    assert _clips(pinned)["c-t1"].track_index == 1  # its live lane, v1, free in the pin
    assert [t.track_id for t in scene.audio_tracks] == ["a-t1"]
    assert pinned.get_asset("t1") is not None
    assert scene.linked_item_groups == [
        {"group_id": "g1", "items": [{"type": "clip", "id": "c-t1"}, {"type": "audio", "id": "a-t1"}]}]
    # Joined items count as already there, so the take commit never adds them again.
    seen = pc.snapshot_item_ids(pinned)
    assert "c-t1" in seen["clips"] and "a-t1" in seen["audio"] and "t1" in seen["assets"] and "g1" in seen["links"]
    with pytest.raises(pm.PinnedProjectError):
        pm.save_project(pinned)


@pytest.mark.parametrize("edit, expected", [
    ("trimmed", {"c-t1": (60, 90, False)}),
    ("muted", {"c-t1": (48, 96, True)}),
    ("moved", {"c-t1": (120, 168, False)}),
    ("split", {"c-t1": (48, 70, False), "c-t1b": (70, 96, False)}),
    ("deleted", {}),
])
def test_a_take_joins_as_the_live_timeline_has_it_when_the_run_starts(tmp_path, edit, expected):
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)
    _edit_live(project_dir, _land_take)

    def change(live):
        scene = live.get_scene("s")
        clip = next(c for c in scene.clips if c.clip_id == "c-t1")
        if edit == "trimmed":
            clip.timeline_start_frame, clip.timeline_end_frame = 60, 90
        elif edit == "muted":
            clip.muted = True
        elif edit == "moved":
            clip.timeline_start_frame, clip.timeline_end_frame = 120, 168
        elif edit == "split":
            clip.timeline_end_frame = 70
            scene.clips.append(ClipReference(clip_id="c-t1b", source_path=clip.source_path, track_index=1,
                                             timeline_start_frame=70, timeline_end_frame=96, is_generated=True))
        else:
            scene.clips.remove(clip)

    _edit_live(project_dir, change)
    run_takes.join_new_takes(pinned, "s")

    joined = {cid: (c.timeline_start_frame, c.timeline_end_frame, c.muted)
              for cid, c in _clips(pinned).items() if cid != "c-old"}
    assert joined == expected


def test_edits_since_the_pin_stay_out(tmp_path):
    """A post-click edit (a move, an import), an old take dragged in, another scene's
    take and a timeline export all stay out; only the new take joins."""
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)

    def edits(live):
        scene = live.get_scene("s")
        scene.clips[0].timeline_start_frame, scene.clips[0].timeline_end_frame = 100, 148  # move
        live.assets.append(Asset(asset_id="imp", name="imp", asset_type="video", path="media/imp.mp4"))
        scene.clips.append(ClipReference(clip_id="c-imp", source_path="media/imp.mp4", track_index=1,
                                         timeline_start_frame=0, timeline_end_frame=24))
        scene.clips.append(ClipReference(clip_id="c-old2", source_path="media/old.mp4", track_index=1,
                                         timeline_start_frame=200, timeline_end_frame=240, is_generated=True))
        live.assets.append(_take("exp", "media/exp.mp4", editor_export={"sources": [], "include_video": True}))
        scene.clips.append(ClipReference(clip_id="c-exp", source_path="media/exp.mp4", track_index=1,
                                         timeline_start_frame=24, timeline_end_frame=40))
        _land_take(live, "t-other", lane=0, start=0, end=24, scene_id="other")
        _land_take(live, "t1", lane=1, start=48, end=96)

    _edit_live(project_dir, edits)
    counts = run_takes.join_new_takes(pinned, "s")

    assert counts["clips"] == 1 and counts["assets"] == 1
    assert set(_clips(pinned)) == {"c-old", "c-t1"}
    assert (_clips(pinned)["c-old"].timeline_start_frame, _clips(pinned)["c-old"].timeline_end_frame) == (0, 48)
    assert pinned.get_asset("imp") is None and pinned.get_asset("exp") is None
    assert [c.clip_id for c in pinned.get_scene("other").clips] == []


def test_a_take_overlapping_the_pins_items_goes_on_a_new_lane(tmp_path):
    """Overlapping chunks: live's lane v0 is the pin's too, but the pin's own clip
    covers the take's range there (a move the run does not see), so it gets a new lane."""
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)

    def land(live):
        live.get_scene("s").clips[0].timeline_start_frame = 200  # moved away on live only
        live.get_scene("s").clips[0].timeline_end_frame = 240
        _land_take(live, lane=0, start=24, end=72)

    _edit_live(project_dir, land)
    run_takes.join_new_takes(pinned, "s")

    scene = pinned.get_scene("s")
    lane = _clips(pinned)["c-t1"].track_index
    assert lane >= 1 and lane != 0
    assert not any(c.track_index == lane for c in scene.clips if c.clip_id != "c-t1")
    assert scene.video_lane_count >= lane + 1


def test_a_take_on_a_lane_hidden_differently_goes_on_a_new_lane_hidden_as_live(tmp_path):
    project = pm.load_project(_project(tmp_path))
    project.get_scene("s").clips.append(ClipReference(clip_id="c-pin1", source_path="media/old.mp4", track_index=1,
                                                      timeline_start_frame=150, timeline_end_frame=200))
    pm.save_project(project, notify=False)
    project_dir = project.project_dir
    pinned = _pinned(project_dir)

    def land(live):
        live.get_scene("s").video_lane_configs[1].hidden = True
        _land_take(live)

    _edit_live(project_dir, land)
    run_takes.join_new_takes(pinned, "s")

    scene = pinned.get_scene("s")
    lane = _clips(pinned)["c-t1"].track_index
    assert lane == 2 and scene.video_lane_configs[lane].hidden is True
    # The pin's own lane (and its clip) stay as the pin has them: hiding it is an edit.
    assert scene.video_lane_configs[1].hidden is False


def test_batch_takes_keep_live_order_on_new_lanes(tmp_path):
    """The earlier runs of a batch: each take on its own new lane in live, joined in
    live's lane order."""
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)

    def land(live):
        scene = live.get_scene("s")
        scene.video_lane_count = 4
        scene.video_lane_configs += [LaneConfig(lane_id="v2"), LaneConfig(lane_id="v3")]
        _land_take(live, "t3", lane=3, start=0, end=48)
        _land_take(live, "t2", lane=2, start=0, end=48)

    _edit_live(project_dir, land)
    run_takes.join_new_takes(pinned, "s")

    clips = _clips(pinned)
    assert clips["c-t2"].track_index < clips["c-t3"].track_index


def test_a_placeholder_the_pin_held_gives_way_to_the_live_record(tmp_path):
    """A sync placeholder (no provenance) in the pin, upgraded in place by the take
    commit on live: the joined record is live's, under the same id, once."""
    project = pm.load_project(_project(tmp_path))
    project.assets.append(Asset(asset_id="t1", name="t1", asset_type="video", path="media/t1.mp4"))
    pm.save_project(project, notify=False)
    pinned = _pinned(project.project_dir)

    def land(live):
        live.get_asset("t1").generation_params = {"prompt": "t1", "take_placement_policy": "authored_v1"}
        live.get_scene("s").clips.append(ClipReference(clip_id="c-t1", source_path="media/t1.mp4", track_index=1,
                                                       timeline_start_frame=48, timeline_end_frame=96))

    _edit_live(project.project_dir, land)
    counts = run_takes.join_new_takes(pinned, "s")

    assert counts["assets"] == 1
    assert [a.asset_id for a in pinned.assets].count("t1") == 1
    assert pinned.get_asset("t1").generation_params == {"prompt": "t1", "take_placement_policy": "authored_v1"}


@pytest.mark.parametrize("params", [
    {"source_path": "media/old.mp4", "source_frame_index": 12, "extraction_mode": "frame"},  # extracted frame
    {"prompt": "bridge", "editor_export": {"produced_by": {"tool": "sonder-editor"}}},  # Save Bridge output
    {"prompt": "video mode"},  # a Save Video in Video mode, or Save PNG
])
def test_generated_files_that_are_not_save_video_takes_stay_out(tmp_path, params):
    """Audit 2.2, finding 1: an extracted frame, a Bridge output or a Video-mode save
    placed on the scene after the cutoff is an edit, not a take."""
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)

    def place(live):
        live.assets.append(Asset(asset_id="gen", name="gen", asset_type="image", path="media/gen.png",
                                 generation_params=params))
        live.get_scene("s").clips.append(ClipReference(clip_id="c-gen", source_path="media/gen.png", track_index=1,
                                                       timeline_start_frame=48, timeline_end_frame=96))

    _edit_live(project_dir, place)
    assert run_takes.join_new_takes(pinned, "s")["clips"] == 0
    assert set(_clips(pinned)) == {"c-old"} and pinned.get_asset("gen") is None


def test_a_live_model_the_caller_holds_is_joined_without_reading_live(tmp_path, monkeypatch):
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)
    _edit_live(project_dir, _land_take)
    live = pm.load_project(project_dir)
    monkeypatch.setattr(run_takes, "load_project", lambda _dir: pytest.fail("read live again"))

    assert run_takes.join_new_takes(pinned, "s", live=live)["clips"] == 1


def test_a_failed_join_raises_its_own_error(tmp_path, monkeypatch):
    project_dir = _project(tmp_path)
    pinned = _pinned(project_dir)
    _edit_live(project_dir, _land_take)

    def busy(_dir):
        raise OSError("held by another process")

    monkeypatch.setattr(run_takes, "load_project", busy)
    with pytest.raises(run_takes.JoinReadError):
        run_takes.join_new_takes(pinned, "s")

