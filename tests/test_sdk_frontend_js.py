"""Sonder App frontend (SDK v2 Phase 4b), driven under Node with the real modules.

* ``SdkWidgetHost``: the editor position save is debounced, carries the session
  and tab headers, waits while the tab is displaced, survives a dropped
  connection, and is folded into Generate; ``generation_status`` snapshots are
  ordered by ``seq``; a refusal naming another owner or an ended session is
  reported once.
* Session storage: the secret is keyed by session id, the Exit flag is read
  once, and a blocked store never throws.
* Generate controls: the button's faces, the progress line, the outcome
  toasts (which coalesce, so carry no take index), the refusal notices, and a
  fake-DOM pass through click → drain → generate; what the Jobs button says.
* The queue row's error line, the gallery's Open Source Workflow gate, the
  ``generation_status`` dispatch, and the project creation shared with the
  canvas's "+ Create New".

The Launcher and tab pages themselves are checked live (Phase 4b manual rows).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"


def _url(name):
    return json.dumps((JS / name).as_uri())


SCRIPT = r"""
class FakeEl {
    constructor(tag) {
        this.tagName = String(tag).toUpperCase();
        this.style = { cssText: "", display: "" };
        this.dataset = {};
        this.children = [];
        this.listeners = {};
        this.textContent = "";
        this.title = "";
        this.attributes = {};
    }
    append(...nodes) { for (const n of nodes) this.children.push(n); }
    appendChild(n) { this.children.push(n); return n; }
    replaceChildren(...nodes) { this.children = nodes; }
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
    removeEventListener() {}
    setAttribute(k, v) { this.attributes[k] = String(v); }
    getAttribute(k) { return this.attributes[k] ?? null; }
    click() { for (const fn of this.listeners.click || []) fn({ preventDefault() {}, stopPropagation() {} }); }
}
globalThis.document = {
    createElement: (tag) => new FakeEl(tag),
    createTextNode: (text) => ({ textContent: text }),
    querySelector: () => null, querySelectorAll: () => [],
    addEventListener() {}, removeEventListener() {}, body: new FakeEl("body"),
};
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
globalThis.window = {
    comfyAPI: { api: { api: { apiURL: (path) => path } } },
    location: { href: "http://test/" }, localStorage: globalThis.localStorage,
    addEventListener() {}, removeEventListener() {},
};
globalThis.location = { href: "http://test/" };
const sockets = [];
globalThis.WebSocket = class { static OPEN = 1; constructor(url) { this.url = url; this.readyState = 0; sockets.push(this); } send() {} close() {} };

const host = await import(__HOST__);
const gc = await import(__GC__);
const panelWords = await import(__PANEL__);
const notes = await import(__NOTES__);
const queue = await import(__QUEUE__);
const gallery = await import(__GALLERY__);
const sync = await import(__SYNC__);
const pc = await import(__PC__);

const settle = async () => { for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r)); };
const out = {};

