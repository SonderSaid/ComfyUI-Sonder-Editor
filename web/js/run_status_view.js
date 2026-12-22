// Where run notifications show on this page: the run card, its chip, the top bar's
// pill or the toast stack (plans/feature-break-c-2026-12.md).
//
// DOM-free. The notification Core owns every item and its lifetime; this module
// is the only one that decides which presenter shows a run item, and it owns the
// page's view state: which item the card holds, whether the user hid or showed
// the card for a batch, which surface is up, and whether the way into the Runs list
// stays when nothing runs. Hiding is view state, never a
// dismiss, so the pill keeps its run. Presenters (`run_card.js`,
// `editor_toast_stack.js`, the pill in `editor_top_chrome.js`) subscribe here.

import { dismiss, subscribe } from "./editor_notifications.js";
import { runLog } from "./run_log.js";

export const RUN_STATUS_MODES = Object.freeze(["card", "pill", "off"]);

// Endings that must be seen in every mode, beside the error tier.
const ALWAYS_TOLD = new Set(["failed", "ended", "unconfirmed"]);

/** A run result that is a failure to the user: shown in every mode, at full size. */
export function isRunFailure(item) {
    return item?.tier !== "progress" && (item?.tier === "error" || ALWAYS_TOLD.has(item?.run?.kind));
}

// Batches whose hidden/shown choice is kept. Several can be unfinished at once: one
// for each workflow the user switches between.
const CHOICES_KEPT = 16;

const isLive = (item) => item?.tier === "progress";
const isDetached = (item) => item?.run?.kind === "detached";

/** Whether the card shows this batch: the user's choice for it, else the mode's default. */
export function batchShown(batch, { mode = "card", choices = null } = {}) {
    if (mode === "off") return false;
    return choices?.get(batch) ?? (mode === "card");
}

/** Whether the Runs list has anything to show. */
const listed = (log) => !!(log?.active.length || log?.elsewhere || log?.results.length);

/**
 * Places every notification. Only the item `cardId` names (the newest live run
 * this page has shown) may use the card or the chip, so an older sticky failure
 * never goes back into it.
 *
 * `drop` lists finished run items shown nowhere: the caller dismisses them, so a
 * sticky one never lingers unseen in the Core.
 *
 * `log` is the page's runs (`run_log.js`): `hasRuns` says there is a list to open,
 * `live` that a run can be shown or hidden, and `idle` is the newest result while
 * nothing else of the run holds the pill's or the chip's place.
 *
 * `poppedOut`: the card stands in its own window, where it takes every batch, and
 * the page itself has none to show or hide.
 */
export function routeRunItems(list, { mode = "card", surface = "canvas", cardId = null, choices = null, log = null, idleHidden = false, poppedOut = false } = {}) {
    const placed = { card: null, chip: null, pill: null, idle: null, live: false, hasRuns: false, toasts: [], drop: [] };
    let otherForeground = null;
    let liveRun = null;
    const own = list.find((item) => item.id === cardId && item.run) || null;
    // "Still running in another workflow" is over once a run of its batch has ended here.
    const overtaken = isDetached(own) && list.some((item) => item.run && !isLive(item) && !isDetached(item)
        && item.run.batch === own.run.batch && item.updatedAt > own.updatedAt);
    const ownShown = !!own && !overtaken && (poppedOut ? mode !== "off" : batchShown(own.run.batch, { mode, choices }));
    if (ownShown) placed.card = own;
    for (const item of list) {
        if (!item.run) {
            placed.toasts.push(item);
            // The most recently updated foreground task (export, import, repair).
            if (item.foreground && isLive(item)
                && (!otherForeground || item.updatedAt > otherForeground.updatedAt)) otherForeground = item;
            continue;
        }
        if (isLive(item)) {
            if (item !== own) continue;
            if (mode !== "off") liveRun = item;
            if (!ownShown && mode === "card" && surface === "canvas") placed.chip = item;
            continue;
        }
        if (item === placed.card) continue;
        // "Still running in another workflow" is said once, by the card, or not at all.
        if (isDetached(item)) { placed.drop.push(item); continue; }
        if (mode !== "off" || isRunFailure(item)) placed.toasts.push(item);
        else placed.drop.push(item);
    }
    placed.pill = liveRun || otherForeground;
    placed.live = !!liveRun && !poppedOut;
    placed.hasRuns = mode !== "off" && listed(log);
    const free = surface === "editor" ? mode !== "off" && !placed.pill
        : mode === "card" && (!placed.card || poppedOut) && !placed.chip && !idleHidden;
    if (free) placed.idle = log?.results[0] || null;
    return placed;
}

