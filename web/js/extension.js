const { app } = window.comfyAPI.app;
const { api } = window.comfyAPI.api;

import { graphsOf, nodesOf } from "./control_bindings.js";
import { EditorNodeController } from "./editor_node_controller.js";
import {
    CUSTOM_AUDIO_CODEC_OPTIONS,
    CUSTOM_CONTAINER_OPTIONS,
    CUSTOM_ENCODER_PRESET_OPTIONS,
    CUSTOM_OUTPUT_KIND_OPTIONS,
    CUSTOM_OUTPUT_KIND_PNG_SEQUENCE,
    CUSTOM_OUTPUT_KIND_VIDEO,
    CUSTOM_PIX_FMT_OPTIONS,
    CUSTOM_VIDEO_CODEC_OPTIONS,
    DEFAULT_EDITOR_SETTINGS,
    DEFAULT_SAVE_PRESET,
    SAVE_PRESET_OPTIONS,
    getTemplateById,
    getEditorSettings,
    audioGridSignature,
    notificationCoreConfig,
    subscribeEditorSettings,
} from "./editor_settings.js";
import { createSonderProject, snapFpsToTemplate } from "./project_create.js";
import { FONT, THEME, chromeInputCss, injectSonderFontFaces } from "./editor_theme.js";
import { mountToastStack } from "./editor_toast_stack.js";
import { mountRunCard } from "./run_card.js";
import { notify, notifyProgress, notifyInfo, notifyWarning, configureNotifications } from "./editor_notifications.js";
import { createRunFeedbackDriver } from "./run_feedback_notice.js";
import { runLog } from "./run_log.js";
import { installRunSystemNotice } from "./run_system_notice.js";
import { mountNodeVideoPreview, unmountNodeVideoPreview } from "./node_video_preview.js";
import { installRunRegistration, refuseBranchIntent } from "./run_registration.js";
import { installControlsRunWait, noteGraphConfigured } from "./controls_run_wait.js";
import { installWorkflowTabIdStoreHooks, setWorkflowStoreSource, workflowTabIds } from "./workflow_tab_id.js";
import { getRunCutoff, installOutcomeTeller, installRunCutoff, pageChannelUrl } from "./run_cutoff.js";
import { applyRenderCacheSettingToNode, applyRenderCacheSettingToNodes } from "./render_cache_activation.js";
import {
    logProjectResolutionDiagnostic,
    resolveProjectSource,
} from "./project_source_resolver.js";
import {
    commitWidgetVisibility,
    setWidgetHidden,
} from "./widget_visibility.js";
import {
    assignUploadedAsset,
    resolveAssetLoader,
} from "./gallery_canvas_drop.js";
import {
    chainAfterGraphConfigured,
    chainWidgetCallback,
    createGraphAwareReconciler,
} from "./editor_graph_lifecycle.js";
import { createEditorNodeSurface } from "./editor_node_surface.js";
import { observeWidgetValue } from "./widget_value_observer.js";
import { bridgePickersMissTheirFolder, createBridgeFolderReads } from "./bridge_folder_reads.js";
import { getProjectVersion } from "./api_client.js";

injectSonderFontFaces();

// ── Encode progress → notification foreground pill ───────────────────────────
// ComfyUI fires a native "progress" event for the executing node (every node
// emits it), so we filter to SonderSaveVideo nodes only and map their progress
// into a Core foreground notification keyed by node id. The tab page never
// receives these (its api shim's addEventListener is a no-op) — canvas only.
const _sonderEncodeNotifs = new Map(); // nodeId(string) -> notification handle
const LEGACY_SAVE_VIDEO_WIDGET_DEFAULT = "Compatible MP4";

function _sonderSaveNodeInfo(nodeId) {
    try {
        const node = app.graph?.getNodeById?.(Number(nodeId)) || app.graph?._nodes_by_id?.[nodeId];
        if (node && (node.type === "SonderSaveVideo" || node.comfyClass === "SonderSaveVideo")) {
            return { title: node.title || "Save Video" };
        }
    } catch (_) {}
    return null;
}

function _sonderHandleProgressEvent(detail) {
    const nodeId = detail?.node;
    if (nodeId == null) return;
    // A run this page registered, or has a record for, gets its encode stage in
    // its run notification. Expiry: retire this pill once every Save Video prompt
    // is a bound run (canvas runs without a Sonder Editor are not today).
    const promptId = String(detail?.prompt_id || "");
    const info = _sonderSaveNodeInfo(nodeId);
    if (!info) return; // not a Sonder save node
    const key = String(nodeId);
    if (promptId && (registeredRunPrompts.has(promptId) || canvasRunFeedbackDriver?.knows(promptId))) {
        // Its run notification took over (registration can land mid-encode):
        // one foreground item, so a pill already showing gives way.
        _sonderEncodeNotifs.get(key)?.dismiss();
        _sonderEncodeNotifs.delete(key);
        return;
    }
    const max = Number(detail?.max) || 0;
    const value = Number(detail?.value) || 0;
    const progress = max > 0 ? { current: value, total: max, unit: "f" } : null;
    let handle = _sonderEncodeNotifs.get(key);
    if (!handle) {
        handle = notifyProgress({ verb: "Encoding", message: info.title, progress, foreground: true, source: `encode:${key}` });
        _sonderEncodeNotifs.set(key, handle);
    } else {
        handle.update({ progress });
    }
    if (max > 0 && value >= max) {
        handle.resolve({ message: "Encode complete" });
        _sonderEncodeNotifs.delete(key);
    }
}

// Execution moved on (or finished): resolve any encode notif whose node is no
// longer executing — it finished without the WS hitting max.
function _sonderResolveEncodeExcept(activeNodeId) {
    const activeKey = activeNodeId == null ? null : String(activeNodeId);
    for (const [key, handle] of [..._sonderEncodeNotifs]) {
        if (key === activeKey) continue;
        handle.resolve({ message: "Encode complete" });
        _sonderEncodeNotifs.delete(key);
    }
}

function _sonderClearEncodeNotifs({ error = false, message = "" } = {}) {
    for (const [key, handle] of [..._sonderEncodeNotifs]) {
        if (error) handle.resolve({ tier: "error", message: message || "Encode failed." });
        else handle.dismiss();
        _sonderEncodeNotifs.delete(key);
    }
}

function style(el, cssText) {
    el.style.cssText = cssText;
    return el;
}

// ── Widget hide/show helpers ───────────────────────────────────────────
// ── Utility: get project directory from project dropdown value ─────────
async function getProjectDir(projectValue) {
    if (!projectValue || projectValue === "+ Create New") return "";
    try {
        const resp = await fetch(api.apiURL("/sonder-editor/projects"));
        if (!resp.ok) return "";

        const data = await resp.json();
        const match = (data.projects || []).find((project) => {
            const dirName = project.path.split(/[/\\]/).pop();
            return dirName === projectValue || project.name === projectValue;
        });
        return match ? match.path : "";
    } catch (e) {
        console.warn("[Sonder] Failed to get project dir:", e);
    }
    return "";
}

async function listProjects() {
    const resp = await fetch(api.apiURL("/sonder-editor/projects"));
    if (!resp.ok) {
        throw new Error(`Failed to list projects: ${resp.status}`);
    }
    const data = await resp.json();
    return data.projects || [];
}

function applyProjectWidgetChoices(projectWidget, projects) {
    const values = ["+ Create New", ...projects.map((project) => project.path.split(/[/\\]/).pop())];
    projectWidget.options = projectWidget.options || {};
    projectWidget.options.values = values;
}

async function syncProjectWidgetChoices(projectWidget) {
    if (!projectWidget) return [];
    const projects = await listProjects();
    applyProjectWidgetChoices(projectWidget, projects);
    return projects;
}

function normalizeFolderValue(value) {
    return String(value || "").trim().replace(/\\/g, "/").replace(/^\/+/, "").replace(/\/+$/, "");
}

function uniqueFolderValues(values) {
    const seen = new Set();
    const result = [];
    for (const value of values || []) {
        const normalized = normalizeFolderValue(value);
        if (seen.has(normalized)) continue;
        seen.add(normalized);
        result.push(normalized);
    }
    return result;
}

function projectIdFromProjectValue(projectValue) {
    const value = String(projectValue || "").trim();
    if (!value || value === "+ Create New") return "";
    return value.split(/[/\\]/).pop();
}

async function fetchProjectAssetFolders(projectId) {
    // Folders only: no asset payloads are built for a suggestion list.
    const resp = await fetch(api.apiURL(`/sonder-editor/project/${encodeURIComponent(projectId)}/assets/folders`));
    if (!resp.ok) {
        throw new Error(`Failed to list asset folders: ${resp.status}`);
    }
    const data = await resp.json();
    return { folders: uniqueFolderValues(data?.folders || []).filter(Boolean), version: data?.modified_at };
}

// Every Save Bridge picker on the page shares one read per project.
const listProjectAssetFolders = createBridgeFolderReads({
    fetchFolders: fetchProjectAssetFolders,
    getVersion: getProjectVersion,
});
// The Save Bridge nodes with an installed folder picker, until they are removed.
const bridgeFolderPickers = new Set();

