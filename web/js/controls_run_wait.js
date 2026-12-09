// A Run waits for the Controls changes made before it (Run Marks the Cutoff,
// Part 1.3; plans/run-cutoff-phase1-part3-2026-12.md).
//
// The Controls panel writes widget values into the canvas graph asynchronously
// (`host.applyChanges`, tens to hundreds of ms), and ComfyUI's Run serializes the
// graph at once. On the canvas page `app.queuePrompt` is wrapped: each call first
// commits what the user typed in a Controls field (without moving focus), then,
// if a Controls save or canvas write is still in flight, waits for it with no
// time limit and calls ComfyUI's original unchanged. ComfyUI then runs its whole
// queue (promptQueueing, beforeQueued seed steps, control before/after generate,
// promoted seeds, batch count, serialization) on a graph that already holds the
// change. Sonder never steps a widget control: seeds belong to ComfyUI.
//
// With nothing in flight and no earlier call still waiting, the original is
// called in the same task, exactly as without this module (also while an earlier
// call's original is still processing: ComfyUI then queues it, as natively).
// Calls that waited are released one original at a time, in click order: each
// after the previous waiting call's original settled.
//
// This module only delays the call: it never touches the arguments, widgets,
// seed control, the job store or the serialized `output`.
//
// Retire when ComfyUI offers an awaitable hook before its queue starts (an
// extension could then wait there instead of wrapping `app.queuePrompt`).
//
// DOM-free: the notice goes through editor_notifications.js.

import { notifyProgress, notifyWarning } from "./editor_notifications.js";

export const NOTICE_DELAY_MS = 500;
export const NOTICE_SOURCE = "controls-run-wait";
export const WAITING_MESSAGE = "Waiting for a Controls change to apply";
export const REFUSED_MESSAGE = "A Controls change was not applied, so the run did not start.";
export const WORKFLOW_CHANGED_MESSAGE = "The workflow changed while the run waited, so it did not start.";

// Run-value saves from Controls panels (a promise resolving true when saved, false
// when refused, not confirmed or a Mode that could not be applied).
const runSaves = new Set();
// Canvas Controls host writes in flight. Waited for; their outcome is never a verdict.
const hostWrites = new Set();
// Saves and writes a cancelled wait let go of: they no longer hold runs.
const releasedItems = new WeakSet();
// The graphToPrompt the previous released call saw, when its original replaced it
// (a one-shot hook it used up): the next call that saw the same hook does not put
// it back. Read and cleared by that next release.
let usedUpHook = null;
// Mounted panels: `{commitForRun}`.
const panels = new Set();
// Canvas Controls relays (Run cutoff Phase 1b.2): `{whenIdle}`. A mounted tab's
// Controls change reaches the graph through its canvas relay's cycle.
const relays = new Set();

let generation = 0;
let installed = null;
// The calls that did not take the fast path and have not finished, in click
// order: `{call, link}`, `link` settling when the call's original settled (or it
// did not start). A cancelled call leaves at once. Only calls not yet decided
// (still waiting) keep a later call off the fast path.
const chain = [];
// The calls still waiting (not yet released), with their notice and Cancel.
let wait = null;
let nextWait = 0;

const settleQuietly = promise => Promise.resolve(promise).then(value => value, () => undefined);

function hold(set, work) {
    if (!work || typeof work.then !== "function") return work;
    set.add(work);
    const drop = () => set.delete(work);
    work.then(drop, drop);
    return work;
}

/** A Controls panel's run-value save: held by every Run started while it is in flight. */
export function noteRunSave(work) {
    return hold(runSaves, work);
}

/** A canvas Controls host write in flight. */
export function noteHostWrite(work) {
    return hold(hostWrites, work);
}

/** A mounted Controls panel; returns its unregister. */
export function registerControlsPanel(panel) {
    if (!panel || typeof panel.commitForRun !== "function") return () => {};
    panels.add(panel);
    return () => panels.delete(panel);
}

