"""A Run waits for the Controls changes made before it (Run cutoff Part 1.3).

controls_run_wait.js wraps app.queuePrompt: the unit cases drive it with fake
timers and a stand-in ComfyUI original; the integration case runs the real
Controls panel and the real canvas host into a fake ComfyUI queue.
"""
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _sibling(name):
    spec = importlib.util.spec_from_file_location(f"_run_wait_{name}", Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HOST_HARNESS = _sibling("test_controls_host_canvas_js").HARNESS
PANEL_SCRIPT = _sibling("test_controls_panel_js").SCRIPT
WAIT_URL = (ROOT / "web" / "js" / "controls_run_wait.js").as_uri()

PRELUDE = r"""
import assert from 'node:assert/strict';
const mod = await import(WAIT_URL);
let now = 0; const timers = [];
globalThis.setTimeout = (f, ms) => { const t = { f, at: now + (ms || 0), id: timers.length + 1 }; timers.push(t); return t.id; };
globalThis.clearTimeout = (id) => { const t = timers.find((x) => x.id === id); if (t) t.cleared = true; };
const flush = async () => { for (let i = 0; i < 50; i++) await Promise.resolve(); };
const advance = async (ms) => {
    now += ms;
    for (const t of timers.filter((t) => !t.cleared && !t.fired && t.at <= now).sort((a, b) => a.at - b.at)) { t.fired = true; t.f(); }
    await flush();
};
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };
const shown = [], warnings = [], refused = [];
const notify = {
    progress(opts) { const h = { opts, dismissed: false, alive() { return !this.dismissed; }, dismiss() { this.dismissed = true; } }; shown.push(h); return h; },
    warning(message, opts) { warnings.push([message, opts]); },
};
let workflow = { id: 'wf-1' };
const calls = [];
let nextResult = () => Promise.resolve(true);
const app = {
    graph: { v: 0 },
    graphToPrompt: function native() {},
    queuePrompt(...args) { calls.push({ self: this, args, v: app.graph.v, g2p: app.graphToPrompt }); return nextResult(args); },
};
const installedOk = mod.installControlsRunWait({ app, onRefused: (args, code) => refused.push([args, code]), getWorkflow: () => workflow, notify });
const commits = [];
let onCommit = () => {};
mod.registerControlsPanel({ commitForRun() { commits.push(1); onCommit(); } });
const out = [];
"""


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = PRELUDE.replace("WAIT_URL", json.dumps(WAIT_URL)) + body + '\nconsole.log("RESULT=" + JSON.stringify(out));\n'
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


# ── Fast path ───────────────────────────────────────────────────────────────


def test_nothing_pending_calls_the_original_in_the_same_task_with_its_arguments_and_result():
    (result,) = _run("""
const answer = Promise.resolve('queued');
nextResult = () => answer;
const opts = { intent: { trigger_source: 'button' } };
const r = app.queuePrompt(0, 2, opts);
const sync = calls.length;
const other = { other: true };
app.queuePrompt.call(other, -1, 1, ['7']);
out.push({ installedOk, again: mod.installControlsRunWait({ app }), sync, same: r === answer, self: calls[0].self === app,
    args: calls[0].args, sameOpts: calls[0].args[2] === opts, otherSelf: calls[1].self === other, commits: commits.length,
    timers: timers.length, shown: shown.length });
""")
    assert result["installedOk"] is True and result["again"] is False
    assert result["sync"] == 1, "the original runs in the click's task"
    assert result["same"] is True and result["self"] is True and result["sameOpts"] is True
    assert result["args"] == [0, 2, {"intent": {"trigger_source": "button"}}]
    assert result["otherSelf"] is True
    # The panels were asked to commit (nothing was typed, so nothing started).
    assert result["commits"] == 2
    assert result["timers"] == 0 and result["shown"] == 0


# ── Waiting ─────────────────────────────────────────────────────────────────


def test_a_pending_save_holds_the_original_until_it_lands_and_the_write_lands_first():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise.then((ok) => { app.graph.v = 5; return ok; }));
const write = deferred();
mod.noteHostWrite(write.promise);
nextResult = () => Promise.resolve('queued');
const r = app.queuePrompt(0, 1, {});
await flush();
const before = calls.length;
save.resolve(true);
await flush();
const afterSave = calls.length;
write.resolve({ ok: true });
await flush();
out.push({ before, afterSave, after: calls.length, seen: calls[0]?.v, answer: await r, state: mod.controlsRunWaitState() });
""")
    assert result["before"] == 0 and result["afterSave"] == 0, "waits for the save and the host write"
    assert result["after"] == 1
    assert result["seen"] == 5, "the change is in the graph before ComfyUI's original runs"
    assert result["answer"] == "queued"
    assert result["state"] == {"saves": 0, "writes": 0, "chained": 0, "waiting": 0, "generation": 0}


def test_a_field_committed_at_the_call_is_waited_for():
    (result,) = _run("""
