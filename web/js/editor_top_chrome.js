import { ASPECT_RATIO_PRESETS, MAX_SCENE_DURATION_FRAMES, getEditorSettings, renderCacheMaxBytes } from "./editor_settings.js";
import { formatElapsed, formatProgress } from "./editor_notifications.js";
import { keepFocusOnPointer, tierAccent } from "./editor_toast_view.js";
import { markRunsButton, toggleRunList } from "./run_list_popover.js";
import { runStatus } from "./run_status_view.js";
import { createGenerateControls } from "./generate_controls.js";
import {
    EDITOR_COLORS as COLORS,
    FONT,
    THEME,
    TYPE,
    chromeButtonCss,
    chromeDividerCss,
    chromeInputCss as themeChromeInputCss,
    chromeSelectCss as themeChromeSelectCss,
    setButtonVariant,
    statusPillCss,
} from "./editor_theme.js";

const BUTTON_OPTIONS = Object.freeze({
    primary: { variant: "primary", padding: "3px 9px", fontSize: `${TYPE.t11}px`, radius: "4px" },
    secondary: { variant: "secondary", padding: "3px 9px", fontSize: `${TYPE.t11}px`, radius: "4px" },
    tertiary: { variant: "tertiary", padding: "3px 8px", fontSize: `${TYPE.t11}px`, radius: "4px" },
    icon: { variant: "tertiary", padding: "2px 7px", fontSize: `${TYPE.t12}px`, radius: "4px" },
});

function labelCss({ marginLeft = "0", fontSize = `${TYPE.t10}px` } = {}) {
    return `
        color: ${THEME.fg2};
        font-family: ${FONT.sans};
        font-size: ${fontSize};
        margin-left: ${marginLeft};
        white-space: nowrap;
    `;
}

function topInputCss({ width = "auto", fontSize = `${TYPE.t11}px`, padding = "3px 6px", textAlign = "center" } = {}) {
    return `
        ${themeChromeInputCss({ padding, fontSize })}
        width: ${width};
        background: ${COLORS.panelRaised};
        text-align: ${textAlign};
        box-sizing: border-box;
    `;
}

function topSelectCss({ width = "auto", fontSize = `${TYPE.t10}px`, padding = "2px 5px", textAlign = "left" } = {}) {
    return `
        ${themeChromeSelectCss({ padding, fontSize })}
        width: ${width};
        background: ${COLORS.panelRaised};
        text-align: ${textAlign};
        box-sizing: border-box;
    `;
}

function applyTopButtonVariant(button, variant = "secondary", options = BUTTON_OPTIONS.secondary, extraCss = "") {
    if (!button) return button;
    setButtonVariant(button, variant, options);
    if (extraCss) {
        button.style.cssText += extraCss;
    }
    return button;
}

function makeButton(text, title = "", options = BUTTON_OPTIONS.secondary, extraCss = "") {
    const button = document.createElement("button");
    button.textContent = text;
    button.title = title;
    applyTopButtonVariant(button, options.variant || "secondary", options, extraCss);
    return button;
}

function makeToolButton(label, shortcut, tooltip, toggle) {
    const button = makeButton(
        label,
        shortcut ? `${tooltip} [${shortcut}]` : tooltip,
        BUTTON_OPTIONS.secondary,
        "white-space:nowrap;"
    );
    button.addEventListener("click", toggle);
    return button;
}

function makeDivider(height = 16) {
    const divider = document.createElement("span");
    divider.style.cssText = chromeDividerCss(height);
    return divider;
}

function makeInlineGroup(...children) {
    const group = document.createElement("span");
    group.style.cssText = "display:inline-flex;align-items:center;gap:4px;white-space:nowrap;flex:0 0 auto;";
    group.append(...children);
    return group;
}

function makeTextInput(title, cssText, apply, onEscape) {
    const input = document.createElement("input");
    input.type = "text";
    input.inputMode = "decimal";
    input.title = title;
    input.style.cssText = cssText;
    input.addEventListener("change", () => apply(input.value));
    input.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
            apply(input.value);
            event.preventDefault();
        } else if (event.key === "Escape") {
            onEscape?.();
        }
        event.stopPropagation();
    });
    return input;
}

function makeStepButtons(title, onStep) {
    const wrap = document.createElement("span");
    wrap.style.cssText = "display:inline-flex;flex-direction:column;gap:1px;flex:0 0 auto;";
    const makeStep = (direction, label) => {
        const button = makeButton(
            label,
            `${title} ${direction === "up" ? "up" : "down"}`,
            { ...BUTTON_OPTIONS.tertiary, padding: "0", fontSize: "8px", radius: "3px" },
            "width:13px;height:11px;min-width:13px;line-height:9px;display:inline-flex;align-items:center;justify-content:center;"
        );
        button.type = "button";
        button.addEventListener("click", (event) => {
            event.stopPropagation();
            onStep(direction);
        });
        return button;
    };
    wrap.append(makeStep("up", "\u25b2"), makeStep("down", "\u25bc"));
    return wrap;
}

function buildQueueBadges(widget, queue = widget._renderQueue) {
    const counts = { running: 0, pending: 0 };
    for (const job of Array.isArray(queue) ? queue : []) {
        const status = String(job?.status || "pending").trim().toLowerCase();
        if (status === "running") {
            counts.running += 1;
        } else if (status === "pending") {
            counts.pending += 1;
        }
    }

    if (widget.renderQueueActive === false) {
        return {
            badges: [{ text: "Inactive", state: "idle" }],
            counts,
        };
    }

    const badges = [];
    if (counts.running > 0) {
        badges.push({ text: `${counts.running} Running`, state: "running" });
    }
    if (counts.pending > 0) {
        badges.push({ text: `${counts.pending} Pending`, state: "pending" });
    }
    if (!badges.length) {
        badges.push({ text: "Idle", state: "idle" });
    }
    return { badges, counts };
}

