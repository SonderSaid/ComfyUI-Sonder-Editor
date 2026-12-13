// The page's cutoff check (Run Marks the Cutoff, Phase 1, Part 1.2). DOM-free.
//
// A ComfyUI Run from this page is posted at once. Each Editor in it waits, at its
// project read, until every run-reading edit this page made before the click has
// committed (`server/run_cutoff.py`). This module is the page's half: it knows every
// such edit from the moment it is enqueued until the server has settled it.
//
// **Items.** One per logical edit (`open`), on any project. A *plain* item is one
// write, with its retries. A *unit* is a gesture or queue slot that makes several
// run-reading writes, or that waits before its first (a reservation): each distinct
// write takes an ordinal (`ordinal()`), kept across that write's retries, and a unit
// handle refuses to make headers without one. Local states:
//   open -> sent -> ended (sent | unsent | noop) -> settled (committed | refused |
//   unknown | skipped)
// A plain item settles committed on its 2xx, refused when it ends after a definite
// refusal. A unit settles on the page only after `end()`, and only when every
// ordinal it sent got a 2xx; otherwise from the server's `cutoff_outcome`. An
// acknowledgement of a channel message never settles an item (R3). `noop()` is the
// page's verified no-op (R5): only the call sites `test_run_cutoff_sites.py` lists.
//
// **Holds.** An item ends when every holder has let go: its opener (`end()`), and
// each queue slot that adopted it (`hold()` / `release()`). A reservation
// (`reserveFor(gesture)`) belongs to the gesture object of `_withMutationGesture`:
// it is idempotent per gesture, travels in the gesture's diagnostics, and is ended
// by the gesture when its promise settles (R6).
//
// **Reporting (R2).** The server knows an item once it is listed in a seal or
// reported. From then on every state change is reported with `cutoff_state`, so the
// server never waits on a `sent` it last heard. A lost reply reports `sent` at once
// (which subscribes the page to the outcome), never `sent_ended`.
//
// **The seal** (`seal()`, synchronous, fails closed): commit focused fields, seal
// the queues' coalescing, take draft row items, collect every unsettled item on the
// page whatever its project, and send them with a pool id in the same task. With
// nothing unsettled it answers `{pending: false}`; with `withId` (a Run, Part 2.3)
// it still takes a pool id, so the run reads a pin of the project as it is then.
// `seal({kind: "sdk"})` is a Sonder App Generate's (Part 1.4): its children bind
// to the submission by index. An item opened with `scope: "session"` (an App
// Controls write or workflow switch) is listed so; the App's Generate waits for
// it on the server before building.
//
// **Exit and told once** (Part 1.4). `whenSettled()` waits for every item on the
// page (App Exit). An item that settles refused or unknown while no open editor
// shows its project is told once by `installOutcomeTeller` (canvas Exit, a
// project switch, displacement); an open editor's own conflict handling tells
// the rest.
//
// **Holds** (Phase 2, Part 2.4). A run reads a pin of its project, taken once the
// edits made before its click committed. An edit made after the click must not
// commit before that pin, or the run would render it. So each seal with a server
// id (and a tab's join answer) becomes a numbered *cutoff* once its items are
// collected, and each item records `openedAfter`, the last cutoff before it opened.
// Work done for earlier work inherits its parent's (`parent`: an inline write from
// the active slot; `gesture`: every item a gesture opens takes its first item's).
// A write is *held* while a cutoff at or before its `openedAfter` is unpinned for
// its project; until `cutoff_bound` names the run's projects it covers all of them.
// The queue, the gallery chain and the fetch patch ask `held()` / `whenReleased()`
// before they send. Never held: floor writes and asset syncs (`hold: false`), and
// Controls (session scope), whose Phase 1 barriers own them. A cutoff ends on
// `cutoff_pinned` for the project, a failed, refused, released or abandoned
// submission (`cutoff_failed`, `release`, `cutoff_ended`), 10 s after a post whose
// reply was lost when nothing bound, a resume that does not list it, the 60 s
// limit, or leaving (`releaseHolds`). A held edit shows the ordinary pending state.
//
// **The overlap notice** (Phase 2, Part 2.5). An edit saved elsewhere between the click
// and the pin is in the render. The server says so once the pin is taken
// (`cutoff_overlap`, to the page it was pressed on), and `installOutcomeTeller` tells it
// once per run, again only when a later pin of the run finds another kind. A write names the live runs its edit was made before
// (`X-Sonder-Edit-Before`), so work continued from before a Run is never told as later.
//
// **Staging** (Phase 3). + Queue stages a Render Queue job from what the editor shows
// at the click; the server reads the rest of its fields from the stored project when it
// commits the enqueue. So the job must wait for every edit of its project made before
// the click, and no edit made after it may commit first. `stageSeal` does this on the
// page alone, without the server: it commits focused fields, seals coalescing, freezes
// the project's draft rows, collects the project's unsettled items (the job's own,
// scene actions not yet started, and media files left out) and numbers a *local*
// cutoff, which holds the project's later edits as a Run's does. A local cutoff never
// hears from the server; a project switch, a new identity and a resume leave it
// alone; it ends when the job's slot ends it, on leaving (`releaseHolds` without a
// project), or at the 60 s limit, which lets later edits go but never ends the wait
// for earlier ones (`settled()` has no time limit; Delete cancels it).

import { randomUuid } from "./session_ids.js";
import { createCutoffChannel } from "./run_cutoff_channel.js";
import { matchRunReading, SDK_VALUES_CATEGORY } from "./run_reading_routes.js";
import { setRunCutoffHooks } from "./api_client.js";

export const MAX_SEALED_ITEMS = 512;
// An unassigned write slot in `X-Sonder-Edit-Write` (replaced at send; the server
// treats any non-number as no edit).
const SLOT_PREFIX = "slot:";
export const TOO_MANY_MESSAGE = "Sonder could not record this run's pending edits (too many)";
const SEAL_FAILED_TEXT = "Sonder could not record this run's pending edits";
const LABEL_RE = /[^A-Za-z0-9 -]/g;
// Recent save durations kept per project, for the notice's estimate only.
const ESTIMATE_SAMPLES = 8;
// Settled items kept for lookups (a late reply, a duplicate outcome); bounded.
const MAX_SETTLED_KEPT = 1024;
// A cutoff stops holding the page's later edits after this long (Part 2.4,
// maintainer decision 6). Phase 1 measured seal waits up to 46 s.
export const HOLD_LIMIT_MS = 60000;
// A post whose reply was lost: its cutoff holds this long for a `cutoff_bound`.
export const UNBOUND_HOLD_MS = 10000;

export const HEADER_EDIT_ID = "X-Sonder-Edit-Id";
export const HEADER_PAGE_ID = "X-Sonder-Page-Id";
export const HEADER_EDIT_WRITE = "X-Sonder-Edit-Write";
export const HEADER_EDIT_LAST = "X-Sonder-Edit-Last";
// The live runs this write's edit was made before (Part 2.5).
export const HEADER_EDIT_BEFORE = "X-Sonder-Edit-Before";
const MAX_BEFORE = 8;
// Runs whose overlap was told, and the kinds, so a restatement on resume is not told
// again; bounded.
const MAX_OVERLAPS_KEPT = 256;
// A write to a run-reading route that changes nothing a run reads (a Controls label,
// note, arrangement or View: Part 1.4). The fetch patch opens no floor item for it.
export const HEADER_NOT_RUN_READ = "X-Sonder-Not-Run-Read";
// A staged job never waits for these (Phase 3, audit M4): they change media files,
// which a job reads at Run and does not freeze, so a long upload never delays staging.
const STAGE_EXCLUDED = new Set(["media sync", "asset replace"]);

export function excludedFromStage(label) {
    return STAGE_EXCLUDED.has(label);
}

export function cleanLabel(value, fallback = "edit") {
    const text = String(value || "").replace(LABEL_RE, "").replace(/\s+/g, " ").trim().slice(0, 48);
    return text || fallback;
}

// A stub for pages without the check (the mounted tab until Phase 1b, tests that do
// not install it): every call is a no-op and items carry no headers.
const STUB_HANDLE = Object.freeze({
    id: "", unit: false, stub: true,
    ordinal: () => 0, headers: () => ({}), markSent() {}, reply() {}, hold() {}, release() {},
    end() {}, noop() {}, fail() {}, settled: () => true, state: () => "settled",
    held: () => false, whenReleased: () => null, openedAfter: () => 0,
});

