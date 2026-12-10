import asyncio
import contextvars
import json
import copy
import hashlib
import os
import logging
import random
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Callable

from .atomic_io import atomic_replace_root as atomic_replace
from . import external_links
from . import project_commit_journal
from . import project_storage
from . import server_settings
from .pack_version import pack_version
from .path_security import path_within
from .project_file_lock import CONTENDED, HELD, ProjectBusyError, ProjectFileLock
from .timeline_state import TimelineProject, project_prompt_fields_with_unknowns

logger = logging.getLogger("sonder_editor")

PROJECT_SUBDIRS = [
    "state",
    "media",
    os.path.join("media", "Exports"),
    "renders",
    os.path.join("cache", "thumbnails"),
    os.path.join("cache", "waveforms"),
    os.path.join("cache", "bridge_out"),
]

_PROJECT_SAVED_HOOKS: list[Callable[[TimelineProject], None]] = []

# Per-project write serialization. `save_project` runs from genuinely different OS
# threads — the ComfyUI prompt worker, the `sonder-bridge-*` daemon, `asyncio.to_thread`
# workers. Direct project route I/O also runs in workers. File syscalls release the
# GIL, so concurrent read/replace on the single `project.json` collide on Windows
# (WinError 5 on os.replace, Errno 13 on the version-check open). This lock makes the
# read-version-check → tmp-write → atomic_replace a true compare-and-swap. It is a
# deliberate, scoped override of the former "no inter-thread lock" stance (see
# `atomic_io.py` and durable_rules): the bounded retry alone failed under
# editor-concurrent-with-render load. Held around one save — never across notify
# hooks. Automatic component migration can hold it for seconds, so HTTP readers
# as well as writers must wait off the event loop (blocking threshold is 0.5s).
# Keyed by the canonicalized path so the output→Images symlink's two spellings (and any
# `.`/case variance) map to ONE lock; otherwise the gate would not actually serialize.
# It is in-process only. What writes or deletes durable state takes
# `_project_commit_lock` instead, which adds the cross-process lock.
_PROJECT_WRITE_LOCKS: dict[str, threading.Lock] = {}
_PROJECT_WRITE_LOCKS_GUARD = threading.Lock()

# The aiohttp loop never takes the write lock (Rollback Phase 3): a hold can last
# seconds, and the loop thread waiting on it stalls every request. The test suite arms
# this check (`SONDER_ASSERT_LOCK_OFF_LOOP=1`, tests/conftest.py), so a route that
# reaches storage on the loop fails its test instead of stalling a user. Production
# leaves it off. A worker thread running its own loop (the ComfyUI prompt worker's
# `asyncio.run`) is not the loop thread, so it passes.
LOCK_OFF_LOOP_ENV = "SONDER_ASSERT_LOCK_OFF_LOOP"
_LOCK_ON_LOOP_ALLOWED: contextvars.ContextVar[str] = contextvars.ContextVar(
    "sonder_project_lock_on_loop_allowed", default="")


@contextmanager
def allow_project_lock_on_loop(reason: str):
    """Tests only: let storage code called directly inside an ``async def`` test take the
    write lock on the main thread. ``reason`` says why; tests/test_write_pipeline_part2_3
    lists every use, so a new one is a reviewed decision."""
    if not str(reason or "").strip():
        raise ValueError("allow_project_lock_on_loop needs a reason")
    token = _LOCK_ON_LOOP_ALLOWED.set(str(reason))
    try:
        yield
    finally:
        _LOCK_ON_LOOP_ALLOWED.reset(token)


def _assert_lock_off_loop() -> None:
    if os.environ.get(LOCK_OFF_LOOP_ENV) != "1" or _LOCK_ON_LOOP_ALLOWED.get():
        return
    if threading.current_thread() is threading.main_thread() and asyncio._get_running_loop() is not None:
        raise RuntimeError("the event loop thread must not take the project write lock")


def _project_write_lock(project_dir: str) -> threading.Lock:
    _assert_lock_off_loop()
    try:
        key = os.path.normcase(os.path.realpath(project_dir))
    except OSError:
        key = os.path.normcase(os.path.abspath(project_dir))
        logger.warning(
            "save_project: realpath failed for %s; using abspath key — the write lock "
            "may not serialize across path spellings for this project.", project_dir,
        )
    with _PROJECT_WRITE_LOCKS_GUARD:
        lock = _PROJECT_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROJECT_WRITE_LOCKS[key] = lock
        return lock


