import asyncio
import collections
import hashlib
import copy
from types import SimpleNamespace
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from aiohttp import WSCloseCode, web

from .media_helpers import (
    CROP_POSITIONS,
    DEFAULT_CROP_POSITION,
    DEFAULT_FIT_MODE,
    FIT_MODES,
    FrameReadError,
    MediaProbeError,
    decode_video_frame,
    encode_png,
    extract_embedded_workflow_metadata,
    get_ffmpeg_path,
    get_ffprobe_path,
    is_valid_media_metadata,
    resolve_source_color_interpretation,
    probe_audio_duration,
    probe_media_has_audio,
    probe_media_metadata,
    probe_video_color_metadata,
    read_original_frame,
    resize_frame_to_long_edge,
    resolve_reference_framing,
    write_png,
)
from .path_security import (
    PathSecurityError,
    normalize_project_relative_path,
    log_path_quarantine,
    path_within as _security_path_within,
    project_media_path,
    project_media_root,
    resolve_existing_project_path,
    resolve_project_path,
    resolve_static_path,
    safe_route_token as _security_safe_route_token,
    sanitize_filename_component,
)
from .atomic_io import atomic_replace
from .reference_resolution import reference_live_outputs, resolve_effective_references
from .reference_prompt_formatter import reference_member_display_names
from .prompt_live_context import (
    compile_live_scene_prompt_context,
    resolve_scene_prompt_context,
)
from .frozen_reference import (
    FrozenReferenceSnapshotError,
    decode_frozen_reference_catalog,
)
from .project_file_lock import PROJECT_BUSY_MESSAGE, ProjectBusyError
from . import project_file_lock
from .project_storage import PROJECT_STORAGE_UNREADABLE_MESSAGE, ProjectStorageError
from .project_storage_lifecycle import run_project_io
from .render_cache import (
    RenderCacheActiveError,
    RenderCacheError,
    delete_render_cache_entry,
    enforce_render_cache_budget,
    list_render_cache_entries,
)
from .upload_streaming import (
    UPLOAD_STAGING_DIRNAME,
    UploadRequestError,
    active_upload_count,
    ensure_upload_disk_space,
    owned_staging_file,
    receive_project_upload,
    stage_local_copies,
)
from .project_manager import (
    COMMIT_LOCK_WAIT_SECONDS,
    ProjectVersionConflict,
    _read_project_json,
    create_project,
    load_project,
    project_conflict_projection,
    project_held_elsewhere,
    save_project,
    verify_project_version,
    list_projects,
    register_project_saved_hook,
)
from .scene_history_merge import (
    MERGED_DERIVED_FIELDS,
    scene_history_write_fields,
    SceneMergeConflict,
    SceneRestoreReceiptStore,
    drop_missing_reference_members,
    has_durable_scene_restore_receipt,
    lane_identities,
    merge_scene_history,
    remember_durable_scene_restore_receipt,
)
from .session_registry import (
    claim_session,
    create_handoff,
    get_canvas_host,
    get_diag_state,
    get_project_debug_state,
    get_widget_state,
    CONTROLS_MAX_BYTES,
    get_controls_view,
    publish_controls_view,
    post_control_changes,
    get_control_changes,
    set_controls_visibility,
    get_owner,
    get_stranded_tabs,
    heartbeat_session,
    record_diag_event,
    register_canvas_host,
    reconnect_tab,
    release_session,
    remember_event_loop,
    refresh_canvas_host,
    session_tag,
    project_event_aliases,
    schedule_project_event,
    seed_widget_state,
    subscribe,
    unregister_canvas_host,
    unregister_departed_canvas_host,
    unsubscribe,
    update_widget_state,
)
from .timeline_state import (
    TimelineProject, Asset, Scene, GuideFrame, PromptSection, AudioTrack,
    ClipReference, LaneConfig, GenerationJob, ReferenceEntity, ReferenceMember,
    ReferenceItem, ReferenceLaneRecipe,
    REFERENCE_CLASSES, REFERENCE_KINDS, REFERENCE_TAG_NAMESPACE,
    REFERENCE_TAG_FAMILIES, REFERENCE_TAG_PRESETS,
    REFERENCE_RECIPE_FIELDS,
    REFERENCE_RECIPE_PRESETS, ALL_REFERENCE_RECIPE_PRESETS,
    apply_color_metadata, classify_asset_path, default_reference_class,
    effective_scene_fps, media_timeline_frames, normalize_reference_tags,
    normalize_staged_members, retime_scene_geometry,
)
from .take_placement import restore_take_geometry, take_restoration_source
from .lane_registry import (
    LANE_DESCRIPTORS,
    VARIABLE_LANE_DESCRIPTORS,
    clip_lane_type as registry_clip_lane_type,
    descriptor_for_lane_type,
    is_render_clip as registry_is_render_clip,
    item_matches_descriptor,
    lane_items as registry_lane_items,
    pad_config_list,
    pad_lane_recipes,
    swap_list_entries,
    trim_lane_recipes,
    variable_descriptor,
)
from .thumbnail_service import ensure_thumbnail, generate_thumbnail_strip, generate_waveform_data
from .timeline_export import ExportAlreadyRunning, TimelineExportManager
from . import external_links
from . import server_settings
from .request_locality import MACHINE_ONLY_MESSAGE, is_loopback_request, local_only_response
from . import prompt_channel_templates
from . import prompt_context
from . import frozen_prompt
from . import minimax_h3
from . import prompt_payload
from . import scene_history_delta
from . import scene_mutation_addressing
from . import change_certificates
from . import derived_media
from . import write_request
from . import sdk_runs
from . import cutoff_channel
from .request_receipts import RequestReceiptStore
from . import project_write_registry
from . import project_repair
from . import proxy_media
from . import output_assets
from . import output_media
from . import control_descriptors
from .guide_collision import driver_window_span, resolve_execution_window, resolve_guide_collisions

logger = logging.getLogger("sonder_editor")

# These name live session ids, so they never reach another machine.
_SESSION_DIAGNOSTICS_MESSAGE = "Session diagnostics are available on the ComfyUI machine only."
_TIMELINE_EXPORTS = TimelineExportManager()
_SCENE_RESTORE_RECEIPTS = SceneRestoreReceiptStore()
# What became of each opted-in scene mutation, for a page that lost its reply
# (`request_receipts`, Rollback Phase 4a).
_REQUEST_RECEIPTS = RequestReceiptStore()
# Deferred canvas-host departures; held so the loop cannot collect them early.
_DEPARTURE_TASKS: set[asyncio.Task] = set()
_ASSET_DERIVED_CACHE_HEADERS = {
    "Cache-Control": "public, max-age=0, must-revalidate",
}
_BAD_PROJECT_REQUEST_PREFIX = "__sonder_bad_project_request__:"
_SONDER_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_SONDER_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "SAMEORIGIN",
}
_SONDER_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)

# Defer route registration until ComfyUI's PromptServer is available.
try:
    from server import PromptServer
    routes = PromptServer.instance.routes
    app = getattr(PromptServer.instance, "app", None)
    if app is not None:
        from .project_storage_lifecycle import start_storage_maintenance, stop_storage_maintenance
        app.on_startup.append(start_storage_maintenance)
        app.on_cleanup.append(stop_storage_maintenance)
        # Stop the SDK proxy this server started, at cleanup and at interpreter exit
        # (standalone ComfyUI skips cleanup on Ctrl-C). Optional: a failure here
        # must not disable the editor's routes.
        try:
            import atexit
            from . import sdk_proxy
            app.on_cleanup.append(sdk_proxy.on_cleanup)
            atexit.register(sdk_proxy.stop_owned_proxy)
        except Exception:
            logger.exception("Sonder App proxy cleanup hooks unavailable")
except Exception:
    routes = None
    logger.warning("PromptServer not available — Sonder Editor API routes disabled")


# An API prompt for the Controls panel; the largest Testground graph is ~0.2 MiB.
CONTROLS_DESCRIBE_MAX_BYTES = 32 * 1024 * 1024


class _ControlsRequestError(ValueError):
    pass


def _describe_controls_body(raw: bytes) -> dict:
    """Parse a describe request and describe its prompt. Blocking."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _ControlsRequestError("The request body must be JSON.") from None
    prompt = body.get("prompt") if isinstance(body, dict) else None
    if not isinstance(prompt, dict):
        raise _ControlsRequestError("The request must carry an API-format prompt object.")
    census = body.get("relay_census")
    if census is not None and not isinstance(census, dict):
        raise _ControlsRequestError("The Relay census must be an object.")
    # Manage's candidates come from the live graph (root widgets and promoted
    # subgraph inputs, already filtered by the canvas); the server checks them.
    inventory = None
    if body.get("candidates") is not None:
        try:
            candidates = control_descriptors.clean_candidates(body["candidates"])
        except control_descriptors.ControlValueError as exc:
            raise _ControlsRequestError(str(exc)) from None
        inventory = control_descriptors.candidate_inventory(prompt, candidates)
    # Muted and bypassed target nodes the export left out: read and validated,
    # never queued. Absent means a caller that cannot see them (none today).
    from . import control_execution
    try:
        execution_inventory = (control_execution.clean_candidates(body["execution_candidates"])
                               if body.get("execution_candidates") is not None else None)
    except control_descriptors.ControlValueError as exc:
        raise _ControlsRequestError(str(exc)) from None
    # The Editor node hosting the canvas panel, so picker hints can tell its own
    # project from another Editor's. Only a key naming an Editor in this prompt.
    # An explicit null: the hosting Editor is not in this prompt (muted, bypassed,
    # in a subgraph), so no hint may claim it. Absent: the sole-Editor default.
    editor_key = body.get("editor_key", control_descriptors.SOLE_EDITOR)
    if editor_key is not None and editor_key is not control_descriptors.SOLE_EDITOR and (
            not isinstance(editor_key, str) or not isinstance(prompt.get(editor_key), dict)
            or prompt[editor_key].get("class_type") != "SonderEditor"):
        raise _ControlsRequestError("The editor key must name a Sonder Editor in the prompt.")
    try:
        # The describe core run feedback's Modes capture shares.
        view, readable, authoring = control_descriptors.describe_for_projection(
            prompt, relay_census=census, inactive=body.get("inactive"), editor_key=editor_key,
            orphan_manifest=body.get("orphan_manifest"))
    except (control_descriptors.ControlValueError, control_descriptors.control_manifest.ManifestError) as exc:
        raise _ControlsRequestError(str(exc)) from None
    from . import control_cleanup
    definition_anchors = body.get("definition_anchors", [])
    if (not isinstance(definition_anchors, list) or len(definition_anchors) > 4096
            or not all(control_cleanup.valid_id(bid) for bid in definition_anchors)):
        raise _ControlsRequestError("Invalid definition anchors.")
    if "restore_plan" in body:
        try:
            view["restore"] = control_cleanup.restore_inventory(view, body["restore_plan"], inventory)
        except control_descriptors.ControlValueError as exc:
            raise _ControlsRequestError(str(exc)) from None
    view["cleanup"] = control_cleanup.inventory(view, definition_anchors=definition_anchors)
    if body.get("manage") is True:
        view["candidate_labels"] = [{"path": str(path), "input": f.field,
                                     "label": control_descriptors.recommended_label(f, node)}
                                    for path, node in prompt.items() if isinstance(node, dict)
                                    for f in control_descriptors.FIELD_CONTROLS
                                    if node.get("class_type") == f.class_type]
        listed, truncated = control_descriptors.manage_candidates(inventory or [], view)
        view.update(candidates=listed, candidates_truncated=truncated or body.get("candidates_truncated") is True)
        switches, switches_truncated = control_execution.manage_candidates(
            execution_inventory or [], view, query=body.get("filter") if isinstance(body.get("filter"), str) else "")
        view.update(execution_candidates=switches, execution_candidates_truncated=switches_truncated)
    if authoring is not None:
        view["export_readiness"] = control_execution.export_readiness(view)
    view["presets"], view["preset_categories"] = control_descriptors.preset_projection(
        view, view.get("_presets", {}), view.get("_preset_categories", {}), prompt=readable)
    # Validation uses the full view, before json_safe caps display-only previews.
    if "changes" in body:
        cleaned, rejected = control_descriptors.validate_binding_changes(
            view, body["changes"], prompt=readable, structural="canvas", inventory=inventory or [],
            execution_inventory=execution_inventory or [])
        if not rejected and body.get("expect") is not None:
            # What the gesture saw: an unrelated save since then passes, the same setting changed does not.
            from . import control_expectations
            try:
                rejected = control_expectations.check(
                    view, body["changes"], control_expectations.clean(body["expect"], body["changes"]))
            except control_descriptors.ControlValueError as exc:
                rejected = [{"target": "", "reason": str(exc)}]
        view.update(ok=not bool(rejected), changes={} if rejected else cleaned, rejected=rejected)
    return control_descriptors.json_safe(view)


def _json_error_payload(msg: str, status: int = 400) -> tuple[int, dict]:
    """The status and body `_json_error` answers, for a caller that must also record
    them (a request receipt), keeping the bad-request 404 -> 400 rewrite."""
    msg = str(msg)
    if status == 404 and msg.startswith(_BAD_PROJECT_REQUEST_PREFIX):
        msg = msg[len(_BAD_PROJECT_REQUEST_PREFIX):]
        status = 400
    return status, {"error": msg}


def _json_error(msg: str, status: int = 400) -> web.Response:
    status, payload = _json_error_payload(msg, status)
    return web.json_response(payload, status=status)


def _attach_project_version_headers(
    response: web.StreamResponse,
    project_id: str = "",
    modified_at: str = "",
) -> web.StreamResponse:
    project_id = str(project_id or "")
    modified_at = str(modified_at or "")
    if project_id:
        response.headers["X-Sonder-Project-Id"] = project_id
    if modified_at:
        response.headers["X-Sonder-Project-Modified-At"] = modified_at
    return response


def _sonder_route_path(path: str) -> str:
    """Canonical Sonder route path for middleware prefix checks.

    Standalone ComfyUI's frontend api.apiURL() prefixes requests with /api
    (ComfyUI registers routes under both roots), so the same handler is
    reachable at /sonder-editor/... and /api/sonder-editor/.... Strip a
    single leading /api segment so every prefix check sees one spelling.
    """
    raw = str(path or "")
    if raw.startswith("/api/"):
        return raw[len("/api"):]
    return raw


def _request_host_candidates(request: web.Request) -> set[str]:
    candidates = set()
    headers = getattr(request, "headers", {}) or {}
    for value in (
        getattr(request, "host", ""),
        headers.get("Host", ""),
        headers.get("X-Forwarded-Host", ""),
    ):
        first = str(value or "").split(",", 1)[0].strip().lower()
        if first:
            candidates.add(first)
    return candidates


def _same_origin_request(request: web.Request) -> bool:
    origin = str((getattr(request, "headers", {}) or {}).get("Origin", "") or "").strip()
    if not origin:
        return True
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return parsed.netloc.lower() in _request_host_candidates(request)


def _apply_sonder_security_headers(request: web.Request, response: web.StreamResponse) -> web.StreamResponse:
    path = _sonder_route_path(getattr(request, "path", "") or "")
    if not path.startswith("/sonder-editor/"):
        return response
    for key, value in _SONDER_SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    response.headers.setdefault("Content-Security-Policy", _SONDER_CSP)
    return response


def _cross_origin_blocked_response(request: web.Request) -> web.StreamResponse:
    response = web.json_response(
        {"error": "Cross-origin Sonder Editor request blocked", "code": "cross_origin_blocked"},
        status=403,
    )
    return _apply_sonder_security_headers(request, response)


@web.middleware
async def _sonder_security_middleware(request: web.Request, handler):
    path = _sonder_route_path(getattr(request, "path", "") or "")
    method = str(getattr(request, "method", "") or "").upper()
    if path.startswith("/sonder-editor/") and method in _SONDER_MUTATING_METHODS and not _same_origin_request(request):
        return _cross_origin_blocked_response(request)
    response = await handler(request)
    return _apply_sonder_security_headers(request, response)


def _remember_request_project(request: web.Request, project: TimelineProject | None) -> None:
    try:
        request["sonder_editor_project"] = project
    except Exception:
        try:
            setattr(request, "_sonder_editor_project", project)
        except Exception:
            pass


def _remember_change_certificate(request: web.Request, certificate: dict | None) -> None:
    """The change certificate of THIS request's committed save, for its header.

    Written only after the guarded save succeeds; an attempt that is refused or
    re-applied never leaves one behind, because the next success overwrites it
    and a failure never reaches here.
    """
    try:
        request["sonder_change_certificate"] = certificate
    except Exception:
        try:
            setattr(request, "_sonder_change_certificate", certificate)
        except Exception:
            pass


def _request_change_certificate(request: web.Request) -> dict | None:
    try:
        certificate = request.get("sonder_change_certificate")
    except Exception:
        certificate = None
    if certificate is None:
        certificate = getattr(request, "_sonder_change_certificate", None)
    return certificate if isinstance(certificate, dict) else None


def _request_project(request: web.Request) -> TimelineProject | None:
    try:
        project = request.get("sonder_editor_project")
    except Exception:
        project = None
    if project is None:
        project = getattr(request, "_sonder_editor_project", None)
    return project if isinstance(project, TimelineProject) else None


def _project_saved_event(project: TimelineProject) -> None:
    # The same arming rule as the request id below names the logical edit this save
    # commits, if the request carried one (Run Marks the Cutoff): a run waiting on that
    # edit may now read. Recorded first, so nothing below can skip it (audit L-4).
    sdk_runs.record_edit_committed(write_request.edit_for_saved(project))
    canonical_project_id = str(getattr(project, "project_id", "") or "")
    aliases = project_event_aliases(project)

    # Ephemeral: present only for the one guarded save it was armed around, and
    # identical on both alias emissions and on the mutation response header.
    certificate = change_certificates.certificate_for_saved(project)
    # The request whose own armed commit this save is, or "" for every save nobody
    # armed (`write_request`): an open editor skips the refresh only for an id it
    # sent and adopted, so "" refreshes every editor.
    request_id = write_request.request_id_for_saved(project)
    for alias in aliases:
        event = {
            "type": "project_updated",
            "project_id": alias,
            "canonical_project_id": canonical_project_id,
            "modified_at": getattr(project, "modified_at", ""),
            write_request.EVENT_KEY: request_id,
        }
        if certificate is not None:
            event[change_certificates.EVENT_KEY] = dict(certificate)
        schedule_project_event(alias, event)


register_project_saved_hook(_project_saved_event)


def _public_project_data(data: dict | None) -> dict:
    """Defensively enforce the four-key public conflict-healing contract."""
    source = data if isinstance(data, dict) else {}
    return {
        "project_id": str(source.get("project_id", "") or ""),
        "modified_at": str(source.get("modified_at", "") or ""),
        "prompt_semantic_units": (
            source.get("prompt_semantic_units")
            if isinstance(source.get("prompt_semantic_units"), list) else []
        ),
        "prompt_context_profiles": (
            source.get("prompt_context_profiles")
            if isinstance(source.get("prompt_context_profiles"), list) else []
        ),
    }


def _middleware_project_id(request: web.Request) -> str:
    """The route's project id for a middleware-built response, never raising.

    A middleware arm runs *because* something already failed, so it cannot assume the
    request is well-formed enough to have `match_info` at all — losing the id must
    degrade the diagnostic, not replace one failure with another.
    """
    try:
        return str(request.match_info.get("project_id", "") or "")
    except Exception:
        return ""


def _version_conflict_payload(exc: ProjectVersionConflict) -> dict:
    """The 409 body the error middleware answers for a version conflict, shared with
    the request receipt that records it, so a page that lost the answer heals from
    the same projection."""
    return {
        "error": "project_version_conflict",
        "code": "project_version_conflict",
        "expected_modified_at": exc.expected_modified_at,
        "actual_modified_at": exc.actual_modified_at,
        "project": _public_project_data(exc.current_data),
    }


# The request key `_route_timing_middleware` stores a run-reading attempt's handle under,
# for `_project_error_middleware` to end with the status the client sees.
_CUTOFF_ATTEMPT_KEY = "sonder_cutoff_attempt"
# A response body read for its refusal `code` is at most this long; larger ones (an
# asset list, a project) are successes or carry no code the outcome needs.
_CUTOFF_CODE_BODY_LIMIT = 16 * 1024


def _response_refusal_code(response) -> str:
    """The ``code`` of a small JSON error body, or ``""``."""
    try:
        body = getattr(response, "body", None)
        if not isinstance(body, (bytes, bytearray)) or len(body) > _CUTOFF_CODE_BODY_LIMIT:
            return ""
        if "json" not in str(getattr(response, "content_type", "") or ""):
            return ""
        data = json.loads(bytes(body).decode("utf-8"))
        return str(data.get("code") or "") if isinstance(data, dict) else ""
    except Exception:
        return ""


def _cutoff_attempt_handle(request: web.Request):
    """The run-reading attempt the timing middleware began for ``request``, or None."""
    try:
        return request.get(_CUTOFF_ATTEMPT_KEY)
    except Exception:
        return None


def _end_cutoff_attempt(request: web.Request, status: int, code: str = "") -> None:
    handle = _cutoff_attempt_handle(request)
    if handle is None:
        return
    try:
        sdk_runs.cutoff_attempt_end(handle, status, code)
    except Exception:
        logger.exception("Could not record the end of a run-reading write attempt")


@web.middleware
async def _project_error_middleware(request: web.Request, handler):
    """Answer project failures (`_project_error_response`), then end the write attempt.

    The end of a run-reading write's attempt (Run Marks the Cutoff, M12) is recorded
    here, outermost, after a raised project failure became the status the client sees:
    a `project_busy` raise is recorded as its 503, never as an escaping exception. An
    `HTTPException` is recorded with its own status, anything else that escapes as 500.
    A handler cancelled mid-flight is recorded as status 0 (`client_closed`); if its
    pool task commits afterwards, the recorded commit still decides the outcome.
    """
    status, code = 500, ""
    try:
        response = await _project_error_response(request, handler)
        status = int(getattr(response, "status", 0) or 0)
        if status >= 400 and _cutoff_attempt_handle(request) is not None:
            # Only an attempt's body is read for its code (audit L-3).
            code = _response_refusal_code(response)
        return response
    except web.HTTPException as exc:
        status, code = int(exc.status), ""
        raise
    except asyncio.CancelledError:
        status, code = 0, "client_closed"
        raise
    finally:
        _end_cutoff_attempt(request, status, code)


async def _project_error_response(request: web.Request, handler):
    """Owns every project failure a handler signals by raising rather than returning.

    Outermost of Sonder's four middlewares, which is what makes it the only place that
    can answer these: a raise unwinds past `_sonder_security_middleware` without ever
    reaching its header pass, so a response built anywhere below would ship without the
    editor headers and CSP — and a raise that escapes entirely is answered by aiohttp
    outside the application, as `text/plain` on a force-closed connection.

    Three arms today: a version conflict, which is an ordinary outcome of versioned
    mutations; another ComfyUI process holding the project, which a retry clears; and
    durable storage the server cannot read, which is not the caller's fault and whose
    message can carry an absolute filesystem path.
    """
    try:
        return await handler(request)
    except ProjectVersionConflict as exc:
        # #36 / 409-race diagnostic: capture every project_version_conflict so the
        # diag ring shows when stale `If-Match` headers collide with concurrent writers.
        # Lets us correlate snap-back symptoms with the request path that 409'd.
        try:
            project_id = _middleware_project_id(request)
            record_diag_event(
                "project_version_conflict_409",
                project_id=project_id,
                path=str(request.path or ""),
                method=str(request.method or ""),
                expected_modified_at=str(exc.expected_modified_at or ""),
                actual_modified_at=str(exc.actual_modified_at or ""),
            )
        except Exception:
            logger.debug("project_error_middleware failed to emit diag event", exc_info=True)
        payload = _version_conflict_payload(exc)
        current = payload["project"]
        response = web.json_response(payload, status=409)
        _attach_project_version_headers(
            response,
            current.get("project_id", "") or project_id,
            exc.actual_modified_at or current.get("modified_at", ""),
        )
        # This middleware is the OUTERMOST one, so a handler that raises unwinds past
        # `_sonder_security_middleware` and never reaches its `_apply_sonder_security_headers`
        # call. Every other editor response carries the headers and CSP; a 409 built
        # here would not, and versioned mutations make 409 an ordinary outcome rather
        # than an edge case.
        return _apply_sonder_security_headers(request, response)
    except ProjectBusyError:
        # Nothing was published. A handler that catches OSError or Exception around its
        # save answers first, with this same path-free message, as it does for any
        # contended save.
        return _apply_sonder_security_headers(request, web.json_response(
            {"error": PROJECT_BUSY_MESSAGE, "code": "project_busy"}, status=503))
    except ProjectStorageError:
        # The server cannot read its own durable state. That is a server error, not a
        # malformed request, and the message can carry an absolute filesystem path — so
        # it goes to the log and a curated string goes to the client.
        #
        # One arm rather than per-route guards, because the guard cannot be completed:
        # `Asset.__getattribute__` hydrates `generation_params` on access, and
        # `Asset.to_dict()`/`_asset_payload()` read it on the handler's behalf, so the
        # raise point is not a call name anything can be scanned for. Three separate
        # passes at writing the guard missed twelve sites;
        # `tests/test_project_storage_route_policy.py` keeps the remaining explicit
        # arms closed by AST scan instead.
        project_id = _middleware_project_id(request)
        # Replaces aiohttp's own `log_exception`, which stops firing once this returns a
        # response instead of letting the raise through. This is the only record of what
        # actually failed, so it is what the curated copy points the user at.
        #
        # Read through `getattr` for the same reason the id is: this arm runs because
        # something already failed, and it must not fail a second time and hand back the
        # bare aiohttp 500 it exists to replace.
        request_path = str(getattr(request, "path", "") or "")
        request_method = str(getattr(request, "method", "") or "")
        logger.exception(
            "Sonder project storage unreadable project_id=%s path=%s method=%s",
            project_id, request_path, request_method)
        try:
            # No message field: `get_diag_state` is served over HTTP, so the ring is
            # client-reachable and would be a second copy of the same path. Mirror the
            # 409 arm's fields exactly.
            record_diag_event(
                "project_storage_unreadable_500",
                project_id=project_id,
                path=request_path,
                method=request_method,
            )
        except Exception:
            logger.debug("project_error_middleware failed to emit diag event", exc_info=True)
        response = web.json_response(
            {"error": PROJECT_STORAGE_UNREADABLE_MESSAGE,
             "code": "project_storage_unreadable"},
            status=500,
        )
        # Deliberately no `component` field: the three GET routes already know their
        # component from the route, and most raise sites carry no component name to
        # give — `project_storage.py` says how many. Expiry: if a consumer appears, carry it as an attribute on
        # the exception — never by parsing `str(exc)`.
        #
        # Deliberately no version headers either: they do not widen to failed
        # responses, and the version we could report is read from the state this
        # request has just failed to read.
        return _apply_sonder_security_headers(request, response)


try:
    app = PromptServer.instance.app if routes is not None else None
    # The flag is renamed with the middleware, deliberately, and the reverse was tried
    # first. It lives on the persistent `PromptServer.instance.app`, so an in-process
    # re-import after an upgrade sees whichever spelling the previous import wrote:
    #   * renamed (this) — the old flag is set, the new one is not, so a second copy is
    #     appended. First-appended is outermost, so the old armless object becomes a
    #     pass-through wrapper and the new inner copy answers. Correct response.
    #   * kept — the old flag is already True, so this middleware is never appended and
    #     the previous function object, which has no `ProjectStorageError` arm, stays
    #     installed. Every storage failure then escapes to aiohttp as `text/plain` with
    #     no headers: exactly the window this work exists to close.
    # Both cases resolve at the next ComfyUI restart, which a Python change needs anyway.
    if app is not None and not getattr(app, "_sonder_project_error_middleware", False):
        app.middlewares.append(_project_error_middleware)
        setattr(app, "_sonder_project_error_middleware", True)
except Exception:
    logger.debug("Could not install Sonder project error middleware", exc_info=True)


@web.middleware
async def _project_version_header_middleware(request: web.Request, handler):
    response = await handler(request)
    try:
        path = _sonder_route_path(request.path or "")
        status = int(getattr(response, "status", 0) or 0)
        if path.startswith("/sonder-editor/project/") and 200 <= status < 400:
            project = _request_project(request)
            if project is not None:
                _attach_project_version_headers(
                    response,
                    getattr(project, "project_id", "") or _middleware_project_id(request),
                    getattr(project, "modified_at", ""),
                )
    except Exception:
        logger.debug("Could not attach Sonder project version headers", exc_info=True)
    return response


try:
    if app is not None and not getattr(app, "_sonder_project_version_header_middleware", False):
        app.middlewares.append(_project_version_header_middleware)
        setattr(app, "_sonder_project_version_header_middleware", True)
except Exception:
    logger.debug("Could not install Sonder project version header middleware", exc_info=True)


try:
    if app is not None and not getattr(app, "_sonder_security_middleware", False):
        app.middlewares.append(_sonder_security_middleware)
        setattr(app, "_sonder_security_middleware", True)
except Exception:
    logger.debug("Could not install Sonder security middleware", exc_info=True)


# Route-timing diagnostic. When `SONDER_DEBUG_SESSION` is enabled, logs any
# `/sonder-editor/*` handler that took longer than the threshold to complete.
# Lets us correlate disconnects with the specific handler that blocked the
# Python event loop. Zero-allocation when the flag is off — `record_diag_event`
# short-circuits before any payload is built.
_ROUTE_TIMING_THRESHOLD_S = 0.5


def _diagnostic_header(request: web.Request, name: str) -> str:
    """Bound client correlation text before it reaches the diagnostic ring."""
    return str(request.headers.get(name, "") or "")[:256]


_READ_SHAPED_POST_ROUTES = (
    re.compile(r"^/sonder-editor/project/[^/]+/render_timeline/[^/]+/cancel$"),
    re.compile(r"^/sonder-editor/project/[^/]+/prompt-context/profiles/verify$"),
    re.compile(r"^/sonder-editor/project/[^/]+/scenes/[^/]+/prompt-context/compile$"),
    re.compile(r"^/sonder-editor/project/[^/]+/reveal$"),
    re.compile(r"^/sonder-editor/project/[^/]+/assets/bulk-usages$"),
)


def _is_mutation_diagnostic_request(method: str, path: str) -> bool:
    if method in {"GET", "HEAD", "OPTIONS"}:
        return False
    sonder_path = _sonder_route_path(path)
    if not sonder_path.startswith("/sonder-editor/"):
        return False
    # Session ownership already has dedicated diagnostic events and its 5/10 s
    # presence traffic would evict the bounded physical-write evidence ring.
    if sonder_path.startswith("/sonder-editor/session/"):
        return False
    if method == "POST" and any(
            pattern.fullmatch(sonder_path) for pattern in _READ_SHAPED_POST_ROUTES):
        return False
    return True


def _cutoff_route_key(request: web.Request, method: str) -> str:
    """``"METHOD /canonical/route"`` as the write registry spells it, or ``""``."""
    try:
        resource = request.match_info.route.resource
        canonical = str(getattr(resource, "canonical", "") or "")
    except Exception:
        return ""
    if canonical.startswith("/api/"):
        canonical = canonical[len("/api"):]
    return f"{method} {canonical}" if canonical else ""


def _bind_cutoff_edit(request: web.Request, method: str, path: str):
    """Bind a run-reading write's logical edit and mark its attempt active.

    Only on a mutating request to ``/sonder-editor/project``, ``/sonder-editor/project/...``
    or ``/sonder-editor/sdk/...`` whose route the registry classifies ``run_reads``, and
    only when the edit headers parse (`write_request.parse_edit`). The handle goes on the
    request for `_project_error_middleware`, which ends the attempt. Returns the
    contextvar reset token, or None.
    """
    if method in {"GET", "HEAD", "OPTIONS"}:
        return None
    sonder_path = _sonder_route_path(path)
    if not (sonder_path == "/sonder-editor/project"
            or sonder_path.startswith("/sonder-editor/project/")
            or sonder_path.startswith("/sonder-editor/sdk/")):
        return None
    edit_id = request.headers.get(write_request.EDIT_HEADER)
    if not edit_id:
        return None
    try:
        edit = write_request.parse_edit(
            edit_id, request.headers.get(write_request.PAGE_HEADER),
            request.headers.get(write_request.WRITE_HEADER),
            request.headers.get(write_request.LAST_HEADER))
        if edit is None or not project_write_registry.run_reads(_cutoff_route_key(request, method)):
            return None
        before = write_request.parse_before(request.headers.get(write_request.BEFORE_HEADER))
        if before:
            edit["before"] = before
        # The slot is claimed before the attempt begins, so an attempt is never
        # marked active without a place its end is recorded from.
        request[_CUTOFF_ATTEMPT_KEY] = None
        request[_CUTOFF_ATTEMPT_KEY] = sdk_runs.cutoff_attempt_begin(edit)
        return write_request.bind_edit(edit)
    except Exception:
        logger.exception("Could not bind a run-reading write's logical edit")
        return None


def _bind_run_write(request: web.Request, method: str, path: str):
    """Mark a run-reading route's authored write for the commit journal (Part 2.5), with or
    without an edit id; returns the contextvar reset token, or None."""
    if method in {"GET", "HEAD", "OPTIONS"}:
        return None
    sonder_path = _sonder_route_path(path)
    if not (sonder_path == "/sonder-editor/project"
            or sonder_path.startswith("/sonder-editor/project/")):
        return None
    if not project_write_registry.authored_run_write(_cutoff_route_key(request, method)):
        return None
    return write_request.bind_run_write()


@web.middleware
async def _route_timing_middleware(request: web.Request, handler):
    path = request.path or ""
    method = str(request.method or "").upper()
    if _is_mutation_diagnostic_request(method, path):
        try:
            # The gesture headers are diagnostic correlation only. The request id is
            # also bound below for the commit it causes (`write_request`), which lets
            # the sending page skip refreshing for its own adopted save; it is never
            # authority for anything the server decides. Retain the diagnostic
            # fields while roadmap work still cites physical write-request counts.
            record_diag_event(
                "mutation_route_entry",
                project_id=_middleware_project_id(request),
                path=path,
                method=method,
                gesture_id=_diagnostic_header(request, "X-Sonder-Gesture-Id"),
                gesture_kind=(
                    _diagnostic_header(request, "X-Sonder-Gesture-Kind")
                    or "unscoped"
                ),
                request_id=_diagnostic_header(request, "X-Sonder-Request-Id"),
                attempt=_diagnostic_header(request, "X-Sonder-Gesture-Attempt"),
                coalesced_count=_diagnostic_header(
                    request, "X-Sonder-Mutation-Coalesced-Count"),
            )
        except Exception:
            logger.debug("route timing middleware failed to emit mutation entry", exc_info=True)
    # Bound for the handler (and, through `run_project_io`'s context copy, for its
    # pool tasks); a non-UUID binds nothing. Reset however the handler ends.
    request_id_token = None
    if method not in {"GET", "HEAD", "OPTIONS"} \
            and _sonder_route_path(path).startswith("/sonder-editor/project/"):
        request_id_token = write_request.bind_request_id(
            _diagnostic_header(request, write_request.HEADER))
    edit_token = _bind_cutoff_edit(request, method, path)
    run_write_token = _bind_run_write(request, method, path)
    started = time.monotonic()
    response = None
    try:
        response = await handler(request)
        return response
    finally:
        write_request.reset_run_write(run_write_token)
        write_request.reset_edit(edit_token)
        write_request.reset_request_id(request_id_token)
        elapsed = time.monotonic() - started
        if elapsed >= _ROUTE_TIMING_THRESHOLD_S:
            try:
                if _sonder_route_path(path).startswith("/sonder-editor/"):
                    record_diag_event(
                        "route_blocking",
                        project_id=_middleware_project_id(request),
                        path=path,
                        method=request.method,
                        duration_ms=elapsed * 1000.0,
                        status=int(getattr(response, "status", 0) or 0),
                    )
            except Exception:
                logger.debug("route timing middleware failed to emit diag event", exc_info=True)


try:
    if app is not None and not getattr(app, "_sonder_route_timing_middleware", False):
        app.middlewares.append(_route_timing_middleware)
        setattr(app, "_sonder_route_timing_middleware", True)
except Exception:
    logger.debug("Could not install Sonder route timing middleware", exc_info=True)


def _coerce_nonnegative_int(value, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):  # JSON 1e999 is an infinite float
        return default


TRASH_RETENTION_DAYS = 30
MB_BYTES_DECIMAL = 1_000_000
_LOGGED_WARNING_KEYS = set()


def _query_nonnegative_int(value, default: int) -> int:
    if value is None or value == "":
        return default
    return _coerce_nonnegative_int(value, default)


def _query_optional_nonnegative_float(value, default=None):
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"", "null", "none", "unlimited"}:
        return None
    try:
        return max(0.0, float(normalized))
    except (TypeError, ValueError):
        return default


def _warn_once(key, message: str, *args) -> None:
    if key in _LOGGED_WARNING_KEYS:
        logger.debug(message, *args)
        return
    _LOGGED_WARNING_KEYS.add(key)
    logger.warning(message, *args)


def _summarize_ffmpeg_stderr(stderr: str, limit: int = 260) -> str:
    text = str(stderr or "").replace("\r", "\n")
    ignored_prefixes = (
        "ffmpeg version",
        "built with",
        "configuration:",
        "libavutil",
        "libavcodec",
        "libavformat",
        "libavdevice",
        "libavfilter",
        "libswscale",
        "libswresample",
        "libpostproc",
    )
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().lower().startswith(ignored_prefixes)
    ]
    if not lines:
        return "no ffmpeg stderr"

    preferred_markers = (
        "error",
        "failed",
        "invalid",
        "no such",
        "does not contain",
        "could not",
        "unable",
        "stream",
    )
    useful = [line for line in lines if any(marker in line.lower() for marker in preferred_markers)]
    summary = " | ".join(useful[-2:] if useful else lines[-2:])
    return summary[:limit]


def _ffmpeg_no_audio_stderr(stderr: str) -> bool:
    lowered = str(stderr or "").lower()
    return (
        "does not contain any stream" in lowered
        or "output file #0 does not contain any stream" in lowered
        or "stream map" in lowered and "matches no streams" in lowered
    )


def _detect_asset_type(source_path: str, fallback: str = "video") -> str:
    asset_type, _artifact_kind = classify_asset_path(source_path)
    return asset_type or fallback


def _classify_asset_for_registration(source_path: str) -> tuple[str, str]:
    return classify_asset_path(source_path)


def _extract_asset_media_metadata(source_path: str, asset_type: str, *, strict: bool = False) -> dict:
    return probe_media_metadata(source_path, asset_type, strict=strict)


def _media_asset_requires_probe(asset_type: str) -> bool:
    return asset_type in {"video", "image", "audio"}


def _metadata_checked_for_asset(asset_type: str, metadata: dict) -> bool:
    return _media_asset_requires_probe(asset_type) and is_valid_media_metadata(metadata, asset_type)


def _finite_positive_number(value) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number > 0


def _valid_source_frame_count(asset: Asset) -> int:
    try:
        frame_count = int(float(getattr(asset, "frame_count", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    return frame_count if frame_count > 0 else 0


def _valid_audio_duration_frames(asset: Asset, fps: float) -> int:
    return media_timeline_frames(asset, fps) if getattr(asset, "asset_type", "") == "audio" else 0


def _asset_file_size(source_path: str) -> int:
    try:
        return os.path.getsize(source_path)
    except OSError:
        return 0


def _clip_source_asset_type(project: TimelineProject, clip: ClipReference) -> str:
    asset = next(
        (asset for asset in project.assets if asset.path == getattr(clip, "source_path", "")),
        None,
    )
    if asset:
        return getattr(asset, "asset_type", "") or ""
    return _detect_asset_type(getattr(clip, "source_path", ""), "")


def _is_render_clip(clip: ClipReference) -> bool:
    return registry_is_render_clip(clip)


def _trim_lane_configs(scene: Scene, descriptor, removed_index: int, target_count: int) -> None:
    configs = getattr(scene, descriptor.configs_attr)
    if 0 <= removed_index < len(configs):
        configs.pop(removed_index)
    while len(configs) > target_count:
        configs.pop()
    while len(configs) < target_count:
        configs.append(LaneConfig())
    if descriptor.recipe_attr:
        trim_lane_recipes(
            getattr(scene, descriptor.recipe_attr),
            removed_index,
            target_count,
            ReferenceLaneRecipe,
        )


def _compact_empty_media_lane(scene: Scene, lane_type: str, lane_index: int) -> bool:
    """Remove an empty normal video/audio lane and shift higher lanes down."""
    try:
        lane_index = int(lane_index)
    except (TypeError, ValueError):
        return False
    if lane_index < 0:
        return False

    descriptor = variable_descriptor(lane_type)
    if descriptor is None or not descriptor.supports_compaction:
        return False
    lane_count = max(1, int(getattr(scene, descriptor.count_attr) or 1))
    if lane_count <= 1 or lane_index >= lane_count:
        return False
    if registry_lane_items(scene, lane_type, lane_index):
        return False
    for item in getattr(scene, descriptor.items_attr):
        if item_matches_descriptor(item, descriptor) and (
            getattr(item, descriptor.item_index_attr, 0) or 0
        ) > lane_index:
            setattr(
                item,
                descriptor.item_index_attr,
                max(0, (getattr(item, descriptor.item_index_attr, 0) or 0) - 1),
            )
    next_count = lane_count - 1
    setattr(scene, descriptor.count_attr, next_count)
    _trim_lane_configs(scene, descriptor, lane_index, next_count)
    return True


class ProjectMutationRequestError(Exception):
    def __init__(self, message: str, status: int = 400,
                 code: str = "invalid_project_mutation", details=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.details = copy.deepcopy(details) if details is not None else None


def _mutation_error(message: str, status: int = 400,
                    code: str = "invalid_project_mutation", details=None) -> None:
    raise ProjectMutationRequestError(message, status, code, details)


def _mutation_error_payload(exc: ProjectMutationRequestError) -> dict:
    payload = {"error": exc.message, "code": exc.code}
    if exc.details is not None:
        payload["conflict"] = copy.deepcopy(exc.details)
    return payload


def _mutation_json_error(exc: ProjectMutationRequestError) -> web.Response:
    return web.json_response(_mutation_error_payload(exc), status=exc.status)


def _scene_attachment_total(scene, *, exclude_section=None, exclude_global=False) -> int:
    """Attachments a scene already holds outside the list being written."""
    total = 0 if exclude_global else len(
        getattr(scene, "global_attachments", []) or [])
    for section in getattr(scene, "prompt_sections", []) or []:
        if exclude_section is not None and section is exclude_section:
            continue
        total += len(getattr(section, "attachments", []) or [])
    return total


def _validated_attachments(raw, *, scene=None, exclude_section=None,
                           exclude_global=False) -> list:
    """Normalize authored Context attachments, refusing over-cap writes.

    Normalization deliberately preserves overflow so deserialization never
    destroys stored data; an authoring mutation must refuse it instead, or the
    client believes work it can no longer see was saved.

    The cap the compiler enforces is per SCENE, so when the caller can supply
    the scene this counts the rest of it too. Otherwise authoring accepts a set
    of individually legal writes that no longer compiles.
    """
    # Bound the work before normalizing: the raw list is attacker/client sized,
    # and normalizing it first would build every object just to reject them.
    if isinstance(raw, list) and len(raw) > prompt_context.MAX_ATTACHMENTS_PER_SCENE:
        _mutation_error(
            f"A scene may contain at most {prompt_context.MAX_ATTACHMENTS_PER_SCENE} "
            "Context attachments.", 400, "attachment_limit")
    normalized = prompt_context.normalize_attachments(raw)
    invalid = prompt_context.attachment_limit_errors(normalized)
    if invalid:
        _mutation_error(str(invalid[0]["message"]), 400, str(invalid[0]["code"]))
    if scene is not None:
        existing = _scene_attachment_total(
            scene, exclude_section=exclude_section, exclude_global=exclude_global)
        if existing + len(normalized) > prompt_context.MAX_ATTACHMENTS_PER_SCENE:
            _mutation_error(
                f"A scene may contain at most {prompt_context.MAX_ATTACHMENTS_PER_SCENE} "
                "Context attachments.", 400, "attachment_limit")
    return normalized


def _require_scene_queue_idle(project: TimelineProject, scene_id: str) -> None:
    for job in getattr(project, "generation_queue", []) or []:
        if str(getattr(job, "scene_id", "") or "") != str(scene_id or ""):
            continue
        status = str(getattr(job, "status", "pending") or "pending").lower()
        if status in {"pending", "running"}:
            _mutation_error(
                "Finish or clear queued jobs for this scene before changing FPS",
                409,
                "queue_jobs_pending",
            )


def _mutation_int(value, field_name: str, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        _mutation_error(f"Invalid integer for {field_name}: {value!r}", 400)


def _mutation_float(
    value,
    field_name: str,
    default: float | None = None,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if value is None and default is not None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        _mutation_error(f"Invalid number for {field_name}: {value!r}", 400)
    if not math.isfinite(result):
        _mutation_error(f"Invalid non-finite number for {field_name}", 400)
    if minimum is not None:
        result = max(float(minimum), result)
    if maximum is not None:
        result = min(float(maximum), result)
    return result


def _scene_lane_configs(scene: Scene, lane_type: str) -> list[LaneConfig]:
    descriptor = variable_descriptor(lane_type)
    if descriptor is None:
        _mutation_error(f"Unknown lane type: {lane_type}", 400)
    return getattr(scene, descriptor.configs_attr)


def _scene_lane_count(scene: Scene, lane_type: str) -> int:
    descriptor = variable_descriptor(lane_type)
    if descriptor is None:
        _mutation_error(f"Unknown lane type: {lane_type}", 400)
    return max(1, int(getattr(scene, descriptor.count_attr) or 1))


_LANE_ID_PATTERN = re.compile(r"[0-9A-Za-z_-]{8,64}")


def _usable_new_lane_ids(descriptor, offered) -> list[str]:
    """The ids an editor offered for the lanes it is adding, where they can be used.

    Naming the lanes lets the editor's own paint, and the next gesture on a lane it has
    just added, address the lane the project will store. A malformed one becomes blank;
    a blank or repeated one is minted with the rest (`identify_new_lanes`). A Reference
    lane's offered ids name its new RECIPES (`_set_scene_lane_count`), never its configs,
    which carry no id (`durable_rules.md`, "A lane is its id").
    """
    if not isinstance(offered, list):
        return []
    return [value if isinstance(value, str) and _LANE_ID_PATTERN.fullmatch(value) else ""
            for value in offered]


def _taken_reference_lane_ids(project: TimelineProject | None, scene: Scene) -> set[str]:
    """Every Reference lane id an offered recipe id must not collide with.

    The scene's current recipes, the raw recipes stored for it (unknown recipe fields
    are re-attached by `lane_id`, `_preserve_scene_unknown_fields`, so a reused id
    would hand a new lane an old lane's fields), and every Reference lane in the
    project (the H3 slot resolver looks a lane up by its id alone).
    """
    taken = {str(getattr(recipe, "lane_id", "") or "")
             for recipe in getattr(scene, "reference_lane_recipes", []) or []}
    raw_scene = getattr(scene, "_raw_data", None)
    raw = raw_scene.get("reference_lane_recipes") if isinstance(raw_scene, dict) else None
    for recipe in raw if isinstance(raw, list) else []:
        if isinstance(recipe, dict):
            taken.add(str(recipe.get("lane_id", "") or ""))
    for other in (getattr(project, "scenes", None) or []) if project is not None else []:
        for recipe in getattr(other, "reference_lane_recipes", []) or []:
            taken.add(str(getattr(recipe, "lane_id", "") or ""))
    taken.discard("")
    return taken


def _set_scene_lane_count(scene: Scene, lane_type: str, count: int, lane_ids=None,
                          project: TimelineProject | None = None) -> None:
    count = max(1, int(count))
    descriptor = variable_descriptor(lane_type)
    if descriptor is None:
        _mutation_error(f"Unknown lane type: {lane_type}", 400)
    setattr(scene, descriptor.count_attr, count)
    configs = getattr(scene, descriptor.configs_attr)
    offered = iter(_usable_new_lane_ids(descriptor, lane_ids))
    while len(configs) < count:
        configs.append(LaneConfig(lane_id="" if descriptor.recipe_attr else next(offered, "")))
    while len(configs) > count:
        configs.pop()
    if descriptor.recipe_attr:
        recipes = getattr(scene, descriptor.recipe_attr)
        while len(recipes) > count:
            recipes.pop()
        # The editor names the Reference lanes it adds, as it names media lanes, so
        # its paint and the next gesture on the lane address the recipe the project
        # stores. A taken id is refused rather than re-minted: the editor's paint
        # already carries it (`durable_rules.md`, client-minted ids).
        taken = _taken_reference_lane_ids(project, scene) if lane_ids else set()
        while len(recipes) < count:
            lane_id = next(offered, "")
            if lane_id and lane_id in taken:
                _mutation_error("That Reference lane id is already in use.", 409, "id_conflict")
            recipe = ReferenceLaneRecipe()
            if lane_id:
                recipe.lane_id = lane_id
                taken.add(lane_id)
            recipes.append(recipe)
        pad_lane_recipes(scene, ReferenceLaneRecipe)


# Write pipeline Phase 4: what a lane, guide or section named by position must also
# name, and what the server says when it does not or when the id differs.
_EVIDENCE_REQUIRED_MESSAGE = "This editor page is older than the server. Reload the editor."
_LANES_MOVED_MESSAGE = ("The lanes changed since this was aimed (another window or a "
                        "finished render), so nothing was changed.")
# Marks the refusal as a lane one (`identity_mismatch` is shared with guides, sections and
# References), so the editor shows its text instead of a generic "failed" notice.
_LANES_MOVED_DETAILS = {"reason": "lanes_changed"}


def _lane_id_at(scene: Scene, descriptor, index: int) -> str:
    """The durable id of the lane at `index`, read without padding.

    A media lane's id is its config's, a Reference lane's its recipe's. A lane with
    no config or recipe yet, or one created in this batch without an offered id,
    has none; evidence naming it is then refused, never matched.
    """
    owners = getattr(scene, descriptor.recipe_attr or descriptor.configs_attr, None) or []
    if 0 <= index < len(owners):
        return str(getattr(owners[index], "lane_id", "") or "")
    return ""


def _require_lane_evidence(scene: Scene, expected_lanes, key: str, lane_type: str,
                           index: int) -> None:
    """Refuse an operation whose lane index no longer names the lane its author saw.

    Called by each resolver right after its range check and before any other guard
    (`durable_rules.md`, "A row guard is checked where the row is resolved"): a moved
    lane must not be reported as a neighbour's change. Compared against the scene at
    this operation's position in the batch, so a lane an earlier operation created
    under its offered id passes and one an earlier operation removed does not.
    """
    wanted = expected_lanes.get(key) if isinstance(expected_lanes, dict) else None
    if not isinstance(wanted, str) or scene_mutation_addressing._is_blank(wanted):
        _mutation_error(_EVIDENCE_REQUIRED_MESSAGE, 400, "evidence_required",
                        {"missing": [f"expected_lanes.{key}"]})
    descriptor = variable_descriptor(lane_type)
    if descriptor is None:
        _mutation_error(f"Unknown lane type: {lane_type}", 400)
    actual = _lane_id_at(scene, descriptor, index)
    if not actual or actual != wanted:
        _mutation_error(_LANES_MOVED_MESSAGE, 409, "identity_mismatch", _LANES_MOVED_DETAILS)


def _require_operation_evidence(op: dict) -> None:
    """Refuse an operation that lacks the evidence `scene_mutation_addressing` requires.

    The table is the one authority for WHAT must be carried; the resolvers compare
    it. A missing confirmed set has its own code (`durable_rules.md`, "A destructive
    write carries the set the user confirmed"), a missing guide or section id the
    code its dispatch branch has always used.
    """
    missing = scene_mutation_addressing.missing_required_evidence(op)
    if not missing:
        return
    if "expected.item_ids" in missing:
        _mutation_error("Delete Lane and Items must carry the items it confirmed.", 400,
                        "confirmed_set_required")
    if all(path.endswith((".guide_id", ".prompt_id")) for path in missing):
        _mutation_error(f"{op.get('type')} requires the id of the row it names", 400,
                        "missing_expected_identity", {"missing": missing})
    _mutation_error(_EVIDENCE_REQUIRED_MESSAGE, 400, "evidence_required", {"missing": missing})


def _lane_config(scene: Scene, lane_type: str, lane_index: int) -> LaneConfig:
    lane_index = _mutation_int(lane_index, "lane_index")
    if lane_index < 0:
        _mutation_error("Lane index must be non-negative", 400)
    configs = _scene_lane_configs(scene, lane_type)
    while len(configs) <= lane_index:
        configs.append(LaneConfig())
    descriptor = variable_descriptor(lane_type)
    if descriptor is not None and descriptor.recipe_attr:
        recipes = getattr(scene, descriptor.recipe_attr)
        while len(recipes) < len(configs):
            recipes.append(ReferenceLaneRecipe())
    return configs[lane_index]


def _is_lane_config_locked(config: LaneConfig | None) -> bool:
    return bool(getattr(config, "locked", False)) if config is not None else False


def _require_lane_unlocked(scene: Scene, lane_type: str, lane_index: int | None = None) -> None:
    if lane_type == "guide":
        if _is_lane_config_locked(getattr(scene, "guide_track_config", None)):
            _mutation_error("Guide track is locked", 409, "track_locked")
        return
    if lane_type == "prompt":
        if _is_lane_config_locked(getattr(scene, "prompt_track_config", None)):
            _mutation_error("Prompt track is locked", 409, "track_locked")
        return
    if lane_type == "prompt_global":
        if _is_lane_config_locked(getattr(scene, "global_prompt_track_config", None)):
            _mutation_error("Global prompt track is locked", 409, "track_locked")
        return
    if lane_index is None:
        return
    if _is_lane_config_locked(_lane_config(scene, lane_type, lane_index)):
        _mutation_error("Lane is locked", 409, "track_locked")


def _require_lane_index_in_range(scene: Scene, lane_type: str, value, field_name: str) -> int:
    """The lane an update names, parsed and range-checked before any lock check.

    Create already refuses a lane the scene does not have; this gives an update
    the same answer. It must run first: the lock check reaches `_lane_config`,
    which pads the config list out to whatever index it is asked about.
    """
    lane_index = _mutation_int(value, field_name, 0)
    if lane_index < 0 or lane_index >= _scene_lane_count(scene, lane_type):
        _mutation_error(
            f"{lane_type.replace('_', ' ').title()} lane index is out of range",
            404, "item_not_found")
    return lane_index


def _clip_lane_type(clip: ClipReference) -> str:
    return registry_clip_lane_type(clip)


def _require_clip_unlocked(scene: Scene, clip: ClipReference) -> None:
    _require_lane_unlocked(scene, _clip_lane_type(clip), int(getattr(clip, "track_index", 0) or 0))


def _require_audio_unlocked(scene: Scene, track: AudioTrack) -> None:
    _require_lane_unlocked(scene, "audio", int(getattr(track, "lane_index", 0) or 0))


def _ensure_scene_lane_config_lengths(scene: Scene) -> None:
    for descriptor in VARIABLE_LANE_DESCRIPTORS:
        _set_scene_lane_count(scene, descriptor.lane_type, _scene_lane_count(scene, descriptor.lane_type))


def _single_driver_violations(scene):
    lane_count = _scene_lane_count(scene, "motion_driver")
    occupied = {}
    for clip in getattr(scene, "clips", []) or []:
        if getattr(clip, "role", "render") != "motion_driver":
            continue
        lane = int(getattr(clip, "track_index", 0) or 0)
        bounds = list(_media_item_bounds(clip))
        if lane < 0 or lane >= lane_count:
            yield _history_violation("driver_lane_missing", "Driver clip is on a missing driver lane",
                                     "clip", clip.clip_id, None, "motion_driver", lane, bounds)
        if lane in occupied:
            yield _history_violation("driver_lane_occupied", "Only one driver clip is allowed per driver lane",
                                     "clip", clip.clip_id, occupied[lane], "motion_driver", lane, bounds)
        occupied[lane] = clip.clip_id


def _validate_single_driver_per_lane(scene: Scene) -> None:
    # Preserve raising for callers whose exception path compensates a create.
    for violation in _single_driver_violations(scene):
        _raise_history_violation(violation)


def _preflight_driver_lane_target(scene: Scene, clip: ClipReference, target_role: str, target_lane: int) -> None:
    if target_role != "motion_driver":
        return
    lane_count = _scene_lane_count(scene, "motion_driver")
    if target_lane < 0 or target_lane >= lane_count:
        _mutation_error(
            f"Driver clip is on missing driver lane {target_lane}",
            409,
            "driver_lane_missing",
        )
    clip_id = getattr(clip, "clip_id", "") or ""
    for other in getattr(scene, "clips", []) or []:
        if other is clip or (clip_id and getattr(other, "clip_id", "") == clip_id):
            continue
        if getattr(other, "role", "render") != "motion_driver":
            continue
        if int(getattr(other, "track_index", 0) or 0) == target_lane:
            _mutation_error(
                "Only one driver clip is allowed per driver lane",
                409,
                "driver_lane_occupied",
            )


def _find_clip(scene: Scene, clip_id: str) -> ClipReference:
    clip = next((c for c in scene.clips if c.clip_id == clip_id), None)
    if not clip:
        _mutation_error(f"Clip not found: {clip_id}", 404, "item_not_found")
    return clip


def _find_audio_track(scene: Scene, track_id: str) -> AudioTrack:
    track = next((t for t in scene.audio_tracks if t.track_id == track_id), None)
    if not track:
        _mutation_error(f"Audio track not found: {track_id}", 404, "item_not_found")
    return track


def _find_guide(scene: Scene, frame_index: int) -> GuideFrame:
    guide = next((g for g in scene.guide_frames if g.frame_index == frame_index), None)
    if not guide:
        _mutation_error(f"No guide at frame {frame_index}", 404, "item_not_found")
    return guide


def _find_guide_by_id(scene: Scene, guide_id: str) -> GuideFrame:
    guide = next((g for g in scene.guide_frames if getattr(g, "guide_id", "") == guide_id), None)
    if not guide:
        _mutation_error(f"Guide not found: {guide_id}", 404, "item_not_found")
    return guide


def _find_prompt_section(scene: Scene, index: int) -> PromptSection:
    if index < 0 or index >= len(scene.prompt_sections):
        _mutation_error(f"Prompt section index out of range: {index}", 404, "item_not_found")
    return scene.prompt_sections[index]


def _find_prompt_section_by_id(scene: Scene, prompt_id: str) -> PromptSection:
    section = next((p for p in scene.prompt_sections if getattr(p, "prompt_id", "") == prompt_id), None)
    if not section:
        _mutation_error(f"Prompt section not found: {prompt_id}", 404, "item_not_found")
    return section


def _prompt_section_index(scene: Scene, section: PromptSection) -> int:
    for index, current in enumerate(scene.prompt_sections):
        if current is section:
            return index
    _mutation_error("Prompt section not found", 404, "item_not_found")


def _expected_matches(value, expected) -> bool:
    if isinstance(value, float) or isinstance(expected, float):
        try:
            return abs(float(value) - float(expected)) <= 1e-9
        except (TypeError, ValueError):
            return False
    return value == expected


def _validate_guide_identity(guide: GuideFrame, expected: dict | None) -> None:
    if not isinstance(expected, dict):
        return
    checks = {
        "guide_id": getattr(guide, "guide_id", ""),
        "frame_index": getattr(guide, "frame_index", 0),
        "asset_id": getattr(guide, "asset_id", ""),
        "source": getattr(guide, "source", ""),
        "strength": getattr(guide, "strength", 1.0),
        "muted": bool(getattr(guide, "muted", False)),
    }
    for key, current in checks.items():
        if key in expected and not _expected_matches(current, expected[key]):
            _mutation_error("Guide identity mismatch", 409, "identity_mismatch")


# The two media splits carry only what changes what the cut MEANS: where the
# item starts, and which lane and role it holds. Guard scope was measured
# against the live route, not reasoned about, because the obvious set is wrong.
#
# **`timeline_end_frame` is deliberately NOT guarded, and that is the whole
# design.** The plan that specified this landing named it, and implementing it
# showed why it cannot be there: the end is the field the author's OWN previous
# cut rewrites. Probed on a clip `[0,300]` with a first cut at 200 already
# landed, a queued second cut at frame 100 -- still inside the shortened
# `[0,200]`, and a cut that split correctly before this landing -- returned 409.
# Roughly half of every rapid-cut burst is that shape (any cut aimed left of an
# earlier one), so guarding the end would convert a working gesture into a
# refusal, which is a worse defect than the silent one being closed.
#
# Nothing is lost by dropping it, because the ANCHOR BOUNDS CHECK in
# `_apply_split_linked` asks the better question against LIVE state: "is the
# frame inside this item now". A stale cut aimed past the shortened end is
# refused there with `invalid_range`, loudly, which is exactly the outcome the
# tracked Critical entry asks for. `expected.timeline_end_frame` would only add
# "the end is not what you saw", which after an unrelated concurrent right-trim
# is over-guarding: the left half the author asked for is unchanged.
#
# `timeline_start_frame` IS load-bearing and the bounds check does not cover it.
# A clip moved from `[0,300]` to `[50,350]` still contains frame 100, but the
# cut would land 50 frames into different media than the author pointed at.
#
# Also deliberately excluded: `source_in_frame` / `source_out_frame` (a split is
# a timeline-geometry operation), `total_source_frames` (it carries two
# conflicting meanings once an item has been split once -- see the tracked entry
# about items sitting past the end of their own media), every presentation
# field, and link membership, which `apply_linked` rewrites as part of the split
# itself. `role` is in the clip set because `_split_clip_object` refuses a Driver
# clip: a concurrent conversion must refuse here rather than 409 deeper in.
#
# Permissive per key, like `_validate_guide_identity`: the dispatch decides which
# keys are MANDATORY through `_require_expected`. (That placement kept the legacy
# REST split routes working without `expected`. They were retired in write
# pipeline 1a, so nothing still needs it; the requirement has not moved yet.)
#
# Values are compared RAW, as the guide and prompt validators do. An earlier
# draft coerced with `int(... or 0)`, which would both mask a real difference on
# a tolerantly-deserialized fractional bound and refuse an honest client
# forever; `_expected_matches` already reconciles int against float.
_SPLIT_IDENTITY_LABELS = {
    "clip_id": "id", "track_id": "id", "role": "role",
    "timeline_start_frame": "start frame",
    "track_index": "lane", "lane_index": "lane",
}


def _refuse_split_identity(noun: str, key: str) -> None:
    """Name the field that moved. A guard that only says "mismatch" makes the
    user re-derive what happened from a timeline they can no longer trust."""
    _mutation_error(
        f"This {noun}'s {_SPLIT_IDENTITY_LABELS.get(key, key)} changed since the "
        "split was aimed, so the cut was refused rather than applied somewhere "
        "else",
        409, "identity_mismatch")


def _validate_clip_identity(clip: ClipReference, expected: dict | None) -> None:
    if not isinstance(expected, dict):
        return
    checks = {
        "clip_id": getattr(clip, "clip_id", ""),
        "timeline_start_frame": getattr(clip, "timeline_start_frame", 0),
        "track_index": getattr(clip, "track_index", 0),
        "role": getattr(clip, "role", "render"),
    }
    for key, current in checks.items():
        if key in expected and not _expected_matches(current, expected[key]):
            _refuse_split_identity("clip", key)


def _validate_audio_identity(track: AudioTrack, expected: dict | None) -> None:
    if not isinstance(expected, dict):
        return
    checks = {
        "track_id": getattr(track, "track_id", ""),
        "timeline_start_frame": getattr(track, "timeline_start_frame", 0),
        "lane_index": getattr(track, "lane_index", 0),
    }
    for key, current in checks.items():
        if key in expected and not _expected_matches(current, expected[key]):
            _refuse_split_identity("audio track", key)


def _validate_prompt_identity(section: PromptSection, expected: dict | None) -> None:
    if not isinstance(expected, dict):
        return
    checks = {
        "prompt_id": getattr(section, "prompt_id", ""),
        "start_frame": getattr(section, "start_frame", 0),
        "end_frame": getattr(section, "end_frame", 0),
        "prompt": getattr(section, "prompt", ""),
        "muted": bool(getattr(section, "muted", False)),
    }
    for key, current in checks.items():
        if key in expected and not _expected_matches(current, expected[key]):
            _mutation_error("Prompt section identity mismatch", 409, "identity_mismatch")
    if "channels" in expected:
        expected_channels = prompt_payload.normalize_channels(expected.get("channels"))
        if expected_channels != getattr(section, "channels", None):
            _mutation_error("Prompt section identity mismatch", 409, "identity_mismatch")
    if "channel_docs" in expected:
        expected_docs = prompt_context.normalize_channel_documents(
            expected.get("channel_docs"), expected.get("channels") or {},
            getattr(section, "channel_docs", {}).keys())
        current_docs = prompt_context.normalize_channel_documents(
            getattr(section, "channel_docs", {}), getattr(section, "channels", {}),
            getattr(section, "channel_docs", {}).keys())
        if prompt_context.content_hash(expected_docs) != prompt_context.content_hash(current_docs):
            _mutation_error("Prompt section identity mismatch", 409, "identity_mismatch")
    if "attachments" in expected:
        if prompt_context.content_hash(prompt_context.normalize_attachments(
                expected.get("attachments"))) != prompt_context.content_hash(
                    prompt_context.normalize_attachments(
                        getattr(section, "attachments", []))):
            _mutation_error("Prompt section identity mismatch", 409, "identity_mismatch")
    # `subject_ids` was never shipped as active UI state and is retired by
    # prompt_context_v1.  Old clients may still echo it; it is ignored rather
    # than converted into a different semantic model or causing a false 409.
    if "global_channel_exceptions" in expected:
        # A set, so the normalizer's sort makes this order-insensitive too.
        if (prompt_payload.normalize_channel_exceptions(expected["global_channel_exceptions"])
                != prompt_payload.normalize_channel_exceptions(
                    getattr(section, "global_channel_exceptions", None))):
            _mutation_error("Prompt section identity mismatch", 409, "identity_mismatch")



# Saved selections carry no durable id, so their identity is the value snapshot the
# caller read. Guides and prompt sections snapshot alongside a durable id; this is the
# same `expected` contract with the snapshot doing the whole job.
SAVED_SELECTION_IDENTITY_FIELDS = (
    "name", "start", "end", "pre_context_frames", "post_context_frames",
    "mask_pre_offset", "mask_post_offset",
)


def saved_selection_identity_snapshot(expected) -> dict | None:
    """The usable snapshot in a request body, or None.

    An empty or field-less dict constrains nothing, so it must NOT buy the identity
    addressing that lets the server re-resolve and retry — that is precisely the
    "acquire a stronger policy by omission" hazard `_apply_project_versioned_sync`
    exists to prevent. Such a body degrades to positional addressing, which is the
    safe direction: one attempt, refuse on conflict.
    """
    if not isinstance(expected, dict):
        return None
    if not any(key in expected for key in SAVED_SELECTION_IDENTITY_FIELDS):
        return None
    return expected


def _saved_selection_matches(entry, expected: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    return all(
        _expected_matches(entry.get(key), expected[key])
        for key in SAVED_SELECTION_IDENTITY_FIELDS
        if key in expected
    )


def saved_selection_list_snapshot(expected_list) -> list | None:
    """The whole list the caller saw, row snapshots in order, or None when unusable."""
    if not isinstance(expected_list, list):
        return None
    if not all(saved_selection_identity_snapshot(row) is not None for row in expected_list):
        return None
    return expected_list


def _saved_selection_list_unchanged(selections, expected_list: list | None) -> bool:
    """Whether the list still holds exactly the rows the caller saw, in order: the only
    proof that a position means what it meant. A version cannot prove it (the client's
    is the newest it has seen, not the one its list was read at); the content can."""
    if expected_list is None or len(expected_list) != len(selections):
        return False
    return all(_saved_selection_matches(entry, row)
               for entry, row in zip(selections, expected_list))


def _resolve_saved_selection_index(selections, idx: int, expected: dict | None,
                                   expected_list: list | None = None) -> int:
    """Which row the caller named, with the index as a hint and the snapshot as authority.

    Without a snapshot the index means whatever the document the caller read said it
    meant, and nothing else — so it is used as-is and the mutation gets no retry.

    With one, the index is used as-is only while the list is provably the one the
    caller saw (`expected_list`, the whole list in order). That keeps two identical
    selections resolving to the row the caller actually clicked, through any unrelated
    commit or resend. Once the list has changed, a position is no longer evidence, even
    one whose row still matches, because it may now hold the other twin: a single match
    is the caller's row wherever it drifted to, and two matches are genuinely
    ambiguous. Refusing is recoverable — the editor resyncs and the user clicks again —
    while acting on the wrong row is not.
    """
    if expected is None:
        if idx < 0 or idx >= len(selections):
            _mutation_error("Selection index out of range", 404, "selection_index_out_of_range")
        return idx
    if (0 <= idx < len(selections) and _saved_selection_matches(selections[idx], expected)
            and _saved_selection_list_unchanged(selections, expected_list)):
        return idx
    matches = [position for position, entry in enumerate(selections)
               if _saved_selection_matches(entry, expected)]
    if not matches:
        _mutation_error("Saved selection identity mismatch", 409, "identity_mismatch")
    if len(matches) > 1:
        _mutation_error(
            "Saved selection identity is ambiguous", 409, "identity_ambiguous")
    return matches[0]


def _prompt_overlapping_items(scene, start_frame, end_frame, ignore=None):
    ignored = list(ignore) if isinstance(ignore, (list, tuple)) else ([] if ignore is None else [ignore])
    for other in scene.prompt_sections:
        # Identity, not value equality: distinct identical sections still collide.
        if any(other is item for item in ignored):
            continue
        if _media_bounds_overlap(start_frame, end_frame, other.start_frame, other.end_frame):
            yield other


def _require_no_prompt_overlap(scene: Scene, start_frame: int, end_frame: int,
                               ignore=None) -> None:
    """Refuse newly authored overlap; preserve pre-existing stored overlaps."""
    if end_frame <= start_frame:
        _mutation_error("Prompt section range is invalid", 400, "invalid_range")
    for other in _prompt_overlapping_items(scene, start_frame, end_frame, ignore):
        _mutation_error("Prompt sections cannot overlap", 409, "prompt_overlap")


LINK_ITEM_TYPES = {"clip", "audio", "guide", "prompt"}


def _link_ref(item_type: str, item_id) -> dict:
    return {"type": str(item_type or ""), "id": str(item_id or "")}


def _link_ref_key(ref: dict) -> tuple[str, str]:
    return (str(ref.get("type", "") or ""), str(ref.get("id", "") or ""))


def _scene_existing_link_ids(scene: Scene) -> dict[str, set[str]]:
    return {
        "clip": {clip.clip_id for clip in getattr(scene, "clips", []) or []},
        "audio": {track.track_id for track in getattr(scene, "audio_tracks", []) or []},
        "guide": {getattr(guide, "guide_id", "") for guide in getattr(scene, "guide_frames", []) or []},
        "prompt": {getattr(section, "prompt_id", "") for section in getattr(scene, "prompt_sections", []) or []},
    }


def _prune_linked_item_groups(scene: Scene) -> None:
    groups = getattr(scene, "linked_item_groups", None)
    if not isinstance(groups, list):
        scene.linked_item_groups = []
        return
    existing = _scene_existing_link_ids(scene)
    normalized = []
    seen_group_ids = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id", "") or "")
        if not group_id or group_id in seen_group_ids:
            group_id = uuid.uuid4().hex[:8]
        items = []
        seen_items = set()
        for item in group.get("items", []) or []:
            if not isinstance(item, dict):
                continue
            item_type, item_id = _link_ref_key(item)
            key = (item_type, item_id)
            if item_type in LINK_ITEM_TYPES and item_id in existing.get(item_type, set()) and key not in seen_items:
                items.append(_link_ref(item_type, item_id))
                seen_items.add(key)
        if len(items) >= 2:
            normalized.append({"group_id": group_id, "items": items})
            seen_group_ids.add(group_id)
    scene.linked_item_groups = normalized


def _resolve_link_ref(scene: Scene, item_type: str, item_id: str):
    if item_type == "clip":
        return _find_clip(scene, item_id)
    if item_type == "audio":
        return _find_audio_track(scene, item_id)
    if item_type == "guide":
        return _find_guide_by_id(scene, item_id)
    if item_type == "prompt":
        return _find_prompt_section_by_id(scene, item_id)
    _mutation_error(f"Unsupported linked item type: {item_type}", 400, "invalid_link_type")


def _item_ref_from_selection(scene: Scene, item: dict) -> dict:
    if not isinstance(item, dict):
        _mutation_error("Linked item must be an object", 400)
    item_type = str(item.get("type", "") or "")
    if item_type not in LINK_ITEM_TYPES:
        _mutation_error(f"Unsupported linked item type: {item_type}", 400, "invalid_link_type")
    raw_id = item.get("id")
    # The caller's own snapshot of the row it means, validated at each point a
    # row is actually resolved. An earlier version checked it in a separate pass
    # that re-derived the resolution beside this one, and the two could disagree:
    # `{id: "mine", frame_index: 10}` had the guard read the guide at frame 10
    # while this resolved `mine` at frame 40, so a satisfied guard deleted a row
    # it never looked at. Validating here makes that impossible rather than
    # unlikely -- there is only one resolution to disagree with.
    expected = item.get("expected")
    expected = expected if isinstance(expected, dict) else None
    if item_type == "guide" and not item.get("id") and "frame_index" in item:
        guide = _find_guide(scene, _mutation_int(item.get("frame_index"), "guide frame_index"))
        _validate_guide_identity(guide, expected)
        return _link_ref("guide", getattr(guide, "guide_id", ""))
    if item_type == "prompt" and not item.get("id") and "index" in item:
        section = _find_prompt_section(scene, _mutation_int(item.get("index"), "prompt index"))
        _validate_prompt_identity(section, expected)
        return _link_ref("prompt", getattr(section, "prompt_id", ""))
    if item_type == "prompt" and raw_id is not None:
        raw_id_str = str(raw_id)
        if raw_id_str.isdigit() and not any(getattr(p, "prompt_id", "") == raw_id_str for p in scene.prompt_sections):
            section = _find_prompt_section(scene, int(raw_id_str))
            _validate_prompt_identity(section, expected)
            return _link_ref("prompt", getattr(section, "prompt_id", ""))
    if item_type == "guide" and raw_id is not None:
        raw_id_str = str(raw_id)
        if not any(getattr(g, "guide_id", "") == raw_id_str for g in scene.guide_frames):
            try:
                guide = _find_guide(scene, int(raw_id_str))
            except (TypeError, ValueError):
                guide = None
            # A frame index that resolves is validated like any other; one that
            # does not is a durable id this scene has never held, and falls
            # through to `_resolve_link_ref` to say so.
            if guide is not None:
                _validate_guide_identity(guide, expected)
                return _link_ref("guide", getattr(guide, "guide_id", ""))
    item_id = str(raw_id or "")
    _resolve_link_ref(scene, item_type, item_id)
    # The durable-id path: whichever row this names is the row that is acted on,
    # so validate that one rather than a positional re-derivation of it.
    if expected is not None:
        if item_type == "guide":
            _validate_guide_identity(
                next((value for value in scene.guide_frames
                      if str(getattr(value, "guide_id", "")) == item_id), None),
                expected)
        elif item_type == "prompt":
            _validate_prompt_identity(
                next((value for value in scene.prompt_sections
                      if str(getattr(value, "prompt_id", "")) == item_id), None),
                expected)
    return _link_ref(item_type, item_id)


def _link_group_for_ref(scene: Scene, ref: dict) -> dict | None:
    key = _link_ref_key(ref)
    for group in getattr(scene, "linked_item_groups", []) or []:
        if any(_link_ref_key(item) == key for item in group.get("items", []) or []):
            return group
    return None


def _expand_linked_refs(scene: Scene, refs: list[dict], apply_linked: bool = True) -> list[dict]:
    _prune_linked_item_groups(scene)
    ordered = []
    seen = set()
    for ref in refs:
        key = _link_ref_key(ref)
        if key not in seen:
            ordered.append(_link_ref(*key))
            seen.add(key)
        if not apply_linked:
            continue
        group = _link_group_for_ref(scene, ref)
        if not group:
            continue
        for item in group.get("items", []) or []:
            item_key = _link_ref_key(item)
            if item_key not in seen:
                ordered.append(_link_ref(*item_key))
                seen.add(item_key)
    return ordered


def _require_link_ref_unlocked(scene: Scene, ref: dict) -> None:
    item_type, item_id = _link_ref_key(ref)
    item = _resolve_link_ref(scene, item_type, item_id)
    if item_type == "clip":
        _require_clip_unlocked(scene, item)
    elif item_type == "audio":
        _require_audio_unlocked(scene, item)
    elif item_type == "guide":
        _require_lane_unlocked(scene, "guide")
    elif item_type == "prompt":
        _require_lane_unlocked(scene, "prompt")


def _require_link_refs_unlocked(scene: Scene, refs: list[dict]) -> None:
    for ref in refs:
        _require_link_ref_unlocked(scene, ref)


def _item_bounds(scene: Scene, ref: dict) -> tuple[int, int]:
    item_type, item_id = _link_ref_key(ref)
    item = _resolve_link_ref(scene, item_type, item_id)
    if item_type in {"clip", "audio"}:
        return int(item.timeline_start_frame), int(item.timeline_end_frame)
    if item_type == "guide":
        idx = int(item.frame_index)
        if idx == -1:
            # Pinned to the scene end: a linked move's delta is measured from
            # the frame it shows, never from the sentinel.
            idx = max(0, int(getattr(scene, "duration_frames", 0) or 0) - 1)
        return idx, idx + 1
    if item_type == "prompt":
        return int(item.start_frame), int(item.end_frame)
    _mutation_error(f"Unsupported linked item type: {item_type}", 400, "invalid_link_type")


def _add_link_group(scene: Scene, items: list[dict], group_id=None) -> dict:
    refs = []
    seen = set()
    for item in items:
        ref = _item_ref_from_selection(scene, item)
        key = _link_ref_key(ref)
        if key not in seen:
            refs.append(ref)
            seen.add(key)
    if len(refs) < 2:
        _mutation_error("A link group requires at least two existing items", 400, "invalid_link_group")
    _unlink_refs(scene, refs)
    # AFTER `_unlink_refs`, because that is the state the new group joins: a
    # group this very operation dissolves has released its id and must not
    # refuse the caller's.
    if not isinstance(getattr(scene, "linked_item_groups", None), list):
        scene.linked_item_groups = []
    taken = {str(group.get("group_id", "") or "")
             for group in scene.linked_item_groups if isinstance(group, dict)}
    minted = _client_link_group_id(group_id, taken)
    new_group_id = minted or uuid.uuid4().hex[:8]
    scene.linked_item_groups.append({"group_id": new_group_id, "items": refs})
    _prune_linked_item_groups(scene)
    # Look the group up BY ID rather than returning the dict just appended.
    # `_prune_linked_item_groups` rebuilds every group as a new dict, so the
    # appended one is not what the scene holds afterwards, and reporting it
    # could name a group the project does not carry -- the silent-substitution
    # failure this branch's whole id policy exists to prevent, arriving through
    # the return statement instead of through the id. The lookup is unambiguous:
    # `taken` was compared against every group present at append time, so no
    # earlier group holds `new_group_id` and prune cannot re-mint this one.
    #
    # A POSITIONAL walk was tried here and was wrong. Prune can drop the new
    # group outright, because "the ref resolved" and "prune can match the ref"
    # are not the same test: `_link_ref` coerces the row's id with
    # `str(item_id or "")` while `_scene_existing_link_ids` indexes the row's id
    # RAW, so a durable `guide_id` of `0`, `None` or `5` -- which
    # `GuideFrame.from_dict` accepts uncoerced -- resolves here and is discarded
    # one line later. `[-1]` then returned an unrelated group with HTTP 200, or
    # raised `IndexError` into a 500 when the scene had no other group.
    created = next((group for group in scene.linked_item_groups
                    if str(group.get("group_id", "") or "") == new_group_id), None)
    if created is None:
        # Not reachable from the editor, whose create paths coerce every durable
        # id to `str`; reachable from hand-edited or third-party `project.json`.
        # Refusing is the honest outcome either way: fewer than two of the named
        # rows can be addressed by a link ref, so the project holds no new link
        # and a 200 would say one was made.
        _mutation_error("A link group requires at least two existing items",
                        400, "invalid_link_group")
    return created


def _unlink_refs(scene: Scene, refs: list[dict]) -> None:
    keys = {_link_ref_key(ref) for ref in refs}
    next_groups = []
    for group in getattr(scene, "linked_item_groups", []) or []:
        items = [item for item in group.get("items", []) or [] if _link_ref_key(item) not in keys]
        if len(items) >= 2:
            next_groups.append({"group_id": group.get("group_id") or uuid.uuid4().hex[:8], "items": items})
    scene.linked_item_groups = next_groups


def _rewrite_link_groups_for_deleted(scene: Scene, refs: list[dict]) -> None:
    _unlink_refs(scene, refs)
    _prune_linked_item_groups(scene)


def _prompt_range_violations(targets):
    for section, start, end in targets.values():
        if end <= start:
            yield _history_violation("invalid_range", "Prompt section range is invalid",
                                     "prompt", section.prompt_id, None, "prompt", 0, [start, end], status=400)


def _prompt_target_bounds_violations(scene, targets):
    yield from _prompt_range_violations(targets)
    duration = int(getattr(scene, "duration_frames", 0) or 0)
    for section, start, end in targets.values():
        if start < 0 or (duration > 0 and end > duration):
            yield _history_violation("invalid_range", "Prompt section range is outside the scene",
                                     "prompt", section.prompt_id, None, "prompt", 0, [start, end])


def _prompt_target_overlap_violations(scene, targets):
    sections = [item[0] for item in targets.values()]
    ranges = list(targets.values())
    for index, (section, start, end) in enumerate(ranges):
        candidates = ranges[index + 1:] + [
            (other, other.start_frame, other.end_frame) for other in _prompt_overlapping_items(scene, start, end, sections)]
        for other, other_start, other_end in candidates:
            if other is not section and _media_bounds_overlap(start, end, other_start, other_end):
                yield _history_violation("prompt_overlap", "Prompt sections cannot overlap",
                                         "prompt", section.prompt_id, other.prompt_id, "prompt", 0,
                                         [[start, end], [other_start, other_end]])


def _validate_prompt_target_ranges(scene: Scene, targets: dict[str, tuple[PromptSection, int, int]]) -> None:
    for violation in _prompt_target_bounds_violations(scene, targets):
        _raise_history_violation(violation)
    for violation in _prompt_target_overlap_violations(scene, targets):
        _raise_history_violation(violation)


def _apply_ref_muted(scene: Scene, ref: dict, muted: bool) -> None:
    item_type, item_id = _link_ref_key(ref)
    item = _resolve_link_ref(scene, item_type, item_id)
    if item_type in {"clip", "audio", "guide", "prompt"}:
        item.muted = bool(muted)


def _apply_ref_bounds(scene: Scene, ref: dict, start: int, end: int,
                      old_start: int, old_end: int) -> None:
    item_type, item_id = _link_ref_key(ref)
    item = _resolve_link_ref(scene, item_type, item_id)
    if item_type == "clip":
        if start < 0 or end <= start:
            _mutation_error("Clip range is invalid", 400, "invalid_range")
        left_delta = start - old_start
        right_delta = end - old_end
        pure_move = left_delta == right_delta
        item.timeline_start_frame = start
        item.timeline_end_frame = end
        if left_delta and not pure_move:
            item.source_in_frame = int(getattr(item, "source_in_frame", 0) or 0) + left_delta
        if right_delta and not pure_move:
            item.source_out_frame = int(getattr(item, "source_out_frame", 0) or 0) + right_delta
        return
    if item_type == "audio":
        if start < 0 or end <= start:
            _mutation_error("Audio range is invalid", 400, "invalid_range")
        left_delta = start - old_start
        right_delta = end - old_end
        pure_move = left_delta == right_delta
        item.timeline_start_frame = start
        item.timeline_end_frame = end
        if left_delta and not pure_move:
            item.source_in_frame = int(getattr(item, "source_in_frame", 0) or 0) + left_delta
        return
    if item_type == "guide":
        frame = start
        duration = int(getattr(scene, "duration_frames", 0) or 0)
        if frame < 0 or (duration > 0 and frame >= duration):
            _mutation_error("Guide frame is outside the scene", 409, "invalid_range")
        item.frame_index = frame
        return
    if item_type == "prompt":
        item.start_frame = start
        item.end_frame = end
        scene.prompt_sections.sort(key=lambda section: section.start_frame)
        return


def _apply_linked_bounds_update(
    project: TimelineProject,
    scene: Scene,
    anchor_ref: dict,
    fields: dict,
    validate_lane_collision: bool = False,
    *,
    expected_lanes=None,
) -> None:
    if not isinstance(fields, dict):
        _mutation_error("Linked update requires fields", 400)
    refs = _expand_linked_refs(scene, [anchor_ref], True)
    _require_link_refs_unlocked(scene, refs)

    item_type, item_id = _link_ref_key(anchor_ref)
    old_bounds = {tuple(_link_ref_key(ref)): _item_bounds(scene, ref) for ref in refs}
    anchor_old_start, anchor_old_end = old_bounds[(item_type, item_id)]

    if set(fields.keys()) <= {"muted"} and "muted" in fields:
        for ref in refs:
            _apply_ref_muted(scene, ref, bool(fields["muted"]))
        return

    if item_type in {"clip", "audio"}:
        anchor_new_start = max(0, _mutation_int(
            fields.get("timeline_start_frame", anchor_old_start), "timeline_start_frame"))
        anchor_new_end = _mutation_int(
            fields.get("timeline_end_frame", anchor_old_end + (anchor_new_start - anchor_old_start)),
            "timeline_end_frame")
    elif item_type == "guide":
        anchor_new_start = _mutation_int(fields.get("frame_index", anchor_old_start), "frame_index")
        anchor_new_end = anchor_new_start + 1
    elif item_type == "prompt":
        anchor_new_start = _mutation_int(fields.get("start_frame", anchor_old_start), "start_frame")
        anchor_new_end = _mutation_int(fields.get("end_frame", anchor_old_end), "end_frame")
    else:
        _mutation_error(f"Unsupported linked item type: {item_type}", 400)

    delta_start = anchor_new_start - anchor_old_start
    delta_end = anchor_new_end - anchor_old_end
    pure_move = delta_start == delta_end
    prompt_targets = {}
    target_bounds = {}
    for ref in refs:
        key = tuple(_link_ref_key(ref))
        ref_type, ref_id = key
        old_start, old_end = old_bounds[key]
        if pure_move:
            next_start = old_start + delta_start
            next_end = old_end + delta_end
        else:
            next_start = old_start + delta_start if old_start == anchor_old_start else old_start
            next_end = old_end + delta_end if old_end == anchor_old_end else old_end
        # A member this write does not move is not rewritten: a delta-0 move (a
        # lane-only drag) or a trim that does not reach it. A guide is one frame,
        # so only its start counts -- and rewriting a scene-end guide at the
        # frame it shows would unpin it from the end (`_item_bounds`).
        if next_start == old_start and (next_end == old_end or ref_type == "guide"):
            continue
        target_bounds[key] = (next_start, next_end)
        if ref_type == "prompt":
            prompt_targets[ref_id] = (_resolve_link_ref(scene, ref_type, ref_id), next_start, next_end)

    _validate_prompt_target_ranges(scene, prompt_targets)
    media_targets = []
    for ref in refs:
        key = tuple(_link_ref_key(ref))
        ref_type, ref_id = key
        if ref_type not in {"clip", "audio"}:
            continue
        item = _find_clip(scene, ref_id) if ref_type == "clip" else _find_audio_track(scene, ref_id)
        next_start, next_end = target_bounds.get(key, old_bounds[key])
        lane_type, lane_index = _media_item_lane(item)
        media_targets.append((item, next_start, next_end, lane_type, lane_index))
    if validate_lane_collision and media_targets:
        _require_media_target_bounds_fit(scene, media_targets)
    for ref in refs:
        key = tuple(_link_ref_key(ref))
        if key not in target_bounds:
            continue
        old_start, old_end = old_bounds[key]
        next_start, next_end = target_bounds[key]
        _apply_ref_bounds(scene, ref, next_start, next_end, old_start, old_end)

    # Apply non-temporal anchor fields after linked temporal propagation.
    if item_type == "clip":
        anchor = _find_clip(scene, item_id)
        remaining = {key: value for key, value in fields.items()
                     if key not in {"timeline_start_frame", "timeline_end_frame", "muted"}}
        _apply_update_clip(project, scene, item_id, remaining, expected_lanes=expected_lanes)
        if "muted" in fields:
            anchor.muted = bool(fields["muted"])
    elif item_type == "audio":
        remaining = {key: value for key, value in fields.items()
                     if key not in {"timeline_start_frame", "timeline_end_frame", "muted"}}
        _apply_update_audio_track(scene, item_id, remaining, expected_lanes=expected_lanes)
        if "muted" in fields:
            _find_audio_track(scene, item_id).muted = bool(fields["muted"])
    elif item_type == "guide":
        guide = _find_guide_by_id(scene, item_id)
        for field in ("asset_id", "source", "strength", "muted"):
            if field in fields:
                setattr(guide, field, bool(fields[field]) if field == "muted" else fields[field])
    elif item_type == "prompt":
        section = _find_prompt_section_by_id(scene, item_id)
        if "channel_docs" in fields:
            section.set_channel_documents(fields["channel_docs"])
        elif isinstance(fields.get("channels"), dict):
            section.set_channels(prompt_payload.merge_channels(
                section.channels, fields["channels"]))
        elif "prompt" in fields:
            section.prompt = str(fields["prompt"])
        if "muted" in fields:
            section.muted = bool(fields["muted"])
        if "attachments" in fields:
            section.attachments = _validated_attachments(
                fields["attachments"], scene=scene, exclude_section=section)


_CLIENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{3,63}$")


def _client_id(raw_id, taken: "set[str]", label: str, *, blank: str = "absent",
               pattern=_CLIENT_ID_PATTERN, invalid_message: str = "") -> str:
    """A client-minted durable id for a new row, or "" when none was supplied.

    The one validator every create and id-bearing branch calls: split halves,
    link groups, Reference items, Library rows, clips, audio tracks, guides
    and prompt sections. The editor paints the new row under this id before the
    write answers, so its next write -- a mute, a trim, a split, a Remove --
    names it. The rule, and why:

    * A taken id is REFUSED `409 id_conflict`, never re-minted. A silently
      substituted id hands the caller back a row under a name its painted copy
      does not carry, so every edit authored against the painted row 404s (the
      `temp-clip-...` defect). A 409 is recoverable; a silent substitution is
      not.
    * A string, not anything that stringifies: `str(12345)` would pass the
      pattern and store a value whose TYPE the caller does not hold. A
      non-string or a pattern miss is `400 invalid_id`.
    * `blank="absent"` (the default) reads None or "" as "not supplied" and
      returns "", so the server mints, as these fields always did. `"invalid"`
      refuses a blank: split's key is present only when an id is meant, so a
      blank there is a caller bug.
    * `taken` is never added to here. Each call site owns its set, because what
      counts as taken differs per kind (`_taken_media_row_ids`,
      `_taken_scene_member_ids`, the scene's groups after `_unlink_refs`, the
      Library's ids plus those retired earlier in the batch), and whether two
      ids of one operation are compared with each other is the caller's call.

    `label` names the kind in both messages ("Link group id x is already in
    use"); `invalid_message`, when given, replaces the invalid one.

    No compatibility is owed for narrowing these fields: they are REST surface,
    not durable project data and not the published node contract, and stored
    ids are never revalidated -- only newly supplied ones.
    """
    if raw_id is None or raw_id == "":
        if blank == "invalid":
            _mutation_error(invalid_message or f"{label} id is not a usable id", 400, "invalid_id")
        return ""
    candidate = raw_id if isinstance(raw_id, str) else None
    if candidate is None or not pattern.match(candidate):
        _mutation_error(invalid_message or f"{label} id is not a usable id", 400, "invalid_id")
    if candidate in taken:
        _mutation_error(f"{label} id {candidate} is already in use", 409, "id_conflict")
    return candidate


def _client_split_half_id(right_ids, item_type: str, item_id: str,
                          taken: "set[str]") -> str:
    """The right half's client-minted id for a split, or "" (`_client_id`).

    Keyed by the LEFT ref rather than positionally, because under `apply_linked`
    several rows split inside one operation and each needs its own id -- while a
    member the client does not mint for, such as a prompt section whose right
    half `clone_for_split` builds, simply has no entry and stays
    server-authoritative. `taken` (the scene's clip and track ids) ACCUMULATES
    here, so two halves minted inside one operation cannot collide.
    """
    if not isinstance(right_ids, dict) or not right_ids:
        return ""
    raw_id = right_ids.get(f"{item_type}:{item_id}")
    if raw_id is None:
        return ""
    candidate = _client_id(raw_id, taken, "Split half", blank="invalid",
                           invalid_message=f"Split half id for {item_type} {item_id} is not a usable id")
    taken.add(candidate)
    return candidate


def _client_link_group_id(raw_id, taken: "set[str]") -> str:
    """A new link group's client-minted id, or "" (`_client_id`).

    `taken` is the scene's groups AFTER `_unlink_refs` (compared, not
    accumulated: one group per call), so a group this very operation dissolves
    has released its id. `_prune_linked_item_groups` would silently re-mint a
    colliding id, which is why the check runs here first.
    """
    return _client_id(raw_id, taken, "Link group")


def _client_reference_item_id(raw_id, taken: "set[str]") -> str:
    """A newly staged Reference item's client-minted id, or "" (`_client_id`).

    The staged bar is addressed by `reference_item_id` for the rest of its
    life, and the next gesture over it is usually an append, so a substituted
    id would 404 the author's second drop.
    """
    return _client_id(raw_id, taken, "Reference item")


def _taken_media_row_ids(project: TimelineProject, scene: Scene) -> "set[str]":
    """Clip and audio-track ids a new clip or track may not take.

    Unique project-wide by design (`api_duplicate_scene` re-mints them,
    `project_commit.snapshot_item_ids` diffs them, the generated-take merge
    skips a produced clip whose id exists), plus the ids this scene's LOADED
    document held: `_preserve_scene_unknown_fields` overlays unknown fields by
    these ids until the next save, so an id a delete retired earlier in the
    batch would inherit the deleted row's unknown fields.
    """
    taken: set[str] = set()
    for each in getattr(project, "scenes", None) or []:
        taken.update(str(getattr(clip, "clip_id", "") or "") for clip in each.clips)
        taken.update(str(getattr(track, "track_id", "") or "") for track in each.audio_tracks)
    if scene is not None and not any(each is scene for each in getattr(project, "scenes", None) or []):
        taken.update(str(getattr(clip, "clip_id", "") or "") for clip in scene.clips)
        taken.update(str(getattr(track, "track_id", "") or "") for track in scene.audio_tracks)
    raw = getattr(scene, "_raw_data", None)
    if isinstance(raw, dict):
        for field_name, key in (("clips", "clip_id"), ("audio_tracks", "track_id")):
            taken.update(str(row.get(key) or "") for row in raw.get(field_name) or []
                         if isinstance(row, dict))
    taken.discard("")
    return taken


def _taken_scene_member_ids(scene: Scene, field_name: str, key: str) -> "set[str]":
    """Guide or prompt ids a new guide or section of this scene may not take.

    Per scene, not project-wide: Duplicate Scene copies these ids unchanged, so
    they repeat across scenes by design. The scene's current ids plus those
    its loaded document held (the unknown-field overlay matches by them).
    """
    taken = {str(getattr(row, key, "") or "") for row in getattr(scene, field_name, None) or []}
    raw = getattr(scene, "_raw_data", None)
    if isinstance(raw, dict):
        taken.update(str(row.get(key) or "") for row in raw.get(field_name) or []
                     if isinstance(row, dict))
    taken.discard("")
    return taken


def _link_group_id_for(scene: Scene, item_type: str, item_id: str) -> str:
    """The id of the link group holding this row, or ""."""
    wanted = (str(item_type), str(item_id))
    for group in getattr(scene, "linked_item_groups", None) or []:
        if not isinstance(group, dict):
            continue
        if any(isinstance(ref, dict) and _link_ref_key(ref) == wanted
               for ref in group.get("items") or []):
            return str(group.get("group_id", "") or "")
    return ""


def _create_clip_client_ids(project: TimelineProject, scene: Scene, fields: dict, *,
                            makes_audio: bool) -> tuple[str, str, str]:
    """The clip, audio-track and link-group ids a `create_clip` adopts.

    Checked BEFORE any mint, lane change or extraction, so a refused id writes
    nothing (no derived audio file either). The audio id only when the create
    can produce audio, the group id only when it will also link (the
    `link_video_audio` the client sent from its own setting); otherwise both
    are ignored, because the client paints neither. Returns "" for an id the
    server should mint.
    """
    taken = _taken_media_row_ids(project, scene)
    clip_id = _client_id(fields.get("clip_id"), taken, "Clip")
    track_id = group_id = ""
    if makes_audio:
        if clip_id:
            taken.add(clip_id)
        track_id = _client_id(fields.get("audio_track_id"), taken, "Audio track")
        if fields.get("linked") is not False and fields.get("link_video_audio", True):
            groups = {str(group.get("group_id", "") or "")
                      for group in getattr(scene, "linked_item_groups", None) or []
                      if isinstance(group, dict)}
            group_id = _client_id(fields.get("link_group_id"), groups, "Link group")
    return clip_id, track_id, group_id


# A client-minted custom recipe id: the `custom:` namespace the server mints
# into, then the shape `_CLIENT_ID_PATTERN` accepts.
_CLIENT_RECIPE_ID_PATTERN = re.compile(r"^custom:[a-z0-9][a-z0-9_-]{3,63}$")


def _client_library_id(raw_id, taken: "set[str]", label: str, *,
                       pattern=_CLIENT_ID_PATTERN) -> str:
    """A client-minted durable id for a new Library row, or "" (`_client_id`).

    For the Reference Library's creates: `create_reference`'s op-level `reference_id`,
    `create_member`'s op-level `member_id`, and a `create_recipe` whose
    `fields.id` the client supplied. The editor paints the new row under this
    id before the write answers, so its next write -- an edit, a Remove, a stage
    onto the timeline -- names it; a server-substituted id would send those to a
    row that does not exist. A taken id is therefore refused `409 id_conflict`,
    never re-minted.

    `taken` is read by the caller at append time and includes the ids a delete
    retired earlier in the same batch: `_preserve_project_unknown_fields`
    overlays the loaded document's unknown fields by `reference_id` and
    `member_id` until the next save, so a reused id would inherit the deleted
    row's unknown fields.

    `""` or None is ABSENT (the server mints, as before).
    """
    return _client_id(raw_id, taken, label, pattern=pattern)


def _split_clip_object(scene: Scene, clip: ClipReference, split_frame: int,
                       right_id: str = "") -> ClipReference:
    if getattr(clip, "role", "render") == "motion_driver":
        _mutation_error("Driver clips cannot be split", 409, "driver_clip_split_refused")
    if split_frame <= clip.timeline_start_frame or split_frame >= clip.timeline_end_frame:
        _mutation_error("Split frame must be within clip range", 400, "invalid_range")
    source_offset = split_frame - clip.timeline_start_frame
    source_split = (clip.source_in_frame or 0) + source_offset
    orig_source_out = clip.source_out_frame or clip.timeline_end_frame - clip.timeline_start_frame
    left_source_in = clip.source_in_frame or 0
    right = ClipReference(
        # `_apply_create_guide`'s pattern: take the caller's id when it gave
        # one, mint otherwise. Validated and collision-checked by
        # `_client_split_half_id` before it reaches here.
        clip_id=str(right_id or uuid.uuid4().hex[:8]),
        source_path=clip.source_path,
        timeline_start_frame=split_frame,
        timeline_end_frame=clip.timeline_end_frame,
        source_in_frame=source_split,
        source_out_frame=orig_source_out,
        total_source_frames=orig_source_out - source_split,
        source_origin_frame=source_split,
        opacity=getattr(clip, "opacity", 1.0),
        track_index=clip.track_index,
        role=getattr(clip, "role", "render"),
        strength=getattr(clip, "strength", 1.0),
        muted=getattr(clip, "muted", False),
        fit_mode=getattr(clip, "fit_mode", "pad_edge"),
        crop_position=getattr(clip, "crop_position", "center"),
        prompt=getattr(clip, "prompt", ""),
        is_generated=getattr(clip, "is_generated", False),
        generation_params=dict(getattr(clip, "generation_params", {}) or {}),
        takes=list(getattr(clip, "takes", []) or []),
        active_take=int(getattr(clip, "active_take", 0) or 0),
        take_metadata=dict(getattr(clip, "take_metadata", {}) or {}),
    )
    clip.timeline_end_frame = split_frame
    clip.source_out_frame = source_split
    clip.total_source_frames = source_split - left_source_in
    clip.source_origin_frame = left_source_in
    scene.clips.append(right)
    return right


def _split_audio_object(scene: Scene, track: AudioTrack, split_frame: int,
                        right_id: str = "") -> AudioTrack:
    if split_frame <= track.timeline_start_frame or split_frame >= track.timeline_end_frame:
        _mutation_error("Split frame must be within track range", 400, "invalid_range")
    source_offset = split_frame - track.timeline_start_frame
    source_split = (track.source_in_frame or 0) + source_offset
    orig_end_frame = track.timeline_end_frame
    right_duration = orig_end_frame - split_frame
    left_duration = split_frame - track.timeline_start_frame
    right = AudioTrack(
        track_id=str(right_id or uuid.uuid4().hex[:8]),
        source_path=track.source_path,
        timeline_start_frame=split_frame,
        timeline_end_frame=orig_end_frame,
        source_in_frame=source_split,
        total_source_frames=right_duration,
        source_origin_frame=source_split,
        volume=getattr(track, "volume", 1.0),
        muted=getattr(track, "muted", False),
        lane_index=track.lane_index,
    )
    track.timeline_end_frame = split_frame
    track.total_source_frames = left_duration
    track.source_origin_frame = track.source_in_frame or 0
    scene.audio_tracks.append(right)
    return right


def _split_prompt_object(scene: Scene, section: PromptSection, split_frame: int) -> PromptSection:
    if split_frame <= section.start_frame or split_frame >= section.end_frame:
        _mutation_error("Split frame must be within prompt section range", 400, "invalid_range")
    right_documents, right_attachments = prompt_context.clone_for_split(
        getattr(section, "channel_docs", {}), getattr(section, "attachments", []))
    right = PromptSection(
        start_frame=split_frame,
        end_frame=section.end_frame,
        channels=dict(getattr(section, "channels", {}) or {}),
        muted=bool(getattr(section, "muted", False)),
        channel_docs=right_documents,
        attachments=right_attachments,
        global_channel_exceptions=list(
            getattr(section, "global_channel_exceptions", []) or []),
    )
    section.end_frame = split_frame
    scene.prompt_sections.append(right)
    scene.prompt_sections.sort(key=lambda item: item.start_frame)
    return right


def _apply_split_linked(scene: Scene, anchor_ref: dict, split_frame: int,
                        apply_linked: bool = True, right_ids=None) -> dict:
    refs = _expand_linked_refs(scene, [anchor_ref], apply_linked)
    _require_link_refs_unlocked(scene, refs)
    split_frame = _mutation_int(split_frame, "frame")
    # The anchor -- and only the anchor -- must actually contain the frame.
    #
    # Without this, an anchor whose bounds moved under the request falls into the
    # `else` arm of the loop below, is filed as a left or right group member, and
    # the whole call returns `split_count: 0` with HTTP 200: the tracked Critical
    # defect, where a cut aimed at a clip the server had already shortened did
    # nothing, said nothing, and still paid a full document write.
    #
    # Anchor-SCOPED because a linked partner legitimately lies wholly left or
    # right of the cut -- `_item_bounds` gives a guide `[idx, idx + 1]`, so a
    # linked guide can never satisfy the comparison. `split_count == 0` is not
    # inherently an error and `split_count == len(refs)` is never a valid
    # assertion; only the anchor's own emptiness is a refusal.
    #
    # 400 `invalid_range`, the code and wording `_split_clip_object` already uses
    # for the same condition, and NOT 409, because this arm is the one an author
    # reaches by aiming at a frame the item never spanned. The other staleness --
    # the item is not the row you saw -- is answered earlier and separately by
    # the dispatch branch's `expected` comparison, with 409 `identity_mismatch`.
    # Note the two do not overlap: `timeline_end_frame` is deliberately outside
    # that comparison, so a cut aimed past an end an earlier cut moved arrives
    # here rather than there. That is the common case, and this is its answer.
    anchor_type, _anchor_id = _link_ref_key(anchor_ref)
    anchor_start, anchor_end = _item_bounds(scene, anchor_ref)
    if not anchor_start < split_frame < anchor_end:
        _mutation_error(
            f"Split frame {split_frame} is outside the {anchor_type} being split "
            f"({anchor_start}-{anchor_end})",
            400, "invalid_range")
    for ref in refs:
        item_type, item_id = _link_ref_key(ref)
        if item_type != "clip":
            continue
        clip = _find_clip(scene, item_id)
        start, end = _item_bounds(scene, ref)
        if start < split_frame < end and getattr(clip, "role", "render") == "motion_driver":
            _mutation_error("Driver clips cannot be split", 409, "driver_clip_split_refused")
    left_refs = []
    right_refs = []
    split_results = {}
    # Every durable id a client-minted right half must not land on. Built
    # once, from live state, and then ADDED TO as each half is minted, so
    # two halves inside one linked split cannot be given the same id either.
    taken_ids = {str(getattr(item, "clip_id", "")) for item in scene.clips}
    taken_ids |= {str(getattr(item, "track_id", "")) for item in scene.audio_tracks}

    for ref in refs:
        item_type, item_id = _link_ref_key(ref)
        start, end = _item_bounds(scene, ref)
        if start < split_frame < end:
            if item_type == "clip":
                right = _split_clip_object(
                    scene, _find_clip(scene, item_id), split_frame,
                    _client_split_half_id(right_ids, "clip", item_id, taken_ids))
                left_refs.append(ref)
                right_ref = _link_ref("clip", right.clip_id)
                right_refs.append(right_ref)
                split_results[item_id] = {"left": ref, "right": right_ref}
            elif item_type == "audio":
                right = _split_audio_object(
                    scene, _find_audio_track(scene, item_id), split_frame,
                    _client_split_half_id(right_ids, "audio", item_id, taken_ids))
                left_refs.append(ref)
                right_ref = _link_ref("audio", right.track_id)
                right_refs.append(right_ref)
                split_results[item_id] = {"left": ref, "right": right_ref}
            elif item_type == "prompt":
                right = _split_prompt_object(scene, _find_prompt_section_by_id(scene, item_id), split_frame)
                left_refs.append(ref)
                right_ref = _link_ref("prompt", right.prompt_id)
                right_refs.append(right_ref)
                split_results[item_id] = {"left": ref, "right": right_ref}
            else:
                left_refs.append(ref)
        else:
            left_overlap = max(0, min(end, split_frame) - start)
            right_overlap = max(0, end - max(start, split_frame))
            if right_overlap > left_overlap:
                right_refs.append(ref)
            else:
                left_refs.append(ref)

    if apply_linked:
        _unlink_refs(scene, refs)
        if len(left_refs) >= 2:
            scene.linked_item_groups.append({"group_id": uuid.uuid4().hex[:8], "items": left_refs})
        if len(right_refs) >= 2:
            scene.linked_item_groups.append({"group_id": uuid.uuid4().hex[:8], "items": right_refs})
        _prune_linked_item_groups(scene)

    return {
        "type": "split_linked_items" if apply_linked else "split_item",
        "frame": split_frame,
        "split_count": len(split_results),
        "left_items": left_refs,
        "right_items": right_refs,
    }


def _prompt_edit_agrees(part, current, value):
    """Whether a refused prompt record already holds the author's value.

    A document agrees by content: raw, then normalized. An attachment agrees
    only on raw equality (identity is checked by the caller): it is atomic, the
    stored record is kept as is (tri-state `enabled`, unknown capability
    fields), and a normalized match would let a sparse value stand in for a
    richer stored record.
    """
    if prompt_context.content_hash(current) == prompt_context.content_hash(value):
        return True
    if part != "documents" or current is None or value is None:
        return False
    return (_prompt_document_shape(prompt_context.normalize_prompt_document(current))
            == _prompt_document_shape(prompt_context.normalize_prompt_document(value)))


def _prompt_document_shape(document):
    """A document's content without node ids: adjacent text runs merged, empty
    runs dropped, attachment anchors by id. Mirrors `documentShape` in
    `web/js/prompt_edit_intent.js`, which the browser uses for the same call."""
    shape = []
    for node in (document or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        if node.get("type") == "text":
            text = str(node.get("text") or "")
            if not text:
                continue
            if shape and shape[-1][0] == "text":
                shape[-1] = ("text", shape[-1][1] + text)
            else:
                shape.append(("text", text))
        else:
            shape.append((str(node.get("type") or ""), str(node.get("attachment_id") or ""),
                          str(node.get("capability_id") or "")))
    return shape


def _prompt_anchor_ids(documents) -> set:
    """Attachment ids anchored inline anywhere in a channel-document map."""
    anchored = set()
    for document in (documents or {}).values():
        if not isinstance(document, dict):
            continue
        for node in document.get("nodes") or []:
            if isinstance(node, dict) and node.get("type") == "attachment":
                anchored.add(str(node.get("attachment_id") or ""))
    return anchored


def _newly_unanchored_inline(before_documents, before_attachments,
                             after_documents, after_attachments, *, created=True) -> list:
    """Inline-only records a write would leave with no inline anchor.

    A Prompt link or Vocal event lives only through its anchor in the text;
    without one it compiles as the blocking `unanchored_inline_attachment`
    (bug tracker L3). A record counts when the write removed its last anchor,
    or (`created`) when an authoring write created it unanchored. Legacy
    orphans the write did not touch pass, so old projects stay editable; the
    scope row's remove action is their way out. Section scope only: these kinds
    are invalid in global scope whatever their anchors, and the compiler says so.
    """
    before_anchored = _prompt_anchor_ids(before_documents)
    after_anchored = _prompt_anchor_ids(after_documents)
    before_ids = {str((row or {}).get("attachment_id") or "")
                  for row in before_attachments or [] if isinstance(row, dict)}
    result = []
    for row in after_attachments or []:
        if not isinstance(row, dict) or row.get("kind") not in prompt_context.INLINE_ONLY_KINDS:
            continue
        attachment_id = str(row.get("attachment_id") or "")
        if attachment_id in after_anchored:
            continue
        if attachment_id in before_anchored or (created and attachment_id not in before_ids):
            result.append(attachment_id)
    return result


_UNANCHORED_INLINE_MESSAGE = (
    "This change would leave a Prompt link or Vocal event chip with no place in the "
    "text. Your draft was not saved.")


def _merge_prompt_edit_fields(fields, documents, attachments, *, global_scope=False):
    """Compare touched records, then merge into current state under the write lock.

    Project-version healing may retry this intent, never stale row snapshots.
    An attachment remains atomic: edits to the same chip require user resolution.
    """
    edit = fields.get("prompt_edit")
    if edit is None:
        return fields
    if not isinstance(edit, dict) or set(edit) - {"documents", "attachments"}:
        _mutation_error("Invalid prompt edit intent", 400)
    docs = copy.deepcopy(documents or {})
    chips = {row["attachment_id"]: copy.deepcopy(row) for row in attachments or []}
    for part, target in (("documents", docs), ("attachments", chips)):
        changes = edit.get(part, {})
        if not isinstance(changes, dict):
            _mutation_error("Invalid prompt edit records", 400)
        for key, change in changes.items():
            if not isinstance(change, dict) or set(change) != {"expected", "value"}:
                _mutation_error("Prompt edits require expected and value", 400)
            if change["value"] is not None and not isinstance(change["value"], dict):
                _mutation_error("Prompt edit values must be objects or null", 400)
            current = target.get(key)
            expected = change["expected"]
            value = change["value"]
            if part == "attachments" and value is not None and value.get("attachment_id") != key:
                _mutation_error("Prompt attachment identity mismatch", 400)
            matches = (prompt_context.content_hash(current)
                       == prompt_context.content_hash(expected))
            if not matches and current is not None and expected is not None:
                # Browser authoring deliberately stores sparse capability records;
                # the durable write normalizes them. Compare the normalized shapes
                # only after a raw miss: the document normalizer may mint node ids,
                # so normalizing two already-equal raw values could manufacture a
                # conflict instead of healing one.
                normalizer = (prompt_context.normalize_prompt_document
                              if part == "documents"
                              else prompt_context.normalize_attachment)
                matches = (prompt_context.content_hash(normalizer(current))
                           == prompt_context.content_hash(normalizer(expected)))
            if not matches and _prompt_edit_agrees(part, current, value):
                # Agreement: what the author sends is already stored, so the
                # record settles whatever its `expected`, with no write. A
                # browser whose base fell behind its own acknowledged save
                # stops being refused for text the server already holds (bug
                # tracker L6). Any other difference still refuses below.
                continue
            if not matches:
                _mutation_error(
                    "This prompt field changed elsewhere. Your draft was not saved.",
                    409, "prompt_edit_conflict", {
                        "record_kind": "document" if part == "documents" else "attachment",
                        "record_key": str(key),
                        "current": copy.deepcopy(current),
                    })
            if value is None:
                target.pop(key, None)
            else:
                target[key] = copy.deepcopy(value)
    orphaned = [] if global_scope else _newly_unanchored_inline(
        documents, attachments, docs, list(chips.values()))
    if orphaned:
        # Name the record the author can resolve: the touched document that
        # held the last anchor (its stored text keeps it), else the record
        # this edit created without one (nothing stored).
        attachment_id = orphaned[0]
        stored_documents = documents or {}
        culprit = next((key for key in (edit.get("documents") or {})
                        if attachment_id in _prompt_anchor_ids({key: stored_documents.get(key)})
                        and attachment_id not in _prompt_anchor_ids({key: docs.get(key)})), None)
        _mutation_error(
            _UNANCHORED_INLINE_MESSAGE, 409, "prompt_edit_conflict",
            {"record_kind": "document", "record_key": str(culprit),
             "current": copy.deepcopy(stored_documents.get(culprit))}
            if culprit is not None else
            {"record_kind": "attachment", "record_key": attachment_id,
             "current": copy.deepcopy(next((row for row in attachments or []
                                             if row.get("attachment_id") == attachment_id), None))})
    prefix = "global_" if global_scope else ""
    result = {key: value for key, value in fields.items() if key != "prompt_edit"}
    if edit.get("documents"):
        result[prefix + "channel_docs"] = docs
    if edit.get("attachments"):
        result[prefix + "attachments"] = list(chips.values())
    return result


_DIRECT_GLOBAL_PROMPT_FIELDS = frozenset({
    "prompt", "global_channels", "global_channel_docs", "global_attachments",
})
_DIRECT_SECTION_PROMPT_FIELDS = frozenset({
    "prompt", "channels", "channel_docs", "attachments",
})


def _require_prompt_mutation_contract(fields, expected, *, global_scope=False):
    """Refuse retryable prompt row writes that carry no compare state."""
    if not isinstance(fields, dict):
        _mutation_error("Prompt mutation fields must be an object", 400)
    direct_fields = (_DIRECT_GLOBAL_PROMPT_FIELDS if global_scope
                     else _DIRECT_SECTION_PROMPT_FIELDS) & fields.keys()
    if fields.get("prompt_edit") is not None:
        if direct_fields:
            _mutation_error(
                "Prompt edit intents cannot include direct prompt row fields",
                400, "invalid_prompt_edit_intent")
        return
    if not direct_fields:
        return
    if not isinstance(expected, dict):
        _mutation_error(
            "Direct prompt writes require exact expected state",
            400, "prompt_edit_expectation_required")
    required = set(direct_fields)
    # Replacing the flat mirror rebuilds the canonical document bag, so the
    # mirror alone is not enough compare state for a safe replay.
    if global_scope and "prompt" in direct_fields:
        required.add("global_channel_docs")
    missing = required - expected.keys()
    if missing:
        _mutation_error(
            "Direct prompt writes require exact expected state",
            400, "prompt_edit_expectation_required")


def _validate_global_prompt_expectations(scene, expected):
    if not isinstance(expected, dict):
        return
    if ("prompt" in expected
            and not _expected_matches(scene.prompt, expected["prompt"])):
        _mutation_error("Global prompt changed elsewhere. Your draft was not saved.",
                        409, "prompt_edit_conflict")
    if "global_channels" in expected:
        wanted = prompt_payload.normalize_channels(expected["global_channels"])
        current = prompt_payload.normalize_channels(scene.global_channels)
        if prompt_context.content_hash(wanted) != prompt_context.content_hash(current):
            _mutation_error("Global prompt changed elsewhere. Your draft was not saved.",
                            409, "prompt_edit_conflict")
    if "global_channel_docs" in expected:
        wanted = prompt_context.normalize_channel_documents(
            expected["global_channel_docs"], expected.get("global_channels") or {},
            (expected.get("global_channel_docs") or {}).keys())
        current = prompt_context.normalize_channel_documents(
            scene.global_channel_docs, scene.global_channels,
            scene.global_channel_docs.keys())
        if prompt_context.content_hash(wanted) != prompt_context.content_hash(current):
            _mutation_error("Global prompt changed elsewhere. Your draft was not saved.",
                            409, "prompt_edit_conflict")
    if "global_attachments" in expected:
        wanted = prompt_context.normalize_attachments(expected["global_attachments"])
        current = prompt_context.normalize_attachments(scene.global_attachments)
        if prompt_context.content_hash(wanted) != prompt_context.content_hash(current):
            _mutation_error("Global prompt changed elsewhere. Your draft was not saved.",
                            409, "prompt_edit_conflict")


# The longest scene an author may write. The browser holds the same number as
# `MAX_SCENE_DURATION_FRAMES` in `web/js/editor_settings.js`
# (`tests/test_scene_duration_cap.py` keeps the two equal).
MAX_SCENE_DURATION_FRAMES = 99999


def _authored_scene_duration(value) -> int:
    """A duration a writer was sent: an integer, floored at 0."""
    return max(0, _mutation_int(value, "duration_frames"))


def _require_scene_duration_within_cap(scene: Scene, previous: int) -> None:
    """Refuse a write that raises a scene's duration above the cap.

    Run once after every field is written, because an fps retime writes the
    duration too. A write may always LOWER the duration, so a project already
    holding a longer scene loads, takes unrelated edits and can be corrected.
    Only authored writes pass through here: history restore, scene import and
    project load build scenes with `Scene.from_dict` and are never capped.
    """
    duration = int(getattr(scene, "duration_frames", 0) or 0)
    if duration > MAX_SCENE_DURATION_FRAMES and duration > int(previous or 0):
        _mutation_error(f"A scene may be at most {MAX_SCENE_DURATION_FRAMES} frames long.",
                        400, "duration_limit")


def _apply_scene_fields(project: TimelineProject, scene: Scene, fields: dict) -> None:
    if not isinstance(fields, dict):
        _mutation_error("update_scene_fields requires fields", 400)
    fields = _merge_prompt_edit_fields(fields, scene.global_channel_docs,
                                       scene.global_attachments, global_scope=True)
    previous_duration = int(getattr(scene, "duration_frames", 0) or 0)
    if "name" in fields:
        scene.name = str(fields["name"])
    if "duration_frames" in fields:
        # A Reference item is never moved or resized by a duration change; one
        # lying past the new end stays as authored, like a clip or audio track.
        scene.duration_frames = _authored_scene_duration(fields["duration_frames"])
    if "prompt" in fields:
        _require_lane_unlocked(scene, "prompt_global")
        scene.set_global_prompt(fields["prompt"])
    if "global_channel_docs" in fields:
        _require_lane_unlocked(scene, "prompt_global")
        scene.set_global_channel_documents(fields["global_channel_docs"])
    elif "global_channels" in fields:
        _require_lane_unlocked(scene, "prompt_global")
        try:
            scene.set_global_channels(fields["global_channels"])
        except ValueError as exc:
            if str(exc) == "structured_edit_conflict":
                _mutation_error(
                    "This prompt contains Context chips and requires a structured edit",
                    409,
                    "structured_edit_conflict",
                )
            raise
    if "global_attachments" in fields:
        _require_lane_unlocked(scene, "prompt_global")
        scene.global_attachments = _validated_attachments(
            fields["global_attachments"], scene=scene, exclude_global=True)
    if "prompt_context_profile_id" in fields:
        scene.prompt_context_profile_id = str(fields["prompt_context_profile_id"] or "")
    if "prompt_context_profile_config" in fields:
        scene.prompt_context_profile_config = (
            dict(fields["prompt_context_profile_config"])
            if isinstance(fields["prompt_context_profile_config"], dict) else {})
    if "generation_params" in fields:
        scene.generation_params = fields["generation_params"] if isinstance(fields["generation_params"], dict) else {}
    if "width" in fields:
        scene.width = max(0, int(fields["width"]))
    if "height" in fields:
        scene.height = max(0, int(fields["height"]))
    if "fps" in fields:
        old_fps = effective_scene_fps(project, scene)
        new_scene_fps = max(0.0, float(fields["fps"]))
        previous_scene_fps = scene.fps
        scene.fps = new_scene_fps
        new_fps = effective_scene_fps(project, scene)
        scene.fps = previous_scene_fps
        if new_fps != old_fps:
            _require_scene_queue_idle(project, scene.scene_id)
            retime_scene_geometry(scene, old_fps, new_fps)
        scene.fps = new_scene_fps
    # Lane counts are not scene fields: the dispatch branch refuses them, and
    # lanes change through `set_lane_count` with its prior count.
    _ensure_scene_lane_config_lengths(scene)
    _require_scene_duration_within_cap(scene, previous_duration)


_REFERENCE_RECIPE_PRESET_IDS = frozenset(
    str(preset["id"]) for preset in ALL_REFERENCE_RECIPE_PRESETS)

# A recipe patch's prior value for a key the stored section does not hold.
_RECIPE_PATCH_ABSENT = {"$absent": True}
# Every `(section, key)` a recipe declares; a patch names nothing else.
_RECIPE_PATCH_KEYS = frozenset(
    (str(field["section"]), str(field["key"])) for field in REFERENCE_RECIPE_FIELDS)


def _recipe_patch_value_equal(stored, prior) -> bool:
    """Whether a stored recipe value is the value a patch's author saw.

    Compared as JSON values: the editor spells a stored `24.0` as `24`, so
    numbers compare by value, but a boolean never equals a number, as Python's
    `True == 1` would have it.
    """
    if isinstance(stored, bool) or isinstance(prior, bool):
        return isinstance(stored, bool) and isinstance(prior, bool) and stored == prior
    if isinstance(stored, (int, float)) and isinstance(prior, (int, float)):
        return stored == prior
    if isinstance(stored, list) and isinstance(prior, list):
        return len(stored) == len(prior) and all(
            _recipe_patch_value_equal(left, right) for left, right in zip(stored, prior))
    if isinstance(stored, dict) and isinstance(prior, dict):
        return stored.keys() == prior.keys() and all(
            _recipe_patch_value_equal(stored[key], prior[key]) for key in stored)
    return type(stored) is type(prior) and stored == prior


def _reference_recipe_patch(raw_patch, expected) -> tuple[dict, dict]:
    """A per-field recipe patch and the priors that guard it, validated.

    The patch is `{hard?: {key: value}, soft?: {key: value}}`, naming only keys
    `REFERENCE_RECIPE_FIELDS` declares in that section. `expected.
    reference_recipe_fields` must name exactly the same keys, each with the
    value its author saw (`{"$absent": true}` for a key the recipe lacked).
    Values are not validated: a whole-value write stores them as sent, and a
    patch must store what the editor painted.
    """
    def refuse(message: str) -> None:
        _mutation_error(message, 400, "invalid_reference_recipe")

    if not isinstance(raw_patch, dict) or not raw_patch:
        refuse("A recipe patch must name at least one field")
    priors = expected.get("reference_recipe_fields") if isinstance(expected, dict) else None
    if not isinstance(priors, dict) or set(priors) != set(raw_patch):
        refuse("A recipe patch must carry the prior value of every field it names")
    for section, values in raw_patch.items():
        if not isinstance(values, dict) or not values:
            refuse("A recipe patch section must name at least one field")
        unknown = sorted(str(key) for key in values
                         if (section, key) not in _RECIPE_PATCH_KEYS)
        if unknown:
            refuse(f"Unsupported recipe fields: {', '.join(unknown)}")
        section_priors = priors[section]
        if not isinstance(section_priors, dict) or set(section_priors) != set(values):
            refuse("A recipe patch must carry the prior value of every field it names")
    return raw_patch, priors


def _patched_reference_lane_recipe(stored: ReferenceLaneRecipe, patch: dict,
                                   priors: dict) -> ReferenceLaneRecipe:
    """The lane recipe with `patch` applied, or a refusal naming why not.

    Every prior is compared before any key is written, so a refused patch
    writes nothing. The result goes through the same `ReferenceLaneRecipe.
    from_dict` as a whole-value write, keeping `lane_id`, `recipe_id` and
    `media_kind`.
    """
    stored_data = stored.to_dict()
    recipe = copy.deepcopy(stored_data["recipe"])
    for section, values in patch.items():
        current = recipe.get(section, {})
        if not isinstance(current, dict):
            # Tolerant loading keeps a malformed section as stored; replacing
            # it key by key would discard it.
            _mutation_error("This lane's recipe cannot be edited one setting at a time",
                            409, "reference_recipe_unpatchable")
        for key in values:
            prior = priors[section][key]
            seen = (key not in current
                    if _recipe_patch_value_equal(prior, _RECIPE_PATCH_ABSENT)
                    else key in current and _recipe_patch_value_equal(current[key], prior))
            if not seen:
                _mutation_error("This recipe setting changed before your edit saved.",
                                409, "identity_mismatch")
    for section, values in patch.items():
        recipe[section] = {**recipe.get(section, {}), **copy.deepcopy(values)}
    return ReferenceLaneRecipe.from_dict({**stored_data, "recipe": recipe})


def _apply_lane_config(project: TimelineProject, scene: Scene, op: dict) -> dict:
    """Scoped per-lane config update (mutation-integrity F1).

    Writes exactly one lane/track config, so a client can never clobber lanes it
    did not touch (the whole-list `update_lane_configs` was removed in write
    pipeline Phase 4).
    Deliberately NO `_require_lane_unlocked`: toggling `locked` itself must
    work on a locked lane.
    """
    fields = op.get("fields")
    if not isinstance(fields, dict):
        _mutation_error("update_lane_config requires fields", 400)
    lane_type = str(op.get("lane_type", ""))
    descriptor = descriptor_for_lane_type(lane_type)
    if descriptor is not None and descriptor.fixed_config_attr:
        attr = descriptor.fixed_config_attr
        config = getattr(scene, attr, None)
        if config is None:
            config = LaneConfig()
            setattr(scene, attr, config)
        lane_index = 0
    elif descriptor is not None and descriptor.variable:
        lane_index = _mutation_int(op.get("lane_index", 0), "lane_index", 0)
        if lane_index < 0 or lane_index >= _scene_lane_count(scene, lane_type):
            # A lane that is gone is a lane that moved, not a bad request.
            _mutation_error(_LANES_MOVED_MESSAGE, 409, "identity_mismatch", _LANES_MOVED_DETAILS)
        # Mandatory since write pipeline Phase 4 (`REQUIRED_IDENTITY`): every lane
        # has an id from storage or from the editor that added it, so a caller
        # always names the lane it saw. A lane with none yet is refused.
        # The dispatch refused a missing id first (400 `evidence_required`); a
        # direct caller without one is refused here, never a KeyError.
        expected = op.get("expected") if isinstance(op.get("expected"), dict) else {}
        actual = _lane_id_at(scene, descriptor, lane_index)
        if not actual or expected.get("lane_id") != actual:
            _mutation_error(_LANES_MOVED_MESSAGE, 409, "identity_mismatch", _LANES_MOVED_DETAILS)
        config = _lane_config(scene, lane_type, lane_index)
    else:
        _mutation_error(f"Unknown lane type: {lane_type}", 400)
    result = {"type": "update_lane_config", "lane_type": lane_type, "lane_index": lane_index}
    # A recipe field edit names only the keys it writes, guarded per key, so a
    # write queued behind a failed one cannot re-commit the failed value
    # ([#62]). Resolved before any field is written: a refusal writes nothing.
    # A lock, rename or hide sends no recipe at all.
    patched_recipe = None
    if "reference_recipe_patch" in fields:
        if not descriptor.recipe_attr:
            _mutation_error("Only a Reference lane has a recipe to patch", 400,
                            "invalid_reference_recipe")
        if "reference_recipe" in fields:
            _mutation_error("Send a whole recipe or a recipe patch, not both", 400,
                            "invalid_reference_recipe")
        patch, priors = _reference_recipe_patch(
            fields["reference_recipe_patch"], op.get("expected"))
        # The lane identity check above has run: a patch's `expected` names
        # its priors, so it is always compared, and needs a stored recipe.
        patched_recipe = _patched_reference_lane_recipe(
            getattr(scene, descriptor.recipe_attr)[lane_index], patch, priors)
    if "name" in fields:
        config.name = str(fields["name"] or "")
    if "color" in fields:
        config.color = str(fields["color"] or "")
    if "locked" in fields:
        config.locked = bool(fields["locked"])
    if "hidden" in fields:
        config.hidden = bool(fields["hidden"])
    if descriptor.recipe_attr and "reference_recipe" in fields:
        recipes = getattr(scene, descriptor.recipe_attr)
        while len(recipes) <= lane_index:
            recipes.append(ReferenceLaneRecipe())
        previous_recipe = recipes[lane_index]
        previous_lane_id = str(previous_recipe.lane_id or "")
        raw_recipe = (dict(fields["reference_recipe"])
                      if isinstance(fields["reference_recipe"], dict) else {})
        # An incoming draft cannot replace a materialized lane's identity.
        if previous_lane_id:
            raw_recipe["lane_id"] = previous_lane_id
        next_recipe = ReferenceLaneRecipe.from_dict(raw_recipe)
        # A lane may not newly name a custom recipe the project does not hold.
        # The editor paints a fork's lane write behind the fork's own
        # `create_recipe`; when that create is refused, this refuses the lane
        # write with it instead of storing a dangling id. A lane that already
        # names a missing recipe (legacy, or detached elsewhere) keeps it at
        # rest and may re-send it unchanged: an editor older than the recipe
        # patch re-sends the whole recipe with every lock and rename.
        next_recipe_id = str(next_recipe.recipe_id or "")
        if (next_recipe_id and next_recipe_id != str(previous_recipe.recipe_id or "")
                and next_recipe_id not in _REFERENCE_RECIPE_PRESET_IDS
                and not any(isinstance(recipe, dict)
                            and str(recipe.get("id", "") or "") == next_recipe_id
                            for recipe in project.reference_recipes)):
            _mutation_error(f"Reference recipe not found: {next_recipe_id}", 409,
                            "unknown_reference_recipe")
        if (
            next_recipe.media_kind != recipes[lane_index].media_kind
            and _media_lane_items(scene, lane_type, lane_index)
        ):
            _mutation_error(
                "Clear the Reference lane before changing between image and audio recipes",
                409,
                "reference_media_kind_mismatch",
            )
        recipes[lane_index] = next_recipe
    if patched_recipe is not None:
        getattr(scene, descriptor.recipe_attr)[lane_index] = patched_recipe
        # The positive acknowledgement the editor checks: a server older than
        # the patch ignores the field as unknown and cannot produce this.
        result["reference_recipe_patch"] = True
    return result


def _media_lane_items(scene: Scene, lane_type: str, lane_index: int) -> list:
    try:
        return registry_lane_items(scene, lane_type, lane_index)
    except KeyError:
        _mutation_error(f"Unknown lane type: {lane_type}", 400)


def _media_item_id(item) -> str:
    return str(
        getattr(item, "clip_id", "")
        or getattr(item, "track_id", "")
        or getattr(item, "reference_item_id", "")
        or ""
    )


def _media_item_bounds(item) -> tuple[int, int]:
    if isinstance(item, ReferenceItem):
        start = int(getattr(item, "start_frame", 0) or 0)
        end = int(getattr(item, "end_frame", -1))
        return start, (2**31 - 1 if end < 0 else end)
    return (
        int(getattr(item, "timeline_start_frame", 0) or 0),
        int(getattr(item, "timeline_end_frame", 0) or 0),
    )


def _media_items_overlap(left, right) -> bool:
    left_start, left_end = _media_item_bounds(left)
    right_start, right_end = _media_item_bounds(right)
    return _media_bounds_overlap(left_start, left_end, right_start, right_end)


def _media_bounds_overlap(left_start: int, left_end: int, right_start: int, right_end: int) -> bool:
    return left_start < right_end and left_end > right_start


def _media_item_lane(item) -> tuple[str, int]:
    if isinstance(item, ClipReference):
        return _clip_lane_type(item), int(getattr(item, "track_index", 0) or 0)
    if isinstance(item, ReferenceItem):
        return "reference", int(getattr(item, "lane_index", 0) or 0)
    return "audio", int(getattr(item, "lane_index", 0) or 0)


def _require_media_target_bounds_fit(scene: Scene, targets: list[tuple[object, int, int, str, int]],
                                     tolerated: frozenset = frozenset()) -> None:
    """Refuse targets that overlap each other or another item on their lane.

    `tolerated` holds `frozenset({id_a, id_b})` pairs that may overlap: the
    after-batch check passes the pairs that already overlapped before the
    batch, so a drag that carries a legacy overlap along is not refused for it.
    """
    target_ids = {_media_item_id(item) for item, *_rest in targets}
    for index, (item, start, end, lane_type, lane_index) in enumerate(targets):
        if end <= start:
            _mutation_error("Timeline item range must be at least one frame", 409, "invalid_range")
        item_id = _media_item_id(item)
        for other, other_start, other_end, other_lane_type, other_lane_index in targets[index + 1:]:
            if lane_type != other_lane_type or lane_index != other_lane_index:
                continue
            if frozenset((item_id, _media_item_id(other))) in tolerated:
                continue
            if _media_bounds_overlap(start, end, other_start, other_end):
                _mutation_error("Timeline items cannot overlap on one lane", 409, "lane_collision")
        for other in _media_lane_items(scene, lane_type, lane_index):
            other_id = _media_item_id(other)
            if other_id in target_ids or frozenset((item_id, other_id)) in tolerated:
                continue
            other_start, other_end = _media_item_bounds(other)
            if _media_bounds_overlap(start, end, other_start, other_end):
                _mutation_error("Timeline item overlaps another item on the lane", 409, "lane_collision")


def _media_overlapping_pairs(scene: Scene) -> frozenset:
    """Every pair of clips or audio items that overlap on one lane right now."""
    lanes: dict = {}
    for item in list(getattr(scene, "clips", []) or []) + list(getattr(scene, "audio_tracks", []) or []):
        lanes.setdefault(_media_item_lane(item), []).append((_media_item_id(item), *_media_item_bounds(item)))
    pairs = set()
    for rows in lanes.values():
        rows.sort(key=lambda row: row[1])
        for index, (item_id, start, end) in enumerate(rows):
            for other_id, other_start, other_end in rows[index + 1:]:
                if other_start >= end:
                    break
                if _media_bounds_overlap(start, end, other_start, other_end):
                    pairs.add(frozenset((item_id, other_id)))
    return frozenset(pairs)


def _batch_validates_media_bounds_after(operations: list) -> bool:
    return any(isinstance(operation, dict)
               and operation.get("validate_lane_collision_after_batch") is True
               for operation in operations)


def _validate_media_bounds_after_batch(scene: Scene, operations: list,
                                       tolerated: frozenset = frozenset()) -> None:
    """Lane fit for the clips and audio a batch names, judged on its FINAL state.

    `validate_lane_collision` checks each operation as it applies, so it cannot
    judge a swap: the first move lands on the item the second one moves away.
    An `update_clip` / `update_audio_track` carrying
    `validate_lane_collision_after_batch` is instead checked here, once every
    operation has applied, against each other and every other item on its lane.
    The batch is in memory, so a refusal discards it whole. Linked partners an
    operation moves through `apply_linked` are not named, so not checked as
    targets (they are still the "others" a target must not land on).
    `tolerated` is the pairs that already overlapped before the batch: moving
    a legacy overlap along is not this gesture's collision, and the client's
    preview, which skips dragged-vs-dragged pairs, accepts it.
    """
    targets = []
    seen = set()
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("validate_lane_collision_after_batch") is not True:
            continue
        op_type = str(operation.get("type") or "")
        if op_type == "update_clip":
            item_id = str(operation.get("clip_id", "") or "")
            pool = getattr(scene, "clips", []) or []
            key = "clip_id"
        elif op_type == "update_audio_track":
            item_id = str(operation.get("track_id", "") or "")
            pool = getattr(scene, "audio_tracks", []) or []
            key = "track_id"
        else:
            continue
        if (op_type, item_id) in seen:
            continue
        seen.add((op_type, item_id))
        item = next((row for row in pool if str(getattr(row, key, "") or "") == item_id), None)
        if item is None:
            continue
        start, end = _media_item_bounds(item)
        lane_type, lane_index = _media_item_lane(item)
        targets.append((item, start, end, lane_type, lane_index))
    if targets:
        _require_media_target_bounds_fit(scene, targets, tolerated)


def _history_violation(code, message, item_type=None, item_id=None,
                       other_item_id=None, lane_type=None, lane_index=None,
                       bounds=None, status=409):
    details = dict(item_type=item_type, item_id=item_id,
                   other_item_id=other_item_id, lane_type=lane_type,
                   lane_index=lane_index, bounds=bounds)
    location = []
    if item_id is not None:
        location.append(f"{item_type} {item_id}")
    if other_item_id is not None:
        location.append(f"with {other_item_id}")
    if lane_type is not None:
        location.append(f"{lane_type} lane {lane_index}")
    if bounds is not None:
        location.append(f"frames {bounds}")
    return dict(code=code, message=message + (": " + ", ".join(location) if location else ""),
                details=details, status=status)


def _raise_history_violation(violation):
    _mutation_error(violation["message"], violation["status"],
                    violation["code"], violation["details"])


def _normalize_merged_scene_ordering(scene):
    # Eager even when no generator is consumed, or validation refuses.
    scene.prompt_sections.sort(key=lambda item: int(getattr(item, "start_frame", 0) or 0))
    scene.guide_frames.sort(key=lambda item: int(getattr(item, "frame_index", 0) or 0))


def _scene_history_coherence_violations(scene):
    for descriptor in VARIABLE_LANE_DESCRIPTORS:
        try:
            count = int(getattr(scene, descriptor.count_attr))
        except (TypeError, ValueError):
            count = 0
        if count < 1:
            yield _history_violation("lane_family_empty", "A merged lane family has no valid lanes",
                                     lane_type=descriptor.lane_type)
    # Expiry: move together only when the ordinary batch's whole-scene driver
    # sweep becomes differential; otherwise a restore can wedge all editing.
    yield from _single_driver_violations(scene)
    seen = {}
    for guide in scene.guide_frames:
        frame = int(getattr(guide, "frame_index", 0) or 0)
        if frame in seen:
            yield _history_violation("guide_frame_duplicate", "Guide frames must be unique",
                                     "guide", guide.guide_id, seen[frame], "guide", 0, [frame, frame + 1])
        seen[frame] = guide.guide_id


def _scene_history_content_violations(scene):
    # No scene-window bounds or media-overlap check: ordinary writers can
    # produce these states. Differential validation must not resurrect them.
    duration = int(getattr(scene, "duration_frames", 0) or 0)
    # No authored writer produces a negative duration: all of them floor it through
    # `_authored_scene_duration`. One arrives only through `Scene.from_dict`, when a
    # document already carrying it is loaded, duplicated or restored, and this
    # differential check tolerates exactly that. Expiry: remove it, with
    # `test_negative_duration_and_reversed_prompt_are_differential`, or make it
    # unconditional, once `Scene.from_dict` or a load migration floors
    # `duration_frames`.
    if duration < 0:
        yield _history_violation("scene_duration_negative", "Scene duration cannot be negative",
                                 bounds=[0, duration])
    for collection, item_type, id_field in ((scene.clips, "clip", "clip_id"),
                                             (scene.audio_tracks, "audio", "track_id"),
                                             (scene.reference_items, "reference", "reference_item_id")):
        for item in collection:
            lane_type, lane = _media_item_lane(item)
            # Backstop for the residue `merge_scene_history` does not refuse itself.
            if lane < 0 or lane >= _scene_lane_count(scene, lane_type):
                yield _history_violation(f"{item_type}_lane_missing", "Timeline item is on a missing lane",
                                         item_type, getattr(item, id_field), None, lane_type, lane,
                                         list(_media_item_bounds(item)))
    for item in scene.reference_items:
        lane = int(getattr(item, "lane_index", 0) or 0)
        # A stored row, so its `-1` resolves as stored (not as a request).
        stored_start, stored_end = _reference_effective_bounds(duration, item)
        for other in _reference_overlapping_items(scene, lane, stored_start, stored_end, ignore=item):
            yield _history_violation("reference_overlap", "Reference items cannot overlap on one lane",
                                     "reference", item.reference_item_id, other.reference_item_id, "reference", lane,
                                     [list(_reference_effective_bounds(duration, item)), list(_reference_effective_bounds(duration, other))])
    targets = {str(section.prompt_id or index): (section, int(section.start_frame or 0), int(section.end_frame or 0))
               for index, section in enumerate(scene.prompt_sections)}
    # Ordinary prompt writers refuse empty/reversed ranges, but allow negative
    # starts and ends past duration. Preserve this distinction in history too.
    yield from _prompt_range_violations(targets)
    yield from _prompt_target_overlap_violations(scene, targets)


def _history_lane_ids(scene) -> dict:
    """Lane ids by lane type for a `Scene` or a scene dict, None where lanes have none."""
    document = scene if isinstance(scene, dict) else {
        key: value for descriptor in VARIABLE_LANE_DESCRIPTORS
        for key, value in (
            (descriptor.count_attr, getattr(scene, descriptor.count_attr)),
            (descriptor.configs_attr, [row.to_dict() for row in getattr(scene, descriptor.configs_attr)]),
            (descriptor.recipe_attr, [row.to_dict() for row in getattr(scene, descriptor.recipe_attr)]
             if descriptor.recipe_attr else None)) if key}
    return {descriptor.lane_type: lane_identities(document, descriptor.count_attr)
            for descriptor in VARIABLE_LANE_DESCRIPTORS}


def _history_violation_identity(violation, lane_ids=None):
    """What makes two violations the same one. With `lane_ids` the lane is named by id
    (or by how far past the last lane it is), because a merge renumbers lanes."""
    details = violation["details"]
    lane = details["lane_index"]
    ids = (lane_ids or {}).get(details["lane_type"])
    if ids is not None and isinstance(lane, int) and lane >= 0:
        lane = ids[lane] if lane < len(ids) else ("past", lane - len(ids))
    return (violation["code"], frozenset(value for value in
            (details["item_id"], details["other_item_id"]) if value is not None),
            details["lane_type"], lane)


_HISTORY_PARTICIPANT_TYPES = {
    "clip": ("clips", "clip_id", ClipReference),
    "audio": ("audio_tracks", "track_id", AudioTrack),
    "reference": ("reference_items", "reference_item_id", ReferenceItem),
    "prompt": ("prompt_sections", "prompt_id", PromptSection),
}


def _history_violation_in_source(violation, raw, indexes, merged_lane_ids=None):
    """Re-evaluate only participating members, without rebuilding/mutating Scene.

    Each side's lanes are read in its own numbering; by number where either side's
    lanes have no ids."""
    if not isinstance(raw, dict):
        return False
    details = violation["details"]
    source = SimpleNamespace(duration_frames=raw.get("duration_frames", 0),
                             clips=[], audio_tracks=[], reference_items=[], prompt_sections=[])
    for descriptor in VARIABLE_LANE_DESCRIPTORS:
        setattr(source, descriptor.count_attr, raw.get(descriptor.count_attr, 1))
    spec = _HISTORY_PARTICIPANT_TYPES.get(details["item_type"])
    if spec:
        collection, id_field, member_type = spec
        if collection not in indexes:
            indexes[collection] = {str(item.get(id_field) or ""): item
                                   for item in raw.get(collection, []) if isinstance(item, dict)}
        participant_ids = _history_violation_identity(violation)[1]
        members = [indexes[collection].get(str(item_id)) for item_id in participant_ids]
        if any(member is None for member in members):
            return False
        setattr(source, collection, [member_type.from_dict(copy.deepcopy(member)) for member in members])
    lane_type = details["lane_type"]
    if "lane_ids" not in indexes:
        indexes["lane_ids"] = _history_lane_ids(raw)
    merged_ids = (merged_lane_ids or {}).get(lane_type)
    raw_ids = indexes["lane_ids"].get(lane_type)
    if merged_ids is None or raw_ids is None:
        merged_ids = raw_ids = None
    identity = _history_violation_identity(violation, {lane_type: merged_ids})
    return any(_history_violation_identity(candidate, {lane_type: raw_ids}) == identity
               for candidate in _scene_history_content_violations(source))


def _validate_scene_history_merge(scene: Scene, target_scene=None, stored_scene=None) -> None:
    """Reject coherence damage and content violations manufactured by the merge."""
    _normalize_merged_scene_ordering(scene)
    for violation in _scene_history_coherence_violations(scene):
        _raise_history_violation(violation)
    indexes = ({}, {})
    merged_lane_ids = _history_lane_ids(scene)
    checked = set()
    for violation in _scene_history_content_violations(scene):
        identity = _history_violation_identity(violation)
        if identity in checked:
            continue
        checked.add(identity)
        # Identity is participants + lane id, not geometry. An already overlapping
        # pair may overlap differently after restore. Expiry: revisit only once
        # editing prevents overlaps AND a migration clears existing conflicts.
        if any(_history_violation_in_source(violation, raw, cache, merged_lane_ids)
               for raw, cache in zip((target_scene, stored_scene), indexes)):
            continue
        _raise_history_violation(violation)


def _validate_scene_history_link_groups(raw_scene: dict) -> None:
    """Refuse raw link damage before deserialization silently repairs it."""
    def refuse(code, message, item_type="link_group", item_id=None, other_item_id=None):
        _raise_history_violation(_history_violation(
            code, message, item_type, item_id, other_item_id))

    groups = raw_scene.get("linked_item_groups", [])
    if not isinstance(groups, list):
        refuse("link_groups_invalid", "Merged linked groups are invalid")
    if not groups:
        return
    collection_ids = {}
    for field_name, item_type, id_field in (
        ("clips", "clip", "clip_id"), ("audio_tracks", "audio", "track_id"),
        ("guide_frames", "guide", "guide_id"), ("prompt_sections", "prompt", "prompt_id"),
    ):
        members = raw_scene.get(field_name, [])
        if not isinstance(members, list):
            refuse("link_collection_invalid", "A merged scene collection is invalid", item_type)
        member_ids = set()
        for member in members:
            if not isinstance(member, dict):
                refuse("link_member_invalid", "A merged scene member is invalid", item_type)
            member_id = str(member.get(id_field) or "")
            if not member_id or member_id in member_ids:
                refuse("link_member_id_invalid", "Merged scene member ids must be stable and unique", item_type, member_id)
            member_ids.add(member_id)
        collection_ids[item_type] = member_ids
    seen_group_ids, globally_linked = set(), set()
    for group in groups:
        if not isinstance(group, dict):
            refuse("link_group_invalid", "A merged linked group is invalid")
        group_id = str(group.get("group_id") or "")
        if not group_id or group_id in seen_group_ids:
            refuse("link_group_id_invalid", "Merged linked group ids must be stable and unique", item_id=group_id)
        seen_group_ids.add(group_id)
        items = group.get("items", [])
        if not isinstance(items, list) or len(items) < 2:
            refuse("link_group_incomplete", "A merged linked group requires two existing items", item_id=group_id)
        group_refs = set()
        for item in items:
            if not isinstance(item, dict):
                refuse("link_member_invalid", "A merged linked item is invalid", item_id=group_id)
            item_type, item_id = _link_ref_key(item)
            ref = (item_type, item_id)
            if (item_type not in LINK_ITEM_TYPES or not item_id
                    or item_id not in collection_ids.get(item_type, set())
                    or ref in group_refs or ref in globally_linked):
                refuse("link_member_unavailable", "Linked group references an invalid or duplicate item",
                       item_type, item_id, group_id)
            group_refs.add(ref)
            globally_linked.add(ref)


def _require_media_items_fit_lane(moving_items: list, destination_items: list) -> None:
    for index, item in enumerate(moving_items):
        for other in moving_items[index + 1:]:
            if _media_items_overlap(item, other):
                _mutation_error(
                    "Selected items overlap and cannot share one lane",
                    409,
                    "lane_collision",
                )
        for other in destination_items:
            if _media_items_overlap(item, other):
                _mutation_error(
                    "Items overlap the destination lane",
                    409,
                    "lane_collision",
                )


def _consolidate_media_items(scene: Scene, op: dict) -> dict:
    lane_type = str(op.get("lane_type", ""))
    descriptor = variable_descriptor(lane_type)
    if descriptor is None or not descriptor.supports_multi_lane_delete:
        _mutation_error("Consolidation supports render-video or audio items only", 400, "invalid_consolidation")

    raw_ids = op.get("item_ids", [])
    if not isinstance(raw_ids, list):
        _mutation_error("item_ids must be a list", 400, "invalid_consolidation")
    item_ids = [str(item_id or "") for item_id in raw_ids]
    if len(item_ids) < 2 or any(not item_id for item_id in item_ids):
        _mutation_error("Select at least two items to consolidate", 400, "invalid_consolidation")
    if len(set(item_ids)) != len(item_ids):
        _mutation_error("Consolidation item IDs must be unique", 400, "invalid_consolidation")

    lane_count = _scene_lane_count(scene, lane_type)
    target_lane = _mutation_int(op.get("target_lane"), "target_lane")
    if target_lane < 0 or target_lane >= lane_count:
        _mutation_error("Consolidation target lane is out of range", 400, "invalid_consolidation")
    # The client's target only: the vacated lanes removed below are named by the
    # server from state it holds (`LANE_INDEX_FROM_SERVER_STATE`).
    _require_lane_evidence(scene, op.get("expected_lanes"), "target_lane", lane_type, target_lane)

    selected_items = []
    for item_id in item_ids:
        item = next(
            (
                candidate for candidate in getattr(scene, descriptor.items_attr)
                if getattr(candidate, descriptor.item_id_attr) == item_id
            ),
            None,
        )
        if item is None:
            item_label = "Clip" if descriptor.items_attr == "clips" else "Audio track"
            _mutation_error(f"{item_label} not found: {item_id}", 404, "item_not_found")
        selected_items.append(item)
    if descriptor.item_predicate == "render" and any(not _is_render_clip(item) for item in selected_items):
        _mutation_error("Driver clips cannot be consolidated", 400, "invalid_consolidation")
    item_lane = lambda item: int(getattr(item, descriptor.item_index_attr) or 0)

    source_lanes = {item_lane(item) for item in selected_items}
    if source_lanes == {target_lane}:
        _mutation_error("Selected items are already on the destination lane", 400, "invalid_consolidation")
    for lane_index in source_lanes | {target_lane}:
        if lane_index < 0 or lane_index >= lane_count:
            _mutation_error("Selected item is on a missing lane", 409, "invalid_consolidation")
        _require_lane_unlocked(scene, lane_type, lane_index)

    selected_ids = set(item_ids)
    destination_items = [
        item for item in _media_lane_items(scene, lane_type, target_lane)
        if _media_item_id(item) not in selected_ids
    ]
    _require_media_items_fit_lane(selected_items, destination_items)

    for item in selected_items:
        setattr(item, descriptor.item_index_attr, target_lane)

    removed_lanes: list[int] = []
    if bool(op.get("remove_vacated_lanes", False)):
        for source_lane in sorted(source_lanes - {target_lane}, reverse=True):
            if _media_lane_items(scene, lane_type, source_lane):
                continue
            _remove_media_lane(scene, lane_type, source_lane, "require_empty",
                               expected=LANE_INDEX_FROM_SERVER_STATE)
            removed_lanes.append(source_lane)

    final_target_lane = target_lane - sum(1 for lane_index in removed_lanes if lane_index < target_lane)
    return {
        "type": "consolidate_items",
        "lane_type": lane_type,
        "moved_count": len(selected_items),
        "removed_lanes": sorted(removed_lanes),
        "target_lane": final_target_lane,
    }


# A removal whose lane index the SERVER computed from the document it is already
# holding -- `_consolidate_media_items` vacating a lane it has just emptied. There
# is no read-write window for a guard to close, and no client index to be stale.
# An object identity rather than a string or None, so nothing arriving in a JSON
# body can ever spell it.
LANE_INDEX_FROM_SERVER_STATE = object()


def _normalized_lane_config(config) -> dict:
    """A lane config reduced to its four settings.

    Mirrors `normalizedLaneConfig` in `editor_widget.js`. Same four fields, same
    coercions, so the two sides cannot disagree about whether a lane still has the
    settings the caller saw. Which lane it is, is its `lane_id`.
    """
    getter = (config.get if isinstance(config, dict)
              else lambda key, default=None: getattr(config, key, default))
    return {
        "name": str(getter("name", "") or ""),
        "color": str(getter("color", "") or ""),
        "locked": getter("locked", False) is True,
        "hidden": getter("hidden", False) is True,
    }


def _require_media_lane_id(config, wanted) -> None:
    """Refuse when a caller that named its media lane by id is not looking at it.

    Nothing or a blank names none. Any other value is compared, as the retry tables
    (`_is_blank`) take any other value for a name.
    """
    if wanted is None or (isinstance(wanted, str) and not wanted.strip()):
        return
    if wanted != getattr(config, "lane_id", ""):
        _mutation_error(
            "Lanes changed elsewhere, so this lane number no longer refers "
            "to the same lane.", 409, "identity_mismatch")


def _validate_lane_removal_identity(scene: Scene, descriptor, lane_index: int,
                                    current_count: int, expected) -> None:
    """Refuse a removal whose lane index no longer names the lane it named.

    A lane index is positional and `remove_lane` deletes, so a stale index does
    not misfire quietly -- it destroys the wrong lane and everything on it. Three
    pieces of evidence; the first two are all a page older than lane ids sends:

      * **The lane's normalized config**, which catches a permutation that leaves
        the count unchanged when the lanes have different settings.
      * **A lane-count floor.** A family that only GREW cannot have moved this
        caller's lane: `_set_scene_lane_count` appends and `remove_lane` deletes
        in place, so no existing index shifts when lanes are added. A family that
        SHRANK has shifted every index above the removal. So the count is
        compared as `current < wanted`, never for equality -- equality would
        refuse a concurrent append in which nothing moved at all.

      * **The lane's durable `lane_id`**, which settles what neither can: lanes with
        identical configs. Mandatory for every family since write pipeline Phase 4
        (`scene_mutation_addressing.REQUIRED_IDENTITY`; an older page is told to
        reload): a media lane's is its config's, a Reference lane's its recipe's.
        A lane with no id (one created in this batch without an offered id) is
        refused, never matched.

    Deliberately NOT guarded on the items the lane holds. Membership is lane
    content, not lane identity (`durable_rules.md`): an ordinary concurrent item
    move would then refuse a removal that is perfectly valid.

    `lane_count` is the count this operation expects at or below WHEN IT RUNS,
    not when the batch was authored. `_deleteSelectedLanesAndItemsWithinGesture`
    sends several removals of one family in descending index order, so each one
    legitimately sees one fewer lane than the last.
    """
    if expected is LANE_INDEX_FROM_SERVER_STATE:
        return
    if not isinstance(expected, dict):
        _mutation_error("remove_lane requires an expected lane identity", 400,
                        "missing_expected_identity")
    wanted_count = expected.get("lane_count")
    if isinstance(wanted_count, bool) or not isinstance(wanted_count, int):
        _mutation_error("remove_lane requires an expected lane count", 400,
                        "missing_expected_identity")
    if current_count < wanted_count:
        _mutation_error(
            "Lanes were removed elsewhere, so this lane number no longer refers "
            "to the same lane.", 409, "identity_mismatch")

    wanted_config = expected.get("config")
    if not isinstance(wanted_config, dict):
        _mutation_error("remove_lane requires the expected lane config", 400,
                        "missing_expected_identity")
    configs = _scene_lane_configs(scene, descriptor.lane_type)
    actual_config = (_normalized_lane_config(configs[lane_index])
                     if 0 <= lane_index < len(configs)
                     else _normalized_lane_config({}))
    if _normalized_lane_config(wanted_config) != actual_config:
        _mutation_error(
            "This lane changed elsewhere, so this lane number no longer refers "
            "to the same lane.", 409, "identity_mismatch")

    stored = _lane_id_at(scene, descriptor, lane_index)
    if not stored or expected.get("lane_id") != stored:
        _mutation_error(_LANES_MOVED_MESSAGE, 409, "identity_mismatch", _LANES_MOVED_DETAILS)


def _remove_media_lane(scene: Scene, lane_type: str, lane_index: int, item_policy: str,
                       target_lane: int | None = None, *, expected, expected_lanes=None) -> None:
    descriptor = variable_descriptor(lane_type)
    if descriptor is None or not descriptor.lane_removable:
        _mutation_error(f"Cannot remove lane type: {lane_type}", 400)
    lane_index = _mutation_int(lane_index, "lane_index")
    current_count = _scene_lane_count(scene, lane_type)
    # Before "cannot remove the only lane": if a concurrent writer took the
    # family down to one, the accurate answer is that the layout moved, not that
    # this lane is the last one.
    _validate_lane_removal_identity(
        scene, descriptor, lane_index, current_count, expected)
    if current_count <= 1:
        _mutation_error("Cannot remove the only lane", 409, "invalid_lane_operation")
    if lane_index < 0 or lane_index >= current_count:
        _mutation_error(f"Lane index out of range: {lane_index}", 404, "item_not_found")
    _require_lane_unlocked(scene, lane_type, lane_index)

    lane_items = _media_lane_items(scene, lane_type, lane_index)

    item_policy = str(item_policy or "require_empty")
    if lane_items and item_policy == "require_empty":
        _mutation_error("Lane is not empty", 409, "lane_not_empty")

    from_client = expected is not LANE_INDEX_FROM_SERVER_STATE
    if item_policy == "move_items" and from_client:
        # The destination is named by the client, so it carries the id of the lane
        # its author saw there. There is no server default any more: a target the
        # client did not name is not a lane anyone looked at.
        if target_lane is None:
            _mutation_error("Delete Lane and Move Items must name its target lane", 400,
                            "evidence_required")
        target_lane = _mutation_int(target_lane, "target_lane")
        if target_lane < 0 or target_lane >= current_count or target_lane == lane_index:
            _mutation_error("Invalid target lane", 400)
        _require_lane_evidence(scene, expected_lanes, "target_lane", lane_type, target_lane)
    if item_policy == "delete_items" and from_client:
        # A destructive write carries the set the user confirmed (`durable_rules.md`).
        # Fewer is not a refusal: everything deleted was confirmed.
        confirmed = {str(one) for one in expected["item_ids"]}
        current = [getattr(item, descriptor.item_id_attr) for item in lane_items]
        if any(str(one) not in confirmed for one in current):
            _mutation_error("This lane holds items the delete did not confirm, so nothing "
                            "was deleted.", 409, "confirmed_set_changed",
                            {"item_ids": [str(one) for one in current]})

    if lane_items and item_policy == "move_items":
        if target_lane is None:
            target_lane = lane_index - 1 if lane_index > 0 else 1
        target_lane = _mutation_int(target_lane, "target_lane")
        if target_lane < 0 or target_lane >= current_count or target_lane == lane_index:
            _mutation_error("Invalid target lane", 400)
        _require_lane_unlocked(scene, lane_type, target_lane)
        if lane_type == "reference":
            source_kind = _reference_lane_recipe(scene, lane_index).media_kind
            target_kind = _reference_lane_recipe(scene, target_lane).media_kind
            if source_kind != target_kind:
                _mutation_error(
                    "Reference items cannot move between image and audio lanes",
                    409,
                    "reference_media_kind_mismatch",
                )
        _require_media_items_fit_lane(
            lane_items,
            _media_lane_items(scene, lane_type, target_lane),
        )
        for item in lane_items:
            setattr(item, descriptor.item_index_attr, target_lane)
    elif lane_items and item_policy == "delete_items":
        deleting = {getattr(item, descriptor.item_id_attr) for item in lane_items}
        setattr(
            scene,
            descriptor.items_attr,
            [
                item for item in getattr(scene, descriptor.items_attr)
                if getattr(item, descriptor.item_id_attr) not in deleting
            ],
        )
    elif lane_items:
        _mutation_error(f"Unknown lane item policy: {item_policy}", 400)

    for item in getattr(scene, descriptor.items_attr):
        if not item_matches_descriptor(item, descriptor):
            continue
        current_index = int(getattr(item, descriptor.item_index_attr, 0) or 0)
        if current_index > lane_index:
            setattr(item, descriptor.item_index_attr, max(0, current_index - 1))
    next_count = current_count - 1
    setattr(scene, descriptor.count_attr, next_count)
    _trim_lane_configs(scene, descriptor, lane_index, next_count)
    if descriptor.max_items_per_lane == 1:
        _validate_single_driver_per_lane(scene)


def _move_media_lane(scene: Scene, lane_type: str, from_index: int, to_index: int, expected) -> dict:
    """Exchange two lanes of one movable family, with everything index-parallel.

    Lane order is read by the H3 setup compiler (`population_lane_ids` numbers
    Picture/Video/Audio ordinals by it) and by Selector decode order, so this
    is a control over an ordering the backend already consumes, not cosmetics.

    Every array keyed by lane index moves together: the items on either lane,
    the `LaneConfig`, and the materialized recipe.  The recipe object moves
    WHOLE — `lane_id` travels with it and is never regenerated, because it is
    the only key the H3 slot resolver looks a lane up by.
    """
    descriptor = variable_descriptor(lane_type)
    if descriptor is None or not descriptor.lane_movable:
        _mutation_error(f"Cannot move lane type: {lane_type}", 400)
    from_index = _mutation_int(from_index, "from_index")
    to_index = _mutation_int(to_index, "to_index")
    count = _scene_lane_count(scene, lane_type)
    for label, index in (("from_index", from_index), ("to_index", to_index)):
        if index < 0 or index >= count:
            _mutation_error(f"Lane index out of range: {index}", 404, "item_not_found")
    if from_index == to_index:
        _mutation_error("move_lane requires two distinct lanes", 400,
                        "invalid_lane_operation")
    _require_lane_unlocked(scene, lane_type, from_index)
    _require_lane_unlocked(scene, lane_type, to_index)

    # Lane index alone is not identity here — changing it is the whole point of
    # the operation — so the exact-prior-value contract every other Reference
    # mutation uses is spelled in durable lane ids.  This is checked BEFORE the
    # recipe branch, so a family that opts into `lane_movable` without a durable
    # per-lane id cannot inherit a swap with no identity check at all.
    if not isinstance(expected, dict):
        _mutation_error("move_lane requires an expected lane identity", 400,
                        "identity_mismatch")
    if not descriptor.recipe_attr:
        _mutation_error(
            f"Lane type {lane_type} carries no durable lane identity to move by",
            400, "invalid_lane_operation")

    # Pad BEFORE reading identity or swapping: either array may legitimately be
    # shorter than the lane count, and a swap must never be what lengthens it.
    pad_config_list(getattr(scene, descriptor.configs_attr),
                    count, LaneConfig)
    if descriptor.recipe_attr:
        pad_config_list(getattr(scene, descriptor.recipe_attr),
                        count, ReferenceLaneRecipe)
        recipes = getattr(scene, descriptor.recipe_attr)
        actual = {
            "from_lane_id": str(getattr(recipes[from_index], "lane_id", "") or ""),
            "to_lane_id": str(getattr(recipes[to_index], "lane_id", "") or ""),
        }
        for key, value in actual.items():
            # A blank stored id would otherwise match a blank `expected` and let
            # any pair of unidentifiable lanes swap.
            if not value or str(expected.get(key) or "") != value:
                _mutation_error("Reference lane identity mismatch", 409,
                                "identity_mismatch")
        swap_list_entries(recipes, from_index, to_index)

    for item in getattr(scene, descriptor.items_attr, []) or []:
        if not item_matches_descriptor(item, descriptor):
            continue
        index = int(getattr(item, descriptor.item_index_attr, 0) or 0)
        if index == from_index:
            setattr(item, descriptor.item_index_attr, to_index)
        elif index == to_index:
            setattr(item, descriptor.item_index_attr, from_index)

    swap_list_entries(getattr(scene, descriptor.configs_attr), from_index, to_index)
    return {"from_index": from_index, "to_index": to_index}


def _validated_fit_mode(value) -> str:
    mode = str(value or "").strip().lower()
    if mode not in FIT_MODES:
        _mutation_error(f"Invalid fit_mode: {value}", 400, "invalid_fit_mode")
    return mode


def _validated_crop_position(value) -> str:
    pos = str(value or "").strip().lower()
    if pos not in CROP_POSITIONS:
        _mutation_error(f"Invalid crop_position: {value}", 400, "invalid_crop_position")
    return pos


def _resolve_clip_lane_destination(scene: Scene, clip: ClipReference, fields,
                                   expected_lanes) -> tuple[str, str, int, bool]:
    """`(target_role, target_lane_type, target_lane, lane_named)` for a clip update.

    A role names a lane as surely as an index does: it moves the clip into the
    other lane family at the same index, which that family may not have. A named
    destination is range-checked and then compared with the lane id its author saw
    (`expected_lanes.track_index`), before any other guard.
    """
    if not isinstance(fields, dict):
        _mutation_error("update_clip requires fields", 400)
    target_role = fields.get("role", getattr(clip, "role", "render"))
    if "role" in fields and target_role not in {"render", "motion_driver"}:
        _mutation_error(f"Invalid clip role: {target_role}", 400)
    target_lane_type = "video" if target_role in {"", "render"} else "motion_driver"
    lane_named = "role" in fields or "track_index" in fields
    if lane_named:
        target_lane = _require_lane_index_in_range(
            scene, target_lane_type,
            fields.get("track_index", getattr(clip, "track_index", 0)), "track_index")
        _require_lane_evidence(scene, expected_lanes, "track_index", target_lane_type, target_lane)
    else:
        target_lane = int(getattr(clip, "track_index", 0) or 0)
    return target_role, target_lane_type, target_lane, lane_named


def _apply_update_clip(
    project: TimelineProject,
    scene: Scene,
    clip_id: str,
    fields: dict,
    validate_lane_collision: bool = False,
    *,
    expected_lanes=None,
) -> ClipReference:
    if not isinstance(fields, dict):
        _mutation_error("update_clip requires fields", 400)
    clip = _find_clip(scene, clip_id)
    target_role, target_lane_type, target_lane, lane_named = _resolve_clip_lane_destination(
        scene, clip, fields, expected_lanes)
    _require_clip_unlocked(scene, clip)
    if ("role" in fields and target_role == "motion_driver"
            and _clip_source_asset_type(project, clip) != "video"):
        _mutation_error("Driver clips require video assets", 400)
    _preflight_driver_lane_target(scene, clip, target_role, target_lane)
    if lane_named:
        _require_lane_unlocked(scene, target_lane_type, target_lane)

    if validate_lane_collision and any(key in fields for key in ("timeline_start_frame", "timeline_end_frame", "track_index", "role")):
        proposed_start = max(0, _mutation_int(fields.get("timeline_start_frame", clip.timeline_start_frame),
                                              "timeline_start_frame"))
        if "timeline_start_frame" in fields and "timeline_end_frame" not in fields:
            proposed_end = proposed_start + (clip.timeline_end_frame - clip.timeline_start_frame)
        else:
            proposed_end = _mutation_int(fields.get("timeline_end_frame", clip.timeline_end_frame),
                                         "timeline_end_frame")
        _require_media_target_bounds_fit(
            scene,
            [(clip, proposed_start, proposed_end, target_lane_type, target_lane)],
        )

    if "timeline_start_frame" in fields:
        new_start = max(0, _mutation_int(fields["timeline_start_frame"], "timeline_start_frame"))
        if "timeline_end_frame" not in fields:
            duration = clip.timeline_end_frame - clip.timeline_start_frame
            clip.timeline_start_frame = new_start
            clip.timeline_end_frame = clip.timeline_start_frame + duration
        else:
            clip.timeline_start_frame = new_start
    if "timeline_end_frame" in fields:
        clip.timeline_end_frame = _mutation_int(fields["timeline_end_frame"], "timeline_end_frame")
    if "source_in_frame" in fields:
        clip.source_in_frame = _mutation_int(fields["source_in_frame"], "source_in_frame")
    if "source_out_frame" in fields:
        clip.source_out_frame = _mutation_int(fields["source_out_frame"], "source_out_frame")
    if "opacity" in fields:
        clip.opacity = _mutation_float(fields["opacity"], "opacity")
    if lane_named:
        clip.track_index = target_lane
    if "role" in fields:
        clip.role = target_role
    if "strength" in fields:
        clip.strength = _mutation_float(fields["strength"], "strength")
    if "muted" in fields:
        clip.muted = bool(fields["muted"])
    if "fit_mode" in fields:
        clip.fit_mode = _validated_fit_mode(fields["fit_mode"])
    if "crop_position" in fields:
        clip.crop_position = _validated_crop_position(fields["crop_position"])
    _validate_single_driver_per_lane(scene)
    return clip


def _resolve_audio_lane_destination(scene: Scene, track: AudioTrack, fields,
                                    expected_lanes) -> int:
    """The lane an audio update lands on, range-checked and compared with the lane id
    its author saw when the update names one (`expected_lanes.lane_index`)."""
    if not isinstance(fields, dict):
        _mutation_error("update_audio_track requires fields", 400)
    if "lane_index" not in fields:
        return int(getattr(track, "lane_index", 0) or 0)
    target_lane = _require_lane_index_in_range(scene, "audio", fields["lane_index"], "lane_index")
    _require_lane_evidence(scene, expected_lanes, "lane_index", "audio", target_lane)
    return target_lane


def _apply_update_audio_track(
    scene: Scene,
    track_id: str,
    fields: dict,
    validate_lane_collision: bool = False,
    *,
    expected_lanes=None,
) -> AudioTrack:
    if not isinstance(fields, dict):
        _mutation_error("update_audio_track requires fields", 400)
    track = _find_audio_track(scene, track_id)
    target_lane = _resolve_audio_lane_destination(scene, track, fields, expected_lanes)
    _require_audio_unlocked(scene, track)
    if "lane_index" in fields:
        _require_lane_unlocked(scene, "audio", target_lane)

    if validate_lane_collision and any(key in fields for key in ("timeline_start_frame", "timeline_end_frame", "lane_index")):
        proposed_start = max(0, _mutation_int(fields.get("timeline_start_frame", track.timeline_start_frame),
                                              "timeline_start_frame"))
        if "timeline_start_frame" in fields and "timeline_end_frame" not in fields:
            proposed_end = proposed_start + (track.timeline_end_frame - track.timeline_start_frame)
        else:
            proposed_end = _mutation_int(fields.get("timeline_end_frame", track.timeline_end_frame),
                                         "timeline_end_frame")
        _require_media_target_bounds_fit(
            scene,
            [(track, proposed_start, proposed_end, "audio", target_lane)],
        )

    if "timeline_start_frame" in fields:
        new_start = max(0, _mutation_int(fields["timeline_start_frame"], "timeline_start_frame"))
        if "timeline_end_frame" not in fields:
            duration = track.timeline_end_frame - track.timeline_start_frame
            track.timeline_start_frame = new_start
            track.timeline_end_frame = track.timeline_start_frame + duration
        else:
            track.timeline_start_frame = new_start
    if "timeline_end_frame" in fields:
        track.timeline_end_frame = _mutation_int(fields["timeline_end_frame"], "timeline_end_frame")
    if "source_in_frame" in fields:
        track.source_in_frame = _mutation_int(fields["source_in_frame"], "source_in_frame")
    if "muted" in fields:
        track.muted = bool(fields["muted"])
    if "volume" in fields:
        track.volume = _mutation_float(fields["volume"], "volume")
    if "lane_index" in fields:
        track.lane_index = target_lane
    return track


def _replacement_source_range(start_frame: int, end_frame: int, source_in_frame: int, total_source_frames: int) -> tuple[int, int, int]:
    total = max(0, int(total_source_frames or 0))
    if total <= 0:
        _mutation_error("Replacement asset has no usable duration", 400, "invalid_source_asset")
    old_duration = max(1, int(end_frame or 0) - int(start_frame or 0))
    old_source_in = max(0, int(source_in_frame or 0))
    source_in = old_source_in if old_source_in < total else 0
    visible_duration = min(old_duration, max(1, total - source_in))
    return source_in, source_in + visible_duration, visible_duration


def _resolve_replacement_asset(project: TimelineProject, asset_id: str, expected_type: str) -> Asset:
    asset_id = str(asset_id or "").strip()
    if not asset_id:
        _mutation_error("asset_id is required", 400, "invalid_source_asset")
    asset = project.get_asset(asset_id)
    if not asset:
        _mutation_error(f"Asset not found: {asset_id}", 404, "item_not_found")
    if _asset_is_trashed(asset):
        _mutation_error("Replacement asset is in Trash", 409, "asset_trashed")
    if getattr(asset, "asset_type", "") != expected_type:
        _mutation_error(f"Replacement asset must be {expected_type}", 400, "invalid_source_asset")
    return asset


def _apply_replace_clip_source(project: TimelineProject, scene: Scene, clip_id: str, asset_id: str) -> ClipReference:
    clip = _find_clip(scene, clip_id)
    _require_clip_unlocked(scene, clip)
    asset = _resolve_replacement_asset(project, asset_id, "video")
    if _valid_source_frame_count(asset) <= 0 and not _finite_positive_number(getattr(asset, "duration_sec", 0.0)):
        _mutation_error("Replacement video has no usable duration", 400, "invalid_source_asset")
    frame_count = media_timeline_frames(asset, effective_scene_fps(project, scene))
    if frame_count <= 0:
        _mutation_error("Replacement video has no usable duration", 400, "invalid_source_asset")

    source_in, source_out, visible_duration = _replacement_source_range(
        clip.timeline_start_frame,
        clip.timeline_end_frame,
        clip.source_in_frame,
        frame_count,
    )
    clip.source_path = asset.path
    clip.source_in_frame = source_in
    clip.source_out_frame = source_out
    clip.total_source_frames = frame_count
    clip.source_origin_frame = 0
    clip.timeline_end_frame = int(clip.timeline_start_frame or 0) + visible_duration
    clip.is_generated = False
    clip.generation_params = {}
    clip.takes = []
    clip.active_take = 0
    clip.take_metadata = {}
    _validate_single_driver_per_lane(scene)
    return clip


def _apply_replace_audio_source(project: TimelineProject, scene: Scene, track_id: str, asset_id: str) -> AudioTrack:
    track = _find_audio_track(scene, track_id)
    _require_audio_unlocked(scene, track)
    asset = _resolve_replacement_asset(project, asset_id, "audio")
    duration_frames = _valid_audio_duration_frames(asset, effective_scene_fps(project, scene))
    if duration_frames <= 0:
        _mutation_error("Replacement audio has no duration", 400, "invalid_source_asset")

    source_in, _source_out, visible_duration = _replacement_source_range(
        track.timeline_start_frame,
        track.timeline_end_frame,
        track.source_in_frame,
        duration_frames,
    )
    track.source_path = asset.path
    track.source_in_frame = source_in
    track.total_source_frames = duration_frames
    track.source_origin_frame = 0
    track.timeline_end_frame = int(track.timeline_start_frame or 0) + visible_duration
    return track


def _delete_clip(scene: Scene, clip_id: str, preserve_lane: bool = False) -> None:
    clip = _find_clip(scene, clip_id)
    _require_clip_unlocked(scene, clip)
    deleted_lane = int(clip.track_index or 0)
    should_compact = _is_render_clip(clip) and not preserve_lane
    scene.clips = [item for item in scene.clips if item.clip_id != clip_id]
    _rewrite_link_groups_for_deleted(scene, [_link_ref("clip", clip_id)])
    if should_compact:
        _compact_empty_media_lane(scene, "video", deleted_lane)


def _delete_audio_track(scene: Scene, track_id: str, preserve_lane: bool = False) -> None:
    track = _find_audio_track(scene, track_id)
    _require_audio_unlocked(scene, track)
    deleted_lane = int(track.lane_index or 0)
    scene.audio_tracks = [item for item in scene.audio_tracks if item.track_id != track_id]
    _rewrite_link_groups_for_deleted(scene, [_link_ref("audio", track_id)])
    if not preserve_lane:
        _compact_empty_media_lane(scene, "audio", deleted_lane)


def _apply_bulk_delete_items(scene: Scene, items: list, preserve_lanes: bool = False,
                             apply_linked: bool = False) -> None:
    if not isinstance(items, list):
        _mutation_error("bulk_delete_items requires items", 400)
    if apply_linked:
        linked_items = [item for item in items if str(item.get("type", "")) != "reference"]
        if linked_items:
            # `_item_ref_from_selection` validates each item's own `expected` as
            # it resolves it, so a positional ref that has gone stale refuses
            # here instead of deleting the row that inherited its index.
            refs = [_item_ref_from_selection(scene, item) for item in linked_items]
            _apply_delete_link_refs(scene, refs, preserve_lanes)
        items = [item for item in items if str(item.get("type", "")) == "reference"]
        if not items:
            return
    resolved = []
    for item in items:
        if not isinstance(item, dict):
            _mutation_error("bulk_delete_items item must be an object", 400)
        item_type = str(item.get("type", ""))
        item_id = item.get("id")
        expected = item.get("expected")
        if item_type == "clip":
            clip = _find_clip(scene, str(item_id))
            _require_clip_unlocked(scene, clip)
            resolved.append((item_type, clip, bool(item.get("preserve_lane", preserve_lanes))))
        elif item_type == "audio":
            track = _find_audio_track(scene, str(item_id))
            _require_audio_unlocked(scene, track)
            resolved.append((item_type, track, bool(item.get("preserve_lane", preserve_lanes))))
        elif item_type == "guide":
            _require_lane_unlocked(scene, "guide")
            frame_index = _mutation_int(item_id, "guide frame_index")
            guide = _find_guide(scene, frame_index)
            _validate_guide_identity(guide, expected)
            resolved.append((item_type, guide, True))
        elif item_type == "prompt":
            _require_lane_unlocked(scene, "prompt")
            index = _mutation_int(item_id, "prompt index")
            section = _find_prompt_section(scene, index)
            _validate_prompt_identity(section, expected)
            resolved.append((item_type, index, True))
        elif item_type == "reference":
            reference_item = _find_reference_item(scene, str(item_id))
            _require_lane_unlocked(scene, "reference", int(reference_item.lane_index))
            _reference_item_expected(reference_item, expected, set(reference_item.to_dict()))
            resolved.append((item_type, reference_item, True))
        else:
            _mutation_error(f"Unsupported bulk delete item type: {item_type}", 400)

    video_lanes = []
    audio_lanes = []
    prompt_indexes = []
    guide_frames = set()
    reference_item_ids = set()
    for item_type, item, preserve_lane in resolved:
        if item_type == "clip":
            video_lanes.append(int(item.track_index or 0))
            scene.clips = [clip for clip in scene.clips if clip.clip_id != item.clip_id]
        elif item_type == "audio":
            audio_lanes.append(int(item.lane_index or 0))
            scene.audio_tracks = [track for track in scene.audio_tracks if track.track_id != item.track_id]
        elif item_type == "guide":
            guide_frames.add(int(item.frame_index))
        elif item_type == "prompt":
            prompt_indexes.append(int(item))
        elif item_type == "reference":
            reference_item_ids.add(item.reference_item_id)
        if preserve_lane:
            if item_type == "clip" and video_lanes:
                video_lanes.pop()
            if item_type == "audio" and audio_lanes:
                audio_lanes.pop()

    if guide_frames:
        scene.guide_frames = [guide for guide in scene.guide_frames if int(guide.frame_index) not in guide_frames]
    if reference_item_ids:
        scene.reference_items = [
            item for item in scene.reference_items
            if item.reference_item_id not in reference_item_ids
        ]
    for idx in sorted(set(prompt_indexes), reverse=True):
        if 0 <= idx < len(scene.prompt_sections):
            scene.prompt_sections.pop(idx)
    for lane in sorted(set(video_lanes), reverse=True):
        _compact_empty_media_lane(scene, "video", lane)
    for lane in sorted(set(audio_lanes), reverse=True):
        _compact_empty_media_lane(scene, "audio", lane)
    _prune_linked_item_groups(scene)


def _apply_delete_link_refs(scene: Scene, refs: list[dict], preserve_lanes: bool = False) -> None:
    refs = _expand_linked_refs(scene, refs, True)
    _require_link_refs_unlocked(scene, refs)
    video_lanes = []
    audio_lanes = []
    prompt_ids = set()
    guide_ids = set()
    clip_ids = set()
    audio_ids = set()
    for ref in refs:
        item_type, item_id = _link_ref_key(ref)
        if item_type == "clip":
            clip = _find_clip(scene, item_id)
            if _is_render_clip(clip):
                video_lanes.append(int(getattr(clip, "track_index", 0) or 0))
            clip_ids.add(item_id)
        elif item_type == "audio":
            track = _find_audio_track(scene, item_id)
            audio_lanes.append(int(getattr(track, "lane_index", 0) or 0))
            audio_ids.add(item_id)
        elif item_type == "guide":
            _find_guide_by_id(scene, item_id)
            guide_ids.add(item_id)
        elif item_type == "prompt":
            _find_prompt_section_by_id(scene, item_id)
            prompt_ids.add(item_id)

    if clip_ids:
        scene.clips = [clip for clip in scene.clips if clip.clip_id not in clip_ids]
    if audio_ids:
        scene.audio_tracks = [track for track in scene.audio_tracks if track.track_id not in audio_ids]
    if guide_ids:
        scene.guide_frames = [guide for guide in scene.guide_frames if getattr(guide, "guide_id", "") not in guide_ids]
    if prompt_ids:
        scene.prompt_sections = [
            section for section in scene.prompt_sections
            if getattr(section, "prompt_id", "") not in prompt_ids
        ]

    if not preserve_lanes:
        for lane in sorted(set(video_lanes), reverse=True):
            _compact_empty_media_lane(scene, "video", lane)
        for lane in sorted(set(audio_lanes), reverse=True):
            _compact_empty_media_lane(scene, "audio", lane)
    _rewrite_link_groups_for_deleted(scene, refs)


def _apply_swap_guides(scene: Scene, op: dict) -> tuple:
    """Exchange two guide positions atomically, retaining identity and links."""
    _require_lane_unlocked(scene, "guide")
    frame_a = _mutation_int(op.get("frame_index_a"), "frame_index_a")
    frame_b = _mutation_int(op.get("frame_index_b"), "frame_index_b")
    if frame_a == frame_b:
        _mutation_error("swap_guides requires two distinct guide frames", 400)
    guide_a = _find_guide(scene, frame_a)
    guide_b = _find_guide(scene, frame_b)
    _validate_guide_identity(guide_a, op.get("expected_a"))
    _validate_guide_identity(guide_b, op.get("expected_b"))
    # Do not mint here: the authored Undo baseline would still have no identity.
    # Retire this refusal when all supported stored guides have stable ids.
    if not guide_a.guide_id or not guide_b.guide_id or guide_a.guide_id == guide_b.guide_id:
        _mutation_error("These guides need distinct stable identities before they can be swapped.",
                        409, "identity_mismatch")
    guide_a.frame_index, guide_b.frame_index = frame_b, frame_a
    scene.guide_frames.sort(key=lambda guide: guide.frame_index)
    return guide_a, guide_b


def _apply_move_guide(scene: Scene, op: dict) -> GuideFrame:
    _require_lane_unlocked(scene, "guide")
    old_frame = _mutation_int(op.get("from_frame_index"), "from_frame_index")
    new_frame = _mutation_int(op.get("to_frame_index"), "to_frame_index")
    guide = _find_guide(scene, old_frame)
    _validate_guide_identity(guide, op.get("expected"))
    _validate_guide_destination(scene, new_frame, op.get("expected"), ignore=guide)
    # The editor sends the moving guide's own id; equal to it, it is accepted as
    # is (a stored id that fails the pattern can still be moved). A different
    # id is a rename and is checked like a create.
    own_id = str(getattr(guide, "guide_id", "") or "")
    raw_id = op.get("guide_id")
    if raw_id is None or raw_id == "" or raw_id == own_id:
        next_id = own_id
    else:
        next_id = _client_id(raw_id, _taken_scene_member_ids(scene, "guide_frames", "guide_id"),
                             "Guide")
    next_guide = GuideFrame(
        guide_id=next_id or uuid.uuid4().hex[:8],
        frame_index=new_frame,
        asset_id=str(op.get("asset_id", getattr(guide, "asset_id", "")) or ""),
        source=str(op.get("source", getattr(guide, "source", "") or "asset") or "asset"),
        strength=_mutation_float(op.get("strength", getattr(guide, "strength", 1.0)), "strength", 1.0),
        muted=bool(op.get("muted", getattr(guide, "muted", False))),
        fit_mode=_validated_fit_mode(op["fit_mode"]) if "fit_mode" in op else getattr(guide, "fit_mode", "pad_edge"),
        crop_position=_validated_crop_position(op["crop_position"]) if "crop_position" in op else getattr(guide, "crop_position", "center"),
    )
    replaced_ids = [
        getattr(current, "guide_id", "")
        for current in scene.guide_frames
        if current.frame_index == new_frame and current is not guide
    ]
    scene.guide_frames = [
        current for current in scene.guide_frames
        if current.frame_index not in {old_frame, new_frame}
    ]
    scene.guide_frames.append(next_guide)
    scene.guide_frames.sort(key=lambda g: g.frame_index)
    if replaced_ids:
        _rewrite_link_groups_for_deleted(scene, [_link_ref("guide", guide_id) for guide_id in replaced_ids])
    return next_guide


def _apply_update_guide(scene: Scene, frame_index: int, fields: dict, expected: dict | None = None) -> GuideFrame:
    _require_lane_unlocked(scene, "guide")
    guide = _find_guide(scene, frame_index)
    _validate_guide_identity(guide, expected)
    if "strength" in fields:
        guide.strength = float(fields["strength"])
    if "muted" in fields:
        guide.muted = bool(fields["muted"])
    if "asset_id" in fields:
        guide.asset_id = str(fields["asset_id"] or "")
    if "source" in fields:
        guide.source = str(fields["source"] or "asset")
    if "fit_mode" in fields:
        guide.fit_mode = _validated_fit_mode(fields["fit_mode"])
    if "crop_position" in fields:
        guide.crop_position = _validated_crop_position(fields["crop_position"])
    return guide


def _apply_delete_guide(scene: Scene, frame_index: int, expected: dict | None = None) -> None:
    _require_lane_unlocked(scene, "guide")
    guide = _find_guide(scene, frame_index)
    _validate_guide_identity(guide, expected)
    scene.guide_frames = [current for current in scene.guide_frames if current.frame_index != frame_index]
    _rewrite_link_groups_for_deleted(scene, [_link_ref("guide", getattr(guide, "guide_id", ""))])


def _validate_guide_destination(scene: Scene, frame_index: int, expected,
                                *, ignore=None) -> None:
    """Refuse a write whose destination frame holds a guide the caller never saw.

    Shared by `create_guide` and `move_guide` because both REPLACE at the frame
    they land on, and the question is the same for each: is the guide about to be
    destroyed the one the caller could see? `move_guide` passes `ignore` for the
    guide it is moving, which legitimately occupies the destination when a drag
    ends where it began.
    """
    if not isinstance(expected, dict) or "replaces_guide_id" not in expected:
        _mutation_error(
            "This operation requires the id of the guide it replaces, or an "
            "empty string for none", 400, "missing_expected_identity")
    # Every occupant, not the first: both appliers delete them all, and a claim
    # that names one of two would authorize destroying the other with nothing
    # compared. Duplicates cannot be produced by either operation -- both replace
    # at the frame -- but deserialization does not dedupe, so a hand-edited or
    # imported document can hold them.
    occupants = [str(getattr(guide, "guide_id", "") or "")
                 for guide in scene.guide_frames
                 if int(getattr(guide, "frame_index", 0)) == frame_index
                 and guide is not ignore]
    actual = occupants[0] if len(occupants) == 1 else ("" if not occupants else None)
    if actual is None or str(expected.get("replaces_guide_id") or "") != actual:
        _mutation_error(
            "A guide at this frame changed elsewhere, so this would have "
            "replaced a different one.", 409, "identity_mismatch")


def _validate_guide_creation_identity(scene: Scene, fields: dict, expected) -> None:
    """Refuse a create whose frame is occupied by a guide the caller never saw.

    `_apply_create_guide` REPLACES: it drops every guide already at the frame and
    rewrites their link groups. That is deliberate and two-sided -- the client's
    `_applyLocalCreateGuide` filters the same frame -- so the author who drops a
    second image on an occupied frame means to replace what is there.

    What has no guard is a guide this client cannot see: one another tab placed,
    or one a queued Undo restored inside the write window. So the guard is not
    "is the frame empty" but "name what you are replacing", which lets deliberate
    replacement through and refuses the blind one. An empty string is the
    positive claim that the frame held nothing.

    The mutation dispatcher is the only creator: the legacy `POST .../guides` route,
    which called `_apply_create_guide` with a bare body, was retired in write
    pipeline 1a.
    """
    _validate_guide_destination(
        scene, _mutation_int(fields.get("frame_index", 0), "frame_index", 0),
        expected)


def _apply_create_guide(scene: Scene, fields: dict) -> GuideFrame:
    _require_lane_unlocked(scene, "guide")
    # Read before the guide it replaces is removed, so a replaced guide's id
    # stays taken (the unknown-field overlay still holds it until a save).
    guide_id = _client_id(fields.get("guide_id"),
                          _taken_scene_member_ids(scene, "guide_frames", "guide_id"), "Guide")
    guide = GuideFrame(
        guide_id=guide_id or uuid.uuid4().hex[:8],
        frame_index=_mutation_int(fields.get("frame_index", 0), "frame_index", 0),
        asset_id=str(fields.get("asset_id", "") or ""),
        source=str(fields.get("source", "asset") or "asset"),
        strength=_mutation_float(fields.get("strength", 1.0), "strength", 1.0),
        muted=bool(fields.get("muted", False)),
        fit_mode=_validated_fit_mode(fields["fit_mode"]) if "fit_mode" in fields else DEFAULT_FIT_MODE,
        crop_position=_validated_crop_position(fields["crop_position"]) if "crop_position" in fields else DEFAULT_CROP_POSITION,
    )
    replaced_ids = [
        getattr(current, "guide_id", "")
        for current in scene.guide_frames
        if current.frame_index == guide.frame_index
    ]
    scene.guide_frames = [current for current in scene.guide_frames if current.frame_index != guide.frame_index]
    scene.guide_frames.append(guide)
    scene.guide_frames.sort(key=lambda g: g.frame_index)
    if replaced_ids:
        _rewrite_link_groups_for_deleted(scene, [_link_ref("guide", guide_id) for guide_id in replaced_ids])
    return guide


def _next_prompt_section_content(section: PromptSection, fields: dict) -> tuple[dict, dict]:
    """Apply one content patch on a copy and translate anchor conflicts.

    The copy makes a multi-channel flat patch atomic: an unanchored first
    channel cannot mutate the live section before a later anchored channel is
    rejected.
    """
    trial = copy.deepcopy(section)
    raw_channels = fields.get("channels")
    try:
        if "channel_docs" in fields:
            trial.set_channel_documents(fields["channel_docs"])
        elif isinstance(raw_channels, dict):
            trial.set_channels(prompt_payload.merge_channels(trial.channels, raw_channels))
        elif "prompt" in fields:
            trial.prompt = str(fields["prompt"])
    except ValueError as exc:
        if str(exc) == "structured_edit_conflict":
            _mutation_error(
                "This prompt contains Context chips and requires a structured edit",
                409, "structured_edit_conflict")
        raise
    return trial.channel_docs, trial.channels


def _apply_update_prompt_section(scene: Scene, index: int, fields: dict, expected: dict | None = None) -> PromptSection:
    _require_lane_unlocked(scene, "prompt")
    section = _find_prompt_section(scene, index)
    _validate_prompt_identity(section, expected)
    fields = _merge_prompt_edit_fields(fields, section.channel_docs, section.attachments)
    range_changed = "start_frame" in fields or "end_frame" in fields
    new_start = int(fields["start_frame"]) if "start_frame" in fields else section.start_frame
    new_end = int(fields["end_frame"]) if "end_frame" in fields else section.end_frame
    if range_changed:
        # Text-only updates skip the overlap check so legacy stored overlaps
        # stay editable; only a range change may not create a NEW overlap.
        _require_no_prompt_overlap(scene, new_start, new_end, ignore=section)
    next_docs, next_channels = _next_prompt_section_content(section, fields)
    section.start_frame = new_start
    section.end_frame = new_end
    section.channel_docs = next_docs
    section.channels = next_channels
    if "muted" in fields:
        section.muted = bool(fields["muted"])
    if "attachments" in fields:
        section.attachments = _validated_attachments(
            fields["attachments"], scene=scene, exclude_section=section)
    if "global_channel_exceptions" in fields:
        section.global_channel_exceptions = prompt_payload.normalize_channel_exceptions(
            fields["global_channel_exceptions"])
    scene.prompt_sections.sort(key=lambda s: s.start_frame)
    return section


def _apply_delete_prompt_section(scene: Scene, index: int, expected: dict | None = None) -> None:
    _require_lane_unlocked(scene, "prompt")
    section = _find_prompt_section(scene, index)
    _validate_prompt_identity(section, expected)
    prompt_id = getattr(section, "prompt_id", "")
    scene.prompt_sections.pop(index)
    _rewrite_link_groups_for_deleted(scene, [_link_ref("prompt", prompt_id)])


def _apply_create_prompt_section(scene: Scene, fields: dict) -> PromptSection:
    _require_lane_unlocked(scene, "prompt")
    prompt_id = _client_id(fields.get("prompt_id"),
                           _taken_scene_member_ids(scene, "prompt_sections", "prompt_id"),
                           "Prompt section")
    raw_channels = fields.get("channels")
    start_frame = _mutation_int(fields.get("start_frame", 0), "start_frame", 0)
    end_frame = _mutation_int(fields.get("end_frame", 0), "end_frame", 0)
    _require_no_prompt_overlap(scene, start_frame, end_frame)
    # The mutation op is the only creator since the legacy POST route was retired.
    if _newly_unanchored_inline(
            {}, [], fields.get("channel_docs") if isinstance(fields.get("channel_docs"), dict) else {},
            fields.get("attachments") if isinstance(fields.get("attachments"), list) else []):
        _mutation_error(_UNANCHORED_INLINE_MESSAGE, 400, "unanchored_inline_attachment")
    section = PromptSection(
        start_frame=start_frame,
        end_frame=end_frame,
        prompt=str(fields.get("prompt", "") or ""),
        channels=raw_channels if isinstance(raw_channels, dict) else None,
        muted=bool(fields.get("muted", False)),
        global_channel_exceptions=fields.get("global_channel_exceptions"),
        channel_docs=(fields.get("channel_docs")
                      if isinstance(fields.get("channel_docs"), dict) else None),
        attachments=_validated_attachments(fields.get("attachments"), scene=scene),
    )
    if prompt_id:
        section.prompt_id = prompt_id
    scene.prompt_sections.append(section)
    scene.prompt_sections.sort(key=lambda s: s.start_frame)
    return section


def _prompt_section_structure(scene: Scene) -> list[dict]:
    """The structural shape of a scene's prompt sections, in order."""
    return [{"prompt_id": str(getattr(section, "prompt_id", "") or ""),
             "start_frame": int(getattr(section, "start_frame", 0) or 0),
             "end_frame": int(getattr(section, "end_frame", 0) or 0)}
            for section in getattr(scene, "prompt_sections", []) or []]


def _validate_prompt_replacement_identity(scene: Scene, expected) -> None:
    """Refuse a wholesale replacement of a collection that has since changed.

    `replace_prompt_sections` assigns `scene.prompt_sections` outright, so every
    concurrent edit inside the write window is discarded without a word. The
    guard is the ordered structure it believes it is replacing -- prompt ids with
    their bounds -- which is the same shape `reorder_members` guards with
    `expected_member_ids`, and it catches an insert, a delete, a reorder or a
    retime.

    **Not covered, and stated rather than implied:** a concurrent edit to a
    section's CONTENT that leaves its id and bounds alone. Catching that needs a
    canonical content hash computed identically in Python and JavaScript, which
    would be a new cross-language mirror and owes its own parity test; the
    per-document `prompt_edit` guard covers ordinary prompt text editing on its
    own surface. The bug tracker carries the remainder.
    """
    if not isinstance(expected, dict) or "sections" not in expected:
        _mutation_error(
            "replace_prompt_sections requires the sections it replaces",
            400, "missing_expected_identity")
    wanted = expected.get("sections")
    if not isinstance(wanted, list):
        _mutation_error(
            "replace_prompt_sections requires a sections list to compare",
            400, "missing_expected_identity")
    # `_mutation_int`, never bare `int()`: a body is caller-supplied, and a raw
    # ValueError escapes both the route's own handler and
    # `_project_error_middleware`, so aiohttp answers outside the application --
    # no editor security headers, no CSP, connection force-closed. That is the
    # failure the storage-integrity policy exists to prevent.
    normalized = [{"prompt_id": str((value or {}).get("prompt_id", "") or ""),
                   "start_frame": _mutation_int(
                       (value or {}).get("start_frame", 0), "start_frame", 0),
                   "end_frame": _mutation_int(
                       (value or {}).get("end_frame", 0), "end_frame", 0)}
                  for value in wanted if isinstance(value, dict)]
    if len(normalized) != len(wanted) or normalized != _prompt_section_structure(scene):
        _mutation_error(
            "The prompt sections changed elsewhere, so this would have replaced "
            "a different set.", 409, "identity_mismatch")


def _apply_replace_prompt_sections(scene: Scene, values) -> list[PromptSection]:
    """Atomic Writing-mode reconciliation with stable prompt identities."""
    _require_lane_unlocked(scene, "prompt")
    if not isinstance(values, list):
        _mutation_error("replace_prompt_sections requires a sections list", 400,
                        "invalid_prompt_reconciliation")
    sections = []
    seen_ids = set()
    previous_end = -1
    for raw in sorted((value for value in values if isinstance(value, dict)),
                      key=lambda value: int(value.get("start_frame", 0) or 0)):
        section = PromptSection.from_dict(raw)
        # A section sent without an id (a REST caller; the editor always sends
        # one) is minted here, as `from_dict` does for an absent key. Writing's
        # own ids are `draft:<uuid>`, which `_client_id`'s pattern refuses, so
        # this op keeps its own duplicate check instead of the create
        # validator; retain until Writing drafts stop minting `draft:` ids.
        if not str(section.prompt_id or ""):
            section.prompt_id = uuid.uuid4().hex[:8]
        prompt_id = str(section.prompt_id or "")
        if prompt_id in seen_ids:
            _mutation_error("Writing reconciliation contains duplicate prompt ids",
                            409, "invalid_prompt_reconciliation")
        if section.end_frame <= section.start_frame or section.start_frame < previous_end:
            _mutation_error("Writing reconciliation contains overlapping sections",
                            409, "invalid_prompt_reconciliation")
        seen_ids.add(prompt_id)
        previous_end = section.end_frame
        sections.append(section)
    # Judged per prompt id: a section may not lose an inline-only record's
    # last anchor and keep the record. Records arriving unanchored are not
    # refused here, because this op also replays carried sections (browser
    # templates, prompt history) whose legacy orphans are tolerated at rest.
    before_by_id = {str(getattr(value, "prompt_id", "") or ""): value
                    for value in getattr(scene, "prompt_sections", []) or []}
    for section in sections:
        previous = before_by_id.get(str(section.prompt_id or ""))
        if _newly_unanchored_inline(
                getattr(previous, "channel_docs", None) or {},
                getattr(previous, "attachments", None) or [],
                section.channel_docs or {}, section.attachments or [], created=False):
            _mutation_error(_UNANCHORED_INLINE_MESSAGE, 409, "unanchored_inline_attachment")
    # Writing-mode Apply replaces every section at once, so the scene cap is
    # checked against the incoming set as a whole rather than section by
    # section. This is the highest-volume attachment write in the product.
    total_attachments = sum(len(value.attachments or []) for value in sections)
    total_attachments += len(getattr(scene, "global_attachments", []) or [])
    if total_attachments > prompt_context.MAX_ATTACHMENTS_PER_SCENE:
        _mutation_error(
            f"A scene may contain at most {prompt_context.MAX_ATTACHMENTS_PER_SCENE} "
            "Context attachments.", 400, "attachment_limit")
    for value in sections:
        capability_overflow = prompt_context.attachment_limit_errors(
            value.attachments)
        if capability_overflow:
            _mutation_error(str(capability_overflow[0]["message"]), 400,
                            str(capability_overflow[0]["code"]))
    scene.prompt_sections = sections
    scene._ensure_stable_link_item_ids()
    # Broken external consumers remain visible; link compilation reports the
    # deleted source and blocks enqueue instead of retargeting it silently.
    return sections


def _apply_prompt_context_dependencies(project: TimelineProject, op: dict) -> dict:
    """Import a browser-template dependency closure without overwriting ids.

    The operation shares the scene mutation's version check and single project
    save. Existing identical definitions are harmless; an id collision with a
    different immutable profile or semantic unit is a rebind problem and must
    never be resolved by choosing one side silently.
    """
    raw_profiles = op.get("profiles", [])
    raw_units = op.get("semantic_units", [])
    if not isinstance(raw_profiles, list) or not isinstance(raw_units, list):
        _mutation_error("Prompt Context dependencies must be lists", 400,
                        "invalid_prompt_context_dependencies")
    if any(not isinstance(value, dict) for value in raw_profiles):
        _mutation_error("Every Prompt Context profile dependency must be an object",
                        400, "invalid_prompt_context_dependencies")
    if any(not isinstance(value, dict) for value in raw_units):
        _mutation_error("Every Prompt Identity dependency must be an object", 400,
                        "invalid_prompt_context_dependencies")
    if any(not str(value.get("profile_id") or "").strip()
           or not str(value.get("version") or "").strip()
           for value in raw_profiles):
        _mutation_error(
            "Every Prompt Context profile dependency needs an exact id and version",
            400, "invalid_prompt_context_dependencies")
    if any(not str(value.get("semantic_unit_id") or "").strip()
           for value in raw_units):
        _mutation_error(
            "Every Prompt Identity dependency needs an exact stable id", 400,
            "invalid_prompt_context_dependencies")

    profiles = []
    try:
        profiles = [prompt_context.normalize_profile(value)
                    for value in raw_profiles]
    except ValueError as exc:
        _mutation_error(f"Invalid Prompt Context profile dependency: {exc}", 400,
                        "invalid_prompt_context_dependencies")
    units = [prompt_context.normalize_semantic_unit(value)
             for value in raw_units]

    profile_by_key = {
        f"{value.get('profile_id')}@{value.get('version')}": value
        for value in project.prompt_context_profiles if isinstance(value, dict)
    }
    imported_profiles = []
    for profile in profiles:
        key = f"{profile.get('profile_id')}@{profile.get('version')}"
        current = profile_by_key.get(key)
        if current is not None and current != profile:
            _mutation_error(
                f"Prompt Context profile {key!r} already has a different definition; rebind it.",
                409, "prompt_context_dependency_conflict")
        if current is None:
            profile_by_key[key] = profile
            imported_profiles.append(profile)

    unit_by_id = {
        str(value.get("semantic_unit_id") or ""): value
        for value in project.prompt_semantic_units if isinstance(value, dict)
    }
    imported_units = []
    for unit in units:
        unit_id = unit["semantic_unit_id"]
        current = unit_by_id.get(unit_id)
        if current is not None and current != unit:
            _mutation_error(
                f"Prompt Subject {unit_id!r} already has a different definition; rebind it.",
                409, "prompt_context_dependency_conflict")
        if current is None:
            unit_by_id[unit_id] = unit
            imported_units.append(unit)

    # Dependency transport preserves exact stable ids and handles. Preflight
    # the complete prospective unit set before mutating the project, including
    # other units in this import and project-owned physical Reference handles.
    prospective_units = list(unit_by_id.values())
    for unit in imported_units:
        _require_prompt_handle_available(
            project, unit.get("handle", ""), "prompt identity",
            unit["semantic_unit_id"], semantic_units=prospective_units)

    project.prompt_context_profiles.extend(imported_profiles)
    project.prompt_semantic_units.extend(imported_units)
    return {"type": "import_prompt_context_dependencies",
            "profiles": len(imported_profiles),
            "semantic_units": len(imported_units)}


def _apply_create_prompt_semantic_unit(
        project: TimelineProject, scene: Scene, op: dict, *, template=None) -> dict:
    """Create one assetless Prompt Identity inside the scene transaction.

    The browser owns the stable id and a handle *suggestion*.  The locked
    project mutation owns the collision check, final handle, and ordering so
    two editors cannot materialize the same visible identity concurrently.
    This operation is intentionally narrower than dependency import: imports
    preserve exact handles and refuse collisions, while ad-hoc authoring may
    derive a collision-free suffix.
    """
    raw = op.get("unit") if isinstance(op.get("unit"), dict) else {}
    unit_id = str(raw.get("semantic_unit_id") or "").strip()
    if not unit_id:
        _mutation_error("A client-stable Prompt Identity id is required", 400,
                        "invalid_prompt_semantic_unit")
    name = str(raw.get("name") or "").strip()
    if not name:
        _mutation_error("Prompt Identity name is required", 400,
                        "invalid_prompt_semantic_unit")
    kind = str(raw.get("kind") or "subject").strip() or "subject"
    definition = str(raw.get("definition") or "")
    if template is None:
        template = prompt_channel_templates.resolve_channel_template(project.metadata)
    try:
        profile = prompt_context.resolve_profile(
            _scene_prompt_context_profile_key(project, scene),
            template=template,
            custom_profiles=getattr(project, "prompt_context_profiles", []),
        )
    except prompt_context.ProfileResolutionError as exc:
        _mutation_error(
            f"The active prompt format cannot create a speaking identity: {exc}",
            409, "invalid_prompt_context_profile")
    declaration = prompt_context.identity_kind_for(profile, kind)
    if not declaration or declaration.get("speaks") is not True:
        _mutation_error(
            f"Identity kind {kind!r} cannot speak in the active prompt format.",
            400, "prompt_identity_kind_cannot_speak")
    existing = next((value for value in project.prompt_semantic_units
                     if isinstance(value, dict)
                     and str(value.get("semantic_unit_id") or "") == unit_id), None)
    if existing is not None:
        # Version-conflict retries can replay an already-committed client id.
        # Treat only the same immutable creation intent as idempotent; a
        # different identity using that id is a collision, never a rebind.
        same_intent = (
            str(existing.get("name") or "") == name
            and str(existing.get("kind") or "subject") == kind
            and str(existing.get("definition") or "") == definition
            and not (existing.get("sources") or [])
            and not (existing.get("attachment_defaults") or {})
            and not (existing.get("disabled_capabilities") or [])
            and not str(existing.get("visual_intent") or "")
            and not str(existing.get("audio_intent") or "")
        )
        if not same_intent:
            _mutation_error(
                f"Prompt Identity id {unit_id!r} already has a different definition.",
                409, "prompt_semantic_unit_collision")
        return {"type": "create_prompt_semantic_unit", "created": False,
                "semantic_unit_id": unit_id, "unit": copy.deepcopy(existing)}

    handle = _materialized_prompt_handle(
        project, op.get("handle_suggestion"), "prompt identity", unit_id)
    next_order = max(
        [int(value.get("order") or 0) for value in project.prompt_semantic_units
         if isinstance(value, dict)] or [-1]) + 1
    unit = prompt_context.normalize_semantic_unit({
        "semantic_unit_id": unit_id,
        "handle": handle,
        "name": name,
        "kind": kind,
        "definition": definition,
        "order": next_order,
        # Other speakers are semantic-only by contract. Do not accept a
        # browser-supplied physical source on this route.
        "sources": [],
    })
    project.prompt_semantic_units.append(unit)
    return {"type": "create_prompt_semantic_unit", "created": True,
            "semantic_unit_id": unit_id, "unit": copy.deepcopy(unit)}


# One identity may cite many members, but not an unbounded list: the editor
# shows every source row, and a compile walks them per chip.
MAX_PROMPT_IDENTITY_SOURCES = 64


def _validated_prompt_identity_sources(project: TimelineProject, profile, sources,
                                       *, previous=(), identity_name="") -> list:
    """Refuse identity sources a write is ADDING that cannot resolve.

    A source must name a Library member of the entity it says owns it, and its
    contribution must be empty or come from the format's contribution
    vocabulary. Sources already stored on the identity are tolerated as they
    are: deleting a member prunes them, and the identity editor shows what
    remains as "Missing saved sources" for repair, so refusing them would make
    every later edit of that identity unsavable.
    """
    sources = list(sources or [])
    if len(sources) > MAX_PROMPT_IDENTITY_SOURCES:
        _mutation_error(
            f"A Prompt Identity may cite at most {MAX_PROMPT_IDENTITY_SOURCES} sources.",
            400, "prompt_identity_sources_over_cap")
    stored = {(str(value.get("entity_id") or ""), str(value.get("member_id") or ""))
              for value in previous or [] if isinstance(value, dict)}
    owners = {member.member_id: reference.reference_id
              for reference in project.references for member in reference.members}
    # No profile: a project-level write that serves scenes under several
    # formats, so only membership is checked.
    vocabulary = None if profile is None else {
        str(entry.get("value") or "")
        for entries in prompt_context.effective_contribution_catalog(profile).values()
        if isinstance(entries, list)
        for entry in entries if isinstance(entry, dict)}
    for source in sources:
        key = (str(source.get("entity_id") or ""), str(source.get("member_id") or ""))
        if key in stored:
            continue
        if owners.get(key[1]) != key[0]:
            subject = f"{identity_name!r} cites" if identity_name else "A Prompt Identity cites"
            _mutation_error(
                f"{subject} a Library member that is no longer in its Reference "
                f"(member {key[1]!r}, Reference {key[0]!r}). Choose its sources again.",
                409, "prompt_identity_source_missing")
        contribution = str(source.get("contribution") or "")
        if vocabulary is not None and contribution and contribution not in vocabulary:
            _mutation_error(
                f"Contribution {contribution!r} is not declared by the active prompt format.",
                400, "prompt_identity_contribution_undeclared")
    return sources


def _prompt_identity_create_fields(unit) -> dict:
    """The authored fields one identity create decides; the server owns the rest."""
    value = copy.deepcopy(unit)
    for key in ("semantic_unit_id", "handle", "order"):
        value.pop(key, None)
    return value


def _apply_create_prompt_identity_with_sources(
        project: TimelineProject, scene: Scene, op: dict, *, template=None,
        validate_sources=True) -> dict:
    """Create one authored Prompt Identity, physical sources included.

    The Attach dialog's "New identity…" route: the same fields as the identity
    editor, committed in the scene transaction that binds the chip, so the
    gesture is one Undo step and a Writing draft can hold it until Apply. A new
    operation rather than a field on `create_prompt_semantic_unit`, which an
    older server would accept while silently dropping the sources. Any kind the
    format declares may be created here, speaking or not.

    A preview overlay passes `validate_sources=False`: a pending Writing create
    may cite a member deleted since it was drafted, and the compile's own
    `reference_source_removed` warning names that on the chip (the deleted
    source is left out) instead of the whole preview failing. Apply always
    validates.
    """
    raw = op.get("unit") if isinstance(op.get("unit"), dict) else {}
    unit_id = str(raw.get("semantic_unit_id") or "").strip()
    if not unit_id:
        _mutation_error("A client-stable Prompt Identity id is required", 400,
                        "invalid_prompt_semantic_unit")
    if not str(raw.get("name") or "").strip():
        _mutation_error("Prompt Identity name is required", 400,
                        "invalid_prompt_semantic_unit")
    if template is None:
        template = prompt_channel_templates.resolve_channel_template(project.metadata)
    try:
        profile = prompt_context.resolve_profile(
            _scene_prompt_context_profile_key(project, scene),
            template=template,
            custom_profiles=getattr(project, "prompt_context_profiles", []),
        )
    except prompt_context.ProfileResolutionError as exc:
        _mutation_error(f"The active prompt format cannot create an identity: {exc}",
                        409, "invalid_prompt_context_profile")
    # `voice` is the retired voice binding; a new identity declares its voice
    # as an audio source, so a client-sent one is not adopted.
    unit = prompt_context.normalize_semantic_unit({
        **{key: copy.deepcopy(value) for key, value in raw.items() if key != "voice"},
        "semantic_unit_id": unit_id, "name": str(raw.get("name") or "").strip()})
    if not prompt_context.identity_kind_for(profile, unit["kind"]):
        _mutation_error(
            f"Identity kind {unit['kind']!r} is not declared by the active prompt format.",
            400, "prompt_identity_kind_undeclared")
    existing = next((value for value in project.prompt_semantic_units
                     if isinstance(value, dict)
                     and str(value.get("semantic_unit_id") or "") == unit_id), None)
    if existing is not None:
        # A retry can replay a committed client id. It is the same request
        # only when every authored field, sources included, is the same.
        if (_prompt_identity_create_fields(prompt_context.normalize_semantic_unit(existing))
                != _prompt_identity_create_fields(unit)):
            _mutation_error(
                f"Prompt Identity id {unit_id!r} already has a different definition.",
                409, "prompt_semantic_unit_collision")
        return {"type": "create_prompt_identity_with_sources", "created": False,
                "semantic_unit_id": unit_id, "unit": copy.deepcopy(existing)}
    if validate_sources:
        unit["sources"] = _validated_prompt_identity_sources(
            project, profile, unit["sources"], identity_name=unit["name"])
    unit["handle"] = _materialized_prompt_handle(
        project, op.get("handle_suggestion"), "prompt identity", unit_id)
    unit["order"] = max(
        [int(value.get("order") or 0) for value in project.prompt_semantic_units
         if isinstance(value, dict)] or [-1]) + 1
    project.prompt_semantic_units.append(unit)
    return {"type": "create_prompt_identity_with_sources", "created": True,
            "semantic_unit_id": unit_id, "unit": copy.deepcopy(unit)}


def _prompt_semantic_unit_is_referenced(project: TimelineProject,
                                        unit_id: str) -> bool:
    """Whether a live authored scene still names one Prompt Identity."""
    for scene in project.scenes:
        attachments = list(getattr(scene, "global_attachments", []) or [])
        for section in getattr(scene, "prompt_sections", []) or []:
            attachments.extend(getattr(section, "attachments", []) or [])
        if unit_id in prompt_context.semantic_identity_dependency_ids(attachments):
            return True
    return False


def _apply_delete_prompt_semantic_unit_if_unreferenced(
        project: TimelineProject, op: dict) -> dict:
    """Best-effort cleanup for history without deleting shared user data."""
    unit_id = str(op.get("semantic_unit_id") or "").strip()
    if not unit_id:
        _mutation_error("Prompt Identity id is required", 400,
                        "invalid_prompt_semantic_unit")
    index = next((index for index, value in enumerate(project.prompt_semantic_units)
                  if isinstance(value, dict)
                  and str(value.get("semantic_unit_id") or "") == unit_id), -1)
    if index < 0:
        return {"type": "delete_prompt_semantic_unit_if_unreferenced",
                "semantic_unit_id": unit_id, "deleted": False,
                "reason": "missing"}
    unit = project.prompt_semantic_units[index]
    expected = op.get("expected")
    if not isinstance(expected, dict) or not expected:
        _mutation_error(
            "Guarded Prompt Identity cleanup requires the complete created unit snapshot.",
            400, "invalid_prompt_semantic_unit_cleanup")
    # History may clean up only the exact server-owned record it created.
    # A partial projection would turn omitted fields into an authorization to
    # delete later user edits, which is precisely what this guard prevents.
    if expected != unit:
        return {"type": "delete_prompt_semantic_unit_if_unreferenced",
                "semantic_unit_id": unit_id, "deleted": False,
                "reason": "changed"}
    if _prompt_semantic_unit_is_referenced(project, unit_id):
        return {"type": "delete_prompt_semantic_unit_if_unreferenced",
                "semantic_unit_id": unit_id, "deleted": False,
                "reason": "referenced"}
    project.prompt_semantic_units.pop(index)
    return {"type": "delete_prompt_semantic_unit_if_unreferenced",
            "semantic_unit_id": unit_id, "deleted": True}


_REFERENCE_ITEM_FIELDS = {
    "lane_index", "start_frame", "end_frame", "members", "prompt_override",
    "strength", "sequence_frames", "muted",
}


def _find_reference_item(scene: Scene, reference_item_id: str) -> ReferenceItem:
    item = next(
        (
            candidate for candidate in getattr(scene, "reference_items", []) or []
            if str(getattr(candidate, "reference_item_id", "") or "") == str(reference_item_id or "")
        ),
        None,
    )
    if item is None:
        _mutation_error(f"Reference item not found: {reference_item_id}", 404, "item_not_found")
    return item


def _reference_item_expected(item: ReferenceItem, expected, keys) -> None:
    """Refuse unless `expected` describes the stored item on every key named.

    `members` is compared after the route's own member normalization on both
    sides. The client sends the rows it was SERVED, which carry the save
    overlay's unknown member keys and stored spellings `from_dict` reads as
    absent; comparing those with the canonical rows made such an item
    undeletable (backlog step 1, #81). The compare stays strict on every
    modeled member field, on member order and on membership.
    """
    expected = _require_expected(expected, set(keys), "reference item mutation")
    current = item.to_dict()
    for key in keys:
        value, wanted = current.get(key), expected.get(key)
        if key == "members":
            if not isinstance(wanted, list):
                _mutation_error("Reference item identity mismatch", 409, "identity_mismatch")
            value = normalize_staged_members(value)
            wanted = normalize_staged_members(wanted)
        if not _expected_matches(value, wanted):
            _mutation_error("Reference item identity mismatch", 409, "identity_mismatch")


def member_population_compatible(
    population: str,
    media_kind: str,
    asset_type: str,
    *,
    has_audio: bool = False,
) -> bool:
    """Whether one asset may be staged on a Reference lane, by media alone.

    Extracted so the browser can mirror the RULE rather than a reimplementation
    of it: inside `_canonical_reference_member_refs` this was interleaved with
    member lookup, uniqueness, intent/role validation and `_mutation_error`
    raises, leaving a JS parity test nothing to compare against.

    `population` is read from the lane recipe's `soft["physical_population"]`
    exactly as the caller reads it — deliberately WITHOUT
    `minimax_h3.lane_population`'s `recipe_id` fallback, so a bare-bodied lane
    carrying only `recipe_id` stays as permissive here as it is at staging.

    Mirrored in `web/js/reference_lane_identity.js` as
    `memberPopulationCompatible`.
    """
    if media_kind == "image":
        if population == "pictures":
            return asset_type == "image"
        if population == "videos":
            return asset_type == "video"
        return asset_type in {"image", "video"}
    if media_kind == "video":
        return asset_type == "video"
    return asset_type == "audio" or (asset_type == "video" and bool(has_audio))


def _canonical_reference_member_refs(
    project: TimelineProject,
    raw_members,
    media_kind: str,
    recipe: dict | None = None,
    active_profile: str = "",
    legacy_members=None,
) -> list[dict]:
    if not isinstance(raw_members, list) or not raw_members:
        _mutation_error("Reference items require at least one Library member", 400, "invalid_reference_item")
    by_member_id = {
        member.member_id: (reference, member)
        for reference in project.references
        for member in reference.members
    }
    soft = recipe.get("soft") if isinstance(recipe, dict) else {}
    soft = soft if isinstance(soft, dict) else {}
    role_fields = {str(value) for value in soft.get("role_fields", [])}
    legacy_by_member = {
        str(value.get("member_id") or ""): value
        for value in (legacy_members or []) if isinstance(value, dict)
    }
    result = []
    seen = set()
    for raw in raw_members:
        if not isinstance(raw, dict):
            _mutation_error("Reference item members must be objects", 400, "invalid_reference_item")
        member_id = str(raw.get("member_id", "") or "")
        resolved = by_member_id.get(member_id)
        if resolved is None:
            _mutation_error(f"Reference member not found: {member_id}", 404, "item_not_found")
        reference, member = resolved
        if member_id in seen:
            _mutation_error("Reference item members must be unique", 400, "invalid_reference_item")
        asset = project.get_asset(member.asset_id)
        if asset is None:
            _mutation_error(f"Reference member asset not found: {member.asset_id}", 404, "asset_not_found")
        asset_type = str(getattr(asset, "asset_type", "") or "")
        compatible = member_population_compatible(
            str(soft.get("physical_population") or ""),
            media_kind,
            asset_type,
            has_audio=bool(getattr(asset, "has_audio", False)),
        )
        if not compatible:
            _mutation_error(
                f"Reference member {member_id} is incompatible with the {media_kind} lane",
                409,
                "reference_media_kind_mismatch",
            )
        normalized = {"entity_id": reference.reference_id, "member_id": member_id}
        legacy = legacy_by_member.get(member_id, {})
        unchanged = lambda field, value: str(legacy.get(field) or "") == str(value or "")
        visual_intent = str(raw.get("visual_intent") or "")
        if visual_intent:
            if "visual_intent" not in role_fields and not unchanged(
                    "visual_intent", visual_intent):
                _mutation_error("This recipe does not expose visual preservation",
                                409, "unsupported_reference_member_field")
            if media_kind not in {"image", "video"} and not unchanged(
                    "visual_intent", visual_intent):
                _mutation_error("Visual preservation requires an Image or Video member",
                                409, "reference_media_kind_mismatch")
            if (visual_intent not in prompt_context.VISUAL_INTENTS
                    and not unchanged("visual_intent", visual_intent)):
                _mutation_error("Invalid staged visual role", 400,
                                "invalid_reference_item")
            normalized["visual_intent"] = visual_intent
        audio_intent = str(raw.get("audio_intent") or "")
        if audio_intent:
            if "audio_intent" not in role_fields and not unchanged(
                    "audio_intent", audio_intent):
                _mutation_error("This recipe does not expose audio preservation",
                                409, "unsupported_reference_member_field")
            if (media_kind not in {"audio", "video"}
                    and str(soft.get("physical_population") or "") != "videos"
                    and not unchanged(
                    "audio_intent", audio_intent)):
                _mutation_error("Audio preservation requires an Audio or Video member",
                                409, "reference_media_kind_mismatch")
            if (audio_intent not in prompt_context.AUDIO_INTENTS
                    and not unchanged("audio_intent", audio_intent)):
                _mutation_error("Invalid staged audio role", 400,
                                "invalid_reference_item")
            normalized["audio_intent"] = audio_intent
        role = str(raw.get("role") or "").strip()
        if role:
            if "role" not in role_fields and not unchanged("role", role):
                _mutation_error("This recipe does not expose a per-member role",
                                409, "unsupported_reference_member_field")
            try:
                role = prompt_context.normalize_reference_role(
                    role, recipe or {}, profiles=project.prompt_context_profiles,
                    active_profile=active_profile)
            except ValueError as exc:
                if not unchanged("role", role):
                    _mutation_error(str(exc), 409, "unsupported_reference_role")
            normalized["role"] = role
        result.append(normalized)
        seen.add(member_id)
    return result


def _reference_item_start(scene: Scene, start) -> int:
    """An authored start, clamped into the scene: `[0, duration - 1]`."""
    start_frame = max(0, _mutation_int(start, "start_frame", 0))
    duration = max(0, int(getattr(scene, "duration_frames", 0) or 0))
    if duration > 0:
        start_frame = min(start_frame, duration - 1)
    return start_frame


def _reference_item_end(scene: Scene, start_frame: int, end) -> int:
    """An authored end after `start_frame`, clamped to the scene; `-1` runs to its end."""
    end_frame = _mutation_int(end, "end_frame", -1)
    if end_frame < 0:
        return -1
    if end_frame <= start_frame:
        _mutation_error("Reference item range must be at least one frame", 409, "invalid_range")
    duration = max(0, int(getattr(scene, "duration_frames", 0) or 0))
    if duration > 0:
        end_frame = min(end_frame, duration)
        if end_frame <= start_frame:
            _mutation_error("Reference item range is outside the scene", 409, "invalid_range")
    return end_frame


def _reference_item_bounds(scene: Scene, start, end) -> tuple[int, int]:
    start_frame = _reference_item_start(scene, start)
    return start_frame, _reference_item_end(scene, start_frame, end)


def _reference_item_update_bounds(scene: Scene, item: ReferenceItem,
                                  fields: dict) -> tuple[int, int]:
    """The range an update leaves: only the bounds it NAMES change (D8).

    A named bound is clamped as `_reference_item_bounds` clamps it; an unnamed
    one is kept verbatim, even outside the scene. Re-clamping both cut the
    stored end of an item straddling the scene end on a Start-only write, and
    moved a stored start past the scene on any write at all.

    A bound sent at its stored value counts as unnamed: the trim and drag
    commits send both bounds, so a left-edge trim would otherwise still cut an
    end the author never touched. The "end follows start" check judges the
    resulting pair whenever either bound changes.
    """
    start_frame = int(item.start_frame)
    end_frame = int(item.end_frame)
    start_named = ("start_frame" in fields
                   and _mutation_int(fields["start_frame"], "start_frame", 0) != start_frame)
    requested_end = _mutation_int(fields.get("end_frame"), "end_frame", -1)
    end_named = ("end_frame" in fields
                 and (-1 if requested_end < 0 else requested_end) != end_frame)
    if start_named:
        start_frame = _reference_item_start(scene, fields["start_frame"])
    if end_named:
        end_frame = _reference_item_end(scene, start_frame, fields["end_frame"])
    elif start_named and 0 <= end_frame <= start_frame:
        _mutation_error("Reference item range must be at least one frame", 409, "invalid_range")
    return start_frame, end_frame


def _reference_effective_bounds(duration, item):
    """A stored row's range for overlap: a `-1` end runs to the scene end, and
    never ends before the frame after its start, so a sentinel row lying past a
    shrunk scene still occupies one frame. Mirrored by
    `referenceItemEffectiveBounds` (`web/js/scene_reference_geometry.js`), which
    the timeline draws and hit-tests with."""
    start = int(getattr(item, "start_frame", 0) or 0)
    end = int(getattr(item, "end_frame", -1))
    return start, max(start + 1, int(duration or 0)) if end < 0 else end


def _reference_overlapping_items(scene, lane_index, start_frame, end_frame, *, ignore=None):
    """Rows on the lane a requested range would overlap.

    A requested `-1` end runs to whatever end the scene will have, so it
    overlaps every later row on the lane, including one lying past the current
    end: a duration change leaves rows there, and a sentinel written beside one
    would overlap it as soon as the scene grew back. A STORED `-1` still
    resolves by `_reference_effective_bounds`.
    """
    duration = int(getattr(scene, "duration_frames", 0) or 0)
    resolved_end = math.inf if end_frame < 0 else end_frame
    if resolved_end <= start_frame:
        resolved_end = start_frame + 1
    for other in getattr(scene, "reference_items", []) or []:
        if other is ignore or int(getattr(other, "lane_index", 0) or 0) != lane_index:
            continue
        other_start, other_end = _reference_effective_bounds(duration, other)
        if _media_bounds_overlap(start_frame, resolved_end, other_start, other_end):
            yield other


def _require_no_reference_overlap(scene: Scene, lane_index: int, start_frame: int,
                                  end_frame: int, *, ignore: ReferenceItem | None = None) -> None:
    for other in _reference_overlapping_items(scene, lane_index, start_frame, end_frame, ignore=ignore):
        _mutation_error("Reference items cannot overlap on one lane", 409, "lane_collision")


def _reference_lane_recipe(scene: Scene, lane_index: int) -> ReferenceLaneRecipe:
    _lane_config(scene, "reference", lane_index)
    while len(scene.reference_lane_recipes) <= lane_index:
        scene.reference_lane_recipes.append(ReferenceLaneRecipe())
    return scene.reference_lane_recipes[lane_index]


def _scene_prompt_context_profile_key(project: TimelineProject, scene: Scene) -> str:
    selected = str(getattr(scene, "prompt_context_profile_id", "") or "").strip()
    if selected:
        return selected if "@" in selected else f"{selected}@1"
    template = prompt_channel_templates.resolve_channel_template(project.metadata)
    return str(template.get("default_context_profile") or "generic@1")


def _prompt_context_profile_usages(project: TimelineProject, profile_key: str) -> list[dict]:
    usages = []
    template = prompt_channel_templates.resolve_channel_template(project.metadata)
    if str(template.get("default_context_profile") or "") == profile_key:
        usages.append({"type": "channel_template", "name": template.get("name") or template.get("id")})
    for scene in project.scenes:
        if _scene_prompt_context_profile_key(project, scene) == profile_key:
            usages.append({"type": "scene", "scene_id": scene.scene_id,
                           "scene_name": scene.name})
        for lane_index, recipe in enumerate(scene.reference_lane_recipes or []):
            raw_recipe = recipe.recipe if isinstance(recipe, ReferenceLaneRecipe) else {}
            # A blank or unconfigured lane stores `{}`, so `.get("soft")` is
            # None rather than a dict. Treating that as a dict crashed every
            # caller with a 500 — deleting a custom format was unreachable in
            # any project holding one default Reference lane.
            soft = raw_recipe.get("soft") if isinstance(raw_recipe, dict) else None
            soft = soft if isinstance(soft, dict) else {}
            if profile_key in (soft.get("compatible_profiles") or []):
                usages.append({"type": "reference_recipe", "scene_id": scene.scene_id,
                               "lane_index": lane_index})
    return usages


def _profile_declaration_templates(project: TimelineProject, profile) -> tuple[list[dict], bool]:
    """Resolve every concrete channel contract claimed by authored compatibility.

    `compatible_templates` replaces the single `template_id` runtime claim, so
    validating only the convenient base template can persist a format that is
    invalid the moment a declared compatible template selects it.  Custom
    templates are project-owned; only the active materialized custom template
    can be resolved here.  The boolean reports any declared id that has no
    concrete contract and therefore cannot be safely accepted for new data.
    """
    active = prompt_channel_templates.resolve_channel_template(project.metadata)
    active_id = str(active.get("id") or "")
    profile_key = prompt_context.profile_key(profile)
    profile_id = str((profile or {}).get("profile_id") or "")
    declared = (profile or {}).get("compatible_templates")
    if isinstance(declared, list) and declared:
        claimed_ids = [str(value) for value in declared]
    else:
        claimed_ids = [str((profile or {}).get("template_id") or "")]

    templates = []
    seen = set()
    unresolved = False
    for template_id in claimed_ids:
        resolved = None
        if template_id == prompt_context.UNIVERSAL_PROFILE_TEMPLATE:
            # Universal custom formats are authored against their declared base
            # plus the active project template when it explicitly selects them.
            template_id = str((profile or {}).get("template_id") or "")
        if template_id == active_id:
            resolved = active
        elif template_id in prompt_channel_templates.PROMPT_CHANNEL_TEMPLATE_PRESETS:
            resolved = prompt_channel_templates.get_channel_template(template_id)
        if not isinstance(resolved, dict):
            unresolved = True
            continue
        resolved_id = str(resolved.get("id") or "")
        if resolved_id not in seen:
            seen.add(resolved_id)
            templates.append(resolved)

    active_declares_profile = str(active.get("default_context_profile") or "") in {
        profile_key, profile_id,
    }
    if active_declares_profile and active_id not in seen:
        templates.append(active)
    return templates, unresolved


def _normalize_prompt_context_profile_update(project: TimelineProject, raw_profiles) -> list[dict]:
    if not isinstance(raw_profiles, list):
        _mutation_error("prompt_context_profiles must be a list", 400,
                        "invalid_prompt_context_profiles")
    existing = {
        f"{value.get('profile_id')}@{value.get('version', '1')}":
            prompt_context.normalize_profile(value)
        for value in project.prompt_context_profiles or []
        if isinstance(value, dict)
    }
    normalized_profiles = []
    seen_profiles = set()
    try:
        for raw_profile in raw_profiles:
            value = prompt_context.normalize_profile(raw_profile)
            key = f"{value['profile_id']}@{value['version']}"
            unchanged = (key in existing
                         and prompt_context.content_hash(existing[key])
                         == prompt_context.content_hash(value))
            if not unchanged:
                bound_templates, unresolved = _profile_declaration_templates(
                    project, value)
                if unresolved or not bound_templates:
                    raise ValueError("incomplete_capability_declaration")
                for bound_template in bound_templates:
                    declaration_errors = prompt_context.profile_declaration_errors(
                        value, template=bound_template)
                    if declaration_errors:
                        raise ValueError(declaration_errors[0]["code"])
            if key in prompt_context.BUILTIN_PROFILES or key in seen_profiles:
                raise ValueError("duplicate_or_builtin_profile")
            seen_profiles.add(key)
            normalized_profiles.append(value)
    except ValueError as exc:
        _mutation_error(f"Invalid prompt context profile: {exc}", 400,
                        "invalid_prompt_context_profile")

    proposed = {
        f"{value['profile_id']}@{value['version']}": value
        for value in normalized_profiles
    }
    for key in existing.keys() & proposed.keys():
        if prompt_context.content_hash(existing[key]) != prompt_context.content_hash(proposed[key]):
            _mutation_error(
                f"Prompt format {key} is immutable; save the edit under a new version.",
                409, "immutable_prompt_context_profile")
    for key in existing.keys() - proposed.keys():
        usages = _prompt_context_profile_usages(project, key)
        if usages:
            exc = ProjectMutationRequestError(
                f"Prompt format {key} is still in use", 409,
                "prompt_context_profile_in_use")
            exc.usages = usages
            raise exc
    return normalized_profiles


def _normalize_prompt_context_profile_create(project: TimelineProject, raw_create) -> dict:
    """Append one immutable custom profile from separated identity/definition.

    The server owns normalization and the content hash.  Keeping identity out of
    the editable definition prevents a fork seed (or forged browser payload)
    from smuggling built-in/runtime fields into durable project state.
    """
    if not isinstance(raw_create, dict):
        _mutation_error("create_prompt_context_profile must be an object", 400,
                        "invalid_prompt_context_profile")
    allowed = {"profile_id", "version", "name", "definition"}
    unknown = set(raw_create).difference(allowed)
    if unknown:
        _mutation_error(
            f"Unsupported prompt format identity fields: {', '.join(sorted(unknown))}",
            400, "invalid_prompt_context_profile")
    definition = raw_create.get("definition")
    if not isinstance(definition, dict):
        _mutation_error("Prompt format definition must be an object", 400,
                        "invalid_prompt_context_profile")
    reserved = set(definition).intersection(
        prompt_context.PROFILE_RESERVED_DEFINITION_FIELDS)
    if reserved:
        _mutation_error(
            f"Reserved prompt format definition fields: {', '.join(sorted(reserved))}",
            400, "reserved_prompt_context_profile_field")
    unknown_definition = set(definition).difference(
        prompt_context.PROFILE_DEFINITION_FIELDS)
    if unknown_definition:
        _mutation_error(
            f"Unsupported prompt format definition fields: "
            f"{', '.join(sorted(unknown_definition))}",
            400, "invalid_prompt_context_profile")
    raw_profile = {
        "profile_id": str(raw_create.get("profile_id") or "").strip(),
        "version": str(raw_create.get("version") or "").strip(),
        "name": str(raw_create.get("name") or "").strip(),
        **copy.deepcopy(definition),
    }
    if not raw_profile["profile_id"] or not raw_profile["version"]:
        _mutation_error("Prompt format identity and version are required", 400,
                        "invalid_prompt_context_profile")
    try:
        value = prompt_context.normalize_profile(raw_profile)
        bound_templates, unresolved = _profile_declaration_templates(project, value)
        if unresolved or not bound_templates:
            raise ValueError("incomplete_capability_declaration")
        for bound_template in bound_templates:
            declaration_errors = prompt_context.profile_declaration_errors(
                value, template=bound_template)
            if declaration_errors:
                raise ValueError(declaration_errors[0]["code"])
    except ValueError as exc:
        _mutation_error(f"Invalid prompt context profile: {exc}", 400,
                        "invalid_prompt_context_profile")
    return value


def _create_prompt_context_profile(project: TimelineProject, raw_create) -> list[dict]:
    value = _normalize_prompt_context_profile_create(project, raw_create)
    key = prompt_context.profile_key(value)
    if key in prompt_context.BUILTIN_PROFILES or any(
            prompt_context.profile_key(candidate) == key
            for candidate in project.prompt_context_profiles
            if isinstance(candidate, dict)):
        _mutation_error("That prompt format version already exists", 409,
                        "immutable_prompt_context_profile")
    return [*project.prompt_context_profiles, value]


def _next_reference_start_after(scene: Scene, lane_index: int, start_frame: int) -> int:
    """First Reference item start strictly after `start_frame` on one lane, or -1.

    Exactly what both emitters compute to decide the new item's `end_frame`, so
    the guard compares like with like.
    """
    starts = sorted(
        int(getattr(item, "start_frame", 0) or 0)
        for item in getattr(scene, "reference_items", []) or []
        if int(getattr(item, "lane_index", 0) or 0) == lane_index
        and int(getattr(item, "start_frame", 0) or 0) > start_frame)
    return starts[0] if starts else -1


def _validate_reference_creation_identity(scene: Scene, lane_index: int,
                                          start_frame: int, expected) -> None:
    """Refuse a create whose extent was measured against a lane that has moved.

    `create_reference_item` is additive in name only: both emitters set
    `end_frame` to the start of the NEXT item on the lane, read out of the
    client's own copy of `scene.reference_items`. That is a prior row, and this
    guard is two-sided -- an earlier draft claimed the existing overlap check
    already owned one direction, and an audit disproved it:

      * An item DELETED, or moved LATER, leaves the extent too short. No
        overlap, no refusal -- the item is created smaller than the author drew
        it, silently.
      * An item moved EARLIER often overlaps, and `_require_no_reference_overlap`
        refuses that -- but not always. With `A[0,50)` and `B[300,400)` on the
        lane, a client drawing `[100,300)` while `B` moves to `[51,99)` produces
        no overlap at all. Only this guard refuses it.

    A lane with no later item reports -1, which is also the sentinel both
    emitters send for "runs to the end of the scene". The two cannot be
    confused: a stored `start_frame` is clamped to >= 0 by
    `_reference_item_bounds` and by `ReferenceItem.from_dict`, so -1 is never a
    real start.

    **Not covered:** a concurrent SCENE DURATION change. An item drawn to the -1
    sentinel then runs to whatever end the scene has when it is read, which is
    what -1 means. A duration change never rewrites a stored item, so there is
    no moved row here to compare against.
    """
    if not isinstance(expected, dict) or "next_start_frame" not in expected:
        _mutation_error(
            "create_reference_item requires the next item start it measured "
            "against, or -1 for none", 400, "missing_expected_identity")
    wanted = expected.get("next_start_frame")
    if isinstance(wanted, bool) or not isinstance(wanted, int):
        _mutation_error(
            "create_reference_item requires a numeric next item start",
            400, "missing_expected_identity")
    if wanted != _next_reference_start_after(scene, lane_index, start_frame):
        _mutation_error(
            "Another Reference item on this lane changed, so this one would not "
            "cover the range it was drawn for.", 409, "identity_mismatch")


def _apply_create_reference_item(project: TimelineProject, scene: Scene, fields: dict,
                                 expected=None, expected_lanes=None) -> ReferenceItem:
    if not isinstance(fields, dict):
        _mutation_error("create_reference_item requires fields", 400)
    lane_index = _mutation_int(fields.get("lane_index", 0), "lane_index", 0)
    if lane_index < 0 or lane_index >= _scene_lane_count(scene, "reference"):
        _mutation_error("Reference lane index is out of range", 404, "item_not_found")
    # The lane first, then what the author measured on it: a moved lane is not a
    # neighbour that changed.
    _require_lane_evidence(scene, expected_lanes, "lane_index", "reference", lane_index)
    _validate_reference_creation_identity(
        scene, lane_index,
        _mutation_int(fields.get("start_frame", 0), "start_frame", 0), expected)
    unknown = set(fields).difference(_REFERENCE_ITEM_FIELDS | {"reference_item_id"})
    if unknown:
        _mutation_error(f"Unsupported reference item fields: {', '.join(sorted(unknown))}", 400)
    _require_lane_unlocked(scene, "reference", lane_index)
    recipe = _reference_lane_recipe(scene, lane_index)
    start_frame, end_frame = _reference_item_bounds(scene, fields.get("start_frame", 0), fields.get("end_frame", -1))
    members = _canonical_reference_member_refs(
        project, fields.get("members"), recipe.media_kind, recipe.recipe,
        _scene_prompt_context_profile_key(project, scene))
    _require_no_reference_overlap(scene, lane_index, start_frame, end_frame)
    # Compared at APPEND time, for the reason `_add_link_group` states: the ids
    # the scene holds now are the ones the new row has to be distinct from, and
    # nothing earlier in this handler adds or removes a Reference item. The raw
    # value, NOT `str(...)`, so the type check inside survives the call.
    minted = _client_reference_item_id(
        fields.get("reference_item_id"),
        {str(getattr(existing, "reference_item_id", "") or "")
         for existing in scene.reference_items},
    )
    item = ReferenceItem(
        reference_item_id=minted or uuid.uuid4().hex,
        lane_index=lane_index,
        start_frame=start_frame,
        end_frame=end_frame,
        members=members,
        prompt_override=str(fields.get("prompt_override", "") or ""),
        strength=_mutation_float(fields.get("strength", 1.0), "strength", 1.0, minimum=0.0, maximum=1.0),
        sequence_frames=max(0, min(4096, _mutation_int(fields.get("sequence_frames", 0), "sequence_frames", 0))),
        muted=bool(fields.get("muted", False)),
    )
    scene.reference_items.append(item)
    return item


def _apply_update_reference_item(project: TimelineProject, scene: Scene, operation: dict) -> ReferenceItem:
    item = _find_reference_item(scene, str(operation.get("reference_item_id", "") or ""))
    fields = operation.get("fields")
    if not isinstance(fields, dict) or not fields:
        _mutation_error("update_reference_item requires fields", 400)
    unknown = set(fields).difference(_REFERENCE_ITEM_FIELDS)
    if unknown:
        _mutation_error(f"Unsupported reference item fields: {', '.join(sorted(unknown))}", 400)
    old_lane = int(item.lane_index)
    lane_index = _mutation_int(fields.get("lane_index", item.lane_index), "lane_index", item.lane_index)
    if lane_index < 0 or lane_index >= _scene_lane_count(scene, "reference"):
        _mutation_error("Reference lane index is out of range", 404, "item_not_found")
    if "lane_index" in fields:
        _require_lane_evidence(scene, operation.get("expected_lanes"), "lane_index",
                               "reference", lane_index)
    _reference_item_expected(item, operation.get("expected"), fields.keys())
    _require_lane_unlocked(scene, "reference", old_lane)
    if lane_index != old_lane:
        _require_lane_unlocked(scene, "reference", lane_index)
    start_frame, end_frame = _reference_item_update_bounds(scene, item, fields)
    # The stored members are re-judged only by a write that names them or moves
    # them onto another lane's recipe. A scalar edit keeps them as stored, so a
    # member whose asset went to Trash, or whose lane population narrowed, no
    # longer blocks a strength or mute edit (backlog step 1, #66).
    members = item.members
    if "members" in fields or lane_index != old_lane:
        recipe = _reference_lane_recipe(scene, lane_index)
        members = _canonical_reference_member_refs(
            project,
            fields.get("members", item.members),
            recipe.media_kind,
            recipe.recipe,
            _scene_prompt_context_profile_key(project, scene),
            item.members,
        )
    # An unchanged lane and range create no new overlap, so a scalar edit on
    # legacy rows already overlapping (two items squashed onto one frame) saves.
    if (lane_index, start_frame, end_frame) != (
            old_lane, int(item.start_frame), int(item.end_frame)):
        _require_no_reference_overlap(scene, lane_index, start_frame, end_frame, ignore=item)
    item.lane_index = lane_index
    item.start_frame = start_frame
    item.end_frame = end_frame
    item.members = members
    if "prompt_override" in fields:
        item.prompt_override = str(fields["prompt_override"] or "")
    if "strength" in fields:
        item.strength = _mutation_float(fields["strength"], "strength", minimum=0.0, maximum=1.0)
    if "sequence_frames" in fields:
        item.sequence_frames = max(0, min(4096, _mutation_int(fields["sequence_frames"], "sequence_frames")))
    if "muted" in fields:
        item.muted = bool(fields["muted"])
    return item


def _reference_item_resolved_end(scene: Scene, item: ReferenceItem) -> int:
    """The end frame a Reference bar is DRAWN to, sentinel resolved."""
    end_frame = int(getattr(item, "end_frame", -1))
    if end_frame >= 0:
        return end_frame
    return max(int(getattr(item, "start_frame", 0) or 0) + 1,
               int(getattr(scene, "duration_frames", 0) or 0))


def _reference_item_chip_bindings(scene: Scene, reference_item_id: str) -> int:
    """Enabled generic Reference chips bound to one staged item, scene-wide.

    Only a generic-profile chip binds `source.reference_item_id`; an
    unresolvable binding lands in compile ERRORS, which `prompt_bridge` and
    `editor_node` raise, so a split of a bound item refuses the render until
    the author rebinds.  The count is reported, never repaired: cloning the
    binding onto the right half — what `clone_for_split` does for prompt
    sections — would be unresolvable in exactly the windows the original
    resolves, because one lane yields one winner and one chip names one item.
    """
    item_id = str(reference_item_id or "")
    if not item_id:
        return 0
    collections = [getattr(scene, "global_attachments", []) or []]
    for section in getattr(scene, "prompt_sections", []) or []:
        collections.append(getattr(section, "attachments", []) or [])
    count = 0
    for attachments in collections:
        for attachment in attachments:
            if not isinstance(attachment, dict) or not attachment.get("enabled"):
                continue
            if str(attachment.get("kind") or "") != "reference":
                continue
            source = attachment.get("source")
            source = source if isinstance(source, dict) else {}
            if str(source.get("reference_item_id") or "") == item_id:
                count += 1
    return count


def _apply_split_reference_item(scene: Scene, operation: dict) -> dict:
    """Divide one staged Reference item in two, staging preserved verbatim.

    A dedicated op rather than a client-side shrink-plus-create: staged members
    carry `visual_intent`, `audio_intent` and `role` on top of their ids, and a
    create round-trip does not pass `legacy_members`, so it can refuse a
    stored-and-valid role that an update tolerates.  Copying the member dicts
    means a split can never quietly rewrite staging it was only meant to divide.
    """
    item = _find_reference_item(scene, str(operation.get("reference_item_id", "") or ""))
    lane_index = int(getattr(item, "lane_index", 0) or 0)
    _require_lane_unlocked(scene, "reference", lane_index)
    frame = _mutation_int(operation.get("frame"), "frame")

    expected = _require_expected(
        operation.get("expected"),
        {"reference_item_id", "start_frame", "end_frame", "resolved_end_frame"},
        "reference item split",
    )
    resolved_end = _reference_item_resolved_end(scene, item)
    # `resolved_end_frame` is in the guard because under `end_frame = -1` the
    # real bound comes from `scene.duration_frames`, which is not otherwise in
    # `expected`: a concurrent duration change would pass a start/end guard and
    # split a bar of a different extent than the razor drew.
    actual = {
        "reference_item_id": str(getattr(item, "reference_item_id", "") or ""),
        "start_frame": int(getattr(item, "start_frame", 0) or 0),
        "end_frame": int(getattr(item, "end_frame", -1)),
        "resolved_end_frame": resolved_end,
    }
    for key, value in actual.items():
        if not _expected_matches(value, expected.get(key)):
            _mutation_error("Reference item identity mismatch", 409, "identity_mismatch")

    start_frame = actual["start_frame"]
    if not (start_frame < frame < resolved_end):
        _mutation_error("Split frame must be within the Reference item range",
                        400, "invalid_range")

    right = ReferenceItem(
        reference_item_id=uuid.uuid4().hex,
        lane_index=lane_index,
        start_frame=frame,
        # The stored end, sentinel included: a block running to scene end keeps
        # following scene end on the half that should.
        end_frame=actual["end_frame"],
        members=copy.deepcopy(list(getattr(item, "members", []) or [])),
        prompt_override=str(getattr(item, "prompt_override", "") or ""),
        strength=float(getattr(item, "strength", 1.0)),
        sequence_frames=int(getattr(item, "sequence_frames", 0) or 0),
        muted=bool(getattr(item, "muted", False)),
    )
    while any(existing.reference_item_id == right.reference_item_id
              for existing in scene.reference_items):
        right.reference_item_id = uuid.uuid4().hex
    item.end_frame = frame

    # Both halves hold by construction; validating anyway means a later edit to
    # either side of this op cannot skip the lane invariant.
    _require_no_reference_overlap(scene, lane_index, item.start_frame, item.end_frame,
                                  ignore=item)
    _require_no_reference_overlap(scene, lane_index, right.start_frame, right.end_frame,
                                  ignore=item)
    scene.reference_items.append(right)
    return {
        "reference_item_id": item.reference_item_id,
        "right_reference_item_id": right.reference_item_id,
        "frame": frame,
        "bound_attachment_count": _reference_item_chip_bindings(
            scene, item.reference_item_id),
    }


def _apply_delete_reference_item(scene: Scene, operation: dict) -> ReferenceItem:
    item = _find_reference_item(scene, str(operation.get("reference_item_id", "") or ""))
    _require_lane_unlocked(scene, "reference", int(item.lane_index))
    _reference_item_expected(item, operation.get("expected"), set(item.to_dict()))
    scene.reference_items = [candidate for candidate in scene.reference_items if candidate is not item]
    return item


def _apply_swap_prompt_sections(scene: Scene, op: dict) -> tuple:
    """Atomically exchange two sections' ranges (threshold-swap commit).

    A swap cannot be two update ops: sections are index-keyed, the array
    re-sorts after every apply, and the overlap check would reject the
    intermediate state. The frontend sends the exact previewed final ranges
    for both sections (mirrors the clip-swap commit rule); only the final
    state is validated.
    """
    _require_lane_unlocked(scene, "prompt")
    index_a = _mutation_int(op.get("index_a"), "index_a")
    index_b = _mutation_int(op.get("index_b"), "index_b")
    if index_a == index_b:
        _mutation_error("swap_prompt_sections requires two distinct sections", 400)
    section_a = _find_prompt_section(scene, index_a)
    section_b = _find_prompt_section(scene, index_b)
    _validate_prompt_identity(section_a, op.get("expected_a"))
    _validate_prompt_identity(section_b, op.get("expected_b"))

    fields_a = op.get("fields_a") if isinstance(op.get("fields_a"), dict) else {}
    fields_b = op.get("fields_b") if isinstance(op.get("fields_b"), dict) else {}
    # Default (no explicit fields): exchange the two ranges verbatim.
    a_start = _mutation_int(fields_a.get("start_frame", section_b.start_frame), "start_frame")
    a_end = _mutation_int(fields_a.get("end_frame", section_b.end_frame), "end_frame")
    b_start = _mutation_int(fields_b.get("start_frame", section_a.start_frame), "start_frame")
    b_end = _mutation_int(fields_b.get("end_frame", section_a.end_frame), "end_frame")

    if a_start < b_end and a_end > b_start:
        _mutation_error("Prompt sections cannot overlap", 409, "prompt_overlap")
    _require_no_prompt_overlap(scene, a_start, a_end, ignore=[section_a, section_b])
    _require_no_prompt_overlap(scene, b_start, b_end, ignore=[section_a, section_b])

    section_a.start_frame, section_a.end_frame = a_start, a_end
    section_b.start_frame, section_b.end_frame = b_start, b_end
    scene.prompt_sections.sort(key=lambda s: s.start_frame)
    return section_a, section_b


# Take restoration: a create that asks to put a take back where it was placed.
# The browser resolves first and sends the identity and geometry it painted; the
# server recomputes both from the asset's own record and refuses on any
# difference rather than placing something the author did not see.
_TAKE_RESTORATION_REASONS = {
    "legacy": "This take was saved before Sonder recorded take placement",
    "unsupported_policy": "This take's placement was recorded by a newer Sonder",
    "missing_fps": "This take's placement frame rate is missing",
    "incomplete": "This take's placement record is incomplete",
    "not_take": "This asset is not a take",
    "empty": "This take has no frames in its placed range",
    "collapsed": "This take's range has no frames left at this scene's frame rate",
    "before_scene_start": "This take would start before the scene",
    "replaced": "This asset's media was replaced after the take was saved",
    "missing": "This asset's media file is missing",
    "trashed": "This asset is in the trash",
    "audio_short": "This audio is shorter than the take's placed range",
}
# The identity and geometry a restoring create must carry in `expected`. A
# change to any of them between the browser's read and this commit refuses.
TAKE_RESTORATION_EXPECTED_KEYS = (
    "asset_id", "provenance_revision", "path", "media_probe_signature",
    "frame_count", "duration_sec", "media_replaced_at", "scene_fps",
    "source_in_frame", "source_out_frame", "total_source_frames", "timeline_end_frame",
    "lane_baseline",
)


def _take_restoration_unavailable(reason: str):
    message = _TAKE_RESTORATION_REASONS.get(reason, "This take cannot be restored")
    _mutation_error(f"{message}. Drop it again to place it at the cursor.",
                    409, "take_restoration_unavailable", {"reason": reason})


def _validate_take_restoration_identity(project: TimelineProject, scene: Scene,
                                        asset: Asset, expected) -> None:
    """Compare the identity the browser resolved against, before any hydration."""
    if not isinstance(expected, dict):
        _mutation_error("A restoring create requires expected", 400, "missing_expected")
    missing = [key for key in TAKE_RESTORATION_EXPECTED_KEYS if key not in expected]
    if missing:
        _mutation_error(f"Restoring create is missing expected {', '.join(missing)}",
                        400, "missing_expected")
    actual = {
        "asset_id": asset.asset_id,
        "provenance_revision": _asset_summary_and_revision(asset)[1],
        "path": asset.path,
        "media_probe_signature": asset.media_probe_signature,
        "media_replaced_at": asset.media_replaced_at,
    }
    numeric = {
        "frame_count": getattr(asset, "frame_count", 0),
        "duration_sec": getattr(asset, "duration_sec", 0.0),
        "scene_fps": effective_scene_fps(project, scene),
    }
    stale = [key for key, value in actual.items() if str(expected.get(key) or "") != str(value or "")]
    for key, value in numeric.items():
        try:
            if float(expected.get(key)) != float(value or 0):
                stale.append(key)
        except (TypeError, ValueError, OverflowError):
            stale.append(key)
    if stale:
        _mutation_error("The take or scene changed since it was dropped; the timeline was refreshed.",
                        409, "take_restoration_stale", {"fields": stale})


def _resolve_take_restoration(project: TimelineProject, scene: Scene, asset: Asset,
                              cursor_frame: int) -> tuple[dict, dict]:
    """``(source, geometry)`` for a take restored into ``scene``, or refuse."""
    if _asset_is_trashed(asset):
        _take_restoration_unavailable("trashed")
    if asset.media_replaced_at:
        _take_restoration_unavailable("replaced")
    if _asset_missing(project, asset):
        _take_restoration_unavailable("missing")
    source = take_restoration_source(asset.generation_params, asset.asset_type)
    if source["status"] != "supported":
        _take_restoration_unavailable(source.get("reason") or source["status"])
    encoded = (_valid_source_frame_count(asset) if asset.asset_type == "video"
               else source["encoded_frame_count"])
    if encoded <= 0:
        _take_restoration_unavailable("incomplete")
    fps = effective_scene_fps(project, scene)
    geometry = restore_take_geometry(
        source, encoded, same_scene=source["scene_id"] == scene.scene_id,
        destination_fps=fps, cursor_frame=cursor_frame)
    if "reason" in geometry:
        _take_restoration_unavailable(geometry["reason"])
    if asset.asset_type == "audio" and not _take_audio_covers(asset, geometry, fps):
        _take_restoration_unavailable("audio_short")
    return source, geometry


def _validate_take_restoration_lanes(scene: Scene, expected: dict, batch_start: dict | None,
                                     targets: list[tuple[str, int]]) -> None:
    """The lanes the drop was authored against, as this batch found them.

    Lane indices in a drop are positional. The browser authors them before it
    reads the take's record, and that read can advance the shared version
    without the scene being adopted, so the server compares what the drop saw:
    each family's lane count before this batch added any, and the settings of a
    target lane that already existed. Any difference refuses as stale. The
    geometry the drop restores was measured on that layout, which is what the
    count and settings protect; WHICH lane the drop targets is the lane evidence
    its resolver compares (`expected_lanes`, one authority since write pipeline
    Phase 4).
    """
    baseline = expected.get("lane_baseline")
    if not isinstance(baseline, dict):
        _mutation_error("A restoring create requires expected lane_baseline", 400, "missing_expected")
    start = batch_start or {}
    stale = []
    for lane_type, lane_index in targets:
        count = int(start.get(f"{lane_type}_lane_count", _scene_lane_count(scene, lane_type)))
        if baseline.get(f"{lane_type}_lane_count") != count:
            stale.append(f"{lane_type}_lane_count")
            continue
        if lane_index < count:
            wanted = baseline.get(f"{lane_type}_lane_config")
            # No config on record is a default lane, as `_lane_config` pads it.
            wanted = wanted if isinstance(wanted, dict) else {}
            actual = _lane_config(scene, lane_type, lane_index)
            if _normalized_lane_config(wanted) != _normalized_lane_config(actual):
                stale.append(f"{lane_type}_lane_config")
    if stale:
        _mutation_error("The timeline's lanes changed since the take was dropped; the timeline was refreshed.",
                        409, "take_restoration_stale", {"fields": stale})


def _validate_take_restoration_geometry(expected: dict, fields: dict, geometry: dict) -> None:
    stale = [key for key in ("source_in_frame", "source_out_frame", "total_source_frames",
                             "timeline_end_frame")
             if _mutation_int(expected.get(key), key) != geometry[key]]
    if _mutation_int(fields.get("timeline_start_frame", 0), "timeline_start_frame") != geometry["timeline_start_frame"]:
        stale.append("timeline_start_frame")
    if stale:
        _mutation_error("The take or scene changed since it was dropped; the timeline was refreshed.",
                        409, "take_restoration_stale", {"fields": stale})


def _take_audio_covers(audio: Asset, geometry: dict, fps: float) -> bool:
    """Whether audio reaches the restored source end, within one frame of rounding."""
    return media_timeline_frames(audio, fps) >= geometry["source_out_frame"] - 1


def _original_take_audio(project: TimelineProject, video: Asset, source: dict,
                         geometry: dict, fps: float) -> Asset | None:
    """The take's own prepared audio, verified through ``source_video_asset_id``.

    Candidates are narrowed without hydration, and only the record decides; a
    name or a shared selection never does. The names the producers give a take's
    audio come first -- Save Video's ``{video stem}_audio.wav``, export's
    ``{asset_id}_audio.wav`` -- then other audio of the same inline scene and
    selection, newest first, since retaking one selection is the usual workflow.
    Unusable candidates are dropped before the cap, so old takes cannot fill it.
    """
    inline = video.inline_generation_params
    key = _asset_storage_key(project, video, purpose="take audio lookup")
    stem = os.path.splitext(os.path.basename(str(video.path or "").replace("\\", "/")))[0]
    names = {name for name in (f"{stem}_audio.wav" if stem else "", f"{key}_audio.wav" if key else "") if name}

    def usable(candidate):
        return (candidate.asset_type == "audio" and not _asset_is_trashed(candidate)
                and not candidate.media_replaced_at)

    def same_selection(candidate):
        params = candidate.inline_generation_params
        return bool(inline.get("scene_id") and inline.get("selection_start") is not None
                    and params.get("scene_id") == inline["scene_id"]
                    and params.get("selection_start") == inline["selection_start"])

    newest_first = [candidate for candidate in reversed(project.assets) if usable(candidate)]
    named = [candidate for candidate in newest_first
             if os.path.basename(str(candidate.path or "").replace("\\", "/")) in names]
    # By identity: dataclass equality would compare (and so hydrate) every candidate.
    named_ids = {id(candidate) for candidate in named}
    candidates = named + [candidate for candidate in newest_first
                          if id(candidate) not in named_ids and same_selection(candidate)]
    for candidate in candidates[:16]:
        if _asset_missing(project, candidate):
            continue
        params = candidate.generation_params
        if params.get("source_video_asset_id") != video.asset_id:
            continue
        audio_source = take_restoration_source(params, "audio")
        if (audio_source["status"] != "supported"
                or audio_source["scene_id"] != source["scene_id"]
                or audio_source["encoded_frame_count"] != _valid_source_frame_count(video)
                or not _take_audio_covers(candidate, geometry, fps)):
            continue
        return candidate
    return None


def _restored_take_audio(project: TimelineProject, video: Asset, source: dict,
                         geometry: dict, fps: float) -> tuple[Asset | None, str]:
    """``(audio asset, "original" | "extracted")``, or ``(None, "failed")``.

    An extracted candidate is added to the project only when it is returned. One
    extracted but unusable here is never added, and the derived-media cleanup removes
    its file. Only "no audio" fails quietly; a refusal or a publish error propagates.
    """
    original = _original_take_audio(project, video, source, geometry, fps)
    if original is not None:
        return original, "original"
    if video.asset_type == "video" and video.has_audio:
        derived = _prepare_video_audio_asset(project, video, fps)
        if (derived.kind in {"reused", "extracted"}
                and media_timeline_frames(derived.asset, fps) > geometry["source_in_frame"]):
            _add_derived_audio(project, derived)
            return derived.asset, "extracted"
    return None, "failed"


def _restored_audio_track(audio: Asset, geometry: dict, lane_index: int) -> AudioTrack:
    return AudioTrack(
        source_path=audio.path,
        timeline_start_frame=geometry["timeline_start_frame"],
        timeline_end_frame=geometry["timeline_end_frame"],
        source_in_frame=geometry["source_in_frame"],
        total_source_frames=geometry["total_source_frames"],
        source_origin_frame=0,
        lane_index=lane_index,
    )


def _remove_batch_created_audio_lane(scene: Scene, lane_index: int, batch_start: dict | None) -> bool:
    """Drop the audio lane this batch added for audio that never landed.

    Only that exact lane: the last one, empty, at or past the count the batch
    started from. Configs at and past it return to their batch-start state.
    """
    if not batch_start:
        return False
    start_count = int(batch_start.get("audio_lane_count", 0) or 0)
    count = _scene_lane_count(scene, "audio")
    if (lane_index != count - 1 or lane_index < start_count or count <= 1
            or registry_lane_items(scene, "audio", lane_index)):
        return False
    scene.audio_lane_count = lane_index
    configs = scene.audio_lane_configs
    del configs[lane_index:]
    configs.extend(copy.deepcopy(batch_start.get("audio_lane_configs", [])[lane_index:]))
    return True


def _clip_dual_drop_uses_media_io(asset: Asset, role: str, fields: dict) -> bool:
    """Return whether a valid clip create can attempt embedded-audio extraction."""
    return (
        role == "render"
        and bool(fields.get("dual_drop"))
        and asset.asset_type == "video"
        and asset.has_audio
    )


def _apply_create_clip(
        project: TimelineProject, scene: Scene, fields: dict, expected=None,
        batch_start: dict | None = None, expected_lanes=None,
) -> tuple[ClipReference, AudioTrack | None, Asset | None, dict | None]:
    if not isinstance(fields, dict):
        _mutation_error("create_clip requires fields", 400)

    asset_id = fields.get("asset_id", "")
    asset = project.get_asset(asset_id)
    if not asset:
        _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")

    role = fields.get("role", "render")
    if role not in {"render", "motion_driver"}:
        _mutation_error(f"Invalid clip role: {role}", 400, "invalid_clip_role")
    if role == "motion_driver" and asset.asset_type != "video":
        _mutation_error("Driver clips require video assets", 400, "invalid_clip_role")

    start_frame = _mutation_int(fields.get("timeline_start_frame", 0), "timeline_start_frame")
    if fields.get("restore_take") is True:
        if role != "render" or asset.asset_type != "video":
            _mutation_error("Only a video take on a video lane can be restored", 400,
                            "invalid_take_restoration")
        # The lanes first (`_require_lane_evidence`): a moved lane is not a take
        # or geometry refusal.
        _require_restored_clip_lanes(scene, fields, expected_lanes)
        _validate_take_restoration_identity(project, scene, asset, expected)
        restoration = _resolve_take_restoration(project, scene, asset, start_frame)
        _validate_take_restoration_geometry(expected, fields, restoration[1])
        client_ids = _create_clip_client_ids(
            project, scene, fields, makes_audio=bool(fields.get("dual_drop")))
        return _apply_restored_clip(project, scene, asset, fields, restoration, batch_start, expected,
                                    expected_lanes, client_ids)
    native_frame_count = _valid_source_frame_count(asset)
    frame_count = media_timeline_frames(asset, effective_scene_fps(project, scene))
    if (asset.asset_type == "video" and native_frame_count <= 0
            and not _finite_positive_number(getattr(asset, "duration_sec", 0.0))):
        _mutation_error(
            "Video asset has invalid duration metadata. Refresh assets or re-import the file.",
            400, "invalid_media_duration")
    frame_count = frame_count or 1
    track_index = _mutation_int(fields.get("track_index", 0), "track_index")
    audio_lane_idx = _mutation_int(fields.get("audio_lane_index", 0), "audio_lane_index")
    lane_type = "motion_driver" if role == "motion_driver" else "video"
    if track_index < 0 or track_index >= _scene_lane_count(scene, lane_type):
        _mutation_error(
            f"{lane_type.replace('_', ' ').title()} lane index is out of range",
            404, "item_not_found")
    _require_lane_evidence(scene, expected_lanes, "track_index", lane_type, track_index)

    dual_drop = _clip_dual_drop_uses_media_io(asset, role, fields)
    # The table keys the audio lane's evidence on `dual_drop` alone, so it is
    # compared whenever the request names that lane, extraction or not.
    if fields.get("dual_drop"):
        if audio_lane_idx < 0 or audio_lane_idx >= _scene_lane_count(scene, "audio"):
            _mutation_error("Audio lane index is out of range", 404, "item_not_found")
        _require_lane_evidence(scene, expected_lanes, "audio_lane_index", "audio", audio_lane_idx)

    clip_fit_mode = str(fields.get("fit_mode", DEFAULT_FIT_MODE)
                        or DEFAULT_FIT_MODE).strip().lower()
    if clip_fit_mode not in FIT_MODES:
        _mutation_error(f"Invalid fit_mode: {clip_fit_mode}", 400, "invalid_fit_mode")
    clip_crop_position = str(fields.get("crop_position", DEFAULT_CROP_POSITION)
                             or DEFAULT_CROP_POSITION).strip().lower()
    if clip_crop_position not in CROP_POSITIONS:
        _mutation_error(f"Invalid crop_position: {clip_crop_position}", 400,
                        "invalid_crop_position")

    _require_lane_unlocked(scene, lane_type, track_index)
    if dual_drop:
        _require_lane_unlocked(scene, "audio", audio_lane_idx)
    clip_id, track_id, group_id = _create_clip_client_ids(
        project, scene, fields, makes_audio=dual_drop)

    clip = ClipReference(
        source_path=asset.path,
        timeline_start_frame=start_frame,
        timeline_end_frame=start_frame + frame_count,
        source_in_frame=0,
        source_out_frame=frame_count,
        total_source_frames=frame_count,
        track_index=track_index,
        role=role,
        strength=_mutation_float(fields.get("strength", 1.0), "strength", 1.0),
        muted=bool(fields.get("muted", False)),
        fit_mode=clip_fit_mode,
        crop_position=clip_crop_position,
    )
    if clip_id:
        clip.clip_id = clip_id
    scene.clips.append(clip)
    try:
        _validate_single_driver_per_lane(scene)
    except ProjectMutationRequestError:
        scene.clips = [existing for existing in scene.clips if existing is not clip]
        raise

    audio_track = None
    audio_asset = None
    info = None
    if fields.get("dual_drop"):
        # Audio that cannot be placed is not a refusal: the video is still a valid
        # drop. It places the video only, commits no derived asset, removes the
        # audio lane this batch added for it, and says so (`audio_dropped`). Only
        # "no audio" and a duration with no whole frame land here; a refusal or a
        # publish error from the extraction propagates.
        reason = "no_audio"
        if dual_drop:
            derived = _prepare_video_audio_asset(project, asset, effective_scene_fps(project, scene))
            if derived.kind in {"reused", "extracted"}:
                _add_derived_audio(project, derived)
                audio_asset = derived.asset
                audio_track = AudioTrack(
                    source_path=audio_asset.path,
                    timeline_start_frame=start_frame,
                    timeline_end_frame=start_frame + frame_count,
                    total_source_frames=frame_count,
                    lane_index=audio_lane_idx,
                )
                if track_id:
                    audio_track.track_id = track_id
                scene.audio_tracks.append(audio_track)
            elif derived.kind == "invalid_duration":
                reason = "invalid_duration"
        if audio_track is None:
            info = {"audio_dropped": {
                "reason": reason,
                "removed_audio_lane": _remove_batch_created_audio_lane(
                    scene, audio_lane_idx, batch_start),
            }}
        elif fields.get("linked") is not False and fields.get("link_video_audio", True):
            _add_link_group(scene, [
                {"type": "clip", "id": clip.clip_id},
                {"type": "audio", "id": audio_track.track_id},
            ], group_id or None)

    return clip, audio_track, audio_asset, info


def _require_restored_clip_lanes(scene: Scene, fields: dict, expected_lanes) -> tuple[int, int, bool]:
    """Range and lane evidence for a take-restoring `create_clip`: the video lane, and
    the audio lane whenever the request is a dual drop. Returns the lane indices and
    whether audio is attempted."""
    track_index = _mutation_int(fields.get("track_index", 0), "track_index")
    audio_lane_idx = _mutation_int(fields.get("audio_lane_index", 0), "audio_lane_index")
    if track_index < 0 or track_index >= _scene_lane_count(scene, "video"):
        _mutation_error("Video lane index is out of range", 404, "item_not_found")
    _require_lane_evidence(scene, expected_lanes, "track_index", "video", track_index)
    # The request decides whether audio is attempted: the take's own audio needs
    # no embedded stream, and a batch that added a lane for audio must remove it
    # when none lands. Only extraction depends on `has_audio`.
    dual_drop = bool(fields.get("dual_drop"))
    if dual_drop and (audio_lane_idx < 0 or audio_lane_idx >= _scene_lane_count(scene, "audio")):
        _mutation_error("Audio lane index is out of range", 404, "item_not_found")
    if dual_drop:
        _require_lane_evidence(scene, expected_lanes, "audio_lane_index", "audio", audio_lane_idx)
    return track_index, audio_lane_idx, dual_drop


def _apply_restored_clip(project: TimelineProject, scene: Scene, asset: Asset, fields: dict,
                         restoration: tuple[dict, dict], batch_start: dict | None, expected: dict,
                         expected_lanes=None, client_ids: tuple[str, str, str] | None = None,
                         ) -> tuple[ClipReference, AudioTrack | None, Asset | None, dict]:
    """Place a video take at its restored geometry, with its audio when dual.

    Audio prefers the take's own verified audio, else this video's embedded audio
    under the same trim. When neither lands the video still does, with a warning
    in the response, and an audio lane this batch added for it is removed again.
    """
    source, geometry = restoration
    # Checked again here (cheap, read-only) so a direct caller is guarded too.
    track_index, audio_lane_idx, dual_drop = _require_restored_clip_lanes(
        scene, fields, expected_lanes)
    clip_id, track_id, group_id = client_ids if client_ids is not None else (
        _create_clip_client_ids(project, scene, fields, makes_audio=dual_drop))
    fit_mode = str(fields.get("fit_mode", DEFAULT_FIT_MODE) or DEFAULT_FIT_MODE).strip().lower()
    if fit_mode not in FIT_MODES:
        _mutation_error(f"Invalid fit_mode: {fit_mode}", 400, "invalid_fit_mode")
    crop_position = str(fields.get("crop_position", DEFAULT_CROP_POSITION)
                        or DEFAULT_CROP_POSITION).strip().lower()
    if crop_position not in CROP_POSITIONS:
        _mutation_error(f"Invalid crop_position: {crop_position}", 400, "invalid_crop_position")
    _validate_take_restoration_lanes(
        scene, expected, batch_start,
        [("video", track_index)] + ([("audio", audio_lane_idx)] if dual_drop else []))
    _require_lane_unlocked(scene, "video", track_index)
    if dual_drop:
        _require_lane_unlocked(scene, "audio", audio_lane_idx)

    start, end = geometry["timeline_start_frame"], geometry["timeline_end_frame"]
    clip = ClipReference(
        source_path=asset.path,
        timeline_start_frame=start,
        timeline_end_frame=end,
        source_in_frame=geometry["source_in_frame"],
        source_out_frame=geometry["source_out_frame"],
        total_source_frames=geometry["total_source_frames"],
        source_origin_frame=0,
        track_index=track_index,
        role="render",
        muted=bool(fields.get("muted", False)),
        fit_mode=fit_mode,
        crop_position=crop_position,
    )
    if clip_id:
        clip.clip_id = clip_id
    # Checked before any media work: an occupied range refuses the whole create.
    targets = [(clip, start, end, "video", track_index)]
    if dual_drop:
        targets.append((_restored_audio_track(asset, geometry, audio_lane_idx),
                        start, end, "audio", audio_lane_idx))
    _require_media_target_bounds_fit(scene, targets)
    scene.clips.append(clip)

    audio_track = None
    audio_asset = None
    info = {"same_scene": source["scene_id"] == scene.scene_id, "audio_source": "none",
            "warnings": []}
    if dual_drop:
        audio_asset, info["audio_source"] = _restored_take_audio(
            project, asset, source, geometry, effective_scene_fps(project, scene))
        if audio_asset is not None:
            audio_track = _restored_audio_track(audio_asset, geometry, audio_lane_idx)
            if track_id:
                audio_track.track_id = track_id
            scene.audio_tracks.append(audio_track)
            if fields.get("linked") is not False and fields.get("link_video_audio", True):
                _add_link_group(scene, [
                    {"type": "clip", "id": clip.clip_id},
                    {"type": "audio", "id": audio_track.track_id},
                ], group_id or None)
        else:
            info["warnings"].append("Placed the take's video, but its audio could not be restored.")
            info["removed_audio_lane"] = _remove_batch_created_audio_lane(
                scene, audio_lane_idx, batch_start)
    return clip, audio_track, audio_asset, info


def _apply_create_audio_track(
        project: TimelineProject, scene: Scene, fields: dict, expected=None,
        batch_start: dict | None = None, expected_lanes=None,
) -> tuple[AudioTrack, Asset | None, dict | None]:
    if not isinstance(fields, dict):
        _mutation_error("create_audio_track requires fields", 400)

    asset_id = fields.get("asset_id", "")
    asset = project.get_asset(asset_id)
    if not asset:
        _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")

    lane_index = _mutation_int(fields.get("lane_index", 0), "lane_index")
    if lane_index < 0 or lane_index >= _scene_lane_count(scene, "audio"):
        _mutation_error("Audio lane index is out of range", 404, "item_not_found")
    _require_lane_evidence(scene, expected_lanes, "lane_index", "audio", lane_index)
    _require_lane_unlocked(scene, "audio", lane_index)
    # Before the restore branch and any extraction: a refused id writes nothing.
    track_id = _client_id(fields.get("track_id"), _taken_media_row_ids(project, scene),
                          "Audio track")

    if fields.get("restore_take") is True:
        if asset.asset_type not in {"video", "audio"}:
            _mutation_error("Only a take can be restored", 400, "invalid_take_restoration")
        start_frame = _mutation_int(fields.get("timeline_start_frame", 0), "timeline_start_frame")
        _validate_take_restoration_identity(project, scene, asset, expected)
        source, geometry = _resolve_take_restoration(project, scene, asset, start_frame)
        _validate_take_restoration_geometry(expected, fields, geometry)
        _validate_take_restoration_lanes(scene, expected, batch_start, [("audio", lane_index)])
        probe = _restored_audio_track(asset, geometry, lane_index)
        _require_media_target_bounds_fit(scene, [(probe, geometry["timeline_start_frame"],
                                                  geometry["timeline_end_frame"], "audio", lane_index)])
        if asset.asset_type == "audio":
            audio, audio_source = asset, "original"
        else:
            audio, audio_source = _restored_take_audio(
                project, asset, source, geometry, effective_scene_fps(project, scene))
            if audio is None:
                _mutation_error("This take has no audio that can be restored", 409,
                                "take_audio_unavailable", {"reason": "no_audio"})
        track = _restored_audio_track(audio, geometry, lane_index)
        if track_id:
            track.track_id = track_id
        scene.audio_tracks.append(track)
        info = {"same_scene": source["scene_id"] == scene.scene_id,
                "audio_source": audio_source, "warnings": []}
        return track, (audio if audio is not asset else None), info

    derived_audio_asset = None
    derived = None
    if asset.asset_type == "video":
        if not asset.has_audio:
            _mutation_error("Video has no embedded audio", 400, "no_embedded_audio")
        # A definite refusal when nothing could be extracted (422, not a 500 the
        # client reads as an unknown outcome). A sub-frame extraction is refused
        # below as `invalid_media_duration`; the derived-media cleanup removes its
        # file. A refusal or a publish error from the extraction propagates.
        derived = _prepare_video_audio_asset(project, asset, effective_scene_fps(project, scene))
        if derived.kind == "no_audio":
            _mutation_error("Failed to extract audio from video", 422,
                            "audio_extraction_failed")
        derived_audio_asset = derived.asset
        asset = derived_audio_asset

    start_frame = _mutation_int(fields.get("timeline_start_frame", 0), "timeline_start_frame")
    duration_frames = _valid_audio_duration_frames(
        asset, effective_scene_fps(project, scene))
    if asset.asset_type != "audio" or duration_frames <= 0:
        _mutation_error(
            "Audio asset has invalid duration metadata. Refresh assets or re-import the file.",
            400, "invalid_media_duration")
    track = AudioTrack(
        source_path=asset.path,
        timeline_start_frame=start_frame,
        timeline_end_frame=start_frame + duration_frames,
        total_source_frames=duration_frames,
        lane_index=lane_index,
    )
    if track_id:
        track.track_id = track_id
    scene.audio_tracks.append(track)
    if derived is not None:
        _add_derived_audio(project, derived)
    return track, derived_audio_asset, None


def _media_io_operation_count(project: TimelineProject, operations: list) -> int:
    """Count operations that can invoke ffmpeg while one batch worker is held."""
    count = 0
    for operation in operations:
        if not isinstance(operation, dict):
            continue
        op_type = str(operation.get("type") or "")
        fields = operation.get("fields") if isinstance(
            operation.get("fields"), dict) else {}
        asset = project.get_asset(fields.get("asset_id", ""))
        if (op_type == "create_audio_track" and asset is not None
                and asset.asset_type == "video" and asset.has_audio):
            count += 1
        elif (op_type == "create_clip" and asset is not None
              and _clip_dual_drop_uses_media_io(
                  asset, fields.get("role", "render"), fields)):
            count += 1
    return count


def _apply_scene_mutation_operation(project: TimelineProject, scene: Scene, op: dict, *,
                                    batch_start: dict | None = None) -> dict:
    """Apply one scene operation; this branch owns validation and mutation.

    Scene Mutation Authoring: review operation, gesture and Scene-field duties
    below when extending this dispatcher. The canonical list and these markers
    are pinned by tests/test_mutation_authoring_contract.py. The external
    architecture.md#scene-mutation-authoring map is an unratcheted projection.

    1. Register the operation's rebase, guard, addressing, collapse and media
       budget decisions. A new branch alone leaves silent defaults elsewhere;
       the named enforcing tests live beside the canonical obligation list.
    2. Validate at the resolver that returns the row to mutate. Comparing one
       lookup then mutating another is not a guard. Registration tests check
       declared guard coverage, not all runtime row-resolution behavior.
    3. Review _SCENE_ONLY_MUTATIONS against every project-level side effect.
       Incorrect membership can skip a necessary save; no-op-write tests probe
       listed members, but do not decide whether a new operation belongs.
       Review change_certificates.CERTIFIED_OPERATIONS the same way: a member
       that writes outside its scene certifies a read as unaffected when it is
       not. tests/test_change_certificates.py probes listed members only.
    4. Keep batch persistence, CAS, version headers and canonical responses in
       the existing route pipeline. Media extraction consumes the batch budget;
       a client-only change that batches two extracting creates can exceed it.
    5. History merges fields, not inverse operations. Classify new Scene fields
       through test_scene_history_merge.py; a new dispatch branch is not a new
       field and cannot substitute for that review.

    Reference Library, prompt project writes and queue writes are separate
    surfaces; this dispatcher is not their registration authority.

    @mutation-obligation operation.dispatch -- _apply_scene_mutation_operation
    @mutation-obligation operation.model-helper -- routes.py model helpers
    @mutation-obligation operation.media-budget -- _media_io_operation_count
    @mutation-obligation operation.history-rebase -- _rebaseSceneMutationIntentForHistory
    @mutation-obligation operation.guard -- GUARD_CONTRACTS
    @mutation-obligation operation.addressing -- SCENE_MUTATION_ADDRESSING
    @mutation-obligation operation.collapse -- SCENE_MUTATION_COALESCING
    @mutation-obligation operation.scene-only -- _SCENE_ONLY_MUTATIONS (listed operations only)
    @mutation-obligation operation.certification -- CERTIFIED_OPERATIONS (listed operations only)
    @mutation-obligation gesture.wrapper -- _withMutationGesture
    @mutation-obligation gesture.guard-emission -- operation literal expected*
    @mutation-obligation gesture.coalescing -- key / coalesce / merge
    @mutation-obligation gesture.undo -- _pushUndo and its microtask claim
    @mutation-obligation gesture.optimistic-apply -- _applyLocal* / _renderSceneAfterLocalMutation
    @mutation-obligation gesture.surface -- user surface / shortcut overlay
    @mutation-obligation field.history-write-set -- MERGED_WRITE_FIELDS and Scene field classification
    """
    if not isinstance(op, dict):
        _mutation_error("Mutation operation must be an object", 400)
    op_type = str(op.get("type", ""))
    _require_operation_evidence(op)
    if "expected_prompt_template" in op:
        current_template = prompt_channel_templates.project_template_value(
            prompt_channel_templates.resolve_channel_template(project.metadata))
        if prompt_context.content_hash(current_template) != prompt_context.content_hash(op["expected_prompt_template"]):
            _mutation_error("Prompt channels changed. Keep the draft and review the new template.",
                            409, "prompt_template_conflict")
    if op_type == "update_scene_fields":
        operation_fields = op.get("fields", {})
        # An absolute lane count names no lane it saw; lanes are added by
        # `set_lane_count`, which carries its prior count. No emitter sends one.
        if isinstance(operation_fields, dict) and any(
                descriptor.count_attr in operation_fields
                for descriptor in VARIABLE_LANE_DESCRIPTORS):
            _mutation_error("Lane counts change through set_lane_count. "
                            + _EVIDENCE_REQUIRED_MESSAGE, 400, "evidence_required")
        if (isinstance(operation_fields, dict)
                and _DIRECT_GLOBAL_PROMPT_FIELDS & operation_fields.keys()):
            _require_lane_unlocked(scene, "prompt_global")
        _require_prompt_mutation_contract(
            op.get("fields", {}), op.get("expected"), global_scope=True)
        _validate_global_prompt_expectations(scene, op.get("expected"))
        _apply_scene_fields(project, scene, op.get("fields", {}))
        return {"type": op_type}
    if op_type == "update_lane_config":
        return _apply_lane_config(project, scene, op)
    if op_type == "set_lane_count":
        lane_type = str(op.get("lane_type", ""))
        # The count the author saw, compared for equality here rather than in
        # `_set_scene_lane_count`, which `_ensure_scene_lane_config_lengths` also
        # calls. An absolute count against a family another writer (or a finished
        # render) grew or shrank would pop a lane that writer added.
        if op["expected"]["lane_count"] != _scene_lane_count(scene, lane_type):
            _mutation_error(_LANES_MOVED_MESSAGE, 409, "identity_mismatch", _LANES_MOVED_DETAILS)
        _set_scene_lane_count(scene, lane_type, max(1, _mutation_int(op.get("count"), "count")),
                              op.get("lane_ids"), project)
        return {"type": op_type, "lane_type": lane_type}
    if op_type == "remove_lane":
        _remove_media_lane(
            scene,
            str(op.get("lane_type", "")),
            _mutation_int(op.get("lane_index"), "lane_index"),
            str(op.get("item_policy", "require_empty")),
            op.get("target_lane"),
            expected=op.get("expected"),
            expected_lanes=op.get("expected_lanes"),
        )
        return {"type": op_type}
    if op_type == "move_lane":
        result = _move_media_lane(
            scene,
            str(op.get("lane_type", "")),
            op.get("from_index"),
            op.get("to_index"),
            op.get("expected"),
        )
        return {"type": op_type, "lane_type": str(op.get("lane_type", "")), **result}
    if op_type == "consolidate_items":
        return _consolidate_media_items(scene, op)
    if op_type == "create_clip":
        clip, audio_track, audio_asset, restoration = _apply_create_clip(
            project, scene, op.get("fields", {}), op.get("expected"), batch_start,
            op.get("expected_lanes"))
        result = {
            "type": op_type,
            "clip_id": clip.clip_id,
            # The group the create made, or "" (none: linking off, no audio).
            # The editor compares it with the id it minted and painted.
            "group_id": _link_group_id_for(scene, "clip", clip.clip_id) if audio_track else "",
            "clip": clip.to_dict(),
            "audio_track": audio_track.to_dict() if audio_track else None,
            "audio_asset": audio_asset.to_dict() if audio_asset else None,
        }
        if restoration is not None and "audio_dropped" in restoration:
            # A dual drop whose audio could not be placed: the video only.
            result["audio_dropped"] = restoration["audio_dropped"]
        elif restoration is not None:
            result["take_restoration"] = restoration
        return result
    if op_type == "create_audio_track":
        track, audio_asset, restoration = _apply_create_audio_track(
            project, scene, op.get("fields", {}), op.get("expected"), batch_start,
            op.get("expected_lanes"))
        result = {
            "type": op_type,
            "track_id": track.track_id,
            "audio_track": track.to_dict(),
            "audio_asset": audio_asset.to_dict() if audio_asset else None,
        }
        if restoration is not None:
            result["take_restoration"] = restoration
        return result
    if op_type == "create_link_group":
        # The raw value, NOT `str(...)`: coercing here would defeat the type
        # check `_client_link_group_id` makes, which is the whole point of it.
        group = _add_link_group(scene, op.get("items", []), op.get("group_id"))
        return {"type": op_type, "group_id": group["group_id"], "count": len(group["items"])}
    if op_type == "unlink_items":
        refs = [_item_ref_from_selection(scene, item) for item in op.get("items", []) or []]
        if op.get("entire_group"):
            refs = _expand_linked_refs(scene, refs, True)
        _unlink_refs(scene, refs)
        _prune_linked_item_groups(scene)
        return {"type": op_type, "count": len(refs)}
    if op_type == "delete_link_group":
        group_id = str(op.get("group_id", "") or "")
        scene.linked_item_groups = [
            group for group in getattr(scene, "linked_item_groups", []) or []
            if str(group.get("group_id", "") or "") != group_id
        ]
        return {"type": op_type, "group_id": group_id}
    if op_type == "update_clip":
        if op.get("apply_linked"):
            # The anchor's lane destination is resolved first, so a moved lane is
            # reported as itself rather than as a linked member's refusal.
            _resolve_clip_lane_destination(
                scene, _find_clip(scene, str(op.get("clip_id", ""))),
                op.get("fields", {}), op.get("expected_lanes"))
            _apply_linked_bounds_update(
                project,
                scene,
                _link_ref("clip", str(op.get("clip_id", ""))),
                op.get("fields", {}),
                bool(op.get("validate_lane_collision", False)),
                expected_lanes=op.get("expected_lanes"),
            )
            return {"type": op_type, "clip_id": str(op.get("clip_id", "")), "linked": True}
        clip = _apply_update_clip(
            project,
            scene,
            str(op.get("clip_id", "")),
            op.get("fields", {}),
            bool(op.get("validate_lane_collision", False)),
            expected_lanes=op.get("expected_lanes"),
        )
        return {"type": op_type, "clip_id": clip.clip_id}
    if op_type == "replace_clip_source":
        clip = _apply_replace_clip_source(
            project,
            scene,
            str(op.get("clip_id", "")),
            str(op.get("asset_id", "")),
        )
        return {"type": op_type, "clip_id": clip.clip_id, "asset_id": str(op.get("asset_id", ""))}
    if op_type == "delete_clip":
        if op.get("apply_linked"):
            _apply_delete_link_refs(scene, [_link_ref("clip", str(op.get("clip_id", "")))], bool(op.get("preserve_lane", False)))
            return {"type": op_type, "clip_id": str(op.get("clip_id", "")), "linked": True}
        _delete_clip(scene, str(op.get("clip_id", "")), bool(op.get("preserve_lane", False)))
        return {"type": op_type, "clip_id": str(op.get("clip_id", ""))}
    if op_type == "update_audio_track":
        if op.get("apply_linked"):
            _resolve_audio_lane_destination(
                scene, _find_audio_track(scene, str(op.get("track_id", ""))),
                op.get("fields", {}), op.get("expected_lanes"))
            _apply_linked_bounds_update(
                project,
                scene,
                _link_ref("audio", str(op.get("track_id", ""))),
                op.get("fields", {}),
                bool(op.get("validate_lane_collision", False)),
                expected_lanes=op.get("expected_lanes"),
            )
            return {"type": op_type, "track_id": str(op.get("track_id", "")), "linked": True}
        track = _apply_update_audio_track(
            scene,
            str(op.get("track_id", "")),
            op.get("fields", {}),
            bool(op.get("validate_lane_collision", False)),
            expected_lanes=op.get("expected_lanes"),
        )
        return {"type": op_type, "track_id": track.track_id}
    if op_type == "replace_audio_source":
        track = _apply_replace_audio_source(
            project,
            scene,
            str(op.get("track_id", "")),
            str(op.get("asset_id", "")),
        )
        return {"type": op_type, "track_id": track.track_id, "asset_id": str(op.get("asset_id", ""))}
    if op_type == "delete_audio_track":
        if op.get("apply_linked"):
            _apply_delete_link_refs(scene, [_link_ref("audio", str(op.get("track_id", "")))], bool(op.get("preserve_lane", False)))
            return {"type": op_type, "track_id": str(op.get("track_id", "")), "linked": True}
        _delete_audio_track(scene, str(op.get("track_id", "")), bool(op.get("preserve_lane", False)))
        return {"type": op_type, "track_id": str(op.get("track_id", ""))}
    if op_type == "create_reference_item":
        item = _apply_create_reference_item(
            project, scene, op.get("fields", {}), op.get("expected"), op.get("expected_lanes"))
        return {"type": op_type, "reference_item_id": item.reference_item_id}
    if op_type == "update_reference_item":
        item = _apply_update_reference_item(project, scene, op)
        return {"type": op_type, "reference_item_id": item.reference_item_id}
    if op_type == "delete_reference_item":
        item = _apply_delete_reference_item(scene, op)
        return {"type": op_type, "reference_item_id": item.reference_item_id}
    if op_type == "split_reference_item":
        return {"type": op_type, **_apply_split_reference_item(scene, op)}
    if op_type == "bulk_delete_items":
        _apply_bulk_delete_items(
            scene,
            op.get("items", []),
            bool(op.get("preserve_lanes", False)),
            bool(op.get("apply_linked", False)),
        )
        return {"type": op_type, "count": len(op.get("items", []) or [])}
    if op_type == "split_clip":
        # Resolved, validated, and only then addressed -- the anchor ref is built
        # from the row the guard just compared, so the guard and
        # `_apply_split_linked`'s own resolution cannot name different clips.
        # `_require_expected` makes the key set mandatory HERE rather than in
        # `_validate_clip_identity`, a placement kept from the retired legacy REST
        # split route, which sent no `expected`.
        clip = _find_clip(scene, str(op.get("clip_id", "")))
        _validate_clip_identity(clip, _require_expected(
            op.get("expected"),
            {"clip_id", "timeline_start_frame", "track_index", "role"},
            "split_clip"))
        result = _apply_split_linked(
            scene,
            _link_ref("clip", clip.clip_id),
            op.get("frame", 0),
            bool(op.get("apply_linked", False)),
            op.get("right_ids"),
        )
        return result
    if op_type == "split_audio_track":
        track = _find_audio_track(scene, str(op.get("track_id", "")))
        _validate_audio_identity(track, _require_expected(
            op.get("expected"),
            {"track_id", "timeline_start_frame", "lane_index"},
            "split_audio_track"))
        result = _apply_split_linked(
            scene,
            _link_ref("audio", track.track_id),
            op.get("frame", 0),
            bool(op.get("apply_linked", False)),
            op.get("right_ids"),
        )
        return result
    if op_type == "swap_guides":
        guide_a, guide_b = _apply_swap_guides(scene, op)
        return {"type": op_type, "guides": [guide_a.to_dict(), guide_b.to_dict()]}
    if op_type == "move_guide":
        if op.get("apply_linked"):
            guide = _find_guide(scene, _mutation_int(op.get("from_frame_index"), "from_frame_index"))
            _validate_guide_identity(guide, op.get("expected"))
            _validate_guide_destination(
                scene, _mutation_int(op.get("to_frame_index"), "to_frame_index"),
                op.get("expected"), ignore=guide)
            _apply_linked_bounds_update(
                project,
                scene,
                _link_ref("guide", getattr(guide, "guide_id", "")),
                {"frame_index": _mutation_int(op.get("to_frame_index"), "to_frame_index")},
            )
            return {"type": op_type, "frame_index": int(getattr(guide, "frame_index", 0)), "linked": True}
        guide = _apply_move_guide(scene, op)
        return {"type": op_type, "frame_index": guide.frame_index}
    if op_type == "update_guide":
        frame_index = _mutation_int(op.get("frame_index"), "frame_index")
        if op.get("apply_linked"):
            guide = _find_guide(scene, frame_index)
            _validate_guide_identity(guide, op.get("expected"))
            _apply_linked_bounds_update(
                project,
                scene,
                _link_ref("guide", getattr(guide, "guide_id", "")),
                op.get("fields", {}),
            )
            return {"type": op_type, "frame_index": frame_index, "linked": True}
        guide = _apply_update_guide(scene, frame_index, op.get("fields", {}), op.get("expected"))
        return {"type": op_type, "frame_index": guide.frame_index}
    if op_type == "delete_guide":
        frame_index = _mutation_int(op.get("frame_index"), "frame_index")
        if op.get("apply_linked"):
            guide = _find_guide(scene, frame_index)
            _validate_guide_identity(guide, op.get("expected"))
            _apply_delete_link_refs(scene, [_link_ref("guide", getattr(guide, "guide_id", ""))], True)
            return {"type": op_type, "frame_index": frame_index, "linked": True}
        _apply_delete_guide(scene, frame_index, op.get("expected"))
        return {"type": op_type, "frame_index": frame_index}
    if op_type == "create_guide":
        _validate_guide_creation_identity(
            scene, op.get("fields", {}), op.get("expected"))
        guide = _apply_create_guide(scene, op.get("fields", {}))
        return {"type": op_type, "frame_index": guide.frame_index, "guide_id": guide.guide_id}
    if op_type == "update_prompt_section":
        index = _mutation_int(op.get("index"), "index")
        operation_fields = op.get("fields", {})
        if (isinstance(operation_fields, dict)
                and _DIRECT_SECTION_PROMPT_FIELDS & operation_fields.keys()):
            _require_lane_unlocked(scene, "prompt")
        _require_prompt_mutation_contract(
            op.get("fields", {}), op.get("expected"), global_scope=False)
        if op.get("apply_linked"):
            section = _find_prompt_section(scene, index)
            _validate_prompt_identity(section, op.get("expected"))
            _apply_linked_bounds_update(
                project,
                scene,
                _link_ref("prompt", getattr(section, "prompt_id", "")),
                op.get("fields", {}),
            )
            return {"type": op_type, "index": index, "linked": True}
        section = _apply_update_prompt_section(scene, index, op.get("fields", {}), op.get("expected"))
        return {"type": op_type, "index": index, "start_frame": section.start_frame, "end_frame": section.end_frame}
    if op_type == "delete_prompt_section":
        index = _mutation_int(op.get("index"), "index")
        if op.get("apply_linked"):
            section = _find_prompt_section(scene, index)
            _validate_prompt_identity(section, op.get("expected"))
            _apply_delete_link_refs(scene, [_link_ref("prompt", getattr(section, "prompt_id", ""))], True)
            return {"type": op_type, "index": index, "linked": True}
        _apply_delete_prompt_section(scene, index, op.get("expected"))
        return {"type": op_type, "index": index}
    if op_type == "split_prompt_section":
        index = _mutation_int(op.get("index"), "index")
        section = _find_prompt_section(scene, index)
        _validate_prompt_identity(section, op.get("expected"))
        result = _apply_split_linked(
            scene,
            _link_ref("prompt", getattr(section, "prompt_id", "")),
            op.get("frame", 0),
            bool(op.get("apply_linked", False)),
            # No client mints an id on this branch today: the optimistic
            # local apply is skipped outright when a closure contains a
            # prompt ref, so there is nothing to name. Threaded anyway so
            # that if that carve-out is ever lifted, the clip and audio
            # members of a prompt-anchored closure do not silently fall
            # back to server ids the client is not holding.
            op.get("right_ids"),
        )
        return result
    if op_type == "create_prompt_section":
        section = _apply_create_prompt_section(scene, op.get("fields", {}))
        return {"type": op_type, "start_frame": section.start_frame, "end_frame": section.end_frame,
                "prompt_id": section.prompt_id}
    if op_type == "replace_prompt_sections":
        _validate_prompt_replacement_identity(scene, op.get("expected"))
        sections = _apply_replace_prompt_sections(scene, op.get("sections", []))
        return {"type": op_type, "count": len(sections)}
    if op_type == "import_prompt_context_dependencies":
        return _apply_prompt_context_dependencies(project, op)
    if op_type == "create_prompt_semantic_unit":
        return _apply_create_prompt_semantic_unit(project, scene, op)
    if op_type == "create_prompt_identity_with_sources":
        return _apply_create_prompt_identity_with_sources(project, scene, op)
    if op_type == "delete_prompt_semantic_unit_if_unreferenced":
        return _apply_delete_prompt_semantic_unit_if_unreferenced(project, op)
    if op_type == "swap_prompt_sections":
        section_a, section_b = _apply_swap_prompt_sections(scene, op)
        return {
            "type": op_type,
            "a": {"start_frame": section_a.start_frame, "end_frame": section_a.end_frame},
            "b": {"start_frame": section_b.start_frame, "end_frame": section_b.end_frame},
        }
    _mutation_error(f"Unsupported mutation operation: {op_type}", 400, "unsupported_project_mutation")


# Operations whose handler provably writes nothing outside `scene`, so
# comparing the scene before and after is an exact answer to "did this batch
# change anything". Absence from this set means "assume changed", which is the
# safe direction and leaves every other branch exactly as it was.
#
# Both were traced, not assumed. `_apply_scene_fields` takes `project` but reads
# it only — `effective_scene_fps` and `_require_scene_queue_idle` — and writes
# only scene attributes. `_apply_lane_config` takes `project` too, and reads
# only its custom recipe ids (a lane may not newly name a missing one).
# `test_a_scene_only_operation_leaves_the_rest_of_the_project_alone` proves it at
# runtime rather than trusting this comment, because an AST check cannot: the
# handler legitimately receives `project`.
#
# Deliberately NOT here: `split_clip` / `split_audio_track`, and the reason has
# changed. It used to be that their no-op case was owned by an unlanded plan;
# umbrella Phase C stage 2 L1 landed it, and the answer turned out to be that
# they have no no-op case left to report. The anchor bounds check refuses a
# frame the anchor does not contain, so every split that reaches the write has
# divided something — there is no "all operations changed nothing" batch for
# this allow-list to skip. Adding them would cost a scene comparison to prove a
# property the guard already enforces. Also not here: `update_clip` /
# `update_audio_track`, handed to the guard-retrofit successor.
# Expiry: this set is an allow-list, so it needs no expiry — but every addition
# owes the same runtime proof.
_SCENE_ONLY_MUTATIONS = frozenset({
    "update_scene_fields",
    "update_lane_config",
})


def _batch_changes_only_the_scene(operations: list) -> bool:
    """Whether a before/after scene comparison can answer for the whole batch."""
    return all(
        isinstance(operation, dict)
        and str(operation.get("type") or "") in _SCENE_ONLY_MUTATIONS
        for operation in operations)


def _apply_scene_mutations_sync(request: web.Request, scene_id: str, operations: list) -> tuple[TimelineProject, dict]:
    """Apply one scene mutation batch under a compare-and-swap commit.

    Every batch commits against the version THIS request loaded, whether or not
    the client sent `If-Match`. A header-less caller, or one whose version map is
    keyed by the other project-id spelling, used to reach a bare `save_project`
    and could silently overwrite a concurrent writer's commit (measured 8/8 on a
    306-asset project for the sibling `PUT /project`). Whether a lost save race
    is re-applied follows the evidence in the operations themselves --
    `scene_mutation_addressing.derive_batch_addressing`, the server twin of the
    client's table -- never a flag passed beside them. A positional batch, which
    includes every batch that can invoke media extraction, gets one attempt. A
    caller that declined its own replay says so in a demote-only header, and the
    server then declines too; the header cannot acquire one. The derivation is the
    registry's `derived:scene_mutation_batch` (`_derive_scene_mutation_batch`).
    """
    # Refilled by every attempt, so a re-applied batch certifies what ITS
    # document changed, never what the attempt that lost the race saw.
    evidence: dict = {}

    def apply(project: TimelineProject) -> tuple[bool, dict]:
        evidence.clear()
        return _apply_scene_mutation_batch(project, scene_id, operations, evidence=evidence)

    # Derived audio is published before the commit (`_prepare_video_audio_asset`); every
    # file published here that the commit does not reference -- a refusal, a version
    # conflict, an exception, an attempt whose choice a retry replaced -- is removed.
    with derived_media.derived_media_ledger() as published:
        committed_project = None
        try:
            project, payload = _commit_registered_write(
                request,
                "POST /sonder-editor/project/{project_id}/scenes/{scene_id}/mutations",
                apply,
                body={"operations": operations},
                change_evidence=lambda: evidence.get("flags"),
            )
            committed_project = project
        finally:
            if published:
                _discard_unreferenced_files(
                    published[0].project_dir,
                    [(entry.rel_path, entry.abs_path) for entry in published],
                    committed=committed_project)
        thumbnails = []
        for entry in published:
            derived = _project_asset_for_source_path(project, entry.rel_path)
            if derived is not None:
                thumbnails.append((derived.asset_id, entry.abs_path, entry.signature))
        if thumbnails:
            # The handler pops this before the reply and writes each thumbnail after
            # the commit; absolute paths never reach the JSON.
            payload[DERIVED_THUMBNAILS_KEY] = thumbnails
    return project, payload


_REQUEST_SUPERSEDED_MESSAGE = "This request was already received or is no longer expected."


def _apply_scene_mutations_with_receipt(request: web.Request, scene_id: str,
                                        operations: list, request_id: str):
    """The pool worker of an opted-in scene mutation: `_apply_scene_mutations_sync`
    between the receipt's `start` and its finish (Rollback Phase 4a).

    `start` fails when the handler gave up, or an asker abandoned the request, before
    this ran: then nothing is applied. Every path finishes the receipt, and each error
    is recorded as the answer the handler and the error middleware are about to give,
    then re-raised for them to give it. The reply is serialized here, once, so the
    receipt and the answer are the same bytes.

    Returns ``(project, payload, thumbnails, body_bytes)``; the payload no longer holds
    the private thumbnail key.
    """
    receipts = _REQUEST_RECEIPTS
    if not receipts.start(request_id):
        raise ProjectMutationRequestError(_REQUEST_SUPERSEDED_MESSAGE, 409, "request_superseded")
    try:
        try:
            project, payload = _apply_scene_mutations_sync(request, scene_id, operations)
        except ProjectMutationRequestError as exc:
            receipts.finish_refused(request_id, exc.status, _mutation_error_payload(exc))
            raise
        except ProjectVersionConflict as exc:
            receipts.finish_refused(request_id, 409, _version_conflict_payload(exc))
            raise
        except ProjectBusyError:
            receipts.finish_refused(request_id, 503, {"error": PROJECT_BUSY_MESSAGE,
                                                      "code": "project_busy"})
            raise
        except FileNotFoundError as exc:
            status, body = _json_error_payload(str(exc), 404)
            receipts.finish_refused(request_id, status, body)
            raise
        thumbnails = payload.pop(DERIVED_THUMBNAILS_KEY, None) or ()
        # What `web.json_response` would send: `json.dumps`, UTF-8.
        body_bytes = json.dumps(payload).encode("utf-8")
        receipts.finish_committed(
            request_id, body_bytes,
            version=str(getattr(project, "modified_at", "") or ""),
            certificate=_request_change_certificate(request))
        return project, payload, thumbnails, body_bytes
    except BaseException:
        # Anything not recorded above: the outcome is unknown, so `failed`. A finish
        # already recorded is kept (a second finish is ignored).
        receipts.finish_failed(request_id)
        raise


def _apply_scene_mutation_batch(project: TimelineProject, scene_id: str,
                                operations: list, *,
                                evidence: dict | None = None) -> tuple[bool, dict]:
    """Pure in-memory application of one batch to one loaded document.

    Runs once per commit attempt, so everything it decides -- validation, the
    no-op comparison, the response, the change evidence -- is recomputed against
    each reloaded document rather than carried over from a document that lost
    the race. `evidence["flags"]` is filled only for a batch made entirely of
    `change_certificates.CERTIFIED_OPERATIONS`.
    """
    scene = project.get_scene(scene_id)
    if not scene:
        _mutation_error(f"Scene not found: {scene_id}", 404, "item_not_found")
    witness = (change_certificates.SceneDependencyWitness(scene)
               if evidence is not None
               and change_certificates.batch_is_certifiable(operations)
               and not change_certificates.scene_ids_minted_at_load(scene) else None)

    captured = scene_history_delta.capture(scene)

    if _media_io_operation_count(project, operations) > 1:
        _mutation_error(
            "A scene mutation batch may contain at most one media-I/O create operation",
            400, "too_many_media_io_operations")

    # Linked Context edits intentionally update several prompt sections in one
    # batch. Validate every prior identity before mutating the first member, so
    # a stale later snapshot cannot leave an in-memory half-propagated group.
    for operation in operations:
        if (isinstance(operation, dict)
                and str(operation.get("type") or "") == "update_prompt_section"):
            index = _mutation_int(operation.get("index"), "index")
            _validate_prompt_identity(
                _find_prompt_section(scene, index), operation.get("expected"))

    # A write that changes nothing is not free: `save_project` bumps
    # `modified_at`, so a second writer holding the version it legitimately read
    # then fails its own precondition and has to heal and retry against a
    # document that never changed. It also fans out a `project_updated`
    # broadcast. The bump is the cost, not the wasted bytes.
    #
    # `Scene.to_dict()` is exactly what `TimelineProject.to_dict` persists for
    # this scene — `"scenes": [s.to_dict() for s in self.scenes]`, with no
    # `include_internal` variant — and it is a deterministic projection of
    # concrete fields. So for a batch that touches nothing else, comparing it
    # before and after answers "would the saved document differ" exactly, rather
    # than by a per-field claim some later edit to a handler could silently
    # invalidate. That matters more than the cost: the response returns this
    # in-memory scene, so a wrong "unchanged" would hand the client a canonical
    # scene the disk never received.
    scene_before = (scene.to_dict()
                    if _batch_changes_only_the_scene(operations) else None)

    # What the batch started from, so a create can undo exactly the lane an
    # earlier operation of this same batch added for it.
    batch_start = {"video_lane_count": _scene_lane_count(scene, "video"),
                   "audio_lane_count": _scene_lane_count(scene, "audio"),
                   "audio_lane_configs": copy.deepcopy(list(scene.audio_lane_configs))}
    overlaps_before = (_media_overlapping_pairs(scene)
                       if _batch_validates_media_bounds_after(operations) else frozenset())
    results = [
        _apply_scene_mutation_operation(project, scene, operation, batch_start=batch_start)
        for operation in operations
    ]
    _validate_media_bounds_after_batch(scene, operations, overlaps_before)
    _validate_single_driver_per_lane(scene)
    # Before the comparison and the response: both must hold the ids that are saved.
    scene.identify_new_lanes()

    committed = scene_before is None or scene.to_dict() != scene_before
    # Not writing is not the same as having nothing to check: a skipped write
    # still verifies the loaded version inside the write lock
    # (`verify_unchanged`). `_load_project_from_request` releases the lock before
    # this runs, so a second tab, the prompt worker or the generated-take merge
    # lands in that window routinely, and dropping the check turned a detected
    # 409 into a 200 carrying a scene the document never held.
    payload = {
        "status": "ok",
        "scene_id": scene_id,
        "operation_count": len(operations),
        # "was this written", not "did anything change": a batch holding any
        # operation outside `_SCENE_ONLY_MUTATIONS` is assumed to have changed
        # something and commits, so it reports true whether or not it did.
        "committed": committed,
        "results": results,
        "scene": scene.to_dict(),
    }
    # The before side of this write's Undo step, from the same commit attempt as the
    # `scene` beside it. Absent when it could not be built: the client then keeps the
    # copy it took itself.
    history_before = (
        scene_history_delta.delta_from_capture(captured, scene, payload["scene"])
        if committed else scene_history_delta.empty_delta())
    if history_before is not None:
        payload["history_before"] = history_before
    if any(str(operation.get("type") or "") in {
               "import_prompt_context_dependencies",
               "create_prompt_semantic_unit",
               "create_prompt_identity_with_sources",
               "delete_prompt_semantic_unit_if_unreferenced",
           }
           for operation in operations if isinstance(operation, dict)):
        payload["prompt_context_profiles"] = [
            dict(value) for value in project.prompt_context_profiles]
        payload["prompt_semantic_units"] = [
            dict(value) for value in project.prompt_semantic_units]
    if witness is not None:
        evidence["flags"] = witness.flags(scene)
    return committed, payload


# A heal names the template it computed its grid for: each constraint a project PUT can
# carry, and its guard. A guard is absent from a template switch, which sets the template
# and its grids in the same save.
_PROJECT_CONSTRAINT_GUARDS = {
    "frame_constraint": "frame_constraint_template_id",
    "dimension_constraint": "dimension_constraint_template_id",
    "audio_constraint": "audio_constraint_template_id",
}
_HEAL_KEYS = frozenset(_PROJECT_CONSTRAINT_GUARDS) | frozenset(_PROJECT_CONSTRAINT_GUARDS.values())
_HEAL_GUARD_ABSENT = object()


def _apply_guarded_constraints(project: TimelineProject, body: dict) -> bool:
    """Write the constraints ``body`` carries; returns whether any value changed.

    A guarded constraint applies only while the project still uses the template its guard
    names (checked on every attempt, against that attempt's document), so a retried or
    cross-tab heal never pairs one template's grid with another. An unguarded one (a
    template switch, or an older page's heal, which `derived:project_update` makes
    positional) applies as sent."""
    changed = False
    for field, guard_key in _PROJECT_CONSTRAINT_GUARDS.items():
        if field not in body:
            continue
        guard = body.get(guard_key, _HEAL_GUARD_ABSENT)
        if guard is not _HEAL_GUARD_ABSENT and str(guard or "free") != str(project.template_id or "free"):
            continue
        raw = body.get(field)
        value = raw if isinstance(raw, dict) and raw else None
        if getattr(project, field) != value:
            setattr(project, field, value)
            changed = True
    return changed


def _queue_job_from_body(body: dict) -> GenerationJob:
    raw_params = body.get("params", {}) or {}
    params = dict(raw_params) if isinstance(raw_params, dict) else {}
    if "prompt_context_format" in body:
        body_format = body.get("prompt_context_format")
        param_format = params.get("prompt_context_format")
        if param_format not in (None, "", body_format):
            _mutation_error(
                "Conflicting frozen prompt format declarations", 400,
                "unsupported_prompt_context_format")
        params["prompt_context_format"] = body_format
    if not params.get("prompt_context_format"):
        try:
            frozen_prompt.validate_marker_absent_queue_body(body, params)
        except frozen_prompt.FrozenPromptEnvelopeError as exc:
            _mutation_error(str(exc), 409, exc.code)
    if any(field in body for field in (
        "pre_context_frames",
        "post_context_frames",
        "guide_frame_snapshots",
        "driver_clip_snapshots",
        "driver_lane_count",
        "driver_lane_configs",
        "reference_item_snapshots",
        "reference_lane_count",
        "reference_lane_configs",
        "reference_lane_recipes",
        "prompt_sections",
        "scene_prompt",
        "scene_width",
        "scene_height",
        "scene_fps",
        "template_id",
        "mask_pre_offset",
        "mask_post_offset",
    )):
        params["snapshot_version"] = 1

    # Per-channel scene-global text rides params rather than a new job field:
    # `scene_prompt` keeps carrying the flat mirror, so the relay socket and
    # every existing reader are untouched.
    raw_global_channels = body.get("scene_global_channels")
    if isinstance(raw_global_channels, dict):
        params["scene_global_channels"] = prompt_payload.normalize_channels(raw_global_channels)
    raw_global_docs = body.get("scene_global_channel_docs")
    if isinstance(raw_global_docs, dict):
        params["scene_global_channel_docs"] = prompt_context.normalize_channel_documents(
            raw_global_docs, params.get("scene_global_channels") or {})
    raw_global_attachments = body.get("scene_global_attachments")
    if isinstance(raw_global_attachments, list):
        params["scene_global_attachments"] = prompt_context.normalize_attachments(
            raw_global_attachments)

    raw_take_placement_mode = body.get("take_placement_mode", "trimmed")
    take_placement_mode = raw_take_placement_mode if raw_take_placement_mode in ("trimmed", "untrimmed") else "trimmed"
    # Keep padding freezes with the mode; only a real boolean true turns it on.
    take_keep_padding = body.get("take_keep_padding") is True
    # take_placement_linked / take_placement_muted are deliberately NOT read from
    # the body: they are live editing preferences resolved from the editor widgets
    # at execution time, never frozen into the job (user decision 2026-06-11).

    raw_frame_constraint = body.get("frame_constraint")
    frame_constraint = raw_frame_constraint if isinstance(raw_frame_constraint, dict) and raw_frame_constraint else None
    raw_dimension_constraint = body.get("dimension_constraint")
    dimension_constraint = raw_dimension_constraint if isinstance(raw_dimension_constraint, dict) and raw_dimension_constraint else None
    raw_audio_constraint = body.get("audio_constraint")
    audio_constraint = raw_audio_constraint if isinstance(raw_audio_constraint, dict) and raw_audio_constraint else None

    return GenerationJob(
        scene_id=body.get("scene_id", ""),
        scene_name=body.get("scene_name", ""),
        selection_start=int(body.get("selection_start", 0)),
        selection_end=int(body.get("selection_end", 0)),
        batch_id=str(body.get("batch_id", "") or ""),
        batch_total=int(body.get("batch_total", 0)),
        batch_index=int(body.get("batch_index", 0)),
        prompt=body.get("prompt", ""),
        scene_prompt=str(body.get("scene_prompt", "") or ""),
        context_frames=int(body.get("context_frames", 0)),
        pre_context_frames=int(body.get("pre_context_frames", 0)),
        post_context_frames=int(body.get("post_context_frames", 0)),
        mask_pre_offset=int(body.get("mask_pre_offset", 0)),
        mask_post_offset=int(body.get("mask_post_offset", 0)),
        guide_frame_snapshots=list(body.get("guide_frame_snapshots", []) or []),
        driver_clip_snapshots=list(body.get("driver_clip_snapshots", []) or []),
        driver_lane_count=max(1, int(body.get("driver_lane_count", 1) or 1)),
        driver_lane_configs=list(body.get("driver_lane_configs", []) or []),
        reference_item_snapshots=list(body.get("reference_item_snapshots", []) or []),
        reference_lane_count=max(1, int(body.get("reference_lane_count", 1) or 1)),
        reference_lane_configs=list(body.get("reference_lane_configs", []) or []),
        reference_lane_recipes=list(body.get("reference_lane_recipes", []) or []),
        prompt_sections=list(body.get("prompt_sections", []) or []),
        compiled_prompt_context=(dict(body.get("compiled_prompt_context"))
                                 if isinstance(body.get("compiled_prompt_context"), dict) else {}),
        reference_input_snapshots=list(body.get("reference_input_snapshots", []) or []),
        minimax_h3_setup_snapshot=(dict(body.get("minimax_h3_setup_snapshot"))
                                  if isinstance(body.get("minimax_h3_setup_snapshot"), dict) else {}),
        scene_width=int(body.get("scene_width", 0)),
        scene_height=int(body.get("scene_height", 0)),
        scene_fps=float(body.get("scene_fps", 0.0) or 0.0),
        template_id=str(body.get("template_id", "free") or "free"),
        frame_constraint=frame_constraint,
        dimension_constraint=dimension_constraint,
        audio_constraint=audio_constraint,
        take_placement_mode=take_placement_mode,
        take_keep_padding=take_keep_padding,
        params=params,
    )


PROMPT_HISTORY_CAP = 200  # conscious hard-code; revisit if projects bloat


def _freeze_new_job_channel_template(project: TimelineProject, job: GenerationJob) -> None:
    """Materialize server-authoritative template state for a new v1 job."""
    try:
        marker = frozen_prompt.prompt_context_format(job)
    except frozen_prompt.FrozenPromptEnvelopeError as exc:
        _mutation_error(str(exc), 409, exc.code)
    if marker != prompt_context.FORMAT_VERSION:
        return
    params = getattr(job, "params", {}) or {}
    template = prompt_channel_templates.resolve_channel_template(project.metadata)
    params[prompt_channel_templates.PROJECT_TEMPLATE_KEY] = (
        prompt_channel_templates.template_freeze_value(template))
    job.params = params


def _freeze_reference_input_snapshots(
    project: TimelineProject,
    job: GenerationJob,
    setup_result: dict,
    template_id: str,
) -> None:
    """Freeze every Reference Library record used by this queued envelope.

    Generic Reference bridges consume the same queued item/recipe snapshots as
    MiniMax adapters.  Their entity/member names, intents, crops, tags and media
    metadata therefore must come from the job too, never from the Library state
    that happens to exist when execution begins.
    """
    setup_manifest = (setup_result.get("setup_manifest", {})
                      if isinstance(setup_result, dict) else {})
    presentation = setup_manifest.get("presentation", []) or []
    presentation_member_ids = {
        str(value.get("member_id") or "")
        for value in presentation if isinstance(value, dict)
    }
    member_ids = set(presentation_member_ids)
    for item in getattr(job, "reference_item_snapshots", []) or []:
        if not isinstance(item, dict):
            continue
        for member_ref in item.get("members", []) or []:
            if isinstance(member_ref, dict):
                member_ids.add(str(member_ref.get("member_id") or ""))
    member_ids.discard("")

    member_lookup = {
        str(member.member_id): (reference, member)
        for reference in project.references
        for member in reference.members
    }
    entity_ids = {
        str(value.get("entity_id") or "")
        for value in presentation if isinstance(value, dict)
    }
    asset_ids = {
        str(value.get("asset_id") or "")
        for value in presentation if isinstance(value, dict)
    }
    for member_id in member_ids:
        resolved = member_lookup.get(member_id)
        if resolved is None:
            continue
        reference, member = resolved
        entity_ids.add(str(reference.reference_id or ""))
        asset_ids.add(str(member.asset_id or ""))
    entity_ids.discard("")
    asset_ids.discard("")
    source_scene = project.get_scene(getattr(job, "scene_id", ""))
    source_attachments = [
        *(getattr(source_scene, "global_attachments", []) or []),
        *(attachment
          for section in (getattr(source_scene, "prompt_sections", []) or [])
          for attachment in (getattr(section, "attachments", []) or [])),
    ]
    semantic_unit_ids = set(
        prompt_context.semantic_identity_dependency_ids(source_attachments))
    semantic_unit_ids.update(
        str(unit.get("semantic_unit_id") or "")
        for unit in project.prompt_semantic_units
        if any(str(member.get("member_id") or "") in presentation_member_ids
               for member in unit.get("sources", [])
               if isinstance(member, dict)))
    semantic_unit_ids.discard("")

    snapshots = [
        {"kind": "reference", "value": reference.to_dict()}
        for reference in project.references
        if reference.reference_id in entity_ids
    ] + [
        {"kind": "asset", "value": asset.to_dict()}
        for asset in project.assets if asset.asset_id in asset_ids
    ]
    snapshots.extend({
        "kind": "semantic_unit", "value": copy.deepcopy(unit),
    } for unit in project.prompt_semantic_units
        if str(unit.get("semantic_unit_id") or "") in semantic_unit_ids)
    job.reference_input_snapshots = snapshots


def _frozen_reference_item_row(item, duration) -> dict:
    """A staged row as a queued job keeps it: bounded by the enqueue duration.

    A `-1` end becomes that duration, and an end past it is clipped to it, so
    the row covers exactly what the enqueue compile resolved. A duration
    change leaves rows past the end in the scene, and `resolve_reference_set`
    widens a snapshot's duration to its largest explicit end (until jobs freeze
    the duration): copied verbatim, one such row widened every `-1` and
    straddling row past the scene and changed the lane winner. A row starting
    at or after the end keeps its bounds; it is outside the window either way.
    """
    row = item.to_dict() if hasattr(item, "to_dict") else copy.deepcopy(item)
    if not isinstance(row, dict):
        return row
    duration = max(0, int(duration or 0))
    try:
        start, end = int(row.get("start_frame", 0) or 0), int(row.get("end_frame", -1))
    except (TypeError, ValueError):
        return row
    if duration > 0 and start < duration and (end < 0 or end > duration):
        row["end_frame"] = duration
    return row


def _compose_frozen_job_prompt(project: TimelineProject, job: GenerationJob) -> None:
    """Server-side frozen-prompt compose at enqueue (single source of truth).

    For snapshot jobs (snapshot_version > 0) the client-sent `prompt` is a
    best-effort display value only — override it with the authoritative
    multi-segment compose over the job's own frozen fields. Uses ONLY job
    fields for marker-absent v0.2.2 jobs.  prompt_context_v1 resolves the live
    scene exactly once at enqueue, then stores the complete compiled authority
    on the job. Accepted window drift: this is the RAW context window, while
    execution grid-snap can extend it — a section starting wholly inside the
    snap extension is equally absent from the frozen prompt_sections, so the
    relay payload agrees with the string.
    """
    params = getattr(job, "params", {}) or {}
    if not isinstance(params, dict):
        return
    try:
        snapshot_version = int(params.get("snapshot_version", 0) or 0)
    except (TypeError, ValueError):
        snapshot_version = 0
    if snapshot_version <= 0:
        return
    try:
        frozen_format = frozen_prompt.classify_frozen_prompt(job)
    except frozen_prompt.FrozenPromptEnvelopeError as exc:
        _mutation_error(str(exc), 409, exc.code)
    if frozen_format == "v0.2.2":
        frozen_prompt.compose_v022_job_prompt(project, job)
        return

    metadata = getattr(project, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    raw_template = params.get(prompt_channel_templates.PROJECT_TEMPLATE_KEY)
    if not isinstance(raw_template, dict) or not raw_template:
        _mutation_error(
            "prompt_context_v1 requires a complete frozen channel template",
            409, "invalid_frozen_prompt_template")
    template = prompt_channel_templates.get_channel_template(raw_template)
    delimiter = str(metadata.get("prompt_section_delimiter",
                                 prompt_payload.DEFAULT_SECTION_DELIMITER) or "")
    params["prompt_section_delimiter"] = delimiter  # frozen for reproducibility
    try:
        threshold = float(params.get("prompt_frame_threshold",
                                     metadata.get("prompt_frame_threshold", 10.0)) or 0.0)
    except (TypeError, ValueError):
        threshold = 10.0
    params["prompt_frame_threshold"] = threshold  # frozen for reproducibility
    try:
        reference_threshold = float(params.get("reference_frame_threshold",
                                               metadata.get("reference_frame_threshold", 0.0)) or 0.0)
    except (TypeError, ValueError):
        reference_threshold = 0.0
    params["reference_frame_threshold"] = reference_threshold  # frozen for reproducibility
    policy = prompt_context.normalize_reference_prose_policy(
        params.get("reference_prose_policy", metadata.get("reference_prose_policy")))
    # Requeue echoes params; retain this until requeue stops round-tripping them.
    # Execution itself reads the frozen compiled prompt, not this policy.
    params["reference_prose_policy"] = policy
    job.params = params
    window_start = max(0, int(getattr(job, "selection_start", 0) or 0)
                       - int(getattr(job, "pre_context_frames", 0) or 0))
    window_end = (int(getattr(job, "selection_end", 0) or 0)
                  + int(getattr(job, "post_context_frames", 0) or 0))
    # `Scene.fps` defaults to 0.0 meaning "inherit from project", and the
    # enqueue body sends the raw scene value — so a frozen job commonly carries
    # scene_fps == 0. Resolving the effective rate here is what stops every
    # shot timestamp from silently vanishing on a default inherit-FPS scene.
    try:
        job_fps = float(getattr(job, "scene_fps", 0.0) or 0.0)
    except (TypeError, ValueError):
        job_fps = 0.0
    if job_fps <= 0:
        try:
            job_fps = float(getattr(project, "fps", 24.0) or 24.0)
        except (TypeError, ValueError):
            job_fps = 24.0
    params["prompt_effective_fps"] = job_fps  # frozen for reproducibility
    job.params = params
    scene = project.get_scene(getattr(job, "scene_id", ""))
    if scene is None:
        _mutation_error(
            "prompt_context_v1 enqueue requires its project scene",
            409, "prompt_context_scene_missing")

    # Resolve the same constraint-aware window execution will use.  Prompt
    # timestamps, duration, Guides and physical Reference slots all bind here.
    execution_window = resolve_execution_window(
        scene_duration=getattr(scene, "duration_frames", 0),
        selection_start=getattr(job, "selection_start", 0),
        selection_end=getattr(job, "selection_end", 0),
        pre_context_frames=getattr(job, "pre_context_frames", 0),
        post_context_frames=getattr(job, "post_context_frames", 0),
        mask_pre_offset=getattr(job, "mask_pre_offset", 0),
        mask_post_offset=getattr(job, "mask_post_offset", 0),
        frame_constraint=getattr(job, "frame_constraint", None),
    )
    window_start = execution_window["render_start"]
    window_end = execution_window["render_end"]
    params["prompt_execution_window"] = dict(execution_window)

    template_id = str(template.get("id") or "")
    global_hidden = bool(getattr(scene.global_prompt_track_config, "hidden", False))
    sections_hidden = bool(getattr(scene.prompt_track_config, "hidden", False))
    compiled = compile_live_scene_prompt_context(
        project, scene, template=template,
        window_start=window_start, window_end=window_end, fps=job_fps,
        labels_on=params.get("prompt_channel_labels", False) is True,
        delimiter=delimiter, prompt_threshold=threshold,
        reference_threshold=reference_threshold, reference_prose_policy=policy)
    if compiled["errors"]:
        first = compiled["errors"][0]
        _mutation_error(str(first.get("message") or "Prompt context is invalid"),
                        409, str(first.get("code") or "prompt_context_invalid"))

    # The frozen result is the only prompt authority from this point forward.
    job.prompt = compiled["prompt"]
    job.compiled_prompt_context = {
        key: value for key, value in compiled.items()
                    if key not in {"attachment_channel_routes",
                                   "attachment_capability_projections",
                                   "section_channel_previews",
                                   "section_window_states", "copy_plan",
                                   "h3_task_type_preview"}
    }
    job.minimax_h3_setup_snapshot = copy.deepcopy(
        compiled.get("setup_manifest", {}))
    job.scene_prompt = "" if global_hidden else scene.prompt
    job.prompt_sections = ([] if sections_hidden else
                           [section.to_dict() for section in scene.prompt_sections])
    params["scene_global_channels"] = ({} if global_hidden
                                        else dict(scene.global_channels))
    params["scene_global_channel_docs"] = ({} if global_hidden else
                                            copy.deepcopy(scene.global_channel_docs))
    params["scene_global_attachments"] = ([] if global_hidden else
                                           copy.deepcopy(scene.global_attachments))
    params["prompt_context_format"] = prompt_context.FORMAT_VERSION
    params["prompt_context_profile_hash"] = compiled["profile_hash"]
    params["prompt_context_content_hash"] = compiled["content_hash"]
    params["prompt_context_profile_id"] = str(
        scene.prompt_context_profile_id
        or template.get("default_context_profile") or "generic@1")
    params["prompt_context_profile_config"] = copy.deepcopy(
        scene.prompt_context_profile_config)
    job.params = params

    # The request body is never an authority for queued Reference execution.
    # Freeze the same scene lane/item state that prompt/setup compilation just
    # resolved, so generic Bridges cannot serve a stale client envelope while
    # the compiled prompt describes the current staged Reference.
    job.reference_lane_count = max(1, int(scene.reference_lane_count or 1))
    job.reference_lane_configs = [
        value.to_dict() if hasattr(value, "to_dict") else copy.deepcopy(value)
        for value in (scene.reference_lane_configs or [])
    ]
    job.reference_lane_recipes = [
        value.to_dict() if hasattr(value, "to_dict") else copy.deepcopy(value)
        for value in (scene.reference_lane_recipes or [])
    ]
    job.reference_item_snapshots = [
        _frozen_reference_item_row(value, scene.duration_frames)
        for value in (scene.reference_items or [])
    ]

    _freeze_reference_input_snapshots(project, job, compiled, template_id)


def _freeze_reference_framing_param(project: TimelineProject, job: GenerationJob) -> None:
    """Freeze project framing once, retaining explicit values on a reused job."""
    # Released v0.2.2 jobs predate References; keep their reviewed params allowlist.
    # Expiry: remove this exemption with the released v0.2.2 queue input contract.
    if frozen_prompt.prompt_context_format(job) is None:
        return
    params = dict(job.params) if isinstance(job.params, dict) else {}
    framing = resolve_reference_framing(getattr(project, "metadata", None))
    params["reference_fit_mode"] = (
        _validated_fit_mode(params["reference_fit_mode"])
        if "reference_fit_mode" in params else framing["fit_mode"])
    params["reference_crop_position"] = (
        _validated_crop_position(params["reference_crop_position"])
        if "reference_crop_position" in params else framing["crop_position"])
    job.params = params


def _freeze_guide_collision_param(project: TimelineProject, job: GenerationJob) -> None:
    """Freeze the render-affecting project toggle into snapshot jobs."""
    params = getattr(job, "params", {}) or {}
    if not isinstance(params, dict):
        params = {}
    try:
        snapshot_version = int(params.get("snapshot_version", 0) or 0)
    except (TypeError, ValueError):
        snapshot_version = 0
    if snapshot_version <= 0:
        return
    metadata = getattr(project, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    params["guide_collision_auto_offset"] = metadata.get("guide_collision_auto_offset", True) is not False
    job.params = params


def _queue_guide_collision_prediction(project: TimelineProject, job: GenerationJob) -> None:
    """Attach the backend-authoritative enqueue collision prediction."""
    params = getattr(job, "params", {}) or {}
    if not isinstance(params, dict):
        return
    try:
        snapshot_version = int(params.get("snapshot_version", 0) or 0)
    except (TypeError, ValueError):
        snapshot_version = 0
    if snapshot_version <= 0:
        return
    scene = project.get_scene(getattr(job, "scene_id", ""))
    if scene is None:
        return
    window = resolve_execution_window(
        scene_duration=getattr(scene, "duration_frames", 0),
        selection_start=getattr(job, "selection_start", 0),
        selection_end=getattr(job, "selection_end", 0),
        pre_context_frames=getattr(job, "pre_context_frames", 0),
        post_context_frames=getattr(job, "post_context_frames", 0),
        mask_pre_offset=getattr(job, "mask_pre_offset", 0),
        mask_post_offset=getattr(job, "mask_post_offset", 0),
        frame_constraint=getattr(job, "frame_constraint", None),
    )
    render_start = window["render_start"]
    render_end = window["render_end"]

    guides = []
    seen_ids = set()
    for index, raw in enumerate(getattr(job, "guide_frame_snapshots", []) or []):
        if not isinstance(raw, dict):
            continue
        idx = int(raw.get("frame_index", 0) or 0)
        if idx == -1:
            idx = max(0, int(getattr(scene, "duration_frames", 0) or 0) - 1)
        if not (render_start <= idx < render_end):
            continue
        asset = project.get_asset(str(raw.get("asset_id") or ""))
        if asset is None:
            continue
        path = resolve_existing_project_path(
            project, asset.path, purpose="queue guide collision prediction", log=False
        )
        if not path or not os.path.isfile(path):
            continue
        guide_id = str(raw.get("guide_id") or f"legacy-guide-{index}")
        if guide_id in seen_ids:
            guide_id = f"{guide_id}#{index}"
        seen_ids.add(guide_id)
        guides.append({
            "guide_id": guide_id,
            "bridge_override_key": f"{raw.get('asset_id', '')}:{idx}",
            "local_idx": idx - render_start,
        })

    drivers = []
    for raw in getattr(job, "driver_clip_snapshots", []) or []:
        if not isinstance(raw, dict) or str(raw.get("role") or "render") != "motion_driver":
            continue
        span = driver_window_span(
            int(raw.get("timeline_start_frame", 0) or 0),
            int(raw.get("timeline_end_frame", 0) or 0),
            render_start,
            render_end,
            window["frame_count_padding"],
        )
        if span is None:
            continue
        asset_lookup = getattr(project, "asset_for_source_path", None)
        asset = asset_lookup(str(raw.get("source_path") or "")) if callable(asset_lookup) else None
        if asset is None or getattr(asset, "asset_type", "") != "video":
            continue
        path = resolve_existing_project_path(
            project, asset.path, purpose="queue driver collision prediction", log=False
        )
        if not path or not os.path.isfile(path):
            continue
        drivers.append({
            "clip_id": str(raw.get("clip_id") or ""),
            "lane_index": int(raw.get("track_index", 0) or 0),
            "local_idx": span["local_idx"],
            "pixel_len": span["real_len"] + span["tail_len"],
        })

    prediction = resolve_guide_collisions(
        guides=guides,
        drivers=drivers,
        frame_count=window["frame_count"],
        frame_constraint=getattr(job, "frame_constraint", None),
        auto_offset_enabled=params.get("guide_collision_auto_offset") is not False,
    )
    # Queue rows need the decision and suggested guide moves, not every driver
    # coordinate. Keep durable snapshot params compact; execution recomputes the
    # full authoritative manifest from the frozen envelope.
    prediction.pop("driver_coords", None)
    prediction.update({
        "schema": "sonder_guide_injection_v1",
        "auto_offset_enabled": params.get("guide_collision_auto_offset") is not False,
        "frame_count": window["frame_count"],
        "execution_window": window,
    })
    params["guide_collision_prediction"] = prediction
    job.params = params


def _record_prompt_history(project: TimelineProject, jobs: list) -> None:
    """Capture executed prompt material at enqueue (Prompt Saver).

    Runs inside the same load/save as the queue append (no extra save). One
    entry per distinct prompt content: sha256 over global + section
    ranges/channels; duplicates bump `ts` instead of appending. Capped to the
    newest PROMPT_HISTORY_CAP entries. Live non-queue runs are deliberately
    NOT captured — execution-time project writes would fight the
    generated-commit path.
    """
    import hashlib
    from datetime import datetime as _dt

    if not isinstance(getattr(project, "metadata", None), dict):
        return
    from .project_storage import read_prompt_history, stage_prompt_history
    history = read_prompt_history(project)
    if not isinstance(history, list):
        history = []

    for job in jobs or []:
        try:
            frozen_format = frozen_prompt.classify_frozen_prompt(job)
        except frozen_prompt.FrozenPromptEnvelopeError:
            continue
        is_v1 = frozen_format == prompt_context.FORMAT_VERSION
        # This projection is also what the panel's Apply rewrites the scene
        # from, so any per-section field missing here is WIPED on restore.
        sections = [
            {
                "start_frame": int(s.get("start_frame", 0)),
                "end_frame": int(s.get("end_frame", 0)),
                "channels": prompt_payload.normalize_channels(
                    s.get("channels"), legacy_prompt=s.get("prompt", "")
                ),
                "prompt_id": str(s.get("prompt_id") or ""),
                **({"channel_docs": copy.deepcopy(s.get("channel_docs") or {}),
                    "attachments": copy.deepcopy(s.get("attachments") or [])}
                   if is_v1 else {}),
                "muted": bool(s.get("muted", False)),
                "global_channel_exceptions": prompt_payload.normalize_channel_exceptions(
                    s.get("global_channel_exceptions")),
            }
            for s in (getattr(job, "prompt_sections", []) or [])
            if isinstance(s, dict)
        ]
        global_text = str(getattr(job, "scene_prompt", "") or "")
        params = getattr(job, "params", {}) or {}
        global_channels = (copy.deepcopy(params.get("scene_global_channels") or {})
                           if is_v1 else {})
        global_channel_docs = (copy.deepcopy(
            params.get("scene_global_channel_docs") or {}) if is_v1 else {})
        global_attachments = (copy.deepcopy(
            params.get("scene_global_attachments") or []) if is_v1 else [])
        compiled_context = getattr(job, "compiled_prompt_context", {}) or {}
        frozen_profile = compiled_context.get("profile") or {}
        frozen_profile_key = (
            f"{frozen_profile.get('profile_id')}@{frozen_profile.get('version')}"
            if frozen_profile.get("profile_id") else "")
        dependency_profiles = ([copy.deepcopy(frozen_profile)]
                               if frozen_profile_key
                               and frozen_profile_key not in prompt_context.BUILTIN_PROFILES
                               else [])
        dependency_attachments = [
            *global_attachments,
            *(attachment for section in sections
              for attachment in section.get("attachments", [])),
        ]
        semantic_unit_ids = set(
            prompt_context.semantic_identity_dependency_ids(dependency_attachments))
        frozen_units = {
            str(entry.get("value", {}).get("semantic_unit_id") or ""):
                copy.deepcopy(entry.get("value"))
            for entry in (getattr(job, "reference_input_snapshots", []) or [])
            if isinstance(entry, dict) and entry.get("kind") == "semantic_unit"
            and isinstance(entry.get("value"), dict)
        }
        dependency_units = [frozen_units[unit_id]
                            for unit_id in sorted(semantic_unit_ids)
                            if unit_id in frozen_units] if is_v1 else []
        if (not global_text and not global_channels and not global_channel_docs
                and not global_attachments and not sections):
            continue
        raw_source_template = params.get(prompt_channel_templates.PROJECT_TEMPLATE_KEY)
        source_template = (prompt_channel_templates.get_channel_template(
            raw_source_template) if is_v1 and isinstance(raw_source_template, dict)
            else {})
        source_template_value = (prompt_channel_templates.template_freeze_value(
            source_template) if source_template else {})
        profile_config = copy.deepcopy(
            params.get("prompt_context_profile_config") or {})
        # The frozen content hash distinguishes physical Reference inputs;
        # profile selection/configuration and template retain authored context.
        digest = hashlib.sha256(json.dumps(
            {"global": global_text, "global_channels": global_channels,
             "global_channel_docs": global_channel_docs,
             "global_attachments": global_attachments, "sections": sections,
             "prompt_context_profile_id": frozen_profile_key,
             "prompt_context_profile_config": profile_config,
             "prompt_context_profiles": dependency_profiles,
             "prompt_semantic_units": dependency_units,
             "prompt_context_content_hash": str(
                 params.get("prompt_context_content_hash") or ""),
             "source_channel_template": source_template_value}, sort_keys=True
        ).encode("utf-8")).hexdigest()[:16]
        timestamp = _dt.now().isoformat()
        existing = next((entry for entry in history
                         if isinstance(entry, dict) and entry.get("hash") == digest), None)
        if existing is not None:
            existing["ts"] = timestamp
            continue
        history.append({
            "hash": digest,
            "ts": timestamp,
            "scene_id": str(getattr(job, "scene_id", "") or ""),
            "window": [int(getattr(job, "selection_start", 0) or 0),
                       int(getattr(job, "selection_end", 0) or 0)],
            "global": global_text,
            "global_channels": global_channels,
            "global_channel_docs": global_channel_docs,
            "global_attachments": global_attachments,
            "prompt_context_profile_id": (
                frozen_profile_key),
            "prompt_context_profile_config": profile_config,
            "prompt_context_profiles": dependency_profiles,
            "prompt_semantic_units": dependency_units,
            "source_channel_template_id": source_template.get("id", ""),
            "source_channel_template": source_template_value,
            "sections": sections,
        })

    history.sort(key=lambda entry: str(entry.get("ts", "")) if isinstance(entry, dict) else "")
    if len(history) > PROMPT_HISTORY_CAP:
        history = history[-PROMPT_HISTORY_CAP:]
    project.metadata["prompt_history"] = history
    stage_prompt_history(project, history)


def _queue_payload(project: TimelineProject) -> list[dict]:
    return [job.to_dict() for job in project.generation_queue]


def _load_project_after_queue_conflict(
    exc: ProjectVersionConflict,
    fallback_project: TimelineProject | None = None,
) -> TimelineProject:
    project_dir = str(getattr(exc, "project_dir", "") or "")
    if not project_dir and fallback_project is not None:
        project_dir = str(getattr(fallback_project, "project_dir", "") or "")
    if not project_dir:
        raise exc
    return load_project(project_dir)


def _apply_project_versioned_sync(
    request: web.Request,
    apply_fn,
    *,
    addressing: str = "positional",
    rebase_stale_precondition: bool = False,
    verify_unchanged: bool = False,
    change_evidence=None,
    first_project: TimelineProject | None = None,
):
    """Load, apply and commit one project mutation as a compare-and-swap.

    Called only by `_commit_registered_write`, which takes every argument below from
    the route's `project_write_registry` record (`tests/test_project_write_registry.py`
    fails on any other caller).

    `apply_fn(project) -> (changed, payload)` does pure in-memory work and may raise
    to refuse; the caller renders the refusal on the event loop, because a worker
    must not build a `web.Response`. `base_modified_at` is read BEFORE `apply_fn`
    because the model mutators stamp `modified_at` in memory — reading it after
    yields a fabricated version that can never match disk.

    `addressing` is the single axis that decides BOTH re-application policies, so a
    caller cannot acquire one by omission:

    * `"positional"` (default) — the operation names a row by list position, or by
      anything else whose meaning depends on the document it was read from. One
      attempt, and a stale precondition is refused. Re-applying such an operation to
      a document the caller never saw removes a different row than the one named.
    * `"identity"` — the operation names its target by a durable id that means the
      same thing in any version. Re-applying after a SAVE conflict is contention the
      server resolves on the caller's behalf, not a precondition it stated, so the
      loop reloads and retries.

    `rebase_stale_precondition` is separate and narrower: it governs only the INITIAL
    load, when the client's `If-Match` is already stale before any work happens. It
    is a deliberate tolerance for callers whose version legitimately lags through no
    fault of their own. It is set only for `queue_rebase` routes, whose registry entry
    gives the reason and its limits.

    `verify_unchanged` makes a no-op (`changed` false) re-check the loaded version
    under the write lock instead of returning unchecked, and treats a mismatch as
    the same conflict a save would raise, including the identity retry. Every
    registered write sets it except the `queue_rebase` routes
    (`project_write_registry.NOOP_UNVERIFIED_COMMITS` gives the reason and expiry): a
    response describing a document disk has already left is adopted with no gate of
    its own (the scene mutation route's canonical scene is the worked example).

    `change_evidence()` is read after each attempt's `apply_fn` and returns that
    attempt's `{scene_id, prompt, bridge}` dependency flags, or None. When it
    answers, the save is armed with a change certificate (`change_certificates`)
    bound to THIS attempt's base version, so a re-applied batch certifies the
    transition that actually committed, never the first load's. The certificate
    reaches `project_updated` through the saved hook and the response through
    `_remember_change_certificate`; a refused or no-op attempt publishes none.

    `first_project`, when given, is attempt 1's document instead of a load through the
    request; retries reload as usual. Its caller has already checked the request's
    `If-Match` on a load of its own: only `_commit_derived_image` passes it, with a
    project it loaded after publishing its file, so attempt 1 can see a sync placeholder
    for that file.
    """
    if addressing not in ("identity", "positional"):
        raise ValueError(f"addressing must be 'identity' or 'positional', got {addressing!r}")
    max_attempts = 3 if addressing == "identity" else 1
    project: TimelineProject | None = first_project
    for attempt in range(max_attempts):
        if project is None:
            if rebase_stale_precondition:
                try:
                    project = _load_project_from_request(request)
                except ProjectVersionConflict as exc:
                    project = _load_project_after_queue_conflict(exc)
            else:
                project = _load_project_from_request(request)
        # An empty version is a precondition like any other ("the file has no version
        # yet"): the save compares it and gives the project its first version, so a
        # versionless project is never refused nor written unguarded.
        base_modified_at = str(getattr(project, "modified_at", "") or "")
        changed, payload = apply_fn(project)
        try:
            if not changed:
                # A write skipped because nothing changed still owes its caller the
                # precondition it would have been written under (`durable_rules.md`):
                # the payload describes THIS loaded document, and a concurrent
                # writer may have moved disk past it since the load. The queue routes
                # are the registered exception (`NOOP_UNVERIFIED_COMMITS`).
                if verify_unchanged:
                    verify_project_version(project, expected_modified_at=base_modified_at)
                # A verified no-op commits the request's logical edit: nothing was
                # saved, and the document already holds what it asked. The queue's
                # unverified no-op counts too: it loaded, before the read, a state that
                # already held what it asked (`NOOP_UNVERIFIED_COMMITS`).
                sdk_runs.record_edit_committed(write_request.current_edit(), sdk_runs.COMMIT_NOOP)
                _remember_request_project(request, project)
                return project, payload
            flags = change_evidence() if change_evidence is not None else None
            # Armed per attempt, like the certificate: only the attempt that commits
            # publishes this request's id on its `project_updated` events.
            with write_request.commit_of_request(
                    getattr(project, "project_dir", ""), base_modified_at):
                if flags:
                    with change_certificates.pending_certificate(
                            project_dir=str(getattr(project, "project_dir", "") or ""),
                            project_id=str(getattr(project, "project_id", "") or ""),
                            scene_id=flags["scene_id"],
                            base_modified_at=base_modified_at,
                            prompt=flags["prompt"], bridge=flags["bridge"]):
                        save_project(project, expected_modified_at=base_modified_at)
                        _remember_change_certificate(
                            request, change_certificates.published_certificate())
                else:
                    save_project(project, expected_modified_at=base_modified_at)
            # A CAS retry replaces the object the request first remembered. The
            # version-header middleware must stamp the one that actually committed,
            # or the client immediately regresses to a stale version.
            _remember_request_project(request, project)
            return project, payload
        except ProjectVersionConflict as exc:
            if attempt >= max_attempts - 1:
                raise
            # A conflict the server absorbs never reaches the client's 409
            # diagnostics, so the re-application is recorded here instead.
            try:
                record_diag_event(
                    "project_versioned_reapply",
                    project_id=str(getattr(project, "project_id", "") or ""),
                    path=str(getattr(request, "path", "") or ""),
                    attempt=attempt + 1,
                    expected_modified_at=str(exc.expected_modified_at or ""),
                    actual_modified_at=str(exc.actual_modified_at or ""),
                )
            except Exception:
                logger.debug("versioned re-apply diag event failed", exc_info=True)
            project = _load_project_after_queue_conflict(exc, project)
    raise RuntimeError("Project mutation retry loop exhausted")


def _derive_scene_mutation_batch(request, body: dict) -> str:
    """`derived:scene_mutation_batch`: the addressing in the batch's own operations,
    demoted when the caller declined its own replay (the header cannot acquire one)."""
    headers = getattr(request, "headers", None) or {}
    replay_declined = str(
        headers.get(scene_mutation_addressing.REPLAY_DECLINED_HEADER, "") or ""
    ).strip().lower() == scene_mutation_addressing.REPLAY_DECLINED_VALUE
    return scene_mutation_addressing.derive_batch_addressing(
        body.get("operations") or [], replay_declined=replay_declined)


def _derive_saved_selection_snapshot(_request, body: dict) -> str:
    """`derived:saved_selection_snapshot`: a value snapshot makes the delete
    identity-addressed; without one the index means only what the caller's document
    said. `body["expected"]` is the snapshot the handler's resolver uses."""
    return "identity" if body.get("expected") is not None else "positional"


def _derive_project_update(request, body: dict) -> str:
    """`derived:project_update`: what a project PUT may be re-applied to.

    Positional (refused on a save conflict, so another writer's change is never
    overwritten by a document the caller did not see) for a body that replaces a whole
    list (`prompt_semantic_units`, `prompt_context_profiles`), switches the prompt channel
    template (it rewrites every scene's sections), or carries a constraint with neither
    its guard nor `template_id` (an older page's unguarded heal, which could write a
    grid for a template the project no longer has); and whenever the caller declined
    its own replay. Identity otherwise: scalar and `metadata` key writes, the model
    template switch, a named profile create (its duplicate check runs per attempt), and
    the guarded heals, whose guard is re-checked per attempt."""
    headers = getattr(request, "headers", None) or {}
    if str(headers.get(scene_mutation_addressing.REPLAY_DECLINED_HEADER, "") or "").strip().lower() \
            == scene_mutation_addressing.REPLAY_DECLINED_VALUE:
        return "positional"
    if "prompt_semantic_units" in body or "prompt_context_profiles" in body:
        return "positional"
    metadata = body.get("metadata")
    if isinstance(metadata, dict) and prompt_channel_templates.PROJECT_TEMPLATE_KEY in metadata:
        return "positional"
    if "template_id" not in body and any(
            field in body and guard not in body
            for field, guard in _PROJECT_CONSTRAINT_GUARDS.items()):
        return "positional"
    return "identity"


# The `derived:<name>` addressings in `project_write_registry.ROUTES`. The inventory
# test fails on a name either side lacks.
_ADDRESSING_DERIVATIONS = {
    "scene_mutation_batch": _derive_scene_mutation_batch,
    "saved_selection_snapshot": _derive_saved_selection_snapshot,
    "project_update": _derive_project_update,
}


def _commit_registered_write(request: web.Request, route_key: str, apply_fn, *,
                             body: dict | None = None, change_evidence=None,
                             first_project: TimelineProject | None = None):
    """Commit one registered route's write: the only caller of
    `_apply_project_versioned_sync`.

    Everything that decides how the write commits comes from the route's
    `project_write_registry` record, never from the caller: the addressing (a
    `derived:` name resolves through `_ADDRESSING_DERIVATIONS` over ``body``), the
    queue rebase, whether a no-op re-checks its version under the write lock (all but
    `NOOP_UNVERIFIED_COMMITS`), and whether a change certificate may be armed. A route
    whose record is not a helper commit is a programming error.
    """
    record = project_write_registry.route_record(route_key)
    if record.commit not in project_write_registry.HELPER_COMMITS:
        raise RuntimeError(f"{route_key} does not commit through the registered helper")
    addressing = record.addressing
    if addressing.startswith(project_write_registry.DERIVED_PREFIX):
        derive = _ADDRESSING_DERIVATIONS[addressing[len(project_write_registry.DERIVED_PREFIX):]]
        addressing = derive(request, body or {})
    if change_evidence is not None and record.evidence != "scene_certificate":
        raise RuntimeError(f"{route_key} is not registered to arm a change certificate")
    return _apply_project_versioned_sync(
        request,
        apply_fn,
        addressing=addressing,
        rebase_stale_precondition=record.commit == "queue_rebase",
        verify_unchanged=record.commit not in project_write_registry.NOOP_UNVERIFIED_COMMITS,
        change_evidence=change_evidence,
        first_project=first_project,
    )


def _apply_queue_mutation_operations(project: TimelineProject, operations: list) -> tuple[bool, dict]:
    changed = False
    results = []
    for operation in operations:
        if not isinstance(operation, dict):
            _mutation_error("Queue operation must be an object", 400, "invalid_queue_mutation")
        op_type = str(operation.get("type", "") or "")
        if op_type == "delete_job":
            job_id = str(operation.get("job_id", "") or "")
            if not job_id:
                _mutation_error("delete_job requires job_id", 400, "invalid_queue_mutation")
            before = len(project.generation_queue)
            project.generation_queue = [job for job in project.generation_queue if job.job_id != job_id]
            removed = before - len(project.generation_queue)
            changed = changed or removed > 0
            results.append({"type": op_type, "job_id": job_id, "removed": removed})
        elif op_type == "clear_completed":
            before = len(project.generation_queue)
            project.generation_queue = [
                job for job in project.generation_queue
                if str(getattr(job, "status", "") or "").lower() != "completed"
            ]
            removed = before - len(project.generation_queue)
            changed = changed or removed > 0
            results.append({"type": op_type, "removed": removed})
        elif op_type == "clear_all":
            removed = len(project.generation_queue)
            if removed:
                project.generation_queue.clear()
                changed = True
            results.append({"type": op_type, "removed": removed})
        else:
            _mutation_error(f"Unsupported queue operation: {op_type}", 400, "unsupported_queue_mutation")

    return changed, {
        "status": "ok",
        "operation_count": len(operations),
        "results": results,
        "queue": _queue_payload(project),
    }


# ---------------------------------------------------------------------------
# Reference Library mutations
# ---------------------------------------------------------------------------

_REFERENCE_PRESET_BY_ID = {
    str(preset["id"]).casefold(): preset
    for preset in REFERENCE_TAG_PRESETS
}
_REFERENCE_ENTITY_FIELDS = {
    "name", "kind", "reference_class", "description",
    "visual_intent", "audio_intent",
}
_REFERENCE_MEMBER_FIELDS = {
    "asset_id", "name", "handle", "tags", "prompt", "crop",
    "visual_intent", "audio_intent", "attachment_defaults",
    "disabled_capabilities",
    "source_start_sec", "source_end_sec",
}


def _reference_catalog_payload() -> list[dict]:
    return [
        {
            "id": str(preset["id"]),
            "label": str(preset["label"]),
            "family": preset.get("family"),
            "asset_types": list(preset.get("asset_types", [])),
            "suggested_kinds": list(preset.get("suggested_kinds", [])),
            "requires_audio": bool(preset.get("requires_audio", False)),
        }
        for preset in REFERENCE_TAG_PRESETS
    ]


def _reference_recipe_catalog_payload() -> list[dict]:
    return [
        {
            "id": str(preset["id"]),
            "name": str(preset["name"]),
            "builtIn": True,
            "media_kind": str(preset.get("media_kind", "image")),
            "hard": dict(preset.get("hard", {})),
            "soft": dict(preset.get("soft", {})),
        }
        for preset in ALL_REFERENCE_RECIPE_PRESETS
    ]


def _references_payload(project: TimelineProject) -> dict:
    return {
        "project_id": project.project_id,
        "modified_at": project.modified_at,
        "references": [reference.to_dict() for reference in project.references],
        "tag_presets": _reference_catalog_payload(),
        "tag_families": copy.deepcopy(REFERENCE_TAG_FAMILIES),
        "recipe_presets": _reference_recipe_catalog_payload(),
        "recipe_field_schema": [dict(field) for field in REFERENCE_RECIPE_FIELDS],
        "reference_recipes": [dict(recipe) for recipe in project.reference_recipes if isinstance(recipe, dict)],
        "prompt_context_profiles": [dict(value) for value in project.prompt_context_profiles],
        "prompt_semantic_units": [dict(value) for value in
                                  project.prompt_semantic_units
                                  if isinstance(value, dict)],
        # The Library creates that adopt a client-minted id
        # (`_client_library_id`). The editor mints only when this is advertised,
        # because a server older than it ignores an op-level id and the editor
        # would paint a row under a name the server never stores. Remove once
        # no supported server can ignore a client-minted id.
        "client_ids": ["reference", "member", "recipe"],
        # `update_lane_config` applies `fields.reference_recipe_patch`. The
        # editor sends a recipe field edit as a patch only when this is
        # advertised, because a server older than it ignores the field and
        # would answer 200 having written nothing. Remove once no supported
        # server can ignore a recipe patch.
        "lane_recipe_patch": True,
        "prompt_context_catalog": {
            "schema_version": 1,
            "placement_phases": copy.deepcopy(
                prompt_context.PLACEMENT_PHASE_CATALOG),
            # The fixed server renderer allowlist, published like
            # `placement_phases` and the validator ids: it is which capability
            # kinds this build can render, not any provider's vocabulary. A
            # format still owns every label it declares; these are the fallback
            # names the format editor offers when a kind is first declared.
            "reference_capability_kinds": [
                {"value": kind, "label": label}
                for kind, label in prompt_context.REFERENCE_RENDERER_KIND_LABELS
            ],
            # One server-owned authoring registry.  Fork seeds contain only the
            # editable definition; identity, hashes, and runtime flags never
            # become browser-authored fields.
            "profiles": [
                {
                    "key": key,
                    "name": str(value.get("name") or key),
                    "builtin": True,
                    "compatible_templates": sorted(
                        prompt_context.profile_compatible_templates(value)),
                    "fork_seed": prompt_context.profile_fork_seed(value),
                    "resolved": prompt_context.resolved_profile_definition(value),
                }
                for key, value in prompt_context.BUILTIN_PROFILES.items()
            ] + [
                {
                    "key": prompt_context.profile_key(value),
                    "name": str(value.get("name")
                                or prompt_context.profile_key(value)),
                    "builtin": False,
                    # Served split as well as joined so a targeted delete can
                    # echo exact prior values without parsing the key — a
                    # profile_id is author-supplied and must not be recovered
                    # by splitting on a separator it could contain.
                    "profile_id": str(value.get("profile_id") or ""),
                    "version": str(value.get("version") or "1"),
                    "compatible_templates": sorted(
                        prompt_context.profile_compatible_templates(value)),
                    "fork_seed": prompt_context.profile_fork_seed(value),
                    "resolved": prompt_context.resolved_profile_definition(value),
                    # Served so the authoring surface can show WHY a format is
                    # undeletable before the user tries, instead of only on the
                    # refusal.  Same authority the refusal uses, so the browser
                    # never restates the rule.  Built-ins omit it: they are
                    # undeletable regardless of use.
                    "usages": _prompt_context_profile_usages(
                        project, prompt_context.profile_key(value)),
                }
                for value in project.prompt_context_profiles
                if isinstance(value, dict)
            ],
            "universal_template": prompt_context.UNIVERSAL_PROFILE_TEMPLATE,
        },
    }


def _find_reference(project: TimelineProject, reference_id: str) -> ReferenceEntity:
    reference = next(
        (candidate for candidate in project.references if candidate.reference_id == reference_id),
        None,
    )
    if reference is None:
        _mutation_error(f"Reference not found: {reference_id}", 404, "item_not_found")
    return reference


def _find_reference_member(reference: ReferenceEntity, member_id: str) -> ReferenceMember:
    member = next(
        (candidate for candidate in reference.members if candidate.member_id == member_id),
        None,
    )
    if member is None:
        _mutation_error(f"Reference member not found: {member_id}", 404, "item_not_found")
    return member


def _require_expected(expected, required_keys: set[str], label: str) -> dict:
    if not isinstance(expected, dict) or not required_keys.issubset(expected.keys()):
        _mutation_error(
            f"{label} requires expected prior values",
            400,
            "missing_expected_identity",
        )
    return expected


def _validate_reference_expected(reference: ReferenceEntity, expected: dict, keys) -> None:
    current = reference.to_dict()
    for key in keys:
        if key == "member_ids":
            value = [member.member_id for member in reference.members]
        else:
            value = current.get(key)
        if not _expected_matches(value, expected.get(key)):
            _mutation_error("Reference identity mismatch", 409, "identity_mismatch")


def _validate_reference_member_expected(member: ReferenceMember, expected: dict, keys) -> None:
    current = member.to_dict()
    for key in keys:
        if not _expected_matches(current.get(key), expected.get(key)):
            _mutation_error("Reference member identity mismatch", 409, "identity_mismatch")


def _member_delete_required(member: ReferenceMember) -> set[str]:
    """The member fields a destructive operation must confirm: all of them, except a
    blank `name` (an additive suffix field older snapshots may lack)."""
    required = set(member.to_dict())
    if not member.name:
        required.discard("name")
    return required


def _staged_item_cascade_touches(item, removed_member_ids: set[str]) -> bool:
    """Whether a member delete removes or thins this staged item. One authority for
    `_reconcile_staged_reference_members` and the delete guards; the editor mirrors
    it (`scene_reference_geometry.js::plannedReferenceMemberCascade`)."""
    return any(member.get("member_id") in removed_member_ids for member in item.members)


def _semantic_unit_cascade_touches(unit, removed_member_ids: set[str],
                                   removed_entity_ids: set[str]) -> bool:
    """Whether a member or Reference delete prunes this Subject unit: a source naming
    a removed member or entity, or a voice bound to a removed member. The editor
    mirrors it (`scene_reference_geometry.js::plannedSemanticUnitCascade`)."""
    if not isinstance(unit, dict):
        return False
    sources = unit.get("sources") if isinstance(unit.get("sources"), list) else []
    for source in sources:
        if not isinstance(source, dict):
            # The cascade drops a malformed source too, so it counts as touched.
            return True
        if (str(source.get("member_id") or "") in removed_member_ids
                or str(source.get("entity_id") or "") in removed_entity_ids):
            return True
    voice = unit.get("voice") if isinstance(unit.get("voice"), dict) else {}
    return str(voice.get("member_id") or "") in removed_member_ids


def _reference_cascade_usages(project: TimelineProject, removed_member_ids: set[str],
                              removed_entity_ids: set[str] | None = None) -> dict:
    """What a delete's cascade would remove or thin on this document:
    `{reference_items: {scene_id: [item_id]}, semantic_unit_ids: [unit_id]}`, sorted,
    scenes with nothing left out."""
    removed_member_ids = {str(value) for value in removed_member_ids}
    removed_entity_ids = {str(value) for value in (removed_entity_ids or set())}
    items = {}
    for scene in project.scenes:
        touched = sorted(str(item.reference_item_id)
                         for item in getattr(scene, "reference_items", []) or []
                         if _staged_item_cascade_touches(item, removed_member_ids))
        if touched:
            items[str(scene.scene_id)] = touched
    units = sorted(str(unit.get("semantic_unit_id") or "")
                   for unit in project.prompt_semantic_units or []
                   if _semantic_unit_cascade_touches(unit, removed_member_ids, removed_entity_ids))
    return {"reference_items": items, "semantic_unit_ids": units}


def _normalized_usages(value) -> tuple[dict, set] | None:
    if not isinstance(value, dict):
        return None
    items = value.get("reference_items")
    units = value.get("semantic_unit_ids")
    if not isinstance(items, dict) or not isinstance(units, list):
        return None
    normalized = {}
    for scene_id, item_ids in items.items():
        if not isinstance(item_ids, list):
            return None
        if item_ids:
            normalized[str(scene_id)] = {str(item_id) for item_id in item_ids}
    return normalized, {str(unit_id) for unit_id in units}


def _require_cascade_usages(expected: dict, actual: dict) -> None:
    """A destructive Reference operation removes only the placements and Subject
    sources its confirmation counted; anything added since refuses it, with the
    current usages so the client can show them."""
    if _normalized_usages(expected.get("usages")) != _normalized_usages(actual):
        _mutation_error("This Reference's uses changed since you confirmed, so nothing "
                        "was deleted.", 409, "identity_mismatch", {"usages": actual})


def _validate_expected_members(reference: ReferenceEntity, expected: dict) -> None:
    """Every member a Reference delete removes is confirmed record for record, as
    `delete_member` confirms its one."""
    records = expected.get("members")
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        _mutation_error("delete_reference requires expected prior values", 400,
                        "missing_expected_identity")
    by_id = {str(record.get("member_id") or ""): record for record in records}
    if set(by_id) != {member.member_id for member in reference.members}:
        _mutation_error("Reference identity mismatch", 409, "identity_mismatch")
    for member in reference.members:
        required = _member_delete_required(member)
        _require_expected(by_id[member.member_id], required, "delete_reference")
        _validate_reference_member_expected(member, by_id[member.member_id], required)


def _validated_reference_name(value) -> str:
    name = str(value or "").strip()
    if not name:
        _mutation_error("Reference name is required", 400, "invalid_reference")
    return name


def _validated_prompt_handle(value) -> str:
    handle = prompt_context.normalize_prompt_handle(value)
    error = prompt_context.prompt_handle_error(handle)
    if error:
        _mutation_error(error, 400, "invalid_prompt_handle")
    return handle


def _prompt_handle_owners(project: TimelineProject, *, semantic_units=None):
    for reference in project.references:
        for member in reference.members:
            handle = prompt_context.normalize_prompt_handle(member.handle)
            if handle:
                yield handle, "physical reference", member.member_id
    units = (project.prompt_semantic_units if semantic_units is None
             else semantic_units)
    for unit in units or []:
        if not isinstance(unit, dict):
            continue
        handle = prompt_context.normalize_prompt_handle(unit.get("handle"))
        if handle:
            yield handle, "prompt identity", str(
                unit.get("semantic_unit_id") or "")


def _require_prompt_handle_available(project: TimelineProject, handle: str,
                                     owner_kind: str, owner_id: str,
                                     *, semantic_units=None) -> None:
    if not handle:
        return
    folded = handle.casefold()
    for current, current_kind, current_id in _prompt_handle_owners(
            project, semantic_units=semantic_units):
        if current.casefold() != folded:
            continue
        if current_kind == owner_kind and current_id == owner_id:
            continue
        _mutation_error(
            f"Handle @{handle} is already owned by {current_kind} {current_id!r}; "
            f"it cannot also name {owner_kind} {owner_id!r}.",
            409, "handle_collision")


def _materialized_prompt_handle(project: TimelineProject, suggestion,
                                owner_kind: str, owner_id: str) -> str:
    """Choose and reserve a prompt-safe handle inside the locked mutation.

    Suggestions are presentation-only until first use.  Deduplicating here,
    against the project loaded for this versioned mutation, prevents two stale
    clients from materializing the same visible suggestion for different ids.
    """
    base = _validated_prompt_handle(suggestion)
    if not base:
        _mutation_error("A handle suggestion is required", 400,
                        "invalid_prompt_handle")
    occupied = {
        current.casefold()
        for current, current_kind, current_id in _prompt_handle_owners(project)
        if not (current_kind == owner_kind and current_id == owner_id)
    }
    if base.casefold() not in occupied:
        return base
    for ordinal in range(2, 10000):
        suffix = str(ordinal)
        candidate = f"{base[:64 - len(suffix)]}{suffix}"
        if candidate.casefold() not in occupied:
            return candidate
    _mutation_error("Could not derive a unique prompt handle", 409,
                    "handle_collision")


def _validated_reference_kind(value) -> str:
    kind = str(value or "")
    if kind not in REFERENCE_KINDS:
        _mutation_error("Invalid reference kind", 400, "invalid_reference")
    return kind


def _validated_reference_class(value) -> str:
    reference_class = str(value or "")
    if reference_class not in REFERENCE_CLASSES:
        _mutation_error("Invalid reference class", 400, "invalid_reference")
    return reference_class


def _validated_visual_intent(value) -> str:
    intent = str(value or "")
    if intent not in prompt_context.VISUAL_INTENTS:
        _mutation_error("Invalid default visual role", 400, "invalid_reference")
    return intent


def _validated_audio_intent(value) -> str:
    intent = str(value or "")
    if intent not in prompt_context.AUDIO_INTENTS:
        _mutation_error("Invalid default audio role", 400, "invalid_reference")
    return intent


def _validated_reference_attachment_defaults(value) -> dict:
    """Refuse a member defaults bag the resolver could never inherit from.

    Normalization stays tolerant so nothing is destroyed at rest; the refusal
    lives here, where the author can be told which key was rejected. The
    allowlist is the same one `_common_identity_attachment_defaults` iterates,
    so a key outside it would be stored and then silently ignored forever.
    """
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        _mutation_error("Member attachment defaults must be an object",
                        400, "invalid_reference_member")
    unknown = set(map(str, value)).difference(
        prompt_context.REFERENCE_OVERRIDE_FIELDS)
    if unknown:
        _mutation_error(
            f"Unsupported member attachment defaults: {', '.join(sorted(unknown))}",
            400, "invalid_reference_member")
    return copy.deepcopy(value)


def _validated_disabled_capabilities(value) -> list:
    """Capability ids this Reference tier turns off by default.

    Ids are NOT checked against the resolved format's declarations: one
    Reference may be used under several formats, and refusing an id the current
    format does not declare would make the other format's setting unwritable.
    """
    if value in (None, ""):
        return []
    if not isinstance(value, list) or any(
            not isinstance(entry, str) for entry in value):
        _mutation_error("Disabled capabilities must be a list of ids",
                        400, "invalid_reference_member")
    return prompt_context.normalize_disabled_capabilities(value)


def _validated_optional_visual_intent(value) -> str:
    return "" if value in (None, "") else _validated_visual_intent(value)


def _validated_optional_audio_intent(value) -> str:
    return "" if value in (None, "") else _validated_audio_intent(value)


def _validated_reference_tags(raw_tags, asset: Asset) -> list[str]:
    if raw_tags is None:
        raw_tags = []
    if not isinstance(raw_tags, list) or any(not isinstance(tag, str) for tag in raw_tags):
        _mutation_error("Reference tags must be a list of strings", 400, "invalid_reference_member")
    tags = normalize_reference_tags(raw_tags)
    validated = []
    for tag in tags:
        key = tag.casefold()
        preset = _REFERENCE_PRESET_BY_ID.get(key)
        if preset is not None:
            asset_type = str(asset.asset_type or "")
            has_required_audio = (
                not preset.get("requires_audio", False)
                or asset_type == "audio"
                or (asset_type == "video" and bool(asset.has_audio))
            )
            if asset_type not in set(preset.get("asset_types", [])) or not has_required_audio:
                _mutation_error(
                    f"Tag {preset['id']} is not compatible with {asset_type} assets",
                    400,
                    "reference_tag_asset_mismatch",
                )
            validated.append(str(preset["id"]))
        elif key.startswith(REFERENCE_TAG_NAMESPACE):
            _mutation_error(
                f"Unknown reserved reference tag: {tag}",
                400,
                "invalid_reference_tag",
            )
        else:
            validated.append(tag)
    return validated


def _validated_reference_crop(raw_crop, asset_type: str) -> dict | None:
    if raw_crop is None:
        return None
    if asset_type not in {"image", "video"}:
        _mutation_error("Reference crop is available only for image and video members", 400, "invalid_reference_crop")
    if not isinstance(raw_crop, dict):
        _mutation_error("Reference crop must be an object or null", 400, "invalid_reference_crop")
    try:
        crop = {key: float(raw_crop[key]) for key in ("x", "y", "w", "h")}
    except (KeyError, TypeError, ValueError, OverflowError):
        _mutation_error("Reference crop requires finite x, y, w, and h", 400, "invalid_reference_crop")
    if not all(math.isfinite(value) for value in crop.values()):
        _mutation_error("Reference crop requires finite x, y, w, and h", 400, "invalid_reference_crop")
    if crop["x"] < 0 or crop["y"] < 0 or crop["w"] <= 0 or crop["h"] <= 0:
        _mutation_error("Reference crop is outside normalized source bounds", 400, "invalid_reference_crop")
    if crop["x"] + crop["w"] > 1.0 + 1e-9 or crop["y"] + crop["h"] > 1.0 + 1e-9:
        _mutation_error("Reference crop is outside normalized source bounds", 400, "invalid_reference_crop")
    return crop


def _validated_reference_source_range(raw_start, raw_end, _asset_type: str) -> tuple[float, float | None]:
    try:
        start = float(0.0 if raw_start is None else raw_start)
    except (TypeError, ValueError, OverflowError):
        _mutation_error("Reference source start must be finite", 400, "invalid_reference_range")
    if not math.isfinite(start) or start < 0:
        _mutation_error("Reference source start must be non-negative", 400, "invalid_reference_range")
    if raw_end is None or raw_end == "":
        end = None
    else:
        try:
            end = float(raw_end)
        except (TypeError, ValueError, OverflowError):
            _mutation_error("Reference source end must be finite", 400, "invalid_reference_range")
        if not math.isfinite(end) or end <= start:
            _mutation_error("Reference source end must be greater than start", 400, "invalid_reference_range")
    return start, end


def _reference_asset(project: TimelineProject, asset_id: str) -> Asset:
    asset = project.get_asset(str(asset_id or ""))
    if asset is None:
        _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
    if asset.asset_type not in {"image", "audio", "video"}:
        _mutation_error("Reference members accept image, audio, or video assets", 400, "invalid_reference_asset")
    return asset


def _new_reference_id(project: TimelineProject, *, member: bool = False) -> str:
    existing = {
        candidate.member_id
        for reference in project.references
        for candidate in reference.members
    } if member else {reference.reference_id for reference in project.references}
    while True:
        candidate = uuid.uuid4().hex
        if candidate not in existing:
            return candidate


def _member_from_fields(project: TimelineProject, fields: dict, *, member_id: str = "", order: int = 0) -> ReferenceMember:
    if not isinstance(fields, dict):
        _mutation_error("Reference member fields must be an object", 400, "invalid_reference_member")
    unknown = set(fields).difference(_REFERENCE_MEMBER_FIELDS)
    if unknown:
        _mutation_error(f"Unsupported member fields: {', '.join(sorted(unknown))}", 400, "invalid_reference_mutation")
    asset = _reference_asset(project, str(fields.get("asset_id", "") or ""))
    tags = _validated_reference_tags(fields.get("tags", []), asset)
    crop = _validated_reference_crop(fields.get("crop"), asset.asset_type)
    start, end = _validated_reference_source_range(
        fields.get("source_start_sec", 0.0),
        fields.get("source_end_sec"),
        asset.asset_type,
    )
    return ReferenceMember(
        member_id=member_id or _new_reference_id(project, member=True),
        asset_id=asset.asset_id,
        name=str(fields.get("name", "") or "").strip(),
        handle=_validated_prompt_handle(fields.get("handle")),
        visual_intent=_validated_optional_visual_intent(
            fields.get("visual_intent")),
        audio_intent=_validated_optional_audio_intent(
            fields.get("audio_intent")),
        attachment_defaults=_validated_reference_attachment_defaults(
            fields.get("attachment_defaults")),
        disabled_capabilities=_validated_disabled_capabilities(
            fields.get("disabled_capabilities")),
        tags=tags,
        prompt=str(fields.get("prompt", "") or ""),
        crop=crop,
        order=order,
        source_start_sec=start,
        source_end_sec=end,
    )


def _apply_create_reference(project: TimelineProject, fields: dict, *,
                            reference_id: str = "") -> ReferenceEntity:
    if not isinstance(fields, dict):
        _mutation_error("Reference fields must be an object", 400, "invalid_reference")
    # `fields.reference_id` stays an unknown field: a client-minted id travels
    # at operation level, which a server older than it ignores rather than
    # refusing (`_client_library_id`).
    unknown = set(fields).difference(_REFERENCE_ENTITY_FIELDS)
    if unknown:
        _mutation_error(f"Unsupported reference fields: {', '.join(sorted(unknown))}", 400, "invalid_reference_mutation")
    kind = _validated_reference_kind(fields.get("kind", "character"))
    reference = ReferenceEntity(
        reference_id=reference_id or _new_reference_id(project),
        name=_validated_reference_name(fields.get("name")),
        kind=kind,
        reference_class=_validated_reference_class(
            fields.get("reference_class", default_reference_class(kind))
        ),
        description=str(fields.get("description", "") or ""),
        visual_intent=_validated_visual_intent(
            fields.get("visual_intent", "preserve")
        ),
        audio_intent=_validated_audio_intent(
            fields.get("audio_intent", "reference_characteristics")
        ),
        members=[],
    )
    project.references.append(reference)
    return reference


def _apply_update_reference(project: TimelineProject, operation: dict) -> ReferenceEntity:
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    fields = operation.get("fields")
    if not isinstance(fields, dict) or not fields:
        _mutation_error("update_reference requires fields", 400, "invalid_reference_mutation")
    unknown = set(fields).difference(_REFERENCE_ENTITY_FIELDS)
    if unknown:
        _mutation_error(f"Unsupported reference fields: {', '.join(sorted(unknown))}", 400, "invalid_reference_mutation")
    expected = _require_expected(operation.get("expected"), set(fields), "update_reference")
    _validate_reference_expected(reference, expected, fields.keys())
    if "name" in fields:
        reference.name = _validated_reference_name(fields["name"])
    if "kind" in fields:
        reference.kind = _validated_reference_kind(fields["kind"])
    if "reference_class" in fields:
        reference.reference_class = _validated_reference_class(fields["reference_class"])
    if "description" in fields:
        reference.description = str(fields["description"] or "")
    if "visual_intent" in fields:
        reference.visual_intent = _validated_visual_intent(fields["visual_intent"])
    if "audio_intent" in fields:
        reference.audio_intent = _validated_audio_intent(fields["audio_intent"])
    return reference


def _apply_delete_reference(project: TimelineProject,
                            operation: dict) -> tuple[ReferenceEntity, dict]:
    """Delete one Reference; returns it and its staged-item cascade."""
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    # `description` is included deliberately, keeping the exact-prior-value
    # rule whole: it is model-facing text, so a delete racing an edit to it
    # would destroy work the deleting client never saw. The cost is that a
    # stale browser tab's delete fails loudly, which is the correct outcome
    # for a client acting on stale Library state.
    required = {"name", "kind", "reference_class", "description", "member_ids",
                "members", "usages"}
    # The intents are model-facing too, so a delete must confirm them whenever
    # the stored value has moved off its schema default; otherwise a tab that
    # loaded before someone changed conditioning intent deletes work it never
    # saw. Defaults stay optional so pre-intent clients keep working.
    for field, default in (("visual_intent", "preserve"),
                           ("audio_intent", "reference_characteristics")):
        if str(getattr(reference, field, default) or default) != default:
            required.add(field)
    expected = _require_expected(operation.get("expected"), required, "delete_reference")
    guarded = (required - {"members", "usages"}) | ({"visual_intent", "audio_intent"} & set(expected))
    _validate_reference_expected(reference, expected, guarded)
    # The cascade removes the members' content and every placement and Subject source
    # naming them, so the delete confirms all of that, not just the entity's fields:
    # re-applied after an unrelated commit it then still removes only what was shown.
    _validate_expected_members(reference, expected)
    removed_member_ids = {member.member_id for member in reference.members}
    _require_cascade_usages(expected, _reference_cascade_usages(
        project, removed_member_ids, {reference.reference_id}))
    project.references = [candidate for candidate in project.references if candidate is not reference]
    cascade = _reconcile_staged_reference_members(project, removed_member_ids,
                                                  {reference.reference_id})
    return reference, cascade


def _apply_create_reference_member(project: TimelineProject, operation: dict, *,
                                   member_id: str = "") -> ReferenceMember:
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    member = _member_from_fields(project, operation.get("fields"), member_id=member_id,
                                 order=len(reference.members))
    _require_prompt_handle_available(
        project, member.handle, "physical reference", member.member_id)
    reference.members.append(member)
    return member


def _apply_update_reference_member(project: TimelineProject, operation: dict) -> ReferenceMember:
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    member = _find_reference_member(reference, str(operation.get("member_id", "") or ""))
    fields = operation.get("fields")
    if not isinstance(fields, dict) or not fields:
        _mutation_error("update_member requires fields", 400, "invalid_reference_mutation")
    unknown = set(fields).difference(_REFERENCE_MEMBER_FIELDS)
    if unknown:
        _mutation_error(f"Unsupported member fields: {', '.join(sorted(unknown))}", 400, "invalid_reference_mutation")
    expected = _require_expected(operation.get("expected"), set(fields), "update_member")
    _validate_reference_member_expected(member, expected, fields.keys())
    prospective = member.to_dict()
    prospective.pop("member_id", None)
    prospective.pop("order", None)
    prospective.update(fields)
    replacement = _member_from_fields(
        project,
        prospective,
        member_id=member.member_id,
        order=member.order,
    )
    _require_prompt_handle_available(
        project, replacement.handle, "physical reference", member.member_id)
    member.asset_id = replacement.asset_id
    member.name = replacement.name
    member.handle = replacement.handle
    member.visual_intent = replacement.visual_intent
    member.audio_intent = replacement.audio_intent
    member.attachment_defaults = replacement.attachment_defaults
    member.disabled_capabilities = replacement.disabled_capabilities
    member.tags = replacement.tags
    member.prompt = replacement.prompt
    member.crop = replacement.crop
    member.source_start_sec = replacement.source_start_sec
    member.source_end_sec = replacement.source_end_sec
    return member


def _apply_materialize_reference_member_handle(
        project: TimelineProject, operation: dict) -> ReferenceMember:
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    member = _find_reference_member(reference, str(operation.get("member_id", "") or ""))
    expected = _require_expected(operation.get("expected"), {"handle"},
                                 "materialize_member_handle")
    _validate_reference_member_expected(member, expected, {"handle"})
    if member.handle:
        return member
    member.handle = _materialized_prompt_handle(
        project, operation.get("suggestion"), "physical reference",
        member.member_id)
    return member


def _apply_delete_reference_member(project: TimelineProject,
                                   operation: dict) -> tuple[ReferenceMember, dict]:
    """Delete one Library member; returns it and its staged-item cascade."""
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    member = _find_reference_member(reference, str(operation.get("member_id", "") or ""))
    # `name` is an additive suffix field.  Older clients may legitimately hold
    # an expected snapshot from before it existed; retain that compatibility
    # only while the stored suffix is still blank.
    required = _member_delete_required(member)
    expected = _require_expected(operation.get("expected"), required | {"usages"}, "delete_member")
    _validate_reference_member_expected(member, expected, required)
    _require_cascade_usages(expected, _reference_cascade_usages(project, {member.member_id}))
    reference.members = [candidate for candidate in reference.members if candidate is not member]
    for order, candidate in enumerate(reference.members):
        candidate.order = order
    cascade = _reconcile_staged_reference_members(project, {member.member_id})
    return member, cascade


def _apply_reorder_reference_members(project: TimelineProject, operation: dict) -> ReferenceEntity:
    reference = _find_reference(project, str(operation.get("reference_id", "") or ""))
    expected_ids = operation.get("expected_member_ids")
    desired_ids = operation.get("member_ids")
    if not isinstance(expected_ids, list) or not isinstance(desired_ids, list):
        _mutation_error("reorder_members requires expected_member_ids and member_ids", 400, "invalid_reference_mutation")
    current_ids = [member.member_id for member in reference.members]
    if current_ids != [str(member_id) for member_id in expected_ids]:
        _mutation_error("Reference member order changed", 409, "identity_mismatch")
    desired_ids = [str(member_id) for member_id in desired_ids]
    if len(desired_ids) != len(set(desired_ids)) or set(desired_ids) != set(current_ids):
        _mutation_error("Member order must be an exact permutation", 409, "reference_member_set_changed")
    by_id = {member.member_id: member for member in reference.members}
    reference.members = [by_id[member_id] for member_id in desired_ids]
    for order, member in enumerate(reference.members):
        member.order = order
    return reference


def _reference_recipe_value(field: dict, value):
    """Coerce one authored recipe value, or refuse it by name."""
    key, kind = field["key"], field["type"]
    label = f"Reference recipe field '{key}'"

    def bounded(number):
        low, high = field.get("min"), field.get("max")
        if (low is not None and number < low) or (high is not None and number > high):
            _mutation_error(f"{label} must be between {low} and {high}", 400, "invalid_reference_recipe")
        return number

    if kind == "enum":
        if value not in field["values"]:
            _mutation_error(f"{label} must be one of: {', '.join(field['values'])}", 400, "invalid_reference_recipe")
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            _mutation_error(f"{label} must be true or false", 400, "invalid_reference_recipe")
        return value
    if kind == "string":
        if not isinstance(value, str):
            _mutation_error(f"{label} must be text", 400, "invalid_reference_recipe")
        return value
    if kind in {"int", "number"}:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _mutation_error(f"{label} must be a number", 400, "invalid_reference_recipe")
        if kind == "number" and not math.isfinite(float(value)):
            _mutation_error(f"{label} must be a finite number", 400, "invalid_reference_recipe")
        return bounded(int(value) if kind == "int" else float(value))
    if kind in {"int_list", "int_pair"}:
        if not isinstance(value, list) or any(isinstance(entry, bool) or not isinstance(entry, int) for entry in value):
            _mutation_error(f"{label} must be a list of whole numbers", 400, "invalid_reference_recipe")
        if kind == "int_pair" and len(value) not in {0, 2}:
            _mutation_error(f"{label} must hold exactly two numbers", 400, "invalid_reference_recipe")
        return [bounded(entry) for entry in value]
    if kind in {"string_list", "output_list"}:
        if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
            _mutation_error(f"{label} must be a list of text values", 400, "invalid_reference_recipe")
        allowed = field.get("values")
        if allowed:
            unknown = [entry for entry in value if entry not in allowed]
            if unknown:
                _mutation_error(
                    f"{label} does not accept: {', '.join(sorted(unknown))}", 400, "invalid_reference_recipe",
                )
        return list(value)
    _mutation_error(f"{label} has an unsupported type", 400, "invalid_reference_recipe")


def _normalize_reference_recipe_section(values: dict, section: str) -> dict:
    """Validate one authored `hard`/`soft` block against the recipe schema.

    Unknown keys are refused rather than stored: a silently-kept typo reads as
    the assembler's default and produces a wrong render with no error anywhere.
    """
    schema = {
        field["key"]: field
        for field in REFERENCE_RECIPE_FIELDS
        if field["section"] == section
    }
    unknown = set(values).difference(schema)
    if unknown:
        _mutation_error(
            f"Unsupported recipe {section} settings: {', '.join(sorted(unknown))}",
            400,
            "invalid_reference_recipe",
        )
    return {key: _reference_recipe_value(schema[key], value) for key, value in values.items()}


def _normalize_custom_reference_recipe(fields: dict, *, recipe_id: str = "") -> dict:
    if not isinstance(fields, dict):
        _mutation_error("Reference recipe fields must be an object", 400, "invalid_reference_recipe")
    unknown = set(fields).difference({"id", "name", "media_kind", "hard", "soft"})
    if unknown:
        _mutation_error(f"Unsupported recipe fields: {', '.join(sorted(unknown))}", 400, "invalid_reference_recipe")
    name = str(fields.get("name", "") or "").strip()
    if not name:
        _mutation_error("Reference recipe name is required", 400, "invalid_reference_recipe")
    media_kind = str(fields.get("media_kind", "image") or "image")
    if media_kind not in {"image", "audio", "video"}:
        _mutation_error("Reference recipe media_kind must be image, video, or audio", 400, "invalid_reference_recipe")
    candidate_id = recipe_id or str(fields.get("id", "") or "").strip()
    if not candidate_id:
        candidate_id = f"custom:{uuid.uuid4().hex}"
    if candidate_id.casefold().startswith(REFERENCE_TAG_NAMESPACE):
        _mutation_error("Custom recipes cannot use the sonder: namespace", 400, "invalid_reference_recipe")
    hard = fields.get("hard", {})
    soft = fields.get("soft", {})
    if not isinstance(hard, dict) or not isinstance(soft, dict):
        _mutation_error("Reference recipe hard and soft settings must be objects", 400, "invalid_reference_recipe")
    return {
        "id": candidate_id,
        "name": name,
        "builtIn": False,
        "media_kind": media_kind,
        "hard": _normalize_reference_recipe_section(hard, "hard"),
        "soft": _normalize_reference_recipe_section(soft, "soft"),
    }


_REFERENCE_ROLE_FIELDS = {
    "role", "visual_intent", "audio_intent",
}


def _validate_reference_recipe_context(project: TimelineProject, recipe: dict) -> None:
    """Refuse unsupported authored Prompt Context declarations on save.

    Loaded saved/custom recipes remain byte-for-byte visible in the editor.  A
    user must remove or rebind unsupported values before the next recipe save;
    this is intentionally validation, not a load-time migration.
    """
    soft = recipe.get("soft") if isinstance(recipe.get("soft"), dict) else {}
    profile_keys = set(prompt_context.BUILTIN_PROFILES)
    for profile in project.prompt_context_profiles:
        if not isinstance(profile, dict):
            continue
        profile_keys.add(
            f"{profile.get('profile_id', '')}@{profile.get('version', '1')}")

    unknown_profiles = [str(value) for value in soft.get("compatible_profiles", [])
                        if str(value) not in profile_keys]
    if unknown_profiles:
        _mutation_error(
            f"Unsupported prompt formats: {', '.join(sorted(unknown_profiles))}",
            409, "unsupported_reference_recipe_context")
    capability_keys = set(prompt_context.reference_capability_catalog(
        soft.get("compatible_profiles"), profiles=project.prompt_context_profiles))
    unknown_capabilities = [
        str(value) for value in soft.get("exposed_capabilities", [])
        if str(value) not in capability_keys
    ]
    if unknown_capabilities:
        _mutation_error(
            f"Unsupported prompt parts: {', '.join(sorted(unknown_capabilities))}",
            409, "unsupported_reference_recipe_context")
    unknown_fields = [str(value) for value in soft.get("role_fields", [])
                      if str(value) not in _REFERENCE_ROLE_FIELDS]
    if unknown_fields:
        _mutation_error(
            f"Unsupported per-member options: {', '.join(sorted(unknown_fields))}",
            409, "unsupported_reference_recipe_context")


def _find_custom_reference_recipe(project: TimelineProject, recipe_id: str) -> tuple[int, dict]:
    for index, recipe in enumerate(project.reference_recipes):
        if isinstance(recipe, dict) and str(recipe.get("id", "") or "") == recipe_id:
            return index, recipe
    _mutation_error(f"Reference recipe not found: {recipe_id}", 404, "item_not_found")


def _validate_recipe_expected(recipe: dict, expected) -> None:
    required = {"id", "name", "media_kind", "hard", "soft"}
    expected = _require_expected(expected, required, "reference recipe mutation")
    for key in required:
        if not _expected_matches(recipe.get(key), expected.get(key)):
            _mutation_error("Reference recipe identity mismatch", 409, "identity_mismatch")


def _apply_delete_prompt_context_profile(project: TimelineProject, operation: dict) -> str:
    """Targeted, identity-checked delete of one custom prompt format.

    Delete used to happen by OMISSION from a whole-project PUT of the entire
    profile list, so a format created in another window — or by a concurrent
    `Save as custom…` — that this browser had never loaded was silently dropped
    by any delete.  Naming the single victim lets a concurrent create survive,
    and `expected` refuses a stale target rather than removing a format the
    author never saw.  Same shape as `delete_recipe`, the sibling
    project-durable custom catalog.

    The in-use refusal is unchanged and still authoritative: it is re-checked
    here so this route cannot become a way around it.
    """
    key = str(operation.get("profile_key", "") or "").strip()
    if not key:
        _mutation_error("delete_prompt_context_profile requires profile_key",
                        400, "invalid_prompt_context_profile")
    if key in prompt_context.BUILTIN_PROFILES:
        _mutation_error("Built-in prompt formats cannot be deleted",
                        409, "immutable_prompt_context_profile")
    index = next(
        (position for position, value in enumerate(project.prompt_context_profiles)
         if isinstance(value, dict) and prompt_context.profile_key(value) == key),
        -1)
    if index < 0:
        _mutation_error(f"Prompt format not found: {key}", 404, "item_not_found")
    # Compare against the NORMALIZED profile, which is the shape the catalog
    # served the author: a stored profile missing `version` reads as "1" there,
    # and comparing raw would refuse a caller that echoed back exactly what it
    # was given.
    current = prompt_context.normalize_profile(project.prompt_context_profiles[index])
    required = {"profile_id", "version", "name"}
    expected = _require_expected(operation.get("expected"), required,
                                 "prompt format deletion")
    for field in required:
        if not _expected_matches(current.get(field), expected.get(field)):
            _mutation_error("Prompt format identity mismatch", 409, "identity_mismatch")
    # Optional: the three fields above do not tell a format apart from one deleted
    # and re-created elsewhere under the same id, version and name with another
    # definition. Undo of a create sends the hash its create reply held, so it
    # deletes only the definition it made. Compared against the same normalized
    # profile (normalization is idempotent, so the hash survives a save and load).
    if "content_hash" in expected and not _expected_matches(
            current.get("content_hash"), expected.get("content_hash")):
        _mutation_error("Prompt format identity mismatch", 409, "identity_mismatch")
    usages = _prompt_context_profile_usages(project, key)
    if usages:
        exc = ProjectMutationRequestError(
            f"Prompt format {key} is still in use", 409,
            "prompt_context_profile_in_use")
        exc.usages = usages
        raise exc
    project.prompt_context_profiles.pop(index)
    return key


def _recollapse_prompt_channels(project: TimelineProject, from_template: dict,
                                to_template: dict) -> int:
    """Move every section in every scene onto a new channel template.

    Collapse-then-re-split, in both directions (see
    `prompt_payload.collapse_channels_for_template`). Returns the number of
    sections rewritten, for logging.
    """
    rewritten = 0
    from_keys = prompt_channel_templates.template_channel_keys(from_template)
    to_keys = prompt_channel_templates.template_channel_keys(to_template)
    for scene in getattr(project, "scenes", None) or []:
        for section in getattr(scene, "prompt_sections", None) or []:
            updated_docs = prompt_context.retarget_channel_documents(
                getattr(section, "channel_docs", {}), from_keys, to_keys)
            if prompt_context.content_hash(updated_docs) != prompt_context.content_hash(
                    getattr(section, "channel_docs", {})):
                section.channel_docs = updated_docs
                section._refresh_channel_mirrors()
                rewritten += 1
    return rewritten


def _recollapse_scene_globals(project: TimelineProject, from_template: dict,
                              to_template: dict) -> int:
    """Move every scene's GLOBAL channels onto a new template.

    Same collapse-then-re-split as the sections, but through the global view of
    each template — which is the whole template when global channels are on and
    the first channel alone when they are off. That is what makes toggling the
    flag reversible: turning it off folds the other channels into the single box
    under their own names, and turning it back on puts them where they were.
    """
    from_view = prompt_channel_templates.global_template_view(from_template)
    to_view = prompt_channel_templates.global_template_view(to_template)
    from_keys = prompt_channel_templates.template_channel_keys(from_view)
    to_keys = prompt_channel_templates.template_channel_keys(to_view)
    rewritten = 0
    for scene in getattr(project, "scenes", None) or []:
        updated_docs = prompt_context.retarget_channel_documents(
            getattr(scene, "global_channel_docs", {}), from_keys, to_keys)
        if prompt_context.content_hash(updated_docs) != prompt_context.content_hash(
                getattr(scene, "global_channel_docs", {})):
            scene.global_channel_docs = updated_docs
            scene.global_channels = prompt_context.channel_document_mirrors(updated_docs)
            scene._refresh_global_mirror()
            rewritten += 1
    return rewritten


# The two resolution failures a template switch legitimately repairs: the new
# template does not license the format, or the format is gone from the project.
# Every other failure is an authoring problem the author must be able to see and
# fix on the format itself.
_TEMPLATE_RELEASABLE_PROFILE_CODES = frozenset({
    "profile_template_incompatible", "unknown_profile",
})


def _release_incompatible_scene_profiles(project: TimelineProject,
                                         to_template: dict) -> int:
    """Drop a scene's explicit prompt format when the new template rejects it.

    A prompt format is only valid alongside a channel template it targets, so a
    template switch can strand an explicitly selected format. Leaving the stale
    pointer blocks every compile and enqueue for that scene with no in-product
    way back, since the picker renders the stranded option disabled. Falling
    back to the template default is the same thing an untouched scene does, and
    it happens inside the switch's single save so the pointer and the text can
    never disagree.
    """
    released = 0
    for scene in getattr(project, "scenes", None) or []:
        selected = str(getattr(scene, "prompt_context_profile_id", "") or "")
        if not selected:
            continue
        try:
            profile = prompt_context.resolve_profile(
                selected, template=to_template,
                custom_profiles=getattr(project, "prompt_context_profiles", []))
        except prompt_context.ProfileResolutionError as exc:
            # An unrelated resolution problem is not this transaction's to
            # repair, so match on the code rather than the exception type. A
            # format whose DECLARATION is invalid must KEEP its selection:
            # clearing it silently detaches every scene from a format the author
            # can still fix, and hides the authoring error behind a fallback
            # that looks like it worked.
            if exc.code not in _TEMPLATE_RELEASABLE_PROFILE_CODES:
                continue
            scene.prompt_context_profile_id = ""
            released += 1
            continue
        del profile
    return released


def _populated_channels(channels) -> dict:
    if not isinstance(channels, dict):
        return {}
    return {key: value for key, value in channels.items() if str(value or "").strip()}


def _reconcile_staged_reference_members(project: TimelineProject, removed_member_ids: set[str],
                                        removed_entity_ids: set[str] | None = None) -> dict:
    removed_entity_ids = {str(value) for value in (removed_entity_ids or set())}
    removed_member_ids = {str(value) for value in (removed_member_ids or set())}
    affected_scene_ids = []
    removed_item_ids = []
    thinned_item_ids = []
    # Per scene, because item ids are unique only within one: the editor paints
    # this cascade into the scenes it holds and checks its result against this
    # report (`web/js/scene_reference_geometry.js::plannedReferenceMemberCascade`
    # mirrors the decision). The flat keys above are kept for older readers.
    scenes = {}
    for scene in project.scenes:
        next_items = []
        changed = False
        scene_removed = []
        scene_thinned = []
        for item in getattr(scene, "reference_items", []) or []:
            if _staged_item_cascade_touches(item, removed_member_ids):
                kept = [member for member in item.members if member.get("member_id") not in removed_member_ids]
                changed = True
                if kept:
                    item.members = kept
                    thinned_item_ids.append(item.reference_item_id)
                    scene_thinned.append(item.reference_item_id)
                    next_items.append(item)
                else:
                    removed_item_ids.append(item.reference_item_id)
                    scene_removed.append(item.reference_item_id)
            else:
                next_items.append(item)
        if changed:
            scene.reference_items = next_items
            affected_scene_ids.append(scene.scene_id)
            scenes[scene.scene_id] = {
                "removed_reference_item_ids": scene_removed,
                "thinned_reference_item_ids": scene_thinned,
            }
    affected_identity_ids = []
    pruned_source_count = 0
    for unit in project.prompt_semantic_units or []:
        # The same predicate the delete guards count with, so what a delete
        # confirms is exactly what this prunes.
        if not _semantic_unit_cascade_touches(unit, removed_member_ids, removed_entity_ids):
            continue
        sources = unit.get("sources") if isinstance(unit.get("sources"), list) else []
        kept_sources = [source for source in sources if isinstance(source, dict)
                        and str(source.get("member_id") or "") not in removed_member_ids
                        and str(source.get("entity_id") or "") not in removed_entity_ids]
        changed = len(kept_sources) != len(sources)
        if changed:
            pruned_source_count += len(sources) - len(kept_sources)
            unit["sources"] = kept_sources
        voice = unit.get("voice") if isinstance(unit.get("voice"), dict) else {}
        if str(voice.get("member_id") or "") in removed_member_ids:
            # Temporary cleanup companion to normalize_semantic_unit's legacy
            # preservation. Remove with that tolerance once no circulating
            # project still carries the retired binding.
            unit.pop("voice", None)
            changed = True
        if changed:
            affected_identity_ids.append(str(unit.get("semantic_unit_id") or ""))
    return {
        "affected_scene_ids": affected_scene_ids,
        "removed_reference_item_ids": removed_item_ids,
        "thinned_reference_item_ids": thinned_item_ids,
        "scenes": scenes,
        "affected_prompt_identity_ids": affected_identity_ids,
        "pruned_prompt_identity_sources": pruned_source_count,
    }


def _apply_reference_mutation_operations(project: TimelineProject, operations: list) -> dict:
    results = []
    # Ids a delete earlier in this batch retired. A client-minted create may not
    # reuse one (`_client_library_id` says why).
    retired: set[str] = set()
    for operation in operations:
        if not isinstance(operation, dict):
            _mutation_error("Reference operation must be an object", 400, "invalid_reference_mutation")
        op_type = str(operation.get("type", "") or "")
        if op_type == "create_reference":
            reference_id = _client_library_id(
                operation.get("reference_id"),
                {reference.reference_id for reference in project.references} | retired,
                "Reference")
            reference = _apply_create_reference(project, operation.get("fields"),
                                                reference_id=reference_id)
            results.append({"type": op_type, "reference_id": reference.reference_id})
        elif op_type == "update_reference":
            reference = _apply_update_reference(project, operation)
            results.append({"type": op_type, "reference_id": reference.reference_id})
        elif op_type == "delete_reference":
            # `cascade` reports what the delete did to staged items, per scene,
            # so the editor can check its own copy instead of re-reading scenes.
            reference, cascade = _apply_delete_reference(project, operation)
            retired.add(reference.reference_id)
            retired.update(member.member_id for member in reference.members)
            results.append({"type": op_type, "reference_id": reference.reference_id,
                            "cascade": cascade})
        elif op_type == "create_member":
            # Member ids are unique project-wide, so an id another Reference
            # holds is taken too.
            member_id = _client_library_id(
                operation.get("member_id"),
                {member.member_id for reference in project.references
                 for member in reference.members} | retired,
                "Reference member")
            member = _apply_create_reference_member(project, operation, member_id=member_id)
            results.append({
                "type": op_type,
                "reference_id": str(operation.get("reference_id", "") or ""),
                "member_id": member.member_id,
            })
        elif op_type == "update_member":
            member = _apply_update_reference_member(project, operation)
            results.append({"type": op_type,
                            "reference_id": str(operation.get("reference_id", "") or ""),
                            "member_id": member.member_id})
        elif op_type == "materialize_member_handle":
            member = _apply_materialize_reference_member_handle(project, operation)
            results.append({"type": op_type, "member_id": member.member_id,
                            "handle": member.handle})
        elif op_type == "delete_member":
            member, cascade = _apply_delete_reference_member(project, operation)
            retired.add(member.member_id)
            results.append({"type": op_type,
                            "reference_id": str(operation.get("reference_id", "") or ""),
                            "member_id": member.member_id, "cascade": cascade})
        elif op_type == "reorder_members":
            reference = _apply_reorder_reference_members(project, operation)
            results.append({"type": op_type, "reference_id": reference.reference_id})
        elif op_type == "create_recipe":
            fields = operation.get("fields")
            supplied = fields.get("id") if isinstance(fields, dict) else None
            recipe = _normalize_custom_reference_recipe(fields)
            _validate_reference_recipe_context(project, recipe)
            taken = {
                str(candidate.get("id", "") or "")
                for candidate in project.reference_recipes if isinstance(candidate, dict)
            }
            taken.update(str(preset["id"]) for preset in ALL_REFERENCE_RECIPE_PRESETS)
            taken |= retired
            # A lane can still name a deleted recipe (the Lane Setup delete
            # detaches only the current lane), and a reused id would silently
            # re-link it.
            taken.update(
                str(getattr(lane_recipe, "recipe_id", "") or "")
                for scene in project.scenes
                for lane_recipe in getattr(scene, "reference_lane_recipes", []) or [])
            taken.discard("")
            if supplied not in (None, ""):
                # Validated here and never inside
                # `_normalize_custom_reference_recipe`, which `update_recipe`
                # also runs on the STORED id.
                recipe["id"] = _client_library_id(
                    supplied, taken, "Reference recipe", pattern=_CLIENT_RECIPE_ID_PATTERN)
            else:
                # A server-minted id is still re-minted on a collision: no
                # caller holds it yet.
                while recipe["id"] in taken:
                    recipe["id"] = f"custom:{uuid.uuid4().hex}"
            project.reference_recipes.append(recipe)
            results.append({"type": op_type, "recipe_id": recipe["id"]})
        elif op_type == "update_recipe":
            recipe_id = str(operation.get("recipe_id", "") or "")
            index, current = _find_custom_reference_recipe(project, recipe_id)
            _validate_recipe_expected(current, operation.get("expected"))
            fields = dict(current)
            fields.pop("builtIn", None)
            fields.update(operation.get("fields") if isinstance(operation.get("fields"), dict) else {})
            fields["id"] = recipe_id
            recipe = _normalize_custom_reference_recipe(fields, recipe_id=recipe_id)
            _validate_reference_recipe_context(project, recipe)
            project.reference_recipes[index] = recipe
            results.append({"type": op_type, "recipe_id": recipe_id})
        elif op_type == "delete_recipe":
            recipe_id = str(operation.get("recipe_id", "") or "")
            index, current = _find_custom_reference_recipe(project, recipe_id)
            _validate_recipe_expected(current, operation.get("expected"))
            project.reference_recipes.pop(index)
            retired.add(recipe_id)
            results.append({"type": op_type, "recipe_id": recipe_id})
        elif op_type == "delete_prompt_context_profile":
            profile_key = _apply_delete_prompt_context_profile(project, operation)
            results.append({"type": op_type, "profile_key": profile_key})
        else:
            _mutation_error(f"Unsupported reference operation: {op_type}", 400, "unsupported_reference_mutation")
    return {
        "status": "ok",
        "operation_count": len(operations),
        "results": results,
        **_references_payload(project),
    }


def _apply_reference_mutations_sync(request: web.Request, operations: list) -> tuple[TimelineProject, dict]:
    """Commit one Reference batch through the registered helper, identity-addressed:
    every operation names its target by id and checks its `expected` prior values on
    each attempt's document, so a re-application after a save conflict acts only on
    what the caller confirmed. Each attempt gets its own copy of the operations."""
    def apply(project: TimelineProject) -> tuple[bool, dict]:
        # Every operation writes, so an applied batch always saves (as it always has).
        return True, _apply_reference_mutation_operations(project, copy.deepcopy(operations))

    project, payload = _commit_registered_write(
        request, "POST /sonder-editor/project/{project_id}/references/mutations", apply)
    payload.update(_references_payload(project))
    return project, payload


def _remove_reference_members_for_assets(project: TimelineProject, asset_ids: set[str]) -> dict:
    removed = []
    affected_reference_ids = []
    for reference in project.references:
        kept = []
        reference_removed = []
        for member in reference.members:
            if member.asset_id in asset_ids:
                reference_removed.append(member)
            else:
                kept.append(member)
        if reference_removed:
            reference.members = kept
            for order, member in enumerate(reference.members):
                member.order = order
            affected_reference_ids.append(reference.reference_id)
            removed.extend({
                "reference_id": reference.reference_id,
                "member_id": member.member_id,
                "asset_id": member.asset_id,
            } for member in reference_removed)
    reconciliation = _reconcile_staged_reference_members(
        project,
        {entry["member_id"] for entry in removed},
    )
    return {
        "reference_members_removed": len(removed),
        "affected_reference_ids": affected_reference_ids,
        "removed_reference_members": removed,
        **reconciliation,
    }


def _asset_abspath(project: TimelineProject, asset: Asset) -> str:
    asset_path = getattr(asset, "path", "") or ""
    if not asset_path:
        return ""
    normalized = str(asset_path).replace("\\", "/").strip("/")
    if not normalized.startswith("media/"):
        log_path_quarantine(
            purpose=f"asset source {getattr(asset, 'asset_id', '') or '(unknown)'}",
            path=asset_path,
            root=getattr(project, "project_dir", "") or "",
            reason="asset source outside project media directory",
        )
        return ""
    return project_media_path(
        project,
        normalized,
        purpose=f"asset source {getattr(asset, 'asset_id', '') or '(unknown)'}",
    )


def _asset_missing(project: TimelineProject, asset: Asset) -> bool:
    source_path = _asset_abspath(project, asset)
    return not source_path or not os.path.isfile(source_path)


def _require_asset_media_source(project: TimelineProject, asset: Asset, *, operation: str) -> str:
    source_path = _asset_abspath(project, asset)
    if not source_path:
        asset_id = getattr(asset, "asset_id", "") or "(unknown)"
        raise ValueError(f"{operation} requires asset source under project media: {asset_id}")
    return source_path


def _require_asset_media_sources(project: TimelineProject, assets, *, operation: str) -> None:
    for asset in assets:
        _require_asset_media_source(project, asset, operation=operation)


def _normalize_project_relpath(path: str) -> str:
    return str(path or "").replace("\\", "/").strip("/")


def _media_probe_signature_from_stat(stat_result) -> str:
    try:
        return f"{stat_result.st_size}:{stat_result.st_mtime_ns}"
    except Exception:
        return ""


def _snapshot_files_under(root_dir: str, rel_prefix: str = "") -> dict[str, dict]:
    trust_links = external_links.is_enabled()
    root_dir = os.path.abspath(root_dir) if trust_links else os.path.realpath(root_dir)
    if not os.path.isdir(root_dir):
        return {}
    root_anchor = root_dir

    root_rel = _normalize_project_relpath(rel_prefix)
    snapshot: dict[str, dict] = {}
    stack = [(root_dir, root_rel)]
    visited_real_dirs: set[str] = set()
    while stack:
        current_dir, current_rel = stack.pop()
        if trust_links:
            try:
                current_real = os.path.normcase(os.path.realpath(current_dir))
            except OSError:
                continue
            if current_real in visited_real_dirs:
                continue
            visited_real_dirs.add(current_real)
        try:
            with os.scandir(current_dir) as scan:
                for entry in scan:
                    rel_path = _normalize_project_relpath(os.path.join(current_rel, entry.name))
                    try:
                        # Direct browser uploads stage beside their final destination so
                        # the publish rename stays on one physical volume. Permanent
                        # asset deletion stages the same way, so a refused commit can put
                        # the media back. Both reserved directories are transactional
                        # state, never project media.
                        if entry.name in (UPLOAD_STAGING_DIRNAME, TRASH_STAGING_DIRNAME):
                            continue
                        try:
                            if entry.is_symlink() and not trust_links:
                                log_path_quarantine(
                                    purpose="media snapshot",
                                    path=rel_path,
                                    root=root_anchor,
                                    reason="symlink skipped",
                                )
                                continue
                        except (AttributeError, OSError):
                            continue
                        if entry.is_dir(follow_symlinks=trust_links):
                            if not _security_path_within(root_anchor, entry.path):
                                log_path_quarantine(
                                    purpose="media snapshot",
                                    path=rel_path,
                                    root=root_anchor,
                                    reason="directory escapes root",
                                )
                                continue
                            if trust_links:
                                try:
                                    child_real = os.path.normcase(os.path.realpath(entry.path))
                                except OSError:
                                    continue
                                if child_real in visited_real_dirs:
                                    logger.debug("Skipping already-visited linked media directory: %s", entry.path)
                                    continue
                            stack.append((entry.path, rel_path))
                            continue
                        if not entry.is_file(follow_symlinks=trust_links):
                            continue
                        if not _security_path_within(root_anchor, entry.path):
                            log_path_quarantine(
                                purpose="media snapshot",
                                path=rel_path,
                                root=root_anchor,
                                reason="file escapes root",
                            )
                            continue
                        stat_result = entry.stat(follow_symlinks=trust_links)
                    except OSError:
                        continue
                    snapshot[rel_path] = {
                        "path": entry.path,
                        "size": int(getattr(stat_result, "st_size", 0) or 0),
                        "signature": _media_probe_signature_from_stat(stat_result),
                    }
        except OSError:
            continue
    return snapshot


def _project_media_snapshot(project: TimelineProject) -> dict[str, dict]:
    media_dir = project_media_root(project, must_exist=True)
    return _snapshot_files_under(media_dir, "media") if media_dir else {}


def _project_thumbnail_snapshot(project: TimelineProject) -> dict[str, dict]:
    cache_dir = resolve_project_path(project, os.path.join("cache", "thumbnails"), purpose="thumbnail cache root", must_exist=True)
    return _snapshot_files_under(cache_dir) if cache_dir else {}


def _project_asset_for_source_path(project: TimelineProject, source_path: str) -> Asset | None:
    normalized = _normalize_project_relpath(source_path)
    if not normalized.startswith("media/"):
        return None
    direct = project.asset_for_source_path(source_path)
    if direct is not None:
        return direct
    abs_source = project_media_path(project, source_path, purpose="asset lookup", log=False)
    if not abs_source:
        return None
    for asset in getattr(project, "assets", []) or []:
        asset_path = getattr(asset, "path", "") or ""
        if not _normalize_project_relpath(asset_path).startswith("media/"):
            continue
        if _normalize_project_relpath(asset_path) == normalized:
            return asset
        try:
            asset_abs = _asset_abspath(project, asset)
            if asset_abs and abs_source and os.path.normcase(asset_abs) == os.path.normcase(abs_source):
                return asset
        except Exception:
            continue
    return None


def _extract_frame_source(project: TimelineProject, body: dict) -> tuple[str, str]:
    asset_id = str(body.get("asset_id") or "").strip()
    if asset_id:
        try:
            asset_id = _safe_route_token(asset_id, "asset id")
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        asset = project.get_asset(asset_id)
        if not asset:
            raise FileNotFoundError(f"Asset not found: {asset_id}")
    else:
        raw_source_path = str(body.get("source_path") or "")
        if not raw_source_path:
            raise ValueError("asset_id or source_path is required")
        try:
            source_rel_path = normalize_project_relative_path(raw_source_path)
        except PathSecurityError as exc:
            raise ValueError(f"Invalid source_path: {exc}") from exc
        asset = next(
            (
                item for item in getattr(project, "assets", []) or []
                if _normalize_project_relpath(getattr(item, "path", "") or "") == source_rel_path
            ),
            None,
        )
        if not asset:
            raise ValueError("source_path is not a registered project asset")

    if getattr(asset, "asset_type", "") != "video":
        raise ValueError("Frame extraction requires a video asset")
    abs_path = _asset_abspath(project, asset)
    if not abs_path or not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Source file not found: {getattr(asset, 'path', '') or asset_id}")
    return getattr(asset, "path", "") or "", abs_path


def _asset_summary_and_revision(asset: Asset, params: dict | None = None) -> tuple[dict, str]:
    """The asset's ``generation_summary`` and ``provenance_revision``, as listed.

    ``params`` defaults to the backing value, so it never hydrates. With a stored
    descriptor the revision names the descriptor, not the params, and the two
    spellings agree.
    """
    from .project_storage import generation_summary, INLINE_GENERATION_PARAM_KEYS, provenance_revision
    if params is None:
        params = asset.generation_params_for_storage
    summary = {**{key: value for key, value in params.items() if key in INLINE_GENERATION_PARAM_KEYS}, **(
        dict(getattr(asset, "_generation_summary", {}))
        if getattr(asset, "_generation_unhydrated", False) else generation_summary(params))}
    descriptor = getattr(asset, "_generation_descriptor", None)
    return summary, provenance_revision(params, summary, descriptor)


def _asset_payload(
    project: TimelineProject,
    asset: Asset,
    *,
    lean: bool = False,
    media_snapshot: dict[str, dict] | None = None,
    thumbnail_snapshot: dict[str, dict] | None = None,
    proxy_states: dict[str, dict] | None = None,
) -> dict:
    from .project_storage import has_generation_provenance
    payload = asset.to_dict(include_provenance=not lean)
    # Lets the gallery skip a detail request for an asset with nothing to show. Reads the
    # descriptor and backing value only, so a lean list still never hydrates.
    payload["has_provenance"] = has_generation_provenance(asset)
    params = payload.pop("generation_params", {})
    if not lean:
        payload["generation_params"] = params
    payload["generation_summary"], payload["provenance_revision"] = _asset_summary_and_revision(asset, params)
    source_path = _asset_abspath(project, asset)
    source_rel = _normalize_project_relpath(getattr(asset, "path", "") or "")
    cache_key = _asset_cache_key(project, asset)
    thumb_path = _asset_thumbnail_path(project, asset) if cache_key else ""
    thumb_key = _normalize_project_relpath(f"{cache_key}.png") if cache_key else ""
    payload["has_thumbnail"] = (
        bool(thumb_key) and thumb_key in thumbnail_snapshot
        if thumbnail_snapshot is not None
        else bool(thumb_path) and os.path.isfile(thumb_path)
    )
    if media_snapshot is not None and source_rel.startswith("media/"):
        source_info = media_snapshot.get(source_rel)
        payload["missing"] = source_info is None
        payload["size_bytes"] = int(source_info.get("size", 0)) if source_info else 0
    else:
        payload["missing"] = _asset_missing(project, asset)
        payload["size_bytes"] = _asset_file_size(source_path) if source_path else 0
    payload["trashed_at"] = getattr(asset, "trashed_at", "") or ""
    payload["extension"] = os.path.splitext(getattr(asset, "path", "") or "")[1].lower()
    if asset.asset_type == "video":
        if proxy_states is None:
            proxy_states = _proxy_states(project, [asset])
        if asset.asset_id in proxy_states:
            payload["proxy"] = proxy_states[asset.asset_id]
    return payload


def _proxy_states(project: TimelineProject, assets) -> dict[str, dict]:
    """Proxy decision and state of the video assets, from one listing of the project's
    proxy folder (``proxy_media``). Reads the inline params only, so nothing hydrates."""
    entries = [
        (asset.asset_id, asset.inline_generation_params,
         os.path.splitext(getattr(asset, "path", "") or "")[1].lower())
        for asset in assets if asset.asset_type == "video"
    ]
    if not entries:
        return {}
    try:
        return proxy_media.worker().states(project.project_dir, entries,
                                           settings=proxy_media.resolve_settings(project.metadata))
    except Exception:
        logger.warning("Proxy states unavailable", exc_info=True)
        return {}


def _committed_asset_records(project: TimelineProject, asset_ids) -> list[dict]:
    """What Trash and Restore committed for ``asset_ids``, as the committed project holds it.

    Trash and Restore answer with these (write pipeline Phase 2), so the gallery folds
    the server's own values in and the editor adopts its write instead of re-reading:
    a bulk answer used to carry ids only and the host made the fields up. Only the
    fields those writes change, and the asset's name, read from the document: no file
    stat or proxy listing, because a bulk answer can name the whole gallery.
    """
    by_id = {asset.asset_id: asset for asset in project.assets}
    records = []
    for asset_id in dict.fromkeys(str(value) for value in asset_ids or []):
        asset = by_id.get(asset_id)
        if asset is not None:
            records.append({
                "asset_id": asset.asset_id,
                "name": asset.name,
                "folder": _normalize_asset_folder(asset.folder),
                "favorite": bool(asset.favorite),
                "trashed_at": asset.trashed_at or "",
                "trash_previous_folder": asset.trash_previous_folder or "",
            })
    return records


def _asset_payloads(project: TimelineProject, assets) -> list[dict]:
    media_snapshot = _project_media_snapshot(project)
    thumbnail_snapshot = _project_thumbnail_snapshot(project)
    assets = list(assets)
    proxy_states = _proxy_states(project, assets)
    return [
        _asset_payload(
            project,
            asset,
            lean=True,
            media_snapshot=media_snapshot,
            thumbnail_snapshot=thumbnail_snapshot,
            proxy_states=proxy_states,
        )
        for asset in assets
    ]


def _extract_embedded_workflow(project: TimelineProject, asset: Asset):
    # One reader for embedded workflows: media_helpers owns the PNG, ffprobe
    # and ffmetadata paths and their UTF-8 decoding. The route kept a
    # line-for-line copy until Phase 4 (2026-11), which is why a fix to one
    # never reached the other.
    path = _asset_abspath(project, asset)
    if not path or not os.path.isfile(path):
        return None
    return extract_embedded_workflow_metadata(path)


def _get_audio_duration(filepath: str) -> float:
    """Get audio duration in seconds using the centralized media probe."""
    try:
        duration = float(probe_audio_duration(filepath) or 0.0)
        if duration > 0:
            logger.info("Audio duration: %.2fs (%s)", duration, os.path.basename(filepath))
            return duration
    except Exception as e:
        logger.debug("audio duration probe failed for %s: %s", filepath, e)
    logger.warning("All audio duration methods failed for %s", filepath)
    return 0.0


def _video_has_audio(filepath: str) -> bool:
    """Check if a video file contains an audio stream using the centralized media probe."""
    try:
        return bool(probe_media_has_audio(filepath))
    except Exception as e:
        logger.debug("audio stream probe failed for %s: %s", filepath, e)
        return False

def _get_ffmpeg() -> str:
    return get_ffmpeg_path()


def _read_image_size(image_path: str) -> tuple[int, int] | None:
    try:
        from PIL import Image
        with Image.open(image_path) as img:
            return img.size
    except Exception:
        try:
            import cv2
            img = cv2.imread(image_path)
            if img is None:
                return None
            h, w = img.shape[:2]
            return w, h
        except Exception:
            return None


def _extract_video_frame_ffmpeg(video_path: str, frame_index: int, output_path: str) -> tuple[int, int] | None:
    try:
        frame_rgb = decode_video_frame(video_path, frame_index)
        if frame_rgb is None:
            return None
        write_png(output_path, frame_rgb)
        h, w = frame_rgb.shape[:2]
        return (w, h)
    except Exception as e:
        logger.warning("ffmpeg frame extraction failed for %s: %s", video_path, e)
        return None


def _extract_audio_from_video(video_path: str, output_path: str) -> bool:
    """Extract audio track from video file as WAV."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    # Method 1: ffmpeg
    try:
        import subprocess
        ffmpeg = _get_ffmpeg()
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", video_path, "-vn",
             "-acodec", "pcm_f32le", "-rf64", "auto", output_path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if result.returncode == 0 and os.path.isfile(output_path):
            logger.info("Extracted audio from video via ffmpeg: %s", os.path.basename(video_path))
            return True
        summary = _summarize_ffmpeg_stderr(result.stderr)
        if _ffmpeg_no_audio_stderr(result.stderr):
            logger.debug("No embedded audio stream found in %s: %s", os.path.basename(video_path), summary)
        else:
            _warn_once(
                ("ffmpeg-audio-extract", result.returncode, summary),
                "ffmpeg audio extraction failed for %s (exit %d): %s",
                os.path.basename(video_path),
                result.returncode,
                summary,
            )
    except Exception as e:
        _warn_once(
            ("ffmpeg-audio-extract-exception", type(e).__name__, str(e)),
            "ffmpeg audio extraction failed for %s: %s",
            os.path.basename(video_path),
            e,
        )

    return False


def _extraction_identity(video: Asset) -> dict:
    """The video media a derived audio file is extracted from, named into its path.

    Stable fields only: Save Video registers a take before its probe signature
    is known, and sync fills that in later. A replacement, or a sync that sees a
    different frame count, marks the video replaced and so ends restoration;
    `_derived_audio_digest` adds `media_replaced_at`, so a video replaced through
    Sonder (which keeps its `asset_id`) names a new family.
    """
    return {"asset_id": video.asset_id, "path": str(video.path or "").replace("\\", "/"),
            "frame_count": int(getattr(video, "frame_count", 0) or 0),
            "duration_sec": float(getattr(video, "duration_sec", 0.0) or 0.0)}


def _derived_audio_digest(video: Asset, video_signature: str) -> str:
    """The name family's digest: the video's identity, `media_replaced_at`, and the
    video FILE's signature as it is on disk now (``video_signature``, read at
    extraction time, never the recorded field). A file overwritten outside Sonder at
    the same length keeps every recorded field, so only the live signature tells its
    audio apart; such a video is extracted again, once."""
    identity = {**_extraction_identity(video),
                "media_replaced_at": str(getattr(video, "media_replaced_at", "") or ""),
                "video_signature": str(video_signature or "")}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class DerivedAudio:
    """What `_prepare_video_audio_asset` made of a video's embedded audio.

    ``kind`` is one of:

    - ``"reused"``: ``asset`` is an audio asset already in the project, from this
      video's name family, whose file still matches its record;
    - ``"extracted"``: ``asset`` is a new candidate, not yet added to the project;
      its file is published and in the ledger;
    - ``"invalid_duration"``: ``asset`` (reused or a new candidate) has no whole
      timeline frame at the scene's rate; a new candidate's file is in the ledger,
      so the cleanup removes it;
    - ``"no_audio"``: nothing could be extracted (no stream, ffmpeg or the probe
      failed, or the video file is missing); ``asset`` is None.
    """
    kind: str
    asset: Asset | None = None


def _derived_audio_family(asset_key: str, digest: str):
    """`media/{key}_audio_{digest}-{8 hex}.wav`, compared after `normcase`."""
    prefix = os.path.normcase(f"media/{asset_key}_audio_{digest}-")
    suffix = os.path.normcase(".wav")
    return re.compile(re.escape(prefix) + "[0-9a-f]{8}" + re.escape(suffix))


def _reusable_derived_audio(project: TimelineProject, asset_key: str, digest: str) -> Asset | None:
    """The first audio asset of this video's name family whose file is on disk with the
    non-empty signature its record holds, in sorted path order. Nothing outside the
    family is ever reused: media sync turns any file in `media/` into a record carrying
    the file's current signature, so "a record at the path" proves nothing about what
    produced it."""
    family = _derived_audio_family(asset_key, digest)
    candidates = []
    for candidate in project.assets:
        if candidate.asset_type != "audio" or getattr(candidate, "trashed_at", ""):
            continue
        normalized = os.path.normcase(_normalize_project_relpath(getattr(candidate, "path", "") or ""))
        if family.fullmatch(normalized):
            candidates.append((normalized, candidate))
    for _normalized, candidate in sorted(candidates, key=lambda entry: entry[0]):
        recorded = str(getattr(candidate, "media_probe_signature", "") or "")
        path = _asset_abspath(project, candidate)
        if recorded and path and os.path.isfile(path) and _media_probe_signature(path) == recorded:
            return candidate
    return None


def _derived_audio_destination(project: TimelineProject, asset_key: str,
                               digest: str) -> tuple[str, str]:
    """A fresh name in the family: free in the loaded project and on disk
    (`_unique_import_destination`'s rule)."""
    known = {os.path.normcase(_normalize_project_relpath(getattr(asset, "path", "") or ""))
             for asset in project.assets}
    for _attempt in range(128):
        rel_path = os.path.join("media", f"{asset_key}_audio_{digest}-{uuid.uuid4().hex[:8]}.wav")
        abs_path = resolve_project_path(project, rel_path, purpose="derived audio path")
        if (abs_path and os.path.normcase(_normalize_project_relpath(rel_path)) not in known
                and not os.path.lexists(abs_path)):
            return rel_path, abs_path
    raise RuntimeError("Could not allocate a unique derived audio path")


def _prepare_video_audio_asset(project: TimelineProject, asset: Asset, fps: float) -> DerivedAudio:
    """A video asset's embedded audio as a derived audio asset (`DerivedAudio`).

    Shared by dual-drop clip creation, audio-only video drops and take restoration.
    It never adds the asset: each caller adds an ``"extracted"`` candidate only when
    it places a track. Blocking (ffmpeg/ffprobe) -- never call it from a route handler.

    1. Reuse: only this video's name family, ``media/{key}_audio_{digest}-{8 hex}.wav``,
       whose digest covers the source identity (`_derived_audio_digest`), and only a
       file that still matches its record (`_reusable_derived_audio`). A legacy
       ``{key}_audio.wav`` or an unsuffixed bound name is never reused, so a video
       extracted under one is extracted again, once.
    2. Otherwise extract into an upload-staging file (`owned_staging_file`: media sync
       skips it, the stale-part sweep leaves it alone, it is removed however this
       ends), probe the duration there, check the video did not change meanwhile
       (409 `source_changed`), then publish with `atomic_replace` under a fresh name
       in the family and record the file in the derived-media ledger.

    The ledger (`derived_media`) is checked before any work: there is none outside
    `_apply_scene_mutations_sync`, and a publish nobody cleans up is a bug, so this
    raises `RuntimeError`. Only ffmpeg, probe and missing-file failures become
    ``"no_audio"``; a refusal or a `RuntimeError` propagates, and no caller swallows
    it. A staging or publish `OSError` or `UploadRequestError` becomes the coded,
    path-free `500 derived_audio_publish_failed` (nothing was committed), never a
    `FileNotFoundError` the handler would answer as a 404 carrying absolute paths.

    Runs on the PROJECT pool, inside the batch's apply: its result feeds the same
    compare-and-swap, so it cannot be split off without splitting the commit. That is
    the one place project threads carry ffmpeg work, and `durable_rules` bounds it to
    one media-I/O create per batch -- which is what keeps the pool's sizing reasoning
    about lock contention rather than encode time.

    Residuals: a crash between the publish and the commit leaves a suffixed, unowned
    file that the next sync adopts (its content is the right audio, from this code).
    A sync that scanned the published file before the cleanup unlinked it records an
    asset that then reads as Missing: neither side holds the lock across its check and
    its unlink, the same as `_commit_derived_image`.
    """
    published = derived_media.current_ledger()
    asset_key = _asset_storage_key(project, asset, purpose="derived audio asset id")
    if not asset_key:
        return DerivedAudio("no_audio")
    video_path = _asset_abspath(project, asset)
    if not video_path or not os.path.isfile(video_path):
        return DerivedAudio("no_audio")
    # The family is named for the video file as it is now (`_derived_audio_digest`).
    source_signature = _media_probe_signature(video_path)
    digest = _derived_audio_digest(asset, source_signature)

    def classified(audio: Asset) -> str:
        if _valid_audio_duration_frames(audio, fps) <= 0:
            return "invalid_duration"
        return "reused" if any(audio is existing for existing in project.assets) else "extracted"

    reused = _reusable_derived_audio(project, asset_key, digest)
    if reused is not None:
        return DerivedAudio(classified(reused), reused)

    probe_path = resolve_project_path(project, os.path.join("media", f"{asset_key}_audio.wav"),
                                      purpose="derived audio path")
    if not probe_path:
        return DerivedAudio("no_audio")
    try:
        return _extract_and_publish_derived_audio(
            project, asset, fps, asset_key, digest, video_path, probe_path, source_signature,
            published, classified)
    except (OSError, UploadRequestError) as exc:
        logger.warning("Could not save the audio extracted from %s: %s", asset.asset_id, exc)
        _mutation_error("Could not save the audio extracted from the video, so nothing was "
                        "changed. Try again.", 500, "derived_audio_publish_failed")


def _extract_and_publish_derived_audio(project, asset, fps, asset_key, digest, video_path,
                                       probe_path, source_signature, published,
                                       classified) -> DerivedAudio:
    """`_prepare_video_audio_asset`'s step 2: extract into staging, probe, check the
    source, publish under a fresh family name and record it in the ledger."""
    with owned_staging_file(os.path.dirname(probe_path), f"{asset_key}_audio.wav") as staged_path:
        if not _extract_audio_from_video(video_path, staged_path):
            return DerivedAudio("no_audio")
        if not os.path.isfile(staged_path) or os.path.getsize(staged_path) <= 1024:
            return DerivedAudio("no_audio")
        audio_dur = _get_audio_duration(staged_path)
        if not audio_dur or audio_dur <= 0:
            return DerivedAudio("no_audio")
        if _media_probe_signature(video_path) != source_signature:
            _mutation_error("The video changed while its audio was extracted. Try again.",
                            409, "source_changed")
        rel_path, abs_path = _derived_audio_destination(project, asset_key, digest)
        atomic_replace(staged_path, abs_path)
        signature = _media_probe_signature(abs_path)
        published.append(derived_media.PublishedFile(
            project_dir=str(project.project_dir or ""), rel_path=rel_path,
            abs_path=abs_path, signature=signature))
    candidate = Asset(
        name=f"{asset.name} (audio)",
        asset_type="audio",
        path=rel_path,
        duration_sec=audio_dur,
        duration_checked=True,
        media_probe_signature=signature,
    )
    return DerivedAudio(classified(candidate), candidate)


def _add_derived_audio(project: TimelineProject, outcome: DerivedAudio) -> None:
    """Add an extracted candidate the caller is placing; by identity, never `in`
    (`Asset` equality hydrates provenance)."""
    audio = outcome.asset
    if audio is not None and not any(audio is existing for existing in project.assets):
        project.add_asset(audio)


# `_apply_scene_mutations_sync` returns the committed derived files' thumbnails to
# write, `(asset_id, abs_path, signature)`, under this payload key; the handler pops
# it before the reply.
DERIVED_THUMBNAILS_KEY = "_derived_thumbnails"


def _discard_unreferenced_files(project_dir: str, paths, *,
                                committed: TimelineProject | None = None) -> None:
    """Remove each published file, ``(rel_path, abs_path)``, that no asset references.

    Decided by the PATH (`durable_rules`: media moved aside for a mutation): the
    committed document (``committed``) answers when the commit succeeded, otherwise one
    fresh `load_project`. "Referenced" is `_project_asset_for_source_path` (normcase
    absolute), so a record under another spelling or case keeps its file. When the load
    fails every file is kept and a warning logged: an orphan the next sync adopts is
    recoverable, a deleted file the document names is not.

    Used by the scene batch's derived-media ledger, `_commit_derived_image` and
    `_commit_staged_registrations` (import, Add to Gallery).
    """
    paths = [(rel_path, abs_path) for rel_path, abs_path in paths or () if abs_path]
    if not paths:
        return
    project = committed
    if project is None:
        try:
            project = load_project(project_dir)
        except Exception:
            logger.warning("Could not check %d published file(s) against the project; kept",
                           len(paths), exc_info=True)
            return
    for rel_path, abs_path in paths:
        try:
            if _project_asset_for_source_path(project, rel_path) is not None:
                continue
            if os.path.isfile(abs_path):
                os.remove(abs_path)
        except Exception:
            logger.warning("Could not remove an unreferenced published file %s", abs_path,
                           exc_info=True)


def _media_probe_signature(filepath: str) -> str:
    try:
        stat = os.stat(filepath)
        return f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        return ""


def _sync_media_folder(project: TimelineProject) -> bool:
    """Scan media/ folder for files not yet in the asset registry and add them.

    Returns True if any changes were made (new assets discovered or repaired). It never
    deletes: the Trash purge is its own commit (`_commit_sync_purge`).
    """
    # Reconcile any media a crash left in trash staging before deciding what the
    # folder contains; a restored file must be visible to the scan below.
    #
    # Its result is deliberately NOT folded into `changed`. The sweep only moves bytes
    # back to paths the document already records, and whether an asset's media exists is
    # computed per request rather than stored, so a restore dirties nothing. `changed`
    # is what tells `_save_versioned_sync_phase` the in-memory document differs from
    # disk; feeding a filesystem-only outcome into it buys a full CAS write of an
    # unchanged document, seconds of lock hold on a large project, on the gallery
    # Refresh that follows every crash recovery. Where a restored file genuinely does
    # imply a document change — its probe state can be read again now the bytes are
    # back — the repair passes below detect that and report it themselves.
    _sweep_trash_staging(project)
    changed = False
    media_dir = project_media_root(project, must_exist=True)
    if not os.path.isdir(media_dir):
        return changed
    media_snapshot = _project_media_snapshot(project)

    def _mark_probe_state(asset: Asset, signature: str, *, has_audio: bool | None = None, duration: bool | None = None) -> bool:
        probe_changed = False
        if signature and getattr(asset, "media_probe_signature", "") != signature:
            asset.media_probe_signature = signature
            probe_changed = True
        if has_audio is not None and getattr(asset, "has_audio_checked", False) != has_audio:
            asset.has_audio_checked = has_audio
            probe_changed = True
        if duration is not None and getattr(asset, "duration_checked", False) != duration:
            asset.duration_checked = duration
            probe_changed = True
        return probe_changed

    # Build set of known relative paths
    known_paths = {str(a.path or "").replace("\\", "/") for a in project.assets}
    for rel_path, file_info in media_snapshot.items():
        media_child = rel_path[len("media/"):] if rel_path.startswith("media/") else rel_path
        # Discover retained timeline exports, but never arbitrary nested outputs
        # (e.g. PNG sequences). Keep folder empty so generated commits can upgrade
        # a same-path discovery placeholder with its actual provenance and folder.
        if "/" in media_child and not (media_child.startswith("Exports/") and media_child.count("/") == 1):
            continue

        filepath = file_info.get("path") or resolve_project_path(project, rel_path, purpose="media sync file")
        if not filepath:
            continue
        filename = os.path.basename(rel_path)
        # Skip transient work files that node/export code may write into media/ and
        # delete moments later (save_video / export audio mux, export *.tmp output).
        # ffprobing one mid-life races its os.remove → WinError 32 (sharing violation),
        # failing the save node. Deny-list the known temp conventions only — real
        # assets never use these names. Defense-in-depth behind the temp-dir relocation.
        if filename.startswith("_tmp_") or ".tmp." in filename or filename.endswith(".tmp"):
            continue
        if rel_path in known_paths:
            continue

        asset_type, artifact_kind = _classify_asset_for_registration(filename)

        try:
            metadata = _extract_asset_media_metadata(
                filepath,
                asset_type,
                strict=_media_asset_requires_probe(asset_type),
            )
        except MediaProbeError as exc:
            logger.warning("Skipped auto-registering unprobeable media %s: %s", filename, exc)
            continue

        asset = Asset(
            name=filename,
            asset_type=asset_type,
            artifact_kind=artifact_kind,
            path=rel_path,
            width=metadata["width"],
            height=metadata["height"],
            frame_count=metadata["frame_count"],
            fps=metadata["fps"],
            duration_sec=metadata["duration_sec"],
            sample_rate=metadata["sample_rate"],
            has_audio=metadata["has_audio"],
            has_audio_checked=asset_type == "video" and _metadata_checked_for_asset(asset_type, metadata),
            duration_checked=asset_type == "audio" and _metadata_checked_for_asset(asset_type, metadata),
            media_probe_signature=file_info.get("signature") or _media_probe_signature(filepath),
        )
        if asset_type == "video":
            apply_color_metadata(asset, metadata)
        project.add_asset(asset)

        changed = True
        logger.info("Auto-registered asset: %s (%s)", filename, asset_type)

    # Repair video assets missing audio detection or carrying corrupt metadata
    repaired_video_assets = {}
    for asset in project.assets:
        if asset.asset_type != "video":
            continue
        rel_path = _normalize_project_relpath(getattr(asset, "path", "") or "")
        file_info = media_snapshot.get(rel_path)
        if not file_info:
            continue
        filepath = file_info.get("path") or resolve_project_path(project, rel_path, purpose="video repair file")
        if not filepath:
            continue
        signature = file_info.get("signature") or _media_probe_signature(filepath)
        checked = bool(getattr(asset, "has_audio_checked", False))
        stored_signature = getattr(asset, "media_probe_signature", "") or ""
        signature_changed = bool(stored_signature and signature and stored_signature != signature)
        current_metadata = {
            "width": getattr(asset, "width", 0),
            "height": getattr(asset, "height", 0),
            "frame_count": getattr(asset, "frame_count", 0),
            "fps": getattr(asset, "fps", 0.0),
            "duration_sec": getattr(asset, "duration_sec", 0.0),
        }
        metadata_valid = is_valid_media_metadata(current_metadata, "video")
        if metadata_valid and asset.has_audio and not checked and not stored_signature:
            changed = _mark_probe_state(asset, signature, has_audio=True) or changed
            continue
        if checked and metadata_valid and not signature_changed:
            if signature and not stored_signature:
                changed = _mark_probe_state(asset, signature) or changed
            continue
        try:
            metadata = _extract_asset_media_metadata(filepath, "video", strict=True)
        except MediaProbeError as exc:
            logger.warning("Video metadata repair failed for %s: %s", asset.name, exc)
            continue
        # Media changed on disk outside Sonder. A different length is evidence the
        # file is no longer what its provenance describes, so take restoration
        # must stop; one frame of probe disagreement is not.
        if (signature_changed and metadata_valid
                and abs(int(metadata["frame_count"] or 0) - int(current_metadata["frame_count"] or 0)) > 1):
            asset.media_replaced_at = datetime.now().isoformat()
            changed = True
        for field in ("width", "height", "frame_count", "fps", "duration_sec", "sample_rate", "has_audio"):
            if getattr(asset, field, None) != metadata[field]:
                setattr(asset, field, metadata[field])
                changed = True
        changed = apply_color_metadata(asset, metadata) or changed
        if metadata.get("has_audio"):
            logger.info("Detected audio in video: %s", asset.name)
        repaired_video_assets[rel_path] = asset
        changed = _mark_probe_state(asset, signature, has_audio=True) or changed

    # One-time color backfill for video assets that predate color probing and
    # were skipped by the repair pass above (valid metadata, unchanged file).
    # Rides the sync save, which is no-bump/no-notify by design — do not add
    # broadcasts here (runaway /assets WS loop, fixed 2026-06-26).
    for asset in project.assets:
        if asset.asset_type != "video" or getattr(asset, "color_probed", False):
            continue
        rel_path = _normalize_project_relpath(getattr(asset, "path", "") or "")
        file_info = media_snapshot.get(rel_path)
        if not file_info:
            continue
        filepath = file_info.get("path") or resolve_project_path(project, rel_path, purpose="color probe file")
        if not filepath:
            continue
        color_metadata = probe_video_color_metadata(filepath)
        if not color_metadata.get("color_probed"):
            continue
        changed = apply_color_metadata(asset, color_metadata) or changed

    # Repair existing audio assets with missing duration
    repaired_assets = {}
    for asset in project.assets:
        if asset.asset_type != "audio":
            continue
        rel_path = _normalize_project_relpath(getattr(asset, "path", "") or "")
        file_info = media_snapshot.get(rel_path)
        if not file_info:
            continue
        filepath = file_info.get("path") or resolve_project_path(project, rel_path, purpose="audio repair file")
        if not filepath:
            continue
        signature = file_info.get("signature") or _media_probe_signature(filepath)
        checked = bool(getattr(asset, "duration_checked", False))
        stored_signature = getattr(asset, "media_probe_signature", "") or ""
        signature_changed = bool(stored_signature and signature and stored_signature != signature)
        duration_valid = _finite_positive_number(getattr(asset, "duration_sec", 0.0))
        if duration_valid and not checked and not stored_signature:
            changed = _mark_probe_state(asset, signature, duration=True) or changed
            continue
        if checked and duration_valid and not signature_changed:
            if signature and not stored_signature:
                changed = _mark_probe_state(asset, signature) or changed
            continue
        dur = _get_audio_duration(filepath)
        if dur and dur > 0:
            asset.duration_sec = dur
            repaired_assets[_normalize_project_relpath(asset.path)] = asset
            changed = True
            logger.info("Repaired audio duration: %.2fs (%s)", dur, asset.name)
            changed = _mark_probe_state(asset, signature, duration=True) or changed
        else:
            if checked:
                asset.duration_checked = False
                changed = True
            if signature and not stored_signature:
                changed = _mark_probe_state(asset, signature) or changed

    # Repair audio tracks with 1-frame duration (caused by previous 0-duration bug)
    if repaired_assets:
        for scene in project.scenes:
            fps = effective_scene_fps(project, scene)
            for track in scene.audio_tracks:
                duration_frames = track.timeline_end_frame - track.timeline_start_frame
                track_source = _normalize_project_relpath(getattr(track, "source_path", "") or "")
                if duration_frames <= 1 and track_source in repaired_assets:
                    new_duration = media_timeline_frames(repaired_assets[track_source], fps)
                    if new_duration > 1:
                        track.timeline_end_frame = track.timeline_start_frame + new_duration
                        track.total_source_frames = max(track.total_source_frames or 0, new_duration)
                        changed = True
                        logger.info("Repaired audio track duration: %d frames (%s)", new_duration, track.source_path)

    if repaired_video_assets:
        for scene in project.scenes:
            for clip in scene.clips:
                clip_source = _normalize_project_relpath(getattr(clip, "source_path", "") or "")
                repaired_asset = repaired_video_assets.get(clip_source)
                if not repaired_asset:
                    continue
                source_frames = media_timeline_frames(repaired_asset, effective_scene_fps(project, scene))
                if source_frames <= 0:
                    continue
                duration_frames = int(getattr(clip, "timeline_end_frame", 0) or 0) - int(getattr(clip, "timeline_start_frame", 0) or 0)
                if duration_frames > 0 and int(getattr(clip, "source_out_frame", 0) or 0) > 0 and int(getattr(clip, "total_source_frames", 0) or 0) > 0:
                    continue
                clip.source_in_frame = max(0, int(getattr(clip, "source_in_frame", 0) or 0))
                clip.source_out_frame = max(clip.source_in_frame + 1, source_frames)
                clip.total_source_frames = max(1, source_frames)
                clip.timeline_end_frame = int(getattr(clip, "timeline_start_frame", 0) or 0) + max(1, source_frames - clip.source_in_frame)
                changed = True
                logger.info("Repaired video clip duration: %d frames (%s)", source_frames, clip.source_path)

    return changed


def _save_versioned_sync_phase(project: TimelineProject, sync_fn, reload_project, *,
                               lock_wait: float = 0, announce=None) -> TimelineProject:
    """Run one sync phase and save it. While another ComfyUI process holds the project
    the save is skipped and the committed document returned, so nothing acts on changes
    that were never saved; the next sync finds them again.

    The save is silent unless ``announce()``, read after each attempt's ``sync_fn``,
    says this attempt changed something clients act on (a media replacement): then it
    bumps and notifies like any other edit. The version precondition holds either way,
    an empty one included (the project's first version)."""
    for _attempt in range(3):
        base_modified_at = str(getattr(project, "modified_at", "") or "")
        changed = sync_fn(project)
        if not changed:
            return project
        loud = bool(announce and announce())
        try:
            # Discovery-sync is opportunistic GET-side repair, not a user edit:
            # save WITHOUT a version bump or a project_updated broadcast (durable_rules
            # #279). A bump here re-arms the WS→/assets refresh loop (~10/sec churn) AND
            # spuriously 409s in-flight save-node commits (their expected_modified_at goes
            # stale mid-render). Discovered assets re-surface on the next load. A media
            # replacement is the exception: it is recorded in the same save as the new
            # probe signature, so the next sync finds nothing and the notify cannot loop.
            save_project(project, expected_modified_at=base_modified_at, bump_modified_at=loud,
                         notify=loud, lock_wait=lock_wait)
            return project
        except ProjectVersionConflict:
            project = reload_project()
        except ProjectBusyError:
            return reload_project()
    base_modified_at = str(getattr(project, "modified_at", "") or "")
    changed = sync_fn(project)
    if changed:
        loud = bool(announce and announce())
        try:
            save_project(project, expected_modified_at=base_modified_at, bump_modified_at=loud,
                         notify=loud, lock_wait=lock_wait)
        except ProjectBusyError:
            return reload_project()
    return project


def _sync_media_folder_versioned(
    project: TimelineProject,
    trash_retention_days: int = TRASH_RETENTION_DAYS,
    trash_max_size_mb: float | None = None,
    *,
    reload_project=None,
) -> TimelineProject:
    if reload_project is None:
        reload_project = lambda: load_project(project.project_dir)

    known_ids = {asset.asset_id for asset in project.assets}
    replaced = [False]

    def scan(sync_project: TimelineProject) -> bool:
        before = {asset.asset_id: getattr(asset, "media_replaced_at", "")
                  for asset in sync_project.assets}
        changed = _sync_media_folder(sync_project)
        replaced[0] = any(
            asset.asset_id in before
            and getattr(asset, "media_replaced_at", "") != before[asset.asset_id]
            for asset in sync_project.assets)
        return changed

    project = _save_versioned_sync_phase(
        project, scan, reload_project, announce=lambda: replaced[0])
    proxy_media.enqueue_after_commit(project.project_dir, [
        asset.asset_id for asset in project.assets
        if asset.asset_type == "video" and asset.asset_id not in known_ids
    ])

    # Trash purge can delete media files, so run it against a fresh project
    # snapshot after the non-destructive scan/repair phase instead of against a
    # request object that may have spent seconds ffprobing.
    project = reload_project()
    # It stages media before it saves, so it does not start while another process is
    # saving, and its save gets the full wait.
    if (any(getattr(asset, "trashed_at", "") for asset in project.assets)
            and project_held_elsewhere(project.project_dir)):
        return project
    return _commit_sync_purge(
        project, trash_retention_days, trash_max_size_mb, reload_project=reload_project)



def _get_base_dir() -> str:
    """Get the default base directory for projects."""
    try:
        import folder_paths
        return os.path.join(folder_paths.get_output_directory(), "sonder-projects")
    except Exception:
        return ""


def _bad_project_request(message: str) -> FileNotFoundError:
    return FileNotFoundError(f"{_BAD_PROJECT_REQUEST_PREFIX}{message}")


def _configured_base_dir() -> str:
    base_dir = _get_base_dir()
    return os.path.realpath(base_dir) if base_dir else ""


def _project_dir_under_base(base_dir: str, project_id: str) -> str:
    """Return one spelling-family project path from the real scan-root anchor."""
    base_anchor = os.path.realpath(base_dir)
    lexical_path = os.path.abspath(os.path.join(base_anchor, project_id))
    return lexical_path if external_links.is_enabled() else os.path.realpath(lexical_path)


def _path_within(parent: str, child: str) -> bool:
    return _security_path_within(parent, child)


def _safe_route_token(value: str, label: str) -> str:
    try:
        return _security_safe_route_token(value, label)
    except PathSecurityError as exc:
        raise ValueError(str(exc)) from exc


def _direct_project_dir_for_cached_asset(request: web.Request) -> str | None:
    if "path" in request.query:
        return None
    project_id = _safe_route_token(request.match_info.get("project_id", ""), "project id")
    base_dir = _get_base_dir()
    if not base_dir:
        return None
    project_dir = _project_dir_under_base(base_dir, project_id)
    if not os.path.isdir(project_dir):
        return None
    base_real = os.path.realpath(base_dir)
    if not _path_within(base_real, project_dir):
        return None
    return project_dir


def _direct_project_dir_from_request(request: web.Request) -> str | None:
    if "path" in request.query:
        return None
    return _project_dir_for_folder(request.match_info.get("project_id", ""))


def _project_dir_for_folder(folder: str) -> str | None:
    """A project folder directly under the configured base that holds a ``project.json``,
    resolved the way every project route resolves it (a linked folder only while
    external links are trusted), or ``None``."""
    try:
        project_id = _safe_route_token(folder, "project id")
    except ValueError:
        return None
    base_dir = _get_base_dir()
    if not base_dir:
        return None
    base_real = os.path.realpath(base_dir)
    project_dir = _project_dir_under_base(base_real, project_id)
    if not _path_within(base_real, project_dir):
        return None
    if not os.path.isfile(os.path.join(project_dir, "project.json")):
        return None
    return project_dir


# Canonical id -> project directory, for cutoff item lists: a canonical id otherwise
# costs a scan of every project.json per list (audit L-10). An entry is used only while
# its folder still holds a project.json; bounded, oldest first.
_CUTOFF_RESOLVED: "collections.OrderedDict[str, str]" = collections.OrderedDict()
_CUTOFF_RESOLVED_MAX = 256
_CUTOFF_RESOLVED_LOCK = threading.Lock()


async def _resolve_cutoff_project(project: str) -> str | None:
    """The directory of the project a page's cutoff item names, as the routes resolve
    its id (a folder name, or a canonical id), off the event loop; or None."""
    def find() -> str | None:
        try:
            token = _safe_route_token(project, "project id")
        except ValueError:
            return None
        direct = _project_dir_for_folder(token)
        if direct:
            return direct
        with _CUTOFF_RESOLVED_LOCK:
            cached = _CUTOFF_RESOLVED.get(token)
        if cached and os.path.isfile(os.path.join(cached, "project.json")):
            return cached
        base_dir = _get_base_dir()
        found = (_find_project_dir_in_base(base_dir, token) or None) if base_dir else None
        if found:
            with _CUTOFF_RESOLVED_LOCK:
                _CUTOFF_RESOLVED[token] = found
                _CUTOFF_RESOLVED.move_to_end(token)
                while len(_CUTOFF_RESOLVED) > _CUTOFF_RESOLVED_MAX:
                    _CUTOFF_RESOLVED.popitem(last=False)
        return found
    return await run_project_io(find)


def _project_dir_without_model(request: web.Request, *, remember_project: bool = True) -> str:
    """Resolve contained project storage without parsing folder-id requests.

    Cache maintenance and export job ownership need only the directory. Retain
    the repair-free, version-unchecked load for canonical ids that differ from
    folder names until that alias lookup can resolve without a model.
    """
    project_dir = _direct_project_dir_from_request(request)
    if not project_dir:
        project = _load_project_from_request(
            request, repair_missing_frames=False, version_checked=False,
        )
        project_dir = str(getattr(project, "project_dir", "") or "")
        if not remember_project:
            # Ownership-only export reads must not advance the browser's version
            # map. The completed-result load records the version of its payload.
            _remember_request_project(request, None)
    if not project_dir:
        # An empty root resolves to CWD and would make its cache evictable.
        raise _bad_project_request("Project directory could not be resolved")
    return project_dir


def _project_file_matches_request(data: dict, requested_id: str, folder_name: str) -> bool:
    canonical_id = str(data.get("project_id", "") or "")
    return requested_id == folder_name or requested_id == canonical_id


def _find_project_dir_in_base(base_dir: str, requested_id: str) -> str:
    base_real = os.path.realpath(base_dir)
    direct_dir = _project_dir_under_base(base_real, requested_id)
    if _path_within(base_real, direct_dir):
        direct_file = os.path.join(direct_dir, "project.json")
        if os.path.isfile(direct_file):
            return direct_dir

    try:
        entries = os.listdir(base_real)
    except OSError:
        return ""
    for entry in entries:
        try:
            safe_entry = _safe_route_token(entry, "project folder")
        except ValueError:
            continue
        entry_path = _project_dir_under_base(base_real, safe_entry)
        if not _path_within(base_real, entry_path) or not os.path.isdir(entry_path):
            continue
        pfile = os.path.join(entry_path, "project.json")
        if not os.path.isfile(pfile):
            continue
        try:
            data = _read_project_json(pfile, log_unreadable=False)
            if isinstance(data, dict) and _project_file_matches_request(data, requested_id, safe_entry):
                return entry_path
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.debug("Skipping unreadable project index at %s: %s", pfile, exc)
            continue
    return ""


def _validate_loaded_project_request(project: TimelineProject, requested_id: str, project_dir: str, base_dir: str) -> None:
    base_real = os.path.realpath(base_dir)
    project_path = os.path.abspath(project_dir) if external_links.is_enabled() else os.path.realpath(project_dir)
    if not _path_within(base_real, project_path):
        raise _bad_project_request("Project path escapes configured base directory")
    folder_name = os.path.basename(os.path.normpath(project_path))
    canonical_id = str(getattr(project, "project_id", "") or "")
    if requested_id not in {folder_name, canonical_id}:
        raise _bad_project_request("Requested project id does not match loaded project")


def _reveal_in_file_manager(path: str) -> tuple[bool, str]:
    """Open the OS file manager with `path` selected/revealed. Local server only.

    Fire-and-forget via Popen (never shell=True). NOTE: Windows explorer.exe returns
    a NON-ZERO exit code even on success, so we do not wait on or gate the result by
    the process return code.
    """
    import sys
    import subprocess

    norm = os.path.normpath(path)
    try:
        if sys.platform.startswith("win"):
            # explorer.exe does its own arg parsing; as a list arg Python quotes the whole
            # token ("/select,C:\\path with spaces"), which explorer fails to parse and then
            # silently opens Documents. Pass a single command-line string so it receives
            # /select,"<path>" verbatim. This is NOT shell=True, and `norm` is containment-
            # validated (_direct_project_dir_from_request / _path_within), so no injection.
            subprocess.Popen(f'explorer /select,"{norm}"')
            return True, ""
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", norm])
            return True, ""
        parent = os.path.dirname(norm) or norm
        subprocess.Popen(["xdg-open", parent])
        return True, ""
    except FileNotFoundError:
        return False, "File manager not available on this server"
    except Exception as exc:
        logger.warning("reveal_in_file_manager failed for %s: %s", norm, exc)
        return False, "Could not open folder"


def _cached_asset_file_response(
    path: str,
    *,
    content_type: str | None = None,
) -> web.FileResponse:
    headers = dict(_ASSET_DERIVED_CACHE_HEADERS)
    if content_type:
        headers["Content-Type"] = content_type
    return web.FileResponse(path, headers=headers)


def _fast_cached_asset_response(
    request: web.Request,
    cache_subdir: str,
    filename: str,
    *,
    content_type: str | None = None,
) -> web.FileResponse | None:
    project_dir = _direct_project_dir_for_cached_asset(request)
    if not project_dir:
        return None
    _safe_route_token(request.match_info.get("asset_id", ""), "asset id")
    _safe_route_token(cache_subdir, "cache subdir")
    _safe_route_token(filename, "cached asset filename")
    target_path = resolve_project_path(
        project_dir,
        os.path.join("cache", cache_subdir, filename),
        purpose="cached asset file",
        must_exist=True,
    )
    if not target_path or not os.path.isfile(target_path):
        return None
    return _cached_asset_file_response(target_path, content_type=content_type)


def _request_if_match(request: web.Request) -> str:
    value = str(request.headers.get("If-Match", "") or "").strip()
    if not value:
        return ""
    if value.startswith("W/"):
        value = value[2:].strip()
    return value.strip('"')


def _validate_request_project_version(request: web.Request, project: TimelineProject) -> None:
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return
    expected = _request_if_match(request)
    if not expected:
        return
    actual = str(getattr(project, "modified_at", "") or "")
    if expected == actual:
        setattr(project, "_expected_modified_at", expected)
        return
    raise ProjectVersionConflict(
        project_dir=getattr(project, "project_dir", ""),
        expected_modified_at=expected,
        actual_modified_at=actual,
        current_data=project_conflict_projection(project),
    )


def _arm_request_version_floor(request: web.Request, project: TimelineProject) -> None:
    """The runtime floor (write pipeline 1c): a project loaded for a mutating request
    saves against the version it was loaded at, even when the client sent no `If-Match`.

    Every route save already passes an explicit version (the helper, the self-reloading
    commits, the loader's repair); this is the backstop that turns a forgotten bare
    `save_project(project)` into a compare-and-swap instead of a silent overwrite. A
    versionless project arms `""`, the "no version yet" precondition. A matching
    `If-Match` has already armed the same value (`_validate_request_project_version`).
    """
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return
    if getattr(project, "_expected_modified_at", None) is None:
        setattr(project, "_expected_modified_at", str(getattr(project, "modified_at", "") or ""))


def _load_project_from_request(request: web.Request, *, repair_missing_frames: bool = True,
                               version_checked: bool = True) -> TimelineProject:
    """Load project from project_id path parameter.

    Routes may disable the header gate for exact readback or when their commit
    owns the applicable body-version/CAS/content preconditions. Such loads must
    disable opportunistic repair writes; the route still owns its commit checks.
    """
    if not version_checked and repair_missing_frames:
        raise ValueError("Version-unchecked loads cannot repair project data")
    if "path" in request.query:
        raise _bad_project_request("?path is no longer supported for project routes")
    try:
        project_id = _safe_route_token(request.match_info.get("project_id", ""), "project id")
    except ValueError as exc:
        raise _bad_project_request(str(exc)) from exc
    base_dir = _configured_base_dir()
    if not base_dir:
        raise _bad_project_request("Project base directory is not configured")
    project_dir = _find_project_dir_in_base(base_dir, project_id)
    if not project_dir:
        raise FileNotFoundError(f"Project not found: {project_id}")
    project = load_project(project_dir)
    _validate_loaded_project_request(project, project_id, project_dir, base_dir)
    loaded_modified_at = str(getattr(project, "modified_at", "") or "")
    # A read never gives a versionless project its first version: that is its first
    # edit's job. The repair is not lost; it runs on the first load after that edit.
    if not repair_missing_frames or not loaded_modified_at:
        if version_checked:
            _validate_request_project_version(request, project)
        _arm_request_version_floor(request, project)
        _remember_request_project(request, project)
        return project

    # Auto-repair clips/audio missing total_source_frames (field added in Phase 3)
    if project.backfill_total_source_frames():
        # Mutation-integrity F5: this is a deterministic back-fill derived from
        # existing content, not a user edit — save WITHOUT a version bump or a
        # project_updated broadcast (a bump here would spuriously 409 mutating
        # requests' If-Match checks and trigger client refresh fanouts), and
        # best-effort: a contended save must never fail the request that merely
        # loaded the project (rare GET /scenes 500s came from atomic_replace
        # PermissionError escaping here). Repair simply re-runs on a later load.
        try:
            save_project(
                project,
                expected_modified_at=loaded_modified_at,
                bump_modified_at=False,
                notify=False,
                lock_wait=0,
            )
        except (ProjectVersionConflict, PermissionError, FileNotFoundError) as exc:  # ProjectBusyError included
            logger.debug("Skipped contended total_source_frames repair save for %s: %s", project_dir, exc)

    _validate_request_project_version(request, project)
    _arm_request_version_floor(request, project)
    _remember_request_project(request, project)

    return project


def _session_relay_project_id(request: web.Request) -> str:
    """Validated RAW route project id for session-registry relay routes.

    The session registry is raw-string keyed and every frontend surface
    (canvas-host WS registration, tab claim/heartbeat/presence polls) keys by
    the folder basename it sends. Do NOT canonicalize to project.project_id
    here — a canonical-UUID lookup misses hosts registered under the folder id
    (the 2026-07-03 mounted-tab "Canvas not connected" regression) — and do not
    load the project from disk: the mounted tab polls widget_state every 2s.
    """
    if "path" in request.query:
        raise _bad_project_request("?path is no longer supported for project routes")
    try:
        return _safe_route_token(request.match_info.get("project_id", ""), "project id")
    except ValueError as exc:
        raise _bad_project_request(str(exc)) from exc


def _pick_active_scene(project: TimelineProject, scene_id: str = "") -> Scene | None:
    if scene_id:
        scene = project.get_scene(scene_id)
        if scene:
            return scene
    scenes = project.scenes_ordered()
    return scenes[0] if scenes else None


def _build_selection_summary(
    scene: Scene | None,
    selection_start: int = 0,
    selection_end: int = 0,
    pre_context_frames: int = 0,
    post_context_frames: int = 0,
) -> dict:
    if not scene:
        return {
            "is_full_scene": True,
            "generation_start_frame": 0,
            "generation_end_frame": 0,
            "context_start_frame": 0,
            "context_end_frame": 0,
            "frame_count": 0,
            "pre_context_frames": 0,
            "post_context_frames": 0,
            "label": "No scene selected",
        }

    duration = max(0, int(scene.duration_frames or 0))
    selection_start = max(0, _coerce_nonnegative_int(selection_start, 0))
    selection_end = max(0, _coerce_nonnegative_int(selection_end, 0))
    pre_context_frames = max(0, _coerce_nonnegative_int(pre_context_frames, 0))
    post_context_frames = max(0, _coerce_nonnegative_int(post_context_frames, 0))

    if selection_end > selection_start:
        generation_start = min(selection_start, duration)
        generation_end = min(selection_end, duration)
        is_full_scene = False
    else:
        generation_start = 0
        generation_end = duration
        is_full_scene = True

    if generation_end < generation_start:
        generation_end = generation_start

    actual_pre = min(pre_context_frames, generation_start)
    actual_post = min(post_context_frames, max(0, duration - generation_end))
    context_start = generation_start - actual_pre
    context_end = generation_end + actual_post
    frame_count = max(0, context_end - context_start)

    if is_full_scene:
        label = f"Full Scene ({duration}f)"
    else:
        label = (
            f"f{generation_start}-{generation_end} "
            f"({frame_count}f, ctx {actual_pre}/{actual_post})"
        )

    return {
        "is_full_scene": is_full_scene,
        "generation_start_frame": generation_start,
        "generation_end_frame": generation_end,
        "context_start_frame": context_start,
        "context_end_frame": context_end,
        "frame_count": frame_count,
        "pre_context_frames": actual_pre,
        "post_context_frames": actual_post,
        "label": label,
    }


def _build_dormant_summary(
    project: TimelineProject,
    scene_id: str = "",
    selection_start: int = 0,
    selection_end: int = 0,
    pre_context_frames: int = 0,
    post_context_frames: int = 0,
) -> dict:
    active_scene = _pick_active_scene(project, scene_id)

    asset_counts = {
        "video": len(project.get_assets_by_type("video")),
        "image": len(project.get_assets_by_type("image")),
        "audio": len(project.get_assets_by_type("audio")),
        "artifact": len(project.get_assets_by_type("artifact")),
    }
    asset_counts["total"] = (
        asset_counts["video"]
        + asset_counts["image"]
        + asset_counts["audio"]
        + asset_counts["artifact"]
    )

    queue_counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
    for job in project.generation_queue:
        status = (job.status or "pending").lower()
        queue_counts[status] = queue_counts.get(status, 0) + 1
    queue_counts["total"] = len(project.generation_queue)
    active_queue_job = _pick_active_queue_job(project)

    if active_scene:
        effective_width = active_scene.width or project.resolution[0]
        effective_height = active_scene.height or project.resolution[1]
        effective_fps = active_scene.fps or project.fps
        selection = _build_selection_summary(
            active_scene,
            selection_start=selection_start,
            selection_end=selection_end,
            pre_context_frames=pre_context_frames,
            post_context_frames=post_context_frames,
        )
        # Live resolved prompt over the context-expanded window (full-scene
        # fallback lives in _build_selection_summary). Snapshot jobs carry
        # their own frozen preview_prompt — see _dormant_queue_job_payload.
        metadata = project.metadata if isinstance(getattr(project, "metadata", None), dict) else {}
        delimiter = str(metadata.get("prompt_section_delimiter",
                                     prompt_payload.DEFAULT_SECTION_DELIMITER) or "")
        try:
            threshold = float(metadata.get("prompt_frame_threshold", 10.0) or 0.0)
        except (TypeError, ValueError):
            threshold = 10.0
        try:
            reference_threshold = float(
                metadata.get("reference_frame_threshold", 0.0) or 0.0)
        except (TypeError, ValueError):
            reference_threshold = 0.0
        preview_compile = {}
        preview_prompt = active_scene.get_prompt_for_range(
            selection["context_start_frame"],
            selection["context_end_frame"],
            labels_on=False,
            delimiter=delimiter,
            boundary_threshold_pct=threshold,
            template=prompt_channel_templates.resolve_channel_template(metadata),
            fps=effective_scene_fps(project, active_scene),
            project=project,
            reference_threshold_pct=reference_threshold,
            compile_result_out=preview_compile,
        )
        active_scene_payload = {
            "scene_id": active_scene.scene_id,
            "name": active_scene.name,
            "effective_width": effective_width,
            "effective_height": effective_height,
            "effective_fps": effective_fps,
            "duration_frames": active_scene.duration_frames,
            "clip_count": len(active_scene.clips),
            "audio_track_count": len(active_scene.audio_tracks),
            "guide_count": len(active_scene.guide_frames),
            "prompt_section_count": len(active_scene.prompt_sections),
            "selection": selection,
            "preview_prompt": preview_prompt,
            "preview_prompt_degraded": bool(preview_compile.get("errors")),
            "preview_prompt_error_code": str(
                (preview_compile.get("errors") or [{}])[0].get("code") or ""),
        }
    else:
        active_scene_payload = None

    return {
        "project_id": project.project_id,
        "name": project.name,
        "fps": project.fps,
        "resolution": list(project.resolution),
        "modified_at": project.modified_at,
        "scene_count": len(project.scenes),
        "asset_counts": asset_counts,
        "queue_counts": queue_counts,
        "active_queue_job": _dormant_queue_job_payload(active_queue_job),
        "active_scene": active_scene_payload,
    }


def _pick_active_queue_job(project: TimelineProject) -> GenerationJob | None:
    queue = getattr(project, "generation_queue", []) or []
    for desired_status in ("running", "pending"):
        for job in queue:
            if (getattr(job, "status", "pending") or "pending").lower() == desired_status:
                return job
    return None


def _dormant_queue_job_payload(job: GenerationJob | None) -> dict | None:
    if job is None:
        return None
    return {
        "job_id": getattr(job, "job_id", ""),
        "status": getattr(job, "status", "pending") or "pending",
        "scene_id": getattr(job, "scene_id", ""),
        "scene_name": getattr(job, "scene_name", ""),
        "selection_start": int(getattr(job, "selection_start", 0) or 0),
        "selection_end": int(getattr(job, "selection_end", 0) or 0),
        "context_frames": int(getattr(job, "context_frames", 0) or 0),
        "pre_context_frames": int(getattr(job, "pre_context_frames", 0) or 0),
        "post_context_frames": int(getattr(job, "post_context_frames", 0) or 0),
        "scene_width": int(getattr(job, "scene_width", 0) or 0),
        "scene_height": int(getattr(job, "scene_height", 0) or 0),
        "scene_fps": float(getattr(job, "scene_fps", 0.0) or 0.0),
        # Frozen job.prompt verbatim — after the server-side enqueue compose
        # this IS the executed slot-9 string; recomposing here would lie for
        # pre-upgrade jobs (audit F4)
        "preview_prompt": str(getattr(job, "prompt", "") or ""),
    }


def _normalize_asset_folder(folder: str) -> str:
    return str(folder or "").strip().replace("\\", "/").strip("/")


def _query_flag(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _asset_is_trashed(asset: Asset) -> bool:
    return bool(getattr(asset, "trashed_at", ""))


def _project_trashed_assets(project: TimelineProject) -> list[Asset]:
    return [asset for asset in project.assets if _asset_is_trashed(asset)]


def _trash_project_asset(project: TimelineProject, asset: Asset) -> dict:
    _require_asset_media_source(project, asset, operation="Asset trash")
    if not _asset_is_trashed(asset):
        asset.trash_previous_folder = _normalize_asset_folder(getattr(asset, "folder", ""))
    asset.folder = ""
    asset.trashed_at = datetime.now().isoformat()
    return {
        "trashed": True,
        "asset_id": asset.asset_id,
        "trashed_at": asset.trashed_at,
        "trash_previous_folder": asset.trash_previous_folder,
    }


def _restore_project_asset(project: TimelineProject, asset: Asset) -> dict:
    restore_folder = _normalize_asset_folder(getattr(asset, "trash_previous_folder", ""))
    asset.folder = restore_folder
    asset.trashed_at = ""
    asset.trash_previous_folder = ""
    if restore_folder:
        _ensure_asset_folder(project, restore_folder)
    return {
        "restored": True,
        "asset_id": asset.asset_id,
        "folder": asset.folder,
    }


def _collect_asset_folders(project: TimelineProject) -> list[str]:
    folders = {
        _normalize_asset_folder(folder)
        for folder in project.metadata.get("asset_folders", [])
        if _normalize_asset_folder(folder)
    }
    for asset in project.assets:
        if _asset_is_trashed(asset):
            continue
        folder = _normalize_asset_folder(getattr(asset, "folder", ""))
        if folder:
            folders.add(folder)
    return sorted(folders)


def _ensure_asset_folder(project: TimelineProject, folder: str) -> None:
    normalized = _normalize_asset_folder(folder)
    if not normalized:
        return
    folders = _collect_asset_folders(project)
    if normalized not in folders:
        folders.append(normalized)
        project.metadata["asset_folders"] = sorted(folders)


def _set_asset_folders(project: TimelineProject, folders: list[str]) -> list[str]:
    normalized = sorted({
        _normalize_asset_folder(folder)
        for folder in folders
        if _normalize_asset_folder(folder)
    })
    if normalized:
        project.metadata["asset_folders"] = normalized
    else:
        project.metadata.pop("asset_folders", None)
    return normalized


def _folder_descendants(folder: str, folders: list[str]) -> list[str]:
    normalized = _normalize_asset_folder(folder)
    if not normalized:
        return []
    prefix = f"{normalized}/"
    return sorted([
        candidate for candidate in folders
        if candidate == normalized or candidate.startswith(prefix)
    ])


def _rename_folder_path(folder: str, old_folder: str, new_folder: str) -> str:
    normalized = _normalize_asset_folder(folder)
    old_normalized = _normalize_asset_folder(old_folder)
    new_normalized = _normalize_asset_folder(new_folder)
    if not normalized or not old_normalized:
        return normalized
    if normalized == old_normalized:
        return new_normalized
    prefix = f"{old_normalized}/"
    if normalized.startswith(prefix):
        suffix = normalized[len(old_normalized):].lstrip("/")
        return f"{new_normalized}/{suffix}".strip("/")
    return normalized


def _delete_folder_path(folder: str, deleted_folder: str) -> str:
    normalized = _normalize_asset_folder(folder)
    deleted_normalized = _normalize_asset_folder(deleted_folder)
    if not normalized or not deleted_normalized:
        return normalized
    if normalized == deleted_normalized:
        return ""
    prefix = f"{deleted_normalized}/"
    if normalized.startswith(prefix):
        return normalized[len(prefix):].strip("/")
    return normalized


def _rename_project_asset_folder(project: TimelineProject, folder: str, new_folder: str) -> tuple[list[str], int]:
    current = _normalize_asset_folder(folder)
    updated = _normalize_asset_folder(new_folder)
    if not current or not updated:
        raise ValueError("Both folder and new_folder are required")
    if current == updated:
        return _collect_asset_folders(project), 0
    if updated.startswith(f"{current}/"):
        raise ValueError("Cannot rename a folder into one of its own descendants")

    all_folders = _collect_asset_folders(project)
    descendants = _folder_descendants(current, all_folders)
    if not descendants:
        raise FileNotFoundError(f"Folder not found: {current}")

    renamed_descendants = {
        _rename_folder_path(candidate, current, updated)
        for candidate in descendants
    }
    existing = {
        candidate for candidate in all_folders
        if candidate not in descendants
    }
    conflicts = sorted(existing.intersection(renamed_descendants))
    if conflicts:
        raise FileExistsError(f"Folder rename would merge into existing folder: {conflicts[0]}")

    assets_moved = 0
    for asset in project.assets:
        next_folder = _rename_folder_path(asset.folder, current, updated)
        # Only an asset the rename moves is written: assigning every asset rewrote
        # each stored folder in its normalized spelling (`"Takes/Soundtrack "` became
        # `"Takes/Soundtrack"` for 42 assets outside the renamed folder).
        if next_folder != _normalize_asset_folder(asset.folder):
            assets_moved += 1
            asset.folder = next_folder
        # An asset in Trash from this folder restores into its new name (write pipeline
        # Phase 5); before, Restore recreated the old name.
        previous = getattr(asset, "trash_previous_folder", "") or ""
        if _asset_is_trashed(asset) and previous:
            renamed = _rename_folder_path(previous, current, updated)
            if renamed != _normalize_asset_folder(previous):
                asset.trash_previous_folder = renamed

    next_folders = [
        _rename_folder_path(candidate, current, updated)
        for candidate in all_folders
    ]
    return _set_asset_folders(project, next_folders), assets_moved


def _folder_contains_path(folder: str, candidate: str) -> bool:
    normalized_folder = _normalize_asset_folder(folder)
    normalized_candidate = _normalize_asset_folder(candidate)
    if not normalized_folder or not normalized_candidate:
        return False
    return normalized_candidate == normalized_folder or normalized_candidate.startswith(f"{normalized_folder}/")


def _confirmed_asset_ids(body) -> set[str]:
    """The asset ids a destructive confirmation showed the user (`asset_ids`).

    A destructive write acts on the set the user confirmed, never on whatever the
    document holds when it commits, so a request without that set (an older page) is
    refused with nothing changed rather than trusted."""
    raw = body.get("asset_ids") if isinstance(body, dict) else None
    if not isinstance(raw, list) or not all(isinstance(value, str) for value in raw):
        _mutation_error("Confirm this again: the request does not name the assets it "
                        "was confirmed for, so nothing was changed. Reload the page if "
                        "this repeats.", 400, "confirmed_set_required")
    return set(raw)


def _confirmed_usage_keys(body) -> set[str]:
    """The usages a permanent-delete confirmation showed the user, by key
    (`confirmed_usage_keys`, each row's `usage_key`; an empty list is a zero-use delete).

    Permanent deletion acts on what was confirmed (Rollback Phase 3): an asset used
    anywhere its dialog did not show is refused rather than deleted out from under that
    use, so a use removed in one place and added in another is not a match. A request
    without the list (an older page) is refused with nothing changed, never trusted."""
    raw = body.get("confirmed_usage_keys") if isinstance(body, dict) else None
    if not isinstance(raw, list) or not all(isinstance(value, str) for value in raw):
        _mutation_error("Confirm this again: the request does not name the uses you "
                        "confirmed, so nothing was deleted. Reload the page if this "
                        "repeats.", 400, "confirmed_set_required")
    return set(raw)


# A permanent delete acts on what its dialog confirmed (write pipeline Phase 5, by
# usage key since Rollback Phase 3). Both checks run inside `apply_fn`, on every
# attempt's document, so a version-conflict retry (the server's re-application or the
# browser's) never deletes an asset another window restored meanwhile, nor one used
# anywhere the dialog did not show. Both
# refusals are coded, so no client retries them; their bodies are carried verbatim
# (`_AssetDeleteRefused`) beside the usage refusals the gallery already reads.
def _require_still_in_trash(assets: list[Asset]) -> None:
    live = [asset.asset_id for asset in assets if not _asset_is_trashed(asset)]
    if live:
        raise _AssetDeleteRefused({
            "error": ("Not deleted: the asset is no longer in Trash." if len(assets) == 1
                      else "Nothing was deleted: an asset is no longer in Trash."),
            "code": "not_in_trash",
            "asset_ids": live,
        })


def _require_confirmed_usages(usage: dict, confirmed: set[str]) -> None:
    """Refuse when any current use's key is one the dialog did not show. Fewer uses
    pass: everything orphaned was confirmed. The refusal carries the current rows, so
    the gallery can name the new ones and ask again."""
    if any(row.get("usage_key") not in confirmed for row in usage["usages"]):
        raise _AssetDeleteRefused({
            "error": "Not deleted: the asset is now used in places you did not confirm.",
            "code": "usages_changed",
            "usages": usage["usages"],
            "usage_count": usage["usage_count"],
        })


def _require_confirmed_set(confirmed: set[str], current, message: str) -> None:
    """Refuse a destructive write whose current targets include one the user did not
    confirm.

    Checked on every attempt, so an identity re-application after a save conflict never
    acts on an asset added since the confirmation. Fewer targets is not a refusal: an
    asset another writer already removed, restored or moved away is simply not acted
    on, and everything that is acted on was confirmed. The refusal carries the current
    set so the client can ask again with it."""
    current_ids = sorted({str(asset.asset_id) for asset in current})
    if set(current_ids) - confirmed:
        _mutation_error(message, 409, "confirmed_set_changed",
                        {"asset_ids": current_ids, "count": len(current_ids)})


def _find_assets_in_folder(project: TimelineProject, folder: str) -> list[Asset]:
    current = _normalize_asset_folder(folder)
    if not current:
        raise ValueError("Folder is required")

    all_folders = _collect_asset_folders(project)
    descendants = _folder_descendants(current, all_folders)
    if not descendants:
        raise FileNotFoundError(f"Folder not found: {current}")
    return [
        asset for asset in project.assets
        if _folder_contains_path(current, getattr(asset, "folder", ""))
    ]


def _usage_sort_key(project: TimelineProject, usage: dict) -> tuple:
    scene_order = {
        scene.scene_id: index
        for index, scene in enumerate(project.scenes_ordered())
    }
    position = usage.get("start_frame")
    if position is None:
        position = usage.get("frame_index")
    if position is None:
        position = 10 ** 9
    item_id = (
        usage.get("clip_id")
        or usage.get("track_id")
        or usage.get("guide_id")
        or usage.get("job_id")
        or usage.get("member_id")
        or ""
    )
    return (
        scene_order.get(usage.get("scene_id"), 10 ** 9),
        str(usage.get("scene_name") or ""),
        position,
        str(usage.get("type") or ""),
        str(item_id),
    )


def _find_asset_usages(project: TimelineProject, asset: Asset) -> dict:
    usages = []

    for scene in project.scenes_ordered():
        for clip in scene.clips:
            if clip.source_path == asset.path:
                usages.append({
                    "asset_id": asset.asset_id,
                    "type": "clip",
                    "scene_id": scene.scene_id,
                    "scene_name": scene.name,
                    "clip_id": clip.clip_id,
                    "track_index": clip.track_index,
                    "start_frame": clip.timeline_start_frame,
                    "end_frame": clip.timeline_end_frame,
                })
        for track in scene.audio_tracks:
            if track.source_path == asset.path:
                usages.append({
                    "asset_id": asset.asset_id,
                    "type": "audio_track",
                    "scene_id": scene.scene_id,
                    "scene_name": scene.name,
                    "track_id": track.track_id,
                    "lane_index": track.lane_index,
                    "start_frame": track.timeline_start_frame,
                    "end_frame": track.timeline_end_frame,
                })
        for guide in scene.guide_frames:
            if guide.asset_id == asset.asset_id:
                usages.append({
                    "asset_id": asset.asset_id,
                    "type": "guide_frame",
                    "scene_id": scene.scene_id,
                    "scene_name": scene.name,
                    "guide_id": guide.guide_id,
                    "frame_index": guide.frame_index,
                    "strength": guide.strength,
                })

    for reference in project.references:
        for member in reference.members:
            if member.asset_id == asset.asset_id:
                usages.append({
                    "asset_id": asset.asset_id,
                    "type": "reference_member",
                    "scene_id": "",
                    "scene_name": "Reference Library",
                    "reference_id": reference.reference_id,
                    "reference_name": reference.name,
                    "member_id": member.member_id,
                    "tags": list(member.tags),
                    "order": member.order,
                })

    for job in project.generation_queue:
        if job.result_asset_id == asset.asset_id:
            scene_name = job.scene_name
            if not scene_name and job.scene_id:
                scene = project.get_scene(job.scene_id)
                scene_name = scene.name if scene else ""
            usages.append({
                "asset_id": asset.asset_id,
                "type": "generation_job",
                "scene_id": job.scene_id,
                "scene_name": scene_name or "Project Queue",
                "job_id": job.job_id,
                "status": job.status,
            })
        status = str(getattr(job, "status", "pending") or "pending").lower()
        if status not in {"pending", "running"}:
            continue
        from .project_storage import hydrate_job
        hydrate_job(project, job)
        snapshots = (getattr(job, "reference_input_snapshots", [])
                     if isinstance(getattr(job, "reference_input_snapshots", []), list)
                     else [])
        frozen_asset_ids = {
            str(entry.get("value", {}).get("asset_id") or "")
            for entry in snapshots
            if isinstance(entry, dict) and entry.get("kind") == "asset"
            and isinstance(entry.get("value"), dict)
        }
        if status in {"pending", "running"} and asset.asset_id in frozen_asset_ids:
            usages.append({
                "asset_id": asset.asset_id,
                "type": "queued_reference_input",
                "scene_id": job.scene_id,
                "scene_name": job.scene_name or "Project Queue",
                "job_id": job.job_id,
                "status": job.status,
            })

    for usage in usages:
        usage["usage_key"] = _usage_key(usage)
    usages.sort(key=lambda usage: _usage_sort_key(project, usage))
    return {
        "asset_id": asset.asset_id,
        "usages": usages,
        "usage_count": len(usages),
    }


def _usage_key(usage: dict) -> str:
    """One usage row's key: what a permanent delete's dialog confirms
    (`confirmed_usage_keys`). Injective (a JSON array) and stable across loads: every
    row it names has a stored or deterministically minted id (clips, audio tracks and
    jobs: `timeline_state.mint_missing_row_ids`; guides: `_ensure_stable_link_item_ids`);
    a Library member with a blank id keys by its Reference and order. The asset id is
    part of it, because two assets can share a path and so the same clip."""
    kind = str(usage.get("type") or "")
    if kind == "clip":
        item = usage.get("clip_id")
    elif kind == "audio_track":
        item = usage.get("track_id")
    elif kind == "guide_frame":
        item = usage.get("guide_id")
    elif kind in {"generation_job", "queued_reference_input"}:
        item = usage.get("job_id")
    elif kind == "reference_member":
        member_id = usage.get("member_id")
        item = ([usage.get("reference_id"), member_id] if member_id
                else [usage.get("reference_id"), None, usage.get("order")])
    else:
        item = None
    return json.dumps([kind, str(usage.get("asset_id") or ""), str(usage.get("scene_id") or ""),
                       item], separators=(",", ":"))


def _has_pending_frozen_input_usage(usage: dict) -> bool:
    return any(value.get("type") == "queued_reference_input"
               for value in usage.get("usages", []))


def _aggregate_asset_usages(project: TimelineProject, assets: list[Asset]) -> dict:
    usages = []
    for asset in assets:
        usage_payload = _find_asset_usages(project, asset)
        for usage in usage_payload["usages"]:
            usages.append({
                **usage,
                "asset_name": asset.name or os.path.basename(asset.path or "") or asset.asset_id,
                "asset_path": asset.path,
                "asset_type": asset.asset_type,
            })
    usages.sort(key=lambda usage: _usage_sort_key(project, usage))
    return {
        "usages": usages,
        "usage_count": len(usages),
    }


def _favorite_asset_summary(asset: Asset) -> dict:
    return {
        "asset_id": getattr(asset, "asset_id", ""),
        "asset_name": getattr(asset, "name", "") or os.path.basename(getattr(asset, "path", "") or "") or getattr(asset, "asset_id", ""),
        "asset_path": getattr(asset, "path", ""),
        "asset_type": getattr(asset, "asset_type", ""),
    }


def _asset_trash_protection(project: TimelineProject, assets: list[Asset],
                            *, usage: dict | None = None) -> dict:
    # `_aggregate_asset_usages` walks every scene's clips, tracks, guides, references
    # and queue, and reaches the per-project write lock through `hydrate_job`. Callers
    # that already computed it in the worker which loaded the project pass it in, so
    # the scan happens once, there, rather than again on the event loop.
    usage = _aggregate_asset_usages(project, assets) if usage is None else usage
    favorites = [
        _favorite_asset_summary(asset)
        for asset in assets
        if bool(getattr(asset, "favorite", False))
    ]
    return {
        **usage,
        "favorite_count": len(favorites),
        "favorite_asset_ids": [favorite["asset_id"] for favorite in favorites],
        "favorites": favorites,
        "favorite": bool(favorites),
        "protected": usage["usage_count"] > 0 or bool(favorites),
    }


def _asset_trash_conflict_payload(project: TimelineProject, assets: list[Asset], error: str,
                                  *, protection: dict | None = None) -> dict:
    protection = _asset_trash_protection(project, assets) if protection is None else protection
    return {
        "error": error,
        "usages": protection["usages"],
        "usage_count": protection["usage_count"],
        "favorite_count": protection["favorite_count"],
        "favorite_asset_ids": protection["favorite_asset_ids"],
        "favorites": protection["favorites"],
        "favorite": protection["favorite"],
    }


def _resolve_assets_from_ids(project: TimelineProject, asset_ids) -> list[Asset]:
    if not isinstance(asset_ids, list):
        raise ValueError("asset_ids must be a list")

    resolved = []
    seen = set()
    for raw_asset_id in asset_ids:
        asset_id = str(raw_asset_id or "").strip()
        if not asset_id or asset_id in seen:
            continue
        asset = project.get_asset(asset_id)
        if not asset:
            raise FileNotFoundError(f"Asset not found: {asset_id}")
        resolved.append(asset)
        seen.add(asset_id)

    if not resolved:
        raise ValueError("asset_ids is required")
    return resolved


def _delete_asset_cache_files(project: TimelineProject, asset: Asset) -> None:
    cache_paths = _asset_cache_file_paths(project, asset)
    for cache_path in cache_paths:
        if os.path.isfile(cache_path):
            try:
                os.remove(cache_path)
            except OSError:
                logger.warning("Failed to clear asset cache file: %s", cache_path)
    # Proxies are matched by exact name, not listed here; a file a browser still holds
    # is retried by the proxy worker.
    proxy_media.remove_asset_files(project.project_dir, asset.asset_id)


def _asset_storage_key(project: TimelineProject, asset: Asset, *, purpose: str) -> str:
    raw_asset_id = str(getattr(asset, "asset_id", "") or "")
    try:
        return _safe_route_token(raw_asset_id, "asset id")
    except ValueError as exc:
        log_path_quarantine(
            purpose=purpose,
            path=raw_asset_id,
            root=getattr(project, "project_dir", "") or "",
            reason=str(exc),
        )
        return ""


def _asset_cache_key(project: TimelineProject, asset: Asset) -> str:
    return _asset_storage_key(project, asset, purpose="asset cache key")


def _asset_cache_file(project: TimelineProject, asset: Asset, rel_dir: str, filename: str) -> str:
    if not filename:
        return ""
    return resolve_project_path(
        project,
        os.path.join("cache", rel_dir, filename),
        purpose="asset derived cache file",
    )


def _asset_thumbnail_path(project: TimelineProject, asset: Asset) -> str:
    cache_key = _asset_cache_key(project, asset)
    return _asset_cache_file(project, asset, "thumbnails", f"{cache_key}.png") if cache_key else ""


def _asset_cache_file_paths(project: TimelineProject, asset: Asset) -> list[str]:
    cache_key = _asset_cache_key(project, asset)
    if not cache_key:
        return []
    strip_path = _asset_cache_file(project, asset, "thumbnails", f"{cache_key}_strip.jpg")
    return [
        path for path in [
            _asset_cache_file(project, asset, "thumbnails", f"{cache_key}.png"),
            strip_path,
            _asset_cache_file(project, asset, "thumbnails", f"{cache_key}_strip.jpg.json"),
            _asset_cache_file(project, asset, "waveforms", f"{cache_key}.json"),
            _asset_cache_file(project, asset, "waveforms", f"{cache_key}_audio.wav"),
        ]
        if path
    ]


def _exclusive_asset_source_path(
    project: TimelineProject,
    asset: Asset,
    excluded_asset_ids: set[str] | None = None,
    *,
    operation: str = "Asset delete",
) -> str | None:
    """This asset's own source file, or None when nothing may touch it.

    None means either the file is already gone, or a surviving asset still points at
    the same path — moving or deleting it would take media out from under that asset.
    One authority so deletion and staging cannot drift apart.
    """
    source_path = _require_asset_media_source(project, asset, operation=operation)
    if not os.path.isfile(source_path):
        return None

    excluded = excluded_asset_ids or set()
    shared_source = any(
        other.asset_id != asset.asset_id
        and other.asset_id not in excluded
        and other.path == asset.path
        for other in project.assets
    )
    return None if shared_source else source_path


def _delete_asset_source_file(project: TimelineProject, asset: Asset, excluded_asset_ids: set[str] | None = None) -> None:
    source_path = _exclusive_asset_source_path(project, asset, excluded_asset_ids)
    if source_path:
        os.remove(source_path)


TRASH_STAGING_DIRNAME = ".trash-staging"

# Staged paths owned by a live batch in THIS process.
#
# `_sweep_trash_staging` infers intent from disk state: record still present and the
# original path empty means the removal never committed, so restore. That is also the
# exact mid-flight state of a delete gesture — `_apply_project_versioned_sync` holds
# no lock between its load and its save, so a concurrent gallery Refresh lands inside
# the window, "recovers" bytes the gesture is still removing, and the commit then
# drops the record and leaves them for the next scan to adopt as a new asset. The
# resurrection the staging exists to prevent, through the door the sweep opened.
#
# Process liveness is the discriminator a marker file cannot be: a crash leaves the
# same bytes and the same marker, but it does not leave this set populated. Empty
# after a restart is precisely when reconciling is the right answer.
_STAGED_IN_FLIGHT: set[str] = set()
_STAGED_IN_FLIGHT_LOCK = threading.Lock()


def _mark_staged_in_flight(path: str) -> None:
    with _STAGED_IN_FLIGHT_LOCK:
        _STAGED_IN_FLIGHT.add(os.path.normcase(os.path.abspath(path)))


def _clear_staged_in_flight(path: str) -> None:
    with _STAGED_IN_FLIGHT_LOCK:
        _STAGED_IN_FLIGHT.discard(os.path.normcase(os.path.abspath(path)))


def _staged_in_flight(path: str) -> bool:
    with _STAGED_IN_FLIGHT_LOCK:
        return os.path.normcase(os.path.abspath(path)) in _STAGED_IN_FLIGHT


class _StagedMediaBatch:
    """Media moved aside so a refused commit can put it back.

    Emptying the trash used to `os.remove` the bytes and then save, so a lost
    compare-and-swap returned 409 *after* the files were gone and left project
    records pointing at deleted media. `If-Match` could not help: the destruction
    preceded the guard.

    Committing first and deleting afterwards is not the fix either. A failed unlink
    would leave a file under `media/` that `_sync_media_folder` re-registers as a
    brand-new untrashed asset on the next gallery Refresh, resurrecting emptied
    trash under a fresh id — worse than today's failure mode, which keeps the record
    relinkable.

    Staging is the third door. The bytes leave the scanned tree before the commit
    and are unlinked only once the document that dropped them is durable.
    `_snapshot_files_under` skips this directory by name, the way it already skips
    upload staging, so a leaked file is invisible to every scan rather than coming
    back as an asset. Cache files are deliberately NOT staged: thumbnails, strips
    and waveforms are regenerable, so dropping them early costs a rebuild, not data.

    The staged name is the asset id alone — no basename. That keeps the identity a sweep
    needs, and makes the staged path predictable: a fixed `media/.trash-staging/` prefix
    and an id-only leaf, rather than however long a user-influenced filename happens to
    be.

    Predictable is not the same as safe, and the difference is worth stating because
    this replaces an `os.remove` that could not fail this way. The id is VALIDATED, not
    sanitized: `_asset_storage_key` goes through `safe_route_token`, a blocklist that
    rejects separators, `..`, `:`, NUL and encoded separators — containment holds — but
    it caps no length and rejects no other Windows-illegal character. So an id read from
    a tolerated `project.json` can still be 300 characters, or contain `<` or `|`, and
    the move is where that is discovered.

    Length moves the same way. The prefix is 21 characters against `media/`'s 6, so
    staging is shorter only when the basename exceeds the id by more than 15. Ids are 8
    hex by default (`Asset.asset_id`, `timeline_state.py`), so for a short
    discovery-registered name staging LENGTHENS the path — `media/a.png` (11) becomes
    29 — and on a project near the Windows ceiling the removal can now fail where the
    plain unlink would not have.

    Data is safe either way: whichever of `os.makedirs` or `os.replace` raises, `stage`
    re-raises and the gesture's `except BaseException: rollback()` puts earlier moves
    back. What is lost is the quality of the refusal. The delete routes catch `OSError`
    and render a bare 500 — and `except FileNotFoundError` runs first, so the
    path-not-found flavour Windows reports for an over-long path is answered 404, both
    of which describe the failure worse than the structured `unsafe_asset_id` refusal
    seventeen lines down. Expiry: drop this caveat once the staged leaf is proven
    writable before the first move of a batch, which covers length and character alike;
    a length-only pre-check would not.
    """

    def __init__(self, project_dir: str) -> None:
        self._project_dir = project_dir
        self._root = os.path.join(project_dir, "media", TRASH_STAGING_DIRNAME)
        self._moves: list[tuple[str, str, str, str]] = []

    def stage(self, project: TimelineProject, asset: Asset,
              excluded_asset_ids: set[str] | None = None) -> None:
        source_path = _exclusive_asset_source_path(project, asset, excluded_asset_ids)
        if not source_path:
            return
        # An asset id is untrusted input and is never path authority (durable rule).
        # A quarantined id cannot be staged, and staging is what makes the removal
        # reversible — so refuse the gesture rather than delete it irreversibly.
        key = _asset_storage_key(project, asset, purpose="trash staging")
        if not key:
            raise _AssetDeleteRefused({
                "error": f"Asset id cannot be used as a filename: {asset.asset_id!r}",
                "code": "unsafe_asset_id",
            }, status=400)
        os.makedirs(self._root, exist_ok=True)
        staged_path = os.path.join(self._root, key)
        # Claim it before the move: a scan that runs between the rename and the mark
        # would see an unclaimed staged file and "recover" it out from under us.
        _mark_staged_in_flight(staged_path)
        try:
            os.replace(source_path, staged_path)
        except BaseException:
            _clear_staged_in_flight(staged_path)
            raise
        # The RECORDED spelling travels with the move, not just the resolved path:
        # rollback compares it against the committed document, which stores
        # project-relative paths.
        self._moves.append((staged_path, source_path, str(asset.asset_id),
                            _normalize_project_relpath(getattr(asset, "path", "") or "")))

    def rollback(self) -> None:
        """Restore staged media — but only where the document still points at it.

        Whether the *asset* survives is the wrong question. Two different writers can
        leave our bytes unreferenced, and only one of them removes the id:

        * one commits the same removal — the asset is gone entirely;
        * one replaces the asset's media. A replacement whose extension differs mints
          a new path, repoints the record and commits, keeping the id untouched. The
          `os.path.exists(original_path)` guard below does not see it either, because
          moving the path away leaves the old one empty.

        Restoring in either case puts bytes back where nothing records them, and the
        next media scan adopts an unrecorded file under `media/` as a brand-new
        untrashed asset — the resurrection this class exists to prevent. So the
        question is about the PATH: does the committed document still reference the
        location these bytes came from?

        Dropping them when it does not is not a guess. The replacement commit
        (`_streamed_replace_commit`) deletes the old file itself once the path changes
        and no other asset shares it; it skipped it only because we had already moved
        it aside.
        """
        recorded_paths = self._recorded_media_paths()
        unresolved: list[tuple[str, str, str, str]] = []
        for staged_path, original_path, asset_id, original_rel_path in reversed(self._moves):
            if original_rel_path not in recorded_paths:
                # Nothing in the committed document points here any more, so these
                # bytes are unreachable from inside the product and putting them back
                # only makes them a new asset.
                try:
                    os.remove(staged_path)
                except OSError:
                    logger.warning("Could not discard superseded staged media: %s",
                                   staged_path, exc_info=True)
                    unresolved.append(
                        (staged_path, original_path, asset_id, original_rel_path))
                continue
            if os.path.exists(original_path):
                # Something else already occupies the path — a same-extension media
                # replacement or a generated commit that landed while these bytes were
                # aside. It is newer than what we hold; do not clobber it.
                logger.warning("Staged media has been superseded on disk: %s", original_path)
                unresolved.append(
                    (staged_path, original_path, asset_id, original_rel_path))
                continue
            try:
                os.makedirs(os.path.dirname(original_path), exist_ok=True)
                os.replace(staged_path, original_path)
            except OSError:
                # Keep it tracked rather than dropping it: an untracked staged file
                # is media nothing can find again.
                logger.exception("Could not restore staged media to %s", original_path)
                unresolved.append(
                    (staged_path, original_path, asset_id, original_rel_path))
        # Whatever is left is no longer this batch's to protect — a later sweep should
        # be free to reconcile it.
        for move in self._moves:
            _clear_staged_in_flight(move[0])
        self._moves = unresolved
        self._remove_root_if_empty()

    def discard(self) -> None:
        """The document that dropped these committed; the bytes are unreferenced."""
        unresolved: list[tuple[str, str, str, str]] = []
        for move in reversed(self._moves):
            try:
                os.remove(move[0])
            except OSError:
                logger.warning(
                    "Emptied trash left a staged file behind: %s", move[0], exc_info=True)
                unresolved.append(move)
        for move in self._moves:
            _clear_staged_in_flight(move[0])
        self._moves = unresolved
        self._remove_root_if_empty()

    def _recorded_media_paths(self) -> set[str]:
        """Media paths the committed root still references, project-relative.

        Paths rather than asset ids, because an id outlives a replacement that moves
        the media out from under it — see `rollback`. Reading every asset's path also
        answers the sharing case for free: if a second asset has come to point at the
        location we staged from, it is still referenced and the bytes go back.

        An unreadable root means we cannot tell; treat every staged path as still
        referenced so the bytes are restored. An orphan a later sweep can reconcile
        beats media deleted on a guess.
        """
        try:
            with open(os.path.join(self._project_dir, "project.json"), "rb") as handle:
                payload = handle.read()
            # Parsed closed: an open handle fails another process's replace on Windows.
            data = json.loads(payload)
        except (OSError, ValueError):
            logger.warning("Could not read %s to decide a staged-media rollback",
                           self._project_dir, exc_info=True)
            return {move[3] for move in self._moves}
        return {
            _normalize_project_relpath(asset.get("path", ""))
            for asset in (data.get("assets") or [])
            if isinstance(asset, dict)
        }

    def _remove_root_if_empty(self) -> None:
        try:
            os.rmdir(self._root)
        except OSError:
            pass


def _active_snapshot_job(project: TimelineProject, scene_id: str):
    """The running job whose frozen snapshot this scene's bridges must read, hydrated.

    One rule, previously copied into all four bridge routes with cosmetic drift
    between the copies. `hydrate_job` takes the per-project write lock, so this must
    run in a worker: an automatic component migration can hold that lock for seconds,
    and a bare call in a coroutine body stalls the event loop for the rest of it.
    """
    for job in getattr(project, "generation_queue", []) or []:
        if getattr(job, "scene_id", "") != scene_id:
            continue
        if str(getattr(job, "status", "") or "").lower() != "running":
            continue
        params = getattr(job, "params", {}) or {}
        try:
            snapshot_version = (
                int(params.get("snapshot_version", 0) or 0) if isinstance(params, dict) else 0)
        except (TypeError, ValueError, OverflowError):
            snapshot_version = 0
        if snapshot_version > 0:
            from .project_storage import hydrate_job
            return hydrate_job(project, job)
    return None


def _load_scene_for_bridge(request: web.Request, scene_id: str):
    """Load the project, resolve the scene and hydrate its active job in ONE worker.

    Everything the bridge routes do afterwards is in-memory projection, so this call
    is the whole of their project-lock exposure.
    """
    project = _load_project_from_request(request)
    scene = project.get_scene(scene_id)
    if scene is None:
        _mutation_error(f"Scene not found: {scene_id}", 404, "scene_not_found")
    return project, scene, _active_snapshot_job(project, scene_id)


def _sweep_trash_staging(project: TimelineProject) -> bool:
    """Reconcile media stranded in trash staging by a crash or a failed restore.

    A staged file is named for its asset id, so the document can still say what
    should happen to it: if the asset is still recorded, the removal never committed
    and the bytes belong back at its recorded path; if it is not, the removal did
    commit and the bytes are unreferenced. Without this, a process death between the
    move and the unlink would strand user media in a directory every scan
    deliberately ignores, with no path back from inside the product.

    Runs on the media scan, which is the gallery's entry and Refresh point. Returns True
    when a file was restored — a filesystem fact, for logging and tests. It is NOT a
    dirty flag and must not be fed to one: a restore only puts bytes back at a path the
    document already records, and media presence is computed per request rather than
    stored, so nothing here needs saving. `_sync_media_folder` says so where it drops
    this result on the floor.

    Narrower than `_StagedMediaBatch.rollback`, and deliberately so. The staged name
    carries the asset id and nothing else, so this pass cannot tell which path the bytes
    came from and has to trust the record's current one. That is
    sound for the case it exists for: a process death between the move and the commit
    leaves the pre-stage document on disk, where the recorded path IS the origin. It is
    only wrong if a writer repointed the asset's media after the stage and before the
    crash, which would restore old bytes under the new name. Expiry: remove this
    caveat once a staged file can carry its origin path without lengthening the staged
    path — a sidecar index under the staging root would do it.
    """
    root = os.path.join(getattr(project, "project_dir", "") or "", "media", TRASH_STAGING_DIRNAME)
    if not os.path.isdir(root):
        return False
    recorded = {str(getattr(asset, "asset_id", "") or ""): asset
                for asset in (getattr(project, "assets", None) or [])}
    restored = False
    try:
        staged_names = os.listdir(root)
    except OSError:
        # Another scan on this project swept the root and `os.rmdir`d it between the
        # `isdir` above and here — concurrent Refreshes are ordinary now that project
        # routes run on their own pool. A janitor losing a race has nothing to report
        # and must not take the gallery refresh down with it: the caller's await sits
        # outside the route's try, so an escape here is a 500 on the whole refresh.
        return False
    for name in staged_names:
        staged_path = os.path.join(root, name)
        if not os.path.isfile(staged_path):
            continue
        if _staged_in_flight(staged_path):
            # A delete gesture in this process owns it. Its on-disk state is
            # indistinguishable from a crash, so only liveness can tell them apart.
            continue
        asset = recorded.get(name)
        if asset is None:
            try:
                os.remove(staged_path)
            except OSError:
                logger.warning("Could not reclaim staged media %s", staged_path, exc_info=True)
            continue
        # `_asset_abspath`, not the raising `_require_asset_media_source`. That one is a
        # gate for destructive gestures — refusing to empty the trash on a record it
        # cannot resolve is right. This is a best-effort reconciliation pass that now
        # runs first in every media scan, so a single unresolvable record must not take
        # the gallery refresh down with it, and strand its own staged media in the
        # process: this sweep is the only way those bytes come back. `_asset_abspath`
        # still calls `log_path_quarantine`, so a quarantined path stays on the record.
        original_path = _asset_abspath(project, asset)
        if not original_path or os.path.exists(original_path):
            continue
        try:
            os.makedirs(os.path.dirname(original_path), exist_ok=True)
            os.replace(staged_path, original_path)
            restored = True
            logger.info("Restored staged media for asset %s", name)
        except OSError:
            logger.warning("Could not restore staged media for asset %s", name, exc_info=True)
    try:
        os.rmdir(root)
    except OSError:
        pass
    return restored


def _apply_asset_delete_gesture(request: web.Request, route_key: str, build_payload):
    """Run a media-destroying mutation with its whole staging lifecycle in ONE worker.

    The stage → commit → discard-or-rollback decision must not straddle the event-loop
    boundary. `asyncio.to_thread` cannot cancel a worker: if the awaiting task is
    cancelled — aiohttp does this on shutdown, and on client disconnect when
    `handler_cancellation` is on — a rollback scheduled from an exception handler would
    run concurrently with a commit still in flight, mutating the same batch from two
    threads. Keeping the terminal step in the worker makes the ordering unconditional.
    """
    batch: list[_StagedMediaBatch] = []

    def apply_fn(project: TimelineProject) -> tuple[bool, dict]:
        if batch:
            # A CAS retry recomputes the target set, so undo the previous attempt's
            # moves and start from the document as it now stands.
            batch.pop().rollback()
        staged = _StagedMediaBatch(project.project_dir)
        batch.append(staged)
        return build_payload(project, staged)

    try:
        project, payload = _commit_registered_write(request, route_key, apply_fn)
    except BaseException:
        if batch:
            batch[-1].rollback()
        raise
    if batch:
        # Durable metadata no longer references these bytes, so they can go. A failed
        # unlink leaks inside the staging directory, which every scan skips by name.
        batch[-1].discard()
    return project, payload


class _AssetDeleteRefused(Exception):
    """A refusal raised inside a worker, carrying the body the route must render.

    These refusals have structured bodies (`usages`, `usage_count`) that predate the
    `{error, code}` mutation-error shape and that the gallery reads, so they are
    carried verbatim rather than flattened through `_mutation_json_error`. `PUT /project`
    carries `prompt_context_profile_in_use` (its top-level `usages`) the same way.
    """

    def __init__(self, body: dict, status: int = 409) -> None:
        super().__init__(str(body.get("error", "Asset delete refused")))
        self.body = body
        self.status = status


_GALLERY_ASSET_FIELDS = ("name", "folder", "favorite", "trashed_at", "trash_previous_folder")


def _gallery_slice(project: TimelineProject, assets) -> tuple:
    """What an asset or folder route writes: the folder list and the gallery fields of the
    assets it touches. An attempt compares it before and after to decide `changed`, so a
    write is skipped (and verified) only when the attempt proves it changed nothing."""
    metadata = project.metadata if isinstance(project.metadata, dict) else {}
    return (
        tuple(metadata.get("asset_folders") or ()),
        tuple((asset.asset_id, *(getattr(asset, field, None) for field in _GALLERY_ASSET_FIELDS))
              for asset in assets),
    )


def _move_asset_to_folder(asset: Asset, folder: str) -> None:
    """Put ``asset`` in ``folder``. An asset in Trash keeps no live folder: the move
    retargets where Restore puts it (`trash_previous_folder`). The gallery can send one
    (Manage mode: a selection with trashed rows checked, dragged onto a folder), and a
    re-applied move can meet an asset another writer trashed between attempts."""
    if _asset_is_trashed(asset):
        asset.trash_previous_folder = folder
    else:
        asset.folder = folder


async def _run_registered_route_write(request: web.Request, route_key: str, apply_fn, *,
                                        body: dict | None = None):
    """Commit a registered route through `_commit_registered_write` in one worker and
    render its refusals: `(project, payload), None` or `None, response`.

    The refusal arms are folder delete's: a structured body carried verbatim
    (`_AssetDeleteRefused`, which `PUT /project` also uses for a profile still in use), a
    mutation error, a missing project or asset (404) and a bad request (400). A version
    conflict and a busy project reach the middleware (409/503).
    """
    try:
        return await run_project_io(_commit_registered_write, request, route_key, apply_fn,
                                    body=body), None
    except _AssetDeleteRefused as exc:
        return None, web.json_response(exc.body, status=exc.status)
    except ProjectMutationRequestError as exc:
        return None, _mutation_json_error(exc)
    except FileNotFoundError as exc:
        return None, _json_error(str(exc), 404)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Both are `ValueError`s, raised by an unreadable `project.json`: a server
        # fault, never the request's.
        raise
    except ValueError as exc:
        return None, _json_error(str(exc), 400)


def _parse_trashed_at(asset: Asset) -> datetime | None:
    trashed_at = str(getattr(asset, "trashed_at", "") or "").strip()
    if not trashed_at:
        return None
    try:
        return datetime.fromisoformat(trashed_at)
    except ValueError:
        return None


def _expired_trashed_assets(
    project: TimelineProject,
    retention_days: int = TRASH_RETENTION_DAYS,
    max_size_mb: float | None = None,
) -> list[Asset]:
    """The trashed assets the retention policy removes from THIS document: every one
    older than ``retention_days``, then, while the rest of Trash is over the decimal-MB
    cap, the oldest of the rest. It chooses only; `_commit_sync_purge` deletes."""
    retention_days = max(0, int(retention_days if retention_days is not None else TRASH_RETENTION_DAYS))
    chosen: list[Asset] = []
    for asset in project.assets:
        parsed = _parse_trashed_at(asset)
        if not parsed:
            continue
        compare_now = datetime.now(parsed.tzinfo) if parsed.tzinfo else datetime.now()
        if parsed <= (compare_now - timedelta(days=retention_days)):
            chosen.append(asset)
    if max_size_mb is None:
        return chosen

    chosen_ids = {asset.asset_id for asset in chosen}
    max_size_bytes = int(max(0.0, float(max_size_mb)) * MB_BYTES_DECIMAL)
    remaining = [
        asset for asset in project.assets
        if getattr(asset, "trashed_at", "") and _parse_trashed_at(asset)
        and asset.asset_id not in chosen_ids
    ]
    sizes = {}
    for asset in remaining:
        try:
            sizes[asset.asset_id] = _asset_file_size(_asset_abspath(project, asset))
        except ValueError:
            sizes[asset.asset_id] = 0  # a quarantined source is skipped at deletion
    total_size = sum(sizes.values())
    if total_size <= max_size_bytes:
        return chosen

    def oldest_first(asset: Asset):
        parsed = _parse_trashed_at(asset)
        if parsed and parsed.tzinfo:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return (parsed or datetime.min, asset.asset_id)

    for asset in sorted(remaining, key=oldest_first):
        if total_size <= max_size_bytes:
            break
        chosen.append(asset)
        total_size -= sizes.get(asset.asset_id, 0)
    return chosen


def _commit_sync_purge(
    project: TimelineProject,
    retention_days: int = TRASH_RETENTION_DAYS,
    max_size_mb: float | None = None,
    *,
    reload_project,
) -> TimelineProject:
    """The Trash purge's own commit: media leaves the disk only once the document that
    drops it has committed.

    Each attempt chooses on its own document, stages each source through
    `_StagedMediaBatch` and removes the record, then saves against the version it
    loaded, with a bump and a notify like any other deletion. Only after that save
    returns are the staged bytes unlinked and the caches and proxies cleared; a
    conflict or any failure puts the bytes back first. An asset that cannot be staged
    (an unsafe id, a quarantined source, a path staging cannot take) or that a pending
    generation has frozen as an input is skipped and stays in Trash.

    The purge is background policy, not a user gesture: when it loses every attempt,
    or another process holds the project, it returns the committed document with
    nothing purged, and the next sync tries again.
    """
    for attempt in range(3):
        base_modified_at = str(getattr(project, "modified_at", "") or "")
        staged = _StagedMediaBatch(project.project_dir)
        purged: list[Asset] = []
        # One guard over the whole attempt: whatever escapes it (a usage scan that
        # cannot read storage, a reload that fails) puts the staged bytes back first.
        try:
            for asset in _expired_trashed_assets(project, retention_days, max_size_mb):
                try:
                    usage = _aggregate_asset_usages(project, [asset])
                    if _has_pending_frozen_input_usage(usage):
                        logger.info("Kept trashed asset %s: a pending generation uses it as an input",
                                    asset.asset_id)
                        continue
                    staged.stage(project, asset)
                except _AssetDeleteRefused as exc:
                    logger.warning("Skipping trashed asset purge: %s", exc)
                    continue
                except ValueError as exc:
                    logger.warning("Skipping trashed asset purge for quarantined source %s: %s",
                                   getattr(asset, "path", ""), exc)
                    continue
                except OSError as exc:  # PermissionError included
                    logger.warning("Could not stage trashed asset %s for purge: %s",
                                   getattr(asset, "path", ""), exc)
                    continue
                project.remove_asset(asset.asset_id)
                purged.append(asset)
            if not purged:
                staged.discard()
                return project
            save_project(project, expected_modified_at=base_modified_at,
                         lock_wait=COMMIT_LOCK_WAIT_SECONDS)
        except ProjectVersionConflict:
            # Back on disk before the reload, so the next attempt chooses from a
            # document and a folder that agree.
            staged.rollback()
            if attempt >= 2:
                logger.info("Trash purge lost three attempts to other writers; the next sync retries")
                return reload_project()
            project = reload_project()
            continue
        except ProjectBusyError:
            staged.rollback()
            return reload_project()
        except BaseException:
            staged.rollback()
            raise
        staged.discard()
        for asset in purged:
            _delete_asset_cache_files(project, asset)
        return project
    return project


def _list_render_cache_entries(project_or_dir: str) -> list[dict]:
    return list_render_cache_entries(project_or_dir)


def _trash_project_asset_folder(project: TimelineProject, folder: str) -> tuple[list[str], list[Asset]]:
    current = _normalize_asset_folder(folder)
    if not current:
        raise ValueError("Folder is required")

    all_folders = _collect_asset_folders(project)
    descendants = _folder_descendants(current, all_folders)
    if not descendants:
        raise FileNotFoundError(f"Folder not found: {current}")

    # Already in Trash stays as it is: re-trashing would restart its retention.
    assets_to_trash = [asset for asset in _find_assets_in_folder(project, current)
                       if not _asset_is_trashed(asset)]
    _require_asset_media_sources(project, assets_to_trash, operation="Asset folder trash")
    for asset in assets_to_trash:
        _trash_project_asset(project, asset)

    remaining_folders = [
        candidate for candidate in all_folders
        if candidate not in descendants
    ]
    folders = _set_asset_folders(project, remaining_folders)
    return folders, assets_to_trash


def _delete_project_asset_folder(project: TimelineProject, folder: str) -> tuple[list[str], list[Asset]]:
    current = _normalize_asset_folder(folder)
    if not current:
        raise ValueError("Folder is required")

    all_folders = _collect_asset_folders(project)
    descendants = _folder_descendants(current, all_folders)
    if not descendants:
        raise FileNotFoundError(f"Folder not found: {current}")

    assets_to_delete = _find_assets_in_folder(project, current)
    _require_asset_media_sources(project, assets_to_delete, operation="Asset folder delete")
    deleted_ids = {asset.asset_id for asset in assets_to_delete}
    for asset in assets_to_delete:
        _delete_asset_source_file(project, asset, deleted_ids)
        _delete_asset_cache_files(project, asset)

    for asset in list(assets_to_delete):
        project.remove_asset(asset.asset_id)

    remaining_folders = [
        candidate for candidate in all_folders
        if candidate not in descendants
    ]
    folders = _set_asset_folders(project, remaining_folders)
    return folders, assets_to_delete


def _update_asset_references_for_path(project: TimelineProject, old_path: str, new_path: str) -> None:
    if not old_path or old_path == new_path:
        return

    for scene in project.scenes:
        for clip in scene.clips:
            if clip.source_path == old_path:
                clip.source_path = new_path
        for track in scene.audio_tracks:
            if track.source_path == old_path:
                track.source_path = new_path


class _StreamedAssetChanged(RuntimeError):
    pass


def _asset_cache_lock(project: TimelineProject, asset: Asset) -> threading.Lock:
    from .thumbnail_service import asset_cache_lock

    return asset_cache_lock(project.project_dir, asset.asset_id)


def _apply_uploaded_metadata(
    asset: Asset,
    metadata: dict,
    asset_type: str,
    artifact_kind: str,
    source_path: str,
) -> None:
    asset.width = metadata["width"]
    asset.height = metadata["height"]
    asset.frame_count = metadata["frame_count"]
    asset.fps = metadata["fps"]
    asset.duration_sec = metadata["duration_sec"]
    asset.sample_rate = metadata["sample_rate"]
    asset.has_audio = metadata["has_audio"]
    asset.has_audio_checked = asset_type == "video" and _metadata_checked_for_asset(asset_type, metadata)
    asset.duration_checked = asset_type == "audio" and _metadata_checked_for_asset(asset_type, metadata)
    asset.media_probe_signature = _media_probe_signature(source_path)
    asset.artifact_kind = artifact_kind if asset_type == "artifact" else ""
    if asset_type == "video":
        apply_color_metadata(asset, metadata)
    else:
        apply_color_metadata(asset, {})


def _same_path_import_placeholder(asset: Asset) -> bool:
    from .project_storage import has_generation_provenance
    return (
        not str(getattr(asset, "trashed_at", "") or "")
        and not str(getattr(asset, "prompt", "") or "")
        and not has_generation_provenance(asset)
        and not str(getattr(asset, "folder", "") or "")
    )


def _unique_import_destination(project: TimelineProject, filename: str) -> tuple[str, str]:
    safe_name = sanitize_filename_component(filename, fallback="imported_media")
    known = {_normalize_project_relpath(getattr(asset, "path", "") or "") for asset in project.assets}
    for _attempt in range(128):
        rel_path = os.path.join("media", f"{uuid.uuid4().hex[:8]}_{safe_name}")
        abs_path = resolve_project_path(project, rel_path, purpose="streamed asset destination")
        if abs_path and _normalize_project_relpath(rel_path) not in known and not os.path.lexists(abs_path):
            return rel_path, abs_path
    raise RuntimeError("Could not allocate a unique project media path")


def _allocate_asset_id(project: TimelineProject) -> str:
    known = {str(getattr(asset, "asset_id", "") or "") for asset in project.assets}
    for _attempt in range(128):
        candidate = uuid.uuid4().hex[:8]
        if candidate not in known:
            return candidate
    raise RuntimeError("Could not allocate a unique asset id")


def _probe_staged_media(staged_path: str) -> tuple[str, str, dict]:
    """``(asset_type, artifact_kind, metadata)`` of a staged file; a media file that
    cannot be probed raises (`MediaProbeError`/`ValueError`)."""
    asset_type, artifact_kind = _classify_asset_for_registration(staged_path)
    metadata = _extract_asset_media_metadata(
        staged_path,
        asset_type,
        strict=_media_asset_requires_probe(asset_type),
    )
    return asset_type, artifact_kind, metadata


@dataclass
class _StagedRegistration:
    """One staged file `_commit_staged_registrations` publishes and registers.
    ``origin_key``: an added output's (`output_assets`); an earlier asset with the
    same key makes this one ``existing_id`` instead of a second asset."""
    staged_path: str
    filename: str
    folder: str
    probe: tuple
    generation_params: dict | None = None
    origin_key: str = ""
    rel_path: str = ""
    final_path: str = ""
    asset: Asset | None = None
    existing_id: str = ""


def _streamed_import_commit(project_dir: str, staged_path: str, filename: str, folder: str) -> tuple[TimelineProject, Asset]:
    registration = _StagedRegistration(staged_path, filename, folder, _probe_staged_media(staged_path))
    project = _commit_staged_registrations(project_dir, [registration])
    return project, registration.asset


def _asset_with_origin_key(project: TimelineProject, key: str, skip: Asset | None = None) -> Asset | None:
    """The untrashed asset an earlier Add to Gallery of this output made; the lean
    summary only, never a hydration (`output_assets.asset_origin_key`)."""
    if not key:
        return None
    for asset in project.assets:
        if asset is skip or _asset_is_trashed(asset):
            continue
        if output_assets.asset_origin_key(asset) == key:
            return asset
    return None


def _commit_staged_registrations(project_dir: str, registrations: list) -> TimelineProject:
    """Publish staged files at fresh `media/` paths and register them in ONE commit
    (streamed import: one file; Add to Gallery: a batch). Each file is published
    first; every attempt then reloads, upgrades a sync placeholder already at a
    file's path in place (keeping its id), or adds the asset with a fresh id. An
    added output whose origin key an untrashed asset already has (an earlier add,
    another page's) becomes ``existing_id``: checked on every attempt, its own
    placeholder dropped and its file removed after the commit. Until the commit is
    known, any failure removes every published file no asset references.

    An output already added in the first load is never published: concurrent adds
    to one project hold the upload volume lock through their commit, so that load
    decides them, and a repeat's file never sits in `media/` for a sync to find.
    The per-attempt check stays for a writer outside that lock.

    `_commit_derived_image` publishes and registers a derived image the same way
    (placeholder upgrade, cleanup of an unregistered file); a fix to either belongs in both.
    """
    first_project = load_project(project_dir)
    published: list[tuple[str, str]] = []
    candidates: list[Asset] = []
    try:
        for registration in registrations:
            earlier = _asset_with_origin_key(first_project, registration.origin_key)
            if earlier is not None:
                registration.existing_id = earlier.asset_id
                candidates.append(None)
                continue
            asset_type, artifact_kind, metadata = registration.probe
            rel_path, final_path = _unique_import_destination(first_project, registration.filename)
            candidate = Asset(
                asset_id=_allocate_asset_id(first_project),
                name=registration.filename,
                asset_type=asset_type,
                artifact_kind=artifact_kind,
                path=rel_path,
            )
            if registration.folder:
                candidate.folder = _normalize_asset_folder(registration.folder)
            if registration.generation_params:
                candidate.generation_params = copy.deepcopy(registration.generation_params)
            _apply_uploaded_metadata(candidate, metadata, asset_type, artifact_kind, registration.staged_path)
            atomic_replace(registration.staged_path, final_path)
            published.append((rel_path, final_path))
            registration.rel_path, registration.final_path = rel_path, final_path
            candidate.media_probe_signature = _media_probe_signature(final_path)
            candidates.append(candidate)

        last_conflict = None
        for _attempt in range(3):
            current = load_project(project_dir)
            base_modified_at = str(getattr(current, "modified_at", "") or "")
            changed = False
            for registration, candidate in zip(registrations, candidates):
                if candidate is None:
                    continue  # added before; nothing was published for it
                asset_type, artifact_kind, metadata = registration.probe
                registration.asset, registration.existing_id = None, ""
                same_path = current.asset_for_source_path(registration.rel_path)
                earlier = _asset_with_origin_key(current, registration.origin_key, skip=same_path)
                if earlier is not None:
                    # A repeat of an output already added: no second asset. Its file goes
                    # after the commit; a sync placeholder that found it goes with it.
                    if same_path is not None and _same_path_import_placeholder(same_path):
                        current.remove_asset(same_path.asset_id)
                        changed = True
                    registration.existing_id = earlier.asset_id
                    continue
                if same_path is not None:
                    # Asset sync can observe the atomically published file before the
                    # registry save. Upgrade that discovery record instead of duplicating it.
                    if _same_path_import_placeholder(same_path):
                        preserved_id = same_path.asset_id
                        same_path.name = candidate.name
                        same_path.asset_type = candidate.asset_type
                        same_path.path = candidate.path
                        same_path.folder = candidate.folder
                        _apply_uploaded_metadata(same_path, metadata, asset_type, artifact_kind,
                                                 registration.final_path)
                        if registration.generation_params:
                            same_path.generation_params = copy.deepcopy(registration.generation_params)
                        same_path.asset_id = preserved_id
                        registration.asset = same_path
                    else:
                        registration.asset = same_path
                else:
                    if current.get_asset(candidate.asset_id) is not None:
                        candidate.asset_id = _allocate_asset_id(current)
                    current.add_asset(candidate)
                    registration.asset = candidate
                if candidate.folder:
                    _ensure_asset_folder(current, candidate.folder)
                changed = True
            if not changed:
                # Every output was added before: nothing to write.
                break
            try:
                # This request's own commit, armed per attempt (`write_request`).
                with write_request.commit_of_request(current.project_dir, base_modified_at):
                    save_project(current, expected_modified_at=base_modified_at)
                break
            except ProjectVersionConflict as exc:
                last_conflict = exc
        else:
            if last_conflict is not None:
                raise last_conflict
            raise RuntimeError("Import commit retry loop exhausted")
    except Exception:
        _discard_unreferenced_files(project_dir, published)
        raise
    _discard_unreferenced_files(
        project_dir, [(registration.rel_path, registration.final_path)
                      for registration in registrations if registration.existing_id and registration.final_path],
        committed=current)
    return current


def _output_project_role(project: TimelineProject, path: str) -> tuple[str, Asset | None]:
    """Whether a run output's file is already this project's, by real path:
    ``("media", asset)`` for a file in its media (``asset`` None when no untrashed
    asset is registered there yet), ``("bridge", asset)`` for a Save Bridge cache
    file (``asset`` the one the bridge registered for it, if found), ``("project",
    None)`` elsewhere in the project folder, ``("", None)`` outside it."""
    try:
        real = os.path.realpath(path)
        root = os.path.realpath(project.project_dir)
        if os.path.commonpath([os.path.normcase(root), os.path.normcase(real)]) != os.path.normcase(root):
            return "", None
    except (OSError, ValueError):
        return "", None

    def within(base: str) -> bool:
        try:
            return os.path.commonpath([os.path.normcase(base), os.path.normcase(real)]) == os.path.normcase(base)
        except ValueError:
            return False

    media_root = project_media_root(project)
    media_real = os.path.realpath(media_root) if media_root else ""
    if media_real and within(media_real):
        rel = "media/" + os.path.relpath(real, media_real).replace("\\", "/")
        asset = _project_asset_for_source_path(project, rel)
        return "media", (asset if asset is not None and not _asset_is_trashed(asset) else None)
    if within(os.path.realpath(os.path.join(project.project_dir, "cache", "bridge_out"))):
        return "bridge", _bridge_registered_asset(project, real)
    return "project", None


# How far back a Save Bridge cache file's registered asset is looked for: the bridge
# registers within moments of its run, and its cache files go after a minute.
_BRIDGE_LOOKBACK_ASSETS = 256


def _bridge_registered_asset(project: TimelineProject, path: str) -> Asset | None:
    """The asset a Save Bridge registered for one of its cache files: the bridge
    publishes by hard link, so the media file is the same file. None when the bridge
    copied instead, or has not registered it yet."""
    extension = os.path.splitext(path)[1].lower()
    for asset in reversed(project.assets[-_BRIDGE_LOOKBACK_ASSETS:]):
        if _asset_is_trashed(asset) or os.path.splitext(str(asset.path or ""))[1].lower() != extension:
            continue
        media_path = project_media_path(project, asset.path, purpose="bridge asset lookup", log=False)
        try:
            if media_path and os.path.samefile(media_path, path):
                return asset
        except OSError:
            continue
    return None


# The View pane frame route's answer to a refused output (`_check_output_item`).
_OUTPUT_FRAME_REFUSALS = {
    "invalid_file": (400, "The output's file is not one ComfyUI serves."),
    "missing_file": (404, "The output's file is no longer on disk."),
    "not_in_run": (404, "ComfyUI no longer keeps this output's run."),
    "changed": (409, "The output's file was rewritten after the pane showed it."),
}


def _check_output_item(raw) -> dict:
    """One run output a request names (``{prompt_id, source, file, revision?}``),
    checked: a plain file inside ComfyUI's folders that the named run published
    (`output_assets.resolve`), whose bytes are still the ones the pane showed
    (``revision``) or a hold recorded. ``{"code": ""|refusal, "file", "path",
    "info" (its lstat), "resolved", "revision"}``. Shared by Add to Gallery and the
    View pane's Add Frame to Guides. Blocking: stats, history."""
    from stat import S_ISREG

    from .run_output_routes import _file_path

    raw = raw if isinstance(raw, dict) else {}
    checked: dict = {"code": "", "file": None, "path": "", "info": None, "resolved": None, "revision": ""}
    file = output_media.clean_file(raw.get("file"))
    path = _file_path(file) if file is not None else None
    if file is None or not path:
        checked["code"] = "invalid_file"
        return checked
    checked.update(file=file, path=path)
    try:
        info = os.lstat(path)
    except OSError:
        checked["code"] = "missing_file"
        return checked
    if not S_ISREG(info.st_mode) or _is_reparse_entry(path):
        checked["code"] = "missing_file"
        return checked
    checked["info"] = info
    resolved = output_assets.resolve(raw.get("prompt_id"), raw.get("source"), file)
    if resolved is None:
        checked["code"] = "not_in_run"
        return checked
    checked["resolved"] = resolved
    revision = f"{info.st_size}:{info.st_mtime_ns}"
    checked["revision"] = revision
    shown = raw.get("revision")
    if (isinstance(shown, str) and shown and shown != revision) or \
            (resolved.held_stat and tuple(resolved.held_stat) != (info.st_size, info.st_mtime_ns)):
        # The file was rewritten since the pane (or the hold) showed it: its bytes
        # are not that run's output, so they would carry false provenance.
        checked["code"] = "changed"
    return checked


def _check_text_item(raw: dict) -> dict:
    """One inline text a request names (``{prompt_id, source, key}``, Plan A Phase 3),
    in `_check_output_item`'s shape: ``data`` is the text as UTF-8, the whole text
    (`output_assets.resolve_text`). ``not_in_run`` when neither the run, a hold nor
    history has it; ``empty_text`` for an empty one (import refuses 0-byte files too).
    Blocking: history."""
    checked: dict = {"code": "", "file": None, "path": "", "info": None, "resolved": None, "revision": "",
                     "data": None}
    key = raw.get("key")
    if not isinstance(key, str) or not key or len(key) > 200:
        checked["code"] = "invalid_file"
        return checked
    resolved = output_assets.resolve_text(raw.get("prompt_id"), raw.get("source"), key)
    if resolved is None:
        checked["code"] = "not_in_run"
        return checked
    checked["resolved"] = resolved
    data = str(resolved.entry.get("text") or "").encode("utf-8", "replace")
    if not data:
        checked["code"] = "empty_text"
        return checked
    checked["data"] = data
    return checked


def _plan_output_adds(project: TimelineProject, items: list, scene_hint: str, title_hint: str) -> list[dict]:
    """What Add to Gallery does with each requested output, in request order:
    ``state`` "new" (copy it), "existing" (``asset_id``), "same_as" (a repeat of item
    ``twin`` of this request) or "refused" (``code``). An inline text (an item with
    ``key`` and no ``file``) is written as a ``.txt``; its ``data`` replaces ``path``.
    Blocking: stats, history."""
    plans: list[dict] = []
    seen: dict[str, int] = {}
    taken: dict[str, set] = {}  # folder -> display names in use, this batch included
    for index, raw in enumerate(items):
        plan: dict = {"position": 0, "state": "refused", "code": ""}
        plans.append(plan)
        position = raw.get("position") if isinstance(raw, dict) else None
        if isinstance(position, bool) or not isinstance(position, int) \
                or not 1 <= position <= output_media.MAX_ENTRIES_PER_NODE:
            raise ValueError(f"items[{index}].position must be 1 to {output_media.MAX_ENTRIES_PER_NODE}")
        plan["position"] = position
        if raw.get("file") is None and "key" in raw:
            checked = _check_text_item(raw)
            if checked["code"]:
                plan["code"] = checked["code"]
                continue
            resolved = checked["resolved"]
            key = output_assets.text_origin_key(resolved.prompt_id, resolved.source, raw["key"])
            _plan_new_output(plan, project, resolved, key, ".txt", position, scene_hint, title_hint, seen, index,
                             taken, data=checked["data"])
            continue
        checked = _check_output_item(raw)
        file, path, info, resolved = checked["file"], checked["path"], checked["info"], checked["resolved"]
        if checked["code"] and checked["code"] != "changed":
            plan["code"] = checked["code"]
            continue
        role, asset = _output_project_role(project, path)
        if role in {"media", "bridge"} or resolved.class_type in output_assets.SAVE_NODE_CLASSES:
            # Saved already: by a Sonder save node, or a Save Bridge's external saver.
            if asset is not None:
                plan.update(state="existing", asset_id=asset.asset_id)
            else:
                plan["code"] = "saved_by_save_node"
            continue
        if checked["code"] == "changed":
            plan["code"] = "changed"
            continue
        revision = checked["revision"]
        key = output_assets.origin_key(resolved.prompt_id, resolved.source, file, revision)
        extension = os.path.splitext(file["filename"])[1].lower()
        extension = extension if len(extension) <= 16 else ""
        _plan_new_output(plan, project, resolved, key, extension, position, scene_hint, title_hint, seen, index,
                         taken, path=path, revision=revision, stat=(info.st_size, info.st_mtime_ns))
    return plans


def _plan_new_output(plan: dict, project: TimelineProject, resolved, key: str, extension: str, position: int,
                     scene_hint: str, title_hint: str, seen: dict, index: int, taken: dict, *,
                     path: str = "", revision: str = "", stat=None, data: bytes | None = None) -> None:
    """An output not refused: ``existing`` when an earlier add has its origin key,
    ``same_as`` an earlier item of this request, else ``new`` with its folder and a
    display name no other asset of that folder has (this batch included)."""
    earlier = _asset_with_origin_key(project, key)
    if earlier is not None:
        plan.update(state="existing", asset_id=earlier.asset_id)
        return
    if key in seen:
        plan.update(state="same_as", twin=seen[key])
        return
    seen[key] = index
    scene = output_assets.scene_of(resolved, project, scene_hint)
    title = resolved.title or title_hint or "output"
    folder = output_assets.asset_folder(scene)
    if folder not in taken:
        taken[folder] = {asset.name for asset in project.assets
                         if not _asset_is_trashed(asset) and (asset.folder or "") == folder}
    name = output_assets.display_name(title, project, scene, resolved.finished_at, position, extension)
    if name in taken[folder]:
        # Two nodes with one title in one run: the node id tells them apart.
        stem = name[:len(name) - len(extension)] if extension else name
        name = f"{stem}_{output_media_safe_token(resolved.source)}{extension}"
        suffix = 2
        while name in taken[folder]:
            name = f"{stem}_{output_media_safe_token(resolved.source)}-{suffix}{extension}"
            suffix += 1
    taken[folder].add(name)
    plan.update(state="new", path=path, data=data, resolved=resolved, scene=scene, revision=revision, key=key,
                folder=folder, name=name, stat=stat)


def output_media_safe_token(value) -> str:
    """A node id as a name part: letters, digits, `-` and `_` only."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "")).strip("-")[:32] or "node"


def _output_registrations(project: TimelineProject, fresh: list[dict], staged: list) -> list[_StagedRegistration]:
    """The staged outputs to register, each probed and with its provenance; an item
    that was not staged or cannot be probed keeps its own code. Blocking."""
    registrations = []
    for plan, copied in zip(fresh, staged):
        if copied.code or not copied.path:
            plan["code"] = copied.code or "missing_file"
            continue
        try:
            probe = _probe_staged_media(copied.path)
        except (ValueError, MediaProbeError) as exc:
            logger.info("Add to Gallery: an output could not be probed: %s", exc)
            plan["code"] = "probe_failed"
            continue
        params = output_assets.build_params(plan["resolved"], project, plan["scene"], copied.path,
                                            plan["revision"], plan["key"])
        registration = _StagedRegistration(copied.path, plan["name"], plan["folder"], probe,
                                           generation_params=params, origin_key=plan["key"])
        plan["registration"] = registration
        registrations.append(registration)
    return registrations


def _derived_image_conflict_response() -> web.Response:
    """Add Frame to Guides' answer to a version conflict raised by `_commit_derived_image`.

    A conflict there comes after the image was published, and its cleanup may leave a
    sync placeholder at the path, so a resend could make a second asset: it is coded
    (`derived_image_conflict`), never the middleware's `project_version_conflict`, which
    the browser's shared helper retries (write pipeline Phase 5). A stale `If-Match` is
    still refused by the route's validated load, before anything is read or staged, and
    that one is retried."""
    return web.json_response({
        "error": "The project changed while the frame was saved. Try again.",
        "code": "derived_image_conflict",
    }, status=409)


def _commit_derived_image(request: web.Request, route_key: str, route_project: TimelineProject,
                          media_dir: str, filename: str, produce, build_candidate, check_source
                          ) -> tuple[TimelineProject, str, str, str]:
    """Add Frame to Guides' commit: one worker owns the image file from its first byte to
    the committed asset, so a failure or a cancelled request never leaves an unregistered
    file in Media or a second asset.

    1. ``produce(staged_path)`` writes the PNG (the frame decode, or the browser's bytes)
       into an upload-staging file (`owned_staging_file`): invisible to media sync, left
       alone by the stale-part sweep, and removed by this worker however it ends.
    2. The file is published at a fresh `media/` path with `atomic_replace`; the path is
       chosen against the route's validated load (``route_project``, read only here),
       a random name and the disk, and any asset found at it later is checked per attempt.
    3. The project is loaded fresh, after the publish, and committed through
       `_commit_registered_write(first_project=...)` as an identity create. Each attempt
       re-checks the source (``check_source`` refuses with 409 `source_changed`), then
       upgrades a sync placeholder already registered at the path in place, keeping its
       id, or adds ``build_candidate(produced)`` with a fresh id. Any other asset at the
       path is a 409.
    4. Until the commit is known, any failure reloads and unlinks the published file if no
       asset references it (a placeholder that adopted it keeps it).

    Runs on the project pool through `run_project_io`, whose task keeps running once
    started even when the request is cancelled; that is what makes this worker the
    file's only owner. Returns ``(project, asset_id, final_path, signature)``.

    Residual: a sync discovery save, which does not bump the version, landing after the
    fresh load is overwritten by attempt 1, as any non-bumping save can be; this route's
    asset is then the only one at the path.

    `_commit_staged_registrations` publishes and registers an upload the same way
    (placeholder upgrade, cleanup of an unregistered file); a fix to either belongs in both.
    """
    project_dir = route_project.project_dir
    with owned_staging_file(media_dir, filename) as staged_path:
        produced = produce(staged_path)
        rel_path, final_path = _unique_import_destination(route_project, filename)
        atomic_replace(staged_path, final_path)
    committed = False
    try:
        signature = _media_probe_signature(final_path)
        fresh = load_project(project_dir)

        def apply_fn(project: TimelineProject) -> tuple[bool, str]:
            from .project_commit import _copy_generated_asset_registration

            check_source(project)
            candidate = build_candidate(produced)
            candidate.path = rel_path
            candidate.media_probe_signature = signature
            existing = project.asset_for_source_path(rel_path)
            if existing is not None:
                if not _same_path_import_placeholder(existing):
                    _mutation_error("Another asset already uses this image's file.", 409,
                                    "destination_taken")
                _copy_generated_asset_registration(existing, candidate)
                if candidate.folder:
                    _ensure_asset_folder(project, candidate.folder)
                return True, existing.asset_id
            candidate.asset_id = _allocate_asset_id(project)
            project.add_asset(candidate)
            if candidate.folder:
                _ensure_asset_folder(project, candidate.folder)
            return True, candidate.asset_id

        project, asset_id = _commit_registered_write(
            request, route_key, apply_fn, first_project=fresh)
        committed = True
        return project, asset_id, final_path, signature
    finally:
        if not committed:
            _discard_unreferenced_files(project_dir, [(rel_path, final_path)])


def _write_derived_thumbnail(project: TimelineProject, asset_id: str, source_path: str,
                             signature: str, asset_type: str = "image") -> None:
    """The committed derived file's thumbnail (an image's, or an audio file's waveform),
    from the file and signature just published: a temp file renamed into place, no
    project reloads. Best effort: the thumbnail route regenerates a missing one on
    demand."""
    asset = project.get_asset(asset_id)
    thumb_path = _asset_thumbnail_path(project, asset) if asset else ""
    if not thumb_path or os.path.isfile(thumb_path):
        return
    os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
    temp_path = f"{thumb_path}.{uuid.uuid4().hex}.tmp.png"
    try:
        if not ensure_thumbnail(asset_type, source_path, temp_path):
            return
        if _media_probe_signature(source_path) != signature:
            return
        atomic_replace(temp_path, thumb_path)
    finally:
        if os.path.isfile(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


async def _write_derived_thumbnail_best_effort(project: TimelineProject, asset_id: str,
                                               source_path: str, signature: str,
                                               asset_type: str = "image") -> None:
    """After the commit: a thumbnail failure is logged, never the request's failure."""
    try:
        await asyncio.to_thread(_write_derived_thumbnail, project, asset_id, source_path,
                                signature, asset_type)
    except Exception:
        logger.warning("Could not write a new %s asset's thumbnail; it is regenerated on demand",
                       asset_type, exc_info=True)


def _is_reparse_entry(path: str) -> bool:
    parent, name = os.path.dirname(path), os.path.basename(path)
    try:
        return os.path.islink(path) or external_links.is_reparse_child(parent, name)
    except OSError:
        return os.path.islink(path)


def _create_replacement_backup(source_path: str, staging_dir: str) -> tuple[str, str]:
    extension = os.path.splitext(source_path)[1]
    backup_path = os.path.join(staging_dir, f"{uuid.uuid4().hex}.rollback{extension}")
    if _is_reparse_entry(source_path):
        os.replace(source_path, backup_path)
        return backup_path, "entry"
    try:
        os.link(source_path, backup_path, follow_symlinks=False)
        return backup_path, "hardlink"
    except (OSError, TypeError, NotImplementedError):
        ensure_upload_disk_space(staging_dir, os.path.getsize(source_path))
        shutil.copy2(source_path, backup_path)
        return backup_path, "copy"


def _rollback_same_path_replacement(final_path: str, staged_path: str, backup_path: str) -> None:
    if os.path.lexists(final_path):
        atomic_replace(final_path, staged_path)
    if os.path.lexists(backup_path):
        atomic_replace(backup_path, final_path)


def _streamed_replace_commit(
    project_dir: str,
    asset_id: str,
    initial_type: str,
    initial_path: str,
    initial_signature: str,
    staged_path: str,
    filename: str,
) -> tuple[TimelineProject, Asset]:
    replacement_type, artifact_kind = _classify_asset_for_registration(staged_path)
    if replacement_type != initial_type:
        raise ValueError(f"Replacement type mismatch: expected {initial_type}, got {replacement_type}")
    metadata = _extract_asset_media_metadata(
        staged_path,
        replacement_type,
        strict=_media_asset_requires_probe(replacement_type),
    )
    last_conflict = None

    for _attempt in range(3):
        current = load_project(project_dir)
        asset = current.get_asset(asset_id)
        if asset is None:
            raise _StreamedAssetChanged("The asset was removed while its replacement uploaded")
        if _has_pending_frozen_input_usage(_find_asset_usages(current, asset)):
            raise _StreamedAssetChanged(
                "The asset is frozen by a pending Reference generation; wait for it to finish")
        current_abs = _require_asset_media_source(current, asset, operation="Asset replace")
        if (
            asset.asset_type != initial_type
            or asset.path != initial_path
            or _media_probe_signature(current_abs) != initial_signature
        ):
            raise _StreamedAssetChanged("The asset changed while its replacement uploaded; try again")

        base_modified_at = str(getattr(current, "modified_at", "") or "")
        old_rel_path = asset.path
        old_abs_path = current_abs
        old_ext = os.path.splitext(old_rel_path or "")[1].lower()
        new_ext = os.path.splitext(filename)[1].lower()
        same_path = bool(old_ext and old_ext == new_ext)
        if same_path:
            next_rel_path = old_rel_path
            next_abs_path = old_abs_path
        else:
            rel_parent = os.path.dirname(old_rel_path)
            safe_name = sanitize_filename_component(filename, fallback="replacement_media")
            for _candidate_attempt in range(128):
                next_rel_path = os.path.join(rel_parent, f"{uuid.uuid4().hex[:8]}_{safe_name}")
                next_abs_path = resolve_project_path(current, next_rel_path, purpose="streamed replacement destination")
                if next_abs_path and not os.path.lexists(next_abs_path) and current.asset_for_source_path(next_rel_path) is None:
                    break
            else:
                raise RuntimeError("Could not allocate a unique replacement path")

        backup_path = ""
        published = False
        committed = False
        try:
            if same_path:
                staging_dir = os.path.dirname(staged_path)
                backup_path, _backup_mode = _create_replacement_backup(next_abs_path, staging_dir)
            atomic_replace(staged_path, next_abs_path)
            published = True

            if old_rel_path != next_rel_path:
                _update_asset_references_for_path(current, old_rel_path, next_rel_path)
                asset.path = next_rel_path
            _apply_uploaded_metadata(asset, metadata, replacement_type, artifact_kind, next_abs_path)
            asset.media_replaced_at = datetime.now().isoformat()
            old_basename = os.path.basename(old_rel_path or "")
            if not asset.name or asset.name == old_basename:
                asset.name = os.path.basename(asset.path)

            try:
                # This request's own commit, armed per attempt (`write_request`).
                with write_request.commit_of_request(current.project_dir, base_modified_at):
                    save_project(current, expected_modified_at=base_modified_at)
                # Durable metadata now owns the published bytes. No later failure
                # (including cleanup) may restore the old media beneath it.
                committed = True
            except ProjectVersionConflict as exc:
                last_conflict = exc
                if same_path:
                    _rollback_same_path_replacement(next_abs_path, staged_path, backup_path)
                else:
                    atomic_replace(next_abs_path, staged_path)
                published = False
                backup_path = ""
                continue

            if backup_path:
                try:
                    os.remove(backup_path)
                except OSError:
                    logger.warning("Failed to remove replacement rollback entry: %s", backup_path)
            if old_rel_path != next_rel_path and os.path.isfile(old_abs_path):
                shared_old_path = any(
                    other.asset_id != asset.asset_id and other.path == old_rel_path
                    for other in current.assets
                )
                if not shared_old_path:
                    try:
                        os.remove(old_abs_path)
                    except OSError:
                        logger.warning("Failed to remove replaced asset file: %s", old_abs_path)
            return current, asset
        except Exception:
            if committed:
                raise
            if published:
                try:
                    if same_path:
                        _rollback_same_path_replacement(next_abs_path, staged_path, backup_path)
                    else:
                        atomic_replace(next_abs_path, staged_path)
                except Exception:
                    logger.exception("Failed to roll back streamed asset replacement")
            elif backup_path and os.path.lexists(backup_path) and not os.path.lexists(next_abs_path):
                try:
                    atomic_replace(backup_path, next_abs_path)
                except Exception:
                    logger.exception("Failed to restore replacement rollback entry")
            elif backup_path and os.path.lexists(backup_path):
                try:
                    os.remove(backup_path)
                except OSError:
                    logger.warning("Failed to remove unused replacement rollback entry")
            raise

    if last_conflict is not None:
        raise last_conflict
    raise RuntimeError("Replacement commit retry loop exhausted")


def _regenerate_thumbnail_if_current(project_dir: str, asset_id: str, expected_signature: str) -> None:
    # Stays on the DEFAULT pool, unlike the rest of the project reads. This function
    # is mostly ffmpeg: putting it on the project pool would occupy threads the
    # project routes need, which is the starvation that pool exists to stop, pointed
    # the other way. The cost accepted here is that its two `load_project` reads can
    # park a default-pool thread behind a migrating save.
    # Expiry: fold this into the project pool once the project resolution is hoisted
    # out — pass an absolute source path in and the ffmpeg half stops touching project
    # state at all. Same applies to `_generate_strip_if_current` and
    # `_generate_waveform_if_current`.
    project = load_project(project_dir)
    asset = project.get_asset(asset_id)
    if asset is None:
        return
    lock = _asset_cache_lock(project, asset)
    with lock:
        project = load_project(project_dir)
        asset = project.get_asset(asset_id)
        if asset is None:
            return
        source_path = _asset_abspath(project, asset)
        if not source_path or _media_probe_signature(source_path) != expected_signature:
            return
        thumb_path = _asset_thumbnail_path(project, asset)
        if not thumb_path:
            return
        if os.path.isfile(thumb_path):
            return
        os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
        temp_path = f"{thumb_path}.{uuid.uuid4().hex}.tmp.png"
        try:
            if not ensure_thumbnail(asset.asset_type, source_path, temp_path):
                return
            latest = load_project(project_dir)
            latest_asset = latest.get_asset(asset_id)
            latest_source = _asset_abspath(latest, latest_asset) if latest_asset else ""
            if not latest_source or _media_probe_signature(latest_source) != expected_signature:
                return
            atomic_replace(temp_path, thumb_path)
        finally:
            if os.path.isfile(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass


def _thumbnails_for_new_assets(project: TimelineProject, assets: list) -> None:
    """Thumbnails for assets the caller's own commit just registered, read from that
    commit's project: no reloads. `_regenerate_thumbnail_if_current` reloads three
    times per asset, about a second each on a large project (a three-image Add to
    Gallery on the Testground project spent 12 s there). The file's probe signature
    is still checked before and after ffmpeg, so a file replaced meanwhile keeps no
    stale thumbnail. A thumbnail that is not made here is made on demand by the
    thumbnail route."""
    for asset in assets:
        if asset.asset_type not in {"video", "image", "audio"}:
            continue
        try:
            with _asset_cache_lock(project, asset):
                source_path = _asset_abspath(project, asset)
                thumb_path = _asset_thumbnail_path(project, asset)
                if not source_path or not thumb_path or os.path.isfile(thumb_path):
                    continue
                expected = asset.media_probe_signature
                if not expected or _media_probe_signature(source_path) != expected:
                    continue
                os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
                temp_path = f"{thumb_path}.{uuid.uuid4().hex}.tmp.png"
                try:
                    if (ensure_thumbnail(asset.asset_type, source_path, temp_path)
                            and _media_probe_signature(source_path) == expected):
                        atomic_replace(temp_path, thumb_path)
                finally:
                    if os.path.isfile(temp_path):
                        try:
                            os.remove(temp_path)
                        except OSError:
                            pass
        except Exception:
            logger.warning("Could not write an added output's thumbnail; it is made on demand",
                           exc_info=True)


def _delete_asset_cache_files_locked(project: TimelineProject, asset: Asset) -> None:
    with _asset_cache_lock(project, asset):
        _delete_asset_cache_files(project, asset)


def _generate_strip_if_current(project_dir: str, asset_id: str) -> bool:
    project = load_project(project_dir)
    asset = project.get_asset(asset_id)
    if asset is None or asset.asset_type != "video":
        return False
    with _asset_cache_lock(project, asset):
        project = load_project(project_dir)
        asset = project.get_asset(asset_id)
        source_path = _asset_abspath(project, asset) if asset else ""
        expected_signature = _media_probe_signature(source_path) if source_path else ""
        if not asset or asset.asset_type != "video" or not source_path or not expected_signature:
            return False
        cache_key = _asset_cache_key(project, asset)
        strip_path = _asset_cache_file(project, asset, "thumbnails", f"{cache_key}_strip.jpg")
        info_path = _asset_cache_file(project, asset, "thumbnails", f"{cache_key}_strip.jpg.json")
        if not strip_path or not info_path:
            return False
        if os.path.isfile(strip_path) and os.path.isfile(info_path):
            return True
        temp_strip = f"{strip_path}.{uuid.uuid4().hex}.tmp.jpg"
        temp_info = f"{info_path}.{uuid.uuid4().hex}.tmp.json"
        try:
            info = generate_thumbnail_strip(source_path, temp_strip)
            if not info:
                return False
            with open(temp_info, "w", encoding="utf-8") as handle:
                json.dump(info, handle)
            latest = load_project(project_dir)
            latest_asset = latest.get_asset(asset_id)
            latest_source = _asset_abspath(latest, latest_asset) if latest_asset else ""
            if not latest_source or _media_probe_signature(latest_source) != expected_signature:
                return False
            atomic_replace(temp_strip, strip_path)
            atomic_replace(temp_info, info_path)
            return True
        finally:
            for temp_path in (temp_strip, temp_info):
                if os.path.isfile(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass


def _generate_waveform_if_current(project_dir: str, asset_id: str) -> bool:
    project = load_project(project_dir)
    asset = project.get_asset(asset_id)
    if asset is None or asset.asset_type not in {"audio", "video"}:
        return False
    with _asset_cache_lock(project, asset):
        project = load_project(project_dir)
        asset = project.get_asset(asset_id)
        source_path = _asset_abspath(project, asset) if asset else ""
        expected_signature = _media_probe_signature(source_path) if source_path else ""
        if not asset or not source_path or not expected_signature:
            return False
        cache_key = _asset_cache_key(project, asset)
        waveform_path = _asset_cache_file(project, asset, "waveforms", f"{cache_key}.json")
        if not waveform_path:
            return False
        if os.path.isfile(waveform_path):
            return True
        temp_waveform = f"{waveform_path}.{uuid.uuid4().hex}.tmp.json"
        temp_audio = ""
        waveform_source = source_path
        try:
            if asset.asset_type == "video":
                temp_audio = os.path.join(
                    os.path.dirname(waveform_path),
                    f"{cache_key}.{uuid.uuid4().hex}.tmp.wav",
                )
                if not _extract_audio_from_video(source_path, temp_audio):
                    return False
                waveform_source = temp_audio
            if not generate_waveform_data(waveform_source, temp_waveform):
                return False
            latest = load_project(project_dir)
            latest_asset = latest.get_asset(asset_id)
            latest_source = _asset_abspath(latest, latest_asset) if latest_asset else ""
            if not latest_source or _media_probe_signature(latest_source) != expected_signature:
                return False
            atomic_replace(temp_waveform, waveform_path)
            return True
        finally:
            for temp_path in (temp_waveform, temp_audio):
                if temp_path and os.path.isfile(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass


def _timeline_export_job_response(request: web.Request, job) -> dict:
    payload = job.public_status()
    if job.status != "completed":
        return payload

    result = {
        "asset": None,
        "scene": None,
        "placed_clip": job.placed_clip,
    }
    try:
        project = _load_project_from_request(request)
        asset = project.get_asset(job.result_asset_id) if job.result_asset_id else None
        if asset:
            result["asset"] = _asset_payload(project, asset)
        scene = project.get_scene(job.result_scene_id) if job.result_scene_id else None
        if scene:
            result["scene"] = scene.to_dict()
    except Exception as exc:
        logger.warning("Failed to build timeline export completion payload: %s", exc)
        if job.result_asset_id:
            result["asset"] = {"asset_id": job.result_asset_id}
    payload["result"] = result
    return payload


def _timeline_job_matches_project(job, project_dir: str) -> bool:
    job_project_dir = str(getattr(job, "project_dir", "") or "")
    return bool(job_project_dir and project_dir) and (
        os.path.normcase(os.path.realpath(job_project_dir))
        == os.path.normcase(os.path.realpath(project_dir))
    )


# The candidate scene fields a preview compile takes from the REQUEST; every
# other field is read from the stored scene. `web/js/prompt_preview_freshness.js`
# mirrors both tables to key a preview by exactly what it sends that matters.
PROMPT_CANDIDATE_OVERLAY_ALIASES = {
    "sections": "prompt_sections",
    "global_documents": "global_channel_docs",
    "global_attachments": "global_attachments",
}
PROMPT_CANDIDATE_OVERLAY_FIELDS = frozenset({
    "prompt_sections", "global_channels", "global_channel_docs",
    "global_attachments", "prompt_context_profile_id",
    "prompt_context_profile_config",
    "guide_frames", "reference_items",
    "reference_lane_recipes", "reference_lane_configs",
    "reference_lane_count", "duration_frames", "fps",
})


class _PreparedPromptCandidate:
    """One candidate, prepared once, that any number of windows compile from.

    Everything here is request-local: the loaded project, the overlaid candidate
    scene and the template. The streamed preview compiles its windowed result
    and its scene-wide projection from ONE of these, which is what makes it one
    load and one preparation per pair (`plans/cut-read-fanout.md` §3).
    """

    __slots__ = ("project", "compile_project", "candidate", "template", "fps",
                 "labels_on", "prompt_threshold", "reference_threshold", "delimiter")

    def __init__(self, **values):
        for key, value in values.items():
            setattr(self, key, value)


def _prepare_prompt_context_candidate_sync(
        project: TimelineProject, scene_id: str,
        body: dict) -> _PreparedPromptCandidate | tuple[int, dict]:
    """The window-independent half of a candidate compile, or its refusal."""
    scene = project.get_scene(scene_id)
    if scene is None:
        return 404, {"error": "Scene not found"}

    candidate_data = copy.deepcopy(scene.to_dict())
    source = body.get("scene") if isinstance(body.get("scene"), dict) else body
    for raw_key, value in source.items():
        key = PROMPT_CANDIDATE_OVERLAY_ALIASES.get(raw_key, raw_key)
        if key in PROMPT_CANDIDATE_OVERLAY_FIELDS:
            candidate_data[key] = copy.deepcopy(value)
    candidate = Scene.from_dict(candidate_data)

    raw_template = body.get("channel_template")
    if raw_template is None:
        raw_template = body.get(prompt_channel_templates.PROJECT_TEMPLATE_KEY)
    template = (prompt_channel_templates.get_channel_template(raw_template)
                if raw_template is not None else
                prompt_channel_templates.resolve_channel_template(project.metadata))

    raw_creates = body.get("prompt_semantic_unit_creates", [])
    if not isinstance(raw_creates, list):
        return 400, {
            "error": "prompt_semantic_unit_creates must be a list",
            "code": "invalid_prompt_semantic_unit_overlay",
        }
    if len(raw_creates) > 64:
        return 400, {
            "error": "Prompt Identity preview overlay exceeds 64 creates",
            "code": "prompt_semantic_unit_overlay_too_large",
        }
    compile_project = project
    if raw_creates:
        compile_project = copy.deepcopy(project)
        try:
            for raw_create in raw_creates:
                create_type = raw_create.get("type") if isinstance(raw_create, dict) else None
                if create_type == "create_prompt_identity_with_sources":
                    _apply_create_prompt_identity_with_sources(
                        compile_project, candidate, raw_create, template=template,
                        validate_sources=False)
                elif create_type == "create_prompt_semantic_unit":
                    _apply_create_prompt_semantic_unit(
                        compile_project, candidate, raw_create, template=template)
                else:
                    _mutation_error(
                        "Invalid Prompt Identity preview create", 400,
                        "invalid_prompt_semantic_unit_overlay")
        except ProjectMutationRequestError as exc:
            payload = {"error": exc.message, "code": exc.code}
            if exc.details is not None:
                payload["conflict"] = copy.deepcopy(exc.details)
            return exc.status, payload

    try:
        fps = float(body.get("fps") or effective_scene_fps(project, candidate))
        prompt_threshold = float(body.get(
            "prompt_frame_threshold",
            (project.metadata or {}).get("prompt_frame_threshold", 10.0)) or 0.0)
        reference_threshold = float(body.get(
            "reference_frame_threshold",
            (project.metadata or {}).get("reference_frame_threshold", 0.0)) or 0.0)
    except (TypeError, ValueError):
        return 400, {"error": "Invalid Prompt Context preview parameters"}
    delimiter = str(body.get(
        "delimiter", (project.metadata or {}).get(
            "prompt_section_delimiter",
            prompt_payload.DEFAULT_SECTION_DELIMITER)) or "")
    return _PreparedPromptCandidate(
        project=project, compile_project=compile_project, candidate=candidate,
        template=template, fps=fps, labels_on=body.get("labels_on", False) is True,
        prompt_threshold=prompt_threshold,
        reference_threshold=reference_threshold, delimiter=delimiter)


def _resolve_prompt_candidate_window(
        prepared: _PreparedPromptCandidate, body: dict) -> dict | tuple[int, dict]:
    """The execution window `body` asks for, or its refusal."""
    candidate = prepared.candidate
    try:
        raw_window_start = max(0, int(body.get("window_start", 0) or 0))
        raw_window_end = int(body.get(
            "window_end", candidate.duration_frames) or candidate.duration_frames)
        return resolve_execution_window(
            scene_duration=candidate.duration_frames,
            selection_start=int(body.get(
                "selection_start", raw_window_start) or 0),
            selection_end=int(body.get(
                "selection_end", raw_window_end) or raw_window_end),
            pre_context_frames=int(body.get("pre_context_frames", 0) or 0),
            post_context_frames=int(body.get("post_context_frames", 0) or 0),
            mask_pre_offset=int(body.get("mask_pre_offset", 0) or 0),
            mask_post_offset=int(body.get("mask_post_offset", 0) or 0),
            frame_constraint=(body.get("frame_constraint")
                              if isinstance(body.get("frame_constraint"), dict)
                              else None),
        )
    except (TypeError, ValueError):
        return 400, {"error": "Invalid Prompt Context preview window"}


def _compile_prepared_prompt_candidate(
        prepared: _PreparedPromptCandidate, execution_window: dict,
        copy_plan_for: dict | None = None) -> tuple[int, dict]:
    compiled = compile_live_scene_prompt_context(
        prepared.compile_project, prepared.candidate, template=prepared.template,
        window_start=execution_window["render_start"],
        window_end=execution_window["render_end"], fps=prepared.fps,
        labels_on=prepared.labels_on,
        delimiter=prepared.delimiter, prompt_threshold=prepared.prompt_threshold,
        reference_threshold=prepared.reference_threshold,
        copy_plan_for=copy_plan_for)
    compiled["execution_window"] = execution_window
    compiled["candidate_base_modified_at"] = str(
        getattr(prepared.project, "modified_at", "") or "")
    return 200, compiled


def _compile_prompt_context_candidate_sync(
        project: TimelineProject, scene_id: str, body: dict) -> tuple[int, dict]:
    """Compile one candidate entirely off the aiohttp event loop.

    The loaded project is request-local. This worker owns every CPU-heavy copy,
    overlay, window-resolution and compiler step, and returns plain response
    data so aiohttp objects remain loop-owned.
    """
    prepared = _prepare_prompt_context_candidate_sync(project, scene_id, body)
    if isinstance(prepared, tuple):
        return prepared
    execution_window = _resolve_prompt_candidate_window(prepared, body)
    if isinstance(execution_window, tuple):
        return execution_window
    return _compile_prepared_prompt_candidate(
        prepared, execution_window,
        copy_plan_for=(body.get("copy_plan_for")
                       if isinstance(body.get("copy_plan_for"), dict)
                       else None))


# The streamed paired preview (`plans/cut-read-fanout.md` §3). Opt-in by
# `preview_response`; every other caller, Copy Plan included, keeps the ordinary
# JSON response. Records are delivered in this order, so the live window's
# result is readable while the scene-wide projection still compiles.
PROMPT_PREVIEW_STREAM = "stream-v1"
PROMPT_PREVIEW_PROJECTIONS = ("windowed", "scene")
PROMPT_PREVIEW_STREAM_CONTENT_TYPE = "application/x-ndjson"


def _prompt_preview_stream_request(body: dict) -> tuple[list[str], None] | tuple[None, tuple[int, dict]]:
    """The requested projections in delivery order, or the refusal."""
    projections = body.get("projections")
    if (not isinstance(projections, list) or not projections
            or any(value not in PROMPT_PREVIEW_PROJECTIONS for value in projections)
            or len(set(projections)) != len(projections)):
        return None, (400, {
            "error": "projections must list windowed and/or scene once each",
            "code": "invalid_prompt_preview_projections",
        })
    if "copy_plan_for" in body:
        # A plan answers for one window; it is never a projection record.
        return None, (400, {
            "error": "Copy Plan uses the ordinary compile response",
            "code": "invalid_prompt_preview_response",
        })
    return [name for name in PROMPT_PREVIEW_PROJECTIONS if name in projections], None


def _scene_projection_body(prepared: _PreparedPromptCandidate, body: dict) -> dict:
    """The request a separate scene-wide compile would have sent.

    A full-scene SELECTION, not a full-scene window: the server resolves the
    real window from `selection +/- context`, so window fields alone would
    compile the narrow window again. At a full-scene selection the context frames
    clamp to zero and the frame constraint moves `frame_count`, not `render_end`,
    so both are kept exactly as the windowed request sends them. The duration is
    the one `editor_widget.js::_promptSceneRequestBody` sends.
    """
    duration = max(1, int(prepared.candidate.duration_frames or 0))
    return {**body, "window_start": 0, "window_end": duration,
            "selection_start": 0, "selection_end": duration}


def _prepare_prompt_preview_stream_sync(
        project: TimelineProject, scene_id: str, body: dict,
        projections: list[str]) -> tuple[_PreparedPromptCandidate, dict] | tuple[int, dict]:
    """Shared validation for a streamed pair, all of it before the stream opens.

    Both windows are resolved here, so a refusal is still an ordinary JSON
    response. Neither can fail where a separate request for it would not have:
    the scene window differs only in server-built selection integers.
    """
    prepared = _prepare_prompt_context_candidate_sync(project, scene_id, body)
    if isinstance(prepared, tuple):
        return prepared
    windows = {}
    for name in projections:
        window = _resolve_prompt_candidate_window(
            prepared, body if name == "windowed" else _scene_projection_body(prepared, body))
        if isinstance(window, tuple):
            return window
        windows[name] = window
    return prepared, windows


def _prompt_preview_record_sync(
        prepared: _PreparedPromptCandidate, name: str, window: dict,
        reuse: dict | None = None) -> tuple[bytes, dict | None]:
    """One encoded record, compiled and serialized in a worker.

    `reuse` is the windowed result when its render window equals the scene's:
    the compile reads only the render window, so a second evaluation would
    return the same payload.
    """
    version = str(getattr(prepared.project, "modified_at", "") or "")

    def encode(status: int, payload: dict) -> bytes:
        record = {"projection": name, "status": status, "payload": payload,
                  "candidate_base_modified_at": version}
        return (json.dumps(record) + "\n").encode("utf-8")

    try:
        if reuse is not None:
            status, payload = 200, {**reuse, "execution_window": window}
        else:
            status, payload = _compile_prepared_prompt_candidate(prepared, window)
        # Serialized inside the guard: a payload that cannot be encoded fails
        # this record, not the stream.
        return encode(status, payload), (payload if status == 200 else None)
    except ProjectStorageError:
        logger.exception("Sonder prompt preview %s projection: project storage unreadable", name)
        return encode(500, {"error": PROJECT_STORAGE_UNREADABLE_MESSAGE,
                            "code": "project_storage_unreadable"}), None
    except Exception:
        # The stream has started, so the response cannot become a 500; only
        # this record fails. The message stays generic: it reaches the browser.
        logger.exception("Sonder prompt preview %s projection failed", name)
        return encode(500, {"error": "Prompt Context preview failed",
                            "code": "prompt_preview_projection_failed"}), None


def _request_disconnected(request: web.Request) -> bool:
    transport = getattr(request, "transport", None)
    return transport is None or transport.is_closing()


async def _stream_prompt_preview(
        request: web.Request, project: TimelineProject, body: dict,
        projections: list[str]) -> web.StreamResponse:
    def abandon(skipped: list[str], answer: web.StreamResponse) -> web.StreamResponse:
        # The browser has gone. Work not yet started is skipped; a worker
        # already running is not cancelled -- nothing can cancel it -- and is
        # not claimed to be. aiohttp ignores a response it can no longer send.
        if skipped:
            record_diag_event(
                "prompt_preview_stream_abandoned",
                project_id=_middleware_project_id(request),
                scene_id=str(request.match_info.get("scene_id", "") or ""),
                skipped=skipped)
        return answer

    gone = web.Response(status=499)
    if _request_disconnected(request):
        return abandon(list(projections), gone)
    prepared = await asyncio.to_thread(
        _prepare_prompt_preview_stream_sync, project,
        request.match_info["scene_id"], body, projections)
    if not isinstance(prepared[0], _PreparedPromptCandidate):
        status, payload = prepared
        return web.json_response(payload, status=status)
    prepared, windows = prepared
    if _request_disconnected(request):
        return abandon(list(projections), gone)
    response = web.StreamResponse(status=200, headers={
        "Content-Type": f"{PROMPT_PREVIEW_STREAM_CONTENT_TYPE}; charset=utf-8",
        "Cache-Control": "no-store",
    })
    # The middlewares that add these run after the handler returns, which is
    # after the headers of a streamed response have been sent.
    _attach_project_version_headers(
        response,
        getattr(project, "project_id", "") or _middleware_project_id(request),
        getattr(project, "modified_at", ""))
    _apply_sonder_security_headers(request, response)
    try:
        await response.prepare(request)
    except (ConnectionResetError, ConnectionError, RuntimeError):
        return abandon(list(projections), response)

    windowed = None
    for index, name in enumerate(projections):
        if _request_disconnected(request):
            return abandon(list(projections[index:]), response)
        window = windows[name]
        reuse = None
        if (name == "scene" and windowed is not None
                and (window["render_start"], window["render_end"])
                == (windows["windowed"]["render_start"], windows["windowed"]["render_end"])):
            reuse = windowed
        line, compiled = await asyncio.to_thread(
            _prompt_preview_record_sync, prepared, name, window, reuse)
        if name == "windowed":
            windowed = compiled
        try:
            await response.write(line)
        except (ConnectionResetError, ConnectionError, RuntimeError):
            return abandon(list(projections[index + 1:]), response)
    try:
        await response.write_eof()
    except (ConnectionResetError, ConnectionError, RuntimeError):
        pass
    return response



# ---------------------------------------------------------------------------
# Proxy media (`server/proxy_media.py`). These reads and writes touch only the derived
# cache and the process's queue, never `project.json`: no version gate, no certificate.
# ---------------------------------------------------------------------------

_PROXY_CATEGORIES = ("scenes", "references", "unused")
_PROXY_MAX_IDS = 5000
_PROXY_FILE_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable", "Content-Type": "video/mp4"}


def _proxy_error(message: str, code: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message, "code": code}, status=status)


def _proxy_queue_after(worker, project_dir: str) -> dict:
    """The queue summary a request leaves, with an epoch minted after it acted and
    before the summary is read (like every read): an event built from older state
    carries an older epoch, so the page's progress never ends on a summary that
    predates its own builds."""
    epoch = worker.next_epoch()
    return {**worker.queue_summary(project_dir), "epoch": epoch}


def _proxy_asset_ids(value) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > _PROXY_MAX_IDS:
        _mutation_error(f"asset_ids must be a list of 1 to {_PROXY_MAX_IDS} ids", 400, "invalid_asset_ids")
    ids = []
    for raw in value:
        if not isinstance(raw, str):
            _mutation_error("asset_ids must hold strings", 400, "invalid_asset_ids")
        try:
            ids.append(_safe_route_token(raw, "asset id"))
        except ValueError:
            _mutation_error("Invalid asset id", 400, "invalid_asset_ids")
    return list(dict.fromkeys(ids))


def _proxy_categories(value) -> set[str]:
    if not isinstance(value, list) or not value or any(item not in _PROXY_CATEGORIES for item in value):
        _mutation_error(f"categories must be a non-empty list of {', '.join(_PROXY_CATEGORIES)}", 400,
                        "invalid_categories")
    return set(value)


async def _proxy_json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        _mutation_error("Invalid JSON body", 400, "invalid_json")
    if not isinstance(body, dict):
        _mutation_error("The body must be an object", 400, "invalid_json")
    return body


def _proxy_category_of(project: TimelineProject):
    """``asset -> scenes | references | unused | trashed``. A lean usage scan: clips,
    audio and guides of every scene (Driver lanes are clips), then Reference members."""
    scene_paths: set[str] = set()
    guide_ids: set[str] = set()
    for scene in project.scenes:
        for clip in scene.clips:
            scene_paths.add(_normalize_project_relpath(getattr(clip, "source_path", "") or ""))
        for track in scene.audio_tracks:
            scene_paths.add(_normalize_project_relpath(getattr(track, "source_path", "") or ""))
        for guide in scene.guide_frames:
            guide_ids.add(str(getattr(guide, "asset_id", "") or ""))
    member_ids = {str(member.asset_id) for reference in project.references for member in reference.members}

    def category(asset: Asset) -> str:
        if _asset_is_trashed(asset):
            return "trashed"
        if _normalize_project_relpath(asset.path) in scene_paths or asset.asset_id in guide_ids:
            return "scenes"
        if asset.asset_id in member_ids:
            return "references"
        return "unused"

    return category


def _proxy_overview(project: TimelineProject) -> dict:
    videos = [asset for asset in project.assets if asset.asset_type == "video"]
    states = _proxy_states(project, videos)
    category = _proxy_category_of(project)
    categories = {name: {"count": 0, "bytes": 0} for name in (*_PROXY_CATEGORIES, "trashed")}
    total = {"count": 0, "bytes": 0}
    items = {}
    for asset in videos:
        item = dict(states.get(asset.asset_id) or {})
        item["category"] = category(asset)
        items[asset.asset_id] = item
        if item.get("state") == proxy_media.STATE_READY:
            size = int(item.get("bytes") or 0)
            categories[item["category"]]["count"] += 1
            categories[item["category"]]["bytes"] += size
            total["count"] += 1
            total["bytes"] += size
    worker = proxy_media.worker()
    return {
        "project_id": project.project_id,
        "settings": proxy_media.resolve_settings(project.metadata),
        "presets": list(proxy_media.PROXY_PRESETS),
        "timings": list(proxy_media.BUILD_TIMINGS),
        "epoch": worker.next_epoch(),
        "items": items,
        "categories": categories,
        "total": total,
        "queue": worker.queue_summary(project.project_dir),
    }


def _proxy_load(request: web.Request) -> TimelineProject:
    return _load_project_from_request(request, repair_missing_frames=False, version_checked=False)


if routes is not None:

    # -----------------------------------------------------------------------
    # Persistent editor tab/session ownership
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/tab/{project_id}")
    async def api_editor_tab(request: web.Request) -> web.StreamResponse:
        tab_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web", "editor.html"))
        if not os.path.isfile(tab_path):
            return _json_error("Editor tab shell not found", 404)
        return web.FileResponse(tab_path)

    @routes.get("/sonder-editor/static/{filename:.*}")
    async def api_editor_static(request: web.Request) -> web.StreamResponse:
        web_root = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "web"))
        requested = resolve_static_path(
            web_root,
            request.match_info.get("filename", ""),
            purpose="editor static file",
            must_exist=False,
        )
        if not requested:
            return _json_error("Invalid static path", 400)
        if not os.path.isfile(requested):
            return _json_error("Static file not found", 404)
        return web.FileResponse(requested)

    @routes.get("/sonder-editor/session/{project_id}")
    async def api_get_editor_session(request: web.Request) -> web.Response:
        remember_event_loop()
        project_id = request.match_info.get("project_id", "")
        host_id = str(request.query.get("host_id") or "")
        source_node_id = str(request.query.get("source_node_id") or "")
        owner = await get_owner(project_id, host_id=host_id, source_node_id=source_node_id)
        payload: dict = {"owner": owner}
        if not owner and host_id:
            # Tabs of this node and workflow whose canvas is gone (Reconnect it).
            payload["stranded"] = await get_stranded_tabs(project_id, host_id, source_node_id)
        return web.json_response(payload)

    @routes.get("/sonder-editor/session/{project_id}/debug")
    async def api_debug_editor_session(request: web.Request) -> web.Response:
        remember_event_loop()
        if not is_loopback_request(request):
            return local_only_response(_SESSION_DIAGNOSTICS_MESSAGE)
        payload = await get_project_debug_state(
            request.match_info.get("project_id", ""),
            source_node_id=str(request.query.get("source_node_id") or ""),
            host_id=str(request.query.get("host_id") or ""),
        )
        return web.json_response(payload)

    @routes.get("/sonder-editor/session/{project_id}/diag")
    async def api_diag_editor_session(request: web.Request) -> web.Response:
        remember_event_loop()
        if not is_loopback_request(request):
            return local_only_response(_SESSION_DIAGNOSTICS_MESSAGE)
        payload = get_diag_state(request.match_info.get("project_id", ""))
        return web.json_response(payload)

    @routes.post("/sonder-editor/session/{project_id}/claim")
    async def api_claim_editor_session(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        result = await claim_session(
            request.match_info.get("project_id", ""),
            str(body.get("session_id") or ""),
            str(body.get("host_mode") or "fullscreen"),
            body.get("owner") if isinstance(body.get("owner"), dict) else body,
            str(body.get("handoff_token") or ""),
            host_id=str(body.get("host_id") or ""),
            sdk_secret=str(body.get("sdk_secret") or ""),
            reclaim_secret=body.get("reclaim_secret"),
        )
        status = 200 if result.get("ok") else 409
        return web.json_response(result, status=status)

    @routes.post("/sonder-editor/session/{project_id}/heartbeat")
    async def api_heartbeat_editor_session(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        result = await heartbeat_session(
            request.match_info.get("project_id", ""),
            str(body.get("session_id") or ""),
            host_id=str(body.get("host_id") or ""),
            source_node_id=str(body.get("source_node_id") or ""),
        )
        status = 200 if result.get("ok") else 409
        return web.json_response(result, status=status)

    @routes.post("/sonder-editor/session/{project_id}/canvas_host")
    async def api_canvas_host_heartbeat(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        project_id = request.match_info.get("project_id", "")
        host_id = str(body.get("host_id") or "")
        source_node_id = str(body.get("source_node_id") or "")
        session_id = str(body.get("session_id") or "")
        if body.get("leaving") is True:
            # The canvas left while its socket was not open, so it could not say so there.
            if not host_id or not session_id:
                # An empty session would match whichever canvas is live there.
                return web.json_response({"ok": False, "code": "invalid_host"}, status=400)
            task = asyncio.create_task(unregister_departed_canvas_host(project_id, source_node_id, session_id, host_id))
            _DEPARTURE_TASKS.add(task)
            task.add_done_callback(_DEPARTURE_TASKS.discard)
            return web.json_response({"ok": True})
        workflow_info = body.get("workflow") if isinstance(body.get("workflow"), dict) else None
        result = await refresh_canvas_host(project_id, host_id, source_node_id, session_id, workflow_info)
        if not result.get("ok"):
            result = await register_canvas_host(
                project_id,
                source_node_id,
                session_id,
                str(body.get("workflow_id") or ""),
                str(body.get("workflow_label") or ""),
                host_id=host_id,
                workflow_info=workflow_info,
            )
        status = 200 if result.get("ok") else 409
        return web.json_response(result, status=status)

    @routes.post("/sonder-editor/session/{project_id}/reconnect")
    async def api_reconnect_editor_tab(request: web.Request) -> web.Response:
        """Reconnect it (Run cutoff Phase 1b.1): this live canvas host takes a
        mounted tab of its node and workflow whose canvas is gone. Same-origin only,
        as every mutating Sonder route (the origin middleware)."""
        remember_event_loop()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        result = await reconnect_tab(
            request.match_info.get("project_id", ""),
            str(body.get("host_id") or ""),
            str(body.get("session_id") or ""),
            str(body.get("owner_tag") or ""),
        )
        return web.json_response(result, status=200 if result.get("ok") else 409)

    @routes.post("/sonder-editor/session/{project_id}/release")
    async def api_release_editor_session(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        result = await release_session(
            request.match_info.get("project_id", ""),
            str(body.get("session_id") or ""),
            force=bool(body.get("force")),
            host_id=str(body.get("host_id") or ""),
            source_node_id=str(body.get("source_node_id") or ""),
        )
        status = 200 if result.get("ok") else 409
        return web.json_response(result, status=status)

    @routes.post("/sonder-editor/session/{project_id}/handoff")
    async def api_create_editor_handoff(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        result = await create_handoff(
            request.match_info.get("project_id", ""),
            str(body.get("session_id") or ""),
            host_id=str(body.get("host_id") or ""),
            source_node_id=str(body.get("source_node_id") or ""),
        )
        status = 200 if result.get("ok") else 409
        return web.json_response(result, status=status)

    def _control_relay_status(payload: dict) -> int:
        if payload.get("ok"):
            return 200
        return 400 if payload.get("code") in ("invalid_view", "invalid_ack", "invalid_change", "invalid_visibility", "invalid_receipts", "invalid_host") else 409

    async def _control_relay_response(payload: dict) -> web.Response:
        # A bounded queue can still contain 16 MiB of text. Encode on a worker,
        # including its UTF-8 bytes; web.json_response would dump on this loop.
        encoded = await asyncio.to_thread(lambda: json.dumps(payload).encode("utf-8"))
        return web.Response(body=encoded, content_type="application/json", status=_control_relay_status(payload))

    async def _control_relay_body(request: web.Request) -> dict:
        # Cap before parsing; content_length alone misses chunked uploads.
        limit = CONTROLS_MAX_BYTES
        data = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            data.extend(chunk)
            if len(data) > limit:
                raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
        try:
            body = await asyncio.to_thread(json.loads, bytes(data))
        except (ValueError, UnicodeError, RecursionError):
            raise web.HTTPBadRequest(text="The request body must be a JSON object.") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="The request body must be a JSON object.")
        return body

    @routes.get("/sonder-editor/project/{project_id}/controls")
    async def api_get_controls_view(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        payload = await get_controls_view(project_id, str(request.query.get("host_id") or ""))
        payload = await asyncio.to_thread(control_descriptors.json_safe, payload)
        return await _control_relay_response(payload)

    @routes.put("/sonder-editor/project/{project_id}/controls")
    async def api_publish_controls_view(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        body = await _control_relay_body(request)
        payload = await publish_controls_view(project_id, str(body.get("host_id") or ""),
                                              str(body.get("session_id") or ""), body)
        return await _control_relay_response(payload)

    @routes.post("/sonder-editor/project/{project_id}/control_changes")
    async def api_post_control_changes(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        body = await _control_relay_body(request)
        payload = await post_control_changes(project_id, str(body.get("host_id") or ""),
                                            str(body.get("session_id") or ""), body.get("changes"),
                                            expect=body.get("expect"))
        return await _control_relay_response(payload)

    @routes.get("/sonder-editor/project/{project_id}/control_changes")
    async def api_get_control_changes(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        payload = await get_control_changes(project_id, str(request.query.get("host_id") or ""),
                                            str(request.query.get("session_id") or ""))
        return await _control_relay_response(payload)

    @routes.put("/sonder-editor/project/{project_id}/controls_visibility")
    async def api_controls_visibility(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        body = await _control_relay_body(request)
        payload = await set_controls_visibility(project_id, str(body.get("host_id") or ""),
                                               str(body.get("session_id") or ""), body.get("visible"), body.get("seen"),
                                               body.get("manage"), body.get("filter"), body.get("views"))
        return await _control_relay_response(payload)

    @routes.get("/sonder-editor/project/{project_id}/widget_state")
    async def api_get_editor_widget_state(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        payload = await get_widget_state(
            project_id,
            str(request.query.get("source_node_id") or ""),
            host_id=str(request.query.get("host_id") or ""),
        )
        return web.json_response(payload)

    @routes.put("/sonder-editor/project/{project_id}/widget_state")
    async def api_put_editor_widget_state(request: web.Request) -> web.Response:
        remember_event_loop()
        try:
            project_id = _session_relay_project_id(request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        values = body.get("values")
        if not isinstance(values, dict):
            name = str(body.get("name") or "")
            values = {name: body.get("value")} if name else {}
        source_node_id = str(body.get("source_node_id") or request.query.get("source_node_id") or "")
        host_id = str(body.get("host_id") or request.query.get("host_id") or "")
        session_id = str(body.get("session_id") or "")
        replace = bool(body.get("replace") or body.get("seed"))
        if replace:
            payload = await seed_widget_state(
                project_id,
                source_node_id,
                session_id,
                values,
                host_id=host_id,
            )
        else:
            payload = await update_widget_state(
                project_id,
                source_node_id,
                session_id,
                values,
                host_id=host_id,
            )
        status = 200 if payload.get("ok", True) else 409
        return web.json_response(payload, status=status)

    # -----------------------------------------------------------------------
    # Install-level server settings and external project links
    # -----------------------------------------------------------------------

    # Trusting a folder outside the projects folder is decided on the ComfyUI machine:
    # linking one and turning links on. Removing trust (turning links off, unlinking)
    # stays allowed from anywhere. `can_manage` lets every editor mode and the Launcher
    # disable those controls up front with the same sentence.
    #
    # Share Projects Between ComfyUI Servers is open to any client, in both directions: it
    # grants no trust (unlike links), and turning it on touches only the projects folder,
    # whose drive it checks. A remote editor can already delete projects. Don't harmonise
    # it with the links rule.
    def _server_settings_payload(request, values=None):
        values = values or server_settings.current()
        return {
            "allow_external_project_links": values[server_settings.LINKS_KEY],
            "share_projects_between_servers": values[server_settings.SHARING_KEY],
            "can_manage": is_loopback_request(request),
        }

    def _check_projects_drive():
        """``project_file_lock.probe_locks`` on the projects folder, created first."""
        base_dir = _configured_base_dir()
        if not base_dir:
            return project_file_lock.PROBE_FAILED, "no projects folder is configured"
        try:
            os.makedirs(base_dir, exist_ok=True)
        except OSError as exc:
            return project_file_lock.PROBE_FAILED, f"could not create {base_dir}: {exc}"
        outcome, detail = project_file_lock.probe_locks(base_dir)
        return outcome, f"{base_dir}: {detail}" if detail else ""

    def _check_projects_drive_unless_shared():
        """Turning sharing on checks the drive; it is already on, nothing to check. Off the
        event loop: a settings read can wait on a write's retries."""
        if server_settings.sharing_enabled():
            return project_file_lock.PROBE_OK, ""
        return _check_projects_drive()

    @routes.get("/sonder-editor/server-settings")
    async def api_get_server_settings(request: web.Request) -> web.Response:
        return web.json_response(_server_settings_payload(request))

    @routes.put("/sonder-editor/server-settings")
    async def api_update_server_settings(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)

        keys = server_settings.KEYS
        if (not isinstance(body, dict) or not any(key in body for key in keys)
                or any(key in body and not isinstance(body[key], bool) for key in keys)):
            return _json_error(
                "Send allow_external_project_links, share_projects_between_servers or both, as booleans", 400)
        changes = {key: body[key] for key in keys if key in body}
        # Every check runs before the one settings write, so a refusal changes nothing.
        if changes.get(server_settings.LINKS_KEY) and not is_loopback_request(request):
            return local_only_response(MACHINE_ONLY_MESSAGE)
        if changes.get(server_settings.SHARING_KEY):
            outcome, detail = await asyncio.to_thread(_check_projects_drive_unless_shared)
            if outcome != project_file_lock.PROBE_OK:
                # The path stays in the log: the answer can go to another machine.
                logger.warning("Share Projects Between ComfyUI Servers was not turned on (%s): %s",
                               outcome, detail)
                if outcome == project_file_lock.PROBE_UNSUPPORTED:
                    return web.json_response({
                        "ok": False, "code": "locks_unsupported",
                        "error": "The projects folder is on a drive that doesn't support file locks, so "
                                 "projects shared between ComfyUI servers can't be protected there."},
                        status=409)
                return web.json_response({
                    "ok": False, "code": "lock_check_failed",
                    "error": "Couldn't check file locks in the projects folder, so the setting stayed "
                             "off. The ComfyUI console says why."},
                    status=500)
        try:
            values = await asyncio.to_thread(server_settings.update, changes)
        except server_settings.SettingsUnreadable:
            logger.warning("Sonder server settings were not changed: %s cannot be read",
                           server_settings.settings_path())
            return web.json_response({
                "ok": False, "code": "settings_unreadable",
                "error": "The server settings file can't be read, so nothing was changed."}, status=500)
        except server_settings.SettingsUnavailable:
            return _json_error("Cannot save server settings: ComfyUI user directory unavailable", 500)
        except OSError:
            # The path stays in the log: any client can change sharing.
            logger.exception("Failed to save Sonder server settings")
            return _json_error("Could not save server settings. The ComfyUI console says why.", 500)
        return web.json_response(_server_settings_payload(request, values))

    @routes.post("/sonder-editor/projects/link")
    async def api_link_project(request: web.Request) -> web.Response:
        if not is_loopback_request(request):
            return local_only_response(MACHINE_ONLY_MESSAGE)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("JSON object required", 400)
        try:
            linked = await asyncio.to_thread(external_links.create_project_link, body.get("path", ""))
        except external_links.LinkError as exc:
            return web.json_response({"error": str(exc), "code": exc.code}, status=exc.status)
        return web.json_response({"project": linked}, status=201)

    @routes.post("/sonder-editor/projects/unlink")
    async def api_unlink_project(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("JSON object required", 400)
        try:
            removed = await asyncio.to_thread(external_links.remove_project_link, body.get("project_id", ""))
        except external_links.LinkError as exc:
            return _json_error(str(exc), exc.status)
        if not removed:
            return _json_error("Project link not found", 404)
        return web.json_response({"ok": True})

    # -----------------------------------------------------------------------
    # Project CRUD
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/projects")
    async def api_list_projects(request: web.Request) -> web.Response:
        if "base_dir" in request.query:
            return _json_error("base_dir query is no longer supported", 400)
        base_dir = _configured_base_dir()
        if not base_dir:
            return _json_error("base_dir required", 400)
        projects = await run_project_io(list_projects, base_dir)
        return web.json_response({"projects": projects})

    @routes.get("/sonder-editor/project/{project_id}")
    async def api_get_project(request: web.Request) -> web.Response:
        try:
            def load_and_serialize_project() -> str:
                project = _load_project_from_request(request)
                return json.dumps(project.to_dict(), ensure_ascii=False)

            body = await run_project_io(load_and_serialize_project)
            return web.Response(text=body, content_type="application/json")
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

    @routes.get("/sonder-editor/project/{project_id}/references")
    async def api_get_references(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(
                _load_project_from_request,
                request,
                repair_missing_frames=False,
            )
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        return web.json_response(_references_payload(project))

    @routes.post("/sonder-editor/project/{project_id}/prompt-context/profiles/verify")
    async def api_verify_prompt_context_profile_create(request: web.Request) -> web.Response:
        """Read-only exact-definition recovery after an uncertain immutable create."""
        try:
            project = await run_project_io(_load_project_from_request, 
                request, repair_missing_frames=False, version_checked=False)
            attempted = _normalize_prompt_context_profile_create(project, await request.json())
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except (json.JSONDecodeError, ValueError):
            return _json_error("Invalid profile verification request", 400)
        matches = any(value.get("content_hash") == attempted["content_hash"]
                      and prompt_context.profile_key(value) == prompt_context.profile_key(attempted)
                      for value in project.prompt_context_profiles)
        return web.json_response({"matches": matches,
                                  "prompt_context_profiles": project.prompt_context_profiles})

    @routes.post("/sonder-editor/project/{project_id}/scenes/{scene_id}/prompt-context/compile")
    async def api_compile_prompt_context_candidate(request: web.Request) -> web.Response:
        """Compile versioned candidate authoring state without mutating disk.

        JSON parsing and aiohttp response construction stay on the event loop;
        all candidate copying, overlays, window resolution and compilation run
        in a worker against this request's private project instance.
        """
        record_diag_event(
            "prompt_context_compile_route_entry",
            project_id=str(request.match_info.get("project_id", "") or ""),
            scene_id=str(request.match_info.get("scene_id", "") or ""),
            purpose=_diagnostic_header(request, "X-Sonder-Prompt-Purpose"),
            request_id=_diagnostic_header(request, "X-Sonder-Prompt-Request-Id"),
            attempt=_diagnostic_header(request, "X-Sonder-Prompt-Attempt"),
        )
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Prompt Context candidate must be an object", 400)
        projections = None
        if "preview_response" in body:
            if body.get("preview_response") != PROMPT_PREVIEW_STREAM:
                return web.json_response({
                    "error": "Unknown preview_response",
                    "code": "invalid_prompt_preview_response",
                }, status=400)
            projections, refusal = _prompt_preview_stream_request(body)
            if refusal is not None:
                return web.json_response(refusal[1], status=refusal[0])
        try:
            project = await run_project_io(
                _load_project_from_request, request,
                repair_missing_frames=False, version_checked=False)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)

        expected = str(body.get("base_modified_at") or
                       body.get("project_version") or "")
        actual = str(getattr(project, "modified_at", "") or "")
        if expected and expected != actual:
            raise ProjectVersionConflict(
                project_dir=getattr(project, "project_dir", ""),
                expected_modified_at=expected,
                actual_modified_at=actual,
                current_data=project_conflict_projection(project),
            )

        if projections is not None:
            return await _stream_prompt_preview(request, project, body, projections)
        status, payload = await asyncio.to_thread(
            _compile_prompt_context_candidate_sync,
            project,
            request.match_info["scene_id"],
            body,
        )
        return web.json_response(payload, status=status)

    @routes.post("/sonder-editor/project/{project_id}/references/mutations")
    async def api_apply_reference_mutations(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Reference mutation body must be an object", 400)
        operations = body.get("operations", [])
        if not isinstance(operations, list) or not operations:
            return _json_error("operations must be a non-empty list", 400)
        try:
            project, payload = await run_project_io(
                _apply_reference_mutations_sync,
                request,
                operations,
            )
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        _remember_request_project(request, project)
        return web.json_response(payload)

    @routes.get("/sonder-editor/project/{project_id}/dormant_summary")
    async def api_get_dormant_summary(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        summary = await asyncio.to_thread(
            _build_dormant_summary, project,
            scene_id=request.query.get("scene_id", ""),
            selection_start=request.query.get("selection_start", 0),
            selection_end=request.query.get("selection_end", 0),
            pre_context_frames=request.query.get("pre_context_frames", 0),
            post_context_frames=request.query.get("post_context_frames", 0),
        )
        return web.json_response(summary)

    @routes.post("/sonder-editor/project")
    async def api_create_project(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)

        name = body.get("name", "Untitled")
        fps = body.get("fps", 24.0)
        width = body.get("width", 1280)
        height = body.get("height", 720)
        template_id = body.get("template_id", "free") or "free"
        raw_frame_constraint = body.get("frame_constraint")
        frame_constraint = raw_frame_constraint if isinstance(raw_frame_constraint, dict) and raw_frame_constraint else None
        raw_audio_constraint = body.get("audio_constraint")
        audio_constraint = raw_audio_constraint if isinstance(raw_audio_constraint, dict) and raw_audio_constraint else None
        raw_channel_template = body.get(
            prompt_channel_templates.PROJECT_TEMPLATE_KEY,
            prompt_channel_templates.DEFAULT_NEW_PROJECT_CHANNEL_TEMPLATE_ID,
        )
        if isinstance(raw_channel_template, dict):
            channel_template = prompt_channel_templates.strict_normalize_channel_template(
                raw_channel_template)
            if channel_template is None:
                return _json_error("Invalid prompt channel template", 400)
        else:
            channel_template_id = str(raw_channel_template or "")
            if channel_template_id not in prompt_channel_templates.PROMPT_CHANNEL_TEMPLATE_PRESETS:
                return _json_error("Unknown prompt channel template", 400)
            channel_template = prompt_channel_templates.get_channel_template(
                channel_template_id)
        if "base_dir" in body or "base_dir" in request.query:
            return _json_error("base_dir is no longer accepted", 400)
        base_dir = _configured_base_dir()

        if not base_dir:
            return _json_error("base_dir is required", 400)

        def create_configured_project():
            project, was_created = create_project(
                name, fps, width, height, template_id, base_dir,
                return_created=True)
            changed = False
            if frame_constraint is not None:
                project.frame_constraint = frame_constraint
                changed = True
            if was_created:
                # Only a project this request created takes the creator's grid; an
                # existing one keeps what it stored (create here also opens).
                if audio_constraint is not None:
                    project.audio_constraint = audio_constraint
                if not isinstance(project.metadata, dict):
                    project.metadata = {}
                project.metadata[prompt_channel_templates.PROJECT_TEMPLATE_KEY] = (
                    prompt_channel_templates.project_template_value(channel_template))
                changed = True
            if changed:
                save_project(project, expected_modified_at=project.modified_at)
            # The request's last save (or none: an open that changed nothing) commits
            # its logical edit. Not armed: the open's saves stay untagged for refresh.
            sdk_runs.record_edit_committed(
                write_request.current_edit(),
                sdk_runs.COMMIT_SAVED if changed or was_created else sdk_runs.COMMIT_NOOP)
            return project

        try:
            # Cancellation cannot strand a newly created root between creation
            # and requested initialization; the complete worker owns both.
            project = await run_project_io(create_configured_project)
            return web.json_response(project.to_dict(), status=201)
        except ProjectVersionConflict:
            raise
        except ProjectStorageError:
            # `create_project` LOADS when the folder already exists
            # (`project_manager.py`), so re-creating a project whose durable storage is
            # unreadable raises here; the `save_project` in `create_configured_project`
            # is the second route. The broad catch below would render the message, so
            # the middleware owns this class instead.
            #
            # Not `project.to_dict()`: that serialises assets with
            # `include_provenance=False`, which reads `generation_params_for_storage` —
            # the backing value, deliberately bypassing hydration so persistence never
            # triggers a disk read.
            raise
        except Exception as e:
            logger.exception("Failed to create project")
            return _json_error(str(e), 500)

    @routes.put("/sonder-editor/project/{project_id}")
    async def api_update_project(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        # Everything that does not depend on the document is checked before the commit,
        # so a bad body is a 400 without a load.
        incoming_metadata = body.get("metadata")
        if "metadata" in body and not isinstance(incoming_metadata, dict):
            return _json_error("metadata must be an object", 400)
        if isinstance(incoming_metadata, dict):
            incoming_metadata = dict(incoming_metadata)
            try:
                if "reference_fit_mode" in incoming_metadata:
                    incoming_metadata["reference_fit_mode"] = _validated_fit_mode(
                        incoming_metadata["reference_fit_mode"])
                if "reference_crop_position" in incoming_metadata:
                    incoming_metadata["reference_crop_position"] = _validated_crop_position(
                        incoming_metadata["reference_crop_position"])
                try:
                    proxy_media.validate_settings_update(incoming_metadata)
                except ValueError as exc:
                    _mutation_error(str(exc), 400, "invalid_proxy_setting")
            except ProjectMutationRequestError as exc:
                return _mutation_json_error(exc)
            body = {**body, "metadata": incoming_metadata}

        if ("prompt_context_profiles" in body
                and "create_prompt_context_profile" in body):
            return web.json_response({
                "error": ("Use either prompt_context_profiles or "
                          "create_prompt_context_profile"),
                "code": "invalid_prompt_context_profile",
            }, status=400)
        fps = None
        if "fps" in body:
            try:
                fps = float(body["fps"])
            except (TypeError, ValueError):
                return _json_error("fps must be a number", 400)
        resolution = None
        if "resolution" in body:
            try:
                resolution = tuple(body["resolution"])
            except TypeError:
                return _json_error("resolution must be a list", 400)
        units = None
        if "prompt_semantic_units" in body:
            raw_units = body.get("prompt_semantic_units")
            if not isinstance(raw_units, list):
                return _json_error("prompt_semantic_units must be a list", 400)
            units = [prompt_context.normalize_semantic_unit(value)
                     for value in raw_units if isinstance(value, dict)]
            ids = [value["semantic_unit_id"] for value in units]
            if len(ids) != len(set(ids)):
                return _json_error("Duplicate prompt semantic unit id", 400)
        template_key = prompt_channel_templates.PROJECT_TEMPLATE_KEY
        next_channel_template = None
        if isinstance(incoming_metadata, dict) and template_key in incoming_metadata:
            raw_next = incoming_metadata[template_key]
            if isinstance(raw_next, dict):
                # A project-owned fork from the template editor. Normalize before it
                # reaches the project, so a malformed dict cannot become the template
                # every later read resolves against.
                next_channel_template = prompt_channel_templates.strict_normalize_channel_template(raw_next)
                if next_channel_template is None:
                    return _json_error("Invalid prompt channel template", 400)
            else:
                next_channel_template = prompt_channel_templates.get_channel_template(raw_next)
        heal_only = set(body) <= _HEAL_KEYS

        # Every document check runs here, on each attempt's document. Profile and
        # Subject-unit validation read what is stored, and the channel-template switch
        # recollapses the scenes it finds. A heal-only body changes the document only
        # when a guarded value differs; any other body always saves.
        def update_project(project: TimelineProject) -> tuple[bool, None]:
            normalized_profile_update = None
            # Whole-list profile write. Retained for compatibility only: since Rollback
            # Phase 4b no frontend in this repository sends it (a format step deletes
            # or re-creates one format by name). Remove once no supported frontend
            # sends it; 0.9.4's Undo of a new prompt format is the last sender. While
            # it exists its in-use refusal stays authoritative.
            if "prompt_context_profiles" in body:
                try:
                    normalized_profile_update = _normalize_prompt_context_profile_update(
                        project, copy.deepcopy(body.get("prompt_context_profiles")))
                except ProjectMutationRequestError as exc:
                    if not hasattr(exc, "usages"):
                        raise
                    refusal = {"error": exc.message, "code": exc.code}
                    if exc.details is not None:
                        refusal["conflict"] = copy.deepcopy(exc.details)
                    refusal["usages"] = exc.usages
                    raise _AssetDeleteRefused(refusal, exc.status) from exc
            elif "create_prompt_context_profile" in body:
                normalized_profile_update = _create_prompt_context_profile(
                    project, copy.deepcopy(body.get("create_prompt_context_profile")))

            if "name" in body:
                project.name = body["name"]
            if fps is not None:
                project.fps = fps
            if resolution is not None:
                project.resolution = resolution
            if "template_id" in body:
                project.template_id = str(body.get("template_id") or "free")
            constraints_changed = _apply_guarded_constraints(project, body)
            if normalized_profile_update is not None:
                project.prompt_context_profiles = normalized_profile_update
            if units is not None:
                attempt_units = copy.deepcopy(units)
                stored_sources = {
                    str(value.get("semantic_unit_id") or ""): value.get("sources") or []
                    for value in project.prompt_semantic_units if isinstance(value, dict)}
                for unit in attempt_units:
                    handle = _validated_prompt_handle(unit.get("handle"))
                    _require_prompt_handle_available(
                        project, handle, "prompt identity",
                        unit["semantic_unit_id"], semantic_units=attempt_units)
                    _validated_prompt_identity_sources(
                        project, None, unit.get("sources"),
                        previous=stored_sources.get(unit["semantic_unit_id"], ()),
                        identity_name=str(unit.get("name") or ""))
                project.prompt_semantic_units = attempt_units
            if isinstance(incoming_metadata, dict):
                incoming = copy.deepcopy(incoming_metadata)
                # A channel-template switch rewrites every section in every scene,
                # because the template is project-level. It happens HERE, inside the
                # one save that moves the pointer, so the metadata and the section
                # text can never disagree -- a client-side sweep would leave them
                # split if it failed partway.
                if next_channel_template is not None:
                    previous = prompt_channel_templates.resolve_channel_template(project.metadata)
                    nxt = copy.deepcopy(next_channel_template)
                    incoming[template_key] = prompt_channel_templates.project_template_value(nxt)
                    # Compare the channel SETS, not just the ids: editing a custom
                    # template in place keeps its id while renaming or removing
                    # channels, which is exactly a template switch for the text.
                    if (prompt_channel_templates.template_channel_keys(previous)
                            != prompt_channel_templates.template_channel_keys(nxt)):
                        _recollapse_prompt_channels(project, previous, nxt)
                    if (prompt_channel_templates.global_channel_keys(previous)
                            != prompt_channel_templates.global_channel_keys(nxt)):
                        _recollapse_scene_globals(project, previous, nxt)
                    _release_incompatible_scene_profiles(project, nxt)
                project.metadata.update(incoming)
            return (constraints_changed if heal_only else True), None

        result, refused = await _run_registered_route_write(
            request, "PUT /sonder-editor/project/{project_id}", update_project, body=body)
        if refused is not None:
            return refused
        project = result[0]
        if isinstance(incoming_metadata, dict) and proxy_media.METADATA_TIMING_KEY in incoming_metadata:
            await asyncio.to_thread(proxy_media.worker().settings_changed, project.project_dir)
        return web.json_response(await run_project_io(project.to_dict))

    def _storage_project_dir(request: web.Request) -> str:
        """By folder: these projects may not load, and a malformed document has no id."""
        if "path" in request.query:
            raise _bad_project_request("?path is no longer supported for project routes")
        project_dir = _project_dir_for_folder(request.match_info.get("project_id", ""))
        if not project_dir:
            raise FileNotFoundError("Project not found")
        return project_dir

    @routes.get("/sonder-editor/project/{project_id}/storage/check")
    async def api_check_storage(request: web.Request) -> web.Response:
        """What is missing or damaged in this project's stored components. Read only, by a
        user's request only: outside the change-certificate contract."""
        try:
            project_dir = await run_project_io(_storage_project_dir, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        return web.json_response({
            "ok": True, **await run_project_io(project_repair.inspect_storage, project_dir)})

    @routes.post("/sonder-editor/project/{project_id}/storage/repair")
    async def api_repair_storage(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        digest = body.get("digest") if isinstance(body, dict) else None
        if not isinstance(digest, str) or not digest:
            return _json_error("digest is required", 400)
        try:
            project_dir = await run_project_io(_storage_project_dir, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        try:
            result = await run_project_io(project_repair.repair_storage, project_dir, digest)
        except project_repair.RepairPlanStale:
            return web.json_response({
                "ok": False, "code": "repair_plan_stale",
                "error": "The project changed since it was checked. Check it again."}, status=409)
        except project_repair.RepairRefused as exc:
            return web.json_response({
                "ok": False, "code": "repair_refused", "reason": exc.reason,
                "error": "This project can't be repaired. Check it again for the reason."}, status=409)
        except ProjectBusyError:
            raise  # the middleware's answer
        except OSError:
            # A repair raises only before project.json is written.
            logger.exception("Repairing a project's storage failed")
            return web.json_response({
                "ok": False, "code": "repair_failed",
                "error": "The project folder could not be written, so nothing was repaired. Check the project again."},
                status=500)
        # The repair's root write committed; not armed, so recorded here.
        sdk_runs.record_edit_committed(write_request.current_edit())
        return web.json_response({"ok": True, **result})

    @routes.post("/sonder-editor/project/{project_id}/reveal")
    async def api_reveal_project(request: web.Request) -> web.Response:
        # Local-only convenience: open the project folder selected in the OS file
        # manager so the user can rename/delete it on disk. Path is containment-
        # validated by _direct_project_dir_from_request / project.project_dir. Resolving
        # the folder never writes the project (no repair save) nor moves the browser's
        # version map.
        try:
            project_dir = await run_project_io(
                _project_dir_without_model, request, remember_project=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        if not project_dir or not os.path.isdir(project_dir):
            return _json_error("Project folder not found", 404)
        ok, err = _reveal_in_file_manager(project_dir)
        if not ok:
            return _json_error(err or "Could not open folder", 400)
        return web.json_response({"ok": True})

    # -----------------------------------------------------------------------
    # Timeline export jobs
    # -----------------------------------------------------------------------

    @routes.post("/sonder-editor/project/{project_id}/render_timeline")
    async def api_start_render_timeline(request: web.Request) -> web.Response:
        # Version-checked (a stale page's export is a 409) but no repair save: the export
        # never reads `total_source_frames`, and its result commits through
        # `save_generated_project`, which merges onto the stored document anyway.
        try:
            project = await run_project_io(
                _load_project_from_request, request, repair_missing_frames=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON body", "code": "invalid_json"}, status=400)

        try:
            job = _TIMELINE_EXPORTS.start(project, body if isinstance(body, dict) else {})
        except ExportAlreadyRunning as e:
            return web.json_response(
                {"error": "export_running", "code": "export_running", "job_id": e.job_id},
                status=409,
            )
        except ValueError as e:
            return web.json_response({"error": str(e), "code": "invalid_request"}, status=400)
        except Exception as e:
            logger.exception("Failed to start timeline export")
            return web.json_response({"error": str(e), "code": "export_start_failed"}, status=500)

        return web.json_response({
            "job_id": job.job_id,
            "status": "running",
            "phase": job.phase,
        })

    @routes.get("/sonder-editor/project/{project_id}/render_timeline/{job_id}")
    async def api_get_render_timeline_job(request: web.Request) -> web.Response:
        try:
            project_dir = await run_project_io(_project_dir_without_model, request, remember_project=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        job = _TIMELINE_EXPORTS.get(request.match_info.get("job_id", ""))
        if not job:
            return web.json_response({"error": "Export job not found", "code": "not_found"}, status=404)
        if not _timeline_job_matches_project(job, project_dir):
            return web.json_response({"error": "Export job not found", "code": "not_found"}, status=404)
        return web.json_response(await run_project_io(_timeline_export_job_response, request, job))

    @routes.post("/sonder-editor/project/{project_id}/render_timeline/{job_id}/cancel")
    async def api_cancel_render_timeline_job(request: web.Request) -> web.Response:
        try:
            project_dir = await run_project_io(_project_dir_without_model, request, remember_project=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        job_id = request.match_info.get("job_id", "")
        job = _TIMELINE_EXPORTS.get(job_id)
        if not job:
            return web.json_response({"error": "Export job not found", "code": "not_found"}, status=404)
        if not _timeline_job_matches_project(job, project_dir):
            return web.json_response({"error": "Export job not found", "code": "not_found"}, status=404)
        job = _TIMELINE_EXPORTS.cancel(job_id)
        if not job:
            return web.json_response({"error": "Export job not found", "code": "not_found"}, status=404)
        return web.json_response(job.public_status())

    # -----------------------------------------------------------------------
    # Render cache
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/project/{project_id}/cache/renders")
    async def api_list_render_cache(request: web.Request) -> web.Response:
        try:
            # Derived cache maintenance needs storage only; it never writes project state.
            project_dir = await run_project_io(_project_dir_without_model, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        try:
            entries = await asyncio.to_thread(_list_render_cache_entries, project_dir)
        except RenderCacheError as e:
            return _json_error(str(e), 400)
        except OSError as e:
            logger.warning("Failed to list render cache entries: %s", e)
            return _json_error("Failed to list render cache entries", 500)
        return web.json_response(entries)

    @routes.post("/sonder-editor/project/{project_id}/cache/renders/sweep")
    async def api_sweep_render_cache(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict) or "max_size_bytes" not in body:
            return _json_error("max_size_bytes is required", 400)
        raw_budget = body.get("max_size_bytes")
        if raw_budget is None:
            max_size_bytes = None
        elif (
            isinstance(raw_budget, bool)
            or not isinstance(raw_budget, int)
            or raw_budget < 0
            or raw_budget > 9_007_199_254_740_991
        ):
            return _json_error("max_size_bytes must be a non-negative safe integer or null", 400)
        else:
            max_size_bytes = raw_budget

        try:
            # Derived cache maintenance needs storage only; it never writes project state.
            project_dir = await run_project_io(_project_dir_without_model, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        try:
            result = await asyncio.to_thread(enforce_render_cache_budget, project_dir, max_size_bytes)
        except RenderCacheError as e:
            return _json_error(str(e), 400)
        except OSError as e:
            logger.warning("Failed to sweep render cache: %s", e)
            return _json_error("Failed to sweep render cache", 500)
        return web.json_response(result)

    # Retained for external/manual clients; no frontend caller as of 0.3.0.
    # Removable once a release ships with no non-frontend caller observed.
    @routes.delete("/sonder-editor/project/{project_id}/cache/renders/{filename}")
    async def api_delete_render_cache_entry(request: web.Request) -> web.Response:
        try:
            # Derived cache maintenance needs storage only; it never writes project state.
            project_dir = await run_project_io(_project_dir_without_model, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        try:
            payload = await asyncio.to_thread(
                delete_render_cache_entry,
                project_dir,
                request.match_info.get("filename", ""),
            )
        except FileNotFoundError:
            return _json_error("Render cache entry not found", 404)
        except RenderCacheActiveError:
            return _json_error("Render cache entry is active", 409)
        except RenderCacheError as e:
            return _json_error(str(e), 400)
        except PermissionError:
            logger.warning("Permission denied deleting render cache entry")
            return _json_error("Render cache entry is locked", 409)
        except OSError as e:
            logger.warning("Failed to delete render cache entry: %s", e)
            return _json_error("Failed to delete render cache entry", 500)

        return web.json_response(payload)

    # -----------------------------------------------------------------------
    # Asset management
    # -----------------------------------------------------------------------

    async def _asset_detail_batch_response(request: web.Request, reader) -> web.Response:
        """One bound and one error policy for the gallery's two detail batch reads.

        At most 64 ids, so one request never holds the project lock for a whole large
        project's worth of component reads. The 404 is a fixed sentence: the reader's own
        `FileNotFoundError` can name the absolute `project.json` path when the folder
        vanishes between resolution and read.
        """
        ids = request.query.getall("asset_id", [])
        if not ids or len(ids) > 64:
            return _json_error("Request between 1 and 64 asset ids", 400)
        try:
            def read_batch():
                return reader(_project_dir_without_model(request), ids)
            return web.json_response(await run_project_io(read_batch))
        except FileNotFoundError:
            return _json_error("Project not found", 404)

    @routes.get("/sonder-editor/project/{project_id}/assets/provenance")
    async def api_asset_provenance_batch(request: web.Request) -> web.Response:
        from .project_storage import read_asset_provenance_batch
        return await _asset_detail_batch_response(request, read_asset_provenance_batch)

    @routes.get("/sonder-editor/project/{project_id}/assets/search-metadata")
    async def api_asset_search_metadata_batch(request: web.Request) -> web.Response:
        """Search projection: raw `tracked_metadata` plus each asset's other searchable text."""
        from .project_storage import read_asset_search_metadata_batch
        return await _asset_detail_batch_response(request, read_asset_search_metadata_batch)

    @routes.get("/sonder-editor/project/{project_id}/assets/{asset_id}/provenance")
    async def api_asset_provenance(request: web.Request) -> web.Response:
        from .project_storage import read_asset_provenance
        def read_provenance():
            return read_asset_provenance(_project_dir_without_model(request),
                                        request.match_info.get("asset_id", ""))
        try:
            return web.json_response(await run_project_io(read_provenance))
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)

    @routes.get("/sonder-editor/project/{project_id}/assets")
    async def api_list_assets(request: web.Request) -> web.Response:
        """List saved assets in a project, optionally filtered by type."""
        try:
            project = await run_project_io(_load_project_from_request, request, repair_missing_frames=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        asset_type = request.query.get("type", "")
        include_trashed = _query_flag(request.query.get("include_trashed"))
        if asset_type:
            assets = project.get_assets_by_type(asset_type)
        else:
            assets = project.assets
        if not include_trashed:
            assets = [asset for asset in assets if not _asset_is_trashed(asset)]

        result = await run_project_io(_asset_payloads, project, assets)

        return web.json_response({
            "project_id": project.project_id,
            "modified_at": project.modified_at,
            "assets": result,
            "folders": _collect_asset_folders(project),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/sync")
    async def api_sync_assets(request: web.Request) -> web.Response:
        """Synchronize media-folder discovery/repair/trash cleanup, then return assets."""
        try:
            # No loader repair save: a sync writes only through its own phases. The
            # `total_source_frames` back-fill is left to the next ordinary load.
            project = await run_project_io(
                _load_project_from_request, request, repair_missing_frames=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        trash_retention_days = _query_nonnegative_int(
            request.query.get("retention_days"),
            TRASH_RETENTION_DAYS,
        )
        trash_max_size_mb = _query_optional_nonnegative_float(
            request.query.get("max_size_mb"),
            None,
        )

        project = await run_project_io(
            _sync_media_folder_versioned,
            project,
            trash_retention_days,
            trash_max_size_mb,
            # The client's `If-Match` gated the first load. Every later phase works
            # from preconditions the server derives itself, and the phase before it
            # may already have committed, so re-checking the header here would refuse
            # the sync's own progress. No loader repair save either.
            reload_project=lambda: _load_project_from_request(
                request, repair_missing_frames=False, version_checked=False),
        )
        # Every phase saved, found nothing to change, or was skipped as busy or held
        # elsewhere (a verified no-op, M1); a phase that raised never reaches here. Its
        # saves are not armed, so the sync's logical edit is recorded here.
        sdk_runs.record_edit_committed(write_request.current_edit())
        _remember_request_project(request, project)

        asset_type = request.query.get("type", "")
        include_trashed = _query_flag(request.query.get("include_trashed"))
        if asset_type:
            assets = project.get_assets_by_type(asset_type)
        else:
            assets = project.assets
        if not include_trashed:
            assets = [asset for asset in assets if not _asset_is_trashed(asset)]

        result = await run_project_io(_asset_payloads, project, assets)
        return web.json_response({
            "project_id": project.project_id,
            "modified_at": project.modified_at,
            "assets": result,
            "folders": _collect_asset_folders(project),
        })

    @routes.get("/sonder-editor/project/{project_id}/assets/folders")
    async def api_list_asset_folders(request: web.Request) -> web.Response:
        """List the project's asset folders alone, for folder pickers.

        Read-only: no repair save and no asset payloads, which the dormant list
        builds for every asset.
        """
        def _load_folders():
            project = _load_project_from_request(request, repair_missing_frames=False)
            return project, _collect_asset_folders(project)

        try:
            project, folders = await run_project_io(_load_folders)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        return web.json_response({
            "project_id": project.project_id,
            "modified_at": project.modified_at,
            "folders": folders,
        })

    @routes.get("/sonder-editor/project/{project_id}/assets/dormant")
    async def api_list_dormant_assets(request: web.Request) -> web.Response:
        """List lightweight asset data without scanning/syncing media folders."""
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        include_trashed = _query_flag(request.query.get("include_trashed"))
        assets = project.assets if include_trashed else [asset for asset in project.assets if not _asset_is_trashed(asset)]
        result = await run_project_io(_asset_payloads, project, assets)

        return web.json_response({
            "project_id": project.project_id,
            "modified_at": project.modified_at,
            "assets": result,
            "folders": _collect_asset_folders(project),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/import")
    async def api_import_asset(request: web.Request) -> web.Response:
        """Import a media file into the project's media directory."""
        request_content_type = getattr(request, "content_type", "")
        if request_content_type == "multipart/form-data":
            try:
                # Upload bytes are not derived from a client project version.
                # Remove this exemption if the multipart body gains a client base
                # version, or the commit stops owning CAS/content preconditions.
                project = await run_project_io(
                    _load_project_from_request, request,
                    repair_missing_frames=False, version_checked=False,
                )
            except FileNotFoundError as e:
                return _json_error(str(e), 404)
            media_dir = project_media_root(project)
            if not media_dir:
                return _json_error("Invalid project media directory", 400)
            started_at = time.monotonic()
            try:
                async with receive_project_upload(
                    request,
                    media_dir,
                    allowed_text_fields={"folder"},
                ) as upload:
                    folder = _normalize_asset_folder(upload.fields.get("folder", ""))
                    committed_project, asset = await run_project_io(
                        _streamed_import_commit,
                        project.project_dir,
                        upload.path,
                        upload.filename,
                        folder,
                    )
                    # The commit reloads its own object; the pre-upload object
                    # would stamp a version older than this successful write.
                    _remember_request_project(request, committed_project)
                    if asset.asset_type == "video":
                        proxy_media.enqueue_after_commit(committed_project.project_dir, [asset.asset_id])
                    if asset.asset_type in {"video", "image", "audio"}:
                        await asyncio.to_thread(
                            _regenerate_thumbnail_if_current,
                            committed_project.project_dir,
                            asset.asset_id,
                            asset.media_probe_signature,
                        )
                    payload = await run_project_io(_asset_payload, committed_project, asset)
                    logger.info(
                        "Streamed asset import completed bytes=%s duration_ms=%s active=%s",
                        upload.size,
                        round((time.monotonic() - started_at) * 1000),
                        active_upload_count(),
                    )
                    return web.json_response(payload, status=201)
            except UploadRequestError as exc:
                logger.info(
                    "Streamed asset import rejected status=%s duration_ms=%s active=%s",
                    exc.status,
                    round((time.monotonic() - started_at) * 1000),
                    active_upload_count(),
                )
                return _json_error(exc.message, exc.status)
            except (ValueError, MediaProbeError) as exc:
                logger.info(
                    "Streamed asset import validation failed error_type=%s duration_ms=%s active=%s",
                    type(exc).__name__,
                    round((time.monotonic() - started_at) * 1000),
                    active_upload_count(),
                )
                return _json_error(str(exc), 400)

        # Multipart only: the server-path JSON body (a file already inside ComfyUI's
        # input folder) was retired in write pipeline 1a; no client sent it.
        return _json_error("Content-Type must be multipart/form-data", 415)

    @routes.post("/sonder-editor/project/{project_id}/assets/from-output")
    async def api_add_outputs_to_gallery(request: web.Request) -> web.Response:
        """Add to Gallery: copy run outputs a View pane shows into the project.

        Body ``{items: [{prompt_id, source, file, position, revision?}], scene_id, title}``.
        An inline text item names ``key`` (its ``text_key``) instead of ``file``, and is
        written as a ``.txt`` (`output_assets.resolve_text`; ``empty_text`` refused).
        Each item is found by its file among the run's outputs (`output_assets.resolve`);
        ``revision``, the bytes the pane showed, refuses a file rewritten since
        (``changed``). The answer has one result per item, ``{position, asset_id?,
        existing?, code?}``.
        New assets are registered in one commit (`_commit_staged_registrations`).
        """
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict) or not isinstance(body.get("items"), list) or not body["items"]:
            return _json_error("items is required", 400)
        if len(body["items"]) > output_media.MAX_ENTRIES_PER_NODE:
            return web.json_response({"error": "Too many outputs in one request.", "code": "too_many"}, status=413)
        try:
            # The body names run outputs, not a project version: like an import, the
            # commit owns its preconditions (it reloads, and checks origin keys).
            project = await run_project_io(
                _load_project_from_request, request,
                repair_missing_frames=False, version_checked=False,
            )
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        media_dir = project_media_root(project)
        if not media_dir:
            return _json_error("Invalid project media directory", 400)
        try:
            plans = await asyncio.to_thread(
                _plan_output_adds, project, body["items"],
                str(body.get("scene_id") or "")[:128], str(body.get("title") or "")[:200])
        except ValueError as e:
            return _json_error(str(e), 400)

        fresh = [plan for plan in plans if plan["state"] == "new"]
        committed = project
        try:
            if fresh:
                async with stage_local_copies([(plan["data"], plan["name"]) if plan["data"] is not None
                                               else (plan["path"], plan["name"], plan["stat"]) for plan in fresh],
                                              media_dir) as staged:
                    registrations = await asyncio.to_thread(_output_registrations, project, fresh, staged)
                    if registrations:
                        committed = await run_project_io(_commit_staged_registrations, project.project_dir,
                                                         registrations)
                        _remember_request_project(request, committed)
        except UploadRequestError as exc:
            return web.json_response({"error": exc.message, "code": "insufficient_storage" if exc.status == 507
                                      else "staging_failed"}, status=exc.status)
        except ProjectVersionConflict:
            # After the files were published: coded, never the middleware's
            # `project_version_conflict`, which the browser's helper resends.
            return web.json_response({"error": "The project changed while the outputs were added. Try again.",
                                      "code": "output_add_conflict"}, status=409)

        results, payloads, new_assets = [], [], []
        for plan in plans:
            result = {"position": plan["position"]}
            registration = plan.get("registration")
            if plan["state"] == "same_as":
                # A repeat of an earlier item of this request: that item's answer.
                twin = results[plan["twin"]]
                if twin.get("asset_id"):
                    result.update(asset_id=twin["asset_id"], existing=True)
                else:
                    result["code"] = twin.get("code") or "not_added"
            elif registration is not None and registration.asset is not None:
                result["asset_id"] = registration.asset.asset_id
                new_assets.append(registration.asset)
            elif registration is not None and registration.existing_id:
                result.update(asset_id=registration.existing_id, existing=True)
            elif plan.get("asset_id"):
                result.update(asset_id=plan["asset_id"], existing=True)
            else:
                result["code"] = plan.get("code") or "not_added"
            results.append(result)
        for asset in new_assets:
            if asset.asset_type == "video":
                proxy_media.enqueue_after_commit(committed.project_dir, [asset.asset_id])
        if new_assets:
            await asyncio.to_thread(_thumbnails_for_new_assets, committed, new_assets)
        for asset in new_assets:
            payloads.append(await run_project_io(_asset_payload, committed, asset))
        return web.json_response({"items": results, "assets": payloads}, status=201 if new_assets else 200)

    @routes.post("/sonder-editor/project/{project_id}/assets/folders")
    async def api_create_asset_folder(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        folder = _normalize_asset_folder(body.get("folder", ""))
        if not folder:
            return _json_error("Folder name required", 400)

        # A folder that already exists is a verified no-op.
        def create_folder(project: TimelineProject) -> tuple[bool, dict]:
            before = _gallery_slice(project, ())
            _ensure_asset_folder(project, folder)
            return (_gallery_slice(project, ()) != before,
                    {"folders": _collect_asset_folders(project)})

        result, refused = await _run_registered_route_write(
            request, "POST /sonder-editor/project/{project_id}/assets/folders", create_folder)
        if refused is not None:
            return refused
        return web.json_response(result[1])

    @routes.put("/sonder-editor/project/{project_id}/assets/folders")
    async def api_rename_asset_folder(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        old_folder = _normalize_asset_folder(body.get("old_folder", ""))
        new_folder = _normalize_asset_folder(body.get("new_folder", ""))
        if not old_folder or not new_folder:
            return _json_error("Both folder and new_folder are required", 400)
        if new_folder.startswith(f"{old_folder}/"):
            return _json_error("Cannot rename a folder into one of its own descendants", 400)

        # Every attempt renames on its own document: a source another writer removed is
        # 404, a target another writer created is the merge refusal. The ids whose folder
        # or Restore folder this attempt changed are the ones its answer carries.
        changed_ids: list[str] = []

        def rename_folder(project: TimelineProject) -> tuple[bool, dict]:
            before = _gallery_slice(project, project.assets)
            placed = {asset.asset_id: (asset.folder, asset.trash_previous_folder)
                      for asset in project.assets}
            try:
                folders, assets_moved = _rename_project_asset_folder(
                    project, old_folder, new_folder)
            except FileExistsError as exc:
                _mutation_error(str(exc), 409, "folder_exists")
            changed_ids[:] = [asset.asset_id for asset in project.assets
                              if placed.get(asset.asset_id)
                              != (asset.folder, asset.trash_previous_folder)]
            return (_gallery_slice(project, project.assets) != before,
                    {"folders": folders, "assets_moved": assets_moved})

        result, refused = await _run_registered_route_write(
            request, "PUT /sonder-editor/project/{project_id}/assets/folders", rename_folder)
        if refused is not None:
            return refused
        project, payload = result
        return web.json_response({
            **payload,
            "assets": _committed_asset_records(project, changed_ids),
        })

    @routes.delete("/sonder-editor/project/{project_id}/assets/folders")
    async def api_delete_asset_folder(request: web.Request) -> web.Response:
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        if not isinstance(body, dict):
            body = {}

        folder = body.get("folder", "")
        force = bool(body.get("force", False))
        try:
            confirmed = _confirmed_asset_ids(body)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        # Every check runs inside the commit, on each attempt's document: a
        # re-application after a save conflict trashes the folder only while it still
        # holds exactly what the user confirmed, and re-checks frozen inputs and, unless
        # forced, usage and favorites on that document. (A forced re-application can
        # trash an asset whose new use the user never saw; trash is restorable.) The
        # usage scan takes the per-project write lock through `hydrate_job`, so all of
        # it runs in a worker.
        def trash_folder(project: TimelineProject) -> tuple[bool, dict]:
            try:
                # The untrashed assets, as the dialog counted them and as
                # `_trash_project_asset_folder` trashes them.
                assets_to_trash = [asset for asset in _find_assets_in_folder(project, folder)
                                   if not _asset_is_trashed(asset)]
            except FileNotFoundError:
                _mutation_error("This folder no longer exists.", 404, "folder_not_found")
            _require_confirmed_set(
                confirmed, assets_to_trash,
                "The folder gained assets since you confirmed, so nothing was moved.")
            usage = _aggregate_asset_usages(project, assets_to_trash)
            if _has_pending_frozen_input_usage(usage):
                raise _AssetDeleteRefused({
                    "error": "One or more assets are frozen by a pending Reference generation",
                    "code": "queued_reference_input",
                    "usages": usage["usages"],
                    "usage_count": usage["usage_count"],
                })
            if not force and assets_to_trash:
                protection = _asset_trash_protection(project, assets_to_trash, usage=usage)
                if protection["protected"]:
                    raise _AssetDeleteRefused(_asset_trash_conflict_payload(
                        project, assets_to_trash,
                        "One or more assets in this folder are used or favorited",
                        protection=protection))
            _folders, trashed_assets = _trash_project_asset_folder(project, folder)
            return True, {
                "trashed_folder": _normalize_asset_folder(folder),
                "trashed_assets": len(trashed_assets),
                "trashed_asset_ids": [asset.asset_id for asset in trashed_assets],
            }

        try:
            _project, payload = await run_project_io(
                _commit_registered_write, request,
                "DELETE /sonder-editor/project/{project_id}/assets/folders", trash_folder)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except _AssetDeleteRefused as exc:
            return web.json_response(exc.body, status=exc.status)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        except ValueError as e:
            return _json_error(str(e), 400)
        except OSError as e:
            return _json_error(str(e), 500)
        return web.json_response(payload)

    @routes.post("/sonder-editor/project/{project_id}/assets/viewport_snapshot")
    async def api_viewport_snapshot_asset(request: web.Request) -> web.Response:
        """Register a browser-captured viewport source-frame snapshot as an image asset."""
        # The validated load: a stale `If-Match` is refused before the body is read.
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        try:
            reader = await request.multipart()
            file_bytes = None
            metadata = {}
            async for field in reader:
                if field.name == "file":
                    file_bytes = await field.read(decode=False)
                elif field.name == "metadata":
                    raw = await field.text()
                    metadata = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return _json_error("Invalid metadata JSON", 400)
        except Exception as e:
            return _json_error(f"Invalid multipart body: {e}", 400)
        if not isinstance(metadata, dict):
            return _json_error("Invalid metadata JSON", 400)

        if not file_bytes:
            return _json_error("file is required", 400)
        if len(file_bytes) > 50 * 1024 * 1024:
            return _json_error("Snapshot file is too large", 413)

        source_path = str(metadata.get("source_path") or "")
        if not source_path:
            return _json_error("metadata.source_path is required", 400)
        if _project_asset_for_source_path(project, source_path) is None:
            return _json_error("source_path is not a project asset", 400)

        source_frame_index = _coerce_nonnegative_int(metadata.get("source_frame_index"), 0)
        timeline_frame_index = _coerce_nonnegative_int(metadata.get("timeline_frame_index"), 0)
        snapshot_long_edge = _coerce_nonnegative_int(metadata.get("snapshot_long_edge"), 0)
        snapshot_source_long_edge = _coerce_nonnegative_int(metadata.get("snapshot_source_long_edge"), 0)

        try:
            from io import BytesIO
            from PIL import Image

            with Image.open(BytesIO(file_bytes)) as img:
                w, h = img.size
                if w <= 0 or h <= 0:
                    return _json_error("Snapshot image has invalid dimensions", 400)
        except Exception as e:
            return _json_error(f"Invalid snapshot image: {e}", 400)

        media_dir = project_media_root(project)
        if not media_dir:
            return _json_error("Invalid project media directory", 400)
        generation_params = {
            **metadata,
            "source_path": source_path,
            "source_frame_index": source_frame_index,
            "timeline_frame_index": timeline_frame_index,
            "extraction_mode": "viewport_snapshot",
            "snapshot_long_edge": snapshot_long_edge,
            "snapshot_source_long_edge": snapshot_source_long_edge,
        }

        def write_snapshot(staged_path: str) -> dict:
            with open(staged_path, "wb") as handle:
                handle.write(file_bytes)
            return {}

        def build_snapshot_asset(_produced: dict) -> Asset:
            return Asset(
                name=f"Viewport Snapshot {timeline_frame_index}",
                asset_type="image",
                path="",
                width=w,
                height=h,
                generation_params=copy.deepcopy(generation_params),
            )

        def check_snapshot_source(current: TimelineProject) -> None:
            if _project_asset_for_source_path(current, source_path) is None:
                _mutation_error("The snapshot's source video is no longer in the project.",
                                409, "source_changed")

        try:
            committed, asset_id, out_path, signature = await run_project_io(
                _commit_derived_image, request,
                "POST /sonder-editor/project/{project_id}/assets/viewport_snapshot",
                project, media_dir, f"snapshot_f{source_frame_index}.png",
                write_snapshot, build_snapshot_asset, check_snapshot_source)
        except ProjectVersionConflict:
            return _derived_image_conflict_response()
        except ProjectBusyError:
            raise  # the middleware's 503; nothing was committed
        except ProjectStorageError:
            # A durable component that cannot be written or re-read during the save.
            # The broad catch below would render the message, which for one raise site
            # is an absolute path; the middleware owns this class.
            raise
        except UploadRequestError as exc:
            return _json_error(exc.message, exc.status)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except Exception as e:
            logger.warning("Failed to register viewport snapshot: %s", e)
            return _json_error(str(e), 500)

        await _write_derived_thumbnail_best_effort(committed, asset_id, out_path, signature)
        return web.json_response(
            await run_project_io(_asset_payload, committed, committed.get_asset(asset_id)), status=201)

    @routes.post("/sonder-editor/project/{project_id}/assets/output-frame")
    async def api_output_frame_asset(request: web.Request) -> web.Response:
        """Add Frame to Guides on a View pane's video (feature break Plan A, Phase 2):
        the browser's PNG of the frame the pane showed, registered as an image in
        `Previews/<scene>` with the run output's provenance plus the frame.

        Multipart: ``file`` (the PNG, already scaled to the guide cap) and ``metadata``
        ``{item: {prompt_id, source, file, revision}, position, frame, media_time,
        scene_id, title}``. The output is checked as Add to Gallery checks it
        (`_check_output_item`); a Sonder save node's video is allowed, since the frame
        is a new image, never a second copy of its file. The frame's ``output_origin``
        carries no origin key: it is not the output, so a later Add to Gallery of the
        video still copies it. Committed by `_commit_derived_image`, as the clip menu's
        snapshot is.
        """
        # The validated load: a stale `If-Match` is refused before the body is read.
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        try:
            reader = await request.multipart()
            file_bytes = None
            metadata = {}
            async for field in reader:
                if field.name == "file":
                    file_bytes = await field.read(decode=False)
                elif field.name == "metadata":
                    metadata = json.loads((await field.text()) or "{}")
        except json.JSONDecodeError:
            return _json_error("Invalid metadata JSON", 400)
        except Exception as e:
            return _json_error(f"Invalid multipart body: {e}", 400)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("item"), dict):
            return _json_error("metadata.item is required", 400)
        if not file_bytes:
            return _json_error("file is required", 400)
        if len(file_bytes) > 50 * 1024 * 1024:
            return _json_error("The frame is too large", 413)
        position = metadata.get("position")
        if isinstance(position, bool) or not isinstance(position, int) \
                or not 1 <= position <= output_media.MAX_ENTRIES_PER_NODE:
            return _json_error(f"position must be 1 to {output_media.MAX_ENTRIES_PER_NODE}", 400)
        # None when the output carries no frame rate: the frame is named by its time.
        frame = None if metadata.get("frame") is None else _coerce_nonnegative_int(metadata.get("frame"), 0)
        try:
            media_time = float(metadata.get("media_time") or 0.0)
        except (TypeError, ValueError):
            media_time = 0.0
        if not math.isfinite(media_time) or media_time < 0:
            media_time = 0.0
        try:
            from io import BytesIO
            from PIL import Image

            with Image.open(BytesIO(file_bytes)) as img:
                width, height = img.size
                if img.format != "PNG" or width <= 0 or height <= 0:
                    return _json_error("The frame must be a PNG image", 415)
        except Exception as e:
            return _json_error(f"Invalid frame image: {e}", 400)

        checked = await asyncio.to_thread(_check_output_item, metadata["item"])
        refusal = _OUTPUT_FRAME_REFUSALS.get(checked["code"])
        if refusal:
            status, text = refusal
            return web.json_response({"error": text, "code": checked["code"]}, status=status)
        resolved = checked["resolved"]
        media_dir = project_media_root(project)
        if not media_dir:
            return _json_error("Invalid project media directory", 400)

        def describe() -> tuple[str, str, dict]:
            scene = output_assets.scene_of(resolved, project, str(metadata.get("scene_id") or "")[:128])
            title = resolved.title or str(metadata.get("title") or "")[:200] or "output"
            stem = output_assets.display_name(title, project, scene, resolved.finished_at, position, "")
            # Not the output itself: no origin key (see the docstring).
            params = output_assets.build_params(resolved, project, scene, "", checked["revision"], "")
            params["output_origin"]["frame"] = {"index": frame, "media_time": round(media_time, 6)}
            tail = f"f{frame}" if frame is not None else f"t{round(media_time * 1000)}ms"
            return f"{stem}_{tail}.png", output_assets.asset_folder(scene), params

        filename, folder, generation_params = await asyncio.to_thread(describe)

        def write_frame(staged_path: str) -> dict:
            with open(staged_path, "wb") as handle:
                handle.write(file_bytes)
            return {}

        def build_frame_asset(_produced: dict) -> Asset:
            asset = Asset(name=filename, asset_type="image", path="", width=width, height=height,
                          generation_params=copy.deepcopy(generation_params))
            asset.folder = _normalize_asset_folder(folder)
            return asset

        try:
            committed, asset_id, out_path, signature = await run_project_io(
                _commit_derived_image, request,
                "POST /sonder-editor/project/{project_id}/assets/output-frame",
                project, media_dir, filename, write_frame, build_frame_asset, lambda _current: None)
        except ProjectVersionConflict:
            return _derived_image_conflict_response()
        except UploadRequestError as exc:
            return _json_error(exc.message, exc.status)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except (ProjectBusyError, ProjectStorageError):
            raise  # the middleware's answers; their messages can name absolute paths
        except Exception:
            logger.warning("Failed to register a View pane frame", exc_info=True)
            return _json_error("The frame could not be saved.", 500)

        await _write_derived_thumbnail_best_effort(committed, asset_id, out_path, signature)
        return web.json_response(
            await run_project_io(_asset_payload, committed, committed.get_asset(asset_id)), status=201)

    @routes.post("/sonder-editor/project/{project_id}/assets/extract_frame")
    async def api_extract_frame(request: web.Request) -> web.Response:
        """Extract a single video frame and save as an image asset."""
        # The validated load: a stale `If-Match` is refused before the body is read.
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)
        frame_index = _coerce_nonnegative_int(body.get("frame_index"), 0)
        target_long_edge = _coerce_nonnegative_int(body.get("target_long_edge"), 0)

        try:
            source_path, abs_path = _extract_frame_source(project, body)
        except ValueError as e:
            return _json_error(str(e), 400)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        source_asset = _project_asset_for_source_path(project, source_path)
        if source_asset is None:
            return _json_error("source_path is not a registered project asset", 400)
        source_asset_id = source_asset.asset_id
        source_rel_path = _normalize_project_relpath(source_path)
        source_signature = await asyncio.to_thread(_media_probe_signature, abs_path)

        media_dir = project_media_root(project)
        if not media_dir:
            return _json_error("Invalid project media directory", 400)

        def decode_frame(staged_path: str) -> dict:
            interpretation = resolve_source_color_interpretation(source_asset, abs_path)
            frame_rgb, extraction_mode = read_original_frame(
                abs_path, frame_index, color_interpretation=interpretation)
            if target_long_edge > 0:
                frame_rgb = resize_frame_to_long_edge(frame_rgb, target_long_edge)
            h, w = frame_rgb.shape[:2]
            write_png(staged_path, frame_rgb)
            return {"width": w, "height": h, "extraction_mode": extraction_mode}

        def build_frame_asset(produced: dict) -> Asset:
            return Asset(
                name=f"Frame {frame_index}",
                asset_type="image",
                path="",
                width=produced["width"],
                height=produced["height"],
                generation_params={
                    "source_path": source_path,
                    "source_frame_index": frame_index,
                    "extraction_mode": produced["extraction_mode"],
                    "target_long_edge": target_long_edge,
                },
            )

        # The frame is the video's as it was decoded: the same asset, still a video at
        # the same path, with the same file.
        def check_frame_source(current: TimelineProject) -> None:
            asset = current.get_asset(source_asset_id)
            unchanged = (
                asset is not None
                and getattr(asset, "asset_type", "") == "video"
                and _normalize_project_relpath(getattr(asset, "path", "") or "") == source_rel_path
            )
            if unchanged:
                try:
                    unchanged = _media_probe_signature(_asset_abspath(current, asset)) == source_signature
                except ValueError:
                    unchanged = False
            if not unchanged:
                _mutation_error("The video changed while its frame was extracted. Try again.",
                                409, "source_changed")

        try:
            committed, asset_id, out_path, signature = await run_project_io(
                _commit_derived_image, request,
                "POST /sonder-editor/project/{project_id}/assets/extract_frame",
                project, media_dir, f"frame_{frame_index}.png",
                decode_frame, build_frame_asset, check_frame_source)
        except ProjectVersionConflict:
            return _derived_image_conflict_response()
        except ProjectBusyError:
            raise  # the middleware's 503; nothing was committed
        except ImportError:
            return _json_error("cv2 (OpenCV) not available", 500)
        except ProjectStorageError:
            # Same shape as the snapshot route: the middleware owns this class.
            raise
        except UploadRequestError as exc:
            return _json_error(exc.message, exc.status)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except Exception as e:
            logger.warning("Failed to extract frame: %s", e)
            return _json_error(str(e), 500)

        await _write_derived_thumbnail_best_effort(committed, asset_id, out_path, signature)
        return web.json_response(
            await run_project_io(_asset_payload, committed, committed.get_asset(asset_id)), status=201)

    @routes.put("/sonder-editor/project/{project_id}/assets/bulk-move")
    async def api_bulk_move_assets(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)
        asset_ids = body.get("asset_ids", [])
        if not isinstance(asset_ids, list):
            return _json_error("asset_ids must be a list", 400)
        folder = _normalize_asset_folder(body.get("folder", ""))

        # The ids resolve on each attempt's document; an asset in Trash there is not
        # given a live folder (`_move_asset_to_folder`).
        def move_assets(project: TimelineProject) -> tuple[bool, dict]:
            assets = _resolve_assets_from_ids(project, asset_ids)
            before = _gallery_slice(project, assets)
            if folder:
                _ensure_asset_folder(project, folder)
            moved = 0
            for asset in assets:
                previous = (asset.folder, asset.trash_previous_folder)
                _move_asset_to_folder(asset, folder)
                moved += int((asset.folder, asset.trash_previous_folder) != previous)
            return _gallery_slice(project, assets) != before, {"updated": moved}

        result, refused = await _run_registered_route_write(
            request, "PUT /sonder-editor/project/{project_id}/assets/bulk-move", move_assets)
        if refused is not None:
            return refused
        project, payload = result
        # The committed records and folder list (write pipeline Phase 5): both galleries
        # fold these in instead of re-reading the asset list.
        return web.json_response({
            **payload,
            "folders": _collect_asset_folders(project),
            "assets": _committed_asset_records(
                project, [str(value or "").strip() for value in asset_ids]),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/bulk-usages")
    async def api_bulk_asset_usages(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        asset_ids = body.get("asset_ids", [])

        # A read that happens to be a POST: no repair save, and no version gate.
        def load_and_aggregate_usages() -> dict:
            project = _load_project_from_request(
                request, repair_missing_frames=False, version_checked=False)
            return _aggregate_asset_usages(
                project, _resolve_assets_from_ids(project, asset_ids))

        try:
            usages = await run_project_io(load_and_aggregate_usages)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ValueError as e:
            return _json_error(str(e), 400)
        return web.json_response(usages)

    @routes.post("/sonder-editor/project/{project_id}/assets/bulk-delete")
    async def api_bulk_delete_assets(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)
        asset_ids = body.get("asset_ids", [])
        if not isinstance(asset_ids, list):
            return _json_error("asset_ids must be a list", 400)
        force = bool(body.get("force", False))

        # Every check runs on each attempt's document: an asset another writer
        # favorited or put to use between attempts refuses a non-forced trash. An asset
        # already in Trash keeps its `trashed_at` and `trash_previous_folder`, as folder
        # delete leaves it. The usage scan takes the per-project write lock through
        # `hydrate_job`, so all of it runs in the worker.
        def trash_assets(project: TimelineProject) -> tuple[bool, dict]:
            assets = _resolve_assets_from_ids(project, asset_ids)
            to_trash = [asset for asset in assets if not _asset_is_trashed(asset)]
            if to_trash:
                usage = _aggregate_asset_usages(project, to_trash)
                if _has_pending_frozen_input_usage(usage):
                    raise _AssetDeleteRefused({
                        "error": "One or more assets are frozen by a pending Reference generation",
                        "code": "queued_reference_input",
                        "usages": usage["usages"],
                        "usage_count": usage["usage_count"],
                    })
                if not force:
                    protection = _asset_trash_protection(project, to_trash, usage=usage)
                    if protection["protected"]:
                        raise _AssetDeleteRefused(_asset_trash_conflict_payload(
                            project, to_trash, "One or more assets are used or favorited",
                            protection=protection))
                _require_asset_media_sources(project, to_trash, operation="Asset bulk trash")
                for asset in to_trash:
                    _trash_project_asset(project, asset)
            return bool(to_trash), {"trashed": [asset.asset_id for asset in assets]}

        result, refused = await _run_registered_route_write(
            request, "POST /sonder-editor/project/{project_id}/assets/bulk-delete", trash_assets)
        if refused is not None:
            return refused
        project, payload = result
        return web.json_response({
            **payload,
            "assets": _committed_asset_records(project, payload["trashed"]),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/restore")
    async def api_restore_asset(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        asset_id = str(body.get("asset_id", "")).strip()
        if not asset_id:
            return _json_error("asset_id is required", 400)

        # An asset no longer in Trash on the attempt's document (another window restored
        # it, perhaps then moved it) is left where it is: re-applying would move it to
        # the root.
        def restore_asset(project: TimelineProject) -> tuple[bool, dict]:
            asset = project.get_asset(asset_id)
            if not asset:
                _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
            if not _asset_is_trashed(asset):
                return False, {"restored": False, "asset_id": asset.asset_id,
                               "folder": _normalize_asset_folder(asset.folder)}
            return True, _restore_project_asset(project, asset)

        result, refused = await _run_registered_route_write(
            request, "POST /sonder-editor/project/{project_id}/assets/restore", restore_asset)
        if refused is not None:
            return refused
        project, payload = result
        return web.json_response({
            **payload,
            "asset": await run_project_io(_asset_payload, project, project.get_asset(asset_id)),
            "assets": _committed_asset_records(project, [asset_id]),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/bulk-restore")
    async def api_bulk_restore_assets(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)
        asset_ids = body.get("asset_ids", [])
        if not isinstance(asset_ids, list):
            return _json_error("asset_ids must be a list", 400)

        # `restored` names only the assets this request restored; one already out of
        # Trash is left where it is and answered in `unchanged` with its current folder.
        def restore_assets(project: TimelineProject) -> tuple[bool, dict]:
            restored, unchanged = [], []
            for asset in _resolve_assets_from_ids(project, asset_ids):
                if _asset_is_trashed(asset):
                    _restore_project_asset(project, asset)
                    restored.append(asset.asset_id)
                else:
                    unchanged.append({"asset_id": asset.asset_id,
                                      "folder": _normalize_asset_folder(asset.folder)})
            return bool(restored), {"restored": restored, "unchanged": unchanged}

        result, refused = await _run_registered_route_write(
            request, "POST /sonder-editor/project/{project_id}/assets/bulk-restore", restore_assets)
        if refused is not None:
            return refused
        project, payload = result
        named = payload["restored"] + [entry["asset_id"] for entry in payload["unchanged"]]
        return web.json_response({
            **payload,
            "assets": _committed_asset_records(project, named),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/permanent")
    async def api_permanent_delete_asset(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)

        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)
        asset_id = str(body.get("asset_id", "")).strip()
        if not asset_id:
            return _json_error("asset_id is required", 400)
        force = bool(body.get("force", False))
        try:
            confirmed_usage_keys = _confirmed_usage_keys(body)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        def permanent_delete(project: TimelineProject, staged) -> tuple[bool, dict]:
            asset = project.get_asset(asset_id)
            if not asset:
                _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
            _require_still_in_trash([asset])

            usage = _find_asset_usages(project, asset)
            if _has_pending_frozen_input_usage(usage):
                raise _AssetDeleteRefused({
                    "error": "Asset is frozen by a pending Reference generation",
                    "code": "queued_reference_input",
                    "usages": usage["usages"],
                    "usage_count": usage["usage_count"],
                })
            _require_confirmed_usages(usage, confirmed_usage_keys)
            if usage["usage_count"] > 0 and not force:
                raise _AssetDeleteRefused({
                    "error": "Asset is in use",
                    "usages": usage["usages"],
                    "usage_count": usage["usage_count"],
                })

            reference_cleanup = _remove_reference_members_for_assets(project, {asset.asset_id})
            staged.stage(project, asset)
            _delete_asset_cache_files(project, asset)
            project.remove_asset(asset.asset_id)
            payload = {
                "deleted": True,
                "asset_id": asset.asset_id,
                "usages_orphaned": usage["usage_count"],
                **reference_cleanup,
            }
            return True, payload

        try:
            _project, payload = await run_project_io(
                _apply_asset_delete_gesture, request,
                "POST /sonder-editor/project/{project_id}/assets/permanent", permanent_delete)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except _AssetDeleteRefused as exc:
            return web.json_response(exc.body, status=exc.status)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        except ValueError as e:
            return _json_error(str(e), 400)
        except OSError as e:
            return _json_error(str(e), 500)
        return web.json_response(payload)

    @routes.post("/sonder-editor/project/{project_id}/assets/bulk-permanent-delete")
    async def api_bulk_permanent_delete_assets(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)

        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)
        asset_ids = body.get("asset_ids", [])
        force = bool(body.get("force", False))
        try:
            confirmed_usage_keys = _confirmed_usage_keys(body)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        def bulk_permanent_delete(project: TimelineProject, staged) -> tuple[bool, dict]:
            assets = _resolve_assets_from_ids(project, asset_ids)
            _require_still_in_trash(assets)
            usage = _aggregate_asset_usages(project, assets)
            if _has_pending_frozen_input_usage(usage):
                raise _AssetDeleteRefused({
                    "error": "One or more assets are frozen by a pending Reference generation",
                    "code": "queued_reference_input",
                    "usages": usage["usages"],
                    "usage_count": usage["usage_count"],
                })
            _require_confirmed_usages(usage, confirmed_usage_keys)
            if usage["usage_count"] > 0 and not force:
                raise _AssetDeleteRefused({
                    "error": "One or more assets are still in use",
                    "usages": usage["usages"],
                    "usage_count": usage["usage_count"],
                })

            _require_asset_media_sources(project, assets, operation="Asset bulk delete")
            reference_cleanup = _remove_reference_members_for_assets(
                project,
                {asset.asset_id for asset in assets},
            )
            deleted_ids = []
            for asset in assets:
                staged.stage(project, asset)
                _delete_asset_cache_files(project, asset)
                project.remove_asset(asset.asset_id)
                deleted_ids.append(asset.asset_id)
            return True, {
                "deleted": deleted_ids,
                "usages_orphaned": usage["usage_count"],
                **reference_cleanup,
            }

        try:
            _project, payload = await run_project_io(
                _apply_asset_delete_gesture, request,
                "POST /sonder-editor/project/{project_id}/assets/bulk-permanent-delete", bulk_permanent_delete)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except _AssetDeleteRefused as exc:
            return web.json_response(exc.body, status=exc.status)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        except ValueError as e:
            return _json_error(str(e), 400)
        except OSError as e:
            return _json_error(str(e), 500)
        return web.json_response(payload)

    @routes.post("/sonder-editor/project/{project_id}/assets/empty-trash")
    async def api_empty_asset_trash(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            confirmed = _confirmed_asset_ids(body)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        # One worker owns the whole gesture: `_aggregate_asset_usages` reaches
        # `hydrate_job`, which takes the per-project write lock, and the media moves
        # are filesystem work. Neither belongs on the event loop.
        def empty_trash(project: TimelineProject, staged) -> tuple[bool, dict]:
            trashed_assets = list(_project_trashed_assets(project))
            # Every attempt, so a re-application after a save conflict deletes only
            # while Trash still holds exactly what the user confirmed.
            _require_confirmed_set(
                confirmed, trashed_assets,
                "Trash gained assets since you confirmed it, so nothing was deleted.")
            if not trashed_assets:
                return False, {"deleted": [], "emptied": 0}
            queued_usage = _aggregate_asset_usages(project, trashed_assets)
            if _has_pending_frozen_input_usage(queued_usage):
                raise _AssetDeleteRefused({
                    "error": "Trash contains an asset frozen by a pending Reference generation",
                    "code": "queued_reference_input",
                    "usages": queued_usage["usages"],
                    "usage_count": queued_usage["usage_count"],
                })
            _require_asset_media_sources(project, trashed_assets, operation="Asset empty trash")
            reference_cleanup = _remove_reference_members_for_assets(
                project,
                {asset.asset_id for asset in trashed_assets},
            )
            deleted_ids = []
            for asset in trashed_assets:
                # Same order the delete path used, so the shared-source guard sees
                # exactly the assets it saw before: stage, drop regenerable caches,
                # then remove the record.
                staged.stage(project, asset)
                _delete_asset_cache_files(project, asset)
                project.remove_asset(asset.asset_id)
                deleted_ids.append(asset.asset_id)
            return True, {
                "deleted": deleted_ids,
                "emptied": len(deleted_ids),
                **reference_cleanup,
            }

        try:
            _project, payload = await run_project_io(
                _apply_asset_delete_gesture, request,
                "POST /sonder-editor/project/{project_id}/assets/empty-trash", empty_trash)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except _AssetDeleteRefused as exc:
            return web.json_response(exc.body, status=exc.status)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        except ValueError as e:
            return _json_error(str(e), 400)
        except OSError as e:
            return _json_error(str(e), 500)
        return web.json_response(payload)

    @routes.put("/sonder-editor/project/{project_id}/assets/{asset_id}")
    async def api_update_asset(request: web.Request) -> web.Response:
        """Update asset properties (e.g. name)."""
        asset_id = request.match_info["asset_id"]
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        def update_asset(project: TimelineProject) -> tuple[bool, None]:
            asset = project.get_asset(asset_id)
            if not asset:
                _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
            before = _gallery_slice(project, [asset])
            if "name" in body:
                asset.name = str(body["name"]).strip() or asset.name
            if "folder" in body:
                folder = _normalize_asset_folder(body["folder"])
                _move_asset_to_folder(asset, folder)
                _ensure_asset_folder(project, folder)
            if "favorite" in body:
                asset.favorite = bool(body["favorite"])
            return _gallery_slice(project, [asset]) != before, None

        result, refused = await _run_registered_route_write(
            request, "PUT /sonder-editor/project/{project_id}/assets/{asset_id}", update_asset)
        if refused is not None:
            return refused
        project = result[0]
        return web.json_response(
            await run_project_io(_asset_payload, project, project.get_asset(asset_id)))

    # Each read is a whole ffmpeg decode, which a page that has gone does not stop.
    frame_reads = asyncio.Semaphore(2)

    @routes.get("/sonder-editor/project/{project_id}/assets/{asset_id}/frame")
    async def api_get_original_frame(request: web.Request) -> web.Response:
        """Native frame `?index=` of a video's original as a PNG at full size.

        For Save Frame and Copy Frame when the browser cannot read the original.
        Writes nothing, the load's repair included."""
        index = request.query.get("index", "")
        if not re.fullmatch(r"[0-9]{1,9}", index):
            return _json_error("index must be a frame number", 400)
        try:
            project = await run_project_io(_load_project_from_request, request, repair_missing_frames=False)
            source_path, abs_path = _extract_frame_source(project, {"asset_id": request.match_info["asset_id"]})
        except ValueError as e:
            return _json_error(str(e), 400)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        asset = project.get_asset(request.match_info["asset_id"].strip())

        def read() -> bytes:
            frame_rgb, _mode = read_original_frame(
                abs_path, int(index), color_interpretation=resolve_source_color_interpretation(asset, abs_path))
            return encode_png(frame_rgb)

        try:
            async with frame_reads:
                # aiohttp runs a handler on after its page has gone or given up (a newer
                # copy): one still waiting here must not keep the next from its turn.
                if request.transport is None or request.transport.is_closing():
                    return web.Response(status=499)
                body = await asyncio.to_thread(read)
        except FrameReadError as e:
            return _json_error(str(e), 500)
        except Exception as e:
            logger.warning("Failed to read frame %s of %s: %s", index, source_path, e)
            return _json_error("The frame could not be read", 500)
        return web.Response(body=body, content_type="image/png", headers={"Cache-Control": "no-store"})

    @routes.get("/sonder-editor/project/{project_id}/assets/{asset_id}/workflow")
    async def api_get_asset_workflow(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        asset_id = request.match_info["asset_id"]
        asset = project.get_asset(asset_id)
        if not asset:
            return _json_error(f"Asset not found: {asset_id}", 404)

        # ffprobe/ffmpeg never run on the event loop (durable rule). The
        # project is already loaded and only the asset's path is read, so no
        # project lock is needed for the probe.
        workflow = await asyncio.to_thread(_extract_embedded_workflow, project, asset)
        if workflow is None:
            return web.json_response({"reason": "unavailable"}, status=404)
        return web.json_response({"workflow": workflow, "source": "embedded"})

    @routes.get("/sonder-editor/project/{project_id}/assets/{asset_id}/usages")
    async def api_get_asset_usages(request: web.Request) -> web.Response:
        asset_id = request.match_info["asset_id"]

        # `_find_asset_usages` reaches `hydrate_job`, which takes the per-project
        # write lock a migrating save can hold for seconds. One worker owns the load
        # and the usage scan together.
        def load_and_find_usages() -> dict:
            project = _load_project_from_request(request)
            asset = project.get_asset(asset_id)
            if not asset:
                _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
            return _find_asset_usages(project, asset)

        try:
            usages = await run_project_io(load_and_find_usages)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        return web.json_response(usages)

    @routes.delete("/sonder-editor/project/{project_id}/assets/{asset_id}")
    async def api_delete_asset(request: web.Request) -> web.Response:
        asset_id = request.match_info["asset_id"]
        body = {}
        try:
            parsed_body = await request.json()
            if isinstance(parsed_body, dict):
                body = parsed_body
        except Exception:
            pass
        force = bool(body.get("force", False))

        # Every check runs on each attempt's document, in the worker: `_find_asset_usages`
        # reaches `hydrate_job`, which takes the per-project write lock. An asset already
        # in Trash is answered with its current `trashed_at` and `trash_previous_folder`
        # and not re-trashed, which would restart its retention.
        def trash_asset(project: TimelineProject) -> tuple[bool, dict]:
            asset = project.get_asset(asset_id)
            if not asset:
                _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
            if _asset_is_trashed(asset):
                return False, {
                    "trashed": True,
                    "asset_id": asset.asset_id,
                    "trashed_at": asset.trashed_at,
                    "trash_previous_folder": asset.trash_previous_folder,
                }
            usage = _find_asset_usages(project, asset)
            if _has_pending_frozen_input_usage(usage):
                raise _AssetDeleteRefused({
                    "error": "Asset is frozen by a pending Reference generation",
                    "code": "queued_reference_input",
                    "usages": usage["usages"],
                    "usage_count": usage["usage_count"],
                })
            if not force:
                protection = _asset_trash_protection(project, [asset])
                if protection["protected"]:
                    raise _AssetDeleteRefused(_asset_trash_conflict_payload(
                        project, [asset], "Asset is used or favorited", protection=protection))
            return True, _trash_project_asset(project, asset)

        result, refused = await _run_registered_route_write(
            request, "DELETE /sonder-editor/project/{project_id}/assets/{asset_id}", trash_asset)
        if refused is not None:
            return refused
        project, payload = result
        return web.json_response({
            **payload,
            "assets": _committed_asset_records(project, [asset_id]),
        })

    @routes.post("/sonder-editor/project/{project_id}/assets/{asset_id}/replace")
    async def api_replace_asset(request: web.Request) -> web.Response:
        request_content_type = getattr(request, "content_type", "")
        if request_content_type == "multipart/form-data":
            asset_id = request.match_info["asset_id"]

            # One worker: the load, and the usage scan that reaches `hydrate_job`'s
            # per-project write lock. Scanning on the loop stalls it for as long as a
            # migrating save holds that lock.
            def load_and_check_frozen_usage():
                # Upload bytes are not derived from a client project version.
                # Remove this exemption if the multipart body gains a client base
                # version, or the commit stops owning CAS/content preconditions.
                initial_project = _load_project_from_request(
                    request, repair_missing_frames=False, version_checked=False)
                initial_asset = initial_project.get_asset(asset_id)
                if not initial_asset:
                    _mutation_error(f"Asset not found: {asset_id}", 404, "asset_not_found")
                frozen = _has_pending_frozen_input_usage(
                    _find_asset_usages(initial_project, initial_asset))
                return initial_project, initial_asset, frozen

            try:
                initial_project, initial_asset, frozen_usage = await run_project_io(
                    load_and_check_frozen_usage)
            except FileNotFoundError as e:
                return _json_error(str(e), 404)
            except ProjectMutationRequestError as e:
                return _mutation_json_error(e)
            if frozen_usage:
                return _json_error(
                    "Asset is frozen by a pending Reference generation", 409)
            try:
                initial_abs_path = await asyncio.to_thread(
                    _require_asset_media_source,
                    initial_project,
                    initial_asset,
                    operation="Asset replace",
                )
                initial_signature = await asyncio.to_thread(_media_probe_signature, initial_abs_path)
            except (FileNotFoundError, ValueError) as exc:
                return _json_error(str(exc), 400)
            started_at = time.monotonic()
            try:
                async with receive_project_upload(
                    request,
                    os.path.dirname(initial_abs_path),
                    allowed_text_fields=set(),
                ) as upload:
                    committed_project, committed_asset = await run_project_io(
                        _streamed_replace_commit,
                        initial_project.project_dir,
                        asset_id,
                        initial_asset.asset_type,
                        initial_asset.path,
                        initial_signature,
                        upload.path,
                        upload.filename,
                    )
                    # The commit reloads its own object; the pre-upload object
                    # would stamp a version older than this successful write.
                    _remember_request_project(request, committed_project)
                    await asyncio.to_thread(
                        _delete_asset_cache_files_locked,
                        committed_project,
                        committed_asset,
                    )
                    if committed_asset.asset_type == "video":
                        proxy_media.enqueue_after_commit(
                            committed_project.project_dir, [committed_asset.asset_id])
                    await asyncio.to_thread(
                        _regenerate_thumbnail_if_current,
                        committed_project.project_dir,
                        committed_asset.asset_id,
                        committed_asset.media_probe_signature,
                    )
                    payload = await run_project_io(
                        lambda: {
                            "asset": _asset_payload(committed_project, committed_asset),
                            "usage": _find_asset_usages(committed_project, committed_asset),
                        }
                    )
                    logger.info(
                        "Streamed asset replacement completed bytes=%s duration_ms=%s active=%s",
                        upload.size,
                        round((time.monotonic() - started_at) * 1000),
                        active_upload_count(),
                    )
                    return web.json_response(payload)
            except UploadRequestError as exc:
                logger.info(
                    "Streamed asset replacement rejected status=%s duration_ms=%s active=%s",
                    exc.status,
                    round((time.monotonic() - started_at) * 1000),
                    active_upload_count(),
                )
                return _json_error(exc.message, exc.status)
            except _StreamedAssetChanged as exc:
                logger.info(
                    "Streamed asset replacement conflicted duration_ms=%s active=%s",
                    round((time.monotonic() - started_at) * 1000),
                    active_upload_count(),
                )
                return _json_error(str(exc), 409)
            except (ValueError, MediaProbeError) as exc:
                logger.info(
                    "Streamed asset replacement validation failed error_type=%s duration_ms=%s active=%s",
                    type(exc).__name__,
                    round((time.monotonic() - started_at) * 1000),
                    active_upload_count(),
                )
                return _json_error(str(exc), 400)

        # Multipart only: the server-path JSON body (a file already inside ComfyUI's
        # input folder) was retired in write pipeline 1a; no client sent it.
        return _json_error("Content-Type must be multipart/form-data", 415)

    # -----------------------------------------------------------------------
    # Proxy media
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/project/{project_id}/proxy/{asset_id}/{rev:[0-9a-f]{16}}.mp4")
    async def api_get_proxy_file(request: web.Request) -> web.StreamResponse:
        try:
            asset_id = _safe_route_token(request.match_info["asset_id"], "asset id")
        except ValueError:
            return _proxy_error("Invalid asset id", "invalid_asset_id")
        try:
            project_dir = await run_project_io(_project_dir_without_model, request, remember_project=False)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        path = await asyncio.to_thread(proxy_media.proxy_file_path, project_dir, asset_id,
                                       request.match_info["rev"])
        if not path:
            return _proxy_error("This proxy is not the current one", "proxy_not_current", 404)
        return web.FileResponse(path, headers=dict(_PROXY_FILE_HEADERS))

    @routes.get("/sonder-editor/project/{project_id}/proxies")
    async def api_get_proxies(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_proxy_load, request)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        return web.json_response(await run_project_io(_proxy_overview, project))

    @routes.post("/sonder-editor/project/{project_id}/proxies/build")
    async def api_build_proxies(request: web.Request) -> web.Response:
        try:
            body = await _proxy_json_body(request)
            ids = _proxy_asset_ids(body.get("asset_ids"))
            mode = body.get("mode", "queue")
            if mode not in ("queue", "now"):
                _mutation_error("mode must be queue or now", 400, "invalid_mode")
            rebuild = body.get("rebuild", False)
            if not isinstance(rebuild, bool):
                _mutation_error("rebuild must be a boolean", 400, "invalid_rebuild")
            project = await run_project_io(_proxy_load, request)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        videos = {asset.asset_id for asset in project.assets if asset.asset_type == "video"}
        if any(asset_id not in videos for asset_id in ids):
            return _proxy_error("Only video assets of this project can have proxies", "not_a_video_asset")
        worker = proxy_media.worker()
        reason = proxy_media.REASON_NOW if mode == "now" else proxy_media.REASON_USER
        queued = worker.enqueue(project.project_dir, ids, reason=reason, rebuild=rebuild, force=True)
        return web.json_response({"queued": queued, "queue": _proxy_queue_after(worker, project.project_dir)})

    @routes.post("/sonder-editor/project/{project_id}/proxies/regenerate")
    async def api_regenerate_proxies(request: web.Request) -> web.Response:
        try:
            body = await _proxy_json_body(request)
            categories = _proxy_categories(body.get("categories"))
            project = await run_project_io(_proxy_load, request)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        overview = await run_project_io(_proxy_overview, project)
        # Rebuild what exists and create only what an asset needs: never a proxy for
        # every decodable asset. An undecided asset is decided first, without force.
        ids = [
            asset_id for asset_id, item in overview["items"].items()
            if item["category"] in categories and (
                item.get("state") == proxy_media.STATE_READY
                or proxy_media.wants_proxy(item.get("decision", ""))
                or item.get("decision") == proxy_media.DECISION_PENDING)
        ]
        worker = proxy_media.worker()
        queued = worker.enqueue(project.project_dir, ids, reason=proxy_media.REASON_USER, rebuild=True) if ids else 0
        # The ids let the page say what became of each one when its progress ends.
        return web.json_response({"queued": queued, "asset_ids": ids,
                                  "queue": _proxy_queue_after(worker, project.project_dir)})

    @routes.post("/sonder-editor/project/{project_id}/proxies/delete")
    async def api_delete_proxies(request: web.Request) -> web.Response:
        try:
            body = await _proxy_json_body(request)
            if ("categories" in body) == ("asset_ids" in body):
                _mutation_error("Give either categories or asset_ids", 400, "invalid_selection")
            categories = _proxy_categories(body["categories"]) if "categories" in body else None
            ids = _proxy_asset_ids(body["asset_ids"]) if "asset_ids" in body else []
            project = await run_project_io(_proxy_load, request)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        if categories is not None:
            overview = await run_project_io(_proxy_overview, project)
            # An unchecked category protects its assets; proxies of trashed assets always go.
            ids = [
                asset_id for asset_id, item in overview["items"].items()
                if item["category"] in categories or item["category"] == "trashed"
            ]
        else:
            known = {asset.asset_id for asset in project.assets}
            ids = [asset_id for asset_id in ids if asset_id in known]
        removed = await asyncio.to_thread(proxy_media.worker().delete_proxies, project.project_dir, ids)
        return web.json_response({"removed": removed})

    @routes.post("/sonder-editor/project/{project_id}/proxies/cancel")
    async def api_cancel_proxies(request: web.Request) -> web.Response:
        try:
            project_dir = await run_project_io(_project_dir_without_model, request, remember_project=False)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        worker = proxy_media.worker()
        cancelled = await asyncio.to_thread(worker.cancel, project_dir, user_only=True)
        return web.json_response({"cancelled": cancelled, "queue": _proxy_queue_after(worker, project_dir)})

    @routes.post("/sonder-editor/project/{project_id}/proxies/demand")
    async def api_proxy_demand(request: web.Request) -> web.Response:
        try:
            body = await _proxy_json_body(request)
            ids = _proxy_asset_ids(body.get("asset_ids"))
            project_dir = await run_project_io(_project_dir_without_model, request, remember_project=False)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        await asyncio.to_thread(proxy_media.worker().note_demand, project_dir, ids[:500])
        return web.json_response({"ok": True})

    @routes.post("/sonder-editor/project/{project_id}/proxies/runtime-undecodable")
    async def api_proxy_runtime_undecodable(request: web.Request) -> web.Response:
        try:
            body = await _proxy_json_body(request)
            ids = _proxy_asset_ids([body.get("asset_id")])
            variant = body.get("variant", "original")
            if variant not in ("original", "proxy"):
                _mutation_error("variant must be original or proxy", 400, "invalid_variant")
            rev = body.get("rev", "")
            if not isinstance(rev, str) or (variant == "proxy" and not re.fullmatch(r"[0-9a-f]{16}", rev)):
                _mutation_error("rev must be a proxy rev", 400, "invalid_rev")
            project_dir = await run_project_io(_project_dir_without_model, request, remember_project=False)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        accepted = await asyncio.to_thread(proxy_media.worker().mark_runtime_undecodable,
                                           project_dir, ids[0], variant=variant, rev=rev)
        return web.json_response({"accepted": bool(accepted)})

    @routes.post("/sonder-editor/project/{project_id}/proxies/reconcile")
    async def api_reconcile_proxies(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_proxy_load, request)
        except FileNotFoundError:
            return _proxy_error("Project not found", "project_not_found", 404)
        def reconcile():
            videos = [
                (asset.asset_id, _asset_abspath(project, asset))
                for asset in project.assets
                if asset.asset_type == "video" and not _asset_is_trashed(asset)
            ]
            known = [asset.asset_id for asset in project.assets]
            return proxy_media.worker().reconcile(project.project_dir, videos, known)

        return web.json_response(await asyncio.to_thread(reconcile))

    @routes.get("/sonder-editor/project/{project_id}/thumbnail/{asset_id}")
    async def api_get_thumbnail(request: web.Request) -> web.Response:
        """Serve a thumbnail image for an asset."""
        try:
            asset_id = _safe_route_token(request.match_info["asset_id"], "asset id")
            fast_response = _fast_cached_asset_response(request, "thumbnails", f"{asset_id}.png")
        except ValueError as e:
            return _json_error(str(e), 400)
        if fast_response is not None:
            return fast_response

        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        asset = project.get_asset(asset_id)
        if not asset:
            return _json_error(f"Asset not found: {asset_id}", 404)

        thumb_path = _asset_thumbnail_path(project, asset)
        if not thumb_path:
            return _json_error("Thumbnail unavailable for missing asset", 404)
        if os.path.isfile(thumb_path):
            return _cached_asset_file_response(thumb_path)

        source_path = _asset_abspath(project, asset)
        if not source_path or not os.path.isfile(source_path):
            return _json_error("Thumbnail unavailable for missing asset", 404)
        # Cache-miss generation calls ffmpeg synchronously; run off the event
        # loop so heartbeats and the sweeper keep firing.
        expected_signature = await asyncio.to_thread(_media_probe_signature, source_path)
        await asyncio.to_thread(
            _regenerate_thumbnail_if_current,
            project.project_dir,
            asset.asset_id,
            expected_signature,
        )
        if not os.path.isfile(thumb_path):
            return _json_error("Failed to generate thumbnail", 500)

        return _cached_asset_file_response(thumb_path)

    @routes.get("/sonder-editor/project/{project_id}/thumbnail_strip/{asset_id}")
    async def api_get_thumbnail_strip(request: web.Request) -> web.Response:
        """Serve a filmstrip thumbnail for a video asset (tiled frames)."""
        try:
            asset_id = _safe_route_token(request.match_info["asset_id"], "asset id")
            if request.query.get("info"):
                fast_response = _fast_cached_asset_response(
                    request,
                    "thumbnails",
                    f"{asset_id}_strip.jpg.json",
                    content_type="application/json",
                )
            else:
                fast_response = _fast_cached_asset_response(request, "thumbnails", f"{asset_id}_strip.jpg")
        except ValueError as e:
            return _json_error(str(e), 400)
        if fast_response is not None:
            return fast_response

        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        asset = project.get_asset(asset_id)
        if not asset or asset.asset_type != "video":
            return _json_error(f"Video asset not found: {asset_id}", 404)

        cache_key = _asset_cache_key(project, asset)
        if not cache_key:
            return _json_error("Thumbnail strip unavailable for missing asset", 404)
        strip_path = _asset_cache_file(project, asset, "thumbnails", f"{cache_key}_strip.jpg")
        info_path = _asset_cache_file(project, asset, "thumbnails", f"{cache_key}_strip.jpg.json")
        if not strip_path or not info_path:
            return _json_error("Thumbnail strip unavailable for missing asset", 404)

        # Generate if not cached. ffmpeg call must stay off the event loop.
        if not os.path.isfile(strip_path):
            ok = await asyncio.to_thread(_generate_strip_if_current, project.project_dir, asset.asset_id)
            if not ok:
                return _json_error("Failed to generate thumbnail strip", 500)

        # Return info JSON or image
        if request.query.get("info"):
            if os.path.isfile(info_path):
                return _cached_asset_file_response(info_path, content_type="application/json")
            return _json_error("Strip info not found", 404)

        return _cached_asset_file_response(strip_path)

    @routes.get("/sonder-editor/project/{project_id}/waveform/{asset_id}")
    async def api_get_waveform(request: web.Request) -> web.Response:
        """Serve waveform peaks data for an audio asset or a video asset with audio."""
        try:
            asset_id = _safe_route_token(request.match_info["asset_id"], "asset id")
            fast_response = _fast_cached_asset_response(
                request,
                "waveforms",
                f"{asset_id}.json",
                content_type="application/json",
            )
        except ValueError as e:
            return _json_error(str(e), 400)
        if fast_response is not None:
            return fast_response

        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        asset = project.get_asset(asset_id)
        if not asset or asset.asset_type not in {"audio", "video"}:
            return _json_error(f"Audio-capable asset not found: {asset_id}", 404)
        if asset.asset_type == "video" and not asset.has_audio:
            return _json_error("Waveform unavailable for video without audio", 404)

        cache_key = _asset_cache_key(project, asset)
        if not cache_key:
            return _json_error("Waveform unavailable for missing asset", 404)
        waveform_path = _asset_cache_file(project, asset, "waveforms", f"{cache_key}.json")
        if not waveform_path:
            return _json_error("Waveform unavailable for missing asset", 404)

        # Generate if not cached. ffmpeg calls must stay off the event loop.
        if not os.path.isfile(waveform_path):
            ok = await asyncio.to_thread(_generate_waveform_if_current, project.project_dir, asset.asset_id)
            if not ok:
                return _json_error("Failed to generate waveform data", 500)

        return _cached_asset_file_response(waveform_path, content_type="application/json")

    # -----------------------------------------------------------------------
    # Scene CRUD
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/project/{project_id}/scenes")
    async def api_list_scenes(request: web.Request) -> web.Response:
        try:
            # Off-loop load (mutation-integrity F5, parity with api_list_assets):
            # the loader can run the repair save whose atomic_replace retry
            # blocks up to ~375 ms — never on the aiohttp event loop.
            def load_and_serialize_scenes() -> str:
                project = _load_project_from_request(request)
                return json.dumps({
                    "scenes": [scene.to_dict() for scene in project.scenes_ordered()]
                }, ensure_ascii=False)

            body = await run_project_io(load_and_serialize_scenes)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        return web.Response(text=body, content_type="application/json")

    @routes.post("/sonder-editor/project/{project_id}/scenes")
    async def api_create_scene(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        name = body.get("name", "Untitled Scene")
        prompt = body.get("prompt", "")
        try:
            duration = _authored_scene_duration(body.get("duration_frames", 200))
            _require_scene_duration_within_cap(
                Scene(name=name, duration_frames=duration, prompt=prompt), 0)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        # Built on each attempt, so a re-application mints a fresh scene id and takes its
        # order from the document it commits to. Its lanes get their ids before the
        # payload is built, as the save would give them.
        def create_scene(project: TimelineProject) -> tuple[bool, dict]:
            scene = Scene(name=name, duration_frames=duration, prompt=prompt)
            project.add_scene(scene)
            scene.identify_new_lanes()
            return True, scene.to_dict()

        result, refused = await _run_registered_route_write(
            request, "POST /sonder-editor/project/{project_id}/scenes", create_scene)
        if refused is not None:
            return refused
        return web.json_response(result[1], status=201)

    @routes.post("/sonder-editor/project/{project_id}/scenes/{scene_id}/duplicate")
    async def api_duplicate_scene(request: web.Request) -> web.Response:
        scene_id = request.match_info["scene_id"]

        # Everything here is re-derived from the document each attempt, deliberately:
        # a CAS retry re-mints the ids and re-resolves the unique copy name against
        # whatever landed meanwhile, so a concurrent duplicate cannot produce two
        # scenes with the same name. The first attempt's scene is never saved, so a
        # retry cannot append twice.
        def duplicate_scene(project: TimelineProject) -> tuple[bool, dict]:
            source_scene = project.get_scene(scene_id)
            if not source_scene:
                _mutation_error(f"Scene not found: {scene_id}", 404, "scene_not_found")

            payload = source_scene.to_dict()
            payload.pop("scene_id", None)
            # The copy's clip, audio and link-group ids are minted HERE, into the
            # payload, rather than left for `Scene.from_dict` to default. Two
            # things need the new ids before the scene is built: the link groups,
            # whose clip/audio refs are remapped below (left unmapped, the
            # normalizer drops every one of them), and the unknown-field overlay,
            # which matches the copy's `_raw_data` to its canonical records by id
            # (an id-less raw record matches nothing, so the first save of the
            # copy would drop fields a newer version wrote). Ids are unique
            # project-wide, because `project_commit.snapshot_item_ids` keeps
            # clip, track and group ids as project-wide sets. Guide and
            # prompt-section ids are copied unchanged, so refs to them need no
            # remap. Limit: an unknown future field that names a clip is copied
            # verbatim and cannot be remapped.
            taken_ids = set()
            for scene in project.scenes:
                taken_ids.update(str(clip.clip_id) for clip in scene.clips)
                taken_ids.update(str(track.track_id) for track in scene.audio_tracks)
                taken_ids.update(
                    str(group.get("group_id") or "")
                    for group in getattr(scene, "linked_item_groups", []) or []
                    if isinstance(group, dict))

            def mint_copy_id() -> str:
                while True:
                    candidate = uuid.uuid4().hex[:8]
                    if candidate not in taken_ids:
                        taken_ids.add(candidate)
                        return candidate

            link_item_id_map = {"clip": {}, "audio": {}}
            for field_name, id_key, item_type in (
                ("clips", "clip_id", "clip"),
                ("audio_tracks", "track_id", "audio"),
            ):
                for item_payload in payload.get(field_name, []) or []:
                    if not isinstance(item_payload, dict):
                        continue
                    previous_id = str(item_payload.get(id_key) or "")
                    next_id = mint_copy_id()
                    item_payload[id_key] = next_id
                    if previous_id:
                        link_item_id_map[item_type][previous_id] = next_id
            for group_payload in payload.get("linked_item_groups", []) or []:
                if not isinstance(group_payload, dict):
                    continue
                group_payload["group_id"] = mint_copy_id()
                for item in group_payload.get("items", []) or []:
                    if not isinstance(item, dict):
                        continue
                    id_map = link_item_id_map.get(str(item.get("type") or ""))
                    item_id = str(item.get("id") or "")
                    if id_map is not None and item_id in id_map:
                        item["id"] = id_map[item_id]
            reference_item_id_map = {}
            for item_payload in payload.get("reference_items", []) or []:
                if isinstance(item_payload, dict):
                    previous_id = str(item_payload.get("reference_item_id") or "")
                    next_id = uuid.uuid4().hex
                    item_payload["reference_item_id"] = next_id
                    if previous_id:
                        reference_item_id_map[previous_id] = next_id

            def remap_reference_attachment_sources(attachments):
                for attachment in attachments or []:
                    if not isinstance(attachment, dict):
                        continue
                    source = attachment.get("source")
                    if not isinstance(source, dict):
                        continue
                    source_id = str(source.get("reference_item_id") or "")
                    if source_id in reference_item_id_map:
                        source["reference_item_id"] = reference_item_id_map[source_id]
                    if isinstance(source.get("reference_item_ids"), list):
                        source["reference_item_ids"] = [
                            reference_item_id_map.get(str(value), str(value))
                            for value in source["reference_item_ids"]
                        ]

            remap_reference_attachment_sources(payload.get("global_attachments"))
            for section_payload in payload.get("prompt_sections", []) or []:
                if isinstance(section_payload, dict):
                    remap_reference_attachment_sources(section_payload.get("attachments"))

            existing_names = {scene.name for scene in project.scenes}
            copy_base = f"{source_scene.name} (copy)"
            copy_name = copy_base
            suffix = 2
            while copy_name in existing_names:
                copy_name = f"{copy_base} {suffix}"
                suffix += 1
            payload["name"] = copy_name
            payload["order"] = max(
                (getattr(scene, "order", 0) for scene in project.scenes), default=-1) + 1

            new_scene = Scene.from_dict(payload)
            project.add_scene(new_scene)
            return True, new_scene.to_dict()

        try:
            _project, payload = await run_project_io(
                _commit_registered_write, request,
                "POST /sonder-editor/project/{project_id}/scenes/{scene_id}/duplicate",
                duplicate_scene)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        return web.json_response(payload, status=201)

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}")
    async def api_get_scene(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        scene_id = request.match_info["scene_id"]
        scene = project.get_scene(scene_id)
        if not scene:
            return _json_error(f"Scene not found: {scene_id}", 404)

        return web.json_response(scene.to_dict())

    @routes.post("/sonder-editor/project/{project_id}/scenes/{scene_id}/mutations")
    async def api_apply_scene_mutations(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)

        operations = body.get("operations", [])
        if not isinstance(operations, list):
            return _json_error("operations must be a list", 400)

        # An opted-in request keeps a receipt of its outcome under its request id, for
        # a page that loses the reply (Rollback Phase 4a). Begun here, on the loop, with
        # nothing awaited before the pool submission; the worker finishes it.
        project_id = str(request.match_info.get("project_id", "") or "")
        scene_id = request.match_info["scene_id"]
        receipt_id = ""
        if str((getattr(request, "headers", None) or {}).get(write_request.RECEIPT_HEADER, "") or "") == "1":
            receipt_id = write_request.current_request_id()
        if receipt_id and not _REQUEST_RECEIPTS.begin(receipt_id, project_id, scene_id):
            return web.json_response(
                {"error": _REQUEST_SUPERSEDED_MESSAGE, "code": "request_superseded"}, status=409)

        body_bytes = None
        try:
            if receipt_id:
                try:
                    project, payload, thumbnails, body_bytes = await run_project_io(
                        _apply_scene_mutations_with_receipt,
                        request, scene_id, operations, receipt_id)
                except BaseException:
                    # Cancelled while queued, the pool stopped, or anything else that
                    # ends this handler without the worker: a receipt the worker never
                    # started is failed, so a late worker applies nothing. Harmless
                    # after the worker's own finish.
                    _REQUEST_RECEIPTS.abandon(receipt_id)
                    raise
            else:
                project, payload = await run_project_io(
                    _apply_scene_mutations_sync, request, scene_id, operations)
                thumbnails = payload.pop(DERIVED_THUMBNAILS_KEY, None) or ()
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)

        # Derived audio's waveform thumbnails, after the commit (best effort).
        for asset_id, source_path, signature in thumbnails:
            await _write_derived_thumbnail_best_effort(project, asset_id, source_path,
                                                       signature, "audio")
        _remember_request_project(request, project)
        if body_bytes is not None:
            # The receipt's bytes, so a page that asks later reads the same answer.
            response = web.Response(body=body_bytes, content_type="application/json",
                                    charset="utf-8")
        else:
            response = web.json_response(payload)
        certificate = _request_change_certificate(request)
        if certificate is not None:
            response.headers[change_certificates.HEADER] = (
                change_certificates.encode_header(certificate))
        return response

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/mutation-receipts/{request_id}")
    async def api_get_scene_mutation_receipt(request: web.Request) -> web.Response:
        """What became of one opted-in scene mutation (Rollback Phase 4a).

        Answered on the loop from memory, with no project read. Every answer is 200
        and `no-store`; the page polls it. `?abandon=1` fails a request still queued,
        for a page that stops waiting. An id never seen is tombstoned, so its answer
        stays `unknown` and a late copy of that request is refused.
        """
        request_id = write_request.normalize_request_id(request.match_info.get("request_id", ""))
        if not request_id:
            return _json_error("request id must be a UUID", 400)
        project_id = str(request.match_info.get("project_id", "") or "")
        scene_id = str(request.match_info.get("scene_id", "") or "")
        abandon = str(request.query.get("abandon", "") or "") == "1"
        answer = _REQUEST_RECEIPTS.query(request_id, project_id, scene_id, abandon=abandon)
        status = answer.get("status", "unknown")
        try:
            record_diag_event("scene_mutation_receipt", project_id=project_id,
                              status=status, abandon=abandon)
        except Exception:
            logger.debug("scene mutation receipt diag event failed", exc_info=True)
        headers = {"Cache-Control": "no-store"}
        if status == "committed":
            # The stored reply is spliced in as it was sent, not parsed and dumped again.
            head = json.dumps({
                "status": "committed",
                "committed_version": answer.get("committed_version", ""),
                "certificate": answer.get("certificate"),
            })
            body = head[:-1].encode("utf-8") + b', "reply": ' + (answer.get("body") or b"null") + b"}"
            return web.Response(body=body, content_type="application/json", charset="utf-8",
                                headers=headers)
        if status == "refused":
            payload = {"status": "refused", "answer_status": answer.get("answer_status", 0),
                       "answer": answer.get("answer") or {}}
        else:
            payload = {"status": status}
        return web.json_response(payload, headers=headers)

    @routes.delete("/sonder-editor/project/{project_id}/scenes/{scene_id}")
    async def api_delete_scene(request: web.Request) -> web.Response:
        scene_id = request.match_info["scene_id"]
        removed_once = []

        def delete_scene(project: TimelineProject) -> tuple[bool, dict]:
            if project.remove_scene(scene_id):
                removed_once.append(True)
                return True, {"status": "deleted"}
            if removed_once:
                # A CAS retry found the scene already gone, so another writer removed
                # it between our attempts. The caller asked for it to be absent and it
                # is; 404-ing a completed delete would report a failure that did not
                # happen. Same idempotent-delete stance the queue routes take.
                return False, {"status": "deleted"}
            _mutation_error(f"Scene not found: {scene_id}", 404, "scene_not_found")

        try:
            _project, payload = await run_project_io(
                _commit_registered_write, request,
                "DELETE /sonder-editor/project/{project_id}/scenes/{scene_id}",
                delete_scene)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        return web.json_response(payload)

    # -----------------------------------------------------------------------
    # Scene restore (undo/redo support)
    # -----------------------------------------------------------------------

    def _restore_receipt_notice(receipt) -> dict:
        """What a receipt answer repeats of the committed answer besides the scene: the
        notice, never `history_before`, which belongs to that commit's own scene."""
        payload = receipt.payload if receipt is not None else None
        count = (payload or {}).get("dropped_reference_members")
        return {"dropped_reference_members": count} if count else {}

    @routes.post("/sonder-editor/project/{project_id}/scenes/{scene_id}/restore-token")
    async def api_issue_scene_restore_token(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_load_project_from_request, 
                request, repair_missing_frames=False, version_checked=False)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        scene_id = request.match_info["scene_id"]
        if project.get_scene(scene_id) is None:
            return _json_error(f"Scene not found: {scene_id}", 404)
        project_id = str(request.match_info.get("project_id", "") or "")
        token = _SCENE_RESTORE_RECEIPTS.issue(project_id, scene_id)
        return web.json_response({"restore_token": token,
                                  "merged_write_fields": scene_history_write_fields(),
                                  "merged_derived_fields": list(MERGED_DERIVED_FIELDS)})

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/restore-token/{token}")
    async def api_get_scene_restore_token(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_load_project_from_request, 
                request, repair_missing_frames=False, version_checked=False)
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)
        project_id = str(request.match_info.get("project_id", "") or "")
        scene_id = str(request.match_info.get("scene_id", "") or "")
        token = str(request.match_info.get("token", "") or "")
        receipt = _SCENE_RESTORE_RECEIPTS.get(token, project_id, scene_id)
        if has_durable_scene_restore_receipt(
                project, token, project_id, scene_id):
            current_scene = project.get_scene(scene_id)
            return web.json_response({
                "status": "committed",
                "restore_token": token,
                "scene": current_scene.to_dict() if current_scene is not None else None,
                **_restore_receipt_notice(receipt),
            })
        if receipt is None:
            return _json_error("Scene restore receipt not found", 404)
        payload = {"status": receipt.status, "restore_token": token}
        if receipt.payload is not None:
            payload.update(copy.deepcopy(receipt.payload))
        if receipt.status == "committed":
            current_scene = project.get_scene(scene_id)
            payload["scene"] = current_scene.to_dict() if current_scene is not None else None
        return web.json_response(payload)

    @routes.put("/sonder-editor/project/{project_id}/scenes/{scene_id}/restore")
    async def api_restore_scene(request: web.Request) -> web.Response:
        """Three-way merge a scene history reversal onto current durable state."""
        try:
            project = await run_project_io(_load_project_from_request, 
                request, repair_missing_frames=False, version_checked=False)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        project_id = str(request.match_info.get("project_id", "") or "")
        scene_id = request.match_info["scene_id"]
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Scene restore body must be an object", 400)
        base_scene = body.get("base_scene")
        target_scene = body.get("target_scene")
        token = str(body.get("restore_token") or "")
        if not isinstance(base_scene, dict):
            record_diag_event(
                "undo_missing_post_snapshot",
                project_id=project_id,
                scene_id=scene_id,
            )
            return _json_error(
                "Scene restore requires base_scene; reload the editor after updating Sonder Editor.",
                400)
        if not isinstance(target_scene, dict):
            return _json_error("Scene restore requires target_scene; reload the editor.", 400)
        receipt = _SCENE_RESTORE_RECEIPTS.get(token, project_id, scene_id)
        if has_durable_scene_restore_receipt(
                project, token, project_id, scene_id):
            current_scene = project.get_scene(scene_id)
            if current_scene is None:
                return _json_error(f"Scene not found: {scene_id}", 404)
            # A receipt replay: the step committed earlier, proven by its marker or
            # receipt, so this request's logical edit is committed by receipt (M2).
            sdk_runs.record_edit_committed(write_request.current_edit(), sdk_runs.COMMIT_RECEIPT)
            return web.json_response({
                "scene": current_scene.to_dict(), "restore_token": token,
                **_restore_receipt_notice(receipt)})
        if receipt is None:
            return web.json_response({
                "error": "Scene restore token is missing or expired; try Undo again.",
                "code": "scene_restore_token_expired",
            }, status=400)
        if receipt.status == "committed" and receipt.payload is not None:
            current_scene = project.get_scene(scene_id)
            if current_scene is None:
                return _json_error(f"Scene not found: {scene_id}", 404)
            # A receipt replay: the step committed earlier, proven by its marker or
            # receipt, so this request's logical edit is committed by receipt (M2).
            sdk_runs.record_edit_committed(write_request.current_edit(), sdk_runs.COMMIT_RECEIPT)
            return web.json_response({
                "scene": current_scene.to_dict(), "restore_token": token,
                **_restore_receipt_notice(receipt)})
        if receipt.status == "refused" and receipt.payload is not None:
            return web.json_response(copy.deepcopy(receipt.payload), status=409)

        for attempt in range(3):
            if has_durable_scene_restore_receipt(
                    project, token, project_id, scene_id):
                current_scene = project.get_scene(scene_id)
                if current_scene is None:
                    return _json_error(f"Scene not found: {scene_id}", 404)
                sdk_runs.record_edit_committed(
                    write_request.current_edit(), sdk_runs.COMMIT_RECEIPT)
                return web.json_response({
                    "scene": current_scene.to_dict(), "restore_token": token,
                    **_restore_receipt_notice(receipt)})
            scene = project.get_scene(scene_id)
            if scene is None:
                return _json_error(f"Scene not found: {scene_id}", 404)
            stored_scene = scene.to_dict()
            # A step never restores a Reference member the Library no longer has. Once
            # per attempt: a CAS retry judges the document it reloaded.
            step_base, step_target, dropped_members = drop_missing_reference_members(
                base_scene, target_scene, stored_scene,
                (member.member_id for entity in project.references or []
                 for member in entity.members))
            try:
                merged_dict = merge_scene_history(
                    step_base, step_target, stored_scene)
            except SceneMergeConflict as exc:
                payload = {
                    "error": str(exc),
                    "code": "scene_merge_conflict",
                    "conflicts": exc.conflicts,
                }
                _SCENE_RESTORE_RECEIPTS.finish(
                    token, project_id, scene_id, status="refused", payload=payload)
                record_diag_event(
                    "scene_merge_conflict",
                    project_id=project_id,
                    scene_id=scene_id,
                    conflicts=[item.get("path") for item in exc.conflicts],
                )
                return web.json_response(payload, status=409)

            # Out-of-scope fields began in stored and remain there because the
            # pure merge edits only its declared write set. Rebuilding through
            # Scene re-derives prompt/channel mirrors and preserves absent-field
            # defaults without ever injecting explicit nulls.
            merged_dict["scene_id"] = scene_id
            try:
                # Expiry: keep raw validation first until Scene stops silently
                # repairing stable member ids and pruning invalid linked groups.
                _validate_scene_history_link_groups(merged_dict)
                merged_scene = Scene.from_dict(merged_dict)
                _validate_scene_history_merge(merged_scene, step_target, stored_scene)
            except (AttributeError, TypeError, ValueError) as exc:
                exc = ProjectMutationRequestError(
                    f"Merged scene data is invalid: {exc}", 409,
                    "scene_merge_invalid")
                payload = {
                    "error": exc.message,
                    "code": "scene_merge_invalid",
                    "invariant": exc.code,
                }
                _SCENE_RESTORE_RECEIPTS.finish(
                    token, project_id, scene_id, status="refused", payload=payload)
                record_diag_event(
                    "scene_merge_invalid",
                    project_id=project_id,
                    scene_id=scene_id,
                    invariant=exc.code,
                )
                return web.json_response(payload, status=409)
            except ProjectMutationRequestError as exc:
                payload = {
                    "error": exc.message,
                    "code": "scene_merge_invalid",
                    "invariant": exc.code,
                    "details": exc.details or {},
                }
                _SCENE_RESTORE_RECEIPTS.finish(
                    token, project_id, scene_id, status="refused", payload=payload)
                record_diag_event(
                    "scene_merge_invalid",
                    project_id=project_id,
                    scene_id=scene_id,
                    invariant=exc.code,
                    **(exc.details or {}),
                )
                return web.json_response(payload, status=409)

            scene_index = project.scenes.index(scene)
            project.scenes[scene_index] = merged_scene
            # The hashed marker and scene must cross the atomic persistence
            # boundary together. It proves a lost response committed even
            # after process restart and later same-field edits.
            remember_durable_scene_restore_receipt(
                project, token, project_id, scene_id)
            base_modified_at = str(getattr(project, "modified_at", "") or "")
            try:
                # Armed inside the pool task, for this attempt only (`write_request`).
                await run_project_io(write_request.run_as_request_commit, save_project, project,
                                     expected_modified_at=base_modified_at)
            except ProjectVersionConflict as exc:
                if attempt >= 2:
                    payload = {
                        "error": "Project kept changing while scene history was applied.",
                        "code": "project_version_conflict",
                        "expected_modified_at": exc.expected_modified_at,
                        "actual_modified_at": exc.actual_modified_at,
                        "project": _public_project_data(exc.current_data),
                    }
                    _SCENE_RESTORE_RECEIPTS.finish(
                        token, project_id, scene_id, status="refused", payload=payload)
                    raise
                project = await run_project_io(load_project, str(getattr(project, "project_dir", "") or ""))
                _remember_request_project(request, project)
                continue

            payload = {"scene": merged_scene.to_dict(), "restore_token": token}
            if dropped_members:
                payload["dropped_reference_members"] = dropped_members
            _SCENE_RESTORE_RECEIPTS.finish(
                token, project_id, scene_id, status="committed", payload=payload)
            # Only this answer carries the pair: a receipt answers with the current
            # scene, which this commit's before-state does not belong to.
            history_before = scene_history_delta.delta_between_or_none(
                stored_scene, payload["scene"])
            if history_before is not None:
                payload["history_before"] = history_before
            # A CAS retry may replace the request's initially remembered project.
            # The version-header middleware must stamp the object that actually
            # committed, or the client immediately regresses to a stale version.
            _remember_request_project(request, project)
            return web.json_response(payload)

        raise RuntimeError("Scene history merge retry loop exhausted")

    # -----------------------------------------------------------------------
    # Guide frames
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/bridge-guides")
    async def api_bridge_guides(request: web.Request) -> web.Response:
        """Return every guide the Sonder Guides Bridge would inject for this scene.

        - If an in-flight queue job exists for this scene with `snapshot_version > 0`,
          read guides from that job's snapshot. Else read live `scene.guide_frames`.
        - Window is the full scene (`[0, duration_frames)`); legacy `selection_start`,
          `selection_end`, `pre_context`, `post_context` query params are ignored so
          the panel can show all scene guides for cross-batch planning.
        - Rows are tagged with `editor_muted` and `source`; `all_guide_keys` carries
          the full scene-level key set so the frontend can prune stale per-guide
          overrides against the scene, not against the rendered window.
        """
        # Entry events count physical dispatches even when the response is fast.
        # Client ids are diagnostic correlation only, never project authority.
        record_diag_event(
            "bridge_guides_route_entry",
            project_id=str(request.match_info.get("project_id", "") or ""),
            rel_url=str(request.rel_url),
            request_id=_diagnostic_header(request, "X-Sonder-Guide-Request-Id"),
            generation=_diagnostic_header(request, "X-Sonder-Guide-Generation"),
            origin=_diagnostic_header(request, "X-Sonder-Guide-Origin"),
            node_id=_diagnostic_header(request, "X-Sonder-Guide-Node-Id"),
        )
        scene_id = request.match_info["scene_id"]
        try:
            project, scene, active_job = await run_project_io(
                _load_scene_for_bridge, request, scene_id)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        duration = max(0, int(getattr(scene, "duration_frames", 0) or 0))
        window_start = 0
        window_end = duration

        # Pick snapshot from a running job for this scene if one exists.

        if active_job is not None:
            guides_src = [
                GuideFrame.from_dict(g)
                for g in getattr(active_job, "guide_frame_snapshots", []) or []
                if isinstance(g, dict)
            ]
            source_label = "snapshot"
        else:
            guides_src = list(getattr(scene, "guide_frames", []) or [])
            source_label = "live"
        live_guide_track_hidden = source_label == "live" and bool(getattr(scene.guide_track_config, "hidden", False))

        rows = []
        all_guide_keys = []
        for guide in guides_src:
            try:
                idx = int(getattr(guide, "frame_index", 0))
            except (TypeError, ValueError):
                continue
            if idx == -1:
                idx = max(0, duration - 1)
            asset_id = getattr(guide, "asset_id", "")
            all_guide_keys.append(f"{asset_id}:{idx}")
            if not (window_start <= idx < window_end):
                continue
            asset = project.get_asset(asset_id)
            asset_name = ""
            if asset is not None:
                asset_name = getattr(asset, "name", "") or ""
                if not asset_name:
                    path = getattr(asset, "path", "") or ""
                    asset_name = path.replace("\\", "/").split("/")[-1] if path else asset_id
            rows.append({
                "guide_key": f"{asset_id}:{idx}",
                "frame_index": idx,
                "asset_id": asset_id,
                "asset_name": asset_name or asset_id or "Guide",
                "strength": float(getattr(guide, "strength", 1.0) or 0.0),
                "editor_muted": live_guide_track_hidden or bool(getattr(guide, "muted", False)),
                "source": source_label,
            })

        rows.sort(key=lambda r: r["frame_index"])
        return web.json_response({
            "window_start": window_start,
            "window_end": window_end,
            "scene_name": getattr(scene, "name", "") or scene_id,
            "source": source_label,
            "guides": rows,
            "all_guide_keys": all_guide_keys,
        })

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/bridge-drivers")
    async def api_bridge_drivers(request: web.Request) -> web.Response:
        """Return Driver lane state for the Sonder Driver Bridge panel.

        This panel is informational. Execution remains authoritative through
        the project._execution_context queue_job_ref_id consumed by the node.
        """
        scene_id = request.match_info["scene_id"]
        try:
            project, scene, active_job = await run_project_io(
                _load_scene_for_bridge, request, scene_id)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        driver_descriptor = descriptor_for_lane_type("motion_driver")
        if active_job is not None:
            lane_count = max(1, int(getattr(active_job, driver_descriptor.snapshot_count_attr, 1) or 1))
            lane_configs = [
                LaneConfig.from_dict(item) if isinstance(item, dict) else item
                for item in (getattr(active_job, driver_descriptor.snapshot_configs_attr, []) or [])
            ]
            clips = [
                ClipReference.from_dict(item)
                for item in (getattr(active_job, "driver_clip_snapshots", []) or [])
                if isinstance(item, dict)
            ]
            source_label = "snapshot"
        else:
            lane_count = max(1, int(getattr(scene, driver_descriptor.count_attr, 1) or 1))
            lane_configs = list(getattr(scene, driver_descriptor.configs_attr, []) or [])
            clips = list(getattr(scene, "clips", []) or [])
            source_label = "live"

        pad_config_list(lane_configs, lane_count, LaneConfig)

        def _asset_name_for_source(source_path: str) -> str:
            norm = str(source_path or "").replace("\\", "/")
            for asset in getattr(project, "assets", []) or []:
                if str(getattr(asset, "path", "") or "").replace("\\", "/") == norm:
                    return getattr(asset, "name", "") or os.path.basename(norm)
            return os.path.basename(norm) if norm else ""

        rows = []
        all_driver_keys = []
        for lane_index in range(lane_count):
            cfg = lane_configs[lane_index]
            lane_name = getattr(cfg, "name", "") or f"Driver {lane_index + 1}"
            hidden = bool(getattr(cfg, "hidden", False))
            lane_key = f"lane:{lane_index}"
            all_driver_keys.append(lane_key)
            lane_clips = [
                clip for clip in clips
                if getattr(clip, "role", "render") == "motion_driver"
                and int(getattr(clip, "track_index", 0) or 0) == lane_index
            ]
            lane_clips.sort(key=lambda clip: int(getattr(clip, "timeline_start_frame", 0) or 0))
            clip = lane_clips[0] if lane_clips else None
            source_path = str(getattr(clip, "source_path", "") or "") if clip else ""
            rows.append({
                "lane_key": lane_key,
                "lane_index": lane_index,
                "lane_name": lane_name,
                "hidden": hidden,
                "has_clip": clip is not None,
                "clip_id": getattr(clip, "clip_id", "") if clip else "",
                "asset_name": _asset_name_for_source(source_path) or "Driver",
                "source_path": source_path,
                "start_frame": int(getattr(clip, "timeline_start_frame", 0) or 0) if clip else 0,
                "end_frame": int(getattr(clip, "timeline_end_frame", 0) or 0) if clip else 0,
                "strength": float(getattr(clip, "strength", 0.0) or 0.0) if clip else 0.0,
                "editor_muted": hidden or (bool(getattr(clip, "muted", False)) if clip else False),
                "duplicate_count": max(0, len(lane_clips) - 1),
                "source": source_label,
            })

        return web.json_response({
            "window_start": 0,
            "window_end": max(0, int(getattr(scene, "duration_frames", 0) or 0)),
            "scene_name": getattr(scene, "name", "") or scene_id,
            "source": source_label,
            "driver_lane_count": lane_count,
            "drivers": rows,
            "all_driver_keys": all_driver_keys,
        })

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/bridge-references")
    async def api_bridge_references(request: web.Request) -> web.Response:
        """Return the effective Reference lane shape for selector/bridge UI.

        Live requests use the editor selection plus context. A running snapshot
        uses its frozen compiled window and Reference rows, so socket shape and
        labels cannot drift while a job is executing.
        """
        # Unlike route_blocking, this event is emitted at entry and is therefore
        # present even for fast responses. It proves physical request count; the
        # client-provided ids are diagnostic correlation only, never authority.
        record_diag_event(
            "bridge_references_route_entry",
            project_id=str(request.match_info.get("project_id", "") or ""),
            rel_url=str(request.rel_url),
            request_id=_diagnostic_header(request, "X-Sonder-Reference-Request-Id"),
            generation=_diagnostic_header(request, "X-Sonder-Reference-Generation"),
            origin=_diagnostic_header(request, "X-Sonder-Reference-Origin"),
        )
        scene_id = request.match_info["scene_id"]
        try:
            project, scene, active_job = await run_project_io(
                _load_scene_for_bridge, request, scene_id)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        duration = max(0, int(getattr(scene, "duration_frames", 0) or 0))

        def _query_int(name, default):
            raw = request.query.get(name)
            if raw in (None, ""):
                return default
            try:
                return int(raw)
            except (TypeError, ValueError, OverflowError):
                return default

        def _threshold(source) -> float:
            if not isinstance(source, dict):
                return 0.0
            try:
                return float(source.get("reference_frame_threshold", 0.0) or 0.0)
            except (TypeError, ValueError, OverflowError):
                return 0.0

        if active_job is not None:
            lane_count = max(1, int(getattr(active_job, "reference_lane_count", 1) or 1))
            configs = [LaneConfig.from_dict(value) if isinstance(value, dict) else value for value in (active_job.reference_lane_configs or [])]
            recipes = [ReferenceLaneRecipe.from_dict(value) if isinstance(value, dict) else value for value in (active_job.reference_lane_recipes or [])]
            reference_items = [ReferenceItem.from_dict(value) for value in (active_job.reference_item_snapshots or []) if isinstance(value, dict)]
            params = getattr(active_job, "params", {}) or {}
            threshold = _threshold(params)
            frozen_context = getattr(active_job, "compiled_prompt_context", {}) or {}
            frozen_window = (frozen_context.get("window") or {}) \
                if isinstance(frozen_context, dict) else {}
            try:
                window_start = int(frozen_window.get("start_frame"))
                window_end = int(frozen_window.get("end_frame"))
            except (TypeError, ValueError, OverflowError):
                execution_window = resolve_execution_window(
                    scene_duration=duration,
                    selection_start=getattr(active_job, "selection_start", 0),
                    selection_end=getattr(active_job, "selection_end", 0),
                    pre_context_frames=getattr(active_job, "pre_context_frames", 0),
                    post_context_frames=getattr(active_job, "post_context_frames", 0),
                    mask_pre_offset=getattr(active_job, "mask_pre_offset", 0),
                    mask_post_offset=getattr(active_job, "mask_post_offset", 0),
                    frame_constraint=getattr(active_job, "frame_constraint", None),
                )
                window_start = int(execution_window["render_start"])
                window_end = int(execution_window["render_end"])
            setup_manifest = getattr(active_job, "minimax_h3_setup_snapshot", {}) or {}
            try:
                catalog_references, _frozen_assets = decode_frozen_reference_catalog(
                    active_job)
            except FrozenReferenceSnapshotError as exc:
                return web.json_response(
                    {"error": str(exc), "code": exc.code}, status=409)
            source_label = "snapshot"
        else:
            lane_count = max(1, int(getattr(scene, "reference_lane_count", 1) or 1))
            configs = list(getattr(scene, "reference_lane_configs", []) or [])
            recipes = list(getattr(scene, "reference_lane_recipes", []) or [])
            reference_items = list(getattr(scene, "reference_items", []) or [])
            metadata = getattr(project, "metadata", {}) or {}
            threshold = _threshold(metadata)
            selection_start = max(0, min(duration, _query_int("selection_start", 0)))
            selection_end = max(0, min(duration, _query_int("selection_end", duration)))
            if selection_end <= selection_start:
                selection_start, selection_end = 0, duration
            pre_context = max(0, _query_int("pre_context_frames", 0))
            post_context = max(0, _query_int("post_context_frames", 0))
            window_start = max(0, selection_start - pre_context)
            window_end = min(duration, selection_end + post_context)
            setup_manifest = {}
            # A lane declaring a physical population is what makes this an H3
            # setup; there is no registration to look up. Resolved narrowly
            # here rather than through `resolve_scene_prompt_context`, which
            # would make these labels depend on the project's channel template
            # and raise `ProfileResolutionError` at an endpoint with no handler.
            if any(minimax_h3.lane_population(recipe) for recipe in recipes):
                setup_result = minimax_h3.resolve_setup(
                    setup=minimax_h3.implicit_reference_setup(),
                    guide_frames=scene.guide_frames,
                    reference_items=reference_items,
                    lane_recipes=recipes,
                    lane_configs=configs,
                    lane_count=lane_count,
                    scene_duration=duration,
                    window_start=window_start,
                    window_end=window_end,
                    references=project.references,
                    assets=project.assets,
                    semantic_units=project.prompt_semantic_units,
                    frame_threshold_pct=threshold,
                )
                setup_manifest = setup_result.get("setup_manifest", {}) or {}
            catalog_references = list(project.references)
            source_label = "live"
        pad_config_list(configs, lane_count, LaneConfig)
        while len(recipes) < lane_count:
            recipes.append(ReferenceLaneRecipe())

        winners = resolve_effective_references(
            reference_items=reference_items,
            lane_count=lane_count,
            scene_duration=duration,
            window_start=window_start,
            window_end=window_end,
            lane_configs=configs,
            frame_threshold_pct=threshold,
        )

        members_by_id = {
            member.member_id: member
            for reference in catalog_references
            for member in reference.members
        }
        # The member label Attach and the lane bar show ("Prop · Sonder"),
        # unique across the Library. Display only: sockets are matched by name.
        # The setup's own `display_name` comes first: it was made from the
        # whole Library, while a running job's frozen catalog holds only the
        # References it uses, so a "Cowboy (2)" would lose its number there.
        member_display_names = reference_member_display_names(catalog_references)
        for row in (setup_manifest.get("presentation") or []) if isinstance(setup_manifest, dict) else []:
            if not isinstance(row, dict):
                continue
            row_member_id = str(row.get("member_id") or row.get("video_member_id") or "")
            row_display = str(row.get("display_name") or "").strip()
            if row_member_id and row_display:
                member_display_names[row_member_id] = {"text": row_display}
        physical_labels = {}
        for population, ordinal_key, label in (
                ("pictures", "picture_ordinal", "Picture"),
                ("videos", "video_ordinal", "Video"),
                ("standalone_audios", "audio_ordinal", "Audio")):
            for slot in setup_manifest.get(population, []) or []:
                if not isinstance(slot, dict):
                    continue
                lane_id = str(slot.get("lane_id") or "")
                member_id = str(slot.get("member_id") or "")
                try:
                    ordinal = int(slot.get(ordinal_key) or 0)
                except (TypeError, ValueError, OverflowError):
                    ordinal = 0
                if lane_id and member_id and ordinal > 0:
                    physical_labels[(lane_id, member_id)] = f"{label} {ordinal}"
        rows = []
        for lane_index in range(lane_count):
            lane_items = [item for item in reference_items if int(getattr(item, "lane_index", 0) or 0) == lane_index]
            winner = winners[lane_index] if lane_index < len(winners) else None
            effective_item = winner.get("item") if winner else None
            member_refs = list(getattr(effective_item, "members", []) or [])
            member_count = len(member_refs)
            reserved_member_span = max((
                len(getattr(item, "members", []) or []) for item in lane_items
            ), default=0)
            # Tags and labels describe only the winner for this render window.
            lane_tags: list[str] = []
            for ref in member_refs:
                member = members_by_id.get(str((ref or {}).get("member_id", "") or ""))
                for tag in (getattr(member, "tags", []) or []):
                    if tag not in lane_tags:
                        lane_tags.append(str(tag))
            recipe = recipes[lane_index]
            materialized = getattr(recipe, "recipe", {}) or {}
            hard = materialized.get("hard") if isinstance(materialized.get("hard"), dict) else {}
            live = reference_live_outputs(hard)
            media_kind = getattr(recipe, "media_kind", "image")
            assembly = str(hard.get("assembly", "batch") or "batch")
            lane_id = str(getattr(recipe, "lane_id", "") or "")
            slot_labels = []
            for slot_index in range(reserved_member_span):
                if slot_index >= member_count:
                    slot_labels.append("(unused)")
                    continue
                member_id = str((member_refs[slot_index] or {}).get("member_id", "") or "")
                display = (member_display_names.get(member_id) or {}).get("text") \
                    or f"Reference {slot_index + 1}"
                physical = physical_labels.get((lane_id, member_id), "")
                slot_labels.append(f"{physical} · {display}" if physical else display)
            if assembly == "slots":
                image_slot_labels = list(slot_labels)
            elif reserved_member_span <= 0:
                image_slot_labels = []
            elif member_count <= 0:
                image_slot_labels = ["(unused)"]
            else:
                image_slot_labels = [
                    "Assembled · " + " + ".join(slot_labels[:member_count])
                ]
            rows.append({
                "lane_index": lane_index,
                "lane_name": getattr(configs[lane_index], "name", "") or f"Reference {lane_index + 1}",
                "hidden": bool(getattr(configs[lane_index], "hidden", False)),
                "media_kind": media_kind,
                "recipe_id": getattr(recipe, "recipe_id", ""),
                "recipe_name": str(materialized.get("name", "") or "Detached / Custom"),
                "recipe": materialized,
                "item_count": int(effective_item is not None),
                "authored_item_count": len(lane_items),
                "member_count": min(16, member_count),
                "reserved_member_span": reserved_member_span,
                "strength": float(getattr(effective_item, "strength", 0.0) or 0.0)
                    if effective_item is not None else 0.0,
                # Non-slot image assemblies produce one assembled payload on
                # r01. Slot recipes and audio/prompt bridges grow per member.
                "image_slot_count": (
                    (reserved_member_span if assembly == "slots" else int(reserved_member_span > 0))
                    if "image_slots" in live and media_kind == "image" else 0
                ),
                "audio_slot_count": (
                    reserved_member_span
                    if "audio_slots" in live and media_kind == "audio" else 0
                ),
                "prompt_slot_count": (
                    reserved_member_span if "reference_prompt" in live else 0
                ),
                "live_outputs": sorted(live),
                "member_tags": lane_tags,
                "slot_labels": slot_labels,
                "image_slot_labels": image_slot_labels,
            })
        return web.json_response({
            "window_start": window_start,
            "window_end": window_end,
            "scene_name": getattr(scene, "name", "") or scene_id,
            "source": source_label,
            "reference_lane_count": lane_count,
            "references": rows,
            # Snapshot rows carry frozen durable ids but no frozen display
            # catalog. Keep them raw rather than resolving them against live
            # labels that could drift while the job remains authoritative.
            "tag_presets": _reference_catalog_payload()
                if active_job is None else [],
            "tag_families": copy.deepcopy(REFERENCE_TAG_FAMILIES)
                if active_job is None else {},
        })

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/prompt-payload")
    async def api_prompt_payload(request: web.Request) -> web.Response:
        """Resolved prompt segments + PromptRelay payload preview for this scene.

        - Snapshot-vs-live mirrors `bridge-guides`: a running snapshot_version>0
          job for the scene wins, else live scene state with per-lane hidden
          composition and the project-durable labels toggle.
        - Window is the FULL scene (`[0, duration_frames)`), so this is a
          structural preview: execution payloads rebase tags/lengths to the
          render window and will not textually match this response.
        """
        scene_id = request.match_info["scene_id"]
        try:
            # Project load, scene lookup and job hydration are filesystem and
            # project-lock work — one worker owns all of it.
            project, scene, active_job = await run_project_io(
                _load_scene_for_bridge, request, scene_id)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        duration = max(0, int(getattr(scene, "duration_frames", 0) or 0))

        def _coerce_threshold(source) -> float:
            if not isinstance(source, dict):
                return 10.0
            try:
                return float(source.get("prompt_frame_threshold", 10.0) or 0.0)
            except (TypeError, ValueError):
                return 10.0

        frozen_format = None
        if active_job is not None:
            try:
                frozen_format = frozen_prompt.classify_frozen_prompt(active_job)
            except frozen_prompt.FrozenPromptEnvelopeError as exc:
                return web.json_response(
                    {"error": str(exc), "code": exc.code}, status=409)
            params = getattr(active_job, "params", {}) or {}
            labels_on = params.get("prompt_channel_labels", False) is True \
                if isinstance(params, dict) else False
            threshold = _coerce_threshold(params)
            # Frozen params win, so a queued job keeps re-composing under the
            # template it was enqueued with.
            template = prompt_channel_templates.resolve_channel_template(
                getattr(project, "metadata", None), params)
            global_text = str(getattr(active_job, "scene_prompt", "") or "")
            sections = list(getattr(active_job, "prompt_sections", []) or [])
            source_label = "snapshot"
        else:
            metadata = getattr(project, "metadata", None)
            labels_on = False
            threshold = _coerce_threshold(metadata)
            template = prompt_channel_templates.resolve_channel_template(metadata)
            global_hidden = bool(getattr(scene.global_prompt_track_config, "hidden", False))
            sections_hidden = bool(getattr(scene.prompt_track_config, "hidden", False))
            global_text = "" if global_hidden else (scene.prompt or "")
            sections = [] if sections_hidden else list(scene.prompt_sections or [])
            source_label = "live"

        # Optional selection-scoped window for the timeline highlight; default
        # is the full scene so the structural panel preview is unchanged.
        def _q_int(name, default):
            raw = request.query.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except (TypeError, ValueError):
                return default
        window_start = max(0, _q_int("window_start", 0))
        window_end = min(duration, _q_int("window_end", duration))
        if window_end <= window_start:
            window_start, window_end = 0, duration
        labels_on = prompt_channel_templates.template_labels_on(template, labels_on)

        frozen_context = (getattr(active_job, "compiled_prompt_context", {})
                          if active_job is not None else {})
        if frozen_format == "v0.2.2":
            try:
                legacy_payload = frozen_prompt.build_v022_relay_payload(
                    active_job, window_start, window_end)
            except frozen_prompt.FrozenPromptEnvelopeError as exc:
                return web.json_response(
                    {"error": str(exc), "code": exc.code}, status=409)
            legacy_segments = list(legacy_payload.get("segments") or [])
            used_sections = sorted({int(value["section_start"])
                                    for value in legacy_segments
                                    if "section_start" in value})
            return web.json_response({
                "window_start": window_start, "window_end": window_end,
                "scene_name": getattr(scene, "name", "") or scene_id,
                "source": "snapshot", "labels_on": legacy_payload["labels_on"],
                "global_prompt": legacy_payload.get("global_prompt", ""),
                "segments": legacy_segments,
                "used_sections": used_sections, "dropped_sections": [],
                "relay": {key: legacy_payload.get(key, "")
                          for key in ("global_prompt", "smart_prompt",
                                      "local_prompts", "segment_lengths")},
                "compiled_prompt": getattr(active_job, "prompt", "") or "",
                "compiled_channels": {}, "attachment_previews": {},
                "setup_manifest": {}, "ordinal_manifest": {},
                "profile_hash": "", "warnings": [], "errors": [],
            })
        if frozen_format == prompt_context.FORMAT_VERSION:
            if (not isinstance(frozen_context, dict)
                    or frozen_context.get("format") != prompt_context.FORMAT_VERSION):
                return web.json_response({
                    "error": ("prompt_context_v1 job has no matching compiled "
                              "prompt envelope"),
                    "code": "invalid_frozen_prompt_context",
                }, status=409)
            frozen_window = frozen_context.get("window") or {}
            frozen_segments = list(frozen_context.get("segments") or [])
            frozen_relay = dict(frozen_context.get("relay") or {})
            used_sections = sorted({int(value["section_start"])
                                    for value in frozen_segments
                                    if "section_start" in value})
            return web.json_response({
                "window_start": int(frozen_window.get("start_frame", window_start)),
                "window_end": int(frozen_window.get("end_frame", window_end)),
                "scene_name": getattr(scene, "name", "") or scene_id,
                "source": "snapshot", "labels_on": labels_on,
                "global_prompt": frozen_relay.get("global_prompt", ""),
                "segments": frozen_relay.get("segments", []),
                "used_sections": used_sections, "dropped_sections": [],
                "relay": {key: frozen_relay.get(key, "")
                          for key in ("global_prompt", "smart_prompt",
                                      "local_prompts", "segment_lengths")},
                "compiled_prompt": frozen_context.get("prompt", ""),
                "compiled_channels": frozen_context.get("channels", {}),
                "attachment_previews": frozen_context.get("attachment_previews", {}),
                "setup_manifest": frozen_context.get("setup_manifest", {}),
                "ordinal_manifest": frozen_context.get("ordinal_manifest", {}),
                "profile_hash": frozen_context.get("profile_hash", ""),
                "warnings": frozen_context.get("warnings", []),
                "errors": frozen_context.get("errors", []),
            })

        if active_job is None:
            metadata = project.metadata if isinstance(project.metadata, dict) else {}
            try:
                reference_threshold = float(metadata.get("reference_frame_threshold", 0.0) or 0.0)
            except (TypeError, ValueError):
                reference_threshold = 0.0
            delimiter = str(metadata.get("prompt_section_delimiter",
                                         prompt_payload.DEFAULT_SECTION_DELIMITER) or "")
            compiled = compile_live_scene_prompt_context(
                project, scene, template=template,
                window_start=window_start, window_end=window_end,
                fps=effective_scene_fps(project, scene), labels_on=labels_on,
                delimiter=delimiter, prompt_threshold=threshold,
                reference_threshold=reference_threshold)
            compiled_relay = compiled.get("relay", {})
            used_sections = sorted({int(value["section_start"])
                                    for value in compiled.get("segments", [])
                                    if "section_start" in value})
            candidates = prompt_payload.resolve_segments(
                sections, window_start, window_end, labels_on, 0.0, template)
            candidate_keys = {int(value["section_start"]) for value in candidates
                              if "section_start" in value}
            return web.json_response({
                "window_start": window_start, "window_end": window_end,
                "scene_name": getattr(scene, "name", "") or scene_id,
                "source": "live", "labels_on": labels_on,
                "global_prompt": compiled_relay.get("global_prompt", ""),
                "segments": compiled_relay.get("segments", []),
                "used_sections": used_sections,
                "dropped_sections": sorted(candidate_keys.difference(used_sections)),
                "relay": {key: compiled_relay.get(key, "")
                          for key in ("global_prompt", "smart_prompt",
                                      "local_prompts", "segment_lengths")},
                "compiled_prompt": compiled.get("prompt", ""),
                "compiled_channels": compiled.get("channels", {}),
                "attachment_previews": compiled.get("attachment_previews", {}),
                "setup_manifest": compiled.get("setup_manifest", {}),
                "ordinal_manifest": compiled.get("ordinal_manifest", {}),
                "profile": compiled.get("profile", {}),
                "profile_hash": compiled.get("profile_hash", ""),
                "warnings": compiled.get("warnings", []),
                "errors": compiled.get("errors", []),
            })

        segments = prompt_payload.resolve_segments(
            sections, window_start, window_end, labels_on, threshold, template)
        relay = prompt_payload.build_relay_payload(global_text, segments)

        # Which authored sections survive (used) vs were dropped by the
        # boundary threshold for this window — drives the highlight. Diffing a
        # threshold=0 resolve isolates exactly the spill drops.
        used_sections = sorted({int(s["section_start"]) for s in segments
                                if "section_start" in s})
        candidates = prompt_payload.resolve_segments(
            sections, window_start, window_end, labels_on, 0.0, template)
        candidate_keys = {int(s["section_start"]) for s in candidates
                          if "section_start" in s}
        dropped_sections = sorted(candidate_keys.difference(used_sections))

        return web.json_response({
            "window_start": window_start,
            "window_end": window_end,
            "scene_name": getattr(scene, "name", "") or scene_id,
            "source": source_label,
            "labels_on": labels_on,
            "global_prompt": relay["global_prompt"],
            "segments": relay["segments"],
            "used_sections": used_sections,
            "dropped_sections": dropped_sections,
            "relay": {
                "global_prompt": relay["global_prompt"],
                "smart_prompt": relay["smart_prompt"],
                "local_prompts": relay["local_prompts"],
                "segment_lengths": relay["segment_lengths"],
            },
        })

    # Per-item REST routes retired (write pipeline 1a, 2026-11): clips, audio
    # tracks, guides and prompt sections are created, updated, split and deleted
    # only through the scene mutations pipeline (`POST .../scenes/{scene_id}/
    # mutations`), whose operations carry the identity snapshots these routes
    # could not send and commit under one registered compare-and-swap. No client
    # called them. Scene fields go through `update_scene_fields` the same way.

    # -----------------------------------------------------------------------
    # Saved selections
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections")
    async def api_list_saved_selections(request: web.Request) -> web.Response:
        try:
            project = await run_project_io(_load_project_from_request, request)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        scene = project.get_scene(request.match_info["scene_id"])
        if not scene:
            return _json_error("Scene not found", 404)

        return web.json_response(scene.saved_selections)

    @routes.post("/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections")
    async def api_add_saved_selection(request: web.Request) -> web.Response:
        scene_id = request.match_info["scene_id"]
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Invalid JSON body", 400)

        values = {
            "start": _coerce_nonnegative_int(body.get("start", 0)),
            "end": _coerce_nonnegative_int(body.get("end", 0)),
            "pre_context_frames": _coerce_nonnegative_int(body.get("pre_context_frames", 0)),
            "post_context_frames": _coerce_nonnegative_int(body.get("post_context_frames", 0)),
            "mask_pre_offset": _coerce_nonnegative_int(body.get("mask_pre_offset", 0)),
            "mask_post_offset": _coerce_nonnegative_int(body.get("mask_post_offset", 0)),
        }

        # The default name and the answered index come from the document the row is
        # appended to, on every attempt.
        def add_saved_selection(project: TimelineProject) -> tuple[bool, dict]:
            scene = project.get_scene(scene_id)
            if not scene:
                _mutation_error("Scene not found", 404, "scene_not_found")
            entry = {
                "name": body.get("name", f"Selection {len(scene.saved_selections) + 1}"),
                **values,
            }
            scene.saved_selections.append(entry)
            return True, {"index": len(scene.saved_selections) - 1, "entry": copy.deepcopy(entry)}

        result, refused = await _run_registered_route_write(
            request, "POST /sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections",
            add_saved_selection)
        if refused is not None:
            return refused
        return web.json_response(result[1])

    @routes.put("/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections/{index}")
    async def api_update_saved_selection(request: web.Request) -> web.Response:
        scene_id = request.match_info["scene_id"]
        try:
            idx = int(request.match_info["index"])
        except ValueError:
            return _json_error("Invalid selection index", 400)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Saved selection body must be an object", 400)
        # Addressed like the delete: the row the caller saw (`expected`) and the whole
        # list it saw (`expected_list`) decide which row this is on every attempt.
        expected = saved_selection_identity_snapshot(body.get("expected"))
        expected_list = saved_selection_list_snapshot(body.get("expected_list"))
        updates = {}
        if "name" in body:
            updates["name"] = body["name"]
        for key in ("start", "end", "pre_context_frames", "post_context_frames",
                    "mask_pre_offset", "mask_post_offset"):
            if key in body:
                updates[key] = _coerce_nonnegative_int(body[key])

        def update_saved_selection(project: TimelineProject) -> tuple[bool, dict]:
            scene = project.get_scene(scene_id)
            if not scene:
                _mutation_error("Scene not found", 404, "scene_not_found")
            target = _resolve_saved_selection_index(
                scene.saved_selections, idx, expected, expected_list)
            row = scene.saved_selections[target]
            changed = any(row.get(key) != value for key, value in updates.items())
            row.update(updates)
            return changed, copy.deepcopy(row)

        try:
            _project, payload = await run_project_io(
                _commit_registered_write, request,
                "PUT /sonder-editor/project/{project_id}/scenes/{scene_id}"
                "/saved_selections/{index}",
                update_saved_selection, body={"expected": expected})
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        return web.json_response(payload)

    @routes.delete("/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections/{index}")
    async def api_delete_saved_selection(request: web.Request) -> web.Response:
        scene_id = request.match_info["scene_id"]
        idx = int(request.match_info["index"])
        # Tolerant, like `api_delete_asset_folder`: a DELETE without a body is a valid
        # older or non-browser caller, and it still works — positionally.
        try:
            body = await request.json()
        except Exception:
            body = {}
        expected = saved_selection_identity_snapshot(
            body.get("expected") if isinstance(body, dict) else None)
        expected_list = saved_selection_list_snapshot(
            body.get("expected_list") if isinstance(body, dict) else None)

        # The addressing follows the evidence the caller supplied, not the call site.
        # A snapshot makes the operation genuinely identity-addressed — the row means
        # the same thing in any version — which is what earns the retry. Without one,
        # `idx` means only what the caller's own document said, so a single attempt and
        # a refusal on conflict is the only safe policy.
        #
        # The retry is what makes the gesture usable during a render: the prompt worker
        # commits job status out of band (`_consume_queue_job`), so the version moves
        # under a gesture that has nothing to do with the queue, and a refusal there
        # costs the user a round trip to reach the same outcome.
        def delete_saved_selection(project: TimelineProject) -> tuple[bool, dict]:
            scene = project.get_scene(scene_id)
            if not scene:
                _mutation_error("Scene not found", 404, "scene_not_found")
            target = _resolve_saved_selection_index(
                scene.saved_selections, idx, expected, expected_list)
            removed = scene.saved_selections.pop(target)
            return True, {"status": "deleted", "index": target, "entry": removed}

        try:
            _project, payload = await run_project_io(
                _commit_registered_write, request,
                "DELETE /sonder-editor/project/{project_id}/scenes/{scene_id}"
                "/saved_selections/{index}",
                delete_saved_selection, body={"expected": expected})
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)
        return web.json_response(payload)

    # -----------------------------------------------------------------------
    # Render queue
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/project/{project_id}/prompt-history")
    async def api_get_prompt_history(request: web.Request) -> web.Response:
        from .project_storage import read_prompt_history
        def read_history():
            return read_prompt_history(_project_dir_without_model(request))
        try:
            return web.json_response(await run_project_io(read_history))
        except FileNotFoundError as exc:
            return _json_error(str(exc), 404)

    @routes.get("/sonder-editor/project/{project_id}/queue")
    async def api_list_queue(request: web.Request) -> web.Response:
        try:
            def load_and_serialize_queue() -> str:
                project = _load_project_from_request(request)
                return json.dumps([job.to_dict() for job in project.generation_queue], ensure_ascii=False)

            body = await run_project_io(load_and_serialize_queue)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)

        return web.Response(text=body, content_type="application/json")

    @routes.post("/sonder-editor/project/{project_id}/queue")
    async def api_add_queue_job(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Queue job body must be an object", 400)

        def add_one(project: TimelineProject) -> tuple[bool, dict]:
            job = _queue_job_from_body(body)
            _freeze_new_job_channel_template(project, job)
            _compose_frozen_job_prompt(project, job)
            _freeze_guide_collision_param(project, job)
            _freeze_reference_framing_param(project, job)
            _queue_guide_collision_prediction(project, job)
            project.generation_queue.append(job)
            _record_prompt_history(project, [job])
            return True, job.to_dict()

        try:
            project, payload = await run_project_io(
                _commit_registered_write, request, "POST /sonder-editor/project/{project_id}/queue", add_one)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        _remember_request_project(request, project)
        return web.json_response(payload)

    @routes.post("/sonder-editor/project/{project_id}/queue/batch")
    async def api_add_queue_batch(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Queue batch body must be an object", 400)

        raw_jobs = body.get("jobs", [])
        if not isinstance(raw_jobs, list):
            return _json_error("jobs must be a list", 400)
        if not raw_jobs:
            return _json_error("jobs must not be empty", 400)
        if not all(isinstance(item, dict) for item in raw_jobs):
            return _json_error("Each batch job must be an object", 400)

        def add_batch(project: TimelineProject) -> tuple[bool, dict]:
            jobs = [_queue_job_from_body(item) for item in raw_jobs]
            for job in jobs:
                _freeze_new_job_channel_template(project, job)
                _compose_frozen_job_prompt(project, job)
                _freeze_guide_collision_param(project, job)
                _freeze_reference_framing_param(project, job)
                _queue_guide_collision_prediction(project, job)
            project.generation_queue.extend(jobs)
            _record_prompt_history(project, jobs)
            return True, {
                "status": "ok",
                "count": len(jobs),
                "jobs": [job.to_dict() for job in jobs],
            }

        try:
            project, payload = await run_project_io(
                _commit_registered_write, request, "POST /sonder-editor/project/{project_id}/queue/batch", add_batch)
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as e:
            return _mutation_json_error(e)

        _remember_request_project(request, project)
        return web.json_response(payload, status=201)

    @routes.post("/sonder-editor/project/{project_id}/queue/mutations")
    async def api_apply_queue_mutations(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _json_error("Invalid JSON body", 400)
        if not isinstance(body, dict):
            return _json_error("Queue mutation body must be an object", 400)

        operations = body.get("operations", [])
        if not isinstance(operations, list):
            return _json_error("operations must be a list", 400)

        try:
            project, payload = await run_project_io(
                _commit_registered_write,
                request,
                "POST /sonder-editor/project/{project_id}/queue/mutations",
                lambda queue_project: _apply_queue_mutation_operations(queue_project, operations),
            )
        except FileNotFoundError as e:
            return _json_error(str(e), 404)
        except ProjectMutationRequestError as exc:
            return _mutation_json_error(exc)

        _remember_request_project(request, project)
        return web.json_response(payload)

    # -----------------------------------------------------------------------
    # Sonder Controls
    # -----------------------------------------------------------------------

    @routes.post("/sonder-editor/controls/describe")
    async def api_describe_controls(request: web.Request) -> web.Response:
        """Describe the Sonder Control Relay's bindings and notes in an API prompt.

        Reads the posted graph only, never a project, so it is outside the
        change-certificate contract. Parsing and describing run off the event
        loop.
        """
        limit = CONTROLS_DESCRIBE_MAX_BYTES
        if request.content_length is not None and request.content_length > limit:
            return _json_error("The prompt is too large to describe.", 413)
        chunks, total = [], 0
        async for chunk in request.content.iter_chunked(1024 * 1024):
            total += len(chunk)
            if total > limit:
                return _json_error("The prompt is too large to describe.", 413)
            chunks.append(chunk)
        try:
            payload = await asyncio.to_thread(_describe_controls_body, b"".join(chunks))
        except _ControlsRequestError as exc:
            return _json_error(str(exc), 400)
        except Exception:
            logger.exception("Describing Sonder Controls failed")
            return _json_error("The controls could not be described.", 500)
        # Validated changes may include long STRING values. Encoding belongs on
        # the same worker boundary as parsing/coercion, never the heartbeat loop.
        encoded = await asyncio.to_thread(lambda: json.dumps(payload).encode("utf-8"))
        return web.Response(body=encoded, content_type="application/json")

    # -----------------------------------------------------------------------
    # Sonder App (SDK mode): status, templates, sessions (server/sdk_routes.py)
    # -----------------------------------------------------------------------

    async def _sdk_locate_project(folder: str) -> str:
        """A project folder name to its directory, or "". Reads no project.

        SDK mode names projects by folder, the editor's `project` choice: so only a
        folder the editor would list (a linked one only while links are trusted).
        """
        try:
            token = _safe_route_token(folder, "project")
        except ValueError:
            return ""

        def locate() -> str:
            base_dir = _configured_base_dir()
            if not base_dir:
                return ""
            project_dir = _project_dir_under_base(base_dir, token)
            if not _path_within(base_dir, project_dir) or not os.path.isfile(os.path.join(project_dir, "project.json")):
                return ""
            if not external_links.is_enabled() and external_links.is_reparse_child(base_dir, token):
                return ""
            return project_dir

        return await asyncio.to_thread(locate)

    async def _sdk_resolve_project(folder: str) -> tuple[str, list]:
        """The directory and the event aliases, or ("", [])."""
        project_dir = await _sdk_locate_project(folder)
        if not project_dir:
            return "", []
        project = await run_project_io(load_project, project_dir)
        return project_dir, project_event_aliases(project)

    async def _sdk_pending_jobs(project_dir: str) -> int:
        """Sonder queue jobs still waiting. They record no workflow: each renders with
        the workflow whose Generate takes it, so takes already generating may take
        some first."""
        project = await run_project_io(load_project, project_dir)
        return sum(1 for job in project.generation_queue if (job.status or "pending").lower() == "pending")

    # Run registration and observed run outputs (Output Views plumbing).
    try:
        from .run_output_routes import register_run_output_routes

        register_run_output_routes(routes)
    except Exception:
        logger.exception("Run output routes unavailable")

    # Optional feature: an import failure in the SDK modules must not take the
    # editor's other routes down with it.
    try:
        from .sdk_routes import register_sdk_routes

        register_sdk_routes(
            routes,
            resolve_project=_sdk_resolve_project,
            locate_project=_sdk_locate_project,
            pending_jobs=_sdk_pending_jobs,
            remember_event_loop=remember_event_loop,
            projects_dir=_configured_base_dir,
            app=app,
        )
    except Exception:
        logger.exception("Sonder App (SDK) routes unavailable")
    try:
        from .launcher_routes import register_launcher_routes

        register_launcher_routes(routes, projects_dir=_configured_base_dir,
                                 project_dir_for_folder=_project_dir_for_folder)
        # The proxy worker re-resolves every job the way project routes resolve folders.
        proxy_media.configure(_project_dir_for_folder)
    except Exception:
        logger.exception("Sonder Launcher routes unavailable")

    # -----------------------------------------------------------------------
    # WebSocket stub
    # -----------------------------------------------------------------------

    @routes.get("/sonder-editor/ws")
    async def api_websocket(request: web.Request) -> web.StreamResponse:
        if not _same_origin_request(request):
            return _cross_origin_blocked_response(request)
        remember_event_loop()
        if request.query.get("role") == "page":
            # The page's cutoff channel (Run Marks the Cutoff): page-scoped, no project
            # subscription, heartbeat on; the project sockets below keep their settings.
            from . import session_registry as _tab_bindings

            return await cutoff_channel.serve_page(request, _resolve_cutoff_project, _tab_bindings)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # SwarmUI's ComfyBackendDirect proxy needs a Comfy-style sid to close cleanly.
        await ws.send_json({"type": "status", "data": {"sid": uuid.uuid4().hex}})
        subscribed_project_id = str(request.query.get("project_id") or "")
        host_registration: dict[str, str] | None = None

        async def clear_host_registration() -> None:
            nonlocal host_registration
            if not host_registration:
                return
            await unregister_canvas_host(
                host_registration.get("project_id", ""),
                host_registration.get("source_node_id", ""),
                host_registration.get("session_id", ""),
                host_id=host_registration.get("host_id", ""),
            )
            host_registration = None

        def depart_host() -> None:
            # The canvas is leaving on purpose; unregister after a short grace
            # so a graph reconfigure that re-registers it does not flash its tab.
            nonlocal host_registration
            if not host_registration:
                return
            task = asyncio.create_task(unregister_departed_canvas_host(
                host_registration.get("project_id", ""),
                host_registration.get("source_node_id", ""),
                host_registration.get("session_id", ""),
                host_id=host_registration.get("host_id", ""),
            ))
            _DEPARTURE_TASKS.add(task)
            task.add_done_callback(_DEPARTURE_TASKS.discard)
            host_registration = None

        if subscribed_project_id:
            await subscribe(subscribed_project_id, ws)
            await ws.send_json({"type": "subscribed", "project_id": subscribed_project_id})

        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        message_type = data.get("type", "unknown")
                        if message_type == "subscribe":
                            next_project_id = str(data.get("project_id") or "")
                            source_node_id = str(data.get("source_node_id") or "")
                            host_id = str(data.get("host_id") or "")
                            same_host = bool(host_registration and data.get("role") == "canvas_host"
                                and next_project_id == host_registration.get("project_id")
                                and (host_id or source_node_id) == host_registration.get("host_id")
                                and str(data.get("session_id") or "") == host_registration.get("session_id"))
                            if not same_host:
                                await clear_host_registration()
                            if subscribed_project_id:
                                await unsubscribe(subscribed_project_id, ws)
                            subscribed_project_id = next_project_id
                            if subscribed_project_id:
                                await subscribe(subscribed_project_id, ws)

                            response = {"type": "subscribed", "project_id": subscribed_project_id,
                                        # Only this socket reads it: its own tag, for echo checks.
                                        "session_tag": session_tag(data.get("session_id"))}
                            if subscribed_project_id and data.get("role") == "canvas_host":
                                session_id = str(data.get("session_id") or "")
                                host_result = await register_canvas_host(
                                    subscribed_project_id,
                                    source_node_id,
                                    session_id,
                                    str(data.get("workflow_id") or ""),
                                    str(data.get("workflow_label") or ""),
                                    host_id=host_id,
                                    workflow_info=data.get("workflow") if isinstance(data.get("workflow"), dict) else None,
                                )
                                host_registration = {
                                    "project_id": subscribed_project_id,
                                    "host_id": host_result.get("host_id") or host_id,
                                    "source_node_id": source_node_id,
                                    "session_id": session_id,
                                }
                                response.update({
                                    "host_id": host_result.get("host_id") or host_id,
                                    "source_node_id": host_result.get("source_node_id") or source_node_id,
                                    "host": host_result.get("host"),
                                    "canvas_host_connected": host_result.get("canvas_host_connected", False),
                                })
                            elif subscribed_project_id and (host_id or source_node_id):
                                host = await get_canvas_host(subscribed_project_id, source_node_id, host_id=host_id)
                                response.update({
                                    "host_id": host.get("host_id") if host else host_id or source_node_id,
                                    "source_node_id": host.get("source_node_id") if host else source_node_id,
                                    "host": host,
                                    "canvas_host_connected": bool(host),
                                })
                            await ws.send_json(response)
                        elif message_type == "host_heartbeat":
                            if host_registration:
                                host_result = await refresh_canvas_host(
                                    host_registration.get("project_id", ""),
                                    host_registration.get("host_id", ""),
                                    host_registration.get("source_node_id", ""),
                                    host_registration.get("session_id", ""),
                                )
                                await ws.send_json({
                                    "type": "host_heartbeat",
                                    "ok": host_result.get("ok", False),
                                    "project_id": host_registration.get("project_id", ""),
                                    "host_id": host_registration.get("host_id", ""),
                                })
                            else:
                                await ws.send_json({"type": "host_heartbeat", "ok": False, "code": "no_canvas_host"})
                        elif message_type == "unregister_host":
                            # The canvas is leaving on purpose (node removed, project
                            # or workflow switched); its tab must not wait for the TTL.
                            depart_host()
                        else:
                            await ws.send_json({"type": "ack", "received": message_type})
                    except json.JSONDecodeError:
                        await ws.send_json({"type": "error", "message": "Invalid JSON"})
                elif msg.type == web.WSMsgType.ERROR:
                    logger.error("WebSocket error: %s", ws.exception())
        finally:
            # A transport loss is not a canvas lifetime change. The existing
            # host TTL and HTTP fallback heartbeats own its liveness; keeping
            # registration here lets pending Controls requests survive an outage.
            # Deliberate departures unregister: an explicit unregister_host or a
            # subscription switch above, or the browser's 1001 "going away"
            # close when the canvas page reloads, navigates or closes.
            if ws.close_code == WSCloseCode.GOING_AWAY:
                depart_host()
            if subscribed_project_id:
                await unsubscribe(subscribed_project_id, ws)
        return ws
