import { installComfyApiShim } from "./comfy_api_shim.js";
import { FONT, THEME, applyNativeControlTheme, chromeButtonCss, injectSonderFontFaces, statusPillCss } from "./editor_theme.js";
import { mountToastStack } from "./editor_toast_stack.js";
import { mountRunCard } from "./run_card.js";
import { runStatus } from "./run_status_view.js";
import { configureNotifications, notify, notifySuccess, notifyWarning } from "./editor_notifications.js";
import { getEditorSettings, notificationCoreConfig, subscribeEditorSettings } from "./editor_settings.js";
import { createRunFeedbackDriver } from "./run_feedback_notice.js";
import { runLog } from "./run_log.js";
import { pageTitle } from "./page_title.js";
import { installRunSystemNotice } from "./run_system_notice.js";
import { LAUNCHER_WINDOW_NAME } from "./sdk_setup_client.js";
import { modelMessage } from "./launcher_view.js";
import { createMountedControlsHost } from "./controls_host_remote.js";
import { commitPanelsForRun } from "./controls_run_wait.js";
import { getRunCutoff, installOutcomeTeller, installRunCutoff, pageChannelUrl, toldText } from "./run_cutoff.js";
import { createRunOutputsClient, createRunRequestClient, refusedForOwnerChange } from "./run_outputs_client.js";
import { createMountedViewsHost, createSdkViewsHost } from "./views_hosts.js";
import { newSessionId } from "./session_ids.js";
import { createPageDisplacement, createRunReadDriver, heartbeatAction, mountedRefusalText, mountedSecret, ownerChangeAction, releasedPageText, releaseReason, storedMountedSecret } from "./mounted_session.js";

installComfyApiShim();
injectSonderFontFaces();
applyNativeControlTheme(document.documentElement);

const { api } = window.comfyAPI.api;

// Session diagnostic mode is gated by `window.SONDER_DEBUG_SESSION === true`.
// Persistent enable across reloads: set `localStorage.SONDER_DEBUG_SESSION = "1"`
// once; this bootstrap copies it into the window global on import.
const SESSION_DIAG_RING_MAX = 2048;
const _tabDiagEvents = [];
let _tabDiagBoot = null;
let _tabDiagSessionId = "";

if (typeof window !== "undefined" && !window.SONDER_DEBUG_SESSION) {
    try {
        if (window.localStorage?.getItem?.("SONDER_DEBUG_SESSION") === "1") {
            window.SONDER_DEBUG_SESSION = true;
        }
    } catch (_) {}
}

function isSessionDiagEnabled() {
    return typeof window !== "undefined" && window.SONDER_DEBUG_SESSION === true;
}
function tabDiagBootIfNeeded(sessionIdValue) {
    if (sessionIdValue) _tabDiagSessionId = sessionIdValue;
    if (!isSessionDiagEnabled() || _tabDiagBoot) return;
    _tabDiagBoot = {
        kind: "boot",
        t_wall: Date.now(),
        t_mono: performance.now(),
        build_marker: `tab:${_tabDiagSessionId || ""}`,
        href: typeof location !== "undefined" ? String(location.href || "") : "",
    };
    _tabDiagEvents.push({ ..._tabDiagBoot });
}
function tabDiagRecord(kind, payload) {
    if (!isSessionDiagEnabled()) return;
    tabDiagBootIfNeeded();
    if (_tabDiagEvents.length >= SESSION_DIAG_RING_MAX) _tabDiagEvents.shift();
    _tabDiagEvents.push({
        t_wall: Date.now(),
        t_mono: performance.now(),
        kind,
        ...(payload || {}),
    });
}

const params = new URLSearchParams(window.location.search);
const projectId = decodeURIComponent(window.location.pathname.split("/").pop() || "");
const handoffToken = params.get("handoff") || "";
// The host key this tab claimed: it changes when the tab follows a canvas reopened
// in another browser tab (Phase 1b.1), so `main` keeps it in a variable.
const initialHostId = params.get("host_id") || "";
const sourceNodeId = params.get("source_node_id") || "";
const sessionWindowName = params.get("session_name") || "";
// The canvas workflow this mounted tab edits (`rootGraph.id`): its run reads
// and Output Views layout are keyed by it. Empty from an older handoff link.
const canvasWorkflowId = params.get("workflow_id") || "";
// The canvas Editor as a prompt key (root nodes only; "" in a subgraph).
const rootEditorKey = params.get("editor_key") || "";
// Sonder App (SDK mode): `?mode=sdk&session=<sdk session id>`; its secret is in sessionStorage.
const tabMode = params.get("mode") || "";
const sdkSessionId = params.get("session") || "";
const statusEl = document.getElementById("status");
// Fresh on every load, so the old page's release beacon can never release this one.
const sessionId = newSessionId("tab");

const DEFAULT_WIDGET_VALUES = {
    scene_id: "",
    selection_start: 0,
    selection_end: 0,
    pre_context_frames: 0,
    post_context_frames: 0,
    mask_pre_offset: 0,
    mask_post_offset: 0,
    render_queue_active: true,
    take_placement_mode: "trimmed",
    take_placement_linked: true,
    take_placement_muted: false,
    take_fit_mode: "pad_edge",
    take_crop_position: "center",
    take_keep_padding: false,
};

function setStatus(message) {
    if (statusEl) statusEl.textContent = message;
}

function makeStatusPill() {
    const pill = document.createElement("div");
    pill.style.cssText = `
        ${statusPillCss({ state: "idle", padding: "4px 8px" })}
        font-size: 11px;
        pointer-events: none;
        flex: 0 0 auto;
        margin-right: 8px;
    `;
    const dot = document.createElement("span");
    dot.style.cssText = `
        width: 6px;
        height: 6px;
        border-radius: 999px;
        background: var(--sonder-status-color);
        flex: 0 0 auto;
    `;
    const label = document.createElement("span");
    label.textContent = "Connecting";
    pill._sonderLabel = label;
    pill.append(dot, label);
    // Mount inside the fullscreen toolbar's button cluster, left of Mount/Exit,
    // so status + session controls read as one group. The mounted tab enters
    // fullscreen before this runs, so the cluster already exists.
    const toolbarButtons = document.querySelector("[data-fs-toolbar-buttons]");
    if (toolbarButtons) {
        toolbarButtons.prepend(pill);
    } else {
        pill.style.position = "fixed";
        pill.style.top = "10px";
        pill.style.right = "12px";
        pill.style.zIndex = "10020";
        document.body.appendChild(pill);
    }
    return pill;
}

function setStatusPillState(pill, label, state = "idle") {
    const color = {
        running: THEME.statusRunning,
        pending: THEME.statusPending,
        failed: THEME.statusFailed,
        idle: THEME.statusIdle,
    }[state] || THEME.statusIdle;
    if (pill?._sonderLabel) {
        pill._sonderLabel.textContent = label;
    } else if (pill) {
        pill.textContent = label;
    }
    pill?.style?.setProperty?.("--sonder-status-color", color);
}

function projectWidgetNode() {
    return {
        size: [1200, 800],
        setSize() {},
        computeSize() {
            return this.size;
        },
        setDirtyCanvas() {},
    };
}

async function fetchJson(path, init) {
    const resp = await fetch(api.apiURL(path), init);
    const payload = await resp.json().catch(() => ({}));
    return { ok: resp.ok, status: resp.status, payload };
}

class TabWidgetHost {
    constructor(projectId, hostId, sourceNodeId, sessionId, initialValues = {}) {
        this.projectId = projectId;
        this.hostId = hostId;
        this.sourceNodeId = sourceNodeId;
        this.sessionId = sessionId;
        this.values = { ...DEFAULT_WIDGET_VALUES, ...(initialValues || {}) };
        this.canvasHostConnected = false;
        this.sessionStatus = "";
        this.publishEnabled = false;
        this.publishRequested = false;
        // Values changed while this tab could not publish (canvas gone, session
        // not active): sent whole once it can again (audit M11).
        this.unsent = false;
        this.lastPillSignature = "";
        this.onPublishRejected = null;
    }

    getValue(name, defaultValue = 0) {
        return Object.prototype.hasOwnProperty.call(this.values, name) ? this.values[name] : defaultValue;
    }

    setValue(name, value) {
        if (Object.is(this.values[name], value)) return;
        this.values[name] = value;
        if (!this.publishEnabled || !this.canvasHostConnected) {
            this.unsent = true;
            return;
        }
        this._publish({ [name]: value });
    }

    /** After a re-home: the new canvas gets this tab's whole state. */
    republishAll() {
        this.unsent = true;
        this._syncPublishing();
    }

    setValueLocal(name, value) {
        if (Object.is(this.values[name], value)) return;
        this.values[name] = value;
    }

