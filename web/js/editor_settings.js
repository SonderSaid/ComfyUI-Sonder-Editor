import {
    DEFAULT_NEW_PROJECT_CHANNEL_TEMPLATE_ID,
    PROMPT_CHANNEL_TEMPLATE_PRESETS,
    getChannelTemplate,
    strictNormalizeChannelTemplate,
} from "./prompt_channel_templates.js";
import {
    normalizePromptAttachments,
    normalizePromptDocument,
} from "./prompt_context_chips.js";
import { normalizePlace } from "./run_card_geometry.js";
import { RUN_STATUS_MODES } from "./run_status_view.js";
import { normalizeLayoutMap } from "./views_model.js";

// Renamed during the Sonder pivot. No fallback read by design.
const SETTINGS_STORAGE_KEY = "sonder-editor-settings";
const SETTINGS_VERSION = 1;

// The longest scene an author may write, in frames. The server's own cap is
// `MAX_SCENE_DURATION_FRAMES` in `server/routes.py`, and
// `tests/test_scene_duration_cap.py` keeps the two equal.
export const MAX_SCENE_DURATION_FRAMES = 99999;
// The cap as every duration and FPS-refusal toast shows it ("99,999").
export const SCENE_DURATION_LIMIT_LABEL = MAX_SCENE_DURATION_FRAMES.toLocaleString("en-US");

export const GALLERY_SORT_OPTIONS = [
    { value: "newest", label: "Newest" },
    { value: "oldest", label: "Oldest" },
    { value: "name", label: "Name" },
    { value: "type", label: "Type" },
    { value: "duration", label: "Duration" },
    { value: "resolution", label: "Resolution" },
];

export const GALLERY_THUMBNAIL_SIZE_OPTIONS = [
    { value: "small", label: "Small" },
    { value: "medium", label: "Medium" },
    { value: "large", label: "Large" },
];

export const GALLERY_TAB_OPTIONS = [
    { value: "all", label: "All" },
    { value: "video", label: "Videos" },
    { value: "image", label: "Images" },
    { value: "audio", label: "Audio" },
    { value: "artifact", label: "Artifacts" },
];

export const GALLERY_SCOPE_OPTIONS = [
    { value: "all", label: "All" },
    { value: "favorites", label: "Favorites" },
    { value: "current_scene", label: "Current Scene" },
];

// Controls sidebar layout (SDK v2 Phase 4): one line per setting, or cards.
export const CONTROLS_VIEW_OPTIONS = [
    { value: "rows", label: "Rows", description: "One line per setting: the most on screen." },
    { value: "cards", label: "Cards", description: "Each setting on its own card, with room for notes." },
];

export const GALLERY_VIEW_OPTIONS = [
    { value: "folders", label: "Folders" },
    { value: "flat", label: "Flat" },
];

export const PLAYBACK_RESOLUTION_OPTIONS = [
    { value: "full", label: "Full" },
    { value: "half", label: "Half" },
    { value: "quarter", label: "Quarter" },
];

export const DIRECT_STREAMING_MODE_EXPERT_FLAG = "SONDER_EXPERT_DIRECT_STREAMING";
export const DIRECT_STREAMING_MODE_VISIBLE = false;

const INTERNAL_STREAMING_MODE_OPTIONS = [
    { value: "auto", label: "Auto (recommended)" },
    { value: "direct", label: "Direct streaming (expert)" },
    { value: "blob", label: "Full download (blob)" },
];

export function isDirectStreamingModeEnabled() {
    if (DIRECT_STREAMING_MODE_VISIBLE) return true;
    return safeStorageGet(DIRECT_STREAMING_MODE_EXPERT_FLAG) === "1";
}

export const STREAMING_MODE_OPTIONS = INTERNAL_STREAMING_MODE_OPTIONS.filter(
    (entry) => entry.value !== "direct" || isDirectStreamingModeEnabled()
);

export const CLIP_LABEL_MODE_OPTIONS = [
    { value: "name_duration", label: "Name + Duration" },
    { value: "name_only", label: "Name Only" },
    { value: "duration_only", label: "Duration Only" },
    { value: "hidden", label: "Hidden" },
];

export const CLIP_LABEL_VERTICAL_ALIGN_OPTIONS = [
    { value: "top", label: "Top" },
    { value: "middle", label: "Middle" },
    { value: "bottom", label: "Bottom" },
];

export const CLIP_LABEL_HORIZONTAL_ALIGN_OPTIONS = [
    { value: "start", label: "Start" },
    { value: "middle", label: "Middle" },
    { value: "end", label: "End" },
];

export const TAKE_PLACEMENT_MODE_OPTIONS = [
    { value: "trimmed", label: "Trimmed (default)" },
    { value: "untrimmed", label: "Untrimmed (show context)" },
];

export const SAVE_PRESET_OPTIONS = [
    { value: "Compatible MP4", label: "Compatible MP4", description: "MP4, H.264, yuv420p, AAC 192 kbps, BT.709 tagged, browser preview compatible." },
    { value: "High Quality MP4", label: "High Quality MP4", description: "MP4, H.264 CRF 14, yuv420p, AAC 256 kbps, BT.709 tagged, browser preview compatible." },
    { value: "Editing Master MP4", label: "Editing Master MP4", description: "MP4, H.264 CRF 10 all-intra, yuv444p, FLAC 24-bit audio, BT.709 tagged; recommended round-trip master. Browser/OS preview not guaranteed." },
    { value: "ProRes 422 HQ", label: "ProRes 422 HQ", description: "MOV, ProRes 422 HQ, yuv422p10le, PCM 24-bit audio, BT.709 tagged; editing handoff file." },
    { value: "Lossless FFV1 (RGB)", label: "Lossless FFV1 (RGB)", description: "MKV, FFV1 lossless RGB, gbrp, FLAC 24-bit audio; archive/diagnostic output." },
    { value: "Custom", label: "Custom", description: "Expose allowlisted expert controls for video files or PNG image sequences." },
];

export const DEFAULT_SAVE_PRESET = "High Quality MP4";

export const CUSTOM_OUTPUT_KIND_VIDEO = "Video File";
export const CUSTOM_OUTPUT_KIND_PNG_SEQUENCE = "PNG Sequence";
export const CUSTOM_OUTPUT_KIND_OPTIONS = [CUSTOM_OUTPUT_KIND_VIDEO, CUSTOM_OUTPUT_KIND_PNG_SEQUENCE];
export const CUSTOM_CONTAINER_OPTIONS = ["mp4", "mov", "mkv"];
export const CUSTOM_VIDEO_CODEC_OPTIONS = ["libx264", "libx265", "prores_ks", "ffv1"];
export const CUSTOM_PIX_FMT_OPTIONS = ["yuv420p", "yuv444p", "yuv422p10le", "gbrp"];
export const CUSTOM_ENCODER_PRESET_OPTIONS = [
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
];
export const CUSTOM_AUDIO_CODEC_OPTIONS = ["aac", "pcm_s16le", "flac", "none"];

export const TIMECODE_MODE_OPTIONS = [
    { value: "frames", label: "Frames" },
    { value: "timecode", label: "Timecode" },
];

export const SNAP_TARGET_OPTIONS = [
    { key: "playhead", label: "Playhead" },
    { key: "selection", label: "Selection Edges" },
    { key: "clipEdges", label: "Video Clip Edges" },
    { key: "audioEdges", label: "Audio Clip Edges" },
    { key: "guides", label: "Guide Frames" },
    { key: "promptSections", label: "Prompt Sections" },
    { key: "referenceItems", label: "Reference Item Edges" },
    { key: "sceneBounds", label: "Scene Bounds" },
];

// Legacy flat-constraint param keys — retained only so `normalizeCustomTemplate`
// can migrate pre-v2 custom templates (see migration block below). Templates v2
// stores hard/soft blocks instead of a per-param `constraints` map.
export const MODEL_TEMPLATE_PARAM_KEYS = ["width", "height", "frames", "fps"];

// Model templates v2: `hard` = enforced by snapping/validation (divisibility, the
// `Nn+1` frame rule, fps allow-list); `soft` = advisory hints that never clamp
// (recommended/ceiling resolution, aspect ratios, duration band). Constraint
// VALUES come from official model repos/cards — see plans/ notes. Soft duration
// bands are tunable defaults, not hard limits.
export const BUILTIN_MODEL_TEMPLATES = [
    { id: "free", name: "No Model Template", builtIn: true, hard: {}, soft: {} },
    {
        // LTX 2.5 keeps LTX 2.3's rules (official card, 2026-10-13: width and
        // height divisible by 32, num_frames % 8 == 1), so one template serves
        // both; the id stays for saved projects and workflows.
        id: "ltx-2.3",
        name: "LTX 2.3 / 2.5",
        builtIn: true,
        hard: {
            dimensionStep: 32, dimensionOffset: 0, evenLatentDimensions: true,
            frameStep: 8, frameOffset: 1,
            fps: [24, 25, 48, 50],
            // The audio VAE's encode rate and crop block (ComfyUI `comfy/sd.py`,
            // LTX audio branch; 2.3 and 2.5 share one audio VAE).
            audioGrid: { rate: 44100, block: 4096 },
        },
        soft: {
            minDimension: 64,
            recommendedRes: [[1280, 720]],
            maxRes: [3840, 2160],
            recommendedDuration: { minSec: 1, maxSec: 20 },
        },
    },
    {
        // Fixed 24fps with a 17k+5 length grid; 768x1344 is the native canvas
        // ceiling, so `maxRes` is the model's limit rather than an upscale target.
        id: "minimax-h3",
        name: "MiniMax H3",
        builtIn: true,
        hard: {
            dimensionStep: 32, dimensionOffset: 0, evenLatentDimensions: false,
            frameStep: 17, frameOffset: 5,
            fps: [24],
            // ComfyUI `comfy/sd.py`, MiniMax H3 audio VAE branch.
            audioGrid: { rate: 32000, block: 800 },
        },
        soft: {
            minDimension: 64,
            recommendedRes: [[1344, 768], [768, 1344], [1024, 1024], [864, 480]],
            maxRes: [1344, 768],
            recommendedDuration: { minSec: 5, maxSec: 15 },
        },
    },
    {
        id: "wan",
        name: "Wan 2.1 / 2.2 (14B)",
        builtIn: true,
        hard: {
            dimensionStep: 16, dimensionOffset: 0, evenLatentDimensions: false,
            frameStep: 4, frameOffset: 1,
            fps: [16],
        },
        soft: {
            minDimension: 64,
            recommendedRes: [[832, 480], [1280, 720], [832, 832]],
            maxRes: [1280, 720],
            recommendedDuration: { minSec: 2, maxSec: 5 },
        },
    },
    {
        id: "wan-2.2-5b",
        name: "Wan 2.2 (TI2V-5B)",
        builtIn: true,
        hard: {
            dimensionStep: 32, dimensionOffset: 0, evenLatentDimensions: false,
            frameStep: 4, frameOffset: 1,
            fps: [24],
        },
        soft: {
            minDimension: 64,
            recommendedRes: [[1280, 720]],
            maxRes: [1280, 720],
            recommendedDuration: { minSec: 2, maxSec: 5 },
        },
    },
    {
        id: "hunyuan-1.5",
        name: "HunyuanVideo 1.5",
        builtIn: true,
        hard: {
            dimensionStep: 16, dimensionOffset: 0, evenLatentDimensions: false,
            frameStep: 4, frameOffset: 1,
            fps: [24],
        },
        soft: {
            minDimension: 64,
            recommendedRes: [[1280, 720]],
            maxRes: [1920, 1080],
            recommendedDuration: { minSec: 5, maxSec: 10 },
        },
    },
    {
        id: "cogvideox-1.5",
        name: "CogVideoX 1.5 (T2V)",
        builtIn: true,
        hard: {
            dimensionStep: 16, dimensionOffset: 0, evenLatentDimensions: false,
            frameStep: 16, frameOffset: 1,
            fps: [16],
        },
        soft: {
            minDimension: 768,
            recommendedRes: [[1360, 768]],
            maxRes: [1360, 768],
            recommendedDuration: { minSec: 5, maxSec: 10 },
        },
    },
    {
        id: "cogvideox-1.5-i2v",
        name: "CogVideoX 1.5 (I2V)",
        builtIn: true,
        hard: {
            dimensionStep: 16, dimensionOffset: 0, evenLatentDimensions: false,
            frameStep: 8, frameOffset: 1,
            fps: [8],
        },
        soft: {
            minDimension: 768,
            recommendedRes: [[1360, 768]],
            maxRes: [1360, 1360],
            recommendedDuration: { minSec: 2, maxSec: 6 },
        },
    },
];

export const RESOLUTION_TIERS = [
    { label: "~480p", c: 640 },
    { label: "~540p", c: 720 },
    { label: "~720p", c: 960 },
    { label: "~1080p", c: 1440 },
    { label: "~1440p", c: 1920 },
    { label: "~4K", c: 2880 },
];

