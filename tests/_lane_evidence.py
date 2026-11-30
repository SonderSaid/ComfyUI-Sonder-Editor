"""Phase 4 evidence for test SETUP operations, read from the scene they are applied to.

Write pipeline Phase 4 makes every lane-, guide- or section-addressed scene operation
carry the id of what its author saw (`scene_mutation_addressing.REQUIRED_LANE_EVIDENCE`
and `REQUIRED_IDENTITY`). Suites whose subject is something else -- take placement,
history merge, link groups -- still build such operations as setup. `with_evidence`
fills the evidence from the scene as each operation will find it, walking a lane-id
model of the batch the way `_set_scene_lane_count` and `remove_lane` change it.

**Never use this where the evidence is the subject.** Evidence read from the row the
operation is about to write always matches (`durable_rules.md`, "Build `expected`
from what the caller saw"), so it proves nothing about the guard;
`tests/test_write_pipeline_4.py` builds its evidence from a snapshot taken before the
competing change instead. A value the caller already set is never overwritten.
"""

from __future__ import annotations

import copy
import uuid

from server import routes
from server.lane_registry import variable_descriptor

FAMILIES = ("video", "audio", "motion_driver", "reference")


def _scene_dict(scene) -> dict:
    return scene if isinstance(scene, dict) else scene.to_dict()


def _model(scene: dict) -> dict:
    """Per family: every lane id the stored owners hold (configs, or recipes for Reference)."""
    model = {}
    for family in FAMILIES:
        descriptor = variable_descriptor(family)
        owners = scene.get(descriptor.recipe_attr or descriptor.configs_attr) or []
        count = max(1, int(scene.get(descriptor.count_attr) or 1))
        ids = [str((owner or {}).get("lane_id") or "") for owner in owners]
        if descriptor.recipe_attr:
            ids = ids[:count]
        model[family] = {"count": count, "ids": ids}
    return model


# What a caller names for an index past the family's lanes: an id no lane holds, so the
# route's own range check (404) answers, as it did before evidence was required.
OUT_OF_RANGE = "no-lane-at-this-index"


def _id_at(model: dict, family: str, index) -> str:
    try:
        index = int(index)
    except (TypeError, ValueError):
        return ""
    ids = model[family]["ids"]
    if not 0 <= index < model[family]["count"]:
        return OUT_OF_RANGE
    return ids[index] if index < len(ids) else ""


def _clip(scene: dict, clip_id) -> dict:
    return next((clip for clip in scene.get("clips") or [] if clip.get("clip_id") == clip_id), {})


def _track(scene: dict, track_id) -> dict:
    return next((track for track in scene.get("audio_tracks") or []
                 if track.get("track_id") == track_id), {})


def _reference(scene: dict, item_id) -> dict:
    return next((item for item in scene.get("reference_items") or []
                 if item.get("reference_item_id") == item_id), {})


def _lanes(op: dict) -> dict:
    lanes = op.get("expected_lanes")
    if not isinstance(lanes, dict):
        lanes = op["expected_lanes"] = {}
    return lanes


def _expected(op: dict, bag: str = "expected") -> dict:
    expected = op.get(bag)
    if not isinstance(expected, dict):
        expected = op[bag] = {}
    return expected


def _guide_at(scene: dict, frame) -> dict:
    return next((guide for guide in scene.get("guide_frames") or []
                 if guide.get("frame_index") == frame), {})


def _prompt_at(scene: dict, index) -> dict:
    sections = scene.get("prompt_sections") or []
    try:
        return sections[int(index)]
    except (TypeError, ValueError, IndexError):
        return {}


