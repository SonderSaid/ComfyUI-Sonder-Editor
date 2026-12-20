"""Routes for run registration and observed run outputs (Output Views plumbing).

Canvas and mounted hosts use the project routes here; the Sonder App uses the
twins in ``sdk_routes`` (session secret), which share the response builders.
Reads are driven by ``outputs_changed`` hints and host polling, never by project
edits, so they sit outside the change-certificate contract. Media is never served
here: entries name files ComfyUI's ``/view`` serves. The one exception is a live
sampling preview (Phase 4), which exists only in memory: ``runs/live`` reads its
state and ``runs/live/{prompt_id}/bytes`` serves the newest one, driven by
``live_preview`` hints, the picker and a short poll, never by project edits.

Every read checks a file's presence on a worker thread and reports a held file
whose size or modification time changed as unavailable, never the new bytes.

Text (Plan A Phase 3): an inline text entry carries its string in memory, but no
polled read carries it (`_public_entries`): a pane asks ``runs/{prompt_id}/text``
for the one it shows, by its ``text_key`` or its hold. That route answers the kept
text, else the one in ComfyUI's history (``full=1``: history first, for a text the
kept copy cut), as ``text/plain`` that a browser never sniffs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
from typing import Any, Iterable

from aiohttp import web

from . import output_media, run_control, run_feedback, run_outputs, sampling_previews, sdk_runs, session_registry

logger = logging.getLogger("sonder_editor")

MAX_ID_CHARS = 200
MAX_EDITORS = 16
# A registration may carry the Controls authoring snapshot for its Modes capture;
# the same cap as the Controls describe route (routes.CONTROLS_DESCRIBE_MAX_BYTES).
MAX_REGISTER_BYTES = 32 * 1024 * 1024
# Modes captures run one at a time on their own worker, never on the shared default
# executor every other off-loop read uses; past a small backlog they are dropped
# (that run's receipt omits Modes), so a ComfyUI batch can't queue N describes.
MAX_MODES_BACKLOG = 4
_MODES_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="sonder-run-modes")
_MODES_TASKS: set = set()


def _capture_modes(controls: Any, prompt_id: str, key: str) -> None:
    """Capture a canvas run's Modes off the loop, after the registration replied:
    describing must never delay ownership (or a reply the canvas waits 5 s for)."""
    if not isinstance(controls, dict):
        return
    if len(_MODES_TASKS) >= MAX_MODES_BACKLOG:
        logger.info("Run Modes capture skipped: %d captures already waiting", len(_MODES_TASKS))
        return
    # A save that finds no record yet waits for this one (``modes_for_save``).
    run_feedback.capture_started(prompt_id)

    async def capture() -> None:
        loop = asyncio.get_running_loop()
        rows = await loop.run_in_executor(_MODES_EXECUTOR, run_feedback.capture_canvas_modes, controls)
        if rows is not None:
            run_feedback.note_modes(rows, prompt_id=prompt_id, key=key)

    task = asyncio.ensure_future(capture())
    _MODES_TASKS.add(task)
    task.add_done_callback(_MODES_TASKS.discard)
    # Settled however the task ends, cancelled before its first step included.
    task.add_done_callback(lambda _task: run_feedback.capture_settled(prompt_id))


async def register_body_of(request: web.Request) -> tuple[dict, bool]:
    """``(body, too_large)``: a registration body read up to the cap and parsed off
    the loop (one may carry a whole authoring snapshot)."""
    if request.content_length is not None and request.content_length > MAX_REGISTER_BYTES:
        return {}, True
    chunks, total = [], 0
    async for chunk in request.content.iter_chunked(1024 * 1024):
        total += len(chunk)
        if total > MAX_REGISTER_BYTES:
            return {}, True
        chunks.append(chunk)

    def parse() -> dict:
        try:
            body = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    return await asyncio.to_thread(parse), False


def feedback_response(owners: list) -> web.Response:
    """Run feedback records for these owners (live, and terminals still kept).
    Reaps ComfyUI's queue first, as the other run reads do."""
    _reap_removed_runs()
    return web.json_response({"ok": True, "epoch": run_feedback.EPOCH, "records": run_feedback.records_for(owners)})


