"""Rollback Phase 4a, client side: a lost reply keeps its Undo step.

The real `_runSceneMutation`, `_queueProjectMutation`, `_postSceneMutation`,
`_runVersionedProjectMutation`, `_resolveSceneMutationReceipt` and
`_stampHistoryPostSnapshot`, over the real queue and the real
`postProjectJsonWithReconcile`. Only `fetch` is faked (the mutation POST and the
receipt GET), and time is virtual, so the 15 s and 120 s limits run at once.
Plan: Memories/plans/write-pipeline-part2-4a-2026-12.md.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    widget_url = (ROOT / "web/js/editor_widget.js").as_uri()
    queue_url = (ROOT / "web/js/project_mutation_queue.js").as_uri()
    api_url = (ROOT / "web/js/api_client.js").as_uri()
    notices_url = (ROOT / "web/js/editor_notifications.js").as_uri()
    script = f"""
import assert from 'node:assert/strict';
// Virtual time: every timer is queued and fired by the driver below in time order.
let now = 1_000_000;
const timers = [];
let timerSeq = 0;
const realSetImmediate = setImmediate;
Date.now = () => now;
globalThis.setTimeout = (fn, ms = 0, ...args) => {{
  const id = ++timerSeq;
  timers.push({{ id, at: now + Math.max(0, Number(ms) || 0), fn, args }});
  return id;
}};
globalThis.clearTimeout = (id) => {{
  const index = timers.findIndex((timer) => timer.id === id);
  if (index >= 0) timers.splice(index, 1);
}};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {{}};
const tick = () => new Promise((resolve) => realSetImmediate(resolve));
async function settle(promise) {{
  let done = false, value, error;
  promise.then((v) => {{ done = true; value = v; }}, (e) => {{ done = true; error = e; }});
  for (let guard = 0; guard < 100000; guard += 1) {{
    for (let i = 0; i < 5; i += 1) await tick();
    if (done) break;
    if (!timers.length) throw new Error('stalled with no timer');
    timers.sort((a, b) => a.at - b.at || a.id - b.id);
    const timer = timers.shift();
    now = Math.max(now, timer.at);
    timer.fn(...timer.args);
  }}
  if (error) throw error;
  return value;
}}
globalThis.window = {{
  comfyAPI: {{ api: {{ api: {{ apiURL: (path) => `http://x${{path}}` }} }} }},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
}};
globalThis.location = {{ href: 'http://test/' }};
globalThis.requestAnimationFrame = () => 0;

// The server, per scenario: what the POST does, and what each receipt query answers.
const server = {{ post: null, receipt: null, posts: [], queries: [] }};
globalThis.fetch = async (input, init = {{}}) => {{
  const url = String(input);
  if (init.signal?.aborted) throw Object.assign(new Error('aborted'), {{ name: 'AbortError' }});
  if (url.includes('/mutation-receipts/')) {{
    server.queries.push({{ url, at: now }});
    // Like a real fetch, an abort rejects the query even while the server is silent.
    const aborted = new Promise((_, reject) => init.signal?.addEventListener('abort',
      () => reject(Object.assign(new Error('aborted'), {{ name: 'AbortError' }})), {{ once: true }}));
    const answer = await Promise.race([server.receipt(url, server.queries.length), aborted]);
    if (answer === 'network') throw new TypeError('Failed to fetch');
    const http = typeof answer.status === 'number';
    return new Response(JSON.stringify(http ? answer.body : answer), {{ status: http ? answer.status : 200,
      headers: {{ 'Content-Type': 'application/json' }} }});
  }}
  const headers = new Headers(init.headers || {{}});
  server.posts.push({{ url, receipt: headers.get('X-Sonder-Receipt'),
    requestId: headers.get('X-Sonder-Request-Id'), body: JSON.parse(init.body) }});
  const outcome = await server.post(server.posts.length);
  if (outcome === 'network') throw new TypeError('Failed to fetch');
  return new Response(JSON.stringify(outcome.body), {{ status: outcome.status || 200,
    headers: {{ 'Content-Type': 'application/json', 'X-Sonder-Project-Id': 'project',
      ...(outcome.version ? {{ 'X-Sonder-Project-Modified-At': outcome.version }} : {{}}) }} }});
}};

