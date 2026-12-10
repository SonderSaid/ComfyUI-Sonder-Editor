import logging
import os
import time
from copy import deepcopy
from datetime import datetime

from . import sdk_runs
from .project_file_lock import ProjectBusyError
from .project_manager import ProjectVersionConflict, load_project, save_project
from .lane_registry import VARIABLE_LANE_DESCRIPTORS, allocate_take_lane
from .timeline_state import LaneConfig, TimelineProject
from .project_storage import ASSET_ONLY_PARAM_KEYS, has_generation_provenance, hydrate_asset

logger = logging.getLogger("sonder_editor")


def _asset_is_generated(asset) -> bool:
    return has_generation_provenance(asset)


def _clip_is_generated(clip) -> bool:
    return bool(getattr(clip, "is_generated", False) or getattr(clip, "take_metadata", None))


def _normalize_asset_path(path: str) -> str:
    return str(path or "").replace("\\", "/").strip()


def _audio_is_generated(track, generated_paths: set[str]) -> bool:
    return _normalize_asset_path(getattr(track, "source_path", "")) in generated_paths


def _same_path_placeholder_can_upgrade(asset) -> bool:
    return (
        not str(getattr(asset, "trashed_at", "") or "")
        and not str(getattr(asset, "prompt", "") or "")
        and not has_generation_provenance(asset)
        and not str(getattr(asset, "folder", "") or "")
    )


def _asset_has_generated_registration(asset) -> bool:
    return bool(
        str(getattr(asset, "prompt", "") or "")
        or has_generation_provenance(asset)
    )


def _copy_generated_asset_registration(target, source) -> bool:
    hydrate_asset(target)
    hydrate_asset(source)
    changed = False
    for attr in (
        "name",
        "asset_type",
        "artifact_kind",
        "path",
        "prompt",
        "generation_params",
        "width",
        "height",
        "frame_count",
        "fps",
        "duration_sec",
        "sample_rate",
        "has_audio",
        "color_space",
        "color_transfer",
        "color_primaries",
        "color_range",
        "color_probed",
        "folder",
    ):
        value = getattr(source, attr, None)
        if getattr(target, attr, None) != value:
            setattr(target, attr, value)
            changed = True

    for attr in ("has_audio_checked", "duration_checked"):
        value = bool(getattr(source, attr, False) or getattr(target, attr, False))
        if getattr(target, attr, None) != value:
            setattr(target, attr, value)
            changed = True
    source_signature = str(getattr(source, "media_probe_signature", "") or "")
    if source_signature and getattr(target, "media_probe_signature", "") != source_signature:
        target.media_probe_signature = source_signature
        changed = True
    return changed


def _remap_asset_id_values(value, asset_id_remap: dict[str, str]):
    if isinstance(value, str):
        return asset_id_remap.get(value, value)
    if isinstance(value, list):
        return [_remap_asset_id_values(item, asset_id_remap) for item in value]
    if isinstance(value, dict):
        return {
            key: _remap_asset_id_values(item, asset_id_remap)
            for key, item in value.items()
        }
    return value


def _remap_generation_params(params, asset_id_remap: dict[str, str]):
    """``_remap_asset_id_values`` over an asset's params, except the Controls'
    full text: it is the exact executed string, so a value that happens to equal
    an asset id is never rewritten (Hardening Phase 10)."""
    if not isinstance(params, dict):
        return _remap_asset_id_values(params, asset_id_remap)
    return {key: value if key in ASSET_ONLY_PARAM_KEYS else _remap_asset_id_values(value, asset_id_remap)
            for key, value in params.items()}


def snapshot_item_ids(project) -> dict:
    """Capture the clip/asset/audio-track ids currently in a project. Diff a
    later snapshot against this to identify items created in between (the basis
    for telling 'generated this run' from 'pre-existing generated, user-deleted')."""
    clips, assets, audio, links = set(), set(), set(), set()
    for asset in getattr(project, "assets", None) or []:
        assets.add(asset.asset_id)
    for scene in getattr(project, "scenes", None) or []:
        for clip in getattr(scene, "clips", None) or []:
            clips.add(clip.clip_id)
        for track in getattr(scene, "audio_tracks", None) or []:
            audio.add(track.track_id)
        for group in getattr(scene, "linked_item_groups", None) or []:
            group_id = str(group.get("group_id", "") or "") if isinstance(group, dict) else ""
            if group_id:
                links.add(group_id)
    return {"clips": clips, "assets": assets, "audio": audio, "links": links}


