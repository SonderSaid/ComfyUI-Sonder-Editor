"""The commit journal: who wrote each recent ``project.json`` (Run Marks the Cutoff, Part 2.5).

A queued run reads a pin of its project (`project_run_pins`), taken once the edits made
before Run have saved. An edit another writer saves in between is in the pin, so it is in
the render, and the page that pressed Run says so. This module answers what was saved in
between; which of it is worth saying is `sdk_runs.cutoff_note_overlap`'s.

In memory, per process, per project: the last ``MAX_ENTRIES`` root writes or an hour.
`project_manager.write_project_root` records each one, under the commit lock, right after
the replace. An entry names the root file before and after, whether the version moved, and
who wrote it (`write_request.current_writer`, or Check and repair).

**A root is named by its file:** inode, size and ``mtime_ns`` (`identity_of`), never its
content. The root is only ever replaced, so a new root is a new file, and a run pin is a
link to one; comparing costs a ``stat``. A pin that is a copy carries the identity of the
root it was copied from.

**A gap is never guessed over.** `changes` follows the entries from the root at the
baseline to the pinned one. When each starts where the one before ended, nothing else
wrote the project and the answer is certain. Anything else (another ComfyUI server, a
tool, an entry this module failed to record or has let go) breaks the chain, and the
answer says so. The root at the baseline is taken as such when this process wrote it, or
when its own time is not after the baseline, so a save another server made before the
click is not doubted. A tool that puts a file with an *older* time in place in that
moment (a restored backup) is therefore not seen.

Nothing here raises into a save, takes another lock or imports the project layer.
"""

from __future__ import annotations

import collections
import logging
import os
import threading
import time
from typing import Any, NamedTuple

from . import write_request

logger = logging.getLogger("sonder_editor")

MAX_ENTRIES = 256          # per project
MAX_AGE_SEC = 60 * 60
MAX_PROJECTS = 64
# How long `changes` waits for a write whose root is already visible and whose entry
# is not: the two are microseconds apart.
WAIT_SEC = 1.0


class Identity(NamedTuple):
    """One root file. Equal identities are one committed root."""
    inode: int
    size: int
    mtime_ns: int


class Baseline(NamedTuple):
    """A moment: the journal's position (over every project) and the wall clock."""
    position: int
    at: float


class Entry(NamedTuple):
    position: int
    at: float
    # An `Identity`; None when it could not be read; `ABSENT` for no file (a creation).
    before: Any
    after: Any
    bumped: bool
    # ``{"kind": "edit" | "client" | "repair" | "", "page_id", "edit_id", "before"}``.
    writer: dict


ABSENT = "absent"


class _Log:
    __slots__ = ("entries", "evicted_through", "writing")

    def __init__(self):
        self.entries: collections.deque[Entry] = collections.deque()
        self.evicted_through = 0   # the position of the newest entry let go
        # Writes between their start and their entry (two only where two processes
        # share a folder without a lock: this process's are one at a time).
        self.writing = 0


_LOCK = threading.Lock()
_CHANGED = threading.Condition(_LOCK)
_LOGS: "collections.OrderedDict[str, _Log]" = collections.OrderedDict()
_POSITION = [0]
# The newest position of any log let go whole.
_DROPPED_THROUGH = [0]


def _key(project_dir: Any) -> str:
    path = str(project_dir or "")
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def identity_of(info: os.stat_result) -> Identity:
    return Identity(int(info.st_ino), int(info.st_size), int(info.st_mtime_ns))


def _root_identity(project_file: str) -> Any:
    try:
        return identity_of(os.stat(project_file))
    except FileNotFoundError:
        return ABSENT
    except OSError:
        return None


def baseline() -> Baseline:
    """Now. Cheap and lock-light: callable on the event loop and under other locks."""
    with _LOCK:
        return Baseline(_POSITION[0], time.time())


# -- recording (the writer, under the project commit lock) --------------------------------

def begin(project_dir: str, project_file: str) -> dict | None:
    """A root write is starting: the ticket `record` and `end` take. Never raises."""
    try:
        ticket = {"key": _key(project_dir), "file": project_file,
                  "before": _root_identity(project_file), "open": True}
        with _LOCK:
            log = _LOGS.get(ticket["key"])
            if log is None:
                log = _LOGS[ticket["key"]] = _Log()
            _LOGS.move_to_end(ticket["key"])
            log.writing += 1
            ticket["log"] = log
            _trim_logs_locked()
        return ticket
    except Exception:
        logger.debug("The commit journal could not note a write", exc_info=True)
        return None