    getNodeId() {
        return this.hostId || this.sourceNodeId || "tab";
    }

    getSize() {
        return [1200, 800];
    }

    setSize() {}

    computeSize() {
        return [1200, 800];
    }

    markDirty() {}

    apply(values = {}) {
        Object.assign(this.values, values || {});
    }

    setPublishingEnabled(enabled) {
        this.publishRequested = !!enabled;
        this._syncPublishing();
    }

    setCanvasConnected(connected) {
        this.canvasHostConnected = !!connected;
        this._syncPublishing();
    }

    setSessionStatus(status) {
        this.sessionStatus = status || "";
        this._syncPublishing();
    }

    _syncPublishing() {
        this.publishEnabled = !!this.publishRequested && this.canvasHostConnected && this.sessionStatus === "active";
        if (this.publishEnabled && this.unsent) {
            this.unsent = false;
            this._publish({ ...this.values });
        }
    }

    /**
     * Run cutoff Phase 1b.3: resolves to the highest widget revision the server
     * answered for this tab's values, once no publish is in flight. A View pane Run
     * names it, and the canvas applies at least that revision before the run.
     */
    async whenPublished() {
        while (this.inflight?.size) await Promise.allSettled([...this.inflight]);
        return this.rev || 0;
    }

    _publish(values) {
        this.inflight = this.inflight || new Set();
        const sent = this._send(values);
        this.inflight.add(sent);
        sent.finally(() => this.inflight.delete(sent));
    }

    _send(values) {
        return fetch(api.apiURL(`/sonder-editor/project/${encodeURIComponent(this.projectId)}/widget_state`), {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                host_id: this.hostId,
                source_node_id: this.sourceNodeId,
                session_id: this.sessionId,
                values,
            }),
        }).then(async (resp) => {
            let payload = {};
            try {
                payload = await resp.json();
            } catch (_err) {}
            if (resp.ok) {
                const rev = Number(payload?.rev);
                if (Number.isSafeInteger(rev) && rev > (this.rev || 0)) this.rev = rev;
                return;
            }
            this.onPublishRejected?.(payload?.code || `http_${resp.status}`, payload);
        }).catch((err) => {
            console.warn("[Sonder] Failed to publish tab widget state:", err);
        });
    }
}

// The page's `project_updated` decision: the same gate the canvas controller uses
// (`project_update_gate.js`, write pipeline Phase 2, G7-F01), owned by this page's
// editor. It converges unless the event names a commit this editor sent and
// adopted, so another window's change is never hidden by a read this page made
// meanwhile, and a slow reply to its own save no longer reloads the page. Shared by
// the mounted tab and the Sonder App, whose takes arrive this way (node saves carry
// no request id, so they always converge).
function createPageProjectUpdateGate(editor, { createProjectUpdateGate, getWriteLedger, sameProject }) {
    const gate = createProjectUpdateGate({
        projectId: () => projectId,
        sameProject,
        owners: () => [editor._writeOwner],
        ledger: getWriteLedger(),
        converge: () => editor.refresh(["project", "assets", "scenes", "queue", "references"]),
        onDecision: (decision) => tabDiagRecord("project_updated_recv", decision),
    });
    const handler = (event) => gate.receive(event);
    handler.cancel = () => gate.cancel();
    return handler;
}

// The keys a displaced editor must no longer see. A focused field would still
// type natively, so it loses focus too.
function blockEditorKeys(register, PRIORITY) {
    document.activeElement?.blur?.();
    return register({
        id: "displaced-page",
        priority: PRIORITY.OVERLAY * 10,
        keydown: () => true,
        keyup: () => true,
        paste: () => true,
    });
}

function mountToastsOnce() {
    // Page-level notification toast stack, mounted once.
    if (!document.querySelector("[data-sonder-toast-stack]")) {
        mountToastStack(document.body);
    }
    // A tab page is an editor for its whole life: the top bar's pill is the way back
    // to a hidden run card.
    runStatus().setSurface("editor", { fixed: true });
    if (!document.querySelector("[data-sonder-run-card]")) {
        mountRunCard(document.body);
        installRunSystemNotice();
    }
    configureNotifications(notificationCoreConfig());
    subscribeEditorSettings(() => configureNotifications(notificationCoreConfig()));
}

// A full-page message over the editor (or in place of it), with an optional
// action: a button (Take over) or a link (back to the Launcher).
function createPageBlocker() {
    const blocker = document.createElement("div");
    blocker.style.cssText = `
        position: fixed;
        inset: 0;
        z-index: 10010;
        display: none;
        align-items: center;
        justify-content: center;
        flex-direction: column;
        gap: 12px;
        background: ${THEME.bg0}cc;
        color: ${THEME.fg1};
        font: 13px ${FONT.sans};
        pointer-events: auto;
        text-align: center;
        padding: 16px;
        box-sizing: border-box;
    `;
    const message = document.createElement("div");
    message.style.cssText = `color:${THEME.fg0}; font-size:14px;`;
    const detail = document.createElement("div");
    detail.style.cssText = `color:${THEME.fg2}; font-size:12px; max-width:min(520px, 90vw); line-height:1.45;`;
    const actions = document.createElement("div");
    actions.style.cssText = "display:flex; gap:8px; flex-wrap:wrap; justify-content:center;";
    blocker.append(message, detail, actions);
    document.body.appendChild(blocker);
    return {
        show({ text, more = "", action = null, link = null }) {
            message.textContent = text;
            detail.textContent = more;
            detail.style.display = more ? "" : "none";
            actions.replaceChildren();
            if (action) {
                const button = document.createElement("button");
                button.type = "button";
                button.textContent = action.label;
                button.style.cssText = chromeButtonCss({ variant: "primary", padding: "6px 14px" });
                button.addEventListener("click", () => action.onClick(button));
                actions.appendChild(button);
            }
            if (link) {
                const anchor = document.createElement("a");
                anchor.href = link.href;
                anchor.textContent = link.label;
                anchor.style.cssText = `${chromeButtonCss({ variant: "secondary", padding: "6px 14px" })} text-decoration:none; display:inline-block;`;
                actions.appendChild(anchor);
            }
            blocker.style.display = "flex";
        },
        hide() {
            blocker.style.display = "none";
        },
    };
}

// The release a closing page sends: a beacon, which outlives the page, or the
// ordinary request when the browser will not queue one.
function sendReleaseBeacon(projectId, body, release) {
    try {
        const queued = navigator.sendBeacon(
            api.apiURL(`/sonder-editor/session/${encodeURIComponent(projectId)}/release`),
            new Blob([JSON.stringify(body)], { type: "application/json" })
        );
        if (!queued) release();
    } catch (_err) {
        release();
    }
}

// While a mounted tab owns its host it holds a Web Lock named for its cutoff page
// (Phase 1b.2, audit L8): Chrome does not freeze a page holding one, so the server's
// ask is answered from a background tab. Never released: the page ending ends it.
// Returns the lock's release (a no-op when the browser has no Web Locks).
function holdCutoffPageLock(pageId) {
    let release = () => {};
    try {
        if (!pageId || typeof navigator === "undefined" || !navigator.locks?.request) return release;
        const held = new Promise((resolve) => { release = resolve; });
        navigator.locks.request(`sonder-cutoff-page:${pageId}`, () => held).catch(() => {});
    } catch (_err) {}
    return () => release();
}

// From a tab's claim until its own pagehide handler exists (the editor module is
// still loading), a tab closed or navigated away still gives its claim back:
// otherwise the session stays held by a page that is gone, and the canvas, which
// stopped waiting at the claim, cannot open it again. A page restored from the
// back/forward cache after that release reloads, so it claims afresh. Returns the
// disarm, called where the page's own handlers take over or the page releases.
function releaseClaimOnLeave(projectId, body, release) {
    let armed = true;
    let released = false;
    const onPageHide = () => {
        if (!armed) return;
        armed = false;
        released = true;
        sendReleaseBeacon(projectId, body, release);
    };
    const onPageShow = (event) => {
        if (released && event.persisted) window.location.reload();
    };
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    return () => {
        armed = false;
        window.removeEventListener("pagehide", onPageHide);
        window.removeEventListener("pageshow", onPageShow);
    };
}

// The message for a project the editor could not read: the HTTP status, or no
// answer at all (status 0, the server unreachable).
function projectLoadFailedText(status) {
    return status ? `Project load failed (${status}).` : "Project load failed (the server did not answer).";
}

// A canvas workflow's name from its path ("workflows/My flow.json" -> "My flow").
function workflowNameOf(path) {
    const name = String(path || "").replace(/\\/g, "/").split("/").pop() || "";
    return name.toLowerCase().endsWith(".json") ? name.slice(0, -5) : name;
}

