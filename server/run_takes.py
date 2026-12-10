"""New takes join a queued run (Run Marks the Cutoff, Phase 2, C2).

A run reads the project as it was at its cutoff (a pin, ``project_run_pins``), except
for takes that landed since: each is used the way it looks on the live timeline when
the run starts (trimmed, split, moved, muted, or gone because it was deleted). This is
how a chunk continues from the take before it, and how the later runs of a batch see
the earlier ones. Everything that was already there at the cutoff stays as the pin has
it, and every other edit made since stays out.

**A new take** is a Save Video Take in live (`_is_save_video_take`: its video, and the
audio placed with it, carry ``take_placement_policy``) whose file the pin does not hold
as a generated asset (a placeholder discovery left in the pin does not count) and that
is not a timeline export (`_is_timeline_export`). Imported media, exports and every
other generated file (an extracted frame, a viewport snapshot, a Save Bridge or Save
PNG output, a Video-mode save) are edits when placed after the cutoff, not takes. **What joins** is every clip and audio track
of the run's scene in live that the pin does not have (by id) and that plays a new
take's file, with those assets, the link groups between them and their lane's hidden
state. A joined item goes on the pin's lane with the same ``lane_id`` when its range
there is free and the lane is hidden alike; otherwise on a new lane, in live's order.

The joined model stays pinned and is never saved. Joined items are part of what the
run read, so a save node's ``snapshot_item_ids`` counts them as already there and the
take commit never adds one again (one the user deleted meanwhile stays deleted).
"""

from __future__ import annotations

import logging
import os
from copy import deepcopy

from .lane_registry import (
    allocate_take_lane,
    clip_lane_type,
    ensure_lane_index,
    variable_descriptor,
    item_matches_descriptor,
)
from .project_manager import load_project
from .project_storage import has_generation_provenance, hydrate_asset
from .timeline_state import LaneConfig

logger = logging.getLogger("sonder_editor")


def _norm(path) -> str:
    return str(path or "").replace("\\", "/").strip()


def _is_timeline_export(asset) -> bool:
    """A Render Timeline export: its ``editor_export`` lists the timeline ``sources``
    it was made from (a generated Save Video or Save Bridge output never does)."""
    params = getattr(asset, "generation_params", None)
    export = params.get("editor_export") if isinstance(params, dict) else None
    return isinstance(export, dict) and ("sources" in export or "include_video" in export)


def _is_save_video_take(asset) -> bool:
    """A Save Video Take: the one writer that places a take (``io_nodes``) stamps
    ``take_placement_policy`` on its video's provenance and on its audio's."""
    params = getattr(asset, "generation_params", None)
    return isinstance(params, dict) and bool(params.get("take_placement_policy"))


class JoinReadError(RuntimeError):
    """The live read for the join failed. The run's claimed job is left to its release
    (returned to ``pending``), never failed: nothing about the job went wrong."""


def live_is_pin(project_dir: str, pin) -> bool:
    """Whether the live root is still the pin's file (a hard link of it): nothing
    committed since, so there is nothing to join and no live read is needed."""
    try:
        pinned = os.stat(pin.path)
        live = os.stat(os.path.join(str(project_dir or ""), "project.json"))
    except (OSError, AttributeError, TypeError):
        return False
    return bool(pinned.st_ino) and os.path.samestat(pinned, live)


def join_new_takes(pinned, scene_id: str, live=None) -> dict:
    """Join the takes that landed since the pin into ``pinned``'s scene ``scene_id``.

    ``live`` is a live model the caller already holds: the one the run's queue claim
    just saved, so a Render Queue run reads live once. Without it, live is read only
    when the root changed since the pin. A read or join that fails raises
    `JoinReadError`. Returns counts.
    """
    pin = getattr(pinned, "_sonder_run_pin", None)
    if pin is None or not scene_id:
        return {"read": False, "clips": 0, "audio": 0, "assets": 0}
    project_dir = getattr(pinned, "project_dir", "")
    if live is None and live_is_pin(project_dir, pin):
        return {"read": False, "clips": 0, "audio": 0, "assets": 0}
    try:
        if live is None:
            live = load_project(project_dir)
        counts = merge_new_takes(pinned, live, scene_id)
    except Exception as exc:
        raise JoinReadError(f"Could not read the takes that landed since this run was queued: {exc}") from exc
    counts["read"] = True
    if counts["clips"] or counts["audio"]:
        logger.info("Run read: %d clip(s) and %d audio track(s) of %d new take file(s) joined scene %s",
                    counts["clips"], counts["audio"], counts["assets"], scene_id)
    return counts