function createStub() {
    return {
        stub: true,
        open: () => STUB_HANDLE,
        reserveFor: () => null,
        adopt: () => null,
        registerHost: () => () => {},
        registerQueue: () => () => {},
        seal: () => ({ submission: null, pending: false }),
        joinRun() {},
        release() {},
        posted() {},
        saveEstimate: () => null,
        onWaiting: () => () => {},
        onFailed: () => () => {},
        onOutcome: () => () => {},
        onOverlap: () => () => {},
        surface: "",
        whenSettled: () => ({ promise: Promise.resolve([]), abandon: () => [], pending: () => [],
            pendingEntries: () => [], isDone: () => true }),
        takeUntold: () => [],
        markTold() {},
        hostOpenOn: () => false,
        markLeft() {},
        takeLeft: () => [],
        itemById: () => null,
        pageId: () => "",
        observeSend: () => null,
        observeReply() {},
        openFloor: () => null,
        unsettledCount: () => 0,
        floorCounts: () => ({ helper: 0, patch: 0 }),
        currentCutoff: () => 0,
        heldFor: () => false,
        holdFor: () => null,
        onHoldChange: () => () => {},
        releaseHolds() {},
        holdUntilJoin: () => ({ settle() {}, end() {} }),
        resumeHoldsFor() {},
        heldCount: () => 0,
        waitingStages: () => 0,
        holdStats: () => ({ cutoffs: 0, waiting: 0, longestMs: 0, limitReleases: 0, stageLimitReleases: 0 }),
        askerCutoff: () => 0,
        stageSeal: () => STUB_STAGE,
    };
}

// Without the check a stage waits for nothing and holds nothing.
const STUB_STAGE = Object.freeze({
    n: 0, stub: true,
    settled: () => Promise.resolve({ failed: [], gone: "" }),
    laterMayBeIn: () => false,
    end() {}, cancel() {},
});

let singleton = null;
const stub = createStub();

/** The page's check, or the no-op stub when none is installed. */
export function getRunCutoff() {
    return singleton || stub;
}

/** Tests: drop the installed check. */
export function resetRunCutoffForTests() {
    singleton?._stop?.();
    singleton = null;
    setRunCutoffHooks(null);
}

/** The page's one check: opens its channel and hooks the fetch patch and helper. */
/**
 * The page channel's address, `ws(s)://<origin><api base>/sonder-editor/ws?role=page`,
 * for every page that installs the check (the canvas and the Sonder App).
 */
export function pageChannelUrl(apiURL = (path) => path, location = globalThis.window?.location) {
    const url = new URL(apiURL("/sonder-editor/ws?role=page"), location?.href || "http://localhost/");
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
}

export function installRunCutoff(options = {}) {
    if (singleton) return singleton;
    singleton = createRunCutoff(options);
    setRunCutoffHooks(singleton);
    singleton._start?.();
    installHoldLeaving(singleton);
    return singleton;
}

/**
 * Leaving the page while edits are held for a Run's pin (Part 2.4, best effort), or
 * while a staged Render Queue job still waits for its earlier edits (Phase 3, audit
 * L-1): closing or reloading asks first (`beforeunload`); on `pagehide` every hold is
 * let go, so the page's own drain (registered after this) sends them, and a waiting
 * job is not queued. Returns cleanup.
 */
export function installHoldLeaving(cutoff, target = globalThis.window) {
    if (!cutoff || cutoff.stub || typeof target?.addEventListener !== "function") return () => {};
    const onBeforeUnload = (event) => {
        let held = 0;
        try { held = cutoff.heldCount() + (cutoff.waitingStages?.() || 0); } catch (_error) { held = 0; }
        if (!held) return undefined;
        event.preventDefault?.();
        // Older browsers show the prompt only for a return value.
        event.returnValue = "";
        return "";
    };
    const onPageHide = () => {
        try { cutoff.releaseHolds("pagehide"); } catch (_error) { /* best effort */ }
    };
    target.addEventListener("beforeunload", onBeforeUnload);
    target.addEventListener("pagehide", onPageHide);
    return () => {
        target.removeEventListener?.("beforeunload", onBeforeUnload);
        target.removeEventListener?.("pagehide", onPageHide);
    };
}

