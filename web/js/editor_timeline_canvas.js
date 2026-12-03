import { EDITOR_COLORS as COLORS, THEME } from "./editor_theme.js";
import {
    LABEL_WIDTH,
    LABEL_WIDTH_FS,
    RULER_HEIGHT,
    TRACK_COLLAPSED_HEIGHT,
    TRACK_HEIGHT,
    TRACK_TYPE,
} from "./editor_timeline_constants.js";
import { descriptorFor } from "./lane_registry.js";
import { formatReferenceTag } from "./reference_library_model.js";
import {
    REFERENCE_VERDICT,
    REFERENCE_VERDICT_LABEL,
    referenceItemLabel,
    resolveReferenceVerdicts,
} from "./reference_resolution.js";
import { referenceItemEffectiveBounds } from "./scene_reference_geometry.js";

/**
 * Which staged Reference item each verdict applies to for the live generation
 * window, or null when there is no selection.
 *
 * Mirrors the prompt lane: the highlight answers "what will this render use",
 * which is not a question until a window exists, so no selection means no marks.
 */
function referenceVerdictsForWindow(host) {
    const scene = host.activeScene;
    if (!scene?.reference_items?.length) return null;
    const range = host._selectionContextRange?.();
    if (!range) return null;
    return resolveReferenceVerdicts({
        referenceItems: scene.reference_items,
        laneCount: Math.max(1, parseInt(scene.reference_lane_count, 10) || 1),
        sceneDuration: Math.max(0, parseInt(scene.duration_frames, 10) || host.totalFrames || 0),
        windowStart: Math.max(0, Math.round(range.contextStart)),
        windowEnd: Math.round(range.contextEnd),
        laneConfigs: scene.reference_lane_configs || [],
        frameThresholdPct: host._referenceFrameThreshold || 0,
    }).verdicts;
}
export {
    LABEL_WIDTH,
    LABEL_WIDTH_FS,
    RULER_HEIGHT,
    TRACK_COLLAPSED_HEIGHT,
    TRACK_HEIGHT,
    TRACK_TYPE,
} from "./editor_timeline_constants.js";

function timelineLabelPoint(host, rectX, rectY, rectW, rectH, fontSize) {
    const scale = host._scaleTimeline || 1;
    const padY = Math.max(2, Math.round(3 * scale));
    const horizontal = host._clipLabelHorizontalAlign?.() || "start";
    const vertical = host._clipLabelVerticalAlign?.() || "middle";
    const align = horizontal === "end" ? "right" : (horizontal === "middle" ? "center" : "left");
    const x = align === "right"
        ? rectX + rectW
        : (align === "center" ? rectX + rectW / 2 : rectX);

    let y;
    if (vertical === "top") {
        y = rectY + padY + fontSize;
    } else if (vertical === "bottom") {
        y = rectY + rectH - padY;
    } else {
        y = rectY + rectH / 2 + Math.round(fontSize * 0.34);
    }
    const minY = rectY + Math.min(rectH - 1, fontSize);
    const maxY = rectY + Math.max(1, rectH - padY);
    return {
        x,
        y: Math.max(Math.min(minY, maxY), Math.min(maxY, y)),
        align,
    };
}

export function _syncTimelineCanvasDimensions(canvas, width, height) {
    const styleWidth = width + "px";
    const styleHeight = height + "px";
    const widthChanged = canvas.width !== width;
    const heightChanged = canvas.height !== height;
    const styleWidthChanged = canvas.style.width !== styleWidth;
    const styleHeightChanged = canvas.style.height !== styleHeight;
    const backingChanged = widthChanged || heightChanged;
    const styleChanged = styleWidthChanged || styleHeightChanged;
    if (widthChanged) canvas.width = width;
    if (heightChanged) canvas.height = height;
    if (styleWidthChanged) canvas.style.width = styleWidth;
    if (styleHeightChanged) canvas.style.height = styleHeight;
    return { backingChanged, styleChanged };
}

export function _trackY(host, layoutIdx) {
    const ts = host._scaleTimeline;
    let y = Math.round(RULER_HEIGHT * ts);
    for (let i = 0; i < layoutIdx; i++) {
        y += Math.round((host._trackLayout[i]?.collapsed ? TRACK_COLLAPSED_HEIGHT : TRACK_HEIGHT) * ts);
    }
    return y;
}

export function _trackH(host, layoutIdx) {
    const entry = host._trackLayout[layoutIdx];
    return Math.round((entry?.collapsed ? TRACK_COLLAPSED_HEIGHT : TRACK_HEIGHT) * host._scaleTimeline);
}

export function _totalTracksHeight(host) {
    const ts = host._scaleTimeline;
    let h = 0;
    for (const entry of host._trackLayout) {
        h += Math.round((entry.collapsed ? TRACK_COLLAPSED_HEIGHT : TRACK_HEIGHT) * ts);
    }
    return h;
}

export function _timelineRulerHeight(host) {
    return Math.round(RULER_HEIGHT * host._scaleTimeline);
}

export function _visibleTimelineContentHeight(host) {
    return Math.max(0, host._timelineHeight - host._timelineRulerHeight());
}

export function _clampScrollY(host) {
    const maxScroll = Math.max(0, host._totalTracksHeight() - host._visibleTimelineContentHeight());
    host.scrollY = Math.max(0, Math.min(maxScroll, host.scrollY));
}

export function _trackContentYFromRawY(host, rawY) {
    const rulerH = host._timelineRulerHeight();
    if (rawY < rulerH) return null;
    return rawY - rulerH + host.scrollY;
}

export function _layoutIndexFromRawY(host, rawY) {
    const contentY = host._trackContentYFromRawY(rawY);
    if (contentY === null) return -1;
    let offset = 0;
    for (let i = 0; i < host._trackLayout.length; i++) {
        const trackH = host._trackH(i);
        if (contentY >= offset && contentY < offset + trackH) {
            return i;
        }
        offset += trackH;
    }
    return -1;
}

export function _edgeAutoScrollDelta(position, viewportStart, viewportEnd, threshold, maxStep) {
    if (![position, viewportStart, viewportEnd, threshold, maxStep].every(Number.isFinite)) return 0;
    if (viewportEnd <= viewportStart || threshold <= 0 || maxStep <= 0) return 0;

    const startDepth = threshold - (position - viewportStart);
    const endDepth = threshold - (viewportEnd - position);
    let direction = 0;
    let depth = 0;
    if (startDepth > 0 && position >= viewportStart - threshold) {
        direction = -1;
        depth = Math.min(threshold, startDepth);
    } else if (endDepth > 0) {
        direction = 1;
        depth = Math.min(threshold, endDepth);
    }
    if (!direction || depth <= 0) return 0;

    const ratio = depth / threshold;
    return direction * maxStep * ratio * ratio;
}

export function _drawTimelineItemRail(host, ctx, x, y, w, h, color) {
        if (w <= 4 || h <= 4 || !color) return;
        const railW = Math.min(Math.max(2, Math.round(4 * host._scaleTimeline)), Math.max(2, w - 4));
        ctx.fillStyle = color;
        ctx.fillRect(x + 2, y + 2, railW, h - 4);
        ctx.save();
        ctx.globalAlpha *= 0.68;
        ctx.fillRect(x + 2, y + 2, Math.max(0, w - 4), 2);
        ctx.restore();
    }
// Derived pixels only; the host continues to own all scene/geometry state.
export function _invalidateTimelineLayerCache(host) {
    if (host._timelineLayerCache) host._timelineLayerCache.valid = false;
}

export function _releaseTimelineLayerCache(host) {
    const cache = host._timelineLayerCache;
    if (!cache) return;
    for (const layer of [cache.fixed, cache.scroll]) {
        layer.canvas.width = 0;
        layer.canvas.height = 0;
    }
    host._timelineLayerCache = null;
}

function paintLayer(host, ctx, width, canvasH, rulerH, scrollContent, painter) {
    ctx.save();
    try {
        const x = scrollContent ? host._labelW : 0;
        ctx.beginPath();
        ctx.rect(x, rulerH, Math.max(0, width - x), Math.max(0, canvasH - rulerH));
        ctx.clip();
        ctx.translate(0, -host.scrollY);
        painter(ctx, width);
    } finally { ctx.restore(); }
}

function paintScrollContent(host, ctx, width) {
    host._drawSelection(ctx, width);
    host._drawGuideMarkers(ctx, width);
    host._drawClips(ctx, width);
}

function timelineCacheForFrame(host, width, canvasH, rulerH) {
    const gestureFree = !host.isDragging && !host.dragType && !host._selectionDraftAnchor
        && host._snapIndicator == null && !host._dropHoverTarget && !host._trimItem;
    if (!gestureFree || width <= 0 || canvasH <= rulerH) {
        _invalidateTimelineLayerCache(host);
        return { cache: null, hit: false };
    }
    // Sample only after paintTimeline clamps scroll and synchronizes dimensions.
    const key = [width, canvasH, host._labelW, rulerH, host.pixelsPerFrame,
        host.scrollX, host.scrollY, host.activeScene?.duration_frames ?? host.totalFrames, gestureFree];
    let cache = host._timelineLayerCache;
    if (cache?.valid && key.every((v, i) => v === cache.key[i])
        && !cache.fixed.ctx.isContextLost?.() && !cache.scroll.ctx.isContextLost?.()) return { cache, hit: true };
    if (cache) cache.valid = false;
    if (!cache) {
        const createCanvas = () => host.timelineCanvas.ownerDocument?.createElement("canvas")
            ?? (typeof document === "undefined" ? null : document.createElement("canvas"));
        const layers = [];
        try {
            for (let i = 0; i < 2; i++) {
                const canvas = createCanvas();
                if (!canvas) throw new Error("Canvas unavailable");
                const layer = { canvas, ctx: null };
                layers.push(layer);
                layer.ctx = canvas.getContext("2d");
                if (!layer.ctx) throw new Error("Canvas context unavailable");
            }
        } catch {
            for (const { canvas } of layers) { canvas.width = 0; canvas.height = 0; }
            return { cache: null, hit: false };
        }
        cache = host._timelineLayerCache = { fixed: layers[0], scroll: layers[1], valid: false, key: null };
    }
    for (const [layer, scrollContent] of [[cache.fixed, false], [cache.scroll, true]]) {
        if (layer.ctx.isContextLost?.()) return { cache: null, hit: false };
        if (layer.canvas.width !== width) layer.canvas.width = width;
        if (layer.canvas.height !== canvasH - rulerH) layer.canvas.height = canvasH - rulerH;
        layer.ctx.clearRect(0, 0, width, canvasH - rulerH);
        layer.ctx.save();
        try {
            layer.ctx.translate(0, -rulerH);
            paintLayer(host, layer.ctx, width, canvasH, rulerH, scrollContent,
                (ctx, w) => scrollContent ? paintScrollContent(host, ctx, w) : host._drawTracks(ctx, w));
        } finally { layer.ctx.restore(); }
        if (layer.ctx.isContextLost?.()) return { cache: null, hit: false };
    }
    cache.key = key;
    cache.valid = true;
    return { cache, hit: false };
}

export function _renderTimeline(host) {
    _invalidateTimelineLayerCache(host);
    return paintTimeline(host, false);
}

export function _renderTimelinePlaybackFrame(host) {
    return paintTimeline(host, true);
}

