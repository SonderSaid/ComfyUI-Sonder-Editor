// This page's runs for the Runs list (plans/feature-break-c-2026-12.md, Phase 3).
//
// DOM-free and in memory: a reload clears it. The run driver
// (`run_feedback_notice.js`) is the only writer and words every entry; the router
// reads the newest result, and `run_list_popover.js` shows the whole.
//
// A run is { key, promptId, title, progress, startedAt, lines }, a result
// { key, promptId, kind, tier, title, endedAt, lines }.
//
// The Sonder App's jobs run one at a time, and between two of them nothing is active.
// `waiting` counts the page's jobs that still wait (behind the followed row, when that
// stands for the next one); `more` says that one of them comes next, so the batch is
// not over. Both change in the same step as a result.

export const RESULTS_KEPT = 10;

export function createRunLog() {
    const listeners = new Set();
    // `active`: the followed run, then those after it. `elsewhere`: how many went on
    // in a workflow this page no longer follows. `results`: newest first.
    let state = { active: [], elsewhere: 0, results: [], waiting: 0, more: false };

    function set(next) {
        state = next;
        for (const fn of [...listeners]) {
            try { fn(state); } catch (error) { console.error("[Sonder] run log listener failed", error); }
        }
    }
    const without = (list, key) => list.filter((entry) => entry.key !== key);

    return {
        state: () => state,
        /** The unfinished runs, as they are now. */
        publish(active, elsewhere = 0, { waiting = 0, more = false } = {}) {
            if (!active.length && !state.active.length && elsewhere === state.elsewhere
                && waiting === state.waiting && more === state.more) return;
            set({ ...state, active, elsewhere, waiting, more });
        },
        /** A run ended with something to look up. */
        ended(result, { waiting = 0, more = false } = {}) {
            set({
                ...state, waiting, more,
                active: without(state.active, result.key),
                results: [result, ...without(state.results, result.key)].slice(0, RESULTS_KEPT),
            });
        },
        /** The page let its runs go: `cleared` tells that from having had none yet. */
        clear() { set({ active: [], elsewhere: 0, results: [], waiting: 0, more: false, cleared: (state.cleared || 0) + 1 }); },
        /** `fn(state)` on every change; read the current one with `state()`. */
        subscribe(fn) {
            listeners.add(fn);
            return () => { listeners.delete(fn); };
        },
    };
}

let page = null;

/** This page's log, made on first use. */
export function runLog() {
    return page || (page = createRunLog());
}
