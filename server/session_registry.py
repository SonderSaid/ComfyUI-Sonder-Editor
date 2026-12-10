import asyncio
import copy
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Callable

from aiohttp import web

from . import (
    control_descriptors, control_rows, control_views, project_commit_journal, sdk_runs, validation_refusal)

logger = logging.getLogger("sonder_editor")

SESSION_TTL_SECONDS = 30.0
CANVAS_HOST_TTL_SECONDS = 90.0
CANVAS_HOST_DEPARTURE_GRACE_SECONDS = 1.5
HANDOFF_TTL_SECONDS = 30.0
# How long a mounted tab's own release stays reclaimable: long enough for a reload
# on a slow disk, short enough that a tab reopened later reads the expired link.
TAB_RECLAIM_TTL_SECONDS = 120.0
TAB_RECLAIM_SECRET_CHARS = (32, 128)
ORPHAN_TTL_SECONDS = 1800.0
SWEEP_INTERVAL_SECONDS = 30.0

CONTROLS_MAX_BYTES = 512 * 1024
CONTROLS_MAX_PENDING = 32
CONTROLS_ACK_HISTORY = 128
CONTROLS_MAX_SEQ = 2 ** 53 - 1
CONTROLS_POST_ATTEMPTS = 3

_DEBUG_SESSION_ENABLED = os.environ.get("SONDER_DEBUG_SESSION", "").strip().lower() in ("1", "true", "yes", "on")

WIDGET_FIELD_NAMES = {
    "scene_id",
    "selection_start",
    "selection_end",
    "pre_context_frames",
    "post_context_frames",
    "mask_pre_offset",
    "mask_post_offset",
    "take_placement_mode",
    "take_placement_linked",
    "take_placement_muted",
    "take_fit_mode",
    "take_crop_position",
    "render_queue_active",
    "take_keep_padding",
}

HostKey = tuple[str, str]

# Host modes whose stale owner is orphaned (kept for ORPHAN_TTL_SECONDS) rather than
# released: a standalone page that a background-throttled browser tab may starve.
ORPHANING_HOST_MODES = frozenset({"tab", "sdk"})

# Set by the SDK runner: maps an SDK session's host id to its secret, or None when
# the host id is not an SDK session. Injected so this module never imports the runner.
_sdk_secret_for_host: Callable[[str], str | None] | None = None


def set_sdk_secret_resolver(resolver: Callable[[str], str | None] | None) -> None:
    global _sdk_secret_for_host
    _sdk_secret_for_host = resolver


# Set by the SDK runner: told the host id of every successful SDK claim, while the
# registry lock is held, so the runner sees a claim no later than its owner read.
_sdk_claim_listener: Callable[[str], None] | None = None


def set_sdk_claim_listener(listener: Callable[[str], None] | None) -> None:
    global _sdk_claim_listener
    _sdk_claim_listener = listener


def _sdk_secret(host_id: str) -> str | None:
    resolver = _sdk_secret_for_host
    if resolver is None:
        return None
    try:
        return resolver(host_id)
    except Exception:
        logger.exception("SDK secret resolver failed")
        return None

_sessions: dict[HostKey, dict[str, Any]] = {}
_handoffs: dict[str, dict[str, Any]] = {}
# Per host: the secret of the mounted tab that last claimed it, and what its own
# release left to restore. Set only through a valid handoff; ephemeral, never
# sent to any page. `released_at` stays None while an owner exists.
_tab_reclaims: dict[HostKey, dict[str, Any]] = {}
_subscribers: dict[str, set[web.WebSocketResponse]] = defaultdict(set)
_widget_state: dict[HostKey, dict[str, Any]] = {}
_widget_sources: dict[HostKey, str] = {}
_canvas_hosts: dict[HostKey, dict[str, Any]] = {}
# Per canvas page (its instance id): the order in which any host of it was first
# and last seen (a counter: wall-clock ticks tie), and when it was last seen. A tab
# moves on its own only to a page first seen after its own page was last seen: a
# page that was already open while the tab's page reloads is not a reopen.
_page_first_seen: dict[str, int] = {}
_page_last_seen: dict[str, int] = {}
_page_seen_at: dict[str, float] = {}
_page_seen_count = 0
# Why a host's owner was last released, so a tab whose socket missed the event
# still says why (its heartbeat's `no_owner` answer carries it). Ends at the next
# claim of the host, or ORPHAN_TTL_SECONDS after the release (the sweep).
_last_release: dict[HostKey, dict[str, Any]] = {}
# Ephemeral transport only. The canvas graph owns the values. Pending requests
# survive poll/socket interruptions until the canvas acknowledges them.
_controls_relay: dict[HostKey, dict[str, Any]] = {}
# Run cutoff Phase 1b.2: the cutoff-channel pages of mounted tabs, per host key:
# page id -> {"session_id", "project_dir"}. A page binds while its tab owns the
# host; it stays (draining) after the owner leaves its session, until it says it
# has nothing unsettled (`unbind_tab_page`) or its channel is gone. The cutoff
# store reads a copy (`_sync_tab_host_locked`): a run's `put` cannot take `_lock`.
_tab_pages: dict[HostKey, dict[str, dict[str, Any]]] = {}
# Per host key: the tab session whose bound page went away (closed, crashed,
# discarded). Its owner stays active until its heartbeat goes stale, but no page of
# it will bind again: a run does not wait for it (what it left unsaved is a
# lost-edits record). Ends when that session binds again or another owns the key.
_tab_gone_sessions: dict[HostKey, str] = {}
# Run cutoff Phase 1b.3. Per host key: a counter bumped by every change of the shared
# widget state (`rev`), never reset while the process lives, so a canvas applies the
# tab's values in order and a mounted run names the values it needs. And the last
# Controls outcomes the canvas published (request id -> {"rejected": [...]}), kept
# apart from the relay state: `_clear_controls_locked` runs on every new canvas
# session, and a run must not read an applied change as unknown after it. Moved with
# the tab on a re-home; dropped with the owner's final release.
_widget_revs: dict[HostKey, int] = {}
# Revisions restart with the process: pages compare this to know (audit M2).
WIDGET_REV_EPOCH = uuid.uuid4().hex[:16]
_controls_confirmed: dict[HostKey, dict[str, dict[str, Any]]] = {}
CONTROLS_CONFIRMED_MAX = 64
_debug_events: deque[dict[str, Any]] = deque(maxlen=120)
_diag_events: deque[dict[str, Any]] = deque(maxlen=2048)
_diag_boot: dict[str, Any] | None = None
_lock = asyncio.Lock()
_event_loop: asyncio.AbstractEventLoop | None = None
_sweeper_task: asyncio.Task | None = None


if _DEBUG_SESSION_ENABLED:
    _diag_boot = {
        "kind": "boot",
        "t_wall": time.time() * 1000.0,
        "t_mono": time.monotonic() * 1000.0,
        "build_marker": "backend",
        "session_ttl": SESSION_TTL_SECONDS,
        "canvas_host_ttl": CANVAS_HOST_TTL_SECONDS,
        "orphan_ttl": ORPHAN_TTL_SECONDS,
        "sweep_interval": SWEEP_INTERVAL_SECONDS,
    }
    _diag_events.append(dict(_diag_boot))


def remember_event_loop(loop: asyncio.AbstractEventLoop | None = None) -> None:
    global _event_loop, _sweeper_task
    try:
        active_loop = loop or asyncio.get_running_loop()
    except RuntimeError:
        return
    _event_loop = active_loop
    if active_loop.is_running() and (_sweeper_task is None or _sweeper_task.done()):
        _sweeper_task = active_loop.create_task(_sweep_loop())


def _now() -> float:
    return time.time()


def _clean_id(value: str | None) -> str:
    return str(value or "").strip()


def _resolve_host_id(host_id: str | None = "", source_node_id: str | None = "") -> str:
    return _clean_id(host_id) or _clean_id(source_node_id)


def _host_key(project_id: str, host_id: str | None = "", source_node_id: str | None = "") -> HostKey:
    return _clean_id(project_id), _resolve_host_id(host_id, source_node_id)


def _clean_widget_values(values: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(values, dict):
        return {}
    return {str(name): value for name, value in values.items() if str(name) in WIDGET_FIELD_NAMES}


# What a canvas page says about the workflow its Editor sits in (Run cutoff Phase
# 1b.1). Ids are random page tokens, the path is the workflow's file path; all of it
# is ephemeral and public, like the host id it is part of.
_WORKFLOW_TEXT_MAX = 512
_OPEN_WORKFLOW_TABS_MAX = 64


def _clean_text(value: Any, limit: int = _WORKFLOW_TEXT_MAX) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _clean_workflow_info(info: dict[str, Any] | None) -> dict[str, Any]:
    info = info if isinstance(info, dict) else {}
    open_tabs = info.get("open_workflow_tab_ids")
    return {
        "workflow_path": _clean_text(info.get("workflow_path")),
        "canvas_instance_id": _clean_text(info.get("canvas_instance_id"), 128),
        "workflow_tab_id": _clean_text(info.get("workflow_tab_id"), 128),
        "open_workflow_tab_ids": [
            _clean_text(tab, 128) for tab in open_tabs[:_OPEN_WORKFLOW_TABS_MAX] if isinstance(tab, str) and tab
        ] if isinstance(open_tabs, list) else [],
    }


def _anchor_from_host(host: dict[str, Any] | None) -> dict[str, str]:
    """Which canvas workflow a mounted tab belongs to: taken from its canvas host."""
    if not host:
        return {}
    return {
        "root_graph_id": str(host.get("workflow_id") or ""),
        "workflow_path": str(host.get("workflow_path") or ""),
        "canvas_instance_id": str(host.get("canvas_instance_id") or ""),
        "workflow_tab_id": str(host.get("workflow_tab_id") or ""),
    }


def _workflow_name(path: str) -> str:
    name = str(path or "").replace("\\", "/").rsplit("/", 1)[-1]
    return name[:-5] if name.lower().endswith(".json") else name


def _record_debug_event(action: str, key: HostKey, **details: Any) -> None:
    _debug_events.append({
        "at": _now(),
        "action": action,
        "project_id": key[0],
        "host_id": key[1],
        **details,
    })


def _record_diag_event(kind: str, key: HostKey | None = None, **details: Any) -> None:
    if not _DEBUG_SESSION_ENABLED:
        return
    _diag_events.append({
        "t_wall": time.time() * 1000.0,
        "t_mono": time.monotonic() * 1000.0,
        "kind": kind,
        "project_id": key[0] if key else "",
        "host_id": key[1] if key else "",
        **details,
    })


def record_diag_event(kind: str, project_id: str = "", host_id: str = "", **details: Any) -> None:
    """Public emitter for diagnostic events from other server modules.

    No-op when `SONDER_DEBUG_SESSION` is disabled at module import time."""
    if not _DEBUG_SESSION_ENABLED:
        return
    key: HostKey | None = (_clean_id(project_id), _clean_id(host_id)) if (project_id or host_id) else None
    _record_diag_event(kind, key, **details)


def get_diag_state(project_id: str = "") -> dict[str, Any]:
    project_id = _clean_id(project_id)
    if project_id:
        events = [
            dict(event) for event in _diag_events
            if not event.get("project_id") or event.get("project_id") == project_id
        ]
    else:
        events = [dict(event) for event in _diag_events]
    return {
        "enabled": _DEBUG_SESSION_ENABLED,
        "boot": dict(_diag_boot) if _diag_boot else None,
        "events": events,
        "ring_size": len(_diag_events),
        "ring_max": _diag_events.maxlen,
    }


def session_tag(session_id: str | None) -> str:
    """What other pages see of a session: enough to tell sessions apart, never to
    act as one. The gates compare raw ids, so a tag opens nothing."""
    session_id = _clean_id(session_id)
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32] if session_id else ""


def _public_owner(owner: dict[str, Any] | None) -> dict[str, Any] | None:
    if not owner:
        return None
    return {
        "project_id": owner.get("project_id", ""),
        "host_id": owner.get("host_id", ""),
        "session_tag": session_tag(owner.get("session_id", "")),
        "host_mode": owner.get("host_mode", ""),
        "source_node_id": owner.get("source_node_id", ""),
        "workflow_id": owner.get("workflow_id", ""),
        "workflow_label": owner.get("workflow_label", ""),
        # A mounted tab's window name, so the canvas can focus it; no other host has one.
        "browser_instance_id": owner.get("browser_instance_id", "") if owner.get("host_mode") == "tab" else "",
        # The canvas page that opened a mounted tab (Phase 1b.1): only that page holds
        # the tab's window, so any other, a re-home's new page included, cannot raise it.
        "canvas_instance_id": owner.get("opener_instance_id")
        or (owner.get("anchor") or {}).get("canvas_instance_id", ""),
        "workflow_path": (owner.get("anchor") or {}).get("workflow_path", ""),
        "claimed_at": owner.get("claimed_at", 0.0),
        "last_seen": owner.get("last_seen", 0.0),
        "status": owner.get("status", "active") or "active",
        "orphan_expires_at": owner.get("orphan_expires_at", 0.0),
    }


def _public_host(host: dict[str, Any] | None) -> dict[str, Any] | None:
    if not host:
        return None
    return {
        "project_id": host.get("project_id", ""),
        "host_id": host.get("host_id", ""),
        "source_node_id": host.get("source_node_id", ""),
        "session_tag": session_tag(host.get("session_id", "")),
        "workflow_id": host.get("workflow_id", ""),
        "workflow_label": host.get("workflow_label", ""),
        "workflow_path": host.get("workflow_path", ""),
        "connected_at": host.get("connected_at", 0.0),
        "last_seen": host.get("last_seen", 0.0),
    }


def _is_stale(owner: dict[str, Any] | None) -> bool:
    return bool(owner) and (_now() - float(owner.get("last_seen", 0.0) or 0.0)) > SESSION_TTL_SECONDS


def _is_host_stale(host: dict[str, Any] | None) -> bool:
    return bool(host) and (_now() - float(host.get("last_seen", 0.0) or 0.0)) > CANVAS_HOST_TTL_SECONDS


def _host_gone(host: dict[str, Any] | None) -> bool:
    """For a re-home only: no canvas, a stale one, or one in its departure grace."""
    return not host or _is_host_stale(host) or bool(host.get("departing"))


def _make_owner(
    project_id: str,
    host_id: str,
    session_id: str,
    host_mode: str,
    info: dict[str, Any] | None,
) -> dict[str, Any]:
    now = _now()
    info = dict(info or {})
    return {
        "project_id": project_id,
        "host_id": host_id,
        "session_id": session_id,
        "host_mode": host_mode,
        "source_node_id": str(info.get("source_node_id") or ""),
        "workflow_id": str(info.get("workflow_id") or ""),
        "workflow_label": str(info.get("workflow_label") or ""),
        "browser_instance_id": str(info.get("browser_instance_id") or ""),
        "claimed_at": now,
        "last_seen": now,
        "status": "active",
        "orphan_expires_at": 0.0,
    }


