// Data-only client for observed run outputs, one per editor host.
//
// Canvas, fullscreen and mounted hosts read their canvas host's owner scope with
// the session ids they already hold; the Sonder App reads its session's runs
// with its secret headers. No UI lives here: Output Views (Phase 3) consume it.
// `outputs_changed` project events carry no media, only which host or run
// recorded something; a host refetches on a hint for itself and polls otherwise.

import { randomUuid } from "./session_ids.js";

const SDK_SECRET_HEADER = "X-Sonder-SDK-Session";
const SDK_TAB_HEADER = "X-Sonder-Tab-Session";
const DIAG_HINTS = 32;

// Every page that syncs a project feeds its `outputs_changed`,
// `run_request_changed` and `live_preview` events here (cross_tab_sync.js),
// whichever mode it is; clients pick their own.
const RUN_EVENTS = new Set(["outputs_changed", "run_request_changed", "live_preview"]);
// Hints that name the runs they concern (host ids, Sonder App run ids).
const OWNED_HINTS = new Set(["outputs_changed", "live_preview"]);
// A live sampling preview larger than this is refused on the client too.
export const LIVE_BYTES_MAX = 16 * 1024 * 1024;
const hintListeners = new Set();
const diag = { clients: new Map(), hints: [] };

export function publishRunEvent(projectId, event) {
    if (!RUN_EVENTS.has(event?.type)) return;
    if (event.type === "outputs_changed") {
        diag.hints.push({ at: Date.now(), project_id: String(projectId || ""), ...event });
        if (diag.hints.length > DIAG_HINTS) diag.hints.shift();
    }
    for (const listener of [...hintListeners]) {
        try {
            listener(String(projectId || ""), event);
        } catch (err) {
            console.warn("[Sonder] outputs_changed listener failed:", err);
        }
    }
}

// Follow-up answers that end a tab's run: the request itself is malformed or
// another one holds its id. Anything else keeps following (audit M1).
const FOLLOW_FINAL_CODES = new Set(["request_conflict", "invalid_request", "invalid_target", "invalid_needs",
    "invalid_host"]);

async function json(resp) {
    let payload = {};
    try { payload = await resp.json(); } catch (_error) { payload = {}; }
    return { ...payload, http_ok: resp.ok, status: resp.status };
}