// ── SdkWidgetHost ─────────────────────────────────────────────────────────
function harness(responder = () => ({ status: 200, body: { ok: true } })) {
    const timers = new Map();
    let nextTimer = 1;
    const calls = [];
    const h = new host.SdkWidgetHost({
        sessionId: "sdk-1", secret: "s3cret", projectId: "P", tabSessionId: "tab-1",
        defaults: { scene_id: "", selection_start: 0, selection_end: 0 },
        initialValues: { selection_end: 5 },
        fetchImpl: async (url, init = {}) => {
            const call = { url, method: init.method || "GET", headers: init.headers || {},
                body: init.body ? JSON.parse(init.body) : null, keepalive: !!init.keepalive };
            calls.push(call);
            const resp = await responder(call);
            if (resp instanceof Error) throw resp;
            return { ok: resp.status < 400, status: resp.status, json: async () => resp.body };
        },
        setTimeoutImpl: (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
        clearTimeoutImpl: (id) => timers.delete(id),
        debounceMs: 400,
    });
    const fire = async () => { const pending = [...timers.values()]; timers.clear(); pending.forEach((t) => t.fn()); await settle(); };
    return { h, timers, calls, fire };
}

{
    const { h, timers, calls, fire } = harness();
    out.initial = { ...h.values };
    h.setValue("selection_start", 1);
    h.setValue("selection_start", 2);
    h.setValue("selection_end", 9);
    out.debounce_timers = timers.size;
    out.debounce_ms = [...timers.values()][0].ms;
    await fire();
    out.debounce_calls = calls.map((c) => ({ url: c.url, method: c.method, headers: c.headers, body: c.body }));
    h.setValue("selection_end", 9);
    out.noop_timers = timers.size;
    out.node_id = h.getNodeId();
}
{
    const { h, timers, calls, fire } = harness();
    h.setOwnerState("displaced");
    h.setValue("selection_start", 4);
    out.displaced_timers = timers.size;
    h.setOwnerState("ended");
    out.ended_can_write = h.canWrite();
    h.setOwnerState("active");
    out.resumed_timers = timers.size;
    await fire();
    out.resumed_calls = calls.length;
    out.resumed_value = calls[0]?.body?.values?.selection_start;
}
{
    const lost = [];
    const { h, fire } = harness(() => ({ status: 409, body: { ok: false, code: "not_owner" } }));
    h.onOwnershipLost = (code) => lost.push(code);
    h.setValue("selection_start", 3);
    await fire();
    out.not_owner_lost = lost;
}
{
    let fail = true;
    const { h, calls, fire } = harness(() => (fail ? new Error("offline") : { status: 200, body: { ok: true } }));
    const originalWarn = console.warn; console.warn = () => {};
    h.setValue("selection_start", 7);
    await fire();
    console.warn = originalWarn;
    fail = false;
    const ok = await h.flushValues({ keepalive: true });
    out.offline_retry = { attempts: calls.length, ok, keepalive: calls[1]?.keepalive, value: calls[1]?.body?.values?.selection_start };
}
{
    const { h, timers, calls } = harness(() => ({ status: 202, body: { ok: true, run_ids: ["r1"] } }));
    h.setValue("selection_start", 6);
    const result = await h.generate(12, { renderCacheMaxBytes: -1 });
    out.generate = {
        timers_after: timers.size, ok: result.ok, url: calls[0].url, method: calls[0].method,
        count: calls[0].body.count, cache: calls[0].body.render_cache_max_bytes,
        value: calls[0].body.editor_values.selection_start, headers: calls[0].headers,
    };
    await h.generate(0);
    out.generate_min = calls[1].body.count;
    await h.cancelRun("r/1");
    out.cancel = { url: calls[2].url, method: calls[2].method };
}
{
    const ended = [];
    const { h } = harness(() => ({ status: 404, body: { ok: false, code: "session_ended" } }));
    h.onOwnershipLost = (code) => ended.push(code);
    const result = await h.generate(1);
    out.generate_ended = { ok: result.ok, code: result.payload.code, lost: ended };
}
{
    const { h } = harness(() => new Error("down"));
    const result = await h.generate(1);
    out.generate_network = result.payload.code;
}
{
    const { h } = harness();
    const seen = [];
    h.subscribe((status) => seen.push(status.seq));
    const r = [];
    r.push(h.applyStatus({ session_id: "sdk-1", seq: 3, runs: [{ run_id: "a", state: "queued" }] }));
    r.push(h.applyStatus({ session_id: "sdk-1", seq: 3, runs: [] }));
    r.push(h.applyStatus({ session_id: "sdk-1", seq: 3, runs: [{ run_id: "a", state: "running" }] }, { fetched: true }));
    r.push(h.applyStatus({ session_id: "sdk-1", seq: 2, runs: [] }, { fetched: true }));
    r.push(h.applyStatus({ session_id: "sdk-other", seq: 9, runs: [] }));
    r.push(h.applyStatus({ session_id: "sdk-1", seq: "x", runs: [] }));
    out.status_order = { applied: r, seen, active: h.activeRuns().map((run) => run.state) };
}

// ── Edits a refused request did not save are kept ─────────────────────────
async function refusedGenerate(response) {
    const { h, timers, calls } = harness(() => response);
    h.setValue("selection_start", 11);
    const lost = [];
    h.onOwnershipLost = (code) => lost.push(code);
    const result = await h.generate(1);
    return { ok: result.ok, unsaved: h.hasUnsavedValues(), timers: timers.size, lost, posts: calls.length };
}
out.generate_restore = {
    not_installed: await refusedGenerate({ status: 409, body: { ok: false, code: "sdk_not_installed" } }),
    not_owner: await refusedGenerate({ status: 409, body: { ok: false, code: "not_owner" } }),
    busy: await refusedGenerate({ status: 429, body: { ok: false, code: "jobs_full" } }),
    seeds: await refusedGenerate({ status: 500, body: { ok: false, code: "seeds_not_saved" } }),
    network: await refusedGenerate(new Error("down")),
    refused_workflow: await refusedGenerate({ status: 409, body: { ok: false, code: "generate_refused", problems: [] } }),
};
{
    const { h, timers, calls, fire } = harness(() => ({ status: 409, body: { ok: false, code: "not_owner" } }));
    h.setValue("selection_start", 12);
    await fire();
    const afterRefusal = { unsaved: h.hasUnsavedValues(), timers: timers.size, puts: calls.length };
    const { h: h2, timers: t2, fire: fire2 } = harness(() => ({ status: 400, body: { ok: false, code: "invalid_values" } }));
    h2.setValue("selection_start", -5);
    await fire2();
    out.flush_refusals = { not_owner: afterRefusal, invalid_dropped: h2.hasUnsavedValues(), invalid_timers: t2.size };
}
{
    // Run cutoff Part 1.4: Generate does not wait for a values save in flight; its
    // body carries every value, ordered by its sequence.
    let releasePut;
    const order = [];
    const { h, fire } = harness((call) => {
        order.push(`send ${call.method}`);
        if (call.method === "PUT") return new Promise((resolve) => { releasePut = () => { order.push("put answered"); resolve({ status: 200, body: { ok: true } }); }; });
        return { status: 202, body: { ok: true, run_ids: ["r"] } };
    });
    // harness's fetch awaits the responder's value; a promise is awaited too.
    h.setValue("selection_start", 13);
    void fire();
    await settle();
    const pending = h.generate(1);
    await settle();
    const beforeRelease = [...order];
    releasePut();
    await pending;
    out.inflight_order = { beforeRelease, after: order };
}
{
    // An ended session publishes a terminal status and ignores later snapshots.
    const { h } = harness();
    const seen = [];
    h.subscribe((status) => seen.push({ seq: status.seq, runs: status.runs.length, ended: !!status.ended }));
    h.applyStatus({ session_id: "sdk-1", seq: 1, runs: [{ run_id: "a", state: "running" }] });
    h.setOwnerState("ended");
    h.setOwnerState("ended");
    const late = h.applyStatus({ session_id: "sdk-1", seq: 2, runs: [{ run_id: "a", state: "landed" }] });
    out.ended_status = { seen, late };
}

{
    const releases = [];
    const { h, calls } = harness(call => call.method === "PUT"
        ? new Promise(resolve => releases.push(resolve)) : { status: 202, body: { run_ids: ["r"] } });
    h.setValue("selection_start", 20); void h.flushValues();
    h.setValue("selection_start", 30); void h.flushValues();
    // (Generate below is sent without waiting for these: Part 1.4.)
    await settle();
    releases[1]({status: 200, body: {stale: false}}); await settle();
    h.setValue("selection_start", 40);
    const pending = h.generate(1); await settle();
    const before = calls.map(c => c.method);
    releases[0]({status: 200, body: {stale: true}}); await pending;
    h.setValue("selection_start", 50); void h.flushValues({keepalive: true}); await settle();
    const draining = h.drainSaves({timeoutMs: 10});
    let drained = false; draining.then(() => drained = true); await settle();
    const exitWaited = !drained;
    releases[2]({status: 200, body: {stale: true}}); await draining;
    out.all_saves = { before, exitWaited, sequences: calls.map(c => c.body.seq ?? c.body.editor_values_seq),
        keepalive: calls.at(-1).keepalive, unsaved: h.hasUnsavedValues() };
}
{
    const { h, timers } = harness(() => new Promise(() => {}));
    h.setValue("selection_start", 1); void h.flushValues();
    const draining = h.drainSaves({timeoutMs: 10});
    [...timers.values()].find(t => t.ms === 10).fn();
    out.drain_timeout = await draining;
    h.destroy();
}

// ── Session ownership state machine ───────────────────────────────────────
function ownershipHarness({ claimResults = [], heartbeatResults = [] } = {}) {
    const { h } = harness();
    const intervals = new Map();
    let nextInterval = 1;
    const log = [];
    let claims = 0;
    let beats = 0;
    const ownership = host.createSdkOwnership({
        host: h,
        sessionTag: "tag-1",
        claim: async () => { claims += 1; const r = claimResults.shift(); if (r instanceof Error) throw r; return r; },
        heartbeat: async () => { beats += 1; const r = heartbeatResults.shift(); if (r instanceof Error) throw r; return r; },
        onChange: (state) => log.push(state),
        onReclaimed: () => log.push("reclaimed"),
        setIntervalImpl: (fn, ms) => { const id = nextInterval++; intervals.set(id, { fn, ms }); return id; },
        clearIntervalImpl: (id) => intervals.delete(id),
    });
    return { h, ownership, intervals, log, counts: () => ({ claims, beats }) };
}
const mine = (status = "active") => ({ ok: true, owner: { session_tag: "tag-1", status } });
const theirs = { ok: false, code: "locked", owner: { session_tag: "tag-2", status: "active" } };
const noOwner = { ok: false, code: "no_owner", owner: null };
const gone = { ok: false, code: "invalid_sdk_session", status: 409 };
{
    const o = ownershipHarness({ heartbeatResults: [mine("orphaned"), theirs], claimResults: [mine()] });
    o.ownership.start("active");
    const started = { state: o.h.ownerState, interval: [...o.intervals.values()][0]?.ms };
    await o.ownership.beat();
    const orphaned = o.h.ownerState;
    await o.ownership.beat();
    const displaced = { state: o.h.ownerState, heartbeat: o.ownership.heartbeatRunning };
    await o.ownership.beat();
    o.ownership.handleSessionChanged({ owner: null });
    await o.ownership.handleOwnershipLost("not_owner");
    await settle();
    const passive = { state: o.h.ownerState, counts: o.counts() };
    out.own_displace = { started, orphaned, displaced, passive, log: o.log };
}
{
    // `not_owner` with nobody owning the session: claimed back quietly.
    const o = ownershipHarness({ heartbeatResults: [noOwner], claimResults: [mine()] });
    o.ownership.start("active");
    await o.ownership.handleOwnershipLost("not_owner");
    await settle();
    const quiet = { state: o.h.ownerState, log: [...o.log], counts: o.counts() };
    // ...and with another tab owning it: displaced, without a claim.
    const o2 = ownershipHarness({ heartbeatResults: [theirs] });
    o2.ownership.start("active");
    await o2.ownership.handleOwnershipLost("not_owner");
    out.own_not_owner = { quiet, other: { state: o2.h.ownerState, counts: o2.counts() } };
}
{
    // A restarted ComfyUI no longer knows the session: ended, heartbeat stopped.
    const o = ownershipHarness({ heartbeatResults: [noOwner], claimResults: [gone] });
    o.ownership.start("active");
    await o.ownership.beat();
    await settle();
    const ended = { state: o.h.ownerState, heartbeat: o.ownership.heartbeatRunning };
    const o2 = ownershipHarness();
    o2.ownership.start("active");
    await o2.ownership.handleOwnershipLost("session_ended");
    out.own_ended = { ended, claims_after: o.counts().claims, by_refusal: o2.h.ownerState };
}
{
    // A network failure keeps the heartbeat going and recovers on the next beat.
    const o = ownershipHarness({ heartbeatResults: [new Error("offline"), mine()] });
    o.ownership.start("active");
    await o.ownership.beat();
    const down = { state: o.h.ownerState, heartbeat: o.ownership.heartbeatRunning, canWrite: o.h.canWrite() };
    await o.ownership.beat();
    out.own_network = { down, back: o.h.ownerState };
}
{
    // session_changed: mine, another tab's, released; concurrent reclaims claim once.
    const o = ownershipHarness({ claimResults: [mine()] });
    o.ownership.start("active");
    o.ownership.handleSessionChanged({ owner: { session_tag: "tag-1", status: "orphaned" } });
    const orphaned = o.h.ownerState;
    o.ownership.handleSessionChanged({ owner: null });
    o.ownership.handleSessionChanged({ owner: null });
    await settle();
    const reclaimed = { state: o.h.ownerState, claims: o.counts().claims };
    o.ownership.handleSessionChanged({ owner: { session_tag: "tag-2", status: "active" } });
    const displaced = o.h.ownerState;
    o.ownership.stop();
    o.ownership.handleSessionChanged({ owner: null });
    out.own_events = { orphaned, reclaimed, displaced, stopped_heartbeat: o.ownership.heartbeatRunning };
}

// ── Session storage ───────────────────────────────────────────────────────
{
    const map = new Map();
    const store = { getItem: (k) => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) };
    const stored = host.storeSdkSecret("sdk-9", "abc", store);
    const read = host.readSdkSecret("sdk-9", store);
    const keys = [...map.keys()];
    host.forgetSdkSecret("sdk-9", store);
    host.writeSdkExitFlag({ session_id: "sdk-9", project: "P", template_id: "t" }, store);
    const flag = host.takeSdkExitFlag(store);
    const again = host.takeSdkExitFlag(store);
    host.writeSdkExitFlag({ project: "P" }, store);
    const noSession = host.takeSdkExitFlag(store);
    const broken = { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); }, removeItem() { throw new Error("blocked"); } };
    out.storage = {
        stored, read, keys, after_forget: host.readSdkSecret("sdk-9", store),
        flag: flag && { session_id: flag.session_id, project: flag.project, template_id: flag.template_id, has_at: typeof flag.at === "number" },
        again, noSession,
        broken: [host.storeSdkSecret("x", "y", broken), host.readSdkSecret("x", broken), host.takeSdkExitFlag(broken)],
        no_store: [host.storeSdkSecret("x", "y", null), host.readSdkSecret("x", null)],
    };
}