def _new_take_assets(pinned, live, paths: set[str]) -> dict[str, object]:
    """Live's new-take asset for each of ``paths`` that has one, by normalized path."""
    held = {_norm(asset.path) for asset in getattr(pinned, "assets", None) or []
            if not getattr(asset, "trashed_at", "") and has_generation_provenance(asset)}
    found = {}
    for asset in getattr(live, "assets", None) or []:
        path = _norm(getattr(asset, "path", ""))
        if path not in paths or path in held or path in found:
            continue
        if getattr(asset, "trashed_at", "") or not has_generation_provenance(asset):
            continue
        hydrate_asset(asset)
        if _is_timeline_export(asset) or not _is_save_video_take(asset):
            continue
        found[path] = asset
    return found


def _family(item, is_clip: bool):
    return variable_descriptor(clip_lane_type(item) if is_clip else "audio")


def _span(item) -> tuple[int, int]:
    start = int(getattr(item, "timeline_start_frame", 0) or 0)
    return start, max(start + 1, int(getattr(item, "timeline_end_frame", start + 1) or start + 1))


def _lane_free(scene, descriptor, lane: int, span: tuple[int, int]) -> bool:
    occupants = [item for item in getattr(scene, descriptor.items_attr, None) or []
                 if item_matches_descriptor(item, descriptor)
                 and int(getattr(item, descriptor.item_index_attr, 0) or 0) == lane]
    if descriptor.max_items_per_lane is not None and len(occupants) >= descriptor.max_items_per_lane:
        return False
    return all(_span(other)[1] <= span[0] or span[1] <= _span(other)[0] for other in occupants)


def _config(scene, descriptor, lane: int):
    configs = getattr(scene, descriptor.configs_attr, None) or []
    return configs[lane] if 0 <= lane < len(configs) else None


def _place(pin_scene, live_scene, item) -> None:
    """Put ``item`` (a copy of a live item) on a pin lane: live's own lane when it is
    in the pin, free over the item's range and hidden alike; else a new lane."""
    descriptor = _family(item, hasattr(item, "clip_id"))
    live_lane = int(getattr(item, descriptor.item_index_attr, 0) or 0)
    live_config = _config(live_scene, descriptor, live_lane)
    lane_id = str(getattr(live_config, "lane_id", "") or "")
    hidden = bool(getattr(live_config, "hidden", False))
    pin_configs = getattr(pin_scene, descriptor.configs_attr, None) or []
    count = int(getattr(pin_scene, descriptor.count_attr, 0) or 0)
    same = next((index for index, config in enumerate(pin_configs[:count])
                 if lane_id and getattr(config, "lane_id", "") == lane_id), None)
    if (same is not None and bool(getattr(pin_configs[same], "hidden", False)) == hidden
            and _lane_free(pin_scene, descriptor, same, _span(item))):
        lane = same
    else:
        if descriptor.lane_type in ("video", "audio"):
            lane = allocate_take_lane(pin_scene, descriptor.lane_type, LaneConfig)
        else:
            lane = int(getattr(pin_scene, descriptor.count_attr, 0) or 0)
            ensure_lane_index(pin_scene, descriptor.lane_type, lane, LaneConfig)
        config = _config(pin_scene, descriptor, lane)
        if config is not None:
            config.hidden = hidden
    setattr(item, descriptor.item_index_attr, lane)
    getattr(pin_scene, descriptor.items_attr).append(item)


