// The mounted tab's identity across a reload, what a page does when another tab
// takes its session over, and what it reads when a run ends. DOM-free: callers pass
// storage, timers and the page's own work.

import { randomToken } from "./session_ids.js";

const SECRET_KEY = "sonder.mountedTabSecret";
const RUN_READ_DELAY_MS = 250;
const DISPLACED_DRAIN_TIMEOUT_MS = 10000;

export function storedMountedSecret(storage) {
    try {
        return storage?.getItem(SECRET_KEY) || "";
    } catch (_err) {
        return "";
    }
}

/**
 * This tab's reclaim secret, minted before its first claim so a reload during that
 * claim still holds it. Tab identity, not network auth: a duplicated tab copies it,
 * and blocked storage answers "" (the tab then claims by handoff alone).
 */
export function mountedSecret(storage) {
    const stored = storedMountedSecret(storage);
    if (stored) return stored;
    try {
        const secret = randomToken(32);
        storage.setItem(SECRET_KEY, secret);
        return secret;
    } catch (_err) {
        return "";
    }
}

/** Why this tab can't open the editor, from the owner every refusal carries. */
export function mountedRefusalText(owner) {
    if (owner?.host_mode === "tab") return "This editor is open in another tab.";
    if (owner) return "This editor is open in fullscreen on the ComfyUI page. Choose ✕ Exit or Mount in Tab there.";
    return "This tab's link has expired. In ComfyUI, open the Editor, then choose Mount in Tab.";
}

/**
 * What a `session_changed` owner means to a mounted tab: "own" (still this tab),
 * "displaced" (another tab took over), or "released". Only another *tab* displaces:
 * after a Force Release the owner is nobody, or the canvas's fullscreen editor.
 */
export function ownerChangeAction(owner, sessionTag) {
    if (sessionTag && owner?.session_tag === sessionTag) return "own";
    return owner?.host_mode === "tab" ? "displaced" : "released";
}

/**
 * The same question for a heartbeat answer; the server says ok only to the owner.
 * "rehomed": this tab's owner moved to a reopened canvas's key (Phase 1b.1), so the
 * tab follows it rather than stopping. "retry": anything else, the tab carries on.
 */
export function heartbeatAction(result) {
    if (result?.ok) return "own";
    const code = result?.code;
    if (code === "rehomed" && result?.host_id) return "rehomed";
    if (code === "locked") return result?.owner?.host_mode === "tab" ? "displaced" : "released";
    if (code === "no_owner" || code === "invalid_host") return "released";
    // No answer the server gives an owner (a 5xx, a proxy's error page, a rehomed
    // answer without its key): the tab keeps going and asks again. Releasing is
    // final now (Phase 1b.1), so only the server's own word ends a tab.
    return "retry";
}

/**
 * Why a released tab stopped, from the server's `reason` (in `session_changed` and
 * a heartbeat's `no_owner` answer) or the owner that holds the editor now.
 */
export function releaseReason(reason, owner = null) {
    if (owner?.host_mode && owner.host_mode !== "tab") return "fullscreen";
    return String(reason || "");
}

export const RUN_NOT_STARTED_LINE = "The Run you pressed here was not started.";

/**
 * What a released tab says, by reason (Phase 1b.1, bug A). `runNotStarted`: a Run
 * pressed here was refused because the tab lost the editor (`owner_changed`), so
 * the canvas never ran it (validation fixes Phase 2.3, 565). It leads the detail.
 */
export function releasedPageText(reason, { runNotStarted = false, unconfirmed = [] } = {}) {
    const copy = releasedPageCopy(reason, unconfirmed);
    return runNotStarted ? { ...copy, more: `${RUN_NOT_STARTED_LINE} ${copy.more}` } : copy;
}

/** `unconfirmed`: worded lines ("Scene duration could not be confirmed"), for
 *  `"left_anyway"`: Exit's Leave anyway on a mounted tab (Exit wait Phase 1). */