// ── Generate controls: pure parts ─────────────────────────────────────────
{
    const face = (jobs) => { const { label, paused, title } = panelWords.jobsButtonState(jobs); return [label, paused, title]; };
    out.jobs_button = {
        unknown: face(null), empty: face({ total: 0, failed: 0, paused: null }), one: face({ total: 1, waiting: 0 }),
        // Every project's jobs count, not only this page's.
        others: face({ total: 5, waiting: 1, failed: 2 }),
        paused: face({ total: 5, paused: { by: "user" } }), paused_empty: face({ total: 0, paused: { by: "user" } }),
        closed: face({ ok: false, text: "Another server has the list.", total: 0 }),
    };
    // The panel adds what is no job of the list: a View run, and a Generate still
    // waiting for edits. A run that is a job stands in the list already.
    out.beside = gc.runsBesideJobs([
        { run_id: "job", state: "running", app_job_id: "j1" }, { run_id: "view", state: "running", purpose: "branch", template_name: "W" },
        { run_id: "edits", state: "submitting", template_name: "W" }, { run_id: "over", state: "landed" },
        { run_id: "stopping", state: "running", purpose: "branch", canceling: true },
    ], [{ key: "edits", title: "Waiting for 2 edits to save", lines: ["W", "In 0"] }]).map((run) => [run.id, run.view, run.title, run.lines, run.note]);
}
out.notices = {
    ok: gc.generateResultNotice({ ok: true, status: 202, payload: { run_ids: [], job_ids: ["a", "b"], error: null } }),
    refused: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "generate_refused", problems: ["“Seed”: bad.", "“Steps”: worse."] } }, 1),
    not_owner: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "not_owner" } }, 1),
    ended: gc.generateResultNotice({ ok: false, status: 404, payload: { code: "session_ended" } }, 1),
    not_installed: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "sdk_not_installed" } }, 1),
    uninstalling: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "sdk_uninstalling", error: "The Sonder App packages are being removed." } }, 1),
    full: gc.generateResultNotice({ ok: false, status: 429, payload: { code: "jobs_full", error: "No more than 256 jobs can wait at once." } }),
    clear_failed: gc.generateResultNotice({ ok: false, status: 429, payload: { code: "jobs_clear_failed", error: "Clear some." } }),
    unavailable: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "jobs_unavailable", reason: "in_use", error: "Another server." } }),
    seeds: gc.generateResultNotice({ ok: false, status: 500, payload: { code: "seeds_not_saved", error: "The seeds could not be saved." } }),
    network: gc.generateResultNotice({ ok: false, status: 0, payload: { code: "network", error: "Failed to fetch" } }, 1),
    missing_nodes: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "missing_nodes", error: "This workflow needs nodes that aren't installed: X." } }, 1),
    unknown: gc.generateResultNotice({ ok: false, status: 500, payload: {} }),
    // ComfyUI's own check, worded per setting by the server (UX pass Phase 5).
    submit_invalid: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "submit_invalid", error: "x",
        problems: ["“Sampler”: “res_2s” isn't one of its choices.", "“Latent · width”: 7 is below its minimum, 16."] } }),
    empty_problems: gc.generateResultNotice({ ok: false, status: 409, payload: { code: "submit_invalid", error: "x", problems: [] } }),
};
out.clamp = [gc.clampGenerateCount(0), gc.clampGenerateCount(3.4), gc.clampGenerateCount(99), gc.clampGenerateCount("x")];

{
    const { h } = harness(() => ({status: 409, body: {code: "canceled_before_submit"}}));
    h.setValue("selection_start", 12);
    await h.generate(1);
    out.canceled_saved = !h.hasUnsavedValues();
    out.canceled_notice = gc.generateResultNotice({ok:false,payload:{code:"canceled_before_submit"}},1);
    h.applyStatus({session_id:"sdk-1",seq:9,runs:[{run_id:"f",state:"failed"}]});
    const older = h.applyStatus({session_id:"sdk-1",seq:8,runs:[{run_id:"f",state:"failed"}],details:{f:"ValueError: detail"}},{fetched:true});
    out.old_details = {older,seq:h.status.seq,detail:h.details.get("f")};
    h.applyStatus({session_id:"sdk-1",seq:10,runs:[{run_id:"f",state:"failed"}]});
    out.details_after_ws = h.details.get("f");
}

{
    // Run cutoff Part 1.4: the POST leaves in the click task, before any await; a
    // Generate refused with nothing submitted lets its sealed submission go.
    const { h, calls } = harness(call => call.url.endsWith("/generate")
        ? { status: 409, body: { code: "controls_not_saved", error: "Controls change made before this Generate was not saved; nothing was generated." } }
        : { status: 200, body: { ok: true } });
    h.setValue("selection_start", 42);
    const pending = h.generate(1);
    const sync = calls.map(c => `${c.method} ${c.url.split("/").pop()}`);
    const result = await pending;
    out.sync_send = { sync, body: calls[0]?.body?.editor_values?.selection_start, code: result.payload.code,
        saved: !h.hasUnsavedValues(), inFlight: h.generateInFlight };
    // The scene on screen goes along, only as the name a job's row shows.
    await h.generate(1, { scene: { id: "s1", name: "Intro" } });
    out.sent_scene = [calls[0].body.scene ?? null, calls.at(-1).body.scene];
}