/** A canvas Controls relay; returns its unregister. */
export function registerControlsRelay(relay) {
    if (!relay || typeof relay.whenIdle !== "function") return () => {};
    relays.add(relay);
    return () => relays.delete(relay);
}

/** A graph was configured (a load, a workflow tab switch): runs waiting across it do not start. */
export function noteGraphConfigured() {
    generation++;
}

// A call still waiting (not yet released, refused or cancelled).
const anyWaiting = () => chain.some(record => !record.call.decided);
// The wait's notice is about Controls changes: shown only while a call's own items are unsettled.
const itemsPending = current => [...current.calls].some(call => !call.itemsSettled);

const intentOf = args => (Array.isArray(args?.[2]) ? null : args?.[2]?.intent || null);

// Commits what the user typed in every panel. False when a commit threw: the run
// is refused (fail closed, as the project seal does).
function commitPanels() {
    return commitPanelsForRun();
}

/**
 * `host.applyChanges` options carrying a Controls write's run item (Part 1.4): the
 * options unchanged when there is none (the canvas and mounted hosts open none).
 */
export function withRunItem(options, item) {
    return item ? { ...(options || {}), cutoffItem: item } : options;
}

/**
 * The same commit for the Sonder App's Generate (Run cutoff Part 1.4), which waits
 * on the server instead of here: each panel's focused field and waiting seed step
 * commit, and each opens its run item synchronously (`runWrite`). False when one threw.
 */
export function commitPanelsForRun() {
    let ok = true;
    for (const panel of [...panels]) {
        try {
            panel.commitForRun();
        } catch (error) {
            ok = false;
            console.warn("[Sonder] a Controls commit for the run failed", error);
        }
    }
    return ok;
}

function collect() {
    const writes = [...hostWrites].filter(work => !releasedItems.has(work));
    // A relay cycle in flight, or owed because a tab's change was announced: the
    // tab's Controls change made before the Run lands on the graph first (1b.2).
    for (const relay of [...relays]) {
        let idle = null;
        try {
            idle = relay.whenIdle();
        } catch (_error) {
            idle = null;
        }
        if (idle && typeof idle.then === "function") writes.push(idle);
    }
    return {
        saves: [...runSaves].filter(work => !releasedItems.has(work)),
        writes,
    };
}

function identity() {
    let workflow = null;
    try {
        workflow = installed?.getWorkflow?.() ?? null;
    } catch (_error) {
        workflow = null;
    }
    return { workflow, generation, graphToPrompt: installed?.app?.graphToPrompt };
}

// ── The wait: calls not yet released, their notice and their Cancel ─────────

function openWait() {
    const id = ++nextWait;
    const current = { id, calls: new Set(), items: new Set(), notice: null, timer: null, warned: new Set(), ended: false };
    const notify = installed?.notify || { progress: notifyProgress, warning: notifyWarning };
    current.notify = notify;
    current.show = () => {
        if (current.ended || current.notice?.alive?.() || !itemsPending(current)) return;
        current.notice = notify.progress({
            verb: null,
            message: WAITING_MESSAGE,
            source: NOTICE_SOURCE,
            foreground: false,
            // The Cancel belongs to this wait only: a stale button never cancels a later one.
            actions: [{ label: "Cancel Run", variant: "warning", dismiss: true, fn: () => cancelWait(id) }],
        });
    };
    current.timer = setTimeout(() => {
        current.timer = null;
        current.shown = true;
        current.show();
    }, NOTICE_DELAY_MS);
    return current;
}

function joinWait(call) {
    if (!wait) wait = openWait();
    wait.calls.add(call);
    for (const item of [...call.saves, ...call.writes]) wait.items.add(item);
    call.wait = wait;
    // Dismissed with ✕ while waiting: the next call during the same wait shows it again.
    if (wait.shown) wait.show();
}

// A call's own items settled: the rest of its wait is its turn behind an earlier
// call's original (ComfyUI's processing), not a Controls change.
function itemsDone(call) {
    call.itemsSettled = true;
    const current = call.wait;
    if (!current || current.ended || itemsPending(current) || !current.notice) return;
    try { current.notice.dismiss?.(); } catch (_error) { /* gone already */ }
    current.notice = null;
}

