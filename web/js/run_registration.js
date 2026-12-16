// Register the runs this canvas page submits, so Sonder can observe their outputs,
// and mark each run's cutoff: the edits it must wait for.
//
// ComfyUI's own Run (and Queue selected output nodes) goes through
// `api.queuePrompt(number, {output, workflow}, {partialExecutionTargets})`. For a
// prompt holding Sonder Editors the wrapper, in this order and in the same task:
//
// 1. Seals the run's cutoff (Run Marks the Cutoff, Part 1.2): every edit this page
//    made before the click that a run reads and that has not committed is listed to
//    the server under a submission id (`getRunCutoff().seal()`). A prompt with no
//    Editor seals nothing (R9). A seal that fails throws, so the Run is refused
//    with a message instead of reading a project without its edits.
// 2. Stamps shallow copies of those Editor nodes: `_meta.sonder_cutoff = {id, p: 1}`
//    when something is pending (`p` is the pending flag, never the page id), `{id,
//    p: 0}` with a pool id when nothing is (`{p: 0}` without one), so every run
//    reads a pin of the project once its edits committed (Part 2.3), and a fresh
//    receipt (`_meta.sonder_receipt`).
// 3. Calls the original at once: project edits never delay the POST. Each Editor
//    waits at its project read, server side, for the listed edits. (A Controls
//    change still in flight delays the Run earlier, in front of app.queuePrompt:
//    controls_run_wait.js.)
// 4. After ComfyUI answers: a refusal releases the submission, an accepted prompt
//    is told to the server (`posted`), so is a lost reply (`posted(null)`); the
//    receipt registers only what ComfyUI accepted.
//
// The queue's `put` binds the prompt first and the registration adopts it, so a
// failed registration only means the run goes unobserved. This module does not
// touch `app.queuePrompt`: widget beforeQueued / afterQueued callbacks, native seed
// control and the frontend's job store are ComfyUI's. controls_run_wait.js wraps
// `app.queuePrompt` only to delay the call until the Controls changes made before
// it have landed (Part 1.3); it never touches the arguments, widgets, seed
// control, the job store or `output`. The original `output` object (which the
// job store keeps, and other wrappers such as rgthree's may prune) is never
// mutated. Whichever side of rgthree's wrapper this one lands on, it reads the
// `output` it is given: outer, it stamps what rgthree then prunes (the stamps are
// per node); inner, it stamps what rgthree kept.
//
// Never take a prompt id from `app.queuePrompt`: it returns a boolean, and while
// another queue is processing it defers the request and returns false.

import { controlsDescribeInputs, declaresModes } from "./controls_host_canvas.js";
import { describeBranchRefusal } from "./branch_refusal.js";
import { getRunCutoff, TOO_MANY_MESSAGE } from "./run_cutoff.js";

const EDITOR_CLASS = "SonderEditor";
const REGISTER_PATH = "/sonder-editor/runs/register";
const MODES_PATH = "/sonder-editor/runs/register/modes";
const REGISTER_TIMEOUT_MS = 5000;
// The server's cap on a registration body (run_output_routes.MAX_REGISTER_BYTES,
// the Controls describe cap). Past it the run registers without its Modes.
export const MAX_REGISTER_BYTES = 32 * 1024 * 1024;

const utf8Bytes = text => (typeof TextEncoder === "function" ? new TextEncoder().encode(text).length : text.length * 3);

// The Controls inputs a run's receipt reads its Modes from, taken now, before the
// prompt is queued, from a copy of `output`. Null when the workflow declares no
// Modes (most runs: no Relay, or no categories) or the read fails.
export function modesCapture(rootGraph, output, editorKey) {
    try {
        if (!rootGraph || !output || !declaresModes(rootGraph)) return null;
        return controlsDescribeInputs(rootGraph, output, editorKey);
    } catch (_error) {
        return null;
    }
}

// A registration body with its Modes when they fit, else without them.
export function registrationBody(body, controls, maxBytes = MAX_REGISTER_BYTES) {
    if (!controls) return JSON.stringify(body);
    const full = JSON.stringify({ ...body, controls });
    return full.length * 3 <= maxBytes || utf8Bytes(full) <= maxBytes ? full : JSON.stringify(body);
}

