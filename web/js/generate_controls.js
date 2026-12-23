// Generate ×N and the Jobs button for an editor whose host runs the workflow itself
// (Sonder App / SDK mode). The canvas modes keep ComfyUI's own Run; this is SDK
// mode's substitute, drawn with the existing chrome: a toolbar button and toasts.
// A run's notification and receipt are the shared ones every host shows
// (run_feedback_notice.js): the App's runs give their state and outcome, and the
// server's run records add the stage, count and receipt.
//
// Module contract: the host (`generationHost`) owns state and networking —
// `subscribe(fn)`, `activeRuns()`, `generate(count, opts)`, `cancelRun(id)`, `jobs`
// (`jobs_client.js`), `projectId`, and optionally `subscribeRunFeedback(fn)`,
// `refreshStatus()`, `details`. A Generate's takes are jobs of the server's list, sent to ComfyUI one at a
// time: a status names this page's waiting ones in `jobs`, beside its `runs`.
// This module owns the DOM and listeners, the Jobs panel (`jobs_panel.js`) included, and
// returns `destroy()`.

import {
    notify,
    notifyError,
    notifyInfo,
    notifySuccess,
    notifyWarning,
} from "./editor_notifications.js";
import { keepFocusOnPointer } from "./editor_toast_view.js";
import { EDITOR_COLORS as COLORS, FONT, THEME, TYPE, setButtonDisabled } from "./editor_theme.js";
import { createJobsNotice } from "./jobs_notice.js";
import { mountJobsPanel } from "./jobs_panel.js";
import { createRunFeedbackDriver } from "./run_feedback_notice.js";
import { setJobsOpener } from "./run_list_popover.js";
import { runLog } from "./run_log.js";

export const GENERATE_MAX_COUNT = 8;

const UNFINISHED_STATES = new Set(["submitting", "unconfirmed", "queued", "running", "finishing"]);

export function clampGenerateCount(value) {
    return Math.max(1, Math.min(GENERATE_MAX_COUNT, Math.round(Number(value) || 1)));
}

// Pure: what the Jobs button says, for the ``jobs`` of a status: every project's.
export function jobsButtonState(jobs) {
    const total = Number(jobs?.total) || 0, failed = Number(jobs?.failed) || 0, paused = !!jobs?.paused;
    const count = total ? `${total} job${total === 1 ? "" : "s"} running or waiting` : "No jobs running or waiting";
    return {
        label: paused ? "Jobs · Paused" : total ? `Jobs · ${total}` : "Jobs",
        paused,
        title: jobs && jobs.ok === false && jobs.text ? jobs.text
            : [count, failed ? `${failed} failed` : "", paused ? "paused" : ""].filter(Boolean).join(", "),
    };
}

// Pure: the page's own unfinished runs that are no job of the list, for the Jobs panel: a
// View pane's own run, and a Generate that still waits for edits and has no jobs yet.
// `entries` are the run log's, which words them.
export function runsBesideJobs(runs, entries) {
    return (runs || []).filter((run) => UNFINISHED_STATES.has(String(run?.state || "")) && !run.app_job_id).map((run) => {
        const view = run.purpose === "branch";
        const entry = (entries || []).find(({ key }) => key === run.run_id);
        return {
            id: run.run_id, view, title: view ? "View run" : "Generate",
            lines: entry ? entry.lines : [run.template_name].filter(Boolean),
            note: run.canceling ? "Canceling…" : entry?.title || "", tone: THEME.fg1,
        };
    });
}

