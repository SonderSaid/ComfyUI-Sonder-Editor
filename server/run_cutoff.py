"""The Editor's read gate: wait at the project read for the run's pre-cutoff edits.

Run Marks the Cutoff, Phase 1 (umbrella contract 2). A Run from a Sonder page is a
ComfyUI job at once. The page stamps each Editor node with ``_meta.sonder_cutoff =
{"id", "p"}``; ``p = 1`` says edits were still pending at the cutoff. The queue's
``put`` binds the stamp to its submission (`sdk_runs.bind_cutoff`). Here, just before
the Editor's ``load_project``, the run waits until every item of that submission for
this Editor's project has committed, and fails visibly if one did not.

* **No stamp:** returns at once (reads live); the cost is one dict lookup.
* **A stamp and no binding:** raises. A ``put`` that failed to bind never reads live
  (H4). A legacy binding (a replay of a released id) reads live.
* **A binding whose verdict is not ``ok``,** or a refused, unknown or skipped item of
  this project: raises an ordinary exception, which ComfyUI reports as an
  ``execution_error`` at the Editor. The message names the edit kind, never a value.
* **Otherwise it waits,** waking on every cutoff change and at least every 100 ms. It
  checks ComfyUI's interrupt each time, notes the ``waiting_for_edits`` stage on the
  run's notification with the sentence `waiting_notice` builds, and pushes
  ``cutoff_wait`` to the page, each at most four times a second when what it waits
  for changes. While an invited tab has not listed its edits, the sentence names the
  tab. It sends no node progress text: ComfyUI drew that inside the Editor node and
  it clipped the card (maintainer decision, 2026-12-11); the run notification, which
  has its own clock, is the one place the wait is told.

It holds nothing: no claim, no lease, no project lock, and it keeps no state of its
own; everything it reads lives in `sdk_runs`.

**The pin** (Phase 2, Part 2.3). Every stamp is looked up, ``p = 0`` too: since Part
2.3 every stamp binds a submission (one the server makes when the page had no id), so
a run reads its project from a run pin, the exact ``project.json`` once its pre-cutoff
edits committed, however long it then waits in the queue. Once the read state is
ready, `await_read` returns the pin (``None`` only for a legacy replay, which reads
live). The pin worker below takes it as soon as the read would go ahead, usually
before the prompt worker reaches the Editor; a read that finds none asks for it and
waits. The run's notification says "Keeping this run's project state" at once when
the edits wait ends, or after a second for a run that never waited for edits. A pin
that cannot be taken fails the read, naming its code; a stamped run never reads live.

**The pin worker** is one daemon thread (`ensure_pin_worker`), never the event loop,
the prompt worker or under ``sdk_runs._LOCK``: taking and releasing a pin block on
file I/O (`project_run_pins`). It wakes on every cutoff change and bind, and at least
once a second, and does what `sdk_runs.cutoff_pin_work` hands it: resolve bound
Editors' project inputs with the Editor's own resolver (`set_project_resolver`, set by
`nodes/editor_node.py`), take pins, and release the pins of ended submissions. As it
takes one it asks the commit journal what others saved after Run that the pin holds
(`_note_overlap`, Part 2.5); that never fails or changes the pin.

**Jobs of the Sonder App** (Jobs, feature break Plan D) use the same worker, so nothing
else touches a pin file. `keep_for_job` waits for a Generate's pre-cutoff edits as a read
would, then keeps its pin across restarts (`project_run_pins.keep`). When a job runs, its
read gets that kept pin (`sdk_runs.cutoff_kept_pin`), or fails; never the live project.
`request_drop` deletes one nobody needs any more.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Callable

from . import project_commit_journal, sdk_runs
from .path_security import project_root

logger = logging.getLogger(__name__)

WAKE_SEC = 0.1
WAIT_EVENT_MIN_SEC = 0.25

NOT_RECORDED_MESSAGE = (
    "This run's pending edits were not recorded; the Editor did not read the project. Run it again.")
# A stamp with nothing pending that `put` did not bind (Part 2.3, audit #6).
NOT_BOUND_MESSAGE = (
    "Sonder did not record this run when it was queued; the Editor did not read the project. Run it again.")
# After this long waiting only for its pin, the read says so (Part 2.3).
PIN_TEXT_AFTER_SEC = 1.0
PIN_WAIT_TEXT = "Keeping this run's project state"
# The wait before the run's list of edits arrived: how many there are is not known.
RECORDING_TEXT = "Waiting for this run's edits to be recorded"
# The pin worker's backstop wake: a missed signal costs at most this long.
PIN_WORKER_WAKE_SEC = 1.0


class CutoffReadError(RuntimeError):
    """The run's pre-cutoff edits did not all save, so the Editor did not read the project."""


