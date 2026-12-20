"""Where the page registers the edits a run reads (Run Marks the Cutoff, Part 1.2): a
static scan of the write sites, the gestures that reserve, the lazy read frozen at
the click, and the R5 verified no-op call sites. Lexical, like the other tripwires:
a new site that writes a run-reading route without registering fails here."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import pytest  # noqa: E402
from _web_write_sites import web_call_sites  # noqa: E402

JS = ROOT / "web" / "js"


def _source(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _call_text(source: str, start: int) -> str:
    depth, index = 0, source.index("(", start)
    for position in range(index, len(source)):
        char = source[position]
        if char in "({[":
            depth += 1
        elif char in ")}]":
            depth -= 1
            if depth == 0:
                return source[index:position + 1]
    raise AssertionError("unbalanced call")


def _method_body(source: str, name: str) -> str:
    match = re.search(rf"^    (?:async )?{re.escape(name)}\(", source, re.M)
    assert match, f"missing method {name}"
    end = re.search(r"^    \}$", source[match.end():], re.M)
    return source[match.start():match.end() + end.end()]


def test_every_queue_enqueue_in_the_editor_registers_a_cutoff_item():
    source = _source("editor_widget.js")
    sites = list(re.finditer(r"(this\._queueProjectMutation|queue\.enqueue|_projectMutationQueue\.enqueue)\(\{", source))
    # Twelve since Run cutoff Phase 3 folded the three Render Queue enqueues into one.
    assert len(sites) >= 12
    for match in sites:
        text = _call_text(source, match.start())
        line = source.count("\n", 0, match.start()) + 1
        # The option itself (`cutoff: {...}`, `cutoff,`, `cutoffItem`), not a word in a comment.
        assert re.search(r"\bcutoff(?:Item)?\s*(?::|,|\})", text), \
            f"editor_widget.js:{line} enqueues a project write with no cutoff option"


# The raw `fetch` sites that write a run-reading route, and how each is registered.
# Anything else reaching such a route through a raw fetch gets the fetch patch's
# floor, which the tripwire counts.
RAW_RUN_READING = {
    ("editor_widget.js", "/assets/{}/replace"): "withEditorMutationDiagnostics",  # gesture reservation / dormant item
    ("editor_widget.js", "/scenes/{}/restore"): "diagnosticInit",  # the Undo/Redo unit
    ("editor_widget.js", "/render_timeline"): "excluded",  # a deferred export: never sealed
    ("editor_session_client.js", "/widget_state"): "excluded",  # relay publish on the canvas
    ("tab_entry.js", "/widget_state"): "excluded",  # the mounted tab's relay publish (1b.2 refinement 6)
    ("project_create.js", "/sonder-editor/project"): "floor",  # creating a project
    ("project_create.js", "/scenes"): "floor",
}


def _run_reading_patterns():
    """Each run-reading route of the server's registry as a path regex."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from server import project_write_registry as registry
    patterns = []
    for key, route in {**registry.ROUTES, **registry.SDK_ROUTES}.items():
        if not route.run_reads:
            continue
        method, template = key.split(" ", 1)
        regex = "".join("[^/]+" if part.startswith("{") else re.escape(part)
                        for part in re.split(r"(\{[^}]*\})", template))
        patterns.append((method, re.compile(regex + "$"), key))
    return patterns


def test_raw_run_reading_fetches_are_the_known_ones():
    """Every mutating call site whose literal URL is a run-reading route (by the
    server's registry, not by a list of its own) is one of the known raw sites, and
    each known site still builds its headers the way it says. A new raw site fails
    here (audit test note). Sites whose URL is built elsewhere go through the
    helpers the enqueue tripwire covers; the fetch patch's floor is the backstop."""
    patterns = _run_reading_patterns()
    found, unknown = set(), []
    for site in web_call_sites():
        if not site.mutating or not site.url:
            continue
        path = re.sub(r"^.*?(?=/sonder-editor/)", "", site.url.split("?")[0])
        route = next((key for method, regex, key in patterns
                      if regex.fullmatch(path) and (method in site.methods or "?" in site.methods)), None)
        if route is None:
            continue
        known = [(file, tail) for (file, tail) in RAW_RUN_READING
                 if site.file == file and path.endswith(tail)]
        if not known:
            unknown.append(f"{site.file}:{site.line} {route}")
            continue
        found.update(known)
        how = RAW_RUN_READING[known[0]]
        if how not in {"excluded", "floor"}:
            source = _source(site.file)
            window = source[max(0, site.start - 2500):site.start + len(site.text)]
            assert how in window, f"{site.file}:{site.line} must build its headers with {how}"
    assert not unknown, ("a raw fetch writes a route a run reads without registering a cutoff "
                         f"item; open one where its headers are built, or list it: {unknown}")
    assert found == set(RAW_RUN_READING)