function paintTimeline(host, playbackFrame) {
        const canvas = host.timelineCanvas;
        const rect = canvas.parentElement?.getBoundingClientRect();
        const width = rect ? Math.floor(rect.width) : 400;
        const rulerH = host._timelineRulerHeight();
        const canvasH = Math.max(rulerH + 1, host._timelineHeight);
        host._clampScrollX();
        host._clampScrollY();

        // Canvas at 1:1 — per-section scales handle individual elements
        const { backingChanged, styleChanged } = _syncTimelineCanvasDimensions(canvas, width, canvasH);

        const ctx = canvas.getContext("2d");
        if (!ctx || ctx.isContextLost?.()) {
            _invalidateTimelineLayerCache(host);
            return { backingChanged, styleChanged, timelineCacheHit: false };
        }
        const { cache, hit } = playbackFrame
            ? timelineCacheForFrame(host, width, canvasH, rulerH) : { cache: null, hit: false };
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.save();

        // Background
        ctx.fillStyle = host._timelineColor(COLORS.bg);
        ctx.fillRect(0, 0, width, canvasH);

        host._drawRuler(ctx, width);
        drawPlaybackWarmStrip(host, ctx, width, rulerH);

        // Drag-drop new-lane cue: the ruler strip is the explicit
        // lane-creation drop zone (zone-model targeting).
        if (host._dropHoverTarget?.kind === "ruler") {
            ctx.save();
            ctx.fillStyle = "rgba(99, 179, 237, 0.16)";
            ctx.fillRect(0, 0, width, rulerH);
            ctx.strokeStyle = COLORS.accent;
            ctx.lineWidth = 1;
            ctx.strokeRect(0.5, 0.5, Math.max(0, width - 1), Math.max(0, rulerH - 1));
            ctx.fillStyle = COLORS.text;
            ctx.font = host._canvasSansFont(Math.max(9, Math.round(10 * host._scaleTimeline)), 600);
            ctx.textAlign = "center";
            ctx.fillText("Drop here: new lane", width / 2, rulerH / 2 + 4);
            ctx.restore();
        }
        host._drawPlayheadTriangle(ctx, width);

        paintLayer(host, ctx, width, canvasH, rulerH, false, (layerCtx, w) => {
            if (cache) layerCtx.drawImage(cache.fixed.canvas, 0, rulerH + host.scrollY);
            else host._drawTracks(layerCtx, w);
        });
        paintLayer(host, ctx, width, canvasH, rulerH, true, (layerCtx, w) => {
            if (cache) layerCtx.drawImage(cache.scroll.canvas, 0, rulerH + host.scrollY);
            else paintScrollContent(host, layerCtx, w);
            // Remains in the original content clip/translation stack.
            host._drawPlayheadLine(layerCtx, w);
        });

        host._drawDragSelectOverlay?.(ctx, width, canvasH);
        host._drawSnapIndicator(ctx, width, canvasH);
        host._drawVerticalScrollbar(ctx, width, canvasH);
        ctx.restore();
        return { backingChanged, styleChanged, timelineCacheHit: hit };
    }

export function _labelW(host) {
        const userW = host.isFullscreen ? host._labelWidthUserFS : host._labelWidthUser;
        const baseW = userW > 0 ? userW : (host.isFullscreen ? LABEL_WIDTH_FS : LABEL_WIDTH);
        return Math.round(baseW * host._scaleTrackHeaders);
    }

export function _frameToX(host, frame) {
        return host._labelW + (frame - host.scrollX) * host.pixelsPerFrame;
    }

export function _xToFrame(host, x) {
        return Math.round((x - host._labelW) / host.pixelsPerFrame + host.scrollX);
    }

export function _clampScrollX(host) {
        const rect = host.timelineCanvas?.parentElement?.getBoundingClientRect();
        const width = rect ? Math.floor(rect.width) : 400;
        const visibleFrames = Math.max(1, (width - host._labelW) / host.pixelsPerFrame);
        const totalFrames = host.activeScene?.duration_frames ?? host.totalFrames;
        const maxScroll = Math.max(0, totalFrames - visibleFrames);
        host.scrollX = Math.max(0, Math.min(maxScroll, host.scrollX));
    }

export function _drawRuler(host, ctx, width) {
        const ts = host._scaleTimeline;
        const rulerH = Math.round(RULER_HEIGHT * ts);
        ctx.fillStyle = host._timelineColor(COLORS.ruler);
        ctx.fillRect(0, 0, width, rulerH);

        ctx.save();
        ctx.beginPath();
        ctx.rect(host._labelW, 0, Math.max(0, width - host._labelW), rulerH);
        ctx.clip();

        ctx.strokeStyle = COLORS.rulerTick;
        ctx.fillStyle = COLORS.rulerText;
        ctx.font = host._canvasMonoFont(Math.max(11, Math.round(9 * ts)), 500);
        ctx.textAlign = "center";

        // Determine tick spacing based on zoom
        let majorEvery = 10;
        if (host.pixelsPerFrame < 2) majorEvery = 50;
        else if (host.pixelsPerFrame < 5) majorEvery = 25;
        else if (host.pixelsPerFrame > 10) majorEvery = 5;

        // For timecode mode, adjust major ticks to align with seconds
        if (host._timecodeMode === "timecode") {
            const fps = host._effectiveFps;
            if (host.pixelsPerFrame * fps < 80) {
                majorEvery = fps * 5; // every 5 seconds
            } else {
                majorEvery = fps; // every 1 second
            }
        }

        const totalFrames = host.activeScene?.duration_frames ?? host.totalFrames;
        const startFrame = Math.max(0, Math.floor(host.scrollX));
        const endFrame = Math.min(totalFrames, Math.ceil(host.scrollX + (width - host._labelW) / host.pixelsPerFrame));

        for (let f = startFrame; f <= endFrame; f++) {
            const x = host._frameToX(f);
            if (x < 0 || x > width) continue;

            if (f % majorEvery === 0) {
                ctx.beginPath();
                ctx.moveTo(x, rulerH - Math.round(12 * ts));
                ctx.lineTo(x, rulerH);
                ctx.stroke();
                const label = host._frameToTimecode(f);
                const labelHalfW = ctx.measureText(label).width / 2;
                const labelPad = Math.round(4 * ts);
                const minLabelX = host._labelW + labelPad + labelHalfW;
                const maxLabelX = width - labelPad - labelHalfW;
                const labelX = maxLabelX >= minLabelX
                    ? Math.max(minLabelX, Math.min(maxLabelX, x))
                    : width / 2;
                ctx.fillText(label, labelX, rulerH - Math.round(13 * ts));
            } else if (f % (majorEvery / 5) === 0 && host.pixelsPerFrame > 1.5) {
                ctx.beginPath();
                ctx.moveTo(x, rulerH - Math.round(6 * ts));
                ctx.lineTo(x, rulerH);
                ctx.stroke();
            }
        }
        ctx.restore();
    }

function drawPlaybackWarmStrip(host, ctx, width, rulerH) {
        const snapshot = host._playbackWarmState;
        if (!host.isFullscreen || !snapshot?.entries?.length) return;
        const labelW = host._labelW;
        const visibleW = Math.max(0, width - labelW);
        if (visibleW <= 0 || host.pixelsPerFrame <= 0) return;

        const ts = host._scaleTimeline || 1;
        const stripH = Math.max(2, Math.round(3 * ts));
        const stripY = Math.max(0, rulerH - stripH);
        const startFrame = Math.max(0, Math.floor(host.scrollX));
        const endFrame = Math.min(host.totalFrames, Math.ceil(host.scrollX + visibleW / host.pixelsPerFrame));
        if (endFrame <= startFrame) return;

        const colorForState = {
            cold: THEME.statusIdle,
            warming: THEME.statusPending,
            warm: THEME.statusRunning,
            blocked: THEME.statusFailed,
        };
        const alphaForState = {
            cold: 0.18,
            warming: 0.58,
            warm: 0.62,
            blocked: 0.72,
        };
        const priority = { warming: 1, warm: 2, blocked: 3 };

        ctx.save();
        ctx.beginPath();
        ctx.rect(labelW, stripY, visibleW, stripH);
        ctx.clip();

        ctx.globalAlpha *= alphaForState.cold;
        ctx.fillStyle = colorForState.cold;
        ctx.fillRect(labelW, stripY, visibleW, stripH);
        ctx.restore();

        const entries = [...snapshot.entries]
            .filter((entry) => entry && entry.endFrame > startFrame && entry.startFrame < endFrame)
            .sort((a, b) => (priority[a.state] || 0) - (priority[b.state] || 0));

        for (const entry of entries) {
            const color = colorForState[entry.state];
            if (!color) continue;
            const x1 = Math.max(labelW, host._frameToX(Math.max(startFrame, entry.startFrame)));
            const x2 = Math.min(width, host._frameToX(Math.min(endFrame, entry.endFrame)));
            const rectW = Math.max(1, Math.ceil(x2 - x1));
            ctx.save();
            ctx.globalAlpha *= alphaForState[entry.state] ?? 0.5;
            ctx.fillStyle = color;
            ctx.fillRect(Math.floor(x1), stripY, rectW, stripH);
            ctx.restore();
        }
    }