{
    // What the job list or the seed save refused added nothing, also with a 5xx: its
    // sealed submission is let go. An answer that says nothing keeps it.
    const cutoff = (await import(new URL("run_cutoff.js", __HOST__))).getRunCutoff();
    const { seal, release } = cutoff, freed = [];
    cutoff.seal = () => ({ submission: "s1", pending: false }); cutoff.release = (id) => freed.push(id);
    out.let_go = {};
    for (const [name, status, body] of [["seeds", 500, { code: "seeds_not_saved" }], ["list", 500, { code: "jobs_not_saved" }],
        ["closed", 503, { code: "jobs_unavailable" }], ["full", 429, { code: "jobs_full" }], ["crash", 500, { code: "" }]]) {
        const { h } = harness(() => ({ status, body: { ok: false, ...body } }));
        freed.length = 0; await h.generate(1); out.let_go[name] = freed.length;
    }
    Object.assign(cutoff, { seal, release });
}

// ── Generate controls: fake DOM ───────────────────────────────────────────
const captured = [];
const seenIds = new Set();
let live = [];
notes.subscribe((list) => {
    live = list;
    for (const n of list) {
        if (seenIds.has(n.id)) continue;
        seenIds.add(n.id);
        captured.push({ tier: n.tier, message: n.message, source: n.source || "", foreground: !!n.foreground });
    }
});
function fakeGenerationHost(initial = { seq: -1, runs: [] }) {
    return {
        listeners: new Set(), status: initial, generated: [], canceled: [], projectId: "P",
        subscribe(fn) { this.listeners.add(fn); fn(this.status); return () => this.listeners.delete(fn); },
        emit(status) { this.status = status; for (const fn of [...this.listeners]) fn(status); },
        async generate(count, opts) { this.generated.push([count, {renderCacheMaxBytes: opts.renderCacheMaxBytes}]); return { ok: true, status: 202, payload: { run_ids: ["r"], error: null } }; },
        async cancelRun(id) { this.canceled.push(id); return { ok: true, status: 200, payload: {} }; },
    };
}
function mount(fake, order, before = null) {
    return gc.createGenerateControls({
        host: fake,
        makeButton: (text, title) => { const b = document.createElement("button"); b.textContent = text; b.title = title; return b; },
        setVariant: (b, variant) => { b.dataset.variant = variant; },
        makeStepButtons: (title, onStep) => { const w = document.createElement("span"); w.onStep = onStep; return w; },
        buttonOptions: { primary: {}, secondary: {} },
        renderCacheMaxBytes: () => 123,
    });
}
{
    const fake = fakeGenerationHost();
    const order = [];
    const controls = mount(fake, order);
    const [button, countGroup, jobsButton] = controls.element.children;
    const [countLabel, steps] = countGroup.children;
    const faces = [];
    faces.push([button.textContent, button.dataset.variant, countLabel.textContent]);
    steps.onStep("up"); steps.onStep("up"); steps.onStep("down"); steps.onStep("up");
    faces.push(countLabel.textContent);
    for (let i = 0; i < 10; i++) steps.onStep("up");
    faces.push(countLabel.textContent);
    for (let i = 0; i < 10; i++) steps.onStep("down");
    steps.onStep("up"); steps.onStep("up");
    button.click();
    await settle();
    out.dom_generate = { order, generated: fake.generated };
    {
        // Sonder App: the click holds its workflow and sends the one on screen at
        // the click, with nothing awaited first (Part 1.4); a switch in flight disables it.
        const app = fakeGenerationHost();
        const events = [];
        Object.assign(app, {
            templateId: "A", switching: false,
            holdWorkflow() { events.push("hold"); return () => events.push("release"); },
            async generate(count, opts) { events.push(["generate", opts.templateId]); return { ok: true, status: 202, payload: { run_ids: ["r"], error: null } }; },
        });
        const appControls = mount(app, [], async () => { events.push("before"); app.templateId = "B"; });
        const [appButton] = appControls.element.children;
        appButton.click();
        await settle();
        out.dom_hold = events;
        app.switching = true;
        app.emit(app.status);
        out.dom_switching_disabled = appButton.disabled;
        appControls.destroy();
    }

    fake.emit({ seq: 0, runs: [{ run_id: "a", state: "queued", index: 1, count: 2 }, { run_id: "b", state: "submitting", index: 2, count: 2 }] });
    faces.push([button.textContent, jobsButton.children[0].textContent, countGroup.style.display]);
    // The shared run notice (run_feedback_notice.js): one live toast per page.
    const progress = live.find((n) => n.source === "run-live:app");
    out.dom_progress = progress && { tier: progress.tier, foreground: progress.foreground, verb: progress.verb, detail: progress.detail };
    fake.emit({ seq: 1, runs: [{ run_id: "a", state: "running", canceling: true, progress: 0.5 }, { run_id: "b", state: "queued", canceling: true }] });
    fake.emit({ seq: 2, runs: [{ run_id: "a", state: "landed", index: 1, count: 2 }, { run_id: "b", state: "canceled", index: 2, count: 2, note: "Canceled before it started." }] });
    faces.push([button.textContent, countGroup.style.display]);
    out.dom_faces = faces;
    out.dom_progress_after = live.filter((n) => n.tier === "progress").length;
    out.dom_toasts = live.filter((n) => n.tier !== "progress").map((n) => [n.tier, n.message]).sort();
    controls.destroy();
    out.dom_listeners_after_destroy = fake.listeners.size;
}
{
    const fake = fakeGenerationHost({seq:0,runs:[]});
    const controls = mount(fake, []);
    const [button, countGroup, jobsButton] = controls.element.children;
    let release;
    fake.generate = () => new Promise(resolve => release = resolve);
    fake.emit({seq:1,runs:[{run_id:"a",state:"running"}]});
    button.click(); await settle();
    const sending = {disabled:button.disabled,label:button.textContent,jobs:jobsButton.children[0].textContent,count:countGroup.children[0].textContent};
    release({ok:true,payload:{run_ids:["b"]}}); await settle();
    // Sixteen unfinished takes and forty waiting: Generate stays, the list has the limit.
    const sixteen = Array.from({length:16},(_,i)=>({run_id:`cap${i}`,state:"queued"}));
    fake.emit({seq:2,runs:sixteen,jobs:{waiting:40,total:40,paused:null,running:null}});
    out.side_by_side = {sending,disabled:button.disabled,jobs:jobsButton.children[0].textContent};
    fake.emit({seq:3,runs:[],jobs:{waiting:1,total:1,paused:{by:"user",code:"",text:""},running:null}});
    out.side_by_side.paused = [jobsButton.children[0].textContent, jobsButton.children[0].style.color !== ""];
    fake.emit({seq:4,runs:[],jobs:null});
    out.side_by_side.none = [jobsButton.children[0].textContent, jobsButton.style.display || "", jobsButton.children[0].style.color || ""];
    controls.destroy();
}
{
    // The jobs' own notices: paused, before the restart, added while paused, and a
    // failed Resume. One toast each while it stands, gone with its reason.
    const calls = [], jobs = (waiting, paused, extra = {}) => ({waiting, total: waiting, paused, running: null, notice: null, ...extra});
    const fake = Object.assign(fakeGenerationHost({seq:0,runs:[],jobs:jobs(3,{by:"restart",code:"",text:""},{total:6,others:2,restarted:3})}), {
        jobs: { resume: async () => { calls.push("resume"); return {ok:false,payload:{error:"Sonder can't save the job list."}}; },
                dismissNotice: async () => { calls.push("dismiss"); return {ok:true}; } },
        generate: async () => ({ok:true,status:202,payload:{run_ids:[],job_ids:["j"],paused:{by:"user",text:""}}}),
    });
    for (const n of [...live]) notes.dismiss(n.id);
    const shown = () => live.filter(n => String(n.source).startsWith("jobs-")).map(n => [n.tier, n.message, n.detail || null, (n.actions || []).map(a => a.label).join()]);
    const controls = mount(fake, []);
    out.jobs_notices = {restart: shown()};
    const id = live.find(n => n.source === "jobs-restart").id;
    // Two of the page's four are new: only the old ones are "from before the restart".
    fake.emit({seq:1,runs:[],jobs:jobs(4,{by:"restart",code:"",text:""},{total:5,others:1,restarted:2})});
    out.jobs_notices.fewer = shown(); out.jobs_notices.same = live.some(n => n.id === id);
    notes.dismiss(id); fake.emit({seq:2,runs:[],jobs:jobs(1,{by:"restart",code:"",text:""})});
    out.jobs_notices.closed = shown();
    // The words behind the message are kept current too; a job of this page that is
    // being taken back is in the total, and is nobody else's.
    const why = {by:"sonder",code:"no_gate",text:"why"};
    fake.emit({seq:2.1,runs:[],jobs:jobs(2,why,{total:4,others:1})}); fake.emit({seq:2.2,runs:[],jobs:jobs(3,why,{total:3,others:0})});
    out.jobs_notices.current = shown();
    fake.emit({seq:3,runs:[],jobs:jobs(2,{by:"user",code:"",text:""})});
    controls.element.children[0].click(); await settle();
    out.jobs_notices.added = shown();
    // The same after a restart that left this page nothing: its new jobs are not old.
    fake.emit({seq:3.1,runs:[],jobs:jobs(2,{by:"restart",code:"",text:""},{total:7,others:5,restarted:0})});
    out.jobs_notices.addedAfterRestart = shown();
    await live.find(n => n.source === "jobs-added").actions[0].fn(); await settle();
    out.jobs_notices.failed = shown(); for (const n of [...live]) if (n.source === "jobs-action") notes.dismiss(n.id);
    fake.emit({seq:4,runs:[],jobs:jobs(2,{by:"sonder",code:"unreachable",text:"Sonder couldn't reach ComfyUI."})});
    out.jobs_notices.sonder = shown();
    fake.emit({seq:5,runs:[],jobs:jobs(2,null)});
    out.jobs_notices.resumed = shown();
    fake.emit({seq:6,runs:[],jobs:jobs(0,{by:"sonder",code:"unreachable",text:"x"},{notice:{code:"list_damaged",text:"The job list was damaged."}})});
    out.jobs_notices.notice = shown();
    await live.find(n => n.source === "jobs-notice").actions[0].fn(); out.jobs_notices.calls = calls;
    controls.destroy(); out.jobs_notices.destroyed = shown();
    // A page opened on jobs that were added after the restart, the list still paused.
    const later = Object.assign(fakeGenerationHost({seq:0,runs:[],jobs:jobs(2,{by:"restart",code:"",text:""},{total:7,others:5,restarted:0})}), {jobs: fake.jobs});
    const reopened = mount(later, []);
    out.jobs_notices.reloaded = shown(); reopened.destroy();
}
{
    const fake = fakeGenerationHost({seq:0,runs:[]});
    const controls = mount(fake, []);
    for (const n of [...live]) notes.dismiss(n.id);
    for(let i=0;i<50;i++) {
        const runs = Array.from({length:i+1},(_,n)=>({run_id:`long${n}`,state:n===i?"running":"landed"})).slice(-25);
        fake.emit({seq:i+1,runs});
    }
    // Takes landing one after another: one live toast follows the running take,
    // the landed ones coalesce into one receipt toast (the server trims at 25).
    out.trimmed = {live: live.filter(n => n.tier === "progress").length, verb: live.find(n => n.tier === "progress")?.verb,
        landed: live.filter(n => n.tier === "success").map(n => n.count)};
    controls.destroy();
}
{
    const fake = fakeGenerationHost({seq:0,runs:[]});
    let reads=0;
    fake.details=new Map();
    fake.refreshStatus=async()=>{
        reads++;
        fake.details.set("detail-run","ValueError: private detail");
        fake.emit(fake.status);
    };
    const controls=mount(fake,[]);
    fake.emit({seq:1,runs:[{run_id:"detail-run",state:"failed",note:"The run failed."}]});
    await settle();
    out.failure_detail={reads,detail:live.find(n=>n.tier === "error" && n.message === "Take failed")?.detail};
    controls.destroy();
}
{
    // The click sends at once; the ✕ of a Generate that waits on the server for edits
    // reaches the server's own cancel of that run while the click is still unanswered.
    let release;
    const { h, calls } = harness(call => call.url.endsWith("/generate")
        ? new Promise(resolve => release = resolve) : { status: 200, body: { ok: true, canceling: [] } });
    h.applyStatus({session_id:"sdk-1",seq:0,runs:[{run_id:"old",state:"running"}]});
    h.setValue("selection_start",43);
    const controls = mount(h, []);
    controls.element.children[0].click(); await settle();
    await h.cancelRun("edits");
    release({status: 409, body: {code: "canceled_before_submit"}}); await settle();
    out.cancel_before_host = {calls:calls.map(c=>`${c.method} ${c.url.split("/").pop()}`),
        values:calls.find(c=>c.url.endsWith("/generate"))?.body.editor_values.selection_start};
    controls.destroy();
}
{
    // The real order: the host starts at seq -1, a fetched snapshot primes the
    // controls silently, then live snapshots announce new outcomes only.
    for (const n of [...live]) notes.dismiss(n.id);
    const before = captured.length;
    const { h } = harness();
    const controls = mount(h, []);
    h.applyStatus({ session_id: "sdk-1", seq: 7, runs: [{ run_id: "x", state: "landed" }, { run_id: "y", state: "failed", note: "boom" }] }, { fetched: true });
    h.applyStatus({ session_id: "sdk-1", seq: 8, runs: [{ run_id: "x", state: "landed" }, { run_id: "y", state: "failed", note: "boom" }, { run_id: "z", state: "failed", note: "new" }] });
    await settle();
    out.primed_toasts = captured.slice(before).map((n) => [n.tier, n.message]);
    // An ended session ends the progress line too.
    h.applyStatus({ session_id: "sdk-1", seq: 9, runs: [{ run_id: "w", state: "running", progress: 0.1 }] });
    const progressBefore = live.filter((n) => n.source === "run-live:app").length;
    h.setOwnerState("ended");
    out.ended_progress = { before: progressBefore, after: live.filter((n) => n.source === "run-live:app").length,
        face: controls.element.children[0].textContent };
    controls.destroy();
}