// ── Sonder App (SDK mode) ─────────────────────────────────────────────────
// Opened by the Launcher at `/sonder-editor/tab/<project folder>?mode=sdk&session=<id>`
// with the session secret in this tab's sessionStorage. The same editor as the
// mounted tab; the host differs: it runs the workflow itself (Generate) and
// keeps its position on the server. Every claim with the secret takes the
// session over (reload, duplicated tab, Take over); a displaced tab never
// re-claims on its own.
async function runSdkTab() {
    // What the claim needs, and nothing more: the editor module and the project
    // read come after it, as in the mounted tab.
    const [
        { installProjectVersionFetchPatch, getWriteLedger, sameProject },
        { claimEditorSession, heartbeatEditorSession, releaseEditorSession },
        sdk,
    ] = await Promise.all([
        import("./api_client.js"),
        import("./editor_session_client.js"),
        import("./sdk_host.js"),
    ]);

    const launcherHref = api.apiURL("/sonder-editor/app");
    const blocker = createPageBlocker();
    const showEnded = (more = "") => {
        document.body.classList.add("ready");
        blocker.show({
            text: "This session has ended",
            more: more || "Open the workflow and project again from the Launcher.",
            link: { href: launcherHref, label: "Back to the Launcher" },
        });
    };

    // The Launcher navigated this window here: give up its name, or the
    // editor's Launcher button would navigate this editor away.
    if (window.name === LAUNCHER_WINDOW_NAME) window.name = "";
    const secret = sdk.readSdkSecret(sdkSessionId);
    if (!sdkSessionId || !secret) {
        showEnded("This tab doesn't hold that session. Open it from the Launcher.");
        return;
    }
    tabDiagBootIfNeeded(sessionId);
    tabDiagRecord("sdk_tab_start", { project_id: projectId, sdk_session_id: sdkSessionId });

    installProjectVersionFetchPatch();
    // The page's run cutoff check (Run cutoff Part 1.4): a Generate seals the edits
    // made before its click, and the server waits for them. One teller says a
    // refusal no open editor shows (after Exit, a project switch or displacement).
    installRunCutoff({ url: () => pageChannelUrl(path => api.apiURL(path)), surface: "app" });
    installOutcomeTeller(getRunCutoff(), (title, detail, source) => notifyWarning(title, { detail, source }));

    const stateResp = await fetchJson(`/sonder-editor/sdk/session/${encodeURIComponent(sdkSessionId)}/state`, {
        headers: { [sdk.SDK_SECRET_HEADER]: secret },
    });
    if (!stateResp.ok) {
        sdk.forgetSdkSecret(sdkSessionId);
        showEnded();
        return;
    }
    // The session's own project key: an edited URL would claim under one key
    // while the server checks ownership under another.
    const sessionProject = String(stateResp.payload.project || "");
    if (sessionProject && sessionProject !== projectId) {
        window.location.replace(api.apiURL(
            `/sonder-editor/tab/${encodeURIComponent(sessionProject)}?mode=sdk&session=${encodeURIComponent(sdkSessionId)}`));
        return;
    }
    const workflowTitle = name => (name ? `${name} · Sonder App` : "Sonder App");
    pageTitle().setBase(workflowTitle(String(stateResp.payload.template_name || "")));

    const host = new sdk.SdkWidgetHost({
        sessionId: sdkSessionId,
        secret,
        projectId,
        tabSessionId: sessionId,
        templateId: String(stateResp.payload.template_id || ""),
        templateName: String(stateResp.payload.template_name || ""),
        defaults: DEFAULT_WIDGET_VALUES,
        initialValues: stateResp.payload.values || {},
        fetchImpl: (...args) => fetch(...args),
        apiURL: (path) => api.apiURL(path),
    });

    // Re-claims name the workflow the session runs now (it can switch).
    const claim = () => claimEditorSession(projectId, sessionId, "sdk", {
        host_id: sdkSessionId,
        workflow_label: host.templateName ? `Sonder App · ${host.templateName}` : "Sonder App",
        sdk_secret: secret,
    }, "", sdkSessionId);

    const firstClaim = await claim();
    if (!firstClaim.ok) {
        sdk.forgetSdkSecret(sdkSessionId);
        showEnded();
        return;
    }
    const disarmEarlyRelease = releaseClaimOnLeave(
        projectId,
        { host_id: sdkSessionId, source_node_id: "", session_id: sessionId },
        () => releaseEditorSession(projectId, sessionId, false, sdkSessionId, "").catch(() => {}),
    );

    let connectProjectSync, EditorWidget, registerKeyboardConsumer, KEYBOARD_PRIORITY, createProjectUpdateGate;
    try {
        [
            { connectProjectSync },
            { EditorWidget },
            { register: registerKeyboardConsumer, PRIORITY: KEYBOARD_PRIORITY },
            { createProjectUpdateGate },
        ] = await Promise.all([
            import("./cross_tab_sync.js"),
            import("./editor_widget.js"),
            import("./keyboard_ownership.js"),
            import("./project_update_gate.js"),
        ]);
    } catch (err) {
        // Claimed but cannot go on: give the claim back; a reload tries again.
        disarmEarlyRelease();
        await releaseEditorSession(projectId, sessionId, false, sdkSessionId, "").catch(() => {});
        setStatus("The editor could not load. Reload this tab to try again.");
        return;
    }

    const node = projectWidgetNode();
    // The project read is the editor's own, after the claim: when it fails the tab
    // gives the claim back (`failProjectLoad`, set once the page's work exists).
    let pendingLoadFailure = null;
    let failProjectLoad = (status) => { pendingLoadFailure = status; };
    const editor = new EditorWidget(node, {
        host,
        hostMode: "sdk",
        generationHost: host,
        onProjectLoadFailed: status => failProjectLoad(status),
        // Exit waits for the edits made before it, and for a Generate not yet
        // answered, while the page is intact (Run cutoff Part 1.4), inside the
        // editor's one Exit wait (Exit wait Phase 1): every page item, each until it
        // settles, since this page goes to the Launcher.
        exitWait: {
            scope: { projectId: "", exclude: null, untilEnded: false },
            // A focused Controls field and a waiting seed step save now, with their items.
            prepare: () => {
                exitNotice = null;
                commitPanelsForRun();
                void host.flushValues();
            },
            afterEdits: async ({ setText }) => {
                if (host.generateInFlight > 0) {
                    setText("Waiting for Generate to start…");
                    await host.whenGeneratesAnswered();
                }
            },
            onDone: outcome => appExitDone(outcome),
        },
        // Exit returns to the Launcher; takes still generating keep going and
        // the Launcher says so.
        onFullscreenExit: async () => {
            sdk.writeSdkExitFlag({
                session_id: sdkSessionId,
                project: projectId,
                template_id: host.templateId,
                template_name: host.templateName,
                ...(exitNotice ? { notice: exitNotice } : {}),
            });
            window.location.assign(launcherHref);
        },
    });
    // What the Launcher says once after this Exit: edits told while leaving, and
    // those Leave anyway left unconfirmed.
    let exitNotice = null;
    // After the editor's Exit wait: what the Launcher says once. `told` holds only the
    // edits this Exit waited for, never failures told earlier in the session.
    async function appExitDone({ leftAnyway = false, unconfirmed = [], told = [] } = {}) {
        let canceled = false;
        if (leftAnyway) {
            // Takes already added keep going; only what waits for edits stops (R6).
            const result = await Promise.race([host.cancelWaiting({ keepalive: true }),
                new Promise(resolve => setTimeout(() => resolve(null), 1500))]);
            canceled = [result?.payload?.canceling, result?.payload?.removed].some(ids => Array.isArray(ids) && ids.length > 0);
        }
        const edits = [
            ...(Array.isArray(told) ? told : []).map(toldText),
            ...unconfirmed.map(entry => toldText({ label: entry.label, outcome: "unknown" })),
        ];
        const details = [...(edits.length > 1 ? edits : []),
            ...(canceled ? [`The Generate waiting for ${edits.length === 1 ? "it" : "them"} was canceled`] : [])];
        if (edits.length || canceled) {
            exitNotice = {
                title: edits.length === 1 ? `${edits[0]}.`
                    : edits.length ? `${edits.length} edits made before Exit were not saved.`
                        : "A Generate waiting for edits was canceled.",
                detail: details.length && edits.length ? details.join(". ") + "." : "",
            };
        }
    }
    editor.updateProject(projectId);
    editor.applyWidgetState(host.values);
    // Observed outputs of this session's runs (data only; Output Views read it).
    editor.runOutputs = createRunOutputsClient({
        mode: "sdk", label: `sdk:${sdkSessionId}`, apiURL: path => api.apiURL(path),
        identity: () => ({
            projectId, sessionId: sdkSessionId, secret, tabSessionId: host.tabSessionId,
            runIds: () => host.status.runs.map(run => run.run_id),
            // Only the current workflow's runs (a switch replaces what the panes read).
            workflowId: host.templateId,
        }),
    });
    editor.runBranch = target => host.runBranch(target);
    const viewsHost = createSdkViewsHost({ host, runOutputs: () => editor.runOutputs, apiURL: path => api.apiURL(path) });
    editor.setViewsHost(viewsHost);
    editor._enterFullscreen();

    // Workflow ▾ switched the session: the project, scene and timeline stay;
    // the Controls panel remounts for the new workflow.
    host.onWorkflowChanged((change) => {
        tabDiagRecord("sdk_workflow_changed", { from: change.previous?.template_id, to: change.template_id });
        pageTitle().setBase(workflowTitle(change.name));
        editor.replaceControlsHost(host.getControlsHost());
        if (change.adopted) {
            notifyWarning(`This session now runs ${change.name || "another workflow"}`, {
                source: "sdk-workflow-switch",
                detail: "It was switched in another tab, or before this page heard back. The Controls now show it.",
            });
            return;
        }
        const notes = [];
        if (change.still_generating) {
            notes.push(`${change.still_generating} ${change.still_generating === 1 ? "take" : "takes"} still generating with ${change.previous?.name || "the previous workflow"}.`);
        }
        if (change.pending_jobs) {
            // Queued jobs record no workflow: each renders with the Generate that takes it.
            const jobs = `${change.pending_jobs} queued ${change.pending_jobs === 1 ? "job" : "jobs"}`;
            notes.push(change.still_generating
                ? `${jobs}: takes already generating may take some first; the rest render with ${change.name || "this workflow"}.`
                : `${jobs} will render with ${change.name || "this workflow"}.`);
        }
        notifySuccess(`Switched to ${change.name || "the workflow"}`, { source: "sdk-workflow-switch", detail: notes.join(" ") || undefined });
        void (async () => {
            // A preview only: Generate's own refusal remains the gate.
            const requirements = await fetchJson(`/sonder-editor/sdk/templates/${encodeURIComponent(change.template_id)}/requirements`);
            const missing = requirements.ok ? requirements.payload.missing_models || [] : [];
            if (missing.length) {
                notifyWarning(`${missing.length} ${missing.length === 1 ? "model is" : "models are"} missing for ${change.name || "this workflow"}`, {
                    source: "sdk-workflow-switch",
                    detail: missing.map(modelMessage).join("; "),
                });
            }
        })().catch(() => {});
    });
    document.body.classList.add("ready");
    mountToastsOnce();

    const statusPill = makeStatusPill();
    let transportState = "open";
    let socketOpenedOnce = false;

    const render = () => {
        let label = "Connected";
        let pillState = "running";
        if (host.ownerState === "ended") {
            label = "Session ended";
            pillState = "failed";
        } else if (host.ownerState === "displaced") {
            label = "Opened in another tab";
            pillState = "pending";
        } else if (transportState === "reconnecting" || transportState === "closed" || host.ownerState === "reconnecting") {
            label = "Reconnecting";
            pillState = "pending";
        } else if (host.ownerState === "orphaned") {
            label = "Reconnecting session";
            pillState = "pending";
        }
        setStatusPillState(statusPill, label, pillState);
        if (host.ownerState === "ended") {
            showEnded();
        } else if (host.ownerState === "displaced") {
            blocker.show({
                text: "Opened in another tab",
                more: "This workflow and project are open in another tab. Take over to continue here.",
                action: { label: "Take over", onClick: () => window.location.reload() },
                link: { href: launcherHref, label: "Back to the Launcher" },
            });
        } else {
            blocker.hide();
        }
    };

    const onProjectUpdated = createPageProjectUpdateGate(editor,
        { createProjectUpdateGate, getWriteLedger, sameProject });
    const runReads = createRunReadDriver({
        refresh: (keys) => {
            tabDiagRecord("run_read", { keys });
            editor.refresh(keys);
        },
    });
    const displace = createPageDisplacement({
        blockKeys: () => blockEditorKeys(registerKeyboardConsumer, KEYBOARD_PRIORITY),
        stopWork: () => {
            ownership.stop();
            onProjectUpdated.cancel();
            runReads.stop();
            sync.close();
        },
        // Edits held for a Run go first (Part 2.4), then today's drain.
        drain: () => {
            getRunCutoff().releaseHolds("displaced");
            editor._closeEditorWaits?.("sdk_tab_displaced");
            return editor._drainProjectMutations?.("sdk_tab_displaced", { closing: true });
        },
        destroyEditor: () => {
            editor.destroy();
            host.destroy();
        },
        show: () => {},  // render() draws it, on the same state change
    });

    // The state machine lives in sdk_host.js (createSdkOwnership); this page
    // only draws it.
    const ownership = sdk.createSdkOwnership({
        host,
        sessionTag: firstClaim.session_tag || "",
        claim,
        heartbeat: () => heartbeatEditorSession(projectId, sessionId, sdkSessionId, ""),
        onChange: (state, previous) => {
            tabDiagRecord("sdk_owner_state", { previous, state });
            if (state === "ended") sdk.forgetSdkSecret(sdkSessionId);
            // Output Views stop reading while this tab does not own the session.
            if (state === "active") viewsHost.restored();
            else if (["ended", "displaced", "orphaned"].includes(state)) viewsHost.lost();
            render();
            if (state === "displaced") displace();
        },
        // A taken-over session reads its running takes' receipts too: they are
        // broadcast only when they change.
        onReclaimed: () => {
            void host.refreshStatus();
            void host.refreshRunFeedback();
        },
    });

    host.onOwnershipLost = (code) => void ownership.handleOwnershipLost(code);
    ownership.start(firstClaim.owner?.status || "active");

    const sync = connectProjectSync(projectId, {
        onProjectUpdated,
        onGenerationStatus: (event) => {
            host.applyStatus(event);
        },
        onRunFinished: (event) => runReads.runFinished(event),
        onRunProgress: (event) => host.applyRunProgress(event),
        onSessionChanged: (event) => {
            if (String(event.host_id || "") !== sdkSessionId) return;
            ownership.handleSessionChanged(event);
        },
        onConnectionState: (state) => {
            const reconnected = state === "open" && socketOpenedOnce;
            if (state === "open") socketOpenedOnce = true;
            transportState = state;
            tabDiagRecord("transport_state", { state });
            render();
            runReads.connection(state);
            // Snapshots sent while the socket was down are gone; fetch the latest.
            if (reconnected) {
                void host.refreshStatus();
                void host.refreshRunFeedback();
                // A scene that could not load is read again (Exit wait Phase 2).
                editor.onProjectConnectionRestored?.();
            }
        },
    }, {
        clientId: sessionId,
        hostId: sdkSessionId,
        sessionId,
        workflowLabel: "Sonder App",
    });

    // The editor could not read the project: give back the claim this tab took
    // and say so, as when the tab read the project before claiming. The session
    // and its secret stay: the Launcher opens it again.
    let projectLoadFailed = false;
    failProjectLoad = (status) => {
        if (projectLoadFailed || displace.isDisplaced()) return;
        projectLoadFailed = true;
        disarmEarlyRelease();
        tabDiagRecord("project_load_failed", { status });
        ownership.stop();
        onProjectUpdated.cancel();
        runReads.stop();
        sync.close();
        try { editor.destroy(); } catch (_err) {}
        host.destroy();
        blocker.hide();
        statusPill.remove();
        document.body.classList.remove("ready");
        setStatus(projectLoadFailedText(status));
        releaseEditorSession(projectId, sessionId, false, sdkSessionId, "").catch(() => {});
    };
    if (pendingLoadFailure !== null) failProjectLoad(pendingLoadFailure);

    // Runs still generating from an earlier visit (reattach, reload).
    void host.refreshStatus();
    void host.refreshRunFeedback();

    // Save the position while the page can still finish a request.
    document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "hidden" && !displace.isDisplaced() && !projectLoadFailed) void host.flushValues();
    });

    // The page's own pageshow and pagehide handlers take over from the release
    // armed at the claim.
    disarmEarlyRelease();
    // Restored from the back/forward cache: pagehide already released the
    // claim and stopped the host, so start afresh (the reload re-claims). Not a
    // displaced page: its reload would take the session back on its own.
    window.addEventListener("pageshow", (event) => {
        if (event.persisted && !displace.isDisplaced()) window.location.reload();
    });

    window.addEventListener("pagehide", () => {
        // A page whose project failed to load already gave its claim back.
        if (displace.isDisplaced() || projectLoadFailed) return;
        ownership.stop();
        const savingValues = host.hasUnsavedValues();
        // A Generate still waiting for its answer may be waiting on the server for
        // this page's edits: no release, so its owner check passes (Part 1.4).
        const generating = host.generateInFlight > 0;
        void host.flushValues({ keepalive: true });
        // Edits held for a Run go first (Part 2.4), then today's drain.
        getRunCutoff().releaseHolds("pagehide");
        try {
            editor?._drainProjectMutations?.("sdk_tab_pagehide").catch(() => {});
        } catch (_err) {}
        sync.close();
        host.destroy();
        // Released like a closing mounted tab, so housekeeping can drop an
        // abandoned session; reopening from the Launcher reattaches. Not while
        // a last save is in flight: a release processed first would refuse it
        // (not_owner). The owner then lapses to orphaned, which housekeeping
        // also drops, and a reopen takes it over.
        if (host.ownerState === "ended" || savingValues || generating) return;
        sendReleaseBeacon(projectId, { host_id: sdkSessionId, source_node_id: "", session_id: sessionId },
            () => releaseEditorSession(projectId, sessionId, false, sdkSessionId, "").catch(() => {}));
    });
}