def pin_failed_message(code: Any) -> str:
    """The node error of a run whose pin could not be taken or read; never a path."""
    code = sdk_runs._code_text(code) or "error"
    return (f"Sonder could not keep this run's copy of the project ({code}); "
            "the Editor did not read the project. Run it again.")


def canonical_dir(project_dir: Any) -> str:
    """The comparable form of a project directory: the routes' and the Editor's
    spellings of one project compare equal (`path_security.project_root`, then case
    and separators normalized for the platform)."""
    root = project_root(str(project_dir or ""))
    return os.path.normcase(os.path.normpath(root)) if root else ""


# What a run waits for, in words (validation fixes Phase 2.2). The one vocabulary: an
# edit's label (the page's gesture, such as "move item" or "scene fps", or a route
# category, `cleanLabel`ed) maps to a noun, singular and plural. A few labels are
# named exactly; any other is named by the first keyword it contains, in the order
# below, so a new gesture label finds its kind without an entry here. A label with
# none of them is an "edit". The read state counts its waiting edits per label
# (`sdk_runs.waiting_kinds`); `waiting_text` builds the one sentence the run notice
# and the Sonder App show, and `waiting_notice` adds the gate's other waits. No second
# wording exists in JS: the page shows ``waiting.text``.
_EDIT_NOUN = ("edit", "edits")
_TIMELINE_NOUN = ("timeline edit", "timeline edits")
_KIND_NOUNS: dict[str, tuple[str, str]] = {
    "timeline export": ("export", "exports"),
    "storage repair": ("project repair", "project repairs"),
    "workflow switch": ("workflow switch", "workflow switches"),
    "editor values": ("editor setting", "editor settings"),
}
_KIND_KEYWORDS: tuple[tuple[re.Pattern[str], tuple[str, str]], ...] = tuple(
    (re.compile(r"\b(?:" + "|".join(words) + r")\b"), nouns) for words, nouns in (
        (("undo",), ("Undo", "Undos")),
        (("redo",), ("Redo", "Redos")),
        (("media sync",), ("media sync", "media syncs")),
        (("controls", "mode choice"), ("Controls change", "Controls changes")),
        (("reference", "recipe"), ("Reference edit", "Reference edits")),
        (("prompt",), ("prompt edit", "prompt edits")),
        (("queue",), ("queue edit", "queue edits")),
        (("scene",), ("scene change", "scene changes")),
        (("asset", "assets", "trash"), ("asset change", "asset changes")),
        (("setting",), ("setting", "settings")),
        (("timeline", "media", "clip", "item", "items", "lane", "lanes", "guide", "guides",
          "track", "drop", "trim", "link", "driver", "audio", "consolidate"), _TIMELINE_NOUN)))


def _kind_nouns(label: Any) -> tuple[str, str]:
    text = " ".join(str(label or "").strip().lower().split())
    exact = _KIND_NOUNS.get(text)
    if exact is not None:
        return exact
    for pattern, nouns in _KIND_KEYWORDS:
        if pattern.search(text):
            return nouns
    return _EDIT_NOUN


def waiting_text(left: Any, kinds: Any = None) -> str:
    """The sentence for ``left`` waiting edits of ``kinds`` (``{label: count}``), or ""
    when the count is not known (the run's list has not arrived): the caller then says
    so in its own words. One kind is named ("Waiting for the media sync to save",
    "Waiting for 2 timeline edits to save"); several are counted together."""
    if not isinstance(left, int) or isinstance(left, bool) or left <= 0:
        return ""
    nouns = {_kind_nouns(label) for label, count in dict(kinds or {}).items()
             if isinstance(count, int) and count > 0}
    singular, plural = nouns.pop() if len(nouns) == 1 else _EDIT_NOUN
    if left == 1:
        return f"Waiting for the {singular} to save"
    return f"Waiting for {left} {plural} to save"


