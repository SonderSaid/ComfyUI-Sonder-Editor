"""One list of the browser's project-write helpers, and one enumerator of their call sites.

`test_mutation_gesture_coverage.py` (every writer is a gesture) and
`test_rollback_inventory.py` (every paint-first writer says how a failure settles) read
the same list, so the two cannot drift into two inventories (Rollback Phase 1).

``WRITE_HELPERS`` are the functions a project write in ``web/js`` goes through: the queue
and its scene, prompt, Reference and render-queue front ends, the versioned and gallery
helpers over ``postProjectJsonWithReconcile``, and two helpers whose callers paint first:
``_updateItemProperty`` (a timeline item's fields) and the asset drop's local
``queueDropMutation``.

A call site is a call to one of them, with or without a receiver (``this.``, ``host.``,
an optional call ``?.(``), arguments over several lines included. Definitions and
anything inside a comment or a string are not call sites. Each site is keyed by
``(file, enclosing method, helper, ordinal)``: the enclosing method is the OUTERMOST named
scope around the call (a class method, or a module function), so a closure inside a
method counts as that method, and the ordinal numbers that helper's calls within it in
source order. A lexical scan, not a parser: the planted fixtures in
`test_rollback_inventory.py` pin what it must catch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from _web_write_sites import _call_text, _is_definition

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

WRITE_HELPERS = (
    "_runSceneMutation",
    "_runQueueMutation",
    "_queueProjectMutation",
    "_queuePromptProjectWrite",
    "_mutateReferences",
    "_mutateReferencesPaintFirst",
    "_runVersionedProjectMutation",
    "_runGalleryAssetWrite",
    "postProjectJsonWithReconcile",
    "_updateItemProperty",
    "queueDropMutation",
)

_HELPER_CALL = re.compile(
    r"(?<![\w$])(?P<receiver>(?:[A-Za-z_$][\w$]*\??\.)*)"
    r"(?P<name>" + "|".join(sorted(WRITE_HELPERS, key=len, reverse=True)) + r")"
    r"(?![\w$])\s*(?:\?\.)?\s*\(")


@dataclass(frozen=True)
class HelperSite:
    file: str
    method: str
    helper: str
    ordinal: int
    line: int
    start: int           # offset of the call in its source (CRLF folded to LF)
    text: str            # the whole call, name to closing paren

    @property
    def key(self) -> str:
        return f"{self.file}::{self.method}::{self.helper}::{self.ordinal}"


def _registration():
    # The code mask and scope scanner the scene-mutation registration test owns.
    import test_scene_mutation_registration as registration
    return registration


def _outermost_scope(scopes, offset: int) -> str:
    best, best_span = "", -1
    for name, start, end in scopes:
        if start <= offset <= end and end - start > best_span:
            best, best_span = name, end - start
    return best


def helper_sites(source: str, file: str = "<source>") -> list[HelperSite]:
    registration = _registration()
    mask = registration._code_mask(source)
    scopes = None
    counts: dict[tuple[str, str], int] = {}
    sites = []
    for match in _HELPER_CALL.finditer(source):
        if not mask[match.start("name")]:
            continue
        open_paren = source.index("(", match.end("name"))
        text, _args = _call_text(source, open_paren)
        close = open_paren + len(text) - 1
        if _is_definition(source, match, close):
            continue
        scopes = scopes if scopes is not None else registration._scopes(source, mask)
        method = _outermost_scope(scopes, match.start()) or "<module>"
        helper = match.group("name")
        ordinal = counts.get((method, helper), 0) + 1
        counts[(method, helper)] = ordinal
        sites.append(HelperSite(file=file, method=method, helper=helper, ordinal=ordinal,
                                line=source.count("\n", 0, match.start()) + 1,
                                start=match.start(), text=source[match.start():close + 1]))
    return sites


def web_helper_sites() -> list[HelperSite]:
    sites = []
    for path in sorted(JS.rglob("*.js")):
        source = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        sites.extend(helper_sites(source, path.relative_to(JS).as_posix()))
    return sites