const {{ EditorWidget }} = await import({widget_url!r});
const {{ ProjectMutationQueue }} = await import({queue_url!r});
const api = await import({api_url!r});
const notifications = await import({notices_url!r});
let shown = [];
notifications.subscribe((list) => {{
  for (const item of list) {{
    if (!shown.some((seen) => seen.id === item.id && seen.tier === item.tier))
      shown.push({{ id: item.id, tier: item.tier, message: item.message, source: item.source }});
  }}
}});
let live = [];
notifications.subscribe((list) => {{ live = list.map((item) => item.source); }});

const sceneReply = (version, extra = {{}}) => ({{ status: 200, version,
  body: {{ scene: {{ scene_id: 'scene', name: version }}, results: [], ...extra }} }});
const committed = (version) => ({{ status: 'committed', committed_version: version,
  certificate: null, reply: sceneReply(version).body }});

function makeWidget() {{
  const widget = Object.create(EditorWidget.prototype);
  Object.assign(widget, {{
    projectDir: 'projects/project', activeSceneId: 'scene',
    activeScene: {{ scene_id: 'scene' }},
    _activeMutationGesture: null, _timelineMutationDepth: 0,
    _sceneMutationInvalidationSeq: 0, _queueFetchSeq: 0,
    _projectMutationQueue: new ProjectMutationQueue(),
    _undoStack: [], _redoStack: [], _maxUndoSteps: 50,
    _writeOwner: api.createWriteOwner('test'),
    refreshes: [],
    _reconcileActiveSceneFromMutation: () => true,
    _schedulePostMutationSceneRefresh: () => {{}},
    _replayDeferredProjectBackedRefresh: () => {{}},
    _snapshotMutationDiagnostics: () => null,
    _mutationDiagnosticHeaders: () => ({{}}),
    _noteServerScene: () => {{}},
    _promptPanelHandle: null,
  }});
  widget._deferProjectBackedRefresh = (keys, reason) => widget.refreshes.push(reason);
  return widget;
}}
function pushEntry(widget, label = 'move') {{
  const entry = {{ label, sceneId: 'scene', snapshot: {{ scene_id: 'scene', name: 'before' }} }};
  widget._undoStack.push(entry);
  return entry;
}}
const mute = [{{ type: 'update_clip', clip_id: 'c1', fields: {{ muted: true }} }}];
function send(widget, entry, extra = {{}}) {{
  return widget._runSceneMutation(mute, {{ key: `k-${{Math.random()}}`, label: 'item property',
    coalesce: false, refreshScenes: false, historyEntry: entry, ...extra }});
}}
function reset() {{
  shown = []; server.posts = []; server.queries = []; timers.length = 0;
}}
const out = {{}};
{body}
console.log(JSON.stringify(out));
"""
    completed = subprocess.run([node, "--input-type=module"], input=script, encoding="utf-8",
                               capture_output=True, text=True, cwd=ROOT)
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_a_committed_receipt_keeps_exactly_its_own_step_with_no_notice():
    out = _run("""
const w = makeWidget();
const before = pushEntry(w, 'earlier');
before.postSnapshot = { scene_id: 'scene', name: 'v1' };
const entry = pushEntry(w);
server.post = async () => 'network';
server.receipt = async () => committed('v2');
const result = await settle(send(w, entry));
out.result = { fromReceipt: result.fromReceipt, version: result.version,
  scene: result.payload.scene.name, requestId: result.requestId === server.posts[0].requestId };
out.receiptHeader = server.posts[0].receipt;
out.stack = w._undoStack.map((e) => [e.label, e.postSnapshot?.name || null,
  e.postSnapshotProjectVersion || null, e.postSnapshotVersionSource || null]);