export function _drawTracks(host, ctx, width) {
        const hs = host._scaleTrackHeaders;
        const headerW = host._labelW; // already scaled by _scaleTrackHeaders
        const fs = host.isFullscreen;
        for (let i = 0; i < host._trackLayout.length; i++) {
            const entry = host._trackLayout[i];
            const y = host._trackY(i);
            const h = host._trackH(i);
            const collapsed = entry.collapsed;
            const isLane = host._isLaneTrackType(entry.type);
            const hasHeaderControls = host._isHeaderControllableTrackType(entry.type);

            // Track background: alternating navy base, plus optional per-type tint overlay from settings
            ctx.fillStyle = i % 2 === 0 ? host._timelineColor(COLORS.track) : host._timelineColor(COLORS.bg);
            ctx.fillRect(0, y, width, h);
            if (isLane) {
                const tint = host._resolveLaneTint(entry.type);
                if (tint) {
                    ctx.save();
                    ctx.globalAlpha = 0.18;
                    ctx.fillStyle = tint;
                    ctx.fillRect(0, y, width, h);
                    ctx.restore();
                }
            }
            if (host._isLaneSelected?.(entry)) {
                ctx.save();
                ctx.fillStyle = "rgba(99, 179, 237, 0.16)";
                ctx.fillRect(0, y, width, h);
                ctx.strokeStyle = COLORS.accent;
                ctx.lineWidth = 1;
                ctx.strokeRect(0.5, y + 0.5, Math.max(0, headerW - 1), Math.max(0, h - 1));
                ctx.restore();
            }
            // Drag-drop landing preview: same visual as lane selection, full-row
            // outline so the user sees exactly which lane the drop will land on.
            if (host._dropHoverTarget?.kind === "lane" && host._dropHoverTarget.layoutIdx === i) {
                ctx.save();
                ctx.fillStyle = "rgba(99, 179, 237, 0.16)";
                ctx.fillRect(0, y, width, h);
                ctx.strokeStyle = COLORS.accent;
                ctx.lineWidth = 1;
                ctx.strokeRect(0.5, y + 0.5, Math.max(0, width - 1), Math.max(0, h - 1));
                ctx.restore();
            }

            if (collapsed) {
                // Collapsed: just arrow + short label
                ctx.fillStyle = COLORS.textMuted;
                ctx.font = host._canvasSansFont(Math.round(8 * hs), 500);
                ctx.textAlign = "left";
                ctx.fillText(`▸ ${entry.label}`, Math.round((fs ? 6 : 3) * hs), y + h / 2 + 2);
            } else {
                // --- Header layout (left to right) ---
                // Positions scale with fullscreen AND _scaleTrackHeaders
                const arrowX = Math.round((fs ? 6 : 3) * hs);
                const iconSize = Math.round((fs ? 14 : 11) * hs);
                let curX = arrowX;

                // 1. Collapse arrow
                ctx.fillStyle = COLORS.textDim;
                ctx.font = host._canvasSansFont(iconSize, 500);
                ctx.textAlign = "left";
                ctx.fillText("▾", curX, y + h / 2 + Math.round((fs ? 5 : 4) * hs));
                curX += iconSize + Math.round(2 * hs);

                if (hasHeaderControls) {
                    // 2. Lock icon.
                    if (entry.locked) {
                        // Draw bright background indicator for locked state
                        ctx.fillStyle = "rgba(178, 100, 100, 0.22)";
                        ctx.fillRect(curX - 1, y + 2, iconSize + 1, h - 4);
                    }
                    ctx.fillStyle = entry.locked ? COLORS.dangerText : COLORS.textMuted;
                    ctx.font = host._canvasSansFont(iconSize - Math.round(2 * hs), 500);
                    ctx.fillText(entry.locked ? "🔒" : "🔓", curX, y + h / 2 + Math.round((fs ? 4 : 3) * hs));
                    curX += iconSize + Math.round(1 * hs);

                    // 3. Hide/Mute icon
                    const visibilityState = host._trackVisibilityState(entry);
                    const visibilityDisabled = host._isLaneVisibilityControlDisabled?.(entry) || false;
                    const visibilityIcons = descriptorFor(entry.type)?.visibilityIcons
                        || { visible: "👁", hidden: "🚫" };
                    ctx.fillStyle = visibilityDisabled
                        ? COLORS.textMuted
                        : visibilityState === "hidden"
                        ? COLORS.dangerText
                        : visibilityState === "partial"
                            ? COLORS.accentHi
                            : COLORS.textMuted;
                    const visibleIcon = visibilityIcons.visible;
                    const hiddenIcon = visibilityIcons.hidden;
                    ctx.fillText(
                        visibilityState === "partial" ? "◐" : (visibilityState === "hidden" ? hiddenIcon : visibleIcon),
                        curX,
                        y + h / 2 + Math.round((fs ? 4 : 3) * hs)
                    );
                    curX += iconSize + Math.round(1 * hs);

                    // 3b. Manage icon (☰) — fixed tracks only; opens the
                    // guide/prompt management panel. Advance matches the
                    // hit-test zone width exactly so glyph and zone align.
                    if (descriptorFor(entry.type)?.hasManageIcon) {
                        ctx.fillStyle = COLORS.textMuted;
                        ctx.font = host._canvasSansFont(iconSize - Math.round(2 * hs), 500);
                        ctx.fillText("☰", curX, y + h / 2 + Math.round((fs ? 4 : 3) * hs));
                        curX += iconSize + Math.round(1 * hs);
                    }

                    // 4. Color bar
                    if (isLane && entry.color) {
                        ctx.fillStyle = entry.color;
                        ctx.fillRect(curX, y + 2, Math.round(4 * hs), h - 4);
                    }
                    curX += Math.round(7 * hs);
                }

                // 5. Label
                ctx.fillStyle = hasHeaderControls && host._trackVisibilityState(entry) === "hidden" ? COLORS.textMuted : COLORS.textDim;
                ctx.font = host._canvasSansFont(Math.round((fs ? 10 : 8) * hs), 500);
                ctx.textAlign = "left";
                const labelText = entry.label;
                const maxLabelW = headerW - curX - 2;
                ctx.save();
                ctx.beginPath();
                ctx.rect(curX, y, maxLabelW, h);
                ctx.clip();
                ctx.fillText(labelText, curX, y + h / 2 + Math.round(3 * hs));
                // A Reference lane's recipe governs render geometry for every
                // item on it, so it belongs here rather than repeated on each
                // bar. It yields to the lane name whenever space is short.
                if (entry.type === TRACK_TYPE.REFERENCE) {
                    const recipeText = host._referenceLaneRecipeLabel?.(entry.laneIndex) || "";
                    const nameW = ctx.measureText(labelText).width;
                    const room = maxLabelW - nameW - Math.round(6 * hs);
                    if (recipeText && room > Math.round(28 * hs)) {
                        ctx.fillStyle = COLORS.textMuted;
                        ctx.font = host._canvasSansFont(Math.round((fs ? 9 : 7) * hs), 400);
                        ctx.fillText(recipeText, curX + nameW + Math.round(6 * hs), y + h / 2 + Math.round(3 * hs));
                    }
                }
                ctx.restore();
            }

            // Border
            ctx.strokeStyle = host._timelineColor(COLORS.trackBorder);
            ctx.beginPath();
            ctx.moveTo(0, y + h);
            ctx.lineTo(width, y + h);
            ctx.stroke();
        }

        // Header/timeline boundary separator (draggable)
        const bx = host._labelW;
        ctx.strokeStyle = COLORS.trackBorder;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(bx, 0);
        ctx.lineTo(bx, host._trackY(host._trackLayout.length - 1) + host._trackH(host._trackLayout.length - 1));
        ctx.stroke();
    }

export function _drawSelection(host, ctx, width) {
        const range = host._selectionContextRange();
        if (!range) {
            const draft = host._selectionDraftAnchor;
            if (!draft) return;
            const x = host._frameToX(draft.frame);
            const y = host._timelineRulerHeight();
            const h = host._totalTracksHeight();
            const label = draft.edge === "start" ? "In" : "Out";
            ctx.save();
            ctx.strokeStyle = COLORS.selectionBorder;
            ctx.lineWidth = 2;
            ctx.setLineDash([4, 3]);
            ctx.beginPath();
            ctx.moveTo(x, y);
            ctx.lineTo(x, y + h);
            ctx.stroke();
            ctx.setLineDash([]);
            ctx.font = host._canvasSansFont(Math.max(9, Math.round(9 * host._scaleTimeline)), 700);
            const labelWidth = Math.ceil(ctx.measureText(label).width) + 8;
            const labelX = Math.max(0, Math.min(width - labelWidth, x - labelWidth / 2));
            ctx.fillStyle = COLORS.selectionBorder;
            ctx.fillRect(labelX, y + 2, labelWidth, 16);
            ctx.fillStyle = COLORS.text;
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText(label, labelX + labelWidth / 2, y + 10);
            ctx.restore();
            return;
        }

        const x1 = host._frameToX(range.selectionStart);
        const x2 = host._frameToX(range.selectionEnd);
        const contextX1 = host._frameToX(range.contextStart);
        const contextX2 = host._frameToX(range.contextEnd);
        const y = host._timelineRulerHeight();
        const h = host._totalTracksHeight();

        if (range.hasPreContext) {
            ctx.fillStyle = COLORS.selectionContext;
            ctx.fillRect(contextX1, y, x1 - contextX1, h);
            ctx.strokeStyle = COLORS.selectionContextBorder;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(contextX1, y);
            ctx.lineTo(contextX1, y + h);
            ctx.stroke();
        }

        if (range.hasPostContext) {
            ctx.fillStyle = COLORS.selectionContext;
            ctx.fillRect(x2, y, contextX2 - x2, h);
            ctx.strokeStyle = COLORS.selectionContextBorder;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(contextX2, y);
            ctx.lineTo(contextX2, y + h);
            ctx.stroke();
        }

        if (range.hasMaskPre) {
            const maskX1 = host._frameToX(range.maskStart);
            ctx.fillStyle = COLORS.maskOffset;
            ctx.fillRect(maskX1, y, x1 - maskX1, h);
            ctx.strokeStyle = COLORS.maskOffsetBorder;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(maskX1, y);
            ctx.lineTo(maskX1, y + h);
            ctx.stroke();
        }

        if (range.hasMaskPost) {
            const maskX2 = host._frameToX(range.maskEnd);
            ctx.fillStyle = COLORS.maskOffset;
            ctx.fillRect(x2, y, maskX2 - x2, h);
            ctx.strokeStyle = COLORS.maskOffsetBorder;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(maskX2, y);
            ctx.lineTo(maskX2, y + h);
            ctx.stroke();
        }

        // Fill
        ctx.fillStyle = COLORS.selection;
        ctx.fillRect(x1, y, x2 - x1, h);

        // Border
        ctx.strokeStyle = COLORS.selectionBorder;
        ctx.lineWidth = 1;
        ctx.strokeRect(x1, y, x2 - x1, h);

        // Handle bars
        ctx.fillStyle = COLORS.selectionBorder;
        ctx.fillRect(x1 - 2, y, 4, h);
        ctx.fillRect(x2 - 2, y, 4, h);
    }

export function _drawMutedOverlay(host, ctx, x, y, w, h, label = "Hidden") {
        if (w <= 1 || h <= 1) return;
        ctx.save();
        ctx.beginPath();
        ctx.rect(x, y, w, h);
        ctx.clip();
        ctx.fillStyle = "rgba(0, 0, 0, 0.28)";
        ctx.fillRect(x, y, w, h);
        ctx.strokeStyle = "rgba(230, 230, 230, 0.26)";
        ctx.lineWidth = 1;
        for (let lx = x - h; lx < x + w + h; lx += 8) {
            ctx.beginPath();
            ctx.moveTo(lx, y + h);
            ctx.lineTo(lx + h, y);
            ctx.stroke();
        }
        if (w > 28) {
            ctx.fillStyle = "rgba(0, 0, 0, 0.56)";
            const badgeW = Math.min(w - 4, Math.max(24, label.length * 6 + 8));
            const badgeH = Math.min(14, h - 4);
            ctx.fillRect(x + 3, y + 3, badgeW, badgeH);
            ctx.fillStyle = COLORS.text;
            ctx.font = host._canvasSansFont(Math.max(8, Math.round(8 * host._scaleTimeline)), 500);
            ctx.textAlign = "left";
            ctx.fillText(label, x + 7, y + 3 + badgeH - 4);
        }
        ctx.restore();
    }

// Where the link badge goes, without drawing it. The favorite star reads this
// to sit left of the badge, before the label is drawn (the label gives way).
function linkBadgeGeometry(host, ctx, x, y, w, h, group) {
        if (!group || w <= 22 || h <= 12) return null;
        // Group identity label (A..Z, AA..) instead of a generic "link" tag;
        // a group containing a locked member shows a lock glyph in danger color
        // on EVERY member so effective lock is visible group-wide.
        const label = host._linkGroupLabel?.(group) || "link";
        const locked = !!host._isLinkGroupLocked?.(group);
        const text = locked ? `🔒${label}` : label;
        ctx.save();
        ctx.font = host._canvasSansFont(Math.max(7, Math.round(7 * host._scaleTimeline)), 700);
        const textW = ctx.measureText(text).width;
        ctx.restore();
        const badgeW = Math.min(w - 4, Math.max(18, Math.ceil(textW) + 10));
        const badgeH = Math.min(13, Math.max(10, h - 6));
        return { text, locked, badgeX: x + w - badgeW - 4, badgeY: y + 4, badgeW, badgeH };
    }

// `known` is the geometry a caller already measured (clips and audio, for the
// star); guides measure here.
function drawLinkBadge(host, ctx, x, y, w, h, group, known = undefined) {
        const geometry = known === undefined ? linkBadgeGeometry(host, ctx, x, y, w, h, group) : known;
        if (!geometry) return;
        const { text, locked, badgeX, badgeY, badgeW, badgeH } = geometry;
        ctx.save();
        ctx.font = host._canvasSansFont(Math.max(7, Math.round(7 * host._scaleTimeline)), 700);
        ctx.globalAlpha = Math.min(1, ctx.globalAlpha * 0.95);
        ctx.fillStyle = "rgba(4, 8, 14, 0.68)";
        ctx.fillRect(badgeX, badgeY, badgeW, badgeH);
        ctx.strokeStyle = locked ? COLORS.dangerText : COLORS.accent;
        ctx.lineWidth = 1;
        ctx.strokeRect(badgeX + 0.5, badgeY + 0.5, badgeW - 1, badgeH - 1);
        ctx.fillStyle = locked ? COLORS.dangerText : COLORS.text;
        ctx.textAlign = "center";
        ctx.fillText(text, badgeX + badgeW / 2, badgeY + badgeH - 3);
        ctx.restore();
    }

