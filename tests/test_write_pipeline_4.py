"""Write pipeline Phase 4: scene edits that name a lane, guide or section by position
carry the id of what their author saw, and the server compares it where it resolves
the index.

Three kinds of test:

1. **Table-generated.** Every row of `REQUIRED_LANE_EVIDENCE` and `REQUIRED_IDENTITY`
   has a case: the operation with its evidence passes; without it the server answers
   400; with evidence taken from a snapshot BEFORE a competing change it answers 409.
   A table row without a case fails `test_every_required_row_has_a_case`.
2. **The pre-plan repros** (L1-L4 and the stale shrink), as two clients would send
   them, refused with nothing committed.
3. **Batch semantics**: evidence is compared at each operation's position in the
   batch, so a lane created earlier in the batch under its offered id passes; offered
   Reference ids name recipes; a confirmed set may shrink but never grow.
"""

import asyncio
import copy
import json

import pytest

import server.routes as routes
from server import scene_mutation_addressing as addressing
from server.timeline_state import (Asset, AudioTrack, ClipReference, GuideFrame, PromptSection,
                                   ReferenceEntity, ReferenceItem, ReferenceMember, Scene,
                                   TimelineProject)
from _lane_evidence import with_evidence
from test_phase43_routes import (DummyRequest, _load_route_module, _mutations_handler,
                                 _response_json)

SCENE_ID = "scene-1"
MEMBER = {"entity_id": "entity-1", "member_id": "member-a"}


# --------------------------------------------------------------------------
# Fixture
# --------------------------------------------------------------------------

def _scene() -> Scene:
    lanes = lambda family, n: [{"lane_id": f"{family}-lane-{i}"} for i in range(n)]
    scene = Scene.from_dict({
        "scene_id": SCENE_ID, "duration_frames": 600,
        "video_lane_count": 3, "video_lane_configs": lanes("video", 3),
        "audio_lane_count": 3, "audio_lane_configs": lanes("audio", 3),
        "motion_driver_lane_count": 2, "motion_driver_lane_configs": lanes("driver", 2),
        "reference_lane_count": 3, "reference_lane_configs": [{}, {}, {}],
        "reference_lane_recipes": [{"lane_id": f"reference-lane-{i}", "media_kind": "image"}
                                   for i in range(3)],
    })
    scene.clips = [
        ClipReference(clip_id="clip-1", source_path="media/v.mp4", timeline_start_frame=0,
                      timeline_end_frame=50, source_out_frame=50, total_source_frames=48,
                      track_index=1),
        ClipReference(clip_id="clip-2", source_path="media/v.mp4", timeline_start_frame=100,
                      timeline_end_frame=150, source_out_frame=50, total_source_frames=48,
                      track_index=2),
    ]
    scene.audio_tracks = [
        AudioTrack(track_id="audio-1", source_path="media/a.wav", timeline_start_frame=0,
                   timeline_end_frame=50, total_source_frames=50, lane_index=1),
        AudioTrack(track_id="audio-2", source_path="media/a.wav", timeline_start_frame=100,
                   timeline_end_frame=150, total_source_frames=50, lane_index=2),
    ]
    scene.reference_items = [
        ReferenceItem(reference_item_id="ref-1", lane_index=1, start_frame=0, end_frame=50,
                      members=[dict(MEMBER)]),
        ReferenceItem(reference_item_id="ref-2", lane_index=2, start_frame=0, end_frame=50,
                      members=[dict(MEMBER)]),
    ]
    scene.guide_frames = [GuideFrame(guide_id="g10", frame_index=10, asset_id="img"),
                          GuideFrame(guide_id="g20", frame_index=20, asset_id="img")]
    first, second = PromptSection(0, 50, "first"), PromptSection(50, 100, "second")
    first.prompt_id, second.prompt_id = "p0", "p1"
    scene.prompt_sections = [first, second]
    scene.identify_new_lanes()
    return scene


def _project(scene=None) -> TimelineProject:
    project = TimelineProject(project_id="project", scenes=[scene or _scene()])
    project.assets = [
        Asset(asset_id="video", asset_type="video", path="media/v.mp4", frame_count=48,
              duration_sec=2.0, has_audio=True),
        Asset(asset_id="audio", asset_type="audio", path="media/a.wav", duration_sec=5.0),
        Asset(asset_id="img", asset_type="image", path="media/i.png", frame_count=1),
    ]
    project.references = [ReferenceEntity(
        reference_id="entity-1", name="Subject",
        members=[ReferenceMember(member_id="member-a", asset_id="img")])]
    return project


