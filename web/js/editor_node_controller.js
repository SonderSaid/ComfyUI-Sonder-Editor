const { api } = window.comfyAPI.api;

import {
    audioConstraintsEqual,
    frameConstraintsEqual,
    getEditorSettings,
    resolveAudioConstraintForTemplate,
    resolveFrameConstraintForTemplate,
    templateIdResolves,
    updateEditorSettings,
} from "./editor_settings.js";
import {
    adoptWrite, createWriteOwner, deferWrite, getWriteLedger, installProjectVersionFetchPatch,
    postProjectJsonWithReconcile, readApplied, readEnded, retireWriteOwner, sameProject,
} from "./api_client.js";
import { createProjectUpdateGate } from "./project_update_gate.js";
import {
    emitEditorRenderWindowChanged,
    isEditorRenderWindowField,
} from "./editor_render_window_events.js";
import {
    allocateAssetRefreshWave,
    buildAssetRefreshPolicy,
    getProjectAssetMutationEpoch,
    markProjectAssetMutation,
    requestProjectAssetRefresh,
} from "./asset_refresh_coordinator.js";
import {
    claimEditorSession,
    createEditorHandoff,
    getEditorSession,
    getEditorWidgetState,
    heartbeatCanvasHost,
    leaveCanvasHost,
    heartbeatEditorSession,
    newEditorSessionId,
    putEditorWidgetState,
    reconnectEditorTab,
    releaseEditorSession,
} from "./editor_session_client.js";
import { randomToken } from "./session_ids.js";
import { isNodeShown, workflowTabIds } from "./workflow_tab_id.js";
import { connectProjectSync } from "./cross_tab_sync.js";
import { blockedState, changedAssetIds, displayVideoSource, proxyStore } from "./media_display_source.js";
import { mediaFailedToDecode } from "./media_preview_support.js";
import { confirmAndReportDecodeFailure, proxyFileUrl, requestProxyReconcile } from "./proxy_client.js";
import { runProxyAction } from "./proxy_actions.js";
import { createCanvasControlsHost } from "./controls_host_canvas.js";
import { createCanvasControlsRelay } from "./controls_canvas_relay.js";
import { createRunOutputsClient } from "./run_outputs_client.js";
import { BRANCH_WAIT_MS, reportRunRequest, runBranch } from "./run_registration.js";
import { registerControlsRelay, waitForControls } from "./controls_run_wait.js";
import { getRunCutoff } from "./run_cutoff.js";
import { createCanvasViewsHost } from "./views_hosts.js";
import { viewPathState } from "./control_bindings.js";
import { EditorWidget, buildProjectAssetViewURL, importFileIntoProject, replaceAssetInProject, importFailureMessage, ownWriteRequestId } from "./editor_widget.js";
import { loadMediaAsBlob, mountSharedAssetGallery } from "./shared_asset_gallery.js";
import { deriveCurrentSceneAssetIds } from "./current_scene_assets.js";
import {
    mountSharedRenderQueue,
    persistQueueBatchCollapseState,
    readQueueBatchCollapseState,
} from "./shared_render_queue.js";
import { register as registerKeyboardConsumer, PRIORITY as KEYBOARD_PRIORITY } from "./keyboard_ownership.js";
import { acquireGraphPreviewSuppression } from "./graph_preview_ownership.js";
import { notifyProgress, notifyInfo } from "./editor_notifications.js";
import { EDITOR_CHROME as CHROME, FONT, THEME, statusPillCss } from "./editor_theme.js";
import { TRACK_TYPE, laneHiddenInScene } from "./lane_registry.js";
import {
    DORMANT_NODE_MIN_WIDTH,
    DORMANT_WIDGET_FLOOR,
    computeAutoResizeNodeHeight,
    computeNodeOverhead,
    nodeHeightFromWidgetHeight,
    shouldAutoResizeDormantModule,
    widgetHeightFromNodeHeight,
} from "./dormant_node_sizing.js";

// A Controls wait that did not end `ok`, as a branch refusal code (views_model.js words them).
const CONTROLS_WAIT_CODES = { refused: "controls_unsaved", cancelled: "controls_cancelled", workflow_changed: "run_workflow_changed" };

/** This Editor's workflow left the screen meanwhile. Nothing to tell: the user left it. */
class WorkflowOffScreenError extends Error {}

// Session-diagnostic mode is gated by `window.SONDER_DEBUG_SESSION === true`.
// When off, the helpers below are no-ops with zero allocation. Do NOT enable
// minification of this module without re-validating the stack-based caller
// attribution in `_logRender` — the second frame of `new Error().stack` is
// expected to identify the immediate caller.
//
// Persistent enable across page reloads: set `localStorage.SONDER_DEBUG_SESSION = "1"`
// once in the canvas page console; this bootstrap copies it into the window
// global before the controller is constructed.
const SESSION_DIAG_RING_MAX = 2048;
const WIDGET_STATE_FALLBACK_POLL_MS = 2000;
// How long Mount in Tab waits for its tab to claim when the handoff reply does not
// say (`expires_in_ms`, from session_registry.HANDOFF_TTL_SECONDS): a ComfyUI process
// older than this page (the pack updated and the page reloaded, ComfyUI not
// restarted). Expiry of that path: removable once a release carrying
// `expires_in_ms` has shipped and an update from before it cannot run against this
// frontend without a restart.
const HANDOFF_WAIT_FALLBACK_MS = 30000;

if (typeof window !== "undefined" && !window.SONDER_DEBUG_SESSION) {
    try {
        if (window.localStorage?.getItem?.("SONDER_DEBUG_SESSION") === "1") {
            window.SONDER_DEBUG_SESSION = true;
        }
    } catch (_) {}
}

if (typeof window !== "undefined" && !window.SONDER_DEBUG_PLAYBACK_BOUNDARY) {
    try {
        if (window.localStorage?.getItem?.("SONDER_DEBUG_PLAYBACK_BOUNDARY") === "1") {
            window.SONDER_DEBUG_PLAYBACK_BOUNDARY = true;
        }
    } catch (_) {}
}

function isSessionDiagEnabled() {
    return typeof window !== "undefined" && window.SONDER_DEBUG_SESSION === true;
}

function currentSessionDiagCaptureId() {
    if (typeof window === "undefined") return "";
    if (!window.__SONDER_DIAG_CAPTURE_ID) {
        window.__SONDER_DIAG_CAPTURE_ID = `${Date.now().toString(36)}-controller`;
    }
    return window.__SONDER_DIAG_CAPTURE_ID;
}

function dormantBoundaryDebugEvent(eventName, details = {}) {
    if (typeof window === "undefined" || !window.SONDER_DEBUG_PLAYBACK_BOUNDARY) return;
    console.log("[Sonder Dormant Boundary]", eventName, details);
}

function style(el, cssText) {
    el.style.cssText = cssText;
    return el;
}

function coerceBoolean(value, defaultValue = false) {
    if (typeof value === "boolean") return value;
    if (typeof value === "number") return value !== 0;
    if (typeof value === "string") {
        const normalized = value.trim().toLowerCase();
        if (["1", "true", "yes", "on"].includes(normalized)) return true;
        if (["0", "false", "no", "off"].includes(normalized)) return false;
    }
    return defaultValue;
}

const EDITOR_WIDGET_FIELDS = [
    "scene_id",
    "selection_start",
    "selection_end",
    "pre_context_frames",
    "post_context_frames",
    "mask_pre_offset",
    "mask_post_offset",
    "take_placement_mode",
    "take_placement_linked",
    "take_placement_muted",
    "take_fit_mode",
    "take_crop_position",
    "render_queue_active",
    "take_keep_padding",
];

const PREVIEW_WIDGET_FIELDS = new Set([
    "scene_id",
    "selection_start",
    "selection_end",
    "pre_context_frames",
    "post_context_frames",
    "render_queue_active",
]);
const PREVIEW_STATE_REFRESH_DEBOUNCE_MS = 80;

const BUTTON_STYLES = {
    muted: {
        background: CHROME.panelRaised,
        border: CHROME.border,
        text: CHROME.textDim,
    },
    subtle: {
        background: CHROME.panel,
        border: CHROME.border,
        text: CHROME.textDim,
    },
    primary: {
        background: CHROME.accentSoft,
        border: CHROME.accentBorder,
        text: CHROME.text,
    },
    active: {
        background: CHROME.accent,
        border: CHROME.accentHi,
        text: CHROME.bg,
    },
};

export function buttonStyle(variant = "muted", { padding = "6px 10px", radius = "6px", fontSize = "11px", fontWeight = "600" } = {}) {
    const palette = BUTTON_STYLES[variant] || BUTTON_STYLES.muted;
    return `
        background: ${palette.background};
        color: ${palette.text};
        border: 1px solid ${palette.border};
        border-radius: ${radius};
        padding: ${padding};
        cursor: pointer;
        font-size: ${fontSize};
        font-weight: ${fontWeight};
        box-shadow: inset 0 1px 0 rgba(255,255,255,0.04);
    `;
}

function makeStatusPill(text, state = "idle", { fontSize = "10px", padding = "2px 8px" } = {}) {
    const pill = style(document.createElement("span"), `
        ${statusPillCss({ state, padding })}
        font-size: ${fontSize};
        line-height: 1.35;
        font-weight: 600;
    `);
    const dot = style(document.createElement("span"), `
        width: 6px;
        height: 6px;
        border-radius: 999px;
        background: var(--sonder-status-color);
        flex: 0 0 auto;
    `);
    const label = document.createElement("span");
    label.textContent = text;
    pill.append(dot, label);
    return pill;
}

function iconForAssetType(type) {
    if (type === "video") return "🎬";
    if (type === "image") return "🖼";
    if (type === "audio") return "🔊";
    if (type === "artifact") return "🗂";
    return "•";
}

function projectIdFromDir(projectDir) {
    return projectDir ? projectDir.split(/[/\\]/).pop() : "";
}

function formatCountLabel(prefix, value) {
    return `${prefix}${value || 0}`;
}

function formatDurationFrames(frameCount) {
    if (!Number.isFinite(frameCount) || frameCount <= 0) return "0f";
    return `${frameCount}f`;
}

function formatClockTime(seconds) {
    const safeSeconds = Math.max(0, Number(seconds) || 0);
    const totalSeconds = Math.floor(safeSeconds);
    const mins = Math.floor(totalSeconds / 60);
    const secs = totalSeconds % 60;
    return `${mins}:${String(secs).padStart(2, "0")}`;
}

function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
}

export function renderDormantMediaScrubBar(mediaEl) {
    const wrap = style(document.createElement("div"), `
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 8px 10px;
        border-radius: 8px;
        background: rgba(255,255,255,0.03);
        border: 1px solid ${CHROME.borderSoft};
    `);
    const track = style(document.createElement("div"), `
        position: relative;
        flex: 1 1 auto;
        height: 10px;
        border-radius: 999px;
        background: ${THEME.bg3};
        cursor: pointer;
        overflow: hidden;
    `);
    const fill = style(document.createElement("div"), `
        position: absolute;
        left: 0;
        top: 0;
        bottom: 0;
        width: 0;
        background: linear-gradient(90deg, ${THEME.accent}, ${THEME.accentHi});
    `);
    const thumb = style(document.createElement("div"), `
        position: absolute;
        top: 50%;
        width: 12px;
        height: 12px;
        border-radius: 50%;
        background: ${THEME.fg0};
        border: 1px solid rgba(0,0,0,0.35);
        transform: translate(-50%,-50%);
        left: 100%;
        pointer-events: none;
        box-shadow: 0 1px 3px rgba(0,0,0,0.35);
    `);
    fill.appendChild(thumb);
    track.appendChild(fill);
    const label = style(document.createElement("div"), `
        color: ${THEME.fg1};
        font-size: 10px;
        white-space: nowrap;
        min-width: 72px;
        text-align: right;
    `);
    wrap.append(track, label);

    let dragging = false;
    // When the user grabs the scrubber while the media is playing, pause for the
    // duration of the drag and resume on release — otherwise active playback keeps
    // overwriting the seeked currentTime and the scrub reads as unresponsive.
    let resumeAfterDrag = false;

    const duration = () => {
        const value = Number(mediaEl?.duration);
        return Number.isFinite(value) && value > 0 ? value : 0;
    };

    const updateUI = () => {
        const total = duration();
        const current = clamp(Number(mediaEl?.currentTime) || 0, 0, total || Number.MAX_SAFE_INTEGER);
        const ratio = total > 0 ? current / total : 0;
        fill.style.width = `${ratio * 100}%`;
        label.textContent = `${formatClockTime(current)} / ${formatClockTime(total)}`;
    };

    const seekFromClientX = (clientX) => {
        const total = duration();
        if (!total) return;
        const rect = track.getBoundingClientRect();
        const ratio = clamp((clientX - rect.left) / Math.max(1, rect.width), 0, 1);
        mediaEl.currentTime = ratio * total;
        updateUI();
    };

    const handlePointerMove = (event) => {
        if (!dragging) return;
        seekFromClientX(event.clientX);
    };

    const handlePointerUp = (event) => {
        if (!dragging) return;
        dragging = false;
        seekFromClientX(event.clientX);
        window.removeEventListener("mousemove", handlePointerMove);
        window.removeEventListener("mouseup", handlePointerUp);
        if (resumeAfterDrag) {
            resumeAfterDrag = false;
            try {
                const resume = mediaEl?.play?.();
                if (resume?.catch) resume.catch(() => {});
            } catch (_) { /* resume is best-effort */ }
        }
    };

    track.addEventListener("mousedown", (event) => {
        event.preventDefault();
        dragging = true;
        resumeAfterDrag = !!mediaEl && !mediaEl.paused;
        if (resumeAfterDrag) {
            try { mediaEl.pause(); } catch (_) { /* pause is best-effort */ }
        }
        seekFromClientX(event.clientX);
        window.addEventListener("mousemove", handlePointerMove);
        window.addEventListener("mouseup", handlePointerUp);
    });

    const mediaEvents = ["loadedmetadata", "durationchange", "timeupdate", "seeking", "play", "pause", "ended"];
    for (const eventName of mediaEvents) {
        mediaEl.addEventListener(eventName, updateUI);
    }
    updateUI();

    return {
        el: wrap,
        cleanup: () => {
            dragging = false;
            resumeAfterDrag = false;
            window.removeEventListener("mousemove", handlePointerMove);
            window.removeEventListener("mouseup", handlePointerUp);
            for (const eventName of mediaEvents) {
                mediaEl.removeEventListener(eventName, updateUI);
            }
        },
    };
}

function consumeDormantPointer(event, { preventDefault = false } = {}) {
    if (!event) return;
    if (preventDefault) {
        event.preventDefault();
    }
    event.stopPropagation();
    event.stopImmediatePropagation?.();
}

function clearDormantCanvas(canvas) {
    const ctx = canvas?.getContext?.("2d");
    if (!ctx || !canvas) return;
    ctx.fillStyle = THEME.bg0;
    ctx.fillRect(0, 0, Math.max(1, canvas.width || 1), Math.max(1, canvas.height || 1));
}

function drawDormantCanvasMessage(canvas, title, subtitle = "") {
    const ctx = canvas?.getContext?.("2d");
    if (!ctx || !canvas) return;
    const width = Math.max(1, canvas.width || 1);
    const height = Math.max(1, canvas.height || 1);
    clearDormantCanvas(canvas);
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = THEME.fg3;
    ctx.font = `400 ${Math.max(16, Math.floor(height / 12))}px ${FONT.mono}`;
    ctx.fillText(title, width / 2, height / 2 - (subtitle ? 12 : 0));
    if (subtitle) {
        ctx.fillStyle = THEME.fg2;
        ctx.font = `400 ${Math.max(11, Math.floor(height / 24))}px ${FONT.sans}`;
        ctx.fillText(subtitle, width / 2, height / 2 + 16);
    }
}

function loadDormantPreviewImage(cache, src, onReady) {
    if (!src) return null;
    const cached = cache.get(src);
    if (cached?.img) return cached.img;
    if (cached?.loading) return null;
    const img = new Image();
    cache.set(src, { img: null, loading: true });
    img.onload = () => {
        cache.set(src, { img, loading: false });
        onReady?.();
    };
    img.onerror = () => {
        cache.set(src, { img: null, loading: false });
        onReady?.();
    };
    img.src = src;
    return null;
}

// Per-item fit modes mirror server/media_helpers.py and the fullscreen viewport.
// Dormant is a separate renderer by design (dormant/fullscreen separation), so the
// per-mode branch is duplicated here rather than shared. Dormant draws no scene
// outline (intentionally out of scope).
const DORMANT_FIT_MODES = new Set(["fit", "pad_edge", "cover", "stretch"]);

function dormantFitOptions(item) {
    const mode = item?.fit_mode;
    return {
        fitMode: DORMANT_FIT_MODES.has(mode) ? mode : "pad_edge",
        cropPosition: item?.crop_position || "center",
    };
}

function drawDormantCanvasMedia(canvas, media, { opacity = 1, fitMode = "pad_edge", cropPosition = "center" } = {}) {
    const ctx = canvas?.getContext?.("2d");
    if (!ctx || !canvas || !media) return false;
    const mediaWidth = Math.max(
        1,
        parseInt(media.videoWidth, 10)
            || parseInt(media.naturalWidth, 10)
            || parseInt(media.width, 10)
            || 1
    );
    const mediaHeight = Math.max(
        1,
        parseInt(media.videoHeight, 10)
            || parseInt(media.naturalHeight, 10)
            || parseInt(media.height, 10)
            || 1
    );
    const canvasWidth = Math.max(1, canvas.width || 1);
    const canvasHeight = Math.max(1, canvas.height || 1);
    const mode = DORMANT_FIT_MODES.has(fitMode) ? fitMode : "pad_edge";
    const prevAlpha = ctx.globalAlpha;
    if (opacity < 1) ctx.globalAlpha = Math.max(0, opacity);
    try {
        if (mode === "stretch") {
            ctx.drawImage(media, 0, 0, canvasWidth, canvasHeight);
        } else if (mode === "cover") {
            const coverScale = Math.max(canvasWidth / mediaWidth, canvasHeight / mediaHeight);
            const srcW = Math.min(mediaWidth, canvasWidth / coverScale);
            const srcH = Math.min(mediaHeight, canvasHeight / coverScale);
            const xExtra = mediaWidth - srcW;
            const yExtra = mediaHeight - srcH;
            let sx = xExtra / 2;
            if (cropPosition === "left") sx = 0;
            else if (cropPosition === "right") sx = xExtra;
            let sy = yExtra / 2;
            if (cropPosition === "top") sy = 0;
            else if (cropPosition === "bottom") sy = yExtra;
            ctx.drawImage(media, sx, sy, srcW, srcH, 0, 0, canvasWidth, canvasHeight);
        } else {
            const scale = Math.min(canvasWidth / mediaWidth, canvasHeight / mediaHeight);
            const drawWidth = Math.max(1, Math.round(mediaWidth * scale));
            const drawHeight = Math.max(1, Math.round(mediaHeight * scale));
            const drawX = Math.floor((canvasWidth - drawWidth) / 2);
            const drawY = Math.floor((canvasHeight - drawHeight) / 2);
            ctx.drawImage(media, drawX, drawY, drawWidth, drawHeight);
            if (mode === "pad_edge") {
                const left = drawX;
                const top = drawY;
                const right = canvasWidth - (drawX + drawWidth);
                const bottom = canvasHeight - (drawY + drawHeight);
                if (left > 0.5) ctx.drawImage(media, 0, 0, 1, mediaHeight, 0, drawY, left, drawHeight);
                if (right > 0.5) ctx.drawImage(media, mediaWidth - 1, 0, 1, mediaHeight, drawX + drawWidth, drawY, right, drawHeight);
                if (top > 0.5) ctx.drawImage(media, 0, 0, mediaWidth, 1, drawX, 0, drawWidth, top);
                if (bottom > 0.5) ctx.drawImage(media, 0, mediaHeight - 1, mediaWidth, 1, drawX, drawY + drawHeight, drawWidth, bottom);
            }
        }
    } catch (error) {
        ctx.globalAlpha = prevAlpha;
        return false;
    }
    ctx.globalAlpha = prevAlpha;
    return true;
}

function buildDormantSummaryUrl(state) {
    const projectId = projectIdFromDir(state.projectDir);
    const params = new URLSearchParams();
    if (state.sceneId) params.set("scene_id", state.sceneId);
    params.set("selection_start", String(state.selectionStart || 0));
    params.set("selection_end", String(state.selectionEnd || 0));
    params.set("pre_context_frames", String(state.preContextFrames || 0));
    params.set("post_context_frames", String(state.postContextFrames || 0));
    return api.apiURL(`/sonder-editor/project/${projectId}/dormant_summary?${params.toString()}`);
}

function buildDormantAssetsUrl(projectDir) {
    return api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/assets/dormant?include_trashed=true`);
}

function buildQueueUrl(projectDir) {
    return api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/queue`);
}

