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
- **Attempts** are the sends of a Sonder App job (Jobs, feature break Plan D): one
  record per try, by prompt id, made before the send. It alone says whether the try got
  into ComfyUI's queue (``server/job_gate.py``), and it names the kept pin the run reads.
- **Bound runs** are what binding creates: per prompt id, the run's owners,
  ``seq``, workflow and lifecycle (queued, started, finished or removed), bounded
  and fair across owners. This is the one record of a registered run;
  ``run_outputs`` keeps only what was observed for it.
- **Execution roots** are the output nodes ComfyUI will run (``outputs_to_execute``),
  frozen on every record at ``get`` whether or not anyone registered the run. The
  scope they imply is computed once per prompt and shared by its release record
  and its bound run.

No project layer (the standard library, and the commit journal's baseline) and
thread-safe: the hook runs on ComfyUI's prompt-worker thread and routes run on the
event loop. Everything here is ephemeral by design; ComfyUI's
queue does not survive a restart either.
"""

import collections
import hashlib
import itertools
import logging
import os
import re
import secrets
import threading
import time
import uuid
from typing import Any, Callable

from . import project_commit_journal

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
        if hinted is not None and _token_is_for_locked(hinted, prompt_id):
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

    A job has at most one lease (Run cutoff Phase 2): taking it drops it from every
    other record. Claims run on ComfyUI's one prompt worker, and only a job that is
    ``pending`` on live is claimed, so a lease another record still holds on it is
    stale (its run no longer has the job ``running``); left there, that run's release
    would return this run's claim to pending. The record's other leases stay, so two
    Editors of one prompt on one project keep both; a claim whose save did not land
    gives up only its own job (`drop_lease`).
    """
    key = _key(key)
    project_dir, job_id = str(project_dir or ""), str(job_id or "")
    if not job_id or not project_dir:
        return False
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None:
            return False
        for other in _RELEASES.values():
            other["leases"] = [
                lease for lease in other["leases"]
                if not (lease["project_dir"] == project_dir and lease["job_id"] == job_id)
            ]
        record["leases"].append({"project_dir": project_dir, "job_id": job_id})
    return True


def drop_lease(key: Any, project_dir: str, job_id: str) -> bool:
    """Drop ``key``'s own lease on ``job_id`` (a claim whose save did not land).

    Unlike `settle_lease`, it never touches another record's lease.
    """
    key = _key(key)
    project_dir, job_id = str(project_dir or ""), str(job_id or "")
    with _LOCK:
        record = _RELEASES.get(key)
        if record is None:
            return False
        kept = [lease for lease in record["leases"]
                if not (lease["project_dir"] == project_dir and lease["job_id"] == job_id)]
        dropped = len(kept) != len(record["leases"])
        record["leases"] = kept
    return dropped


def lease_holder(project_dir: str, job_id: str) -> str:
    """The key of the open run that leases this job, or ``""`` when none does."""
    project_dir, job_id = str(project_dir or ""), str(job_id or "")
    with _LOCK:
        for record_key, record in _RELEASES.items():
            if any(lease["project_dir"] == project_dir and lease["job_id"] == job_id
                   for lease in record["leases"]):
                return record_key
    return ""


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
        if (entry["state"] == "registered" and now - entry["registered_at"] > REGISTERED_TOKEN_TTL_SEC
                and entry.get("attempt_id") not in _ATTEMPTS):  # a job's lasts as long as its attempt
            del _TOKENS[token]


def _token_is_for_locked(entry: dict[str, Any], prompt_id: Any) -> bool:
    """Whether a token may act for this prompt. A job's belongs to its own attempt and
    only once the gate let that in: a copy of its graph under another prompt id gets
    neither the token nor the pin, and cannot end the run."""
    expected = entry.get("attempt_id")
    if not expected:
        return True
    attempt = _ATTEMPTS.get(expected)
    return attempt is not None and attempt["state"] == ATTEMPT_ADMITTED and _key(prompt_id) == expected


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
        if not _token_is_for_locked(entry, (_RELEASES.get(_key(key)) or {}).get("prompt_id")):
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


def token_for_prompt(token: Any, prompt_id: Any) -> bool:
    """Whether a registered token belongs to the run ComfyUI knows as ``prompt_id``."""
    with _LOCK:
        entry = _TOKENS.get(str(token or "").strip())
        return entry is not None and _token_is_for_locked(entry, prompt_id)


def forget_token(token: str) -> None:
    with _LOCK:
        _TOKENS.pop(str(token or "").strip(), None)


# --- Attempts: the sends of a Sonder App job --------------------------------------
#
# An HTTP answer cannot say whether a prompt reached ComfyUI's queue: it can get lost, or
# come after the run ended. So every try is recorded here before it is sent, and the
# queue's ``put`` hook asks the gate (`server/job_gate.py`) before anything is queued.
# Under ``_LOCK`` a try goes from ``registered`` to exactly one of:
#
# - ``admitted``: it goes into the queue. Its run is followed to its end.
# - ``withdrawn``: the line gave it up. A later ``put`` of it queues nothing.
# - ``refused``: it arrived, but not as it was sent or with nothing that saves a take.
#
# An admitted one whose ``put`` failed is ``not_queued``. The record stays until the line
# has dealt with it (`settle_attempt`), not until its token expires. Settled ids are
# remembered: a copy arriving still later is refused too.

ATTEMPT_REGISTERED, ATTEMPT_ADMITTED = "registered", "admitted"
ATTEMPT_WITHDRAWN, ATTEMPT_REFUSED, ATTEMPT_NOT_QUEUED = "withdrawn", "refused", "not_queued"
MAX_SETTLED_ATTEMPTS = 4096
_ATTEMPTS: dict[str, dict[str, Any]] = {}
_SETTLED_ATTEMPTS: "collections.OrderedDict[str, None]" = collections.OrderedDict()


def register_attempt(prompt_id: Any, token: str, editor_key: Any, project: str, kept: dict[str, Any]) -> None:
    """Record a try before it is sent. ``token`` is registered already and belongs to
    this try from now on. ``project`` is the Editor's project input, ``kept`` the kept
    pin its read takes (`project_run_pins.keep`'s answer)."""
    prompt_id, token = _key(prompt_id), str(token or "").strip()
    with _LOCK:
        if not prompt_id or prompt_id in _ATTEMPTS or prompt_id in _SETTLED_ATTEMPTS:
            raise ValueError("an attempt needs a prompt id of its own")
        entry = _TOKENS.get(token)
        if entry is None or entry.get("attempt_id"):
            raise ValueError("an attempt needs a registered token of its own")
        entry["attempt_id"] = prompt_id
        _ATTEMPTS[prompt_id] = {
            "prompt_id": prompt_id, "token": token, "editor_key": _key(editor_key), "project": str(project),
            "kept": {key: kept[key] for key in ("name", "size", "mtime_ns")},
            "state": ATTEMPT_REGISTERED, "reason": "",
        }


def attempt_of(prompt_id: Any) -> dict[str, Any] | None:
    """A copy of the record, or None for a prompt that is no job's (or a settled one)."""
    with _LOCK:
        record = _ATTEMPTS.get(_key(prompt_id))
        return dict(record) if record is not None else None


def attempt_settled(prompt_id: Any) -> bool:
    with _LOCK:
        return _key(prompt_id) in _SETTLED_ATTEMPTS


def decide_attempt(prompt_id: Any, state: str, reason: str = "") -> str:
    """Take a ``registered`` try to ``state``, or leave a decided one as it is. Returns
    the state it has now, "" for no record: the caller that asked for the state it gets
    back may not be the one that set it, so only `admit_attempt` tells the two apart."""
    with _LOCK:
        record = _ATTEMPTS.get(_key(prompt_id))
        if record is None:
            return ""
        if record["state"] == ATTEMPT_REGISTERED:
            record["state"], record["reason"] = state, str(reason)
        return record["state"]


def admit_attempt(prompt_id: Any) -> bool:
    """Let a ``registered`` try into the queue: True once, for one caller."""
    with _LOCK:
        record = _ATTEMPTS.get(_key(prompt_id))
        if record is None or record["state"] != ATTEMPT_REGISTERED:
            return False
        record["state"] = ATTEMPT_ADMITTED
        return True


def withdraw_attempt(prompt_id: Any) -> str:
    """Give a try up. ``withdrawn``, and it never gets into the queue; or the state it had
    already: ``admitted`` means it did, and its run must be followed."""
    return decide_attempt(prompt_id, ATTEMPT_WITHDRAWN)


def attempt_not_queued(prompt_id: Any) -> None:
    """The queue refused an admitted try: it never got in."""
    with _LOCK:
        record = _ATTEMPTS.get(_key(prompt_id))
        if record is not None and record["state"] == ATTEMPT_ADMITTED:
            record["state"] = ATTEMPT_NOT_QUEUED


def settle_attempt(prompt_id: Any) -> None:
    """The line has dealt with this try: its run ended, or it never got in. An undecided
    one is given up by this. Its token goes too; no run's end would end that of a try
    that never ran."""
    prompt_id = _key(prompt_id)
    with _LOCK:
        record = _ATTEMPTS.pop(prompt_id, None)
        if record is None:
            return
        _TOKENS.pop(record["token"], None)
        _SETTLED_ATTEMPTS[prompt_id] = None
        while len(_SETTLED_ATTEMPTS) > MAX_SETTLED_ATTEMPTS:
            _SETTLED_ATTEMPTS.popitem(last=False)


def attempt_reads(prompt_id: Callable[[], Any], editor_key: Any) -> bool:
    """Whether this Editor is a job's, which never reads the live project. ``prompt_id``
    is asked only while there is an attempt at all."""
    with _LOCK:
        if not _ATTEMPTS:
            return False
    record = attempt_of(prompt_id())
    return record is not None and record["editor_key"] == _key(editor_key)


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


def register_receipt(receipt: str, owner: tuple, editors=(), purpose: str = "run",
                     pressed: Any = None) -> tuple[str, str]:
    """Register a canvas run's receipt. Returns ``(code, prompt_id)``.

    ``pressed``: ``(page id, journal baseline)`` of the page the run was pressed on, when
    another page posts it (a mounted tab's View pane Run, Part 2.5).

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
            "registered_at": now, "pressed": pressed,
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
            if not _token_is_for_locked(entry, prompt_id):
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
# The overlap notice's baseline of a Generate whose submission does not exist yet (Part
# 2.5): submission id -> the commit journal's `Baseline` at its click. Bounded.
_CUTOFF_CLICKED: "collections.OrderedDict[str, Any]" = collections.OrderedDict()
CUTOFF_MAX_CLICKED = 256
# Run pins (Phase 2, Part 2.3). Set on every cutoff change and bind: the pin worker
# (`run_cutoff`, its own thread) wakes and asks `cutoff_pin_work` what to do. Pins a
# released submission held, ``(project directory, owner)``, for the worker to let go:
# a release blocks on file I/O, so it never runs under ``_LOCK``.
_PIN_SIGNAL = threading.Event()
_PIN_RELEASES: list[tuple[str, str]] = []
# Submissions with a project still to resolve or a directory not yet pinned or failed.
_PIN_OPEN: set[str] = set()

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
# In place of a prompt id: the binding of a Generate whose jobs still wait for their
# timeline (`run_cutoff.keep_for_job`). No queue event ends it.
JOB_BINDING_PREFIX = "job:"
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
# What a page says it is (``cutoff_hello.surface``, Part 2.5).
SURFACES = frozenset({"canvas", "tab", "app"})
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
        "seen_at": now, "gone_at": 0.0, "conn": 0, "surface": "",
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
        _tab_page_gone_locked(page, now)
    return gone


def _new_fact() -> dict[str, Any]:
    return {
        "kind": "", "commits": {}, "last": 0, "writes": 0, "max_ordinal": 0, "active": 0, "attempts": 0,
        "ended": {}, "last_end": None, "page_state": "", "reported": False, "subs": set(),
        "touched": time.time(), "pushed": "", "evicted": False,
        # The gesture kind a mounted tab reports with the item (Phase 1b.2), so a
        # lost-edits record can name what a crashed tab never saved.
        "label": "",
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
    A fact a submission references is never dropped, nor one a bound tab page reported
    and has not ended (Phase 1b.2: its item may stay open behind a slow save longer
    than that, and the next canvas Run, or a lost-edits record, needs it)."""
    facts = page["facts"]
    over = len(facts) - CUTOFF_MAX_FACTS_PER_PAGE
    tab_page = page["page_id"] in _TAB_PAGE_INDEX
    for edit_id, fact in list(facts.items()):
        if fact["subs"] or fact["active"]:
            continue
        if tab_page and fact["reported"] and fact["page_state"] in (ITEM_OPEN, ITEM_SENT):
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
    _PIN_SIGNAL.set()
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


def cutoff_hello(page_id: Any, resume: Any = "", open_sent=(), surface: Any = "") -> dict[str, Any]:
    """A page opened (or reopened) its channel.

    Same page id and its resume secret: the page resumes, and the outcomes of the
    open, sent items it names are restated. A page id held under another secret
    starts a new page identity (``page_id`` in the answer). Returns
    ``{page_id, resume, ids, incarnation, outcomes, seq, resumed, conn}``; ``conn``
    names this connection for `cutoff_channel_closed`. ``surface`` (``canvas``, ``tab``,
    ``app``) is for the overlap notice's words only.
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
        if isinstance(surface, str) and surface in SURFACES:
            page["surface"] = surface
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
                  "conn": page["conn"],
                  # Asks this page has not answered (Phase 1b.2), restated as outcomes are;
                  # the channel sends them after `cutoff_ready`.
                  "asks": _open_asks_locked(page_id) if resumed else [],
                  # Its runs' bound projects and pins (Part 2.3), restated the same way.
                  "pins": _pin_restate_locked(page_id) if resumed else [],
                  # The live submissions it belongs to (Part 2.4): the page lets go of
                  # holds on any other it heard of before.
                  "live": _live_submissions_locked(page_id) if resumed else []}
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
        # Mounted tabs the server invited into this run (Phase 1b.2): page id (or a
        # host wait's key) -> invite. Their lists are joined to the origin's.
        "invites": {},
        # Lost-edits records of tabs that died with unsaved edits, read once.
        "lost": [],
        # Every child ordinal a put admitted, kept until the submission is released:
        # a repeat of a child that already finished is a duplicate (Part 2.3).
        "admitted": set(),
        # Run pins (Part 2.3). ``projects``: each bound Editor's project input ->
        # its canonical directory, None until the pin worker resolved it, "" when it
        # does not resolve (that Editor's read asks for its pin itself).
        # ``pin_dirs``: canonical directory -> the directory to pin. ``pins``,
        # ``pin_failed`` (a `PinError` code) and ``pin_taking`` (a take in flight)
        # are keyed by canonical directory. ``told_bound``: directories named in a
        # ``cutoff_bound`` already; ``bound_said``: a ``cutoff_bound`` was sent, even
        # one naming nothing (Part 2.4: the pages hold their later edits until then).
        "projects": {}, "pin_dirs": {}, "pins": {}, "pin_failed": {}, "pin_taking": set(),
        "told_bound": set(), "bound_said": False,
        # A job's run (`register_attempt`): the kept pin to take in place of a new one.
        # Such a submission has that one Editor only.
        "kept": None,
        # The overlap notice (Part 2.5): the commit journal's position when this run
        # first reached the server (its Generate, its list or its put), and the kinds
        # told so far. ``pressed``: the page to tell and its own baseline, when the run
        # was pressed on another page than the one that posted it (`bind_cutoff`).
        "baseline": _CUTOFF_CLICKED.pop(sub_id, None) or project_commit_journal.baseline(),
        "overlap": [], "pressed": None,
    }
    _CUTOFF_SUBMISSIONS[sub_id] = sub
    return sub


def _malformed_items(items: Any) -> bool:
    """Whether an item list cannot be taken whole: not a list, past the per-submission
    bound, or holding an entry that is not an item with a UUID id."""
    if not isinstance(items, list) or len(items) > CUTOFF_MAX_ITEMS_PER_SUBMISSION:
        return True
    return any(not isinstance(raw, dict) or not _uuid(raw.get("id")) for raw in items)


def cutoff_items(page_id: Any, sub_id: Any, items: Any, *, kind: str = "canvas",
                 baseline: Any = None) -> str:
    """The page's item list for a cutoff it sealed. Items are resolved already:
    ``[{"id", "kind", "label", "project_dir", "project", "state"}]``.

    Accepted only from the page the id was issued to, for that submission. Returns
    ``"ok"`` or why not (``not_issued``, ``other_page``, ``duplicate_list``), or
    ``malformed`` for a list that cannot be taken whole (`_malformed_items`), which
    settles the submission failed. ``baseline``: the commit journal's as the message
    arrived (default: now), for the overlap notice (Part 2.5).
    """
    page_id = _uuid(page_id)
    sub_id = sub_id if is_cutoff_id(sub_id) else ""
    now = time.time()
    baseline = baseline or project_commit_journal.baseline()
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
            sub["baseline"] = min(sub["baseline"], baseline)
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


def cutoff_item_state(page_id: Any, item_id: Any, state: Any, writes: Any = None, label: Any = None) -> bool:
    """A page-side state change for an item, listed or not (a listed item's later state,
    or a lost reply the page wants the outcome of). The item becomes *reported*: its
    terminal outcome is pushed. ``writes`` is a unit's write count at ``sent_ended``.
    ``label`` is the gesture kind a mounted tab sends with each item it opens (1b.2)."""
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
            if label is not None and not fact["label"]:
                fact["label"] = _clean_label(label)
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

def cutoff_clicked(sub_id: Any) -> None:
    """A Generate arrived: what is saved from now until its pin is later than its click
    (Part 2.5). It may reach its first put much later (another Generate's turn, the
    proxy starting), so its baseline is taken here."""
    if not is_cutoff_id(sub_id):
        return
    with _LOCK:
        if sub_id not in _CUTOFF_ISSUED or sub_id in _CUTOFF_CLICKED:
            return
        _CUTOFF_CLICKED[sub_id] = project_commit_journal.baseline()
        while len(_CUTOFF_CLICKED) > CUTOFF_MAX_CLICKED:
            _CUTOFF_CLICKED.popitem(last=False)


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


def waiting_kinds(labels: Any) -> dict[str, int]:
    """How many waiting edits each label holds, ``{label: n}``; an unlabeled edit counts
    as ``edit`` (validation fixes Phase 2.2). `run_cutoff.waiting_text` words it."""
    counts: dict[str, int] = {}
    for label in labels or ():
        key = str(label or "") or "edit"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def cutoff_session_state(sub_id: Any) -> dict[str, Any]:
    """What a Sonder App Generate waits for before it builds: ``{"state", ...}``.

    ``ready`` once every session item of the submission committed (the node read's own
    rule: only committed lets it go on); ``fail`` at once for a session item refused or
    unknown, or a submission that is not live (a page id the server never issued, one
    expired, released, abandoned or capped, a damaged list, a page gone before its
    list), with ``code``, ``label`` and a Generate ``message``; else ``wait`` with
    ``left`` (None until the list arrives) and ``kinds`` (``{label: n}``). A list with no session item is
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
                return {"state": SESSION_WAIT, "left": None, "kinds": {}}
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
            return {"state": SESSION_WAIT, "left": None, "kinds": {}}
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
            return {"state": SESSION_WAIT, "left": len(waiting), "kinds": waiting_kinds(waiting)}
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
    # Invited tabs (Phase 1b.2): settled only once each listed and its items are
    # terminal, or it failed (gone before its list, no answer: decided by the read).
    for invite in sub["invites"].values():
        if invite["failed"] is not None:
            label, outcome, code = invite["failed"]
            failures.append((invite["project_dir"], invite["project"], label, outcome, code))
            continue
        if not invite["listed"]:
            return
        invite_page = _CUTOFF_PAGES.get(invite["page_id"])
        for item_id, (item_dir, item_project) in invite["items"].items():
            outcome, code = _outcome_locked(invite_page, item_id, now)
            if outcome == OUTCOME_WAIT:
                return
            if outcome != OUTCOME_COMMITTED:
                failures.append((item_dir, item_project, invite["labels"].get(item_id, ""), outcome, code))
    sub["settled"] = failures
    sub["session_failures"] = session_failures
    _drop_item_refs_locked(sub)


def _drop_item_refs_locked(sub: dict[str, Any]) -> None:
    page = _CUTOFF_PAGES.get(sub["page_id"])
    if page is not None:
        for item_id in sub["item_kinds"]:
            fact = page["facts"].get(item_id)
            if fact is not None:
                fact["subs"].discard(sub["id"])
    for invite in sub["invites"].values():
        invite_page = _CUTOFF_PAGES.get(invite["page_id"]) if invite["page_id"] else None
        if invite_page is None:
            continue
        for item_id in invite["items"]:
            fact = invite_page["facts"].get(item_id)
            if fact is not None:
                fact["subs"].discard(sub["id"])


def _release_id_locked(sub_id: str, page_id: str) -> None:
    _CUTOFF_ISSUED.pop(sub_id, None)
    _CUTOFF_CLICKED.pop(sub_id, None)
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


def _cancel_asks_locked(sub: dict[str, Any]) -> None:
    """The run left before its invited tabs answered: their asks are withdrawn (an
    answer already on its way is refused ``not_invited``)."""
    events = [{"type": "join_cancel", "page_id": invite["page_id"], "submission": sub["id"]}
              for invite in sub["invites"].values()
              if invite["page_id"] and not invite["listed"] and invite["failed"] is None]
    _emit(events)  # the listeners only hand events to their sockets' loops


def _queue_pin_releases_locked(sub: dict[str, Any]) -> None:
    """A submission ended: its pins go to the pin worker to let go (Part 2.3). A take
    still in flight is let go by the worker when it finds the submission gone."""
    for directory in sub["pins"]:
        _PIN_RELEASES.append((sub["pin_dirs"].get(directory) or directory, sub["id"]))
    sub["pins"].clear()
    _PIN_OPEN.discard(sub["id"])
    _PIN_SIGNAL.set()


def _ended_events_locked(sub: dict[str, Any]) -> None:
    """A submission ended (released or abandoned): its pages let go of the edits they
    held for it (Part 2.4). Sent once; an ended submission is gone from the store."""
    _emit([{"type": "ended", "page_id": page_id, "submission": sub["id"]}
           for page_id in _pin_pages_locked(sub)])


def _release_submission_locked(sub: dict[str, Any]) -> None:
    _cancel_asks_locked(sub)
    _ended_events_locked(sub)
    _drop_item_refs_locked(sub)
    _CUTOFF_SUBMISSIONS.pop(sub["id"], None)
    _queue_pin_releases_locked(sub)
    if sub["page_id"]:
        _release_id_locked(sub["id"], sub["page_id"])


def _abandon_submission_locked(sub: dict[str, Any]) -> None:
    _cancel_asks_locked(sub)
    _ended_events_locked(sub)
    _drop_item_refs_locked(sub)
    _CUTOFF_SUBMISSIONS.pop(sub["id"], None)
    _queue_pin_releases_locked(sub)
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
    _expire_lost_locked(now)
    for page_id, page in list(_CUTOFF_PAGES.items()):
        if page_id in _TAB_PAGE_INDEX:
            _page_gone_locked(page, now)  # a bound tab page: decide it, so its binding follows
        _trim_facts_locked(page, now)
        if (page["channel"] != CHANNEL_OPEN and not page["submissions"]
                and (page["channel"] == CHANNEL_NONE or _page_gone_locked(page, now))
                and now - page["seen_at"] > CUTOFF_GONE_PAGE_RETENTION_SEC):
            _drop_page_locked(page_id)


# -- mounted tabs (Run cutoff Phase 1b.2) ---------------------------------------------
#
# A mounted tab makes edits; its canvas page makes the Run. The server decides which
# tabs a run waits for (refinement 1): at ``put``, every Editor whose stamp names a
# host (``h``) with a bound tab page, or an active tab owner not bound yet, invites
# those pages into the run's submission. Each invited page is asked over its channel
# (``cutoff_join_ask``) and answers with its own list (``cutoff_join``); the read waits
# for that list and its items as it does for the origin's. Which pages a host has is a
# snapshot `session_registry` keeps here (``put`` cannot take the registry's asyncio
# lock). An ask not answered in 30 s fails the read, naming the tab (refinement 4); a
# page gone before it listed fails it too. A bound page that goes away with unsaved
# edits leaves a lost-edits record on its host, which the next read of that project
# tells once (audit M9).

CODE_TAB_GONE_BEFORE_LIST = "tab_gone_before_list"
CODE_TAB_NO_ANSWER = "tab_no_answer"
CODE_LOST_EDITS = "lost_edits"
# How long an invited tab may take to list its edits, from the ask (or from the
# invitation, for an owner whose page has not bound yet). Not a progress estimate:
# it ends a wait on a page that cannot be shown to be working (refinement 4).
CUTOFF_TAB_ASK_TIMEOUT_SEC = 30.0
CUTOFF_MAX_INVITES_PER_SUBMISSION = 32
# A lost-edits record ends when a read tells it, or after this long (the registry's
# orphan lifetime: by then its owner is gone too).
CUTOFF_LOST_RETENTION_SEC = 30 * 60
CUTOFF_MAX_LOST_PER_HOST = 8

# host id -> project key -> {"pages": {page_id: {"draining", "project_dir"}},
# "owner_unbound", "label", "project_dir"}. Written only by `session_registry`.
_TAB_HOSTS: dict[str, dict[str, dict[str, Any]]] = {}
# page id -> (host id, project key), for the pages above.
_TAB_PAGE_INDEX: dict[str, tuple[str, str]] = {}
# host id -> lost-edits records.
_CUTOFF_LOST: dict[str, list[dict[str, Any]]] = {}
# Told when a page is decided gone; each only schedules work on its own loop.
_PAGE_GONE_LISTENERS: list[Callable[[str], None]] = []


def add_page_gone_listener(listener: Callable[[str], None]) -> Callable[[], None]:
    """Call ``listener(page_id)`` (under the lock, from any thread) when a page is gone.
    It must not block or take a lock. Returns a remover."""
    with _LOCK:
        _PAGE_GONE_LISTENERS.append(listener)

    def remove() -> None:
        with _LOCK:
            if listener in _PAGE_GONE_LISTENERS:
                _PAGE_GONE_LISTENERS.remove(listener)

    return remove


def cutoff_page_alive(page_id: Any) -> bool:
    """Whether a page's channel is known and not gone (a bind checks this)."""
    with _LOCK:
        page = _CUTOFF_PAGES.get(_uuid(page_id))
        return page is not None and page["channel"] != CHANNEL_NONE and not _page_gone_locked(page, time.time())


def _clean_tab_entry(entry: dict[str, Any]) -> dict[str, Any]:
    pages = {}
    for page_id, info in dict(entry.get("pages") or {}).items():
        page_id = _uuid(page_id)
        if page_id:
            info = info if isinstance(info, dict) else {}
            pages[page_id] = {"draining": bool(info.get("draining")),
                              "project_dir": str(info.get("project_dir") or "")}
    return {"pages": pages, "owner_unbound": bool(entry.get("owner_unbound")),
            "label": _clean_label(entry.get("label")), "project_dir": str(entry.get("project_dir") or "")}


def cutoff_set_tab_host(project_key: Any, host_id: Any, entry: dict[str, Any] | None) -> None:
    """The registry's view of one host key: its bound tab pages (live or draining) and
    whether an active tab owner has bound none yet; None when it has neither."""
    project_key, host_id = str(project_key or "")[:256], str(host_id or "")[:256]
    if not host_id:
        return
    now = time.time()
    with _LOCK:
        hosts = _TAB_HOSTS.setdefault(host_id, {})
        for page_id in (hosts.get(project_key) or {}).get("pages", {}):
            if _TAB_PAGE_INDEX.get(page_id) == (host_id, project_key):
                _TAB_PAGE_INDEX.pop(page_id, None)
        clean = _clean_tab_entry(entry) if entry else None
        if clean and (clean["pages"] or clean["owner_unbound"]):
            hosts[project_key] = clean
            for page_id in clean["pages"]:
                _TAB_PAGE_INDEX[page_id] = (host_id, project_key)
        else:
            hosts.pop(project_key, None)
        if not hosts:
            _TAB_HOSTS.pop(host_id, None)
        events = _invite_bound_waits_locked(host_id, project_key, now)
        _end_stranded_waits_locked(host_id, project_key, now)
        _notify_changed_locked()
    _emit(events)


def cutoff_move_tab_host(old_host_id: Any, new_host_id: Any) -> None:
    """A re-home moved a tab owner: its lost-edits records follow it, and so does any
    run waiting for its page to bind. Called before the registry syncs either key."""
    old_host_id, new_host_id = str(old_host_id or "")[:256], str(new_host_id or "")[:256]
    if not old_host_id or not new_host_id or old_host_id == new_host_id:
        return
    with _LOCK:
        moved = _CUTOFF_LOST.pop(old_host_id, [])
        if moved:
            records = _CUTOFF_LOST.setdefault(new_host_id, [])
            records.extend(moved)
            del records[:-CUTOFF_MAX_LOST_PER_HOST]
            for record in records:
                record["host_id"] = new_host_id
        prefix = f"host:{old_host_id}\x00"
        for sub in _CUTOFF_SUBMISSIONS.values():
            for wait_key in [key for key in sub["invites"] if key.startswith(prefix)]:
                invite = sub["invites"].pop(wait_key)
                invite["host_id"] = new_host_id
                sub["invites"].setdefault(_host_wait_key(new_host_id, invite["project"]), invite)


def _end_stranded_waits_locked(host_id: str, project_key: str, now: float) -> None:
    """A run waiting for a host's page to bind stops waiting when the host no longer
    has an active tab owner that could bind (released, or ended before its page
    bound): no tab of it can have edits, so it counts as an empty list."""
    entry = _TAB_HOSTS.get(host_id, {}).get(project_key)
    if entry is not None and (entry["owner_unbound"]
                              or any(not info["draining"] for info in entry["pages"].values())):
        return
    wait_key = _host_wait_key(host_id, project_key)
    for sub in list(_CUTOFF_SUBMISSIONS.values()):
        invite = sub["invites"].get(wait_key)
        if sub["settled"] is not None or invite is None or invite["listed"] or invite["failed"] is not None:
            continue
        invite["listed"] = True
        _settle_check_locked(sub, now)


def _ask_event(sub: dict[str, Any], invite: dict[str, Any]) -> dict[str, Any]:
    return {"type": "join_ask", "page_id": invite["page_id"], "submission": sub["id"],
            "host_id": invite["host_id"], "project_id": invite["project"]}


def _new_invite(page_id: str, host_id: str, project_key: str, entry: dict[str, Any], now: float) -> dict[str, Any]:
    info = (entry["pages"].get(page_id) or {}) if page_id else {}
    return {"page_id": page_id, "host_id": host_id, "project": project_key,
            "project_dir": info.get("project_dir") or entry.get("project_dir") or "",
            "label": entry.get("label", ""), "invited_at": now, "asked_at": now if page_id else 0.0,
            "listed": False, "items": {}, "labels": {}, "failed": None}


def _host_wait_key(host_id: str, project_key: str) -> str:
    return f"host:{host_id}\x00{project_key}"


def _mark_late_locked(sub: dict[str, Any], invite: dict[str, Any]) -> None:
    """An invite added to a submission that already settled (its own items all saved
    before the put, or before a mounted tab's request was claimed): the settled
    record cannot hold it, so the read checks it itself (Phase 1b.3)."""
    if sub["settled"] is not None:
        invite["late"] = True


def _invite_tabs_locked(sub: dict[str, Any], host_id: str, editor_project: str, now: float,
                        events: list[dict[str, Any]]) -> bool:
    """Invite a host's tab pages into ``sub`` (refinement 1); attach its lost-edits
    records for the Editor's project. Returns whether anything was added."""
    added = False
    for project_key, entry in list(_TAB_HOSTS.get(host_id, {}).items()):
        for page_id in entry["pages"]:
            if page_id in sub["invites"] or page_id == sub["page_id"]:
                continue
            page = _CUTOFF_PAGES.get(page_id)
            if page is None or _page_gone_locked(page, now):
                continue  # gone: its unsaved edits, if any, are a lost-edits record
            if len(sub["invites"]) >= CUTOFF_MAX_INVITES_PER_SUBMISSION:
                logger.warning("Run cutoff: too many editor tabs invited into one run; the rest are not waited for")
                break
            invite = sub["invites"][page_id] = _new_invite(page_id, host_id, project_key, entry, now)
            _mark_late_locked(sub, invite)
            events.append(_ask_event(sub, invite))
            added = True
        wait_key = _host_wait_key(host_id, project_key)
        if entry["owner_unbound"] and wait_key not in sub["invites"]:
            # An active tab owner whose page has not bound yet: wait for its bind,
            # then ask it. Never "nothing pending" while a tab is mounted (H1).
            sub["invites"][wait_key] = _new_invite("", host_id, project_key, entry, now)
            _mark_late_locked(sub, sub["invites"][wait_key])
            added = True
    for record in _CUTOFF_LOST.get(host_id, ()):
        if record["done"] or record in sub["lost"]:
            continue  # its project is matched at the read, by directory
        sub["lost"].append(record)
        added = True
    return added


def _invite_bound_waits_locked(host_id: str, project_key: str, now: float) -> list[dict[str, Any]]:
    """A host's page bound: every unsettled submission waiting for that host's bind
    invites the new page and asks it; its clock starts now."""
    events: list[dict[str, Any]] = []
    entry = _TAB_HOSTS.get(host_id, {}).get(project_key)
    wait_key = _host_wait_key(host_id, project_key)
    for sub in _CUTOFF_SUBMISSIONS.values():
        if sub["settled"] is not None or wait_key not in sub["invites"]:
            continue
        if sub["invites"][wait_key]["failed"] is not None or entry is None:
            continue
        fresh = [page_id for page_id, info in entry["pages"].items()
                 if not info["draining"] and page_id not in sub["invites"]]
        if not fresh:
            continue
        del sub["invites"][wait_key]
        for page_id in fresh:
            invite = sub["invites"][page_id] = _new_invite(page_id, host_id, project_key, entry, now)
            events.append(_ask_event(sub, invite))
            # Invited after the run said what it binds and pins: the page hears it
            # after its ask, or it holds its later edits for the 60 s limit
            # (Part 2.4, audit finding 3).
            events.extend(_sub_restate_locked(sub, page_id))
    return events


def cutoff_join(page_id: Any, sub_id: Any, items: Any, *, baseline: Any = None) -> str:
    """An invited page's list for a run (``cutoff_join``): accepted once, only from a
    page the server invited into that submission; anything else is ``not_invited``
    (a stale answer after a takeover, a page that was never asked). A list that cannot
    be taken whole fails that tab's part of the run (``malformed``). ``baseline``: the
    commit journal's as the answer arrived; what that page saved before it is not later
    than the run (Part 2.5)."""
    page_id = _uuid(page_id)
    sub_id = sub_id if is_cutoff_id(sub_id) else ""
    now = time.time()
    baseline = baseline or project_commit_journal.baseline()
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(sub_id) if sub_id else None
        invite = sub["invites"].get(page_id) if sub is not None and page_id else None
        page = _CUTOFF_PAGES.get(page_id) if page_id else None
        if invite is None or invite["listed"] or invite["failed"] is not None or page is None:
            return "not_invited"
        if _malformed_items(items):
            invite["listed"] = True
            invite["failed"] = (invite["label"], OUTCOME_UNKNOWN, "malformed_list")
            _settle_check_locked(sub, now)
            _notify_changed_locked()
            return "malformed"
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
            fact["subs"].add(sub["id"])
            if state == ITEM_SENT:
                page["sent_ids"].add(item_id)
            else:
                page["sent_ids"].discard(item_id)
            invite["labels"][item_id] = _clean_label(raw.get("label"))
            invite["items"][item_id] = (str(raw.get("project_dir") or ""), str(raw.get("project") or "")[:256])
            touched.append(item_id)
        invite["listed"] = True
        invite["baseline"] = baseline
        events = _changed_locked(page, touched, now)
        _settle_check_locked(sub, now)
        _notify_changed_locked()
    _emit(events)
    return "ok"


def _open_asks_locked(page_id: str) -> list[dict[str, Any]]:
    """The asks a page has not answered: restated when it resumes. A claimer's
    invite (Phase 1b.3) was never asked: the canvas lists its edits when it posts
    the run, so a resumed channel must not list them earlier."""
    events = []
    for sub in _CUTOFF_SUBMISSIONS.values():
        invite = sub["invites"].get(page_id)
        if (sub["settled"] is None and invite is not None and not invite["listed"] and invite["failed"] is None
                and not invite.get("claimer")):
            events.append(_ask_event(sub, invite))
    return events


# -- a mounted tab's own run (Phase 1b.3) -----------------------------------------------
#
# The tab seals its edits under a submission issued to its page and posts a run
# request naming it. The server holds that submission while the request waits
# (`cutoff_hold`): a request has no deadline, and the unbound TTL must not release
# it. The canvas page that claims the request is invited into the submission as its
# *claimer*: it joins with its own edits when it posts the run and stamps every
# Editor with the tab's submission, so each Editor waits for both pages' edits.

CODE_CANVAS_GONE_BEFORE_LIST = "canvas_gone_before_list"
CODE_CANVAS_NO_ANSWER = "canvas_no_answer"


def cutoff_submission_page(sub_id: Any) -> str:
    """The page a cutoff id was issued to, while it is live (issued, or a submission
    not released); ``""`` otherwise."""
    if not is_cutoff_id(sub_id):
        return ""
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(sub_id)
        if sub is not None:
            return str(sub["page_id"] or "")
        return str(_CUTOFF_ISSUED.get(sub_id) or "")


def cutoff_invite_claimer(sub_id: Any, page_id: Any, host_id: Any, project_key: Any) -> str:
    """Invite the canvas page that claimed a tab's run request into the tab's
    submission: ``ok``, or ``not_issued`` (the id is not live), ``page_unknown``.
    Idempotent. Creates the submission when only its id was issued (the tab's list
    may arrive after the claim, as it may after a put)."""
    page_id = _uuid(page_id)
    sub_id = sub_id if is_cutoff_id(sub_id) else ""
    now = time.time()
    with _LOCK:
        page = _CUTOFF_PAGES.get(page_id) if page_id else None
        if page is None or _page_gone_locked(page, now):
            return "page_unknown"
        sub = _CUTOFF_SUBMISSIONS.get(sub_id) if sub_id else None
        if sub is None:
            owner = _CUTOFF_ISSUED.get(sub_id) if sub_id else None
            if owner is None:
                return "not_issued"
            sub = _new_submission_locked(sub_id, owner, "canvas", "sealed", now)
            sub["capped"] = _over_cap_locked(owner)
        if page_id == sub["page_id"] or page_id in sub["invites"]:
            return "ok"
        invite = _new_invite(page_id, str(host_id or "")[:256], str(project_key or "")[:256],
                             {"pages": {}, "project_dir": "", "label": "ComfyUI page"}, now)
        invite["claimer"] = True
        sub["invites"][page_id] = invite
        _mark_late_locked(sub, invite)
        _notify_changed_locked()
    return "ok"


def _invites_read_locked(sub: dict[str, Any], directory: str,
                         now: float) -> tuple[list[str], list[tuple[str, str, str]], str | None]:
    """``(waiting labels, failures, tab label or None)`` of a read's invited tabs.

    The tab label is set while a tab this read waits for has not listed its edits.
    A tab whose project resolved to another directory does not hold the read.
    """
    waiting: list[str] = []
    failures: list[tuple[str, str, str]] = []
    tab_waiting: str | None = None
    for invite in sub["invites"].values():
        if invite["failed"] is None and not invite["listed"]:
            if invite["project_dir"] and not _matches(directory, invite["project_dir"]):
                continue
            page = _CUTOFF_PAGES.get(invite["page_id"]) if invite["page_id"] else None
            claimer = bool(invite.get("claimer"))
            if invite["page_id"] and (page is None or _page_gone_locked(page, now)):
                invite["failed"] = (invite["label"], OUTCOME_UNKNOWN,
                                    CODE_CANVAS_GONE_BEFORE_LIST if claimer else CODE_TAB_GONE_BEFORE_LIST)
            elif now - (invite["asked_at"] or invite["invited_at"]) >= CUTOFF_TAB_ASK_TIMEOUT_SEC:
                invite["failed"] = (invite["label"], OUTCOME_UNKNOWN,
                                    CODE_CANVAS_NO_ANSWER if claimer else CODE_TAB_NO_ANSWER)
            else:
                tab_waiting = tab_waiting or invite["label"]
                continue
        if invite["failed"] is not None:
            if _matches(directory, invite["project_dir"]):
                failures.append(invite["failed"])
            continue
        page = _CUTOFF_PAGES.get(invite["page_id"])
        for item_id, (item_dir, _item_project) in invite["items"].items():
            if not _matches(directory, item_dir):
                continue
            outcome, code = _outcome_locked(page, item_id, now)
            if outcome == OUTCOME_COMMITTED:
                continue
            label = invite["labels"].get(item_id, "")
            if outcome == OUTCOME_WAIT:
                waiting.append(label)
            else:
                failures.append((label, outcome, code))
    return waiting, failures, tab_waiting


def _lost_read_locked(sub: dict[str, Any], directory: str, now: float,
                      base: dict[str, Any], *, consume: bool = True) -> dict[str, Any] | None:
    """The lost-edits records this read tells: a wait while one of their edits still
    has a request in flight, a failure (once) when any did not commit, None otherwise.
    A record a read decided is done: later runs read the live project."""
    waiting, lost = [], 0
    deciding = []
    for record in sub["lost"]:
        if record["done"] or not _matches(directory, record["project_dir"]):
            continue
        page = _CUTOFF_PAGES.get(record["page_id"])
        left = bad = 0
        for item_id in record["items"]:
            outcome, _code = _outcome_locked(page, item_id, now)
            if outcome == OUTCOME_WAIT:
                left += 1
                waiting.append(record["labels"].get(item_id, ""))
            elif outcome != OUTCOME_COMMITTED:
                bad += 1
        if not left:
            deciding.append(record)
            lost += bad
    if waiting:
        return {**base, "state": READ_WAIT, "left": len(waiting), "kinds": waiting_kinds(waiting)}
    if consume:
        for record in deciding:
            _end_lost_record_locked(record)
    if lost:
        failures = [(str(lost), OUTCOME_UNKNOWN, CODE_LOST_EDITS)]
        # `lost_only`: everything else is ready, and one read tells the record and
        # fails. The pin worker pins on it, since which run's read tells it does not
        # change what the pin holds (audit 2.3 #2).
        return {**base, "state": READ_FAIL, "verdict": OUTCOME_UNKNOWN, "message": _failure_message(failures),
                "lost_only": True}
    return None


def _end_lost_record_locked(record: dict[str, Any]) -> None:
    record["done"] = True
    page = _CUTOFF_PAGES.get(record["page_id"])
    if page is not None:
        for item_id in record["items"]:
            fact = page["facts"].get(item_id)
            if fact is not None:
                fact["subs"].discard(record["pin"])
    records = _CUTOFF_LOST.get(record["host_id"])
    if records and record in records:
        records.remove(record)
        if not records:
            _CUTOFF_LOST.pop(record["host_id"], None)


def _fact_saved(fact: dict[str, Any]) -> bool:
    if fact["page_state"] == ITEM_NOOP_ENDED:
        return True
    needed = _needed_ordinals(fact)
    return needed is not None and all(ordinal in fact["commits"] for ordinal in needed)


def _tab_page_gone_locked(page: dict[str, Any], now: float) -> None:
    """A page was just decided gone: tell the registry, and when it was a bound tab
    page with edits it never saw saved, leave a lost-edits record on its host (M9)."""
    page_id = page["page_id"]
    for listener in list(_PAGE_GONE_LISTENERS):
        try:
            listener(page_id)
        except Exception:
            logger.debug("A page-gone listener failed", exc_info=True)
    where = _TAB_PAGE_INDEX.get(page_id)
    if where is None:
        return
    host_id, project_key = where
    entry = _TAB_HOSTS.get(host_id, {}).get(project_key) or {}
    info = (entry.get("pages") or {}).get(page_id) or {}
    # What the tab reported open or sent and the server never saw saved, and what it
    # ended sent whose outcome it never learned (a request still in flight, or an
    # outcome not yet told to it). An item it ended refused or skipped, or ended sent
    # and was told, was told by its own editor.
    def unsaved(fact: dict[str, Any], item_id: str) -> bool:
        if not fact["reported"] or _fact_saved(fact):
            return False
        if fact["page_state"] in (ITEM_OPEN, ITEM_SENT):
            return True
        if fact["page_state"] != ITEM_SENT_ENDED:
            return False
        if fact["active"]:
            return True
        outcome, _code = _outcome_locked(page, item_id, now)
        return outcome != OUTCOME_COMMITTED and fact["pushed"] != outcome
    lost = [item_id for item_id, fact in page["facts"].items() if unsaved(fact, item_id)]
    lost = lost[:CUTOFF_MAX_ITEMS_PER_SUBMISSION]
    if not lost:
        return
    pin = f"lost:{page_id}"
    for item_id in lost:
        page["facts"][item_id]["subs"].add(pin)  # kept until the record is told
    record = {"page_id": page_id, "host_id": host_id, "project": project_key,
              "project_dir": info.get("project_dir") or entry.get("project_dir") or "",
              "items": lost,
              "labels": {item_id: page["facts"][item_id]["label"] for item_id in lost},
              "created_at": now, "done": False, "pin": pin}
    records = _CUTOFF_LOST.setdefault(host_id, [])
    records.append(record)
    while len(records) > CUTOFF_MAX_LOST_PER_HOST:
        _end_lost_record_locked(records[0])
        records = _CUTOFF_LOST.get(host_id, [])
    logger.info("Run cutoff: an editor tab closed with %d unsaved edit(s); the next run of its project says so",
                len(lost))


def _expire_lost_locked(now: float) -> None:
    for records in list(_CUTOFF_LOST.values()):
        for record in list(records):
            if now - record["created_at"] >= CUTOFF_LOST_RETENTION_SEC:
                _end_lost_record_locked(record)


def cutoff_sweep() -> None:
    """The registry's periodic sweep: decides gone pages (so their bindings and records
    follow) even when no run is put."""
    with _LOCK:
        _cutoff_sweep_locked(time.time(), force=True)


def cutoff_tab_state() -> dict[str, Any]:
    """Diagnostics and tests: the tab snapshot and the lost-edits records."""
    with _LOCK:
        return {
            "hosts": {host: {key: {**entry, "pages": dict(entry["pages"])} for key, entry in projects.items()}
                      for host, projects in _TAB_HOSTS.items()},
            "lost": {host: [{k: v for k, v in record.items() if k != "labels"} for record in records]
                     for host, records in _CUTOFF_LOST.items()},
        }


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


def _pool_id_unknown_locked(sub_id: str) -> bool:
    """A ``p: 0`` stamp's id this process cannot place: none, or not a live, issued or
    released id. Only a released id is a replay, which reads live (Part 2.3)."""
    return not sub_id or (sub_id not in _CUTOFF_SUBMISSIONS and sub_id not in _CUTOFF_ISSUED
                          and sub_id not in _CUTOFF_RELEASED)


def cutoff_stamp_host(node: Any) -> str:
    """The canvas host an Editor's stamp names (``h``, Phase 1b.2), or ``""``. It is the
    public host id (durable rule), used only to find the tabs the run waits for."""
    stamp = _stamp_of(node)
    host = stamp.get("h") if stamp is not None else None
    return host[:256] if isinstance(host, str) else ""


def _server_submission_locked(now: float) -> dict[str, Any]:
    """A submission the server makes for a run whose page had nothing pending but whose
    Editor's host has a tab (refinement 1). It has no origin page and no origin items."""
    _CUTOFF_ISSUED_COUNT[0] += 1
    sub_id = f"{CUTOFF_ID_PREFIX}.{CUTOFF_INCARNATION}.{_CUTOFF_ISSUED_COUNT[0]}.{secrets.token_hex(4)}"
    sub = _new_submission_locked(sub_id, "", "canvas", "bound", now)
    sub["items_known"] = True
    return sub


def _freshness_locked(sub_id: str, p: int, prompt_id: str, child: int | None, now: float) -> tuple[str, dict | None]:
    """The freshness verdict for a stamp at ``put``, and the submission it binds (or None)."""
    sub = _CUTOFF_SUBMISSIONS.get(sub_id) if sub_id else None
    if sub is not None:
        # A child a put already admitted is a repeat, even after it finished (Part
        # 2.3): the submission remembers every ordinal until it is released.
        repeat = child is not None and child in sub["admitted"]
        others = sub["prompt_ids"] - {prompt_id}
        if others:
            if sub["kind"] == "sdk" and child is not None and not repeat:
                return VERDICT_OK, sub
            return VERDICT_DUPLICATE, sub
        if repeat:
            return VERDICT_DUPLICATE, sub
        return VERDICT_OK, sub
    owner = _CUTOFF_ISSUED.get(sub_id) if sub_id else None
    if owner is not None:
        # A child index is a Sonder App submission's, whichever of its list and its
        # first put arrives first (audit M-5).
        kind = "sdk" if child is not None else "canvas"
        if _over_cap_locked(owner):
            sub = _new_submission_locked(sub_id, owner, kind, "bound", now)
            sub["capped"] = True
            return VERDICT_CAPPED, sub
        sub = _new_submission_locked(sub_id, owner, kind, "bound", now)
        if p == 0:
            # Nothing was pending (Part 2.3, refinement 1): no list will come. Like a
            # server-made submission, it has no items, and it is not settled early,
            # so a tab that binds late is still asked.
            sub["items_known"] = True
        return VERDICT_OK, sub
    if sub_id in _CUTOFF_RELEASED:
        return VERDICT_LEGACY, None
    if sub_id in _CUTOFF_TOMBSTONES:
        return VERDICT_ABANDONED, None
    match = _CUTOFF_ID_RE.fullmatch(sub_id or "")
    if match and match.group(1) == CUTOFF_INCARNATION and int(match.group(2)) <= _CUTOFF_ISSUED_COUNT[0]:
        return VERDICT_EXPIRED, None  # issued once, then released past its bound or never used
    if match and match.group(1) != CUTOFF_INCARNATION:
        return VERDICT_EXPIRED, None  # another process, or before a restart: evidence lost
    return VERDICT_NEVER_ISSUED, None


def _pressed_locked(prompt: dict[str, Any]) -> tuple[str, Any] | None:
    """``(page id, baseline)`` of the page this prompt's run was pressed on, from its
    registration (`register_receipt`), or None: the page that posts it."""
    for node in prompt.values():
        meta = node.get("_meta") if isinstance(node, dict) else None
        receipt = meta.get("sonder_receipt") if isinstance(meta, dict) else None
        entry = _RECEIPTS.get(receipt) if isinstance(receipt, str) else None
        if entry is not None and entry.get("pressed") and not entry["prompt_id"]:
            return entry["pressed"]
    return None


def bind_cutoff(prompt_id: Any, prompt: Any, client_id: str = "") -> int:
    """Bind every Editor's cutoff stamp in a queued prompt to its submission.

    Called from the queue's ``put`` hook with the receipts pass, before ComfyUI can
    start the prompt, and never skipped by that pass's early returns (H4). Creates one
    binding per stamped Editor with its freshness verdict; a binding over a cap is still
    created, as ``capped``, so the queue item fails visibly; a legacy stamp (a replay
    of a released id) binds as ``legacy``, which reads live. Since Part 2.3 every other
    stamp gets a submission, so its run gets a pin: ``{id, p: 0}`` one with no items,
    ``{p: 0}`` without an id one the server makes for the prompt. A prompt id already
    bound makes every binding of that prompt id ``duplicate``. Returns the number of
    bindings.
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
            stamps.append((str(editor_key), stamp, project if isinstance(project, str) else "",
                           cutoff_stamp_host(node)))
    if not stamps:
        return 0
    now = time.time()
    events: list[dict[str, Any]] = []
    with _LOCK:
        _cutoff_sweep_locked(now)
        already = any(key[0] == prompt_id for key in _CUTOFF_BINDINGS)
        job = _ATTEMPTS.get(prompt_id)
        job = job if job is not None and job["state"] == ATTEMPT_ADMITTED else None
        # One server-made submission per prompt, for its Editors whose page had
        # nothing pending and no pool id (Part 2.3: the run still gets its pin), or
        # a replay whose host has tabs (Phase 1b.2).
        made = None
        for editor_key, (sub_id, p, child), project, host in stamps:
            if already:
                verdict, sub = VERDICT_DUPLICATE, None
            elif job is not None and editor_key == job["editor_key"]:
                # A job's Editor reads the kept pin its record names, whatever its stamp
                # says. Its edits were waited for when it became a job.
                sub, host, child = _server_submission_locked(now), "", None
                sub["kept"] = dict(job["kept"])
                verdict, sub_id = VERDICT_OK, sub["id"]
            elif p == 0 and _pool_id_unknown_locked(sub_id):
                # No id, or one this process does not know (evicted, another
                # incarnation, never issued; audit 2.3 #1): nothing was pending, so
                # the run gets a server-made submission and its pin, never a live read.
                made = made if made is not None else _server_submission_locked(now)
                verdict, sub, sub_id = VERDICT_OK, made, made["id"]
            else:
                verdict, sub = _freshness_locked(sub_id, p, prompt_id, child, now)
            if host and not already and (host in _TAB_HOSTS or host in _CUTOFF_LOST):
                # The server decides which tabs this run waits for (refinement 1):
                # the host's bound pages and an owner not bound yet, even when this
                # page had nothing pending.
                if verdict == VERDICT_OK and sub is not None:
                    _invite_tabs_locked(sub, host, project, now, events)
                elif verdict == VERDICT_LEGACY:
                    target = made if made is not None else _server_submission_locked(now)
                    if _invite_tabs_locked(target, host, project, now, events) or target is made:
                        made = target
                        sub, sub_id, verdict = target, target["id"], VERDICT_OK
                    else:
                        _CUTOFF_SUBMISSIONS.pop(target["id"], None)  # nothing to wait for
            # A legacy stamp still binds, as `legacy`, which the gate reads live: a
            # replay of a released id must not fail as unrecorded (audit H-1). Since
            # Part 2.3 the gate looks up every stamp, `p = 0` too.
            if sub is not None and verdict == VERDICT_OK:
                if child is not None:
                    sub["admitted"].add(child)
                if project:
                    # The pin worker resolves it with the Editor's own resolver and
                    # pins it once the read would go ahead (Part 2.3).
                    sub["projects"].setdefault(project[:256], None)
                    _PIN_OPEN.add(sub["id"])
            if sub is not None and verdict in (VERDICT_OK, VERDICT_CAPPED):
                sub["prompt_ids"].add(prompt_id)
                sub["state"] = "bound"
                for invite in sub["invites"].values():
                    if invite.get("claimer") and not invite["listed"]:
                        # A claimer lists its edits as it posts (Phase 1b.3): its
                        # 30 s count from the put, not from a claim that may have
                        # waited for Controls with no limit.
                        invite["asked_at"] = now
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
        else:
            # A run with nothing for the worker to resolve (linked or empty project
            # inputs) tells its pages now that it pins nothing they hold for (Part 2.4).
            told: set[str] = set()
            pressed = _pressed_locked(prompt)
            for _editor, (sub_id, _p, _child), _project, _host in stamps:
                binding = _CUTOFF_BINDINGS.get((prompt_id, _editor)) or {}
                sub = _CUTOFF_SUBMISSIONS.get(binding.get("submission") or "")
                if sub is None or sub["id"] in told or binding.get("verdict") != VERDICT_OK:
                    continue
                told.add(sub["id"])
                if pressed is not None and sub["pressed"] is None and pressed[0] != sub["page_id"]:
                    sub["pressed"] = pressed
                events.extend(_bound_if_resolved_locked(sub))
        _notify_changed_locked()
        count = sum(1 for key in _CUTOFF_BINDINGS if key[0] == prompt_id)
    _emit(events)
    return count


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
                if not binding["prompt_id"].startswith(JOB_BINDING_PREFIX)  # no prompt: `run_cutoff` ends it
                and binding["prompt_id"] not in present and binding["bound_at"] < cutoff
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
    """What one Editor's read waits for: ``{"state", "left", "kinds", "message", ...}``;
    ``kinds`` counts the waiting edits per label (`waiting_kinds`).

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
        return _submission_read_locked(sub, directory, now, base, consume=True)


def _submission_read_locked(sub: dict[str, Any], directory: str, now: float, base: dict[str, Any],
                            *, consume: bool) -> dict[str, Any]:
    """Whether a read of ``directory`` under ``sub`` may go ahead: the read's own
    calculation, which the pin worker also uses (Part 2.3), so the two cannot
    disagree. ``consume=False`` decides a lost-edits record without ending it."""
    if sub["capped"]:
        return {**base, "state": READ_FAIL, "verdict": VERDICT_CAPPED, "message": _verdict_message(VERDICT_CAPPED)}
    if sub["settled"] is not None:
        failures = [(label, outcome, code) for item_dir, item_project, label, outcome, code in sub["settled"]
                    if item_dir == "*" or _matches(directory, item_dir)]
        # Invites added after it settled: their lists and items (Phase 1b.3).
        late = {key: invite for key, invite in sub["invites"].items() if invite.get("late")}
        late_waiting, late_failures, tab_waiting = (_invites_read_locked({"invites": late}, directory, now)
                                                    if late else ([], [], None))
        failures.extend(late_failures)
        if failures:
            return {**base, "state": READ_FAIL, "verdict": failures[0][1], "message": _failure_message(failures)}
        if tab_waiting is not None:
            return {**base, "state": READ_WAIT, "left": None, "kinds": {}, "tab": tab_waiting}
        if late_waiting:
            return {**base, "state": READ_WAIT, "left": len(late_waiting),
                    "kinds": waiting_kinds(late_waiting)}
        return _lost_read_locked(sub, directory, now, base, consume=consume) or {**base, "state": READ_READY}
    page = _CUTOFF_PAGES.get(sub["page_id"])
    if not sub["items_known"]:
        if page is None or _page_gone_locked(page, now):
            return {**base, "state": READ_FAIL, "verdict": OUTCOME_UNKNOWN,
                    "message": _failure_message([("", OUTCOME_UNKNOWN, "page_gone_before_list")])}
        return {**base, "state": READ_WAIT, "left": None, "kinds": {}}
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
    # The tabs the server invited (Phase 1b.2): their lists and items.
    invite_waiting, invite_failures, tab_waiting = _invites_read_locked(sub, directory, now)
    failures.extend(invite_failures)
    if failures:
        return {**base, "state": READ_FAIL, "verdict": failures[0][1], "message": _failure_message(failures)}
    if tab_waiting is not None:
        # A tab has not listed yet: how many edits it holds is not known.
        return {**base, "state": READ_WAIT, "left": None, "kinds": waiting_kinds(waiting),
                "tab": tab_waiting}
    waiting.extend(invite_waiting)
    if waiting:
        return {**base, "state": READ_WAIT, "left": len(waiting), "kinds": waiting_kinds(waiting)}
    return _lost_read_locked(sub, directory, now, base, consume=consume) or {**base, "state": READ_READY}


def wait_for_cutoff_change(timeout: float) -> None:
    """Block the calling (prompt-worker) thread until a cutoff change or the timeout."""
    with _LOCK:
        _CUTOFF_CHANGED.wait(max(0.0, float(timeout)))


# -- run pins (Phase 2, Part 2.3) -------------------------------------------------------
#
# A run reads its project from a pin: the exact ``project.json`` once its pre-cutoff
# edits committed (`project_run_pins`). The state lives here, on the submission; the
# file work runs on the pin worker (`run_cutoff`), one thread, never the event loop,
# the prompt worker or under ``_LOCK``. The worker asks `cutoff_pin_work` what to do:
#
# - **Resolve** each bound Editor's project input with the Editor's own resolver.
#   ``+ Create New`` and an input that does not resolve get no pin here; a linked
#   input binds no project at all. Such an Editor asks for its pin at its read.
# - **Take** a directory's pin once the read of it would go ahead
#   (`_submission_read_locked`, without ending a lost-edits record). Owner: the
#   submission id, so a Generate count's children share one pin.
# - **Release** the pins of a submission that ended (`_queue_pin_releases_locked`).
#
# Published as ``sub["pins"][dir]``, then ``cutoff_pinned {submission, projects}`` to
# the submission's pages (its origin and every invited tab); ``cutoff_bound`` names
# what will be pinned once the projects resolved, and is sent even when that is nothing.
# A pin that failed is ``cutoff_pinned`` with ``failed``. Both are restated on resume,
# with the page's live submissions (``cutoff_ready.live``); ``cutoff_ended`` says a
# submission was released or abandoned. The pages hold their later edits on these
# (Part 2.4).

PIN_WAIT, PIN_READY, PIN_FAILED = "wait", "pin", "fail"
CUTOFF_MAX_ALIASES = 16
# Live submissions restated to a resumed page (``cutoff_ready.live``, Part 2.4).
CUTOFF_MAX_LIVE_RESTATED = 256


def wait_pin_signal(timeout: float) -> bool:
    """The pin worker's wait: True when something changed (the signal is cleared)."""
    if _PIN_SIGNAL.wait(max(0.0, float(timeout))):
        _PIN_SIGNAL.clear()
        return True
    return False


def cutoff_pin_work() -> dict[str, list]:
    """What the pin worker should do now: ``{"release": [(dir, owner)], "resolve":
    [(submission, [project inputs])], "take": [(submission, canonical dir, dir)]}``.
    A take handed out is marked in flight, so it is handed out once."""
    now = time.time()
    with _LOCK:
        _cutoff_sweep_locked(now)
        releases = list(_PIN_RELEASES)
        _PIN_RELEASES.clear()
        resolve: list[tuple[str, list[str]]] = []
        take: list[tuple[str, str, str]] = []
        for sub_id in list(_PIN_OPEN):
            sub = _CUTOFF_SUBMISSIONS.get(sub_id)
            if sub is None or sub["capped"]:
                _PIN_OPEN.discard(sub_id)
                continue
            unresolved = [project for project, directory in sub["projects"].items() if directory is None]
            if unresolved:
                resolve.append((sub_id, unresolved))
            settled = True
            for directory, target in sub["pin_dirs"].items():
                if directory in sub["pins"] or directory in sub["pin_failed"]:
                    continue
                settled = False
                if directory in sub["pin_taking"]:
                    continue
                read = _submission_read_locked(sub, directory, now, {}, consume=False)
                if read["state"] == READ_READY or read.get("lost_only"):
                    sub["pin_taking"].add(directory)
                    take.append((sub_id, directory, target))
            if settled and not unresolved:
                _PIN_OPEN.discard(sub_id)
        return {"release": releases, "resolve": resolve, "take": take}


def _pin_pages_locked(sub: dict[str, Any]) -> list[str]:
    pages = [sub["page_id"]] if sub["page_id"] else []
    pages.extend(invite["page_id"] for invite in sub["invites"].values()
                 if invite["page_id"] and invite["page_id"] not in pages)
    return pages


def _aliases_locked(sub: dict[str, Any], directory: str) -> list[str]:
    """The names a page may know ``directory`` by: its folder name, and every project
    id the submission's Editors and items named it with."""
    names = []
    target = sub["pin_dirs"].get(directory) or directory
    folder = os.path.basename(os.path.normpath(target)) if target else ""
    if folder:
        names.append(folder)
    for project, resolved in sub["projects"].items():
        if resolved == directory:
            names.append(project)
    for item_dir, item_project in sub["item_kinds"].values():
        if item_dir == directory and item_project:
            names.append(item_project)
    for invite in sub["invites"].values():
        for item_dir, item_project in invite["items"].values():
            if item_dir == directory and item_project:
                names.append(item_project)
    unique = list(dict.fromkeys(name for name in names if name))
    return unique[:CUTOFF_MAX_ALIASES]


def _bound_events_locked(sub: dict[str, Any]) -> list[dict[str, Any]]:
    sub["bound_said"] = True
    directories = sorted(sub["told_bound"])
    projects = list(dict.fromkeys(name for directory in directories for name in _aliases_locked(sub, directory)))
    return [{"type": "bound", "page_id": page_id, "submission": sub["id"], "projects": projects}
            for page_id in _pin_pages_locked(sub)]


def _bound_if_resolved_locked(sub: dict[str, Any]) -> list[dict[str, Any]]:
    """``cutoff_bound`` for a submission whose project inputs are all resolved and
    that has not said one yet: an empty one lets its pages go of every hold."""
    if sub["bound_said"] or any(directory is None for directory in sub["projects"].values()):
        return []
    return _bound_events_locked(sub)


def _pinned_events_locked(sub: dict[str, Any], directory: str) -> list[dict[str, Any]]:
    projects = _aliases_locked(sub, directory)
    failed = sub["pin_failed"].get(directory, "") if directory not in sub["pins"] else ""
    return [{"type": "pinned", "page_id": page_id, "submission": sub["id"], "projects": projects,
             **({"failed": failed} if failed else {})}
            for page_id in _pin_pages_locked(sub)]


def _live_submissions_locked(page_id: str) -> list[str]:
    """The live submissions a resumed page belongs to (origin or invited), bounded."""
    live = [sub["id"] for sub in _CUTOFF_SUBMISSIONS.values() if page_id in _pin_pages_locked(sub)]
    # The newest: an older one past the cap ends its page's hold early, which its
    # 60 s limit would do anyway (audit 2.4 nit 7).
    return live[-CUTOFF_MAX_LIVE_RESTATED:]


def cutoff_pin_resolved(sub_id: Any, resolved: dict[str, tuple[str, str] | None]) -> None:
    """The pin worker resolved project inputs: ``{input: (canonical dir, dir) or None}``.
    Tells the submission's pages what will be pinned (``cutoff_bound``) when that grew."""
    events: list[dict[str, Any]] = []
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is None:
            return
        grew = False
        for project, found in (resolved or {}).items():
            if project not in sub["projects"] or sub["projects"][project] is not None:
                continue
            canonical, target = found if found else ("", "")
            sub["projects"][project] = canonical
            if canonical:
                sub["pin_dirs"].setdefault(canonical, target or canonical)
                if canonical not in sub["told_bound"]:
                    sub["told_bound"].add(canonical)
                    grew = True
        if grew:
            events = _bound_events_locked(sub)
        else:
            # Nothing it can pin (Create New, unresolved names): its pages still
            # hear that the run named no project they hold for (Part 2.4).
            events = _bound_if_resolved_locked(sub)
        _PIN_OPEN.add(sub["id"])
        _notify_changed_locked()
    _emit(events)


def cutoff_kept_pin(sub_id: Any) -> dict[str, Any] | None:
    """The kept pin to take in place of the project's current root: a job's
    (`register_attempt`). None for every other run."""
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        return dict(sub["kept"]) if sub is not None and sub["kept"] is not None else None


def cutoff_editor_dir(prompt_id: Any, editor_key: Any) -> str | None:
    """The canonical directory a bound Editor's project input resolved to, "" when it
    does not resolve (or nothing is bound), None while the worker has yet to resolve it."""
    with _LOCK:
        binding = _CUTOFF_BINDINGS.get((_key(prompt_id), _key(editor_key)))
        sub = _CUTOFF_SUBMISSIONS.get(binding["submission"]) if binding is not None else None
        return sub["projects"].get(binding["project"], "") if sub is not None else ""


def cutoff_pin_target(prompt_id: Any, editor_key: Any, directory: str) -> str:
    """The project folder behind a bound Editor's canonical ``directory``."""
    with _LOCK:
        binding = _CUTOFF_BINDINGS.get((_key(prompt_id), _key(editor_key)))
        sub = _CUTOFF_SUBMISSIONS.get(binding["submission"]) if binding is not None else None
        return (sub["pin_dirs"].get(directory) if sub is not None else "") or directory


def signal_pin_worker() -> None:
    _PIN_SIGNAL.set()


def cutoff_pin_taken(sub_id: Any, directory: str, pin: Any) -> bool:
    """The worker took ``directory``'s pin. False when the submission has ended (or
    no longer wants it): the worker lets the pin go at once."""
    events: list[dict[str, Any]] = []
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is None or directory not in sub["pin_dirs"]:
            return False
        sub["pin_taking"].discard(directory)
        sub["pins"][directory] = pin
        sub["pin_failed"].pop(directory, None)
        events = _pinned_events_locked(sub, directory)
        _notify_changed_locked()
    _emit(events)
    return True


def cutoff_pin_failed(sub_id: Any, directory: str, code: str) -> None:
    """The worker could not take ``directory``'s pin: the read of it fails, naming ``code``.
    The pages hear it as ``cutoff_pinned`` with ``failed``: nothing is kept for them to
    hold their later edits for (Part 2.4)."""
    events: list[dict[str, Any]] = []
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is None:
            return
        sub["pin_taking"].discard(directory)
        sub["pin_failed"][directory] = _code_text(code) or "error"
        events = _pinned_events_locked(sub, directory)
        _notify_changed_locked()
    _emit(events)


def cutoff_read_pin(prompt_id: Any, editor_key: Any, directory: str, target: str = "") -> dict[str, Any]:
    """The pin one Editor reads, once its read state is ready: ``{"state": "pin",
    "pin"}``, ``{"state": "fail", "code"}``, or ``{"state": "wait"}``. A directory the
    worker has not been asked for (a linked or unresolved project input) is asked for
    now; ``target`` is the directory to pin."""
    with _LOCK:
        binding = _CUTOFF_BINDINGS.get((_key(prompt_id), _key(editor_key)))
        sub = _CUTOFF_SUBMISSIONS.get(binding["submission"]) if binding is not None else None
        base = {"submission": binding["submission"] if binding else "",
                "page_id": binding["page_id"] if binding else "",
                "client_id": binding["client_id"] if binding else ""}
        if sub is None:
            return {**base, "state": PIN_FAILED, "code": "released"}
        pin = sub["pins"].get(directory)
        if pin is not None:
            return {**base, "state": PIN_READY, "pin": pin}
        code = sub["pin_failed"].get(directory)
        if code:
            return {**base, "state": PIN_FAILED, "code": code}
        if directory not in sub["pin_dirs"]:
            sub["pin_dirs"][directory] = str(target or directory)
        if sub["id"] not in _PIN_OPEN:
            _PIN_OPEN.add(sub["id"])
        _PIN_SIGNAL.set()
        return {**base, "state": PIN_WAIT}


def _pin_restate_locked(page_id: str) -> list[dict[str, Any]]:
    """``cutoff_bound`` and ``cutoff_pinned`` of the live submissions a resumed page
    belongs to, after its ``cutoff_ready``."""
    events: list[dict[str, Any]] = []
    for sub in _CUTOFF_SUBMISSIONS.values():
        if page_id in _pin_pages_locked(sub) or page_id == _told_page_locked(sub):
            events.extend(_sub_restate_locked(sub, page_id))
    return events


def _sub_restate_locked(sub: dict[str, Any], page_id: str) -> list[dict[str, Any]]:
    """What ``sub`` has told its pages so far about its binding and pins, for one page."""
    events: list[dict[str, Any]] = []
    if sub["bound_said"]:
        events.extend(event for event in _bound_events_locked(sub) if event["page_id"] == page_id)
    for directory in [*sub["pins"], *(d for d in sub["pin_failed"] if d not in sub["pins"])]:
        events.extend(event for event in _pinned_events_locked(sub, directory) if event["page_id"] == page_id)
    if sub["overlap"] and page_id == _told_page_locked(sub):
        events.append(_overlap_event_locked(sub))
    return events


# -- the overlap notice (Phase 2, Part 2.5) ---------------------------------------------
#
# The pin holds whatever was committed before it, so an edit another writer commits
# between the cutoff and the pin is in the render (guarantee 3), and the page the run
# was pressed on is told, once per kind. The commit journal (`project_commit_journal`)
# says what was committed since the baseline; here each commit is judged against the
# submission.
#
# Not told: the run's own items; takes and a job's status or removal (a job another
# window stages is told, contract 6); saves that do not bump the version; asset syncs;
# writes no run reads. Told, by kind:
OVERLAP_WINDOW, OVERLAP_APP, OVERLAP_REPAIR, OVERLAP_CLIENT, OVERLAP_AFTER_CLICK, OVERLAP_UNKNOWN = (
    "window",       # another page's edit
    "app",          # a Sonder App page's, when the run is not one's
    "repair",       # Check and repair
    "client",       # a run-reading write that names no page (an API client)
    "after_click",  # this run's own pages', made after its cutoff: a floor write, a hold
                    # that ended at its limit, a pin taken at the read
    "unknown",      # something else may have been saved: the journal cannot say
)


def _told_page_locked(sub: dict[str, Any]) -> str:
    """The page an overlap is told to: the one the run was pressed on."""
    return sub["pressed"][0] if sub["pressed"] else sub["page_id"]


def cutoff_overlap_baseline(sub_id: Any) -> tuple[bool, Any]:
    """``(measured, baseline)``: whether this submission has a page to tell, and the
    journal's baseline."""
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is None or not _told_page_locked(sub):
            return False, None
        return True, sub["pressed"][1] if sub["pressed"] else sub["baseline"]


def _overlap_kind_locked(sub: dict[str, Any], entry: Any) -> str:
    """What one journal entry is to this run: a kind, or "" for nothing to tell."""
    writer = entry.writer
    if not entry.bumped or not writer["kind"]:
        return ""
    page_id, edit_id = writer["page_id"], writer["edit_id"]
    told_page = _told_page_locked(sub)
    invite = sub["invites"].get(page_id) if page_id else None
    own = bool(page_id) and (page_id in (sub["page_id"], told_page) or invite is not None)
    if own:
        if page_id == sub["page_id"]:
            # A canvas page running a tab's request sealed its own cutoff after the
            # tab's click: what it saved before that is not later than its part.
            listed = edit_id in sub["item_kinds"] or entry.position <= sub["baseline"].position
        elif invite is not None:
            # An invited page's cutoff is its answer: what it saved before that is not
            # later than the run, listed or not (refinement 7).
            answered = invite.get("baseline")
            listed = (edit_id in invite["items"]
                      or (answered is not None and entry.position <= answered.position))
        else:
            listed = False
        if listed or sub["id"] in writer["before"]:
            return ""
    if writer["kind"] == "repair":
        return OVERLAP_REPAIR
    if own:
        return OVERLAP_AFTER_CLICK
    if not page_id:
        return OVERLAP_CLIENT
    surface = (_CUTOFF_PAGES.get(page_id) or {}).get("surface", "")
    origin = (_CUTOFF_PAGES.get(told_page) or {}).get("surface", "")
    return OVERLAP_APP if surface == "app" and origin != "app" else OVERLAP_WINDOW


def _overlap_event_locked(sub: dict[str, Any]) -> dict[str, Any]:
    return {"type": "overlap", "page_id": _told_page_locked(sub), "submission": sub["id"],
            "prompt_id": min(sub["prompt_ids"], default=""), "kinds": list(sub["overlap"])}


def cutoff_note_overlap(sub_id: Any, entries: Any, certain: bool) -> list[str]:
    """What the commit journal found between a run's baseline and one of its pins: tell
    its page (``cutoff_overlap``) when it adds a kind. Returns the kinds so far."""
    events: list[dict[str, Any]] = []
    with _LOCK:
        sub = _CUTOFF_SUBMISSIONS.get(str(sub_id or ""))
        if sub is None or not _told_page_locked(sub):
            return []
        found = {_overlap_kind_locked(sub, entry) for entry in entries or ()} - {""}
        if not certain:
            found.add(OVERLAP_UNKNOWN)
        if found - set(sub["overlap"]):
            sub["overlap"] = sorted(found | set(sub["overlap"]))
            events = [_overlap_event_locked(sub)]
        kinds = list(sub["overlap"])
    _emit(events)
    return kinds


def cutoff_pin_state() -> dict[str, Any]:
    """Diagnostics and tests: live submissions' pins and failures by canonical dir."""
    with _LOCK:
        return {sub_id: {"pins": {d: getattr(p, "name", "") for d, p in sub["pins"].items()},
                         "failed": dict(sub["pin_failed"]), "taking": sorted(sub["pin_taking"]),
                         "projects": dict(sub["projects"])}
                for sub_id, sub in _CUTOFF_SUBMISSIONS.items()
                if sub["pins"] or sub["pin_failed"] or sub["projects"] or sub["pin_taking"]}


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
    # A mounted tab's failures (Phase 1b.2) name the tab, not an edit; the label is
    # the tab's workflow name (or, for lost edits, how many).
    if code == CODE_TAB_GONE_BEFORE_LIST:
        return "The editor tab closed before it listed its edits; the Editor did not read the project."
    if code == CODE_TAB_NO_ANSWER:
        named = f" ({label})" if label else ""
        return (f"The editor tab{named} did not answer; the Editor did not read the project. "
                "Switch to it and run again, or close it.")
    if code == CODE_CANVAS_GONE_BEFORE_LIST:
        return "The ComfyUI page closed before it listed its edits; the Editor did not read the project."
    if code == CODE_CANVAS_NO_ANSWER:
        return ("The ComfyUI page did not list its edits for this run; the Editor did not read the project. "
                "Run it again.")
    if code == CODE_LOST_EDITS:
        count = int(label) if label.isdigit() else 0
        noun, verb = ("edit", "was") if count == 1 else ("edits", "were")
        return (f"The editor tab closed with {count or 'some'} {noun} that {verb} never saved; "
                "the Editor did not read the project. Run it again to use the project as it is.")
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
        _ATTEMPTS.clear()
        _SETTLED_ATTEMPTS.clear()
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
        _CUTOFF_CLICKED.clear()
        _TAB_HOSTS.clear()
        _TAB_PAGE_INDEX.clear()
        _CUTOFF_LOST.clear()
        _PIN_RELEASES.clear()
        _PIN_OPEN.clear()
        _PIN_SIGNAL.clear()
        _CUTOFF_ISSUED_COUNT[0] = 0
        _CUTOFF_LAST_SWEEP[0] = 0.0
