import {
    EDITOR_COLORS as COLORS,
    FONT,
    lightenColor,
    setButtonDisabled,
} from "./editor_theme.js";
import { describeSdkSetup, MACHINE_ONLY_MESSAGE } from "./sdk_setup_client.js";
import { notifyWarning } from "./editor_notifications.js";
import { askToNotify, canNotify, notifyAllowed } from "./run_system_notice.js";
import {
    register as registerKeyboardConsumer,
    PRIORITY as KEY_PRIORITY,
} from "./keyboard_ownership.js";
import {
    CLIP_LABEL_MODE_OPTIONS,
    CLIP_LABEL_HORIZONTAL_ALIGN_OPTIONS,
    CLIP_LABEL_VERTICAL_ALIGN_OPTIONS,
    CONTROLS_VIEW_OPTIONS,
    CROP_POSITION_OPTIONS,
    DEFAULT_EDITOR_SETTINGS,
    DEFAULT_SAVE_PRESET,
    FIT_MODE_OPTIONS,
    DEFAULT_REFERENCE_FIT_MODE,
    DEFAULT_REFERENCE_CROP_POSITION,
    GALLERY_PRELOAD_FOLLOWING_MAX,
    GALLERY_PROVENANCE_CACHE_MAX,
    GALLERY_SORT_OPTIONS,
    GALLERY_THUMBNAIL_SIZE_OPTIONS,
    MAX_SCENE_DURATION_FRAMES,
    PLAYBACK_RESOLUTION_OPTIONS,
    SAVE_PRESET_OPTIONS,
    SNAP_TARGET_OPTIONS,
    TAKE_PLACEMENT_MODE_OPTIONS,
    TIMECODE_MODE_OPTIONS,
    describeConstraintFormula,
    getAllModelTemplates,
    getAudioConstraint,
    normalizeAudioGrid,
    AUDIO_GRID_RATES,
    getAllPromptChannelTemplates,
    getTemplateById,
    getTemplateFpsValues,
    isBuiltinModelTemplate,
    previewConstraintValues,
} from "./editor_settings.js";
import {
    DEFAULT_CHANNEL_TEMPLATE_ID,
    LABELS_ALWAYS,
    LABELS_NEVER,
    templateChannelKeys,
    templateFreezeValue,
} from "./prompt_channel_templates.js";
import { VARIABLE_TRACK_TYPES, descriptorFor } from "./lane_registry.js";
import { formatProxyBytes } from "./proxy_maintenance_dialog.js";

// Settings → Proxies. The presets are the Save Video presets the browser plays
// (server `proxy_media.PROXY_PRESETS`); timings match `proxy_media.BUILD_TIMINGS`.
const PROXY_PRESET_VALUES = ["Compatible MP4", "High Quality MP4", "Editing Master MP4"];
const PROXY_PRESET_OPTIONS = SAVE_PRESET_OPTIONS.filter((entry) => PROXY_PRESET_VALUES.includes(entry.value));
const PROXY_TIMING_OPTIONS = [
    { value: "idle", label: "When ComfyUI is idle",
      description: "Builds start once ComfyUI has had nothing to run for 30 seconds, and stop as soon as a prompt starts." },
    { value: "now", label: "Right away",
      description: "Builds start as soon as a video arrives, even while ComfyUI is generating." },
    { value: "manual", label: "Only when I ask",
      description: "Nothing builds by itself. Use Build now, Create Proxy or Regenerate Proxies…" },
];

const DECIMAL_GB_BYTES = 1_000_000_000;
const RENDER_CACHE_SIZE_PRESETS = [
    { value: "0", label: "Off" },
    { value: String(5 * DECIMAL_GB_BYTES), label: "5 GB" },
    { value: String(10 * DECIMAL_GB_BYTES), label: "10 GB" },
    { value: String(25 * DECIMAL_GB_BYTES), label: "25 GB" },
    { value: String(50 * DECIMAL_GB_BYTES), label: "50 GB" },
    { value: String(100 * DECIMAL_GB_BYTES), label: "100 GB" },
    { value: "unlimited", label: "Unlimited" },
];

// Deliberately has no "Off": unlike the render cache, this one backs blob-mode
// playback, so a zero budget would evict every source the instant it is released.
// Smallest offered value matches the 250,000,000-byte normalizer floor.
const PLAYBACK_SOURCE_CACHE_PRESETS = [
    { value: String(Math.round(0.25 * DECIMAL_GB_BYTES)), label: "256 MB" },
    { value: String(Math.round(0.5 * DECIMAL_GB_BYTES)), label: "512 MB" },
    { value: String(1 * DECIMAL_GB_BYTES), label: "1 GB" },
    { value: String(2 * DECIMAL_GB_BYTES), label: "2 GB" },
    { value: String(4 * DECIMAL_GB_BYTES), label: "4 GB" },
    { value: "unlimited", label: "Unlimited" },
];

export { PLAYBACK_SOURCE_CACHE_PRESETS as _PLAYBACK_SOURCE_CACHE_PRESETS };

const TRASH_SIZE_MB_PRESETS = [
    { value: "250", label: "250 MB" },
    { value: "500", label: "500 MB" },
    { value: "1000", label: "1 GB" },
    { value: "2000", label: "2 GB" },
    { value: "5000", label: "5 GB" },
    { value: "unlimited", label: "Unlimited" },
];

function formatRenderCacheBytes(value) {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
    if (bytes >= DECIMAL_GB_BYTES) {
        const gb = bytes / DECIMAL_GB_BYTES;
        return `${gb >= 10 ? gb.toFixed(1) : gb.toFixed(2)} GB`;
    }
    if (bytes >= 1_000_000) return `${(bytes / 1_000_000).toFixed(1)} MB`;
    if (bytes >= 1_000) return `${(bytes / 1_000).toFixed(1)} KB`;
    return `${Math.round(bytes)} B`;
}

const BUTTON_VARIANTS = {
    muted: {
        background: COLORS.sceneBtn,
        hoverBackground: COLORS.sceneBtnHover,
        border: COLORS.borderStrong,
        text: COLORS.textDim,
    },
    subtle: {
        background: COLORS.panelRaised,
        hoverBackground: COLORS.panelRaisedHover,
        border: COLORS.border,
        text: COLORS.textDim,
    },
    primary: {
        background: COLORS.accentSoft,
        hoverBackground: COLORS.accentSoftHover,
        border: COLORS.accentBorder,
        text: "#f7fbff",
    },
    active: {
        background: COLORS.sceneBtnActive,
        hoverBackground: lightenColor(COLORS.sceneBtnActive, 0.08),
        border: lightenColor(COLORS.sceneBtnActive, 0.2),
        text: "#ffffff",
    },
    warning: {
        background: COLORS.warningSoft,
        hoverBackground: lightenColor(COLORS.warningSoft, 0.08),
        border: COLORS.warningBorder,
        text: COLORS.warningText,
    },
    danger: {
        background: COLORS.dangerSoft,
        hoverBackground: lightenColor(COLORS.dangerSoft, 0.08),
        border: COLORS.dangerBorder,
        text: COLORS.dangerText,
    },
};

function buttonPalette(variant = "muted") {
    return BUTTON_VARIANTS[variant] || BUTTON_VARIANTS.muted;
}

function chromeButtonCss({
    variant = "muted",
    padding = "2px 8px",
    fontSize = "12px",
    radius = "6px",
    lineHeight = "1.4",
    fontWeight = "600",
} = {}) {
    const palette = buttonPalette(variant);
    return `
        background: ${palette.background};
        border: 1px solid ${palette.border};
        color: ${palette.text};
        padding: ${padding};
        cursor: pointer;
        border-radius: ${radius};
        font-size: ${fontSize};
        line-height: ${lineHeight};
        font-weight: ${fontWeight};
        transition: background 0.16s ease, border-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
        box-shadow: inset 0 1px 0 rgba(255,255,255,0.04);
    `;
}

function chromeInputCss({ width = "auto", fontSize = "11px", padding = "2px 4px", textAlign = "center" } = {}) {
    return `
        width: ${width};
        background: ${COLORS.panelRaised};
        border: 1px solid ${COLORS.borderStrong};
        color: ${COLORS.text};
        padding: ${padding};
        font-size: ${fontSize};
        border-radius: 6px;
        text-align: ${textAlign};
        box-shadow: inset 0 1px 0 rgba(255,255,255,0.03);
    `;
}

function chromeOverlayPanelCss({ width = "90%", maxWidth = "520px", maxHeight = "80vh", padding = "20px 28px", fontFamily = FONT.sans } = {}) {
    return `
        background: ${COLORS.panel};
        border: 1px solid ${COLORS.borderStrong};
        border-radius: 12px;
        padding: ${padding};
        width: ${width};
        max-width: ${maxWidth};
        max-height: ${maxHeight};
        overflow-y: auto;
        color: ${COLORS.text};
        font-family: ${fontFamily};
        font-size: 12px;
        box-shadow: 0 24px 60px rgba(0,0,0,0.46);
    `;
}

export function mountEditorSettingsPanel(host) {
    if (!host) {
        throw new Error("mountEditorSettingsPanel requires a host adapter.");
    }
    if (host._settingsPanelEl) {
        return createHandle(host);
    }
    showSettingsPanel.call(host);
    return createHandle(host);
}

/** Scroll the open panel to a section created with an id ("proxies"). */
function scrollToSettingsSection(host, id) {
    const section = host._settingsPanelEl?.querySelector?.(`[data-settings-section="${id}"]`);
    if (!section) return false;
    // Instant, not smooth: a smooth scroll needs animation frames, which a hidden or
    // background page may not run, and the panel just opened anyway.
    section.scrollIntoView?.({ block: "start" });
    return true;
}

function createHandle(host) {
    return {
        element: host._settingsPanelEl,
        scrollToSection: (id) => scrollToSettingsSection(host, id),
        controls: host._settingsPanelControls,
        renderModelTemplateSettings: () => host._renderModelTemplateSettings?.(),
        unregisterKeyboard: host._settingsPanelKeyOff,
        sync: () => syncSettingsPanelControls.call(host),
        syncRunCard: () => syncRunCardControls.call(host),
        syncSdkSetup: () => syncSdkSetupControls.call(host),
        cleanup: () => hideSettingsPanel.call(host),
    };
}

/** Framing the Settings controls show: the host's latest unsaved choice, else the saved value. */
function shownReferenceFraming(host) {
    const shown = host._referenceFramingDisplay;
    return {
        fitMode: shown?.fitMode ?? host._referenceFitMode ?? DEFAULT_REFERENCE_FIT_MODE,
        cropPosition: shown?.cropPosition ?? host._referenceCropPosition ?? DEFAULT_REFERENCE_CROP_POSITION,
    };
}

/** The run card's own controls, alone: using the card must not reset a field being typed in. */
function syncRunCardControls() {
    const { runStatus, resetRunCardPosition } = this._settingsPanelControls || {};
    const { show, position } = this._settings.notifications.runCard;
    if (runStatus) {
        runStatus.value = show;
        runStatus._sonderSyncTitle?.();
    }
    if (resetRunCardPosition) resetRunCardPosition.disabled = !position.canvas && !position.editor;
}

