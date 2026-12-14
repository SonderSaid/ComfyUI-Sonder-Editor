"""Rollback Phase 4c: scene actions wait for history instead of refusing.

Two layers. The module (`web/js/scene_action_queue.js`) in node: the merge table,
order, the bound and the notice text. Then the editor's real methods on the real
`EditorWidget` prototype (as `test_scene_mutation_receipt_js.py` does), over the
real queue, the real prompt draft registry and the real notifications, with
virtual time. Only the DOM-heavy edges are stubbed: `_setActiveScene` keeps the
real guard's behavior (refuse while history is busy unless a lifecycle owns the
switch) and records the switch.
Plan: Memories/plans/write-pipeline-part2-4c-2026-12.md.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "web/js/scene_action_queue.js").as_uri()


def _node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    result = subprocess.run([node, "--input-type=module"], input=script,
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout.strip().splitlines()[-1])


def _module(body: str):
    return _node(f"""
const M = await import({json.dumps(MODULE)});
const {{ SceneActionQueue, SCENE_RELATIVE_FIELDS, sceneActionNotice }} = M;
let clock = 0;
const timers = [];
const q = () => new SceneActionQueue({{ clock: () => clock, setTimer: (fn, ms) => {{ timers.push({{ fn, at: clock + ms }}); return timers.length; }}, clearTimer: () => {{}} }});
const shape = (queue) => queue.items().map((item) => item.kind === "navigate" ? ["nav", item.base, item.step]
    : item.kind === "remote" ? ["remote", item.values] : ["life", item.label]);
const out = {{}};
{body}
console.log(JSON.stringify(out));
""")


# ── The module: the merge table, row by row ─────────────────────────────────


def test_prev_next_onto_a_waiting_navigation_adds_its_step():
    out = _module("""
const queue = q();
queue.pushNavigation({ step: 1 }); queue.pushNavigation({ step: 1 });
out.two = shape(queue);
queue.pushNavigation({ step: -1 });
out.back = shape(queue);
const row = q(); row.pushNavigation({ target: "C" }); row.pushNavigation({ step: 1 });
out.fromRow = shape(row);
""")
    assert out["two"] == [["nav", None, 2]]
    assert out["back"] == [["nav", None, 1]]
    # Counted from the waiting target.
    assert out["fromRow"] == [["nav", "C", 1]]


def test_a_switcher_row_replaces_a_waiting_navigation():
    out = _module("""
const queue = q(); queue.pushNavigation({ step: 1 }); queue.pushNavigation({ step: 1 });
queue.pushNavigation({ target: "D" });
out.shape = shape(queue);
""")
    assert out["shape"] == [["nav", "D", 0]]


def test_a_user_navigation_after_a_remote_takes_its_scene_not_its_other_fields():
    out = _module("""
const queue = q();
queue.pushRemote({ scene_id: "B", selection_start: 3, render_queue_active: false });
const { stripped, item } = queue.pushNavigation({ target: "C" });
out.shape = shape(queue); out.stripped = !!stripped; out.flag = item.strippedRemote;
const plain = q(); plain.pushRemote({ selection_start: 3 }); out.plainStripped = !!plain.pushNavigation({ step: 1 }).stripped;
out.plain = shape(plain);
""")
    assert out["shape"] == [["remote", {"render_queue_active": False}], ["nav", "C", 0]]
    assert out["stripped"] is True and out["flag"] is True
    # A remote naming no scene runs first, on the scene its fields were set in.
    assert out["plainStripped"] is False
    assert out["plain"] == [["remote", {"selection_start": 3}], ["nav", None, 1]]


def test_a_remote_left_empty_by_a_navigation_is_removed():
    # Found live: a remote naming only its scene and scene-relative fields, then
    # Next, left an empty remote item that still counted as deferred state.
    out = _module("""
const queue = q();
queue.pushRemote({ scene_id: "B", selection_start: 12, selection_end: 30 });
const { stripped, item } = queue.pushNavigation({ step: 1 });
out.shape = shape(queue); out.stripped = !!stripped; out.flag = item.strippedRemote;
out.hasRemote = queue.hasRemote();
""")
    assert out["shape"] == [["nav", None, 1]]
    assert out["stripped"] is True and out["flag"] is True
    assert out["hasRemote"] is False


def test_a_user_navigation_otherwise_is_appended():
    out = _module("""
const queue = q();
queue.pushLifecycle({ label: "create scene" });
queue.pushNavigation({ step: -1 });
out.shape = shape(queue);
""")
    assert out["shape"] == [["life", "create scene"], ["nav", None, -1]]


def test_a_remote_naming_a_scene_drops_every_waiting_navigation():
    out = _module("""