def _clean_id(value: Any) -> str:
    value = str(value or "").strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return value if value and len(value) <= MAX_ID_CHARS and "\x00" not in value else ""


def _file_path(file: dict) -> str | None:
    """The file a ``/view`` descriptor names, contained the way ``/view`` contains it."""
    try:
        import folder_paths
        base = folder_paths.get_directory_by_type(file["type"])
    except Exception:
        return None
    if not base:
        return None
    base = os.path.abspath(base)
    path = os.path.abspath(os.path.join(base, file.get("subfolder") or "", file["filename"]))
    try:
        if os.path.commonpath([base, path]) != base:
            return None
    except ValueError:
        return None
    return path


def file_stat(file: dict | None) -> tuple[int, int] | None:
    """``(size, mtime_ns)`` of an entry's file, or None when it is gone. Blocking."""
    if not isinstance(file, dict):
        return None
    path = _file_path(file)
    if not path:
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_size, info.st_mtime_ns) if os.path.isfile(path) else None


def _revision(stat: tuple | None) -> str:
    """``size:mtime_ns`` as text (a nanosecond time is past 2^53 for JavaScript):
    a browser cache keyed by file and revision never shows changed bytes as
    the old file, and reuses a blob a cached rerun names again."""
    return f"{stat[0]}:{stat[1]}" if stat else ""


def _mark_available(entries: Iterable[dict]) -> None:
    for entry in entries:
        if output_media.is_inline_text(entry):
            # Showable: kept here, or read from history by the text route.
            entry["available"] = True
            entry["revision"] = ""
            continue
        stat = file_stat(entry.get("file")) if entry.get("file") is not None else None
        entry["available"] = stat is not None
        entry["revision"] = _revision(stat)


def _public_entry(entry: dict) -> dict:
    """An entry as a read answers it: an inline text's string stays out (the pane
    asks the text route for the one it shows), so a poll never carries text."""
    return {key: value for key, value in entry.items() if key != "text"} if "text" in entry else entry


def _public_entries(entries: list) -> list:
    return [_public_entry(entry) for entry in entries]


def _showable(entry: dict) -> bool:
    return entry.get("file") is not None or output_media.is_inline_text(entry)


def _reap_removed_runs() -> None:
    """End bound runs deleted or cleared from ComfyUI's queue before they started. Blocking."""
    run_outputs.reap_removed(run_outputs.queued_prompt_ids())


def _build_outputs(owners: list, workflow_id: str, sources: list[str], keep_holds: list[str] | None = None) -> dict:
    _reap_removed_runs()
    answer = run_outputs.read_outputs(owners, workflow_id, sources)
    for item in answer["sources"].values():
        if not item["result"]:
            continue
        entries = item["result"]["entries"] = _public_entries(item["result"]["entries"])
        _mark_available(entries)
        if item["state"] != "ok":
            continue
        # A published result that cannot be shown says why, instead of "ok".
        if not any(_showable(entry) for entry in entries):
            item["state"] = "unsupported"
        elif not any(entry["available"] for entry in entries):
            item["state"] = "missing_file"
    holds = []
    for hold in run_outputs.holds_for(owners, keep_holds):
        if output_media.is_inline_text(hold["entry"]):
            # Held with its text (or its key, for history): nothing on disk to change.
            same = True
        else:
            stat = file_stat(hold["entry"].get("file"))
            same = stat is not None and hold["stat"] is not None and tuple(stat) == tuple(hold["stat"])
        holds.append({
            "hold_id": hold["hold_id"], "prompt_id": hold["prompt_id"], "source": hold["source"],
            "index": hold["index"], "entry": {**_public_entry(hold["entry"]), "revision": _revision(hold["stat"]),
                                              **({"available": True} if output_media.is_inline_text(hold["entry"]) else {})},
            "run": hold["run"],
            "editor_context": hold.get("editor_context"), "fresh": hold.get("fresh"),
            "state": "ok" if same else "unavailable",
        })
    answer["holds"] = holds
    return {"ok": True, **answer}