function makeStatusPill({ text, state }) {
    const pill = document.createElement("span");
    pill.style.cssText = `${statusPillCss({ state, padding: "2px 7px" })}font-size:${TYPE.t10}px;line-height:1.35;`;

    const dot = document.createElement("span");
    dot.style.cssText = `
        width: 6px;
        height: 6px;
        border-radius: 999px;
        background: var(--sonder-status-color);
        flex: 0 0 auto;
    `;

    const label = document.createElement("span");
    label.textContent = text;
    pill.append(dot, label);
    return pill;
}

// Foreground-progress pill: one pill showing the page's run, else the latest
// export, import or repair. Coexists with — never replaces — the toolbar's
// Idle/Running/Pending queue pills. The run router (run_status_view.js) names its
// item. Once this page had a run it is a button that opens the Runs list, and it
// stays, reading "Runs", when nothing is going. The fullscreen overlay puts it in the editor's top bar, whose free space
// takes it at a steady width: in the toolbar it added a row or two at common
// widths, and the toolbar's groups go inert while a scene loads.
// While it shows progress its width follows the window, not its text; a narrow window
// keeps more for the scene picker. Idle, it is as wide as "Runs". It grows to the
// left, so Mount in Tab and Exit never move.
const FOREGROUND_PILL_WIDTH = "clamp(110px, 15vw, 190px)";

export function makeForegroundPill() {
    const pill = document.createElement("button");
    pill.type = "button";
    pill.dataset.sonderForegroundPill = "1";
    pill.style.cssText = `${statusPillCss({ state: "progress", padding: "2px 7px" })}appearance:none;font-size:${TYPE.t10}px;line-height:1.35;flex:0 0 auto;width:${FOREGROUND_PILL_WIDTH};box-sizing:border-box;margin-right:8px;display:none;`;
    keepFocusOnPointer(pill);
    pill.addEventListener("click", (event) => { if (pill._hasRuns && !(event.detail > 1)) toggleRunList(pill, { event }); });
    const dot = document.createElement("span");
    dot.style.cssText = `width:6px;height:6px;border-radius:999px;background:var(--sonder-status-color);flex:0 0 auto;`;
    const label = document.createElement("span");
    label.style.cssText = `overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`;
    pill.append(dot, label);
    pill._label = label;
    pill._dot = dot;
    return pill;
}

function updateForegroundPill(widget, { pill: item, idle, hasRuns }) {
    const pill = widget._foregroundPill;
    if (!pill) return;
    if (pill._clock) window.clearInterval(pill._clock);
    pill._clock = null;
    pill._hasRuns = hasRuns;
    if (!item && !idle) {
        pill.style.display = "none";
        return;
    }
    pill.tabIndex = hasRuns ? 0 : -1;
    pill.style.cursor = hasRuns ? "pointer" : "default";
    if (hasRuns) {
        pill.removeAttribute("aria-disabled");
        markRunsButton(pill);
    } else {
        pill.setAttribute("aria-disabled", "true");
        pill.removeAttribute("aria-haspopup");
        pill.removeAttribute("aria-expanded");
    }
    pill._dot.style.background = item ? "var(--sonder-status-color)" : tierAccent(idle.tier);
    pill.style.width = item ? FOREGROUND_PILL_WIDTH : "auto";
    pill.style.display = "inline-flex";
    const action = hasRuns ? "Click for the list of runs" : "";
    if (!item) {
        pill._label.textContent = "Runs";
        pill.title = `Last run: ${idle.title}\n${action}`;
        return;
    }
    const prog = formatProgress(item.progress);
    let text;
    if (item.verb) text = prog ? `${item.verb}: ${prog}` : `${item.verb}…`;
    else text = item.message || "Working…";
    const paint = () => {
        // A run's elapsed clock keeps moving through a long step with no new count.
        const shown = item.startedAt ? `${text} · ${formatElapsed(Date.now() - item.startedAt)}` : text;
        pill._label.textContent = shown;
        // The detail names what the progress belongs to (a Sonder App take's workflow).
        pill.title = [item.detail ? `${shown} — ${item.detail}` : shown, action].filter(Boolean).join("\n");
    };
    paint();
    pill._clock = item.startedAt ? window.setInterval(paint, 1000) : null;
}

export function wireForegroundPill(widget) {
    if (widget._foregroundPillUnsub) {
        widget._foregroundPillUnsub();
        widget._foregroundPillUnsub = null;
    }
    const unsubscribe = runStatus().subscribe((placed) => updateForegroundPill(widget, placed));
    widget._foregroundPillUnsub = () => {
        unsubscribe();
        const pill = widget._foregroundPill;
        if (pill?._clock) window.clearInterval(pill._clock);
        if (pill) pill._clock = null;
    };
}

