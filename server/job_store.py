"""The Sonder App's job list on disk (Jobs, feature break Plan D).

A Generate of the Sonder App becomes jobs that Sonder keeps and sends to ComfyUI one at
a time. This module owns which jobs exist, their order, their state and the pause; what
a job runs lies beside it, one file per Generate; its timeline is a *kept pin* in the
project (``project_run_pins``). It sends nothing and knows no session.

::

    <user>/sonder-editor/jobs/<port>/
      line.lock         held while the server lives
      line.json         the list; the only file that decides what still has to run
      g-<number>.json   one Generate's graph, Editor key, seed targets, Controls delta

**One change at a time.** A change copies the list, checks and edits the copy, saves it
and only then publishes it, all under ``_change``. Two kinds:

* Adding, sending, moving and Run Again *count only once saved*. If the save fails they
  never happened, and nothing tries them again.
* Everything that ends or settles a job *counts at once* and is saved with the next save
  that succeeds (`flush`). Until then the list is paused: nothing more is sent, so at
  most one job that ran can come back after a crash. That one is ``sent`` on disk, and a
  restart shows it as interrupted.

**No lock and no loaded list, no changes.** Without both, every change raises
`JobStoreError`; nothing is cleaned up either.

"Saved" survives a crash of the process. A power cut can also take back the last rename
on Windows, which does not write it through; then the list is an older one, and more
than one finished job can come back.

States of a job: ``saving`` (its timeline is not kept yet), ``waiting``, ``sent`` (in
ComfyUI's queue or running) and ``failed``. A job that ended is not in the list.

Everything that writes blocks on the disk: call it off the event loop, and wait for it
even when the caller is cancelled. `snapshot`, `status` and `where` never block.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from typing import Any, Callable, Iterable

from . import json_text, sdk_paths
from .project_file_lock import HELD, UNSUPPORTED, ProjectFileLock

logger = logging.getLogger("sonder_editor")

VERSION = 1
LINE_FILE = "line.json"
LOCK_FILE = "line.lock"
MAX_WAITING = 256
MAX_JOBS = 512  # with the failed ones, which stay until the user removes them
MAX_GRAPH_BYTES = 32 * 1024 * 1024
LOCK_RETRY_SEC = 0.1

SAVING, WAITING, SENT, FAILED = "saving", "waiting", "sent", "failed"
STATES = frozenset({SAVING, WAITING, SENT, FAILED})

# Who paused: the user (until Resume, always), a restart, or Sonder over a problem. The
# last two end when nothing is left to run.
BY_USER, BY_RESTART, BY_SONDER = "user", "restart", "sonder"
PAUSED_BY = frozenset({BY_USER, BY_RESTART, BY_SONDER})
PAUSE_NOT_SAVED = "not_saved"

REASON_INTERRUPTED = "interrupted"
REASON_RESTART_SAVING = "restart_while_saving"
REASON_COPIED = "copied_list"

NOTICE_DAMAGED = "list_damaged"
NOTICE_COPIED = "list_copied"
NOTICES = frozenset({"", NOTICE_DAMAGED, NOTICE_COPIED})

_SENTENCES = {
    "in_use": "Another ComfyUI server on this port is using the job list.",
    "no_locks": "The drive of ComfyUI's user folder has no file locks, so Sonder can't keep jobs there.",
    "no_folder": "Sonder can't create its jobs folder in ComfyUI's user folder.",
    "unreadable": "Sonder can't read its job list right now.",
    "newer": "The job list was written by a newer version of Sonder.",
    "closed": "The job list is not open.",
    "not_saved": "Sonder can't save the job list.",
    "full": f"No more than {MAX_WAITING} jobs can wait at once.",
    "clear_failed": "There are too many failed jobs. Open Jobs and clear some, then try again.",
    "too_large": "This workflow is too large to keep as a job.",
    "canceled": "Generate was canceled.",
    "gone": "This job is no longer in the list.",
    "running": "This job has already started.",
    "busy": "Another job is already running.",
    "graph_damaged": "This job's saved workflow is missing or damaged.",
    "graph_unreadable": "Sonder can't read this job's saved workflow right now.",
    "not_kept": "Sonder couldn't keep this job's timeline.",
    # Why the line paused itself (`job_line`).
    "unreachable": "Sonder couldn't reach ComfyUI to send the next job.",
    "comfyui_error": "ComfyUI didn't take the next job.",
    "no_gate": "Another node pack replaced ComfyUI's queue, so Sonder can't send jobs.",
    "unsupported": "This ComfyUI can't run Sonder's jobs.",
    "comfyui_too_old": "Generate needs ComfyUI 0.42 or newer.",
    "tls_unsupported": "Sonder App does not support ComfyUI over HTTPS yet.",
    "projects_missing": "The project folders of the waiting jobs can't be read.",
    "line_error": "Something went wrong while sending the next job.",
    REASON_INTERRUPTED: "Interrupted. It may have finished.",
    REASON_RESTART_SAVING: "ComfyUI closed before this job's timeline was kept.",
    REASON_COPIED: "This job came with a copied user folder; its timeline belongs to the original.",
    NOTICE_DAMAGED: "The job list was damaged, so the jobs that waited are lost.",
    NOTICE_COPIED: "The job list came with a copied user folder, so its jobs can't run here.",
}

_LIST_ID = re.compile(r"[0-9a-f]{12}")
_JOB_ID = re.compile(r"j-[0-9a-f]{12}")
_SEED = re.compile(r"-?[0-9]{1,40}")
_GRAPH_NAME = re.compile(r"g-([1-9][0-9]{0,14})\.json")
_READ_RETRY_DELAYS = (0.025, 0.05, 0.1, 0.2, None)


class JobStoreError(Exception):
    """A change the list refused. ``code`` says why; ``str()`` is a sentence for the user
    and never holds a path."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(sentence(code))


