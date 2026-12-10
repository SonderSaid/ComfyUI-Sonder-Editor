import json
import os
import logging
import hashlib
import math
import random
import re
import shutil
import subprocess
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime

import cv2
import numpy as np
import torch
import folder_paths

from PIL import Image

from ..server.timeline_state import ClipReference, Asset, LaneConfig, AudioTrack, classify_asset_path
from ..server.lane_registry import allocate_take_lane
from ..server.take_placement import calculate_take_placement
from ..server.timeline_state import effective_scene_fps
from ..server import comfy_idle, external_links
from ..server.atomic_io import atomic_replace
from ..server.project_file_lock import ProjectBusyError
from ..server.project_manager import ProjectVersionConflict, load_project, save_project
from ..server.path_security import (
    PathSecurityError,
    log_path_quarantine,
    normalize_project_relative_path,
    path_within,
    project_bridge_path,
    project_bridge_root,
    project_cache_path,
    project_media_path,
    project_media_root,
    resolve_under_root,
    safe_route_token,
)
from ..server.project_commit import (
    GENERATED_SAVE_BUSY_SECONDS,
    _copy_generated_asset_registration,
    _remap_generation_params,
    _same_path_placeholder_can_upgrade,
    created_ids_since,
    outcome_applies,
    retry_while_busy,
    save_generated_project,
    snapshot_item_ids,
)
from .metadata_collector import TRACKED_METADATA_CONTEXT_KEY, collector_chain_for_consumer
from .prompt_once import run_once_per_prompt
from .cache_policy import ALWAYS_RUNS, CACHEABLE, PER_RUN, TAKES_PROJECT
from ..server.controls_snapshot import FULL_TEXT_KEY, MODES_DISPLAY_TYPE, controls_capture, modes_section
from ..server.json_text import dumps_utf8, scrub as json_text_scrub
from ..server.prompt_graph import downstream_set
from ..server.color_correction import (
    COLOR_DRIFT_METADATA_KEY,
    fit_drift_correction,
    iter_transform_tensor_to_uint8_frames,
    transform_tensor_to_uint8_frames,
)
from ..server.guide_collision import check_frame_count_excess
from ..server.session_registry import record_diag_event, schedule_project_event
from ..server import sdk_runs
from ..server import run_scope
from ..server.media_helpers import (
    CUSTOM_AUDIO_CODEC_OPTIONS,
    CUSTOM_CONTAINER_OPTIONS,
    CUSTOM_ENCODER_PRESET_OPTIONS,
    CUSTOM_OUTPUT_KIND_OPTIONS,
    CUSTOM_OUTPUT_KIND_PNG_SEQUENCE,
    CUSTOM_OUTPUT_KIND_VIDEO,
    CUSTOM_PIX_FMT_OPTIONS,
    CUSTOM_SAVE_VIDEO_PRESET,
    CUSTOM_VIDEO_CODEC_OPTIONS,
    CROP_POSITIONS,
    DEFAULT_CROP_POSITION,
    DEFAULT_FIT_MODE,
    DEFAULT_SAVE_VIDEO_PRESET,
    FIT_MODES,
    MediaProbeError,
    SAVE_VIDEO_PRESET_ORDER,
    SAVE_VIDEO_PRESETS,
    encode_video,
    discard_audio_file,
    extract_embedded_workflow_metadata,
    get_ffmpeg_path,
    image_batch_geometry,
    iter_tensor_to_uint8_frames,
    metadata_for_save_preset,
    normalize_save_preset,
    output_extension_for_custom_options,
    output_extension_for_preset,
    probe_media_metadata,
    resolve_custom_export_options,
    save_video_encode_timeout_seconds,
    tensor_mode_for_preset,
    tensor_to_uint8_frames,
    write_audio_wav,
    write_png,
)

logger = logging.getLogger("sonder_editor")

BRIDGE_SCAN_SIDECAR = "_scan.json"
SAVE_PRESET_TOOLTIP = "Preset choices: " + " | ".join(
    f"{preset}: {SAVE_VIDEO_PRESETS[preset].get('description', '')}"
    for preset in SAVE_VIDEO_PRESET_ORDER
)
BRIDGE_STALE_DIR_TTL_SEC = 24 * 60 * 60
BRIDGE_PREVIEW_GRACE_SEC = 60.0
BRIDGE_POLL_INTERVAL_SEC = 0.25
BRIDGE_IDLE_SETTLE_SEC = 1.0
BRIDGE_FALLBACK_MIN_WAIT_SEC = 5.0
BRIDGE_MAX_WAIT_SEC = 60 * 60

_BRIDGE_REGISTRY_LOCK = threading.Lock()
_BRIDGE_REGISTRY = {}
_BRIDGE_PROMPT_WATCHERS = {}
_BRIDGE_PREVIEW_CLEANUP_TIMERS = {}
_BRIDGE_PROMPT_KEY_BY_OBJECT_ID = {}
_BRIDGE_PROMPT_OBJECT_IDS_BY_KEY = {}
_BRIDGE_PROMPT_QUEUE_HOOK_LOCK = threading.Lock()
_BRIDGE_HOOKED_PROMPT_QUEUE_ID = None


def _normalize_asset_folder(folder: str) -> str:
    return str(folder or "").strip().replace("\\", "/").strip("/")


def _ensure_asset_folder_metadata(project, folder: str) -> None:
    normalized = _normalize_asset_folder(folder)
    if not normalized:
        return
    existing = {
        _normalize_asset_folder(entry)
        for entry in project.metadata.get("asset_folders", [])
        if _normalize_asset_folder(entry)
    }
    if normalized in existing:
        return
    existing.add(normalized)
    project.metadata["asset_folders"] = sorted(existing)


def _copy_execution_context(project) -> dict:
    context = getattr(project, "_execution_context", None) or {}
    return dict(context) if isinstance(context, dict) else {}


def _job_outcome(queue_job_id: str, run_key: str, status: str, *, error: str = "", result_asset_id: str = ""):
    """One job outcome for `save_generated_project` (``[]`` without a job id).

    A save never marks its job on the model it was handed, which may be a run's pin
    whose job is still ``pending``: the outcome is applied to the live project by id at
    the commit (Run cutoff Phase 2). ``run_key`` is the trusted key of the run that
    leased the job, ``""`` when untrusted (then it applies only to an unleased job).
    """
    if not queue_job_id:
        return []
    return [{"job_id": str(queue_job_id), "run_key": str(run_key or ""), "status": status,
             "error": str(error or ""), "result_asset_id": str(result_asset_id or "")}]


def _build_take_proxy(committed_project, asset_id: str) -> None:
    """A Save Video output that the browser cannot play gets its proxy before the node
    returns, from the committed file (``proxy_media.ProxyWorker.build_inline``). A
    ComfyUI interrupt or a failure hands it to the background worker; the take itself
    never fails because of its proxy."""
    try:
        from ..server import proxy_media

        remap = getattr(committed_project, "_asset_id_remap", {}) or {}
        committed_id = remap.get(asset_id, asset_id)
        try:
            import comfy.model_management as model_management

            interrupted = model_management.processing_interrupted
        except Exception:
            interrupted = lambda: False
        bar = {}

        def progress(done: int, total: int) -> None:
            try:
                if "pbar" not in bar:
                    import comfy.utils

                    bar["pbar"] = comfy.utils.ProgressBar(max(1, int(total)))
                bar["pbar"].update_absolute(int(done))
            except Exception:
                pass

        proxy_media.worker().build_inline(committed_project.project_dir, committed_id,
                                          interrupted=interrupted, progress=progress)
    except Exception:
        logger.warning("Take proxy step failed; the take is saved", exc_info=True)


def _save_generated_project(project, base_modified_at: str = "", created_ids=None, auto_placement_ids=None,
                            job_outcomes=None):
    # The run's base, `""` included: a versionless base is a precondition, never a bare
    # save (a recovered orphan bridge carries `""` and merges onto the current version).
    committed = save_generated_project(
        project, str(base_modified_at or ""), created_ids, auto_placement_ids=auto_placement_ids,
        job_outcomes=job_outcomes)
    # Leases settle only after the commit, and only for outcomes it applied: settling
    # first would leave a job `running` on disk with no lease if the save failed.
    for job_id in getattr(committed, "_applied_job_ids", None) or []:
        sdk_runs.settle_lease(getattr(project, "project_dir", ""), job_id)
    return committed


def _note_saved_to_project(run_key, committed, *, placed=(), gallery=()) -> None:
    """Tell the run's open record its output reached the project, and at which version.

    The version lets a later reader tell the run's own commit from edits made
    after it. ``placed`` and ``gallery`` name what the save did per output (see
    ``sdk_runs.note_saved_to_project``); run notifications word the outcome from
    them. Silent without a trusted key.
    """
    if getattr(committed, "_generated_commit_noop", False):
        return  # the commit found nothing of this run's left to write (Run cutoff Phase 2)
    if run_key:
        sdk_runs.note_saved_to_project(run_key, str(getattr(committed, "modified_at", "") or ""),
                                       placed=placed, gallery=gallery)


def _take_on_committed_timeline(committed, scene_id: str, auto_placement_ids) -> bool:
    """Whether the committed project's scene holds one of this save's automatic
    placements. The merge drops a produced scene's items when the scene is gone
    (``project_commit._merge_generated_outputs``), so placed is read after the
    commit, never from what the run built."""
    ids = auto_placement_ids or {}
    clip_ids, track_ids = set(ids.get("clips") or ()), set(ids.get("audio") or ())
    if committed is None or not scene_id or not (clip_ids or track_ids):
        return False
    try:
        scene = committed.get_scene(scene_id)
    except Exception:
        return False
    if scene is None:
        return False
    return (any(getattr(clip, "clip_id", "") in clip_ids for clip in getattr(scene, "clips", None) or [])
            or any(getattr(track, "track_id", "") in track_ids for track in getattr(scene, "audio_tracks", None) or []))


def _bridge_output_ids(staged_entries) -> list[str]:
    """A Save Bridge commit's outputs: one per staged file, by its staged asset id
    (before any ``asset_id_remap``, so the per-entry fallback names the same keys)."""
    return [str(getattr(item.get("asset"), "asset_id", "") or "")
            for staged in staged_entries for item in staged.get("items") or []]


EDITOR_EXPORT_SCHEMA_VERSION = "1.0"


def _json_clone(value):
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return value


def _json_dumps_compact(value) -> str:
    # UTF-8-safe: a lone surrogate in the prompt used to fail the whole save at
    # the embedded-metadata write (Hardening Phase 10).
    return dumps_utf8(value, separators=(",", ":"), default=str)


def _public_execution_context(context: dict) -> dict:
    return {
        str(key): _json_clone(value)
        for key, value in dict(context or {}).items()
        if not str(key).startswith("_")
    }


def _produced_by_metadata() -> dict:
    return {
        "tool": "sonder-editor",
        "version": "",
        "comfyui_version": "",
    }


def _tracked_metadata_from_context(context: dict, prompt=None, consumer_unique_id=None, controls_consumers=None,
                                   asset_only=None) -> list:
    """The collector chain plus Controls at run. ``asset_only``, a dict, receives
    what belongs on the asset alone (``FULL_TEXT_KEY``), never in this list."""
    chain = collector_chain_for_consumer(context, prompt, consumer_unique_id)
    tracked = [_json_clone(item) for item in chain if isinstance(item, dict)]
    consumers = controls_consumers if controls_consumers is not None else (
        [consumer_unique_id] if consumer_unique_id not in (None, "") else [])
    if isinstance(prompt, dict) and consumers and not any(str(key) in prompt for key in consumers):
        # A save created by node expansion has a UNIQUE_ID outside the submitted prompt.
        logger.debug("Controls provenance skipped: consumer %s is not in the prompt", consumers[0])
    try:
        snapshot, full_text = controls_capture(prompt, consumers, tracked=tracked)
    except Exception:
        # Provenance must never fail a save.
        logger.warning("Could not record the run's Controls in provenance", exc_info=True)
        snapshot, full_text = None, None
    if snapshot is not None:
        tracked.append(snapshot)
    if full_text is not None and isinstance(asset_only, dict):
        asset_only[FULL_TEXT_KEY] = full_text
    return tracked


def _modes_section_for_save(prompt):
    """The Modes at run section for this run's saved assets, or ``None``.
    Provenance must never fail a save."""
    try:
        from ..server import run_feedback
        from ..server.controls_snapshot import declares_categories
        # Wait for a record only when the workflow declares categories: most
        # runs have none. A Sonder App's own categories are attached at bind,
        # so they are read without waiting either way.
        declared = declares_categories(prompt)
        rows = run_feedback.modes_for_save(prompt, run_feedback.MODES_SAVE_WAIT_SEC if declared else 0)
        return modes_section(prompt, rows, declared=declared)
    except Exception:
        logger.warning("Could not record the run's Modes in provenance", exc_info=True)
        return None


def _bridge_modes_run(prompt) -> dict:
    """What a Save Bridge needs to record Modes at finalization: the run's id
    and whether its manifest declares categories (the prompt is gone by then)."""
    try:
        from ..server import run_feedback
        from ..server.controls_snapshot import declares_categories
        prompt_id = run_feedback.prompt_id_for(prompt)
        # The record as it stands now is the fallback: by a late (watcher)
        # finalization the run's record may already be pruned.
        return {"prompt_id": prompt_id, "declared": declares_categories(prompt),
                "rows": run_feedback.modes_of(prompt_id) if prompt_id else None}
    except Exception:
        logger.warning("Could not note the run for its Modes provenance", exc_info=True)
        return {"prompt_id": "", "declared": False, "rows": None}


def _bridge_modes_section(entry: dict):
    run = entry.get("modes_run") if isinstance(entry.get("modes_run"), dict) else {}
    try:
        from ..server import run_feedback
        rows = run_feedback.modes_of(run.get("prompt_id")) if run.get("prompt_id") else None
        if rows is None and isinstance(run.get("rows"), list):
            rows = run["rows"]
        return modes_section(None, rows, declared=run.get("declared") is True)
    except Exception:
        logger.warning("Could not record the run's Modes in provenance", exc_info=True)
        return None


def _bridge_asset_params(generation_params: dict, modes_at_run, *, keep_full_text: bool) -> dict:
    """One registered Bridge file's params: Modes at run added, the Controls'
    full text kept only on the entry's first file (as a PNG sequence keeps it on
    frame 1: each file is its own cold component), and scrubbed so a lone
    surrogate in the run's text never reaches durable data."""
    params = dict(generation_params)
    if isinstance(params.get("editor_export"), dict):
        params["editor_export"] = _with_modes_at_run(params["editor_export"], modes_at_run)
    if not keep_full_text:
        params.pop(FULL_TEXT_KEY, None)
    return json_text_scrub(params)


def _with_modes_at_run(editor_export: dict, section) -> dict:
    """A copy of ``editor_export`` with the Modes section after its other
    sections; the input (shared with the file's metadata) is never changed."""
    if not section or not isinstance(editor_export, dict):
        return editor_export
    export = dict(editor_export)
    export["tracked_metadata"] = [*(export.get("tracked_metadata") or []), section]
    return export


def _workflow_from_extra_pnginfo(extra_pnginfo):
    if isinstance(extra_pnginfo, dict) and isinstance(extra_pnginfo.get("workflow"), dict):
        return extra_pnginfo.get("workflow")
    return None


def _workflow_digest(workflow) -> str:
    if workflow is None:
        return ""
    try:
        # UTF-8-safe: the canvas workflow repeats the prompt's text, so a lone
        # surrogate there used to fail the save here (Hardening Phase 10).
        # Every other workflow hashes to the same digest as before.
        payload = dumps_utf8(workflow, sort_keys=True, default=str)
    except Exception:
        payload = json_text_scrub(str(workflow))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _compact_editor_export(project, context: dict, *, has_embedded_workflow=False, workflow=None, prompt=None, consumer_unique_id=None, controls_consumers=None, asset_only=None) -> dict:
    """``asset_only``, a dict, receives params that belong on the asset alone
    (the Controls' full text), never in this export, the file or clip copies."""
    export = {
        "schema_version": EDITOR_EXPORT_SCHEMA_VERSION,
        # Additive fields stay at schema 1.0; bump only for shape-breaking changes.
        "produced_by": _produced_by_metadata(),
        "exported_at": datetime.now().isoformat(),
        "project_name": getattr(project, "name", ""),
        "scene_id": str(context.get("scene_id") or ""),
        "scene_name": str(context.get("scene_name") or ""),
        "tracked_metadata": _tracked_metadata_from_context(context, prompt, consumer_unique_id, controls_consumers,
                                                           asset_only=asset_only),
        "has_embedded_workflow": bool(has_embedded_workflow),
    }
    digest = _workflow_digest(workflow) if has_embedded_workflow else ""
    if digest:
        export["workflow_sha256"] = digest
    manifest = context.get("guide_injection") if isinstance(context, dict) else None
    if isinstance(manifest, dict) and (
        int(manifest.get("collision_count", 0) or 0) > 0
        or int(manifest.get("driver_driver_collision_count", 0) or 0) > 0
    ):
        detected = [
            {
                "guide_id": str(entry.get("guide_id") or ""),
                "from": int(entry.get("original_local_idx", 0) or 0),
                "to": int(entry.get("effective_local_idx", 0) or 0),
                "collided_with": str(entry.get("collided_with") or ""),
            }
            for entry in (manifest.get("entries") or [])
            if isinstance(entry, dict) and entry.get("collided") is True
        ]
        enabled = manifest.get("auto_offset_enabled") is True
        export["guide_collision"] = {
            "enabled": enabled,
            "applied": detected if enabled else [],
            "detected": detected,
            "driver_driver_collision_count": int(manifest.get("driver_driver_collision_count", 0) or 0),
            "predicted_unresolved": manifest.get("predicted_unresolved") is True,
        }
    return export