function notifySourceWorkflow(message, tier = "warning") {
    console.info(`[Sonder] ${message}`);
    const opts = { source: "source-workflow" };
    if (tier === "info") notifyInfo(message, opts);
    else notifyWarning(message, opts);
}

async function openWorkflowJson(workflow, name = "Sonder Source Workflow") {
    if (!workflow || typeof workflow !== "object") {
        notifySourceWorkflow("Source workflow unavailable");
        return false;
    }
    const openWorkflow = app?.workflowManager?.openWorkflow;
    if (typeof openWorkflow === "function") {
        try {
            await openWorkflow.call(app.workflowManager, workflow, { name });
            return true;
        } catch (error) {
            console.warn("[Sonder] workflowManager.openWorkflow failed, falling back to loadGraphData:", error);
        }
    }
    if (typeof app?.loadGraphData !== "function") {
        notifySourceWorkflow("Source workflow unavailable");
        return false;
    }
    notifySourceWorkflow("Opening workflow will replace current canvas", "info");
    await app.loadGraphData(workflow);
    return true;
}

async function openSourceWorkflowForAsset(projectDir, asset) {
    const projectId = projectIdFromProjectValue(projectDir);
    const assetId = asset?.asset_id || asset?.id || "";
    if (!projectId || !assetId) {
        notifySourceWorkflow("Source workflow unavailable");
        return false;
    }
    try {
        const url = `/sonder-editor/project/${encodeURIComponent(projectId)}/assets/${encodeURIComponent(assetId)}/workflow`;
        const resp = await fetch(api.apiURL(url));
        if (!resp.ok) {
            let reason = "unavailable";
            try {
                const payload = await resp.json();
                reason = payload?.reason || payload?.error || reason;
            } catch (_) { /* ignore */ }
            notifySourceWorkflow(`Source workflow ${reason}`);
            return false;
        }
        const payload = await resp.json();
        return await openWorkflowJson(payload?.workflow, asset?.name || "Sonder Source Workflow");
    } catch (error) {
        console.warn("[Sonder] Open Source Workflow failed:", error);
        notifySourceWorkflow("Source workflow unavailable");
        return false;
    }
}

if (typeof window !== "undefined") {
    window.__SONDER_OPEN_SOURCE_WORKFLOW__ = openSourceWorkflowForAsset;
}

async function createProjectFromNode(node, projectWidget, { isCurrent = () => true } = {}) {
    const projectNameWidget = node.widgets.find((widget) => widget.name === "project_name");
    const fpsWidget = node.widgets.find((widget) => widget.name === "fps");
    const widthWidget = node.widgets.find((widget) => widget.name === "width");
    const heightWidget = node.widgets.find((widget) => widget.name === "height");
    const defaults = DEFAULT_EDITOR_SETTINGS.projectDefaults;

    // Shared with the Sonder App Launcher (project_create.js).
    let created;
    try {
        created = await createSonderProject({
            name: projectNameWidget?.value,
            fps: Number(fpsWidget?.value || defaults.fps),
            width: Number(widthWidget?.value || defaults.width),
            height: Number(heightWidget?.value || defaults.height),
            settings: getEditorSettings(),
            apiURL: (path) => api.apiURL(path),
            fetchImpl: (...args) => fetch(...args),
        });
    } catch (error) {
        // The project may exist even though a later step failed: list it.
        if (Array.isArray(error?.projects)) applyProjectWidgetChoices(projectWidget, error.projects);
        throw error;
    }
    const { folder: nextValue, projects } = created;
    applyProjectWidgetChoices(projectWidget, projects);

    if (!isCurrent()) return false;

    projectWidget.value = nextValue;
    projectWidget.callback?.(nextValue);
    app.graph.setDirtyCanvas?.(true, true);
    return true;
}

function applyProjectCreationDefaults(node) {
    if (!node?.widgets) return;
    const settings = getEditorSettings();
    const fpsWidget = node.widgets.find((widget) => widget.name === "fps");
    const widthWidget = node.widgets.find((widget) => widget.name === "width");
    const heightWidget = node.widgets.find((widget) => widget.name === "height");
    const template = getTemplateById(settings.projectDefaults.defaultTemplateId || "free", settings);
    if (fpsWidget) fpsWidget.value = snapFpsToTemplate(settings.projectDefaults.fps, template);
    if (widthWidget) widthWidget.value = settings.projectDefaults.width;
    if (heightWidget) heightWidget.value = settings.projectDefaults.height;
}

function applySaveVideoDefaults(node) {
    if (!node?.widgets) return;
    const presetWidget = node.widgets.find((widget) => widget.name === "save_preset");
    if (!presetWidget) return;
    const defaultPreset = getEditorSettings()?.render?.defaultSavePreset || DEFAULT_SAVE_PRESET;
    const validPresets = new Set(SAVE_PRESET_OPTIONS.map((option) => option.value));
    if (!validPresets.has(defaultPreset)) return;
    if (
        presetWidget.value
        && validPresets.has(presetWidget.value)
        && presetWidget.value !== DEFAULT_SAVE_PRESET
        && presetWidget.value !== LEGACY_SAVE_VIDEO_WIDGET_DEFAULT
    ) return;
    presetWidget.value = defaultPreset;
    presetWidget.callback?.(defaultPreset);
}

const CUSTOM_SAVE_PRESET = "Custom";
const SAVE_VIDEO_CUSTOM_WIDGET_NAMES = [
    "custom_output_kind",
    "custom_container",
    "custom_video_codec",
    "custom_pix_fmt",
    "custom_crf",
    "custom_encoder_preset",
    "custom_audio_codec",
    "custom_audio_bitrate_kbps",
    "custom_png_compression",
];
const CUSTOM_COMBO_OPTIONS = {
    custom_container: CUSTOM_CONTAINER_OPTIONS,
    custom_video_codec: CUSTOM_VIDEO_CODEC_OPTIONS,
    custom_pix_fmt: CUSTOM_PIX_FMT_OPTIONS,
    custom_encoder_preset: CUSTOM_ENCODER_PRESET_OPTIONS,
    custom_audio_codec: CUSTOM_AUDIO_CODEC_OPTIONS,
};

function findWidget(node, name) {
    return node?.widgets?.find((widget) => widget.name === name);
}

function widgetValue(node, name, fallback = "") {
    const widget = findWidget(node, name);
    return widget?.value ?? fallback;
}

function coerceWidgetValue(widget, allowed, fallback) {
    if (!widget || !Array.isArray(allowed) || !allowed.length) return false;
    const nextFallback = allowed.includes(fallback) ? fallback : allowed[0];
    if (allowed.includes(widget.value)) return false;
    widget.value = nextFallback;
    return true;
}

function setComboValues(widget, values) {
    if (!widget || !Array.isArray(values) || !values.length) return false;
    widget.options = widget.options || {};
    const previousValues = Array.isArray(widget.options.values) ? widget.options.values : [];
    const changed = previousValues.length !== values.length || previousValues.some((value, index) => value !== values[index]);
    widget.options.values = values.slice();
    return coerceWidgetValue(widget, values, values[0]) || changed;
}

function setWidgetVisible(widget, visible) {
    return setWidgetHidden(widget, !visible);
}

function savePresetOption(value) {
    return SAVE_PRESET_OPTIONS.find((option) => option.value === value) || SAVE_PRESET_OPTIONS[0];
}

function customPresetDescription(node) {
    const outputKind = widgetValue(node, "custom_output_kind", CUSTOM_OUTPUT_KIND_VIDEO);
    if (outputKind === CUSTOM_OUTPUT_KIND_PNG_SEQUENCE) {
        const compression = widgetValue(node, "custom_png_compression", 0);
        return `PNG sequence, RGB PNG files, compression ${compression}. Video mode only.`;
    }

    const container = String(widgetValue(node, "custom_container", "mp4")).toUpperCase();
    const codec = widgetValue(node, "custom_video_codec", "libx264");
    const pixFmt = widgetValue(node, "custom_pix_fmt", "yuv420p");
    const audioCodec = widgetValue(node, "custom_audio_codec", "aac");
    const audioBitrate = widgetValue(node, "custom_audio_bitrate_kbps", 192);
    const crf = widgetValue(node, "custom_crf", 18);
    const encoderPreset = widgetValue(node, "custom_encoder_preset", "slow");
    const quality = codec === "libx264" || codec === "libx265"
        ? `, CRF ${crf}, ${encoderPreset} preset`
        : "";
    const audio = audioCodec === "aac" ? `AAC ${audioBitrate} kbps` : audioCodec;
    return `${container}, ${codec}, ${pixFmt}${quality}, ${audio} audio.`;
}