// ── The Launcher module is inert outside its page ─────────────────────────
{
    const touched = [];
    const realDocument = globalThis.document;
    const realFetch = globalThis.fetch;
    globalThis.fetch = (...args) => { touched.push(`fetch ${args[0]}`); return Promise.reject(new Error("no")); };
    globalThis.document = new Proxy({ body: { dataset: {} } }, {
        get(target, key) {
            if (key === "body") return target.body;
            touched.push(`document.${String(key)}`);
            return realDocument[key];
        },
    });
    const landing = await import(__LANDING__);
    globalThis.document = realDocument;
    globalThis.fetch = realFetch;
    out.landing_inert = {
        touched,
        marker: [landing.isLauncherPage({ body: { dataset: { sonderLauncher: "true" } } }), landing.isLauncherPage({ body: { dataset: {} } }), landing.isLauncherPage(null)],
    };
}

// ── Queue row error line ──────────────────────────────────────────────────
out.queue_error = [
    queue.queueJobErrorText({ status: "pending", error: "  Returned: the run was interrupted.  " }),
    queue.queueJobErrorText({ status: "failed", error: "Sampler error" }),
    queue.queueJobErrorText({ status: "running", error: "stale" }),
    queue.queueJobErrorText({ status: "completed", error: "old" }),
    queue.queueJobErrorText({ status: "pending" }),
];

