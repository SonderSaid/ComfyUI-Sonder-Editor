// One Exit wait for every editor surface (Exit wait and opening window, Phase 1).
//
// `EditorWidget._requestExitFullscreen` runs it on the canvas fullscreen editor, the
// mounted tab and the Sonder App alike, so the editor stays open while its edits save
// and says so: from half a second on, one progress notice with **Leave anyway**. A
// host adds to it (the App's Generate phase, what Leave anyway means on its page),
// never with a second notice. DOM-free: the notifier and the watches are injected.
//
// The wait is a loop of one drain pass, then a watch of the page's run-cutoff items
// (`whenSettled`, scoped by the host). A watch is opened before the first pass, so the
// notice can count an edit the pass is stuck on, and again after a pass whenever the
// last one had finished, so an item the pass itself created (an item editor, a focused
// panel, the prompt bar) is watched too. It ends when a pass leaves nothing and a fresh
// watch finds nothing. Then the host's `afterEdits` (the App waits for a Generate
// still unanswered), then `finalDrain` (an item editor opened during `afterEdits`).
// Every await races Leave anyway.

export const EXIT_WAIT_NOTICE_DELAY_MS = 500;
// The notice is re-read this often, so a busy text (a prompt save, a staged job) that
// starts or ends while it is up is shown without waiting for an item to change.
const REPAINT_MS = 250;
export const EXIT_WAIT_SOURCE = "editor-exit-wait";

/** "Saving 1 edit before closing…", "Saving 3 edits before closing…". */
export function exitWaitCountText(count) {
    const n = Math.max(0, Math.floor(Number(count) || 0));
    if (!n) return "Saving edits before closing…";
    return `Saving ${n} ${n === 1 ? "edit" : "edits"} before closing…`;
}

/**
 * `openWatch({onProgress})` returns a `whenSettled` watch; `drain()` runs one pass and
 * resolves true when work is left for another; `busyText()` names a specific wait (or
 * ""); `afterEdits({setText})` and `finalDrain()` are optional; `notify` is
 * `notifyProgress`; `onControl({reshow})` receives a handle the host calls when Exit is
 * pressed again (a notice the author closed comes back only then). Resolves
 * `{leftAnyway, unconfirmed: [{id, label}], told}`: on Leave anyway `unconfirmed` is
 * every item in scope still unsettled then.
 */
export async function runExitWait({
    openWatch,
    drain,
    busyText = () => "",
    afterEdits = null,
    finalDrain = null,
    notify,
    delayMs = EXIT_WAIT_NOTICE_DELAY_MS,
    repaintMs = REPAINT_MS,
    log = (...args) => console.warn("[Sonder]", ...args),
    onControl = null,
} = {}) {
    let leftAnyway = false;
    let leaveNow = () => {};
    const leave = new Promise((resolve) => { leaveNow = resolve; });
    const LEFT = Symbol("left");
    const race = (step) => Promise.race([Promise.resolve().then(step), leave.then(() => LEFT)]);

    let count = 0;
    let phaseText = "";
    let shown = false;
    let notice = null;
    let noticeText = "";
    // The author closed the notice: it stays closed until Exit is pressed again.
    let closedByAuthor = false;
    let finished = false;
    const text = () => {
        if (phaseText) return phaseText;
        let busy = "";
        try { busy = busyText() || ""; } catch (error) { log("Exit wait text failed:", error); }
        return busy || exitWaitCountText(count);
    };
    const paint = () => {
        if (!shown || leftAnyway || closedByAuthor || finished) return;
        const next = text();
        if (notice) {
            // A handle that cannot say is taken as still shown: never a second notice.
            const alive = typeof notice.alive === "function" ? notice.alive() : true;
            if (alive) {
                if (next !== noticeText) notice.update?.({ message: next });
                noticeText = next;
                return;
            }
            closedByAuthor = true;
            notice = null;
            return;
        }
        noticeText = next;
        notice = notify({ verb: null, message: next, progress: null, source: EXIT_WAIT_SOURCE, foreground: false,
            actions: [{ label: "Leave anyway", variant: "warning", dismiss: true, fn: () => {
                leftAnyway = true;
                leaveNow();
            } }] }) || null;
        // A notifier that draws nothing is not asked again on every repaint.
        if (!notice) closedByAuthor = true;
    };
    try {
        onControl?.({ reshow: () => { closedByAuthor = false; shown = true; paint(); } });
    } catch (error) {
        log("Exit wait control failed:", error);
    }

    const watches = [];
    const told = [];
    // A watch that cannot be opened counts nothing and never holds Exit.
    const DONE = { promise: Promise.resolve([]), isDone: () => true, pendingEntries: () => [], abandon: () => [] };
    const open = () => {
        let inner = DONE;
        try {
            inner = openWatch({ onProgress: (left) => { count = left; paint(); } }) || DONE;
        } catch (error) {
            log("Exit wait could not watch the edits:", error);
        }
        const watch = { inner, collected: false };
        watches.push(watch);
        return watch;
    };
    // A finished watch's result (the failures it told) is taken once.
    const collect = async (watch) => {
        if (watch.collected) return;
        watch.collected = true;
        const list = await watch.inner.promise;
        if (Array.isArray(list)) told.push(...list);
    };
    const pass = async (step) => {
        try {
            return await step();
        } catch (error) {
            // A failed pass never keeps the editor open: its own notices said it.
            log("Exit drain failed:", error);
            return false;
        }
    };

    const showTimer = setTimeout(() => { shown = true; paint(); }, delayMs);
    const repaintTimer = setInterval(paint, repaintMs);
    try {
        let watch = open();
        for (;;) {
            const more = await race(() => pass(drain));
            if (leftAnyway) break;
            if (watch.inner.isDone()) {
                await collect(watch);
                watch = open();
            }
            const settled = await race(() => watch.inner.promise);
            if (leftAnyway || settled === LEFT) break;
            await collect(watch);
            if (more) continue;
            const last = open();
            if (last.inner.isDone()) {
                await collect(last);
                break;
            }
            watch = last;
        }
        if (!leftAnyway && afterEdits) {
            await race(() => pass(() => afterEdits({ setText: (value) => { phaseText = String(value || ""); paint(); } })));
        }
        if (!leftAnyway && finalDrain) await race(() => pass(finalDrain));
    } finally {
        finished = true;
        clearTimeout(showTimer);
        clearInterval(repaintTimer);
        shown = false;
        notice?.dismiss?.();
    }
    const unconfirmed = [];
    if (leftAnyway) {
        const seen = new Set();
        // Every item in scope still unsettled now, also when Leave anyway came during
        // a drain pass after the last watch had finished.
        open();
        for (const watch of watches) {
            if (watch.collected) continue;
            for (const entry of watch.inner.pendingEntries?.() || []) {
                if (seen.has(entry.id)) continue;
                seen.add(entry.id);
                unconfirmed.push(entry);
            }
            watch.collected = true;
            const list = watch.inner.abandon();
            if (Array.isArray(list)) told.push(...list);
        }
    }
    return { leftAnyway, unconfirmed, told };
}