@pytest.fixture(autouse=True)
def _no_ffmpeg(monkeypatch):
    """A dual drop extracts the video's audio; here it is a registered asset already."""
    def prepare(project, asset, *_args, **_kwargs):
        return routes.DerivedAudio(
            "reused", next(candidate for candidate in project.assets if candidate.asset_id == "audio"))
    monkeypatch.setattr(routes, "_prepare_video_audio_asset", prepare)


def _batch(project, *operations):
    return routes._apply_scene_mutation_batch(project, SCENE_ID, list(operations))


def _refused(project, *operations) -> routes.ProjectMutationRequestError:
    with pytest.raises(routes.ProjectMutationRequestError) as caught:
        _batch(project, *operations)
    return caught.value


def _scene_of(project) -> Scene:
    return project.get_scene(SCENE_ID)


# --------------------------------------------------------------------------
# 1. Table-generated
# --------------------------------------------------------------------------

def _replace_lane_id(family, index):
    """Another lane now sits at `index`: what a removal, a take's lane or another window
    leaves behind, reduced to the one thing the evidence compares."""
    def compete(scene):
        descriptor = routes.variable_descriptor(family)
        owners = getattr(scene, descriptor.recipe_attr or descriptor.configs_attr)
        owners[index].lane_id = f"{family}-replaced"
    return compete


def _replace_guide(frame):
    def compete(scene):
        next(g for g in scene.guide_frames if g.frame_index == frame).guide_id = "g-replaced"
    return compete


def _replace_section(index):
    def compete(scene):
        scene.prompt_sections[index].prompt_id = "p-replaced"
    return compete


def _add_clip_on_video_lane(index):
    def compete(scene):
        scene.clips.append(ClipReference(clip_id="clip-other", source_path="media/v.mp4",
                                         timeline_start_frame=400, timeline_end_frame=450,
                                         source_out_frame=50, total_source_frames=48,
                                         track_index=index))
    return compete


def _grow(family):
    def compete(scene):
        routes._set_scene_lane_count(scene, family, routes._scene_lane_count(scene, family) + 1)
        scene.identify_new_lanes()
    return compete


