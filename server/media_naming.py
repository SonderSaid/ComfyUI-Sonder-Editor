"""How Sonder names the files it registers, and the export block it stamps on them.

One definition shared by the save nodes (``nodes/io_nodes.py``) and the server's
Add to Gallery route (``output_assets``): a Save Bridge output and an added
preview are named by the same scheme,
``<prefix>_<project>_<scene>_<YYYYMMDD-HHMMSS>``, then a counter and the
extension. ``io_nodes`` keeps thin wrappers under its old names, which its
tests monkeypatch; a parity test freezes time and compares the two.

Stdlib and ``json_text`` only: nothing here imports ``nodes``.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime

from .json_text import dumps_utf8, scrub as json_text_scrub

EDITOR_EXPORT_SCHEMA_VERSION = "1.0"

_SANITIZE_PATTERN = re.compile(r"[^A-Za-z0-9_-]+")


def sanitize_component(value) -> str:
    """A name part: runs of anything but ``A-Z a-z 0-9 _ -`` become one ``_``, trimmed."""
    replaced = _SANITIZE_PATTERN.sub("_", str(value or ""))
    while "__" in replaced:
        replaced = replaced.replace("__", "_")
    return replaced.strip("_")


def naming_stem(prefix, project_name, scene_name, when: datetime | None = None,
                project_fallback: str = "bridge") -> str:
    """``<prefix>_<project>_<scene>_<YYYYMMDD-HHMMSS>``; an empty prefix or scene is left out."""
    parts: list[str] = []
    prefix_part = sanitize_component(prefix)
    if prefix_part:
        parts.append(prefix_part)
    parts.append(sanitize_component(project_name) or project_fallback)
    scene_part = sanitize_component(scene_name)
    if scene_part:
        parts.append(scene_part)
    parts.append((when or datetime.now()).strftime("%Y%m%d-%H%M%S"))
    return "_".join(parts)


def produced_by_metadata() -> dict:
    return {
        "tool": "sonder-editor",
        "version": "",
        "comfyui_version": "",
    }


def workflow_digest(workflow) -> str:
    if workflow is None:
        return ""
    try:
        # UTF-8-safe: the canvas workflow repeats the prompt's text, so a lone
        # surrogate there used to fail the save here (Hardening Phase 10).
        # Every other workflow hashes to the same digest as before.
        payload = dumps_utf8(workflow, sort_keys=True, default=str)
    except Exception:
        payload = json_text_scrub(str(workflow))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