def sentence(code: str) -> str:
    return _SENTENCES.get(code, "Sonder can't use its job list.")


def has_sentence(code: str) -> bool:
    return code in _SENTENCES


def jobs_folder() -> str:
    """This server's folder, by port (two servers can run from one install), or ""."""
    base = sdk_paths.sonder_user_dir()
    if not base:
        return ""
    from .sdk_proxy import own_port
    try:
        port = own_port()
    except ImportError:  # not inside ComfyUI (tests)
        return ""
    return os.path.join(base, "jobs", str(port))


def _off_loop() -> None:
    from .project_manager import _assert_lock_off_loop
    _assert_lock_off_loop()


# ---------------------------------------------------------------------------
# What a Generate runs
# ---------------------------------------------------------------------------

def graph_payload(prompt: dict, editor_key: str, seed_targets: Iterable[dict],
                  controls_delta: Any = None) -> bytes:
    """The bytes of a ``g-`` file, checked before any seed moves: ``too_large`` or
    ``graph_damaged`` is raised here, never after the Generate was accepted.

    ``seed_targets`` is ``[{"binding_id", "targets": [[node key, input name], …]}, …]``.
    """
    data = {"version": VERSION, "prompt": prompt, "editor_key": str(editor_key or ""),
            "seed_targets": [{"binding_id": str(item["binding_id"]),
                              "targets": [[str(path), str(name)] for path, name in item["targets"]]}
                             for item in seed_targets],
            "controls_delta": controls_delta}
    if _graph_problem(data):
        raise JobStoreError("graph_damaged")
    try:
        # As ComfyUI would get it, a lone surrogate included.
        payload = json_text.dumps_utf8(data, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise JobStoreError("graph_damaged") from exc
    if len(payload) > MAX_GRAPH_BYTES:
        raise JobStoreError("too_large")
    return payload


def _graph_problem(data: Any) -> str:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return "version"
    prompt, editor_key, targets = data.get("prompt"), data.get("editor_key"), data.get("seed_targets")
    editor = prompt.get(editor_key) if isinstance(prompt, dict) and isinstance(editor_key, str) else None
    if not isinstance(editor, dict) or editor.get("class_type") != "SonderEditor":
        return "editor"
    if not isinstance(targets, list):
        return "seed targets"
    for item in targets:
        if not isinstance(item, dict) or not isinstance(item.get("binding_id"), str) or not isinstance(
                item.get("targets"), list):
            return "seed targets"
        for target in item["targets"]:
            if not (isinstance(target, list) and len(target) == 2 and all(isinstance(part, str) for part in target)):
                return "seed targets"
            node = prompt.get(target[0])
            if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
                return "seed targets"
    return ""


# ---------------------------------------------------------------------------
# The list file
# ---------------------------------------------------------------------------

def _is_int(value: Any, least: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def _pin_problem(pin: Any, list_id: str, number: str) -> str:
    from .project_run_pins import kept_name_parts
    if pin is None:
        return ""
    if not isinstance(pin, dict) or not _is_int(pin.get("size")) or not _is_int(pin.get("mtime_ns")):
        return "pin"
    parts = kept_name_parts(pin.get("name"))
    # Checked, because a file with this name is later opened and deleted.
    return "" if parts == (list_id, int(number)) else "pin name"


def _problem(doc: Any) -> str:
    """Why ``doc`` is not a list this version wrote, or "". Every field is checked: a
    list that is half right is never guessed at."""
    if not isinstance(doc, dict):
        return "not an object"
    if not isinstance(doc.get("id"), str) or not _LIST_ID.fullmatch(doc["id"]):
        return "id"
    if not isinstance(doc.get("path"), str) or not doc["path"]:
        return "path"
    if not _is_int(doc.get("next"), 1):
        return "next"
    paused = doc.get("paused")
    if paused is not None and not (isinstance(paused, dict) and paused.get("by") in PAUSED_BY
                                   and isinstance(paused.get("code"), str)):
        return "paused"
    if doc.get("notice", "") not in NOTICES:
        return "notice"
    generates, jobs, order = doc.get("generates"), doc.get("jobs"), doc.get("order")
    if not isinstance(generates, dict) or not isinstance(jobs, dict) or not isinstance(order, list):
        return "shape"
    for number, generate in generates.items():
        if not re.fullmatch(r"[1-9][0-9]{0,14}", number) or int(number) >= doc["next"]:
            return "generate number"
        if not isinstance(generate, dict) or any(
                not isinstance(generate.get(key), str) or not generate[key] for key in ("project", "project_dir")):
            return "generate"
        aliases = generate.get("aliases", [])  # the ids the project's events go to
        if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
            return "generate"
        if not isinstance(generate.get("added"), (int, float)) or isinstance(generate.get("added"), bool):
            return "generate"
        if "pin" not in generate or _pin_problem(generate["pin"], doc["id"], number):
            return "pin"
    sent = 0
    for job_id, job in jobs.items():
        if not _JOB_ID.fullmatch(job_id) or not isinstance(job, dict) or job.get("state") not in STATES:
            return "job"
        if not isinstance(job.get("generate"), str) or job["generate"] not in generates:
            return "job"
        if not _is_int(job.get("index"), 1) or not _is_int(job.get("count"), 1):
            return "job"
        seeds, reason = job.get("seeds"), job.get("reason")
        if not isinstance(seeds, dict) or not all(isinstance(v, str) and _SEED.fullmatch(v) for v in seeds.values()):
            return "seeds"
        if reason is not None and not (isinstance(reason, dict) and isinstance(reason.get("code"), str)
                                       and isinstance(reason.get("text"), str)
                                       and isinstance(reason.get("detail", ""), str)):
            return "reason"
        if not isinstance(job.get("ended", 0), (int, float)):
            return "job"
        pinned = generates[job["generate"]]["pin"] is not None
        if job["state"] in (WAITING, SENT) and not pinned or job["state"] == SAVING and pinned:
            return "job without its timeline"
        sent += job["state"] == SENT
    if sent > 1:
        return "two sent jobs"
    runnable = [job_id for job_id, job in jobs.items() if job["state"] != FAILED]
    if not all(isinstance(item, str) for item in order) or sorted(order) != sorted(runnable):
        return "order"
    return ""


def _reason(code: str, text: str = "", detail: str = "") -> dict:
    # Scrubbed: ComfyUI's text can hold what UTF-8 cannot, and one such character would
    # keep the whole list from being saved.
    reason = {"code": str(code), "text": json_text.scrub(str(text or sentence(code)))[:500]}
    if detail:
        reason["detail"] = json_text.scrub(str(detail))[:500]
    return reason


def _read(path: str) -> bytes:
    for delay in _READ_RETRY_DELAYS:
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def _pin_names(doc: dict) -> dict[str, str]:
    """``{kept pin name: project folder}`` of a list."""
    return {generate["pin"]["name"]: generate["project_dir"]
            for generate in doc["generates"].values() if generate["pin"]}


class JobStore:
    """One server's job list. One instance per folder; thread-safe."""

    def __init__(self, folder: str, *, pins: Any = None, clock: Callable[[], float] = time.time,
                 on_change: Callable[[], None] | None = None):
        self._folder = folder
        self._clock = clock
        # Told after every change, on the thread that made it, inside the change: it may
        # only pass the word on.
        self._on_change = on_change
        # Who works on pin files, on its own thread: `run_cutoff`, or a test's stand-in.
        self._pins = pins
        self._change = threading.RLock()  # one change at a time, its disk write included
        self._guard = threading.Lock()  # the published fields below; never held over I/O
        self._lock: ProjectFileLock | None = None
        self._doc: dict | None = None  # published; never edited in place
        self._saved = True
        self._saved_names: dict[str, str] = {}
        self._reserved: dict[str, str] = {}  # kept pins being made: name -> project folder
        self._known: dict[str, str] = {}  # every name this process has yet to let go
        self._keeping: dict[str, str] = {}  # Generates still being kept -> their pin's name
        self._rooms: dict[str, int] = {}
        self._revision = 0
        self._code = "closed"
        self._from_before: frozenset[str] = frozenset()  # what waited when the list was loaded

    # -- opening ------------------------------------------------------------------

    def open(self, wait: float = 0.0) -> dict:
        """Take the lock and load the list; again after a failure, to try again. ``wait``
        seconds are given to a server that is just closing. Returns `status`."""
        _off_loop()
        with self._change:
            if self._doc is not None:
                return self.status()
            if self._lock is None:
                code = self._take_lock(wait)
                if code:
                    return self._closed(code)
            try:
                doc, changed = self._load()
            except JobStoreError as exc:
                # The lock stays: the list is this server's, only not readable yet.
                return self._closed(exc.code)
            names = _pin_names(doc)
            with self._guard:
                self._saved_names = dict(names)
                self._known.update(names)
            self._from_before = frozenset(doc["order"])
            self._publish(doc, saved=not changed)
            if changed:
                self._commit(doc, required=False, pause=False)
            else:
                self._clean_folder(doc)
            return self.status()

    def _take_lock(self, wait: float) -> str:
        if not self._folder:
            return "no_folder"
        try:
            os.makedirs(self._folder, exist_ok=True)
        except OSError:
            logger.warning("Could not make the Sonder jobs folder", exc_info=True)
            return "no_folder"
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            lock = ProjectFileLock(self._folder, LOCK_FILE)
            try:
                outcome = lock.try_acquire()
            except OSError:
                logger.warning("Could not open the Sonder job list's lock", exc_info=True)
                return "unreadable"
            if outcome == HELD:
                self._lock = lock
                return ""
            if outcome == UNSUPPORTED:
                return "no_locks"
            if time.monotonic() >= deadline:
                return "in_use"
            time.sleep(LOCK_RETRY_SEC)

    def _closed(self, code: str) -> dict:
        with self._guard:
            self._code = code
        return self.status()

    def _load(self) -> tuple[dict, bool]:
        """``(list, whether it differs from the file)``; raises ``unreadable`` or ``newer``."""
        path = os.path.join(self._folder, LINE_FILE)
        here = os.path.normcase(os.path.realpath(self._folder))
        try:
            raw = _read(path)
        except FileNotFoundError:
            return self._empty(here), False
        except OSError as exc:
            logger.warning("Could not read the Sonder job list", exc_info=True)
            raise JobStoreError("unreadable") from exc
        try:
            doc = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError) as exc:
            doc, problem = None, str(exc)
        else:
            version = doc.get("version") if isinstance(doc, dict) else None
            if _is_int(version, VERSION + 1):
                raise JobStoreError("newer")
            problem = "version" if version != VERSION else _problem(doc)
        if problem:
            self._set_aside(problem)
            # Saved with the new list, so it is told until the user has seen it.
            return {**self._empty(here), "notice": NOTICE_DAMAGED}, True
        return self._after_restart(doc, here)

    @staticmethod
    def _empty(here: str) -> dict:
        return {"version": VERSION, "id": secrets.token_hex(6), "path": here, "next": 1,
                "notice": "", "paused": None, "order": [], "generates": {}, "jobs": {}}

    def _set_aside(self, problem: str) -> None:
        """Move a damaged list and its workflows into a folder of their own: kept for a
        person, never read again. Raises ``unreadable`` when the list cannot be moved."""
        aside = os.path.join(self._folder, f"damaged-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}")
        try:
            os.makedirs(aside)
            os.replace(os.path.join(self._folder, LINE_FILE), os.path.join(aside, LINE_FILE))
        except OSError as exc:
            logger.warning("The damaged Sonder job list (%s) could not be moved aside", problem, exc_info=True)
            try:
                os.rmdir(aside)
            except OSError:
                pass
            raise JobStoreError("unreadable") from exc
        logger.warning("The Sonder job list was damaged (%s). It was moved to %s and a new one started.",
                       problem, aside)
        for name in self._listing():
            if _GRAPH_NAME.fullmatch(name):
                try:
                    os.replace(os.path.join(self._folder, name), os.path.join(aside, name))
                except OSError:
                    logger.debug("Could not move %s aside", name, exc_info=True)

    def _after_restart(self, doc: dict, here: str) -> tuple[dict, bool]:
        before = copy.deepcopy(doc)
        jobs, now = doc["jobs"], self._clock()
        if doc["path"] != here:
            # A copied (or moved) user folder. The kept pins belong to the original, so
            # this list takes a name of its own and lets go of none of them.
            doc.update(id=secrets.token_hex(6), path=here)
            for generate in doc["generates"].values():
                generate["pin"] = None
            for job in jobs.values():
                if job["state"] != FAILED:
                    job.update(state=FAILED, reason=_reason(REASON_COPIED), ended=now)
            if jobs:
                doc["notice"] = NOTICE_COPIED
        interrupted = [job_id for job_id in doc["order"] if jobs[job_id]["state"] == SENT]
        for job_id in interrupted:
            jobs[job_id].update(state=WAITING, reason=_reason(REASON_INTERRUPTED))
        for job in jobs.values():
            if job["state"] == SAVING:
                job.update(state=FAILED, reason=_reason(REASON_RESTART_SAVING), ended=now)
        doc["order"] = interrupted + [job_id for job_id in doc["order"]
                                      if job_id not in interrupted and jobs[job_id]["state"] != FAILED]
        if doc["order"] and (doc["paused"] or {}).get("by") != BY_USER:
            doc["paused"] = {"by": BY_RESTART, "code": ""}
        _tidy(doc)
        return doc, doc != before

    def close(self) -> None:
        """Let go of the list (the server stops). Unsaved endings get one more try."""
        with self._change:
            if self._doc is not None:
                self.flush()
            with self._guard:
                keeping, self._keeping = self._keeping, {}
            for number in keeping:
                self._pin_worker().cancel_keep(number)
            with self._guard:
                self._doc, self._code = None, "closed"
                self._saved = True
                self._saved_names, self._reserved, self._known, self._rooms = {}, {}, {}, {}
            lock, self._lock = self._lock, None
            if lock is not None:
                lock.release()

    # -- reading (never blocks) ---------------------------------------------------

    def status(self) -> dict:
        """``{ok, code, text, notice, saved, revision}``."""
        with self._guard:
            code = "" if self._doc is not None else self._code
            return {"ok": not code, "code": code, "text": sentence(code) if code else "",
                    "notice": self._doc.get("notice", "") if self._doc is not None else "", "saved": self._saved, "revision": self._revision}

    def snapshot(self) -> dict:
        """A copy of the list: ``{revision, id, paused, order, generates, jobs}``."""
        with self._guard:
            doc, revision = self._doc, self._revision
        if doc is None:
            raise JobStoreError(self.status()["code"] or "closed")
        return {"revision": revision, **{key: copy.deepcopy(doc[key])
                                         for key in ("id", "paused", "order", "generates", "jobs")}}

    def view(self) -> dict | None:
        """The published list itself, or None while there is none: to read, never to
        change. A later change publishes another one."""
        with self._guard:
            return self._doc

    def is_from_before(self, job_id: str) -> bool:
        """Whether the job waited already when this server loaded the list."""
        return job_id in self._from_before

    @property
    def list_id(self) -> str:
        """The id in this list's kept pins, or "" while it is not loaded."""
        with self._guard:
            return self._doc["id"] if self._doc is not None else ""

    def where(self, name: str) -> str | None:
        """The project folder a kept pin still belongs to, or "" when nobody needs it:
        not this list in memory, nor the last one saved, nor a pin being made. None
        while the list is not loaded, and cannot say."""
        with self._guard:
            return self._known.get(name, "") if self._doc is not None else None

    def graph(self, number: str) -> dict:
        """What Generate ``number`` runs. ``graph_damaged`` for a missing or damaged file,
        ``graph_unreadable`` for one that cannot be read right now."""
        _off_loop()
        try:
            data = json.loads(_read(self._graph_path(number)).decode("utf-8"))
        except (FileNotFoundError, ValueError, RecursionError) as exc:
            raise JobStoreError("graph_damaged") from exc
        except OSError as exc:
            raise JobStoreError("graph_unreadable") from exc
        if _graph_problem(data):
            raise JobStoreError("graph_damaged")
        return data

    # -- room for a Generate --------------------------------------------------------

    def reserve_room(self, count: int) -> str:
        """Hold room for ``count`` jobs, before a Generate first waits. Raises ``full`` or
        ``clear_failed``. `add` lets it go, whatever it answers; else `release_room`."""
        with self._guard:
            if self._doc is None:
                raise JobStoreError(self._code)
            held = sum(self._rooms.values()) + int(count)
            states = [job["state"] for job in self._doc["jobs"].values()]
            if sum(state in (SAVING, WAITING) for state in states) + held > MAX_WAITING:
                raise JobStoreError("full")
            if len(states) + held > MAX_JOBS:
                raise JobStoreError("clear_failed")
            room = uuid.uuid4().hex
            self._rooms[room] = int(count)
            return room

    def release_room(self, room: str) -> None:
        with self._guard:
            self._rooms.pop(room, None)

    # -- changes that count only once saved -----------------------------------------

    def add(self, generate: dict, payload: bytes, seeds: list[dict], *, room: str,
            wanted: Callable[[], bool] = lambda: True) -> tuple[str, list[str]]:
        """Add one Generate, ``saving`` until `mark_ready`: ``(number, job ids)``.

        ``generate`` has ``project`` and ``project_dir`` and whatever a row shows.
        ``wanted`` is asked under the list's own lock right before the save: a cancel
        came before it, and nothing is added (``canceled``), or comes after it and finds
        the jobs. Call `keep_timeline` next, whatever happened to the caller meanwhile:
        without it the jobs stay ``saving``.
        """
        try:
            return self._add(generate, payload, seeds, room, wanted)
        finally:
            self.release_room(room)

    def _add(self, generate: dict, payload: bytes, seeds: list[dict], room: str,
             wanted: Callable[[], bool]) -> tuple[str, list[str]]:
        with self._changing() as doc:
            with self._guard:
                held = self._rooms.get(room, 0)
            if not seeds or held < len(seeds):
                raise JobStoreError("full")
            number = str(doc["next"])
            doc["next"] += 1
            doc["generates"][number] = {**json_text.scrub(copy.deepcopy(generate)), "added": self._clock(), "pin": None}
            job_ids = [_new_job_id() for _ in seeds]
            for index, (job_id, values) in enumerate(zip(job_ids, seeds), start=1):
                doc["jobs"][job_id] = {"generate": number, "index": index, "count": len(seeds),
                                       "seeds": {str(key): str(value) for key, value in values.items()},
                                       "state": SAVING, "reason": None}
            doc["order"].extend(job_ids)
            if _problem(doc):
                raise JobStoreError("graph_damaged")
            try:
                sdk_paths.write_bytes_atomic(self._graph_path(number), payload, fsync=True)
                if not wanted():
                    raise JobStoreError("canceled")
                self._commit(doc, required=True)
            except BaseException as exc:
                self._remove(f"g-{number}.json")
                if isinstance(exc, OSError):
                    logger.warning("Could not save a Generate's workflow", exc_info=True)
                    raise JobStoreError("not_saved") from exc
                raise
            return number, job_ids

    def mark_sent(self, job_id: str) -> dict:
        """The job is about to be sent; returns it with its Generate. Must have returned
        before anything goes out. ``busy`` while another one is ``sent``."""
        with self._changing() as doc:
            job = _job(doc, job_id)
            if job["state"] != WAITING:
                raise JobStoreError("running" if job["state"] == SENT else "gone")
            if any(other["state"] == SENT for other in doc["jobs"].values()):
                raise JobStoreError("busy")
            job.update(state=SENT, reason=None)
            self._commit(doc, required=True)
            return {**copy.deepcopy(job), "id": job_id,
                    "generate_info": copy.deepcopy(doc["generates"][job["generate"]])}

    def move(self, job_id: str, before: str | None) -> None:
        """Put a waiting job before another one, or last. Nothing goes before the job
        that is running: moved there, it goes right after it."""
        with self._changing() as doc:
            if _job(doc, job_id)["state"] not in (SAVING, WAITING):
                raise JobStoreError("running" if doc["jobs"][job_id]["state"] == SENT else "gone")
            if before is not None and before not in doc["order"]:
                raise JobStoreError("gone")
            if before == job_id:
                return
            order = doc["order"]
            order.remove(job_id)
            if before is None:
                order.append(job_id)
            else:
                at = order.index(before)
                order.insert(at + (doc["jobs"][before]["state"] == SENT), job_id)
            self._commit(doc, required=True)

    def retry(self, job_ids: Iterable[str]) -> dict[str, str]:
        """Run failed jobs again, at the end, under new ids: ``{old: new}``. Leaves out
        those whose timeline was never kept, and those past the limit."""
        with self._changing() as doc:
            with self._guard:
                left = MAX_WAITING - sum(self._rooms.values())
            left -= sum(job["state"] in (SAVING, WAITING) for job in doc["jobs"].values())
            renamed: dict[str, str] = {}
            for job_id in dict.fromkeys(job_ids):
                job = doc["jobs"].get(job_id)
                if (job is None or job["state"] != FAILED or left <= 0
                        or doc["generates"][job["generate"]]["pin"] is None):
                    continue
                new_id, left = _new_job_id(), left - 1
                del doc["jobs"][job_id]
                job.pop("ended", None)
                doc["jobs"][new_id] = {**job, "state": WAITING, "reason": None}
                doc["order"].append(new_id)
                renamed[job_id] = new_id
            if renamed:
                self._commit(doc, required=True)
            return renamed

    # -- changes that count at once ---------------------------------------------------

    def mark_ready(self, number: str, pin: dict) -> bool:
        """A Generate's timeline is kept: its jobs wait. False when none is left, and the
        pin is then nobody's. ``pin`` is ``{name, size, mtime_ns}``."""
        with self._changing() as doc:
            pin = {key: pin[key] for key in ("name", "size", "mtime_ns")}
            saving = [job for job in doc["jobs"].values() if job["generate"] == number and job["state"] == SAVING]
            if not saving or _pin_problem(pin, doc["id"], number):
                return False
            doc["generates"][number]["pin"] = pin
            for job in saving:
                job["state"] = WAITING
            self._commit(doc, required=False)
            return True

    def mark_unsent(self, job_id: str) -> bool:
        """The job certainly did not reach ComfyUI: it waits again, in its place."""
        with self._changing() as doc:
            job = doc["jobs"].get(job_id)
            if job is None or job["state"] != SENT:
                return False
            job["state"] = WAITING
            self._commit(doc, required=False)
            return True

    def end(self, job_id: str) -> bool:
        """A sent job ran to its end or was canceled: it leaves the list. Returns whether
        that is saved."""
        with self._changing() as doc:
            job = doc["jobs"].get(job_id)
            if job is not None and job["state"] == SENT:
                del doc["jobs"][job_id]
                doc["order"].remove(job_id)
                return self._commit(doc, required=False)
            return self._saved

    def fail(self, job_ids: Iterable[str], code: str, text: str = "", detail: str = "") -> bool:
        """These jobs failed. Returns whether that is saved. ``detail`` is ComfyUI's own
        error text; it can name server paths, and stays on disk until the job is removed or
        runs again."""
        with self._changing() as doc:
            changed = False
            for job_id in dict.fromkeys(job_ids):
                job = doc["jobs"].get(job_id)
                if job is None or job["state"] == FAILED:
                    continue
                job.update(state=FAILED, reason=_reason(code, text, detail), ended=self._clock())
                doc["order"].remove(job_id)
                changed = True
            return self._commit(doc, required=False) if changed else self._saved

    def fail_saving(self, number: str, code: str, text: str = "") -> bool:
        """A Generate's timeline could not be kept: its jobs failed."""
        with self._changing() as doc:
            return self.fail([job_id for job_id, job in doc["jobs"].items()
                              if job["generate"] == number and job["state"] == SAVING], code, text)

    def remove(self, job_ids: Iterable[str], *, failed: bool = True) -> dict:
        """Remove jobs that are not running: ``{removed, running, saved}``. ``running``
        ones are left alone; canceling those is the line's. ``failed=False`` leaves
        failed ones too."""
        with self._changing() as doc:
            return self._remove_jobs(doc, [job_id for job_id in job_ids
                                           if failed or doc["jobs"].get(job_id, {}).get("state") != FAILED])

    def remove_where(self, unwanted: Callable[[dict, dict], bool]) -> dict:
        """`remove` every job for which ``unwanted(job, its Generate)`` holds. Asked under
        the list's lock, like `add`'s ``wanted``: a Generate being added is refused by
        that one or found by this one."""
        with self._changing() as doc:
            return self._remove_jobs(doc, [job_id for job_id, job in doc["jobs"].items()
                                           if unwanted(job, doc["generates"][job["generate"]])])

    def _remove_jobs(self, doc: dict, job_ids: Iterable[str]) -> dict:
        removed, running = [], []
        for job_id in dict.fromkeys(job_ids):
            job = doc["jobs"].get(job_id)
            if job is None:
                continue
            if job["state"] == SENT:
                running.append(job_id)
                continue
            del doc["jobs"][job_id]
            if job_id in doc["order"]:
                doc["order"].remove(job_id)
            removed.append(job_id)
        saved = self._commit(doc, required=False) if removed else self._saved
        return {"removed": removed, "running": running, "saved": saved}

    def pause(self, by: str = BY_USER, code: str = "") -> None:
        """Send nothing more. A pause by the user is never replaced by Sonder's own."""
        if by not in PAUSED_BY:
            raise ValueError("unknown pause")
        with self._changing() as doc:
            if by != BY_USER and (doc["paused"] or {}).get("by") == BY_USER:
                return
            doc["paused"] = {"by": by, "code": str(code)}
            self._commit(doc, required=False)

    def resume(self) -> None:
        with self._changing() as doc:
            if doc["paused"] is None:
                return
            doc["paused"] = None
            self._commit(doc, required=False)

    def dismiss_notice(self) -> None:
        """The user has seen `status`'s ``notice``."""
        with self._changing() as doc:
            if doc.get("notice"):
                doc["notice"] = ""
                self._commit(doc, required=False, pause=False)

    def flush(self) -> bool:
        """Save what is not saved yet. Returns whether everything is."""
        with self._change:
            if self._doc is None or self._saved:
                return self._saved
            return self._commit(copy.deepcopy(self._doc), required=False, pause=False)

    # -- kept pins --------------------------------------------------------------------

    def waiting_for(self, number: str) -> dict | None:
        """What a Generate still ``saving`` waits for: ``{left, kinds, text}``, or None."""
        return self._pin_worker().keep_waiting(number)

    def keep_timeline(self, number: str, editor_key: str, stamp: dict) -> None:
        """Have the timeline of a Generate just added kept, once the edits made before its
        click are saved. Returns at once; its jobs then become ``waiting``, or ``failed``
        with the reason. Removing the last of them ends it (`_commit`).

        The kept pin's name is protected from now on: before its file exists, until the
        list names it, or nobody wants it."""
        from .project_run_pins import new_kept_name
        with self._changing() as doc:
            generate = doc["generates"].get(number)
            if generate is None or generate["pin"] is not None or number in self._keeping:
                return
            name = new_kept_name(doc["id"], int(number))
            with self._guard:
                self._reserved[name] = self._known[name] = generate["project_dir"]
                self._keeping[number] = name

            def done(kept: dict | None, message: str) -> bool:
                try:
                    with self._change:
                        with self._guard:
                            self._keeping.pop(number, None)
                        if self._doc is None:
                            return False
                        if kept is None:
                            self.fail_saving(number, "not_kept", message)
                            return False
                        return self.mark_ready(number, kept)
                finally:
                    self._release_name(name)

            try:
                self._pin_worker().keep_for_job(number, editor_key, generate["project"], stamp, name, done)
            except Exception:
                logger.exception("Could not ask for a job's timeline")
                done(None, "")

    def _release_name(self, name: str) -> None:
        """The making of a kept pin is over. A name no list took is let go."""
        with self._guard:
            self._reserved.pop(name, None)
        self._let_go_pins()

    def _pin_worker(self) -> Any:
        if self._pins is not None:
            return self._pins
        from . import run_cutoff
        return run_cutoff

    def _end_keeping(self, doc: dict) -> None:
        """Nobody waits for the timeline of a Generate whose jobs are gone or failed."""
        saving = {job["generate"] for job in doc["jobs"].values() if job["state"] == SAVING}
        with self._guard:
            over = {number: name for number, name in self._keeping.items() if number not in saving}
            for number, name in over.items():
                del self._keeping[number]
                self._reserved.pop(name, None)
        for number in over:
            self._pin_worker().cancel_keep(number)

    def _let_go_pins(self) -> None:
        """Ask for the deletion of kept pins neither this list, nor the last saved one,
        nor a pin being made names."""
        with self._guard:
            if self._doc is None:
                return
            needed = set(_pin_names(self._doc)) | set(self._saved_names) | set(self._reserved)
            gone = {name: folder for name, folder in self._known.items() if name not in needed}
            for name in gone:
                del self._known[name]
        for name, folder in gone.items():
            try:
                self._pin_worker().request_drop(folder, name)
            except Exception:
                logger.exception("Could not ask for a kept pin's deletion")  # the sweep has it

    # -- the one change ----------------------------------------------------------------

    def _changing(self) -> "_Change":
        _off_loop()
        return _Change(self)

    def _commit(self, doc: dict, *, required: bool, pause: bool = True) -> bool:
        """Save ``doc`` and publish it. ``required``: a failed save publishes nothing and
        raises ``not_saved``. Otherwise it is published all the same, unsaved, and the
        list pauses (``pause=False``: not when only trying again)."""
        _tidy(doc)
        try:
            sdk_paths.write_json_atomic(os.path.join(self._folder, LINE_FILE), doc, fsync=True)
        except Exception as exc:
            logger.warning("Could not save the Sonder job list", exc_info=True)
            if required:
                raise JobStoreError("not_saved") from exc
            if pause and doc["paused"] is None:
                doc["paused"] = {"by": BY_SONDER, "code": PAUSE_NOT_SAVED}
                _tidy(doc)
            self._publish(doc, saved=False)
            self._end_keeping(doc)
            return False
        self._publish(doc, saved=True)
        self._end_keeping(doc)
        self._let_go_pins()
        self._clean_folder(doc)
        return True

    def _publish(self, doc: dict, *, saved: bool) -> None:
        with self._guard:
            self._doc = doc
            self._saved = saved
            self._revision += 1
            names = _pin_names(doc)
            self._known.update(names)
            if saved:
                self._saved_names = names
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                logger.exception("Telling of a change to the Sonder job list failed")

    # -- the folder ----------------------------------------------------------------------

    def _graph_path(self, number: str) -> str:
        return os.path.join(self._folder, f"g-{int(number)}.json")

    def _listing(self) -> list[str]:
        try:
            return os.listdir(self._folder)
        except OSError:
            return []

    def _clean_folder(self, doc: dict) -> None:
        """Delete workflows no job needs, and files a crash left half written. Only right
        after ``doc`` was saved, or loaded as it is: the file names what is needed."""
        for name in self._listing():
            match = _GRAPH_NAME.fullmatch(name)
            if (match and match.group(1) not in doc["generates"]
                    or name.endswith(".tmp") and name.startswith(("g-", LINE_FILE))):
                self._remove(name)

    def _remove(self, name: str) -> None:
        try:
            os.remove(os.path.join(self._folder, name))
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug("Could not delete %s from the Sonder jobs folder yet", name, exc_info=True)


class _Change:
    """``with store._changing() as doc``: the list's lock, and a copy to edit. A block
    that raises, or commits nothing, changes nothing."""

    def __init__(self, store: JobStore):
        self._store = store

    def __enter__(self) -> dict:
        store = self._store
        store._change.acquire()
        try:
            if store._doc is None:
                raise JobStoreError(store._code)
            return copy.deepcopy(store._doc)
        except BaseException:
            store._change.release()
            raise

    def __exit__(self, *_exc) -> None:
        self._store._change.release()


def _new_job_id() -> str:
    return f"j-{uuid.uuid4().hex[:12]}"


def _job(doc: dict, job_id: str) -> dict:
    job = doc["jobs"].get(job_id)
    if job is None:
        raise JobStoreError("gone")
    return job


def _tidy(doc: dict) -> None:
    """A Generate goes with its last job, and a pause Sonder made with the last job
    that could run."""
    used = {job["generate"] for job in doc["jobs"].values()}
    doc["generates"] = {number: generate for number, generate in doc["generates"].items() if number in used}
    if not doc["order"] and doc["paused"] is not None and doc["paused"]["by"] != BY_USER:
        doc["paused"] = None