def with_evidence(scene, operations: list, mint=None) -> list:
    """`operations` with the evidence each must carry, read from `scene`.

    A `Scene` built in memory by a test has no lane ids until a save gives them
    (`Scene.identify_new_lanes`); it is given them here, in place, as the save of a
    real editor's scene would have, so the evidence names lanes the scene holds.

    A `set_lane_count` that grows a family without offered ids gets fresh ones, as the
    editor offers them; `mint(family)` makes them deterministic for a caller that
    applies one case twice. Never an id derived from position: a removed lane's id
    would come back for the lane that takes its place.
    """
    mint = mint or (lambda family: uuid.uuid4().hex)
    if not isinstance(scene, dict):
        scene.identify_new_lanes()
    scene = copy.deepcopy(_scene_dict(scene))
    model = _model(scene)
    out = []
    for raw in operations:
        op = copy.deepcopy(raw)
        out.append(op)
        if not isinstance(op, dict):
            continue
        kind = str(op.get("type") or "")
        fields = op.get("fields") if isinstance(op.get("fields"), dict) else {}
        if kind == "set_lane_count":
            family = str(op.get("lane_type") or "")
            if family not in model:
                continue
            _expected(op).setdefault("lane_count", model[family]["count"])
            count = max(1, int(op.get("count") or 1))
            ids = model[family]["ids"]
            missing = max(0, count - len(ids))
            if missing and "lane_ids" not in op:
                op["lane_ids"] = [mint(family) for _ in range(missing)]
            offered = list(op.get("lane_ids") or [])
            while len(ids) < count:
                ids.append(offered.pop(0) if offered else "")
            del ids[count:]
            model[family]["count"] = count
        elif kind == "remove_lane":
            family = str(op.get("lane_type") or "")
            if family not in model:
                continue
            index = op.get("lane_index")
            expected = _expected(op)
            expected.setdefault("lane_id", _id_at(model, family, index))
            expected.setdefault("lane_count", model[family]["count"])
            descriptor = variable_descriptor(family)
            configs = scene.get(descriptor.configs_attr) or []
            config = configs[int(index)] if 0 <= int(index or 0) < len(configs) else {}
            expected.setdefault("config", {
                "name": str(config.get("name") or ""), "color": str(config.get("color") or ""),
                "locked": config.get("locked") is True, "hidden": config.get("hidden") is True})
            if str(op.get("item_policy") or "") == "delete_items":
                items = scene.get(descriptor.items_attr) or []
                expected.setdefault("item_ids", [
                    str(item.get(descriptor.item_id_attr)) for item in items
                    if int(item.get(descriptor.item_index_attr) or 0) == int(index or 0)])
            if str(op.get("item_policy") or "") == "move_items":
                op.setdefault("target_lane", int(index) - 1 if int(index or 0) > 0 else 1)
                _lanes(op).setdefault("target_lane", _id_at(model, family, op["target_lane"]))
            ids = model[family]["ids"]
            if 0 <= int(index) < len(ids):
                ids.pop(int(index))
            model[family]["count"] = max(1, model[family]["count"] - 1)
        elif kind == "move_lane":
            family = str(op.get("lane_type") or "")
            ids = model.get(family, {}).get("ids", [])
            a, b = int(op.get("from_index", 0)), int(op.get("to_index", 0))
            if 0 <= a < len(ids) and 0 <= b < len(ids):
                ids[a], ids[b] = ids[b], ids[a]
        elif kind == "update_lane_config":
            family = str(op.get("lane_type") or "")
            if family in model:
                _expected(op).setdefault("lane_id", _id_at(model, family, op.get("lane_index", 0)))
        elif kind == "create_clip":
            family = "motion_driver" if fields.get("role") == "motion_driver" else "video"
            _lanes(op).setdefault("track_index", _id_at(model, family, fields.get("track_index", 0)))
            if fields.get("dual_drop"):
                _lanes(op).setdefault("audio_lane_index",
                                      _id_at(model, "audio", fields.get("audio_lane_index", 0)))
        elif kind == "create_audio_track":
            _lanes(op).setdefault("lane_index", _id_at(model, "audio", fields.get("lane_index", 0)))
        elif kind == "create_reference_item":
            _lanes(op).setdefault("lane_index",
                                  _id_at(model, "reference", fields.get("lane_index", 0)))
        elif kind == "update_clip" and ("track_index" in fields or "role" in fields):
            clip = _clip(scene, op.get("clip_id"))
            role = fields.get("role", clip.get("role", "render"))
            family = "motion_driver" if role == "motion_driver" else "video"
            _lanes(op).setdefault("track_index", _id_at(
                model, family, fields.get("track_index", clip.get("track_index", 0))))
        elif kind == "update_audio_track" and "lane_index" in fields:
            _lanes(op).setdefault("lane_index", _id_at(model, "audio", fields["lane_index"]))
        elif kind == "update_reference_item" and "lane_index" in fields:
            _lanes(op).setdefault("lane_index", _id_at(model, "reference", fields["lane_index"]))
        elif kind == "consolidate_items":
            family = str(op.get("lane_type") or "")
            if family in model:
                _lanes(op).setdefault("target_lane", _id_at(model, family, op.get("target_lane")))
        elif kind in {"update_guide", "delete_guide"}:
            _expected(op).setdefault("guide_id", _guide_at(scene, op.get("frame_index")).get("guide_id", ""))
        elif kind == "move_guide":
            _expected(op).setdefault("guide_id",
                                     _guide_at(scene, op.get("from_frame_index")).get("guide_id", ""))
        elif kind == "swap_guides":
            _expected(op, "expected_a").setdefault(
                "guide_id", _guide_at(scene, op.get("frame_index_a")).get("guide_id", ""))
            _expected(op, "expected_b").setdefault(
                "guide_id", _guide_at(scene, op.get("frame_index_b")).get("guide_id", ""))
        elif kind in {"update_prompt_section", "delete_prompt_section", "split_prompt_section"}:
            _expected(op).setdefault("prompt_id", _prompt_at(scene, op.get("index")).get("prompt_id", ""))
        elif kind == "swap_prompt_sections":
            _expected(op, "expected_a").setdefault(
                "prompt_id", _prompt_at(scene, op.get("index_a")).get("prompt_id", ""))
            _expected(op, "expected_b").setdefault(
                "prompt_id", _prompt_at(scene, op.get("index_b")).get("prompt_id", ""))
        elif kind in {"bulk_delete_items", "create_link_group", "unlink_items"}:
            for item in op.get("items") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "guide":
                    frame = item.get("frame_index", item.get("id"))
                    guide = _guide_at(scene, frame) or next(
                        (g for g in scene.get("guide_frames") or [] if g.get("guide_id") == item.get("id")), {})
                    _expected(item).setdefault("guide_id", guide.get("guide_id", ""))
                elif item.get("type") == "prompt":
                    index = item.get("index", item.get("id"))
                    section = next((p for p in scene.get("prompt_sections") or []
                                    if p.get("prompt_id") == item.get("id")), {}) or _prompt_at(scene, index)
                    _expected(item).setdefault("prompt_id", section.get("prompt_id", ""))
    return out


def lane_id(scene, family: str, index: int) -> str:
    """The id of one lane as `scene` holds it now (a snapshot for evidence)."""
    scene = scene if not isinstance(scene, dict) else None
    if scene is None:
        raise TypeError("pass a Scene")
    return routes._lane_id_at(scene, variable_descriptor(family), index)