export function buildEditorSceneBar(widget, { sceneBarHeight = 36 } = {}) {
    // Scene geometry + generation context/mask inputs. No longer a standalone bar \u2014
    // buildEditorToolbar assembles these groups into the single toolbar row (geometry
    // on the right under the viewport; ctx/mask inside the generation-window block).
    // Scene switching lives in the fullscreen breadcrumb identity zone.

    widget._durLabel = document.createElement("span");
    widget._durLabel.style.cssText = labelCss({});
    widget._durLabel.textContent = "Frames:";

    widget.durationInput = document.createElement("input");
    widget.durationInput.type = "number";
    widget.durationInput.min = 1;
    widget.durationInput.max = MAX_SCENE_DURATION_FRAMES;
    widget.durationInput.value = widget.totalFrames;
    widget.durationInput.style.cssText = topInputCss({ width: "55px", fontSize: `${TYPE.t11}px`, padding: "2px 4px" });
    // Parse, cap, snap and write live in the widget, which refuses a value
    // past the cap before anything changes.
    widget.durationInput.addEventListener("change", () => {
        widget._commitSceneDurationInput(widget.durationInput.value);
    });

    const ctxLabel = document.createElement("span");
    ctxLabel.style.cssText = labelCss({ marginLeft: "0" });
    ctxLabel.textContent = "Ctx:";

    const ctxInputStyle = topInputCss({ width: "40px", fontSize: `${TYPE.t10}px`, padding: "2px 3px", textAlign: "left" });
    const preCtxLabel = document.createElement("span");
    preCtxLabel.style.cssText = labelCss({ fontSize: "9px" });
    preCtxLabel.textContent = "Pre";
    widget._preContextInput = makeTextInput(
        "Frames to include before the selected generation range",
        ctxInputStyle,
        () => widget._updateContextFrameWidgets(),
        () => widget._refreshContextInputs()
    );

    const postCtxLabel = document.createElement("span");
    postCtxLabel.style.cssText = labelCss({ fontSize: "9px" });
    postCtxLabel.textContent = "Post";
    widget._postContextInput = makeTextInput(
        "Frames to include after the selected generation range",
        ctxInputStyle,
        () => widget._updateContextFrameWidgets(),
        () => widget._refreshContextInputs()
    );

    const maskLabel = document.createElement("span");
    maskLabel.style.cssText = labelCss({ marginLeft: "4px" });
    maskLabel.textContent = "Mask:";
    const maskPreLabel = document.createElement("span");
    maskPreLabel.style.cssText = labelCss({ fontSize: "9px" });
    maskPreLabel.textContent = "-";
    widget._maskPreOffsetInput = makeTextInput(
        "Extra pre-context frames excluded from denoise mask start",
        ctxInputStyle,
        () => widget._updateContextFrameWidgets(),
        () => widget._refreshContextInputs()
    );

    const maskPostLabel = document.createElement("span");
    maskPostLabel.style.cssText = labelCss({ fontSize: "9px" });
    maskPostLabel.textContent = "+";
    widget._maskPostOffsetInput = makeTextInput(
        "Extra post-context frames included in denoise mask end",
        ctxInputStyle,
        () => widget._updateContextFrameWidgets(),
        () => widget._refreshContextInputs()
    );

    const resLabel = document.createElement("span");
    resLabel.style.cssText = labelCss({ marginLeft: "6px" });
    resLabel.textContent = "Res:";
    const resolutionInputStyle = topInputCss({ width: "48px", fontSize: `${TYPE.t10}px`, padding: "2px 3px" });
    widget._resWInput = document.createElement("input");
    widget._resWInput.type = "number";
    widget._resWInput.min = 0;
    widget._resWInput.max = 4096;
    widget._resWInput.step = 8;
    widget._resWInput.placeholder = "W";
    widget._resWInput.style.cssText = resolutionInputStyle;
    widget._resWInput.addEventListener("change", () => widget._onResolutionChange("w"));

    const xLabel = document.createElement("span");
    xLabel.style.cssText = labelCss({ fontSize: "9px" });
    xLabel.textContent = "x";
    widget._resHInput = document.createElement("input");
    widget._resHInput.type = "number";
    widget._resHInput.min = 0;
    widget._resHInput.max = 4096;
    widget._resHInput.step = 8;
    widget._resHInput.placeholder = "H";
    widget._resHInput.style.cssText = resolutionInputStyle;
    widget._resHInput.addEventListener("change", () => widget._onResolutionChange("h"));
    // Non-blocking soft warning when the resolution exceeds the template's max-res
    // pixel budget; hover reveals the recommended ceiling. maxRes never clamps.
    widget._resMaxHint = document.createElement("span");
    widget._resMaxHint.textContent = "⚠";
    widget._resMaxHint.style.cssText = `font-size:10px; color:${COLORS.warningText}; cursor:help; margin-left:1px; display:none;`;

    widget._aspectRatioSelect = document.createElement("select");
    widget._aspectRatioSelect.style.cssText = topSelectCss({ width: "48px", fontSize: "9px", padding: "1px 4px" });
    for (const preset of ASPECT_RATIO_PRESETS) {
        const option = document.createElement("option");
        option.value = widget._aspectRatioOptionValue(preset.a, preset.b);
        option.textContent = preset.label;
        widget._aspectRatioSelect.appendChild(option);
    }
    widget._aspectRatioSelect.addEventListener("change", () => {
        widget._markResolutionSelectionPinned?.();
        widget._resetFreeAspectTierDraft();
        widget._updateResolutionInputMode();
        widget._recalculateResolution();
    });

    widget._resTierSelect = document.createElement("select");
    widget._resTierSelect.style.cssText = topSelectCss({ width: "92px", fontSize: "9px", padding: "1px 4px" });
    widget._resTierSelect.addEventListener("change", () => {
        widget._markResolutionSelectionPinned?.();
        widget._resetFreeAspectTierDraft();
        widget._recalculateResolution();
    });

    widget._templateSelect = document.createElement("select");
    widget._templateSelect.style.cssText = topSelectCss({ width: "112px", fontSize: "9px", padding: "1px 4px" });
    widget._templateSelect.addEventListener("change", () => widget._handleTemplateSelectionChange());
    widget._rebuildTemplateOptions();
    widget._rebuildResolutionTierOptions();
    widget._applyTemplateConstraintMetadata();
    widget._updateResolutionInputMode();

    const modelLabel = document.createElement("span");
    modelLabel.style.cssText = labelCss({ marginLeft: "6px" });
    modelLabel.textContent = "Model:";
    const channelsLabel = document.createElement("span");
    channelsLabel.style.cssText = labelCss({ marginLeft: "6px" });
    channelsLabel.textContent = "Channels:";
    widget._templateSelect.setAttribute("aria-label", "Model template");
    widget._channelTemplateBtn = document.createElement("button");
    widget._channelTemplateBtn.type = "button";
    widget._channelTemplateBtn.setAttribute("aria-haspopup", "menu");
    // A button needs one extra padding pixel per side to match the native select.
    widget._channelTemplateBtn.style.cssText = `${topSelectCss({ width: "150px", fontSize: "9px", padding: "2px 4px" })} display:inline-flex; align-items:center; gap:4px; line-height:${TYPE.t11}px; white-space:nowrap;`;
    widget._channelTemplateLabel = document.createElement("span");
    widget._channelTemplateLabel.style.cssText = "flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; text-align:left;";
    const channelMenuArrow = document.createElement("span");
    channelMenuArrow.textContent = "▾";
    channelMenuArrow.setAttribute("aria-hidden", "true");
    widget._channelTemplateBtn.append(widget._channelTemplateLabel, channelMenuArrow);
    // Capture before the menu's outside-mousedown dismissal, so a second
    // pointer click toggles closed instead of reopening the just-closed menu.
    let channelMenuWasOpen = false;
    widget._channelTemplateBtn.addEventListener("pointerdown", () => {
        channelMenuWasOpen = widget._contextMenuEl?.isConnected
            && widget._channelTemplateMenuAnchor === widget._channelTemplateBtn;
    });
    widget._channelTemplateBtn.addEventListener("click", (event) => {
        if (event.detail > 0 && channelMenuWasOpen) widget._hideContextMenu();
        else widget._openChannelTemplateMenu(event.currentTarget);
        channelMenuWasOpen = false;
    });
    const templatesGroup = makeInlineGroup(modelLabel, widget._templateSelect, channelsLabel, widget._channelTemplateBtn);

    const fpsLabel = document.createElement("span");
    fpsLabel.style.cssText = labelCss({ marginLeft: "6px" });
    fpsLabel.textContent = "FPS:";
    widget._fpsInput = document.createElement("input");
    widget._fpsInput.type = "number";
    widget._fpsInput.min = 0;
    widget._fpsInput.max = 120;
    widget._fpsInput.step = 0.001;
    widget._fpsInput.placeholder = String(widget.fps);
    widget._fpsInput.style.cssText = topInputCss({ width: "42px", fontSize: `${TYPE.t10}px`, padding: "2px 3px" });
    widget._fpsInput.addEventListener("change", () => {
        const template = widget._getActiveTemplate();
        const rawValue = parseFloat(widget._fpsInput.value) || 0;
        const value = widget._snapSceneFpsToTemplate(rawValue, template);
        widget._fpsInput.value = value || "";
        if (widget.activeScene) {
            widget._updateSceneFps(value);
        }
    });
    // fps is a HARD allow-list: constrained templates swap this number input for a
    // discrete <select> (single value = effectively locked). `free` keeps the input.
    widget._fpsSelect = document.createElement("select");
    widget._fpsSelect.title = "Model frame rate (set by the active template)";
    widget._fpsSelect.style.cssText = `${topSelectCss({ width: "60px", fontSize: "9px", padding: "1px 4px" })} display:none;`;
    widget._fpsSelect.addEventListener("change", () => widget._onTemplateFpsSelected());

    // Context + Mask sub-group — placed inside the generation-window block by the toolbar.
    widget._ctxMaskGroup = document.createElement("div");
    widget._ctxMaskGroup.style.cssText = "display:flex; align-items:center; gap:4px; row-gap:3px; flex-wrap:wrap; min-width:0; max-width:100%; flex:0 1 auto;";
    widget._ctxMaskGroup.append(
        ctxLabel,
        makeInlineGroup(preCtxLabel, widget._preContextInput, makeStepButtons("Pre context", (direction) => widget._stepContextFrameInput("pre", direction))),
        makeInlineGroup(postCtxLabel, widget._postContextInput, makeStepButtons("Post context", (direction) => widget._stepContextFrameInput("post", direction))),
        maskLabel,
        makeInlineGroup(maskPreLabel, widget._maskPreOffsetInput, makeStepButtons("Mask pre offset", (direction) => widget._stepContextFrameInput("maskPre", direction))),
        makeInlineGroup(maskPostLabel, widget._maskPostOffsetInput, makeStepButtons("Mask post offset", (direction) => widget._stepContextFrameInput("maskPost", direction)))
    );

    // Scene geometry group — placed on the right of the toolbar row (under the viewport).
    widget._sceneGeometryGroup = document.createElement("div");
    // Grow into spare width so the pair can join geometry on wide displays;
    // preserve the existing shrink basis and right-align unequal wrapped rows.
    widget._sceneGeometryGroup.style.cssText = "display:flex; align-items:center; align-content:flex-start; justify-content:flex-end; gap:6px; row-gap:4px; flex-wrap:wrap-reverse; min-width:0; max-width:100%; flex:1 0.5 720px; margin-bottom:3px;";
    widget._sceneGeometryGroup.append(
        makeInlineGroup(widget._durLabel, widget.durationInput),
        makeInlineGroup(resLabel, widget._resWInput, xLabel, widget._resHInput, widget._resMaxHint),
        widget._aspectRatioSelect, widget._resTierSelect,
        makeInlineGroup(fpsLabel, widget._fpsInput, widget._fpsSelect),
        // Last so wrap-reverse lifts the entire templates pair above geometry.
        templatesGroup
    );
}