out.shown = shown; out.refreshes = w.refreshes; out.queries = server.queries.length;
out.version = api.getProjectVersion('project');
// The editor adopts it; the ledger entry is adopted at the receipt's version.
api.adoptWrite(result.requestId);
const ledger = api.getWriteLedger().get(result.requestId);
out.ledger = [ledger.state, ledger.version];
""")
    assert out["receiptHeader"] == "1"
    assert out["result"] == {"fromReceipt": True, "version": "v2", "scene": "v2", "requestId": True}
    assert out["stack"] == [["earlier", "v1", None, None],
                            ["move", "v2", "v2", "acknowledged_receipt"]]
    assert out["shown"] == [] and out["refreshes"] == []
    assert out["queries"] == 1
    assert out["version"] == "v2"
    assert out["ledger"] == ["adopted", "v2"]


def test_a_refused_receipt_settles_as_the_refusal():
    out = _run("""
const w = makeWidget();
const entry = pushEntry(w);
server.post = async () => 'network';
server.receipt = async () => ({ status: 'refused', answer_status: 404,
  answer: { error: 'Clip not found', code: 'item_not_found' } });
let caught = null;
try { await settle(send(w, entry, { refreshScenes: true })); } catch (e) { caught = e; }
out.error = [caught.status, caught.message, caught.payload.code, !!caught.receiptUnresolved];
out.stack = w._undoStack.length;
out.shown = shown.map((n) => [n.tier, n.message, n.source]);
""")
    assert out["error"] == [404, "Clip not found", "item_not_found", False]
    assert out["stack"] == 0
    assert out["shown"] == [["error", "item property failed — timeline restored.",
                             "project-mutation-failed"]]


def test_a_pending_receipt_shows_progress_then_stamps():
    out = _run("""
const w = makeWidget();
const entry = pushEntry(w);
server.post = async () => 'network';
let started = null;
server.receipt = async () => {
  started ??= now;
  return now - started < 5000 ? { status: 'pending' } : committed('v3');
};
let sawProgress = false;
const promise = send(w, entry);
const watch = notifications.subscribe((list) => {
  if (list.some((n) => n.source === 'scene-mutation-reply-checking')) sawProgress = true;
});
const result = await settle(promise);
watch();
out.sawProgress = sawProgress;
out.liveAfter = live.includes('scene-mutation-reply-checking');
out.stamp = [entry.postSnapshot?.name, entry.postSnapshotVersionSource];
out.fromReceipt = result.fromReceipt;
out.warnings = shown.filter((n) => n.tier === 'warning').length;
""")
    assert out == {"sawProgress": True, "liveAfter": False,
                   "stamp": ["v3", "acknowledged_receipt"], "fromReceipt": True, "warnings": 0}


def test_an_outage_costs_one_wait_then_the_next_write_gives_up_at_once():
    out = _run("""
const w = makeWidget();
const first = pushEntry(w);
server.post = async () => 'network';
server.receipt = async () => 'network';
const t0 = now;
let caught = null;
try { await settle(send(w, first, { refreshScenes: true })); } catch (e) { caught = e; }
out.first = { waited: now - t0, queries: server.queries.length, hasStatus: 'status' in caught,
  unresolved: caught.receiptUnresolved, message: caught.message,
  original: caught.originalMessage, down: w._sceneReceiptRouteDown };