const FAVORITE_STAR_GLYPH = "★";

function favoriteStarSize(host) {
    return Math.max(9, Math.round(11 * (host._scaleTimeline || 1)));
}

// A clip's or audio item's favorite star: top-right, left of the link badge
// when one is drawn. `leftReserved` is the right edge of whatever the item
// already shows top-left ("MD", the Hidden/Muted badge); a star that would
// cross it, or the badge, is skipped rather than overlapping. Returns the
// star's box, or null when no star is drawn.
function favoriteStarGeometry(host, asset, x, y, w, h, linkBadge, leftReserved) {
    if (!asset?.favorite || asset.missing || !host._timelineFavoriteStarsEnabled?.()) return null;
    if (w <= 24 || h <= 12) return null;
    const size = favoriteStarSize(host);
    const right = linkBadge ? linkBadge.badgeX - 3 : x + w - 4;
    const left = right - size;
    if (left < Math.max(x + 2, leftReserved + 2)) return null;
    return { x: left, y: y + 4, size };
}

// Where an item's label clip ends: left of the star when they share a band. A
// bottom-aligned label in an item tall enough to keep it below the top-right
// star keeps its full width.
function labelRightEdge(host, star, x2, itemH) {
    if (!star) return x2 - 4;
    const bottomClear = host._clipLabelVerticalAlign?.() === "bottom" && itemH >= (star.size + 4) * 2 + 4;
    return bottomClear ? x2 - 4 : star.x - 2;
}

function drawFavoriteStar(host, ctx, star, alpha) {
    if (!star) return;
    ctx.save();
    ctx.globalAlpha = alpha;
    // A dark backing keeps the star legible over a filmstrip or a waveform.
    ctx.fillStyle = "rgba(4, 8, 14, 0.55)";
    ctx.fillRect(star.x, star.y, star.size, star.size);
    ctx.fillStyle = THEME.favoriteStar;
    ctx.font = host._canvasSansFont(Math.max(8, star.size - 1), 700);
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(FAVORITE_STAR_GLYPH, star.x + star.size / 2, star.y + star.size / 2 + 0.5);
    ctx.restore();
}

// Right edge of the Hidden/Muted badge `_drawMutedOverlay` draws at an item's
// top-left; the item's own x when it draws none. Mirrors that function.
function mutedBadgeRight(itemX, itemW, label) {
    if (itemW <= 28) return itemX;
    return itemX + 3 + Math.min(itemW - 4, Math.max(24, label.length * 6 + 8));
}

export function _drawGuideMarkers(host, ctx, width) {
        if (!host.activeScene) return;
        const gi = host._guidesLayoutIdx();
        if (gi < 0 || host._trackLayout[gi].collapsed) return;

        const guides = host.activeScene.guide_frames || [];
        const y = host._trackY(gi);
        const h = host._trackH(gi);
        const trackHidden = !!host._trackLayout[gi]?.hidden;

        for (const guide of guides) {
            let idx = guide._previewFrameIndex ?? guide.frame_index;
            if (idx === -1) idx = host.totalFrames - 1;
            const guideAsset = host._getGuideAsset(guide);
            const isMissingGuide = !guideAsset || !!guideAsset.missing;

            const x = host._frameToX(idx);
            if (x < 0 || x > width) continue;

            // Diamond marker
            const isSelectedGuide = host._isSelected("guide", guide.frame_index);
            const guideHidden = trackHidden || !!guide.muted;
            const markerHalfW = Math.max(7, Math.round(8 * host._scaleTimeline));
            const markerTop = y + Math.max(4, Math.round(4 * host._scaleTimeline));
            const markerBottom = y + h - Math.max(4, Math.round(4 * host._scaleTimeline));
            const markerCenterY = y + h / 2;
            ctx.save();
            ctx.beginPath();
            ctx.rect(host._labelW, y, Math.max(0, width - host._labelW), h);
            ctx.clip();
            ctx.globalAlpha = guideHidden ? 0.42 : 1.0;
            ctx.fillStyle = isMissingGuide
                ? (isSelectedGuide ? COLORS.missingMediaSelected : COLORS.missingMedia)
                : (isSelectedGuide ? COLORS.guideSelected : COLORS.guide);
            ctx.beginPath();
            ctx.moveTo(x, markerTop);
            ctx.lineTo(x + markerHalfW, markerCenterY);
            ctx.lineTo(x, markerBottom);
            ctx.lineTo(x - markerHalfW, markerCenterY);
            ctx.closePath();
            ctx.fill();
            if (guideHidden) {
                ctx.strokeStyle = "rgba(231,236,242,0.42)";
                ctx.lineWidth = 1;
                ctx.stroke();
            } else {
                ctx.strokeStyle = isMissingGuide
                    ? COLORS.missingMediaBorder
                    : (isSelectedGuide ? COLORS.accent : COLORS.guideBorder);
                ctx.lineWidth = isSelectedGuide ? 2 : 1;
                ctx.stroke();
            }
            ctx.globalAlpha = 1.0;

            // Frame label, kept inside the guide row so it cannot overlap Prompt.
            const label = `f${idx}`;
            const labelFontSize = Math.max(10, Math.round(8 * host._scaleTimeline));
            ctx.fillStyle = isMissingGuide ? COLORS.missingMediaText : (guideHidden ? COLORS.textDim : COLORS.text);
            ctx.font = host._canvasMonoFont(labelFontSize, 500);
            ctx.textAlign = "left";
            const labelPadX = Math.max(3, Math.round(3 * host._scaleTimeline));
            const labelGap = Math.max(4, Math.round(4 * host._scaleTimeline));
            const labelTextW = Math.ceil(ctx.measureText(label).width);
            // A favorite guide's star rides inside its frame label, so it
            // follows the label to whichever side of the marker it flips to.
            const guideStarred = !!guideAsset?.favorite && !isMissingGuide
                && !!host._timelineFavoriteStarsEnabled?.();
            const guideStarSize = guideStarred ? Math.max(8, labelFontSize - 1) : 0;
            const labelW = labelTextW + labelPadX * 2 + (guideStarred ? labelPadX + guideStarSize : 0);
            const labelH = labelFontSize + Math.max(3, Math.round(3 * host._scaleTimeline));
            let labelX = x + markerHalfW + labelGap;
            if (labelX + labelW > width - 2) labelX = x - markerHalfW - labelGap - labelW;
            const labelY = Math.round(y + h / 2 + labelFontSize * 0.35);
            if (labelX + labelW > host._labelW && labelX < width) {
                ctx.fillStyle = COLORS.guideLabelBg;
                ctx.fillRect(labelX, labelY - labelFontSize, labelW, labelH);
                ctx.fillStyle = isMissingGuide ? COLORS.missingMediaText : (guideHidden ? COLORS.textDim : COLORS.text);
                ctx.fillText(label, labelX + labelPadX, labelY);
                if (guideStarred) {
                    // Alpha was reset to 1 for the label; a hidden guide dims its star.
                    ctx.save();
                    ctx.globalAlpha = guideHidden ? 0.42 : 1.0;
                    ctx.fillStyle = THEME.favoriteStar;
                    ctx.font = host._canvasSansFont(guideStarSize, 700);
                    ctx.fillText(FAVORITE_STAR_GLYPH, labelX + labelPadX * 2 + labelTextW, labelY);
                    ctx.restore();
                }
            }
            {
                const linkGroup = host._linkGroupForItem?.({ type: "guide", id: guide.frame_index, data: guide });
                if (linkGroup) drawLinkBadge(host, ctx, x - markerHalfW - 6, markerTop, markerHalfW * 2 + 12, markerBottom - markerTop, linkGroup);
            }
            ctx.restore();
        }
    }

