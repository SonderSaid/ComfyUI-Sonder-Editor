"""The page channel of Run Marks the Cutoff: ``/sonder-editor/ws?role=page``.

One page-scoped WebSocket per page, owned by the page's cutoff check (Part 1.2), apart
from the per-controller project sockets: it must outlive Exit, controller teardown and
project switches. It carries no project subscription. Everything it decides lives in
`sdk_runs`; this module is transport.

**Liveness** (refinement 1). ``heartbeat=20`` makes aiohttp ping the browser, whose
network stack answers even in a throttled tab. The browser does not notice a
server-side close, so the server also sends ``cutoff_ping`` every 10 s; a page whose
last ping is older than 30 s reconnects. The close code decides how long a page is
kept: 1001 is the going-away window, anything else the 90 s grace
(`sdk_runs.cutoff_channel_closed`).

**Page to server.** Every message but the hello carries ``seq``, a per-page sequence
number, and is answered with ``cutoff_ack {seq, result}``. Numbers are taken in order:
a duplicate (``seq`` at or below the last acknowledged) is acknowledged and dropped, one
past the next is answered ``gap`` and not taken, and a message that failed to apply is
answered ``error`` and its number given back, so the page resends from the last
acknowledged. Messages before a hello are refused. A second hello on one socket closes
the first identity's connection (into its grace) before it opens the new one.

* ``cutoff_hello {page_id, resume?, open_sent: [ids], surface?}`` (``canvas``, ``tab``
  or ``app``, for the overlap notice's words; Part 2.5) → ``cutoff_ready {page_id,
  resume, ids, incarnation, outcomes, seq, live}``. A wrong resume secret starts a new page
  identity. ``seq`` is the last message acknowledged, so the page resends the rest.
* ``cutoff_refill`` → ``cutoff_ids {ids}`` (16 at a time).
* ``cutoff_items {submission, kind?, items: [{id, kind, label, project, state, scope?,
  category?}]}``. ``kind: "sdk"`` is a Sonder App Generate's (its children bind by
  index); ``scope: "session"`` marks an App session write its Generate waits for.
  Each item's ``project`` is resolved to a canonical project directory off the lock,
  by the routes' own resolver; an item that does not resolve holds every Editor of
  the submission. A list that cannot be taken whole (not a list, over 512 items, an
  entry without a UUID id) fails the submission: answered ``malformed``.
* ``cutoff_state {id, state, writes?, label?}`` (``writes``: a unit's write count when it
  ends ``sent_ended``; ``noop_ended`` is the page's verified no-op; ``label``: the gesture
  kind a mounted tab sends with each item it opens), ``cutoff_release {submission}``,
  ``cutoff_posted {submission, prompt_id | null}``.
* **A mounted tab** (Phase 1b.2): ``cutoff_bind {project_id, host_id, session_id}`` on
  every ``cutoff_ready`` and after a re-home, checked by `session_registry` against the
  host's tab owner (``ok``, or why not); ``cutoff_unbind {project_id, host_id,
  session_id}`` once a released or displaced tab has nothing unsettled;
  ``cutoff_join {submission, items}``, an invited page's list, resolved as
  ``cutoff_items`` is (``ok``, ``not_invited``, ``malformed``).

**Server to page.** ``cutoff_ping``; ``cutoff_outcome {id, outcome, code}``;
``cutoff_wait {submission, prompt_id, left, kinds: {label: n}, text}``; ``cutoff_failed {submission,
prompt_id, reason}``; ``cutoff_join_ask {submission, project_id, host_id}`` and
``cutoff_join_cancel {submission}`` (Phase 1b.2); ``cutoff_bound {submission,
projects}`` once a run's projects resolved (also when that is none) and
``cutoff_pinned {submission, projects, failed?}`` once one of them is pinned, or could not
be (Phase 2, Parts 2.3 and 2.4; ``projects`` are the names the page may know the project
by: folder name and ids); ``cutoff_ended {submission}`` once it is released or
abandoned (Part 2.4). All go to the run's page and its invited tabs, which hold their
later edits until then. ``cutoff_overlap {submission, prompt_id, kinds}``, to the run's
page only: what others saved after Run that is in its pin (Part 2.5;
`sdk_runs.cutoff_note_overlap`). Outcomes, asks, bound, pinned and overlap are restated
on resume, not acknowledged; ``cutoff_ready.live`` lists the resumed page's live submissions.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

from aiohttp import web

from . import project_commit_journal, sdk_runs
from .run_cutoff import canonical_dir

logger = logging.getLogger(__name__)

HEARTBEAT_SEC = 20.0
PING_EVERY_SEC = 10.0
# Distinct project names resolved for one item list; the rest stay unresolved.
MAX_PROJECTS_PER_LIST = 32
MAX_MESSAGE_BYTES = 512 * 1024

_EVENT_TYPES = {"outcome": "cutoff_outcome", "wait": "cutoff_wait", "failed": "cutoff_failed",
                "join_ask": "cutoff_join_ask", "join_cancel": "cutoff_join_cancel",
                "bound": "cutoff_bound", "pinned": "cutoff_pinned", "ended": "cutoff_ended",
                "overlap": "cutoff_overlap"}


def _event_message(event: dict[str, Any]) -> dict[str, Any] | None:
    message_type = _EVENT_TYPES.get(str(event.get("type") or ""))
    if message_type is None:
        return None
    if message_type == "cutoff_outcome":
        return {"type": message_type, "id": event.get("id", ""), "outcome": event.get("outcome", ""),
                "code": event.get("code", "")}
    if message_type in ("cutoff_join_cancel", "cutoff_ended"):
        return {"type": message_type, "submission": event.get("submission", "")}
    if message_type in ("cutoff_bound", "cutoff_pinned"):
        message = {"type": message_type, "submission": event.get("submission", ""),
                   "projects": [str(name) for name in event.get("projects") or ()]}
        if message_type == "cutoff_pinned" and event.get("failed"):
            message["failed"] = str(event.get("failed"))
        return message
    if message_type == "cutoff_overlap":
        return {"type": message_type, "submission": event.get("submission", ""),
                "prompt_id": event.get("prompt_id", ""),
                "kinds": [str(kind) for kind in event.get("kinds") or ()]}
    if message_type == "cutoff_join_ask":
        return {"type": message_type, "submission": event.get("submission", ""),
                "project_id": event.get("project_id", ""), "host_id": event.get("host_id", "")}
    if message_type == "cutoff_wait":
        kinds = event.get("kinds") if isinstance(event.get("kinds"), dict) else {}
        return {"type": message_type, "submission": event.get("submission", ""),
                "prompt_id": event.get("prompt_id", ""), "left": event.get("left"),
                "kinds": {str(kind): int(count) for kind, count in kinds.items()
                          if isinstance(count, int) and not isinstance(count, bool)},
                "text": str(event.get("text") or "")}
    return {"type": message_type, "submission": event.get("submission", ""),
            "prompt_id": event.get("prompt_id", ""), "reason": event.get("reason", "")}


async def resolve_items(items: Any, resolve: Callable[[str], Awaitable[str | None]]) -> list[Any] | None:
    """The page's items with ``project_dir`` set: the canonical directory of the project
    each names, or ``""`` when it does not resolve (the item then holds every Editor).

    Nothing is dropped here: a non-list answers None, an entry that is not an object
    stays as it came, and one entry past the per-submission bound is kept, so
    `sdk_runs.cutoff_items` sees the list is malformed and fails it (audit H-2).
    """
    if not isinstance(items, list):
        return None
    names: dict[str, str] = {}
    resolved: list[Any] = []
    for raw in items[:sdk_runs.CUTOFF_MAX_ITEMS_PER_SUBMISSION + 1]:
        if not isinstance(raw, dict):
            resolved.append(None)
            continue
        project = str(raw.get("project") or "")[:256]
        if project and project not in names and len(names) < MAX_PROJECTS_PER_LIST:
            try:
                directory = await resolve(project)
            except Exception:
                logger.debug("Could not resolve a cutoff item's project", exc_info=True)
                directory = None
            names[project] = canonical_dir(directory) if directory else ""
        entry = {"id": raw.get("id"), "kind": raw.get("kind"), "label": raw.get("label"),
                 "state": raw.get("state"), "project": project,
                 "project_dir": names.get(project, "")}
        if "writes" in raw:
            # A unit listed `sent_ended` names its write count (R8); the store bounds it.
            entry["writes"] = raw.get("writes")
        if raw.get("scope") == "session":
            # A Sonder App session write (Controls, a workflow switch): its Generate
            # waits for it before building (Part 1.4 R3). The node read is unchanged.
            entry["scope"] = "session"
            entry["category"] = raw.get("category")
        resolved.append(entry)
    return resolved


async def serve_page(request: web.Request, resolve: Callable[[str], Awaitable[str | None]],
                     tabs: Any = None) -> web.WebSocketResponse:
    """Serve one page's cutoff channel until it closes.

    ``resolve(project)`` answers a project id's directory, or None, off the event loop.
    ``tabs`` binds and unbinds mounted tab pages (`session_registry`; Phase 1b.2): its
    ``bind_tab_page(project_id, host_id, session_id, page_id, project_dir)`` and
    ``unbind_tab_page(project_id, host_id, session_id, page_id)`` are awaited.
    """
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT_SEC, max_msg_size=MAX_MESSAGE_BYTES)
    await ws.prepare(request)
    loop = asyncio.get_running_loop()
    outbox: asyncio.Queue = asyncio.Queue()
    state: dict[str, Any] = {"page_id": "", "conn": None}

    def listener(event: dict[str, Any]) -> None:
        # Any thread: hand the event to this socket's loop.
        if not state["page_id"] or event.get("page_id") != state["page_id"]:
            return
        message = _event_message(event)
        if message is not None:
            try:
                loop.call_soon_threadsafe(outbox.put_nowait, message)
            except RuntimeError:
                pass  # the loop closed

    async def sender() -> None:
        while True:
            message = await outbox.get()
            if ws.closed:
                return
            try:
                await ws.send_json(message)
            except (ConnectionResetError, RuntimeError):
                return

    async def pinger() -> None:
        while not ws.closed:
            await asyncio.sleep(PING_EVERY_SEC)
            outbox.put_nowait({"type": "cutoff_ping"})

    remove_listener = sdk_runs.add_cutoff_listener(listener)
    sender_task = asyncio.create_task(sender())
    pinger_task = asyncio.create_task(pinger())
    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            try:
                reply = await _handle(data, state, resolve, tabs)
            except Exception:
                logger.exception("Cutoff channel message failed")
                reply = None
            for message in reply or ():
                outbox.put_nowait(message)
    finally:
        remove_listener()
        pinger_task.cancel()
        sender_task.cancel()
        if state["page_id"]:
            sdk_runs.cutoff_channel_closed(state["page_id"], ws.close_code, state["conn"])
    return ws


async def _handle(data: dict[str, Any], state: dict[str, Any],
                  resolve: Callable[[str], Awaitable[str | None]], tabs: Any = None) -> list[dict[str, Any]]:
    message_type = str(data.get("type") or "")
    if message_type == "cutoff_hello":
        if state["page_id"]:
            # One socket, one identity at a time: the previous one enters its grace, as
            # if its socket had closed, so it can still end (audit M-3).
            sdk_runs.cutoff_channel_closed(state["page_id"], None, state["conn"])
        answer = sdk_runs.cutoff_hello(data.get("page_id"), data.get("resume"), data.get("open_sent") or (),
                                       surface=data.get("surface"))
        state["page_id"], state["conn"] = answer["page_id"], answer["conn"]
        ready = [{"type": "cutoff_ready", "page_id": answer["page_id"], "resume": answer["resume"],
                  "ids": answer["ids"], "incarnation": answer["incarnation"], "outcomes": answer["outcomes"],
                  "seq": answer["seq"], "resumed": answer["resumed"],
                  "live": list(answer.get("live") or ())}]
        # Asks the page has not answered (Phase 1b.2), then its runs' bound projects
        # and pins (Part 2.3), after its ready.
        restated = list(answer.get("asks") or ()) + list(answer.get("pins") or ())
        return ready + [message for message in map(_event_message, restated) if message]
    page_id = state["page_id"]
    if not page_id:
        return [{"type": "cutoff_error", "code": "no_hello"}]
    seq = data.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return [{"type": "cutoff_ack", "seq": seq, "result": "invalid_seq"}]
    items = None
    project_dir = ""
    baseline = None
    if message_type in ("cutoff_items", "cutoff_join"):
        # The run's overlap baseline (Part 2.5): before the resolve below awaits, so an
        # edit another writer saves meanwhile is seen.
        baseline = project_commit_journal.baseline()
        # Resolved before the sequence number is taken: the resolve awaits, and a
        # message is accepted only once it can be applied whole.
        items = await resolve_items(data.get("items"), resolve)
    elif message_type == "cutoff_bind":
        project_dir = (await resolve_items([{"id": "", "project": data.get("project_id")}], resolve) or [{}])[0]
        project_dir = str((project_dir or {}).get("project_dir") or "")
    taken = sdk_runs.cutoff_accept_seq(page_id, seq)
    if taken != sdk_runs.SEQ_OK:
        return [{"type": "cutoff_ack", "seq": seq, "result": taken}]
    try:
        if message_type in ("cutoff_bind", "cutoff_unbind"):
            result = await _bind(message_type, data, page_id, project_dir, tabs)
            return [{"type": "cutoff_ack", "seq": seq, "result": result}]
        return _apply(message_type, data, page_id, seq, items, baseline)
    except Exception:
        # Not applied: give the number back so the resend is taken (audit L-2).
        sdk_runs.cutoff_rewind_seq(page_id, seq)
        logger.exception("Cutoff channel message failed")
        return [{"type": "cutoff_ack", "seq": seq, "result": "error"}]


async def _bind(message_type: str, data: dict[str, Any], page_id: str, project_dir: str, tabs: Any) -> str:
    """A mounted tab's page binds to (or lets go of) its host (Phase 1b.2)."""
    if tabs is None:
        return "ignored"
    project_id = str(data.get("project_id") or "")[:256]
    host_id = str(data.get("host_id") or "")[:256]
    session_id = str(data.get("session_id") or "")[:256]
    if message_type == "cutoff_bind":
        return await tabs.bind_tab_page(project_id, host_id, session_id, page_id, project_dir)
    return await tabs.unbind_tab_page(project_id, host_id, session_id, page_id)


