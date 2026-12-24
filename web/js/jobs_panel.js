// The Jobs panel: what runs, waits and failed on this server, of every project
// (plans/feature-break-d-2026-12.md, Phase 3).
//
// Module contract: the host brings the client (`jobs_client.js`) and says when the list
// may have changed (`update`); this module owns the DOM and listeners, reads the list
// while it is open, and `close()` takes everything away.
//
// The list on the server decides. A move shows at once and is sent after; when it is
// refused the last answer comes back. Nothing is drawn while a job is dragged or a change
// is on its way: an answer from before it would undo what the user just did.

import { VISUALLY_HIDDEN_CSS } from "./controls_dom_order.js";
import { copyText, flashCopied, makeIconButton, setShown, setText } from "./editor_toast_view.js";
import { CHROME_SCROLLBAR_CLASS, RADIUS, SPACE, THEME, TYPE, chromeButtonCss, chromeOverlayPanelCss, chromeScrollbarCss,
    installChromeScrollbarStyles, setButtonDisabled, setButtonVariant } from "./editor_theme.js";
import { dropIndex, moveRequest } from "./jobs_order.js";
import { PRESERVE_DEFAULT, PRIORITY, register } from "./keyboard_ownership.js";
import { modeLine, rangeText, receiptLines, waitingLine } from "./run_feedback_notice.js";
import { endedText } from "./run_list_popover.js";

const READ_EVERY_MS = 2000;
const CONFIRM_MS = 5000;
// A double click never answers the question its first click asked.
const CONFIRM_GUARD_MS = 400;
// A change waits for the list's disk write; past this the header says so.
const SLOW_MS = 4000;
const SCROLL_EDGE = 32;
const SCROLL_STEP = 14;
const SMALL_BUTTON = { padding: "3px 9px", fontSize: `${TYPE.t10}px` };

const QUEUE_ITEM = "Next Render Queue item, or the selection if none is left";
const arr = (value) => (Array.isArray(value) ? value : []);
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

// ── Words ──────────────────────────────────────────────────────────────────

function whatRuns(job, timecodeMode) {
    const receipt = job.receipt;
    if (job.state === "sent" && arr(receipt?.windows).length) {
        const [range, which] = receiptLines({ receipt: { ...receipt, modes: [],
            requested: [{ editor: receipt.windows[0].editor, render_queue_active: job.queue_active }] } }, { timecodeMode });
        // With Queue Active on, which item it took, or that none was left.
        return [receipt.windows[0].scene_name || job.scene_name, range, job.queue_active ? which : ""];
    }
    if (job.queue_active) return [QUEUE_ITEM];
    const [start, end] = arr(job.selection);
    if (Array.isArray(start) || Array.isArray(end)) return [job.scene_name, "Range set by the graph"];
    // An empty selection is no range. Timecode needs the scene's fps, known once it runs.
    return [job.scene_name, Number(end) > Number(start) ? rangeText(start, end, null, "frames") : ""];
}

// Why a job failed and ComfyUI's own lines under it, each said once: the reason of a
// refused job already ends with those lines, in one row and maybe cut.
function failureText(reason, detail) {
    const flat = (text) => text.replace(/\s+/g, " ").trim();
    const said = flat(reason), more = flat(detail);
    if (!more) return reason;
    if (more.startsWith(said)) return detail.trim();
    const at = said.indexOf(flat(detail.trim().split("\n")[0]));
    if (at > 0 && more.startsWith(said.slice(at))) return `${said.slice(0, at).trim()}\n${detail.trim()}`;
    return said.includes(more) ? reason : `${reason}\n${detail.trim()}`;
}

/**
 * A job as its row says it: `{ title, lines, note, tone }`. `project`: the page's own,
 * left out of the title. `detail`: ComfyUI's own text of a failure from the page's session,
 * which has more of it than the job keeps.
 */