def test_the_raw_fetch_tripwire_sees_a_planted_site():
    """Liveness: the route match the tripwire relies on recognizes a raw write."""
    from _web_write_sites import call_sites
    planted = ("const r = await fetch(api.apiURL(`/sonder-editor/project/${encodeURIComponent(p)}"
               "/scenes/${s}/mutations`), { method: \"POST\", body });\n"
               "const g = await fetch(`/sonder-editor/project/${p}/scenes`);\n")
    patterns = _run_reading_patterns()
    hits = []
    for site in call_sites(planted, "planted.js"):
        path = re.sub(r"^.*?(?=/sonder-editor/)", "", site.url.split("?")[0])
        if site.mutating and any(regex.fullmatch(path) for _m, regex, _k in patterns):
            hits.append(site.line)
    assert hits == [1]


# The wait each gesture reserves ahead of, where its first `await` is not it (the
# drop's first `await` is inside a closure it defines for later).
FIRST_WAIT = {
    "_handleAssetDropWithinGesture": "await this._takeRestorationForDrop(",
}

RESERVING = {
    "_createSceneWithinGesture": "scene create",
    "_deleteSceneWithinGesture": "scene delete",
    "_duplicateSceneWithinGesture": "scene duplicate",
    "_deleteReferenceItemFromPanelWithinGesture": "reference edit",
    "_writeReferenceItemFromPanelWithinGesture": "reference edit",
    "_handleAssetDropWithinGesture": "media drop",
    "_deleteItemsInLaneWithinGesture": "timeline edit",
    "_setPromptChannelTemplateWithinGesture": "prompt settings",
    "_applyPromptSetupWithinGesture": "prompt edit",
    "_moveItemToFrameWithinGesture": "timeline edit",
    "_addClipFrameToGuidesWithinGesture": "timeline edit",
    # Plan A Phase 2: a View pane's Add to Guides (image, video frame).
    "_addViewImageToGuidesWithinGesture": "timeline edit",
    "_addViewFrameToGuidesWithinGesture": "timeline edit",
    "_deleteSelectedItemsWithinGesture": "timeline edit",
    "_splitItemsAtFrameWithinGesture": "timeline edit",
    "_replaceAssetWithinGesture": "asset replace",
    "_finalizeRefusedHistoryAmbiguityWithinGesture": "undo",
    # Phase 3: the job's item opens at the click, before the stage's cutoff.
    "_stageRenderJobs": "queue edit",
}


def test_gestures_that_wait_before_their_write_reserve_before_the_wait():
    source = _source("editor_widget.js")
    for name, label in RESERVING.items():
        body = _method_body(source, name)
        reserve = body.find("_reserveRunCutoff")
        assert reserve >= 0, f"{name} does not reserve"
        assert f'"{label}"' in body[reserve:reserve + 200] or label in body, f"{name} reserves without its label"
        # The reservation comes before the gesture's first wait.
        first_wait = body.find(FIRST_WAIT.get(name, "await "))
        assert first_wait < 0 or reserve < first_wait, f"{name} waits before it reserves"


def test_a_dialog_comes_before_the_reservation():
    source = _source("editor_widget.js")
    for name in ("_deleteSceneWithinGesture", "_deleteItemsInLaneWithinGesture", "_setPromptChannelTemplateWithinGesture"):
        body = _method_body(source, name)
        assert body.find("confirm(") < body.find("_reserveRunCutoff"), name


