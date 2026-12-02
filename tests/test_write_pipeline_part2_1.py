"""Rollback Phase 1, server side: what an `update_reference_item` can rewrite.

The editor sends some staged-item writes UNPAINTED (the local mirror declines to
predict the route's answer). Such a write used to make every field of the row
"unknown" until it settled; since Rollback Phase 1 only the fields it names are,
plus `members` when it names `members` or `lane_index`
(`editor_widget.js`, `_writeReferenceItemFromPanelWithinGesture`). That narrowing is
safe only while the route rewrites nothing else, which these tests pin: each field
named alone leaves every other `ReferenceItem.to_dict` key as stored, and a members
or lane write may change `members` and nothing more.
"""

import json

import pytest

from _lane_evidence import with_evidence
from server import routes
from server.timeline_state import (
    Asset,
    LaneConfig,
    ReferenceEntity,
    ReferenceItem,
    ReferenceLaneRecipe,
    ReferenceMember,
    Scene,
    TimelineProject,
)


def _project():
    assets = [Asset(asset_id=f"asset-{key}", name=key, asset_type="image",
                    path=f"media/{key}.png") for key in ("a", "b")]
    entity = ReferenceEntity(reference_id="entity-1", name="Subject", members=[
        ReferenceMember(member_id=f"member-{key}", asset_id=f"asset-{key}") for key in ("a", "b")])
    recipes = [
        ReferenceLaneRecipe(lane_id=f"lane-image-{index}", media_kind="image", recipe={
            "soft": {"physical_population": "pictures", "role_fields": ["role", "visual_intent"]}})
        for index in range(2)]
    rows = [{"reference_item_id": "item-1", "lane_index": 0, "start_frame": 10, "end_frame": 40,
             # A stored member the route would normalize on a members write.
             "members": [{"entity_id": "entity-1", "member_id": "member-a", "role": "   "}],
             "prompt_override": "kept", "strength": 0.75, "sequence_frames": 3, "muted": False}]
    scene = Scene(scene_id="scene-1", duration_frames=100,
                  reference_lane_count=len(recipes),
                  reference_lane_configs=[LaneConfig() for _ in recipes],
                  reference_lane_recipes=recipes,
                  reference_items=[ReferenceItem.from_dict(row) for row in rows])
    project = TimelineProject(project_id="p", assets=assets, references=[entity], scenes=[scene])
    return TimelineProject.from_dict(json.loads(json.dumps(project.to_dict())))


def _item(project):
    return next(item for item in project.get_scene("scene-1").reference_items
                if item.reference_item_id == "item-1")


def _write(project, fields):
    stored = _item(project).to_dict()
    expected = {key: stored[key] for key in fields}
    operations = with_evidence(project.get_scene("scene-1"), [{
        "type": "update_reference_item", "reference_item_id": "item-1",
        "fields": fields, "expected": expected}])
    routes._apply_scene_mutation_batch(project, "scene-1", operations)
    return stored, _item(project).to_dict()


SCALAR_WRITES = {
    "start_frame": 12,
    "end_frame": 30,
    "strength": 0.5,
    "muted": True,
    "prompt_override": "changed",
    "sequence_frames": 9,
}


@pytest.mark.parametrize("field", sorted(SCALAR_WRITES))
def test_a_field_named_alone_leaves_every_other_field_as_stored(field):
    project = _project()
    before, after = _write(project, {field: SCALAR_WRITES[field]})
    assert after[field] == SCALAR_WRITES[field]
    assert {key: value for key, value in after.items() if key != field} == {
        key: value for key, value in before.items() if key != field}


@pytest.mark.parametrize("fields", [
    {"lane_index": 1},
    {"members": [{"entity_id": "entity-1", "member_id": "member-b"}]},
], ids=["lane_index", "members"])
def test_a_members_or_lane_write_may_change_members_and_nothing_else(fields):
    project = _project()
    before, after = _write(project, fields)
    for key, value in fields.items():
        if key != "members":
            assert after[key] == value
    untouched = set(before) - set(fields) - {"members"}
    assert {key: after[key] for key in untouched} == {key: before[key] for key in untouched}


@pytest.mark.parametrize("duration", [40, 200])
def test_a_duration_write_leaves_prompt_section_ranges_as_stored(duration):
    """The prompt-section kind's baseline question counts `fps` against a range,
    never `duration_frames` (Rollback Phase 1 audit #4): a duration write, shorter
    or longer, moves no section."""
    from server.timeline_state import PromptSection
    project = _project()
    scene = project.get_scene("scene-1")
    scene.prompt_sections = [PromptSection.from_dict({"prompt_id": "a", "start_frame": 0, "end_frame": 60}),
                             PromptSection.from_dict({"prompt_id": "b", "start_frame": 60, "end_frame": 100})]
    before = [(row.prompt_id, row.start_frame, row.end_frame) for row in scene.prompt_sections]
    routes._apply_scene_mutation_batch(project, "scene-1", [
        {"type": "update_scene_fields", "fields": {"duration_frames": duration}}])
    after = [(row.prompt_id, row.start_frame, row.end_frame)
             for row in project.get_scene("scene-1").prompt_sections]
    assert after == before