def _guide_bleed_check_from_context(context: dict, project_id: str = "") -> dict:
    manifest = context.get("guide_injection") if isinstance(context, dict) else None
    if not isinstance(manifest, dict):
        return {"armed": False}
    constraint = manifest.get("frame_constraint")
    constraint = constraint if isinstance(constraint, dict) else {}
    return {
        "armed": manifest.get("predicted_unresolved") is True,
        "expected_frame_count": int(manifest.get("frame_count", context.get("frame_count", 0)) or 0),
        "step": int(constraint.get("step", 1) or 1),
        "max_excess_latents": int(manifest.get("max_excess_latents", 0) or 0),
        "guide_ids": [
            str(entry.get("guide_id") or "") for entry in (manifest.get("entries") or [])
            if isinstance(entry, dict) and entry.get("collided") is True
        ],
        "project_id": str(project_id or ""),
    }


def _record_guide_bleed_if_needed(check: dict, actual_frame_count: int, path: str) -> bool:
    if not isinstance(check, dict) or check.get("armed") is not True:
        return False
    expected = int(check.get("expected_frame_count", 0) or 0)
    actual = int(actual_frame_count or 0)
    if not check_frame_count_excess(
        expected, actual, int(check.get("step", 1) or 1),
        int(check.get("max_excess_latents", 0) or 0),
    ):
        return False
    details = {
        "path": str(path or ""),
        "expected_frame_count": expected,
        "actual_frame_count": actual,
        "excess_frames": actual - expected,
        "guide_ids": list(check.get("guide_ids") or []),
    }
    logger.warning("guide bleed suspected: %s", details)
    record_diag_event(
        "guide_bleed_suspected",
        project_id=str(check.get("project_id") or ""),
        **details,
    )
    return True


def _bridge_generation_params(project, context: dict, prompt=None, consumer_unique_id=None) -> dict:
    # The Bridge's generation branch feeds the external save nodes that take
    # its outputs, directly or through other nodes, not the Bridge itself:
    # Controls relevance starts from all of them. Files are registered without
    # saying which save wrote them, so several saves give every file the union.
    # Only the saves this execution runs: a partial run leaves the others out.
    bridge_key = str(consumer_unique_id or "")
    scope = run_scope.for_prompt(prompt)
    downstream = sorted(key for key in downstream_set(prompt, bridge_key) if scope is None or key in scope)
    controls_consumers = [bridge_key, *downstream] if bridge_key else []
    asset_only = {}
    params = {
        "scene_id": str((context or {}).get("scene_id") or ""),
        "scene_name": str((context or {}).get("scene_name") or ""),
        "editor_export": _compact_editor_export(
            project,
            context,
            has_embedded_workflow=False,
            workflow=None,
            prompt=prompt,
            consumer_unique_id=consumer_unique_id,
            controls_consumers=controls_consumers,
            asset_only=asset_only,
        ),
    }
    # Each registered file is its own asset, so each keeps the full text.
    params.update(asset_only)
    return params


def _generation_params_with_detected_workflow(generation_params: dict, file_path: str) -> dict:
    params = dict(generation_params or {})
    editor_export = params.get("editor_export")
    if not isinstance(editor_export, dict):
        return params
    workflow = extract_embedded_workflow_metadata(file_path)
    if not isinstance(workflow, dict):
        return params
    updated_export = dict(editor_export)
    updated_export["has_embedded_workflow"] = True
    digest = _workflow_digest(workflow)
    if digest:
        updated_export["workflow_sha256"] = digest
    params["editor_export"] = updated_export
    return params


def _file_metadata_payload(prompt, workflow, editor_export: dict) -> dict[str, str]:
    file_editor_export = dict(editor_export)
    if prompt is not None:
        file_editor_export["prompt"] = _json_clone(prompt)
    if workflow is not None:
        file_editor_export["workflow"] = _json_clone(workflow)
    payload = {"editor_export": _json_dumps_compact(file_editor_export)}
    if prompt is not None:
        payload["prompt"] = _json_dumps_compact(prompt)
    if workflow is not None:
        payload["workflow"] = _json_dumps_compact(workflow)
    return payload


def _require_project_media_root(project) -> str:
    media_dir = project_media_root(project)
    if not media_dir:
        raise ValueError("Invalid project media directory")
    os.makedirs(media_dir, exist_ok=True)
    return media_dir


def _project_media_file(project, filename: str, *, purpose: str) -> tuple[str, str]:
    rel_path = os.path.join("media", filename)
    abs_path = project_media_path(project, filename, purpose=purpose)
    if not abs_path:
        raise ValueError(f"Invalid {purpose}")
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    return rel_path, abs_path


def _project_thumbnail_path(project, asset_id: str, *, purpose: str = "generated thumbnail path") -> str:
    try:
        safe_id = safe_route_token(asset_id, "asset id")
    except PathSecurityError as exc:
        log_path_quarantine(
            purpose=purpose,
            path=str(asset_id or ""),
            root=getattr(project, "project_dir", "") or "",
            reason=str(exc),
        )
        return ""
    thumb_path = project_cache_path(
        project,
        os.path.join("thumbnails", f"{safe_id}.png"),
        purpose=purpose,
    )
    if thumb_path:
        os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
    return thumb_path

_BRIDGE_SANITIZE_PATTERN = re.compile(r"[^A-Za-z0-9_-]+")


def _sanitize_bridge_component(value: str) -> str:
    replaced = _BRIDGE_SANITIZE_PATTERN.sub("_", str(value or ""))
    while "__" in replaced:
        replaced = replaced.replace("__", "_")
    return replaced.strip("_")


def _safe_output_stem(value: str, fallback: str = "output") -> str:
    return (_sanitize_bridge_component(value) or fallback)[:120]


def _safe_bridge_dir_name(prompt_key: str, bridge_node_id: str) -> str:
    prompt_part = _safe_output_stem(prompt_key, "prompt")
    node_part = _safe_output_stem(bridge_node_id, "bridge")
    try:
        return safe_route_token(f"{prompt_part}_{node_part}", "bridge directory")
    except PathSecurityError:
        return f"prompt_{uuid.uuid4().hex[:8]}_bridge"


def _safe_extension_from_filename(filename: str) -> str:
    _stem, ext = os.path.splitext(os.path.basename(str(filename or "")))
    if not ext:
        return ""
    ext = re.sub(r"[^A-Za-z0-9.]+", "_", ext)
    if ext in {"", "."}:
        return ""
    return ext[:32]


def _build_bridge_naming_stem(project, context: dict, prefix: str) -> str:
    parts: list[str] = []
    prefix_part = _sanitize_bridge_component(prefix)
    if prefix_part:
        parts.append(prefix_part)
    project_part = _sanitize_bridge_component(getattr(project, "name", "") or "")
    parts.append(project_part or "bridge")
    scene_name = context.get("scene_name", "") if isinstance(context, dict) else ""
    scene_part = _sanitize_bridge_component(scene_name)
    if scene_part:
        parts.append(scene_part)
    parts.append(datetime.now().strftime("%Y%m%d-%H%M%S"))
    return "_".join(parts)


def _safe_bridge_relpath(path: str, root: str) -> str:
    rel_path = os.path.relpath(os.path.realpath(path), os.path.realpath(root)).replace("\\", "/")
    return normalize_project_relative_path(rel_path)


def _strict_realpath_within(parent: str, child: str) -> bool:
    """Contain bridge scans by real paths even when external-link trust is enabled.

    Bridge output is machine-managed. A planted directory junction there must never be
    walked into or moved from, so this deliberately does not use path_security.path_within.
    """
    try:
        parent_real = os.path.normcase(os.path.realpath(str(parent or "")))
        child_real = os.path.normcase(os.path.realpath(str(child or "")))
        return os.path.commonpath([parent_real, child_real]) == parent_real
    except (OSError, ValueError):
        return False