def created_ids_since(before: dict, project) -> dict:
    """Ids present in `project` now but absent from the `before` snapshot — the
    clips/assets/audio created since `before` was taken."""
    after = snapshot_item_ids(project)
    return {key: after[key] - (before.get(key) or set()) for key in after}


def _append_generated_lanes(items, idx_attr, current_count, current_configs):
    """Append generated items onto the committed lane space.

    Each item's source lane index (from ``produced``) is remapped: indices that
    still exist in ``current`` are kept; indices beyond ``current``'s lane count
    are assigned fresh appended lanes. This replaces the old absolute-position
    config slice, which duplicated or resurrected lanes when the user deleted a
    non-tail lane mid-generation (``current``'s indices shifted relative to
    ``produced``).

    Appended lanes get a fresh default ``LaneConfig`` — matching take placement,
    which appends a default config — rather than copying ``produced``'s config by
    index, which could duplicate a *surviving* lane's identity when the take's
    produced index coincides with a shifted user lane.

    Mutates ``current_configs`` and each item's index attribute in place;
    returns the new lane count.
    """
    src_indices = sorted({int(getattr(it, idx_attr, 0) or 0) for it in items})
    remap = {}
    next_new = current_count
    for src in src_indices:
        if src < current_count:
            remap[src] = src
        else:
            remap[src] = next_new
            next_new += 1
    for it in items:
        setattr(it, idx_attr, remap[int(getattr(it, idx_attr, 0) or 0)])
    while len(current_configs) < next_new:
        current_configs.append(LaneConfig())
    return next_new