function releasedPageCopy(reason, unconfirmed = []) {
    switch (reason) {
    case "left_anyway": {
        const lines = (Array.isArray(unconfirmed) ? unconfirmed : []).map((line) => String(line || "").trim())
            .filter(Boolean).map((line) => (/[.!?]$/.test(line) ? line : `${line}.`));
        return { text: "The editor closed with edits still saving.",
            more: `${lines.length ? `${lines.join(" ")} ` : ""}This tab no longer edits. You can close it.` };
    }
    case "fullscreen":
        return { text: "The editor was opened on the canvas.", more: "This tab no longer edits. You can close it." };
    case "force_release":
        return { text: "The editor was taken back on the canvas.", more: "This tab no longer edits. You can close it." };
    case "orphan_expired":
        return { text: "This tab was away too long.", more: "Open the editor again from the canvas." };
    default:
        return { text: "The editor session ended.", more: "Open the editor again from the canvas." };
    }
}

/**
 * What a page with no canvas of its own reads when a run ends, after its jobs have
 * settled. Run saves are node saves, which carry no request id, so the project
 * update gate converges on every one (`project_update_gate.js`); this read also
 * covers events lost while the socket was down. Expiry: drop the take-save keys
 * (`scenes`, `assets`) once a live run shows the gate converging on every take
 * save on the tab and App pages (write pipeline Phase 2's after-run); `queue`
 * stays for reconnects.
 */
export function runFinishedRefreshKeys(event) {
    return event?.take_saved || event?.leased_job_ids?.length ? ["queue", "scenes", "assets"] : ["queue"];
}

/**
 * The reads a run's end and a socket reopen trigger: one per burst, whatever each
 * one asked for. A reopen reads because project events sent while the socket was
 * down are gone; the first open has missed nothing. Neither is an edit, so these are
 * not gated by a change certificate (`architecture.md`, ungated reads).
 */
export function createRunReadDriver({
    refresh,
    delayMs = RUN_READ_DELAY_MS,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = id => clearTimeout(id),
}) {
    const keys = new Set();
    let timer = null, openedOnce = false, stopped = false;
    const schedule = (wanted) => {
        if (stopped) return;
        for (const key of wanted) keys.add(key);
        if (timer != null) return;
        timer = setTimer(() => {
            timer = null;
            const reading = [...keys];
            keys.clear();
            refresh(reading);
        }, delayMs);
    };
    return {
        runFinished: event => schedule(runFinishedRefreshKeys(event)),
        connection(state) {
            if (state !== "open") return;
            if (openedOnce) schedule(["queue"]);
            openedOnce = true;
        },
        stop() {
            stopped = true;
            if (timer != null) clearTimer(timer);
            timer = null;
        },
    };
}

/**
 * Another tab holds this session now, or the canvas took the editor back, so this
 * page stops being an editor. Project writes aren't tied to a session and a blocker
 * doesn't stop the keyboard, so a live editor behind one could still change the
 * project: keys stop at once, pending work drains for a bounded time, and the editor
 * goes. Displaced: Take over reloads the page, and the claim starts everything fresh.
 * Released (`displace.release(reason)`, Phase 1b.1): the same teardown, no Take over.
 *
 * Returns the function to call; later calls of either do nothing.
 */
export function createPageDisplacement({
    stopWork,
    drain,
    destroyEditor,
    show,
    showReleased = () => {},
    afterDrain = () => {},
    blockKeys = () => () => {},
    drainTimeoutMs = DISPLACED_DRAIN_TIMEOUT_MS,
    setTimer = (fn, ms) => setTimeout(fn, ms),
}) {
    let displaced = false;
    let endedAs = "";
    const attempt = (label, step) => {
        try {
            return step();
        } catch (error) {
            console.warn(`[Sonder] ${label} on a displaced page failed:`, error);
            return null;
        }
    };
    const end = (showEnd) => {
        if (displaced) return false;
        displaced = true;
        const unblockKeys = attempt("Blocking keys", blockKeys);
        attempt("Stopping work", stopWork);
        attempt("Showing the blocker", showEnd);
        void Promise.race([
            Promise.resolve().then(drain),
            new Promise(resolve => setTimer(resolve, drainTimeoutMs)),
        ]).catch(() => {}).finally(() => {
            // Before the editor closes, so the host can still see what it holds.
            attempt("After the drain", afterDrain);
            attempt("Closing the editor", destroyEditor);
            if (unblockKeys) attempt("Releasing keys", unblockKeys);
        });
        return true;
    };
    const displace = () => {
        if (!displaced) endedAs = "displaced";
        return end(show);
    };
    displace.release = (reason = "", options = {}) => {
        if (!displaced) endedAs = "released";
        return end(() => showReleased(reason, options));
    };
    displace.isDisplaced = () => displaced;
    displace.endedAs = () => endedAs;
    return displace;
}