// Every text-affecting property of the preset help box, shared verbatim by the
// live element and the measuring probe below. They must wrap identically, so a
// change here has to stay in one place — the probe is what decides how much
// vertical space the node reserves, and the live element is what paints into it.
const SAVE_PRESET_HELP_TEXT_STYLE = `
    box-sizing: border-box;
    padding: 5px 8px;
    font-family: ${FONT.sans};
    font-size: 10px;
    line-height: 1.35;
    white-space: normal;
`;
const SAVE_PRESET_HELP_MIN_HEIGHT = 30;
// Headroom for roughly seven wrapped lines. A bound still exists so a pathological
// description cannot grow the node without limit; nothing shipped comes near it.
const SAVE_PRESET_HELP_MAX_HEIGHT = 96;
// Observed inset between the node width and the DOM widget's laid-out width.
// Only used before the element has been laid out, when `offsetWidth` reads 0.
const SAVE_PRESET_HELP_INSET = 20;
const SAVE_PRESET_HELP_FALLBACK_WIDTH = 288;

let savePresetHelpProbe = null;

function measureSavePresetHelpHeight(text, width) {
    if (typeof document === "undefined") return SAVE_PRESET_HELP_MIN_HEIGHT;
    if (!savePresetHelpProbe) {
        savePresetHelpProbe = document.createElement("div");
        savePresetHelpProbe.setAttribute("aria-hidden", "true");
        savePresetHelpProbe.style.cssText =
            `position:absolute; left:-9999px; top:0; visibility:hidden; ${SAVE_PRESET_HELP_TEXT_STYLE}`;
        document.body.appendChild(savePresetHelpProbe);
    }
    savePresetHelpProbe.style.width = `${Math.max(1, Math.round(Number(width) || 0))}px`;
    savePresetHelpProbe.textContent = String(text || "");
    return savePresetHelpProbe.scrollHeight;
}

// Reserve what the current description actually needs instead of a constant.
// A fixed reservation silently let the longest preset paint over the widgets
// below it, and left the next long description free to do the same.
// `offsetWidth` is layout pixels and is unaffected by the canvas zoom transform;
// the passed width wins when present so a node resize converges immediately
// rather than lagging a layout behind.
function savePresetHelpHeight(widget, nodeWidth) {
    const element = widget?.element;
    const outer = Number(nodeWidth);
    const width = Number.isFinite(outer) && outer > 0
        ? outer - SAVE_PRESET_HELP_INSET
        : (Number(element?.offsetWidth) || SAVE_PRESET_HELP_FALLBACK_WIDTH);
    const measured = measureSavePresetHelpHeight(element?.textContent, width);
    return Math.min(SAVE_PRESET_HELP_MAX_HEIGHT, Math.max(SAVE_PRESET_HELP_MIN_HEIGHT, measured));
}

// Returns true when the text actually changed, so the caller can re-lay out the
// node. Switching preset changes this text without changing any widget value,
// so the old `if (changed)` resize never fired for the case that needed it most.
function updateSavePresetHelp(node, helpEl) {
    if (!helpEl) return false;
    const presetWidget = findWidget(node, "save_preset");
    const preset = savePresetOption(presetWidget?.value || DEFAULT_SAVE_PRESET);
    const description = preset.value === CUSTOM_SAVE_PRESET ? customPresetDescription(node) : preset.description;
    const next = description || "";
    if (helpEl.textContent === next) return false;
    helpEl.textContent = next;
    helpEl.title = next;
    return true;
}

function resizeSaveVideoNode(node) {
    try {
        const nextSize = node.computeSize?.();
        if (Array.isArray(nextSize) && nextSize.length >= 2) {
            const currentWidth = Number(node.size?.[0] || 0);
            node.setSize?.([Math.max(currentWidth, Number(nextSize[0] || 0)), Number(nextSize[1] || 0)]);
        }
    } catch (error) {
        console.warn("[Sonder] Failed to resize save-video node:", error);
    }
    app.graph.setDirtyCanvas?.(true, true);
}

function syncSaveVideoOutputKinds(node) {
    const values = widgetValue(node, "mode") === "Take"
        ? [CUSTOM_OUTPUT_KIND_VIDEO] : CUSTOM_OUTPUT_KIND_OPTIONS;
    return setComboValues(findWidget(node, "custom_output_kind"), values);
}

function installSaveVideoPresetUi(node) {
    if (!node?.widgets) return;
    applySaveVideoDefaults(node);

    if (node._sonderSavePresetUiInstalled) {
        node._sonderSyncSavePresetUi?.();
        return;
    }
    node._sonderSavePresetUiInstalled = true;

    const helpEl = document.createElement("div");
    helpEl.style.cssText = `
        width: 100%;
        min-height: ${SAVE_PRESET_HELP_MIN_HEIGHT}px;
        color: ${THEME.fg1};
        ${SAVE_PRESET_HELP_TEXT_STYLE}
    `;
    const helpWidget = node.addDOMWidget("sonder_save_preset_help", "SonderSavePresetHelp", helpEl, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => SAVE_PRESET_HELP_MIN_HEIGHT,
        getMaxHeight: () => SAVE_PRESET_HELP_MAX_HEIGHT,
        getHeight: () => savePresetHelpHeight(helpWidget, node.size?.[0]),
    });
    helpWidget.computeSize = (width) => [width, savePresetHelpHeight(helpWidget, width)];

    const presetIndex = node.widgets.findIndex((widget) => widget.name === "save_preset");
    const helpIndex = node.widgets.indexOf(helpWidget);
    if (presetIndex >= 0 && helpIndex >= 0 && helpIndex !== presetIndex + 1) {
        node.widgets.splice(helpIndex, 1);
        node.widgets.splice(presetIndex + 1, 0, helpWidget);
    }

    const sync = () => {
        let changed = false;
        let visibilityChanged = false;
        const presetWidget = findWidget(node, "save_preset");
        const modeWidget = findWidget(node, "mode");
        const outputKindWidget = findWidget(node, "custom_output_kind");
        const validPresets = SAVE_PRESET_OPTIONS.map((option) => option.value);

        changed = coerceWidgetValue(presetWidget, validPresets, DEFAULT_SAVE_PRESET) || changed;
        for (const [name, values] of Object.entries(CUSTOM_COMBO_OPTIONS)) {
            changed = setComboValues(findWidget(node, name), values) || changed;
        }

        const isCustom = presetWidget?.value === CUSTOM_SAVE_PRESET;
        const isTake = modeWidget?.value === "Take";
        changed = syncSaveVideoOutputKinds(node) || changed;

        const outputKind = outputKindWidget?.value || CUSTOM_OUTPUT_KIND_VIDEO;
        const codec = widgetValue(node, "custom_video_codec", "libx264");
        const audioCodec = widgetValue(node, "custom_audio_codec", "aac");
        const isPngSequence = outputKind === CUSTOM_OUTPUT_KIND_PNG_SEQUENCE;
        const isCrfCodec = codec === "libx264" || codec === "libx265";

        const visibleNames = new Set();
        if (isCustom) {
            visibleNames.add("custom_output_kind");
            if (isPngSequence) {
                visibleNames.add("custom_png_compression");
            } else {
                visibleNames.add("custom_container");
                visibleNames.add("custom_video_codec");
                visibleNames.add("custom_pix_fmt");
                visibleNames.add("custom_audio_codec");
                if (isCrfCodec) {
                    visibleNames.add("custom_crf");
                    visibleNames.add("custom_encoder_preset");
                }
                if (audioCodec === "aac") {
                    visibleNames.add("custom_audio_bitrate_kbps");
                }
            }
        }

        for (const name of SAVE_VIDEO_CUSTOM_WIDGET_NAMES) {
            visibilityChanged = setWidgetVisible(findWidget(node, name), visibleNames.has(name)) || visibilityChanged;
        }
        visibilityChanged = setWidgetVisible(findWidget(node, "place_audio_on_timeline"), isTake) || visibilityChanged;
        changed = visibilityChanged || changed;
        const helpChanged = updateSavePresetHelp(node, helpEl);
        if (visibilityChanged) commitWidgetVisibility(node, { dirty: false });
        if (changed || helpChanged) resizeSaveVideoNode(node);
    };

    node._sonderSyncSavePresetUi = sync;
    for (const name of ["save_preset", "mode", ...SAVE_VIDEO_CUSTOM_WIDGET_NAMES]) {
        const widget = findWidget(node, name);
        if (!widget || widget._sonderSavePresetCallbackWrapped) continue;
        const originalCallback = widget.callback;
        widget.callback = function (...args) {
            const result = originalCallback?.apply(this, args);
            sync();
            return result;
        };
        widget._sonderSavePresetCallbackWrapped = true;
    }

    const originalOnConfigure = node.onConfigure;
    node.onConfigure = function (...args) {
        const result = originalOnConfigure?.apply(this, args);
        window.setTimeout?.(() => this._sonderSyncSavePresetUi?.(), 0);
        return result;
    };

    sync();
}

function getActiveEditorNodes() {
    return (app.graph._nodes || app.graph.nodes || []).filter(
        (node) => node.type === "SonderEditor" && node._sonderController?.state?.projectDir
    );
}

function getAllEditorNodes() {
    return (app.graph?._nodes || app.graph?.nodes || []).filter((node) => node?.type === "SonderEditor");
}

