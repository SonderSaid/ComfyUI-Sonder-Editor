"""Rollback Phase 2, server side: edits name what their author saw.

The editor mints the id of every row it creates and paints under that id; the
server adopts it or refuses it, and never re-mints one it was given
(`routes._client_id`). These tests pin that contract per create kind, the
deterministic load mint that gives every stored guide and prompt section an id,
and the narrowed evidence of a prompt save that does not move its range.

The client side of the same phase (selection by `prompt_id`, the linked flag,
the drop paint) is pinned in `test_write_pipeline_part2_2_js.py`.
"""

import asyncio
import copy
import json

import pytest

import server.routes as routes
from _lane_evidence import with_evidence
from server.timeline_state import Scene, TimelineProject
from test_phase43_routes import (DummyRequest, _load_route_module, _mutations_handler,
                                 _response_json)
from test_write_pipeline_4 import SCENE_ID, MEMBER, _project, _scene

BAD_IDS = (12345, "no", "Not Lower Case", "x" * 65, "draft:abcd")


def _loaded(project=None) -> TimelineProject:
    """A project as a request loads it: every scene carries its raw data."""
    project = project or _project()
    scene = project.get_scene(SCENE_ID)
    for guide in scene.guide_frames:
        guide.guide_id = f"guide-{guide.frame_index}"
    for index, section in enumerate(scene.prompt_sections):
        section.prompt_id = f"prompt-{index}"
    scene.linked_item_groups = [{"group_id": "group-1", "items": [
        {"type": "clip", "id": "clip-2"}, {"type": "audio", "id": "audio-2"}]}]
    other = Scene.from_dict({"scene_id": "scene-2", "duration_frames": 100})
    other.clips = [copy.deepcopy(scene.clips[0])]
    other.clips[0].clip_id = "clip-elsewhere"
    project.scenes.append(other)
    return TimelineProject.from_dict(json.loads(json.dumps(project.to_dict())))


def _scene_of(project) -> Scene:
    return project.get_scene(SCENE_ID)


def _batch(project, *operations):
    _changed, payload = routes._apply_scene_mutation_batch(
        project, SCENE_ID, with_evidence(_scene_of(project), list(operations)))
    return payload["results"]


def _refusal(project, *operations):
    with pytest.raises(routes.ProjectMutationRequestError) as caught:
        _batch(project, *operations)
    return caught.value.status, caught.value.code


@pytest.fixture(autouse=True)
def _extraction(monkeypatch):
    """The dual drop's audio extraction, stubbed. `reached` records a call, so a
    refusal on an id can be shown to happen before any extraction work."""
    reached = []

    def prepare(project, asset, *_args, **_kwargs):
        reached.append(asset.asset_id)
        return routes.DerivedAudio(
            "reused", next(candidate for candidate in project.assets if candidate.asset_id == "audio"))
    monkeypatch.setattr(routes, "_prepare_video_audio_asset", prepare)
    return reached


def _clip(**fields):
    return {"type": "create_clip", "fields": {"asset_id": "video", "track_index": 1,
                                              "timeline_start_frame": 300, **fields}}


def _dual(**fields):
    return _clip(audio_lane_index=1, dual_drop=True, **fields)


def _audio(**fields):
    return {"type": "create_audio_track", "fields": {"asset_id": "audio", "lane_index": 1,
                                                     "timeline_start_frame": 300, **fields}}


def _guide(**fields):
    return {"type": "create_guide", "fields": {"asset_id": "img", "frame_index": 333, **fields},
            "expected": {"replaces_guide_id": ""}}


def _section(**fields):
    return {"type": "create_prompt_section", "fields": {"start_frame": 200, "end_frame": 260,
                                                        "prompt": "new", **fields}}


def _reference(**fields):
    return {"type": "create_reference_item", "expected": {"next_start_frame": -1},
            "fields": {"lane_index": 0, "start_frame": 300, "end_frame": -1,
                       "members": [dict(MEMBER)], **fields}}


def _clip_ids(project):
    return {clip.clip_id for clip in _scene_of(project).clips}


def _track_ids(project):
    return {track.track_id for track in _scene_of(project).audio_tracks}