def waiting_notice(left: Any, kinds: Any = None, tab: str | None = None) -> str:
    """The read gate's sentence for the run notification: ``waiting_text``, or, while a
    mounted tab the server asked has not listed its edits (Phase 1b.2), the tab by its
    workflow name, or, before the run's list of edits arrived, that it is being
    recorded. The node's progress text said these until the card stopped showing it."""
    if tab is not None:
        named = f" ({tab})" if tab else ""
        return f"Waiting for the editor tab{named} to list its edits"
    return waiting_text(left, kinds) or RECORDING_TEXT


def await_read(prompt: Any, prompt_id: Any, editor_key: Any, project_dir: Any,
               interrupt: Any = None,
               stage: Callable[[int | None, dict[str, int], str], None] | None = None,
               *, clock: Callable[[], float] = time.monotonic) -> Any:
    """Wait until this Editor may read ``project_dir``; return its run pin, or None to
    read live (no stamp, or a legacy replay); raise when it must not read.

    ``interrupt`` has ``raise_if_set()`` (the Editor's `_ComfyInterruptSignal`).
    ``stage(left, kinds, text)`` notes the ``waiting_for_edits`` stage on the run's
    notification, again whenever what it waits for changes; ``kinds`` is ``{label:
    count}`` and ``text`` the `waiting_notice` sentence. While it waits only for its pin
    it notes ``left = 0`` (nothing left to save) with `PIN_WAIT_TEXT`.
    """
    editor_key = str(editor_key or "")
    node = prompt.get(editor_key) if isinstance(prompt, dict) else None
    stamp = sdk_runs.cutoff_stamp(node)
    if stamp is None:
        # The gate lets no job in without its stamp; one that lost it since still never
        # reads the live project.
        if sdk_runs.attempt_reads(prompt_id if callable(prompt_id) else lambda: prompt_id, editor_key):
            raise CutoffReadError(NOT_BOUND_MESSAGE)
        return None
    # Every stamp binds (Part 2.3): one with nothing pending gets a submission too,
    # so its run reads a pin. No binding means `put` did not bind it: never live (H4).
    # The id may be given lazily: a run with no stamp never pays for resolving it.
    prompt_id = str((prompt_id() if callable(prompt_id) else prompt_id) or "")
    directory = canonical_dir(project_dir)
    ensure_pin_worker()
    last_event_at = None
    last_signature = None
    last_told = None
    pending_signature = None
    while True:
        state = sdk_runs.cutoff_read_state(prompt_id, editor_key, directory)
        kind = state.get("state")
        if kind == sdk_runs.READ_READY:
            if state.get("verdict") == sdk_runs.VERDICT_LEGACY:
                return None  # a replay of a released id reads live (not promised)
            # A run that was told it waits for edits (or a tab) is told at once that the
            # wait moved on, so the notice never names edits that already saved while the
            # pin is taken and the project read.
            waited = stage is not None and last_signature is not None
            if waited:
                _note_stage(stage, 0, {}, PIN_WAIT_TEXT)
            return _await_pin(prompt_id, editor_key, directory, str(project_dir or ""), interrupt, stage, clock,
                              told=waited)
        if kind == sdk_runs.READ_UNBOUND:
            raise CutoffReadError(NOT_RECORDED_MESSAGE if stamp[1] else NOT_BOUND_MESSAGE)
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
        kinds = dict(state.get("kinds") or {})
        tab = state.get("tab")
        signature = (left, tuple(sorted(kinds.items())), tab)
        if signature != last_signature:
            pending_signature = signature
        # What it waits for changed: re-note the stage (every run, with a page or none:
        # the notice names the kinds and the tab) and tell the page when the count or the
        # kinds changed, at most four times a second. The first wait is told at once.
        if pending_signature is not None and (
                last_event_at is None or now - last_event_at >= WAIT_EVENT_MIN_SEC):
            # What is sent is the current state (a value that bounced back inside the
            # throttle is compared with what the page was last told, not with the queue).
            told = signature[:2]
            if state.get("page_id") and told != last_told:
                sdk_runs.emit_cutoff_event({
                    "type": "wait", "page_id": state["page_id"], "submission": state.get("submission", ""),
                    "prompt_id": prompt_id, "left": left, "kinds": kinds,
                    "text": waiting_text(left, kinds)})
            if stage is not None:
                _note_stage(stage, left, kinds, waiting_notice(left, kinds, tab))
            last_signature, last_told, pending_signature, last_event_at = signature, told, None, now
        sdk_runs.wait_for_cutoff_change(WAKE_SEC)


