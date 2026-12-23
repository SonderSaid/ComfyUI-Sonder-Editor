// The browser tab's title on Mount in Tab and Sonder App pages: the run's progress
// before the page's own name (plans/feature-break-c-2026-12.md, Phase 4).
//
// The only writer of `document.title` on those pages; the canvas title is ComfyUI's.
// It words nothing: the run's line and result come from `run_log.js`.

import { formatProgress } from "./editor_notifications.js";
import { runLog } from "./run_log.js";
import { runStatus } from "./run_status_view.js";

const WRITE_EVERY_MS = 1000;

export function createPageTitle({ doc = document, log = runLog(), status = runStatus() } = {}) {
    let base = doc.title;
    let shown = true;         // false in Run Status "Off"
    let newest = log.state().results[0] || null;
    let ended = null;         // a result that came while the tab was hidden, until it is seen
    let written = "";
    let writtenAt = 0;
    let timer = null;

    function text() {
        const run = shown ? log.state().active[0] : null;
        if (run) return [formatProgress(run.progress), run.title].filter(Boolean).join(" ");
        return shown && ended ? ended.title : "";
    }

    function write() {
        clearTimeout(timer);
        timer = null;
        const lead = text();
        const next = lead ? `${lead} · ${base}` : base;
        writtenAt = Date.now();
        if (next === written) return;
        written = next;
        doc.title = next;
    }

    // A hidden tab's timers can come late; the run's own updates then write it.
    function refresh() {
        const wait = writtenAt + WRITE_EVERY_MS - Date.now();
        if (wait <= 0) write();
        else if (timer == null) timer = setTimeout(write, wait);
    }

    const stopLog = log.subscribe(({ active, results, more }) => {
        const result = results[0] || null;
        const over = result !== newest;
        newest = result;
        if (over) ended = doc.visibilityState === "hidden" ? newest : null;
        // Between two jobs of one batch the title waits for the next one, instead of
        // going back to the page's name for a moment.
        if (more && !active.length) return;
        if (over || !active.length) write();
        else refresh();
    });
    const stopStatus = status.subscribe(({ mode }) => {
        if (shown === (mode !== "off")) return;
        shown = !shown;
        write();
    });
    const onSeen = () => {
        if (doc.visibilityState === "hidden" || !ended) return;
        ended = null;
        write();
    };
    doc.addEventListener("visibilitychange", onSeen);

    return {
        /** The page's own name. */
        setBase(next) { base = String(next || ""); write(); },
        destroy() {
            stopLog();
            stopStatus();
            clearTimeout(timer);
            doc.removeEventListener("visibilitychange", onSeen);
        },
    };
}

let page = null;

/** This page's title, made on first use. */
export function pageTitle() {
    return page || (page = createPageTitle());
}