// Below this width (unscaled CSS px) the four groups no longer fit side by
// side: their items overlapped at a 600 px Sonder App window. The toolbar then
// stacks them on rows: history and utilities share the first, the tools and
// the scene geometry take a full row each. It goes back above the second
// width, so a width near the threshold never flips back and forth.
export const TOOLBAR_NARROW_BELOW = 760;
export const TOOLBAR_WIDE_ABOVE = 800;

export function toolbarNarrowNext(narrow, width) {
    if (!(width > 0)) return narrow;
    return narrow ? width <= TOOLBAR_WIDE_ABOVE : width < TOOLBAR_NARROW_BELOW;
}

export function applyNarrowToolbar(parts, narrow) {
    const { toolbar, history, tools, geometry, utils, dividers } = parts;
    // The wide layout's own values, read before the first narrow write: the
    // geometry group's basis comes from its `flex` shorthand (720px), and
    // clearing the longhand would leave `auto`.
    const wide = parts.wide || (parts.wide = {
        toolsBasis: tools.style.flexBasis, geometryBasis: geometry.style.flexBasis,
        geometryMargin: geometry.style.marginLeft, utilsMargin: utils.style.marginLeft,
    });
    toolbar.style.flexWrap = narrow ? "wrap" : "nowrap";
    history.style.order = narrow ? "0" : "";
    utils.style.order = narrow ? "1" : "";
    utils.style.marginLeft = narrow ? "auto" : wide.utilsMargin;
    tools.style.order = narrow ? "2" : "";
    tools.style.flexBasis = narrow ? "100%" : wide.toolsBasis;
    geometry.style.order = narrow ? "3" : "";
    geometry.style.flexBasis = narrow ? "100%" : wide.geometryBasis;
    geometry.style.marginLeft = narrow ? "0" : wide.geometryMargin;
    for (const divider of dividers) divider.style.display = narrow ? "none" : "";
}

