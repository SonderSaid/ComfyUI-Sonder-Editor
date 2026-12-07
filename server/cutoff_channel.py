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

* ``cutoff_hello {page_id, resume?, open_sent: [ids]}`` → ``cutoff_ready {page_id,
  resume, ids, incarnation, outcomes, seq}``. A wrong resume secret starts a new page
  identity. ``seq`` is the last message acknowledged, so the page resends the rest.
* ``cutoff_refill`` → ``cutoff_ids {ids}`` (16 at a time).
* ``cutoff_items {submission, kind?, items: [{id, kind, label, project, state, scope?,
  category?}]}``. ``kind: "sdk"`` is a Sonder App Generate's (its children bind by
  index); ``scope: "session"`` marks an App session write its Generate waits for.
  Each item's ``project`` is resolved to a canonical project directory off the lock,
  by the routes' own resolver; an item that does not resolve holds every Editor of
  the submission. A list that cannot be taken whole (not a list, over 512 items, an
  entry without a UUID id) fails the submission: answered ``malformed``.
* ``cutoff_state {id, state, writes?}`` (``writes``: a unit's write count when it ends
  ``sent_ended``; ``noop_ended`` is the page's verified no-op), ``cutoff_release {submission}``,
  ``cutoff_posted {submission, prompt_id | null}``.

**Server to page.** ``cutoff_ping``; ``cutoff_outcome {id, outcome, code}``;
``cutoff_wait {submission, prompt_id, left, kinds}``; ``cutoff_failed {submission,
prompt_id, reason}``. Outcomes are restated on resume, not acknowledged.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

from aiohttp import web

from . import sdk_runs
from .run_cutoff import canonical_dir

logger = logging.getLogger(__name__)

HEARTBEAT_SEC = 20.0
PING_EVERY_SEC = 10.0
# Distinct project names resolved for one item list; the rest stay unresolved.
MAX_PROJECTS_PER_LIST = 32
MAX_MESSAGE_BYTES = 512 * 1024

_EVENT_TYPES = {"outcome": "cutoff_outcome", "wait": "cutoff_wait", "failed": "cutoff_failed"}


def _event_message(event: dict[str, Any]) -> dict[str, Any] | None:
    message_type = _EVENT_TYPES.get(str(event.get("type") or ""))
    if message_type is None:
        return None
    if message_type == "cutoff_outcome":
        return {"type": message_type, "id": event.get("id", ""), "outcome": event.get("outcome", ""),
                "code": event.get("code", "")}
    if message_type == "cutoff_wait":
        return {"type": message_type, "submission": event.get("submission", ""),
                "prompt_id": event.get("prompt_id", ""), "left": event.get("left"),
                "kinds": list(event.get("kinds") or [])}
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


async def serve_page(request: web.Request, resolve: Callable[[str], Awaitable[str | None]]) -> web.WebSocketResponse:
    """Serve one page's cutoff channel until it closes.

    ``resolve(project)`` answers a project id's directory, or None, off the event loop.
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
                reply = await _handle(data, state, resolve)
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
                  resolve: Callable[[str], Awaitable[str | None]]) -> list[dict[str, Any]]:
    message_type = str(data.get("type") or "")
    if message_type == "cutoff_hello":
        if state["page_id"]:
            # One socket, one identity at a time: the previous one enters its grace, as
            # if its socket had closed, so it can still end (audit M-3).
            sdk_runs.cutoff_channel_closed(state["page_id"], None, state["conn"])
        answer = sdk_runs.cutoff_hello(data.get("page_id"), data.get("resume"), data.get("open_sent") or ())
        state["page_id"], state["conn"] = answer["page_id"], answer["conn"]
        return [{"type": "cutoff_ready", "page_id": answer["page_id"], "resume": answer["resume"],
                 "ids": answer["ids"], "incarnation": answer["incarnation"], "outcomes": answer["outcomes"],
                 "seq": answer["seq"], "resumed": answer["resumed"]}]
    page_id = state["page_id"]
    if not page_id:
        return [{"type": "cutoff_error", "code": "no_hello"}]
    seq = data.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return [{"type": "cutoff_ack", "seq": seq, "result": "invalid_seq"}]
    items = None
    if message_type == "cutoff_items":
        # Resolved before the sequence number is taken: the resolve awaits, and a
        # message is accepted only once it can be applied whole.
        items = await resolve_items(data.get("items"), resolve)
    taken = sdk_runs.cutoff_accept_seq(page_id, seq)
    if taken != sdk_runs.SEQ_OK:
        return [{"type": "cutoff_ack", "seq": seq, "result": taken}]
    try:
        return _apply(message_type, data, page_id, seq, items)
    except Exception:
        # Not applied: give the number back so the resend is taken (audit L-2).
        sdk_runs.cutoff_rewind_seq(page_id, seq)
        logger.exception("Cutoff channel message failed")
        return [{"type": "cutoff_ack", "seq": seq, "result": "error"}]


def _apply(message_type: str, data: dict[str, Any], page_id: str, seq: int, items: Any) -> list[dict[str, Any]]:
    if message_type == "cutoff_refill":
        ack = {"type": "cutoff_ack", "seq": seq, "result": "ok"}
        return [ack, {"type": "cutoff_ids", "ids": sdk_runs.cutoff_refill(page_id)}]
    if message_type == "cutoff_items":
        result = sdk_runs.cutoff_items(page_id, data.get("submission"), items,
                                       kind="sdk" if data.get("kind") == "sdk" else "canvas")
    elif message_type == "cutoff_state":
        result = "ok" if sdk_runs.cutoff_item_state(page_id, data.get("id"), data.get("state"),
                                                    data.get("writes")) else "ignored"
    elif message_type == "cutoff_release":
        result = "ok" if sdk_runs.cutoff_release_submission(page_id, data.get("submission")) else "ignored"
    elif message_type == "cutoff_posted":
        result = "ok" if sdk_runs.cutoff_posted(page_id, data.get("submission"), data.get("prompt_id")) else "ignored"
    else:
        result = "unknown_type"
    return [{"type": "cutoff_ack", "seq": seq, "result": result}]
