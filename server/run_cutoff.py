"""The Editor's read gate: wait at the project read for the run's pre-cutoff edits.

Run Marks the Cutoff, Phase 1 (umbrella contract 2). A Run from a Sonder page is a
ComfyUI job at once. The page stamps each Editor node with ``_meta.sonder_cutoff =
{"id", "p"}``; ``p = 1`` says edits were still pending at the cutoff. The queue's
``put`` binds the stamp to its submission (`sdk_runs.bind_cutoff`). Here, just before
the Editor's ``load_project``, the run waits until every item of that submission for
this Editor's project has committed, and fails visibly if one did not.

* **No stamp, or ``p = 0``:** returns at once; the cost is one dict lookup. A ``p = 0``
  stamp that names its canvas host (``h``, Phase 1b.2) also looks up its binding: the
  server binds one only when it invited that host's mounted tab into the run.
* **A stamp with ``p = 1`` and no binding:** raises. A ``put`` that failed to bind
  never reads live (H4).
* **A binding whose verdict is not ``ok``,** or a refused, unknown or skipped item of
  this project: raises an ordinary exception, which ComfyUI reports as an
  ``execution_error`` at the Editor. The message names the edit kind, never a value.
* **Otherwise it waits,** waking on every cutoff change and at least every 100 ms. It
  checks ComfyUI's interrupt each time, sends progress text once a second to the
  run's own client (never broadcast: an empty ``sid`` would reach every client, L4),
  notes the ``waiting_for_edits`` stage, and pushes ``cutoff_wait`` to the page at
  most four times a second when what it waits for changes. While an invited tab has
  not listed its edits, the text names the tab.

It holds nothing: no claim, no lease, no project lock, and it keeps no state of its
own; everything it reads lives in `sdk_runs`.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable

from . import sdk_runs
from .path_security import project_root

logger = logging.getLogger(__name__)

WAKE_SEC = 0.1
PROGRESS_EVERY_SEC = 1.0
WAIT_EVENT_MIN_SEC = 0.25

NOT_RECORDED_MESSAGE = (
    "This run's pending edits were not recorded; the Editor did not read the project. Run it again.")


class CutoffReadError(RuntimeError):
    """The run's pre-cutoff edits did not all save, so the Editor did not read the project."""


def canonical_dir(project_dir: Any) -> str:
    """The comparable form of a project directory: the routes' and the Editor's
    spellings of one project compare equal (`path_security.project_root`, then case
    and separators normalized for the platform)."""
    root = project_root(str(project_dir or ""))
    return os.path.normcase(os.path.normpath(root)) if root else ""


def _send_progress_text(text: str, node_id: str, client_id: str) -> None:
    if not client_id:
        return  # an empty sid broadcasts to every client (L4)
    try:
        from server import PromptServer  # ComfyUI's own; absent outside ComfyUI
    except Exception:
        return
    instance = getattr(PromptServer, "instance", None)
    sender = getattr(instance, "send_progress_text", None)
    if callable(sender):
        try:
            sender(text, node_id, sid=client_id)
        except Exception:
            logger.debug("Could not send cutoff progress text", exc_info=True)


def _wait_text(left: int | None, elapsed: float, tab: str | None = None) -> str:
    seconds = int(elapsed)
    if tab is not None:
        # A mounted tab the server asked has not listed its edits yet (Phase 1b.2).
        named = f" ({tab})" if tab else ""
        return f"Waiting for the editor tab{named} to list its edits ({seconds} s)"
    if left is None:
        return f"Waiting for this run's edits to be recorded ({seconds} s)"
    noun = "edit" if left == 1 else "edits"
    return f"Waiting for {left} {noun} to save ({seconds} s)"


def await_read(prompt: Any, prompt_id: Any, editor_key: Any, project_dir: Any,
               interrupt: Any = None,
               progress: Callable[[str, str, str], None] | None = None,
               stage: Callable[[int | None], None] | None = None,
               *, clock: Callable[[], float] = time.monotonic) -> None:
    """Return when this Editor may read ``project_dir``; raise when it must not.

    ``interrupt`` has ``raise_if_set()`` (the Editor's `_ComfyInterruptSignal`).
    ``progress(text, node_id, client_id)`` sends progress text (default: ComfyUI's
    ``send_progress_text``, only for a non-empty client id). ``stage(left)`` notes the
    ``waiting_for_edits`` stage on the run's notification.
    """
    editor_key = str(editor_key or "")
    node = prompt.get(editor_key) if isinstance(prompt, dict) else None
    stamp = sdk_runs.cutoff_stamp(node)
    if stamp is None:
        return
    # Nothing pending on the page: it reads at once, unless the stamp names a canvas
    # host, whose mounted tab the server may have invited into the run (Phase 1b.2);
    # then a binding says so, and no binding reads at once.
    nothing_pending = stamp[1] == 0
    if nothing_pending and not sdk_runs.cutoff_stamp_host(node):
        return
    # The id may be given lazily: a run with no stamp never pays for resolving it.
    prompt_id = str((prompt_id() if callable(prompt_id) else prompt_id) or "")
    directory = canonical_dir(project_dir)
    send = progress or _send_progress_text
    started = clock()
    last_progress = None
    last_event_at = None
    last_signature = None
    pending_signature = None
    while True:
        state = sdk_runs.cutoff_read_state(prompt_id, editor_key, directory)
        kind = state.get("state")
        if kind == sdk_runs.READ_READY:
            return
        if kind == sdk_runs.READ_UNBOUND:
            if nothing_pending and not sdk_runs.cutoff_bind_did_fail(prompt_id):
                return  # no tab was invited: Phase 1's no-stamp read
            raise CutoffReadError(NOT_RECORDED_MESSAGE)
        if kind == sdk_runs.READ_FAIL:
            message = str(state.get("message") or NOT_RECORDED_MESSAGE)
            if state.get("page_id"):
                sdk_runs.emit_cutoff_event({
                    "type": "failed", "page_id": state["page_id"], "submission": state.get("submission", ""),
                    "prompt_id": prompt_id, "reason": message, "verdict": state.get("verdict", "")})
            raise CutoffReadError(message)
        if interrupt is not None:
            interrupt.raise_if_set()
        now = clock()
        left = state.get("left")
        if last_progress is None or now - last_progress >= PROGRESS_EVERY_SEC:
            if last_progress is None and stage is not None:
                try:
                    stage(left)
                except Exception:
                    logger.debug("Could not note the waiting stage", exc_info=True)
            last_progress = now
            send(_wait_text(left, now - started, state.get("tab")), editor_key, str(state.get("client_id") or ""))
        signature = (left, tuple(state.get("kinds") or ()))
        if signature != last_signature:
            pending_signature = signature
        if pending_signature is not None and state.get("page_id") and (
                last_event_at is None or now - last_event_at >= WAIT_EVENT_MIN_SEC):
            sdk_runs.emit_cutoff_event({
                "type": "wait", "page_id": state["page_id"], "submission": state.get("submission", ""),
                "prompt_id": prompt_id, "left": left, "kinds": list(pending_signature[1])})
            if stage is not None and last_signature is not None:
                try:
                    stage(left)
                except Exception:
                    logger.debug("Could not note the waiting stage", exc_info=True)
            last_signature, pending_signature, last_event_at = pending_signature, None, now
        sdk_runs.wait_for_cutoff_change(WAKE_SEC)
