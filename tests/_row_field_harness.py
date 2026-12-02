"""What a test that lifts widget methods into a stand-in host needs for the
Rollback Phase 1 row-field chains.

Since Rollback Phase 1 a prompt-section or global save settles a failure through
`_openRowFieldChains` / `_settleRowFieldChains`, so a harness that slices
`_updatePromptSectionWithinGesture` or `_updateSceneGlobalContextWithinGesture` out
of `editor_widget.js` lifts the chain methods and the classification constants too.
One place, so the lifted copies cannot drift apart between harnesses.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _slice(source: str, name: str, next_name: str) -> str:
    def declaration(method_name: str, offset: int = 0) -> int:
        found = [value for value in (source.find(f"    {method_name}(", offset),
                                     source.find(f"    async {method_name}(", offset))
                 if value >= 0]
        if not found:
            raise AssertionError(f"method {method_name} not found")
        return min(found)

    start = declaration(name)
    return source[start:declaration(next_name, start + 1)]


def chain_prelude(widget: str, declared: tuple = ()) -> str:
    """Module-level declarations the lifted chain methods read: `canonicalJson`,
    the per-kind operation sets, and inert diagnostics and notices -- less any
    name in `declared`, which the harness already defines itself."""
    geometry = (ROOT / "web/js/scene_reference_geometry.js").as_uri()
    start = widget.index("const SCENE_ROW_NEUTRAL_OPERATIONS")
    end = widget.index("]));", widget.index("const GLOBAL_ROW_NEUTRAL_OPERATIONS")) + 4
    stubs = [f"{name} = () => {{}}" for name in ("sessionDiagRecord", "notifyWarning", "notifyError")
             if name not in declared]
    return (("" if "canonicalJson" in declared
             else f"const {{ canonicalJson }} = await import({json.dumps(geometry)});\n")
            + widget[start:end] + "\n"
            + (f"const {', '.join(stubs)};\n" if stubs else ""))


def chain_methods(widget: str) -> str:
    """The chain methods, `_paintPromptRow`, and the two host hooks they call,
    as class-body text. A harness that defines either hook itself keeps its own:
    a later class member of the same name wins, so put these first."""
    return "\n".join([
        _slice(widget, "_openFieldWriteChains", "_writeGuideFieldFromPanel"),
        _slice(widget, "_paintPromptRow", "_applyLocalPromptDelete"),
        "    _sceneObjectCurrent(scene) { return this.activeScene === scene"
        " || (this.scenes || []).includes(scene); }",
        "    _deferProjectBackedRefresh() {}",
    ])