async function main() {
    if (!projectId) {
        setStatus("Missing project id.");
        return;
    }
    if (tabMode === "sdk") {
        await runSdkTab();
        return;
    }
    const tabStorage = (() => {
        try {
            return window.sessionStorage;
        } catch (_err) {
            return null;
        }
    })();
    if (!handoffToken && !storedMountedSecret(tabStorage)) {
        setStatus("Open the persistent tab from the fullscreen editor.");
        return;
    }
    let hostId = initialHostId;
    // Host ids this tab held before a re-home: its earlier runs' feedback is theirs.
    const formerHostIds = [];
    if (!hostId) {
        setStatus("Missing editor host id. Reopen the tab from the fullscreen editor.");
        return;
    }
    // The URL names the key a reload reclaims under.
    const writeHostIdToUrl = (next) => {
        try {
            const url = new URL(window.location.href);
            url.searchParams.set("host_id", next);
            window.history.replaceState(window.history.state, "", url.toString());
        } catch (_err) {}
    };

    tabDiagBootIfNeeded(sessionId);
    tabDiagRecord("tab_main_start", { project_id: projectId, host_id: hostId, source_node_id: sourceNodeId });

    // Claim first, with only the session client loaded: the canvas waits for this
    // claim, and the handoff token lives 30 s. No project read goes out before it
    // (the editor reads the project itself once it mounts; the fetch patch learns
    // the version from that read), and the editor module loads after it.
    const [
        { installProjectVersionFetchPatch, getWriteLedger, sameProject },
        { claimEditorSession, heartbeatEditorSession, releaseEditorSession, getEditorWidgetState },
    ] = await Promise.all([
        import("./api_client.js"),
        import("./editor_session_client.js"),
    ]);

    installProjectVersionFetchPatch();

    // The handoff and this tab's secret go together: a reload's token is spent, and
    // its secret is what reclaims. Claimed before the widget state is read, because
    // a reclaim is what restores those values.
    const claim = await claimEditorSession(projectId, sessionId, "tab", {
        host_id: hostId,
        source_node_id: sourceNodeId,
        browser_instance_id: sessionWindowName,
        workflow_label: "Persistent editor tab",
        reclaim_secret: mountedSecret(tabStorage),
    }, handoffToken, hostId);
    if (!claim.ok) {
        setStatus(mountedRefusalText(claim.owner));
        return;
    }
    if (claim.host_id && claim.host_id !== hostId) {
        // Its canvas reopened in another browser tab while this one reloaded.
        formerHostIds.push(hostId);
        hostId = claim.host_id;
        writeHostIdToUrl(hostId);
    }
    // The canvas workflow this tab belongs to, for the "Canvas not connected" notice.
    let workflowName = workflowNameOf(claim.owner?.workflow_path);
    const sessionTag = claim.session_tag || "";
    const disarmEarlyRelease = releaseClaimOnLeave(
        projectId,
        { host_id: hostId, source_node_id: sourceNodeId, session_id: sessionId },
        () => releaseEditorSession(projectId, sessionId, false, hostId, sourceNodeId).catch(() => {}),
    );

    // The page's run cutoff check (Run cutoff Phase 1b.2), before the editor module
    // loads, so the editor's queues and hosts register with it and its writes carry
    // the cutoff headers. A canvas Run on this tab's host waits for the edits made
    // here before it: the server asks this page for its list. Every item is
    // reported when it opens, so a tab that dies leaves a record of what it lost.
    const runCutoff = installRunCutoff({ url: () => pageChannelUrl(path => api.apiURL(path)), reportAll: true,
        surface: "tab" });
    installOutcomeTeller(runCutoff, (title, detail, source) => notifyWarning(title, { detail, source }));
    runCutoff.bindTab({ projectId, hostId, sessionId });
    const releaseCutoffPageLock = holdCutoffPageLock(runCutoff.pageId());

    // Nothing else holds this claim yet: a tab that can't go on gives it back, and
    // its values wait for a reload. It must not start on defaults and publish them.
    let initialState;
    let connectProjectSync, EditorWidget, registerKeyboardConsumer, KEYBOARD_PRIORITY, createProjectUpdateGate;
    try {
        [
            initialState,
            { connectProjectSync },
            { EditorWidget },
            { register: registerKeyboardConsumer, PRIORITY: KEYBOARD_PRIORITY },
            { createProjectUpdateGate },
        ] = await Promise.all([
            getEditorWidgetState(projectId, sourceNodeId, hostId),
            import("./cross_tab_sync.js"),
            import("./editor_widget.js"),
            import("./keyboard_ownership.js"),
            import("./project_update_gate.js"),
        ]);
        // The values route answers its errors (`apiGetJson` never throws on them).
        if (!initialState?.http_ok) throw new Error(`widget state ${initialState?.status}`);
    } catch (err) {
        disarmEarlyRelease();
        runCutoff.unbindTab(); // no editor ran: nothing was edited here
        await releaseEditorSession(projectId, sessionId, false, hostId, sourceNodeId).catch(() => {});
        setStatus("The editor could not load. Reload this tab to try again.");
        return;
    }
    const host = new TabWidgetHost(projectId, hostId, sourceNodeId, sessionId, initialState.values || initialState.state || {});
    host.setCanvasConnected(!!initialState.canvas_host_connected);
    host.setSessionStatus(claim.owner?.status || "active");
    host.setPublishingEnabled(true);

    const controlsHost = createMountedControlsHost({ projectId, hostId: () => hostId, sessionId,
        apiURL: path => api.apiURL(path),
        writeBlock: () => {
            if (!host.canvasHostConnected) return "canvas";
            if (host.sessionStatus === "active") return "";
            return host.sessionStatus === "orphaned" || host.sessionStatus === "reconnecting" ? "reconnecting" : "session";
        },
    });
    const node = projectWidgetNode();
    // The project read is the editor's own, after the claim: when it fails the tab
    // gives the claim back (`failProjectLoad`, set once the page's work exists).
    // After that, replies still in flight (a heartbeat, a presence read) change
    // nothing on the page: `projectLoadFailed` stops them.
    let pendingLoadFailure = null;
    let failProjectLoad = (status) => { pendingLoadFailure = status; };
    let projectLoadFailed = false;
    const editor = new EditorWidget(node, {
        host, controlsHost,
        hostMode: "tab",
        onProjectLoadFailed: status => failProjectLoad(status),
        // Exit wait Phase 1: the editor's project at Exit, uploads left out (the
        // defaults), each item until it settles, since the tab closes after. Leave
        // anyway does not close it: the tab gives the editor back and lists what
        // could not be confirmed (`leaveTab`).
        exitWait: {
            scope: { untilEnded: false },
            onDone: ({ leftAnyway, unconfirmed }) => { if (leftAnyway) leaveTab(unconfirmed); },
        },
        // A tab that left anyway stays open on its released screen.
        onFullscreenExit: () => { if (!displace.isDisplaced()) window.close(); },
        // The tab is named after its project, as the Sonder App names its workflow.
        onProjectIdentityChanged: name => {
            pageTitle().setBase(name ? `${name} · Sonder Editor` : "Sonder Editor");
        },
    });
    editor.updateProject(projectId);
    editor.applyWidgetState(host.values);
    // Observed outputs of its canvas host's runs (data only; Output Views read it),
    // and branch runs through the canvas host's run lane.
    editor.runOutputs = createRunOutputsClient({
        mode: "mounted", label: `mounted:${hostId}`, apiURL: path => api.apiURL(path),
        // The canvas workflow's runs only, as the canvas page reads them.
        identity: () => ({ projectId, hostId, sessionId, workflowId: canvasWorkflowId }),
    });
    const runRequests = createRunRequestClient({
        apiURL: path => api.apiURL(path), identity: () => ({ projectId, hostId, sessionId }),
        // The panel's focused edits first (Phase 1b.3): then what the run needs is
        // named, and the server holds the run until the canvas has it, on no clock.
        flush: async () => (await editor.flushControlsPanel()) !== false,
        needs: async () => {
            const [controls, widgetRev] = await Promise.all([controlsHost.sentIds(), host.whenPublished()]);
            return { controls, widget_rev: widgetRev };
        },
        // The tab's project edits, sealed as a Run seals the canvas page's. With
        // nothing pending the canvas's submission is learned only at its join ask:
        // the click still marks the cutoff, held until that answer (Part 2.4).
        seal: () => {
            const sealed = getRunCutoff().seal();
            if (sealed && !sealed.pending) sealed.provisional = getRunCutoff().holdUntilJoin();
            return sealed;
        },
        release: submission => getRunCutoff().release(submission),
    });
    editor.runBranch = (target, options) => runRequests.runBranch(target, options);
    const viewsHost = createMountedViewsHost({
        workflowId: canvasWorkflowId, editorKey: rootEditorKey, runOutputs: () => editor.runOutputs, runRequests: () => runRequests,
        controlsHost: () => controlsHost, apiURL: path => api.apiURL(path),
    });
    editor.setViewsHost(viewsHost);
    editor._enterFullscreen();
    document.body.classList.add("ready");
    mountToastsOnce();
    if (sessionWindowName) {
        try {
            window.name = sessionWindowName;
        } catch (_err) {}
    }

    const statusPill = makeStatusPill();
    const blocker = document.createElement("div");
    blocker.style.cssText = `
        position: fixed;
        inset: 0;
        z-index: 10010;
        display: none;
        align-items: center;
        justify-content: center;
        flex-direction: column;
        gap: 8px;
        background: ${THEME.bg0}cc;
        color: ${THEME.statusPending};
        font: 13px ${FONT.sans};
        pointer-events: auto;
    `;
    const blockerMessage = document.createElement("div");
    blockerMessage.textContent = "Canvas not connected";
    const blockerDebug = document.createElement("div");
    blockerDebug.style.cssText = `
        max-width: min(720px, 80vw);
        color: ${THEME.fg2};
        font-size: 11px;
        line-height: 1.4;
        text-align: center;
        word-break: break-word;
    `;
    blocker.append(blockerMessage, blockerDebug);
    document.body.appendChild(blocker);

    const tabDebugEnabled = window.SONDER_DEBUG_TAB === true;
    blockerDebug.style.display = tabDebugEnabled ? "" : "none";

    // Another tab took this session over (a duplicated tab).
    const displace = createPageDisplacement({
        blockKeys: () => blockEditorKeys(registerKeyboardConsumer, KEYBOARD_PRIORITY),
        stopWork: () => {
            host.setPublishingEnabled(false);
            stopPageWork();
        },
        // Edits held for a Run go first (Part 2.4), then today's drain.
        drain: () => {
            runCutoff.releaseHolds("displaced");
            editor._closeEditorWaits?.("tab_displaced");
            return editor._drainProjectMutations?.("tab_displaced", { closing: true });
        },
        // Draining (Phase 1b.2): a run still waits for what this page sent until it
        // settles, and for a prompt save still waiting behind another; then the page
        // lets go of the host and of its Web Lock. The channel stays open.
        afterDrain: () => runCutoff.unbindTabWhenSettled({
            busy: () => [...(editor?._promptToolDrafts?.values?.() || [])].some((row) => Boolean(row?.pending)),
            onUnbound: releaseCutoffPageLock,
        }),
        destroyEditor: () => editor.destroy(),
        show: () => {
            setStatus("");
            document.body.classList.add("ready");
            blocker.style.display = "none";
            createPageBlocker().show({
                text: "Opened in another tab",
                more: "This editor is open in another tab. Take over to continue here.",
                action: { label: "Take over", onClick: () => window.location.reload() },
            });
        },
        // The canvas took the editor back, or this tab's session ended (Phase 1b.1,
        // bug A): no Take over, the tab is done.
        // A Run pressed here that the canvas never ran (validation fixes Phase 2.3):
        // the server refuses a request still waiting when the tab loses the editor
        // (`owner_changed`). The request client reads each one still followed once
        // more now, since this page's hints stopped with its work, and the blocker
        // adds the line when such an answer arrives. A request the canvas claimed
        // before the release ends queued: no line.
        showReleased: (reason, { unconfirmed = [] } = {}) => {
            tabDiagRecord("tab_released", { reason });
            setStatus("");
            document.body.classList.add("ready");
            blocker.style.display = "none";
            statusPill.remove();
            const releasedBlocker = createPageBlocker();
            const showCopy = () => {
                const runNotStarted = runRequests.settled().some(refusedForOwnerChange);
                const copy = releasedPageText(reason, { runNotStarted, unconfirmed });
                releasedBlocker.show({
                    text: copy.text,
                    more: copy.more,
                    action: { label: "Close tab", onClick: () => window.close() },
                });
                return runNotStarted;
            };
            if (!showCopy()) {
                const stop = runRequests.onSettled((outcome) => {
                    if (!refusedForOwnerChange(outcome)) return;
                    stop();
                    tabDiagRecord("tab_released_run_not_started", { request_id: outcome.request_id });
                    showCopy();
                });
            }
            runRequests.ownerEnded();
        },
    });
    const releaseThisTab = (reason) => {
        if (projectLoadFailed) return;
        displace.release(reason);
    };
    // Exit's Leave anyway (Exit wait Phase 1): the released teardown first, so a later
    // session change, heartbeat or pagehide finds the page displaced and does nothing
    // (keys stop, publishing stops before the claim goes, the bounded drain, the
    // run-cutoff unbind once settled, the editor destroyed), then the claim goes back
    // so the canvas can open the editor again. The page and its teller stay.
    const leaveTab = (unconfirmed = []) => {
        if (projectLoadFailed || displace.isDisplaced()) return;
        tabDiagRecord("tab_left_anyway", { unconfirmed: unconfirmed.length });
        displace.release("left_anyway", {
            unconfirmed: unconfirmed.map(entry => toldText({ label: entry.label, outcome: "unknown" })),
        });
        releaseEditorSession(projectId, sessionId, false, hostId, sourceNodeId).catch(() => {});
    };

    const updateBlocker = () => {
        if (displace.isDisplaced()) return;
        if (!host.canvasHostConnected) {
            blockerMessage.textContent = workflowName
                ? `Canvas not connected. Open “${workflowName}” on the ComfyUI page.`
                : "Canvas not connected";
        } else if (host.sessionStatus === "orphaned") {
            blockerMessage.textContent = "Reconnecting session";
        } else if (host.sessionStatus === "released") {
            blockerMessage.textContent = "Session released";
        } else if (host.sessionStatus === "reconnecting") {
            blockerMessage.textContent = "Reconnecting session";
        } else if (host.sessionStatus !== "active") {
            blockerMessage.textContent = "Session not active";
        }
        const live = host.canvasHostConnected && host.sessionStatus === "active";
        blocker.style.display = live ? "none" : "flex";
        // Output Views stop reading while the tab is orphaned or its canvas is gone.
        if (live) viewsHost.restored();
        else viewsHost.lost();
    };

    const setCanvasConnected = (connected) => {
        const next = !!connected;
        const changed = host.canvasHostConnected !== next;
        if (!changed) return false;
        host.setCanvasConnected(next);
        updateBlocker();
        return changed;
    };

    const setSessionStatus = (status) => {
        const next = status || "";
        const changed = host.sessionStatus !== next;
        host.setSessionStatus(next);
        if (next === "active") {
            document.body.classList.add("ready");
        } else {
            document.body.classList.remove("ready");
        }
        updateBlocker();
        return changed;
    };

    host.onPublishRejected = (code, payload = {}) => {
        if (displace.isDisplaced()) return;
        if (code === "rehomed" && payload?.rehomed_host_id) {
            host.unsent = true;
            followRehome(payload.rehomed_host_id);
        } else if (code === "canvas_host_disconnected") {
            host.unsent = true;
            setCanvasConnected(false);
            updatePill();
        } else if (code === "session_orphaned") {
            host.unsent = true;
            setSessionStatus("orphaned");
            updatePill();
        } else if (code === "no_owner" || code === "locked") {
            // The heartbeat's answer says why, and decides: released or displaced.
            sendSessionHeartbeat();
        }
    };
    let transportState = "open";
    const updatePill = (state = "") => {
        if (displace.isDisplaced()) return;
        if (state) transportState = state;
        let label = "Canvas connected";
        let pillState = "running";
        if (transportState === "reconnecting" || transportState === "closed") {
            label = "Reconnecting";
            pillState = "pending";
        } else if (!host.canvasHostConnected) {
            label = "Canvas not connected";
            pillState = "pending";
        } else if (host.sessionStatus === "orphaned") {
            label = "Reconnecting session";
            pillState = "pending";
        } else if (host.sessionStatus === "released") {
            label = "Session released";
            pillState = "failed";
        } else if (host.sessionStatus === "reconnecting") {
            label = "Reconnecting session";
            pillState = "pending";
        } else if (host.sessionStatus !== "active") {
            label = "Session not active";
            pillState = "pending";
        }
        const signature = `${host.canvasHostConnected ? "1" : "0"}|${host.sessionStatus || ""}|${transportState}|${label}`;
        const changed = signature !== host.lastPillSignature;
        tabDiagRecord("pill_update", {
            canvas_host_connected: host.canvasHostConnected,
            session_status: host.sessionStatus,
            transport_state: transportState,
            label,
            signature,
            changed,
        });
        if (!changed) return;
        host.lastPillSignature = signature;
        setStatusPillState(statusPill, label, pillState);
        updateBlocker();
    };
    setCanvasConnected(host.canvasHostConnected);
    updatePill();

    let lastPresenceDebug = "";
    const updatePresenceDebug = (payload = null) => {
        if (!tabDebugEnabled) return;
        if (host.canvasHostConnected) {
            blockerDebug.textContent = "";
            return;
        }
        if (!payload) {
            blockerDebug.textContent = `Waiting for host ${hostId} / node ${sourceNodeId || "unknown"}`;
            return;
        }
        const hosts = Array.isArray(payload.hosts) ? payload.hosts : [];
        const owners = Array.isArray(payload.owners) ? payload.owners : [];
        const hostList = hosts.map((item) => `${item.host_id || "?"} (${item.source_node_id || "?"})`).join(", ") || "none";
        const ownerList = owners.map((item) => `${item.host_mode || "?"}:${item.host_id || "?"}`).join(", ") || "none";
        blockerDebug.textContent = `Requested ${payload.requested?.host_id || hostId} / ${payload.requested?.source_node_id || sourceNodeId || "unknown"}; server hosts: ${hostList}; owners: ${ownerList}`;
    };
    updatePresenceDebug();

    const refreshCanvasPresence = () => {
        const sentAt = performance.now();
        tabDiagRecord("refresh_presence_send");
        getEditorWidgetState(projectId, sourceNodeId, hostId).then((state) => {
            tabDiagRecord("refresh_presence_recv", {
                duration_ms: performance.now() - sentAt,
                canvas_host_connected: !!state.canvas_host_connected,
                host_id_match: String(state.host_id || hostId) === hostId,
                source_match: !state.source_node_id || String(state.source_node_id) === sourceNodeId,
            });
            if (projectLoadFailed) return;
            if (String(state.host_id || hostId) !== hostId) return;
            if (state.source_node_id && String(state.source_node_id) !== sourceNodeId) return;
            // The tab's own state first: the Controls host reports only while it may write.
            const changed = setCanvasConnected(!!state.canvas_host_connected);
            if (changed) updatePill();
            controlsHost.presence(state);
            if (state.canvas_host_connected || !tabDebugEnabled) return;
            return fetchJson(`/sonder-editor/session/${encodeURIComponent(projectId)}/debug?host_id=${encodeURIComponent(hostId)}&source_node_id=${encodeURIComponent(sourceNodeId)}`)
                .then(({ ok, payload }) => {
                    if (!ok) return;
                    const signature = JSON.stringify(payload);
                    if (signature !== lastPresenceDebug) {
                        lastPresenceDebug = signature;
                        console.info("[Sonder] mounted tab host diagnostics", payload);
                    }
                    updatePresenceDebug(payload);
                });
        }).catch((err) => {
            tabDiagRecord("refresh_presence_error", {
                duration_ms: performance.now() - sentAt,
                error: String(err && err.message ? err.message : err),
            });
        });
    };
    const hostPresencePoll = setInterval(() => {
        refreshCanvasPresence();
    }, 2000);
    refreshCanvasPresence();

    let lastHeartbeatAt = 0;
    const sendSessionHeartbeat = () => {
        const sentAt = performance.now();
        const gapMs = lastHeartbeatAt > 0 ? sentAt - lastHeartbeatAt : 0;
        lastHeartbeatAt = sentAt;
        tabDiagRecord("session_heartbeat_send", { gap_ms: gapMs });
        heartbeatEditorSession(projectId, sessionId, hostId, sourceNodeId).then((result) => {
            tabDiagRecord("session_heartbeat_recv", {
                duration_ms: performance.now() - sentAt,
                ok: !!result.ok,
                code: result.code || "",
                owner_status: result.owner?.status || "",
                owner_session_tag: result.owner?.session_tag || "",
                canvas_host_connected: !!result.canvas_host_connected,
            });
            if (displace.isDisplaced() || projectLoadFailed) return;
            const action = heartbeatAction(result);
            if (action === "own") {
                setSessionStatus(result.owner?.status || "active");
                setStatus("");
                updatePill("open");
            } else if (action === "rehomed") {
                followRehome(result.host_id);
            } else if (action === "displaced") {
                displace();
            } else if (action === "released") {
                releaseThisTab(releaseReason(result.reason, result.owner));
            } else {
                setSessionStatus("reconnecting");
                updatePill("reconnecting");
            }
        }).catch((err) => {
            tabDiagRecord("session_heartbeat_error", {
                duration_ms: performance.now() - sentAt,
                error: String(err && err.message ? err.message : err),
            });
            if (displace.isDisplaced() || projectLoadFailed) return;
            setSessionStatus("reconnecting");
            updatePill("reconnecting");
        });
    };
    sendSessionHeartbeat();
    const heartbeat = setInterval(sendSessionHeartbeat, 10000);

    document.addEventListener("visibilitychange", () => {
        tabDiagRecord("visibilitychange", { state: document.visibilityState });
    });

    // The canvas host's run notifications, shown here too: the records it owns
    // reach this tab over the project socket, and the read restores them after a
    // reload or a reconnect.
    const runFeedback = createRunFeedbackDriver({
        page: "mounted",
        notify,
        log: runLog(),
        timecodeMode: () => getEditorSettings()?.timelineBehavior?.timecodeMode || "frames",
        // Runs started under a former host id are still this tab's (Phase 1b.1).
        ownerMatch: (record) => Array.isArray(record?.host_ids)
            && (record.host_ids.includes(hostId) || formerHostIds.some(id => record.host_ids.includes(id))),
    });
    // Retried while it fails (after a restart the gate refuses until the canvas
    // host is back); a read that never answers ends what the tab was showing.
    const readRunFeedback = () => runFeedback.read(async () => {
        const query = `host_id=${encodeURIComponent(hostId)}&session_id=${encodeURIComponent(sessionId)}`;
        const result = await fetchJson(`/sonder-editor/project/${encodeURIComponent(projectId)}/runs/feedback?${query}`).catch(() => null);
        return result?.ok ? result.payload : null;
    }, { project: projectId });

    const onProjectUpdated = createPageProjectUpdateGate(editor,
        { createProjectUpdateGate, getWriteLedger, sameProject });
    const runReads = createRunReadDriver({
        refresh: (keys) => {
            tabDiagRecord("run_read", { keys });
            editor.refresh(keys);
        },
    });
    const sync = connectProjectSync(projectId, {
        onProjectUpdated,
        onRunFinished: (event) => runReads.runFinished(event),
        onRunProgress: (event) => runFeedback.applyRecord(event?.record, { project: event?.project_id }),
        onWidgetStateChanged: (event) => {
            if (displace.isDisplaced()) return;
            if (String(event.host_id || "") !== hostId) return;
            if (String(event.source_node_id || "") !== sourceNodeId) return;
            if (sessionTag && event.source_tag === sessionTag) return;
            const values = event.values && typeof event.values === "object" ? event.values : {};
            host.apply(values);
            editor.applyWidgetState(values);
        },
        onControlsChanged: (event) => { if (!displace.isDisplaced()) controlsHost.changed(event); },
        onSessionRehomed: (event) => {
            if (displace.isDisplaced() || String(event.old_host_id || "") !== hostId) return;
            if (event.source_node_id && String(event.source_node_id) !== sourceNodeId) return;
            followRehome(String(event.new_host_id || ""));
        },
        onHostPresenceChanged: (event) => {
            if (displace.isDisplaced()) return;
            // The tab's own state first: the Controls host reports only while it may write.
            if (String(event.host_id || "") === hostId && String(event.source_node_id || "") === sourceNodeId
                && setCanvasConnected(!!event.canvas_host_connected)) {
                updatePill();
            }
            controlsHost.presence(event);
        },
        onSubscribed: (event) => {
            if (displace.isDisplaced()) return;
            void controlsHost.refresh(true);
            void readRunFeedback();
            if (event.host_id && String(event.host_id) !== hostId) return;
            if (event.source_node_id && String(event.source_node_id) !== sourceNodeId) return;
            if (Object.prototype.hasOwnProperty.call(event, "canvas_host_connected")) {
                if (setCanvasConnected(!!event.canvas_host_connected)) updatePill();
            } else {
                refreshCanvasPresence();
            }
        },
        onSessionChanged: (event) => {
            if (String(event.host_id || "") !== hostId) return;
            const owner = event.owner || null;
            if (displace.isDisplaced()) return;
            const action = ownerChangeAction(owner, sessionTag);
            if (action === "own") {
                workflowName = workflowNameOf(owner.workflow_path) || workflowName;
                setSessionStatus(owner.status || "active");
                if ((owner.status || "active") === "active") {
                    setStatus("");
                }
                updatePill();
            } else if (action === "displaced") {
                displace();
            } else {
                releaseThisTab(releaseReason(event.reason, owner));
            }
        },
        onConnectionState: (state) => {
            tabDiagRecord("transport_state", { state });
            updatePill(state);
            runReads.connection(state);
            // A scene that could not load is read again once the socket is back
            // (Exit wait Phase 2); it does nothing otherwise.
            if (state === "open" && !displace.isDisplaced()) editor.onProjectConnectionRestored?.();
        },
    }, {
        clientId: hostId,
        hostId: () => hostId,
        sourceNodeId,
        sessionId,
        workflowLabel: "Persistent editor tab",
    });

    // The canvas reopened in another browser tab and this tab's owner moved to its
    // key (Phase 1b.1, bug C): sync, Controls and presence follow it, a reload
    // reclaims under it, and the new canvas gets this tab's whole state.
    function followRehome(next) {
        if (!next || next === hostId || displace.isDisplaced() || projectLoadFailed) return;
        tabDiagRecord("tab_rehomed", { old_host_id: hostId, new_host_id: next });
        if (!formerHostIds.includes(hostId)) formerHostIds.push(hostId);
        hostId = next;
        host.hostId = next;
        writeHostIdToUrl(next);
        // The server moved the binding with the owner; binding again makes sure.
        runCutoff.bindTab({ projectId, hostId, sessionId });
        sync.resubscribe();
        refreshCanvasPresence();
        void controlsHost.refresh(true);
        void readRunFeedback();
        host.republishAll();
        sendSessionHeartbeat();
    }

    // Diagnostic-mode dump hotkey (Ctrl+Alt+Shift+D). Registered unconditionally;
    // the handler checks the flag at press time so it works even if the user
    // flips `window.SONDER_DEBUG_SESSION` on after page load.
    let diagHotkeyUnregister = null;
    try {
        diagHotkeyUnregister = registerKeyboardConsumer({
            id: `session-diag-dump-tab:${sessionId}`,
            priority: KEYBOARD_PRIORITY?.EDITOR ?? 10,
            keydown: (event) => {
                if (!isSessionDiagEnabled()) return false;
                if (!event.ctrlKey || !event.altKey || !event.shiftKey) return false;
                if (String(event.key || "").toLowerCase() !== "d") return false;
                dumpSessionDiagnostics().catch(() => {});
                return true;
            },
        });
    } catch (_) {
        diagHotkeyUnregister = null;
    }
    async function dumpSessionDiagnostics() {
        let backendDiag = null;
        try {
            const response = await fetch(api.apiURL(`/sonder-editor/session/${encodeURIComponent(projectId)}/diag`));
            if (response.ok) backendDiag = await response.json();
        } catch (_) { backendDiag = null; }
        const canvasDiag = (typeof window !== "undefined" && window.__SONDER_CANVAS_DIAG) || null;
        const bundle = {
            captured_at_wall: Date.now(),
            captured_at_mono: performance.now(),
            actor: "mounted_tab",
            session_id: sessionId,
            project_id: projectId,
            host_id: hostId,
            source_node_id: sourceNodeId,
            tab: {
                boot: _tabDiagBoot ? { ..._tabDiagBoot } : null,
                events: _tabDiagEvents.slice(),
            },
            canvas_page: canvasDiag ? {
                boot: canvasDiag.boot ? { ...canvasDiag.boot } : null,
                events: Array.isArray(canvasDiag.events) ? canvasDiag.events.slice() : [],
            } : null,
            backend: backendDiag,
        };
        const json = JSON.stringify(bundle, null, 2);
        try {
            await navigator.clipboard.writeText(json);
            console.info("[Sonder Session Diag] Copied tab diagnostic bundle to clipboard:", bundle);
        } catch (_) {
            try {
                const blob = new Blob([json], { type: "application/json" });
                const url = URL.createObjectURL(blob);
                const anchor = document.createElement("a");
                anchor.href = url;
                anchor.download = `sonder-session-diag-tab-${new Date().toISOString().replace(/[:.]/g, "-")}.json`;
                document.body.appendChild(anchor);
                anchor.click();
                document.body.removeChild(anchor);
                setTimeout(() => URL.revokeObjectURL(url), 5000);
                console.info("[Sonder Session Diag] Downloaded tab diagnostic bundle:", bundle);
            } catch (err) {
                console.warn("[Sonder Session Diag] Failed to copy/download tab diagnostic bundle:", err);
            }
        }
    }

    let pageWorkStopped = false;
    function stopPageWork() {
        if (pageWorkStopped) return;
        pageWorkStopped = true;
        if (diagHotkeyUnregister) {
            try { diagHotkeyUnregister(); } catch (_) {}
            diagHotkeyUnregister = null;
        }
        clearInterval(heartbeat);
        clearInterval(hostPresencePoll);
        controlsHost.destroy();
        onProjectUpdated.cancel();
        runReads.stop();
        runFeedback.destroy();
        sync.close();
        // The host is let go after the drain (`afterDrain` above), not here: a save
        // the drain sends opens its item only then (audit 1b.2 finding 1).
    }

    // The editor could not read the project (a folder removed, a server error):
    // the tab gives back the claim it took and says so, as it did when it read the
    // project before claiming. The canvas card then offers Open Editor again.
    failProjectLoad = (status) => {
        if (projectLoadFailed || displace.isDisplaced()) return;
        projectLoadFailed = true;
        disarmEarlyRelease();
        tabDiagRecord("project_load_failed", { status });
        host.setPublishingEnabled(false);
        stopPageWork();
        try { editor.destroy(); } catch (_err) {}
        runCutoff.unbindTabWhenSettled({ onUnbound: releaseCutoffPageLock });
        blocker.remove();
        statusPill.remove();
        document.body.classList.remove("ready");
        setStatus(projectLoadFailedText(status));
        releaseEditorSession(projectId, sessionId, false, hostId, sourceNodeId).catch(() => {});
    };
    if (pendingLoadFailure !== null) failProjectLoad(pendingLoadFailure);

    // The page's own pageshow and pagehide handlers take over from the release
    // armed at the claim.
    disarmEarlyRelease();

    // Restored from the back/forward cache: pagehide already released the claim
    // and stopped this page, so start afresh (the reload reclaims). Not a displaced
    // page: its reload would take the session back on its own.
    window.addEventListener("pageshow", (event) => {
        if (event.persisted && !displace.isDisplaced()) window.location.reload();
    });

    window.addEventListener("pagehide", () => {
        // A displaced page owns nothing, and already stopped; a page whose project
        // failed to load already gave its claim back.
        if (displace.isDisplaced() || projectLoadFailed) return;
        // Edits held for a Run go first (Part 2.4), then today's drain.
        getRunCutoff().releaseHolds("pagehide");
        try {
            editor?._drainProjectMutations?.("tab_pagehide").catch(() => {});
        } catch (_err) {}
        stopPageWork();
        sendReleaseBeacon(projectId, { host_id: hostId, source_node_id: sourceNodeId, session_id: sessionId },
            () => releaseEditorSession(projectId, sessionId, false, hostId, sourceNodeId).catch(() => {}));
    });
}

main().catch((err) => {
    console.warn("[Sonder] Persistent editor tab failed:", err);
    setStatus(err?.message || String(err));
});