export function _drawClips(host, ctx, width) {
        if (!host.activeScene) return;

        // Helper: draw trimmed-off ghost region during active trim drag
        const drawTrimGhost = (trimItem, trackY, trackH, color) => {
            if (!host._trimItem || host._trimItem.data !== trimItem) return;
            const item = host._trimItem;
            const isSourceLess = item.type === "prompt" || item.type === "reference";
            const curStart = isSourceLess ? item.data.start_frame : item.data.timeline_start_frame;
            const rawEnd = isSourceLess ? item.data.end_frame : item.data.timeline_end_frame;
            const curEnd = item.type === "reference"
                ? referenceItemEffectiveBounds(item.data, host.totalFrames).end : rawEnd;
            ctx.globalAlpha = 0.25;
            ctx.fillStyle = color;
            if (item.edge === "left" && curStart > item.origStart) {
                const ghostX1 = host._frameToX(item.origStart);
                const ghostX2 = host._frameToX(curStart);
                ctx.fillRect(ghostX1 + 1, trackY + 2, ghostX2 - ghostX1 - 1, trackH - 4);
            } else if (item.edge === "right" && curEnd < item.origEnd) {
                const ghostX1 = host._frameToX(curEnd);
                const ghostX2 = host._frameToX(item.origEnd);
                ctx.fillRect(ghostX1, trackY + 2, ghostX2 - ghostX1 - 1, trackH - 4);
            }
            ctx.globalAlpha = 1.0;
        };

        // Video and driver clips.
        const allClips = host.activeScene.clips || [];
        for (let _vli = 0; _vli < host._trackLayout.length; _vli++) {
            const _vlEntry = host._trackLayout[_vli];
            if (descriptorFor(_vlEntry.type)?.itemsSource?.listField !== "clips") continue;
            if (_vlEntry.collapsed) continue;
            const videoY = host._trackY(_vli);
            const videoH = host._trackH(_vli);
            const laneHidden = host._isLaneHidden(_vlEntry.type, _vlEntry.laneIndex);
            const isMotionDriverLane = _vlEntry.type === TRACK_TYPE.MOTION_DRIVER;
            const clips = allClips.filter(c => host._clipMatchesTrackEntry(c, _vlEntry));
            for (const clip of clips) {
                const x1 = host._frameToX(clip.timeline_start_frame);
                const x2 = host._frameToX(clip.timeline_end_frame);
                if (x2 < 0 || x1 > width) continue;

                const isSelectedClip = host._isSelected("clip", clip.clip_id);
                const opacity = clip.opacity ?? 1.0;
                const clipMuted = !!clip.muted;
                const baseAlpha = (laneHidden || clipMuted) ? 0.3 : (opacity < 1.0 ? Math.max(0.3, opacity) : 1.0);
                const clipAsset = host._getAssetForSourcePath(clip.source_path);
                const isMissingClip = !clipAsset || !!clipAsset.missing;
                const roleBaseColor = isMotionDriverLane ? COLORS.motionDriver : COLORS.clip;
                const roleSelectedColor = isMotionDriverLane ? COLORS.motionDriverSelected : COLORS.clipSelected;
                const laneAccentColor = host._timelineLaneAccent(_vlEntry);
                const clipFillColor = isSelectedClip
                    ? roleSelectedColor
                    : roleBaseColor;
                ctx.globalAlpha = baseAlpha;

                // Draw base fill
                ctx.fillStyle = isMissingClip
                    ? (isSelectedClip ? COLORS.missingMediaSelected : COLORS.missingMedia)
                    : clipFillColor;
                ctx.fillRect(x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4);

                // Thumbnail strip filmstrip (tiled at natural aspect ratio)
                if (clipAsset && !isMissingClip && (x2 - x1) > 10) {
                    const strip = host._getOrLoadThumbStrip(clipAsset.asset_id);
                    if (strip && strip.loaded && strip.img.naturalWidth > 0) {
                        ctx.save();
                        ctx.beginPath();
                        ctx.rect(x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4);
                        ctx.clip();
                        ctx.globalAlpha = baseAlpha * 0.55;

                        const destH = videoH - 4;
                        // Scale each strip frame to fill track height, preserving aspect ratio
                        const tileW = Math.max(1, Math.round(strip.frameWidth * destH / strip.img.naturalHeight));
                        // Strip columns span the whole native file, while clip
                        // source offsets are persisted in scene-frame units.
                        // Use the full media duration in that same unit space;
                        // clip.total_source_frames is only the split segment extent.
                        const totalSourceFrames = host._mediaTimelineFrames(clipAsset);
                        const srcIn = clip.source_in_frame || 0;
                        const srcOut = clip.source_out_frame || totalSourceFrames;
                        // Tile frames across the clip width
                        const clipPixelW = x2 - x1 - 2;
                        for (let px = 0; px < clipPixelW; px += tileW) {
                            // Map this pixel position to a source frame, then to a strip column
                            const frac = px / clipPixelW;
                            const sourceFrame = srcIn + frac * (srcOut - srcIn);
                            const col = Math.floor(sourceFrame / totalSourceFrames * strip.numFrames);
                            const clampedCol = Math.min(col, strip.numFrames - 1);
                            const sx = clampedCol * strip.frameWidth;
                            const drawW = Math.min(tileW, clipPixelW - px);
                            const srcDrawW = drawW / tileW * strip.frameWidth;
                            ctx.drawImage(strip.img, sx, 0, srcDrawW, strip.img.naturalHeight,
                                          x1 + 1 + px, videoY + 2, drawW, destH);
                        }
                        ctx.restore();
                    }
                }
                host._drawTimelineItemRail(ctx, x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4, laneAccentColor);
                if (isSelectedClip) {
                    ctx.strokeStyle = COLORS.accent;
                    ctx.lineWidth = 1.5;
                    ctx.strokeRect(x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4);
                } else if (isMissingClip) {
                    ctx.strokeStyle = COLORS.missingMediaBorder;
                    ctx.lineWidth = 1;
                    ctx.strokeRect(x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4);
                }
                ctx.globalAlpha = baseAlpha;

                // Opacity visual: diagonal hash lines when opacity < 100%
                if (opacity < 1.0) {
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4);
                    ctx.clip();
                    ctx.strokeStyle = "rgba(0,0,0,0.4)";
                    ctx.lineWidth = 1;
                    const step = 6;
                    for (let lx = x1 - videoH; lx < x2; lx += step) {
                        ctx.beginPath();
                        ctx.moveTo(lx, videoY + videoH - 2);
                        ctx.lineTo(lx + videoH, videoY + 2);
                        ctx.stroke();
                    }
                    ctx.restore();
                }

                // Badges decided before the label, so the label can give way to the star.
                const clipLinkGroup = host._linkGroupForItem?.({ type: "clip", id: clip.clip_id, data: clip });
                const clipLinkBadge = clipLinkGroup
                    ? linkBadgeGeometry(host, ctx, x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4, clipLinkGroup)
                    : null;
                let clipLeftReserved = x1 + 1;
                if (isMotionDriverLane && (x2 - x1) > 24) {
                    clipLeftReserved = x1 + Math.round(4 * host._scaleTimeline) + Math.round(18 * host._scaleTimeline);
                }
                if (clipMuted) {
                    clipLeftReserved = Math.max(clipLeftReserved, mutedBadgeRight(x1 + 1, x2 - x1 - 2, "Hidden"));
                }
                const clipStar = favoriteStarGeometry(
                    host, clipAsset, x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4, clipLinkBadge, clipLeftReserved);

                // Clip label
                const label = host._formatClipTimelineLabel(clip, clipAsset, isMissingClip);
                if (label) {
                    ctx.fillStyle = isMissingClip ? COLORS.missingMediaText : COLORS.text;
                    const fontSize = Math.round(9 * host._scaleTimeline);
                    ctx.font = host._canvasSansFont(fontSize, 600);
                    const railPad = Math.round(9 * host._scaleTimeline);
                    const labelX = isMotionDriverLane ? x1 + Math.round(30 * host._scaleTimeline) : x1 + railPad;
                    const labelW = Math.max(0, labelRightEdge(host, clipStar, x2, videoH - 4) - labelX);
                    const labelH = videoH - 4;
                    const labelPoint = timelineLabelPoint(host, labelX, videoY + 2, labelW, labelH, fontSize);
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(labelX, videoY + 2, labelW, labelH);
                    ctx.clip();
                    ctx.textAlign = labelPoint.align;
                    ctx.fillText(label, labelPoint.x, labelPoint.y);
                    ctx.restore();
                }

                if (isMotionDriverLane && (x2 - x1) > 24) {
                    const badgeW = Math.round(18 * host._scaleTimeline);
                    const badgeH = Math.round(12 * host._scaleTimeline);
                    const badgeX = x1 + Math.round(4 * host._scaleTimeline);
                    const badgeY = videoY + Math.round(5 * host._scaleTimeline);
                    ctx.globalAlpha = baseAlpha;
                    ctx.fillStyle = "rgba(0, 0, 0, 0.42)";
                    ctx.fillRect(badgeX, badgeY, badgeW, badgeH);
                    ctx.fillStyle = COLORS.text;
                    ctx.font = host._canvasSansFont(Math.round(8 * host._scaleTimeline), 600);
                    ctx.textAlign = "center";
                    ctx.fillText("MD", badgeX + badgeW / 2, badgeY + badgeH - Math.round(3 * host._scaleTimeline));
                }

                // Proxy badge, bottom-left (clear of "MD" and the top-left muted
                // overlay): filled while the clip plays its proxy, hollow while it waits
                // for one (media_display_source.js through the host).
                const proxyVariant = clipAsset && !isMissingClip && (x2 - x1) > 24
                    ? host._displayVideoSource?.(clipAsset)?.variant : "";
                if (proxyVariant === "proxy" || proxyVariant === "blocked") {
                    const badgeSize = Math.round(11 * host._scaleTimeline);
                    const badgeX = x1 + Math.round(4 * host._scaleTimeline);
                    const badgeY = videoY + videoH - 4 - badgeSize - Math.round(2 * host._scaleTimeline);
                    ctx.save();
                    ctx.globalAlpha = baseAlpha;
                    if (proxyVariant === "proxy") {
                        ctx.fillStyle = COLORS.accent;
                        ctx.fillRect(badgeX, badgeY, badgeSize, badgeSize);
                        ctx.fillStyle = COLORS.bg;
                    } else {
                        ctx.fillStyle = "rgba(0, 0, 0, 0.42)";
                        ctx.fillRect(badgeX, badgeY, badgeSize, badgeSize);
                        ctx.strokeStyle = COLORS.accent;
                        ctx.lineWidth = 1;
                        ctx.strokeRect(badgeX + 0.5, badgeY + 0.5, badgeSize - 1, badgeSize - 1);
                        ctx.fillStyle = COLORS.accent;
                    }
                    ctx.font = host._canvasSansFont(Math.round(8 * host._scaleTimeline), 700);
                    ctx.textAlign = "center";
                    ctx.textBaseline = "middle";
                    ctx.fillText("P", badgeX + badgeSize / 2, badgeY + badgeSize / 2 + 0.5);
                    ctx.restore();
                }

                if (isMissingClip) {
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4);
                    ctx.clip();
                    ctx.strokeStyle = "rgba(223,177,177,0.32)";
                    ctx.lineWidth = 1;
                    for (let lx = x1 - videoH; lx < x2 + videoH; lx += 8) {
                        ctx.beginPath();
                        ctx.moveTo(lx, videoY + videoH - 2);
                        ctx.lineTo(lx + videoH, videoY + 2);
                        ctx.stroke();
                    }
                    ctx.restore();
                }

                if (clipMuted) {
                    host._drawMutedOverlay(ctx, x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4, "Hidden");
                }
                if (clipLinkGroup) drawLinkBadge(host, ctx, x1 + 1, videoY + 2, x2 - x1 - 2, videoH - 4, clipLinkGroup, clipLinkBadge);
                drawFavoriteStar(host, ctx, clipStar, baseAlpha);

                // Permanent trim ghost
                const clipOrigin = clip.source_origin_frame || 0;
                const clipTotal = clip.total_source_frames || 0;
                if (clipTotal > 0) {
                    const leftTrimmed = (clip.source_in_frame || 0) - clipOrigin;
                    const visibleDur = clip.timeline_end_frame - clip.timeline_start_frame;
                    const rightTrimmed = clipTotal - visibleDur - leftTrimmed;
                    if (leftTrimmed > 0) {
                        const ghostX = host._frameToX(clip.timeline_start_frame - leftTrimmed);
                        ctx.globalAlpha = 0.15;
                        ctx.fillStyle = roleBaseColor;
                        ctx.fillRect(ghostX + 1, videoY + 2, x1 - ghostX - 1, videoH - 4);
                        ctx.globalAlpha = 1.0;
                    }
                    if (rightTrimmed > 0) {
                        const ghostX2 = host._frameToX(clip.timeline_end_frame + rightTrimmed);
                        ctx.globalAlpha = 0.15;
                        ctx.fillStyle = roleBaseColor;
                        ctx.fillRect(x2 - 1, videoY + 2, ghostX2 - x2, videoH - 4);
                        ctx.globalAlpha = 1.0;
                    }
                }

                // Active trim drag ghost (during edge-drag)
                if (host.dragType === "trimEdge") drawTrimGhost(clip, videoY, videoH, roleBaseColor);
            }
            ctx.globalAlpha = 1.0;
        }

        // Audio tracks (all audio lanes)
        const allAudioTracks = host.activeScene.audio_tracks || [];
        for (let _ali = 0; _ali < host._trackLayout.length; _ali++) {
            const _alEntry = host._trackLayout[_ali];
            if (descriptorFor(_alEntry.type)?.itemsSource?.listField !== "audio_tracks" || _alEntry.collapsed) continue;
            const audioY = host._trackY(_ali);
            const audioH = host._trackH(_ali);
            const audioLaneHidden = _alEntry.hidden;
            const audioTracks = allAudioTracks.filter(a => (a.lane_index || 0) === _alEntry.laneIndex);
            for (const track of audioTracks) {
                const x1 = host._frameToX(track.timeline_start_frame);
                const x2 = host._frameToX(track.timeline_end_frame);
                if (x2 < 0 || x1 > width) continue;

                const isSelectedAudio = host._isSelected("audio", track.track_id);
                const vol = track.volume ?? 1.0;
                const audioAsset = host._getAssetForSourcePath(track.source_path);
                const isMissingAudio = !audioAsset || !!audioAsset.missing;
                const audioMuted = audioLaneHidden || !!track.muted;
                const roleBaseColor = COLORS.audioClip;
                const laneAccentColor = host._timelineLaneAccent(_alEntry);
                const audioFillColor = isSelectedAudio ? COLORS.audioClipSelected : roleBaseColor;
                ctx.globalAlpha = audioMuted ? 0.3 : 1.0;
                ctx.fillStyle = isMissingAudio
                    ? (isSelectedAudio ? COLORS.missingMediaSelected : COLORS.missingMedia)
                    : audioFillColor;
                ctx.fillRect(x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4);
                host._drawTimelineItemRail(ctx, x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4, laneAccentColor);

                // Waveform visualization
                if (audioAsset && !isMissingAudio && (x2 - x1) > 6) {
                    const waveform = host._getOrLoadWaveform(audioAsset.asset_id);
                    if (waveform && waveform.loaded && waveform.peaks.length > 0) {
                        ctx.save();
                        ctx.beginPath();
                        ctx.rect(x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4);
                        ctx.clip();

                        const clipW = x2 - x1 - 2;
                        const centerY = audioY + audioH / 2;
                        const halfH = (audioH - 8) / 2;

                        // Map visible source frames to waveform buckets
                        const totalDurFrames = audioAsset.duration_sec * host._effectiveFps;
                        const srcIn = track.source_in_frame || 0;
                        const visibleFrames = track.timeline_end_frame - track.timeline_start_frame;
                        const startFrac = totalDurFrames > 0 ? srcIn / totalDurFrames : 0;
                        const endFrac = totalDurFrames > 0 ? (srcIn + visibleFrames) / totalDurFrames : 1;
                        const startBucket = Math.floor(startFrac * waveform.numBuckets);
                        const endBucket = Math.ceil(endFrac * waveform.numBuckets);
                        const bucketSpan = Math.max(1, endBucket - startBucket);

                        ctx.strokeStyle = track.muted ? "rgba(182,191,203,0.35)" : host._waveformAccentColor();
                        ctx.lineWidth = 1;
                        ctx.beginPath();
                        for (let px = 0; px < clipW; px++) {
                            const bi = startBucket + Math.floor(px / clipW * bucketSpan);
                            const peak = waveform.peaks[Math.min(bi, waveform.peaks.length - 1)];
                            if (!peak) continue;
                            const y1 = centerY - peak[1] * halfH;
                            const y2 = centerY - peak[0] * halfH;
                            ctx.moveTo(x1 + 1 + px, y1);
                            ctx.lineTo(x1 + 1 + px, y2);
                        }
                        ctx.stroke();
                        ctx.restore();
                    }
                }

                if (isSelectedAudio) {
                    ctx.strokeStyle = COLORS.accent;
                    ctx.lineWidth = 1.5;
                    ctx.strokeRect(x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4);
                } else if (isMissingAudio) {
                    ctx.strokeStyle = COLORS.missingMediaBorder;
                    ctx.lineWidth = 1;
                    ctx.strokeRect(x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4);
                }

                // Volume indicator: thin bar at bottom of audio clip
                if (vol < 1.0 && !track.muted) {
                    const volBarW = (x2 - x1 - 4) * vol;
                    ctx.fillStyle = "rgba(231,236,242,0.22)";
                    ctx.fillRect(x1 + 2, audioY + audioH - 5, volBarW, 2);
                }

                // Badges decided before the label, so the label can give way to the star.
                const audioLinkGroup = host._linkGroupForItem?.({ type: "audio", id: track.track_id, data: track });
                const audioLinkBadge = audioLinkGroup
                    ? linkBadgeGeometry(host, ctx, x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4, audioLinkGroup)
                    : null;
                const audioLeftReserved = track.muted
                    ? mutedBadgeRight(x1 + 1, x2 - x1 - 2, "Muted")
                    : x1 + 1;
                const audioStar = favoriteStarGeometry(
                    host, audioAsset, x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4, audioLinkBadge, audioLeftReserved);

                // Audio label
                if ((x2 - x1) > 30) {
                    const audioLabel = host._formatAudioTimelineLabel(track, audioAsset, isMissingAudio);
                    if (audioLabel) {
                        ctx.fillStyle = isMissingAudio ? COLORS.missingMediaText : COLORS.text;
                        const fontSize = Math.round(8 * host._scaleTimeline);
                        ctx.font = host._canvasSansFont(fontSize, 600);
                        const labelX = x1 + Math.round(9 * host._scaleTimeline);
                        const labelW = Math.max(0, labelRightEdge(host, audioStar, x2, audioH - 4) - labelX);
                        const labelH = audioH - 4;
                        const labelPoint = timelineLabelPoint(host, labelX, audioY + 2, labelW, labelH, fontSize);
                        ctx.save();
                        ctx.beginPath();
                        ctx.rect(labelX, audioY + 2, labelW, labelH);
                        ctx.clip();
                        ctx.textAlign = labelPoint.align;
                        ctx.fillText(audioLabel, labelPoint.x, labelPoint.y);
                        ctx.restore();
                    }
                }

                if (isMissingAudio) {
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4);
                    ctx.clip();
                    ctx.strokeStyle = "rgba(223,177,177,0.32)";
                    ctx.lineWidth = 1;
                    for (let lx = x1 - audioH; lx < x2 + audioH; lx += 8) {
                        ctx.beginPath();
                        ctx.moveTo(lx, audioY + audioH - 2);
                        ctx.lineTo(lx + audioH, audioY + 2);
                        ctx.stroke();
                    }
                    ctx.restore();
                }

                if (track.muted) {
                    host._drawMutedOverlay(ctx, x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4, "Muted");
                }
                if (audioLinkGroup) drawLinkBadge(host, ctx, x1 + 1, audioY + 2, x2 - x1 - 2, audioH - 4, audioLinkGroup, audioLinkBadge);
                drawFavoriteStar(host, ctx, audioStar, audioMuted ? 0.3 : 1.0);

                // Permanent trim ghost for audio
                const audioOrigin = track.source_origin_frame || 0;
                const audioTotal = track.total_source_frames || 0;
                if (audioTotal > 0) {
                    const audioLeftTrim = (track.source_in_frame || 0) - audioOrigin;
                    const audioVisibleDur = track.timeline_end_frame - track.timeline_start_frame;
                    const audioRightTrim = audioTotal - audioVisibleDur - audioLeftTrim;
                    if (audioLeftTrim > 0) {
                        const ghostX = host._frameToX(track.timeline_start_frame - audioLeftTrim);
                        ctx.globalAlpha = 0.15;
                        ctx.fillStyle = roleBaseColor;
                        ctx.fillRect(ghostX + 1, audioY + 2, x1 - ghostX - 1, audioH - 4);
                        ctx.globalAlpha = 1.0;
                    }
                    if (audioRightTrim > 0) {
                        const ghostX2 = host._frameToX(track.timeline_end_frame + audioRightTrim);
                        ctx.globalAlpha = 0.15;
                        ctx.fillStyle = roleBaseColor;
                        ctx.fillRect(x2 - 1, audioY + 2, ghostX2 - x2, audioH - 4);
                        ctx.globalAlpha = 1.0;
                    }
                }

                // Active trim drag ghost
                if (host.dragType === "trimEdge") drawTrimGhost(track, audioY, audioH, roleBaseColor);
            }
            ctx.globalAlpha = 1.0;
        }

        // Global prompt lane — one full-width non-draggable item showing the
        // scene-global prompt text. Composed against the ACTIVE template's
        // GLOBAL channels, not the stored `Scene.prompt` mirror: that mirror is
        // derived without a template, so it is empty for every non-legacy
        // channel set and the lane read "(empty)" over text plainly present in
        // the inline editor. Same treatment the section lane already gets below.
        const gpi = host._globalPromptLayoutIdx();
        if (gpi >= 0 && !host._trackLayout[gpi].collapsed) {
            const globalY = host._trackY(gpi);
            const globalH = host._trackH(gpi);
            const globalHidden = !!host._trackLayout[gpi]?.hidden;
            const gx1 = host._frameToX(0);
            const gx2 = host._frameToX(host.totalFrames || host.activeScene.duration_frames || 0);
            if (gx2 >= 0 && gx1 <= width) {
                const globalText = String(host._promptGlobalBarLabel
                    ? host._promptGlobalBarLabel()
                    : (host.activeScene.prompt || ""));
                const isSelected = host._isSelected("prompt_global", 0);
                ctx.globalAlpha = globalHidden ? 0.42 : 1.0;
                ctx.fillStyle = isSelected ? COLORS.promptSectionSelected : COLORS.promptSection;
                ctx.fillRect(gx1 + 1, globalY + 2, gx2 - gx1 - 2, globalH - 4);
                host._drawTimelineItemRail(ctx, gx1 + 1, globalY + 2, gx2 - gx1 - 2, globalH - 4, COLORS.lanePrompt);
                ctx.strokeStyle = isSelected ? COLORS.accent : COLORS.promptBorder;
                ctx.lineWidth = isSelected ? 1.5 : 1;
                ctx.strokeRect(gx1 + 1, globalY + 2, gx2 - gx1 - 2, globalH - 4);
                if ((gx2 - gx1) > 20) {
                    ctx.fillStyle = COLORS.text;
                    ctx.font = host._canvasSansFont(Math.round(9 * host._scaleTimeline), 500);
                    ctx.textAlign = "left";
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(gx1 + 3, globalY + 2, gx2 - gx1 - 6, globalH - 4);
                    ctx.clip();
                    const labelText = globalText || "Global prompt (empty)";
                    ctx.globalAlpha = (globalHidden ? 0.42 : 1.0) * (globalText ? 1.0 : 0.55);
                    ctx.fillText(labelText, gx1 + Math.round(9 * host._scaleTimeline), globalY + globalH / 2 + Math.round(3 * host._scaleTimeline));
                    ctx.restore();
                }
                ctx.globalAlpha = 1.0;
                if (globalHidden) {
                    host._drawMutedOverlay(ctx, gx1 + 1, globalY + 2, gx2 - gx1 - 2, globalH - 4, "Hidden");
                }
            }
        }

        // Prompt sections
        const pi = host._promptLayoutIdx();
        if (pi >= 0 && !host._trackLayout[pi].collapsed) {
            const sections = host.activeScene.prompt_sections || [];
            const promptY = host._trackY(pi);
            const promptH = host._trackH(pi);
            const promptHidden = !!host._trackLayout[pi]?.hidden;
            for (let si = 0; si < sections.length; si++) {
                const section = sections[si];
                const x1 = host._frameToX(section.start_frame);
                const x2 = host._frameToX(section.end_frame);
                if (x2 < 0 || x1 > width) continue;

                // A prompt section is selected by its `prompt_id`, never by its
                // index (write pipeline part 2 Phase 2).
                const sectionId = String(section.prompt_id || "");
                const isSelected = (!!sectionId && host._isSelected("prompt", sectionId)) ||
                    (!!sectionId && host._selectedPromptId === sectionId);
                const sectionMuted = !!section.muted;
                const sectionHidden = promptHidden || sectionMuted;

                ctx.globalAlpha = sectionHidden ? 0.42 : 1.0;
                ctx.fillStyle = isSelected ? COLORS.promptSectionSelected : COLORS.promptSection;
                ctx.fillRect(x1 + 1, promptY + 2, x2 - x1 - 2, promptH - 4);
                host._drawTimelineItemRail(ctx, x1 + 1, promptY + 2, x2 - x1 - 2, promptH - 4, COLORS.lanePrompt);

                ctx.strokeStyle = isSelected ? COLORS.accent : COLORS.promptBorder;
                ctx.lineWidth = isSelected ? 1.5 : 1;
                ctx.strokeRect(x1 + 1, promptY + 2, x2 - x1 - 2, promptH - 4);

                // Prompt text label (truncated). The stored `prompt` mirror is
                // label-free over the LEGACY three channels only, so a section
                // whose text lives in channels 4-6 would draw an empty bar —
                // compose against the active template instead, falling back to
                // the mirror when the host has no template resolver.
                const sectionLabel = host._promptSectionBarLabel
                    ? host._promptSectionBarLabel(section)
                    : (section.prompt || "");
                if (sectionLabel && (x2 - x1) > 20) {
                    ctx.fillStyle = COLORS.text;
                    ctx.font = host._canvasSansFont(Math.round(9 * host._scaleTimeline), 500);
                    ctx.textAlign = "left";
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(x1 + 3, promptY + 2, x2 - x1 - 6, promptH - 4);
                    ctx.clip();
                    ctx.fillText(sectionLabel, x1 + Math.round(9 * host._scaleTimeline), promptY + promptH / 2 + Math.round(3 * host._scaleTimeline));
                    ctx.restore();
                }
                ctx.globalAlpha = 1.0;
                if (sectionHidden) {
                    host._drawMutedOverlay(ctx, x1 + 1, promptY + 2, x2 - x1 - 2, promptH - 4, sectionMuted ? "Muted" : "Hidden");
                }
                // Selection prompt-usage highlight (keyed on authored start_frame):
                // a strong top accent for sections the current selection window
                // will output, a dim "Ignored" hatch for sections it clips but
                // the boundary threshold drops.
                if (host._promptUsedSections?.has(section.start_frame)) {
                    ctx.fillStyle = COLORS.accent;
                    ctx.fillRect(x1 + 1, promptY + 2, x2 - x1 - 2, Math.max(2, Math.round(3 * host._scaleTimeline)));
                } else if (host._promptDroppedSections?.has(section.start_frame)) {
                    ctx.save();
                    ctx.globalAlpha = 0.5;
                    host._drawMutedOverlay(ctx, x1 + 1, promptY + 2, x2 - x1 - 2, promptH - 4, "Ignored");
                    ctx.restore();
                }
                {
                    const linkGroup = host._linkGroupForItem?.({ type: "prompt", id: String(section.prompt_id || ""), data: section });
                    if (linkGroup) drawLinkBadge(host, ctx, x1 + 1, promptY + 2, x2 - x1 - 2, promptH - 4, linkGroup);
                }

                // Trim ghost
                if (host.dragType === "trimEdge") drawTrimGhost(section, promptY, promptH, COLORS.motionDriver);
            }
        }

        // Reference items are source-less timeline scopes; they deliberately
        // never resolve or draw an asset thumbnail.
        //
        // Which item a render will actually use is resolved ONCE here for the
        // whole pass. Unlike the prompt-usage highlight above this needs no
        // fetch, debounce or cached Sets: the Reference resolver is mirrored in
        // JS, so it runs synchronously and cannot go stale.
        const referenceVerdicts = referenceVerdictsForWindow(host);
        for (let layoutIdx = 0; layoutIdx < host._trackLayout.length; layoutIdx++) {
            const entry = host._trackLayout[layoutIdx];
            if (entry.type !== TRACK_TYPE.REFERENCE || entry.collapsed) continue;
            const y = host._trackY(layoutIdx);
            const h = host._trackH(layoutIdx);
            const laneHidden = host._isLaneHidden(entry.type, entry.laneIndex);
            for (const [itemIndex, item] of (host.activeScene.reference_items || []).entries()) {
                if ((item.lane_index || 0) !== entry.laneIndex) continue;
                const verdict = referenceVerdicts?.get(itemIndex) || null;
                // Drawn as stored, past the end marker too; a sentinel row
                // past the end is one frame, by the route's own rule.
                const bounds = referenceItemEffectiveBounds(item, host.totalFrames);
                const x1 = host._frameToX(bounds.start);
                const x2 = host._frameToX(bounds.end);
                if (x2 < 0 || x1 > width) continue;
                const selected = host._isSelected("reference", item.reference_item_id);
                const hidden = laneHidden || !!item.muted;
                ctx.globalAlpha = hidden ? 0.3 : 1;
                ctx.fillStyle = selected ? COLORS.referenceItemSelected : COLORS.referenceItem;
                ctx.fillRect(x1 + 1, y + 2, x2 - x1 - 2, h - 4);
                host._drawTimelineItemRail(ctx, x1 + 1, y + 2, x2 - x1 - 2, h - 4, host._timelineLaneAccent(entry));
                ctx.strokeStyle = selected ? COLORS.accent : COLORS.referenceBorder;
                ctx.lineWidth = selected ? 1.5 : 1;
                ctx.strokeRect(x1 + 1, y + 2, x2 - x1 - 2, h - 4);
                // Drag-append landing preview. A drop onto an occupied bar adds
                // a member to THAT item rather than creating one, so it outlines
                // the bar: the lane-row highlight above means "a new item lands
                // here", and two different landings must not look identical.
                if (host._dropHoverTarget?.kind === "referenceItem"
                        && host._dropHoverTarget.itemId === item.reference_item_id) {
                    ctx.save();
                    // A hidden lane still accepts drops, so the landing preview
                    // must not inherit the bar's dimmed alpha.
                    ctx.globalAlpha = 1;
                    ctx.fillStyle = "rgba(99, 179, 237, 0.22)";
                    ctx.fillRect(x1 + 1, y + 2, x2 - x1 - 2, h - 4);
                    ctx.strokeStyle = COLORS.accent;
                    ctx.lineWidth = 2;
                    ctx.strokeRect(x1 + 2, y + 3, Math.max(0, x2 - x1 - 4), Math.max(0, h - 6));
                    ctx.restore();
                }
                const resolvedMembers = (item.members || []).map((memberRef) => host._referenceMemberForRef?.(memberRef)).filter(Boolean);
                // Each Reference once, then which of its members: the Reference
                // name alone cannot tell a sheet from a bottle of the same Prop.
                const label = item.prompt_override
                    || referenceItemLabel(item.members, host._referenceMemberDisplayNames?.())
                    || "Reference";
                if (x2 - x1 > 20) {
                    const scale = host._scaleTimeline;
                    const textX = x1 + Math.round(9 * scale);
                    const baseline = y + h / 2 + Math.round(3 * scale);
                    ctx.textAlign = "left";
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(x1 + 3, y + 2, x2 - x1 - 6, h - 4);
                    ctx.clip();
                    ctx.fillStyle = COLORS.text;
                    ctx.font = host._canvasSansFont(Math.round(9 * scale), 600);
                    ctx.fillText(label, textX, baseline);
                    // Member tags are what tell you WHICH reference this is, but
                    // they are strictly secondary: a short bar keeps the name and
                    // drops them rather than truncating both into noise.
                    const tags = [...new Set(resolvedMembers.flatMap(({ member }) => member.tags || []))];
                    if (tags.length) {
                        const nameW = ctx.measureText(label).width;
                        const room = (x2 - x1 - 6) - nameW - Math.round(12 * scale);
                        if (room > Math.round(30 * scale)) {
                            ctx.fillStyle = COLORS.itemSubText;
                            ctx.font = host._canvasSansFont(Math.round(8 * scale), 500);
                            const shortened = tags.map((tag) => formatReferenceTag(tag, {
                                catalog: host._referenceTagPresets,
                                families: host._referenceTagFamilies,
                                density: "short",
                            }));
                            ctx.fillText(shortened.join(", "), textX + nameW + Math.round(8 * scale), baseline);
                        }
                    }
                    ctx.restore();
                }
                if (hidden) host._drawMutedOverlay(ctx, x1 + 1, y + 2, x2 - x1 - 2, h - 4, item.muted ? "Muted" : "Hidden");
                // Selection resolution, same treatment the prompt lane uses: a
                // strong top accent for the item this window will send to the
                // model, and a dim hatch naming why a loser will not. Muted and
                // hidden items already carry their own overlay, so they are left
                // alone rather than stacked with a second one.
                if (verdict === REFERENCE_VERDICT.WINNER) {
                    ctx.fillStyle = COLORS.accent;
                    ctx.fillRect(x1 + 1, y + 2, x2 - x1 - 2, Math.max(2, Math.round(3 * host._scaleTimeline)));
                } else if (!hidden
                    && (verdict === REFERENCE_VERDICT.SUPERSEDED || verdict === REFERENCE_VERDICT.BELOW_THRESHOLD)) {
                    ctx.save();
                    ctx.globalAlpha = 0.5;
                    host._drawMutedOverlay(
                        ctx, x1 + 1, y + 2, x2 - x1 - 2, h - 4, REFERENCE_VERDICT_LABEL[verdict],
                    );
                    ctx.restore();
                }
                if (host.dragType === "trimEdge") drawTrimGhost(item, y, h, COLORS.referenceItem);
            }
            ctx.globalAlpha = 1;
        }
    }