export function jobText(job, { project = "", detail = "", timecodeMode = "frames", now = Date.now() } = {}) {
    const seeds = [...new Set(Object.values(job.seeds || {}))];
    const failed = job.state === "failed";
    const at = failed ? job.ended : job.added;
    const lines = [
        [job.workflow, seeds.length ? `Seed${seeds.length > 1 ? "s" : ""} ${seeds.join(", ")}` : "",
            job.count > 1 ? `${job.index} of ${job.count}` : "",
            at ? `${failed ? "failed" : "added"} ${endedText(at * 1000, now)}` : ""].filter(Boolean).join(" · "),
        arr(job.modes).map(modeLine).join(" · "),
    ].filter(Boolean);
    let note = job.reason?.text || "";
    if (job.canceling) note = "Canceling…";
    else if (job.state === "saving") note = waitingLine(job.saving).verb;
    else if (job.project_missing) note = "Its project folder can't be read right now, so later jobs go first.";
    else if (failed) note = failureText(note, detail || job.reason?.detail || "");
    return {
        title: [job.project !== project ? job.project : "", ...whatRuns(job, timecodeMode)].filter(Boolean).join(" · ") || "Job",
        lines, note, tone: failed ? THEME.statusFailed : THEME.statusPending,
    };
}

/** What Cancel All would cancel, as the question it asks. */
export function cancelQuestion(jobs, runs, project = "") {
    const others = jobs.filter((job) => job.project !== project).length;
    const views = runs.filter((run) => run.view).length, waiting = runs.length - views;
    const parts = [
        jobs.length ? plural(jobs.length, "job") + (project && others ? `, ${others} in other projects` : "") : "",
        views ? plural(views, "View run") : "", waiting ? plural(waiting, "Generate") : "",
    ].filter(Boolean);
    return `Cancel ${parts.join(" and ")}? Click again.`;
}

/** The line in the header: why nothing starts, or why there is no list. "" for neither. */
export function stateText(list) {
    if (!list) return "";
    if (!list.ok) return list.text || "";
    const by = list.paused?.by;
    if (!by) return "";
    if (by === "restart") return "Paused since the restart. Resume starts the first job.";
    if (by === "sonder") return ["Paused.", list.paused.text].filter(Boolean).join(" ");
    return list.counts?.running ? "Paused. The running job still finishes." : "Paused.";
}

/** What the Jobs button says, for the ``jobs`` of a status: every project's. */
export function jobsButtonState(jobs) {
    const total = Number(jobs?.total) || 0, failed = Number(jobs?.failed) || 0, paused = !!jobs?.paused;
    const count = total ? `${plural(total, "job")} running or waiting` : "No jobs running or waiting";
    return {
        label: paused ? "Jobs · Paused" : total ? `Jobs · ${total}` : "Jobs",
        paused,
        title: jobs && jobs.ok === false && jobs.text ? jobs.text
            : [count, failed ? `${failed} failed` : "", paused ? "paused" : ""].filter(Boolean).join(", "),
    };
}

/** Makes a page's own button its Jobs button. Returns `(jobs) => void`, which words it. */
export function dressJobsButton(button) {
    // Wide enough for its longest text, in either page's size, so what is beside it never moves.
    button.style.minWidth = "8.8em";
    button.style.textAlign = "center";
    button.setAttribute("aria-haspopup", "dialog");
    button.setAttribute("aria-expanded", "false");
    // In an element of its own: a button's hover rewrites the button's colour.
    const label = document.createElement("span");
    button.append(label);
    return (jobs) => {
        const words = jobsButtonState(jobs);
        setText(label, words.label);
        label.style.color = words.paused ? THEME.statusPending : "";
        button.title = words.title;
    };
}

// ── Rows ───────────────────────────────────────────────────────────────────

const icon = (label, onClick) => {
    const button = makeIconButton("✕", label, onClick, { padding: "4px" });
    button.title = label;
    return button;
};

const div = (css) => { const el = document.createElement("div"); el.style.cssText = css; return el; };

function smallButton(label, title, onClick, variant = "muted") {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.title = title;
    setButtonVariant(button, variant, SMALL_BUTTON);
    button.addEventListener("click", onClick);
    return button;
}

