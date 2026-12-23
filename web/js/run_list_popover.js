// The Runs list: what is running, what waits, and the last results
// (plans/feature-break-c-2026-12.md, Phase 3).
//
// One per page, built when opened and gone when closed. It reads `run_log.js` and
// words nothing itself. The pill, the run card and the canvas chip open it.

import { formatProgress } from "./editor_notifications.js";
import { TOAST_GAP, TOAST_Z, copyText, elapsedText, flashCopied, keepFocusOnPointer, setShown, setText, tierAccent } from "./editor_toast_view.js";
import { FONT, RADIUS, THEME, TYPE, chromeButtonCss } from "./editor_theme.js";
import { PRESERVE_DEFAULT, PRIORITY, register } from "./keyboard_ownership.js";
import { runLog } from "./run_log.js";
import { runStatus } from "./run_status_view.js";

const WIDTH = 340;
const MAX_HEIGHT = 480;
const MIN_HEIGHT = 120;
const EDGE = 8;

let openList = null; // { opener, close }
let openJobs = null; // the Sonder App's Jobs panel, where there is one

/** `fn(opener)` shows the jobs behind the "N jobs waiting" line; null when it goes. */
export function setJobsOpener(fn) { openJobs = fn; }

// One formatter for all rows: making one is what costs, and a full job list has hundreds.
const TIME = new Intl.DateTimeFormat([], { hour: "2-digit", minute: "2-digit" });

/** "14:32", with the date once that is not today. */
export function endedText(at, now = Date.now()) {
    const ended = new Date(at);
    const time = TIME.format(ended);
    return ended.toDateString() === new Date(now).toDateString()
        ? time : `${ended.toLocaleDateString([], { month: "short", day: "numeric" })}, ${time}`;
}

/** Marks a button as one that opens the list. */
export function markRunsButton(button) {
    button.setAttribute("aria-haspopup", "dialog");
    button.setAttribute("aria-expanded", String(openList?.opener === button));
}

/** The runs left in another workflow, as one line; "" for none. */
export const elsewhereText = (count) => (count > 0 ? `${count} run${count === 1 ? "" : "s"} went on in another workflow` : "");

/** The Sonder App's waiting jobs, as one line; "" for none. */
export const waitingJobsText = (count) => (count > 0 ? `${count} job${count === 1 ? "" : "s"} waiting` : "");

export function closeRunList() { openList?.close(); }

/**
 * Opens the list beside `anchor`, or closes it when `opener` opened it. A
 * keyboard click (`event.detail` 0) moves the focus into it.
 */
export function toggleRunList(opener, { anchor = opener, event = null, status = runStatus(), log = runLog() } = {}) {
    const again = openList?.opener === opener;
    closeRunList();
    if (!again) openList = mountRunList(opener, { anchor, status, log, takeFocus: event?.detail === 0 });
}

function createRow() {
    const el = document.createElement("div");
    el.setAttribute("role", "listitem");
    el.style.cssText = `position:relative; padding:7px 12px; border-top:1px solid ${THEME.line1};`;
    const head = document.createElement("div");
    head.style.cssText = `display:flex; align-items:baseline; gap:7px;`;
    const dot = document.createElement("span");
    dot.style.cssText = `width:6px; height:6px; border-radius:999px; flex:0 0 auto; align-self:center;`;
    const title = document.createElement("span");
    title.style.cssText = `flex:1 1 auto; min-width:0; font-size:${TYPE.t11}px; font-weight:${TYPE.fwMed}; color:${THEME.fg0}; overflow-wrap:anywhere;`;
    const time = document.createElement("span");
    time.style.cssText = `flex:0 0 auto; font-size:${TYPE.t10}px; font-variant-numeric:tabular-nums; color:${THEME.fg2};`;
    head.append(dot, title, time);
    // A long error scrolls in its own row, so the other results stay near.
    const lines = document.createElement("div");
    lines.style.cssText = `margin:2px 0 0 13px; max-height:120px; overflow-y:auto; font-size:${TYPE.t10}px; color:${THEME.fg2}; overflow-wrap:anywhere; white-space:pre-line;`;
    el.append(head, lines);
    el.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        copyText([title.textContent, lines.textContent].filter(Boolean).join("\n"));
        flashCopied(el);
    });
    let current = null;
    const tick = () => {
        setText(time, current.endedAt ? endedText(current.endedAt)
            : [formatProgress(current.progress), current.startedAt ? elapsedText(current) : ""].filter(Boolean).join(" · "));
    };
    return {
        el,
        tick,
        update(entry, waits) {
            current = entry;
            const colour = waits ? THEME.fg3 : tierAccent(entry.tier || "progress");
            if (dot.style.background !== colour) dot.style.background = colour;
            setText(title, entry.title);
            setText(lines, entry.lines.join("\n"));
            setShown(lines, entry.lines.length > 0);
            tick();
        },
    };
}