def _merge_generated_outputs(current: TimelineProject, produced: TimelineProject, created_ids=None, asset_id_remap=None, auto_placement_ids=None) -> bool:
    # When `created_ids` is provided ({"clips","assets","audio"} → id sets), ONLY
    # items created during this run are merged in. Generated items the user
    # deleted mid-generation are still present in `produced` (the start-of-run
    # snapshot) but are NOT in `created_ids`, so they are not resurrected. When
    # `created_ids` is None, fall back to legacy "add any generated item not in
    # current" (preserves behavior for callers that do not supply the set).
    created_assets = created_ids.get("assets") if created_ids else None
    created_clips = created_ids.get("clips") if created_ids else None
    created_audio = created_ids.get("audio") if created_ids else None
    created_links = created_ids.get("links") if created_ids else None

    if asset_id_remap is None:
        asset_id_remap = {}

    auto_placement_ids = auto_placement_ids or {}
    changed = False
    current_assets_by_id = {asset.asset_id: asset for asset in current.assets}
    current_assets = set(current_assets_by_id)
    current_assets_by_path = {}
    for current_asset in current.assets:
        normalized_path = _normalize_asset_path(getattr(current_asset, "path", ""))
        if normalized_path and normalized_path not in current_assets_by_path:
            current_assets_by_path[normalized_path] = current_asset
    generated_paths = set()
    touched_assets = []

    for asset in produced.assets:
        is_generated = _asset_is_generated(asset)
        normalized_path = _normalize_asset_path(getattr(asset, "path", ""))
        if is_generated:
            generated_paths.add(normalized_path)
        if asset.asset_id in current_assets:
            current_same_id = current_assets_by_id.get(asset.asset_id)
            if (
                current_same_id is not None
                and _asset_has_generated_registration(asset)
                and _same_path_placeholder_can_upgrade(current_same_id)
                and _normalize_asset_path(getattr(current_same_id, "path", "")) == normalized_path
            ):
                changed = _copy_generated_asset_registration(current_same_id, asset) or changed
                touched_assets.append(current_same_id)
            continue
        if created_assets is not None:
            if asset.asset_id not in created_assets:
                continue
        elif not is_generated:
            continue
        current_same_path = current_assets_by_path.get(normalized_path)
        if current_same_path is not None:
            asset_id_remap[asset.asset_id] = current_same_path.asset_id
            if _same_path_placeholder_can_upgrade(current_same_path):
                changed = _copy_generated_asset_registration(current_same_path, asset) or changed
                touched_assets.append(current_same_path)
            continue
        asset = deepcopy(asset)
        current.assets.append(asset)
        current_assets.add(asset.asset_id)
        current_assets_by_id[asset.asset_id] = asset
        if normalized_path:
            current_assets_by_path.setdefault(normalized_path, asset)
        touched_assets.append(asset)
        changed = True

    if asset_id_remap:
        for asset in touched_assets:
            hydrate_asset(asset)
            params = getattr(asset, "generation_params", None)
            if not params:
                continue
            remapped = _remap_generation_params(params, asset_id_remap)
            if remapped != params:
                asset.generation_params = remapped
                changed = True

    # Job statuses are never copied from `produced`: a run's own job outcome is applied
    # to `current` by id (`apply_job_outcomes`), so another job's live status is never
    # touched, and a run that read a pin (whose jobs are as they were at the cutoff)
    # cannot roll one back (Run cutoff Phase 2).

    current_scenes = {scene.scene_id: scene for scene in current.scenes}
    for produced_scene in produced.scenes:
        current_scene = current_scenes.get(produced_scene.scene_id)
        if not current_scene:
            continue

        # Collect generated items to add (dedup by stable id). Generated clips
        # are split by role because render and driver lanes are separate
        # index spaces.
        current_clip_ids = {clip.clip_id for clip in current_scene.clips}
        new_render = []
        new_driver = []
        for clip in produced_scene.clips:
            if clip.clip_id in current_clip_ids:
                continue
            if created_clips is not None:
                if clip.clip_id not in created_clips:
                    continue
            elif not _clip_is_generated(clip):
                continue
            current_clip_ids.add(clip.clip_id)
            role = getattr(clip, "role", "render") or "render"
            (new_driver if role == "motion_driver" else new_render).append(deepcopy(clip))

        current_track_ids = {track.track_id for track in current_scene.audio_tracks}
        new_audio = []
        for track in produced_scene.audio_tracks:
            if track.track_id in current_track_ids:
                continue
            if created_audio is not None:
                if track.track_id not in created_audio:
                    continue
            elif not _audio_is_generated(track, generated_paths):
                continue
            current_track_ids.add(track.track_id)
            new_audio.append(deepcopy(track))

        # Reconcile onto the COMMITTED (current) lane space by appending new
        # lanes — never by copying produced's base configs by absolute position,
        # which duplicated/resurrected lanes when the user deleted a non-tail
        # lane mid-generation (current's indices shifted relative to produced).
        items_by_lane_type = {
            "video": new_render,
            "motion_driver": new_driver,
            "audio": new_audio,
        }
        for descriptor in VARIABLE_LANE_DESCRIPTORS:
            # Generated-output producers opt lane families into reconciliation
            # by supplying an item list above.  Registry-only families (for
            # example the future Reference lane) must remain harmless until a
            # producer exists for them.
            items = items_by_lane_type.get(descriptor.lane_type)
            if not items:
                continue
            auto_ids = auto_placement_ids.get({"video": "clips", "audio": "audio"}.get(descriptor.lane_type), set())
            auto_items = [item for item in items if getattr(item, descriptor.item_id_attr) in auto_ids]
            items = [item for item in items if getattr(item, descriptor.item_id_attr) not in auto_ids]
            current_count = int(getattr(current_scene, descriptor.count_attr, 0) or 0)
            current_configs = list(getattr(current_scene, descriptor.configs_attr, []) or [])
            new_count = _append_generated_lanes(
                items, descriptor.item_index_attr, current_count, current_configs
            )
            getattr(current_scene, descriptor.items_attr).extend(items)
            setattr(current_scene, descriptor.configs_attr, current_configs)
            setattr(current_scene, descriptor.count_attr, new_count)
            # Generic and Driver reconciliation keeps its original semantics.
            # Only producer-declared automatic additions get fresh tail lanes.
            for item in auto_items:
                lane = allocate_take_lane(current_scene, descriptor.lane_type, LaneConfig)
                setattr(item, descriptor.item_index_attr, lane)
                getattr(current_scene, descriptor.items_attr).append(item)
            changed = True

        current_link_ids = {
            str(group.get("group_id", "") or "")
            for group in getattr(current_scene, "linked_item_groups", []) or []
            if isinstance(group, dict)
        }
        existing_item_ids = {
            "clip": {clip.clip_id for clip in current_scene.clips},
            "audio": {track.track_id for track in current_scene.audio_tracks},
            "guide": {getattr(guide, "guide_id", "") for guide in current_scene.guide_frames},
            "prompt": {getattr(section, "prompt_id", "") for section in current_scene.prompt_sections},
        }
        for group in getattr(produced_scene, "linked_item_groups", []) or []:
            if not isinstance(group, dict):
                continue
            group_id = str(group.get("group_id", "") or "")
            if not group_id or group_id in current_link_ids:
                continue
            if created_links is not None and group_id not in created_links:
                continue
            items = []
            seen_items = set()
            for item in group.get("items", []) or []:
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("type", "") or "")
                item_id = str(item.get("id", "") or "")
                key = (item_type, item_id)
                if item_id in existing_item_ids.get(item_type, set()) and key not in seen_items:
                    items.append({"type": item_type, "id": item_id})
                    seen_items.add(key)
            if len(items) >= 2:
                current_scene.linked_item_groups.append({"group_id": group_id, "items": items})
                current_link_ids.add(group_id)
                changed = True

    return changed