# kind -> (operation builder, id field, an id this scene holds, where the new id lands,
#          what the result names it as)
KINDS = {
    "create_clip.clip_id": (_clip, "clip_id", "clip-2", _clip_ids, "clip_id"),
    "create_clip.clip_id (another scene)": (_clip, "clip_id", "clip-elsewhere", _clip_ids, "clip_id"),
    "create_clip.audio_track_id": (_dual, "audio_track_id", "audio-1", _track_ids, None),
    "create_clip.audio_track_id (a clip's id)": (_dual, "audio_track_id", "clip-1", _track_ids, None),
    "create_clip.link_group_id": (
        _dual, "link_group_id", "group-1",
        lambda project: {group["group_id"] for group in _scene_of(project).linked_item_groups},
        "group_id"),
    "create_audio_track.track_id": (_audio, "track_id", "audio-2", _track_ids, "track_id"),
    "create_guide.guide_id": (
        _guide, "guide_id", "guide-10",
        lambda project: {guide.guide_id for guide in _scene_of(project).guide_frames}, "guide_id"),
    "create_prompt_section.prompt_id": (
        _section, "prompt_id", "prompt-0",
        lambda project: {section.prompt_id for section in _scene_of(project).prompt_sections},
        "prompt_id"),
    "create_reference_item.reference_item_id": (
        _reference, "reference_item_id", "ref-1",
        lambda project: {item.reference_item_id for item in _scene_of(project).reference_items},
        None),
}


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_an_absent_id_is_minted(kind):
    build, _field, _taken, landed, _named = KINDS[kind]
    project = _loaded()
    before = landed(project)
    _batch(project, build())
    assert len(landed(project) - before) == 1


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_free_id_is_adopted_and_the_result_names_it(kind):
    build, field, _taken, landed, named = KINDS[kind]
    project = _loaded()
    results = _batch(project, build(**{field: "fresh-id-1"}))
    assert "fresh-id-1" in landed(project)
    if named:
        assert results[-1][named] == "fresh-id-1"


@pytest.mark.parametrize("bad", BAD_IDS, ids=repr)
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_an_unusable_id_is_refused_400_and_nothing_lands(kind, bad, _extraction):
    build, field, _taken, landed, _named = KINDS[kind]
    project = _loaded()
    before = landed(project)
    assert _refusal(project, build(**{field: bad})) == (400, "invalid_id")
    assert landed(project) == before
    assert _extraction == []


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_taken_id_is_refused_409_before_any_extraction(kind, _extraction):
    build, field, taken, landed, _named = KINDS[kind]
    project = _loaded()
    before = landed(project)
    assert _refusal(project, build(**{field: taken})) == (409, "id_conflict")
    assert landed(project) == before
    assert _extraction == [], "the id is checked before the audio is extracted"


def test_a_clip_id_retired_earlier_in_the_batch_is_still_taken():
    """Clip and track ids are project-wide and include the ids the scene was
    loaded with: an Undo can bring a deleted row back under its own id, so the
    id of a row an earlier operation of the batch removed is not free. (The
    removal is applied directly; the batch sees the scene it would leave.)"""
    project = _loaded()
    scene = _scene_of(project)
    scene.clips = [clip for clip in scene.clips if clip.clip_id != "clip-1"]
    assert _refusal(project, _clip(clip_id="clip-1")) == (409, "id_conflict")


def test_a_guide_id_retired_earlier_in_the_batch_is_still_taken():
    project = _loaded()
    delete = {"type": "delete_guide", "frame_index": 10,
              "expected": {"guide_id": "guide-10", "frame_index": 10, "asset_id": "img"}}
    assert _refusal(project, delete, _guide(guide_id="guide-10")) == (409, "id_conflict")


def test_a_duplicate_prompt_id_in_one_batch_is_refused():
    project = _loaded()
    assert _refusal(project, _section(prompt_id="twin-id"),
                    _section(prompt_id="twin-id", start_frame=270, end_frame=290)) == (
        409, "id_conflict")


def test_a_dual_drop_adopts_all_three_ids_and_names_them():
    project = _loaded()
    results = _batch(project, _dual(clip_id="clip-new1", audio_track_id="audio-new1",
                                    link_group_id="group-new1"))
    result = results[-1]
    assert (result["clip_id"], result["audio_track"]["track_id"], result["group_id"]) == (
        "clip-new1", "audio-new1", "group-new1")
    group = next(g for g in _scene_of(project).linked_item_groups if g["group_id"] == "group-new1")
    assert {(item["type"], item["id"]) for item in group["items"]} == {
        ("clip", "clip-new1"), ("audio", "audio-new1")}