/** One row, built once and updated in place. `parts`: what stands left and right of the text. */
function createRow({ before = null, after = [] }) {
    const el = div(`position:relative; display:flex; align-items:flex-start; gap:${SPACE.s2}px; padding:7px ${SPACE.s4}px 7px ${before ? SPACE.s2 : SPACE.s4}px; border-top:1px solid ${THEME.line1};`);
    el.setAttribute("role", "listitem");
    const text = div("flex:1 1 auto; min-width:0;");
    const title = div(`font-size:${TYPE.t12}px; font-weight:${TYPE.fwMed}; color:${THEME.fg0}; overflow-wrap:anywhere;`);
    const lines = div(`margin-top:2px; font-size:${TYPE.t11}px; color:${THEME.fg2}; overflow-wrap:anywhere; white-space:pre-line;`);
    // A long error scrolls in its own row, so the other jobs stay near.
    const note = div(`margin-top:2px; max-height:120px; overflow-y:auto; font-size:${TYPE.t11}px; overflow-wrap:anywhere; white-space:pre-line;`);
    text.append(title, lines, note);
    const buttons = div(`flex:0 0 auto; display:flex; align-items:center; gap:${SPACE.s1}px;`);
    buttons.append(...after);
    el.append(...(before ? [before] : []), text, buttons);
    el.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        copyText([title, lines, note].map((part) => part.textContent).filter(Boolean).join("\n"));
        flashCopied(el);
    });
    return {
        el,
        update(words) {
            setText(title, words.title);
            setText(lines, words.lines.join("\n"));
            setText(note, words.note || "");
            setShown(note, !!words.note);
            if (words.tone && note.style.color !== words.tone) note.style.color = words.tone;
        },
    };
}

/** Puts `wanted` in order in `list`, touching only what is out of place: an element that
 *  is moved loses a press on it. Leaves the elements it does not know at the end. */
function order(list, wanted) {
    let next = list.firstChild;
    for (const el of wanted) {
        if (el !== next && next?.nextSibling === el) {
            // One job went down: it moves, not everything after it.
            const down = next;
            next = el;
            list.insertBefore(down, null);
        }
        if (el === next) next = next.nextSibling;
        else list.insertBefore(el, next);
    }
}

// ── The panel ──────────────────────────────────────────────────────────────

/**
 * @param {object} args
 * @param {object} args.client          `jobs_client.js`
 * @param {Function} args.notify        editor_notifications.notify
 * @param {string} [args.project]       the page's project, "" in the Launcher
 * @param {Function} [args.runs]        () => the page's own unfinished runs that are no
 *                                      jobs: [{ id, view, title, lines, note }]
 * @param {Function} [args.cancelRun]   (id) => Promise<{ ok, payload }>, for those
 * @param {Function} [args.detail]      (job id) => ComfyUI's own text of its failure from the
 *                                      page's session, or "": then the job's own is shown
 * @param {Function} [args.timecodeMode] () => "frames" | "timecode"
 * @param {Function} [args.onClose]
 * @returns {{ update: Function, close: Function }}
 */
