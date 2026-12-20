"""Add to Gallery: which run output a request names, and what its asset records.

A View pane shows outputs a run published, often previews in ComfyUI's temp
folder, which ComfyUI empties at every start. Add to Gallery copies one into the
project (``POST {project}/assets/from-output``, in ``routes``). This module is the
part with no aiohttp: it finds the output and builds the asset's provenance.

**Identity, never index.** A request names ``(prompt_id, source, file)``. The
output is looked for by its file, in order: the kept run (`run_outputs`), a hold
of it, then ComfyUI's history. A file no run published is refused
(``not_in_run``), so a copy is always a real output of that run and its
provenance is true. The pane's position (its n of n/m) only numbers the name.

**Provenance is read at the click** (maintainer decision, option b): runs do no
extra work for outputs nobody keeps. The full details (Controls at run, Modes at
run) come from the run's prompt, which the server drops once a run finishes, so
they are read from ComfyUI's history while it still keeps the run (until a
restart, Clear History, or 10,000 newer runs); otherwise the asset gets the
basic details (run, node, file, time, scene).

**One copy per output.** ``output_origin.key`` hashes the run, the node, the file
and its revision; it is carried in the asset's lean ``generation_summary``
(``output_origin_key``), so the route checks for an earlier add of the same output
without hydrating any asset, on every commit attempt.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import media_naming, output_media, run_outputs, sdk_runs
from .controls_snapshot import FULL_TEXT_KEY, controls_capture, declares_categories, modes_section
from .json_text import scrub as json_text_scrub

logger = logging.getLogger("sonder_editor")

ORIGIN_KEY_FIELD = "output_origin_key"
# A Sonder save node's own pane: its file is already the project's (Sonder Save
# Video's video, a Save Bridge's registered file) or a poster of one (Save Video's
# PNG-sequence thumbnail). Nothing is copied from it.
SAVE_NODE_CLASSES = frozenset({"SonderSaveVideo", "SonderSaveBridge"})
PREVIEWS_FOLDER = "Previews"


@dataclass
class Resolved:
    prompt_id: str
    source: str
    real_node: str
    entry: dict
    found_in: str  # "run", "hold" or "history"
    prompt: dict | None = None
    class_type: str = ""
    title: str = ""
    editors: list = field(default_factory=list)
    editor_context: dict | None = None
    finished_at: float | None = None
    held_stat: tuple | None = None  # a hold's (size, mtime_ns): the bytes it showed


def origin_key(prompt_id: str, source: str, file: dict, revision: str) -> str:
    """The identity of one output at one revision: run, node, file and its bytes' stat."""
    text = json.dumps([str(prompt_id), str(source), file.get("type"), file.get("subfolder"),
                       file.get("filename"), str(revision or "")], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def text_origin_key(prompt_id: str, source: str, key: str) -> str:
    """An inline text's ``origin_key``: its ``text_key`` (which carries its hash) in
    the place of a file, under a type no file descriptor has."""
    return origin_key(prompt_id, source, {"type": "text", "subfolder": "", "filename": str(key or "")}, "")


def asset_origin_key(asset) -> str:
    """An asset's ``output_origin_key`` from its lean summary or its backing params;
    never hydrates."""
    if getattr(asset, "_generation_unhydrated", False):
        summary = getattr(asset, "_generation_summary", None) or {}
        return str(summary.get(ORIGIN_KEY_FIELD) or "")
    params = asset.generation_params_for_storage if hasattr(asset, "generation_params_for_storage") else {}
    origin = params.get("output_origin") if isinstance(params, dict) else None
    return str(origin.get("key") or "") if isinstance(origin, dict) else ""


def summary_origin_key(params: dict) -> str:
    """What ``project_storage.generation_summary`` carries for an added output."""
    origin = params.get("output_origin") if isinstance(params, dict) else None
    key = origin.get("key") if isinstance(origin, dict) else None
    return key if isinstance(key, str) else ""


def _history_pick(prompt_id: str, source: str) -> dict | None:
    """From ComfyUI's history: the outputs of the real nodes that display as ``source``,
    the run's prompt and its success time. Picked under the queue's lock with
    ``map_function``, so the whole entry is never copied."""
    def pick(entry: Any) -> dict:
        found = {"outputs": [], "prompt": None, "finished_ms": None}
        if not isinstance(entry, dict):
            return found
        outputs, meta = entry.get("outputs") or {}, entry.get("meta") or {}
        for node, output in outputs.items() if isinstance(outputs, dict) else ():
            info = meta.get(node) if isinstance(meta, dict) else None
            display = info.get("display_node") if isinstance(info, dict) else None
            if str(display or node) == source:
                found["outputs"].append((str(node), copy.deepcopy(output)))
        prompt = entry.get("prompt")
        if isinstance(prompt, (list, tuple)) and len(prompt) > 2 and isinstance(prompt[2], dict):
            found["prompt"] = copy.deepcopy(prompt[2])
        status = entry.get("status")
        for message in (status.get("messages") or ()) if isinstance(status, dict) else ():
            if (isinstance(message, (list, tuple)) and len(message) == 2 and message[0] == "execution_success"
                    and isinstance(message[1], dict) and isinstance(message[1].get("timestamp"), (int, float))):
                found["finished_ms"] = message[1]["timestamp"]
        return found

    try:
        from server import PromptServer
        history = PromptServer.instance.prompt_queue.get_history(prompt_id=prompt_id, map_function=pick)
    except Exception:
        return None
    found = history.get(prompt_id) if isinstance(history, dict) else None
    return found if isinstance(found, dict) else None


def history_text(prompt_id: str, source: str, key: str,
                 history_reader: Callable[[str, str], dict | None] | None = None) -> dict | None:
    """The whole inline text ``key`` (`output_media.text_key`) a run's node published,
    from ComfyUI's history: ``{"entry", "real_node", "history"}``, the entry uncut
    (``text_limit=None``); None when history no longer has it. Blocking."""
    prompt_id, source, key = str(prompt_id or ""), str(source or ""), str(key or "")
    if not prompt_id or not source or not key:
        return None
    history = (history_reader or _history_pick)(prompt_id, source)
    for node, output in (history or {}).get("outputs") or ():
        found, _dropped = output_media.normalize(source, node, output, text_limit=None)
        match = next((item for item in found if output_media.is_inline_text(item) and item.get("text_key") == key), None)
        if match is not None:
            return {"entry": match, "real_node": node, "history": history}
    return None


def _node_names(prompt: dict | None, *nodes: str) -> tuple[str, str]:
    """``(class_type, title)`` of the first of ``nodes`` the prompt has."""
    for node in nodes:
        record = prompt.get(node) if isinstance(prompt, dict) else None
        if isinstance(record, dict):
            class_type = str(record.get("class_type") or "")
            meta = record.get("_meta") if isinstance(record.get("_meta"), dict) else {}
            return class_type, str(meta.get("title") or class_type)
    return "", ""


def resolve(prompt_id: Any, source: Any, file: Any,
            history_reader: Callable[[str, str], dict | None] | None = None) -> Resolved | None:
    """The output a request names, or None when no run published that file there."""
    prompt_id, source = str(prompt_id or "").strip(), str(source or "").strip()
    cleaned = output_media.clean_file(file)
    if not prompt_id or not source or cleaned is None:
        return None
    identity = output_media.file_identity({"file": cleaned})
    kept = run_outputs.entry_for(prompt_id, source, identity)
    # Looked up at call time, so a test's patch of `_history_pick` applies.
    history = (history_reader or _history_pick)(prompt_id, source)
    entry, real_node, found_in = None, "", ""
    if kept is not None:
        entry, found_in = kept["entry"], kept["found_in"]
        real_node = str(entry.get("real_node") or source)
    else:
        for node, output in (history or {}).get("outputs") or ():
            found, _dropped = output_media.normalize(source, node, output)
            match = next((item for item in found if output_media.file_identity(item) == identity), None)
            if match is not None:
                entry, real_node, found_in = match, node, "history"
                break
    if entry is None:
        return None
    return _resolved(prompt_id, source, real_node, entry, found_in, kept, history)


def resolve_text(prompt_id: Any, source: Any, key: Any,
                 history_reader: Callable[[str, str], dict | None] | None = None) -> Resolved | None:
    """The inline text a request names by its ``text_key``, or None when no run
    published it there. Its entry's ``text`` is the whole text: history's when the
    kept copy was cut or dropped, else the kept one; the kept part when history has
    let go of the rest (``truncated`` stays true)."""
    prompt_id, source, key = str(prompt_id or "").strip(), str(source or "").strip(), str(key or "")
    parts = key.rsplit(":", 2)
    # ASCII digits only: `str.isdigit` also takes "²", which `int` refuses.
    if not prompt_id or not source or len(parts) != 3 or not (parts[1].isascii() and parts[1].isdigit()):
        return None
    identity = ("text", parts[0], int(parts[1]), parts[2])
    kept = run_outputs.entry_for(prompt_id, source, identity)
    raw: list = []

    def history():
        # Read once, and only when needed: the kept copy is cut or dropped, or the run
        # no longer names its prompt or finish time.
        if not raw:
            raw.append((history_reader or _history_pick)(prompt_id, source))
        return raw[0]

    def whole_text():
        return history_text(prompt_id, source, key, history_reader=lambda _p, _s: history())

    entry, real_node, found_in = None, "", ""
    if kept is not None:
        entry, found_in = dict(kept["entry"]), kept["found_in"]
        real_node = str(entry.get("real_node") or source)
        if entry.get("truncated") or not isinstance(entry.get("text"), str):
            whole = whole_text()
            if whole is not None:
                entry.update(text=whole["entry"]["text"], truncated=False)
        if not isinstance(entry.get("text"), str):
            return None  # dropped from memory, and history has let go of it
    elif (whole := whole_text()) is not None:
        entry, real_node, found_in = whole["entry"], whole["real_node"], "history"
    if entry is None:
        return None
    bound = sdk_runs.bound_run(prompt_id) or {}
    needs_history = bool(raw) or not isinstance(sdk_runs.bound_prompt(prompt_id), dict) or not bound.get("finished")
    return _resolved(prompt_id, source, real_node, entry, found_in, kept, history() if needs_history else None)


def _resolved(prompt_id: str, source: str, real_node: str, entry: dict, found_in: str,
              kept: dict | None, history: dict | None) -> Resolved:
    prompt = sdk_runs.bound_prompt(prompt_id)
    if not isinstance(prompt, dict):
        prompt = (history or {}).get("prompt")
    class_type, title = _node_names(prompt, source, real_node)
    bound = sdk_runs.bound_run(prompt_id) or {}
    finished_at = float(bound["finished_at"]) if bound.get("finished") and bound.get("finished_at") else None
    if finished_at is None and isinstance((history or {}).get("finished_ms"), (int, float)):
        finished_at = history["finished_ms"] / 1000.0
    return Resolved(prompt_id=prompt_id, source=source, real_node=real_node, entry=dict(entry), found_in=found_in,
                    prompt=prompt if isinstance(prompt, dict) else None, class_type=class_type, title=title,
                    editors=list((kept or {}).get("editors") or ()),
                    editor_context=(kept or {}).get("editor_context"), finished_at=finished_at,
                    held_stat=tuple((kept or {}).get("stat") or ()) or None)


def scene_of(resolved: Resolved, project, fallback_scene_id: str = ""):
    """The scene the output belongs to: the run's own Editor context for this project
    (its first Editor, in the order the run recorded them), else the caller's scene;
    None when neither names a scene of ``project``."""
    folder = os.path.basename(os.path.normpath(str(getattr(project, "project_dir", "") or "")))
    contexts = resolved.editor_context or {}
    order = [key for key in resolved.editors if key in contexts] + [key for key in contexts if key not in resolved.editors]
    for key in order:
        context = contexts.get(key)
        if not isinstance(context, dict) or str(context.get("project_folder") or "") != folder:
            continue
        scene = project.get_scene(str(context.get("scene_id") or ""))
        if scene is not None:
            return scene
    return project.get_scene(str(fallback_scene_id or "")) if fallback_scene_id else None


def asset_folder(scene) -> str:
    """``Previews/<scene name>``, as Save Bridge files go to ``Takes/<scene name>``."""
    name = str(getattr(scene, "name", "") or "").strip().replace("/", "_").replace("\\", "_") if scene else ""
    return f"{PREVIEWS_FOLDER}/{name}" if name else PREVIEWS_FOLDER


def display_name(title: str, project, scene, when: float | None, position: int, extension: str) -> str:
    """``<title>_<project>_<scene>_<YYYYMMDD-HHMMSS>_NNNN<ext>``, Save Bridge's scheme."""
    stamp = datetime.fromtimestamp(when) if when else datetime.now()
    stem = media_naming.naming_stem(title, getattr(project, "name", "") or "",
                                    getattr(scene, "name", "") if scene else "", stamp, project_fallback="project")
    return f"{stem}_{max(1, int(position)):04d}{extension}"


def build_params(resolved: Resolved, project, scene, file_path: str, revision: str, key: str,
                 *, describe: Callable[..., dict] | None = None) -> dict:
    """The added asset's ``generation_params``. Blocking (Controls capture, the
    embedded-workflow read): run off the loop. Provenance never fails the add."""
    entry = resolved.entry
    origin = {
        "prompt_id": resolved.prompt_id, "source": resolved.source, "class_type": resolved.class_type,
        "title": resolved.title, "channel": str(entry.get("channel") or ""), "file": dict(entry.get("file") or {}),
        "revision": str(revision or ""), "key": key,
        "finished_at": datetime.fromtimestamp(resolved.finished_at).isoformat() if resolved.finished_at else "",
        "details": "full" if resolved.prompt else "basic",
    }
    if output_media.is_inline_text(entry):
        # An inline text has no file: its key names it in the run.
        origin.update(text_key=str(entry.get("text_key") or ""), text_bytes=int(entry.get("text_bytes") or 0),
                      truncated=bool(entry.get("truncated")))
    scene_id = str(getattr(scene, "scene_id", "") or "") if scene else ""
    scene_name = str(getattr(scene, "name", "") or "") if scene else ""
    tracked: list = []
    full_text = None
    prompt = resolved.prompt
    if prompt:
        consumer = resolved.real_node if resolved.real_node in prompt else resolved.source
        try:
            kwargs = {"describe": describe} if describe is not None else {}
            snapshot, full_text = controls_capture(prompt, [consumer], **kwargs)
            if snapshot is not None:
                tracked.append(snapshot)
        except Exception:
            logger.warning("Could not record the run's Controls for an added output", exc_info=True)
            full_text = None
    try:
        from . import run_feedback
        rows = run_feedback.modes_of(resolved.prompt_id)
        section = modes_section(prompt, rows, declared=declares_categories(prompt) if prompt else False)
        if section:
            tracked.append(section)
    except Exception:
        logger.warning("Could not record the run's Modes for an added output", exc_info=True)
    export = {
        "schema_version": media_naming.EDITOR_EXPORT_SCHEMA_VERSION,
        "produced_by": media_naming.produced_by_metadata(),
        "exported_at": datetime.now().isoformat(),
        "project_name": getattr(project, "name", ""),
        "scene_id": scene_id,
        "scene_name": scene_name,
        "tracked_metadata": tracked,
        "has_embedded_workflow": False,
    }
    try:
        from .media_helpers import extract_embedded_workflow_metadata
        workflow = extract_embedded_workflow_metadata(file_path)
    except Exception:
        workflow = None
    if isinstance(workflow, dict):
        export["has_embedded_workflow"] = True
        digest = media_naming.workflow_digest(workflow)
        if digest:
            export["workflow_sha256"] = digest
    # `scene_id` without `selection_start`: take restoration reads this as "not a take".
    params: dict = {"output_origin": origin, "editor_export": export}
    if scene_id:
        params["scene_id"] = scene_id
        params["scene_name"] = scene_name
    if full_text is not None:
        params[FULL_TEXT_KEY] = full_text
    # A lone surrogate in the run's text never reaches durable data.
    return json_text_scrub(params)
