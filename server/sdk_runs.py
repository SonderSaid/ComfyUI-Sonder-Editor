"""In-process registry for prompt runs: release records, claim leases and SDK run tokens.

One ComfyUI prompt execution is one *run*. The prompt queue hook in
``nodes/io_nodes.py`` opens a release record when ComfyUI takes a prompt off the
queue and closes it in ``task_done``'s ``finally``, after bridge finalization. That
close is the single "the take has landed" moment: ComfyUI writes its history
*before* Sonder finalizes bridges, so neither ComfyUI history nor an SDK status can
stand in for it.

- **Release records** exist for every prompt, keyed by the queue item id ComfyUI
  passes to both ``get`` and ``task_done``. A key is *trusted* only while its record
  is open, which means only the queue hook can have minted it.
- **Leases** tie a trusted key to the queue job its editor claimed. Closing the
  record hands the leases back so the caller can return a still-``running`` job to
  ``pending``: no browser has to notice a failed or interrupted run.
- **Run tokens** identify an SDK-submitted run. They are registered before submit,
  consumed by the first execute that presents one, refused afterwards, and removed
  when the run's record closes. One that never executes expires.
- **First results** let a node with one-shot side effects run once per prompt.
  ComfyUI can execute a finished node again within the same prompt (``--cache-none``,
  or RAM-pressure eviction, when a lazy input or a node expansion links to it late);
  the repeat gets the first result instead of claiming, saving or writing again.
  They live on the open record, so they go with it.
- **Stored failures and the preparation record** belong to the cache pipeline
  (``server/cache_pipeline.py``), which runs the Editor before ComfyUI builds cache
  keys. A failure raised inside that early run is stored so the scheduled Editor
  replays it rather than claiming again; the preparation record says what the
  pipeline did. Both live on the open record and go with it.
- **Registrations** say who owns a run before it is submitted: an SDK token (above)
  or a canvas *receipt* the browser stamps on its Editor nodes. Both carry a
  process-wide ``seq``, the order "latest" means, never arrival order. The queue's
  ``put`` hook binds a registration to the prompt id ComfyUI queued it under, so a
  run that finishes before the submit reply is still known. A receipt is a
  correlation id, not a credential: it sits in the prompt and in history.
- **Bound runs** are what binding creates: per prompt id, the run's owners,
  ``seq``, workflow and lifecycle (queued, started, finished or removed), bounded
  and fair across owners. This is the one record of a registered run;
  ``run_outputs`` keeps only what was observed for it.
- **Execution roots** are the output nodes ComfyUI will run (``outputs_to_execute``),
  frozen on every record at ``get`` whether or not anyone registered the run. The
  scope they imply is computed once per prompt and shared by its release record
  and its bound run.

Stdlib only and thread-safe: the hook runs on ComfyUI's prompt-worker thread and
routes run on the event loop. Everything here is ephemeral by design; ComfyUI's
queue does not survive a restart either.
"""

import collections
import hashlib
import itertools
import logging
import re
import secrets
import threading
import time
import uuid
from typing import Any, Callable

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()
_RELEASES: dict[str, dict[str, Any]] = {}
_KEY_BY_PROMPT_OBJECT: dict[int, str] = {}
_TOKENS: dict[str, dict[str, Any]] = {}
_SEQ = itertools.count(1)
_STARTED_SEQ = itertools.count(1)
# receipt -> registration. Unbound ones expire; bound ones are kept a while so a
# re-queued prompt carrying the same receipt is recognised and not observed twice.
_RECEIPTS: dict[str, dict[str, Any]] = {}
# receipt -> a queued prompt whose registration has not arrived yet (the browser
# registers in parallel with its submit, so either may come first).
_PARKED: dict[str, dict[str, Any]] = {}
_SCOPE_UNSET = object()

RECEIPT_UNBOUND_TTL_SEC = 60.0
RECEIPT_BOUND_RETENTION_SEC = 30 * 60
MAX_UNBOUND_PER_OWNER = 8
MAX_UNBOUND_TOTAL = 256
MAX_PARKED = 256
_RECEIPT_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EDITOR_CLASS_TYPE = "SonderEditor"
# prompt_id -> ("open" | "closed", when). Lets the SDK runner tell a prompt that
# ComfyUI never took off its queue (deleted, cleared) from one that is running or
# finalizing after ComfyUI's history was wiped. Closed entries are pruned.
_RELEASE_STATE_BY_PROMPT: dict[str, tuple[str, float]] = {}
_RUN_FINISHED_LISTENERS: list[Callable[[dict[str, Any]], None]] = []

RELEASE_OPEN = "open"
RELEASE_CLOSED = "closed"
RELEASE_UNKNOWN = "unknown"
CLOSED_RELEASE_RETENTION_SEC = 30 * 60

# A registered token whose run never executes (canceled while queued, or lost to a
# restart of the proxy) is refused after this long, so a replay cannot use it. The
# SDK runner forgets a token as soon as it knows the run ended; this is the backstop.
REGISTERED_TOKEN_TTL_SEC = 12 * 60 * 60

TOKEN_OK = "ok"
TOKEN_UNKNOWN = "unknown"
TOKEN_USED = "used"
TOKEN_MISMATCH = "mismatch"


def _key(value: Any) -> str:
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


# --- Release records -----------------------------------------------------------

def _prompt_run_token(prompt: Any) -> str:
    if not isinstance(prompt, dict):
        return ""
    for node in prompt.values():
        meta = node.get("_meta") if isinstance(node, dict) else None
        token = meta.get("sonder_run") if isinstance(meta, dict) else None
        if isinstance(token, str) and token.strip():
            return token.strip()
    return ""


def open_release(key: Any, prompt_id: Any = "", prompt: Any = None, roots: Any = None) -> bool:
    """Open the record for a prompt ComfyUI just took off its queue.

    A registered run token in the prompt tells the record its project up front, so
    the run is announced even when it fails before the editor executes. ``roots``
    is the queue item's ``outputs_to_execute``; None when the caller has none.
    """
    key = _key(key)
    if not key:
        return False
    with _LOCK:
        previous = _RELEASES.pop(key, None)
        if previous is not None:
            _KEY_BY_PROMPT_OBJECT.pop(previous.get("prompt_object_id"), None)
        record = {
            "key": key,
            "prompt_id": str(prompt_id or ""),
            "opened_at": time.time(),
            "prompt_object_id": id(prompt) if isinstance(prompt, dict) else None,
            "projects": {},
            "leases": [],
            "token": "",
            "hinted_token": "",
            "token_project_ids": [],
            "results": {},
            # The cache pipeline's early Editor run: a failure the scheduled
            # Editor replays, and what the preparation did (cache_pipeline).
            "failures": {},
            "preparation": None,
            # Media identities the cache pipeline handed bridges this run:
            # token -> (class type, canonical recipe JSON, source stat snapshots).
            "identities": {},
            # Editor media the cache pipeline handed carriers this run:
            # token -> (Editor call key, output slot), a pointer into "results".
            "media": {},
            # Editor media whose materialization waits (Phase 4b): call key ->
            # the Editor's PendingMedia (nodes/editor_media.py), which fills its
            # deferred slots in "results" (fill_result).
            "pending": {},
            # O(1) here: a cancel can race the interval between get and ComfyUI
            # resetting its interrupt flag, so nothing heavy runs in this hook.
            "roots": _clean_roots(roots),
            "prompt_ref": prompt if isinstance(prompt, dict) else None,
            "scope": _SCOPE_UNSET,
            "saved_to_project": False,
            "committed_modified_at": "",
            # What the run's saves did, by output key (one per saved output): placed
            # a take on the timeline, or only registered it in the Asset Gallery.
            # Sets, so a save noted twice (the Save Bridge fallback after a group
            # commit that reached disk) counts once; placed wins over gallery.
            "placed_outputs": set(),
            "gallery_outputs": set(),
        }
        hinted_token = _prompt_run_token(prompt)
        hinted = _TOKENS.get(hinted_token)
        if hinted is not None:
            # Kept so a run that ends before its editor executes still reports its
            # token, and so closing the record retires it (no later replay).
            record["hinted_token"] = hinted_token
            record["token_project_ids"] = list(hinted["project_ids"])
        _RELEASES[key] = record
        if record["prompt_object_id"] is not None:
            _KEY_BY_PROMPT_OBJECT[record["prompt_object_id"]] = key
        if record["prompt_id"]:
            _RELEASE_STATE_BY_PROMPT[record["prompt_id"]] = (RELEASE_OPEN, time.time())
    return True


def trusted_key_for_prompt(prompt: Any) -> str:
    """The open record's key for this exact prompt object, or "" when untrusted."""
    if not isinstance(prompt, dict):
        return ""
    with _LOCK:
        key = _KEY_BY_PROMPT_OBJECT.get(id(prompt), "")
        return key if key in _RELEASES else ""


def is_trusted(key: Any) -> bool:
    with _LOCK:
        return _key(key) in _RELEASES


def note_project(key: Any, project_dir: str, project_ids) -> None:
    """Record which project a run touched, so its release can be announced there."""
    key = _key(key)
    ids = [str(item) for item in project_ids if item]
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None or not project_dir:
            return
        record["projects"][str(project_dir)] = sorted(set(ids))


def take_lease(key: Any, project_dir: str, job_id: str) -> bool:
    """Lease ``job_id`` to a trusted run. Call before the claim's save.

    A retried claim (version conflict) re-leases under the same key, replacing the
    lease for the job it gave up rather than adding to it.
    """
    key = _key(key)
    if not job_id or not project_dir:
        return False
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None:
            return False
        record["leases"] = [
            lease for lease in record["leases"] if lease["project_dir"] != str(project_dir)
        ]
        record["leases"].append({"project_dir": str(project_dir), "job_id": str(job_id)})
    return True


def holds_lease(project_dir: str, job_id: str, key: Any = None) -> bool:
    """Whether an open run (``key``'s, when given) holds the lease on this job, so its release will return it."""
    project_dir, job_id = str(project_dir or ""), str(job_id or "")
    wanted = _key(key) if key is not None else None
    with _LOCK:
        return any(lease["project_dir"] == project_dir and lease["job_id"] == job_id
                   for record_key, record in _RELEASES.items() if wanted is None or record_key == wanted
                   for lease in record["leases"])


def settle_lease(project_dir: str, job_id: str) -> bool:
    """Drop the lease on a job a save node just completed or failed in memory.

    Release then has nothing to reset, so a successful run never reloads the
    project. If that save node's own project save later fails, the job stays
    ``running`` until the next consume resets it, as it did before leases existed.
    """
    project_dir, job_id = str(project_dir or ""), str(job_id or "")
    dropped = False
    with _LOCK:
        for record in _RELEASES.values():
            kept = [lease for lease in record["leases"]
                    if not (lease["project_dir"] == project_dir and lease["job_id"] == job_id)]
            dropped = dropped or len(kept) != len(record["leases"])
            record["leases"] = kept
    return dropped


def close_release(key: Any) -> dict[str, Any] | None:
    """Close and return the record, with its leases and projects, or None."""
    key = _key(key)
    with _LOCK:
        record = _RELEASES.pop(key, None)
        if record is None:
            return None
        # First results can hold the run's frames; nothing reads them after close.
        record.pop("results", None)
        record.pop("failures", None)
        record.pop("preparation", None)
        record.pop("identities", None)
        record.pop("media", None)
        record.pop("pending", None)
        record.pop("prompt_ref", None)
        if record.get("scope") is _SCOPE_UNSET:
            record["scope"] = None
        _KEY_BY_PROMPT_OBJECT.pop(record.get("prompt_object_id"), None)
        for token in (record.get("token"), record.get("hinted_token")):
            if token:
                _TOKENS.pop(token, None)
        now = time.time()
        if record.get("prompt_id"):
            _RELEASE_STATE_BY_PROMPT[record["prompt_id"]] = (RELEASE_CLOSED, now)
        _prune_release_states_locked(now)
    return record


def first_result(key: Any, node_id: Any) -> tuple[bool, Any]:
    """``(True, value)`` when this open run already recorded ``node_id``'s result."""
    key, node_id = _key(key), _key(node_id)
    with _LOCK:
        record = _RELEASES.get(key)
        results = record.get("results") if record is not None else None
        if not node_id or results is None or node_id not in results:
            return False, None
        return True, results[node_id]


def remember_result(key: Any, node_id: Any, value: Any) -> bool:
    """Record ``node_id``'s first result on its open run. A later value never replaces it."""
    key, node_id = _key(key), _key(node_id)
    with _LOCK:
        record = _RELEASES.get(key)
        results = record.get("results") if record is not None else None
        if not node_id or results is None:
            return False
        results.setdefault(node_id, value)
        return True


# A stored failure that stands for a cancellation: replay raises a fresh
# interrupt rather than the original object.
CANCELLED = object()


def remember_failure(key: Any, call_key: Any, failure: Any) -> bool:
    """Record the first failure of ``call_key``'s early run on its open run.

    ``failure`` is an exception or ``CANCELLED``. Only the cache pipeline writes
    these, and only for a raise from inside ``SonderEditor.execute``; the scheduled
    call replays it (``prompt_once``) instead of running again. First wins.
    """
    key, call_key = _key(key), _key(call_key)
    with _LOCK:
        record = _RELEASES.get(key)
        failures = record.get("failures") if record is not None else None
        if not call_key or failures is None:
            return False
        failures.setdefault(call_key, failure)
        return True


def first_failure(key: Any, call_key: Any) -> Any:
    """The stored failure for ``call_key`` on this open run, or None."""
    key, call_key = _key(key), _key(call_key)
    with _LOCK:
        record = _RELEASES.get(key)
        failures = record.get("failures") if record is not None else None
        if not call_key or not failures:
            return None
        return failures.get(call_key)


def note_preparation(key: Any, preparation: dict[str, Any]) -> bool:
    """Record what the cache pipeline's preparation did for this open run."""
    with _LOCK:
        record = _RELEASES.get(_key(key))
        if record is None or not isinstance(preparation, dict):
            return False
        record["preparation"] = dict(preparation)
        return True