/** The page's router. One per page (`runStatus`); tests build their own. */
export function createRunStatusView({ subscribeCore = subscribe, dismissCore = dismiss, log = runLog() } = {}) {
    const listeners = new Set();
    let list = [];
    let mode = "card";
    let surface = "canvas";
    let surfaceFixed = false;
    let cardId = null;
    const choices = new Map(); // batch -> shown, the user's ✕ and pill clicks
    let clearance = null;     // the room toasts have around the card or chip (`stackRoom`)
    let placed = null;
    let lastResult;
    let idleHidden = false;   // ✕ on the canvas chip, until the next run
    let poppedOut = false;    // the card is in its own window (`run_popout.js`)
    let stopCore = null;
    let stopLog = null;
    let publishing = false;
    let again = false;

    function route() {
        placed = {
            ...routeRunItems(list, { mode, surface, cardId, choices, log: log.state(), idleHidden, poppedOut }),
            mode, surface, clearance, poppedOut,
        };
    }

    // Every presenter gets the same result before anything unseen is dismissed. A
    // change made while publishing is published once this round is done, so no
    // presenter is left on an older one.
    function publish() {
        if (publishing) { again = true; return; }
        publishing = true;
        try {
            do {
                again = false;
                route();
                const result = placed;
                for (const fn of [...listeners]) {
                    try { fn(result); } catch (error) { console.error("[Sonder] run status listener failed", error); }
                }
                for (const item of result.drop) dismissCore(item.id);
            } while (again);
        } finally {
            publishing = false;
        }
    }

    function onCore(next) {
        list = next;
        const before = cardId;
        for (const item of next) if (item.run?.role === "live" && isLive(item)) cardId = item.id;
        // Not on every update: beside a popped-out card the chip stands during a run too.
        if (cardId !== before) idleHidden = false;
        publish();
    }

    // The log changes with every update of a run; only its newest result, and
    // whether it holds anything, are placed here.
    function onLog(state) {
        const hasRuns = mode !== "off" && listed(state);
        if (hasRuns === placed?.hasRuns && state.results[0] === lastResult) return;
        lastResult = state.results[0];
        publish();
    }

    /** The live run the card can hold now, or null. */
    const current = () => list.find((item) => item.id === cardId && isLive(item)) || null;

    function setShown(shown) {
        const item = current();
        if (!item) return;
        choices.delete(item.run.batch);
        choices.set(item.run.batch, shown);
        if (choices.size > CHOICES_KEPT) choices.delete(choices.keys().next().value);
        publish();
    }

    return {
        subscribe(fn) {
            listeners.add(fn);
            if (!stopCore) {
                // The Core answers at once with the current list, which publishes.
                stopCore = subscribeCore(onCore);
                stopLog = log.subscribe(onLog);
            } else {
                try { fn(placed); } catch (error) { console.error("[Sonder] run status listener failed", error); }
            }
            return () => {
                listeners.delete(fn);
                if (listeners.size || !stopCore) return;
                stopCore();
                stopCore = null;
                stopLog();
            };
        },
        /** ✕ on the card: out of sight for this batch. A finished result is dismissed. */
        hideCard() {
            if (current()) { setShown(false); return; }
            if (placed?.card) dismissCore(placed.card.id);
        },
        showCard() { setShown(true); },
        /** ✕ on the canvas chip while nothing runs: gone until the next run. */
        hideIdle() { idleHidden = true; publish(); },
        toggleCard() {
            const item = current();
            if (item) setShown(!batchShown(item.run.batch, { mode, choices }));
        },
        /** The card left for its own window, or came back. */
        setPoppedOut(next) {
            if (poppedOut === !!next) return;
            poppedOut = !!next;
            publish();
        },
        setMode(next) {
            const value = RUN_STATUS_MODES.includes(next) ? next : "card";
            if (value === mode) return;
            mode = value;
            // The setting is the newer choice, for the runs going on too.
            choices.clear();
            publish();
        },
        /** "canvas" or "editor". A mounted tab and the Sonder App are always "editor" (`fixed`). */
        setSurface(next, { fixed = false } = {}) {
            if (surfaceFixed && !fixed) return;
            surfaceFixed = surfaceFixed || fixed;
            const value = next === "editor" ? "editor" : "canvas";
            if (value === surface) return;
            surface = value;
            publish();
        },
        /** The room around the card or chip, from its presenter; the toast stack chooses its side. */
        setClearance(room) {
            const next = room || null;
            if (JSON.stringify(next) === JSON.stringify(clearance)) return;
            clearance = next;
            publish();
        },
    };
}

let page = null;

/** This page's router, made on first use. */
export function runStatus() {
    return page || (page = createRunStatusView());
}