def _write_bridge_sidecar(
    bridge_dir: str,
    existed: list[str],
    *,
    preview_expires_at: float | None = None,
) -> None:
    sidecar_path = resolve_under_root(
        bridge_dir,
        BRIDGE_SCAN_SIDECAR,
        purpose="bridge scan sidecar",
    )
    if not sidecar_path:
        raise ValueError("Invalid bridge sidecar path")

    payload = {"existed": sorted(set(existed))}
    if preview_expires_at is not None:
        expires_at = float(preview_expires_at)
        if not math.isfinite(expires_at) or expires_at <= 0:
            raise ValueError("Invalid bridge preview expiry")
        payload["preview_expires_at"] = expires_at

    temp_name = f".{BRIDGE_SCAN_SIDECAR}.{uuid.uuid4().hex}.tmp"
    temp_path = resolve_under_root(
        bridge_dir,
        temp_name,
        purpose="bridge scan sidecar temp",
    )
    if not temp_path:
        raise ValueError("Invalid bridge sidecar temp path")
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temp_path, sidecar_path)
    except Exception:
        try:
            if os.path.isfile(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        raise


def _read_bridge_sidecar_payload(bridge_dir: str) -> dict:
    sidecar_path = resolve_under_root(
        bridge_dir,
        BRIDGE_SCAN_SIDECAR,
        purpose="bridge scan sidecar",
        must_exist=True,
        log=False,
    )
    if not os.path.isfile(sidecar_path):
        return {}
    try:
        with open(sidecar_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_bridge_sidecar(bridge_dir: str) -> set[str]:
    existed = _read_bridge_sidecar_payload(bridge_dir).get("existed", [])
    return {
        str(entry).replace("\\", "/").strip("/")
        for entry in existed
        if str(entry or "").strip()
    }


def _bridge_preview_expires_at(bridge_dir: str) -> float | None:
    raw_value = _read_bridge_sidecar_payload(bridge_dir).get("preview_expires_at")
    try:
        expires_at = float(raw_value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(expires_at) or expires_at <= 0:
        return None
    return expires_at


def _list_bridge_files(bridge_dir: str) -> list[str]:
    results = []
    bridge_real = os.path.realpath(str(bridge_dir or ""))
    if not os.path.isdir(bridge_real):
        return results
    for root, dirs, files in os.walk(bridge_real):
        kept_dirs = []
        for dirname in dirs:
            dir_path = os.path.join(root, dirname)
            try:
                if os.path.islink(dir_path) or external_links.is_reparse_child(root, dirname):
                    log_path_quarantine(
                        purpose="bridge output scan",
                        path=dir_path,
                        root=bridge_real,
                        reason="symlink directory skipped",
                    )
                    continue
                if not _strict_realpath_within(bridge_real, dir_path):
                    log_path_quarantine(
                        purpose="bridge output scan",
                        path=dir_path,
                        root=bridge_real,
                        reason="directory escapes bridge root",
                    )
                    continue
            except OSError:
                continue
            kept_dirs.append(dirname)
        dirs[:] = kept_dirs
        for filename in files:
            full_path = os.path.join(root, filename)
            try:
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    log_path_quarantine(
                        purpose="bridge output scan",
                        path=full_path,
                        root=bridge_real,
                        reason="non-regular file skipped",
                    )
                    continue
                if not _strict_realpath_within(bridge_real, full_path):
                    log_path_quarantine(
                        purpose="bridge output scan",
                        path=full_path,
                        root=bridge_real,
                        reason="file escapes bridge root",
                    )
                    continue
                rel_path = _safe_bridge_relpath(full_path, bridge_real).strip("/")
            except (OSError, PathSecurityError) as exc:
                log_path_quarantine(
                    purpose="bridge output scan",
                    path=full_path,
                    root=bridge_real,
                    reason=str(exc),
                )
                continue
            if rel_path == BRIDGE_SCAN_SIDECAR or (
                rel_path.startswith(f".{BRIDGE_SCAN_SIDECAR}.") and rel_path.endswith(".tmp")
            ):
                continue
            results.append(rel_path)
    return sorted(results)


def _latest_bridge_change_time(bridge_dir: str) -> float:
    bridge_real = os.path.realpath(str(bridge_dir or ""))
    latest = os.path.getmtime(bridge_real) if os.path.isdir(bridge_real) else 0.0
    for root, dirs, files in os.walk(bridge_real):
        kept_dirs = []
        for dirname in dirs:
            dir_path = os.path.join(root, dirname)
            try:
                if os.path.islink(dir_path) or external_links.is_reparse_child(root, dirname):
                    continue
                if not _strict_realpath_within(bridge_real, dir_path):
                    continue
                latest = max(latest, os.path.getmtime(dir_path))
            except OSError:
                continue
            kept_dirs.append(dirname)
        dirs[:] = kept_dirs
        for filename in files:
            path = os.path.join(root, filename)
            try:
                if os.path.islink(path) or not _strict_realpath_within(bridge_real, path):
                    continue
                latest = max(latest, os.path.getmtime(path))
            except OSError:
                continue
    return latest


def _cleanup_stale_bridge_dirs(project_dir: str) -> None:
    bridge_root = project_bridge_root(project_dir, must_exist=True)
    if not os.path.isdir(bridge_root):
        return
    now = time.time()
    cutoff = now - BRIDGE_STALE_DIR_TTL_SEC
    for entry in os.scandir(bridge_root):
        if not entry.is_dir(follow_symlinks=False):
            continue
        if external_links.is_reparse_child(bridge_root, entry.name):
            log_path_quarantine(
                purpose="stale bridge cleanup",
                path=entry.path,
                root=bridge_root,
                reason="reparse directory skipped",
            )
            continue
        target = os.path.abspath(entry.path) if external_links.is_enabled() else os.path.realpath(entry.path)
        if not path_within(bridge_root, target):
            log_path_quarantine(
                purpose="stale bridge cleanup",
                path=entry.path,
                root=bridge_root,
                reason="entry escapes bridge root",
            )
            continue
        preview_expires_at = _bridge_preview_expires_at(target)
        if preview_expires_at is not None:
            if preview_expires_at <= now:
                _cleanup_bridge_output_dir(project_dir, target)
            else:
                _schedule_bridge_preview_cleanup(project_dir, target, preview_expires_at)
            continue
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        recovered_stem = f"bridge_recovered_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        orphan_entry = {
            "project_dir": project_dir,
            "prompt_key": f"recovered_{uuid.uuid4().hex[:8]}",
            "bridge_node_id": "recovered",
            "bridge_dir": target,
            "prompt_key_source": "recovered",
            "target_folder": "",
            "mark_queue_complete": False,
            "queue_job_id": "",
            "prompt_text": "",
            "generation_params": {},
            "naming_stem": recovered_stem,
            "base_modified_at": "",
        }
        try:
            _finalize_bridge_entry(orphan_entry)
        except Exception:
            logger.exception("Failed to adopt stale bridge dir %s", target)
            if path_within(bridge_root, target):
                shutil.rmtree(target, ignore_errors=True)


def _build_bridge_output_paths(project, prompt_key: str, bridge_node_id: str, naming_stem: str) -> tuple[str, str]:
    bridge_name = _safe_bridge_dir_name(prompt_key, bridge_node_id)
    bridge_dir = project_bridge_path(project, bridge_name, purpose="bridge output directory")
    if not bridge_dir:
        raise ValueError("Invalid bridge output directory")
    import folder_paths as current_folder_paths

    bridge_path = os.path.abspath(bridge_dir) if external_links.is_enabled() else os.path.realpath(bridge_dir)
    stem = _safe_output_stem(naming_stem, "out")
    filename_prefix = ""
    output_root_raw = str(current_folder_paths.get_output_directory() or "")
    if output_root_raw:
        output_root = os.path.realpath(output_root_raw)
        if path_within(output_root, bridge_path):
            relative_dir = os.path.relpath(bridge_path, output_root).replace("\\", "/")
            try:
                relative_dir = normalize_project_relative_path(relative_dir)
            except PathSecurityError as exc:
                raise ValueError(f"Invalid bridge output prefix: {exc}") from exc
            filename_prefix = f"{relative_dir}/{stem}"
        else:
            logger.warning(
                "Bridge output directory %s is outside ComfyUI output root %s; native filename_prefix disabled",
                bridge_path,
                output_root,
            )
    return bridge_dir, filename_prefix


def _prepare_bridge_output_dir(project, prompt_key: str, bridge_node_id: str, naming_stem: str) -> tuple[str, str]:
    _cleanup_stale_bridge_dirs(project.project_dir)
    bridge_dir, filename_prefix = _build_bridge_output_paths(project, prompt_key, bridge_node_id, naming_stem)
    os.makedirs(bridge_dir, exist_ok=True)
    existed = _list_bridge_files(bridge_dir)
    _write_bridge_sidecar(bridge_dir, existed)
    return bridge_dir, filename_prefix


def _bridge_unique_media_name(media_dir: str, basename: str) -> str:
    stem, ext = os.path.splitext(basename)
    candidate = basename
    suffix = 1
    while os.path.lexists(os.path.join(media_dir, candidate)):
        candidate = f"{stem}_{suffix}{ext}"
        suffix += 1
    return candidate


def _unique_media_subfolder(media_dir: str, folder_name: str) -> str:
    stem = _sanitize_bridge_component(folder_name) or "output"
    candidate = stem
    suffix = 1
    while os.path.lexists(os.path.join(media_dir, candidate)):
        candidate = f"{stem}_{suffix}"
        suffix += 1
    return candidate


def _save_image_asset_thumbnail(project, asset: Asset, filepath: str) -> None:
    try:
        from ..server.thumbnail_service import ensure_thumbnail

        thumb_path = _project_thumbnail_path(project, asset.asset_id, purpose="image asset thumbnail path")
        if thumb_path:
            ensure_thumbnail("image", filepath, thumb_path)
    except Exception as exc:
        logger.warning("Failed to generate image thumbnail for %s: %s", filepath, exc)


def _save_custom_png_sequence(
    project,
    rgb_frames: np.ndarray,
    filename_prefix: str,
    metadata: dict,
    file_metadata: dict[str, str] | None = None,
) -> tuple[str, list[Asset]]:
    media_dir = _require_project_media_root(project)
    stem = _safe_output_stem(filename_prefix, "output")
    frame_count, h, w = rgb_frames.shape[:3]
    compression = int(metadata.get("custom_png_compression", 0) or 0)
    assets: list[Asset] = []

    if frame_count == 1:
        filename = _bridge_unique_media_name(media_dir, f"{stem}.png")
        rel_path, filepath = _project_media_file(project, filename, purpose="custom PNG output path")
        write_png(filepath, rgb_frames[0], compression=compression, metadata=file_metadata)
        asset = Asset(
            name=filename,
            asset_type="image",
            path=rel_path,
            width=w,
            height=h,
            frame_count=1,
            generation_params={
                **metadata,
                "image_sequence": False,
                "sequence_total": 1,
                "sequence_index": 1,
            },
        )
        project.add_asset(asset)
        _save_image_asset_thumbnail(project, asset, filepath)
        return filepath, [asset]

    folder_name = _unique_media_subfolder(media_dir, stem)
    folder_path = project_media_path(project, folder_name, purpose="custom PNG sequence folder")
    if not folder_path:
        raise ValueError("Invalid custom PNG sequence folder")
    os.makedirs(folder_path, exist_ok=True)
    _ensure_asset_folder_metadata(project, folder_name)

    for idx, frame in enumerate(rgb_frames, start=1):
        filename = f"{stem}_{idx:04d}.png"
        rel_path = os.path.join("media", folder_name, filename)
        filepath = project_media_path(project, os.path.join(folder_name, filename), purpose="custom PNG sequence frame")
        if not filepath:
            raise ValueError("Invalid custom PNG sequence frame path")
        write_png(filepath, frame, compression=compression, metadata=file_metadata if idx == 1 else None)
        frame_metadata = dict(metadata)
        editor_export = frame_metadata.get("editor_export")
        if idx != 1:
            # Frame 1 alone keeps the Controls' full text and Modes at run: each
            # frame is its own cold component, read on every load and save.
            frame_metadata.pop(FULL_TEXT_KEY, None)
        if idx != 1 and isinstance(editor_export, dict):
            editor_export = dict(editor_export)
            editor_export["has_embedded_workflow"] = False
            editor_export.pop("workflow_sha256", None)
            tracked = editor_export.get("tracked_metadata")
            if isinstance(tracked, list):
                editor_export["tracked_metadata"] = [
                    section for section in tracked
                    if not (isinstance(section, dict) and section.get("display_type") == MODES_DISPLAY_TYPE)]
            frame_metadata["editor_export"] = editor_export
        asset = Asset(
            name=filename,
            asset_type="image",
            path=rel_path,
            width=w,
            height=h,
            frame_count=1,
            folder=folder_name,
            generation_params={
                **frame_metadata,
                "image_sequence": True,
                "sequence_folder": folder_name,
                "sequence_total": frame_count,
                "sequence_index": idx,
            },
        )
        project.add_asset(asset)
        _save_image_asset_thumbnail(project, asset, filepath)
        assets.append(asset)
    return folder_path, assets


def _extract_bridge_asset_metadata(source_path: str, asset_type: str) -> dict:
    return probe_media_metadata(
        source_path,
        asset_type,
        strict=asset_type in {"video", "image", "audio"},
    )


def _load_prompt_server_instance():
    try:
        import importlib
        server_mod = importlib.import_module("server")
        prompt_server = getattr(server_mod, "PromptServer", None)
        return getattr(prompt_server, "instance", None) if prompt_server else None
    except Exception:
        return None


def _set_bridge_prompt_key_for_object(prompt_key: str, prompt) -> None:
    normalized_key = str(prompt_key or "").strip()
    if not normalized_key or not isinstance(prompt, dict):
        return
    object_id = id(prompt)
    with _BRIDGE_REGISTRY_LOCK:
        previous_key = _BRIDGE_PROMPT_KEY_BY_OBJECT_ID.get(object_id)
        if previous_key and previous_key != normalized_key:
            object_ids = _BRIDGE_PROMPT_OBJECT_IDS_BY_KEY.get(previous_key)
            if isinstance(object_ids, set):
                object_ids.discard(object_id)
                if not object_ids:
                    _BRIDGE_PROMPT_OBJECT_IDS_BY_KEY.pop(previous_key, None)
        _BRIDGE_PROMPT_KEY_BY_OBJECT_ID[object_id] = normalized_key
        _BRIDGE_PROMPT_OBJECT_IDS_BY_KEY.setdefault(normalized_key, set()).add(object_id)


def _looks_like_prompt_graph(value) -> bool:
    if not isinstance(value, dict):
        return False
    if any(key in value for key in ("_prompt_id", "prompt_id", "__prompt_id__", "__prompt_key__")):
        return True
    return any(
        isinstance(entry, dict) and ("class_type" in entry or "inputs" in entry)
        for entry in value.values()
    )


def _find_prompt_graph_in_structure(structure, seen=None):
    if _looks_like_prompt_graph(structure):
        return structure
    if seen is None:
        seen = set()
    marker = id(structure)
    if marker in seen:
        return None
    seen.add(marker)
    if isinstance(structure, dict):
        for value in structure.values():
            found = _find_prompt_graph_in_structure(value, seen)
            if found is not None:
                return found
    elif isinstance(structure, (list, tuple, set)):
        for value in structure:
            found = _find_prompt_graph_in_structure(value, seen)
            if found is not None:
                return found
    return None


def _extract_prompt_key_from_queue_get_result(result) -> tuple[str, dict | None]:
    prompt = _find_prompt_graph_in_structure(result)
    if isinstance(result, tuple):
        if len(result) >= 2 and isinstance(result[1], (str, int)) and str(result[1]).strip():
            return str(result[1]).strip(), prompt
        payload = result[0]
        if isinstance(payload, (tuple, list)) and len(payload) >= 2 and isinstance(payload[1], (str, int)) and str(payload[1]).strip():
            return str(payload[1]).strip(), prompt
    explicit = _extract_prompt_key_from_prompt(prompt)
    if explicit:
        return explicit, prompt
    return "", prompt


def _extract_prompt_key_from_task_done_call(args, kwargs) -> str:
    if isinstance(kwargs, dict):
        for key in ("item_id", "prompt_id", "task_id", "id"):
            value = kwargs.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
    if args:
        value = args[0]
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return ""


def _running_prompt_id(prompt_queue, args, kwargs) -> str:
    """The prompt id of the running item a ``task_done(item_id, ...)`` call finishes, or ""."""
    item_id = kwargs.get("item_id") if isinstance(kwargs, dict) and "item_id" in kwargs else (args[0] if args else None)
    try:
        running = getattr(prompt_queue, "currently_running", None)
        item = running.get(item_id) if isinstance(running, dict) else None
    except Exception:
        return ""
    if (isinstance(item, (tuple, list)) and len(item) > 1 and isinstance(item[1], (str, int))
            and not isinstance(item[1], bool)):
        return str(item[1])
    return ""


def _prompt_id_from_queue_get_result(result) -> str:
    """ComfyUI's ``get`` returns ``(item, item_id)``; ``item[1]`` is the prompt id."""
    if isinstance(result, tuple) and result and isinstance(result[0], (tuple, list)) and len(result[0]) >= 2:
        value = result[0][1]
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return str(value)
    return ""


def _status_from_task_done_call(args, kwargs):
    status = kwargs.get("status") if isinstance(kwargs, dict) else None
    if status is None and len(args) >= 3:
        status = args[2]
    return status


def _run_outcome(status) -> tuple[str, str, str]:
    """Classify a finished run and word the note a returned job carries.

    The note is written into ``project.json``, so it names only the node type,
    never an exception message that may hold a path.
    """
    messages = getattr(status, "messages", None) or []
    kinds = [message[0] for message in messages if isinstance(message, (list, tuple)) and message]
    if "execution_interrupted" in kinds:
        return "interrupted", "The run was interrupted before this job completed.", ""
    if str(getattr(status, "status_str", "") or "") == "error":
        node_type, detail = "", ""
        for message in messages:
            if (isinstance(message, (list, tuple)) and len(message) >= 2
                    and message[0] == "execution_error" and isinstance(message[1], dict)):
                node_type = str(message[1].get("node_type") or "")
                detail = ": ".join(str(message[1].get(key) or "").strip()
                                   for key in ("exception_type", "exception_message")).strip(": ")[:2000]
        where = f" in {node_type}" if node_type else ""
        return "error", f"The run failed{where} before this job completed.", detail
    return "success", "The run finished without completing this job.", ""


def _failed_node_type(status) -> str:
    """The class of the node a run failed in, as ``_run_outcome`` reads it (the last
    error message); never its exception text."""
    node_type = ""
    for message in getattr(status, "messages", None) or []:
        if (isinstance(message, (list, tuple)) and len(message) >= 2
                and message[0] == "execution_error" and isinstance(message[1], dict)):
            node_type = str(message[1].get("node_type") or "")
    return node_type


def _return_leased_job_to_pending(project_dir: str, job_id: str, note: str) -> bool:
    """Return a job its run left ``running`` to ``pending``, retrying contended saves."""
    for _attempt in range(3):
        project = load_project(project_dir)
        # Always a compare-and-swap: an empty version is the precondition "no version
        # yet", which this save turns into the project's first version.
        base_modified_at = str(getattr(project, "modified_at", "") or "")
        # Status lives on the root record; hydrating the job's frozen payload would
        # make this recovery path depend on that component being readable.
        job = next((item for item in getattr(project, "generation_queue", []) or []
                    if getattr(item, "job_id", "") == job_id), None)
        if job is None or (job.status or "pending").lower() != "running":
            return False
        if sdk_runs.lease_holder(project_dir, job_id):
            # The released run's record is closed, so any lease on the job is another
            # open run's: it claimed the job after this run let it go. Checked after
            # the read; a claim landing before this save makes the save conflict.
            return False
        job.status = "pending"
        job.progress = 0.0
        job.error = note
        try:
            save_project(project, expected_modified_at=base_modified_at)
            return True
        except (ProjectVersionConflict, ProjectBusyError):
            continue
    logger.warning("Could not return leased job %s to pending after contended saves", job_id)
    return False


def _release_prompt_run(prompt_key: str, status) -> None:
    """Close the run's release record, return any job it left running, announce it."""
    record = sdk_runs.close_release(prompt_key)
    if record is None:
        return
    outcome, note, detail = _run_outcome(status)
    returned = []
    for lease in record["leases"]:
        try:
            if _return_leased_job_to_pending(lease["project_dir"], lease["job_id"], note):
                returned.append(lease["job_id"])
        except Exception:
            logger.exception("Failed to return leased job %s to pending", lease.get("job_id"))
    if returned:
        logger.info("Run %s ended %s; returned leased job(s) %s to pending", prompt_key, outcome, returned)
    announced = set()
    run_token = sdk_runs.run_token_of(record)
    take_saved = bool(record.get("saved_to_project"))
    # What the saves did: outputs whose take is on the timeline, and outputs saved
    # to the Asset Gallery only. Run notifications word the outcome from these.
    placed_count, gallery_count = sdk_runs.saved_output_counts(record)
    # Run feedback's terminal record, from this one outcome, before run_finished.
    # It also reaches the bound run's projects, so a canvas run that failed before
    # its Editor executed still ends its notification.
    try:
        from ..server import run_feedback
        claimed = list(record.get("claimed_job_ids") or [])
        if record.get("claimed_job_id") and record["claimed_job_id"] not in claimed:
            claimed.append(record["claimed_job_id"])
        aliases = [alias for ids in record["projects"].values() for alias in ids] + list(record.get("token_project_ids") or [])
        # The note words a returned job ("… before this job completed"); a run that
        # returned none has nothing to say. The failing node is its own field.
        run_feedback.on_released(record.get("prompt_id", ""), outcome, note if returned else "", claimed, returned,
                                 take_saved, aliases, node_type=_failed_node_type(status),
                                 placed_count=placed_count, gallery_count=gallery_count)
    except Exception:
        logger.exception("Run feedback failed to end %s", prompt_key)

    def announce(alias, job_ids):
        announced.add(alias)
        schedule_project_event(alias, {
            "type": "run_finished",
            "project_id": alias,
            "prompt_id": record.get("prompt_id", ""),
            "outcome": outcome,
            "leased_job_ids": job_ids,
            "returned_job_ids": [job_id for job_id in returned if job_id in job_ids],
            "run_token": run_token,
            "take_saved": take_saved,
            "placed_count": placed_count,
            "gallery_count": gallery_count,
        })

    try:
        for project_dir, aliases in record["projects"].items():
            job_ids = [lease["job_id"] for lease in record["leases"] if lease["project_dir"] == project_dir]
            for alias in aliases:
                announce(alias, job_ids)
        # An SDK run that ended before its editor executed (an upstream failure, a
        # cancel) is still announced to the projects its token was registered for.
        for alias in record.get("token_project_ids", []):
            if alias not in announced:
                announce(alias, [])
    except Exception:
        logger.exception("Announcing run_finished for %s failed", prompt_key)
    # In-process listeners (the SDK runner) get one payload per run, on this
    # prompt-worker thread, even if announcing failed; notify_run_finished
    # isolates their own failures.
    sdk_runs.notify_run_finished({
        "prompt_id": record.get("prompt_id", ""),
        "outcome": outcome,
        "note": note,
        "detail": detail,
        "leased_job_ids": [lease["job_id"] for lease in record["leases"]],
        "claimed_job_id": record.get("claimed_job_id", ""),
        "returned_job_ids": returned,
        "run_token": run_token,
        # A save node of this run committed its output to the project: a branch
        # run that ends without one completed, but landed no take.
        "take_saved": take_saved,
        # Placed takes and gallery-only outputs: the App's run state follows them.
        "placed_count": placed_count,
        "gallery_count": gallery_count,
    })


def _roots_from_queue_get_result(result):
    """``outputs_to_execute`` (item[4]): the output nodes ComfyUI will run."""
    if isinstance(result, tuple) and result and isinstance(result[0], (tuple, list)) and len(result[0]) >= 5:
        roots = result[0][4]
        if isinstance(roots, (list, tuple, set, frozenset)):
            return roots
    return None


def _bind_queued_item(item) -> None:
    """Bind a queued prompt's run registrations to the id ComfyUI queued it under."""
    if not isinstance(item, (tuple, list)) or len(item) < 5:
        return
    prompt_id, prompt, extra_data, roots = item[1], item[2], item[3], item[4]
    extra_data = extra_data if isinstance(extra_data, dict) else {}
    pnginfo = extra_data.get("extra_pnginfo")
    workflow = pnginfo.get("workflow") if isinstance(pnginfo, dict) else None
    workflow_id = workflow.get("id") if isinstance(workflow, dict) else ""
    # The cutoff binding first, in its own guard: no early return of the receipts
    # pass, nor a failure in it, may skip it (Run Marks the Cutoff, H4). A stamp
    # left unbound fails the Editor's read rather than reading live.
    bound_cutoff = 0
    try:
        bound_cutoff = sdk_runs.bind_cutoff(prompt_id, prompt, str(extra_data.get("client_id") or ""))
    except Exception:
        logger.exception("Binding a queued prompt's cutoff stamp failed")
    if bound_cutoff:
        # The run pin worker (Part 2.3) takes the run's pin off this thread; it starts
        # once per process. Its own guard: a start failure is not a failed binding
        # (the read gate starts it again).
        try:
            from ..server import run_cutoff
            run_cutoff.ensure_pin_worker()
        except Exception:
            logger.exception("Starting the run pin worker failed")
    bound = sdk_runs.bind_queued(prompt_id, prompt, roots,
                                 workflow_id=str(workflow_id or ""), client_id=str(extra_data.get("client_id") or ""))
    if bound is not None:
        # After sdk_runs returned, in its own guard: run feedback watches every
        # bound run (provisional too), and ends any queued run binding evicted.
        try:
            from ..server import run_feedback
            run_feedback.on_bound(prompt_id, prompt)
            run_feedback.reconcile()
        except Exception:
            logger.exception("Run feedback failed to watch a queued prompt")


_RUN_REAP_INTERVAL_SEC = 15.0
_last_run_reap = 0.0


def _reap_removed_runs(prompt_queue) -> None:
    """Every so often at ``put``, end bound runs removed from the queue unrun.

    Reads reap too; this catches the ones nobody reads. Runs before the
    original ``put``, so the prompt being queued (just bound) is inside the grace.
    """
    global _last_run_reap
    now = time.monotonic()
    if now - _last_run_reap < _RUN_REAP_INTERVAL_SEC:
        return
    _last_run_reap = now
    from ..server import run_feedback, run_outputs
    present = run_outputs.queued_prompt_ids(prompt_queue)
    # Cutoff bindings whose prompt ComfyUI no longer runs or holds (M11): the
    # backstop for a release task_done or a removal wrap missed.
    sdk_runs.sweep_cutoff_bindings(present)
    run_outputs.reap_removed(present)
    run_feedback.reconcile()


_RUN_STAGE_WARNED: set = set()


def _note_run_stage(prompt, unique_id, stage: str) -> None:
    """Declare this save node's stage for run feedback; never fails a save. Warns
    once per stage, so a broken note can't silently drop the stage."""
    try:
        from ..server import run_feedback
        run_feedback.note_stage(prompt, unique_id, stage)
    except Exception:
        if stage not in _RUN_STAGE_WARNED:
            _RUN_STAGE_WARNED.add(stage)
            logger.warning("Run feedback stage note %s failed", stage, exc_info=True)


def _wrap_queue_removal(prompt_queue, name: str) -> None:
    """End the bound runs a queue deletion or clear removed, the moment it happens.

    The removed ids are the difference of the queue before and after the call, so
    a prompt a concurrent ``put`` bound but has not inserted yet is never taken
    for a removed one. A cancel (``run_control.cancel_prompt``) deletes through
    this same method.
    """
    original = getattr(prompt_queue, name, None)
    if not callable(original) or getattr(original, "_sonder_bridge_wrapped", False):
        return

    def wrapped(*args, **kwargs):
        from ..server import run_outputs
        before = run_outputs.queued_prompt_ids(prompt_queue)
        result = original(*args, **kwargs)
        try:
            after = run_outputs.queued_prompt_ids(prompt_queue)
            if before is not None and after is not None and before - after:
                sdk_runs.release_cutoff_prompts(before - after)
                run_outputs.end_removed(before - after)
        except Exception:
            logger.exception("Ending runs removed from the queue failed")
        return result

    wrapped._sonder_bridge_wrapped = True
    setattr(prompt_queue, name, wrapped)


def _finish_observed_run(prompt_key: str, args, kwargs) -> None:
    from ..server import run_outputs
    record = sdk_runs.record_snapshot(prompt_key)
    prompt_id = (record or {}).get("prompt_id", "")
    if not prompt_id:
        return
    history_result = kwargs.get("history_result") if isinstance(kwargs, dict) else None
    if history_result is None and len(args) >= 2:
        history_result = args[1]
    outcome, _note, _detail = _run_outcome(_status_from_task_done_call(args, kwargs))
    run_outputs.finish(prompt_key, prompt_id, history_result, outcome)


def _run_control_observer(event, data) -> None:
    """Re-interrupt a cancelled prompt after ComfyUI resets its interrupt flag."""
    from ..server import run_control
    run_control.observe(event, data)


_RUN_OUTPUT_HINTS_INSTALLED = False
# Live preview hints, per prompt: at most one per period, the last one trailing.
LIVE_HINT_PERIOD_SEC = 0.25
_LIVE_HINT_LOCK = threading.Lock()
_LIVE_HINT_STATE: dict = {}
_LIVE_HINT_MAX_PROMPTS = 256


def _install_run_output_hints(run_outputs) -> None:
    """Announce new results on the project socket; hosts fetch them with their session.

    The hint names the run and its owners' host or run ids, never media: those
    ids are already public presence data.
    """
    global _RUN_OUTPUT_HINTS_INSTALLED
    if _RUN_OUTPUT_HINTS_INSTALLED:
        return
    _RUN_OUTPUT_HINTS_INSTALLED = True

    def owner_ids(hint):
        host_ids = [owner[2] for owner in hint["owners"] if owner and owner[0] == "host" and len(owner) > 2]
        run_ids = [owner[1] for owner in hint["owners"] if owner and owner[0] == "sdk" and len(owner) > 1]
        return host_ids, run_ids

    def announce(hint):
        host_ids, run_ids = owner_ids(hint)
        if hint["finished"]:
            with _LIVE_HINT_LOCK:
                _LIVE_HINT_STATE.pop(hint["prompt_id"], None)
        for alias in hint["project_ids"]:
            schedule_project_event(alias, {
                "type": "outputs_changed",
                "project_id": alias,
                "prompt_id": hint["prompt_id"],
                "seq": hint["seq"],
                "finished": hint["finished"],
                "host_ids": host_ids,
                "run_ids": run_ids,
            })

    def announce_live(hint):
        # No source ids: like outputs_changed, the hint only says "read again".
        delay = _live_hint_delay(hint["prompt_id"], time.monotonic())
        if delay is None:
            return
        host_ids, run_ids = owner_ids(hint)
        for alias in hint["project_ids"]:
            schedule_project_event(alias, {
                "type": "live_preview",
                "project_id": alias,
                "prompt_id": hint["prompt_id"],
                "seq": hint["seq"],
                "host_ids": host_ids,
                "run_ids": run_ids,
            }, delay)

    run_outputs.add_listener(announce)
    run_outputs.add_live_listener(announce_live)


def _live_hint_delay(prompt_id: str, now: float) -> float | None:
    """0 to send now, a delay for the trailing hint, or None when one is already due."""
    with _LIVE_HINT_LOCK:
        state = _LIVE_HINT_STATE.get(prompt_id)
        if state is None:
            if len(_LIVE_HINT_STATE) >= _LIVE_HINT_MAX_PROMPTS:
                _LIVE_HINT_STATE.pop(next(iter(_LIVE_HINT_STATE)))
            state = _LIVE_HINT_STATE[prompt_id] = {"next_at": 0.0, "trailing_at": 0.0}
        if now >= state["next_at"]:
            state["next_at"] = now + LIVE_HINT_PERIOD_SEC
            return 0.0
        if state["trailing_at"] > now:
            return None
        state["trailing_at"] = state["next_at"]
        state["next_at"] += LIVE_HINT_PERIOD_SEC
        return state["trailing_at"] - now


def _install_bridge_prompt_queue_hooks() -> bool:
    global _BRIDGE_HOOKED_PROMPT_QUEUE_ID

    prompt_server = _load_prompt_server_instance()
    # The observer never changes ComfyUI's messages. Failure leaves state-only
    # SDK progress; the queue hooks and generated take authority stay intact.
    from ..server import sdk_progress
    sdk_progress.install(prompt_server)
    prompt_queue = getattr(prompt_server, "prompt_queue", None) if prompt_server else None
    if prompt_queue is None:
        return False

    with _BRIDGE_PROMPT_QUEUE_HOOK_LOCK:
        current_queue_id = id(prompt_queue)
        if _BRIDGE_HOOKED_PROMPT_QUEUE_ID == current_queue_id:
            return (
                callable(getattr(prompt_queue, "get", None))
                and callable(getattr(prompt_queue, "task_done", None))
            )

        original_get = getattr(prompt_queue, "get", None)
        if callable(original_get) and not getattr(original_get, "_sonder_bridge_wrapped", False):
            def wrapped_get(*args, **kwargs):
                result = original_get(*args, **kwargs)
                prompt_key = None
                if result is not None:
                    # A prompt starting resets the proxy builds' idle grace period.
                    comfy_idle.note_busy()
                try:
                    prompt_key, prompt = _extract_prompt_key_from_queue_get_result(result)
                    _set_bridge_prompt_key_for_object(prompt_key, prompt)
                    if prompt_key:
                        prompt_id = _prompt_id_from_queue_get_result(result)
                        sdk_runs.open_release(prompt_key, prompt_id, prompt, _roots_from_queue_get_result(result))
                        # A run may start before the proxy acknowledges submit.
                        # Only registered SDK tokens can opt into observation.
                        for node in (prompt or {}).values():
                            meta = node.get("_meta") if isinstance(node, dict) else None
                            token = meta.get("sonder_run") if isinstance(meta, dict) else None
                            if isinstance(token, str) and sdk_runs.token_state(token):
                                sdk_progress.watch(prompt_id, token)
                                break
                except Exception:
                    logger.exception("Failed to capture bridge prompt identity from prompt queue get()")
                # Its own guard: run feedback must never cost the App its watch.
                try:
                    if prompt_key:
                        from ..server import run_feedback
                        # Running from the queue itself, so it holds without the send_sync wrap.
                        run_feedback.on_started(_prompt_id_from_queue_get_result(result))
                except Exception:
                    logger.exception("Run feedback failed to start a run")
                return result

            wrapped_get._sonder_bridge_wrapped = True
            setattr(prompt_queue, "get", wrapped_get)

        original_task_done = getattr(prompt_queue, "task_done", None)
        if callable(original_task_done) and not getattr(original_task_done, "_sonder_bridge_wrapped", False):
            def wrapped_task_done(*args, **kwargs):
                prompt_key = _extract_prompt_key_from_task_done_call(args, kwargs)
                # Read before the original pops the running item.
                finished_prompt_id = _running_prompt_id(prompt_queue, args, kwargs)
                try:
                    return original_task_done(*args, **kwargs)
                finally:
                    # The grace period counts from a prompt's end, not its start.
                    comfy_idle.note_busy()
                    if finished_prompt_id:
                        try:
                            sdk_runs.release_cutoff_prompts([finished_prompt_id])
                        except Exception:
                            logger.exception("Releasing a finished prompt's cutoff bindings failed")
                    if prompt_key:
                        # Finishing before bridge finalization, also without the send_sync wrap.
                        try:
                            from ..server import run_feedback
                            run_feedback.on_task_done((sdk_runs.record_snapshot(prompt_key) or {}).get("prompt_id", ""))
                        except Exception:
                            logger.exception("Run feedback failed to mark %s finishing", prompt_key)
                        status = _status_from_task_done_call(args, kwargs)
                        try:
                            outcome = _run_outcome(status)[0]
                        except Exception:
                            logger.exception("Classifying the run outcome failed for %s", prompt_key)
                            outcome = ""
                        try:
                            _finalize_prompt_bridges(prompt_key, source="task_done", outcome=outcome)
                        except Exception:
                            logger.exception("Bridge finalization failed from prompt queue task_done for %s", prompt_key)
                        # Before the release closes: the observer reads the run's
                        # scope and take note from the still-open record.
                        try:
                            _finish_observed_run(prompt_key, args, kwargs)
                        except Exception:
                            logger.exception("Run output observation failed to finish for %s", prompt_key)
                        # After finalization, never before: a bridge completes its
                        # job inside finalization, and only then may a still-running
                        # leased job be returned to pending.
                        try:
                            _release_prompt_run(prompt_key, status)
                        except Exception:
                            logger.exception("Run release failed from prompt queue task_done for %s", prompt_key)

            wrapped_task_done._sonder_bridge_wrapped = True
            setattr(prompt_queue, "task_done", wrapped_task_done)

        original_put = getattr(prompt_queue, "put", None)
        if callable(original_put) and not getattr(original_put, "_sonder_bridge_wrapped", False):
            def wrapped_put(item, *args, **kwargs):
                # ``put`` is ComfyUI's only enqueue and runs before the /prompt
                # reply, so a registration bound here is known even to a run
                # that finishes before its submitter hears back. Bind first:
                # the worker can take the item the moment it is in the queue.
                try:
                    _bind_queued_item(item)
                    _reap_removed_runs(prompt_queue)
                except Exception:
                    logger.exception("Binding a queued prompt to its run registration failed")
                result = original_put(item, *args, **kwargs)
                # A cancel that arrived while the prompt was still in validation
                # (a client-chosen id) takes it straight back off the queue.
                try:
                    from ..server import run_control
                    run_control.after_put(item, prompt_queue)
                except Exception:
                    logger.exception("Applying an early cancel to a queued prompt failed")
                return result

            wrapped_put._sonder_bridge_wrapped = True
            setattr(prompt_queue, "put", wrapped_put)

        for name in ("delete_queue_item", "wipe_queue"):
            _wrap_queue_removal(prompt_queue, name)

        try:
            from ..server import run_control, run_feedback, run_outputs
            sdk_progress.add_observer(run_outputs.observe)
            sdk_progress.add_observer(_run_control_observer)
            run_feedback.install()
            _install_run_output_hints(run_outputs)
        except Exception:
            logger.exception("Run output observation unavailable")

        try:
            # Live sampling previews (Output Views Phase 4). The KJ adapter is
            # retried at server startup, once every custom node has loaded;
            # never in ``get``, which must stay O(1).
            from ..server import kj_preview_adapter, sampling_previews
            sampling_previews.install()
            kj_preview_adapter.install()
            kj_preview_adapter.install_on_startup(prompt_server)
        except Exception:
            logger.exception("Sampling preview observation unavailable")

        try:
            # Execution cache pipeline: Editor values follow ComfyUI's native
            # cache. Fail-open; retried at startup if the executor was not loaded.
            from ..server import executor_hook
            executor_hook.install(prompt_server=prompt_server)
            executor_hook.install_on_startup(prompt_server)
        except Exception:
            logger.exception("Sonder cache pipeline hook unavailable")

        _BRIDGE_HOOKED_PROMPT_QUEUE_ID = current_queue_id
        return (
            callable(getattr(prompt_queue, "get", None))
            and callable(getattr(prompt_queue, "task_done", None))
        )


def _structure_contains_prompt(structure, prompt, seen=None) -> bool:
    if structure is prompt:
        return True
    if seen is None:
        seen = set()
    marker = id(structure)
    if marker in seen:
        return False
    seen.add(marker)
    if isinstance(structure, dict):
        for key, value in structure.items():
            if key == prompt or value is prompt:
                return True
            if _structure_contains_prompt(value, prompt, seen):
                return True
    elif isinstance(structure, (list, tuple, set)):
        for value in structure:
            if value is prompt or _structure_contains_prompt(value, prompt, seen):
                return True
    return False


def _prompt_currently_running(prompt_key: str, prompt) -> bool:
    prompt_server = _load_prompt_server_instance()
    prompt_queue = getattr(prompt_server, "prompt_queue", None) if prompt_server else None
    if prompt_queue is None:
        return False

    currently_running = getattr(prompt_queue, "currently_running", None)
    if isinstance(currently_running, dict):
        if str(prompt_key) in {str(key) for key in currently_running.keys()}:
            return True
        if prompt is not None and _structure_contains_prompt(currently_running, prompt):
            return True
    elif currently_running:
        if prompt is not None and _structure_contains_prompt(currently_running, prompt):
            return True
        if str(prompt_key) in {str(value) for value in currently_running}:
            return True
    return False


def _extract_prompt_key_from_prompt(prompt) -> str:
    if not isinstance(prompt, dict):
        return ""
    for key in ("_prompt_id", "prompt_id", "__prompt_id__", "__prompt_key__"):
        value = prompt.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return ""


def _resolve_bridge_prompt_key(prompt) -> tuple[str, str]:
    hook_ready = _install_bridge_prompt_queue_hooks()
    object_id = id(prompt) if isinstance(prompt, dict) else None
    with _BRIDGE_REGISTRY_LOCK:
        if object_id is not None and object_id in _BRIDGE_PROMPT_KEY_BY_OBJECT_ID:
            return _BRIDGE_PROMPT_KEY_BY_OBJECT_ID[object_id], ("queue_hook" if hook_ready else "queue_map")

    explicit = _extract_prompt_key_from_prompt(prompt)
    if explicit:
        _set_bridge_prompt_key_for_object(explicit, prompt)
        return explicit, "prompt_field"

    object_id = id(prompt) if isinstance(prompt, dict) else None
    with _BRIDGE_REGISTRY_LOCK:
        if object_id is not None and object_id in _BRIDGE_PROMPT_KEY_BY_OBJECT_ID:
            return _BRIDGE_PROMPT_KEY_BY_OBJECT_ID[object_id], ("queue_hook" if hook_ready else "queue_map")
        prompt_key = uuid.uuid4().hex[:12]
        if object_id is not None:
            _BRIDGE_PROMPT_KEY_BY_OBJECT_ID[object_id] = prompt_key
            _BRIDGE_PROMPT_OBJECT_IDS_BY_KEY.setdefault(prompt_key, set()).add(object_id)
        return prompt_key, "fallback"


def _cleanup_prompt_key_state(prompt_key: str) -> None:
    object_ids = _BRIDGE_PROMPT_OBJECT_IDS_BY_KEY.pop(prompt_key, set())
    for object_id in object_ids:
        if _BRIDGE_PROMPT_KEY_BY_OBJECT_ID.get(object_id) == prompt_key:
            _BRIDGE_PROMPT_KEY_BY_OBJECT_ID.pop(object_id, None)


def _validated_bridge_dir(project, bridge_dir: str, *, must_exist: bool = True) -> str:
    root = project_bridge_root(project, must_exist=must_exist)
    if not root:
        return ""
    target = os.path.abspath(str(bridge_dir or "")) if external_links.is_enabled() else os.path.realpath(str(bridge_dir or ""))
    if not target or not path_within(root, target):
        log_path_quarantine(
            purpose="bridge output directory",
            path=str(bridge_dir or ""),
            root=root,
            reason="entry escapes bridge root",
        )
        return ""
    if must_exist and not os.path.isdir(target):
        return ""
    return target


def _cleanup_bridge_output_dir(project, bridge_dir: str) -> bool:
    target = _validated_bridge_dir(project, bridge_dir, must_exist=True)
    if not target or not os.path.isdir(target):
        return True

    preview_expires_at = _bridge_preview_expires_at(target)
    try:
        shutil.rmtree(target)
    except OSError as exc:
        logger.warning("Failed to clean bridge output directory %s: %s", target, exc)
        if os.path.isdir(target) and preview_expires_at is not None:
            try:
                _write_bridge_sidecar(
                    target,
                    _list_bridge_files(target),
                    preview_expires_at=preview_expires_at,
                )
            except Exception:
                logger.warning("Failed to restore bridge preview cleanup marker for %s", target, exc_info=True)
        return False
    return not os.path.exists(target)


def _schedule_bridge_preview_cleanup(project, bridge_dir: str, expires_at: float):
    project_dir = project if isinstance(project, str) else getattr(project, "project_dir", "")
    normalized_dir = os.path.abspath(bridge_dir) if external_links.is_enabled() else os.path.realpath(bridge_dir)
    timer_key = os.path.normcase(normalized_dir)
    expiry = float(expires_at)
    delay = max(0.0, expiry - time.time())

    def _cleanup_when_expired() -> None:
        reschedule = False
        try:
            if expiry - time.time() > 0:
                reschedule = True
            else:
                _cleanup_bridge_output_dir(project_dir, normalized_dir)
        finally:
            with _BRIDGE_REGISTRY_LOCK:
                current = _BRIDGE_PREVIEW_CLEANUP_TIMERS.get(timer_key)
                if current and current[0] is timer:
                    _BRIDGE_PREVIEW_CLEANUP_TIMERS.pop(timer_key, None)
        if reschedule:
            _schedule_bridge_preview_cleanup(project_dir, normalized_dir, expiry)

    with _BRIDGE_REGISTRY_LOCK:
        existing = _BRIDGE_PREVIEW_CLEANUP_TIMERS.get(timer_key)
        if existing:
            existing_timer, existing_expiry = existing
            try:
                existing_alive = existing_timer.is_alive()
            except AttributeError:
                existing_alive = True
            if existing_alive and abs(float(existing_expiry) - expiry) < 0.001:
                return existing_timer
            try:
                existing_timer.cancel()
            except AttributeError:
                pass
        timer = threading.Timer(delay, _cleanup_when_expired)
        timer.daemon = True
        _BRIDGE_PREVIEW_CLEANUP_TIMERS[timer_key] = (timer, expiry)
    timer.start()
    return timer


def _normalize_asset_path_for_compare(path: str) -> str:
    return str(path or "").replace("\\", "/").strip()


def _upgrade_bridge_placeholder_asset(project, source_asset: Asset) -> tuple[Asset, bool]:
    source_path = _normalize_asset_path_for_compare(source_asset.path)
    if not source_path:
        return source_asset, False
    for existing in getattr(project, "assets", []) or []:
        if _normalize_asset_path_for_compare(existing.path) != source_path:
            continue
        if not _same_path_placeholder_can_upgrade(existing):
            continue
        _copy_generated_asset_registration(existing, source_asset)
        return existing, True
    return source_asset, False


def _stage_bridge_entry(project, entry: dict, outcome: str = "") -> dict:
    """Publish a Bridge's files into project media and build their assets.

    Disk work that may raise; it never mutates ``project``. A prompt's entries
    stage in order, so each publishes before the next reserves media names. The
    queue intent is recorded here and decided at apply, in registry order.
    ``outcome`` is how the run ended (``_run_outcome``), or empty when unknown
    (the watcher fallback).
    """
    queue_job_id = str(entry.get("queue_job_id") or "")
    target_folder = _normalize_asset_folder(entry.get("target_folder", ""))
    bridge_dir = _validated_bridge_dir(project, entry.get("bridge_dir", ""), must_exist=True)
    if not bridge_dir:
        raise ValueError("Invalid bridge output directory")
    naming_stem = _safe_output_stem(entry.get("naming_stem") or "", "bridge_out")

    existed = _read_bridge_sidecar(bridge_dir)
    new_files = sorted(
        rel_path
        for rel_path in _list_bridge_files(bridge_dir)
        if rel_path not in existed
    )

    items = []
    media_dir = _require_project_media_root(project)

    counter = 0
    planned_final_names = set()
    pending_moves = []

    def _reserve_final_name(target_basename: str) -> str:
        final_name = _bridge_unique_media_name(media_dir, target_basename)
        if final_name not in planned_final_names:
            planned_final_names.add(final_name)
            return final_name
        stem, ext = os.path.splitext(target_basename)
        suffix = 1
        while True:
            candidate = f"{stem}_{suffix}{ext}"
            final_name = _bridge_unique_media_name(media_dir, candidate)
            if final_name not in planned_final_names:
                planned_final_names.add(final_name)
                return final_name
            suffix += 1

    def _publish_bridge_output_file(pending: dict) -> str:
        source_path = resolve_under_root(
            bridge_dir,
            pending["rel_path"],
            purpose="bridge output source file",
            must_exist=True,
        )
        final_path = pending["final_path"]
        if (
            not source_path
            or os.path.islink(source_path)
            or not os.path.isfile(source_path)
            or not path_within(bridge_dir, source_path)
            or not path_within(media_dir, os.path.dirname(final_path))
            or os.path.lexists(final_path)
        ):
            log_path_quarantine(
                purpose="bridge finalized publication",
                path=str(pending.get("source_path") or ""),
                root=bridge_dir,
                reason="source or destination failed final containment check",
            )
            return ""
        temp_path = ""
        try:
            try:
                os.link(source_path, final_path, follow_symlinks=False)
            except FileExistsError:
                raise
            except (OSError, TypeError, NotImplementedError):
                temp_name = f".{uuid.uuid4().hex}.bridge-publish.tmp"
                temp_path = resolve_under_root(
                    media_dir,
                    temp_name,
                    purpose="bridge finalized copy temp",
                )
                if not temp_path:
                    raise ValueError("Invalid bridge finalized copy temp path")
                shutil.copy2(source_path, temp_path)
                if os.path.lexists(final_path):
                    raise FileExistsError(final_path)
                atomic_replace(temp_path, final_path)
                temp_path = ""
        except (OSError, TypeError, NotImplementedError, ValueError) as exc:
            if temp_path:
                try:
                    if path_within(media_dir, temp_path) and os.path.isfile(temp_path):
                        os.remove(temp_path)
                except OSError:
                    logger.warning("Failed to remove bridge publication temp %s", temp_path)
            log_path_quarantine(
                purpose="bridge finalized publication",
                path=str(source_path or ""),
                root=bridge_dir,
                reason=f"publication failed: {exc}",
            )
            return ""
        if os.path.islink(final_path) or not os.path.isfile(final_path) or not path_within(media_dir, final_path):
            log_path_quarantine(
                purpose="bridge finalized publication",
                path=str(final_path or ""),
                root=media_dir,
                reason="published output failed media containment check",
            )
            try:
                if path_within(media_dir, os.path.dirname(final_path)) and os.path.lexists(final_path):
                    os.unlink(final_path)
            except OSError:
                logger.warning("Failed to remove rejected bridge output %s", final_path)
            return ""
        return final_path

    for rel_path in new_files:
        source_path = resolve_under_root(
            bridge_dir,
            rel_path,
            purpose="bridge output source file",
            must_exist=True,
        )
        if not source_path or os.path.islink(source_path) or not os.path.isfile(source_path):
            continue

        counter += 1
        source_basename = os.path.basename(source_path)
        ext = _safe_extension_from_filename(source_basename)
        target_basename = f"{naming_stem}_{counter:04d}{ext}"
        final_name = _reserve_final_name(target_basename)
        final_rel_path, final_path = _project_media_file(project, final_name, purpose="bridge finalized media path")

        pending_moves.append({
            "final_name": final_name,
            "final_rel_path": final_rel_path,
            "source_path": source_path,
            "source_basename": source_basename,
            "final_path": final_path,
            "rel_path": rel_path,
        })

    modes_at_run = _bridge_modes_section(entry)
    full_text_kept = False
    for pending in pending_moves:
        moved_path = _publish_bridge_output_file(pending)
        if not moved_path:
            continue
        asset_type, artifact_kind = classify_asset_path(moved_path)
        try:
            metadata = _extract_bridge_asset_metadata(moved_path, asset_type)
        except MediaProbeError as exc:
            logger.warning("Skipping unprobeable bridge media output %s: %s", pending["source_basename"], exc)
            try:
                if path_within(media_dir, moved_path) and os.path.isfile(moved_path):
                    os.remove(moved_path)
            except OSError:
                logger.warning("Failed to remove unregistered bridge output %s", moved_path)
            continue
        if asset_type == "video":
            _record_guide_bleed_if_needed(
                entry.get("guide_bleed_check") or {},
                int(metadata.get("frame_count", 0) or 0),
                "bridge",
            )
        generation_params = _generation_params_with_detected_workflow(
            dict(entry.get("generation_params") or {}),
            moved_path,
        )
        generation_params = _bridge_asset_params(generation_params, modes_at_run, keep_full_text=not full_text_kept)
        full_text_kept = full_text_kept or FULL_TEXT_KEY in generation_params
        asset = Asset(
            name=pending["final_name"],
            asset_type=asset_type,
            artifact_kind=artifact_kind,
            path=pending["final_rel_path"],
            prompt=str(entry.get("prompt_text") or ""),
            generation_params=generation_params,
            width=metadata["width"],
            height=metadata["height"],
            frame_count=metadata["frame_count"],
            fps=metadata["fps"],
            duration_sec=metadata["duration_sec"],
            sample_rate=metadata["sample_rate"],
            has_audio=metadata["has_audio"],
            folder=target_folder,
        )
        items.append({
            "asset": asset,
            "asset_type": asset_type,
            "final_path": moved_path,
            "rel_path": pending["rel_path"],
        })

    mark_queue_complete = bool(entry.get("mark_queue_complete"))
    if mark_queue_complete and not queue_job_id:
        logger.warning(
            "Bridge mark_queue_complete=True but execution context had no queue_job_id; "
            "queue completion skipped. prompt=%s node=%s registered=%d. "
            "Any 'running' queue job will need to be inspected manually.",
            entry.get("prompt_key"),
            entry.get("bridge_node_id"),
            len(items),
        )

    preview_expires_at = None
    retain_native_preview = bool(items) and entry.get("prompt_key_source") != "recovered"
    if retain_native_preview:
        preview_expires_at = time.time() + BRIDGE_PREVIEW_GRACE_SEC
        try:
            _write_bridge_sidecar(
                bridge_dir,
                _list_bridge_files(bridge_dir),
                preview_expires_at=preview_expires_at,
            )
        except Exception:
            _cleanup_bridge_output_dir(project, bridge_dir)
            raise

    return {
        "entry": entry,
        "outcome": str(outcome or ""),
        "bridge_dir": bridge_dir,
        "target_folder": target_folder,
        "naming_stem": naming_stem,
        "queue_job_id": queue_job_id,
        "mark_queue_complete": mark_queue_complete,
        "items": items,
        "retain_native_preview": retain_native_preview,
        "preview_expires_at": preview_expires_at,
        # Written by each apply: the id each item has in the project it was
        # applied to (a placeholder's own id when one was upgraded).
        "applied_ids": [],
    }


def _asset_holding_registration(project, source: Asset):
    """The record ``project`` already holds for ``source`` under another id, or None.

    That happens when a generated merge reconciled ``source`` onto a same-path
    placeholder (keeping the placeholder's id) and the commit then raised: the
    placeholder now carries exactly what ``_copy_generated_asset_registration``
    copied. A record that merely shares the path (a trashed or older take whose
    file is gone) is not ``source``'s and must not absorb it. May hydrate.
    """
    from ..server.project_storage import hydrate_asset

    wanted = _normalize_asset_path_for_compare(source.path)
    if not wanted:
        return None
    for existing in getattr(project, "assets", []) or []:
        if _normalize_asset_path_for_compare(existing.path) != wanted:
            continue
        if str(getattr(existing, "trashed_at", "") or ""):
            continue
        if (existing.name, existing.prompt, existing.folder) != (source.name, source.prompt, source.folder):
            continue
        hydrate_asset(existing)
        # The merge remaps the asset's own id inside its params to the record's.
        expected = _remap_generation_params(source.generation_params, {source.asset_id: existing.asset_id})
        if existing.generation_params == expected:
            return existing
    return None


def _apply_staged_bridge(project, staged: dict) -> bool:
    """Register a staged Bridge's assets and queue result in ``project``.

    Publishes and writes nothing, but may hydrate (a placeholder) and so raise
    ``ProjectStorageError``. Works on copies of the staged assets (same ids), so a
    failed attempt never changes the next attempt's input. It is idempotent: an
    asset ``project`` already holds, under its own id or as a same-path record
    carrying its registration (``_asset_holding_registration``), is not added again,
    which lets the per-entry fallback run after a group commit that reached disk
    before it raised. The queue job is not marked here: its outcome goes to
    ``staged["job_outcomes"]``, which the commit applies by id to the project it
    commits (`save_generated_project`). Returns whether there is anything to commit.
    """
    entry = staged["entry"]
    items = staged["items"]
    queue_job_id = staged["queue_job_id"]
    run_key = str(entry.get("run_key") or "")
    applied_ids = []
    staged["applied_ids"] = applied_ids
    staged["job_outcomes"] = []
    changed = False
    held_ids = {asset.asset_id for asset in getattr(project, "assets", []) or []}
    for item in items:
        asset = deepcopy(item["asset"])
        if asset.asset_id in held_ids:
            applied_ids.append(asset.asset_id)
            continue
        asset, upgraded_placeholder = _upgrade_bridge_placeholder_asset(project, asset)
        if upgraded_placeholder:
            changed = True
        else:
            held = _asset_holding_registration(project, asset)
            if held is not None:
                asset = held
            else:
                project.add_asset(asset)
                changed = True
        held_ids.add(asset.asset_id)
        applied_ids.append(asset.asset_id)

    target_folder = staged["target_folder"]
    if target_folder and items:
        folders_before = list(project.metadata.get("asset_folders", []) or [])
        _ensure_asset_folder_metadata(project, target_folder)
        changed = changed or list(project.metadata.get("asset_folders", []) or []) != folders_before

    mark_queue_complete = staged["mark_queue_complete"]
    outcome = staged["outcome"]
    job_outcomes = []
    if mark_queue_complete and not queue_job_id:
        pass  # Logged at stage; nothing to mark.
    elif items and mark_queue_complete:
        job_outcomes = _job_outcome(queue_job_id, run_key, "completed", result_asset_id=applied_ids[0])
    elif (mark_queue_complete and not items and outcome in ("error", "interrupted")
          and sdk_runs.holds_lease(entry.get("project_dir", ""), queue_job_id)):
        # The run did not finish, so no files is not the Bridge's failure: leave
        # the leased job running for the run's release to return it to pending
        # with its note, as a direct Save Video run does. An unleased job keeps
        # the old rule, since no release would return it.
        logger.info(
            "Bridge produced no files because the run ended %s; leaving queue job %s for its release. "
            "prompt=%s node=%s",
            outcome,
            queue_job_id or "(none)",
            entry.get("prompt_key"),
            entry.get("bridge_node_id"),
        )
    elif mark_queue_complete and not items:
        job_outcomes = _job_outcome(queue_job_id, run_key, "failed", error="Bridge terminal produced no files")
    elif not items:
        logger.info(
            "Bridge produced no files for prompt=%s node=%s",
            entry.get("prompt_key"),
            entry.get("bridge_node_id"),
        )
    if job_outcomes:
        # Only an outcome that applies to this (live) read is worth a commit; the
        # commit checks it again on the project it writes.
        job = next((item for item in getattr(project, "generation_queue", []) or []
                    if getattr(item, "job_id", "") == queue_job_id), None)
        if outcome_applies(project, job, run_key):
            staged["job_outcomes"] = job_outcomes
            changed = True
        else:
            logger.info("Bridge queue %s for %s skipped: the job is %s", job_outcomes[0]["status"], queue_job_id,
                        str(getattr(job, "status", "") or "pending") if job is not None else "gone")
    return changed


def _staged_job_outcomes(staged_entries) -> list[dict]:
    return [outcome for staged in staged_entries for outcome in staged.get("job_outcomes") or []]


def _complete_bridge_entry(project, staged: dict, asset_id_remap) -> None:
    """After a commit: proxies, thumbnails, the refreshed preview grace and the log line.

    ``asset_id_remap`` is the commit's ``_asset_id_remap``, or None when nothing
    was committed. Ids come from the last apply, so an asset the project already
    held is completed under the id it has there.
    """
    entry = staged["entry"]
    remap = asset_id_remap or {}
    applied = list(zip(staged["items"], staged["applied_ids"]))
    if applied:
        from ..server import proxy_media
        proxy_media.enqueue_after_commit(project.project_dir, [
            remap.get(asset_id, asset_id)
            for item, asset_id in applied if item["asset_type"] == "video"
        ])
        for item, asset_id in applied:
            if item["asset_type"] in {"video", "image", "audio"}:
                from ..server.thumbnail_service import ensure_thumbnail
                committed_asset_id = remap.get(asset_id, asset_id)
                thumb_path = _project_thumbnail_path(project, committed_asset_id, purpose="bridge asset thumbnail path")
                if thumb_path:
                    ensure_thumbnail(item["asset_type"], item["final_path"], thumb_path)

    if staged["retain_native_preview"]:
        refreshed_expires_at = time.time() + BRIDGE_PREVIEW_GRACE_SEC
        try:
            _write_bridge_sidecar(
                staged["bridge_dir"],
                _list_bridge_files(staged["bridge_dir"]),
                preview_expires_at=refreshed_expires_at,
            )
            staged["preview_expires_at"] = refreshed_expires_at
        except Exception:
            logger.warning(
                "Failed to refresh bridge preview grace after durable registration for %s",
                staged["bridge_dir"],
                exc_info=True,
            )

    logger.info(
        "Bridge finalize: prompt=%s node=%s published=%d target_folder=%s stem=%s",
        entry.get("prompt_key"),
        entry.get("bridge_node_id"),
        len(staged["items"]),
        staged["target_folder"] or "(root)",
        staged["naming_stem"],
    )


def _release_bridge_entry_dir(project, staged: dict) -> None:
    """Keep the bridge directory for its preview grace, or remove it now."""
    if staged["preview_expires_at"] is not None:
        _schedule_bridge_preview_cleanup(project, staged["bridge_dir"], staged["preview_expires_at"])
    else:
        _cleanup_bridge_output_dir(project, staged["bridge_dir"])


def _finalize_bridge_entry(entry: dict, outcome: str = "") -> list[Asset]:
    """Register one Bridge's files on its own: stage, apply, commit, complete.

    Re-raises any failure and never uses the group fallback: stale-directory
    adoption depends on the raise to remove a bad directory. ``outcome`` is how
    the run ended (``_run_outcome``), or empty when unknown (the watcher fallback).
    """
    project = load_project(entry["project_dir"])
    _pre_item_ids = snapshot_item_ids(project)
    staged = _stage_bridge_entry(project, entry, outcome)
    try:
        asset_id_remap = None
        if _apply_staged_bridge(project, staged):
            committed_project = _save_generated_project(project, entry.get("base_modified_at", ""), created_ids=created_ids_since(_pre_item_ids, project),
                                                        job_outcomes=_staged_job_outcomes([staged]))
            _note_saved_to_project(entry.get("prompt_key", ""), committed_project, gallery=_bridge_output_ids([staged]))
            asset_id_remap = getattr(committed_project, "_asset_id_remap", {}) if committed_project is not None else {}
        _complete_bridge_entry(project, staged, asset_id_remap)
    finally:
        _release_bridge_entry_dir(project, staged)
    return [item["asset"] for item in staged["items"]]


def _finalize_prompt_bridges(prompt_key: str, source: str = "unknown", outcome: str = "") -> None:
    with _BRIDGE_REGISTRY_LOCK:
        entries = [
            dict(entry)
            for (_registry_prompt_key, _node_id), entry in list(_BRIDGE_REGISTRY.items())
            if _registry_prompt_key == prompt_key
        ]
        for registry_key in [key for key in _BRIDGE_REGISTRY.keys() if key[0] == prompt_key]:
            _BRIDGE_REGISTRY.pop(registry_key, None)
        _BRIDGE_PROMPT_WATCHERS.pop(prompt_key, None)
        _cleanup_prompt_key_state(prompt_key)

    if entries:
        logger.info(
            "Bridge finalize trigger: path=%s prompt=%s entries=%d",
            source,
            prompt_key,
            len(entries),
        )

    for group in _group_bridge_entries(entries):
        try:
            _finalize_bridge_group(group, outcome)
        except Exception:
            for entry in group:
                _log_bridge_failure(entry)


def _log_bridge_failure(entry: dict) -> None:
    logger.exception(
        "Bridge finalization failed for prompt=%s node=%s",
        entry.get("prompt_key"),
        entry.get("bridge_node_id"),
    )


def _bridge_group_key(entry: dict) -> tuple[str, str]:
    """``(canonical project directory, version read)``. The canonical path only
    groups: loads, saves and leases keep an entry's own spelling, because
    ``sdk_runs`` compares that string exactly. The version is what the run's Editor
    read (``input_modified_at``: a pin's, Run cutoff Phase 2), so Editors that claimed
    different jobs from one read still commit once; an entry from before the field
    groups by its commit base, as it did.

    It normalises as ``path_security.project_root`` does, because every entry of a
    group is staged against the project loaded under the first entry's spelling:
    with external links on, paths compare as written, so two spellings of one
    project must stay two groups. A path that cannot be normalised keys on its raw
    string (marked so it never equals a normalised one) and fails alone.
    """
    base_modified_at = str(entry.get("input_modified_at") or entry.get("base_modified_at") or "")
    project_dir = ""
    try:
        project_dir = str(entry.get("project_dir") or "")
        if not project_dir or "\x00" in project_dir:
            raise ValueError("unusable project directory")
        normalized = os.path.abspath(project_dir) if external_links.is_enabled() else os.path.realpath(project_dir)
        return os.path.normcase(normalized), base_modified_at
    except Exception:
        return "\x00" + project_dir, base_modified_at


def _group_bridge_entries(entries: list[dict]) -> list[list[dict]]:
    """Group a prompt's entries by project and base, keeping registry order within
    each group and ordering groups by their first entry."""
    groups = {}
    for entry in entries:
        groups.setdefault(_bridge_group_key(entry), []).append(entry)
    return list(groups.values())


def _finalize_bridge_group(entries: list[dict], outcome: str = "") -> None:
    """Register a prompt's Bridges for one project and base through one load and
    one generated commit, so later Bridges never conflict with earlier ones and
    the browser refreshes once.

    An entry whose stage raises is logged and dropped. If an apply or the commit
    raises, the group project is discarded and each staged entry registers alone
    against its original base (``_finalize_staged_bridge_alone``). Never raises
    for one entry's failure.
    """
    first = entries[0]
    # The first entry's own spelling: lease calls compare the string exactly.
    project_dir = first.get("project_dir", "")
    base_modified_at = first.get("base_modified_at", "")
    project = load_project(project_dir)
    _pre_item_ids = snapshot_item_ids(project)

    staged_entries = []
    for entry in entries:
        try:
            staged_entries.append(_stage_bridge_entry(project, entry, outcome))
        except Exception:
            _log_bridge_failure(entry)
    if not staged_entries:
        return

    committed_project = None
    settle_job_ids = []
    group_failed = False
    # The fallback boundary is exactly the applies and the commit call.
    try:
        changed = False
        for staged in staged_entries:
            changed = _apply_staged_bridge(project, staged) or changed
        if changed:
            committed_project = _save_generated_project(project, base_modified_at, created_ids=created_ids_since(_pre_item_ids, project),
                                                        job_outcomes=_staged_job_outcomes(staged_entries))
            settle_job_ids = list(getattr(committed_project, "_applied_job_ids", None) or [])
    except ProjectBusyError:
        # Another process held the project for the whole wait. Each entry alone would
        # wait as long again; the files are in media/ already, so only their
        # registration is lost, as with any failed bridge commit.
        for staged in staged_entries:
            _log_bridge_failure(staged["entry"])
            try:
                _release_bridge_entry_dir(project, staged)
            except Exception:
                logger.exception("Releasing a bridge directory failed for prompt=%s", first.get("prompt_key"))
        return
    except Exception:
        logger.warning(
            "Bridge group commit failed for prompt=%s project=%s; registering %d entries one by one",
            first.get("prompt_key"),
            project_dir,
            len(staged_entries),
            exc_info=True,
        )
        group_failed = True
    if group_failed:
        # Outside the handler, so the discarded group project is not kept alive
        # by the traceback while the entries register one by one.
        del project
        for staged in staged_entries:
            _finalize_staged_bridge_alone(staged)
        return

    asset_id_remap = None
    if committed_project is not None:
        asset_id_remap = getattr(committed_project, "_asset_id_remap", {}) or {}
        try:
            # `_save_generated_project` settled leases under the group's spelling;
            # an entry that spells the project differently settles under its own.
            for spelling in {str(staged["entry"].get("project_dir") or "") for staged in staged_entries}:
                if spelling and spelling != project_dir:
                    for job_id in settle_job_ids:
                        sdk_runs.settle_lease(spelling, job_id)
            _note_saved_to_project(first.get("prompt_key", ""), committed_project,
                                   gallery=_bridge_output_ids(staged_entries))
        except Exception:
            logger.exception("Bridge group bookkeeping failed for prompt=%s", first.get("prompt_key"))

    for staged in staged_entries:
        try:
            try:
                _complete_bridge_entry(project, staged, asset_id_remap)
            finally:
                _release_bridge_entry_dir(project, staged)
        except Exception:
            _log_bridge_failure(staged["entry"])


def _finalize_staged_bridge_alone(staged: dict) -> None:
    """The group fallback for one staged entry: load fresh, apply alone, commit
    against the entry's original base, complete with that commit's own remap.

    Apply is idempotent, so assets a failed group commit already wrote are not
    added again; nothing is published twice, because staging already did that.
    Logs its own failure; the bridge directory is kept or removed as usual.
    """
    entry = staged["entry"]
    project = None
    try:
        try:
            project = load_project(entry.get("project_dir", ""))
            _pre_item_ids = snapshot_item_ids(project)
            asset_id_remap = None
            if _apply_staged_bridge(project, staged):
                committed_project = _save_generated_project(project, entry.get("base_modified_at", ""), created_ids=created_ids_since(_pre_item_ids, project),
                                                            job_outcomes=_staged_job_outcomes([staged]))
                _note_saved_to_project(entry.get("prompt_key", ""), committed_project,
                                       gallery=_bridge_output_ids([staged]))
                asset_id_remap = getattr(committed_project, "_asset_id_remap", {}) or {}
            else:
                _settle_bookkeeping_for_held_outputs(project, staged)
            _complete_bridge_entry(project, staged, asset_id_remap)
        finally:
            _release_bridge_entry_dir(project if project is not None else entry.get("project_dir", ""), staged)
    except Exception:
        _log_bridge_failure(entry)


def _settle_bookkeeping_for_held_outputs(project, staged: dict) -> None:
    """The fallback found nothing to apply. When that is because a group commit
    reached disk before it raised, do that commit's bookkeeping: note the run's
    save and settle the lease of the job this entry completed or failed there.

    Only assets the project holds count as this run's: under their own staged id,
    or under the id the apply found them held by (a same-path placeholder the
    commit reconciled them onto, ``applied_ids``). Nothing is noted for an entry
    whose files never registered. Outputs are noted by staged id, as every other
    Bridge path notes them. Reads the job's root fields only, so nothing is hydrated.
    """
    entry = staged["entry"]
    held_ids = {asset.asset_id for asset in getattr(project, "assets", []) or []}
    applied = list(staged.get("applied_ids") or [])
    saved = {item["asset"].asset_id for index, item in enumerate(staged["items"])
             if item["asset"].asset_id in held_ids or (index < len(applied) and applied[index] in held_ids)}
    if saved:
        _note_saved_to_project(entry.get("prompt_key", ""), project, gallery=saved)
    queue_job_id = staged["queue_job_id"]
    if not (staged["mark_queue_complete"] and queue_job_id):
        return
    applied_ids = set(staged["applied_ids"])
    for job in getattr(project, "generation_queue", []) or []:
        if getattr(job, "job_id", "") != queue_job_id:
            continue
        if str(getattr(job, "result_asset_id", "") or "") in applied_ids:
            sdk_runs.settle_lease(entry.get("project_dir", ""), queue_job_id)
        return


def _watch_prompt_for_bridge_completion(prompt_key: str, prompt) -> None:
    started_at = time.time()
    quiet_since = None

    while time.time() - started_at < BRIDGE_MAX_WAIT_SEC:
        with _BRIDGE_REGISTRY_LOCK:
            entries = [dict(entry) for (registered_prompt_key, _node_id), entry in _BRIDGE_REGISTRY.items() if registered_prompt_key == prompt_key]
        if not entries:
            with _BRIDGE_REGISTRY_LOCK:
                _BRIDGE_PROMPT_WATCHERS.pop(prompt_key, None)
                _cleanup_prompt_key_state(prompt_key)
            return

        activity_points = [
            _latest_bridge_change_time(entry["bridge_dir"])
            for entry in entries
            if os.path.isdir(entry["bridge_dir"])
        ]
        latest_activity = max(activity_points) if activity_points else started_at
        running = _prompt_currently_running(prompt_key, prompt)
        now = time.time()
        fallback_wait_met = now - started_at >= BRIDGE_FALLBACK_MIN_WAIT_SEC

        if running:
            quiet_since = None
        else:
            if quiet_since is None:
                quiet_since = max(latest_activity, now)
            quiet_since = max(quiet_since, latest_activity)
            if fallback_wait_met and now - quiet_since >= BRIDGE_IDLE_SETTLE_SEC:
                break

        time.sleep(BRIDGE_POLL_INTERVAL_SEC)

    _finalize_prompt_bridges(prompt_key, source="watcher")


def _ensure_prompt_bridge_watcher(prompt_key: str, prompt) -> None:
    with _BRIDGE_REGISTRY_LOCK:
        watcher = _BRIDGE_PROMPT_WATCHERS.get(prompt_key)
        if watcher and watcher.is_alive():
            return
        watcher = threading.Thread(
            target=_watch_prompt_for_bridge_completion,
            args=(prompt_key, prompt),
            name=f"sonder-bridge-{prompt_key}",
            daemon=True,
        )
        _BRIDGE_PROMPT_WATCHERS[prompt_key] = watcher
        watcher.start()


_install_bridge_prompt_queue_hooks()


def _get_ffmpeg() -> str:
    """Return ffmpeg path, preferring imageio_ffmpeg if available."""
    return get_ffmpeg_path()


def _frames_to_tensor(frames: list[np.ndarray]) -> torch.Tensor:
    """Convert list of BGR uint8 frames to (N, H, W, 3) float32 RGB tensor."""
    rgb_frames = [cv2.cvtColor(f, cv2.COLOR_BGR2RGB) for f in frames]
    arr = np.stack(rgb_frames, axis=0).astype(np.float32) / 255.0
    return torch.from_numpy(arr)


def _first_frame(stream) -> np.ndarray:
    """Frame 0 of a conversion stream, converting nothing after it."""
    try:
        return next(stream)
    finally:
        stream.close()


def _tensor_to_frames(tensor: torch.Tensor) -> list[np.ndarray]:
    """Convert (N, H, W, 3) float32 RGB tensor to list of BGR uint8 frames."""
    arr = tensor_to_uint8_frames(tensor, mode="truncate")
    return [cv2.cvtColor(arr[i], cv2.COLOR_RGB2BGR) for i in range(arr.shape[0])]


def _save_audio_waveform(audio: dict, output_path: str) -> tuple[int, torch.Tensor]:
    """Persist supplied samples without preparation; delivery owns resampling and gain."""
    waveform = audio["waveform"]
    if waveform.dim() == 3:
        waveform = waveform.squeeze(0)
    sample_rate = int(audio["sample_rate"])
    write_audio_wav(output_path, waveform.detach().cpu().numpy(), sample_rate)
    return sample_rate, waveform


def _save_preview_thumbnail(frame_bgr: np.ndarray, prefix: str = "sonder_thumb") -> list[dict]:
    """Save a frame as a PNG thumbnail to ComfyUI's temp dir. Returns UI image list."""
    temp_dir = folder_paths.get_temp_directory()
    os.makedirs(temp_dir, exist_ok=True)

    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    img = Image.fromarray(rgb)

    suffix = ''.join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(5))
    filename = f"{prefix}_{suffix}.png"
    filepath = os.path.join(temp_dir, filename)
    img.save(filepath)

    return [{"filename": filename, "subfolder": "", "type": "temp"}]


class SonderSaveVideo:
    """Save IMAGE frames as a video file with optional audio."""

    CATEGORY = "Sonder/IO"
    OUTPUT_NODE = True
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("output_path",)
    # nodes/cache_policy.py: saves a take on every run it is scheduled in.
    SONDER_CACHE_POLICY = {"output_path": PER_RUN}
    SONDER_CACHE_EXECUTION = ALWAYS_RUNS(TAKES_PROJECT)
    OUTPUT_TOOLTIPS = ("Absolute path to the saved video file.",)
    FUNCTION = "save_video"
    DESCRIPTION = "Encodes an IMAGE tensor to a project video asset. Optionally muxes audio. Shows a thumbnail preview of the first frame. Optionally auto-corrects VAE color drift using the render's protected context frames."

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "project": ("SONDER_PROJECT", {"tooltip": "The project — video saves to its exports/ folder."}),
                "frames": ("IMAGE", {"tooltip": "Batch of frames to encode as video."}),
                "filename_prefix": ("STRING", {"default": "output", "tooltip": "Prefix for the output filename."}),
                "fps": ("FLOAT", {"default": 24.0, "min": 1.0, "max": 120.0, "step": 0.001, "tooltip": "Output video frame rate."}),
                "mode": (["Video", "Take"], {"default": "Video", "tooltip": "Video: normal save. Take: saves and auto-places result on timeline as a new lane."}),
                "place_audio_on_timeline": ("BOOLEAN", {"default": True, "tooltip": "Take mode only. When on, the take's audio is also placed as a separate audio track on the timeline. Turn off for fixed/unchanging audio you've already placed once, to avoid duplicate audio lanes and assets per take. The audio is still muxed into the saved video either way."}),
                "mark_queue_complete": ("BOOLEAN", {"default": False, "tooltip": "When enabled, this save node completes the active Sonder queue job after a successful save."}),
            },
            "optional": {
                "audio": ("AUDIO", {"tooltip": "Audio to mux into the video."}),
                "embed_metadata": ("BOOLEAN", {"default": True, "tooltip": "Embed source ComfyUI workflow metadata into files written by this save node."}),
                "save_preset": (SAVE_VIDEO_PRESET_ORDER, {"default": DEFAULT_SAVE_VIDEO_PRESET, "tooltip": SAVE_PRESET_TOOLTIP}),
                "custom_output_kind": (CUSTOM_OUTPUT_KIND_OPTIONS, {"default": CUSTOM_OUTPUT_KIND_VIDEO, "tooltip": "Custom only. Video File encodes one media asset; PNG Sequence writes frame images."}),
                "custom_container": (CUSTOM_CONTAINER_OPTIONS, {"default": "mp4", "tooltip": "Custom video only. Output container/extension."}),
                "custom_video_codec": (CUSTOM_VIDEO_CODEC_OPTIONS, {"default": "libx264", "tooltip": "Custom video only. ffmpeg video codec."}),
                "custom_pix_fmt": (CUSTOM_PIX_FMT_OPTIONS, {"default": "yuv420p", "tooltip": "Custom video only. ffmpeg pixel format."}),
                "custom_crf": ("INT", {"default": 18, "min": 0, "max": 51, "tooltip": "Custom x264/x265 only. Lower means higher quality and larger files."}),
                "custom_encoder_preset": (CUSTOM_ENCODER_PRESET_OPTIONS, {"default": "slow", "tooltip": "Custom x264/x265 only. Slower presets improve compression efficiency."}),
                "custom_audio_codec": (CUSTOM_AUDIO_CODEC_OPTIONS, {"default": "aac", "tooltip": "Custom video only. Choose none to omit connected audio."}),
                "custom_audio_bitrate_kbps": ("INT", {"default": 192, "min": 1, "max": 10000, "tooltip": "Custom AAC audio only. Audio bitrate in kbps."}),
                "custom_png_compression": ("INT", {"default": 0, "min": 0, "max": 9, "tooltip": "Custom PNG Sequence only. 0 is fastest/largest; 9 is smallest/slowest."}),
                "autoplay_preview": ("BOOLEAN", {"default": False, "tooltip": "Autoplay the inline video player on this node card after a run. When off, it opens paused on the first frame. Display-only — does not affect the saved file."}),
                "color_drift_correction": ("BOOLEAN", {"default": True, "tooltip": "Corrects accumulated VAE color drift by matching this render's untouched context frames back to the editor's pre-encode reference. Fitted per save; skipped automatically when no context exists or the correction would exceed safe bounds (outcome recorded in asset metadata)."}),
            },
            "hidden": {
                "prompt": "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
                "unique_id": "UNIQUE_ID",
            },
        }

    def save_video(self, project, frames, filename_prefix="output", fps=24.0,
                   mode="Video", place_audio_on_timeline=True, mark_queue_complete=False, audio=None,
                   save_preset=DEFAULT_SAVE_VIDEO_PRESET,
                   custom_output_kind=CUSTOM_OUTPUT_KIND_VIDEO,
                   custom_container="mp4",
                   custom_video_codec="libx264",
                   custom_pix_fmt="yuv420p",
                   custom_crf=18,
                    custom_encoder_preset="slow",
                    custom_audio_codec="aac",
                    custom_audio_bitrate_kbps=192,
                    custom_png_compression=0,
                    embed_metadata=True,
                    autoplay_preview=False,  # frontend display-only; accepted and ignored here
                    color_drift_correction=True,
                    prompt=None,
                    extra_pnginfo=None,
                    unique_id=None):
        # A repeat within one prompt would write a second file, asset and take.
        return run_once_per_prompt(prompt, unique_id, "SonderSaveVideo", lambda: self._save_video_once(
            project, frames, filename_prefix=filename_prefix, fps=fps,
            mode=mode, place_audio_on_timeline=place_audio_on_timeline,
            mark_queue_complete=mark_queue_complete, audio=audio,
            save_preset=save_preset, custom_output_kind=custom_output_kind,
            custom_container=custom_container, custom_video_codec=custom_video_codec,
            custom_pix_fmt=custom_pix_fmt, custom_crf=custom_crf,
            custom_encoder_preset=custom_encoder_preset, custom_audio_codec=custom_audio_codec,
            custom_audio_bitrate_kbps=custom_audio_bitrate_kbps,
            custom_png_compression=custom_png_compression, embed_metadata=embed_metadata,
            autoplay_preview=autoplay_preview, color_drift_correction=color_drift_correction,
            prompt=prompt, extra_pnginfo=extra_pnginfo, unique_id=unique_id,
        ))

    def _save_video_once(self, project, frames, filename_prefix="output", fps=24.0,
                         mode="Video", place_audio_on_timeline=True, mark_queue_complete=False, audio=None,
                         save_preset=DEFAULT_SAVE_VIDEO_PRESET,
                         custom_output_kind=CUSTOM_OUTPUT_KIND_VIDEO,
                         custom_container="mp4",
                         custom_video_codec="libx264",
                         custom_pix_fmt="yuv420p",
                         custom_crf=18,
                         custom_encoder_preset="slow",
                         custom_audio_codec="aac",
                         custom_audio_bitrate_kbps=192,
                         custom_png_compression=0,
                         embed_metadata=True,
                         autoplay_preview=False,
                         color_drift_correction=True,
                         prompt=None,
                         extra_pnginfo=None,
                         unique_id=None):
        # Save to media/ so it appears in the project's asset gallery
        media_dir = _require_project_media_root(project)
        # Baseline for the created-set hand-off: anything added to `project` below
        # is "generated this run". Pre-existing generated items the user deletes
        # mid-generation stay deleted (not resurrected) by the conflict-path merge.
        _pre_item_ids = snapshot_item_ids(project)

        preset_id = normalize_save_preset(save_preset)
        custom_options = {
            "custom_output_kind": custom_output_kind,
            "custom_container": custom_container,
            "custom_video_codec": custom_video_codec,
            "custom_pix_fmt": custom_pix_fmt,
            "custom_crf": custom_crf,
            "custom_encoder_preset": custom_encoder_preset,
            "custom_audio_codec": custom_audio_codec,
            "custom_audio_bitrate_kbps": custom_audio_bitrate_kbps,
            "custom_png_compression": custom_png_compression,
        }
        custom_spec = resolve_custom_export_options(custom_options) if preset_id == CUSTOM_SAVE_VIDEO_PRESET else None
        if preset_id == CUSTOM_SAVE_VIDEO_PRESET and custom_spec["output_kind"] == CUSTOM_OUTPUT_KIND_PNG_SEQUENCE and mode == "Take":
            raise ValueError("Custom PNG Sequence export is not available in Take mode. Choose Video mode or a video preset.")
        extension = output_extension_for_custom_options(custom_options) if custom_spec else output_extension_for_preset(preset_id)
        safe_prefix = _safe_output_stem(filename_prefix, "output")
        output_filename = f"{safe_prefix}_{uuid.uuid4().hex[:6]}{extension}"
        output_rel_path, output_path = _project_media_file(project, output_filename, purpose="save video output path")

        tensor_mode = custom_spec["tensor_mode"] if custom_spec else tensor_mode_for_preset(preset_id)
        execution_context = _copy_execution_context(project)
        # Drift correction fits on the mask-protected context frames the editor
        # stashed and applies fused into the per-frame uint8 conversion that
        # streams into the encoder; `frames` itself is never mutated or copied
        # whole (ComfyUI caches node outputs).
        drift_correction, drift_record = fit_drift_correction(
            frames, execution_context, enabled=bool(color_drift_correction)
        )
        if drift_correction is not None:
            logger.info(
                "color drift correction applied (%s): frames_used=%d mae %.3f -> %.3f",
                drift_record.get("mode", "global"),
                len(drift_record.get("frames_used") or []),
                drift_record["residual_before"]["mae"],
                drift_record["residual_after"]["mae"],
            )
        elif bool(color_drift_correction):
            logger.info("color drift correction skipped: %s", drift_record.get("skip_reason"))
        # A batch that is not (N, H, W, 3) fails here, before any output or temp file is written.
        total_frames, h, w = image_batch_geometry(frames)

        def frame_stream():
            # Converts one frame at a time, correction included, for the encoder
            # and for the poster; nothing holds the whole uint8 batch.
            return iter_transform_tensor_to_uint8_frames(frames, drift_correction, mode=tensor_mode)

        _record_guide_bleed_if_needed(
            _guide_bleed_check_from_context(
                execution_context, str(getattr(project, "project_id", "") or "")
            ),
            total_frames,
            "save_video_tensor",
        )
        workflow = _workflow_from_extra_pnginfo(extra_pnginfo)
        embed_metadata_enabled = bool(embed_metadata)

        # Params for the asset alone (the Controls' full text): not in the
        # export, so never in the file's embedded metadata or clip copies.
        asset_only = {}

        def build_asset_editor_export() -> dict:
            editor_export = _compact_editor_export(
                project,
                execution_context,
                has_embedded_workflow=embed_metadata_enabled and workflow is not None,
                workflow=workflow,
                prompt=prompt,
                consumer_unique_id=unique_id,
                asset_only=asset_only,
            )
            editor_export.update({
                "fps": fps,
                "resolution": {"width": w, "height": h},
                "preset": preset_id,
                "custom_encode": dict(custom_options) if custom_spec else None,
            })
            return editor_export

        asset_editor_export = build_asset_editor_export()
        file_metadata = (
            _file_metadata_payload(prompt, workflow, asset_editor_export)
            if embed_metadata_enabled and (prompt is not None or workflow is not None)
            else None
        )

        if custom_spec and custom_spec["output_kind"] == CUSTOM_OUTPUT_KIND_PNG_SEQUENCE:
            encode_metadata = metadata_for_save_preset(preset_id, custom_options)
            asset_metadata = dict(encode_metadata)
            asset_metadata[COLOR_DRIFT_METADATA_KEY] = drift_record
            _note_run_stage(prompt, unique_id, "saving")
            # Read as late as this path allows (it has no encode before the
            # frames are written): the run's Modes record arrives with its
            # registration, after ComfyUI's queue reply.
            asset_metadata["editor_export"] = _with_modes_at_run(asset_editor_export, _modes_section_for_save(prompt))
            asset_metadata.update(asset_only)
            # A lone surrogate in the run's text never reaches durable data.
            asset_metadata = json_text_scrub(asset_metadata)
            # PNG writing needs every frame as an array; only this branch builds one.
            rgb_frames = transform_tensor_to_uint8_frames(frames, drift_correction, mode=tensor_mode)
            output_path, png_assets = _save_custom_png_sequence(
                project,
                rgb_frames,
                safe_prefix,
                asset_metadata,
                file_metadata=file_metadata,
            )
            job_outcomes = []
            if mark_queue_complete:
                result_asset_id = png_assets[0].asset_id if png_assets else ""
                job_outcomes = _job_outcome(str(execution_context.get("queue_job_id") or ""),
                                            sdk_runs.trusted_key_for_prompt(prompt), "completed",
                                            result_asset_id=result_asset_id)
            committed_png = _save_generated_project(project, str(execution_context.get("base_modified_at") or ""), created_ids=created_ids_since(_pre_item_ids, project),
                                                    job_outcomes=job_outcomes)
            # One output per sequence, keyed by its first frame; none without frames.
            _note_saved_to_project(sdk_runs.trusted_key_for_prompt(prompt), committed_png,
                                   gallery=[png_assets[0].asset_id] if png_assets else ())
            preview_images = _save_preview_thumbnail(cv2.cvtColor(rgb_frames[0], cv2.COLOR_RGB2BGR), "sonder_savepng")
            logger.info("Saved PNG sequence to %s (%d frames)", output_path, len(rgb_frames))
            return {
                "ui": {"images": preview_images},
                "result": (output_path,),
            }

        audio_tmp = None
        audio_alerts = []
        if audio is not None and not (custom_spec and custom_spec["audio_codec"] == "none"):
            # Write the transient mux WAV to ComfyUI's temp dir, NOT media/, so the
            # editor's media-folder scan never ffprobes it mid-life — otherwise the
            # os.remove below races that probe handle and raises WinError 32 (sharing
            # violation), failing the save. Mirrors the Preview node, which already
            # writes its temp audio to get_temp_directory().
            tmp_root = folder_paths.get_temp_directory()
            os.makedirs(tmp_root, exist_ok=True)
            audio_tmp = os.path.join(tmp_root, f"_tmp_audio_{uuid.uuid4().hex[:6]}.wav")
            try:
                _save_audio_waveform(audio, audio_tmp)
            except Exception as e:
                discard_audio_file(audio_tmp)
                from ..server.media_helpers import audio_failure_alert
                audio_alerts.append(audio_failure_alert(output_path, e))
                audio_tmp = None

        has_audio = bool(audio_tmp) and not (custom_spec and custom_spec["audio_codec"] == "none")
        encode_timeout = save_video_encode_timeout_seconds(
            preset_id,
            total_frames,
            w,
            h,
            custom_options if custom_spec else None,
        )
        audio_rel_path, audio_abs_path = "", ""
        take_context = getattr(project, "_execution_context", None) or {}
        if has_audio and mode == "Take" and place_audio_on_timeline and project.get_scene(take_context.get("scene_id", "")):
            audio_filename = f"{os.path.splitext(output_filename)[0]}_audio.wav"
            audio_rel_path, audio_abs_path = _project_media_file(project, audio_filename, purpose="take audio output path")
        ffmpeg_started_at = time.perf_counter()
        logger.info(
            "ffmpeg start: save_video output=%s preset=%s frames=%d audio=%s timeout=%ss",
            output_path,
            preset_id,
            total_frames,
            has_audio,
            encode_timeout,
        )
        # ComfyUI native progress bar — emits "progress" WS events keyed to this
        # executing SonderSaveVideo node. The editor's extension.js maps those
        # (filtered to Sonder save nodes) into the notification foreground pill.
        encode_pbar = None
        try:
            import comfy.utils
            encode_pbar = comfy.utils.ProgressBar(total_frames)
        except Exception:
            encode_pbar = None
        encode_progress_cb = None
        if encode_pbar is not None:
            _encode_total = total_frames
            encode_progress_cb = lambda done: encode_pbar.update_absolute(min(int(done), _encode_total))
        _note_run_stage(prompt, unique_id, "encoding")
        try:
            encode_metadata = encode_video(
                frame_stream(),
                expected_frame_count=total_frames,
                preset_id=preset_id,
                output_path=output_path,
                fps=fps,
                audio_path=audio_tmp,
                work_dir=folder_paths.get_temp_directory(),
                allow_audio_fallback=True,
                custom_options=custom_options if custom_spec else None,
                timeout=encode_timeout,
                embed_metadata=file_metadata,
                progress_callback=encode_progress_cb,
                audio_sidecar_path=audio_abs_path or None,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "ffmpeg timeout: save_video output=%s duration=%.2fs",
                output_path,
                time.perf_counter() - ffmpeg_started_at,
            )
            raise
        finally:
            discard_audio_file(audio_tmp)
        logger.info(
            "ffmpeg end: save_video output=%s preset=%s duration=%.2fs",
            output_path,
            preset_id,
            time.perf_counter() - ffmpeg_started_at,
        )
        # Registration, placement, the job, the save and the inline proxy: no count
        # (the proxy's packet count must not read as frames encoded).
        _note_run_stage(prompt, unique_id, "saving")
        has_audio = bool(encode_metadata.get("has_audio", has_audio))
        audio_alerts.extend(encode_metadata.get("alerts") or [])
        asset_generation_params = dict(encode_metadata)
        # Modes are read after the encode: the run's record arrives with its
        # registration, after ComfyUI's queue reply. Like the full text they are
        # the asset's alone; `take_copy_params` keeps both out of clip copies.
        asset_generation_params["editor_export"] = _with_modes_at_run(asset_editor_export,
                                                                      _modes_section_for_save(prompt))
        asset_generation_params[COLOR_DRIFT_METADATA_KEY] = drift_record
        asset_generation_params.update(asset_only)
        # A lone surrogate in the run's text (a collector field, a label) never
        # reaches durable data: the project writers stay strict (Phase 10).
        asset_generation_params = json_text_scrub(asset_generation_params)

        # Auto-register as a project asset
        asset = Asset(
            name=output_filename,
            asset_type="video",
            path=output_rel_path,
            width=w,
            height=h,
            frame_count=total_frames,
            fps=fps,
            duration_sec=total_frames / fps if fps > 0 else 0.0,
            has_audio=has_audio,
            sample_rate=(encode_metadata.get("audio_processing") or {}).get("sample_rate", 0),
            generation_params=dict(asset_generation_params),
        )
        project.add_asset(asset)

        # Generate thumbnail
        from ..server.thumbnail_service import ensure_thumbnail
        thumb_path = _project_thumbnail_path(project, asset.asset_id, purpose="save video thumbnail path")
        if thumb_path:
            ensure_thumbnail("video", output_path, thumb_path)

        # --- Take mode: auto-place on timeline ---
        # The placement is the one trusted mapping between this file's frames and
        # scene frames; it travels with the result for Output Views.
        scene_map = None
        auto_placement_ids = {"clips": set(), "audio": set()}
        placement_scene_id = ""
        if mode == "Take" and hasattr(project, '_execution_context') and project._execution_context:
            ctx = project._execution_context
            scene = project.get_scene(ctx.get("scene_id", ""))
            if scene:
                placement_scene_id = scene.scene_id
                # Organize asset into Takes folder
                asset.folder = f"Takes/{ctx.get('scene_name', scene.name)}"
                take_generation_params = {
                    **_public_execution_context(ctx), **dict(asset_generation_params),
                    "take_placement_policy": "authored_v1",
                    "take_keep_padding": ctx.get("take_keep_padding") is True,
                    "placement_fps": ctx.get("placement_fps", effective_scene_fps(project, scene)),
                    "requested_mask_pre_offset": ctx.get("requested_mask_pre_offset", ctx.get("mask_pre_offset", 0)),
                    "requested_mask_post_offset": ctx.get("requested_mask_post_offset", ctx.get("mask_post_offset", 0)),
                }
                # The execution context joins here: scrubbed like the asset's params.
                take_generation_params = json_text_scrub(take_generation_params)
                asset.generation_params = dict(take_generation_params)

                geometry = calculate_take_placement(take_generation_params, total_frames)
                if geometry["timeline_end_frame"] <= geometry["timeline_start_frame"]:
                    audio_alerts.append(
                        f"Saved {output_filename}, but its source contains no frames in the requested take range; kept in Assets"
                    )
                    discard_audio_file(audio_abs_path)
                else:
                    new_lane = allocate_take_lane(scene, "video", LaneConfig)
                    source_in_frame = geometry["source_in_frame"]
                    source_out_frame = geometry["source_out_frame"]
                    timeline_start_frame = geometry["timeline_start_frame"]
                    timeline_end_frame = geometry["timeline_end_frame"]
                    source_origin_frame = geometry["source_origin_frame"]
                    clip_total_source_frames = geometry["total_source_frames"]
                    take_placement_mode = ctx.get("take_placement_mode", "trimmed")
                    take_placement_linked = ctx.get("take_placement_linked", True) is not False
                    take_placement_muted = bool(ctx.get("take_placement_muted", False))
                    take_fit_mode = str(ctx.get("take_fit_mode", DEFAULT_FIT_MODE) or DEFAULT_FIT_MODE).strip().lower()
                    if take_fit_mode not in FIT_MODES:
                        take_fit_mode = DEFAULT_FIT_MODE
                    take_crop_position = str(ctx.get("take_crop_position", DEFAULT_CROP_POSITION) or DEFAULT_CROP_POSITION).strip().lower()
                    if take_crop_position not in CROP_POSITIONS:
                        take_crop_position = DEFAULT_CROP_POSITION

                    clip = ClipReference(
                        source_path=output_rel_path,
                        timeline_start_frame=timeline_start_frame,
                        timeline_end_frame=timeline_end_frame,
                        source_in_frame=source_in_frame,
                        source_out_frame=source_out_frame,
                        total_source_frames=clip_total_source_frames,
                        source_origin_frame=source_origin_frame,
                        track_index=new_lane,
                        muted=take_placement_muted,
                        fit_mode=take_fit_mode,
                        crop_position=take_crop_position,
                        is_generated=True,
                        generation_params=dict(take_generation_params),
                        take_metadata=dict(take_generation_params),
                    )
                    scene.clips.append(clip)
                    auto_placement_ids["clips"].add(clip.clip_id)
                    past_end = timeline_end_frame - int(getattr(scene, "duration_frames", 0) or 0)
                    if getattr(scene, "duration_frames", 0) and past_end > 0:
                        audio_alerts.append(
                            f"Placed {output_filename}; its last {past_end} frame{'s' if past_end != 1 else ''} "
                            "run past the scene's end. Lengthen the scene to see and hear them."
                        )
                    if timeline_end_frame > timeline_start_frame:
                        scene_map = {
                            "scene_id": scene.scene_id,
                            "scene_start": timeline_start_frame,
                            "scene_end": timeline_end_frame,
                            "source_offset": source_in_frame,
                            "fps": float(fps),
                        }
                    placed_audio_track = None
                    if audio_abs_path and has_audio and encode_metadata.get("audio_sidecar_ready") and os.path.isfile(audio_abs_path):
                        audio_asset = None
                        audio_lane_count = scene.audio_lane_count
                        audio_lane_configs = list(scene.audio_lane_configs)
                        audio_tracks = list(scene.audio_tracks)
                        try:
                            from ..server.audio_pipeline import mapped_float_wav
                            with mapped_float_wav(audio_abs_path) as (sample_rate, samples):
                                if not len(samples):
                                    raise ValueError("Prepared timeline audio is empty")
                                audio_duration_sec = len(samples) / sample_rate
                            audio_asset = Asset(
                                name=f"{output_filename} (audio)",
                                asset_type="audio",
                                path=audio_rel_path,
                                duration_sec=audio_duration_sec,
                                sample_rate=sample_rate,
                                folder=asset.folder,
                                generation_params={**take_generation_params,
                                                   "encoded_frame_count": total_frames,
                                                   "source_video_asset_id": asset.asset_id},
                            )
                            project.add_asset(audio_asset)

                            audio_thumb_path = _project_thumbnail_path(project, audio_asset.asset_id, purpose="take audio thumbnail path")
                            if audio_thumb_path:
                                ensure_thumbnail("audio", audio_abs_path, audio_thumb_path)

                            new_audio_lane = allocate_take_lane(scene, "audio", LaneConfig)

                            placed_audio_track = AudioTrack(
                                source_path=audio_rel_path,
                                timeline_start_frame=timeline_start_frame,
                                timeline_end_frame=timeline_end_frame,
                                source_in_frame=source_in_frame,
                                total_source_frames=clip_total_source_frames,
                                source_origin_frame=source_origin_frame,
                                muted=take_placement_muted,
                                lane_index=new_audio_lane,
                            )
                            scene.audio_tracks.append(placed_audio_track)
                            auto_placement_ids["audio"].add(placed_audio_track.track_id)
                            logger.info("Take audio auto-placed on lane %d at frames %d-%d", new_audio_lane, timeline_start_frame, timeline_end_frame)
                        except Exception as e:
                            logger.warning("Take mode audio auto-placement failed for %s: %s", output_filename, e)
                            if audio_asset is not None and audio_asset in project.assets:
                                project.assets.remove(audio_asset)
                            scene.audio_lane_count = audio_lane_count
                            scene.audio_lane_configs[:] = audio_lane_configs
                            scene.audio_tracks[:] = audio_tracks
                            discard_audio_file(audio_abs_path)
                            audio_alerts.append(f"Saved {output_filename}, but its timeline audio could not be placed")
                    if take_placement_linked and placed_audio_track is not None:
                        scene.linked_item_groups.append({
                            "group_id": uuid.uuid4().hex[:8],
                            "items": [
                                {"type": "clip", "id": clip.clip_id},
                                {"type": "audio", "id": placed_audio_track.track_id},
                            ],
                        })
                    logger.info(
                        "Take auto-placed on lane %d at frames %d-%d (mode=%s linked=%s muted=%s)",
                        new_lane, timeline_start_frame, timeline_end_frame,
                        take_placement_mode, take_placement_linked, take_placement_muted,
                    )
            else:
                logger.warning("Take mode: scene_id '%s' not found, skipping auto-placement", ctx.get("scene_id", ""))

        job_outcomes = []
        if mark_queue_complete:
            ctx = _copy_execution_context(project)
            job_outcomes = _job_outcome(str(ctx.get("queue_job_id") or ""), sdk_runs.trusted_key_for_prompt(prompt),
                                        "completed", result_asset_id=asset.asset_id)

        committed_project = _save_generated_project(project, str(execution_context.get("base_modified_at") or ""), created_ids=created_ids_since(_pre_item_ids, project), auto_placement_ids=auto_placement_ids,
                                                    job_outcomes=job_outcomes)
        # Placed only when the committed scene still holds this save's take (Video
        # mode, an empty take range and a scene deleted mid-run are gallery-only).
        placed = _take_on_committed_timeline(committed_project, placement_scene_id, auto_placement_ids)
        _note_saved_to_project(sdk_runs.trusted_key_for_prompt(prompt), committed_project,
                               placed=[asset.asset_id] if placed else (), gallery=() if placed else [asset.asset_id])
        _build_take_proxy(committed_project if committed_project is not None else project, asset.asset_id)

        # Inline node player descriptor — the saved project media file is served via
        # ComfyUI /view from <output>/sonder-projects/<dir>/media. Poster is the first
        # frame shown before playback starts. PNG-sequence saves keep the thumbnail-only
        # path above; this is the playable-video case.
        poster = _save_preview_thumbnail(cv2.cvtColor(_first_frame(frame_stream()), cv2.COLOR_RGB2BGR), "sonder_savevid")
        project_subfolder = f"sonder-projects/{os.path.basename(os.path.normpath(project.project_dir))}/media"

        logger.info("Saved video to %s (%d frames, %.1f fps, preset=%s)", output_path, total_frames, fps, preset_id)
        return {
            "ui": {
                "sonder_video": [{
                    "filename": output_filename,
                    "subfolder": project_subfolder,
                    "type": "output",
                    "fps": fps,
                    "has_audio": has_audio,
                    "audio_processing": encode_metadata.get("audio_processing", {}),
                    "warnings": encode_metadata.get("warnings", []),
                    "alerts": audio_alerts,
                    "poster": poster[0] if poster else None,
                    **({"scene_map": scene_map} if scene_map else {}),
                }],
            },
            "result": (output_path,),
        }