// `identity()` returns {projectId, hostId, sessionId, workflowId?} for canvas/mounted hosts, or
// {projectId, sessionId, secret, tabSessionId, runIds} for the Sonder App.
export function createRunOutputsClient({ mode, identity, apiURL, fetchImpl = globalThis.fetch?.bind(globalThis), label = "" }) {
    const sdk = mode === "sdk";
    const base = () => {
        const id = identity() || {};
        return sdk
            ? `/sonder-editor/sdk/session/${encodeURIComponent(id.sessionId || "")}/runs`
            : `/sonder-editor/project/${encodeURIComponent(id.projectId || "")}/runs`;
    };
    const hostFields = () => {
        const id = identity() || {};
        return sdk ? {} : { host_id: id.hostId || "", session_id: id.sessionId || "" };
    };
    const headers = (extra = {}) => {
        const id = identity() || {};
        return sdk ? { ...extra, [SDK_SECRET_HEADER]: id.secret || "", [SDK_TAB_HEADER]: id.tabSessionId || "" } : extra;
    };
    const get = (path, params = {}) => {
        const query = new URLSearchParams({ ...hostFields(), ...params });
        return fetchImpl(apiURL(`${base()}${path}?${query}`), { headers: headers() }).then(json);
    };
    const post = (path, body, { keepalive = false } = {}) => fetchImpl(apiURL(`${base()}${path}`), {
        method: "POST",
        headers: headers({ "Content-Type": "application/json" }),
        body: JSON.stringify({ ...hostFields(), ...body }),
        ...(keepalive ? { keepalive: true } : {}),
    }).then(json);

    // Whether an `outputs_changed` or `live_preview` event concerns this host. The Sonder App
    // matches the run ids it knows; with none known yet, any hint counts and
    // the authorized read decides.
    const isOwnHint = (event) => {
        if (!OWNED_HINTS.has(event?.type)) return false;
        const id = identity() || {};
        if (sdk) {
            const runIds = typeof id.runIds === "function" ? id.runIds() : id.runIds;
            if (!runIds || !runIds.length) return true;
            return Array.isArray(event.run_ids) && event.run_ids.some(runId => runIds.includes(runId));
        }
        return Array.isArray(event.host_ids) && event.host_ids.includes(id.hostId || "");
    };

    const subscribe = (type, listener) => {
        if (typeof listener !== "function") return () => {};
        const relay = (projectId, event) => {
            if (projectId !== String((identity() || {}).projectId || "")) return;
            if (event?.type === type && isOwnHint(event)) listener(event);
        };
        hintListeners.add(relay);
        return () => hintListeners.delete(relay);
    };

    const client = {
        mode,
        // `workflowId` defaults to the host's own: the canvas node's workflow,
        // the mounted tab's canvas workflow, the Sonder App's template. Empty
        // reads every workflow of the owner. `keepHolds` names the holds this
        // page still shows; only those are refreshed, the others age out.
        readOutputs(sources, { workflowId = (identity() || {}).workflowId || "", keepHolds = null } = {}) {
            return get("/outputs", { sources: [...sources].join(","), workflow_id: workflowId,
                ...(keepHolds ? { keep_holds: [...keepHolds].join(",") } : {}) });
        },
        readRun(promptId, { workflowId = (identity() || {}).workflowId || "" } = {}) {
            return get(`/${encodeURIComponent(promptId)}`, workflowId ? { workflow_id: workflowId } : {});
        },
        hold({ promptId, source, index }) {
            return post("/hold", { prompt_id: promptId, source, index });
        },
        release(holdId) {
            return post("/release", { hold_id: holdId });
        },
        // Every hold of a closing page at once; `keepalive` lets it outlive the
        // page (the Sonder App's secret headers rule out sendBeacon).
        releaseAll(holdIds, { keepalive = false } = {}) {
            return post("/release", { hold_ids: [...holdIds] }, { keepalive });
        },
        // Cancel this host's own run: a prompt id (canvas, mounted) or a run id
        // (the Sonder App, whose runs are its session's).
        cancel({ promptId = "", runId = "" } = {}) {
            return sdk
                ? post(`/${encodeURIComponent(runId)}/cancel`, {})
                : post(`/${encodeURIComponent(promptId)}/cancel`, {});
        },
        // Live sampling previews (Phase 4): each source's state, the shown
        // record and the publishers this owner's runs saw. `sources` may be
        // empty: a seen-only read, for the pane picker.
        readLive(sources, { workflowId = (identity() || {}).workflowId || "" } = {}) {
            return get("/live", { sources: [...sources].join(","), workflow_id: workflowId });
        },
        // The newest preview of one run's source, as a blob: {ok, status, code?,
        // n (X-Sonder-Live-N), mime, blob}. `too_large` past LIVE_BYTES_MAX.
        async fetchLiveBytes(promptId, source, { signal } = {}) {
            const query = new URLSearchParams({ ...hostFields(), source });
            const resp = await fetchImpl(apiURL(`${base()}/live/${encodeURIComponent(promptId)}/bytes?${query}`),
                { headers: headers(), cache: "no-store", ...(signal ? { signal } : {}) });
            if (!resp.ok) {
                const answer = await json(resp);
                return { ok: false, status: resp.status, code: String(answer.code || "") };
            }
            const declared = Number(resp.headers?.get?.("Content-Length"));
            if (Number.isFinite(declared) && declared > LIVE_BYTES_MAX) return { ok: false, status: resp.status, code: "too_large" };
            const blob = await resp.blob();
            if (blob.size > LIVE_BYTES_MAX) return { ok: false, status: resp.status, code: "too_large" };
            const n = Number(resp.headers?.get?.("X-Sonder-Live-N"));
            return { ok: true, status: resp.status, n: Number.isFinite(n) ? n : null,
                mime: String(resp.headers?.get?.("Content-Type") || blob.type || "").split(";")[0].trim(), blob };
        },
        // One inline text a pane shows (Plan A Phase 3): by its run, node and
        // `text_key`, or by `holdId`; `full` asks for the whole text. {ok, status,
        // code?, text, truncated (X-Sonder-Text-Truncated), bytes (X-Sonder-Text-Bytes)}.
        async fetchText({ promptId = "", source = "", key = "", holdId = "" } = {}, { full = false, signal } = {}) {
            const params = { ...hostFields(), ...(holdId ? { hold_id: holdId } : { source, key }) };
            if (full) params.full = "1";
            const query = new URLSearchParams(params);
            const resp = await fetchImpl(apiURL(`${base()}/${encodeURIComponent(promptId || "-")}/text?${query}`),
                { headers: headers(), cache: "no-store", ...(signal ? { signal } : {}) });
            if (!resp.ok) {
                const answer = await json(resp);
                return { ok: false, status: resp.status, code: String(answer.code || "") };
            }
            const text = await resp.text();
            const bytes = Number(resp.headers?.get?.("X-Sonder-Text-Bytes"));
            return { ok: true, status: resp.status, text, truncated: resp.headers?.get?.("X-Sonder-Text-Truncated") === "1",
                bytes: Number.isFinite(bytes) ? bytes : text.length };
        },
        isOwnHint,
        // `listener(event)` for each `outputs_changed` hint about this host's runs. Returns cleanup.
        onOutputsChanged: listener => subscribe("outputs_changed", listener),
        // `listener(event)` for each `live_preview` hint about this host's runs. Returns cleanup.
        onLivePreview: listener => subscribe("live_preview", listener),
        dispose() {
            diag.clients.delete(client);
        },
    };
    diag.clients.set(client, label || mode);
    installDiagnostics();
    return client;
}