function buildSceneUrl(projectDir, sceneId) {
    return api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/scenes/${sceneId}`);
}

function buildProjectUrl(projectDir) {
    return api.apiURL(`/sonder-editor/project/${encodeURIComponent(projectIdFromDir(projectDir))}`);
}

async function fetchProjectForHeal(projectDir) {
    const resp = await fetch(buildProjectUrl(projectDir));
    if (!resp.ok) {
        throw new Error(`Project fetch failed: ${resp.status}`);
    }
    return resp.json();
}

// Returns the project it read, so a following heal reuses it instead of fetching again.
// Like the audio heal below, it names the stored template it computed the grid for and
// skips a template this browser cannot resolve.
async function healProjectFrameConstraint(projectDir, settings = getEditorSettings()) {
    if (!projectDir) return null;
    const project = await fetchProjectForHeal(projectDir);
    const templateId = project?.template_id;
    if (!templateIdResolves(templateId, settings)) return project;
    const expected = resolveFrameConstraintForTemplate(templateId, settings);
    if (frameConstraintsEqual(expected, project?.frame_constraint)) return project;
    await sendProjectHeal(projectDir, { frame_constraint: expected, frame_constraint_template_id: templateId ?? null },
        "Frame-constraint self-heal failed");
    return project;
}

// A heal goes through the shared conflict handling with no owner (write pipeline
// Phase 5): the server re-checks its template guard on every attempt, so the retry is
// safe, and Phase 2 accepted that an unowned heal converges once.
async function sendProjectHeal(projectDir, body, failure) {
    const projectId = projectIdFromDir(projectDir);
    try {
        await postProjectJsonWithReconcile(buildProjectUrl(projectDir), {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        }, { projectId, retryOnConflict: true, maxAttempts: 2, owner: null });
    } catch (error) {
        throw new Error(`${failure}: ${error?.status || error?.message || "no answer"}`);
    }
}

// Projects the template's audio grid onto the project. Like every heal it never writes
// from a template this browser does not know (that would store "No Model Template"'s
// none over another browser's grid), and the server applies the value only while the
// project still uses the template it was computed for (checked on every attempt), so a
// retried or cross-tab heal cannot pair one template's grid with another template.
async function healProjectAudioConstraint(projectDir, project = null, settings = getEditorSettings()) {
    if (!projectDir) return;
    const current = project || await fetchProjectForHeal(projectDir);
    const templateId = current?.template_id;
    if (!templateIdResolves(templateId, settings)) return;
    const expected = resolveAudioConstraintForTemplate(templateId, settings);
    if (audioConstraintsEqual(expected, current?.audio_constraint)) return;
    await sendProjectHeal(projectDir, { audio_constraint: expected, audio_constraint_template_id: templateId ?? null },
        "Audio-constraint self-heal failed");
}

async function fetchJson(url, signal) {
    const resp = await fetch(url, { signal });
    if (!resp.ok) {
        throw new Error(`Request failed: ${resp.status}`);
    }
    return await resp.json();
}

function createDeferred() {
    let resolve;
    const promise = new Promise((onResolve) => {
        resolve = onResolve;
    });
    return { promise, resolve };
}

function assetIdsFromPayload(payload) {
    const assets = Array.isArray(payload)
        ? payload
        : (Array.isArray(payload?.assets) ? payload.assets : null);
    if (!assets) return null;
    return new Set(assets
        .map((asset) => String(asset?.asset_id || "").trim())
        .filter(Boolean));
}

function newAssetIdsSince(baselineIds, currentIds) {
    if (!(baselineIds instanceof Set) || !(currentIds instanceof Set)) return [];
    return [...currentIds].filter((assetId) => !baselineIds.has(assetId));
}

function isVideoLaneHidden(scene, trackIndex) {
    return laneHiddenInScene(scene, TRACK_TYPE.VIDEO, trackIndex || 0);
}

function isAudioLaneHidden(scene, laneIndex) {
    return laneHiddenInScene(scene, TRACK_TYPE.AUDIO, laneIndex || 0);
}

function isGuideTrackHidden(scene) {
    return laneHiddenInScene(scene, TRACK_TYPE.GUIDES, 0);
}

// What the dormant preview shows for a clip (media_display_source.js): a ready
// proxy, the original, or nothing ("blocked") when the original cannot play here.
function dormantVideoSource(projectDir, asset, sourcePath) {
    return displayVideoSource(projectIdFromDir(projectDir), asset, {
        original: () => buildProjectAssetViewURL(projectDir, sourcePath),
        proxy: (entry, rev) => proxyFileUrl(projectIdFromDir(projectDir), entry?.asset_id, rev),
    });
}

function pickPreviewTargetForFrame(projectDir, scene, assets, frame, fallbackDimensions = {}) {
    const fallbackFrame = Math.max(0, parseInt(frame, 10) || 0);
    const frameWidth = Math.max(0, parseInt(scene?.width, 10) || parseInt(fallbackDimensions.width, 10) || 0);
    const frameHeight = Math.max(0, parseInt(scene?.height, 10) || parseInt(fallbackDimensions.height, 10) || 0);
    const assetsByPath = new Map((assets || []).map(asset => [asset.path, asset]));
    const assetsById = new Map((assets || []).map(asset => [asset.asset_id, asset]));
    const isMissingAsset = (asset) => !asset || !!asset.missing;

    const activeClipRecords = (scene?.clips || [])
        .map((clip, index) => ({ clip, index }))
        .filter(({ clip }) => fallbackFrame >= clip.timeline_start_frame && fallbackFrame < clip.timeline_end_frame)
        .filter(({ clip }) => !clip.muted)
        .filter(({ clip }) => !clip.role || clip.role === "render")
        .filter(({ clip }) => !isVideoLaneHidden(scene, clip.track_index || 0));
    const activeClipByLane = new Map();
    for (const record of activeClipRecords) {
        const laneIndex = record.clip?.track_index || 0;
        const current = activeClipByLane.get(laneIndex);
        if (!current) {
            activeClipByLane.set(laneIndex, record);
            continue;
        }
        const nextStart = parseInt(record.clip?.timeline_start_frame, 10) || 0;
        const currentStart = parseInt(current.clip?.timeline_start_frame, 10) || 0;
        const nextEnd = parseInt(record.clip?.timeline_end_frame, 10) || 0;
        const currentEnd = parseInt(current.clip?.timeline_end_frame, 10) || 0;
        if (
            nextStart > currentStart
            || (nextStart === currentStart && nextEnd > currentEnd)
            || (nextStart === currentStart && nextEnd === currentEnd && record.index > current.index)
        ) {
            activeClipByLane.set(laneIndex, record);
        }
    }
    const activeClips = Array.from(activeClipByLane.values())
        .sort((a, b) => {
            const trackDelta = (b.clip?.track_index || 0) - (a.clip?.track_index || 0);
            if (trackDelta) return trackDelta;
            const startDelta = (b.clip?.timeline_start_frame || 0) - (a.clip?.timeline_start_frame || 0);
            if (startDelta) return startDelta;
            return b.index - a.index;
        })
        .map(({ clip }) => clip);

    let guide = null;
    let guideFrame = -1;
    if (!isGuideTrackHidden(scene)) {
        for (const item of (scene?.guide_frames || [])) {
            if (item.muted) continue;
            const frameIndex = item.frame_index === -1
                ? Math.max(0, (scene?.duration_frames || 1) - 1)
                : item.frame_index;
            if (frameIndex <= fallbackFrame && frameIndex >= guideFrame) {
                guide = item;
                guideFrame = frameIndex;
            }
        }
    }
    const guideAsset = guide ? assetsById.get(guide.asset_id) : null;
    const guidePreview = guideAsset && !isMissingAsset(guideAsset)
        ? {
            posterUrl: buildProjectAssetViewURL(projectDir, guideAsset.path),
            fit_mode: guide?.fit_mode,
            crop_position: guide?.crop_position,
        }
        : null;

    if (activeClips.length > 1) {
        const layers = activeClips
            .slice()
            .reverse()
            .map((clip) => {
                const asset = assetsByPath.get(clip.source_path);
                const source = !isMissingAsset(asset) ? dormantVideoSource(projectDir, asset, clip.source_path) : null;
                return {
                    key: clip.clip_id || `${clip.source_path}:${clip.timeline_start_frame || 0}:${clip.track_index || 0}`,
                    clip,
                    sourcePath: clip.source_path,
                    asset,
                    blocked: source?.variant === "blocked",
                    displayVariant: source?.variant || "",
                    displayRev: source?.rev || "",
                    mediaUrl: source && source.variant !== "blocked" ? source.url : "",
                    posterUrl: !isMissingAsset(asset) && asset?.has_thumbnail
                        ? api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/thumbnail/${asset.asset_id}`)
                        : null,
                    missing: isMissingAsset(asset),
                    opacity: Math.max(0, Math.min(1, Number(clip.opacity ?? 1))),
                };
            })
            .filter(layer => !layer.missing || layer.posterUrl);
        if (layers.length || guidePreview) {
            return {
                kind: "composite",
                label: `Frame ${fallbackFrame}`,
                subtitle: guidePreview ? `${activeClips.length} layers + guide` : `${activeClips.length} layers`,
                layers,
                guide: guidePreview,
                frameWidth,
                frameHeight,
            };
        }
        return {
            kind: "empty",
            label: `Frame ${fallbackFrame}`,
            subtitle: "Composite preview unavailable for the current layers.",
        };
    }

    if (activeClips.length === 1) {
        const clip = activeClips[0];
        const asset = assetsByPath.get(clip.source_path);
        if (isMissingAsset(asset)) {
            return {
                kind: "missing",
                label: "Missing Video",
                subtitle: asset?.name || clip.source_path.split(/[/\\]/).pop() || "Clip",
            };
        }
        const source = dormantVideoSource(projectDir, asset, clip.source_path);
        if (source.variant === "blocked") {
            const blocked = blockedState(projectIdFromDir(projectDir), asset);
            return {
                kind: "blocked",
                label: blocked.title,
                subtitle: asset?.name || clip.source_path.split(/[/\\]/).pop() || "Clip",
                displayKey: `blocked:${blocked.state}`,
            };
        }
        return {
            kind: "video",
            asset,
            displayVariant: source.variant,
            displayRev: source.rev,
            label: `Frame ${fallbackFrame}`,
            subtitle: asset?.name || clip.source_path.split(/[/\\]/).pop() || "Clip",
            key: clip.clip_id || `${clip.source_path}:${clip.timeline_start_frame || 0}:${clip.track_index || 0}`,
            posterUrl: asset?.has_thumbnail
                ? api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/thumbnail/${asset.asset_id}`)
                : null,
            mediaUrl: source.url,
            clip,
        };
    }

    if (guide) {
        if (isMissingAsset(guideAsset)) {
            return {
                kind: "missing",
                label: `Missing Guide ${guideFrame}`,
                subtitle: guideAsset?.name || guideAsset?.path?.split(/[/\\]/).pop() || "Guide asset entry not found.",
            };
        }
        if (guideAsset) {
            return {
                kind: "image",
                label: `Guide ${guideFrame}`,
                subtitle: guideAsset.name || guideAsset.path.split(/[/\\]/).pop() || "Guide",
                posterUrl: buildProjectAssetViewURL(projectDir, guideAsset.path),
                fit_mode: guide?.fit_mode,
                crop_position: guide?.crop_position,
            };
        }
    }

    return {
        kind: "empty",
        label: "No preview",
        subtitle: "No clip or guide at the current selection.",
    };
}

function pickPreviewTarget(projectDir, summary, scene, assets) {
    return pickPreviewTargetForFrame(
        projectDir,
        scene,
        assets,
        summary?.active_scene?.selection?.generation_start_frame || 0,
        {
            width: summary?.active_scene?.effective_width || summary?.active_scene?.width || 0,
            height: summary?.active_scene?.effective_height || summary?.active_scene?.height || 0,
        }
    );
}

class FullscreenEditorSession {
    constructor(controller) {
        this.controller = controller;
        this.editor = null;
        this._destroyed = false;
        this._destroyPromise = null;
    }

    mount() {
        if (this._destroyed || !this.controller.state.projectDir) return;

        const state = this.controller.state;
        const editor = new EditorWidget(this.controller.node, {
            controlsHost: this.controller.getControlsHost(),
            // Output Views: this page's runs and branch runs (fullscreen has none of its own).
            viewsHost: createCanvasViewsHost({ controller: this.controller, apiURL: path => api.apiURL(path),
                // The pane picker greys out a "seen" sampling node that is off or gone.
                nodeState: path => viewPathState(this.controller.node?.graph?.rootGraph || this.controller.node?.graph, path) }),
            onFullscreenExit: () => this._handleEditorClosed(),
            onMountInTab: () => this.controller.mountFullscreenInTab(),
            onWidgetValueChange: (name, value) => this.controller.onEditorWidgetValueChange(name, value),
            onWidgetStateApplied: (values) => this.controller._onFullscreenWidgetStateApplied(values),
        });

        this.editor = editor;
        editor.renderQueueActive = coerceBoolean(state.renderQueueActive, true);
        editor._setWidgetValue("render_queue_active", editor.renderQueueActive);
        editor.updateProject(state.projectDir);
        editor.activeSceneId = state.sceneId || "";
        editor.selectionStart = state.selectionStart || 0;
        editor.selectionEnd = state.selectionEnd || 0;
        editor._setPlayhead(state.selectionStart || 0, "open");
        this.controller._setWidgetValue("pre_context_frames", state.preContextFrames || 0);
        this.controller._setWidgetValue("post_context_frames", state.postContextFrames || 0);
        this.controller._setWidgetValue("mask_pre_offset", state.maskPreOffset || 0);
        this.controller._setWidgetValue("mask_post_offset", state.maskPostOffset || 0);
        editor._refreshContextInputs();
        // updateProject already read the queue (every host does, collapsed or not).
        editor._enterFullscreen();
    }

    refresh(keys = [], options = {}) {
        this.editor?.refresh(keys, options);
    }

    _handleEditorClosed() {
        void this.destroy(true);
    }

    destroy(fromEditor = false) {
        if (this._destroyed) return this._destroyPromise || Promise.resolve();
        this._destroyed = true;

        const editor = this.editor;
        this.editor = null;
        // Its Exit drain's writes stay its own until `editor.destroy()` retires
        // it (write pipeline Phase 2); the gate re-judges once it is gone.
        const closingOwner = editor?._writeOwner || null;
        if (closingOwner) this.controller._closingWriteOwners?.add(closingOwner);

        this._destroyPromise = (async () => {
            try {
                if (editor) {
                    if (!fromEditor && editor.isFullscreen) {
                        const exitCallback = editor.onFullscreenExit;
                        editor.onFullscreenExit = null;
                        if (typeof editor._requestExitFullscreen === "function") {
                            await editor._requestExitFullscreen({ reason: "controller_destroy" });
                        } else {
                            editor._exitFullscreen();
                        }
                        editor.onFullscreenExit = exitCallback;
                    }
                    editor.destroy();
                }
            } finally {
                if (closingOwner) {
                    this.controller._closingWriteOwners?.delete(closingOwner);
                    this.controller._projectUpdateGate?.reclassify();
                }
            }

            this.controller.onFullscreenSessionDestroyed(this);
        })();
        return this._destroyPromise;
    }
}

class DormantNodeCard {
    constructor(controller) {
        this.controller = controller;
        this.root = style(document.createElement("div"), `
            width: 100%;
            height: 100%;
            min-height: 0;
            box-sizing: border-box;
            display: flex;
            flex-direction: column;
            gap: 8px;
            padding: 8px;
            border: 1px solid ${CHROME.border};
            border-radius: 10px;
            background: linear-gradient(180deg, ${CHROME.panelRaised} 0%, ${CHROME.panelMuted} 100%);
            color: ${CHROME.text};
            font-family: ${FONT.sans};
            font-size: 11px;
            overflow: hidden;
        `);
        this.root.dataset.sonderEditor = "1";

        this._headerEl = this.root.appendChild(document.createElement("div"));
        this._badgeRowEl = this.root.appendChild(style(document.createElement("div"), `
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
        `));
        this._metaGridEl = this.root.appendChild(style(document.createElement("div"), `
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 6px;
        `));
        this._countsEl = this.root.appendChild(style(document.createElement("div"), `
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
        `));
        this._actionRowEl = this.root.appendChild(style(document.createElement("div"), `
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
        `));
        this._moduleContainerEl = this.root.appendChild(style(document.createElement("div"), `
            display: none;
            flex: 1 1 auto;
            min-height: 0;
            overflow: hidden;
        `));

        this._moduleButtons = {};
        this._mountedModuleId = "";
        this._mountedModuleData = null;
        this._mountedModuleLoading = false;
        this._mountedModuleError = "";
        this._moduleCleanup = null;
    }

    getElement() {
        return this.root;
    }

    teardown() {
        this._teardownModule();
    }

    render() {
        const state = this.controller.state;
        const summary = state.dormantSummary;
        const activeScene = summary?.active_scene;
        const assetCounts = summary?.asset_counts || {};
        const queueCounts = summary?.queue_counts || {};

        this._headerEl.innerHTML = "";
        const titleWrap = style(document.createElement("div"), `
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            gap: 8px;
        `);
        const titleText = style(document.createElement("div"), `
            min-width: 0;
            display: flex;
            flex-direction: column;
            gap: 2px;
        `);
        const projectTitle = style(document.createElement("div"), `
            font-size: 12px;
            font-weight: 700;
            color: ${CHROME.text};
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        `);
        projectTitle.textContent = summary?.name || state.projectName || "Sonder Editor";
        const sceneTitle = style(document.createElement("div"), `
            color: ${CHROME.textDim};
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        `);
        sceneTitle.textContent = activeScene?.name || (state.projectDir ? "No scene selected" : "Select a project");
        titleText.append(projectTitle, sceneTitle);
        titleWrap.appendChild(titleText);
        this._headerEl.appendChild(titleWrap);

        this._badgeRowEl.innerHTML = "";
        const badges = [];
        if (state.isFullscreenOpen) badges.push({ text: "Editor Active", state: "running" });
        if (state.activeOwner?.host_mode === "tab") {
            const orphaned = state.activeOwner?.status === "orphaned";
            badges.push({
                text: orphaned ? "Mounted Tab Stale" : "Mounted Tab",
                state: orphaned ? "pending" : "running",
            });
        }
        if (state.activeOwner && state.activeOwner.host_mode !== "tab" && !this.controller._ownsSession(state.activeOwner)) {
            badges.push({ text: "Owned", state: "pending" });
        }
        if ((queueCounts.running || 0) > 0) badges.push({ text: `${queueCounts.running} Running`, state: "running" });
        if ((queueCounts.pending || 0) > 0) badges.push({ text: `${queueCounts.pending} Pending`, state: "pending" });
        if (!badges.length && summary) badges.push({ text: "Idle", state: "idle" });
        for (const badge of badges) {
            this._badgeRowEl.appendChild(makeStatusPill(badge.text, badge.state));
        }

        this._metaGridEl.innerHTML = "";
        const rows = [
            ["Resolution", activeScene ? `${activeScene.effective_width}×${activeScene.effective_height}` : "—"],
            ["FPS", activeScene ? String(activeScene.effective_fps || summary?.fps || 24) : "—"],
            ["Duration", activeScene ? formatDurationFrames(activeScene.duration_frames) : "—"],
            ["Selection", activeScene?.selection?.label || "—"],
        ];
        for (const [label, value] of rows) {
            const cell = style(document.createElement("div"), `
                padding: 6px 8px;
                border-radius: 6px;
                background: rgba(255,255,255,0.04);
                border: 1px solid ${CHROME.borderSoft};
                min-width: 0;
            `);
            const keyEl = style(document.createElement("div"), `
                color: ${CHROME.textDim};
                font-size: 10px;
                margin-bottom: 2px;
            `);
            keyEl.textContent = label;
            const valueEl = style(document.createElement("div"), `
                color: ${CHROME.text};
                overflow: hidden;
                text-overflow: ellipsis;
                white-space: nowrap;
            `);
            valueEl.textContent = value;
            cell.append(keyEl, valueEl);
            this._metaGridEl.appendChild(cell);
        }

        this._countsEl.innerHTML = "";
        const chips = [
            `Scenes ${summary?.scene_count || 0}`,
            formatCountLabel("V", assetCounts.video),
            formatCountLabel("I", assetCounts.image),
            formatCountLabel("A", assetCounts.audio),
            formatCountLabel("R", assetCounts.artifact),
            `Queue ${queueCounts.total || 0}`,
        ];
        for (const text of chips) {
            const chip = style(document.createElement("span"), `
                padding: 3px 7px;
                border-radius: 5px;
                background: rgba(255,255,255,0.05);
                border: 1px solid ${CHROME.borderSoft};
                color: #c9d0d6;
            `);
            chip.textContent = text;
            this._countsEl.appendChild(chip);
        }

        this._actionRowEl.innerHTML = "";
        const owner = state.activeOwner || null;
        const ownedByThis = this.controller._ownsSession(owner);
        const ownedByTab = owner?.host_mode === "tab";
        const ownedExternally = !!owner && !ownedByThis && !ownedByTab;
        const pendingHandoff = !!state.pendingTabHandoff;
        // No host key until the workflow's load settles (Phase 1b.1).
        const workflowLoading = !!state.projectDir && !this.controller._workflowTabId;
        // A tab re-homed from another browser tab: this page cannot raise its window.
        const tabElsewhere = ownedByTab && !!owner.canvas_instance_id
            && owner.canvas_instance_id !== this.controller._canvasInstanceId;
        const actionLabel = workflowLoading
            ? "Workflow still loading"
            : pendingHandoff
                ? "Waiting for Tab"
                : state.isFullscreenOpen
                    ? "Editor Active"
                    : tabElsewhere
                        ? "Switch to the editor tab"
                        : ownedByTab
                            ? "Open Mounted Editor"
                            : ownedExternally
                                ? "Owned by Workflow"
                                : "Open Editor";
        const actionDisabled = !state.projectDir || workflowLoading || state.isFullscreenOpen || pendingHandoff
            || ownedExternally || tabElsewhere;
        const openBtn = style(document.createElement("button"), `
            ${buttonStyle((state.isFullscreenOpen || ownedByTab || ownedExternally || pendingHandoff) ? "subtle" : "primary")}
            cursor: ${state.projectDir && !actionDisabled ? "pointer" : "default"};
        `);
        openBtn.textContent = actionLabel;
        openBtn.disabled = actionDisabled;
        if (tabElsewhere) openBtn.title = "The editor tab was opened from another ComfyUI tab. Switch to it in your browser.";
        openBtn.addEventListener("click", () => {
            if (ownedByTab) this.controller.focusMountedTab();
            else this.controller.openFullscreen();
        });
        this._actionRowEl.appendChild(openBtn);
        if (owner && !ownedByThis) {
            const ownerLine = style(document.createElement("div"), `
                color: ${CHROME.textDim};
                font-size: 10px;
                display: flex;
                align-items: center;
                gap: 8px;
            `);
            const text = document.createElement("span");
            const ownerStatus = owner?.status === "orphaned" ? " (stale)" : "";
            text.textContent = ownedByTab
                ? `Mounted tab${ownerStatus}: ${owner.workflow_label || "Persistent editor tab"}`
                : `Owner${ownerStatus}: ${owner.workflow_label || owner.host_mode || "editor"}`;
            ownerLine.appendChild(text);
            const release = style(document.createElement("button"), `
                ${buttonStyle("ghost")}
                padding: 2px 6px;
                font-size: 10px;
            `);
            release.textContent = "Force Release";
            release.addEventListener("click", () => this.controller.forceReleaseOwner(owner));
            ownerLine.appendChild(release);
            this._actionRowEl.appendChild(ownerLine);
        }
        // Editor tabs of this node and workflow whose canvas closed, that could not
        // follow this one on their own (several, or the old canvas still lingering).
        const stranded = !owner && Array.isArray(state.strandedTabs) ? state.strandedTabs : [];
        if (stranded.length && !state.isFullscreenOpen && !pendingHandoff) {
            const strandedLine = style(document.createElement("div"), `
                color: ${CHROME.textDim};
                font-size: 10px;
                display: flex;
                flex-wrap: wrap;
                align-items: center;
                gap: 6px;
            `);
            const text = document.createElement("span");
            text.textContent = "An editor tab for this node is open in another browser tab.";
            strandedLine.appendChild(text);
            for (const tab of stranded) {
                const reconnect = style(document.createElement("button"), `
                    ${buttonStyle("ghost")}
                    padding: 2px 6px;
                    font-size: 10px;
                `);
                reconnect.textContent = stranded.length > 1
                    ? `Reconnect ${tab.workflow_label || "editor tab"}`
                    : "Reconnect it";
                reconnect.addEventListener("click", () => this.controller.reconnectStrandedTab(tab));
                strandedLine.appendChild(reconnect);
            }
            this._actionRowEl.appendChild(strandedLine);
        }

        for (const moduleId of ["assets", "preview", "queue"]) {
            const isExpanded = state.expandedModuleId === moduleId;
            const btn = style(document.createElement("button"), `
                ${buttonStyle(isExpanded ? "active" : "muted")}
                cursor: ${state.projectDir ? "pointer" : "default"};
            `);
            btn.textContent = moduleId.charAt(0).toUpperCase() + moduleId.slice(1);
            btn.disabled = !state.projectDir;
            btn.addEventListener("click", () => this.controller.toggleModule(moduleId));
            this._actionRowEl.appendChild(btn);
            this._moduleButtons[moduleId] = btn;
        }

        this._renderModuleState();
    }

    _applyModuleContainerSizing(moduleId) {
        this._moduleContainerEl.dataset.sonderModuleSizing = this.getModuleHostSizing(moduleId);
        style(this._moduleContainerEl, `
            display: flex;
            flex-direction: column;
            flex: 1 1 auto;
            min-height: 0;
            border-top: 1px solid ${CHROME.border};
            padding-top: 8px;
            box-sizing: border-box;
            overflow: hidden;
        `);
    }

    _getModuleDef(moduleId) {
        return moduleId ? (this.controller.modules?.[moduleId] || null) : null;
    }

    getModuleHostSizing(moduleId) {
        const moduleDef = this._getModuleDef(moduleId);
        return moduleDef?.hostSizing || "auto";
    }

    isFillModule(moduleId) {
        return this.getModuleHostSizing(moduleId) === "fill";
    }

    shouldAutoResizeNode(moduleId) {
        return shouldAutoResizeDormantModule(moduleId, this._getModuleDef(moduleId));
    }

    measureAutoResizeWidgetHeight() {
        const root = this.root;
        if (!root) return DORMANT_WIDGET_FLOOR;

        let measured = Math.max(
            root.scrollHeight || 0,
            root.offsetHeight || 0,
            root.clientHeight || 0,
            DORMANT_WIDGET_FLOOR
        );

        const moduleEl = this._moduleContainerEl;
        if (moduleEl && moduleEl.style.display !== "none") {
            const rootStyle = window.getComputedStyle(root);
            const paddingBottom = parseFloat(rootStyle.paddingBottom) || 0;
            measured = Math.max(
                measured,
                (moduleEl.offsetTop || 0) + (moduleEl.scrollHeight || 0) + paddingBottom
            );
        }

        return Math.ceil(measured);
    }

    _measureAvailableModuleHeight() {
        const rootHeight = this.root.clientHeight || this.root.offsetHeight || 0;
        if (!rootHeight) return 0;

        const rootRect = this.root.getBoundingClientRect();
        const containerRect = this._moduleContainerEl.getBoundingClientRect();
        const layoutWidth = this.root.offsetWidth || this.root.clientWidth || 0;
        const layoutHeight = this.root.offsetHeight || this.root.clientHeight || 0;
        let visualScale = 1;
        if (layoutWidth > 0 && rootRect.width > 0) {
            visualScale = rootRect.width / layoutWidth;
        } else if (layoutHeight > 0 && rootRect.height > 0) {
            visualScale = rootRect.height / layoutHeight;
        }
        if (!Number.isFinite(visualScale) || visualScale <= 0) {
            visualScale = 1;
        }
        const rootStyle = window.getComputedStyle(this.root);
        const paddingBottom = parseFloat(rootStyle.paddingBottom) || 0;
        const containerTop = Math.max(
            0,
            ((containerRect.top - rootRect.top) / visualScale) - (this.root.clientTop || 0)
        );
        return Math.max(0, Math.floor(rootHeight - paddingBottom - containerTop));
    }

    syncModuleContainerHeight() {
        const moduleId = this.controller.state.expandedModuleId;
        if (!moduleId || this._moduleContainerEl.style.display === "none") return;
        this._applyModuleContainerSizing(moduleId);
        if (!this.isFillModule(moduleId)) {
            this._moduleContainerEl.style.height = "";
            this._moduleContainerEl.style.maxHeight = "";
            return;
        }
        const availableHeight = this._measureAvailableModuleHeight();
        this._moduleContainerEl.style.height = availableHeight > 0 ? `${availableHeight}px` : "";
        this._moduleContainerEl.style.maxHeight = availableHeight > 0 ? `${availableHeight}px` : "";
    }

    _renderModuleState() {
        const state = this.controller.state;
        const moduleId = state.expandedModuleId;
        const moduleStatus = moduleId ? this.controller.moduleStatus[moduleId] : null;
        const moduleData = moduleId ? this.controller.moduleCache[moduleId] : null;
        const loading = !!moduleStatus?.loading;
        const error = moduleStatus?.error || "";
        const shouldAutoResizeNode = this.shouldAutoResizeNode(moduleId);

        if (!moduleId) {
            this._teardownModule();
            this._moduleContainerEl.style.display = "none";
            this.controller.queueResize();
            return;
        }

        if (!moduleData && !loading && !error) {
            this.controller._loadModule(moduleId);
        }

        const shouldRemount =
            this._mountedModuleId !== moduleId ||
            this._mountedModuleData !== moduleData ||
            this._mountedModuleLoading !== loading ||
            this._mountedModuleError !== error;

        // Only the data object changed: a module that can take new data in
        // place keeps its instance. The asset gallery must -- its pending
        // paints and serial write chain live on the instance, and every asset
        // write replaces the cached list object before this runs.
        const dataOnly = shouldRemount
            && this._mountedModuleId === moduleId && !loading && !error
            && !this._mountedModuleLoading && !this._mountedModuleError
            && !!this._mountedModuleData && !!moduleData;
        if (dataOnly && this.controller.modules[moduleId]?.update?.(moduleData, this.controller) === true) {
            this._mountedModuleData = moduleData;
        }

        if (!shouldRemount || this._mountedModuleData === moduleData) {
            if (shouldAutoResizeNode) {
                this.controller.queueResize();
            } else {
                this.syncModuleContainerHeight();
            }
            return;
        }

        this._teardownModule();
        this._moduleContainerEl.innerHTML = "";
        this._applyModuleContainerSizing(moduleId);

        if (loading) {
            const loadingEl = style(document.createElement("div"), `
                padding: 10px;
                border-radius: 6px;
                background: rgba(255,255,255,0.04);
                border: 1px solid ${CHROME.borderSoft};
                color: ${CHROME.textDim};
            `);
            loadingEl.textContent = "Loading…";
            this._moduleContainerEl.appendChild(loadingEl);
        } else if (error) {
            const errorEl = style(document.createElement("div"), `
                padding: 10px;
                border-radius: 6px;
                background: ${CHROME.dangerSoft};
                border: 1px solid ${CHROME.dangerBorder};
                color: ${CHROME.dangerText};
            `);
            errorEl.textContent = error;
            this._moduleContainerEl.appendChild(errorEl);
        } else if (moduleData) {
            const moduleDef = this.controller.modules[moduleId];
            const cleanup = moduleDef.mount(this._moduleContainerEl, moduleData, this.controller);
            this._moduleCleanup = typeof cleanup === "function" ? cleanup : null;
        }

        this._mountedModuleId = moduleId;
        this._mountedModuleData = moduleData;
        this._mountedModuleLoading = loading;
        this._mountedModuleError = error;
        if (shouldAutoResizeNode) {
            this.controller.queueResize();
        } else {
            this.syncModuleContainerHeight();
        }
    }

    _teardownModule() {
        if (this._moduleCleanup) {
            this._moduleCleanup();
            this._moduleCleanup = null;
        }
        this._mountedModuleId = "";
        this._mountedModuleData = null;
        this._mountedModuleLoading = false;
        this._mountedModuleError = "";
        this._moduleContainerEl.innerHTML = "";
    }
}

// What the card folds from a write's answer: only the fields that write changes, as
// the fullscreen host does (`_committedAssetFields`, and a metadata write's own
// keys). A field it did not change may be older in the answer than in a list read
// that landed meanwhile (another window's rename), and the list record stays lean.
const PLACEMENT_FIELDS = ["folder", "trashed_at", "trash_previous_folder"];

function pickAssetFields(record, keys) {
    const fields = {};
    for (const key of keys) {
        if (record && record[key] !== undefined) fields[key] = record[key];
    }
    return fields;
}

/**
 * The placement fields of the committed records a gallery write answers with
 * (`assets`: Trash and Restore since write pipeline Phase 2, bulk move and folder
 * rename since Phase 5), by id. Null for an answer without them: a server older
 * than this page, until it restarts. Expiry: once no supported server answers these
 * writes without records.
 */
function committedGalleryFields(payload) {
    if (!Array.isArray(payload?.assets)) return null;
    return Object.fromEntries(payload.assets.filter((record) => record?.asset_id)
        .map((record) => [record.asset_id, pickAssetFields(record, PLACEMENT_FIELDS)]));
}

export class EditorNodeController {
    constructor(node, projectWidget, { app = null } = {}) {
        this._controlsApp = app;
        this._controlsHost = null;
        installProjectVersionFetchPatch();
        // The dormant card's identity for its own writes, and the owners of
        // editors still closing (write pipeline Phase 2): the project update gate
        // skips a refresh only for a commit one of these adopted.
        this._writeOwner = createWriteOwner("controller");
        this._closingWriteOwners = new Set();
        this._projectUpdateGate = null;
        this.node = node;
        this.projectWidget = projectWidget;
        this.projectName = projectWidget?.value || "";
        this.moduleCache = {};
        this.state = {
            projectDir: "",
            projectName: projectWidget?.value || "",
            sceneId: this._getWidgetValue("scene_id", ""),
            selectionStart: this._getWidgetValue("selection_start", 0),
            selectionEnd: this._getWidgetValue("selection_end", 0),
            preContextFrames: this._getWidgetValue("pre_context_frames", 0),
            postContextFrames: this._getWidgetValue("post_context_frames", 0),
            maskPreOffset: this._getWidgetValue("mask_pre_offset", 0),
            maskPostOffset: this._getWidgetValue("mask_post_offset", 0),
            renderQueueActive: coerceBoolean(this._getWidgetValue("render_queue_active", true), true),
            dormantSummary: null,
            moduleCache: this.moduleCache,
            isFullscreenOpen: false,
            activeOwner: null,
            sessionStatus: "",
            lastOwnerSignature: "",
            canvasHostConnected: false,
            syncConnectionState: "closed",
            pendingTabHandoff: null,
            expandedModuleId: "",
            _projectReadyQueue: [],
        };
        this.moduleStatus = {
            assets: { loading: false, error: "" },
            preview: { loading: false, error: "" },
            queue: { loading: false, error: "" },
        };
        this._moduleLoadAborters = {};
        this._summaryRefreshActive = null;
        this._summaryRefreshPending = null;
        this._summaryRefreshSeq = 0;
        this._projectGeneration = 0;
        this._activeDormantAssetGallery = null;
        this._previewStateRefreshTimer = null;
        this._pendingPreviewRefreshKeys = new Set();
        this.fullscreenSession = null;
        this._releaseGraphPreviewOwnership = null;
        this._preFullscreenModuleId = "";
        this.modules = this._buildModules();
        this.card = new DormantNodeCard(this);
        this.root = this.card.getElement();
        this._height = 190;
        this._resizeScheduled = false;
        this._programmaticResize = false;
        this._destroyed = false;
        this._knownAssetIds = null;
        this._knownAssetIdsProjectDir = "";
        this._bridgeAssetSettleSession = null;
        this._frameConstraintHealedFor = "";
        this._audioConstraintHealedFor = "";
        this._editorSessionId = newEditorSessionId("fullscreen");
        // This session as other pages see it; the server names it on a claim, a seed or a subscribe.
        this._editorSessionTag = "";
        this._sessionHeartbeatTimer = null;
        this._suppressNextSessionRelease = false;
        this._syncConnection = null;
        this._syncProjectId = "";
        this._syncHostId = "";
        this._syncSourceNodeId = "";
        this._syncRetryTimer = null;
        this._syncSubscribed = false;
        this._widgetStatePollTimer = null;
        this._widgetStatePollInFlight = false;
        this._canvasHostHeartbeatTimer = null;
        this._ownerPollTimer = null;
        this._ownerPollIntervalMs = 0;
        this._ownerPollInFlight = false;
        this._ownerPollQueued = false;
        this._pendingHandoffTimer = null;
        this._pendingHandoffWindow = null;
        // The workflow tab this Editor sits in (workflow_tab_id.js), known while its
        // workflow is on screen; without it there is no host key (Phase 1b.1).
        this._workflowTabId = "";
        this._workflow = null;
        this._wasOffScreen = false;
        this._fullscreenClaim = null;
        this._stopWorkflowChecks = workflowTabIds().onSettle(() => this._reconcileWorkflow());
        this._widgetStateSeeded = false;
        this.state.strandedTabs = [];
        this._cachedHostNodeId = "";
        this._cachedHostId = "";
        this._mountedTabWindowName = `sonder-editor-tab-${randomToken(8)}`;
        this._diagEvents = [];
        this._diagBoot = null;
        this._diagHotkeyUnregister = null;
        this._diagClearHook = () => this._clearDiagEvents();
        // Register hotkey unconditionally; handler checks flag at press time.
        this._registerDiagHotkey();
        this._registerDiagClearHook();
        this._diagBootIfNeeded();
    }

    _registerDiagClearHook() {
        // Self-register into the shared window.SonderClearDiag() registry so the
        // console command can reset this controller's diag ring without a reload.
        if (typeof window === "undefined") return;
        if (!(window.__SONDER_DIAG_CLEARERS instanceof Set)) {
            window.__SONDER_DIAG_CLEARERS = new Set();
        }
        window.__SONDER_DIAG_CLEARERS.add(this._diagClearHook);
    }

    _clearDiagEvents() {
        this._diagEvents.length = 0;
        this._diagBoot = null;
        this._diagBootIfNeeded();
    }

    _diagBootIfNeeded() {
        if (!isSessionDiagEnabled() || this._diagBoot) return;
        this._diagBoot = {
            kind: "boot",
            t_wall: Date.now(),
            t_mono: performance.now(),
            build_marker: `canvas:${this._editorSessionId || ""}`,
            canvas_instance_id: this._canvasInstanceId,
            capture_id: currentSessionDiagCaptureId(),
        };
        this._diagEvents.push({ ...this._diagBoot });
    }

    _recordDiagEvent(kind, payload = {}) {
        if (!isSessionDiagEnabled()) return;
        this._diagBootIfNeeded();
        if (!this._diagHotkeyUnregister) this._registerDiagHotkey();
        if (this._diagEvents.length >= SESSION_DIAG_RING_MAX) {
            this._diagEvents.shift();
        }
        this._diagEvents.push({
            t_wall: Date.now(),
            t_mono: performance.now(),
            kind,
            capture_id: currentSessionDiagCaptureId(),
            ...payload,
        });
    }

    _logRender(reason = "") {
        if (!isSessionDiagEnabled()) return;
        let caller = reason;
        if (!caller) {
            const stack = (new Error()).stack || "";
            const lines = stack.split("\n");
            caller = (lines[2] || "").trim();
        }
        this._recordDiagEvent("render", { caller });
    }

    _registerDiagHotkey() {
        // Register unconditionally — flag check happens inside the handler so the
        // hotkey works even if the user flips `window.SONDER_DEBUG_SESSION` on
        // after the controller was constructed.
        if (this._diagHotkeyUnregister) {
            try { this._diagHotkeyUnregister(); } catch (_) {}
            this._diagHotkeyUnregister = null;
        }
        try {
            this._diagHotkeyUnregister = registerKeyboardConsumer({
                id: `session-diag-dump:${this._editorSessionId}`,
                priority: KEYBOARD_PRIORITY?.EDITOR ?? 10,
                keydown: (event) => {
                    if (!isSessionDiagEnabled()) return false;
                    if (!event.ctrlKey || !event.altKey || !event.shiftKey) return false;
                    if (String(event.key || "").toLowerCase() !== "d") return false;
                    this._dumpSessionDiagnostics().catch(() => {});
                    return true;
                },
            });
        } catch (_) {
            this._diagHotkeyUnregister = null;
        }
    }

    async _dumpSessionDiagnostics() {
        const projectDir = this.state?.projectDir || "";
        let backendDiag = null;
        if (projectDir) {
            try {
                const response = await fetch(`/sonder-editor/session/${encodeURIComponent(projectDir)}/diag`);
                if (response.ok) backendDiag = await response.json();
            } catch (_) { backendDiag = null; }
        }
        const canvasDiag = (typeof window !== "undefined" && window.__SONDER_CANVAS_DIAG) || null;
        const bundle = {
            captured_at_wall: Date.now(),
            captured_at_mono: performance.now(),
            actor: "canvas_controller",
            session_id: this._editorSessionId,
            project_dir: projectDir,
            controller: {
                boot: this._diagBoot ? { ...this._diagBoot } : null,
                events: this._diagEvents.slice(),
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
            console.info("[Sonder Session Diag] Copied diagnostic bundle to clipboard:", bundle);
        } catch (_) {
            try {
                const blob = new Blob([json], { type: "application/json" });
                const url = URL.createObjectURL(blob);
                const anchor = document.createElement("a");
                anchor.href = url;
                anchor.download = `sonder-session-diag-canvas-${new Date().toISOString().replace(/[:.]/g, "-")}.json`;
                document.body.appendChild(anchor);
                anchor.click();
                document.body.removeChild(anchor);
                setTimeout(() => URL.revokeObjectURL(url), 5000);
                console.info("[Sonder Session Diag] Downloaded diagnostic bundle:", bundle);
            } catch (err) {
                console.warn("[Sonder Session Diag] Failed to copy/download diagnostic bundle:", err);
            }
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._stopWorkflowChecks?.();
        retireWriteOwner(this._writeOwner);
        this._controlsHost?.destroy();
        this._controlsHost = null;
        this._controlsApp = null;
        this._resetBridgeAssetTracking({ clearKnown: true });
        this._releaseGraphPreviewSuppression();

        if (this._diagHotkeyUnregister) {
            try { this._diagHotkeyUnregister(); } catch (_) {}
            this._diagHotkeyUnregister = null;
        }
        if (typeof window !== "undefined" && window.__SONDER_DIAG_CLEARERS instanceof Set && this._diagClearHook) {
            window.__SONDER_DIAG_CLEARERS.delete(this._diagClearHook);
        }
        this._diagEvents.length = 0;

        clearTimeout(this._previewStateRefreshTimer);
        this._previewStateRefreshTimer = null;
        this._pendingPreviewRefreshKeys.clear();

        for (const moduleId of Object.keys(this._moduleLoadAborters)) {
            this._abortModuleLoad(moduleId);
        }

        clearTimeout(this._pendingHandoffTimer);
        this._pendingHandoffTimer = null;
        this._pendingHandoffWindow = null;
        this._teardownProjectSync();
        this.card.teardown();

        if (this.fullscreenSession) {
            const session = this.fullscreenSession;
            this.fullscreenSession = null;
            session.destroy();
        } else {
            this._releaseFullscreenSession();
        }

        this.state._projectReadyQueue.length = 0;
    }

    getControlsHost() {
        if (this._destroyed) return null;
        if (!this._controlsHost) {
            // Editor settings are written by EditorWidget's panel adapter
            // (editor_settings.js controlsPanelSettingPatch), not by the host.
            this._controlsHost = createCanvasControlsHost({
                app: this._controlsApp, api, getEditorNode: () => this.node,
            });
        }
        return this._controlsHost;
    }

    getElement() {
        return this.root;
    }

    getHeight() {
        return this._height;
    }

    render() {
        if (this._destroyed) return;
        this._logRender();
        this.card.render();
    }

    handleNodeResize() {
        if (this._destroyed) return;
        if (this._programmaticResize) {
            this.card.syncModuleContainerHeight?.();
            return;
        }
        if (this.node?._sonderLoadedSize && !this.node?._sonderInitializedSize) {
            this.card.syncModuleContainerHeight?.();
            return;
        }
        this._adoptNodeHeight(this.node.size?.[1]);
    }

    _nodeOverhead() {
        return computeNodeOverhead(this.node.computeSize?.());
    }

    _minimumNodeHeight() {
        return nodeHeightFromWidgetHeight(DORMANT_WIDGET_FLOOR, this._nodeOverhead());
    }

    _adoptNodeHeight(nodeHeight = this.node.size?.[1]) {
        if (this._destroyed) return this._height;
        const totalNodeHeight = Math.max(0, Number(nodeHeight) || 0);
        if (totalNodeHeight <= 0) return this._height;
        this._height = widgetHeightFromNodeHeight(totalNodeHeight, this._nodeOverhead());
        this.card.syncModuleContainerHeight?.();
        return this._height;
    }

    getMinimumNodeHeight() {
        return this._minimumNodeHeight();
    }

    adoptLoadedNodeHeight() {
        this._adoptNodeHeight(this.node.size?.[1]);
    }

    // Wraps node.setSize in _programmaticResize so handleNodeResize treats it
    // as programmatic. Per durable_rules.md > Dormant Resize Contract.
    setNodeSizeProgrammatic(width, height, { adoptHeight = false } = {}) {
        if (this._destroyed) return false;
        if (Array.isArray(width)) {
            const size = width;
            const options = height && typeof height === "object" ? height : {};
            return this.setNodeSizeProgrammatic(size[0], size[1], options);
        }
        const w = Math.max(0, Number(width) || 0);
        const h = Math.max(0, Number(height) || 0);
        const currentW = Math.max(0, Number(this.node.size?.[0]) || 0);
        const currentH = Math.max(0, Number(this.node.size?.[1]) || 0);
        if (Math.abs(currentW - w) <= 0.5 && Math.abs(currentH - h) <= 0.5) {
            if (adoptHeight) this._adoptNodeHeight(h);
            return false;
        }
        this._programmaticResize = true;
        try {
            this.node.setSize?.([w, h]);
        } finally {
            this._programmaticResize = false;
        }
        if (adoptHeight) this._adoptNodeHeight(h);
        return true;
    }

    queueResize() {
        if (this._destroyed || this._resizeScheduled) return;
        this._resizeScheduled = true;
        requestAnimationFrame(() => {
            this._resizeScheduled = false;
            if (this._destroyed) return;
            if (this.state.isFullscreenOpen) return;
            if (this.root.style.display === "none") return;
            const expandedModuleId = this.state.expandedModuleId;
            // queueResize only drives node height when an auto-resize module is mounted.
            // No-module and manual-module states leave node height to the user — required
            // for workflow-loaded sizes to survive collapse/expand cycles.
            if (!expandedModuleId || !this.card.shouldAutoResizeNode?.(expandedModuleId)) {
                this.card.syncModuleContainerHeight?.();
                return;
            }
            const currentWidth = Math.max(DORMANT_NODE_MIN_WIDTH, this.node.size?.[0] || 0);
            const currentHeight = Math.max(0, this.node.size?.[1] || 0);
            this.card.syncModuleContainerHeight?.();
            const autoSize = computeAutoResizeNodeHeight({
                currentNodeHeight: currentHeight,
                measuredWidgetHeight: this.card.measureAutoResizeWidgetHeight?.(),
                overhead: this._nodeOverhead(),
            });
            this._height = autoSize.widgetHeight;
            if (autoSize.shouldResize) {
                this.setNodeSizeProgrammatic(currentWidth, autoSize.nodeHeight);
            }
        });
    }

    _buildModules() {
        // `hostSizing` controls the module container; `nodeResize` controls whether the node grows to content.
        return {
            assets: {
                id: "assets",
                title: "Assets",
                hostSizing: "fill",
                nodeResize: "manual",
                resourceTier: "light",
                load: async (controller, signal) => await controller._loadDormantAssets(signal),
                mount: (container, data, controller) => controller._mountAssetsModule(container, data),
                update: (data, controller) => controller._updateAssetsModule(data),
                collapseCleanup: () => {},
                invalidate: (keys) => keys.some(key => key === "project" || key === "assets" || key === "scene"),
            },
            preview: {
                id: "preview",
                title: "Preview",
                hostSizing: "fill",
                nodeResize: "manual",
                resourceTier: "media",
                load: async (controller, signal) => await controller._loadPreviewModule(signal),
                mount: (container, data, controller) => controller._mountPreviewModule(container, data),
                collapseCleanup: () => {},
                invalidate: (keys) => keys.some(key => key === "project" || key === "scene" || key === "assets" || key === "queue" || key === "preview"),
            },
            queue: {
                id: "queue",
                title: "Queue",
                hostSizing: "fill",
                nodeResize: "manual",
                resourceTier: "light",
                load: async (controller, signal) => await controller._loadQueueModule(signal),
                mount: (container, data, controller) => controller._mountQueueModule(container, data),
                collapseCleanup: () => {},
                invalidate: (keys) => keys.some(key => key === "project" || key === "queue"),
            },
        };
    }

    _getWidgetValue(name, defaultValue = 0) {
        const widget = this.node.widgets?.find(w => w.name === name);
        return widget ? widget.value : defaultValue;
    }

    _setWidgetValue(name, value) {
        const widget = this.node.widgets?.find(w => w.name === name);
        if (widget) {
            widget.value = value;
        }
    }

    syncStateFromWidgets() {
        this.state.sceneId = this._getWidgetValue("scene_id", "");
        this.state.selectionStart = Math.max(0, parseInt(this._getWidgetValue("selection_start", 0), 10) || 0);
        this.state.selectionEnd = Math.max(0, parseInt(this._getWidgetValue("selection_end", 0), 10) || 0);
        this.state.preContextFrames = Math.max(0, parseInt(this._getWidgetValue("pre_context_frames", 0), 10) || 0);
        this.state.postContextFrames = Math.max(0, parseInt(this._getWidgetValue("post_context_frames", 0), 10) || 0);
        this.state.maskPreOffset = Math.max(0, parseInt(this._getWidgetValue("mask_pre_offset", 0), 10) || 0);
        this.state.maskPostOffset = Math.max(0, parseInt(this._getWidgetValue("mask_post_offset", 0), 10) || 0);
        this.state.renderQueueActive = coerceBoolean(this._getWidgetValue("render_queue_active", true), true);
    }

    // Graph panels that read the active scene (Reference, Guides, Driver) follow
    // this signal, so a scene cleared by a project switch or adopted from the
    // summary must announce itself too: neither is a widget-change callback.
    _announceRenderWindowChanged(field) {
        emitEditorRenderWindowChanged({
            sourceNodeId: String(this.node?.id ?? ""),
            projectDir: String(this.state.projectDir || ""),
            sceneId: String(this.state.sceneId || ""),
            field,
        });
    }

    onEditorWidgetValueChange(name, value, { publish = true, refreshPreview = true } = {}) {
        if (name === "scene_id") this.state.sceneId = value || "";
        if (name === "selection_start") this.state.selectionStart = Math.max(0, parseInt(value, 10) || 0);
        if (name === "selection_end") this.state.selectionEnd = Math.max(0, parseInt(value, 10) || 0);
        if (name === "pre_context_frames") this.state.preContextFrames = Math.max(0, parseInt(value, 10) || 0);
        if (name === "post_context_frames") this.state.postContextFrames = Math.max(0, parseInt(value, 10) || 0);
        if (name === "mask_pre_offset") this.state.maskPreOffset = Math.max(0, parseInt(value, 10) || 0);
        if (name === "mask_post_offset") this.state.maskPostOffset = Math.max(0, parseInt(value, 10) || 0);
        if (name === "render_queue_active") this.state.renderQueueActive = coerceBoolean(value, true);
        if (isEditorRenderWindowField(name)) this._announceRenderWindowChanged(name);
        if (publish) this._seedWidgetState({ [name]: value }, { seed: false });
        const previewKeys = this._previewInvalidationKeysForWidget(name);
        if (refreshPreview && previewKeys.length) {
            this._schedulePreviewStateRefresh(previewKeys);
        }
        this.render();
    }

    _previewInvalidationKeysForWidget(name) {
        if (!PREVIEW_WIDGET_FIELDS.has(name)) return [];
        if (name === "scene_id") return ["scene", "preview"];
        if (name === "render_queue_active") return ["queue", "preview"];
        return ["preview"];
    }

    _schedulePreviewStateRefresh(keys = ["preview"]) {
        if (this._destroyed || !this.state.projectDir) return;
        for (const key of keys || []) {
            this._pendingPreviewRefreshKeys.add(key);
        }
        clearTimeout(this._previewStateRefreshTimer);
        this._previewStateRefreshTimer = setTimeout(() => {
            this._previewStateRefreshTimer = null;
            const pendingKeys = Array.from(this._pendingPreviewRefreshKeys);
            this._pendingPreviewRefreshKeys.clear();
            this._refreshSummaryThenReloadModules(pendingKeys);
        }, PREVIEW_STATE_REFRESH_DEBOUNCE_MS);
    }

    _sourceNodeId() {
        return String(this.node?.id ?? "");
    }

    // This Editor as a prompt key, for Output Views picking its executed
    // context: its node id when it sits in the root graph; "" inside a
    // subgraph, whose prompt key is a path this page does not derive.
    _rootEditorKey() {
        const graph = this.node?.graph;
        const root = graph?.rootGraph || graph;
        return graph && graph === root ? this._sourceNodeId() : "";
    }

    // This page's id, read lazily: a duplicated browser tab re-mints it before any
    // Editor's workflow settles (workflow_tab_id.js).
    get _canvasInstanceId() {
        return workflowTabIds().canvasInstanceId();
    }

    // One canvas page, one workflow tab on it, one node (Phase 1b.1): another
    // workflow with the same node id and project is another host. "" while this
    // Editor's workflow is loading or off screen.
    _hostId() {
        if (!this._workflowTabId) return "";
        const sourceNodeId = this._sourceNodeId() || "anon";
        if (!this._cachedHostId || this._cachedHostNodeId !== sourceNodeId) {
            this._cachedHostNodeId = sourceNodeId;
            this._cachedHostId = `${this._canvasInstanceId}:${this._workflowTabId}:${sourceNodeId}`;
        }
        return this._cachedHostId;
    }

    /** What the server keeps of this Editor's workflow: its re-home and tie-break facts. */
    _workflowInfo() {
        const ids = workflowTabIds();
        return {
            workflow_path: String(this._workflow?.path || ""),
            canvas_instance_id: this._canvasInstanceId,
            workflow_tab_id: this._workflowTabId,
            open_workflow_tab_ids: ids.openTabIds(),
        };
    }

    /**
     * Which workflow this Editor sits in, asked again each time a load settles and
     * when its project changes. An Editor is connected only while its workflow is on
     * screen: frontend 1.61 keeps the Editors of hidden workflows alive, and one that
     * stayed connected would run and change the workflow on screen for its mounted
     * tab. Older frontends destroy it on the switch, so `_disconnectFromWorkflow`
     * leaves what a new controller has.
     */
    _reconcileWorkflow() {
        if (this._destroyed) return;
        const ids = workflowTabIds();
        if (ids.isSettled() && this.node?.graph) {
            const id = this._nodeInShownGraph() ? ids.shownId(this._shownRoot()) : null;
            const leaving = !!this._workflowTabId && (id === null || (!!id && id !== this._workflowTabId));
            if (leaving) {
                if (this.fullscreenSession) {
                    // Its Exit saves first; this check runs again once it closed.
                    void this.fullscreenSession.destroy();
                    return;
                }
                this._disconnectFromWorkflow();
            }
            if (id) {
                this._workflow = ids.settledWorkflow();
                if (!this._workflowTabId) {
                    this._workflowTabId = id;
                    this._cachedHostId = "";
                    this._setupProjectSync();
                    if (this._wasOffScreen && this.state.projectDir) {
                        // What changed in the project meanwhile reached no socket.
                        void this._refreshSummaryThenReloadModules(["project", "assets", "scene", "queue", "preview"]);
                    }
                    this._wasOffScreen = false;
                    this.render();
                    return;
                }
                if (this._runRequestsHeld) void this._drainRunRequests();
            } else if (id === null) {
                // Hidden before it ever connected too: what it read is old on return.
                this._wasOffScreen = true;
            }
        }
        if (!this._projectSyncMatches()) this._setupProjectSync();
    }

    /**
     * This Editor's workflow left the screen, or its id was another workflow's. The
     * new session id names the next connection: the server's delayed unregister of
     * this one, and any answer still on its way, belong to the old id.
     */
    _disconnectFromWorkflow() {
        this._recordDiagEvent("workflow_disconnect", { host_id: this._hostId() });
        this._teardownProjectSync();
        this._resetBridgeAssetTracking({ clearKnown: true });
        clearTimeout(this._pendingHandoffTimer);
        this._pendingHandoffTimer = null;
        this._pendingHandoffWindow = null;
        this._workflowTabId = "";
        this._workflow = null;
        this._cachedHostId = "";
        this._editorSessionId = newEditorSessionId("fullscreen");
        this._editorSessionTag = "";
        // A tab mounted before Save As follows the copy and keeps this window name.
        this._mountedTabWindowName = `sonder-editor-tab-${randomToken(8)}`;
        this._widgetRevHost = "";
        this._widgetRev = 0;
        // A summary read that started before never answers the one on return.
        this._projectGeneration += 1;
        this._wasOffScreen = true;
        this.state.activeOwner = null;
        this.state.sessionStatus = "";
        this.state.lastOwnerSignature = "";
        this.state.strandedTabs = [];
        this.state.pendingTabHandoff = null;
        this.render();
    }

    _shownRoot() {
        return this._controlsApp?.rootGraph || this._controlsApp?.graph || null;
    }

    // The node is in the graph ComfyUI shows, an Editor inside a subgraph included.
    _nodeInShownGraph() {
        return isNodeShown(this.node, this._shownRoot());
    }

    _currentWidgetStateValues() {
        const values = {};
        for (const name of EDITOR_WIDGET_FIELDS) {
            const fallback = name === "scene_id" ? ""
                : name === "take_placement_mode" ? "trimmed"
                : name === "take_placement_linked" ? true
                    : name === "take_placement_muted" || name === "take_keep_padding" ? false
                        : name === "take_fit_mode" ? "pad_edge"
                            : name === "take_crop_position" ? "center"
                                : name === "render_queue_active" ? true
                                    : 0;
            values[name] = this._getWidgetValue(name, fallback);
        }
        return values;
    }

    _teardownProjectSync({ preserveRetry = false } = {}) {
        this._unregisterControlsRelay?.();
        this._unregisterControlsRelay = null;
        this._controlsRelay?.destroy();
        this._controlsRelay = null;
        this.runOutputs?.dispose();
        this.runOutputs = null;
        this._controlsHost?.setMountedVisible(false);
        if (!preserveRetry) {
            clearTimeout(this._syncRetryTimer);
            this._syncRetryTimer = null;
        }
        clearInterval(this._canvasHostHeartbeatTimer);
        this._canvasHostHeartbeatTimer = null;
        clearInterval(this._widgetStatePollTimer);
        this._widgetStatePollTimer = null;
        this._widgetStatePollInFlight = false;
        this._projectUpdateGate?.cancel();
        this._projectUpdateGate = null;
        this._syncSubscribed = false;
        this._stopOwnerPolling();
        const closed = !!this._syncConnection;
        if (this._syncConnection) {
            const told = this._syncConnection.close();
            this._syncConnection = null;
            if (this._canvasHostBeat && (!told || this._canvasHostBeating)) {
                // The heartbeats registered this host without its socket, and one still
                // on its way would register it again. Not when this session is back.
                const [projectId, sessionId, hostId, sourceNodeId] =
                    [this._syncProjectId, this._editorSessionId, this._syncHostId, this._syncSourceNodeId];
                void this._canvasHostBeat.then(() => {
                    const back = this._syncProjectId === projectId && this._syncHostId === hostId && this._editorSessionId === sessionId;
                    return back ? null : leaveCanvasHost(projectId, sessionId, hostId, sourceNodeId);
                }).catch(() => {});
            }
            this._canvasHostBeat = null;
        }
        this._syncProjectId = "";
        this._syncHostId = "";
        this._syncSourceNodeId = "";
        this.state.syncConnectionState = "closed";
        this.state.canvasHostConnected = false;
        // Run notifications this socket relayed may have no source left on the page.
        // Also from destroy (a workflow tab switch), so not gated on _destroyed.
        if (closed) {
            try { this.onProjectSyncClosed?.(); } catch (error) { console.warn("[Sonder] onProjectSyncClosed handler failed:", error); }
        }
    }

    /** The project this controller's socket relays, or "" (run notifications). */
    relaysProject() {
        return !this._destroyed && this._syncConnection ? this._syncProjectId : "";
    }

    _projectSyncMatches() {
        const projectId = this._projectId();
        const sourceNodeId = this._sourceNodeId();
        if (!this._syncConnection || !projectId || !sourceNodeId) return false;
        return this._syncProjectId === projectId
            && this._syncHostId === this._hostId()
            && this._syncSourceNodeId === sourceNodeId;
    }

    _startCanvasHostHeartbeat(projectId, hostId, sourceNodeId) {
        clearInterval(this._canvasHostHeartbeatTimer);
        let lastSentAt = 0;
        const sendHeartbeat = () => {
            if (this._destroyed || projectId !== this._projectId() || hostId !== this._hostId() || sourceNodeId !== this._sourceNodeId()) return;
            const now = performance.now();
            const gapMs = lastSentAt > 0 ? now - lastSentAt : 0;
            lastSentAt = now;
            this._recordDiagEvent("canvas_host_heartbeat_send", { gap_ms: gapMs, project_id: projectId });
            this._canvasHostBeating = true;
            const beat = this._canvasHostBeat = heartbeatCanvasHost(projectId, this._editorSessionId, hostId, sourceNodeId, this._fullscreenOwnerInfo()).then((result) => {
                this._recordDiagEvent("canvas_host_heartbeat_recv", {
                    duration_ms: performance.now() - now,
                    ok: !!(result && result.ok),
                    canvas_host_connected: !!(result && result.canvas_host_connected),
                    code: result?.code || "",
                });
                if (this._destroyed || projectId !== this._projectId() || hostId !== this._hostId()) return;
                if (result?.ok) this._seedWidgetStateOnce();
                if (Object.prototype.hasOwnProperty.call(result, "canvas_host_connected")) {
                    const connected = !!result.canvas_host_connected;
                    if (this.state.canvasHostConnected !== connected) {
                        this.state.canvasHostConnected = connected;
                        this.render();
                    }
                }
            }).catch((error) => {
                this._recordDiagEvent("canvas_host_heartbeat_error", {
                    duration_ms: performance.now() - now,
                    error: String(error && error.message ? error.message : error),
                });
                console.warn("[Sonder] Canvas host heartbeat failed:", error);
            }).finally(() => {
                if (beat === this._canvasHostBeat) this._canvasHostBeating = false;
            });
        };
        sendHeartbeat();
        this._canvasHostHeartbeatTimer = setInterval(sendHeartbeat, 5000);
    }

    _setupProjectSync() {
        if (this._destroyed) return;
        const projectId = this._projectId();
        if (!projectId) {
            this._teardownProjectSync();
            return;
        }
        if (!this._workflowTabId) {
            // No host key before the workflow is known (Phase 1b.1);
            // `_reconcileWorkflow` connects once it is on screen.
            this._teardownProjectSync();
            this.state.syncConnectionState = "workflow_loading";
            this.render();
            return;
        }
        clearTimeout(this._syncRetryTimer);
        this._syncRetryTimer = null;
        const sourceNodeId = this._sourceNodeId();
        if (!sourceNodeId) {
            this._teardownProjectSync({ preserveRetry: true });
            this.state.syncConnectionState = "waiting_for_node_id";
            this.state.canvasHostConnected = false;
            this.render();
            this._syncRetryTimer = setTimeout(() => {
                if (this._destroyed) return;
                this._syncRetryTimer = null;
                this._setupProjectSync();
            }, 250);
            return;
        }
        const hostId = this._hostId(), sessionId = this._editorSessionId;
        this._teardownProjectSync();
        this._syncProjectId = projectId;
        this._syncHostId = hostId;
        this._syncSourceNodeId = sourceNodeId;
        this._syncSubscribed = false;
        this._widgetStateSeeded = false;
        this._widgetSeedAnswered = false;
        this._controlsRelay = createCanvasControlsRelay({
            host: this.getControlsHost(), api,
            identity: () => ({ projectId: this._projectId(), hostId: this._hostId(), sessionId: this._editorSessionId }),
            connected: () => this._syncSubscribed && this.state.syncConnectionState === "open",
        });
        // A canvas Run waits for a relay cycle in flight (Run cutoff Phase 1b.2).
        this._unregisterControlsRelay?.();
        this._unregisterControlsRelay = registerControlsRelay(this._controlsRelay);
        // Observed outputs of the runs this canvas host registers (data only;
        // Output Views read it). Canvas and fullscreen share this owner scope;
        // reads name this node's workflow, so another workflow tab whose Editor
        // has the same node id never reads these runs.
        this.runOutputs = createRunOutputsClient({
            mode: "canvas", label: `canvas:${hostId}`, apiURL: path => api.apiURL(path),
            identity: () => ({ projectId: this._projectId(), hostId: this._hostId(), sessionId: this._editorSessionId,
                               workflowId: this._workflowId() }),
        });
        this._startCanvasHostHeartbeat(projectId, hostId, sourceNodeId);
        this._projectUpdateGate = createProjectUpdateGate({
            projectId: () => this._projectId(),
            sameProject,
            // This card, the open fullscreen editor, and any editor still closing
            // (its Exit drain's writes are its own until `destroy()` returns).
            owners: () => [this._writeOwner, this.fullscreenSession?.editor?._writeOwner,
                ...this._closingWriteOwners],
            ledger: getWriteLedger(),
            converge: ({ modifiedAt }) => this._convergeOnProjectUpdated(modifiedAt),
            onDecision: (decision) => this._recordDiagEvent("project_updated_recv", decision),
        });
        // Opening a project has the server decide new and changed videos for proxies.
        requestProxyReconcile(projectId);
        this._syncConnection = connectProjectSync(projectId, {
            onProjectUpdated: (event) => this._handleProjectUpdatedFromSync(event),
            onWidgetStateChanged: (event) => this._handleWidgetStateChanged(event),
            onSessionChanged: (event) => this._handleSessionChanged(event),
            onHostPresenceChanged: (event) => this._handleHostPresenceChanged(event),
            onSubscribed: (event) => {
                this._handleSyncSubscribed(event);
                // Seeded once the host is registered, so a tab re-homed to this key
                // at registration is the owner the seed finds (audit M11).
                this._seedWidgetStateOnce();
                void this._controlsRelay?.cycle();
                void this._drainRunRequests();  // requests made while this page was away
                this._readRunFeedback();        // run notifications missed while away
            },
            onRunFinished: (event) => this._handleRunFinished(event),
            onRunProgress: (event) => this._forwardRunFeedback("onRunProgress", event),
            onSessionRehomed: (event) => { if (event.new_host_id === this._hostId()) this._pollOwnerState("rehomed"); },
            onRunRequestsPending: (event) => { if (event.host_id === this._hostId()) void this._drainRunRequests(); },
            onControlChangesPending: (event) => { if (event.host_id === this._hostId()) void this._controlsRelay?.cycle(); },
            onControlsVisibilityChanged: (event) => { if (event.host_id === this._hostId()) void this._controlsRelay?.cycle(); },
            onConnectionState: (state, details = {}) => {
                if (state !== "open") this._syncSubscribed = false;
                this._recordDiagEvent("sync_transport_state", { state, url: details.url || "" });
                if (this.state.syncConnectionState !== state) {
                    this.state.syncConnectionState = state;
                    this.render();
                }
            },
        }, {
            role: "canvas_host",
            clientId: this._canvasInstanceId,
            hostId,
            sourceNodeId,
            sessionId: this._editorSessionId,
            workflowId: this._workflowId(),
            workflowLabel: document.title || "ComfyUI workflow",
            workflow: () => this._workflowInfo(),
        });
        this._startWidgetStateFallbackPolling(projectId, hostId, sourceNodeId);
        this._startOwnerPolling(4000);
        getEditorSession(projectId, hostId, sourceNodeId).then((result) => {
            if (this._destroyed || projectId !== this._projectId() || sessionId !== this._editorSessionId) return;
            this._applyOwnerState(result.owner || null, "initial");
        }).catch(() => {});
    }

    _seedWidgetStateOnce() {
        if (this._widgetStateSeeded || this._destroyed) return;
        this._widgetStateSeeded = true;
        this._seedWidgetState(this._currentWidgetStateValues(), { seed: true });
    }

    _seedWidgetState(values = this._currentWidgetStateValues(), { seed = false } = {}) {
        const projectId = this._projectId();
        const hostId = this._hostId();
        if (!projectId || !hostId) return;
        const sessionId = this._editorSessionId;
        putEditorWidgetState(projectId, this._sourceNodeId(), sessionId, values, { seed, hostId }).then((payload) => {
            if (sessionId !== this._editorSessionId) return;
            if (payload?.source_tag) this._editorSessionTag = payload.source_tag;
            if (seed && hostId === this._hostId()) this._widgetSeedAnswered = true;
            // A mounted tab owns this host's values: the server kept them and this
            // graph takes them, through the same drag/trim gate as a relayed change,
            // so a Run never serializes the values this canvas held (audit H2).
            if (seed && payload?.kept && !this._destroyed && projectId === this._projectId() && hostId === this._hostId()) {
                const kept = payload.values && typeof payload.values === "object" ? payload.values : {};
                if (this._widgetRevFresh(payload.rev, payload.rev_epoch)) {
                    this._applyRemoteWidgetState(kept, "seed_kept", "");
                    this._noteWidgetRev(payload.rev, { whole: true });
                }
            }
        }).catch((error) => {
            if (sessionId !== this._editorSessionId) return;
            // A failed seed leaves the server's values as they were: read them.
            if (seed && hostId === this._hostId()) this._widgetSeedAnswered = true;
            console.warn("[Sonder] Failed to publish editor widget state:", error);
        });
    }

    _applyRemoteWidgetState(values = {}, source = "unknown", remoteSourceTag = "") {
        if (!values || typeof values !== "object") return false;
        const orderedEntries = Object.entries(values).sort(([left], [right]) => {
            if (left === "scene_id") return -1;
            if (right === "scene_id") return 1;
            return 0;
        });
        const acceptedValues = {};
        const changedValues = {};
        for (const [name, value] of orderedEntries) {
            if (!EDITOR_WIDGET_FIELDS.includes(name)) continue;
            acceptedValues[name] = value;
            if (Object.is(this._getWidgetValue(name), value)) continue;
            changedValues[name] = value;
        }
        const fullscreenEditor = this.fullscreenSession?.editor;
        const stateToApply = fullscreenEditor?.hasDeferredWidgetState?.()
            ? acceptedValues
            : changedValues;
        const changedFields = Object.keys(stateToApply);
        if (!changedFields.length) return false;
        this._recordDiagEvent("widget_state_apply", {
            source,
            remote_source_tag: remoteSourceTag || "",
            fields: changedFields,
        });

        if (fullscreenEditor?.applyWidgetState) {
            // The editor owns drag/history deferral. Give it the payload before
            // mutating the shared node widgets so scene-relative fields cannot
            // leak into the scene that still owns an in-flight transaction.
            fullscreenEditor.applyWidgetState(stateToApply);
            return true;
        }

        for (const [name, value] of Object.entries(stateToApply)) {
            this._setWidgetValue(name, value);
        }
        this._onFullscreenWidgetStateApplied(stateToApply);
        return true;
    }

    _onFullscreenWidgetStateApplied(values = {}) {
        if (!values || typeof values !== "object") return false;
        const previewRefreshKeys = new Set();
        for (const [name, value] of Object.entries(values)) {
            if (!EDITOR_WIDGET_FIELDS.includes(name)) continue;
            this.onEditorWidgetValueChange(name, value, { publish: false, refreshPreview: false });
            for (const key of this._previewInvalidationKeysForWidget(name)) {
                previewRefreshKeys.add(key);
            }
        }
        this.node?.setDirtyCanvas?.(true, true);
        if (previewRefreshKeys.size) {
            this._schedulePreviewStateRefresh(Array.from(previewRefreshKeys));
        } else {
            this.refreshSummary().finally(() => this.render());
        }
        return true;
    }

    _startWidgetStateFallbackPolling(projectId, hostId, sourceNodeId) {
        clearInterval(this._widgetStatePollTimer);
        this._widgetStatePollTimer = setInterval(() => {
            this._pollWidgetStateFallback(projectId, hostId, sourceNodeId);
        }, WIDGET_STATE_FALLBACK_POLL_MS);
        this._pollWidgetStateFallback(projectId, hostId, sourceNodeId);
    }

    _pollWidgetStateFallback(projectId, hostId, sourceNodeId) {
        if (this._destroyed || !projectId || !hostId || !sourceNodeId) return;
        if (projectId !== this._projectId() || hostId !== this._hostId() || sourceNodeId !== this._sourceNodeId()) return;
        if (this._syncSubscribed && this.state.syncConnectionState === "open") return;
        // Before this host's seed is answered, the server holds what an earlier
        // controller published: applying it would undo a native Undo's values.
        if (!this._widgetSeedAnswered) return;
        if (this._widgetStatePollInFlight) return;
        this._widgetStatePollInFlight = true;
        const sentAt = performance.now();
        this._recordDiagEvent("widget_state_poll_send", {
            sync_state: this.state.syncConnectionState,
            sync_subscribed: this._syncSubscribed,
        });
        getEditorWidgetState(projectId, sourceNodeId, hostId).then((payload) => {
            this._recordDiagEvent("widget_state_poll_recv", {
                duration_ms: performance.now() - sentAt,
                ok: !!payload?.ok,
                canvas_host_connected: !!payload?.canvas_host_connected,
                field_count: Object.keys(payload?.state || payload?.values || {}).length,
            });
            if (this._destroyed || projectId !== this._projectId() || hostId !== this._hostId() || sourceNodeId !== this._sourceNodeId()) return;
            if (Object.prototype.hasOwnProperty.call(payload || {}, "canvas_host_connected")) {
                const connected = !!payload.canvas_host_connected;
                if (this.state.canvasHostConnected !== connected) {
                    this.state.canvasHostConnected = connected;
                    this.render();
                }
            }
            const values = payload?.state && typeof payload.state === "object"
                ? payload.state
                : (payload?.values && typeof payload.values === "object" ? payload.values : {});
            // An answer older than a revision this page already applied is stale
            // (the socket delivered newer while it was in flight; audit M2).
            if (!this._widgetRevFresh(payload?.rev, payload?.rev_epoch)) return;
            this._applyRemoteWidgetState(values, "poll", payload?.source_tag || "");
            if (payload?.state && typeof payload.state === "object") this._noteWidgetRev(payload?.rev, { whole: true });
        }).catch((error) => {
            this._recordDiagEvent("widget_state_poll_error", {
                duration_ms: performance.now() - sentAt,
                error: String(error && error.message ? error.message : error),
            });
        }).finally(() => {
            this._widgetStatePollInFlight = false;
        });
    }

    _handleProjectUpdatedFromSync(event) {
        // One decision for every handler (`project_update_gate.js`, write
        // pipeline Phase 2, G7-F01): the gate converges unless the event names a
        // commit this card or its editor sent and adopted. It replaced a check of
        // the page-wide version map, which every read refreshes, so a read inside
        // the debounce hid another writer's change, and a slow reply made an own
        // save look remote.
        if (!event || !this._projectUpdateGate) return;
        this._projectUpdateGate.receive(event);
    }

    /** The refresh a remote commit owes: the card's modules and the open editor. */
    _convergeOnProjectUpdated(modifiedAt = "") {
        if (this._destroyed) return;
        const assetRefresh = {
            mode: "read",
            waveId: `project_updated:${modifiedAt}`,
            requiredVersion: modifiedAt || "",
            reason: "project_updated",
        };
        this._refreshSummaryThenReloadModules(
            ["project", "assets", "scene", "queue", "preview"],
            { assetRefresh },
        );
        this.fullscreenSession?.refresh(
            ["project", "assets", "scenes", "queue", "references"],
            { assetRefresh },
        );
    }

    _handleWidgetStateChanged(event) {
        if (!event || event.project_id !== this._projectId()) return;
        if (String(event.host_id || "") !== this._hostId()) return;
        if (String(event.source_node_id || "") !== this._sourceNodeId()) return;
        const own = !!event.source_tag && event.source_tag === this._editorSessionTag;
        // Run cutoff Phase 1b.3: revisions apply in order. A gap (a missed event)
        // takes the whole state the event carries, so the revision this page claims
        // with is one it holds. Its own echo only advances an in-order revision.
        this._widgetRevFresh(undefined, event.rev_epoch);
        const rev = Number(event.rev);
        const known = Number.isSafeInteger(rev);
        const inOrder = known && rev === this._widgetRevFor() + 1;
        if (own) {
            if (inOrder) this._noteWidgetRev(rev);
            return;
        }
        // Older than, or the same as, a revision this page holds: its values are
        // already superseded here (audit M2).
        if (known && rev <= this._widgetRevFor()) return;
        if (!inOrder && Number.isSafeInteger(rev) && rev > this._widgetRevFor()
            && event.state && typeof event.state === "object") {
            this._applyRemoteWidgetState(event.state, "ws_gap", event.source_tag || "");
            this._noteWidgetRev(rev, { whole: true });
            return;
        }
        const values = event.values && typeof event.values === "object" ? event.values : {};
        this._recordDiagEvent("ws_widget_state_changed", {
            remote_source_tag: event.source_tag || "",
            field_count: Object.keys(values).length,
            fields: Object.keys(values).sort(),
        });
        this._applyRemoteWidgetState(values, "ws", event.source_tag || "");
        if (inOrder) this._noteWidgetRev(rev);
    }

    /**
     * Whether a whole widget state at `rev` may be applied: not older than the
     * revision this page holds (audit M2). A new `epoch` (the server restarted, its
     * revisions with it) forgets the old count first.
     */
    _widgetRevFresh(rev, epoch) {
        if (typeof epoch === "string" && epoch && epoch !== this._widgetRevEpoch) {
            this._widgetRevEpoch = epoch;
            this._widgetRevHost = this._hostId();
            this._widgetRev = 0;
        }
        const value = Number(rev);
        return !Number.isSafeInteger(value) || value >= this._widgetRevFor();
    }

    /** The widget revision this page applied for its current host key (0 when unknown). */
    _widgetRevFor() {
        return this._widgetRevHost === this._hostId() ? (this._widgetRev || 0) : 0;
    }

    /** Records a revision this page now holds: the next in order, or a whole state. */
    _noteWidgetRev(value, { whole = false } = {}) {
        const rev = Number(value);
        if (!Number.isSafeInteger(rev) || rev < 0) return;
        if (this._widgetRevHost !== this._hostId()) {
            this._widgetRevHost = this._hostId();
            this._widgetRev = 0;
        }
        if (whole ? rev > this._widgetRev : rev === this._widgetRev + 1) this._widgetRev = rev;
    }

    _ownsSession(owner) {
        return !!owner?.session_tag && owner.session_tag === this._editorSessionTag;
    }

    _ownerSignature(owner) {
        if (!owner) return "";
        return JSON.stringify({
            host_mode: owner.host_mode || "",
            session_tag: owner.session_tag || "",
            status: owner.status || "active",
            source_node_id: owner.source_node_id || "",
            workflow_label: owner.workflow_label || "",
            browser_instance_id: owner.browser_instance_id || "",
        });
    }

    _reconcileOwnerStateEffects(owner, source = "unknown") {
        let changed = false;

        if (this.state.pendingTabHandoff && owner?.host_mode === "tab") {
            clearTimeout(this._pendingHandoffTimer);
            this._pendingHandoffTimer = null;
            this.state.pendingTabHandoff = null;
            this._pendingHandoffWindow = null;
            this._startOwnerPolling(4000);
            this._recordDiagEvent("pending_tab_handoff_cleared", { source });
            changed = true;
        }

        if (owner?.host_mode === "tab" && this.state.isFullscreenOpen && this.fullscreenSession) {
            const session = this.fullscreenSession;
            this._suppressNextSessionRelease = true;
            this.fullscreenSession = null;
            this._recordDiagEvent("tab_owner_destroy_fullscreen", {
                source,
                owner_session_tag: owner.session_tag || "",
            });
            session.destroy();
            changed = true;
        }

        return changed;
    }

    _applyOwnerState(owner, source = "unknown") {
        const normalized = owner || null;
        const signature = this._ownerSignature(normalized);
        const previousSignature = this.state.lastOwnerSignature;
        if (signature === previousSignature) {
            this._recordDiagEvent("apply_owner_noop", {
                source,
                signature_unchanged: true,
                status: normalized?.status || "",
                host_mode: normalized?.host_mode || "",
            });
            if (this._reconcileOwnerStateEffects(normalized, source)) {
                this.render();
            }
            return false;
        }
        this._recordDiagEvent("apply_owner_change", {
            source,
            previous_signature: previousSignature,
            next_signature: signature,
            status: normalized?.status || "",
            host_mode: normalized?.host_mode || "",
            session_tag: normalized?.session_tag || "",
            same_session: this._ownsSession(normalized),
        });
        this.state.lastOwnerSignature = signature;
        // Registry queue membership gates writes; delayed owner reads cannot erase ACK deduplication.
        this.state.activeOwner = normalized;
        void this._controlsRelay?.cycle();
        this.state.sessionStatus = normalized?.status || "";

        this._reconcileOwnerStateEffects(normalized, source);

        this.render();
        return true;
    }

    _stopOwnerPolling() {
        clearInterval(this._ownerPollTimer);
        this._ownerPollTimer = null;
        this._ownerPollIntervalMs = 0;
        this._ownerPollInFlight = false;
        this._ownerPollQueued = false;
    }

    _startOwnerPolling(intervalMs = 4000) {
        const projectId = this._projectId();
        const hostId = this._hostId();
        const sourceNodeId = this._sourceNodeId();
        if (!projectId || !hostId || !sourceNodeId) return;
        if (this._ownerPollTimer && this._ownerPollIntervalMs === intervalMs) return;
        clearInterval(this._ownerPollTimer);
        this._ownerPollIntervalMs = intervalMs;
        const poll = () => this._pollOwnerState(intervalMs <= 500 ? "handoff_poll" : "poll");
        poll();
        this._ownerPollTimer = setInterval(poll, intervalMs);
    }

    _pollOwnerState(source = "poll") {
        const projectId = this._projectId();
        const hostId = this._hostId();
        const sourceNodeId = this._sourceNodeId();
        if (this._destroyed || !projectId || !hostId || !sourceNodeId) return;
        if (this._ownerPollInFlight) {
            this._ownerPollQueued = true;
            this._recordDiagEvent("owner_poll_queue", { source });
            return;
        }
        this._ownerPollInFlight = true;
        const sentAt = performance.now();
        this._recordDiagEvent("owner_poll_send", { source, interval_ms: this._ownerPollIntervalMs });
        getEditorSession(projectId, hostId, sourceNodeId).then((result) => {
            this._recordDiagEvent("owner_poll_recv", {
                source,
                duration_ms: performance.now() - sentAt,
                has_owner: !!(result && result.owner),
                owner_status: result?.owner?.status || "",
                owner_host_mode: result?.owner?.host_mode || "",
            });
            if (this._destroyed || projectId !== this._projectId() || hostId !== this._hostId() || sourceNodeId !== this._sourceNodeId()) return;
            const stranded = !result.owner && Array.isArray(result.stranded) ? result.stranded : [];
            if (JSON.stringify(stranded) !== JSON.stringify(this.state.strandedTabs || [])) {
                this.state.strandedTabs = stranded;
                this.render();
            }
            this._applyOwnerState(result.owner || null, source);
            // Still waiting after this answer, and the tab window is gone: it will
            // never claim, so the button comes back now rather than at the timeout.
            if (this.state.pendingTabHandoff && this._pendingHandoffWindow?.closed) {
                this._abandonPendingTabHandoff("window_closed");
            }
        }).catch((err) => {
            this._recordDiagEvent("owner_poll_error", {
                source,
                duration_ms: performance.now() - sentAt,
                error: String(err && err.message ? err.message : err),
            });
        }).finally(() => {
            this._ownerPollInFlight = false;
            if (this._ownerPollQueued && !this._destroyed) {
                this._ownerPollQueued = false;
                this._pollOwnerState("queued");
            }
        });
    }

    // A Mount in Tab whose tab never claimed (it timed out, or its window closed):
    // the canvas stops waiting and polls at its normal pace. Only a timeout is
    // worth an alert: a closed window is one the user closed, and the button
    // coming back is all it needs.
    _abandonPendingTabHandoff(reason) {
        if (!this.state.pendingTabHandoff) return false;
        clearTimeout(this._pendingHandoffTimer);
        this._pendingHandoffTimer = null;
        this.state.pendingTabHandoff = null;
        this._pendingHandoffWindow = null;
        this._recordDiagEvent("pending_tab_handoff_abandoned", { reason });
        this._startOwnerPolling(4000);
        this.render();
        if (reason === "timeout") {
            window.alert?.("The editor tab did not claim the session. Check popup blockers or try again.");
        }
        return true;
    }

    _handleSessionChanged(event) {
        if (!event || event.project_id !== this._projectId()) return;
        if (String(event.host_id || "") !== this._hostId()) return;
        this._recordDiagEvent("ws_session_changed", {
            owner_status: event?.owner?.status || "",
            owner_host_mode: event?.owner?.host_mode || "",
            owner_session_tag: event?.owner?.session_tag || "",
        });
        this._pollOwnerState("ws_notify");
    }

    _handleHostPresenceChanged(event) {
        if (!event || event.project_id !== this._projectId()) return;
        if (String(event.host_id || "") !== this._hostId()) return;
        if (String(event.source_node_id || "") !== this._sourceNodeId()) return;
        const connected = !!event.canvas_host_connected;
        this._recordDiagEvent("ws_host_presence", { connected, previous_connected: this.state.canvasHostConnected });
        if (this.state.canvasHostConnected !== connected) {
            this.state.canvasHostConnected = connected;
            this.render();
        }
    }

    _handleSyncSubscribed(event) {
        if (!event || event.project_id !== this._projectId()) return;
        if (event.host_id && String(event.host_id) !== this._hostId()) return;
        if (event.source_node_id && String(event.source_node_id) !== this._sourceNodeId()) return;
        if (event.session_tag) this._editorSessionTag = event.session_tag;
        this._syncSubscribed = true;
        this._recordDiagEvent("ws_sync_subscribed", {
            canvas_host_connected: !!event?.canvas_host_connected,
            previous_connected: this.state.canvasHostConnected,
            has_canvas_host_field: Object.prototype.hasOwnProperty.call(event, "canvas_host_connected"),
        });
        if (Object.prototype.hasOwnProperty.call(event, "canvas_host_connected")) {
            const connected = !!event.canvas_host_connected;
            if (this.state.canvasHostConnected !== connected) {
                this.state.canvasHostConnected = connected;
                this.render();
            }
        }
    }

    whenProjectReady(callback) {
        if (typeof callback !== "function") return;
        if (this.state.projectDir) {
            try { callback(); }
            catch (error) { console.warn("[Sonder] whenProjectReady callback error:", error); }
            return;
        }
        this.state._projectReadyQueue.push(callback);
    }

    _drainProjectReadyQueue() {
        if (!this.state.projectDir) return;
        const queue = this.state._projectReadyQueue.splice(0);
        for (const callback of queue) {
            try { callback(); }
            catch (error) { console.warn("[Sonder] whenProjectReady drain error:", error); }
        }
    }

    // A template's audio grid changed in settings: project it again (one read; a write
    // only when the stored value differs). The open-project heal runs once per open.
    async reHealAudioConstraint(settings = getEditorSettings()) {
        const projectDir = this.state?.projectDir;
        if (!projectDir) return;
        try {
            await healProjectAudioConstraint(projectDir, null, settings);
            this._audioConstraintHealedFor = projectDir;
        } catch (error) {
            console.warn("[Sonder] Failed to re-heal project audio constraint:", error);
        }
    }

    async updateProject(projectDir, projectName = "") {
        if (this._destroyed) return;
        const previousProjectDir = this.state.projectDir || "";
        if (projectDir !== previousProjectDir) {
            this._projectGeneration += 1;
        }

        this.projectName = projectName || "";
        this.state.projectName = projectName || "";
        this.syncStateFromWidgets();

        if (!projectDir) {
            if (this.fullscreenSession) {
                const session = this.fullscreenSession;
                this.fullscreenSession = null;
                session.destroy();
            }
            this._resetBridgeAssetTracking({ clearKnown: true });
            this._frameConstraintHealedFor = "";
            this._audioConstraintHealedFor = "";
            this.state.projectDir = "";
            this.state.dormantSummary = null;
            this.state.activeOwner = null;
            this.state.sessionStatus = "";
            this.state.lastOwnerSignature = "";
            this.state.pendingTabHandoff = null;
            this.state._projectReadyQueue.length = 0;
            this._teardownProjectSync();
            this._invalidateModules(["project", "assets", "scene", "queue", "preview"]);
            this.collapseModule();
            this.render();
            return;
        }

        if (projectDir !== previousProjectDir) {
            const switchingExistingProject = !!previousProjectDir && previousProjectDir !== projectDir;
            if (this.fullscreenSession) {
                const session = this.fullscreenSession;
                this.fullscreenSession = null;
                session.destroy();
            }
            this._resetBridgeAssetTracking({ clearKnown: true });
            this._frameConstraintHealedFor = "";
            this._audioConstraintHealedFor = "";
            this.state.projectDir = projectDir;
            this.state.dormantSummary = null;
            if (switchingExistingProject) {
                this.state.sceneId = "";
                this.state.selectionStart = 0;
                this.state.selectionEnd = 0;
                this._setWidgetValue("scene_id", "");
                this._setWidgetValue("selection_start", 0);
                this._setWidgetValue("selection_end", 0);
                this._announceRenderWindowChanged("scene_id");
            }
            this._invalidateModules(["project", "assets", "scene", "queue", "preview"]);
            this.state.expandedModuleId = "";
            this.state.activeOwner = null;
            this.state.sessionStatus = "";
            this.state.lastOwnerSignature = "";
            this.state.pendingTabHandoff = null;
            this._reconcileWorkflow();
        } else if (!this._projectSyncMatches()) {
            this._reconcileWorkflow();
        }

        let healedProject = null;
        if (this._frameConstraintHealedFor !== projectDir) {
            try {
                healedProject = await healProjectFrameConstraint(projectDir);
                this._frameConstraintHealedFor = projectDir;
            } catch (error) {
                console.warn("[Sonder] Failed to heal project frame constraint:", error);
            }
        }
        if (this._audioConstraintHealedFor !== projectDir) {
            try {
                await healProjectAudioConstraint(projectDir, healedProject);
                this._audioConstraintHealedFor = projectDir;
            } catch (error) {
                console.warn("[Sonder] Failed to heal project audio constraint:", error);
            }
        }

        await this.refreshSummary();
        this._seedWidgetState(this._currentWidgetStateValues(), { seed: true });
        this.render();
        this._drainProjectReadyQueue();
    }

    _currentSummarySignature() {
        this.syncStateFromWidgets();
        const url = buildDormantSummaryUrl(this.state);
        return {
            url,
            signature: `${this._projectGeneration}:${url}`,
        };
    }

    _summaryRequestDescriptor(invalidationKeys = [], skipModuleIds = []) {
        const current = this._currentSummarySignature();
        const projectDir = this.state.projectDir;
        return {
            projectDir,
            projectGeneration: this._projectGeneration,
            url: current.url,
            signature: current.signature,
            invalidationKeys: new Set(invalidationKeys || []),
            skipModuleIds: new Set(skipModuleIds || []),
            deferred: createDeferred(),
            requestId: `summary-${++this._summaryRefreshSeq}`,
        };
    }

    _startSummaryRefresh(entry) {
        this._summaryRefreshActive = entry;
        fetchJson(entry.url).then((payload) => {
            if (
                this._destroyed
                || this.state.projectDir !== entry.projectDir
                || this._projectGeneration !== entry.projectGeneration
                || this._currentSummarySignature().signature !== entry.signature
            ) {
                this._recordDiagEvent("summary_refresh_supersede", {
                    request_id: entry.requestId,
                    signature: entry.signature,
                });
                return false;
            }
            this.state.dormantSummary = payload;
            const activeScene = payload?.active_scene;
            const widgetValue = this._getWidgetValue("scene_id", "") || "";
            if (activeScene?.scene_id && !this.state.sceneId && !widgetValue) {
                this.state.sceneId = activeScene.scene_id;
                this._setWidgetValue("scene_id", activeScene.scene_id);
                this._announceRenderWindowChanged("scene_id");
            }
            if (entry.invalidationKeys.size) {
                const keys = [...entry.invalidationKeys];
                this._invalidateModules(keys);
                this._reloadExpandedModuleIfNeeded(keys, {
                    skipModuleIds: [...entry.skipModuleIds],
                });
            }
            this.render();
            return true;
        }).catch((error) => {
            console.warn("[Sonder] Failed to fetch dormant summary:", error);
            return false;
        }).then((refreshed) => {
            entry.deferred.resolve(refreshed);
            if (this._summaryRefreshActive === entry) {
                this._summaryRefreshActive = null;
            }
            if (this._summaryRefreshPending) {
                const pending = this._summaryRefreshPending;
                this._summaryRefreshPending = null;
                this._startSummaryRefresh(pending);
            }
        });
        return entry.deferred.promise;
    }

    refreshSummary(options = {}) {
        const invalidationKeys = options.invalidationKeys || [];
        const skipModuleIds = options.skipModuleIds || [];
        if (this._destroyed || !this.state.projectDir) return Promise.resolve(false);
        const incoming = this._summaryRequestDescriptor(invalidationKeys, skipModuleIds);
        const active = this._summaryRefreshActive;
        if (!active) return this._startSummaryRefresh(incoming);
        if (active.signature === incoming.signature) {
            for (const key of incoming.invalidationKeys) active.invalidationKeys.add(key);
            for (const moduleId of incoming.skipModuleIds) active.skipModuleIds.add(moduleId);
            this._recordDiagEvent("summary_refresh_join", {
                request_id: active.requestId,
                signature: active.signature,
            });
            return active.deferred.promise;
        }
        if (!this._summaryRefreshPending) {
            this._summaryRefreshPending = incoming;
        } else {
            const pending = this._summaryRefreshPending;
            pending.projectDir = incoming.projectDir;
            pending.projectGeneration = incoming.projectGeneration;
            pending.url = incoming.url;
            pending.signature = incoming.signature;
            for (const key of incoming.invalidationKeys) pending.invalidationKeys.add(key);
            for (const moduleId of incoming.skipModuleIds) pending.skipModuleIds.add(moduleId);
        }
        this._recordDiagEvent("summary_refresh_followup_queued", {
            active_request_id: active.requestId,
            signature: incoming.signature,
        });
        return this._summaryRefreshPending.deferred.promise;
    }

    async _refreshAssets({
        mode = "read",
        waveId = "",
        requiredVersion = "",
        reason = "assets",
        manual = false,
        // An explicit Refresh asks to hear about a transport failure; only
        // while the project it was asked for is still the one open.
        rethrow = false,
    } = {}) {
        if (this._destroyed || !this.state.projectDir) return null;
        const projectDir = this.state.projectDir;
        const projectId = projectIdFromDir(projectDir);
        let result;
        try {
            result = await requestProjectAssetRefresh({
                projectId,
                mode,
                waveId: waveId || allocateAssetRefreshWave(reason),
                requiredVersion,
                policy: buildAssetRefreshPolicy(getEditorSettings()),
                reason,
                manual,
                diagnosticRecorder: (event) => this._recordDiagEvent(event.kind, event),
            });
        } catch (error) {
            console.warn("[Sonder] Failed to refresh assets:", error);
            readEnded(this._writeOwner, projectId, "assets");
            if (rethrow && !this._destroyed && this.state.projectDir === projectDir) throw error;
            return null;
        }
        if (
            !result
            || this._destroyed
            || this.state.projectDir !== projectDir
            || result.epoch !== getProjectAssetMutationEpoch(projectId)
        ) {
            return null;
        }
        try {
            this._seedAssetRefreshResult(result, projectDir);
        } catch (error) {
            // A frontend fault, not a failed refresh: never reported as one.
            console.warn("[Sonder] Failed to apply refreshed assets:", error);
            readEnded(this._writeOwner, projectId, "assets");
            return null;
        }
        readApplied(this._writeOwner, projectId, "assets",
            String((Array.isArray(result.payload) ? "" : result.payload?.modified_at) || ""));
        return result;
    }

    _seedAssetRefreshResult(result, projectDir = this.state.projectDir) {
        const projectId = projectIdFromDir(projectDir);
        if (
            !result
            || this._destroyed
            || this.state.projectDir !== projectDir
            || result.epoch !== getProjectAssetMutationEpoch(projectId)
        ) {
            return false;
        }
        const normalized = Array.isArray(result.payload)
            ? { assets: result.payload, folders: [] }
            : {
                assets: result.payload?.assets || [],
                folders: result.payload?.folders || [],
            };
        this.moduleCache.assets = {
            ...normalized,
            // Which list the gallery holds; detail reads are checked against it.
            listVersion: Array.isArray(result.payload) ? "" : String(result.payload?.modified_at || ""),
            currentSceneAssetIds: deriveCurrentSceneAssetIds(
                this.state.dormantSummary?.active_scene,
                normalized.assets,
            ),
        };
        this._rememberAssetIds(normalized, projectDir);
        if (this._activeDormantAssetGallery) {
            this._activeDormantAssetGallery.setData(this.moduleCache.assets);
            this._dormantAssetGalleryData = this.moduleCache.assets;
        }
        this._recordDiagEvent("asset_refresh_apply", {
            request_id: result.requestId,
            mutation_epoch: result.epoch,
            asset_count: normalized.assets.length,
        });
        return true;
    }

    async _refreshSummaryThenReloadModules(keys = [], options = {}) {
        const summaryPromise = this.refreshSummary({
            invalidationKeys: keys,
            skipModuleIds: options.assetRefresh ? ["assets"] : [],
        });
        const assetPromise = options.assetRefresh
            ? this._refreshAssets(options.assetRefresh)
            : Promise.resolve(null);
        const [refreshed, assetResult] = await Promise.all([summaryPromise, assetPromise]);
        if (assetResult) this._seedAssetRefreshResult(assetResult);
        return { refreshed, assetResult };
    }

    async _refreshAfterAssetMutation(reason, fullscreenKeys = ["assets", "scenes", "queue"]) {
        const assetRefresh = {
            mode: "read",
            waveId: allocateAssetRefreshWave(reason),
            reason,
        };
        this.fullscreenSession?.refresh(fullscreenKeys, { assetRefresh });
        return await Promise.all([
            this.refreshSummary(),
            this._refreshAssets(assetRefresh),
        ]);
    }

    toggleModule(moduleId) {
        if (!this.state.projectDir) return;
        if (this.state.expandedModuleId === moduleId) {
            this.collapseModule();
            return;
        }
        this.expandModule(moduleId);
    }

    expandModule(moduleId) {
        if (!this.modules[moduleId]) return;
        this._abortModuleLoad(this.state.expandedModuleId);
        this.state.expandedModuleId = moduleId;
        this.moduleStatus[moduleId].error = "";
        if (!this.moduleCache[moduleId]) {
            this._loadModule(moduleId);
        }
        this.render();
    }

    collapseModule() {
        this._abortModuleLoad(this.state.expandedModuleId);
        this.state.expandedModuleId = "";
        this.render();
    }

    _abortModuleLoad(moduleId) {
        if (!moduleId) return;
        const aborter = this._moduleLoadAborters[moduleId];
        if (aborter) {
            aborter.abort();
            delete this._moduleLoadAborters[moduleId];
        }
    }

    async _loadModule(moduleId) {
        if (this._destroyed || !moduleId || !this.modules[moduleId] || !this.state.projectDir) return;
        if (this._moduleLoadAborters[moduleId]) return;
        const moduleDef = this.modules[moduleId];
        const status = this.moduleStatus[moduleId];
        status.loading = true;
        status.error = "";
        const aborter = new AbortController();
        this._moduleLoadAborters[moduleId] = aborter;
        this.render();

        try {
            const data = await moduleDef.load(this, aborter.signal);
            if (aborter.signal.aborted) return;
            this.moduleCache[moduleId] = data;
        } catch (e) {
            if (e.name !== "AbortError") {
                status.error = e.message || "Failed to load";
            }
        } finally {
            if (this._moduleLoadAborters[moduleId] === aborter) {
                delete this._moduleLoadAborters[moduleId];
            }
            status.loading = false;
            this.render();
        }
    }

    _invalidateModules(keys, { keepModuleIds = [] } = {}) {
        const keep = new Set(keepModuleIds);
        for (const [moduleId, moduleDef] of Object.entries(this.modules)) {
            if (!keep.has(moduleId) && moduleDef.invalidate(keys)) {
                this._abortModuleLoad(moduleId);
                delete this.moduleCache[moduleId];
                this.moduleStatus[moduleId].error = "";
            }
        }
    }

    _reloadExpandedModuleIfNeeded(keys, { skipModuleIds = [] } = {}) {
        const expandedModuleId = this.state.expandedModuleId;
        if (!expandedModuleId) return;
        if (new Set(skipModuleIds || []).has(expandedModuleId)) return;
        if (this.modules[expandedModuleId]?.invalidate(keys)) {
            this._loadModule(expandedModuleId);
        }
    }

    _projectId() {
        return projectIdFromDir(this.state.projectDir);
    }

    /** Reconnect it: this canvas takes the stranded tab the user chose. */
    async reconnectStrandedTab(tab) {
        const projectId = this._projectId();
        const hostId = this._hostId();
        if (!projectId || !hostId || this._destroyed) return;
        const result = await reconnectEditorTab(projectId, this._editorSessionId, hostId, tab?.session_tag || "")
            .catch(() => ({ ok: false, code: "network" }));
        if (this._destroyed) return;
        if (!result?.ok) {
            const why = {
                owner_exists: "Another editor already holds this node.",
                no_tab: "That editor tab is no longer waiting for a canvas.",
                not_canvas_host: "This canvas is not connected yet. Try again in a moment.",
            }[result?.code] || "The editor tab could not be reconnected.";
            window.alert?.(why);
        }
        this.state.strandedTabs = [];
        this._pollOwnerState("reconnect");
        this.render();
    }

    focusMountedTab() {
        const projectId = this._projectId();
        if (!projectId) return;
        const tabName = this.state.activeOwner?.browser_instance_id || this._mountedTabWindowName;
        const opened = window.open("", tabName);
        if (opened) {
            try {
                if (opened.location?.href === "about:blank") {
                    opened.close?.();
                    window.alert?.("The mounted editor tab could not be brought forward. Look for it in your browser's tabs. If it was closed, use Force Release.");
                    return;
                }
                opened.focus?.();
            } catch (_err) {}
            return;
        }
        window.alert?.("The mounted editor tab could not be brought forward. Look for it in your browser's tabs. If it was closed, use Force Release.");
    }

    async forceReleaseOwner(owner) {
        const projectId = this._projectId();
        if (!projectId || !owner) return;
        const ok = window.confirm?.("Force release the mounted editor session? Unsaved tab-only widget edits may be lost.") ?? true;
        if (!ok) return;
        // The server ignores the session id under force; this page's own id names nobody else.
        const result = await releaseEditorSession(projectId, this._editorSessionId, true, this._hostId(), this._sourceNodeId());
        if (!result.ok) {
            window.alert?.(result.code ? `Could not release editor session (${result.code}).` : "Could not release editor session.");
            return;
        }
        this.state.pendingTabHandoff = null;
        this._applyOwnerState(null, "force_release");
    }

    _startSessionHeartbeat() {
        clearInterval(this._sessionHeartbeatTimer);
        const projectId = this._projectId();
        if (!projectId) return;
        const sendHeartbeat = () => {
            const sessionId = this._editorSessionId;
            heartbeatEditorSession(projectId, sessionId, this._hostId(), this._sourceNodeId())
                .then((result) => {
                    // Self-stop on backend rejection. If the backend says
                    // we're no longer the owner (tab took over via handoff,
                    // force-release, orphan expiry, or session TTL), keep
                    // heartbeating only adds noise (logged 409s) and racks
                    // up rejected requests. The owner-poll path is the
                    // authoritative recovery mechanism — let it handle
                    // re-claiming if appropriate.
                    if (result && result.ok === false && this._sessionHeartbeatTimer) {
                        this._recordDiagEvent("session_heartbeat_self_stop", {
                            session_id: sessionId,
                            code: result.code || "",
                            owner_session_tag: result.owner?.session_tag || "",
                            owner_host_mode: result.owner?.host_mode || "",
                        });
                        clearInterval(this._sessionHeartbeatTimer);
                        this._sessionHeartbeatTimer = null;
                    }
                })
                .catch(() => {});
        };
        sendHeartbeat();
        this._sessionHeartbeatTimer = setInterval(sendHeartbeat, 10000);
    }

    _releaseFullscreenSession() {
        clearInterval(this._sessionHeartbeatTimer);
        this._sessionHeartbeatTimer = null;
        // Released as it was claimed: the project, workflow or session may differ by now.
        const claim = this._fullscreenClaim || {
            projectId: this._projectId(), sessionId: this._editorSessionId,
            hostId: this._hostId(), sourceNodeId: this._sourceNodeId(),
        };
        this._fullscreenClaim = null;
        if (!claim.projectId || !claim.hostId || this._suppressNextSessionRelease) {
            this._suppressNextSessionRelease = false;
            return;
        }
        releaseEditorSession(claim.projectId, claim.sessionId, false, claim.hostId, claim.sourceNodeId).catch(() => {});
    }

    _fullscreenOwnerInfo() {
        return {
            host_id: this._hostId(),
            source_node_id: this._sourceNodeId(),
            workflow_id: this._workflowId(),
            workflow_label: document.title || "ComfyUI workflow",
            workflow: this._workflowInfo(),
        };
    }

    async _ensureFullscreenSessionOwner() {
        const projectId = this._projectId();
        if (!projectId) throw new Error("No project selected");
        const current = await getEditorSession(projectId, this._hostId(), this._sourceNodeId());
        const owner = current.owner || null;
        if (this._ownsSession(owner)) {
            this._applyOwnerState(owner, "ensure_fullscreen");
            this._startSessionHeartbeat();
            heartbeatEditorSession(projectId, this._editorSessionId, this._hostId(), this._sourceNodeId()).catch(() => {});
            return owner;
        }
        if (owner) {
            const label = owner?.host_mode ? `${owner.host_mode} editor` : "another editor";
            throw new Error(`Project is already owned by ${label}.`);
        }
        await this._claimFullscreenSession();
        return this.state.activeOwner;
    }

    async _claimFullscreenSession() {
        const projectId = this._projectId();
        if (!projectId) throw new Error("No project selected");
        installProjectVersionFetchPatch();
        const claimed = { projectId, sessionId: this._editorSessionId, hostId: this._hostId(), sourceNodeId: this._sourceNodeId() };
        const claim = await claimEditorSession(projectId, claimed.sessionId, "fullscreen", this._fullscreenOwnerInfo(), "", claimed.hostId);
        if (!claim.ok) {
            const owner = claim.owner;
            const label = owner?.host_mode ? `${owner.host_mode} editor` : "another editor";
            throw new Error(`Project is already owned by ${label}.`);
        }
        this._fullscreenClaim = claimed;
        if (this._destroyed || claimed.sessionId !== this._editorSessionId || !this._nodeInShownGraph()) {
            // The workflow left the screen while the server answered.
            this._releaseFullscreenSession();
            throw new WorkflowOffScreenError();
        }
        if (claim.session_tag) this._editorSessionTag = claim.session_tag;
        this._applyOwnerState(claim.owner || null, "claim_fullscreen");
        this._seedWidgetState(this._currentWidgetStateValues(), { seed: true });
        this._startSessionHeartbeat();
    }

    // This node's workflow (the canvas graph's id): run reads, the mounted
    // tab's reads and the Output Views layout are keyed by it.
    _workflowId() {
        return String(this.node?.graph?.rootGraph?.id || this.node?.graph?.id || "");
    }

    // Run one output branch from this page (canvas or fullscreen); see
    // run_registration.js for the outcome shapes.
    // A mounted tab's request passes its `receipt` and `cutoff` (Phase 1b.3).
    async runBranch(target, { receipt = "", cutoff = null } = {}) {
        // The Controls changes made before the click land first (Part 1.3): the
        // same commit and wait as a Run, with no time limit, so the eligibility
        // read sees a Mode that mutes or unmutes the target. Its app.queuePrompt
        // then normally takes the wait's fast path.
        const waited = await waitForControls();
        if (waited !== "ok") return { state: "refused", code: CONTROLS_WAIT_CODES[waited] || "controls_unsaved" };
        return runBranch(target, { hostId: this._hostId(), receipt, cutoff,
            shown: () => !this._destroyed && this._nodeInShownGraph() });
    }

    // The mounted tab's run lane: claim its requests once, run each in turn under
    // the request id (registered at claim as the run's receipt), report the outcome.
    //
    // Run cutoff Phase 1b.3: the claim names this page's cutoff page and the widget
    // revision it applied. The server hands out a request only once the Controls
    // changes it needs have an outcome; `relay_now` says some are still to apply,
    // and this page runs its relay and claims again (250 ms doubling to 4 s); after
    // RELAY_TRIES it names the request in `not_applied` and the server refuses it.
    // A claimed row brings the whole widget state when this page is behind, applied
    // before the run serializes the graph, and the tab's cutoff submission, which
    // the post joins. The outcome is reported by the page (`reportRunRequest`),
    // which keeps retrying after this controller is gone.
    async _drainRunRequests() {
        if (this._destroyed || !this._projectId() || !this._syncSubscribed) return;
        if (this._drainingRunRequests) {
            this._runRequestsAgain = true;
            return;
        }
        this._drainingRunRequests = true;
        const projectId = this._projectId(), hostId = this._hostId(), sessionId = this._editorSessionId;
        const lane = path => api.apiURL(`/sonder-editor/project/${encodeURIComponent(projectId)}/runs/requests${path}`);
        const post = (path, body) => fetch(lane(path), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ host_id: hostId, session_id: sessionId, ...body }),
        }).then(resp => resp.json()).catch(() => ({ ok: false }));
        const pageId = () => getRunCutoff().pageId?.() || "";
        const RELAY_TRIES = 5;
        try {
            // One claim per request; claim again after each.
            let claimed = true, relayTries = 0, relayDelay = 250, relayFirst = "", pageWaits = 0;
            while ((claimed || this._runRequestsAgain) && !this._destroyed) {
                this._runRequestsAgain = false;
                if (projectId !== this._projectId() || hostId !== this._hostId() || sessionId !== this._editorSessionId) break;
                // Switched away, the load not settled yet: the requests stay pending.
                this._runRequestsHeld = !this._nodeInShownGraph();
                if (this._runRequestsHeld) break;
                const notApplied = relayTries >= RELAY_TRIES ? relayFirst : "";
                const claimPage = pageId();
                const claim = await post("/claim", { page_id: claimPage, widget_rev: this._widgetRevFor(),
                    ...(notApplied ? { not_applied: notApplied } : {}) });
                if (notApplied) relayTries = 0;
                // This page's cutoff channel has not said hello yet (a fresh load):
                // the claim needs it to join the tab's edits. Ask again shortly.
                if (claim.code === "page_unknown" && pageWaits < 30) {
                    pageWaits += 1;
                    await new Promise(resolve => setTimeout(resolve, 1000));
                    claimed = true;
                    continue;
                }
                const request = claim.ok ? (claim.requests || [])[0] : null;
                claimed = !!request;
                if (!request) {
                    const waiting = claim.ok && Array.isArray(claim.relay_now) ? claim.relay_now : [];
                    if (!waiting.length) { relayTries = 0; relayDelay = 250; relayFirst = ""; continue; }
                    // A Controls change a waiting run needs is not applied yet.
                    if (waiting[0] !== relayFirst) { relayFirst = waiting[0]; relayTries = 0; relayDelay = 250; }
                    await this._controlsRelay?.cycle?.();
                    await new Promise(resolve => setTimeout(resolve, relayDelay));
                    relayDelay = Math.min(relayDelay * 2, 4000);
                    relayTries += 1;
                    claimed = true;
                    continue;
                }
                relayTries = 0; relayDelay = 250; relayFirst = "";
                let result;
                // Claimed: whatever happens here, the request gets a report (audit L1).
                try {
                    if (request.widget_state && typeof request.widget_state === "object") {
                        const values = request.widget_state.values && typeof request.widget_state.values === "object"
                            ? request.widget_state.values : {};
                        // Only when not older than what this page holds by now: events
                        // that landed while the claim was in flight are newer (audit M2).
                        if (this._widgetRevFresh(request.widget_state.rev, request.widget_state.rev_epoch)) {
                            this._applyRemoteWidgetState(values, "run_claim", "");
                            this._noteWidgetRev(request.widget_state.rev, { whole: true });
                        }
                    }
                    const cutoff = request.cutoff?.submission ? { submission: String(request.cutoff.submission) } : null;
                    const dispatch = () => this.runBranch(request.target, { receipt: request.request_id, cutoff });
                    result = await dispatch();
                    // This page's own branch is still waiting for ComfyUI: wait for it
                    // rather than refuse the tab's request.
                    for (let waited = 0; result.state === "busy" && waited < BRANCH_WAIT_MS && !this._destroyed; waited += 500) {
                        await new Promise(resolve => setTimeout(resolve, 500));
                        result = await dispatch();
                    }
                } catch (error) {
                    console.warn("[Sonder] A mounted tab's run could not start:", error);
                    result = { state: "refused", code: "dispatch_failed" };
                }
                const outcome = result.state === "queued" ? { state: "queued", prompt_id: result.prompt_id }
                    : result.state === "unconfirmed" ? { state: "unconfirmed" }
                        : { state: "refused", code: result.code || result.state,
                            ...(result.problems?.length ? { problems: result.problems } : {}) };
                void reportRunRequest({ projectId, hostId, sessionId, pageId: claimPage, requestId: request.request_id, outcome });
            }
        } finally {
            this._drainingRunRequests = false;
            // This loop stood in for the connection that replaced its own.
            if (sessionId !== this._editorSessionId) void this._drainRunRequests();
        }
    }

    async mountFullscreenInTab() {
        const projectId = this._projectId();
        if (!projectId || !this.fullscreenSession) return;
        const opened = window.open("about:blank", this._mountedTabWindowName);
        if (!opened) {
            window.alert?.("The browser blocked the editor tab.");
            return;
        }
        const sessionId = this._editorSessionId;
        try {
            await this._ensureFullscreenSessionOwner();
            let handoff = await createEditorHandoff(projectId, this._editorSessionId, this._hostId(), this._sourceNodeId());
            if (!handoff.ok && handoff.code === "not_owner" && !handoff.owner) {
                await this._claimFullscreenSession();
                handoff = await createEditorHandoff(projectId, this._editorSessionId, this._hostId(), this._sourceNodeId());
            }
            if (!handoff.ok || !handoff.token) {
                const owner = handoff.owner;
                const reason = handoff.code ? ` (${handoff.code})` : "";
                const ownerLabel = owner?.host_mode ? ` Current owner: ${owner.host_mode}.` : "";
                throw new Error(`Could not create editor handoff token${reason}.${ownerLabel}`);
            }
            if (sessionId !== this._editorSessionId) throw new WorkflowOffScreenError();
            this.state.pendingTabHandoff = { token: handoff.token, openedAt: Date.now() };
            // Kept so an owner poll can tell the tab was closed before it claimed.
            this._pendingHandoffWindow = opened;
            this.render();
            clearTimeout(this._pendingHandoffTimer);
            // Wait as long as the token can claim (the server says how long;
            // 30 s from an older server): a slow tab still claims inside it.
            const waitMs = Number(handoff.expires_in_ms) > 0 ? Number(handoff.expires_in_ms) : HANDOFF_WAIT_FALLBACK_MS;
            this._pendingHandoffTimer = setTimeout(() => this._abandonPendingTabHandoff("timeout"), waitMs);
            const url = api.apiURL(
                `/sonder-editor/tab/${encodeURIComponent(projectId)}?handoff=${encodeURIComponent(handoff.token)}&host_id=${encodeURIComponent(this._hostId())}&source_node_id=${encodeURIComponent(this._sourceNodeId())}&workflow_id=${encodeURIComponent(this._workflowId())}&editor_key=${encodeURIComponent(this._rootEditorKey())}&session_name=${encodeURIComponent(this._mountedTabWindowName)}`
            );
            opened.location.href = url;
            this._startOwnerPolling(400);
        } catch (error) {
            opened.close?.();
            this.state.pendingTabHandoff = null;
            this._pendingHandoffWindow = null;
            clearTimeout(this._pendingHandoffTimer);
            this._pendingHandoffTimer = null;
            if (this._workflowTabId) this._startOwnerPolling(4000);
            this.render();
            if (error instanceof WorkflowOffScreenError) return;
            console.warn("[Sonder] Failed to mount editor in tab:", error);
            window.alert?.(error?.message || String(error));
        }
    }

    async openFullscreen() {
        if (this._destroyed || !this.state.projectDir || this.fullscreenSession || this.state.isFullscreenOpen) return;
        if (!this._workflowTabId) return;
        const owner = this.state.activeOwner;
        if (owner?.host_mode === "tab") {
            this.focusMountedTab();
            return;
        }
        if (owner && !this._ownsSession(owner)) {
            window.alert?.("This project is currently owned by another editor session.");
            return;
        }

        this.syncStateFromWidgets();
        try {
            await this._claimFullscreenSession();
        } catch (error) {
            if (error instanceof WorkflowOffScreenError) return;
            console.warn("[Sonder] Failed to claim fullscreen editor session:", error);
            window.alert?.(error?.message || String(error));
            return;
        }
        this._preFullscreenModuleId = this.state.expandedModuleId || "";
        if (this.state.expandedModuleId) {
            this.collapseModule();
        }
        this.state.isFullscreenOpen = true;
        this._acquireGraphPreviewSuppression();
        this.render();

        try {
            const session = new FullscreenEditorSession(this);
            this.fullscreenSession = session;
            session.mount();
        } catch (e) {
            console.warn("[Sonder] Failed to open fullscreen editor:", e);
            if (this.fullscreenSession) {
                const failedSession = this.fullscreenSession;
                this.fullscreenSession = null;
                try {
                    failedSession.destroy();
                } catch (cleanupErr) {
                    console.warn("[Sonder] Failed to clean up fullscreen session after mount error:", cleanupErr);
                }
            }
            this.fullscreenSession = null;
            this.state.isFullscreenOpen = false;
            this._releaseGraphPreviewSuppression();
            this._releaseFullscreenSession();
            if (this._preFullscreenModuleId && this.modules[this._preFullscreenModuleId]) {
                this.expandModule(this._preFullscreenModuleId);
                this._preFullscreenModuleId = "";
            }
            this.render();
        }
    }

    onFullscreenSessionDestroyed(session) {
        this._releaseGraphPreviewSuppression();
        if (this.fullscreenSession === session) {
            this.fullscreenSession = null;
        }
        // Also when ComfyUI destroyed the Editor on a workflow switch (up to frontend
        // 1.60): a session still held would lock the Editor that comes back.
        this._releaseFullscreenSession();
        if (this._destroyed) return;

        this.state.isFullscreenOpen = false;
        // Closed because its workflow left the screen: the Editor disconnects now.
        this._reconcileWorkflow();
        this.syncStateFromWidgets();
        const refreshKeys = ["scene", "assets", "queue", "preview"];
        const restoreModuleId = this._preFullscreenModuleId;
        this._preFullscreenModuleId = "";
        this.refreshSummary().then((refreshed) => {
            if (this._destroyed || !refreshed) return;
            this._invalidateModules(refreshKeys);
            if (restoreModuleId && this.modules[restoreModuleId]) {
                this.expandModule(restoreModuleId);
            } else {
                this._reloadExpandedModuleIfNeeded(refreshKeys);
            }
            this.render();
        });
    }

    _acquireGraphPreviewSuppression() {
        if (this._releaseGraphPreviewOwnership) return;
        this._releaseGraphPreviewOwnership = acquireGraphPreviewSuppression(this);
    }

    _releaseGraphPreviewSuppression() {
        if (!this._releaseGraphPreviewOwnership) return;
        const release = this._releaseGraphPreviewOwnership;
        this._releaseGraphPreviewOwnership = null;
        try {
            release();
        } catch (_) {
            // Preview ownership release is best-effort during teardown.
        }
    }

    _rememberAssetIds(payload, projectDir = this.state.projectDir) {
        if (this._destroyed || !projectDir || projectDir !== this.state.projectDir) return null;
        const assetIds = assetIdsFromPayload(payload);
        if (!(assetIds instanceof Set)) return null;
        this._knownAssetIds = new Set(assetIds);
        this._knownAssetIdsProjectDir = projectDir;
        return new Set(assetIds);
    }

    _cachedAssetIds(projectDir = this.state.projectDir) {
        if (
            projectDir
            && this._knownAssetIdsProjectDir === projectDir
            && this._knownAssetIds instanceof Set
        ) {
            return new Set(this._knownAssetIds);
        }
        const moduleAssetIds = assetIdsFromPayload(this.moduleCache.assets);
        return moduleAssetIds instanceof Set ? moduleAssetIds : null;
    }

    _resetBridgeAssetTracking({ clearKnown = false } = {}) {
        const session = this._bridgeAssetSettleSession;
        this._bridgeAssetSettleSession = null;
        session?.baselineAborter?.abort?.();
        if (clearKnown) {
            this._knownAssetIds = null;
            this._knownAssetIdsProjectDir = "";
        }
    }

    beginBridgeExecutionTracking() {
        if (this._destroyed || !this.state.projectDir) return false;
        const projectDir = this.state.projectDir;
        const activeSession = this._bridgeAssetSettleSession;
        if (
            activeSession?.projectDir === projectDir
            && !activeSession.arrivalAnnounced
        ) {
            // More than one Save Bridge can target the same editor in one
            // execution. They intentionally share one baseline and one toast.
            return true;
        }

        this._resetBridgeAssetTracking();
        const cachedIds = this._cachedAssetIds(projectDir);
        const session = {
            sessionId: allocateAssetRefreshWave("bridge_session"),
            projectDir,
            baselineIds: cachedIds instanceof Set ? new Set(cachedIds) : null,
            baselinePromise: null,
            baselineAborter: null,
            arrivalAnnounced: false,
        };
        this._bridgeAssetSettleSession = session;

        if (!(session.baselineIds instanceof Set)) {
            const aborter = new AbortController();
            session.baselineAborter = aborter;
            session.baselinePromise = fetchJson(
                buildDormantAssetsUrl(projectDir),
                aborter.signal,
            ).then((payload) => {
                const assetIds = assetIdsFromPayload(payload);
                if (
                    assetIds instanceof Set
                    && this._bridgeAssetSettleSession === session
                    && !this._destroyed
                    && this.state.projectDir === projectDir
                ) {
                    session.baselineIds = new Set(assetIds);
                }
                return assetIds instanceof Set ? assetIds : null;
            }).catch((error) => {
                if (
                    error?.name !== "AbortError"
                    && this._bridgeAssetSettleSession === session
                ) {
                    console.warn("[Sonder] Failed to capture bridge asset baseline:", error);
                }
                return null;
            });
        }
        return true;
    }

    completeBridgeExecutionTracking() {
        this._resetBridgeAssetTracking();
    }

    handleNodeExecuted() {
        if (this._destroyed || !this.state.projectDir) return;
        this.syncStateFromWidgets();
        this._refreshSummaryThenReloadModules(["scene", "queue", "preview"]);
        this.fullscreenSession?.refresh(["scenes", "queue"]);
    }

    handleSaveVideoExecuted() {
        if (this._destroyed || !this.state.projectDir) return;
        this.syncStateFromWidgets();
        const assetRefresh = {
            mode: "read",
            waveId: allocateAssetRefreshWave("save_video"),
            reason: "save_video_complete",
        };
        this._refreshSummaryThenReloadModules(
            ["assets", "scene", "queue", "preview"],
            { assetRefresh },
        );
        this.fullscreenSession?.refresh(
            ["assets", "scenes", "queue"],
            { assetRefresh },
        );
    }

    async handleBridgeExecutionSettled({ attemptIndex = 0 } = {}) {
        if (this._destroyed || !this.state.projectDir) {
            return this.state.dormantSummary?.queue_counts || {};
        }
        this.syncStateFromWidgets();
        // Bridge-asset-arrival info toast (observe-only — does NOT touch the
        // settlement ladder logic). Compare durable asset identities so an
        // equal-count replacement is still observable.
        if (
            !this._bridgeAssetSettleSession
            || this._bridgeAssetSettleSession.projectDir !== this.state.projectDir
        ) {
            // Normal canvas execution starts this at onExecuted, before the
            // settlement ladder. Keep a defensive fallback for direct callers.
            this.beginBridgeExecutionTracking();
        }
        const settleSession = this._bridgeAssetSettleSession;
        const assetRefresh = {
            mode: "read",
            waveId: `${settleSession?.sessionId || "bridge"}:${attemptIndex}`,
            reason: "bridge_settlement",
        };
        const refreshPromise = this._refreshSummaryThenReloadModules(
            ["assets", "scene", "queue", "preview"],
            { assetRefresh },
        );
        this.fullscreenSession?.refresh(
            ["assets", "scenes", "queue"],
            { assetRefresh },
        );
        const baselineIds = settleSession?.baselineIds instanceof Set
            ? new Set(settleSession.baselineIds)
            : await settleSession?.baselinePromise;
        if (
            this._destroyed
            || !settleSession
            || this._bridgeAssetSettleSession !== settleSession
            || settleSession.projectDir !== this.state.projectDir
        ) {
            return this.state.dormantSummary?.queue_counts || {};
        }
        const { assetResult } = await refreshPromise;
        if (
            assetResult
            && this._bridgeAssetSettleSession === settleSession
            && !settleSession.arrivalAnnounced
            && baselineIds instanceof Set
        ) {
            const currentIds = this._cachedAssetIds(settleSession.projectDir);
            const addedAssetIds = newAssetIdsSince(baselineIds, currentIds);
            if (addedAssetIds.length > 0) {
                notifyInfo(
                    addedAssetIds.length > 1
                        ? `${addedAssetIds.length} bridge assets saved`
                        : "Bridge asset saved"
                );
                settleSession.arrivalAnnounced = true;
            }
        }
        const counts = this.state.dormantSummary?.queue_counts || {};
        this.render();
        return counts;
    }

    // A run that left its claimed job `running` (failure, interrupt, encoder error)
    // is returned to `pending` by the server when ComfyUI finishes it, with or
    // without a browser; this only refreshes what the canvas shows.
    async handleQueueExecutionSettled() {
        if (this._destroyed || !this.state.projectDir) {
            return this.state.dormantSummary?.queue_counts || {};
        }
        this.syncStateFromWidgets();
        const refreshed = await this.refreshSummary();
        if (refreshed) {
            this._invalidateModules(["queue", "preview"]);
            this._reloadExpandedModuleIfNeeded(["queue", "preview"]);
        }
        const counts = this.state.dormantSummary?.queue_counts || {};
        this.fullscreenSession?.refresh(["queue"]);
        this.render();
        return counts;
    }

    /** Whether `run_finished` can reach this controller over its project sync socket. */
    receivesRunFinished() {
        return this._syncSubscribed === true && this.state.syncConnectionState === "open";
    }

    // Run notifications belong to the page (extension.js), not to one Editor:
    // controllers only forward what their project socket and read deliver.
    _forwardRunFeedback(hook, payload) {
        if (this._destroyed) return;
        try {
            this[hook]?.(payload);
        } catch (error) {
            console.warn(`[Sonder] ${hook} handler failed:`, error);
        }
    }

    /**
     * This host's run records (live, and outcomes still kept): a reload or a
     * reconnect. The page's driver reads through `fetchRead`, retrying a failed
     * read, and lets it speak only for this host's runs.
     */
    _readRunFeedback() {
        const projectId = this._projectId(), hostId = this._hostId(), sessionId = this._editorSessionId;
        if (this._destroyed || !projectId || !hostId || !sessionId || !this.onRunFeedbackRead) return;
        const query = `host_id=${encodeURIComponent(hostId)}&session_id=${encodeURIComponent(sessionId)}`;
        const fetchRead = async () => {
            // The Editor moved on: this read speaks for nothing now.
            if (this._destroyed || projectId !== this._projectId()) return { ok: true, skip: true };
            const resp = await fetch(api.apiURL(`/sonder-editor/project/${encodeURIComponent(projectId)}/runs/feedback?${query}`));
            return resp.ok ? await resp.json() : null;
        };
        this._forwardRunFeedback("onRunFeedbackRead", { fetchRead, hostId, projectId: this._syncProjectId || projectId });
    }

    _handleRunFinished(event) {
        if (this._destroyed || !this.state.projectDir) return;
        this._recordDiagEvent("run_finished", {
            outcome: event?.outcome || "",
            returned_jobs: Array.isArray(event?.returned_job_ids) ? event.returned_job_ids.length : 0,
        });
        try {
            this.onRunFinished?.(event);
        } catch (error) {
            console.warn("[Sonder] run_finished handler failed:", error);
        }
    }

    async importFiles(files, folder = "") {
        if (this._destroyed || !this.state.projectDir || !files?.length) return false;

        const list = Array.from(files);
        const total = list.length;
        const handle = notifyProgress({
            verb: "Importing",
            message: total > 1 ? `0/${total} files` : (list[0]?.name || "1 file"),
            progress: total > 1 ? { current: 0, total, unit: "" } : null,
            foreground: true,
            source: "import",
        });

        let importedAny = false;
        let done = 0;
        let imported = 0;
        try {
            const failures = [];
            for (const file of list) {
                try {
                    const importId = await importFileIntoProject(this.state.projectDir, file, folder,
                        null, this._writeOwner);
                    if (importId) {
                        importedAny = true;
                        imported += 1;
                        // The card's asset read after the imports adopts it.
                        if (typeof importId === "string") deferWrite(importId, ["assets"]);
                    }
                } catch (error) {
                    failures.push({ file, error });
                    console.warn("[Sonder] Import failed:", file?.name, error);
                }
                done += 1;
                handle.update({
                    message: total > 1 ? `${done}/${total} files` : (file?.name || ""),
                    progress: total > 1 ? { current: done, total, unit: "" } : null,
                });
            }

            if (importedAny) {
                this._invalidateModules(["assets", "scene"]);
                this._reloadExpandedModuleIfNeeded(["assets", "scene"], { skipModuleIds: ["assets"] });
                await this._refreshAfterAssetMutation("asset_import_complete", ["assets", "scenes"]);
            }
            if (!failures.length && imported === total) {
                handle.resolve({ message: `Imported ${imported} file${imported === 1 ? "" : "s"}` });
            } else if (imported > 0) {
                const first = importFailureMessage(failures[0]);
                handle.resolve({ tier: "warning", message: `Imported ${imported} of ${total} files. ${first}` });
            } else {
                const first = importFailureMessage(failures[0]);
                handle.resolve({ tier: "error", message: first });
            }
        } catch (e) {
            console.error("[Sonder] Import failed:", e);
            handle.resolve({ tier: "error", message: e?.message || "Import failed." });
        }

        return importedAny;
    }

    // -- Gallery writes (write pipeline Phase 5) ----------------------------------
    // Every dormant gallery write goes through the shared conflict handling: a stale
    // version is healed and resent once (`postProjectJsonWithReconcile`), the card's
    // owner minted on every attempt. A write whose answer carries the committed
    // records (metadata, Trash, Restore, bulk move, folder create and rename) is folded
    // into the card's list from that answer and adopted, with no list or summary read
    // after it; the others (permanent deletes, Empty Trash, folder delete, replace)
    // keep their read and defer to it.

    /**
     * One gallery write: `{ payload, requestId }`. A code-less 409 (usage or
     * favorite protection the author can confirm) resolves `payload` to
     * `{ status: "conflict", ...body }`; every other refusal throws the helper's
     * error, which carries `status`, `code` and `payload`, so the gallery tells a
     * refusal from an answer that never arrived (no status).
     */
    // `cutoffItem`: the plain run cutoff item the gallery opened when it queued a
    // run-reading write (Part 1.2); without one the shared helper opens its floor.
    async _runDormantAssetWrite(path, method, body, cutoffItem = null) {
        const projectId = projectIdFromDir(this.state.projectDir);
        try {
            const { payload, requestId } = await postProjectJsonWithReconcile(
                api.apiURL(`/sonder-editor/project/${projectId}${path}`),
                { method, headers: { "Content-Type": "application/json",
                    ...(cutoffItem && !cutoffItem.stub ? cutoffItem.headers() : {}) },
                    body: JSON.stringify(body) },
                { projectId, retryOnConflict: true, maxAttempts: 2, owner: this._writeOwner });
            return { payload: payload && typeof payload === "object" ? payload : {}, requestId: requestId || "" };
        } catch (error) {
            const payload = error?.payload;
            if (error?.status === 409 && payload && typeof payload === "object" && !payload.code) {
                return { payload: { status: "conflict", ...payload }, requestId: "" };
            }
            if (!error?.code && payload?.code) error.code = payload.code;
            throw error;
        }
    }

    /**
     * Fold a write's committed fields into the card's list, without a read. The
     * named records are replaced by new objects (the gallery may hold the old
     * ones), a metadata write's new folder joins the list, and a reply's `folders`
     * (the committed list, as the card's read builds it) replaces it.
     *
     * - The asset-mutation epoch is marked again first, whatever happens after: a
     *   list read already in flight was answered before this commit and must not
     *   land over it (as `_acknowledgeGalleryAssets` does).
     * - Only while the card is still on the project the write was sent for.
     * - A gallery mounted since the write began (collapsed and expanded again) did
     *   not paint it: it gets the folded list.
     * - This node's open fullscreen editor re-reads its assets: the controller's
     *   gate counts that editor's owner with its own, so the adopted write would
     *   hide from it.
     * - Then the write is adopted: the `project_updated` it caused refreshes nothing.
     */
    _acknowledgeDormantAssets(fieldsById, {
        folders = null, requestId = "", projectDir = "", gallery = null, reason = "asset_write_complete",
    } = {}) {
        const projectId = projectIdFromDir(projectDir);
        if (projectId) markProjectAssetMutation(projectId, reason);
        if (this._destroyed || !projectDir || this.state.projectDir !== projectDir) return false;
        const cache = this.moduleCache.assets;
        if (cache && Array.isArray(cache.assets)) {
            const named = fieldsById || {};
            const ids = new Set(Object.keys(named));
            const assets = ids.size
                ? cache.assets.map((asset) => (ids.has(asset?.asset_id) ? { ...asset, ...named[asset.asset_id] } : asset))
                : cache.assets;
            const folderSet = new Set(Array.isArray(folders) ? folders : (cache.folders || []));
            for (const fields of Object.values(named)) {
                if (fields?.folder && !fields.trashed_at) folderSet.add(fields.folder);
            }
            this.moduleCache.assets = {
                ...cache,
                assets,
                folders: Array.from(folderSet).filter(Boolean).sort((a, b) => a.localeCompare(b)),
            };
            const mounted = this._activeDormantAssetGallery;
            if (mounted && mounted !== gallery) mounted.setData(this.moduleCache.assets);
            if (mounted) this._dormantAssetGalleryData = this.moduleCache.assets;
        }
        this.fullscreenSession?.refresh(["assets"], {
            assetRefresh: { mode: "read", waveId: allocateAssetRefreshWave(reason), reason },
        });
        this._invalidateModules(["assets"], { keepModuleIds: ["assets"] });
        if (requestId) adoptWrite(requestId);
        return true;
    }

    /**
     * Settle a gallery write whose answer may carry committed records: folded and
     * adopted when it does, otherwise (a server older than this page, until it
     * restarts; expiry with `committedGalleryFields`) deferred to the awaited
     * list read every write made before write pipeline Phase 5.
     */
    async _settleDormantAssetWrite({ fieldsById, folders = null, requestId, projectDir, gallery, reason,
        fullscreenKeys = ["assets"] }) {
        if (fieldsById) {
            this._acknowledgeDormantAssets(fieldsById, { folders, requestId, projectDir, gallery, reason });
            return;
        }
        if (requestId) deferWrite(requestId, ["assets"]);
        this._invalidateModules(["assets"], { keepModuleIds: ["assets"] });
        this._reloadExpandedModuleIfNeeded(["assets"], { skipModuleIds: ["assets"] });
        await this._refreshAfterAssetMutation(reason, fullscreenKeys);
    }

    /** A write the card follows with its asset and summary reads, adopted by them. */
    async _refreshAfterDeletingAssets(requestId, reason) {
        if (requestId) deferWrite(requestId, ["assets"]);
        this._invalidateModules(["assets", "scene", "queue"]);
        this._reloadExpandedModuleIfNeeded(["assets", "scene", "queue"], { skipModuleIds: ["assets"] });
        await this._refreshAfterAssetMutation(reason);
    }

    async _updateAssetMetadata(assetId, updates) {
        if (!this.state.projectDir || !assetId) return null;
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_metadata");
        const { payload: updatedAsset, requestId } = await this._runDormantAssetWrite(
            `/assets/${encodeURIComponent(assetId)}`, "PUT", updates);
        // The answer is the full asset as committed; the keys this write set are folded.
        this._acknowledgeDormantAssets({ [assetId]: pickAssetFields(updatedAsset, Object.keys(updates || {})) },
            { requestId, projectDir, gallery, reason: "asset_metadata_complete" });
        return updatedAsset;
    }

    async _getAssetUsages(assetId) {
        if (!this.state.projectDir || !assetId) return null;
        const resp = await fetch(api.apiURL(`/sonder-editor/project/${projectIdFromDir(this.state.projectDir)}/assets/${assetId}/usages`));
        if (!resp.ok) {
            throw new Error(`Asset usage fetch failed: ${resp.status}`);
        }
        return await resp.json();
    }

    async _getBulkAssetUsages(assetIds) {
        if (!this.state.projectDir || !Array.isArray(assetIds) || !assetIds.length) return null;
        const resp = await fetch(api.apiURL(`/sonder-editor/project/${projectIdFromDir(this.state.projectDir)}/assets/bulk-usages`), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ asset_ids: assetIds }),
        });
        if (!resp.ok) {
            throw new Error(`Bulk asset usage fetch failed: ${resp.status}`);
        }
        return await resp.json();
    }

    async _bulkMoveAssets(assetIds, folder = "") {
        if (!this.state.projectDir || !Array.isArray(assetIds) || !assetIds.length) return { updated: 0 };
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_folder_move");
        const { payload, requestId } = await this._runDormantAssetWrite(
            "/assets/bulk-move", "PUT", { asset_ids: assetIds, folder });
        await this._settleDormantAssetWrite({
            fieldsById: committedGalleryFields(payload),
            folders: Array.isArray(payload.folders) ? payload.folders : null,
            requestId, projectDir, gallery, reason: "asset_folder_move_complete",
        });
        return payload;
    }

    async _deleteAsset(assetId, force = false) {
        if (!this.state.projectDir || !assetId) return { status: "noop" };
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_trash");
        // A code-less 409 is a usage/favorite protection the author can confirm; a
        // stale version is retried; a frozen input or any other refusal throws.
        const { payload, requestId } = await this._runDormantAssetWrite(
            `/assets/${encodeURIComponent(assetId)}`, "DELETE", { force: !!force });
        if (payload.status === "conflict") return payload;
        await this._settleDormantAssetWrite({
            fieldsById: committedGalleryFields(payload), requestId, projectDir, gallery,
            reason: "asset_trash_complete", fullscreenKeys: ["assets", "scenes", "queue"],
        });
        return { status: "trashed", ...payload };
    }

    async _restoreAsset(assetId) {
        if (!this.state.projectDir || !assetId) return { status: "noop" };
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_restore");
        const { payload, requestId } = await this._runDormantAssetWrite(
            "/assets/restore", "POST", { asset_id: assetId });
        await this._settleDormantAssetWrite({
            fieldsById: committedGalleryFields(payload), requestId, projectDir, gallery,
            reason: "asset_restore_complete", fullscreenKeys: ["assets", "scenes", "queue"],
        });
        return { status: "restored", ...payload };
    }

    async _bulkRestoreAssets(assetIds) {
        if (!this.state.projectDir || !Array.isArray(assetIds) || !assetIds.length) return { status: "noop" };
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_bulk_restore");
        // `unchanged` records included: already out of Trash, in the folder they name.
        const { payload, requestId } = await this._runDormantAssetWrite(
            "/assets/bulk-restore", "POST", { asset_ids: assetIds });
        await this._settleDormantAssetWrite({
            fieldsById: committedGalleryFields(payload), requestId, projectDir, gallery,
            reason: "asset_bulk_restore_complete", fullscreenKeys: ["assets", "scenes", "queue"],
        });
        return { status: "restored", ...payload };
    }

    async _bulkDeleteAssets(assetIds, force = false) {
        if (!this.state.projectDir || !Array.isArray(assetIds) || !assetIds.length) return { status: "noop" };
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_bulk_trash");
        const { payload, requestId } = await this._runDormantAssetWrite(
            "/assets/bulk-delete", "POST", { asset_ids: assetIds, force: !!force });
        if (payload.status === "conflict") return payload;
        await this._settleDormantAssetWrite({
            fieldsById: committedGalleryFields(payload), requestId, projectDir, gallery,
            reason: "asset_bulk_trash_complete", fullscreenKeys: ["assets", "scenes", "queue"],
        });
        return { status: "trashed", ...payload };
    }

    // Permanent deletes carry the usage keys their dialog confirmed: the server
    // refuses an asset no longer in Trash (`not_in_trash`) or used anywhere the dialog
    // did not show (`usages_changed`), on every attempt, so the retry is safe. Only a
    // code-less 409 is a usage question. A missing list is left out of the body, so
    // the server refuses it rather than read it as no uses.
    async _permanentDeleteAsset(assetId, force = false, confirmedUsageKeys = null, cutoffItem = null) {
        if (!this.state.projectDir || !assetId) return { status: "noop" };
        markProjectAssetMutation(projectIdFromDir(this.state.projectDir), "asset_permanent_delete");
        const { payload, requestId } = await this._runDormantAssetWrite("/assets/permanent", "POST", {
            asset_id: assetId, force: !!force,
            confirmed_usage_keys: Array.isArray(confirmedUsageKeys) ? confirmedUsageKeys.filter((key) => typeof key === "string") : undefined,
        }, cutoffItem);
        if (payload.status === "conflict") return payload;
        await this._refreshAfterDeletingAssets(requestId, "asset_permanent_delete_complete");
        return { status: "deleted", ...payload };
    }

    async _bulkPermanentDeleteAssets(assetIds, force = false, confirmedUsageKeys = null, cutoffItem = null) {
        if (!this.state.projectDir || !Array.isArray(assetIds) || !assetIds.length) return { status: "noop" };
        markProjectAssetMutation(projectIdFromDir(this.state.projectDir), "asset_bulk_permanent_delete");
        const { payload, requestId } = await this._runDormantAssetWrite("/assets/bulk-permanent-delete", "POST", {
            asset_ids: assetIds, force: !!force,
            confirmed_usage_keys: Array.isArray(confirmedUsageKeys) ? confirmedUsageKeys.filter((key) => typeof key === "string") : undefined,
        }, cutoffItem);
        if (payload.status === "conflict") return payload;
        await this._refreshAfterDeletingAssets(requestId, "asset_bulk_permanent_delete_complete");
        return { status: "deleted", ...payload };
    }

    async _emptyTrash(assetIds = [], cutoffItem = null) {
        if (!this.state.projectDir) return { status: "noop" };
        markProjectAssetMutation(projectIdFromDir(this.state.projectDir), "asset_empty_trash");
        // The ids the user confirmed; the server re-validates them on every attempt.
        const { payload, requestId } = await this._runDormantAssetWrite("/assets/empty-trash", "POST",
            { asset_ids: Array.isArray(assetIds) ? assetIds : [] }, cutoffItem);
        await this._refreshAfterDeletingAssets(requestId, "asset_empty_trash_complete");
        return { status: "deleted", ...payload };
    }

    async _createAssetFolder(folderName) {
        if (!this.state.projectDir || !folderName) return [];
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_folder_create");
        const { payload, requestId } = await this._runDormantAssetWrite(
            "/assets/folders", "POST", { folder: folderName });
        const folders = Array.isArray(payload.folders) ? payload.folders : [];
        this._acknowledgeDormantAssets({}, {
            folders, requestId, projectDir, gallery, reason: "asset_folder_create_complete",
        });
        return folders;
    }

    async _renameAssetFolder(folderName, newFolderName) {
        if (!this.state.projectDir || !folderName || !newFolderName) return [];
        const projectDir = this.state.projectDir;
        const gallery = this._activeDormantAssetGallery;
        markProjectAssetMutation(projectIdFromDir(projectDir), "asset_folder_rename");
        const { payload, requestId } = await this._runDormantAssetWrite(
            "/assets/folders", "PUT", { old_folder: folderName, new_folder: newFolderName });
        await this._settleDormantAssetWrite({
            fieldsById: committedGalleryFields(payload),
            folders: Array.isArray(payload.folders) ? payload.folders : null,
            requestId, projectDir, gallery, reason: "asset_folder_rename_complete",
        });
        return payload || { folders: [] };
    }

    async _deleteAssetFolder(folderName, force = false, assetIds = []) {
        if (!this.state.projectDir || !folderName) return { status: "noop" };
        markProjectAssetMutation(projectIdFromDir(this.state.projectDir), "asset_folder_delete");
        const { payload, requestId } = await this._runDormantAssetWrite("/assets/folders", "DELETE",
            { folder: folderName, force: !!force, asset_ids: Array.isArray(assetIds) ? assetIds : [] });
        if (payload?.status === "conflict") return payload;
        await this._refreshAfterDeletingAssets(requestId, "asset_folder_delete_complete");
        return { status: "deleted", ...(payload || {}) };
    }

    async _replaceAsset(assetId, file) {
        if (!this.state.projectDir || !assetId || !file) return null;
        // The file is chosen: a Run pressed during the upload waits for it (Run
        // cutoff, Part 1.2). The replace POST carries this item.
        const cutoffItem = getRunCutoff().open({
            projectId: projectIdFromDir(this.state.projectDir), label: "asset replace" });
        let payload;
        try {
            payload = await replaceAssetInProject(this.state.projectDir, assetId, file,
                cutoffItem.stub ? null : { cutoffItem, cutoffWrite: null }, this._writeOwner);
        } finally {
            cutoffItem.end();
        }
        const replaceId = ownWriteRequestId(payload);
        if (replaceId) deferWrite(replaceId, ["assets"]);
        this._invalidateModules(["assets", "scene", "queue"]);
        this._reloadExpandedModuleIfNeeded(["assets", "scene", "queue"], { skipModuleIds: ["assets"] });
        await this._refreshAfterAssetMutation("asset_replace_complete");
        return payload?.asset || null;
    }

    async _loadDormantAssets(signal) {
        const projectDir = this.state.projectDir;
        const sceneId = this.state.sceneId || "";
        const assetsPromise = fetchJson(buildDormantAssetsUrl(projectDir), signal);
        const scenePromise = sceneId
            ? fetchJson(buildSceneUrl(projectDir, sceneId), signal).catch((error) => {
                if (error?.name === "AbortError") throw error;
                console.warn("[Sonder] Failed to load scene for asset gallery scope:", error);
                return null;
            })
            : Promise.resolve(null);
        const [payload, scene] = await Promise.all([assetsPromise, scenePromise]);
        const normalized = Array.isArray(payload)
            ? { assets: payload, folders: [] }
            : { assets: payload.assets || [], folders: payload.folders || [] };
        this._rememberAssetIds(normalized, projectDir);
        return {
            ...normalized,
            listVersion: Array.isArray(payload) ? "" : String(payload.modified_at || ""),
            currentSceneAssetIds: deriveCurrentSceneAssetIds(scene, normalized.assets),
        };
    }

    async _loadQueueModule(signal) {
        const queue = await fetchJson(buildQueueUrl(this.state.projectDir), signal);
        return Array.isArray(queue) ? queue : [];
    }

    async _loadPreviewModule(signal) {
        const summary = this.state.dormantSummary;
        const activeQueueJob = summary?.active_queue_job || null;
        const queuePreviewActive = coerceBoolean(this.state.renderQueueActive, true) && !!activeQueueJob;
        const sceneId = (queuePreviewActive && activeQueueJob?.scene_id)
            ? activeQueueJob.scene_id
            : (summary?.active_scene?.scene_id || this.state.sceneId);
        if (!sceneId) {
            return {
                kind: "empty",
                label: "Viewport Preview",
                subtitle: "Open the editor to choose a scene.",
            };
        }

        const assetsPromise = this.moduleCache.assets?.assets
            ? Promise.resolve(this.moduleCache.assets.assets)
            : this._loadDormantAssets(signal).then((payload) => {
                this.moduleCache.assets = payload;
                return payload.assets;
            });

        const [scene, assets] = await Promise.all([
            fetchJson(buildSceneUrl(this.state.projectDir, sceneId), signal),
            assetsPromise,
        ]);

        const durationFrames = Math.max(
            0,
            parseInt(scene?.duration_frames, 10)
                || parseInt(summary?.active_scene?.duration_frames, 10)
                || 0
        );
        const selection = summary?.active_scene?.selection || {};
        const resolveRange = (startValue, endValue) => {
            if (durationFrames <= 0) return [0, 0];
            const start = clamp(Math.max(0, parseInt(startValue, 10) || 0), 0, durationFrames);
            const end = clamp(Math.max(0, parseInt(endValue, 10) || 0), 0, durationFrames);
            if (end > start) return [start, end];
            return [0, durationFrames];
        };

        let rangeStartFrame = 0;
        let rangeEndFrame = durationFrames;
        let previewSource = "selection";
        let sourceLabel = summary?.active_scene?.name || scene?.name || "Scene";
        if (queuePreviewActive) {
            [rangeStartFrame, rangeEndFrame] = resolveRange(
                activeQueueJob.selection_start,
                activeQueueJob.selection_end
            );
            previewSource = "queue";
            sourceLabel = activeQueueJob.scene_name || scene?.name || sourceLabel;
        } else {
            [rangeStartFrame, rangeEndFrame] = resolveRange(
                selection.generation_start_frame,
                selection.generation_end_frame
            );
            if (selection.is_full_scene) {
                previewSource = "scene";
            }
        }
        const hasPreviewRange = durationFrames > 0 && rangeEndFrame > rangeStartFrame;
        const rawInitialFrame = (queuePreviewActive || previewSource === "scene")
            ? rangeStartFrame
            : (parseInt(this.state.selectionStart, 10) || rangeStartFrame);
        const initialFrame = hasPreviewRange
            ? clamp(
                rawInitialFrame,
                rangeStartFrame,
                Math.max(rangeStartFrame, rangeEndFrame - 1)
            )
            : 0;
        const queueFps = queuePreviewActive ? Number(activeQueueJob.scene_fps) : 0;
        const queueWidth = queuePreviewActive ? parseInt(activeQueueJob.scene_width, 10) : 0;
        const queueHeight = queuePreviewActive ? parseInt(activeQueueJob.scene_height, 10) : 0;
        // Resolved executing prompt, matching the range source: queue jobs
        // carry their frozen prompt verbatim; live falls back to the scene
        // payload's context-window compose
        const previewPrompt = queuePreviewActive
            ? String(activeQueueJob.preview_prompt ?? "")
            : String(summary?.active_scene?.preview_prompt ?? "");
        // Dormant preview is frame-accurate like fullscreen, so auto/blob use
        // whole-file blob loading. Direct streaming remains an explicit opt-in.
        const streamingModeSetting = getEditorSettings()?.playback?.streamingMode ?? "auto";
        const streamingMode = streamingModeSetting === "direct" ? "direct" : "blob";
        return {
            kind: "viewport",
            streamingMode,
            streamingModeSetting,
            label: "Viewport Preview",
            subtitle: previewSource === "queue" ? `${sourceLabel} - Queue` : sourceLabel,
            previewPrompt,
            scene,
            assets,
            fps: Math.max(
                1,
                queueFps
                    || Number(scene?.fps)
                    || Number(summary?.active_scene?.effective_fps)
                    || Number(summary?.fps)
                    || 24
            ),
            initialFrame,
            durationFrames,
            rangeStartFrame,
            rangeEndFrame,
            previewSource,
            activeQueueJob: queuePreviewActive ? activeQueueJob : null,
            frameWidth: Math.max(
                1,
                queueWidth
                    || parseInt(scene?.width, 10)
                    || parseInt(summary?.active_scene?.effective_width, 10)
                    || 1280
            ),
            frameHeight: Math.max(
                1,
                queueHeight
                    || parseInt(scene?.height, 10)
                    || parseInt(summary?.active_scene?.effective_height, 10)
                    || 720
            ),
        };
    }

    _mountAssetsModule(container, data) {
        const galleryHost = container.appendChild(style(document.createElement("div"), `
            display: flex;
            flex-direction: column;
            flex: 1 1 auto;
            min-height: 0;
            height: 100%;
            width: 100%;
            overflow: hidden;
        `));
        const gallery = mountSharedAssetGallery(galleryHost, {
            ownerId: `sonder-editor-${this.node?.id ?? "anon"}:dormant-gallery`,
            // The canvas card's drags land on the ComfyUI graph (extension.js).
            dropTarget: "graph",
            getProjectDir: () => this.state.projectDir,
            initialData: data || { assets: [], folders: [] },
            formatReferenceTag: () => null,
            onImportFiles: async (files, folder) => await this.importFiles(files, folder),
            onUpdateAsset: async (assetId, updates) => await this._updateAssetMetadata(assetId, updates),
            onGetAssetUsages: async (assetId) => await this._getAssetUsages(assetId),
            onGetBulkAssetUsages: async (assetIds) => await this._getBulkAssetUsages(assetIds),
            onDeleteAsset: async (assetId, force) => await this._deleteAsset(assetId, force),
            onBulkMoveAssets: async (assetIds, folder) => await this._bulkMoveAssets(assetIds, folder),
            onBulkDeleteAssets: async (assetIds, force) => await this._bulkDeleteAssets(assetIds, force),
            onRestoreAsset: async (assetId) => await this._restoreAsset(assetId),
            onBulkRestoreAssets: async (assetIds) => await this._bulkRestoreAssets(assetIds),
            onPermanentDeleteAsset: async (assetId, force, confirmedUsageKeys, cutoffItem) =>
                await this._permanentDeleteAsset(assetId, force, confirmedUsageKeys, cutoffItem),
            onBulkPermanentDeleteAssets: async (assetIds, force, confirmedUsageKeys, cutoffItem) =>
                await this._bulkPermanentDeleteAssets(assetIds, force, confirmedUsageKeys, cutoffItem),
            onEmptyTrash: async (assetIds, cutoffItem) => await this._emptyTrash(assetIds, cutoffItem),
            // A run-reading gallery write's cutoff item, opened when it is queued.
            openCutoffItem: (label) => getRunCutoff().open({
                projectId: projectIdFromDir(this.state.projectDir), label }),
            onCreateFolder: async (folderName) => await this._createAssetFolder(folderName),
            onRenameFolder: async (folderName, newFolderName) => await this._renameAssetFolder(folderName, newFolderName),
            // The canvas host keeps no gesture diagnostics; the confirmed ids come last.
            onDeleteFolder: async (folderName, force, _diagnostics, assetIds) =>
                await this._deleteAssetFolder(folderName, force, assetIds),
            onReplaceAsset: async (assetId, file) => await this._replaceAsset(assetId, file),
            // Create, Rebuild, Remove Proxy and Build now (proxy_actions.js).
            onProxyAction: (action, assetIds) => runProxyAction(projectIdFromDir(this.state.projectDir), action, assetIds),
            onOpenSourceWorkflow: async (asset) => {
                await window.__SONDER_OPEN_SOURCE_WORKFLOW__?.(this.state.projectDir, asset);
            },
            // `explicit` comes from the Refresh button and menu only; their
            // failure rejects so the gallery can say so. Implicit refreshes
            // (after Import, a move, a drop) stay silent as before.
            onRefresh: async ({ explicit = false } = {}) => {
                try {
                    await this._refreshAssets({
                        mode: "sync",
                        waveId: allocateAssetRefreshWave("dormant_manual_refresh"),
                        reason: "dormant_manual_refresh",
                        manual: true,
                        rethrow: explicit,
                    });
                } finally {
                    this.card.syncModuleContainerHeight?.();
                }
            },
            onRequestResize: () => this.card.syncModuleContainerHeight?.(),
            // A detail or search read found the gallery's list older than the asset.
            onRequestAssetListRefresh: async ({ requiredVersion = "", reason = "gallery_detail_mismatch" } = {}) =>
                await this._refreshAssets({ mode: "read", requiredVersion, reason }),
        });
        this._activeDormantAssetGallery = gallery;
        this._dormantAssetGalleryData = data;
        return () => {
            if (this._activeDormantAssetGallery === gallery) {
                this._activeDormantAssetGallery = null;
            }
            gallery.destroy();
        };
    }

    /** New asset data for the mounted gallery, in place; false when none is mounted. */
    _updateAssetsModule(data) {
        const gallery = this._activeDormantAssetGallery;
        if (!gallery) return false;
        // `_seedAssetRefreshResult` has usually handed this exact object over already.
        if (this._dormantAssetGalleryData !== data) gallery.setData(data);
        this._dormantAssetGalleryData = data;
        return true;
    }

    _mountPreviewModule(container, data) {
        const previousOverflowX = container.style.overflowX;
        const previousOverflowY = container.style.overflowY;
        container.style.overflowX = "hidden";
        container.style.overflowY = "hidden";

        const wrap = style(document.createElement("div"), `
            display: flex;
            flex-direction: column;
            gap: 8px;
            flex: 1 1 auto;
            min-height: 0;
            overflow: hidden;
        `);
        container.appendChild(wrap);

        const header = style(document.createElement("div"), `
            display: flex;
            flex-direction: column;
            gap: 2px;
            flex: 0 0 auto;
        `);
        const title = style(document.createElement("div"), `
            color: ${CHROME.text};
            font-size: 11px;
            font-weight: 600;
        `);
        title.textContent = data.label || "Preview";
        const subtitle = style(document.createElement("div"), `
            color: ${CHROME.textDim};
            font-size: 10px;
            word-break: break-word;
        `);
        subtitle.textContent = data.subtitle || "";
        header.append(title, subtitle);
        if (data.previewPrompt) {
            // Resolved executing prompt (frozen job prompt on queue source,
            // live context-window compose otherwise); 2-line clamp, full
            // text on hover
            const promptLine = style(document.createElement("div"), `
                color: ${CHROME.textDim};
                font-size: 10px;
                line-height: 1.35;
                word-break: break-word;
                display: -webkit-box;
                -webkit-line-clamp: 2;
                -webkit-box-orient: vertical;
                overflow: hidden;
            `);
            promptLine.textContent = data.previewPrompt;
            promptLine.title = data.previewPrompt;
            header.appendChild(promptLine);
        }
        wrap.appendChild(header);

        const surface = style(document.createElement("div"), `
            flex: 1 1 0;
            min-height: 0;
            border-radius: 6px;
            border: 1px solid ${CHROME.border};
            background: ${CHROME.panelMuted};
            overflow: hidden;
            display: flex;
            align-items: center;
            justify-content: center;
            position: relative;
        `);
        wrap.appendChild(surface);

        if (data.kind === "empty") {
            const emptyEl = style(document.createElement("div"), `
                color: ${CHROME.textDim};
                font-size: 10px;
                padding: 14px;
                text-align: center;
            `);
            emptyEl.textContent = data.subtitle || "No preview available.";
            surface.appendChild(emptyEl);
            return () => {
                container.style.overflowX = previousOverflowX;
                container.style.overflowY = previousOverflowY;
            };
        }

        const stage = style(document.createElement("div"), `
            width: 100%;
            height: 100%;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 8px;
            box-sizing: border-box;
            position: relative;
            overflow: hidden;
        `);
        const canvas = style(document.createElement("canvas"), `
            display: block;
            background: #000;
            border-radius: 6px;
            box-shadow: 0 10px 22px rgba(0,0,0,0.28);
        `);
        stage.appendChild(canvas);
        surface.appendChild(stage);

        const transport = style(document.createElement("div"), `
            display: flex;
            flex-direction: column;
            gap: 8px;
            flex: 0 0 auto;
        `);
        wrap.appendChild(transport);

        const buttonRow = style(document.createElement("div"), `
            display: flex;
            align-items: center;
            gap: 6px;
            flex-wrap: wrap;
        `);
        transport.appendChild(buttonRow);

        const playBtn = style(document.createElement("button"), buttonStyle("subtle", {
            padding: "5px 10px",
            fontSize: "10px",
        }));
        playBtn.type = "button";
        playBtn.style.minWidth = "48px";

        const audioBtn = style(document.createElement("button"), buttonStyle("muted", {
            padding: "5px 10px",
            fontSize: "10px",
        }));
        audioBtn.type = "button";
        audioBtn.style.minWidth = "64px";

        const modeLabel = style(document.createElement("span"), `
            color: ${CHROME.textDim};
            font-size: 10px;
            margin-left: auto;
            white-space: nowrap;
        `);
        buttonRow.append(playBtn, audioBtn, modeLabel);

        const scrubRow = style(document.createElement("div"), `
            display: flex;
            align-items: center;
            gap: 8px;
            flex-wrap: wrap;
        `);
        const scrubber = document.createElement("input");
        scrubber.type = "range";
        scrubber.min = "0";
        scrubber.step = "1";
        scrubber.style.cssText = `
            flex: 1 1 140px;
            min-width: 120px;
            accent-color: ${THEME.accent};
        `;
        const frameLabel = style(document.createElement("div"), `
            color: ${THEME.fg1};
            font-size: 10px;
            min-width: 92px;
            text-align: right;
            white-space: nowrap;
            font-family: ${FONT.mono};
            margin-left: auto;
        `);
        scrubRow.append(scrubber, frameLabel);
        transport.appendChild(scrubRow);

        const projectDir = this.state.projectDir;
        const mediaStreamingMode = data.streamingMode === "direct" ? "direct" : "blob";
        dormantBoundaryDebugEvent("resolved-mode", {
            mode: mediaStreamingMode,
            setting: data.streamingModeSetting || "",
        });
        const assetsByPath = new Map((data.assets || []).map((asset) => [asset.path, asset]));
        const effectiveFps = Math.max(1, Number(data.fps) || 24);
        const totalFrames = Math.max(0, parseInt(data.durationFrames, 10) || 0);
        const rawRangeStart = Math.max(0, parseInt(data.rangeStartFrame, 10) || 0);
        const rawRangeEnd = Math.max(0, parseInt(data.rangeEndFrame, 10) || totalFrames);
        let rangeStartFrame = clamp(rawRangeStart, 0, totalFrames);
        let rangeEndFrame = clamp(rawRangeEnd, 0, totalFrames);
        if (rangeEndFrame <= rangeStartFrame) {
            rangeStartFrame = 0;
            rangeEndFrame = totalFrames;
        }
        const hasFrameRange = totalFrames > 0 && rangeEndFrame > rangeStartFrame;
        const firstRenderableFrame = hasFrameRange ? rangeStartFrame : 0;
        const lastRenderableFrame = hasFrameRange ? Math.max(rangeStartFrame, rangeEndFrame - 1) : 0;
        const playableFrameCount = hasFrameRange ? rangeEndFrame - rangeStartFrame : 0;
        const overlapsPreviewRange = (startValue, endValue) => {
            if (!hasFrameRange) return false;
            const start = Math.max(0, parseInt(startValue, 10) || 0);
            const end = Math.max(0, parseInt(endValue, 10) || 0);
            return start < rangeEndFrame && end > rangeStartFrame;
        };
        const hasSceneAudio = (data.scene?.audio_tracks || []).some((track) => {
            if (track?.muted) return false;
            if (!overlapsPreviewRange(track.timeline_start_frame, track.timeline_end_frame)) return false;
            if (isAudioLaneHidden(data.scene, track.lane_index || 0)) return false;
            return !assetsByPath.get(track.source_path)?.missing;
        });

        let currentFrame = hasFrameRange
            ? clamp(parseInt(data.initialFrame, 10) || firstRenderableFrame, firstRenderableFrame, lastRenderableFrame)
            : 0;
        let destroyed = false;
        let isPlaying = false;
        let audioEnabled = hasSceneAudio;
        let playbackRaf = 0;
        let renderRaf = 0;
        let pendingRenderForceSeek = false;
        let playbackStartTs = 0;
        let playbackStartFrame = currentFrame;
        let currentTarget = null;
        let lastTargetSignature = "";
        let lastCommittedVideoSignature = "";
        let playbackBlockedSinceMs = 0;
        let lastPlaybackBlockKey = "";
        let lastPlaybackFallbackKey = "";
        let lastPlaybackTimeoutKey = "";
        let activeVideoKeys = new Set();
        let activeAudioKeys = new Set();
        const previewImageCache = new Map();
        const videoEntries = new Map();
        const audioEntries = new Map();
        const dormantSourceLoadCounts = new Map();
        const DORMANT_PLAYBACK_DRIFT_SEEK_SEC = 0.35;
        const DORMANT_PLAYBACK_DRIFT_SEEK_COOLDOWN_MS = 250;
        const DORMANT_PLAYBACK_BLOCK_HOLD_MS = 400;

        const clipPlaybackKey = (clip) => clip?.clip_id || `${clip?.source_path || ""}:${clip?.timeline_start_frame || 0}:${clip?.track_index || 0}`;
        const audioPlaybackKey = (track) => track?.track_id || `${track?.source_path || ""}:${track?.timeline_start_frame || 0}:${track?.lane_index || 0}`;
        const renderFrameIndex = () => (hasFrameRange ? clamp(currentFrame, firstRenderableFrame, lastRenderableFrame) : 0);
        const getTargetForFrame = (frame) => pickPreviewTargetForFrame(
            projectDir,
            data.scene,
            data.assets,
            frame,
            {
                width: data.frameWidth,
                height: data.frameHeight,
            }
        );
        const getTargetForCurrentFrame = () => getTargetForFrame(renderFrameIndex());

        function targetSignature(target) {
            if (!target) return "none";
            if (target.kind === "video") {
                return `video:${target.key || clipPlaybackKey(target.clip)}:${target.clip?.source_path || ""}:${target.displayVariant || ""}:${target.displayRev || ""}`;
            }
            if (target.kind === "composite") {
                const layerKey = (target.layers || [])
                    .map((layer) => `${layer?.key || clipPlaybackKey(layer?.clip)}:${layer?.sourcePath || layer?.clip?.source_path || ""}:${layer?.displayVariant || ""}:${layer?.displayRev || ""}`)
                    .join(",");
                return `composite:${layerKey}`;
            }
            if (target.kind === "blocked") {
                return `blocked:${target.subtitle || ""}:${target.displayKey || ""}`;
            }
            if (target.kind === "image") {
                return `image:${target.posterUrl || ""}`;
            }
            if (target.kind === "missing") {
                return `missing:${target.subtitle || target.label || ""}`;
            }
            return target.kind || "empty";
        }

        const consumePointerOnly = (event) => consumeDormantPointer(event);
        stage.addEventListener("pointerdown", consumePointerOnly);
        stage.addEventListener("mousedown", consumePointerOnly);
        playBtn.addEventListener("pointerdown", consumePointerOnly);
        playBtn.addEventListener("mousedown", consumePointerOnly);
        audioBtn.addEventListener("pointerdown", consumePointerOnly);
        audioBtn.addEventListener("mousedown", consumePointerOnly);
        scrubber.addEventListener("pointerdown", consumePointerOnly);
        scrubber.addEventListener("mousedown", consumePointerOnly);

        function getTargetLayers(target) {
            if (!target) return [];
            if (target.kind === "video") {
                return [{
                    key: target.key || clipPlaybackKey(target.clip),
                    clip: target.clip,
                    sourcePath: target.clip?.source_path || "",
                    asset: target.asset || null,
                    displayVariant: target.displayVariant || "",
                    displayRev: target.displayRev || "",
                    mediaUrl: target.mediaUrl || buildProjectAssetViewURL(projectDir, target.clip?.source_path || ""),
                    posterUrl: target.posterUrl || null,
                    opacity: Math.max(0, Math.min(1, Number(target.clip?.opacity ?? 1))),
                    missing: false,
                }];
            }
            if (target.kind === "composite") {
                return (target.layers || []).filter(layer => layer?.clip);
            }
            return [];
        }

        function getAudioTracksAtFrame(frame) {
            return (data.scene?.audio_tracks || [])
                .filter(track => frame >= track.timeline_start_frame && frame < track.timeline_end_frame)
                .filter(track => overlapsPreviewRange(track.timeline_start_frame, track.timeline_end_frame))
                .filter(track => !track.muted)
                .filter(track => !isAudioLaneHidden(data.scene, track.lane_index || 0))
                .filter(track => !assetsByPath.get(track.source_path)?.missing)
                .sort((a, b) => (a.lane_index || 0) - (b.lane_index || 0));
        }

        function clampMediaTime(mediaEl, seconds) {
            const raw = Math.max(0, Number(seconds) || 0);
            const duration = Number(mediaEl?.duration);
            if (Number.isFinite(duration) && duration > 0) {
                return clamp(raw, 0, duration);
            }
            return raw;
        }

        function sourceTimeForClip(clip, frame) {
            const sourceFrame = Math.max(
                0,
                frame - (parseInt(clip?.timeline_start_frame, 10) || 0) + (parseInt(clip?.source_in_frame, 10) || 0)
            );
            return (sourceFrame + 0.5) / effectiveFps;
        }

        function sourceTimeForAudio(track, frame) {
            const sourceFrame = Math.max(
                0,
                frame - (parseInt(track?.timeline_start_frame, 10) || 0) + (parseInt(track?.source_in_frame, 10) || 0)
            );
            return sourceFrame / effectiveFps;
        }

        function dormantNowMs() {
            return (typeof performance !== "undefined" && typeof performance.now === "function")
                ? performance.now()
                : Date.now();
        }

        function mediaHasMetadata(mediaEl) {
            return (mediaEl?.readyState || 0) >= 1 || Number.isFinite(Number(mediaEl?.duration));
        }

        function mediaIsDrawable(mediaEl) {
            return !!mediaEl && !mediaEl.seeking && (mediaEl.readyState || 0) >= 2;
        }

        function mediaTimeMatches(mediaEl, desiredTime, tolerance = 0.08) {
            return Math.abs((mediaEl?.currentTime || 0) - desiredTime) <= tolerance;
        }

        function expectedDormantPlaybackTime(entry, frame) {
            const startedAtFrame = Number.isFinite(entry?.startedAtFrame) ? entry.startedAtFrame : frame;
            const startedAtMediaTime = Number.isFinite(entry?.startedAtMediaTime) ? entry.startedAtMediaTime : 0;
            return startedAtMediaTime + ((frame - startedAtFrame) / effectiveFps);
        }

        function logDormantVideoState(entry, stateName, details = {}) {
            if (!entry) return;
            const debugKey = `${stateName}:${details.reason || ""}:${details.targetTime ?? ""}:${details.readyState ?? ""}`;
            if (entry.lastDebugState === debugKey) return;
            entry.lastDebugState = debugKey;
            dormantBoundaryDebugEvent(stateName, {
                key: entry.key,
                sourcePath: entry.layer?.sourcePath || entry.layer?.clip?.source_path || "",
                ...details,
            });
        }

        function requestDormantVideoSeek(entry) {
            const pending = entry?.pendingSeekTarget;
            const video = entry?.el;
            if (!pending || !video || !mediaHasMetadata(video)) return false;
            if (video.seeking && pending.requested) return false;
            const now = dormantNowMs();
            if (pending.requested && now - (pending.requestedAtMs || 0) < 150) return false;
            const desiredTime = clampMediaTime(video, pending.time);
            if (pending.requested && mediaTimeMatches(video, desiredTime, 0.04)) return false;
            try {
                video.currentTime = desiredTime;
                pending.time = desiredTime;
                pending.requested = true;
                pending.requestedAtMs = now;
                entry.requestedSeekTime = desiredTime;
                logDormantVideoState(entry, "video-seek-request", {
                    frame: pending.frame,
                    reason: pending.reason || "",
                    targetTime: Number(desiredTime.toFixed(4)),
                    readyState: video.readyState || 0,
                });
                return true;
            } catch (error) {
                return false;
            }
        }

        function settleDormantVideo(entry) {
            const pending = entry?.pendingSeekTarget;
            const video = entry?.el;
            if (!pending || !video || !mediaIsDrawable(video)) return false;
            const desiredTime = clampMediaTime(video, pending.time);
            if (!mediaTimeMatches(video, desiredTime, 0.08)) return false;
            entry.readyForDraw = true;
            entry.startedAtFrame = pending.frame;
            entry.startedAtMediaTime = video.currentTime || desiredTime;
            entry.lastCommittedFrame = null;
            entry.lastDrawnMediaTime = null;
            entry.pendingSeekTarget = null;
            entry.requestedSeekTime = Number.NaN;
            entry.lastDebugState = "";
            dormantBoundaryDebugEvent("video-seek-settled", {
                key: entry.key,
                sourcePath: entry.layer?.sourcePath || entry.layer?.clip?.source_path || "",
                frame: pending.frame,
                reason: pending.reason || "",
                mediaTime: Number((video.currentTime || desiredTime).toFixed(4)),
                readyState: video.readyState || 0,
            });
            return true;
        }

        function prepareDormantVideo(entry, layer, frame, reason, { force = false } = {}) {
            const video = entry?.el;
            if (!entry || !video || !layer?.clip) return false;
            entry.layer = layer;

            if (!force && entry.pendingSeekTarget) {
                requestDormantVideoSeek(entry);
                settleDormantVideo(entry);
                return entry.readyForDraw;
            }

            const targetTime = clampMediaTime(video, sourceTimeForClip(layer.clip, frame));
            if (
                !force
                && entry.readyForDraw
                && mediaIsDrawable(video)
                && mediaTimeMatches(video, targetTime, isPlaying ? 0.25 : 0.04)
            ) {
                return true;
            }

            entry.pendingTime = targetTime;
            entry.pendingSeekTarget = {
                time: targetTime,
                frame,
                reason,
                requested: false,
                requestedAtMs: 0,
            };
            entry.readyForDraw = false;
            entry.startedAtFrame = null;
            entry.startedAtMediaTime = 0;
            entry.lastCommittedFrame = null;
            entry.lastDrawnMediaTime = null;
            requestDormantVideoSeek(entry);
            settleDormantVideo(entry);
            return entry.readyForDraw;
        }

        function syncDormantVideoPlayback(entry, layer, frame, { forceSeek = false } = {}) {
            const video = entry?.el;
            if (!entry || !video) return false;
            entry.layer = layer;

            if (forceSeek || entry.pendingSeekTarget || !entry.readyForDraw) {
                prepareDormantVideo(entry, layer, frame, forceSeek ? "force" : "activate", { force: forceSeek });
            }

            if (!entry.readyForDraw) return false;

            if (mediaIsDrawable(video)) {
                const expectedTime = clampMediaTime(video, expectedDormantPlaybackTime(entry, frame));
                const drift = (video.currentTime || 0) - expectedTime;
                const now = dormantNowMs();
                if (
                    Math.abs(drift) > DORMANT_PLAYBACK_DRIFT_SEEK_SEC
                    && now - (entry.lastDriftSeekAtMs || 0) >= DORMANT_PLAYBACK_DRIFT_SEEK_COOLDOWN_MS
                ) {
                    entry.lastDriftSeekAtMs = now;
                    dormantBoundaryDebugEvent("video-drift-correct", {
                        key: entry.key,
                        sourcePath: entry.layer?.sourcePath || entry.layer?.clip?.source_path || "",
                        frame,
                        drift: Number(drift.toFixed(4)),
                        targetTime: Number(expectedTime.toFixed(4)),
                        currentTime: Number((video.currentTime || 0).toFixed(4)),
                    });
                    return prepareDormantVideo(entry, layer, frame, "drift", { force: true });
                }
            }

            video.muted = true;
            if (video.paused) {
                video.play().catch(() => {});
            }
            return true;
        }

        function isDormantVideoDrawable(entry, layer, frame, { playing = isPlaying } = {}) {
            const video = entry?.el;
            if (!entry || !video || !layer?.clip) return false;
            if (entry.pendingSeekTarget) {
                requestDormantVideoSeek(entry);
                settleDormantVideo(entry);
            }
            if (!mediaIsDrawable(video)) return false;
            if (playing) {
                return !!entry.readyForDraw;
            }
            const targetTime = clampMediaTime(video, sourceTimeForClip(layer.clip, frame));
            return mediaTimeMatches(video, targetTime, 0.04);
        }

        function ensureVideoEntry(layer) {
            const key = layer?.key || clipPlaybackKey(layer?.clip);
            if (!key || !layer?.sourcePath) return null;
            if (layer.blocked) {
                // Its original failed here or its proxy went away: drop the element.
                videoEntries.get(key)?.cleanup?.();
                videoEntries.delete(key);
                return null;
            }
            const displayKey = `${layer.displayVariant || ""}:${layer.displayRev || ""}`;
            const existing = videoEntries.get(key);
            if (existing && existing.displayKey === displayKey) {
                existing.layer = layer;
                return existing;
            }
            // The clip now shows another variant (its proxy landed): a new element.
            if (existing) {
                existing.cleanup?.();
                videoEntries.delete(key);
            }

            const video = document.createElement("video");
            video.preload = mediaStreamingMode === "direct" ? "metadata" : "auto";
            video.muted = true;
            video.playsInline = true;

            const entry = {
                key,
                displayKey,
                layer,
                el: video,
                pendingTime: 0,
                startedAtFrame: null,
                startedAtMediaTime: 0,
                lastCommittedFrame: null,
                pendingSeekTarget: null,
                readyForDraw: false,
                lastDrawnMediaTime: null,
                lastDriftSeekAtMs: 0,
                cleanupHandle: null,
                listeners: [],
                cleanup: null,
                lastDebugState: "",
                readyLogged: false,
                requestedSeekTime: Number.NaN,
            };

            let decodeReported = false;
            const onReady = () => {
                if (destroyed) return;
                // An original (or proxy) this browser cannot decode: confirmed (a fetch
                // failure looks the same) and reported, which turns the clip into a
                // notice through the proxy store.
                if (!decodeReported && entry.layer?.asset && mediaFailedToDecode(video)) {
                    decodeReported = true;
                    void confirmAndReportDecodeFailure(projectIdFromDir(projectDir), entry.layer.asset, video,
                        entry.layer.displayVariant === "proxy" ? "proxy" : "original", entry.layer.displayRev || "");
                }
                if ((video.readyState || 0) >= 2 && !entry.readyLogged) {
                    dormantBoundaryDebugEvent("video-ready", {
                        key: entry.key,
                        sourcePath: entry.layer?.sourcePath || entry.layer?.clip?.source_path || "",
                        readyState: video.readyState || 0,
                    });
                    entry.readyLogged = true;
                }
                if (entry.pendingSeekTarget) {
                    requestDormantVideoSeek(entry);
                    settleDormantVideo(entry);
                }
                if (isPlaying && activeVideoKeys.has(entry.key) && entry.readyForDraw) {
                    video.muted = true;
                    video.play().catch(() => {});
                }
                scheduleRender();
            };

            for (const eventName of ["loadedmetadata", "loadeddata", "canplay", "seeked", "error"]) {
                video.addEventListener(eventName, onReady);
                entry.listeners.push([eventName, onReady]);
            }

            entry.cleanupHandle = loadMediaAsBlob(
                layer.mediaUrl || buildProjectAssetViewURL(projectDir, layer.sourcePath),
                video,
                { mode: mediaStreamingMode }
            );
            const sourceLoadKey = `${key}:${layer.sourcePath}`;
            const sourceLoadCount = (dormantSourceLoadCounts.get(sourceLoadKey) || 0) + 1;
            dormantSourceLoadCounts.set(sourceLoadKey, sourceLoadCount);
            dormantBoundaryDebugEvent("video-source-created", {
                key,
                sourcePath: layer.sourcePath,
                count: sourceLoadCount,
                mode: mediaStreamingMode,
            });
            entry.cleanup = () => {
                video.pause();
                entry.cleanupHandle?.cleanup?.();
                for (const [eventName, listener] of entry.listeners) {
                    video.removeEventListener(eventName, listener);
                }
                video.removeAttribute("src");
                try {
                    video.load();
                } catch (error) {}
            };

            videoEntries.set(key, entry);
            return entry;
        }

        function ensureAudioEntry(track) {
            const key = audioPlaybackKey(track);
            if (!key || !track?.source_path) return null;
            const existing = audioEntries.get(key);
            if (existing) {
                existing.track = track;
                return existing;
            }

            const audio = document.createElement("audio");
            audio.preload = "auto";

            const entry = {
                key,
                track,
                el: audio,
                pendingTime: 0,
                cleanupHandle: null,
                listeners: [],
                cleanup: null,
            };

            const onReady = () => {
                if (destroyed || !isPlaying || !audioEnabled || !activeAudioKeys.has(key)) return;
                const desiredTime = clampMediaTime(
                    audio,
                    entry.pendingTime || sourceTimeForAudio(entry.track, renderFrameIndex())
                );
                try {
                    if (Math.abs((audio.currentTime || 0) - desiredTime) > 0.04) {
                        audio.currentTime = desiredTime;
                    }
                } catch (error) {}
                audio.volume = clamp(Number(entry.track?.volume ?? 1), 0, 1);
                audio.play().catch(() => {});
            };

            for (const eventName of ["loadedmetadata", "loadeddata", "canplay", "error"]) {
                audio.addEventListener(eventName, onReady);
                entry.listeners.push([eventName, onReady]);
            }

            // Audio stays blob-loaded regardless of streamingMode (small files,
            // avoids network under-buffer/drift) — matches the fullscreen surface.
            entry.cleanupHandle = loadMediaAsBlob(
                buildProjectAssetViewURL(projectDir, track.source_path),
                audio,
                { mode: "blob" }
            );
            entry.cleanup = () => {
                audio.pause();
                entry.cleanupHandle?.cleanup?.();
                for (const [eventName, listener] of entry.listeners) {
                    audio.removeEventListener(eventName, listener);
                }
                audio.removeAttribute("src");
                try {
                    audio.load();
                } catch (error) {}
            };

            audioEntries.set(key, entry);
            return entry;
        }

        function pauseAllVideos() {
            for (const entry of videoEntries.values()) {
                entry.el.pause();
            }
            activeVideoKeys = new Set();
        }

        function pauseAllAudios() {
            for (const entry of audioEntries.values()) {
                entry.el.pause();
            }
            activeAudioKeys = new Set();
        }

        function cleanupAllMedia() {
            pauseAllVideos();
            pauseAllAudios();
            for (const entry of videoEntries.values()) {
                entry.cleanup?.();
            }
            for (const entry of audioEntries.values()) {
                entry.cleanup?.();
            }
            videoEntries.clear();
            audioEntries.clear();
        }

        function drawGuideBackground(target) {
            if (!target?.guide?.posterUrl) return false;
            const guideImage = loadDormantPreviewImage(previewImageCache, target.guide.posterUrl, () => scheduleRender());
            return !!guideImage && drawDormantCanvasMedia(canvas, guideImage, dormantFitOptions(target.guide));
        }

        function updateTransport() {
            const frame = renderFrameIndex();
            scrubber.min = String(firstRenderableFrame);
            scrubber.max = String(lastRenderableFrame);
            scrubber.value = String(frame);
            frameLabel.textContent = hasFrameRange ? `f${frame} / ${lastRenderableFrame}` : "f0 / 0";
            playBtn.textContent = isPlaying ? "Pause" : "Play";
            playBtn.disabled = playableFrameCount <= 0;
            audioBtn.textContent = hasSceneAudio ? (audioEnabled ? "Audio On" : "Muted") : "No audio";
            audioBtn.disabled = !hasSceneAudio;
            const targetKind = currentTarget?.kind || data.kind;
            if (targetKind === "video") {
                modeLabel.textContent = isPlaying ? "Playback" : "Video frame";
            } else if (targetKind === "composite") {
                modeLabel.textContent = isPlaying ? "Composite playback" : "Composite preview";
            } else if (targetKind === "image") {
                modeLabel.textContent = "Guide preview";
            } else if (targetKind === "missing") {
                modeLabel.textContent = "Missing media";
            } else {
                modeLabel.textContent = "No preview";
            }
            const targetSubtitle = currentTarget?.subtitle ? ` - ${currentTarget.subtitle}` : ` - Frame ${renderFrameIndex()}`;
            subtitle.textContent = `${data.subtitle || "Scene"}${targetSubtitle}`;
        }

        function resizeCanvas() {
            // Canvas is sized to the SCENE's aspect ratio (data.frameWidth/Height),
            // fitted inside the stage's content box (surface layout size - 16 for stage padding).
            // Surface's panelMuted background shows in the unused band, the asset
            // within the canvas is letterboxed at its native aspect by drawDormantCanvasMedia.
            const availableWidth = Math.max(1, Math.floor((surface.clientWidth || surface.offsetWidth || 0) - 16));
            const availableHeight = Math.max(1, Math.floor((surface.clientHeight || surface.offsetHeight || 0) - 16));
            const aspect = (Number(data.frameWidth) > 0 && Number(data.frameHeight) > 0)
                ? data.frameWidth / data.frameHeight
                : 1;
            let cssWidth = availableWidth;
            let cssHeight = Math.max(1, Math.floor(cssWidth / aspect));
            if (cssHeight > availableHeight) {
                cssHeight = availableHeight;
                cssWidth = Math.max(1, Math.floor(cssHeight * aspect));
            }
            if (canvas.width !== cssWidth) canvas.width = cssWidth;
            if (canvas.height !== cssHeight) canvas.height = cssHeight;
            canvas.style.width = `${cssWidth}px`;
            canvas.style.height = `${cssHeight}px`;
        }

        function scheduleRender({ forceSeek = false } = {}) {
            if (destroyed) return;
            pendingRenderForceSeek = pendingRenderForceSeek || !!forceSeek;
            if (renderRaf) return;
            renderRaf = requestAnimationFrame(() => {
                renderRaf = 0;
                const shouldForceSeek = pendingRenderForceSeek;
                pendingRenderForceSeek = false;
                renderPreviewFrame({ forceSeek: shouldForceSeek });
            });
        }

        function renderStaticTarget(target) {
            clearDormantCanvas(canvas);
            if (target.kind === "missing") {
                drawDormantCanvasMessage(canvas, target.label || "Missing media", target.subtitle || "");
                return;
            }
            if (target.kind === "empty") {
                drawDormantCanvasMessage(canvas, target.label || "No preview", target.subtitle || "");
                return;
            }
            if (target.kind === "blocked") {
                drawDormantCanvasMessage(canvas, target.label || "Proxy queued", target.subtitle || "");
                return;
            }
            if (target.kind === "image") {
                const image = loadDormantPreviewImage(previewImageCache, target.posterUrl, () => scheduleRender());
                if (image && drawDormantCanvasMedia(canvas, image, dormantFitOptions(target))) {
                    return;
                }
                drawDormantCanvasMessage(canvas, "Loading guide...", target.subtitle || "");
                return;
            }
            drawDormantCanvasMessage(canvas, target.label || "Preview unavailable", target.subtitle || "");
        }

        function syncVideoPlayback(target, frame, { forceSeek = false } = {}) {
            const layers = getTargetLayers(target);
            const nextKeys = new Set(layers.map(layer => layer.key || clipPlaybackKey(layer.clip)));

            for (const [key, entry] of videoEntries) {
                if (activeVideoKeys.has(key) && !nextKeys.has(key)) {
                    entry.el.pause();
                }
            }

            for (const layer of layers) {
                const entry = ensureVideoEntry(layer);
                if (!entry) continue;
                entry.layer = layer;
                syncDormantVideoPlayback(entry, layer, frame, {
                    forceSeek: forceSeek || !activeVideoKeys.has(entry.key),
                });
            }

            activeVideoKeys = nextKeys;
        }

        function syncAudioPlayback(frame) {
            if (!audioEnabled) {
                pauseAllAudios();
                return;
            }

            const tracks = getAudioTracksAtFrame(frame);
            const nextKeys = new Set(tracks.map(audioPlaybackKey));

            for (const [key, entry] of audioEntries) {
                if (activeAudioKeys.has(key) && !nextKeys.has(key)) {
                    entry.el.pause();
                }
            }

            for (const track of tracks) {
                const entry = ensureAudioEntry(track);
                if (!entry) continue;
                entry.track = track;
                entry.pendingTime = sourceTimeForAudio(track, frame);
                const audio = entry.el;
                audio.volume = clamp(Number(track.volume ?? 1), 0, 1);
                if (audio.readyState >= 2) {
                    const desiredTime = clampMediaTime(audio, entry.pendingTime);
                    if (!activeAudioKeys.has(entry.key) || audio.paused || Math.abs((audio.currentTime || 0) - desiredTime) > 0.25) {
                        try {
                            audio.currentTime = desiredTime;
                        } catch (error) {}
                        audio.play().catch(() => {});
                    }
                }
            }

            activeAudioKeys = nextKeys;
        }

        function renderVideoTarget(target, { forceSeek = false } = {}) {
            const frame = renderFrameIndex();
            const layers = getTargetLayers(target);

            if (!layers.length) {
                clearDormantCanvas(canvas);
                const drewGuide = drawGuideBackground(target);
                if (!drewGuide) {
                    drawDormantCanvasMessage(canvas, target.label || "No preview", target.subtitle || "");
                }
                lastCommittedVideoSignature = "";
                lastPlaybackBlockKey = "";
                lastPlaybackFallbackKey = "";
                lastPlaybackTimeoutKey = "";
                return;
            }

            if (!isPlaying) {
                clearDormantCanvas(canvas);
                let drewAny = drawGuideBackground(target);
                for (const layer of layers) {
                    const entry = ensureVideoEntry(layer);
                    if (!entry) continue;
                    entry.el.pause();
                    if (!isDormantVideoDrawable(entry, layer, frame, { playing: false })) {
                        prepareDormantVideo(entry, layer, frame, "scrub", { force: forceSeek });
                    }
                    if (isDormantVideoDrawable(entry, layer, frame, { playing: false })) {
                        drewAny = drawDormantCanvasMedia(canvas, entry.el, { opacity: layer.opacity ?? 1, ...dormantFitOptions(layer.clip) }) || drewAny;
                        entry.lastCommittedFrame = frame;
                        entry.lastDrawnMediaTime = entry.el.currentTime || 0;
                    }
                }
                if (!drewAny) {
                    const blockedLayer = layers.find((layer) => layer.blocked);
                    if (blockedLayer && !layers.some((layer) => !layer.blocked)) {
                        drawDormantCanvasMessage(canvas, blockedState(projectIdFromDir(projectDir), blockedLayer.asset).title,
                            blockedLayer.asset?.name || target.subtitle || "");
                    } else {
                        drawDormantCanvasMessage(canvas, "Seeking frame...", target.subtitle || "");
                    }
                }
                lastCommittedVideoSignature = drewAny ? targetSignature(target) : "";
                lastPlaybackBlockKey = "";
                lastPlaybackFallbackKey = "";
                lastPlaybackTimeoutKey = "";
                return;
            }

            const drawableLayers = [];
            for (const layer of layers) {
                const entry = ensureVideoEntry(layer);
                if (!entry) continue;
                syncDormantVideoPlayback(entry, layer, frame, { forceSeek: false });
                if (isDormantVideoDrawable(entry, layer, frame, { playing: true })) {
                    drawableLayers.push({ entry, layer });
                }
            }

            if (drawableLayers.length > 0) {
                clearDormantCanvas(canvas);
                let drewAny = drawGuideBackground(target);
                for (const { entry, layer } of drawableLayers) {
                    drewAny = drawDormantCanvasMedia(canvas, entry.el, { opacity: layer.opacity ?? 1, ...dormantFitOptions(layer.clip) }) || drewAny;
                    entry.lastCommittedFrame = frame;
                    entry.lastDrawnMediaTime = entry.el.currentTime || 0;
                }
                lastCommittedVideoSignature = drewAny ? targetSignature(target) : "";
                playbackBlockedSinceMs = 0;
                lastPlaybackBlockKey = "";
                lastPlaybackFallbackKey = "";
                lastPlaybackTimeoutKey = "";
                return;
            }

            const blockKey = `${targetSignature(target)}:${layers.map(layer => layer.key || clipPlaybackKey(layer.clip)).join(",")}`;
            const now = dormantNowMs();
            if (lastPlaybackBlockKey !== blockKey) {
                playbackBlockedSinceMs = now;
                lastPlaybackBlockKey = blockKey;
                dormantBoundaryDebugEvent("video-blocked", {
                    frame,
                    targetKind: target?.kind || "",
                    layerCount: layers.length,
                });
            }
            const blockAgeMs = now - playbackBlockedSinceMs;
            if (lastCommittedVideoSignature && blockAgeMs < DORMANT_PLAYBACK_BLOCK_HOLD_MS) {
                return;
            }
            if (blockAgeMs >= DORMANT_PLAYBACK_BLOCK_HOLD_MS && lastPlaybackTimeoutKey !== blockKey) {
                lastPlaybackTimeoutKey = blockKey;
                dormantBoundaryDebugEvent("video-blocked-timeout", {
                    frame,
                    targetKind: target?.kind || "",
                    layerCount: layers.length,
                    blockedMs: Math.round(blockAgeMs),
                });
            }
            const fallbackKey = `${blockKey}:${canvas.width}x${canvas.height}`;
            if (lastPlaybackFallbackKey === fallbackKey) {
                return;
            }
            lastPlaybackFallbackKey = fallbackKey;
            clearDormantCanvas(canvas);
            const drewGuide = drawGuideBackground(target);
            if (!drewGuide) {
                drawDormantCanvasMessage(canvas, "Loading video...", target.subtitle || "");
            }
        }

        function renderPreviewFrame({ forceSeek = false } = {}) {
            if (destroyed) return;
            resizeCanvas();
            if (canvas.width < 4 || canvas.height < 4) {
                updateTransport();
                return;
            }
            const frame = renderFrameIndex();
            currentTarget = getTargetForFrame(frame);
            const nextTargetSignature = targetSignature(currentTarget);
            const targetChanged = nextTargetSignature !== lastTargetSignature;
            if (targetChanged) {
                dormantBoundaryDebugEvent("target-transition", {
                    frame,
                    from: lastTargetSignature,
                    to: nextTargetSignature,
                    kind: currentTarget?.kind || "none",
                });
                lastPlaybackBlockKey = "";
                lastPlaybackFallbackKey = "";
                lastPlaybackTimeoutKey = "";
                lastTargetSignature = nextTargetSignature;
            }
            const shouldForceSeek = forceSeek || targetChanged;

            if (isPlaying) {
                if (currentTarget?.kind === "video" || currentTarget?.kind === "composite") {
                    syncVideoPlayback(currentTarget, frame, { forceSeek: shouldForceSeek });
                } else {
                    pauseAllVideos();
                    lastCommittedVideoSignature = "";
                    lastPlaybackBlockKey = "";
                    lastPlaybackFallbackKey = "";
                    lastPlaybackTimeoutKey = "";
                }
                syncAudioPlayback(frame);
            } else {
                pauseAllVideos();
                pauseAllAudios();
            }

            if (currentTarget?.kind === "video" || currentTarget?.kind === "composite") {
                renderVideoTarget(currentTarget, { forceSeek: shouldForceSeek });
            } else {
                lastCommittedVideoSignature = "";
                lastPlaybackBlockKey = "";
                lastPlaybackFallbackKey = "";
                lastPlaybackTimeoutKey = "";
                renderStaticTarget(currentTarget || { kind: "empty", label: "No preview", subtitle: "" });
            }
            updateTransport();
        }

        const resizeObserver = new ResizeObserver(() => scheduleRender());
        resizeObserver.observe(surface);

        function stopPlayback({ preservePlayhead = true, shouldRender = true } = {}) {
            if (!preservePlayhead) {
                currentFrame = firstRenderableFrame;
            }
            if (!isPlaying && !shouldRender) return;
            isPlaying = false;
            if (playbackRaf) {
                cancelAnimationFrame(playbackRaf);
                playbackRaf = 0;
            }
            pauseAllVideos();
            pauseAllAudios();
            if (shouldRender) {
                scheduleRender({ forceSeek: true });
            }
            updateTransport();
        }

        function startPlayback() {
            if (destroyed || playableFrameCount <= 0) return;
            if (currentFrame < firstRenderableFrame || currentFrame > lastRenderableFrame) {
                currentFrame = firstRenderableFrame;
            }
            isPlaying = true;
            playbackStartTs = performance.now();
            playbackStartFrame = renderFrameIndex();
            currentFrame = playbackStartFrame;
            const tick = (timestamp) => {
                if (!isPlaying || destroyed) return;
                const elapsedFrames = Math.floor(((timestamp - playbackStartTs) / 1000) * effectiveFps);
                const nextFrame = playbackStartFrame + elapsedFrames;
                currentFrame = clamp(nextFrame, firstRenderableFrame, lastRenderableFrame);
                renderPreviewFrame();
                if (nextFrame >= rangeEndFrame) {
                    currentFrame = lastRenderableFrame;
                    stopPlayback({ preservePlayhead: true, shouldRender: true });
                    return;
                }
                playbackRaf = requestAnimationFrame(tick);
            };
            scheduleRender({ forceSeek: true });
            updateTransport();
            playbackRaf = requestAnimationFrame(tick);
        }

        playBtn.addEventListener("click", (event) => {
            consumeDormantPointer(event, { preventDefault: true });
            if (isPlaying) {
                stopPlayback({ preservePlayhead: true, shouldRender: true });
                return;
            }
            startPlayback();
        });

        audioBtn.addEventListener("click", (event) => {
            consumeDormantPointer(event, { preventDefault: true });
            if (!hasSceneAudio) return;
            audioEnabled = !audioEnabled;
            if (!audioEnabled) {
                pauseAllAudios();
            } else if (isPlaying) {
                syncAudioPlayback(renderFrameIndex());
            }
            updateTransport();
        });

        scrubber.addEventListener("input", (event) => {
            consumeDormantPointer(event);
            if (isPlaying) {
                stopPlayback({ preservePlayhead: true, shouldRender: false });
            }
            currentFrame = hasFrameRange
                ? clamp(parseInt(scrubber.value, 10) || firstRenderableFrame, firstRenderableFrame, lastRenderableFrame)
                : 0;
            scheduleRender({ forceSeek: true });
            updateTransport();
        });

        updateTransport();
        scheduleRender({ forceSeek: true });
        // A proxy landed or a decision changed: a paused preview repaints with it.
        // Only a change to a video of this scene can change the preview.
        const sceneAssetIds = new Set((data.scene?.clips || [])
            .map((clip) => assetsByPath.get(clip.source_path)?.asset_id).filter(Boolean));
        const unsubscribeProxyStore = proxyStore.subscribe((changes) => {
            if (destroyed || isPlaying) return;
            const changed = changedAssetIds(changes, projectIdFromDir(projectDir));
            if ([...changed].some((assetId) => sceneAssetIds.has(assetId))) scheduleRender({ forceSeek: true });
        });

        return () => {
            destroyed = true;
            unsubscribeProxyStore();
            stopPlayback({ preservePlayhead: true, shouldRender: false });
            if (renderRaf) {
                cancelAnimationFrame(renderRaf);
                renderRaf = 0;
            }
            resizeObserver.disconnect();
            stage.removeEventListener("pointerdown", consumePointerOnly);
            stage.removeEventListener("mousedown", consumePointerOnly);
            playBtn.removeEventListener("pointerdown", consumePointerOnly);
            playBtn.removeEventListener("mousedown", consumePointerOnly);
            audioBtn.removeEventListener("pointerdown", consumePointerOnly);
            audioBtn.removeEventListener("mousedown", consumePointerOnly);
            scrubber.removeEventListener("pointerdown", consumePointerOnly);
            scrubber.removeEventListener("mousedown", consumePointerOnly);
            cleanupAllMedia();
            container.style.overflowX = previousOverflowX;
            container.style.overflowY = previousOverflowY;
        };
    }

    _mountQueueModule(container, data) {
        const settings = getEditorSettings();
        const timecodeMode = settings?.timelineBehavior?.timecodeMode === "timecode" ? "timecode" : "frames";
        const projectKey = projectIdFromDir(this.state.projectDir);
        const collapsedBatchIds = readQueueBatchCollapseState(projectKey, settings);
        const fallbackFps = Math.max(
            1,
            Number(this.state?.dormantSummary?.active_scene?.effective_fps)
                || Number(this.state?.dormantSummary?.fps)
                || 24
        );
        const handle = mountSharedRenderQueue(container, {
            jobs: Array.isArray(data) ? data : [],
            queueActive: this.state.renderQueueActive !== false,
            surface: "dormant",
            projectKey,
            timecodeMode,
            fallbackFps,
            collapsedBatchIds,
            emptyText: "Render queue is empty.",
            showDeleteJob: false,
            showClearCompleted: true,
            consumePointer: consumeDormantPointer,
            onSetQueueActive: (nextActive) => {
                this._setWidgetValue("render_queue_active", nextActive);
                this.state.renderQueueActive = nextActive;
                this._seedWidgetState({ render_queue_active: nextActive }, { seed: false });
                this._schedulePreviewStateRefresh(["queue", "preview"]);
                this.fullscreenSession?.editor?._setRenderQueueActive?.(nextActive, { syncWidget: false });
            },
            onClearCompleted: async () => {
                // A `queue/mutations` operation, as fullscreen sends it (write pipeline
                // Phase 5 removed `DELETE /queue`). Sent without an owner, so it
                // converges once, as the raw `DELETE` did: the summary read below may
                // have started before the clear committed (it joins an active read and
                // carries no version), so applying it proves nothing about this write.
                const projectId = projectIdFromDir(this.state.projectDir);
                try {
                    await postProjectJsonWithReconcile(
                        api.apiURL(`/sonder-editor/project/${projectId}/queue/mutations`), {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ operations: [{ type: "clear_completed" }] }),
                        }, { projectId, retryOnConflict: true, maxAttempts: 2, owner: null });
                } catch (error) {
                    throw new Error(`Clear completed renders failed: ${error?.status || error?.message || "no answer"}`);
                }
                await this.refreshSummary();
                this._invalidateModules(["queue", "preview"]);
                this._reloadExpandedModuleIfNeeded(["queue", "preview"]);
                this.fullscreenSession?.refresh(["queue"]);
            },
            onBatchCollapsedChange: (nextCollapsedIds) => {
                persistQueueBatchCollapseState(projectKey, nextCollapsedIds, updateEditorSettings);
            },
        });

        return () => handle.destroy();
    }
}