# (op_type, path of the evidence) -> (operation, competing change, 409 code)
CASES = {
    ("create_clip", "expected_lanes.track_index"): (
        {"type": "create_clip", "fields": {"asset_id": "video", "track_index": 1,
                                           "timeline_start_frame": 300}},
        _replace_lane_id("video", 1), "identity_mismatch"),
    ("create_clip", "expected_lanes.audio_lane_index"): (
        {"type": "create_clip", "fields": {"asset_id": "video", "track_index": 1,
                                           "audio_lane_index": 1, "dual_drop": True,
                                           "timeline_start_frame": 300}},
        _replace_lane_id("audio", 1), "identity_mismatch"),
    ("create_audio_track", "expected_lanes.lane_index"): (
        {"type": "create_audio_track", "fields": {"asset_id": "audio", "lane_index": 1,
                                                  "timeline_start_frame": 300}},
        _replace_lane_id("audio", 1), "identity_mismatch"),
    ("create_reference_item", "expected_lanes.lane_index"): (
        {"type": "create_reference_item", "expected": {"next_start_frame": -1},
         "fields": {"lane_index": 1, "start_frame": 300, "end_frame": -1, "members": [MEMBER]}},
        _replace_lane_id("reference", 1), "identity_mismatch"),
    ("update_clip", "expected_lanes.track_index"): (
        {"type": "update_clip", "clip_id": "clip-2", "fields": {"track_index": 1}},
        _replace_lane_id("video", 1), "identity_mismatch"),
    ("update_audio_track", "expected_lanes.lane_index"): (
        {"type": "update_audio_track", "track_id": "audio-2", "fields": {"lane_index": 1}},
        _replace_lane_id("audio", 1), "identity_mismatch"),
    ("update_reference_item", "expected_lanes.lane_index"): (
        {"type": "update_reference_item", "reference_item_id": "ref-2",
         "expected": {"lane_index": 2}, "fields": {"lane_index": 0}},
        _replace_lane_id("reference", 0), "identity_mismatch"),
    ("consolidate_items", "expected_lanes.target_lane"): (
        {"type": "consolidate_items", "lane_type": "video", "item_ids": ["clip-1", "clip-2"],
         "target_lane": 1},
        _replace_lane_id("video", 1), "identity_mismatch"),
    ("remove_lane", "expected_lanes.target_lane"): (
        {"type": "remove_lane", "lane_type": "video", "lane_index": 2,
         "item_policy": "move_items", "target_lane": 1},
        _replace_lane_id("video", 1), "identity_mismatch"),
    ("update_guide", "expected.guide_id"): (
        {"type": "update_guide", "frame_index": 10, "fields": {"muted": True}},
        _replace_guide(10), "identity_mismatch"),
    ("delete_guide", "expected.guide_id"): (
        {"type": "delete_guide", "frame_index": 10}, _replace_guide(10), "identity_mismatch"),
    ("move_guide", "expected.guide_id"): (
        {"type": "move_guide", "from_frame_index": 10, "to_frame_index": 30,
         "expected": {"replaces_guide_id": ""}},
        _replace_guide(10), "identity_mismatch"),
    ("swap_guides", "expected_a.guide_id"): (
        {"type": "swap_guides", "frame_index_a": 10, "frame_index_b": 20},
        _replace_guide(10), "identity_mismatch"),
    ("swap_guides", "expected_b.guide_id"): (
        {"type": "swap_guides", "frame_index_a": 10, "frame_index_b": 20},
        _replace_guide(20), "identity_mismatch"),
    ("update_prompt_section", "expected.prompt_id"): (
        {"type": "update_prompt_section", "index": 1, "fields": {"muted": True}},
        _replace_section(1), "identity_mismatch"),
    ("delete_prompt_section", "expected.prompt_id"): (
        {"type": "delete_prompt_section", "index": 1}, _replace_section(1), "identity_mismatch"),
    ("split_prompt_section", "expected.prompt_id"): (
        {"type": "split_prompt_section", "index": 1, "frame": 75},
        _replace_section(1), "identity_mismatch"),
    ("swap_prompt_sections", "expected_a.prompt_id"): (
        {"type": "swap_prompt_sections", "index_a": 0, "index_b": 1},
        _replace_section(0), "identity_mismatch"),
    ("swap_prompt_sections", "expected_b.prompt_id"): (
        {"type": "swap_prompt_sections", "index_a": 0, "index_b": 1},
        _replace_section(1), "identity_mismatch"),
    ("bulk_delete_items", "items[].expected.guide_id"): (
        {"type": "bulk_delete_items", "items": [{"type": "guide", "id": 10}]},
        _replace_guide(10), "identity_mismatch"),
    ("bulk_delete_items", "items[].expected.prompt_id"): (
        {"type": "bulk_delete_items", "items": [{"type": "prompt", "id": 1}]},
        _replace_section(1), "identity_mismatch"),
    ("create_link_group", "items[].expected.guide_id"): (
        {"type": "create_link_group", "items": [{"type": "clip", "id": "clip-1"},
                                                {"type": "guide", "id": 10}]},
        _replace_guide(10), "identity_mismatch"),
    ("create_link_group", "items[].expected.prompt_id"): (
        {"type": "create_link_group", "items": [{"type": "clip", "id": "clip-1"},
                                                {"type": "prompt", "id": 1}]},
        _replace_section(1), "identity_mismatch"),
    ("unlink_items", "items[].expected.guide_id"): (
        {"type": "unlink_items", "items": [{"type": "guide", "id": 10}]},
        _replace_guide(10), "identity_mismatch"),
    ("unlink_items", "items[].expected.prompt_id"): (
        {"type": "unlink_items", "items": [{"type": "prompt", "id": 1}]},
        _replace_section(1), "identity_mismatch"),
    ("remove_lane", "expected.lane_id"): (
        {"type": "remove_lane", "lane_type": "audio", "lane_index": 0,
         "item_policy": "require_empty"},
        _replace_lane_id("audio", 0), "identity_mismatch"),
    ("remove_lane", "expected.item_ids"): (
        {"type": "remove_lane", "lane_type": "video", "lane_index": 1,
         "item_policy": "delete_items"},
        _add_clip_on_video_lane(1), "confirmed_set_changed"),
    ("update_lane_config", "expected.lane_id"): (
        {"type": "update_lane_config", "lane_type": "video", "lane_index": 1,
         "fields": {"locked": True}},
        _replace_lane_id("video", 1), "identity_mismatch"),
    ("set_lane_count", "expected.lane_count"): (
        {"type": "set_lane_count", "lane_type": "video", "count": 4, "lane_ids": ["video-new-lane"]},
        _grow("video"), "identity_mismatch"),
}