out.firstStack = w._undoStack.length;
out.firstShown = shown.filter((n) => n.tier !== 'progress').map((n) => [n.tier, n.message, n.source]);
out.firstProgress = shown.filter((n) => n.tier === 'progress').map((n) => n.source);
out.liveAfter = live;
out.firstRefreshes = [...w.refreshes];
reset();
const second = pushEntry(w);
const t1 = now;
try { await settle(send(w, second)); } catch (e) { caught = e; }
out.second = { waited: now - t1, queries: server.queries.length, stack: w._undoStack.length };
// An answered request clears the mark.
reset();
server.post = async () => sceneReply('v9');
await settle(send(w, pushEntry(w)));
out.cleared = w._sceneReceiptRouteDown;
""")
    first = out["first"]
    assert 15000 <= first["waited"] < 20000
    assert first["queries"] > 5
    assert first["hasStatus"] is False and first["unresolved"] is True
    assert first["message"] == ("A change may have saved, but its reply was lost, "
                                "so Undo can't reverse it.")
    assert first["original"] == "Failed to fetch"
    assert first["down"] is True
    assert out["firstStack"] == 0
    # One warning, and the queue's own failure notice is skipped.
    assert out["firstShown"] == [["warning", first["message"], "scene-mutation-reply-lost"]]
    assert out["firstProgress"] == ["scene-mutation-reply-checking"]
    assert "scene-mutation-reply-checking" not in out["liveAfter"]
    # The resolver arms the heal read; the queue's own deferral (`refreshScenes`)
    # joins the same pending read.
    assert "scene_mutation_reply_lost" in out["firstRefreshes"]
    assert out["second"]["queries"] == 1 and out["second"]["waited"] < 1000
    assert out["second"]["stack"] == 0
    assert out["cleared"] is False


def test_pending_past_the_long_limit_abandons_and_is_unresolved():
    out = _run("""
const w = makeWidget();
const entry = pushEntry(w);
server.post = async () => 'network';
server.receipt = async (url) => url.endsWith('?abandon=1') ? { status: 'failed' } : { status: 'pending' };
const t0 = now;
let caught = null;
try { await settle(send(w, entry)); } catch (e) { caught = e; }
out.waited = now - t0;
out.last = server.queries.at(-1).url.endsWith('?abandon=1');
out.abandons = server.queries.filter((q) => q.url.endsWith('?abandon=1')).length;
out.unresolved = caught.receiptUnresolved;
out.stack = w._undoStack.length;
out.warnings = shown.filter((n) => n.tier === 'warning').length;
""")
    assert 120000 <= out["waited"] < 125000
    assert out["last"] is True and out["abandons"] == 1
    assert out["unresolved"] is True and out["stack"] == 0 and out["warnings"] == 1


def test_a_query_the_server_never_answers_ends_at_the_short_limit():
    out = _run("""
const w = makeWidget();
server.post = async () => 'network';
server.receipt = () => new Promise(() => {});  // accepted, never answered
const t0 = now;
let caught = null;
try { await settle(send(w, pushEntry(w))); } catch (e) { caught = e; }
out.waited = now - t0;
out.queries = server.queries.length;
out.unresolved = caught.receiptUnresolved;
out.warnings = shown.filter((n) => n.tier === 'warning').length;
""")
    # Each silent query is cut at 5 s and counts as a failed one, so the wait
    # ends near the 15 s limit instead of hanging on the first query.
    assert 15000 <= out["waited"] < 21000
    assert out["queries"] >= 3
    assert out["unresolved"] is True and out["warnings"] == 1


def test_a_server_without_the_route_is_unresolved_at_once():
    out = _run("""
const w = makeWidget();
server.post = async () => 'network';
server.receipt = async () => ({ status: 404, body: { error: 'Not Found' } });
let caught = null;
try { await settle(send(w, pushEntry(w))); } catch (e) { caught = e; }
out.queries = server.queries.length;
out.unresolved = caught.receiptUnresolved;
""")
    assert out == {"queries": 1, "unresolved": True}


def test_which_answers_query_the_receipt():
    out = _run("""
const results = {};
for (const [name, post] of [
  ['500', { status: 500, body: { error: 'boom' } }],
  ['superseded', { status: 409, body: { error: 'x', code: 'request_superseded' } }],
  ['busy', { status: 503, body: { error: 'busy', code: 'project_busy' } }],
  ['refused', { status: 404, body: { error: 'gone', code: 'item_not_found' } }],
]) {
  reset();
  const w = makeWidget();
  server.post = async () => post;
  server.receipt = async () => ({ status: 'unknown' });
  let caught = null;
  try { await settle(send(w, pushEntry(w))); } catch (e) { caught = e; }
  results[name] = [server.queries.length, caught.status ?? null, caught.originalStatus ?? null];
}
out.results = results;
""")
    assert out["results"] == {"500": [1, None, 500], "superseded": [1, None, 409],
                              "busy": [0, 503, None], "refused": [0, 404, None]}


def test_exit_never_waits_and_a_write_started_while_closed_ends_at_once():
    out = _run("""