export const ASPECT_RATIO_PRESETS = [
    { label: "16:9", a: 16, b: 9 },
    { label: "4:3", a: 4, b: 3 },
    { label: "3:4", a: 3, b: 4 },
    { label: "1:1", a: 1, b: 1 },
    { label: "21:9", a: 21, b: 9 },
    { label: "9:16", a: 9, b: 16 },
    { label: "Free", a: 0, b: 0 },
];

export const DEFAULT_EDITOR_SETTINGS = {
    version: SETTINGS_VERSION,
    meta: {
        legacyGalleryPrefsMigrated: false,
    },
    layout: {
        scaleToolbar: 1.0,
        scaleTrackHeaders: 1.0,
        scaleTimeline: 1.0,
        scaleGallery: 1.0,
        scaleControls: 1.0,
        queuePanelExpanded: false,
        queueBatchCollapsedByProject: {},
        trackCollapseByScene: {},
        activeSelectionByProjectScene: {},
        timelinePixelsPerFrame: 3,
        labelWidth: 0,
        labelWidthFullscreen: 0,
        fullscreenSidebarWidth: 0,
        fullscreenSidebarContent: "assets",
        fullscreenTimelineHeight: 0,
    },
    timelineBehavior: {
        linkedVideoAudioDrop: true,
        // A take dropped from Assets returns to its recorded time and trim.
        restoreTakePlacement: true,
        snappingEnabled: true,
        snapThreshold: 5,
        // Pointer placements, off by default: the frame threshold can pull
        // a scrub or a cut far when zoomed in.
        snapPlayhead: false,
        snapRazor: false,
        snapTargets: {
            playhead: true,
            selection: true,
            clipEdges: true,
            audioEdges: true,
            guides: true,
            promptSections: true,
            referenceItems: true,
            sceneBounds: true,
        },
        timecodeMode: "frames",
    },
    playback: {
        loopSelection: false,
        autoScrollPlayhead: true,
        returnToPlaybackStart: false,
        resolution: "full",
        prebufferEnabled: true,
        prebufferLookaheadMs: 5000,
        // Warm-ahead tuning. Depth/cap warm more clip boundaries ahead, while
        // decodeConcurrency bounds simultaneous video seek+decode work.
        prebufferBoundaryDepth: 12,
        prebufferMaxEntries: 64,
        decodeConcurrency: 8,
        // Soft target for retained whole-file playback blobs, in bytes. These are
        // real resident RAM (measured ~+495 MB process working set for 458 MB of
        // blobs), and before this existed a session retained 235-526 MB with zero
        // evictions. `null` = unlimited, which reproduces exactly that.
        // Unlike renderCacheMaxBytes, 0 does NOT mean "off": this cache backs
        // blob-mode playback, so a zero budget would thrash every entry. The
        // normalizer floors any positive value at 256 MB for that reason.
        sourceCacheMaxBytes: 1_000_000_000,
        streamingMode: "auto",
        adaptiveRebuffer: true,
        rebufferEnterMs: 250,
        rebufferMaxMs: 4000,
    },
    notifications: {
        toastDurationMs: 4000,
        errorToastDurationMs: 0, // 0 = stay until dismissed
        // The run card: where run status shows ("card", "pill", "off"), the size
        // the card was last given, and where it stands on the canvas and in the
        // editor views (`run_card_geometry.js`; null = bottom right). A change of
        // this alone redraws nothing else (`onlyRunCardChanged`).
        runCard: { show: "card", compact: false, position: { canvas: null, editor: null } },
        // The browser's own notification when runs finish out of view (`run_system_notice.js`).
        systemNotifications: false,
    },
    appearance: {
        waveformAccent: "#89a4bc",
        timelineBrightness: 100,
        clipLabelMode: "name_duration",
        clipLabelVerticalAlign: "middle",
        clipLabelHorizontalAlign: "start",
        // A ★ on clips, audio and guides whose asset is a favorite.
        timelineFavoriteStars: true,
        sceneOutline: true,
        laneTintOverrides: {
            video: "",
            audio: "",
            motion_driver: "",
            reference: "",
        },
        editorMargins: { top: 16, bottom: 16, sides: 0 }, // px; `sides` = left & right
    },
    batchRender: {
        maxFramesPerChunk: 121,
    },
    render: {
        takePlacementMode: "trimmed",
        linkedTakePlacement: true,
        takePlacementMuted: false,
        keepTakePadding: false,
        defaultSavePreset: DEFAULT_SAVE_PRESET,
        maxRenderCacheSizeBytes: 0,
        trashRetentionDays: 5,
        trashMaxSizeMB: 5000,
        export: {
            lastPreset: DEFAULT_SAVE_PRESET,
            lastCustomEncode: null,
            filenamePrefix: "",
            includeVideo: true,
            includeAudio: true,
            placeAsTake: true,
        },
    },
    guides: {
        guideSnapshotMaxLongEdge: 0,
        hoverPreviewEnabled: true,
        hoverPreviewSize: 240,
    },
    modelTemplates: {
        customTemplates: [],
        builtinOverrides: {},
    },
    promptChannelTemplates: {
        customTemplates: [],
    },
    promptTemplates: [],
    prompts: {
        queueSectionBatch: false,
        hoverPreviewEnabled: true,
        panelMode: "structured",
        // Browser-local presentation choice inside Writing mode. The authored
        // PromptDocument remains the sole draft authority in either view.
        writingView: "source",
        panelChannelBoxHeight: 0,
        panelGlobalBoxHeight: 0,
        panelDraftBoxHeight: 0,
        contextMenuHintDismissed: false,
        writingDraftByProjectScene: {},
    },
    projectDefaults: {
        fps: 24,
        width: 1280,
        height: 720,
        newSceneDuration: 241,
        defaultGuideStrength: 0.7,
        defaultMotionDriverStrength: 0.95,
        defaultTemplateId: "free",
        defaultChannelTemplateId: DEFAULT_NEW_PROJECT_CHANNEL_TEMPLATE_ID,
        defaultFitMode: "cover",
        defaultCropPosition: "center",
    },
    gallery: {
        sortMode: "newest",
        activeTab: "all",
        scopeMode: "all",
        viewMode: "folders",
        inspectorCollapsed: false,
        thumbnailSize: "small",
        artifactInspectorExpanded: false,
        stickyFolderHeaders: true,
        // Provenance details fetched ahead of the selection in each inspection surface's
        // navigation order. 0 disables; 63 keeps the selection plus its window in one
        // 64-id route batch.
        preloadFollowingAssets: 50,
        // Background detail fetch for assets that appear while a gallery is mounted.
        preloadNewAssets: true,
        // Reusable provenance details kept per gallery instance; 0 is unlimited.
        // Details on screen are held outside this cap.
        maxCachedProvenanceDetails: 0,
    },
    inspector: {
        compareLayout: "divider",
        sideBySideLinkZoom: true,
        audioCompareWaveformLayout: "stacked",
        audioCompareMonitor: "a",
        compareCycleSide: "B",
        referenceMediaViewMode: "source",
        // What a video or audio in the single Inspect view does when it ends:
        // stop, loop, or open the next playable item and play it.
        endOfMedia: "stop",
        // Whether long lines wrap in Inspect's text stage.
        textWrap: true,
    },
    // Sonder App (Settings → Sonder App): the Launcher icon beside ⚙ in every
    // editor mode. Off by default; the entry is meant to be discreet.
    sdk: {
        showLauncherButton: false,
        launcher: { thumbnails: "animated", view: "grid", tileSize: "M", showHidden: false },
    },
    // Controls sidebar presentation (personal, every editor mode). Show advanced
    // reveals Controls their workflow marks Advanced; their values apply either way.
    // Show notes off hides the workflow's notes outside Manage and search.
    controls: { view: "rows", showAdvanced: false, showNotes: true },
    // Output Views pane layout per workflow (`c:<graph id>` on the canvas,
    // `a:<template id>` in the Sonder App): pane count, arrangement, each pane's
    // source, item, fit and zoom. The default (one Composite pane) is never stored; the
    // newest 64 workflows are kept. Not stored: holds, mute, who has the sound.
    views: { layoutByWorkflow: {} },
    // Browser preferences for Reference work (Settings → References). The
    // project-wide Reference settings there are stored with the project instead.
    references: {
        // Open Reference Lane Setup after the first item lands on a new or
        // empty Reference lane, where a template still has to be chosen.
        openLaneSetupOnFirstStage: true,
    },
};

const VALID_SORT_MODES = new Set(GALLERY_SORT_OPTIONS.map((entry) => entry.value));
const VALID_CONTROLS_VIEWS = new Set(CONTROLS_VIEW_OPTIONS.map((entry) => entry.value));
const VALID_THUMBNAIL_SIZES = new Set(GALLERY_THUMBNAIL_SIZE_OPTIONS.map((entry) => entry.value));
const VALID_GALLERY_TABS = new Set(GALLERY_TAB_OPTIONS.map((entry) => entry.value));
const VALID_GALLERY_SCOPES = new Set(GALLERY_SCOPE_OPTIONS.map((entry) => entry.value));
const VALID_GALLERY_VIEWS = new Set(GALLERY_VIEW_OPTIONS.map((entry) => entry.value));
export const GALLERY_PRELOAD_FOLLOWING_MAX = 63;
export const GALLERY_PROVENANCE_CACHE_MAX = 100000;
const VALID_PLAYBACK_RESOLUTIONS = new Set(PLAYBACK_RESOLUTION_OPTIONS.map((entry) => entry.value));
const VALID_STREAMING_MODES = new Set(INTERNAL_STREAMING_MODE_OPTIONS.map((entry) => entry.value));
const VALID_CLIP_LABEL_MODES = new Set(CLIP_LABEL_MODE_OPTIONS.map((entry) => entry.value));
const VALID_CLIP_LABEL_VERTICAL_ALIGNS = new Set(CLIP_LABEL_VERTICAL_ALIGN_OPTIONS.map((entry) => entry.value));
const VALID_CLIP_LABEL_HORIZONTAL_ALIGNS = new Set(CLIP_LABEL_HORIZONTAL_ALIGN_OPTIONS.map((entry) => entry.value));
const VALID_TIMECODE_MODES = new Set(TIMECODE_MODE_OPTIONS.map((entry) => entry.value));
const VALID_FULLSCREEN_SIDEBAR_CONTENT = new Set(["assets", "references", "controls"]);
const VALID_SAVE_PRESETS = new Set(SAVE_PRESET_OPTIONS.map((entry) => entry.value));
const VALID_SNAP_TARGETS = new Set(SNAP_TARGET_OPTIONS.map((entry) => entry.key));
const BUILTIN_MODEL_TEMPLATE_IDS = new Set(BUILTIN_MODEL_TEMPLATES.map((entry) => entry.id));

// Legacy model-template ids that earlier projects/settings may still carry.
// Resolution is frontend-only: the backend stores template_id as an opaque
// string, so normalizing here (the single chokepoint every consumer flows
// through) keeps legacy projects resolving and lets the next save write back
// the canonical id automatically. Must be declared up here with the other
// module-level config consts: the eager `currentSettings` initializer below
// calls normalizeEditorSettings() -> normalizeModelTemplateId() during module
// load, so a late `const` would throw a TDZ ReferenceError and abort the whole
// frontend extension.
const LEGACY_MODEL_TEMPLATE_ID_ALIASES = { "ltxv-2.3": "ltx-2.3" };

export function normalizeModelTemplateId(id) {
    return LEGACY_MODEL_TEMPLATE_ID_ALIASES[id] ?? id;
}
const VALID_COMPARE_LAYOUTS = new Set(["divider", "sideBySide"]);
const VALID_AUDIO_COMPARE_WAVEFORM_LAYOUTS = new Set(["stacked", "overlay"]);
const VALID_AUDIO_COMPARE_MONITORS = new Set(["a", "b", "both", "mute"]);
const VALID_COMPARE_CYCLE_SIDES = new Set(["A", "B"]);
const VALID_REFERENCE_MEDIA_VIEW_MODES = new Set(["source", "result"]);
export const VALID_END_OF_MEDIA = new Set(["stop", "loop", "next"]);
export const VALID_TAKE_PLACEMENT_MODES = new Set(TAKE_PLACEMENT_MODE_OPTIONS.map((entry) => entry.value));