function leaveWait(call) {
    const current = call.wait;
    if (!current) return;
    current.calls.delete(call);
    if (current.calls.size) return;
    endWait(current);
}

function endWait(current) {
    if (current.ended) return;
    current.ended = true;
    clearTimeout(current.timer);
    current.timer = null;
    if (current.notice) {
        // Dismissed, not resolved: its Cancel goes with it.
        try { current.notice.dismiss?.(); } catch (_error) { /* gone already */ }
        current.notice = null;
    }
    if (wait === current) wait = null;
}

function warnOnce(current, code, message) {
    if (!current || current.warned.has(code)) return;
    current.warned.add(code);
    current.notify.warning(message, { source: NOTICE_SOURCE, transient: true });
}

/**
 * Cancel Run: every call still waiting in wait `id` resolves false, and what it
 * waited for stops holding runs: the items it collected, and every canvas host
 * write in flight (a collected panel save reaches the host a microtask later, so
 * its write may have started after the Run collected). A panel save started after
 * the click is kept: the next Run waits for it, and a host write it makes is
 * covered by that save.
 */
export function cancelWait(id) {
    const current = wait;
    if (!current || current.id !== id || current.ended) return false;
    for (const item of [...current.items, ...hostWrites]) releasedItems.add(item);
    for (const call of [...current.calls]) call.cancel();
    endWait(current);
    return true;
}

// ── One call ────────────────────────────────────────────────────────────────

// Resolves to `ok`, `refused`, `cancelled` or `workflow_changed` once every
// collected item settled and the previous chained call finished. `release` runs
// at that point (only for `ok`) and its result is what the chain waits on.
function chainCall(call, release) {
    joinWait(call);
    const previous = chain.length ? chain[chain.length - 1].link : Promise.resolve();
    const record = { call, link: null };
    const unchain = () => {
        const index = chain.indexOf(record);
        if (index >= 0) chain.splice(index, 1);
    };
    let cancel;
    const cancelled = new Promise(resolve => { cancel = resolve; });
    let outcomeResolve;
    const outcome = new Promise(resolve => { outcomeResolve = resolve; });
    call.cancel = () => {
        if (call.decided) return;
        call.decided = true;
        // Every waiting call is cancelled together, so no call left in the
        // chain waits on this one: a Run pressed now takes the fast path.
        unchain();
        outcomeResolve({ code: "cancelled" });
        cancel();
    };
    const done = (async () => {
        const settled = Promise.all([
            Promise.all(call.saves.map(work => settleQuietly(work))),
            Promise.all(call.writes.map(work => settleQuietly(work))),
        ]);
        const results = await Promise.race([settled.then(([saves]) => saves), cancelled.then(() => null)]);
        if (call.decided) return; // cancelled
        itemsDone(call);
        // Click order: never before the previous call's original settled.
        await settleQuietly(previous);
        if (call.decided) return; // cancelled while waiting its turn
        call.decided = true;
        leaveWait(call);
        if (results.some(result => result === false)) {
            if (!call.quiet) warnOnce(call.wait, "refused", REFUSED_MESSAGE);
            outcomeResolve({ code: "refused" });
            return;
        }
        const now = identity();
        if (call.identity.workflow !== now.workflow || call.identity.generation !== now.generation) {
            if (!call.quiet) warnOnce(call.wait, "workflow_changed", WORKFLOW_CHANGED_MESSAGE);
            outcomeResolve({ code: "workflow_changed" });
            return;
        }
        let result;
        try {
            result = release ? release() : undefined;
        } catch (error) {
            outcomeResolve({ code: "ok", error, threw: true });
            return;
        }
        outcomeResolve({ code: "ok", result });
        await settleQuietly(result);
    })();
    record.link = done.finally(() => {
        leaveWait(call);
        unchain();
    });
    chain.push(record);
    return outcome;
}

