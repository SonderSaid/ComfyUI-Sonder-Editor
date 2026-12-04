"""What became of one opted-in scene mutation, for a page that lost its reply.

A scene edit can commit on the server while its reply never reaches the page (a
dropped connection, a reload of the network stack). The page then knows only that it
does not know. Undo and Redo already survive that through restore receipts
(`scene_history_merge.SceneRestoreReceiptStore`); this is the same idea for forward
scene edits (Rollback Phase 4a).

* The page sends ``X-Sonder-Receipt: 1`` beside its request id
  (``write_request.HEADER``). The route `begin`s a receipt on the event loop, before
  it submits the work, and the pool worker that commits `start`s and finishes it, on
  every path. A handler that ends early for any reason calls `abandon`, which fails a
  receipt that never started, so the late worker applies nothing.
* A committed receipt keeps the exact reply bytes, the committed version and the
  change certificate, so the page can finish the edit as if its answer had arrived.
* An id the store has never seen is tombstoned when it is asked about: its answer is
  ``unknown`` for good, and a copy of that request arriving later is refused.

Everything lives in this process's memory: a restart forgets every receipt, and a
page then learns ``unknown``. Pure, with no project imports, guarded by one lock: the
loop begins, queries and abandons, the pool worker starts and finishes.
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

PENDING = "pending"
RUNNING = "running"
COMMITTED = "committed"
REFUSED = "refused"
FAILED = "failed"
TOMBSTONED = "tombstoned"
UNKNOWN = "unknown"

_OPEN = (PENDING, RUNNING)

# Stored replies in all, finished entries, and how long a finished entry or a tombstone
# is kept. A page asks within two minutes of sending (its longest wait), so ten minutes
# leaves room for a slow server without keeping every reply.
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_FINISHED = 1024
DEFAULT_TTL_SECONDS = 600.0
# Tombstones expire by TTL; this cap only bounds a flood of ids never seen.
DEFAULT_MAX_TOMBSTONES = 65536


@dataclass
class _Receipt:
    project_id: str
    scene_id: str
    status: str = PENDING
    body: bytes | None = None
    version: str = ""
    certificate: dict | None = None
    answer_status: int = 0
    answer: dict | None = None
    size: int = 0
    finished_at: float = 0.0


class RequestReceiptStore:
    """Bounded in-memory receipts keyed by normalized request id."""

    def __init__(self, *, max_bytes: int = DEFAULT_MAX_BYTES,
                 max_finished: int = DEFAULT_MAX_FINISHED,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 max_tombstones: int = DEFAULT_MAX_TOMBSTONES,
                 clock=time.monotonic):
        self.max_bytes = max(1, int(max_bytes))
        self.max_finished = max(1, int(max_finished))
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.max_tombstones = max(1, int(max_tombstones))
        self._clock = clock
        self._lock = threading.Lock()
        # Insertion order is begin order; finished entries are evicted oldest first.
        self._entries: OrderedDict[str, _Receipt] = OrderedDict()
        # id -> the time it was tombstoned, in tombstoning order, so expiry prunes
        # from the front. They expire by TTL; the hard cap (oldest dropped) exists
        # only so a flood of never-seen ids cannot grow memory without bound. A cap
        # small enough to be reached by ordinary use would let a final `unknown`
        # turn back into "never seen" and a late copy of that request be admitted,
        # so it is far above anything a page's queries produce in one TTL.
        self._tombstones: OrderedDict[str, float] = OrderedDict()
        self._bytes = 0

    # -- admission and the worker's half -------------------------------------------

    def begin(self, request_id: str, project_id: str, scene_id: str) -> bool:
        """Record ``pending`` for a new id; false for any id already known, tombstones
        included, so the first copy of a request wins and nothing else is done."""
        key = str(request_id or "")
        if not key:
            return False
        with self._lock:
            self._prune_locked()
            if key in self._entries or key in self._tombstones:
                return False
            self._entries[key] = _Receipt(project_id=str(project_id or ""),
                                          scene_id=str(scene_id or ""))
            return True

    def start(self, request_id: str) -> bool:
        """The worker's first step: ``pending`` -> ``running``. False means the
        handler gave up (or an asker abandoned it) before the worker ran, and the
        worker must apply nothing."""
        with self._lock:
            entry = self._entries.get(str(request_id or ""))
            if entry is None or entry.status != PENDING:
                return False
            entry.status = RUNNING
            return True

    def finish_committed(self, request_id: str, body_bytes: bytes, *,
                         version: str = "", certificate: dict | None = None) -> str:
        """Record the committed reply. A reply larger than the whole byte budget is
        recorded ``failed`` instead: keeping it would evict every other receipt.
        Returns the status recorded, or "" when the entry was already finished."""
        body = bytes(body_bytes or b"")
        with self._lock:
            entry = self._open_locked(request_id)
            if entry is None:
                return ""
            if len(body) > self.max_bytes:
                self._finish_locked(entry, FAILED)
                return FAILED
            entry.body = body
            entry.version = str(version or "")
            entry.certificate = dict(certificate) if isinstance(certificate, dict) else None
            self._finish_locked(entry, COMMITTED, size=len(body))
            self._prune_locked()
            return COMMITTED

    def finish_refused(self, request_id: str, status: int, payload: dict) -> str:
        """Record the refusal the handler is about to answer, status and body."""
        # Kept as its own decoded copy, made here (in the caller's thread) so the
        # handler's later use of ``payload`` cannot change it and a query on the
        # loop can hand it out without copying.
        answer = payload if isinstance(payload, dict) else {}
        try:
            text = json.dumps(answer)
            answer, size = json.loads(text), len(text)
        except (TypeError, ValueError):
            answer, size = {}, 0
        with self._lock:
            entry = self._open_locked(request_id)
            if entry is None:
                return ""
            if size > self.max_bytes:
                self._finish_locked(entry, FAILED)
                return FAILED
            entry.answer_status = int(status)
            entry.answer = answer
            self._finish_locked(entry, REFUSED, size=size)
            self._prune_locked()
            return REFUSED

    def finish_failed(self, request_id: str) -> str:
        with self._lock:
            entry = self._open_locked(request_id)
            if entry is None:
                return ""
            self._finish_locked(entry, FAILED)
            self._prune_locked()
            return FAILED

    def abandon(self, request_id: str) -> bool:
        """``pending`` -> ``failed`` only. Called by a handler that ends without its
        worker (cancelled while queued, the pool stopped); harmless after a finish
        and while the worker runs, which finishes it itself."""
        with self._lock:
            entry = self._entries.get(str(request_id or ""))
            if entry is None or entry.status != PENDING:
                return False
            self._finish_locked(entry, FAILED)
            self._prune_locked()
            return True

    # -- the asker's half ---------------------------------------------------------

    def query(self, request_id: str, project_id: str, scene_id: str, *,
              abandon: bool = False) -> dict:
        """What became of ``request_id``, for the page that sent it.

        Answers only when the project and scene match the receipt; a mismatch
        answers ``unknown`` and leaves the entry alone. An id never seen is
        tombstoned (idempotently) and answers ``unknown``. With ``abandon``, a
        still-``pending`` entry is failed first: the asker has stopped waiting, so
        a worker that has not started must not apply what nobody will adopt.
        ``body`` is the stored reply bytes and ``answer`` the stored refusal: both
        are the store's own objects, never changed after the finish, so callers
        must only read them.
        """
        key = str(request_id or "")
        with self._lock:
            self._prune_locked()
            if not key or key in self._tombstones:
                return {"status": UNKNOWN}
            entry = self._entries.get(key)
            if entry is None:
                self._tombstone_locked(key)
                return {"status": UNKNOWN}
            if entry.project_id != str(project_id or "") or entry.scene_id != str(scene_id or ""):
                return {"status": UNKNOWN}
            if abandon and entry.status == PENDING:
                self._finish_locked(entry, FAILED)
            if entry.status in _OPEN:
                return {"status": PENDING}
            if entry.status == COMMITTED:
                return {"status": COMMITTED, "body": entry.body or b"",
                        "committed_version": entry.version,
                        "certificate": dict(entry.certificate) if entry.certificate else None}
            if entry.status == REFUSED:
                return {"status": REFUSED, "answer_status": entry.answer_status,
                        "answer": entry.answer or {}}
            return {"status": FAILED}

    # -- bookkeeping --------------------------------------------------------------

    def status(self, request_id: str) -> str:
        """The raw status, for tests and diagnostics; "" for an unknown id."""
        key = str(request_id or "")
        with self._lock:
            if key in self._tombstones:
                return TOMBSTONED
            entry = self._entries.get(key)
            return entry.status if entry is not None else ""

    def stored_bytes(self) -> int:
        with self._lock:
            return self._bytes

    def _open_locked(self, request_id):
        entry = self._entries.get(str(request_id or ""))
        if entry is None or entry.status not in _OPEN:
            return None
        return entry

    def _finish_locked(self, entry: _Receipt, status: str, *, size: int = 0) -> None:
        entry.status = status
        entry.finished_at = self._clock()
        entry.size = int(size)
        self._bytes += entry.size

    def _drop_locked(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= entry.size

    def _tombstone_locked(self, key: str) -> None:
        """Tombstone ``key`` now. Stamped with the current time, so the dict stays
        in time order and expiry can prune from its front."""
        self._tombstones.pop(key, None)
        self._tombstones[key] = self._clock()
        while len(self._tombstones) > self.max_tombstones:
            self._tombstones.popitem(last=False)

    def _prune_locked(self) -> None:
        now = self._clock()
        cutoff = now - self.ttl_seconds
        while self._tombstones:
            key, at = next(iter(self._tombstones.items()))
            if at >= cutoff:
                break
            del self._tombstones[key]
        finished = [key for key, entry in self._entries.items() if entry.status not in _OPEN]
        for key in finished:
            if self._entries[key].finished_at < cutoff:
                self._drop_locked(key)
        # Then the oldest finished entries, until both limits hold. An open entry
        # is never evicted: its worker will finish it, and the page may be waiting.
        # An evicted id stays known as a tombstone for a TTL from its eviction, so
        # its answer becomes `unknown` and a late copy of it is still refused.
        finished = [key for key, entry in self._entries.items() if entry.status not in _OPEN]
        index = 0
        while index < len(finished) and (
                len(finished) - index > self.max_finished or self._bytes > self.max_bytes):
            key = finished[index]
            self._tombstone_locked(key)
            self._drop_locked(key)
            index += 1
