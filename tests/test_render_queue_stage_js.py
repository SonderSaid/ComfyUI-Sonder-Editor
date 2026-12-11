"""Run Marks the Cutoff, Phase 3: a queued job takes what the editor shows.

+ Queue, + Batch and Queue selected prompt sections stage through one path
(`EditorWidget._stageRenderJobs`). Driven under node with the real `EditorWidget`
methods, the real mutation queue, run cutoff check and draft registry; only the
network (`_runVersionedProjectMutation`, which here plays the fetch patch's part
with the check), the painters and the server are stubbed. The server is a small
in-memory Render Queue.

No test waits for a real limit: the 60 s timer is the prelude's fake, fired by hand.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

PRELUDE = """
globalThis.window = { comfyAPI: { api: { api: { apiURL: (path) => path } } },
    localStorage: { getItem: () => null } };
globalThis.location = { href: "http://test/" };
globalThis.performance = { now: () => 0 };
globalThis.requestAnimationFrame = () => 0;
const cut = await import(%(cutoff)s);
const notes = await import(%(notes)s);
const { EditorWidget } = await import(%(widget)s);
const { ProjectMutationQueue } = await import(%(queue)s);
const drafts = await import(%(drafts)s);
const sockets = [];
class FakeWS {
    constructor(url) { this.url = url; this.readyState = 1; this.sent = []; sockets.push(this);
        queueMicrotask(() => this.onopen?.()); }
    send(text) { this.sent.push(JSON.parse(text)); }
    close() { this.readyState = 3; }
}
let n = 0;
const timers = [];
const check = cut.installRunCutoff({ socketFactory: FakeWS, now: () => 1000, mintId: () => `id-${++n}`,
    log: () => {}, setTimer: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimer: () => {} });
await Promise.resolve();
const ws = sockets[0];
const deliver = (message) => ws.onmessage({ data: JSON.stringify(message) });
const ids = Array.from({ length: 12 }, (_, i) => `s${i + 1}`);
deliver({ type: "cutoff_ready", page_id: "page-A", resume: "x", incarnation: "inc-1", ids, seq: 0,
    resumed: false, outcomes: [] });
const sentOf = (type) => ws.sent.filter((message) => message.type === type);
const fire = (ms) => { for (const t of timers.filter((t) => t.ms === ms && !t.fired)) { t.fired = true; t.fn(); } };
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let i = 0; i < 8; i += 1) await tick(); };
const microtasks = async (count = 30) => { for (let i = 0; i < count; i += 1) await null; };
const messages = [];
notes.subscribe((list) => { for (const note of list) if (!messages.includes(note.message)) messages.push(note.message); });
const out = [];

// ── the server: an in-memory Render Queue ───────────────────────────────────
const server = { jobs: { Proj: [], Other: [] }, seq: 0 };
const requests = [];
const holding = [];          // requests whose reply waits for `release(kind)`
let holdNext = 0;
const respond = (entry) => {
    const jobs = server.jobs[entry.project] ||= [];
    if (entry.route === "/queue") {
        const job = { ...entry.body, job_id: `job-${++server.seq}` };
        jobs.push(job);
        return { payload: job };
    }
    if (entry.route === "/queue/batch") {
        const created = entry.body.jobs.map((body) => ({ ...body, job_id: `job-${++server.seq}` }));
        jobs.push(...created);
        return { payload: { jobs: created } };
    }
    if (entry.route === "/queue/mutations") {
        for (const op of entry.body.operations) {
            const now = server.jobs[entry.project];
            if (op.type === "delete_job") server.jobs[entry.project] = now.filter((job) => job.job_id !== op.job_id);
            if (op.type === "clear_completed") server.jobs[entry.project] = now.filter((job) => job.status !== "completed");
        }
        return { payload: { queue: [...server.jobs[entry.project]] } };
    }
    return { payload: {} };
};

