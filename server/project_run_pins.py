"""Run pins: the exact ``project.json`` a queued run reads (Run Marks the Cutoff, Phase 2).

A pin is a hard link to the project's root, or a byte copy where the volume cannot link,
in ``state/pins/``. ``project.json`` is only ever replaced, never written in place, by
the pack's writers, so a link keeps one complete committed root however many saves
follow. The component collector protects every component any pin names
(`pinned_names`), whichever process made it.

**No lock and no index (plan C1).** A pin is taken without the project lock. Each file
belongs to the process named in it: only that process deletes it, or a reclaimer that
has proved the process dead by taking its liveness lock. Why no lock is needed: a link
is always one complete committed root. A pin of the current root is protected by the
root's own references. A pin of an older root was linked before that root was replaced,
so before any sweep that could drop its components took the commit lock, and that sweep
lists it. A copy starts its ``.part`` before it reads the root, and a ``.part`` stops all
collection, so the same holds for copies.

Files, names of about 40 characters:

* ``l-<incarnation>-<g>.lock``: the liveness lock, held while this process has pins in
  the project, deleted after the last one. ``g`` goes up each time, so a name is never
  reused.
* ``p-<incarnation>-<g>-<unix ms>-<n>.json``: a pin.
* ``p-….part``: a copy being written.

Pins last a process lifetime: ComfyUI's queue does not survive a restart. Equal states
share one pin within a process, proved by ``os.path.samestat`` with a non-zero inode (a
held link keeps its inode alive, so the number cannot be reused). Copies are not shared.

**Kept pins** (Jobs, feature break Plan D) are the exception to the process lifetime: a
job of the Sonder App waits across restarts, so its pin must too. Same name shape, with
the job list's id in place of the incarnation and the Generate's number in place of
``g``, and no liveness lock: ``p-<list id>-<number>-<unix ms>-<n>.json``. Sonder 0.10.2
and older protect such a file like any pin and reclaim it only after 30 days. `keep`
makes one from a run pin, `drop` deletes it, and `take_kept` makes an ordinary run pin
from it when the job runs. Only the job list says whether one is still needed
(`set_job_list`); without a loaded list, none of its files is touched.

Nothing here takes the project lock or calls a project writer. Reclaiming runs on the
storage maintenance worker (`sweep`); everything else on the run pin worker.
"""
import atexit
import itertools
import json
import logging
import os
import re
import secrets
import stat
import threading
import time

from . import project_commit_journal
from .path_security import project_state_root
from .project_file_lock import CONTENDED, HELD, ProjectFileLock

logger = logging.getLogger("sonder_editor")

PINS_DIRNAME = "pins"
# This process. A pin or lock named with another incarnation belongs to another
# process, or to this server before a restart.
INCARNATION = secrets.token_hex(6)
MAX_PINS = 256  # distinct files per project per process
# Where the filesystem has no locks, a process cannot be proved dead: its pins go only
# after this long, counted from the time in the name.
NO_LOCKS_RECLAIM_SECONDS = 30 * 24 * 60 * 60

_PIN_NAME = re.compile(r"p-([0-9a-f]{12})-([0-9]+)-([0-9]+)-([0-9]+)\.(json|part)")
_LOCK_NAME = re.compile(r"l-([0-9a-f]{12})-([0-9]+)\.lock")

# An indexer, antivirus or a peer's reader can hold a file for a moment.
_READ_RETRY_DELAYS = (0.015, 0.035, 0.075, None)
# The bounded retry `atomic_io.atomic_replace` uses (about 375 ms at worst).
_RENAME_RETRY_DELAYS = (0.025, 0.05, 0.1, 0.2, None)
_LOCK_ATTEMPTS = 8
# Whether a file's name can be removed or replaced while another handle has it open.
# Windows refuses it (no FILE_SHARE_DELETE), so there a lock file cannot change under
# its owner, and the lock files are deleted after the lock is let go; on POSIX they are
# deleted while it is held, and the owner checks its handle is still the named file.
_NAMES_SWAP_UNDER_HANDLES = os.name != "nt"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
# This server's job list (`job_store.JobStore`), or None. Its ``list_id`` is "" while it
# is not loaded; ``where(name)`` is the project folder a kept pin still belongs to, ""
# when nobody needs it, None when the list cannot say.
_JOB_LIST = [None]