def _make_host(
    project_id: str,
    host_id: str,
    source_node_id: str,
    session_id: str,
    workflow_id: str = "",
    workflow_label: str = "",
    workflow_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = _now()
    return {
        "project_id": _clean_id(project_id),
        "host_id": _clean_id(host_id),
        "source_node_id": _clean_id(source_node_id),
        "session_id": _clean_id(session_id),
        "workflow_id": str(workflow_id or ""),
        "workflow_label": str(workflow_label or ""),
        **_clean_workflow_info(workflow_info),
        "connected_at": now,
        "last_seen": now,
    }


def _session_changed_event(key: HostKey, owner: dict[str, Any] | None, reason: str = "") -> dict[str, Any]:
    event = {
        "type": "session_changed",
        "project_id": key[0],
        "host_id": key[1],
        "owner": _public_owner(owner),
    }
    if reason:
        event["reason"] = reason
    return event


def _host_presence_event(key: HostKey, host: dict[str, Any] | None) -> dict[str, Any]:
    source_node_id = ""
    if host:
        source_node_id = str(host.get("source_node_id") or "")
    if not source_node_id:
        source_node_id = _widget_sources.get(key, "")
    return {
        **_controls_presence_locked(key),
        "type": "host_presence_changed",
        "project_id": key[0],
        "host_id": key[1],
        "source_node_id": source_node_id,
        "canvas_host_connected": bool(host),
        "host": _public_host(host),
    }


def _widget_state_payload(
    key: HostKey,
    session_id: str = "",
    values: dict[str, Any] | None = None,
    source_node_id: str = "",
) -> dict[str, Any]:
    state = dict(_widget_state.get(key, {}))
    host = _canvas_hosts.get(key)
    if host and _is_host_stale(host):
        host = None
    return {
        "ok": True,
        "project_id": key[0],
        "host_id": key[1],
        "source_node_id": source_node_id or _widget_sources.get(key, ""),
        # Who wrote these values, so a page can recognize its own echo.
        "source_tag": session_tag(session_id),
        "values": dict(state if values is None else values),
        "state": state,
        # Phase 1b.3: the state's revision; the canvas applies revisions in order.
        "rev": _widget_revs.get(key, 0),
        "rev_epoch": WIDGET_REV_EPOCH,
        **_controls_presence_locked(key),
        "canvas_host_connected": bool(host),
        "host": _public_host(host),
    }


def _clear_project_widget_state_locked(project_id: str, host_id: str | None = None) -> None:
    project_id = _clean_id(project_id)
    host_id = None if host_id is None else _clean_id(host_id)
    for key in list(_widget_state.keys()):
        if key[0] == project_id and (host_id is None or key[1] == host_id):
            _widget_state.pop(key, None)
            _widget_sources.pop(key, None)
            _bump_widget_rev_locked(key)


def _bump_widget_rev_locked(key: HostKey) -> int:
    _widget_revs[key] = _widget_revs.get(key, 0) + 1
    return _widget_revs[key]


def _matching_session_key_locked(project_id: str, host_id: str = "", source_node_id: str = "") -> HostKey | None:
    key = _host_key(project_id, host_id, source_node_id)
    if not key[0]:
        return None
    if key[1]:
        return key
    matches = [candidate for candidate in _sessions.keys() if candidate[0] == key[0]]
    return matches[0] if len(matches) == 1 else None


def _release_owner_locked(
    key: HostKey,
    events: list[tuple[str, dict[str, Any]]],
    *,
    clear_widget_state: bool = True,
    reason: str = "release",
) -> dict[str, Any] | None:
    owner = _sessions.get(key)
    if not owner:
        return None
    _sessions.pop(key, None)
    _tab_gone_sessions.pop(key, None)
    _sync_tab_host_locked(key)
    _clear_controls_locked(key)
    reclaim = _tab_reclaims.get(key)
    if reclaim is not None:
        if reason == "release" and owner.get("host_mode") == "tab":
            # The tab may be reloading. Its values wait here, not in the shared
            # state: a canvas's poll applies whatever that holds, so a closed
            # tab's values must not sit there for the canvas to read.
            reclaim["released_at"] = _now()
            reclaim["widget_state"] = dict(_widget_state.get(key, {}))
            reclaim["widget_source"] = _widget_sources.get(key, "")
            reclaim["anchor"] = dict(owner.get("anchor") or {})
            reclaim["opener_instance_id"] = owner.get("opener_instance_id", "")
        else:
            _tab_reclaims.pop(key, None)
    if not (_tab_reclaims.get(key) or {}).get("released_at"):
        _controls_confirmed.pop(key, None)  # nobody can reclaim what it confirmed
    if clear_widget_state:
        _clear_project_widget_state_locked(key[0], key[1])
    _last_release[key] = {"reason": reason, "at": _now()}
    _check_run_requests_locked(key, events)
    _record_debug_event(
        reason,
        key,
        session_id=owner.get("session_id", ""),
        previous_mode=owner.get("host_mode", ""),
        previous_status=owner.get("status", "active"),
    )
    _record_diag_event(
        "owner_release",
        key,
        reason=reason,
        session_id=owner.get("session_id", ""),
        previous_mode=owner.get("host_mode", ""),
        previous_status=owner.get("status", "active"),
        cleared_widget_state=clear_widget_state,
    )
    events.append((key[0], _session_changed_event(key, None, reason)))
    return owner


def _owner_elsewhere_locked(key: HostKey, session_id: str) -> HostKey | None:
    """The key a tab owner with this session moved to by a re-home, if any."""
    session_id = _clean_id(session_id)
    if not session_id:
        return None
    for other, owner in _sessions.items():
        if (other != key and other[0] == key[0] and owner.get("host_mode") == "tab"
                and owner.get("session_id") == session_id and key[1] in owner.get("former_host_ids", ())):
            return other
    return None


def _rehomed_reclaim_key_locked(key: HostKey, secret: str) -> HostKey | None:
    """The key a re-home moved this tab's owner to, when the tab claims its old key
    with its secret: the owner names the old key among its former ones, and the
    reclaim record that moved with it holds the same secret."""
    for other, owner in _sessions.items():
        if other == key or other[0] != key[0] or owner.get("host_mode") != "tab":
            continue
        if key[1] not in owner.get("former_host_ids", ()):
            continue
        reclaim = _tab_reclaims.get(other)
        if reclaim and _secrets_match(secret, reclaim.get("secret", "")):
            return other
    return None


def _set_owner_locked(key: HostKey, owner: dict[str, Any]) -> dict[str, Any]:
    """Every claim goes through here: a new owner ends the last release's reason."""
    _sessions[key] = owner
    _last_release.pop(key, None)
    if _tab_gone_sessions.get(key) not in (None, owner.get("session_id")):
        _tab_gone_sessions.pop(key, None)
    _sync_tab_host_locked(key)
    _check_run_requests_locked(key)
    return owner


def _lineage(secret: str) -> str:
    """A mounted tab's lineage: a digest of its reclaim secret, which its reloads and
    duplicates share (Phase 1b.3). Never the secret itself."""
    return hashlib.sha256(("sonder-tab-lineage:" + str(secret or "")).encode("utf-8")).hexdigest()[:32] if secret else ""


def _sync_tab_host_locked(key: HostKey) -> None:
    """Tell the cutoff store which tab pages a host has (Phase 1b.2): every bound
    page (draining when its session no longer owns the host) and whether an active
    tab owner has bound none yet, so a run waits for its bind (audit H1)."""
    owner = _sessions.get(key)
    tab_owner = owner if owner and owner.get("host_mode") == "tab" else None
    session_id = str(tab_owner.get("session_id") or "") if tab_owner else ""
    pages = _tab_pages.get(key) or {}
    entry_pages = {page_id: {"project_dir": info.get("project_dir", ""),
                             "draining": not session_id or info.get("session_id") != session_id}
                   for page_id, info in pages.items()}
    owner_unbound = bool(tab_owner and (tab_owner.get("status") or "active") == "active"
                         and _tab_gone_sessions.get(key) != session_id
                         and not any(not info["draining"] for info in entry_pages.values()))
    label = ""
    if tab_owner:
        label = (_workflow_name((tab_owner.get("anchor") or {}).get("workflow_path", ""))
                 or str(tab_owner.get("workflow_label") or ""))
    entry = None
    if entry_pages or owner_unbound:
        entry = {"pages": entry_pages, "owner_unbound": owner_unbound, "label": label}
    try:
        sdk_runs.cutoff_set_tab_host(key[0], key[1], entry)
    except Exception:
        logger.exception("Run cutoff: could not record a host's editor tab pages")


async def bind_tab_page(project_id: str, host_id: str, session_id: str, page_id: str, project_dir: str = "") -> str:
    """A mounted tab's cutoff-channel page binds to the host its tab owns (Phase 1b.2):
    ``ok``, or ``not_owner`` (no tab owner with this session at that key) or
    ``page_unknown`` (no live channel with that page id)."""
    key = (str(project_id or ""), str(host_id or ""))
    session_id, page_id = str(session_id or ""), str(page_id or "")
    if not key[0] or not key[1] or not session_id or not page_id:
        return "invalid"
    if not sdk_runs.cutoff_page_alive(page_id):
        return "page_unknown"
    async with _lock:
        owner = _sessions.get(key)
        if not owner or owner.get("host_mode") != "tab" or owner.get("session_id") != session_id:
            return "not_owner"
        for other_key, pages in list(_tab_pages.items()):
            if other_key != key and page_id in pages:
                pages.pop(page_id, None)  # bound at an older key: one binding per page
                if not pages:
                    _tab_pages.pop(other_key, None)
                _sync_tab_host_locked(other_key)
        pages = _tab_pages.setdefault(key, {})
        for other_id, info in list(pages.items()):
            if other_id != page_id and info.get("session_id") == session_id:
                pages.pop(other_id, None)  # the same tab's earlier channel page
        pages[page_id] = {"session_id": session_id, "project_dir": str(project_dir or "")}
        if _tab_gone_sessions.get(key) == session_id:
            _tab_gone_sessions.pop(key, None)  # the same tab came back on a new channel
        _sync_tab_host_locked(key)
    return "ok"


async def unbind_tab_page(project_id: str, host_id: str, session_id: str, page_id: str) -> str:
    """A released or displaced tab with nothing unsettled lets go of its host: ``ok``
    or ``not_bound``. Found wherever a re-home moved it."""
    session_id, page_id = str(session_id or ""), str(page_id or "")
    async with _lock:
        for key, pages in list(_tab_pages.items()):
            info = pages.get(page_id)
            if info is None or info.get("session_id") != session_id:
                continue
            pages.pop(page_id, None)
            if not pages:
                _tab_pages.pop(key, None)
            _sync_tab_host_locked(key)
            return "ok"
    return "not_bound"


async def _drop_gone_tab_page(page_id: str) -> None:
    async with _lock:
        for key, pages in list(_tab_pages.items()):
            info = pages.pop(page_id, None)
            if info is not None:
                if not pages:
                    _tab_pages.pop(key, None)
                owner = _sessions.get(key)
                if owner and owner.get("session_id") == info.get("session_id"):
                    _tab_gone_sessions[key] = str(info.get("session_id") or "")
                _sync_tab_host_locked(key)


def _on_cutoff_page_gone(page_id: str) -> None:
    """Told by the cutoff store, under its lock and from any thread: only schedules."""
    loop = _event_loop
    if loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(_drop_gone_tab_page(page_id)))
    except RuntimeError:
        pass


sdk_runs.add_page_gone_listener(_on_cutoff_page_gone)


def _orphan_owner_locked(key: HostKey, owner: dict[str, Any], events: list[tuple[str, dict[str, Any]]]) -> None:
    last_seen = float(owner.get("last_seen", 0.0) or 0.0)
    owner["status"] = "orphaned"
    owner["orphan_expires_at"] = _now() + ORPHAN_TTL_SECONDS
    _sync_tab_host_locked(key)
    _record_debug_event(
        "orphan",
        key,
        session_id=owner.get("session_id", ""),
        host_mode=owner.get("host_mode", ""),
    )
    _record_diag_event(
        "owner_orphan",
        key,
        session_id=owner.get("session_id", ""),
        host_mode=owner.get("host_mode", ""),
        last_seen_age=_now() - last_seen,
        orphan_expires_at=owner["orphan_expires_at"],
    )
    events.append((key[0], _session_changed_event(key, owner)))


def _reactivate_owner_locked(key: HostKey, owner: dict[str, Any], events: list[tuple[str, dict[str, Any]]]) -> None:
    previous_last_seen = float(owner.get("last_seen", 0.0) or 0.0)
    owner["status"] = "active"
    owner["orphan_expires_at"] = 0.0
    owner["last_seen"] = _now()
    _sync_tab_host_locked(key)
    _record_debug_event(
        "reactivate",
        key,
        session_id=owner.get("session_id", ""),
        host_mode=owner.get("host_mode", ""),
    )
    _record_diag_event(
        "owner_reactivate",
        key,
        session_id=owner.get("session_id", ""),
        host_mode=owner.get("host_mode", ""),
        previous_last_seen_age=_now() - previous_last_seen,
    )
    events.append((key[0], _session_changed_event(key, owner)))


def _advance_owner_lifecycle_locked(key: HostKey, events: list[tuple[str, dict[str, Any]]]) -> int:
    owner = _sessions.get(key)
    if not owner:
        return 0
    status = owner.get("status", "active") or "active"
    if status == "orphaned":
        orphan_expires_at = float(owner.get("orphan_expires_at", 0.0) or 0.0)
        if orphan_expires_at and _now() >= orphan_expires_at:
            _release_owner_locked(key, events, clear_widget_state=True, reason="orphan_expired")
            return 1
        return 0
    if not _is_stale(owner):
        return 0
    if owner.get("host_mode") in ORPHANING_HOST_MODES:
        _orphan_owner_locked(key, owner, events)
    else:
        _release_owner_locked(key, events, clear_widget_state=True, reason="stale_fullscreen")
    return 1