// ── Open Source Workflow gate ─────────────────────────────────────────────
{
    const handler = { onOpenSourceWorkflow() {} };
    const mp4 = { path: "takes/a.mp4" };
    const webm = { path: "takes/a.webm" };
    const notEmbedded = { path: "takes/a.mp4", generation_summary: { has_embedded_workflow: false } };
    const embeddedWebm = { path: "takes/a.webm", generation_summary: { has_embedded_workflow: true } };
    out.gallery_gate = {
        canvas_mp4: gallery.sourceWorkflowMenuDisabled({ ...handler, canOpenSourceWorkflow: () => true }, mp4),
        no_flag_handler: gallery.sourceWorkflowMenuDisabled(handler, mp4),
        tab_mp4: gallery.sourceWorkflowMenuDisabled({ ...handler, canOpenSourceWorkflow: () => false }, mp4),
        no_handler: gallery.sourceWorkflowMenuDisabled({}, mp4),
        not_embedded: gallery.sourceWorkflowMenuDisabled({ ...handler, canOpenSourceWorkflow: () => true }, notEmbedded),
        webm_unknown: gallery.sourceWorkflowMenuDisabled({ ...handler, canOpenSourceWorkflow: () => true }, webm),
        webm_embedded: gallery.sourceWorkflowMenuDisabled({ ...handler, canOpenSourceWorkflow: () => true }, embeddedWebm),
    };
}

// ── generation_status dispatch ────────────────────────────────────────────
{
    const got = [];
    const connection = sync.connectProjectSync("P", { onGenerationStatus: (event) => got.push(event.seq), onRunFinished: () => got.push("rf") }, { clientId: "c" });
    const ws = sockets.at(-1);
    ws.onmessage({ data: JSON.stringify({ type: "generation_status", session_id: "s", seq: 4, runs: [] }) });
    ws.onmessage({ data: JSON.stringify({ type: "run_finished" }) });
    connection.close();
    out.dispatch = got;
}

// ── Project creation shared with "+ Create New" ───────────────────────────
async function createWith(projects) {
    const calls = [];
    const fetchImpl = async (url, init = {}) => {
        calls.push({ url, method: init.method || "GET", body: init.body ? JSON.parse(init.body) : null });
        if (url === "/sonder-editor/project") return { ok: true, status: 201, json: async () => ({ project_id: "pid", name: "Shot A" }) };
        if (url === "/sonder-editor/projects") return { ok: true, status: 200, json: async () => ({ projects }) };
        return { ok: true, status: 201, json: async () => ({}) };
    };
    const result = await pc.createSonderProject({ name: "  Shot A ", fps: 24, width: 960, height: 544, apiURL: (p) => p, fetchImpl });
    return { calls, folder: result.folder };
}
{
    const fresh = await createWith([{ project_id: "pid", name: "Shot A", path: "C:\\projects\\Shot-A", scene_count: 0 }]);
    const existing = await createWith([{ project_id: "pid", name: "Shot A", path: "/p/Shot-A", scene_count: 2 }]);
    let missingName = "";
    try { await pc.createSonderProject({ name: "  ", fetchImpl: async () => { throw new Error("must not fetch"); } }); }
    catch (err) { missingName = err.message; }
    let serverError = "";
    try {
        await pc.createSonderProject({ name: "x", apiURL: (p) => p,
            fetchImpl: async () => ({ ok: false, status: 400, json: async () => ({ error: "Invalid prompt channel template" }) }) });
    } catch (err) { serverError = err.message; }
    let sceneFailure = null;
    try {
        await pc.createSonderProject({ name: "y", apiURL: (p) => p, fetchImpl: async (url, init = {}) => {
            if (url === "/sonder-editor/project") return { ok: true, status: 201, json: async () => ({ project_id: "q", name: "y" }) };
            if (url === "/sonder-editor/projects") return { ok: true, status: 200, json: async () => ({ projects: [{ project_id: "q", name: "y", path: "/p/y", scene_count: 0 }] }) };
            return { ok: false, status: 500, json: async () => ({ error: "disk full" }) };
        } });
    } catch (err) { sceneFailure = { message: err.message, folder: err.folder, listed: (err.projects || []).length }; }
    out.create = {
        sceneFailure,
        post: fresh.calls[0], list: fresh.calls[1], scene: fresh.calls[2], folder: fresh.folder,
        existing_calls: existing.calls.map((c) => `${c.method} ${c.url}`), existing_folder: existing.folder,
        missingName, serverError,
        folder_name: [pc.projectFolderName({ path: "D:\\a\\b c" }), pc.projectFolderName({ path: "/x/y/" }), pc.projectFolderName(null)],
    };
}