class PinError(Exception):
    """A run pin could not be taken or read. ``code`` says why; the text never holds a path.

    Codes: ``no_project`` (no root to pin), ``unavailable`` (``state/pins`` cannot be made
    or used), ``lock_failed`` (no liveness lock), ``too_many`` (the per-project cap),
    ``copy_failed`` (neither a link nor a copy could be made), ``released`` (this process
    no longer holds the pin), ``missing`` (its file is gone), ``changed`` (its bytes were
    changed in place).

    Not a `ValueError`, `OSError` or `RuntimeError`, for the reasons
    `project_storage.ProjectStorageError` gives: none of those handlers may claim it.
    """

    def __init__(self, code):
        self.code = code
        super().__init__(f"run pin {code}")


class RunPin:
    """One pin file. Immutable; copying a model that carries it keeps the same object."""

    __slots__ = ("project_key", "name", "path", "linked", "size", "mtime_ns", "root", "_stat")

    def __init__(self, project_key, name, path, linked, info, root=None):
        self.project_key = project_key
        self.name = name
        self.path = path
        self.linked = linked
        self.size = info.st_size
        self.mtime_ns = info.st_mtime_ns
        # The root it holds (`project_commit_journal.Identity`): its own file for a link,
        # the file it was read from for a copy, None when that changed under the read.
        self.root = root
        self._stat = info

    def __deepcopy__(self, memo):
        return self

    def __copy__(self):
        return self

    def __repr__(self):
        return f"RunPin({self.name!r}, linked={self.linked})"


class _Project:
    """This process's pins in one project. Every field is guarded by ``lock``."""

    def __init__(self, key, pins_dir):
        self.lock = threading.Lock()
        self.key = key
        self.pins_dir = pins_dir
        self.group = None  # g while this process holds (or, without locks, owns) a liveness file
        self.lock_name = None
        self.lock_handle = None  # None when the filesystem has no locks
        self.pins = {}  # file name -> RunPin
        self.owners = {}  # file name -> set of owners
        self.by_owner = {}  # owner -> file name
        self.doomed = set()  # released files whose delete failed; retried


_PROJECTS = {}
_PROJECTS_GUARD = threading.Lock()
_GROUPS = itertools.count(1)
_SEQUENCE = itertools.count(1)
_NO_LOCKS_WARNED = set()


def _off_loop():
    """The project write lock's own check (armed in the tests): file work here can block."""
    from .project_manager import _assert_lock_off_loop
    _assert_lock_off_loop()


def _folder_state(pins_dir):
    """``"ok"``, ``"missing"`` (nothing there), ``"file"`` (a regular file where the
    folder would be: it can hold no pins) or ``"bad"``: a symlink, junction or other
    reparse point, or a folder that resolves outside the state folder. Pins are never
    written, read or deleted through a ``"bad"`` one."""
    try:
        info = os.lstat(pins_dir)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "bad"
    if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        return "file"
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        return "bad"
    try:
        real = os.path.normcase(os.path.realpath(pins_dir))
        expected = os.path.normcase(os.path.join(os.path.realpath(os.path.dirname(pins_dir)), PINS_DIRNAME))
    except OSError:
        return "bad"
    return "ok" if real == expected else "bad"


def _project_key(project_dir):
    try:
        return os.path.normcase(os.path.realpath(project_dir))
    except OSError:
        return os.path.normcase(os.path.abspath(project_dir))


def pins_dir_of(project_dir):
    """``state/pins`` of a project, or "" when its state folder is not contained."""
    root = project_state_root(project_dir)
    return os.path.join(root, PINS_DIRNAME) if root else ""