def _evict_stale_host_locked(key: HostKey, events: list[tuple[str, dict[str, Any]]], *, trigger: str = "") -> None:
    host = _canvas_hosts.get(key)
    if host and _is_host_stale(host):
        last_seen = float(host.get("last_seen", 0.0) or 0.0)
        _canvas_hosts.pop(key, None)
        _clear_controls_locked(key)
        _record_diag_event(
            "canvas_host_evict",
            key,
            trigger=trigger or "unspecified",
            session_id=host.get("session_id", ""),
            source_node_id=host.get("source_node_id", ""),
            last_seen_age=_now() - last_seen,
            ttl=CANVAS_HOST_TTL_SECONDS,
        )
        events.append((key[0], _host_presence_event(key, None)))
        # Its tab may belong to a canvas that registered while this one lingered.
        _rehome_tab_projects_locked(events, trigger="evict")


async def _emit_events(events: list[tuple[str, dict[str, Any]]]) -> None:
    for project_id, event in events:
        await broadcast_project_event(project_id, event)


def _schedule_events(events: list[tuple[str, dict[str, Any]]]) -> None:
    for project_id, event in events:
        schedule_project_event(project_id, event)


def _secrets_match(given: str, expected: str) -> bool:
    # Bytes: compare_digest raises on text with non-ASCII characters, and these
    # values come straight from a request.
    return hmac.compare_digest(str(given or "").encode("utf-8"), str(expected or "").encode("utf-8"))


def _clean_reclaim_secret(value: Any) -> str:
    low, high = TAB_RECLAIM_SECRET_CHARS
    return value if isinstance(value, str) and low <= len(value) <= high else ""


def _drop_expired_reclaims_locked() -> None:
    now = _now()
    for key, reclaim in list(_tab_reclaims.items()):
        released_at = reclaim.get("released_at")
        if released_at is not None and now - released_at > TAB_RECLAIM_TTL_SECONDS:
            _tab_reclaims.pop(key, None)
            if key not in _sessions:
                _controls_confirmed.pop(key, None)
            _check_run_requests_locked(key)  # the tab's reload window ended