# How long a save waits for another process's save or sweep. A holder that dies releases
# the lock. A hold covers a whole commit, so it normally lasts about as long as a save
# here; one that has to read every component from a cold hard disk can outlast this.
COMMIT_LOCK_WAIT_SECONDS = 10.0
_COMMIT_LOCK_POLL_SECONDS = 0.01
_UNLOCKED_FILESYSTEMS_WARNED: set[str] = set()


@contextmanager
def _project_commit_lock(project_dir: str, *, wait: float = COMMIT_LOCK_WAIT_SECONDS):
    """The write lock, plus the cross-process lock when this server shares its projects.
    Yields whether the hold is *exclusive*: no other process can be inside.

    **Share Projects Between ComfyUI Servers** (``server_settings``, read once per hold)
    decides. Off: the user says no other process opens these projects, so the thread lock
    is the whole critical section and the hold is exclusive; no OS lock is taken and
    ``project.lock`` is not created. A save that started before the setting was turned on
    finishes unprotected.

    On: the OS lock on ``project.lock`` is taken too. ``False`` then means the filesystem
    has no locks: a save proceeds as it always has, and a sweep or repair must not run.
    Raises `ProjectBusyError` when another process holds the lock for ``wait`` seconds,
    before anything was published.

    While another process holds it, the thread lock is let go between attempts, so this
    process's loads never wait on that process. ``wait`` counts only that time: waiting
    behind this process's own saves is unbounded, as it is without a second process. The
    attempts do not back off, because a growing interval starved one save for seconds.
    """
    thread_lock = _project_write_lock(project_dir)
    if not server_settings.sharing_enabled():
        with thread_lock:
            yield True
        return
    waited = 0.0
    while True:
        thread_lock.acquire()
        try:
            file_lock = ProjectFileLock(project_dir)
            outcome = file_lock.try_acquire()
        except BaseException:
            thread_lock.release()
            raise
        if outcome != CONTENDED:
            break
        thread_lock.release()
        if waited >= wait:
            raise ProjectBusyError()
        pause = _COMMIT_LOCK_POLL_SECONDS * random.uniform(0.5, 1.5)
        started = time.monotonic()
        time.sleep(pause)
        waited += time.monotonic() - started
    try:
        if outcome != HELD:
            _warn_unlocked_filesystem(project_dir)
        yield outcome == HELD
    finally:
        try:
            file_lock.release()
        finally:
            thread_lock.release()


def _warn_unlocked_filesystem(project_dir: str) -> None:
    key = os.path.normcase(os.path.abspath(project_dir))
    if key not in _UNLOCKED_FILESYSTEMS_WARNED:
        _UNLOCKED_FILESYSTEMS_WARNED.add(key)
        logger.warning(
            "The filesystem of %s has no file locks: opening this project in two ComfyUI "
            "processes at once is not safe, and its unused state files are never removed. "
            "Move it to a local drive, or turn off Share Projects Between ComfyUI Servers "
            "(Settings > Server) if only this server opens it.",
            project_dir)


def project_held_elsewhere(project_dir: str) -> bool:
    """Whether another process holds the project's lock right now. Advisory; always
    ``False`` while this server does not share its projects, without waiting behind this
    process's own saves."""
    if not server_settings.sharing_enabled():
        return False
    try:
        with _project_commit_lock(project_dir, wait=0):
            return False
    except ProjectBusyError:
        return True
    except OSError:
        return False  # a folder the lock file cannot be opened in fails its own save


def _next_modified_at(stored: str) -> str:
    """A version token later than the stored one, also when the clock was set back.

    The token is the compare-and-swap authority and the client's map is monotonic, so a
    repeated or lower one would let a stale save pass or a fresh response be ignored.
    """
    now = datetime.now()
    try:
        previous = datetime.fromisoformat(stored)
        if previous.tzinfo is None and previous >= now:
            now = previous + timedelta(microseconds=1)
    except (TypeError, ValueError, OverflowError):
        pass
    return now.isoformat()


def _parse_project_text(text: str):
    return json.loads(text)