# Bounded retries for committing generated outputs when a concurrent writer keeps
# bumping the project version (e.g. a busy editor). Each retry re-merges onto a fresh
# load. The no-bump discovery-sync removes the common trigger; this is defense-in-depth
# so a render's output is never lost to a transient 409.
_GENERATED_SAVE_MERGE_RETRIES = 8

# How long finished outputs wait for another ComfyUI process to let go of the project,
# over every attempt of one commit.
GENERATED_SAVE_BUSY_SECONDS = 120.0


def retry_while_busy(save, deadline: float) -> None:
    """Repeat the same save while another process holds the project.

    Busy is raised before anything is published, so the identical call is safe, and it
    commits everything on ``project``. The conflict merge must not stand in for it: that
    copies only the items this run created.
    """
    while True:
        try:
            return save()
        except ProjectBusyError:
            if time.monotonic() >= deadline:
                raise


def save_generated_project(project: TimelineProject, base_modified_at: str | None = None, created_ids=None,
                           auto_placement_ids=None, job_outcomes=None) -> TimelineProject:
    """Save generated outputs without overwriting unrelated live editor changes.

    `created_ids` (optional {"clips","assets","audio"} → id sets, from
    `created_ids_since`) restricts the conflict-path merge to items created during
    this run, so generated items the user deleted mid-generation are not
    resurrected. When omitted, legacy add-any-generated-item behavior applies.

    `auto_placement_ids` identifies only automatic video/audio additions. Those
    receive fresh family-local tail lanes on conflict; explicit placements and
    Drivers keep their generic reconciliation. Retry works on copied additions.

    The returned project may carry transient `_asset_id_remap` data when a
    conflict merge reconciles a generated asset onto an existing same-path
    auto-sync placeholder while preserving the placeholder's observed ID.

    ``base_modified_at`` is the version the run started from. ``""`` is a precondition
    like any other ("the project had no version yet"): it commits a versionless project
    and merges onto one that has gained a version since. Only ``None`` saves bare. Expiry
    of that branch: no caller passes ``None`` (both callers pass their run's base, ``""``
    included), so it goes once nothing outside the pack can call this without one.

    ``job_outcomes`` (``[{job_id, run_key, status, error, result_asset_id}]``) are the
    run's own job results, applied by id to the project that is committed, with the
    asset remap, under `apply_job_outcomes`' rule; `project`'s own job records are
    never what decides a job's status. The returned project carries
    ``_applied_job_ids``: the outcomes that committed, whose leases the caller settles.

    A model read from a run pin (``_sonder_run_pin``) cannot be saved, so it skips the
    direct save and always merges onto the live project (Run cutoff Phase 2)."""
    busy_deadline = time.monotonic() + GENERATED_SAVE_BUSY_SECONDS
    outcomes = [dict(outcome) for outcome in (job_outcomes or []) if isinstance(outcome, dict)]
    if base_modified_at is None:
        applied = apply_job_outcomes(project, outcomes)
        retry_while_busy(lambda: save_project(project), busy_deadline)
        setattr(project, "_asset_id_remap", {})
        setattr(project, "_applied_job_ids", applied)
        return project
    base_modified_at = str(base_modified_at)

    if getattr(project, "_sonder_run_pin", None) is not None:
        from .project_manager import PinnedProjectError
        last_exc = PinnedProjectError()
    else:
        try:
            # `project` is the version the save expects, so its own job records decide
            # here. If the save is refused, the outcomes it took stay on `project`
            # harmlessly: the merge below never copies a job status from it.
            applied = apply_job_outcomes(project, outcomes)
            retry_while_busy(lambda: save_project(project, expected_modified_at=base_modified_at), busy_deadline)
            setattr(project, "_asset_id_remap", {})
            setattr(project, "_applied_job_ids", applied)
            return project
        except ProjectVersionConflict as initial_exc:
            last_exc = initial_exc

    # Conflict path: a concurrent writer bumped the version between this run's load and
    # now. Re-merge our generated outputs onto the freshest version and retry a bounded
    # number of times — a single lost race must never discard an expensive render's
    # output. `created_ids` keeps the merge to items created this run, so an item the
    # user deleted mid-run is not resurrected.
    for _attempt in range(_GENERATED_SAVE_MERGE_RETRIES):
        current = load_project(project.project_dir)
        asset_id_remap = {}
        changed = _merge_generated_outputs(current, project, created_ids, asset_id_remap=asset_id_remap, auto_placement_ids=auto_placement_ids)
        applied = apply_job_outcomes(current, outcomes, asset_id_remap)
        changed = changed or bool(applied)
        if not changed and not asset_id_remap:
            if outcomes:
                # Only job outcomes, and none applies any more (the job left `running`
                # or another run leases it): nothing of this run's is left to write.
                setattr(current, "_asset_id_remap", {})
                setattr(current, "_applied_job_ids", [])
                # Nothing was written: no caller may report this as the run's save.
                setattr(current, "_generated_commit_noop", True)
                return current
            raise last_exc
        if changed:
            try:
                retry_while_busy(
                    lambda: save_project(current, expected_modified_at=current.modified_at), busy_deadline)
            except ProjectVersionConflict as exc:
                last_exc = exc
                continue
        setattr(current, "_asset_id_remap", asset_id_remap)
        setattr(current, "_applied_job_ids", applied)
        logger.info("Merged generated outputs into newer project version at %s", project.project_dir)
        return current
    raise last_exc