function syncRenderCacheSettingToCanvas(settings = getEditorSettings()) {
    return applyRenderCacheSettingToNodes(getAllEditorNodes(), settings);
}

function isSonderKeyboardDebugEnabled() {
    try {
        return window.__SONDER_KEYBOARD_DEBUG__ === true
            || window.localStorage?.getItem("sonder_keyboard_debug") === "1";
    } catch {
        return window.__SONDER_KEYBOARD_DEBUG__ === true;
    }
}

function sonderKeyboardDebug(message, details) {
    if (!isSonderKeyboardDebugEnabled()) return;
    if (details === undefined) {
        console.log("[Sonder][UndoGuard]", message);
        return;
    }
    console.log("[Sonder][UndoGuard]", message, details);
}

// Controller state owns fullscreen lifetime, including editors inside subgraphs.
// Keep this traversal local: other getActiveEditorNodes callers are root-scoped.
function shouldSuppressComfyGraphUndo() {
    const pending = [app?.rootGraph || app?.graph];
    const visited = new Set();
    while (pending.length) {
        const graph = pending.pop();
        if (!graph || visited.has(graph)) continue;
        visited.add(graph);
        for (const node of graph._nodes || graph.nodes || []) {
            const controller = node?._sonderController;
            if (node?.type === "SonderEditor" && !controller?._destroyed
                    && controller?.state?.isFullscreenOpen) return true;
        }
        for (const subgraph of graph.subgraphs?.values?.() || []) pending.push(subgraph);
    }
    return false;
}

function installComfyGraphUndoGuard() {
    const prototype = window.comfyAPI?.changeTracker?.ChangeTracker?.prototype;
    if (!prototype || prototype._sonderUndoGuardInstalled) return;

    // ComfyUI queues undo in an earlier window-capture listener. Consuming the
    // DOM event cannot cancel that callback. Guard before updateState pops/pushes
    // history; blocking loadGraphData is too late and corrupts tracker state.
    // This internal frontend seam can be retired when ComfyUI provides an
    // equivalent history-ownership hook before either stack is mutated.
    for (const methodName of ["undo", "redo"]) {
        if (typeof prototype[methodName] !== "function") return;
    }
    for (const methodName of ["undo", "redo"]) {
        const original = prototype[methodName];
        prototype[methodName] = function (...args) {
            if (shouldSuppressComfyGraphUndo()) {
                sonderKeyboardDebug(`blocked ChangeTracker.${methodName} during fullscreen`);
                return;
            }
            return original.apply(this, args);
        };
    }
    Object.defineProperty(prototype, "_sonderUndoGuardInstalled", { value: true });
    sonderKeyboardDebug("installed graph undo guard");
}

function getNodeById(nodeId) {
    if (nodeId == null) return null;
    if (typeof app.graph?.getNodeById === "function") {
        return app.graph.getNodeById(nodeId) || null;
    }
    return (app.graph?._nodes || app.graph?.nodes || []).find((node) => node.id === nodeId) || null;
}

function editorNodeHasQueuedWork(node) {
    const counts = node?._sonderController?.state?.dormantSummary?.queue_counts || {};
    return (counts.pending || 0) > 0 || (counts.running || 0) > 0;
}

function refreshEditorNodes(editorNodes) {
    for (const editorNode of editorNodes || []) {
        editorNode._sonderController.handleSaveVideoExecuted();
    }
}

function resolvedEditorNodes(node, context, { requireProjectDir = false } = {}) {
    const resolution = resolveProjectSource(node);
    if (resolution.status !== "resolved") {
        logProjectResolutionDiagnostic(resolution, { context, node });
        return [];
    }
    if (requireProjectDir && !resolution.editor?._sonderController?.state?.projectDir) {
        return [];
    }
    return [resolution.editor];
}

function getSaveVideoEditorNodes(saveNode) {
    return resolvedEditorNodes(saveNode, "Save Video editor refresh", {
        requireProjectDir: true,
    });
}

function getSaveBridgeEditorNodes(bridgeNode, context = "Save Bridge editor lookup") {
    return resolvedEditorNodes(bridgeNode, context);
}

function getEditorProjectId(editorNode) {
    const projectDir = editorNode?._sonderController?.state?.projectDir || "";
    if (projectDir) return projectDir.split(/[/\\]/).pop();
    const projectWidget = editorNode?.widgets?.find((widget) => widget.name === "project");
    return projectIdFromProjectValue(projectWidget?.value);
}

function getSaveBridgeProjectId(bridgeNode) {
    for (const editorNode of getSaveBridgeEditorNodes(bridgeNode, "Save Bridge folder lookup")) {
        const projectId = getEditorProjectId(editorNode);
        if (projectId) return projectId;
    }
    return "";
}

function buildBridgeFolderOptions(folders, currentValue = "") {
    const values = [""];
    const current = normalizeFolderValue(currentValue);
    if (current) values.push(current);
    for (const folder of uniqueFolderValues(folders).filter(Boolean)) {
        if (!values.includes(folder)) {
            values.push(folder);
        }
    }
    return values;
}

function setBridgeFolderWidgetChoices(folderWidget, folders, currentValue = "") {
    if (!folderWidget) return [];
    const values = buildBridgeFolderOptions(folders, currentValue);
    folderWidget.options = folderWidget.options || {};
    folderWidget.options.values = values;
    folderWidget.options.editable = true;
    return values;
}

function renderBridgeFolderSuggestions(node, values) {
    const datalist = node?._sonderBridgeFolderDatalist;
    if (!datalist) return;
    datalist.innerHTML = "";
    for (const folder of values.filter(Boolean)) {
        const option = document.createElement("option");
        option.value = folder;
        datalist.appendChild(option);
    }
}

async function syncBridgeTargetFolderWidget(node) {
    const folderWidget = node?.widgets?.find((widget) => widget.name === "target_folder");
    const input = node?._sonderBridgeFolderInput;
    if (!folderWidget || !input) return [];

    const syncToken = (Number(node._sonderBridgeFolderSyncToken) || 0) + 1;
    node._sonderBridgeFolderSyncToken = syncToken;

    const projectId = getSaveBridgeProjectId(node);
    let folders = [];
    // What the last read listed (null when none answered): a run end compares the
    // committed label with it (`refreshBridgeFolderPickersAfterRun`).
    let listed = null;
    if (projectId) {
        try {
            folders = await listProjectAssetFolders(projectId);
            listed = uniqueFolderValues(folders).filter(Boolean);
        } catch (error) {
            console.warn("[Sonder] Failed to load bridge folder suggestions:", error);
        }
    }
    if (syncToken !== node._sonderBridgeFolderSyncToken) return [];
    node._sonderBridgeFolderListed = listed;
    for (const label of node._sonderBridgeLabelsQueued || []) {
        if (listed?.includes(label)) node._sonderBridgeLabelsQueued.delete(label);
    }

    // The widget is the authority; the box shows a draft only while it is being
    // edited, so a sync can never put stale box text back over a newer value.
    // Choices carry the committed value only, never uncommitted draft text.
    const currentValue = normalizeFolderValue(folderWidget.value);
    const values = setBridgeFolderWidgetChoices(folderWidget, folders, currentValue);
    renderBridgeFolderSuggestions(node, values);
    input.placeholder = projectId
        ? "Root (blank) or folder label"
        : "Connect a Sonder project to load folder suggestions";
    if (!bridgeFolderDrafting(node)) input.value = currentValue;
    return values;
}

// Whether the box holds typed text not yet committed to the widget.
function bridgeFolderDrafting(node) {
    return !!node?._sonderBridgeFolderEdited;
}

// Commit the draft on blur/change (Enter), normalized, only when the user typed;
// otherwise show the widget, which an external writer may have moved meanwhile.
function commitBridgeFolderDraft(node, folderWidget, input) {
    if (!bridgeFolderDrafting(node)) {
        input.value = normalizeFolderValue(folderWidget.value);
        return false;
    }
    node._sonderBridgeFolderEdited = false;
    const normalized = normalizeFolderValue(input.value);
    input.value = normalized;
    if (normalized === String(folderWidget.value ?? "")) return false;
    folderWidget.value = normalized;
    folderWidget.callback?.call(folderWidget, normalized);
    app.graph.setDirtyCanvas?.(true, true);
    return true;
}

// Mirror a write from elsewhere (Controls, Relay, load) unless a draft is open.
function showExternalBridgeFolder(node, folderWidget, input) {
    if (bridgeFolderDrafting(node)) return;
    input.value = normalizeFolderValue(folderWidget.value);
}