const queue = q();
queue.pushNavigation({ step: 1 });
queue.pushLifecycle({ label: "create scene" });
queue.pushNavigation({ target: "C" });
queue.pushRemote({ scene_id: "D", selection_start: 1 });
const tailMerge = q();
tailMerge.pushNavigation({ step: 1 });
tailMerge.pushRemote({ scene_id: "B", selection_start: 2, selection_end: 4 });
const r = tailMerge.pushRemote({ scene_id: "C", selection_end: 9 });
out.appended = shape(queue);
out.merged = shape(tailMerge);
out.dropped = r.droppedNavigations.length;
""")
    assert out["appended"] == [["life", "create scene"], ["remote", {"scene_id": "D", "selection_start": 1}]]
    # Today's merge: the older scene's relative fields go with its scene.
    assert out["merged"] == [["remote", {"scene_id": "C", "selection_end": 9}]]
    assert out["dropped"] == 0   # the one navigation went with the first remote


def test_a_newer_remote_scene_takes_the_scene_of_earlier_remotes_audit_3():
    """[remote B, create] + remote C -> [remote (B's fields, no scene), create, remote C]."""
    out = _module("""
const queue = q();
queue.pushRemote({ scene_id: "B", selection_start: 3, render_queue_active: true });
queue.pushLifecycle({ label: "create scene" });
queue.pushRemote({ scene_id: "C", selection_start: 5 });
out.shape = shape(queue);
""")
    assert out["shape"] == [["remote", {"render_queue_active": True}], ["life", "create scene"],
                            ["remote", {"scene_id": "C", "selection_start": 5}]]


def test_a_remote_without_a_scene_merges_into_a_tail_remote_or_is_appended():
    out = _module("""
const queue = q();
queue.pushRemote({ scene_id: "B", selection_start: 3 });
queue.pushRemote({ selection_end: 7 });
out.merged = shape(queue);
queue.pushLifecycle({ label: "attach prompt Reference" });
queue.pushNavigation({ step: 1 });
queue.pushRemote({ render_queue_active: false });
out.appended = shape(queue);
""")
    assert out["merged"] == [["remote", {"scene_id": "B", "selection_start": 3, "selection_end": 7}]]
    # A remote naming no scene does not cancel the author's navigation.
    assert out["appended"][-2:] == [["nav", None, 1], ["remote", {"render_queue_active": False}]]


def test_lifecycle_items_are_appended_and_never_replaced():
    out = _module("""
const queue = q();
const a = queue.pushLifecycle({ label: "create scene" });
queue.pushNavigation({ step: 1 });
queue.pushRemote({ scene_id: "C" });
queue.pushLifecycle({ label: "delete active scene" });
out.shape = shape(queue);
out.settledOnce = [SceneActionQueue.settle(a, 1), SceneActionQueue.settle(a, 2)];
""")
    assert out["shape"] == [["life", "create scene"], ["remote", {"scene_id": "C"}], ["life", "delete active scene"]]
    assert out["settledOnce"] == [True, False]


def test_the_drag_buffer_goes_to_the_head_and_loses_its_scene_to_newer_intent():
    out = _module("""
const a = q(); a.pushLifecycle({ label: "create scene" });
a.pushRemote({ scene_id: "B", selection_start: 1 }, { older: true });
const b = q(); b.pushNavigation({ step: 1 });
b.pushRemote({ scene_id: "B", selection_start: 1, render_queue_active: true }, { older: true });
const c = q(); c.pushRemote({ selection_end: 9 });
c.pushRemote({ scene_id: "B", selection_end: 2, selection_start: 1 }, { older: true });
out.a = shape(a); out.b = shape(b); out.c = shape(c);
""")
    assert out["a"] == [["remote", {"scene_id": "B", "selection_start": 1}], ["life", "create scene"]]
    assert out["b"] == [["remote", {"render_queue_active": True}], ["nav", None, 1]]
    # Under a head remote, the newer head's fields win.
    assert out["c"] == [["remote", {"scene_id": "B", "selection_end": 9, "selection_start": 1}]]


def test_scene_relative_fields_are_one_list():
    out = _module("out.fields = SCENE_RELATIVE_FIELDS;")
    assert out["fields"] == ["selection_start", "selection_end", "pre_context_frames",
                             "post_context_frames", "mask_pre_offset", "mask_post_offset"]
    widget = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    assert '"pre_context_frames", "post_context_frames",\n                    "mask_pre_offset"' not in widget


def test_the_bound_is_timed_from_the_latest_press():
    out = _module("""
let fired = 0;
const queue = new SceneActionQueue({ clock: () => clock, onBound: () => { fired += 1; },
    setTimer: (fn, ms) => { timers.push({ fn, at: clock + ms }); return timers.length; }, clearTimer: () => {} });
queue.pushNavigation({ step: 1 });
clock = 40000; queue.pushNavigation({ step: 1 });
clock = 60000; out.at60 = queue.expiredNavigations().length;
clock = 100000; out.at100 = queue.expiredNavigations().length;
out.dueLast = timers[timers.length - 1].at;
""")
    assert out == {"at60": 0, "at100": 1, "dueLast": 100000}


def test_the_notice_text():
    out = _module("""
const name = () => "Scene 3";
const queue = q(); queue.pushNavigation({ target: "C" });
out.one = sceneActionNotice(queue.items(), { cause: "Undo", targetName: name });
const life = q(); life.pushLifecycle({ label: "delete active scene", noticeLabel: "Delete “Scene 2”" });
out.life = sceneActionNotice(life.items(), { cause: "Redo" });
life.pushNavigation({ step: 1 });
out.several = sceneActionNotice(life.items(), { cause: "the current scene change", targetName: name });
const remote = q(); remote.pushRemote({ scene_id: "B" });
out.remote = sceneActionNotice(remote.items(), {});
""")
    assert out["one"] == {"message": "Switching to “Scene 3” after Undo finishes.", "detail": None, "navigates": True}
    assert out["life"] == {"message": "Delete “Scene 2” will run after Redo finishes.", "detail": None,
                           "navigates": False}
    assert out["several"] == {"message": "2 scene actions will run after the current scene change finishes.",
                              "detail": "Delete “Scene 2” · Switch to “Scene 3”", "navigates": True}
    assert out["remote"] is None


# ── The editor, on its real methods ─────────────────────────────────────────


def _editor(body: str):
    widget_url = (ROOT / "web/js/editor_widget.js").as_uri()
    queue_url = (ROOT / "web/js/project_mutation_queue.js").as_uri()
    notices_url = (ROOT / "web/js/editor_notifications.js").as_uri()
    intent_url = (ROOT / "web/js/prompt_edit_intent.js").as_uri()
    return _node(f"""
// Virtual time.
let now = 1_000_000;
const timers = [];
let timerSeq = 0;
const realSetImmediate = setImmediate;
Date.now = () => now;
globalThis.setTimeout = (fn, ms = 0, ...args) => {{
  const id = ++timerSeq; timers.push({{ id, at: now + Math.max(0, Number(ms) || 0), fn, args }}); return id; }};
globalThis.clearTimeout = (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }};
globalThis.setInterval = () => 0; globalThis.clearInterval = () => {{}};
const tick = () => new Promise((resolve) => realSetImmediate(resolve));
const flush = async () => {{ for (let i = 0; i < 8; i += 1) await tick(); }};
async function advance(ms) {{
  const until = now + ms;
  for (;;) {{
    await flush();
    timers.sort((a, b) => a.at - b.at || a.id - b.id);
    if (!timers.length || timers[0].at > until) break;
    const timer = timers.shift(); now = Math.max(now, timer.at); timer.fn(...timer.args);
  }}
  now = until; await flush();
}}
globalThis.window = {{ comfyAPI: {{ api: {{ api: {{ apiURL: (path) => path }} }} }},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }} }};
globalThis.location = {{ href: "http://test/" }};
globalThis.requestAnimationFrame = () => 0;
globalThis.alert = (message) => dialogs.push(["alert", message]);
globalThis.confirm = (message) => {{ dialogs.push(["confirm", message]); return confirmAnswer; }};
let confirmAnswer = true;
const dialogs = [];

const {{ EditorWidget }} = await import({json.dumps(widget_url)});
const {{ ProjectMutationQueue }} = await import({json.dumps(queue_url)});
const notifications = await import({json.dumps(notices_url)});
const I = await import({json.dumps(intent_url)});
const shown = [];
notifications.subscribe((list) => {{
  for (const item of list) {{
    const seen = shown.find((s) => s.id === item.id);
    if (seen) {{ Object.assign(seen, {{ message: item.message, detail: item.detail, tier: item.tier,
      actions: (item.actions || []).map((a) => a.label) }}); continue; }}
    shown.push({{ id: item.id, tier: item.tier, message: item.message, detail: item.detail, source: item.source,
      actions: (item.actions || []).map((a) => a.label), fns: item.actions || [] }});
  }}
}});
let live = [];
notifications.subscribe((list) => {{ live = list.map((item) => item.source); }});
const said = () => shown.filter((n) => n.tier !== "progress").map((n) => n.message);
const REFUSALS = ["Finish saving, Undo, or Redo before switching scenes.",
  "Another scene change is still finishing. Try again in a moment."];

function makeWidget() {{
  const w = Object.create(EditorWidget.prototype);
  const scenes = ["A", "B", "C", "D"].map((id, i) => ({{ scene_id: id, name: "Scene " + (i + 1) }}));
  Object.assign(w, {{
    projectDir: "projects/p", scenes, activeSceneId: "A", activeScene: scenes[0],
    // Constructor state: the project's first scene read applied (Exit wait Phase 2).
    _scenesReadFor: "projects/p", _sceneLoadRetry: {{ projectDir: "", count: 0, timer: null, failed: false }},
    isDragging: false, dragType: null, _timelineMutationDepth: 0, _pendingApplyWidgetState: null,
    _projectMutationQueue: new ProjectMutationQueue(), _undoStack: [], _redoStack: [],
    _queuedHistoryOperationCount: 0, _historyStackRevision: 0, _maxUndoSteps: 50,
    selectionStart: 0, selectionEnd: 9, playhead: 0, totalFrames: 9,
    switched: [], host: {{}}, isFullscreen: true,
  }});
  w.widgetHost = {{ setValueLocal: (name, value) => {{ w.host[name] = value; }},
    setValue: (name, value) => {{ w.host[name] = value; }}, getValue: (name, d) => w.host[name] ?? d }};
  // The real guard's behavior, without the DOM work behind it.
  w._setActiveScene = function (scene, {{ lifecycleToken = null, quietRefusal = false }} = {{}}) {{
    const owns = !!(lifecycleToken && this._sceneHistoryLifecycleOwner === lifecycleToken && lifecycleToken.allowSceneSwitch);
    const changes = String(scene?.scene_id || "") !== String(this.activeSceneId || "");
    if (changes) this._commitOpenPromptBar?.();
    if (this._historyIsBusy() && !owns && changes) {{
      if (!quietRefusal) notifications.notifyInfo(REFUSALS[0], {{ source: "scene-switch-history-pending" }});
      return false;
    }}
    if (this.forceRefuse) {{ this.forceRefuse = false; return false; }}
    if (changes) {{ this._undoStack = []; this._redoStack = []; this.switched.push(scene.scene_id); }}
    this.activeSceneId = scene.scene_id; this.activeScene = scene; this.host.scene_id = scene.scene_id;
  }};
  for (const name of ["_setPlayhead", "_refreshContextInputs", "_refreshSelectionInputs", "_updateToolbar",
      "_renderTimeline", "_renderQueuePanel", "_replayDeferredProjectBackedRefresh",
      "_fetchScenes", "_clearSceneHealRetry", "_releaseRefusedHistoryStep", "_trimUndoStack"]) w[name] = () => {{}};
  w._promptContextConsumersMounted = () => false;
  w._clearRedoForNewEdit = () => {{}};
  w._promptDrafts();
  return w;
}}
// An Undo claimed and applying, as `_queueUndoWithinGesture` leaves it.
function beginUndo(w, operation = "undo") {{
  const token = w._beginQueuedHistoryWait(operation);
  w._historyOperationInFlight = true;
  return () => w._finishHistoryOperation(token);
}}
const out = {{}};
{body}
console.log(JSON.stringify(out));
""")


def test_the_plain_path_runs_at_once_as_today():
    out = _editor("""
const w = makeWidget();
const moved = w._cycleScene(1);
out.after = w.activeSceneId; out.moved = moved;
w._requestSceneNavigation({ target: w.scenes[3] });
out.row = w.activeSceneId;
const token = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true });
out.ownerAtOnce = w._sceneHistoryLifecycleOwner?.label;      // synchronous, as before
out.token = (await token).label;
out.notices = said();
""")
    assert out == {"after": "B", "moved": True, "row": "D", "ownerAtOnce": "create scene",
                   "token": "create scene", "notices": []}


def test_a_switch_during_a_slow_undo_waits_then_runs_with_a_notice():
    out = _editor("""
const w = makeWidget();
const finish = beginUndo(w);
const r = w._cycleScene(1);
out.queued = r; out.held = w.activeSceneId;
await advance(400);
out.notice = shown.filter((n) => n.source === "scene-actions-waiting").map((n) => [n.message, n.actions]);
out.busyByNotice = w._historyIsBusy();
finish();
await flush();
out.after = w.activeSceneId;
out.live = live.includes("scene-actions-waiting");
out.refusals = said().filter((m) => REFUSALS.includes(m));
""")
    assert out["queued"] is None and out["held"] == "A"
    assert out["notice"] == [["Switching to “Scene 2” after Undo finishes.", ["Stay here"]]]
    # The waiting notice does not keep history busy (only the Undo does).
    assert out["busyByNotice"] is True
    assert out["after"] == "B" and out["live"] is False and out["refusals"] == []


def test_next_twice_moves_two_scenes_a_row_replaces_it_and_the_shown_scene_cancels_it():
    out = _editor("""
let w = makeWidget(); let finish = beginUndo(w);
w._cycleScene(1); w._cycleScene(1); finish(); await flush();
out.two = w.activeSceneId;
w = makeWidget(); finish = beginUndo(w);
w._cycleScene(1); w._requestSceneNavigation({ target: w.scenes[3] }); finish(); await flush();
out.row = w.activeSceneId;
w = makeWidget(); finish = beginUndo(w);
w._cycleScene(1); w._requestSceneNavigation({ target: w.scenes[0] }); finish(); await flush();
out.same = [w.activeSceneId, w.switched];
""")
    assert out["two"] == "C"
    assert out["row"] == "D"
    # Choosing the scene on screen replaces the waiting switch (audit 7).
    assert out["same"] == ["A", []]


def test_actions_run_in_the_order_pressed():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
const order = [];
w._runVersionedProjectMutation = async () => { order.push("create POST on " + w.activeSceneId); return { payload: { scene_id: "NEW", name: "Scene 5" }, requestId: "" }; };
w._notifyMutationRefusal = () => {};
w._cycleScene(1);
const create = w._createScene();
w._cycleScene(-1);
finish(); await flush(); await create; await flush();
out.order = order; out.switched = w.switched; out.active = w.activeSceneId;
out.owner = w._sceneHistoryLifecycleOwner || null;
""")
    # Next -> B; create on B jumps to NEW; Previous from NEW (last) -> D.
    assert out["order"] == ["create POST on B"]
    assert out["switched"] == ["B", "NEW", "D"]
    assert out["owner"] is None


def test_exit_cancels_waiting_switches_is_not_blocked_and_keeps_the_remote_state():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._drainProjectMutations = async () => {};
w._hidePromptEditor = () => {}; w._stopPlayback = () => {};
w._exitFullscreen = () => { w.exited = w.activeSceneId; w.isFullscreen = false; };
w._cycleScene(1); w._cycleScene(1);
w.applyWidgetState({ render_queue_active: false, selection_start: 4 });
w.isDragging = true;                           // an R3 hold is up at Exit (audit 9)
await w._requestExitFullscreen({ reason: "toolbar" });
out.exitedOn = w.exited; out.host = w.host; out.selection = w.selectionStart;
w.isDragging = false;
finish(); await flush();
out.after = w.activeSceneId; out.switched = w.switched; out.warnings = said();
""")
    assert out["exitedOn"] == "A"
    assert out["host"] == {"render_queue_active": False, "selection_start": 4}
    assert out["selection"] == 4
    assert out["after"] == "A" and out["switched"] == [] and out["warnings"] == []


def test_exit_cancelling_a_waiting_delete_says_so_once():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._drainProjectMutations = async () => {}; w._hidePromptEditor = () => {}; w._stopPlayback = () => {};
w._exitFullscreen = () => { w.isFullscreen = false; };
w._runVersionedProjectMutation = async () => { throw new Error("must not run"); };
const del = w._deleteScene(w.scenes[0]);
await flush();
await w._requestExitFullscreen({});
await del; finish(); await flush();
out.dialogs = dialogs.map((d) => d[0]); out.warnings = said();
out.scenes = w.scenes.length;
""")
    assert out["dialogs"] == ["confirm"]
    assert out["warnings"] == ["Delete “Scene 1” was cancelled: the editor closed."]
    assert out["scenes"] == 4


def test_while_closed_a_waiting_action_is_refused_and_a_remote_still_queues():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._closeEditorWaits("fullscreen_exit");
out.nav = w._cycleScene(1);
out.life = await w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
w.applyWidgetState({ scene_id: "C" });
out.deferred = w.hasDeferredWidgetState();
finish(); await flush();
out.active = w.activeSceneId;
out.warnings = said();
w._openEditorWaits();
""")
    # Audit L3: a confirmed action refused while closing is told, as R9 tells
    # one it cancels; the switch is refused silently.
    assert out == {"nav": False, "life": None, "deferred": True, "active": "C",
                   "warnings": ["New scene was cancelled: the editor closed."]}