# --- Queue jobs on the live project, by id (Run cutoff Phase 2) ---------------------
#
# A run may have read a pin, a copy of the project as it was at its cutoff, which can
# never be saved. Everything a run writes about its queue job therefore goes to the
# live project by job id: the claim, a failure, a completion (as a job outcome of the
# take commit) and the release's return to pending (`io_nodes`).

def _status(job) -> str:
    return str(getattr(job, "status", "") or "pending").lower()


def outcome_applies(project, job, run_key: str = "") -> bool:
    """Whether a run may complete or fail ``job`` on ``project``: the job is ``running``
    and no open run other than ``run_key``'s leases it. An unleased job still applies,
    so a claim taken without a trusted key (no lease) still completes."""
    if job is None or _status(job) != "running":
        return False
    holder = sdk_runs.lease_holder(getattr(project, "project_dir", ""), getattr(job, "job_id", ""))
    return not holder or holder == str(run_key or "")


def fail_later_batch_siblings(project, failed_job) -> list[str]:
    """Fail the ``pending`` jobs of ``failed_job``'s batch that come after it (by batch
    index, or later in the queue), on ``project``. Returns their ids."""
    batch_id = str(getattr(failed_job, "batch_id", "") or "")
    if not project or not batch_id:
        return []
    queue = getattr(project, "generation_queue", []) or []
    failed_job_id = str(getattr(failed_job, "job_id", "") or "")
    try:
        failed_batch_index = int(getattr(failed_job, "batch_index", 0) or 0)
    except (TypeError, ValueError):
        failed_batch_index = 0
    failed_queue_index = next(
        (index for index, job in enumerate(queue)
         if job is failed_job or (failed_job_id and getattr(job, "job_id", "") == failed_job_id)),
        None)
    skip_error = f"Skipped after earlier batch failure ({failed_job_id or 'unknown job'})"
    failed = []
    for index, job in enumerate(queue):
        if job is failed_job or (failed_job_id and getattr(job, "job_id", "") == failed_job_id):
            continue
        if str(getattr(job, "batch_id", "") or "") != batch_id or _status(job) != "pending":
            continue
        try:
            job_batch_index = int(getattr(job, "batch_index", 0) or 0)
        except (TypeError, ValueError):
            job_batch_index = 0
        if not (job_batch_index > failed_batch_index
                or (failed_queue_index is not None and index > failed_queue_index)):
            continue
        job.status = "failed"
        job.error = skip_error
        job.progress = 0.0
        failed.append(str(getattr(job, "job_id", "") or ""))
    return failed