function syncSettingsPanelControls() {
    if (!this._settingsPanelControls) return;
    const controls = this._settingsPanelControls;
    if (controls.scaleToolbarLabel) controls.scaleToolbarLabel.textContent = `${Math.round(this._settings.layout.scaleToolbar * 100)}%`;
    if (controls.scaleTrackHeadersLabel) controls.scaleTrackHeadersLabel.textContent = `${Math.round(this._settings.layout.scaleTrackHeaders * 100)}%`;
    if (controls.scaleTimelineLabel) controls.scaleTimelineLabel.textContent = `${Math.round(this._settings.layout.scaleTimeline * 100)}%`;
    if (controls.scaleGalleryLabel) controls.scaleGalleryLabel.textContent = `${Math.round(this._settings.layout.scaleGallery * 100)}%`;
    if (controls.scaleControlsLabel) controls.scaleControlsLabel.textContent = `${Math.round(this._settings.layout.scaleControls * 100)}%`;
    if (controls.controlsView) controls.controlsView.value = this._settings.controls.view;
    if (controls.controlsShowAdvanced) controls.controlsShowAdvanced.checked = !!this._settings.controls.showAdvanced;
    if (controls.controlsShowNotes) controls.controlsShowNotes.checked = this._settings.controls.showNotes !== false;
    if (controls.linkedVideoAudioDrop) controls.linkedVideoAudioDrop.checked = this._settings.timelineBehavior.linkedVideoAudioDrop !== false;
    if (controls.restoreTakePlacement) controls.restoreTakePlacement.checked = this._settings.timelineBehavior.restoreTakePlacement !== false;
    if (controls.snappingEnabled) controls.snappingEnabled.checked = !!this._settings.timelineBehavior.snappingEnabled;
    if (controls.snapThreshold) controls.snapThreshold.value = String(this._settings.timelineBehavior.snapThreshold);
    if (controls.snapPlayhead) controls.snapPlayhead.checked = !!this._settings.timelineBehavior.snapPlayhead;
    if (controls.snapRazor) controls.snapRazor.checked = !!this._settings.timelineBehavior.snapRazor;
    for (const option of SNAP_TARGET_OPTIONS) {
        const control = controls[`snapTarget_${option.key}`];
        if (control) control.checked = !!this._settings.timelineBehavior.snapTargets[option.key];
    }
    if (controls.timecodeMode) controls.timecodeMode.value = this._settings.timelineBehavior.timecodeMode;
    if (controls.loopSelection) controls.loopSelection.checked = !!this._settings.playback.loopSelection;
    if (controls.autoScrollPlayhead) controls.autoScrollPlayhead.checked = !!this._settings.playback.autoScrollPlayhead;
    if (controls.returnToPlaybackStart) controls.returnToPlaybackStart.checked = !!this._settings.playback.returnToPlaybackStart;
    if (controls.playbackResolution) controls.playbackResolution.value = this._settings.playback.resolution;
    if (controls.prebufferEnabled) controls.prebufferEnabled.checked = !!this._settings.playback.prebufferEnabled;
    if (controls.prebufferLookaheadMs) controls.prebufferLookaheadMs.value = String(this._settings.playback.prebufferLookaheadMs);
    if (controls.prebufferBoundaryDepth) controls.prebufferBoundaryDepth.value = String(this._settings.playback.prebufferBoundaryDepth);
    if (controls.prebufferMaxEntries) controls.prebufferMaxEntries.value = String(this._settings.playback.prebufferMaxEntries);
    if (controls.decodeConcurrency) controls.decodeConcurrency.value = String(this._settings.playback.decodeConcurrency);
    if (controls.waveformAccent) controls.waveformAccent.value = this._settings.appearance.waveformAccent;
    if (controls.timelineBrightness) controls.timelineBrightness.value = String(this._settings.appearance.timelineBrightness);
    if (controls.timelineBrightnessLabel) controls.timelineBrightnessLabel.textContent = `${this._settings.appearance.timelineBrightness}%`;
    if (controls.clipLabelMode) controls.clipLabelMode.value = this._settings.appearance.clipLabelMode;
    if (controls.clipLabelVerticalAlign) controls.clipLabelVerticalAlign.value = this._settings.appearance.clipLabelVerticalAlign;
    if (controls.clipLabelHorizontalAlign) controls.clipLabelHorizontalAlign.value = this._settings.appearance.clipLabelHorizontalAlign;
    if (controls.timelineFavoriteStars) controls.timelineFavoriteStars.checked = this._settings.appearance.timelineFavoriteStars !== false;
    if (controls.sceneOutline) controls.sceneOutline.checked = this._settings.appearance.sceneOutline !== false;
    for (const tintKey of VARIABLE_TRACK_TYPES) {
        const tintInput = controls[`laneTintOverride_${tintKey}`];
        if (tintInput) {
            const stored = this._settings.appearance.laneTintOverrides?.[tintKey] || "";
            tintInput.value = stored || "#000000";
            tintInput.dataset.active = stored ? "1" : "0";
        }
    }
    if (controls.editorMarginTop) controls.editorMarginTop.value = String(this._settings.appearance.editorMargins?.top ?? 0);
    if (controls.editorMarginBottom) controls.editorMarginBottom.value = String(this._settings.appearance.editorMargins?.bottom ?? 0);
    if (controls.editorMarginSides) controls.editorMarginSides.value = String(this._settings.appearance.editorMargins?.sides ?? 0);
    if (controls.takePlacementMode) controls.takePlacementMode.value = this._settings.render?.takePlacementMode ?? "trimmed";
    if (controls.linkedTakePlacement) controls.linkedTakePlacement.checked = this._settings.render?.linkedTakePlacement !== false;
    if (controls.takePlacementMuted) controls.takePlacementMuted.checked = !!this._settings.render?.takePlacementMuted;
    if (controls.keepTakePadding) controls.keepTakePadding.checked = this._settings.render?.keepTakePadding === true;
    if (controls.defaultSavePreset) {
        controls.defaultSavePreset.value = this._settings.render?.defaultSavePreset ?? DEFAULT_SAVE_PRESET;
        controls.defaultSavePreset._sonderSyncTitle?.();
    }
    if (controls.renderCacheUsageLabel) {
        const projectName = this._renderCacheProjectName;
        const usage = this._renderCacheUsage;
        if (!projectName) {
            controls.renderCacheUsageLabel.textContent = "Open a project to view cache usage.";
        } else if (!usage) {
            controls.renderCacheUsageLabel.textContent = "Calculating…";
        } else {
            const count = Math.max(0, Number(usage.entry_count) || 0);
            const stores = `${count} ${count === 1 ? "store" : "stores"}`;
            const overage = Math.max(0, Number(usage.over_budget_bytes) || 0);
            const pending = usage.pending === true ? " Cleanup will retry when execution is idle." : "";
            const over = overage > 0 ? ` ${formatRenderCacheBytes(overage)} over budget.` : "";
            controls.renderCacheUsageLabel.textContent = `${formatRenderCacheBytes(usage.size_bytes)} across ${stores}.${over}${pending}`;
        }
        if (controls.clearRenderCacheButton) {
            controls.clearRenderCacheButton.disabled = !projectName || !usage || Number(usage.size_bytes) <= 0;
        }
    }
    if (controls.proxyPreset) syncProxyControls.call(this, controls);
    if (controls.guideSnapshotMaxLongEdge) controls.guideSnapshotMaxLongEdge.value = String(this._settings.guides?.guideSnapshotMaxLongEdge ?? 0);
    if (controls.hoverPreviewEnabled) controls.hoverPreviewEnabled.checked = this._settings.guides?.hoverPreviewEnabled ?? true;
    if (controls.hoverPreviewSize) controls.hoverPreviewSize.value = String(this._guideHoverPreviewSize());
    if (controls.guideCollisionAutoOffset) controls.guideCollisionAutoOffset.checked = this._guideCollisionAutoOffset !== false;
    for (const sync of controls._syncPresetNumberControls || []) {
        sync();
    }
    syncRunCardControls.call(this);
    if (controls.systemNotifications) controls.systemNotifications.checked = this._settings.notifications.systemNotifications && notifyAllowed();
    if (controls.toastDurationMs) controls.toastDurationMs.value = String(this._settings.notifications.toastDurationMs);
    if (controls.errorToastDurationMs) controls.errorToastDurationMs.value = String(this._settings.notifications.errorToastDurationMs);
    if (controls.trashRetentionDays) controls.trashRetentionDays.value = String(this._trashRetentionDays());
    if (controls.galleryStickyFolderHeaders) controls.galleryStickyFolderHeaders.checked = this._settings.gallery?.stickyFolderHeaders !== false;
    if (controls.galleryPreloadFollowingAssets) controls.galleryPreloadFollowingAssets.value = String(this._settings.gallery.preloadFollowingAssets);
    if (controls.galleryPreloadNewAssets) controls.galleryPreloadNewAssets.checked = this._settings.gallery.preloadNewAssets !== false;
    if (controls.galleryMaxCachedProvenanceDetails) controls.galleryMaxCachedProvenanceDetails.value = String(this._settings.gallery.maxCachedProvenanceDetails);
    if (controls.batchRenderMaxFramesPerChunk) controls.batchRenderMaxFramesPerChunk.value = String(this._settings.batchRender.maxFramesPerChunk);
    if (controls.defaultProjectFps) controls.defaultProjectFps.value = String(this._settings.projectDefaults.fps);
    if (controls.defaultProjectWidth) controls.defaultProjectWidth.value = String(this._settings.projectDefaults.width);
    if (controls.defaultProjectHeight) controls.defaultProjectHeight.value = String(this._settings.projectDefaults.height);
    if (controls.defaultSceneDuration) controls.defaultSceneDuration.value = String(this._settings.projectDefaults.newSceneDuration);
    if (controls.defaultGuideStrength) controls.defaultGuideStrength.value = String(this._settings.projectDefaults.defaultGuideStrength);
    if (controls.defaultMotionDriverStrength) controls.defaultMotionDriverStrength.value = String(this._settings.projectDefaults.defaultMotionDriverStrength);
    if (controls.defaultFitMode) controls.defaultFitMode.value = this._settings.projectDefaults.defaultFitMode || DEFAULT_EDITOR_SETTINGS.projectDefaults.defaultFitMode;
    if (controls.defaultCropPosition) controls.defaultCropPosition.value = this._settings.projectDefaults.defaultCropPosition || "center";
    if (controls.defaultTemplateId) controls.defaultTemplateId.value = this._settings.projectDefaults.defaultTemplateId || "free";
    if (controls.gallerySortMode) controls.gallerySortMode.value = this._settings.gallery.sortMode;
    if (controls.galleryInspectorCollapsed) controls.galleryInspectorCollapsed.checked = !!this._settings.gallery.inspectorCollapsed;
    if (controls.galleryThumbnailSize) controls.galleryThumbnailSize.value = this._settings.gallery.thumbnailSize;
    if (controls.galleryArtifactInspectorExpanded) controls.galleryArtifactInspectorExpanded.checked = !!this._settings.gallery.artifactInspectorExpanded;
    if (controls.thumbnailRepairButton) {
        const projectName = this._thumbnailRepairProjectName || "";
        const repairState = this._thumbnailBulkRepairState?.() || null;
        const ownsRepair = !!repairState && repairState.ownerId === this._thumbnailRepairOwnerId;
        const preflighting = this._thumbnailRepairPreflight === true;
        if (controls.thumbnailRepairStatus) {
            if (!projectName) {
                controls.thumbnailRepairStatus.textContent = "Open a project to inspect its thumbnail cache.";
            } else if (preflighting) {
                controls.thumbnailRepairStatus.textContent = `Inspecting ${projectName}…`;
            } else if (repairState) {
                controls.thumbnailRepairStatus.textContent = `${repairState.completed}/${repairState.total} complete for ${repairState.projectId}.`;
            } else {
                controls.thumbnailRepairStatus.textContent = `Current project: ${projectName}`;
            }
        }
        controls.thumbnailRepairButton.textContent = preflighting
            ? "Inspecting…"
            : (ownsRepair ? "Cancel Regeneration" : (repairState ? "Regeneration Running…" : "Regenerate Missing Thumbnails…"));
        controls.thumbnailRepairButton.disabled = preflighting || !projectName || (!!repairState && !ownsRepair);
        controls.thumbnailRepairButton.style.cssText = chromeButtonCss({
            variant: ownsRepair ? "warning" : "primary",
            padding: "5px 10px",
            fontSize: "10px",
            radius: "6px",
        });
    }
    if (controls.promptChannelTemplate && this._channelTemplate) {
        controls.promptChannelTemplate.value = this._channelTemplate().id;
    }
    if (controls.promptSectionDelimiter) controls.promptSectionDelimiter.value = String(this._promptSectionDelimiter ?? ".");
    if (controls.promptFrameThreshold) controls.promptFrameThreshold.value = String(this._promptFrameThreshold ?? 10);
    if (controls.referenceProsePolicy) controls.referenceProsePolicy.value = this._referenceProsePolicy || "drop";
    if (controls.referenceFrameThreshold) controls.referenceFrameThreshold.value = String(this._referenceFrameThreshold ?? 0);
    const framing = shownReferenceFraming(this);
    if (controls.referenceFitMode) controls.referenceFitMode.value = framing.fitMode;
    if (controls.referenceCropPosition) {
        controls.referenceCropPosition.value = framing.cropPosition;
        controls.referenceCropPosition.parentElement.parentElement.hidden = framing.fitMode !== "cover";
        controls.referenceCropPosition.parentElement.parentElement.style.display =
            framing.fitMode === "cover" ? "flex" : "none";
    }
    if (controls.allowExternalProjectLinks) {
        const resolved = this._serverSettingsLoaded === true;
        const enabled = this._serverSettings?.allow_external_project_links === true;
        // Turning links on is machine-only; turning them off removes trust and stays open.
        const refused = resolved && this._serverSettings?.can_manage === false && !enabled;
        controls.allowExternalProjectLinks.disabled = !resolved || refused;
        controls.allowExternalProjectLinks.checked = enabled;
        controls.allowExternalProjectLinks.title = !resolved
            ? "Loading server setting…"
            : refused ? MACHINE_ONLY_MESSAGE : "";
    }
    if (controls.shareProjectsBetweenServers) {
        // Open to every client in both directions: it grants no trust (see the route).
        const resolved = this._serverSettingsLoaded === true;
        controls.shareProjectsBetweenServers.disabled = !resolved;
        controls.shareProjectsBetweenServers.checked = this._serverSettings?.share_projects_between_servers === true;
        controls.shareProjectsBetweenServers.title = resolved ? "" : "Loading server setting…";
    }
    if (controls.sdkShowLauncherButton) controls.sdkShowLauncherButton.checked = !!this._settings.sdk?.showLauncherButton;
    syncSdkSetupControls.call(this, controls);
    this._renderModelTemplateSettings?.();
    this._renderPromptChannelTemplateSettings?.();
}

// Settings → Proxies. The host reads `GET /proxies` (`_proxyOverview`); the selects
// show a choice still saving (`_proxySettingsShown`).
function proxyUsageText(overview) {
    const count = Math.max(0, Number(overview?.total?.count) || 0);
    const parts = [`${count} ${count === 1 ? "proxy" : "proxies"} · ${formatProxyBytes(overview?.total?.bytes)}`];
    const queue = overview?.queue || {};
    // Decided builds only: `pending` also counts videos still being checked, most of
    // which never need a proxy.
    const builds = Math.max(0, Number(queue.builds ?? queue.pending) || 0);
    if (queue.building) parts.push("1 building");
    if (builds) {
        parts.push(Number(queue.waiting_idle) > 0 && !queue.building
            ? `${builds} waiting for ComfyUI to be idle`
            : `${builds} to build`);
    }
    return parts.join(" · ");
}

function syncProxyControls(controls) {
    const shown = this._proxySettingsShown;
    const overview = this._proxyOverview;
    for (const [select, value] of [[controls.proxyPreset, shown?.preset], [controls.proxyTiming, shown?.timing]]) {
        // Only on a real change: a refresh must not disturb a list the user has open.
        if (value && select.value !== value) select.value = value;
        select.disabled = !shown;
        select._sonderSyncTitle?.();
    }
    const name = this._proxyProjectName;
    const failed = !shown && this._proxyOverviewFailed;
    controls.proxyUsageLabel.textContent = !name
        ? "Open a project to manage its proxies."
        : failed ? "Proxy details could not be loaded. Close and reopen Settings to try again."
            : !shown ? "Calculating…" : proxyUsageText(overview);
    const unavailable = !name ? "Open a project first." : failed ? "Proxy details could not be loaded." : "Loading…";
    setButtonDisabled(controls.proxyRegenerateButton, !shown);
    controls.proxyRegenerateButton.title = shown ? "" : unavailable;
    const anyProxies = Number(overview?.total?.count) > 0;
    setButtonDisabled(controls.proxyDeleteButton, !shown || !anyProxies);
    controls.proxyDeleteButton.title = !shown ? unavailable : anyProxies ? "" : "This project has no proxies.";
}

const SDK_MESSAGE_COLORS = {
    error: COLORS.dangerText,
    warning: COLORS.warningText,
    detail: COLORS.textDim,
    code: COLORS.textSecondary,
};

// Settings → Sonder App: the host owns the setup state (sdk_setup_client.js).
// Its own sync, so a status poll repaints only this section, never the
// template forms elsewhere in the panel.
function syncSdkSetupControls(controls = this._settingsPanelControls) {
    if (!controls?.sdkStatusLine) return;
    const setup = this._sdkSetup || {};
    const view = describeSdkSetup(setup.status, { requesting: setup.requesting, error: setup.error });
    controls.sdkStatusLine.textContent = view.line;
    controls.sdkStatusLine.style.color = view.tone === "error" ? COLORS.dangerText
        : view.tone === "pending" ? COLORS.warningText : COLORS.textSecondary;
    for (const [button, state] of [[controls.sdkInstallButton, view.install], [controls.sdkUninstallButton, view.uninstall]]) {
        setButtonDisabled(button, state.disabled);
        button.title = state.title;
    }
    controls.sdkMessages.replaceChildren(...view.messages.map((message) => {
        const line = document.createElement(message.tone === "code" ? "code" : "div");
        line.textContent = message.text;
        line.style.cssText = `
            display: block;
            color: ${SDK_MESSAGE_COLORS[message.tone] || COLORS.textDim};
            font-size: 10px;
            line-height: 1.45;
            overflow-wrap: anywhere;
            ${message.tone === "code" ? `font-family: ${FONT.mono}; user-select: all; background: ${COLORS.panel}; border: 1px solid ${COLORS.borderSoft}; border-radius: 4px; padding: 4px 6px;` : ""}
        `;
        return line;
    }));
    controls.sdkMessages.style.display = view.messages.length ? "flex" : "none";
}