export function _drawPlayheadTriangle(host, ctx, width) {
        const x = host._frameToX(host.playhead);
        if (x < host._labelW || x > width) return;

        // Triangle at top
        ctx.save();
        ctx.beginPath();
        ctx.rect(host._labelW, 0, Math.max(0, width - host._labelW), host._timelineRulerHeight());
        ctx.clip();
        ctx.fillStyle = COLORS.playhead;
        ctx.beginPath();
        ctx.moveTo(x - 6, 0);
        ctx.lineTo(x + 6, 0);
        ctx.lineTo(x, 8);
        ctx.closePath();
        ctx.fill();
        ctx.restore();
    }

export function _drawPlayheadLine(host, ctx, width) {
        const x = host._frameToX(host.playhead);
        if (x < host._labelW || x > width) return;

        const rulerH = host._timelineRulerHeight();
        const totalH = rulerH + host._totalTracksHeight();
        ctx.strokeStyle = COLORS.playhead;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(x, rulerH);
        ctx.lineTo(x, totalH);
        ctx.stroke();
    }

export function _drawSnapIndicator(host, ctx, width, height = host.timelineCanvas?.height || 0) {
        // The Razor's hover guide shares the look. It stays out of the layer
        // cache gate (timelineCacheForFrame), so playback keeps its cache.
        // Drawn only while it still applies, so a toggle or scene switch made
        // before the pointer moves again never leaves it behind.
        const razor = host._razorMode && host.snappingEnabled
            && host._settings?.timelineBehavior?.snapRazor ? host._razorHoverFrame : null;
        const frame = host._snapIndicator ?? razor ?? null;
        if (frame === null) return;
        const x = host._frameToX(frame);
        if (x < host._labelW || x > width) return;

        ctx.save();
        ctx.beginPath();
        ctx.rect(host._labelW, 0, Math.max(0, width - host._labelW), height);
        ctx.clip();
        ctx.strokeStyle = COLORS.snapIndicator;
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, height);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.restore();
    }