const save = deferred();
onCommit = () => { onCommit = () => {}; mod.noteRunSave(save.promise); };
const r = app.queuePrompt(0, 1, {});
await flush();
const before = calls.length;
save.resolve(true);
await flush();
out.push({ before, after: calls.length, answer: await r });
""")
    assert result == {"before": 0, "after": 1, "answer": True}


def test_saves_started_after_the_call_are_not_collected():
    (result,) = _run("""
const first = deferred(), later = deferred();
mod.noteRunSave(first.promise);
const r = app.queuePrompt(0, 1, {});
mod.noteRunSave(later.promise);
first.resolve(true);
await flush();
out.push({ called: calls.length, answer: await r });
later.resolve(false);
""")
    assert result == {"called": 1, "answer": True}


# ── Refusals ────────────────────────────────────────────────────────────────


def test_a_refused_save_refuses_every_waiting_call_with_one_warning():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const a = app.queuePrompt(0, 1, {}), b = app.queuePrompt(0, 1, ['9']);
save.resolve(false);
await flush();
out.push({ a: await a, b: await b, calls: calls.length, warnings, refused: refused.map(([args, code]) => [args, code]) });
""")
    assert result["a"] is False and result["b"] is False, "ComfyUI's own 'not queued' value"
    assert result["calls"] == 0
    assert len(result["warnings"]) == 1
    assert result["warnings"][0][0] == "A Controls change was not applied, so the run did not start."
    assert result["warnings"][0][1] == {"source": "controls-run-wait", "transient": True}
    assert result["refused"] == [[[0, 1, {}], "controls_unsaved"], [[0, 1, ["9"]], "controls_unsaved"]]


def test_a_host_write_alone_is_waited_for_and_its_failure_is_not_a_refusal():
    (result,) = _run("""
const write = deferred(), thrown = deferred();
mod.noteHostWrite(write.promise);
mod.noteHostWrite(thrown.promise);
const r = app.queuePrompt(0, 1, {});
await flush();
const before = calls.length;
write.resolve({ ok: false, rejected: [{ reason: 'mounted refusal' }] });
thrown.reject(new Error('boom'));
await flush();
out.push({ before, after: calls.length, answer: await r, warnings: warnings.length, refused: refused.length });
""")
    assert result == {"before": 0, "after": 1, "answer": True, "warnings": 0, "refused": 0}


def test_a_commit_that_throws_refuses_the_run_fail_closed():
    (result,) = _run("""
onCommit = () => { throw new Error('commit broke'); };
const origWarn = console.warn; console.warn = () => {};
const r = app.queuePrompt(0, 1, ['4']);
console.warn = origWarn;
out.push({ answer: await r, calls: calls.length, warnings: warnings.map((w) => w[0]), refused });
""")
    assert result["answer"] is False and result["calls"] == 0
    assert result["warnings"] == ["A Controls change was not applied, so the run did not start."]
    assert result["refused"] == [[[0, 1, ["4"]], "controls_unsaved"]]


# ── No limit, the notice and Cancel Run ─────────────────────────────────────