const nodesOf = graph => graph?._nodes || graph?.nodes || [];

function mintReceipt() {
    if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
    const bytes = new Uint8Array(16);
    globalThis.crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

// A prompt key is the node id, or `host:inner` for a node inside subgraph
// instances. Every key of one shared definition resolves to the same node object.
export function nodeForPromptKey(rootGraph, key) {
    let graph = rootGraph, node = null;
    for (const part of String(key).split(":")) {
        if (!graph) return null;
        node = nodesOf(graph).find(item => String(item?.id) === part) || null;
        if (!node) return null;
        graph = node.subgraph || null;
    }
    return node;
}

function hostIdentity(controller) {
    if (!controller || controller._destroyed) return null;
    const projectId = controller._projectId?.() || "";
    const hostId = controller._hostId?.() || "";
    const sessionId = controller._editorSessionId || "";
    if (!projectId || !hostId || !sessionId) return null;
    return { projectId, hostId, sessionId };
}


// Pure: the stamped request data and the registrations it needs. A prompt with no
// Editor, or none this page hosts, comes back unchanged. `receiptFor(identity)`
// may supply a receipt already registered server-side (a mounted run request);
// that group is stamped with it and needs no registration from here.
export function stampReceipts(data, rootGraph, { partial = false, mint = mintReceipt, receiptFor = () => "" } = {}) {
    const output = data?.output;
    if (!output || typeof output !== "object") return { data, registrations: [] };
    const groups = new Map();
    for (const [key, node] of Object.entries(output)) {
        if (node?.class_type !== EDITOR_CLASS) continue;
        const identity = hostIdentity(nodeForPromptKey(rootGraph, key)?._sonderController);
        if (!identity) continue;
        const groupKey = `${identity.projectId}\u0000${identity.hostId}`;
        if (!groups.has(groupKey)) {
            const given = receiptFor(identity) || "";
            groups.set(groupKey, { ...identity, editors: [], receipt: given || mint(), preregistered: !!given });
        }
        groups.get(groupKey).editors.push(key);
    }
    if (!groups.size) return { data, registrations: [] };
    const stamped = { ...output };
    const registrations = [];
    for (const group of groups.values()) {
        for (const key of group.editors) {
            stamped[key] = { ...stamped[key], _meta: { ...(stamped[key]._meta || {}), sonder_receipt: group.receipt } };
        }
        registrations.push({
            receipt: group.receipt,
            project_id: group.projectId,
            host_id: group.hostId,
            session_id: group.sessionId,
            editors: group.editors,
            purpose: partial ? "branch" : "run",
            // A mounted run request's receipt is registered at its claim: this
            // page sends only its Modes.
            ...(group.preregistered ? { preregistered: true } : {}),
        });
    }
    return { data: { ...data, output: stamped }, registrations };
}

// ── The run's cutoff (Part 1.2) ─────────────────────────────────────────────

export const SEAL_FAILED_MESSAGE = "Sonder could not record this run's pending edits";

/** Whether a prompt's `output` holds a Sonder Editor: only those runs seal (R9). */
export function hasEditor(output) {
    if (!output || typeof output !== "object") return false;
    return Object.values(output).some((node) => node?.class_type === EDITOR_CLASS);
}

/**
 * Pure: `data` with every Editor in `output` stamped `_meta.sonder_cutoff`, on
 * shallow copies: `{id, p: 1}` when `pending`, `{id, p: 0}` with a submission and
 * nothing pending, `{p: 0}` without one (the server makes a submission for it).
 */
export function stampCutoff(data, submission, hostFor = () => "", pending = true) {
    const output = data?.output;
    if (!output || typeof output !== "object") return data;
    let stamped = null;
    for (const [key, node] of Object.entries(output)) {
        if (node?.class_type !== EDITOR_CLASS) continue;
        // `h`: the canvas host this Editor runs on (Phase 1b.2). The server finds that
        // host's mounted tab from it and decides whether the run waits for it. Every
        // Editor is stamped (Part 2.3): each run reads a pin.
        let host = "";
        try { host = String(hostFor(key) || ""); } catch (_error) { host = ""; }
        const hostPart = host ? { h: host } : {};
        const stamp = submission ? { id: String(submission), p: pending ? 1 : 0, ...hostPart } : { p: 0, ...hostPart };
        stamped = stamped || { ...output };
        stamped[key] = { ...node, _meta: { ...(node._meta || {}), sonder_cutoff: stamp } };
    }
    return stamped ? { ...data, output: stamped } : data;
}

/** The host id of the Editor a prompt key names on this page's graph, or "". */
export function editorHostFor(rootGraph) {
    return (key) => {
        // Only the host id: an Editor whose tab is mounted may hold no session here.
        const controller = nodeForPromptKey(rootGraph, key)?._sonderController;
        if (!controller || controller._destroyed) return "";
        return String(controller._hostId?.() || "");
    };
}

/**
 * Seals the run's cutoff. Returns `{data, submission}`: the stamped request and the
 * submission to report after the post (null when the prompt holds no Editor, or
 * when nothing is pending and the pool had no id). Throws the Run's refusal when
 * the seal fails.
 */
export function sealRun(data, cutoff = getRunCutoff(), hostFor = () => "") {
    if (!hasEditor(data?.output)) return { data, submission: null };
    let sealed;
    try {
        sealed = cutoff.seal({ withId: true });
    } catch (error) {
        const message = error?.message === TOO_MANY_MESSAGE ? TOO_MANY_MESSAGE : SEAL_FAILED_MESSAGE;
        const failure = new Error(message);
        failure.cause = error;
        throw failure;
    }
    if (!sealed?.submission) return { data: stampCutoff(data, null, hostFor), submission: null };
    const pending = !!sealed.pending;
    return { data: stampCutoff(data, sealed.submission, hostFor, pending), submission: String(sealed.submission) };
}

/**
 * A mounted tab's View pane Run (Phase 1b.3): the tab sealed its edits under
 * `submission` and the server invited this page into it at the claim. This page
 * lists its own unsettled edits into the same submission (`joinRun`) and stamps
 * every Editor with it, so each waits for both pages' edits. Nothing is reported
 * after the post: the submission is the tab's, held by the server for the request.
 * Throws the Run's refusal when this page's edits cannot be listed.
 */
export function joinTabRun(data, submission, cutoff = getRunCutoff(), hostFor = () => "") {
    if (!hasEditor(data?.output)) return { data, submission: null };
    try {
        cutoff.joinRun(String(submission));
    } catch (error) {
        const message = error?.message === TOO_MANY_MESSAGE ? TOO_MANY_MESSAGE : SEAL_FAILED_MESSAGE;
        const failure = new Error(message);
        failure.cause = error;
        throw failure;
    }
    return { data: stampCutoff(data, String(submission), hostFor), submission: null };
}

/** What the server is told once ComfyUI answered the post (or did not). */
export function reportPost(cutoff, submission, outcome) {
    if (!submission || String(submission).startsWith("page.")) return;
    if (outcome.state === "posted") cutoff.posted(submission, outcome.promptId || null);
    else if (outcome.state === "refused") cutoff.release(submission);
    else cutoff.posted(submission, null);
}

// ── Branch runs ─────────────────────────────────────────────────────────────
//
// `runBranch(target)` runs one output node and what it needs, through ComfyUI's
// own Queue selected output nodes path (`app.queuePrompt` with that node), so
// widget callbacks, native seed control and the job store behave as a native
// partial run. `app.queuePrompt` never says which prompt it queued, so one
// pending *intent* is matched in the `api.queuePrompt` wrapper by its targets and
// resolved from ComfyUI's reply. While another queue is processing, the request
// waits its turn; past BRANCH_WAIT_MS it answers `unconfirmed`, and a later submit
// is still observed (it registers normally) but answers no caller.

const RELAY_CLASS = "SonderControlRelay";
const CAPABILITY_PATH = "/sonder-editor/runs/capability";
export const BRANCH_WAIT_MS = 30000;

let installed = null;
let pendingIntent = null;
let capability = null;

function sameTargets(targets, intent) {
    return Array.isArray(targets) && targets.length === 1 && String(targets[0]) === intent.target;
}

function refusalOf(error, prompt) {
    const response = error?.response || {};
    const code = response.error?.type || error?.code;
    const outcome = { state: "refused", code: typeof code === "string" ? code : "rejected" };
    try {
        const problems = describeBranchRefusal(response.node_errors, prompt);
        if (problems.length) outcome.problems = problems;
    } catch (_error) {
        // The refusal still settles if an extension sends unexpected error data.
    }
    return outcome;
}

async function branchCapability() {
    if (capability?.ok) return capability;
    try {
        const resp = await installed.fetchImpl(installed.api.apiURL(CAPABILITY_PATH));
        const payload = await resp.json();
        capability = payload?.branch && typeof payload.branch === "object" ? payload.branch : { ok: false, reason: "unknown" };
    } catch (_error) {
        return { ok: false, reason: "unreachable" };
    }
    return capability;
}

function defaultIsOutputNode(classType) {
    const type = globalThis.LiteGraph?.registered_node_types?.[classType];
    return !!(type?.nodeData?.output_node ?? type?.prototype?.constructor?.nodeData?.output_node);
}

const WORKFLOW_CHANGED = "run_workflow_changed";

// Resolves to {state: "queued", prompt_id} | {state: "refused", code, problems?} |
// {state: "unconfirmed"} | {state: "busy"} | {state: "unsupported", code}.
// `cutoff`: a mounted tab's request's `{submission}` (Phase 1b.3), joined at the post.
// `shown`: whether the asking Editor's workflow is on screen. ComfyUI queues the
// workflow on screen, and may build or hold the prompt after it was asked, so it is
// read here and again right before the post.
export async function runBranch(target, { receipt = "", hostId = "", cutoff = null, shown = () => true } = {}) {
    if (!installed) return { state: "unsupported", code: "not_installed" };
    const allowed = await branchCapability();
    if (!allowed.ok) return { state: "unsupported", code: allowed.reason || "unsupported" };
    if (pendingIntent) return { state: "busy" };
    target = String(target ?? "");
    const { app, isOutputNode } = installed;
    // Eligibility against what would be queued now: a muted, bypassed or
    // switched-off node is not in the serialized prompt.
    let output;
    try {
        ({ output } = await app.graphToPrompt());
    } catch (_error) {
        return { state: "refused", code: "prompt_build_failed" };
    }
    if (!shown()) return { state: "refused", code: WORKFLOW_CHANGED };
    const node = output?.[target];
    if (!node) return { state: "refused", code: "branch_not_in_prompt" };
    if (node.class_type === RELAY_CLASS || !isOutputNode(node.class_type)) return { state: "refused", code: "branch_not_output" };
    if (pendingIntent) return { state: "busy" };
    return new Promise((resolve) => {
        const intent = {
            target, receipt: String(receipt || ""), hostId: String(hostId || ""), shown, seen: false, settled: false, timer: null,
            cutoff: cutoff?.submission ? { submission: String(cutoff.submission) } : null,
            settle(value) {
                if (intent.settled) return;
                intent.settled = true;
                clearTimeout(intent.timer);
                if (pendingIntent === intent) pendingIntent = null;
                resolve(value);
            },
        };
        pendingIntent = intent;
        Promise.resolve()
            .then(() => app.queuePrompt(0, 1, [target]))
            .then(() => {
                // Deferred behind another queue (false), or done without our
                // wrapper ever seeing it (another wrapper failed): wait, then stop.
                if (!intent.settled) intent.timer = setTimeout(() => intent.settle({ state: "unconfirmed" }), BRANCH_WAIT_MS);
            }, () => intent.settle({ state: "refused", code: "queue_failed" }));
    });
}

// The node ids an `app.queuePrompt(number, batchCount, options)` call runs:
// `options` is the id list itself or `{queueNodeIds}`.
const queueNodeIdsOf = options => (Array.isArray(options) ? options : options?.queueNodeIds);

/**
 * An `app.queuePrompt` call the Controls wait did not start (controls_run_wait.js
 * `onRefused`): when it is the pending branch intent's, the intent settles refused
 * with `code` at once, so a View pane or a mounted request never waits
 * BRANCH_WAIT_MS for it.
 */
export function refuseBranchIntent(args, code) {
    const intent = pendingIntent;
    if (!intent || intent.seen || intent.settled) return;
    if (sameTargets(queueNodeIdsOf(args?.[2]), intent)) intent.settle({ state: "refused", code: String(code || "refused") });
}

// `onRegistered(promptId)`: ComfyUI accepted the prompt and Sonder registered it
// (its run notification is on the way; the canvas encode pill stands down).
// A thrown post: ComfyUI answered with a status (a refused prompt) → released;
// no answer (a network failure) → the run may still have been queued.
function postOutcome(error) {
    const status = Number(error?.status ?? error?.response?.status);
    if (error?.response || (Number.isFinite(status) && status > 0)) return { state: "refused" };
    return { state: "lost" };
}

export function installRunRegistration({
    api, app, fetchImpl = globalThis.fetch?.bind(globalThis), warn = console.warn, isOutputNode = defaultIsOutputNode,
    onRegistered = null, cutoff: getCutoff = getRunCutoff,
} = {}) {
    if (!api || typeof api.queuePrompt !== "function" || api.__sonderRunRegistration) return false;
    installed = { api, app, fetchImpl, isOutputNode };
    const original = api.queuePrompt;
    const post = (path, text) => {
        const controller = typeof AbortController === "function" ? new AbortController() : null;
        const timer = controller ? setTimeout(() => controller.abort(), REGISTER_TIMEOUT_MS) : null;
        return Promise.resolve()
            .then(() => fetchImpl(api.apiURL(path), {
                method: "POST", headers: { "Content-Type": "application/json" }, body: text, signal: controller?.signal,
            }))
            .finally(() => { if (timer) clearTimeout(timer); });
    };
    const register = ({ preregistered, ...body }, controls, promptId) => {
        if (preregistered) {
            // Modes only: the run itself is already registered. Best effort.
            if (!controls) return Promise.resolve();
            return post(MODES_PATH, registrationBody(body, controls)).catch(() => {});
        }
        return post(REGISTER_PATH, registrationBody(body, controls))
            // Past the server's cap the run still registers, without its Modes.
            .then(resp => (resp?.status === 413 && controls ? post(REGISTER_PATH, JSON.stringify(body)) : resp))
            .then((resp) => {
                if (!resp?.ok) warn("Sonder: run registration was refused; its outputs are not observed.", resp?.status);
                else if (promptId) onRegistered?.(promptId);
            })
            .catch(() => warn("Sonder: run registration failed; its outputs are not observed."));
    };
    api.queuePrompt = function sonderQueuePrompt(number, data, options, ...rest) {
        // The cutoff first: a seal that fails refuses the Run (thrown before the
        // post), and the stamp is on the request every later step sees.
        const cutoff = getCutoff();
        const targets = options?.partialExecutionTargets;
        const intent = pendingIntent && !pendingIntent.seen && !pendingIntent.settled && sameTargets(targets, pendingIntent)
            ? pendingIntent : null;
        if (intent) intent.seen = true;
        if (intent && !intent.shown()) {
            intent.settle({ state: "refused", code: WORKFLOW_CHANGED });
            return Promise.reject(new Error("The workflow changed while the run waited, so it did not start."));
        }
        let sealed;
        try {
            const hostFor = editorHostFor(app?.graph || app?.rootGraph);
            // A mounted tab's run (Phase 1b.3) joins the tab's submission instead
            // of sealing one of its own.
            sealed = intent?.cutoff ? joinTabRun(data, intent.cutoff.submission, cutoff, hostFor)
                : sealRun(data, cutoff, hostFor);
        } catch (error) {
            // A rejected promise, as any refused post: a View pane's Run settles
            // refused at once instead of waiting 30 s for `unconfirmed` (audit L4).
            intent?.settle({ state: "refused", code: intent?.cutoff ? "cutoff_join_failed" : "cutoff_seal_failed" });
            return Promise.reject(error);
        }
        const { data: sealedData, submission } = sealed;
        data = sealedData;
        let request = data, registrations = [], controls = null;
        try {
            const partial = Array.isArray(targets) && targets.length > 0;
            const receiptFor = (identity) => (intent?.receipt && identity.hostId === intent.hostId ? intent.receipt : "");
            const root = app?.graph || app?.rootGraph;
            ({ data: request, registrations } = stampReceipts(data, root, { partial, receiptFor }));
            // The Modes this run is queued with, read now: the graph can change
            // before the registration is sent.
            if (registrations.length) controls = modesCapture(root, data?.output, registrations[0].editors[0]);
        } catch (_error) {
            request = data;
            registrations = [];
        }
        // `api` as the receiver: another wrapper may call through with `app`.
        let result;
        try {
            result = original.call(api, number, request, options, ...rest);
        } catch (error) {
            reportPost(cutoff, submission, postOutcome(error));
            throw error;
        }
        Promise.resolve(result).then(
            (response) => reportPost(cutoff, submission, response?.prompt_id
                ? { state: "posted", promptId: String(response.prompt_id) } : { state: "lost" }),
            (error) => reportPost(cutoff, submission, postOutcome(error)));
        // Register only what ComfyUI accepted: a refused prompt never reaches the
        // queue, and its receipt would only hold an unbound slot. The server
        // pairs a registration that arrives after the run started (or finished).
        Promise.resolve(result).then((response) => {
            if (response?.prompt_id) for (const body of registrations) void register(body, controls, String(response.prompt_id));
            intent?.settle(response?.prompt_id ? { state: "queued", prompt_id: String(response.prompt_id) }
                : { state: "refused", code: "no_prompt_id" });
        }, (error) => intent?.settle(refusalOf(error, request?.output)));
        return result;
    };
    api.__sonderRunRegistration = true;
    return true;
}

// ── Mounted run request reports (Phase 1b.3) ─────────────────────────────
//
// What became of a mounted tab's request this page claimed, told to the server by
// the page, not the controller: retried until the server acknowledges it or
// answers that no retry can land, through the controller's destruction or a
// workflow switch. The server accepts it only from
// the session and cutoff page that claimed the request.

const REPORT_RETRY_MS = [500, 1000, 2000, 4000, 8000];
const reports = new Map(); // request id -> {done}

export function reportRunRequest({ projectId, hostId, sessionId, pageId, requestId, outcome }, {
    fetchImpl = installed?.fetchImpl || globalThis.fetch?.bind(globalThis),
    apiURL = installed?.api?.apiURL ? (path) => installed.api.apiURL(path) : (path) => path,
    setTimer = (fn, ms) => setTimeout(fn, ms),
} = {}) {
    const id = String(requestId || "");
    if (!id) return Promise.resolve(false);
    if (reports.has(id)) return reports.get(id).done;
    let tries = 0;
    const report = {};
    report.done = new Promise((resolve) => {
        const attempt = async () => {
            let answer = null, status = 0;
            try {
                const resp = await fetchImpl(apiURL(`/sonder-editor/project/${encodeURIComponent(projectId)}/runs/requests/${encodeURIComponent(id)}/report`), {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ host_id: hostId, session_id: sessionId, page_id: pageId, outcome }),
                });
                status = Number(resp?.status) || 0;
                answer = await resp.json().catch(() => null);
            } catch (_error) {
                answer = null;
            }
            // Acknowledged, or refused (any 4xx but a timeout or a rate limit, with
            // or without a JSON reason): done either way. No answer, or a server
            // error, retries.
            if (answer?.ok || (status >= 400 && status < 500 && status !== 408 && status !== 429)) {
                reports.delete(id);
                resolve(!!answer?.ok);
                return;
            }
            setTimer(attempt, REPORT_RETRY_MS[Math.min(tries++, REPORT_RETRY_MS.length - 1)]);
        };
        void attempt();
    });
    reports.set(id, report);
    return report.done;
}

export function resetBranchRunsForTests() {
    reports.clear();
    pendingIntent = null;
    capability = null;
}