const w = Object.create(EditorWidget.prototype);
Object.assign(w, {
    projectDir: "C:/projects/Proj", activeSceneId: "S1",
    scenes: [{ scene_id: "S1", name: "Scene 1" }, { scene_id: "S2", name: "Scene 2" }],
    _activeMutationGesture: null, _timelineMutationDepth: 0, _sceneMutationInvalidationSeq: 0,
    _queueFetchSeq: 0, _projectMutationQueue: new ProjectMutationQueue(), _pendingStages: new Set(),
    _renderQueue: [], _writeOwner: { owner: "w" }, selectionStart: 0, selectionEnd: 10,
    _projectSettingIntents: new Map(), _projectSettingIntentSeq: 0, _projectSettingAckSeq: 0,
    _promptToolDrafts: new Map(), _settings: {}, deferred: [],
});
Object.assign(w, {
    _claimHistoryPostSnapshotCapture: () => null, _stampHistoryPostSnapshot: () => {},
    _reconcileActiveSceneFromMutation: () => true, _schedulePostMutationSceneRefresh: () => {},
    _deferProjectBackedRefresh: (keys, reason) => { w.deferred.push(reason); },
    _replayDeferredProjectBackedRefresh: () => {}, _adoptOwnWrite: () => {}, _renderQueuePanel: () => {},
    _applyStoredQueueBatchCollapseState: () => {}, _flashQueueButton: () => { w.flashes = (w.flashes || 0) + 1; },
    _warnForGuideCollisionPredictions: () => {}, _warnForRemovedReferenceSources: (jobs) => { (w.warned ||= []).push(jobs.length); },
    _warnOnReferenceFlipAcrossBatch: () => {}, _commitOpenPromptBar: () => {},
    _resolveQueueSelectionRange: () => ({ selStart: w.selectionStart, selEnd: w.selectionEnd }),
    _buildQueueSnapshot: (start, end) => ({ scene_id: w.activeSceneId, range: [start, end] }),
    _buildBatchQueueRanges: () => [{ start: 0, end: 10 }, { start: 10, end: 20 }, { start: 20, end: 30 }],
    _getActiveTemplate: () => null, _contextFrameValue: () => 0, _syncSettingsPanelControls: () => {},
    _replyLostTold: () => false,
});
// The network: what the fetch patch does with the check, then the in-memory server.
w._runVersionedProjectMutation = async (url, init = {}, { projectId = "" } = {}) => {
    const headers = new Headers(init.headers || {});
    const token = check.observeSend(init.method || "POST", url, headers);
    const project = decodeURIComponent(url.match(/\\/project\\/([^/]+)/)[1]);
    const entry = { route: url.replace(/^.*\\/project\\/[^/]+/, ""), project,
        body: JSON.parse(init.body || "null"), edit: headers.get("X-Sonder-Edit-Id") || "" };
    requests.push(entry);
    let kind = "ok";
    if (holdNext > 0) {
        holdNext -= 1;
        kind = await new Promise((resolve) => holding.push({ entry, release: resolve }));
    }
    if (kind === "lost") {
        check.observeReply(token, null);
        throw Object.assign(new Error("lost"), { replyLost: true });
    }
    if (kind === "refuse") {
        check.observeReply(token, { status: 409, headers: new Headers({ "Content-Type": "application/json" }) });
        throw Object.assign(new Error("refused"), { status: 409, payload: { code: "refused" } });
    }
    check.observeReply(token, { status: 200, headers: new Headers({ "Content-Type": "application/json" }) });
    return respond(entry);
};
// The constructor's host and queue registration, as `EditorWidget` makes it.
check.registerQueue(w._projectMutationQueue);
drafts.setPromptDraftCutoff(cut.getRunCutoff);
check.registerHost({ commitFocused: () => {},
    rowItems: (after, options = null) => drafts.promptDraftCutoffItems(w._promptToolDrafts, after, options?.stage
        ? { projectId: options.projectId, labelFor: (sceneId) => w._stageSceneLabel(sceneId) } : undefined),
    openOn: () => true });

// An edit of the project, as a scene mutation slot: `{hold}` keeps its reply back.
let editSeq = 0;
const edit = (label, { project = "Proj", hold = false } = {}) => {
    if (hold) holdNext += 1;
    return w._queueProjectMutation({ key: `edit:${++editSeq}`, label, coalesce: false, cutoff: { label },
        intent: { projectId: project }, projectId: project, refreshScenes: false, failureMessage: () => null,
        run: (intent, diagnostics) => w._runVersionedProjectMutation(
            `/sonder-editor/project/${project}/scenes/S1/mutations`,
            { method: "POST", headers: w._mutationDiagnosticHeaders(diagnostics), body: JSON.stringify({ label }) },
            { projectId: project }) }).catch(() => "failed");
};
// An edit outside the queue (a prompt row's save, say): sent and settled by hand.
const direct = (label, project = "Proj") => {
    const item = check.open({ projectId: project, label });
    return { item, finish: async () => {
        await w._runVersionedProjectMutation(`/sonder-editor/project/${project}/scenes/S1/mutations`,
            { method: "POST", headers: item.headers(), body: JSON.stringify({ label }) }, { projectId: project });
        item.end(); await settle(); } };
};
const routes = () => requests.map((entry) => entry.route === "/scenes/S1/mutations" ? `edit ${entry.body.label}` : entry.route);
const rows = () => (w._renderQueue || []).map((job) => job.job_id.startsWith("temp-") ? `temp ${job.range.join("-")}` : job.job_id);
const release = async (kind = "ok") => { const next = holding.shift(); next.release(kind); await settle(); return next.entry; };
"""


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = PRELUDE % {
        "cutoff": json.dumps((JS / "run_cutoff.js").as_uri()),
        "notes": json.dumps((JS / "editor_notifications.js").as_uri()),
        "widget": json.dumps((JS / "editor_widget.js").as_uri()),
        "queue": json.dumps((JS / "project_mutation_queue.js").as_uri()),
        "drafts": json.dumps((JS / "prompt_edit_intent.js").as_uri()),
    } + body + '\nconsole.log("RESULT=" + JSON.stringify(out));\nprocess.exit(0);\n'
    result = subprocess.run([node, "--input-type=module"], input=script, cwd=ROOT, capture_output=True,
                            encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


# ── stopping on an earlier edit ─────────────────────────────────────────────────


@pytest.mark.parametrize("label,expected", [
    ("scene resolution", "Not queued: Scene resolution was not saved"),
    ("reference edit", "Not queued: Reference edit was not saved"),
])
def test_a_refused_earlier_edit_stages_nothing_and_names_the_edit(label, expected):
    (result,) = _run(f"""