def test_no_time_limit_and_the_notice_shows_at_500_ms_and_goes_with_the_wait():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const r = app.queuePrompt(0, 1, {});
await advance(499);
const at499 = shown.length;
await advance(1);
const at500 = shown.length;
await advance(15000);
const at15s = { calls: calls.length, shown: shown.length };
save.resolve(true);
await flush();
out.push({ at499, at500, at15s, answer: await r, calls: calls.length, dismissed: shown[0].dismissed,
    message: shown[0].opts.message, source: shown[0].opts.source, foreground: shown[0].opts.foreground,
    actions: shown[0].opts.actions.map((a) => a.label) });
""")
    assert result["at499"] == 0 and result["at500"] == 1
    assert result["at15s"] == {"calls": 0, "shown": 1}, "no time limit"
    assert result["answer"] is True and result["calls"] == 1
    assert result["dismissed"] is True, "the notice and its Cancel go when the wait ends"
    assert result["message"] == "Waiting for a Controls change to apply"
    assert result["source"] == "controls-run-wait" and result["foreground"] is False
    assert result["actions"] == ["Cancel Run"]


def test_a_dismissed_notice_shows_again_on_the_next_call_of_the_same_wait():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
app.queuePrompt(0, 1, {});
await advance(600);
shown[0].dismiss();
app.queuePrompt(0, 1, {});
const again = shown.length;
app.queuePrompt(0, 1, {});
const stillOne = shown.length;
save.resolve(true);
await flush();
out.push({ again, stillOne, calls: calls.length });
""")
    assert result == {"again": 2, "stillOne": 2, "calls": 3}


def test_cancel_run_refuses_the_waiting_calls_and_frees_later_runs():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const a = app.queuePrompt(0, 1, {}), b = app.queuePrompt(0, 1, ['3']);
await advance(500);
const cancel = shown[0].opts.actions[0];
cancel.fn();
const answers = [await a, await b];
// A later Run does not wait for the cancelled save, even though it never settled.
const later = app.queuePrompt(0, 1, {});
const syncCall = calls.length;
save.resolve(true);
await flush();
// A stale Cancel from the ended wait does nothing to a new wait.
const next = deferred();
mod.noteRunSave(next.promise);
const c = app.queuePrompt(0, 1, {});
cancel.fn();
next.resolve(true);
await flush();
out.push({ answers, syncCall, callsAfter: calls.length, c: await c, dismissed: shown[0].dismissed, dismissFlag: cancel.dismiss,
    refused: refused.map(([args, code]) => [args, code]), warnings: warnings.length });
""")
    assert result["answers"] == [False, False]
    assert result["syncCall"] == 1, "the later Run took the fast path"
    assert result["callsAfter"] == 2, "the cancelled calls never ran; the later Run and the new wait's did"
    assert result["c"] is True
    assert result["dismissed"] is True
    assert result["refused"] == [[[0, 1, {}], "controls_cancelled"], [[0, 1, ["3"]], "controls_cancelled"]]
    assert result["warnings"] == 0


def test_cancel_also_frees_the_write_a_save_started_after_the_run_collected():
    # Found live: the panel's save reaches the canvas host a microtask after the
    # Run collected, so its write is not among the Run's items.
    (result,) = _run("""
const save = deferred(), write = deferred();
mod.noteRunSave(save.promise);
const a = app.queuePrompt(0, 1, {});
await Promise.resolve();
mod.noteHostWrite(write.promise);
await advance(500);
shown[0].opts.actions[0].fn();
const answer = await a;
const later = app.queuePrompt(0, 1, {});
out.push({ answer, laterSync: calls.length, state: mod.controlsRunWaitState() });
write.resolve({ ok: true }); save.resolve(true);
""")
    assert result["answer"] is False
    assert result["laterSync"] == 1, "the Run after Cancel does not wait for the write"
    assert result["state"]["writes"] == 0 and result["state"]["saves"] == 0


def test_cancel_keeps_a_save_started_after_the_click_for_the_next_run():
    # Audit M3: a Mode clicked during the wait, then Cancel, then Run: the new Run
    # must wait for that Mode, which the user chose before pressing it.
    (result,) = _run("""