def test_add_frame_to_guides_freezes_its_target_at_the_click():
    source = _source("editor_widget.js")
    body = _method_body(source, "_addClipFrameToGuidesWithinGesture")
    frozen_line = "const pressedPlayhead = pressed ? pressed.playhead : this.playhead;"
    frozen = body.index(frozen_line)
    assert "this.playhead" not in body[frozen + len(frozen_line):]
    assert "sceneId: pressedSceneId" in body
    assert "this._placeGuideFromAsset(" in body
    # A menu freezes its values when it opens, not at the pick (Plan A Phase 2).
    menu = _method_body(source, "_openViewPaneMenu")
    assert "playhead: this.playhead" in menu
    assert "this._addClipFrameToGuides(hit.data, pressedForGuide)" in source
    # The shared tail reads only the frozen values and never reserves (R6: each
    # caller reserves at its click).
    tail = _method_body(source, "_placeGuideFromAsset")
    assert "this.playhead" not in tail
    assert "_reserveRunCutoff" not in tail
    assert "frame_index: pressedPlayhead" in tail
    for caller in ("_addClipFrameToGuidesWithinGesture", "_addViewImageToGuidesWithinGesture",
                   "_addViewFrameToGuidesWithinGesture"):
        assert "this._placeGuideFromAsset(" in _method_body(source, caller), caller


def test_the_r5_noop_sites():
    source = _source("editor_widget.js")
    assert source.count("cutoffItemOfTurn?.noop?.()") == 1
    assert source.count("queuedDiagnostics?.cutoffItem?.noop?.()") == 1
    body = _method_body(source, "_applyReferenceHistoryOperations")
    assert body.count("diagnostics?.cutoffItem?.noop?.()") == 2
    assert "saveItem.noop?.()" in _source("prompt_edit_intent.js")


def test_the_run_reading_gallery_writes_carry_their_item_from_enqueue():
    gallery = _source("shared_asset_gallery.js")
    assert gallery.count('{ cutoffLabel: "asset delete" }') == 1
    assert gallery.count('{ cutoffLabel: "empty trash" }') == 1
    for host in ("editor_widget.js", "editor_node_controller.js"):
        assert "openCutoffItem:" in _source(host), host


def test_the_seal_never_repaints_the_timeline_inside_the_click():
    """Measured live (2026-12-07, build A): the open bar's commit repainted the timeline
    inside the seal, 62-73 ms between the click and the POST on Testground."""
    source = _source("editor_widget.js")
    body = _method_body(source, "_commitFocusedForRun")
    assert "_commitOpenPromptBar({ deferRepaint: true })" in body
    assert "_renderTimeline" not in body
    bar = source[source.index("const commit = ({ close = true, retryRefused = true, deferRepaint = false } = {}) => {"):]
    bar = bar[:bar.index("if (close) this._hidePromptEditor();")]
    # A row already sending this revision sends nothing new: no repaint at all.
    assert "const sends = !row.pending || row.revision !== row.submittedRevision;" in bar
    assert "if (!close && sends)" in bar
    assert "if (deferRepaint) this._scheduleTimelineRepaint();" in bar


_PAINT_HARNESS = r"""
globalThis.document = { activeElement: null };
class Harness {
%s
  _clearPlaybackWarmOverlay() {} _reconcileSelection() {} _buildTrackLayout() {}
  _renderTimeline() { this.paints.push("timeline"); }
  _renderViewportFrame() { this.paints.push("viewport"); }
  _refreshOpenManagementPanels() {}
  _commitOpenPromptBar() { this._renderSceneAfterLocalMutation({ viewport: false }); }
}
const h = new Harness(); h.paints = [];
h._promptEditorEl = null;
h._promptPanelHandle = { commitFocused: () => h._renderSceneAfterLocalMutation({ viewport: true }) };
h._commitFocusedForRun();
const inside = [...h.paints];
await new Promise((r) => setTimeout(r, 0));
h._renderSceneAfterLocalMutation({ viewport: false });
console.log(JSON.stringify({ inside, after: h.paints }));
"""