def preparation(key: Any) -> dict[str, Any] | None:
    """A copy of the open run's preparation record, or None."""
    with _LOCK:
        record = _RELEASES.get(_key(key))
        value = record.get("preparation") if record is not None else None
        return dict(value) if isinstance(value, dict) else None


# Bounded per run: a recipe is small JSON, but a run may not grow without limit.
IDENTITY_LIMIT = 256


def _only_open_record_for_prompt_id(prompt_id: str) -> dict[str, Any] | None:
    """The one open record carrying ``prompt_id``, or None when there is none or more than one.

    A client may submit its own prompt id, so two open runs could share one; the
    identity lookup then refuses rather than guess (``nodes/cache_identity.py``).
    """
    matches = [record for record in _RELEASES.values() if prompt_id and record.get("prompt_id") == prompt_id]
    return matches[0] if len(matches) == 1 else None


def register_identity(key: Any, prompt_id: Any, token: str, class_type: str, recipe_json: str,
                      snapshots: dict) -> str:
    """Register a media identity the cache pipeline hands a bridge this run.

    Returns "" on success, or why not: ``untrusted``, ``prompt_id_ambiguous`` (the
    bridge could not find this record by its prompt id) or ``registry_full``. The
    canonical JSON string is stored, never a live dict, so nothing can change a
    recipe after its token was computed.
    """
    key, prompt_id = _key(key), str(prompt_id or "")
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None or record.get("identities") is None:
            return "untrusted"
        if record.get("prompt_id") != prompt_id or _only_open_record_for_prompt_id(prompt_id) is not record:
            return "prompt_id_ambiguous"
        identities = record["identities"]
        if token not in identities and len(identities) >= IDENTITY_LIMIT:
            return "registry_full"
        identities[token] = (str(class_type), str(recipe_json), dict(snapshots))
        return ""


def identity_for(prompt_id: Any, token: Any) -> tuple[str, str, dict] | None:
    """``(class type, recipe JSON, snapshots)`` registered under ``token`` by the running prompt, or None."""
    with _LOCK:
        record = _only_open_record_for_prompt_id(str(prompt_id or ""))
        identities = record.get("identities") if record is not None else None
        if not identities or not isinstance(token, str):
            return None
        entry = identities.get(token)
        return (entry[0], entry[1], dict(entry[2])) if entry is not None else None


# Bounded per run: one entry per Editor media output a carrier serves.
MEDIA_LIMIT = 16


def register_media(key: Any, prompt_id: Any, token: str, call_key: str, slot: int) -> str:
    """Register the Editor media a carrier serves this run under ``token``.

    Stores a pointer into this run's first results (``call_key``, ``slot``), never
    the tensor. Returns "" on success, or why not: ``untrusted``,
    ``prompt_id_ambiguous``, ``no_result`` (the Editor's result is not on the
    record) or ``registry_full``. The same rules as ``register_identity``.
    """
    key, prompt_id, call_key = _key(key), str(prompt_id or ""), _key(call_key)
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None or record.get("media") is None:
            return "untrusted"
        if record.get("prompt_id") != prompt_id or _only_open_record_for_prompt_id(prompt_id) is not record:
            return "prompt_id_ambiguous"
        result = (record.get("results") or {}).get(call_key)
        if (not isinstance(token, str) or not isinstance(slot, int) or isinstance(slot, bool)
                or not isinstance(result, tuple) or not 0 <= slot < len(result)):
            return "no_result"
        media = record["media"]
        if token not in media and len(media) >= MEDIA_LIMIT:
            return "registry_full"
        media[token] = (call_key, slot)
        return ""


def media_for(prompt_id: Any, token: Any) -> tuple[bool, Any]:
    """``(True, value)``: the Editor output registered under ``token`` by the running prompt."""
    with _LOCK:
        record = _only_open_record_for_prompt_id(str(prompt_id or ""))
        media = record.get("media") if record is not None else None
        if not media or not isinstance(token, str) or token not in media:
            return False, None
        call_key, slot = media[token]
        result = (record.get("results") or {}).get(call_key)
        if not isinstance(result, tuple) or not 0 <= slot < len(result):
            return False, None
        return True, result[slot]


def remember_pending(key: Any, call_key: Any, pending: Any) -> bool:
    """Keep the Editor's deferred media for this open run (Phase 4b). First wins; dropped at close."""
    key, call_key = _key(key), _key(call_key)
    with _LOCK:
        record = _RELEASES.get(key)
        table = record.get("pending") if record is not None else None
        if not call_key or table is None:
            return False
        table.setdefault(call_key, pending)
        return True


def pending_for(key: Any, call_key: Any) -> Any:
    """The open run's deferred Editor media for ``call_key``, or None."""
    key, call_key = _key(key), _key(call_key)
    with _LOCK:
        record = _RELEASES.get(key)
        table = record.get("pending") if record is not None else None
        return table.get(call_key) if table and call_key else None


def pending_for_prompt(prompt_id: Any, token: Any) -> Any:
    """The deferred Editor media behind a carrier ``token`` of the running prompt, or None."""
    with _LOCK:
        record = _only_open_record_for_prompt_id(str(prompt_id or ""))
        media = record.get("media") if record is not None else None
        if not media or not isinstance(token, str) or token not in media:
            return None
        call_key, _slot = media[token]
        return (record.get("pending") or {}).get(call_key)


def fill_result(key: Any, call_key: Any, slot: int, value: Any, marker: Any) -> bool:
    """Replace the deferred ``marker`` in ``call_key``'s first result at ``slot`` with ``value``.

    Only a marker is ever replaced, so a filled slot keeps its first value. The
    result is a tuple, so the record gets a new tuple; readers that already hold
    the old one (the early run's return) never see the marker filled.
    """
    key, call_key = _key(key), _key(call_key)
    with _LOCK:
        record = _RELEASES.get(key)
        results = record.get("results") if record is not None else None
        result = results.get(call_key) if results is not None and call_key else None
        if (not isinstance(result, tuple) or not isinstance(slot, int) or isinstance(slot, bool)
                or not 0 <= slot < len(result) or result[slot] is not marker):
            return False
        results[call_key] = result[:slot] + (value,) + result[slot + 1:]
        return True


def release_roots(key: Any) -> tuple[str, ...] | None:
    """The open run's execution roots (``outputs_to_execute``), or None when unknown."""
    with _LOCK:
        record = _RELEASES.get(_key(key))
        return record.get("roots") if record is not None else None


def _clean_roots(roots: Any) -> tuple[str, ...] | None:
    if not isinstance(roots, (list, tuple, set, frozenset)):
        return None
    return tuple(sorted({str(item) for item in roots if isinstance(item, (str, int)) and not isinstance(item, bool)}))


def execution_scope(key: Any, compute: Callable[[dict, tuple], Any]) -> frozenset | None:
    """The open run's execution scope, computed once by ``compute(prompt, roots)``.

    None means unknown: no roots, a closed record, or ``compute`` declined. Callers
    treat unknown as the whole prompt. ``compute`` runs outside the lock (it walks
    the prompt); a racing second computation of the same inputs is harmless.
    """
    key = _key(key)
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None:
            return None
        bound = _BOUND.get(record.get("prompt_id") or "")
        if record["scope"] is _SCOPE_UNSET and bound is not None and bound["scope"] is not _SCOPE_UNSET:
            record["scope"] = bound["scope"]  # one memo per prompt
        if record["scope"] is not _SCOPE_UNSET:
            return record["scope"]
        prompt, roots = record.get("prompt_ref"), record.get("roots")
    scope = _compute_scope(prompt, roots, compute, key)
    with _LOCK:
        record = _RELEASES.get(key)
        if record is not None and record["scope"] is _SCOPE_UNSET:
            record["scope"] = scope
        result = record["scope"] if record is not None else scope
        bound = _BOUND.get(record.get("prompt_id") or "") if record is not None else None
        if bound is not None and bound["scope"] is _SCOPE_UNSET:
            bound["scope"] = result
        return result


def note_saved_to_project(key: Any, committed_modified_at: str = "", *, placed=(), gallery=()) -> None:
    """A save node of this open run committed its output to the project.

    ``placed`` names the outputs whose take is on the committed timeline,
    ``gallery`` those registered in the Asset Gallery only, by output key (an
    asset id). An output placed by any save of the run counts as placed.
    """
    placed_keys = {str(item) for item in placed or () if item}
    gallery_keys = {str(item) for item in gallery or () if item}
    with _LOCK:
        record = _RELEASES.get(_key(key))
        if record is not None:
            record["saved_to_project"] = True
            if committed_modified_at:
                record["committed_modified_at"] = str(committed_modified_at)
            record["placed_outputs"] |= placed_keys
            record["gallery_outputs"] |= gallery_keys
            record["gallery_outputs"] -= record["placed_outputs"]


def saved_output_counts(record: dict[str, Any] | None) -> tuple[int, int]:
    """``(placed, gallery-only)`` output counts of a closed or snapshotted record."""
    record = record or {}
    placed = set(record.get("placed_outputs") or ())
    gallery = set(record.get("gallery_outputs") or ()) - placed
    return len(placed), len(gallery)


def record_snapshot(key: Any) -> dict[str, Any] | None:
    """A copy of the open record's plain fields (no prompt, no results)."""
    with _LOCK:
        record = _RELEASES.get(_key(key))
        if record is None:
            return None
        # The output sets are copied: the record keeps changing after the snapshot.
        return {name: (set(value) if isinstance(value, set) else value) for name, value in record.items()
                if name not in {"prompt_ref", "results", "leases", "projects", "failures", "preparation",
                                "identities", "media"}
                and value is not _SCOPE_UNSET}


def run_token_of(record: dict[str, Any]) -> str:
    """The token a closed record reports: the claimed one, else the queue-time hint."""
    return str(record.get("token") or record.get("hinted_token") or "")


def _prune_release_states_locked(now: float) -> None:
    for prompt_id, (state, when) in list(_RELEASE_STATE_BY_PROMPT.items()):
        if state == RELEASE_CLOSED and now - when > CLOSED_RELEASE_RETENTION_SEC:
            del _RELEASE_STATE_BY_PROMPT[prompt_id]


def release_state_for_prompt(prompt_id: Any) -> str:
    """``open`` while ComfyUI runs or finalizes the prompt, ``closed`` after, else ``unknown``."""
    with _LOCK:
        entry = _RELEASE_STATE_BY_PROMPT.get(str(prompt_id or ""))
        return entry[0] if entry else RELEASE_UNKNOWN


def open_release_count() -> int:
    with _LOCK:
        return len(_RELEASES)


# --- run_finished listeners ----------------------------------------------------