# The 400 a missing piece of evidence gets.
MISSING_CODE = {"expected.item_ids": "confirmed_set_required"}
for _path in ("expected.guide_id", "expected_a.guide_id", "expected_b.guide_id",
              "expected.prompt_id", "expected_a.prompt_id", "expected_b.prompt_id",
              "items[].expected.guide_id", "items[].expected.prompt_id"):
    MISSING_CODE[_path] = "missing_expected_identity"


def _table_rows():
    rows = []
    for op_type, rules in addressing.REQUIRED_LANE_EVIDENCE.items():
        rows += [(op_type, f"expected_lanes.{rule.key}") for rule in rules]
    for op_type, rules in addressing.REQUIRED_IDENTITY.items():
        rows += [(op_type, f"{rule.bag}.{rule.key}") for rule in rules]
    return rows


def test_every_required_row_has_a_case():
    assert sorted(_table_rows()) == sorted(CASES)


def _without(op, path):
    op = copy.deepcopy(op)
    if path.startswith("items[]."):
        key = path.rsplit(".", 1)[1]
        for item in op["items"]:
            if isinstance(item.get("expected"), dict):
                item["expected"].pop(key, None)
        return op
    bag, key = path.split(".", 1)
    op.get(bag, {}).pop(key, None)
    return op


@pytest.mark.parametrize("case", sorted(CASES), ids=lambda case: f"{case[0]}:{case[1]}")
def test_with_its_evidence_the_operation_lands(case):
    operation, _, _ = CASES[case]
    project = _project()
    [ready] = with_evidence(_scene_of(project), [operation])
    assert addressing.missing_required_evidence(ready) == []
    _batch(project, ready)


@pytest.mark.parametrize("case", sorted(CASES), ids=lambda case: f"{case[0]}:{case[1]}")
def test_without_its_evidence_the_operation_is_refused_400(case):
    operation, _, _ = CASES[case]
    project = _project()
    [ready] = with_evidence(_scene_of(project), [operation])
    stripped = _without(ready, case[1])
    assert case[1] in addressing.missing_required_evidence(stripped)
    before = _scene_of(project).to_dict()
    error = _refused(project, stripped)
    assert error.status == 400
    assert error.code == MISSING_CODE.get(case[1], "evidence_required")
    assert _scene_of(project).to_dict() == before


@pytest.mark.parametrize("case", sorted(CASES), ids=lambda case: f"{case[0]}:{case[1]}")
def test_evidence_from_before_a_competing_change_is_refused_409(case):
    """Evidence read from a snapshot BEFORE the competing change, as a stale window has."""
    operation, compete, code = CASES[case]
    project = _project()
    snapshot = copy.deepcopy(_scene_of(project))
    [stale] = with_evidence(snapshot, [operation])
    compete(_scene_of(project))
    error = _refused(project, stale)
    assert (error.status, error.code) == (409, code)


@pytest.mark.parametrize("op_type", sorted(addressing.REQUIRED_LANE_EVIDENCE))
def test_lane_evidence_is_never_a_promotion(op_type):
    """Refusal-only: carrying the evidence never makes the operation replayable."""
    for (case_type, _), (operation, _, _) in CASES.items():
        if case_type != op_type:
            continue
        [ready] = with_evidence(_scene_of(_project()), [operation])
        assert addressing.scene_mutation_retry_evidence(ready)["retryable"] is False


def test_a_role_only_update_clip_is_positional_and_needs_evidence():
    operation = {"type": "update_clip", "clip_id": "clip-1", "fields": {"role": "motion_driver"}}
    assert addressing.scene_mutation_retry_evidence(operation)["retryable"] is False
    assert addressing.missing_required_evidence(operation) == ["expected_lanes.track_index"]
    project = _project()
    [ready] = with_evidence(_scene_of(project), [operation])
    assert ready["expected_lanes"]["track_index"] == "driver-lane-1"
    _batch(project, ready)