export function createRunCutoff({
    url = "/sonder-editor/ws?role=page",
    socketFactory = globalThis.WebSocket,
    now = () => Date.now(),
    setTimer,
    clearTimer,
    channel: injectedChannel = null,
    mintId = randomUuid,
    log = (...args) => console.warn("[Sonder] run cutoff:", ...args),
    // A mounted tab (Phase 1b.2) reports every item when it opens, with its label: a
    // canvas Run it never sealed may still wait for it, and a tab that dies leaves
    // the server a record of what it never saved.
    reportAll = false,
    // "canvas", "tab" or "app" (Part 2.5).
    surface = "",
    holdLimitMs = HOLD_LIMIT_MS,
    unboundHoldMs = UNBOUND_HOLD_MS,
} = {}) {
    const startTimer = typeof setTimer === "function" ? setTimer : (fn, ms) => setTimeout(fn, ms);
    const stopTimer = typeof clearTimer === "function" ? clearTimer : (handle) => clearTimeout(handle);
    // Holds (Part 2.4): numbered cutoffs, in ascending order; the items waiting on one.
    let cutoffCount = 0;
    const cutoffs = new Map();          // n -> cutoff (live ones only)
    const waitingHolds = new Set();     // records whose `whenReleased()` is pending
    const holdListeners = new Set();
    // gesture object -> openedAfter of its first item. Never keyed by `gestureId`:
    // it is "" with session diagnostics off, and a caller may reuse a marker.
    const gestureCutoffs = new WeakMap();
    // `stageLimitReleases`: local cutoffs (Phase 3) whose limit let a later edit go,
    // counted apart from a Run's.
    const holdStats = { longestMs: 0, limitReleases: 0, stageLimitReleases: 0 };
    // Stages waiting for their earlier edits (Phase 3).
    const stages = new Set();
    const items = new Map();       // id -> record, unsettled first; settled ones bounded
    const settledOrder = [];
    const hosts = new Set();
    const queues = new Set();
    const listeners = { waiting: new Set(), failed: new Set(), outcome: new Set(), change: new Set(),
        overlap: new Set() };
    const overlapsTold = new Map(); // submission -> Set of kinds
    // Runs whose holds ended at the limit: still live, so an edit made before one still
    // names it (`runsAfter`). [{n, submission}], bounded.
    let pastLimit = [];
    const estimates = new Map();   // projectId -> [ms]
    const reservations = new WeakMap(); // gesture -> handle
    const reservationsById = new Map(); // gestureId -> handle, while it is live
    let relistPending = false;     // R4: re-list items sent under a lost identity
    let tabBinding = null;         // Phase 1b.2: {project_id, host_id, session_id}
    const floorCounts = { helper: 0, patch: 0 };

    const channel = injectedChannel || createCutoffChannel({
        url, WebSocketImpl: socketFactory, now, setTimer, clearTimer,
        pageId: mintId(),
        surface,
        openSent: () => [...items.values()].filter((record) => !record.settled && record.known
            && (record.state === "sent" || (record.state === "ended" && record.ended === "sent"))).map((record) => record.id),
        onReady: (ready) => { handleReady(ready); readyHolds(ready); },
        onMessage: (message) => handleMessage(message),
        onDropped: (message) => {
            if (message?.type === "cutoff_state") {
                const record = items.get(String(message.id || ""));
                if (record && !record.settled) settle(record, "unknown", "channel_error");
            } else if (message?.type === "cutoff_items" && Array.isArray(message.items)) {
                // A list the server could not apply: its run would wait for a list
                // that never comes. A list that is not one fails that submission at
                // once, visibly (audit L3).
                channel.send({ type: "cutoff_items", submission: message.submission, items: null });
            }
        },
        log,
    });

    const emit = (kind, payload) => {
        for (const listener of [...listeners[kind]]) {
            try { listener(payload); } catch (error) { log("listener failed", error?.message || error); }
        }
    };

    // ── reporting ──────────────────────────────────────────────────────────

    const wireState = (record) => {
        // A re-listed item that is still running reports where it is: the server then
        // waits for its end (with its `writes`), and never settles a unit on the
        // writes it happened to see (audit L1).
        if (record.relist && record.state !== "open" && record.state !== "sent") return "sent_ended";
        if (record.state === "open") return "open";
        if (record.state === "sent") return "sent";
        if (record.ended === "noop") return "noop_ended";
        if (record.ended === "sent") return "sent_ended";
        return "unsent_ended";
    };

    const report = (record, state = wireState(record)) => {
        const message = { type: "cutoff_state", id: record.id, state };
        if (state === "sent_ended" && record.unit && writesOf(record) > 0) message.writes = writesOf(record);
        if (reportAll && !record.known) message.label = record.label;
        record.known = true;
        record.reportedState = state;
        channel.send(message);
    };

    const reportIfKnown = (record) => {
        if (record.known) report(record);
    };

    // ── settling ───────────────────────────────────────────────────────────

    const trimSettled = () => {
        while (settledOrder.length > MAX_SETTLED_KEPT) {
            const id = settledOrder.shift();
            const record = items.get(id);
            if (record?.settled) items.delete(id);
        }
    };

    function settle(record, outcome, code = "") {
        if (record.settled) return;
        record.settled = outcome;
        record.code = String(code || "");
        record.relist = false;
        settledOrder.push(record.id);
        if (outcome === "committed" && record.firstSentAt && record.projectId) {
            const samples = estimates.get(record.projectId) || [];
            samples.push(Math.max(0, now() - record.firstSentAt));
            while (samples.length > ESTIMATE_SAMPLES) samples.shift();
            estimates.set(record.projectId, samples);
        }
        emit("outcome", { id: record.id, outcome, code: record.code, label: record.label,
            projectId: record.projectId, owner: record.owner, scope: record.scope });
        emit("change", record);
        trimSettled();
    }

    // A plain item's 2xx settles it at once; a unit waits for `end()` and every
    // ordinal it sent (H2).
    const tryLocalSettle = (record) => {
        if (record.settled || record.relist) return;
        if (!record.unit) {
            if (record.replies.get(1) === "ok") settle(record, "committed");
            else if (record.state === "ended") {
                if (record.ended === "unsent") settle(record, "refused", "not_sent");
                else if (record.replies.get(1) === "refused") settle(record, "refused", record.code || "refused");
            }
            return;
        }
        if (record.state !== "ended") return;
        if (record.ended === "unsent") {
            settle(record, "skipped", "not_sent");
            return;
        }
        if (record.ended !== "sent") return;
        let allOk = record.sentOrdinals.size > 0;
        for (const ordinal of record.sentOrdinals) {
            if (record.replies.get(ordinal) !== "ok") allOk = false;
        }
        if (allOk) settle(record, "committed");
    };

    const finishEnd = (record, how) => {
        if (record.state === "ended") return;
        record.state = "ended";
        record.ended = how;
        // A re-listed item has no server fact (`handleReady`): once its own request
        // has ended, nothing can confirm it (Part 1.4, `whenSettled`).
        queueMicrotask(() => emit("change", record));
        if (how === "noop") {
            // R5: the caller read the server and found the change held.
            if (record.known) report(record);
            settle(record, "committed", "verified_noop");
            return;
        }
        const wasSettled = !!record.settled;
        tryLocalSettle(record);
        if (record.known) {
            report(record);
        } else if (!record.settled) {
            // An outcome the page cannot decide (a lost reply, a refused ordinal of a
            // unit): subscribe to the server's.
            report(record);
        }
        if (!wasSettled && record.settled && !record.known) {
            // Settled locally before anything was sealed: never listed (R7).
        }
    };

    // How an item ends when its last holder lets go.
    const endingOf = (record) => {
        if (record.noopVerified && (!record.unit || !record.sentOrdinals.size)) return "noop";
        return record.sentOrdinals.size ? "sent" : "unsent";
    };

    // ── items ──────────────────────────────────────────────────────────────

    function makeHandle(record) {
        const handle = {
            id: record.id,
            unit: record.unit,
            label: () => record.label,
            ordinal() {
                if (!record.unit) return 0;
                record.ordinals += 1;
                return record.ordinals;
            },
            /**
             * A write slot of a unit (`writeFor`): one physical write and its
             * retries. Its ordinal is assigned when the fetch patch first sends it
             * to a run-reading route, so a header built for another request (an
             * Undo's restore-token POST) or never sent takes none.
             */
            writeSlot({ last = false } = {}) {
                if (!record.unit) return null;
                const slot = { key: String(++record.slotSeq), assigned: 0, last: !!last };
                record.slots.set(slot.key, slot);
                return slot;
            },
            /**
             * The edit headers of one write. A unit's write names its slot (or an
             * explicit ordinal); without either it throws (H3): a unit never sends a
             * write without an ordinal. An unassigned slot is sent as a placeholder
             * the fetch patch replaces with the ordinal.
             */
            headers(write, last = false) {
                const headers = {
                    [HEADER_EDIT_ID]: record.id,
                    [HEADER_PAGE_ID]: channel.pageId(),
                };
                if (record.unit) {
                    let value = 0;
                    let isLast = !!last;
                    if (write && typeof write === "object") {
                        if (record.slots.get(write.key) !== write) {
                            throw new Error("A unit's write slot belongs to another item (run cutoff)");
                        }
                        isLast = isLast || write.last;
                        if (write.assigned) value = write.assigned;
                        else headers[HEADER_EDIT_WRITE] = `${SLOT_PREFIX}${write.key}`;
                    } else {
                        value = Number(write);
                        if (!Number.isInteger(value) || value < 1) {
                            throw new Error("A unit's write needs its ordinal (run cutoff)");
                        }
                    }
                    if (value) headers[HEADER_EDIT_WRITE] = String(value);
                    if (isLast) headers[HEADER_EDIT_LAST] = "1";
                }
                const before = runsAfter(record);
                if (before.length) headers[HEADER_EDIT_BEFORE] = before.join(",");
                return headers;
            },
            markSent(ordinal = 1) {
                const value = record.unit ? Number(ordinal) || 0 : 1;
                if (value < 1) return;
                record.sentOrdinals.add(value);
                if (!record.firstSentAt) record.firstSentAt = now();
                if (record.state === "open") {
                    record.state = "sent";
                    reportIfKnown(record);
                }
            },
            /** `kind`: "ok" (2xx), "refused" (a 4xx with a body) or "lost". */
            reply(ordinal = 1, kind = "lost", code = "") {
                const value = record.unit ? Number(ordinal) || 0 : 1;
                if (value < 1 || record.settled) return;
                const previous = record.replies.get(value);
                if (previous === "ok") return;
                record.replies.set(value, kind);
                if (kind === "refused" && code) record.code = String(code);
                if (kind === "lost") {
                    // R2/M4: `sent`, never `sent_ended`, while a retry or a receipt
                    // check may still run; it subscribes the page to the outcome.
                    if (record.state !== "ended") report(record, "sent");
                    return;
                }
                if (!record.unit && kind === "ok") {
                    settle(record, "committed");
                    if (record.known && record.state === "ended") report(record);
                }
            },
            hold() {
                if (record.state === "ended") return false;
                record.holds += 1;
                return true;
            },
            release() {
                if (record.holds <= 0) return;
                record.holds -= 1;
                if (record.holds === 0) finishEnd(record, endingOf(record));
            },
            /** The opener lets go; the item ends once every holder has. */
            end() {
                if (record.openerReleased) return;
                record.openerReleased = true;
                handle.release();
            },
            /**
             * R5: the caller read the server and found its change already held, so
             * its write is not needed. Ends nothing: the item still ends when its
             * holders let go. A plain item (one logical write) then ends as a
             * verified no-op even after a refused attempt; a unit only when it sent
             * nothing else (its no-op part took no ordinal, see `writeFor`).
             */
            noop() {
                if (record.state === "ended" || record.failed) return;
                record.noopVerified = true;
            },
            /**
             * The work this item stands for failed (a queue slot's `run` threw): a
             * no-op verified for one part of it no longer speaks for the whole, so
             * it ends by what it sent (audit M5).
             */
            fail() {
                if (record.state === "ended") return;
                record.failed = true;
                record.noopVerified = false;
            },
            /** How many hold it now: the opener and each queue slot that adopted it. */
            holders: () => record.holds,
            /** Whether its writes must wait for a run's pin (Part 2.4). */
            held: () => isHeld(record),
            /** Resolves once its writes may go; null when they may now. */
            whenReleased: () => whenReleased(record),
            openedAfter: () => record.openedAfter,
            settled: () => !!record.settled,
            outcome: () => record.settled || "",
            state: () => record.settled ? "settled" : record.state,
            _record: record,
        };
        record.handle = handle;
        return handle;
    }

    /**
     * `hold: false` for a write the page did not author (a floor write, an asset
     * sync): it is never held. `parent` (a handle) or `gesture` (the gesture object)
     * make it inherit the cutoff of the work it continues (Part 2.4).
     */
    function open({ projectId = "", category = "", label = "", unit = false, owner = null, scope = "",
        hold = true, parent = null, gesture = null } = {}) {
        const record = {
            openedAfter: openedAfterFor(parent, gesture),
            holdable: hold !== false && scope !== "session" && category !== "controls",
            holdDone: false,
            id: mintId(),
            unit: !!unit,
            projectId: String(projectId || ""),
            category: String(category || ""),
            // "session": a Sonder App session write its Generate waits for (Part 1.4).
            scope: scope === "session" ? "session" : "",
            told: false,
            // Whether an open editor showed its project when it was made: only such an
            // item is the teller's once that editor closes or moves (Part 1.4). A card
            // or gallery write made with no editor open tells its own refusal.
            openedInEditor: hostOpenOn(projectId),
            label: cleanLabel(label || category, unit ? "edit" : "edit"),
            owner,
            state: "open",
            ended: null,
            settled: null,
            code: "",
            known: false,
            relist: false,
            reportedState: "",
            ordinals: 0,
            slotSeq: 0,
            slots: new Map(),
            sentOrdinals: new Set(),
            replies: new Map(),
            holds: 1,
            openerReleased: false,
            noopVerified: false,
            firstSentAt: 0,
            openedAt: now(),
            handle: null,
        };
        items.set(record.id, record);
        const handle = makeHandle(record);
        if (reportAll) report(record);
        return handle;
    }

    // ── reservations (R6) ──────────────────────────────────────────────────

    function reserveFor(gesture, { projectId = "", label = "" } = {}) {
        if (!gesture || typeof gesture !== "object") return null;
        const existing = reservations.get(gesture);
        if (existing && !existing.settled() && existing.state() !== "ended") return existing;
        const handle = open({ projectId, label: label || gesture.gestureKind || "edit", unit: true,
            owner: gesture.owner || null, gesture });
        reservations.set(gesture, handle);
        const gestureId = String(gesture.gestureId || "");
        if (gestureId) {
            for (const [key, other] of reservationsById) {
                if (other.state() === "ended" || other.settled()) reservationsById.delete(key);
            }
            reservationsById.set(gestureId, handle);
        }
        // Enumerable on purpose: the gesture's diagnostics are copied by spreading,
        // and a copy must still name the reservation it was enqueued under.
        gesture.cutoffReservation = handle;
        return handle;
    }

    /** The live reservation behind a gesture's diagnostics, or null. */
    function adopt(diagnostics) {
        let handle = diagnostics?.cutoffReservation || diagnostics?.cutoffGesture?.cutoffReservation;
        if (!handle) {
            // A diagnostics copy taken before the gesture reserved still names it.
            const gestureId = String(diagnostics?.gestureId || "");
            handle = gestureId ? reservationsById.get(gestureId) : null;
        }
        if (!handle || handle.stub || !items.has(handle.id)) return null;
        return handle.state() === "ended" || handle.settled() ? null : handle;
    }

    // ── the channel's messages ─────────────────────────────────────────────

    function handleReady({ identityChanged, outcomes }) {
        for (const outcome of outcomes || []) applyOutcome(outcome);
        // A mounted tab binds again on every ready: a fresh identity is a new page.
        sendBind();
        if (identityChanged && reportAll) {
            // A tab's items are known from their open: under the new identity they
            // are reported again (below, after the re-list marks).
            queueMicrotask(() => {
                for (const record of items.values()) if (!record.settled && !record.known) report(record);
            });
        }
        if (identityChanged) {
            // R4: the server holds no fact for what this page sent before. Every
            // unsettled item that was sent at least once is re-listed in the next
            // seal as `sent_ended`, so a run sealed across the restart fails
            // visibly; nothing is dropped silently.
            for (const record of items.values()) {
                if (record.settled) continue;
                record.known = false;
                if (record.sentOrdinals.size) {
                    record.relist = true;
                    relistPending = true;
                }
            }
            // A stage waiting for an item whose request already ended can no longer
            // have it confirmed (Phase 3, audit M5).
            for (const stage of [...stages]) stage.check();
        }
    }

    function applyOutcome(message) {
        const record = items.get(String(message?.id || ""));
        if (!record || record.settled) return;
        const outcome = String(message.outcome || "");
        if (!["committed", "refused", "unknown", "skipped"].includes(outcome)) return;
        settle(record, outcome, message.code || "");
    }

    function handleMessage(message) {
        switch (message.type) {
            case "cutoff_outcome": applyOutcome(message); break;
            case "cutoff_wait": emit("waiting", message); break;
            case "cutoff_failed":
                emit("failed", message);
                endSubmission(message.submission, "failed");
                break;
            case "cutoff_join_ask": answerJoin(message); break;
            case "cutoff_join_cancel": break; // an answer already sent is refused `not_invited`
            case "cutoff_bound": boundSubmission(message); break;
            case "cutoff_pinned": pinnedSubmission(message); break;
            case "cutoff_ended": endSubmission(message.submission, "ended"); break;
            case "cutoff_overlap": overlapOf(message); break;
            default: break;
        }
    }

    // ── a mounted tab (Phase 1b.2) ─────────────────────────────────────────

    function sendBind() {
        if (tabBinding) channel.send({ type: "cutoff_bind", ...tabBinding });
    }

    /** Bind this page to the canvas host its tab owns; again after a re-home or reclaim. */
    function bindTab({ projectId = "", hostId = "", sessionId = "" } = {}) {
        if (!projectId || !hostId || !sessionId) return;
        tabBinding = { project_id: String(projectId), host_id: String(hostId), session_id: String(sessionId) };
        sendBind();
    }

    /** A released or displaced tab with nothing unsettled lets go of its host. */
    function unbindTab() {
        const binding = tabBinding;
        tabBinding = null;
        if (binding) channel.send({ type: "cutoff_unbind", ...binding });
    }

    /** Draining (audit H3): unbind once every item has settled, never on a clock.
     *  Marks nothing told: the tab's own teller still says what failed. */
    /** Let go of the host once nothing is unsettled. Call it after the page's drain
     *  (a save still waiting to be sent has no item yet): `busy()` says the host
     *  still has such work, and is asked again every 250 ms while it does;
     *  `onUnbound` runs once the page let go. */
    function unbindTabWhenSettled({ busy = null, onUnbound = null } = {}) {
        const binding = tabBinding;
        if (!binding) {
            onUnbound?.();
            return;
        }
        let timer = null;
        const stop = () => {
            listeners.change.delete(check);
            if (timer !== null) clearTimeout(timer);
            timer = null;
        };
        function check() {
            if (tabBinding !== binding) {
                stop();
                return;
            }
            if ([...items.values()].some((record) => !record.settled)) return;
            let stillBusy = false;
            try {
                stillBusy = Boolean(busy?.());
            } catch (_err) {}
            if (stillBusy) {
                if (timer === null) timer = setTimeout(() => { timer = null; check(); }, 250);
                return;
            }
            stop();
            unbindTab();
            try {
                onUnbound?.();
            } catch (_err) {}
        }
        listeners.change.add(check);
        check();
    }

    /** The server invited this page into a canvas Run: its list, sent at once. */
    function answerJoin(message) {
        const submission = String(message?.submission || "");
        if (!submission) return;
        const endAfterListing = [];
        try {
            const sealed = collectSealItems(endAfterListing, "", { quiet: true });
            if (sealed.length > MAX_SEALED_ITEMS) {
                channel.send({ type: "cutoff_join", submission, items: null });
                return;
            }
            channel.send({ type: "cutoff_join", submission, items: sealed.map(sealEntry) });
            relistPending = false;
            // This tab's cutoff for the canvas Run is its answer (refinement 7), or
            // the View pane click's, held since (audit 2.4 finding 2).
            adoptProvisional(submission) || addCutoff(submission, "join");
        } catch (error) {
            log("could not list this tab's edits", error?.message || error);
            channel.send({ type: "cutoff_join", submission, items: null });
        } finally {
            for (const handle of endAfterListing) handle.end();
        }
    }

    /**
     * A mounted tab's View pane Run, posted by this canvas page (Phase 1b.3): the
     * server invited this page into the tab's submission when it claimed the
     * request. This page lists its own unsettled edits into it, sealed as a Run
     * seals them (coalescing included), in the same task as the post. Throws when
     * they cannot be listed, so the run is refused rather than read without them;
     * a list the channel then drops fails that run at its read (30 s rule).
     */
    function joinRun(submission) {
        submission = String(submission || "");
        if (!submission) throw new Error(SEAL_FAILED_TEXT);
        const endAfterListing = [];
        try {
            const sealed = collectSealItems(endAfterListing, "");
            if (sealed.length > MAX_SEALED_ITEMS) throw new Error(TOO_MANY_MESSAGE);
            channel.send({ type: "cutoff_join", submission, items: sealed.map(sealEntry) });
            relistPending = false;
            addCutoff(submission, "join");
        } finally {
            for (const handle of endAfterListing) handle.end();
        }
    }

    // ── the seal ───────────────────────────────────────────────────────────

    function seal({ kind = "", withId = false } = {}) {
        // Items listed once and ended at once: a refused draft row still on screen.
        const endAfterListing = [];
        try {
            return sealItems(endAfterListing, kind === "sdk" ? "sdk" : "", withId);
        } finally {
            for (const handle of endAfterListing) handle.end();
        }
    }

    function collectSealItems(endAfterListing, kind, { quiet = false } = {}) {
        // 1. Focused fields commit their text, without blurring (Drafts).
        for (const host of hosts) host.commitFocused?.();
        // 3. Draft rows with text no save holds yet get a row item each.
        for (const host of hosts) host.rowItems?.(endAfterListing);
        // 4. Every unsettled item on the page, whatever its project. A Sonder App
        // Generate leaves out the App's editor-values saves: its body carries every
        // value (plan section 3), so a lost save must not hold or fail its takes.
        // Exit still waits for them (`whenSettled`).
        const sealed = [...items.values()].filter((record) => !record.settled
            && !(kind === "sdk" && record.category === SDK_VALUES_CATEGORY));
        // 2. A later edit never merges into a write this Run waits for. A tab's
        // answer with nothing unsettled leaves its queues alone (audit M13).
        if (sealed.length || !quiet) for (const queue of queues) queue.sealCoalescing?.();
        return sealed;
    }

    function sealEntry(record) {
        const state = wireState(record);
        const entry = { id: record.id, kind: record.unit ? "unit" : "write", label: record.label,
            project: record.projectId, state };
        if (record.scope) {
            entry.scope = record.scope;
            entry.category = record.category;
        }
        if (state === "sent_ended" && record.unit && writesOf(record) > 0) entry.writes = writesOf(record);
        record.known = true;
        record.reportedState = state;
        return entry;
    }

    function sealItems(endAfterListing, kind, withId = false) {
        const sealed = collectSealItems(endAfterListing, kind);
        // Nothing pending: a Run (`withId`) still takes a pool id, when there is one,
        // so the server keeps the project for it as it is now (Part 2.3: the run
        // pin). Nothing is listed; the server knows a `p = 0` stamp has no items.
        if (!sealed.length) {
            const submission = withId ? channel.takeId() || null : null;
            // 8. Every edit opened from here on is after this cutoff (Part 2.4).
            if (submission) addCutoff(submission, kind || "canvas");
            return { submission, pending: false };
        }
        if (sealed.length > MAX_SEALED_ITEMS) throw new Error(TOO_MANY_MESSAGE);
        // 6. An unconfirmed channel: the run is stamped with an id the server never
        // issued, so it fails visibly instead of reading live (Phase 1 residual).
        const submission = channel.takeId();
        if (!submission) return { submission: `page.${mintId()}`, pending: true };
        // 7. Sent in the same task as the seal.
        channel.send({
            type: "cutoff_items",
            submission,
            // A Sonder App Generate's: its children bind by index, never `duplicate`.
            ...(kind ? { kind } : {}),
            items: sealed.map(sealEntry),
        });
        relistPending = false;
        addCutoff(submission, kind || "canvas");
        return { submission, pending: true };
    }

    // ── holds (Part 2.4) ───────────────────────────────────────────────────

    // The cutoff an item opens after: its parent's, its gesture's first item's,
    // or the last one now.
    function openedAfterFor(parent, gesture) {
        const parentRecord = parent?._record;
        if (parentRecord && Number.isInteger(parentRecord.openedAfter)) return parentRecord.openedAfter;
        if (gesture && typeof gesture === "object") {
            const known = gestureCutoffs.get(gesture);
            if (Number.isInteger(known)) return known;
            gestureCutoffs.set(gesture, cutoffCount);
        }
        return cutoffCount;
    }

    // `local` (Phase 3): a staging cutoff, with no submission, that holds only
    // `projectId` and never hears from the server.
    function addCutoff(submission, kind, { provisional = false, local = false, projectId = "" } = {}) {
        submission = String(submission || "");
        if (!provisional && !local && (!submission || submission.startsWith("page."))) return null;
        cutoffCount += 1;
        const cutoff = {
            n: cutoffCount, submission: local ? "" : submission, kind, sealedAt: now(),
            // Set of project names, once `cutoff_bound` said; a local one's from the start.
            bound: local ? new Set([String(projectId || "")]) : null,
            pinned: new Set(),     // names pinned (or whose pin failed)
            letGo: new Set(),      // names let go (a project switch)
            heardBound: false, posted: false, ended: "",
            timer: null, boundTimer: null, provisional: provisional && !local, local,
            stage: null,
        };
        cutoff.timer = startTimer(() => endCutoff(cutoff, "limit"), holdLimitMs);
        cutoffs.set(cutoff.n, cutoff);
        return cutoff;
    }

    /**
     * A mounted tab's View pane Run with nothing pending (audit 2.4 finding 2): the
     * click is its cutoff, but the run's submission is the canvas's, learned only at
     * the join ask. Hold from the click; the next join answer takes this cutoff
     * over. `settle(state)`: a run that was not queued ends it now; a queued one
     * (or unconfirmed) whose ask never comes ends
     * it after 10 s.
     */
    function holdUntilJoin() {
        const cutoff = addCutoff("", "branch", { provisional: true });
        return {
            settle(state) {
                if (!cutoff.provisional || cutoff.ended) return;
                // `unconfirmed`: the canvas may still queue it.
                if (state !== "queued" && state !== "unconfirmed") {
                    endCutoff(cutoff, "not_queued");
                    return;
                }
                if (cutoff.boundTimer === null) {
                    cutoff.boundTimer = startTimer(() => {
                        cutoff.boundTimer = null;
                        if (cutoff.provisional) endCutoff(cutoff, "no_join");
                    }, unboundHoldMs);
                }
            },
            end() { endCutoff(cutoff, "cancelled"); },
        };
    }

    function adoptProvisional(submission) {
        for (const cutoff of cutoffs.values()) {
            if (!cutoff.provisional || cutoff.ended) continue;
            cutoff.provisional = false;
            cutoff.submission = submission;
            if (cutoff.boundTimer !== null) stopTimer(cutoff.boundTimer);
            cutoff.boundTimer = null;
            return cutoff;
        }
        return null;
    }

    const cutoffsOf = (submission) => {
        const id = String(submission || "");
        return id ? [...cutoffs.values()].filter((cutoff) => cutoff.submission === id) : [];
    };

    function endCutoff(cutoff, reason) {
        if (!cutoff || cutoff.ended) return;
        cutoff.ended = reason;
        if (cutoff.timer !== null) stopTimer(cutoff.timer);
        if (cutoff.boundTimer !== null) stopTimer(cutoff.boundTimer);
        cutoff.timer = cutoff.boundTimer = null;
        cutoffs.delete(cutoff.n);
        if (reason === "limit" && cutoff.local) {
            // A staging cutoff's limit lets the later edits go; the job still waits
            // for the earlier ones, and says a later edit may be in it.
            if (cutoff.stage) cutoff.stage.limitHit = true;
            if ([...items.values()].some((record) => !record.settled && !record.holdDone
                    && coversRecord({ ...cutoff, ended: "" }, record))) {
                holdStats.stageLimitReleases += 1;
                log(`a staged job's hold was released after ${Math.round(holdLimitMs / 1000)} s`);
            }
        }
        if (reason === "limit" && cutoff.submission) {
            pastLimit = [...pastLimit, { n: cutoff.n, submission: cutoff.submission }].slice(-MAX_BEFORE);
        }
        if (reason === "limit" && !cutoff.local && [...items.values()].some((record) => !record.settled
                && !record.holdDone && coversRecord({ ...cutoff, ended: "" }, record))) {
            holdStats.limitReleases += 1;
            // Its held writes now commit before the pin: the run may render them
            // (told by Part 2.5's notice as `after_click`).
            log(`a run's hold was released after ${Math.round(holdLimitMs / 1000)} s`, cutoff.submission);
        }
        recheckHolds();
    }

    function endSubmission(submission, reason) {
        for (const cutoff of cutoffsOf(submission)) endCutoff(cutoff, reason);
        pastLimit = pastLimit.filter((cutoff) => cutoff.submission !== String(submission || ""));
    }

    function boundSubmission(message) {
        const names = Array.isArray(message?.projects) ? message.projects.map(String) : [];
        for (const cutoff of cutoffsOf(message?.submission)) {
            // A restatement (resume, a Generate child that binds another project)
            // names everything bound so far.
            cutoff.bound = new Set(names);
            cutoff.heardBound = true;
            if (cutoff.boundTimer !== null) stopTimer(cutoff.boundTimer);
            cutoff.boundTimer = null;
        }
        recheckHolds();
    }

    function pinnedSubmission(message) {
        const names = Array.isArray(message?.projects) ? message.projects.map(String) : [];
        // A failed pin ends the hold too: nothing is kept for the edit to wait for.
        for (const cutoff of cutoffsOf(message?.submission)) for (const name of names) cutoff.pinned.add(name);
        recheckHolds();
    }

    // A resume names the page's live submissions; an identity the server lost has
    // none. Only a cutoff the server is known to have heard of is let go: one sealed
    // just before the reconnect may not have reached it yet (its limit still holds).
    // A staging cutoff is the page's own: the server's identity says nothing of it.
    function readyHolds({ identityChanged, live } = {}) {
        if (identityChanged) {
            for (const cutoff of [...cutoffs.values()]) if (!cutoff.local) endCutoff(cutoff, "identity");
            return;
        }
        if (!Array.isArray(live)) return;
        const alive = new Set(live.map(String));
        for (const cutoff of [...cutoffs.values()]) {
            if (cutoff.local) continue;
            if ((cutoff.heardBound || cutoff.posted) && !alive.has(cutoff.submission)) endCutoff(cutoff, "resume");
        }
    }

    // What others saved after a run's click that is in its render (Part 2.5), once.
    function overlapOf(message) {
        const submission = String(message?.submission || "");
        const kinds = Array.isArray(message?.kinds) ? message.kinds.map(String) : [];
        const told = overlapsTold.get(submission);
        if (!submission || kinds.every((kind) => told?.has(kind))) return;
        overlapsTold.set(submission, new Set(kinds));
        while (overlapsTold.size > MAX_OVERLAPS_KEPT) overlapsTold.delete(overlapsTold.keys().next().value);
        emit("overlap", { submission, promptId: String(message.prompt_id || ""), kinds });
    }

    // The live runs `record`'s edit was made before: its own cutoff precedes theirs.
    function runsAfter(record) {
        const runs = [];
        for (const cutoff of [...pastLimit, ...cutoffs.values()]) {
            if (cutoff.n > record.openedAfter && cutoff.submission) runs.push(cutoff.submission);
        }
        return runs.slice(-MAX_BEFORE);
    }

    // Whether `cutoff` holds an item of `projectId` ("" holds while any is unpinned).
    function cutoffHolds(cutoff, projectId) {
        if (cutoff.ended) return false;
        if (projectId && cutoff.letGo.has(projectId)) return false;
        if (cutoff.bound === null) return true;
        if (!projectId) {
            return [...cutoff.bound].some((name) => !cutoff.pinned.has(name) && !cutoff.letGo.has(name));
        }
        return cutoff.bound.has(projectId) && !cutoff.pinned.has(projectId);
    }

    const coversRecord = (cutoff, record) => record.holdable && cutoff.n <= record.openedAfter
        && cutoffHolds(cutoff, record.projectId);

    // The cutoff holding `record`, among those after `after` (an asker's own cutoff:
    // what it opened after never holds it back), or null.
    function holdingCutoff(record, after = 0) {
        if (!record || !record.holdable || record.holdDone || record.openedAfter <= after) return null;
        for (const cutoff of cutoffs.values()) {
            if (cutoff.n > record.openedAfter) break;
            if (cutoff.n > after && cutoffHolds(cutoff, record.projectId)) return cutoff;
        }
        return null;
    }

    function isHeld(record) {
        if (holdingCutoff(record)) return true;
        // Once free, always free: a later restatement naming more projects (a
        // Generate child) never takes back a write that went.
        if (record && record.openedAfter > 0) record.holdDone = true;
        return false;
    }

    function whenReleased(record) {
        if (!isHeld(record)) return null;
        if (!record.release) {
            let resolve;
            const promise = new Promise((done) => { resolve = done; });
            record.release = { promise, resolve, since: now() };
            waitingHolds.add(record);
        }
        return record.release.promise;
    }

    function recheckHolds() {
        for (const record of [...waitingHolds]) {
            if (holdingCutoff(record)) continue;
            waitingHolds.delete(record);
            record.holdDone = true;
            const release = record.release;
            record.release = null;
            if (release) {
                holdStats.longestMs = Math.max(holdStats.longestMs, now() - release.since);
                release.resolve();
            }
        }
        for (const listener of [...holdListeners]) {
            try { listener(); } catch (error) { log("hold listener failed", error?.message || error); }
        }
    }

    // An asker's cutoff: a number, a handle (its item's), or `{cutoffAfter}`.
    function askerAfter(asker) {
        if (Number.isInteger(asker)) return asker;
        const record = asker?._record;
        if (record && Number.isInteger(record.openedAfter)) return record.openedAfter;
        if (Number.isInteger(asker?.cutoffAfter)) return asker.cutoffAfter;
        return cutoffCount;
    }

    /**
     * Leaving (decision 5, best effort): a project switch lets go of that project's
     * holds (`projectId`); pagehide, displacement and Take over of every hold. The
     * writes then go before the pin, as today's drain sends them.
     */
    // A project switch leaves a staging cutoff alone (Phase 3, audit M3): its job
    // still lands on the old project, and that project's later edits commit after
    // it. Leaving the page ends every stage too: nothing will be staged.
    function releaseHolds(reason = "leaving", projectId = "") {
        if (projectId) {
            for (const cutoff of cutoffs.values()) if (!cutoff.local) cutoff.letGo.add(String(projectId));
            recheckHolds();
            return;
        }
        for (const cutoff of [...cutoffs.values()]) endCutoff(cutoff, reason);
        for (const stage of [...stages]) stage.finish(String(reason || "leaving"));
    }

    // ── staging (Phase 3) ──────────────────────────────────────────────────

    /**
     * The click of + Queue: synchronous, no server. `own` (the job's item, opened
     * before this) and `exclude` (reservations of scene actions still waiting for
     * history, audit M1) are not waited for; nor are other projects' items, media
     * syncs or asset replaces. Returns the stage handle (see the header).
     */
    function stageSeal({ projectId = "", label = "queue edit", own = null, exclude = [] } = {}) {
        projectId = String(projectId || "");
        const endAfterListing = [];
        let collected;
        try {
            for (const host of hosts) host.commitFocused?.();
            for (const queue of queues) queue.sealCoalescing?.();
            // Draft rows of this project only, labelled with their scene (audit L3).
            for (const host of hosts) host.rowItems?.(endAfterListing, { projectId, stage: true });
            const skip = new Set([own, ...(exclude || [])].map((handle) => handle?._record).filter(Boolean));
            collected = [...items.values()].filter((record) => !record.settled
                && record.projectId === projectId && !skip.has(record)
                && !excludedFromStage(record.category) && !excludedFromStage(record.label));
        } finally {
            // A refused row still on screen: listed, then ended unsent (refused).
            for (const handle of endAfterListing) handle.end();
        }
        const cutoff = addCutoff("", "stage", { local: true, projectId });
        let resolve;
        const promise = new Promise((done) => { resolve = done; });
        const stage = {
            limitHit: false,
            done: false,
            check() {
                if (stage.done) return;
                // A re-listed item whose request has ended has no fact to wait for.
                if (collected.every((record) => record.settled || (record.relist && record.state === "ended"))) {
                    stage.finish("");
                }
            },
            finish(gone) {
                if (stage.done) return;
                stage.done = true;
                stages.delete(stage);
                listeners.change.delete(stage.check);
                const failed = gone ? [] : collected.filter((record) => failedOutcome(record)
                    || (!record.settled && record.relist && record.state === "ended"));
                // The stage's refusal names them: told once.
                for (const record of failed) record.told = true;
                resolve({ failed: failed.map((record) => ({ ...describeTold(record),
                    outcome: record.settled || "unknown" })), gone: String(gone || "") });
            },
        };
        cutoff.stage = stage;
        stages.add(stage);
        listeners.change.add(stage.check);
        stage.check();
        const handle = {
            n: cutoff.n,
            /** `{failed, gone}` once every collected item settled, or on leaving or `cancel()`. */
            settled: () => promise,
            /** Whether the hold limit let an edit made after the click go out before
             *  now (ask at the job's reply): it may be in the job. */
            laterMayBeIn: () => stage.limitHit && [...items.values()].some((record) => record.holdable
                && record.projectId === projectId && record.openedAfter >= cutoff.n && record.firstSentAt > 0),
            /** Ends the cutoff: the held edits go. Idempotent. */
            end() {
                endCutoff(cutoff, "staged");
                stage.finish("ended");
            },
            /** Every row withdrawn: nothing is staged. */
            cancel() {
                stage.finish("cancelled");
                handle.end();
            },
        };
        return handle;
    }

    // ── the fetch patch's half (keyed by header value, never by `init`) ────

    const headerOf = (headers, name) => {
        try { return headers?.get?.(name) || ""; } catch (_error) { return ""; }
    };

    /**
     * A run-reading write is about to be sent. Returns a token for
     * `observeReply`, or null. An untagged run-reading request that did not come
     * through the shared helper opens a plain item here (the floor at send; the
     * tripwire counts it) and gets its headers added.
     */
    function observeSend(method, url, headers) {
        const route = matchRunReading(method, url);
        if (!route) return null;
        const id = headerOf(headers, HEADER_EDIT_ID);
        if (id) {
            const record = items.get(id);
            if (!record) return null;
            let ordinal = 1;
            let changed = false;
            if (record.unit) {
                const written = headerOf(headers, HEADER_EDIT_WRITE);
                if (written.startsWith(SLOT_PREFIX)) {
                    const slot = record.slots.get(written.slice(SLOT_PREFIX.length));
                    if (!slot) return null;
                    if (!slot.assigned) {
                        record.ordinals += 1;
                        slot.assigned = record.ordinals;
                    }
                    headers.set(HEADER_EDIT_WRITE, String(slot.assigned));
                    changed = true;
                    ordinal = slot.assigned;
                } else {
                    ordinal = Number(written) || 0;
                }
            }
            record.handle.markSent(ordinal);
            return { record, ordinal, floor: false, changed };
        }
        if (headerOf(headers, "X-Sonder-Write-Path") === "shared") return null;
        if (headerOf(headers, HEADER_NOT_RUN_READ) === "1") return null;
        floorCounts.patch += 1;
        // A floor write has no known parent: never held (Part 2.4).
        const handle = open({ projectId: projectIdOf(url), label: route.category, category: route.category,
            scope: route.scope || "", hold: false });
        try {
            for (const [name, value] of Object.entries(handle.headers())) headers.set(name, value);
        } catch (_error) {
            handle.end();
            return null;
        }
        handle.markSent(1);
        return { record: handle._record, ordinal: 1, floor: true, changed: true };
    }

    /** The request answered (`response`) or failed (null). */
    function observeReply(token, response) {
        if (!token?.record) return;
        const status = Number(response?.status) || 0;
        let kind = "lost";
        if (status >= 200 && status < 300) kind = "ok";
        else if (status >= 400 && status < 500 && /json|text/i.test(headerOf(response?.headers, "Content-Type"))) kind = "refused";
        token.record.handle.reply(token.ordinal, kind, kind === "refused" ? `http_${status}` : "");
        if (token.floor) token.record.handle.end();
    }

    /** A plain item for a run-reading request sent later (`openRunReadingItem`): an
     *  asset sync, which is not an authored edit, so it is never held (Part 2.4). */
    function openFor(method, url) {
        const route = matchRunReading(method, url);
        if (!route) return null;
        return open({ projectId: projectIdOf(url), label: route.category, category: route.category,
            scope: route.scope || "", hold: false });
    }

    /** The helper's floor: one plain item for an untagged run-reading call (R10). */
    function openFloor(method, url) {
        const route = matchRunReading(method, url);
        if (!route) return null;
        floorCounts.helper += 1;
        return open({ projectId: projectIdOf(url), label: route.category, category: route.category,
            scope: route.scope || "", hold: false });
    }

    /**
     * The fetch patch's wait (Part 2.4): a tagged run-reading write outside any queue
     * (or one whose queue let it go before its hold ended) waits here, before its
     * version header is stamped. Null when it may go now.
     */
    function holdFor(method, url, headers) {
        if (!matchRunReading(method, url)) return null;
        const id = headerOf(headers, HEADER_EDIT_ID);
        const record = id ? items.get(id) : null;
        return record ? whenReleased(record) : null;
    }

    // ── Exit: waiting for the page's items, and telling failures once ─────

    const failedOutcome = (record) => record.settled === "refused" || record.settled === "unknown";

    /**
     * Waits until every item on the page has settled, whatever its project or
     * owner (App Exit). Settlement comes from an item's reply or the server's
     * `cutoff_outcome`, so a lost reply counts. A re-listed item (sent under an
     * identity the server lost) settles unknown once its own request has ended.
     * `onProgress(left)` follows the count. Resolves to the items that settled
     * refused or unknown during the wait and were not yet told, marking them told.
     * `abandon()` stops waiting and resolves with what failed so far.
     *
     * A scope narrows it (Exit wait Phase 1): `projectId` keeps one project's items,
     * `exclude(name)` leaves some out by label or category (canvas and tab Exit pass
     * `excludedFromStage`: an upload never holds Exit), and `untilEnded` counts an item
     * only until its request has ended, so a lost reply's outcome is not waited for
     * (the canvas page stays and tells it). The scope is applied before the re-list
     * step, which settles only scoped items.
     */
    function whenSettled({ onProgress = null, projectId = "", exclude = null, untilEnded = false } = {}) {
        const scopeProject = String(projectId || "");
        const inScope = (record) => {
            if (scopeProject && record.projectId !== scopeProject) return false;
            if (typeof exclude === "function") {
                try {
                    if (exclude(record.label) || (record.category && exclude(record.category))) return false;
                } catch (_error) { /* a scope that cannot say keeps the item */ }
            }
            return true;
        };
        const counts = (record) => !record.settled && !(untilEnded && record.state === "ended");
        const watched = new Set();
        let done = false;
        let resolvePromise;
        const promise = new Promise((resolve) => { resolvePromise = resolve; });
        const failed = () => [...watched].map((id) => items.get(id))
            .filter((record) => record && failedOutcome(record) && !record.told);
        // What this wait told: only its own watched items, never failures from before it.
        let told = [];
        const finish = () => {
            if (done) return told;
            done = true;
            listeners.change.delete(check);
            const list = failed();
            for (const record of list) record.told = true;
            told = list.map(describeTold);
            resolvePromise(told);
            return told;
        };
        let checking = false;
        function check() {
            // Settling a re-listed item below emits a change: one pass at a time.
            if (done || checking) return;
            checking = true;
            try {
                countLeft();
            } finally {
                checking = false;
            }
        }
        function countLeft() {
            let left = 0;
            for (const record of [...items.values()]) {
                if (record.settled || !inScope(record)) continue;
                if (record.relist && record.state === "ended") {
                    settle(record, "unknown", "server_restarted");
                    continue;
                }
                if (!counts(record)) continue;
                watched.add(record.id);
                left += 1;
            }
            try { onProgress?.(left); } catch (error) { log("progress listener failed", error?.message || error); }
            if (!left) finish();
        }
        listeners.change.add(check);
        check();
        // `pending()`: the labels of the watched items still unsettled (Leave anyway).
        const pendingRecords = () => [...watched].map((id) => items.get(id))
            .filter((record) => record && !record.settled);
        const pending = () => pendingRecords().map((record) => record.label || "edit");
        // `pendingEntries()`: the same with ids, for Exit's Leave anyway to mark them left
        // (`markLeft`), so the teller tells each that does not commit.
        const pendingEntries = () => pendingRecords().map((record) => ({ id: record.id, label: record.label || "edit" }));
        // `abandon()` stops waiting and returns what the wait told (its watched failures).
        return { promise, abandon: finish, pending, pendingEntries, isDone: () => done };
    }

    /** Refused or unknown items not yet told, marked told (the subscriber's and Exit's). */
    function takeUntold(filter = () => true) {
        const list = [...items.values()].filter((record) => failedOutcome(record) && !record.told && filter(record));
        for (const record of list) record.told = true;
        return list.map(describeTold);
    }

    function hostOpenOn(projectId) {
        for (const host of hosts) {
            try {
                if (host.openOn?.(projectId)) return true;
            } catch (_error) { /* a host that cannot say is not open */ }
        }
        return false;
    }

    return {
        open,
        reserveFor,
        adopt,
        registerHost(host) {
            hosts.add(host);
            return () => hosts.delete(host);
        },
        registerQueue(queue) {
            queues.add(queue);
            return () => queues.delete(queue);
        },
        seal,
        joinRun,
        bindTab,
        unbindTab,
        unbindTabWhenSettled,
        tabBinding: () => (tabBinding ? { ...tabBinding } : null),
        release(submission) {
            if (!submission || String(submission).startsWith("page.")) return;
            channel.send({ type: "cutoff_release", submission });
            // Refused before admission: nothing will be pinned for it.
            endSubmission(submission, "refused");
        },
        posted(submission, promptId) {
            if (!submission || String(submission).startsWith("page.")) return;
            channel.send({ type: "cutoff_posted", submission, prompt_id: promptId ? String(promptId) : null });
            for (const cutoff of cutoffsOf(submission)) {
                cutoff.posted = true;
                // A lost reply: the prompt may never have been queued. Without a
                // binding within 10 s, the page stops holding for it.
                if (!promptId && !cutoff.heardBound && cutoff.boundTimer === null) {
                    cutoff.boundTimer = startTimer(() => {
                        cutoff.boundTimer = null;
                        if (!cutoff.heardBound) endCutoff(cutoff, "unbound");
                    }, unboundHoldMs);
                }
            }
        },
        /** Median recent save time for a project (any project without one), in ms;
         *  informational only. */
        saveEstimate(projectId = "") {
            const source = projectId ? (estimates.get(String(projectId)) || [])
                : [...estimates.values()].flat();
            const samples = [...source].sort((a, b) => a - b);
            return samples.length ? samples[Math.floor(samples.length / 2)] : null;
        },
        onWaiting: (listener) => { listeners.waiting.add(listener); return () => listeners.waiting.delete(listener); },
        onFailed: (listener) => { listeners.failed.add(listener); return () => listeners.failed.delete(listener); },
        onOutcome: (listener) => { listeners.outcome.add(listener); return () => listeners.outcome.delete(listener); },
        onOverlap: (listener) => { listeners.overlap.add(listener); return () => listeners.overlap.delete(listener); },
        surface,
        whenSettled,
        takeUntold,
        markTold(id) {
            const record = items.get(String(id || ""));
            if (record) record.told = true;
        },
        hostOpenOn,
        /** Exit's Leave anyway left these items (Exit wait Phase 1): the teller tells each
         *  that does not commit, whatever its owner and whichever editor is open. */
        markLeft(ids) {
            for (const id of ids || []) {
                const record = items.get(String(id || ""));
                if (record && !record.settled) record.left = true;
            }
        },
        /** A left item settled other than committed and not yet told: marked told. */
        takeLeft(id) {
            const record = items.get(String(id || ""));
            if (!record?.left || record.told || !record.settled || record.settled === "committed") return [];
            record.told = true;
            return [describeTold(record)];
        },
        itemById: (id) => items.get(String(id || ""))?.handle || null,
        pageId: () => channel.pageId(),
        observeSend,
        observeReply,
        openFloor,
        openFor,
        unsettledCount: () => [...items.values()].filter((record) => !record.settled).length,
        unsettled: () => [...items.values()].filter((record) => !record.settled).map((record) => ({
            id: record.id, label: record.label, projectId: record.projectId, unit: record.unit,
            state: record.state, owner: record.owner })),
        floorCounts: () => ({ ...floorCounts }),
        relistPending: () => relistPending,
        // Holds (Part 2.4).
        /** The last cutoff's number: what an asker opened after. */
        currentCutoff: () => cutoffCount,
        /** Whether `handle` is held by a cutoff the asker predates: an asker made
         *  before that cutoff must not wait for it (the run may wait for the asker). */
        heldFor: (handle, asker) => !!(handle?._record && holdingCutoff(handle._record, askerAfter(asker))),
        holdFor,
        /** `listener()` after any hold may have ended; returns the unsubscribe. */
        onHoldChange(listener) {
            holdListeners.add(listener);
            return () => holdListeners.delete(listener);
        },
        releaseHolds,
        stageSeal,
        /** An asker's cutoff number (`heldFor`'s rule), for a caller that compares it
         *  with a stage's (`_drainProjectMutations`, Phase 3). */
        askerCutoff: (asker) => askerAfter(asker),
        /** A project switched to: edits made there from now on are held again by
         *  the cutoffs still waiting for their pins (audit 2.4 nit 8). */
        resumeHoldsFor(projectId) {
            for (const cutoff of cutoffs.values()) cutoff.letGo.delete(String(projectId || ""));
        },
        holdUntilJoin,
        /** Unsettled edits held now (the close prompt). */
        heldCount: () => [...items.values()].filter((record) => !record.settled && holdingCutoff(record)).length,
        // Staged Render Queue jobs still waiting for their earlier edits (audit L-1).
        waitingStages: () => stages.size,
        holdStats: () => ({ cutoffs: cutoffs.size, waiting: waitingHolds.size, ...holdStats }),
        channel,
        _start: () => channel.start?.(),
        _stop: () => channel.stop?.(),
    };
}