const w = makeWidget();
const entry = pushEntry(w);
server.post = async () => 'network';
server.receipt = async () => ({ status: 'pending' });
const promise = send(w, entry);
promise.catch(() => {});
// Let the first queries run, then Exit closes the waits.
for (let i = 0; i < 20; i += 1) await tick();
const t0 = now;
w._closeEditorWaits('fullscreen_exit');
let caught = null;
try { await settle(promise); } catch (e) { caught = e; }
out.waited = now - t0;
out.unresolved = caught.receiptUnresolved;
out.stack = w._undoStack.length;
out.warnings = shown.filter((n) => n.tier === 'warning').map((n) => n.source);
// A save Exit's loop flushes after the close, whose reply is lost too.
reset();
const queriesBefore = server.queries.length;
try { await settle(send(w, pushEntry(w))); } catch (e) { caught = e; }
out.closedQueries = server.queries.length - queriesBefore;
out.closedUnresolved = caught.receiptUnresolved;
// Fullscreen entry opens them again.
w._openEditorWaits();
reset();
server.receipt = async () => committed('v4');
const result = await settle(send(w, pushEntry(w)));
out.reopened = result.fromReceipt;
""")
    assert out["waited"] < 100
    assert out["unresolved"] is True and out["stack"] == 0
    assert out["warnings"] == ["scene-mutation-reply-lost"]
    assert out["closedQueries"] == 0 and out["closedUnresolved"] is True
    assert out["reopened"] is True


def test_a_caller_that_claims_the_outcome_gets_no_warning_and_keeps_its_message():
    out = _run("""
const w = makeWidget();
server.post = async () => 'network';
server.receipt = async () => ({ status: 'unknown' });
let caught = null;
try { await settle(send(w, null, { replyLost: 'caller', refreshScenes: false })); }
catch (e) { caught = e; }
out.error = [caught.message, caught.receiptUnresolved, 'status' in caught, !!caught.replyLostTold,
  caught.replyLostClaimed];
out.warnings = shown.filter((n) => n.source === 'scene-mutation-reply-lost').length;
// The queue's generic failure notice is skipped too: the caller tells it.
out.queueNotices = shown.filter((n) => n.source === 'project-mutation-failed').length;
out.refreshes = w.refreshes;
""")
    assert out["error"] == ["Failed to fetch", True, False, False, True]
    assert out["warnings"] == 0
    assert out["queueNotices"] == 0
    assert out["refreshes"] == ["scene_mutation_reply_lost"]


def test_a_stored_conflict_on_an_identity_batch_is_retried():
    out = _run("""
const w = makeWidget();
const entry = pushEntry(w);
server.post = async (n) => n === 1 ? 'network' : sceneReply('v6');
server.receipt = async () => ({ status: 'refused', answer_status: 409, answer: {
  code: 'project_version_conflict', error: 'project_version_conflict',
  actual_modified_at: 'v5', expected_modified_at: 'v1',
  project: { project_id: 'project', modified_at: 'v5' } } });
const result = await settle(send(w, entry));
out.posts = server.posts.length;
out.distinct = server.posts[0].requestId !== server.posts[1].requestId;
out.stamp = [entry.postSnapshot?.name, entry.postSnapshotVersionSource];
out.fromReceipt = !!result.fromReceipt;
""")
    assert out == {"posts": 2, "distinct": True, "stamp": ["v6", "acknowledged_scene"],
                   "fromReceipt": False}


def test_a_write_queued_behind_a_waiting_one_runs_after_its_stamp():
    out = _run("""
