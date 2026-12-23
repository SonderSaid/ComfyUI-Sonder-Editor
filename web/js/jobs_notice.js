// What the Sonder App says about its jobs beside their runs: why they are paused, what
// waits from before a restart, and what the list itself has to report. Toasts, or in the
// Launcher bars; the runs' card and receipts are `run_feedback_notice.js`'s.

import { JOBS_PAUSED } from "./run_feedback_notice.js";

const jobsText = (count) => `${count} job${count === 1 ? "" : "s"}`;

/**
 * @param {object} args
 * @param {Function} args.notify    editor_notifications.notify
 * @param {object} args.client      `jobs_client.js`
 * @param {Function} [args.show]      `notify` for what stands as long as it is true: returns
 *                                    the same handle. What an action answered goes to `notify`.
 * @param {Function} [args.openJobs]  shows the Jobs panel; adds **Open Jobs** to a pause
 * @param {Function} [args.othersText] (count) => what else Resume starts, "" for nothing
 */
export function createJobsNotice({ notify, client, show = notify, openJobs = null,
    othersText = (count) => `${jobsText(count)} of other pages and projects will start too.` }) {
    const shown = new Map(); // source -> { key, text, handle }
    let restarted = 0; // the page's jobs still waiting from before a restart
    let opened = false; // whether the page has read the jobs once

    async function send(action, failed) {
        const result = await action();
        if (!result.ok) notify({ tier: "error", message: failed, detail: result.payload?.error || null, source: "jobs-action" });
    }
    const resume = { label: "Resume", variant: "active", fn: () => send(client.resume, "Couldn't resume the jobs.") };
    const ways = openJobs ? [resume, { label: "Open Jobs", fn: () => openJobs() }] : [resume];

    // One toast per source for as long as `key` stands; closed by the user, it stays closed.
    function keep(source, key, item) {
        const before = shown.get(source), text = item ? `${item.message}\n${item.detail || ""}` : "";
        if (item && before?.key === key) {
            if (before.text !== text && before.handle.alive()) before.handle.update({ message: item.message, detail: item.detail || null });
            before.text = text;
            return;
        }
        shown.delete(source);
        before?.handle.dismiss();
        if (item) shown.set(source, { key, text, handle: show({ ...item, source }) });
    }

    const others = (jobs) => (jobs.others > 0 ? othersText(jobs.others) : "");

    // Only jobs from before the restart are told as such. Others matter to a page that
    // opens on them; one that adds them to the paused list is told so by `added`.
    function restartItem(jobs, opening) {
        if (!restarted && (shown.has("jobs-added") || !(opening || shown.has("jobs-restart")))) return null;
        return {
            tier: "warning", detail: others(jobs) || null, actions: ways,
            message: restarted ? `${jobsText(restarted)} ${restarted === 1 ? "is" : "are"} waiting from before the restart` : "Jobs are paused since the restart",
        };
    }

    return {
        /** The ``jobs`` of the App's status. */
        apply(jobs) {
            const waiting = Number(jobs?.waiting) || 0, by = waiting ? jobs.paused?.by || "" : "";
            const opening = !opened;
            opened = opened || !!jobs;
            restarted = Number(jobs?.restarted) || 0;
            if (!by) keep("jobs-added", "", null);
            keep("jobs-paused", by === "sonder" ? jobs.paused.code : "", by === "sonder" ? {
                tier: "error", message: JOBS_PAUSED, detail: [jobs.paused.text, others(jobs)].filter(Boolean).join("\n"), actions: ways,
            } : null);
            keep("jobs-restart", "restart", by === "restart" ? restartItem(jobs, opening) : null);
            const notice = jobs?.notice || null;
            keep("jobs-notice", notice?.code || "", notice ? {
                tier: "warning", message: notice.text,
                actions: [{ label: "Dismiss", fn: () => send(client.dismissNotice, "Couldn't dismiss the notice.") }],
            } : null);
        },
        /** A Generate whose jobs wait because the list is paused. */
        added(paused) {
            keep("jobs-added", "", null);
            if (!restarted) keep("jobs-restart", "", null);
            keep("jobs-added", "added", { tier: "warning", message: "Added. Jobs are paused.", detail: paused?.text || null, actions: [resume] });
        },
        destroy() {
            for (const { handle } of shown.values()) handle.dismiss();
            shown.clear();
        },
    };
}