def test_a_dual_drop_group_id_refusal_is_not_swallowed_by_the_extraction_fallback():
    """The extraction failure path turns a dual drop into a video-only drop; a
    refused group id must not be mistaken for that failure."""
    project = _loaded()
    assert _refusal(project, _dual(link_group_id="group-1")) == (409, "id_conflict")
    assert _clip_ids(project) == {"clip-1", "clip-2"}


def test_a_dual_drop_without_linking_ignores_the_group_id_and_links_nothing():
    project = _loaded()
    results = _batch(project, _dual(clip_id="clip-new2", audio_track_id="audio-new2",
                                    link_group_id="group-1", link_video_audio=False))
    assert results[-1]["group_id"] == ""
    assert [g["group_id"] for g in _scene_of(project).linked_item_groups] == ["group-1"]


def test_a_create_refused_on_its_id_writes_no_file(monkeypatch):
    route_module = _load_route_module(monkeypatch)
    project = _loaded()
    saves = []
    monkeypatch.setattr(route_module, "_prepare_video_audio_asset",
                        lambda project, asset, *_a, **_k: route_module.DerivedAudio(
                            "reused", project.assets[1]))
    monkeypatch.setattr(route_module, "_load_project_from_request",
                        lambda request, **_k: copy.deepcopy(project))
    monkeypatch.setattr(route_module, "save_project", lambda *a, **k: saves.append(a))
    operations = with_evidence(_scene_of(project), [_dual(clip_id="clip-2")])
    response = asyncio.run(_mutations_handler(route_module)(DummyRequest(
        match_info={"project_id": "project", "scene_id": SCENE_ID},
        body={"operations": operations}, method="POST")))
    assert response.status == 409
    assert _response_json(response)["code"] == "id_conflict"
    assert saves == []


def _move(project, guide_id):
    return {"type": "move_guide", "from_frame_index": 10, "to_frame_index": 12,
            "expected": {"guide_id": _scene_of(project).guide_frames[0].guide_id,
                         "frame_index": 10, "asset_id": "img", "replaces_guide_id": ""},
            "guide_id": guide_id, "asset_id": "img"}


def test_move_guide_keeps_its_own_id_even_one_the_pattern_refuses():
    """A guide loaded with a short id ("g10") can still be moved: the editor
    sends the guide's own id, which is accepted as is."""
    project = _loaded()
    _scene_of(project).guide_frames[0].guide_id = "g10"
    _batch(project, _move(project, "g10"))
    moved = next(g for g in _scene_of(project).guide_frames if g.frame_index == 12)
    assert moved.guide_id == "g10"


def test_move_guide_to_another_guide_s_id_is_refused():
    project = _loaded()
    assert _refusal(project, _move(project, "guide-20")) == (409, "id_conflict")


def test_replace_prompt_sections_mints_a_blank_id():
    project = _loaded()
    sections = [s.to_dict() for s in _scene_of(project).prompt_sections]
    sections.append({"prompt_id": "", "start_frame": 200, "end_frame": 260, "prompt": "added"})
    structure = [{"prompt_id": s.prompt_id, "start_frame": s.start_frame,
                  "end_frame": s.end_frame} for s in _scene_of(project).prompt_sections]
    routes._apply_scene_mutation_batch(project, SCENE_ID, [{
        "type": "replace_prompt_sections", "sections": sections,
        "expected": {"sections": structure}}])
    added = next(s for s in _scene_of(project).prompt_sections if s.start_frame == 200)
    assert added.prompt_id


# --------------------------------------------------------------------------
# Deterministic load mint
# --------------------------------------------------------------------------

def _stored_scene(guides, sections):
    return {"scene_id": "mint-scene", "duration_frames": 100,
            "guide_frames": guides, "prompt_sections": sections}