def _apply(message_type: str, data: dict[str, Any], page_id: str, seq: int, items: Any,
           baseline: Any = None) -> list[dict[str, Any]]:
    if message_type == "cutoff_refill":
        ack = {"type": "cutoff_ack", "seq": seq, "result": "ok"}
        return [ack, {"type": "cutoff_ids", "ids": sdk_runs.cutoff_refill(page_id)}]
    if message_type == "cutoff_items":
        result = sdk_runs.cutoff_items(page_id, data.get("submission"), items,
                                       kind="sdk" if data.get("kind") == "sdk" else "canvas",
                                       baseline=baseline)
    elif message_type == "cutoff_state":
        result = "ok" if sdk_runs.cutoff_item_state(page_id, data.get("id"), data.get("state"),
                                                    data.get("writes"), data.get("label")) else "ignored"
    elif message_type == "cutoff_join":
        result = sdk_runs.cutoff_join(page_id, data.get("submission"), items, baseline=baseline)
    elif message_type == "cutoff_release":
        result = "ok" if sdk_runs.cutoff_release_submission(page_id, data.get("submission")) else "ignored"
    elif message_type == "cutoff_posted":
        result = "ok" if sdk_runs.cutoff_posted(page_id, data.get("submission"), data.get("prompt_id")) else "ignored"
    else:
        result = "unknown_type"
    return [{"type": "cutoff_ack", "seq": seq, "result": result}]