def _history_entry(prompt_id: str) -> dict | None:
    try:
        from server import PromptServer
        history = PromptServer.instance.prompt_queue.get_history(prompt_id=prompt_id)
    except Exception:
        return None
    entry = history.get(prompt_id) if isinstance(history, dict) else None
    return entry if isinstance(entry, dict) else None


def _build_run(owners: list, prompt_id: str, workflow_id: str = "") -> dict | None:
    _reap_removed_runs()
    found = run_outputs.read_run(owners, prompt_id, workflow_id)
    if found is None:
        stone = run_outputs.tombstone_for(owners, prompt_id, workflow_id)
        entry = _history_entry(prompt_id) if stone else None
        if entry is None:
            return None
        found = run_outputs.entries_from_history(entry, stone)
    for source in found["sources"].values():
        source["entries"] = _public_entries(source["entries"])
        _mark_available(source["entries"])
    return {"ok": True, **found}


def _sources(value: str) -> list[str]:
    return [item for item in (part.strip() for part in str(value or "").split(",")) if item][:run_outputs.MAX_SOURCES_PER_READ]


def _hold_ids(value: Any) -> list[str] | None:
    """The holds a page still shows (``keep_holds``); None when it names none at all."""
    if value is None:
        return None
    items = value if isinstance(value, list) else str(value).split(",")
    return [_clean_id(item) for item in items if _clean_id(item)][:run_outputs.MAX_HOLDS_PER_OWNER * 4]


async def outputs_response(owners: list, workflow_id: str, sources: str, keep_holds: Any = None) -> web.Response:
    return web.json_response(await asyncio.to_thread(_build_outputs, owners, str(workflow_id or ""), _sources(sources),
                                                     _hold_ids(keep_holds)))


async def run_response(owners: list, prompt_id: str, workflow_id: str = "") -> web.Response:
    found = await asyncio.to_thread(_build_run, owners, str(prompt_id or ""), str(workflow_id or ""))
    if found is None:
        return web.json_response({"ok": False, "code": "unknown_run"}, status=404)
    return web.json_response(found)


async def hold_response(owners: list, owner: tuple, body: dict) -> web.Response:
    prompt_id, source, index = str(body.get("prompt_id") or ""), str(body.get("source") or ""), body.get("index")
    found = await asyncio.to_thread(run_outputs.read_run, owners, prompt_id)
    entries = ((found or {}).get("sources", {}).get(source) or {}).get("entries") or []
    entry = entries[index] if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(entries) else None
    stat = await asyncio.to_thread(file_stat, (entry or {}).get("file")) if entry else None
    code, hold_id = await asyncio.to_thread(run_outputs.hold, owners, owner, prompt_id, source, index, stat)
    if code != "ok":
        return web.json_response({"ok": False, "code": code}, status=409 if code in {"too_many", "too_large"} else 404)
    return web.json_response({"ok": True, "hold_id": hold_id})


async def cancel_response(owners: list, prompt_id: str) -> web.Response:
    prompt_id = str(prompt_id or "")
    owned = any(bound["prompt_id"] == prompt_id for bound in await asyncio.to_thread(sdk_runs.visible_bound, owners))
    if not owned:
        return web.json_response({"ok": False, "code": "unknown_run"}, status=404)
    how = await asyncio.to_thread(run_control.cancel_prompt, prompt_id)
    if how == run_control.CANCEL_UNSUPPORTED:
        return web.json_response({"ok": False, "code": "unsupported"}, status=409)
    logger.info("Run %s cancel requested by its owner: %s", prompt_id, how)
    return web.json_response({"ok": True, "cancel": how})