const first = deferred(), mode = deferred();
mod.noteRunSave(first.promise);
const a = app.queuePrompt(0, 1, {});
mod.noteRunSave(mode.promise.then((ok) => { app.graph.v = 9; return ok; }));
await advance(500);
shown[0].opts.actions[0].fn();
const answer = await a;
const b = app.queuePrompt(0, 1, {});
const bSync = calls.length;
mode.resolve(true);
await flush();
out.push({ answer, bSync, after: calls.length, seen: calls[0]?.v, b: await b });
first.resolve(true);
""")
    assert result["answer"] is False
    assert result["bSync"] == 0, "the next Run waits for the save made after the cancelled click"
    assert result["after"] == 1 and result["seen"] == 9 and result["b"] is True


def test_a_run_with_nothing_pending_behind_a_released_call_still_processing_goes_at_once():
    # Audit M1: ComfyUI's original settles only when its whole processing loop
    # ends. A released call must not hold a later Run that has nothing to wait
    # for, and no Controls notice shows for it.
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const loop = deferred();
nextResult = () => loop.promise;
const a = app.queuePrompt(0, 10, {});
save.resolve(true);
await flush();
const released = calls.length;
nextResult = () => Promise.resolve(false);
const b = app.queuePrompt(0, 1, {});
const bSync = calls.length;
const w = await mod.waitForControls();
await advance(700);
out.push({ released, bSync, w, shown: shown.length, b: await b });
loop.resolve(true);
await a;
""")
    assert result["released"] == 1
    assert result["bSync"] == 2, "the second Run is handed to ComfyUI in the click's task"
    assert result["w"] == "ok"
    assert result["shown"] == 0
    assert result["b"] is False


def test_the_notice_is_only_about_controls_changes_not_a_turn_behind_an_earlier_original():
    result = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const loop = deferred();
nextResult = () => loop.promise;
const a = app.queuePrompt(0, 10, {});
const b = app.queuePrompt(0, 1, {});
save.resolve(true);
await flush();
await advance(700);
const whileProcessing = { calls: calls.length, shown: shown.length };
loop.resolve(true);
await flush();
out.push({ whileProcessing, calls: calls.length });
await Promise.all([a, b]);
// A slow save still shows it, and the notice goes once the save lands.
const slow = deferred(), loop2 = deferred();
mod.noteRunSave(slow.promise);
nextResult = () => loop2.promise;
const c = app.queuePrompt(0, 10, {});
const d = app.queuePrompt(0, 1, {});
await advance(500);
const shownSlow = shown.length;
slow.resolve(true);
await flush();
out.push({ shownSlow, dismissedOnLanding: shown.at(-1)?.dismissed });
loop2.resolve(true);
await Promise.all([c, d]);
""")
    first, second = result
    assert first == {"whileProcessing": {"calls": 1, "shown": 0}, "calls": 2}
    assert second == {"shownSlow": 1, "dismissedOnLanding": True}


def test_the_wait_for_controls_outcomes():
    (result,) = _run("""
const results = [];
results.push(await mod.waitForControls());
let save = deferred(); mod.noteRunSave(save.promise);
let w = mod.waitForControls(); save.resolve(true); results.push(await w);
save = deferred(); mod.noteRunSave(save.promise);
w = mod.waitForControls(); save.resolve(false); results.push(await w);
save = deferred(); mod.noteRunSave(save.promise);
w = mod.waitForControls(); await advance(500); shown.at(-1).opts.actions[0].fn(); results.push(await w);
save = deferred(); mod.noteRunSave(save.promise);
w = mod.waitForControls(); mod.noteGraphConfigured(); save.resolve(true); results.push(await w);
const plain = commits.length;
await mod.waitForControls({ commit: false });
out.push({ results, calls: calls.length, noCommit: commits.length === plain, warnings: warnings.length });
""")
    assert result["results"] == ["ok", "ok", "refused", "cancelled", "workflow_changed"]
    # Audit L2: its caller words the refusal (a View pane in the pane), so no page warning.
    assert result["warnings"] == 0
    assert result["calls"] == 0, "it never calls the original"
    assert result["noCommit"] is True


# ── Workflow identity and other packs ───────────────────────────────────────


def test_a_workflow_switch_or_a_reconfigured_graph_during_the_wait_stops_the_run():
    (result,) = _run("""