// Per-item fit modes (mirror server/media_helpers.py FIT_MODES / CROP_POSITIONS).
// The defaults below ARE the fixed code constants — they only seed NEW items,
// never act as a render-time fallback (that lives in the backend from_dict).
export const FIT_MODE_OPTIONS = [
    { value: "fit", label: "Fit (black bars)" },
    { value: "pad_edge", label: "Fit (edge pad)" },
    { value: "cover", label: "Fill (crop)" },
    { value: "stretch", label: "Stretch" },
];
export const CROP_POSITION_OPTIONS = [
    { value: "center", label: "Center" },
    { value: "top", label: "Top" },
    { value: "bottom", label: "Bottom" },
    { value: "left", label: "Left" },
    { value: "right", label: "Right" },
];
export const VALID_FIT_MODES = new Set(FIT_MODE_OPTIONS.map((entry) => entry.value));
export const VALID_CROP_POSITIONS = new Set(CROP_POSITION_OPTIONS.map((entry) => entry.value));
export const DEFAULT_FIT_MODE = "cover";
export const DEFAULT_CROP_POSITION = "center";
// Project-durable Reference defaults; mirror media_helpers.resolve_reference_framing.
// These do not belong in browser-local DEFAULT_EDITOR_SETTINGS.
export const DEFAULT_REFERENCE_FIT_MODE = "cover";
export const DEFAULT_REFERENCE_CROP_POSITION = "center";
export function normalizeReferenceFraming(values) {
    return {
        fitMode: VALID_FIT_MODES.has(values?.reference_fit_mode)
            ? values.reference_fit_mode : DEFAULT_REFERENCE_FIT_MODE,
        cropPosition: VALID_CROP_POSITIONS.has(values?.reference_crop_position)
            ? values.reference_crop_position : DEFAULT_REFERENCE_CROP_POSITION,
    };
}
const VALID_CUSTOM_CONTAINERS = new Set(CUSTOM_CONTAINER_OPTIONS);
const VALID_CUSTOM_VIDEO_CODECS = new Set(CUSTOM_VIDEO_CODEC_OPTIONS);
const VALID_CUSTOM_PIX_FMTS = new Set(CUSTOM_PIX_FMT_OPTIONS);
const VALID_CUSTOM_ENCODER_PRESETS = new Set(CUSTOM_ENCODER_PRESET_OPTIONS);
const VALID_CUSTOM_AUDIO_CODECS = new Set(CUSTOM_AUDIO_CODEC_OPTIONS);

const listeners = new Set();

function clone(value) {
    return JSON.parse(JSON.stringify(value));
}

function safeStorageGet(key) {
    try {
        return window.localStorage.getItem(key);
    } catch {
        return null;
    }
}

function safeStorageSet(key, value) {
    try {
        window.localStorage.setItem(key, value);
    } catch {
        // Ignore unavailable storage.
    }
}

function readStoredJson(key, fallback = null) {
    const raw = safeStorageGet(key);
    if (!raw) return fallback;
    try {
        return JSON.parse(raw);
    } catch {
        return fallback;
    }
}

function parseStoredNumber(key) {
    const raw = safeStorageGet(key);
    if (raw == null || raw === "") return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
}

function clampNumber(value, min, max, fallback, round = false) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return fallback;
    const clamped = Math.max(min, Math.min(max, numeric));
    return round ? Math.round(clamped) : clamped;
}

function normalizeRenderCacheSizeBytes(value) {
    if (value === null) return null;
    if (typeof value !== "number" || !Number.isSafeInteger(value) || value <= 0) return 0;
    return value;
}

function coerceFiniteNumber(value, { integer = false, min = null } = {}) {
    if (value === "" || value === null || value === undefined) return undefined;
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return undefined;
    const nextValue = integer ? Math.round(numeric) : numeric;
    if (min != null && nextValue < min) return undefined;
    return nextValue;
}

function sanitizeTemplateId(value, fallback = "custom-template") {
    if (typeof value !== "string") return fallback;
    const normalized = value
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-+|-+$/g, "");
    return normalized || fallback;
}

// ── Templates v2 soft-field normalizers ───────────────────────────────
export function normalizeTemplateFpsList(raw) {
    let values = [];
    if (Array.isArray(raw)) {
        values = raw;
    } else if (raw && typeof raw === "object") {
        // Legacy {min,max} fps range → discrete endpoints (v1 migration).
        values = [raw.min, raw.max];
    }
    const cleaned = values
        .map((value) => coerceFiniteNumber(value, { min: 0 }))
        .filter((value) => value !== undefined && value > 0);
    return Array.from(new Set(cleaned)).sort((a, b) => a - b);
}

function normalizeResolutionPair(raw) {
    if (!Array.isArray(raw)) return null;
    const w = coerceFiniteNumber(raw[0], { integer: true, min: 1 });
    const h = coerceFiniteNumber(raw[1], { integer: true, min: 1 });
    return w !== undefined && h !== undefined ? [w, h] : null;
}

function normalizeResolutionPairList(raw) {
    if (!Array.isArray(raw)) return [];
    // Collapse orientation-swapped duplicates (same total pixels) — recommendedRes
    // only drives the total-pixel tier marker, so listing both orientations is redundant.
    const seen = new Set();
    const deduped = [];
    for (const pair of raw.map(normalizeResolutionPair).filter(Boolean)) {
        const key = `${Math.min(pair[0], pair[1])}x${Math.max(pair[0], pair[1])}`;
        if (seen.has(key)) continue;
        seen.add(key);
        deduped.push(pair);
    }
    return deduped;
}

function normalizeDurationBand(raw) {
    if (!raw || typeof raw !== "object") return null;
    const minSec = coerceFiniteNumber(raw.minSec, { min: 0 });
    const maxSec = coerceFiniteNumber(raw.maxSec, { min: 0 });
    const hasMin = minSec !== undefined && minSec > 0;
    const hasMax = maxSec !== undefined && maxSec > 0;
    if (!hasMin && !hasMax) return null;
    const lo = hasMin ? minSec : maxSec;
    const hi = hasMax ? maxSec : minSec;
    return { minSec: Math.min(lo, hi), maxSec: Math.max(lo, hi) };
}

// Audio grid: the audio encoder's sample rate and crop block. ComfyUI's encode cuts a
// waveform to whole blocks from both ends; audio served on this grid loses nothing at
// the front. One atomic value: `"off"`, or exactly `{rate, block}`. A half or
// invalid pair is off. `undefined` (absent) means "not stated": a built-in override
// then inherits the built-in's grid, and any other template has none.
export const AUDIO_GRID_RATES = Object.freeze([8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 88200, 96000]);

export function normalizeAudioGrid(raw) {
    if (raw === undefined) return undefined;
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return "off";
    const rate = raw.rate;
    const block = raw.block;
    if (typeof rate !== "number" || !Number.isInteger(rate) || !AUDIO_GRID_RATES.includes(rate)) return "off";
    if (typeof block !== "number" || !Number.isInteger(block) || block < 2 || block > rate) return "off";
    return { rate, block };
}

// Accepts a templates-v2 template ({hard, soft}) OR a legacy v1 template
// (flat `constraints` map) and normalizes to the v2 shape. Legacy width/height
// step+offset collapse to the isotropic dimensionStep/dimensionOffset; frames
// step/offset become frameStep/frameOffset; the old fps {min,max} range becomes
// a discrete allow-list; batchMaxFrames + hintTier are intentionally dropped.
function normalizeCustomTemplate(template, index = 0) {
    if (!template || typeof template !== "object" || Array.isArray(template)) {
        return null;
    }
    const name = typeof template.name === "string" && template.name.trim()
        ? template.name.trim()
        : `Custom Template ${index + 1}`;
    const id = sanitizeTemplateId(template.id, sanitizeTemplateId(name, `custom-template-${index + 1}`));

    const legacy = template.constraints && typeof template.constraints === "object" && !Array.isArray(template.constraints)
        ? template.constraints
        : null;
    const hardSource = template.hard && typeof template.hard === "object" ? template.hard : {};
    const softSource = template.soft && typeof template.soft === "object" ? template.soft : {};

    const pick = (a, b) => (a !== undefined ? a : b);
    const dimensionStep = pick(
        coerceFiniteNumber(hardSource.dimensionStep, { integer: true, min: 1 }),
        coerceFiniteNumber(pick(legacy?.width?.step, legacy?.height?.step), { integer: true, min: 1 }),
    );
    const dimensionOffset = pick(
        coerceFiniteNumber(hardSource.dimensionOffset, { integer: true }),
        coerceFiniteNumber(pick(legacy?.width?.offset, legacy?.height?.offset), { integer: true }),
    );
    const frameStep = pick(
        coerceFiniteNumber(hardSource.frameStep, { integer: true, min: 1 }),
        coerceFiniteNumber(legacy?.frames?.step, { integer: true, min: 1 }),
    );
    const frameOffset = pick(
        coerceFiniteNumber(hardSource.frameOffset, { integer: true }),
        coerceFiniteNumber(legacy?.frames?.offset, { integer: true }),
    );
    // Legacy v1 templates defaulted evenLatentDimensions to TRUE when unspecified;
    // v2 defaults to FALSE. Preserve each so migration never silently flips behavior.
    const isLegacyOnly = !!legacy && !(template.hard && typeof template.hard === "object");
    const evenExplicit = pick(hardSource.evenLatentDimensions, legacy?.evenLatentDimensions);
    const evenLatentDimensions = evenExplicit === undefined ? isLegacyOnly : evenExplicit === true;

    const hard = {
        dimensionStep: dimensionStep ?? 0,
        dimensionOffset: dimensionOffset ?? 0,
        evenLatentDimensions,
        frameStep: frameStep ?? 0,
        frameOffset: frameOffset ?? 0,
        fps: normalizeTemplateFpsList(pick(hardSource.fps, legacy?.fps)),
    };
    // Kept absent when absent, so a built-in override still inherits the built-in's grid.
    const audioGrid = normalizeAudioGrid(hardSource.audioGrid);
    if (audioGrid !== undefined) hard.audioGrid = audioGrid;

    const soft = {
        minDimension: coerceFiniteNumber(softSource.minDimension, { integer: true, min: 1 }) ?? 64,
        recommendedRes: normalizeResolutionPairList(softSource.recommendedRes),
        maxRes: normalizeResolutionPair(softSource.maxRes),
        recommendedDuration: normalizeDurationBand(softSource.recommendedDuration),
    };

    return { id, name, builtIn: false, hard, soft };
}

function normalizeCustomTemplates(templates) {
    if (!Array.isArray(templates)) return [];
    const usedIds = new Set(BUILTIN_MODEL_TEMPLATE_IDS);
    const normalized = [];
    for (let index = 0; index < templates.length; index += 1) {
        const template = normalizeCustomTemplate(templates[index], index);
        if (!template) continue;
        if (usedIds.has(template.id)) {
            let suffix = 2;
            let nextId = `${template.id}-${suffix}`;
            while (usedIds.has(nextId)) {
                suffix += 1;
                nextId = `${template.id}-${suffix}`;
            }
            template.id = nextId;
        }
        usedIds.add(template.id);
        normalized.push(template);
    }
    return normalized;
}

// Browser-local edits to BUILT-IN templates, keyed by built-in id. Each entry is a
// full normalized {name, hard, soft}; a null/invalid entry (or `free`) is dropped —
// that is how a "reset to defaults" clears an override. Reuses normalizeCustomTemplate
// for the hard/soft validation, forcing the built-in id + falling back to its name.
function normalizeBuiltinOverrides(raw) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
    const result = {};
    for (const [id, entry] of Object.entries(raw)) {
        if (!BUILTIN_MODEL_TEMPLATE_IDS.has(id) || id === "free") continue;
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) continue;
        const base = BUILTIN_MODEL_TEMPLATES.find((template) => template.id === id);
        const normalized = normalizeCustomTemplate({ ...entry, id, name: entry.name || base?.name }, 0);
        if (normalized) {
            result[id] = { name: normalized.name, hard: normalized.hard, soft: normalized.soft };
        }
    }
    return result;
}

// Writing-mode drafts: authoring scratch keyed `project::scene`. Unknown keys
// pass through untouched (same policy as activeSelectionByProjectScene);
// dirty flags must survive cross-tab re-normalization. LRU by `ts`, capped.
// NOTE: defined ABOVE the eager normalizeEditorSettings init (TDZ trap).
const WRITING_DRAFT_MAP_CAP = 40;
const WRITING_DRAFT_TEXT_CAP = 20000;
const WRITING_PENDING_IDENTITY_CAP = 64;