def _build_text(owners: list, prompt_id: str, source: str, key: str, hold_id: str, full: bool,
                workflow_id: str = "") -> tuple[str, str, dict]:
    """``(code, text, facts)`` for the text route. ``facts``: ``{truncated, bytes,
    from}``. Codes: ``ok``, ``unknown_run`` (not this owner's), ``unknown_hold``,
    ``unavailable`` (neither kept nor in history). Blocking: history."""
    from . import output_assets

    kept = None
    if hold_id:
        held = run_outputs.held_text(owners, hold_id)
        if held is None:
            return "unknown_hold", "", {}
        prompt_id, source, kept = held["prompt_id"], held["source"], held["entry"]
        key = str(kept.get("text_key") or "")
    else:
        code, kept = run_outputs.kept_text(owners, prompt_id, source, key, workflow_id)
        if code == "unknown_run":
            return code, "", {}
    have = kept is not None and isinstance(kept.get("text"), str)
    if have and not (full and kept.get("truncated")):
        return "ok", kept["text"], {"truncated": bool(kept.get("truncated")), "bytes": int(kept.get("text_bytes") or 0),
                                    "from": "kept"}
    found = output_assets.history_text(prompt_id, source, key)
    if found is not None:
        entry = found["entry"]
        text, cut = entry["text"], False
        if not full:
            # A pane's read is cut as a kept text is: the whole text only with full=1.
            text, cut = output_media.text_head(text.encode("utf-8", "replace"), output_media.TEXT_ENTRY_MAX_BYTES)
        return "ok", text, {"truncated": cut, "bytes": int(entry.get("text_bytes") or 0), "from": "history"}
    if have:
        # History let go of the whole text: the kept part is what there is.
        return "ok", kept["text"], {"truncated": True, "bytes": int(kept.get("text_bytes") or 0), "from": "kept"}
    return "unavailable", "", {}


async def text_response(owners: list, prompt_id: str, query) -> web.Response:
    """One inline text a pane shows, by ``source`` and ``key`` or by ``hold_id``;
    ``full=1`` asks for the whole text. ``X-Sonder-Text-Truncated`` and
    ``X-Sonder-Text-Bytes`` say what part of it this is."""
    hold_id = _clean_id(query.get("hold_id"))
    source, key = _clean_id(query.get("source")), str(query.get("key") or "")[:MAX_ID_CHARS]
    if not hold_id and (not source or not key):
        return web.json_response({"ok": False, "code": "invalid_request"}, status=400)
    code, text, facts = await asyncio.to_thread(_build_text, owners, _clean_id(prompt_id), source, key, hold_id,
                                                query.get("full") == "1", str(query.get("workflow_id") or ""))
    if code != "ok":
        return web.json_response({"ok": False, "code": code}, status=404)
    body = await asyncio.to_thread(text.encode, "utf-8", "replace")
    return web.Response(body=body, content_type="text/plain", charset="utf-8", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
        "X-Sonder-Text-Truncated": "1" if facts.get("truncated") else "0",
        "X-Sonder-Text-Bytes": str(facts.get("bytes") or len(body)),
    })


LIVE_MIMES = sampling_previews.SERVED_MIMES


def _build_live(owners: list, workflow_id: str, sources: list[str]) -> dict:
    _reap_removed_runs()
    # ``sampling`` as in GET /runs/capability, so a host reads one shape.
    return {"ok": True, **run_outputs.read_live(owners, workflow_id, sources),
            "sampling": sampling_previews.capability()}


async def live_response(owners: list, workflow_id: str, sources: str) -> web.Response:
    """Live sampling preview state per source, plus the publishers this owner's runs saw."""
    return web.json_response(await asyncio.to_thread(_build_live, owners, str(workflow_id or ""), _sources(sources)))