def test_a_project_switch_and_destroy_drop_everything():
    out = _editor("""
let w = makeWidget(); let finish = beginUndo(w);
w._cycleScene(1); w.applyWidgetState({ scene_id: "C" });
const life = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
w._closeEditorWaits("project_switch"); w._openEditorWaits();
out.switchLife = await life; out.switchDeferred = w.hasDeferredWidgetState();
finish(); await flush(); out.switchActive = w.activeSceneId;
out.switchWarnings = said();
w = makeWidget(); finish = beginUndo(w);
w._cycleScene(1); w.applyWidgetState({ scene_id: "C" });
w._destroyed = true; w._closeEditorWaits("destroy");
finish(); await flush(); out.destroyActive = w.activeSceneId;
out.timers = timers.length;
""")
    assert out["switchLife"] is None and out["switchDeferred"] is False and out["switchActive"] == "A"
    # The remote named C after the press, so it took the switch first.
    assert out["switchWarnings"] == ["Another window changed the scene; your switch was not made.",
                                     "New scene was cancelled: the project changed."]
    assert out["destroyActive"] == "A"


def test_a_wake_raised_inside_the_drain_runs_nothing_twice():
    """R10: committing the bar announces a save synchronously, whose listener
    wakes the queue while it drains."""
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
let commits = 0;
w._promptEditorCommit = () => { commits += 1; w._runWaitingSceneActions(); };
const resolved = [];
w._cycleScene(1);
const life = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true });
life.then((t) => resolved.push(t?.label));
finish(); await flush();
out.active = w.activeSceneId; out.resolved = resolved; out.switched = w.switched;
out.owner = w._sceneHistoryLifecycleOwner?.label;
""")
    assert out["active"] == "B" and out["switched"] == ["B"]
    assert out["resolved"] == ["create scene"] and out["owner"] == "create scene"


def test_a_released_switch_waits_for_the_save_its_own_bar_commit_starts():
    """The behavioral backstop: the bar commit makes a waiting save, and the
    focus flush is modelled as leaving a pending history entry. That models the
    contract (the drain re-checks busy after the flush), not a real writer: the
    Prompt panel's flush starts a prompt save, and item-editor writes push
    non-pending entries (see the R11 test below). Neither refusal is told."""
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
const drafts = w._promptDrafts(); const doc = (text) => ({ text });
const gates = []; const gate = () => { let open; const held = new Promise((r) => open = r); gates.push(open); return held; };
const sentOn = [];
const save = async () => { sentOn.push(w.activeSceneId); return await gate(); };
const put = (value) => I.touchPromptDraft(drafts, "k", { documents: { visual: { shown: doc("base"), value: doc(value) } } });
put("one"); void I.savePromptDraft(drafts, "k", save);              // in flight
let typed = "two";
w._promptEditorCommit = () => { if (!typed) return; put(typed); typed = null; void I.savePromptDraft(drafts, "k", save); };
let entry = null;
w._promptPanelHandle = { flushFocused: () => { if (entry) return; entry = w._pushUndo ? null : null;
  entry = { label: "frames", pending: true, sceneId: "A" }; w._undoStack.push(entry); return true; } };
w._cycleScene(1);
finish(); await flush();
out.heldBySave = w.activeSceneId;
gates[0](true); await flush();
out.heldByWrite = w.activeSceneId;
w._discardUndoEntry(entry); await flush();
out.before = w.activeSceneId;
gates[1](true); await flush();
out.after = w.activeSceneId; out.sentOn = sentOn;
out.refusals = said().filter((m) => REFUSALS.includes(m));
""")
    assert out["heldBySave"] == "A"
    assert out["sentOn"] == ["A", "A"]
    assert out["after"] == "B" and out["refusals"] == []