const w = makeWidget();
const first = pushEntry(w, 'first');
let n = 0;
server.post = async () => (++n === 1 ? 'network' : sceneReply('v8'));
let started = null;
server.receipt = async () => { started ??= now; return now - started < 3000 ? { status: 'pending' } : committed('v7'); };
const order = [];
const a = send(w, first).then(() => order.push(['first', first.postSnapshotProjectVersion]));
const second = pushEntry(w, 'second');
const b = send(w, second).then(() => order.push(['second', second.postSnapshotProjectVersion]));
await settle(Promise.all([a, b]));
out.order = order;
out.stack = w._undoStack.map((e) => [e.label, e.postSnapshotVersionSource]);
""")
    assert out["order"] == [["first", "v7"], ["second", "v8"]]
    assert out["stack"] == [["first", "acknowledged_receipt"], ["second", "acknowledged_scene"]]


def test_an_error_without_a_request_id_is_rethrown_unchanged():
    out = _run("""
const w = makeWidget();
const error = Object.assign(new Error('Failed to fetch'), {});
let caught = null;
try { await settle(w._resolveSceneMutationReceipt('/sonder-editor/project/project/scenes/scene/mutations',
  'project', error)); } catch (e) { caught = e; }
out.same = caught === error;
out.marked = !!caught.receiptUnresolved;
out.queries = server.queries.length;
out.shown = shown.length;
""")
    assert out == {"same": True, "marked": False, "queries": 0, "shown": 0}


def test_an_offline_trim_restores_its_edge_after_the_wait_with_one_notice():
    """Validation fixes Phase 3 (443): a trim whose reply and receipt are both lost
    waits out the receipt check, then puts the edge back with the reply-lost
    warning as its one notice; the next trim, still offline, gives up at once."""
    out = _run("""
const w = makeWidget();
const clip = { clip_id: 'c1', track_index: 0, role: 'render', timeline_start_frame: 0,
  timeline_end_frame: 100, source_in_frame: 0, source_out_frame: 100 };
w.activeScene = { scene_id: 'scene', clips: [clip] };
w.scenes = [w.activeScene];
w._shouldApplyLinked = () => false;
w._renderTimeline = () => {};
w._renderSceneAfterLocalMutation = () => {};
w._pushUndo = () => ({ label: 'trim' });
function trim(end) {
  const origFields = { timeline_start_frame: clip.timeline_start_frame,
    timeline_end_frame: clip.timeline_end_frame, source_in_frame: clip.source_in_frame,
    source_out_frame: clip.source_out_frame };
  clip.timeline_end_frame = end; clip.source_out_frame = end;
  return w._commitTrim({ type: 'clip', id: 'c1', data: clip, edge: 'right', origStart: 0,
    origEnd: origFields.timeline_end_frame, origStoredEnd: origFields.timeline_end_frame,
    origFields, historyEntry: pushEntry(w, 'trim') });
}
server.post = async () => 'network';
server.receipt = async () => 'network';
const t0 = now;
await settle(trim(80));
out.first = { waited: now - t0, end: clip.timeline_end_frame, out: clip.source_out_frame };
out.firstShown = shown.filter((n) => n.tier !== 'progress').map((n) => [n.tier, n.source]);
out.firstProgress = shown.filter((n) => n.tier === 'progress').map((n) => n.source);
out.refreshes = [...w.refreshes];
reset();
const t1 = now;
await settle(trim(70));
out.second = { waited: now - t1, end: clip.timeline_end_frame, queries: server.queries.length };
out.secondShown = shown.filter((n) => n.tier !== 'progress').map((n) => [n.tier, n.source]);
""")
    assert 15000 <= out["first"]["waited"] < 20000
    assert out["first"]["end"] == 100 and out["first"]["out"] == 100
    assert out["firstShown"] == [["warning", "scene-mutation-reply-lost"]]
    assert out["firstProgress"] == ["scene-mutation-reply-checking"]
    assert "row_field_unknown_outcome" in out["refreshes"]
    assert out["second"]["waited"] < 1000 and out["second"]["queries"] == 1
    assert out["second"]["end"] == 100, "still offline: it guesses again rather than staying painted"
    assert out["secondShown"] == [["warning", "scene-mutation-reply-lost"]]