// Shared by every host: the toolbar is the same in fullscreen, mounted and the
// Sonder App, so the narrow layout follows the width wherever it is.
function watchNarrowToolbar(widget, parts) {
    if (typeof ResizeObserver !== "function") return;
    let narrow = false;
    const check = () => {
        const scale = Number(widget._scaleToolbar) > 0 ? Number(widget._scaleToolbar) : 1;
        // The wrapper's width is the space the scaled toolbar has; unscale it.
        const next = toolbarNarrowNext(narrow, widget._toolbarWrap.clientWidth / scale);
        if (next === narrow) return;
        narrow = next;
        applyNarrowToolbar(parts, narrow);
        // The rows changed the toolbar's height: reserve it again, and in
        // fullscreen refit and redraw the timeline under it (as a window resize does).
        if (widget.isFullscreen) {
            widget._recalcFullscreenHeights?.();
            widget._renderTimeline?.();
        } else widget._reserveToolbarHeight?.();
    };
    widget._toolbarResizeObserver?.disconnect();
    widget._toolbarResizeObserver = new ResizeObserver(check);
    widget._toolbarResizeObserver.observe(widget._toolbarWrap);
}

export function buildEditorToolbar(widget) {
    const toolbar = document.createElement("div");
    // The toolbar is `flex-wrap: nowrap`: it holds four group children (history, tools, geometry,
    // utilities) that always stay side-by-side; each wraps its OWN items internally (wrap-reverse).
    // No align-items (default stretch) so every group fills the toolbar height: the one-row end
    // groups (history, utilities) then center their buttons vertically (their own align-items:center),
    // while the geometry group pins its row to the floor via align-content:flex-start (with
    // wrap-reverse, cross-start = bottom).
    toolbar.style.cssText = `
        display: flex;
        gap: 3px;
        flex-wrap: nowrap;
        row-gap: 4px;
        min-width: 0;
        padding: 4px 7px;
        background: ${THEME.bg1};
        border-bottom: 1px solid ${THEME.line2};
        font-size: ${TYPE.t10}px;
        min-height: 28px;
        box-sizing: border-box;
    `;

    widget._toolBtnSnap = makeToolButton("\u229e Snap", "S", "Toggle snapping", () => {
        widget._setSnappingEnabled(!widget.snappingEnabled);
    });

    widget._toolBtnRazor = makeToolButton("\u2702 Cut", "C", "Toggle razor/cut mode", () => {
        widget._setRazorMode(!widget._razorMode);
    });

    // SELECTION-ONLY, deliberately. The button used to fall back to whatever sat
    // under the playhead when nothing was selected, which made it a second,
    // differently-behaved razor: it silently ignored prompt sections, could
    // never reach a Reference item, and cut something the author had not named.
    // Nothing selected now says so. The button is NOT greyed -- no top-chrome
    // button is, and `setButtonDisabled` has no callers in this file.
    //
    // The playhead-crossing test is deliberately NOT applied here. `_planItemSplit`
    // already refuses an item the frame falls outside and the runner names it, so
    // filtering it out here would go back to splitting the ones that cross and
    // saying nothing about the rest -- which is the silence this landing removes.
    // The type filter stays: a guide or a global-prompt row is not a split target
    // under any reading, and naming it every time would be noise, not disclosure.
    const cutHereBtn = makeToolButton("\u2307 Split Here", "", "Split the selection at the playhead", async () => {
        // A prompt section and a Reference item are both source-less half-open
        // scopes selected through this same `selectedItems` path, and both divide
        // the same way, so both belong here. Prompt was missing outright: the
        // razor has always cut prompt sections and this button never could.
        const selectedTargets = (widget.selectedItems || [])
            .filter((item) => item && (item.type === "clip" || item.type === "audio"
                || item.type === "reference" || item.type === "prompt"));
        await widget._splitItemsAtFrame(selectedTargets, widget.playhead);
    });
    cutHereBtn.title = "Split the selected clips, audio, prompt sections or Reference items at the current playhead position";

    const frameLabel = document.createElement("span");
    frameLabel.style.cssText = labelCss({ marginLeft: "2px", fontSize: "9px" });
    frameLabel.textContent = "F";
    const frameInputCss = `${topInputCss({ width: "44px", fontSize: `${TYPE.t10}px`, padding: "2px 4px", textAlign: "left" })}min-width:0;`;
    widget._playheadFrameInput = makeTextInput(
        "Playhead frame",
        frameInputCss,
        (value) => {
            const parsed = widget._parsePositionInput(value);
            if (!Number.isFinite(parsed)) {
                widget._refreshPlayheadInput({ force: true });
                return;
            }
            const maxFrame = Math.max(0, widget.activeScene?.duration_frames || widget.totalFrames);
            widget._setPlayhead(Math.max(0, Math.min(maxFrame, Math.round(parsed))), "frame-input");
            if (widget.isPlaying) widget._stopPlayback();
            widget._ensureFrameVisible(widget.playhead, { center: true });
            widget._renderTimeline();
            widget._renderViewportFrame();
            widget._updateToolbar();
            widget._refreshPlayheadInput({ force: true });
        },
        () => widget._refreshPlayheadInput()
    );

    const inLabel = document.createElement("span");
    inLabel.style.cssText = labelCss({ marginLeft: "2px", fontSize: "9px" });
    inLabel.textContent = "In";
    const outLabel = document.createElement("span");
    outLabel.style.cssText = labelCss({ fontSize: "9px" });
    outLabel.textContent = "Out";
    const selectionInputCss = `${topInputCss({ width: "44px", fontSize: `${TYPE.t10}px`, padding: "2px 4px", textAlign: "left" })}min-width:0;`;
    widget._selectionStartInput = makeTextInput(
        "Selection in-point",
        selectionInputCss,
        (value) => {
            const frame = widget._parsePositionInput(value);
            if (Number.isFinite(frame)) {
                widget._commitManualSelectionEndpoint("start", frame);
                widget._refreshSelectionInputs({ force: true });
            } else {
                widget._refreshSelectionInputs({ force: true });
            }
        },
        () => widget._refreshSelectionInputs()
    );
    widget._selectionEndInput = makeTextInput(
        "Selection out-point",
        selectionInputCss,
        (value) => {
            const frame = widget._parsePositionInput(value);
            if (Number.isFinite(frame)) {
                widget._commitManualSelectionEndpoint("end", frame);
                widget._refreshSelectionInputs({ force: true });
            } else {
                widget._refreshSelectionInputs({ force: true });
            }
        },
        () => widget._refreshSelectionInputs()
    );

    const clearSelBtn = makeToolButton("\u2715", "X", "Clear selection", () => widget._clearTimelineSelection());
    clearSelBtn.style.padding = "2px 5px";
    clearSelBtn.style.fontSize = "9px";

    const fitBtn = makeToolButton("\u229e Fit", "F", "Fit timeline to view", () => widget._fitToView());
    widget._toolBtnTimecode = makeToolButton("TC", "T", "Toggle timecode/frame display", () => widget._toggleTimecodeMode());

    const undoBtn = makeButton("\u21a9", "Undo (Ctrl+Z)", BUTTON_OPTIONS.icon);
    undoBtn.style.fontSize = `${TYPE.t14}px`;
    undoBtn.addEventListener("click", () => widget._undo());

    const redoBtn = makeButton("\u21aa", "Redo (Ctrl+Y)", BUTTON_OPTIONS.icon);
    redoBtn.style.fontSize = `${TYPE.t14}px`;
    redoBtn.addEventListener("click", () => widget._redo());

    const helpBtn = makeButton("?", "Keyboard Shortcuts", { ...BUTTON_OPTIONS.tertiary, radius: "999px" });
    helpBtn.addEventListener("click", () => widget._showShortcutOverlay());

    const settingsBtn = makeButton("\u2699", "Editor Settings", { ...BUTTON_OPTIONS.tertiary, radius: "999px", fontSize: `${TYPE.t12}px` }, "margin-left:4px;");
    settingsBtn.addEventListener("click", () => widget._showSettingsPanel());

    // Sonder App Launcher, shown while Settings → Sonder App → "Show Launcher
    // Button In The Editor" is on (syncLauncherButton). Same in every mode.
    widget._launcherBtn = makeButton("", "Open the Sonder App Launcher", { ...BUTTON_OPTIONS.tertiary, radius: "999px" },
        "display:inline-flex; align-items:center; justify-content:center;");
    // Feather "grid": stroke:currentColor follows the tertiary button colour.
    widget._launcherBtn.innerHTML = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false" style="display:block;"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>`;
    widget._launcherBtn.setAttribute("aria-label", "Open the Sonder App Launcher");
    widget._launcherBtn.dataset.sonderLauncherButton = "true";
    widget._launcherBtn.addEventListener("click", () => widget._openSonderLauncher?.());

    widget._bookmarkBtn = makeButton("", "Saved Selections", BUTTON_OPTIONS.tertiary, "position:relative; display:inline-flex; align-items:center; justify-content:center;");
    // Simple outline bookmark (Feather "bookmark"); stroke:currentColor inherits the
    // tertiary button color + hover, replacing the filled white/red \ud83d\udd16 emoji.
    widget._bookmarkBtn.innerHTML = `<svg width="11" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false" style="display:block;"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`;
    widget._bookmarkBtn.addEventListener("click", (event) => widget._toggleSavedSelectionsDropdown(event));

    widget._queueBtn = makeButton("+ Queue", "Add current selection to render queue", BUTTON_OPTIONS.primary, "white-space:nowrap;");
    widget._queueBtn.addEventListener("click", () => widget._addToRenderQueue());

    widget._batchQueueBtn = makeButton("+ Batch (1)", "Add the current selection to the render queue as chunked jobs", BUTTON_OPTIONS.primary, "white-space:nowrap;");
    widget._batchQueueBtn.addEventListener("click", () => widget._addBatchToRenderQueue());

    widget._queueStatusWrap = document.createElement("div");
    widget._queueStatusWrap.style.cssText = `
        display: flex;
        align-items: center;
        gap: 4px;
        margin-left: 4px;
        min-width: 0;
        white-space: nowrap;
    `;
    widget._queueStatusWrap.title = "Queue status";

    widget._foregroundPill = makeForegroundPill();

    widget._exportBtn = makeButton("Export", "Export the current scene timeline", BUTTON_OPTIONS.primary, "white-space:nowrap;");
    widget._exportBtn.addEventListener("click", () => widget._showExportPanel());

    // Only a host that runs the workflow itself (Sonder App) brings Generate;
    // the canvas modes use ComfyUI's own Run.
    widget._generateControls?.destroy?.();
    widget._generateControls = widget._generationHost
        ? createGenerateControls({
            host: widget._generationHost,
            makeButton,
            setVariant: (button, variant) => applyTopButtonVariant(
                button, variant, BUTTON_OPTIONS[variant] || BUTTON_OPTIONS.secondary, "white-space:nowrap;"),
            makeStepButtons,
            buttonOptions: BUTTON_OPTIONS,
            renderCacheMaxBytes: () => renderCacheMaxBytes(widget._settings || getEditorSettings()),
            // Run receipts word frames as the queue panel does.
            timecodeMode: () => (widget._settings || getEditorSettings())?.timelineBehavior?.timecodeMode || "frames",
            scene: () => (widget.activeScene ? { id: widget.activeScene.scene_id, name: widget.activeScene.name } : null),
        })
        : null;

    widget._toolBtnAnimatic = makeToolButton("\ud83d\udc41 Anim", "A", "Toggle animatic mode (hide all video)", () => {
        widget._toggleAnimatic();
    });

    const zoomOut = makeButton("\u2212", "Zoom out [-]", BUTTON_OPTIONS.icon);
    zoomOut.style.fontSize = `${TYPE.t14}px`;
    zoomOut.addEventListener("click", () => widget._zoom(-1));

    const zoomIn = makeButton("+", "Zoom in [+]", BUTTON_OPTIONS.icon);
    zoomIn.style.fontSize = `${TYPE.t14}px`;
    zoomIn.addEventListener("click", () => widget._zoom(1));

    // \u2500\u2500 Generation-window block: the one contained/tinted group \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    const navSelDivider = document.createElement("span");
    navSelDivider.style.cssText = `width:1px; align-self:stretch; background:${THEME.line2}; margin:0 2px;`;
    const genLabel = document.createElement("span");
    genLabel.style.cssText = `font-size:9px; font-weight:${TYPE.fwBold}; letter-spacing:0.09em; text-transform:uppercase; color:${THEME.accentHi}; margin-right:3px; white-space:nowrap;`;
    genLabel.textContent = "Gen";
    widget._genReadout = document.createElement("span");
    widget._genReadout.style.cssText = `font-size:9px; color:${THEME.accentHi}; white-space:nowrap; border-left:1px solid ${THEME.accentLo}; padding-left:7px; margin-left:3px; min-width:64px; box-sizing:border-box;`;
    // Non-blocking soft-duration warning: shown when the selection length falls
    // outside the active template's recommended band; hover reveals the range.
    widget._genDurationHint = document.createElement("span");
    widget._genDurationHint.textContent = "⚠";
    widget._genDurationHint.style.cssText = `font-size:10px; color:${COLORS.warningText}; cursor:help; margin-left:1px; display:none;`;
    widget._genWindowGroup = document.createElement("div");
    widget._genWindowGroup.style.cssText = `display:flex; align-items:center; gap:4px 5px; flex-wrap:wrap; min-width:0; max-width:100%; flex:0 1 auto; box-sizing:border-box; border:1px solid ${THEME.accentLo}; border-radius:7px; padding:3px 9px;`;
    widget._genWindowGroup.append(
        genLabel,
        makeInlineGroup(frameLabel, widget._playheadFrameInput),
        navSelDivider,
        makeInlineGroup(inLabel, widget._selectionStartInput, makeStepButtons("Selection in-point", (direction) => widget._stepSelectionInput("start", direction))),
        makeInlineGroup(outLabel, widget._selectionEndInput, makeStepButtons("Selection out-point", (direction) => widget._stepSelectionInput("end", direction))),
        clearSelBtn, widget._bookmarkBtn,
        widget._ctxMaskGroup, widget._genReadout, widget._genDurationHint
    );

    // Four side-by-side flex groups (the toolbar container is nowrap, so they never stack):
    // history, generation/timeline tools, scene geometry, and utilities. Each group wraps its
    // OWN items upward (flex-wrap:wrap-reverse) — keeping undo/redo and help/settings in their
    // own groups means the big tools group wraps above ITSELF (above the Generation Window)
    // rather than above the undo icons. margin-left:auto on the geometry group pins it +
    // utilities to the right edge; the spare width lands between the tools and geometry groups.
    const makeToolbarGroup = (justify, fixed = false) => {
        const group = document.createElement("div");
        // `fixed` groups (history, utilities) never shrink or wrap — their two buttons stay on one
        // line, bottom-aligned with the primary row. Tools/geometry shrink and wrap upward as needed.
        group.style.cssText = `display:flex; align-items:center; gap:3px; row-gap:4px; flex-wrap:${fixed ? "nowrap" : "wrap-reverse"}; min-width:0; flex:${fixed ? "0 0 auto" : "0 1 auto"}; justify-content:${justify};`;
        return group;
    };
    // Full-height divider that marks a TOP-LEVEL group boundary (align-self:stretch spans every
    // wrapped row), vs the 16px makeDivider() ticks used between sub-clusters inside a group.
    const makeGroupDivider = () => {
        const d = document.createElement("span");
        d.style.cssText = `width:1px; align-self:stretch; background:${THEME.line2}; margin:0 4px; flex:0 0 auto;`;
        return d;
    };
    // Atomic sub-cluster of related tool buttons inside toolbarToolsGroup. flex:0 0 auto +
    // nowrap makes the whole cluster a single flex item, so a wrap moves the related group up
    // together instead of orphaning one button. The leading makeDivider() travels with the
    // cluster, so the separator wraps alongside its group rather than stranding at a line edge.
    const makeToolCluster = (...children) => {
        const cluster = document.createElement("div");
        cluster.style.cssText = "display:flex; align-items:center; gap:3px; flex-wrap:nowrap; flex:0 0 auto;";
        cluster.append(makeDivider(), ...children);
        return cluster;
    };

    const toolbarHistoryGroup = makeToolbarGroup("flex-start", true);
    toolbarHistoryGroup.append(undoBtn, redoBtn);

    const toolbarToolsGroup = makeToolbarGroup("flex-start");
    toolbarToolsGroup.style.flex = "0 1.25 auto";
    toolbarToolsGroup.append(
        widget._genWindowGroup,
        makeToolCluster(widget._toolBtnSnap, widget._toolBtnRazor, cutHereBtn),
        makeToolCluster(fitBtn, widget._toolBtnTimecode, widget._toolBtnAnimatic, zoomOut, zoomIn),
        makeToolCluster(
            ...(widget._generateControls ? [widget._generateControls.element] : []),
            widget._queueBtn, widget._batchQueueBtn, widget._queueStatusWrap, widget._exportBtn
        )
    );

    // Scene geometry is its own group, pushed to the right edge (with utilities) via margin-left:auto.
    widget._sceneGeometryGroup.style.marginLeft = "auto";

    const toolbarUtilsGroup = makeToolbarGroup("flex-end", true);
    toolbarUtilsGroup.append(widget._launcherBtn, helpBtn, settingsBtn);

    // Group boundaries: history │ tools  …gap…  geometry │ utilities. The tools↔geometry boundary
    // is the margin-left:auto gap (a stronger separator than a line), so no divider is placed there.
    const historyDivider = makeGroupDivider(), utilsDivider = makeGroupDivider();
    toolbar.append(
        toolbarHistoryGroup, historyDivider,
        toolbarToolsGroup,
        widget._sceneGeometryGroup, utilsDivider,
        toolbarUtilsGroup
    );

    widget._toolbar = toolbar;
    // The groups that act on the scene: inert while the editor's first scene read
    // is still to come. The utilities (Launcher, help, settings) stay live.
    widget._toolbarSceneGroups = [toolbarHistoryGroup, toolbarToolsGroup, widget._sceneGeometryGroup];
    // Wrapper so UI scaling (transform:scale) can reserve real layout height via the
    // wrapper's explicit height — pushing the timeline down instead of overlapping it
    // (transform/zoom are visual-only and reserve no flow space on their own).
    widget._toolbarWrap = document.createElement("div");
    // overflow MUST stay visible: at toolbar scale < 100% the scaled toolbar gets
    // width:100/st% (wider than the wrap), which makes overflow-x:auto spawn a spurious
    // horizontal scrollbar that clips the bottom row under overflow-y:hidden. The
    // container clips the blast radius, and flex-wrap (not scroll) handles genuine width.
    widget._toolbarWrap.style.cssText = "width:100%; overflow:visible; box-sizing:border-box; flex-shrink:0;";
    widget._toolbarWrap.appendChild(toolbar);
    widget.container.appendChild(widget._toolbarWrap);
    watchNarrowToolbar(widget, {
        toolbar, history: toolbarHistoryGroup, tools: toolbarToolsGroup,
        geometry: widget._sceneGeometryGroup, utils: toolbarUtilsGroup, dividers: [historyDivider, utilsDivider],
    });
    wireForegroundPill(widget);
    syncLauncherButton(widget);
    updateEditorToolbar(widget);
    return toolbar;
}

