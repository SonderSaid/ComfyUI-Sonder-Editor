"""Immutable payload storage; project_manager owns the lock and commit point."""

import contextlib
import copy
import errno
import hashlib
import json
import logging
import math
import os
import re
import stat
import time
import uuid

from .atomic_io import atomic_replace
from .json_text import dumps_utf8
from .path_security import project_state_path, project_state_root

logger = logging.getLogger("sonder_editor")

# What a component file can be called, in either spelling. Anything else in ``state/``
# (backups, temporaries, the retention file) is not a component and is never swept.
_COMPONENT_FILE = re.compile(
    r"(?:(?:prompt_history|history_entry|(?:queue|provenance)_[0-9a-f]{64})-)?[0-9a-f]{64}\.json")

# How long a component stays after a sweep first finds it unreferenced. Another process
# can hold a model that still names it, and in-process leases cannot be seen from here.
# A reader that holds one for longer fails closed when it opens it.
COMPONENT_RETENTION_SECONDS = 24 * 60 * 60
RETENTION_FILENAME = "retention.json"

FROZEN_JOB_FIELDS = (
    "prompt_sections", "compiled_prompt_context", "reference_input_snapshots",
    "minimax_h3_setup_snapshot", "reference_item_snapshots", "guide_frame_snapshots",
    "driver_clip_snapshots", "reference_lane_configs", "reference_lane_recipes",
    "driver_lane_configs",
)

INLINE_GENERATION_PARAM_KEYS = frozenset((
    "save_preset", "codec", "pix_fmt", "color_managed", "color_space", "color_range",
    "fps", "selection_start", "scene_id",
))

# Provenance a generated asset keeps alone, in its cold component (Hardening
# Phase 10): never in a clip's inline `generation_params`/`take_metadata`.
# Mirrors controls_snapshot.FULL_TEXT_KEY and MODES_DISPLAY_TYPE (parity-tested).
ASSET_ONLY_PARAM_KEYS = frozenset(("controls_text",))
ASSET_ONLY_SECTION_TYPES = frozenset(("modes",))


def take_copy_params(params):
    """``params`` without the asset-only provenance, for a clip's inline copies.

    Returns new containers where something is removed and never changes its
    input: a take's asset and its clip share nested objects through shallow
    copies, and the asset must keep both.
    """
    if not isinstance(params, dict):
        return params
    out = params
    if any(key in params for key in ASSET_ONLY_PARAM_KEYS):
        out = {key: value for key, value in params.items() if key not in ASSET_ONLY_PARAM_KEYS}
    export = out.get("editor_export")
    tracked = export.get("tracked_metadata") if isinstance(export, dict) else None
    if isinstance(tracked, list) and any(isinstance(section, dict)
                                         and section.get("display_type") in ASSET_ONLY_SECTION_TYPES
                                         for section in tracked):
        out = dict(out) if out is params else out
        out["editor_export"] = {**export, "tracked_metadata": [
            section for section in tracked
            if not (isinstance(section, dict) and section.get("display_type") in ASSET_ONLY_SECTION_TYPES)]}
    return out

# Storage formats this version reads, and the one a split save writes. A project
# without a ``storage`` block is the legacy single-document layout (reported as 0).
READABLE_FORMAT_VERSIONS = (1, 2, 3)
CURRENT_FORMAT_VERSION = 3
# The first Sonder release that reads each format (from the git tags). The Launcher
# names it when an edit would upgrade a project past what older versions can open.
FORMAT_FIRST_RELEASE = {1: "0.4.0", 2: "0.4.0", 3: "0.6.0"}


def stored_format_version(data):
    """The project's storage format from its raw document: 0 for legacy, else the
    stored number, which may be one this version cannot read. -1 when malformed."""
    if not isinstance(data, dict) or "storage" not in data:
        return 0
    storage = data["storage"]
    version = storage.get("format_version") if isinstance(storage, dict) else None
    return version if type(version) is int and version > 0 else -1


def _has_inline_payloads(data):
    has_history = isinstance(data.get("metadata"), dict) and "prompt_history" in data["metadata"]
    has_provenance = any(asset.get("generation_params") for asset in data.get("assets", []))
    return has_history or bool(data.get("generation_queue")) or has_provenance


def saved_format_version(old, data, staged_names, bump_modified_at, new_project=False):
    """The storage format a save writes, or None when a legacy document stays legacy.

    The one authority for when a save upgrades a project's format: ``assemble_for_save``
    decides migration with it, and ``next_edit_upgrade`` predicts from it. ``old`` is
    the on-disk ``storage_of`` result, ``staged_names`` the components the save stages.
    ``new_project`` is the save that creates the project (no ``project.json`` yet): it
    is written at the current format, so a new project never reports a legacy
    upgrade. Existing legacy projects are never rewritten at rest.
    """
    if old is None and new_project:
        return CURRENT_FORMAT_VERSION
    if old is None:
        migrates = bump_modified_at and (bool(staged_names) or _has_inline_payloads(data))
        return CURRENT_FORMAT_VERSION if migrates else None
    version = old["format_version"]
    if staged_names:
        version = max(version, 2)
    if old["format_version"] == 2 and bump_modified_at:
        version = 3
    return version


def next_edit_upgrade(data):
    """What the next authoring edit would do to this project's storage format.

    ``{"from", "to", "when"}``, None when no edit changes the format. ``when`` is:

    - ``"edit"``: any edit that saves;
    - ``"generation"``: a legacy project, on the first edit that records prompt
      history (applying a prompt) or stores a generated take or queue job;
    - ``"prompt_history"``: format 1, only on an edit that records prompt history.

    Raises ``ProjectStorageError`` for a format this version cannot read.
    """
    old = storage_of(data)
    current = old["format_version"] if old else 0
    for when, staged in (("edit", ()), ("prompt_history", ("prompt_history",))):
        target = saved_format_version(old, data, staged, True)
        if target is not None and target != current:
            if when == "prompt_history" and old is None:
                when = "generation"
            return {"from": current, "to": target, "when": when}
    return None