def add_run_finished_listener(listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
    """Call ``listener(payload)`` once per closed run. Returns a remover.

    Listeners run on ComfyUI's prompt-worker thread, inside ``task_done``'s
    ``finally``: they must only hand the payload to their own thread or loop.
    """
    with _LOCK:
        _RUN_FINISHED_LISTENERS.append(listener)

    def remove() -> None:
        with _LOCK:
            if listener in _RUN_FINISHED_LISTENERS:
                _RUN_FINISHED_LISTENERS.remove(listener)

    return remove


def notify_run_finished(payload: dict[str, Any]) -> None:
    with _LOCK:
        listeners = list(_RUN_FINISHED_LISTENERS)
    for listener in listeners:
        try:
            listener(dict(payload))
        except Exception:
            logger.exception("run_finished listener failed")


# --- Run tokens ----------------------------------------------------------------

def _expire_tokens_locked(now: float) -> None:
    for token, entry in list(_TOKENS.items()):
        if entry["state"] == "registered" and now - entry["registered_at"] > REGISTERED_TOKEN_TTL_SEC:
            del _TOKENS[token]


def register_token(token: str, project_ids, **details: Any) -> None:
    """Register an SDK run before it is submitted."""
    token = str(token or "").strip()
    if not token:
        raise ValueError("run token must be a non-empty string")
    with _LOCK:
        _expire_tokens_locked(time.time())
        _TOKENS[token] = {
            "project_ids": sorted({str(item) for item in project_ids if item}),
            "state": "registered",
            "job_id": "",
            "key": "",
            "registered_at": time.time(),
            "seq": next(_SEQ),
            "observed_prompt_id": "",
            **details,
        }


def claim_token(token: str, project_ids, key: Any = "") -> str:
    """Consume a token at its first execute. Returns one of the TOKEN_* verdicts."""
    token = str(token or "").strip()
    wanted = {str(item) for item in project_ids if item}
    with _LOCK:
        _expire_tokens_locked(time.time())
        entry = _TOKENS.get(token)
        if entry is None:
            return TOKEN_UNKNOWN
        if entry["state"] != "registered":
            return TOKEN_USED
        if not wanted & set(entry["project_ids"]):
            return TOKEN_MISMATCH
        entry["state"] = "executing"
        entry["key"] = _key(key)
        record = _RELEASES.get(entry["key"])
        if record is not None:
            record["token"] = token
    return TOKEN_OK


def note_token_job(token: str, job_id: str) -> None:
    """Record the job an SDK run's editor claimed, on the token and on its release.

    The release keeps it because a save node that completes the job settles (drops)
    the lease, so ``run_finished`` could otherwise not say which job the run took.
    """
    with _LOCK:
        entry = _TOKENS.get(str(token or "").strip())
        if entry is not None:
            entry["job_id"] = str(job_id or "")
            record = _RELEASES.get(entry.get("key", ""))
            if record is not None:
                record["claimed_job_id"] = str(job_id or "")


def note_claimed_job(key: Any, job_id: str) -> None:
    """Record a job any run's Editor consumed, on its open release.

    A list: two consuming Editors in one prompt each claim one. Kept on the release
    because a save that completes the job settles (drops) its lease.
    """
    job_id = str(job_id or "")
    if not job_id:
        return
    with _LOCK:
        record = _RELEASES.get(_key(key))
        if record is not None:
            claimed = record.setdefault("claimed_job_ids", [])
            if job_id not in claimed:
                claimed.append(job_id)


def token_state(token: str) -> dict[str, Any] | None:
    with _LOCK:
        entry = _TOKENS.get(str(token or "").strip())
        return dict(entry) if entry is not None else None


def forget_token(token: str) -> None:
    with _LOCK:
        _TOKENS.pop(str(token or "").strip(), None)


# --- Registrations and bound runs -------------------------------------------------
#
# A registration says who owns a run before ComfyUI queues it. The queue's ``put``
# hook binds the registrations a prompt carries to the id it was queued under,
# creating that prompt's *bound run*: its owners, its order (``seq``) and its
# lifecycle, queued → started → finished (or removed from the queue unrun). This
# is the one record of a registered run; ``run_outputs`` keeps only what was
# observed for it, keyed by the same prompt id, and drops it with the run.

REGISTER_OK = "ok"
BOUND_QUEUED, BOUND_STARTED, BOUND_FINISHED = "queued", "started", "finished"
OUTCOME_REMOVED = "removed"
MAX_FINISHED_BOUND = 256
MAX_UNFINISHED_BOUND = 512
MAX_BOUND_TOMBSTONES = 512
PROVISIONAL_TTL_SEC = RECEIPT_UNBOUND_TTL_SEC
REMOVED_GRACE_SEC = 5.0

_BOUND: "collections.OrderedDict[str, dict[str, Any]]" = collections.OrderedDict()
_BOUND_TOMBSTONES: "collections.deque[dict[str, Any]]" = collections.deque(maxlen=MAX_BOUND_TOMBSTONES)


def is_receipt(value: Any) -> bool:
    return isinstance(value, str) and bool(_RECEIPT_RE.match(value))


def _expire_receipts_locked(now: float) -> None:
    for receipt, entry in list(_RECEIPTS.items()):
        age = now - entry["registered_at"]
        if (not entry["prompt_id"] and age > RECEIPT_UNBOUND_TTL_SEC) or age > RECEIPT_BOUND_RETENTION_SEC:
            del _RECEIPTS[receipt]
    for receipt, parked in list(_PARKED.items()):
        if now - parked["at"] > RECEIPT_UNBOUND_TTL_SEC:
            del _PARKED[receipt]


def _add_unique(target: list, items) -> None:
    for item in items or ():
        if item and item not in target:
            target.append(item)


def _adopt_locked(bound: dict[str, Any], owner: tuple, editors=(), purpose: str = "", project_ids=()) -> None:
    if owner not in bound["owners"]:
        bound["owners"].append(owner)
    bound["provisional_until"] = 0.0
    _add_unique(bound["editors"], editors)
    _add_unique(bound["project_ids"], [str(item) for item in project_ids or ()])
    if purpose == "branch":
        bound["purpose"] = "branch"


def register_receipt(receipt: str, owner: tuple, editors=(), purpose: str = "run") -> tuple[str, str]:
    """Register a canvas run's receipt. Returns ``(code, prompt_id)``.

    ``prompt_id`` is set when ComfyUI already queued the prompt (``put`` came
    first): its bound run was observed unowned until now and takes this owner.
    """
    if not is_receipt(receipt):
        return "invalid_receipt", ""
    if not (isinstance(owner, tuple) and owner and all(isinstance(part, str) and part for part in owner)):
        return "invalid_owner", ""
    now = time.time()
    editors = [str(item) for item in editors][:16]
    purpose = "branch" if purpose == "branch" else "run"
    project_ids = [owner[1]] if owner[0] == "host" and len(owner) > 1 else []
    with _LOCK:
        _expire_receipts_locked(now)
        if receipt in _RECEIPTS:
            return "duplicate", ""
        parked = _PARKED.pop(receipt, None)
        if parked is None:
            unbound = [entry for entry in _RECEIPTS.values() if not entry["prompt_id"]]
            if len(unbound) >= MAX_UNBOUND_TOTAL or sum(1 for entry in unbound if entry["owner"] == owner) >= MAX_UNBOUND_PER_OWNER:
                return "too_many", ""
        _RECEIPTS[receipt] = {
            "owner": owner, "editors": editors, "purpose": purpose, "project_ids": project_ids,
            "registered_at": now,
            # A prompt queued before its registration keeps the order it was queued in.
            "seq": parked["seq"] if parked else next(_SEQ),
            "prompt_id": parked["prompt_id"] if parked else "",
        }
        if parked is None:
            return REGISTER_OK, ""
        bound = _BOUND.get(parked["prompt_id"])
        if bound is not None:
            _adopt_locked(bound, owner, editors, purpose, project_ids)
        return REGISTER_OK, parked["prompt_id"]


def bind_queued(prompt_id: Any, prompt: Any, roots: Any = None, workflow_id: str = "", client_id: str = "") -> dict[str, Any] | None:
    """Bind the registrations a prompt carries to the id ComfyUI queued it under.

    Called from the queue's ``put`` hook, before ComfyUI can start it, so a run
    that finishes before its submitter hears back is still owned. Each
    registration binds once: a re-queued prompt carrying a used receipt or token
    is not observed again, and a prompt id already bound (ComfyUI accepts a
    client-chosen id without checking it is new) is refused rather than merged
    into another run. Cheap: one pass over the Editor nodes, no hashing.
    Returns the bound run's public fields, or None when nothing bound.
    """
    prompt_id = _key(prompt_id)
    if not prompt_id or not isinstance(prompt, dict):
        return None
    receipts, tokens = [], []
    for node in prompt.values():
        if not isinstance(node, dict) or node.get("class_type") != EDITOR_CLASS_TYPE:
            continue
        meta = node.get("_meta")
        if not isinstance(meta, dict):
            continue
        receipt, token = meta.get("sonder_receipt"), meta.get("sonder_run")
        if is_receipt(receipt) and receipt not in receipts:
            receipts.append(receipt)
        if isinstance(token, str) and token.strip() and token.strip() not in tokens:
            tokens.append(token.strip())
    if not receipts and not tokens:
        return None
    now = time.time()
    with _LOCK:
        _expire_receipts_locked(now)
        if prompt_id in _BOUND:
            logger.warning("Prompt id %s is already bound to a run; this prompt is not observed", prompt_id)
            return None
        bound = {
            "prompt_id": prompt_id, "seq": 0, "owners": [], "editors": [], "purpose": "run",
            "workflow_id": str(workflow_id or ""), "client_id": str(client_id or ""), "project_ids": [],
            "roots": _clean_roots(roots), "prompt_ref": prompt, "scope": _SCOPE_UNSET, "prompt_keys": None,
            "state": BOUND_QUEUED, "outcome": "", "opened_at": now, "provisional_until": 0.0,
            "finished_at": 0.0, "graph_rev": "", "saved_to_project": False, "committed_modified_at": "",
            "cancel_requested": prompt_id in _CANCELS,
        }
        seqs = []
        for token in tokens:
            entry = _TOKENS.get(token)
            if entry is None or entry.get("observed_prompt_id") or not entry.get("run_id"):
                continue
            entry["observed_prompt_id"] = prompt_id
            seqs.append(entry["seq"])
            # The Sonder App's workflow is its template.
            bound["workflow_id"] = str(entry.get("template_id") or bound["workflow_id"])
            _adopt_locked(bound, ("sdk", str(entry["run_id"])), (), entry.get("purpose") or "run",
                          entry.get("project_ids") or ())
        parked_any = False
        for receipt in receipts:
            entry = _RECEIPTS.get(receipt)
            if entry is None:
                if receipt not in _PARKED and len(_PARKED) < MAX_PARKED:
                    _PARKED[receipt] = {"prompt_id": prompt_id, "at": now, "seq": next(_SEQ)}
                    seqs.append(_PARKED[receipt]["seq"])
                    parked_any = True
                continue
            if entry["prompt_id"]:
                logger.info("Run receipt already used by %s; prompt %s is not observed", entry["prompt_id"], prompt_id)
                continue
            entry["prompt_id"] = prompt_id
            seqs.append(entry["seq"])
            _adopt_locked(bound, entry["owner"], entry["editors"], entry["purpose"], entry["project_ids"])
        if not bound["owners"] and not parked_any:
            return None
        # Two Editors of one prompt can register twice; the earlier registration orders it.
        bound["seq"] = min(seqs)
        if not bound["owners"]:
            # Observed from now on, owned by nobody until its registration arrives:
            # a fast run must not finish unseen.
            bound["provisional_until"] = now + PROVISIONAL_TTL_SEC
        _BOUND[prompt_id] = bound
        _evict_bound_locked(now)
        return _bound_public(bound)


def receipt_state(receipt: str) -> dict[str, Any] | None:
    with _LOCK:
        entry = _RECEIPTS.get(str(receipt or ""))
        return dict(entry) if entry is not None else None


def _bound_public(bound: dict[str, Any]) -> dict[str, Any]:
    return {
        "prompt_id": bound["prompt_id"], "seq": bound["seq"], "owners": list(bound["owners"]),
        "editors": list(bound["editors"]), "purpose": bound["purpose"], "workflow_id": bound["workflow_id"],
        "client_id": bound["client_id"], "project_ids": list(bound["project_ids"]), "state": bound["state"],
        "outcome": bound["outcome"], "finished": bound["state"] == BOUND_FINISHED,
        "scope": None if bound["scope"] is _SCOPE_UNSET else bound["scope"],
        "scope_known": bound["scope"] is not _SCOPE_UNSET, "prompt_keys": bound["prompt_keys"],
        "graph_rev": bound["graph_rev"], "saved_to_project": bound["saved_to_project"],
        "committed_modified_at": bound["committed_modified_at"], "cancel_requested": bound["cancel_requested"],
        "finished_at": bound["finished_at"], "started_seq": bound.get("started_seq", 0),
    }


def bound_run(prompt_id: Any) -> dict[str, Any] | None:
    """The bound run's public fields (no prompt), or None."""
    with _LOCK:
        bound = _BOUND.get(_key(prompt_id))
        return _bound_public(bound) if bound is not None else None


def is_observing(prompt_id: Any) -> bool:
    """Whether a bound run is still queued or running (its events are recorded)."""
    with _LOCK:
        bound = _BOUND.get(_key(prompt_id))
        return bound is not None and bound["state"] != BOUND_FINISHED


def is_bound(prompt_id: Any) -> bool:
    """O(1): whether ``sdk_runs`` still keeps a bound run for this prompt."""
    with _LOCK:
        return _key(prompt_id) in _BOUND


def bound_ids() -> set[str]:
    with _LOCK:
        return set(_BOUND)


def bound_prompt(prompt_id: Any) -> dict | None:
    """The queued prompt of an unfinished bound run, for read-only walks; None after."""
    with _LOCK:
        bound = _BOUND.get(_key(prompt_id))
        return bound["prompt_ref"] if bound is not None else None


def _release_for_prompt_locked(prompt_id: str) -> dict[str, Any] | None:
    for record in _RELEASES.values():
        if record.get("prompt_id") == prompt_id:
            return record
    return None


def bound_scope(prompt_id: Any, compute: Callable[[dict, tuple], Any]) -> tuple[frozenset | None, frozenset | None]:
    """``(scope, prompt_keys)`` of a bound run; ``prompt_keys`` only when scope is unknown.

    One memo with the open release record of the same prompt. ``compute`` runs
    outside the lock.
    """
    prompt_id = _key(prompt_id)
    with _LOCK:
        bound = _BOUND.get(prompt_id)
        if bound is None:
            return None, None
        if bound["scope"] is _SCOPE_UNSET:
            record = _release_for_prompt_locked(prompt_id)
            if record is not None and record["scope"] is not _SCOPE_UNSET:
                bound["scope"] = record["scope"]
        if bound["scope"] is not _SCOPE_UNSET:
            return bound["scope"], _prompt_keys_locked(bound)
        prompt, roots = bound["prompt_ref"], bound["roots"]
    scope = _compute_scope(prompt, roots, compute, prompt_id)
    with _LOCK:
        bound = _BOUND.get(prompt_id)
        if bound is None:
            return scope, None
        if bound["scope"] is _SCOPE_UNSET:
            bound["scope"] = scope
        return bound["scope"], _prompt_keys_locked(bound)


def _prompt_keys_locked(bound: dict[str, Any]) -> frozenset | None:
    if bound["scope"] is not None:
        return None
    if bound["prompt_keys"] is None and isinstance(bound["prompt_ref"], dict):
        # Unknown scope is the whole prompt, never more.
        bound["prompt_keys"] = frozenset(str(key) for key in bound["prompt_ref"])
    return bound["prompt_keys"]


def _compute_scope(prompt: Any, roots: Any, compute: Callable[[dict, tuple], Any], label: str) -> frozenset | None:
    if not isinstance(prompt, dict) or roots is None:
        return None
    try:
        value = compute(prompt, roots)
        return frozenset(value) if value is not None else None
    except Exception:
        logger.exception("Execution scope for run %s could not be computed", label)
        return None


def mark_bound_started(prompt_id: Any) -> None:
    with _LOCK:
        bound = _BOUND.get(_key(prompt_id))
        if bound is not None and bound["state"] == BOUND_QUEUED:
            bound["state"] = BOUND_STARTED
            # ComfyUI runs one prompt at a time, but not in registration order
            # (Queue Front): live previews follow the order runs started in.
            bound["started_seq"] = next(_STARTED_SEQ)


def any_bound_started() -> bool:
    """Whether a bound run is executing now."""
    with _LOCK:
        return any(bound["state"] == BOUND_STARTED for bound in _BOUND.values())


def _end_bound_locked(bound: dict[str, Any], outcome: str) -> None:
    _prompt_keys_locked(bound)
    if bound["scope"] is _SCOPE_UNSET:
        bound["scope"] = None
        _prompt_keys_locked(bound)
    bound["state"] = BOUND_FINISHED
    bound["outcome"] = outcome
    bound["finished_at"] = time.time()
    bound["prompt_ref"] = None


def finish_bound(prompt_id: Any, outcome: str, graph_rev: str = "", saved_to_project: bool = False,
                 committed_modified_at: str = "") -> dict[str, Any] | None:
    """End a bound run at ``task_done``. Returns its public fields, or None."""
    with _LOCK:
        bound = _BOUND.get(_key(prompt_id))
        if bound is None or bound["state"] == BOUND_FINISHED:
            return None
        bound["graph_rev"] = str(graph_rev or "")
        bound["saved_to_project"] = bool(saved_to_project)
        bound["committed_modified_at"] = str(committed_modified_at or "")
        _end_bound_locked(bound, outcome or "success")
        public = _bound_public(bound)
        _evict_bound_locked(time.time())
        return public


def reap_removed_bound(present: set[str], grace: float | None = None) -> list[dict[str, Any]]:
    """End bound runs a user deleted or cleared from ComfyUI's queue before they started.

    Nothing else would: such a prompt never reaches ``get`` or ``task_done``.
    ``present`` is every prompt id ComfyUI is running or holding. The grace covers
    ``put`` binding just before the item lands in the queue; a prompt ComfyUI took
    has a release state and is left alone. Returns the ended runs.
    """
    cutoff = time.time() - (REMOVED_GRACE_SEC if grace is None else grace)
    ended = []
    with _LOCK:
        for prompt_id, bound in list(_BOUND.items()):
            if bound["state"] != BOUND_QUEUED or bound["opened_at"] >= cutoff or prompt_id in present:
                continue
            if prompt_id in _RELEASE_STATE_BY_PROMPT:
                continue
            _end_bound_locked(bound, OUTCOME_REMOVED)
            ended.append(_bound_public(bound))
        if ended:
            _evict_bound_locked(time.time())
    return ended


def end_removed_bound(prompt_ids) -> list[dict[str, Any]]:
    """End the named queued runs: ComfyUI's queue just deleted them (no grace needed,
    unlike a reap, because the caller saw them leave). Returns the ended runs."""
    wanted = {_key(item) for item in prompt_ids or ()}
    ended = []
    with _LOCK:
        for prompt_id in wanted:
            bound = _BOUND.get(prompt_id)
            if bound is None or bound["state"] != BOUND_QUEUED or prompt_id in _RELEASE_STATE_BY_PROMPT:
                continue
            _end_bound_locked(bound, OUTCOME_REMOVED)
            ended.append(_bound_public(bound))
        if ended:
            _evict_bound_locked(time.time())
    return ended


def visible_bound(owners, workflow_id: str = "") -> list[dict[str, Any]]:
    """The owners' bound runs, newest registration first.

    With a workflow, only that workflow's runs: a run that names none matches
    only a read that names none.
    """
    owners = {owner for owner in owners or () if isinstance(owner, tuple)}
    workflow_id = str(workflow_id or "")
    with _LOCK:
        found = [_bound_public(bound) for bound in _BOUND.values()
                 if any(owner in owners for owner in bound["owners"])
                 and (not workflow_id or bound["workflow_id"] == workflow_id)]
    return sorted(found, key=lambda bound: bound["seq"], reverse=True)


def bound_tombstone(owners, prompt_id: Any, workflow_id: str = "") -> dict[str, Any] | None:
    """An evicted run's identity, so its outputs can be re-read from ComfyUI history."""
    owners = {owner for owner in owners or () if isinstance(owner, tuple)}
    prompt_id, workflow_id = _key(prompt_id), str(workflow_id or "")
    with _LOCK:
        for stone in reversed(_BOUND_TOMBSTONES):
            if (stone["prompt_id"] == prompt_id and any(owner in owners for owner in stone["owners"])
                    and (not workflow_id or stone["workflow_id"] == workflow_id)):
                return dict(stone)
    return None


def _evict_bound_locked(now: float) -> None:
    # An unowned run whose registration never came.
    for prompt_id, bound in list(_BOUND.items()):
        if bound["provisional_until"] and now > bound["provisional_until"] and not bound["owners"]:
            del _BOUND[prompt_id]
    # Unfinished runs are bounded too: past the cap, the oldest never-started ones end.
    unfinished = [bound for bound in _BOUND.values() if bound["state"] == BOUND_QUEUED]
    excess = sum(1 for bound in _BOUND.values() if bound["state"] != BOUND_FINISHED) - MAX_UNFINISHED_BOUND
    for bound in unfinished[:max(0, excess)]:
        _end_bound_locked(bound, OUTCOME_REMOVED)
    # Finished runs: past the cap, the oldest run of whichever owner holds the most
    # goes first, so one busy owner cannot evict everyone else's latest result.
    finished = [bound for bound in _BOUND.values() if bound["state"] == BOUND_FINISHED]
    excess = len(finished) - MAX_FINISHED_BOUND
    if excess <= 0:
        return
    by_owner: dict[Any, list[dict[str, Any]]] = {}
    for bound in finished:
        by_owner.setdefault(bound["owners"][0] if bound["owners"] else None, []).append(bound)
    for _ in range(excess):
        runs = max(by_owner.values(), key=len)
        bound = runs.pop(0)
        del _BOUND[bound["prompt_id"]]
        _BOUND_TOMBSTONES.append({
            "prompt_id": bound["prompt_id"], "seq": bound["seq"], "owners": list(bound["owners"]),
            "workflow_id": bound["workflow_id"], "scope": bound["scope"], "prompt_keys": bound["prompt_keys"],
            "outcome": bound["outcome"],
        })


# --- Cancel flags ---------------------------------------------------------------------
#
# A cancel names a prompt id that may not be queued yet (a client-chosen id still
# in validation) or may have just been taken off the queue. The flag outlives
# both windows; ``run_control`` acts on it at ``put`` and at ``execution_start``.

CANCEL_FLAG_TTL_SEC = 30 * 60
MAX_CANCEL_FLAGS = 1024
_CANCELS: "collections.OrderedDict[str, float]" = collections.OrderedDict()


def request_cancel(prompt_id: Any) -> None:
    prompt_id = _key(prompt_id)
    if not prompt_id:
        return
    now = time.time()
    with _LOCK:
        _CANCELS.pop(prompt_id, None)
        _CANCELS[prompt_id] = now
        while len(_CANCELS) > MAX_CANCEL_FLAGS or (_CANCELS and now - next(iter(_CANCELS.values())) > CANCEL_FLAG_TTL_SEC):
            _CANCELS.popitem(last=False)
        bound = _BOUND.get(prompt_id)
        if bound is not None:
            bound["cancel_requested"] = True


def cancel_requested(prompt_id: Any) -> bool:
    with _LOCK:
        return _key(prompt_id) in _CANCELS


# --- Run cutoff: pages, outcome facts, submissions and bindings ------------------------
#
# Run Marks the Cutoff, Phase 1 (`Memories/plans/run-cutoff-phase1-2026-12.md`). A Run
# from a Sonder page is a ComfyUI job at once; each Editor waits, at its project read,
# until every run-reading edit that page made to that project before the cutoff has
# committed. What it waits on lives here, in the one run authority:
#
# - **Pages.** A page that opened the cutoff channel (`server/cutoff_channel.py`), or
#   only sent a write with ``X-Sonder-Page-Id``. It owns a pool of one-time submission
#   ids issued ahead of use, the ids it has released, its outcome facts and its
#   submissions. Its channel state says whether it is alive: open, closed with 1001
#   (gone 5 s later, or once every item it marked *sent* has an attempt), closed
#   otherwise (gone after 90 s without a resume), gone.
# - **Outcome facts**, per page and logical edit: commits and verified no-ops by write
#   ordinal, receipt replays, attempts (active, ended with a status), and the page-side
#   state the page reported. The outcome is derived from these alone (refinement 12):
#   the page never asserts *committed*. A fact is recorded whether or not a submission
#   references it yet (observe or subscribe).
# - **Submissions**, one per cutoff: the page's item list, by canonical project
#   directory. Unsettled while any item is not terminal; settled, they keep only a
#   verdict per project.
# - **Cutoff bindings**, per (prompt id, Editor key), made at the queue's ``put`` from
#   the Editor's ``_meta.sonder_cutoff`` stamp, with a freshness verdict. Their own
#   table: the bound-run cap never evicts them. Released at ``task_done``, on a queue
#   delete or clear, or by the sweep at ``put``.
#
# The read gate (`server/run_cutoff.py`) waits on ``_CUTOFF_CHANGED`` and keeps no
# state of its own. Everything is process-local and ephemeral: a restarted server has
# no facts, so an earlier stamp is ``expired`` and fails visibly.

CUTOFF_INCARNATION = secrets.token_hex(6)
# The last issued counter: an id of this incarnation at or below it was issued once.
_CUTOFF_ISSUED_COUNT = [0]
_CUTOFF_CHANGED = threading.Condition(_LOCK)
_CUTOFF_LISTENERS: list[Callable[[dict[str, Any]], None]] = []
# Called under the lock on every cutoff change, as the condition is notified: a
# waiter on an event loop (a Sonder App Generate) wakes without polling. A waker
# must not block or take a lock: it only schedules a wake on its own loop.
_CUTOFF_WAKERS: list[Callable[[], None]] = []
# Sonder App Generates holding a submission (Part 1.4 R5): submission id -> count.
# A held submission is never released, abandoned or aged out, so a child put after
# an earlier child finished still binds to it.
_CUTOFF_HOLDS: dict[str, int] = {}

CUTOFF_ID_PREFIX = "c1"
CUTOFF_ID_BATCH = 16
CUTOFF_MAX_ISSUED_PER_PAGE = 256
CUTOFF_MAX_RELEASED_PER_PAGE = 4096
CUTOFF_MAX_RELEASED_TOTAL = 16384
CUTOFF_MAX_TOMBSTONES_PER_PAGE = 256
CUTOFF_MAX_FACTS_PER_PAGE = 2048
CUTOFF_MAX_EVICTED_PER_PAGE = 4096
CUTOFF_FACT_RETENTION_SEC = 10 * 60
CUTOFF_MAX_UNSETTLED_PER_PAGE = 256
CUTOFF_MAX_UNSETTLED_TOTAL = 2048
CUTOFF_MAX_ITEMS_PER_SUBMISSION = 512
CUTOFF_MAX_PAGES = 512
CUTOFF_GONE_PAGE_RETENTION_SEC = 30 * 60
CUTOFF_GOING_AWAY_WINDOW_SEC = 5.0
CUTOFF_GRACE_SEC = 90.0
# A sealed submission whose page is gone and that never bound is abandoned this
# long after the page is gone: covers a POST still in ComfyUI's validation.
CUTOFF_ABANDON_AFTER_GONE_SEC = 60.0
CUTOFF_BINDING_SWEEP_GRACE_SEC = 5.0
# A sealed submission no put bound within this long is abandoned, even while its page
# is open, so an open page cannot grow submissions without bound (audit M-4).
CUTOFF_UNBOUND_TTL_SEC = 10 * 60
CUTOFF_LABEL_MAX = 48

# Page-side item states (refinement 12). ``noop_ended`` is the page's verified no-op
# (Part 1.2 R5): it read the server and found the change already held, so it wrote
# nothing. It is the one state the page uses to assert *committed*, and only for its
# own items, from the call sites `tests/test_run_cutoff_sites.py` lists.
ITEM_OPEN, ITEM_SENT, ITEM_SENT_ENDED, ITEM_UNSENT_ENDED = "open", "sent", "sent_ended", "unsent_ended"
ITEM_NOOP_ENDED = "noop_ended"
ITEM_STATES = frozenset({ITEM_OPEN, ITEM_SENT, ITEM_SENT_ENDED, ITEM_UNSENT_ENDED, ITEM_NOOP_ENDED})
# The most writes a unit may report (`X-Sonder-Edit-Write` is at most this).
MAX_UNIT_WRITES = 1024
# Outcomes.
OUTCOME_COMMITTED, OUTCOME_REFUSED, OUTCOME_UNKNOWN, OUTCOME_SKIPPED = "committed", "refused", "unknown", "skipped"
OUTCOME_WAIT = "wait"
TERMINAL_OUTCOMES = frozenset({OUTCOME_COMMITTED, OUTCOME_REFUSED, OUTCOME_UNKNOWN, OUTCOME_SKIPPED})
# How a commit was recorded.
COMMIT_SAVED, COMMIT_NOOP, COMMIT_RECEIPT = "commit", "noop", "receipt"
# Binding verdicts.
VERDICT_OK = "ok"
VERDICT_DUPLICATE, VERDICT_NEVER_ISSUED, VERDICT_EXPIRED = "duplicate", "never_issued", "expired"
VERDICT_ABANDONED, VERDICT_CAPPED = "abandoned", "capped"
# A replay of a released id, or `p = 0`: reads live (the plan's *Replays read live*).
VERDICT_LEGACY = "legacy"
# Channel states.
CHANNEL_NONE, CHANNEL_OPEN, CHANNEL_GOING_AWAY, CHANNEL_GRACE = "none", "open", "going_away", "grace"
GOING_AWAY_CLOSE_CODE = 1001

_CUTOFF_PAGES: "collections.OrderedDict[str, dict[str, Any]]" = collections.OrderedDict()
_CUTOFF_SUBMISSIONS: dict[str, dict[str, Any]] = {}
_CUTOFF_BINDINGS: dict[tuple[str, str], dict[str, Any]] = {}
# Unused issued id -> page id.
_CUTOFF_ISSUED: dict[str, str] = {}
# Released id -> page id; abandoned id -> page id (tombstones). Bounded per page and in all.
_CUTOFF_RELEASED: "collections.OrderedDict[str, str]" = collections.OrderedDict()
_CUTOFF_TOMBSTONES: "collections.OrderedDict[str, str]" = collections.OrderedDict()
_CUTOFF_LAST_SWEEP = [0.0]
# Each hello opens a new connection generation: a superseded socket's close is ignored.
_CUTOFF_CONN_SEQ = itertools.count(1)
_CUTOFF_SWEEP_INTERVAL_SEC = 1.0

_CUTOFF_ID_RE = re.compile(r"^c1\.([0-9a-f]{12})\.([0-9]{1,18})\.([0-9a-f]{8})$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
# A label is a gesture kind ("scene add"); anything else is dropped before it can reach
# an error ComfyUI keeps in history (audit L-7).
_LABEL_DROP_RE = re.compile(r"[^A-Za-z0-9 \-]")


def _uuid(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if _UUID_RE.fullmatch(text) else ""


def is_cutoff_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_CUTOFF_ID_RE.fullmatch(value))


def _secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _new_page_locked(page_id: str, now: float) -> dict[str, Any]:
    page = {
        "page_id": page_id, "secret_hash": "", "channel": CHANNEL_NONE, "closed_at": 0.0,
        "acked_seq": 0, "issued": collections.OrderedDict(), "released": collections.deque(),
        "tombstones": collections.deque(), "facts": collections.OrderedDict(),
        "evicted": collections.OrderedDict(), "submissions": set(), "sent_ids": set(),
        "seen_at": now, "gone_at": 0.0, "conn": 0,
    }
    _CUTOFF_PAGES[page_id] = page
    _trim_pages_locked(now)
    return page


def _trim_pages_locked(now: float) -> None:
    """Bound pages (L5): drop gone or header-only pages with nothing unsettled, oldest first."""
    if len(_CUTOFF_PAGES) <= CUTOFF_MAX_PAGES:
        return
    for page_id, page in list(_CUTOFF_PAGES.items()):
        if len(_CUTOFF_PAGES) <= CUTOFF_MAX_PAGES:
            break
        if page["submissions"] or page["channel"] == CHANNEL_OPEN:
            continue
        if any(fact["active"] for fact in page["facts"].values()):
            continue  # an attempt in flight: its end and commit must find the page (audit L-1)
        if page["channel"] == CHANNEL_NONE or _page_gone_locked(page, now):
            _drop_page_locked(page_id)


def _drop_page_locked(page_id: str) -> None:
    page = _CUTOFF_PAGES.pop(page_id, None)
    if page is None:
        return
    for issued in page["issued"]:
        _CUTOFF_ISSUED.pop(issued, None)
    # Released ids and tombstones stay in the global maps until bounded out.


def _page_locked(page_id: str, now: float, *, create: bool) -> dict[str, Any] | None:
    page = _CUTOFF_PAGES.get(page_id)
    if page is None and create:
        page = _new_page_locked(page_id, now)
    if page is not None:
        page["seen_at"] = now
    return page


def _page_gone_locked(page: dict[str, Any], now: float) -> bool:
    channel = page["channel"]
    if channel == CHANNEL_OPEN or channel == CHANNEL_NONE:
        return False
    if page["gone_at"]:
        return True
    closed_for = now - page["closed_at"]
    gone = False
    if channel == CHANNEL_GOING_AWAY:
        # A request still in transit at a 1001 close is waited for: the page is gone
        # 5 s later, or once every item it marked sent has reached the server (M4).
        if closed_for >= CUTOFF_GOING_AWAY_WINDOW_SEC:
            gone = True
        else:
            facts = page["facts"]
            gone = all(
                (fact := facts.get(item_id)) is not None and (fact["attempts"] or fact["commits"])
                for item_id in page["sent_ids"])
    elif channel == CHANNEL_GRACE:
        gone = closed_for >= CUTOFF_GRACE_SEC
    if gone:
        page["gone_at"] = now
    return gone


def _new_fact() -> dict[str, Any]:
    return {
        "kind": "", "commits": {}, "last": 0, "writes": 0, "max_ordinal": 0, "active": 0, "attempts": 0,
        "ended": {}, "last_end": None, "page_state": "", "reported": False, "subs": set(),
        "touched": time.time(), "pushed": "", "evicted": False,
    }


def _fact_locked(page: dict[str, Any], edit_id: str, *, create: bool) -> dict[str, Any] | None:
    facts = page["facts"]
    fact = facts.get(edit_id)
    if fact is None and create:
        fact = facts[edit_id] = _new_fact()
        # A fact recreated after eviction lost its history: it reads unknown, evicted
        # unless it commits again (audit M-2; never re-sealed as fresh).
        fact["evicted"] = page["evicted"].pop(edit_id, None) is not None
        _trim_facts_locked(page, time.time())
    if fact is not None:
        fact["touched"] = time.time()
        facts.move_to_end(edit_id)
    return fact


def _trim_facts_locked(page: dict[str, Any], now: float) -> None:
    """Unreferenced facts are kept 10 minutes, at most 2,048 per page, oldest first.
    A fact a submission references is never dropped."""
    facts = page["facts"]
    over = len(facts) - CUTOFF_MAX_FACTS_PER_PAGE
    for edit_id, fact in list(facts.items()):
        if fact["subs"] or fact["active"]:
            continue
        if over > 0 or now - fact["touched"] > CUTOFF_FACT_RETENTION_SEC:
            del facts[edit_id]
            page["sent_ids"].discard(edit_id)
            page["evicted"][edit_id] = now
            over -= 1
    while len(page["evicted"]) > CUTOFF_MAX_EVICTED_PER_PAGE:
        page["evicted"].popitem(last=False)


def _clean_label(value: Any) -> str:
    text = _LABEL_DROP_RE.sub("", str(value or "")).strip()
    return text[:CUTOFF_LABEL_MAX]


def _code_text(value: Any) -> str:
    text = re.sub(r"[^a-z0-9_]", "", str(value or "").lower())
    return text[:48]


# -- outcome derivation (refinement 12) --------------------------------------------------

def _needed_ordinals(fact: dict[str, Any]) -> range | None:
    if fact["kind"] != "unit":
        return range(1, 2)
    if fact["writes"]:
        # The page ended the unit naming how many writes it made (Part 1.2 R8): every
        # one of them is needed, not only the highest the server happened to see.
        return range(1, max(fact["writes"], fact["last"]) + 1)
    if fact["last"]:
        return range(1, fact["last"] + 1)
    if fact["page_state"] == ITEM_SENT_ENDED and fact["max_ordinal"]:
        # A unit the page closed as sent without a write marked last: what it sent is
        # the unit. One closed `unsent_ended` after a write was sent was cut off
        # mid-gesture, and is refused (refinement 12; audit M-1).
        return range(1, fact["max_ordinal"] + 1)
    return None


def _refusal_code(fact: dict[str, Any], needed: range | None) -> str:
    if needed is None and fact["kind"] == "unit":
        return "incomplete"
    for ordinal in needed or ():
        if ordinal not in fact["commits"]:
            end = fact["ended"].get(ordinal)
            if end is not None:
                return end[1] or f"http_{end[0]}"
            return "not_received"
    end = fact["last_end"]
    if end is not None:
        return end[1] or f"http_{end[0]}"
    return "not_received"


def _outcome_locked(page: dict[str, Any] | None, edit_id: str, now: float) -> tuple[str, str]:
    """``(outcome, code)`` of one logical edit, from the server's records alone."""
    if page is None:
        return OUTCOME_UNKNOWN, "evidence_lost"
    fact = page["facts"].get(edit_id)
    if fact is None:
        if edit_id in page["evicted"]:
            return OUTCOME_UNKNOWN, "evicted"
        return (OUTCOME_UNKNOWN, "page_gone") if _page_gone_locked(page, now) else (OUTCOME_WAIT, "")
    needed = _needed_ordinals(fact)
    if needed is not None and all(ordinal in fact["commits"] for ordinal in needed):
        return OUTCOME_COMMITTED, ""
    if fact["page_state"] == ITEM_NOOP_ENDED:
        # The page read the server and found the change held: a verified no-op (R5).
        return OUTCOME_COMMITTED, "verified_noop"
    if fact["active"]:
        return OUTCOME_WAIT, ""  # never failed for slowness
    if fact["evicted"]:
        return OUTCOME_UNKNOWN, "evicted"
    state = fact["page_state"]
    if state == ITEM_SENT_ENDED or (state == ITEM_UNSENT_ENDED and fact["attempts"]):
        return OUTCOME_REFUSED, _refusal_code(fact, needed)
    if state == ITEM_UNSENT_ENDED:
        # A reservation released with no write is skipped; a plain write never sent is refused.
        return (OUTCOME_SKIPPED, "not_sent") if fact["kind"] == "unit" else (OUTCOME_REFUSED, "not_sent")
    if _page_gone_locked(page, now):
        return OUTCOME_UNKNOWN, "page_gone"
    return OUTCOME_WAIT, ""


def edit_outcome(page_id: Any, edit_id: Any) -> tuple[str, str]:
    """``(outcome, code)`` of a logical edit; ``wait`` while it can still commit."""
    with _LOCK:
        return _outcome_locked(_CUTOFF_PAGES.get(_uuid(page_id)), _uuid(edit_id), time.time())


# -- listeners and waking ---------------------------------------------------------------

def add_cutoff_listener(listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
    """Call ``listener(event)`` for cutoff events the page channel pushes. Returns a remover.

    Events: ``{"type": "outcome", "page_id", "id", "outcome", "code"}`` when an item the
    page reported reaches a terminal outcome; ``{"type": "wait" | "failed", "page_id",
    "submission", "prompt_id", ...}`` from the read gate. Listeners run on whichever
    thread recorded the change and must hand the event to their own loop.
    """
    with _LOCK:
        _CUTOFF_LISTENERS.append(listener)

    def remove() -> None:
        with _LOCK:
            if listener in _CUTOFF_LISTENERS:
                _CUTOFF_LISTENERS.remove(listener)

    return remove


def add_cutoff_waker(waker: Callable[[], None]) -> Callable[[], None]:
    """Call ``waker()`` (under the lock, from any thread) whenever cutoff state changes.

    For a waiter on an event loop: the waker only hands a wake to that loop
    (``loop.call_soon_threadsafe``). Returns a remover.
    """
    with _LOCK:
        _CUTOFF_WAKERS.append(waker)

    def remove() -> None:
        with _LOCK:
            if waker in _CUTOFF_WAKERS:
                _CUTOFF_WAKERS.remove(waker)

    return remove


def _notify_changed_locked() -> None:
    _CUTOFF_CHANGED.notify_all()
    for waker in list(_CUTOFF_WAKERS):
        try:
            waker()
        except Exception:
            logger.debug("A cutoff waker failed", exc_info=True)


def _emit(events: list[dict[str, Any]]) -> None:
    if not events:
        return
    with _LOCK:
        listeners = list(_CUTOFF_LISTENERS)
    for event in events:
        for listener in listeners:
            try:
                listener(dict(event))
            except Exception:
                logger.exception("Cutoff listener failed")


def emit_cutoff_event(event: dict[str, Any]) -> None:
    """Hand a read-gate event (``wait``, ``failed``) to the page channel."""
    _emit([event])


def _changed_locked(page: dict[str, Any] | None, edit_ids, now: float) -> list[dict[str, Any]]:
    """After a fact changed: settle what it decides, collect outcome pushes, wake waiters."""
    events = []
    if page is not None:
        for edit_id in edit_ids:
            fact = page["facts"].get(edit_id)
            if fact is None:
                continue
            outcome, code = _outcome_locked(page, edit_id, now)
            if fact["reported"] and outcome in TERMINAL_OUTCOMES and fact["pushed"] != outcome:
                fact["pushed"] = outcome
                events.append({"type": "outcome", "page_id": page["page_id"], "id": edit_id,
                               "outcome": outcome, "code": code})
            for sub_id in list(fact["subs"]):
                sub = _CUTOFF_SUBMISSIONS.get(sub_id)
                if sub is not None:
                    _settle_check_locked(sub, now)
    _notify_changed_locked()
    return events


# -- recording (route side) -------------------------------------------------------------

def _edit_parts(edit: Any) -> tuple[str, str, int, bool, str] | None:
    if not isinstance(edit, dict):
        return None
    page_id, edit_id = _uuid(edit.get("page_id")), _uuid(edit.get("edit_id"))
    ordinal = edit.get("ordinal")
    if not page_id or not edit_id or not isinstance(ordinal, int) or isinstance(ordinal, bool) or ordinal < 1:
        return None
    return page_id, edit_id, ordinal, bool(edit.get("last")), "unit" if edit.get("kind") == "unit" else "write"


def _note_write_locked(fact: dict[str, Any], ordinal: int, last: bool, kind: str) -> None:
    if kind == "unit":
        fact["kind"] = "unit"
    elif not fact["kind"]:
        fact["kind"] = "write"
    fact["max_ordinal"] = max(fact["max_ordinal"], ordinal)
    if last and fact["kind"] == "unit":
        fact["last"] = max(fact["last"], ordinal)


def cutoff_attempt_begin(edit: Any) -> tuple[str, str, int] | None:
    """A request carrying a logical edit reached its handler: the attempt is active.

    Returns the handle `cutoff_attempt_end` takes, or None when the edit is malformed.
    Active means accepted: a request waiting for the project lock or in the pool is
    never failed for slowness.
    """
    parts = _edit_parts(edit)
    if parts is None:
        return None
    page_id, edit_id, ordinal, last, kind = parts
    now = time.time()
    with _LOCK:
        page = _page_locked(page_id, now, create=True)
        fact = _fact_locked(page, edit_id, create=True)
        _note_write_locked(fact, ordinal, last, kind)
        fact["active"] += 1
        fact["attempts"] += 1
        events = _changed_locked(page, [edit_id], now)
    _emit(events)
    return page_id, edit_id, ordinal


def cutoff_attempt_end(handle: Any, status: int, code: str = "") -> None:
    """The attempt's response left the outermost Sonder middleware with ``status``."""
    if not (isinstance(handle, tuple) and len(handle) == 3):
        return
    page_id, edit_id, ordinal = handle
    now = time.time()
    with _LOCK:
        page = _CUTOFF_PAGES.get(page_id)
        fact = _fact_locked(page, edit_id, create=False) if page is not None else None
        if fact is None:
            return
        fact["active"] = max(0, fact["active"] - 1)
        end = (int(status or 0), _code_text(code))
        fact["ended"][ordinal] = end
        fact["last_end"] = end
        events = _changed_locked(page, [edit_id], now)
    _emit(events)


def record_edit_committed(edit: Any, how: str = COMMIT_SAVED) -> bool:
    """Record a run-reading write's commit, verified no-op or receipt replay.

    Called from the saved hook (`write_request.edit_for_saved`) and from the explicit
    record sites of routes that commit without it. Returns whether an edit was named.
    """
    parts = _edit_parts(edit)
    if parts is None:
        return False
    page_id, edit_id, ordinal, last, kind = parts
    how = how if how in (COMMIT_SAVED, COMMIT_NOOP, COMMIT_RECEIPT) else COMMIT_SAVED
    now = time.time()
    with _LOCK:
        page = _page_locked(page_id, now, create=True)
        fact = _fact_locked(page, edit_id, create=True)
        _note_write_locked(fact, ordinal, last, kind)
        fact["commits"].setdefault(ordinal, how)
        events = _changed_locked(page, [edit_id], now)
    _emit(events)
    return True


# -- the page channel (page side) -------------------------------------------------------

def _issue_locked(page: dict[str, Any], count: int) -> list[str]:
    ids = []
    for _ in range(max(0, min(int(count), CUTOFF_ID_BATCH))):
        _CUTOFF_ISSUED_COUNT[0] += 1
        cutoff_id = f"{CUTOFF_ID_PREFIX}.{CUTOFF_INCARNATION}.{_CUTOFF_ISSUED_COUNT[0]}.{secrets.token_hex(4)}"
        page["issued"][cutoff_id] = time.time()
        _CUTOFF_ISSUED[cutoff_id] = page["page_id"]
        ids.append(cutoff_id)
    while len(page["issued"]) > CUTOFF_MAX_ISSUED_PER_PAGE:
        old, _at = page["issued"].popitem(last=False)
        _CUTOFF_ISSUED.pop(old, None)  # now `expired`
    return ids


def cutoff_hello(page_id: Any, resume: Any = "", open_sent=()) -> dict[str, Any]:
    """A page opened (or reopened) its channel.

    Same page id and its resume secret: the page resumes, and the outcomes of the
    open, sent items it names are restated. A page id held under another secret
    starts a new page identity (``page_id`` in the answer). Returns
    ``{page_id, resume, ids, incarnation, outcomes, seq, resumed, conn}``; ``conn``
    names this connection for `cutoff_channel_closed`.
    """
    now = time.time()
    page_id = _uuid(page_id)
    resume = str(resume or "")
    with _LOCK:
        _cutoff_sweep_locked(now, force=True)
        page = _CUTOFF_PAGES.get(page_id) if page_id else None
        resumed = bool(page is not None and page["secret_hash"] and resume
                       and secrets.compare_digest(page["secret_hash"], _secret_hash(resume)))
        if page is not None and page["secret_hash"] and not resumed:
            page = None
            page_id = ""
        if not page_id:
            page_id = _uuid(str(uuid.uuid4()))
        if page is None:
            page = _page_locked(page_id, now, create=True)
        if not resumed:
            resume = secrets.token_urlsafe(24)
            page["secret_hash"] = _secret_hash(resume)
            page["acked_seq"] = 0
        page["channel"] = CHANNEL_OPEN
        page["closed_at"] = 0.0
        page["gone_at"] = 0.0
        page["conn"] = next(_CUTOFF_CONN_SEQ)
        outcomes = []
        for item_id in list(open_sent or ())[:CUTOFF_MAX_ITEMS_PER_SUBMISSION]:
            item_id = _uuid(item_id)
            if not item_id:
                continue
            fact = page["facts"].get(item_id)
            if fact is None:
                if item_id in page["evicted"]:
                    outcomes.append({"id": item_id, "outcome": OUTCOME_UNKNOWN, "code": "evicted"})
                    continue
                fact = _fact_locked(page, item_id, create=True)
                if not fact["page_state"]:
                    fact["page_state"] = ITEM_SENT
            fact["reported"] = True
            fact["pushed"] = ""
            outcome, code = _outcome_locked(page, item_id, now)
            if outcome in TERMINAL_OUTCOMES:
                fact["pushed"] = outcome
                outcomes.append({"id": item_id, "outcome": outcome, "code": code})
        ids = _issue_locked(page, CUTOFF_ID_BATCH)
        events = _changed_locked(page, [], now)
        answer = {"page_id": page_id, "resume": resume, "ids": ids, "incarnation": CUTOFF_INCARNATION,
                  "outcomes": outcomes, "seq": page["acked_seq"], "resumed": resumed,
                  "conn": page["conn"]}
    _emit(events)
    return answer


def cutoff_refill(page_id: Any) -> list[str]:
    with _LOCK:
        page = _CUTOFF_PAGES.get(_uuid(page_id))
        if page is None or page["channel"] != CHANNEL_OPEN:
            return []
        return _issue_locked(page, CUTOFF_ID_BATCH)


SEQ_OK, SEQ_DUPLICATE, SEQ_GAP = "ok", "duplicate", "gap"


def cutoff_accept_seq(page_id: Any, seq: Any) -> str:
    """Take a page message's sequence number: ``ok`` for the next one, ``duplicate`` for
    one already taken (dropped), ``gap`` for one past the next (not taken; the page
    resends from the acknowledged one, audit L-2)."""
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return SEQ_GAP
    with _LOCK:
        page = _CUTOFF_PAGES.get(_uuid(page_id))
        if page is None:
            return SEQ_GAP
        if seq <= page["acked_seq"]:
            return SEQ_DUPLICATE
        if seq != page["acked_seq"] + 1:
            return SEQ_GAP
        page["acked_seq"] = seq
        return SEQ_OK


def cutoff_rewind_seq(page_id: Any, seq: Any) -> None:
    """Give back a sequence number whose message failed to apply, so its resend is taken."""
    with _LOCK:
        page = _CUTOFF_PAGES.get(_uuid(page_id))
        if page is not None and isinstance(seq, int) and page["acked_seq"] == seq:
            page["acked_seq"] = seq - 1


def cutoff_channel_closed(page_id: Any, close_code: Any, conn: Any = None) -> None:
    """The page's channel closed: 1001 starts the short going-away window, anything else
    the 90 s grace. A close of a connection a later hello superseded changes nothing."""
    now = time.time()
    with _LOCK:
        page = _CUTOFF_PAGES.get(_uuid(page_id))
        if page is None or page["channel"] != CHANNEL_OPEN:
            return
        if conn is not None and conn != page["conn"]:
            return
        page["channel"] = CHANNEL_GOING_AWAY if close_code == GOING_AWAY_CLOSE_CODE else CHANNEL_GRACE
        page["closed_at"] = now
        events = _changed_locked(page, [], now)
    _emit(events)


def _unsettled_counts_locked(page_id: str) -> tuple[int, int]:
    total = mine = 0
    for sub in _CUTOFF_SUBMISSIONS.values():
        if sub["settled"] is None and not sub["capped"]:
            total += 1
            if sub["page_id"] == page_id:
                mine += 1
    return mine, total


def _over_cap_locked(page_id: str) -> bool:
    mine, total = _unsettled_counts_locked(page_id)
    return mine >= CUTOFF_MAX_UNSETTLED_PER_PAGE or total >= CUTOFF_MAX_UNSETTLED_TOTAL


def _new_submission_locked(sub_id: str, page_id: str, kind: str, state: str, now: float) -> dict[str, Any]:
    _CUTOFF_ISSUED.pop(sub_id, None)
    page = _CUTOFF_PAGES.get(page_id)
    if page is not None:
        page["issued"].pop(sub_id, None)
        page["submissions"].add(sub_id)
    sub = {
        "id": sub_id, "page_id": page_id, "kind": "sdk" if kind == "sdk" else "canvas", "state": state,
        "items_known": False, "labels": {}, "item_kinds": {}, "prompt_ids": set(),
        "children": {}, "settled": None, "capped": False, "created_at": now, "posted": None,
        # Sonder App session items (Part 1.4 R3): item id -> category. Only the
        # Generate waits for them by scope; the node read is unchanged.
        "session_items": {}, "session_failures": [],
    }
    _CUTOFF_SUBMISSIONS[sub_id] = sub
    return sub


def _malformed_items(items: Any) -> bool:
    """Whether an item list cannot be taken whole: not a list, past the per-submission
    bound, or holding an entry that is not an item with a UUID id."""
    if not isinstance(items, list) or len(items) > CUTOFF_MAX_ITEMS_PER_SUBMISSION:
        return True
    return any(not isinstance(raw, dict) or not _uuid(raw.get("id")) for raw in items)


def cutoff_items(page_id: Any, sub_id: Any, items: Any, *, kind: str = "canvas") -> str:
    """The page's item list for a cutoff it sealed. Items are resolved already:
    ``[{"id", "kind", "label", "project_dir", "project", "state"}]``.

    Accepted only from the page the id was issued to, for that submission. Returns
    ``"ok"`` or why not (``not_issued``, ``other_page``, ``duplicate_list``), or
    ``malformed`` for a list that cannot be taken whole (`_malformed_items`), which
    settles the submission failed.
    """
    page_id = _uuid(page_id)
    sub_id = sub_id if is_cutoff_id(sub_id) else ""
    now = time.time()
    with _LOCK:
        page = _CUTOFF_PAGES.get(page_id)
        if page is None or not sub_id:
            return "not_issued"
        sub = _CUTOFF_SUBMISSIONS.get(sub_id)
        if sub is None:
            owner = _CUTOFF_ISSUED.get(sub_id)
            if owner is None:
                return "not_issued"
            if owner != page_id:
                return "other_page"
            # The list arrived before the put: the cap is checked here, as `bind_cutoff`
            # checks it for a put that arrives first. A submission past it is created
            # capped, so its queue item fails visibly at its read.
            over = _over_cap_locked(page_id)
            sub = _new_submission_locked(sub_id, page_id, kind, "sealed", now)
            sub["capped"] = over
        elif sub["page_id"] != page_id:
            return "other_page"
        elif sub["items_known"]:
            return "duplicate_list"
        if kind == "sdk":
            sub["kind"] = "sdk"  # a put may have created it first (audit M-5)
        if not sub["capped"] and _malformed_items(items):
            # Items the server cannot read are never dropped silently: the read would
            # go ahead without them. Every Editor of the submission fails (audit H-2).
            sub["items_known"] = True
            sub["settled"] = [("*", "", "", OUTCOME_UNKNOWN, "malformed_list")]
            _notify_changed_locked()
            return "malformed"
        if sub["capped"]:
            sub["items_known"] = True
            events = _changed_locked(page, [], now)
        else:
            touched = []
            for raw in items:
                item_id = _uuid(raw.get("id"))
                state = raw.get("state") if raw.get("state") in ITEM_STATES else ITEM_SENT
                fact = _fact_locked(page, item_id, create=True)
                if raw.get("kind") == "unit":
                    fact["kind"] = "unit"
                elif not fact["kind"]:
                    fact["kind"] = "write"
                fact["page_state"] = state
                _note_writes_locked(fact, state, raw.get("writes"))
                fact["reported"] = True
                fact["subs"].add(sub_id)
                if state == ITEM_SENT:
                    page["sent_ids"].add(item_id)
                else:
                    page["sent_ids"].discard(item_id)
                directory = str(raw.get("project_dir") or "")
                sub["labels"][item_id] = _clean_label(raw.get("label"))
                sub["item_kinds"][item_id] = (directory, str(raw.get("project") or "")[:256])
                if raw.get("scope") == "session":
                    # A Sonder App session write (Controls, a workflow switch): its
                    # Generate waits for it before building (Part 1.4 R3).
                    sub["session_items"][item_id] = _code_text(raw.get("category"))
                touched.append(item_id)
            sub["items_known"] = True
            events = _changed_locked(page, touched, now)
            _settle_check_locked(sub, now)
            _notify_changed_locked()
    _emit(events)
    return "ok"


def _note_writes_locked(fact: dict[str, Any], state: str, writes: Any) -> None:
    """A unit ended ``sent_ended`` with the number of writes it made (R8)."""
    if state != ITEM_SENT_ENDED or fact["kind"] != "unit":
        return
    if isinstance(writes, int) and not isinstance(writes, bool) and 1 <= writes <= MAX_UNIT_WRITES:
        fact["writes"] = max(fact["writes"], writes)


def cutoff_item_state(page_id: Any, item_id: Any, state: Any, writes: Any = None) -> bool:
    """A page-side state change for an item, listed or not (a listed item's later state,
    or a lost reply the page wants the outcome of). The item becomes *reported*: its
    terminal outcome is pushed. ``writes`` is a unit's write count at ``sent_ended``."""
    page_id, item_id = _uuid(page_id), _uuid(item_id)
    if not page_id or not item_id or state not in ITEM_STATES:
        return False
    now = time.time()
    with _LOCK:
        page = _CUTOFF_PAGES.get(page_id)
        if page is None:
            return False
        fact = page["facts"].get(item_id)
        if fact is None and item_id in page["evicted"]:
            events = [{"type": "outcome", "page_id": page_id, "id": item_id,
                       "outcome": OUTCOME_UNKNOWN, "code": "evicted"}]
        else:
            fact = _fact_locked(page, item_id, create=True)
            fact["page_state"] = state
            fact["reported"] = True
            _note_writes_locked(fact, state, writes)
            if state == ITEM_SENT:
                page["sent_ids"].add(item_id)
            else:
                page["sent_ids"].discard(item_id)
            events = _changed_locked(page, [item_id], now)
    _emit(events)
    return True


def cutoff_release_submission(page_id: Any, sub_id: Any) -> bool:
    """The page's post was refused before admission: release its sealed submission."""
    page_id = _uuid(page_id)
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is not None and sub["id"] in _CUTOFF_HOLDS:
            # A Sonder App Generate still holds it (Part 1.4): its last unhold decides.
            return False
        if sub is None or sub["page_id"] != page_id or sub["prompt_ids"]:
            if sub is None and _CUTOFF_ISSUED.get(str(sub_id or "")) == page_id:
                _release_id_locked(str(sub_id), page_id)
                _notify_changed_locked()
                return True
            return False
        _release_submission_locked(sub)
        _notify_changed_locked()
        return True


def cutoff_posted(page_id: Any, sub_id: Any, prompt_id: Any) -> bool:
    """The page's post answered (``prompt_id``) or lost its reply (``None``)."""
    page_id = _uuid(page_id)
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is None or sub["page_id"] != page_id:
            return False
        sub["posted"] = _key(prompt_id) or None
        return True


# -- the Sonder App's Generate (Part 1.4) -----------------------------------------------

def cutoff_hold(sub_id: Any, count: int = 1) -> bool:
    """A Generate holds its submission until each of its children is put or definitely
    not (R5): released ids, the unbound TTL and release at the last binding all skip
    it. ``count`` holds at once, one per child. False for an id that is not a cutoff id."""
    if not is_cutoff_id(sub_id) or count < 1:
        return False
    with _LOCK:
        _CUTOFF_HOLDS[sub_id] = _CUTOFF_HOLDS.get(sub_id, 0) + int(count)
    return True


def cutoff_unhold(sub_id: Any, count: int = 1) -> None:
    """Let go of ``count`` holds. On the last one, a submission no prompt is bound to is
    released (its id joins the page's released ids), and so is an id issued but never
    sealed into a submission."""
    if not is_cutoff_id(sub_id) or count < 1:
        return
    with _LOCK:
        held = _CUTOFF_HOLDS.get(sub_id, 0)
        if held <= 0:
            return
        if held > count:
            _CUTOFF_HOLDS[sub_id] = held - count
            return
        del _CUTOFF_HOLDS[sub_id]
        sub = _CUTOFF_SUBMISSIONS.get(sub_id)
        if sub is not None:
            if not sub["prompt_ids"] and not any(b["submission"] == sub_id for b in _CUTOFF_BINDINGS.values()):
                _release_submission_locked(sub)
        elif (owner := _CUTOFF_ISSUED.get(sub_id)) is not None:
            _release_id_locked(sub_id, owner)
        _notify_changed_locked()


def cutoff_held(sub_id: Any) -> int:
    with _LOCK:
        return _CUTOFF_HOLDS.get(str(sub_id or ""), 0)


SESSION_READY, SESSION_WAIT, SESSION_FAIL = "ready", "wait", "fail"
# What a Generate refuses with when a session item did not commit: a Controls change,
# or anything else (a workflow switch, a submission that is not live).
CODE_CONTROLS_NOT_SAVED, CODE_EDITS_NOT_SAVED = "controls_not_saved", "edits_not_saved"


def _session_fail(failures: list[tuple[str, str, str, str]]) -> dict[str, Any]:
    label, outcome, code, category = failures[0]
    return {"state": SESSION_FAIL, "code": CODE_CONTROLS_NOT_SAVED if category == "controls" else CODE_EDITS_NOT_SAVED,
            "label": label, "outcome": outcome, "reason": code,
            "message": _generate_failure_message([(lab, out, cod) for lab, out, cod, _cat in failures])}


def _not_live(code: str, words: str) -> dict[str, Any]:
    return {"state": SESSION_FAIL, "code": CODE_EDITS_NOT_SAVED, "label": "", "outcome": OUTCOME_UNKNOWN,
            "reason": code, "message": f"{words}; nothing was generated. Generate again."}


def cutoff_session_state(sub_id: Any) -> dict[str, Any]:
    """What a Sonder App Generate waits for before it builds: ``{"state", ...}``.

    ``ready`` once every session item of the submission committed (the node read's own
    rule: only committed lets it go on); ``fail`` at once for a session item refused or
    unknown, or a submission that is not live (a page id the server never issued, one
    expired, released, abandoned or capped, a damaged list, a page gone before its
    list), with ``code``, ``label`` and a Generate ``message``; else ``wait`` with
    ``left`` (None until the list arrives) and ``kinds``. A list with no session item is
    ready: its project items are waited for in each child's Editor.
    """
    now = time.time()
    sub_id = sub_id if isinstance(sub_id, str) else ""
    if not is_cutoff_id(sub_id):
        # The page sealed while its channel was unconfirmed (`page.` id), or sent no id.
        return _not_live("not_issued", "This Generate's pending edits could not be recorded")
    with _LOCK:
        _cutoff_sweep_locked(now)
        sub = _CUTOFF_SUBMISSIONS.get(sub_id)
        if sub is None:
            owner = _CUTOFF_ISSUED.get(sub_id)
            if owner is not None:
                page = _CUTOFF_PAGES.get(owner)
                if page is None or _page_gone_locked(page, now):
                    return _not_live("page_gone_before_list",
                                     "This Generate's page closed before its edits were recorded")
                return {"state": SESSION_WAIT, "left": None, "kinds": []}
            if sub_id in _CUTOFF_RELEASED:
                return _not_live("released", "This Generate's record of its edits was released")
            if sub_id in _CUTOFF_TOMBSTONES:
                return _not_live(VERDICT_ABANDONED, "This Generate's page closed before it was sent")
            match = _CUTOFF_ID_RE.fullmatch(sub_id)
            if match and (match.group(1) != CUTOFF_INCARNATION or int(match.group(2)) <= _CUTOFF_ISSUED_COUNT[0]):
                return _not_live(VERDICT_EXPIRED, "This Generate's record of its pending edits has expired")
            return _not_live(VERDICT_NEVER_ISSUED, "This Generate's pending edits were never recorded")
        if sub["capped"]:
            return _not_live(VERDICT_CAPPED, _VERDICT_WORDS[VERDICT_CAPPED])
        if sub["settled"] is not None:
            whole = [item for item in sub["settled"] if item[0] == "*"]
            if whole:
                _dir, _project, label, outcome, code = whole[0]
                return _not_live(code, "This Generate's list of edits could not be read"
                                 if code == "malformed_list" else
                                 "This Generate's page closed before its edits were recorded")
            if sub["session_failures"]:
                return _session_fail(sub["session_failures"])
            return {"state": SESSION_READY}
        page = _CUTOFF_PAGES.get(sub["page_id"])
        if not sub["items_known"]:
            if page is None or _page_gone_locked(page, now):
                return _not_live("page_gone_before_list", "This Generate's page closed before its edits were recorded")
            return {"state": SESSION_WAIT, "left": None, "kinds": []}
        waiting, failures = [], []
        for item_id, category in sub["session_items"].items():
            outcome, code = _outcome_locked(page, item_id, now)
            if outcome == OUTCOME_COMMITTED:
                continue
            label = sub["labels"].get(item_id, "")
            if outcome == OUTCOME_WAIT:
                waiting.append(label)
            else:
                failures.append((label, outcome, code, category))
        if failures:
            return _session_fail(failures)
        if waiting:
            return {"state": SESSION_WAIT, "left": len(waiting), "kinds": sorted(set(filter(None, waiting)))}
        return {"state": SESSION_READY}


# -- settling, release and the sweep ----------------------------------------------------

def _settle_check_locked(sub: dict[str, Any], now: float) -> None:
    """Settle a submission once every item is terminal (or its page left before its list).

    A settled submission keeps only its failures, each with the project it belongs to;
    its facts lose this reference and age out like any other.
    """
    if sub["settled"] is not None or sub["capped"]:
        return
    page = _CUTOFF_PAGES.get(sub["page_id"])
    if not sub["items_known"]:
        if page is None or _page_gone_locked(page, now):
            sub["settled"] = [("*", "", "", OUTCOME_UNKNOWN, "page_gone_before_list")]
            _drop_item_refs_locked(sub)
        return
    failures, session_failures = [], []
    for item_id, (item_dir, item_project) in sub["item_kinds"].items():
        outcome, code = _outcome_locked(page, item_id, now)
        if outcome == OUTCOME_WAIT:
            return
        if outcome != OUTCOME_COMMITTED:
            failures.append((item_dir, item_project, sub["labels"].get(item_id, ""), outcome, code))
            if item_id in sub["session_items"]:
                session_failures.append((sub["labels"].get(item_id, ""), outcome, code,
                                         sub["session_items"][item_id]))
    sub["settled"] = failures
    sub["session_failures"] = session_failures
    _drop_item_refs_locked(sub)


def _drop_item_refs_locked(sub: dict[str, Any]) -> None:
    page = _CUTOFF_PAGES.get(sub["page_id"])
    if page is None:
        return
    for item_id in sub["item_kinds"]:
        fact = page["facts"].get(item_id)
        if fact is not None:
            fact["subs"].discard(sub["id"])


def _release_id_locked(sub_id: str, page_id: str) -> None:
    _CUTOFF_ISSUED.pop(sub_id, None)
    page = _CUTOFF_PAGES.get(page_id)
    if page is not None:
        page["issued"].pop(sub_id, None)
        page["submissions"].discard(sub_id)
        page["released"].append(sub_id)
        while len(page["released"]) > CUTOFF_MAX_RELEASED_PER_PAGE:
            _CUTOFF_RELEASED.pop(page["released"].popleft(), None)
    _CUTOFF_RELEASED[sub_id] = page_id
    while len(_CUTOFF_RELEASED) > CUTOFF_MAX_RELEASED_TOTAL:
        _CUTOFF_RELEASED.popitem(last=False)


def _release_submission_locked(sub: dict[str, Any]) -> None:
    _drop_item_refs_locked(sub)
    _CUTOFF_SUBMISSIONS.pop(sub["id"], None)
    _release_id_locked(sub["id"], sub["page_id"])


def _abandon_submission_locked(sub: dict[str, Any]) -> None:
    _drop_item_refs_locked(sub)
    _CUTOFF_SUBMISSIONS.pop(sub["id"], None)
    page = _CUTOFF_PAGES.get(sub["page_id"])
    if page is not None:
        page["submissions"].discard(sub["id"])
        page["tombstones"].append(sub["id"])
        while len(page["tombstones"]) > CUTOFF_MAX_TOMBSTONES_PER_PAGE:
            _CUTOFF_TOMBSTONES.pop(page["tombstones"].popleft(), None)
    _CUTOFF_TOMBSTONES[sub["id"]] = sub["page_id"]
    while len(_CUTOFF_TOMBSTONES) > CUTOFF_MAX_TOMBSTONES_PER_PAGE * 8:
        _CUTOFF_TOMBSTONES.popitem(last=False)


def _cutoff_sweep_locked(now: float, force: bool = False) -> None:
    """Abandon sealed submissions of gone pages, settle what time decided, trim facts and pages."""
    if not force and now - _CUTOFF_LAST_SWEEP[0] < _CUTOFF_SWEEP_INTERVAL_SEC:
        return
    _CUTOFF_LAST_SWEEP[0] = now
    for sub in list(_CUTOFF_SUBMISSIONS.values()):
        page = _CUTOFF_PAGES.get(sub["page_id"])
        gone = page is None or _page_gone_locked(page, now)
        # A held submission is a Sonder App Generate's, waiting or putting its
        # children: it is never abandoned, however long that takes (R5).
        if not sub["prompt_ids"] and sub["state"] == "sealed" and sub["id"] not in _CUTOFF_HOLDS and (
                (gone and (page is None or now - (page["gone_at"] or now) >= CUTOFF_ABANDON_AFTER_GONE_SEC))
                or now - sub["created_at"] >= CUTOFF_UNBOUND_TTL_SEC):
            _abandon_submission_locked(sub)
            continue
        _settle_check_locked(sub, now)
    for page_id, page in list(_CUTOFF_PAGES.items()):
        _trim_facts_locked(page, now)
        if (page["channel"] != CHANNEL_OPEN and not page["submissions"]
                and (page["channel"] == CHANNEL_NONE or _page_gone_locked(page, now))
                and now - page["seen_at"] > CUTOFF_GONE_PAGE_RETENTION_SEC):
            _drop_page_locked(page_id)


# -- binding at put (contract 5) --------------------------------------------------------

def _stamp_of(node: Any) -> dict[str, Any] | None:
    meta = node.get("_meta") if isinstance(node, dict) else None
    stamp = meta.get("sonder_cutoff") if isinstance(meta, dict) else None
    return stamp if isinstance(stamp, dict) else None


def cutoff_stamp(node: Any) -> tuple[str, int, int | None] | None:
    """``(id, p, child)`` of an Editor node's ``_meta.sonder_cutoff``, or None.

    ``p`` is 1 when the run has pending edits, else 0. Anything malformed is read as
    pending (``p = 1``) with whatever id it carries, so a damaged stamp never reads live.
    """
    stamp = _stamp_of(node)
    if stamp is None:
        return None
    sub_id = stamp.get("id")
    sub_id = sub_id if isinstance(sub_id, str) else ""
    pending = stamp.get("p")
    p = 0 if pending == 0 and not isinstance(pending, bool) else 1
    child = stamp.get("child")
    child = child if isinstance(child, int) and not isinstance(child, bool) and child >= 0 else None
    return sub_id[:96], p, child


def _freshness_locked(sub_id: str, p: int, prompt_id: str, child: int | None, now: float) -> tuple[str, dict | None]:
    """The freshness verdict for a stamp at ``put``, and the submission it binds (or None)."""
    sub = _CUTOFF_SUBMISSIONS.get(sub_id) if sub_id else None
    if sub is not None:
        others = sub["prompt_ids"] - {prompt_id}
        if others:
            if sub["kind"] == "sdk" and child is not None and child not in sub["children"].values():
                return VERDICT_OK, sub
            return VERDICT_DUPLICATE, sub
        if p == 0 and not sub["prompt_ids"]:
            _release_submission_locked(sub)
            return VERDICT_LEGACY, None
        return VERDICT_OK, sub
    owner = _CUTOFF_ISSUED.get(sub_id) if sub_id else None
    if owner is not None:
        if p == 0:
            _release_id_locked(sub_id, owner)  # p = 0 creates no submission
            return VERDICT_LEGACY, None
        # A child index is a Sonder App submission's, whichever of its list and its
        # first put arrives first (audit M-5).
        kind = "sdk" if child is not None else "canvas"
        if _over_cap_locked(owner):
            sub = _new_submission_locked(sub_id, owner, kind, "bound", now)
            sub["capped"] = True
            return VERDICT_CAPPED, sub
        return VERDICT_OK, _new_submission_locked(sub_id, owner, kind, "bound", now)
    if sub_id in _CUTOFF_RELEASED:
        return VERDICT_LEGACY, None
    if p == 0:
        return VERDICT_LEGACY, None
    if sub_id in _CUTOFF_TOMBSTONES:
        return VERDICT_ABANDONED, None
    match = _CUTOFF_ID_RE.fullmatch(sub_id or "")
    if match and match.group(1) == CUTOFF_INCARNATION and int(match.group(2)) <= _CUTOFF_ISSUED_COUNT[0]:
        return VERDICT_EXPIRED, None  # issued once, then released past its bound or never used
    if match and match.group(1) != CUTOFF_INCARNATION:
        return VERDICT_EXPIRED, None  # another process, or before a restart: evidence lost
    return VERDICT_NEVER_ISSUED, None


def bind_cutoff(prompt_id: Any, prompt: Any, client_id: str = "") -> int:
    """Bind every Editor's cutoff stamp in a queued prompt to its submission.

    Called from the queue's ``put`` hook with the receipts pass, before ComfyUI can
    start the prompt, and never skipped by that pass's early returns (H4). Creates one
    binding per stamped Editor with its freshness verdict; a binding over a cap is still
    created, as ``capped``, so the queue item fails visibly; a legacy ``p = 1`` stamp
    binds as ``legacy``, which reads live. A prompt id already bound makes every binding of that
    prompt id ``duplicate``. Returns the number of bindings.
    """
    prompt_id = _key(prompt_id)
    if not prompt_id or not isinstance(prompt, dict):
        return 0
    stamps = []
    for editor_key, node in prompt.items():
        if not isinstance(node, dict) or node.get("class_type") != EDITOR_CLASS_TYPE:
            continue
        stamp = cutoff_stamp(node)
        if stamp is not None:
            inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
            project = inputs.get("project")
            stamps.append((str(editor_key), stamp, project if isinstance(project, str) else ""))
    if not stamps:
        return 0
    now = time.time()
    with _LOCK:
        _cutoff_sweep_locked(now)
        already = any(key[0] == prompt_id for key in _CUTOFF_BINDINGS)
        for editor_key, (sub_id, p, child), project in stamps:
            if already:
                verdict, sub = VERDICT_DUPLICATE, None
            else:
                verdict, sub = _freshness_locked(sub_id, p, prompt_id, child, now)
            # A legacy `p = 1` stamp still binds, as `legacy`, which the gate reads live:
            # a replay of a released id must not fail as unrecorded (audit H-1). A
            # `p = 0` one needs none: the gate never looks.
            if verdict == VERDICT_LEGACY and p == 0:
                continue
            if sub is not None and verdict in (VERDICT_OK, VERDICT_CAPPED):
                sub["prompt_ids"].add(prompt_id)
                sub["state"] = "bound"
                if child is not None:
                    sub["children"].setdefault(prompt_id, child)
            _CUTOFF_BINDINGS[(prompt_id, editor_key)] = {
                "prompt_id": prompt_id, "editor_key": editor_key, "submission": sub_id,
                "page_id": sub["page_id"] if sub is not None else "", "child": child,
                "project": project[:256], "client_id": str(client_id or "")[:128], "verdict": verdict,
                "bound_at": now,
            }
        if already:
            for key, binding in _CUTOFF_BINDINGS.items():
                if key[0] == prompt_id:
                    binding["verdict"] = VERDICT_DUPLICATE
        _notify_changed_locked()
        return sum(1 for key in _CUTOFF_BINDINGS if key[0] == prompt_id)


def release_cutoff_prompts(prompt_ids) -> int:
    """Release the bindings of prompts that finished or left the queue.

    A submission none of whose bindings remain is released: its id joins the page's
    released ids (a later replay of it is legacy) and its facts lose this reference.
    Returns the number of bindings released.
    """
    wanted = {_key(item) for item in prompt_ids or () if _key(item)}
    if not wanted:
        return 0
    with _LOCK:
        released = 0
        touched = set()
        for key in [key for key in _CUTOFF_BINDINGS if key[0] in wanted]:
            binding = _CUTOFF_BINDINGS.pop(key)
            touched.add(binding["submission"])
            released += 1
        for sub_id in touched:
            sub = _CUTOFF_SUBMISSIONS.get(sub_id)
            if sub is None:
                continue
            sub["prompt_ids"] -= wanted
            for prompt_id in wanted:
                sub["children"].pop(prompt_id, None)
            # A Generate still putting children holds it: a later child binds to it (R5).
            if (not sub["prompt_ids"] and sub_id not in _CUTOFF_HOLDS
                    and not any(b["submission"] == sub_id for b in _CUTOFF_BINDINGS.values())):
                _release_submission_locked(sub)
        if released:
            _notify_changed_locked()
        return released


def sweep_cutoff_bindings(present: set[str] | None, grace: float | None = None) -> int:
    """Release bindings whose prompt ComfyUI no longer runs or holds (M11).

    ``present`` is every prompt id ComfyUI is running or holding; None (unknown)
    sweeps nothing. A binding younger than the grace is left: ``put`` binds just
    before the item lands in the queue. Returns the number released.
    """
    if present is None:
        return 0
    present = {_key(item) for item in present}  # keyed as bindings are (audit L-11)
    cutoff = time.time() - (CUTOFF_BINDING_SWEEP_GRACE_SEC if grace is None else grace)
    with _LOCK:
        gone = {binding["prompt_id"] for binding in _CUTOFF_BINDINGS.values()
                if binding["prompt_id"] not in present and binding["bound_at"] < cutoff
                and _RELEASE_STATE_BY_PROMPT.get(binding["prompt_id"], ("",))[0] != RELEASE_OPEN}
    return release_cutoff_prompts(gone)


def cutoff_binding(prompt_id: Any, editor_key: Any) -> dict[str, Any] | None:
    with _LOCK:
        binding = _CUTOFF_BINDINGS.get((_key(prompt_id), _key(editor_key)))
        return dict(binding) if binding is not None else None


def cutoff_binding_count() -> int:
    with _LOCK:
        return len(_CUTOFF_BINDINGS)


# -- the read gate's view (contract 2) --------------------------------------------------

READ_READY, READ_WAIT, READ_FAIL, READ_UNBOUND = "ready", "wait", "fail", "unbound"


def _matches(directory: str, item_dir: str) -> bool:
    """Whether an item holds the Editor reading ``directory``. An item whose project the
    server could not resolve holds every Editor of the submission: a failed resolution
    never narrows what a read waits for (audit H-3)."""
    return not item_dir or item_dir == directory


def cutoff_read_state(prompt_id: Any, editor_key: Any, directory: str) -> dict[str, Any]:
    """What one Editor's read waits for: ``{"state", "left", "kinds", "message", ...}``.

    ``directory`` is the Editor's canonical project directory (`run_cutoff.canonical_dir`).
    Only this project's items hold it; the list's arrival is the only shared wait.
    """
    now = time.time()
    with _LOCK:
        _cutoff_sweep_locked(now)
        binding = _CUTOFF_BINDINGS.get((_key(prompt_id), _key(editor_key)))
        if binding is None:
            return {"state": READ_UNBOUND}
        base = {"submission": binding["submission"], "page_id": binding["page_id"],
                "client_id": binding["client_id"]}
        if binding["verdict"] == VERDICT_LEGACY:
            return {**base, "state": READ_READY, "verdict": VERDICT_LEGACY}
        if binding["verdict"] != VERDICT_OK:
            return {**base, "state": READ_FAIL, "verdict": binding["verdict"],
                    "message": _verdict_message(binding["verdict"])}
        sub = _CUTOFF_SUBMISSIONS.get(binding["submission"])
        if sub is None:
            return {**base, "state": READ_FAIL, "verdict": "released",
                    "message": _failure_message([("", OUTCOME_UNKNOWN, "released")])}
        if sub["capped"]:
            return {**base, "state": READ_FAIL, "verdict": VERDICT_CAPPED, "message": _verdict_message(VERDICT_CAPPED)}
        if sub["settled"] is not None:
            failures = [(label, outcome, code) for item_dir, item_project, label, outcome, code in sub["settled"]
                        if item_dir == "*" or _matches(directory, item_dir)]
            if failures:
                return {**base, "state": READ_FAIL, "verdict": failures[0][1], "message": _failure_message(failures)}
            return {**base, "state": READ_READY}
        page = _CUTOFF_PAGES.get(sub["page_id"])
        if not sub["items_known"]:
            if page is None or _page_gone_locked(page, now):
                return {**base, "state": READ_FAIL, "verdict": OUTCOME_UNKNOWN,
                        "message": _failure_message([("", OUTCOME_UNKNOWN, "page_gone_before_list")])}
            return {**base, "state": READ_WAIT, "left": None, "kinds": []}
        waiting, failures = [], []
        for item_id, (item_dir, item_project) in sub["item_kinds"].items():
            if not _matches(directory, item_dir):
                continue
            outcome, code = _outcome_locked(page, item_id, now)
            if outcome == OUTCOME_COMMITTED:
                continue
            label = sub["labels"].get(item_id, "")
            if outcome == OUTCOME_WAIT:
                waiting.append(label)
            else:
                failures.append((label, outcome, code))
        if failures:
            return {**base, "state": READ_FAIL, "verdict": failures[0][1], "message": _failure_message(failures)}
        if waiting:
            return {**base, "state": READ_WAIT, "left": len(waiting), "kinds": sorted(set(filter(None, waiting)))}
        return {**base, "state": READ_READY}


def wait_for_cutoff_change(timeout: float) -> None:
    """Block the calling (prompt-worker) thread until a cutoff change or the timeout."""
    with _LOCK:
        _CUTOFF_CHANGED.wait(max(0.0, float(timeout)))


_OUTCOME_WORDS = {
    OUTCOME_REFUSED: "was refused",
    OUTCOME_UNKNOWN: "could not be confirmed",
    OUTCOME_SKIPPED: "was abandoned before it saved",
}
_CODE_WORDS = {
    "project_version_conflict": "the project changed",
    "page_gone": "its page closed before it was confirmed",
    "page_gone_before_list": "its page closed before the run's edits were recorded",
    "evicted": "it was too old to confirm",
    "evidence_lost": "the server lost track of it",
    "released": "the run's record was released",
    "not_received": "it never reached the server",
    "project_busy": "another ComfyUI server held the project",
    "malformed_list": "the run's list of edits could not be read",
    "incomplete": "it was stopped before all its changes were sent",
}


def _failure_message(failures: list[tuple[str, str, str]]) -> str:
    """A node error naming the edit (``(label, outcome, code)``): never the live project."""
    label, outcome, code = failures[0]
    what = (label[:1].upper() + label[1:]) if label else "An edit"
    if code == "not_sent":
        # Ended on the page with nothing sent for it: an edit given up before its
        # save, or the text of a draft whose save the server refused earlier (the
        # page lists that text again at each Run until it is retried or discarded).
        return _with_more(f"{what} made before this run was not saved", failures)
    reason = (_CODE_WORDS.get(code) or code.replace("_", " ")) if code else ""
    reason_text = f" ({reason})" if reason else ""
    head = f"{what} made before this run {_OUTCOME_WORDS.get(outcome, 'was not saved')}{reason_text}"
    return _with_more(head, failures)


def _with_more(head: str, failures: list[tuple[str, str, str]],
               ending: str = "the Editor did not read the project") -> str:
    more = len(failures) - 1
    tail = f", and {more} more edit{'s' if more > 1 else ''} did not save" if more > 0 else ""
    return f"{head}{tail}; {ending}."


def _generate_failure_message(failures: list[tuple[str, str, str]]) -> str:
    """A Sonder App Generate refused before building: names the session edit, as the
    node read's message does, but nothing was read (Part 1.4, audit M5)."""
    label, outcome, code = failures[0]
    what = (label[:1].upper() + label[1:]) if label else "An edit"
    if code == "not_sent":
        head = f"{what} made before this Generate was not saved"
    else:
        reason = (_CODE_WORDS.get(code) or code.replace("_", " ")) if code else ""
        head = f"{what} made before this Generate {_OUTCOME_WORDS.get(outcome, 'was not saved')}" + (
            f" ({reason})" if reason else "")
    return _with_more(head, failures, "nothing was generated")


_VERDICT_WORDS = {
    VERDICT_DUPLICATE: "This run's prompt was queued twice while its edits were pending",
    VERDICT_NEVER_ISSUED: "This run's pending edits were never recorded",
    VERDICT_EXPIRED: "This run's record of its pending edits has expired (the server restarted, or it was "
                     "queued again from history)",
    VERDICT_ABANDONED: "This run's page closed before the run was queued",
    VERDICT_CAPPED: "Too many runs were waiting for edits to save",
}


def _verdict_message(verdict: str) -> str:
    head = _VERDICT_WORDS.get(verdict, "This run's pending edits could not be checked")
    return f"{head}; the Editor did not read the project. Run it again."


def reset_for_tests() -> None:
    with _LOCK:
        _CANCELS.clear()
        _RELEASES.clear()
        _KEY_BY_PROMPT_OBJECT.clear()
        _TOKENS.clear()
        _RELEASE_STATE_BY_PROMPT.clear()
        _RUN_FINISHED_LISTENERS.clear()
        _RECEIPTS.clear()
        _PARKED.clear()
        _BOUND.clear()
        _BOUND_TOMBSTONES.clear()
        _CUTOFF_LISTENERS.clear()
        _CUTOFF_PAGES.clear()
        _CUTOFF_SUBMISSIONS.clear()
        _CUTOFF_BINDINGS.clear()
        _CUTOFF_ISSUED.clear()
        _CUTOFF_RELEASED.clear()
        _CUTOFF_TOMBSTONES.clear()
        _CUTOFF_WAKERS.clear()
        _CUTOFF_HOLDS.clear()
        _CUTOFF_ISSUED_COUNT[0] = 0
        _CUTOFF_LAST_SWEEP[0] = 0.0