def _reclaim_tab_locked(
    key: HostKey,
    session_id: str,
    info: dict[str, Any],
    reclaim: dict[str, Any],
    owner: dict[str, Any] | None,
    events: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """The tab that last claimed this host claims it again: a reload, or a duplicate
    of that tab. A session the tab already replaced is taken over."""
    took_over = bool(owner) and owner.get("session_id") != session_id
    if took_over or not owner:
        _clear_controls_locked(key)
    if reclaim.get("widget_state"):
        # Anything the canvas published or seeded during the window is newer.
        _widget_state[key] = {**reclaim["widget_state"], **_widget_state.get(key, {})}
    if reclaim.get("widget_source"):
        _widget_sources.setdefault(key, reclaim["widget_source"])
    # The tab's workflow: the live canvas's, else what the tab held before.
    anchor = (_anchor_from_host(_canvas_hosts.get(key)) or (owner or {}).get("anchor")
              or reclaim.get("anchor") or {})
    opener = ((owner or {}).get("opener_instance_id") or reclaim.get("opener_instance_id")
              or anchor.get("canvas_instance_id", ""))
    former = list((owner or {}).get("former_host_ids") or ())
    if reclaim.get("widget_state"):
        _bump_widget_rev_locked(key)
    reclaim.update(released_at=None, widget_state=None, widget_source="", anchor=None, opener_instance_id="")
    _set_owner_locked(key, {**_make_owner(key[0], key[1], session_id, "tab", info), "anchor": dict(anchor),
                            "opener_instance_id": opener, "former_host_ids": former,
                            "lineage": _lineage(reclaim.get("secret", ""))})
    _record_debug_event("claim", key, session_id=session_id, host_mode="tab", source_node_id=info.get("source_node_id", ""))
    _record_diag_event(
        "claim_ok", key,
        source="reclaim", session_id=session_id, host_mode="tab",
        source_node_id=info.get("source_node_id", ""),
        replaced_owner=bool(owner), took_over=took_over,
    )
    event = _session_changed_event(key, _sessions[key])
    if took_over:
        event["reason"] = "taken_over"
    events.append((key[0], event))
    return {"ok": True, "owner": _public_owner(_sessions[key]), "session_tag": session_tag(session_id), "took_over": took_over}


async def claim_session(
    project_id: str,
    session_id: str,
    host_mode: str,
    info: dict[str, Any] | None = None,
    handoff_token: str = "",
    host_id: str = "",
    sdk_secret: str = "",
    reclaim_secret: Any = "",
) -> dict[str, Any]:
    project_id = _clean_id(project_id)
    session_id = _clean_id(session_id)
    host_mode = _clean_id(host_mode) or "fullscreen"
    info = dict(info or {})
    host_id = _resolve_host_id(host_id or info.get("host_id"), info.get("source_node_id"))
    if not project_id or not session_id:
        _record_diag_event("claim_reject", None, code="invalid_session", project_id=project_id, session_id=session_id)
        return {"ok": False, "code": "invalid_session", "owner": None}
    # An SDK session's host id is claimable only with its secret, whatever mode the
    # claim names; with it, the claim takes over the current owner (reload,
    # duplicated tab, Take over). The secret is tab identity, not network auth.
    expected_secret = _sdk_secret(host_id) if host_id else None
    if host_mode == "sdk" or expected_secret is not None:
        if expected_secret is None or not _secrets_match(sdk_secret, expected_secret):
            _record_diag_event("claim_reject", None, code="invalid_sdk_session", project_id=project_id, session_id=session_id, host_mode=host_mode)
            return {"ok": False, "code": "invalid_sdk_session", "owner": None}
        return await _claim_sdk_session(project_id, session_id, host_id, info)
    # A mounted tab's secret is the same kind of thing: tab identity, not network
    # auth. Sent with every tab claim, so a reload needs no second request.
    reclaim_secret = _clean_reclaim_secret(reclaim_secret) if host_mode == "tab" else ""
    if host_mode == "tab" and not handoff_token and not reclaim_secret:
        _record_diag_event("claim_reject", None, code="invalid_handoff_token", project_id=project_id, session_id=session_id, host_mode=host_mode)
        return {"ok": False, "code": "invalid_handoff", "owner": None}
    if not host_id:
        _record_diag_event("claim_reject", None, code="invalid_host", project_id=project_id, session_id=session_id, host_mode=host_mode)
        return {"ok": False, "code": "invalid_host", "owner": None}

    key = _host_key(project_id, host_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        _advance_owner_lifecycle_locked(key, events)
        _drop_expired_reclaims_locked()
        owner = _sessions.get(key)
        reclaim = _tab_reclaims.get(key)
        requested_key = key
        if reclaim_secret and not (reclaim and _secrets_match(reclaim_secret, reclaim["secret"])):
            # The tab reloaded before it heard of its own re-home: its record moved.
            moved = _rehomed_reclaim_key_locked(key, reclaim_secret)
            if moved:
                key = moved
                owner = _sessions.get(key)
                reclaim = _tab_reclaims.get(key)

        if (reclaim_secret and reclaim and _secrets_match(reclaim_secret, reclaim["secret"])
                and (not owner or owner.get("host_mode") == "tab")):
            result = _reclaim_tab_locked(key, session_id, info, reclaim, owner, events)
        elif handoff_token or host_mode == "tab":
            handoff_key = str(handoff_token or "")
            handoff = _handoffs.get(handoff_key)
            valid_handoff = (
                handoff
                and handoff.get("project_id") == project_id
                and handoff.get("host_id") == host_id
                and (_now() - float(handoff.get("created_at", 0.0) or 0.0)) <= HANDOFF_TTL_SECONDS
                and owner
                and owner.get("session_id") == handoff.get("from_session_id")
            )
            if not valid_handoff:
                _record_diag_event(
                    "claim_reject", key,
                    code="invalid_handoff", session_id=session_id, host_mode=host_mode,
                    has_handoff=bool(handoff),
                    has_owner=bool(owner),
                    owner_session_id=(owner.get("session_id", "") if owner else ""),
                )
                result = {"ok": False, "code": "invalid_handoff", "owner": _public_owner(owner)}
            else:
                _handoffs.pop(handoff_key, None)
                if owner.get("session_id") != session_id:
                    _clear_controls_locked(key)
                new_owner = _make_owner(project_id, host_id, session_id, host_mode, info)
                if host_mode == "tab":
                    # The workflow this tab belongs to, from the canvas that handed it over.
                    new_owner["anchor"] = _anchor_from_host(_canvas_hosts.get(key))
                    new_owner["opener_instance_id"] = new_owner["anchor"].get("canvas_instance_id", "")
                    # A new handoff is a new tab: another lineage (Phase 1b.3).
                    new_owner["lineage"] = _lineage(reclaim_secret)
                _set_owner_locked(key, new_owner)
                if reclaim_secret:
                    _tab_reclaims[key] = {"secret": reclaim_secret, "released_at": None, "widget_state": None,
                                          "widget_source": "", "anchor": None}
                else:
                    _tab_reclaims.pop(key, None)
                _record_debug_event("claim", key, session_id=session_id, host_mode=host_mode, source_node_id=info.get("source_node_id", ""))
                _record_diag_event(
                    "claim_ok", key,
                    source="handoff", session_id=session_id, host_mode=host_mode,
                    source_node_id=info.get("source_node_id", ""),
                )
                result = {"ok": True, "owner": _public_owner(_sessions[key]), "session_tag": session_tag(session_id)}
                events.append((project_id, _session_changed_event(key, _sessions[key])))
        elif owner and owner.get("session_id") != session_id:
            _record_debug_event("claim_locked", key, session_id=session_id, host_mode=host_mode, owner_session_id=owner.get("session_id", ""))
            _record_diag_event(
                "claim_reject", key,
                code="locked", session_id=session_id, host_mode=host_mode,
                owner_session_id=owner.get("session_id", ""),
                owner_status=owner.get("status", ""),
            )
            result = {"ok": False, "code": "locked", "owner": _public_owner(owner)}
        else:
            if not owner:
                _clear_controls_locked(key)
            _set_owner_locked(key, _make_owner(project_id, host_id, session_id, host_mode, info))
            # Another host took this one: a tab reloading now reads the refusal.
            _tab_reclaims.pop(key, None)
            _record_debug_event("claim", key, session_id=session_id, host_mode=host_mode, source_node_id=info.get("source_node_id", ""))
            _record_diag_event(
                "claim_ok", key,
                source="direct", session_id=session_id, host_mode=host_mode,
                source_node_id=info.get("source_node_id", ""),
                replaced_owner=bool(owner),
            )
            result = {"ok": True, "owner": _public_owner(_sessions[key]), "session_tag": session_tag(session_id)}
            events.append((project_id, _session_changed_event(key, _sessions[key])))
        if result.get("ok") and host_mode == "tab":
            # A tab reloading while its canvas reopened elsewhere follows it now:
            # no host event will come for it later.
            _rehome_project_locked(project_id, events, trigger="claim")
            moved_to = _owner_elsewhere_locked(key, session_id)
            if moved_to:
                result = {**result, "owner": _public_owner(_sessions[moved_to]), "host_id": moved_to[1]}
            elif key != requested_key and key in _sessions:
                result = {**result, "host_id": key[1]}

    _schedule_events(events)
    return result


async def _claim_sdk_session(project_id: str, session_id: str, host_id: str, info: dict[str, Any]) -> dict[str, Any]:
    key = _host_key(project_id, host_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        _advance_owner_lifecycle_locked(key, events)
        previous = _sessions.get(key)
        _set_owner_locked(key, _make_owner(project_id, host_id, session_id, "sdk", info))
        listener = _sdk_claim_listener
        if listener is not None:
            try:
                listener(host_id)
            except Exception:
                logger.exception("SDK claim listener failed")
        took_over = bool(previous) and previous.get("session_id") != session_id
        _record_diag_event(
            "claim_ok", key,
            source="sdk", session_id=session_id, host_mode="sdk",
            replaced_owner=bool(previous), took_over=took_over,
        )
        event = _session_changed_event(key, _sessions[key])
        if took_over:
            event["reason"] = "taken_over"
        events.append((project_id, event))
        result = {"ok": True, "owner": _public_owner(_sessions[key]), "session_tag": session_tag(session_id), "took_over": took_over}
    _schedule_events(events)
    return result


async def heartbeat_session(project_id: str, session_id: str, host_id: str = "", source_node_id: str = "") -> dict[str, Any]:
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        key = _matching_session_key_locked(project_id, host_id, source_node_id)
        if not key:
            _record_diag_event(
                "heartbeat_reject", None,
                code="invalid_host", project_id=project_id, host_id=host_id,
                source_node_id=source_node_id, session_id=session_id,
            )
            result = {"ok": False, "code": "invalid_host", "owner": None}
        else:
            owner = _sessions.get(key)
            if owner and owner.get("status") == "orphaned":
                orphan_expires_at = float(owner.get("orphan_expires_at", 0.0) or 0.0)
                if orphan_expires_at and _now() >= orphan_expires_at:
                    _release_owner_locked(key, events, clear_widget_state=True, reason="orphan_expired")
                    owner = None
            if owner and owner.get("status", "active") != "orphaned" and _is_stale(owner):
                if owner.get("host_mode") in ORPHANING_HOST_MODES and owner.get("session_id") == session_id:
                    owner["last_seen"] = _now()
                else:
                    _advance_owner_lifecycle_locked(key, events)
                    owner = _sessions.get(key)
            moved_to = _owner_elsewhere_locked(key, session_id) if not owner else None
            if moved_to:
                # This tab was re-homed under another key: it follows, it is not released.
                _record_diag_event("heartbeat_reject", key, code="rehomed", session_id=session_id, new_host_id=moved_to[1])
                result = {"ok": False, "code": "rehomed", "owner": _public_owner(_sessions[moved_to]),
                          "host_id": moved_to[1]}
            elif not owner:
                _record_diag_event("heartbeat_reject", key, code="no_owner", session_id=session_id)
                result = {"ok": False, "code": "no_owner", "owner": None,
                          "reason": (_last_release.get(key) or {}).get("reason", "")}
            elif owner.get("session_id") != session_id:
                _record_debug_event("heartbeat_locked", key, session_id=session_id, owner_session_id=owner.get("session_id", ""))
                _record_diag_event(
                    "heartbeat_reject", key,
                    code="locked", session_id=session_id,
                    owner_session_id=owner.get("session_id", ""),
                    owner_status=owner.get("status", ""),
                )
                result = {"ok": False, "code": "locked", "owner": _public_owner(owner)}
            else:
                previous_last_seen = float(owner.get("last_seen", 0.0) or 0.0)
                was_orphaned = owner.get("status") == "orphaned"
                if was_orphaned:
                    _reactivate_owner_locked(key, owner, events)
                else:
                    owner["last_seen"] = _now()
                _record_diag_event(
                    "heartbeat_ok", key,
                    session_id=session_id,
                    host_mode=owner.get("host_mode", ""),
                    reactivated_from_orphan=was_orphaned,
                    previous_last_seen_age=_now() - previous_last_seen,
                )
                result = {"ok": True, "owner": _public_owner(owner)}
    _schedule_events(events)
    return result


async def release_session(
    project_id: str,
    session_id: str,
    force: bool = False,
    host_id: str = "",
    source_node_id: str = "",
) -> dict[str, Any]:
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        key = _matching_session_key_locked(project_id, host_id, source_node_id)
        if not key:
            _record_diag_event(
                "release_reject", None,
                code="invalid_host", project_id=project_id, host_id=host_id,
                session_id=session_id, force=force,
            )
            result = {"ok": False, "code": "invalid_host", "owner": None}
        else:
            owner = _sessions.get(key)
            if not owner:
                _clear_controls_locked(key)
                if force:
                    # Force Release means that tab is finished, also during its
                    # reload window (a stale card can still send it).
                    _tab_reclaims.pop(key, None)
                _record_diag_event("release_noop", key, session_id=session_id, force=force)
                result = {"ok": True, "owner": None}
            elif not force and owner.get("session_id") != session_id:
                _record_diag_event(
                    "release_reject", key,
                    code="locked", session_id=session_id, force=force,
                    owner_session_id=owner.get("session_id", ""),
                )
                result = {"ok": False, "code": "locked", "owner": _public_owner(owner)}
            else:
                _release_owner_locked(
                    key,
                    events,
                    clear_widget_state=True,
                    reason="force_release" if force else "release",
                )
                result = {"ok": True, "owner": None}
    _schedule_events(events)
    return result


async def set_owner_workflow_label(project_id: str, host_id: str, session_id: str, label: str) -> bool:
    """Rename the workflow an owner shows (a Sonder App switch); only the current owner's."""
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        key = _matching_session_key_locked(project_id, host_id, "")
        owner = _sessions.get(key) if key else None
        if not owner or owner.get("session_id") != session_id:
            return False
        owner["workflow_label"] = str(label or "")
        events.append((key[0], _session_changed_event(key, owner)))
    _schedule_events(events)
    return True


async def get_owner(project_id: str, host_id: str = "", source_node_id: str = "") -> dict[str, Any] | None:
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        key = _matching_session_key_locked(project_id, host_id, source_node_id)
        if not key:
            result = None
        else:
            _advance_owner_lifecycle_locked(key, events)
            result = _public_owner(_sessions.get(key))
    _schedule_events(events)
    return result


async def create_handoff(project_id: str, session_id: str, host_id: str = "", source_node_id: str = "") -> dict[str, Any]:
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        key = _matching_session_key_locked(project_id, host_id, source_node_id)
        if not key:
            result = {"ok": False, "code": "invalid_host", "owner": None}
        else:
            _advance_owner_lifecycle_locked(key, events)
            owner = _sessions.get(key)
            if not owner or owner.get("session_id") != session_id:
                result = {"ok": False, "code": "not_owner", "owner": _public_owner(owner)}
            else:
                token = uuid.uuid4().hex
                _handoffs[token] = {
                    "token": token,
                    "project_id": key[0],
                    "host_id": key[1],
                    "from_session_id": session_id,
                    "created_at": _now(),
                }
                # How long the token claims: the canvas waits that long for the tab.
                result = {"ok": True, "token": token, "owner": _public_owner(owner),
                          "expires_in_ms": int(HANDOFF_TTL_SECONDS * 1000)}
    _schedule_events(events)
    return result


def _clear_controls_locked(key: HostKey) -> None:
    _controls_relay.pop(key, None)


def _new_controls_state() -> dict:
    return {"view": None, "view_seq": 0, "prompt_hash": "", "visible": False, "manage": False, "filter": "", "views": False,
            "pending": [], "outcomes": [], "publication": None}


def _controls_presence_locked(key: HostKey) -> dict:
    state = _controls_relay.get(key, {})
    owner = _sessions.get(key)
    host = _canvas_hosts.get(key)
    live = bool(owner and owner.get("host_mode") == "tab" and owner.get("status", "active") == "active"
                and not _is_stale(owner) and host and not _is_host_stale(host))
    visible = bool(state.get("visible") and live)
    # Manage is open in the tab: the canvas lists candidates, filtered here
    # first, so a large graph never publishes every widget it has.
    # A View pane or the pane picker shows in the tab: the canvas keeps its
    # describe running for the Views, whatever the panel shows.
    return {"controls_view_seq": state.get("view_seq", 0), "controls_visible": visible,
            "controls_views": bool(state.get("views") and live),
            "controls_manage": bool(visible and state.get("manage")),
            "controls_filter": state.get("filter", "") if visible and state.get("manage") else ""}


def _controls_payload_locked(key: HostKey) -> dict:
    state = _controls_relay.get(key, {})
    outcomes = state.get("outcomes", [])
    return {"ok": True, "project_id": key[0], "host_id": key[1],
            **_controls_presence_locked(key), "view": state.get("view"),
            "view_seq": state.get("view_seq", 0), "prompt_hash": state.get("prompt_hash", ""),
            "applied": [o["request_id"] for o in outcomes if not o["rejected"]],
            "rejected": [row for o in outcomes for row in o["rejected"]]}


def _controls_gate_locked(key: HostKey, session_id: str, role: str, events: list) -> str:
    if not key[0] or not key[1] or not session_id:
        return "invalid_host"
    _advance_owner_lifecycle_locked(key, events)
    _evict_stale_host_locked(key, events, trigger="controls_relay")
    host, owner = _canvas_hosts.get(key), _sessions.get(key)
    if _sdk_secret(key[1]) is not None or (owner and owner.get("host_mode") == "sdk"):
        return "invalid_host"
    if not host:
        return "canvas_host_disconnected"
    if role == "canvas":
        return "" if host.get("session_id") == session_id else "not_canvas_host"
    if not owner or owner.get("session_id") != session_id or owner.get("host_mode") != "tab":
        return "not_owner"
    return "" if owner.get("status", "active") == "active" else "session_orphaned"


def _check_publication_categories(view: dict) -> None:
    """Preset categories (Controls Modes) are optional: error views carry none."""
    if "preset_categories" not in view:
        return
    manifest = control_descriptors.control_manifest
    categories = view["preset_categories"]
    if not isinstance(categories, list) or len(categories) > manifest.MAX_PRESET_CATEGORIES:
        raise ValueError("Preset categories must be a list of at most 16.")
    for row in categories:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("name"), str)
                or not isinstance(row.get("description", ""), str)):
            raise ValueError("A category needs an id and a name.")
        choices, warnings = row.get("choices", []), row.get("warnings", [])
        if (not isinstance(choices, list) or len(choices) > manifest.MAX_PRESETS
                or not all(isinstance(choice, str) for choice in choices)):
            raise ValueError("A category's choices must be a list of ids.")
        if not isinstance(warnings, list) or not all(
                isinstance(w, dict) and isinstance(w.get("code"), str) and isinstance(w.get("message"), str) for w in warnings):
            raise ValueError("A category's warnings must be a list of messages.")


def _prepare_control_publication(body: Any) -> dict:
    """Validate/copy the wire snapshot off the loop; never retain caller objects."""
    if not isinstance(body, dict):
        raise ValueError("The publication must be an object.")
    seq, prompt_hash = body.get("view_seq"), body.get("prompt_hash")
    if isinstance(seq, bool) or not isinstance(seq, int) or not 1 <= seq <= CONTROLS_MAX_SEQ:
        raise ValueError("view_seq must be a positive safe integer.")
    if not isinstance(prompt_hash, str) or not 1 <= len(prompt_hash) <= 128:
        raise ValueError("A prompt hash is required.")
    view = body.get("view")
    if not isinstance(view, dict):
        raise ValueError("The view must be an object.")
    for name in ("bindings", "notes"):
        if not isinstance(view.get(name), list) or not all(isinstance(d, dict) for d in view[name]):
            raise ValueError(f"{name} must be a list of descriptors.")
        for descriptor in view[name]:
            identity = descriptor.get("note_id" if name == "notes" else "binding_id")
            if not isinstance(identity, str):
                raise ValueError("Descriptor identities must be text.")
            if not isinstance(descriptor.get("status"), str):
                raise ValueError("A descriptor status is required.")
            kind = descriptor.get("kind")
            if kind is not None and not isinstance(kind, str):
                raise ValueError("Descriptor kinds must be text.")
            if name == "bindings":
                if "options" in descriptor and not isinstance(descriptor["options"], (list, tuple)):
                    raise ValueError("Descriptor options must be a list.")
                if "options_truncated" in descriptor and not isinstance(descriptor["options_truncated"], bool):
                    raise ValueError("The options preview flag must be boolean.")
                if not isinstance(descriptor.get("targets", []), list):
                    raise ValueError("Descriptor targets must be a list.")
                for bound in ("min", "max"):
                    if descriptor.get(bound) is not None:
                        numeric_kind = "INT" if kind in ("INT", "SEED") else "FLOAT"
                        control_descriptors.coerce_control_value(numeric_kind, descriptor[bound])
                if kind == control_rows.ROWS_KIND:
                    control_rows.check_publication(descriptor)
    for name in ("suggestions", "candidates", "views", "view_candidates", "view_sampling_candidates"):
        if name in view and (not isinstance(view[name], list) or not all(isinstance(d, dict) for d in view[name])):
            raise ValueError(f"{name} must be a list.")
    for descriptor in view.get("views") or []:
        if not isinstance(descriptor.get("view_id"), str) or not isinstance(descriptor.get("status"), str):
            raise ValueError("A View needs an id and a status.")
        if descriptor.get("timing") is not None and not isinstance(descriptor["timing"], dict):
            raise ValueError("A View's timing must be an object.")
    if len(view.get("views") or []) > control_descriptors.control_manifest.MAX_VIEWS:
        raise ValueError("Too many Views.")
    if len(view.get("view_candidates") or []) > control_views.MAX_CANDIDATES:
        raise ValueError("Too many View candidates.")
    if len(view.get("view_sampling_candidates") or []) > control_views.MAX_CANDIDATES:
        raise ValueError("Too many sampling preview candidates.")
    for descriptor in view.get("views") or []:
        if descriptor.get("feed") not in (None, control_views.FEED_OUTPUT, control_views.FEED_SAMPLING):
            raise ValueError("A View's feed must be output or sampling.")
    if view.get("views_error") is not None and not isinstance(view["views_error"], str):
        raise ValueError("The Views error must be text.")
    _check_publication_categories(view)
    # The canvas marks a view whose describe after its writes was not adopted.
    if "view_stale" in view and not isinstance(view["view_stale"], bool):
        raise ValueError("The stale view flag must be boolean.")
    if len(view.get("candidates") or []) > control_descriptors.MAX_CANDIDATES:
        raise ValueError("Too many candidates.")
    if "candidates_truncated" in view and not isinstance(view["candidates_truncated"], bool):
        raise ValueError("The candidates flag must be boolean.")
    view = control_descriptors.json_safe(view)
    # Subgraph names are display text: a malformed map or entry is dropped,
    # never a reason to refuse the Controls.
    if "subgraph_names" in view:
        names = control_descriptors.control_manifest.read_subgraph_names(view["subgraph_names"])
        if names:
            view["subgraph_names"] = names
        else:
            del view["subgraph_names"]
    for name, field in (("bindings", "note"), ("notes", "text")):
        for descriptor in view[name]:
            text = descriptor.get(field)
            if text is not None and not isinstance(text, str):
                raise ValueError("Notes must be text.")
            if isinstance(text, str) and len(text) > control_descriptors.PANEL_NOTE_MAX_CHARS:
                descriptor[field] = text[:control_descriptors.PANEL_NOTE_MAX_CHARS]
                descriptor["note_truncated"] = True
    # A node's help is display text: an over-long one is cut and a malformed
    # one dropped, never a reason to refuse the Controls.
    for descriptor in view["bindings"]:
        fields = descriptor.get("fields") if isinstance(descriptor.get("fields"), list) else []
        for spec in [descriptor, *(f for f in fields if isinstance(f, dict))]:
            tooltip = spec.get("tooltip")
            if tooltip is None:
                continue
            if not isinstance(tooltip, str) or not tooltip:
                del spec["tooltip"]
            elif len(tooltip) > control_descriptors.CONTROL_TOOLTIP_MAX_CHARS:
                spec["tooltip"] = tooltip[:control_descriptors.CONTROL_TOOLTIP_MAX_CHARS - 1] + "…"
    applied, rejected = body.get("applied", []), body.get("rejected", [])
    if not isinstance(applied, list) or len(applied) > CONTROLS_MAX_PENDING or not all(isinstance(r, str) for r in applied):
        raise ValueError("applied must list up to 32 request ids.")
    if not isinstance(rejected, list) or len(rejected) > CONTROLS_MAX_PENDING * control_descriptors.MAX_CONTROL_CHANGES:
        raise ValueError("Too many request refusals.")
    for row in rejected:
        if not isinstance(row, dict) or not all(isinstance(row.get(n), str) for n in ("request_id", "target", "reason")):
            raise ValueError("A refusal needs a request id, target and reason.")
    return {"view": view, "view_seq": seq, "prompt_hash": prompt_hash,
            "applied": list(dict.fromkeys(applied)),
            "rejected": [{"request_id": r["request_id"], "target": r["target"], "reason": r["reason"][:500]} for r in rejected]}


async def get_controls_view(project_id: str, host_id: str) -> dict:
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        if not all(key):
            return {"ok": False, "code": "invalid_host"}
        _advance_owner_lifecycle_locked(key, events)
        _evict_stale_host_locked(key, events, trigger="get_controls_view")
        payload = _controls_payload_locked(key)
    _schedule_events(events)
    return await asyncio.to_thread(copy.deepcopy, payload)


async def publish_controls_view(project_id: str, host_id: str, session_id: str, body: Any) -> dict:
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "canvas", events)
        host_before, owner_before = _canvas_hosts.get(key), _sessions.get(key)
    _schedule_events(events)
    if code:
        return {"ok": False, "code": code}
    try:
        publication = await asyncio.to_thread(_prepare_control_publication, body)
    except (ValueError, OverflowError, TypeError, RecursionError) as exc:
        return {"ok": False, "code": "invalid_view", "error": str(exc)}
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "canvas", events)
        if not code and (_canvas_hosts.get(key) is not host_before or _sessions.get(key) is not owner_before):
            code = "host_changed"
        state = _controls_relay.get(key)
        if not code and state and publication["view_seq"] <= state["view_seq"]:
            if publication == state.get("publication"):
                result = {"ok": True, "view_seq": state["view_seq"], "duplicate": True}
            else:
                result = {"ok": False, "code": "stale_view", "view_seq": state["view_seq"]}
        elif code:
            result = {"ok": False, "code": code}
        else:
            state = state or _new_controls_state()
            pending = {r["request_id"]: r for r in state["pending"]}
            known = {o["request_id"]: o for o in state["outcomes"]}
            applied = set(publication["applied"])
            refusals = {}
            for row in publication["rejected"]:
                refusals.setdefault(row["request_id"], []).append(row)
            acknowledged = applied | set(refusals)
            invalid = applied & set(refusals) or acknowledged - pending.keys() - known.keys()
            for rid, rows in refusals.items():
                changes = pending.get(rid, {}).get("changes")
                if changes is not None and any(row["target"] not in changes for row in rows):
                    invalid.add(rid)
            for rid in acknowledged & known.keys():
                if known[rid]["rejected"] != refusals.get(rid, []):
                    invalid.add(rid)
            if invalid:
                result = {"ok": False, "code": "invalid_ack"}
            else:
                outcomes = list(state["outcomes"])
                for request in state["pending"]:
                    rid = request["request_id"]
                    if rid in acknowledged:
                        outcomes.append({"request_id": rid, "rejected": refusals.get(rid, [])})
                        # The confirmed ring (Phase 1b.3): a run's needs read it after
                        # the tab's receipts removed the outcome (`seen`).
                        ring = _controls_confirmed.setdefault(key, {})
                        ring.pop(rid, None)
                        ring[rid] = {"rejected": list(refusals.get(rid, []))}
                        while len(ring) > CONTROLS_CONFIRMED_MAX:
                            ring.pop(next(iter(ring)))
                if any(r["state"] == "pending" and any(rid in acknowledged for rid in r["needs"]["controls"])
                       for r in _run_requests.get(key, {}).values()):
                    # A waiting run needed one of these (audit L2): claim again now.
                    events.append((key[0], {"type": "run_requests_pending", "project_id": key[0],
                                           "host_id": key[1]}))
                state.update(view=publication["view"], view_seq=publication["view_seq"],
                             prompt_hash=publication["prompt_hash"], publication=publication,
                             pending=[r for r in state["pending"] if r["request_id"] not in acknowledged],
                             outcomes=outcomes)
                _controls_relay[key] = state
                result = {"ok": True, "view_seq": state["view_seq"]}
                events.append((key[0], {"type": "controls_changed", "project_id": key[0],
                                       "host_id": key[1], "view_seq": state["view_seq"]}))
    _schedule_events(events)
    return result