// One draft record. `withStash` is false for the stash itself, so a stash can
// never carry its own stash and nest without bound.
function normalizeWritingDraftRecord(value, { withStash = true } = {}) {
    const record = {
        ts: Number(value.ts) || 0,
        draft: String(value.draft ?? "").slice(0, WRITING_DRAFT_TEXT_CAP),
        // Writing is a reversible projection over PromptDocument nodes.
        // Keeping only the plain-text mirror drops attachment anchors and
        // makes a browser reload destructive, so retain the bounded local
        // projection state exactly as authored.
        document: value.document && typeof value.document === "object"
            && !Array.isArray(value.document) ? structuredClone(value.document) : null,
        attachments: cloneRecordArray(value.attachments),
        blockMeta: cloneRecordArray(value.blockMeta),
        pendingSemanticUnitCreates: cloneRecordArray(
            value.pendingSemanticUnitCreates).slice(0, WRITING_PENDING_IDENTITY_CAP),
        allocations: Array.isArray(value.allocations)
            ? value.allocations.map((a) => ({
                length: Math.max(0, parseInt(a?.length, 10) || 0),
                dirty: !!a?.dirty,
            }))
            : [],
    };
    // Which channel this draft's unheadered text parses into, stamped when the
    // draft was built. Absent for every draft written before templates could
    // declare one, and that absence is load-bearing: it is what keeps such a
    // draft parsing into channel 1 instead of silently relocating its text on
    // the first Apply after an update. Expiry: this can go once no draft
    // predating `default_draft_channel` can still be in a browser store — in
    // practice, once drafts move to durable project state and are migrated.
    if (value.defaultDraftChannel) {
        record.defaultDraftChannel = String(value.defaultDraftChannel);
    }
    // Absent unless one exists, so a record without a stash keeps the exact
    // shape it had before stashing was added.
    if (withStash && value.stash && typeof value.stash === "object"
            && !Array.isArray(value.stash)) {
        record.stash = normalizeWritingDraftRecord(value.stash, { withStash: false });
    }
    return record;
}

function writingDraftHasContent(value) {
    if (String(value?.draft || "").trim()) return true;
    const nodes = Array.isArray(value?.document?.nodes) ? value.document.nodes : [];
    if (nodes.some((node) => node?.type === "attachment"
            || (node?.type === "text" && String(node?.text || "").trim()))) return true;
    if (Array.isArray(value?.attachments) && value.attachments.length) return true;
    if ((Array.isArray(value?.blockMeta) ? value.blockMeta : []).some(
        (meta) => Array.isArray(meta?.attachments) && meta.attachments.length)) return true;
    return !!(Array.isArray(value?.pendingSemanticUnitCreates)
        && value.pendingSemanticUnitCreates.length);
}

function normalizeWritingDrafts(raw) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
    const entries = [];
    for (const [key, value] of Object.entries(raw)) {
        if (!value || typeof value !== "object") continue;
        entries.push([key, normalizeWritingDraftRecord(value)]);
    }
    // Applying a draft CLEARS it to an empty record carrying a fresh `ts`, and
    // the load path already treats an empty record and an absent one
    // identically. Retaining them let worthless records win LRU slots from
    // drafts still holding unapplied authoring, so drop them here and let the
    // cap count real content only. Expiry: this filter is load-bearing for as
    // long as the draft store is browser-local; it can go if drafts ever move
    // to durable project state, where nothing is evicted.
    const withContent = entries.filter(([, value]) =>
        writingDraftHasContent(value) || writingDraftHasContent(value.stash));
    withContent.sort((a, b) => a[1].ts - b[1].ts);
    return Object.fromEntries(withContent.slice(-WRITING_DRAFT_MAP_CAP));
}

function normalizePromptsSettings(stored, defaults) {
    const raw = stored && typeof stored === "object" ? stored : {};
    const clampHeight = (value) => {
        const n = parseInt(value, 10);
        if (!Number.isFinite(n) || n <= 0) return 0;
        return Math.max(40, Math.min(800, n));
    };
    return {
        queueSectionBatch: raw.queueSectionBatch == null ? defaults.queueSectionBatch : !!raw.queueSectionBatch,
        hoverPreviewEnabled: raw.hoverPreviewEnabled == null ? defaults.hoverPreviewEnabled : !!raw.hoverPreviewEnabled,
        panelMode: raw.panelMode === "writing" ? "writing" : "structured",
        writingView: raw.writingView === "compiled" ? "compiled" : "source",
        panelChannelBoxHeight: clampHeight(raw.panelChannelBoxHeight),
        panelGlobalBoxHeight: clampHeight(raw.panelGlobalBoxHeight),
        panelDraftBoxHeight: clampHeight(raw.panelDraftBoxHeight),
        contextMenuHintDismissed: raw.contextMenuHintDismissed == null
            ? defaults.contextMenuHintDismissed : !!raw.contextMenuHintDismissed,
        writingDraftByProjectScene: normalizeWritingDrafts(raw.writingDraftByProjectScene),
    };
}

// Channel-template catalog: unlike promptTemplates below, each entry's own
// declared channel list IS its definition. Enumerating those keys here is
// required and must never be copied into promptTemplates, whose channel bags
// are authored text and therefore pass through key-for-key (durable rule 233).
// Defined above the eager normalizeEditorSettings() call to avoid the TDZ trap.
function normalizePromptChannelTemplates(raw) {
    const source = Array.isArray(raw?.customTemplates) ? raw.customTemplates : [];
    const usedIds = new Set(Object.keys(PROMPT_CHANNEL_TEMPLATE_PRESETS));
    const customTemplates = [];
    for (const entry of source) {
        const normalized = strictNormalizeChannelTemplate(entry);
        if (!normalized) continue;
        const slug = String(normalized.name || "custom").toLowerCase()
            .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "") || "custom";
        let base = String(normalized.id || "").startsWith("custom:")
            ? String(normalized.id)
            : `custom:${slug}`;
        if (base === "custom:") base = `custom:${slug}`;
        let candidate = base;
        let suffix = 2;
        while (usedIds.has(candidate)) {
            candidate = `${base}-${suffix}`;
            suffix += 1;
        }
        usedIds.add(candidate);
        customTemplates.push({ ...normalized, id: candidate, builtin: false });
    }
    return { customTemplates };
}

// Prompt templates: browser-local reusable prompt setups (global text +
// channel-bearing sections). Applying a template materializes concrete text
// into scene state, so project truth never depends on this library.
// NOTE: defined ABOVE the eager normalizeEditorSettings init (TDZ trap —
// durable_rules.md > Technical Traps).

// Channel bags are copied key-for-key and NEVER enumerated against a fixed set.
// This normalizer runs on every settings load, so naming channels here silently
// deletes stored text: a template saved under a six-field MiniMax project used
// to survive `_savePromptTemplate` intact and then lose every field but
// visual/speech/sounds on the next read — leaving the section boundaries and a
// blank prompt. Prompt templates are cross-project by design, so this side has
// no way to know which channel set is the "right" one, and must keep them all.
function normalizeChannelBag(raw, legacyText = "", firstKeyFallback = "visual") {
    const bag = {};
    if (raw && typeof raw === "object") {
        for (const [key, value] of Object.entries(raw)) {
            if (typeof value === "string" || typeof value === "number") {
                bag[key] = String(value);
            }
        }
    }
    const legacy = String(legacyText ?? "");
    if (legacy && !Object.keys(bag).length) bag[firstKeyFallback] = legacy;
    return bag;
}

function nullIfBlank(bag) {
    return Object.values(bag).some((text) => String(text).trim()) ? bag : null;
}

function normalizeIdList(value) {
    if (!Array.isArray(value)) return [];
    const seen = new Set();
    const ids = [];
    for (const entry of value) {
        const id = String(entry || "").trim();
        if (!id || seen.has(id)) continue;
        seen.add(id);
        ids.push(id);
    }
    return ids;
}

function normalizePromptDocumentBag(raw, channels = {}) {
    const source = raw && typeof raw === "object" ? raw : {};
    const keys = new Set([...Object.keys(source), ...Object.keys(channels || {})]);
    return Object.fromEntries([...keys].map((key) => [
        key, normalizePromptDocument(source[key], channels?.[key] || ""),
    ]));
}

function cloneRecordArray(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((value) => value && typeof value === "object")
        .map((value) => structuredClone(value));
}

function normalizePromptTemplates(templates) {
    if (!Array.isArray(templates)) return [];
    const normalized = [];
    for (let index = 0; index < templates.length; index += 1) {
        const raw = templates[index];
        if (!raw || typeof raw !== "object") continue;
        const name = String(raw.name || "").trim();
        if (!name) continue;
        const sections = Array.isArray(raw.sections)
            ? raw.sections
                .filter((s) => s && typeof s === "object")
                .map((s) => {
                    const channels = normalizeChannelBag(s.channels, s.prompt);
                    return {
                        prompt_id: String(s.prompt_id || ""),
                        start_frame: Math.max(0, parseInt(s.start_frame, 10) || 0),
                        end_frame: Math.max(0, parseInt(s.end_frame, 10) || 0),
                        channels,
                        channel_docs: normalizePromptDocumentBag(s.channel_docs, channels),
                        attachments: normalizePromptAttachments(s.attachments),
                        muted: s.muted === true,
                        global_channel_exceptions: normalizeIdList(
                            s.global_channel_exceptions),
                    };
                })
            : [];
        const rawSourceTemplate = raw.source_channel_template;
        const sourceTemplate = (rawSourceTemplate && typeof rawSourceTemplate === "object")
            ? strictNormalizeChannelTemplate(rawSourceTemplate)
            : null;
        const legacySourceId = typeof rawSourceTemplate === "string"
            ? rawSourceTemplate
            : "";
        const globalChannels = nullIfBlank(normalizeChannelBag(raw.global_channels, raw.global));
        normalized.push({
            id: String(raw.id || `prompt-template-${index}-${name.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`),
            name,
            global: String(raw.global ?? ""),
            // Null rather than `{}` when nothing was authored: applying a
            // channel bag MERGES server-side, so an empty bag would silently
            // keep the target scene's global instead of replacing it. The null
            // keeps those entries on the flat-text path, which does replace.
            global_channels: globalChannels,
            global_channel_docs: normalizePromptDocumentBag(
                raw.global_channel_docs, globalChannels || {}),
            global_attachments: normalizePromptAttachments(raw.global_attachments),
            prompt_context_profile_id: String(raw.prompt_context_profile_id || ""),
            prompt_context_profile_config: raw.prompt_context_profile_config
                && typeof raw.prompt_context_profile_config === "object"
                ? structuredClone(raw.prompt_context_profile_config) : {},
            prompt_context_profiles: cloneRecordArray(raw.prompt_context_profiles),
            prompt_semantic_units: cloneRecordArray(raw.prompt_semantic_units),
            // Records which channel set the text was AUTHORED under, so applying
            // it to a project on another template can collapse and re-split
            // rather than dropping the fields the target does not name.
            source_channel_template: sourceTemplate || legacySourceId,
            source_channel_template_id: String(
                raw.source_channel_template_id
                || sourceTemplate?.id
                || legacySourceId
                || ""),
            // New templates capture their authoring FPS so section endpoints
            // can preserve seconds when applied to a scene at another rate.
            // Legacy templates have no rate metadata and retain frame-exact
            // behavior via the 0 sentinel.
            source_fps: Number.isFinite(Number(raw.source_fps)) && Number(raw.source_fps) > 0
                ? Number(raw.source_fps)
                : 0,
            sections,
        });
    }
    return normalized;
}

function pickDefined(...values) {
    for (const value of values) {
        if (value !== undefined && value !== null) return value;
    }
    return undefined;
}

function isHexColor(value) {
    return typeof value === "string" && /^#[0-9a-fA-F]{6}$/.test(value);
}

function readStoredSettings() {
    return readStoredJson(SETTINGS_STORAGE_KEY, null);
}

// Legacy keys predate the Sonder pivot - not renamed by design.
function legacyLayoutSettings() {
    const oldGlobalScale = parseStoredNumber("ltx-editor-ui-scale");
    const readScale = (key) => pickDefined(
        parseStoredNumber(`ltx-editor-scale-${key}`),
        oldGlobalScale,
    );
    return {
        scaleToolbar: readScale("toolbar"),
        scaleTrackHeaders: readScale("trackheaders"),
        scaleTimeline: readScale("timeline"),
        scaleGallery: readScale("gallery"),
        labelWidth: parseStoredNumber("ltx-editor-label-width"),
        labelWidthFullscreen: parseStoredNumber("ltx-editor-label-width-fs"),
        fullscreenSidebarWidth: parseStoredNumber("ltx-editor-fs-sidebar-width"),
        fullscreenTimelineHeight: parseStoredNumber("ltx-editor-fs-timeline-height"),
    };
}

function normalizeLaneTintOverrides(nextValue) {
    const defaults = DEFAULT_EDITOR_SETTINGS.appearance.laneTintOverrides;
    const source = nextValue && typeof nextValue === "object" ? nextValue : {};
    const normalized = {};
    for (const key of Object.keys(defaults)) {
        const candidate = source[key];
        normalized[key] = isHexColor(candidate) ? candidate : "";
    }
    return normalized;
}

function normalizeSnapTargets(nextValue) {
    const defaults = DEFAULT_EDITOR_SETTINGS.timelineBehavior.snapTargets;
    const source = nextValue && typeof nextValue === "object" ? nextValue : {};
    const normalized = {};
    for (const key of VALID_SNAP_TARGETS) {
        normalized[key] = source[key] == null ? defaults[key] : !!source[key];
    }
    return normalized;
}

function normalizeTrackCollapseByScene(nextValue) {
    if (!nextValue || typeof nextValue !== "object" || Array.isArray(nextValue)) {
        return {};
    }
    const normalized = {};
    for (const [sceneKey, collapsedKeys] of Object.entries(nextValue)) {
        if (!sceneKey || !Array.isArray(collapsedKeys)) continue;
        normalized[sceneKey] = Array.from(new Set(
            collapsedKeys.filter((value) => typeof value === "string" && value)
        ));
    }
    return normalized;
}