async def live_bytes_response(owners: list, prompt_id: str, source: str) -> web.Response:
    """The newest preview of one run's source; its ``n`` in ``X-Sonder-Live-N``.

    409 only when a newer run of the same host took the source (read again);
    404 when the run, source or payload is not there for this owner.
    """
    prompt_id, source = _clean_id(prompt_id), _clean_id(source)
    code, record, payload = await asyncio.to_thread(run_outputs.live_payload, owners, prompt_id, source)
    if code == "superseded":
        return web.json_response({"ok": False, "code": code}, status=409)
    if code != "ok" or record is None or payload is None or record.get("mime") not in LIVE_MIMES:
        return web.json_response({"ok": False, "code": code if code != "ok" else "unsupported"}, status=404)
    body = await asyncio.to_thread(sampling_previews.encode_payload, payload)
    if not body:
        return web.json_response({"ok": False, "code": "unavailable"}, status=404)
    if payload[0] != "bytes":
        await asyncio.to_thread(run_outputs.store_live_bytes, prompt_id, source, record["n"], body)
    return web.Response(body=body, content_type=record["mime"],
                        headers={"Cache-Control": "no-store", "X-Sonder-Live-N": str(record["n"])})


def release_response(owners: list, body: dict) -> web.Response:
    """Release one hold, or the page's holds at once (``hold_ids``, on pagehide)."""
    if isinstance(body.get("hold_ids"), list):
        released = sum(run_outputs.release(owners, hold_id) for hold_id in _hold_ids(body["hold_ids"]) or [])
        return web.json_response({"ok": True, "released": released})
    released = run_outputs.release(owners, str(body.get("hold_id") or ""))
    return web.json_response({"ok": released}, status=200 if released else 404)