// Pure: the notification for a Generate request the server refused, or null when
// nothing needs saying. Its takes are added together or not at all.
export function generateResultNotice(result) {
    if (result?.ok) return null;
    const payload = result?.payload || {};
    const code = String(payload.code || "");
    const lines = (Array.isArray(payload.problems) ? payload.problems : []).filter(p => typeof p === "string" && p).join("\n") || null;
    // ComfyUI's own check, worded per setting by the server.
    if (code === "submit_invalid") return { tier: "error", message: "ComfyUI can't run these settings.", detail: lines };
    if (code === "not_owner" || code === "session_ended") return null; // the page blocker says it
    if (code === "canceled_before_submit") return { tier: "info", message: "Canceled before it was sent." };
    // An edit made before the click was not saved (Run cutoff Part 1.4): the
    // server's sentence names it and says nothing was generated.
    if (code === "controls_not_saved" || code === "edits_not_saved" || code === "edits_not_sealed") {
        return { tier: "warning", message: typeof payload.error === "string" && payload.error
            ? payload.error : "An edit made before this Generate was not saved, so nothing was generated." };
    }
    if (code === "generate_refused") {
        return { tier: "error", message: "This workflow can't generate yet.", detail: lines };
    }
    if (code === "missing_nodes") {
        return { tier: "error", message: "This workflow needs nodes that aren't installed.", detail: payload.error || null };
    }
    if (code === "sdk_not_installed") {
        return {
            tier: "error",
            message: "The Sonder App packages are not installed.",
            detail: "Install them from the editor: Settings → Sonder App.",
        };
    }
    if (code === "sdk_uninstalling") {
        return { tier: "warning", message: "The Sonder App packages are being removed.", detail: "Generate is unavailable until they are installed again." };
    }
    // The Sonder App switched workflows between the click and the server.
    if (code === "workflow_changed" || code === "workflow_switching") {
        return { tier: "warning", message: "The workflow changed before this Generate was sent.", detail: "Nothing was generated. Generate again on the workflow now shown." };
    }
    if (code === "jobs_full" || code === "jobs_clear_failed") {
        return { tier: "warning", message: "The job list is full.", detail: payload.error || null };
    }
    if (code === "seeds_not_saved" || code.startsWith("jobs_")) {
        return { tier: "error", message: "Generate isn't possible right now.", detail: payload.error || null };
    }
    if (code === "network") {
        return { tier: "error", message: "Couldn't reach ComfyUI to generate.", detail: payload.error || null };
    }
    return { tier: "error", message: "Generate didn't start.", detail: payload.error || code || null };
}

function notifyTier(notice, opts = {}) {
    if (!notice) return;
    const extra = { detail: notice.detail ?? null, source: notice.source || opts.source || "sdk-generate-request" };
    if (notice.tier === "success") notifySuccess(notice.message, extra);
    else if (notice.tier === "info") notifyInfo(notice.message, extra);
    else if (notice.tier === "warning") notifyWarning(notice.message, extra);
    else notifyError(notice.message, extra);
}

/**
 * @param {object} args
 * @param {object} args.host               generationHost
 * @param {Function} args.makeButton       top-chrome button factory (text, title, options, extraCss)
 * @param {Function} args.setVariant       (button, variant) restyles a button
 * @param {Function} args.makeStepButtons  top-chrome step factory (title, onStep(direction))
 * @param {object} args.buttonOptions      top-chrome BUTTON_OPTIONS
 * @param {Function} [args.renderCacheMaxBytes] current render-cache budget
 * @param {Function} [args.timecodeMode] "frames" | "timecode", for run receipts
 * @param {Function} [args.scene] () => { id, name } of the scene on screen, for the jobs' rows
 */