def asset_component_name(asset_id):
    return "provenance_" + hashlib.sha256(str(asset_id).encode("utf-8")).hexdigest()


def has_generation_provenance(asset):
    return bool(getattr(asset, "_generation_descriptor", None)
                or (asset.generation_params_for_storage if hasattr(asset, "generation_params_for_storage")
                    else getattr(asset, "generation_params", None)))


def generation_summary(params):
    export = params.get("editor_export", {})
    flag = export.get("has_embedded_workflow") if isinstance(export, dict) else None
    summary = {"has_embedded_workflow": flag if isinstance(flag, bool) else None}
    # An output added from a View (Add to Gallery): its origin key, so a repeat add is
    # found without hydrating (`output_assets`). Absent on every other asset.
    origin = params.get("output_origin")
    key = origin.get("key") if isinstance(origin, dict) else None
    if isinstance(key, str) and key:
        summary["output_origin_key"] = key
    return summary


def provenance_revision(params, summary, descriptor=None):
    return hashlib.sha256(dumps_utf8([descriptor["sha256"] if descriptor else params, summary],
        sort_keys=True).encode("utf-8")).hexdigest()


def attach_asset_descriptors(project, data):
    storage = storage_of(data)
    if not storage or "assets" not in storage.get("partitions", []):
        return
    raw_assets = {item.get("asset_id"): item for item in data.get("assets", [])}
    for asset in project.assets:
        raw = raw_assets.get(asset.asset_id, {})
        asset._generation_base_known = True
        asset._generation_summary = copy.deepcopy(raw.get("generation_summary", {}))
        descriptor = storage["components"].get(asset_component_name(asset.asset_id))
        if descriptor is None:
            asset._generation_original = copy.deepcopy(asset.generation_params_for_storage)
            continue
        asset._generation_descriptor = copy.deepcopy(descriptor)
        asset._generation_project_dir = project.project_dir
        asset._generation_unhydrated = True
        asset._generation_projection = asset.generation_params_for_storage
        asset._generation_inline_original = copy.deepcopy(asset.generation_params_for_storage)


def hydrate_asset(asset):
    if not getattr(asset, "_generation_unhydrated", False):
        return asset
    from .project_manager import _project_write_lock
    project_dir = asset._generation_project_dir
    with _project_write_lock(project_dir):
        if not getattr(asset, "_generation_unhydrated", False):
            return asset
        cold = read_component(project_dir, asset_component_name(asset.asset_id), asset._generation_descriptor)
        check_provenance_payload(asset.asset_id, cold)
        full = {**cold, **asset.generation_params_for_storage}
        object.__setattr__(asset, "generation_params", full)
        asset._generation_original = copy.deepcopy(full)
        asset._generation_unhydrated = False
    return asset


def check_provenance_payload(asset_id, cold):
    if not isinstance(cold, dict) or any(key in INLINE_GENERATION_PARAM_KEYS for key in cold):
        raise ProjectStorageError(f"Asset {asset_id}: invalid provenance partition")


def check_queue_payload(job_id, payload):
    if not isinstance(payload, dict) or any(field not in payload for field in FROZEN_JOB_FIELDS):
        raise ProjectStorageError(f"Queue {job_id}: incomplete frozen snapshot")


def job_component_name(job_id):
    return "queue_" + hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()


class UnhydratedJobPayload:
    def _refuse(self, *args, **kwargs):
        raise ProjectStorageError("Queue snapshot must be hydrated by job id before use")
    __bool__ = __iter__ = __len__ = __getitem__ = _refuse
    get = items = keys = values = _refuse


def attach_job_descriptors(project, data):
    storage = storage_of(data)
    if not storage or "queue" not in storage.get("partitions", []):
        return
    for job in project.generation_queue:
        descriptor = storage["components"][job_component_name(job.job_id)]
        job._frozen_descriptor = copy.deepcopy(descriptor)
        job._frozen_unhydrated = True
        for field in FROZEN_JOB_FIELDS:
            setattr(job, field, UnhydratedJobPayload())


def hydrate_job(project, job):
    if job is None or not getattr(job, "_frozen_unhydrated", False):
        return job
    from .project_manager import _project_write_lock
    with _project_write_lock(project.project_dir):
        payload = read_component(project.project_dir, job_component_name(job.job_id), job._frozen_descriptor)
    check_queue_payload(job.job_id, payload)
    for field in FROZEN_JOB_FIELDS:
        setattr(job, field, copy.deepcopy(payload[field]))
    job._frozen_original = payload
    job._frozen_unhydrated = False
    return job


def resolve_queue_job(project, job_id):
    return hydrate_job(project, next((job for job in project.generation_queue
                                     if job.job_id == job_id), None))


def execution_queue_job(project):
    """The queue job this run's Editor rendered (peek or consume), for its bridges.

    The Editor hands it over in ``_execution_context["_queue_job"]`` beside
    ``queue_job_ref_id``; a bridge never looks it up again (Run cutoff Phase 2,
    contract 6). Without the hand-over (a context built elsewhere, an older Editor
    result), an unpinned project falls back to finding the job by id, and a job not
    found means no job (the scene's inputs, as before). A pinned project never falls
    back: its job must be the record the run read, so a missing one is an error.
    """
    context = getattr(project, "_execution_context", None)
    context = context if isinstance(context, dict) else {}
    job_id = str(context.get("queue_job_ref_id", "") or "")
    if not job_id:
        return None
    job = context.get("_queue_job")
    if job is not None and str(getattr(job, "job_id", "") or "") == job_id:
        return hydrate_job(project, job)
    if getattr(project, "_sonder_run_pin", None) is not None:
        raise RuntimeError(f"This run's queued job {job_id} was not handed to its bridges.")
    return resolve_queue_job(project, job_id)


class ProjectStorageError(Exception):
    """A durable component cannot safely be read or published.

    Deliberately NOT a `ValueError`: that is this codebase's de-facto "the client sent
    something malformed" channel, and `except ValueError: _json_error(str(e), 400)`
    claimed this at six route sites, reporting a server-side integrity failure as the
    caller's mistake and rendering a message that can carry an absolute path. Not an
    `OSError` either — the `except OSError as e: _json_error(str(e), 500)` arms beside
    those would keep the disclosure at a new status — and not a `RuntimeError`, where
    `ProjectVersionConflict` already lives. `tests/test_project_storage.py` pins all
    three out.
    """