edit({json.dumps(label)}, {{ hold: true }});
const job = w._addToRenderQueue();
await settle();
const painted = rows();
await release("refuse");
await job;
out.push({{ painted, routes: routes(), rows: rows(), messages, pendingStages: w._pendingStages.size }});
""")
    assert result["painted"] == ["temp 0-10"]           # the row appears at once
    assert result["routes"] == [f"edit {label}"]         # no enqueue request
    assert result["rows"] == []
    assert expected in result["messages"]
    assert result["pendingStages"] == 0


def test_a_refused_prompt_row_still_on_screen_stops_the_job_and_names_its_scene():
    (result,) = _run("""
const key = drafts.promptDraftKey("Proj", "S2", "p1");
drafts.touchPromptDraft(w._promptToolDrafts, key, { documents: { visual: { shown: { text: "a" }, value: { text: "b" } } } });
w._promptToolDrafts.get(key).error = "refused";
await w._addToRenderQueue();
out.push({ routes: routes(), rows: rows(), messages });
""")
    assert result["routes"] == []
    assert result["rows"] == []
    assert "Not queued: Prompt edit in Scene 2 was not saved" in result["messages"]


def test_an_unconfirmed_earlier_edit_stages_nothing():
    (result,) = _run("""
edit("clip move", { hold: true });
const job = w._addToRenderQueue();
await settle();
const entry = await release("lost");
deliver({ type: "cutoff_outcome", id: entry.edit, outcome: "unknown", code: "lost" });
await job;
await settle();
out.push({ routes: routes(), rows: rows(), messages });
""")
    assert result["routes"] == ["edit clip move"]
    assert result["rows"] == []
    assert "Not queued: Clip move could not be confirmed" in result["messages"]


def test_with_nothing_pending_the_enqueue_goes_at_once():
    (result,) = _run("""
const job = w._addToRenderQueue();
const slots = w._projectMutationQueue.slots().length;
await microtasks();
const sentWithoutATimer = routes();
await job;
out.push({ slots, sentWithoutATimer, rows: rows(), server: server.jobs.Proj.map((j) => j.job_id), messages });
""")
    assert result["slots"] == 1
    assert result["sentWithoutATimer"] == ["/queue"]   # no macrotask between the click and the POST
    assert result["rows"] == ["job-1"]
    assert result["server"] == ["job-1"]
    assert result["messages"] == []


# ── the job takes what was shown at the click ───────────────────────────────────


def test_a_later_edit_waits_for_the_job_and_an_earlier_one_goes_first():
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addToRenderQueue();
edit("after");
await settle();
const whileWaiting = { routes: routes(), busy: w._hasPendingProjectMutations(), gated: w._projectMutationQueue.gatedCount() };
await release();
await job;
await settle();
out.push({ whileWaiting, routes: routes(), rows: rows() });
""")
    assert result["whileWaiting"] == {"routes": ["edit before"], "busy": True, "gated": 1}
    assert result["routes"] == ["edit before", "/queue", "edit after"]
    assert result["rows"] == ["job-1"]


def test_a_batch_with_its_middle_chunk_withdrawn_maps_each_job_to_its_own_row():
    """Audit H1: the reply maps to the rows that were sent, never to every row painted."""
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addBatchToRenderQueue();
await settle();
const painted = rows();
const middle = w._renderQueue.find((row) => row.range[0] === 10);
await w._deleteRenderQueueJob(middle);
await release();
await job;
await settle();
const afterStage = { rows: rows(), ranges: w._renderQueue.map((j) => j.range.join("-")),
    sent: requests.find((r) => r.route === "/queue/batch").body.jobs.map((j) => [j.batch_index, j.batch_total]) };