/**
 * A unit's write slot for `diagnostics.cutoffWrite`: one physical write and its
 * retries. Its ordinal is assigned when it is first sent to a run-reading route, so a
 * write never sent (a verified no-op, an early return) or a header built for another
 * request leaves no hole in the unit's ordinals. Null for a plain item, which has none.
 */
export function writeFor(item, { last = false } = {}) {
    if (!item?.unit || typeof item.writeSlot !== "function") return null;
    return item.writeSlot({ last });
}

/**
 * The edit headers a request built from `diagnostics` carries: the item a queue slot
 * gave it (with its write slot), else the reservation of the gesture behind it, as
 * one write of its own. `{}` when there is neither.
 */
export function cutoffHeadersFor(diagnostics) {
    const item = diagnostics?.cutoffItem;
    if (item?.headers && !item.stub) return item.headers(diagnostics.cutoffWrite || undefined);
    const reservation = getRunCutoff().adopt?.(diagnostics);
    if (reservation?.headers) return reservation.headers(reservation.writeSlot());
    return {};
}

// A unit's write count for the server (R8): its highest ordinal that went out. An
// ordinal taken by a request that is not run-reading (an Undo's restore-token POST
// builds its headers before the restore) and never sent after it is not a write.
function writesOf(record) {
    let highest = 0;
    for (const ordinal of record.sentOrdinals) highest = Math.max(highest, ordinal);
    return highest;
}