console.log(JSON.stringify(out));
process.exit(0);
"""


@pytest.fixture(scope="module")
def results():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the Sonder App frontend tests")
    script = (SCRIPT
              .replace("__HOST__", _url("sdk_host.js"))
              .replace("__GC__", _url("generate_controls.js"))
              .replace("__PANEL__", _url("jobs_panel.js"))
              .replace("__NOTES__", _url("editor_notifications.js"))
              .replace("__QUEUE__", _url("shared_render_queue.js"))
              .replace("__GALLERY__", _url("shared_asset_gallery.js"))
              .replace("__SYNC__", _url("cross_tab_sync.js"))
              .replace("__PC__", _url("project_create.js"))
              .replace("__LANDING__", _url("sdk_landing.js")))
    result = subprocess.run([node, "--input-type=module"], input=script, capture_output=True,
                            text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_position_saves_are_debounced_and_carry_the_session_headers(results):
    assert results["initial"] == {"scene_id": "", "selection_start": 0, "selection_end": 5}
    assert results["debounce_timers"] == 1 and results["debounce_ms"] == 400
    assert results["debounce_calls"] == [{
        "url": "/sonder-editor/sdk/session/sdk-1/values",
        "method": "PUT",
        "headers": {"X-Sonder-SDK-Session": "s3cret", "X-Sonder-Tab-Session": "tab-1",
                    "Content-Type": "application/json"},
        "body": {"values": {"scene_id": "", "selection_start": 2, "selection_end": 9}, "seq": 1},
    }]
    assert results["noop_timers"] == 0
    assert results["node_id"] == "sdk-1"


def test_a_displaced_tab_holds_its_change_until_it_owns_the_session_again(results):
    assert results["displaced_timers"] == 0
    assert results["ended_can_write"] is False
    assert results["resumed_timers"] == 1
    assert results["resumed_calls"] == 1 and results["resumed_value"] == 4


def test_a_refusal_naming_another_owner_reports_the_loss(results):
    assert results["not_owner_lost"] == ["not_owner"]
    assert results["generate_ended"] == {"ok": False, "code": "session_ended", "lost": ["session_ended"]}


def test_an_offline_save_is_kept_and_sent_later_with_keepalive(results):
    assert results["offline_retry"] == {"attempts": 2, "ok": True, "keepalive": True, "value": 7}


def test_generate_folds_in_the_pending_save_and_clamps_the_count(results):
    gen = results["generate"]
    assert gen["timers_after"] == 0  # the debounced PUT is dropped: Generate saves these values
    assert gen["ok"] is True and gen["method"] == "POST"
    assert gen["url"] == "/sonder-editor/sdk/session/sdk-1/generate"
    assert gen["count"] == 8 and results["generate_min"] == 1
    assert gen["cache"] == -1  # unlimited survives (renderCacheMaxBytes returns -1)
    assert gen["value"] == 6
    assert gen["headers"]["X-Sonder-Tab-Session"] == "tab-1"
    assert results["cancel"] == {"url": "/sonder-editor/sdk/session/sdk-1/runs/r%2F1/cancel", "method": "POST"}
    assert results["generate_network"] == "network"


def test_status_snapshots_are_ordered_by_seq(results):
    order = results["status_order"]
    # ws seq 3 applies; a repeat over ws is dropped; a fetched repeat applies;
    # an older one, another session's and a malformed one are dropped.
    assert order["applied"] == [True, False, True, False, False, False]
    assert order["seen"] == [-1, 3, 3]
    assert order["active"] == ["running"]


def test_session_storage_holds_the_secret_by_id_and_the_exit_flag_once(results):
    storage = results["storage"]
    assert storage["stored"] is True and storage["read"] == "abc"
    assert storage["keys"] == ["sonder-sdk-session:sdk-9"]
    assert storage["after_forget"] == ""
    assert storage["flag"] == {"session_id": "sdk-9", "project": "P", "template_id": "t", "has_at": True}
    assert storage["again"] is None and storage["noSession"] is None
    assert storage["broken"] == [False, "", None]
    assert storage["no_store"] == [False, ""]


def test_jobs_button_faces(results):
    assert results["jobs_button"] == {
        "unknown": ["Jobs", False, "No jobs running or waiting"], "empty": ["Jobs", False, "No jobs running or waiting"],
        "one": ["Jobs · 1", False, "1 job running or waiting"], "others": ["Jobs · 5", False, "5 jobs running or waiting, 2 failed"],
        "paused": ["Jobs · Paused", True, "5 jobs running or waiting, paused"],
        "paused_empty": ["Jobs · Paused", True, "No jobs running or waiting, paused"],
        "closed": ["Jobs", False, "Another server has the list."],
    }
    assert results["beside"] == [
        ["view", True, "View run", ["W"], ""],
        ["edits", False, "Generate", ["W", "In 0"], "Waiting for 2 edits to save"],
        ["stopping", True, "View run", [], "Canceling…"],
    ]
    assert results["clamp"] == [1, 3, 8, 1]


def test_a_missing_node_refusal_says_so(results):
    assert results["notices"]["missing_nodes"] == {"tier": "error", "message": "This workflow needs nodes that aren't installed.",
                                                  "detail": "This workflow needs nodes that aren't installed: X."}


def test_refusal_notices_put_the_sentence_in_message_and_the_reason_in_detail(results):
    notices = results["notices"]
    assert notices["ok"] is None
    assert notices["refused"] == {"tier": "error", "message": "This workflow can't generate yet.",
                                  "detail": "“Seed”: bad.\n“Steps”: worse."}
    assert notices["not_owner"] is None and notices["ended"] is None
    assert notices["not_installed"]["message"] == "The Sonder App packages are not installed."
    assert "Settings → Sonder App" in notices["not_installed"]["detail"]
    assert notices["uninstalling"]["tier"] == "warning"
    assert notices["uninstalling"]["message"] == "The Sonder App packages are being removed."
    assert notices["full"] == {"tier": "warning", "message": "The job list is full.", "detail": "No more than 256 jobs can wait at once."}
    assert notices["clear_failed"] == {"tier": "warning", "message": "The job list is full.", "detail": "Clear some."}
    assert notices["unavailable"] == {"tier": "error", "message": "Generate isn't possible right now.", "detail": "Another server."}
    assert notices["seeds"] == {"tier": "error", "message": "Generate isn't possible right now.", "detail": "The seeds could not be saved."}
    assert notices["network"]["message"] == "Couldn't reach ComfyUI to generate."
    assert notices["unknown"] == {"tier": "error", "message": "Generate didn't start.", "detail": None}
    assert notices["submit_invalid"] == {"tier": "error", "message": "ComfyUI can't run these settings.",
                                         "detail": "“Sampler”: “res_2s” isn't one of its choices.\n“Latent · width”: 7 is below its minimum, 16."}
    assert notices["empty_problems"] == {"tier": "error", "message": "ComfyUI can't run these settings.", "detail": None}


def test_the_jobs_say_why_they_wait(results):
    n = results["jobs_notices"]
    more = "2 jobs of other pages and projects will start too."
    assert n["restart"] == [["warning", "3 jobs are waiting from before the restart", more, "Resume"]]
    # The same toast counts down, and one the user closed stays closed.
    assert n["fewer"] == [["warning", "2 jobs are waiting from before the restart",
                           "1 job of other pages and projects will start too.", "Resume"]] and n["same"] is True
    assert n["closed"] == []
    assert n["current"] == [["error", "Jobs are paused", "why", "Resume"]]
    assert n["added"] == n["addedAfterRestart"] == [["warning", "Added. Jobs are paused.", None, "Resume"]]
    assert n["reloaded"] == [["warning", "Jobs are paused since the restart",
                              "5 jobs of other pages and projects will start too.", "Resume"]]
    assert ["error", "Couldn't resume the jobs.", "Sonder can't save the job list.", ""] in n["failed"]
    assert ["error", "Jobs are paused", "Sonder couldn't reach ComfyUI.", "Resume"] in n["sonder"]
    assert n["resumed"] == []
    assert n["notice"] == [["warning", "The job list was damaged.", None, "Dismiss"]]  # nothing waits: no pause to tell
    assert n["calls"] == ["resume", "dismiss"] and n["destroyed"] == []


def test_generate_controls_drive_the_host(results):
    assert results["dom_generate"] == {"order": [], "generated": [[3, {"renderCacheMaxBytes": 123}]]}
    # The Sonder App's workflow is held from the click and sent as it was then.
    assert results["dom_hold"] == ["hold", ["generate", "A"], "release"]
    assert results["dom_switching_disabled"] is True
    faces = results["dom_faces"]
    assert faces[0] == ["Generate", "primary", "×1"]
    assert faces[1] == "×3"
    assert faces[2] == "×8"
    assert faces[3] == ["Generate", "Jobs", ""]  # count remains visible
    assert faces[4] == ["Generate", ""]
    # The shared run notice: one live toast, its outcome and receipts.
    assert results["dom_progress"] == {"tier": "progress", "foreground": True, "verb": "Queued", "detail": "+1 waiting"}
    assert results["dom_progress_after"] == 0
    assert results["dom_toasts"] == [["success", "Take landed on the timeline"], ["warning", "Canceled before it started"]]
    assert results["dom_listeners_after_destroy"] == 0


def test_a_reopened_session_does_not_repeat_old_outcomes(results):
    assert results["primed_toasts"] == [["error", "Take failed"]]


def test_an_ended_session_ends_the_progress_line(results):
    assert results["ended_progress"] == {"before": 1, "after": 0, "face": "Generate"}
    assert results["ended_status"] == {
        "seen": [{"seq": -1, "runs": 0, "ended": False}, {"seq": 1, "runs": 1, "ended": False},
                 {"seq": 1, "runs": 0, "ended": True}],
        "late": False,
    }


def test_generate_keeps_edits_it_did_not_save(results):
    restore = results["generate_restore"]
    # Refused before the server saved anything: kept, and saved again shortly
    # (not when another tab owns it or the network is down: no retry loop).
    assert restore["not_installed"] == {"ok": False, "unsaved": True, "timers": 1, "lost": [], "posts": 1}
    assert restore["busy"]["unsaved"] is True and restore["busy"]["timers"] == 1
    assert restore["not_owner"] == {"ok": False, "unsaved": True, "timers": 0, "lost": ["not_owner"], "posts": 1}
    assert restore["network"]["unsaved"] is True and restore["network"]["timers"] == 0
    # Saved by the server before it refused the workflow or tried to submit.
    assert restore["refused_workflow"]["unsaved"] is False
    assert restore["seeds"]["unsaved"] is False


def test_a_refused_save_keeps_its_edits_unless_they_were_invalid(results):
    refusals = results["flush_refusals"]
    assert refusals["not_owner"] == {"unsaved": True, "timers": 0, "puts": 1}
    assert refusals["invalid_dropped"] is False and refusals["invalid_timers"] == 0


def test_an_older_save_lands_before_generate(results):
    order = results["inflight_order"]
    assert order["beforeRelease"] == ["send PUT", "send POST"]
    assert order["after"] == ["send PUT", "send POST", "put answered"]


def test_ownership_displaced_tab_never_claims_on_its_own(results):
    o = results["own_displace"]
    assert o["started"] == {"state": "active", "interval": 10000}
    assert o["orphaned"] == "orphaned"
    assert o["displaced"] == {"state": "displaced", "heartbeat": False}
    # A beat, a release event and a refused write all leave it displaced, unclaimed.
    assert o["passive"] == {"state": "displaced", "counts": {"claims": 0, "beats": 2}}
    assert o["log"] == ["active", "orphaned", "displaced"]


def test_ownership_not_owner_asks_who_owns_it(results):
    o = results["own_not_owner"]
    assert o["quiet"]["state"] == "active"
    assert "displaced" not in o["quiet"]["log"] and "reclaimed" in o["quiet"]["log"]
    assert o["quiet"]["counts"] == {"claims": 1, "beats": 1}
    assert o["other"] == {"state": "displaced", "counts": {"claims": 0, "beats": 1}}


def test_ownership_ends_when_the_server_forgets_the_session(results):
    o = results["own_ended"]
    assert o["ended"] == {"state": "ended", "heartbeat": False}
    assert o["claims_after"] == 1
    assert o["by_refusal"] == "ended"


def test_ownership_survives_a_network_blip(results):
    assert results["own_network"] == {
        "down": {"state": "reconnecting", "heartbeat": True, "canWrite": True},
        "back": "active",
    }


def test_ownership_follows_session_changed(results):
    assert results["own_events"] == {
        "orphaned": "orphaned",
        "reclaimed": {"state": "active", "claims": 1},
        "displaced": "displaced",
        "stopped_heartbeat": False,
    }


def test_the_launcher_module_does_nothing_outside_its_page(results):
    """ComfyUI imports every script under web/ on its canvas page."""
    assert results["landing_inert"] == {"touched": [], "marker": [True, False, False]}


def test_queue_rows_show_why_a_job_waits_or_failed(results):
    assert results["queue_error"] == ["Returned: the run was interrupted.", "Sampler error", "", "", ""]


def test_open_source_workflow_needs_a_handler_and_a_workflow(results):
    assert results["gallery_gate"] == {
        "canvas_mp4": False,
        "no_flag_handler": False,  # the dormant card passes no check: unchanged
        "tab_mp4": True,
        "no_handler": True,
        "not_embedded": True,
        "webm_unknown": True,
        "webm_embedded": False,
    }


def test_generation_status_reaches_its_handler(results):
    assert results["dispatch"] == [4, "rf"]


def test_project_creation_is_shared_with_create_new(results):
    create = results["create"]
    assert create["post"]["method"] == "POST" and create["post"]["url"] == "/sonder-editor/project"
    body = create["post"]["body"]
    assert body["name"] == "Shot A"
    assert (body["fps"], body["width"], body["height"]) == (24, 960, 544)
    assert body["template_id"] == "free"
    assert "prompt_channel_template" in body and "frame_constraint" in body
    assert create["list"] == {"url": "/sonder-editor/projects", "method": "GET", "body": None}
    assert create["scene"] == {"url": "/sonder-editor/project/Shot-A/scenes", "method": "POST",
                               "body": {"name": "Scene 1", "duration_frames": 241}}
    assert create["folder"] == "Shot-A"
    assert create["existing_calls"] == ["POST /sonder-editor/project", "GET /sonder-editor/projects"]
    assert create["existing_folder"] == "Shot-A"
    assert create["missingName"] == "Project name is required"
    assert create["serverError"] == "Invalid prompt channel template"
    assert create["folder_name"] == ["b c", "", ""]
    # The project exists when its first scene fails: the error carries the list.
    assert create["sceneFailure"] == {"message": "disk full", "folder": "y", "listed": 1}


def test_the_canvas_create_new_uses_the_shared_helper():
    """Pinned call site: the Launcher and the node card must create projects one way."""
    extension = (JS / "extension.js").read_text(encoding="utf-8")
    body = extension.split("async function createProjectFromNode(", 1)[1].split("\nfunction ", 1)[0]
    assert "createSonderProject(" in body
    assert 'fetch(api.apiURL("/sonder-editor/project")' not in body
    landing = (JS / "sdk_landing.js").read_text(encoding="utf-8")
    assert "createSonderProject(" in landing


def test_every_save_is_drained_and_sequence_protects_keepalive(results):
    assert results["all_saves"] == {"before": ["PUT", "PUT", "POST"], "exitWaited": True,
        "sequences": [1, 2, 3, 4], "keepalive": True, "unsaved": False}
    assert results["drain_timeout"] is False
    source = (ROOT / "web/js/tab_entry.js").read_text(encoding="utf-8")
    # Run cutoff Part 1.4: App Exit waits for its run items (whenSettled), no longer
    # for drainSaves; since Exit wait Phase 1 inside the editor's one Exit wait,
    # page-wide (an empty scope).
    assert "await host.drainSaves()" not in source
    assert 'exitWait: {\n            scope: { projectId: "", exclude: null, untilEnded: false },' \
        in source.replace("\r\n", "\n")
    widget = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    assert "getRunCutoff().whenSettled({ ...scope, onProgress })" in widget


def test_failure_details_survive_newer_snapshots_and_fetch_once(results):
    assert results["old_details"] == {"older": False, "seq": 9, "detail": "ValueError: detail"}
    assert results["details_after_ws"] == "ValueError: detail"
    assert results["failure_detail"] == {"reads": 1, "detail": "The run failed.\nValueError: private detail"}


def test_nothing_waits_for_a_free_place_and_the_jobs_button_never_goes(results):
    assert results["side_by_side"]["sending"] == {"disabled": True, "label": "Sending…", "jobs": "Jobs", "count": "×1"}
    assert results["side_by_side"]["disabled"] is False
    assert results["side_by_side"]["jobs"] == "Jobs · 40"
    assert results["side_by_side"]["paused"] == ["Jobs · Paused", True]
    assert results["side_by_side"]["none"] == ["Jobs", "", ""]
    assert results["trimmed"] == {"live": 1, "verb": "Running", "landed": [49]}
    assert results["canceled_saved"] is True
    assert results["canceled_notice"] == {"tier": "info", "message": "Canceled before it was sent."}


def test_a_generate_the_list_refused_lets_its_submission_go(results):
    assert results["let_go"] == {"seeds": 1, "list": 1, "closed": 1, "full": 1, "crash": 0}


def test_generate_sends_in_the_click_task_and_cancel_reaches_the_server(results):
    # Run cutoff Part 1.4: nothing is awaited before the POST.
    assert results["sync_send"] == {"sync": ["POST generate"], "body": 42, "code": "controls_not_saved",
                                    "saved": True, "inFlight": 0}
    assert results["sent_scene"] == [None, {"id": "s1", "name": "Intro"}]
    assert results["cancel_before_host"] == {"calls": ["POST generate", "POST cancel"], "values": 43}