class SonderSaveBridge:
    """Expose a prompt-isolated project output directory to external save nodes."""

    CATEGORY = "Sonder/IO"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("output_dir", "filename_prefix")
    # nodes/cache_policy.py: a prompt-isolated directory per run.
    SONDER_CACHE_POLICY = {"output_dir": PER_RUN, "filename_prefix": PER_RUN}
    SONDER_CACHE_EXECUTION = ALWAYS_RUNS(TAKES_PROJECT)
    OUTPUT_TOOLTIPS = (
        "Absolute prompt-isolated directory for save nodes that expect a folder path. Files written here are renamed to the configured stem on registration.",
        "ComfyUI-relative filename prefix encoding the configured stem. Native save nodes that honor filename_prefix (SaveImage et al.) produce filenames like <stem>_00001_.ext directly.",
    )
    FUNCTION = "prepare_output"
    DESCRIPTION = "Creates a prompt-isolated output target inside the project cache. External save nodes write there, then the bridge registers the results into the Sonder asset system after the prompt settles."

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "project": ("SONDER_PROJECT", {"tooltip": "The project that owns the bridge output directory."}),
                "target_folder": ([""], {"default": "", "tooltip": "Optional asset folder label. Existing labels may be reused and new typed labels are created on registration."}),
                "prefix": ("STRING", {"default": "", "tooltip": "Optional filename prefix prepended to all outputs. Leave empty to skip."}),
                "mark_queue_complete": ("BOOLEAN", {"default": False, "tooltip": "When enabled, the bridge completes the active Sonder queue job after it successfully registers one or more files."}),
            },
            "hidden": {
                "prompt": "PROMPT",
                "unique_id": "UNIQUE_ID",
            },
        }

    @classmethod
    def VALIDATE_INPUTS(cls, **_kwargs):
        # target_folder is a combo declared as [""]; its real options are the project's
        # asset folders, which only the browser knows (installBridgeFolderPicker in
        # web/js/extension.js). ComfyUI validates widget values against the *static*
        # INPUT_TYPES list, so without this hatch every real folder label is refused
        # before execution. Same reason as SonderGuidesBridge/SonderLoopClose.
        return True

    def prepare_output(self, project, target_folder="", prefix="", mark_queue_complete=False, prompt=None, unique_id=None):
        # A repeat within one prompt would rewrite the sidecar's pre-existing list,
        # so files the external saver already wrote would never be registered.
        return run_once_per_prompt(prompt, unique_id, "SonderSaveBridge", lambda: self._prepare_output_once(
            project, target_folder=target_folder, prefix=prefix,
            mark_queue_complete=mark_queue_complete, prompt=prompt, unique_id=unique_id,
        ))

    def _prepare_output_once(self, project, target_folder="", prefix="", mark_queue_complete=False, prompt=None, unique_id=None):
        prompt_key, prompt_key_source = _resolve_bridge_prompt_key(prompt)
        bridge_node_id = str(unique_id or uuid.uuid4().hex[:8])
        execution_context = _copy_execution_context(project)
        generation_params = _bridge_generation_params(project, execution_context, prompt=prompt, consumer_unique_id=bridge_node_id)
        naming_stem = _build_bridge_naming_stem(project, execution_context, prefix)
        output_dir, filename_prefix = _prepare_bridge_output_dir(project, prompt_key, bridge_node_id, naming_stem)

        entry = {
            "project_dir": project.project_dir,
            "prompt_key": prompt_key,
            "bridge_node_id": bridge_node_id,
            "bridge_dir": output_dir,
            "prompt_key_source": prompt_key_source,
            "target_folder": _normalize_asset_folder(target_folder),
            "mark_queue_complete": bool(mark_queue_complete),
            "queue_job_id": str(execution_context.get("queue_job_id") or ""),
            "prompt_text": "",
            "generation_params": generation_params,
            # Modes at run are read at finalization, after the run's nodes:
            # the Bridge usually executes before the run's record arrives.
            "modes_run": _bridge_modes_run(prompt),
            "naming_stem": naming_stem,
            "base_modified_at": str(execution_context.get("base_modified_at") or ""),
            # What the run's Editor read: the group key (see `_bridge_group_key`).
            "input_modified_at": str(execution_context.get("_input_modified_at") or ""),
            # The trusted key the Editor leased the job under, for the job outcome.
            "run_key": sdk_runs.trusted_key_for_prompt(prompt),
            "guide_bleed_check": _guide_bleed_check_from_context(
                execution_context, str(getattr(project, "project_id", "") or "")
            ),
        }

        with _BRIDGE_REGISTRY_LOCK:
            _BRIDGE_REGISTRY[(prompt_key, bridge_node_id)] = entry

        _ensure_prompt_bridge_watcher(prompt_key, prompt)
        return (output_dir, filename_prefix)