def apply_job_outcomes(project, outcomes, asset_id_remap=None) -> list[str]:
    """Apply a run's job outcomes to ``project`` by id; returns the ids applied.

    Each outcome is ``{job_id, run_key, status: "completed" | "failed", error,
    result_asset_id}``. It applies only under `outcome_applies`: a job that is gone,
    no longer ``running`` or leased by another open run is left as it is. A failure
    also fails the batch's later ``pending`` jobs, each rechecked on ``project``.
    Mutates only those job records.
    """
    remap = asset_id_remap or {}
    jobs = {getattr(job, "job_id", ""): job for job in getattr(project, "generation_queue", []) or []}
    applied = []
    for outcome in outcomes or []:
        if not isinstance(outcome, dict):
            continue
        job_id = str(outcome.get("job_id") or "")
        status = str(outcome.get("status") or "")
        job = jobs.get(job_id) if job_id else None
        if status not in ("completed", "failed") or job_id in applied:
            continue
        if not outcome_applies(project, job, str(outcome.get("run_key") or "")):
            logger.info("Queue %s for %s skipped: the job is %s on the project%s", status, job_id,
                        _status(job) if job is not None else "gone",
                        " and leased by another run" if job is not None and _status(job) == "running" else "")
            continue
        if status == "completed":
            result_asset_id = str(outcome.get("result_asset_id") or "")
            job.status = "completed"
            job.progress = 1.0
            job.error = ""
            job.completed_at = str(outcome.get("completed_at") or "") or datetime.now().isoformat()
            job.result_asset_id = remap.get(result_asset_id, result_asset_id)
        else:
            job.status = "failed"
            job.error = str(outcome.get("error") or "")
            job.progress = 0.0
            job.completed_at = ""
            job.result_asset_id = ""
            fail_later_batch_siblings(project, job)
        applied.append(job_id)
    return applied


def _project_root_exists(project_dir: str) -> bool:
    return os.path.isfile(os.path.join(str(project_dir or ""), "project.json"))