def _clean_control_expect(raw: Any, changes: Any) -> dict | None:
    """The tab's ``{workflow, targets}`` expectation, shape-checked. The canvas
    checks it against its fresh view (control_expectations); never this
    publication, which may trail the canvas."""
    from . import control_expectations
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"workflow", "targets"}:
        raise control_descriptors.ControlValueError("Invalid expected state.")
    workflow = raw.get("workflow", "")
    if not isinstance(workflow, str) or len(workflow) > 128:
        raise control_descriptors.ControlValueError("Invalid expected state.")
    return {"workflow": workflow, "targets": control_expectations.clean(raw.get("targets") or {}, changes)}


async def post_control_changes(project_id: str, host_id: str, session_id: str, changes: Any, *,
                               expect: Any = None) -> dict:
    try:
        expected = _clean_control_expect(expect, changes)
    except control_descriptors.ControlValueError as exc:
        return {"ok": False, "code": "invalid_change", "rejected": [{"target": "", "reason": str(exc)}]}
    # Validation runs off the loop, so a publication (often the previous edit's
    # acknowledgement) can land meanwhile. Revalidate against the newer view a
    # few times rather than refusing an edit the tab could not have avoided.
    for _attempt in range(CONTROLS_POST_ATTEMPTS):
        result = await _post_control_changes_once(project_id, host_id, session_id, changes, expected)
        if result.get("code") != "stale_view":
            return result
    return result


async def _post_control_changes_once(project_id: str, host_id: str, session_id: str, changes: Any,
                                     expected: dict | None = None) -> dict:
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "tab", events)
        state = _controls_relay.get(key)
        view = state.get("view") if state else None
        seq = state.get("view_seq", 0) if state else 0
    _schedule_events(events)
    if code:
        return {"ok": False, "code": code}
    if view is None:
        return {"ok": False, "code": "view_unavailable"}
    cleaned, rejected = await asyncio.to_thread(
        control_descriptors.validate_binding_changes, view, changes, structural="relay")
    if not rejected:
        # Structural results are internal write plans, not request grammar.
        # Forward intent for fresh canvas validation, including no-op retries.
        cleaned = {target: copy.deepcopy(changes[target]) if control_descriptors.is_structural(target)
                   else value for target, value in cleaned.items()}
    events = []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "tab", events)
        current = _controls_relay.get(key)
        if code:
            result = {"ok": False, "code": code}
        elif current is not state or current.get("view_seq") != seq:
            result = {"ok": False, "code": "stale_view"}
        elif rejected:
            result = {"ok": False, "code": "invalid_change", "rejected": rejected}
        elif (len(state["pending"]) >= CONTROLS_MAX_PENDING
              or len(state["pending"]) + len(state["outcomes"]) >= CONTROLS_ACK_HISTORY):
            # Reserve one outcome slot at enqueue. Never forget an unseen result
            # to make room: the owner confirms receipts via controls_visibility.
            result = {"ok": False, "code": "queue_full"}
        else:
            rid = uuid.uuid4().hex
            # The canvas reads this row; it only compares two rows for equality.
            state["pending"].append({"request_id": rid, "session_tag": session_tag(session_id),
                                     "view_seq": seq, "prompt_hash": state["prompt_hash"], "changes": cleaned,
                                     **({"expect": expected} if expected else {})})
            result = {"ok": True, "request_id": rid}
            events.append((key[0], {"type": "control_changes_pending", "project_id": key[0], "host_id": key[1]}))
    _schedule_events(events)
    return result


async def run_owner_gate(project_id: str, host_id: str, session_id: str, *, canvas_only: bool = False) -> tuple[str, tuple]:
    """``(code, owner)`` for run observation: the canvas host's session, or its
    active owner tab unless ``canvas_only``. ``code`` is "" when admitted.

    The same gate as the Controls relay, and like it isolation rather than a
    credential: session ids aren't broadcast, but a page can still re-register a
    host under its own id (durable rules, Route and Session Security).
    """
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "canvas", events)
        if code == "not_canvas_host" and not canvas_only:
            code = _controls_gate_locked(key, session_id, "tab", events)
    _schedule_events(events)
    return code, ("host", key[0], key[1])


# ── Run requests (mounted tab → its canvas host) ───────────────────────────
#
# The mounted tab cannot queue: only the canvas page holds the graph. It posts a
# request with its own id; the canvas claims it once and runs the branch with
# that id as the run's receipt, registered here at claim, so ComfyUI's ``put``
# binds the run to this host even if the canvas reloads before reporting. A
# retry with the same id answers the stored state; a claimed request is never
# handed out again. Same gate and bounds style as the Controls relay, its own
# lane: no view, descriptors or prompt hash.
#
# Run cutoff Phase 1b.3: a request names what it needs (`needs`): the widget
# revision the tab's values reached and every Controls change it posted that the
# canvas had not answered; and the cutoff submission its edits were sealed under
# (`cutoff`), which the server holds while the request lives. The canvas claims a
# request only once each Controls change it needs has an outcome: a rejected one
# refuses it, one the server has no record of refuses it, one still pending asks
# the canvas to run its relay (`relay_now`). The claim answers the widget state when
# the canvas's own is older than the need, and invites the canvas page into the
# tab's submission, so the run waits for both pages' edits. A request belongs to
# its tab's lineage (`_lineage`): the tab's reload keeps it, another owner refuses
# it (`owner_changed`). No deadline: it waits until the canvas takes it, the tab
# cancels it or the owner changes; a claimed request reads `unknown` only once
# the page that claimed it is gone with no run bound to it.

RUN_REQUESTS_MAX_PENDING = 4
# A follow-up of a request still waiting its turn re-sends `run_requests_pending`
# at most this often.
RUN_REQUEST_NUDGE_SEC = 5.0
# Ended rows are kept this long after they ended, for a follower's last read.
RUN_REQUESTS_RETENTION_SEC = 10 * 60
_run_requests: dict[HostKey, dict[str, dict[str, Any]]] = {}
_RUN_REQUEST_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CONTROL_REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
_RUN_TARGET_MAX_CHARS = 200
RUN_REQUEST_STATES = ("pending", "claimed", "queued", "refused", "cancelled", "unknown", "unconfirmed")


def _clean_run_needs(raw: Any) -> dict[str, Any] | None:
    """``{"widget_rev": int, "controls": [ids]}`` or None when malformed."""
    if raw is None:
        return {"widget_rev": 0, "controls": []}
    if not isinstance(raw, dict) or set(raw) - {"widget_rev", "controls"}:
        return None
    rev = raw.get("widget_rev", 0)
    if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0 or rev > CONTROLS_MAX_SEQ:
        return None
    controls = raw.get("controls", [])
    if (not isinstance(controls, list) or len(controls) > CONTROLS_ACK_HISTORY
            or not all(isinstance(rid, str) and _CONTROL_REQUEST_ID.match(rid) for rid in controls)):
        return None
    return {"widget_rev": rev, "controls": list(dict.fromkeys(controls))}