def test_a_lane_count_in_scene_fields_is_refused():
    error = _refused(_project(), {"type": "update_scene_fields", "fields": {"video_lane_count": 5}})
    assert (error.status, error.code) == (400, "evidence_required")


def test_update_lane_configs_is_gone():
    error = _refused(_project(), {"type": "update_lane_configs", "fields": {}})
    assert error.code == "unsupported_project_mutation"
    assert "update_lane_configs" not in addressing.SCENE_MUTATION_ADDRESSING


# --------------------------------------------------------------------------
# 2. The pre-plan repros, as two windows send them
# --------------------------------------------------------------------------

def test_l1_a_drop_on_a_lane_another_window_removed_is_refused():
    project = _project()
    a_saw = copy.deepcopy(_scene_of(project))
    [b] = with_evidence(_scene_of(project), [{"type": "remove_lane", "lane_type": "video",
                                               "lane_index": 1, "item_policy": "delete_items"}])
    _batch(project, b)
    after_b = _scene_of(project).to_dict()
    [a] = with_evidence(a_saw, [{"type": "create_clip", "fields": {
        "asset_id": "video", "track_index": 1, "timeline_start_frame": 300}}])
    assert (_refused(project, a).status, _refused(project, a).code) == (409, "identity_mismatch")
    assert _scene_of(project).to_dict() == after_b


def test_l2_two_windows_adding_a_lane_and_dropping_on_it():
    project = _project()
    a_saw = copy.deepcopy(_scene_of(project))
    drop = lambda lane_id: [
        {"type": "set_lane_count", "lane_type": "video", "count": 4, "lane_ids": [lane_id]},
        {"type": "create_clip", "fields": {"asset_id": "video", "track_index": 3,
                                           "timeline_start_frame": 300}}]
    _batch(project, *with_evidence(_scene_of(project), drop("lane-from-window-b")))
    after_b = _scene_of(project).to_dict()
    error = _refused(project, *with_evidence(a_saw, drop("lane-from-window-a")))
    assert (error.status, error.code) == (409, "identity_mismatch")
    assert _scene_of(project).to_dict() == after_b
    assert [c.lane_id for c in _scene_of(project).video_lane_configs][-1] == "lane-from-window-b"


def test_l3_delete_lane_and_items_after_another_window_added_an_item():
    project = _project()
    a_saw = copy.deepcopy(_scene_of(project))
    _batch(project, *with_evidence(_scene_of(project), [{"type": "create_clip", "fields": {
        "asset_id": "video", "track_index": 2, "timeline_start_frame": 300}}]))
    after_b = _scene_of(project).to_dict()
    [a] = with_evidence(a_saw, [{"type": "remove_lane", "lane_type": "video", "lane_index": 2,
                                  "item_policy": "delete_items"}])
    assert a["expected"]["item_ids"] == ["clip-2"]
    error = _refused(project, a)
    assert (error.status, error.code) == (409, "confirmed_set_changed")
    assert len(error.details["item_ids"]) == 2
    assert _scene_of(project).to_dict() == after_b


def test_l4_a_drag_to_a_lane_another_window_removed_is_refused():
    project = _project()
    a_saw = copy.deepcopy(_scene_of(project))
    _batch(project, *with_evidence(_scene_of(project), [
        {"type": "remove_lane", "lane_type": "video", "lane_index": 0, "item_policy": "require_empty"}]))
    after_b = _scene_of(project).to_dict()
    [a] = with_evidence(a_saw, [{"type": "update_clip", "clip_id": "clip-2",
                                  "fields": {"track_index": 1}}])
    error = _refused(project, a)
    assert (error.status, error.code) == (409, "identity_mismatch")
    assert _scene_of(project).to_dict() == after_b


def test_a_stale_add_lane_cannot_pop_another_windows_lane():
    """3 -> 4 authored against a family another window took to 5 used to pop lane 5."""
    project = _project()
    a_saw = copy.deepcopy(_scene_of(project))
    _batch(project, *with_evidence(_scene_of(project), [
        {"type": "set_lane_count", "lane_type": "video", "count": 5, "lane_ids": ["window-b-lane-4", "window-b-lane-5"]}]))
    error = _refused(project, *with_evidence(a_saw, [
        {"type": "set_lane_count", "lane_type": "video", "count": 4, "lane_ids": ["window-a-lane-4"]}]))
    assert (error.status, error.code) == (409, "identity_mismatch")
    assert [c.lane_id for c in _scene_of(project).video_lane_configs][3:] == ["window-b-lane-4", "window-b-lane-5"]


