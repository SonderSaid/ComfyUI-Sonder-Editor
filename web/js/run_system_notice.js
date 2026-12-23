// "Notify Me When a Run Finishes": one notification from the browser when this page's
// runs are over, or when one of several fails, while nobody can see it here
// (plans/feature-break-c-2026-12.md, Phase 4). Off until the user turns it on.
//
// It reads `run_log.js` and words only the count. Several pages can follow the same
// run (the canvas and its mounted tab): a page out of view first asks the others, and
// one in view that lists the run keeps it silent. When none is, each hidden page
// sends the notification under the run's own tag, and the browser shows it once. The
// first page looked at clears them, also those another page sent.

import { getEditorSettings } from "./editor_settings.js";
import { runLog } from "./run_log.js";
import { runStatus } from "./run_status_view.js";

const CHANNEL = "sonder-editor:run-notices";
const ANSWER_WAIT_MS = 200;

/** The browser offers notifications here (localhost and https only). */
export const canNotify = () => window.isSecureContext !== false && typeof window.Notification === "function";
export const notifyAllowed = () => canNotify() && window.Notification.permission === "granted";

/** Asks the browser, from a click; whether it allows them. */
export async function askToNotify() {
    if (!canNotify()) return false;
    try { await window.Notification.requestPermission(); } catch (_) { /* read below */ }
    return notifyAllowed();
}

/**
 * @param {object} args
 * @param {Function} args.enabled  () => whether the user wants them and the browser allows them
 * @param {Function} args.inView   (last) => whether the user can see here how a run ended:
 *   `last` for the one that ends its batch, else one with others still to come
 * @param {Function} args.show     ({ title, body, tag })
 * @param {Function} args.hide     (tag) => takes back one this page showed
 * @param {object} [args.channel]  a BroadcastChannel to the other pages
 */
export function createRunSystemNotice({ log = runLog(), enabled, inView, show, hide = () => {}, channel = null, waitMs = ANSWER_WAIT_MS }) {
    let newest = log.state().results[0] || null;
    const newBatch = () => ({ ended: 0, failed: 0, untold: null, failureTold: false });
    let batch = newBatch();
    const shown = new Set();   // tags
    let asked = 0;
    const page = Math.random().toString(36).slice(2);
    const answers = new Map(); // question -> resolve

    const lists = (promptId) => {
        const { active, results } = log.state();
        return [...active, ...results].some((entry) => entry.promptId === promptId);
    };
    if (channel) channel.onmessage = ({ data }) => {
        if (data?.ask && data.run && inView(!!data.last) && lists(data.run)) channel.postMessage({ seen: data.ask });
        else if (data?.seen) answers.get(data.seen)?.(true);
        else if (Array.isArray(data?.clear)) data.clear.forEach(takeBack);
    };

    function takeBack(tag) {
        if (shown.delete(tag)) hide(tag);
    }

    function seenElsewhere(promptId, last) {
        if (!channel || !promptId) return Promise.resolve(false);
        const ask = `${page}:${++asked}`;
        return new Promise((resolve) => {
            answers.set(ask, resolve);
            setTimeout(resolve, waitMs, false);
            channel.postMessage({ ask, run: promptId, last });
        }).finally(() => answers.delete(ask));
    }

    /** Whether it was sent. */
    async function tell(result, title, body, last) {
        if (!enabled() || inView(last)) return false;
        if (await seenElsewhere(result.promptId, last) || inView(last)) return false;
        const tag = `sonder-run:${result.promptId || result.key}`;
        shown.add(tag);
        show({ title, body, tag });
        return true;
    }

    const stop = log.subscribe(({ active, results, more }) => {
        const result = results[0] || null;
        const ended = result && result !== newest ? result : null;
        newest = result;
        // The page let its runs go (another page took over): not their end.
        if (!result) { batch = newBatch(); return; }
        // A canceled run is the user's own doing.
        if (ended && !String(ended.kind).startsWith("cancelled")) {
            batch.ended += 1;
            if (ended.tier === "error") batch.failed += 1;
            batch.untold = ended;
        }
        // Between two jobs nothing is active, and the batch goes on.
        if (active.length || more) {
            // Only its first failure is told at once: a missing model fails them all.
            const own = batch;
            if (ended?.tier !== "error" || own.failureTold) return;
            own.failureTold = true;
            own.untold = null;
            tell(ended, ended.title, ended.lines[0] || "", false).then((sent) => { own.failureTold = sent; });
            return;
        }
        const { ended: count, failed, untold } = batch;
        batch = newBatch();
        if (!untold) return;
        // The pause is the news, not how many ended before it.
        if (count === 1 || untold.kind === "jobs_paused") tell(untold, untold.title, untold.lines[0] || "", true);
        else tell(untold, `${count} runs ended${failed ? `, ${failed} failed` : ""}`, `Last: ${[untold.title, untold.lines[0]].filter(Boolean).join("\n")}`, true);
    });

    return {
        /** The user looks at this page: what was sent is old news, from any page. */
        seen() {
            const clear = [...shown];
            if (!clear.length) return;
            clear.forEach(takeBack);
            channel?.postMessage({ clear });
        },
        destroy() {
            stop();
            if (channel) channel.onmessage = null;
            channel?.close?.();
        },
    };
}

/** Mounts this page's, once. */
export function installRunSystemNotice() {
    let poppedOut = false;
    const open = new Map();   // tag -> Notification
    runStatus().subscribe((placed) => { poppedOut = placed.poppedOut; });
    const notices = createRunSystemNotice({
        enabled: () => getEditorSettings().notifications.systemNotifications && notifyAllowed(),
        // The card's own window keeps how the last run ended, but only names an earlier failure.
        inView: (last) => document.visibilityState !== "hidden" || (last && poppedOut),
        channel: typeof BroadcastChannel === "function" ? new BroadcastChannel(CHANNEL) : null,
        show({ title, body, tag }) {
            try {
                const notice = new window.Notification(title, { body, tag });
                open.set(tag, notice);
                notice.onclick = () => { window.focus(); notice.close(); };
            } catch (error) {
                console.warn("[Sonder] The browser did not show the run notification", error);
            }
        },
        hide(tag) {
            open.get(tag)?.close();
            open.delete(tag);
        },
    });
    document.addEventListener("visibilitychange", () => {
        if (document.visibilityState !== "hidden") notices.seen();
    });
    return notices;
}