function scheduleBridgeTargetFolderRestore(node, folderWidget, input) {
    // onConfigure restores the serialized workflow widgets after onNodeCreated
    // has already mounted the DOM picker. Supersede any suggestion request that
    // started against the pre-configuration value immediately, then mirror the
    // authoritative widget on the next task without callbacks or graph dirties.
    const restoreToken = (Number(node._sonderBridgeFolderSyncToken) || 0) + 1;
    node._sonderBridgeFolderSyncToken = restoreToken;
    globalThis.setTimeout(() => {
        if (
            restoreToken !== node._sonderBridgeFolderSyncToken
            || node._sonderBridgeFolderInput !== input
        ) {
            return;
        }
        const restoredValue = normalizeFolderValue(folderWidget.value || "");
        node._sonderBridgeFolderEdited = false;
        input.value = restoredValue;
        setBridgeFolderWidgetChoices(folderWidget, [], restoredValue);
        void syncBridgeTargetFolderWidget(node);
    }, 0);
}

function installBridgeFolderPicker(node) {
    if (!node?.widgets || node._sonderBridgeFolderInput || typeof node.addDOMWidget !== "function") return;
    const folderWidget = node.widgets.find((widget) => widget.name === "target_folder");
    if (!folderWidget) return;

    if (setWidgetHidden(folderWidget, true)) {
        commitWidgetVisibility(node);
    }
    setBridgeFolderWidgetChoices(folderWidget, [], folderWidget.value || "");

    const wrapper = style(document.createElement("div"), `
        display:flex;
        flex-direction:column;
        gap:4px;
        width:100%;
        box-sizing:border-box;
        padding-top:2px;
    `);

    const label = style(document.createElement("div"), `
        color:${THEME.fg0};
        font-family:${FONT.sans};
        font-size:10px;
        font-weight:600;
        line-height:1.2;
    `);
    label.textContent = "Target Folder";

    const input = style(document.createElement("input"), `
        width:100%;
        box-sizing:border-box;
        ${chromeInputCss({ padding: "4px 6px", fontSize: "11px" })}
        background:${THEME.bg2};
        outline:none;
    `);
    const datalist = document.createElement("datalist");
    datalist.id = `sonder-bridge-folders-${Math.random().toString(36).slice(2)}`;
    input.setAttribute("list", datalist.id);

    const help = style(document.createElement("div"), `
        color:${THEME.fg2};
        font-family:${FONT.sans};
        font-size:10px;
        line-height:1.25;
    `);
    help.textContent = "Blank = Root. Existing folders appear here; typing a new label creates it on registration.";

    wrapper.append(label, input, datalist, help);

    const folderDomWidget = node.addDOMWidget("sonder_bridge_folder_picker", "SonderBridgeFolderPicker", wrapper, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => 56,
        getMaxHeight: () => 56,
        getHeight: () => 56,
    });
    folderDomWidget.computeSize = (width) => [width, 56];

    // Typing edits a draft; the widget changes only on commit, as one write.
    input.value = normalizeFolderValue(folderWidget.value || "");
    node._sonderBridgeFolderEdited = false;
    input.addEventListener("input", () => {
        node._sonderBridgeFolderEdited = true;
    });
    input.addEventListener("change", () => commitBridgeFolderDraft(node, folderWidget, input));
    // Enter with any modifier commits before ComfyUI's window-level shortcuts
    // run (Ctrl+Enter queues the prompt from the widget, and its handler stops
    // the native change). Escape abandons the draft.
    input.addEventListener("keydown", (event) => {
        if (event.isComposing) return;
        if (event.key === "Enter") commitBridgeFolderDraft(node, folderWidget, input);
        else if (event.key === "Escape" && bridgeFolderDrafting(node)) {
            node._sonderBridgeFolderEdited = false;
            showExternalBridgeFolder(node, folderWidget, input);
        }
    });
    input.addEventListener("blur", () => commitBridgeFolderDraft(node, folderWidget, input));
    input.addEventListener("focus", () => {
        void syncBridgeTargetFolderWidget(node);
    });

    node._sonderBridgeFolderInput = input;
    node._sonderBridgeFolderDatalist = datalist;
    bridgeFolderPickers.add(node);
    const origOnRemoved = node.onRemoved;
    node.onRemoved = function () {
        bridgeFolderPickers.delete(this);
        return origOnRemoved?.apply(this, arguments);
    };
    observeWidgetValue(node, "target_folder", () => showExternalBridgeFolder(node, folderWidget, input));

    const origOnConfigure = node.onConfigure;
    node.onConfigure = function () {
        const result = origOnConfigure?.apply(this, arguments);
        scheduleBridgeTargetFolderRestore(this, folderWidget, input);
        return result;
    };

    const origOnConnectionsChange = node.onConnectionsChange;
    node.onConnectionsChange = function () {
        const result = origOnConnectionsChange?.apply(this, arguments);
        // A graph load replays every link, possibly before the Editor holds its
        // saved project; the restore after configure syncs once instead.
        if (!app.configuringGraph) void syncBridgeTargetFolderWidget(this);
        return result;
    };

    void syncBridgeTargetFolderWidget(node);
}

const pendingBridgeEditorNodeIds = new Map();
const bridgeTrackingSerials = new Map();
let queuedExecutionRefreshToken = 0;
// How long a tracked bridge waits for `run_finished` after the settle ladder ends.
const RUN_FINISHED_GRACE_MS = 60000;

function trackBridgeExecution(bridgeNode) {
    for (const editorNode of getSaveBridgeEditorNodes(bridgeNode, "Save Bridge execution tracking")) {
        const projectDir = editorNode?._sonderController?.state?.projectDir || "";
        if (!projectDir) continue;
        editorNode._sonderController.beginBridgeExecutionTracking?.();
        pendingBridgeEditorNodeIds.set(editorNode.id, projectDir);
        bridgeTrackingSerials.set(editorNode.id, (bridgeTrackingSerials.get(editorNode.id) || 0) + 1);
    }
}

function getTrackedBridgeEditorNodes() {
    const tracked = [];
    for (const [nodeId, projectDir] of [...pendingBridgeEditorNodeIds.entries()]) {
        const node = getNodeById(nodeId);
        if (node?._sonderController?.state?.projectDir !== projectDir) {
            pendingBridgeEditorNodeIds.delete(nodeId);
            continue;
        }
        tracked.push(node);
    }
    return tracked;
}

// The server announces `run_finished` once Sonder has finalized a prompt's
// bridges and returned any job the run left running. It is the only moment a
// bridge's assets are known to have landed; ComfyUI's own "queue empty" status
// arrives before that, so the ladder below only refreshes early and never decides.
async function handleRunFinished(editorNode, event = null) {
    const controller = editorNode?._sonderController;
    if (!controller) return;
    // A run that saved anything may have registered a Save Bridge folder label.
    if (event?.take_saved) void refreshBridgeFolderPickersAfterRun(getEditorProjectId(editorNode));
    try {
        if (pendingBridgeEditorNodeIds.has(editorNode.id)) {
            await controller.handleBridgeExecutionSettled?.({ attemptIndex: "run_finished" });
            controller.completeBridgeExecutionTracking?.();
            pendingBridgeEditorNodeIds.delete(editorNode.id);
        } else {
            await controller.handleQueueExecutionSettled?.();
        }
    } catch (error) {
        console.warn("[Sonder] run_finished refresh failed:", error);
    }
}

// A backstop for an announcement that never comes (sent during a socket
// reconnect, or for a run Sonder could not bind): stop tracking instead of
// re-running the bridge settle ladder on every later "queue empty".
function scheduleBridgeTrackingExpiry(editorNode) {
    const serial = bridgeTrackingSerials.get(editorNode.id);
    window.setTimeout(() => {
        if (!pendingBridgeEditorNodeIds.has(editorNode.id)) return;
        if (bridgeTrackingSerials.get(editorNode.id) !== serial) return;
        editorNode._sonderController?.completeBridgeExecutionTracking?.();
        pendingBridgeEditorNodeIds.delete(editorNode.id);
    }, RUN_FINISHED_GRACE_MS);
}