def test_focus_is_flushed_before_a_released_switch_and_its_write_keeps_its_scene():
    """R11: an item-editor field still focused when the switch is released.
    As the real item-editor writes do (audit L4), its change handler pushes a
    committed Undo step and queues a write that names the scene it was typed
    in; history is not busy, so the switch does not wait for the write. What
    R11 guarantees is the blur before leaving: the value goes to scene A."""
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
const written = [];
const field = { tagName: "INPUT", blur() { globalThis.document.activeElement = globalThis.document.body;
  out.blurredOn = w.activeSceneId;
  w._undoStack.push({ label: "item field", sceneId: w.activeSceneId });
  const sceneAtWrite = w.activeSceneId;
  void w._projectMutationQueue.enqueue({ key: "field", run: () => new Promise((r) => setTimeout(r, 50)) })
    .then(() => { written.push(sceneAtWrite); }); } };
globalThis.document = { body: {}, activeElement: field };
w.container = { contains: (el) => el === field };
w._cycleScene(1);
finish(); await flush();
out.during = w.activeSceneId;
await advance(60);
out.after = w.activeSceneId; out.written = written;
""")
    assert out == {"blurredOn": "A", "during": "B", "after": "B", "written": ["A"]}


def test_a_refusal_from_set_active_scene_in_the_drain_is_put_back_silently():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1);
w.forceRefuse = true;
finish(); await flush();
out.held = w.activeSceneId; out.waiting = w._sceneActions.size; out.notices = said();
w._runWaitingSceneActions(); await flush();
out.after = w.activeSceneId;
""")
    assert out == {"held": "A", "waiting": 1, "notices": [], "after": "B"}