def test_a_save_the_seal_starts_paints_the_scene_on_the_next_frame():
    """Audit M3: when the seal's commit sends (unsent text in the bar or a panel box),
    the save path's `_renderSceneAfterLocalMutation` runs inside the click. It must
    paint once, on the next frame, never between the click and the POST."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required")
    source = _source("editor_widget.js")
    methods = "\n".join(_method_body(source, name) for name in
                        ("_commitFocusedForRun", "_renderSceneAfterLocalMutation"))
    result = subprocess.run([node, "--input-type=module"], input=_PAINT_HARNESS % methods,
                            capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["inside"] == []
    # One deferred paint (with the viewport, since one caller asked for it), then an
    # ordinary paint outside the seal runs at once.
    assert out["after"] == ["timeline", "viewport", "timeline"]


# -- Part 1.4: the Sonder App ---------------------------------------------------------------

def test_every_app_controls_write_site_goes_through_run_write():
    """The panel's Controls writes open their item at the gesture (`runWrite`) when the
    host can (the Sonder App's `openRunWrite`); the plain `track` path stays only as
    the fallback for hosts and tests without one."""
    panel = _source("editor_controls_panel.js")
    for site in ('runWrite("Controls change", item => commitWork(', 'return runWrite("Controls change", item => Promise.resolve()'):
        assert site in panel, site
    for name, needle in (("controls_modes.js", 'runWrite("Mode choice"'), ("controls_modes_manage.js", 'runWrite("Mode choice"'),
                         ("controls_manage.js", 'runWrite("Controls change"'), ("controls_restore.js", 'runWrite("Controls restore"')):
        source = _source(name)
        assert needle in source, name
    assert _source("controls_choice_apply.js").count("if (runWrite) return runWrite(") == 1
    # A Mode choice the server already held is a verified no-op (R5).
    assert "isNoop: choiceIsNoop" in _source("controls_modes.js")
    assert "isNoop: choiceIsNoop" in _source("controls_modes_manage.js")
    remote = _source("controls_host_remote.js")
    assert 'category: "controls", scope: "session"' in remote
    assert "cutoffItem?.headers?.()" in remote


def test_the_app_generate_seals_in_the_click_task():
    body = _method_body(_source("sdk_host.js"), "_generate")
    post = body.index("this._fetch(this._sessionPath(")
    before = body[:post]
    assert "await" not in before.replace("async _generate", ""), "nothing is awaited before the POST"
    # `withId` (Part 2.3): with nothing pending the children still share a pool id.
    assert before.index("if (!committed)") < before.index('seal({ kind: "sdk", withId: true })') \
        < before.index("this._takeDirty()")
    # The click's Controls commit runs before any repaint the click causes (audit):
    # generate() and runBranch() take it before `_setGenerating(1)`, and the toolbar's
    # holdWorkflow() commits before its own `_setGenerating(1)`.
    source = _source("sdk_host.js")
    for name in ("generate", "runBranch", "holdWorkflow"):
        method = _method_body(source, name)
        first = "commitPanelsForRun()" if name == "holdWorkflow" else "this._takeClickCommit()"
        assert method.index(first) < method.index("this._setGenerating(1)"), name
    assert "this._clickCommit ?? commitPanelsForRun()" in _method_body(source, "_takeClickCommit")
    assert "cutoff: { submission: sealed.submission" in before
    for gone in ("flushControlsPanel", "drainSaves", "_controlsHost?.flush"):
        assert gone not in body, gone
    assert "await beforeGenerate" not in _source("generate_controls.js")
    assert "beforeGenerate" not in _source("editor_top_chrome.js")


def test_app_exit_waits_in_the_editors_hook_and_pagehide_keeps_a_waiting_generate():
    widget = _source("editor_widget.js")
    exit_body = _method_body(widget, "_requestExitFullscreen")
    # Exit wait Phase 1: the App's wait is the editor's one Exit wait, its Generate
    # phase inside it (`afterEdits`) and its Launcher notice after it (`onDone`).
    assert exit_body.index("_closeEditorWaits(") < exit_body.index("host.prepare?.()") \
        < exit_body.index("await runExitWait(") < exit_body.index("await host.onDone(outcome)") \
        < exit_body.index("this._exitFullscreen()")
    assert "afterEdits: host.afterEdits || null," in exit_body
    assert 'label: "Leave anyway"' in _source("exit_wait.js")
    assert "openOn: (projectId)" in widget
    tab = _source("tab_entry.js")
    sdk = tab[tab.index("async function runSdkTab()"):tab.index("async function main()")]
    assert sdk.index("installProjectVersionFetchPatch();") < sdk.index("installRunCutoff(") < sdk.index("installOutcomeTeller(")
    assert "exitWait: {" in sdk and "onDone: outcome => appExitDone(outcome)," in sdk
    assert "await host.whenGeneratesAnswered();" in sdk and "host.cancelWaiting({ keepalive: true })" in sdk
    assert 'label: "Leave anyway"' not in sdk  # one notice, the editor's
    assert "const generating = host.generateInFlight > 0;" in sdk
    assert '|| savingValues || generating) return;' in sdk
    assert "installOutcomeTeller(" in _source("extension.js")
    assert "exitFlag?.notice?.title" in _source("sdk_landing.js")