export function createGenerateControls({
    host,
    makeButton,
    setVariant,
    makeStepButtons,
    buttonOptions,
    renderCacheMaxBytes = () => 0,
    timecodeMode = () => "frames",
    scene = () => null,
}) {
    let count = 1;
    let submitting = false;
    let destroyed = false;
    let latestRuns = [];
    let latestJobs = null;
    let panel = null;
    let primed = false;
    const jobsNotice = host.jobs ? createJobsNotice({ notify, client: host.jobs }) : null;
    // The App's runs drive the shared notice; a record joins its run by prompt
    // id, so any record with App run ids is kept (the driver shows only this
    // session's runs).
    const feedback = createRunFeedbackDriver({
        page: "app",
        app: true,
        notify,
        log: runLog(),
        timecodeMode,
        ownerMatch: (record) => Array.isArray(record?.run_ids) && record.run_ids.length > 0,
        // A failed take's detail arrives only on an owner-gated read.
        failureDetail: async (run) => {
            await Promise.resolve(host.refreshStatus?.()).catch(() => {});
            return host.details?.get(run.run_id) || "";
        },
    });
    const unsubscribeFeedback = host.subscribeRunFeedback?.((message) => {
        if (destroyed) return;
        if (message?.record) feedback.applyRecord(message.record);
        else if (message?.read) feedback.applyRead(message.read);
    }) || (() => {});

    const element = document.createElement("span");
    element.dataset.sonderGenerate = "true";
    element.style.cssText = "display:inline-flex;align-items:center;gap:3px;white-space:nowrap;flex:0 0 auto;";

    const button = makeButton("Generate", "", buttonOptions.primary, "white-space:nowrap;");
    button.type = "button";
    setVariant(button, "primary");
    const jobsButton = makeButton("", "", buttonOptions.secondary, "white-space:nowrap;");
    jobsButton.type = "button";
    setVariant(jobsButton, "secondary");
    // Wide enough for its longest text, so the buttons beside it never move.
    jobsButton.style.minWidth = "96px";
    jobsButton.style.textAlign = "center";
    jobsButton.setAttribute("aria-haspopup", "dialog");
    keepFocusOnPointer(jobsButton);
    // In an element of its own: the button's hover rewrites the button's colour.
    const jobsLabel = document.createElement("span");
    jobsButton.append(jobsLabel);

    const countLabel = document.createElement("span");
    countLabel.style.cssText = `
        color: ${COLORS.textSecondary};
        font-family: ${FONT.sans};
        font-size: ${TYPE.t11}px;
        min-width: 18px;
        text-align: right;
        font-variant-numeric: tabular-nums;
    `;
    const steps = makeStepButtons("Takes per Generate", (direction) => {
        count = clampGenerateCount(count + (direction === "up" ? 1 : -1));
        render();
    });
    const countGroup = document.createElement("span");
    countGroup.style.cssText = "display:inline-flex;align-items:center;gap:2px;flex:0 0 auto;";
    countGroup.title = `Takes per Generate (1–${GENERATE_MAX_COUNT})`;
    countGroup.append(countLabel, steps);
    countGroup.addEventListener("wheel", (event) => {
        event.preventDefault();
        event.stopPropagation();
        count = clampGenerateCount(count + (event.deltaY < 0 ? 1 : -1));
        render();
    }, { passive: false });
    element.append(button, countGroup, jobsButton);

    function render() {
        if (destroyed) return;
        countLabel.textContent = `×${count}`;
        button.textContent = submitting ? "Sending…" : "Generate";
        // A Sonder App workflow switch in flight: the click would land on neither.
        setButtonDisabled(button, submitting || !!host.switching);
        const takes = count === 1 ? "one take" : `${count} takes`;
        button.title = submitting ? "Adding the takes to the jobs"
            : `Run this workflow for ${takes} of the current selection`;
        const jobs = jobsButtonState(latestJobs);
        jobsLabel.textContent = jobs.label;
        jobsLabel.style.color = jobs.paused ? THEME.statusPending : "";
        jobsButton.title = jobs.title;
    }

    // The failure text ComfyUI gave, while this page's session still has the run.
    function failureOf(jobId) {
        const run = latestRuns.find((candidate) => candidate.app_job_id === jobId && candidate.state === "failed");
        return run ? host.details?.get(run.run_id) || "" : "";
    }

    function openJobs() {
        if (destroyed || panel) return;
        panel = mountJobsPanel({
            client: host.jobs, notify, timecodeMode, project: String(host.projectId || ""),
            runs: () => runsBesideJobs(latestRuns, runLog().state().active),
            cancelRun: (id) => host.cancelRun(id),
            detail: failureOf,
            onClose: () => {
                panel = null;
                jobsButton.setAttribute("aria-expanded", "false");
            },
        });
        jobsButton.setAttribute("aria-expanded", "true");
        // After a reload the failure texts come only with a read of the page's own.
        void Promise.resolve(host.refreshStatus?.()).catch(() => {}).then(() => panel?.update(latestJobs?.revision ?? null));
    }
    jobsButton.addEventListener("click", openJobs);
    if (host.jobs) setJobsOpener(openJobs);

    const unsubscribe = host.subscribe((status) => {
        if (destroyed) return;
        latestRuns = Array.isArray(status?.runs) ? status.runs : [];
        // The first snapshot (a reload, a reopen) reports finished runs that
        // were already announced, or that ended while nobody was looking.
        const jobs = latestJobs = status?.jobs || null;
        feedback.applyAppRuns(latestRuns, { primed, jobs });
        jobsNotice?.apply(jobs);
        if (status && Number(status.seq) >= 0) primed = true;
        render();
        panel?.update(jobs?.revision ?? null);
    });

    button.addEventListener("click", async () => {
        if (destroyed || submitting) return;
        submitting = true;
        render();
        const requested = count;
        // The Sonder App's workflow is the one on screen at the click.
        const release = host.holdWorkflow?.();
        const templateId = host.templateId;
        try {
            // Nothing is awaited before generate(): it seals the edits made before
            // this click in this task, and the server waits for them (Run cutoff Part 1.4).
            const result = await host.generate(requested, { renderCacheMaxBytes: renderCacheMaxBytes(), templateId, scene: scene() });
            if (result?.ok && result.payload?.paused) jobsNotice?.added(result.payload.paused);
            notifyTier(generateResultNotice(result));
        } catch (err) {
            notifyError("Generate failed.", { detail: String(err?.message || err), source: "sdk-generate-request" });
        } finally {
            release?.();
            submitting = false;
            render();
        }
    });

    render();

    return {
        element,
        destroy() {
            destroyed = true;
            if (host.jobs) setJobsOpener(null);
            panel?.close();
            unsubscribe();
            unsubscribeFeedback();
            feedback.destroy();
            jobsNotice?.destroy();
        },
    };
}