// Validation fixes Phase 2.4 (517): a saving run end (`run_finished` with
// `take_saved`) checks the folder labels of every Save Bridge of the project that
// can run: its current label and the labels it held when this page registered a
// run since (a run queued under a new label, then switched to a listed one). When
// one is a label its picker's last read did not list, the bridge may have
// registered it: one fresh read of the project's folders (past the reads' 5 s
// reuse), and every picker of that project shows it before its first click; the
// picker reads on focus too late for the list it opens. A run into folders
// already listed reads nothing. A bypassed or muted bridge never saves, so it is
// not checked. A runnable bridge whose label never registers (its input left
// unconnected, nothing to save) costs one read per saving run end of its project
// while it stays on the page. The canvas cannot say which bridges ran: ComfyUI
// calls `onExecuted` only for a node with UI output, and the Save Bridge has none.
// Ungated, as a run end is not an edit (`architecture.md`, change certificates).
const LITEGRAPH_MODE_NEVER = 2;
const LITEGRAPH_MODE_BYPASS = 4;
const BRIDGE_QUEUED_LABELS_KEPT = 8;
function bridgeFolderValue(node) {
    return normalizeFolderValue(node?.widgets?.find((widget) => widget.name === "target_folder")?.value);
}
// A run was registered: each picker's label may be the one its bridge saves under,
// whatever the box holds by the time the run ends. A read that lists a label drops it.
function noteQueuedBridgeLabels() {
    for (const node of bridgeFolderPickers) {
        const value = bridgeFolderValue(node);
        if (!value || node._sonderBridgeFolderListed?.includes(value)) continue;
        const queued = node._sonderBridgeLabelsQueued ||= new Set();
        queued.delete(value);
        queued.add(value);
        while (queued.size > BRIDGE_QUEUED_LABELS_KEPT) queued.delete(queued.values().next().value);
    }
}
async function refreshBridgeFolderPickersAfterRun(projectId) {
    if (!projectId) return;
    const ofProject = (node) => !!node?.graph && getSaveBridgeProjectId(node) === projectId;
    const canRun = (node) => node.mode !== LITEGRAPH_MODE_NEVER && node.mode !== LITEGRAPH_MODE_BYPASS;
    const ran = [...bridgeFolderPickers].filter((node) => ofProject(node) && canRun(node));
    const stale = bridgePickersMissTheirFolder(ran.flatMap((node) => {
        const listed = node._sonderBridgeFolderListed ?? null;
        const labels = new Set([bridgeFolderValue(node), ...(node._sonderBridgeLabelsQueued || [])]);
        return [...labels].map((value) => ({ value, listed }));
    }));
    if (!stale) return;
    try {
        await listProjectAssetFolders(projectId, { fresh: true });
    } catch (error) {
        console.warn("[Sonder] Failed to refresh bridge folder suggestions after a run:", error);
        return;
    }
    for (const node of bridgeFolderPickers) {
        if (ofProject(node)) void syncBridgeTargetFolderWidget(node);
    }
}

function schedulePostPromptRefresh() {
    const token = ++queuedExecutionRefreshToken;
    const delays = [0, 150, 400, 1000, 2500, 5000];
    delays.forEach((delay, index) => {
        window.setTimeout(async () => {
            if (token !== queuedExecutionRefreshToken) return;
            const bridgeNodes = getTrackedBridgeEditorNodes();
            const bridgeNodeIds = new Set(bridgeNodes.map((node) => node.id));
            const queueNodes = getActiveEditorNodes().filter(editorNodeHasQueuedWork);
            const editorNodes = Array.from(new Map(
                [...bridgeNodes, ...queueNodes].map((node) => [node.id, node])
            ).values());
            if (!editorNodes.length) {
                if (index === delays.length - 1) {
                    pendingBridgeEditorNodeIds.clear();
                }
                if (token === queuedExecutionRefreshToken && !pendingBridgeEditorNodeIds.size) {
                    queuedExecutionRefreshToken += 1;
                }
                return;
            }
            const counts = await Promise.all(editorNodes.map(async (editorNode) => {
                try {
                    if (bridgeNodeIds.has(editorNode.id)) {
                        return await editorNode._sonderController?.handleBridgeExecutionSettled?.({
                            attemptIndex: index,
                        });
                    }
                    return await editorNode._sonderController?.handleQueueExecutionSettled?.();
                } catch (error) {
                    console.warn("[Sonder] Queue reconciliation failed:", error);
                    return null;
                }
            }));
            if (token !== queuedExecutionRefreshToken) return;
            const hasRunning = counts.some((value) => (value?.running || 0) > 0);
            if (index === delays.length - 1) {
                // Fallback only: an editor whose sync socket is down never hears
                // `run_finished`, so its bridge tracking ends here as it used to.
                for (const editorNode of bridgeNodes) {
                    if (editorNode._sonderController?.receivesRunFinished?.()) {
                        scheduleBridgeTrackingExpiry(editorNode);
                        continue;
                    }
                    editorNode._sonderController?.completeBridgeExecutionTracking?.();
                    pendingBridgeEditorNodeIds.delete(editorNode.id);
                }
            }
            if (!hasRunning && !pendingBridgeEditorNodeIds.size) {
                queuedExecutionRefreshToken += 1;
            }
        }, delay);
    });
}

// ── Run notifications (canvas page) ──────────────────────────────────────
// One driver per page (run_feedback_notice.js): each Editor controller forwards
// its project socket's `run_progress` and its feedback read; the driver shows the
// runs any of this page's Editor hosts own, de-duplicated by prompt id.
const pageEditorControllers = new Set();
let canvasRunFeedbackDriver = null;
// Prompts this page registered: their notification is on the way, so the
// legacy encode pill stands down for them. Bounded; oldest first out.
const registeredRunPrompts = new Set();
const MAX_REGISTERED_RUN_PROMPTS = 256;

function canvasRunFeedback() {
    if (!canvasRunFeedbackDriver) {
        canvasRunFeedbackDriver = createRunFeedbackDriver({
            page: "canvas",
            notify,
            log: runLog(),
            estimate: () => getRunCutoff().saveEstimate(),
            timecodeMode: () => getEditorSettings()?.timelineBehavior?.timecodeMode || "frames",
            ownerMatch: (record) => {
                const hosts = Array.isArray(record?.host_ids) ? record.host_ids : [];
                for (const controller of pageEditorControllers) {
                    if (controller._destroyed) { pageEditorControllers.delete(controller); continue; }
                    if (hosts.includes(controller._hostId?.())) return true;
                }
                return false;
            },
        });
    }
    return canvasRunFeedbackDriver;
}

// A project socket closed (a workflow tab switch destroys this page's Editor
// controllers; a project switch moves one). After the current task, so a socket
// reopened at once for the same project still counts as relaying it.
function detachUnrelayedRuns() {
    if (!canvasRunFeedbackDriver) return;
    queueMicrotask(() => canvasRunFeedbackDriver?.detach({
        watched: (project) => [...pageEditorControllers].some((controller) => controller.relaysProject?.() === project),
    }));
}

function noteRegisteredRunPrompt(promptId) {
    noteQueuedBridgeLabels();
    registeredRunPrompts.add(String(promptId));
    while (registeredRunPrompts.size > MAX_REGISTERED_RUN_PROMPTS) {
        registeredRunPrompts.delete(registeredRunPrompts.values().next().value);
    }
}

// ── Main Extension ─────────────────────────────────────────────────────
// Runs this page submits are registered so their outputs can be observed
// (run_registration.js); it wraps the shared api once, before any Run.
// The page's run cutoff check (Run Marks the Cutoff, Part 1.2): its channel opens
// now, so a Run has submission ids ready, and it is never torn down with an Editor.
installRunCutoff({ url: () => pageChannelUrl(path => api.apiURL(path)), surface: "canvas" });
// A refused or unknown edit no open editor shows (it closed with Exit, or moved to
// another project) is told once (Part 1.4, R7); so is what others saved after a Run
// that is in its render (Part 2.5).
installOutcomeTeller(getRunCutoff(), (title, detail, source) => notifyWarning(title, { detail, source }));
installRunRegistration({ api, app, onRegistered: noteRegisteredRunPrompt });
// A Run waits for the Controls changes made before it (Part 1.3): wraps
// app.queuePrompt once, in front of ComfyUI's own queue, which it calls unchanged.
installControlsRunWait({
    app,
    onRefused: refuseBranchIntent,
    getWorkflow: () => app.extensionManager?.workflow?.activeWorkflow ?? null,
});

// One host key per workflow tab per page (Phase 1b.1): each open workflow gets an
// id, and Editors read theirs each time a load settles.
// The duplicated-tab probe starts now, before any Editor exists.
setWorkflowStoreSource(() => app.extensionManager?.workflow ?? null);
workflowTabIds().start();
window.addEventListener("pagehide", () => workflowTabIds().rewriteMap());