export function syncLauncherButton(widget) {
    if (!widget?._launcherBtn) return;
    widget._launcherBtn.style.display = widget._settings?.sdk?.showLauncherButton ? "inline-flex" : "none";
}

export function queueChromeBadges(widget, queue = widget._renderQueue) {
    return buildQueueBadges(widget, queue);
}

export function updateQueueChromeStatus(widget) {
    if (!widget._queueStatusWrap) return;
    widget._queueStatusWrap.innerHTML = "";

    const label = document.createElement("span");
    label.textContent = "Queue";
    label.style.cssText = `
        color: ${THEME.fg2};
        font-size: ${TYPE.t10}px;
        font-weight: ${TYPE.fwBold};
        letter-spacing: 0.02em;
    `;
    widget._queueStatusWrap.appendChild(label);

    const { badges, counts } = buildQueueBadges(widget);
    for (const badge of badges) {
        widget._queueStatusWrap.appendChild(makeStatusPill(badge));
    }

    const titleParts = [];
    if (counts.running > 0) titleParts.push(`${counts.running} running`);
    if (counts.pending > 0) titleParts.push(`${counts.pending} pending`);
    if (widget.renderQueueActive === false) {
        widget._queueStatusWrap.title = titleParts.length
            ? `Queue inactive: ${titleParts.join(", ")}`
            : "Queue inactive";
    } else {
        widget._queueStatusWrap.title = titleParts.length ? `Queue: ${titleParts.join(", ")}` : "Queue: idle";
    }
}