function newCall(args, commit) {
    const call = { args, identity: identity(), decided: false, itemsSettled: false, wait: null, saves: [], writes: [] };
    const committed = commit ? commitPanels() : true;
    Object.assign(call, collect());
    return { call, committed };
}

/**
 * The same commit, collect and wait as a wrapped Run, without calling anything.
 * Resolves to `ok`, `refused`, `cancelled` or `workflow_changed`. It warns of
 * nothing: its caller words the refusal (a View pane says it in the pane).
 */
export function waitForControls({ commit = true } = {}) {
    const { call, committed } = newCall(null, commit);
    if (!committed) return Promise.resolve("refused");
    if (!call.saves.length && !call.writes.length && !anyWaiting()) return Promise.resolve("ok");
    call.quiet = true;
    return chainCall(call, null).then(outcome => outcome.code);
}

/**
 * Wraps `app.queuePrompt` once. `onRefused(args, code)` is told of each call that
 * did not start (`controls_unsaved`, `controls_cancelled`, `run_workflow_changed`).
 */
export function installControlsRunWait({ app, onRefused = () => {}, getWorkflow = () => null, notify = null } = {}) {
    if (!app || typeof app.queuePrompt !== "function" || app.__sonderControlsRunWait) return false;
    const original = app.queuePrompt;
    installed = { app, onRefused, getWorkflow, notify, original };
    const refuse = (args, code) => {
        try { onRefused(args, code); } catch (error) { console.warn("[Sonder] run refusal handler failed", error); }
        return false;
    };
    app.queuePrompt = function sonderControlsRunWait(...args) {
        const self = this;
        const auto = intentOf(args)?.trigger_source === "auto_queue";
        // Auto-queue never commits a field the user is typing in; it still waits.
        const { call, committed } = newCall(args, !auto);
        if (!committed) {
            warnOnce({ warned: new Set(), notify: installed.notify || { warning: notifyWarning } }, "refused", REFUSED_MESSAGE);
            return Promise.resolve(refuse(args, "controls_unsaved"));
        }
        // Fast path: nothing in flight and nobody waiting. Same task, same result.
        if (!call.saves.length && !call.writes.length && !anyWaiting()) return original.apply(self, args);
        return chainCall(call, () => {
            // easy-use's "restart from here" installs a one-shot graphToPrompt
            // before its call; a canvas write's own snapshot during the wait may
            // have used it up. Put back what the call saw, unless the call
            // released before this one saw the same hook and used it up: then it
            // was that call's, and this one serializes what is in place now.
            const seen = call.identity.graphToPrompt;
            const usedUp = seen === usedUpHook;
            usedUpHook = null;
            if (typeof seen === "function" && !usedUp && app.graphToPrompt !== seen) app.graphToPrompt = seen;
            const result = original.apply(self, args);
            const noteUsedUp = () => { usedUpHook = app.graphToPrompt !== seen ? seen : null; };
            Promise.resolve(result).then(noteUsedUp, noteUsedUp);
            return result;
        }).then((outcome) => {
            if (outcome.code === "refused") return refuse(args, "controls_unsaved");
            if (outcome.code === "cancelled") return refuse(args, "controls_cancelled");
            if (outcome.code === "workflow_changed") return refuse(args, "run_workflow_changed");
            if (outcome.threw) throw outcome.error;
            return outcome.result;
        });
    };
    app.__sonderControlsRunWait = true;
    return true;
}

export function resetControlsRunWaitForTests() {
    runSaves.clear();
    hostWrites.clear();
    panels.clear();
    relays.clear();
    if (wait) endWait(wait);
    wait = null;
    chain.length = 0;
    generation = 0;
    usedUpHook = null;
    installed = null;
}

/** Diagnostics and tests: what a Run would wait for now. */
export function controlsRunWaitState() {
    const { saves, writes } = collect();
    return { saves: saves.length, writes: writes.length, chained: chain.length, waiting: wait ? wait.calls.size : 0, generation };
}