function mountRunList(opener, { anchor, status, log, takeFocus }) {
    const el = document.createElement("div");
    el.setAttribute("data-sonder-run-list", "1");
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-label", "Runs");
    el.style.cssText = `
        position: fixed;
        z-index: ${TOAST_Z + 1};
        box-sizing: border-box;
        width: ${WIDTH}px;
        max-width: calc(100vw - ${EDGE * 2}px);
        display: flex;
        flex-direction: column;
        background: ${THEME.bg2};
        border: 1px solid ${THEME.line2};
        border-radius: ${RADIUS.r3}px;
        box-shadow: 0 12px 28px rgba(0, 0, 0, 0.42);
        font-family: ${FONT.sans};
        color: ${THEME.fg1};
        overflow: hidden;
    `;
    keepFocusOnPointer(el);
    const header = document.createElement("div");
    header.style.cssText = `display:flex; align-items:center; gap:8px; flex:0 0 auto; min-height:24px; padding:6px 8px 6px 12px;`;
    const heading = document.createElement("span");
    heading.style.cssText = `flex:1 1 auto; font-size:${TYPE.t12}px; font-weight:${TYPE.fwBold}; color:${THEME.fg0};`;
    heading.textContent = "Runs";
    const cardButton = document.createElement("button");
    cardButton.type = "button";
    cardButton.style.cssText = chromeButtonCss({ variant: "muted", padding: "3px 9px", fontSize: `${TYPE.t10}px` });
    cardButton.addEventListener("click", () => leave(() => status.toggleCard()));
    header.append(heading, cardButton);
    const list = document.createElement("div");
    list.setAttribute("role", "list");
    list.tabIndex = -1;
    list.style.cssText = `flex:1 1 auto; min-height:0; overflow-y:auto; outline:none;`;
    const countLine = () => {
        const line = document.createElement("div");
        line.setAttribute("role", "listitem");
        line.style.cssText = `padding:7px 12px; border-top:1px solid ${THEME.line1}; font-size:${TYPE.t10}px; color:${THEME.fg2};`;
        list.append(line);
        return line;
    };
    const jobs = countLine();
    jobs.style.cssText += "display:flex; align-items:center; justify-content:space-between; gap:8px;";
    const jobsLabel = document.createElement("span");
    const jobsButton = document.createElement("button");
    jobsButton.type = "button";
    jobsButton.textContent = "Open Jobs";
    jobsButton.style.cssText = chromeButtonCss({ variant: "muted", padding: "3px 9px", fontSize: `${TYPE.t10}px` });
    jobsButton.addEventListener("click", () => { const show = openJobs; close(); show?.(opener); });
    jobs.append(jobsLabel, jobsButton);
    const elsewhere = countLine();
    el.append(header, list);

    const rows = new Map(); // key -> row
    let surface = null;

    function draw({ active, elsewhere: away, results, waiting }) {
        const order = [];
        const show = (entry, waits) => {
            let row = rows.get(entry.key);
            if (!row) rows.set(entry.key, row = createRow());
            row.update(entry, waits);
            order.push(row.el);
        };
        for (const [index, entry] of active.entries()) show(entry, index > 0 && !entry.startedAt);
        setShown(jobs, waiting > 0, "flex");
        setText(jobsLabel, waitingJobsText(waiting));
        setShown(jobsButton, !!openJobs, "inline-block");
        order.push(jobs);
        setShown(elsewhere, away > 0);
        setText(elsewhere, elsewhereText(away));
        order.push(elsewhere);
        for (const entry of results) show(entry, false);
        for (const [key, row] of [...rows]) {
            if (order.includes(row.el)) continue;
            rows.delete(key);
            row.el.remove();
        }
        // An element already in place is not moved, so the scroll stays where it is.
        let next = list.firstChild;
        for (const row of order) {
            if (row === next) next = next.nextSibling;
            else list.insertBefore(row, next);
        }
    }

    // On the side of the anchor with more room, its right edge on the anchor's. In a
    // window too low for either side, over the anchor.
    function place() {
        const width = document.documentElement?.clientWidth || window.innerWidth;
        const height = document.documentElement?.clientHeight || window.innerHeight;
        const at = anchor.getBoundingClientRect();
        const below = height - at.top - at.height, above = at.top;
        const under = below >= above;
        const own = Math.min(WIDTH, width - EDGE * 2);
        el.style.left = `${Math.max(EDGE, Math.min(at.left + at.width - own, width - own - EDGE))}px`;
        const room = Math.max(below, above) - TOAST_GAP - EDGE;
        const over = room < MIN_HEIGHT;
        el.style.top = over ? `${EDGE}px` : under ? `${at.top + at.height + TOAST_GAP}px` : "auto";
        el.style.bottom = over || under ? "auto" : `${height - at.top + TOAST_GAP}px`;
        el.style.maxHeight = `${Math.min(MAX_HEIGHT, over ? height - EDGE * 2 : room)}px`;
    }

    // The opener's own click closes it; a press anywhere else does here.
    const onPress = (event) => { if (!el.contains(event.target) && !opener.contains(event.target)) close(); };
    const unregister = register({
        id: "run-list",
        priority: PRIORITY.OVERLAY,
        keydown: (event) => {
            const inside = el.contains(event.target);
            if (event.isComposing || event.keyCode === 229) return false;
            // Scrolling and Tab stay the list's; the timeline under it gets nothing.
            if (event.key !== "Escape") return inside ? PRESERVE_DEFAULT : false;
            leave();
            return true;
        },
    });
    const timer = window.setInterval(() => { for (const row of rows.values()) row.tick(); }, 1000);
    const stopLog = log.subscribe(draw);
    let closed = false;

    function close() {
        if (closed) return;
        closed = true;
        openList = null;
        stopLog();
        stopStatus?.();
        unregister();
        window.clearInterval(timer);
        window.removeEventListener("pointerdown", onPress, true);
        window.removeEventListener("resize", close);
        opener.setAttribute("aria-expanded", "false");
        el.remove();
    }

    // Closed from the list itself: the focus, if it was inside, goes back to the
    // opener. Not to one that is out of sight, as after the card has gone.
    function leave(then = null) {
        const inside = el.contains(document.activeElement);
        close();
        then?.();
        if (inside && opener.getClientRects().length) opener.focus({ preventScroll: true });
    }

    draw(log.state());
    place();
    document.body.append(el);
    opener.setAttribute("aria-expanded", "true");
    window.addEventListener("pointerdown", onPress, true);
    window.addEventListener("resize", close);
    let stopStatus = null;
    stopStatus = status.subscribe(({ surface: now, hasRuns, live, card }) => {
        // The editor opened or closed around it, or runs are not shown any more.
        if ((surface && surface !== now) || !hasRuns) { close(); return; }
        surface = now;
        if (!live && document.activeElement === cardButton) list.focus({ preventScroll: true });
        setShown(cardButton, live, "inline-block");
        setText(cardButton, card?.tier === "progress" ? "Hide Card" : "Show Card");
    });
    if (closed) stopStatus();
    else if (takeFocus) (cardButton.style.display === "none" ? list : cardButton).focus({ preventScroll: true });
    return closed ? null : { opener, close };
}