def _run_event(key: HostKey, request: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (key[0], {"type": "run_request_changed", "project_id": key[0], "host_id": key[1],
                     "request_id": request["request_id"]})


def _emit_locked(events: list | None, item: tuple[str, dict[str, Any]]) -> None:
    if events is None:
        _schedule_events([item])
    else:
        events.append(item)


def _unhold_run_request_locked(request: dict[str, Any]) -> None:
    if not request.get("held"):
        return
    request["held"] = False
    try:
        sdk_runs.cutoff_unhold(request["cutoff"])
    except Exception:
        logger.exception("Run cutoff: could not let go of a run request's edits")


def _end_run_request_locked(key: HostKey, request: dict[str, Any], outcome: dict[str, Any],
                            events: list | None) -> None:
    """A request's terminal state. Its submission is let go of, except after
    `unconfirmed`: ComfyUI may still queue that run, which must not read live."""
    request["state"], request["outcome"], request["ended"] = "done", outcome, time.time()
    if outcome.get("state") != "unconfirmed":
        _unhold_run_request_locked(request)
    _emit_locked(events, _run_event(key, request))


def _check_run_requests_locked(key: HostKey, events: list | None = None) -> None:
    """Refuse a pending request whose tab no longer owns the host (audit M5): another
    lineage or a non-tab owner holds it, or nobody does and no reload of the tab can
    still reclaim it. The tab's own reload and a re-home keep it."""
    requests = _run_requests.get(key)
    if not requests:
        return
    owner = _sessions.get(key)
    reclaim = _tab_reclaims.get(key)
    for request in requests.values():
        if request["state"] != "pending":
            continue
        lineage = request["lineage"]
        if owner is not None:
            if owner.get("host_mode") == "tab" and (
                    (lineage and owner.get("lineage") == lineage)
                    or (not lineage and owner.get("session_id") == request["session_id"])):
                continue
        elif (lineage and reclaim and reclaim.get("released_at") is not None
              and _lineage(reclaim.get("secret", "")) == lineage):
            continue
        _end_run_request_locked(key, request, {"state": "refused", "code": "owner_changed"}, events)


def _prune_run_requests_locked(key: HostKey, now: float) -> dict[str, dict[str, Any]]:
    requests = _run_requests.get(key, {})
    for rid, request in list(requests.items()):
        if request["state"] == "done" and now - request["ended"] > RUN_REQUESTS_RETENTION_SEC:
            _unhold_run_request_locked(request)  # an `unconfirmed` run's last hold
            del requests[rid]
    if not requests:
        _run_requests.pop(key, None)
    return requests


def _settle_claimed_locked(key: HostKey, request: dict[str, Any], events: list | None) -> None:
    """A claimed request becomes `queued` once its receipt is bound, and `unknown`
    once the page that claimed it is gone with nothing bound and nothing reported."""
    if request["state"] != "claimed":
        return
    receipt = sdk_runs.receipt_state(request["request_id"]) or {}
    if receipt.get("prompt_id"):
        # Bound at put: queued, whether or not the canvas lived to report it.
        _end_run_request_locked(key, request, {"state": "queued", "prompt_id": str(receipt["prompt_id"])}, events)
    elif not sdk_runs.cutoff_page_alive((request.get("claimer") or {}).get("page_id", "")):
        _end_run_request_locked(key, request, {"state": "unknown"}, events)


def _controls_needs_locked(key: HostKey, request: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """``("ok", None)``, ``("pending", None)`` or ``("refused", outcome)``."""
    confirmed = _controls_confirmed.get(key, {})
    pending = {row["request_id"] for row in (_controls_relay.get(key) or {}).get("pending", [])}
    waiting = False
    for rid in request["needs"]["controls"]:
        outcome = confirmed.get(rid)
        if outcome is not None:
            if outcome["rejected"]:
                row = outcome["rejected"][0]
                return "refused", {"state": "refused", "code": "controls_rejected",
                                   "change": {"target": row["target"], "reason": row["reason"]}}
            continue
        if rid in pending:
            waiting = True
            continue
        return "refused", {"state": "refused", "code": "controls_unknown"}
    return ("pending", None) if waiting else ("ok", None)


def _run_request_answer(key: HostKey, request: dict[str, Any], now: float, session_id: str,
                        events: list | None = None) -> dict[str, Any]:
    _settle_claimed_locked(key, request, events)
    if request["outcome"] is not None:
        answer = {"ok": True, "request_id": request["request_id"], **request["outcome"]}
        if request["session_id"] != session_id:
            # The new owner can read the run state, while the old tab's input
            # feedback belongs to the session that requested this branch.
            answer.pop("problems", None)
            answer.pop("change", None)
        else:
            if "problems" in answer:
                answer["problems"] = list(answer["problems"])
            if "change" in answer:
                answer["change"] = dict(answer["change"])
        return answer
    if request["state"] == "claimed":
        return {"ok": True, "request_id": request["request_id"], "state": "claimed"}
    # Pending: what it waits for, so the tab can say so.
    host = _canvas_hosts.get(key)
    owner = _sessions.get(key) or {}
    label = _workflow_name((owner.get("anchor") or {}).get("workflow_path", "")) or str(owner.get("workflow_label") or "")
    if not host or _host_gone(host):
        waiting = "canvas"
    elif _controls_needs_locked(key, request)[0] == "pending":
        waiting = "changes"
    else:
        waiting = "turn"
    if waiting != "canvas" and now - request.get("nudged", request["created"]) >= RUN_REQUEST_NUDGE_SEC:
        # A connected canvas that has not claimed it (its drain gave up waiting for
        # its cutoff page, or missed an event) drains again (audit L2).
        request["nudged"] = now
        _emit_locked(events, (key[0], {"type": "run_requests_pending", "project_id": key[0], "host_id": key[1]}))
    return {"ok": True, "request_id": request["request_id"], "state": "pending", "waiting": waiting,
            **({"workflow": label} if label else {})}


async def post_run_request(project_id: str, host_id: str, session_id: str, request_id: Any, target: Any,
                           needs: Any = None, cutoff: Any = None, follow: Any = False) -> dict:
    """The owner tab asks its canvas host to run one output branch (idempotent by id).

    The session that made a request reads its row whatever the owner gate says
    (audit M1): the canvas away, the tab's own owner orphaned after a sleep, or a
    duplicate of the tab that took over leave that row waiting, so the tab keeps
    following it. A follow-up (``follow``) never creates a row: one already pruned
    answers ``unknown_request`` instead of running twice (audit L5)."""
    if not isinstance(request_id, str) or not _RUN_REQUEST_ID.match(request_id):
        return {"ok": False, "code": "invalid_request"}
    if not isinstance(target, str) or not target or len(target) > _RUN_TARGET_MAX_CHARS:
        return {"ok": False, "code": "invalid_target"}
    cleaned_needs = _clean_run_needs(needs)
    if cleaned_needs is None:
        return {"ok": False, "code": "invalid_needs"}
    submission = ""
    if cutoff is not None:
        submission = cutoff.get("submission") if isinstance(cutoff, dict) else None
        if not sdk_runs.is_cutoff_id(submission):
            return {"ok": False, "code": "cutoff_not_issued"}
    key, events = _host_key(project_id, host_id), []
    now = time.time()
    clicked = project_commit_journal.baseline()
    async with _lock:
        requests = _prune_run_requests_locked(key, now)
        existing = requests.get(request_id)
        own = existing is not None and existing["session_id"] == str(session_id or "")
        code = "" if own else _controls_gate_locked(key, session_id, "tab", events)
        owner = _sessions.get(key) or {}
        if code:
            result = {"ok": False, "code": code}
        else:
            if existing is not None:
                result = (_run_request_answer(key, existing, now, session_id, events) if existing["target"] == target
                          else {"ok": False, "code": "request_conflict"})
            elif follow is True:
                result = {"ok": False, "code": "unknown_request"}
            elif sum(1 for r in requests.values() if r["state"] == "pending") >= RUN_REQUESTS_MAX_PENDING:
                result = {"ok": False, "code": "queue_full"}
            elif submission and (_tab_pages.get(key, {}).get(sdk_runs.cutoff_submission_page(submission))
                                 or {}).get("session_id") != session_id:
                # Only a submission issued to a page this tab bound: anything else
                # would read without the edits it names, or another page's.
                result = {"ok": False, "code": "cutoff_not_issued"}
            else:
                cleaned_needs["widget_rev"] = min(cleaned_needs["widget_rev"], _widget_revs.get(key, 0))
                held = bool(submission) and sdk_runs.cutoff_hold(submission)
                # With nothing pending the run's submission is the canvas's: what it
                # includes that was saved since this click is still told here (Part 2.5).
                page = "" if submission else next(
                    (page_id for page_id, info in _tab_pages.get(key, {}).items()
                     if info.get("session_id") == session_id), "")
                request = {"request_id": request_id, "target": target, "state": "pending", "outcome": None,
                           "created": now, "ended": 0.0, "claimed_at": 0.0, "session_id": session_id,
                           "lineage": str(owner.get("lineage") or ""), "cutoff": submission, "held": held,
                           "needs": cleaned_needs, "claimer": None,
                           "pressed": (page, clicked) if page else None}
                requests[request_id] = request
                _run_requests[key] = requests
                result = _run_request_answer(key, request, now, session_id, events)
                events.append((key[0], {"type": "run_requests_pending", "project_id": key[0], "host_id": key[1]}))
    _schedule_events(events)
    return result


async def claim_run_requests(project_id: str, host_id: str, session_id: str, page_id: Any = "",
                             widget_rev: Any = 0, not_applied: Any = "") -> dict:
    """The canvas host takes the oldest pending request whose Controls needs have an
    outcome, once; its id becomes a registered receipt.

    One at a time: the canvas runs requests in turn and claims again after each.
    ``page_id`` is the canvas page's cutoff page (it joins the tab's edits and is the
    claim's witness for `unknown`), ``widget_rev`` the widget revision it applied.
    ``relay_now`` lists requests waiting for a Controls change still pending: the
    canvas runs its relay and claims again; after its last try it names one in
    ``not_applied`` and that request is refused ``controls_not_applied``.
    """
    runs = sdk_runs
    key, events = _host_key(project_id, host_id), []
    now = time.time()
    rev = widget_rev if isinstance(widget_rev, int) and not isinstance(widget_rev, bool) and widget_rev >= 0 else 0
    not_applied = not_applied if isinstance(not_applied, str) else ""
    async with _lock:
        code = _controls_gate_locked(key, session_id, "canvas", events)
        if not code and not runs.cutoff_page_alive(page_id):
            code = "page_unknown"
        claimed, relay_now = [], []
        if not code:
            requests = _prune_run_requests_locked(key, now)
            _check_run_requests_locked(key, events)
            for request in sorted(requests.values(), key=lambda r: r["created"]):
                if request["state"] != "pending":
                    continue
                verdict, refusal = _controls_needs_locked(key, request)
                if verdict == "pending" and request["request_id"] == not_applied:
                    verdict, refusal = "refused", {"state": "refused", "code": "controls_not_applied"}
                if verdict == "refused":
                    _end_run_request_locked(key, request, refusal, events)
                    continue
                if verdict == "pending":
                    relay_now.append(request["request_id"])
                    continue
                if request["cutoff"]:
                    invited = runs.cutoff_invite_claimer(request["cutoff"], page_id, key[1], key[0])
                    if invited != "ok":
                        _end_run_request_locked(key, request, {"state": "refused", "code": "cutoff_lost"}, events)
                        continue
                registered, _prompt = runs.register_receipt(request["request_id"], ("host", key[0], key[1]),
                                                            purpose="branch", pressed=request["pressed"])
                if registered != runs.REGISTER_OK:
                    _end_run_request_locked(key, request, {"state": "refused", "code": registered}, events)
                    continue
                request["state"], request["claimed_at"] = "claimed", now
                request["claimer"] = {"session_id": session_id, "page_id": str(page_id), "at": now}
                row = {"request_id": request["request_id"], "target": request["target"]}
                if request["cutoff"]:
                    row["cutoff"] = {"submission": request["cutoff"]}
                if request["needs"]["widget_rev"] > rev:
                    # The canvas has not applied the values this run needs: the
                    # whole state, applied before the run serializes the graph.
                    values = dict(_widget_state.get(key, {}))
                    reclaim = _tab_reclaims.get(key) or {}
                    if (reclaim.get("released_at") is not None and reclaim.get("widget_state")
                            and request["lineage"] and _lineage(reclaim.get("secret", "")) == request["lineage"]):
                        # The tab is reloading: its values wait in the reclaim record,
                        # merged as its reclaim will merge them (audit M2).
                        values = {**reclaim["widget_state"], **values}
                    row["widget_state"] = {"rev": _widget_revs.get(key, 0), "rev_epoch": WIDGET_REV_EPOCH,
                                           "values": values}
                claimed.append(row)
                events.append(_run_event(key, request))
                break
    _schedule_events(events)
    if code:
        return {"ok": False, "code": code}
    return {"ok": True, "requests": claimed, **({"relay_now": relay_now} if relay_now and not claimed else {})}


async def report_run_request(project_id: str, host_id: str, session_id: str, request_id: Any, outcome: Any,
                             page_id: Any = "") -> dict:
    """The page that claimed a request says what became of it. Gated on that page's
    session and page only, not on a live canvas host (audit M6): an outcome learned
    before a workflow switch or a controller's end still lands."""
    key, events = _host_key(project_id, host_id), []
    if not key[0] or not key[1]:
        return {"ok": False, "code": "invalid_host"}
    if not isinstance(outcome, dict) or outcome.get("state") not in {"queued", "refused", "unconfirmed"}:
        return {"ok": False, "code": "invalid_outcome"}
    clean = {"state": outcome["state"]}
    for name in ("prompt_id", "code"):
        if isinstance(outcome.get(name), str):
            clean[name] = outcome[name][:200]
    if clean["state"] == "refused":
        problems = validation_refusal.clean_canvas_problems(outcome.get("problems"))
        if problems:
            clean["problems"] = problems
    async with _lock:
        request = _run_requests.get(key, {}).get(str(request_id or ""))
        if request is None:
            # Re-homed after the claim (Save As, a rename): the row moved with its
            # owner, while the canvas reports under the key it claimed from (audit L1).
            for other, rows in _run_requests.items():
                if other[0] == key[0] and str(request_id or "") in rows:
                    key, request = other, rows[str(request_id or "")]
                    break
        claimer = (request or {}).get("claimer") or {}
        if request is None:
            result = {"ok": False, "code": "unknown_request"}
        elif claimer.get("session_id") != str(session_id or "") or claimer.get("page_id") != str(page_id or ""):
            result = {"ok": False, "code": "not_claimer"}
        elif request["state"] == "done":
            result = {"ok": True, "already": True}  # a retry, or settled by its bound receipt
        else:
            _end_run_request_locked(key, request, clean, events)
            result = {"ok": True}
    _schedule_events(events)
    return result


async def cancel_run_request(project_id: str, host_id: str, session_id: str, request_id: Any) -> dict:
    """The owner tab cancels a request the canvas has not claimed. Once claimed,
    ComfyUI's queue controls apply (``already_claimed``)."""
    key, events = _host_key(project_id, host_id), []
    now = time.time()
    async with _lock:
        owner = _sessions.get(key)
        request = _run_requests.get(key, {}).get(str(request_id or ""))
        if not key[0] or not key[1] or not session_id:
            result = {"ok": False, "code": "invalid_host"}
        elif not owner or owner.get("host_mode") != "tab" or owner.get("session_id") != session_id:
            result = {"ok": False, "code": "not_owner"}
        elif request is None:
            result = {"ok": False, "code": "unknown_request"}
        elif request["state"] == "pending":
            _end_run_request_locked(key, request, {"state": "cancelled"}, events)
            result = _run_request_answer(key, request, now, session_id, events)
        else:
            result = {**_run_request_answer(key, request, now, session_id, events), "ok": False,
                      "code": "already_claimed" if request["state"] == "claimed" else "already_ended"}
    _schedule_events(events)
    return result


def _sweep_run_requests_locked(events: list) -> None:
    now = time.time()
    for key in list(_run_requests):
        _check_run_requests_locked(key, events)
        for request in list(_run_requests.get(key, {}).values()):
            _settle_claimed_locked(key, request, events)
        _prune_run_requests_locked(key, now)


async def get_control_changes(project_id: str, host_id: str, session_id: str) -> dict:
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "canvas", events)
        state = _controls_relay.get(key, {})
        result = {"ok": False, "code": code} if code else {
            "ok": True, "project_id": key[0], "host_id": key[1],
            **_controls_presence_locked(key), "pending": list(state.get("pending", []))}
    _schedule_events(events)
    return await asyncio.to_thread(control_descriptors.json_safe, result)


async def set_controls_visibility(project_id: str, host_id: str, session_id: str,
                                  visible: Any, seen: Any = None, manage: Any = None, filter: Any = None,
                                  views: Any = None) -> dict:
    if not isinstance(visible, bool) or (views is not None and not isinstance(views, bool)):
        return {"ok": False, "code": "invalid_visibility"}
    if manage is not None and not isinstance(manage, bool):
        return {"ok": False, "code": "invalid_visibility"}
    if filter is not None and (not isinstance(filter, str) or len(filter) > control_descriptors.FILTER_MAX_CHARS):
        return {"ok": False, "code": "invalid_visibility"}
    if seen is not None and (not isinstance(seen, list) or len(seen) > CONTROLS_ACK_HISTORY
                             or not all(isinstance(rid, str) for rid in seen)):
        return {"ok": False, "code": "invalid_receipts"}
    receipts = set(seen or [])
    key, events = _host_key(project_id, host_id), []
    async with _lock:
        code = _controls_gate_locked(key, session_id, "tab", events)
        if code:
            result = {"ok": False, "code": code}
        else:
            state = _controls_relay.setdefault(key, _new_controls_state())
            # Only terminal outcomes can be confirmed. Unknown ids and repeated
            # receipts are harmless; early receipts never remove pending writes.
            state["outcomes"] = [o for o in state["outcomes"] if o["request_id"] not in receipts]
            before = _controls_presence_locked(key)
            state["visible"] = visible
            if manage is not None:
                state["manage"] = manage
            if filter is not None:
                state["filter"] = filter
            if views is not None:
                state["views"] = views
            changed = before != _controls_presence_locked(key)
            result = {"ok": True, **_controls_presence_locked(key)}
            if changed:
                events.append((key[0], {"type": "controls_visibility_changed", "project_id": key[0],
                                       "host_id": key[1], **_controls_presence_locked(key)}))
    _schedule_events(events)
    return result


async def seed_widget_state(
    project_id: str,
    source_node_id: str,
    session_id: str = "",
    values: dict[str, Any] | None = None,
    host_id: str = "",
) -> dict[str, Any]:
    key = _host_key(project_id, host_id, source_node_id)
    cleaned = _clean_widget_values(values)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        if not key[0] or not key[1]:
            return {"ok": False, "code": "invalid_host", "values": {}, "state": {}}
        _evict_stale_host_locked(key, events, trigger="seed_widget_state")
        if source_node_id:
            _widget_sources[key] = _clean_id(source_node_id)
        owner = _sessions.get(key)
        if key in _widget_state and owner and owner.get("host_mode") == "tab":
            # A mounted tab owns these values: a canvas that (re)opens never seeds
            # over them. It reads them from this answer and applies them, so its
            # graph never holds values a later Run would serialize (Phase 1b.1).
            stored = dict(_widget_state[key])
            payload = {**_widget_state_payload(key, session_id, stored, source_node_id), "kept": True}
            _record_diag_event("widget_seed_kept", key, session_id=session_id, field_count=len(stored))
        else:
            _widget_state[key] = dict(cleaned)
            _bump_widget_rev_locked(key)
            payload = _widget_state_payload(key, session_id, cleaned, source_node_id)
            events.append((key[0], {"type": "widget_state_changed", **payload}))
    _schedule_events(events)
    return payload


async def update_widget_state(
    project_id: str,
    source_node_id: str,
    session_id: str = "",
    values: dict[str, Any] | None = None,
    host_id: str = "",
) -> dict[str, Any]:
    key = _host_key(project_id, host_id, source_node_id)
    cleaned = _clean_widget_values(values)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        if not key[0] or not key[1]:
            _record_diag_event("widget_update_reject", key, code="invalid_host", session_id=session_id)
            return {"ok": False, "code": "invalid_host", "values": {}, "state": {}}
        _advance_owner_lifecycle_locked(key, events)
        _evict_stale_host_locked(key, events, trigger="update_widget_state")
        host = _canvas_hosts.get(key)
        owner = _sessions.get(key)
        is_canvas_host_session = bool(host and session_id and host.get("session_id") == session_id)
        is_owner_session = bool(owner and session_id and owner.get("session_id") == session_id)
        if owner and not is_owner_session and not is_canvas_host_session:
            _record_diag_event(
                "widget_update_reject", key, code="locked", session_id=session_id,
                owner_session_id=owner.get("session_id", ""), owner_status=owner.get("status", ""),
            )
            result = {
                **_widget_state_payload(key, session_id, {}, source_node_id),
                "ok": False,
                "code": "locked",
                "owner": _public_owner(owner),
            }
        elif owner and is_owner_session and owner.get("status", "active") != "active":
            _record_diag_event(
                "widget_update_reject", key, code="session_orphaned", session_id=session_id,
                owner_status=owner.get("status", ""),
            )
            result = {
                **_widget_state_payload(key, session_id, {}, source_node_id),
                "ok": False,
                "code": "session_orphaned",
                "owner": _public_owner(owner),
            }
        elif owner and owner.get("host_mode") == "tab" and is_owner_session and not host:
            _record_diag_event(
                "widget_update_reject", key, code="canvas_host_disconnected", session_id=session_id,
                owner_status=owner.get("status", ""), host_mode=owner.get("host_mode", ""),
            )
            result = {
                **_widget_state_payload(key, session_id, {}, source_node_id),
                "ok": False,
                "code": "canvas_host_disconnected",
                "owner": _public_owner(owner),
            }
        elif session_id and not owner and not is_canvas_host_session and _owner_elsewhere_locked(key, session_id):
            # A publish sent under the key this tab was re-homed from: it republishes there.
            moved_to = _owner_elsewhere_locked(key, session_id)
            _record_diag_event("widget_update_reject", key, code="rehomed", session_id=session_id)
            result = {
                **_widget_state_payload(key, session_id, {}, source_node_id),
                "ok": False,
                "code": "rehomed",
                "rehomed_host_id": moved_to[1],
            }
        elif session_id and not owner and not is_canvas_host_session:
            code = "no_owner" if host else "canvas_host_disconnected"
            _record_diag_event("widget_update_reject", key, code=code, session_id=session_id, has_host=bool(host))
            result = {
                **_widget_state_payload(key, session_id, {}, source_node_id),
                "ok": False,
                "code": code,
            }
        else:
            if source_node_id:
                _widget_sources[key] = _clean_id(source_node_id)
            state = _widget_state.setdefault(key, {})
            state.update(cleaned)
            if cleaned:
                _bump_widget_rev_locked(key)
            payload = _widget_state_payload(key, session_id, cleaned, source_node_id)
            result = payload
            _record_diag_event(
                "widget_update_accept", key,
                session_id=session_id, field_count=len(cleaned),
                fields=sorted(cleaned.keys()),
                owner_session_id=(owner.get("session_id", "") if owner else ""),
                is_canvas_host_session=is_canvas_host_session,
                is_owner_session=is_owner_session,
            )
            if cleaned:
                events.append((key[0], {"type": "widget_state_changed", **payload}))
    _schedule_events(events)
    return result


async def get_widget_state(project_id: str, source_node_id: str = "", host_id: str = "") -> dict[str, Any]:
    key = _host_key(project_id, host_id, source_node_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        if not key[0] or not key[1]:
            return {"ok": False, "code": "invalid_host", "values": {}, "state": {}}
        _evict_stale_host_locked(key, events, trigger="get_widget_state")
        payload = _widget_state_payload(key, source_node_id=source_node_id)
    _schedule_events(events)
    return payload


async def clear_widget_state(project_id: str, source_node_id: str | None = None, host_id: str | None = None) -> None:
    key = _host_key(project_id, host_id or "", source_node_id or "")
    async with _lock:
        _clear_project_widget_state_locked(key[0], key[1] or None)


# ── Re-home (Run cutoff Phase 1b.1, bug C) ─────────────────────────────────
#
# A mounted tab's host key names one canvas page, one workflow tab on it and one
# node. A canvas reopened in a new browser tab gets a new page id, so a new key;
# the tab's owner moves to it when exactly one tab and exactly one canvas match:
# the same project, node and workflow (`root_graph_id`, and the same file when both
# sides know it), the tab's own canvas gone (a host in its departure grace counts as
# gone), nobody owning the new key or reloading at it, and the new page opened after
# the tab's own page was last seen, or the tab's own page itself.
# A tab whose workflow is still open on its own page, shown or not, belongs to that
# workflow and never moves into another one (bug B); a page that names no workflow
# tab (an older page after an update) never takes one. Otherwise nothing moves and
# the card offers Reconnect it, where the user's click chooses.

REHOME_FORMER_IDS_MAX = 8


def _workflow_still_open_locked(anchor: dict[str, Any]) -> bool:
    """The tab's own page is live and still has its workflow open, shown or not.
    Only the shown workflow registers a host, so any live host of that page, in any
    project, can say so. A page showing no Editor cannot, and is not asked."""
    instance = anchor.get("canvas_instance_id")
    tab_id = anchor.get("workflow_tab_id")
    if not instance or not tab_id:
        return False
    return any(host.get("canvas_instance_id") == instance
               and not _host_gone(host)
               and tab_id in (host.get("open_workflow_tab_ids") or ())
               for host in _canvas_hosts.values())


def _key_occupied_locked(key: HostKey) -> bool:
    """An owner holds the key, or the tab that last held it is reloading."""
    reclaim = _tab_reclaims.get(key)
    return key in _sessions or bool(reclaim and reclaim.get("released_at") is not None
                                    and _now() - reclaim["released_at"] <= TAB_RECLAIM_TTL_SECONDS)


def _page_opened_after_locked(host: dict[str, Any], anchor: dict[str, Any]) -> bool:
    """The host's page was first seen after the tab's own page was last seen: a
    reopen, not a page that was already open while the tab's page reloaded. The
    tab's own page qualifies too: it has said its workflow tab is closed, so the
    file shown there now was opened again."""
    instance = anchor.get("canvas_instance_id")
    if not instance or host.get("canvas_instance_id") == instance:
        return True
    first = _page_first_seen.get(str(host.get("canvas_instance_id") or ""))
    return first is not None and first > _page_last_seen.get(instance, 0)


def _note_page_seen_locked(host: dict[str, Any] | None) -> None:
    global _page_seen_count
    instance = str((host or {}).get("canvas_instance_id") or "")
    if not instance:
        return
    _page_seen_count += 1
    _page_first_seen.setdefault(instance, _page_seen_count)
    _page_last_seen[instance] = _page_seen_count
    _page_seen_at[instance] = _now()


def _prune_pages_locked() -> None:
    """Forget a page no host and no tab names any more, once it is long gone."""
    named = {str(host.get("canvas_instance_id") or "") for host in _canvas_hosts.values()}
    named |= {str((owner.get("anchor") or {}).get("canvas_instance_id") or "") for owner in _sessions.values()}
    now = _now()
    for instance, seen_at in list(_page_seen_at.items()):
        if instance not in named and now - seen_at > ORPHAN_TTL_SECONDS:
            for table in (_page_seen_at, _page_last_seen, _page_first_seen):
                table.pop(instance, None)


def _stranded_tabs_locked(host_key: HostKey) -> list[HostKey]:
    """Tab owners that could belong to this live canvas host, ignoring ties."""
    host = _canvas_hosts.get(host_key)
    if _host_gone(host) or _key_occupied_locked(host_key):
        return []
    root_graph_id = str(host.get("workflow_id") or "")
    if not root_graph_id:
        return []
    # A page that names no workflow tab (an older page still open after an update)
    # cannot say whether the tab's workflow is still open on it: it never takes one.
    if not host.get("workflow_tab_id") or not host.get("canvas_instance_id"):
        return []
    found = []
    for key, owner in _sessions.items():
        if key == host_key or key[0] != host_key[0] or owner.get("host_mode") != "tab":
            continue
        anchor = owner.get("anchor") or {}
        if (str(owner.get("source_node_id") or "") != str(host.get("source_node_id") or "")
                or anchor.get("root_graph_id") != root_graph_id
                or not _host_gone(_canvas_hosts.get(key))
                or _workflow_still_open_locked(anchor)):
            continue
        found.append(key)
    return sorted(found)


def _rehome_choice_locked(host_key: HostKey) -> HostKey | None:
    """The one tab owner this host takes on its own. A tab whose workflow file is
    known moves only to that file: a copy of the graph saved under another name is
    another workflow, which only Reconnect it may choose. The path also breaks a tie.
    Only a page opened after the tab's own page was last seen takes it: one that was
    already open (the tab's page reloading, rebuilding its graph) only offers it."""
    host = _canvas_hosts[host_key]
    candidates = [key for key in _stranded_tabs_locked(host_key)
                  if _page_opened_after_locked(host, _sessions[key].get("anchor") or {})]
    path = str(host.get("workflow_path") or "")

    def path_fits(key: HostKey) -> bool:
        anchored = str((_sessions[key].get("anchor") or {}).get("workflow_path") or "")
        return not anchored or not path or anchored == path

    candidates = [key for key in candidates if path_fits(key)]
    if len(candidates) > 1:
        candidates = [key for key in candidates
                      if path and (_sessions[key].get("anchor") or {}).get("workflow_path") == path]
    return candidates[0] if len(candidates) == 1 else None


def _move_owner_locked(old: HostKey, new: HostKey, events: list[tuple[str, dict[str, Any]]], *, trigger: str) -> None:
    """Everything a mounted tab owns moves at once: owner, reclaim record, widget
    state and source, pending run requests. The Controls relay starts fresh, as on
    any new canvas session; a pending handoff at the old key is dropped."""
    owner = _sessions.pop(old)
    host = _canvas_hosts.get(new)
    owner["host_id"] = new[1]
    owner["anchor"] = _anchor_from_host(host)
    owner["former_host_ids"] = ([old[1]] + [h for h in owner.get("former_host_ids", [])
                                            if h not in (old[1], new[1])])[:REHOME_FORMER_IDS_MAX]
    _set_owner_locked(new, owner)
    # Another tab's reload window at the new key ends: this owner holds it now.
    _tab_reclaims.pop(new, None)
    for table in (_tab_reclaims, _widget_state, _widget_sources, _run_requests, _controls_confirmed):
        if old in table:
            table[new] = table.pop(old)
    # The moved values are a new revision at the new key, above anything its canvas
    # applied there; a waiting run needs at least them (Phase 1b.3).
    _widget_revs[new] = max(_widget_revs.pop(old, 0), _widget_revs.get(new, 0)) + 1
    for request in _run_requests.get(new, {}).values():
        needs = request.get("needs")
        if request.get("state") == "pending" and isinstance(needs, dict):
            needs["widget_rev"] = max(int(needs.get("widget_rev") or 0), _widget_revs[new])
    # The tab's cutoff pages and lost-edits records follow it (Phase 1b.2).
    moved_pages = _tab_pages.pop(old, None)
    if moved_pages:
        _tab_pages.setdefault(new, {}).update(moved_pages)
    if old in _tab_gone_sessions:
        _tab_gone_sessions[new] = _tab_gone_sessions.pop(old)
    # Moved first: a run waiting for the tab's bind must follow it, not end at the
    # old key's sync.
    sdk_runs.cutoff_move_tab_host(old[1], new[1])
    _sync_tab_host_locked(old)
    _sync_tab_host_locked(new)
    _clear_controls_locked(old)
    _clear_controls_locked(new)
    _last_release.pop(old, None)
    for token, handoff in list(_handoffs.items()):
        if handoff.get("project_id") == old[0] and handoff.get("host_id") == old[1]:
            _handoffs.pop(token, None)
    _record_debug_event("rehome", new, old_host_id=old[1], trigger=trigger)
    _record_diag_event("owner_rehome", new, old_host_id=old[1], trigger=trigger,
                       session_id=owner.get("session_id", ""))
    events.append((new[0], {"type": "session_rehomed", "project_id": new[0], "old_host_id": old[1],
                            "new_host_id": new[1], "source_node_id": owner.get("source_node_id", "")}))
    events.append((new[0], _session_changed_event(new, owner)))
    events.append((new[0], _host_presence_event(new, host)))


def _rehome_project_locked(project_id: str, events: list[tuple[str, dict[str, Any]]], *, trigger: str) -> int:
    """Move every tab that exactly one live canvas takes, and that takes only it."""
    choices: dict[HostKey, list[HostKey]] = {}
    for host_key, host in list(_canvas_hosts.items()):
        if host_key[0] != project_id or _host_gone(host):
            continue
        choice = _rehome_choice_locked(host_key)
        if choice:
            choices.setdefault(choice, []).append(host_key)
    moved = 0
    for owner_key, host_keys in sorted(choices.items()):
        if len(host_keys) == 1 and owner_key in _sessions and not _key_occupied_locked(host_keys[0]):
            _move_owner_locked(owner_key, host_keys[0], events, trigger=trigger)
            moved += 1
    return moved


def _rehome_tab_projects_locked(events: list[tuple[str, dict[str, Any]]], *, trigger: str) -> int:
    """After a page lets go of a workflow (a host gone, a workflow tab closed), every
    project with a mounted tab is tried: that page's hosts in any project could have
    been what held a tab back."""
    projects = sorted({key[0] for key, owner in _sessions.items() if owner.get("host_mode") == "tab"})
    return sum(_rehome_project_locked(project_id, events, trigger=trigger) for project_id in projects)


def _refresh_anchor_locked(key: HostKey, host: dict[str, Any]) -> None:
    """A canvas re-registering its own tab's key (a rename, Save As in place) keeps
    the tab's workflow current."""
    owner = _sessions.get(key)
    if owner and owner.get("host_mode") == "tab":
        before = (owner.get("anchor") or {}).get("workflow_path", "")
        owner["anchor"] = _anchor_from_host(host)
        if owner["anchor"].get("workflow_path", "") != before:
            _sync_tab_host_locked(key)  # the tab's name in a run's wait text


async def get_stranded_tabs(project_id: str, host_id: str, source_node_id: str = "") -> list[dict[str, Any]]:
    """What the node card lists under Reconnect it: tab owners of this node and
    workflow whose canvas is gone, which the live host here could take."""
    key = _host_key(project_id, host_id, source_node_id)
    async with _lock:
        return [{
            "session_tag": session_tag(_sessions[other].get("session_id", "")),
            "workflow_label": _workflow_name((_sessions[other].get("anchor") or {}).get("workflow_path", ""))
            or _sessions[other].get("workflow_label", ""),
            "status": _sessions[other].get("status", "active"),
        } for other in _stranded_tabs_locked(key)]


async def reconnect_tab(project_id: str, host_id: str, session_id: str, owner_tag: str = "") -> dict[str, Any]:
    """Reconnect it: the live canvas host here takes the stranded tab owner the
    user chose (by its public tag), or the only one."""
    key = _host_key(project_id, host_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        _evict_stale_host_locked(key, events, trigger="reconnect_tab")
        host = _canvas_hosts.get(key)
        if not host or not session_id or host.get("session_id") != _clean_id(session_id):
            result = {"ok": False, "code": "not_canvas_host"}
        elif key in _sessions:
            result = {"ok": False, "code": "owner_exists", "owner": _public_owner(_sessions[key])}
        else:
            candidates = _stranded_tabs_locked(key)
            if owner_tag:
                candidates = [other for other in candidates
                              if _secrets_match(session_tag(_sessions[other].get("session_id", "")), owner_tag)]
            if len(candidates) != 1:
                result = {"ok": False, "code": "no_tab" if not candidates else "choose_tab"}
            else:
                _move_owner_locked(candidates[0], key, events, trigger="reconnect")
                result = {"ok": True, "owner": _public_owner(_sessions[key])}
    _schedule_events(events)
    return result


async def register_canvas_host(
    project_id: str,
    source_node_id: str,
    session_id: str,
    workflow_id: str = "",
    workflow_label: str = "",
    host_id: str = "",
    workflow_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    key = _host_key(project_id, host_id, source_node_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        if not key[0] or not key[1]:
            return {"ok": False, "code": "invalid_host", "canvas_host_connected": False}
        _evict_stale_host_locked(key, events, trigger="register_canvas_host")
        previous = _canvas_hosts.get(key)
        if previous and previous.get("session_id") != session_id:
            _clear_controls_locked(key)
        _widget_sources[key] = _clean_id(source_node_id)
        host = _make_host(key[0], key[1], source_node_id, session_id, workflow_id, workflow_label, workflow_info)
        _canvas_hosts[key] = host
        _note_page_seen_locked(host)
        _refresh_anchor_locked(key, host)
        _rehome_project_locked(key[0], events, trigger="register")
        _record_debug_event("canvas_host_register", key, session_id=session_id, source_node_id=source_node_id)
        _record_diag_event(
            "canvas_host_register", key,
            session_id=session_id,
            source_node_id=source_node_id,
            workflow_id=workflow_id,
            workflow_label=workflow_label,
        )
        event = _host_presence_event(key, host)
    events.append((key[0], event))
    _schedule_events(events)
    return {"ok": True, **event}


async def refresh_canvas_host(project_id: str, host_id: str, source_node_id: str, session_id: str = "",
                              workflow_info: dict[str, Any] | None = None) -> dict[str, Any]:
    key = _host_key(project_id, host_id, source_node_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        if not key[0] or not key[1]:
            return {"ok": False, "code": "invalid_host", "canvas_host_connected": False}
        _evict_stale_host_locked(key, events, trigger="refresh_canvas_host")
        host = _canvas_hosts.get(key)
        if not host or (session_id and host.get("session_id") != session_id):
            _record_debug_event("canvas_host_refresh_miss", key, session_id=session_id, existing_session_id=host.get("session_id", "") if host else "")
            _record_diag_event(
                "canvas_host_refresh_miss", key,
                session_id=session_id,
                existing_session_id=(host.get("session_id", "") if host else ""),
                had_host=bool(host),
            )
            result = {"ok": False, "code": "no_canvas_host", **_host_presence_event(key, host)}
        else:
            previous_last_seen = float(host.get("last_seen", 0.0) or 0.0)
            host["last_seen"] = _now()
            _note_page_seen_locked(host)
            if workflow_info is not None:
                # A rename or Save As in place changes the path; tabs open and close.
                info = _clean_workflow_info(workflow_info)
                host["workflow_path"] = info["workflow_path"] or host.get("workflow_path", "")
                closed = set(host.get("open_workflow_tab_ids") or ()) - set(info["open_workflow_tab_ids"])
                host["open_workflow_tab_ids"] = info["open_workflow_tab_ids"]
                _refresh_anchor_locked(key, host)
                if closed:
                    # A workflow tab closed on this page: its tab may belong elsewhere now.
                    _rehome_tab_projects_locked(events, trigger="workflow_closed")
            _record_diag_event(
                "canvas_host_refresh_ok", key,
                session_id=session_id,
                last_seen_age_before=_now() - previous_last_seen,
            )
            result = {"ok": True, **_host_presence_event(key, host)}
    _schedule_events(events)
    return result


async def unregister_departed_canvas_host(project_id: str, source_node_id: str, session_id: str = "",
                                          host_id: str = "") -> dict[str, Any]:
    """Unregister a canvas that left on purpose, after a short grace.

    A graph reconfigure (native Undo/Redo, a workflow reload) destroys the
    controller and registers the same host again with a new session moments
    later. Unregistering matches on session, so a re-registration within the
    grace survives and the mounted tab never flashes "Canvas not connected".
    """
    key = _host_key(project_id, host_id, source_node_id)
    async with _lock:
        host = _canvas_hosts.get(key)
        if host and (not session_id or host.get("session_id") == session_id):
            # Gone for a re-home's test already: a canvas reopened in another
            # browser tab within the grace takes this host's tab (Phase 1b.1). A page
            # opened before now was open beside this one, and only offers it.
            host["departing"] = True
            _note_page_seen_locked(host)
    await asyncio.sleep(CANVAS_HOST_DEPARTURE_GRACE_SECONDS)
    return await unregister_canvas_host(project_id, source_node_id, session_id, host_id=host_id)


async def unregister_canvas_host(project_id: str, source_node_id: str, session_id: str = "", host_id: str = "") -> dict[str, Any]:
    key = _host_key(project_id, host_id, source_node_id)
    async with _lock:
        host = _canvas_hosts.get(key)
        if host and (not session_id or host.get("session_id") == session_id):
            _canvas_hosts.pop(key, None)
            # The page was here until now: a page that registered in the meantime
            # was already open and only offers its tab.
            _note_page_seen_locked(host)
            _clear_controls_locked(key)
            _record_debug_event("canvas_host_unregister", key, session_id=session_id, source_node_id=source_node_id)
            _record_diag_event(
                "canvas_host_unregister", key,
                session_id=session_id,
                source_node_id=source_node_id,
            )
            removed = True
        else:
            _record_diag_event(
                "canvas_host_unregister_miss", key,
                session_id=session_id,
                source_node_id=source_node_id,
                had_host=bool(host),
            )
            removed = False
        event = _host_presence_event(key, None if removed else _canvas_hosts.get(key))
        events: list[tuple[str, dict[str, Any]]] = []
        if removed:
            # A canvas that registered while this one was still here takes its tab now.
            _rehome_tab_projects_locked(events, trigger="unregister")
    if removed:
        schedule_project_event(key[0], event)
    _schedule_events(events)
    return {"ok": True, **event}


async def get_canvas_host(project_id: str, source_node_id: str = "", host_id: str = "") -> dict[str, Any] | None:
    key = _host_key(project_id, host_id, source_node_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        _evict_stale_host_locked(key, events, trigger="get_canvas_host")
        result = _public_host(_canvas_hosts.get(key))
    _schedule_events(events)
    return result


async def get_project_debug_state(project_id: str, source_node_id: str = "", host_id: str = "") -> dict[str, Any]:
    project_id = _clean_id(project_id)
    requested_key = _host_key(project_id, host_id, source_node_id)
    events: list[tuple[str, dict[str, Any]]] = []
    async with _lock:
        for key in list(_canvas_hosts.keys()):
            if key[0] == project_id:
                _evict_stale_host_locked(key, events, trigger="get_project_debug_state")
        for key in list(_sessions.keys()):
            if key[0] == project_id:
                _advance_owner_lifecycle_locked(key, events)
        hosts = [
            _public_host(host)
            for key, host in sorted(_canvas_hosts.items())
            if key[0] == project_id
        ]
        owners = [
            _public_owner(owner)
            for key, owner in sorted(_sessions.items())
            if key[0] == project_id
        ]
        widget_keys = [
            {
                "project_id": key[0],
                "host_id": key[1],
                "source_node_id": _widget_sources.get(key, ""),
                "fields": sorted(_widget_state.get(key, {}).keys()),
            }
            for key in sorted(_widget_state.keys())
            if key[0] == project_id
        ]
        matching_host = _public_host(_canvas_hosts.get(requested_key))
        subscriber_count = len(_subscribers.get(project_id, set()))
        recent_events = [
            dict(event)
            for event in _debug_events
            if event.get("project_id") == project_id
        ][-20:]
    _schedule_events(events)
    return {
        "project_id": project_id,
        "requested": {
            "host_id": requested_key[1],
            "source_node_id": _clean_id(source_node_id),
        },
        "matching_host": matching_host,
        "canvas_host_connected": bool(matching_host),
        "hosts": [host for host in hosts if host],
        "owners": [owner for owner in owners if owner],
        "widget_keys": widget_keys,
        "subscriber_count": subscriber_count,
        "recent_events": recent_events,
    }


async def subscribe(project_id: str, ws: web.WebSocketResponse) -> None:
    async with _lock:
        _subscribers[project_id].add(ws)


async def unsubscribe(project_id: str, ws: web.WebSocketResponse) -> None:
    async with _lock:
        subscribers = _subscribers.get(project_id)
        if not subscribers:
            return
        subscribers.discard(ws)
        if not subscribers:
            _subscribers.pop(project_id, None)


# High-rate status events kept out of the ws_broadcast diagnostic ring, which
# would otherwise be flooded by progress and lose the events it exists to trace.
_UNRECORDED_BROADCAST_TYPES = frozenset({"generation_status", "proxy_status", "live_preview", "run_progress"})


async def broadcast_project_event(project_id: str, event: dict[str, Any]) -> None:
    async with _lock:
        subscribers = list(_subscribers.get(project_id, set()))
    # #36 diagnostic: every fan-out of a project/widget event to WS subscribers.
    # Pairs with `project_saved` events to trace writer -> broadcast -> client refresh.
    event_type = str(event.get("type", "") if isinstance(event, dict) else "")
    try:
        if event_type not in _UNRECORDED_BROADCAST_TYPES:
            record_diag_event(
                "ws_broadcast",
                project_id=project_id,
                event_type=event_type,
                subscriber_count=len(subscribers),
                event_modified_at=str(event.get("modified_at", "") if isinstance(event, dict) else ""),
            )
    except Exception:
        logger.debug("broadcast_project_event failed to emit diag event", exc_info=True)
    if not subscribers:
        return
    dead = []
    for ws in subscribers:
        try:
            if ws.closed:
                dead.append(ws)
                continue
            await ws.send_json(event)
        except Exception:
            dead.append(ws)
    if dead:
        async with _lock:
            for ws in dead:
                _subscribers.get(project_id, set()).discard(ws)


def project_event_aliases(project: Any) -> list[str]:
    """The ids a project's events go to: its canonical id and its folder name.

    Sync sockets subscribe under either, so every project event is sent to both.
    """
    canonical = str(getattr(project, "project_id", "") or "")
    project_dir = str(getattr(project, "project_dir", "") or "")
    folder = os.path.basename(os.path.normpath(project_dir)) if project_dir else ""
    return [alias for alias in dict.fromkeys((canonical, folder)) if alias]


def schedule_project_event(project_id: str, event: dict[str, Any], delay: float = 0.0) -> None:
    """Broadcast from any thread, on the server's loop; ``delay`` seconds later if given."""
    if not project_id:
        return
    loop = _event_loop
    if loop and loop.is_running():
        asyncio.run_coroutine_threadsafe(_broadcast_after(project_id, event, delay) if delay > 0
                                         else broadcast_project_event(project_id, event), loop)


async def _broadcast_after(project_id: str, event: dict[str, Any], delay: float) -> None:
    await asyncio.sleep(delay)
    await broadcast_project_event(project_id, event)


async def sweep_stale_sessions_once() -> int:
    # Gone cutoff pages are decided here too, so a closed tab's binding ends even
    # when no run is put (the store tells `_on_cutoff_page_gone`).
    try:
        sdk_runs.cutoff_sweep()
    except Exception:
        logger.exception("Run cutoff: the page sweep failed")
    events: list[tuple[str, dict[str, Any]]] = []
    evicted = 0
    sweep_started_at = time.monotonic() * 1000.0
    sessions_count = 0
    hosts_count = 0
    async with _lock:
        sessions_count = len(_sessions)
        hosts_count = len(_canvas_hosts)
        _drop_expired_reclaims_locked()
        for key, record in list(_last_release.items()):
            if _now() - float(record.get("at") or 0.0) > ORPHAN_TTL_SECONDS:
                _last_release.pop(key, None)
        for key in list(_sessions.keys()):
            evicted += _advance_owner_lifecycle_locked(key, events)
        evicted_projects: set[str] = set()
        for key, host in list(_canvas_hosts.items()):
            if not _is_host_stale(host):
                continue
            evicted_projects.add(key[0])
            last_seen = float(host.get("last_seen", 0.0) or 0.0)
            _canvas_hosts.pop(key, None)
            _clear_controls_locked(key)
            _record_diag_event(
                "canvas_host_evict",
                key,
                trigger="sweeper",
                session_id=host.get("session_id", ""),
                source_node_id=host.get("source_node_id", ""),
                last_seen_age=_now() - last_seen,
                ttl=CANVAS_HOST_TTL_SECONDS,
            )
            events.append((key[0], _host_presence_event(key, None)))
            evicted += 1
        if evicted_projects:
            _rehome_tab_projects_locked(events, trigger="sweeper")
        _prune_pages_locked()
        _sweep_run_requests_locked(events)
    if _DEBUG_SESSION_ENABLED:
        _record_diag_event(
            "sweeper_run", None,
            evicted=evicted,
            sessions_scanned=sessions_count,
            hosts_scanned=hosts_count,
            duration_ms=time.monotonic() * 1000.0 - sweep_started_at,
        )
    await _emit_events(events)
    return evicted


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        await sweep_stale_sessions_once()