function normalizeActiveSelectionByProjectScene(nextValue) {
    if (!nextValue || typeof nextValue !== "object" || Array.isArray(nextValue)) {
        return {};
    }
    const normalized = {};
    for (const [projectKey, sceneMap] of Object.entries(nextValue)) {
        if (!projectKey || !sceneMap || typeof sceneMap !== "object" || Array.isArray(sceneMap)) continue;
        const normalizedScenes = {};
        for (const [sceneId, selection] of Object.entries(sceneMap)) {
            if (!sceneId || !selection || typeof selection !== "object" || Array.isArray(selection)) continue;
            const start = clampNumber(selection.start, 0, 999999, 0, true);
            const end = clampNumber(selection.end, 0, 999999, 0, true);
            normalizedScenes[sceneId] = {
                start: Math.min(start, end),
                end: Math.max(start, end),
            };
        }
        if (Object.keys(normalizedScenes).length) {
            normalized[projectKey] = normalizedScenes;
        }
    }
    return normalized;
}

function normalizeQueueBatchCollapsedByProject(nextValue) {
    if (!nextValue || typeof nextValue !== "object" || Array.isArray(nextValue)) {
        return {};
    }
    const normalized = {};
    for (const [projectKey, batchIds] of Object.entries(nextValue)) {
        if (!projectKey || !Array.isArray(batchIds)) continue;
        normalized[projectKey] = Array.from(new Set(
            batchIds.filter((value) => typeof value === "string" && value)
        ));
    }
    return normalized;
}