def test_a_stalled_prompt_apply_refuses_at_the_press_and_at_the_idle_wake():
    out = _editor("""
const w = makeWidget();
const stalled = { label: "apply", pending: true, sceneId: "A" };
w._undoStack.push(stalled);
out.nav = w._cycleScene(1);
out.atPress = said();
out.create = await w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
// One slot per source: the second refusal replaces the first's text.
out.atPress.push(...said());
// The same state reached after the press: the write that was in flight answers
// and its caller leaves the entry pending.
const w2 = makeWidget();
const entry = { label: "apply", pending: true, sceneId: "A" };
w2._undoStack.push(entry);
let release; const held = new Promise((r) => release = r);
w2._projectMutationQueue = new ProjectMutationQueue({ onIdle: () => w2._scheduleSceneActionWake() });
void w2._projectMutationQueue.enqueue({ key: "k", run: () => held });
const life = w2._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
w2._cycleScene(1);
w2.applyWidgetState({ scene_id: "C" });
release(); await advance(5);
out.idleLife = await life;
out.idle = shown.filter((n) => n.tier !== "progress" && n.source !== "scene-actions-stalled-pending").map((n) => n.message)
  .concat(shown.filter((n) => n.source === "scene-actions-stalled-pending").map((n) => n.message));
out.remoteKept = w2.hasDeferredWidgetState();
""")
    assert out["nav"] is False and out["create"] is None
    assert out["atPress"] == [
        "Switching scenes is waiting on an unresolved Prompt Apply. Reopen Apply and save or discard that draft first.",
        "New scene is waiting on an unresolved Prompt Apply. Reopen Apply and save or discard that draft first."]
    assert out["idleLife"] is None
    # The remote state that named C took the navigation; it keeps waiting.
    assert out["idle"] == ["Another window changed the scene; your switch was not made.",
                           "New scene is waiting on an unresolved Prompt Apply. Reopen Apply and save or discard that draft first."]
    assert out["remoteKept"] is True