def _read_project_json(project_file: str, *, signature_out=None, version_source=None,
                       log_unreadable: bool = True) -> dict:
    """Read one project file through a short Windows sharing-violation retry.

    The handle is closed before parsing: while it is open another process's replace of
    this file fails on Windows.

    The caller owns the canonical per-project lock when it participates in a
    load/save compare-and-swap.  The retry is intentionally PermissionError-
    only: missing files, malformed JSON, and other I/O failures carry useful
    distinct meaning and must surface immediately.
    """
    delays = (0.0, 0.015, 0.035, 0.075)
    first_error = None
    for index, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        try:
            with open(project_file, "r", encoding="utf-8") as f:
                text = f.read()
            break
        except PermissionError as exc:
            if first_error is None:
                first_error = exc
            if index == len(delays) - 1:
                (logger.error if log_unreadable else logger.debug)(
                    "Project read remained unavailable after %d attempts: %s",
                    len(delays), project_file,
                )
                raise first_error
    if signature_out is None and version_source is None:
        return _parse_project_text(text)
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    known = getattr(version_source, "_validated_document", None)
    # This is proof of byte-equivalence to a fully parsed/published
    # document, never a second version authority. Changed bytes,
    # including malformed JSON with a matching version, parse fully.
    if known is not None and digest == known[0]:
        return {"modified_at": known[1]}
    data = _parse_project_text(text)
    if signature_out is not None:
        signature_out.append((digest, str(data.get("modified_at", "") or "")))
    return data


class PinnedProjectError(Exception):
    """A model read from a run pin (`load_pinned_project`) was passed to `save_project`.

    A pinned model holds the project as it was when a run's cutoff was taken; saving it
    would roll the live project back. Its writes go to the live project by id instead
    (Run Marks the Cutoff, Phase 2). Not a `ProjectVersionConflict`, so no conflict
    handler silently reloads live and retries, and not a `ValueError`, `OSError` or
    `RuntimeError`, for the reasons `project_storage.ProjectStorageError` gives.
    """

    def __init__(self):
        super().__init__("A run's pinned copy of the project cannot be saved")


class ProjectVersionConflict(RuntimeError):
    """Raised when a caller tries to save over a newer project version."""

    def __init__(
        self,
        *,
        project_dir: str,
        expected_modified_at: str,
        actual_modified_at: str,
        current_data: dict | None = None,
    ):
        super().__init__("project_version_conflict")
        self.project_dir = project_dir
        self.expected_modified_at = expected_modified_at
        self.actual_modified_at = actual_modified_at
        self.current_data = current_data or {}


def project_conflict_projection(source: TimelineProject | dict | None) -> dict:
    """Return the complete public healing contract for a version conflict.

    Conflict responses intentionally carry no scenes, assets, queue, metadata,
    or persistence-only fields. These four fields are the version-map and
    prompt-identity/profile data consumed by current clients.
    """
    if isinstance(source, TimelineProject):
        project_id = getattr(source, "project_id", "")
        modified_at = getattr(source, "modified_at", "")
        semantic_units, profiles = project_prompt_fields_with_unknowns(
            getattr(source, "_raw_data", {}),
            getattr(source, "prompt_semantic_units", []),
            getattr(source, "prompt_context_profiles", []),
            deep_copy=False,
        )
    elif isinstance(source, dict):
        project_id = source.get("project_id", "")
        modified_at = source.get("modified_at", "")
        semantic_units = [
            dict(item) if isinstance(item, dict) else item
            for item in (source.get("prompt_semantic_units", [])
                         if isinstance(source.get("prompt_semantic_units"), list)
                         else [])
        ]
        profiles = [
            dict(item) if isinstance(item, dict) else item
            for item in (source.get("prompt_context_profiles", [])
                         if isinstance(source.get("prompt_context_profiles"), list)
                         else [])
        ]
    else:
        project_id = ""
        modified_at = ""
        semantic_units = []
        profiles = []
    return {
        "project_id": str(project_id or ""),
        "modified_at": str(modified_at or ""),
        "prompt_semantic_units": semantic_units if isinstance(semantic_units, list) else [],
        "prompt_context_profiles": profiles if isinstance(profiles, list) else [],
    }


def register_project_saved_hook(hook: Callable[[TimelineProject], None]) -> None:
    if hook not in _PROJECT_SAVED_HOOKS:
        _PROJECT_SAVED_HOOKS.append(hook)


def notify_project_saved(project: TimelineProject) -> None:
    """Outside the project lock: hooks broadcast and schedule cross-thread work."""
    for hook in list(_PROJECT_SAVED_HOOKS):
        try:
            hook(project)
        except Exception:
            logger.exception("Project save hook failed")