function showSettingsPanel() {
    if (this._settingsPanelEl) return;

    const backdrop = document.createElement("div");
    backdrop.style.cssText = `
        position: fixed; inset: 0; z-index: 10001;
        background: rgba(7,10,14,0.78);
        display: flex; align-items: center; justify-content: center;
        padding: 24px;
    `;

    const panel = document.createElement("div");
    panel.style.cssText = `${chromeOverlayPanelCss({ width: "min(860px, 96vw)", maxWidth: "860px", maxHeight: "min(780px, 88vh)", padding: "0", fontFamily: "'Segoe UI', Arial, sans-serif" })}`;

    const header = document.createElement("div");
    header.style.cssText = `
        display: flex; align-items: center; justify-content: space-between;
        padding: 18px 22px 14px;
        border-bottom: 1px solid ${COLORS.border};
        position: sticky; top: 0; background: ${COLORS.panel}; z-index: 1;
    `;
    const titleWrap = document.createElement("div");
    titleWrap.innerHTML = `
        <div style="font-size:15px;font-weight:700;color:#fff;">Editor Settings</div>
        <div style="font-size:11px;color:#909090;margin-top:3px;">Most settings are browser-local; project-wide controls are labeled inline.</div>
    `;
    const closeBtn = document.createElement("button");
    closeBtn.textContent = "Close";
    closeBtn.style.cssText = chromeButtonCss({ variant: "subtle", padding: "6px 12px", fontSize: "11px", radius: "7px" });
    closeBtn.addEventListener("click", () => this._hideSettingsPanel());
    header.append(titleWrap, closeBtn);
    panel.appendChild(header);

    const body = document.createElement("div");
    body.style.cssText = `
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
        gap: 14px;
        padding: 18px 22px 22px;
    `;
    panel.appendChild(body);

    this._settingsPanelControls = {};
    const controls = this._settingsPanelControls;
    controls._syncPresetNumberControls = [];

    const updateCategory = (category, key, value) => {
        this._updateSettings({
            [category]: {
                [key]: value,
            },
        });
    };

    const createSection = (title, description, id = "") => {
        const section = document.createElement("section");
        if (id) section.dataset.settingsSection = id;
        section.style.cssText = `
            background: ${COLORS.panelRaised};
            border: 1px solid ${COLORS.border};
            border-radius: 10px;
            padding: 14px 14px 12px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            align-self: start;
        `;
        const heading = document.createElement("div");
        heading.innerHTML = `
            <div style="font-size:12px;font-weight:700;color:#f0f0f0;letter-spacing:0.02em;">${title}</div>
            <div style="font-size:10px;color:#888;margin-top:2px;line-height:1.35;">${description}</div>
        `;
        section.appendChild(heading);
        body.appendChild(section);
        return section;
    };

    const createRow = (section, label, description) => {
        const row = document.createElement("div");
        row.style.cssText = `
            display: flex; align-items: center; justify-content: space-between;
            gap: 12px; padding: 8px 0; border-top: 1px solid ${COLORS.borderSoft};
        `;
        const labelWrap = document.createElement("div");
        labelWrap.style.cssText = "flex: 1; min-width: 0;";
        labelWrap.innerHTML = `
            <div style="color:#ddd;font-size:11px;line-height:1.35;">${label}</div>
            <div style="color:#777;font-size:10px;line-height:1.35;margin-top:1px;">${description}</div>
        `;
        const controlWrap = document.createElement("div");
        controlWrap.style.cssText = "display:flex;align-items:center;gap:8px;flex-shrink:0;";
        row.append(labelWrap, controlWrap);
        section.appendChild(row);
        return controlWrap;
    };

    const addSectionReset = (section, label, description, applyReset) => {
        const controlWrap = createRow(section, label, description);
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "Reset Section";
        button.style.cssText = chromeButtonCss({ variant: "subtle", padding: "5px 12px", fontSize: "11px", radius: "6px" });
        button.addEventListener("click", () => {
            applyReset?.();
            syncSettingsPanelControls.call(this);
        });
        controlWrap.appendChild(button);
        return button;
    };

    const createCheckbox = (section, key, label, description, getter, onChange) => {
        const controlWrap = createRow(section, label, description);
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = !!getter();
        checkbox.addEventListener("change", () => onChange(checkbox.checked));
        controlWrap.appendChild(checkbox);
        controls[key] = checkbox;
        return checkbox;
    };

    const createSelect = (section, key, label, description, options, getter, onChange) => {
        const controlWrap = createRow(section, label, description);
        const select = document.createElement("select");
        select.style.cssText = `${chromeInputCss({ fontSize: "11px", padding: "4px 8px", textAlign: "left" })} min-width: 126px;`;
        for (const option of options) {
            const el = document.createElement("option");
            el.value = option.value;
            el.textContent = option.label;
            if (option.description) el.title = option.description;
            select.appendChild(el);
        }
        const syncTitle = () => {
            const selected = options.find((option) => option.value === select.value);
            select.title = selected?.description || description || "";
        };
        select.value = getter();
        syncTitle();
        select._sonderSyncTitle = syncTitle;
        select.addEventListener("change", () => {
            syncTitle();
            onChange(select.value);
        });
        controlWrap.appendChild(select);
        controls[key] = select;
        return select;
    };

    const createNumberInput = (section, key, label, description, config) => {
        const controlWrap = createRow(section, label, description);
        const input = document.createElement("input");
        input.type = "number";
        input.min = String(config.inputMin ?? config.min);
        input.max = String(config.inputMax ?? config.max);
        input.step = String(config.inputStep ?? config.step ?? 1);
        input.value = String(config.getter());
        input.style.cssText = `${chromeInputCss({ width: "86px", fontSize: "11px", padding: "4px 8px", textAlign: "right" })}`;
        input.addEventListener("change", () => {
            const numeric = Number(input.value);
            const fallback = config.getter();
            const nextValue = Number.isFinite(numeric) ? numeric : fallback;
            config.onChange(nextValue);
        });
        controlWrap.appendChild(input);
        controls[key] = input;
        return input;
    };

    const createPresetNumberInput = (section, key, label, description, config) => {
        const controlWrap = createRow(section, label, description);
        controlWrap.style.flexDirection = "column";
        controlWrap.style.alignItems = "flex-end";
        const inputRow = document.createElement("div");
        inputRow.style.cssText = "display:flex;align-items:center;gap:8px;";

        const select = document.createElement("select");
        select.style.cssText = `${chromeInputCss({ fontSize: "11px", padding: "4px 8px", textAlign: "left" })} min-width: 126px;`;
        for (const option of config.options) {
            const el = document.createElement("option");
            el.value = option.value;
            el.textContent = option.label;
            select.appendChild(el);
        }
        const customOption = document.createElement("option");
        customOption.value = "custom";
        customOption.textContent = "Custom";
        select.appendChild(customOption);

        const input = document.createElement("input");
        input.type = "number";
        input.min = String(config.min);
        input.max = String(config.max);
        input.step = String(config.step ?? 1);
        input.style.cssText = `${chromeInputCss({ width: "92px", fontSize: "11px", padding: "4px 8px", textAlign: "right" })}`;

        const coerce = (value) => {
            if (value === null && config.allowNull) return null;
            const numeric = Number(value);
            if (!Number.isFinite(numeric)) return undefined;
            const clamped = Math.max(config.min, Math.min(config.max, numeric));
            return config.integer ? Math.round(clamped) : clamped;
        };
        const formatValue = (value) => {
            if (value === null || value === undefined) return String(config.customDefault ?? config.min);
            if (typeof config.formatInput === "function") return String(config.formatInput(value));
            return config.integer ? String(Math.round(value)) : String(value);
        };
        const presetValueFor = (value) => {
            if (value === null && config.allowNull) return "unlimited";
            const normalized = coerce(value);
            if (normalized === undefined) return "custom";
            const preset = config.options.find((option) => {
                if (option.value === "unlimited") return false;
                const optionValue = coerce(option.value);
                return optionValue !== undefined && optionValue === normalized;
            });
            return preset ? preset.value : "custom";
        };
        const currentValue = () => {
            const value = config.getter();
            if (value === null && config.allowNull) return null;
            const normalized = coerce(value);
            return normalized === undefined ? coerce(config.customDefault) : normalized;
        };
        // The persisted number alone cannot distinguish a chosen preset from a
        // user-edited custom number that happens to match a preset.
        let suffix = null;
        let customSelected = presetValueFor(config.getter()) === "custom";
        const sync = () => {
            const value = currentValue();
            const valueDerivedPreset = presetValueFor(value);
            if (valueDerivedPreset === "custom") customSelected = true;
            const selectedPreset = customSelected ? "custom" : valueDerivedPreset;
            select.value = selectedPreset;
            const showCustom = selectedPreset === "custom";
            input.style.display = showCustom ? "" : "none";
            if (suffix) suffix.style.display = showCustom ? "" : "none";
            input.value = formatValue(value === null ? coerce(config.customDefault) : value);
        };

        select.addEventListener("change", () => {
            if (select.value === "custom") {
                customSelected = true;
                sync();
                return;
            }
            customSelected = false;
            if (select.value === "unlimited") {
                config.onChange(null);
                sync();
                return;
            }
            const nextValue = coerce(select.value);
            if (nextValue !== undefined) {
                config.onChange(nextValue);
            }
            sync();
        });
        input.addEventListener("change", () => {
            const parsed = typeof config.parseInput === "function"
                ? config.parseInput(input.value)
                : input.value;
            const nextValue = coerce(parsed);
            config.onChange(nextValue === undefined ? (currentValue() ?? coerce(config.customDefault)) : nextValue);
            sync();
        });

        inputRow.append(select, input);
        if (config.inputSuffix) {
            suffix = document.createElement("span");
            suffix.textContent = config.inputSuffix;
            suffix.style.cssText = "font-size:10px;color:#8f98a3;";
            inputRow.appendChild(suffix);
        }
        controlWrap.appendChild(inputRow);
        controls[`${key}Preset`] = select;
        controls[`${key}Custom`] = input;
        controls._syncPresetNumberControls.push(sync);
        sync();
        return { select, input };
    };

    const createScaleRow = (section, key, label, description, getter) => {
        const controlWrap = createRow(section, label, description);
        const downBtn = document.createElement("button");
        downBtn.textContent = "-";
        downBtn.style.cssText = chromeButtonCss({ variant: "subtle", padding: "3px 9px", fontSize: "13px", radius: "6px", lineHeight: "1" });
        downBtn.addEventListener("click", () => this._setScale(key, getter() - 0.1));

        const valueLabel = document.createElement("span");
        valueLabel.style.cssText = "font-size:11px;color:#cfcfcf;min-width:42px;text-align:center;";
        valueLabel.textContent = `${Math.round(getter() * 100)}%`;
        controls[`scale${key}Label`] = valueLabel;

        const upBtn = document.createElement("button");
        upBtn.textContent = "+";
        upBtn.style.cssText = chromeButtonCss({ variant: "subtle", padding: "3px 9px", fontSize: "13px", radius: "6px", lineHeight: "1" });
        upBtn.addEventListener("click", () => this._setScale(key, getter() + 0.1));

        controlWrap.append(downBtn, valueLabel, upBtn);
    };

    const setSelectOptions = (select, options, selectedValue) => {
        if (!select) return;
        select.innerHTML = "";
        for (const option of options) {
            const el = document.createElement("option");
            el.value = option.value;
            el.textContent = option.label;
            select.appendChild(el);
        }
        select.value = Array.from(select.options).some((option) => option.value === String(selectedValue))
            ? String(selectedValue)
            : (options[0]?.value ?? "");
    };

    const parseDraftNumber = (value, integer = true) => {
        if (value === "" || value == null) return undefined;
        const numeric = Number(value);
        if (!Number.isFinite(numeric)) return undefined;
        return integer ? Math.round(numeric) : numeric;
    };

    const makeUniqueTemplateId = (name, existingId = "") => {
        const base = String(name || "")
            .trim()
            .toLowerCase()
            .replace(/[^a-z0-9]+/g, "-")
            .replace(/^-+|-+$/g, "") || "custom-template";
        const usedIds = new Set(getAllModelTemplates(this._settings).map((template) => template.id).filter((id) => id !== existingId));
        let candidate = base;
        let suffix = 2;
        while (usedIds.has(candidate)) {
            candidate = `${base}-${suffix}`;
            suffix += 1;
        }
        return candidate;
    };

    const templateOptions = () => getAllModelTemplates(this._settings).map((template) => ({
        value: template.id,
        label: template.name,
    }));

    const modelTemplatesSection = createSection(
        "Model Templates",
        "Manage model-specific parameter constraints and choose which template new projects should start with."
    );
    const templateList = document.createElement("div");
    templateList.style.cssText = "display:flex;flex-direction:column;gap:8px;";
    const templateFormHost = document.createElement("div");
    templateFormHost.style.cssText = "display:flex;flex-direction:column;gap:8px;";
    modelTemplatesSection.append(templateList, templateFormHost);

    this._renderModelTemplateSettings = () => {
        const formState = this._templateFormState || { expanded: false, editId: "" };
        const templates = getAllModelTemplates(this._settings);
        const customTemplates = this._settings.modelTemplates.customTemplates || [];
        templateList.innerHTML = "";
        templateFormHost.innerHTML = "";

        if (controls.defaultTemplateId) {
            setSelectOptions(controls.defaultTemplateId, templateOptions(), this._settings.projectDefaults.defaultTemplateId || "free");
        }

        for (const template of templates) {
            const card = document.createElement("div");
            card.style.cssText = `
                border: 1px solid ${COLORS.borderSoft};
                border-radius: 8px;
                padding: 10px 11px;
                display: flex;
                flex-direction: column;
                gap: 7px;
                background: ${COLORS.panelMuted};
            `;

            const head = document.createElement("div");
            head.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:10px;";
            const nameWrap = document.createElement("div");
            const isOverriddenBuiltin = template.builtIn && !!this._settings.modelTemplates?.builtinOverrides?.[template.id];
            const badge = template.builtIn ? (isOverriddenBuiltin ? "Built-in (edited)" : "Built-in") : "Custom";
            const nameEl = document.createElement("div");
            nameEl.style.cssText = `font-size:11px;font-weight:700;color:${COLORS.text};`;
            nameEl.textContent = template.name;
            const badgeEl = document.createElement("div");
            badgeEl.style.cssText = `font-size:10px;color:${COLORS.textMuted};`;
            badgeEl.textContent = `${badge}${template.id === this._templateId ? " • Active Project Template" : ""}`;
            nameWrap.append(nameEl, badgeEl);
            head.appendChild(nameWrap);

            // `free` is the no-op template — no edit/reset. Built-ins are editable
            // (writes a browser-local override) with Reset shown once overridden.
            if (!template.builtIn || template.id !== "free") {
                const actions = document.createElement("div");
                actions.style.cssText = "display:flex;gap:6px;";

                const editBtn = document.createElement("button");
                editBtn.textContent = "Edit";
                editBtn.style.cssText = chromeButtonCss({ variant: "subtle", padding: "4px 9px", fontSize: "10px", radius: "6px" });
                editBtn.addEventListener("click", () => {
                    this._templateFormState = { expanded: true, editId: template.id };
                    this._renderModelTemplateSettings?.();
                });
                actions.appendChild(editBtn);

                if (!template.builtIn) {
                    const deleteBtn = document.createElement("button");
                    deleteBtn.textContent = "Delete";
                    deleteBtn.style.cssText = chromeButtonCss({ variant: "danger", padding: "4px 9px", fontSize: "10px", radius: "6px" });
                    deleteBtn.addEventListener("click", async () => {
                        this._templateFormState = { expanded: false, editId: "" };
                        await this._deleteCustomModelTemplate(template.id);
                        this._renderModelTemplateSettings?.();
                    });
                    actions.appendChild(deleteBtn);
                } else if (isOverriddenBuiltin) {
                    const resetBtn = document.createElement("button");
                    resetBtn.textContent = "Reset";
                    resetBtn.title = "Reset this built-in template to its default values";
                    resetBtn.style.cssText = chromeButtonCss({ variant: "danger", padding: "4px 9px", fontSize: "10px", radius: "6px" });
                    resetBtn.addEventListener("click", () => {
                        this._templateFormState = { expanded: false, editId: "" };
                        this._updateSettings({ modelTemplates: { builtinOverrides: { [template.id]: null } } });
                    });
                    actions.appendChild(resetBtn);
                }

                head.appendChild(actions);
            }

            const summary = document.createElement("div");
            summary.style.cssText = "font-size:10px;color:#9ca9b5;line-height:1.45;";
            const summaryParts = [];
            if (template.id !== "free") {
                const dimStep = template.hard?.dimensionStep;
                if (dimStep > 0) {
                    summaryParts.push(`÷${dimStep}${template.hard?.evenLatentDimensions ? " (even latent)" : ""}`);
                }
                const frameStep = template.hard?.frameStep;
                if (frameStep > 1) {
                    summaryParts.push(`frames ${describeConstraintFormula({ step: frameStep, offset: template.hard?.frameOffset || 0 })}`);
                }
                const fpsValues = getTemplateFpsValues(template);
                if (fpsValues.length) summaryParts.push(`fps ${fpsValues.join("/")}`);
                const audioGrid = getAudioConstraint(template);
                if (audioGrid) summaryParts.push(`audio ${audioGrid.rate / 1000} kHz / ${audioGrid.block}`);
                const minDim = template.soft?.minDimension;
                if (minDim > 0) summaryParts.push(`min ${minDim}px`);
                const recRes = template.soft?.recommendedRes;
                if (Array.isArray(recRes) && recRes.length) {
                    summaryParts.push(`rec ${recRes.map((pair) => `~${pair[0]}×${pair[1]}`).join(", ")}`);
                }
                const maxRes = template.soft?.maxRes;
                if (Array.isArray(maxRes)) summaryParts.push(`max ~${maxRes[0]}×${maxRes[1]}`);
                const band = template.soft?.recommendedDuration;
                if (band) summaryParts.push(`~${band.minSec}–${band.maxSec}s`);
            }
            summary.textContent = summaryParts.join(" | ") || "No constraints";

            card.append(head, summary);
            templateList.appendChild(card);
        }

        const formToggle = document.createElement("button");
        formToggle.textContent = formState.expanded ? "Cancel Template Edit" : "Add Custom Template";
        formToggle.style.cssText = chromeButtonCss({ variant: "subtle", padding: "5px 12px", fontSize: "11px", radius: "7px" });
        formToggle.addEventListener("click", () => {
            this._templateFormState = formState.expanded
                ? { expanded: false, editId: "" }
                : { expanded: true, editId: "" };
            this._renderModelTemplateSettings?.();
        });
        templateFormHost.appendChild(formToggle);

        if (!formState.expanded) {
            return;
        }

        const editingTemplate = customTemplates.find((template) => template.id === formState.editId)
            || (formState.editId && formState.editId !== "free" && isBuiltinModelTemplate(formState.editId)
                ? getTemplateById(formState.editId, this._settings)
                : null);
        const form = document.createElement("div");
        form.style.cssText = `
            border: 1px solid ${COLORS.border};
            border-radius: 8px;
            padding: 12px;
            display: flex;
            flex-direction: column;
            gap: 10px;
            background: ${COLORS.panelMuted};
        `;

        const title = document.createElement("div");
        title.style.cssText = "font-size:11px;font-weight:700;color:#eef3f8;";
        title.textContent = editingTemplate ? `Edit ${editingTemplate.name}` : "Add Custom Template";
        form.appendChild(title);

        const nameRow = document.createElement("div");
        nameRow.style.cssText = "display:flex;align-items:center;gap:8px;";
        const nameLabel = document.createElement("div");
        nameLabel.style.cssText = "font-size:10px;color:#92a0ad;min-width:90px;";
        nameLabel.textContent = "Template Name";
        const nameInput = document.createElement("input");
        nameInput.type = "text";
        nameInput.value = editingTemplate?.name || "";
        nameInput.placeholder = "My Model";
        nameInput.style.cssText = `${chromeInputCss({ fontSize: "11px", padding: "5px 8px", textAlign: "left" })} flex:1;`;
        nameRow.append(nameLabel, nameInput);
        form.appendChild(nameRow);

        // ── Form field helpers ──────────────────────────────────────
        const fieldLabelCss = "font-size:10px;color:#92a0ad;min-width:130px;";
        const helpCss = "font-size:10px;color:#8f9cab;line-height:1.4;";
        const numInput = (value, placeholder, step = "1") => {
            const input = document.createElement("input");
            input.type = "number";
            input.step = step;
            input.value = value ?? "";
            input.placeholder = placeholder;
            input.style.cssText = chromeInputCss({ width: "72px", fontSize: "10px", padding: "4px 6px", textAlign: "right" });
            return input;
        };
        const textInput = (value, placeholder) => {
            const input = document.createElement("input");
            input.type = "text";
            input.value = value ?? "";
            input.placeholder = placeholder;
            input.style.cssText = `${chromeInputCss({ fontSize: "10px", padding: "4px 6px", textAlign: "left" })} flex:1;`;
            return input;
        };
        const labeledRow = (labelText, ...children) => {
            const row = document.createElement("div");
            row.style.cssText = "display:flex;align-items:center;gap:8px;";
            const label = document.createElement("div");
            label.style.cssText = fieldLabelCss;
            label.textContent = labelText;
            row.append(label, ...children);
            form.appendChild(row);
            return row;
        };
        const sectionHeader = (text, help) => {
            const header = document.createElement("div");
            header.style.cssText = "font-size:10px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:#c3d0dc;margin-top:6px;";
            header.textContent = text;
            form.appendChild(header);
            if (help) {
                const helpEl = document.createElement("div");
                helpEl.style.cssText = helpCss;
                helpEl.textContent = help;
                form.appendChild(helpEl);
            }
        };
        const fmtResList = (list) => Array.isArray(list) ? list.map((pair) => `${pair[0]}x${pair[1]}`).join(", ") : "";
        const fmtResPair = (pair) => Array.isArray(pair) ? `${pair[0]}x${pair[1]}` : "";
        // Lenient parsers — normalizeCustomTemplate re-validates everything on save.
        const parseFpsList = (value) => String(value || "")
            .split(/[,\s]+/).map((token) => Number(token)).filter((numeric) => Number.isFinite(numeric) && numeric > 0);
        const parseResPair = (value) => {
            const match = String(value || "").trim().match(/(\d+)\s*[x×,]\s*(\d+)/i);
            return match ? [Number(match[1]), Number(match[2])] : null;
        };
        const parseResList = (value) => String(value || "")
            .split(/[,;]+/).map((token) => parseResPair(token)).filter(Boolean);

        const hard = editingTemplate?.hard || {};
        const soft = editingTemplate?.soft || {};

        // ── Hard constraints ──
        sectionHeader("Hard Constraints", "Enforced by snapping — divisibility, the frame rule, and the fps allow-list.");
        const dimStepInput = numInput(hard.dimensionStep, "step");
        const dimOffsetInput = numInput(hard.dimensionOffset, "offset");
        labeledRow("Divisible by / offset", dimStepInput, dimOffsetInput);

        const evenLatentRow = document.createElement("label");
        evenLatentRow.style.cssText = "display:flex;align-items:center;gap:8px;font-size:10px;color:#d9e1e8;";
        const evenLatentInput = document.createElement("input");
        evenLatentInput.type = "checkbox";
        evenLatentInput.checked = hard.evenLatentDimensions === true;
        evenLatentRow.append(evenLatentInput, document.createTextNode("Even latent dimensions"));
        form.appendChild(evenLatentRow);

        const frameStepInput = numInput(hard.frameStep, "step");
        const frameOffsetInput = numInput(hard.frameOffset, "offset");
        labeledRow("Frame step / offset", frameStepInput, frameOffsetInput);
        const framePreview = document.createElement("div");
        framePreview.style.cssText = helpCss;
        form.appendChild(framePreview);
        const refreshFramePreview = () => {
            const step = parseDraftNumber(frameStepInput.value);
            const offset = parseDraftNumber(frameOffsetInput.value) ?? 0;
            const constraint = (step && step > 1) ? { step, offset } : null;
            framePreview.textContent = constraint
                ? `Formula: ${describeConstraintFormula(constraint)} | Sample: ${previewConstraintValues(constraint, 5).join(", ")}`
                : "Formula: Any";
        };
        frameStepInput.addEventListener("input", refreshFramePreview);
        frameOffsetInput.addEventListener("input", refreshFramePreview);
        refreshFramePreview();

        const fpsInput = textInput(Array.isArray(hard.fps) ? hard.fps.join(", ") : "", "24, 25, 48, 50");
        labeledRow("Allowed fps", fpsInput);

        // Audio grid: one value — Inherit (a built-in's own), Off, or a rate and block.
        // The form starts from the STORED value, never the effective one, so an
        // untouched save keeps what was there (a built-in edit keeps inheriting).
        const isBuiltinEdit = !!editingTemplate?.builtIn;
        const builtinBase = isBuiltinEdit ? getAllModelTemplates({}).find((t) => t.id === editingTemplate.id) : null;
        const builtinGrid = builtinBase ? getAudioConstraint(builtinBase) : null;
        const storedAudioGrid = (isBuiltinEdit
            ? this._settings?.modelTemplates?.builtinOverrides?.[editingTemplate.id]?.hard
            : editingTemplate?.hard)?.audioGrid;
        const audioModeSelect = document.createElement("select");
        audioModeSelect.style.cssText = chromeInputCss({ width: "150px", fontSize: "10px", padding: "4px 6px", textAlign: "left" });
        const audioModes = [
            ...(isBuiltinEdit ? [["inherit", builtinGrid
                ? `Built-in (${builtinGrid.rate / 1000} kHz / ${builtinGrid.block})` : "Built-in (none)"]] : []),
            ["off", "Off"],
            ["custom", "Custom"],
        ];
        for (const [value, label] of audioModes) {
            const option = document.createElement("option");
            option.value = value;
            option.textContent = label;
            audioModeSelect.appendChild(option);
        }
        const storedCustom = storedAudioGrid && typeof storedAudioGrid === "object" ? storedAudioGrid : null;
        audioModeSelect.value = storedAudioGrid === undefined ? (isBuiltinEdit ? "inherit" : "off")
            : storedCustom ? "custom" : "off";
        const audioRateSelect = document.createElement("select");
        audioRateSelect.style.cssText = chromeInputCss({ width: "96px", fontSize: "10px", padding: "4px 6px", textAlign: "right" });
        for (const rate of AUDIO_GRID_RATES) {
            const option = document.createElement("option");
            option.value = String(rate);
            option.textContent = `${rate} Hz`;
            audioRateSelect.appendChild(option);
        }
        audioRateSelect.value = String(storedCustom?.rate ?? builtinGrid?.rate ?? 44100);
        const audioBlockInput = numInput(storedCustom?.block ?? builtinGrid?.block, "block");
        labeledRow("Audio grid", audioModeSelect);
        labeledRow("Audio rate / block", audioRateSelect, audioBlockInput);
        const audioHelp = document.createElement("div");
        audioHelp.style.cssText = helpCss;
        audioHelp.textContent = "The audio encoder's sample rate and block (its downscale ratio). The Editor serves its "
            + "audio at this rate and pads it to whole blocks, so the encode keeps the first sample. "
            + "Built-ins: LTX 2.3 / 2.5 44100 Hz / 4096, MiniMax H3 32000 Hz / 800. For another model, "
            + "wire its audio VAE to a Sonder Template Helper node and run it to read the values.";
        form.appendChild(audioHelp);
        const refreshAudioGridInputs = () => {
            const custom = audioModeSelect.value === "custom";
            audioRateSelect.disabled = !custom;
            audioBlockInput.disabled = !custom;
        };
        audioModeSelect.addEventListener("change", refreshAudioGridInputs);
        refreshAudioGridInputs();
        const draftAudioGrid = () => {
            const mode = audioModeSelect.value;
            // `undefined` is written explicitly for Inherit: the settings merge keeps a
            // stored grid when the key is left out, and normalize drops an undefined one.
            if (mode === "inherit") return undefined;
            if (mode === "off") return "off";
            // Unrounded: a fractional block is refused at save, never rounded into a different grid.
            return { rate: Number(audioRateSelect.value), block: parseDraftNumber(audioBlockInput.value, false) };
        };

        // ── Soft recommendations ──
        sectionHeader("Soft Recommendations", "Advisory only — surfaced as hints; never clamps input.");
        const minDimInput = numInput(soft.minDimension, "64");
        labeledRow("Min dimension", minDimInput);
        const recResInput = textInput(fmtResList(soft.recommendedRes), "1280x720, 720x1280");
        labeledRow("Recommended res", recResInput);
        const recResPreview = document.createElement("div");
        recResPreview.style.cssText = helpCss;
        form.appendChild(recResPreview);
        const maxResInput = textInput(fmtResPair(soft.maxRes), "3840x2160");
        labeledRow("Max res (warn)", maxResInput);
        const maxResPreview = document.createElement("div");
        maxResPreview.style.cssText = helpCss;
        form.appendChild(maxResPreview);
        // Pixel-budget preview (W×H) beneath each res box, mirroring the frame formula preview.
        const refreshResPreviews = () => {
            const recPairs = parseResList(recResInput.value);
            recResPreview.textContent = recPairs.length
                ? `Pixel budget: ${recPairs.map(([w, h]) => `${w}×${h} = ${(w * h).toLocaleString()} px`).join(", ")}`
                : "";
            const maxPair = parseResPair(maxResInput.value);
            maxResPreview.textContent = maxPair
                ? `Pixel budget: ${maxPair[0]}×${maxPair[1]} = ${(maxPair[0] * maxPair[1]).toLocaleString()} px`
                : "";
        };
        recResInput.addEventListener("input", refreshResPreviews);
        maxResInput.addEventListener("input", refreshResPreviews);
        refreshResPreviews();
        const durMinInput = numInput(soft.recommendedDuration?.minSec, "min s", "0.1");
        const durMaxInput = numInput(soft.recommendedDuration?.maxSec, "max s", "0.1");
        labeledRow("Duration min / max (s)", durMinInput, durMaxInput);

        const actionRow = document.createElement("div");
        actionRow.style.cssText = "display:flex;justify-content:flex-end;gap:8px;margin-top:4px;";
        const saveBtn = document.createElement("button");
        saveBtn.textContent = editingTemplate ? "Save Template" : "Create Template";
        saveBtn.style.cssText = chromeButtonCss({ variant: "primary", padding: "6px 12px", fontSize: "11px", radius: "7px" });
        saveBtn.addEventListener("click", () => {
            const name = String(nameInput.value || "").trim();
            if (!name) {
                alert("Template name is required.");
                return;
            }
            if (audioModeSelect.value === "custom" && normalizeAudioGrid(draftAudioGrid()) === "off") {
                alert("Audio grid: enter a whole block size from 2 up to the sample rate.");
                return;
            }
            const nextTemplate = {
                id: editingTemplate?.id || makeUniqueTemplateId(name),
                name,
                hard: {
                    dimensionStep: parseDraftNumber(dimStepInput.value),
                    dimensionOffset: parseDraftNumber(dimOffsetInput.value),
                    evenLatentDimensions: !!evenLatentInput.checked,
                    frameStep: parseDraftNumber(frameStepInput.value),
                    frameOffset: parseDraftNumber(frameOffsetInput.value),
                    fps: parseFpsList(fpsInput.value),
                    audioGrid: draftAudioGrid(),
                },
                soft: {
                    minDimension: parseDraftNumber(minDimInput.value),
                    recommendedRes: parseResList(recResInput.value),
                    maxRes: parseResPair(maxResInput.value),
                    recommendedDuration: {
                        minSec: parseDraftNumber(durMinInput.value, false),
                        maxSec: parseDraftNumber(durMaxInput.value, false),
                    },
                },
            };
            this._templateFormState = { expanded: false, editId: "" };
            if (editingTemplate && editingTemplate.builtIn) {
                // Editing a built-in writes a browser-local override keyed by its id;
                // deep-merge preserves other overrides + customTemplates.
                this._updateSettings({
                    modelTemplates: {
                        builtinOverrides: {
                            [editingTemplate.id]: { name: nextTemplate.name, hard: nextTemplate.hard, soft: nextTemplate.soft },
                        },
                    },
                });
            } else {
                const nextCustomTemplates = editingTemplate
                    ? customTemplates.map((template) => template.id === editingTemplate.id ? nextTemplate : template)
                    : [...customTemplates, nextTemplate];
                this._updateSettings({
                    modelTemplates: { customTemplates: nextCustomTemplates },
                });
            }
        });

        const cancelBtn = document.createElement("button");
        cancelBtn.textContent = "Cancel";
        cancelBtn.style.cssText = chromeButtonCss({ variant: "subtle", padding: "6px 12px", fontSize: "11px", radius: "7px" });
        cancelBtn.addEventListener("click", () => {
            this._templateFormState = { expanded: false, editId: "" };
            this._renderModelTemplateSettings?.();
        });

        actionRow.append(cancelBtn, saveBtn);
        form.appendChild(actionRow);
        templateFormHost.appendChild(form);
    };

    const layoutSection = createSection(
        "Layout & UI Scale",
        "Adjust the editor chrome and restore saved fullscreen sizing."
    );
    createScaleRow(layoutSection, "Toolbar", "Toolbar", "Toolbar and transport controls.", () => this._settings.layout.scaleToolbar);
    createScaleRow(layoutSection, "TrackHeaders", "Track Headers", "Lane labels, icons, and left-side track controls.", () => this._settings.layout.scaleTrackHeaders);
    createScaleRow(layoutSection, "Timeline", "Timeline", "Ruler, track heights, clip blocks, and inline editors.", () => this._settings.layout.scaleTimeline);
    createScaleRow(layoutSection, "Gallery", "Asset Gallery", "Gallery lists, tabs, metadata text, and inspector chrome.", () => this._settings.layout.scaleGallery);
    createScaleRow(layoutSection, "Controls", "Controls", "The Controls sidebar: settings, groups and notes.", () => this._settings.layout.scaleControls);
    addSectionReset(
        layoutSection,
        "Reset Layout Section",
        "Clear saved fullscreen widths, label widths, track collapses, and UI scale overrides.",
        () => this._resetEditorLayout()
    );

    const controlsSection = createSection(
        "Controls",
        "How the Controls sidebar shows a workflow's settings. These are yours; the workflow's own layout is unchanged."
    );
    createSelect(
        controlsSection,
        "controlsView",
        "Layout",
        "Rows fit the most on screen; Cards give each setting and its note more room.",
        CONTROLS_VIEW_OPTIONS,
        () => this._settings.controls.view,
        (value) => updateCategory("controls", "view", value)
    );
    createCheckbox(
        controlsSection,
        "controlsShowAdvanced",
        "Show advanced settings",
        "Show Controls the workflow marks Advanced. Hidden ones still apply their values.",
        () => this._settings.controls.showAdvanced,
        (checked) => updateCategory("controls", "showAdvanced", checked)
    );
    createCheckbox(
        controlsSection,
        "controlsShowNotes",
        "Show notes",
        "Show the notes the workflow adds to its settings. Manage shows them; a search shows a matching setting's note.",
        () => this._settings.controls.showNotes !== false,
        (checked) => updateCategory("controls", "showNotes", checked)
    );

    const timelineSection = createSection(
        "Timeline Behavior",
        "Default snapping behavior, candidate types, and frame/timecode display mode."
    );
    createCheckbox(
        timelineSection,
        "linkedVideoAudioDrop",
        "Link Dropped Video + Audio",
        "Video assets with extracted audio enter the timeline as linked siblings.",
        () => this._settings.timelineBehavior.linkedVideoAudioDrop !== false,
        (checked) => updateCategory("timelineBehavior", "linkedVideoAudioDrop", checked)
    );
    createCheckbox(
        timelineSection,
        "restoreTakePlacement",
        "Restore Take Placement",
        "A take dragged from Assets returns to where it was generated: its original time in its own scene, or its trim at the drop point in another scene. Drop on the ruler to bring its audio too. Off, a take drops whole at the cursor like any other media.",
        () => this._settings.timelineBehavior.restoreTakePlacement !== false,
        (checked) => updateCategory("timelineBehavior", "restoreTakePlacement", checked)
    );
    createCheckbox(
        timelineSection,
        "snappingEnabled",
        "Enable Snapping By Default",
        "Snap moved and trimmed edges to nearby targets (S toggles it). The playhead and Razor cuts snap only when their settings below are on.",
        () => this._settings.timelineBehavior.snappingEnabled,
        (checked) => this._setSnappingEnabled(checked)
    );
    createNumberInput(
        timelineSection,
        "snapThreshold",
        "Snap Threshold",
        "Maximum distance, in frames, before the editor snaps to a candidate.",
        {
            min: 1,
            max: 60,
            step: 1,
            getter: () => this._settings.timelineBehavior.snapThreshold,
            onChange: (value) => updateCategory("timelineBehavior", "snapThreshold", Math.round(value)),
        }
    );
    createCheckbox(
        timelineSection,
        "snapPlayhead",
        "Snap Playhead on the Ruler",
        "Pull the playhead to nearby snap targets when you click or drag on the ruler. Separate from the Playhead target below, which pulls items to the playhead.",
        () => this._settings.timelineBehavior.snapPlayhead,
        (checked) => updateCategory("timelineBehavior", "snapPlayhead", checked)
    );
    createCheckbox(
        timelineSection,
        "snapRazor",
        "Snap Razor Cuts",
        "Move a Razor cut to a nearby snap target inside the item, shown by the snap guide while you hover. Press S to cut freely.",
        () => this._settings.timelineBehavior.snapRazor,
        (checked) => updateCategory("timelineBehavior", "snapRazor", checked)
    );
    for (const option of SNAP_TARGET_OPTIONS) {
        createCheckbox(
            timelineSection,
            `snapTarget_${option.key}`,
            option.label,
            "Include this target type when evaluating snap candidates.",
            () => this._settings.timelineBehavior.snapTargets[option.key],
            (checked) => {
                this._updateSettings({
                    timelineBehavior: {
                        snapTargets: {
                            [option.key]: checked,
                        },
                    },
                });
            }
        );
    }
    createSelect(
        timelineSection,
        "timecodeMode",
        "Default Time Display",
        "Choose whether editor inputs and readouts default to frame counts or timecode.",
        TIMECODE_MODE_OPTIONS,
        () => this._settings.timelineBehavior.timecodeMode,
        (value) => this._setTimecodeMode(value)
    );
    addSectionReset(
        timelineSection,
        "Reset Timeline Section",
        "Reset drop linking, take placement restoring, snapping, snap targets, and time display defaults.",
        () => this._updateSettings({ timelineBehavior: DEFAULT_EDITOR_SETTINGS.timelineBehavior })
    );

    const playbackSection = createSection(
        "Playback",
        "Controls for timeline playback flow and viewport preview quality."
    );
    createCheckbox(
        playbackSection,
        "loopSelection",
        "Loop Active Selection",
        "If a selection exists, playback repeats within that range.",
        () => this._settings.playback.loopSelection,
        (checked) => updateCategory("playback", "loopSelection", checked)
    );
    createCheckbox(
        playbackSection,
        "autoScrollPlayhead",
        "Auto-Scroll Playhead",
        "Keep the playhead visible as playback or keyboard scrubbing moves forward.",
        () => this._settings.playback.autoScrollPlayhead,
        (checked) => updateCategory("playback", "autoScrollPlayhead", checked)
    );
    createCheckbox(
        playbackSection,
        "returnToPlaybackStart",
        "Return To Start On Stop",
        "Stopping playback jumps back to the frame where playback began.",
        () => this._settings.playback.returnToPlaybackStart,
        (checked) => updateCategory("playback", "returnToPlaybackStart", checked)
    );
    createSelect(
        playbackSection,
        "playbackResolution",
        "Viewport Playback Resolution",
        "Lower preview resolution for smoother playback on heavier scenes.",
        PLAYBACK_RESOLUTION_OPTIONS,
        () => this._settings.playback.resolution,
        (value) => updateCategory("playback", "resolution", value)
    );
    createCheckbox(
        playbackSection,
        "prebufferEnabled",
        "Prebuffer Upcoming Clips",
        "Warm the next couple of clip boundaries ahead so playback crosses them without stalling.",
        () => this._settings.playback.prebufferEnabled,
        (checked) => updateCategory("playback", "prebufferEnabled", checked)
    );
    createNumberInput(
        playbackSection,
        "prebufferLookaheadMs",
        "Prebuffer Horizon",
        "How far ahead (ms) to look for upcoming clip boundaries to warm. Higher reaches farther boundaries on long clips; short clips are unaffected.",
        {
            min: 100,
            max: 5000,
            step: 100,
            getter: () => this._settings.playback.prebufferLookaheadMs,
            onChange: (value) => updateCategory("playback", "prebufferLookaheadMs", Math.round(value)),
        }
    );
    createNumberInput(
        playbackSection,
        "prebufferBoundaryDepth",
        "Prebuffer Boundary Depth",
        "How many upcoming clip boundaries to warm ahead. Lower does less speculative work; higher protects dense edits farther ahead.",
        {
            min: 1,
            max: 12,
            step: 1,
            getter: () => this._settings.playback.prebufferBoundaryDepth,
            onChange: (value) => updateCategory("playback", "prebufferBoundaryDepth", Math.round(value)),
        }
    );
    createNumberInput(
        playbackSection,
        "prebufferMaxEntries",
        "Prebuffer Max Warmed Clips",
        "Cap on clips warmed ahead at once. Lower uses less memory/cache pressure; higher keeps more upcoming clips ready.",
        {
            min: 1,
            max: 64,
            step: 1,
            getter: () => this._settings.playback.prebufferMaxEntries,
            onChange: (value) => updateCategory("playback", "prebufferMaxEntries", Math.round(value)),
        }
    );
    createNumberInput(
        playbackSection,
        "decodeConcurrency",
        "Playback Decode Concurrency",
        "Max video clips decoded at once during playback. Lower reduces CPU/disk contention; higher can keep stacked or rapid-cut scenes smoother.",
        {
            min: 1,
            max: 8,
            step: 1,
            getter: () => this._settings.playback.decodeConcurrency,
            onChange: (value) => updateCategory("playback", "decodeConcurrency", Math.round(value)),
        }
    );
    createPresetNumberInput(
        playbackSection,
        "sourceCacheMaxBytes",
        "Playback Media Memory Target",
        "Soft target for whole-file video kept in memory during fullscreen playback. This is RAM, not disk. Media still in use by the playhead or prebuffer is never dropped, so the real figure can exceed the target on heavy scenes; the editor frees idle media first, oldest last-used first.",
        {
            options: PLAYBACK_SOURCE_CACHE_PRESETS,
            min: 0,
            max: Number.MAX_SAFE_INTEGER,
            step: 1,
            integer: true,
            allowNull: true,
            customDefault: 1 * DECIMAL_GB_BYTES,
            inputMin: 0.25,
            inputMax: Number.MAX_SAFE_INTEGER / DECIMAL_GB_BYTES,
            inputStep: 0.25,
            inputSuffix: "GB",
            formatInput: (value) => Number(value) / DECIMAL_GB_BYTES,
            parseInput: (value) => Math.round(Number(value) * DECIMAL_GB_BYTES),
            getter: () => this._settings.playback?.sourceCacheMaxBytes === null
                ? null
                : (this._settings.playback?.sourceCacheMaxBytes ?? DEFAULT_EDITOR_SETTINGS.playback.sourceCacheMaxBytes),
            onChange: (value) => updateCategory("playback", "sourceCacheMaxBytes", value),
        }
    );
    addSectionReset(
        playbackSection,
        "Reset Playback Section",
        "Restore playback flow, prebuffering, and decode tuning defaults.",
        () => this._updateSettings({ playback: DEFAULT_EDITOR_SETTINGS.playback })
    );

    const notificationsSection = createSection(
        "Notifications",
        "Browser-local run status and toast timing. Hovering a toast pauses its countdown."
    );
    createSelect(
        notificationsSection,
        "runStatus",
        "Run Status",
        "Card gives a run its own card. Pill Only keeps to the pill at the top of the editor and shows results as toasts; the canvas has no pill. Off shows neither. A failed run always shows.",
        [
            { value: "card", label: "Card" },
            { value: "pill", label: "Pill Only" },
            { value: "off", label: "Off" },
        ],
        () => this._settings.notifications.runCard.show,
        (value) => updateCategory("notifications", "runCard", { show: value })
    );
    const resetRunCardWrap = createRow(
        notificationsSection,
        "Reset Run Card Position",
        "Puts the card back at the bottom right, on the canvas and in the editor."
    );
    const resetRunCardButton = document.createElement("button");
    resetRunCardButton.type = "button";
    resetRunCardButton.textContent = "Reset Position";
    resetRunCardButton.style.cssText = chromeButtonCss({ variant: "subtle", padding: "5px 12px", fontSize: "11px", radius: "6px" });
    resetRunCardButton.addEventListener("click", () => updateCategory("notifications", "runCard", { position: DEFAULT_EDITOR_SETTINGS.notifications.runCard.position }));
    resetRunCardWrap.appendChild(resetRunCardButton);
    controls.resetRunCardPosition = resetRunCardButton;
    const notifyBox = createCheckbox(
        notificationsSection,
        "systemNotifications",
        "Notify Me When a Run Finishes",
        canNotify()
            ? "Sends one browser notification when all your runs have ended, or at once when one fails. Sends none while the canvas or the editor is in view. If the run card is popped out, that window shows the end instead. Runs left in another workflow send none."
            : "Not available here. Browsers allow notifications only on localhost and https addresses.",
        () => this._settings.notifications.systemNotifications && notifyAllowed(),
        async (on) => {
            const allowed = !on || await askToNotify();
            // Unticked while the browser was asking.
            if (on && !notifyBox.checked) return;
            if (!allowed) {
                notifyBox.checked = false;
                notifyWarning("The browser does not allow notifications from this page", {
                    detail: "Allow them in the browser's settings for this page, then turn this on again.",
                    source: "run-system-notice", transient: true,
                });
                return;
            }
            updateCategory("notifications", "systemNotifications", on);
        }
    );
    notifyBox.disabled = !canNotify();
    createNumberInput(
        notificationsSection,
        "toastDurationMs",
        "Toast Duration (ms)",
        "How long info and success toasts stay before auto-dismissing. Warnings and errors use separate timing.",
        {
            min: 1000,
            max: 30000,
            step: 250,
            getter: () => this._settings.notifications?.toastDurationMs ?? DEFAULT_EDITOR_SETTINGS.notifications.toastDurationMs,
            onChange: (value) => updateCategory("notifications", "toastDurationMs", Math.max(1000, Math.round(value))),
        }
    );
    createNumberInput(
        notificationsSection,
        "errorToastDurationMs",
        "Warning/Error Toast Duration (ms)",
        "How long warning and error toasts stay before auto-dismissing. 0 keeps them until dismissed.",
        {
            min: 0,
            max: 120000,
            step: 500,
            getter: () => this._settings.notifications?.errorToastDurationMs ?? DEFAULT_EDITOR_SETTINGS.notifications.errorToastDurationMs,
            onChange: (value) => updateCategory("notifications", "errorToastDurationMs", Math.max(0, Math.round(value))),
        }
    );
    addSectionReset(
        notificationsSection,
        "Reset Notifications Section",
        "Restore toast timing, Run Status, run notifications and the run card's size and position.",
        () => this._updateSettings({ notifications: DEFAULT_EDITOR_SETTINGS.notifications })
    );

    const renderSection = createSection(
        "Render",
        "Browser-local take placement and render-cache policies."
    );
    createSelect(
        renderSection,
        "takePlacementMode",
        "Take Placement Mode",
        "Trimmed places only the generated portion on the timeline. Untrimmed includes pre/post context frames for seam inspection.",
        TAKE_PLACEMENT_MODE_OPTIONS,
        () => this._settings.render?.takePlacementMode ?? "trimmed",
        (value) => updateCategory("render", "takePlacementMode", value)
    );
    createCheckbox(
        renderSection,
        "linkedTakePlacement",
        "Link Take Video + Audio",
        "New take placements link generated video and extracted audio siblings.",
        () => this._settings.render?.linkedTakePlacement !== false,
        (checked) => updateCategory("render", "linkedTakePlacement", checked)
    );
    createCheckbox(
        renderSection,
        "takePlacementMuted",
        "New Takes Start Muted",
        "New take placements enter the timeline muted until explicitly enabled.",
        () => !!this._settings.render?.takePlacementMuted,
        (checked) => updateCategory("render", "takePlacementMuted", checked)
    );
    createCheckbox(
        renderSection,
        "keepTakePadding",
        "Keep Take Padding",
        "Some models render a few extra frames to meet their frame rule. When the render generated them, new takes keep them, running to the end of the file. Post-context left outside Mask Post means they weren't generated, so the take is trimmed as usual. Queued jobs keep the choice they were queued with.",
        () => this._settings.render?.keepTakePadding === true,
        (checked) => updateCategory("render", "keepTakePadding", checked)
    );
    createSelect(
        renderSection,
        "defaultSavePreset",
        "Default Save Preset",
        "Applied to newly inserted Sonder Save Video nodes.",
        SAVE_PRESET_OPTIONS,
        () => this._settings.render?.defaultSavePreset ?? DEFAULT_SAVE_PRESET,
        (value) => updateCategory("render", "defaultSavePreset", value)
    );
    createPresetNumberInput(
        renderSection,
        "maxRenderCacheSizeBytes",
        "Render Cache Disk Budget",
        "Stores rendered frames in reusable blocks to accelerate repeat renders. Localized edits rewrite only affected blocks, but widespread changes in long or high-resolution scenes may still write several GB per run. The limit controls retained cache size, not per-render writes.",
        {
            options: RENDER_CACHE_SIZE_PRESETS,
            min: 0,
            max: Number.MAX_SAFE_INTEGER,
            step: 1,
            integer: true,
            allowNull: true,
            customDefault: 5 * DECIMAL_GB_BYTES,
            inputMin: 0.1,
            inputMax: Number.MAX_SAFE_INTEGER / DECIMAL_GB_BYTES,
            inputStep: 0.1,
            inputSuffix: "GB",
            formatInput: (value) => Number(value) / DECIMAL_GB_BYTES,
            parseInput: (value) => Math.round(Number(value) * DECIMAL_GB_BYTES),
            getter: () => this._settings.render?.maxRenderCacheSizeBytes === null
                ? null
                : (this._settings.render?.maxRenderCacheSizeBytes ?? DEFAULT_EDITOR_SETTINGS.render.maxRenderCacheSizeBytes),
            onChange: (value) => updateCategory("render", "maxRenderCacheSizeBytes", value),
        }
    );
    const cacheUsageControl = createRow(
        renderSection,
        "Current Project Cache",
        "Shows retained render-cache storage for the open project. Clearing does not change the selected budget.",
    );
    cacheUsageControl.style.flexDirection = "column";
    cacheUsageControl.style.alignItems = "flex-end";
    const cacheUsageLabel = document.createElement("span");
    cacheUsageLabel.style.cssText = "font-size:10px;color:#9aa4af;max-width:230px;text-align:right;";
    cacheUsageLabel.textContent = "Calculating…";
    const clearCacheButton = document.createElement("button");
    clearCacheButton.type = "button";
    clearCacheButton.textContent = "Clear Render Cache…";
    clearCacheButton.style.cssText = chromeButtonCss({ variant: "danger", padding: "5px 10px", fontSize: "10px", radius: "6px" });
    clearCacheButton.addEventListener("click", async () => {
        const usage = this._renderCacheUsage;
        const projectName = this._renderCacheProjectName;
        if (!projectName || !usage || Number(usage.size_bytes) <= 0) return;
        const size = formatRenderCacheBytes(usage.size_bytes);
        if (!confirm(`Clear ${size} of render cache for "${projectName}"? This cannot be undone.`)) return;
        clearCacheButton.disabled = true;
        try {
            await this._clearRenderCache?.();
        } finally {
            syncSettingsPanelControls.call(this);
        }
    });
    cacheUsageControl.append(cacheUsageLabel, clearCacheButton);
    controls.renderCacheUsageLabel = cacheUsageLabel;
    controls.clearRenderCacheButton = clearCacheButton;
    createNumberInput(
        renderSection,
        "batchRenderMaxFramesPerChunk",
        "Max frames per batch",
        "Maximum total frames per chunk including pre/post context. Values above 0 snap up to the active template's frame rule; 0 uses the internal 97-frame budget.",
        {
            min: 0,
            max: 10000,
            step: 1,
            getter: () => this._settings.batchRender.maxFramesPerChunk,
            onChange: (value) => updateCategory("batchRender", "maxFramesPerChunk", Math.max(0, Math.round(value))),
        }
    );
    addSectionReset(
        renderSection,
        "Reset Render Section",
        "Reset take placement, save preset, render cache, and batch-frame defaults.",
        () => this._updateSettings({
            render: {
                takePlacementMode: DEFAULT_EDITOR_SETTINGS.render.takePlacementMode,
                linkedTakePlacement: DEFAULT_EDITOR_SETTINGS.render.linkedTakePlacement,
                takePlacementMuted: DEFAULT_EDITOR_SETTINGS.render.takePlacementMuted,
                keepTakePadding: DEFAULT_EDITOR_SETTINGS.render.keepTakePadding,
                defaultSavePreset: DEFAULT_EDITOR_SETTINGS.render.defaultSavePreset,
                maxRenderCacheSizeBytes: DEFAULT_EDITOR_SETTINGS.render.maxRenderCacheSizeBytes,
            },
            batchRender: DEFAULT_EDITOR_SETTINGS.batchRender,
        })
    );

    const guidesSection = createSection(
        "Guides",
        "Guide capture preferences and project-wide guide injection behavior."
    );
    createCheckbox(
        guidesSection,
        "guideCollisionAutoOffset",
        "Collision Auto-Offset (project-wide)",
        "Move single-image guides to the nearest free temporal coordinate when a Driver or guide occupies the same LTX RoPE slot. Defaults on, affects render output, freezes per queued job, and is saved into the project.",
        () => this._guideCollisionAutoOffset !== false,
        (checked) => {
            Promise.resolve(this._toggleGuideCollisionAutoOffset(checked)).catch(() => {});
        }
    );
    createNumberInput(
        guidesSection,
        "guideSnapshotMaxLongEdge",
        "Snapshot Max Long Edge",
        "0 keeps the automatic source/scene long-edge rule. Values above 0 cap captured guide PNGs.",
        {
            min: 0,
            max: 8192,
            step: 64,
            getter: () => this._settings.guides?.guideSnapshotMaxLongEdge ?? 0,
            onChange: (value) => updateCategory("guides", "guideSnapshotMaxLongEdge", Math.max(0, Math.round(value))),
        }
    );
    createCheckbox(
        guidesSection,
        "hoverPreviewEnabled",
        "Guide Hover Preview",
        "Show a larger guide thumbnail when hovering guide markers or guide rows.",
        () => this._settings.guides?.hoverPreviewEnabled ?? true,
        (checked) => {
            updateCategory("guides", "hoverPreviewEnabled", checked);
            if (!checked) this._hideGuideHoverPreview();
        }
    );
    createNumberInput(
        guidesSection,
        "hoverPreviewSize",
        "Hover Preview Size",
        "Maximum preview edge in pixels.",
        {
            min: 96,
            max: 360,
            step: 12,
            getter: () => this._guideHoverPreviewSize(),
            onChange: (value) => updateCategory("guides", "hoverPreviewSize", Math.max(96, Math.min(360, Math.round(value)))),
        }
    );
    addSectionReset(
        guidesSection,
        "Reset Guides Section",
        "Restore browser-local guide snapshot and hover preview defaults. The project-wide collision toggle is unchanged.",
        () => this._updateSettings({ guides: DEFAULT_EDITOR_SETTINGS.guides })
    );

    const referencesSection = createSection(
        "References",
        "Fit Mode and Crop Anchor are PROJECT-WIDE fitting for individual reference images and video frames; sheet grids and strips use their recipe's layout. The rest are browser-local preferences."
    );
    createCheckbox(
        referencesSection,
        "openLaneSetupOnFirstStage",
        "Open Lane Setup on First Item (browser)",
        "After you drop the first item onto a new or empty Reference lane, open Reference Lane Setup to choose its template. A browser preference, not saved with the project.",
        () => this._settings.references?.openLaneSetupOnFirstStage !== false,
        (checked) => updateCategory("references", "openLaneSetupOnFirstStage", checked)
    );
    const commitReferenceFraming = (field, value) => {
        // The host shows the choice while it saves and restores the saved value
        // if the save fails. Rapid choices queue in order; the last one lands.
        Promise.resolve(this._setReferenceFraming(field, value))
            .catch(() => {}) // The host mutation queue owns the notification.
            .finally(() => syncSettingsPanelControls.call(this));
    };
    createSelect(
        referencesSection, "referenceFitMode", "Fit Mode (project-wide)",
        "How individual Reference outputs fill their recipe's dimensions. Saved with this project.",
        FIT_MODE_OPTIONS,
        () => shownReferenceFraming(this).fitMode,
        value => commitReferenceFraming("reference_fit_mode", value)
    );
    createSelect(
        referencesSection, "referenceCropPosition", "Crop Anchor",
        "Which side to keep when Fill (crop) removes part of the reference.",
        CROP_POSITION_OPTIONS,
        () => shownReferenceFraming(this).cropPosition,
        value => commitReferenceFraming("reference_crop_position", value)
    );

    const serverSection = createSection(
        "Server",
        "Settings for this ComfyUI server. They apply to everyone who can reach it."
    );
    const externalLinksToggle = createCheckbox(
        serverSection,
        "allowExternalProjectLinks",
        "Allow External Project Links",
        "Follow symlinks/junctions everywhere the editor resolves files. Anything inside linked folders becomes readable by anyone who can reach your ComfyUI server.",
        () => this._serverSettings?.allow_external_project_links === true,
        (checked) => {
            Promise.resolve(this._setAllowExternalProjectLinks(checked)).catch(() => {});
        }
    );
    externalLinksToggle.disabled = true;
    externalLinksToggle.title = "Loading server setting…";
    const shareProjectsToggle = createCheckbox(
        serverSection,
        "shareProjectsBetweenServers",
        "Share Projects Between ComfyUI Servers",
        "Turn this on in every ComfyUI server that opens the same projects, for example two servers generating takes for different scenes of one project, before opening a project in more than one. It needs a drive that supports file locks, which is any local drive. Leave it off if only this server opens them.",
        () => this._serverSettings?.share_projects_between_servers === true,
        (checked) => {
            Promise.resolve(this._setShareProjectsBetweenServers(checked)).catch(() => {});
        }
    );
    shareProjectsToggle.disabled = true;
    shareProjectsToggle.title = "Loading server setting…";

    let channelTemplatesSection = null;
    const promptsSection = createSection(
        "Prompts",
        "Prompt lane behavior. Channel template, section delimiter, and boundary threshold are PROJECT-WIDE; the rest are browser-local preferences."
    );
    // — Project-wide (host-owned versioned project PUTs, not settings writes).
    //   syncSettingsPanelControls only syncs settings-backed controls, so
    //   these read host getters directly at build time.
    {
        const templateControls = createRow(
            promptsSection,
            "Channel Template (project-wide)",
            "The set of named prompt channels every section authors, including its field-name policy. Saved into the project."
        );
        const templateSelect = document.createElement("select");
        templateSelect.style.cssText = chromeInputCss({ width: "200px", textAlign: "left" });
        const options = this._promptChannelTemplateOptions?.() || [];
        for (const option of options) {
            const el = document.createElement("option");
            el.value = option.id;
            el.textContent = `${option.name} (${option.channelCount})`;
            el.title = option.description || "";
            templateSelect.appendChild(el);
        }
        templateSelect.value = this._channelTemplate?.().id || "sonder";
        templateSelect.addEventListener("change", () => {
            const requested = templateSelect.value;
            const resolved = options.find((option) => option.id === requested)?.template;
            Promise.resolve(this._setPromptChannelTemplate(resolved || requested))
                // A refused or cancelled switch must not leave the picker
                // showing a template the project is not actually using.
                .then(() => { templateSelect.value = this._channelTemplate().id; })
                .catch(() => { templateSelect.value = this._channelTemplate().id; });
        });
        templateSelect.addEventListener("keydown", (e) => e.stopPropagation());
        templateControls.appendChild(templateSelect);
        controls.promptChannelTemplate = templateSelect;

        const editTemplateBtn = document.createElement("button");
        editTemplateBtn.textContent = "Edit…";
        editTemplateBtn.title = "Open Channel Templates management.";
        editTemplateBtn.style.cssText = chromeButtonCss({ fontSize: "11px", padding: "3px 8px" });
        editTemplateBtn.addEventListener("click", () => {
            channelTemplatesSection?.scrollIntoView?.({ block: "start", behavior: "smooth" });
        });
        templateControls.appendChild(editTemplateBtn);
        controls.promptChannelTemplateEdit = editTemplateBtn;
    }
    {
        const delimiterControls = createRow(
            promptsSection,
            "Section Delimiter (project-wide)",
            "Seam inserted between prompt sections in the composed output (default \".\"). Empty = plain space. Saved into the project."
        );
        const delimiterInput = document.createElement("input");
        delimiterInput.type = "text";
        delimiterInput.maxLength = 8;
        delimiterInput.value = String(this._promptSectionDelimiter ?? ".");
        delimiterInput.style.cssText = chromeInputCss({ width: "72px", textAlign: "center" });
        const commitDelimiter = () => {
            Promise.resolve(this._setPromptSectionDelimiter(delimiterInput.value))
                .then(() => { delimiterInput.value = String(this._promptSectionDelimiter ?? "."); })
                .catch(() => { delimiterInput.value = String(this._promptSectionDelimiter ?? "."); });
        };
        delimiterInput.addEventListener("change", commitDelimiter);
        delimiterInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter") commitDelimiter();
            e.stopPropagation();
        });
        delimiterControls.appendChild(delimiterInput);
        controls.promptSectionDelimiter = delimiterInput;
    }
    {
        const thresholdControls = createRow(
            promptsSection,
            "Boundary Prompt Threshold % (project-wide)",
            "Ignore a clipped boundary prompt section when its in-window coverage is under N% of the shorter of the section and render window. A section containing the window or fully inside it stays. Lower coverage drops first; at least one section stays. 0 = off. Saved into the project."
        );
        const thresholdInput = document.createElement("input");
        thresholdInput.type = "number";
        thresholdInput.min = "0";
        thresholdInput.max = "100";
        thresholdInput.step = "1";
        thresholdInput.value = String(this._promptFrameThreshold ?? 10);
        thresholdInput.style.cssText = chromeInputCss({ width: "72px", textAlign: "center" });
        const commitThreshold = () => {
            Promise.resolve(this._setPromptFrameThreshold(thresholdInput.value))
                .then(() => { thresholdInput.value = String(this._promptFrameThreshold ?? 10); })
                .catch(() => { thresholdInput.value = String(this._promptFrameThreshold ?? 10); });
        };
        thresholdInput.addEventListener("change", commitThreshold);
        thresholdInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter") commitThreshold();
            e.stopPropagation();
        });
        thresholdControls.appendChild(thresholdInput);
        controls.promptFrameThreshold = thresholdInput;
    }
    {
        // References resolve ONE winner per lane, so unlike the prompt threshold
        // this one can legitimately leave a lane with nothing staged for a
        // window — which is exactly how a reference stops applying outside its
        // own scope. Default 0 (off).
        const referenceControls = createRow(
            promptsSection,
            "Reference Threshold % (project-wide)",
            "Ignore a staged Reference item when its overlap is under N% of the shorter of the item and render window. An item containing the window or fully inside it stays. Unlike prompts this can leave a lane with no reference. Batches warn when that changes, naming whether the threshold or staged range caused it. 0 = off. Saved into the project."
        );
        const referenceInput = document.createElement("input");
        referenceInput.type = "number";
        referenceInput.min = "0";
        referenceInput.max = "100";
        referenceInput.step = "1";
        referenceInput.value = String(this._referenceFrameThreshold ?? 0);
        referenceInput.style.cssText = chromeInputCss({ width: "72px", textAlign: "center" });
        const commitReferenceThreshold = () => {
            Promise.resolve(this._setReferenceFrameThreshold(referenceInput.value))
                .then(() => { referenceInput.value = String(this._referenceFrameThreshold ?? 0); })
                .catch(() => { referenceInput.value = String(this._referenceFrameThreshold ?? 0); });
        };
        referenceInput.addEventListener("change", commitReferenceThreshold);
        referenceInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter") commitReferenceThreshold();
            e.stopPropagation();
        });
        referenceControls.appendChild(referenceInput);
        controls.referenceFrameThreshold = referenceInput;
    }
    {
        const host = createRow(promptsSection,
            "Out-of-window Reference text (project-wide)",
            "Keep or drop chip text when its Reference is not used in the render window.");
        const select = document.createElement("select");
        select.style.cssText = chromeInputCss({ fontSize: "11px", padding: "4px 8px", textAlign: "left" });
        for (const [value, label] of [["drop", "Drop"], ["keep", "Keep"]]) {
            const option = document.createElement("option");
            option.value = value; option.textContent = label; select.appendChild(option);
        }
        select.value = this._referenceProsePolicy || "drop";
        select.addEventListener("change", () => {
            Promise.resolve(this._setReferenceProsePolicy(select.value))
                .catch(() => {})
                .finally(() => { select.value = this._referenceProsePolicy || "drop"; });
        });
        select.addEventListener("keydown", (event) => event.stopPropagation());
        host.appendChild(select);
        controls.referenceProsePolicy = select;
    }
    // — Browser-local preferences
    createCheckbox(
        promptsSection,
        "queueSectionBatch",
        "Queue Sections as Batch",
        "On: Queue Prompt Section auto-chunks past the batch budget. Off: one job for the whole range.",
        () => this._settings.prompts?.queueSectionBatch !== false,
        (checked) => updateCategory("prompts", "queueSectionBatch", checked)
    );
    createCheckbox(
        promptsSection,
        "promptHoverPreviewEnabled",
        "Prompt Hover Preview",
        "Show the full composed prompt text when hovering sections or the global item on the timeline.",
        () => this._settings.prompts?.hoverPreviewEnabled !== false,
        (checked) => {
            updateCategory("prompts", "hoverPreviewEnabled", checked);
            if (!checked) this._hidePromptHoverPreview();
        }
    );
    addSectionReset(
        promptsSection,
        "Reset Prompts Section",
        "Restore browser-local prompt queueing and hover preview defaults. Project-wide prompt controls are not changed.",
        () => this._updateSettings({
            prompts: {
                queueSectionBatch: DEFAULT_EDITOR_SETTINGS.prompts.queueSectionBatch,
                hoverPreviewEnabled: DEFAULT_EDITOR_SETTINGS.prompts.hoverPreviewEnabled,
            },
        })
    );

    channelTemplatesSection = createSection(
        "Channel Templates",
        "Manage browser-local custom channel definitions. Projects keep their own active value; changes never propagate to closed projects."
    );
    channelTemplatesSection.dataset.sonderSettingsSection = "channel-templates";
    const channelDefaultRow = createRow(
        channelTemplatesSection,
        "Default for new projects",
        "The channel template applied only when a project is first created."
    );
    const channelDefaultSelect = document.createElement("select");
    channelDefaultSelect.style.cssText = chromeInputCss({ width: "220px", textAlign: "left" });
    channelDefaultSelect.addEventListener("change", () => {
        this._updateSettings({
            projectDefaults: { defaultChannelTemplateId: channelDefaultSelect.value },
        });
    });
    channelDefaultSelect.addEventListener("keydown", (e) => e.stopPropagation());
    channelDefaultRow.appendChild(channelDefaultSelect);
    controls.defaultChannelTemplateId = channelDefaultSelect;

    const channelTemplateList = document.createElement("div");
    channelTemplateList.style.cssText = "display:flex;flex-direction:column;gap:8px;";
    channelTemplatesSection.appendChild(channelTemplateList);

    const channelAction = (text, variant, onClick) => {
        const button = document.createElement("button");
        button.textContent = text;
        button.style.cssText = chromeButtonCss({
            variant, padding: "4px 9px", fontSize: "10px", radius: "6px",
        });
        button.addEventListener("click", onClick);
        return button;
    };

    this._renderPromptChannelTemplateSettings = () => {
        const active = this._channelTemplate?.();
        const options = this._promptChannelTemplateOptions?.() || [];
        const catalog = getAllPromptChannelTemplates(this._settings);
        channelDefaultSelect.replaceChildren();
        for (const template of catalog) {
            const option = document.createElement("option");
            option.value = template.id;
            option.textContent = template.name;
            channelDefaultSelect.appendChild(option);
        }
        const requestedDefault = this._settings?.projectDefaults?.defaultChannelTemplateId
            || DEFAULT_CHANNEL_TEMPLATE_ID;
        channelDefaultSelect.value = Array.from(channelDefaultSelect.options)
            .some((option) => option.value === requestedDefault)
            ? requestedDefault : DEFAULT_CHANNEL_TEMPLATE_ID;

        channelTemplateList.replaceChildren();
        for (const option of options) {
            const template = option.template;
            const isActive = active?.id === template.id;
            const olderCopy = isActive && option.inCatalog
                && JSON.stringify(templateFreezeValue(active))
                    !== JSON.stringify(templateFreezeValue(template));
            const card = document.createElement("div");
            card.style.cssText = `
                border:1px solid ${COLORS.borderSoft}; border-radius:8px;
                padding:10px 11px; display:flex; flex-direction:column; gap:7px;
                background:${COLORS.panelMuted};
            `;
            const head = document.createElement("div");
            head.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:10px;";
            const nameWrap = document.createElement("div");
            const name = document.createElement("div");
            name.style.cssText = `font-size:11px;font-weight:700;color:${COLORS.text};`;
            name.textContent = template.name;
            const badge = document.createElement("div");
            badge.style.cssText = `font-size:10px;color:${COLORS.textMuted};`;
            const kind = template.builtin
                ? "Built-in"
                : (option.inCatalog ? "Custom" : "Custom (not in your catalog)");
            const activeBadge = isActive
                ? (olderCopy
                    ? " • Active Project Template (project has an older copy)"
                    : " • Active Project Template")
                : "";
            badge.textContent = `${kind}${activeBadge}`;
            nameWrap.append(name, badge);

            const actions = document.createElement("div");
            actions.style.cssText = "display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end;";
            const useButton = channelAction("Use", isActive && !olderCopy ? "active" : "primary", () => {
                Promise.resolve(this._setPromptChannelTemplate(template))
                    .then(() => this._renderPromptChannelTemplateSettings?.());
            });
            useButton.title = olderCopy
                ? "Replace the project's older materialized copy with this catalog definition."
                : "Use this template in the active project.";
            actions.appendChild(useButton);

            if (template.builtin) {
                actions.appendChild(channelAction("Save as Custom", "subtle", () => {
                    this._openChannelTemplateEditor(template, "edit");
                }));
            } else if (!option.inCatalog) {
                actions.appendChild(channelAction("Save as Custom", "subtle", () => {
                    Promise.resolve(this._adoptPromptChannelTemplate(template))
                        .then(() => this._renderPromptChannelTemplateSettings?.());
                }));
            } else {
                actions.append(
                    channelAction("Edit", "subtle", () => {
                        this._openChannelTemplateEditor(template, "edit");
                    }),
                    channelAction("Save as Custom", "subtle", () => {
                        this._openChannelTemplateEditor(template, "copy");
                    }),
                    channelAction("Delete", "danger", () => {
                        Promise.resolve(this._deletePromptChannelTemplate(template.id))
                            .then(() => this._renderPromptChannelTemplateSettings?.());
                    }),
                );
            }
            head.append(nameWrap, actions);

            const summary = document.createElement("div");
            summary.style.cssText = "font-size:10px;color:#9ca9b5;line-height:1.45;";
            const keys = templateChannelKeys(template);
            const policy = template.labels === LABELS_ALWAYS
                ? "field names always"
                : (template.labels === LABELS_NEVER ? "field names never" : "legacy project policy");
            const marker = template.shot_marker_channel
                ? `shot markers: ${template.shot_marker_channel}` : "no shot markers";
            summary.textContent = `${keys.length} channel${keys.length === 1 ? "" : "s"}`
                + ` | ${keys.join(", ")} | ${policy} | ${marker}`;
            card.append(head, summary);
            channelTemplateList.appendChild(card);
        }
    };

    const newChannelTemplateButton = channelAction(
        "New Channel Template", "subtle",
        () => this._openChannelTemplateEditor(null, "new"));
    channelTemplatesSection.appendChild(newChannelTemplateButton);
    this._renderPromptChannelTemplateSettings();

    const appearanceSection = createSection(
        "Appearance",
        "Non-destructive visual preferences for timeline readability."
    );
    const waveformControls = createRow(appearanceSection, "Waveform Accent Color", "Tint used for the audio waveform overlay.");
    const waveformInput = document.createElement("input");
    waveformInput.type = "color";
    waveformInput.value = this._settings.appearance.waveformAccent;
    waveformInput.style.cssText = "width:44px;height:28px;padding:0;border:none;background:none;cursor:pointer;";
    waveformInput.addEventListener("change", () => updateCategory("appearance", "waveformAccent", waveformInput.value));
    waveformControls.appendChild(waveformInput);
    controls.waveformAccent = waveformInput;

    const brightnessControls = createRow(appearanceSection, "Timeline Background Brightness", "Lighten or darken timeline chrome without changing lane colors.");
    const brightnessInput = document.createElement("input");
    brightnessInput.type = "range";
    brightnessInput.min = "70";
    brightnessInput.max = "130";
    brightnessInput.step = "1";
    brightnessInput.value = String(this._settings.appearance.timelineBrightness);
    brightnessInput.style.width = "120px";
    brightnessInput.addEventListener("input", () => {
        updateCategory("appearance", "timelineBrightness", Math.round(Number(brightnessInput.value) || 100));
    });
    const brightnessLabel = document.createElement("span");
    brightnessLabel.style.cssText = `font-size:11px;color:${COLORS.text};min-width:38px;text-align:right;`;
    brightnessLabel.textContent = `${this._settings.appearance.timelineBrightness}%`;
    brightnessControls.append(brightnessInput, brightnessLabel);
    controls.timelineBrightness = brightnessInput;
    controls.timelineBrightnessLabel = brightnessLabel;

    createSelect(
        appearanceSection,
        "clipLabelMode",
        "Clip Label Content",
        "Choose how much text appears inside clip and audio blocks.",
        CLIP_LABEL_MODE_OPTIONS,
        () => this._settings.appearance.clipLabelMode,
        (value) => updateCategory("appearance", "clipLabelMode", value)
    );
    createSelect(
        appearanceSection,
        "clipLabelVerticalAlign",
        "Clip Label Vertical Alignment",
        "Vertical placement for video and audio timeline labels.",
        CLIP_LABEL_VERTICAL_ALIGN_OPTIONS,
        () => this._settings.appearance.clipLabelVerticalAlign,
        (value) => updateCategory("appearance", "clipLabelVerticalAlign", value)
    );
    createSelect(
        appearanceSection,
        "clipLabelHorizontalAlign",
        "Clip Label Horizontal Alignment",
        "Horizontal placement for video and audio timeline labels.",
        CLIP_LABEL_HORIZONTAL_ALIGN_OPTIONS,
        () => this._settings.appearance.clipLabelHorizontalAlign,
        (value) => updateCategory("appearance", "clipLabelHorizontalAlign", value)
    );

    createCheckbox(
        appearanceSection,
        "timelineFavoriteStars",
        "Favorite Stars on Timeline Items",
        "Show a star on clips, audio and guides whose asset is a favorite. It marks curation only; it doesn't change what plays.",
        () => this._settings.appearance.timelineFavoriteStars !== false,
        (checked) => updateCategory("appearance", "timelineFavoriteStars", checked)
    );

    createCheckbox(
        appearanceSection,
        "sceneOutline",
        "Scene Bounds Outline",
        "Stroke a thin border at the scene frame edge in the fullscreen viewport — helps read edge-pad / fill framing.",
        () => this._settings.appearance.sceneOutline,
        (checked) => updateCategory("appearance", "sceneOutline", checked)
    );

    const laneTintSpecs = VARIABLE_TRACK_TYPES.map((trackType) => {
        const descriptor = descriptorFor(trackType);
        return {
            key: trackType,
            label: `${descriptor.menuLabel} Lane Tint`,
            description: `Optional subtle color overlay on all ${descriptor.logLabel} lane backgrounds.`,
        };
    });
    for (const spec of laneTintSpecs) {
        const row = createRow(appearanceSection, spec.label, spec.description);
        const input = document.createElement("input");
        input.type = "color";
        input.style.cssText = "width:44px;height:28px;padding:0;border:none;background:none;cursor:pointer;";
        const current = this._settings.appearance.laneTintOverrides?.[spec.key] || "";
        const displayHex = current || "#000000";
        input.value = displayHex;
        input.dataset.active = current ? "1" : "0";
        const resetBtn = document.createElement("button");
        resetBtn.type = "button";
        resetBtn.textContent = "Reset";
        resetBtn.style.cssText = chromeButtonCss({ variant: "subtle", padding: "3px 8px", fontSize: "10px", radius: "5px" });
        const applyTint = (hex) => {
            updateCategory("appearance", "laneTintOverrides", {
                ...(this._settings.appearance.laneTintOverrides || {}),
                [spec.key]: hex,
            });
        };
        input.addEventListener("change", () => {
            input.dataset.active = "1";
            applyTint(input.value);
        });
        resetBtn.addEventListener("click", () => {
            input.value = "#000000";
            input.dataset.active = "0";
            applyTint("");
        });
        row.append(input, resetBtn);
        controls[`laneTintOverride_${spec.key}`] = input;
    }

    createNumberInput(
        appearanceSection,
        "editorMarginTop",
        "Editor Margin — Top",
        "Inset the fullscreen / mounted-tab editor from the screen edges (px), so controls aren't jammed against the border.",
        {
            min: 0,
            max: 64,
            step: 1,
            getter: () => this._settings.appearance.editorMargins?.top ?? 0,
            onChange: (value) => updateCategory("appearance", "editorMargins", { ...(this._settings.appearance.editorMargins || {}), top: value }),
        }
    );
    createNumberInput(
        appearanceSection,
        "editorMarginBottom",
        "Editor Margin — Bottom",
        "Bottom inset for the fullscreen / mounted-tab editor (px).",
        {
            min: 0,
            max: 64,
            step: 1,
            getter: () => this._settings.appearance.editorMargins?.bottom ?? 0,
            onChange: (value) => updateCategory("appearance", "editorMargins", { ...(this._settings.appearance.editorMargins || {}), bottom: value }),
        }
    );
    createNumberInput(
        appearanceSection,
        "editorMarginSides",
        "Editor Margin — Sides",
        "Left & right inset for the fullscreen / mounted-tab editor (px).",
        {
            min: 0,
            max: 64,
            step: 1,
            getter: () => this._settings.appearance.editorMargins?.sides ?? 0,
            onChange: (value) => updateCategory("appearance", "editorMargins", { ...(this._settings.appearance.editorMargins || {}), sides: value }),
        }
    );
    addSectionReset(
        appearanceSection,
        "Reset Appearance Section",
        "Restore waveform, label display, lane tint, scene outline, and editor margin defaults.",
        () => this._updateSettings({ appearance: DEFAULT_EDITOR_SETTINGS.appearance })
    );

    const projectDefaultsSection = createSection(
        "Project Defaults",
        "Values used to prefill new projects and new blank scenes."
    );
    createNumberInput(
        projectDefaultsSection,
        "defaultProjectFps",
        "Default FPS",
        "Used to prefill create-project widgets in SonderEditor.",
        {
            min: 1,
            max: 240,
            step: 1,
            getter: () => this._settings.projectDefaults.fps,
            onChange: (value) => updateCategory("projectDefaults", "fps", value),
        }
    );
    createNumberInput(
        projectDefaultsSection,
        "defaultProjectWidth",
        "Default Project Width",
        "Used as the starting width for newly created projects.",
        {
            min: 64,
            max: 8192,
            step: 8,
            getter: () => this._settings.projectDefaults.width,
            onChange: (value) => updateCategory("projectDefaults", "width", Math.round(value)),
        }
    );
    createNumberInput(
        projectDefaultsSection,
        "defaultProjectHeight",
        "Default Project Height",
        "Used as the starting height for newly created projects.",
        {
            min: 64,
            max: 8192,
            step: 8,
            getter: () => this._settings.projectDefaults.height,
            onChange: (value) => updateCategory("projectDefaults", "height", Math.round(value)),
        }
    );
    createNumberInput(
        projectDefaultsSection,
        "defaultSceneDuration",
        "Default New-Scene Duration",
        "Applies only when creating a new blank scene; duplicated scenes keep their source duration.",
        {
            min: 1,
            max: MAX_SCENE_DURATION_FRAMES,
            step: 1,
            getter: () => this._settings.projectDefaults.newSceneDuration,
            onChange: (value) => updateCategory("projectDefaults", "newSceneDuration", Math.round(value)),
        }
    );
    createNumberInput(
        projectDefaultsSection,
        "defaultGuideStrength",
        "Default Guide Strength",
        "Applied to new guide frames, including image drops and clip snapshots.",
        {
            min: 0,
            max: 1,
            step: 0.05,
            getter: () => this._settings.projectDefaults.defaultGuideStrength,
            onChange: (value) => updateCategory("projectDefaults", "defaultGuideStrength", value),
        }
    );
    createNumberInput(
        projectDefaultsSection,
        "defaultMotionDriverStrength",
        "Default Driver Strength",
        "Applied when creating driver clips.",
        {
            min: 0,
            max: 1,
            step: 0.05,
            getter: () => this._settings.projectDefaults.defaultMotionDriverStrength,
            onChange: (value) => updateCategory("projectDefaults", "defaultMotionDriverStrength", value),
        }
    );
    createSelect(
        projectDefaultsSection,
        "defaultFitMode",
        "Default Fit Mode",
        "How new clips and guides fill the scene frame when their aspect differs. Override per item in the timeline.",
        FIT_MODE_OPTIONS,
        () => this._settings.projectDefaults.defaultFitMode,
        (value) => updateCategory("projectDefaults", "defaultFitMode", value)
    );
    createSelect(
        projectDefaultsSection,
        "defaultCropPosition",
        "Default Crop Anchor",
        "Anchor used when a new item's fit mode is Fill (crop).",
        CROP_POSITION_OPTIONS,
        () => this._settings.projectDefaults.defaultCropPosition,
        (value) => updateCategory("projectDefaults", "defaultCropPosition", value)
    );
    createSelect(
        projectDefaultsSection,
        "defaultTemplateId",
        "Default Template",
        "Used when creating new projects from the editor node.",
        templateOptions(),
        () => this._settings.projectDefaults.defaultTemplateId || "free",
        (value) => updateCategory("projectDefaults", "defaultTemplateId", value)
    );
    addSectionReset(
        projectDefaultsSection,
        "Reset Project Defaults Section",
        "Restore new-project, new-scene, guide, driver, fit, crop, and template defaults.",
        () => this._updateSettings({ projectDefaults: DEFAULT_EDITOR_SETTINGS.projectDefaults })
    );
    body.appendChild(modelTemplatesSection);
    this._renderModelTemplateSettings();

    const gallerySection = createSection(
        "Asset Gallery",
        "Global defaults for gallery ordering and inspector presentation."
    );
    createSelect(
        gallerySection,
        "gallerySortMode",
        "Default Sort Mode",
        "New gallery instances use this order unless changed later.",
        GALLERY_SORT_OPTIONS,
        () => this._settings.gallery.sortMode,
        (value) => updateCategory("gallery", "sortMode", value)
    );
    createCheckbox(
        gallerySection,
        "galleryInspectorCollapsed",
        "Inspector Starts Collapsed",
        "Open the shared asset gallery with the right-side inspector hidden.",
        () => this._settings.gallery.inspectorCollapsed,
        (checked) => updateCategory("gallery", "inspectorCollapsed", checked)
    );
    createSelect(
        gallerySection,
        "galleryThumbnailSize",
        "Thumbnail Size",
        "Controls the default media preview size in gallery lists and trash.",
        GALLERY_THUMBNAIL_SIZE_OPTIONS,
        () => this._settings.gallery.thumbnailSize,
        (value) => updateCategory("gallery", "thumbnailSize", value)
    );
    createCheckbox(
        gallerySection,
        "galleryArtifactInspectorExpanded",
        "Artifact Inspector Expanded",
        "Show the artifact metadata inspector in its expanded state by default.",
        () => this._settings.gallery.artifactInspectorExpanded,
        (checked) => updateCategory("gallery", "artifactInspectorExpanded", checked)
    );
    createCheckbox(
        gallerySection,
        "galleryStickyFolderHeaders",
        "Sticky Folder Headers",
        "Keep the current Root, folder, or Trash header visible while scrolling the gallery.",
        () => this._settings.gallery.stickyFolderHeaders !== false,
        (checked) => updateCategory("gallery", "stickyFolderHeaders", checked)
    );
    createNumberInput(
        gallerySection,
        "galleryPreloadFollowingAssets",
        "Preload Following Assets",
        `Load generation details for this many assets after the one you are inspecting, in the order you move through them. 0 turns preloading off; at most ${GALLERY_PRELOAD_FOLLOWING_MAX}.`,
        {
            min: 0,
            max: GALLERY_PRELOAD_FOLLOWING_MAX,
            step: 1,
            getter: () => this._settings.gallery.preloadFollowingAssets,
            onChange: (value) => updateCategory("gallery", "preloadFollowingAssets",
                Math.min(GALLERY_PRELOAD_FOLLOWING_MAX, Math.max(0, Math.round(value)))),
        }
    );
    createCheckbox(
        gallerySection,
        "galleryPreloadNewAssets",
        "Preload New Assets",
        "Load generation details for takes and other assets as they arrive, so they are ready when you inspect them.",
        () => this._settings.gallery.preloadNewAssets !== false,
        (checked) => updateCategory("gallery", "preloadNewAssets", checked)
    );
    createNumberInput(
        gallerySection,
        "galleryMaxCachedProvenanceDetails",
        "Max Cached Provenance Details",
        "How many loaded generation details each gallery keeps for reuse. 0 keeps all of them. Details on screen are always kept.",
        {
            min: 0,
            max: GALLERY_PROVENANCE_CACHE_MAX,
            step: 1,
            getter: () => this._settings.gallery.maxCachedProvenanceDetails,
            onChange: (value) => updateCategory("gallery", "maxCachedProvenanceDetails",
                Math.min(GALLERY_PROVENANCE_CACHE_MAX, Math.max(0, Math.round(value)))),
        }
    );
    createNumberInput(
        gallerySection,
        "trashRetentionDays",
        "Trash Retention Days",
        "Hard-delete trashed assets after this many days during asset refresh/open sync.",
        {
            min: 0,
            max: 36500,
            step: 1,
            getter: () => this._trashRetentionDays(),
            onChange: (value) => updateCategory("render", "trashRetentionDays", Math.max(0, Math.round(value))),
        }
    );
    createPresetNumberInput(
        gallerySection,
        "trashMaxSizeMB",
        "Trash Max Size",
        "Optional decimal-MB cap for trashed asset source files. Oldest trash is purged first during asset refresh/open sync.",
        {
            options: TRASH_SIZE_MB_PRESETS,
            min: 0,
            max: 100000000,
            step: 0.1,
            integer: false,
            allowNull: true,
            customDefault: 250,
            getter: () => this._settings.render?.trashMaxSizeMB ?? null,
            onChange: (value) => updateCategory("render", "trashMaxSizeMB", value),
        }
    );
    const thumbnailRepairControl = createRow(
        gallerySection,
        "Current Project Thumbnails",
        "Regenerate only missing thumbnails for active video, image, and audio assets. Existing thumbnails, Trash, filmstrips, and waveforms are left unchanged.",
    );
    thumbnailRepairControl.style.flexDirection = "column";
    thumbnailRepairControl.style.alignItems = "flex-end";
    const thumbnailRepairStatus = document.createElement("span");
    thumbnailRepairStatus.style.cssText = "font-size:10px;color:#9aa4af;max-width:230px;text-align:right;";
    const thumbnailRepairButton = document.createElement("button");
    thumbnailRepairButton.type = "button";
    thumbnailRepairButton.addEventListener("click", () => {
        Promise.resolve(this._toggleThumbnailBulkRepair?.()).catch(() => {});
    });
    thumbnailRepairControl.append(thumbnailRepairStatus, thumbnailRepairButton);
    controls.thumbnailRepairStatus = thumbnailRepairStatus;
    controls.thumbnailRepairButton = thumbnailRepairButton;
    addSectionReset(
        gallerySection,
        "Reset Gallery Section",
        "Restore gallery sort, scope, view, thumbnail, inspector, sticky-header, preloading, detail-cache, and trash-cleanup defaults.",
        () => this._updateSettings({
            gallery: DEFAULT_EDITOR_SETTINGS.gallery,
            render: {
                trashRetentionDays: DEFAULT_EDITOR_SETTINGS.render.trashRetentionDays,
                trashMaxSizeMB: DEFAULT_EDITOR_SETTINGS.render.trashMaxSizeMB,
            },
        })
    );

    const proxiesSection = createSection(
        "Proxies",
        "Playable copies of videos this browser can't play, such as ProRes and FFV1. Every preview shows the proxy; render and export always use the original. Proxy Preset and Build Proxies are PROJECT-WIDE.",
        "proxies"
    );
    createSelect(
        proxiesSection, "proxyPreset", "Proxy Preset (project-wide)",
        "The Save Video preset proxies are encoded with, at full size, with a lossless copy of the sound. Existing proxies keep theirs until you regenerate them. Saved with this project.",
        PROXY_PRESET_OPTIONS,
        () => this._proxySettingsShown?.preset || "High Quality MP4",
        (value) => { Promise.resolve(this._setProxySetting?.("proxy_preset", value)).catch(() => {}); }
    );
    createSelect(
        proxiesSection, "proxyTiming", "Build Proxies (project-wide)",
        "When proxies of new videos are built. Build now always builds at once. Saved with this project.",
        PROXY_TIMING_OPTIONS,
        () => this._proxySettingsShown?.timing || "idle",
        (value) => { Promise.resolve(this._setProxySetting?.("proxy_build_timing", value)).catch(() => {}); }
    );
    const proxyUsageControl = createRow(
        proxiesSection,
        "This Project's Proxies",
        "Rebuild proxies with the current preset, or delete them to free disk space. Choose which videos in the dialog.",
    );
    proxyUsageControl.style.flexDirection = "column";
    proxyUsageControl.style.alignItems = "flex-end";
    const proxyUsageLabel = document.createElement("span");
    proxyUsageLabel.style.cssText = `font-size:10px;color:${COLORS.textSecondary};max-width:230px;text-align:right;`;
    proxyUsageLabel.textContent = "Calculating…";
    const proxyButtons = document.createElement("div");
    proxyButtons.style.cssText = "display:flex;gap:6px;";
    const proxyRegenerateButton = document.createElement("button");
    proxyRegenerateButton.type = "button";
    proxyRegenerateButton.textContent = "Regenerate Proxies…";
    proxyRegenerateButton.style.cssText = chromeButtonCss({ variant: "subtle", padding: "5px 10px", fontSize: "10px", radius: "6px" });
    proxyRegenerateButton.addEventListener("click", () => {
        if (!proxyRegenerateButton.disabled) Promise.resolve(this._openProxyMaintenance?.("regenerate")).catch(() => {});
    });
    const proxyDeleteButton = document.createElement("button");
    proxyDeleteButton.type = "button";
    proxyDeleteButton.textContent = "Delete Proxies…";
    proxyDeleteButton.style.cssText = chromeButtonCss({ variant: "danger", padding: "5px 10px", fontSize: "10px", radius: "6px" });
    proxyDeleteButton.addEventListener("click", () => {
        if (!proxyDeleteButton.disabled) Promise.resolve(this._openProxyMaintenance?.("delete")).catch(() => {});
    });
    proxyButtons.append(proxyRegenerateButton, proxyDeleteButton);
    proxyUsageControl.append(proxyUsageLabel, proxyButtons);
    Object.assign(controls, { proxyUsageLabel, proxyRegenerateButton, proxyDeleteButton });

    // Last on purpose: an experimental, opt-in entry (Phase 4 Decision 2).
    const sdkSection = createSection(
        "Sonder App (experimental)",
        "Run a workflow on a project from its own page, without the ComfyUI canvas. Needs two Python packages in ComfyUI's environment."
    );
    const sdkPackagesWrap = createRow(sdkSection, "Packages", "comfy-sdk and comfy-api-proxy, pinned versions. Install only adds packages; Uninstall removes only what it added.");
    const sdkInstallButton = document.createElement("button");
    sdkInstallButton.type = "button";
    sdkInstallButton.textContent = "Install";
    sdkInstallButton.style.cssText = chromeButtonCss({ variant: "primary", padding: "5px 10px", fontSize: "10px", radius: "6px" });
    sdkInstallButton.addEventListener("click", () => { Promise.resolve(this._installSdk?.()).catch(() => {}); });
    const sdkUninstallButton = document.createElement("button");
    sdkUninstallButton.type = "button";
    sdkUninstallButton.textContent = "Uninstall";
    sdkUninstallButton.style.cssText = chromeButtonCss({ variant: "subtle", padding: "5px 10px", fontSize: "10px", radius: "6px" });
    sdkUninstallButton.addEventListener("click", () => { Promise.resolve(this._uninstallSdk?.()).catch(() => {}); });
    sdkPackagesWrap.append(sdkInstallButton, sdkUninstallButton);
    const sdkStatusLine = document.createElement("div");
    sdkStatusLine.style.cssText = `font-size:10px; line-height:1.45; color:${COLORS.textSecondary}; overflow-wrap:anywhere;`;
    const sdkMessages = document.createElement("div");
    sdkMessages.style.cssText = "display:none; flex-direction:column; gap:4px;";
    sdkSection.append(sdkStatusLine, sdkMessages);
    const sdkLauncherWrap = createRow(sdkSection, "Launcher", "Choose a workflow and a project, then open the editor on them.");
    const sdkLauncherButton = document.createElement("button");
    sdkLauncherButton.type = "button";
    sdkLauncherButton.textContent = "Open Launcher";
    sdkLauncherButton.title = "Open the Sonder App Launcher in its own tab";
    sdkLauncherButton.style.cssText = chromeButtonCss({ variant: "subtle", padding: "5px 10px", fontSize: "10px", radius: "6px" });
    sdkLauncherButton.addEventListener("click", () => this._openSonderLauncher?.());
    sdkLauncherWrap.appendChild(sdkLauncherButton);
    createCheckbox(
        sdkSection,
        "sdkShowLauncherButton",
        "Show Launcher Button In The Editor",
        "Adds a Launcher icon beside Settings in the toolbar, in every editor mode.",
        () => !!this._settings.sdk?.showLauncherButton,
        (checked) => updateCategory("sdk", "showLauncherButton", checked)
    );
    Object.assign(controls, { sdkStatusLine, sdkMessages, sdkInstallButton, sdkUninstallButton });

    backdrop.appendChild(panel);
    document.body.appendChild(backdrop);
    this._settingsPanelEl = backdrop;
    syncSettingsPanelControls.call(this);
    Promise.resolve(this._loadServerSettings?.()).catch(() => {});
    Promise.resolve(this._loadSdkSetup?.()).catch(() => {});
    Promise.resolve(this._refreshRenderCacheUsage?.()).catch(() => {});
    Promise.resolve(this._refreshProxyOverview?.()).catch(() => {});

    backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) this._hideSettingsPanel();
    });
    this._settingsPanelKeyOff = registerKeyboardConsumer({
        id: this._keyboardConsumerId("settings"),
        priority: KEY_PRIORITY.OVERLAY,
        keydown: (e) => {
            if (e.key === "Escape") {
                this._hideSettingsPanel();
                return true;
            }
            return false;
        },
    });
}

function hideSettingsPanel() {
    if (this._settingsPanelEl) {
        this._settingsPanelEl.remove();
        this._settingsPanelEl = null;
        this._settingsPanelControls = null;
        this._renderModelTemplateSettings = null;
        this._renderPromptChannelTemplateSettings = null;
    }
    if (this._settingsPanelKeyOff) {
        this._settingsPanelKeyOff();
        this._settingsPanelKeyOff = null;
    }
}