// ── Mounted run requests ───────────────────────────────────────────────────
//
// The mounted tab cannot queue; it asks its canvas host through the run lane
// (session_registry). A request id is minted once and every retry reuses it: the
// server answers the stored state and never dispatches it twice.
//
// Run cutoff Phase 1b.3: the request names what the run needs, and the server
// holds it until the canvas has it. Before posting, the tab
// 1. commits the panel's focused edits (`flush`) and waits for its posted Controls
//    changes and widget values to be sent (`needs`: the Controls ids the canvas
//    has not answered, every one of them, and the widget revision reached);
// 2. seals its project edits (`seal`, the page's cutoff: `{submission, pending}`).
// Then it follows the request with no deadline: woken by `run_request_changed`,
// polled every REQUEST_POLL_MS. Each answer is passed to `onProgress` (pending
// with what it waits for, claimed), so the pane can say so and offer Cancel. On a
// refusal, a cancel or an unknown end the tab lets go of its sealed submission
// (audit L3); the server lets go too.
//
// Validation fixes Phase 2.3 (565): the client keeps each request's settled
// outcome (`settled`, `onSettled`), so a released tab can say its Run was not
// started. `ownerEnded()` (the tab no longer edits) wakes every request still
// followed for one immediate read, since the page's hints stop with it, and a Run
// still committing, naming or sealing then posts nothing: it ends `refused` with
// `owner_changed`, as the server ends one it had.

const REQUEST_TERMINAL = new Set(["queued", "refused", "unconfirmed", "unknown", "cancelled"]);
export const REQUEST_POLL_MS = 5000;
// Settled outcomes kept for a later reader (the released tab), newest last.
const SETTLED_KEPT = 32;
const OWNER_CHANGED = Object.freeze({ state: "refused", code: "owner_changed" });

// The refusals that say the tab no longer owns its editor: a waiting request the
// canvas took back (`owner_changed`), or a first post the owner gate refused once
// the tab had lost it (`not_owner`, `session_orphaned`; audit L5).
const OWNER_GONE_CODES = new Set(["owner_changed", "not_owner", "session_orphaned"]);