def _note_stage(stage: Callable[[Any, dict, str], None], left: Any, kinds: dict, text: str) -> None:
    try:
        stage(left, kinds, text)
    except Exception:
        logger.debug("Could not note the waiting stage", exc_info=True)


def _await_pin(prompt_id: str, editor_key: str, directory: str, target: str, interrupt: Any,
               stage: Callable[[Any, dict, str], None] | None, clock: Callable[[], float],
               *, told: bool = False) -> Any:
    """The read state is ready: wait for this directory's pin and return it. After
    `PIN_TEXT_AFTER_SEC` the run's notification says so, once (``told``: already said
    when the edits wait ended)."""
    started = clock()
    while True:
        answer = sdk_runs.cutoff_read_pin(prompt_id, editor_key, directory, target)
        kind = answer.get("state")
        if kind == sdk_runs.PIN_READY:
            return answer["pin"]
        if kind == sdk_runs.PIN_FAILED:
            message = pin_failed_message(answer.get("code"))
            if answer.get("page_id"):
                sdk_runs.emit_cutoff_event({
                    "type": "failed", "page_id": answer["page_id"], "submission": answer.get("submission", ""),
                    "prompt_id": prompt_id, "reason": message, "verdict": "pin"})
            raise CutoffReadError(message)
        if interrupt is not None:
            interrupt.raise_if_set()
        if not told and stage is not None and clock() - started >= PIN_TEXT_AFTER_SEC:
            told = True
            _note_stage(stage, 0, {}, PIN_WAIT_TEXT)
        sdk_runs.wait_for_cutoff_change(WAKE_SEC)


# -- the pin worker (Part 2.3) ------------------------------------------------------------

_RESOLVER: list[Callable[[str], str] | None] = [None]
_WORKER: dict[str, Any] = {"thread": None}
_WORKER_GUARD = threading.Lock()


def set_project_resolver(resolver: Callable[[str], str] | None) -> None:
    """The Editor's own resolver of its ``project`` input: the directory it reads, or
    ``""`` for ``+ Create New`` and an input that does not resolve."""
    _RESOLVER[0] = resolver


def _resolve(project: str) -> tuple[str, str] | None:
    resolver = _RESOLVER[0]
    if resolver is None:
        return None
    try:
        target = str(resolver(project) or "")
    except Exception:
        logger.debug("Could not resolve a run's project for its pin", exc_info=True)
        return None
    if not target:
        return None
    canonical = canonical_dir(target)
    return (canonical, target) if canonical else None


def pin_work_once(max_rounds: int = 8) -> int:
    """Do what the pin store asks until nothing is left (or ``max_rounds``); returns
    how many things were done. The worker's step, and the tests' (no thread)."""
    from . import project_run_pins  # file work: never imported by the read path's callers
    done = 0
    for _round in range(max_rounds):
        kept = _kept_pins_step()
        done += kept
        work = sdk_runs.cutoff_pin_work()
        if not (kept or work["release"] or work["resolve"] or work["take"]):
            break
        for target, owner in work["release"]:
            try:
                project_run_pins.release(target, owner)
            except Exception:
                logger.exception("Could not release a run pin")
            done += 1
        for sub_id, projects in work["resolve"]:
            sdk_runs.cutoff_pin_resolved(sub_id, {project: _resolve(project) for project in projects})
            done += 1
        for sub_id, directory, target in work["take"]:
            done += 1
            job_pin = sdk_runs.cutoff_kept_pin(sub_id)
            try:
                pin = (project_run_pins.take(target, sub_id) if job_pin is None
                       else project_run_pins.take_kept(target, sub_id, job_pin))
            except project_run_pins.PinError as exc:
                logger.warning("Run cutoff: could not keep a run's copy of its project (%s)", exc.code)
                sdk_runs.cutoff_pin_failed(sub_id, directory, exc.code)
                continue
            except Exception:
                logger.exception("Run cutoff: could not keep a run's copy of its project")
                sdk_runs.cutoff_pin_failed(sub_id, directory, "error")
                continue
            if job_pin is None:  # a job's was told when it was kept
                _note_overlap(sub_id, target, pin)
            if not sdk_runs.cutoff_pin_taken(sub_id, directory, pin):
                # The run ended while its pin was being taken: let it go at once.
                try:
                    project_run_pins.release(target, sub_id)
                except Exception:
                    logger.exception("Could not release a run pin")
    return done