def _state(project_dir, *, create=True):
    key = _project_key(project_dir)
    with _PROJECTS_GUARD:
        state = _PROJECTS.get(key)
        if state is None and create:
            pins_dir = pins_dir_of(project_dir)
            if not pins_dir:
                raise PinError("unavailable")
            state = _PROJECTS[key] = _Project(key, pins_dir)
        return state


def take(project_dir, owner):
    """The pin ``owner`` holds in ``project_dir``, taking one of the current root.

    Idempotent per owner: an owner that already holds a pin in this project gets that
    pin back, whatever the root is now. Raises `PinError`. Blocks on file I/O (a copy
    can take a few hundred ms on a hard disk): never call it on the event loop, or while
    holding a lock other threads need, such as ``sdk_runs._LOCK``.
    """
    _off_loop()
    state = _state(project_dir)
    with state.lock:
        name = state.by_owner.get(owner)
        if name is not None:
            return state.pins[name]
        root = os.path.join(project_dir, "project.json")
        try:
            root_info = os.stat(root)
        except OSError:
            raise PinError("no_project") from None
        return _take_of(state, root, root_info, owner)


def _take_of(state, source, info, owner):
    """``owner``'s pin of the file ``source``, shared with an equal one. Caller holds
    ``state.lock``."""
    pin = _reusable(state, info)
    if pin is None:
        if len(state.pins) >= MAX_PINS:
            raise PinError("too_many")
        try:
            _ensure_lock(state)
            pin = _create(state, source)
        except BaseException:
            _settle(state)  # a liveness lock taken for nothing is let go
            raise
        state.pins[pin.name] = pin
        state.owners[pin.name] = set()
    state.owners[pin.name].add(owner)
    state.by_owner[owner] = pin.name
    return pin


def release(project_dir, owner):
    """Drop ``owner``'s pin in ``project_dir``; the file goes after its last owner.
    Returns whether ``owner`` held one. Never raises for a file that cannot be deleted
    yet: it is retried on the next release or sweep. Blocks like `take` (it waits for a
    take in progress in the same project): never on the event loop or under a lock
    other threads need."""
    _off_loop()
    state = _state(project_dir, create=False)
    if state is None:
        return False
    with state.lock:
        name = state.by_owner.pop(owner, None)
        if name is None:
            return False
        owners = state.owners[name]
        owners.discard(owner)
        if not owners:
            del state.owners[name]
            del state.pins[name]
            state.doomed.add(name)
        _settle(state)
    _request_maintenance(project_dir)
    return True


def held(project_dir, pin):
    """Whether ``pin`` is a pin this process still holds in ``project_dir``."""
    state = _state(project_dir, create=False)
    if state is None or not isinstance(pin, RunPin) or pin.project_key != state.key:
        return False
    with state.lock:
        return state.pins.get(pin.name) is pin


def check(project_dir, pin):
    """Raise `PinError` unless ``pin`` is held here and its file is as it was taken.

    A size or ``mtime_ns`` that differs from the record means something wrote the linked
    root in place (a text editor): the pin no longer holds the state it was taken of.
    """
    if not held(project_dir, pin):
        raise PinError("released")
    try:
        info = os.lstat(pin.path)
    except OSError:
        raise PinError("missing") from None
    if not stat.S_ISREG(info.st_mode) or (info.st_size, info.st_mtime_ns) != (pin.size, pin.mtime_ns):
        raise PinError("changed")


def owners(project_dir):
    """``{file name: owner count}`` of this process's pins in ``project_dir`` (diagnostics)."""
    state = _state(project_dir, create=False)
    if state is None:
        return {}
    with state.lock:
        return {name: len(found) for name, found in state.owners.items()}


# ---------------------------------------------------------------------------
# Kept pins (a job's timeline)
# ---------------------------------------------------------------------------

def set_job_list(job_list):
    """The job list this server keeps pins for, loaded or not (None: it has none)."""
    _JOB_LIST[0] = job_list