let save = deferred();
mod.noteRunSave(save.promise);
const a = app.queuePrompt(0, 1, {});
workflow = { id: 'wf-2' };
save.resolve(true);
await flush();
const first = await a;
save = deferred();
mod.noteRunSave(save.promise);
const b = app.queuePrompt(0, 1, {});
mod.noteGraphConfigured();
save.resolve(true);
await flush();
out.push({ first, second: await b, calls: calls.length, refused: refused.map((r) => r[1]), warnings: warnings.map((w) => w[0]) });
""")
    assert result["first"] is False and result["second"] is False and result["calls"] == 0
    assert result["refused"] == ["run_workflow_changed", "run_workflow_changed"]
    assert result["warnings"] == ["The workflow changed while the run waited, so it did not start."] * 2


def test_auto_queue_commits_nothing_but_still_waits():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const r = app.queuePrompt(0, 1, { intent: { trigger_source: 'auto_queue' } });
const committed = commits.length;
await flush();
const before = calls.length;
save.resolve(true);
await flush();
out.push({ committed, before, after: calls.length, answer: await r });
""")
    assert result == {"committed": 0, "before": 0, "after": 1, "answer": True}


def test_a_one_shot_graph_to_prompt_used_up_during_the_wait_is_put_back():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const oneShot = function restartFromHere() {};
const native = app.graphToPrompt;
app.graphToPrompt = oneShot;
const r = app.queuePrompt(0, 1, {});
// A canvas write's own snapshot uses the hook up.
app.graphToPrompt = native;
save.resolve(true);
await flush();
await r;
out.push({ restored: calls[0].g2p === oneShot });
""")
    assert result == {"restored": True}


def test_a_one_shot_hook_two_waiting_calls_saw_is_used_once():
    # Audit M2: easy-use's "restart from here" installs a one-shot graphToPrompt and
    # calls queuePrompt; the user's Run during the wait saw the same hook. The
    # first call uses it up; the second must serialize the current graph.
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const native = app.graphToPrompt;
const oneShot = function oneShot() { app.graphToPrompt = native; };
app.graphToPrompt = oneShot;
const used = [];
nextResult = async () => { const g = app.graphToPrompt; used.push(g === oneShot ? 'oneShot' : g === native ? 'native' : 'other'); g(); return true; };
const a = app.queuePrompt(0, 1, {}), b = app.queuePrompt(0, 1, {});
save.resolve(true);
await Promise.all([a, b]);
// A later wait whose call saw the native function puts it back over a new hook.
const save2 = deferred();
mod.noteRunSave(save2.promise);
const c = app.queuePrompt(0, 1, {});
const other = function other() {};
app.graphToPrompt = other;
save2.resolve(true);
await c;
app.graphToPrompt = native;
out.push({ used });
""")
    assert result["used"] == ["oneShot", "native", "native"]


# ── Ordering ────────────────────────────────────────────────────────────────


def test_calls_during_one_wait_run_one_original_at_a_time_in_click_order():
    (result,) = _run("""
const save = deferred();
mod.noteRunSave(save.promise);
const originals = [];
nextResult = (args) => { const d = deferred(); originals.push({ n: args[0], d }); return d.promise; };
const answers = [app.queuePrompt(1, 1, {}), app.queuePrompt(2, 1, {}), app.queuePrompt(3, 1, {})];
// A call with nothing pending queues behind the waiting ones.
const free = app.queuePrompt(4, 1, {});
const freeSync = calls.length;
save.resolve(true);
await flush();
const steps = [originals.map((o) => o.n)];
originals[0].d.resolve('one');
await flush();
steps.push(originals.map((o) => o.n));
originals[1].d.reject(new Error('two failed'));
await flush();
steps.push(originals.map((o) => o.n));
originals[2].d.resolve('three');
await flush();
steps.push(originals.map((o) => o.n));
originals[3].d.resolve('four');
const settled = await Promise.allSettled([...answers, free]);
out.push({ freeSync, steps, settled: settled.map((s) => s.status === 'fulfilled' ? s.value : s.reason.message) });
""")
    assert result["freeSync"] == 0
    assert result["steps"] == [[1], [1, 2], [1, 2, 3], [1, 2, 3, 4]]
    assert result["settled"] == ["one", "two failed", "three", "four"]