# -- jobs' kept pins --------------------------------------------------------------------

# Generates whose jobs wait for their timeline: Generate number -> request. And kept pins
# to delete: ``(project folder, name)``. Both guarded by ``_KEEP_GUARD``, never held over
# file work or a callback.
_KEEPS: dict[str, dict[str, Any]] = {}
_DROPS: list[tuple[str, str]] = []
_KEEP_GUARD = threading.Lock()


def keep_for_job(number: str, editor_key: str, project: str, stamp: dict[str, Any], name: str,
                 done: Callable[[dict | None, str], bool]) -> None:
    """Keep the timeline of Generate ``number`` as ``name`` once the edits made before its
    click are saved. Returns at once.

    The click's own ``stamp`` is bound like a queued prompt's, under an id of its own, so
    the page hears ``bound`` and ``pinned`` as for any run. ``done`` is called once, on the
    pin worker, holding nothing: ``(kept, "")`` with `project_run_pins.keep`'s answer, or
    ``(None, sentence)`` when an edit failed or the project could not be kept. It answers
    whether the kept pin is wanted; an unwanted one is deleted. The binding, and the run
    pin with it, ends on every way out: no queue event would end it. `cancel_keep` ends
    one without calling ``done``.
    """
    number = str(number)
    binding = sdk_runs.JOB_BINDING_PREFIX + number
    with _KEEP_GUARD:
        if number in _KEEPS:
            raise ValueError("this Generate is being kept already")
        # Busy until it is bound: the worker would take a request without its binding for
        # one that was refused, and nothing would ever end a binding made after that.
        request = _KEEPS[number] = {"binding": binding, "editor_key": str(editor_key), "name": name,
                                    "done": done, "canceled": False, "busy": True}
    try:
        node = {"class_type": sdk_runs.EDITOR_CLASS_TYPE, "inputs": {"project": project},
                "_meta": {"sonder_cutoff": dict(stamp)}}
        sdk_runs.bind_cutoff(binding, {request["editor_key"]: node})
        ensure_pin_worker()
    except BaseException:
        _end_keep(number, request)
        raise
    with _KEEP_GUARD:
        request["busy"] = False
        canceled = request["canceled"]
    if canceled:
        _end_keep(number, request)
    sdk_runs.signal_pin_worker()


def cancel_keep(number: str) -> None:
    """Nobody waits for this Generate's timeline any more. ``done`` is not called, unless
    the worker is keeping it right now: then it is, and answers that nobody wants it."""
    with _KEEP_GUARD:
        request = _KEEPS.get(str(number))
        if request is None:
            return
        request["canceled"] = True
        if request["busy"]:
            return  # the worker, or `keep_for_job` itself, ends it
    _end_keep(str(number), request)


def keep_waiting(number: str) -> dict[str, Any] | None:
    """What `keep_for_job` last found this Generate waiting for: ``{left, kinds, text}``
    as `await_read` notes it. None when it is not being kept, or not looked at yet."""
    with _KEEP_GUARD:
        request = _KEEPS.get(str(number))
        return request.get("waiting") if request is not None else None


def request_drop(project_dir: str, name: str) -> None:
    """Have the worker delete a kept pin. Returns at once."""
    with _KEEP_GUARD:
        _DROPS.append((project_dir, name))
    ensure_pin_worker()
    sdk_runs.signal_pin_worker()


def _end_keep(number: str, request: dict[str, Any]) -> None:
    with _KEEP_GUARD:
        if _KEEPS.get(number) is request:
            del _KEEPS[number]
    sdk_runs.release_cutoff_prompts([request["binding"]])