def new_kept_name(list_id, number):
    """A file name for a kept pin of Generate ``number``. Made before the file, so the
    list can protect it first."""
    name = f"p-{list_id}-{int(number)}-{int(time.time() * 1000)}-{next(_SEQUENCE)}.json"
    if kept_name_parts(name) is None:
        raise ValueError("not a job list id")
    return name


def kept_name_parts(name):
    """``(list id, Generate number)`` of a kept pin's name, or None. Checked before any
    use of a name that was read from a file."""
    match = _PIN_NAME.fullmatch(name) if isinstance(name, str) else None
    return (match.group(1), int(match.group(2))) if match and match.group(5) == "json" else None


def keep(project_dir, pin, name):
    """Keep the run pin ``pin``, still held here, as ``name``: ``{name, size, mtime_ns}``.

    A hard link, or a copy where links do not work. The run pin protects its components
    until this returns, the kept file from then on. A name is used once. Raises `PinError`.
    """
    _off_loop()
    if kept_name_parts(name) is None:
        raise PinError("unavailable")
    state = _state(project_dir)
    with state.lock:
        if not isinstance(pin, RunPin) or state.pins.get(pin.name) is not pin:
            raise PinError("released")
        if _folder_state(state.pins_dir) != "ok":
            raise PinError("unavailable")
        source = _regular(pin.path)
        if (source.st_size, source.st_mtime_ns) != (pin.size, pin.mtime_ns):
            raise PinError("changed")
        path = os.path.join(state.pins_dir, name)
        try:
            os.link(pin.path, path)
        except FileExistsError:
            raise PinError("copy_failed") from None
        except OSError:
            _copy(state, pin.path, name[:-len("json")] + "part", path)
        info = _regular(path)
        return {"name": name, "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def drop(project_dir, name):
    """Delete a kept pin nobody needs any more. Returns whether it is gone; one that
    cannot be deleted yet goes with a later `sweep`."""
    _off_loop()
    if kept_name_parts(name) is None or not pins_dir_of(project_dir):
        return False
    state = _state(project_dir)
    with state.lock:
        folder = _folder_state(state.pins_dir)
        if folder != "ok":
            return folder == "missing"
        gone = _remove(state.pins_dir, name)
    _request_maintenance(project_dir)
    return gone


def take_kept(project_dir, owner, kept):
    """``owner``'s run pin of the kept pin ``kept`` (`keep`'s answer): `take`, but of the
    project as it was kept, never of the current root. ``missing`` when the file is
    gone, ``changed`` when it is not the file that was kept. The run pin is a file of
    its own: dropping the kept one meanwhile does not touch the run."""
    _off_loop()
    name = kept.get("name") if isinstance(kept, dict) else None
    if kept_name_parts(name) is None:
        raise PinError("missing")
    state = _state(project_dir)
    with state.lock:
        held_name = state.by_owner.get(owner)
        if held_name is not None:
            return state.pins[held_name]
        folder = _folder_state(state.pins_dir)
        if folder != "ok":
            raise PinError("missing" if folder == "missing" else "unavailable")
        path = os.path.join(state.pins_dir, name)
        info = _regular(path)
        if (info.st_size, info.st_mtime_ns) != (kept.get("size"), kept.get("mtime_ns")):
            raise PinError("changed")
        try:
            return _take_of(state, path, info, owner)
        except PinError as exc:
            raise PinError("missing" if exc.code == "no_project" else exc.code) from None


def _regular(path):
    """``lstat`` of a pin file, or `PinError`: ``missing``, or ``unavailable`` when it
    cannot be looked at right now, which does not say that it is gone."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        raise PinError("missing") from None
    except OSError:
        raise PinError("unavailable") from None
    if not stat.S_ISREG(info.st_mode):
        raise PinError("missing")
    return info


# ---------------------------------------------------------------------------
# Taking a pin
# ---------------------------------------------------------------------------

def _reusable(state, root_info):
    if not root_info.st_ino:
        return None  # no file identity on this filesystem: nothing can prove equality
    for pin in state.pins.values():
        if not pin.linked or not os.path.samestat(pin._stat, root_info):
            continue
        try:
            info = os.lstat(pin.path)  # still there, and still that file
        except OSError:
            continue
        if (os.path.samestat(info, root_info)
                and (pin.size, pin.mtime_ns) == (info.st_size, info.st_mtime_ns)
                == (root_info.st_size, root_info.st_mtime_ns)):
            return pin
    return None


def _ensure_lock(state):
    """Hold a fresh liveness lock in ``state.pins_dir``. Caller holds ``state.lock``."""
    if state.group is not None:
        return
    try:
        os.makedirs(state.pins_dir, exist_ok=True)
    except OSError:
        raise PinError("unavailable") from None
    if _folder_state(state.pins_dir) != "ok":
        raise PinError("unavailable")  # a file, link or junction where the folder should be
    for _ in range(_LOCK_ATTEMPTS):
        group = next(_GROUPS)
        name = f"l-{INCARNATION}-{group}.lock"
        lock = ProjectFileLock(state.pins_dir, name)
        try:
            outcome = lock.try_acquire()
        except OSError:
            logger.debug("Could not open a run pin lock in %s", state.pins_dir, exc_info=True)
            raise PinError("lock_failed") from None
        if outcome == CONTENDED:
            continue  # a reclaimer took it between the create and the lock: a new name
        if outcome == HELD:
            if _NAMES_SWAP_UNDER_HANDLES and not lock.holds_path():
                lock.release()  # the name was removed or replaced before the lock: a new name
                continue
            state.lock_handle = lock
        else:
            # No locks here: the pins work, but no other process can prove this one is
            # alive, so they are reclaimed only by age.
            state.lock_handle = None
            if state.key not in _NO_LOCKS_WARNED:
                _NO_LOCKS_WARNED.add(state.key)
                logger.warning(
                    "The filesystem of %s has no file locks: another ComfyUI server cannot tell "
                    "whether this one still uses its run pins, so it keeps them for 30 days.",
                    state.pins_dir)
        state.group = group
        state.lock_name = name
        return
    raise PinError("lock_failed")


def _create(state, root):
    """A new pin file of ``root``. Caller holds ``state.lock`` and the liveness lock."""
    base = f"p-{INCARNATION}-{state.group}-{int(time.time() * 1000)}-{next(_SEQUENCE)}"
    path = os.path.join(state.pins_dir, base + ".json")
    linked = True
    try:
        os.link(root, path)
    except FileNotFoundError:
        if not os.path.exists(root):
            raise PinError("no_project") from None
        linked = False
    except OSError:
        # FAT and exFAT have no links; NTFS allows 1023 per file. Copy instead.
        linked = False
    source = None
    if not linked:
        source = _copy(state, root, base + ".part", path)
    try:
        info = os.lstat(path)
    except OSError:
        state.doomed.add(base + ".json")
        raise PinError("missing") from None
    return RunPin(state.key, base + ".json", path, linked, info,
                  project_commit_journal.identity_of(info) if linked else source)


def _copy(state, root, part_name, path):
    """Copy ``root`` to ``path`` through ``part_name``. The ``.part`` exists before the
    root is read, and any ``.part`` stops collection, so what the copy holds is protected
    from the moment it is read. A ``.part`` that cannot be removed after a failure is
    kept doomed, so the liveness lock stays and the delete is retried (a reclaimer
    removes it if this process dies). Returns the identity of the root it read, or None
    when the root changed meanwhile."""
    part = os.path.join(state.pins_dir, part_name)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(part, flags, 0o666)
    except OSError:
        raise PinError("copy_failed") from None
    try:
        with os.fdopen(fd, "wb") as handle:
            before = _identity(root)
            payload = _read_bytes(root)
            source = before if before is not None and before == _identity(root) else None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _rename(part, path)
    except BaseException as exc:
        if not _remove(state.pins_dir, part_name):
            state.doomed.add(part_name)
        if isinstance(exc, FileNotFoundError) and not os.path.exists(root):
            raise PinError("no_project") from None
        if isinstance(exc, OSError):
            raise PinError("copy_failed") from None
        raise
    return source


def _identity(path):
    try:
        return project_commit_journal.identity_of(os.stat(path))
    except OSError:
        return None


def _rename(source, target):
    """``os.rename`` through a momentary hold on either file (an indexer, antivirus)."""
    for delay in _RENAME_RETRY_DELAYS:
        try:
            os.rename(source, target)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _read_bytes(path):
    for delay in _READ_RETRY_DELAYS:
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


# ---------------------------------------------------------------------------
# Letting go
# ---------------------------------------------------------------------------

def _settle(state):
    """Delete released files, and the liveness lock once nothing of this process is
    left in the folder. Caller holds ``state.lock``."""
    for name in sorted(state.doomed):
        try:
            os.remove(os.path.join(state.pins_dir, name))
        except FileNotFoundError:
            pass
        except OSError:
            continue  # another handle has it open (a peer's collector): retried later
        state.doomed.discard(name)
    if state.pins or state.doomed or state.group is None:
        return
    lock, name = state.lock_handle, state.lock_name
    state.group = state.lock_name = state.lock_handle = None
    # A name left behind is unlocked, so another process's sweep removes it; this one's
    # too (`sweep`).
    _drop_lock_file(state.pins_dir, name, lock)


def _drop_lock_file(pins_dir, name, lock):
    """Let go of ``lock`` (may be None) and delete its file, in the order the platform
    needs: on POSIX the name goes while the lock is held, so no one can lock the file
    under that name afterwards; Windows cannot delete a file its handle holds open.
    Returns whether the file is gone."""
    if _NAMES_SWAP_UNDER_HANDLES:
        gone = _remove(pins_dir, name)
        if lock is not None:
            lock.release()
        return gone
    if lock is not None:
        lock.release()
    return _remove(pins_dir, name)


def _request_maintenance(project_dir):
    from .project_storage_lifecycle import request_maintenance
    request_maintenance(project_dir)


def release_all():
    """Let go of every pin this process holds (process exit)."""
    with _PROJECTS_GUARD:
        states = list(_PROJECTS.values())
    for state in states:
        with state.lock:
            state.doomed.update(state.pins)
            state.pins.clear()
            state.owners.clear()
            state.by_owner.clear()
            _settle(state)


atexit.register(release_all)


# ---------------------------------------------------------------------------
# Reclaiming (the storage maintenance worker)
# ---------------------------------------------------------------------------

def sweep(project_dir, *, now=None):
    """Retry this process's failed deletes and reclaim dead processes' pins.

    A process's pins are reclaimed only when its liveness lock can be taken, whether
    Share Projects Between ComfyUI Servers is on or off (two installs may use one folder
    without it). Where the filesystem has no locks, or a pin has no lock file at all,
    they go only ``NO_LOCKS_RECLAIM_SECONDS`` after the time in their name, which is the
    owner's clock: a peer whose clock is far behind can lose a live pin this way. A
    wrongly reclaimed pin fails its run visibly (`check`) and never reads live. Returns
    the names removed.
    """
    now = time.time() if now is None else now
    state = _state(project_dir, create=False)
    _off_loop()
    if state is not None:
        with state.lock:
            _settle(state)
    pins_dir = state.pins_dir if state is not None else pins_dir_of(project_dir)
    groups = _list_groups(pins_dir)
    if groups is None:
        return []
    job_list = _JOB_LIST[0]
    list_id = job_list.list_id if job_list is not None else ""
    removed = []
    for (incarnation, group), found in sorted(groups.items()):
        if incarnation == INCARNATION:
            removed.extend(_sweep_own(state, pins_dir, group, found))
        elif list_id and incarnation == list_id:
            removed.extend(_sweep_kept(project_dir, job_list, list_id, found["files"]))
        elif found["lock"] is None and job_list is not None and not list_id:
            continue  # it may be a kept pin of this server's own list, not loaded yet
        else:
            removed.extend(_reclaim(pins_dir, incarnation, group, found, now))
    return removed


def _sweep_kept(project_dir, job_list, list_id, names):
    """Delete this server's kept pins that no job needs. Asked again for each file right
    before its delete, under the lock `keep`, `drop` and `take_kept` hold too."""
    state = _state(project_dir)
    removed = []
    for name in names:
        with state.lock:
            whole = name[:-len("part")] + "json" if name.endswith(".part") else name
            owner_dir = job_list.where(whole)
            if owner_dir is None:
                break  # the list was closed meanwhile: it can no longer say
            if owner_dir and not _is_copy_of(os.path.join(state.pins_dir, name), owner_dir, name, state.key):
                continue
            if _remove(state.pins_dir, name):
                removed.append(name)
    return removed


def _is_copy_of(path, owner_dir, name, key):
    """Whether a needed kept pin, found in the project ``key``, is only a copy that came
    with a copied folder: its own project still has it, as another file. A folder that
    was moved or renamed, or a drive that is away, does not prove that."""
    if _project_key(owner_dir) == key:
        return False
    original = pins_dir_of(owner_dir)
    try:
        here, there = os.lstat(path), os.lstat(os.path.join(original, name)) if original else None
    except OSError:
        return False
    return bool(there is not None and here.st_ino and there.st_ino and not os.path.samestat(here, there))


def _list_groups(pins_dir):
    """``{(incarnation, g): {"lock": name or None, "files": [names]}}``, or None."""
    if not pins_dir or _folder_state(pins_dir) != "ok":
        return None
    try:
        with os.scandir(pins_dir) as entries:
            names = [entry.name for entry in entries]
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        logger.debug("Could not list the run pins in %s", pins_dir, exc_info=True)
        return None
    groups = {}
    for name in names:
        match = _LOCK_NAME.fullmatch(name)
        if match:
            groups.setdefault((match.group(1), int(match.group(2))), {"lock": None, "files": []})["lock"] = name
            continue
        match = _PIN_NAME.fullmatch(name)
        if match:
            groups.setdefault((match.group(1), int(match.group(2))), {"lock": None, "files": []})["files"].append(name)
    return groups


def _sweep_own(state, pins_dir, group, found):
    """This process's files it does not track: a liveness file left by a failed delete,
    or pins and a lock copied with the project folder while it held them (the copy is
    another project to this process)."""
    if state is None:
        return _remove_group(pins_dir, found)
    with state.lock:
        if state.group == group:
            return []  # in use; its doomed files are retried by `_settle`
        return _remove_group(pins_dir, found)


def _remove_group(pins_dir, found):
    removed = [name for name in found["files"] if _remove(pins_dir, name)]
    if (found["lock"] is not None and len(removed) == len(found["files"])
            and _remove(pins_dir, found["lock"])):
        removed.append(found["lock"])
    return removed


def _reclaim(pins_dir, incarnation, group, found, now):
    if found["lock"] is not None:
        lock = ProjectFileLock(pins_dir, found["lock"], create=False)
        try:
            outcome = lock.try_acquire()
        except FileNotFoundError:
            outcome = None  # its owner just let it go; judged by age below
        except OSError:
            return []  # cannot tell
        if outcome == CONTENDED:
            return []  # alive
        if outcome == HELD:
            try:
                # Listed again under the lock: nothing the dead owner made is missed.
                files = _list_groups(pins_dir) or {}
                names = files.get((incarnation, group), {"files": []})["files"]
                removed = [name for name in names if _remove(pins_dir, name)]
            except BaseException:
                lock.release()
                raise
            if len(removed) == len(names):
                if _drop_lock_file(pins_dir, found["lock"], lock):
                    removed.append(found["lock"])
            else:
                lock.release()  # the file stays, so a later sweep takes it again
            return removed
    # No locks on this filesystem, or no lock file: only age.
    removed = []
    for name in found["files"]:
        born = int(_PIN_NAME.fullmatch(name).group(3)) / 1000
        if born <= now - NO_LOCKS_RECLAIM_SECONDS and _remove(pins_dir, name):
            removed.append(name)
    if found["lock"] is not None and len(removed) == len(found["files"]):
        try:
            old = os.lstat(os.path.join(pins_dir, found["lock"])).st_mtime <= now - NO_LOCKS_RECLAIM_SECONDS
        except OSError:
            old = False
        if old and _remove(pins_dir, found["lock"]):
            removed.append(found["lock"])
    return removed


def _remove(pins_dir, name):
    try:
        os.remove(os.path.join(pins_dir, name))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# What the pins protect (the component collector)
# ---------------------------------------------------------------------------

_NAMES_CACHE = {}  # (pins folder key, file name) -> ((size, mtime_ns), frozenset of names)
_NAMES_CACHE_LOCK = threading.Lock()


def pinned_names(project_dir):
    """Every component file name any pin in ``state/pins`` names, from any process.

    Raises `project_storage.ProjectStorageError` when that cannot be known: a pin that
    cannot be read, or any ``.part`` (a copy being written, or left by a dead process
    until it is reclaimed). The collector then deletes nothing. A pin that vanishes
    during the scan was released. Parsed sets are cached per file: a name is never
    reused, a file's identity is not reused while one of its links is listed, and its
    size and ``mtime_ns`` catch an in-place edit. Call it once before taking the project
    lock (`project_storage.collect_unreferenced_components` does), so the first parse of
    a new pin, about 150 ms for a 13 MB root, does not run under it.
    """
    from .project_storage import ProjectStorageError, document_names, storage_of
    pins_dir = pins_dir_of(project_dir)
    if not pins_dir:
        raise ProjectStorageError("Run pin folder is not contained")
    folder_state = _folder_state(pins_dir)
    if folder_state in ("missing", "file"):
        return set()  # no pin was ever taken, or a file sits where the folder would be
    if folder_state != "ok":
        raise ProjectStorageError("Run pin folder is a link or a junction")
    try:
        with os.scandir(pins_dir) as scan:
            entries = list(scan)
    except (FileNotFoundError, NotADirectoryError):
        return set()  # no pin was ever taken, or a file sits where the folder would be
    except OSError as exc:
        raise ProjectStorageError("Run pins cannot be listed") from exc
    folder = _project_key(pins_dir)
    names, seen = set(), set()
    for entry in entries:
        match = _PIN_NAME.fullmatch(entry.name)
        if not match:
            continue
        if match.group(5) == "part":
            raise ProjectStorageError("A run pin is being copied")
        try:
            # Not the listing's own copy: on NTFS a directory entry's size and time can lag
            # behind a write made through another link of the same file.
            info = os.stat(entry.path, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ProjectStorageError("A run pin cannot be read") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ProjectStorageError("A run pin is not a regular file")
        stamp = (info.st_size, info.st_mtime_ns)
        # All links of one file share one parse: a peer's pin of the same root is free.
        key = (folder, "inode", info.st_dev, info.st_ino) if info.st_ino else (folder, entry.name)
        seen.add(key)
        with _NAMES_CACHE_LOCK:
            cached = _NAMES_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            names |= cached[1]
            continue
        try:
            raw = _read_bytes(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ProjectStorageError("A run pin cannot be read") from exc
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ProjectStorageError("A run pin is not valid JSON") from exc
        if not isinstance(data, dict):
            raise ProjectStorageError("A run pin is not a project")
        storage = storage_of(data)
        found = frozenset(document_names(project_dir, storage)) if storage else frozenset()
        with _NAMES_CACHE_LOCK:
            _NAMES_CACHE[key] = (stamp, found)
        names |= found
    with _NAMES_CACHE_LOCK:
        for key in [key for key in _NAMES_CACHE if key[0] == folder and key not in seen]:
            del _NAMES_CACHE[key]
    return names