export function _drawVerticalScrollbar(host, ctx, width, height) {
        const rulerH = host._timelineRulerHeight();
        const visibleH = Math.max(0, height - rulerH);
        const contentH = host._totalTracksHeight();
        if (visibleH <= 0 || contentH <= visibleH) return;

        const trackX = Math.max(host._labelW + 4, width - 8);
        const trackY = rulerH + 2;
        const trackH = Math.max(8, visibleH - 4);
        const thumbH = Math.max(18, Math.round((visibleH / contentH) * trackH));
        const maxThumbOffset = Math.max(0, trackH - thumbH);
        const scrollRatio = host.scrollY / Math.max(1, contentH - visibleH);
        const thumbY = trackY + Math.round(maxThumbOffset * scrollRatio);

        ctx.fillStyle = "rgba(0,0,0,0.32)";
        ctx.fillRect(trackX, trackY, 5, trackH);
        ctx.fillStyle = "rgba(190,205,220,0.58)";
        ctx.fillRect(trackX + 1, thumbY, 3, thumbH);
    }

    // _updateInfoLabel removed — merged into _updateToolbar()

    // ── Hit Testing ──────────────────────────────────────────────────
    /** Hit-test track header area — returns { layoutIdx, zone } or null */
export function _hitTestTrackHeader(host, x, rawY) {
        const headerWidth = host._labelW; // already scaled by _scaleTrackHeaders
        if (x > headerWidth) return null;
        const fs = host.isFullscreen;
        const hs = host._scaleTrackHeaders;
        const iconSize = Math.round((fs ? 14 : 11) * hs);
        const layoutIdx = host._layoutIndexFromRawY(rawY);
        if (layoutIdx < 0) return null;
        const entry = host._trackLayout[layoutIdx];
        const hasHeaderControls = host._isHeaderControllableTrackType(entry.type);
        if (entry.collapsed || !hasHeaderControls) {
            return { layoutIdx, zone: "collapse" };
        }
        // Zone detection (left to right) matching _drawTracks layout
        const arrowX = Math.round((fs ? 6 : 3) * hs);
        let zoneEnd = arrowX + iconSize + Math.round(2 * hs);
        if (x < zoneEnd) return { layoutIdx, zone: "collapse" };
        zoneEnd += iconSize + Math.round(1 * hs);
        if (x < zoneEnd) return { layoutIdx, zone: "lock" };
        zoneEnd += iconSize + Math.round(1 * hs);
        if (x < zoneEnd) return { layoutIdx, zone: "hide" };
        // Fixed tracks carry a 4th "manage" icon (☰) opening the respective
        // management panel — discoverability for the guide/prompt tooling
        if (descriptorFor(entry.type)?.hasManageIcon) {
            zoneEnd += iconSize + Math.round(1 * hs);
            if (x < zoneEnd) return { layoutIdx, zone: "manage" };
        }
        return { layoutIdx, zone: "label" };
    }

    /** Hit-test the header/timeline boundary for drag resize */