def test_an_entry_being_reconciled_is_not_stalled_audit_1():
    out = _editor("""
const w = makeWidget();
const entry = { label: "apply", pending: true, sceneId: "A", reconciling: true };
w._undoStack.push(entry);
const life = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true });
await advance(10);
out.refused = said();
delete entry.reconciling; w._commitUndoEntry(entry);
out.token = (await life)?.label;
""")
    assert out == {"refused": [], "token": "create scene"}


def test_the_reconcile_marks_its_entry_for_its_reads():
    out = _editor("""
const w = makeWidget();
const entry = { label: "apply", pending: true };
const seen = [];
w._fetchScenes = async () => { seen.push(entry.reconciling); return false; };
w._fetchReferences = async () => { seen.push(entry.reconciling); return null; };
await w._refreshAndReconcilePromptSetupIdentityCreates(entry, [], []);
out.seen = seen; out.after = "reconciling" in entry;
""")
    assert out == {"seen": [True, True], "after": False}


def test_a_dropped_navigation_that_took_a_remote_scene_writes_the_active_scene_back():
    """Audit 11: a mounted tab's host applied the remote first."""
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w.applyWidgetState({ scene_id: "C", render_queue_active: true });
w.host.scene_id = "C";                       // the tab applied it before the editor saw it
w._cycleScene(1);
w._stayOnCurrentScene();
out.host = w.host.scene_id;
finish(); await flush();
out.active = w.activeSceneId; out.render = w.renderQueueActive;
""")
    assert out == {"host": "A", "active": "A", "render": True}


def test_delete_confirms_at_the_press_and_runs_after_the_undo():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
const posts = [];
w._runVersionedProjectMutation = async (url) => { posts.push(url); return { payload: {}, requestId: "" }; };
w._fetchScenes = async ({ sceneHistoryLifecycleToken }) => {
  w.scenes = w.scenes.filter((s) => s.scene_id !== "A");
  w._setActiveScene(w.scenes[0], { lifecycleToken: sceneHistoryLifecycleToken }); return true; };
const del = w._deleteScene();
await flush();
out.atPress = { dialogs: dialogs.map((d) => d[0]), posts: posts.length };
finish(); await del; await flush();
out.after = { posts: posts.length, active: w.activeSceneId, owner: w._sceneHistoryLifecycleOwner || null };
out.refusals = said().filter((m) => REFUSALS.includes(m));
""")
    assert out["atPress"] == {"dialogs": ["confirm"], "posts": 0}
    assert out["after"] == {"posts": 1, "active": "B", "owner": None}
    assert out["refusals"] == []


def test_a_waiting_delete_is_dropped_if_its_scene_went_or_it_would_be_the_last():
    out = _editor("""
let w = makeWidget(); let finish = beginUndo(w);
w._runVersionedProjectMutation = async () => { throw new Error("must not run"); };
let del = w._deleteScene();
await flush();
w.scenes = w.scenes.filter((s) => s.scene_id !== "A");     // gone meanwhile
finish(); await del;
out.gone = said();
shown.length = 0;
w = makeWidget(); w.scenes = w.scenes.slice(0, 2); finish = beginUndo(w);
const posts = [];
w._runVersionedProjectMutation = async (url) => { posts.push(url); return { payload: {}, requestId: "" }; };
w._fetchScenes = async () => { w.scenes = w.scenes.filter((s) => !posts.some((p) => p.endsWith(s.scene_id))); return true; };
const first = w._deleteScene(w.scenes[0]);                 // active: waits
const second = w._deleteScene(w.scenes[1]);                // non-active: runs now
await flush();
finish(); await first; await second; await flush();
out.last = said(); out.posts = posts.length;
""")
    assert out["gone"] == ["Delete “Scene 1” was cancelled: the scene is already gone."]
    assert out["posts"] == 1
    assert out["last"] == ["Cannot delete the last scene."]


def test_duplicate_runs_after_the_undo_and_jumps_only_if_still_active():
    out = _editor("""
let w = makeWidget(); let finish = beginUndo(w);
w._runVersionedProjectMutation = async () => ({ payload: { scene_id: "COPY", name: "copy" }, requestId: "" });
w._notifyMutationRefusal = () => {};
let dup = w._duplicateScene();
finish(); await dup; await flush();
out.jumped = w.activeSceneId;
w = makeWidget(); finish = beginUndo(w);
w._runVersionedProjectMutation = async () => ({ payload: { scene_id: "COPY", name: "copy" }, requestId: "" });
dup = w._duplicateScene();
w._cycleScene(1);                                         // after it: runs after the copy
w.applyWidgetState({ scene_id: "C" });                    // before the copy runs? no: after
finish(); await dup; await flush();
out.second = [w.activeSceneId, w.switched];
w = makeWidget(); finish = beginUndo(w);
w._runVersionedProjectMutation = async () => ({ payload: { scene_id: "COPY", name: "copy" }, requestId: "" });
w.applyWidgetState({ scene_id: "C" });                    // a remote switch queued first
dup = w._duplicateScene();
finish(); await dup; await flush();
out.notActive = [w.activeSceneId, w.scenes.map((s) => s.scene_id)];
""")
    assert out["jumped"] == "COPY"
    assert out["second"][0] == "C"
    # The target is no longer active when it runs: the copy is made, no jump.
    assert out["notActive"] == ["C", ["A", "B", "C", "D", "COPY"]]