function describeTold(record) {
    return { id: record.id, label: record.label, outcome: record.settled, code: record.code,
        projectId: record.projectId, scope: record.scope };
}

/** The words for an edit that did not save: "Scene create was refused". */
export function toldText(entry) {
    const label = String(entry?.label || "edit");
    const what = label.charAt(0).toUpperCase() + label.slice(1);
    // A skipped item was never sent (Exit's Leave anyway): not saved either.
    return entry?.outcome === "refused" || entry?.outcome === "skipped"
        ? `${what} was not saved` : `${what} could not be confirmed`;
}

const OVERLAP_PLACES = { window: "in another window", app: "in the Sonder App", client: "by another program" };

/**
 * The overlap notice's words (Part 2.5), `{title, detail}`, for what the server found in
 * a run's render that was saved after its click. `surface` picks the button's name.
 * The title is short because a toast shows it on one line; the sentences wrap below it.
 */
export function overlapText(kinds, surface = "") {
    const found = new Set(kinds || []);
    const pressed = surface === "app" ? "Generate" : "Run";
    const lines = [];
    const places = Object.keys(OVERLAP_PLACES).filter((kind) => found.has(kind)).map((kind) => OVERLAP_PLACES[kind]);
    if (places.length) {
        const where = places.length > 1 ? `${places.slice(0, -1).join(", ")} and ${places.at(-1)}` : places[0];
        lines.push(`Changes saved ${where} after you pressed ${pressed} are in this run.`);
    }
    if (found.has("repair")) {
        lines.push(`The project was repaired after you pressed ${pressed}; this run uses the repaired project.`);
    }
    if (found.has("after_click")) lines.push(`An edit you made after pressing ${pressed} is in this run.`);
    if (found.has("unknown")) {
        lines.push(lines.length ? "Changes saved elsewhere may be in it too."
            : `This run may include changes saved elsewhere after you pressed ${pressed}.`);
    }
    if (!lines.length) return { title: "", detail: "" };
    const sure = lines.length > 1 || !found.has("unknown");
    return { title: sure ? "Later changes are in this run" : "Later changes may be in this run",
        detail: lines.join(" ") };
}