export function refreshChannelTemplateControl(widget) {
    const button = widget._channelTemplateBtn;
    if (!button) return;
    const template = widget._channelTemplate();
    widget._channelTemplateLabel.textContent = template.name;
    button.title = `${template.name} — project-wide channels: ${template.channels.map((channel) => channel.key).join(", ")}`;
    button.setAttribute("aria-label", `Channel template: ${template.name} (project-wide)`);
    button.dataset.sonderChannelTemplate = template.id;
}

export function updateEditorToolbar(widget) {
    refreshChannelTemplateControl(widget);
    if (!widget._toolBtnSnap) return;

    applyTopButtonVariant(widget._toolBtnSnap, widget.snappingEnabled ? "primary" : "secondary", BUTTON_OPTIONS.secondary, "white-space:nowrap;");
    applyTopButtonVariant(widget._toolBtnRazor, widget._razorMode ? "primary" : "secondary", BUTTON_OPTIONS.secondary, "white-space:nowrap;");
    if (widget._toolBtnTimecode) {
        applyTopButtonVariant(widget._toolBtnTimecode, widget._timecodeMode === "timecode" ? "primary" : "secondary", BUTTON_OPTIONS.secondary, "white-space:nowrap;");
    }

    widget._refreshSelectionInputs();

    if (widget._toolBtnAnimatic) {
        applyTopButtonVariant(widget._toolBtnAnimatic, widget._animaticMode ? "primary" : "secondary", BUTTON_OPTIONS.secondary, "white-space:nowrap;");
    }
    widget._updateBatchButtonLabel();
    const draft = widget._selectionDraftAnchor;
    const draftPrompt = draft
        ? `Choose ${draft.edge === "start" ? "Out" : "In"} to complete the selection`
        : "";
    if (widget._queueBtn) {
        widget._queueBtn.disabled = !!draft;
        widget._queueBtn.title = draftPrompt || "Add current selection to render queue";
    }
    if (widget._batchQueueBtn) {
        widget._batchQueueBtn.disabled = !!draft;
        if (draft) widget._batchQueueBtn.title = draftPrompt;
    }
    updateQueueChromeStatus(widget);
}