/** A request the server refused because the tab no longer owns its editor. */
export function refusedForOwnerChange(outcome) {
    return outcome?.state === "refused" && OWNER_GONE_CODES.has(outcome?.code);
}

function mintId() {
    return randomUuid();
}

export function createRunRequestClient({
    identity, apiURL, flush = async () => true, needs = async () => ({ widget_rev: 0, controls: [] }),
    seal = () => null, release = () => {}, fetchImpl = globalThis.fetch?.bind(globalThis),
    pollMs = REQUEST_POLL_MS, mint = mintId,
}) {
    const lane = (suffix = "") => {
        const id = identity() || {};
        return apiURL(`/sonder-editor/project/${encodeURIComponent(id.projectId || "")}/runs/requests${suffix}`);
    };
    const post = async (body) => {
        const id = identity() || {};
        try {
            const resp = await fetchImpl(lane(), {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ host_id: id.hostId || "", session_id: id.sessionId || "", ...body }),
            });
            return await json(resp);
        } catch (_error) {
            return { ok: false, code: "unreachable" };
        }
    };
    const strip = ({ ok: _ok, http_ok: _h, status: _s, ...rest }) => rest;
    // Requests not yet settled: id -> {wake}. `wake` ends the follow's wait.
    const open = new Map();
    const settled = [];
    const settledListeners = new Set();
    let ended = false;
    const settle = (requestId, outcome) => {
        open.delete(requestId);
        const entry = Object.freeze({ request_id: requestId, state: String(outcome?.state || ""),
            code: String(outcome?.code || "") });
        settled.push(entry);
        if (settled.length > SETTLED_KEPT) settled.shift();
        for (const listener of [...settledListeners]) {
            try { listener(entry); } catch (_error) { /* a reader's problem, not the run's */ }
        }
    };
    const runOne = async (requestId, entry, target, onProgress) => {
        // Released meanwhile: the release itself fails the tab's pending Controls
        // writes (`stopWork` destroys their host), so `ended` is asked first (audit L5).
        const flushed = await flush();
        if (ended) return { ...OWNER_CHANGED };
        if (flushed === false) return { state: "refused", code: "controls_unsaved" };
        let need;
        try {
            need = await needs();
        } catch (_error) {
            return ended ? { ...OWNER_CHANGED } : { state: "refused", code: "controls_unsaved" };
        }
        if (ended) return { ...OWNER_CHANGED };
        let sealed = null;
        try {
            sealed = seal();
        } catch (_error) {
            return { state: "refused", code: "cutoff_seal_failed" };
        }
        const submission = sealed?.pending && sealed.submission ? String(sealed.submission) : "";
        const body = {
            request_id: requestId, target: String(target ?? ""),
            needs: { widget_rev: Number(need?.widget_rev) || 0, controls: [...(need?.controls || [])] },
            ...(submission ? { cutoff: { submission } } : {}),
        };
        const progress = (answer) => {
            try { onProgress?.(answer); } catch (_error) { /* the pane's problem, not the run's */ }
        };
        const finish = (outcome) => {
            if (submission && !["queued", "unconfirmed"].includes(outcome.state)) release(submission);
            // A click with nothing pending holds the tab's later edits until its
            // join answer (Part 2.4): a run that was not queued ends that hold.
            try { sealed?.provisional?.settle?.(outcome.state); } catch (_error) { /* best effort */ }
            return outcome;
        };
        // Released while it committed, named or sealed: the tab no longer edits,
        // so the Run is not asked for (validation fixes Phase 2.3).
        if (ended) return finish({ ...OWNER_CHANGED });
        let answer = await post(body);
        if (!answer.ok && answer.code !== "unreachable") return finish({ state: "refused", code: answer.code || "refused" });
        let wake = null;
        const relay = (projectId, event) => {
            if (event?.type === "run_request_changed" && event.request_id === body.request_id) wake?.();
        };
        hintListeners.add(relay);
        try {
            while (!(answer.ok && REQUEST_TERMINAL.has(answer.state))) {
                progress(answer.ok ? strip(answer) : { state: "reconnecting", request_id: body.request_id });
                // A release that came while a post was out reads again at once.
                if (entry.woken) entry.woken = false;
                else {
                    await new Promise((resolve) => {
                        wake = entry.wake = resolve;
                        setTimeout(resolve, pollMs);
                    });
                    wake = entry.wake = null;
                }
                answer = await post({ ...body, follow: true });  // same id: answers, never re-dispatches
                // The row ends the follow, not the gate (audit M1): this session's
                // own row is answered whatever the owner gate says, so another code
                // or a reply without JSON is the server's moment, not the run's end.
                if (!answer.ok && answer.code === "unknown_request") return finish({ state: "unknown" });
                if (!answer.ok && FOLLOW_FINAL_CODES.has(answer.code)) return finish({ state: "refused", code: answer.code });
                if (!answer.ok) answer = { ok: false, code: "unreachable" };
            }
        } finally {
            hintListeners.delete(relay);
        }
        const { request_id: _r, ...outcome } = strip(answer);
        return finish(outcome);
    };
    return {
        // Resolves to {state: "queued", prompt_id} | {state: "refused", code, problems?, change?} |
        // {state: "cancelled" | "unconfirmed" | "unknown"}. Never on a clock.
        async runBranch(target, { onProgress = null } = {}) {
            const requestId = mint();
            const entry = { wake: null, woken: false };
            open.set(requestId, entry);
            let outcome = { state: "unknown" };
            try {
                outcome = await runOne(requestId, entry, target, onProgress);
                return outcome;
            } finally {
                settle(requestId, outcome);
            }
        },
        // The tab no longer edits (released): every request it still follows is read
        // once more at once, and none still preparing is posted. Idempotent.
        ownerEnded() {
            if (ended) return;
            ended = true;
            for (const entry of open.values()) {
                const wake = entry.wake;
                entry.wake = null;
                // Between waits (a post out): the next wait is skipped instead.
                if (wake) wake();
                else entry.woken = true;
            }
        },
        // `[{request_id, state, code}]`, the settled requests kept, oldest first.
        settled: () => settled.slice(),
        // `listener({request_id, state, code})` as each request settles. Returns cleanup.
        onSettled(listener) {
            settledListeners.add(listener);
            return () => settledListeners.delete(listener);
        },
        // Cancel a request the canvas has not claimed. {ok, code, state}.
        async cancel(requestId) {
            const id = identity() || {};
            const query = new URLSearchParams({ host_id: id.hostId || "", session_id: id.sessionId || "" });
            try {
                const resp = await fetchImpl(`${lane(`/${encodeURIComponent(String(requestId || ""))}`)}?${query}`,
                    { method: "DELETE" });
                const answer = await json(resp);
                return { ok: !!answer.ok, code: String(answer.code || ""), state: String(answer.state || "") };
            } catch (_error) {
                return { ok: false, code: "unreachable" };
            }
        },
    };
}

function sessionDiagnosticsOn() {
    if (window.SONDER_DEBUG_SESSION === true) return true;
    try {
        return window.localStorage?.getItem?.("SONDER_DEBUG_SESSION") === "1";
    } catch (_error) {
        return false;
    }
}

// `window.__sonderRunOutputs` behind the session-diagnostic flag
// (`SONDER_DEBUG_SESSION`, or its localStorage form in tabs that never load the
// canvas controller): the live clients and the last hints, for probes.
function installDiagnostics() {
    if (typeof window === "undefined" || window.__sonderRunOutputs || !sessionDiagnosticsOn()) return;
    window.__sonderRunOutputs = {
        clients: () => [...diag.clients].map(([client, label]) => ({ label, client })),
        client: (label) => [...diag.clients].find(([, name]) => name === label)?.[0] || null,
        hints: () => diag.hints.slice(),
    };
}