def claim_queue_job(project_dir: str, candidate_ids, *, run_key: str = "", first=None,
                    attempts: int = 3, live_out: list | None = None) -> tuple[str, str]:
    """Claim the first of ``candidate_ids`` that is ``pending`` on the live project.

    ``candidate_ids`` are the ``pending`` and ``running`` jobs of the model the Editor
    read, in its order. Each attempt reads live (``first``, a model of the live
    project, stands in for the first read; never a pinned model), returns to
    ``pending`` every ``running`` job no open run in this process leases (a run that
    never finished), then flips the first candidate still ``pending`` to ``running``
    and saves against the version it read. The lease is taken before the save, so a
    saved claim always has a run to return it; a save that did not land drops it
    again. Returns ``(job_id, base)``, ``base`` being the live version the claim was
    made against, or ``("", "")`` when no candidate is left.

    Raises the last `ProjectVersionConflict` after ``attempts`` conflicts,
    `ProjectBusyError` at once, and ``FileNotFoundError`` when the project is gone.

    ``live_out``, when given, receives the live model of the attempt that decided: the
    saved claim, or the read that found no candidate. A pinned run joins new takes
    from it (`run_takes.join_new_takes`) instead of reading live again.
    """
    candidates = [str(job_id) for job_id in candidate_ids or [] if job_id]
    if not candidates:
        return "", ""
    last_conflict = None
    for attempt in range(max(1, int(attempts))):
        live = first if attempt == 0 and first is not None else load_project(project_dir)
        if getattr(live, "_sonder_run_pin", None) is not None:
            raise ValueError("a queue claim must read the live project, never a pin")
        # Always a precondition: `""` is "this project has no version yet", and the
        # claim gives it its first one (a versionless project is never refused).
        base = str(getattr(live, "modified_at", "") or "")
        queue = getattr(live, "generation_queue", []) or []
        for job in queue:
            if _status(job) == "running" and not sdk_runs.lease_holder(project_dir, job.job_id):
                job.status = "pending"
                job.error = ""
                job.progress = 0.0
        by_id = {getattr(job, "job_id", ""): job for job in queue}
        target = next((by_id[job_id] for job_id in candidates
                       if job_id in by_id and _status(by_id[job_id]) == "pending"), None)
        if target is None:
            if live_out is not None:
                live_out.append(live)
            return "", ""
        target.status = "running"
        target.error = ""
        target.progress = 0.0
        target.base_modified_at = base
        leased = bool(run_key) and sdk_runs.take_lease(run_key, project_dir, target.job_id)
        try:
            save_project(live, expected_modified_at=base)
        except ProjectVersionConflict as exc:
            # The claim was not saved; a lease left on it could keep a job someone
            # else returned or claimed meanwhile from being reset.
            if leased:
                sdk_runs.drop_lease(run_key, project_dir, target.job_id)
            last_conflict = exc
            continue
        except ProjectBusyError:
            # Another process held the project, so nothing was saved.
            if leased:
                sdk_runs.drop_lease(run_key, project_dir, target.job_id)
            raise
        except FileNotFoundError:
            # Another file can follow the commit, so its lease stays; a removed
            # project saved nothing and leaves no job to return.
            if leased and not _project_root_exists(project_dir):
                sdk_runs.drop_lease(run_key, project_dir, target.job_id)
            raise
        if live_out is not None:
            live_out.append(live)
        return target.job_id, base
    raise last_conflict


def fail_queue_job(project_dir: str, job_id: str, error: str, *, run_key: str = "",
                   attempts: int = 3) -> bool:
    """Mark ``job_id`` failed on the live project, by id, with its later batch siblings.

    Applies under `outcome_applies` on each fresh read, and settles the job's lease
    once the save landed (or once the job turned out to be gone, or another run's).
    Returns whether the failure was written. Retries a conflict or a busy project;
    raises the last after ``attempts``, and ``FileNotFoundError`` when the project is
    gone (its lease settled: nothing is left to return).
    """
    job_id = str(job_id or "")
    if not job_id:
        return False
    outcome = {"job_id": job_id, "run_key": run_key, "status": "failed", "error": str(error)}
    last_exc = None
    for _attempt in range(max(1, int(attempts))):
        try:
            live = load_project(project_dir)
            base = str(getattr(live, "modified_at", "") or "")
            if not apply_job_outcomes(live, [outcome]):
                return False
            save_project(live, expected_modified_at=base)
        except (ProjectVersionConflict, ProjectBusyError) as exc:
            last_exc = exc  # nothing was saved: the same write again on a fresh read
            continue
        except FileNotFoundError:
            # A removed project has no job left to mark or return, so no lease on it
            # may outlive it, whoever holds it. Another missing file can follow the
            # commit: the lease stays.
            if not _project_root_exists(project_dir):
                sdk_runs.settle_lease(project_dir, job_id)
            raise
        if _ours(project_dir, job_id, run_key):
            sdk_runs.settle_lease(project_dir, job_id)
        return True
    raise last_exc


def _ours(project_dir: str, job_id: str, run_key: str) -> bool:
    """Whether settling this job's lease drops nothing another open run holds."""
    holder = sdk_runs.lease_holder(project_dir, job_id)
    return not holder or holder == str(run_key or "")