app.registerExtension({
    name: "sonder.editor",

    refreshComboInNodes() {
        // Full preset sync can shrink a manually enlarged node.
        for (const graph of graphsOf(app.rootGraph || app.graph)) {
            for (const node of nodesOf(graph)) {
                if (node.type === "SonderSaveVideo") syncSaveVideoOutputKinds(node);
            }
        }
    },

    async beforeRegisterNodeDef(nodeType, nodeData, app) {

        // ── Sonder Editor Node ────────────────────────────────────────────
        if (nodeData.name === "SonderEditor") {
            const origOnNodeCreated = nodeType.prototype.onNodeCreated;
            nodeType.prototype.onNodeCreated = function () {
                origOnNodeCreated?.apply(this, arguments);

                const node = this;
                applyRenderCacheSettingToNode(node, getEditorSettings());
                const projectWidget = node.widgets.find((widget) => widget.name === "project");
                const creationWidgetNames = ["project_name", "fps", "width", "height"];
                const hiddenWidgetNames = [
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
                    "render_cache_max_bytes",
                    "render_queue_active",
                    "take_fit_mode",
                    "take_crop_position",
                    "take_keep_padding",
                ];

                // Store original types
                for (const widget of node.widgets) {
                    widget._origType = widget.type;
                }

                const controller = new EditorNodeController(node, projectWidget, { app });
                node._sonderController = controller;
                controller.onRunFinished = (event) => handleRunFinished(node, event);
                pageEditorControllers.add(controller);
                controller.onRunProgress = (event) => canvasRunFeedback().applyRecord(event?.record, { project: event?.project_id });
                // A read speaks only for its own host's runs.
                controller.onRunFeedbackRead = ({ fetchRead, hostId, projectId }) => void canvasRunFeedback().read(fetchRead, {
                    scope: (record) => Array.isArray(record?.host_ids) && record.host_ids.includes(hostId), project: projectId,
                });
                controller.onProjectSyncClosed = detachUnrelayedRuns;
                node.resizable = true;
                node.flags = { ...(node.flags || {}), resizable: true };
                controller.render();

                // Mark workflow-loaded nodes so updateVisibility can preserve their
                // saved node.size instead of stomping it with preferred defaults.
                // onConfigure only fires on workflow restore, so its presence is the
                // load signal. Fires after node.configure() has already set node.size.
                const origNodeOnConfigure = node.onConfigure;
                node.onConfigure = function (info) {
                    if (Array.isArray(info?.size) && info.size.length >= 2) {
                        node._sonderLoadedSize = [
                            Number(info.size[0]) || 0,
                            Number(info.size[1]) || 0,
                        ];
                    }
                    const result = origNodeOnConfigure?.apply(this, arguments);
                    applyRenderCacheSettingToNode(node, getEditorSettings());
                    return result;
                };

                const editorSurface = createEditorNodeSurface({
                    controllerElement: controller.getElement(),
                    onCreate: (isCurrent) => createProjectFromNode(
                        node,
                        projectWidget,
                        { isCurrent },
                    ),
                    onError: (error) => {
                        console.warn("[Sonder] Failed to create project:", error);
                    },
                });
                node._sonderEditorSurface = editorSurface;

                node.addDOMWidget("sonder_editor_ui", "SonderEditorWidget", editorSurface.element, {
                    serialize: false,
                    hideOnZoom: false,
                    getMinHeight: () => editorSurface.getMinHeight(),
                });

                const applyVisibilityAndSize = (projectValue) => {
                    const isCreateNew = projectValue === "+ Create New";
                    let layoutChanged = editorSurface.setCreateMode(isCreateNew);
                    let widgetVisibilityChanged = false;
                    for (const widget of node.widgets) {
                        if (creationWidgetNames.includes(widget.name)) {
                            widgetVisibilityChanged = setWidgetVisible(widget, isCreateNew) || widgetVisibilityChanged;
                        }
                        if (hiddenWidgetNames.includes(widget.name)) {
                            widgetVisibilityChanged = setWidgetVisible(widget, false) || widgetVisibilityChanged;
                        }
                    }
                    if (isCreateNew) {
                        applyProjectCreationDefaults(node);
                    }

                    if (widgetVisibilityChanged) {
                        commitWidgetVisibility(node, { dirty: false });
                        layoutChanged = true;
                    }

                    const preferredWidth = isCreateNew ? 340 : 440;
                    const modeKey = isCreateNew ? "create" : "existing";
                    const minComputedHeight = node.computeSize?.()?.[1]
                        || controller.getMinimumNodeHeight?.()
                        || 0;
                    let sizeChanged = false;
                    if (!node._sonderInitializedSize) {
                        node._sonderInitializedSize = true;
                        node._sonderPreferredWidthMode = modeKey;
                        if (node._sonderLoadedSize) {
                            // Workflow load: preserve saved node.size; only grow if below
                            // safety floors (240 width, computed min height).
                            controller.adoptLoadedNodeHeight();
                            const loadedW = node.size?.[0] || 0;
                            const loadedH = node.size?.[1] || 0;
                            const safeW = Math.max(loadedW, 240);
                            const safeH = Math.max(loadedH, minComputedHeight);
                            if (safeW !== loadedW || safeH !== loadedH) {
                                sizeChanged = controller.setNodeSizeProgrammatic(safeW, safeH) || sizeChanged;
                                controller.adoptLoadedNodeHeight();
                            }
                        } else {
                            // Menu-created node: apply preferred default size.
                            sizeChanged = controller.setNodeSizeProgrammatic(
                                preferredWidth,
                                Math.max(minComputedHeight, node.size?.[1] || 0),
                            ) || sizeChanged;
                        }
                    } else if (node._sonderPreferredWidthMode !== modeKey) {
                        // Mode switch (create ↔ existing) grows a too-narrow node to the
                        // Apply the new mode's width and height safety floors once.
                        node._sonderPreferredWidthMode = modeKey;
                        sizeChanged = controller.setNodeSizeProgrammatic(
                            Math.max(node.size?.[0] || 0, preferredWidth),
                            Math.max(node.size?.[1] || 0, minComputedHeight),
                        ) || sizeChanged;
                    }

                    if (layoutChanged || sizeChanged) {
                        app.graph.setDirtyCanvas?.(true, true);
                    }
                };

                const visibilityReconciler = createGraphAwareReconciler({
                    isConfiguringGraph: () => !!app.configuringGraph,
                    getCurrentValue: () => projectWidget?.value || "",
                    applySynchronousState: applyVisibilityAndSize,
                    hydrate: async (projectValue, isCurrentRun) => {
                        if (projectValue === "+ Create New") {
                            await controller.updateProject("", projectValue);
                            return;
                        }
                        const dir = await getProjectDir(projectValue);
                        if (!isCurrentRun()) return;
                        await controller.updateProject(dir, projectValue);
                        if (!isCurrentRun()) return;
                        controller.queueResize();
                    },
                    onError: (error) => {
                        console.warn("[Sonder] Failed to update node visibility:", error);
                    },
                });

                const runUpdateVisibility = ({ force = false } = {}) => {
                    const promise = visibilityReconciler.request({ force });
                    if (promise) {
                        node._sonderVisibilityPromise = promise;
                    }
                    return promise;
                };

                node._sonderRunUpdateVisibility = runUpdateVisibility;
                chainAfterGraphConfigured(node, () => {
                    runUpdateVisibility({ force: true });
                });

                // Hook dropdown changes
                if (projectWidget) {
                    chainWidgetCallback(projectWidget, () => {
                        runUpdateVisibility();
                    });
                    syncProjectWidgetChoices(projectWidget)
                        .catch((e) => {
                            console.warn("[Sonder] Failed to sync project choices:", e);
                        });
                }

                // Initial setup
                runUpdateVisibility();

                // Re-render timeline when node resizes
                const origOnResize = node.onResize;
                node.onResize = function () {
                    origOnResize?.apply(this, arguments);
                    node._sonderController?.handleNodeResize?.();
                };

                const origOnRemoved = node.onRemoved;
                node.onRemoved = function () {
                    visibilityReconciler.cancel();
                    editorSurface.destroy();
                    node._sonderController?.destroy();
                    origOnRemoved?.apply(this, arguments);
                };

                // Drag-and-drop files onto the node → import to project
                // Must stopPropagation to prevent ComfyUI from intercepting
                node.onDragOver = function (e) {
                    if (e.dataTransfer && e.dataTransfer.items) {
                        const hasFiles = [...e.dataTransfer.items].some(
                            (f) => f.kind === "file"
                        );
                        if (hasFiles) {
                            e.preventDefault?.();
                            e.stopPropagation?.();
                            return true;
                        }
                    }
                    return false;
                };

                node.onDragDrop = async (e) => {
                    if (!node._sonderController?.state?.projectDir) return false;
                    if (!e.dataTransfer?.files?.length) return false;

                    e.preventDefault?.();
                    e.stopPropagation?.();

                    await node._sonderController.importFiles(e.dataTransfer.files);
                    return true;
                };
            };

            // Handle executed results — refresh editor after execution
            const origOnExecuted = nodeType.prototype.onExecuted;
            nodeType.prototype.onExecuted = function () {
                origOnExecuted?.apply(this, arguments);
                this._sonderController?.handleNodeExecuted();
            };
        }

        // ── Sonder Save Video — notify editor nodes to refresh ───────────
        if (nodeData.name === "SonderSaveVideo") {
            const origOnNodeCreated = nodeType.prototype.onNodeCreated;
            nodeType.prototype.onNodeCreated = function () {
                origOnNodeCreated?.apply(this, arguments);
                try {
                    installSaveVideoPresetUi(this);
                } catch (error) {
                    console.warn("[Sonder] Failed to install save-video preset UI:", error);
                }
            };

            const origOnExecuted = nodeType.prototype.onExecuted;
            nodeType.prototype.onExecuted = function (message) {
                origOnExecuted?.apply(this, arguments);
                const descriptor = message?.sonder_video?.[0];
                for (const warning of descriptor?.warnings || []) {
                    notifyInfo(warning, { source: `audio-delivery:${this.id}` });
                }
                for (const alert of descriptor?.alerts || []) {
                    notifyWarning(alert, { source: `audio-delivery:${this.id}` });
                }
                if (descriptor) {
                    try {
                        mountNodeVideoPreview(this, descriptor);
                    } catch (error) {
                        console.warn("[Sonder] Failed to mount save-video player:", error);
                    }
                } else {
                    try {
                        unmountNodeVideoPreview(this);
                    } catch (error) {
                        console.warn("[Sonder] Failed to unmount save-video player:", error);
                    }
                }
                const editorNodes = getSaveVideoEditorNodes(this);
                refreshEditorNodes(editorNodes);
            };

            const origOnRemoved = nodeType.prototype.onRemoved;
            nodeType.prototype.onRemoved = function () {
                try {
                    unmountNodeVideoPreview(this, { resize: false });
                } catch (error) {
                    console.warn("[Sonder] Failed to clean up save-video player:", error);
                }
                origOnRemoved?.apply(this, arguments);
            };
        }

        // ── Sonder Preview Video — inline player on the node card ─────────
        if (nodeData.name === "SonderPreviewVideo") {
            const origOnExecuted = nodeType.prototype.onExecuted;
            nodeType.prototype.onExecuted = function (message) {
                origOnExecuted?.apply(this, arguments);
                const descriptor = message?.sonder_video?.[0];
                for (const warning of descriptor?.warnings || []) {
                    notifyInfo(warning, { source: `audio-delivery:${this.id}` });
                }
                for (const alert of descriptor?.alerts || []) {
                    notifyWarning(alert, { source: `audio-delivery:${this.id}` });
                }
                if (descriptor) {
                    try {
                        mountNodeVideoPreview(this, descriptor);
                    } catch (error) {
                        console.warn("[Sonder] Failed to mount preview player:", error);
                    }
                }
            };

            const origOnRemoved = nodeType.prototype.onRemoved;
            nodeType.prototype.onRemoved = function () {
                try {
                    unmountNodeVideoPreview(this, { resize: false });
                } catch (error) {
                    console.warn("[Sonder] Failed to clean up preview player:", error);
                }
                origOnRemoved?.apply(this, arguments);
            };
        }

        if (nodeData.name === "SonderSaveBridge") {
            const origOnNodeCreated = nodeType.prototype.onNodeCreated;
            nodeType.prototype.onNodeCreated = function () {
                origOnNodeCreated?.apply(this, arguments);
                try {
                    installBridgeFolderPicker(this);
                } catch (error) {
                    console.warn("[Sonder] Failed to install bridge folder picker:", error);
                }
            };

            const origOnExecuted = nodeType.prototype.onExecuted;
            nodeType.prototype.onExecuted = function () {
                origOnExecuted?.apply(this, arguments);
                trackBridgeExecution(this);
            };
        }

    },

    // A load or a workflow tab switch reconfigures app.rootGraph in place: a Run
    // still waiting for a Controls change across it does not start.
    afterConfigureGraph() {
        noteGraphConfigured();
    },

    // The workflow tab id gate (workflow_tab_id.js): closed while a graph loads,
    // open once ComfyUI set the active workflow, or when the load failed or was
    // replaced. `beforeConfigureGraph` stands in on frontends without the others.
    beforeLoadGraph() {
        workflowTabIds().close();
    },
    beforeConfigureGraph() {
        workflowTabIds().configuring();
    },
    afterLoadGraph() {
        workflowTabIds().settle();
    },
    onGraphLoadError() {
        workflowTabIds().failed();
    },

    setup() {
        installComfyGraphUndoGuard();
        // Page-level notification toast stack (canvas page). Mounted once for the
        // page lifetime — visible whether the editor is dormant or fullscreen,
        // since fullscreen is an overlay on this same document.body.
        if (!document.querySelector("[data-sonder-toast-stack]")) {
            mountToastStack(document.body);
        }
        // The run's own card beside it, for the same page lifetime.
        if (!document.querySelector("[data-sonder-run-card]")) {
            mountRunCard(document.body);
            installRunSystemNotice();
        }
        installWorkflowTabIdStoreHooks(workflowTabIds(), app.extensionManager?.workflow);
        // A load that ran before these hooks existed settled nothing.
        workflowTabIds().settleIfIdle();
        // Push browser-local settings into their canvas-owned consumers. Cache
        // activation is a direct serialized-widget mirror, never session relay.
        configureNotifications(notificationCoreConfig());
        syncRenderCacheSettingToCanvas();
        let lastAudioGridSignature = audioGridSignature(getEditorSettings());
        subscribeEditorSettings((settings) => {
            configureNotifications(notificationCoreConfig(settings));
            syncRenderCacheSettingToCanvas(settings);
            // A template's audio grid was edited: re-project it onto every open project
            // now, so a live run never uses the old grid while a queued one uses the new.
            const signature = audioGridSignature(settings);
            if (signature !== lastAudioGridSignature) {
                lastAudioGridSignature = signature;
                // Once per project; an open (mounted) editor re-heals itself.
                const seen = new Set();
                for (const node of getActiveEditorNodes()) {
                    const controller = node._sonderController;
                    const projectDir = controller?.state?.projectDir;
                    if (!projectDir || seen.has(projectDir) || controller.fullscreenSession) continue;
                    seen.add(projectDir);
                    controller.reHealAudioConstraint?.(settings);
                }
            }
        });
        if (typeof api.addEventListener === "function") {
            api.addEventListener("status", (event) => {
                const remaining = Number(event?.detail?.exec_info?.queue_remaining);
                if (!Number.isFinite(remaining) || remaining !== 0) return;
                if (!getActiveEditorNodes().some(editorNodeHasQueuedWork) && !pendingBridgeEditorNodeIds.size) return;
                schedulePostPromptRefresh();
            });
            // Map SonderSaveVideo native progress → notification foreground pill.
            api.addEventListener("progress", (event) => {
                try { _sonderHandleProgressEvent(event?.detail); } catch (_) {}
            });
            api.addEventListener("executing", (event) => {
                const d = event?.detail;
                const nodeId = (d && typeof d === "object") ? (d.node ?? null) : (d ?? null);
                _sonderResolveEncodeExcept(nodeId);
            });
            api.addEventListener("execution_error", () => _sonderClearEncodeNotifs({ error: true }));
            api.addEventListener("execution_interrupted", () => _sonderClearEncodeNotifs());
        }
        // ── Global drop interceptor: asset gallery → ComfyUI graph ───────
        // HTML5 drag can't carry File objects, so we intercept drops with our
        // custom MIME type, fetch the actual asset, upload it to ComfyUI's
        // input dir, and create the appropriate loader node.
        document.addEventListener("drop", async (e) => {
            const assetData = e.dataTransfer.getData("application/x-sonder-asset");
            if (!assetData) return; // Not our drag

            // Don't intercept drops on our own editor elements
            if (e.target.closest?.("[data-sonder-editor]")) return;

            e.preventDefault();
            e.stopPropagation();

            try {
                const asset = JSON.parse(assetData);
                const dirName = asset._projectDir;
                if (!dirName) return;
                if (asset.asset_type === "artifact") return;

                const fn = asset.path.split(/[/\\]/).pop();
                const sf = `sonder-projects/${dirName}/${asset.path.split(/[/\\]/).slice(0, -1).join("/")}`;
                const viewUrl = api.apiURL(
                    `/view?filename=${encodeURIComponent(fn)}&subfolder=${encodeURIComponent(sf)}&type=output`
                );

                // Fetch the actual asset file
                const resp = await fetch(viewUrl);
                if (!resp.ok) throw new Error(`Fetch failed: ${resp.status}`);
                const blob = await resp.blob();
                const file = new File([blob], fn, { type: blob.type });

                // Upload to ComfyUI input directory
                const formData = new FormData();
                formData.append("image", file);
                formData.append("subfolder", "sonder_assets");
                const uploadResp = await api.fetchApi("/upload/image", {
                    method: "POST",
                    body: formData,
                });
                if (!uploadResp.ok) throw new Error(`Upload failed: ${uploadResp.status}`);
                const uploadResult = await uploadResp.json();
                const uploadedName = uploadResult.subfolder
                    ? `${uploadResult.subfolder}/${uploadResult.name}`
                    : uploadResult.name;

                // Pick an installed loader that preserves the asset's media type.
                const regTypes = LiteGraph.registered_node_types || {};
                const loader = resolveAssetLoader(asset.asset_type, regTypes);

                if (!loader) {
                    console.warn("[Sonder] No suitable node type for:", asset.asset_type);
                    return;
                }
                const { nodeType, widgetName } = loader;

                // Create node at drop position on the graph
                const graphCanvas = app.canvas;
                const pos = graphCanvas.convertEventToCanvasOffset(e);
                const node = LiteGraph.createNode(nodeType);
                if (!node) {
                    console.warn("[Sonder] Could not create node:", nodeType);
                    return;
                }
                node.pos = [pos[0], pos[1]];
                app.graph.add(node);

                // Mirror ComfyUI's native upload path: add the nested input path
                // to the combo before assigning it so Nodes 2.0 accepts and
                // displays it as an imported asset.
                if (!assignUploadedAsset(node, widgetName, uploadedName)) {
                    console.warn("[Sonder] Loader is missing its file widget:", nodeType, widgetName);
                }
            } catch (err) {
                console.warn("[Sonder] ComfyUI graph drop failed:", err);
            }
        }, false); // bubble phase — timeline canvas stopPropagation prevents this from firing for timeline drops
    },
});