# --------------------------------------------------------------------------
# 3. Batch semantics
# --------------------------------------------------------------------------

def test_a_lane_created_earlier_in_the_batch_under_its_offered_id_passes():
    project = _project()
    _, payload = _batch(project,
        {"type": "set_lane_count", "lane_type": "video", "count": 4, "lane_ids": ["new-video-lane"],
         "expected": {"lane_count": 3}},
        {"type": "create_clip", "expected_lanes": {"track_index": "new-video-lane"},
         "fields": {"asset_id": "video", "track_index": 3, "timeline_start_frame": 0}})
    assert payload["scene"]["video_lane_configs"][3]["lane_id"] == "new-video-lane"


def test_a_lane_removed_earlier_in_the_batch_fails_the_later_evidence():
    project = _project()
    error = _refused(project,
        {"type": "remove_lane", "lane_type": "video", "lane_index": 0, "item_policy": "require_empty",
         "expected": {"lane_count": 3, "lane_id": "video-lane-0",
                      "config": {"name": "", "color": "", "locked": False, "hidden": False}}},
        {"type": "create_clip", "expected_lanes": {"track_index": "video-lane-1"},
         "fields": {"asset_id": "video", "track_index": 1, "timeline_start_frame": 300}})
    assert (error.status, error.code) == (409, "identity_mismatch")


def test_a_new_reference_lane_is_named_by_the_editor_on_its_recipe_only():
    project = _project()
    _, payload = _batch(project,
        {"type": "set_lane_count", "lane_type": "reference", "count": 4,
         "lane_ids": ["editor-reference-lane"], "expected": {"lane_count": 3}},
        {"type": "create_reference_item", "expected": {"next_start_frame": -1},
         "expected_lanes": {"lane_index": "editor-reference-lane"},
         "fields": {"lane_index": 3, "start_frame": 0, "end_frame": -1, "members": [MEMBER]}})
    scene = payload["scene"]
    assert scene["reference_lane_recipes"][3]["lane_id"] == "editor-reference-lane"
    assert all("lane_id" not in config or not config["lane_id"]
               for config in scene["reference_lane_configs"])


@pytest.mark.parametrize("where", ["this scene", "another scene", "stored raw recipe"])
def test_an_offered_reference_id_already_taken_is_refused(where):
    scene = _scene()
    taken = "taken-reference-lane"
    other = Scene.from_dict({"scene_id": "other", "reference_lane_count": 1,
                             "reference_lane_recipes": [{"lane_id": taken}]})
    if where == "this scene":
        scene.reference_lane_recipes[0].lane_id = taken
    elif where == "stored raw recipe":
        scene._raw_data = {"reference_lane_recipes": [{"lane_id": taken, "future": 1}]}
    project = TimelineProject(project_id="p", scenes=[scene] + ([other] if where == "another scene" else []))
    error = _refused(project, {"type": "set_lane_count", "lane_type": "reference", "count": 4,
                               "lane_ids": [taken], "expected": {"lane_count": 3}})
    assert (error.status, error.code) == (409, "id_conflict")


def test_a_media_lane_offered_a_taken_id_is_reminted_and_then_fails_evidence_loudly():
    """Stated, not changed (plan refinement 4): a media lane keeps today's re-mint of a
    repeated id at the batch end, so the drop lands, and the next gesture that names the
    painted id is refused rather than acting on another lane."""
    project = _project()
    _, payload = _batch(project,
        {"type": "set_lane_count", "lane_type": "video", "count": 4, "lane_ids": ["video-lane-0"],
         "expected": {"lane_count": 3}},
        {"type": "create_clip", "expected_lanes": {"track_index": "video-lane-0"},
         "fields": {"asset_id": "video", "track_index": 3, "timeline_start_frame": 0}})
    reminted = payload["scene"]["video_lane_configs"][3]["lane_id"]
    assert reminted and reminted != "video-lane-0"
    error = _refused(project, {"type": "update_lane_config", "lane_type": "video", "lane_index": 3,
                               "expected": {"lane_id": "video-lane-0"}, "fields": {"locked": True}})
    assert (error.status, error.code) == (409, "identity_mismatch")