// Deleting the last row now deletes the job created for chunk 2.
await w._deleteRenderQueueJob(w._renderQueue[1]);
await settle();
out.push({ painted, afterStage, deleted: requests.at(-1).body.operations, server: server.jobs.Proj.map((j) => j.range.join("-")) });
""")
    assert result["painted"] == ["temp 0-10", "temp 10-20", "temp 20-30"]
    assert result["afterStage"]["rows"] == ["job-1", "job-2"]
    assert result["afterStage"]["ranges"] == ["0-10", "20-30"]
    assert result["afterStage"]["sent"] == [[0, 3], [2, 3]]       # batch indexes kept as staged
    assert result["deleted"] == [{"type": "delete_job", "job_id": "job-2"}]
    assert result["server"] == ["0-10"]


def test_deleting_every_row_before_send_cancels_the_stage_and_sends_nothing():
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addToRenderQueue();
await settle();
const later = edit("after");
await settle();
await w._deleteRenderQueueJob(w._renderQueue[0]);
await settle();
const afterDelete = { routes: routes(), gated: w._projectMutationQueue.gatedCount() };   // the gate opened
await release();
await job;
await settle();
out.push({ afterDelete, routes: routes(), rows: rows(), messages });
""")
    assert result["afterDelete"] == {"routes": ["edit before"], "gated": 0}   # the queue is serial
    assert result["routes"] == ["edit before", "edit after"]
    assert result["rows"] == []
    assert result["messages"] == []


def test_a_delete_in_flight_deletes_the_created_job_and_a_run_meanwhile_waits_for_it():
    """Audit L2: a Run sealed between the Delete click and the reply lists the delete."""
    (result,) = _run("""
holdNext = 1;
const job = w._addToRenderQueue();
await settle();
const row = w._renderQueue[0];
await w._deleteRenderQueueJob(row);
const sealed = check.seal({ withId: true });
const listed = sentOf("cutoff_items").at(-1)?.items.map((item) => item.label) || [];
await release();
await job;
await settle();
out.push({ listed, routes: routes(), deleted: requests.at(-1).body.operations, rows: rows(),
    server: server.jobs.Proj.length, stages: w._pendingStages.size });
""")
    assert result["listed"].count("queue edit") == 2       # the job's item and the delete's
    assert result["routes"] == ["/queue", "/queue/mutations"]
    assert result["deleted"] == [{"type": "delete_job", "job_id": "job-1"}]
    assert result["rows"] == []
    assert result["server"] == 0
    assert result["stages"] == 0


def test_two_stages_back_to_back_the_first_withdrawn_in_flight_both_settle_without_the_limit():
    """Audit M6: the in-flight delete is not awaited inside the staging gesture."""
    (result,) = _run("""
holdNext = 1;
const first = w._addToRenderQueue();
await settle();
await w._deleteRenderQueueJob(w._renderQueue[0]);
w.selectionStart = 50; w.selectionEnd = 60;
const second = w._addToRenderQueue();
await settle();
await release();
await Promise.all([first, second]);
await settle();
out.push({ routes: routes(), server: server.jobs.Proj.map((j) => j.range.join("-")), rows: rows(),
    limitFired: timers.some((t) => t.fired) });
""")
    # The Delete was pressed before the second click: the second job waits for it.
    assert result["routes"] == ["/queue", "/queue/mutations", "/queue"]
    assert result["server"] == ["50-60"]
    assert result["rows"] == ["job-2"]
    assert result["limitFired"] is False


# ── the waiting job is pending work ─────────────────────────────────────────────


def test_a_waiting_row_survives_queue_replies_and_a_refresh_waits():
    """Miss 4 and audit L1: a queue reply that lands while the job waits replaces the
    list but keeps the waiting row; a refresh while it waits is deferred. A Clear
    Completed pressed after the click is a later edit: it waits for the job."""
    (result,) = _run("""
server.jobs.Proj.push({ job_id: "old", range: [90, 99], status: "completed" });
w._renderQueue = [{ job_id: "old", range: [90, 99], status: "completed" }];
const before = direct("before");
holdNext = 1;
const clear = w._clearCompletedRenderQueue();      // pressed before the click, its reply held
await settle();
const job = w._addToRenderQueue();
await settle();
let fetched = 0;
const realFetch = globalThis.fetch;
globalThis.fetch = async () => { fetched += 1; return { ok: false }; };
await w._fetchRenderQueue({ reason: "test" });
globalThis.fetch = realFetch;
await release();                                  // the clear's reply lands; the job still waits
const afterClear = rows();
const laterClear = w._clearCompletedRenderQueue();
await settle();
const heldClear = routes().length;
await before.finish();
await Promise.all([clear, job, laterClear]);
await settle();
out.push({ fetched, deferred: w.deferred, afterClear, heldClear, routes: routes(), rows: rows() });
""")
    assert result["fetched"] == 0 and "test" in result["deferred"]
    assert result["afterClear"] == ["temp 0-10"]
    assert result["heldClear"] == 1                   # the later Clear waits for the job
    assert result["routes"] == ["/queue/mutations", "edit before", "/queue", "/queue/mutations"]
    assert result["rows"] == ["job-1"]