def register_run_output_routes(routes) -> None:
    async def body_of(request: web.Request) -> dict:
        try:
            body = await request.json()
        except Exception:
            return {}
        return body if isinstance(body, dict) else {}

    async def gate(project_id: Any, host_id: Any, session_id: Any, *, canvas_only: bool = False):
        project_id, host_id, session_id = _clean_id(project_id), _clean_id(host_id), _clean_id(session_id)
        if not project_id or not host_id or not session_id:
            return "invalid_host", None
        code, owner = await session_registry.run_owner_gate(project_id, host_id, session_id, canvas_only=canvas_only)
        return code, (None if code else owner)

    def refused(code: str) -> web.Response:
        return web.json_response({"ok": False, "code": code}, status=403 if code in {"not_owner", "not_canvas_host"} else 409)

    @routes.post("/sonder-editor/runs/register")
    async def api_register_run(request: web.Request) -> web.Response:
        """The canvas page registers the receipt it stamped on its Editor nodes."""
        body, too_large = await register_body_of(request)
        if too_large:
            # The canvas sends Controls only under the cap; past it, it retries without them.
            return web.json_response({"ok": False, "code": "body_too_large"}, status=413)
        code, owner = await gate(body.get("project_id"), body.get("host_id"), body.get("session_id"), canvas_only=True)
        if code:
            return refused(code)
        editors = [_clean_id(item) for item in (body.get("editors") or [])][:MAX_EDITORS] if isinstance(body.get("editors"), list) else []
        purpose = "branch" if body.get("purpose") == "branch" else "run"
        result, prompt_id = sdk_runs.register_receipt(str(body.get("receipt") or ""), owner, [e for e in editors if e], purpose)
        if result != sdk_runs.REGISTER_OK:
            return web.json_response({"ok": False, "code": result}, status=429 if result == "too_many" else 400)
        if prompt_id:
            run_outputs.announce(prompt_id)  # it was observed unowned until now
            # Its host may have missed everything so far, the terminal included.
            run_feedback.on_registered(prompt_id)
        _capture_modes(body.get("controls"), prompt_id, str(body.get("receipt") or ""))
        return web.json_response({"ok": True, "prompt_id": prompt_id})

    @routes.post("/sonder-editor/runs/register/modes")
    async def api_register_run_modes(request: web.Request) -> web.Response:
        """Modes for a receipt registered elsewhere (a mounted tab's run request,
        registered at its claim): only the receipt's own host may add them."""
        body, too_large = await register_body_of(request)
        if too_large:
            # The canvas sends Controls only under the cap; past it, it retries without them.
            return web.json_response({"ok": False, "code": "body_too_large"}, status=413)
        code, owner = await gate(body.get("project_id"), body.get("host_id"), body.get("session_id"), canvas_only=True)
        if code:
            return refused(code)
        receipt = str(body.get("receipt") or "")
        state = sdk_runs.receipt_state(receipt)
        if state is None or tuple(state.get("owner") or ()) != owner:
            return web.json_response({"ok": False, "code": "unknown_receipt"}, status=404)
        _capture_modes(body.get("controls"), str(state.get("prompt_id") or ""), receipt)
        return web.json_response({"ok": True})

    @routes.get("/sonder-editor/project/{project_id}/runs/outputs")
    async def api_run_outputs(request: web.Request) -> web.Response:
        query = request.rel_url.query
        code, owner = await gate(request.match_info.get("project_id"), query.get("host_id"), query.get("session_id"))
        if code:
            return refused(code)
        return await outputs_response([owner], query.get("workflow_id", ""), query.get("sources", ""), query.get("keep_holds"))

    @routes.get("/sonder-editor/project/{project_id}/runs/live")
    async def api_run_live(request: web.Request) -> web.Response:
        query = request.rel_url.query
        code, owner = await gate(request.match_info.get("project_id"), query.get("host_id"), query.get("session_id"))
        if code:
            return refused(code)
        return await live_response([owner], query.get("workflow_id", ""), query.get("sources", ""))

    @routes.get("/sonder-editor/project/{project_id}/runs/live/{prompt_id}/bytes")
    async def api_run_live_bytes(request: web.Request) -> web.Response:
        query = request.rel_url.query
        code, owner = await gate(request.match_info.get("project_id"), query.get("host_id"), query.get("session_id"))
        if code:
            return refused(code)
        return await live_bytes_response([owner], request.match_info.get("prompt_id", ""), query.get("source", ""))

    @routes.post("/sonder-editor/project/{project_id}/runs/hold")
    async def api_run_hold(request: web.Request) -> web.Response:
        body = await body_of(request)
        code, owner = await gate(request.match_info.get("project_id"), body.get("host_id"), body.get("session_id"))
        if code:
            return refused(code)
        return await hold_response([owner], owner, body)

    @routes.post("/sonder-editor/project/{project_id}/runs/release")
    async def api_run_release(request: web.Request) -> web.Response:
        body = await body_of(request)
        code, owner = await gate(request.match_info.get("project_id"), body.get("host_id"), body.get("session_id"))
        if code:
            return refused(code)
        return release_response([owner], body)

    @routes.get("/sonder-editor/runs/capability")
    async def api_run_capability(_request: web.Request) -> web.Response:
        """Whether this ComfyUI can run one output branch (``partial_execution_targets``),
        and what its sampling previews can be matched to."""
        return web.json_response({"ok": True, "branch": await asyncio.to_thread(run_control.branch_capability),
                                  "sampling": sampling_previews.capability()})

    # Mounted run lane: the owner tab posts, its canvas host claims and reports.
    @routes.post("/sonder-editor/project/{project_id}/runs/requests")
    async def api_run_request(request: web.Request) -> web.Response:
        body = await body_of(request)
        project_id, host_id, session_id = (_clean_id(request.match_info.get("project_id")), _clean_id(body.get("host_id")),
                                           _clean_id(body.get("session_id")))
        # Phase 1b.3: what the run needs (widget revision, Controls ids) and the
        # cutoff submission the tab sealed its edits under.
        result = await session_registry.post_run_request(project_id, host_id, session_id,
                                                         body.get("request_id"), body.get("target"),
                                                         needs=body.get("needs"), cutoff=body.get("cutoff"),
                                                         follow=body.get("follow") is True)
        return web.json_response(result, status=200 if result.get("ok") else (
            403 if result.get("code") in {"not_owner", "not_canvas_host"} else 409))

    @routes.post("/sonder-editor/project/{project_id}/runs/requests/claim")
    async def api_run_request_claim(request: web.Request) -> web.Response:
        body = await body_of(request)
        result = await session_registry.claim_run_requests(
            _clean_id(request.match_info.get("project_id")), _clean_id(body.get("host_id")), _clean_id(body.get("session_id")),
            page_id=_clean_id(body.get("page_id")), widget_rev=body.get("widget_rev", 0),
            not_applied=body.get("not_applied", ""))
        return web.json_response(result, status=200 if result.get("ok") else 403)

    @routes.post("/sonder-editor/project/{project_id}/runs/requests/{request_id}/report")
    async def api_run_request_report(request: web.Request) -> web.Response:
        body = await body_of(request)
        result = await session_registry.report_run_request(
            _clean_id(request.match_info.get("project_id")), _clean_id(body.get("host_id")), _clean_id(body.get("session_id")),
            request.match_info.get("request_id", ""), body.get("outcome"), page_id=_clean_id(body.get("page_id")))
        return web.json_response(result, status=200 if result.get("ok") else 409)

    @routes.delete("/sonder-editor/project/{project_id}/runs/requests/{request_id}")
    async def api_run_request_cancel(request: web.Request) -> web.Response:
        """The owner tab cancels a request the canvas has not claimed (Phase 1b.3).
        Cross-origin requests are refused by the global origin middleware."""
        query = request.rel_url.query
        result = await session_registry.cancel_run_request(
            _clean_id(request.match_info.get("project_id")), _clean_id(query.get("host_id")),
            _clean_id(query.get("session_id")), request.match_info.get("request_id", ""))
        return web.json_response(result, status=200 if result.get("ok") else (
            403 if result.get("code") == "not_owner" else 409))

    @routes.post("/sonder-editor/project/{project_id}/runs/{prompt_id}/cancel")
    async def api_run_cancel(request: web.Request) -> web.Response:
        """Cancel a prompt this host owns: ComfyUI parity (any page can cancel any job)."""
        body = await body_of(request)
        code, owner = await gate(request.match_info.get("project_id"), body.get("host_id"), body.get("session_id"))
        if code:
            return refused(code)
        return await cancel_response([owner], request.match_info.get("prompt_id", ""))

    @routes.get("/sonder-editor/project/{project_id}/runs/feedback")
    async def api_run_feedback(request: web.Request) -> web.Response:
        """This host's run feedback records: a host's notifications after a reload
        or a reconnect. A run-state read, not a project read: outside the
        change-certificate contract, like the other run reads here."""
        query = request.rel_url.query
        code, owner = await gate(request.match_info.get("project_id"), query.get("host_id"), query.get("session_id"))
        if code:
            return refused(code)
        return await asyncio.to_thread(feedback_response, [owner])

    @routes.get("/sonder-editor/project/{project_id}/runs/{prompt_id}/text")
    async def api_run_text(request: web.Request) -> web.Response:
        """One inline text a View pane shows (Plan A Phase 3), for this host."""
        query = request.rel_url.query
        code, owner = await gate(request.match_info.get("project_id"), query.get("host_id"), query.get("session_id"))
        if code:
            return refused(code)
        return await text_response([owner], request.match_info.get("prompt_id", ""), query)

    # Wildcard id after the named subresources above.
    @routes.get("/sonder-editor/project/{project_id}/runs/{prompt_id}")
    async def api_run(request: web.Request) -> web.Response:
        query = request.rel_url.query
        code, owner = await gate(request.match_info.get("project_id"), query.get("host_id"), query.get("session_id"))
        if code:
            return refused(code)
        return await run_response([owner], request.match_info.get("prompt_id", ""), query.get("workflow_id", ""))