# ── Pass-through ────────────────────────────────────────────────────────────


def test_the_original_throwing_or_rejecting_passes_through_unchanged():
    (result,) = _run("""
const error = new Error('validation');
nextResult = () => { throw error; };
let fastThrew = null;
try { app.queuePrompt(0, 1, {}); } catch (e) { fastThrew = e === error; }
let save = deferred();
mod.noteRunSave(save.promise);
const waitedThrow = app.queuePrompt(0, 1, {});
save.resolve(true);
const thrown = await waitedThrow.then(() => 'resolved', (e) => e === error);
const rejection = new Error('400');
nextResult = () => Promise.reject(rejection);
save = deferred();
mod.noteRunSave(save.promise);
const waitedReject = app.queuePrompt(0, 1, {});
save.resolve(true);
const rejected = await waitedReject.then(() => 'resolved', (e) => e === rejection);
out.push({ fastThrew, thrown, rejected, refused: refused.length, state: mod.controlsRunWaitState().chained });
""")
    assert result == {"fastThrew": True, "thrown": True, "rejected": True, "refused": 0, "state": 0}


def test_wrappers_inside_and_outside_see_the_arguments_unchanged():
    (result,) = _run("""
// A fresh app: an inner wrapper installed before Sonder's, an outer one after (rgthree's, by load order).
const seen = [];
const base = { queuePrompt(...args) { seen.push(['base', args]); return Promise.resolve(true); } };
const innerOriginal = base.queuePrompt;
base.queuePrompt = function inner(...args) { seen.push(['inner', args]); return innerOriginal.apply(this, args); };
mod.resetControlsRunWaitForTests();
mod.installControlsRunWait({ app: base, notify });
const sonder = base.queuePrompt;
base.queuePrompt = async function outer(...args) { seen.push(['outer', args]); return sonder.apply(this, args); };
const save = deferred();
mod.noteRunSave(save.promise);
const opts = { queueNodeIds: ['5'] };
const r = base.queuePrompt(0, 3, opts);
await flush();
const beforeSave = seen.map((s) => s[0]);
save.resolve(true);
await r;
out.push({ beforeSave, order: seen.map((s) => s[0]), same: seen.every(([, args]) => args[2] === opts && args[1] === 3) });
""")
    assert result["beforeSave"] == ["outer"]
    assert result["order"] == ["outer", "inner", "base"]
    assert result["same"] is True


# ── Integration: the real panel and canvas host into a fake ComfyUI queue ──