def test_a_template_switch_draining_with_its_asker_does_not_wait_for_a_stage_that_waits_for_it():
    """Audit M2: the switch reserved before the click; the stage waits for it, and its
    drain leaves the stage's gated slot out."""
    (result,) = _run("""
const gesture = { gestureId: "", gestureKind: "template" };
w._liveMutationGestures = new Set([gesture]);
const reservation = w._reserveRunCutoff(gesture, "prompt settings");
const job = w._addToRenderQueue();
let drained = false;
const switching = w._drainProjectMutations("prompt_template_boundary", { asker: reservation })
    .then(() => { drained = true; });
await settle();
const drainedFirst = drained;
const written = w._queueProjectMutation({ key: "tmpl", label: "template", coalesce: false,
    cutoffItem: reservation, intent: { projectId: "Proj" }, refreshScenes: false,
    run: (intent, d) => w._runVersionedProjectMutation("/sonder-editor/project/Proj",
        { method: "PUT", headers: w._mutationDiagnosticHeaders(d), body: "{}" }, { projectId: "Proj" }) });
await written;
reservation.end();
await Promise.all([switching, job]);
await settle();
out.push({ drainedFirst, routes: routes(), rows: rows() });
""")
    assert result["drainedFirst"] is True
    assert result["routes"] == ["", "/queue"]
    assert result["rows"] == ["job-1"]


def test_a_scene_action_waiting_for_history_is_not_waited_for():
    """Audit M1: a create still waiting in the scene-action queue cannot change the
    job's fields; an Undo pressed after + Queue waits for the job, and nothing waits
    for the hold limit."""
    (result,) = _run("""
const gesture = { gestureId: "", gestureKind: "createScene" };
w._liveMutationGestures = new Set([gesture]);
const reservation = w._reserveRunCutoff(gesture, "scene create");
w._sceneActionQueue().pushLifecycle({ label: "create scene", reservation, resolve: () => {} });
const job = w._addToRenderQueue();
const undo = edit("undo");
await job;
await settle();
const afterJob = routes();
// The create starts once history is free, and writes.
w._sceneActions.take(() => true);
reservation.end();
await undo;
out.push({ afterJob, limitFired: timers.some((t) => t.fired), rows: rows() });
""")
    assert result["afterJob"] == ["/queue", "edit undo"]
    assert result["limitFired"] is False
    assert result["rows"] == ["job-1"]


def test_a_job_staged_with_no_live_gesture_opens_its_own_item_before_the_cutoff():
    """Audit L4."""
    (result,) = _run("""
const job = w._addToRenderQueueWithinGesture();
await job;
await settle();
out.push({ routes: routes(), rows: rows(), unsettled: check.unsettledCount() });
""")
    assert result == {"routes": ["/queue"], "rows": ["job-1"], "unsettled": 0}


def test_a_project_switch_while_a_stage_waits_still_lands_the_job_before_the_old_project_s_later_edits():
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addToRenderQueue();
edit("after");
await settle();
check.releaseHolds("project_switch", "Proj");      // what `updateProject` does first
w.projectDir = "C:/projects/Other";
w._renderQueue = [];
await settle();
const whileSwitched = routes();
await release();
await job;
await settle();
out.push({ whileSwitched, routes: routes(), projects: requests.map((r) => r.project),
    oldQueue: server.jobs.Proj.length, shown: rows() });
""")
    assert result["whileSwitched"] == ["edit before"]
    assert result["routes"] == ["edit before", "/queue", "edit after"]
    assert result["projects"] == ["Proj", "Proj", "Proj"]
    assert result["oldQueue"] == 1
    assert result["shown"] == []                      # the other project's list is not touched


def test_at_the_hold_limit_later_edits_go_the_job_waits_and_then_says_a_later_edit_may_be_in_it():
    (result,) = _run("""
const before = direct("before");
const job = w._addToRenderQueue();
edit("after");
await settle();
const held = routes();
fire(60000);
await settle();
const atLimit = routes();
await before.finish();
await job;
await settle();
out.push({ held, atLimit, routes: routes(), rows: rows(), messages, stats: check.holdStats() });
""")
    assert result["held"] == []
    assert result["atLimit"] == ["edit after"]         # the later edit goes; the job still waits
    assert result["routes"] == ["edit after", "edit before", "/queue"]
    assert result["rows"] == ["job-1"]
    assert "An edit you made after pressing + Queue may be in this job." in result["messages"]
    assert result["stats"]["stageLimitReleases"] == 1


def test_a_run_pressed_while_a_stage_waits_lists_the_job_and_the_stage_does_not_wait_for_the_run():
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addToRenderQueue();
await settle();
const sealed = check.seal({ withId: true });
const listed = sentOf("cutoff_items").at(-1).items.map((item) => item.label);
await release();
await job;                                         // no pin from the Run is needed
await settle();
out.push({ listed, routes: routes(), rows: rows() });
""")
    assert sorted(result["listed"]) == ["before", "queue edit"]
    assert result["routes"] == ["edit before", "/queue"]
    assert result["rows"] == ["job-1"]