def test_a_stored_guide_or_section_without_an_id_gets_the_same_id_on_every_load():
    raw = _stored_scene(
        [{"frame_index": 5, "asset_id": "img"}, {"frame_index": 9, "asset_id": "img", "guide_id": ""}],
        [{"start_frame": 0, "end_frame": 50, "prompt": "a"},
         {"start_frame": 50, "end_frame": 100, "prompt": "b", "prompt_id": ""}])
    first = Scene.from_dict(copy.deepcopy(raw))
    second = Scene.from_dict(copy.deepcopy(raw))
    ids = lambda scene: ([g.guide_id for g in scene.guide_frames],
                         [s.prompt_id for s in scene.prompt_sections])
    assert ids(first) == ids(second)
    guide_ids, prompt_ids = ids(first)
    assert all(guide_ids) and len(set(guide_ids)) == 2
    assert all(prompt_ids) and len(set(prompt_ids)) == 2


def test_the_first_holder_of_a_duplicated_id_keeps_it():
    raw = _stored_scene(
        [{"frame_index": 5, "asset_id": "img", "guide_id": "dup-guide"},
         {"frame_index": 9, "asset_id": "img", "guide_id": "dup-guide"}],
        [{"start_frame": 0, "end_frame": 50, "prompt": "a", "prompt_id": "dup-prompt"},
         {"start_frame": 50, "end_frame": 100, "prompt": "b", "prompt_id": "dup-prompt"}])
    scene = Scene.from_dict(copy.deepcopy(raw))
    again = Scene.from_dict(copy.deepcopy(raw))
    assert scene.guide_frames[0].guide_id == "dup-guide"
    assert scene.guide_frames[1].guide_id not in {"dup-guide", ""}
    assert scene.prompt_sections[0].prompt_id == "dup-prompt"
    assert scene.prompt_sections[1].prompt_id not in {"dup-prompt", ""}
    assert [g.guide_id for g in again.guide_frames] == [g.guide_id for g in scene.guide_frames]


def test_a_loaded_id_never_collides_with_an_authored_one():
    """The deterministic id for index i is chosen against every authored id, so a
    stored section authored with what would be the minted id keeps it."""
    blank = Scene.from_dict(copy.deepcopy(_stored_scene([], [
        {"start_frame": 0, "end_frame": 50, "prompt": "a"}])))
    minted = blank.prompt_sections[0].prompt_id
    scene = Scene.from_dict(copy.deepcopy(_stored_scene([], [
        {"start_frame": 0, "end_frame": 50, "prompt": "a"},
        {"start_frame": 50, "end_frame": 100, "prompt": "b", "prompt_id": minted}])))
    assert scene.prompt_sections[1].prompt_id == minted
    assert scene.prompt_sections[0].prompt_id not in {minted, ""}


# --------------------------------------------------------------------------
# Prompt saves that do not move the range
# --------------------------------------------------------------------------

def _retimed(project):
    """Another writer moved section 0's end."""
    _batch(project, {"type": "update_prompt_section", "index": 0,
                     "expected": {"prompt_id": "prompt-0"}, "fields": {"end_frame": 44}})
    return project


def test_an_identity_only_mute_lands_after_another_writer_s_range_change():
    project = _retimed(_loaded())
    _batch(project, {"type": "update_prompt_section", "index": 0,
                     "expected": {"prompt_id": "prompt-0"}, "fields": {"muted": True}})
    assert _scene_of(project).prompt_sections[0].muted is True


def test_a_text_save_without_range_evidence_lands_after_a_range_change():
    project = _loaded()
    before = _scene_of(project).prompt_sections[0].prompt
    _retimed(project)
    _batch(project, {"type": "update_prompt_section", "index": 0,
                     "expected": {"prompt_id": "prompt-0", "prompt": before},
                     "fields": {"prompt": "rewritten"}})
    assert _scene_of(project).prompt_sections[0].prompt == "rewritten"


def test_a_range_commit_from_the_old_range_is_refused():
    project = _retimed(_loaded())
    status, _code = _refusal(project, {
        "type": "update_prompt_section", "index": 0,
        "expected": {"prompt_id": "prompt-0", "start_frame": 0, "end_frame": 50},
        "fields": {"end_frame": 40}})
    assert status == 409
    assert _scene_of(project).prompt_sections[0].end_frame == 44