export function mountJobsPanel({ client, notify, project = "", runs: ownRuns = () => [], cancelRun = null, detail = () => "",
    timecodeMode = () => "frames", onClose = null }) {
    const focusedBefore = document.activeElement;
    let shown = null;      // the list as drawn: the server's, with the moves on their way
    let server = null;     // the last answer
    let unreachable = false;
    let changes = 0;       // sent and not answered
    let since = 0;         // counts them: an answer asked for before one is not drawn
    let slow = false, slowTimer = null;
    let reading = null, readAgain = false;
    let moves = Promise.resolve();
    let drag = null;
    let closed = false;

    installChromeScrollbarStyles();
    const backdrop = div("position:fixed; inset:0; z-index:10000; background:rgba(7,10,14,0.70); display:flex; align-items:center; justify-content:center;");
    const panel = document.createElement("div");
    panel.style.cssText = `${chromeOverlayPanelCss({ width: "min(760px, 94vw)", maxWidth: "760px", maxHeight: "86vh", padding: "0" })}
        height:min(600px, 86vh); display:flex; flex-direction:column; overflow:hidden; outline:none;`;
    panel.setAttribute("data-sonder-jobs-panel", "1");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", "Jobs");
    panel.tabIndex = -1;
    backdrop.append(panel);

    const header = div(`display:flex; align-items:center; gap:${SPACE.s2}px; flex:0 0 auto; padding:12px ${SPACE.s4}px; border-bottom:1px solid ${THEME.line2};`);
    const heading = div(`flex:0 0 auto; font-size:${TYPE.t14}px; font-weight:${TYPE.fwBold}; color:${THEME.fg0};`);
    heading.textContent = "Jobs";
    const headerButton = (label, title, variant) => {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.title = title;
        setButtonVariant(button, variant);
        return button;
    };
    const pauseButton = headerButton("Pause", "", "secondary");
    const cancelButton = headerButton("Cancel All", "Cancel every job in this list, running and waiting", "danger");
    const closeButton = headerButton("Close", "Close (Esc)", "subtle");
    // In the header, so the rows stay where they are when it comes and goes; where there
    // is little room it scrolls, or a question beside it would make the header a tower.
    const state = div(`flex:1 1 0; min-width:0; max-height:45px; overflow-y:auto; padding:0 ${SPACE.s2}px; font-size:${TYPE.t11}px; color:${THEME.statusPending}; overflow-wrap:anywhere; ${chromeScrollbarCss()}`);
    state.className = CHROME_SCROLLBAR_CLASS;
    state.setAttribute("role", "status");
    const body = div(`flex:1 1 auto; min-height:120px; overflow-y:auto; padding-bottom:${SPACE.s2}px; ${chromeScrollbarCss()}`);
    body.className = CHROME_SCROLLBAR_CLASS;
    const empty = div(`padding:${SPACE.s5}px; text-align:center; font-size:${TYPE.t11}px; color:${THEME.fg2};`);
    const spoken = div(VISUALLY_HIDDEN_CSS);
    spoken.setAttribute("aria-live", "polite");
    // A button that asks stands left of its neighbours: its question grows into the free
    // space and moves nothing under the pointer. Where there is none, it wraps.
    header.append(heading, state, cancelButton, pauseButton, closeButton);
    for (const button of [pauseButton, closeButton]) button.style.flex = "0 0 auto";
    cancelButton.style.flex = "0 1 auto";
    pauseButton.style.minWidth = "6.5em"; // also fits Resume
    panel.append(header, body, spoken);

    function section(name, ...actions) {
        const el = document.createElement("div");
        const head = div(`display:flex; align-items:center; gap:${SPACE.s1}px; min-height:24px; padding:${SPACE.s3}px ${SPACE.s4}px ${SPACE.s1}px;`);
        const label = div(`flex:1 0 auto; font-size:${TYPE.t11}px; font-weight:${TYPE.fwBold}; color:${THEME.fg1};`);
        head.append(label, ...actions);
        const list = document.createElement("div");
        list.setAttribute("role", "list");
        list.setAttribute("aria-label", name);
        el.append(head, list);
        body.append(el);
        return { el, list, rows: new Map(), label: (count) => setText(label, `${name} · ${count}`) };
    }
    const retryAll = smallButton("Run All Again", "Put every failed job that still has its timeline at the end of the line",
        // The latest failure is on top; they run again in the order they failed.
        () => void retry(failedJobs().filter((job) => job.can_retry).map((job) => job.id).reverse()));
    retryAll.style.flex = "0 0 auto";
    const clearFailed = smallButton("Clear Failed", "Remove every failed job from this list", () => {});
    // Stays while jobs wait: between two of them the rows below do not jump.
    const idle = div(`padding:7px ${SPACE.s4}px; min-height:29px; border-top:1px solid ${THEME.line1}; font-size:${TYPE.t11}px; color:${THEME.fg2};`);
    idle.textContent = "Nothing is running.";
    const running = section("Running"), waiting = section("Waiting"), failed = section("Failed", clearFailed, retryAll);
    running.el.append(idle);
    body.append(empty);

    const jobs = () => arr(shown?.jobs);
    const waits = (job) => job.state === "saving" || job.state === "waiting";
    const waitingJobs = () => jobs().filter(waits);
    const failedJobs = () => jobs().filter((job) => job.state === "failed");

    // ── Drawing ──

    const ROWS = {
        running: (id) => createRow({ after: [icon("Cancel this job", () => void cancel([id]))] }),
        run: (id) => createRow({ after: [icon("Cancel this run", () => void cancel([], [id]))] }),
        failed: (id) => {
            const again = smallButton("Run Again", "Put this job at the end of the line", () => void retry([id]));
            const row = createRow({ after: [again, icon("Remove from the list", () => void remove([id]))] });
            row.again = again;
            return row;
        },
        waiting: (id) => {
            const handle = document.createElement("button");
            handle.type = "button";
            handle.textContent = "⋮⋮";
            handle.title = "Drag to move, or press ↑ and ↓";
            handle.style.cssText = `flex:0 0 auto; appearance:none; background:transparent; border:none; border-radius:${RADIUS.r1}px; color:${THEME.fg2}; cursor:grab; font-size:${TYPE.t12}px; line-height:1; padding:3px 4px; touch-action:none; user-select:none;`;
            const next = smallButton("Run Next", "Put this job first in line", () => move(id, 0));
            const row = createRow({ before: handle, after: [next, icon("Remove from the list", () => void remove([id]))] });
            row.handle = handle;
            row.next = next;
            handle.setAttribute("data-job-handle", id);
            handle.addEventListener("pointerdown", (event) => startDrag(id, row, event));
            handle.addEventListener("pointermove", (event) => { if (drag?.id === id) dragTo(event.clientY); });
            handle.addEventListener("pointerup", (event) => { if (drag?.id === id) { dragTo(event.clientY); endDrag(true); } });
            handle.addEventListener("pointercancel", () => { if (drag?.id === id) endDrag(false); });
            handle.addEventListener("lostpointercapture", () => { if (drag?.id === id) endDrag(false); });
            return row;
        },
    };

    function fill(part, entries) {
        const wanted = [];
        for (const { key, kind, words, then } of entries) {
            let row = part.rows.get(key);
            if (!row) part.rows.set(key, row = ROWS[kind](key));
            row.update(words);
            then?.(row);
            wanted.push(row.el);
        }
        const keep = new Set(entries.map((entry) => entry.key));
        for (const [key, row] of [...part.rows]) {
            if (keep.has(key)) continue;
            part.rows.delete(key);
            row.el.remove();
        }
        order(part.list, wanted);
        part.label(entries.length);
        setShown(part.el, entries.length > 0);
    }

    const disable = (button, disabled) => { if (button.disabled !== !!disabled) setButtonDisabled(button, disabled); };

    function draw() {
        if (closed || drag) return;
        const focused = panel.contains(document.activeElement) ? document.activeElement : null;
        const sentence = (job) => jobText(job, { project, timecodeMode: timecodeMode(), detail: job.state === "failed" ? String(detail(job.id) || "") : "" });
        const own = arr(ownRuns());
        const lined = waitingJobs();
        fill(running, [
            ...jobs().filter((job) => job.state === "sent").map((job) => ({ key: job.id, kind: "running", words: sentence(job) })),
            ...own.filter((run) => run.view).map((run) => ({ key: run.id, kind: "run", words: run })),
        ]);
        fill(waiting, [
            ...lined.map((job, index) => ({ key: job.id, kind: "waiting", words: sentence(job), then: (row) => {
                setShown(row.next, index > 0, "inline-block");
                const label = `Move job ${index + 1} of ${lined.length}`;
                if (row.handle.getAttribute("aria-label") !== label) row.handle.setAttribute("aria-label", label);
            } })),
            // A Generate whose edits still save has no jobs yet; they will come last.
            ...own.filter((run) => !run.view).map((run) => ({ key: run.id, kind: "run", words: run })),
        ]);
        fill(failed, failedJobs().map((job) => ({ key: job.id, kind: "failed", words: sentence(job), then: (row) => setShown(row.again, job.can_retry, "inline-block") })));
        const runs = running.rows.size > 0;
        setShown(idle, !runs);
        setShown(running.el, runs || waiting.rows.size > 0);
        // Hidden, it keeps its place: it starts work without asking, so it must not come up
        // under a pointer resting on Clear Failed.
        retryAll.style.visibility = failedJobs().filter((job) => job.can_retry).length > 1 ? "" : "hidden";

        const paused = !!shown?.paused, none = !jobs().length && !own.length;
        sayState();
        setText(pauseButton, paused ? "Resume" : "Pause");
        pauseButton.title = paused ? "Start the first waiting job" : "Start no more jobs. The running one still finishes.";
        disable(pauseButton, !shown?.ok);
        disable(cancelButton, !cancellable());
        // A Generate in the question may be becoming jobs: it still stands for them.
        if (!cancellable() && !cancelConfirm.asked()?.[1].length) cancelConfirm.reset();
        if (!failedJobs().length) clearConfirm.reset();
        setText(empty, shown ? "No jobs. Generate adds them here." : "Reading the jobs…");
        setShown(empty, none && !(shown && !shown.ok) && !(unreachable && !shown));
        keepFocus(focused);
    }

    function sayState() {
        const words = slow ? "ComfyUI hasn't answered yet. Waiting…"
            : unreachable ? "Couldn't read the jobs. Trying again…" : stateText(shown);
        setText(state, words);
        state.style.minWidth = words ? "min(80px, 94vw - 320px)" : "0";
    }

    // The keys stay in the panel when what had the focus moved, hid or went. A button that
    // was just hidden still has it here, and loses it with the next frame.
    function keepFocus(focused) {
        if (!focused) return;
        const usable = panel.contains(focused) && !focused.disabled && focused.getClientRects().length && focused.style.visibility !== "hidden";
        const keep = usable ? focused : panel;
        if (document.activeElement !== keep) keep.focus({ preventScroll: true });
    }

    // ── Reading ──

    /** Resolves when a list asked for from now on was drawn, or could not be. */
    async function read() {
        if (closed) return;
        if (reading) readAgain = true;
        else reading = Promise.resolve().then(readList);
        await reading;
    }

    async function readList() {
        try {
            do {
                readAgain = false;
                const asked = since;
                const result = await client.list();
                if (closed) return;
                // Something changed meanwhile: `settled` or the drop reads again.
                if (asked !== since || changes || drag) continue;
                // Without a usable list the answer still says why (`ok` false, `jobs` []).
                const usable = Array.isArray(result.payload?.jobs);
                unreachable = !usable;
                if (usable) shown = server = result.payload;
                draw();
            } while (readAgain);
        } finally { reading = null; }
    }

    // ── Changing ──

    function begin() {
        changes += 1;
        since += 1;
        window.clearTimeout(slowTimer);
        slowTimer = window.setTimeout(() => { slow = true; sayState(); }, SLOW_MS);
    }
    function settled() {
        changes -= 1;
        since += 1;
        if (changes) return;
        window.clearTimeout(slowTimer);
        if (closed) return;
        if (slow) { slow = false; sayState(); }
        void read();
    }

    function told(result, message) {
        if (result.ok) return true;
        const code = String(result.payload?.code || "");
        // Gone meanwhile (it ended, or another page took it): the new list says so.
        if (code === "jobs_gone" || code === "unknown_run") return false;
        if (code === "job_running") {
            notify({ tier: "info", message: "This job has already started.", detail: "Cancel it under Running.", transient: true, source: "jobs-started" });
            return false;
        }
        notify({ tier: "error", message, detail: result.payload?.error || code || null, source: "jobs-action" });
        return false;
    }

    async function change(action, message) {
        begin();
        try {
            const result = await action();
            told(result, message);
            return result;
        } finally { settled(); }
    }

    const remove = async (ids) => {
        const result = await change(() => client.remove(ids), "Couldn't remove the job.");
        if (result.ok) unsaved(result);
    };

    async function retry(ids) {
        if (!ids.length) return;
        const result = await change(() => client.retry(ids), "Couldn't run the job again.");
        if (!result.ok) return;
        const taken = result.payload.renamed || {};
        if (ids.every((id) => taken[id])) return;
        // Left out for the limit, or gone: another page ran or removed them.
        await read();
        const left = failedJobs().filter((job) => ids.includes(job.id) && !taken[job.id]).length;
        if (left && !closed) notify({ tier: "warning", message: `${plural(left, "job")} couldn't be added.`, detail: "No more jobs can wait right now. They are still under Failed.", source: "jobs-retry" });
    }

    function unsaved(result) {
        if (result.payload?.saved === false) notify({ tier: "warning", message: "Sonder couldn't save that these jobs were removed.",
            detail: "They may come back after a restart. They wait for Resume then.", source: "jobs-unsaved" });
    }

    // Exactly these. The jobs first, so none of them starts when a run ends.
    async function cancel(ids, runIds = []) {
        begin();
        try {
            if (ids.length) {
                const result = await client.cancel(ids);
                if (told(result, "Couldn't cancel the jobs.")) unsaved(result);
            }
            for (const id of runIds) {
                const result = await cancelRun(id);
                if (told(result, "Couldn't cancel the run.")) unsaved(result);
            }
        } finally { settled(); }
    }

    /** A button that asks once, in its own words, before `go(what)`. */
    function confirming(button, label, question, go) {
        let asked = null, askedAt = 0, timer = null;
        function reset() {
            window.clearTimeout(timer);
            asked = null;
            setText(button, label);
        }
        button.addEventListener("click", () => {
            if (!asked) {
                asked = question();
                askedAt = Date.now();
                setText(button, asked.text);
                timer = window.setTimeout(reset, CONFIRM_MS);
            } else if (Date.now() - askedAt >= CONFIRM_GUARD_MS) {
                const { what } = asked;
                reset();
                void go(what);
            }
        });
        return { reset, asked: () => asked?.what };
    }
    const cancelled = () => ({ jobs: jobs().filter((job) => job.state !== "failed"), runs: arr(ownRuns()) });
    const cancellable = () => { const what = cancelled(); return what.jobs.length + what.runs.length > 0; };
    const cancelConfirm = confirming(cancelButton, "Cancel All", () => {
        const what = cancelled();
        return { text: cancelQuestion(what.jobs, what.runs, project), what: [what.jobs.map((job) => job.id), what.runs.map((run) => run.id)] };
    }, ([ids, runIds]) => cancel(ids, runIds));
    const clearConfirm = confirming(clearFailed, "Clear Failed", () => {
        const ids = failedJobs().map((job) => job.id);
        return { text: `Remove ${plural(ids.length, "failed job")}? Click again.`, what: ids };
    }, remove);

    let switching = false;
    pauseButton.addEventListener("click", async () => {
        if (switching) return;
        switching = true;
        const paused = !!shown?.paused;
        await change(paused ? client.resume : client.pause, paused ? "Couldn't resume the jobs." : "Couldn't pause the jobs.");
        switching = false;
    });

    // ── Moving ──

    const line = (list) => arr(list?.jobs).filter(waits).map((job) => job.id);

    /** `list` with its waiting jobs in the order of `ids`; the others stand around them. */
    function inOrder(list, ids) {
        const byId = new Map(list.jobs.map((job) => [job.id, job])), others = list.jobs.filter((job) => !waits(job));
        return { ...list, jobs: [...others.filter((job) => job.state === "sent"), ...ids.map((id) => byId.get(id)),
            ...others.filter((job) => job.state !== "sent")] };
    }

    function move(id, index) {
        const request = moveRequest(line(shown), id, index);
        if (!request) return false;
        shown = inOrder(shown, request.ids);
        draw();
        setText(spoken, `Job ${request.ids.indexOf(id) + 1} of ${request.ids.length}`);
        begin();
        // One after the other, in the order they were made.
        moves = moves.then(async () => {
            try {
                const result = await client.move(id, request.before);
                if (result.ok) {
                    // What a later refusal goes back to.
                    const ids = line(server).filter((other) => other !== id), at = ids.indexOf(request.before);
                    const done = moveRequest(line(server), id, at < 0 ? ids.length : at);
                    if (done) server = inOrder(server, done.ids);
                    return;
                }
                told(result, "Couldn't move the job.");
                shown = server;
                draw();
            } finally { settled(); }
        });
        return true;
    }

    function mark(row, edge) {
        if (drag.marked && drag.marked !== row) drag.marked.el.style.boxShadow = "";
        drag.marked = row;
        if (row) row.el.style.boxShadow = `inset 0 ${edge}px 0 ${THEME.accent}`;
    }

    function startDrag(id, row, event) {
        if (event.button || drag || waitingJobs().length < 2) return;
        // No text selection; the handle has the focus for the keys all the same.
        event.preventDefault();
        row.handle.focus({ preventScroll: true });
        // The pointer is gone already: nothing would ever end this drag.
        try { row.handle.setPointerCapture?.(event.pointerId); } catch (_) { return; }
        drag = { id, row, y: event.clientY, index: null, marked: null, timer: window.setInterval(scrollAtEdge, 30) };
        row.el.style.opacity = "0.45";
        row.handle.style.cursor = "grabbing";
    }

    function dragTo(y) {
        drag.y = y;
        const ids = line(shown), from = ids.indexOf(drag.id);
        const others = ids.filter((id) => id !== drag.id).map((id) => waiting.rows.get(id));
        drag.index = dropIndex(others.map((row) => row.el.getBoundingClientRect()), y);
        if (drag.index === from) mark(null);
        else if (drag.index < others.length) mark(others[drag.index], 2);
        else mark(others[others.length - 1], -2);
    }

    function scrollAtEdge() {
        const box = body.getBoundingClientRect(), before = body.scrollTop;
        if (drag.y < box.top + SCROLL_EDGE) body.scrollTop -= SCROLL_STEP;
        else if (drag.y > box.top + box.height - SCROLL_EDGE) body.scrollTop += SCROLL_STEP;
        if (body.scrollTop !== before) dragTo(drag.y);
    }

    function endDrag(drop) {
        const { id, row, index, timer } = drag;
        mark(null);
        window.clearInterval(timer);
        drag = null;
        row.el.style.opacity = "";
        row.handle.style.cursor = "grab";
        since += 1;
        const moved = drop && index != null && move(id, index);
        if (!moved && !changes) { draw(); void read(); }
    }

    // ── Life ──

    /** Tab goes round inside the panel: the buttons under it still work. */
    function keepTabInside(backwards) {
        const stops = [...panel.querySelectorAll("button")].filter((button) => !button.disabled && button.getClientRects().length);
        const at = stops.indexOf(document.activeElement);
        const edge = backwards ? at <= 0 : at === stops.length - 1 || !panel.contains(document.activeElement);
        if (!edge || !stops.length) return PRESERVE_DEFAULT;
        stops.at(backwards ? -1 : 0).focus();
        return true;
    }

    const unregister = register({
        id: "jobs-panel",
        priority: PRIORITY.OVERLAY,
        keydown: (event) => {
            if (event.isComposing || event.keyCode === 229) return false;
            if (event.key === "Escape") {
                if (drag) endDrag(false);
                else close();
                return true;
            }
            // A held key presses a button once: it must not answer a question it asked.
            if (event.repeat && (event.key === "Enter" || event.key === " ")) return true;
            if (event.key === "Tab") return keepTabInside(event.shiftKey);
            const chord = event.ctrlKey || event.metaKey;
            const id = event.target?.getAttribute?.("data-job-handle");
            const step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
            if (id && step && !chord && !event.altKey) {
                if (!drag) {
                    move(id, waitingJobs().findIndex((job) => job.id === id) + step);
                    event.target.scrollIntoView?.({ block: "nearest" });
                }
                return true;
            }
            // Tab, Enter, scrolling and copying work as in any page. The timeline under the
            // panel gets no key, and the chords it owns do not reach the browser either.
            return chord && ["z", "y", "s", "o"].includes(String(event.key).toLowerCase()) ? true : PRESERVE_DEFAULT;
        },
    });
    closeButton.addEventListener("click", () => close());
    backdrop.addEventListener("mousedown", (event) => { if (event.target === backdrop) close(); });
    const timer = window.setInterval(() => { if (!document.hidden) void read(); }, READ_EVERY_MS);

    function close() {
        if (closed) return;
        if (drag) endDrag(false);
        closed = true;
        cancelConfirm.reset();
        clearConfirm.reset();
        unregister();
        window.clearInterval(timer);
        window.clearTimeout(slowTimer);
        const inside = panel.contains(document.activeElement);
        backdrop.remove();
        onClose?.();
        if (inside && focusedBefore?.isConnected && focusedBefore !== document.body) focusedBefore.focus({ preventScroll: true });
    }

    document.body.append(backdrop);
    panel.focus({ preventScroll: true });
    draw();
    void read();
    return {
        /** The page's runs changed, or the list may have (`revision`, of the App's status). */
        update(revision = null) {
            draw();
            if (revision === null || revision !== server?.revision) void read();
        },
        close,
    };
}