def test_the_two_settings_are_queued_and_a_job_after_them_waits_for_them():
    """Miss 3: the Reference threshold and the guide collision setting were written
    directly and never held; queued, a + Queue after them waits for them, and the
    Settings panel shows the choice while it waits."""
    (result,) = _run("""
holdNext = 1;
const threshold = w._setReferenceFrameThreshold(40).catch(() => "failed");
const shown = w._displayedProjectSetting("reference_frame_threshold", w._referenceFrameThreshold);
const job = w._addToRenderQueue();
await settle();
const waiting = routes();
await release();
await Promise.all([threshold, job]);
await settle();
const toggle = await w._toggleGuideCollisionAutoOffset(false);
out.push({ shown, waiting, routes: routes(), bodies: requests.filter((r) => r.route === "").map((r) => r.body),
    stored: [w._referenceFrameThreshold, w._guideCollisionAutoOffset], rows: rows() });
""")
    assert result["shown"] == 40
    assert result["waiting"] == [""]                  # the threshold PUT, the job behind it
    assert result["routes"] == ["", "/queue", ""]
    assert result["bodies"] == [{"metadata": {"reference_frame_threshold": 40}},
                                {"metadata": {"guide_collision_auto_offset": False}}]
    assert result["stored"] == [40, False]
    assert result["rows"] == ["job-1"]


def test_the_editor_registers_its_rows_for_a_stage_by_project_and_scene():
    """The harness's host registration is the constructor's."""
    source = (JS / "editor_widget.js").read_text(encoding="utf-8")
    start = source.index("this._unregisterRunCutoffHost = getRunCutoff().registerHost({")
    block = source[start:start + 900]
    assert "options?.stage" in block
    assert "projectId: options.projectId" in block
    assert "this._stageSceneLabel(sceneId)" in block


# ── prompt text (formerly `_jobBehindPromptSaves`) ──────────────────────────────


PROMPT_ROW = """
const key = drafts.promptDraftKey("Proj", "S1", "p1");
const setText = (text) => drafts.touchPromptDraft(w._promptToolDrafts, key,
    { documents: { visual: { shown: { text: "base" }, value: { text } } } });
const gates = [];
// The host's prompt save: queued, sent under the row's item once its gate opens.
const save = (edit, row) => { const n = gates.length; let open; gates.push(new Promise((r) => { open = r; }));
    gates[n].open = open; const text = edit.documents.visual.value.text; const item = row.cutoffAdopt;
    return w._queueProjectMutation({ key: `prompt:${n}`, label: "prompt edit", coalesce: false, cutoffItem: item,
        intent: { projectId: "Proj" }, refreshScenes: false, failureMessage: () => null,
        run: async (intent, d) => { await gates[n];
            return w._runVersionedProjectMutation(`/sonder-editor/project/Proj/scenes/S1/mutations`,
                { method: "POST", headers: w._mutationDiagnosticHeaders(d), body: JSON.stringify({ label: `text ${text}` }) },
                { projectId: "Proj" }); } }); };
"""


def test_a_job_behind_a_waiting_prompt_save_keeps_the_click_s_range_and_scene():
    """The click's range and scene are what is sent, whatever changes while it waits
    (implementation audit 1, 6 of the prompt-save fix)."""
    (result,) = _run(PROMPT_ROW + """
setText("A"); void drafts.savePromptDraft(w._promptToolDrafts, key, save);
setText("B"); void drafts.savePromptDraft(w._promptToolDrafts, key, save);
const one = w._addToRenderQueue();
await settle();
const painted = rows();
w.selectionStart = 50; w.selectionEnd = 60;
const two = w._addToRenderQueue();
w.selectionStart = 7; w.activeSceneId = "S2";      // a remote change lands meanwhile
gates[0].open(); await settle(); gates[1]?.open(); await settle();
await Promise.all([one, two]);
await settle();
out.push({ painted, routes: routes(), sent: requests.filter((r) => r.route === "/queue").map((r) => [r.body.scene_id, r.body.range.join("-")]) });
""")
    assert result["painted"] == ["temp 0-10"]
    assert result["routes"] == ["edit text A", "edit text B", "/queue", "/queue"]
    assert result["sent"] == [["S1", "0-10"], ["S1", "50-60"]]


def test_an_open_dirty_bar_is_sent_ahead_of_the_job():
    (result,) = _run(PROMPT_ROW + """
setText("A"); void drafts.savePromptDraft(w._promptToolDrafts, key, save);
w._commitOpenPromptBar = () => { setText("B"); void drafts.savePromptDraft(w._promptToolDrafts, key, save); };
const job = w._addToRenderQueue();
await settle();
gates[0].open(); await settle(); gates[1]?.open(); await settle();
await job;
await settle();
out.push(routes());
""")
    assert result == ["edit text A", "edit text B", "/queue"]