def create_project(
    name: str,
    fps: float = 24.0,
    width: int = 1280,
    height: int = 720,
    template_id: str = "free",
    base_dir: str = "",
    return_created: bool = False,
):
    if not base_dir:
        raise ValueError("base_dir must be specified")

    project_dir = os.path.join(base_dir, _safe_dirname(name))

    # BUG-1 fix: check if project already exists — load instead of overwriting
    project_file = os.path.join(project_dir, "project.json")
    if os.path.isfile(project_file):
        logger.info("Project '%s' already exists at %s — loading existing", name, project_dir)
        project = load_project(project_dir)
        return (project, False) if return_created else project

    os.makedirs(project_dir, exist_ok=True)

    for subdir in PROJECT_SUBDIRS:
        os.makedirs(os.path.join(project_dir, subdir), exist_ok=True)

    project = TimelineProject(
        project_dir=project_dir,
        name=name,
        fps=fps,
        resolution=(width, height),
        template_id=template_id or "free",
    )

    try:
        save_project(project, expected_absent=True)
    except ProjectVersionConflict:
        # Another creator won after the existence check. It owns this folder;
        # never overwrite its new project with our independently minted ids.
        project = load_project(project_dir)
        return (project, False) if return_created else project
    logger.info("Created project '%s' at %s", name, project_dir)
    return (project, True) if return_created else project


def _require_stored_version(project, project_file: str, expected_modified_at: str):
    """The compare half of a compare-and-swap. Caller holds the write lock.

    Extracted so that a caller which decides not to write can still state the
    precondition it was going to write under. Duplicating it would be worse than
    extracting it: two copies of a conflict check that drift is how a guard ends
    up reporting a version it did not compare.

    An empty expected version is a precondition too: "the file exists and has no
    version yet". A versionless project gets its first version from the first guarded
    write instead of being refused or saved bare. It never stands for a missing file,
    which stays a creation (`expected_absent`).
    """
    if expected_modified_at == "" and not os.path.isfile(project_file):
        raise FileNotFoundError(f"Project file not found: {project_file}")
    if os.path.isfile(project_file):
        current_data = _read_project_json(project_file, version_source=project)
        actual_modified_at = str(current_data.get("modified_at", "") or "")
    else:
        current_data = None
        actual_modified_at = ""
    if actual_modified_at != expected_modified_at:
        # A cached equal-byte read contains only the version; the conflict's
        # healing projection still needs its complete source.
        if os.path.isfile(project_file):
            current_data = _read_project_json(project_file)
        raise ProjectVersionConflict(
            project_dir=project.project_dir,
            expected_modified_at=expected_modified_at,
            actual_modified_at=actual_modified_at,
            current_data=project_conflict_projection(current_data),
        )
    return current_data


def verify_project_version(project: TimelineProject,
                           *, expected_modified_at: str | None = None) -> None:
    """Assert the document still holds the version this request was gated on.

    A route that decides not to write still owes its caller the precondition it
    would have written under. `save_project` re-checks the stored version inside
    the write lock, and that check -- not the one at load time -- is the only
    compare-and-swap `_apply_scene_mutations_sync` has: the lock is released
    between the load and the commit, so a concurrent writer lands in that window
    routinely. Skipping the save to avoid a wasted write must not also skip the
    check, or a detected conflict silently becomes a 200 carrying a scene the
    document never held, which the client adopts with no version gate of its own.

    Raises `ProjectVersionConflict` exactly as the save would, so the caller's
    409 path and the client's heal-and-retry are unchanged. With no expected
    version there is no precondition to keep and this is a no-op, which is the
    same unguarded write the caller was going to make. An empty expected version is
    a precondition, not its absence (see `_require_stored_version`): an armed `""`
    (`routes._load_project_from_request`'s floor on a versionless project) is checked.
    """
    if expected_modified_at is None:
        expected_modified_at = getattr(project, "_expected_modified_at", None)
    if expected_modified_at is None:
        return
    project_file = os.path.join(project.project_dir, "project.json")
    with _project_write_lock(project.project_dir):
        _require_stored_version(project, project_file, expected_modified_at)