# What the client is told when one of these escapes a request. Lives here, beside the
# exception, so `routes.py`, `timeline_export.py` and `nodes/editor_node.py` cannot
# drift into three wordings of the same failure.
#
# Redaction is unconditional. Only one raise site interpolates a path today, so a
# policy that redacted conditionally would keep working right up to the moment a new
# raise site added one, and would then fail silently.
#
# The copy promises only what the log always delivers. An earlier wording promised that
# the log "names the component that failed", which is false for the raise sites whose
# message carries no component at all — "Unsupported or malformed project storage
# format", "Project state directory is missing or invalid", and a dozen more.
PROJECT_STORAGE_UNREADABLE_MESSAGE = (
    "This project's stored data could not be read. Details are in the ComfyUI "
    "server log. If a stored part is missing or damaged, Check and repair in the "
    "Launcher may help."
)


def storage_of(data):
    if "storage" not in data:
        # Legacy reader expires only after a breaking release ships an offline
        # inventory scanner and exact-byte rollback tool, with no legacy roots
        # remaining in the maintainer inventory.
        return None
    storage = data["storage"]
    if (not isinstance(storage, dict)
            or type(storage.get("format_version")) is not int
            or storage["format_version"] not in READABLE_FORMAT_VERSIONS
            or not isinstance(storage.get("components"), dict)):
        raise ProjectStorageError("Unsupported or malformed project storage format")
    if "prompt_history" not in storage["components"]:
        raise ProjectStorageError("prompt_history: required component descriptor is missing")
    partitions = storage.get("partitions", [])
    if (not isinstance(partitions, list) or any(part not in {"queue", "assets"} for part in partitions)
            or len(partitions) != len(set(partitions))):
        raise ProjectStorageError("Unsupported or malformed storage partitions")
    if "queue" not in partitions and any(name.startswith("queue_") for name in storage["components"]):
        raise ProjectStorageError("Queue partition declaration is missing")
    if "assets" not in partitions and any(name.startswith("provenance_") for name in storage["components"]):
        raise ProjectStorageError("Asset provenance partition declaration is missing")
    if "assets" not in partitions and any(asset.get("has_frozen_provenance") for asset in data.get("assets", [])):
        raise ProjectStorageError("Asset provenance marker requires its storage partition")
    return storage


def descriptor_path(project_dir, name, descriptor, *, state_root=None):
    if not isinstance(descriptor, dict):
        raise ProjectStorageError(f"{name}: malformed component descriptor")
    digest = descriptor.get("sha256")
    count = descriptor.get("bytes")
    path = descriptor.get("path")
    if (not re.fullmatch(r"prompt_history|history_entry|(?:queue|provenance)_[0-9a-f]{64}", name)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(count) is not int or count < 0
            or path not in (f"state/{digest}.json", f"state/{name}-{digest}.json")):
        raise ProjectStorageError(f"{name}: invalid component path, hash, or byte length")
    # Legacy spelling expires only after the maintainer inventory (including
    # retained manifests) has migrated and every rebase/CAS consumer is
    # path-insensitive, so stale in-process readers no longer need this form.
    if state_root is not None:
        return os.path.join(state_root, path[6:])
    resolved = project_state_path(project_dir, path)
    if not resolved:
        raise ProjectStorageError(f"{name}: component path is not contained")
    return resolved