def _kept_pins_step() -> int:
    """Keep the pins that are ready, delete those nobody needs. Returns how many."""
    from . import project_run_pins
    done = 0
    with _KEEP_GUARD:
        drops, requests = list(_DROPS), list(_KEEPS.items())
        _DROPS.clear()
    for project_dir, name in drops:
        done += 1
        try:
            project_run_pins.drop(project_dir, name)  # one still open goes with a sweep
        except Exception:
            logger.exception("Could not delete a job's kept timeline")
    for number, request in requests:
        with _KEEP_GUARD:
            if request["canceled"] or request["busy"] or _KEEPS.get(number) is not request:
                continue
            request["busy"] = True
        ended = False
        try:
            ended = _keep_one(request)
        except Exception:
            logger.exception("Could not keep a job's timeline")
            ended = True
            _tell(request, None, pin_failed_message("error"))
        finally:
            with _KEEP_GUARD:
                request["busy"] = False
                ended = ended or request["canceled"]
            if ended:
                done += 1
                _end_keep(number, request)
    return done


def _keep_one(request: dict[str, Any]) -> bool:
    """One request's step: False while its edits or its run pin are still to come."""
    from . import project_run_pins
    binding, editor_key = request["binding"], request["editor_key"]
    directory = sdk_runs.cutoff_editor_dir(binding, editor_key)
    if directory is None:
        return False
    state = sdk_runs.cutoff_read_state(binding, editor_key, directory)
    if state["state"] == sdk_runs.READ_WAIT:
        left, kinds = state.get("left"), dict(state.get("kinds") or {})
        request["waiting"] = {"left": left, "kinds": kinds, "text": waiting_notice(left, kinds, state.get("tab"))}
        return False
    if state["state"] != sdk_runs.READ_READY:
        _tell(request, None, str(state.get("message") or NOT_BOUND_MESSAGE))
        return True
    if not directory:
        _tell(request, None, pin_failed_message("no_project"))
        return True
    answer = sdk_runs.cutoff_read_pin(binding, editor_key, directory)
    if answer["state"] == sdk_runs.PIN_WAIT:
        request["waiting"] = {"left": 0, "kinds": {}, "text": PIN_WAIT_TEXT}
        return False
    if answer["state"] != sdk_runs.PIN_READY:
        _tell(request, None, pin_failed_message(answer.get("code")))
        return True
    target = sdk_runs.cutoff_pin_target(binding, editor_key, directory)
    try:
        kept = project_run_pins.keep(target, answer["pin"], request["name"])
    except project_run_pins.PinError as exc:
        _tell(request, None, pin_failed_message(exc.code))
        return True
    if _tell(request, kept, "") is False:
        request_drop(target, request["name"])
    return True


def _tell(request: dict[str, Any], kept: dict | None, message: str) -> bool | None:
    """``done``'s answer; None when it failed, and then nothing is deleted: the list may
    have taken the pin already, and a sweep asks it."""
    try:
        return bool(request["done"](kept, message))
    except Exception:
        logger.exception("Could not note a job's kept timeline")
        return None


def _note_overlap(sub_id: str, target: str, pin: Any) -> None:
    """Tell the run's page what was saved after Run and is in its pin (Part 2.5). Said
    before the pin is published, so a run too short to outlive it is still told."""
    try:
        measured, since = sdk_runs.cutoff_overlap_baseline(sub_id)
        if not measured:
            return
        entries, certain = project_commit_journal.changes(target, since, getattr(pin, "root", None))
        sdk_runs.cutoff_note_overlap(sub_id, entries, certain)
    except Exception:
        logger.exception("Run cutoff: could not check what was saved after a run")


def _pin_worker_loop() -> None:
    while True:
        sdk_runs.wait_pin_signal(PIN_WORKER_WAKE_SEC)
        try:
            pin_work_once()
        except Exception:
            logger.exception("Run cutoff: the pin worker failed a step")


def ensure_pin_worker() -> None:
    """Start the pin worker once per process. Cheap after the first call: `put` calls it."""
    thread = _WORKER["thread"]
    if thread is not None and thread.is_alive():
        return
    if os.environ.get("SONDER_RUN_PIN_WORKER") == "off":
        return  # the test suite drives the worker's step itself (tests/conftest.py)
    with _WORKER_GUARD:
        thread = _WORKER["thread"]
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=_pin_worker_loop, name="sonder-run-pins", daemon=True)
        _WORKER["thread"] = thread
        thread.start()
