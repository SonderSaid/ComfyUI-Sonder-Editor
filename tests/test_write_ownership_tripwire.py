"""Every own write is owned and every `refreshScenes: false` site says how it adopts.

Write pipeline Phase 2 (G7-F01). The project update gate skips a refresh only for a
commit an editor sent with its owner and then adopted. Two ways that silently degrades:

* a write sent without an owner: its event names an id no editor knows, so every
  editor converges after it (the safe failure, but a refresh nobody asked for);
* a `refreshScenes: false` site that applies the answer itself and never adopts: the
  write waits out the gate's bound and converges 15 s later.

Both are caught here by reading the code, like `test_mutation_gesture_coverage.py`.
A new mutating fetch, `postProjectJsonWithReconcile` call or `refreshScenes: false`
site fails the suite until it is owned, or listed below with its reason.
"""

import re
from pathlib import Path

from _web_write_sites import web_call_sites

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

FILES = ["editor_widget.js", "editor_node_controller.js", "tab_entry.js",
         "editor_prompt_panel.js", "editor_session_client.js"]

# The helpers that mint an owned request id.
OWNED_MARKERS = ("_withOwnedMutationDiagnostics(", "diagnosticInit(", "_withMutationRequestDiagnostics(",
                 "withMutationRequestDiagnostics(", "_ownedAssetFetch(", "_ownedWriteFetch(")

# Mutating fetches that go out without an owner, each with its reason. Keyed by file and
# a substring of the statement.
UNOWNED_WRITES = {
    ("editor_widget.js", "/assets/bulk-usages"): "a read-shaped POST: saves nothing",
    ("editor_widget.js", "/cache/renders/sweep"): "the render cache: saves nothing",
    ("editor_widget.js", "/prompt-context/compile"): "a read-shaped POST: saves nothing",
    ("editor_widget.js", "/reveal`"): "opens the folder: saves nothing",
    ("editor_widget.js", '"/sonder-editor/server-settings"'): "server settings: not a project",
    ("editor_widget.js", '"/sonder-editor/projects/link"'): "project links: not a project write",
    ("editor_widget.js", '"/sonder-editor/projects/unlink"'): "project links: not a project write",
    ("editor_node_controller.js", "lane(path)"): "run requests: the session lane, not project.json",
    ("editor_node_controller.js", "/assets/bulk-usages"): "a read-shaped POST: saves nothing",
    ("tab_entry.js", "/widget_state"): "the session registry, not project.json",
    # Opaque inits the shared enumerator reports (write pipeline Phase 5): each is owned
    # where it is built, just above the call.
    ("editor_widget.js", "/assets/import`), init)"): "owned: `init` comes from withEditorMutationDiagnostics(..., owner)",
    ("editor_widget.js", "/replace`), init)"): "owned: `init` comes from withEditorMutationDiagnostics(..., owner)",
    ("editor_widget.js", "/restore`),"): "owned: `restoreInit` comes from diagnosticInit (the editor's owner)",
    ("tab_entry.js", "fetch(api.apiURL(path), init)"): "the tab's session transport (`fetchJson`): session routes",
    ("tab_entry.js", "fetch(...args)"): "the default fetch handed to the tab's Controls host: relay routes",
    ("editor_session_client.js", "/widget_state"): "the session registry, not project.json",
    ("editor_session_client.js", "api.apiURL(path)"): "session lifecycle routes: not project.json",
}