export function _hitTestHeaderEdge(host, x, y) {
        const headerW = host._labelW;
        const rulerHeight = Math.round(RULER_HEIGHT * (host._scaleTimeline || 1));
        return Math.abs(x - headerW) <= 4 && y >= 0 && y < rulerHeight;
    }

export function _hitTestClip(host, x, rawY) {
        if (!host.activeScene) return null;
        const layoutIdx = host._layoutIndexFromRawY(rawY);
        if (layoutIdx < 0) return null;
        const entry = host._trackLayout[layoutIdx];
        if (descriptorFor(entry.type)?.itemsSource?.listField !== "clips" || entry.collapsed) return null;
        const clips = host.activeScene.clips || [];
        for (const clip of clips) {
            if (!host._clipMatchesTrackEntry(clip, entry)) continue;
            const x1 = host._frameToX(clip.timeline_start_frame);
            const x2 = host._frameToX(clip.timeline_end_frame);
            if (x >= x1 && x <= x2) {
                return { type: "clip", id: clip.clip_id, data: clip };
            }
        }
        return null;
    }

export function _hitTestAudio(host, x, rawY) {
        if (!host.activeScene) return null;
        const layoutIdx = host._layoutIndexFromRawY(rawY);
        if (layoutIdx < 0) return null;
        const entry = host._trackLayout[layoutIdx];
        if (descriptorFor(entry.type)?.itemsSource?.listField !== "audio_tracks" || entry.collapsed) return null;
        const tracks = host.activeScene.audio_tracks || [];
        for (const track of tracks) {
            if ((track.lane_index || 0) !== entry.laneIndex) continue;
            const x1 = host._frameToX(track.timeline_start_frame);
            const x2 = host._frameToX(track.timeline_end_frame);
            if (x >= x1 && x <= x2) {
                return { type: "audio", id: track.track_id, data: track };
            }
        }
        return null;
    }

export function _hitTestReference(host, x, rawY) {
        if (!host.activeScene) return null;
        const layoutIdx = host._layoutIndexFromRawY(rawY);
        if (layoutIdx < 0) return null;
        const entry = host._trackLayout[layoutIdx];
        if (entry.type !== TRACK_TYPE.REFERENCE || entry.collapsed) return null;
        for (const item of (host.activeScene.reference_items || [])) {
            if ((item.lane_index || 0) !== entry.laneIndex) continue;
            const bounds = referenceItemEffectiveBounds(item, host.totalFrames);
            const x1 = host._frameToX(bounds.start);
            const x2 = host._frameToX(bounds.end);
            if (x >= x1 && x <= x2) return { type: "reference", id: item.reference_item_id, data: item };
        }
        return null;
    }

export function _hitTestGuide(host, x, rawY) {
        if (!host.activeScene) return null;
        const gi = host._guidesLayoutIdx();
        if (gi < 0 || host._trackLayout[gi].collapsed || host._layoutIndexFromRawY(rawY) !== gi) return null;
        const guides = host.activeScene.guide_frames || [];

        for (const guide of guides) {
            let idx = guide.frame_index;
            if (idx === -1) idx = host.totalFrames - 1;
            const gx = host._frameToX(idx);
            if (Math.abs(x - gx) <= 10) {
                return { type: "guide", id: guide.frame_index, data: guide };
            }
        }
        return null;
    }

export function _hitTestPrompt(host, x, rawY) {
        if (!host.activeScene) return null;
        const pli = host._promptLayoutIdx();
        if (pli < 0 || host._trackLayout[pli].collapsed || host._layoutIndexFromRawY(rawY) !== pli) return null;
        const sections = host.activeScene.prompt_sections || [];

        for (let i = 0; i < sections.length; i++) {
            const section = sections[i];
            const x1 = host._frameToX(section.start_frame);
            const x2 = host._frameToX(section.end_frame);
            if (x >= x1 && x <= x2) {
                // Held by `prompt_id`: an index names another section as soon as
                // one before it is added or removed.
                return section.prompt_id ? { type: "prompt", id: String(section.prompt_id), data: section } : null;
            }
        }
        return null;
    }

export function _hitTestGlobalPrompt(host, x, rawY) {
        if (!host.activeScene) return null;
        const gpi = host._globalPromptLayoutIdx();
        if (gpi < 0 || host._trackLayout[gpi].collapsed || host._layoutIndexFromRawY(rawY) !== gpi) return null;
        const x1 = host._frameToX(0);
        const x2 = host._frameToX(host.totalFrames || host.activeScene.duration_frames || 0);
        if (x >= x1 && x <= x2) {
            return { type: "prompt_global", id: 0, data: { prompt: host.activeScene.prompt || "" } };
        }
        return null;
    }

export function _hitTestItem(host, x, rawY) {
        return host._hitTestClip(x, rawY) || host._hitTestAudio(x, rawY) || host._hitTestReference(x, rawY) || host._hitTestGuide(x, rawY) || host._hitTestPrompt(x, rawY) || host._hitTestGlobalPrompt(x, rawY);
    }

const TRIM_EDGE_PX = 6;

/** The trim zone of an item `widthPx` wide on screen, each side of each edge.
 *  Capped at a third of the width so a narrow item always keeps a middle that
 *  selects and moves; a very narrow item is trimmed after zooming in. */
export function trimZonePx(widthPx) {
    return Math.min(TRIM_EDGE_PX, Math.max(0, Number(widthPx) || 0) / 3);
}

export function _hitTestEdge(host, x, rawY) {
        if (!host.activeScene) return null;
        const layoutIdx = host._layoutIndexFromRawY(rawY);
        if (layoutIdx < 0) return null;
        const entry = host._trackLayout[layoutIdx];
        const candidates = [];
        // A point in any item's middle is that item's, never a neighbour's
        // edge: a wide neighbour's zone would otherwise cover a narrow item.
        // An item that overlaps the middle's owner (legacy data) keeps its
        // edges there, since trimming is how such an overlap is repaired.
        const middleOwners = [];
        const addCandidate = (type, id, data, edge, edgeX, startFrame, otherEdgeX) => {
            const zone = trimZonePx(Math.abs(otherEdgeX - edgeX));
            if (edge === "left" && x >= edgeX + zone && x <= otherEdgeX - zone) {
                middleOwners.push({ data, x1: edgeX, x2: otherEdgeX });
            }
            const distance = Math.abs(x - edgeX);
            if (distance >= zone) return;
            candidates.push({
                type,
                id,
                data,
                edge,
                edgeX,
                startFrame,
                distance,
                selected: !!host._isSelected?.(type, id),
                x1: Math.min(edgeX, otherEdgeX),
                x2: Math.max(edgeX, otherEdgeX),
            });
        };

        if (descriptorFor(entry.type)?.itemsSource?.listField === "clips" && !entry.collapsed) {
            for (const clip of (host.activeScene.clips || [])) {
                if (!host._clipMatchesTrackEntry(clip, entry)) continue;
                const x1 = host._frameToX(clip.timeline_start_frame);
                const x2 = host._frameToX(clip.timeline_end_frame);
                addCandidate("clip", clip.clip_id, clip, "left", x1, clip.timeline_start_frame, x2);
                addCandidate("clip", clip.clip_id, clip, "right", x2, clip.timeline_start_frame, x1);
            }
        }

        if (descriptorFor(entry.type)?.itemsSource?.listField === "audio_tracks" && !entry.collapsed) {
            for (const track of (host.activeScene.audio_tracks || [])) {
                if ((track.lane_index || 0) !== entry.laneIndex) continue;
                const x1 = host._frameToX(track.timeline_start_frame);
                const x2 = host._frameToX(track.timeline_end_frame);
                addCandidate("audio", track.track_id, track, "left", x1, track.timeline_start_frame, x2);
                addCandidate("audio", track.track_id, track, "right", x2, track.timeline_start_frame, x1);
            }
        }

        if (entry.type === TRACK_TYPE.PROMPT && !entry.collapsed) {
            const sections = host.activeScene.prompt_sections || [];
            for (let i = 0; i < sections.length; i++) {
                const section = sections[i];
                const x1 = host._frameToX(section.start_frame);
                const x2 = host._frameToX(section.end_frame);
                if (!section.prompt_id) continue;
                addCandidate("prompt", String(section.prompt_id), section, "left", x1, section.start_frame, x2);
                addCandidate("prompt", String(section.prompt_id), section, "right", x2, section.start_frame, x1);
            }
        }

        if (entry.type === TRACK_TYPE.REFERENCE && !entry.collapsed) {
            for (const item of (host.activeScene.reference_items || [])) {
                if ((item.lane_index || 0) !== entry.laneIndex) continue;
                const bounds = referenceItemEffectiveBounds(item, host.totalFrames);
                const x1 = host._frameToX(bounds.start);
                const x2 = host._frameToX(bounds.end);
                addCandidate("reference", item.reference_item_id, item, "left", x1, item.start_frame || 0, x2);
                addCandidate("reference", item.reference_item_id, item, "right", x2, item.start_frame || 0, x1);
            }
        }

        if (middleOwners.length) {
            const reachable = candidates.filter((candidate) => middleOwners.every((owner) =>
                owner.data === candidate.data || (owner.x1 < candidate.x2 && owner.x2 > candidate.x1)));
            candidates.splice(0, candidates.length, ...reachable);
        }
        candidates.sort((left, right) => {
            if (left.distance !== right.distance) return left.distance - right.distance;
            const leftSideRank = x < left.edgeX
                ? (left.edge === "right" ? 0 : 1)
                : x > left.edgeX
                    ? (left.edge === "left" ? 0 : 1)
                    : (left.edge === "right" ? 0 : 1);
            const rightSideRank = x < right.edgeX
                ? (right.edge === "right" ? 0 : 1)
                : x > right.edgeX
                    ? (right.edge === "left" ? 0 : 1)
                    : (right.edge === "right" ? 0 : 1);
            if (leftSideRank !== rightSideRank) return leftSideRank - rightSideRank;
            if (left.selected !== right.selected) return left.selected ? -1 : 1;
            if (left.startFrame !== right.startFrame) return left.startFrame - right.startFrame;
            return String(left.id).localeCompare(String(right.id));
        });
        const hit = candidates[0];
        if (!hit) return null;
        return { type: hit.type, id: hit.id, data: hit.data, edge: hit.edge };
    }