INTEGRATION = r"""
const wait = await import(WAIT_URL);
const {mountControlsPanel} = await import(PANEL_URL);
// ComfyUI's queuePrompt as frontend 1.60 shapes it: requests pushed, popped
// last-in-first-out while one is processing, each batch serialized from the graph.
const serialized = [];
let processing = false;
const queueItems = [];
app.queuePrompt = async function (number, batchCount = 1) {
    queueItems.push({ number, batchCount });
    if (processing) return false;
    processing = true;
    try {
        while (queueItems.length) {
            const item = queueItems.pop();
            for (let i = 0; i < item.batchCount; i++) {
                await this.graphToPrompt();
                serialized.push({ number: item.number, steps: sampler.widgets[0].value });
                await new Promise((r) => setTimeout(r, 5));
            }
        }
    } finally { processing = false; }
    return true;
};
wait.installControlsRunWait({ app, getWorkflow: () => 'wf', notify: { progress: () => ({ alive: () => true, dismiss() {} }), warning() {} } });
host.setVisible(true); await settle(); await settle();
const container = new El('div');
const panel = mountControlsPanel(container, host);
await settle();
const walkAll = (n) => [n, ...n.children.flatMap(walkAll)];
const row = walkAll(container).find((n) => n.dataset.controlTarget === 'binding:steps:value');
assert.ok(row, 'the steps Control is shown');
const field = walkAll(row).find((n) => n.tagName === 'INPUT');
// 1. A held value write: the Run serializes the new value.
field.focus(); field.value = '31';
wait_ = true;
const run = app.queuePrompt(0, 1, { intent: { trigger_source: 'button' } });
assert.equal(document.activeElement, field, 'the Run keeps focus in the field');
await deferred();
assert.equal(serialized.length, 0, 'held: nothing serialized yet');
wait_ = false; release();
assert.equal(await run, true);
assert.deepEqual(serialized, [{ number: 0, steps: 31 }]);
// 2. Three Runs during one held write: each serializes once, in click order.
field.value = '32'; release = null;
wait_ = true;
const runs = [app.queuePrompt(1, 1, {}), app.queuePrompt(2, 1, {}), app.queuePrompt(3, 1, {})];
await deferred();
wait_ = false; release();
await Promise.all(runs);
for (let i = 0; i < 40 && serialized.length < 4; i++) await settle();
assert.deepEqual(serialized.slice(1), [{ number: 1, steps: 32 }, { number: 2, steps: 32 }, { number: 3, steps: 32 }]);
panel.destroy();
console.log('ok');
"""