def test_a_scene_bound_prompt_action_is_dropped_if_the_scene_changed_first():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1);
const format = w._awaitSceneLifecycle("change prompt context profile", { sceneBound: true, noticeLabel: "Prompt format change" });
const quiet = w._awaitSceneLifecycle("select custom prompt profile", { sceneBound: true, noticeLabel: "Prompt format change", dropNotice: false });
finish(); await flush();
out.format = await format; out.quiet = await quiet; out.active = w.activeSceneId;
out.warnings = said();
const w2 = makeWidget(); const finish2 = beginUndo(w2);
const kept = w2._awaitSceneLifecycle("attach prompt Reference", { sceneBound: true, noticeLabel: "Attach" });
finish2(); out.kept = (await kept)?.label;
""")
    assert out["format"] is None and out["quiet"] is None and out["active"] == "B"
    assert out["warnings"] == ["Prompt format change cancelled: the scene changed."]
    assert out["kept"] == "attach prompt Reference"


def test_a_remote_wins_over_an_older_user_navigation_and_a_newer_press_takes_its_scene():
    out = _editor("""
let w = makeWidget(); let finish = beginUndo(w);
w._cycleScene(1); w.applyWidgetState({ scene_id: "C", selection_start: 2 });
finish(); await flush();
out.remoteWins = [w.activeSceneId, w.selectionStart, said()];
shown.length = 0;
w = makeWidget(); finish = beginUndo(w);
w.applyWidgetState({ scene_id: "C", selection_start: 2, render_queue_active: false });
w._cycleScene(-1);
finish(); await flush();
out.pressWins = [w.activeSceneId, w.selectionStart, w.renderQueueActive];
""")
    assert out["remoteWins"] == ["C", 2, ["Another window changed the scene; your switch was not made."]]
    # Previous from A wraps to D; the remote's other field still applied.
    assert out["pressWins"] == ["D", 0, False]


def test_release_is_held_during_a_drag_and_a_timeline_commit():
    out = _editor("""
let w = makeWidget(); let finish = beginUndo(w);
w._cycleScene(1); w.isDragging = true;
finish(); await flush();
out.dragHeld = w.activeSceneId;
w.isDragging = false; w._flushDeferredDragState(); await flush();
out.afterMouseUp = w.activeSceneId;
w = makeWidget(); finish = beginUndo(w);
w._cycleScene(1);
let release; const held = new Promise((r) => release = r);
w._withMutationGesture = (kind, fn) => fn({});
const commit = w._withTimelineMutationCommit("move", () => held);
finish(); await flush();
out.commitHeld = w.activeSceneId;
release(); await commit; await flush();
out.afterCommit = w.activeSceneId;
// A fresh press with nothing waiting and history idle runs at once, drag or not.
w.isDragging = true; w._cycleScene(1); out.freshDuringDrag = w.activeSceneId;
""")
    assert out == {"dragHeld": "A", "afterMouseUp": "B", "commitHeld": "A", "afterCommit": "B",
                   "freshDuringDrag": "C"}


def test_a_drag_buffer_predates_the_queue_and_is_transferred_once():
    out = _editor("""
const w = makeWidget(); w.isDragging = true;
w.applyWidgetState({ scene_id: "B", selection_start: 1 });         // buffered by the drag
const finish = beginUndo(w);
w.applyWidgetState({ selection_end: 7 });                          // queued: the buffer goes first
out.buffer = w._pendingApplyWidgetState; out.deferred = w.hasDeferredWidgetState();
w.isDragging = false; w._flushDeferredDragState();
finish(); await flush();
out.active = w.activeSceneId; out.sel = [w.selectionStart, w.selectionEnd];
""")
    assert out == {"buffer": None, "deferred": True, "active": "B", "sel": [1, 7]}


def test_the_bound_drops_a_navigation_and_keeps_a_lifecycle_action():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1);
const life = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
await advance(59000); out.at59 = w._sceneActions.navigations().length;
await advance(2000);
out.at61 = w._sceneActions.navigations().length; out.warnings = said();
finish(); out.life = (await life)?.label; out.active = w.activeSceneId;
""")
    assert out["at59"] == 1 and out["at61"] == 0
    assert out["warnings"] == ["Didn't switch to “Scene 2”: Undo is still running."]
    assert out["life"] == "create scene" and out["active"] == "A"


def test_stay_here_cancels_navigations_only():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1);
const life = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
w.applyWidgetState({ render_queue_active: false });
await advance(400);
const notice = shown.find((n) => n.source === "scene-actions-waiting");
out.before = [notice.message, notice.detail, notice.actions];
notice.fns.find((a) => a.label === "Stay here").fn();
await flush();
const after = shown.find((n) => n.source === "scene-actions-waiting" && n.message !== out.before[0]);
out.after = after ? [after.message, after.actions] : null;
finish(); const token = await life; out.life = token?.label;
w._endSceneHistoryLifecycle(token); await flush();
out.active = w.activeSceneId; out.render = w.renderQueueActive;
""")
    assert out["before"] == ["2 scene actions will run after Undo finishes.", "Switch to “Scene 2” · New scene",
                             ["Stay here"]]
    assert out["after"] == ["New scene will run after Undo finishes.", []]
    assert out["life"] == "create scene" and out["active"] == "A" and out["render"] is False


def test_remote_states_alone_raise_no_notice_and_keep_has_deferred_true():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w.applyWidgetState({ scene_id: "C" });
w.applyWidgetState({ selection_start: 3 });
await advance(1000);
out.notices = shown.filter((n) => n.source === "scene-actions-waiting").length;
out.deferred = w.hasDeferredWidgetState();
finish(); await flush();
out.after = [w.activeSceneId, w.selectionStart, w.hasDeferredWidgetState()];
""")
    assert out == {"notices": 0, "deferred": True, "after": ["C", 3, False]}