def write_project_root(project_dir: str, data: dict, *, bumped: bool, repair: bool = False) -> str:
    """Encode and atomically publish ``project.json``; returns the text written. The caller
    holds `_project_commit_lock` and has published every component ``data`` names.

    ``bumped`` (the version moved) and ``repair`` (Check and repair) go to the commit
    journal (`project_commit_journal`), which records every root written; it never fails
    the write."""
    project_file = os.path.join(project_dir, "project.json")
    # The Sonder version that wrote these bytes (every save, repair saves
    # included). Older versions keep the key as an unknown field, so after an
    # older save it can name a newer version; only a too-new-format message
    # reads it, and an older version cannot write a format it cannot read.
    written_with = pack_version()
    if written_with:
        data["written_with"] = written_with
    # One authoritative encode owns both persistence and compatibility
    # shadow normalization. Pretty printing is deliberately retained; the
    # incidents this path protects were diagnosed from readable files.
    # Strict on purpose: a lone surrogate must fail here rather than reach
    # disk, where the project's text routes could no longer encode it.
    # Save nodes scrub what they record (Hardening Phase 10).
    serialized = json.dumps(data, indent=2, ensure_ascii=False)
    tmp_file = f"{project_file}.{uuid.uuid4().hex}.tmp"
    journal_ticket = None
    try:
        # `newline=""` is load-bearing on Windows: default text-mode
        # translation would persist CRLF bytes that are not the serialized
        # string subsequently parsed into the compatibility shadow.
        with open(tmp_file, "w", encoding="utf-8", newline="") as f:
            f.write(serialized)
            if "storage" in data:
                f.flush()
                os.fsync(f.fileno())
        journal_ticket = project_commit_journal.begin(project_dir, project_file)
        atomic_replace(tmp_file, project_file)
        project_commit_journal.record(journal_ticket, bumped=bumped, repair=repair)
        if "storage" in data:
            project_storage.sync_directory(project_dir)
    finally:
        project_commit_journal.end(journal_ticket)
        # atomic_replace removes its temp after exhausted PermissionError,
        # but a partial write or unrelated OSError used to leak a full-size
        # UUID file. Cleanup is best effort and never hides the first error.
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                logger.warning(
                    "Could not clean failed project temp file: %s", tmp_file,
                    exc_info=True,
                )
    return serialized