class SonderPreviewVideo:
    """Preview video frames directly in ComfyUI's built-in viewer."""

    CATEGORY = "Sonder/IO"
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "preview"
    # nodes/cache_policy.py. A preview of its inputs with no run-output side
    # effects (maintainer decision 2026-11-12, replacing PER_RUN).
    SONDER_CACHE_POLICY = {}
    SONDER_CACHE_EXECUTION = CACHEABLE(
        "a preview of its inputs; a hit replays the previous preview, which Output Views reads as From cache")
    DESCRIPTION = "Encodes frames to a temporary video for in-UI preview playback."

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "frames": ("IMAGE", {"tooltip": "Batch of frames to preview."}),
                "fps": ("FLOAT", {"default": 24.0, "min": 1.0, "max": 120.0, "step": 0.001, "tooltip": "Playback frame rate for the preview."}),
            },
            "optional": {
                "audio": ("AUDIO", {"tooltip": "Optional audio to mux into the preview so playback has sound."}),
                "autoplay_preview": ("BOOLEAN", {"default": False, "tooltip": "Autoplay the inline video player on this node card after a run. When off, it opens paused on the first frame."}),
            },
        }

    def preview(self, frames, fps=24.0, audio=None, autoplay_preview=False):
        temp_dir = folder_paths.get_temp_directory()
        os.makedirs(temp_dir, exist_ok=True)

        # Encode through the shared media_helpers path (streaming frames, browser-playable
        # Compatible MP4, audio mux, size-aware timeout) — the same encoder SonderSaveVideo
        # uses — so the preview is consistent and never builds a whole raw-video payload.
        preset_id = DEFAULT_SAVE_VIDEO_PRESET
        extension = output_extension_for_preset(preset_id)
        preview_filename = f"sonder_preview_{uuid.uuid4().hex[:8]}{extension}"
        preview_path = os.path.join(temp_dir, preview_filename)

        tensor_mode = tensor_mode_for_preset(preset_id)
        # A batch that is not (N, H, W, 3) fails here, before any output or temp file is written.
        total_frames, h, w = image_batch_geometry(frames)

        def frame_stream():
            # Converts one frame at a time for the encoder and the poster.
            return iter_tensor_to_uint8_frames(frames, mode=tensor_mode)

        audio_tmp = None
        audio_alerts = []
        if audio is not None:
            audio_tmp = os.path.join(temp_dir, f"_tmp_preview_audio_{uuid.uuid4().hex[:6]}.wav")
            try:
                _save_audio_waveform(audio, audio_tmp)
            except Exception as e:
                discard_audio_file(audio_tmp)
                from ..server.media_helpers import audio_failure_alert
                audio_alerts.append(audio_failure_alert(preview_path, e))
                audio_tmp = None
        has_audio = bool(audio_tmp)

        encode_timeout = save_video_encode_timeout_seconds(preset_id, total_frames, w, h)
        ffmpeg_started_at = time.perf_counter()
        logger.info(
            "ffmpeg start: preview output=%s frames=%d audio=%s timeout=%ss",
            preview_path,
            total_frames,
            has_audio,
            encode_timeout,
        )
        try:
            encode_metadata = encode_video(
                frame_stream(),
                expected_frame_count=total_frames,
                preset_id=preset_id,
                output_path=preview_path,
                fps=fps,
                audio_path=audio_tmp,
                work_dir=folder_paths.get_temp_directory(),
                allow_audio_fallback=True,
                timeout=encode_timeout,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "ffmpeg timeout: preview output=%s duration=%.2fs",
                preview_path,
                time.perf_counter() - ffmpeg_started_at,
            )
            raise
        finally:
            discard_audio_file(audio_tmp)
        logger.info(
            "ffmpeg end: preview output=%s duration=%.2fs",
            preview_path,
            time.perf_counter() - ffmpeg_started_at,
        )

        has_audio = bool(encode_metadata.get("has_audio", has_audio))
        audio_alerts.extend(encode_metadata.get("alerts") or [])

        # First-frame poster for the inline player (shown before playback starts).
        poster = _save_preview_thumbnail(cv2.cvtColor(_first_frame(frame_stream()), cv2.COLOR_RGB2BGR), "sonder_preview")

        return {"ui": {
            "sonder_video": [{
                "filename": preview_filename,
                "subfolder": "",
                "type": "temp",
                "fps": fps,
                "has_audio": has_audio,
                "audio_processing": encode_metadata.get("audio_processing", {}),
                "warnings": encode_metadata.get("warnings", []),
                "alerts": audio_alerts,
                "poster": poster[0] if poster else None,
            }],
        }}