# ── Audit fixes (2026-12-04) ────────────────────────────────────────────────


def test_a_dialog_confirmed_after_a_waiting_switch_ran_behind_it_is_dropped_m1():
    """M1: the Prompt panel passes the scene its dialog was opened on."""
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1);
finish(); await flush();
out.active = w.activeSceneId;
// Idle now: the immediate path checks the scene too.
out.late = await w._awaitSceneLifecycle("attach prompt Reference", { sceneBound: true, sceneId: "A", noticeLabel: "Attach" });
out.owner = !!w._sceneHistoryLifecycleOwner;
out.first = said();
// And the waiting path names the dialog's scene, not the one active at the confirm.
const finish2 = beginUndo(w);
const waiting = w._awaitSceneLifecycle("change prompt context profile", { sceneBound: true, sceneId: "A", noticeLabel: "Prompt format change" });
out.waitingNow = w._sceneActions.size;
finish2(); out.waiting = await waiting;
const same = await w._awaitSceneLifecycle("attach prompt Reference", { sceneBound: true, sceneId: "B", noticeLabel: "Attach" });
out.same = same?.label; w._endSceneHistoryLifecycle(same);
out.warnings = said();
""")
    assert out["active"] == "B" and out["late"] is None and out["owner"] is False
    assert out["waitingNow"] == 0 and out["waiting"] is None
    assert out["same"] == "attach prompt Reference"
    # One source: the second notice replaces the first's text.
    assert out["first"] == ["Attach cancelled: the scene changed."]
    assert out["warnings"] == ["Prompt format change cancelled: the scene changed."]


def test_the_panel_passes_its_rendered_scene():
    from test_prompt_authoring_ux import _source
    panel = _source("web/js/editor_prompt_panel.js")
    assert panel.count("sceneBound: true, sceneId: scene?.scene_id,") == 2


def test_a_throw_in_a_released_action_is_contained_l1():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1);
const create = w._awaitSceneLifecycle("create scene", { allowSceneSwitch: true, noticeLabel: "New scene" });
w._setActiveScene = () => { throw new Error("boom"); };
const err = console.error; console.error = () => {};
try { finish(); out.threw = false; } catch (error) { out.threw = true; }
await flush();
console.error = err;
const token = await create;
out.token = token?.label; w._endSceneHistoryLifecycle(token);
out.left = w._sceneActions.size; out.busy = w._historyIsBusy();
out.warnings = said();
""")
    assert out["threw"] is False and out["token"] == "create scene"
    assert out["left"] == 0 and out["busy"] is False
    assert out["warnings"] == ["The scene switch could not run: boom."]


def test_a_remote_whose_switch_is_refused_in_the_drain_is_put_back_l2():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w.applyWidgetState({ scene_id: "C", selection_start: 2 });
w.forceRefuse = true;
finish(); await flush();
out.held = w.activeSceneId; out.waiting = w._sceneActions.size; out.deferred = w.hasDeferredWidgetState();
w._runWaitingSceneActions(); await flush();
out.after = w.activeSceneId; out.left = w._sceneActions.size; out.start = w.selectionStart;
out.notices = said();
""")
    assert out == {"held": "A", "waiting": 1, "deferred": True, "after": "C", "left": 0,
                   "start": 2, "notices": []}


def test_a_closed_waiting_notice_stays_closed_until_a_new_press_l5():
    out = _editor("""
const w = makeWidget(); const finish = beginUndo(w);
w._cycleScene(1); await advance(400);
const first = shown.find((n) => n.source === "scene-actions-waiting");
notifications.dismiss(first.id); await flush();
w._refreshSceneActionNotice(); await advance(400);
out.afterClose = live.includes("scene-actions-waiting");
w._requestSceneNavigation({ target: "D" }); await advance(400);
out.afterPress = live.includes("scene-actions-waiting");
finish(); await flush();
out.active = w.activeSceneId; out.afterRun = live.includes("scene-actions-waiting");
""")
    assert out == {"afterClose": False, "afterPress": True, "active": "D", "afterRun": False}


def test_a_drag_buffer_stripped_by_a_waiting_navigation_marks_it_l6():
    out = _module("""
const queue = q();
const { item } = queue.pushNavigation({ step: 1 });
queue.pushRemote({ scene_id: "C", selection_start: 4 }, { older: true });
out.flag = item.strippedRemote;
out.shape = shape(queue);
const plain = q(); const nav = plain.pushNavigation({ step: 1 }).item;
plain.pushRemote({ selection_start: 4 }, { older: true });
out.plainFlag = nav.strippedRemote;
""")
    assert out["flag"] is True
    assert out["shape"] == [["remote", {}], ["nav", None, 1]]
    assert out["plainFlag"] is False

def test_an_immediate_switch_flushes_the_item_on_the_source_scene():
    result = _editor("""
for (const kind of ["navigation", "remote", "lifecycle"]) {
    const w = makeWidget();
    const sequence = [];
    w._flushItemEditor = () => { w._flushItemEditor = null; sequence.push(w.activeSceneId); };
    if (kind === "navigation") w._cycleScene(1);
    if (kind === "remote") w.applyWidgetState({scene_id:"B"});
    if (kind === "lifecycle") await w._awaitSceneLifecycle("new", {allowSceneSwitch:true});
    out[kind] = [...sequence,w.activeSceneId];
}
""")
    assert result == {"navigation": ["A", "B"], "remote": ["A", "B"], "lifecycle": ["A", "A"]}