def _source(name):
    return (JS / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _statement(source, start):
    """The `fetch(...)` / call text from ``start`` to its matching close paren."""
    depth = 0
    for index in range(start, min(len(source), start + 4000)):
        char = source[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    return source[start:start + 4000]


def test_every_mutating_fetch_is_owned_or_listed():
    """The call sites come from the enumerator shared with the conflict-handling
    tripwire (`tests/_web_write_sites.py`, write pipeline Phase 5)."""
    unlisted, stale = [], set(UNOWNED_WRITES)
    sources = {name: _source(name) for name in FILES}
    for site in web_call_sites():
        if site.file not in sources or site.name not in ("fetch", "fetchProjectJson") or not site.mutating:
            continue
        source = sources[site.file]
        if any(marker in site.text for marker in OWNED_MARKERS):
            continue
        # The text just before the call can be the owned helper that wraps it.
        if any(marker in source[max(0, site.start - 40):site.start] for marker in OWNED_MARKERS):
            continue
        keys = [key for key in UNOWNED_WRITES if key[0] == site.file and key[1] in site.text]
        if keys:
            stale.difference_update(keys)
            continue
        unlisted.append(f"{site.file}:{site.line}: {site.text[:120]!r}")
    assert not unlisted, "mutating fetch without an owner (own it, or list it with a reason):\n" + "\n".join(unlisted)
    assert not stale, f"listed but no longer present: {sorted(stale)}"


def test_every_reconciled_post_names_its_owner():
    for name in FILES:
        source = _source(name)
        for match in re.finditer(r"\bpostProjectJsonWithReconcile\(", source):
            before = source[max(0, match.start() - 120):match.start()]
            if "export async function" in before or "import" in before:
                continue
            statement = _statement(source, match.start() + len("postProjectJsonWithReconcile"))
            line = source.count("\n", 0, match.start()) + 1
            assert "owner" in statement, f"{name}:{line} sends without an owner"


def test_editor_methods_mint_only_through_the_owned_helper():
    source = _source("editor_widget.js")
    body = source[source.index("export class EditorWidget"):]
    calls = [m.start() for m in re.finditer(r"(?<![._A-Za-z])withEditorMutationDiagnostics\(", body)]
    # Allowed: `_withOwnedMutationDiagnostics` itself, and routes that never save a project
    # (server settings, project links), whose writes no gate is waiting for.
    allowed = body.index("    _withOwnedMutationDiagnostics(init, diagnostics, attempt = 1) {")
    not_project = ('"/sonder-editor/server-settings"', '"/sonder-editor/projects/link"',
                   '"/sonder-editor/projects/unlink"')
    stray = [at for at in calls if not (allowed < at < allowed + 400)
             and not any(url in body[max(0, at - 120):at] for url in not_project)]
    assert not stray, "a class method mints without an owner"


# How each `refreshScenes: false` site adopts its write (plan, implementation record):
#   "reconcile": its own `_reconcileActiveSceneFromMutation` call records it;
#   "adopt": it applies the reply's fields and adopts;
#   "defer": it defers to a read it makes;
#   "helper": a shared helper whose callers decide (named in the reason).
REFRESH_SCENES_FALSE_SITES = {
    ("editor_widget.js", "_updateSceneResolutionWithinGesture"): ("adopt", "the paint is the committed field"),
    ("editor_widget.js", "_renameSceneWithinGesture"): ("adopt", "after scene.name = name"),
    ("editor_widget.js", "_updateSceneDurationWithinGesture"): ("adopt", "the paint is the committed field"),
    ("editor_widget.js", "_queuePromptProjectWrite"): ("helper", "its callers record: profile create, prose "
                                                       "policy, delimiter and threshold adopt; the channel template "
                                                       "switch defers to the scenes read it makes"),
    ("editor_widget.js", "_mutateReferences"): ("adopt", "applied in slot adopts, discarded defers to references"),
    ("editor_widget.js", "_applyPromptIdentityChangeWithinGesture"): ("adopt", "the reply's units, in the turn"),
    ("editor_widget.js", "_runQueueMutation"): ("adopt", "the reply's queue is shown"),
    ("editor_widget.js", "_deleteReferenceItemFromPanelWithinGesture"): ("reconcile", ""),
    ("editor_widget.js", "_writeReferenceItemFromPanelWithinGesture"): ("reconcile", ""),
    ("editor_widget.js", "_commitReferenceStageWithinGesture"): ("reconcile", ""),
    ("editor_widget.js", "_handleAssetDropWithinGesture"): ("reconcile", "media drops reconcile; the guide drop adopts"),
    ("editor_widget.js", "_moveReferenceLaneWithinGesture"): ("reconcile", ""),
    ("editor_widget.js", "_setReferenceFraming"): ("adopt", "fields from the reply"),
    ("editor_widget.js", "_queueSelectedPromptSectionsWithinGesture"): ("adopt", "created jobs from the reply"),
    ("editor_widget.js", "_commitItemMove"): ("reconcile", ""),
    ("editor_widget.js", "_commitTrim"): ("reconcile", ""),
    ("editor_widget.js", "_showGuideManagementPopup"): ("adopt", "swap and delete paint the committed op"),
    ("editor_widget.js", "_addToRenderQueueWithinGesture"): ("adopt", "the created job from the reply"),
    ("editor_widget.js", "_addBatchToRenderQueueWithinGesture"): ("adopt", "created jobs from the reply"),
    ("editor_widget.js", "_finalizeCommittedHistoryAmbiguityWithinGesture"): ("adopt", "identity cleanup applied"),
    ("editor_widget.js", "_finalizeRefusedHistoryAmbiguityWithinGesture"): ("adopt", "identity cleanup applied"),
    ("editor_widget.js", "_runUndoWithinGesture"): ("adopt", "identity cleanup applied"),
    ("editor_widget.js", "_runRedoWithinGesture"): ("adopt", "identity create and compensation applied"),
    ("editor_widget.js", "_setProxySetting"): ("adopt", "the saved value from the reply"),
    ("editor_prompt_panel.js", "commit"): ("defer", "the scenes read after the write"),
}

RECORDERS = {
    "adopt": ("_adoptOwnWrite(",),
    "defer": ("_deferOwnWrite(", "_deferOwnWrite?.("),
    "reconcile": ("_reconcileActiveSceneFromMutation(",),
    "helper": (),
}


def _enclosing(lines, index, panel):
    for back in range(index, -1, -1):
        line = lines[back]
        if panel and re.match(r"^\s*const commit = async", line):
            return "commit", back
        match = re.match(r"^    (?:async )?(_?[A-Za-z0-9_]+)\(", line)
        if match and not line.strip().startswith(("if", "for", "while", "return")):
            return match.group(1), back
    return "?", 0


def _body_from(lines, start):
    """The method that starts at ``start``: up to the next method at the same indent."""
    out = [lines[start]]
    for line in lines[start + 1:]:
        if re.match(r"^    (?:async )?_?[A-Za-z0-9_]+\(.*\)\s*\{\s*$", line):
            break
        out.append(line)
    return "\n".join(out)


def test_every_refresh_scenes_false_site_is_in_the_adoption_table():
    seen, missing, unrecorded = set(), [], []
    for name in ("editor_widget.js", "editor_prompt_panel.js"):
        lines = _source(name).split("\n")
        for index, line in enumerate(lines):
            if "refreshScenes: false" not in line or line.strip().startswith(("//", "*")) or "`" in line:
                continue
            method, start = _enclosing(lines, index, name == "editor_prompt_panel.js")
            key = (name, method)
            if key not in REFRESH_SCENES_FALSE_SITES:
                missing.append(f"{name}:{index + 1} in {method}")
                continue
            seen.add(key)
            kind, _reason = REFRESH_SCENES_FALSE_SITES[key]
            body = _body_from(lines, start)
            if RECORDERS[kind] and not any(marker in body for marker in RECORDERS[kind]):
                unrecorded.append(f"{name}:{index + 1} in {method} is listed {kind!r} but records nothing")
    assert not missing, "refreshScenes: false sites missing from the adoption table:\n" + "\n".join(missing)
    assert not unrecorded, "\n".join(unrecorded)
    assert seen == set(REFRESH_SCENES_FALSE_SITES), sorted(set(REFRESH_SCENES_FALSE_SITES) - seen)


def test_the_reconcile_records_adoption_in_both_branches():
    source = _source("editor_widget.js")
    body = source[source.index("    _reconcileActiveSceneFromMutation(result, {"):]
    body = body[:body.index("    _discardLastUndo(")]
    assert body.count("this._deferOwnWrite(result, [\"scenes\"])") == 3
    assert "this._adoptOwnWrite(result)" in body


def test_reads_record_what_they_applied_and_what_ended():
    source = _source("editor_widget.js")
    for read in ("scenes", "assets", "queue", "references"):
        assert f'this._ownReadApplied("{read}"' in source, read
        assert f'this._ownReadEnded("{read}")' in source, read
    controller = _source("editor_node_controller.js")
    assert 'readApplied(this._writeOwner, projectId, "assets"' in controller
    assert 'readEnded(this._writeOwner, projectId, "assets")' in controller


def test_owners_are_created_and_retired():
    widget = _source("editor_widget.js")
    assert "this._writeOwner = createWriteOwner(" in widget
    destroy = widget[widget.index("    destroy() {\n        if (this._destroyed) return;\n        this._destroyed = true;"):]
    assert destroy.index("retireWriteOwner(this._writeOwner);") < 900
    controller = _source("editor_node_controller.js")
    assert "this._writeOwner = createWriteOwner(\"controller\");" in controller
    assert "retireWriteOwner(this._writeOwner);" in controller
    assert "this.controller._closingWriteOwners?.add(closingOwner);" in controller
    assert "this.controller._closingWriteOwners?.delete(closingOwner);" in controller