def merge_new_takes(pinned, live, scene_id: str) -> dict:
    """The pure join: ``live``'s new-take items of ``scene_id`` into ``pinned``. Mutates
    only ``pinned`` (and hydrates the live assets it reads)."""
    counts = {"clips": 0, "audio": 0, "assets": 0}
    pin_scene = pinned.get_scene(scene_id) if hasattr(pinned, "get_scene") else None
    live_scene = live.get_scene(scene_id) if hasattr(live, "get_scene") else None
    if pin_scene is None or live_scene is None:
        return counts
    pin_clip_ids = {clip.clip_id for clip in pin_scene.clips}
    pin_track_ids = {track.track_id for track in pin_scene.audio_tracks}
    fresh = [(clip, True) for clip in live_scene.clips if clip.clip_id not in pin_clip_ids]
    fresh += [(track, False) for track in live_scene.audio_tracks if track.track_id not in pin_track_ids]
    if not fresh:
        return counts
    takes = _new_take_assets(pinned, live, {_norm(item.source_path) for item, _ in fresh})
    joining = [(item, is_clip) for item, is_clip in fresh if _norm(item.source_path) in takes]
    if not joining:
        return counts

    # Assets first: the pin's own record of the same id (a placeholder the commit
    # upgraded in place) gives way to live's.
    by_id = {asset.asset_id: index for index, asset in enumerate(pinned.assets)}
    for asset in takes.values():
        if not any(_norm(item.source_path) == _norm(asset.path) for item, _ in joining):
            continue
        copy = deepcopy(asset)
        if asset.asset_id in by_id:
            pinned.assets[by_id[asset.asset_id]] = copy
        else:
            pinned.assets.append(copy)
            by_id[asset.asset_id] = len(pinned.assets) - 1
        counts["assets"] += 1

    # Live's order: by family, then live lane, then live's list order, so new lanes
    # keep the order the takes have on the live timeline.
    order = {id(item): index for index, (item, _) in enumerate(fresh)}
    joining.sort(key=lambda pair: (
        _family(pair[0], pair[1]).lane_type,
        int(getattr(pair[0], _family(pair[0], pair[1]).item_index_attr, 0) or 0),
        order[id(pair[0])]))
    joined_ids = {"clip": set(), "audio": set()}
    for item, is_clip in joining:
        copy = deepcopy(item)
        _place(pin_scene, live_scene, copy)
        if is_clip:
            joined_ids["clip"].add(copy.clip_id)
            counts["clips"] += 1
        else:
            joined_ids["audio"].add(copy.track_id)
            counts["audio"] += 1

    # Link groups between joined items (and items the pin already has), as live has them.
    existing = {
        "clip": {clip.clip_id for clip in pin_scene.clips},
        "audio": {track.track_id for track in pin_scene.audio_tracks},
        "guide": {getattr(guide, "guide_id", "") for guide in pin_scene.guide_frames},
        "prompt": {getattr(section, "prompt_id", "") for section in pin_scene.prompt_sections},
    }
    pin_group_ids = {str(group.get("group_id", "") or "") for group in pin_scene.linked_item_groups
                     if isinstance(group, dict)}
    for group in getattr(live_scene, "linked_item_groups", None) or []:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id", "") or "")
        members = [entry for entry in group.get("items", []) or [] if isinstance(entry, dict)]
        if not group_id or group_id in pin_group_ids or not any(
                str(entry.get("id", "")) in joined_ids.get(str(entry.get("type", "")), set()) for entry in members):
            continue
        items, seen = [], set()
        for entry in members:
            key = (str(entry.get("type", "") or ""), str(entry.get("id", "") or ""))
            if key[1] in existing.get(key[0], set()) and key not in seen:
                items.append({"type": key[0], "id": key[1]})
                seen.add(key)
        if len(items) >= 2:
            pin_scene.linked_item_groups.append({"group_id": group_id, "items": items})
            pin_group_ids.add(group_id)
    return counts