# --------------------------------------------------------------------------
# The restoring drops (`restore_take`) take the same ids (audit #5)
# --------------------------------------------------------------------------

from test_take_restoration import (  # noqa: E402
    _evidenced_batch, _expected, _geometry, take_project)  # noqa: F401  (fixture)


def _restore_ops(project, scene, **ids):
    asset = project.get_asset("v1")
    geometry = _geometry([17, 30, 40, 20, 33])
    return [
        {"type": "set_lane_count", "lane_type": "video", "count": scene.video_lane_count + 1},
        {"type": "set_lane_count", "lane_type": "audio", "count": scene.audio_lane_count + 1},
        {"type": "create_clip", "fields": {
            "asset_id": "v1", "timeline_start_frame": 20, "track_index": scene.video_lane_count,
            "audio_lane_index": scene.audio_lane_count, "dual_drop": True,
            "link_video_audio": True, "restore_take": True, **ids},
         "expected": _expected(project, scene, asset, geometry)},
    ]


def test_a_restoring_dual_drop_adopts_its_three_ids(take_project):
    project, _calls = take_project
    scene = project.get_scene("s1")
    _committed, payload = _evidenced_batch(project, "s1", _restore_ops(
        project, scene, clip_id="clip-restored", audio_track_id="audio-restored",
        link_group_id="group-restored"))
    result = payload["results"][-1]
    assert result["clip_id"] == "clip-restored" and result["group_id"] == "group-restored"
    assert [c.clip_id for c in scene.clips] == ["clip-restored"]
    assert [t.track_id for t in scene.audio_tracks] == ["audio-restored"]


def test_a_restoring_drop_with_a_taken_id_is_refused_before_extraction(take_project):
    project, calls = take_project
    scene = project.get_scene("s1")
    _evidenced_batch(project, "s1", _restore_ops(project, scene, clip_id="clip-first"))
    extracted = calls["extract"]
    with pytest.raises(routes.ProjectMutationRequestError) as caught:
        _evidenced_batch(project, "s1", _restore_ops(project, scene, clip_id="clip-first"))
    assert (caught.value.status, caught.value.code) == (409, "id_conflict")
    assert calls["extract"] == extracted


def test_a_restoring_audio_drop_with_a_taken_track_id_is_refused(take_project):
    project, _calls = take_project
    scene = project.get_scene("s2")
    _evidenced_batch(project, "s1", _restore_ops(project, project.get_scene("s1"),
                                                 audio_track_id="audio-taken"))
    op = {"type": "create_audio_track",
          "fields": {"asset_id": "a1", "timeline_start_frame": 64, "lane_index": 0,
                     "restore_take": True, "track_id": "audio-taken"},
          "expected": _expected(project, scene, project.get_asset("a1"),
                                _geometry([21, 38, 50, 64, 81]))}
    with pytest.raises(routes.ProjectMutationRequestError) as caught:
        _evidenced_batch(project, "s2", [op])
    assert (caught.value.status, caught.value.code) == (409, "id_conflict")


def test_a_lane_delete_confirming_a_minted_id_is_refused_when_the_drop_landed_under_another():
    """An older backend re-mints a dropped clip. A lane delete-with-items the
    author queued behind the drop confirmed the painted (minted) id, which the
    lane never holds: the clip that landed is one the author never confirmed,
    so the delete is refused rather than deleting it unseen (plan §4)."""
    project = _loaded()
    seen = copy.deepcopy(_scene_of(project))
    seen.clips.append(copy.deepcopy(seen.clips[0]))
    seen.clips[-1].clip_id = "clip-minted"
    seen.clips[-1].track_index = 1
    [delete] = with_evidence(seen, [{"type": "remove_lane", "lane_type": "video", "lane_index": 1,
                                     "item_policy": "delete_items"}])
    assert "clip-minted" in delete["expected"]["item_ids"]
    landed = _batch(project, _clip(track_index=1))[0]["clip_id"]
    assert landed != "clip-minted"
    before = _scene_of(project).to_dict()
    with pytest.raises(routes.ProjectMutationRequestError) as caught:
        routes._apply_scene_mutation_batch(project, SCENE_ID, [delete])
    assert (caught.value.status, caught.value.code) == (409, "confirmed_set_changed")
    assert _scene_of(project).to_dict() == before