@pytest.mark.parametrize("entry", ["batch", "sections"])
def test_batch_and_prompt_sections_send_after_the_earlier_text_and_before_the_later(entry):
    """Plan Tests: "EE FF" saving, + Batch (or Queue selected prompt sections), "GG":
    the enqueue goes after "EE FF" and before "GG"."""
    click = ("w._addBatchToRenderQueue()" if entry == "batch" else
             "w._queueSelectedPromptSections([{ type: 'prompt' }, { type: 'prompt' }])")
    (result,) = _run(PROMPT_ROW + """
w.activeScene = { scene_id: "S1", prompt_sections: [] };
w._promptItemsForQueueBatch = () => [{ section: { start_frame: 0, end_frame: 24 } },
    { section: { start_frame: 24, end_frame: 48 } }];
setText("EE FF"); void drafts.savePromptDraft(w._promptToolDrafts, key, save);
const job = %s;
await settle();
setText("GG"); void drafts.savePromptDraft(w._promptToolDrafts, key, save);
await settle();
gates[0].open(); await settle(); gates[1]?.open(); await settle();
await job;
await settle();
out.push({ routes: routes(), jobs: server.jobs.Proj.map((j) => j.batch_index) });
""" % click)
    assert result["routes"] == ["edit text EE FF", "/queue/batch", "edit text GG"]
    assert result["jobs"] == ([0, 1, 2] if entry == "batch" else [0, 1])



# ── audit fixes (implementation audit, 2026-12-10) ────────────────────────────────


def test_a_setting_made_before_a_project_switch_still_saves_and_the_job_waiting_for_it_lands():
    """Audit M-1: the Reference threshold, queued behind a slow edit, is written to the
    project it was made on after a switch, and the + Queue waiting for it is staged."""
    (result,) = _run("""
w._referenceFrameThreshold = 0;
edit("before", { hold: true });
const threshold = w._setReferenceFrameThreshold(40).catch((e) => "threw: " + e.message);
const job = w._addToRenderQueue();
await settle();
check.releaseHolds("project_switch", "Proj");       // what `updateProject` does first
w.projectDir = "C:/projects/Other";
w._projectSettingIntents.clear();
w._renderQueue = w._withWaitingStageRows([]);
await release();
const outcome = await threshold;
await job;
await settle();
out.push({ outcome: outcome ?? null, routes: routes(), projects: requests.map((r) => r.project),
    jobs: server.jobs.Proj.length, stored: w._referenceFrameThreshold, notQueued: messages.filter((m) => /Not queued|changed/.test(m)) });
""")
    assert result["outcome"] is None                   # the setter returns quietly
    assert result["routes"] == ["edit before", "", "/queue"]
    assert result["projects"] == ["Proj", "Proj", "Proj"]
    assert result["jobs"] == 1
    assert result["stored"] == 0                       # the other project's value is not touched
    assert result["notQueued"] == []


def test_switching_away_and_back_while_a_job_waits_keeps_its_row():
    """Audit L-2: `updateProject` keeps the rows of this project still being staged."""
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addToRenderQueue();
await settle();
check.releaseHolds("project_switch", "Proj");
w.projectDir = "C:/projects/Other";
w._renderQueue = w._withWaitingStageRows([]);
const onOther = rows();
w.projectDir = "C:/projects/Proj";
w._renderQueue = w._withWaitingStageRows([]);
const back = rows();
await release();
await job;
await settle();
out.push({ onOther, back, rows: rows() });
""")
    assert result == {"onOther": [], "back": ["temp 0-10"], "rows": ["job-1"]}
    source = (JS / "editor_widget.js").read_text(encoding="utf-8")
    start = source.index("    updateProject(")
    assert "this._renderQueue = this._withWaitingStageRows([]);" in source[start:start + 20000]


def test_a_job_landing_after_a_switch_neither_flashes_nor_warns_on_the_other_project():
    """Audit N-3, and nothing flashes when every row was withdrawn in flight."""
    (result,) = _run("""
edit("before", { hold: true });
const job = w._addToRenderQueue();
await settle();
check.releaseHolds("project_switch", "Proj");
w.projectDir = "C:/projects/Other";
await release();
await job;
await settle();
const afterSwitch = { flashes: w.flashes || 0, warned: w.warned || [] };
w.projectDir = "C:/projects/Proj";
holdNext = 1;
const second = w._addToRenderQueue();
await settle();
await w._deleteRenderQueueJob(w._renderQueue.find((row) => row.job_id.startsWith("temp-")));
await release();
await second;
await settle();
const allWithdrawn = { flashes: w.flashes || 0, warned: w.warned || [] };
const third = await w._addToRenderQueue();
out.push({ afterSwitch, allWithdrawn, normal: { flashes: w.flashes || 0, warned: w.warned || [] } });
""")
    assert result["afterSwitch"] == {"flashes": 0, "warned": []}
    assert result["allWithdrawn"] == {"flashes": 0, "warned": []}
    assert result["normal"] == {"flashes": 1, "warned": [1]}


def test_a_refused_row_is_named_by_its_scene_only_when_the_name_survives_the_label_filter():
    """Audit N-1."""
    (result,) = _run("""