def test_the_real_panel_and_canvas_host_serialize_the_held_value_once_per_run_in_order(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    # The panel's fake DOM, up to its own imports.
    dom = PANEL_SCRIPT.split("const {renderPanelMarkdown}")[0].replace("SCENARIO", '"integration"')
    # The canvas host over a fake graph, up to its first scenario; its assert import is the DOM's.
    host = HOST_HARNESS.split("if(SCENARIO===")[0].replace("import assert from 'node:assert/strict';", "")
    host = host.replace("MODULE_URL", json.dumps((ROOT / "web/js/controls_host_canvas.js").as_uri()))
    # The host's describe hold is named `wait`; the integration toggles it as `wait_`.
    host = host.replace("let calls=[], captures=0, exports=0, release=null, wait=false, reject=false;",
                        "let calls=[], captures=0, exports=0, release=null, wait_=false, reject=false;")
    host = host.replace("if(wait)await new Promise(r=>release=r);", "if(wait_)await new Promise(r=>release=r);")
    assert "wait_" in host
    script = dom + host + INTEGRATION.replace("WAIT_URL", json.dumps(WAIT_URL)).replace(
        "PANEL_URL", json.dumps((ROOT / "web/js/editor_controls_panel.js").as_uri()))
    # A file, not `node -e`: the script is longer than a Windows command line.
    path = tmp_path / "integration.mjs"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


# ── Callers: the controller, the Views words, the install ───────────────────


def test_the_controller_runs_a_branch_after_the_controls_wait_and_maps_each_outcome():
    source = (ROOT / "web" / "js" / "editor_node_controller.js").read_text(encoding="utf-8")
    start = source.index("    async runBranch(target, { receipt = \"\", cutoff = null } = {}) {")
    body = source[start:source.index("\n    }\n", start)]
    assert "flushControlsPanel" not in body
    assert body.index("await waitForControls()") < body.index("return runBranch(target")
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    line = next(l for l in source.splitlines() if l.startswith("const CONTROLS_WAIT_CODES = "))
    views = (ROOT / "web" / "js" / "views_model.js").as_uri()
    script = f"""
{line}
const views = await import({json.dumps(views)});
const words = Object.fromEntries(Object.values(CONTROLS_WAIT_CODES).map(code => [code, views.refusalText({{ code }})]));
console.log("RESULT=" + JSON.stringify({{ codes: CONTROLS_WAIT_CODES, words }}));
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    out = json.loads(next(l for l in result.stdout.splitlines() if l.startswith("RESULT="))[len("RESULT="):])
    assert out["codes"] == {"refused": "controls_unsaved", "cancelled": "controls_cancelled", "workflow_changed": "run_workflow_changed"}
    assert out["words"] == {
        "controls_unsaved": "A Controls edit was not saved, so the output did not run.",
        "controls_cancelled": "The run was canceled while it waited for a Controls change.",
        "run_workflow_changed": "The workflow changed while the run waited, so it did not start.",
    }


def test_the_controller_branch_run_follows_the_wait_outcome():
    # Audit: the source-order test alone passes with the refusal line deleted.
    source = (ROOT / "web" / "js" / "editor_node_controller.js").read_text(encoding="utf-8")
    start = source.index("    async runBranch(target, { receipt = \"\", cutoff = null } = {}) {")
    body = source[source.index(") {", start) + 3:source.index("\n    }\n", start)]
    line = next(l for l in source.splitlines() if l.startswith("const CONTROLS_WAIT_CODES = "))
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = f"""
{line}
let waited = 'ok'; const ran = [];
const waitForControls = async () => waited;
const runBranch = async (target, opts) => {{ ran.push([target, opts]); return {{ state: 'queued' }}; }};
const method = new Function('waitForControls', 'runBranch', 'CONTROLS_WAIT_CODES',
    'return async function (target, {{ receipt = "", cutoff = null }} = {{}}) {{' + {json.dumps(body)} + '}};')(waitForControls, runBranch, CONTROLS_WAIT_CODES);
const self = {{ _hostId: () => 'host-1' }};
const results = [];
for (const w of ['ok', 'refused', 'cancelled', 'workflow_changed', 'odd']) {{ waited = w; results.push(await method.call(self, '42')); }}
console.log("RESULT=" + JSON.stringify({{ results, ran }}));
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    out = json.loads(next(l for l in result.stdout.splitlines() if l.startswith("RESULT="))[len("RESULT="):])
    assert out["ran"] == [["42", {"hostId": "host-1", "receipt": "", "cutoff": None}]], "only an ok wait runs the branch"
    assert out["results"] == [
        {"state": "queued"},
        {"state": "refused", "code": "controls_unsaved"},
        {"state": "refused", "code": "controls_cancelled"},
        {"state": "refused", "code": "run_workflow_changed"},
        {"state": "refused", "code": "controls_unsaved"},
    ]


def test_the_canvas_page_installs_the_wait_with_the_branch_refusal_and_counts_graph_loads():
    source = (ROOT / "web" / "js" / "extension.js").read_text(encoding="utf-8")
    install = source.index("installControlsRunWait({")
    assert source.index("installRunRegistration({ api, app") < install
    block = source[install:source.index("});", install)]
    assert "onRefused: refuseBranchIntent" in block
    assert "app.extensionManager?.workflow?.activeWorkflow" in block
    hook = source.index("    afterConfigureGraph() {")
    assert "noteGraphConfigured();" in source[hook:hook + 120]
    host = (ROOT / "web" / "js" / "controls_host_canvas.js").read_text(encoding="utf-8")
    assert "return noteHostWrite(run);" in host


# ── Run cutoff Phase 1b.2: a canvas relay cycle in flight ──────────────────────


def test_a_run_waits_for_a_relay_cycle_in_flight_and_goes_at_once_when_idle():
    (result,) = _run("""
let cycle = deferred();
let busy = true;
const unregister = mod.registerControlsRelay({ whenIdle: () => (busy ? cycle.promise : null) });
const first = app.queuePrompt(0, 1, {});
await flush();
const held = calls.length;
busy = false;
cycle.resolve();
await flush();
const released = calls.length;
await app.queuePrompt(0, 1, {});
const idle = calls.length;
unregister();
busy = true;
cycle = deferred();
await app.queuePrompt(0, 1, {});
out.push({ held, released, idle, unregistered: calls.length, first: await first });
""")
    assert result == {"held": 0, "released": 1, "idle": 2, "unregistered": 3, "first": True}


def test_a_relay_that_throws_holds_nothing():
    (result,) = _run("""
mod.registerControlsRelay({ whenIdle: () => { throw new Error('boom'); } });
await app.queuePrompt(0, 1, {});
out.push(calls.length);
""")
    assert result == 1