def record(ticket: dict | None, *, bumped: bool, repair: bool = False) -> None:
    """The new root is in place. Never raises; an entry that could not be made leaves a
    gap the next `changes` sees."""
    if ticket is None:
        return
    try:
        after = _root_identity(ticket["file"])
        writer = write_request.current_writer()
        if repair:
            writer = {**writer, "kind": "repair"}
        now = time.time()
        with _LOCK:
            log = ticket["log"]
            _POSITION[0] += 1
            log.entries.append(Entry(_POSITION[0], now, ticket["before"], after, bool(bumped), writer))
            while log.entries and (len(log.entries) > MAX_ENTRIES
                                   or log.entries[0].at < now - MAX_AGE_SEC):
                log.evicted_through = log.entries.popleft().position
    except Exception:
        logger.debug("The commit journal could not record a write", exc_info=True)
    finally:
        end(ticket)


def end(ticket: dict | None) -> None:
    """The write is over, recorded or not. Idempotent; never raises."""
    if ticket is None or not ticket.get("open"):
        return
    ticket["open"] = False
    log = ticket.get("log")
    if log is None:
        return
    with _LOCK:
        log.writing = max(0, log.writing - 1)
        _CHANGED.notify_all()


def _trim_logs_locked() -> None:
    if len(_LOGS) <= MAX_PROJECTS:
        return
    for key in [key for key, log in _LOGS.items() if not log.writing][:len(_LOGS) - MAX_PROJECTS]:
        log = _LOGS.pop(key)
        newest = log.entries[-1].position if log.entries else log.evicted_through
        _DROPPED_THROUGH[0] = max(_DROPPED_THROUGH[0], newest)


# -- asking (the pin worker) ---------------------------------------------------------------

def changes(project_dir: str, since: Baseline | None, pinned: Any,
            wait: float = WAIT_SEC) -> tuple[list[Entry], bool]:
    """``(entries, certain)``: what was written to the project after ``since`` and up to
    the root ``pinned`` names. ``certain`` is False when something else may have been.

    ``pinned`` is the pinned root's `Identity` (None: unknown). Waits up to ``wait``
    seconds only while a write in this process has made that root visible and not yet
    recorded it. Never under another module's lock.
    """
    key = _key(project_dir)
    deadline = time.monotonic() + max(0.0, wait)
    with _CHANGED:
        while True:
            log = _LOGS.get(key)
            entries = list(log.entries) if log is not None else []
            known = pinned is None or any(pinned in (entry.before, entry.after) for entry in entries)
            left = deadline - time.monotonic()
            if known or log is None or not log.writing or left <= 0:
                break
            _CHANGED.wait(left)
        evicted = max(log.evicted_through if log is not None else 0, _DROPPED_THROUGH[0])
    if since is None or not isinstance(pinned, Identity):
        return [], False
    return _judge(entries, since, pinned, evicted)


def _judge(entries: list[Entry], since: Baseline, pinned: Identity,
           evicted: int) -> tuple[list[Entry], bool]:
    prior = None
    later = []
    for entry in entries:
        if entry.position <= since.position:
            prior = entry
        else:
            later.append(entry)
    within = []
    for index, entry in enumerate(later):
        if entry.after == pinned:
            within = later[:index + 1]
    start = within[0].before if within else pinned
    # The root at the baseline: what this process last wrote before it, or a file whose
    # own time is not later (so nobody, here or elsewhere, wrote one in between).
    certain = evicted <= since.position and (
        start == ABSENT or (prior is not None and prior.after == start)
        or (isinstance(start, Identity) and start.mtime_ns <= since.at * 1e9))
    for before, after in zip(within, within[1:]):
        certain = certain and isinstance(before.after, Identity) and before.after == after.before
    return within, certain


def reset_for_tests() -> None:
    with _LOCK:
        _LOGS.clear()
        _POSITION[0] = 0
        _DROPPED_THROUGH[0] = 0