function sanitizeExportFilenamePrefix(value) {
    return String(value || "")
        .replace(/[\\/:*?"<>|]+/g, " ")
        .replace(/\s+/g, " ")
        .trim()
        .slice(0, 64);
}

function normalizeLastCustomEncode(nextValue) {
    if (!nextValue || typeof nextValue !== "object" || Array.isArray(nextValue)) {
        return null;
    }
    return {
        custom_output_kind: CUSTOM_OUTPUT_KIND_VIDEO,
        custom_container: VALID_CUSTOM_CONTAINERS.has(nextValue.custom_container) ? nextValue.custom_container : "mp4",
        custom_video_codec: VALID_CUSTOM_VIDEO_CODECS.has(nextValue.custom_video_codec) ? nextValue.custom_video_codec : "libx264",
        custom_pix_fmt: VALID_CUSTOM_PIX_FMTS.has(nextValue.custom_pix_fmt) ? nextValue.custom_pix_fmt : "yuv420p",
        custom_crf: clampNumber(nextValue.custom_crf, 0, 51, 18, true),
        custom_encoder_preset: VALID_CUSTOM_ENCODER_PRESETS.has(nextValue.custom_encoder_preset) ? nextValue.custom_encoder_preset : "slow",
        custom_audio_codec: VALID_CUSTOM_AUDIO_CODECS.has(nextValue.custom_audio_codec) ? nextValue.custom_audio_codec : "aac",
        custom_audio_bitrate_kbps: clampNumber(nextValue.custom_audio_bitrate_kbps, 1, 10000, 192, true),
        custom_png_compression: clampNumber(nextValue.custom_png_compression, 0, 9, 0, true),
    };
}

function normalizeRenderExportSettings(nextValue) {
    const defaults = DEFAULT_EDITOR_SETTINGS.render.export;
    const source = nextValue && typeof nextValue === "object" && !Array.isArray(nextValue)
        ? nextValue
        : {};
    return {
        lastPreset: VALID_SAVE_PRESETS.has(source.lastPreset) ? source.lastPreset : defaults.lastPreset,
        lastCustomEncode: normalizeLastCustomEncode(source.lastCustomEncode),
        filenamePrefix: sanitizeExportFilenamePrefix(source.filenamePrefix),
        includeVideo: source.includeVideo == null ? defaults.includeVideo : !!source.includeVideo,
        includeAudio: source.includeAudio == null ? defaults.includeAudio : !!source.includeAudio,
        placeAsTake: source.placeAsTake == null ? defaults.placeAsTake : !!source.placeAsTake,
    };
}

// Exported for the settings round-trip tests: this is the single chokepoint
// every stored value passes through on load, so it is where a normalizer that
// drops data can be caught (see tests/test_prompt_template_settings_js.py).
export function normalizeEditorSettings(source = null) {
    const stored = source && typeof source === "object" ? source : {};
    const legacyLayout = legacyLayoutSettings();
    const defaults = DEFAULT_EDITOR_SETTINGS;
    const customTemplates = normalizeCustomTemplates(stored?.modelTemplates?.customTemplates);
    const promptChannelTemplates = normalizePromptChannelTemplates(
        stored?.promptChannelTemplates);
    const validTemplateIds = new Set([
        ...BUILTIN_MODEL_TEMPLATE_IDS,
        ...customTemplates.map((template) => template.id),
    ]);
    const storedStreamingMode = stored?.playback?.streamingMode;
    const streamingMode = VALID_STREAMING_MODES.has(storedStreamingMode)
        ? (storedStreamingMode === "direct" && !isDirectStreamingModeEnabled()
            ? defaults.playback.streamingMode
            : storedStreamingMode)
        : defaults.playback.streamingMode;
    return {
        version: SETTINGS_VERSION,
        meta: {
            legacyGalleryPrefsMigrated: !!stored?.meta?.legacyGalleryPrefsMigrated,
        },
        layout: {
            scaleToolbar: clampNumber(
                pickDefined(stored?.layout?.scaleToolbar, legacyLayout.scaleToolbar),
                0.7,
                2.0,
                defaults.layout.scaleToolbar,
            ),
            scaleTrackHeaders: clampNumber(
                pickDefined(stored?.layout?.scaleTrackHeaders, legacyLayout.scaleTrackHeaders),
                0.7,
                2.0,
                defaults.layout.scaleTrackHeaders,
            ),
            scaleTimeline: clampNumber(
                pickDefined(stored?.layout?.scaleTimeline, legacyLayout.scaleTimeline),
                0.7,
                2.0,
                defaults.layout.scaleTimeline,
            ),
            scaleGallery: clampNumber(
                pickDefined(stored?.layout?.scaleGallery, legacyLayout.scaleGallery),
                0.7,
                2.0,
                defaults.layout.scaleGallery,
            ),
            // New with Phase 4: no legacy per-surface key to inherit.
            scaleControls: clampNumber(stored?.layout?.scaleControls, 0.7, 2.0, defaults.layout.scaleControls),
            queuePanelExpanded: stored?.layout?.queuePanelExpanded == null
                ? defaults.layout.queuePanelExpanded
                : !!stored.layout.queuePanelExpanded,
            queueBatchCollapsedByProject: normalizeQueueBatchCollapsedByProject(stored?.layout?.queueBatchCollapsedByProject),
            trackCollapseByScene: normalizeTrackCollapseByScene(stored?.layout?.trackCollapseByScene),
            activeSelectionByProjectScene: normalizeActiveSelectionByProjectScene(stored?.layout?.activeSelectionByProjectScene),
            timelinePixelsPerFrame: clampNumber(
                stored?.layout?.timelinePixelsPerFrame,
                0.2,
                40,
                defaults.layout.timelinePixelsPerFrame,
            ),
            labelWidth: clampNumber(
                pickDefined(stored?.layout?.labelWidth, legacyLayout.labelWidth),
                0,
                2000,
                defaults.layout.labelWidth,
                true,
            ),
            labelWidthFullscreen: clampNumber(
                pickDefined(stored?.layout?.labelWidthFullscreen, legacyLayout.labelWidthFullscreen),
                0,
                2000,
                defaults.layout.labelWidthFullscreen,
                true,
            ),
            fullscreenSidebarWidth: clampNumber(
                pickDefined(stored?.layout?.fullscreenSidebarWidth, legacyLayout.fullscreenSidebarWidth),
                0,
                4000,
                defaults.layout.fullscreenSidebarWidth,
                true,
            ),
            fullscreenSidebarContent: VALID_FULLSCREEN_SIDEBAR_CONTENT.has(stored?.layout?.fullscreenSidebarContent)
                ? stored.layout.fullscreenSidebarContent
                : defaults.layout.fullscreenSidebarContent,
            fullscreenTimelineHeight: clampNumber(
                pickDefined(stored?.layout?.fullscreenTimelineHeight, legacyLayout.fullscreenTimelineHeight),
                0,
                4000,
                defaults.layout.fullscreenTimelineHeight,
                true,
            ),
        },
        timelineBehavior: {
            linkedVideoAudioDrop: stored?.timelineBehavior?.linkedVideoAudioDrop == null
                ? defaults.timelineBehavior.linkedVideoAudioDrop
                : !!stored.timelineBehavior.linkedVideoAudioDrop,
            restoreTakePlacement: stored?.timelineBehavior?.restoreTakePlacement == null
                ? defaults.timelineBehavior.restoreTakePlacement
                : !!stored.timelineBehavior.restoreTakePlacement,
            snappingEnabled: stored?.timelineBehavior?.snappingEnabled == null
                ? defaults.timelineBehavior.snappingEnabled
                : !!stored.timelineBehavior.snappingEnabled,
            snapThreshold: clampNumber(
                stored?.timelineBehavior?.snapThreshold,
                1,
                60,
                defaults.timelineBehavior.snapThreshold,
                true,
            ),
            snapPlayhead: stored?.timelineBehavior?.snapPlayhead == null
                ? defaults.timelineBehavior.snapPlayhead
                : !!stored.timelineBehavior.snapPlayhead,
            snapRazor: stored?.timelineBehavior?.snapRazor == null
                ? defaults.timelineBehavior.snapRazor
                : !!stored.timelineBehavior.snapRazor,
            snapTargets: normalizeSnapTargets(stored?.timelineBehavior?.snapTargets),
            timecodeMode: VALID_TIMECODE_MODES.has(stored?.timelineBehavior?.timecodeMode)
                ? stored.timelineBehavior.timecodeMode
                : defaults.timelineBehavior.timecodeMode,
        },
        playback: {
            loopSelection: stored?.playback?.loopSelection == null
                ? defaults.playback.loopSelection
                : !!stored.playback.loopSelection,
            autoScrollPlayhead: stored?.playback?.autoScrollPlayhead == null
                ? defaults.playback.autoScrollPlayhead
                : !!stored.playback.autoScrollPlayhead,
            returnToPlaybackStart: stored?.playback?.returnToPlaybackStart == null
                ? defaults.playback.returnToPlaybackStart
                : !!stored.playback.returnToPlaybackStart,
            resolution: VALID_PLAYBACK_RESOLUTIONS.has(stored?.playback?.resolution)
                ? stored.playback.resolution
                : defaults.playback.resolution,
            prebufferEnabled: stored?.playback?.prebufferEnabled == null
                ? defaults.playback.prebufferEnabled
                : !!stored.playback.prebufferEnabled,
            prebufferLookaheadMs: clampNumber(
                stored?.playback?.prebufferLookaheadMs,
                100,
                5000,
                defaults.playback.prebufferLookaheadMs,
                true,
            ),
            prebufferBoundaryDepth: clampNumber(
                stored?.playback?.prebufferBoundaryDepth,
                1,
                12,
                defaults.playback.prebufferBoundaryDepth,
                true,
            ),
            prebufferMaxEntries: clampNumber(
                stored?.playback?.prebufferMaxEntries,
                1,
                64,
                defaults.playback.prebufferMaxEntries,
                true,
            ),
            decodeConcurrency: clampNumber(
                stored?.playback?.decodeConcurrency,
                1,
                8,
                defaults.playback.decodeConcurrency,
                true,
            ),
            // null survives as null (unlimited). Any other value is floored at
            // the smallest offered preset (250,000,000 bytes, labelled 256 MB).
            sourceCacheMaxBytes: stored?.playback?.sourceCacheMaxBytes === null
                ? null
                : (Number.isFinite(Number(stored?.playback?.sourceCacheMaxBytes))
                    && Number(stored?.playback?.sourceCacheMaxBytes) > 0
                    ? Math.max(250_000_000, Math.round(Number(stored.playback.sourceCacheMaxBytes)))
                    : defaults.playback.sourceCacheMaxBytes),
            streamingMode,
            adaptiveRebuffer: stored?.playback?.adaptiveRebuffer == null
                ? defaults.playback.adaptiveRebuffer
                : !!stored.playback.adaptiveRebuffer,
            rebufferEnterMs: clampNumber(
                stored?.playback?.rebufferEnterMs,
                0,
                5000,
                defaults.playback.rebufferEnterMs,
                true,
            ),
            rebufferMaxMs: clampNumber(
                stored?.playback?.rebufferMaxMs,
                500,
                30000,
                defaults.playback.rebufferMaxMs,
                true,
            ),
        },
        notifications: {
            toastDurationMs: clampNumber(
                stored?.notifications?.toastDurationMs,
                1000,
                30000,
                defaults.notifications.toastDurationMs,
                true,
            ),
            errorToastDurationMs: clampNumber(
                stored?.notifications?.errorToastDurationMs,
                0,
                120000,
                defaults.notifications.errorToastDurationMs,
                true,
            ),
            runCard: {
                show: RUN_STATUS_MODES.includes(stored?.notifications?.runCard?.show)
                    ? stored.notifications.runCard.show
                    : defaults.notifications.runCard.show,
                compact: stored?.notifications?.runCard?.compact === true,
                position: {
                    canvas: normalizePlace(stored?.notifications?.runCard?.position?.canvas),
                    editor: normalizePlace(stored?.notifications?.runCard?.position?.editor),
                },
            },
            systemNotifications: stored?.notifications?.systemNotifications === true,
        },
        appearance: {
            waveformAccent: isHexColor(stored?.appearance?.waveformAccent)
                ? stored.appearance.waveformAccent
                : defaults.appearance.waveformAccent,
            timelineBrightness: clampNumber(
                stored?.appearance?.timelineBrightness,
                70,
                130,
                defaults.appearance.timelineBrightness,
                true,
            ),
            clipLabelMode: VALID_CLIP_LABEL_MODES.has(stored?.appearance?.clipLabelMode)
                ? stored.appearance.clipLabelMode
                : defaults.appearance.clipLabelMode,
            clipLabelVerticalAlign: VALID_CLIP_LABEL_VERTICAL_ALIGNS.has(stored?.appearance?.clipLabelVerticalAlign)
                ? stored.appearance.clipLabelVerticalAlign
                : defaults.appearance.clipLabelVerticalAlign,
            clipLabelHorizontalAlign: VALID_CLIP_LABEL_HORIZONTAL_ALIGNS.has(stored?.appearance?.clipLabelHorizontalAlign)
                ? stored.appearance.clipLabelHorizontalAlign
                : defaults.appearance.clipLabelHorizontalAlign,
            timelineFavoriteStars: stored?.appearance?.timelineFavoriteStars == null
                ? defaults.appearance.timelineFavoriteStars
                : !!stored.appearance.timelineFavoriteStars,
            sceneOutline: stored?.appearance?.sceneOutline == null
                ? defaults.appearance.sceneOutline
                : !!stored.appearance.sceneOutline,
            laneTintOverrides: normalizeLaneTintOverrides(stored?.appearance?.laneTintOverrides),
            editorMargins: {
                top: clampNumber(stored?.appearance?.editorMargins?.top, 0, 64, defaults.appearance.editorMargins.top, true),
                bottom: clampNumber(stored?.appearance?.editorMargins?.bottom, 0, 64, defaults.appearance.editorMargins.bottom, true),
                sides: clampNumber(stored?.appearance?.editorMargins?.sides, 0, 64, defaults.appearance.editorMargins.sides, true),
            },
        },
        batchRender: {
            maxFramesPerChunk: clampNumber(
                stored?.batchRender?.maxFramesPerChunk,
                0,
                10000,
                defaults.batchRender.maxFramesPerChunk,
                true,
            ),
        },
        render: {
            takePlacementMode: VALID_TAKE_PLACEMENT_MODES.has(stored?.render?.takePlacementMode)
                ? stored.render.takePlacementMode
                : defaults.render.takePlacementMode,
            linkedTakePlacement: stored?.render?.linkedTakePlacement == null
                ? defaults.render.linkedTakePlacement
                : !!stored.render.linkedTakePlacement,
            takePlacementMuted: stored?.render?.takePlacementMuted == null
                ? defaults.render.takePlacementMuted
                : !!stored.render.takePlacementMuted,
            keepTakePadding: stored?.render?.keepTakePadding === true,
            defaultSavePreset: VALID_SAVE_PRESETS.has(stored?.render?.defaultSavePreset)
                ? stored.render.defaultSavePreset
                : defaults.render.defaultSavePreset,
            maxRenderCacheSizeBytes: normalizeRenderCacheSizeBytes(
                stored?.render?.maxRenderCacheSizeBytes,
            ),
            trashRetentionDays: clampNumber(
                stored?.render?.trashRetentionDays,
                0,
                36500,
                defaults.render.trashRetentionDays,
                true,
            ),
            trashMaxSizeMB: stored?.render?.trashMaxSizeMB === null
                ? null
                : clampNumber(
                    stored?.render?.trashMaxSizeMB,
                    0,
                    100000000,
                    defaults.render.trashMaxSizeMB,
                ),
            export: normalizeRenderExportSettings(stored?.render?.export),
        },
        guides: {
            guideSnapshotMaxLongEdge: clampNumber(
                stored?.guides?.guideSnapshotMaxLongEdge,
                0,
                8192,
                defaults.guides.guideSnapshotMaxLongEdge,
                true,
            ),
            hoverPreviewEnabled: stored?.guides?.hoverPreviewEnabled == null
                ? defaults.guides.hoverPreviewEnabled
                : !!stored.guides.hoverPreviewEnabled,
            hoverPreviewSize: clampNumber(
                stored?.guides?.hoverPreviewSize,
                96,
                360,
                defaults.guides.hoverPreviewSize,
                true,
            ),
        },
        modelTemplates: {
            customTemplates,
            builtinOverrides: normalizeBuiltinOverrides(stored?.modelTemplates?.builtinOverrides),
        },
        promptChannelTemplates,
        promptTemplates: normalizePromptTemplates(stored?.promptTemplates),
        prompts: normalizePromptsSettings(stored?.prompts, defaults.prompts),
        projectDefaults: {
            fps: clampNumber(stored?.projectDefaults?.fps, 1, 240, defaults.projectDefaults.fps),
            width: clampNumber(stored?.projectDefaults?.width, 64, 8192, defaults.projectDefaults.width, true),
            height: clampNumber(stored?.projectDefaults?.height, 64, 8192, defaults.projectDefaults.height, true),
            newSceneDuration: clampNumber(
                stored?.projectDefaults?.newSceneDuration,
                1,
                MAX_SCENE_DURATION_FRAMES,
                defaults.projectDefaults.newSceneDuration,
                true,
            ),
            defaultGuideStrength: clampNumber(
                stored?.projectDefaults?.defaultGuideStrength,
                0.0,
                1.0,
                defaults.projectDefaults.defaultGuideStrength,
            ),
            defaultMotionDriverStrength: clampNumber(
                stored?.projectDefaults?.defaultMotionDriverStrength,
                0.0,
                1.0,
                defaults.projectDefaults.defaultMotionDriverStrength,
            ),
            defaultTemplateId: validTemplateIds.has(normalizeModelTemplateId(stored?.projectDefaults?.defaultTemplateId))
                ? normalizeModelTemplateId(stored.projectDefaults.defaultTemplateId)
                : defaults.projectDefaults.defaultTemplateId,
            defaultChannelTemplateId: new Set([
                ...Object.keys(PROMPT_CHANNEL_TEMPLATE_PRESETS),
                ...promptChannelTemplates.customTemplates.map((template) => template.id),
            ]).has(String(stored?.projectDefaults?.defaultChannelTemplateId || ""))
                ? String(stored.projectDefaults.defaultChannelTemplateId)
                : defaults.projectDefaults.defaultChannelTemplateId,
            defaultFitMode: VALID_FIT_MODES.has(stored?.projectDefaults?.defaultFitMode)
                ? stored.projectDefaults.defaultFitMode
                : defaults.projectDefaults.defaultFitMode,
            defaultCropPosition: VALID_CROP_POSITIONS.has(stored?.projectDefaults?.defaultCropPosition)
                ? stored.projectDefaults.defaultCropPosition
                : defaults.projectDefaults.defaultCropPosition,
        },
        gallery: {
            sortMode: VALID_SORT_MODES.has(stored?.gallery?.sortMode)
                ? stored.gallery.sortMode
                : defaults.gallery.sortMode,
            activeTab: VALID_GALLERY_TABS.has(stored?.gallery?.activeTab)
                ? stored.gallery.activeTab
                : defaults.gallery.activeTab,
            scopeMode: VALID_GALLERY_SCOPES.has(stored?.gallery?.scopeMode)
                ? stored.gallery.scopeMode
                : defaults.gallery.scopeMode,
            viewMode: VALID_GALLERY_VIEWS.has(stored?.gallery?.viewMode)
                ? stored.gallery.viewMode
                : defaults.gallery.viewMode,
            inspectorCollapsed: stored?.gallery?.inspectorCollapsed == null
                ? defaults.gallery.inspectorCollapsed
                : !!stored.gallery.inspectorCollapsed,
            thumbnailSize: VALID_THUMBNAIL_SIZES.has(stored?.gallery?.thumbnailSize)
                ? stored.gallery.thumbnailSize
                : defaults.gallery.thumbnailSize,
            artifactInspectorExpanded: stored?.gallery?.artifactInspectorExpanded == null
                ? defaults.gallery.artifactInspectorExpanded
                : !!stored.gallery.artifactInspectorExpanded,
            stickyFolderHeaders: stored?.gallery?.stickyFolderHeaders == null
                ? defaults.gallery.stickyFolderHeaders
                : !!stored.gallery.stickyFolderHeaders,
            preloadFollowingAssets: clampNumber(
                stored?.gallery?.preloadFollowingAssets,
                0,
                GALLERY_PRELOAD_FOLLOWING_MAX,
                defaults.gallery.preloadFollowingAssets,
                true,
            ),
            preloadNewAssets: stored?.gallery?.preloadNewAssets == null
                ? defaults.gallery.preloadNewAssets
                : !!stored.gallery.preloadNewAssets,
            maxCachedProvenanceDetails: clampNumber(
                stored?.gallery?.maxCachedProvenanceDetails,
                0,
                GALLERY_PROVENANCE_CACHE_MAX,
                defaults.gallery.maxCachedProvenanceDetails,
                true,
            ),
        },
        inspector: {
            compareLayout: VALID_COMPARE_LAYOUTS.has(stored?.inspector?.compareLayout)
                ? stored.inspector.compareLayout
                : defaults.inspector.compareLayout,
            sideBySideLinkZoom: stored?.inspector?.sideBySideLinkZoom == null
                ? defaults.inspector.sideBySideLinkZoom
                : !!stored.inspector.sideBySideLinkZoom,
            audioCompareWaveformLayout: VALID_AUDIO_COMPARE_WAVEFORM_LAYOUTS.has(stored?.inspector?.audioCompareWaveformLayout)
                ? stored.inspector.audioCompareWaveformLayout
                : defaults.inspector.audioCompareWaveformLayout,
            audioCompareMonitor: VALID_AUDIO_COMPARE_MONITORS.has(stored?.inspector?.audioCompareMonitor)
                ? stored.inspector.audioCompareMonitor
                : defaults.inspector.audioCompareMonitor,
            compareCycleSide: VALID_COMPARE_CYCLE_SIDES.has(stored?.inspector?.compareCycleSide)
                ? stored.inspector.compareCycleSide
                : defaults.inspector.compareCycleSide,
            referenceMediaViewMode: VALID_REFERENCE_MEDIA_VIEW_MODES.has(stored?.inspector?.referenceMediaViewMode)
                ? stored.inspector.referenceMediaViewMode
                : defaults.inspector.referenceMediaViewMode,
            endOfMedia: VALID_END_OF_MEDIA.has(stored?.inspector?.endOfMedia)
                ? stored.inspector.endOfMedia
                : defaults.inspector.endOfMedia,
            textWrap: stored?.inspector?.textWrap == null
                ? defaults.inspector.textWrap
                : !!stored.inspector.textWrap,
        },
        sdk: {
            launcher: {
                thumbnails: ["animated", "still", "off"].includes(stored?.sdk?.launcher?.thumbnails) ? stored.sdk.launcher.thumbnails : defaults.sdk.launcher.thumbnails,
                view: ["grid", "list"].includes(stored?.sdk?.launcher?.view) ? stored.sdk.launcher.view : defaults.sdk.launcher.view,
                tileSize: ["S", "M", "L"].includes(stored?.sdk?.launcher?.tileSize) ? stored.sdk.launcher.tileSize : defaults.sdk.launcher.tileSize,
                showHidden: typeof stored?.sdk?.launcher?.showHidden === "boolean" ? stored.sdk.launcher.showHidden : defaults.sdk.launcher.showHidden,
            },
            showLauncherButton: stored?.sdk?.showLauncherButton == null
                ? defaults.sdk.showLauncherButton
                : !!stored.sdk.showLauncherButton,
        },
        controls: {
            view: VALID_CONTROLS_VIEWS.has(stored?.controls?.view) ? stored.controls.view : defaults.controls.view,
            showAdvanced: typeof stored?.controls?.showAdvanced === "boolean"
                ? stored.controls.showAdvanced
                : defaults.controls.showAdvanced,
            showNotes: typeof stored?.controls?.showNotes === "boolean"
                ? stored.controls.showNotes
                : defaults.controls.showNotes,
        },
        references: {
            openLaneSetupOnFirstStage:
                typeof stored?.references?.openLaneSetupOnFirstStage === "boolean"
                    ? stored.references.openLaneSetupOnFirstStage
                    : defaults.references.openLaneSetupOnFirstStage,
        },
        views: {
            layoutByWorkflow: normalizeLayoutMap(stored?.views?.layoutByWorkflow),
        },
    };
}

// The editor settings the Controls panel may write, and how each value is
// read. The one authority for every editor mode's panel adapter: an unknown
// key or an unreadable value is refused, never coerced into something else.
const BATCH_FRAMES_MAX = 10000;
const readBool = value => {
    if (typeof value !== "boolean") throw new Error("Choose on or off.");
    return value;
};
export const CONTROLS_PANEL_SETTINGS = Object.freeze({
    "render.takePlacementMuted": readBool,
    "render.linkedTakePlacement": readBool,
    "batchRender.maxFramesPerChunk": value => {
        const text = typeof value === "number" ? String(value) : String(value ?? "").trim();
        if (!/^\d+$/.test(text) || Number(text) > BATCH_FRAMES_MAX) {
            throw new Error(`Max frames per batch is a whole number from 0 to ${BATCH_FRAMES_MAX}; 0 uses the built-in size.`);
        }
        return Number(text);
    },
    "controls.showAdvanced": readBool,
    "controls.showNotes": readBool,
    "controls.view": value => {
        if (!VALID_CONTROLS_VIEWS.has(value)) throw new Error("Choose Rows or Cards.");
        return value;
    },
});

/** The settings patch for one Controls panel write; throws when it is refused. */
export function controlsPanelSettingPatch(key, value) {
    const read = Object.hasOwn(CONTROLS_PANEL_SETTINGS, key) ? CONTROLS_PANEL_SETTINGS[key] : null;
    if (!read) throw new Error("This setting can't be changed from Controls.");
    const [section, name] = key.split(".");
    return { [section]: { [name]: read(value) } };
}

function mergeIntoSettings(base, patch) {
    if (!patch || typeof patch !== "object" || Array.isArray(patch)) return clone(base);
    const output = clone(base);
    const stack = [[output, patch]];
    while (stack.length) {
        const [target, source] = stack.pop();
        for (const [key, value] of Object.entries(source)) {
            if (value && typeof value === "object" && !Array.isArray(value)) {
                if (!target[key] || typeof target[key] !== "object" || Array.isArray(target[key])) {
                    target[key] = {};
                }
                stack.push([target[key], value]);
            } else {
                target[key] = value;
            }
        }
    }
    return output;
}

function persistCurrentSettings() {
    safeStorageSet(SETTINGS_STORAGE_KEY, JSON.stringify(currentSettings));
}

function notifyListeners() {
    const snapshot = getEditorSettings();
    for (const listener of listeners) {
        try {
            listener(snapshot);
        } catch (error) {
            console.warn("[Sonder] Settings listener failed:", error);
        }
    }
}

let currentSettings = normalizeEditorSettings(readStoredSettings());

export function getEditorSettings() {
    return clone(currentSettings);
}

export function renderCacheMaxBytes(settings = currentSettings) {
    const value = settings?.render?.maxRenderCacheSizeBytes;
    if (value === null) return -1;
    return typeof value === "number" && Number.isSafeInteger(value) && value > 0
        ? value
        : 0;
}

// Maps browser-local notification settings to the editor_notifications Core
// config shape (ms; 0 = sticky). `toastDurationMs` drives info/success;
// `errorToastDurationMs` drives warning/error (0 = stay until dismissed).
// Callers push this into `configureNotifications()`.
export function notificationCoreConfig(settings = currentSettings) {
    const n = settings?.notifications || DEFAULT_EDITOR_SETTINGS.notifications;
    return {
        info: n.toastDurationMs,
        success: n.toastDurationMs,
        warning: n.errorToastDurationMs,
        error: n.errorToastDurationMs,
    };
}

/**
 * Whether the run card's own settings are all that changed. The editor and the
 * gallery then skip their full refresh: collapsing the card must not redraw the
 * gallery or stop a playing video. Two equal settings answer false: an unchanged
 * notification still refreshes, which some controls rely on.
 */
export function onlyRunCardChanged(previous, next) {
    const card = (settings) => JSON.stringify(settings?.notifications?.runCard);
    const rest = (settings) => JSON.stringify({
        ...(settings || {}),
        notifications: { ...(settings?.notifications || {}), runCard: undefined },
    });
    return card(previous) !== card(next) && rest(previous) === rest(next);
}

export function updateEditorSettings(partial) {
    currentSettings = normalizeEditorSettings(mergeIntoSettings(currentSettings, partial));
    persistCurrentSettings();
    notifyListeners();
    return getEditorSettings();
}

export function subscribeEditorSettings(listener) {
    if (typeof listener !== "function") return () => {};
    listeners.add(listener);
    return () => {
        listeners.delete(listener);
    };
}

export function isBuiltinModelTemplate(id) {
    return BUILTIN_MODEL_TEMPLATE_IDS.has(normalizeModelTemplateId(id));
}

// A built-in's earlier name that an edited override saved with its form (the edit
// form always saves the name): it shows the built-in's current name instead. A
// name the user typed differently is kept. Expiry: when no browser still holds
// an override saved before the relabel (it is browser-local; drop at the next
// settings-schema reset).
const PREVIOUS_BUILTIN_NAMES = { "ltx-2.3": "LTX 2.3" };

export function getAllModelTemplates(settings) {
    const overrides = settings?.modelTemplates?.builtinOverrides || {};
    const builtins = BUILTIN_MODEL_TEMPLATES.map((template) => {
        const override = overrides[template.id];
        if (!override) return template;
        // Built-in identity + builtIn flag are preserved; hard/soft (and name) are the edit.
        const savedName = override.name === PREVIOUS_BUILTIN_NAMES[template.id] ? "" : override.name;
        // An override that does not state an audio grid inherits the built-in's, so an
        // edit saved before the grid existed (or one that never touched it) keeps it.
        const hard = override.hard && override.hard.audioGrid === undefined && template.hard?.audioGrid !== undefined
            ? { ...override.hard, audioGrid: template.hard.audioGrid }
            : override.hard;
        return {
            ...template,
            name: savedName || template.name,
            hard,
            soft: override.soft,
        };
    });
    return [...builtins, ...(settings?.modelTemplates?.customTemplates || [])];
}

export function getAllPromptChannelTemplates(settings) {
    const builtins = Object.values(PROMPT_CHANNEL_TEMPLATE_PRESETS)
        .map((template) => getChannelTemplate(template));
    const customs = settings?.promptChannelTemplates?.customTemplates || [];
    return [...builtins, ...customs.map((template) => getChannelTemplate(template))];
}

export function getPromptChannelTemplateById(id, settings) {
    const customs = settings?.promptChannelTemplates?.customTemplates || [];
    return getChannelTemplate(id, customs);
}

export function getTemplateById(id, settings) {
    const wanted = normalizeModelTemplateId(id);
    return getAllModelTemplates(settings).find((template) => template.id === wanted) || BUILTIN_MODEL_TEMPLATES[0];
}

// ── Templates v2 hard/soft accessors ──────────────────────────────────
// Adapt the hard/soft storage shape to the {step, offset} constraint objects the
// snapping engine already expects. Dimension/frame constraints carry NO min/max,
// so snapToConstraint's clamp branch never fires — soft ceilings never clamp.
export function getDimensionConstraint(template) {
    const step = Number(template?.hard?.dimensionStep);
    if (!Number.isFinite(step) || step <= 0) return null;
    return { step, offset: Number(template?.hard?.dimensionOffset) || 0 };
}

export function getFrameConstraint(template) {
    const step = Number(template?.hard?.frameStep);
    if (!Number.isFinite(step) || step <= 1) return null;
    return { step, offset: Number(template?.hard?.frameOffset) || 0 };
}

// The resolved audio grid `{rate, block}` a template declares, or null (off/none).
// This is what the project stores as `audio_constraint`; the backend has no template
// registry and receives only this value.
export function getAudioConstraint(template) {
    const grid = normalizeAudioGrid(template?.hard?.audioGrid);
    return grid && grid !== "off" ? { rate: grid.rate, block: grid.block } : null;
}

// What a queued job freezes: the grid, or an explicit `{off: true}` so a job made for
// an off template never falls back to the project's stored grid. Null only when the
// template is unknown to this browser (the job then defers to the project's value).
export function resolveAudioConstraintForJob(templateId, settings) {
    if (!templateIdResolves(templateId, settings)) return null;
    return resolveAudioConstraintForTemplate(templateId, settings) || { off: true };
}

// True when `id` names a template this browser knows. An unknown id (a custom
// template from another browser) resolves to "No Model Template", whose values must
// never overwrite what the project stored.
export function templateIdResolves(id, settings) {
    // An unset id is "free", as the server stores it.
    const wanted = normalizeModelTemplateId(id || "free");
    return getAllModelTemplates(settings).some((template) => template.id === wanted);
}

export function getTemplateFpsValues(template) {
    const values = template?.hard?.fps;
    if (!Array.isArray(values)) return [];
    const cleaned = values
        .map((value) => Number(value))
        .filter((value) => Number.isFinite(value) && value > 0);
    return Array.from(new Set(cleaned)).sort((a, b) => a - b);
}

export function templateFpsIsFixed(template) {
    return getTemplateFpsValues(template).length === 1;
}

export function snapFpsToAllowed(fps, values) {
    const numeric = Math.max(0, Number(fps) || 0);
    if (!Array.isArray(values) || !values.length) return numeric;
    let best = values[0];
    let bestDiff = Math.abs(numeric - best);
    for (const value of values) {
        const diff = Math.abs(numeric - value);
        if (diff < bestDiff) {
            best = value;
            bestDiff = diff;
        }
    }
    return best;
}

export function getRecommendedDurationSec(template) {
    const band = template?.soft?.recommendedDuration;
    if (!band || typeof band !== "object") return null;
    const minSec = Number(band.minSec);
    const maxSec = Number(band.maxSec);
    const hasMin = Number.isFinite(minSec) && minSec > 0;
    const hasMax = Number.isFinite(maxSec) && maxSec > 0;
    if (!hasMin && !hasMax) return null;
    const lo = hasMin ? minSec : maxSec;
    const hi = hasMax ? maxSec : minSec;
    return { minSec: Math.min(lo, hi), maxSec: Math.max(lo, hi) };
}

export function getRecommendedResolutions(template) {
    const list = template?.soft?.recommendedRes;
    if (!Array.isArray(list)) return [];
    return list
        .filter((pair) => Array.isArray(pair) && Number(pair[0]) > 0 && Number(pair[1]) > 0)
        .map((pair) => [Math.round(Number(pair[0])), Math.round(Number(pair[1]))]);
}

export function getMaxRes(template) {
    const pair = template?.soft?.maxRes;
    if (!Array.isArray(pair)) return null;
    const w = Math.round(Number(pair[0]));
    const h = Math.round(Number(pair[1]));
    return w > 0 && h > 0 ? [w, h] : null;
}


// Durable projection of the template's frame rule, persisted as project.frame_constraint
// so a browser lacking the template def still snaps frames. Shape stays {step, offset}
// for all downstream consumers and the backend passthrough blob.
export function resolveFrameConstraintForTemplate(templateId, settings) {
    return getFrameConstraint(getTemplateById(templateId, settings));
}

export function resolveAudioConstraintForTemplate(templateId, settings) {
    return getAudioConstraint(getTemplateById(templateId, settings));
}

// A signature of every template's effective audio grid: it changes only when an audio
// grid a project could resolve to changes, so a settings save that touches nothing else
// never re-heals projects.
export function audioGridSignature(settings) {
    return JSON.stringify(getAllModelTemplates(settings).map((template) => [template.id, getAudioConstraint(template)]));
}

// Equality of two stored audio constraints by their effective grid; anything that is
// not a valid `{rate, block}` (null, absent, `{off: true}`, garbage) counts as none.
export function audioConstraintsEqual(a, b) {
    const left = getAudioConstraint({ hard: { audioGrid: a ?? undefined } });
    const right = getAudioConstraint({ hard: { audioGrid: b ?? undefined } });
    if (!left || !right) return !left && !right;
    return left.rate === right.rate && left.block === right.block;
}

export function frameConstraintsEqual(a, b) {
    const normalize = (value) => {
        if (!value || typeof value !== "object") return null;
        const keys = ["step", "offset", "min", "max"];
        const result = {};
        let any = false;
        for (const key of keys) {
            if (value[key] != null) {
                result[key] = value[key];
                any = true;
            }
        }
        return any ? result : null;
    };
    const left = normalize(a);
    const right = normalize(b);
    if (left === null && right === null) return true;
    if (left === null || right === null) return false;
    const leftKeys = Object.keys(left).sort();
    const rightKeys = Object.keys(right).sort();
    if (leftKeys.length !== rightKeys.length) return false;
    for (let i = 0; i < leftKeys.length; i += 1) {
        if (leftKeys[i] !== rightKeys[i]) return false;
        if (left[leftKeys[i]] !== right[leftKeys[i]]) return false;
    }
    return true;
}

export function snapToConstraint(value, constraint) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return 0;
    let snapped = numeric;
    if (constraint?.step) {
        const step = constraint.step;
        const offset = constraint.offset || 0;
        snapped = Math.round((numeric - offset) / step) * step + offset;
    }
    if (constraint?.min != null) snapped = Math.max(constraint.min, snapped);
    if (constraint?.max != null) snapped = Math.min(constraint.max, snapped);
    return snapped;
}

function templateUsesEvenLatentDimensions(template) {
    return !!template && template.id !== "free" && template?.hard?.evenLatentDimensions === true;
}

function snapDimensionToTemplate(value, template) {
    const constraint = getDimensionConstraint(template);
    const snapped = Math.round(snapToConstraint(value, constraint));
    if (!templateUsesEvenLatentDimensions(template)) return snapped;
    const step = Number(constraint?.step);
    if (!Number.isFinite(step) || step <= 0) return snapped;
    const latentSize = snapped / step;
    const roundedLatentSize = Math.round(latentSize);
    if (Math.abs(latentSize - roundedLatentSize) > 1e-6 || roundedLatentSize % 2 === 0) {
        return snapped;
    }
    const max = constraint?.max != null ? Number(constraint.max) : Infinity;
    const min = constraint?.min != null ? Number(constraint.min) : -Infinity;
    const up = snapped + step;
    if (up <= max) return Math.round(up);
    const down = snapped - step;
    if (down >= min) return Math.round(down);
    return snapped;
}

export function computeResolutionFromTier(c, a, b, template) {
    if (a <= 0 || b <= 0) return null;
    const rawW = Number(c) * Math.sqrt(a / b);
    const rawH = Number(c) * Math.sqrt(b / a);
    const width = snapDimensionToTemplate(rawW, template);
    const height = snapDimensionToTemplate(rawH, template);
    return { width, height };
}

export function snapResolution(width, height, template) {
    return {
        width: snapDimensionToTemplate(width, template),
        height: snapDimensionToTemplate(height, template),
    };
}

function resolutionAspectValue(a, b) {
    return `${a},${b}`;
}

function findNearestResolutionTierForDimensions(width, height, tolerance = 0.10) {
    if (!(width > 0 && height > 0)) return null;
    const c = Math.sqrt(width * height);
    let bestTier = null;
    let bestDiff = Infinity;
    for (const tier of RESOLUTION_TIERS) {
        const diff = Math.abs(tier.c - c) / tier.c;
        if (diff < bestDiff) {
            bestTier = tier;
            bestDiff = diff;
        }
    }
    return bestDiff <= tolerance ? bestTier : null;
}

function findMatchingAspectPresetForDimensions(width, height, tolerance = 0.03) {
    if (!(width > 0 && height > 0)) return null;
    const actualRatio = width / height;
    return ASPECT_RATIO_PRESETS.find((preset) => {
        if (!(preset.a > 0 && preset.b > 0)) return false;
        const targetRatio = preset.a / preset.b;
        return Math.abs(actualRatio - targetRatio) / targetRatio <= tolerance;
    }) || null;
}

export function detectResolutionPresetSelections(width, height, template, {
    aspectTolerance = 0.03,
    tierTolerance = 0.10,
    pixelTolerance = 0,
} = {}) {
    const w = Math.max(0, Math.round(Number(width) || 0));
    const h = Math.max(0, Math.round(Number(height) || 0));
    if (!(w > 0 && h > 0)) return null;

    const maxPixelDelta = Math.max(0, Math.round(Number(pixelTolerance) || 0));
    for (const aspect of ASPECT_RATIO_PRESETS) {
        if (!(aspect.a > 0 && aspect.b > 0)) continue;
        for (const tier of RESOLUTION_TIERS) {
            const resolved = computeResolutionFromTier(tier.c, aspect.a, aspect.b, template);
            if (!resolved) continue;
            const pixelDelta = Math.max(
                Math.abs(Math.round(resolved.width) - w),
                Math.abs(Math.round(resolved.height) - h)
            );
            if (pixelDelta <= maxPixelDelta) {
                return {
                    aspectPreset: aspect,
                    tier,
                    aspectValue: resolutionAspectValue(aspect.a, aspect.b),
                    tierValue: String(tier.c),
                    source: "snapped",
                };
            }
        }
    }

    const aspectPreset = findMatchingAspectPresetForDimensions(w, h, aspectTolerance);
    const tier = findNearestResolutionTierForDimensions(w, h, tierTolerance);
    return {
        aspectPreset,
        tier,
        aspectValue: aspectPreset ? resolutionAspectValue(aspectPreset.a, aspectPreset.b) : resolutionAspectValue(0, 0),
        tierValue: tier ? String(tier.c) : "custom",
        source: "tolerance",
    };
}

function normalizeResolutionToolbarState(state) {
    if (!state || typeof state !== "object") return null;
    const aspectValue = String(state.aspectValue || "");
    const tierValue = String(state.tierValue || "");
    if (!aspectValue && !tierValue) return null;
    return {
        aspectValue,
        tierValue,
        customAspectValue: String(state.customAspectValue || ""),
        customAspectLabel: String(state.customAspectLabel || ""),
    };
}

function resolutionToolbarMemoryKey(projectDir, sceneId) {
    const projectKey = String(projectDir || "");
    const sceneKey = String(sceneId || "");
    return projectKey && sceneKey ? JSON.stringify([projectKey, sceneKey]) : "";
}

export function createResolutionToolbarSelectionMemory() {
    const entries = new Map();
    return {
        read(projectDir, sceneId) {
            const key = resolutionToolbarMemoryKey(projectDir, sceneId);
            if (!key || !entries.has(key)) return null;
            return { ...entries.get(key) };
        },
        write(projectDir, sceneId, state) {
            const key = resolutionToolbarMemoryKey(projectDir, sceneId);
            const normalized = normalizeResolutionToolbarState(state);
            if (!key || !normalized) return false;
            entries.set(key, normalized);
            return true;
        },
        clear(projectDir, sceneId) {
            const key = resolutionToolbarMemoryKey(projectDir, sceneId);
            if (key) entries.delete(key);
        },
    };
}

export const resolutionToolbarSelectionMemory = createResolutionToolbarSelectionMemory();

export function resolveBatchChunkSize({ settings, template, preContext = 0, postContext = 0 } = {}) {
    // Per-chunk TOTAL rendered-tensor budget. Batch chunk size is a user choice —
    // it comes from the global batchRender.maxFramesPerChunk setting (else 97); it
    // is NOT a template field. Selection chunk size = total budget minus context.
    // Mirrors the four-snap policy in editor_node.py / editor_widget.js: pre snaps
    // to G (when > 0), post snaps to multiples of step, total snaps UP (ceil) to
    // next G, selection budget snaps to V (multiples of step when pre>0, G when pre==0).
    const requested = pickDefined(
        settings?.batchRender?.maxFramesPerChunk > 0 ? settings.batchRender.maxFramesPerChunk : undefined,
        97,
    );
    const numeric = Math.max(1, Math.round(Number(requested) || 97));
    const pre = Math.max(0, Math.round(Number(preContext) || 0));
    const post = Math.max(0, Math.round(Number(postContext) || 0));
    const frameConstraint = getFrameConstraint(template);
    if (!frameConstraint || !frameConstraint.step || frameConstraint.step <= 1) {
        // Free / no-constraint: just subtract context from the requested budget.
        return Math.max(1, numeric - pre - post);
    }
    const step = frameConstraint.step;
    const offset = frameConstraint.offset || 0;
    // Snap pre to G (when > 0); snap post to multiple of step. Both go UP.
    const snappedPre = pre > 0
        ? offset + Math.ceil(Math.max(0, pre - offset) / step) * step
        : 0;
    const snappedPost = post > 0 ? Math.ceil(post / step) * step : 0;
    // Total budget: explicit ceil to next G value (NOT snapToConstraint, which rounds
    // to nearest and would snap DOWN for some inputs, e.g. numeric=92 -> 89).
    const targetTotal = numeric <= offset
        ? Math.max(1, offset)
        : offset + Math.ceil((numeric - offset) / step) * step;
    const selectionBudget = targetTotal - snappedPre - snappedPost;
    if (selectionBudget <= 0) {
        // Context already swallows the budget; emit smallest valid chunk so at least one job lands.
        return snappedPre > 0 ? step : Math.max(1, offset || step);
    }
    if (snappedPre > 0) {
        // Selection ∈ {multiples of step} so out_point = pre + sel ∈ G.
        return Math.max(step, Math.ceil(selectionBudget / step) * step);
    }
    // pre == 0: selection ∈ G (in_point at 0, out_point = sel must be in G).
    if (selectionBudget <= offset) return offset || step;
    return offset + Math.ceil((selectionBudget - offset) / step) * step;
}

export function resolveBatchChunkSizes({ settings, template, preContext = 0, postContext = 0, selectionStart = 0 } = {}) {
    // Returns { chunkSize, firstChunkSize }. chunkSize is the size for non-first chunks.
    // The FIRST chunk carries the template's constant frame (offset) in its gen when it
    // sits at the scene start and therefore has no real frames before it to grab as
    // pre-context: with preContext > 0 the snapped pre is always >= 1, so "no available
    // pre-context" reduces exactly to selectionStart <= 0. Without this, the first chunk
    // total = chunkSize (a bare multiple of step) is off-grid and the backend would
    // tail-pad it with a repeated frame instead of generating the constant as a real
    // frame. `chunkSize + offset` lands the total on G and self-handles offset == 0
    // templates (no-op). Guarded by step > 1 so free / no-constraint templates are
    // unaffected. Subsequent chunks (which grab pre-context from the prior take) stay
    // at chunkSize.
    const chunkSize = resolveBatchChunkSize({ settings, template, preContext, postContext });
    const frameConstraint = getFrameConstraint(template);
    const step = frameConstraint?.step;
    const offset = frameConstraint?.offset || 0;
    const firstChunkLacksPreContext = preContext > 0 && (parseInt(selectionStart, 10) || 0) <= 0;
    const firstChunkSize = (step && step > 1 && firstChunkLacksPreContext)
        ? chunkSize + offset
        : chunkSize;
    return { chunkSize, firstChunkSize };
}

export function describeConstraintFormula(constraint) {
    if (!constraint || !constraint.step) return "Any";
    const step = constraint.step;
    const offset = constraint.offset || 0;
    if (!offset) return `${step}n`;
    return `${step}n ${offset > 0 ? "+" : "-"} ${Math.abs(offset)}`;
}

export function previewConstraintValues(constraint, count = 5) {
    if (!constraint) return [];
    if (!constraint.step) {
        const values = [];
        if (constraint.min != null) values.push(constraint.min);
        if (constraint.max != null && constraint.max !== constraint.min) values.push(constraint.max);
        return values;
    }
    const values = [];
    const offset = constraint.offset || 0;
    const start = constraint.min != null
        ? Math.ceil((constraint.min - offset) / constraint.step)
        : 0;
    for (let index = 0; index < count; index += 1) {
        const value = (start + index) * constraint.step + offset;
        if (constraint.max != null && value > constraint.max) break;
        if (constraint.min != null && value < constraint.min) continue;
        values.push(value);
    }
    return values;
}

// Legacy keys predate the Sonder pivot - not renamed by design.
export function migrateLegacyGalleryProjectPrefs(projectId = "") {
    if (!projectId || currentSettings.meta.legacyGalleryPrefsMigrated) {
        return getEditorSettings();
    }
    const sortMode = readStoredJson(`ltx-gallery-${projectId}-sort-mode`, null);
    const inspectorCollapsed = readStoredJson(`ltx-gallery-${projectId}-inspector-collapsed`, null);
    if (!VALID_SORT_MODES.has(sortMode) && typeof inspectorCollapsed !== "boolean") {
        return getEditorSettings();
    }
    const nextPatch = {
        meta: {
            legacyGalleryPrefsMigrated: true,
        },
        gallery: {},
    };
    if (VALID_SORT_MODES.has(sortMode)) {
        nextPatch.gallery.sortMode = sortMode;
    }
    if (typeof inspectorCollapsed === "boolean") {
        nextPatch.gallery.inspectorCollapsed = inspectorCollapsed;
    }
    return updateEditorSettings(nextPatch);
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("storage", (event) => {
        if (event.key !== SETTINGS_STORAGE_KEY) return;
        currentSettings = normalizeEditorSettings(readStoredSettings());
        notifyListeners();
    });
}
