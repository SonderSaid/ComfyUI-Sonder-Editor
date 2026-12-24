const { api } = window.comfyAPI.api;

import {
    DEFAULT_EDITOR_SETTINGS,
    GALLERY_SCOPE_OPTIONS,
    GALLERY_SORT_OPTIONS,
    GALLERY_TAB_OPTIONS,
    GALLERY_VIEW_OPTIONS,
    getEditorSettings,
    onlyRunCardChanged,
    migrateLegacyGalleryProjectPrefs,
    subscribeEditorSettings,
    updateEditorSettings,
    VALID_END_OF_MEDIA,
} from "./editor_settings.js";
import { register as registerKeyboardConsumer, PRIORITY as KEY_PRIORITY, PRESERVE_DEFAULT } from "./keyboard_ownership.js";
import { resolveEffectiveStreamingMode } from "./media_streaming.js";
import { mediaFailedToDecode } from "./media_preview_support.js";
import { blockedState, changedAssetIds, displayVideoSource, proxyStore } from "./media_display_source.js";
import { confirmDecodeFailure, proxyFileUrl, reportDecodeFailure } from "./proxy_client.js";
import { notifyError, notifyInfo, notifySuccess, notifyWarning } from "./editor_notifications.js";
import {
    cancelAutomaticThumbnailRepairs,
    enqueueAutomaticThumbnailRepair,
    isThumbnailRepairCandidate,
    subscribeThumbnailRepairs,
} from "./thumbnail_repair_manager.js";
import {
    controlsSuppliedLookup,
    formatTrackedValue,
    renderTrackedSectionBody,
    renderTrackedFieldBody,
    trackedFieldMatchForEntry,
    trackedSearchLines,
    TRACKED_RENDERERS,
} from "./tracked_metadata_renderers.js";
import {
    CHROME_SCROLLBAR_CLASS,
    EDITOR_CHROME as CHROME,
    FONT,
    THEME,
    chromeScrollbarCss,
    installChromeScrollbarStyles,
    setButtonDisabled,
    statusPillCss,
} from "./editor_theme.js";
import {
    inspectHelpRows, inspectOverlayPolicy, isComparableOverlayItem, nextPlayableOverlayItem, planCompareRemoval,
    resolveCompareSlots, resolveInspectOverlayScope,
} from "./inspect_overlay_scope.js";
import { createOutputTextCache, decodeTextBytes, fetchTextFile, isTextArtifact, textCutNote } from "./output_text.js";
import { mountOutputText, selectPaneText } from "./output_pane_text.js";
import { keepFocusOnPointer } from "./editor_toast_view.js";
import { mountMediaScrubBar } from "./media_scrub_bar.js";
import { attachZoomPan as attachZoomPanCore } from "./media_zoom_pan.js";
import { openContextMenu } from "./editor_context_menu.js";
import { cancelProjectAssetDetails, requestProjectAssetDetails } from "./asset_refresh_coordinator.js";
import {
    assetNeedsDetail, createDetailLoader, createSearchProjection, searchValueFromProvenance,
} from "./asset_provenance_details.js";
import { createSearchSettle, isSearchApplyKey } from "./gallery_search_settle.js";
import {
    lineMatchesWords, normalizeSearchLine, parseGallerySearch, queryDemand, queryIsStrict, strongestDemand,
} from "./gallery_search_query.js";
import {
    rememberControlsFullText, resolveTrackedFieldCopy, resolvePowerLoraRowCopies, resolvePowerLoraNamesCopy,
    trackedFieldDisplayText,
} from "./gallery_copy_values.js";

const DEFAULT_SORT_MODE = DEFAULT_EDITOR_SETTINGS.gallery.sortMode;
const DEFAULT_GALLERY_TAB = DEFAULT_EDITOR_SETTINGS.gallery.activeTab;
const DEFAULT_GALLERY_SCOPE = DEFAULT_EDITOR_SETTINGS.gallery.scopeMode;
const DEFAULT_GALLERY_VIEW = DEFAULT_EDITOR_SETTINGS.gallery.viewMode;
const DEFAULT_INSPECTOR_SETTINGS = DEFAULT_EDITOR_SETTINGS.inspector;
const ROOT_FOLDER_COLLAPSE_KEY = "__sonder_root__";
const TRASH_FOLDER_COLLAPSE_KEY = "__sonder_trash__";
const SORT_OPTIONS = GALLERY_SORT_OPTIONS;
const TAB_OPTIONS = GALLERY_TAB_OPTIONS;
const SCOPE_OPTIONS = GALLERY_SCOPE_OPTIONS;
const VIEW_OPTIONS = GALLERY_VIEW_OPTIONS;
const VALID_TAB_VALUES = new Set(TAB_OPTIONS.map((entry) => entry.value));
const VALID_SCOPE_VALUES = new Set(SCOPE_OPTIONS.map((entry) => entry.value));
const VALID_VIEW_VALUES = new Set(VIEW_OPTIONS.map((entry) => entry.value));
const COMPARE_SORT_OPTIONS = GALLERY_SORT_OPTIONS.filter((entry) => entry.value !== "type");
const AUDIO_DUCK_VOLUME = Math.pow(10, -3 / 20);
const LIST_NAV_KEYS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);
const OVERLAY_MEDIA_CACHE_LIMIT = 8;
// The favorite star's amber, on every surface that shows one: the row and
// toolbar buttons, the compare canvas stars, the compare list marks and the
// timeline (editor_timeline_canvas.js). The theme token owns the value; the
// maintainer kept the pending amber when compare gained stars.
const FAVORITE_STAR_COLOR = THEME.favoriteStar;
// How long an Inspect star ignores clicks after an elimination put a new asset
// under it (a compare side, or the single view moving on): the second click of
// a double-click would land on the newcomer. Windows' default double-click time.
const OVERLAY_REPLACED_CLICK_GUARD_MS = 500;
// A View pane's video the browser can't play: no still, proxy or asset to point at.
const EXTERNAL_UNPLAYABLE = "Can't play this video here.";
const THUMBNAIL_SIZE_CONFIG = {
    small: { thumbWidth: 60, thumbHeight: 44, gap: 6, padding: 5, nameFont: 10, metaFont: 9 },
    medium: { thumbWidth: 72, thumbHeight: 54, gap: 8, padding: 6, nameFont: 11, metaFont: 10 },
    large: { thumbWidth: 88, thumbHeight: 66, gap: 10, padding: 8, nameFont: 12, metaFont: 10 },
};

export const INSPECT_OVERLAY_SHORTCUTS = Object.freeze([
    ["ArrowLeft / ArrowRight", "Video: step 1 frame back / forward · Image/Audio/Text: previous / next asset"],
    ["Shift + ArrowLeft / ArrowRight", "Video: step 10 frames back / forward"],
    ["Ctrl + ArrowLeft / ArrowRight", "Video: step 1 second back / forward"],
    ["ArrowUp / ArrowDown", "Previous / next asset (compare: cycle the active A/B side)"],
    ["Space", "Play / Pause"],
    ["Right-drag video", "Scrub from current playhead"],
    ["1 / 2 / 3 / 0", "Monitor A / B / Both / Mute in audio compare"],
    ["Shift hold", "Temporarily flip A/B monitor in audio compare"],
    ["C", "Toggle Compare"],
    ["S", "Favorite / Unfavorite (Compare: the ↑/↓ side)"],
    ["Delete", "Move asset to Trash"],
    ["Ctrl/Cmd + A", "Text: select all of it (PageUp / PageDown / Home / End scroll it)"],
    ["F / 0", "Fit (images and video)"],
    ["+ / -", "Zoom (images and video)"],
    ["Wheel", "Zoom / waveform zoom"],
    ["Esc", "Close overlay"],
]);

function style(el, cssText) {
    el.style.cssText = cssText;
    return el;
}

function chromeScroller(el) {
    if (!el?.classList) return el;
    installChromeScrollbarStyles(el.ownerDocument);
    el.classList.add(CHROME_SCROLLBAR_CLASS);
    return el;
}

function inputChromeCss({ minWidth = "0", padding = "6px 8px" } = {}) {
    return `background:${CHROME.panel};border:1px solid ${CHROME.border};border-radius:6px;color:${CHROME.text};padding:${padding};font-size:11px;min-width:${minWidth};box-shadow:inset 0 1px 0 rgba(255,255,255,0.03);`;
}

function actionButtonPalette(variant = "primary") {
    const variants = {
        primary: {
            base: { border: CHROME.accentBorder, background: CHROME.accentSoft, color: CHROME.text },
            hover: { border: CHROME.accentHi, background: CHROME.accentSoftHover, color: CHROME.text },
            pressed: { border: CHROME.accentHi, background: CHROME.accent, color: CHROME.bg },
        },
        subtle: {
            base: { border: CHROME.border, background: CHROME.panelRaised, color: CHROME.textDim },
            hover: { border: CHROME.borderStrong, background: CHROME.panelRaisedHover, color: CHROME.text },
            pressed: { border: CHROME.accentBorder, background: CHROME.sceneBtnActive, color: CHROME.text },
        },
        active: {
            base: { border: CHROME.accentHi, background: CHROME.accent, color: CHROME.bg },
            hover: { border: CHROME.accentHi, background: THEME.accentHi, color: THEME.bg0 },
            pressed: { border: CHROME.accentBorder, background: THEME.accentLo, color: THEME.fg0 },
        },
        danger: {
            base: { border: CHROME.dangerBorder, background: CHROME.dangerSoft, color: CHROME.dangerText },
            hover: { border: THEME.statusFailed, background: `${THEME.statusFailed}33`, color: CHROME.text },
            pressed: { border: THEME.statusFailed, background: `${THEME.statusFailed}44`, color: CHROME.text },
        },
        success: {
            base: { border: `${THEME.statusRunning}88`, background: `${THEME.statusRunning}22`, color: CHROME.text },
            hover: { border: THEME.statusRunning, background: `${THEME.statusRunning}33`, color: CHROME.text },
            pressed: { border: THEME.statusRunning, background: `${THEME.statusRunning}44`, color: CHROME.text },
        },
    };
    return variants[variant] || variants.primary;
}

function actionButtonCss(variant = "primary", extraCss = "") {
    const base = actionButtonPalette(variant).base;
    return `appearance:none;padding:6px 10px;border-radius:6px;border:1px solid ${base.border};background:${base.background};color:${base.color};cursor:pointer;font-size:11px;font-weight:600;box-shadow:inset 0 1px 0 rgba(255,255,255,0.04);transition:background 140ms ease,border-color 140ms ease,color 140ms ease,opacity 140ms ease;${extraCss}`;
}

function applyActionButtonState(btn, state = "base") {
    if (!btn?.style) return;
    const palette = actionButtonPalette(btn.dataset.sonderActionVariant || "primary");
    const colors = palette[btn.disabled ? "base" : state] || palette.base;
    btn.dataset.sonderActionState = btn.disabled ? "base" : state;
    btn.style.background = colors.background;
    btn.style.borderColor = colors.border;
    btn.style.color = colors.color;
    btn.style.cursor = btn.disabled ? "default" : "pointer";
}

function bindActionButtonFeedback(btn) {
    if (!btn || btn._sonderActionFeedbackBound) return btn;
    btn._sonderActionFeedbackBound = true;
    btn.addEventListener("mouseenter", () => {
        btn.dataset.sonderActionHover = "1";
        applyActionButtonState(btn, "hover");
    });
    btn.addEventListener("mouseleave", () => {
        btn.dataset.sonderActionHover = "0";
        applyActionButtonState(btn, "base");
    });
    btn.addEventListener("mousedown", () => {
        applyActionButtonState(btn, "pressed");
    });
    btn.addEventListener("mouseup", () => {
        applyActionButtonState(btn, btn.dataset.sonderActionHover === "1" ? "hover" : "base");
    });
    btn.addEventListener("focus", () => {
        btn.style.outline = `1px solid ${THEME.accent}`;
        btn.style.outlineOffset = "1px";
    });
    btn.addEventListener("blur", () => {
        btn.style.outline = "none";
        applyActionButtonState(btn, "base");
    });
    return btn;
}

function setActionButtonVariant(btn, variant = "primary", extraCss = "") {
    if (!btn?.style) return btn;
    btn.dataset.sonderActionVariant = variant;
    btn.style.cssText = actionButtonCss(variant, extraCss);
    bindActionButtonFeedback(btn);
    applyActionButtonState(btn, btn.dataset.sonderActionHover === "1" ? "hover" : "base");
    return btn;
}

function galleryStatusPill(text, state = "idle") {
    const pill = style(document.createElement("div"), `
        ${statusPillCss({ state, padding: "3px 6px" })}
        font-size:9px;
        font-weight:700;
        text-transform:uppercase;
        letter-spacing:0.05em;
        white-space:nowrap;
    `);
    const dot = style(document.createElement("span"), `
        width:6px;
        height:6px;
        border-radius:999px;
        background:var(--sonder-status-color);
        flex:0 0 auto;
    `);
    const label = document.createElement("span");
    label.textContent = text;
    pill.append(dot, label);
    return pill;
}

function menuChromeCss(minWidth = 160) {
    return `
        position: fixed; z-index: 10000;
        background: ${CHROME.panelRaised};
        border: 1px solid ${CHROME.borderStrong};
        border-radius: 8px;
        box-shadow: 0 12px 28px rgba(0,0,0,0.42);
        min-width: ${minWidth}px;
        padding: 6px 0;
        font-size: 11px;
    `;
}

function normalizeFolderName(folder) {
    return String(folder || "")
        .replace(/\\/g, "/")
        .split("/")
        .map((part) => part.trim())
        .filter(Boolean)
        .join("/");
}

function projectIdFromDir(projectDir) {
    return projectDir ? projectDir.split(/[/\\]/).pop() : "";
}

function buildAssetViewUrl(projectDir, sourcePath) {
    if (!projectDir || !sourcePath) return "";
    const dirName = projectIdFromDir(projectDir);
    const fileName = sourcePath.split(/[/\\]/).pop();
    const subPath = sourcePath.split(/[/\\]/).slice(0, -1).join("/");
    const subfolder = `sonder-projects/${dirName}/${subPath}`;
    return api.apiURL(`/view?filename=${encodeURIComponent(fileName)}&subfolder=${encodeURIComponent(subfolder)}&type=output`);
}

function buildThumbnailUrl(projectDir, assetId) {
    return api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/thumbnail/${assetId}`);
}

function buildWaveformUrl(projectDir, assetId) {
    return api.apiURL(`/sonder-editor/project/${projectIdFromDir(projectDir)}/waveform/${assetId}`);
}

// Active in-page asset drag. Browsers block dataTransfer.getData() during
// dragover, so same-page drop targets (the timeline) read the dragged asset
// from here to draw type-aware landing feedback. Cleared on dragend.
let _activeDragAsset = null;
export function getActiveDragAsset() {
    return _activeDragAsset;
}

// mode "blob" (default) keeps the legacy whole-file download; "direct" assigns
// the streaming URL straight to the element (seeking rides HTTP Range).
// Callers opt into direct explicitly — surfaces never inherit another
// surface's streaming decision.
export function loadMediaAsBlob(url, mediaEl, { mode = "blob" } = {}) {
    if (!url || !mediaEl) return { cleanup: () => {} };
    if (mode === "direct") {
        mediaEl.src = url;
        return { cleanup: () => {} };
    }
    let blobUrl = null;
    let aborted = false;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    fetch(url, controller ? { signal: controller.signal } : undefined)
        .then((resp) => {
            // An error body must not become a blob the element then fails to decode.
            if (!resp.ok) throw new Error(`media fetch failed: ${resp.status}`);
            return resp.blob();
        })
        .then((blob) => {
            if (aborted) return;
            blobUrl = URL.createObjectURL(blob);
            mediaEl.src = blobUrl;
        })
        .catch((error) => {
            if (error?.name === "AbortError") return;
            if (!aborted) mediaEl.src = url;
        });
    return {
        cleanup() {
            aborted = true;
            try { controller?.abort?.(); } catch (_) { /* abort is best-effort */ }
            if (blobUrl) { URL.revokeObjectURL(blobUrl); blobUrl = null; }
        },
    };
}

const OVERLAY_CAPTURE_KEYS = new Set([
    "Escape",
    " ",
    "Spacebar",
    "ArrowLeft",
    "ArrowRight",
    "ArrowUp",
    "ArrowDown",
    "Home",
    "End",
    "Delete",
    "Backspace",
    "?",
    "=",
    "+",
    "-",
    "_",
    "0",
    "1",
    "2",
    "3",
    "a",
    "A",
    "c",
    "C",
    "f",
    "F",
    "i",
    "I",
    "o",
    "O",
    "s",
    "S",
    "t",
    "T",
    "x",
    "X",
]);

function shouldCaptureOverlayShortcut(event) {
    const key = event?.key;
    if (!key) return false;
    if ((event.ctrlKey || event.metaKey) && (key === "z" || key === "Z" || key === "y" || key === "Y")) {
        return true;
    }
    return OVERLAY_CAPTURE_KEYS.has(key);
}

function assetKindLabel(type) {
    if (type === "video") return "Video";
    if (type === "image") return "Image";
    if (type === "audio") return "Audio";
    if (type === "artifact") return "Artifact";
    return "Asset";
}

function assetFallbackGlyph(type) {
    if (type === "video") return "V";
    if (type === "image") return "I";
    if (type === "audio") return "A";
    if (type === "artifact") return "R";
    return "A";
}

function assetDisplayName(asset) {
    return asset?.name || asset?.path?.split(/[/\\]/).pop() || "Untitled";
}

function assetIsMissing(asset) {
    return !!asset?.missing;
}

function isTrashed(asset) {
    return !!asset?.trashed_at;
}

function formatResolution(asset) {
    return asset?.width && asset?.height ? `${asset.width}x${asset.height}` : "-";
}

function formatDuration(asset) {
    if (Number.isFinite(asset?.frame_count) && asset.frame_count > 0) return `${asset.frame_count}f`;
    if (Number.isFinite(asset?.duration_sec) && asset.duration_sec > 0) {
        return `${asset.duration_sec.toFixed(2)}s`;
    }
    return "-";
}

function formatBytes(value) {
    const size = Number(value);
    if (!Number.isFinite(size) || size < 0) return "-";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let amount = size;
    let unitIndex = 0;
    while (amount >= 1024 && unitIndex < units.length - 1) {
        amount /= 1024;
        unitIndex += 1;
    }
    if (unitIndex === 0) return `${Math.round(amount)} B`;
    return `${amount.toFixed(amount < 10 ? 1 : 0)} ${units[unitIndex]}`;
}

function formatAssetSizeOnDisk(asset) {
    const size = Number(asset?.size_bytes);
    return Number.isFinite(size) && size > 0 ? formatBytes(size) : "—";
}

function formatDate(value) {
    if (!value) return "-";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function formatClockTime(seconds) {
    const safeSeconds = Math.max(0, Number(seconds) || 0);
    const totalSeconds = Math.floor(safeSeconds);
    const mins = Math.floor(totalSeconds / 60);
    const secs = totalSeconds % 60;
    return `${mins}:${String(secs).padStart(2, "0")}`;
}

// Scrub readout: clock time plus a discrete frame counter when fps is known (video). The
// total-frame count is derived from the same fps + media duration so the current frame can
// never read past the total. Audio / fps-less media show clock time only.
function formatScrubLabel(currentSeconds, totalSeconds, fps) {
    const clock = `${formatClockTime(currentSeconds)} / ${formatClockTime(totalSeconds)}`;
    const safeFps = Number(fps) || 0;
    if (safeFps <= 0 || !(Number(totalSeconds) > 0)) return clock;
    const totalFrames = Math.max(1, Math.round(Number(totalSeconds) * safeFps));
    const currentFrame = clamp(Math.round(Number(currentSeconds) * safeFps), 0, totalFrames);
    return `${clock} · f${currentFrame}/${totalFrames}`;
}

function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
}

function thumbnailSizeConfig(size) {
    return THUMBNAIL_SIZE_CONFIG[size] || THUMBNAIL_SIZE_CONFIG[DEFAULT_EDITOR_SETTINGS.gallery.thumbnailSize];
}

function normalizeGalleryTab(value) {
    return VALID_TAB_VALUES.has(value) ? value : DEFAULT_GALLERY_TAB;
}

function normalizeGalleryScope(value) {
    return VALID_SCOPE_VALUES.has(value) ? value : DEFAULT_GALLERY_SCOPE;
}

function normalizeGalleryView(value) {
    return VALID_VIEW_VALUES.has(value) ? value : DEFAULT_GALLERY_VIEW;
}

function normalizeAssetIdSet(value) {
    if (value instanceof Set) {
        return new Set(Array.from(value).map((entry) => String(entry || "")).filter(Boolean));
    }
    if (Array.isArray(value)) {
        return new Set(value.map((entry) => String(entry || "")).filter(Boolean));
    }
    if (value && typeof value === "object") {
        return new Set(Object.keys(value).filter((key) => value[key]).map((entry) => String(entry || "")));
    }
    return new Set();
}

function sameAssetIdSet(a, b) {
    if (!(a instanceof Set) || !(b instanceof Set) || a.size !== b.size) return false;
    for (const id of a) {
        if (!b.has(id)) return false;
    }
    return true;
}

// The cell formatter is the renderers' (`formatTrackedValue`): search lines read it too.
function formatGenerationValue(value) {
    return formatTrackedValue(value);
}

function assetExtension(asset) {
    const path = String(asset?.path || "");
    const match = path.match(/\.([^.\\/]+)$/);
    return match ? match[1].toLowerCase() : "";
}

function editorExportFor(asset) {
    const value = asset?.generation_params?.editor_export;
    return value && typeof value === "object" ? value : {};
}

function embeddedWorkflowFlag(asset) {
    if (asset?.generation_summary) {
        const flag = asset.generation_summary.has_embedded_workflow;
        return typeof flag === "boolean" ? flag : null;
    }
    const value = editorExportFor(asset).has_embedded_workflow;
    return typeof value === "boolean" ? value : null;
}

function workflowStatusLabel(asset) {
    const flag = embeddedWorkflowFlag(asset);
    if (flag === true) return "Embedded";
    if (flag === false) return "Not embedded";
    return "Unknown";
}

function workflowStatusMeta(asset) {
    const flag = embeddedWorkflowFlag(asset);
    if (flag === true) return "workflow";
    if (flag === false) return "no workflow";
    return "";
}

function parseAssetSearchQuery(rawQuery) {
    // Search runs the parsed query over every listed asset, several times a
    // render, so a query is parsed once per string. Callers only read the result.
    const key = String(rawQuery || "");
    let parsed = parsedSearchQueries.get(key);
    if (!parsed) {
        parsed = parseAssetSearchQueryText(key);
        if (parsedSearchQueries.size >= PARSED_SEARCH_QUERY_LIMIT) {
            parsedSearchQueries.delete(parsedSearchQueries.keys().next().value);
        }
        parsedSearchQueries.set(key, parsed);
    }
    return parsed;
}

// The search box's tooltip (main and Compare): the grammar the placeholder leaves out.
const SEARCH_HELP = "Plain words search names, plus LoRA, model and sampler names.\n"
    + "any: words: one field holds them all (prompts included); each any: starts another clause.\n"
    + "kind:, ext: filter by artifact kind or extension; tracked:, field: by tracked metadata.";
const EMPTY_SEARCH_VALUE = Object.freeze({ tracked: null, sources: Object.freeze([]) });
const parsedSearchQueries = new Map();
const PARSED_SEARCH_QUERY_LIMIT = 8;

// The grammar lives in `gallery_search_query.js`, shared by every search box.
function parseAssetSearchQueryText(rawQuery) {
    return parseGallerySearch(rawQuery);
}

// The one authority for which `tracked_metadata` values count as entries. The search
// route deliberately returns the raw value so this filter is never mirrored server-side.
// Memoized by the stored value's identity: search runs the matchers over every listed
// asset several times per render, and details are never mutated in place once held.
const trackedEntriesMemo = new WeakMap();
const trackedBlobMemo = new WeakMap();

function trackedEntriesFromValue(value) {
    if (!Array.isArray(value)) return [];
    let entries = trackedEntriesMemo.get(value);
    if (!entries) {
        entries = value.filter((entry) => entry && typeof entry === "object");
        trackedEntriesMemo.set(value, entries);
    }
    return entries;
}

function trackedEntriesFromParams(params) {
    const entries = trackedEntriesFromValue(params?.editor_export?.tracked_metadata);
    // Controls at run keeps its full text beside the section, on the asset:
    // every Copy and cell of these entries resolves through it.
    rememberControlsFullText(entries, params);
    return entries;
}

function trackedMetadataBlob(entries) {
    const memo = trackedBlobMemo.get(entries);
    if (memo !== undefined) return memo;
    const blob = entries.map((entry) => {
        try {
            return JSON.stringify({
                label: entry.label || "",
                raw_widget_text: entry.raw_widget_text || "",
                fields: entry.fields || {},
            });
        } catch {
            return `${entry.label || ""} ${entry.raw_widget_text || ""}`;
        }
    }).join(" ").toLowerCase();
    trackedBlobMemo.set(entries, blob);
    return blob;
}

function trackedFieldMatches(entries, name, value, raw = undefined) {
    for (const entry of entries) {
        const registryDecision = trackedFieldMatchForEntry(entry, name, value, raw);
        if (registryDecision === true) return true;
        if (registryDecision === false) continue; // registered matcher had a definitive "no" for this entry
        const fields = entry.fields && typeof entry.fields === "object" ? entry.fields : {};
        for (const [fieldName, fieldValue] of Object.entries(fields)) {
            if (String(fieldName).toLowerCase() !== name) continue;
            if (formatGenerationValue(fieldValue).toLowerCase().includes(value)) return true;
        }
    }
    return false;
}

function canOpenWorkflowFor(asset) {
    const flag = embeddedWorkflowFlag(asset);
    if (flag === true) return true;
    // Recorded as not embedded (a Sonder App take carries no UI workflow).
    if (flag === false) return false;
    return new Set(["png", "mp4", "m4v", "mov", "mkv"]).has(assetExtension(asset));
}

// Asked when the menu opens: the host must have a handler (only the ComfyUI
// page installs one) and the take must be able to carry a workflow.
export function sourceWorkflowMenuDisabled(options, asset) {
    return !options?.onOpenSourceWorkflow
        || options.canOpenSourceWorkflow?.() === false
        || !canOpenWorkflowFor(asset);
}

function compareStrings(a, b) {
    return String(a || "").localeCompare(String(b || ""), undefined, { sensitivity: "base", numeric: true });
}

function folderCollapseKey(folderName) {
    const normalized = normalizeFolderName(folderName);
    return normalized || ROOT_FOLDER_COLLAPSE_KEY;
}

function assetImportedAt(asset) {
    const value = Date.parse(asset?.imported_at || "");
    return Number.isFinite(value) ? value : 0;
}

function assetDurationSortValue(asset) {
    if (Number.isFinite(asset?.frame_count) && asset.frame_count > 0) return asset.frame_count;
    if (Number.isFinite(asset?.duration_sec) && asset.duration_sec > 0) return asset.duration_sec;
    return 0;
}

function assetResolutionSortValue(asset) {
    const width = Number(asset?.width) || 0;
    const height = Number(asset?.height) || 0;
    return width * height;
}

function safeStorageGet(key) {
    try {
        return localStorage.getItem(key);
    } catch {
        return null;
    }
}

function safeStorageSet(key, value) {
    try {
        localStorage.setItem(key, value);
    } catch {
        // Ignore unavailable storage.
    }
}

function readStoredJson(key, fallback) {
    const raw = safeStorageGet(key);
    if (!raw) return fallback;
    try {
        return JSON.parse(raw);
    } catch {
        return fallback;
    }
}

async function readDroppedDirectoryFiles(dirEntry) {
    return await new Promise((resolve, reject) => {
        const reader = dirEntry.createReader();
        const entries = [];
        const readNext = () => {
            reader.readEntries((batch) => {
                if (!batch.length) {
                    Promise.all(entries.map((entry) => new Promise((fileResolve) => {
                        if (!entry?.isFile) {
                            fileResolve(null);
                            return;
                        }
                        entry.file((file) => fileResolve(file), () => fileResolve(null));
                    })))
                        .then((files) => resolve(files.filter(Boolean)))
                        .catch(reject);
                    return;
                }
                entries.push(...batch);
                readNext();
            }, reject);
        };
        readNext();
    });
}

async function collectDroppedFiles(dataTransfer) {
    const items = Array.from(dataTransfer?.items || []);
    const collected = [];
    let usedEntries = false;
    for (const item of items) {
        const entry = typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null;
        if (entry?.isDirectory) {
            usedEntries = true;
            const files = await readDroppedDirectoryFiles(entry);
            for (const file of files) {
                collected.push({ file, folder: normalizeFolderName(entry.name || "") });
            }
        } else if (entry?.isFile) {
            const file = item.getAsFile?.();
            if (file) {
                usedEntries = true;
                collected.push({ file, folder: "" });
            }
        }
    }
    if (usedEntries) return collected;
    return Array.from(dataTransfer?.files || []).map((file) => ({ file, folder: "" }));
}

function dataTransferHasType(dataTransfer, type) {
    const types = dataTransfer?.types;
    if (!types || !type) return false;
    if (typeof types.includes === "function") return types.includes(type);
    if (typeof types.contains === "function") return types.contains(type);
    return Array.from(types).includes(type);
}

// Distinguishes gallery instances that share a host owner id in detail-lane ownership.
let galleryInstanceSequence = 0;

function makeSectionTitle(label) {
    const title = style(document.createElement("div"), `color:#a9b8c4;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;`);
    title.textContent = label;
    return title;
}

// What an explicit Refresh's failure says, keyed by what the error is, never
// by echoing its message (durable rule: notify*(error?.message || …)). The one
// exception is unreadable storage, whose curated server sentence is the
// authority Import already shows. The raw text rides along as `detail`.
export function refreshFailureMessage(error) {
    const code = error?.code || error?.payload?.code || "";
    if (code === "project_storage_unreadable") {
        const curated = error?.payload?.error || error?.payload?.message;
        if (typeof curated === "string" && curated.trim()) return curated;
    }
    if (code === "project_version_conflict") {
        return "The project changed while assets were refreshing. Try again.";
    }
    if (error?.status === 404) {
        return "This project could not be found. Reopen it, then try Refresh again.";
    }
    if (!Number.isInteger(error?.status)) {
        return "Couldn't refresh assets — ComfyUI didn't answer. The list shown is the last one loaded.";
    }
    return "Couldn't refresh assets. The list shown is the last one loaded.";
}

// A row's hover hint names where a drag of it lands. The drop target is a host
// fact (`options.dropTarget`): the canvas card's drags reach the ComfyUI graph,
// while fullscreen, Mount in Tab and the Sonder App drop onto the timeline,
// which routes images to guide frames and video/audio to matching lanes.
export function assetRowDragHint(asset, { manageMode = false, dropTarget = "graph" } = {}) {
    if (manageMode) return "Click to inspect. Drag onto a folder header to move assets.";
    const type = asset?.asset_type;
    if (dropTarget === "timeline") {
        if (type === "artifact") return "Click to inspect. Artifacts can't be placed on the timeline.";
        if (type === "image") return "Click to inspect. Drag onto the timeline to add a guide frame.";
        return "Click to inspect. Drop on a matching lane, or on the ruler to create a new lane.";
    }
    if (type === "artifact") return "Click to inspect. Artifacts can't be dropped on the graph.";
    return "Click to inspect. Drag onto the graph to create a loader node.";
}

export function mountSharedAssetGallery(container, options = {}) {
    let dataProjectDir = null;
    // List snapshot version from the host: which list this gallery shows, independent of
    // the project version any other response may have advanced.
    let dataListVersion = "";
    // Provenance details and the tracked-search projection are ephemeral per-instance
    // data, resolved through these two objects and never attached to lean list records.
    const detailOwnerBase = `${options.ownerId || "sonder-gallery"}#${++galleryInstanceSequence}`;
    const detailLoader = createDetailLoader({
        ownerId: `${detailOwnerBase}:details`,
        requestDetails: requestProjectAssetDetails,
        cancelDetails: cancelProjectAssetDetails,
        requestListRefresh: (request) => options.onRequestAssetListRefresh?.(request),
        onChange: (assetIds) => handleDetailArrivals(assetIds),
        settings: getEditorSettings().gallery || {},
    });
    const searchProjection = createSearchProjection({
        ownerId: `${detailOwnerBase}:search`,
        requestDetails: requestProjectAssetDetails,
        cancelDetails: cancelProjectAssetDetails,
        requestListRefresh: (request) => options.onRequestAssetListRefresh?.(request),
        onChange: () => handleSearchProjectionChange(),
        peekDetail: (assetId, revision) => detailLoader.peek(assetId, revision),
    });

    // What a timeline drop receives. A take restores from the provenance this
    // gallery already holds at the listed revision, so dropping a take the user
    // has looked at needs no read; otherwise the timeline asks for it.
    function assetDragPayload(asset) {
        const revision = asset?.provenance_revision || "";
        const params = asset?.has_provenance && revision
            ? detailLoader.peek(asset.asset_id, revision) : undefined;
        return JSON.stringify({
            ...asset,
            _projectDir: projectIdFromDir(currentProjectDir()),
            ...(params ? { _provenance: { revision, params } } : {}),
        });
    }

    function detailProjectId() {
        return projectIdFromDir(currentProjectDir()) || "";
    }

    // Full provenance for one asset: {status: ready|loading|error, params, message}.
    function assetDetail(asset) {
        return detailLoader.resolve(asset);
    }

    function trackedEntriesFor(asset) {
        const detail = assetDetail(asset);
        return detail.status === "ready" ? trackedEntriesFromParams(detail.params) : [];
    }

    // Search reads the projection, never the detail cache. An asset that needs no fetch
    // (no provenance, or a record already carrying it) answers from itself.
    function searchEntriesFor(asset) {
        const value = searchProjection.valueFor(asset);
        if (value !== undefined) return trackedEntriesFromValue(value.tracked);
        const params = asset?.generation_params;
        return params && typeof params === "object" ? trackedEntriesFromParams(params) : [];
    }

    // `{ tracked, sources }` for an asset: the projection's, or built from a record
    // that carries its own provenance (never in the projection), memoized by its
    // params; undefined while not adopted.
    const inlineSearchValues = new WeakMap();
    function searchValueFor(asset) {
        const value = searchProjection.valueFor(asset);
        if (value !== undefined) return value;
        const params = asset?.generation_params;
        if (params && typeof params === "object") {
            let inline = inlineSearchValues.get(params);
            if (!inline) {
                inline = searchValueFromProvenance(params);
                inlineSearchValues.set(params, inline);
            }
            return inline;
        }
        return assetNeedsDetail(asset) ? undefined : EMPTY_SEARCH_VALUE;
    }

    // What `any:` and plain words search, per search value: every line normalized
    // once (a prompt shared by many takes is one normalized line), plus the short
    // lines plain words read.
    const searchLineMemo = new WeakMap();
    function searchLinesFor(asset) {
        const value = searchValueFor(asset);
        if (value === undefined) return null;
        let lines = searchLineMemo.get(value);
        if (!lines) {
            const all = trackedSearchLines(trackedEntriesFromValue(value.tracked), value.sources)
                .map((line) => ({ norm: normalizeSearchLine(line.text), short: line.short, value: line.value }));
            // Plain words read a short line's value alone (a LoRA's name, a sampler's),
            // never its labels, keys or on/off: `clip` or `on` must not list every take.
            lines = {
                all: all.map((line) => line.norm),
                short: all.filter((line) => line.short).map((line) => normalizeSearchLine(line.value ?? "")),
            };
            searchLineMemo.set(value, lines);
        }
        return lines;
    }

    // The strongest demand on the projection across every search showing: the main
    // search and, while Compare shows them, both pickers. Every `ensure` passes it,
    // so a list change never starts a build below what some surface still asks.
    function projectionDemand() {
        const overlay = state.overlayState;
        const demands = [queryDemand(parseAssetSearchQuery(state.query))];
        if (overlay.open && overlay.compareMode) {
            demands.push(...[overlay.comparePickerQuery, overlay.comparePickerQueryB]
                .map((query) => queryDemand(parseAssetSearchQuery(query || ""))));
        }
        return strongestDemand(demands);
    }

    // Compare pickers hold their own queries; they count only while compare is showing them.
    function comparePickerHasProjectionDemand() {
        const overlay = state.overlayState;
        return !!(overlay.open && overlay.compareMode
            && [overlay.comparePickerQuery, overlay.comparePickerQueryB]
                .some((query) => queryDemand(parseAssetSearchQuery(query || ""))));
    }

    // Loading or error in place of results, in every view: a folders view would otherwise
    // show its empty folders, which reads as "nothing matched". A failed update shows its
    // error above the rows it keeps. With plain words only, a quieter line above the name
    // matches (`plain`): metadata matches join later.
    function renderMetadataSearchStatus(status, { plain = false } = {}) {
        const wrap = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:${plain ? "4px 10px" : "10px"};border-radius:6px;background:${plain ? "transparent" : THEME.bg2};color:${THEME.fg2};font-size:10px;`);
        const message = document.createElement("span");
        message.textContent = status === "error" ? searchProjection.message
            : plain ? "Also searching LoRA, model and sampler names…" : "Loading metadata for search…";
        wrap.appendChild(message);
        if (status === "error") {
            const retry = makeActionButton("subtle");
            retry.textContent = "Retry";
            retry.title = "Load metadata for search again";
            retry.addEventListener("click", () => searchProjection.retry());
            wrap.appendChild(retry);
        }
        return wrap;
    }

    // Starts or reuses the projection for a query that needs it; returns its status
    // ("ready" for one that needs none). It is ensured at the strongest demand of every
    // search showing, not this query's alone. Only a strict query's list waits for the
    // projection's first answer: plain words list name matches at once.
    function prepareMetadataSearch(query) {
        const own = queryDemand(query);
        if (!own) return "ready";
        return searchProjection.ensure({
            projectId: detailProjectId(), assets: data.assets, version: dataListVersion,
            priority: strongestDemand([own, projectionDemand()]),
        });
    }

    // The label over a list whose strict search shows its known matches while new files
    // are read. It lies outside the scroller, so the rows don't move for it, and takes no
    // clicks. Its host is positioned.
    function makeSearchUpdateNote() {
        const note = style(document.createElement("div"), `display:none;position:absolute;left:50%;bottom:8px;transform:translateX(-50%);z-index:4;pointer-events:none;padding:4px 10px;border-radius:6px;border:1px solid ${THEME.line2};background:${THEME.bg2};color:${THEME.fg1};font-size:10px;white-space:nowrap;`);
        note.textContent = "Also reading new files…";
        return note;
    }

    // The rows a search drew, to tell whether a finished read changes them.
    function searchRowsKey(...lists) {
        return lists.map((assets) => assets.map((asset) => asset.asset_id).join(" ")).join("|");
    }

    const NO_ROOT_MATCH = "No root assets match the current filter.";

    // A read that added no row (most landing takes don't match) only takes the label off:
    // drawing hundreds of rows again would change nothing. Any other change since that
    // paint drew the list itself.
    function searchUpdateChangedNothing() {
        if (!state.searchUpdateRowsKey || searchProjection.status !== "ready") return false;
        if (searchRowsKey(filteredAssets(), trashedAssets()) !== state.searchUpdateRowsKey) return false;
        state.searchUpdateRowsKey = "";
        searchUpdateNote.style.display = "none";
        if (state.searchUpdateRootLine) state.searchUpdateRootLine.textContent = NO_ROOT_MATCH;
        return true;
    }

    // The quiet line beside name matches while plain words' metadata loads or failed
    // (a query with strict terms has the full status, or the label over its known matches).
    function plainSearchStatusLine(query, status) {
        if (queryDemand(query) !== "background" || status === "ready" || status === "idle") return null;
        return renderMetadataSearchStatus(status, { plain: true });
    }

    const initialSettings = getEditorSettings();
    const initialInspectorSettings = initialSettings.inspector || DEFAULT_INSPECTOR_SETTINGS;
    const ownerId = typeof options.ownerId === "string" && options.ownerId
        ? options.ownerId
        : `sonder-gallery-${Math.random().toString(36).slice(2, 8)}`;
    const consumerId = (suffix) => `${ownerId}:${suffix}`;
    const thumbnailRepairOwnerBase = `${ownerId}:thumbnail-repair`;
    const thumbnailRepairOwners = new Set();
    let thumbnailRepairObserver = null;
    const state = {
        type: normalizeGalleryTab(initialSettings.gallery.activeTab),
        scopeMode: normalizeGalleryScope(initialSettings.gallery.scopeMode),
        viewMode: normalizeGalleryView(initialSettings.gallery.viewMode),
        query: "",
        selectedAssetId: "",
        selectedAssetIds: new Set(),
        selectionAnchorAssetId: "",
        focusedAssetId: "",
        allowAutoFocus: true,
        liveMedia: null,
        liveMediaCleanup: null,
        dropFolder: "",
        destroyed: false,
        collapsedFolders: new Set(),
        inspectorCollapsed: !!initialSettings.gallery.inspectorCollapsed,
        artifactInspectorExpanded: !!initialSettings.gallery.artifactInspectorExpanded,
        manageMode: false,
        sortMode: initialSettings.gallery.sortMode || DEFAULT_SORT_MODE,
        thumbnailSize: initialSettings.gallery.thumbnailSize || DEFAULT_EDITOR_SETTINGS.gallery.thumbnailSize,
        stickyFolderHeaders: initialSettings.gallery.stickyFolderHeaders !== false,
        currentSceneAssetIds: normalizeAssetIdSet(options.initialData?.currentSceneAssetIds),
        // The scene set the rows on screen were painted from, or null when
        // unknown. Only a completed full render() sets it; anything else may
        // only clear it. Any path that paints rows or scope membership from
        // the set either is a full render() or clears this, or
        // refreshCurrentScene() skips a repaint the screen needs.
        paintedSceneAssetIds: null,
        // The rows on screen (`searchRowsKey`) while a strict search shows them during an
        // update, else "".
        searchUpdateRowsKey: "",
        // Its "No root matches yet." line in Folders, if it drew one.
        searchUpdateRootLine: null,
        storageProjectId: "",
        contextMenuEl: null,
        contextMenuCleanup: null,
        showingUsagesFor: "",
        usageLoading: false,
        usageError: "",
        usageData: null,
        replaceAssetId: "",
        lastInteractedAt: 0,
        // Session-only tracked-metadata pins. Per-gallery-instance: dormant and fullscreen
        // each get their own; the inspect overlay shares the fullscreen instance's pins
        // because it lives inside the same gallery's state.
        inspectorPins: { sections: new Set(), fields: new Set() },
        // Hook stored when the inspect overlay mounts its metadata panel, so token toggles
        // can refresh just that panel without tearing the media element.
        overlayMetadataRefresh: null,
        detailMetadataRefresh: null,
        // Hook stored when the compare overlay mounts its A/B choosers, so compare-mode
        // metadata-cell L/R clicks can refresh both picker lists without tearing media.
        overlayCompareChoosersRefresh: null,
        // Hook stored when the compare stage mounts its A/B stars, so a favorite
        // change repaints them without reloading either side's media.
        overlayCompareFavoriteRefresh: null,
        // What the compare lists last drew (`compareListSignature`).
        overlayCompareListSignature: "",
        // Bumped each time Inspect opens, so a placement made for one viewing
        // is never undone into the next.
        overlaySession: 0,
        overlayState: {
            open: false,
            assetId: "",
            origin: "gallery",
            // What a View pane opened (`view_inspect_items.js`), or null for project
            // assets. Let go by clearExternalSession() only.
            external: null,
            externalOff: null,
            onExternalClosed: null,
            // The media elements on the stage showing an external item ({ id, el }),
            // and the hook that repaints its name, note and counter in place.
            externalMedia: [],
            externalRefresh: null,
            // { el, write }: writes its own words in place; false when it needs a rebuild.
            externalTextRefreshers: [],
            // Where the first render of an opened item starts ({ time, playing }).
            initialMediaState: null,
            // At end (Stop / Loop / Next), from the browser-local setting.
            endOfMedia: VALID_END_OF_MEDIA.has(initialInspectorSettings.endOfMedia) ? initialInspectorSettings.endOfMedia : "stop",
            // Play next: the item Inspect opened to play ({ session, signature }),
            // kept through rebuilds of that item until it plays or is refused.
            pendingAutoplay: null,
            // Applies the At end choice to the single view's live media.
            applyEndOfMedia: null,
            // Inspect's text stage: whether long lines wrap (browser-local), how the
            // stage on screen takes a change of it, and its text box (Ctrl/Cmd+A).
            textWrap: initialSettings?.inspector?.textWrap !== false,
            applyTextWrap: null,
            textBox: null,
            // The text item whose box last took the focus ("session:item").
            textFocusKey: "",
            // What had the focus when Inspect opened; it gets it back on close.
            returnFocus: null,
            // Where the text stage was scrolled, for a rebuild of the same item.
            textScroll: null,
            zoomLevel: 1,
            panX: 0,
            panY: 0,
            overlayEl: null,
            // The single-view <img> currently on screen, carried under the next render's.
            stageImage: null,
            // Each compare side's media on screen ({ A, B }: an <img>, or a <video>
            // on its current frame), carried under the next compare render's.
            compareStageMedia: null,
            cleanupFns: [],
            compareMode: false,
            showMetadata: false,
            compareLeftAssetId: "",
            compareRightAssetId: "",
            comparePickerQuery: "",
            comparePickerQueryB: "",
            // Each side's typed text while its search waits for a pause; null
            // when the box shows the applied query.
            comparePickerDraft: null,
            comparePickerDraftB: null,
            comparePickerSortMode: DEFAULT_SORT_MODE,
            // Per-panel scrollTop persistence so asset cycling / token toggles don't
            // jerk the metadata view back to the top. Cleared on overlay close.
            metadataScrollTopSingle: 0,
            metadataScrollTopA: 0,
            metadataScrollTopB: 0,
            // Per-side compare-chooser scrollTop, kept across the overlay rebuild that assignSlot/cycle triggers.
            compareChooserScrollA: 0,
            compareChooserScrollB: 0,
            compareLayout: initialInspectorSettings.compareLayout || DEFAULT_INSPECTOR_SETTINGS.compareLayout,
            sideBySideLinkZoom: initialInspectorSettings.sideBySideLinkZoom !== false,
            audioCompareWaveformLayout: initialInspectorSettings.audioCompareWaveformLayout || DEFAULT_INSPECTOR_SETTINGS.audioCompareWaveformLayout,
            audioCompareMonitor: initialInspectorSettings.audioCompareMonitor || DEFAULT_INSPECTOR_SETTINGS.audioCompareMonitor,
            compareCycleSide: initialInspectorSettings.compareCycleSide || DEFAULT_INSPECTOR_SETTINGS.compareCycleSide,
            audioTempFlip: false,
            dividerRatio: 0.5,
            audioFocus: "none",
            showWaveform: false,
            togglePlayback: null,
            stepVideoCompare: null,
            stepVideoSingle: null,
            videoCompareFps: 30,
            applyAudioMonitor: null,
            // Reads the live scrub position + play state of whatever media the active
            // renderer mounted; captured before each renderInspectOverlay() teardown so the
            // rebuild (metadata toggle, compare layout/monitor/cycle buttons) can restore it
            // instead of snapping playback back to frame 0. carriedMediaState carries the
            // captured value across the teardown into the new renderer.
            captureMediaState: null,
            carriedMediaState: null,
            // Identity of the media shown in the last render; the carry gate compares against it.
            mediaSignature: "",
            // When an elimination last put a new asset on each compare side or
            // moved the single view on (the click guard).
            replacedAt: { A: 0, B: 0, single: 0 },
            sideBySideTransforms: {
                a: { zoomLevel: 1, panX: 0, panY: 0 },
                b: { zoomLevel: 1, panX: 0, panY: 0 },
            },
        },
    };
    const data = { assets: [], folders: [] };
    const overlayMediaCache = new Map();
    const root = style(document.createElement("div"), `display:flex;flex-direction:column;gap:8px;flex:1 1 auto;min-width:0;min-height:0;width:100%;height:100%;box-sizing:border-box;overflow:hidden;`);
    root.dataset.sonderAssetGallery = "1";
    container.appendChild(root);
    const galleryStyle = document.createElement("style");
    galleryStyle.textContent = `
        [data-asset-row] .sonder-gallery-row-favorite[data-favorite="false"] { display: none; }
        [data-asset-row] .sonder-gallery-row-favorite[data-favorite="true"],
        [data-asset-row]:hover .sonder-gallery-row-favorite[data-favorite="false"],
        [data-asset-row][data-row-focused="true"] .sonder-gallery-row-favorite[data-favorite="false"] { display: inline-flex; }
    `;
    root.appendChild(galleryStyle);

    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.multiple = true;
    fileInput.style.display = "none";
    root.appendChild(fileInput);

    const replaceInput = document.createElement("input");
    replaceInput.type = "file";
    replaceInput.style.display = "none";
    root.appendChild(replaceInput);

    const controls = style(document.createElement("div"), `display:flex;gap:6px;align-items:center;min-width:0;flex-wrap:wrap;`);
    const searchInput = style(document.createElement("input"), `flex:1 1 180px;${inputChromeCss({ minWidth: "120px" })}`);
    searchInput.type = "search";
    searchInput.placeholder = "Search · any: lora cinematic";
    searchInput.title = SEARCH_HELP;
    controls.appendChild(searchInput);
    // `state.query` is the applied search: what the list shows and every reader
    // (navigation, Inspect's scope, filters) sees. Typing reaches it after a
    // pause, and the box keeps the typed text meanwhile.
    const searchSettle = createSearchSettle({ apply: () => applyTypedSearch() });
    // Each Compare picker side waits for its own pause.
    const compareSearchSettles = {
        A: createSearchSettle({ apply: () => applyCompareDraft("A") }),
        B: createSearchSettle({ apply: () => applyCompareDraft("B") }),
    };

    const makeLabeledSelect = (labelText, selectEl) => {
        const wrap = style(document.createElement("label"), `display:flex;align-items:center;gap:4px;color:${CHROME.textDim};font-size:10px;font-weight:700;white-space:nowrap;`);
        const label = document.createElement("span");
        label.textContent = labelText;
        wrap.append(label, selectEl);
        return wrap;
    };

    const scopeSelect = style(document.createElement("select"), `flex:0 0 auto;${inputChromeCss({ minWidth: "130px" })}`);
    for (const option of SCOPE_OPTIONS) {
        const optionEl = document.createElement("option");
        optionEl.value = option.value;
        optionEl.textContent = option.label;
        scopeSelect.appendChild(optionEl);
    }
    controls.appendChild(makeLabeledSelect("Scope", scopeSelect));

    const viewSelect = style(document.createElement("select"), `flex:0 0 auto;${inputChromeCss({ minWidth: "90px" })}`);
    for (const option of VIEW_OPTIONS) {
        const optionEl = document.createElement("option");
        optionEl.value = option.value;
        optionEl.textContent = option.label;
        viewSelect.appendChild(optionEl);
    }
    controls.appendChild(makeLabeledSelect("View", viewSelect));

    const sortSelect = style(document.createElement("select"), `flex:0 0 auto;${inputChromeCss({ minWidth: "110px" })}`);
    for (const option of SORT_OPTIONS) {
        const optionEl = document.createElement("option");
        optionEl.value = option.value;
        optionEl.textContent = option.label;
        sortSelect.appendChild(optionEl);
    }
    controls.appendChild(sortSelect);

    const makeActionButton = (variant = "primary") => setActionButtonVariant(document.createElement("button"), variant);

    const inspectorBtn = makeActionButton("subtle");
    controls.appendChild(inspectorBtn);

    const importBtn = makeActionButton();
    importBtn.textContent = "Import";
    importBtn.addEventListener("click", () => fileInput.click());
    controls.appendChild(importBtn);

    const folderBtn = makeActionButton();
    folderBtn.textContent = "+ Folder";
    controls.appendChild(folderBtn);

    const refreshBtn = makeActionButton("subtle");
    refreshBtn.textContent = "Refresh";
    refreshBtn.addEventListener("click", async () => {
        hideContextMenu();
        await runExplicitRefresh();
    });
    controls.appendChild(refreshBtn);

    const manageBtn = makeActionButton();
    controls.appendChild(manageBtn);

    root.appendChild(controls);

    const tabsRow = style(document.createElement("div"), `display:flex;flex-wrap:wrap;gap:6px;`);
    root.appendChild(tabsRow);

    const content = style(document.createElement("div"), `display:grid;grid-template-columns:minmax(0,1.2fr) minmax(260px,1fr);grid-template-rows:minmax(0,1fr);gap:8px;align-items:stretch;min-height:0;flex:1 1 0;overflow:hidden;`);
    root.appendChild(content);

    const listPane = style(document.createElement("div"), `position:relative;min-width:0;display:flex;flex-direction:column;gap:6px;min-height:0;overflow:hidden;`);
    const bulkToolbarHost = style(document.createElement("div"), `display:none;flex:0 0 auto;`);
    const listScroller = chromeScroller(style(document.createElement("div"), `overflow-y:auto;display:flex;flex-direction:column;gap:6px;padding-right:2px;min-height:0;outline:none;${chromeScrollbarCss()}${options.maxListHeight ? `max-height:${options.maxListHeight}px;` : "flex:1 1 0;"}`));
    listScroller.tabIndex = 0;
    const searchUpdateNote = makeSearchUpdateNote();
    listPane.append(bulkToolbarHost, listScroller, searchUpdateNote);

    const detailPane = chromeScroller(style(document.createElement("div"), `min-width:0;display:flex;flex-direction:column;gap:8px;padding:8px;border-radius:8px;background:rgba(255,255,255,0.03);border:1px solid ${CHROME.border};min-height:0;overflow:auto;${chromeScrollbarCss()}`));
    // Inspector contextmenu floor: stop right-clicks inside the inspector from
    // bubbling up to the gallery surface (where the folder pane's menu lives).
    // Per-cell handlers stopPropagation themselves; this catches anything that
    // doesn't have its own listener yet.
    detailPane.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        event.stopPropagation();
    });
    content.append(listPane, detailPane);

    const folderListId = `sonder-gallery-folders-${Math.random().toString(36).slice(2)}`;
    const folderList = document.createElement("datalist");
    folderList.id = folderListId;
    root.appendChild(folderList);

    function currentProjectDir() {
        return options.getProjectDir?.() || "";
    }

    function currentProjectId() {
        return projectIdFromDir(currentProjectDir()) || "default";
    }

    // What a video asset shows here (media_display_source.js): its proxy when one is
    // ready, its original when that plays, or nothing ("blocked") with a notice.
    function galleryVideoSource(asset) {
        return displayVideoSource(projectIdFromDir(currentProjectDir()), asset, {
            original: (entry) => buildAssetViewUrl(currentProjectDir(), entry?.path),
            proxy: (entry, rev) => proxyFileUrl(projectIdFromDir(currentProjectDir()), entry?.asset_id, rev),
        });
    }

    function videoBlocked(asset) {
        return asset?.asset_type === "video" && !asset.external && galleryVideoSource(asset).variant === "blocked";
    }

    function galleryBlockedState(asset) {
        return blockedState(projectIdFromDir(currentProjectDir()), asset);
    }

    // The badge row's word for a video's proxy: none while it plays its original.
    function proxyStatusPill(asset) {
        if (asset?.asset_type !== "video" || assetIsMissing(asset)) return null;
        const source = galleryVideoSource(asset);
        if (source.variant === "proxy") return galleryStatusPill("Proxy", "idle");
        if (source.variant !== "blocked") return null;
        const state = galleryBlockedState(asset).state;
        if (state === "building") return galleryStatusPill("Building Proxy", "progress");
        // runtime: this browser failed it and reported it, which queues a build.
        if (state === "waiting_idle" || state === "queued" || state === "runtime") {
            return galleryStatusPill("Proxy Queued", "pending");
        }
        if (state === "failed") return galleryStatusPill("Proxy Failed", "failed");
        return galleryStatusPill("No Preview", "idle");
    }

    // "Waiting 4 min" under a notice whose build waits for ComfyUI to be idle.
    function proxyWaitText(asset) {
        const blocked = galleryBlockedState(asset);
        if (blocked.state !== "waiting_idle" || !blocked.waitingSince) return "";
        const minutes = Math.floor(Math.max(0, Date.now() / 1000 - blocked.waitingSince) / 60);
        return minutes < 1 ? "Waiting less than a minute." : `Waiting ${minutes} min.`;
    }

    // Build now on a notice: builds this video's proxy at once, whatever the timing.
    // Hosts without proxy actions get no button.
    function proxyBuildNowButton(asset) {
        if (!options.onProxyAction || galleryBlockedState(asset).state === "building") return null;
        const button = makeActionButton("primary");
        button.type = "button";
        button.textContent = "Build now";
        button.title = "Build this video's proxy now, ahead of other builds, even while ComfyUI is busy.";
        button.addEventListener("click", (event) => {
            event.stopPropagation();
            setButtonDisabled(button, true);
            // Failed (already reported): the button can be pressed again.
            void Promise.resolve(options.onProxyAction("now", [asset.asset_id]))
                .then((result) => { if (!result) setButtonDisabled(button, false); },
                    () => setButtonDisabled(button, false));
        });
        return button;
    }

    function blockedNoticeText(asset) {
        const blocked = galleryBlockedState(asset);
        return `${blocked.title} — ${blocked.detail} The file is intact and exports normally.`;
    }

    // What the open overlay and the detail pane show for their videos (variant, rev,
    // and what a notice says), recorded when each renders, so a proxy event repaints
    // a surface only when that changes (never mid-play: see the subscription below).
    function displaySignature(assets) {
        return assets.filter(Boolean).map((entry) => {
            const source = entry.asset_type === "video" ? galleryVideoSource(entry) : null;
            if (!source) return `${entry.asset_id}:-`;
            const notice = source.variant === "blocked" ? galleryBlockedState(entry).state : "";
            return `${entry.asset_id}:${source.variant}:${source.rev}:${notice}`;
        }).join("|");
    }

    function overlayWatchedAssets() {
        const overlay = state.overlayState;
        // An external item has no proxy to watch.
        if (isExternalOverlay()) return [];
        return [
            currentOverlayAsset(),
            data.assets.find((entry) => entry.asset_id === overlay.compareLeftAssetId),
            data.assets.find((entry) => entry.asset_id === overlay.compareRightAssetId),
        ].filter(Boolean);
    }

    function thumbnailRepairOwner(assetId, kind = "row") {
        return `${thumbnailRepairOwnerBase}:${kind}:${assetId}`;
    }

    function cancelThumbnailRepairOwners() {
        for (const repairOwner of thumbnailRepairOwners) {
            cancelAutomaticThumbnailRepairs(repairOwner);
        }
        thumbnailRepairOwners.clear();
    }

    function enqueueThumbnailRepair(asset, kind = "row") {
        if (!isThumbnailRepairCandidate(asset)) return;
        const repairOwner = thumbnailRepairOwner(asset.asset_id, kind);
        thumbnailRepairOwners.add(repairOwner);
        enqueueAutomaticThumbnailRepair({
            ownerId: repairOwner,
            projectDir: currentProjectDir(),
            asset,
        });
    }

    function makeThumbnailImage(asset) {
        const img = style(document.createElement("img"), `width:100%;height:100%;object-fit:contain;display:block;`);
        img.loading = "lazy";
        img.decoding = "async";
        img.src = buildThumbnailUrl(currentProjectDir(), asset.asset_id);
        img.alt = assetDisplayName(asset);
        img.draggable = false;
        return img;
    }

    function revealRepairedThumbnail(assetId) {
        const asset = data.assets.find((entry) => entry.asset_id === assetId);
        if (!asset) return;
        asset.has_thumbnail = true;
        for (const host of listScroller.querySelectorAll?.("[data-thumbnail-host]") || []) {
            if (host.dataset.thumbnailHost !== assetId) continue;
            host.innerHTML = "";
            host.appendChild(makeThumbnailImage(asset));
        }
    }

    const unsubscribeThumbnailRepairs = subscribeThumbnailRepairs(({ projectId, assetId }) => {
        if (projectId !== currentProjectId()) return;
        revealRepairedThumbnail(assetId);
    });

    function refreshThumbnailRepairObservation(selectedAsset = null) {
        thumbnailRepairObserver?.disconnect?.();
        thumbnailRepairObserver = null;
        cancelThumbnailRepairOwners();

        if (typeof IntersectionObserver === "function") {
            thumbnailRepairObserver = new IntersectionObserver((entries) => {
                for (const entry of entries) {
                    const assetId = entry.target?.dataset?.assetRow || "";
                    const asset = data.assets.find((item) => item.asset_id === assetId);
                    const repairOwner = thumbnailRepairOwner(assetId, "row");
                    if (entry.isIntersecting && asset) {
                        enqueueThumbnailRepair(asset, "row");
                    } else {
                        cancelAutomaticThumbnailRepairs(repairOwner);
                        thumbnailRepairOwners.delete(repairOwner);
                    }
                }
            }, { root: listScroller, threshold: 0.01 });
            for (const row of listScroller.querySelectorAll?.("[data-asset-row]") || []) {
                const asset = data.assets.find((item) => item.asset_id === row.dataset.assetRow);
                if (isThumbnailRepairCandidate(asset)) thumbnailRepairObserver.observe(row);
            }
        }

        const inspectAssets = [
            selectedAsset,
            data.assets.find((asset) => asset.asset_id === state.overlayState.assetId),
            data.assets.find((asset) => asset.asset_id === state.overlayState.compareLeftAssetId),
            data.assets.find((asset) => asset.asset_id === state.overlayState.compareRightAssetId),
        ];
        for (const asset of inspectAssets) enqueueThumbnailRepair(asset, "inspect");
    }

    function assetMediaCacheKey(asset, variantKey = "") {
        if (!asset) return "";
        return [
            variantKey,
            currentProjectId(),
            asset.asset_id || "",
            asset.path || "",
            asset.media_probe_signature || "",
            asset.size_bytes || "",
            asset.width || "",
            asset.height || "",
            asset.frame_count || "",
            asset.duration_sec || "",
            asset.imported_at || "",
        ].join("|");
    }

    function revokeOverlayMediaEntry(entry) {
        if (!entry || entry.revoked) return;
        entry.revoked = true;
        entry.controller?.abort?.();
        if (entry.blobUrl) {
            URL.revokeObjectURL(entry.blobUrl);
            entry.blobUrl = null;
        }
        overlayMediaCache.delete(entry.key);
    }

    function pruneOverlayMediaCache() {
        while (overlayMediaCache.size > OVERLAY_MEDIA_CACHE_LIMIT) {
            const oldest = overlayMediaCache.values().next().value;
            if (!oldest) break;
            revokeOverlayMediaEntry(oldest);
        }
    }

    function clearOverlayMediaCache() {
        for (const entry of Array.from(overlayMediaCache.values())) {
            revokeOverlayMediaEntry(entry);
        }
    }

    // External items (View panes) load from the session's own URLs, never a project
    // route, the gallery's blob LRU or a proxy. `_sonderGalleryAsset` stays unset, so
    // a decode failure is not reported against an asset.
    function loadExternalMedia(asset, mediaEl) {
        const session = state.overlayState.external;
        const url = session?.urlOf(asset.asset_id) || "";
        if (!url || !mediaEl) return { cleanup: () => {} };
        setExternalMediaUrl(mediaEl, url);
        const onShown = () => session.markShown(asset.asset_id, mediaEl._sonderExternalUrl);
        const onError = () => session.markFailed(asset.asset_id, mediaEl._sonderExternalUrl);
        const event = mediaEl.tagName === "IMG" ? "load" : "loadeddata";
        mediaEl.addEventListener(event, onShown);
        mediaEl.addEventListener("error", onError);
        // `dropProbe` abandons a newer preview still loading beside it. `resume` is where
        // a video was when a swap began, until the new file is there; `endHold` ends what
        // stands in for it meanwhile.
        const entry = { id: asset.asset_id, el: mediaEl, dropProbe: null, resume: null, endHold: null };
        state.overlayState.externalMedia.push(entry);
        return {
            cleanup() {
                mediaEl.removeEventListener(event, onShown);
                mediaEl.removeEventListener("error", onError);
                entry.dropProbe?.();
                entry.endHold?.();
                const media = state.overlayState.externalMedia;
                const at = media.indexOf(entry);
                if (at >= 0) media.splice(at, 1);
            },
        };
    }

    function setExternalMediaUrl(mediaEl, url) {
        mediaEl._sonderExternalUrl = url;
        mediaEl.src = url;
    }

    // Where the stage's media is: a swapped video still loading is where it was.
    function overlayMediaState() {
        const overlay = state.overlayState;
        return overlay.externalMedia.find((entry) => entry.resume)?.resume
            || (typeof overlay.captureMediaState === "function" ? overlay.captureMediaState() : null);
    }

    /**
     * A followed preview changed: swap each element on the stage that shows it,
     * without a rebuild, so zoom, the divider and a pending drag stay. The new file
     * loads beside the shown one first, so one that can't decode leaves the last
     * picture (and the session goes back to it). A video keeps its place, plays on if
     * it was playing, and holds its frame meanwhile. An element a failure took off the
     * stage needs the rebuild.
     */
    function swapExternalMedia(id) {
        const overlay = state.overlayState;
        const session = overlay.external;
        for (const entry of overlay.externalMedia.filter((media) => media.id === id)) {
            const { el } = entry;
            const url = session.urlOf(id);
            entry.dropProbe?.();
            if (!url || el._sonderExternalUrl === url) continue;
            if (el._sonderExternalFailed) { renderInspectOverlay(); return; }
            const isImage = el.tagName === "IMG";
            const probe = document.createElement(isImage ? "img" : "video");
            let live = true;
            const dropProbe = () => {
                live = false;
                if (entry.dropProbe === dropProbe) entry.dropProbe = null;
                probe.removeAttribute("src");
                probe.load?.();
            };
            const settle = (ok) => {
                // Overtaken by a newer one, off the stage, or closed.
                const wanted = live && overlay.externalMedia.includes(entry) && !session.released && session.urlOf(id) === url;
                dropProbe();
                if (!wanted) return;
                if (!ok) { session.markFailed(id, url); return; }
                if (isImage) {
                    el.decoding = "sync";
                    setExternalMediaUrl(el, url);
                } else swapExternalVideo(entry, url);
            };
            entry.dropProbe = dropProbe;
            if (!isImage) {
                probe.muted = true;
                probe.preload = "auto";
                probe.addEventListener("loadeddata", () => settle(!mediaFailedToDecode(probe)), { once: true });
                probe.addEventListener("error", () => settle(false), { once: true });
            }
            probe.src = url;
            if (isImage) probe.decode().then(() => settle(true), () => settle(false));
        }
    }

    function swapExternalVideo(entry, url) {
        const overlay = state.overlayState;
        const { el } = entry;
        // A second swap before the first has loaded keeps the first one's place and hold.
        if (!entry.resume) {
            entry.resume = overlay.captureMediaState?.() || { time: 0, playing: false };
            overlay.pausePlayback?.();
            entry.endHold?.();
            const still = stillFrameOf(el);
            if (still) el.parentElement?.insertBefore(still, el);
            const onReady = () => {
                const was = entry.resume;
                entry.resume = null;
                overlay.seekPlayback?.(was.time);
                if (was.playing && !overlay.captureMediaState?.()?.playing) overlay.togglePlayback?.();
            };
            // Before the hold's own listener: it waits for this seek to land.
            el.addEventListener("loadeddata", onReady, { once: true });
            const offHold = holdVideoOverUnderlay(el, still);
            entry.endHold = () => {
                offHold();
                el.removeEventListener("loadeddata", onReady);
                el.style.opacity = "";
                still?.remove();
            };
        }
        setExternalMediaUrl(el, url);
    }

    // A canvas with the frame a video shows, laid out as the video is; null with none.
    function stillFrameOf(video) {
        if (!(video.readyState >= 2 && video.videoWidth > 0)) return null;
        try {
            const canvas = document.createElement("canvas");
            canvas.width = video.videoWidth;
            canvas.height = video.videoHeight;
            canvas.getContext("2d").drawImage(video, 0, 0);
            canvas.style.cssText = video.style.cssText;
            Object.assign(canvas.style, { position: "absolute", inset: "0", pointerEvents: "none" });
            return canvas;
        } catch (_error) {
            return null;
        }
    }

    function loadGalleryMediaAsBlob(asset, mediaEl) {
        if (asset?.external) return loadExternalMedia(asset, mediaEl);
        // A video plays its ready proxy, else its original; an original that cannot
        // play here is never loaded (opening a 500 MB FFV1 asset used to download the
        // whole file to display black). An original nothing has judged yet still
        // loads and is caught at runtime by watchVideoDecodeFailure.
        const source = asset?.asset_type === "video" ? galleryVideoSource(asset) : null;
        if (source?.variant === "blocked") {
            return { cleanup: () => {}, skippedUndecodable: true };
        }
        const url = source ? source.url : buildAssetViewUrl(currentProjectDir(), asset?.path);
        if (!url || !mediaEl) return { cleanup: () => {} };
        const variantKey = source ? `${source.variant}:${source.rev}` : "";
        if (source) {
            mediaEl._sonderGalleryAsset = asset;
            mediaEl._sonderGallerySource = { variant: source.variant, rev: source.rev };
        }
        // Video-only direct-streaming branch: no fetch, no LRU entry — the
        // browser HTTP cache + Range cover overlay re-renders. Audio and
        // images stay on the blob/LRU path below.
        if (asset?.asset_type === "video") {
            let directActive = true;
            let blobHandle = null;
            resolveEffectiveStreamingMode(
                getEditorSettings()?.playback?.streamingMode,
                () => url,
            ).then((mode) => {
                if (!directActive) return;
                if (mode === "direct") {
                    mediaEl.src = url;
                } else {
                    blobHandle = loadGalleryMediaViaCache(asset, url, mediaEl, variantKey);
                    if (!directActive) blobHandle.cleanup();
                }
            });
            return {
                cleanup() {
                    directActive = false;
                    blobHandle?.cleanup?.();
                },
            };
        }
        return loadGalleryMediaViaCache(asset, url, mediaEl);
    }

    function loadGalleryMediaViaCache(asset, url, mediaEl, variantKey = "") {
        const key = assetMediaCacheKey(asset, variantKey);
        let entry = overlayMediaCache.get(key);
        if (!entry || entry.revoked) {
            const controller = typeof AbortController === "function" ? new AbortController() : null;
            entry = {
                key,
                url,
                blobUrl: null,
                revoked: false,
                controller,
                promise: null,
            };
            entry.promise = fetch(url, controller ? { signal: controller.signal } : undefined)
                .then((resp) => {
                    if (!resp.ok) throw new Error(`media fetch failed: ${resp.status}`);
                    return resp.blob();
                })
                .then((blob) => {
                    entry.controller = null;
                    if (entry.revoked) return null;
                    entry.blobUrl = URL.createObjectURL(blob);
                    pruneOverlayMediaCache();
                    return entry.blobUrl;
                })
                .catch((error) => {
                    entry.controller = null;
                    if (entry.revoked || error?.name === "AbortError") return null;
                    overlayMediaCache.delete(key);
                    return url;
                });
            overlayMediaCache.set(key, entry);
        } else {
            overlayMediaCache.delete(key);
            overlayMediaCache.set(key, entry);
        }

        let active = true;
        entry.promise.then((src) => {
            if (!active || entry.revoked || !src) return;
            mediaEl.src = src;
        });
        return {
            cleanup() {
                active = false;
            },
        };
    }

    function applyThumbnailPlaceholder(surface, asset) {
        if (!surface || !asset?.has_thumbnail) return;
        surface.style.backgroundImage = `url("${buildThumbnailUrl(currentProjectDir(), asset.asset_id)}")`;
        surface.style.backgroundSize = "contain";
        surface.style.backgroundPosition = "center";
        surface.style.backgroundRepeat = "no-repeat";
    }

    function clearThumbnailPlaceholder(surface) {
        if (!surface) return;
        surface.style.backgroundImage = "";
        surface.style.backgroundSize = "";
        surface.style.backgroundPosition = "";
        surface.style.backgroundRepeat = "";
    }

    // Watches a <video> for the silent no-decoder failure: readyState reaches
    // HAVE_METADATA (or better) while videoWidth stays 0 and no 'error' ever
    // fires. Also listens for genuine load errors, which no gallery video
    // surface handled before this — both holes close with one helper.
    // Returns a cleanup fn for the surface's existing cleanup chain.
    function watchVideoDecodeFailure(video, onUnavailable) {
        if (!video || typeof onUnavailable !== "function") return () => {};
        let done = false;
        const finish = () => {
            if (done) return;
            done = true;
            detach();
            // The server allowed this original (or built this proxy) and the browser
            // could not decode it: report it, so a proxy is built or rebuilt. A source
            // that failed to load (404, server busy) is no codec verdict and is not
            // reported; `onUnavailable({ decode })` says which it was.
            const source = video._sonderGallerySource;
            const projectId = projectIdFromDir(currentProjectDir());
            void confirmDecodeFailure(video).then((decode) => {
                if (decode && source && video._sonderGalleryAsset) {
                    reportDecodeFailure(projectId, video._sonderGalleryAsset, source.variant, source.rev);
                }
                if (!state.destroyed) onUnavailable({ decode });
            });
        };
        const check = () => {
            if (done) return;
            if (mediaFailedToDecode(video)) finish();
        };
        const onError = () => finish();
        // Some builds settle without firing a further event once metadata is in;
        // a single late poll closes that without a running timer.
        const timer = setTimeout(check, 4000);
        function detach() {
            clearTimeout(timer);
            video.removeEventListener("loadedmetadata", check);
            video.removeEventListener("loadeddata", check);
            video.removeEventListener("error", onError);
        }
        video.addEventListener("loadedmetadata", check);
        video.addEventListener("loadeddata", check);
        video.addEventListener("error", onError);
        return () => {
            done = true;
            detach();
        };
    }

    const IMAGE_REVEAL_FADE_MS = 140;
    // The longest a new compare video stays hidden over its side's previous frame.
    const VIDEO_UNDERLAY_MAX_MS = 3000;

    /**
     * A new <video> stays invisible over `underlay` (the side's previous video,
     * paused on its frame) until it can paint a frame of its own and any
     * restore seek has landed; then the underlay leaves and `onShown` runs.
     * Its own black background would otherwise cover the underlay while it
     * loads. An error, or VIDEO_UNDERLAY_MAX_MS, ends the hold, so a stale
     * frame never outlives the load. Returns a cleanup that leaves the DOM
     * alone: a rebuild discards both elements' parent anyway.
     */
    function holdVideoOverUnderlay(layer, underlay, onShown = null) {
        if (!underlay) return () => {};
        layer.style.opacity = "0";
        let done = false;
        const events = ["loadeddata", "canplay", "seeked", "error"];
        const detach = () => {
            clearTimeout(timer);
            for (const name of events) layer.removeEventListener(name, check);
        };
        const finish = () => {
            if (done) return;
            done = true;
            detach();
            layer.style.opacity = "";
            underlay.remove();
            onShown?.();
        };
        function check(event) {
            if (event?.type === "error" || (layer.readyState >= 2 && !layer.seeking)) finish();
        }
        const timer = setTimeout(finish, VIDEO_UNDERLAY_MAX_MS);
        for (const name of events) layer.addEventListener(name, check);
        check();
        return () => {
            if (done) return;
            done = true;
            detach();
        };
    }

    function revealImageAfterDecode(img, onReveal = null, onError = null) {
        let cancelled = false;
        let loadHandler = null;
        let errorHandler = null;
        let placeholderTimer = null;
        const reveal = ({ clearPlaceholder = true } = {}) => {
            if (cancelled || !img.isConnected) return;
            img.style.opacity = "1";
            if (!clearPlaceholder) {
                onError?.();
                return;
            }
            // Whatever sits under the image stays through the fade: cleared as it starts,
            // the surface background shows through the half-transparent image as a blink.
            if (onReveal) {
                placeholderTimer = setTimeout(() => {
                    if (!cancelled && img.isConnected) onReveal();
                }, IMAGE_REVEAL_FADE_MS + 20);
            }
        };
        const decodeAndReveal = () => {
            if (typeof img.decode === "function") {
                img.decode().then(reveal).catch(reveal);
            } else {
                reveal();
            }
        };
        if (img.complete && img.naturalWidth > 0) {
            decodeAndReveal();
        } else {
            loadHandler = () => decodeAndReveal();
            errorHandler = () => reveal({ clearPlaceholder: false });
            img.addEventListener("load", loadHandler, { once: true });
            img.addEventListener("error", errorHandler, { once: true });
        }
        return () => {
            cancelled = true;
            clearTimeout(placeholderTimer);
            if (loadHandler) img.removeEventListener("load", loadHandler);
            if (errorHandler) img.removeEventListener("error", errorHandler);
        };
    }

    // `onShown` runs once the image has fully faded in, `onFailed` when it cannot load.
    function configureDecodedImage(img, asset, { highPriority = false, placeholderSurface = null, onShown = null, onFailed = null } = {}) {
        img.decoding = "async";
        if (highPriority) img.fetchPriority = "high";
        img.style.opacity = "0";
        img.style.transition = `opacity ${IMAGE_REVEAL_FADE_MS}ms ease`;
        let externalHandle = null;
        if (asset.external) externalHandle = loadExternalMedia(asset, img);
        else img.src = buildAssetViewUrl(currentProjectDir(), asset.path);
        const revealCleanup = revealImageAfterDecode(img, () => {
            clearThumbnailPlaceholder(placeholderSurface);
            onShown?.();
        }, onFailed);
        return () => {
            revealCleanup();
            externalHandle?.cleanup();
        };
    }

    function storageKey(suffix) {
        return `sonder-gallery-${currentProjectId()}-${suffix}`;
    }

    function ensureProjectPrefs() {
        const projectId = currentProjectId();
        if (state.storageProjectId === projectId) return;
        state.storageProjectId = projectId;
        const storedCollapsed = readStoredJson(storageKey("collapsed-folders"), []);
        state.collapsedFolders = new Set(
            Array.isArray(storedCollapsed)
                ? storedCollapsed.map(normalizeFolderName).filter(Boolean)
                : [],
        );
        state.manageMode = !!readStoredJson(storageKey("manage-mode"), false);
        const migratedSettings = migrateLegacyGalleryProjectPrefs(projectId);
        applyGallerySettings(migratedSettings, { skipRender: true });
    }

    function persistCollapsedFolders() {
        safeStorageSet(storageKey("collapsed-folders"), JSON.stringify(Array.from(state.collapsedFolders)));
    }

    function persistInspectorCollapsed() {
        updateEditorSettings({
            gallery: {
                inspectorCollapsed: !!state.inspectorCollapsed,
            },
        });
    }

    function persistArtifactInspectorExpanded() {
        updateEditorSettings({
            gallery: {
                artifactInspectorExpanded: !!state.artifactInspectorExpanded,
            },
        });
    }

    function persistManageMode() {
        safeStorageSet(storageKey("manage-mode"), JSON.stringify(!!state.manageMode));
    }

    function persistSortMode() {
        updateEditorSettings({
            gallery: {
                sortMode: state.sortMode,
            },
        });
    }

    function persistScopeMode() {
        updateEditorSettings({
            gallery: {
                scopeMode: normalizeGalleryScope(state.scopeMode),
            },
        });
    }

    function persistViewMode() {
        updateEditorSettings({
            gallery: {
                viewMode: normalizeGalleryView(state.viewMode),
            },
        });
    }

    function persistActiveTab() {
        updateEditorSettings({
            gallery: {
                activeTab: normalizeGalleryTab(state.type),
            },
        });
    }

    function persistInspectorSetting(key, value) {
        updateEditorSettings({
            inspector: {
                [key]: value,
            },
        });
    }

    function applyGallerySettings(settings, { skipRender = false } = {}) {
        const nextSettings = settings || getEditorSettings();
        const nextSort = SORT_OPTIONS.some((entry) => entry.value === nextSettings?.gallery?.sortMode)
            ? nextSettings.gallery.sortMode
            : DEFAULT_SORT_MODE;
        state.sortMode = nextSort;
        state.type = normalizeGalleryTab(nextSettings?.gallery?.activeTab);
        state.scopeMode = normalizeGalleryScope(nextSettings?.gallery?.scopeMode);
        state.viewMode = normalizeGalleryView(nextSettings?.gallery?.viewMode);
        state.inspectorCollapsed = !!nextSettings?.gallery?.inspectorCollapsed;
        state.artifactInspectorExpanded = !!nextSettings?.gallery?.artifactInspectorExpanded;
        state.thumbnailSize = nextSettings?.gallery?.thumbnailSize || DEFAULT_EDITOR_SETTINGS.gallery.thumbnailSize;
        state.stickyFolderHeaders = nextSettings?.gallery?.stickyFolderHeaders !== false;
        const inspector = nextSettings?.inspector || DEFAULT_INSPECTOR_SETTINGS;
        state.overlayState.compareLayout = inspector.compareLayout || DEFAULT_INSPECTOR_SETTINGS.compareLayout;
        state.overlayState.sideBySideLinkZoom = inspector.sideBySideLinkZoom !== false;
        state.overlayState.audioCompareWaveformLayout = inspector.audioCompareWaveformLayout || DEFAULT_INSPECTOR_SETTINGS.audioCompareWaveformLayout;
        state.overlayState.audioCompareMonitor = inspector.audioCompareMonitor || DEFAULT_INSPECTOR_SETTINGS.audioCompareMonitor;
        state.overlayState.compareCycleSide = inspector.compareCycleSide || DEFAULT_INSPECTOR_SETTINGS.compareCycleSide;
        applyEndOfMediaSetting(nextSettings);
        applyTextWrapSetting(nextSettings);
        updateControlState();
        if (!skipRender && !state.destroyed) {
            render();
        }
    }

    let announcedFolders = null;
    function updateFolderOptions() {
        folderList.innerHTML = "";
        const folders = allFolders().filter(Boolean);
        for (const folder of folders) {
            const option = document.createElement("option");
            option.value = folder;
            folderList.appendChild(option);
        }
        // Folder pickers outside the gallery (Controls) follow the same list.
        const signature = folders.join("\n");
        if (signature !== announcedFolders) {
            announcedFolders = signature;
            options.onFoldersChanged?.(folders);
        }
    }

    function updateControlState() {
        sortSelect.value = state.sortMode;
        scopeSelect.value = normalizeGalleryScope(state.scopeMode);
        viewSelect.value = normalizeGalleryView(state.viewMode);
        inspectorBtn.textContent = state.inspectorCollapsed ? "Show Inspector" : "Hide Inspector";
        manageBtn.textContent = state.manageMode ? "Done" : "Manage";
        setActionButtonVariant(manageBtn, state.manageMode ? "active" : "subtle");
    }

    // Inspect's At end choice changes nothing the list shows, so a change of it
    // alone applies to the overlay without the full gallery render. Any other
    // notification renders as before, an unchanged one included: a gallery
    // control may set its local state and rely on that render.
    function applyEndOfMediaSetting(settings) {
        const choice = settings?.inspector?.endOfMedia;
        state.overlayState.endOfMedia = VALID_END_OF_MEDIA.has(choice) ? choice : "stop";
        try { state.overlayState.applyEndOfMedia?.(); } catch (error) { console.warn("[Sonder] At end update failed:", error); }
    }
    // Inspect's text Wrap, likewise: the text stage on screen takes it in place.
    function applyTextWrapSetting(settings) {
        state.overlayState.textWrap = settings?.inspector?.textWrap !== false;
        try { state.overlayState.applyTextWrap?.(); } catch (error) { console.warn("[Sonder] Text wrap update failed:", error); }
    }
    const overlayOnlyOf = (settings) => JSON.stringify([settings?.inspector?.endOfMedia, settings?.inspector?.textWrap]);
    const settingsWithoutOverlayOnly = (settings) => JSON.stringify({
        ...(settings || {}),
        inspector: { ...(settings?.inspector || {}), endOfMedia: undefined, textWrap: undefined },
        notifications: { ...(settings?.notifications || {}), runCard: undefined },
    });
    let appliedSettings = initialSettings;
    let appliedSettingsSignature = settingsWithoutOverlayOnly(initialSettings);
    let appliedOverlayOnly = overlayOnlyOf(initialSettings);
    const unsubscribeSettings = subscribeEditorSettings((settings) => {
        // The run card's size is nothing this gallery shows.
        const cardOnly = onlyRunCardChanged(appliedSettings, settings);
        appliedSettings = settings;
        if (cardOnly) return;
        const signature = settingsWithoutOverlayOnly(settings);
        const overlayOnly = overlayOnlyOf(settings);
        const onlyOverlay = signature === appliedSettingsSignature && overlayOnly !== appliedOverlayOnly;
        appliedSettingsSignature = signature;
        appliedOverlayOnly = overlayOnly;
        if (onlyOverlay) {
            applyEndOfMediaSetting(settings);
            applyTextWrapSetting(settings);
            return;
        }
        const demandChanged = detailLoader.applySettings(settings?.gallery || {});
        applyGallerySettings(settings);
        if (demandChanged) syncDetailDemand();
    });

    function setBusyButton(btn, isBusy, busyLabel, idleLabel) {
        btn.disabled = isBusy;
        btn.textContent = isBusy ? busyLabel : idleLabel;
        btn.style.opacity = isBusy ? "0.75" : "1";
        applyActionButtonState(btn, "base");
    }

    function queueResize() {
        options.onRequestResize?.();
    }

    function setDropFolderHighlight(folderName = "") {
        state.dropFolder = folderName;
        for (const el of root.querySelectorAll("[data-folder-drop]")) {
            el.style.borderColor = el.dataset.folderDrop === state.dropFolder ? CHROME.accentBorder : "transparent";
        }
    }

    function clearDropFolderHighlight() {
        setDropFolderHighlight("");
    }

    function destroyLiveMedia() {
        if (state.liveMediaCleanup) {
            state.liveMediaCleanup();
            state.liveMediaCleanup = null;
        }
        if (!state.liveMedia) return;
        state.liveMedia.pause?.();
        state.liveMedia.removeAttribute?.("src");
        state.liveMedia.load?.();
        state.liveMedia.remove();
        state.liveMedia = null;
    }

    function hideContextMenu() {
        state.contextMenuClose?.();
        state.contextMenuClose = null;
        state.contextMenuEl = null;
    }

    function showContextMenu(x, y, items) {
        hideContextMenu();
        state.contextMenuClose = openContextMenu({ x, y, items, closeOnScroll: true });
        state.contextMenuEl = state.contextMenuClose.element;
    }


    function allFolders() {
        const folders = new Set((data.folders || []).map(normalizeFolderName).filter(Boolean));
        for (const asset of data.assets) {
            if (isTrashed(asset)) continue;
            const folder = normalizeFolderName(asset.folder || "");
            if (folder) folders.add(folder);
        }
        if (!folders.size && !data.assets.some((asset) => !isTrashed(asset))) return [];
        return ["", ...Array.from(folders).sort(compareStrings)];
    }

    function isFolderCollapsed(folderName) {
        return state.collapsedFolders.has(folderCollapseKey(folderName));
    }

    function isAncestorCollapsed(folderName) {
        const parts = normalizeFolderName(folderName).split("/");
        if (parts.length <= 1 || !parts[0]) return false;
        for (let i = 1; i < parts.length; i++) {
            if (isFolderCollapsed(parts.slice(0, i).join("/"))) return true;
        }
        return false;
    }

    function toggleFolderCollapsed(folderName) {
        const key = folderCollapseKey(folderName);
        const willCollapse = !state.collapsedFolders.has(key);
        if (!willCollapse) {
            state.collapsedFolders.delete(key);
        } else {
            state.collapsedFolders.add(key);
            const selected = data.assets.find((asset) => asset.asset_id === state.selectedAssetId);
            const hidesSelected = selected && (
                (key === TRASH_FOLDER_COLLAPSE_KEY && isTrashed(selected))
                || folderContainsPath(folderName, selected.folder)
            );
            if (hidesSelected) {
                const nextVisibleAsset = navigableAssets()[0] || null;
                applySelectionState(nextVisibleAsset ? [nextVisibleAsset.asset_id] : [], nextVisibleAsset?.asset_id || "");
            }
        }
        persistCollapsedFolders();
        render();
    }

    function revealAssetFolder(asset) {
        if (!asset) return false;
        let changed = false;
        if (isTrashed(asset)) {
            if (state.collapsedFolders.has(TRASH_FOLDER_COLLAPSE_KEY)) {
                state.collapsedFolders.delete(TRASH_FOLDER_COLLAPSE_KEY);
                changed = true;
            }
        } else {
            const parts = normalizeFolderName(asset.folder || "").split("/").filter(Boolean);
            const folderChain = [""];
            for (let i = 1; i <= parts.length; i++) {
                folderChain.push(parts.slice(0, i).join("/"));
            }
            for (const folderName of folderChain) {
                const key = folderCollapseKey(folderName);
                if (state.collapsedFolders.has(key)) {
                    state.collapsedFolders.delete(key);
                    changed = true;
                }
            }
        }
        if (changed) persistCollapsedFolders();
        return changed;
    }

    function refreshCurrentSceneAssetIdsFromHost() {
        if (typeof options.getCurrentSceneAssetIds === "function") {
            try {
                state.currentSceneAssetIds = normalizeAssetIdSet(options.getCurrentSceneAssetIds());
            } catch (error) {
                console.warn("[Sonder] Failed to derive current-scene assets:", error);
                state.currentSceneAssetIds = new Set();
            }
        }
        return state.currentSceneAssetIds;
    }

    function currentSceneAssetIdSet() {
        return state.currentSceneAssetIds;
    }

    // Rows painted outside render() come from the live set, so once it differs
    // from the stamp the stamp no longer describes every row on screen.
    function forgetPaintedSceneIfChanged() {
        if (!sameAssetIdSet(state.paintedSceneAssetIds, state.currentSceneAssetIds)) {
            state.paintedSceneAssetIds = null;
        }
    }

    function assetInCurrentScene(asset) {
        return currentSceneAssetIdSet().has(String(asset?.asset_id || ""));
    }

    function assetMatchesCurrentScope(asset) {
        if (!asset) return false;
        if (state.scopeMode === "favorites") return !!asset.favorite;
        if (state.scopeMode === "current_scene") return assetInCurrentScene(asset);
        return true;
    }

    function assetMatchesCurrentFilter(asset) {
        if (!asset) return false;
        if (!assetMatchesCurrentScope(asset)) return false;
        if (state.type !== "all" && asset.asset_type !== state.type) return false;
        const query = parseAssetSearchQuery(state.query);
        return assetMatchesParsedQuery(asset, query);
    }

    function assetMatchesParsedQuery(asset, query) {
        if (query.kindTerms.length) {
            if (asset.asset_type !== "artifact") return false;
            const artifactKind = String(asset.artifact_kind || "").toLowerCase();
            if (!query.kindTerms.every((term) => artifactKind === term)) return false;
        }
        if (query.extTerms.length) {
            const ext = assetExtension(asset);
            if (!query.extTerms.every((term) => ext === term)) return false;
        }
        if (queryIsStrict(query)) {
            // Until the projection first covers the list, nothing matches and the surface
            // says it is loading. While only new files are read, the known values answer:
            // no term is negative, so an asset can be missing, never wrongly there.
            if (!searchProjection.answers) return false;
            const entries = searchEntriesFor(asset);
            if (query.trackedTerms.length) {
                const blob = trackedMetadataBlob(entries);
                if (!query.trackedTerms.every((term) => blob.includes(term))) return false;
            }
            if (query.fieldTerms.length) {
                if (!query.fieldTerms.every((term) => trackedFieldMatches(entries, term.name, term.value, term.raw))) return false;
            }
            if (query.anyClauses.length) {
                // One line (a field, a LoRA row, a prompt, the name) holds every word of a clause.
                const lines = searchLinesFor(asset)?.all || [];
                const nameLine = normalizeSearchLine(assetDisplayName(asset));
                if (!query.anyClauses.every((words) => lineMatchesWords(nameLine, words)
                    || lines.some((line) => lineMatchesWords(line, words)))) return false;
            }
        }
        if (!query.nameTerms.length) return true;
        const name = assetDisplayName(asset).toLowerCase();
        // Names keep substring matching; a plain word may also match a short metadata
        // line once this asset's search value is in (names first, metadata joins).
        let shortLines;
        return query.plainWords.every(({ term, words, metadata }) => {
            if (name.includes(term)) return true;
            if (!metadata) return false;
            if (shortLines === undefined) shortLines = searchLinesFor(asset)?.short || null;
            return !!shortLines && shortLines.some((line) => lineMatchesWords(line, words));
        });
    }

    // The typed text becomes the applied query now, without painting: for a
    // caller that paints next. True when the query changed.
    function adoptTypedSearch() {
        searchSettle.cancel();
        const typed = searchInput.value || "";
        if (typed === state.query) return false;
        state.query = typed;
        return true;
    }

    // The pause ended, Enter was pressed or the box was emptied. A gallery
    // Inspect walks the listed assets, so a search that lands while it is open
    // (typed, then a row opened within the pause) waits for it to close: it
    // would otherwise change the list under the asset on screen.
    function applyTypedSearch() {
        if (state.destroyed) return;
        if (state.overlayState.open && !isExternalOverlay()) {
            searchSettle.cancel();
            return;
        }
        if (!adoptTypedSearch()) return;
        state.allowAutoFocus = true;
        render();
    }

    function addSearchToken(token) {
        const normalized = String(token || "").trim();
        if (!normalized) return;
        adoptTypedSearch();
        const tokens = String(state.query || "").trim().split(/\s+/).filter(Boolean);
        if (!tokens.includes(normalized)) tokens.push(normalized);
        state.query = tokens.join(" ");
        searchInput.value = state.query;
        state.allowAutoFocus = true;
        render();
        invalidateOverlayMetadata();
    }

    function removeSearchToken(token) {
        const normalized = String(token || "").trim();
        if (!normalized) return;
        const adopted = adoptTypedSearch();
        const tokens = String(state.query || "").trim().split(/\s+/).filter(Boolean);
        const nextTokens = tokens.filter((entry) => entry !== normalized);
        if (nextTokens.length === tokens.length) {
            if (adopted) {
                state.allowAutoFocus = true;
                render();
            }
            return;
        }
        state.query = nextTokens.join(" ");
        searchInput.value = state.query;
        state.allowAutoFocus = true;
        render();
        invalidateOverlayMetadata();
    }

    function toggleSearchToken(token) {
        // Pending typing counts: a token typed and then clicked is removed.
        adoptTypedSearch();
        if (searchHasToken(token)) {
            removeSearchToken(token);
        } else {
            addSearchToken(token);
        }
    }

    // `encoded`: the value is already a token value (a readable LoRA row escapes
    // only what would break the token, `encodePowerLoraFilterValue`).
    function fieldSearchToken(key, value, { encoded = false } = {}) {
        const text = String(value || "");
        return `field:${encodeURIComponent(String(key || ""))}=${encoded ? text : encodeURIComponent(text)}`;
    }

    function activeSearchTokens() {
        return new Set(String(state.query || "").trim().split(/\s+/).filter(Boolean));
    }

    function searchHasToken(token) {
        return activeSearchTokens().has(String(token || "").trim());
    }

    // ---------- Compare-mode B-side query (mirrors A-side state.query semantics) ----------

    // The overlay shows View panes' media (`inspectExternal`), not project assets.
    function isExternalOverlay() {
        return !!state.overlayState.external;
    }

    function overlayPolicy() {
        return inspectOverlayPolicy(isExternalOverlay());
    }

    // The item the overlay knows by this id: a pane's, or the asset the gallery shows.
    function overlayItem(assetId) {
        return isExternalOverlay()
            ? overlayAssets().find((entry) => entry.asset_id === assetId) || null
            : shownAsset(assetId);
    }

    function compareModeActive() {
        return !!(state.overlayState && state.overlayState.open && state.overlayState.compareMode);
    }

    // Compare is on AND the A/B stage is what the overlay draws. With fewer than
    // two same-type candidates the overlay draws the single view while
    // `compareMode` stays on; `compareModeActive()` alone does not say which.
    function compareStageShown() {
        return compareModeActive() && sameTypeOverlayAssets(currentOverlayAsset()).length >= 2;
    }

    // The compare stage is what the overlay last drew. Anything aimed at what
    // the author sees (S, the in-place repaints) asks this, not the live
    // candidates, which a paint or a list can move before the next render.
    function compareStageDrawn() {
        return !!state.overlayState.open && String(state.overlayState.mediaSignature || "").startsWith("c:");
    }

    // The media identity a compare render stamps, so a sync can ask whether
    // the pair it would draw is the pair on screen.
    function compareStageSignature(assetType, leftId, rightId) {
        return `c:${assetType}:${leftId}:${rightId}`;
    }

    // The pair the compare stage draws for the current slots and candidates.
    function resolvedCompareSlots() {
        const overlay = state.overlayState;
        const ids = sameTypeOverlayAssets(currentOverlayAsset()).map((entry) => entry.asset_id);
        return resolveCompareSlots(ids, overlay.assetId, overlay.compareLeftAssetId, overlay.compareRightAssetId);
    }

    // Whether an elimination put a new asset in `place` ("A", "B" or "single")
    // within the click guard before `at` (an event time), so the second click
    // of a double-click does not also unfavorite the newcomer.
    function overlayPlaceJustReplaced(place, at) {
        const replacedAt = state.overlayState.replacedAt?.[place] || 0;
        return !!replacedAt && at - replacedAt < OVERLAY_REPLACED_CLICK_GUARD_MS;
    }

    // A compare side's star was clicked. The event's own time, not now: a
    // click queued behind the rebuild an elimination caused is still the
    // second click of that pair.
    function handleCompareStarClick(side, event) {
        if (overlayPlaceJustReplaced(side, event.timeStamp)) return false;
        const target = compareSideAsset(side);
        if (!target) return false;
        void handleToggleFavorite(target);
        return true;
    }

    // The asset a compare side shows. The render writes the resolved slots
    // back, so a slot id always names what is on screen.
    function compareSideAsset(side) {
        const overlay = state.overlayState;
        return overlayItem(side === "B" ? overlay.compareRightAssetId : overlay.compareLeftAssetId);
    }

    // What the overlay's S favorites: the ↑/↓ side on a drawn compare stage,
    // otherwise the single asset on screen.
    function overlayFavoriteTarget() {
        if (compareStageDrawn()) {
            return compareSideAsset(state.overlayState.compareCycleSide === "A" ? "A" : "B");
        }
        return currentOverlayAsset();
    }

    // The overlay's S. A held key toggles once: auto-repeat would flip the
    // star back and forth.
    function handleOverlayFavoriteKey(event) {
        // Claimed but inert for a View pane's media: there is nothing to favorite.
        if (!event.repeat && overlayPolicy().favorites) {
            const target = overlayFavoriteTarget();
            if (target) void handleToggleFavorite(target);
        }
        return true;
    }

    // Repaint the compare lists and stars from what the gallery shows, leaving
    // both sides' media playing.
    function refreshCompareInPlace() {
        for (const hook of [state.overlayCompareChoosersRefresh, state.overlayCompareFavoriteRefresh]) {
            if (typeof hook !== "function") continue;
            try { hook(); } catch (err) { console.warn("[gallery] compare refresh failed", err); }
        }
    }

    // What the compare lists draw from the gallery's data: each candidate's
    // row content in order, and the slots behind the L/R badges. A new list
    // that leaves it unchanged has nothing for the lists to repaint.
    function compareListSignature() {
        const overlay = state.overlayState;
        const rows = sameTypeOverlayAssets(currentOverlayAsset()).map((entry) => [
            entry.asset_id, entry.favorite ? 1 : 0, assetDisplayName(entry),
            entry.has_thumbnail ? 1 : 0, entry.duration_sec ?? "", entry.frame_count ?? "",
        ].join("\u0001"));
        return [...rows, overlay.compareLeftAssetId, overlay.compareRightAssetId].join("\u0002");
    }

    /**
     * Keep the Inspect view in step with the assets it shows, after a paint of
     * `assetIds` or a new list. What is drawn decides. A compare stage that
     * would draw the same pair repaints only its lists and stars, so neither
     * side's media reloads; a new pair, or a switch between the stage and the
     * single view, rebuilds it. A single view rebuilds for its own asset, or
     * when the asset it should show has moved (an elimination moving on).
     * A new list whose anchor asset is gone leaves the view as it is.
     */
    function syncOverlayWithAssets(assetIds = [], { listArrival = false } = {}) {
        const overlay = state.overlayState;
        // No project list touches a View pane's media.
        if (!overlay.open || isExternalOverlay()) return;
        if (listArrival && !currentOverlayAsset()) return;
        if (compareStageDrawn()) {
            const resolved = resolvedCompareSlots();
            if (!compareStageShown()
                || compareStageSignature(currentOverlayAsset().asset_type, resolved.leftId, resolved.rightId)
                    !== overlay.mediaSignature) {
                renderInspectOverlay();
            } else if (!listArrival || comparePickerHasProjectionDemand()
                || compareListSignature() !== state.overlayCompareListSignature) {
                refreshCompareInPlace();
            }
            return;
        }
        if (compareStageShown() || assetIds.includes(overlay.assetId)
            || overlay.mediaSignature !== `s:${overlay.assetId}`) {
            renderInspectOverlay();
        }
    }

    function compareQueryRef(side) {
        return side === "B" ? "comparePickerQueryB" : "comparePickerQuery";
    }

    function compareDraftRef(side) {
        return side === "B" ? "comparePickerDraftB" : "comparePickerDraft";
    }

    // What a side's search box shows: its pending typing, else its applied query.
    function compareSearchBoxText(side) {
        const overlay = state.overlayState;
        const draft = overlay?.[compareDraftRef(side)];
        return typeof draft === "string" ? draft : (overlay?.[compareQueryRef(side)] || "");
    }

    // A side's pending typing becomes its applied query, without repainting.
    // True when the query changed.
    function adoptCompareDraft(side) {
        compareSearchSettles[side === "B" ? "B" : "A"].cancel();
        const overlay = state.overlayState;
        if (!overlay) return false;
        const draftKey = compareDraftRef(side);
        const draft = overlay[draftKey];
        overlay[draftKey] = null;
        const queryKey = compareQueryRef(side);
        if (typeof draft !== "string" || draft === (overlay[queryKey] || "")) return false;
        overlay[queryKey] = draft;
        return true;
    }

    // A side's pause ended, Enter was pressed or its box was emptied.
    function applyCompareDraft(side) {
        if (state.destroyed || !state.overlayState?.open || !adoptCompareDraft(side)) return;
        if (typeof state.overlayCompareChoosersRefresh === "function") {
            try { state.overlayCompareChoosersRefresh(); } catch (err) { console.warn("[gallery] compare choosers refresh failed", err); }
        }
    }

    // Opening or closing Inspect drops both sides' pending typing.
    function resetCompareSearchDrafts() {
        compareSearchSettles.A.cancel();
        compareSearchSettles.B.cancel();
        state.overlayState.comparePickerDraft = null;
        state.overlayState.comparePickerDraftB = null;
    }

    function compareSearchTokens(side) {
        const raw = state.overlayState?.[compareQueryRef(side)] || "";
        return new Set(String(raw).trim().split(/\s+/).filter(Boolean));
    }

    function compareSearchHasToken(side, token) {
        return compareSearchTokens(side).has(String(token || "").trim());
    }

    // Sets a side's query outright and drops its pending typing: a caller that
    // builds on the current query adopts the draft first (adoptCompareDraft).
    function setCompareQuery(side, value) {
        if (!state.overlayState) return;
        compareSearchSettles[side === "B" ? "B" : "A"].cancel();
        state.overlayState[compareDraftRef(side)] = null;
        state.overlayState[compareQueryRef(side)] = String(value || "");
        if (typeof state.overlayCompareChoosersRefresh === "function") {
            try { state.overlayCompareChoosersRefresh(); } catch (err) { console.warn("[gallery] compare choosers refresh failed", err); }
        }
        invalidateOverlayMetadata();
    }

    function toggleCompareSearchToken(side, token) {
        const normalized = String(token || "").trim();
        if (!normalized) return;
        // Pending typing counts, as in the main search.
        adoptCompareDraft(side);
        const tokens = Array.from(compareSearchTokens(side));
        const idx = tokens.indexOf(normalized);
        if (idx >= 0) tokens.splice(idx, 1);
        else tokens.push(normalized);
        setCompareQuery(side, tokens.join(" "));
    }

    // ---------- Tracked-metadata pin state ----------

    function pinSetsForSurface(_surface) {
        // Per-instance state (one gallery instance per host: dormant vs fullscreen).
        // Inspect overlay shares the fullscreen instance's pins because it is part of
        // the same gallery and reads `state.inspectorPins` directly.
        return state.inspectorPins;
    }

    function togglePinSection(entry, surface) {
        const pins = pinSetsForSurface(surface);
        const key = trackedSectionPinKey(entry);
        if (!key) return;
        if (pins.sections.has(key)) pins.sections.delete(key);
        else pins.sections.add(key);
        render();
        invalidateOverlayMetadata();
    }

    function togglePinField(entry, fieldKey, surface) {
        const pins = pinSetsForSurface(surface);
        const key = trackedFieldPinKey(entry, fieldKey);
        if (!key) return;
        if (pins.fields.has(key)) pins.fields.delete(key);
        else pins.fields.add(key);
        render();
        invalidateOverlayMetadata();
    }

    function isSectionPinned(entry, surface) {
        return pinSetsForSurface(surface).sections.has(trackedSectionPinKey(entry));
    }

    function isFieldPinned(entry, fieldKey, surface) {
        return pinSetsForSurface(surface).fields.has(trackedFieldPinKey(entry, fieldKey));
    }

    // ---------- Overlay metadata refresh hook ----------

    function invalidateOverlayMetadata() {
        const refresh = state.overlayMetadataRefresh;
        if (typeof refresh === "function") {
            try { refresh(); } catch (err) { console.warn("[gallery] overlay metadata refresh failed", err); }
        }
    }

    // ---------- Provenance detail demand ----------

    // One demand for the whole gallery: every asset whose metadata is on screen, plus the
    // preload window of the surface the user is moving through. The overlay's order wins
    // while it is open; the list's order otherwise.
    // `listOrder` lets render() pass the navigation list it already computed; filtering a
    // large list against an active metadata query is the expensive part of a render.
    function syncDetailDemand(listOrder = null) {
        if (state.destroyed) return;
        const displayed = [];
        let order = [];
        let currentId = "";
        let wrap = false;
        const overlay = state.overlayState;
        // An external overlay shows no asset: the list behind it keeps its window.
        const current = overlay.open && overlayPolicy().detailDemand ? currentOverlayAsset() : null;
        if (current) {
            if (compareStageShown()) {
                const side = overlay.compareCycleSide === "A" ? "A" : "B";
                const byId = (id) => data.assets.find((entry) => entry.asset_id === id) || null;
                // A side whose asset is gone falls back to `current` in the panels.
                displayed.push(byId(overlay.compareLeftAssetId) || current, byId(overlay.compareRightAssetId) || current);
                prepareMetadataSearch(parseAssetSearchQuery(overlay[compareQueryRef(side)] || ""));
                order = compareFilteredCandidates(side);
                currentId = side === "A" ? overlay.compareLeftAssetId : overlay.compareRightAssetId;
            } else {
                displayed.push(current);
                order = overlayAssets();
                currentId = current.asset_id;
            }
            wrap = true;
        }
        const inspected = !state.inspectorCollapsed && selectedAssetIdsList().length <= 1 ? selectedAsset() : null;
        if (inspected) displayed.push(inspected);
        if (!current) {
            order = listOrder || navigableAssets();
            currentId = state.selectedAssetId || "";
        }
        detailLoader.sync({ projectId: detailProjectId(), displayed: displayed.filter(Boolean), order, currentId, wrap });
    }

    // Details arrived (or failed): repaint only the metadata that shows those assets, once.
    function handleDetailArrivals(assetIds) {
        if (state.destroyed) return;
        const ids = new Set(assetIds);
        const inspector = state.detailMetadataRefresh;
        if (inspector?.slot?.isConnected && ids.has(inspector.assetId)) {
            try { inspector.build(); } catch (err) { console.warn("[gallery] inspector metadata refresh failed", err); }
        }
        const overlay = state.overlayState;
        if (overlay.open && overlay.showMetadata) {
            // Degraded compare draws one panel for the current asset, so all three count.
            const shown = [overlay.assetId, overlay.compareLeftAssetId, overlay.compareRightAssetId];
            if (shown.some((id) => id && ids.has(id))) invalidateOverlayMetadata();
        }
        syncDetailDemand();
    }

    // The search projection settled (ready, error, or restarting on a newer list).
    function handleSearchProjectionChange() {
        if (state.destroyed) return;
        // Plain words re-render too: their metadata matches join the name matches.
        if (queryDemand(parseAssetSearchQuery(state.query)) && !searchUpdateChangedNothing()) render();
        if (comparePickerHasProjectionDemand()) {
            if (typeof state.overlayCompareChoosersRefresh === "function") {
                try { state.overlayCompareChoosersRefresh({ searchSettled: true }); } catch (err) { console.warn("[gallery] compare choosers refresh failed", err); }
            }
        }
    }

    // ---------- Tracked-metadata click / contextmenu handlers ----------

    function handleTrackedFieldClick(event, info, surface) {
        if (!info || !info.fieldKey) return;
        event?.stopPropagation();
        const token = fieldSearchToken(info.filterFieldKey ?? info.fieldKey, info.value, { encoded: !!info.valueEncoded });
        if (compareModeActive()) {
            toggleCompareSearchToken("A", token);
            return;
        }
        toggleSearchToken(token);
    }

    function handleTrackedFieldContextMenu(event, info, surface) {
        if (!info || !info.fieldKey) return;
        event?.preventDefault();
        event?.stopPropagation();
        const token = fieldSearchToken(info.filterFieldKey ?? info.fieldKey, info.value, { encoded: !!info.valueEncoded });
        if (compareModeActive()) {
            toggleCompareSearchToken("B", token);
            return;
        }
        const items = trackedFieldContextMenuItems(info, surface, token);
        showContextMenu(event.clientX, event.clientY, items);
    }

    function handleTrackedSectionContextMenu(event, entry, surface, kind) {
        event?.preventDefault();
        event?.stopPropagation();
        if (compareModeActive()) return; // no section context menu in compare mode
        const items = trackedSectionContextMenuItems(entry, surface, kind);
        showContextMenu(event.clientX, event.clientY, items);
    }

    function showCopyMenu(event, copy) {
        event.preventDefault();
        event.stopPropagation();
        showContextMenu(event.clientX, event.clientY, [copyMenuItem(copy)]);
    }

    function attachCopyToElement(host, copy, label, onContextMenu = null) {
        host.style.position = "relative";
        // Hover reveals Copy only in Compare, where right-click is the B filter and
        // the button is the only copy path. Elsewhere right-click already offers
        // Copy value, and a button flashing on every hovered card is noise; keyboard
        // focus still reveals it on every surface.
        if (compareModeActive()) host.style.paddingRight = "42px";
        const button = style(document.createElement("button"),
            "appearance:none;position:absolute;right:4px;top:4px;z-index:1;" +
            "padding:2px 4px;border-radius:4px;border:1px solid rgba(143,192,240,0.4);" +
            "background:#1d2b38;color:#dce8f2;font-size:9px;cursor:pointer;" +
            "opacity:0;pointer-events:none;transition:opacity 120ms;");
        button.type = "button";
        button.textContent = "Copy";
        button.title = copy.label;
        button.setAttribute("aria-label", copy.kind === "raw"
            ? "Copy raw widget text for " + label : "Copy " + label + " value");
        button.disabled = copy.kind === "unavailable";
        button.addEventListener("mousedown", (event) => event.stopPropagation());
        button.addEventListener("click", (event) => {
            event.preventDefault();
            event.stopPropagation();
            if (!button.disabled) copyToClipboardSafe(copy.text);
        });
        button.addEventListener("contextmenu", (event) => {
            if (onContextMenu) onContextMenu(event);
            else showCopyMenu(event, copy);
        });
        host.appendChild(button);
        let hovered = false;
        const syncReveal = () => {
            const visible = (hovered && compareModeActive()) || host.contains(document.activeElement);
            button.style.opacity = visible ? "1" : "0";
            button.style.pointerEvents = visible ? "auto" : "none";
        };
        host.addEventListener("mouseenter", () => { hovered = true; syncReveal(); });
        host.addEventListener("mouseleave", () => { hovered = false; syncReveal(); });
        host.addEventListener("focusin", syncReveal);
        host.addEventListener("focusout", () => queueMicrotask(syncReveal));
        host.addEventListener("contextmenu", (event) => {
            if (onContextMenu) onContextMenu(event);
            else showCopyMenu(event, copy);
        });
        return host;
    }

    function makeMetaCell(label, value, options = {}) {
        const displayValue = String(value ?? "-");
        const cell = style(document.createElement("div"),
            "padding:6px;border-radius:6px;background:rgba(255,255,255,0.03);" +
            "border:1px solid transparent;min-width:0;");
        const title = style(document.createElement("div"),
            "color:#7f8b96;margin-bottom:2px;font-size:10px;");
        title.textContent = label;
        const content = style(document.createElement("div"),
            "color:#ececec;font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;");
        content.textContent = displayValue;
        cell.addEventListener("mouseenter", () => {
            if (content.scrollWidth <= content.clientWidth) return;
            content.style.whiteSpace = "normal";
            content.style.wordBreak = "break-word";
            content.style.maxHeight = "140px";
            content.style.overflow = "auto";
            content.style.textOverflow = "clip";
        });
        cell.addEventListener("mouseleave", () => {
            content.style.whiteSpace = "nowrap";
            content.style.wordBreak = "";
            content.style.maxHeight = "";
            content.style.overflow = "hidden";
            content.style.textOverflow = "ellipsis";
        });
        cell.append(title, content);
        const copy = options.copy || { kind: "value", label: "Copy value", text: displayValue };
        return attachCopyToElement(cell, copy, label, options.onContextMenu);
    }

    async function copyToClipboardSafe(text) {
        const value = String(text == null ? "" : text);
        try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(value);
                return true;
            }
        } catch (err) {
            console.warn("[gallery] clipboard API failed", err);
        }
        if (fallbackCopy(value)) return true;
        notifyError("Could not copy to clipboard");
        return false;
    }

    function fallbackCopy(value) {
        let ta = null;
        const previousFocus = document.activeElement;
        try {
            ta = document.createElement("textarea");
            ta.value = value;
            ta.style.position = "fixed";
            ta.style.left = "-9999px";
            document.body.appendChild(ta);
            ta.select();
            return document.execCommand("copy") === true;
        } catch (err) {
            console.warn("[gallery] copy fallback failed", err);
            return false;
        } finally {
            ta?.remove();
            if (previousFocus?.isConnected) {
                try { previousFocus.focus({ preventScroll: true }); } catch { /* focus may have moved */ }
            }
        }
    }

    function copyMenuItem(copy) {
        return {
            label: copy.label,
            disabled: copy.kind === "unavailable",
            action: () => copyToClipboardSafe(copy.text),
        };
    }

    function trackedFieldContextMenuItems(info, surface, token) {
        const entry = info.entry;
        const fieldKey = info.fieldKey;
        const pinned = isFieldPinned(entry, fieldKey, surface);
        const tokenActive = searchHasToken(token);
        const copies = info.displayKind === "power_lora_row"
            ? resolvePowerLoraRowCopies(entry, info.rowIndex, fieldKey)
            : null;
        const copyItems = copies
            ? [copyMenuItem(copies.name), copyMenuItem(copies.row)]
            : [copyMenuItem(resolveTrackedFieldCopy(entry, fieldKey))];
        return [
            ...copyItems,
            {
                label: pinned ? "Unpin from top" : "Pin to top",
                action: () => togglePinField(entry, fieldKey, surface),
            },
            {
                label: tokenActive ? "Clear filter" : "Filter by this field",
                action: () => toggleSearchToken(token),
            },
        ];
    }

    function trackedSectionContextMenuItems(entry, surface, kind) {
        const pinned = isSectionPinned(entry, surface);
        const items = [];
        if (kind === "raw") {
            items.push(copyMenuItem({ kind: "value", label: "Copy raw widget text", text: entry.raw_widget_text || "" }));
        } else {
            // Section header: copy a useful summary depending on display_type.
            if (entry.display_type === "power_loras" || entry.display_type === "native_lora_stack") {
                items.push(copyMenuItem(resolvePowerLoraNamesCopy(entry)));
            } else {
                items.push({
                    label: "Copy raw widget text",
                    action: () => copyToClipboardSafe(entry.raw_widget_text || ""),
                });
            }
        }
        items.push({
            label: pinned ? "Unpin section from top" : "Pin section to top",
            action: () => togglePinSection(entry, surface),
        });
        return items;
    }

    function sortAssetsByMode(assets, sortMode) {
        return [...assets].sort((left, right) => {
            if (sortMode === "oldest") {
                return assetImportedAt(left) - assetImportedAt(right) || compareStrings(assetDisplayName(left), assetDisplayName(right));
            }
            if (sortMode === "name") {
                return compareStrings(assetDisplayName(left), assetDisplayName(right)) || (assetImportedAt(right) - assetImportedAt(left));
            }
            if (sortMode === "type") {
                return compareStrings(left.asset_type, right.asset_type) || compareStrings(assetDisplayName(left), assetDisplayName(right));
            }
            if (sortMode === "duration") {
                return assetDurationSortValue(right) - assetDurationSortValue(left) || compareStrings(assetDisplayName(left), assetDisplayName(right));
            }
            if (sortMode === "resolution") {
                return assetResolutionSortValue(right) - assetResolutionSortValue(left) || compareStrings(assetDisplayName(left), assetDisplayName(right));
            }
            return assetImportedAt(right) - assetImportedAt(left) || compareStrings(assetDisplayName(left), assetDisplayName(right));
        });
    }

    function sortAssets(assets) {
        return sortAssetsByMode(assets, state.sortMode);
    }

    function filteredAssets() {
        return sortAssets(data.assets.filter((asset) => !isTrashed(asset) && assetMatchesCurrentFilter(asset)));
    }

    function trashedAssets() {
        return data.assets
            .filter((asset) => isTrashed(asset) && assetMatchesCurrentFilter(asset))
            .sort((left, right) => {
                return assetImportedAt({ imported_at: right.trashed_at }) - assetImportedAt({ imported_at: left.trashed_at })
                    || compareStrings(assetDisplayName(left), assetDisplayName(right));
            });
    }

    function folderAssets(folderName, assets) {
        return assets.filter((asset) => normalizeFolderName(asset.folder || "") === normalizeFolderName(folderName));
    }

    function visibleNavigableAssets(assets) {
        if (state.viewMode === "flat") return assets;
        return assets.filter((asset) => !isFolderCollapsed(asset.folder) && !isAncestorCollapsed(asset.folder));
    }

    function visibleTrashedAssets() {
        return isFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY) ? [] : trashedAssets();
    }

    function activeNavigableAssets() {
        return visibleNavigableAssets(filteredAssets());
    }

    function navigableAssets() {
        return [...activeNavigableAssets(), ...visibleTrashedAssets()];
    }

    function successorAssetIdAfterRemoval(assetIds, assets = activeNavigableAssets(), anchorAssetId = state.selectedAssetId) {
        const removedIds = new Set((assetIds || []).filter(Boolean));
        if (!removedIds.size || !assets.length) return "";

        const removedIndexes = [];
        for (let index = 0; index < assets.length; index += 1) {
            if (removedIds.has(assets[index]?.asset_id)) removedIndexes.push(index);
        }
        if (!removedIndexes.length) {
            return assets.find((asset) => !removedIds.has(asset.asset_id))?.asset_id || "";
        }

        const anchorIndex = removedIds.has(anchorAssetId)
            ? assets.findIndex((asset) => asset.asset_id === anchorAssetId)
            : -1;
        const startIndex = anchorIndex >= 0 ? anchorIndex : Math.max(...removedIndexes);
        for (let index = startIndex + 1; index < assets.length; index += 1) {
            if (!removedIds.has(assets[index]?.asset_id)) return assets[index].asset_id;
        }
        for (let index = startIndex - 1; index >= 0; index -= 1) {
            if (!removedIds.has(assets[index]?.asset_id)) return assets[index].asset_id;
        }
        return "";
    }

    function selectedAssetIdsList() {
        const validIds = new Set(data.assets.map((asset) => asset.asset_id));
        return Array.from(state.selectedAssetIds).filter((assetId) => validIds.has(assetId));
    }

    function selectedAssets() {
        const ids = new Set(selectedAssetIdsList());
        return data.assets.filter((asset) => ids.has(asset.asset_id));
    }

    function normalizeSelection(assetIds, primaryAssetId = "") {
        const validIds = new Set(data.assets.map((asset) => asset.asset_id));
        const nextIds = [];
        const seen = new Set();

        for (const rawId of assetIds || []) {
            const assetId = String(rawId || "").trim();
            if (!assetId || !validIds.has(assetId) || seen.has(assetId)) continue;
            nextIds.push(assetId);
            seen.add(assetId);
        }

        let primaryId = String(primaryAssetId || "").trim();
        if (primaryId && validIds.has(primaryId) && !seen.has(primaryId)) {
            nextIds.push(primaryId);
            seen.add(primaryId);
        }
        if (!seen.has(primaryId)) {
            primaryId = nextIds[nextIds.length - 1] || "";
        }

        return { ids: nextIds, primaryId };
    }

    function applySelectionState(assetIds, primaryAssetId = "") {
        const { ids, primaryId } = normalizeSelection(assetIds, primaryAssetId);
        state.selectedAssetIds = new Set(ids);
        state.selectedAssetId = primaryId;
        state.focusedAssetId = primaryId || ids[0] || "";
        state.allowAutoFocus = ids.length > 0;
        return data.assets.find((item) => item.asset_id === state.selectedAssetId) || null;
    }

    function selectedAsset() {
        return data.assets.find((item) => item.asset_id === state.selectedAssetId) || null;
    }

    function ensureFocusedAsset(assets) {
        const navigable = Array.isArray(assets) ? assets : navigableAssets();
        if (!navigable.length) {
            state.focusedAssetId = "";
            return navigable;
        }
        if (navigable.some((asset) => asset.asset_id === state.focusedAssetId)) return navigable;
        if (state.allowAutoFocus) state.focusedAssetId = navigable[0].asset_id;
        return navigable;
    }

    function applySelection(assetIds, primaryAssetId, options = {}) {
        const { focusList = false, scrollIntoView = false } = options;
        const asset = applySelectionState(assetIds, primaryAssetId);

        if (state.selectedAssetIds.size > 1) {
            clearUsageView();
            render();
        } else if (!asset) {
            clearUsageView();
            render();
        } else if (state.showingUsagesFor && state.showingUsagesFor !== asset.asset_id) {
            void openUsageView(asset);
        } else {
            render();
        }

        if (focusList) {
            requestAnimationFrame(() => {
                // A text Inspect opened since (the second click, the menu) has the keys.
                if (state.overlayState.textBox?.isConnected) return;
                listScroller.focus({ preventScroll: true });
            });
        }
        if (scrollIntoView && asset) {
            scrollAssetIntoView(asset.asset_id);
        }
        return asset;
    }

    function selectAsset(assetId, options = {}) {
        state.selectionAnchorAssetId = assetId || "";
        return applySelection(assetId ? [assetId] : [], assetId, options);
    }

    function revealAsset(assetId, options = {}) {
        const asset = data.assets.find((entry) => entry.asset_id === assetId);
        if (!asset) return null;

        if (state.type !== "all" && state.type !== asset.asset_type) {
            state.type = asset.asset_type;
        }
        if (!assetMatchesCurrentScope(asset) && state.scopeMode !== "all") {
            state.scopeMode = "all";
            persistScopeMode();
        }
        // Pending typing counts; the selection below paints it.
        adoptTypedSearch();
        if (!assetMatchesCurrentFilter(asset) && state.query) {
            state.query = "";
            searchInput.value = "";
        }
        if (options.openInspector && state.inspectorCollapsed) {
            state.inspectorCollapsed = false;
            persistInspectorCollapsed();
        }
        if (options.clearUsageView !== false) {
            clearUsageView();
        }
        revealAssetFolder(asset);
        return applySelection([asset.asset_id], asset.asset_id, {
            focusList: options.focusList !== false,
            scrollIntoView: options.scrollIntoView !== false,
        });
    }

    function toggleAssetSelection(assetId, options = {}) {
        state.selectionAnchorAssetId = assetId || "";
        const nextIds = new Set(selectedAssetIdsList());
        if (nextIds.has(assetId)) {
            nextIds.delete(assetId);
        } else {
            nextIds.add(assetId);
        }
        const ids = Array.from(nextIds);
        const primaryId = nextIds.has(assetId) ? assetId : (ids[ids.length - 1] || "");
        return applySelection(ids, primaryId, options);
    }

    function selectAssetRange(assetId, assets, options = {}) {
        const navigableAssets = visibleNavigableAssets(assets);
        const anchorId = state.selectionAnchorAssetId || state.selectedAssetId || state.focusedAssetId;
        if (!anchorId) return selectAsset(assetId, options);

        const startIndex = navigableAssets.findIndex((asset) => asset.asset_id === anchorId);
        const endIndex = navigableAssets.findIndex((asset) => asset.asset_id === assetId);
        if (startIndex < 0 || endIndex < 0) return selectAsset(assetId, options);

        const [from, to] = startIndex <= endIndex
            ? [startIndex, endIndex]
            : [endIndex, startIndex];
        const rangeIds = navigableAssets.slice(from, to + 1).map((asset) => asset.asset_id);
        return applySelection(rangeIds, assetId, options);
    }

    function handleAssetActivation(assetId, event, assets, options = {}) {
        if ((event?.ctrlKey || event?.metaKey) && !event?.shiftKey) {
            return toggleAssetSelection(assetId, options);
        }
        if (event?.shiftKey) {
            return selectAssetRange(assetId, assets, options);
        }
        if (state.manageMode) {
            return toggleAssetSelection(assetId, options);
        }
        return selectAsset(assetId, options);
    }

    // A row's click activates it, and the second click of a double-click opens
    // Inspect. Firefox sends no `dblclick` when the first click redrew the row, so the
    // click count decides. The first click can scroll the list under a pointer that
    // stays: the asset it was on is the one meant, not the row that is there now. That
    // counts only soon after it: a first click on something else is not remembered here.
    const SCROLLED_ROW_MAX_MS = 1000;
    let lastRowClick = { assetId: "", at: 0 };
    function bindRowActivation(row, asset, visibleAssets) {
        row.addEventListener("click", (event) => {
            const first = event.detail === 2
                && (lastRowClick.assetId === asset.asset_id || event.timeStamp - lastRowClick.at < SCROLLED_ROW_MAX_MS)
                ? lastRowClick.assetId : "";
            lastRowClick = { assetId: asset.asset_id, at: event.timeStamp };
            if (!first || first === asset.asset_id) {
                handleAssetActivation(asset.asset_id, event, visibleAssets, { focusList: true, scrollIntoView: true });
            }
            if (first) openInspectOverlay(shownAsset(first));
        });
    }

    function clearSelection(options = {}) {
        const { renderNow = true } = options;
        state.selectedAssetIds = new Set();
        state.selectedAssetId = "";
        state.selectionAnchorAssetId = "";
        state.focusedAssetId = "";
        state.allowAutoFocus = false;
        clearUsageView();
        if (renderNow) render();
    }

    function reduceSelectionToPrimary(options = {}) {
        const currentIds = selectedAssetIdsList();
        const primaryId = currentIds.includes(state.selectedAssetId)
            ? state.selectedAssetId
            : (currentIds[currentIds.length - 1] || "");
        if (!primaryId) {
            clearSelection(options);
            return null;
        }
        state.selectionAnchorAssetId = primaryId;
        return applySelection([primaryId], primaryId, options);
    }

    function updateLayout() {
        const width = root.clientWidth || root.offsetWidth || 0;
        const singleColumn = state.inspectorCollapsed || (width > 0 && width < 520);
        if (singleColumn && !state.inspectorCollapsed) {
            content.style.gridTemplateColumns = "minmax(0,1fr)";
            content.style.gridTemplateRows = "minmax(0,1.5fr) minmax(0,1fr)";
            detailPane.style.display = "flex";
        } else if (singleColumn) {
            content.style.gridTemplateColumns = "minmax(0,1fr)";
            content.style.gridTemplateRows = "minmax(0,1fr)";
            detailPane.style.display = "none";
        } else {
            content.style.gridTemplateColumns = "minmax(0,1.2fr) minmax(260px,1fr)";
            content.style.gridTemplateRows = "minmax(0,1fr)";
            detailPane.style.display = "flex";
        }
    }

    function updateAsset(updatedAsset) {
        if (!updatedAsset?.asset_id) return;
        const idx = data.assets.findIndex((asset) => asset.asset_id === updatedAsset.asset_id);
        if (idx >= 0) {
            data.assets[idx] = { ...data.assets[idx], ...updatedAsset };
        }
        const folder = normalizeFolderName(updatedAsset.folder || "");
        if (folder && !data.folders.includes(folder)) {
            data.folders = [...data.folders, folder].sort(compareStrings);
        }
    }

    function removeAssetsByIds(assetIds) {
        const ids = new Set((assetIds || []).filter(Boolean));
        if (!ids.size) return;
        data.assets = data.assets.filter((asset) => !ids.has(asset.asset_id));
        const nextSelectedIds = selectedAssetIdsList().filter((assetId) => !ids.has(assetId));
        const nextPrimaryId = ids.has(state.selectedAssetId)
            ? (nextSelectedIds[nextSelectedIds.length - 1] || "")
            : state.selectedAssetId;
        applySelectionState(nextSelectedIds, nextPrimaryId);
        if (!state.selectedAssetId && ids.has(state.focusedAssetId)) state.focusedAssetId = "";
        if (ids.has(state.showingUsagesFor)) clearUsageView();
        state.allowAutoFocus = true;
    }

    // ── Paint-first asset writes ─────────────────────────────────────────
    //
    // Favorite, rename, folder, trash and restore paint at once and save in the
    // background. The list the host last delivered stays the only authority:
    // the gallery shows it plus its own pending patches, in the order they were
    // made. A patch leaves when its write settles. An accepted write folds the
    // server's values into the acknowledged baseline; a failed one is simply
    // dropped, so a rollback needs no network and can only land on a value the
    // server acknowledged -- even when an earlier write in the same burst failed
    // too. Hosts and every other consumer never see the patches.
    const assetPatches = new Map();      // asset_id -> [{ gen, fields }]
    const assetAckedFields = new Map();  // asset_id -> acknowledged values of patched keys
    let assetPatchGen = 0;
    // Every gallery-originated metadata, folder and trash write runs through
    // one serial chain. The fetch patch stamps `If-Match` from the last version
    // this page saw, so two overlapping writes would refuse each other; in
    // order, each carries the version the previous one produced. Imports and
    // replacements stay outside it: their uploads are exempt from `If-Match`.
    let assetWriteChain = Promise.resolve();
    // The one "Removed from Favorites" notice with Undo this gallery shows: a
    // newer removal replaces it, and a failed write, a project change and
    // teardown take it down.
    let favoriteRemovalNotice = null;
    let favoriteRemovalSeq = 0;

    function skippedAssetWrite(message) {
        const error = new Error(message);
        error.code = "asset_write_skipped";
        return error;
    }

    // `cutoffLabel` names a write a ComfyUI run reads (Run Marks the Cutoff, Part
    // 1.2): its plain cutoff item opens now, at enqueue, so a Run pressed while it
    // waits in this chain waits for it; `task(item)` hands it to the host's write.
    // A write skipped or refused before it was sent ends it unsent.
    // A write made after a Run waits for that run's pin outside the chain (Part
    // 2.4), so it never holds back one made before the click; it joins the chain's
    // tail once its hold ends, in the order it was made.
    function enqueueAssetWrite(task, { cutoffLabel = "" } = {}) {
        const projectDir = currentProjectDir();
        const item = cutoffLabel ? options.openCutoffItem?.(cutoffLabel) || null : null;
        const chained = () => {
            const step = assetWriteChain.then(() => {
                // Queued behind a write that outlived its project: never send it to
                // whichever project the host holds now. A gallery torn down mid-chain
                // still sends -- the author's paint was their intent.
                if (currentProjectDir() !== projectDir) {
                    throw skippedAssetWrite("The project changed before the change was saved.");
                }
                return task(item);
            });
            assetWriteChain = step.catch(() => {});
            return step;
        };
        let held = null;
        try {
            held = item?.whenReleased?.() || null;
        } catch (_error) {
            held = null;
        }
        const run = held ? held.then(chained) : chained();
        if (item) run.then(() => item.end?.(), () => item.end?.());
        return run;
    }

    /**
     * What the server holds for this asset: the list's record with each
     * pending key at its acknowledged value. When a queued write's turn comes,
     * every write ahead of it has settled, so this is the state that write
     * really lands on -- not what an earlier paint promised.
     */
    function acknowledgedAsset(assetId) {
        const record = shownAsset(assetId);
        return record ? { ...record, ...assetAckedFields.get(assetId) } : null;
    }

    /** Permanent deletion only reaches assets the server holds in Trash: the
     *  trash a delete was confirmed after may itself have failed since. */
    function requireAcknowledgedTrash(assetIds) {
        if (assetIds.some((assetId) => !isTrashed(acknowledgedAsset(assetId)))) {
            throw skippedAssetWrite("Nothing was deleted: an asset was no longer in Trash.");
        }
    }

    function shownAsset(assetId) {
        return data.assets.find((entry) => entry.asset_id === assetId) || null;
    }

    function patchedAsset(record) {
        const patches = assetPatches.get(record?.asset_id);
        if (!patches?.length) return record;
        let shown = { ...record, ...assetAckedFields.get(record.asset_id) };
        for (const patch of patches) shown = { ...shown, ...patch.fields };
        return shown;
    }

    function showAssetAt(index, asset) {
        data.assets[index] = asset;
        const folder = normalizeFolderName(asset.folder || "");
        if (folder && !data.folders.includes(folder)) {
            data.folders = [...data.folders, folder].sort(compareStrings);
        }
    }

    /** Paint `fields` onto an asset; the patch's id, or null when it is not listed. */
    function paintAssetPatch(assetId, fields) {
        const index = data.assets.findIndex((entry) => entry.asset_id === assetId);
        if (index < 0) return null;
        const record = data.assets[index];
        // A key's acknowledged value is what it shows before its first pending
        // patch; a key already patched keeps the baseline it has.
        const acked = assetAckedFields.get(assetId) || {};
        for (const key of Object.keys(fields)) {
            if (!Object.prototype.hasOwnProperty.call(acked, key)) acked[key] = record[key];
        }
        assetAckedFields.set(assetId, acked);
        const gen = ++assetPatchGen;
        const patches = assetPatches.get(assetId) || [];
        patches.push({ gen, fields: { ...fields } });
        assetPatches.set(assetId, patches);
        const folder = normalizeFolderName(fields.folder || "");
        const addedFolder = !!folder && !data.folders.includes(folder);
        patches[patches.length - 1].addedFolder = addedFolder ? folder : "";
        showAssetAt(index, patchedAsset(record));
        // No mutation-epoch mark here: a list that lands mid-chain is painted
        // over (`overlayPendingAssetPatches`), and the host marks at send and at
        // acknowledgement. A third mark per edit only superseded detail reads.
        return gen;
    }

    /**
     * Settle one patch. `accepted` is the server's values for its keys (a key
     * it omits is taken as written), or null to drop the patch. Returns whether
     * what the asset shows changed.
     */
    function settleAssetPatch(assetId, gen, accepted) {
        const patches = assetPatches.get(assetId);
        const at = patches ? patches.findIndex((patch) => patch.gen === gen) : -1;
        if (at < 0) return false;
        const [patch] = patches.splice(at, 1);
        const acked = assetAckedFields.get(assetId) || {};
        if (accepted) {
            for (const key of Object.keys(patch.fields)) {
                acked[key] = accepted[key] !== undefined ? accepted[key] : patch.fields[key];
            }
        }
        if (!patches.length) {
            assetPatches.delete(assetId);
            assetAckedFields.delete(assetId);
        }
        const index = data.assets.findIndex((entry) => entry.asset_id === assetId);
        if (index < 0) return false;
        const before = data.assets[index];
        const next = patches.length ? patchedAsset(before) : { ...before, ...acked };
        showAssetAt(index, next);
        // A folder only this dropped paint created goes with it.
        if (!accepted && patch.addedFolder && !data.assets.some((entry) =>
                !isTrashed(entry) && normalizeFolderName(entry.folder || "") === patch.addedFolder)) {
            data.folders = data.folders.filter((folder) => folder !== patch.addedFolder);
        }
        // The server's trash time differs from the painted one by milliseconds;
        // that alone is not worth a second full rebuild.
        return Object.keys(acked).some((key) => before[key] !== next[key]
            && !(key === "trashed_at" && before[key] && next[key]));
    }

    function settleAssetPatches(gens, acceptedFor = null) {
        let changed = false;
        for (const [assetId, gen] of gens) {
            changed = settleAssetPatch(assetId, gen, acceptedFor ? acceptedFor(assetId) || {} : null) || changed;
        }
        return changed;
    }

    /** A list from the host is newer truth: it becomes the baseline, and every
     *  pending patch is painted over it again, so a refresh landing mid-burst
     *  cannot flip a star back. */
    function overlayPendingAssetPatches() {
        for (const assetId of assetPatches.keys()) {
            const index = data.assets.findIndex((entry) => entry.asset_id === assetId);
            if (index < 0) continue;
            const record = data.assets[index];
            const acked = assetAckedFields.get(assetId) || {};
            for (const key of Object.keys(acked)) acked[key] = record[key];
            showAssetAt(index, patchedAsset(record));
        }
    }

    function pickDefined(source, keys) {
        const picked = {};
        for (const key of keys) {
            if (source && source[key] !== undefined) picked[key] = source[key];
        }
        return picked;
    }

    // Mirrors `_trash_project_asset` / `_restore_project_asset` for the paint;
    // the server's answer replaces these values when it arrives.
    function trashedAssetFields(asset) {
        return {
            folder: "",
            trashed_at: new Date().toISOString(),
            trash_previous_folder: isTrashed(asset)
                ? (asset.trash_previous_folder || "") : normalizeFolderName(asset.folder),
        };
    }

    function restoredAssetFields(asset) {
        return {
            folder: normalizeFolderName(asset.trash_previous_folder || ""),
            trashed_at: "",
            trash_previous_folder: "",
        };
    }

    function renderAfterAssetPaint(assetIds = []) {
        if (state.destroyed) return;
        render();
        syncOverlayWithAssets(assetIds);
    }

    /**
     * "It failed" and "it could not be confirmed" are different claims. A
     * failure without an HTTP status never delivered its answer: the change may
     * be saved. The patch is dropped either way; that case says so and lets a
     * fresh list decide.
     */
    function reportAssetWriteFailure(error, message) {
        if (error?.code === "asset_write_skipped") {
            notifyWarning(error.message, { source: "gallery-asset-skipped" });
            return;
        }
        console.warn("[Sonder] Asset write failed:", error);
        if (!Number.isInteger(error?.status)) {
            notifyWarning("The change could not be confirmed. Reloading the asset list.",
                { source: "gallery-asset-unconfirmed", detail: error?.message || null });
            void options.onRequestAssetListRefresh?.({ reason: "gallery_write_unconfirmed" });
            return;
        }
        notifyError(message, { source: "gallery-asset-write", detail: error?.message || null });
    }

    /**
     * Explicit Refresh: the Refresh button, the background menu's Refresh and
     * its Retry. The host's `onRefresh({ explicit: true })` rejects only for a
     * transport failure in the project still open; a project switch, a stale
     * answer or a deferral resolves. The list is never touched on failure: it
     * stays the last one loaded. Implicit refreshes (after Import, a move or a
     * drop) call `onRefresh()` without the flag and stay silent.
     */
    async function runExplicitRefresh() {
        if (!options.onRefresh || state.destroyed || state.explicitRefreshRunning) return;
        const projectDir = currentProjectDir();
        state.explicitRefreshRunning = true;
        setBusyButton(refreshBtn, true, "Refreshing...", "Refresh");
        try {
            await options.onRefresh({ explicit: true });
            dismissRefreshFailure();
        } catch (error) {
            reportRefreshFailure(error, projectDir);
        } finally {
            state.explicitRefreshRunning = false;
            setBusyButton(refreshBtn, false, "Refreshing...", "Refresh");
        }
    }

    // One notification slot per gallery instance: two galleries on a page (two
    // canvas cards, or a card and fullscreen) must not merge their failures,
    // retarget each other's Retry or dismiss each other's notice.
    const refreshNoticeSource = `gallery-refresh:${detailOwnerBase}`;

    function dismissRefreshFailure() {
        const handle = state.refreshFailureNotice;
        state.refreshFailureNotice = null;
        state.refreshFailureProjectDir = "";
        try { handle?.dismiss?.(); } catch (error) { console.warn("[Sonder] Notice dismiss failed:", error); }
    }

    // The one reporter for an explicit Refresh's failure, also called by a
    // host replaying an explicit Refresh it deferred behind pending edits.
    function reportRefreshFailure(error, projectDir = currentProjectDir()) {
        if (state.destroyed || projectDir !== currentProjectDir()) return;
        console.warn("[Sonder] Asset refresh failed:", error);
        const code = error?.code || error?.payload?.code || "";
        state.refreshFailureProjectDir = projectDir;
        state.refreshFailureNotice = notifyError(refreshFailureMessage(error), {
            source: refreshNoticeSource,
            detail: error?.message || null,
            // Unreadable storage is the server's problem: retrying can't fix it.
            // Retry belongs to the project it failed in; after a switch it only
            // closes the notice.
            onRetry: code === "project_storage_unreadable" ? null : () => {
                if (currentProjectDir() !== projectDir) {
                    dismissRefreshFailure();
                    return;
                }
                void runExplicitRefresh();
            },
        });
    }

    function noteRefreshPending() {
        if (state.destroyed) return;
        notifyInfo("Assets will refresh once your edits have saved.", { source: refreshNoticeSource });
    }

    function folderContainsPath(folderName, candidate) {
        const normalizedFolder = normalizeFolderName(folderName);
        const normalizedCandidate = normalizeFolderName(candidate);
        if (!normalizedFolder || !normalizedCandidate) return false;
        return normalizedCandidate === normalizedFolder || normalizedCandidate.startsWith(`${normalizedFolder}/`);
    }

    function renameFolderPath(folderName, oldFolder, newFolder) {
        const normalizedFolder = normalizeFolderName(folderName);
        const normalizedOld = normalizeFolderName(oldFolder);
        const normalizedNew = normalizeFolderName(newFolder);
        if (!normalizedFolder || !normalizedOld) return normalizedFolder;
        if (normalizedFolder === normalizedOld) return normalizedNew;
        if (normalizedFolder.startsWith(`${normalizedOld}/`)) {
            return `${normalizedNew}/${normalizedFolder.slice(normalizedOld.length).replace(/^\/+/, "")}`.replace(/^\/+|\/+$/g, "");
        }
        return normalizedFolder;
    }

    function renameFolderLocally(oldFolder, newFolder, nextFolders = null) {
        // An asset in Trash from the folder restores into its new name, as the
        // server renames it (`_rename_project_asset_folder`, write pipeline Phase 5).
        data.assets = data.assets.map((asset) => ({
            ...asset,
            folder: renameFolderPath(asset.folder || "", oldFolder, newFolder),
            ...(isTrashed(asset) && asset.trash_previous_folder ? {
                trash_previous_folder: renameFolderPath(asset.trash_previous_folder, oldFolder, newFolder),
            } : {}),
        }));
        if (Array.isArray(nextFolders)) {
            data.folders = nextFolders.map(normalizeFolderName).filter(Boolean).sort(compareStrings);
        } else {
            data.folders = data.folders
                .map((folder) => renameFolderPath(folder, oldFolder, newFolder))
                .filter(Boolean)
                .sort(compareStrings);
        }
    }

    function removeFolderLocally(folderName) {
        data.folders = data.folders
            .filter((folder) => !folderContainsPath(folderName, folder))
            .sort(compareStrings);
    }

    function folderAssetsRecursive(folderName) {
        return data.assets.filter((asset) => folderContainsPath(folderName, asset.folder || ""));
    }

    function resetUsageState(assetId = "") {
        state.showingUsagesFor = assetId;
        state.usageLoading = false;
        state.usageError = "";
        state.usageData = null;
    }

    function clearUsageView() {
        resetUsageState("");
    }

    function summarizeUsageTypes(usages) {
        const counts = {
            clip: 0,
            audio_track: 0,
            guide_frame: 0,
            generation_job: 0,
            reference_member: 0,
        };
        for (const usage of usages || []) {
            if (Object.prototype.hasOwnProperty.call(counts, usage?.type)) {
                counts[usage.type] += 1;
            }
        }
        counts.total = counts.clip + counts.audio_track + counts.guide_frame + counts.generation_job + counts.reference_member;
        return counts;
    }

    function usageTypeLabel(type) {
        if (type === "clip") return "Clip";
        if (type === "audio_track") return "Audio Track";
        if (type === "guide_frame") return "Guide Frame";
        if (type === "generation_job") return "Generation Job";
        if (type === "reference_member") return "Reference Member";
        return "Usage";
    }

    function usagePositionLabel(usage) {
        if (!usage) return "";
        if (usage.type === "clip") {
            return `Track ${usage.track_index || 0} | ${usage.start_frame || 0}-${usage.end_frame || 0}`;
        }
        if (usage.type === "audio_track") {
            return `Lane ${usage.lane_index || 0} | ${usage.start_frame || 0}-${usage.end_frame || 0}`;
        }
        if (usage.type === "guide_frame") {
            return `Frame ${usage.frame_index ?? 0}`;
        }
        if (usage.type === "generation_job") {
            return `${usage.status || "pending"} | ${usage.job_id || "job"}`;
        }
        if (usage.type === "reference_member") {
            const labels = (Array.isArray(usage.tags) ? usage.tags : []).map((tag) => (
                options.formatReferenceTag?.(tag) || String(tag)
            ));
            const tags = labels.length ? ` | ${labels.join(", ")}` : "";
            return `${usage.reference_name || "Untitled Reference"}${tags}`;
        }
        return "";
    }

    function groupUsagesByScene(usages) {
        const groups = new Map();
        for (const usage of usages || []) {
            const key = usage.scene_name || "Project Queue";
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push(usage);
        }
        return Array.from(groups.entries()).map(([sceneName, items]) => ({ sceneName, items }));
    }

    async function openUsageView(asset) {
        if (!asset?.asset_id || !options.onGetAssetUsages) return;
        resetUsageState(asset.asset_id);
        state.usageLoading = true;
        render();
        try {
            const usage = await options.onGetAssetUsages(asset.asset_id);
            if (state.destroyed || state.showingUsagesFor !== asset.asset_id) return;
            state.usageData = usage || {
                asset_id: asset.asset_id,
                usages: [],
                usage_count: 0,
            };
        } catch (error) {
            if (state.destroyed || state.showingUsagesFor !== asset.asset_id) return;
            state.usageError = error?.message || "Failed to load usage.";
        } finally {
            if (state.showingUsagesFor === asset.asset_id) {
                state.usageLoading = false;
                render();
            }
        }
    }

    function scrollAssetIntoView(assetId) {
        if (!assetId) return;
        requestAnimationFrame(() => {
            const row = Array.from(root.querySelectorAll("[data-asset-row]"))
                .find((el) => el.dataset.assetRow === assetId);
            row?.scrollIntoView({ block: "nearest" });
        });
    }

    /** Favorite, rename and folder: paint, save in order, then settle. */
    async function applyAssetUpdate(asset, updates, {
        successMessage = "", successSource = "gallery-asset-update",
        failureMessage = "Failed to update the asset.",
        hooks = {},
    } = {}) {
        if (!asset?.asset_id || !options.onUpdateAsset) return false;
        const normalizedUpdates = { ...updates };
        if (Object.prototype.hasOwnProperty.call(normalizedUpdates, "folder")) {
            normalizedUpdates.folder = normalizeFolderName(normalizedUpdates.folder);
        }
        if (Object.prototype.hasOwnProperty.call(normalizedUpdates, "name")) {
            // The server keeps the old name for a blank one; paint what it keeps.
            const name = String(normalizedUpdates.name ?? "").trim();
            normalizedUpdates.name = name || shownAsset(asset.asset_id)?.name || asset.name || "";
        }
        // The gesture, and its diagnostics, start at the paint -- not when the
        // queued write is finally sent.
        const run = (diagnostics) => applyAssetUpdateWithinGesture(
            asset.asset_id, normalizedUpdates, diagnostics,
            { successMessage, successSource, failureMessage }, hooks);
        return options.withMutationGesture
            ? options.withMutationGesture("asset_metadata", run) : run(null);
    }

    // A write hook that throws must not strand the paint unsent or skip a
    // failure's report and repaint.
    function runWriteHook(hook) {
        try {
            return hook?.();
        } catch (error) {
            console.warn("[Sonder] Asset write hook failed:", error);
            return false;
        }
    }

    /**
     * Hooks, all optional:
     * - `onPainted` runs after the paint and before the repaint, as Trash's
     *   does, so an Inspect view on an asset that left moves on rather than
     *   redrawing it.
     * - `beforeUnpaint` runs on failure while the paint still shows, and may
     *   return a function run once it is rolled back (a placement that must
     *   read the view the asset is about to leave), returning whether it
     *   moved the view.
     * - `onUnpainted` runs after a failed write's rollback and returns whether
     *   it moved the view.
     * - `silenceSuccess` returns true when the gesture already told the author.
     */
    async function applyAssetUpdateWithinGesture(assetId, updates, diagnostics, messages,
        { onPainted = null, beforeUnpaint = null, onUnpainted = null, silenceSuccess = null } = {}) {
        const gen = paintAssetPatch(assetId, updates);
        if (gen === null) return false;
        clearUsageView();
        runWriteHook(onPainted);
        renderAfterAssetPaint([assetId]);
        try {
            const updated = await enqueueAssetWrite(
                () => options.onUpdateAsset(assetId, updates, diagnostics));
            if (settleAssetPatch(assetId, gen, updated || {})) renderAfterAssetPaint([assetId]);
            // One source per kind, so a burst reads as one counted toast.
            if (messages.successMessage && !runWriteHook(silenceSuccess)) {
                notifySuccess(messages.successMessage, { source: messages.successSource });
            }
            return true;
        } catch (error) {
            const afterUnpaint = runWriteHook(beforeUnpaint);
            const changed = settleAssetPatch(assetId, gen, null);
            let moved = !!runWriteHook(onUnpainted);
            if (typeof afterUnpaint === "function") moved = !!runWriteHook(afterUnpaint) || moved;
            if (changed || moved) renderAfterAssetPaint([assetId]);
            // A later paint of the same field is still waiting to be sent (an
            // Undo, a second S): its write reports the outcome the author sees.
            // A skipped or unconfirmed write still says so.
            const superseded = Number.isInteger(error?.status)
                && (assetPatches.get(assetId) || []).some((patch) =>
                    Object.keys(updates).some((key) => Object.prototype.hasOwnProperty.call(patch.fields, key)));
            if (superseded) console.warn("[Sonder] Asset write failed; a later write to it is queued:", error);
            else reportAssetWriteFailure(error, messages.failureMessage);
            return false;
        }
    }

    /**
     * An unfavorite in the Favorites view takes its asset out of Inspect's
     * view. Planned before the paint, from the lists as they stand:
     * - on a drawn compare stage the vacated side takes the next contender in
     *   its own list, as ↓ would (`planCompareRemoval`), and below two
     *   same-type candidates the view drops to single on the survivor;
     * - a single view moves on like Trash, next else previous across types,
     *   and closes after the last.
     * `onPainted` places, and only if the asset really left. `restore` (the
     * write failed, or Undo brought the asset back) returns each place that
     * still shows what was put there, within the same Inspect session, once;
     * it says whether it moved the view. Null when Inspect is closed or the
     * asset is not in its view.
     */
    function planFavoriteRemovalInOverlay(removedId) {
        const overlay = state.overlayState;
        if (!overlay.open || isExternalOverlay()) return null;
        const viewBefore = overlayAssets();
        const inView = (assetId) => overlayAssets().some((entry) => entry.asset_id === assetId);
        if (!viewBefore.some((entry) => entry.asset_id === removedId)) return null;
        const session = state.overlaySession;
        const before = {
            assetId: overlay.assetId, compareMode: overlay.compareMode,
            leftId: overlay.compareLeftAssetId, rightId: overlay.compareRightAssetId,
        };
        const stageDrawn = compareStageDrawn();
        // A side's list is there once its metadata search has answered, as the
        // picker shows it. Read only for a side the removal vacates.
        const sideList = (side) => {
            const query = parseAssetSearchQuery(overlay[compareQueryRef(side)] || "");
            prepareMetadataSearch(query);
            if (queryIsStrict(query) && !searchProjection.answers) return null;
            return compareFilteredCandidates(side).map((entry) => entry.asset_id);
        };
        const sideLists = {
            A: stageDrawn && before.leftId === removedId ? sideList("A") : null,
            B: stageDrawn && before.rightId === removedId ? sideList("B") : null,
        };
        // The removed asset's own type, not the anchor's: a stage kept after
        // its anchor left has no anchor to ask.
        const removedType = shownAsset(removedId)?.asset_type;
        const sameTypeIds = stageDrawn
            ? viewBefore.filter((entry) => entry.asset_type === removedType).map((entry) => entry.asset_id)
            : [];
        let placed = null;
        const showSingle = (assetId) => {
            overlay.assetId = assetId;
            overlay.compareMode = false;
            overlay.showWaveform = false;
            resetOverlayTransform();
            overlay.replacedAt.single = performance.now();
            placed = { compare: false, assetId };
        };
        // Places, and says whether it moved the view.
        const onPainted = () => {
            if (!overlay.open || state.overlaySession !== session || inView(removedId)) return false;
            if (stageDrawn) {
                const plan = planCompareRemoval({
                    sideLists, sameTypeIds, leftId: before.leftId, rightId: before.rightId, removedId,
                });
                if (plan.compare) {
                    overlay.compareLeftAssetId = plan.leftId;
                    overlay.compareRightAssetId = plan.rightId;
                    // The anchor stays a candidate: one that left moves to A.
                    if (overlay.assetId === removedId || !inView(overlay.assetId)) overlay.assetId = plan.leftId;
                    const now = performance.now();
                    if (plan.leftId !== before.leftId) overlay.replacedAt.A = now;
                    if (plan.rightId !== before.rightId) overlay.replacedAt.B = now;
                    placed = { compare: true, assetId: overlay.assetId, leftId: plan.leftId, rightId: plan.rightId };
                    return true;
                }
                if (plan.survivorId) {
                    showSingle(plan.survivorId);
                    return true;
                }
            } else if (before.assetId !== removedId) {
                return false;
            }
            const nextId = successorAssetIdAfterRemoval([removedId], viewBefore, removedId);
            if (nextId) showSingle(nextId);
            else closeInspectOverlay();
            return true;
        };
        const restore = () => {
            const placement = placed;
            placed = null;
            if (!placement || !overlay.open || state.overlaySession !== session || !inView(removedId)) return false;
            let moved = false;
            if (placement.compare) {
                if (!overlay.compareMode) return false;
                if (overlay.compareLeftAssetId === placement.leftId && placement.leftId !== before.leftId) {
                    overlay.compareLeftAssetId = before.leftId;
                    moved = true;
                }
                if (overlay.compareRightAssetId === placement.rightId && placement.rightId !== before.rightId) {
                    overlay.compareRightAssetId = before.rightId;
                    moved = true;
                }
                if (overlay.assetId === placement.assetId && placement.assetId !== before.assetId) {
                    overlay.assetId = before.assetId;
                    moved = true;
                }
                return moved;
            }
            if (overlay.compareMode || overlay.assetId !== placement.assetId) return false;
            Object.assign(overlay, {
                assetId: before.assetId, compareMode: before.compareMode,
                compareLeftAssetId: before.leftId, compareRightAssetId: before.rightId,
            });
            resetOverlayTransform();
            return true;
        };
        return { onPainted, restore };
    }

    function dismissFavoriteRemovalNotice(handle = favoriteRemovalNotice) {
        if (!handle || handle !== favoriteRemovalNotice) return;
        favoriteRemovalNotice = null;
        try { handle.dismiss?.(); } catch (error) { console.warn("[Sonder] Notice dismiss failed:", error); }
    }

    /**
     * An unfavorite that takes its asset out of the view the author is
     * looking at (Inspect's while it is open, else the gallery's), planned
     * before the paint. At the paint, Inspect is re-placed and one notice
     * offers Undo in place of the write's own "Removed from Favorites"; it
     * replaces the previous removal's notice. A failed write takes the notice
     * down and puts the asset back where it still can. Null when the asset is
     * not in the view, so an unfavorite that cannot hide anything is unchanged.
     */
    function planFavoriteRemoval(asset) {
        const removedId = asset.asset_id;
        const inspecting = !!state.overlayState.open && !isExternalOverlay();
        const inView = () => (inspecting ? overlayAssets() : activeNavigableAssets())
            .some((entry) => entry.asset_id === removedId);
        if (!inView()) return null;
        const placement = planFavoriteRemovalInOverlay(removedId);
        const projectDir = currentProjectDir();
        let notice = null;
        return {
            onPainted: () => {
                if (inView()) return;
                runWriteHook(placement?.onPainted);
                notice = raiseFavoriteRemovalNotice(asset, { projectDir, restore: placement?.restore });
            },
            onUnpainted: () => {
                dismissFavoriteRemovalNotice(notice);
                return !!placement?.restore();
            },
            silenceSuccess: () => !!notice,
        };
    }

    function raiseFavoriteRemovalNotice(asset, { projectDir, restore = null }) {
        dismissFavoriteRemovalNotice();
        const assetId = asset.asset_id;
        favoriteRemovalSeq += 1;
        // The sentence is the title and the name the body, so a long name
        // cannot truncate "from Favorites" away.
        const handle = notifySuccess(assetDisplayName(asset), {
            verb: "Removed from Favorites",
            // Unique per gallery instance and removal, so no two notices merge.
            source: `gallery-favorite-removal:${detailOwnerBase}:${favoriteRemovalSeq}`,
            actions: [{
                label: "Undo",
                variant: "active",
                fn: () => undoFavoriteRemoval(assetId, { projectDir, restore }),
            }],
        }) || null;
        favoriteRemovalNotice = handle;
        return handle;
    }

    /**
     * Undo on a removal notice: favorite the asset again, behind any write
     * still queued, and put it back where it was if that place still shows
     * its replacement, in the same Inspect session. Inert once the gallery is
     * torn down or its project changed. If the re-favorite fails, its
     * rollback is a removal again, placed from the view it is leaving.
     */
    function undoFavoriteRemoval(assetId, { projectDir, restore = null }) {
        try {
            if (state.destroyed || currentProjectDir() !== projectDir) return false;
            const shown = shownAsset(assetId);
            // Already a favorite again (a second click on the leaving notice),
            // or trashed since: nothing to undo.
            if (!shown || shown.favorite || isTrashed(shown)) return false;
            void writeFavorite(shown, true, {
                onPainted: () => restore?.(),
                beforeUnpaint: () => planFavoriteRemovalInOverlay(assetId)?.onPainted || null,
                silenceSuccess: () => true,
            });
            return true;
        } catch (error) {
            console.warn("[Sonder] Favorite Undo failed:", error);
            return false;
        }
    }

    function writeFavorite(asset, desired, hooks = {}) {
        return applyAssetUpdate(asset, { favorite: desired }, {
            successMessage: desired ? "Added to Favorites" : "Removed from Favorites",
            successSource: "gallery-favorite",
            failureMessage: "Failed to update favorite.",
            hooks,
        });
    }

    async function handleToggleFavorite(asset, nextFavorite = null) {
        // A View pane's media is no asset, whatever asked.
        if (!asset?.asset_id || asset.external || !options.onUpdateAsset) return false;
        // What the gallery shows, not the caller's copy: a second S before the
        // first save returns toggles back.
        const shown = shownAsset(asset.asset_id) || asset;
        const desired = typeof nextFavorite === "boolean" ? nextFavorite : !shown.favorite;
        // Before the paint: the plan reads the view the asset may be leaving.
        const hooks = desired ? {} : (planFavoriteRemoval(shown) || {});
        return await writeFavorite(shown, desired, hooks);
    }

    function summarizeAssetTypes(assets) {
        return assets.reduce((counts, asset) => {
            if (asset?.asset_type === "video") counts.video += 1;
            else if (asset?.asset_type === "image") counts.image += 1;
            else if (asset?.asset_type === "audio") counts.audio += 1;
            else if (asset?.asset_type === "artifact") counts.artifact += 1;
            return counts;
        }, { video: 0, image: 0, audio: 0, artifact: 0 });
    }

    function aggregateDurationLabel(assets) {
        const totalSeconds = assets.reduce((sum, asset) => {
            const durationSec = Number(asset?.duration_sec);
            return sum + (Number.isFinite(durationSec) && durationSec > 0 ? durationSec : 0);
        }, 0);
        return totalSeconds > 0 ? `${totalSeconds.toFixed(2)}s` : "-";
    }

    function commonFolderForAssets(assets) {
        if (!assets.length) return "";
        const firstFolder = normalizeFolderName(assets[0].folder);
        return assets.every((asset) => normalizeFolderName(asset.folder) === firstFolder) ? firstFolder : "";
    }

    async function handleBulkMove(assetIds = selectedAssetIdsList(), event) {
        const ids = normalizeSelection(assetIds, state.selectedAssetId).ids;
        if (!ids.length) return;
        if (ids.length === 1) {
            const asset = data.assets.find((entry) => entry.asset_id === ids[0]);
            if (asset) {
                await handleAssetMoveToFolder(asset, event);
            }
            return;
        }
        if (!options.onBulkMoveAssets) return;

        const assets = data.assets.filter((asset) => ids.includes(asset.asset_id));
        const currentFolder = commonFolderForAssets(assets);
        showFolderPicker(event, currentFolder, async (folder) => {
            await moveAssetsToFolder(ids, folder);
        });
    }

    /**
     * A write's committed records (`assets`: bulk move and folder rename answer with
     * them) shown as the server holds them: folder and Trash fields, for every asset
     * no pending patch still covers (those settle on their own). Returns whether
     * anything shown changed.
     */
    function foldCommittedPlacements(records) {
        let changed = false;
        for (const record of Array.isArray(records) ? records : []) {
            const assetId = record?.asset_id;
            if (!assetId || assetPatches.get(assetId)?.length) continue;
            const index = data.assets.findIndex((entry) => entry.asset_id === assetId);
            if (index < 0) continue;
            const before = data.assets[index];
            const fields = pickDefined(record, ["folder", "trashed_at", "trash_previous_folder"]);
            if (Object.keys(fields).every((key) => (before[key] || "") === (fields[key] || ""))) continue;
            showAssetAt(index, { ...before, ...fields });
            changed = true;
        }
        return changed;
    }

    /**
     * Bulk move and the folder-header drop: the assets show in their folder at
     * once, then the write follows in the chain and settles from the records the
     * host answers with (write pipeline Phase 5), as trash and restore do. A live
     * asset is painted into the folder; one in Trash keeps no live folder, so its
     * Restore folder is (`_move_asset_to_folder`). A failure takes the paint back.
     * No list refresh follows: the answer is the committed state.
     */
    async function moveAssetsToFolder(assetIds, folder, { afterPaint = null } = {}) {
        const target = normalizeFolderName(folder);
        const hadFolder = !target || data.folders.includes(target);
        const gens = new Map();
        for (const assetId of assetIds) {
            const shown = shownAsset(assetId);
            if (!shown) continue;
            const gen = paintAssetPatch(assetId, isTrashed(shown)
                ? { trash_previous_folder: target } : { folder: target });
            if (gen !== null) gens.set(assetId, gen);
        }
        clearUsageView();
        afterPaint?.();
        renderAfterAssetPaint(assetIds);
        try {
            const result = await enqueueAssetWrite(() => options.onBulkMoveAssets(assetIds, target));
            const records = new Map((Array.isArray(result?.assets) ? result.assets : [])
                .map((record) => [record?.asset_id, record]));
            let changed = settleAssetPatches(gens, (assetId) =>
                pickDefined(records.get(assetId), ["folder", "trash_previous_folder"]));
            // An asset another window trashed meanwhile is in Trash on the server:
            // the record's Trash fields, which the paint did not cover, come too.
            changed = foldCommittedPlacements(result?.assets) || changed;
            if (Array.isArray(result?.folders)) {
                const folders = [...new Set([...data.folders,
                    ...result.folders.map(normalizeFolderName).filter(Boolean)])].sort(compareStrings);
                if (folders.join("\n") !== data.folders.join("\n")) {
                    data.folders = folders;
                    updateFolderOptions();
                    changed = true;
                }
            }
            if (changed) renderAfterAssetPaint(assetIds);
            return true;
        } catch (error) {
            let changed = settleAssetPatches(gens, null);
            // Only the first patch records a folder it added; with every patch
            // dropped, a folder this move made goes too, unless something holds it.
            if (!hadFolder && data.folders.includes(target) && !data.assets.some((entry) =>
                    !isTrashed(entry) && normalizeFolderName(entry.folder || "") === target)) {
                data.folders = data.folders.filter((entry) => entry !== target);
                changed = true;
            }
            if (changed) renderAfterAssetPaint(assetIds);
            reportAssetWriteFailure(error, "Failed to move selected assets.");
            return false;
        }
    }

    async function handleBulkDelete(assetIds = selectedAssetIdsList()) {
        const ids = normalizeSelection(assetIds, state.selectedAssetId).ids;
        if (!ids.length) return false;
        if (ids.length === 1) {
            const asset = data.assets.find((entry) => entry.asset_id === ids[0]);
            if (asset) {
                return await handleAssetDelete(asset);
            }
            return false;
        }
        if (!options.onBulkDeleteAssets) return false;

        const run = (diagnostics) => handleBulkDeleteWithinGesture(ids, diagnostics);
        return options.withMutationGesture
            ? options.withMutationGesture("asset_bulk_trash", run) : run(null);
    }

    async function handleBulkDeleteWithinGesture(ids, diagnostics) {
        const assets = ids.map(shownAsset).filter(Boolean);
        return await trashAssetsWithinGesture(assets, {
            send: (force) => options.onBulkDeleteAssets(ids, force, diagnostics),
            done: `Moved ${ids.length} assets to Trash`,
            failureMessage: "Failed to move selected assets to Trash.",
        });
    }

    /**
     * Trash, single or bulk. Usage and favorite protection is confirmed BEFORE
     * anything moves, so a protected asset never flickers into Trash and back.
     * Then the assets leave the list at once (with the selection moving on and
     * `onPainted` telling the Inspect view), and the write follows in the
     * chain. A protection that appeared since the preflight brings them back
     * and asks again.
     */
    async function trashAssetsWithinGesture(assets, {
        send, done, failureMessage, onPainted = null, onUnpainted = null,
    }) {
        const assetIds = assets.map((asset) => asset.asset_id);
        if (!assetIds.length) return false;
        let force;
        try {
            force = await resolveTrashForceDecision(assets);
        } catch (error) {
            console.warn("[Sonder] Trash usage check failed:", error);
            notifyError(failureMessage, { source: "gallery-asset-write", detail: error?.message || null });
            return false;
        }
        if (force === null) return false;
        let paintedSelection = "";
        const paint = () => {
            const nextAssetId = successorAssetIdAfterRemoval(assetIds);
            paintedSelection = nextAssetId;
            const gens = new Map();
            for (const assetId of assetIds) {
                const shown = shownAsset(assetId);
                const gen = shown ? paintAssetPatch(assetId, trashedAssetFields(shown)) : null;
                if (gen !== null) gens.set(assetId, gen);
            }
            clearUsageView();
            applySelectionState(nextAssetId ? [nextAssetId] : [], nextAssetId);
            // Before the repaint, so an Inspect view on the asset moves on
            // rather than redrawing what is leaving.
            onPainted?.();
            renderAfterAssetPaint(assetIds);
            if (nextAssetId) scrollAssetIntoView(nextAssetId);
            return gens;
        };
        const unpaint = (gens) => {
            settleAssetPatches(gens, null);
            // Give the selection back only if the author has not moved it since.
            if ((state.selectedAssetId || "") === paintedSelection) {
                applySelectionState(assetIds, assetIds[assetIds.length - 1]);
            }
            onUnpainted?.();
            renderAfterAssetPaint(assetIds);
        };
        let gens = paint();
        try {
            let result = await enqueueAssetWrite(() => send(force === true));
            if (result?.status === "conflict") {
                unpaint(gens);
                gens = new Map();
                force = confirmTrashProtection(assets.map((asset) => shownAsset(asset.asset_id) || asset), result);
                if (force === false) {
                    // Refused, yet nothing to confirm: say so instead of
                    // quietly putting the asset back.
                    notifyError(failureMessage, { source: "gallery-asset-write", detail: result?.error || null });
                    return false;
                }
                if (force !== true) return false;
                gens = paint();
                result = await enqueueAssetWrite(() => send(true));
                if (result?.status === "conflict") {
                    const error = new Error(result?.error || "Trash still reported a conflict.");
                    error.status = 409;
                    throw error;
                }
            }
            const accepted = pickDefined(result, ["trashed_at", "trash_previous_folder"]);
            if (settleAssetPatches(gens, () => accepted)) renderAfterAssetPaint(assetIds);
            notifyInfo(done, { source: "gallery-trash" });
            return true;
        } catch (error) {
            if (gens.size) unpaint(gens);
            reportAssetWriteFailure(error, failureMessage);
            return false;
        }
    }

    async function handleAssetRestore(asset) {
        if (!asset?.asset_id || !options.onRestoreAsset) return false;
        const assetId = asset.asset_id;
        return await restoreAssetsWithGesture([assetId], "asset_restore", {
            send: (diagnostics) => options.onRestoreAsset(assetId, diagnostics),
            acceptedFor: (result) => () => pickDefined(result?.asset,
                ["folder", "trashed_at", "trash_previous_folder"]),
            failureMessage: "Failed to restore asset.",
        });
    }

    async function handleBulkRestore(assetIds = selectedAssetIdsList()) {
        const ids = normalizeSelection(assetIds, state.selectedAssetId).ids.filter((assetId) => isTrashed(data.assets.find((entry) => entry.asset_id === assetId)));
        if (!ids.length || !options.onBulkRestoreAssets) return false;
        return await restoreAssetsWithGesture(ids, "asset_bulk_restore", {
            send: (diagnostics) => options.onBulkRestoreAssets(ids, diagnostics),
            // An asset the server found already out of Trash (another window restored,
            // and perhaps moved, it) comes back in `unchanged` with its folder: that,
            // not the painted previous folder, is what the server holds.
            acceptedFor: (result) => {
                const unchanged = new Map((Array.isArray(result?.unchanged) ? result.unchanged : [])
                    .map((entry) => [entry?.asset_id, entry]));
                return (assetId) => (unchanged.has(assetId) ? {
                    folder: normalizeFolderName(unchanged.get(assetId)?.folder || ""),
                    trashed_at: "",
                    trash_previous_folder: "",
                } : {});
            },
            failureMessage: "Failed to restore selected assets.",
        });
    }

    /** Restore, single or bulk: back to its folder at once, then the write. */
    async function restoreAssetsWithGesture(assetIds, kind, { send, acceptedFor, failureMessage }) {
        const run = async (diagnostics) => {
            const gens = new Map();
            for (const assetId of assetIds) {
                const shown = shownAsset(assetId);
                const gen = shown ? paintAssetPatch(assetId, restoredAssetFields(shown)) : null;
                if (gen !== null) gens.set(assetId, gen);
            }
            if (!gens.size) return false;
            clearUsageView();
            renderAfterAssetPaint(assetIds);
            try {
                const result = await enqueueAssetWrite(() => {
                    // The trash this restore undoes may itself have failed. The
                    // server would then "restore" a live asset into its empty
                    // previous folder, so refuse rather than send.
                    if (assetIds.some((assetId) => !isTrashed(acknowledgedAsset(assetId)))) {
                        throw skippedAssetWrite("Not restored: the asset was no longer in Trash.");
                    }
                    return send(diagnostics);
                });
                if (settleAssetPatches(gens, acceptedFor(result) || (() => ({})))) {
                    renderAfterAssetPaint(assetIds);
                }
                return true;
            } catch (error) {
                if (settleAssetPatches(gens, null)) renderAfterAssetPaint(assetIds);
                reportAssetWriteFailure(error, failureMessage);
                return false;
            }
        };
        return options.withMutationGesture ? options.withMutationGesture(kind, run) : run(null);
    }

    async function getBulkUsagePayload(assetIds) {
        if (options.onGetBulkAssetUsages) {
            return await options.onGetBulkAssetUsages(assetIds) || { usages: [], usage_count: 0 };
        }
        if (options.onGetAssetUsages) {
            const payloads = await Promise.all(assetIds.map((assetId) => options.onGetAssetUsages(assetId)));
            return {
                usages: payloads.flatMap((payload) => payload?.usages || []),
                usage_count: payloads.reduce((sum, payload) => sum + (payload?.usage_count || 0), 0),
            };
        }
        return { usages: [], usage_count: 0 };
    }

    function localFavoriteCount(assets = []) {
        return (assets || []).filter((asset) => !!asset?.favorite).length;
    }

    function protectedFavoriteCount(assets = [], usagePayload = {}) {
        const localCount = localFavoriteCount(assets);
        const serverCount = Number(usagePayload?.favorite_count || 0) || (usagePayload?.favorite ? 1 : 0);
        return Math.max(localCount, serverCount);
    }

    function buildTrashWarningMessage(assets = [], usagePayload = {}, { folderName = "" } = {}) {
        const activeAssets = (assets || []).filter((asset) => asset?.asset_id && !isTrashed(asset));
        const usageCount = Number(usagePayload?.usage_count || 0) || 0;
        const favoriteCount = protectedFavoriteCount(activeAssets, usagePayload);
        const counts = summarizeUsageTypes(usagePayload?.usages || []);
        const title = folderName
            ? `Move folder "${folderName}" and its ${activeAssets.length} asset(s) to Trash?`
            : activeAssets.length === 1
                ? `Move "${assetDisplayName(activeAssets[0])}" to Trash?`
                : `Move ${activeAssets.length} selected asset(s) to Trash?`;
        const lines = [title];
        if (usageCount > 0) {
            lines.push(
                "",
                activeAssets.length === 1
                    ? "This asset is still used in the current project."
                    : "One or more assets are still used in the current project.",
                `Clips: ${counts.clip}`,
                `Audio: ${counts.audio_track}`,
                `Guides: ${counts.guide_frame}`,
                `Queue: ${counts.generation_job}`,
                `References: ${counts.reference_member}`,
            );
        }
        if (favoriteCount > 0) {
            lines.push(
                "",
                activeAssets.length === 1 && favoriteCount === 1
                    ? "This asset is marked as a Favorite."
                    : `Favorites: ${favoriteCount}`,
            );
        }
        lines.push("", "You can restore from Trash later.");
        return lines.join("\n");
    }

    function confirmTrashProtection(assets = [], usagePayload = {}, meta = {}) {
        const activeAssets = (assets || []).filter((asset) => asset?.asset_id && !isTrashed(asset));
        const usageCount = Number(usagePayload?.usage_count || 0) || 0;
        const favoriteCount = protectedFavoriteCount(activeAssets, usagePayload);
        if (usageCount <= 0 && favoriteCount <= 0) return false;
        return confirm(buildTrashWarningMessage(activeAssets, usagePayload, meta)) ? true : null;
    }

    async function resolveTrashForceDecision(assets = [], meta = {}) {
        const activeAssets = (assets || []).filter((asset) => asset?.asset_id && !isTrashed(asset));
        if (!activeAssets.length) return false;
        const usage = await getBulkUsagePayload(activeAssets.map((asset) => asset.asset_id));
        return confirmTrashProtection(activeAssets, usage, meta);
    }

    async function handleAssetPermanentDelete(asset) {
        if (!asset?.asset_id || !options.onPermanentDeleteAsset) return;
        try {
            const usage = await getBulkUsagePayload([asset.asset_id]);
            const counts = summarizeUsageTypes(usage?.usages || []);
            const message = usage?.usage_count > 0
                ? [
                    `Permanently delete "${assetDisplayName(asset)}"?`,
                    "This asset is still referenced.",
                    `Clips: ${counts.clip}`,
                    `Audio: ${counts.audio_track}`,
                    `Guides: ${counts.guide_frame}`,
                    `Queue: ${counts.generation_job}`,
                    `Library memberships: ${counts.reference_member} (will be removed)`,
                    "",
                    "Timeline and queue references will stay in place as missing placeholders.",
                ].join("\n")
                : `Permanently delete "${assetDisplayName(asset)}"? This cannot be undone.`;
            if (!confirm(message)) return;

            const result = await sendConfirmedPermanentDelete([asset.asset_id], usage,
                `"${assetDisplayName(asset)}"`, false,
                (force, keys, item) => options.onPermanentDeleteAsset(asset.asset_id, force, keys, item));
            if (result?.status === "conflict") {
                throw Object.assign(new Error("Permanent delete unexpectedly reported a usage conflict."),
                    { status: 409 });
            }
            removeAssetsByIds([asset.asset_id]);
            clearUsageView();
            render();
        } catch (error) {
            if (reportPermanentDeleteRefusal(error, `"${assetDisplayName(asset)}"`)) return;
            reportAssetWriteFailure(error, "Failed to permanently delete asset.");
        }
    }

    async function handleBulkPermanentDelete(assetIds = selectedAssetIdsList()) {
        const ids = normalizeSelection(assetIds, state.selectedAssetId).ids;
        if (!ids.length) return;
        if (ids.length === 1) {
            const asset = data.assets.find((entry) => entry.asset_id === ids[0]);
            if (asset) await handleAssetPermanentDelete(asset);
            return;
        }
        if (!options.onBulkPermanentDeleteAssets) return;

        try {
            const usage = await getBulkUsagePayload(ids);
            const counts = summarizeUsageTypes(usage?.usages || []);
            const message = usage?.usage_count > 0
                ? [
                    `Permanently delete ${ids.length} selected asset(s)?`,
                    "These assets are still referenced.",
                    `Clips: ${counts.clip}`,
                    `Audio: ${counts.audio_track}`,
                    `Guides: ${counts.guide_frame}`,
                    `Queue: ${counts.generation_job}`,
                    `Library memberships: ${counts.reference_member} (will be removed)`,
                    "",
                    "Timeline and queue references will stay in place as missing placeholders.",
                ].join("\n")
                : `Permanently delete ${ids.length} selected asset(s)? This cannot be undone.`;
            if (!confirm(message)) return;

            const result = await sendConfirmedPermanentDelete(ids, usage, "the selected assets", true,
                (force, keys, item) => options.onBulkPermanentDeleteAssets(ids, force, keys, item));
            if (result?.status === "conflict") {
                throw Object.assign(new Error("Bulk permanent delete unexpectedly reported a usage conflict."),
                    { status: 409 });
            }
            removeAssetsByIds(ids);
            clearUsageView();
            render();
        } catch (error) {
            if (reportPermanentDeleteRefusal(error, "the selected assets", { plural: true })) return;
            reportAssetWriteFailure(error, "Failed to permanently delete selected assets.");
        }
    }

    /** The usage keys of the rows a dialog showed: what a permanent delete confirms. */
    function usageKeysOf(usages) {
        return (Array.isArray(usages) ? usages : [])
            .map((usage) => usage?.usage_key)
            .filter((key) => typeof key === "string");
    }

    /**
     * Send a permanent delete with the uses its dialog showed, by key: the server
     * refuses, on every attempt, an asset used anywhere those keys do not name, or
     * one no longer in Trash (write pipeline Phase 5; by key since Rollback Phase 3).
     * A `usages_changed` refusal names the new uses and asks once more; the resend
     * carries the refusal's keys and its own `force`. Cancel, or a second refusal,
     * throws the refusal on to `reportPermanentDeleteRefusal`, which warns only for
     * the refusal (Cancel is the author's own choice; the list reloads either way).
     */
    async function sendConfirmedPermanentDelete(ids, usage, subject, plural, send) {
        let rows = Array.isArray(usage?.usages) ? usage.usages : [];
        let force = Number(usage?.usage_count) > 0;
        for (let round = 0; ; round += 1) {
            const keys = usageKeysOf(rows);
            try {
                return await enqueueAssetWrite((item) => {
                    requireAcknowledgedTrash(ids);
                    return send(force, keys, item);
                }, { cutoffLabel: "asset delete" });
            } catch (error) {
                const current = error?.payload?.usages;
                if (round > 0 || writeErrorCode(error) !== "usages_changed" || !Array.isArray(current)) {
                    throw error;
                }
                if (!confirm(usagesChangedMessage(subject, plural, current, keys))) {
                    // The author chose to keep it: no "Try again" warning, only the reload.
                    throw Object.assign(error, { permanentDeleteCancelled: true });
                }
                rows = current;
                force = Number(error.payload.usage_count) > 0 || current.length > 0;
            }
        }
    }

    /** The one re-ask after `usages_changed`: up to three uses the first dialog did
     *  not show, as type · scene · position, and how many more. */
    function usagesChangedMessage(subject, plural, current, confirmedKeys) {
        const confirmed = new Set(confirmedKeys);
        const added = current.filter((usage) => !confirmed.has(usage?.usage_key));
        const lines = [`Since you confirmed, ${subject} ${plural ? "are" : "is"} also used in:`];
        for (const usage of added.slice(0, 3)) {
            const parts = [usageTypeLabel(usage?.type), usage?.scene_name, usagePositionLabel(usage)]
                .filter((part) => part);
            lines.push(`  ${parts.join(" · ")}`);
        }
        if (added.length > 3) lines.push(`  and ${added.length - 3} more`);
        lines.push("", "Permanently delete anyway? Timeline and queue references will stay in place as missing placeholders. This cannot be undone.");
        return lines.join("\n");
    }

    /**
     * A permanent delete the server refused because it would act on something
     * the dialog did not confirm: said in words, and the list reloaded so the
     * author sees where the asset is now. False for any other failure.
     */
    function reportPermanentDeleteRefusal(error, subject, { plural = false } = {}) {
        const code = writeErrorCode(error);
        if (error?.permanentDeleteCancelled) {
            void options.onRequestAssetListRefresh?.({ reason: `permanent_delete_${code}` });
            return true;
        }
        let message = "";
        if (code === "not_in_trash") {
            message = plural
                ? "Not deleted: an asset was restored in another window."
                : `Not deleted: ${subject} was restored in another window.`;
        } else if (code === "usages_changed") {
            message = `Not deleted: ${subject} ${plural ? "are" : "is"} now used in places you did not confirm. Try again.`;
        } else {
            return false;
        }
        notifyWarning(message, { source: "gallery-permanent-delete-refused" });
        void options.onRequestAssetListRefresh?.({ reason: `permanent_delete_${code}` });
        return true;
    }

    /** Every asset in Trash, whatever the gallery filter shows: Empty Trash
     *  empties all of it, so that is the set it confirms. */
    function allTrashedAssetIds() {
        return data.assets.filter((asset) => isTrashed(asset)).map((asset) => asset.asset_id);
    }

    /** The current set a `confirmed_set_changed` refusal carries, or null. */
    function writeErrorCode(error) {
        return error?.code || error?.payload?.code || "";
    }

    function changedConfirmedSet(error) {
        if (writeErrorCode(error) !== "confirmed_set_changed") return null;
        const ids = error?.payload?.conflict?.asset_ids;
        return Array.isArray(ids) ? ids.map(String) : [];
    }

    /** Whether every id in `held` was confirmed: the server refuses only targets
     *  the user did not confirm, so fewer is fine and one more is not. */
    function withinConfirmedSet(held, confirmed) {
        return held.every((assetId) => confirmed.includes(assetId));
    }

    async function handleEmptyTrash() {
        if (!options.onEmptyTrash) return;
        const ids = allTrashedAssetIds();
        if (!ids.length) return;
        const hidden = ids.length - trashedAssets().length;
        const hiddenNote = hidden > 0 ? ` (${hidden} hidden by the current filter)` : "";
        if (!confirm(`Permanently delete all ${ids.length} asset(s) in Trash${hiddenNote}? This cannot be undone.`)) return;
        let confirmed = ids;
        try {
            let result = null;
            // The server deletes only the set the user confirmed and refuses a
            // different one with its current set; that gets one fresh confirmation.
            for (let round = 0; ; round += 1) {
                try {
                    result = await enqueueAssetWrite((item) => {
                        // A restore or trash painted before the confirm may since have
                        // failed: the set confirmed must be what the server acknowledged.
                        const held = data.assets.filter((entry) => isTrashed(acknowledgedAsset(entry.asset_id)))
                            .map((entry) => entry.asset_id);
                        if (round === 0 && !withinConfirmedSet(held, confirmed)) {
                            throw skippedAssetWrite("Trash changed before it was emptied, so nothing was deleted.");
                        }
                        return options.onEmptyTrash(confirmed, item);
                    }, { cutoffLabel: "empty trash" });
                    break;
                } catch (error) {
                    const current = changedConfirmedSet(error);
                    if (current === null) throw error;
                    if (round > 0) throw skippedAssetWrite("Trash changed again, so nothing was deleted.");
                    // Never empty: the server refuses only for an asset it holds that
                    // the user did not confirm, and names it in this set.
                    if (!confirm(`Trash gained assets since you confirmed: it now holds ${current.length} asset(s). Permanently delete all ${current.length}? This cannot be undone.`)) {
                        void options.onRequestAssetListRefresh?.({ reason: "confirmed_set_changed" });
                        return;
                    }
                    confirmed = current;
                }
            }
            removeAssetsByIds(Array.isArray(result?.deleted) ? result.deleted : confirmed);
            clearUsageView();
            render();
        } catch (error) {
            reportAssetWriteFailure(error, "Failed to empty trash.");
        }
    }

    function renderBulkToolbar() {
        bulkToolbarHost.innerHTML = "";
        const assets = selectedAssets();
        if (assets.length <= 1) {
            bulkToolbarHost.style.display = "none";
            return;
        }

        bulkToolbarHost.style.display = "flex";
        const bar = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px;border-radius:8px;background:rgba(75,105,135,0.14);border:1px solid rgba(111,142,168,0.4);flex-wrap:wrap;`);
        const label = style(document.createElement("div"), `color:#d9e7f3;font-size:10px;font-weight:700;`);
        label.textContent = `${assets.length} selected`;

        const actions = style(document.createElement("div"), `display:flex;flex-wrap:wrap;gap:6px;`);
        const activeAssets = assets.filter((asset) => !isTrashed(asset));
        const trashedSelection = assets.filter((asset) => isTrashed(asset));

        if (activeAssets.length) {
            const moveBtn = makeActionButton();
            moveBtn.textContent = activeAssets.length === assets.length ? "Move to..." : `Move ${activeAssets.length}`;
            moveBtn.disabled = !options.onBulkMoveAssets;
            moveBtn.addEventListener("click", async (event) => {
                await handleBulkMove(activeAssets.map((asset) => asset.asset_id), event);
            });
            actions.appendChild(moveBtn);

            const deleteBtn = makeActionButton();
            deleteBtn.textContent = activeAssets.length === assets.length ? "Trash" : `Trash ${activeAssets.length}`;
            setActionButtonVariant(deleteBtn, "danger");
            deleteBtn.disabled = !options.onBulkDeleteAssets;
            deleteBtn.addEventListener("click", async () => {
                await handleBulkDelete(activeAssets.map((asset) => asset.asset_id));
            });
            actions.appendChild(deleteBtn);
        }

        if (trashedSelection.length) {
            const restoreBtn = makeActionButton();
            restoreBtn.textContent = trashedSelection.length === assets.length ? "Restore" : `Restore ${trashedSelection.length}`;
            setActionButtonVariant(restoreBtn, "success");
            restoreBtn.disabled = !options.onBulkRestoreAssets;
            restoreBtn.addEventListener("click", async () => {
                await handleBulkRestore(trashedSelection.map((asset) => asset.asset_id));
            });
            actions.appendChild(restoreBtn);

            const permanentBtn = makeActionButton();
            permanentBtn.textContent = trashedSelection.length === assets.length ? "Delete Permanently" : `Delete ${trashedSelection.length} Permanently`;
            setActionButtonVariant(permanentBtn, "danger");
            permanentBtn.disabled = !options.onBulkPermanentDeleteAssets;
            permanentBtn.addEventListener("click", async () => {
                await handleBulkPermanentDelete(trashedSelection.map((asset) => asset.asset_id));
            });
            actions.appendChild(permanentBtn);
        }

        const clearBtn = makeActionButton();
        clearBtn.textContent = "Clear";
        setActionButtonVariant(clearBtn, "subtle");
        clearBtn.addEventListener("click", () => {
            clearSelection();
        });
        actions.appendChild(clearBtn);

        bar.append(label, actions);
        bulkToolbarHost.appendChild(bar);
    }

    function trackedRenderContext(surface) {
        const ctx = {
            style,
            CHROME,
            formatGenerationValue,
            fieldSearchToken,
            // Compare-mode-aware active checks. Outside compare, A == state.query; in compare,
            // A == comparePickerQuery and B == comparePickerQueryB. Renderers call these for
            // visual highlighting without needing to know which mode they're in.
            tokenActiveA: (token) => compareModeActive() ? compareSearchHasToken("A", token) : searchHasToken(token),
            tokenActiveB: (token) => compareModeActive() && compareSearchHasToken("B", token),
            onFieldClick: (event, info) => handleTrackedFieldClick(event, info, surface),
            onFieldContextMenu: (event, info) => handleTrackedFieldContextMenu(event, info, surface),
            rowCopy: (entry, rowIndex, fieldKey) => resolvePowerLoraRowCopies(entry, rowIndex, fieldKey).row,
            // Same rule as attachCopyToElement: hover shows Copy only in Compare.
            copyOnHover: () => compareModeActive(),
            onFieldCopy: (copy) => { if (copy.kind !== "unavailable") copyToClipboardSafe(copy.text); },
            // A grid of the gallery's own field cells for a subset of keys, so a
            // structured renderer keeps pins, filters and Copy (Controls at run).
            renderFieldGrid: (entry, keys, decorate) => renderGenericTrackedFields(
                entry, ctx, surface, null, { includeKeys: keys, decorate }),
        };
        return ctx;
    }

    function withControlsLookup(ctx, entries) {
        const lookup = controlsSuppliedLookup(entries);
        ctx.controlSupplied = lookup.supplied;
        return ctx;
    }

    function trackedSectionPinKey(entry) {
        return String(entry?.label || "").trim().toLowerCase();
    }

    function trackedFieldPinKey(entry, fieldKey) {
        return `${trackedSectionPinKey(entry)}::${String(fieldKey || "").toLowerCase()}`;
    }

    function partitionTrackedEntriesByPin(entries, surface) {
        const pinSets = pinSetsForSurface(surface);
        if (!pinSets.sections.size) {
            return { pinned: [], unpinned: entries.slice() };
        }
        const pinned = [];
        const unpinned = [];
        for (const entry of entries) {
            const sectionKey = trackedSectionPinKey(entry);
            // #16: only section pins bubble the section. Field pins reorder rows
            // inside their own section in renderGenericTrackedFields below; the
            // section itself stays in natural order unless also section-pinned.
            if (pinSets.sections.has(sectionKey)) {
                pinned.push(entry);
            } else {
                unpinned.push(entry);
            }
        }
        return { pinned, unpinned };
    }

    // One placeholder per asset while its details are not ready; the generation section
    // shows it and the tracked section stays absent, so a loading asset reads once.
    function renderDetailStatus(asset, detail) {
        const wrap = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;color:${CHROME.textDim};font-size:10px;`);
        const message = document.createElement("span");
        message.textContent = detail.status === "error" ? `Metadata unavailable: ${detail.message}` : "Loading metadata…";
        wrap.appendChild(message);
        if (detail.status === "error") {
            const retry = makeActionButton("subtle");
            retry.textContent = "Retry";
            retry.title = "Load this asset's generation details again";
            retry.addEventListener("click", (event) => {
                event.stopPropagation();
                detailLoader.retry(asset);
            });
            wrap.appendChild(retry);
        }
        return wrap;
    }

    function renderTrackedMetadataSection(asset, options = {}) {
        if (assetDetail(asset).status !== "ready") return null;
        const entries = trackedEntriesFor(asset);
        if (!entries.length) return null;
        const surface = options.surface || "fullscreen";
        const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:8px;`);
        const headerRow = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;`);
        headerRow.appendChild(makeSectionTitle("Tracked Metadata"));
        const pinSets = pinSetsForSurface(surface);
        if (pinSets.sections.size || pinSets.fields.size) {
            const total = pinSets.sections.size + pinSets.fields.size;
            const unpin = style(document.createElement("button"), `appearance:none;border:none;background:transparent;color:${CHROME.textDim};font-size:10px;cursor:pointer;text-decoration:underline;padding:0;`);
            unpin.textContent = `Unpin all (${total})`;
            unpin.title = "Clear all pinned tracked sections/fields on this surface";
            unpin.addEventListener("click", (event) => {
                event.stopPropagation();
                pinSets.sections.clear();
                pinSets.fields.clear();
                render();
                invalidateOverlayMetadata();
            });
            headerRow.appendChild(unpin);
        }
        wrap.appendChild(headerRow);

        const ctx = withControlsLookup(trackedRenderContext(surface), entries);
        // #16: pinned fields lift to a "Pinned Fields" group at the very top of
        // the inspector (above any pinned sections). They also stay in their
        // natural section with a glyph (see renderGenericTrackedFields below),
        // mirroring the compare-picker `Current Selection` pattern.
        const pinnedFieldsTop = renderPinnedFieldsTopGroup(entries, surface);
        if (pinnedFieldsTop) wrap.appendChild(pinnedFieldsTop);

        const partitioned = partitionTrackedEntriesByPin(entries, surface);
        const ordered = [...partitioned.pinned, ...partitioned.unpinned];
        const pinnedSet = new Set(partitioned.pinned);
        for (const entry of ordered) {
            wrap.appendChild(renderTrackedSectionContainer(entry, ctx, surface, pinnedSet.has(entry)));
        }
        return wrap;
    }

    function renderPinnedFieldsTopGroup(entries, surface) {
        const pinSets = pinSetsForSurface(surface);
        if (!pinSets.fields.size) return null;

        // Bucket pinned field keys per entry so we can decide per-entry whether
        // to delegate to a structured renderer or render generic cells.
        const pinnedByEntry = [];
        for (const entry of entries) {
            const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
            const pinnedKeys = [];
            for (const key of Object.keys(fields)) {
                if (pinSets.fields.has(trackedFieldPinKey(entry, key))) {
                    pinnedKeys.push(String(key));
                }
            }
            if (pinnedKeys.length) pinnedByEntry.push({ entry, pinnedKeys });
        }
        if (!pinnedByEntry.length) return null;

        const ctx = withControlsLookup(trackedRenderContext(surface), entries);

        const section = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:8px;background:rgba(143,192,240,0.06);border:1px solid rgba(143,192,240,0.32);`);
        const titleBar = style(document.createElement("div"), `color:#dce8f2;font-size:11px;font-weight:700;text-transform:uppercase;display:flex;align-items:center;gap:6px;min-width:0;`);
        const titlePin = style(document.createElement("span"), `color:#8fc0f0;font-size:10px;`);
        titlePin.textContent = "📌";
        titleBar.appendChild(titlePin);
        const titleLabel = style(document.createElement("span"), `overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;`);
        titleBar.appendChild(titleLabel);
        section.appendChild(titleBar);

        let totalLifted = 0;

        for (const { entry, pinnedKeys } of pinnedByEntry) {
            const sectionLabel = String(entry?.label || "section");
            const fieldBodies = new Map();
            for (const key of pinnedKeys) {
                const dom = renderTrackedFieldBody(entry, key, ctx);
                if (dom) fieldBodies.set(key, dom);
            }
            const fallbackKeys = pinnedKeys.filter((key) => !fieldBodies.has(key));

            // Ask the structured renderer (if any) to render its body; capture
            // which field keys it consumes so we know which pinned keys still
            // need a generic cell. Renderer is called twice per render (once here,
            // once in the natural section below) — acceptable for Phase 1 scope.
            let consumedFields = new Set();
            let structuredDom = null;
            const bodyResult = fallbackKeys.length ? renderTrackedSectionBody(entry, ctx) : null;
            if (bodyResult) {
                if (typeof bodyResult === "object" && "dom" in bodyResult) {
                    structuredDom = bodyResult.dom;
                    // A renderer drawn from generic cells lifts a pinned field as a cell.
                    consumedFields = new Set((Array.isArray(bodyResult.consumedFields) && !bodyResult.pinnedFieldsGeneric
                        ? bodyResult.consumedFields : []).map(String));
                } else {
                    structuredDom = bodyResult;
                    consumedFields = new Set(Object.keys(entry?.fields || {}).map(String));
                }
            }

            const structuredPinnedKeys = fallbackKeys.filter((k) => consumedFields.has(k));
            const genericPinnedKeys = fallbackKeys.filter((k) => !consumedFields.has(k));
            if (!fieldBodies.size && !structuredPinnedKeys.length && !genericPinnedKeys.length) continue;

            // One sub-card per entry with a single `from <section>` subtitle so
            // the lifted structured body and any generic cells share provenance.
            const subCard = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;padding:6px;border-radius:6px;background:rgba(255,255,255,0.025);border:1px solid ${CHROME.borderSoft};`);
            const subtitle = style(document.createElement("div"), `color:${CHROME.textDim};font-size:9px;display:flex;align-items:center;gap:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
            const subPin = style(document.createElement("span"), `color:#8fc0f0;`);
            subPin.textContent = "📌";
            subtitle.appendChild(subPin);
            const subLabel = document.createElement("span");
            subLabel.textContent = `from ${sectionLabel}`;
            subtitle.appendChild(subLabel);
            subCard.appendChild(subtitle);

            for (const dom of fieldBodies.values()) {
                subCard.appendChild(dom);
                totalLifted++;
            }
            if (structuredPinnedKeys.length && structuredDom) {
                subCard.appendChild(structuredDom);
                totalLifted += structuredPinnedKeys.length;
            }

            if (genericPinnedKeys.length) {
                const grid = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;min-width:0;`);
                for (const key of genericPinnedKeys) {
                    const value = entry.fields[key];
                    const rendered = formatGenerationValue(value);
                    const token = fieldSearchToken(key, rendered);
                    const cellInfo = { entry, fieldKey: key, value: rendered, displayKind: "generic" };
                    const cell = makeMetaCell(key, trackedFieldDisplayText(entry, key, rendered), {
                        copy: resolveTrackedFieldCopy(entry, key),
                        onContextMenu: (event) => handleTrackedFieldContextMenu(event, cellInfo, surface),
                    });
                    cell.style.cursor = "pointer";
                    applyFieldCellActiveStyle(cell, surface, entry, key, token);
                    const titleEl = cell.firstChild;
                    if (titleEl) {
                        const cellPin = style(document.createElement("span"), `color:#8fc0f0;margin-right:4px;`);
                        cellPin.textContent = "📌";
                        titleEl.prepend(cellPin);
                    }
                    cell.title = "Pinned to top — right-click to unpin";
                    cell.addEventListener("click", (event) => handleTrackedFieldClick(event, cellInfo, surface));
                    grid.appendChild(cell);
                }
                subCard.appendChild(grid);
                totalLifted += genericPinnedKeys.length;
            }

            section.appendChild(subCard);
        }

        if (!totalLifted) return null;
        titleLabel.textContent = `Pinned Fields (${totalLifted})`;
        return section;
    }

    function renderTrackedSectionContainer(entry, ctx, surface, isPinned) {
        const section = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:8px;background:${isPinned ? "rgba(143,192,240,0.06)" : "rgba(255,255,255,0.025)"};border:1px solid ${isPinned ? "rgba(143,192,240,0.32)" : CHROME.borderSoft};`);
        section.appendChild(renderTrackedSectionHeader(entry, surface, isPinned));
        const sourceBits = [entry.source_node_class, entry.source_node_title]
            .filter((part, index, all) => part && all.indexOf(part) === index);
        if (sourceBits.length) {
            const source = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
            source.textContent = sourceBits.join(" | ");
            section.appendChild(source);
        }
        const bodyResult = renderTrackedSectionBody(entry, ctx);
        let consumedFields = null; // null means generic grid is suppressed entirely
        if (bodyResult && typeof bodyResult === "object" && "dom" in bodyResult) {
            if (bodyResult.dom) section.appendChild(bodyResult.dom);
            consumedFields = Array.isArray(bodyResult.consumedFields) ? bodyResult.consumedFields : null;
        } else if (bodyResult) {
            section.appendChild(bodyResult);
        } else {
            consumedFields = []; // no renderer fired; generic grid renders all fields
        }
        if (Array.isArray(consumedFields)) {
            const generic = renderGenericTrackedFields(entry, ctx, surface, consumedFields);
            if (generic) section.appendChild(generic);
        }
        if (entry.raw_widget_text) {
            const details = document.createElement("details");
            details.style.cssText = `font-size:10px;color:#cfd8df;`;
            const summary = document.createElement("summary");
            summary.textContent = "Raw";
            summary.style.cursor = "pointer";
            summary.addEventListener("contextmenu", (event) => {
                handleTrackedSectionContextMenu(event, entry, surface, "raw");
            });
            const raw = style(document.createElement("pre"), `margin:6px 0 0 0;white-space:pre-wrap;word-break:break-word;color:#d9e0e6;background:rgba(0,0,0,0.18);border-radius:6px;padding:6px;`);
            raw.textContent = String(entry.raw_widget_text || "");
            attachCopyToElement(raw, { kind: "value", label: "Copy raw widget text", text: String(entry.raw_widget_text) }, "raw widget text");
            details.append(summary, raw);
            section.appendChild(details);
        }
        return section;
    }

    function renderTrackedSectionHeader(entry, surface, isPinned) {
        const wrap = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;`);
        const title = style(document.createElement("div"), `color:#dce8f2;font-size:11px;font-weight:700;text-transform:uppercase;display:flex;align-items:center;gap:6px;min-width:0;`);
        if (isPinned) {
            const pinIcon = style(document.createElement("span"), `color:#8fc0f0;font-size:10px;`);
            pinIcon.textContent = "📌";
            title.appendChild(pinIcon);
        }
        const labelEl = style(document.createElement("span"), `overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;`);
        labelEl.textContent = String(entry.label || "Tracked");
        title.appendChild(labelEl);
        title.title = "Right-click for options";
        title.addEventListener("contextmenu", (event) => {
            handleTrackedSectionContextMenu(event, entry, surface, "header");
        });
        wrap.appendChild(title);
        return wrap;
    }

    function renderGenericTrackedFields(entry, ctx, surface, excludeKeys = null, options = {}) {
        const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
        const exclude = new Set((excludeKeys || []).map((key) => String(key)));
        const include = Array.isArray(options.includeKeys) ? options.includeKeys.map(String) : null;
        const fieldEntries = (include
            ? include.filter((key) => Object.prototype.hasOwnProperty.call(fields, key)).map((key) => [key, fields[key]])
            : Object.entries(fields))
            .filter(([key]) => !exclude.has(String(key)));
        if (!fieldEntries.length) return null;
        // #16: pinned field rows float to the top of the section's grid in their
        // existing natural order; unpinned rows follow. Section bubble is handled
        // separately in partitionTrackedEntriesByPin.
        const pinnedFieldEntries = [];
        const unpinnedFieldEntries = [];
        for (const fieldEntry of fieldEntries) {
            if (isFieldPinned(entry, fieldEntry[0], surface)) {
                pinnedFieldEntries.push(fieldEntry);
            } else {
                unpinnedFieldEntries.push(fieldEntry);
            }
        }
        const orderedFieldEntries = [...pinnedFieldEntries, ...unpinnedFieldEntries];
        const grid = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;min-width:0;`);
        for (const [key, value] of orderedFieldEntries) {
            const rendered = formatGenerationValue(value);
            const token = fieldSearchToken(key, rendered);
            const cellInfo = { entry, fieldKey: String(key), value: rendered, displayKind: "generic" };
            const cell = makeMetaCell(key, trackedFieldDisplayText(entry, key, rendered), {
                copy: resolveTrackedFieldCopy(entry, key),
                onContextMenu: (event) => handleTrackedFieldContextMenu(event, cellInfo, surface),
            });
            cell.style.cursor = "pointer";
            applyFieldCellActiveStyle(cell, surface, entry, key, token);
            if (isFieldPinned(entry, key, surface)) {
                const titleEl = cell.firstChild;
                if (titleEl) {
                    const pinIcon = style(document.createElement("span"), `color:#8fc0f0;margin-right:4px;`);
                    pinIcon.textContent = "📌";
                    titleEl.prepend(pinIcon);
                }
                cell.title = "Pinned to top — right-click to unpin";
            }
            const supplied = ctx?.controlSupplied?.(entry, key);
            if (supplied && cell.firstChild) {
                const chip = style(document.createElement("span"), `margin-left:6px;padding:0 4px;border-radius:3px;border:1px solid rgba(143,192,240,0.4);color:#8fc0f0;font-size:9px;`);
                chip.textContent = "Control";
                chip.title = `Set by the Control “${supplied.label}”`;
                cell.firstChild.appendChild(chip);
            }
            if (typeof options.decorate === "function") options.decorate(cell, String(key));
            cell.addEventListener("click", (event) => handleTrackedFieldClick(event, cellInfo, surface));
            grid.appendChild(cell);
        }
        return grid;
    }

    function applyFieldCellActiveStyle(cell, surface, entry, fieldKey, token) {
        const inCompare = compareModeActive();
        // In compare mode, "A" filter == comparePickerQuery (overlay-scoped), not the
        // gallery's main state.query. Outside compare, A == state.query and there is no B.
        const activeA = inCompare ? compareSearchHasToken("A", token) : searchHasToken(token);
        const activeB = inCompare && compareSearchHasToken("B", token);
        if (activeA && activeB) {
            cell.style.background = "linear-gradient(90deg, rgba(143,192,240,0.16) 0%, rgba(143,192,240,0.16) 50%, rgba(232,184,109,0.18) 50%, rgba(232,184,109,0.18) 100%)";
            cell.style.borderColor = "rgba(187,176,170,0.55)";
            cell.style.boxShadow = "inset 0 0 0 1px rgba(187,176,170,0.22)";
        } else if (activeA) {
            cell.style.background = "rgba(143,192,240,0.16)";
            cell.style.borderColor = "rgba(143,192,240,0.55)";
            cell.style.boxShadow = "inset 0 0 0 1px rgba(143,192,240,0.22)";
        } else if (activeB) {
            cell.style.background = "rgba(232,184,109,0.16)";
            cell.style.borderColor = "rgba(232,184,109,0.55)";
            cell.style.boxShadow = "inset 0 0 0 1px rgba(232,184,109,0.22)";
        }
    }

    function renderGenerationSection(asset) {
        const detail = assetDetail(asset);
        if (detail.status !== "ready") return renderDetailStatus(asset, detail);
        const generationParams = detail.params || {};
        const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;`);
        if (asset.prompt) {
            wrap.appendChild(makeSectionTitle("Prompt"));
            const promptBox = style(document.createElement("div"), `padding:8px;border-radius:8px;background:rgba(255,255,255,0.03);border:1px solid ${CHROME.borderSoft};color:#d9e0e6;font-size:10px;line-height:1.45;white-space:pre-wrap;`);
            promptBox.textContent = asset.prompt;
            attachCopyToElement(promptBox, { kind: "value", label: "Copy prompt", text: asset.prompt }, "prompt");
            wrap.appendChild(promptBox);
        }
        const generationEntries = Object.entries(generationParams);
        if (generationEntries.length) {
            wrap.appendChild(makeSectionTitle("Generation"));
            const grid = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;min-width:0;`);
            for (const [key, value] of generationEntries) {
                grid.appendChild(makeMetaCell(key, formatGenerationValue(value)));
            }
            wrap.appendChild(grid);
        }
        if (!asset.prompt && !generationEntries.length) {
            const empty = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;font-style:italic;`);
            empty.textContent = "No generation metadata stored for this asset.";
            wrap.appendChild(empty);
        }
        return wrap;
    }

    // A View pane's own rows: which View and node, its kind, its status. Display only.
    function externalDetailsSection(item) {
        const section = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;min-width:0;`);
        const rowsOf = (entry) => [...entry.details, ...(entry.note ? [["Note", entry.note]] : [])];
        const cells = rowsOf(item).map(([label, value]) => {
            const copy = { kind: "value", label: "Copy value", text: value };
            const cell = makeMetaCell(label, value, { copy });
            section.appendChild(cell);
            return { label, copy, content: cell.children[1] };
        });
        // Its pane says something else now (a step): the words are written in place,
        // since a rebuild would drop a press. False asks for the rebuild (other rows).
        state.overlayState.externalTextRefreshers.push({ el: section, write: () => {
            const rows = rowsOf(overlayItem(item.asset_id) || item);
            if (rows.length !== cells.length || rows.some(([label], i) => label !== cells[i].label)) return false;
            rows.forEach(([, value], i) => {
                if (cells[i].copy.text === value) return;
                cells[i].copy.text = value;
                cells[i].content.textContent = value;
            });
            return true;
        } });
        return section;
    }

    function renderOverlayMetadataPanel(assetOrAssets, options = {}) {
        const assetList = (Array.isArray(assetOrAssets) ? assetOrAssets : [assetOrAssets]).filter(Boolean);
        if (!assetList.length) return document.createElement("div");
        const role = options.role || (assetList.length > 1 ? "compare" : "single");
        // Single-asset overlay -> right-rail wide panel (~360px); compare panels are narrower
        // because two of them flank the media at left and right screen edges.
        const isCompareSide = role === "A" || role === "B";
        const panelFlex = isCompareSide
            ? `flex:0 0 min(300px,22vw);max-width:340px;min-width:220px;`
            : `flex:0 0 min(360px,32vw);max-width:420px;min-width:260px;`;
        const panel = chromeScroller(style(document.createElement("div"), `${panelFlex}min-height:0;overflow:auto;display:flex;flex-direction:column;gap:10px;padding:10px;border-radius:10px;background:rgba(10,15,20,0.72);border:1px solid ${CHROME.border};${chromeScrollbarCss()}`));
        const header = style(document.createElement("div"), `display:flex;align-items:center;gap:6px;color:#f1f5f8;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;`);
        if (isCompareSide) {
            const sideBadge = style(document.createElement("span"), `padding:2px 6px;border-radius:999px;font-size:9px;font-weight:800;letter-spacing:0.06em;background:${role === "A" ? "rgba(143,192,240,0.18)" : "rgba(232,184,109,0.18)"};color:${role === "A" ? "#c5dff7" : "#f0d8a8"};border:1px solid ${role === "A" ? "rgba(143,192,240,0.4)" : "rgba(232,184,109,0.4)"};`);
            sideBadge.textContent = overlayPolicy().chooserTitle(role);
            header.append(sideBadge);
        } else {
            header.textContent = "Metadata";
        }
        panel.appendChild(header);
        if (isCompareSide && overlayPolicy().metadataFilters) {
            const hint = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;`);
            hint.textContent = "Left click = filter A | Right click = filter B";
            panel.appendChild(hint);
        }
        // Restore prior scroll position so switching assets / toggling tokens does not jerk
        // the user back to the top of the metadata list. Per-side scrollTop is tracked on
        // overlayState; updated on every scroll event below.
        const scrollKey = isCompareSide ? `metadataScrollTop${role}` : "metadataScrollTopSingle";
        requestAnimationFrame(() => {
            const stored = state.overlayState[scrollKey];
            if (typeof stored === "number" && Number.isFinite(stored)) panel.scrollTop = stored;
        });
        panel.addEventListener("scroll", () => {
            state.overlayState[scrollKey] = panel.scrollTop;
        }, { passive: true });
        for (const item of assetList) {
            const section = style(document.createElement("div"), `display:flex;flex-direction:column;gap:8px;min-width:0;`);
            if (isCompareSide) {
                const title = style(document.createElement("div"), `color:#dce8f2;font-size:11px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
                title.textContent = assetDisplayName(item);
                title.title = assetDisplayName(item);
                attachCopyToElement(title, { kind: "value", label: "Copy asset name", text: assetDisplayName(item) }, "asset name");
                section.appendChild(title);
            }
            if (item.external) {
                section.appendChild(externalDetailsSection(item));
                panel.appendChild(section);
                continue;
            }
            const quick = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;`);
            quick.append(
                makeMetaCell("Type", assetKindLabel(item.asset_type)),
                makeMetaCell("Workflow", workflowStatusLabel(item)),
                makeMetaCell("Duration", formatDuration(item)),
                makeMetaCell(item.asset_type === "artifact" ? "Size" : "Resolution", item.asset_type === "artifact" ? formatBytes(item.size_bytes) : formatResolution(item)),
            );
            if (item.asset_type !== "artifact") {
                quick.appendChild(makeMetaCell("On Disk", formatAssetSizeOnDisk(item)));
            }
            section.appendChild(quick);
            const tracked = renderTrackedMetadataSection(item);
            if (tracked) section.appendChild(tracked);
            section.appendChild(renderGenerationSection(item));
            panel.appendChild(section);
        }
        return panel;
    }

    function renderSynchronizedScrubBar(mediaEls, opts = {}) {
        const mediaList = (mediaEls || []).filter(Boolean);
        const { transport = null } = opts;
        const fps = Number(opts.fps) || 0;
        const wrap = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:6px;background:rgba(255,255,255,0.03);border:1px solid #343434;`);
        const track = style(document.createElement("div"), `position:relative;flex:1 1 auto;height:10px;border-radius:999px;background:#1a2631;cursor:pointer;overflow:hidden;`);
        const fill = style(document.createElement("div"), `position:absolute;left:0;top:0;bottom:0;width:0;background:linear-gradient(90deg,#6fa7d8,#8fc0f0);`);
        track.appendChild(fill);
        const label = style(document.createElement("div"), `color:#a9bccb;font-size:10px;white-space:nowrap;min-width:72px;text-align:right;`);
        wrap.append(track, label);

        let dragging = false;
        const primary = () => mediaList[0] || null;
        const duration = () => {
            if (transport) return transport.duration();
            const values = mediaList
                .map((media) => Number(media?.duration))
                .filter((value) => Number.isFinite(value) && value > 0);
            return values.length ? Math.max(...values) : 0;
        };
        const currentTime = () => {
            if (transport) return clamp(transport.getPlayhead(), 0, duration() || Number.MAX_SAFE_INTEGER);
            return clamp(Number(primary()?.currentTime) || 0, 0, duration() || Number.MAX_SAFE_INTEGER);
        };
        const updateUI = () => {
            const total = duration();
            const current = currentTime();
            const ratio = total > 0 ? current / total : 0;
            fill.style.width = `${ratio * 100}%`;
            label.textContent = formatScrubLabel(current, total, fps);
        };
        const seekFromClientX = (clientX) => {
            const total = duration();
            if (!total) return;
            const rect = track.getBoundingClientRect();
            const ratio = clamp((clientX - rect.left) / Math.max(1, rect.width), 0, 1);
            const nextTime = ratio * total;
            if (transport) {
                transport.seek(nextTime);
            } else {
                for (const media of mediaList) {
                    media.currentTime = nextTime;
                }
            }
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
        };
        const handlePointerDown = (event) => {
            event.preventDefault();
            dragging = true;
            seekFromClientX(event.clientX);
            window.addEventListener("mousemove", handlePointerMove);
            window.addEventListener("mouseup", handlePointerUp);
        };

        track.addEventListener("mousedown", handlePointerDown);
        const unsubscribeTransport = transport?.subscribe?.(updateUI) || null;
        for (const media of mediaList) {
            media.addEventListener?.("timeupdate", updateUI);
            media.addEventListener?.("loadedmetadata", updateUI);
            media.addEventListener?.("durationchange", updateUI);
            media.addEventListener?.("ended", updateUI);
        }
        updateUI();

        return {
            el: wrap,
            cleanup() {
                dragging = false;
                window.removeEventListener("mousemove", handlePointerMove);
                window.removeEventListener("mouseup", handlePointerUp);
                track.removeEventListener("mousedown", handlePointerDown);
                unsubscribeTransport?.();
                for (const media of mediaList) {
                    media.removeEventListener?.("timeupdate", updateUI);
                    media.removeEventListener?.("loadedmetadata", updateUI);
                    media.removeEventListener?.("durationchange", updateUI);
                    media.removeEventListener?.("ended", updateUI);
                }
            },
        };
    }

    function mediaDurationSeconds(media, fallback = 0) {
        const value = Number(media?.duration);
        if (Number.isFinite(value) && value > 0) return value;
        const safeFallback = Number(fallback);
        return Number.isFinite(safeFallback) && safeFallback > 0 ? safeFallback : 0;
    }

    function assetDurationSeconds(asset) {
        const value = Number(asset?.duration_sec);
        if (Number.isFinite(value) && value > 0) return value;
        const frames = Number(asset?.frame_count);
        const fps = assetFps(asset);
        return Number.isFinite(frames) && frames > 0 ? frames / fps : 0;
    }

    function assetFps(asset) {
        const candidates = [
            asset?.metadata?.fps,
            asset?.generation_summary?.fps ?? asset?.generation_params?.fps,
            asset?.fps,
        ];
        for (const value of candidates) {
            const fps = Number(value);
            if (Number.isFinite(fps) && fps > 0) return fps;
        }
        return 30;
    }

    // Restore scrub position + play state captured before the previous renderInspectOverlay()
    // teardown onto a freshly-mounted single media element. The new source loads async (blob),
    // so apply on loadedmetadata when the element isn't ready yet. Returns a cleanup that
    // cancels a pending restore if the overlay is torn down before metadata arrives.
    function restoreOverlayMediaPlayback(media, carried) {
        if (!media || !carried) return () => {};
        let cancelled = false;
        const apply = () => {
            if (cancelled) return;
            const dur = Number(media.duration);
            const target = Math.max(0, Number(carried.time) || 0);
            try {
                media.currentTime = (Number.isFinite(dur) && dur > 0) ? Math.min(target, dur - 0.001) : target;
            } catch {
                // Some browsers reject currentTime before metadata is loaded.
            }
            // A teardown rejects a pending play(); only this restore's own refusal counts.
            if (carried.playing) void media.play?.()?.catch?.(() => { if (!cancelled) carried.onRefused?.(); });
        };
        if (media.readyState >= 1 && Number.isFinite(media.duration) && media.duration > 0) {
            apply();
            return () => { cancelled = true; };
        }
        const onMeta = () => { media.removeEventListener("loadedmetadata", onMeta); apply(); };
        media.addEventListener("loadedmetadata", onMeta);
        return () => { cancelled = true; media.removeEventListener("loadedmetadata", onMeta); };
    }

    // ---------- At end: Stop / Loop / Next (single Inspect view) ----------

    // What the single view does at the end. Compare has no At end, also when it
    // draws the single view for want of a second candidate; nor has a live
    // sampling preview, which keeps changing.
    function endOfMediaChoice(asset) {
        const overlay = state.overlayState;
        if (overlay.compareMode || asset?.live) return "stop";
        return VALID_END_OF_MEDIA.has(overlay.endOfMedia) ? overlay.endOfMedia : "stop";
    }

    function dropAutoplayIntent(signature) {
        if (state.overlayState.pendingAutoplay?.signature === signature) state.overlayState.pendingAutoplay = null;
    }

    // The ended item's successor in ArrowDown order, opened and started.
    function playNextAfterEnded(asset, media) {
        const next = nextPlayableOverlayItem(overlayAssets(), asset.asset_id, {
            isBlocked: videoBlocked,
        });
        if (!next) return;
        if (next.asset_id === asset.asset_id) {
            // The only playable item: again from the start, in place.
            try { media.currentTime = 0; } catch { /* not seekable yet */ }
            void media.play?.()?.catch?.(() => {});
            return;
        }
        state.overlayState.pendingAutoplay = { session: state.overlaySession, signature: `s:${next.asset_id}` };
        showOverlayItem(next.asset_id);
    }

    /**
     * At end for the single view's video or audio element: applies Loop, and
     * with Next opens the next playable item when this one ends after playing
     * (an `ended` from a seek to the end while paused is ignored). Returns
     * `{ el, cleanup }`: the Stop / Loop / Next control, or null where the view
     * has no At end.
     */
    function attachEndOfMedia(media, asset) {
        const overlay = state.overlayState;
        const session = state.overlaySession;
        const signature = `s:${asset.asset_id}`;
        const offered = !overlay.compareMode && !asset.live;
        let wasPlaying = false;
        const buttons = [];
        const apply = () => {
            const choice = endOfMediaChoice(asset);
            media.loop = choice === "loop";
            for (const [btn, value] of buttons) setActionButtonVariant(btn, choice === value ? "active" : "subtle");
        };
        const onPlaying = () => {
            wasPlaying = true;
            dropAutoplayIntent(signature);
        };
        // At the end a playing element pauses just before `ended`; it was still playing.
        const onPause = () => { if (!media.ended) wasPlaying = false; };
        const onEnded = () => {
            const played = wasPlaying;
            wasPlaying = false;
            if (!played || endOfMediaChoice(asset) !== "next") return;
            if (!overlay.open || state.overlaySession !== session || overlay.mediaSignature !== signature) return;
            playNextAfterEnded(asset, media);
        };
        media.addEventListener("playing", onPlaying);
        media.addEventListener("pause", onPause);
        media.addEventListener("ended", onEnded);
        let el = null;
        if (offered) {
            el = style(document.createElement("div"), `display:flex;align-items:center;gap:4px;`);
            const label = style(document.createElement("span"), `color:${CHROME.textDim};font-size:10px;margin-right:2px;`);
            label.textContent = "At end";
            el.appendChild(label);
            for (const [text, value, title] of [
                ["Stop", "stop", "Stop at the end"],
                ["Loop", "loop", "Play again from the start"],
                ["Next", "next", "Play the next video or audio in this list"],
            ]) {
                const btn = makeActionButton("subtle");
                btn.textContent = text;
                btn.title = title;
                btn.addEventListener("click", () => {
                    overlay.endOfMedia = value;
                    apply();
                    persistInspectorSetting("endOfMedia", value);
                });
                buttons.push([btn, value]);
                el.appendChild(btn);
            }
        }
        overlay.applyEndOfMedia = apply;
        apply();
        return {
            el,
            cleanup: () => {
                media.removeEventListener("playing", onPlaying);
                media.removeEventListener("pause", onPause);
                media.removeEventListener("ended", onEnded);
                if (overlay.applyEndOfMedia === apply) overlay.applyEndOfMedia = null;
            },
        };
    }

    // Compare-mode analog: restore through the linked transport (shared playhead) once the
    // primary media is ready. Guards a play() resume from re-arming a RAF on a torn-down transport.
    function restoreOverlayTransportPlayback(transport, primaryMedia, carried) {
        if (!transport || !carried) return () => {};
        let cancelled = false;
        const apply = () => {
            if (cancelled) return;
            transport.seek(Math.max(0, Number(carried.time) || 0));
            if (carried.playing) transport.play();
        };
        if (primaryMedia && primaryMedia.readyState >= 1) {
            apply();
            return () => { cancelled = true; };
        }
        const onMeta = () => { primaryMedia?.removeEventListener?.("loadedmetadata", onMeta); apply(); };
        primaryMedia?.addEventListener?.("loadedmetadata", onMeta);
        return () => { cancelled = true; primaryMedia?.removeEventListener?.("loadedmetadata", onMeta); };
    }

    function createLinkedMediaTransport(mediaEls, options = {}) {
        const mediaList = (mediaEls || []).filter(Boolean);
        const fallbackDurations = Array.isArray(options.fallbackDurations) ? options.fallbackDurations : [];
        const listeners = new Set();
        let playhead = 0;
        let playing = false;
        let rafId = 0;
        let lastDriftCorrectionAt = 0;

        const duration = () => {
            const values = mediaList.map((media, index) => mediaDurationSeconds(media, fallbackDurations[index] || 0));
            return values.length ? Math.max(...values) : 0;
        };
        const snapshot = () => ({ playhead, duration: duration(), playing });
        const notify = () => {
            const value = snapshot();
            for (const listener of listeners) {
                listener(value);
            }
        };
        const mediaTargetTime = (media, index, nextTime) => {
            const mediaDuration = mediaDurationSeconds(media, fallbackDurations[index] || duration());
            return mediaDuration > 0 ? clamp(nextTime, 0, mediaDuration) : Math.max(0, nextTime);
        };
        const primaryReferenceTime = () => {
            const primary = mediaList[0];
            const primaryTime = Number(primary?.currentTime);
            if (!Number.isFinite(primaryTime)) return null;
            const total = duration();
            const primaryDuration = mediaDurationSeconds(primary, fallbackDurations[0] || total);
            if (primaryDuration > 0 && total > primaryDuration + 0.05 && primaryTime >= primaryDuration - 0.05) {
                return null;
            }
            return primaryTime;
        };
        const playbackClockTime = () => {
            const primaryTime = primaryReferenceTime();
            if (Number.isFinite(primaryTime)) return primaryTime;
            const values = mediaList
                .map((media) => Number(media?.currentTime))
                .filter((value) => Number.isFinite(value));
            return values.length ? Math.max(...values) : playhead;
        };
        const syncMediaTimes = (force = false) => {
            mediaList.forEach((media, index) => {
                const target = mediaTargetTime(media, index, playhead);
                if (force || Math.abs((Number(media.currentTime) || 0) - target) > 0.04) {
                    try {
                        media.currentTime = target;
                    } catch {
                        // Some browsers reject currentTime before metadata is loaded.
                    }
                }
            });
        };
        const recoverSecondaryDrift = (timestamp) => {
            if (!playing || mediaList.length < 2) return;
            if (timestamp - lastDriftCorrectionAt < 1000) return;
            const primaryTime = primaryReferenceTime();
            if (!Number.isFinite(primaryTime)) return;
            for (let index = 1; index < mediaList.length; index++) {
                const media = mediaList[index];
                if (!media || media.seeking || media.readyState < 2) continue;
                const target = mediaTargetTime(media, index, primaryTime);
                const drift = Math.abs((Number(media.currentTime) || 0) - target);
                if (drift < 0.25) continue;
                try {
                    media.currentTime = target;
                    lastDriftCorrectionAt = timestamp;
                } catch {
                    // Some browsers reject currentTime before metadata is loaded.
                }
            }
        };
        const stopRaf = () => {
            if (rafId) {
                cancelAnimationFrame(rafId);
                rafId = 0;
            }
        };
        const pause = () => {
            const wasPlaying = playing;
            playing = false;
            stopRaf();
            for (const media of mediaList) {
                media.pause?.();
            }
            if (wasPlaying) notify();
        };
        const tick = (timestamp) => {
            if (!playing) return;
            const total = duration();
            playhead = clamp(playbackClockTime(), 0, total || Number.MAX_SAFE_INTEGER);
            recoverSecondaryDrift(timestamp);
            notify();
            if (total > 0 && playhead >= total - 0.001) {
                pause();
                return;
            }
            rafId = requestAnimationFrame(tick);
        };
        const play = () => {
            const total = duration();
            if (total > 0 && playhead >= total - 0.001) {
                playhead = 0;
            }
            syncMediaTimes(true);
            playing = true;
            for (const [index, media] of mediaList.entries()) {
                const mediaDuration = mediaDurationSeconds(media, fallbackDurations[index] || total);
                if (mediaDuration > 0 && playhead >= mediaDuration - 0.001) continue;
                void media.play?.().catch?.(() => {});
            }
            stopRaf();
            rafId = requestAnimationFrame(tick);
            notify();
        };
        const seek = (nextTime) => {
            playhead = clamp(Number(nextTime) || 0, 0, duration() || Number.MAX_SAFE_INTEGER);
            syncMediaTimes(true);
            notify();
        };
        const step = (deltaSeconds) => {
            pause();
            seek(playhead + deltaSeconds);
        };

        const metadataHandler = () => {
            if (!playing) syncMediaTimes(false);
            notify();
        };
        for (const media of mediaList) {
            media.addEventListener?.("loadedmetadata", metadataHandler);
            media.addEventListener?.("durationchange", metadataHandler);
        }

        return {
            duration,
            getPlayhead: () => playhead,
            isPlaying: () => playing,
            play,
            pause,
            toggle: () => (playing ? pause() : play()),
            seek,
            step,
            subscribe(listener) {
                listeners.add(listener);
                listener(snapshot());
                return () => listeners.delete(listener);
            },
            cleanup() {
                pause();
                stopRaf();
                listeners.clear();
                for (const media of mediaList) {
                    media.removeEventListener?.("loadedmetadata", metadataHandler);
                    media.removeEventListener?.("durationchange", metadataHandler);
                }
            },
        };
    }

    function attachRightClickVideoScrub(surface, transport, mediaEls, options = {}) {
        if (!surface || !transport) return () => {};
        const mediaList = (mediaEls || []).filter(Boolean);
        const readout = style(document.createElement("div"), `position:fixed;z-index:100002;padding:4px 7px;border-radius:6px;background:rgba(5,10,15,0.92);border:1px solid ${CHROME.borderStrong};color:${CHROME.text};font-size:10px;pointer-events:none;opacity:0;transition:opacity 140ms ease;`);
        document.body.appendChild(readout);
        let pending = false;
        let dragging = false;
        let startX = 0;
        let startY = 0;
        let startTime = 0;
        let previousMuted = [];

        const setReadout = (event, nextTime) => {
            const fps = Number(options.fps) || 30;
            const frame = Math.max(0, Math.round(nextTime * fps));
            readout.textContent = `${formatClockTime(nextTime)} | f${frame}`;
            readout.style.left = `${event.clientX + 12}px`;
            readout.style.top = `${event.clientY + 12}px`;
            readout.style.opacity = "1";
        };
        const timeFromDeltaX = (clientX) => {
            const total = transport.duration();
            if (!total) return 0;
            const rect = surface.getBoundingClientRect();
            const deltaRatio = (clientX - startX) / Math.max(1, rect.width);
            return clamp(startTime + deltaRatio * total, 0, total);
        };
        const beginMute = () => {
            previousMuted = mediaList.map((media) => media.muted);
            for (const media of mediaList) {
                media.muted = true;
            }
        };
        const endMute = () => {
            mediaList.forEach((media, index) => {
                media.muted = previousMuted[index] ?? media.muted;
            });
            previousMuted = [];
        };
        const scrubToEvent = (event) => {
            const nextTime = timeFromDeltaX(event.clientX);
            transport.seek(nextTime);
            setReadout(event, nextTime);
        };
        const handleMouseMove = (event) => {
            if (!pending) return;
            if (!dragging) {
                const distance = Math.hypot(event.clientX - startX, event.clientY - startY);
                if (distance < 5) return;
                dragging = true;
            }
            event.preventDefault();
            scrubToEvent(event);
        };
        const handleMouseUp = (event) => {
            if (!pending) return;
            if (dragging) {
                scrubToEvent(event);
            }
            pending = false;
            dragging = false;
            endMute();
            window.removeEventListener("mousemove", handleMouseMove);
            window.removeEventListener("mouseup", handleMouseUp);
            setTimeout(() => {
                readout.style.opacity = "0";
            }, 180);
        };
        const handleMouseDown = (event) => {
            if (event.button !== 2) return;
            event.preventDefault();
            event.stopPropagation();
            pending = true;
            dragging = false;
            startX = event.clientX;
            startY = event.clientY;
            startTime = transport.getPlayhead();
            beginMute();
            window.addEventListener("mousemove", handleMouseMove);
            window.addEventListener("mouseup", handleMouseUp);
        };
        const handleContextMenu = (event) => {
            event.preventDefault();
        };

        surface.addEventListener("mousedown", handleMouseDown);
        surface.addEventListener("contextmenu", handleContextMenu);

        return () => {
            pending = false;
            dragging = false;
            endMute();
            window.removeEventListener("mousemove", handleMouseMove);
            window.removeEventListener("mouseup", handleMouseUp);
            surface.removeEventListener("mousedown", handleMouseDown);
            surface.removeEventListener("contextmenu", handleContextMenu);
            readout.remove();
        };
    }

    function showInspectOverlayShortcutHelp() {
        const overlayEl = state.overlayState.overlayEl;
        if (!overlayEl) return;
        const existing = overlayEl.querySelector("[data-sonder-inspect-help='1']");
        if (existing) {
            existing.remove();
            return;
        }
        const backdrop = style(document.createElement("div"), `position:fixed;inset:0;z-index:100001;background:rgba(0,0,0,0.46);display:flex;align-items:center;justify-content:center;padding:24px;box-sizing:border-box;`);
        backdrop.dataset.sonderInspectHelp = "1";
        const panel = chromeScroller(style(document.createElement("div"), `width:min(520px,100%);max-height:min(680px,90vh);overflow:auto;border-radius:12px;background:${CHROME.panelRaised};border:1px solid ${CHROME.borderStrong};box-shadow:0 18px 60px rgba(0,0,0,0.48);padding:16px;box-sizing:border-box;${chromeScrollbarCss()}`));
        const header = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;`);
        const title = style(document.createElement("div"), `color:${CHROME.text};font-size:13px;font-weight:700;`);
        title.textContent = "Inspect Overlay Shortcuts";
        const closeBtn = makeActionButton("subtle");
        closeBtn.textContent = "Close";
        header.append(title, closeBtn);
        const list = style(document.createElement("div"), `display:flex;flex-direction:column;gap:4px;`);
        for (const [key, desc] of inspectHelpRows(INSPECT_OVERLAY_SHORTCUTS, isExternalOverlay())) {
            const row = style(document.createElement("div"), `display:grid;grid-template-columns:minmax(116px,auto) minmax(0,1fr);gap:12px;padding:5px 0;border-bottom:1px solid rgba(255,255,255,0.05);`);
            const keyEl = style(document.createElement("div"), `color:#9fc9ec;font-size:11px;font-family:${FONT.mono};white-space:nowrap;`);
            keyEl.textContent = key;
            const descEl = style(document.createElement("div"), `color:${CHROME.text};font-size:11px;min-width:0;`);
            descEl.textContent = desc;
            row.append(keyEl, descEl);
            list.appendChild(row);
        }
        panel.append(header, list);
        backdrop.appendChild(panel);
        overlayEl.appendChild(backdrop);
        const close = () => backdrop.remove();
        closeBtn.addEventListener("click", close);
        backdrop.addEventListener("mousedown", (event) => {
            if (event.target === backdrop) close();
        });
        state.overlayState.cleanupFns.push(() => backdrop.remove());
    }

    function clearOverlayRuntime() {
        const overlay = state.overlayState;
        for (const cleanup of overlay.cleanupFns.splice(0)) {
            try {
                cleanup?.();
            } catch (error) {
                console.warn("[Sonder] Overlay cleanup failed:", error);
            }
        }
        overlay.togglePlayback = null;
        overlay.pausePlayback = null;
        overlay.seekPlayback = null;
        overlay.stepVideoCompare = null;
        overlay.stepVideoSingle = null;
        overlay.videoCompareFps = 30;
        overlay.applyAudioMonitor = null;
        overlay.applyEndOfMedia = null;
        overlay.captureMediaState = null;
        overlay.externalMedia.length = 0;
        overlay.externalRefresh = null;
        overlay.externalTextRefreshers.length = 0;
    }

    function overlayScope(requestedAssetId) {
        const external = state.overlayState.external;
        if (external) return resolveInspectOverlayScope({ origin: "external", requestedAssetId, externalItems: external.items });
        return resolveInspectOverlayScope({
            origin: state.overlayState.origin,
            requestedAssetId,
            visibleAssets: activeNavigableAssets(),
            sortedProjectAssets: sortAssets(data.assets),
        });
    }

    function overlayAssets() {
        return overlayScope(state.overlayState.assetId).assets;
    }

    function currentOverlayAsset() {
        const assetId = state.overlayState.assetId;
        return assetId ? overlayScope(assetId).asset : null;
    }

    // Lets an external session go, exactly once, whatever closes or replaces it.
    // `notifyClosed` is false when another Inspect takes its place.
    function clearExternalSession({ notifyClosed = true } = {}) {
        const overlay = state.overlayState;
        const { external, externalOff, onExternalClosed } = overlay;
        if (!external) return;
        overlay.external = null;
        overlay.externalOff = null;
        overlay.onExternalClosed = null;
        overlay.initialMediaState = null;
        externalOff?.();
        external.release();
        if (!notifyClosed) return;
        try { onExternalClosed?.(); } catch (error) { console.warn("[Sonder] Inspect closed hook failed:", error); }
    }

    // Compare's candidates: images, video and audio of the same type. Text and
    // other artifacts have none, so Compare is never offered for them.
    function sameTypeOverlayAssets(asset) {
        if (!isComparableOverlayItem(asset)) return [];
        return overlayAssets().filter((entry) => entry.asset_type === asset.asset_type);
    }

    function resetOverlayTransform() {
        state.overlayState.zoomLevel = 1;
        state.overlayState.panX = 0;
        state.overlayState.panY = 0;
        state.overlayState.sideBySideTransforms = {
            a: { zoomLevel: 1, panX: 0, panY: 0 },
            b: { zoomLevel: 1, panX: 0, panY: 0 },
        };
    }

    // Whether the focus is Inspect's to move: in the overlay, or nowhere (a rebuild
    // drops the element that had it).
    function overlayHoldsFocus() {
        const focused = document.activeElement;
        return !focused || focused === document.body || !!state.overlayState.overlayEl?.contains(focused);
    }

    // The text on the stage takes the keys (Home, End, Page Up and Page Down scroll
    // it): when it comes on stage, and again after a rebuild that dropped the focus.
    function focusTextStage() {
        const overlay = state.overlayState;
        if (!overlay.textBox?.isConnected) return;
        const key = `${state.overlaySession}:${overlay.assetId}`;
        if (overlay.textFocusKey === key && !overlayHoldsFocus()) return;
        overlay.textFocusKey = key;
        overlay.textBox.focus({ preventScroll: true });
    }

    function closeInspectOverlay() {
        if (!state.overlayState.open) return;
        const fromGallery = state.overlayState.origin === "gallery";
        const returnFocus = state.overlayState.returnFocus;
        state.overlayState.returnFocus = null;
        state.overlayState.textFocusKey = "";
        clearOverlayRuntime();
        // Its media may sound; the editor gives a pane its sound back.
        try { options.onInspectOpenChange?.(false); } catch (error) { console.warn("[Sonder] Inspect close hook failed:", error); }
        state.overlayState.stageImage = null;
        state.overlayState.compareStageMedia = null;
        state.overlayState.open = false;
        state.overlayState.assetId = "";
        state.overlayState.origin = "gallery";
        state.overlayState.compareMode = false;
        state.overlayState.showMetadata = false;
        state.overlayState.compareLeftAssetId = "";
        state.overlayState.compareRightAssetId = "";
        state.overlayState.comparePickerQuery = "";
        state.overlayState.comparePickerQueryB = "";
        resetCompareSearchDrafts();
        state.overlayState.comparePickerSortMode = DEFAULT_SORT_MODE;
        state.overlayState.metadataScrollTopSingle = 0;
        state.overlayState.metadataScrollTopA = 0;
        state.overlayState.metadataScrollTopB = 0;
        state.overlayMetadataRefresh = null;
        state.overlayCompareChoosersRefresh = null;
        state.overlayCompareFavoriteRefresh = null;
        state.overlayState.showWaveform = false;
        state.overlayState.audioFocus = "none";
        state.overlayState.audioTempFlip = false;
        state.overlayState.togglePlayback = null;
        state.overlayState.stepVideoCompare = null;
        state.overlayState.stepVideoSingle = null;
        state.overlayState.videoCompareFps = 30;
        state.overlayState.applyAudioMonitor = null;
        state.overlayState.captureMediaState = null;
        state.overlayState.carriedMediaState = null;
        state.overlayState.pendingAutoplay = null;
        state.overlayState.mediaSignature = "";
        state.overlayState.overlayEl?.remove();
        state.overlayState.overlayEl = null;
        clearOverlayMediaCache();
        // Typing held while Inspect was open applies now.
        applyTypedSearch();
        // After the overlay is gone: the host may move focus back to a pane.
        clearExternalSession();
        if (!state.destroyed && !state.inspectorCollapsed) {
            renderDetail(selectedAsset());
        }
        // Nothing has the keys now, neither a pane nor a field: they go back to where they
        // were, or to the list Inspect opened from. After the inspector redrew, which
        // drops its own Open in Inspect.
        if (!state.destroyed && overlayHoldsFocus()) {
            (returnFocus?.isConnected ? returnFocus : fromGallery ? listScroller : null)?.focus?.({ preventScroll: true });
        }
        syncDetailDemand();
    }

    // The zoom/pan core lives in media_zoom_pan.js (Output View panes share
    // it); the overlay's own transform state is the default here.
    function attachZoomPan(surface, targets, options = {}) {
        const normalizedOptions = typeof options === "function"
            ? { onTransform: options }
            : (options && typeof options === "object" ? options : {});
        const { onTransform = null, onClick = null, transformState = state.overlayState } = normalizedOptions;
        return attachZoomPanCore(surface, targets, { transformState, onTransform, onClick });
    }

    // An asset's waveform ({ peaks } or null): the server's, or for a View pane's
    // audio the session's own decode.
    async function overlayWaveform(asset) {
        try {
            if (asset.external) return await (state.overlayState.external?.peaksOf(asset.asset_id) ?? null);
            const resp = await fetch(buildWaveformUrl(currentProjectDir(), asset.asset_id));
            return resp.ok ? await resp.json() : null;
        } catch {
            return null;
        }
    }

    function renderWaveformPanel(assets, colors) {
        const assetList = (Array.isArray(assets) ? assets : [assets]).filter(Boolean);
        const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:8px;background:rgba(255,255,255,0.03);border:1px solid #343434;`);
        const label = style(document.createElement("div"), `color:#a9bccb;font-size:10px;text-transform:uppercase;letter-spacing:0.06em;`);
        label.textContent = assetList.length > 1 ? "Waveform Compare" : "Waveform";
        const status = style(document.createElement("div"), `color:#8ea0af;font-size:10px;`);
        status.textContent = "Loading waveform...";
        const canvas = style(document.createElement("canvas"), `width:100%;height:88px;border-radius:6px;background:#0a0f13;display:block;`);
        wrap.append(label, status, canvas);

        let active = true;

        const draw = (datasets) => {
            if (!active) return;
            const rect = canvas.getBoundingClientRect();
            const width = Math.max(320, Math.floor(rect.width || 640));
            const height = 88;
            canvas.width = width;
            canvas.height = height;
            const ctx = canvas.getContext("2d");
            ctx.clearRect(0, 0, width, height);
            ctx.fillStyle = "#0a0f13";
            ctx.fillRect(0, 0, width, height);
            ctx.strokeStyle = "rgba(255,255,255,0.08)";
            ctx.beginPath();
            ctx.moveTo(0, height / 2);
            ctx.lineTo(width, height / 2);
            ctx.stroke();

            datasets.forEach((dataset, datasetIndex) => {
                if (!dataset?.peaks?.length) return;
                ctx.strokeStyle = colors?.[datasetIndex] || "#7fc0ff";
                ctx.globalAlpha = datasetIndex === 0 ? 0.9 : 0.7;
                const peaks = dataset.peaks;
                const step = width / peaks.length;
                for (let i = 0; i < peaks.length; i++) {
                    const [minValue, maxValue] = peaks[i];
                    const x = i * step;
                    const y1 = clamp((1 - ((maxValue + 1) / 2)) * height, 0, height);
                    const y2 = clamp((1 - ((minValue + 1) / 2)) * height, 0, height);
                    ctx.beginPath();
                    ctx.moveTo(x, y1);
                    ctx.lineTo(x, y2);
                    ctx.stroke();
                }
            });
            ctx.globalAlpha = 1;
        };

        Promise.all(assetList.map(overlayWaveform)).then((datasets) => {
            if (!active) return;
            if (!datasets.some((dataset) => dataset?.peaks?.length)) {
                status.textContent = "Waveform unavailable.";
                return;
            }
            status.textContent = assetList.length > 1
                ? assetList.map((asset, index) => `${assetDisplayName(asset)}: ${colors?.[index] || "#7fc0ff"}`).join(" | ")
                : assetDisplayName(assetList[0]);
            requestAnimationFrame(() => draw(datasets));
        });

        return {
            el: wrap,
            cleanup() {
                active = false;
            },
        };
    }

    function renderInteractiveWaveform(assets, mediaEls, colors, opts = {}) {
        const { enableZoom = false, compact = false, layout = "overlay", transport = null } = opts;
        const assetList = (Array.isArray(assets) ? assets : [assets]).filter(Boolean);
        const mediaList = (Array.isArray(mediaEls) ? mediaEls : [mediaEls]).filter(Boolean);
        const primary = () => mediaList[0] || null;
        const stackedLayout = assetList.length > 1 && layout === "stacked";

        const wrapStyle = compact
            ? `display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:8px;background:rgba(255,255,255,0.03);border:1px solid #343434;`
            : `display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:8px;background:rgba(255,255,255,0.03);border:1px solid #343434;flex:1 1 auto;min-height:0;`;
        const wrap = style(document.createElement("div"), wrapStyle);
        const headerRow = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;flex:0 0 auto;`);
        const status = style(document.createElement("div"), `color:#8ea0af;font-size:10px;flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        status.textContent = "Loading waveform...";
        const timeLabel = style(document.createElement("div"), `color:#a9bccb;font-size:10px;white-space:nowrap;`);
        headerRow.append(status, timeLabel);
        const canvasStyle = compact
            ? `width:100%;height:88px;border-radius:6px;background:#0a0f13;display:block;cursor:pointer;`
            : `width:100%;flex:1 1 0;min-height:${stackedLayout ? 180 : 120}px;height:100%;border-radius:6px;background:#0a0f13;display:block;cursor:pointer;`;
        const canvas = style(document.createElement("canvas"), canvasStyle);
        wrap.append(headerRow, canvas);

        let datasets = null;
        let active = true;
        let dragging = false;
        let zoomLevel = 1;
        let viewOffset = 0;

        const duration = () => {
            if (transport) return transport.duration();
            const values = mediaList.map((m) => Number(m?.duration)).filter((v) => Number.isFinite(v) && v > 0);
            if (values.length) return Math.max(...values);
            const assetValues = assetList.map(assetDurationSeconds).filter((v) => Number.isFinite(v) && v > 0);
            return assetValues.length ? Math.max(...assetValues) : 0;
        };
        const currentTime = () => {
            if (transport) return clamp(transport.getPlayhead(), 0, duration() || Number.MAX_SAFE_INTEGER);
            return clamp(Number(primary()?.currentTime) || 0, 0, duration() || Number.MAX_SAFE_INTEGER);
        };
        const updateTimeLabel = () => {
            if (assetList.length > 1) {
                const parts = assetList.slice(0, 2).map((asset, index) => {
                    const letter = index === 0 ? "A" : "B";
                    const seconds = assetDurationSeconds(asset) || mediaDurationSeconds(mediaList[index], 0);
                    return `${letter}: ${seconds ? seconds.toFixed(1) : "0.0"}s`;
                });
                timeLabel.textContent = `${formatClockTime(currentTime())} / ${formatClockTime(duration())} (${parts.join(" | ")})`;
                return;
            }
            timeLabel.textContent = `${formatClockTime(currentTime())} / ${formatClockTime(duration())}`;
        };

        const draw = () => {
            if (!active) return;
            const rect = canvas.getBoundingClientRect();
            const dpr = window.devicePixelRatio || 1;
            const width = Math.max(320, Math.floor(rect.width || 640));
            const height = compact ? 88 : Math.max(stackedLayout ? 180 : 120, Math.floor(rect.height || 88));
            canvas.width = Math.floor(width * dpr);
            canvas.height = Math.floor(height * dpr);
            const ctx = canvas.getContext("2d");
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, width, height);
            ctx.fillStyle = "#0a0f13";
            ctx.fillRect(0, 0, width, height);
            ctx.strokeStyle = "rgba(255,255,255,0.08)";
            ctx.beginPath();
            ctx.moveTo(0, height / 2);
            ctx.lineTo(width, height / 2);
            ctx.stroke();

            if (!datasets || !datasets.some((d) => d?.peaks?.length)) {
                updateTimeLabel();
                return;
            }

            const visibleRange = 1 / zoomLevel;
            const viewStart = viewOffset;
            const viewEnd = viewOffset + visibleRange;
            const total = duration();
            const progressRatio = total > 0 ? currentTime() / total : 0;
            const progressCanvasX = total > 0 ? ((progressRatio - viewStart) / visibleRange) * width : 0;

            const rowForDataset = (datasetIndex) => {
                if (!stackedLayout) return { y: 0, height, label: "" };
                const gap = 8;
                const rowCount = Math.max(1, datasets.length);
                const rowHeight = Math.max(44, (height - gap * (rowCount - 1)) / rowCount);
                return {
                    y: datasetIndex * (rowHeight + gap),
                    height: rowHeight,
                    label: `${datasetIndex === 0 ? "A" : "B"} ${assetDisplayName(assetList[datasetIndex])}`,
                };
            };
            const drawDataset = (dataset, datasetIndex, row, bright, clipStartX = 0, clipEndX = width) => {
                if (!dataset?.peaks?.length || !total) return;
                ctx.save();
                if (clipStartX !== 0 || clipEndX !== width) {
                    ctx.beginPath();
                    ctx.rect(clipStartX, row.y, clipEndX - clipStartX, row.height);
                    ctx.clip();
                }
                ctx.strokeStyle = colors?.[datasetIndex] || "#7fc0ff";
                ctx.globalAlpha = bright
                    ? (datasetIndex === 0 ? 0.95 : 0.82)
                    : (datasetIndex === 0 ? 0.32 : 0.24);
                const peaks = dataset.peaks;
                const datasetDuration = assetDurationSeconds(assetList[datasetIndex])
                    || mediaDurationSeconds(mediaList[datasetIndex], total)
                    || total;
                const visibleStartTime = viewStart * total;
                const visibleEndTime = viewEnd * total;
                const peakStart = Math.max(0, Math.floor((visibleStartTime / datasetDuration) * peaks.length));
                const peakEnd = Math.min(peaks.length, Math.ceil((visibleEndTime / datasetDuration) * peaks.length));
                const midY = row.y + row.height / 2;
                for (let i = peakStart; i < peakEnd; i++) {
                    const [minVal, maxVal] = peaks[i];
                    const time = (i / Math.max(1, peaks.length - 1)) * datasetDuration;
                    const x = ((time / total - viewStart) / visibleRange) * width;
                    if (x < -2 || x > width + 2) continue;
                    const y1 = clamp(row.y + (1 - ((maxVal + 1) / 2)) * row.height, row.y, row.y + row.height);
                    const y2 = clamp(row.y + (1 - ((minVal + 1) / 2)) * row.height, row.y, row.y + row.height);
                    ctx.beginPath();
                    ctx.moveTo(x, y1);
                    ctx.lineTo(x, y2);
                    ctx.stroke();
                }
                if (stackedLayout) {
                    ctx.globalAlpha = 0.8;
                    ctx.fillStyle = colors?.[datasetIndex] || "#7fc0ff";
                    ctx.font = `500 10px ${FONT.sans}`;
                    ctx.fillText(row.label, 8, row.y + 14);
                    ctx.globalAlpha = 0.22;
                    ctx.strokeStyle = "#ffffff";
                    ctx.beginPath();
                    ctx.moveTo(0, midY);
                    ctx.lineTo(width, midY);
                    ctx.stroke();
                    const endRatio = datasetDuration / total;
                    const endX = ((endRatio - viewStart) / visibleRange) * width;
                    if (endX > 0 && endX < width) {
                        ctx.fillStyle = "rgba(255,255,255,0.06)";
                        ctx.fillRect(endX, row.y, width - endX, row.height);
                        ctx.globalAlpha = 0.55;
                        ctx.strokeStyle = colors?.[datasetIndex] || "#7fc0ff";
                        ctx.beginPath();
                        ctx.moveTo(endX, row.y);
                        ctx.lineTo(endX, row.y + row.height);
                        ctx.stroke();
                    }
                }
                ctx.globalAlpha = 1;
                ctx.restore();
            };
            const drawPass = (clipStartX, clipEndX, bright) => {
                datasets.forEach((dataset, datasetIndex) => {
                    drawDataset(dataset, datasetIndex, rowForDataset(datasetIndex), bright, clipStartX, clipEndX);
                });
            };

            drawPass(0, width, false);
            if (progressCanvasX > 0) {
                drawPass(0, clamp(progressCanvasX, 0, width), true);
            }

            if (progressCanvasX >= 0 && progressCanvasX <= width) {
                ctx.strokeStyle = "#ffffff";
                ctx.lineWidth = 1.5;
                ctx.globalAlpha = 0.9;
                ctx.beginPath();
                ctx.moveTo(progressCanvasX, 0);
                ctx.lineTo(progressCanvasX, height);
                ctx.stroke();
                ctx.lineWidth = 1;
                ctx.globalAlpha = 1;
            }

            updateTimeLabel();
        };

        const seekFromClientX = (clientX) => {
            const total = duration();
            if (!total) return;
            const rect = canvas.getBoundingClientRect();
            const canvasRatio = clamp((clientX - rect.left) / Math.max(1, rect.width), 0, 1);
            const visibleRange = 1 / zoomLevel;
            const timeRatio = clamp(viewOffset + canvasRatio * visibleRange, 0, 1);
            const nextTime = timeRatio * total;
            if (transport) {
                transport.seek(nextTime);
            } else {
                for (const media of mediaList) {
                    media.currentTime = nextTime;
                }
            }
            draw();
        };

        const handlePointerMove = (event) => { if (dragging) seekFromClientX(event.clientX); };
        const handlePointerUp = (event) => {
            if (!dragging) return;
            dragging = false;
            seekFromClientX(event.clientX);
            window.removeEventListener("mousemove", handlePointerMove);
            window.removeEventListener("mouseup", handlePointerUp);
        };
        const handlePointerDown = (event) => {
            event.preventDefault();
            dragging = true;
            seekFromClientX(event.clientX);
            window.addEventListener("mousemove", handlePointerMove);
            window.addEventListener("mouseup", handlePointerUp);
        };
        const handleContextMenu = (event) => {
            event.preventDefault();
        };
        canvas.addEventListener("mousedown", handlePointerDown);
        wrap.addEventListener("contextmenu", handleContextMenu);

        const handleWheel = enableZoom ? (event) => {
            event.preventDefault();
            const rect = canvas.getBoundingClientRect();
            const cursorRatio = (event.clientX - rect.left) / Math.max(1, rect.width);
            const visibleRange = 1 / zoomLevel;
            const cursorTime = viewOffset + cursorRatio * visibleRange;
            const factor = event.deltaY < 0 ? 1.2 : (1 / 1.2);
            zoomLevel = clamp(zoomLevel * factor, 1, 32);
            const newVisibleRange = 1 / zoomLevel;
            viewOffset = clamp(cursorTime - cursorRatio * newVisibleRange, 0, Math.max(0, 1 - newVisibleRange));
            draw();
        } : null;
        if (handleWheel) canvas.addEventListener("wheel", handleWheel, { passive: false });

        const ensurePlayheadVisible = () => {
            if (zoomLevel <= 1) return;
            const total = duration();
            if (!total) return;
            const ratio = currentTime() / total;
            const visibleRange = 1 / zoomLevel;
            const viewEnd = viewOffset + visibleRange;
            if (ratio < viewOffset) viewOffset = ratio;
            else if (ratio > viewEnd) viewOffset = clamp(ratio - visibleRange * 0.9, 0, Math.max(0, 1 - visibleRange));
        };

        const handleTimeUpdate = () => {
            if (!dragging) {
                ensurePlayheadVisible();
                draw();
            }
        };

        for (const media of mediaList) {
            media.addEventListener?.("timeupdate", handleTimeUpdate);
            media.addEventListener?.("loadedmetadata", draw);
            media.addEventListener?.("durationchange", draw);
            media.addEventListener?.("seeked", draw);
            media.addEventListener?.("ended", draw);
        }
        const unsubscribeTransport = transport?.subscribe?.(() => {
            if (!dragging) {
                ensurePlayheadVisible();
                draw();
            }
        }) || null;

        Promise.all(assetList.map(overlayWaveform)).then((results) => {
            if (!active) return;
            datasets = results;
            if (!results.some((d) => d?.peaks?.length)) {
                status.textContent = "Waveform unavailable.";
                return;
            }
            status.textContent = assetList.length > 1
                ? assetList.map((a, i) => `${assetDisplayName(a)}: ${colors?.[i] || "#7fc0ff"}`).join(" | ")
                : assetDisplayName(assetList[0]);
            requestAnimationFrame(() => draw());
        });

        updateTimeLabel();

        return {
            el: wrap,
            cleanup() {
                active = false;
                dragging = false;
                window.removeEventListener("mousemove", handlePointerMove);
                window.removeEventListener("mouseup", handlePointerUp);
                canvas.removeEventListener("mousedown", handlePointerDown);
                wrap.removeEventListener("contextmenu", handleContextMenu);
                if (handleWheel) canvas.removeEventListener("wheel", handleWheel);
                unsubscribeTransport?.();
                for (const media of mediaList) {
                    media.removeEventListener?.("timeupdate", handleTimeUpdate);
                    media.removeEventListener?.("loadedmetadata", draw);
                    media.removeEventListener?.("durationchange", draw);
                    media.removeEventListener?.("seeked", draw);
                    media.removeEventListener?.("ended", draw);
                }
            },
        };
    }

    function cycleOverlayAsset(direction) {
        const assets = overlayAssets();
        if (!assets.length) return;
        const currentIndex = assets.findIndex((asset) => asset.asset_id === state.overlayState.assetId);
        const safeIndex = currentIndex >= 0 ? currentIndex : 0;
        const nextIndex = (safeIndex + direction + assets.length) % assets.length;
        showOverlayItem(assets[nextIndex].asset_id);
    }

    // How arrows and At end's Next change the single view's item. (Favorites
    // elimination and the Trash successor set assetId themselves; a new
    // signature drops any autoplay intent all the same.)
    function showOverlayItem(assetId) {
        state.overlayState.assetId = assetId;
        // Compare starts from the item shown.
        state.overlayState.compareLeftAssetId = assetId;
        state.overlayState.compareMode = false;
        state.overlayState.showWaveform = false;
        resetOverlayTransform();
        renderInspectOverlay();
    }

    // The compare candidates for one side, filtered + sorted exactly as that side's chooser shows them.
    // Single source of truth so up/down cycling walks the same list the user sees (and composes with
    // each side's own search query, including the strength/toggle-aware power_loras filter).
    function compareFilteredCandidates(side) {
        // Panes keep their own order and have nothing to search.
        if (!overlayPolicy().chooserSort) return sameTypeOverlayAssets(currentOverlayAsset());
        const parsed = parseAssetSearchQuery(state.overlayState[compareQueryRef(side)] || "");
        return sortAssetsByMode(
            sameTypeOverlayAssets(currentOverlayAsset()).filter((entry) => assetMatchesParsedQuery(entry, parsed)),
            state.overlayState.comparePickerSortMode || DEFAULT_SORT_MODE,
        );
    }

    // Up/Down in compare mode: cycle the active side's asset within that side's filtered list, keeping
    // compare on and the other side pinned. Which side cycles is the sticky compareCycleSide preference.
    function cycleCompareSlot(direction) {
        if (!compareModeActive()) return;
        const side = state.overlayState.compareCycleSide === "A" ? "A" : "B";
        const slotKey = side === "B" ? "compareRightAssetId" : "compareLeftAssetId";
        prepareMetadataSearch(parseAssetSearchQuery(state.overlayState[compareQueryRef(side)] || ""));
        // Few panes: stepping onto the other side's would only be turned back.
        const otherId = side === "B" ? state.overlayState.compareLeftAssetId : state.overlayState.compareRightAssetId;
        const list = compareFilteredCandidates(side).filter((entry) => !entry.external || entry.asset_id !== otherId);
        if (!list.length) return;
        const currentIndex = list.findIndex((entry) => entry.asset_id === state.overlayState[slotKey]);
        const nextIndex = currentIndex < 0
            ? (direction > 0 ? 0 : list.length - 1)
            : (currentIndex + direction + list.length) % list.length;
        // Nothing else to step to: the stage stays as it is.
        if (list[nextIndex].external && nextIndex === currentIndex) return;
        state.overlayState[slotKey] = list[nextIndex].asset_id;
        renderInspectOverlay();
    }

    function ensureCompareDefaults(asset) {
        const candidates = sameTypeOverlayAssets(asset);
        if (!candidates.length) return;
        state.overlayState.compareLeftAssetId = state.overlayState.compareLeftAssetId || asset.asset_id;
        if (!state.overlayState.compareRightAssetId || state.overlayState.compareRightAssetId === state.overlayState.compareLeftAssetId) {
            state.overlayState.compareRightAssetId = candidates.find((entry) => entry.asset_id !== state.overlayState.compareLeftAssetId)?.asset_id || state.overlayState.compareLeftAssetId;
        }
    }

    function openInspectOverlay(asset, { origin = "gallery" } = {}) {
        if (!asset || isTrashed(asset)) return;
        if (state.overlayState.open && state.overlayState.assetId !== asset.asset_id) {
            clearOverlayRuntime();
            state.overlayState.carriedMediaState = null;
            state.overlayState.mediaSignature = "";
        }
        // A gallery or Reference Inspect takes a View pane's place.
        clearExternalSession({ notifyClosed: false });
        startInspectOverlay(asset.asset_id, origin === "direct" ? "direct" : "gallery");
    }

    function startInspectOverlay(assetId, origin) {
        if (!state.overlayState.open) {
            state.overlayState.returnFocus = overlayHoldsFocus() ? null : document.activeElement;
            try { options.onInspectOpenChange?.(true); } catch (error) { console.warn("[Sonder] Inspect open hook failed:", error); }
        }
        state.overlayState.open = true;
        state.overlaySession += 1;
        state.overlayState.pendingAutoplay = null;
        state.overlayState.replacedAt = { A: 0, B: 0, single: 0 };
        state.overlayState.assetId = assetId;
        state.overlayState.origin = origin;
        state.overlayState.compareMode = false;
        state.overlayState.showMetadata = false;
        state.overlayState.compareLeftAssetId = assetId;
        state.overlayState.compareRightAssetId = "";
        state.overlayState.comparePickerQuery = "";
        state.overlayState.comparePickerQueryB = "";
        resetCompareSearchDrafts();
        state.overlayState.comparePickerSortMode = DEFAULT_SORT_MODE;
        state.overlayState.dividerRatio = 0.5;
        state.overlayState.audioFocus = "none";
        state.overlayState.audioTempFlip = false;
        state.overlayState.showWaveform = false;
        resetOverlayTransform();
        renderInspectOverlay();
    }

    /**
     * Open a View pane's media (`view_inspect_items.openInspectSession`, its anchor
     * ready). The overlay owns the session from here: it lets it go when it closes
     * or another Inspect replaces it, and then calls `onClosed` (close only).
     * Inspection only: nothing here reads or writes the project.
     */
    function inspectExternal(session, { onClosed = null } = {}) {
        const anchor = session?.items.find((item) => item.id === session.anchorId);
        if (state.destroyed || !anchor || session.released) return false;
        closeInspectOverlay();
        const overlay = state.overlayState;
        overlay.external = session;
        overlay.onExternalClosed = onClosed;
        overlay.externalOff = session.subscribe(handleExternalEvent);
        // Opened paused, at the pane's own moment.
        overlay.initialMediaState = { time: anchor.startTime, playing: false };
        startInspectOverlay(anchor.id, "external");
        const overlayEl = overlay.overlayEl;
        if (overlayEl) {
            // Focus leaves the pane's button, or Enter would press it again from behind.
            overlayEl.tabIndex = -1;
            overlayEl.setAttribute("role", "dialog");
            overlayEl.setAttribute("aria-label", `Inspect ${anchor.title}`);
            overlayEl.style.outline = "none";
            // A text already has it.
            if (!overlayEl.contains(document.activeElement)) overlayEl.focus?.({ preventScroll: true });
        }
        return true;
    }

    function closeExternalInspect() {
        if (isExternalOverlay()) closeInspectOverlay();
    }

    // A followed preview changed, an item joined, or a name or note did.
    function handleExternalEvent({ type, id }) {
        const overlay = state.overlayState;
        if (!overlay.open || !isExternalOverlay()) return;
        // A preview that is now another kind of media needs another stage, if it is on it.
        const drawn = [overlay.assetId, ...(compareStageDrawn() ? [overlay.compareLeftAssetId, overlay.compareRightAssetId] : [])];
        if (type === "kind" && drawn.includes(id)) {
            renderInspectOverlay();
            return;
        }
        if (type === "media") swapExternalMedia(id);
        try { overlay.externalRefresh?.(type === "joined" || type === "kind"); } catch (error) { console.warn("[Sonder] Inspect refresh failed:", error); }
    }

    function inspectAsset(assetId) {
        const asset = (data.assets || []).find((entry) => entry?.asset_id === assetId);
        if (!asset || !["image", "audio", "video"].includes(asset.asset_type) || !asset.path || isTrashed(asset) || assetIsMissing(asset)) return false;
        openInspectOverlay(asset, { origin: "direct" });
        return true;
    }

    // ---------- Text stage (Plan A Phase 4): a text asset, or a View pane's text ----------

    // A text asset's first part, cached per gallery by asset and size; the whole
    // file on demand, never kept. Read-only: nothing here writes the file.
    const galleryTexts = createOutputTextCache({
        fetchFile: (entry, { range, signal }) => fetchTextFile((url, init) => fetch(url, init), entry.file, { range, signal }),
    });
    const textAssetKey = (asset) => `asset:${currentProjectDir()}:${asset.asset_id}:${asset.size_bytes ?? ""}:${asset.path || ""}`;

    function loadTextAsset(asset, { full = false, signal = null } = {}) {
        const url = buildAssetViewUrl(currentProjectDir(), asset?.path);
        if (!url) return Promise.resolve({ error: "failed" });
        // Always by Range: the listed size can be stale, and a read past it must stay capped.
        // An empty file answers 416 to it, which reads as empty.
        return galleryTexts.load(textAssetKey(asset), { kind: "text", file: url }, null, { full, signal });
    }

    // The side inspector's opening lines of a text asset: its first TEXT_HEAD_BYTES,
    // read once per asset and size, a few kept. {text, more} or {error}.
    const TEXT_HEAD_BYTES = 4096;
    const TEXT_HEADS_KEPT = 32;
    const textHeads = new Map(); // key -> promise, oldest first
    function textAssetHead(asset) {
        const key = textAssetKey(asset);
        const hit = textHeads.get(key);
        if (hit) {
            textHeads.delete(key);
            textHeads.set(key, hit);
            return hit;
        }
        const url = buildAssetViewUrl(currentProjectDir(), asset?.path);
        // Always by Range, so a stale listed size never reads more (an empty file answers 416).
        const promise = !url ? Promise.resolve({ error: "failed" })
            : fetchTextFile((target, init) => fetch(target, init), url, { range: `bytes=0-${TEXT_HEAD_BYTES - 1}` })
                .then((answer) => {
                    if (answer.status === 416) return { text: "", more: false };
                    if (!answer.ok) return { error: "failed" };
                    let buffer = answer.buffer;
                    const total = Number.isFinite(answer.total) ? answer.total : buffer.byteLength;
                    if (buffer.byteLength > TEXT_HEAD_BYTES) buffer = buffer.slice(0, TEXT_HEAD_BYTES);
                    const more = buffer.byteLength < total;
                    return { text: decodeTextBytes(buffer, more), more };
                }, () => ({ error: "failed" }));
        textHeads.set(key, promise);
        // A failure is not kept: the next look reads again.
        void promise.then((result) => {
            if (result.error && textHeads.get(key) === promise) textHeads.delete(key);
        });
        while (textHeads.size > TEXT_HEADS_KEPT) textHeads.delete(textHeads.keys().next().value);
        return promise;
    }

    const notifyText = (message, detail = null) => notifyWarning(message, { source: "gallery", detail });
    // A text asset's words; a pane's text keeps the pane's, with the size it was cut from.
    const ASSET_TEXT_WORDS = Object.freeze({
        note: (result) => textCutNote(result?.bytes),
        whole: "Open the whole file",
        wholeTitle: "Open the whole file in a new browser tab",
        blocked: "The browser blocked the new tab. Allow pop-ups for this page, then try again.",
        unreadable: "The whole file could not be read.",
        label: "Text file",
        empty: "Empty file",
        longCopy: "Copying a file larger than 1 MB needs a secure page (localhost or https). Use Open the whole file instead.",
    });
    const PANE_TEXT_INSPECT_WORDS = Object.freeze({ note: (result) => textCutNote(result?.bytes) });

    function renderTextStage(asset, content) {
        const overlay = state.overlayState;
        const external = !!asset.external;
        const scrollKey = `${state.overlaySession}:${asset.asset_id}`;
        const carried = overlay.textScroll?.key === scrollKey ? overlay.textScroll : null;
        overlay.textScroll = null;
        const row = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;`);
        const wrapBtn = makeActionButton("subtle");
        wrapBtn.textContent = "Wrap";
        const copyBtn = makeActionButton("subtle");
        copyBtn.textContent = "Copy";
        copyBtn.title = external ? "Copy the whole text" : "Copy the whole file";
        const hint = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;`);
        hint.textContent = "Read-only | Ctrl/Cmd+A selects all | Ctrl/Cmd+C copies the selection";
        row.append(wrapBtn, copyBtn, hint);
        const stage = style(document.createElement("div"), `position:relative;flex:1 1 auto;min-height:0;border-radius:12px;background:#020507;border:1px solid #24323e;display:flex;flex-direction:column;overflow:hidden;`);
        content.append(row, stage);
        const failure = style(document.createElement("div"), `display:none;margin:auto;padding:10px 14px;color:${CHROME.textDim};font-size:12px;text-align:center;`);
        const text = mountOutputText({
            container: stage,
            load: external
                ? (options) => overlay.external?.textOf?.(asset.asset_id, options) ?? Promise.resolve({ error: "failed" })
                : (options) => loadTextAsset(asset, options),
            wrap: overlay.textWrap !== false,
            notify: notifyText,
            words: external ? PANE_TEXT_INSPECT_WORDS : ASSET_TEXT_WORDS,
            onCondition: (value) => {
                // A rebuild of the same item (S, Metadata) keeps where the reader was.
                if (!value && carried) {
                    const box = text.box();
                    box.scrollTop = carried.top;
                    box.scrollLeft = carried.left;
                }
                failure.style.display = value ? "block" : "none";
                failure.textContent = !value ? ""
                    : value === "text_unavailable"
                        ? (external ? "This text is no longer kept. Run again to see it." : "This file is no longer there.")
                        : (external ? "This text could not be read." : "This file could not be read.");
            },
        });
        stage.appendChild(failure);
        const syncWrap = () => {
            const on = overlay.textWrap !== false;
            setActionButtonVariant(wrapBtn, on ? "active" : "subtle");
            wrapBtn.setAttribute("aria-pressed", String(on));
            wrapBtn.title = on ? "Long lines wrap. Show each line whole and scroll sideways" : "Wrap long lines";
        };
        syncWrap();
        const toggleWrap = () => {
            overlay.textWrap = overlay.textWrap === false;
            text.setWrap(overlay.textWrap);
            syncWrap();
            persistInspectorSetting("textWrap", overlay.textWrap);
        };
        const copyAll = () => {
            if (!text.loaded()) {
                notifyText(external ? "The text has not loaded yet." : "The file has not loaded yet.");
                return;
            }
            text.copyAll();
        };
        const applyWrap = () => { text.setWrap(overlay.textWrap !== false); syncWrap(); };
        // The text keeps the keys through a press on either.
        keepFocusOnPointer(wrapBtn);
        keepFocusOnPointer(copyBtn);
        wrapBtn.addEventListener("click", toggleWrap);
        copyBtn.addEventListener("click", copyAll);
        overlay.applyTextWrap = applyWrap;
        overlay.textBox = text.box();
        // It has the keys all along, so a frame around it would say nothing.
        overlay.textBox.style.outline = "none";
        overlay.cleanupFns.push(() => {
            wrapBtn.removeEventListener("click", toggleWrap);
            copyBtn.removeEventListener("click", copyAll);
            if (overlay.applyTextWrap === applyWrap) overlay.applyTextWrap = null;
            if (overlay.textBox === text.box()) overlay.textBox = null;
            if (text.loaded()) overlay.textScroll = { key: scrollKey, top: text.box().scrollTop || 0, left: text.box().scrollLeft || 0 };
            text.destroy();
        });
    }

    function renderSingleOverlay(asset, host, carriedImage = null) {
        const projectDir = currentProjectDir();
        const content = style(document.createElement("div"), `display:flex;flex-direction:column;gap:12px;flex:1 1 auto;min-height:0;`);
        host.appendChild(content);

        if (assetIsMissing(asset)) {
            // Shown without media: a later rebuild (the file back) must not start it.
            dropAutoplayIntent(`s:${asset.asset_id}`);
            const missing = style(document.createElement("div"), `margin:auto;color:${THEME.statusFailed};font-size:13px;`);
            missing.textContent = "Missing asset preview unavailable.";
            content.appendChild(missing);
            return;
        }

        // Text: a text asset (by extension) or a View pane's text output.
        if (isTextArtifact(asset) || (asset.external && asset.asset_type === "text")) {
            dropAutoplayIntent(`s:${asset.asset_id}`);
            renderTextStage(asset, content);
            return;
        }

        if (asset.asset_type === "artifact") {
            dropAutoplayIntent(`s:${asset.asset_id}`);
            const none = style(document.createElement("div"), `margin:auto;color:${CHROME.textDim};font-size:13px;`);
            none.textContent = "No preview for this kind of file";
            content.appendChild(none);
            return;
        }

        if (asset.asset_type === "image") {
            const stage = style(document.createElement("div"), `position:relative;flex:1 1 auto;min-height:0;border-radius:12px;background:#020507;border:1px solid #24323e;display:flex;align-items:center;justify-content:center;overflow:hidden;`);
            // The image on screen before this rebuild holds the stage until the new one has
            // faded in. The stage is rebuilt on every step, and a placeholder for an asset
            // whose row thumbnail never loaded arrives no sooner than the image itself.
            const underlay = carriedImage?.complete && carriedImage.naturalWidth > 0 ? carriedImage : null;
            if (underlay) {
                underlay.decoding = "sync";
                Object.assign(underlay.style, { position: "absolute", inset: "0", margin: "auto", transition: "none", opacity: "1" });
                stage.appendChild(underlay);
            } else {
                applyThumbnailPlaceholder(stage, asset);
            }
            state.overlayState.stageImage = underlay;
            // A latent preview can be a few pixels wide: it fills the stage, as it fills its pane.
            const imgSize = asset.external ? "width:100%;height:100%;object-fit:contain;" : "max-width:100%;max-height:100%;";
            const img = style(document.createElement("img"), `position:relative;${imgSize}display:block;user-select:none;pointer-events:none;`);
            img.draggable = false;
            img.alt = assetDisplayName(asset);
            const imageRevealCleanup = configureDecodedImage(img, asset, {
                highPriority: true,
                placeholderSurface: stage,
                onShown: () => {
                    underlay?.remove();
                    state.overlayState.stageImage = img;
                },
                // Never leave the previous asset standing in for one that failed to load.
                onFailed: () => {
                    underlay?.remove();
                    state.overlayState.stageImage = null;
                },
            });
            stage.appendChild(img);
            state.overlayState.cleanupFns.push(imageRevealCleanup, attachZoomPan(stage, img));
            content.appendChild(stage);
            return;
        }

        if (asset.asset_type === "video") {
            const stage = style(document.createElement("div"), `position:relative;flex:1 1 auto;min-height:0;border-radius:12px;background:#020507;border:1px solid #24323e;display:flex;align-items:center;justify-content:center;overflow:hidden;`);
            // Codec the browser cannot decode: show the server-generated still
            // (ffmpeg decodes what Chromium will not) and say so, rather than the
            // black rectangle this used to be. Transport is deliberately omitted -
            // the audio track decodes and currentTime advances, so a live scrub bar
            // over a frozen frame reads as a stall rather than an explanation.
            if (videoBlocked(asset)) {
                applyThumbnailPlaceholder(stage, asset);
                const note = style(document.createElement("div"), `margin:auto;padding:10px 14px;border-radius:8px;background:rgba(2,5,7,.78);color:${CHROME.textDim};font-size:12px;text-align:center;max-width:80%;display:flex;flex-direction:column;gap:8px;align-items:center;`);
                const noteText = document.createElement("div");
                noteText.textContent = blockedNoticeText(asset);
                note.appendChild(noteText);
                const buildNow = proxyBuildNowButton(asset);
                if (buildNow) note.appendChild(buildNow);
                stage.appendChild(note);
                content.appendChild(stage);
                // Skipped by Next, but reachable by a rebuild after Next chose it
                // (the proxy store changed): the proxy's arrival must not start it.
                dropAutoplayIntent(`s:${asset.asset_id}`);
                return;
            }
            const video = style(document.createElement("video"), `width:100%;height:100%;object-fit:contain;display:block;background:#000;user-select:none;`);
            video.draggable = false;
            // metadata, not auto: direct-streamed overlay video must not full-preroll
            // (the poster covers the stage until play); blob mode is unaffected.
            video.preload = "metadata";
            video.playsInline = true;
            if (asset.has_thumbnail) video.poster = buildThumbnailUrl(projectDir, asset.asset_id);
            const blobHandle = loadGalleryMediaAsBlob(asset, video);
            const togglePlayback = () => {
                if (video.paused) {
                    void video.play();
                } else {
                    video.pause();
                }
            };
            state.overlayState.togglePlayback = togglePlayback;
            state.overlayState.pausePlayback = () => video.pause();
            state.overlayState.seekPlayback = (time) => {
                const dur = Number(video.duration) || 0;
                video.currentTime = dur > 0 ? clamp(time, 0, dur - 0.001) : Math.max(0, time);
            };
            const playbackRow = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;`);
            const playPauseBtn = makeActionButton("subtle");
            const playbackHint = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;`);
            playbackHint.textContent = "Space = Play / Pause | Right-drag = scrub";
            const syncPlayPauseLabel = () => {
                playPauseBtn.textContent = video.paused ? "Play" : "Pause";
            };
            syncPlayPauseLabel();
            playPauseBtn.addEventListener("click", togglePlayback);
            video.addEventListener("play", syncPlayPauseLabel);
            video.addEventListener("pause", syncPlayPauseLabel);
            video.addEventListener("ended", syncPlayPauseLabel);
            const endOfMedia = attachEndOfMedia(video, asset);
            playbackRow.append(playPauseBtn, ...(endOfMedia.el ? [endOfMedia.el] : []), playbackHint);
            const scrub = mountMediaScrubBar(video, { fps: assetFps(asset) });
            stage.appendChild(video);
            content.append(stage, playbackRow, scrub.el);
            state.overlayState.captureMediaState = () => ({ time: Number(video.currentTime) || 0, playing: !video.paused });
            // Single-overlay frame stepping (Left/Right): pause and seek by the frame delta.
            state.overlayState.stepVideoSingle = (deltaSeconds) => {
                video.pause();
                const dur = Number(video.duration);
                const next = (Number(video.currentTime) || 0) + deltaSeconds;
                video.currentTime = (Number.isFinite(dur) && dur > 0) ? clamp(next, 0, dur - 0.001) : Math.max(0, next);
            };
            // Right-drag scrub from the current playhead, matching compare mode. A minimal
            // transport adapter lets the shared attachRightClickVideoScrub drive the single
            // <video> (it mutes during the drag and shows the frame readout). attachZoomPan
            // ignores right-button, so the two coexist on the same stage (as in compare).
            const scrubTransport = {
                duration: () => Number(video.duration) || 0,
                getPlayhead: () => Number(video.currentTime) || 0,
                seek: (nextTime) => {
                    const dur = Number(video.duration) || 0;
                    video.currentTime = dur > 0 ? clamp(nextTime, 0, dur - 0.001) : Math.max(0, nextTime);
                },
            };
            // Imports carry no recorded codec, so the static hint cannot see them.
            // This catches the same silent failure at runtime and degrades to the
            // same presentation rather than leaving a black stage.
            const downgradeToStill = ({ decode = false } = {}) => {
                // It stops here with its notice; a later rebuild must not start it.
                dropAutoplayIntent(`s:${asset.asset_id}`);
                video.pause();
                video.style.display = "none";
                applyThumbnailPlaceholder(stage, asset);
                playbackRow.style.display = "none";
                scrub.el.style.display = "none";
                const note = style(document.createElement("div"), `margin:auto;padding:10px 14px;border-radius:8px;background:rgba(2,5,7,.78);color:${CHROME.textDim};font-size:12px;text-align:center;max-width:80%;`);
                if (asset.external) video._sonderExternalFailed = true;
                note.textContent = !decode
                    ? "This video could not be loaded. Close and reopen it to try again."
                    : asset.external ? EXTERNAL_UNPLAYABLE : blockedNoticeText(asset);
                stage.appendChild(note);
            };
            state.overlayState.cleanupFns.push(
                watchVideoDecodeFailure(video, downgradeToStill),
                attachZoomPan(stage, video),
                attachRightClickVideoScrub(stage, scrubTransport, [video], { fps: assetFps(asset) }),
                scrub.cleanup,
                blobHandle.cleanup,
                endOfMedia.cleanup,
                restoreOverlayMediaPlayback(video, state.overlayState.carriedMediaState),
                () => {
                    playPauseBtn.removeEventListener("click", togglePlayback);
                    video.removeEventListener("play", syncPlayPauseLabel);
                    video.removeEventListener("pause", syncPlayPauseLabel);
                    video.removeEventListener("ended", syncPlayPauseLabel);
                },
            );
            if (asset.has_audio) {
                const toggleBtn = makeActionButton();
                toggleBtn.textContent = state.overlayState.showWaveform ? "Hide Waveform" : "Show Waveform";
                toggleBtn.style.background = "#1d2630";
                toggleBtn.style.borderColor = "#364655";
                toggleBtn.addEventListener("click", () => {
                    state.overlayState.showWaveform = !state.overlayState.showWaveform;
                    renderInspectOverlay();
                });
                content.appendChild(toggleBtn);
                if (state.overlayState.showWaveform) {
                    const waveform = renderWaveformPanel(asset, ["#7fc0ff"]);
                    state.overlayState.cleanupFns.push(waveform.cleanup);
                    content.appendChild(waveform.el);
                }
            }
            return;
        }

        if (asset.asset_type === "audio") {
            const card = style(document.createElement("div"), `display:flex;flex-direction:column;gap:12px;max-width:900px;width:100%;margin:auto;padding:18px;border-radius:12px;background:#04090d;border:1px solid #24323e;`);
            const audio = document.createElement("audio");
            audio.preload = "auto";
            const blobHandle = loadGalleryMediaAsBlob(asset, audio);
            const toggleAudio = () => {
                if (audio.paused) void audio.play();
                else audio.pause();
            };
            state.overlayState.togglePlayback = toggleAudio;
            const playBtn = makeActionButton();
            playBtn.textContent = "Play / Pause";
            playBtn.addEventListener("click", toggleAudio);
            const waveform = renderInteractiveWaveform(asset, audio, ["#7fc0ff"], { compact: true });
            const endOfMedia = attachEndOfMedia(audio, asset);
            const row = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;`);
            row.append(playBtn, ...(endOfMedia.el ? [endOfMedia.el] : []));
            card.append(row, waveform.el);
            state.overlayState.captureMediaState = () => ({ time: Number(audio.currentTime) || 0, playing: !audio.paused });
            state.overlayState.cleanupFns.push(
                waveform.cleanup,
                blobHandle.cleanup,
                endOfMedia.cleanup,
                restoreOverlayMediaPlayback(audio, state.overlayState.carriedMediaState),
                () => {
                    playBtn.removeEventListener("click", toggleAudio);
                    audio.pause();
                },
            );
            content.appendChild(card);
        }
    }

    function renderCompareChooser(slotLabel, selectedId, onAssign, requestRefresh = () => {}, side = "A") {
        const queryRef = side === "B" ? "comparePickerQueryB" : "comparePickerQuery";
        const scrollKey = side === "B" ? "compareChooserScrollB" : "compareChooserScrollA";
        const sideAccent = side === "B" ? "#e8b86d" : "#7fc0ff";
        const wrap = style(document.createElement("div"), `position:relative;display:flex;flex-direction:column;gap:8px;min-width:0;height:100%;padding:10px;border-radius:12px;background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);overflow:hidden;`);
        const title = style(document.createElement("div"), `color:#d7e5f1;font-size:11px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase;`);
        title.textContent = slotLabel;
        const hint = style(document.createElement("div"), `color:#8ea0af;font-size:10px;line-height:1.45;`);
        const policy = overlayPolicy();
        hint.textContent = policy.chooserHint(side);
        const controls = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;`);
        const search = style(document.createElement("input"), `width:100%;box-sizing:border-box;${inputChromeCss()}`);
        search.type = "search";
        search.placeholder = `Search ${side} · any: lora cinematic`;
        search.title = SEARCH_HELP;
        search.value = compareSearchBoxText(side);
        const sort = style(document.createElement("select"), `width:100%;box-sizing:border-box;${inputChromeCss()}`);
        for (const option of COMPARE_SORT_OPTIONS) {
            const optionEl = document.createElement("option");
            optionEl.value = option.value;
            optionEl.textContent = option.label;
            sort.appendChild(optionEl);
        }
        sort.value = COMPARE_SORT_OPTIONS.some((entry) => entry.value === state.overlayState.comparePickerSortMode)
            ? state.overlayState.comparePickerSortMode
            : DEFAULT_SORT_MODE;
        if (policy.chooserSearch) controls.append(search);
        if (policy.chooserSort) controls.append(sort);
        const list = chromeScroller(style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;overflow:auto;min-height:0;padding-right:2px;${chromeScrollbarCss()}`));
        // Persist scroll across the full overlay rebuild that assignSlot triggers (each rebuild makes
        // a fresh list element). renderRows restores from here; this keeps it fresh as the user scrolls.
        list.addEventListener("scroll", () => {
            state.overlayState[scrollKey] = list.scrollTop;
        }, { passive: true });

        const sortedAssets = () => compareFilteredCandidates(side);

        // Each pinned asset gets an L (left/A) or R (right/B) badge so users can tell at a glance
        // which slot it occupies. The natural-position copy keeps the same badge.
        const sideForAssetId = (assetId) => {
            if (assetId && assetId === state.overlayState.compareLeftAssetId) return "L";
            if (assetId && assetId === state.overlayState.compareRightAssetId) return "R";
            return null;
        };

        const buildSelectionGroup = () => {
            const ids = [];
            const leftId = state.overlayState.compareLeftAssetId;
            const rightId = state.overlayState.compareRightAssetId;
            if (leftId) ids.push({ id: leftId, side: "L" });
            if (rightId && rightId !== leftId) ids.push({ id: rightId, side: "R" });
            const items = [];
            for (const { id, side } of ids) {
                // Live, not the candidates captured at mount: a refresh after a
                // favorite change must show the new star.
                const asset = overlayItem(id);
                if (asset) items.push({ asset, role: "top", forcedSide: side });
            }
            return items;
        };

        const buildOrderedNatural = () => {
            const filtered = sortedAssets();
            return filtered.map((entry) => {
                const side = sideForAssetId(entry.asset_id);
                return { asset: entry, role: side ? "natural-pinned" : "natural", forcedSide: side };
            });
        };

        const sideBadgeStyle = (side) => {
            const accent = side === "R" ? "#e8b86d" : "#7fc0ff";
            const tint = side === "R" ? "rgba(232,184,109,0.18)" : "rgba(127,192,255,0.18)";
            const border = side === "R" ? "rgba(232,184,109,0.45)" : "rgba(127,192,255,0.45)";
            return `background:${tint};border:1px solid ${border};color:${accent};`;
        };

        const renderRow = ({ asset, role, forcedSide }) => {
            const isSelected = selectedId === asset.asset_id;
            const isPinned = role === "top" || role === "natural-pinned";
            const row = style(document.createElement("div"), `display:grid;grid-template-columns:52px minmax(0,1fr);gap:8px;align-items:center;padding:6px;border-radius:8px;border:1px solid ${isSelected ? sideAccent : "#35414c"};background:${isSelected ? "rgba(78,121,160,0.18)" : "rgba(255,255,255,0.02)"};cursor:pointer;`);
            const thumb = style(document.createElement("div"), `height:40px;border-radius:6px;background:#111;border:1px solid #293542;display:flex;align-items:center;justify-content:center;overflow:hidden;color:#7f93a5;font-size:10px;`);
            if (asset.has_thumbnail) {
                const img = style(document.createElement("img"), `width:100%;height:100%;object-fit:contain;display:block;`);
                img.loading = "lazy";
                img.decoding = "async";
                img.src = buildThumbnailUrl(currentProjectDir(), asset.asset_id);
                thumb.appendChild(img);
            } else {
                thumb.textContent = assetFallbackGlyph(asset.asset_type);
            }
            const text = style(document.createElement("div"), `min-width:0;display:flex;flex-direction:column;gap:2px;`);
            const name = style(document.createElement("div"), `color:#edf3f8;font-size:11px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:flex;align-items:center;gap:4px;`);
            if (isPinned && forcedSide) {
                const sideBadge = style(document.createElement("span"), `font-size:9px;font-weight:800;letter-spacing:0.05em;padding:1px 5px;border-radius:4px;flex:0 0 auto;${sideBadgeStyle(forcedSide)}`);
                sideBadge.textContent = forcedSide;
                name.appendChild(sideBadge);
            }
            const nameLabel = style(document.createElement("span"), `overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;`);
            nameLabel.textContent = assetDisplayName(asset);
            name.appendChild(nameLabel);
            if (asset.favorite) {
                // A mark, not a control: the row's clicks stay A and B.
                const favoriteMark = style(document.createElement("span"), `color:${FAVORITE_STAR_COLOR};font-size:11px;line-height:1;flex:0 0 auto;`);
                favoriteMark.textContent = "★";
                favoriteMark.title = "Favorite";
                favoriteMark.setAttribute("aria-label", "Favorite");
                name.appendChild(favoriteMark);
            }
            const meta = style(document.createElement("div"), `color:#8ea0af;font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
            if (asset.external) {
                const writeMeta = (entry) => {
                    // The pane first: a long name cuts it off the line above.
                    const text = [entry.place, entry.status, entry.note].filter(Boolean).join(" · ");
                    if (meta.textContent !== text) meta.textContent = text;
                    row.title = [assetDisplayName(entry), entry.status, entry.note].filter(Boolean).join(" · ");
                };
                writeMeta(asset);
                state.overlayState.externalTextRefreshers.push({ el: row, write: () => {
                    writeMeta(overlayItem(asset.asset_id) || asset);
                    return true;
                } });
            } else {
                meta.textContent = `${assetKindLabel(asset.asset_type)} | ${formatDuration(asset)}`;
            }
            text.append(name, meta);
            row.append(thumb, text);
            row.addEventListener("click", () => onAssign("left", asset.asset_id));
            row.addEventListener("contextmenu", (event) => {
                event.preventDefault();
                onAssign("right", asset.asset_id);
            });
            return row;
        };

        const renderSelectionGroup = (group) => {
            if (!group.length) return null;
            const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:8px;background:rgba(143,192,240,0.06);border:1px solid rgba(143,192,240,0.28);`);
            const header = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;color:#cfdef0;font-size:9px;font-weight:800;letter-spacing:0.08em;text-transform:uppercase;`);
            header.textContent = "Current Selection";
            const subtle = style(document.createElement("span"), `color:${CHROME.textDim};font-size:9px;font-weight:600;letter-spacing:0;text-transform:none;`);
            subtle.textContent = "(also pinned below)";
            header.appendChild(subtle);
            wrap.appendChild(header);
            for (const item of group) wrap.appendChild(renderRow(item));
            return wrap;
        };

        const updateNote = makeSearchUpdateNote();
        // The rows drawn while an update loads, else "" (as `state.searchUpdateRowsKey`).
        let updateRowsKey = "";
        const renderRows = ({ searchSettled = false } = {}) => {
            if (searchSettled && updateRowsKey && searchProjection.status === "ready"
                && searchRowsKey(sortedAssets()) === updateRowsKey) {
                updateRowsKey = "";
                updateNote.style.display = "none";
                return;
            }
            // Capture the live scroll before clearing (innerHTML="" clamps it to 0). On a full overlay
            // rebuild the list isn't mounted yet, so fall back to the stored position. Restore after layout.
            const desiredScroll = list.isConnected ? list.scrollTop : (state.overlayState[scrollKey] || 0);
            list.innerHTML = "";
            // Pending typing stays in the box through any refresh of either side.
            search.value = compareSearchBoxText(side);
            sort.value = COMPARE_SORT_OPTIONS.some((entry) => entry.value === state.overlayState.comparePickerSortMode)
                ? state.overlayState.comparePickerSortMode
                : DEFAULT_SORT_MODE;
            const selectionGroupEl = renderSelectionGroup(buildSelectionGroup());
            if (selectionGroupEl) list.appendChild(selectionGroupEl);
            const chooserQuery = parseAssetSearchQuery(state.overlayState[queryRef] || "");
            const searchStatus = prepareMetadataSearch(chooserQuery);
            const naturalRows = buildOrderedNatural();
            for (const item of naturalRows) list.appendChild(renderRow(item));
            const plainStatus = plainSearchStatusLine(chooserQuery, searchStatus);
            if (plainStatus) list.insertBefore(plainStatus, list.firstChild);
            const strictPending = queryIsStrict(chooserQuery) && searchStatus !== "ready";
            const updating = strictPending && naturalRows.length > 0 && searchStatus !== "error";
            updateRowsKey = updating ? searchRowsKey(naturalRows.map((item) => item.asset)) : "";
            updateNote.style.display = updating ? "" : "none";
            if (strictPending && !updating) {
                // Above the rows a failed update keeps; alone when nothing matches yet.
                list.insertBefore(renderMetadataSearchStatus(searchStatus), naturalRows.length ? list.firstChild : null);
            } else if (!naturalRows.length && !plainStatus) {
                const empty = style(document.createElement("div"), `color:${CHROME.textDim};font-size:11px;padding:8px;`);
                empty.textContent = "No matching assets.";
                list.appendChild(empty);
            }
            requestAnimationFrame(() => { list.scrollTop = desiredScroll; });
        };

        const scheduleSide = () => {
            const typed = search.value || "";
            state.overlayState[compareDraftRef(side)] = typed;
            if (typed) compareSearchSettles[side === "B" ? "B" : "A"].schedule();
            else applyCompareDraft(side);
        };
        // While an IME composes, the draft follows but nothing applies.
        search.addEventListener("input", (event) => {
            if (event?.isComposing) state.overlayState[compareDraftRef(side)] = search.value || "";
            else scheduleSide();
        });
        search.addEventListener("compositionend", scheduleSide);
        search.addEventListener("keydown", (event) => {
            if (isSearchApplyKey(event)) applyCompareDraft(side);
        });
        sort.addEventListener("change", () => {
            state.overlayState.comparePickerSortMode = sort.value || DEFAULT_SORT_MODE;
            requestRefresh();
        });
        renderRows();
        wrap.append(title, hint, ...(controls.childElementCount ? [controls] : []), list, updateNote);
        return { el: wrap, refresh: renderRows };
    }

    /**
     * One side's label on the compare stage: its letter and a star for the
     * asset that side shows. The star is faint until its stage is hovered and
     * full on its own hover; a favorite always shows full. It never takes
     * focus and keeps its gestures from the stage under it, so a click cannot
     * pan, zoom, scrub or open a menu. `refresh` repaints it in place.
     */
    function makeCompareSideChip(side, hoverHost, placement = "left:10px;top:10px;") {
        const chip = style(document.createElement("div"), `position:absolute;${placement}z-index:4;display:flex;align-items:center;gap:5px;padding:3px 6px;border-radius:5px;background:rgba(0,0,0,0.58);color:${CHROME.text};font-size:10px;pointer-events:none;`);
        const letter = document.createElement("span");
        letter.textContent = side;
        if (!overlayPolicy().favorites) {
            chip.append(letter);
            return { el: chip, refresh() {} };
        }
        const star = style(document.createElement("button"), `appearance:none;border:none;background:none;margin:0;padding:0 1px;font-size:12px;line-height:1;cursor:pointer;pointer-events:auto;transition:opacity 120ms;`);
        star.type = "button";
        star.tabIndex = -1;
        if (!options.onUpdateAsset) setButtonDisabled(star, true);
        let hostHovered = false;
        let starHovered = false;
        const refresh = () => {
            const favorite = !!compareSideAsset(side)?.favorite;
            star.textContent = favorite ? "★" : "☆";
            star.style.color = favorite ? FAVORITE_STAR_COLOR : CHROME.text;
            const cycleSide = state.overlayState.compareCycleSide === "A" ? "A" : "B";
            if (star.disabled) {
                star.title = "Favorites cannot be changed in this gallery";
            } else {
                star.style.opacity = favorite || starHovered ? "1" : (hostHovered ? "0.7" : "0.35");
                star.title = `${favorite ? `Remove ${side} from` : `Add ${side} to`} Favorites${side === cycleSide ? " (S)" : ""}`;
            }
            star.setAttribute("aria-label", star.title);
            star.setAttribute("aria-pressed", favorite ? "true" : "false");
        };
        star.addEventListener("mousedown", (event) => {
            event.preventDefault();
            event.stopPropagation();
        });
        star.addEventListener("wheel", (event) => event.stopPropagation());
        star.addEventListener("dblclick", (event) => event.stopPropagation());
        star.addEventListener("contextmenu", (event) => {
            event.preventDefault();
            event.stopPropagation();
        });
        star.addEventListener("click", (event) => {
            event.preventDefault();
            event.stopPropagation();
            if (!star.disabled) handleCompareStarClick(side, event);
        });
        star.addEventListener("mouseenter", () => { starHovered = true; refresh(); });
        star.addEventListener("mouseleave", () => { starHovered = false; refresh(); });
        hoverHost.addEventListener("mouseenter", () => { hostHovered = true; refresh(); });
        hoverHost.addEventListener("mouseleave", () => { hostHovered = false; refresh(); });
        chip.append(letter, star);
        refresh();
        // A stage rebuilt under a resting pointer gets no mouseenter until it
        // moves, so read the hover once the chip is mounted.
        requestAnimationFrame(() => {
            if (!chip.isConnected) return;
            hostHovered = !!hoverHost.matches?.(":hover");
            starHovered = !!star.matches?.(":hover");
            refresh();
        });
        return { el: chip, refresh };
    }

    // Text standing in for a compare side whose video can't be shown.
    function compareSideNote(text) {
        const note = style(document.createElement("div"), `position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);padding:8px 12px;border-radius:8px;background:rgba(2,5,7,.78);color:${CHROME.textDim};font-size:11px;text-align:center;max-width:70%;pointer-events:none;`);
        note.textContent = text;
        return note;
    }

    function renderCompareOverlay(asset, host, carriedMedia = null) {
        const candidates = sameTypeOverlayAssets(asset);
        // renderInspectOverlay resolved both slots and wrote them back.
        const compareA = candidates.find((entry) => entry.asset_id === state.overlayState.compareLeftAssetId) || asset;
        const compareB = candidates.find((entry) => entry.asset_id === state.overlayState.compareRightAssetId) || compareA;
        const sideChips = [];
        state.overlayCompareFavoriteRefresh = () => {
            for (const chip of sideChips) chip.refresh();
        };

        // Lock chooser column widths so they DO NOT shrink when the metadata panels mount.
        // Toggling Metadata on absorbs its cost from the central media area, not from the
        // pickers; the picker layout matches the metadata-off visual at the same viewport.
        const layout = style(document.createElement("div"), `display:grid;grid-template-columns:260px minmax(0,1fr) 260px;gap:12px;flex:1 1 auto;min-height:0;width:100%;min-width:0;`);
        const assignSlot = (slot, assetId) => {
            if (slot === "left") {
                state.overlayState.compareLeftAssetId = assetId;
            } else {
                state.overlayState.compareRightAssetId = assetId;
            }
            renderInspectOverlay();
        };
        let refreshCompareChoosers = () => {};
        const chooserA = renderCompareChooser(overlayPolicy().chooserTitle("A"), compareA.asset_id, assignSlot, () => refreshCompareChoosers(), "A");
        const chooserB = renderCompareChooser(overlayPolicy().chooserTitle("B"), compareB.asset_id, assignSlot, () => refreshCompareChoosers(), "B");
        refreshCompareChoosers = (reason) => {
            chooserA.refresh(reason);
            chooserB.refresh(reason);
            state.overlayCompareListSignature = compareListSignature();
        };
        state.overlayCompareListSignature = compareListSignature();
        // Expose the chooser refresh so setCompareQuery (driven by metadata-cell L/R clicks)
        // can keep both picker lists in sync without redrawing the whole overlay.
        state.overlayCompareChoosersRefresh = refreshCompareChoosers;

        layout.appendChild(chooserA.el);

        const center = style(document.createElement("div"), `display:flex;flex-direction:column;gap:12px;min-width:0;min-height:0;`);
        const legendRow = style(document.createElement("div"), `display:flex;align-items:center;gap:10px;flex:0 0 auto;flex-wrap:wrap;`);
        const hint = style(document.createElement("div"), `color:#8ea0af;font-size:11px;`);
        hint.textContent = "Left click = A | Right click = B";
        // The toggle doubles as the up/down legend: it shows which side ↑/↓ cycles and switches it on click.
        const cycleToggle = makeActionButton("subtle");
        cycleToggle.textContent = `↑ / ↓ cycle: ${state.overlayState.compareCycleSide === "A" ? "A" : "B"}`;
        cycleToggle.title = overlayPolicy().cycleTitle;
        cycleToggle.addEventListener("click", () => {
            const next = state.overlayState.compareCycleSide === "A" ? "B" : "A";
            state.overlayState.compareCycleSide = next;
            persistInspectorSetting("compareCycleSide", next);
            renderInspectOverlay();
        });
        legendRow.append(hint, cycleToggle);
        center.appendChild(legendRow);

        const makeSegmentButton = (label, active, onClick, title = "") => {
            const btn = makeActionButton(active ? "active" : "subtle");
            btn.textContent = label;
            if (title) btn.title = title;
            btn.addEventListener("click", onClick);
            return btn;
        };
        const setInspectorSettingAndRender = (key, value) => {
            state.overlayState[key] = value;
            persistInspectorSetting(key, value);
            renderInspectOverlay();
        };

        if (asset.asset_type === "audio") {
            const controls = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;`);
            const audioA = new Audio();
            const audioB = new Audio();
            const blobHandleA = loadGalleryMediaAsBlob(compareA, audioA);
            const blobHandleB = loadGalleryMediaAsBlob(compareB, audioB);
            audioA.preload = "auto";
            audioB.preload = "auto";
            const transport = createLinkedMediaTransport([audioA, audioB], {
                fallbackDurations: [assetDurationSeconds(compareA), assetDurationSeconds(compareB)],
            });
            state.overlayState.togglePlayback = () => transport.toggle();
            state.overlayState.captureMediaState = () => ({ time: transport.getPlayhead(), playing: transport.isPlaying() });
            const playBtn = makeActionButton("subtle");
            playBtn.textContent = "Play";
            playBtn.addEventListener("click", () => transport.toggle());
            controls.appendChild(playBtn);
            const monitorButtons = [];
            const effectiveMonitor = () => {
                const monitor = state.overlayState.audioCompareMonitor || DEFAULT_INSPECTOR_SETTINGS.audioCompareMonitor;
                if (state.overlayState.audioTempFlip && monitor === "a") return "b";
                if (state.overlayState.audioTempFlip && monitor === "b") return "a";
                return monitor;
            };
            const applyAudioMonitor = () => {
                const monitor = effectiveMonitor();
                const both = monitor === "both";
                audioA.muted = !(monitor === "a" || both);
                audioB.muted = !(monitor === "b" || both);
                audioA.volume = both ? AUDIO_DUCK_VOLUME : 1;
                audioB.volume = both ? AUDIO_DUCK_VOLUME : 1;
                for (const [btn, value] of monitorButtons) {
                    setActionButtonVariant(btn, state.overlayState.audioCompareMonitor === value ? "active" : "subtle");
                }
            };
            state.overlayState.applyAudioMonitor = applyAudioMonitor;
            for (const [labelText, value] of [["A", "a"], ["B", "b"], ["Both", "both"], ["Mute", "mute"]]) {
                const btn = makeActionButton(state.overlayState.audioCompareMonitor === value ? "active" : "subtle");
                btn.textContent = labelText;
                btn.title = `Monitor ${labelText}`;
                btn.addEventListener("click", () => {
                    state.overlayState.audioCompareMonitor = value;
                    persistInspectorSetting("audioCompareMonitor", value);
                    applyAudioMonitor();
                });
                monitorButtons.push([btn, value]);
                controls.appendChild(btn);
            }
            controls.append(
                makeSegmentButton("Stacked", state.overlayState.audioCompareWaveformLayout === "stacked", () => setInspectorSettingAndRender("audioCompareWaveformLayout", "stacked")),
                makeSegmentButton("Overlay", state.overlayState.audioCompareWaveformLayout === "overlay", () => setInspectorSettingAndRender("audioCompareWaveformLayout", "overlay")),
            );
            const syncPlayPauseLabel = ({ playing }) => {
                playBtn.textContent = playing ? "Pause" : "Play";
            };
            const transportOff = transport.subscribe(syncPlayPauseLabel);
            applyAudioMonitor();
            const waveform = renderInteractiveWaveform([compareA, compareB], [audioA, audioB], ["#7fc0ff", "#f5a97a"], {
                enableZoom: true,
                layout: state.overlayState.audioCompareWaveformLayout,
                transport,
            });
            state.overlayState.cleanupFns.push(
                waveform.cleanup,
                transportOff,
                transport.cleanup,
                blobHandleA.cleanup,
                blobHandleB.cleanup,
                restoreOverlayTransportPlayback(transport, audioA, state.overlayState.carriedMediaState),
                () => { audioA.pause(); audioB.pause(); },
            );
            // The waveform is shared with single audio, so the stars sit on a box
            // around it, placed from the waveform's geometry: its canvas starts
            // 27px down and 9px in, and Stacked splits it into two lanes 8px apart
            // (`rowForDataset`), each labelled at its top-left. Stacked puts each
            // star at its own lane's top-right, clear of the label; Overlay has no
            // labels, so A takes the left corner and B the right.
            const waveformBox = style(document.createElement("div"), `position:relative;display:flex;flex-direction:column;flex:1 1 auto;min-height:0;`);
            waveformBox.appendChild(waveform.el);
            const stacked = state.overlayState.audioCompareWaveformLayout === "stacked";
            const audioPlacements = stacked
                ? { A: "right:15px;top:33px;", B: "right:15px;top:calc(50% + 19px);" }
                : { A: "left:15px;top:33px;", B: "right:15px;top:33px;" };
            for (const side of ["A", "B"]) {
                const chip = makeCompareSideChip(side, waveformBox, audioPlacements[side]);
                sideChips.push(chip);
                waveformBox.appendChild(chip.el);
            }
            center.append(controls, waveformBox);
        } else {
            const controls = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;`);
            controls.append(
                makeSegmentButton("Divider", state.overlayState.compareLayout === "divider", () => setInspectorSettingAndRender("compareLayout", "divider")),
                makeSegmentButton("Side by Side", state.overlayState.compareLayout === "sideBySide", () => setInspectorSettingAndRender("compareLayout", "sideBySide")),
            );
            if (state.overlayState.compareLayout === "sideBySide") {
                controls.appendChild(makeSegmentButton(
                    state.overlayState.sideBySideLinkZoom ? "Linked Zoom" : "Independent Zoom",
                    state.overlayState.sideBySideLinkZoom,
                    () => setInspectorSettingAndRender("sideBySideLinkZoom", !state.overlayState.sideBySideLinkZoom),
                    "Toggle side-by-side zoom/pan linking",
                ));
            }
            center.appendChild(controls);

            const layerA = asset.asset_type === "image" ? document.createElement("img") : document.createElement("video");
            const layerB = asset.asset_type === "image" ? document.createElement("img") : document.createElement("video");
            const mediaStyle = `position:absolute;inset:0;width:100%;height:100%;object-fit:contain;display:block;background:#000;pointer-events:none;user-select:none;`;
            layerA.style.cssText = mediaStyle;
            layerB.style.cssText = mediaStyle;
            layerA.draggable = false;
            layerB.draggable = false;
            // What each side shows; the next compare render carries it.
            const shownMedia = { A: null, B: null };
            state.overlayState.compareStageMedia = shownMedia;
            if (asset.asset_type === "image") {
                layerA.alt = assetDisplayName(compareA);
                layerB.alt = assetDisplayName(compareB);
            } else {
                // metadata, not auto: two simultaneous direct-streamed videos would
                // otherwise full-preroll in parallel under the HTTP/1.1 6-connection cap.
                layerA.preload = "metadata";
                layerB.preload = "metadata";
                layerA.playsInline = true;
                layerB.playsInline = true;
                const blobHandleA = loadGalleryMediaAsBlob(compareA, layerA);
                const blobHandleB = loadGalleryMediaAsBlob(compareB, layerB);
                state.overlayState.cleanupFns.push(blobHandleA.cleanup, blobHandleB.cleanup);
                layerA.muted = state.overlayState.audioFocus !== "a";
                layerB.muted = state.overlayState.audioFocus !== "b";
            }
            const groupStyle = `position:absolute;inset:0;width:100%;height:100%;pointer-events:none;`;
            const contentGroupA = style(document.createElement("div"), groupStyle);
            const contentGroupB = style(document.createElement("div"), groupStyle);
            if (asset.asset_type === "image") {
                // Every compare rebuild (a pick, an arrow, a star that changes the
                // pair) makes new layers. The image each side showed holds its box
                // until the new one has faded in over it, as the single view does:
                // a side that kept its asset shows no change, and neither side
                // drops to its thumbnail, whose rounded aspect draws a hair
                // smaller or larger than the image.
                for (const [side, sideAsset, layer, group] of [["A", compareA, layerA, contentGroupA],
                                                               ["B", compareB, layerB, contentGroupB]]) {
                    const carried = carriedMedia?.[side];
                    const underlay = carried?.tagName === "IMG" && carried.complete && carried.naturalWidth > 0
                        ? carried : null;
                    if (underlay) {
                        underlay.decoding = "sync";
                        underlay.style.cssText = mediaStyle;
                        Object.assign(underlay.style, { transition: "none", opacity: "1" });
                        group.appendChild(underlay);
                    } else {
                        applyThumbnailPlaceholder(group, sideAsset);
                    }
                    shownMedia[side] = underlay;
                    state.overlayState.cleanupFns.push(configureDecodedImage(layer, sideAsset, {
                        highPriority: true,
                        placeholderSurface: group,
                        onShown: () => {
                            underlay?.remove();
                            shownMedia[side] = layer;
                        },
                        // Never leave the previous asset standing in for one that failed to load.
                        onFailed: () => {
                            underlay?.remove();
                            shownMedia[side] = null;
                        },
                    }));
                }
            } else {
                // Per side: an undecodable layer shows its server still instead of a
                // black rectangle. The placeholder sits on the content group, so the
                // divider/side-by-side geometry is untouched.
                for (const [side, sideAsset, layer, group] of [["A", compareA, layerA, contentGroupA],
                                                               ["B", compareB, layerB, contentGroupB]]) {
                    if (videoBlocked(sideAsset)) {
                        applyThumbnailPlaceholder(group, sideAsset);
                        layer.style.display = "none";
                        layer._sonderCompareBlocked = true;
                        group.appendChild(compareSideNote(blockedNoticeText(sideAsset)));
                    } else {
                        // The side's previous video holds its box on its frame (paused
                        // and muted by the teardown) until the new one can show one.
                        const carried = carriedMedia?.[side];
                        const underlay = carried?.tagName === "VIDEO" && carried.readyState >= 2 && carried.videoWidth > 0
                            ? carried : null;
                        if (underlay) {
                            underlay.muted = true;
                            underlay.style.cssText = mediaStyle;
                            group.appendChild(underlay);
                        }
                        shownMedia[side] = underlay || layer;
                        state.overlayState.cleanupFns.push(
                            holdVideoOverUnderlay(layer, underlay, () => { shownMedia[side] = layer; }),
                            watchVideoDecodeFailure(layer, () => {
                                layer.pause();
                                layer.style.display = "none";
                                underlay?.remove();
                                applyThumbnailPlaceholder(group, sideAsset);
                                if (!sideAsset.external) return;
                                // No server still to stand in: say so.
                                layer._sonderExternalFailed = true;
                                group.appendChild(compareSideNote(EXTERNAL_UNPLAYABLE));
                            }),
                        );
                    }
                }
            }
            contentGroupA.appendChild(layerA);
            contentGroupB.appendChild(layerB);
            let transport = null;
            // A blocked side has no media: the transport links only what can play, and
            // with both sides blocked there is none (it used to latch on "Pause").
            const liveCompareSides = [[layerA, compareA], [layerB, compareB]]
                .filter(([layer]) => !layer._sonderCompareBlocked);
            if (asset.asset_type === "video" && liveCompareSides.length) {
                state.overlayState.videoCompareFps = assetFps(compareA);
                transport = createLinkedMediaTransport(liveCompareSides.map(([layer]) => layer), {
                    fallbackDurations: liveCompareSides.map(([, sideAsset]) => assetDurationSeconds(sideAsset)),
                });
                state.overlayState.togglePlayback = () => transport.toggle();
                state.overlayState.pausePlayback = () => transport.pause();
                state.overlayState.seekPlayback = (time) => transport.seek(time);
                state.overlayState.stepVideoCompare = (deltaSeconds) => transport.step(deltaSeconds);
                state.overlayState.captureMediaState = () => ({ time: transport.getPlayhead(), playing: transport.isPlaying() });
                state.overlayState.cleanupFns.push(
                    transport.cleanup,
                    restoreOverlayTransportPlayback(transport, layerA, state.overlayState.carriedMediaState),
                );
            }

            if (state.overlayState.compareLayout === "sideBySide") {
                const stage = style(document.createElement("div"), `display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px;flex:1 1 auto;min-height:0;`);
                const makePane = (label, group, slot) => {
                    const pane = style(document.createElement("div"), `position:relative;min-width:0;min-height:0;border-radius:12px;background:#020507;border:1px solid #24323e;overflow:hidden;display:flex;align-items:center;justify-content:center;`);
                    const chip = makeCompareSideChip(label, pane);
                    sideChips.push(chip);
                    pane.append(group, chip.el);
                    if (asset.asset_type === "video" && transport) {
                        state.overlayState.cleanupFns.push(attachRightClickVideoScrub(pane, transport, [layerA, layerB], { fps: assetFps(compareA) }));
                    }
                    return pane;
                };
                const paneA = makePane("A", contentGroupA, "a");
                const paneB = makePane("B", contentGroupB, "b");
                stage.append(paneA, paneB);
                center.appendChild(stage);
                if (state.overlayState.sideBySideLinkZoom) {
                    state.overlayState.cleanupFns.push(
                        attachZoomPan(paneA, [contentGroupA, contentGroupB], { transformState: state.overlayState }),
                        attachZoomPan(paneB, [contentGroupA, contentGroupB], { transformState: state.overlayState }),
                    );
                } else {
                    state.overlayState.cleanupFns.push(
                        attachZoomPan(paneA, contentGroupA, { transformState: state.overlayState.sideBySideTransforms.a }),
                        attachZoomPan(paneB, contentGroupB, { transformState: state.overlayState.sideBySideTransforms.b }),
                    );
                }
            } else {
                const stage = style(document.createElement("div"), `position:relative;flex:1 1 auto;min-height:0;border-radius:12px;background:#020507;border:1px solid #24323e;overflow:hidden;display:flex;align-items:center;justify-content:center;`);
                const clipWrapperB = style(document.createElement("div"), `position:absolute;inset:0;pointer-events:none;`);
                clipWrapperB.appendChild(contentGroupB);
                const divider = style(document.createElement("div"), `position:absolute;top:0;bottom:0;left:50%;width:14px;transform:translateX(-50%);cursor:col-resize;pointer-events:auto;z-index:3;`);
                const dividerLine = style(document.createElement("div"), `position:absolute;top:0;bottom:0;left:50%;width:2px;transform:translateX(-50%);background:#f1f5f8;box-shadow:0 0 0 1px rgba(0,0,0,0.35);`);
                divider.appendChild(dividerLine);
                stage.appendChild(contentGroupA);
                stage.appendChild(clipWrapperB);
                stage.appendChild(divider);
                // Each side's star on the half it shows, above the divider.
                for (const [side, placement] of [["A", "left:10px;top:10px;"], ["B", "right:10px;top:10px;"]]) {
                    const chip = makeCompareSideChip(side, stage, placement);
                    sideChips.push(chip);
                    stage.appendChild(chip.el);
                }
                const applyDivider = () => {
                    const ratio = clamp(state.overlayState.dividerRatio, 0, 1);
                    const leftPct = `${ratio * 100}%`;
                    clipWrapperB.style.clipPath = `inset(0 0 0 ${leftPct})`;
                    divider.style.left = leftPct;
                    divider.style.transform = "translateX(-50%)";
                };
                applyDivider();
                const handleDividerMove = (event) => {
                    const rect = stage.getBoundingClientRect();
                    const ratio = (event.clientX - rect.left) / Math.max(1, rect.width);
                    state.overlayState.dividerRatio = clamp(ratio, 0, 1);
                    applyDivider();
                };
                divider.addEventListener("mousedown", (event) => {
                    event.stopPropagation();
                }, true);
                const handleDividerPointerDown = (event) => {
                    if (event.button !== 0) return;
                    event.preventDefault();
                    event.stopPropagation();
                    divider.setPointerCapture?.(event.pointerId);
                    const onMove = (e) => handleDividerMove(e);
                    const onUp = (e) => {
                        divider.releasePointerCapture?.(e.pointerId);
                        divider.removeEventListener("pointermove", onMove);
                        divider.removeEventListener("pointerup", onUp);
                        divider.removeEventListener("pointercancel", onUp);
                    };
                    divider.addEventListener("pointermove", onMove);
                    divider.addEventListener("pointerup", onUp);
                    divider.addEventListener("pointercancel", onUp);
                };
                divider.addEventListener("pointerdown", handleDividerPointerDown);
                const handleResize = () => applyDivider();
                window.addEventListener("resize", handleResize);
                state.overlayState.cleanupFns.push(
                    () => window.removeEventListener("resize", handleResize),
                    attachZoomPan(stage, [contentGroupA, contentGroupB]),
                );
                if (asset.asset_type === "video" && transport) {
                    state.overlayState.cleanupFns.push(attachRightClickVideoScrub(stage, transport, [layerA, layerB], { fps: assetFps(compareA) }));
                }
                center.appendChild(stage);
            }

            if (asset.asset_type === "video" && transport) {
                const videoControls = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;`);
                const playPauseBtn = makeActionButton("subtle");
                const playbackHint = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;`);
                playbackHint.textContent = "Space = Play / Pause | Right-drag = scrub";
                const handlePlayPauseClick = () => transport.toggle();
                const syncPlayPauseLabel = ({ playing }) => {
                    playPauseBtn.textContent = playing ? "Pause" : "Play";
                };
                const transportOff = transport.subscribe(syncPlayPauseLabel);
                playPauseBtn.addEventListener("click", handlePlayPauseClick);
                videoControls.append(playPauseBtn, playbackHint);
                const applyVideoAudioFocus = () => {
                    layerA.muted = state.overlayState.audioFocus !== "a";
                    layerB.muted = state.overlayState.audioFocus !== "b";
                };
                for (const [labelText, value] of [["A", "a"], ["B", "b"], ["None", "none"]]) {
                    const btn = makeActionButton(state.overlayState.audioFocus === value ? "active" : "subtle");
                    btn.textContent = labelText;
                    btn.addEventListener("click", () => {
                        state.overlayState.audioFocus = value;
                        applyVideoAudioFocus();
                        renderInspectOverlay();
                    });
                    videoControls.appendChild(btn);
                }
                applyVideoAudioFocus();
                const scrub = renderSynchronizedScrubBar([layerA, layerB], { transport, fps: assetFps(compareA) });
                state.overlayState.cleanupFns.push(
                    transportOff,
                    scrub.cleanup,
                    () => {
                        playPauseBtn.removeEventListener("click", handlePlayPauseClick);
                        layerA.pause();
                        layerB.pause();
                    },
                );
                center.append(videoControls, scrub.el);
            }
        }

        layout.appendChild(center);
        layout.appendChild(chooserB.el);
        host.appendChild(layout);
    }

    function renderInspectOverlay() {
        const overlay = state.overlayState;
        const asset = currentOverlayAsset();
        if (!overlay.open || !asset) {
            closeInspectOverlay();
            return;
        }
        overlay.displaySignature = displaySignature(overlayWatchedAssets());

        // Capture the live scrub position + play state before the teardown rebuilds the media,
        // so metadata toggles and the compare layout/monitor/cycle buttons resume where the user
        // was instead of snapping playback back to frame 0. Whether it is actually carried is
        // gated below by an asset signature (same media only — never across asset navigation).
        const carriedMediaState = overlayMediaState();
        // Where a just-opened item starts, read once: there is no earlier render to carry.
        const initialMediaState = overlay.mediaSignature ? null : overlay.initialMediaState;
        overlay.initialMediaState = null;
        // The image on screen before this rebuild; only a single-image render takes it,
        // and each compare side's, which only an image compare render takes.
        const carriedImage = overlay.stageImage;
        overlay.stageImage = null;
        const carriedCompareMedia = overlay.compareStageMedia;
        overlay.compareStageMedia = null;
        clearOverlayRuntime();
        // Drop any prior re-render hooks tied to torn-down overlay sub-trees.
        // renderCompareOverlay / metadata panel mount will reinstall them as needed.
        state.overlayMetadataRefresh = null;
        state.overlayCompareChoosersRefresh = null;
        state.overlayCompareFavoriteRefresh = null;
        let overlayEl = overlay.overlayEl;
        if (!overlayEl) {
            overlayEl = style(document.createElement("div"), `position:fixed;inset:0;z-index:99999;background:rgba(7,10,14,0.86);display:flex;align-items:stretch;justify-content:center;padding:20px;box-sizing:border-box;`);
            overlayEl.addEventListener("mousedown", (event) => {
                if (event.target === overlayEl) {
                    // Or the press would take the focus the close gives back.
                    event.preventDefault();
                    closeInspectOverlay();
                }
            });
            document.body.appendChild(overlayEl);
            overlay.overlayEl = overlayEl;
        }
        overlayEl.dataset.sonderInspectOverlay = "1";

        const applyCenterZoom = (factor) => {
            if (state.overlayState.compareMode && state.overlayState.compareLayout === "sideBySide" && !state.overlayState.sideBySideLinkZoom) {
                let changed = false;
                for (const transformState of [state.overlayState.sideBySideTransforms.a, state.overlayState.sideBySideTransforms.b]) {
                    const previousZoom = transformState.zoomLevel;
                    const nextZoom = clamp(previousZoom * factor, 1, 16);
                    if (nextZoom === previousZoom) continue;
                    if (nextZoom < previousZoom) {
                        const denom = Math.max(0.0001, previousZoom - 1);
                        const ratio = Math.max(0, (nextZoom - 1) / denom);
                        transformState.panX *= ratio;
                        transformState.panY *= ratio;
                    }
                    transformState.zoomLevel = nextZoom;
                    changed = true;
                }
                if (changed) renderInspectOverlay();
                return;
            }
            const previousZoom = state.overlayState.zoomLevel;
            const nextZoom = clamp(previousZoom * factor, 1, 16);
            if (nextZoom === previousZoom) return;
            if (nextZoom > previousZoom) {
                // center pivot — no pan adjustment needed since transform-origin is center
            } else {
                const denom = Math.max(0.0001, previousZoom - 1);
                const ratio = Math.max(0, (nextZoom - 1) / denom);
                state.overlayState.panX *= ratio;
                state.overlayState.panY *= ratio;
            }
            state.overlayState.zoomLevel = nextZoom;
            renderInspectOverlay();
        };
        const keyDownHandler = (event) => {
            if (!overlay.open) return false;
            if (event.target?.closest?.("input, textarea, select")) return false;
            // The text stage: Ctrl/Cmd+A selects its text, and the copy keys keep the
            // browser's own copy (no editor shortcut sees them); zoom keys do nothing.
            const textBox = overlay.textBox?.isConnected ? overlay.textBox : null;
            if (textBox) {
                const key = String(event.key || "").toLowerCase();
                if ((event.ctrlKey || event.metaKey) && !event.altKey) {
                    if (key === "a") { selectPaneText(textBox); return true; }
                    if (key === "c" || key === "x" || key === "insert") return PRESERVE_DEFAULT;
                }
                if (!event.ctrlKey && !event.metaKey && !event.altKey) {
                    // Home/End would be swallowed as overlay keys: they scroll the text.
                    if (["home", "end", "pageup", "pagedown"].includes(key)) return PRESERVE_DEFAULT;
                    if (["f", "0", "+", "=", "-", "_"].includes(key)) return true;
                }
            }
            const activeAsset = currentOverlayAsset();
            const compareAudio = overlay.compareMode && activeAsset?.asset_type === "audio";
            // Video Left/Right = frame step (Shift = 10 frames, Ctrl/Cmd = 1 second) in BOTH
            // single and compare. Up/Down cycles assets — handled further below.
            const isVideoAsset = activeAsset?.asset_type === "video";
            const stepVideo = overlay.compareMode ? overlay.stepVideoCompare : overlay.stepVideoSingle;
            if (isVideoAsset && (event.key === "ArrowLeft" || event.key === "ArrowRight") && typeof stepVideo === "function") {
                const direction = event.key === "ArrowLeft" ? -1 : 1;
                const fps = (overlay.compareMode ? Number(overlay.videoCompareFps) : 0) || assetFps(activeAsset);
                const seconds = event.ctrlKey || event.metaKey
                    ? 1
                    : (event.shiftKey ? 10 / fps : 1 / fps);
                stepVideo(direction * seconds);
                return true;
            }
            if (compareAudio && event.key === "Shift") {
                const monitor = overlay.audioCompareMonitor;
                if (monitor === "a" || monitor === "b") {
                    overlay.audioTempFlip = true;
                    overlay.applyAudioMonitor?.();
                    return true;
                }
            }
            if (compareAudio) {
                const monitorKeyMap = { "1": "a", "2": "b", "3": "both", "0": "mute" };
                const nextMonitor = monitorKeyMap[event.key];
                if (nextMonitor) {
                    overlay.audioCompareMonitor = nextMonitor;
                    persistInspectorSetting("audioCompareMonitor", nextMonitor);
                    overlay.applyAudioMonitor?.();
                    return true;
                }
            }
            if (event.ctrlKey || event.metaKey || event.altKey) return shouldCaptureOverlayShortcut(event);
            if (event.key === "s" || event.key === "S") return handleOverlayFavoriteKey(event);
            if (!overlay.compareMode && event.key === "Delete") {
                if (overlayPolicy().trash) void handleOverlayAssetDelete(activeAsset);
                return true;
            }
            if (event.key === "Escape") { closeInspectOverlay(); return true; }
            if (event.key === " " || event.key === "Spacebar") {
                if (typeof overlay.togglePlayback === "function") overlay.togglePlayback();
                return true;
            }
            if (event.key === "?") {
                showInspectOverlayShortcutHelp();
                return true;
            }
            // Up/Down always cycles assets (compare: the active side; single: prev/next asset).
            // Left/Right reaches here only for non-video (video frame-steps above) and mirrors
            // Up/Down so image/audio arrows all cycle, keeping compare mode on.
            if (event.key === "ArrowUp" || event.key === "ArrowLeft") {
                if (overlay.compareMode) cycleCompareSlot(-1); else cycleOverlayAsset(-1);
                return true;
            }
            if (event.key === "ArrowDown" || event.key === "ArrowRight") {
                if (overlay.compareMode) cycleCompareSlot(1); else cycleOverlayAsset(1);
                return true;
            }
            if (event.key === "f" || event.key === "F" || event.key === "0") {
                resetOverlayTransform();
                renderInspectOverlay();
                return true;
            }
            if (event.key === "c" || event.key === "C") {
                const candidates = sameTypeOverlayAssets(currentOverlayAsset());
                if (candidates.length < 2) return true;
                overlay.compareMode = !overlay.compareMode;
                if (overlay.compareMode) ensureCompareDefaults(currentOverlayAsset());
                resetOverlayTransform();
                renderInspectOverlay();
                return true;
            }
            if (event.key === "+" || event.key === "=") {
                applyCenterZoom(1.25);
                return true;
            }
            if (event.key === "-" || event.key === "_") {
                applyCenterZoom(1 / 1.25);
                return true;
            }
            return shouldCaptureOverlayShortcut(event);
        };
        const keyUpHandler = (event) => {
            if (!overlay.open) return false;
            const activeAsset = currentOverlayAsset();
            if (overlay.compareMode && activeAsset?.asset_type === "audio" && event.key === "Shift") {
                if (overlay.audioTempFlip) {
                    overlay.audioTempFlip = false;
                    overlay.applyAudioMonitor?.();
                    return true;
                }
            }
            if (event.target?.closest?.("input, textarea, select")) return false;
            return shouldCaptureOverlayShortcut(event);
        };
        const overlayKeyOff = registerKeyboardConsumer({
            id: consumerId("inspect"),
            priority: KEY_PRIORITY.OVERLAY,
            keydown: keyDownHandler,
            keyup: keyUpHandler,
        });
        overlay.cleanupFns.push(overlayKeyOff);

        overlayEl.innerHTML = "";
        const shell = style(document.createElement("div"), `display:flex;flex-direction:column;gap:12px;max-width:min(1600px,100%);width:100%;height:100%;padding:18px;border-radius:16px;background:${CHROME.panelMuted};border:1px solid ${CHROME.borderStrong};box-shadow:0 20px 80px rgba(0,0,0,0.45);box-sizing:border-box;`);
        const toolbar = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:12px;min-width:0;`);
        const titleWrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:2px;min-width:0;`);
        const title = style(document.createElement("div"), `color:#f1f5f8;font-size:15px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        title.textContent = assetDisplayName(asset);
        const counter = style(document.createElement("div"), `color:${CHROME.textDim};font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        const policy = overlayPolicy();
        const nameKind = asset.external ? "name" : "asset name";
        attachCopyToElement(title, { kind: "value", label: `Copy ${nameKind}`, text: assetDisplayName(asset) }, nameKind);
        // What the panes showing it say: a step, a note that a newer result landed.
        const counterText = () => {
            const entries = overlayAssets();
            const position = `${Math.max(0, entries.findIndex((entry) => entry.asset_id === asset.asset_id)) + 1} / ${Math.max(entries.length, 1)}`;
            if (!isExternalOverlay()) return position;
            const says = (entry) => [entry?.status, entry?.note].filter(Boolean).join(" · ");
            if (!compareStageShown()) return [position, says(overlayItem(asset.asset_id))].filter(Boolean).join(" · ");
            return ["A", "B"].map((side) => {
                const entry = compareSideAsset(side);
                return [`${side}: ${assetDisplayName(entry)}`, says(entry)].filter(Boolean).join(" · ");
            }).join("   |   ");
        };
        titleWrap.append(title, counter);

        const toolbarActions = style(document.createElement("div"), `display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end;`);
        const compareCandidates = sameTypeOverlayAssets(asset);
        const stageShown = compareStageShown();
        // The compare stage carries a star per side; any single view, including
        // compare left with one candidate, keeps the toolbar star.
        if (!stageShown && policy.favorites) {
            toolbarActions.appendChild(makeFavoriteButton(asset, { overlay: true }));
        }
        if (!overlay.compareMode && policy.trash) {
            const trashBtn = makeActionButton("danger");
            trashBtn.textContent = "Trash";
            trashBtn.title = "Move to Trash (Delete)";
            trashBtn.disabled = !options.onDeleteAsset;
            trashBtn.addEventListener("click", () => {
                void handleOverlayAssetDelete(asset);
            });
            toolbarActions.appendChild(trashBtn);
        }
        // Text and other artifacts have nothing to fit or compare.
        const mediaShown = isComparableOverlayItem(asset);
        const fitBtn = makeActionButton("subtle");
        fitBtn.textContent = "Fit";
        fitBtn.title = "Fit (F / 0)";
        fitBtn.addEventListener("click", () => {
            resetOverlayTransform();
            renderInspectOverlay();
        });
        if (mediaShown) toolbarActions.appendChild(fitBtn);
        const compareBtn = makeActionButton();
        compareBtn.textContent = overlay.compareMode ? "Compare Off" : "Compare";
        const syncCompareButton = (count) => {
            compareBtn.title = policy.compareTitle(count >= 2);
            compareBtn.disabled = count < 2;
        };
        syncCompareButton(compareCandidates.length);
        compareBtn.addEventListener("click", () => {
            overlay.compareMode = !overlay.compareMode;
            ensureCompareDefaults(asset);
            resetOverlayTransform();
            renderInspectOverlay();
        });
        if (mediaShown || overlay.compareMode) toolbarActions.appendChild(compareBtn);

        const metadataBtn = makeActionButton(overlay.showMetadata ? "active" : "subtle");
        metadataBtn.textContent = overlay.showMetadata ? "Metadata On" : "Metadata";
        metadataBtn.title = policy.metadataTitle;
        metadataBtn.addEventListener("click", () => {
            overlay.showMetadata = !overlay.showMetadata;
            renderInspectOverlay();
        });
        toolbarActions.appendChild(metadataBtn);

        const helpBtn = makeActionButton("subtle");
        helpBtn.textContent = "?";
        helpBtn.title = "Inspect shortcuts (?)";
        helpBtn.addEventListener("click", () => showInspectOverlayShortcutHelp());
        toolbarActions.appendChild(helpBtn);

        const closeBtn = makeActionButton();
        closeBtn.textContent = "Close";
        setActionButtonVariant(closeBtn, "subtle");
        closeBtn.addEventListener("click", () => closeInspectOverlay());
        toolbarActions.appendChild(closeBtn);

        toolbar.append(titleWrap, toolbarActions);

        const contentWrap = style(document.createElement("div"), `flex:1 1 auto;min-height:0;display:flex;gap:12px;`);
        const mediaWrap = style(document.createElement("div"), `flex:1 1 auto;min-width:0;min-height:0;display:flex;`);
        contentWrap.appendChild(mediaWrap);
        shell.append(toolbar, contentWrap);
        overlayEl.appendChild(shell);

        if (stageShown) {
            ensureCompareDefaults(asset);
            // The slots always name what the stage shows: a slot whose asset left
            // the candidates takes its stand-in here, so the L/R badges, the
            // metadata panels, the stars and S agree with the stage.
            const resolved = resolvedCompareSlots();
            overlay.compareLeftAssetId = resolved.leftId;
            overlay.compareRightAssetId = resolved.rightId;
            // Resolved compare slots form the signature; a metadata/layout/monitor/cycle-side
            // toggle keeps both slots, so the captured scrub state carries — but cycling either
            // slot or switching mode changes the signature and starts the new media fresh.
            const signature = compareStageSignature(asset.asset_type, overlay.compareLeftAssetId, overlay.compareRightAssetId);
            overlay.pendingAutoplay = null;
            overlay.carriedMediaState = initialMediaState
                || ((carriedMediaState && overlay.mediaSignature === signature) ? carriedMediaState : null);
            overlay.mediaSignature = signature;
            renderCompareOverlay(asset, mediaWrap, carriedCompareMedia);
        } else {
            const signature = `s:${asset.asset_id}`;
            // Play next opened this item to play it: from the start, playing,
            // until it plays or is refused, whatever rebuilds it meanwhile.
            const autoplay = overlay.pendingAutoplay;
            const autoplayHere = autoplay?.session === state.overlaySession && autoplay?.signature === signature;
            if (autoplay && !autoplayHere) overlay.pendingAutoplay = null;
            overlay.carriedMediaState = autoplayHere
                ? { time: 0, playing: true, onRefused: () => dropAutoplayIntent(signature) }
                : initialMediaState
                    || ((carriedMediaState && overlay.mediaSignature === signature) ? carriedMediaState : null);
            overlay.mediaSignature = signature;
            renderSingleOverlay(asset, mediaWrap, carriedImage);
            focusTextStage();
        }
        // Once a compare render has settled which item each side shows.
        counter.textContent = counterText();
        // The active renderer has consumed the carried scrub state (or there was none).
        overlay.carriedMediaState = null;
        // Drop any prior metadata-refresh hook before deciding whether to mount a new one,
        // so closing/reopening Metadata leaves no stale callback firing into a detached node.
        state.overlayMetadataRefresh = null;
        if (overlay.showMetadata) {
            if (stageShown) {
                // Lift the shell's centered-1600px cap and slim its padding so the metadata
                // panels move into the previously-empty edge real estate. Choosers + media
                // keep their toggled-off widths almost entirely; only a small residual
                // overflow shrinks the central media (because metadata panel total width
                // exceeds the recovered edge space at typical viewports).
                shell.style.maxWidth = "100%";
                shell.style.padding = "12px";
                // Two narrow panels flank the media at the screen edges so neither side
                // crowds the other or the central media area.
                const slotA = style(document.createElement("div"), `display:flex;min-height:0;order:0;`);
                const slotB = style(document.createElement("div"), `display:flex;min-height:0;order:2;`);
                mediaWrap.style.order = "1";
                const buildSidePanel = (slotRole) => {
                    const targetId = slotRole === "A" ? overlay.compareLeftAssetId : overlay.compareRightAssetId;
                    const item = (asset.external ? overlayItem(targetId)
                        : data.assets.find((entry) => entry.asset_id === targetId)) || asset;
                    return renderOverlayMetadataPanel(item, { role: slotRole });
                };
                slotA.appendChild(buildSidePanel("A"));
                slotB.appendChild(buildSidePanel("B"));
                contentWrap.style.alignItems = "stretch";
                contentWrap.insertBefore(slotA, mediaWrap);
                contentWrap.appendChild(slotB);
                state.overlayMetadataRefresh = () => {
                    if (slotA.isConnected) slotA.replaceChildren(buildSidePanel("A"));
                    if (slotB.isConnected) slotB.replaceChildren(buildSidePanel("B"));
                    if (!slotA.isConnected && !slotB.isConnected) state.overlayMetadataRefresh = null;
                };
            } else {
                const slot = style(document.createElement("div"), `display:flex;min-height:0;`);
                const buildPanel = () => renderOverlayMetadataPanel(
                    (asset.external && overlayItem(asset.asset_id)) || asset, { role: "single" });
                slot.appendChild(buildPanel());
                contentWrap.appendChild(slot);
                state.overlayMetadataRefresh = () => {
                    if (!slot.isConnected) {
                        state.overlayMetadataRefresh = null;
                        return;
                    }
                    slot.replaceChildren(buildPanel());
                };
            }
        }
        // A pane moved on, or an item joined: the words follow, the stage stays.
        overlay.externalRefresh = isExternalOverlay() ? (joined) => {
            const text = counterText();
            if (counter.textContent !== text) counter.textContent = text;
            if (joined) {
                syncCompareButton(sameTypeOverlayAssets(overlayItem(asset.asset_id)).length);
                refreshCompareInPlace();
            }
            // Rows and panels rebuilt since are gone from the page.
            overlay.externalTextRefreshers = overlay.externalTextRefreshers.filter(({ el }) => el.isConnected);
            const inPlace = overlay.externalTextRefreshers.map(({ write }) => write()).every(Boolean);
            if (!inPlace) invalidateOverlayMetadata();
        } : null;
        syncDetailDemand();
    }

    function renderUsagesDetail(asset) {
        destroyLiveMedia();
        detailPane.innerHTML = "";
        state.detailMetadataRefresh = null;

        if (!asset || state.showingUsagesFor !== asset.asset_id) {
            clearUsageView();
            renderDetail(asset);
            return;
        }

        const headerRow = style(document.createElement("div"), `display:flex;align-items:flex-start;justify-content:space-between;gap:8px;min-width:0;`);
        const headingWrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:2px;min-width:0;`);
        const title = style(document.createElement("div"), `color:${CHROME.text};font-size:11px;font-weight:700;`);
        title.textContent = "Where Used";
        const subtitle = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        subtitle.textContent = assetDisplayName(asset);
        attachCopyToElement(subtitle, { kind: "value", label: "Copy asset name", text: assetDisplayName(asset) }, "asset name");
        headingWrap.append(title, subtitle);

        const backBtn = makeActionButton();
        backBtn.textContent = "Back";
        setActionButtonVariant(backBtn, "subtle");
        backBtn.addEventListener("click", () => {
            clearUsageView();
            render();
        });
        headerRow.append(headingWrap, backBtn);
        detailPane.appendChild(headerRow);

        const pathLine = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        pathLine.textContent = asset.path || "-";
        attachCopyToElement(pathLine, { kind: "value", label: "Copy stored path", text: asset.path || "-" }, "stored path");
        detailPane.appendChild(pathLine);

        if (state.usageLoading) {
            const loading = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;line-height:1.45;`);
            loading.textContent = "Loading usage...";
            detailPane.appendChild(loading);
            queueResize();
            return;
        }

        if (state.usageError) {
            const error = style(document.createElement("div"), `color:${THEME.statusFailed};font-size:10px;line-height:1.45;`);
            error.textContent = state.usageError;
            detailPane.appendChild(error);
            queueResize();
            return;
        }

        const usage = state.usageData || { usages: [], usage_count: 0 };
        const counts = summarizeUsageTypes(usage.usages || []);
        const summary = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;`);
        for (const [label, value] of [
            ["Clips", counts.clip],
            ["Audio", counts.audio_track],
            ["Guides", counts.guide_frame],
            ["Queue", counts.generation_job],
            ["References", counts.reference_member],
        ]) {
            summary.appendChild(makeMetaCell(label, String(value)));
        }
        detailPane.appendChild(summary);

        if (!(usage.usage_count > 0)) {
            const empty = style(document.createElement("div"), `color:#7f8b96;font-size:10px;line-height:1.45;`);
            empty.textContent = "No clip, guide, audio, generation job, or Reference Library memberships were found for this asset.";
            detailPane.appendChild(empty);
            queueResize();
            return;
        }

        for (const group of groupUsagesByScene(usage.usages || [])) {
            const sceneTitle = makeSectionTitle(group.sceneName);
            attachCopyToElement(sceneTitle, { kind: "value", label: "Copy scene", text: group.sceneName }, "scene");
            detailPane.appendChild(sceneTitle);
            const list = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;`);
            for (const item of group.items) {
                const row = style(document.createElement("div"), `padding:8px;border-radius:6px;background:rgba(255,255,255,0.03);border:1px solid #343434;display:flex;flex-direction:column;gap:4px;`);
                const typeLine = style(document.createElement("div"), `color:#ececec;font-size:10px;font-weight:600;`);
                typeLine.textContent = usageTypeLabel(item.type);
                attachCopyToElement(typeLine, { kind: "value", label: "Copy usage type", text: usageTypeLabel(item.type) }, "usage type");
                const posLine = style(document.createElement("div"), `color:#8ea0af;font-size:10px;line-height:1.4;`);
                posLine.textContent = usagePositionLabel(item);
                attachCopyToElement(posLine, { kind: "value", label: "Copy usage position", text: usagePositionLabel(item) }, "usage position");
                row.append(typeLine, posLine);
                list.appendChild(row);
            }
            detailPane.appendChild(list);
        }
        queueResize();
    }

    function renderMultiDetail(assetIds) {
        destroyLiveMedia();
        detailPane.innerHTML = "";
        state.detailMetadataRefresh = null;

        const assets = assetIds
            .map((assetId) => data.assets.find((asset) => asset.asset_id === assetId))
            .filter(Boolean);
        if (assets.length <= 1) {
            renderDetail(selectedAsset());
            return;
        }

        const typeBreakdown = summarizeAssetTypes(assets);
        const missingCount = assets.filter((asset) => assetIsMissing(asset)).length;
        const trashedCount = assets.filter((asset) => isTrashed(asset)).length;
        const activeAssets = assets.filter((asset) => !isTrashed(asset));
        const trashedSelection = assets.filter((asset) => isTrashed(asset));

        const title = style(document.createElement("div"), `color:#ececec;font-size:11px;font-weight:700;`);
        title.textContent = `${assets.length} Assets Selected`;
        const subtitle = style(document.createElement("div"), `color:#8ea0af;font-size:10px;line-height:1.45;`);
        subtitle.textContent = "Bulk actions apply to the current selection across both fullscreen and dormant galleries.";

        const stats = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;`);
        stats.append(
            makeMetaCell("Videos", String(typeBreakdown.video)),
            makeMetaCell("Images", String(typeBreakdown.image)),
            makeMetaCell("Audio", String(typeBreakdown.audio)),
            makeMetaCell("Missing", String(missingCount)),
            makeMetaCell("Trashed", String(trashedCount)),
            makeMetaCell("Total Duration", aggregateDurationLabel(assets)),
            makeMetaCell("Primary", selectedAsset() ? assetDisplayName(selectedAsset()) : "-"),
        );

        const actionRow = style(document.createElement("div"), `display:flex;flex-wrap:wrap;gap:6px;align-items:center;`);
        if (activeAssets.length) {
            const moveBtn = makeActionButton();
            moveBtn.textContent = activeAssets.length === assets.length ? "Move to Folder..." : `Move ${activeAssets.length} Active`;
            moveBtn.disabled = !options.onBulkMoveAssets;
            moveBtn.addEventListener("click", async (event) => {
                await handleBulkMove(activeAssets.map((asset) => asset.asset_id), event);
            });
            actionRow.appendChild(moveBtn);

            const deleteBtn = makeActionButton();
            deleteBtn.textContent = activeAssets.length === assets.length ? "Move to Trash" : `Trash ${activeAssets.length} Active`;
            setActionButtonVariant(deleteBtn, "danger");
            deleteBtn.disabled = !options.onBulkDeleteAssets;
            deleteBtn.addEventListener("click", async () => {
                await handleBulkDelete(activeAssets.map((asset) => asset.asset_id));
            });
            actionRow.appendChild(deleteBtn);
        }

        if (trashedSelection.length) {
            const restoreBtn = makeActionButton();
            restoreBtn.textContent = trashedSelection.length === assets.length ? "Restore Selected" : `Restore ${trashedSelection.length} Trashed`;
            setActionButtonVariant(restoreBtn, "success");
            restoreBtn.disabled = !options.onBulkRestoreAssets;
            restoreBtn.addEventListener("click", async () => {
                await handleBulkRestore(trashedSelection.map((asset) => asset.asset_id));
            });
            actionRow.appendChild(restoreBtn);

            const permanentBtn = makeActionButton();
            permanentBtn.textContent = trashedSelection.length === assets.length ? "Delete Permanently" : `Delete ${trashedSelection.length} Permanently`;
            setActionButtonVariant(permanentBtn, "danger");
            permanentBtn.disabled = !options.onBulkPermanentDeleteAssets;
            permanentBtn.addEventListener("click", async () => {
                await handleBulkPermanentDelete(trashedSelection.map((asset) => asset.asset_id));
            });
            actionRow.appendChild(permanentBtn);
        }

        detailPane.append(title, subtitle, stats, actionRow);
        queueResize();
    }

    // Tracked + generation metadata for the inspector, in a slot that arriving details can
    // replace on their own: the preview media above it is never rebuilt for metadata.
    function renderDetailMetadataSlot(asset) {
        const slot = style(document.createElement("div"), `display:flex;flex-direction:column;gap:8px;min-width:0;`);
        const build = () => {
            slot.style.minHeight = "";
            const tracked = renderTrackedMetadataSection(asset);
            slot.replaceChildren(...(tracked ? [tracked] : []), renderGenerationSection(asset));
        };
        build();
        state.detailMetadataRefresh = { assetId: asset.asset_id, slot, build };
        return slot;
    }

    function renderDetail(asset) {
        state.detailMetadataRefresh = null;
        const selectedIds = selectedAssetIdsList();
        state.detailDisplaySignature = selectedIds.length <= 1 && asset ? displaySignature([asset]) : "";
        if (selectedIds.length > 1) {
            renderMultiDetail(selectedIds);
            return;
        }

        if (state.showingUsagesFor) {
            const usageAsset = asset?.asset_id === state.showingUsagesFor
                ? asset
                : data.assets.find((entry) => entry.asset_id === state.showingUsagesFor);
            if (usageAsset) {
                renderUsagesDetail(usageAsset);
                return;
            }
            clearUsageView();
        }

        destroyLiveMedia();
        const heldScrollTop = detailPane.scrollTop;
        detailPane.innerHTML = "";
        if (!asset) {
            const emptyTitle = style(document.createElement("div"), `color:${CHROME.text};font-size:11px;font-weight:700;`);
            emptyTitle.textContent = "Asset Details";
            const emptyText = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;line-height:1.45;`);
            emptyText.textContent = "Select an asset to inspect it. Right-click the gallery background to create folders or import files.";
            detailPane.append(emptyTitle, emptyText);
            queueResize();
            return;
        }

        const titleRow = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;min-width:0;`);
        const title = style(document.createElement("div"), `color:${CHROME.text};font-size:11px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        title.textContent = assetDisplayName(asset);
        attachCopyToElement(title, { kind: "value", label: "Copy asset name", text: assetDisplayName(asset) }, "asset name");
        const badges = style(document.createElement("div"), `display:flex;align-items:center;gap:6px;flex:0 0 auto;`);
        const kind = style(document.createElement("div"), `padding:3px 6px;border-radius:999px;background:${THEME.accent}1f;border:1px solid ${THEME.accent}47;color:${THEME.accentHi};font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;white-space:nowrap;`);
        kind.textContent = assetKindLabel(asset.asset_type);
        badges.appendChild(kind);
        if (asset.asset_type === "artifact") {
            const artifactBadge = style(document.createElement("div"), `padding:3px 6px;border-radius:999px;background:${THEME.bg3};border:1px solid ${THEME.line2};color:${THEME.fg1};font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;white-space:nowrap;`);
            artifactBadge.textContent = String(asset.artifact_kind || "other");
            badges.appendChild(artifactBadge);
        }
        const workflowFlag = embeddedWorkflowFlag(asset);
        if (workflowFlag !== null) {
            const workflowBadge = style(document.createElement("div"), `padding:3px 6px;border-radius:999px;background:${workflowFlag ? `${THEME.statusRunning}24` : `${THEME.statusIdle}1f`};border:1px solid ${workflowFlag ? `${THEME.statusRunning}5c` : `${THEME.statusIdle}4d`};color:${workflowFlag ? THEME.fg1 : THEME.fg2};font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;white-space:nowrap;`);
            workflowBadge.textContent = workflowFlag ? "Workflow" : "No Workflow";
            badges.appendChild(workflowBadge);
        }
        if (isTrashed(asset)) {
            badges.appendChild(galleryStatusPill("Trashed", "pending"));
        }
        if (assetIsMissing(asset)) {
            badges.appendChild(galleryStatusPill("Missing", "failed"));
        }
        // "idle", not "failed": the file is intact and exports normally - only this
        // browser has no decoder for it. A red badge would tell users their archive
        // master is broken.
        const proxyPill = proxyStatusPill(asset);
        if (proxyPill) badges.appendChild(proxyPill);
        titleRow.append(title, badges);
        const pathLine = style(document.createElement("div"), `color:${assetIsMissing(asset) ? THEME.statusFailed : THEME.fg2};font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        pathLine.textContent = asset.path || "-";
        attachCopyToElement(pathLine, { kind: "value", label: "Copy stored path", text: asset.path || "-" }, "stored path");

        const previewSurface = style(document.createElement("div"), `min-height:140px;border-radius:8px;border:1px solid ${CHROME.border};background:${CHROME.panelMuted};overflow:hidden;display:flex;align-items:center;justify-content:center;position:relative;`);
        const previewExtras = [];
        const projectDir = currentProjectDir();
        if (assetIsMissing(asset)) {
            const missingWrap = style(document.createElement("div"), `padding:18px;text-align:center;display:flex;flex-direction:column;gap:6px;align-items:center;`);
            const missingTitle = style(document.createElement("div"), `color:${THEME.statusFailed};font-size:11px;font-weight:700;`);
            missingTitle.textContent = "Missing Asset";
            const missingText = style(document.createElement("div"), `color:${THEME.fg1};font-size:10px;line-height:1.45;max-width:280px;`);
            missingText.textContent = "The source file is gone, but this asset entry still exists. Relink it to restore existing references, or delete the asset to remove it from the project.";
            missingWrap.append(missingTitle, missingText);
            previewSurface.appendChild(missingWrap);
        } else if (asset.asset_type === "image") {
            // Pin the surface so it cannot flex-shrink inside the height-bounded
            // detail grid cell; otherwise overflow:hidden clips the centered image
            // top/bottom and the preview stops respecting aspect ratio (it should
            // letterbox like the thumbnails). The video branch below does the same.
            // The height is fixed, not sized to the image: a surface that sizes to
            // its image collapses to min-height until the new one loads, and its
            // regrowth above the metadata lets scroll anchoring drift the pane on
            // every selection change.
            previewSurface.style.height = "220px";
            previewSurface.style.flex = "0 0 auto";
            applyThumbnailPlaceholder(previewSurface, asset);
            const img = style(document.createElement("img"), `max-width:100%;max-height:100%;width:auto;height:auto;object-fit:contain;display:block;`);
            img.alt = assetDisplayName(asset);
            state.liveMediaCleanup = configureDecodedImage(img, asset, { highPriority: true, placeholderSurface: previewSurface });
            previewSurface.appendChild(img);
        } else if (videoBlocked(asset)) {
            // Mirrors the Missing-asset block above: explain instead of rendering
            // a black <video> that will never show a frame. The still comes from
            // the server thumbnail, which ffmpeg produced from this same file.
            previewSurface.style.height = "220px";
            previewSurface.style.minHeight = "180px";
            previewSurface.style.flex = "0 0 auto";
            applyThumbnailPlaceholder(previewSurface, asset);
            const noPreviewWrap = style(document.createElement("div"), `padding:14px;text-align:center;display:flex;flex-direction:column;gap:6px;align-items:center;background:rgba(2,5,7,.72);border-radius:8px;`);
            const noPreviewTitle = style(document.createElement("div"), `color:${THEME.fg1};font-size:11px;font-weight:700;`);
            const blocked = galleryBlockedState(asset);
            noPreviewTitle.textContent = blocked.title;
            const noPreviewText = style(document.createElement("div"), `color:${THEME.fg2};font-size:10px;line-height:1.45;max-width:280px;`);
            noPreviewText.textContent = `${blocked.detail} The file is intact and exports normally.`;
            noPreviewWrap.append(noPreviewTitle, noPreviewText);
            const waited = proxyWaitText(asset);
            if (waited) {
                const waitedLine = style(document.createElement("div"), `color:${THEME.fg2};font-size:10px;`);
                waitedLine.textContent = waited;
                noPreviewWrap.appendChild(waitedLine);
            }
            const buildNow = proxyBuildNowButton(asset);
            if (buildNow) noPreviewWrap.appendChild(buildNow);
            previewSurface.appendChild(noPreviewWrap);
        } else if (asset.asset_type === "video") {
            previewSurface.style.height = "220px";
            previewSurface.style.minHeight = "180px";
            previewSurface.style.flex = "0 0 auto";
            previewSurface.style.alignItems = "stretch";
            previewSurface.style.justifyContent = "stretch";
            const video = style(document.createElement("video"), `width:100%;height:100%;max-width:100%;max-height:100%;object-fit:contain;display:block;background:#000;`);
            video.controls = true;
            video.preload = "metadata";
            video.playsInline = true;
            if (asset.has_thumbnail) video.poster = buildThumbnailUrl(projectDir, asset.asset_id);
            const blobHandle = loadGalleryMediaAsBlob(asset, video);
            previewSurface.appendChild(video);
            state.liveMedia = video;
        const scrubBar = mountMediaScrubBar(video);
            const scrubCleanup = scrubBar.cleanup;
            state.liveMediaCleanup = () => { scrubCleanup(); blobHandle.cleanup(); };
            previewExtras.push(scrubBar.el);
        } else if (asset.asset_type === "audio") {
            const audioWrap = style(document.createElement("div"), `width:100%;padding:16px;display:flex;flex-direction:column;gap:12px;align-items:stretch;box-sizing:border-box;`);
            const audioLabel = style(document.createElement("div"), `color:#9fb6c8;font-size:10px;text-transform:uppercase;letter-spacing:0.08em;`);
            audioLabel.textContent = "Audio Preview";
            const audio = style(document.createElement("audio"), `width:100%;display:block;`);
            audio.controls = true;
            audio.preload = "metadata";
            const blobHandle = loadGalleryMediaAsBlob(asset, audio);
            audioWrap.append(audioLabel, audio);
            previewSurface.appendChild(audioWrap);
            state.liveMedia = audio;
        const scrubBar = mountMediaScrubBar(audio);
            const scrubCleanup = scrubBar.cleanup;
            state.liveMediaCleanup = () => { scrubCleanup(); blobHandle.cleanup(); };
            previewExtras.push(scrubBar.el);
        } else if (asset.asset_type === "artifact") {
            const artifactWrap = style(document.createElement("div"), `width:100%;padding:16px;display:flex;flex-direction:column;gap:10px;align-items:flex-start;box-sizing:border-box;`);
            const artifactLabel = style(document.createElement("div"), `color:${THEME.fg1};font-size:10px;text-transform:uppercase;letter-spacing:0.08em;`);
            artifactLabel.textContent = "Artifact Metadata";
            const artifactIntro = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;line-height:1.5;max-width:340px;`);
            const textAsset = isTextArtifact(asset);
            artifactIntro.textContent = textAsset
                ? "A text file, read-only. Open it in Inspect to read it."
                : "Artifacts stay inspectable and searchable, but they do not render a media preview in the gallery.";
            const artifactSummary = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;width:100%;`);
            artifactSummary.appendChild(makeMetaCell("Kind", String(asset.artifact_kind || "other")));
            artifactSummary.appendChild(makeMetaCell("Ext", assetExtension(asset) ? `.${assetExtension(asset)}` : "-"));
            artifactSummary.appendChild(makeMetaCell("Size", formatBytes(asset.size_bytes)));
            artifactSummary.appendChild(makeMetaCell("Imported", formatDate(asset.imported_at)));
            artifactWrap.append(artifactLabel, artifactIntro, artifactSummary);
            if (textAsset && !assetIsMissing(asset)) {
                const headLabel = style(document.createElement("div"), `color:${THEME.fg1};font-size:10px;text-transform:uppercase;letter-spacing:0.08em;`);
                headLabel.textContent = "Opening Lines";
                // textContent only: markup in the file shows as characters.
                const head = style(document.createElement("div"), `width:100%;box-sizing:border-box;max-height:180px;overflow:auto;padding:8px 10px;border-radius:8px;background:#020507;border:1px solid #24323e;color:${CHROME.text};font:11px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text;`);
                head.dataset.sonderTextHead = "true";
                head.textContent = "Loading…";
                const openText = makeActionButton("subtle");
                openText.textContent = "Open in Inspect";
                openText.title = "Read the whole file in Inspect";
                openText.addEventListener("click", () => openInspectOverlay(asset));
                artifactWrap.append(headLabel, head, openText);
                void textAssetHead(asset).then((result) => {
                    if (result.error) {
                        head.textContent = "The opening lines could not be read.";
                        return;
                    }
                    head.textContent = result.text;
                    if (!result.text || result.more) {
                        const tail = style(document.createElement("span"), `color:${CHROME.textDim};font-style:italic;`);
                        tail.textContent = result.text ? "\n…" : "Empty file";
                        head.appendChild(tail);
                    }
                });
            }
            previewSurface.appendChild(artifactWrap);
        } else {
            const placeholder = style(document.createElement("div"), `color:#8ea0af;font-size:10px;`);
            placeholder.textContent = "Preview unavailable.";
            previewSurface.appendChild(placeholder);
        }

        const meta = style(document.createElement("div"), `display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;font-size:10px;color:#b9c3cb;`);
        const rows = asset.asset_type === "artifact"
            ? [
                ["Type", assetKindLabel(asset.asset_type)],
                ["Kind", String(asset.artifact_kind || "other")],
                ["Extension", assetExtension(asset) ? `.${assetExtension(asset)}` : "-"],
                ["Status", assetIsMissing(asset) ? "Missing" : "Available"],
                ["Folder", normalizeFolderName(asset.folder) || "Root"],
                ["Size", formatBytes(asset.size_bytes)],
                ["Source Workflow", workflowStatusLabel(asset)],
                ["Imported", formatDate(asset.imported_at)],
            ]
            : [
                ["Type", assetKindLabel(asset.asset_type)],
                ["Status", assetIsMissing(asset) ? "Missing" : "Available"],
                ["Folder", normalizeFolderName(asset.folder) || "Root"],
                ["Resolution", formatResolution(asset)],
                ["Size on disk", formatAssetSizeOnDisk(asset)],
                ["Duration", formatDuration(asset)],
                ["FPS", asset.fps ? String(asset.fps) : "-"],
                ["Sample Rate", asset.sample_rate ? `${asset.sample_rate} Hz` : "-"],
                ["Embedded Audio", asset.has_audio ? "Yes" : "No"],
                ["Source Workflow", workflowStatusLabel(asset)],
                ["Imported", formatDate(asset.imported_at)],
            ];
        if (isTrashed(asset)) {
            rows.push(["Trashed At", formatDate(asset.trashed_at)]);
            rows.push(["Restore To", normalizeFolderName(asset.trash_previous_folder) || "Root"]);
        }
        for (const [label, value] of rows) meta.appendChild(makeMetaCell(label, value));

        const detailSections = [titleRow, pathLine, previewSurface, ...previewExtras, meta];
        if (asset.asset_type === "artifact") {
            const artifactToggle = makeActionButton(state.artifactInspectorExpanded ? "active" : "subtle");
            artifactToggle.textContent = state.artifactInspectorExpanded ? "Collapse Metadata" : "Expand Metadata";
            artifactToggle.addEventListener("click", () => {
                state.artifactInspectorExpanded = !state.artifactInspectorExpanded;
                persistArtifactInspectorExpanded();
                renderDetail(asset);
            });
            detailSections.push(artifactToggle);
            if (state.artifactInspectorExpanded) {
                detailSections.push(renderDetailMetadataSlot(asset));
            }
        } else {
            detailSections.push(renderDetailMetadataSlot(asset));
        }
        if (isTrashed(asset)) {
            const trashedNote = style(document.createElement("div"), `padding:8px;border-radius:6px;background:${THEME.bg2};border:1px solid ${THEME.statusPending}55;color:${THEME.fg1};font-size:10px;line-height:1.45;`);
            trashedNote.textContent = "Trashed assets stay out of the normal gallery but keep their references recoverable until they are permanently deleted.";
            const trashActions = style(document.createElement("div"), `display:flex;flex-wrap:wrap;gap:6px;align-items:center;`);
            const restoreBtn = makeActionButton();
            restoreBtn.textContent = "Restore";
            setActionButtonVariant(restoreBtn, "success");
            restoreBtn.disabled = !options.onRestoreAsset;
            restoreBtn.addEventListener("click", async () => {
                await handleAssetRestore(asset);
            });
            trashActions.appendChild(restoreBtn);

            const permanentBtn = makeActionButton();
            permanentBtn.textContent = "Delete Permanently";
            setActionButtonVariant(permanentBtn, "danger");
            permanentBtn.disabled = !options.onPermanentDeleteAsset;
            permanentBtn.addEventListener("click", async () => {
                await handleAssetPermanentDelete(asset);
            });
            trashActions.appendChild(permanentBtn);
            detailSections.push(trashedNote, trashActions);
        } else {
            const form = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;`);
            const nameLabel = makeSectionTitle("Display Name");
            const nameInput = style(document.createElement("input"), inputChromeCss());
            nameInput.value = asset.name || "";
            const renameHint = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;line-height:1.35;`);
            renameHint.textContent = "This only changes the display name. The file path and extension on disk stay unchanged.";
            const folderLabel = makeSectionTitle("Folder");
            const folderInput = style(document.createElement("input"), inputChromeCss());
            folderInput.value = normalizeFolderName(asset.folder);
            folderInput.placeholder = "Root";
            folderInput.setAttribute("list", folderListId);
            const saveBtn = makeActionButton();
            saveBtn.textContent = "Save Metadata";
            const actionRow = style(document.createElement("div"), `display:flex;flex-wrap:wrap;gap:6px;align-items:center;`);
            saveBtn.addEventListener("click", async () => {
                try {
                    setBusyButton(saveBtn, true, "Saving...", "Save Metadata");
                    await applyAssetUpdate(asset, { name: nameInput.value, folder: folderInput.value });
                } catch (error) {
                    console.warn("[Sonder] Failed to save asset metadata:", error);
                } finally {
                    setBusyButton(saveBtn, false, "Saving...", "Save Metadata");
                }
            });
            actionRow.appendChild(saveBtn);

            const replaceBtn = makeActionButton();
            replaceBtn.textContent = assetIsMissing(asset) ? "Relink" : "Replace File";
            setActionButtonVariant(replaceBtn, "subtle");
            replaceBtn.addEventListener("click", async () => {
                await beginAssetReplace(asset);
            });
            actionRow.appendChild(replaceBtn);

            const deleteBtn = makeActionButton();
            deleteBtn.textContent = "Move to Trash";
            setActionButtonVariant(deleteBtn, "danger");
            deleteBtn.addEventListener("click", async () => {
                await handleAssetDelete(asset);
            });
            actionRow.appendChild(deleteBtn);

            form.append(nameLabel, nameInput, renameHint, folderLabel, folderInput, actionRow);
            detailSections.push(form);
        }

        detailPane.append(...detailSections);
        holdDetailScrollWhileLoading(asset, heldScrollTop);
        queueResize();
    }

    // A selection whose details are still loading shows a short metadata slot, which
    // clamps the pane's scrollTop; the metadata then arrives under a scroll position the
    // user never chose. Reserve the room the old position needs until the slot rebuilds.
    function holdDetailScrollWhileLoading(asset, scrollTop) {
        const slot = state.detailMetadataRefresh?.slot;
        if (!slot || scrollTop <= 0 || assetDetail(asset).status !== "loading") return;
        const deficit = scrollTop + detailPane.clientHeight - detailPane.scrollHeight;
        if (deficit > 0) slot.style.minHeight = `${slot.offsetHeight + deficit}px`;
        detailPane.scrollTop = scrollTop;
    }

    async function promptCreateFolder(parentFolder = "") {
        const promptLabel = parentFolder ? `New folder name under "${parentFolder}":` : "New folder name:";
        const folderName = prompt(promptLabel);
        if (folderName === null || !folderName.trim()) return;
        const normalized = normalizeFolderName(parentFolder ? `${parentFolder}/${folderName.trim()}` : folderName.trim());
        if (!normalized) return;
        try {
            const nextFolders = options.onCreateFolder
                ? await enqueueAssetWrite(() => options.onCreateFolder(normalized)) : undefined;
            if (Array.isArray(nextFolders)) {
                data.folders = nextFolders.map(normalizeFolderName).filter(Boolean);
            } else if (!data.folders.includes(normalized)) {
                data.folders = [...data.folders, normalized].sort(compareStrings);
            }
            updateFolderOptions();
            render();
        } catch (error) {
            reportAssetWriteFailure(error, "Failed to create folder.");
        }
    }

    async function handleAssetRename(asset) {
        const nextName = prompt("Display name:", asset.name || assetDisplayName(asset));
        if (nextName === null) return;
        await applyAssetUpdate(asset, { name: nextName.trim() });
    }

    function showFolderPicker(event, currentFolder, onSelect) {
        const folders = ["", ...data.folders.filter(Boolean)];
        const items = folders.map((folder) => ({
            label: folder || "Root",
            action: () => onSelect(normalizeFolderName(folder)),
            disabled: normalizeFolderName(folder) === normalizeFolderName(currentFolder),
        }));
        items.push({ type: "separator" });
        items.push({
            label: "New Folder...",
            action: async () => {
                const name = prompt("New folder name:");
                if (!name) return;
                const normalized = normalizeFolderName(name);
                if (normalized) onSelect(normalized);
            },
        });
        const rect = event?.currentTarget?.getBoundingClientRect?.();
        const x = rect ? rect.left : (event?.clientX ?? 100);
        const y = rect ? rect.bottom + 2 : (event?.clientY ?? 100);
        showContextMenu(x, y, items);
    }

    async function handleAssetMoveToFolder(asset, event) {
        showFolderPicker(event, asset.folder, async (folder) => {
            await applyAssetUpdate(asset, { folder });
        });
    }

    async function beginAssetReplace(asset) {
        if (!asset?.asset_id || !options.onReplaceAsset) return;
        state.replaceAssetId = asset.asset_id;
        replaceInput.value = "";
        replaceInput.click();
    }

    async function handleAssetDelete(asset, { onPainted = null, onUnpainted = null } = {}) {
        if (!asset || asset.external) return false;
        // The fullscreen host owns diagnostics. Dormant hosts omit this hook.
        const run = (diagnostics) => handleAssetDeleteWithinGesture(asset, diagnostics,
            { onPainted, onUnpainted });
        return options.withMutationGesture
            ? options.withMutationGesture("asset_trash", run) : run(null);
    }

    async function handleAssetDeleteWithinGesture(asset, diagnostics, { onPainted = null, onUnpainted = null } = {}) {
        if (!asset?.asset_id || !options.onDeleteAsset) return false;
        const assetId = asset.asset_id;
        return await trashAssetsWithinGesture([shownAsset(assetId) || asset], {
            send: (force) => options.onDeleteAsset(assetId, force, diagnostics),
            done: "Moved to Trash",
            failureMessage: "Failed to move asset to Trash.",
            onPainted,
            onUnpainted,
        });
    }

    async function handleOverlayAssetDelete(asset) {
        if (!asset || asset.external || state.overlayState.compareMode) return false;
        // Another Inspect may be open by the time the trash paints: not its to move.
        const session = state.overlaySession;
        // The Inspect view moves on when the asset leaves the list, not when
        // the save returns -- and back, if the trash is undone while it still
        // shows where it moved to.
        let advancedTo = null;
        const comeBack = () => {
            const overlay = state.overlayState;
            if (!advancedTo || !overlay.open || state.overlaySession !== session || overlay.assetId !== advancedTo) return;
            overlay.assetId = asset.asset_id;
            // Compare may have been opened meanwhile: its sides are the user's.
            if (!overlay.compareMode) overlay.compareLeftAssetId = asset.asset_id;
            resetOverlayTransform();
            renderInspectOverlay();
        };
        const advance = () => {
            if (state.overlaySession !== session) return;
            const nextAsset = selectedAsset();
            if (nextAsset && !isTrashed(nextAsset)) {
                state.overlayState.assetId = nextAsset.asset_id;
                state.overlayState.compareLeftAssetId = nextAsset.asset_id;
                state.overlayState.compareMode = false;
                state.overlayState.showWaveform = false;
                resetOverlayTransform();
                renderInspectOverlay();
                advancedTo = nextAsset.asset_id;
            } else {
                closeInspectOverlay();
            }
        };
        return await handleAssetDelete(asset, { onPainted: advance, onUnpainted: comeBack });
    }

    async function promptRenameFolder(folderName) {
        if (!folderName || !options.onRenameFolder) return;
        const leafName = normalizeFolderName(folderName).split("/").pop() || folderName;
        const nextLeaf = prompt("Rename folder:", leafName);
        if (nextLeaf === null || !nextLeaf.trim()) return;
        const parentParts = normalizeFolderName(folderName).split("/").slice(0, -1);
        const nextFolder = normalizeFolderName([...parentParts, nextLeaf.trim()].join("/"));
        if (!nextFolder || nextFolder === normalizeFolderName(folderName)) return;
        try {
            const payload = await enqueueAssetWrite(() => options.onRenameFolder(folderName, nextFolder));
            renameFolderLocally(folderName, nextFolder, Array.isArray(payload) ? payload : payload?.folders);
            // The assets the rename moved on the server, another window's included
            // (write pipeline Phase 5): the host adopted this write, so no read follows.
            foldCommittedPlacements(payload?.assets);
            render();
        } catch (error) {
            reportAssetWriteFailure(error, error?.status === 409 && error?.message
                ? error.message : "Failed to rename folder.");
        }
    }

    async function handleFolderDelete(folderName) {
        // The fullscreen host owns diagnostics. Dormant hosts omit this hook.
        const run = (diagnostics) => handleFolderDeleteWithinGesture(folderName, diagnostics);
        return options.withMutationGesture
            ? options.withMutationGesture("asset_folder_delete", run) : run(null);
    }

    /** The folder's untrashed assets as the server acknowledged them: what a
     *  folder delete is about to trash, once every write ahead of it settled. */
    function acknowledgedFolderAssetIds(folderName) {
        return data.assets.filter((entry) => {
            const acknowledged = acknowledgedAsset(entry.asset_id);
            return acknowledged && !isTrashed(acknowledged)
                && folderContainsPath(folderName, acknowledged.folder || "");
        }).map((entry) => entry.asset_id);
    }

    async function handleFolderDeleteWithinGesture(folderName, diagnostics) {
        if (!folderName || !options.onDeleteFolder) return;
        try {
            let containedAssets = folderAssetsRecursive(folderName).filter((asset) => !isTrashed(asset));
            let confirmedIds = containedAssets.map((asset) => asset.asset_id);
            let force = false;
            const protectedDecision = containedAssets.length > 0
                ? await resolveTrashForceDecision(containedAssets, { folderName })
                : false;
            if (protectedDecision === null) return;
            if (protectedDecision === true) {
                force = true;
            } else {
                const message = containedAssets.length > 0
                    ? `Move folder "${folderName}" and its ${containedAssets.length} asset(s) to Trash? You can restore the assets later from Trash.`
                    : `Delete empty folder "${folderName}"?`;
                if (!confirm(message)) return;
            }

            // The server trashes only the assets this dialog confirmed; a different
            // set is refused with the current one, which gets one fresh confirmation.
            let result = null;
            let reasked = false;
            for (;;) {
                const round = reasked;
                try {
                    result = await enqueueAssetWrite(() => {
                        if (!round && !withinConfirmedSet(acknowledgedFolderAssetIds(folderName), confirmedIds)) {
                            throw skippedAssetWrite("The folder changed before it was moved to Trash, so nothing was moved.");
                        }
                        return options.onDeleteFolder(folderName, force, diagnostics, confirmedIds);
                    });
                } catch (error) {
                    const current = changedConfirmedSet(error);
                    if (current === null) throw error;
                    if (reasked) throw skippedAssetWrite("The folder changed again, so nothing was moved.");
                    reasked = true;
                    // Never empty: the refusal names an asset the user did not confirm.
                    const message = `The folder gained assets since you confirmed: it now holds ${current.length} asset(s). Move folder "${folderName}" and its ${current.length} asset(s) to Trash?`;
                    if (!confirm(message)) {
                        void options.onRequestAssetListRefresh?.({ reason: "confirmed_set_changed" });
                        return;
                    }
                    confirmedIds = current;
                    containedAssets = current.map((assetId) => shownAsset(assetId)).filter(Boolean);
                    // Usage and favorites are re-checked for the new set.
                    force = false;
                    continue;
                }
                if (result?.status !== "conflict") break;
                const decision = confirmTrashProtection(containedAssets, result, { folderName });
                if (decision !== true) return;
                if (force) throw new Error(result?.error || "Folder trash still reported a conflict.");
                force = true;
            }

            const trashedIds = Array.isArray(result?.trashed_asset_ids) ? result.trashed_asset_ids : confirmedIds;
            for (const assetId of trashedIds) {
                const asset = shownAsset(assetId);
                if (!asset) continue;
                updateAsset({
                    ...asset,
                    folder: "",
                    trashed_at: new Date().toISOString(),
                    trash_previous_folder: asset.trash_previous_folder || normalizeFolderName(asset.folder),
                });
            }
            removeFolderLocally(folderName);
            clearUsageView();
            render();
        } catch (error) {
            if (writeErrorCode(error) === "folder_not_found") {
                notifyWarning("This folder no longer exists. Reloading the asset list.",
                    { source: "gallery-folder-delete" });
                void options.onRequestAssetListRefresh?.({ reason: "folder_not_found" });
                return;
            }
            if (error?.code === "asset_write_skipped") {
                reportAssetWriteFailure(error, "Failed to move folder to Trash.");
                return;
            }
            console.warn("[Sonder] Failed to trash folder:", error);
            notifyError(error?.message || "Failed to move folder to Trash.");
        }
    }

    function backgroundContextMenuItems() {
        return [
            { label: "Create Folder", action: async () => await promptCreateFolder() },
            { label: "Import Files", action: () => fileInput.click() },
            { label: "Refresh", action: async () => await runExplicitRefresh() },
        ];
    }

    function folderContextMenuItems(folderName) {
        const normalized = normalizeFolderName(folderName);
        if (normalized === TRASH_FOLDER_COLLAPSE_KEY) {
            const trashCount = trashedAssets().length;
            // Empty Trash empties all of Trash, including what the filter hides.
            const allTrashCount = allTrashedAssetIds().length;
            const emptyLabel = allTrashCount > trashCount
                ? `Empty Trash (${allTrashCount}, ${allTrashCount - trashCount} hidden by the filter)`
                : "Empty Trash";
            return [
                { label: isFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY) ? "Expand Trash" : "Collapse Trash", action: () => toggleFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY) },
                { type: "separator" },
                { label: `Restore All (${trashCount})`, disabled: !trashCount || !options.onBulkRestoreAssets, action: async () => await handleBulkRestore(trashedAssets().map((asset) => asset.asset_id)) },
                { label: emptyLabel, disabled: !allTrashCount || !options.onEmptyTrash, danger: true, action: async () => await handleEmptyTrash() },
            ];
        }
        if (!normalized) {
            return [
                { label: isFolderCollapsed("") ? "Expand Root" : "Collapse Root", action: () => toggleFolderCollapsed("") },
                { type: "separator" },
                ...backgroundContextMenuItems(),
            ];
        }
        return [
            { label: isFolderCollapsed(normalized) ? "Expand Folder" : "Collapse Folder", action: () => toggleFolderCollapsed(normalized) },
            { label: "Create Subfolder", action: async () => await promptCreateFolder(normalized) },
            { type: "separator" },
            { label: "Rename Folder", disabled: !options.onRenameFolder, action: async () => await promptRenameFolder(normalized) },
            { label: "Delete Folder", disabled: !options.onDeleteFolder, action: async () => await handleFolderDelete(normalized) },
        ];
    }

    // A video's proxy gestures: Create Proxy while it plays its original, Build Proxy
    // Now while it can't play here, Rebuild/Remove Proxy once it has one.
    function proxyMenuItems(asset) {
        if (asset?.asset_type !== "video" || assetIsMissing(asset)) return [];
        const disabled = !options.onProxyAction;
        const run = (action) => async () => {
            selectAsset(asset.asset_id, { focusList: true });
            await options.onProxyAction?.(action, [asset.asset_id]);
        };
        const source = galleryVideoSource(asset);
        if (source.variant === "proxy") {
            return [
                { type: "separator" },
                { label: "Rebuild Proxy", disabled, action: run("rebuild") },
                { label: "Remove Proxy", disabled, action: run("remove") },
            ];
        }
        if (source.variant === "blocked") {
            const building = galleryBlockedState(asset).state === "building";
            return [
                { type: "separator" },
                { label: building ? "Building Proxy…" : "Build Proxy Now", disabled: disabled || building, action: run("now") },
            ];
        }
        return [{ type: "separator" }, { label: "Create Proxy", disabled, action: run("create") }];
    }

    // Multi-select: one entry that queues proxies for every selected video without one.
    function proxyBulkMenuItems(selectionAssets) {
        const ids = selectionAssets
            .filter((entry) => entry.asset_type === "video" && !assetIsMissing(entry)
                && galleryVideoSource(entry).variant !== "proxy")
            .map((entry) => entry.asset_id);
        if (!ids.length) return [];
        return [{
            label: `Create Proxies for ${ids.length} video${ids.length === 1 ? "" : "s"}`,
            disabled: !options.onProxyAction,
            action: async () => await options.onProxyAction?.("create", ids),
        }];
    }

    function assetContextMenuItems(asset) {
        const selectedIds = selectedAssetIdsList();
        if (selectedIds.length > 1 && state.selectedAssetIds.has(asset.asset_id)) {
            const selectionAssets = data.assets.filter((entry) => selectedIds.includes(entry.asset_id));
            const activeIds = selectionAssets.filter((entry) => !isTrashed(entry)).map((entry) => entry.asset_id);
            const trashedIds = selectionAssets.filter((entry) => isTrashed(entry)).map((entry) => entry.asset_id);
            return [
                ...(activeIds.length ? [{
                    label: `Move ${activeIds.length} asset${activeIds.length === 1 ? "" : "s"} to folder...`,
                    disabled: !options.onBulkMoveAssets,
                    action: async () => await handleBulkMove(activeIds),
                }] : []),
                ...proxyBulkMenuItems(selectionAssets.filter((entry) => !isTrashed(entry))),
                ...(activeIds.length ? [{
                    label: `Trash ${activeIds.length} asset${activeIds.length === 1 ? "" : "s"}`,
                    disabled: !options.onBulkDeleteAssets,
                    danger: true,
                    action: async () => await handleBulkDelete(activeIds),
                }] : []),
                ...((activeIds.length && trashedIds.length) ? [{ type: "separator" }] : []),
                ...(trashedIds.length ? [{
                    label: `Restore ${trashedIds.length} asset${trashedIds.length === 1 ? "" : "s"}`,
                    disabled: !options.onBulkRestoreAssets,
                    action: async () => await handleBulkRestore(trashedIds),
                }] : []),
                ...(trashedIds.length ? [{
                    label: `Delete ${trashedIds.length} permanently`,
                    disabled: !options.onBulkPermanentDeleteAssets,
                    danger: true,
                    action: async () => await handleBulkPermanentDelete(trashedIds),
                }] : []),
            ];
        }

        if (isTrashed(asset)) {
            return [
                {
                    label: asset.favorite ? "Remove from Favorites" : "Add to Favorites",
                    disabled: !options.onUpdateAsset,
                    action: async () => {
                        selectAsset(asset.asset_id, { focusList: true });
                        await handleToggleFavorite(asset);
                    },
                },
                { type: "separator" },
                {
                    label: "Restore",
                    disabled: !options.onRestoreAsset,
                    action: async () => {
                        selectAsset(asset.asset_id, { focusList: true });
                        await handleAssetRestore(asset);
                    },
                },
                {
                    label: "Delete Permanently",
                    disabled: !options.onPermanentDeleteAsset,
                    danger: true,
                    action: async () => {
                        selectAsset(asset.asset_id, { focusList: true });
                        await handleAssetPermanentDelete(asset);
                    },
                },
            ];
        }

        return [
            {
                label: "Inspect Asset",
                action: () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    openInspectOverlay(asset);
                },
            },
            {
                label: asset.favorite ? "Remove from Favorites" : "Add to Favorites",
                disabled: !options.onUpdateAsset,
                action: async () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    await handleToggleFavorite(asset);
                },
            },
            {
                label: "Open Source Workflow",
                disabled: sourceWorkflowMenuDisabled(options, asset),
                action: async () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    await options.onOpenSourceWorkflow?.(asset);
                },
            },
            ...((asset.width || 0) > 0 && (asset.height || 0) > 0 ? [
                {
                    label: "Set Scene Aspect Ratio",
                    disabled: !options.onSetSceneAspectRatio,
                    action: () => {
                        selectAsset(asset.asset_id, { focusList: true });
                        options.onSetSceneAspectRatio?.(asset.width, asset.height);
                    },
                },
            ] : []),
            { type: "separator" },
            {
                label: "Rename",
                action: async () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    await handleAssetRename(asset);
                },
            },
            {
                label: "Move to Folder...",
                action: async () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    await handleAssetMoveToFolder(asset);
                },
            },
            {
                label: "Where Used...",
                disabled: !options.onGetAssetUsages,
                action: async () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    await openUsageView(asset);
                },
            },
            {
                label: assetIsMissing(asset) ? "Relink..." : "Replace File...",
                disabled: !options.onReplaceAsset,
                action: async () => {
                    selectAsset(asset.asset_id, { focusList: true });
                    await beginAssetReplace(asset);
                },
            },
            ...proxyMenuItems(asset),
            { type: "separator" },
            { label: "Move to Trash", disabled: !options.onDeleteAsset, danger: true, action: async () => await handleAssetDelete(asset) },
        ];
    }

    function renderFolderHeader(folderName, assetCount) {
        const normalized = normalizeFolderName(folderName);
        const collapsed = isFolderCollapsed(normalized);
        const stickyCss = state.stickyFolderHeaders ? "position:sticky;top:0;z-index:3;" : "";
        const header = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;padding:5px 8px;border-radius:6px;background:${normalized ? THEME.bg2 : THEME.bg1};color:${THEME.fg1};font-size:10px;font-weight:600;border:1px solid transparent;${stickyCss}`);
        header.dataset.folderDrop = normalized;
        header.dataset.folderHeader = normalized || "__root__";
        header.title = state.manageMode
            ? (normalized ? "Drop selected assets here to move them into this folder." : "Drop selected assets here to move them to Root.")
            : (normalized ? "Drop files here to import into this folder." : "Root folder");

        const left = style(document.createElement("div"), `display:flex;align-items:center;gap:6px;min-width:0;`);
        const toggle = style(document.createElement("button"), `width:18px;height:18px;border-radius:4px;border:1px solid ${THEME.line2};background:${THEME.bg2};color:${THEME.fg1};cursor:pointer;font-size:10px;line-height:1;padding:0;flex:0 0 auto;`);
        toggle.type = "button";
        toggle.textContent = collapsed ? ">" : "v";
        toggle.title = collapsed ? `Expand ${normalized || "root"}` : `Collapse ${normalized || "root"}`;
        toggle.addEventListener("click", (event) => {
            event.preventDefault();
            event.stopPropagation();
            toggleFolderCollapsed(normalized);
        });
        left.appendChild(toggle);

        const label = style(document.createElement("div"), `overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:${normalized ? "pointer" : "default"};`);
        label.textContent = normalized || "Root";
        label.style.cursor = "pointer";
        label.addEventListener("click", (event) => {
            event.preventDefault();
            toggleFolderCollapsed(normalized);
        });
        left.appendChild(label);

        const count = style(document.createElement("div"), `color:${THEME.fg2};font-size:10px;flex:0 0 auto;`);
        count.textContent = String(assetCount);
        header.append(left, count);
        header.addEventListener("contextmenu", (event) => {
            if (event.target.closest("input, textarea, button, select, option")) return;
            event.preventDefault();
            event.stopPropagation();
            showContextMenu(event.clientX, event.clientY, folderContextMenuItems(normalized));
        });
        header.addEventListener("dragover", (event) => {
            if (!options.onBulkMoveAssets || !dataTransferHasType(event.dataTransfer, "application/x-sonder-asset-move")) return;
            event.preventDefault();
            event.stopPropagation();
            event.dataTransfer.dropEffect = "move";
            root.style.outline = "none";
            setDropFolderHighlight(normalized);
        });
        header.addEventListener("dragleave", (event) => {
            if (event.currentTarget !== event.target) return;
            if (state.dropFolder === normalized) clearDropFolderHighlight();
        });
        header.addEventListener("drop", async (event) => {
            if (!options.onBulkMoveAssets || !dataTransferHasType(event.dataTransfer, "application/x-sonder-asset-move")) return;
            event.preventDefault();
            event.stopPropagation();
            root.style.outline = "none";
            clearDropFolderHighlight();
            hideContextMenu();
            try {
                const rawPayload = event.dataTransfer.getData("application/x-sonder-asset-move");
                const payload = rawPayload ? JSON.parse(rawPayload) : {};
                const assetIds = Array.isArray(payload?.assetIds) ? payload.assetIds : [];
                const primaryAssetId = typeof payload?.primaryAssetId === "string" ? payload.primaryAssetId : (assetIds[assetIds.length - 1] || "");
                if (!assetIds.length) return;
                // The dropped selection stays selected.
                await moveAssetsToFolder(assetIds, normalized,
                    { afterPaint: () => applySelectionState(assetIds, primaryAssetId) });
            } catch (error) {
                console.warn("[Sonder] Failed to drop-move assets:", error);
                notifyError("Failed to move selected assets.");
            }
        });
        return header;
    }

    function renderTrashFolderHeader(assetCount) {
        const collapsed = isFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY);
        const stickyCss = state.stickyFolderHeaders ? "position:sticky;top:0;z-index:3;" : "";
        const header = style(document.createElement("div"), `display:flex;align-items:center;justify-content:space-between;gap:8px;padding:5px 8px;border-radius:6px;background:${THEME.bg2};color:${THEME.fg1};font-size:10px;font-weight:600;border:1px solid ${THEME.statusPending}55;${stickyCss}`);
        header.dataset.folderHeader = TRASH_FOLDER_COLLAPSE_KEY;

        const left = style(document.createElement("div"), `display:flex;align-items:center;gap:6px;min-width:0;`);
        const toggle = style(document.createElement("button"), `width:18px;height:18px;border-radius:4px;border:1px solid ${THEME.statusPending}55;background:${THEME.bg3};color:${THEME.fg1};cursor:pointer;font-size:10px;line-height:1;padding:0;flex:0 0 auto;`);
        toggle.type = "button";
        toggle.textContent = collapsed ? ">" : "v";
        toggle.addEventListener("click", (event) => {
            event.preventDefault();
            event.stopPropagation();
            toggleFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY);
        });
        const label = style(document.createElement("div"), `overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer;`);
        label.textContent = "Trash";
        label.addEventListener("click", (event) => {
            event.preventDefault();
            toggleFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY);
        });
        left.append(toggle, label);

        const count = style(document.createElement("div"), `color:${THEME.statusPending};font-size:10px;flex:0 0 auto;`);
        count.textContent = String(assetCount);
        header.append(left, count);
        header.addEventListener("contextmenu", (event) => {
            event.preventDefault();
            event.stopPropagation();
            showContextMenu(event.clientX, event.clientY, folderContextMenuItems(TRASH_FOLDER_COLLAPSE_KEY));
        });
        return header;
    }

    async function handleFileInputChange() {
        const files = Array.from(fileInput.files || []);
        if (!files.length) return;
        try {
            await options.onImportFiles?.(files, "");
            await options.onRefresh?.();
        } finally {
            fileInput.value = "";
        }
    }

    async function handleReplaceInputChange() {
        const file = replaceInput.files?.[0];
        const assetId = state.replaceAssetId;
        state.replaceAssetId = "";
        if (!file || !assetId || !options.onReplaceAsset) {
            replaceInput.value = "";
            return;
        }
        try {
            await options.onReplaceAsset(assetId, file);
            clearUsageView();
            await options.onRefresh?.();
        } catch (error) {
            console.warn("[Sonder] Failed to replace asset:", error);
        } finally {
            replaceInput.value = "";
        }
    }

    function renderTabs() {
        tabsRow.innerHTML = "";
        const activeAssets = data.assets.filter((asset) => !isTrashed(asset));
        const counts = {
            all: activeAssets.length,
            video: activeAssets.filter((asset) => asset.asset_type === "video").length,
            image: activeAssets.filter((asset) => asset.asset_type === "image").length,
            audio: activeAssets.filter((asset) => asset.asset_type === "audio").length,
            artifact: activeAssets.filter((asset) => asset.asset_type === "artifact").length,
        };
        for (const { value: type, label } of TAB_OPTIONS) {
            const isActive = state.type === type;
            const tab = setActionButtonVariant(document.createElement("button"), isActive ? "active" : "subtle", "padding:5px 8px;font-size:10px;");
            tab.textContent = `${label} (${counts[type] ?? 0})`;
            tab.addEventListener("click", () => {
                if (state.type === type) return;
                state.type = type;
                state.allowAutoFocus = true;
                persistActiveTab();
            });
            tabsRow.appendChild(tab);
        }
    }

    function assetRowGridColumns(thumbConfig) {
        const base = `${thumbConfig.thumbWidth}px minmax(0,1fr)`;
        return state.manageMode ? `24px ${base}` : base;
    }

    function makeFavoriteButton(asset, { row = false, overlay = false } = {}) {
        const favorite = !!asset?.favorite;
        const btn = style(document.createElement("button"), row ? `
            width:18px;
            height:18px;
            border-radius:5px;
            border:1px solid ${favorite ? `${FAVORITE_STAR_COLOR}aa` : CHROME.border};
            background:${favorite ? `${FAVORITE_STAR_COLOR}24` : CHROME.panelRaised};
            color:${favorite ? FAVORITE_STAR_COLOR : CHROME.textDim};
            cursor:${options.onUpdateAsset ? "pointer" : "default"};
            font-size:12px;
            line-height:1;
            padding:0;
            align-items:center;
            justify-content:center;
            flex:0 0 auto;
        ` : `
            width:22px;
            height:22px;
            border-radius:5px;
            border:1px solid ${favorite ? `${FAVORITE_STAR_COLOR}aa` : CHROME.border};
            background:${favorite ? `${FAVORITE_STAR_COLOR}24` : CHROME.panelRaised};
            color:${favorite ? FAVORITE_STAR_COLOR : CHROME.textDim};
            cursor:${options.onUpdateAsset ? "pointer" : "default"};
            font-size:14px;
            line-height:1;
            padding:0;
            align-self:center;
        `);
        btn.type = "button";
        if (row) {
            btn.className = "sonder-gallery-row-favorite";
            btn.dataset.favorite = favorite ? "true" : "false";
        }
        btn.textContent = favorite ? "★" : "☆";
        btn.title = favorite ? "Remove from Favorites (S)" : "Add to Favorites (S)";
        btn.setAttribute("aria-label", btn.title);
        btn.setAttribute("aria-pressed", favorite ? "true" : "false");
        btn.disabled = !options.onUpdateAsset;
        btn.addEventListener("click", async (event) => {
            event.preventDefault();
            event.stopPropagation();
            // Inspect's toolbar star: the view may just have moved on under it.
            if (overlay && overlayPlaceJustReplaced("single", event.timeStamp)) return;
            selectAsset(asset.asset_id, { focusList: true });
            await handleToggleFavorite(asset);
        });
        return btn;
    }

    function makeCurrentSceneMarker(asset) {
        if (!assetInCurrentScene(asset)) return null;
        const marker = style(document.createElement("span"), `
            flex:0 0 auto;
            padding:1px 5px;
            border-radius:999px;
            border:1px solid ${CHROME.accentBorder};
            background:${CHROME.accentSoft};
            color:${CHROME.text};
            font-size:8px;
            font-weight:700;
            text-transform:uppercase;
            line-height:1.5;
        `);
        marker.textContent = "Scene";
        marker.title = "Referenced by the current scene";
        return marker;
    }

    function renderAssetText(asset, thumbConfig, { trashed = false, missing = false } = {}) {
        const text = style(document.createElement("div"), `min-width:0;display:flex;flex-direction:column;gap:3px;justify-content:center;`);
        const nameRow = style(document.createElement("div"), `display:flex;align-items:center;gap:6px;min-width:0;`);
        const name = style(document.createElement("div"), `color:${trashed ? THEME.fg1 : THEME.fg0};font-size:${thumbConfig.nameFont}px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:1 1 auto;`);
        name.textContent = assetDisplayName(asset);
        if (missing) name.style.color = THEME.statusFailed;
        nameRow.appendChild(name);
        const sceneMarker = makeCurrentSceneMarker(asset);
        if (sceneMarker) nameRow.appendChild(sceneMarker);
        nameRow.appendChild(makeFavoriteButton(asset, { row: true }));

        const meta = style(document.createElement("div"), `color:${THEME.fg2};font-size:${thumbConfig.metaFont}px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        const workflowMeta = workflowStatusMeta(asset);
        if (trashed) {
            meta.textContent = `trashed | ${assetKindLabel(asset.asset_type).toLowerCase()} | ${formatDate(asset.trashed_at)}${workflowMeta ? ` | ${workflowMeta}` : ""}`;
        } else {
            let metaLabel = asset.asset_type === "artifact"
                ? `${missing ? "missing | " : ""}${assetKindLabel(asset.asset_type).toLowerCase()} | ${String(asset.artifact_kind || "other")} | ${assetExtension(asset) ? `.${assetExtension(asset)}` : "no ext"}`
                : `${missing ? "missing | " : ""}${assetKindLabel(asset.asset_type).toLowerCase()} | ${formatResolution(asset)} | ${formatDuration(asset)}`;
            if (workflowMeta) metaLabel += ` | ${workflowMeta}`;
            meta.textContent = metaLabel;
        }
        text.append(nameRow, meta);
        return text;
    }

    // Paints the Scene badge and scope membership from the live set. Callers
    // are render() and the additive insert, whose setData clears the
    // painted-scene stamp first; a new caller must do one or the other (see
    // paintedSceneAssetIds).
    function renderActiveAssetRow(asset, visibleAssets, thumbConfig) {
        const isSelected = state.selectedAssetIds.has(asset.asset_id);
        const isPrimary = state.selectedAssetId === asset.asset_id;
        const isFocused = state.focusedAssetId === asset.asset_id;
        const isMissing = assetIsMissing(asset);
        const borderColor = isSelected
            ? (isMissing ? THEME.statusFailed : (isPrimary ? CHROME.accentHi : CHROME.accentBorder))
            : (isMissing ? `${THEME.statusFailed}66` : (isFocused ? THEME.fg2 : CHROME.borderSoft));
        const background = isSelected
            ? (isMissing ? `${THEME.statusFailed}22` : CHROME.accentSoft)
            : (isMissing ? `${THEME.statusFailed}18` : (isFocused ? CHROME.galleryItemHover : CHROME.galleryItem));
        const focusRing = isPrimary
            ? `box-shadow:inset 0 0 0 1px ${THEME.accent}73;`
            : (isFocused ? `box-shadow:inset 0 0 0 1px ${THEME.accent}40;` : "");
        const row = style(document.createElement("div"), `display:grid;grid-template-columns:${assetRowGridColumns(thumbConfig)};gap:${thumbConfig.gap}px;padding:${thumbConfig.padding}px;border-radius:6px;border:1px solid ${borderColor};background:${background};cursor:pointer;${focusRing}`);
        row.dataset.assetRow = asset.asset_id;
        row.dataset.rowFocused = isFocused ? "true" : "false";
        row.draggable = state.manageMode ? !!options.onBulkMoveAssets : true;
        row.title = assetRowDragHint(asset, { manageMode: state.manageMode, dropTarget: options.dropTarget });
        bindRowActivation(row, asset, visibleAssets);
        row.addEventListener("contextmenu", (event) => {
            event.preventDefault();
            event.stopPropagation();
            if (!(state.selectedAssetIds.has(asset.asset_id) && selectedAssetIdsList().length > 1)) {
                selectAsset(asset.asset_id, { focusList: true });
            }
            showContextMenu(event.clientX, event.clientY, assetContextMenuItems(asset));
        });
        row.addEventListener("dragstart", (event) => {
            if (state.manageMode) {
                if (!options.onBulkMoveAssets) {
                    event.preventDefault();
                    return;
                }
                const moveIds = state.selectedAssetIds.has(asset.asset_id)
                    ? selectedAssetIdsList()
                    : [asset.asset_id];
                event.dataTransfer.effectAllowed = "move";
                event.dataTransfer.setData("application/x-sonder-asset-move", JSON.stringify({
                    assetIds: moveIds,
                    primaryAssetId: state.selectedAssetIds.has(asset.asset_id)
                        ? (state.selectedAssetId || asset.asset_id)
                        : asset.asset_id,
                }));
                event.dataTransfer.setData("text/plain", moveIds.length > 1 ? `${moveIds.length} assets` : assetDisplayName(asset));
                return;
            }
            const payload = assetDragPayload(asset);
            event.dataTransfer.effectAllowed = "copy";
            event.dataTransfer.setData("application/x-sonder-asset", payload);
            event.dataTransfer.setData("text/plain", assetDisplayName(asset));
            _activeDragAsset = asset;
        });
        row.addEventListener("dragend", () => {
            _activeDragAsset = null;
            root.style.outline = "none";
            clearDropFolderHighlight();
        });

        if (state.manageMode) {
            const checkboxWrap = style(document.createElement("div"), `display:flex;align-items:center;justify-content:center;`);
            checkboxWrap.addEventListener("mousedown", (event) => {
                event.stopPropagation();
            });
            const checkbox = style(document.createElement("input"), `margin:0;cursor:pointer;`);
            checkbox.type = "checkbox";
            checkbox.checked = isSelected;
            checkbox.addEventListener("click", (event) => {
                event.stopPropagation();
            });
            checkbox.addEventListener("change", (event) => {
                event.stopPropagation();
                toggleAssetSelection(asset.asset_id, { focusList: true });
            });
            checkboxWrap.appendChild(checkbox);
            row.appendChild(checkboxWrap);
        }

        const thumb = style(document.createElement("div"), `height:${thumbConfig.thumbHeight}px;border-radius:5px;background:${isMissing ? THEME.bg2 : THEME.bg0};border:1px solid ${isMissing ? `${THEME.statusFailed}66` : THEME.line2};display:flex;align-items:center;justify-content:center;overflow:hidden;color:${isMissing ? THEME.statusFailed : THEME.fg2};font-size:${thumbConfig.metaFont}px;`);
        thumb.dataset.thumbnailHost = asset.asset_id;
        if (isMissing) {
            thumb.textContent = "Missing";
        } else if (asset.has_thumbnail) {
            const img = style(document.createElement("img"), `width:100%;height:100%;object-fit:contain;display:block;`);
            img.loading = "lazy";
            img.decoding = "async";
            img.src = buildThumbnailUrl(currentProjectDir(), asset.asset_id);
            img.alt = assetDisplayName(asset);
            img.draggable = false;
            thumb.appendChild(img);
        } else {
            thumb.textContent = assetFallbackGlyph(asset.asset_type);
        }

        row.append(thumb, renderAssetText(asset, thumbConfig, { missing: isMissing }));
        return row;
    }

    function renderTrashedAssetRow(asset, visibleAssets, thumbConfig) {
        const isSelected = state.selectedAssetIds.has(asset.asset_id);
        const isPrimary = state.selectedAssetId === asset.asset_id;
        const isFocused = state.focusedAssetId === asset.asset_id;
        const borderColor = isSelected
            ? (isPrimary ? THEME.statusPending : `${THEME.statusPending}aa`)
            : (isFocused ? `${THEME.statusPending}88` : `${THEME.statusPending}55`);
        const background = isSelected
            ? `${THEME.statusPending}26`
            : (isFocused ? `${THEME.statusPending}18` : `${THEME.statusPending}12`);
        const focusRing = isPrimary
            ? `box-shadow:inset 0 0 0 1px ${THEME.statusPending}6b;`
            : (isFocused ? `box-shadow:inset 0 0 0 1px ${THEME.statusPending}33;` : "");
        const row = style(document.createElement("div"), `display:grid;grid-template-columns:${assetRowGridColumns(thumbConfig)};gap:${thumbConfig.gap}px;padding:${thumbConfig.padding}px;border-radius:6px;border:1px solid ${borderColor};background:${background};cursor:pointer;opacity:0.92;${focusRing}`);
        row.dataset.assetRow = asset.asset_id;
        row.dataset.rowFocused = isFocused ? "true" : "false";
        row.title = "Trashed asset. Restore to bring it back to its previous folder.";
        bindRowActivation(row, asset, visibleAssets);
        row.addEventListener("contextmenu", (event) => {
            event.preventDefault();
            event.stopPropagation();
            if (!(state.selectedAssetIds.has(asset.asset_id) && selectedAssetIdsList().length > 1)) {
                selectAsset(asset.asset_id, { focusList: true });
            }
            showContextMenu(event.clientX, event.clientY, assetContextMenuItems(asset));
        });
        if (state.manageMode) {
            const checkboxWrap = style(document.createElement("div"), `display:flex;align-items:center;justify-content:center;`);
            checkboxWrap.addEventListener("mousedown", (event) => {
                event.stopPropagation();
            });
            const checkbox = style(document.createElement("input"), `margin:0;cursor:pointer;`);
            checkbox.type = "checkbox";
            checkbox.checked = isSelected;
            checkbox.addEventListener("click", (event) => event.stopPropagation());
            checkbox.addEventListener("change", (event) => {
                event.stopPropagation();
                toggleAssetSelection(asset.asset_id, { focusList: true });
            });
            checkboxWrap.appendChild(checkbox);
            row.appendChild(checkboxWrap);
        }

        const thumb = style(document.createElement("div"), `height:${thumbConfig.thumbHeight}px;border-radius:5px;background:${THEME.bg2};border:1px solid ${THEME.statusPending}55;display:flex;align-items:center;justify-content:center;overflow:hidden;color:${THEME.statusPending};font-size:${thumbConfig.metaFont}px;`);
        if (asset.has_thumbnail) {
            const img = style(document.createElement("img"), `width:100%;height:100%;object-fit:contain;display:block;opacity:0.74;filter:saturate(0.6);`);
            img.loading = "lazy";
            img.decoding = "async";
            img.src = buildThumbnailUrl(currentProjectDir(), asset.asset_id);
            img.alt = assetDisplayName(asset);
            img.draggable = false;
            thumb.appendChild(img);
        } else {
            thumb.textContent = assetFallbackGlyph(asset.asset_type);
        }

        row.append(thumb, renderAssetText(asset, thumbConfig, { trashed: true }));
        return row;
    }

    function render() {
        if (state.destroyed) return;
        // Unknown until the paint completes: a render that throws part-way
        // leaves null, so the next refreshCurrentScene() repaints.
        state.paintedSceneAssetIds = null;
        state.searchUpdateRowsKey = "";
        state.searchUpdateRootLine = null;
        const metadataQuery = parseAssetSearchQuery(state.query);
        const metadataSearchStatus = prepareMetadataSearch(metadataQuery);
        ensureProjectPrefs();
        const paintedSceneAssetIds = new Set(refreshCurrentSceneAssetIdsFromHost());
        updateControlState();
        updateLayout();
        updateFolderOptions();
        renderBulkToolbar();
        renderTabs();
        listScroller.innerHTML = "";

        const assets = filteredAssets();
        const visibleAssets = navigableAssets();
        const thumbConfig = thumbnailSizeConfig(state.thumbnailSize);
        ensureFocusedAsset(visibleAssets);
        const selected = selectedAsset();
        const folders = allFolders();
        let renderedAnything = false;
        const metadataSearch = queryIsStrict(metadataQuery);
        // Plain words keep the projection too: their metadata matches are still coming.
        if (!projectionDemand()) searchProjection.idle();
        const plainStatus = plainSearchStatusLine(metadataQuery, metadataSearchStatus);
        // The quiet line stands in for "No assets match": more may still join.
        if (plainStatus) {
            listScroller.appendChild(plainStatus);
            renderedAnything = true;
        }

        // Rows of a strict search that is not ready are the known matches of an update: they
        // stay, under a label, or below the error of a failed one. With none, the status
        // stands alone: "No assets match" would not be certain.
        const strictPending = metadataSearch && metadataSearchStatus !== "ready";
        const updating = strictPending && assets.length > 0 && metadataSearchStatus !== "error";
        searchUpdateNote.style.display = updating ? "" : "none";
        if (strictPending && !updating) {
            renderedAnything = true;
            listScroller.appendChild(renderMetadataSearchStatus(metadataSearchStatus));
        }
        if (strictPending && !assets.length) {
            // Nothing below it but the trash.
        } else if (state.viewMode === "flat") {
            if (assets.length) {
                renderedAnything = true;
                for (const asset of assets) {
                    listScroller.appendChild(renderActiveAssetRow(asset, visibleAssets, thumbConfig));
                }
            }
        } else {
        for (const folderName of folders) {
            if (isAncestorCollapsed(folderName)) continue;

            const inFolder = folderAssets(folderName, assets);
            renderedAnything = true;
            listScroller.appendChild(renderFolderHeader(folderName, inFolder.length));

            if (isFolderCollapsed(folderName)) continue;

            if (!inFolder.length) {
                const emptyFolder = style(document.createElement("div"), `padding:8px 10px;border-radius:6px;border:1px dashed ${CHROME.borderStrong};color:${CHROME.textDim};font-size:10px;margin-bottom:2px;background:rgba(255,255,255,0.02);`);
                emptyFolder.textContent = folderName ? "Empty folder. Drop files here to import into it."
                    : plainStatus ? "No root names match." : strictPending ? "No root matches yet." : NO_ROOT_MATCH;
                if (!folderName && updating) state.searchUpdateRootLine = emptyFolder;
                listScroller.appendChild(emptyFolder);
                continue;
            }

            for (const asset of inFolder) {
                const isSelected = state.selectedAssetIds.has(asset.asset_id);
                const isPrimary = state.selectedAssetId === asset.asset_id;
                const isFocused = state.focusedAssetId === asset.asset_id;
                const isMissing = assetIsMissing(asset);
                const borderColor = isSelected
                    ? (isMissing ? THEME.statusFailed : (isPrimary ? CHROME.accentHi : CHROME.accentBorder))
                    : (isMissing ? `${THEME.statusFailed}66` : (isFocused ? THEME.fg2 : CHROME.borderSoft));
                const background = isSelected
                    ? (isMissing ? `${THEME.statusFailed}22` : CHROME.accentSoft)
                    : (isMissing ? `${THEME.statusFailed}18` : (isFocused ? CHROME.galleryItemHover : CHROME.galleryItem));
                const focusRing = isPrimary
                    ? `box-shadow:inset 0 0 0 1px ${THEME.accent}73;`
                    : (isFocused ? `box-shadow:inset 0 0 0 1px ${THEME.accent}40;` : "");
                const row = style(document.createElement("div"), `display:grid;grid-template-columns:${assetRowGridColumns(thumbConfig)};gap:${thumbConfig.gap}px;padding:${thumbConfig.padding}px;border-radius:6px;border:1px solid ${borderColor};background:${background};cursor:pointer;${focusRing}`);
                row.dataset.assetRow = asset.asset_id;
                row.dataset.rowFocused = isFocused ? "true" : "false";
                row.draggable = state.manageMode ? !!options.onBulkMoveAssets : true;
                row.title = assetRowDragHint(asset, { manageMode: state.manageMode, dropTarget: options.dropTarget });
                bindRowActivation(row, asset, visibleAssets);
                row.addEventListener("contextmenu", (event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    if (!(state.selectedAssetIds.has(asset.asset_id) && selectedAssetIdsList().length > 1)) {
                        selectAsset(asset.asset_id, { focusList: true });
                    }
                    showContextMenu(event.clientX, event.clientY, assetContextMenuItems(asset));
                });
                row.addEventListener("dragstart", (event) => {
                    if (state.manageMode) {
                        if (!options.onBulkMoveAssets) {
                            event.preventDefault();
                            return;
                        }
                        const moveIds = state.selectedAssetIds.has(asset.asset_id)
                            ? selectedAssetIdsList()
                            : [asset.asset_id];
                        event.dataTransfer.effectAllowed = "move";
                        event.dataTransfer.setData("application/x-sonder-asset-move", JSON.stringify({
                            assetIds: moveIds,
                            primaryAssetId: state.selectedAssetIds.has(asset.asset_id)
                                ? (state.selectedAssetId || asset.asset_id)
                                : asset.asset_id,
                        }));
                        event.dataTransfer.setData("text/plain", moveIds.length > 1 ? `${moveIds.length} assets` : assetDisplayName(asset));
                        return;
                    }
                    const payload = assetDragPayload(asset);
                    event.dataTransfer.effectAllowed = "copy";
                    event.dataTransfer.setData("application/x-sonder-asset", payload);
                    event.dataTransfer.setData("text/plain", assetDisplayName(asset));
                    _activeDragAsset = asset;
                });
                row.addEventListener("dragend", () => {
                    _activeDragAsset = null;
                    root.style.outline = "none";
                    clearDropFolderHighlight();
                });

                if (state.manageMode) {
                    const checkboxWrap = style(document.createElement("div"), `display:flex;align-items:center;justify-content:center;`);
                    checkboxWrap.addEventListener("mousedown", (event) => {
                        event.stopPropagation();
                    });
                    const checkbox = style(document.createElement("input"), `margin:0;cursor:pointer;`);
                    checkbox.type = "checkbox";
                    checkbox.checked = isSelected;
                    checkbox.addEventListener("click", (event) => {
                        event.stopPropagation();
                    });
                    checkbox.addEventListener("change", (event) => {
                        event.stopPropagation();
                        toggleAssetSelection(asset.asset_id, { focusList: true });
                    });
                    checkboxWrap.appendChild(checkbox);
                    row.appendChild(checkboxWrap);
                }

                const thumb = style(document.createElement("div"), `height:${thumbConfig.thumbHeight}px;border-radius:5px;background:${isMissing ? THEME.bg2 : THEME.bg0};border:1px solid ${isMissing ? `${THEME.statusFailed}66` : THEME.line2};display:flex;align-items:center;justify-content:center;overflow:hidden;color:${isMissing ? THEME.statusFailed : THEME.fg2};font-size:${thumbConfig.metaFont}px;`);
                thumb.dataset.thumbnailHost = asset.asset_id;
                if (isMissing) {
                    thumb.textContent = "Missing";
                } else if (asset.has_thumbnail) {
                    const img = style(document.createElement("img"), `width:100%;height:100%;object-fit:contain;display:block;`);
                    img.loading = "lazy";
                    img.decoding = "async";
                    img.src = buildThumbnailUrl(currentProjectDir(), asset.asset_id);
                    img.alt = assetDisplayName(asset);
                    img.draggable = false;
                    thumb.appendChild(img);
                } else {
                    thumb.textContent = assetFallbackGlyph(asset.asset_type);
                }

                const text = style(document.createElement("div"), `min-width:0;display:flex;flex-direction:column;gap:3px;justify-content:center;`);
                const name = style(document.createElement("div"), `color:${THEME.fg0};font-size:${thumbConfig.nameFont}px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
                name.textContent = assetDisplayName(asset);
                if (isMissing) name.style.color = THEME.statusFailed;
                const meta = style(document.createElement("div"), `color:${THEME.fg2};font-size:${thumbConfig.metaFont}px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
                let metaLabel = asset.asset_type === "artifact"
                    ? `${isMissing ? "missing | " : ""}${assetKindLabel(asset.asset_type).toLowerCase()} | ${String(asset.artifact_kind || "other")} | ${assetExtension(asset) ? `.${assetExtension(asset)}` : "no ext"}`
                    : `${isMissing ? "missing | " : ""}${assetKindLabel(asset.asset_type).toLowerCase()} | ${formatResolution(asset)} | ${formatDuration(asset)}`;
                const workflowMeta = workflowStatusMeta(asset);
                if (workflowMeta) metaLabel += ` | ${workflowMeta}`;
                meta.textContent = metaLabel;
                text.append(name, meta);
                row.append(thumb, renderAssetText(asset, thumbConfig, { missing: isMissing }));
                listScroller.appendChild(row);
            }
        }
        }

        const trashedList = trashedAssets();
        if (trashedList.length) {
            renderedAnything = true;
            listScroller.appendChild(renderTrashFolderHeader(trashedList.length));

            if (!isFolderCollapsed(TRASH_FOLDER_COLLAPSE_KEY)) {
                for (const asset of trashedList) {
                    const isSelected = state.selectedAssetIds.has(asset.asset_id);
                    const isPrimary = state.selectedAssetId === asset.asset_id;
                    const isFocused = state.focusedAssetId === asset.asset_id;
                    const borderColor = isSelected
                        ? (isPrimary ? THEME.statusPending : `${THEME.statusPending}aa`)
                        : (isFocused ? `${THEME.statusPending}88` : `${THEME.statusPending}55`);
                    const background = isSelected
                        ? `${THEME.statusPending}26`
                        : (isFocused ? `${THEME.statusPending}18` : `${THEME.statusPending}12`);
                    const focusRing = isPrimary
                        ? `box-shadow:inset 0 0 0 1px ${THEME.statusPending}6b;`
                        : (isFocused ? `box-shadow:inset 0 0 0 1px ${THEME.statusPending}33;` : "");
                    const row = style(document.createElement("div"), `display:grid;grid-template-columns:${assetRowGridColumns(thumbConfig)};gap:${thumbConfig.gap}px;padding:${thumbConfig.padding}px;border-radius:6px;border:1px solid ${borderColor};background:${background};cursor:pointer;opacity:0.92;${focusRing}`);
                    row.dataset.assetRow = asset.asset_id;
                    row.dataset.rowFocused = isFocused ? "true" : "false";
                    row.title = "Trashed asset. Restore to bring it back to its previous folder.";
                    bindRowActivation(row, asset, visibleAssets);
                    row.addEventListener("contextmenu", (event) => {
                        event.preventDefault();
                        event.stopPropagation();
                        if (!(state.selectedAssetIds.has(asset.asset_id) && selectedAssetIdsList().length > 1)) {
                            selectAsset(asset.asset_id, { focusList: true });
                        }
                        showContextMenu(event.clientX, event.clientY, assetContextMenuItems(asset));
                    });
                    if (state.manageMode) {
                        const checkboxWrap = style(document.createElement("div"), `display:flex;align-items:center;justify-content:center;`);
                        const checkbox = style(document.createElement("input"), `margin:0;cursor:pointer;`);
                        checkbox.type = "checkbox";
                        checkbox.checked = isSelected;
                        checkbox.addEventListener("click", (event) => event.stopPropagation());
                        checkbox.addEventListener("change", (event) => {
                            event.stopPropagation();
                            toggleAssetSelection(asset.asset_id, { focusList: true });
                        });
                        checkboxWrap.appendChild(checkbox);
                        row.appendChild(checkboxWrap);
                    }

                    const thumb = style(document.createElement("div"), `height:${thumbConfig.thumbHeight}px;border-radius:5px;background:${THEME.bg2};border:1px solid ${THEME.statusPending}55;display:flex;align-items:center;justify-content:center;overflow:hidden;color:${THEME.statusPending};font-size:${thumbConfig.metaFont}px;`);
                    if (asset.has_thumbnail) {
                        const img = style(document.createElement("img"), `width:100%;height:100%;object-fit:contain;display:block;opacity:0.74;filter:saturate(0.6);`);
                        img.loading = "lazy";
                        img.decoding = "async";
                        img.src = buildThumbnailUrl(currentProjectDir(), asset.asset_id);
                        img.alt = assetDisplayName(asset);
                        img.draggable = false;
                        thumb.appendChild(img);
                    } else {
                        thumb.textContent = assetFallbackGlyph(asset.asset_type);
                    }

                    const text = style(document.createElement("div"), `min-width:0;display:flex;flex-direction:column;gap:3px;justify-content:center;`);
                    const name = style(document.createElement("div"), `color:${THEME.fg1};font-size:${thumbConfig.nameFont}px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
                    name.textContent = assetDisplayName(asset);
                    const meta = style(document.createElement("div"), `color:${THEME.fg2};font-size:${thumbConfig.metaFont}px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
                    const workflowMeta = workflowStatusMeta(asset);
                    meta.textContent = `trashed | ${assetKindLabel(asset.asset_type).toLowerCase()} | ${formatDate(asset.trashed_at)}${workflowMeta ? ` | ${workflowMeta}` : ""}`;
                    text.append(name, meta);
                    row.append(thumb, renderAssetText(asset, thumbConfig, { trashed: true }));
                    listScroller.appendChild(row);
                }
            }
        }

        if (!renderedAnything) {
            const empty = style(document.createElement("div"), `padding:10px;border-radius:6px;background:${THEME.bg2};color:${THEME.fg2};font-size:10px;`);
            // `loading`: the host has not read this project's assets yet (the
            // editor while it opens); the node card never sets it.
            empty.textContent = data.assets.length ? "No assets match the current filter."
                : (data.loading ? "Loading assets…" : "No assets in this project yet. Drag files here or use Import.");
            listScroller.appendChild(empty);
        }

        if (state.inspectorCollapsed) {
            destroyLiveMedia();
            detailPane.innerHTML = "";
            state.detailMetadataRefresh = null;
        } else {
            renderDetail(selected);
        }
        refreshThumbnailRepairObservation(state.inspectorCollapsed ? null : selected);
        queueResize();
        syncDetailDemand(visibleAssets);
        // At the end, like the stamp: after a paint that threw, the finished read draws again.
        state.searchUpdateRowsKey = updating ? searchRowsKey(assets, trashedList) : "";
        state.paintedSceneAssetIds = paintedSceneAssetIds;
    }

    function refreshCurrentScene() {
        if (state.destroyed) return;
        refreshCurrentSceneAssetIdsFromHost();
        // The scene reaches the gallery only through this set (Scene badge,
        // Current Scene scope); the project decides prefs and thumbnail URLs.
        // A null stamp means rows may disagree with the set: repaint.
        if (state.storageProjectId === currentProjectId()
                && sameAssetIdSet(state.paintedSceneAssetIds, state.currentSceneAssetIds)) return;
        render();
    }

    async function handleDrop(event) {
        if (!event.dataTransfer?.types?.includes("Files")) return;
        event.preventDefault();
        event.stopPropagation();
        root.style.outline = "none";
        hideContextMenu();
        const folder = normalizeFolderName(event.target.closest("[data-folder-drop]")?.dataset.folderDrop || "");
        try {
            const dropped = await collectDroppedFiles(event.dataTransfer);
            if (!dropped.length) return;
            const grouped = new Map();
            for (const item of dropped) {
                const targetFolder = folder || item.folder || "";
                if (!grouped.has(targetFolder)) grouped.set(targetFolder, []);
                grouped.get(targetFolder).push(item.file);
            }
            for (const [targetFolder, files] of grouped.entries()) {
                await options.onImportFiles?.(files, targetFolder);
            }
            await options.onRefresh?.();
        } catch (error) {
            console.warn("[Sonder] Failed to import dropped files:", error);
        }
    }

    fileInput.addEventListener("change", handleFileInputChange);
    replaceInput.addEventListener("change", handleReplaceInputChange);
    sortSelect.addEventListener("change", () => {
        state.sortMode = sortSelect.value || DEFAULT_SORT_MODE;
        persistSortMode();
        render();
    });
    scopeSelect.addEventListener("change", () => {
        state.scopeMode = normalizeGalleryScope(scopeSelect.value);
        state.allowAutoFocus = true;
        persistScopeMode();
        render();
        invalidateOverlayMetadata();
    });
    viewSelect.addEventListener("change", () => {
        state.viewMode = normalizeGalleryView(viewSelect.value);
        state.allowAutoFocus = true;
        persistViewMode();
        render();
    });
    inspectorBtn.addEventListener("click", () => {
        state.inspectorCollapsed = !state.inspectorCollapsed;
        persistInspectorCollapsed();
        render();
    });
    folderBtn.addEventListener("click", async () => {
        hideContextMenu();
        await promptCreateFolder();
    });
    manageBtn.addEventListener("click", () => {
        state.manageMode = !state.manageMode;
        persistManageMode();
        if (!state.manageMode) {
            reduceSelectionToPrimary({ focusList: true });
            return;
        }
        if (selectedAssetIdsList().length === 1) {
            clearSelection({ renderNow: false });
        }
        render();
    });
    // Emptying the box (the ✕ or the last character) applies at once; nothing
    // applies while an IME composes.
    const scheduleTypedSearch = () => {
        if (searchInput.value) searchSettle.schedule();
        else applyTypedSearch();
    };
    searchInput.addEventListener("input", (event) => {
        if (event?.isComposing) searchSettle.cancel();
        else scheduleTypedSearch();
    });
    searchInput.addEventListener("compositionend", scheduleTypedSearch);
    searchInput.addEventListener("keydown", (event) => {
        if (isSearchApplyKey(event)) applyTypedSearch();
    });
    listScroller.addEventListener("mousedown", () => {
        hideContextMenu();
    });
    // Track last interaction inside the gallery surface so hasSelectionOwnership()
    // can recognize gallery-owned selection even when the click cleared focus to
    // <body> (asset rows are not tabindex-focusable).
    const stampGalleryInteraction = () => { state.lastInteractedAt = Date.now(); };
    root.addEventListener("mousedown", stampGalleryInteraction, true);
    const documentMouseDownClear = (event) => {
        if (root.contains(event.target)) return;
        if (state.overlayState.open && state.overlayState.overlayEl?.contains(event.target)) return;
        state.lastInteractedAt = 0;
    };
    document.addEventListener("mousedown", documentMouseDownClear, true);

    function hasSelectionOwnership() {
        if (state.destroyed) return false;
        if (!selectedAssetIdsList().length) return false;
        if (state.overlayState.open) return true;
        const active = document.activeElement;
        if (active && root.contains(active)) return true;
        return state.lastInteractedAt > 0;
    }

    function handleGallerySelectionDelete() {
        const selectionCount = selectedAssetIdsList().length;
        if (!selectionCount) return false;
        if (selectionCount > 1) {
            const selection = selectedAssets();
            const activeIds = selection.filter((asset) => !isTrashed(asset)).map((asset) => asset.asset_id);
            const trashedIds = selection.filter((asset) => isTrashed(asset)).map((asset) => asset.asset_id);
            if (activeIds.length) void handleBulkDelete(activeIds);
            else if (trashedIds.length) void handleBulkPermanentDelete(trashedIds);
            return true;
        }
        const asset = selectedAsset();
        if (!asset) return false;
        if (isTrashed(asset)) void handleAssetPermanentDelete(asset);
        else void handleAssetDelete(asset);
        return true;
    }

    function handleGalleryFavoriteShortcut() {
        const asset = selectedAsset() || data.assets.find((entry) => entry.asset_id === state.focusedAssetId);
        if (!asset) return false;
        void handleToggleFavorite(asset);
        return true;
    }

    function handleGallerySelectAll() {
        const visibleAssetList = ensureFocusedAsset(navigableAssets());
        const allVisibleIds = visibleAssetList.map((asset) => asset.asset_id);
        if (!allVisibleIds.length) return false;
        const primaryId = allVisibleIds.includes(state.selectedAssetId)
            ? state.selectedAssetId
            : allVisibleIds[allVisibleIds.length - 1];
        applySelection(allVisibleIds, primaryId, { focusList: true, scrollIntoView: true });
        return true;
    }

    function handleGalleryEscape() {
        const selectionCount = selectedAssetIdsList().length;
        if (!selectionCount) return false;
        hideContextMenu();
        if (selectionCount > 1) {
            reduceSelectionToPrimary({ focusList: true, scrollIntoView: true });
        } else {
            clearSelection();
        }
        return true;
    }

    // GALLERY consumer (priority 50). Routes Delete, Ctrl+A, and Escape to the
    // existing list handlers when the gallery owns the current selection. Falls
    // through (returns false) otherwise so the EDITOR consumer or LiteGraph can
    // claim the event. Element-level listScroller listener still owns arrow
    // nav, Enter, and Space → inspect when the list itself has focus.
    const galleryKeyOff = registerKeyboardConsumer({
        id: consumerId("list"),
        priority: KEY_PRIORITY.GALLERY,
        keydown: (event) => {
            if (state.destroyed) return false;
            if (event.target?.closest?.("input, textarea, select")) return false;
            if (!hasSelectionOwnership()) return false;
            const key = event.key;
            if ((event.ctrlKey || event.metaKey) && String(key || "").toLowerCase() === "a") {
                return handleGallerySelectAll();
            }
            if (!event.ctrlKey && !event.metaKey && !event.altKey && String(key || "").toLowerCase() === "s") {
                return handleGalleryFavoriteShortcut();
            }
            if (key === "Delete") return handleGallerySelectionDelete();
            if (key === "Escape") return handleGalleryEscape();
            return false;
        },
    });
    // Element-level keydown handles focus-driven list navigation when the
    // listScroller itself has DOM focus. Delete / Ctrl+A / Escape route through
    // the GALLERY consumer (priority 50) instead, so they fire even when the
    // user clicked an asset row that did not become activeElement.
    listScroller.addEventListener("keydown", (event) => {
        if (event.target !== listScroller) return;

        const visibleAssetList = ensureFocusedAsset(navigableAssets());

        if (LIST_NAV_KEYS.has(event.key)) {
            event.preventDefault();
            if (!visibleAssetList.length) return;
            const direction = event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 1;
            const currentIndex = visibleAssetList.findIndex((asset) => asset.asset_id === state.focusedAssetId);
            const nextIndex = Math.min(
                visibleAssetList.length - 1,
                Math.max(0, (currentIndex >= 0 ? currentIndex : 0) + direction),
            );
            const nextAssetId = visibleAssetList[nextIndex]?.asset_id || "";
            selectAsset(nextAssetId, { scrollIntoView: true });
            return;
        }

        if (event.key === "Enter") {
            event.preventDefault();
            if (!state.focusedAssetId) return;
            selectAsset(state.focusedAssetId, { scrollIntoView: true });
            return;
        }

        if (event.key === " " || event.key === "Spacebar") {
            event.preventDefault();
            if (!state.focusedAssetId) return;
            const focusedAsset = data.assets.find((asset) => asset.asset_id === state.focusedAssetId);
            if (focusedAsset) {
                openInspectOverlay(focusedAsset);
            }
            return;
        }
    });
    root.addEventListener("dragover", (event) => {
        if (!dataTransferHasType(event.dataTransfer, "Files")) return;
        event.preventDefault();
        event.stopPropagation();
        event.dataTransfer.dropEffect = "copy";
        root.style.outline = "2px dashed rgba(100, 180, 255, 0.6)";
        const folderTarget = event.target.closest("[data-folder-drop]");
        if (state.dropFolder !== folderTarget?.dataset.folderDrop) {
            setDropFolderHighlight(folderTarget?.dataset.folderDrop || "");
        }
    });
    root.addEventListener("dragleave", (event) => {
        if (event.currentTarget !== event.target) return;
        root.style.outline = "none";
        clearDropFolderHighlight();
    });
    root.addEventListener("drop", async (event) => {
        clearDropFolderHighlight();
        await handleDrop(event);
    });
    root.addEventListener("contextmenu", (event) => {
        if (event.target.closest("input, textarea, button, select, option, video, audio")) return;
        if (event.target.closest("[data-asset-row], [data-folder-header]")) return;
        event.preventDefault();
        event.stopPropagation();
        showContextMenu(event.clientX, event.clientY, backgroundContextMenuItems());
    });

    const resizeObserver = typeof ResizeObserver === "function"
        ? new ResizeObserver(() => {
            updateLayout();
            queueResize();
        })
        : null;
    resizeObserver?.observe(root);

    function assetRefreshSignature(asset) {
        return JSON.stringify({
            asset_id: asset?.asset_id || "",
            name: asset?.name || "",
            asset_type: asset?.asset_type || "",
            artifact_kind: asset?.artifact_kind || "",
            path: asset?.path || "",
            folder: normalizeFolderName(asset?.folder || ""),
            favorite: !!asset?.favorite,
            trashed_at: asset?.trashed_at || "",
            trash_previous_folder: asset?.trash_previous_folder || "",
            width: asset?.width || 0,
            height: asset?.height || 0,
            frame_count: asset?.frame_count || 0,
            fps: asset?.fps || 0,
            duration_sec: asset?.duration_sec || 0,
            sample_rate: asset?.sample_rate || 0,
            has_audio: !!asset?.has_audio,
            has_thumbnail: !!asset?.has_thumbnail,
            missing: !!asset?.missing,
            size_bytes: asset?.size_bytes || 0,
            extension: asset?.extension || "",
            media_probe_signature: asset?.media_probe_signature || "",
            imported_at: asset?.imported_at || "",
            provenance_revision: asset?.provenance_revision || "",
            generation_summary: asset?.generation_summary || {},
            generation_params: asset?.provenance_revision ? undefined : (asset?.generation_params || {}),
        });
    }

    function foldersRefreshSignature(folders) {
        return (folders || []).map(normalizeFolderName).filter(Boolean).sort(compareStrings).join("\n");
    }

    function additiveRefreshAssets(previousAssets, nextAssets, previousFolders, nextFolders) {
        if (!previousAssets.length || nextAssets.length <= previousAssets.length) return [];
        if (foldersRefreshSignature(previousFolders) !== foldersRefreshSignature(nextFolders)) return [];
        const previousById = new Map(previousAssets.map((asset) => [asset.asset_id, asset]));
        const added = [];
        for (const asset of nextAssets) {
            const previous = previousById.get(asset.asset_id);
            if (!previous) {
                added.push(asset);
                continue;
            }
            if (assetRefreshSignature(previous) !== assetRefreshSignature(asset)) {
                return [];
            }
        }
        return added.length === nextAssets.length - previousAssets.length ? added : [];
    }

    function folderHeaderElement(folderName) {
        const key = normalizeFolderName(folderName) || "__root__";
        return Array.from(listScroller.querySelectorAll("[data-folder-header]"))
            .find((el) => el.dataset.folderHeader === key) || null;
    }

    function assetRowElement(assetId) {
        return Array.from(listScroller.querySelectorAll("[data-asset-row]"))
            .find((el) => el.dataset.assetRow === assetId) || null;
    }

    function activeFolderCountFrom(assets, folderName) {
        const normalized = normalizeFolderName(folderName);
        return assets.filter((asset) => (
            !isTrashed(asset)
            && assetMatchesCurrentFilter(asset)
            && normalizeFolderName(asset.folder || "") === normalized
        )).length;
    }

    function updateFolderHeaderCount(folderName, count) {
        const header = folderHeaderElement(folderName);
        if (!header?.lastElementChild) return false;
        header.lastElementChild.textContent = String(count);
        return true;
    }

    function tryRenderAdditiveData(addedAssets, previousAssets) {
        if (!addedAssets.length || !state.selectedAssetId || !listScroller.children.length) return false;
        if (state.viewMode !== "folders") return false;
        if (addedAssets.some((asset) => isTrashed(asset))) return false;

        const addedIds = new Set(addedAssets.map((asset) => asset.asset_id));
        const visibleAdded = filteredAssets().filter((asset) => addedIds.has(asset.asset_id));
        renderTabs();
        if (!visibleAdded.length) {
            queueResize();
            return true;
        }

        const touchedFolders = new Set(visibleAdded.map((asset) => normalizeFolderName(asset.folder || "")));
        for (const folderName of touchedFolders) {
            if (isFolderCollapsed(folderName) || isAncestorCollapsed(folderName)) return false;
            if (activeFolderCountFrom(previousAssets, folderName) <= 0) return false;
            if (!folderHeaderElement(folderName)) return false;
        }

        const visibleAssets = navigableAssets();
        const thumbConfig = thumbnailSizeConfig(state.thumbnailSize);
        for (const asset of visibleAdded) {
            const folderName = normalizeFolderName(asset.folder || "");
            const inFolder = folderAssets(folderName, filteredAssets());
            const assetIndex = inFolder.findIndex((entry) => entry.asset_id === asset.asset_id);
            if (assetIndex < 0) return false;

            const nextRow = inFolder
                .slice(assetIndex + 1)
                .map((entry) => assetRowElement(entry.asset_id))
                .find(Boolean);
            const row = renderActiveAssetRow(asset, visibleAssets, thumbConfig);
            if (nextRow) {
                listScroller.insertBefore(row, nextRow);
            } else {
                let anchor = folderHeaderElement(folderName);
                for (const prior of inFolder.slice(0, assetIndex)) {
                    const priorRow = assetRowElement(prior.asset_id);
                    if (priorRow) anchor = priorRow;
                }
                if (!anchor) return false;
                anchor.after(row);
            }
        }

        for (const folderName of touchedFolders) {
            updateFolderHeaderCount(folderName, activeFolderCountFrom(data.assets, folderName));
        }
        queueResize();
        return true;
    }

    function setData(nextData) {
        const payload = Array.isArray(nextData) ? { assets: nextData, folders: [] } : (nextData || {});
        if (Object.prototype.hasOwnProperty.call(payload, "currentSceneAssetIds")) {
            state.currentSceneAssetIds = normalizeAssetIdSet(payload.currentSceneAssetIds);
        }
        // Before any painting: an additive insert builds rows from this set,
        // and one that throws part-way must not leave a stamp that still
        // matches. A full render restamps anyway.
        forgetPaintedSceneIfChanged();
        const sameProject = dataProjectDir === currentProjectDir();
        dataProjectDir = currentProjectDir();
        // A Refresh failure belongs to the project it happened in.
        if (state.refreshFailureNotice && state.refreshFailureProjectDir !== dataProjectDir) {
            dismissRefreshFailure();
        }
        const previousAssets = sameProject ? data.assets : [];
        const previousFolders = sameProject ? data.folders : [];
        const nextAssets = Array.isArray(payload.assets) ? [...payload.assets] : [];
        // A list without its snapshot version (a host's placeholder seed) is shown but is
        // not a loaded list: it cannot make the next real list's assets look like arrivals.
        dataListVersion = sameProject && !payload.listVersion ? dataListVersion : String(payload.listVersion || "");
        detailLoader.listChanged({ projectId: detailProjectId(), assets: nextAssets, version: String(payload.listVersion || "") });
        const nextFolders = Array.isArray(payload.folders) ? payload.folders.map(normalizeFolderName).filter(Boolean) : [];
        data.assets = nextAssets;
        data.folders = nextFolders;
        data.loading = !!payload.loading;
        if (sameProject) {
            overlayPendingAssetPatches();
        } else {
            // Their writes settle into nothing: a skipped or settling write
            // finds no patch to fold.
            assetPatches.clear();
            assetAckedFields.clear();
            dismissFavoriteRemovalNotice();
        }
        // Compared as shown, pending paints included, so a refresh that only
        // confirms them stays additive.
        const additiveAssets = additiveRefreshAssets(previousAssets, data.assets, previousFolders, data.folders);
        const preservedSelection = selectedAssetIdsList();
        const fallbackId = data.assets.some((asset) => asset.asset_id === state.selectedAssetId)
            ? state.selectedAssetId
            : (preservedSelection[preservedSelection.length - 1] || data.assets[0]?.asset_id || "");
        applySelectionState(preservedSelection.length ? preservedSelection : (fallbackId ? [fallbackId] : []), fallbackId);
        if (!data.assets.some((asset) => asset.asset_id === state.selectionAnchorAssetId)) {
            state.selectionAnchorAssetId = fallbackId;
        }
        if (!data.assets.some((asset) => asset.asset_id === state.focusedAssetId)) {
            state.focusedAssetId = data.assets[0]?.asset_id || "";
        }
        if (state.showingUsagesFor && !data.assets.some((asset) => asset.asset_id === state.showingUsagesFor)) {
            clearUsageView();
        }
        state.allowAutoFocus = true;
        // An active metadata search must re-ensure its projection over the new list, which
        // only a full render does; additive insertion would test new rows against the old one.
        // Plain words stay additive (a new row matches by name at once) and re-ensure the
        // projection first, so a value adopted at once (held details) is there for the
        // insert, and a later one joins when the read lands.
        const listQuery = parseAssetSearchQuery(state.query);
        const strictList = queryIsStrict(listQuery);
        if (!strictList && queryDemand(listQuery)) prepareMetadataSearch(listQuery);
        if (strictList || !tryRenderAdditiveData(additiveAssets, previousAssets)) {
            render();
        } else {
            refreshThumbnailRepairObservation(selectedAsset());
            syncDetailDemand();
        }
        // Either way the compare lists and stars follow the new list (a favorite
        // may arrive with it); the stage's media stays as it is.
        syncOverlayWithAssets([], { listArrival: true });
    }

    // A proxy landed or a decision changed for an asset on screen. Each surface (the
    // overlay, the detail pane) is rebuilt on its own, only when what it shows
    // changes and nothing in it is playing: a rebuild would restart playback, so a
    // proxy that lands mid-play shows the next time the asset opens.
    const unsubscribeProxyStore = proxyStore.subscribe((changes) => {
        if (state.destroyed) return;
        const changed = changedAssetIds(changes, projectIdFromDir(currentProjectDir()));
        if (!changed.size) return;
        const overlay = state.overlayState;
        if (overlay.open && !isExternalOverlay()) {
            const watched = overlayWatchedAssets();
            const playing = typeof overlay.captureMediaState === "function" && overlay.captureMediaState()?.playing;
            if (!playing && watched.some((entry) => changed.has(entry.asset_id))
                && displaySignature(watched) !== overlay.displaySignature) {
                renderInspectOverlay();
            }
        }
        const detailAsset = !state.inspectorCollapsed && selectedAssetIdsList().length <= 1 ? selectedAsset() : null;
        const detailPlaying = !!state.liveMedia && state.liveMedia.paused === false;
        if (detailAsset && !detailPlaying && changed.has(detailAsset.asset_id)
            && displaySignature([detailAsset]) !== state.detailDisplaySignature) {
            renderDetail(detailAsset);
        }
    });

    function destroy() {
        if (state.destroyed) return;
        state.destroyed = true;
        searchSettle.cancel();
        unsubscribeProxyStore();
        galleryKeyOff();
        document.removeEventListener("mousedown", documentMouseDownClear, true);
        unsubscribeSettings();
        unsubscribeThumbnailRepairs();
        thumbnailRepairObserver?.disconnect?.();
        thumbnailRepairObserver = null;
        cancelThumbnailRepairOwners();
        resizeObserver?.disconnect();
        closeInspectOverlay();
        clearOverlayMediaCache();
        galleryTexts.destroy();
        textHeads.clear();
        dismissFavoriteRemovalNotice();
        // Its Retry would call a host that is gone.
        dismissRefreshFailure();
        hideContextMenu();
        destroyLiveMedia();
        detailLoader.destroy();
        searchProjection.destroy();
        state.detailMetadataRefresh = null;
    }

    setData(options.initialData || { assets: [], folders: [] });
    return {
        root,
        setData,
        destroy,
        // For a host replaying an explicit Refresh it deferred (editor_widget.js).
        reportRefreshFailure,
        noteRefreshPending,
        cancelThumbnailRepairs: () => {
            thumbnailRepairObserver?.disconnect?.();
            cancelThumbnailRepairOwners();
        },
        isInspectOverlayOpen: () => !!state.overlayState.open,
        // Read-only: the project's asset folders as this gallery holds them now
        // (kept current through its own writes and rollbacks), Root excluded.
        // Nothing until the current project's list has loaded, never the previous one's.
        getFolders: () => (dataProjectDir === currentProjectDir() ? allFolders().filter(Boolean) : []),
        hasSelectionOwnership,
        refreshCurrentScene,
        inspectAsset,
        inspectExternal,
        closeExternalInspect,
        revealAsset,
    };
}