def save_project(
    project: TimelineProject,
    *,
    expected_modified_at: str | None = None,
    bump_modified_at: bool = True,
    notify: bool = True,
    expected_absent: bool = False,
    lock_wait: float = COMMIT_LOCK_WAIT_SECONDS,
) -> None:
    """``lock_wait=0`` gives up at once (`ProjectBusyError`) when another process is
    saving: for opportunistic writes only. It does not bound the thread lock.

    A model read from a run pin raises `PinnedProjectError` before anything is locked.
    """
    if getattr(project, "_sonder_run_pin", None) is not None:
        raise PinnedProjectError()
    project_file = os.path.join(project.project_dir, "project.json")
    if expected_modified_at is None:
        # Armed by the request loader (its `If-Match`, else the version it loaded: the
        # runtime floor), and re-armed below after every save. An armed `""` is the
        # "no version yet" precondition; only an object with no attribute saves bare.
        expected_modified_at = getattr(project, "_expected_modified_at", None)
    # Serialize the read-version-check → publish → tmp-write → atomic_replace as one
    # critical section per project, across processes (see _project_commit_lock).
    # Raising ProjectVersionConflict releases the lock via the context manager. Diag +
    # notify hooks run OUTSIDE the lock (below) — they broadcast / schedule cross-thread
    # work and must not be held.
    with _project_commit_lock(project.project_dir, wait=lock_wait):
        current_data = None
        bare_current = None
        if expected_absent and os.path.exists(project_file):
            current_data = _read_project_json(project_file)
            raise ProjectVersionConflict(
                project_dir=project.project_dir, expected_modified_at="",
                actual_modified_at=str(current_data.get("modified_at", "") or ""),
                current_data=project_conflict_projection(current_data))
        # Any str is a compare-and-swap, "" included (the first version of a project
        # that has none); only None saves bare.
        if expected_modified_at is not None:
            current_data = _require_stored_version(
                project, project_file, expected_modified_at)
        elif os.path.isfile(project_file):
            current_data = bare_current = _read_project_json(project_file)

        if bump_modified_at:
            project.modified_at = _next_modified_at(
                current_data.get("modified_at", "") if isinstance(current_data, dict) else "")
        # Every lane a writer created (a take, an export, a batch) is saved with an id.
        for scene in project.scenes:
            scene.identify_new_lanes()
        data = project.to_dict(include_internal=True)
        # Bare writers also re-read the root: a model loaded before migration
        # must never roll its frozen descriptors back to an inline layout.
        if (not expected_modified_at or "storage" in data
                or getattr(project, "_staged_components", {})
                or bool(data.get("generation_queue"))
                or any(asset.get("generation_params") for asset in data.get("assets", []))
                or "prompt_history" in data.get("metadata", {})
                or (current_data and "storage" in current_data)):
            if bare_current is not None:
                current_data = bare_current
            else:
                current_data = _read_project_json(project_file) if os.path.isfile(project_file) else {}
            data = project_storage.assemble_for_save(
                project, data, current_data, bump_modified_at=bump_modified_at,
                new_project=expected_absent)
        serialized = write_project_root(project.project_dir, data, bumped=bump_modified_at)
        # Advance the compatibility shadow only after the atomic replace. A
        # failed CAS/write must not make unsaved state look durable in memory.
        if hasattr(project, "_raw_data"):
            project._raw_data = json.loads(serialized)
        project._validated_document = (
            hashlib.sha256(serialized.encode("utf-8")).digest(),
            str(data.get("modified_at", "") or ""),
        )
        if "storage" in data:
            project.metadata.pop("prompt_history", None)
            project._staged_components = {}
            for job in project.generation_queue:
                descriptor = data["storage"]["components"].get(project_storage.job_component_name(job.job_id))
                if descriptor is not None:
                    job._frozen_descriptor = descriptor
                    if not getattr(job, "_frozen_unhydrated", False):
                        job._frozen_original = {
                            field: copy.deepcopy(getattr(job, field))
                            for field in project_storage.FROZEN_JOB_FIELDS}
            for asset in project.assets:
                descriptor = data["storage"]["components"].get(project_storage.asset_component_name(asset.asset_id))
                if descriptor is not None:
                    prior_descriptor = getattr(asset, "_generation_descriptor", None)
                    if (prior_descriptor is None and getattr(asset, "_generation_base_known", False)
                            and asset.generation_params_for_storage == getattr(asset, "_generation_original", None)):
                        # A captured absence is a real base, not an undeclared
                        # legacy payload. An unrelated save cannot rebase it.
                        continue
                    if prior_descriptor is None and not getattr(asset, "_generation_unhydrated", False):
                        cold_bytes = json.dumps({key: value for key, value in asset.generation_params.items()
                            if key not in project_storage.INLINE_GENERATION_PARAM_KEYS},
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                        cold_hash = hashlib.sha256(cold_bytes).hexdigest()
                        if cold_hash != descriptor["sha256"]:
                            # A pre-migration model retained someone else's
                            # component. Its full inline payload still has the
                            # old content identity and must not acquire new CAS
                            # authority merely through an unrelated save.
                            asset._generation_descriptor = {
                                "path": project_storage.component_relative_path(
                                    project_storage.asset_component_name(asset.asset_id), cold_hash,
                                    data["storage"]["format_version"]),
                                "sha256": cold_hash, "bytes": len(cold_bytes)}
                            asset._generation_original = copy.deepcopy(asset.generation_params)
                            asset._generation_project_dir = project.project_dir
                            continue
                    if (prior_descriptor is not None
                            and (prior_descriptor["sha256"], prior_descriptor["bytes"])
                                != (descriptor["sha256"], descriptor["bytes"])
                            and (getattr(asset, "_generation_unhydrated", False)
                                 or asset.generation_params == getattr(asset, "_generation_original", None))):
                        # Adoption of an undeclared disk component does not
                        # certify this model's older payload as its contents.
                        # Keep the matching base so a later edit conflicts.
                        continue
                    asset._generation_descriptor = copy.deepcopy(descriptor)
                    asset._generation_base_known = True
                    asset._generation_project_dir = project.project_dir
                    if not getattr(asset, "_generation_unhydrated", False):
                        asset._generation_original = copy.deepcopy(asset.generation_params)
                else:
                    if (getattr(asset, "_generation_descriptor", None) is not None
                            and asset.generation_params_for_storage == getattr(asset, "_generation_original", None)):
                        continue
                    if hasattr(asset, "_generation_descriptor"):
                        del asset._generation_descriptor
                    asset._generation_base_known = True
                    asset._generation_original = copy.deepcopy(asset.generation_params_for_storage)
        if hasattr(project, "_expected_modified_at"):
            setattr(project, "_expected_modified_at", getattr(project, "modified_at", ""))
        from .project_storage_lifecycle import pin_project
        pin_project(project)
    # #36 diagnostic: every save with the frames that identify WHO bumped modified_at,
    # to pair with `project_version_conflict_409` when tracing concurrent writers.
    #
    # Two fields, because one frame cannot answer it any more. `caller` is the immediate
    # one and always has: off the pool it is the prompt worker or the bridge daemon, and
    # on the pool it distinguishes the internal save paths that call save_project inline
    # — `_save_versioned_sync_phase` saves at two different lines, and
    # `_apply_project_versioned_sync` once per CAS attempt, which only the line number
    # separates. But where `save_project` IS the submitted callable, that frame is only
    # the pool's own runner in `concurrent/futures/thread.py`. `submitted_by` answers
    # those, naming the route that queued the work; it is absent when there is no pool
    # task, or when the submitter could not be attributed honestly. Lazy imports avoid a
    # circular dependency at module load.
    try:
        from .session_registry import record_diag_event as _record_diag_event
        from .project_storage_lifecycle import project_io_caller as _project_io_caller
        import sys as _sys
        _caller = _sys._getframe(1)
        _caller_info = f"{os.path.basename(_caller.f_code.co_filename)}:{_caller.f_lineno} {_caller.f_code.co_name}"
        _submitted_by = {}
        _submitter = _project_io_caller()
        if _submitter:
            _sub_file, _sub_line, _sub_name = _submitter
            _submitted_by["submitted_by"] = (
                f"{os.path.basename(_sub_file)}:{_sub_line} {_sub_name}")
        _canonical_project_id = str(getattr(project, "project_id", "") or "")
        _project_dir = str(getattr(project, "project_dir", "") or "")
        _folder_project_id = os.path.basename(os.path.normpath(_project_dir)) if _project_dir else ""
        _record_diag_event(
            "project_saved",
            project_id=_folder_project_id or _canonical_project_id,
            canonical_project_id=_canonical_project_id,
            modified_at=str(getattr(project, "modified_at", "") or ""),
            bumped=bool(bump_modified_at),
            caller=_caller_info,
            **_submitted_by,
        )
    except Exception:
        logger.debug("save_project failed to emit diag event", exc_info=True)
    if notify:
        notify_project_saved(project)


def load_project(project_dir: str, *, ensure_subdirs: bool = True) -> TimelineProject:
    """``ensure_subdirs=False`` is a read that leaves the folder as it is: the
    Launcher's thumbnails must never create folders in a project, linked ones included."""
    project_file = os.path.join(project_dir, "project.json")
    if not os.path.isfile(project_file):
        raise FileNotFoundError(f"No project.json found in {project_dir}")

    with _project_write_lock(project_dir):
        signature = []
        data = _read_project_json(project_file, signature_out=signature)
        project_storage.validate_storage(project_dir, data)

        project = TimelineProject.from_dict(data, project_dir=project_dir)
        project_storage.attach_job_descriptors(project, data)
        project_storage.attach_asset_descriptors(project, data)
        project._validated_document = signature[0]
        from .project_storage_lifecycle import pin_project
        pin_project(project)

    # Ensure subdirectories exist (in case of manual moves)
    for subdir in PROJECT_SUBDIRS if ensure_subdirs else ():
        os.makedirs(os.path.join(project_dir, subdir), exist_ok=True)

    logger.debug("Loaded project '%s' from %s", project.name, project_dir)
    return project


def load_pinned_project(project_dir: str, pin) -> TimelineProject:
    """`load_project`'s steps against a run pin (`project_run_pins.take`) of ``project_dir``.

    Raises `project_run_pins.PinError` when this process no longer holds the pin, its
    file is gone, or its bytes changed since it was taken (``changed``: something wrote
    the linked root in place); never reads the live root instead. The model carries
    ``_sonder_run_pin``, so `save_project` refuses it. Creates no folders.
    """
    from . import project_run_pins
    with _project_write_lock(project_dir):
        project_run_pins.check(project_dir, pin)
        signature = []
        try:
            data = _read_project_json(pin.path, signature_out=signature)
        except FileNotFoundError:
            raise project_run_pins.PinError("missing") from None
        # Checked again after the read: a write in place during it changes the record.
        project_run_pins.check(project_dir, pin)
        project_storage.validate_storage(project_dir, data)

        project = TimelineProject.from_dict(data, project_dir=project_dir)
        project_storage.attach_job_descriptors(project, data)
        project_storage.attach_asset_descriptors(project, data)
        project._validated_document = signature[0]
        project._sonder_run_pin = pin
        from .project_storage_lifecycle import pin_project
        pin_project(project)
    logger.debug("Loaded run pin %s of '%s'", pin.name, project.name)
    return project


def read_project_document(project_dir: str) -> dict:
    """The parsed ``project.json`` under the project lock, without building a model,
    validating storage or touching the folder. Raises like ``json.load`` and ``open``;
    a root that is not an object raises ``TypeError``."""
    with _project_write_lock(project_dir):
        data = _read_project_json(os.path.join(project_dir, "project.json"))
    if not isinstance(data, dict):
        raise TypeError("project.json is not an object")
    return data


def _unreadable_reason(exc: Exception) -> str:
    """A code for why a project could not be listed. Never the exception text: it can hold paths."""
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "invalid_json"
    if isinstance(exc, OSError):
        return "unreadable"
    return "not_a_project"


def _project_detail(data: dict) -> dict:
    """The Launcher's extra fields, from the document the scan already parsed."""
    version = project_storage.stored_format_version(data)
    detail = {
        "format_version": version,
        "written_with": data.get("written_with", "") if isinstance(data.get("written_with"), str) else "",
        "scenes": [
            {"scene_id": str(scene.get("scene_id", "")), "name": str(scene.get("name", "")),
             "order": scene.get("order", 0) if isinstance(scene.get("order"), (int, float)) else 0}
            for scene in data.get("scenes", []) if isinstance(scene, dict)
        ],
        "too_new": version > project_storage.CURRENT_FORMAT_VERSION,
        "upgrade": None,
    }
    if not detail["too_new"]:
        # Raises ProjectStorageError for a storage block this version can't load.
        detail["upgrade"] = project_storage.next_edit_upgrade(data)
    return detail


def scan_projects(base_dir: str, *, detail: bool = False) -> tuple[list[dict], list[dict], int]:
    """Every listable project, the ones that could not be read, and how many linked
    folders were skipped because external links are off (counted without following
    the link, so a linked folder that holds no project counts too).

    ``unreadable`` entries are ``{"folder", "reason"}`` with a reason code only.
    ``detail`` adds the Launcher's fields to each entry; with it, a project whose
    storage block cannot be loaded is reported unreadable (``"storage"``) instead.
    """
    results: list[dict] = []
    unreadable: list[dict] = []
    linked_hidden = 0
    if not os.path.isdir(base_dir):
        return results, unreadable, linked_hidden

    base_real = os.path.realpath(base_dir)
    trust_links = external_links.is_enabled()
    for entry in sorted(os.listdir(base_real)):
        entry_path = os.path.join(base_real, entry)
        linked = external_links.is_reparse_child(base_real, entry)
        if linked and not trust_links:
            logger.warning("Skipping linked project while external links are disabled: %s", entry_path)
            linked_hidden += 1
            continue
        # Trust-on paths retain the scan-root anchor plus the lexical entry name. A
        # realpath here would turn a junction-backed project into its external target
        # and break the single-root resolver family used by routes and nodes.
        resolved_entry = os.path.abspath(entry_path) if trust_links else os.path.realpath(entry_path)
        if not path_within(base_real, resolved_entry):
            logger.warning("Skipping project entry outside base directory: %s", entry_path)
            continue
        project_file = os.path.join(resolved_entry, "project.json")
        if os.path.isdir(resolved_entry) and os.path.isfile(project_file):
            try:
                with _project_write_lock(resolved_entry):
                    data = _read_project_json(project_file)
                if not isinstance(data, dict):
                    raise TypeError("project.json is not an object")
                scenes = data.get("scenes", [])
                assets = data.get("assets", [])
                # Backward compat: count clips from old flat format or from scenes
                clip_count = len(data.get("clips", []))
                if not clip_count:
                    clip_count = sum(len(s.get("clips", [])) for s in scenes)
                item = {
                    "project_id": data.get("project_id", ""),
                    "name": data.get("name", entry),
                    "path": resolved_entry,
                    "linked": linked,
                    "fps": data.get("fps", 24.0),
                    "resolution": data.get("resolution", [1280, 720]),
                    "scene_count": len(scenes),
                    "clip_count": clip_count,
                    "asset_count": len(assets),
                    "modified_at": data.get("modified_at", ""),
                }
            # A project that fails to parse used to fail the whole list with a 500
            # (a non-UTF-8 file, a root that is not an object); now it is reported.
            except (ValueError, OSError, TypeError, AttributeError) as e:
                logger.warning("Skipping invalid project at %s: %s", entry_path, e)
                unreadable.append({"folder": entry, "reason": _unreadable_reason(e), "linked": linked})
                continue
            if detail:
                # Outside the parse guard: a fault in this code must fail loudly, not
                # turn every project into an unreadable tile.
                try:
                    item.update(_project_detail(data))
                except project_storage.ProjectStorageError as e:
                    logger.warning("Project storage at %s can't be loaded: %s", entry_path, e)
                    unreadable.append({"folder": entry, "reason": "storage", "linked": linked})
                    continue
                item["folder"] = entry
            results.append(item)
    return results, unreadable, linked_hidden


def list_projects(base_dir: str) -> list[dict]:
    return scan_projects(base_dir)[0]


def _safe_dirname(name: str) -> str:
    safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in name)
    return safe.strip().replace(" ", "-") or "untitled"