def test_a_confirmed_set_may_shrink_but_not_grow():
    project = _project()
    _batch(project, *with_evidence(_scene_of(project), [{"type": "remove_lane", "lane_type": "video",
        "lane_index": 2, "item_policy": "delete_items",
        "expected": {"item_ids": ["clip-2", "clip-gone-already"]}}]))
    assert [c.clip_id for c in _scene_of(project).clips] == ["clip-1"]


def test_move_items_must_name_its_target():
    project = _project()
    [ready] = with_evidence(_scene_of(project), [{"type": "remove_lane", "lane_type": "video",
                                                   "lane_index": 2, "item_policy": "move_items"}])
    ready.pop("target_lane")
    error = _refused(project, ready)
    assert (error.status, error.code) == (400, "evidence_required")


def test_a_failure_on_operation_two_commits_nothing(tmp_path, monkeypatch):
    route_module = _load_route_module(monkeypatch)
    project = _project()
    saves = []
    monkeypatch.setattr(route_module, "_prepare_video_audio_asset",
                        lambda project, asset, *_a, **_k: route_module.DerivedAudio(
                            "reused", project.assets[1]))
    monkeypatch.setattr(route_module, "_load_project_from_request",
                        lambda request, **_k: copy.deepcopy(project))
    monkeypatch.setattr(route_module, "save_project", lambda *a, **k: saves.append(a))
    snapshot = copy.deepcopy(_scene_of(project))
    _replace_lane_id("video", 1)(_scene_of(project))
    operations = with_evidence(snapshot, [
        {"type": "update_guide", "frame_index": 10, "fields": {"muted": True}},
        {"type": "create_clip", "fields": {"asset_id": "video", "track_index": 1,
                                           "timeline_start_frame": 300}}])
    response = asyncio.run(_mutations_handler(route_module)(DummyRequest(
        match_info={"project_id": "project", "scene_id": SCENE_ID},
        body={"operations": operations}, method="POST")))
    assert response.status == 409
    body = _response_json(response)
    assert body["code"] == "identity_mismatch"
    assert "scene" not in body
    assert saves == []
    assert not next(g for g in _scene_of(project).guide_frames if g.frame_index == 10).muted


def test_an_older_page_is_told_to_reload(monkeypatch):
    route_module = _load_route_module(monkeypatch)
    project = _project()
    monkeypatch.setattr(route_module, "_load_project_from_request",
                        lambda request, **_k: project)
    monkeypatch.setattr(route_module, "save_project", lambda *a, **k: None)
    response = asyncio.run(_mutations_handler(route_module)(DummyRequest(
        match_info={"project_id": "project", "scene_id": SCENE_ID}, method="POST",
        body={"operations": [{"type": "create_clip", "fields": {
            "asset_id": "video", "track_index": 1, "timeline_start_frame": 300}}]})))
    assert response.status == 400
    body = _response_json(response)
    assert body["code"] == "evidence_required"
    assert "Reload the editor" in body["error"]


@pytest.mark.parametrize("op", [
    {"type": "update_clip", "clip_id": "clip-1", "apply_linked": True,
     "fields": {"timeline_start_frame": "abc"}},
    {"type": "update_clip", "clip_id": "clip-1", "apply_linked": True,
     "fields": {"timeline_end_frame": [1]}},
])
def test_a_linked_update_with_a_malformed_frame_is_a_400_not_a_500(op):
    """Audit #4 (2026-11-30): `_apply_linked_bounds_update` used bare `int()`."""
    error = _refused(_project(), op)
    assert error.status == 400


def test_a_malformed_prompt_swap_frame_is_a_400_not_a_500():
    project = _project()
    scene = _scene_of(project)
    a, b = scene.prompt_sections[0], scene.prompt_sections[1]
    error = _refused(project, {
        "type": "swap_prompt_sections", "index_a": 0, "index_b": 1,
        "expected_a": {"prompt_id": a.prompt_id, "start_frame": a.start_frame, "end_frame": a.end_frame},
        "expected_b": {"prompt_id": b.prompt_id, "start_frame": b.start_frame, "end_frame": b.end_frame},
        "fields_a": {"start_frame": "abc"}, "fields_b": {}})
    assert error.status == 400