w.scenes = [{ scene_id: "a", name: "Scene 2" }, { scene_id: "b", name: "場面 2" },
    { scene_id: "c", name: "Bob's cut" }, { scene_id: "d", name: "A very long scene name that goes on and on" },
    { scene_id: "e", name: "" }];
out.push(["a", "b", "c", "d", "e", "missing"].map((id) => w._stageSceneLabel(id)));
""")
    assert result == ["prompt edit in Scene 2", "prompt edit", "prompt edit", "prompt edit", "prompt edit",
                      "prompt edit"]


def test_a_forced_queue_refresh_while_a_job_waits_keeps_its_row():
    """Audit test gap: `_fetchRenderQueue`'s apply path keeps waiting rows (L1)."""
    (result,) = _run("""
server.jobs.Proj.push({ job_id: "old", range: [90, 99] });
edit("before", { hold: true });
const job = w._addToRenderQueue();
await settle();
w._markStaleReplayApplied = () => {}; w._ownReadApplied = () => {}; w._ownReadEnded = () => {};
const realFetch = globalThis.fetch;
globalThis.fetch = async () => ({ ok: true, headers: new Headers(), json: async () => [...server.jobs.Proj] });
const errors = []; const realError = console.error; console.error = (...a) => errors.push(String(a[1]?.stack || a.join(" ")));
await w._fetchRenderQueue({ ignoreMutationGate: true, reason: "test" });
console.error = realError; if (errors.length) throw new Error(errors.join(" | "));
globalThis.fetch = realFetch;
const refreshed = rows();
await release();
await job;
await settle();
out.push({ refreshed, rows: rows() });
""")
    assert result == {"refreshed": ["old", "temp 0-10"], "rows": ["old", "job-1"]}


def test_a_scene_action_waiting_for_history_records_its_gesture_s_reservation():
    """Audit test gap: the real `_awaitSceneLifecycle` passes the gesture's reservation
    (the M1 wiring); + Queue pressed while it waits does not wait for it."""
    (result,) = _run("""
w._historyIsBusy = () => true;
w._hasStalledHistoryCommit = () => false;
w._refreshSceneActionNotice = () => {};
w._runWaitingSceneActions = () => {};
let token = null;
const create = w._withMutationGesture("createScene", async (diagnostics) => {
    w._reserveRunCutoff(diagnostics, "scene create");
    token = await w._awaitSceneLifecycle("create scene");
    return token;
});
await settle();
const waiting = w._sceneActionQueue().items().filter((item) => item.kind === "lifecycle");
const recorded = waiting.map((item) => item.reservation?.label?.() ?? item.reservation?.id ?? null);
const job = w._addToRenderQueue();
await job;
await settle();
out.push({ recorded: recorded.map((r) => r !== null), routes: routes(), limitFired: timers.some((t) => t.fired) });
""")
    assert result == {"recorded": [True], "routes": ["/queue"], "limitFired": False}


def test_a_settings_read_started_before_an_acknowledged_setting_does_not_overwrite_it():
    """Audit test gap: `_fetchProjectSettings`'s stale-read guard."""
    (result,) = _run("""
Object.assign(w, { _reportProjectLoadFailed: () => {}, _maybeHealFrameConstraint: async () => {},
    _maybeHealDimensionConstraint: async () => {}, _maybeHealAudioConstraint: async () => {},
    _syncSceneResolutionControls: () => {}, _updateViewportHeader: () => {}, _resizeViewportCanvas: () => {},
    _renderTimeline: () => {}, _referencePanelHandle: null });
let answer;
const held = new Promise((r) => { answer = r; });
const realFetch = globalThis.fetch;
globalThis.fetch = () => held;
const read = w._fetchProjectSettings({ ignoreMutationGate: true });
globalThis.fetch = realFetch;
await w._setReferenceFrameThreshold(40);
answer({ ok: true, headers: new Headers(), json: async () => ({ fps: 24, metadata: { reference_frame_threshold: 0 } }) });
await read;
const kept = w._referenceFrameThreshold;
await w._fetchProjectSettings({ ignoreMutationGate: true }).catch(() => {});
out.push({ kept });
""")
    assert result == {"kept": 40}


def test_a_job_waiting_when_the_editor_is_displaced_is_not_queued_and_says_so():
    """Audit test gap: the `gone` path through `_stageRenderJobs`."""
    (result,) = _run("""
const before = direct("before");
const job = w._addToRenderQueue();
await settle();
const leaving = check.waitingStages();
check.releaseHolds("displaced");
await job;
await settle();
out.push({ leaving, routes: routes(), rows: rows(), messages: messages.filter((m) => /Not queued/.test(m)),
    waiting: check.waitingStages() });
""")
    assert result == {"leaving": 1, "routes": [], "rows": [],
                      "messages": ["Not queued: the editor was closed or taken over."], "waiting": 0}