/**
 * The page's one teller (Part 1.4, and the overlap notice of Part 2.5): an item made while an editor showed its project
 * that settles refused or unknown once no open editor shows it (it closed with Exit,
 * switched project, or was displaced) is told once. Otherwise the open editor's own conflict handling tells
 * it. An item Exit's Leave anyway left (`markLeft`, Exit wait Phase 1) is told whenever it
 * settles other than committed (a gesture dropped unsent too), also with the project open
 * again, since that editor knows nothing of it; a staged job's refusal that already named
 * it (it marked it told) is not repeated.
 * `notify(title, detail, source)` draws it. Returns the unsubscribe.
 */
export function installOutcomeTeller(cutoff, notify) {
    if (!cutoff?.onOutcome || cutoff.stub) return () => {};
    const stopOverlap = cutoff.onOverlap((event) => {
        const { title, detail } = overlapText(event.kinds, cutoff.surface);
        if (!title) return;
        try {
            notify(title, detail, OVERLAP_SOURCE);
        } catch (_error) { /* the notice is best-effort */ }
    });
    const stopOutcome = cutoff.onOutcome((event) => {
        if (event.outcome === "committed") return;
        // Microtask: an editor closing in the same task as the reply counts as closed,
        // and a staged job that names the item has marked it told.
        queueMicrotask(() => {
            const left = cutoff.takeLeft?.(event.id) || [];
            if (left.length) {
                try {
                    notify(toldText(left[0]), "It was still saving when you left the editor.", TOLD_SOURCE);
                } catch (_error) { /* the notice is best-effort */ }
                return;
            }
            if (event.outcome !== "refused" && event.outcome !== "unknown") return;
            if (cutoff.hostOpenOn(event.projectId)) return;
            const told = cutoff.takeUntold((record) => record.id === event.id && record.openedInEditor);
            if (!told.length) return;
            try {
                notify(toldText(told[0]), "It was made before the editor closed or moved to another project.",
                    TOLD_SOURCE);
            } catch (_error) { /* the notice is best-effort */ }
        });
    });
    return () => {
        stopOverlap();
        stopOutcome();
    };
}

// Notification sources: one toast each, so repeated runs do not stack.
const TOLD_SOURCE = "run-cutoff-told";
const OVERLAP_SOURCE = "run-cutoff-overlap";

function projectIdOf(url) {
    const match = String(url || "").match(/\/sonder-editor\/project\/([^/?#]+)/);
    if (!match) return "";
    try { return decodeURIComponent(match[1]); } catch (_error) { return match[1]; }
}