def _read_component_bytes(project_dir, name, descriptor, *, state_root=None, state_entries=None):
    path = descriptor_path(project_dir, name, descriptor, state_root=state_root)
    if state_entries is not None:
        info = state_entries.get(os.path.basename(path))
        if (info is None or not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ProjectStorageError(f"{name}: missing or non-regular component")
    try:
        with open(path, "rb") as handle:
            payload = handle.read()
    except OSError as exc:
        raise ProjectStorageError(f"{name}: missing or unreadable component: {path}") from exc
    if len(payload) != descriptor["bytes"]:
        raise ProjectStorageError(f"{name}: component byte length mismatch")
    if hashlib.sha256(payload).hexdigest() != descriptor["sha256"]:
        raise ProjectStorageError(f"{name}: component SHA-256 mismatch")
    return payload


def read_component(project_dir, name, descriptor, *, state_root=None, state_entries=None):
    payload = _read_component_bytes(project_dir, name, descriptor,
                                    state_root=state_root, state_entries=state_entries)
    try:
        return json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise ProjectStorageError(f"{name}: component JSON is invalid") from exc


def sync_directory(directory):
    # Python's Windows fsync supports files, not directory handles. Components
    # still fail closed after power loss; do not promise filesystem durability.
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish_bytes(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # A sibling stays on the destination volume without extending its long name.
    # This also serves state/legacy backups; use the destination's own directory.
    tmp = os.path.join(os.path.dirname(path), f"{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp, path)
        sync_directory(os.path.dirname(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def component_relative_path(name, digest, format_version):
    if format_version not in READABLE_FORMAT_VERSIONS:
        raise ProjectStorageError("Unsupported component publication format")
    return f"state/{digest}.json" if format_version == 3 else f"state/{name}-{digest}.json"


def _publish_component_bytes(project_dir, name, payload, *, format_version):
    """One verify-if-exists authority for serialized and byte-exact publication."""
    digest = hashlib.sha256(payload).hexdigest()
    descriptor = {"path": component_relative_path(name, digest, format_version),
                  "sha256": digest, "bytes": len(payload)}
    path = descriptor_path(project_dir, name, descriptor)
    if os.path.exists(path):
        read_component(project_dir, name, descriptor)
    else:
        publish_bytes(path, payload)
    return descriptor


def publish_component(project_dir, name, value, *, format_version=2):
    # Legacy default supports explicit old-format fixtures/tools. Save assembly
    # always supplies the document format; remove with the legacy reader.
    # Strict, like the project writer: durable data never holds a lone surrogate.
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _publish_component_bytes(project_dir, name, payload, format_version=format_version)


def _component_entries(state_root):
    """``{name: stat}`` of the JSON files. A file that vanishes meanwhile is absent.

    Another process's save or sweep can remove a temporary or an unused component while
    this lists: on POSIX ``stat`` is a syscall, and an unrelated file must not fail a load.
    """
    found = {}
    with os.scandir(state_root) as entries:
        for entry in entries:
            if entry.name.endswith(".json"):
                try:
                    found[entry.name] = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
    return found


def validate_storage(project_dir, data):
    storage = storage_of(data)
    if storage is None:
        return
    # All object names are validated single filename components. Resolve the
    # state root once per locked pass, then reject reparse/non-regular children
    # from one directory snapshot; do not re-walk ancestors for every object.
    state_root = project_state_root(project_dir, must_exist=True)
    if not state_root:
        raise ProjectStorageError("Project state directory is missing or invalid")
    state_entries = _component_entries(state_root)
    cache = {}
    def read(name, descriptor):
        path = descriptor_path(project_dir, name, descriptor, state_root=state_root)
        key = (path, descriptor["sha256"], descriptor["bytes"])
        if key not in cache:
            cache[key] = read_component(project_dir, name, descriptor, state_root=state_root, state_entries=state_entries)
        return cache[key]

    for name, descriptor in storage["components"].items():
        if name != "prompt_history" and not re.fullmatch(r"(?:queue|provenance)_[0-9a-f]{64}", name):
            raise ProjectStorageError(f"{name}: unsupported storage component")
        if name == "prompt_history":
            _read_history_component(project_dir, descriptor, storage["format_version"], read=read)
        else:
            read(name, descriptor)
    if "queue" in storage.get("partitions", []):
        for job in data.get("generation_queue", []):
            name = job_component_name(job["job_id"])
            if name not in storage["components"]:
                raise ProjectStorageError(f"Queue {job['job_id']}: required component descriptor is missing")
    else:
        for job in data.get("generation_queue", []):
            if any(field not in job for field in FROZEN_JOB_FIELDS):
                raise ProjectStorageError("Inline queue snapshot is incomplete without a queue partition")
    if "assets" in storage.get("partitions", []):
        for asset in data.get("assets", []):
            if asset.get("has_frozen_provenance"):
                if asset_component_name(asset["asset_id"]) not in storage["components"]:
                    raise ProjectStorageError(f"Asset {asset['asset_id']}: required provenance descriptor is missing")


def _read_history_component(project_dir, descriptor, format_version=None, *, read=None):
    """Read format-1 history or a format-2 index and its immediate entry objects."""
    if read is None:
        read = lambda name, desc: read_component(project_dir, name, desc)
    value = read("prompt_history", descriptor)
    entries = _history_entry_descriptors(value, format_version)
    if entries is None:
        return value, []
    return [read("history_entry", entry) for entry in entries], entries


def _history_entry_descriptors(value, format_version=None):
    """An index's child descriptors, or None for a format-1 history. Reads no child."""
    # Maintainer format-1 projects remain readable until their next history write.
    # Remove this branch only once that inventory has migrated to indexed history.
    if isinstance(value, list) and (format_version or 0) < 2:
        return None
    if (format_version == 1 or not isinstance(value, dict)
            or value.get("kind") != "prompt_history_index"
            or type(value.get("schema_version")) is not int or value["schema_version"] != 1
            or not isinstance(value.get("entries"), list)):
        raise ProjectStorageError("prompt_history: malformed or unsupported history index")
    return value["entries"]


def publish_history(project_dir, history, *, format_version=2):
    if not isinstance(history, list):
        raise ProjectStorageError("prompt_history: expected a history list")
    entries = [publish_component(project_dir, "history_entry", entry, format_version=format_version)
               for entry in history]
    return publish_component(project_dir, "prompt_history", {
        "kind": "prompt_history_index", "schema_version": 1, "entries": entries},
        format_version=format_version)


def _repack_components(project_dir, components):
    """Copy 2→3 after CAS, leaving old bytes and retained manifests untouched."""
    for name, descriptor in list(components.items()):
        if name == "prompt_history":
            index = read_component(project_dir, name, descriptor)
            # Only the index changes content. Preserve unknown index/descriptor
            # fields while replacing paths to byte-exact child publications.
            for child in index["entries"]:
                child.update(_publish_component_bytes(project_dir, "history_entry",
                    _read_component_bytes(project_dir, "history_entry", child), format_version=3))
            replacement = publish_component(project_dir, name, index, format_version=3)
        else:
            replacement = _publish_component_bytes(project_dir, name,
                _read_component_bytes(project_dir, name, descriptor), format_version=3)
        components[name] = {**descriptor, **replacement}


def read_prompt_history(project_or_dir):
    from .project_manager import _project_write_lock, _read_project_json
    if isinstance(project_or_dir, str):
        project_dir = project_or_dir
        with _project_write_lock(project_dir):
            data = _read_project_json(os.path.join(project_dir, "project.json"))
            storage = storage_of(data)
            if storage and "prompt_history" in storage["components"]:
                return _read_history_component(project_dir, storage["components"]["prompt_history"], storage["format_version"])[0]
            return copy.deepcopy(data.get("metadata", {}).get("prompt_history", []))
    project = project_or_dir
    staged = getattr(project, "_staged_components", {})
    if "prompt_history" in staged:
        return copy.deepcopy(staged["prompt_history"][1])
    storage = storage_of(project._raw_data)
    if storage and "prompt_history" in storage["components"]:
        with _project_write_lock(project.project_dir):
            return _read_history_component(project.project_dir, storage["components"]["prompt_history"], storage["format_version"])[0]
    return copy.deepcopy(project.metadata.get("prompt_history", []))


def read_asset_provenance(project_dir, asset_id):
    result = read_asset_provenance_batch(project_dir, [asset_id])
    if asset_id not in result["provenance"]:
        raise FileNotFoundError("Asset not found")
    return {"asset_id": asset_id, "modified_at": result["modified_at"],
            "generation_params": result["provenance"][asset_id]}


def read_asset_provenance_batch(project_dir, asset_ids):
    from .project_manager import _project_write_lock, _read_project_json
    with _project_write_lock(project_dir):
        data = _read_project_json(os.path.join(project_dir, "project.json"))
        storage = storage_of(data)
        wanted = set(asset_ids)
        values, revisions = {}, {}
        for asset in data.get("assets", []):
            asset_id = asset.get("asset_id")
            if asset_id not in wanted:
                continue
            params = copy.deepcopy(asset.get("generation_params", {}))
            descriptor = storage["components"].get(asset_component_name(asset_id)) if storage else None
            if asset.get("has_frozen_provenance") and descriptor is None:
                raise ProjectStorageError(f"Asset {asset_id}: required provenance descriptor is missing")
            summary = {**{key: value for key, value in params.items() if key in INLINE_GENERATION_PARAM_KEYS},
                       **(asset.get("generation_summary", {}) if descriptor else generation_summary(params))}
            revisions[asset_id] = provenance_revision(params, summary, descriptor)
            if descriptor:
                params = {**read_component(project_dir, asset_component_name(asset_id), descriptor), **params}
            values[asset_id] = params
        return {"modified_at": data.get("modified_at", ""), "provenance": values, "revisions": revisions}


def tracked_metadata_value(params):
    """The raw `editor_export.tracked_metadata` value, unfiltered.

    Deliberately not a projection of entries: the gallery's `trackedMetadataEntries`
    (`web/js/shared_asset_gallery.js`) is the one authority for which values count as
    entries, and its registered matchers may read any field of one.
    """
    export = params.get("editor_export") if isinstance(params, dict) else None
    return export.get("tracked_metadata") if isinstance(export, dict) else None


# Blank means only ASCII whitespace, the same on both sides (Python's `strip()` and
# JS's `trim()` disagree on some Unicode characters).
_ASCII_SPACE = " \t\n\r\f\v"


def _nonblank_text(value):
    return value if isinstance(value, str) and value.strip(_ASCII_SPACE) else None


def _controls_kept_text(preview, full):
    """A capped Controls preview's complete text, or ``None``: it must extend the
    preview (minus the marker) and be longer. JS mirror: ``gallery_copy_values.js``
    ``controlsKeptFullText`` (parity-tested)."""
    from .controls_snapshot import TRUNCATED_MARKER
    if not isinstance(preview, str) or not preview.endswith(TRUNCATED_MARKER) or not isinstance(full, str):
        return None
    head = preview[:-len(TRUNCATED_MARKER)]
    return full if len(full) > len(head) and full.startswith(head) else None


def search_sources_value(params):
    """What the gallery's search reads for one asset: ``{"tracked", "sources"}``.

    ``tracked`` is `tracked_metadata_value` unchanged (`tracked:`/`field:` read it).
    ``sources`` is the rest of the user-meaningful text, one ``{source, label, text}``
    per item (plus ``key`` for a Control), for `any:` search: the Sonder prompt,
    Prompt Relay's global text and each segment, each Control's kept full text (only
    where the display would show it: it extends the stored preview; otherwise the
    preview in ``tracked`` stays the text), and the scene name. A generic list, so a
    later source needs no schema change. JS mirror: ``asset_provenance_details.js``
    ``searchValueFromProvenance`` (parity-tested).
    """
    from .controls_snapshot import controls_full_text
    tracked = tracked_metadata_value(params)
    sources = []
    if not isinstance(params, dict):
        return {"tracked": tracked, "sources": sources}
    prompt = _nonblank_text(params.get("prompt"))
    if prompt:
        sources.append({"source": "prompt", "label": "Prompt", "text": prompt})
    relay = params.get("prompt_relay")
    if isinstance(relay, dict):
        text = _nonblank_text(relay.get("global"))
        if text:
            sources.append({"source": "prompt_relay", "label": "Prompt Relay global", "text": text})
        segments = relay.get("segments")
        for index, segment in enumerate(segments if isinstance(segments, list) else []):
            text = _nonblank_text(segment.get("text")) if isinstance(segment, dict) else None
            if text:
                sources.append({"source": "prompt_relay", "label": f"Prompt Relay segment {index + 1}", "text": text})
    for entry in tracked if isinstance(tracked, list) else []:
        if not isinstance(entry, dict) or entry.get("display_type") != "controls":
            continue
        fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        controls = entry.get("controls")
        for control in controls if isinstance(controls, list) else []:
            if not isinstance(control, dict) or not isinstance(control.get("field"), str):
                continue
            binding_id = control.get("binding_id")
            text = _controls_kept_text(fields.get(control["field"]), controls_full_text(params, binding_id))
            if text:
                label = control.get("label")
                sources.append({"source": "controls_text", "key": binding_id,
                                "label": label if isinstance(label, str) and label else control["field"], "text": text})
    export = params.get("editor_export")
    scenes = [params.get("scene_name"), export.get("scene_name") if isinstance(export, dict) else None]
    for name in dict.fromkeys(name for name in scenes if _nonblank_text(name)):
        sources.append({"source": "scene_name", "label": "Scene", "text": name})
    return {"tracked": tracked, "sources": sources}


def read_asset_search_metadata_batch(project_dir, asset_ids):
    """Search projection for one bounded batch of assets.

    Same read, lock and integrity behaviour as `read_asset_provenance_batch`.
    ``tracked_metadata`` is what `tracked:`/`field:` match, unchanged. Each asset's
    other searchable text (`search_sources_value`) rides as ``search_sources[id]``,
    a list whose ``text`` is an index into ``search_texts``, the batch's distinct
    strings: one prompt shared by many takes travels once. An id the document no
    longer holds is absent from `revisions`, which a caller treats as a snapshot
    mismatch.
    """
    result = read_asset_provenance_batch(project_dir, asset_ids)
    tracked, sources, texts, index = {}, {}, [], {}
    for asset_id, params in result["provenance"].items():
        value = search_sources_value(params)
        tracked[asset_id] = value["tracked"]
        rows = []
        for source in value["sources"]:
            text = source["text"]
            if text not in index:
                index[text] = len(texts)
                texts.append(text)
            rows.append({**source, "text": index[text]})
        sources[asset_id] = rows
    return {"modified_at": result["modified_at"], "revisions": result["revisions"],
            "tracked_metadata": tracked, "search_texts": texts, "search_sources": sources}


def stage_prompt_history(project, history):
    storage = storage_of(project._raw_data)
    base = storage["components"].get("prompt_history") if storage else None
    staged = getattr(project, "_staged_components", None)
    if staged is None:
        staged = project._staged_components = {}
    staged["prompt_history"] = (copy.deepcopy(base), copy.deepcopy(history))


def backup_root(project_dir, payload):
    """Keep the exact bytes of a ``project.json`` for good. Returns the file name in ``state``."""
    # Keep the permanent root backup within the same path budget as a
    # component. The former legacy/project-<hash>.json costs 15 extra chars.
    # GC only sweeps component .json names; .bak and old legacy/ stay intact.
    name = f"{hashlib.sha256(payload).hexdigest()}.bak"
    backup = project_state_path(project_dir, name)
    if not backup:
        raise ProjectStorageError("Legacy backup path is not contained")
    if not os.path.exists(backup):
        publish_bytes(backup, payload)
    with open(backup, "rb") as handle:
        if handle.read() != payload:
            raise ProjectStorageError("Legacy backup byte verification failed")
    return name


def assemble_for_save(project, data, current, *, bump_modified_at, new_project=False):
    """Called only inside the manager's commit lock; never commits the root."""
    from .project_manager import ProjectVersionConflict, project_conflict_projection
    old = storage_of(current)
    staged = getattr(project, "_staged_components", {})
    if staged and not bump_modified_at:
        raise ProjectStorageError("A no-bump save cannot stage a frozen component")
    has_history = isinstance(data.get("metadata"), dict) and "prompt_history" in data["metadata"]
    # The one rule for format changes; the steps below must arrive at it (checked at the end).
    target = saved_format_version(old, data, tuple(staged), bump_modified_at,
                                  new_project=new_project and not current)
    migrate = old is None and target is not None
    repack = old is not None and old["format_version"] == 2 and target == 3
    if old is None and not migrate:
        return data
    job_ids = [job.get("job_id") for job in data.get("generation_queue", [])]
    if any(not isinstance(job_id, str) or not job_id for job_id in job_ids) or len(job_ids) != len(set(job_ids)):
        raise ProjectStorageError("Queue snapshot storage requires unique nonempty job ids")
    asset_ids = [asset.get("asset_id") for asset in data.get("assets", [])]
    if any(not isinstance(asset_id, str) or not asset_id for asset_id in asset_ids) or len(asset_ids) != len(set(asset_ids)):
        raise ProjectStorageError("Provenance storage requires unique nonempty asset ids")
    if old:
        validate_storage(project.project_dir, current)
    storage = copy.deepcopy(old) if old else {"format_version": target, "components": {}}
    components = storage["components"]
    for name, (base, value) in staged.items():
        if components.get(name) != base:
            raise ProjectVersionConflict(project_dir=project.project_dir,
                expected_modified_at=str(project._raw_data.get("modified_at", "")),
                actual_modified_at=str(current.get("modified_at", "")),
                current_data=project_conflict_projection(current))
    if (migrate or repack) and current:
        # Backup original bytes, not a reconstruction. It is permanent and is
        # verified before the first split document can become authoritative.
        with open(os.path.join(project.project_dir, "project.json"), "rb") as handle:
            backup_root(project.project_dir, handle.read())
    previous = copy.deepcopy(components)
    if migrate:
        components["prompt_history"] = publish_history(project.project_dir,
            staged["prompt_history"][1] if "prompt_history" in staged
            else data.get("metadata", {}).get("prompt_history", []),
            format_version=storage["format_version"])
    for name, (_, value) in staged.items():
        if name != "prompt_history":
            raise ProjectStorageError(f"Unsupported staged component: {name}")
        if not migrate:
            components[name] = publish_history(project.project_dir, value,
                format_version=storage["format_version"])
        storage["format_version"] = max(storage["format_version"], 2)
    split_queue = bump_modified_at or "queue" in storage.get("partitions", [])
    if split_queue:
        jobs_by_id = {job.job_id: job for job in project.generation_queue}
        queue_names = set()
        for header in data.get("generation_queue", []):
            job = jobs_by_id[header["job_id"]]
            name = job_component_name(job.job_id)
            queue_names.add(name)
            payload = {field: header.pop(field) for field in FROZEN_JOB_FIELDS if field in header}
            if hasattr(job, "_frozen_descriptor"):
                if name not in components:
                    raise ProjectStorageError(f"Queue {job.job_id}: current snapshot descriptor is missing")
                if not getattr(job, "_frozen_unhydrated", False) and payload != job._frozen_original:
                    raise ProjectStorageError(f"Queue {job.job_id}: frozen snapshot cannot be modified")
            else:
                if not bump_modified_at:
                    raise ProjectStorageError("A no-bump save cannot stage queue snapshots")
                if name not in components:
                    components[name] = publish_component(project.project_dir, name, payload,
                        format_version=storage["format_version"])
        for name in list(components):
            if name.startswith("queue_") and name not in queue_names:
                del components[name]
        storage["partitions"] = sorted(set(storage.get("partitions", [])) | {"queue"})
    if bump_modified_at or "assets" in storage.get("partitions", []):
        assets_by_id = {asset.asset_id: asset for asset in project.assets}
        current_assets = {asset["asset_id"]: asset for asset in current.get("assets", [])}
        asset_names = set()
        for record in data.get("assets", []):
            asset = assets_by_id[record["asset_id"]]
            name = asset_component_name(asset.asset_id)
            params = record.get("generation_params", {})
            if getattr(asset, "_generation_unhydrated", False):
                record["generation_summary"] = copy.deepcopy(getattr(asset, "_generation_summary", {}))
                if (asset.generation_params_for_storage is not asset._generation_projection
                        or params != asset._generation_inline_original):
                    raise ProjectStorageError(f"Asset {asset.asset_id}: cannot save changed unhydrated provenance")
                if name not in components:
                    raise ProjectStorageError(f"Asset {asset.asset_id}: current provenance descriptor is missing")
            else:
                record["generation_summary"] = generation_summary(params)
                cold = {key: value for key, value in params.items() if key not in INLINE_GENERATION_PARAM_KEYS}
                original = getattr(asset, "_generation_original", None)
                changed = original is None or params != original
                if changed:
                    base = getattr(asset, "_generation_descriptor", None)
                    base_known = getattr(asset, "_generation_base_known", False)
                    if (base is not None or base_known) and components.get(name) != base:
                        raise ProjectVersionConflict(project_dir=project.project_dir,
                            expected_modified_at=str(project._raw_data.get("modified_at", "")),
                            actual_modified_at=str(current.get("modified_at", "")),
                            current_data=project_conflict_projection(current))
                    if not bump_modified_at and (cold or base is not None):
                        raise ProjectStorageError("A no-bump save cannot stage asset provenance")
                    if cold:
                        # A stale legacy model has not declared a replacement
                        # for a descriptor that only appeared after it loaded.
                        if base is not None or base_known or name not in components:
                            components[name] = publish_component(project.project_dir, name, cold,
                                format_version=storage["format_version"])
                    elif base is not None or base_known:
                        components.pop(name, None)
            record["generation_params"] = {key: value for key, value in params.items()
                                           if key in INLINE_GENERATION_PARAM_KEYS}
            if name in components:
                prior = getattr(asset, "_generation_descriptor", None)
                if prior != components[name] and (
                        getattr(asset, "_generation_unhydrated", False)
                        or params == getattr(asset, "_generation_original", None)
                        or (prior is None and name in (old or {}).get("components", {}))):
                    record["generation_summary"] = copy.deepcopy(current_assets.get(asset.asset_id, {}).get("generation_summary", {}))
                record["has_frozen_provenance"] = True
                asset_names.add(name)
            else:
                record.pop("has_frozen_provenance", None)
        for name in list(components):
            if name.startswith("provenance_") and name not in asset_names:
                del components[name]
        storage["partitions"] = sorted(set(storage.get("partitions", [])) | {"assets"})
    if old and has_history and "prompt_history" not in staged:
        # A stale legacy model may still have inline history. Its undeclared
        # payload cannot replace the current disk component.
        if storage_of(project._raw_data) is not None:
            raise ProjectStorageError("Prompt history must be explicitly staged")
    if isinstance(data.get("metadata"), dict):
        data["metadata"].pop("prompt_history", None)
    if repack:
        _repack_components(project.project_dir, components)
        storage["format_version"] = target
    storage["recovery_previous"] = previous
    if bump_modified_at:
        storage["authoring_previous"] = previous
    if storage["format_version"] != target:
        # The Launcher predicts upgrades from saved_format_version; never let a save drift from it.
        raise ProjectStorageError(
            f"Save would write storage format {storage['format_version']}, expected {target}")
    data["storage"] = storage
    if repack:
        validate_storage(project.project_dir, data)
    _keep_newly_referenced(project.project_dir, old, storage)
    return data


def _descriptor_name(project_dir, name, descriptor):
    return os.path.basename(descriptor_path(project_dir, name, descriptor, state_root=""))


def _referenced_names(project_dir, storage):
    """The file names the stored document, this process's loaded models, a repair and any
    process's run pins still need, or None when an index, the held list or a run pin that
    names more of them cannot be read.
    """
    from .project_run_pins import pinned_names
    from .project_storage_lifecycle import live_descriptors
    leases = live_descriptors(project_dir)
    try:
        return set(read_held(project_dir)) | pinned_names(project_dir) | document_names(
            project_dir, storage, [(lease.name, lease.descriptor) for lease in leases])
    except ProjectStorageError:
        if project_dir not in _KEPT_ALL_WARNED:
            _KEPT_ALL_WARNED.add(project_dir)
            logger.warning("Unused stored parts of %s are kept: what is in use cannot be read",
                           project_dir, exc_info=True)
        return None


_KEPT_ALL_WARNED = set()


def document_names(project_dir, storage, also=()):
    """The file names a document's current and retained components need, plus ``also``.

    Children come from each index alone: reading every child would let one unreadable
    child unprotect its siblings.
    """
    needed = list(also)
    for group in ("components", "recovery_previous", "authoring_previous"):
        descriptors = storage.get(group, {})
        if not isinstance(descriptors, dict):
            raise ProjectStorageError(f"Invalid retained component set: {group}")
        needed.extend(descriptors.items())
    names, indexes = set(), {}
    for name, descriptor in needed:
        file_name = _descriptor_name(project_dir, name, descriptor)
        names.add(file_name)
        if name == "prompt_history":
            indexes[file_name] = descriptor
    for descriptor in indexes.values():
        names.update(_history_entry_names(project_dir, descriptor))
    return names


def _history_entry_names(project_dir, descriptor):
    entries = _history_entry_descriptors(read_component(project_dir, "prompt_history", descriptor))
    return {_descriptor_name(project_dir, "history_entry", entry) for entry in entries or []}


HELD_FILENAME = "held.json"


def _held_path(project_dir):
    path = project_state_path(project_dir, HELD_FILENAME)
    if not path:
        raise ProjectStorageError("Held component list path is not contained")
    return path


def read_held(project_dir):
    """``{file name: backup}`` a repair keeps from collection. Unlike retention this is an
    authority: one that cannot be read raises, and then nothing is collected."""
    try:
        value = json.loads(_read_bytes(_held_path(project_dir)))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ProjectStorageError("Held component list cannot be read") from exc
    held = value.get("held") if isinstance(value, dict) and value.get("v") == 1 else None
    if not isinstance(held, dict) or not all(_COMPONENT_FILE.fullmatch(name) for name in held):
        raise ProjectStorageError("Held component list is malformed")
    return held


def write_held(project_dir, held):
    publish_bytes(_held_path(project_dir), json.dumps(
        {"v": 1, "held": dict(sorted(held.items()))}, separators=(",", ":")).encode("utf-8"))


def _retention_path(project_dir):
    path = project_state_path(project_dir, RETENTION_FILENAME)
    if not path:
        raise ProjectStorageError("Component retention path is not contained")
    return path


def _read_retention(project_dir):
    """``{file name: when a sweep first found it unreferenced}``. Only delays a deletion:
    it never says what is referenced, so a missing or malformed one restarts the delay."""
    try:
        value = json.loads(_read_bytes(_retention_path(project_dir)))
    except (FileNotFoundError, ValueError):
        return {}
    since = value.get("unreferenced_since") if isinstance(value, dict) and value.get("v") == 1 else None
    if not isinstance(since, dict):
        return {}
    return {name: when for name, when in since.items()
            if _COMPONENT_FILE.fullmatch(name) and type(when) in (int, float) and math.isfinite(when)}


def _write_retention(project_dir, since):
    publish_bytes(_retention_path(project_dir), json.dumps(
        {"v": 1, "unreferenced_since": dict(sorted(since.items()))}, separators=(",", ":")).encode("utf-8"))


def restart_retention(project_dir, storage):
    """Restart it for everything a document names (a repair's, before its root is written)."""
    _keep_newly_referenced(project_dir, None, storage)


def _keep_newly_referenced(project_dir, old, storage):
    """Restart the retention of every component this save starts referencing.

    Called inside the commit lock, before the root is replaced, and a failure fails the
    save: a recorded time from an earlier unused period would otherwise let the component
    go at once when it is next dropped. A save that fails afterwards only restarts a delay.
    """
    # Plain comparisons: both sides are validated or just published, and this runs on
    # every save over every component.
    before = {descriptor["path"] for descriptor in (old or {}).get("components", {}).values()}
    started = [(name, descriptor) for name, descriptor in storage["components"].items()
               if descriptor["path"] not in before]
    if not started:
        return
    since = _read_retention(project_dir)
    if not since:
        return
    names = set()
    for name, descriptor in started:
        names.add(_descriptor_name(project_dir, name, descriptor))
        if name == "prompt_history":
            names |= _history_entry_names(project_dir, descriptor)
    if names & since.keys():
        _write_retention(project_dir, {name: when for name, when in since.items() if name not in names})


def collect_unreferenced_components(project_dir, *, retention_seconds=COMPONENT_RETENTION_SECONDS):
    """Maintenance worker/explicit sweep only; never inline in a load or save.

    Deletes components that sweeps have found unreferenced for ``retention_seconds``.
    The first pass takes no cross-process lock and, when there is nothing to record or
    delete, writes nothing. Otherwise the commit lock is taken without waiting and the
    document must still be the bytes the first pass validated, so nothing is deleted
    beside another process's save (one that takes the lock: both servers need Share
    Projects Between ComfyUI Servers on). Runs on activity only: an idle project is not
    revisited when a delay expires.
    """
    from .project_manager import _project_commit_lock, _project_write_lock
    from .project_run_pins import pinned_names
    root_path = os.path.join(project_dir, "project.json")
    try:
        # Parses new run pins before the lock, so the two passes below read the cache.
        pinned_names(project_dir)
    except ProjectStorageError:
        pass  # the passes below find the same and keep everything
    with _project_write_lock(project_dir):
        root = _read_bytes(root_path)
        data = json.loads(root)
        storage = storage_of(data)
        if not storage:
            return []
        validate_storage(project_dir, data)
        unused = _unused_names(project_dir, storage)
        if unused is None or not _sweep_has_work(unused, _read_retention(project_dir), retention_seconds):
            return []
    with contextlib.ExitStack() as stack:
        try:
            exclusive = stack.enter_context(_project_commit_lock(project_dir, wait=0))
        except OSError as exc:
            # Busy or read-only: a later sweep does it. Anything else is a real failure.
            if not _is_unwritable(exc):
                raise
            logger.debug("Skipped the component sweep of %s: %s", project_dir, exc)
            return []
        # Not exclusive: this server shares its projects but the filesystem has no locks,
        # so nothing protects a peer's save. A document that changed since the first pass
        # was not validated.
        if not exclusive or _read_bytes(root_path) != root:
            return []
        unused = _unused_names(project_dir, storage)
        if unused is None:
            return []
        now = time.time()
        recorded = _read_retention(project_dir)
        # A time from the future (the clock was set back) restarts.
        since = {name: when if (when := recorded.get(name, now)) <= now else now for name in unused}
        removed = []
        for name in sorted(name for name, when in since.items() if when <= now - retention_seconds):
            path = project_state_path(project_dir, name)
            if not path:
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if not _is_unwritable(exc):
                    raise
                continue  # open in another process, or a read-only folder: a later sweep
            removed.append(name)
        # One write, after the deletions, so a full disk can still be freed. A record that
        # outlives its file is dropped by the next sweep or by a save using that name.
        remaining = {name: when for name, when in since.items() if name not in removed}
        if remaining != recorded:
            try:
                _write_retention(project_dir, remaining)
            except OSError as exc:
                if not _is_unwritable(exc):
                    raise
                logger.debug("Could not record the component sweep of %s: %s", project_dir, exc)
        return removed


def _is_unwritable(exc):
    """A folder that cannot be written right now. A later sweep may; it is no failure."""
    return isinstance(exc, PermissionError) or exc.errno in (
        errno.EROFS, errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))


def _read_bytes(path):
    """Through the short sharing-violation retry ``_read_project_json`` uses."""
    for delay in (0.015, 0.035, 0.075, None):
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _unused_names(project_dir, storage):
    """Component files nothing needs, or None when that cannot be known. Caller holds
    the project lock."""
    needed = _referenced_names(project_dir, storage)
    if needed is None:
        return None
    root = project_state_root(project_dir, must_exist=True)
    return {name for name, info in _component_entries(root).items()
            if name not in needed and _COMPONENT_FILE.fullmatch(name) and stat.S_ISREG(info.st_mode)}


def _sweep_has_work(unused, recorded, retention_seconds):
    now = time.time()
    return unused != recorded.keys() or any(
        when > now or when <= now - retention_seconds for when in recorded.values())
