// The viewport's panes: a grid of up to four, each showing the Composite, the
// Guides, a Driver lane or an output View. Owns the grid, the pane count
// (1–4) and arrangement (Grid / Row / Column) segments in the viewport header,
// and each pane's chrome: its source
// button and picker, status chip, Hold/Release, Run/Cancel, item picker, fit,
// Inspect (the gallery's overlay, through the host) and sound, and for a video
// or audio output its Link to the editor clock. A sampling-preview View
// (Phase 4) shows its node's newest preview with its step, and offers only Fit,
// Inspect and zoom/pan. A text output (Plan A Phase 3) shows in a text box with
// Wrap and Copy instead of Fit, Link and sound. The coordinator (views_coordinator.js)
// owns state; the widget owns the Composite canvas and is told where it goes
// (`placeComposite`).
import {
    ARRANGEMENTS, ARRANGEMENT_TITLES, PANE_COUNT_TITLES, effectiveArrangement, entryPlayer, paneCount, paneGrid, pickerSections, viewLabel,
} from "./views_model.js";
import { inspectableKind, inspectKind } from "./view_inspect_items.js";
import { openPanePicker } from "./view_pane_picker.js";
import { mountOutputMedia, messageEl } from "./output_pane_media.js";
import { mountSamplingMedia } from "./sampling_pane_media.js";
import { mountDriverPainter, mountGuidesPainter } from "./editor_source_followers.js";
import { fileKey } from "./output_media_cache.js";
import { EDITOR_COLORS as COLORS, FONT, RADIUS, SPACE, THEME, TYPE, segmentCss, setButtonDisabled, setButtonVariant } from "./editor_theme.js";
import { PRIORITY as KEY_PRIORITY, register as registerKeyboardConsumer } from "./keyboard_ownership.js";

const ZOOM_SAVE_MS = 300;
const INSPECT_TITLE = "Open in the inspect overlay. Compare it there with another pane of the same kind";
const make = (tag, text, css = "") => {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    if (css) el.style.cssText = css;
    return el;
};

function button(text, title, variant = "secondary") {
    const el = make("button", text);
    el.type = "button";
    el.title = title;
    setButtonVariant(el, variant, { padding: `1px ${SPACE.s2}px`, fontSize: `${TYPE.t11}px` });
    el.style.whiteSpace = "nowrap";
    return el;
}

// The arrangement icons, 12 px, drawn like the arrangement: Grid as its
// three-pane shape (a plain 2×2 is the Sonder App Launcher's icon).
const ARRANGEMENT_ICONS = {
    grid: '<rect x="1" y="1" width="10" height="10" rx="1"/><path d="M7.5 1v10M7.5 6H11"/>',
    row: '<rect x="1" y="1" width="10" height="10" rx="1"/><path d="M4.33 1v10M7.67 1v10"/>',
    column: '<rect x="1" y="1" width="10" height="10" rx="1"/><path d="M1 4.33h10M1 7.67h10"/>',
};
const iconSvg = paths => '<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.2" '
    + `aria-hidden="true" focusable="false" style="display:block;">${paths}</svg>`;

function focusVisible(el) {
    try { return typeof el.matches !== "function" || el.matches(":focus-visible"); } catch { return true; }
}

export function sourceLabel(model, { driverLabel = index => `Driver ${index + 1}` } = {}) {
    const source = model.source;
    if (source.kind === "composite") return "Composite";
    if (source.kind === "guides") return "Guides";
    if (source.kind === "driver") return driverLabel(source.index);
    return viewLabel(model.view);
}

// What a pane's content is: rebuilt only when this changes (chips and buttons
// are patched in place, so a read never restarts a playing output, and Hold or
// Release of the shown file keeps it playing).
function contentKey(model) {
    const source = model.source;
    if (source.kind !== "view") return `${source.kind}:${source.index ?? ""}`;
    // A sampling pane mounts once and swaps its previews in place.
    if (model.sampling) return `view:${source.viewId}:sampling`;
    // A text by its run and key (a new run's identical text remounts), media by file.
    return `view:${source.viewId}:${model.entry ? (model.contentKey ?? fileKey(model.entry)) : ""}`;
}

// `onInspect(index, {startTime, models})` opens a pane's media in the inspect
// overlay (its promise settles once it opened or failed); without it there is no
// button. `onModels(models)` hears the visible panes' models after each render.
// `onContextMenu(index, {x, y, model, keyboard, capture, text})` opens the pane menu and says
// whether it did (view_pane_menu.js); a pane it declines, or a Shift +
// right-click, keeps the browser's own menu. Shift+F10 and the Menu key open it
// on a focused pane. `notify(message, detail)` says what a text pane's Copy or
// Open the whole text could not do.
export function mountViewPanes({ root, header, coordinator, cache, audio, sourceHost, placeComposite, onInspect = null, onModels = () => {},
    onContextMenu = null, notify = () => {} }) {
    let destroyed = false;
    let models = []; // the visible panes' models, from the last render
    let inspecting = null; // {index}: an Inspect still opening
    let frame = null;
    let picker = null; // {index, close}
    let lastShape = null; // "count:arrangement" at the last render
    const cells = [];
    const zoomTimers = new Map();
    const rootStyle = root.style.cssText;
    root.style.cssText = "flex:1;display:grid;gap:2px;min-height:0;position:relative;overflow:hidden;";

    // Header: the pane count and arrangement, and with one pane its own bar.
    const headerSlot = make("div", undefined, `display:flex;align-items:center;gap:${SPACE.s2}px;min-width:0;flex:1 1 auto;justify-content:flex-end;margin-right:${SPACE.s2}px;`);
    const layoutControl = make("div", undefined, `display:flex;align-items:stretch;gap:${SPACE.s2}px;flex:0 0 auto;`);
    const group = label => {
        const el = make("div", undefined, "display:flex;gap:0;");
        el.setAttribute("role", "group");
        el.setAttribute("aria-label", label);
        layoutControl.append(el);
        return el;
    };
    // A segment keeps a keyboard-focus flag: the focus ring is drawn inside
    // it, so the neighbour it overlaps by a pixel cannot cover it.
    const segment = (parent, value, title, onClick) => {
        const el = make("button");
        el.type = "button";
        el.title = title;
        el._focusRing = false;
        el.addEventListener("click", onClick);
        el.addEventListener("focus", () => { el._focusRing = focusVisible(el); paintLayoutControl(); });
        el.addEventListener("blur", () => { el._focusRing = false; paintLayoutControl(); });
        // A click on the segment that already has focus fires no new focus, so
        // the pointer clears the ring here and the keyboard brings it back.
        el.addEventListener("pointerdown", () => {
            if (!el._focusRing) return;
            el._focusRing = false;
            paintLayoutControl();
        });
        el.addEventListener("keydown", () => {
            if (el._focusRing) return;
            el._focusRing = true;
            paintLayoutControl();
        });
        parent.append(el);
        return { value, el };
    };
    const countGroup = group("Number of panes");
    const countSegments = PANE_COUNT_TITLES.map((title, i) => {
        const s = segment(countGroup, i + 1, title, () => coordinator.setLayout({ count: i + 1 }));
        s.el.textContent = String(i + 1);
        s.el.dataset.sonderPaneCount = String(i + 1);
        return s;
    });
    const arrangementGroup = group("Pane arrangement");
    const arrangementSegments = ARRANGEMENTS.map(value => {
        // Row pressed for a stored Grid at two panes: a click there keeps Grid.
        const s = segment(arrangementGroup, value, ARRANGEMENT_TITLES[value], () => {
            if (value !== effectiveArrangement(coordinator.layout())) coordinator.setLayout({ arrangement: value });
        });
        // An icon has no text: its name is its title (the numbers keep theirs).
        s.el.setAttribute("aria-label", ARRANGEMENT_TITLES[value]);
        s.el.innerHTML = iconSvg(ARRANGEMENT_ICONS[value]);
        s.el.dataset.sonderPaneArrangement = value;
        return s;
    });
    header.append(headerSlot, layoutControl);

    // Shown segments join with a shared 1 px border; the selected one sits
    // above its neighbours so its whole outline shows.
    function paintSegments(segments, active, shown = () => true) {
        const visible = segments.filter(s => shown(s.value));
        for (const s of segments) {
            const i = visible.indexOf(s);
            const on = i >= 0 && s.value === active;
            s.el.setAttribute("aria-pressed", String(on));
            const first = i === 0 ? RADIUS.r2 : 0, last = i === visible.length - 1 ? RADIUS.r2 : 0;
            // The focus ring sits inside the border in another colour, so a
            // focused segment never reads as the selected one.
            const css = i < 0 ? "display:none;" : segmentCss({ active: on })
                + `border-radius:${first}px ${last}px ${last}px ${first}px;cursor:pointer;`
                + "display:flex;align-items:center;justify-content:center;"
                + (i > 0 ? "margin-left:-1px;" : "")
                + (s.el._focusRing ? `outline:2px solid ${THEME.fg0};outline-offset:-3px;` : "outline:none;");
            if (s.el._css !== css) s.el.style.cssText = s.el._css = css;
        }
    }
    function paintLayoutControl() {
        if (destroyed) return;
        const record = coordinator.layout();
        const count = paneCount(record);
        paintSegments(countSegments, count);
        arrangementGroup.style.display = count === 1 ? "none" : "flex";
        paintSegments(arrangementSegments, effectiveArrangement(record), value => !(count === 2 && value === "grid"));
    }

    function cell(index) {
        if (cells[index]) return cells[index];
        // Clipped: a narrow pane's bar wraps rather than spilling under the next.
        const el = make("div", undefined, `display:flex;flex-direction:column;min-width:0;min-height:0;overflow:hidden;background:${COLORS.panelMuted};`);
        el.dataset.sonderPane = String(index);
        const bar = make("div", undefined, `display:flex;align-items:center;gap:${SPACE.s1}px;min-width:0;flex:0 0 auto;`
            + `padding:2px ${SPACE.s1}px;font:${TYPE.t11}px ${FONT.sans};color:${COLORS.textSecondary};`);
        const body = make("div", undefined, "position:relative;flex:1 1 auto;min-height:0;display:flex;flex-direction:column;"
            + "align-items:stretch;justify-content:center;overflow:hidden;background:#000;");
        body.dataset.sonderPaneBody = String(index);
        if (onContextMenu) {
            // Focusable, so Shift+F10 and the Menu key can open its menu.
            body.tabIndex = 0;
            body.style.outlineOffset = "-2px";
            body.addEventListener("contextmenu", event => {
                if (event.shiftKey) return; // the browser's own menu
                if (openPaneMenu(index, { x: event.clientX, y: event.clientY })) event.preventDefault();
            });
            // Zoom and pan cancel the press on an image or a video, and with it the
            // focus it would have given the pane.
            body.addEventListener("mousedown", event => {
                if (event.button !== 0 || !event.defaultPrevented) return;
                if (event.target?.closest?.("button, a, input, select, textarea")) return;
                body.focus({ preventScroll: true, focusVisible: false });
            });
        }
        const sourceButton = button("", "Choose what this pane shows");
        sourceButton.dataset.sonderPaneSource = String(index);
        sourceButton.setAttribute("aria-haspopup", "menu");
        // A fixed cap: a percentage of a shrink-to-fit bar collapses to nothing.
        sourceButton.style.maxWidth = "220px";
        sourceButton.style.minWidth = "0";
        sourceButton.style.flex = "0 1 auto";
        sourceButton.style.overflow = "hidden";
        sourceButton.style.textOverflow = "ellipsis";
        sourceButton.addEventListener("click", () => togglePicker(index, sourceButton));
        // The chip takes the free width from nothing (basis 0), so its text
        // ellipsizes rather than wrapping the bar; the actions stay at the right,
        // also on a line of their own.
        const chip = make("span", "", `flex:1 1 0;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:${THEME.statusPending};`);
        chip.dataset.sonderPaneChip = String(index);
        const actions = make("span", undefined, `display:flex;gap:${SPACE.s1}px;flex:0 0 auto;min-width:0;margin-left:auto;`);
        bar.append(sourceButton, chip, actions);
        el.append(bar, body);
        cells[index] = { index, el, bar, body, sourceButton, chip, actions, key: null, content: null, message: null, painterStatus: null,
            inspect: null, model: null };
        return cells[index];
    }

    function openPaneMenu(index, { x, y, keyboard = false }) {
        const model = cells[index]?.model;
        if (!onContextMenu || !model || destroyed) return false;
        try {
            // The frame shown at this moment (Plan A Phase 2): later playback changes nothing.
            let capture = null;
            try { capture = cells[index]?.content?.captureFrame?.() || null; } catch (_error) { capture = null; }
            // A text pane's shown text and its whole text on demand (Plan A Phase 3).
            let text = null;
            try { text = cells[index]?.content?.textHandle?.() || null; } catch (_error) { text = null; }
            return !!onContextMenu(index, { x, y, model, keyboard, capture, text });
        } catch (error) {
            console.warn("[Sonder] pane menu failed:", error);
            return false;
        }
    }

    // The Menu key also fires `contextmenu` when it is released (Windows), on
    // whatever has focus by then, our menu's first row: that one event is
    // swallowed, or the browser's own menu would open over ours.
    let swallowMenuUntil = 0;
    const swallowKeyMenu = event => {
        if (!swallowMenuUntil || performance.now() > swallowMenuUntil) return;
        swallowMenuUntil = 0;
        event.preventDefault();
        event.stopPropagation();
    };
    if (onContextMenu) document.addEventListener("contextmenu", swallowKeyMenu, true);
    const keyOff = onContextMenu ? registerKeyboardConsumer({
        id: `view-panes-menu-${Math.random().toString(36).slice(2)}`,
        priority: KEY_PRIORITY.EDITOR,
        keydown: event => {
            if (event.key !== "ContextMenu" && !(event.key === "F10" && event.shiftKey)) return false;
            const focused = document.activeElement;
            const index = cells.findIndex(entry => entry && entry.body === focused);
            if (index < 0) return false;
            const rect = focused.getBoundingClientRect();
            const opened = openPaneMenu(index, { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, keyboard: true });
            if (opened && event.key === "ContextMenu") swallowMenuUntil = performance.now() + 1000;
            return opened;
        },
    }) : () => {};

    function destroyContent(entry) {
        try { entry.content?.destroy(); } catch (error) { console.warn("[Sonder] pane teardown failed:", error); }
        if (entry.index !== undefined) coordinator.setFollowerState(entry.index, null);
        entry.content = null;
        entry.painterStatus = null;
        for (const child of [...entry.body.children]) if (child.dataset.sonderComposite !== "true") child.remove();
        entry.message = null;
    }

    function mountContent(index, entry, model) {
        const source = model.source;
        const paneCanvas = () => {
            const canvas = make("canvas", undefined, "display:block;margin:auto;background:#000;");
            entry.body.append(canvas);
            return canvas;
        };
        const onStatus = text => { entry.painterStatus = text; showMessage(entry, text); };
        if (source.kind === "guides") entry.content = mountGuidesPainter({ canvas: paneCanvas(), cell: entry.body, host: sourceHost, onStatus });
        else if (source.kind === "driver") entry.content = mountDriverPainter({ canvas: paneCanvas(), cell: entry.body, host: sourceHost, index: source.index, onStatus });
        else if (source.kind === "view" && model.sampling) {
            entry.content = mountSamplingMedia({
                container: entry.body, fit: model.pane.fit, zoom: model.pane.zoom,
                onZoom: zoom => {
                    clearTimeout(zoomTimers.get(index));
                    zoomTimers.set(index, setTimeout(() => coordinator.setPaneOption(index, { zoom }), ZOOM_SAVE_MS));
                },
                onCondition: condition => coordinator.setMediaCondition(index, condition),
            });
            entry.content.show(model.frame);
        } else if (source.kind === "view" && model.entry) {
            entry.content = mountOutputMedia({
                container: entry.body, entry: model.entry, cache, paneId: coordinator.paneId(index), audio,
                fit: model.pane.fit, zoom: model.pane.zoom, takeSaved: !!model.result?.run?.saved_to_project,
                clock: sourceHost.clock, link: model.linked ? model.link : null,
                onLoaded: () => schedule(), // Inspect opens once the media has loaded
                // A text reads by the pane's newest model while it shows the same text (a hold made since).
                loadText: options => coordinator.loadText(
                    cells[index]?.model?.contentKey === model.contentKey ? cells[index].model : model, options),
                wrap: model.pane.wrap !== false, notify,
                onDuration: sec => coordinator.setMediaDuration(index, fileKey(model.entry), sec),
                onFollowerState: state => coordinator.setFollowerState(index, state),
                onZoom: zoom => {
                    clearTimeout(zoomTimers.get(index));
                    zoomTimers.set(index, setTimeout(() => coordinator.setPaneOption(index, { zoom }), ZOOM_SAVE_MS));
                },
                onCondition: condition => coordinator.setMediaCondition(index, condition),
            });
        }
    }

    function showMessage(entry, text) {
        if ((entry.message?.textContent || null) === (text || null)) return;
        entry.message?.remove();
        entry.message = text ? messageEl(text) : null;
        if (entry.message) entry.body.append(entry.message);
    }

    function actionsFor(index, model) {
        const out = [];
        if (model.source.kind !== "view") return out;
        if (model.sampling) {
            if (model.frame) out.push(fitButton(index, model));
            if (model.inspectOffered) out.push(inspectButton(index));
            return out;
        }
        const entries = model.entries || [];
        if (entries.length > 1 && !model.held) {
            const prev = button("◀", "Previous item");
            const next = button("▶", "Next item");
            const count = make("span", `${model.itemIndex + 1}/${entries.length}`, `color:${COLORS.textDim};align-self:center;`);
            setButtonDisabled(prev, model.itemIndex <= 0);
            setButtonDisabled(next, model.itemIndex >= entries.length - 1);
            prev.addEventListener("click", () => coordinator.setPaneOption(index, { item: model.itemIndex - 1 }));
            next.addEventListener("click", () => coordinator.setPaneOption(index, { item: model.itemIndex + 1 }));
            out.push(prev, count, next);
        }
        const player = model.entry ? entryPlayer(model.entry) : null;
        if (player === "text") out.push(wrapButton(index, model), copyTextButton(index));
        else if (player && player !== "audio" && player !== "unsupported") out.push(fitButton(index, model));
        if (model.inspectOffered) out.push(inspectButton(index));
        // A video or audio output follows the editor clock while linked.
        if (model.linkable) {
            const on = !!model.pane.link;
            const link = button(on ? "Linked" : "Link", on
                ? "This output follows the timeline. Play it on its own instead"
                : "Follow the timeline: this output plays and scrubs with the editor");
            link.dataset.sonderPaneLink = String(index);
            link.setAttribute("aria-pressed", String(on));
            link.addEventListener("click", () => coordinator.setPaneOption(index, { link: !on }));
            out.push(link);
        }
        // The owner keeps its Mute whatever its media does now (missing, an
        // image, disconnected): it is the way the sound goes back to the timeline.
        if (player === "video" || player === "audio" || model.audible) {
            const sound = button(model.audible ? "Mute" : model.linked ? "Listen" : "Unmute", model.audible ? "Give the sound back to the timeline"
                : "Hear this output; the timeline and other panes go quiet");
            sound.setAttribute("aria-pressed", String(!!model.audible));
            sound.addEventListener("click", () => {
                if (model.audible) audio.release(coordinator.paneId(index));
                else audio.claim(coordinator.paneId(index));
            });
            out.push(sound);
        }
        if (model.held || model.unavailable) {
            const release = button("Release", "Stop holding this result; show the newest");
            setButtonDisabled(release, model.holdPending);
            release.addEventListener("click", () => coordinator.release(index));
            out.push(release);
        } else if (model.canHold) {
            const hold = button("Hold", "Keep this result here while newer runs land");
            hold.addEventListener("click", () => void coordinator.hold(index));
            out.push(hold);
        }
        if (model.cancellable?.show) {
            const cancel = button("Cancel", model.cancellable.reason);
            setButtonDisabled(cancel, !model.cancellable.enabled);
            cancel.addEventListener("click", () => void coordinator.cancel(index));
            out.push(cancel);
        } else if (model.runnable?.show) {
            const run = button("Run", model.runnable.reason, "accentSoft");
            run.dataset.sonderPaneRun = String(index);
            setButtonDisabled(run, !model.runnable.enabled);
            run.addEventListener("click", () => void coordinator.run(index));
            out.push(run);
        }
        return out;
    }

    function fitButton(index, model) {
        const fit = button(model.pane.fit === "cover" ? "Fill" : "Fit", model.pane.fit === "cover"
            ? "The output fills the pane. Show all of it" : "The whole output shows. Fill the pane");
        fit.addEventListener("click", () => {
            const value = model.pane.fit === "cover" ? "contain" : "cover";
            coordinator.setPaneOption(index, { fit: value });
            cells[index]?.content?.setFit?.(value);
        });
        return fit;
    }

    function wrapButton(index, model) {
        const on = model.pane.wrap !== false;
        const wrap = button("Wrap", on ? "Long lines wrap. Show each line whole and scroll sideways" : "Wrap long lines");
        wrap.setAttribute("aria-pressed", String(on));
        wrap.addEventListener("click", () => {
            coordinator.setPaneOption(index, { wrap: !on });
            cells[index]?.content?.setWrap?.(!on);
        });
        return wrap;
    }

    function copyTextButton(index) {
        const copy = button("Copy", "Copy the whole text");
        copy.dataset.sonderPaneCopyText = String(index);
        copy.addEventListener("click", () => {
            const content = cells[index]?.content;
            if (!content?.loaded?.()) { notify("The text has not loaded yet."); return; }
            content.copyAll?.();
        });
        return copy;
    }

    function inspectButton(index) {
        const inspect = button("Inspect", INSPECT_TITLE);
        inspect.dataset.sonderPaneInspect = String(index);
        cells[index].inspect = inspect;
        inspect.addEventListener("click", () => {
            if (!cells[index]?.model?.inspectable || inspecting?.index === index) return;
            const opening = inspecting = { index };
            schedule();
            let opened;
            try { opened = onInspect(index, { startTime: cells[index]?.content?.currentTime?.() || 0, models }); } catch (error) {
                console.warn("[Sonder] pane Inspect failed:", error);
            }
            const done = () => {
                if (inspecting !== opening) return;
                inspecting = null;
                schedule();
            };
            Promise.resolve(opened).then(done, done);
        });
        return inspect;
    }

    // Written on the button there is, so a result loading or an Inspect opening never
    // rebuilds the row under a press, or takes a button's focus: aria-disabled, not disabled.
    function syncInspect(entry, model) {
        const inspect = entry.inspect;
        if (!inspect || !model.inspectOffered) { entry.inspect = null; return; }
        const busy = inspecting?.index === entry.index;
        const off = busy || !model.inspectable;
        const title = model.inspectable ? INSPECT_TITLE
            : model.condition ? "This media can't be shown, so it can't be inspected" : "Inspect opens once this has loaded";
        if (inspect.title !== title) inspect.title = title;
        for (const [name, on] of [["aria-disabled", off], ["aria-busy", busy]]) {
            if (on) inspect.setAttribute(name, "true");
            else inspect.removeAttribute(name);
        }
        inspect.style.opacity = off ? "0.55" : "";
        inspect.style.cursor = off ? "not-allowed" : "";
    }

    function actionSignature(model) {
        return JSON.stringify([model.entries?.length || 0, model.itemIndex, model.pane.fit, model.audible, model.held, model.holdPending,
            model.unavailable, model.canHold, model.cancellable, model.runnable,
            model.entry ? entryPlayer(model.entry) : null, !!model.linkable, !!model.pane.link, !!model.linked,
            model.pane.wrap !== false,
            !!model.sampling, !!model.frame, !!model.inspectOffered]);
    }

    function renderPane(index, single) {
        const entry = cell(index);
        const model = coordinator.paneModel(index);
        const key = contentKey(model);
        if (entry.key !== key) {
            destroyContent(entry);
            entry.key = key;
            mountContent(index, entry, model);
        } else if (model.sampling) {
            // A newer preview (or none to show): swapped in place.
            entry.content?.show?.(model.frame);
        } else if (model.source.kind === "view") {
            // A new run's timing, a Link toggle, a length check: no remount.
            entry.content?.setLink?.(model.linked ? model.link : null);
            entry.content?.setWrap?.(model.pane.wrap !== false);
        } else if (model.source.kind === "guides" || model.source.kind === "driver") {
            // The scene changed under a paused clock (a hidden track, a muted
            // clip, a new layout): the painter reads it again.
            entry.content?.update?.();
        }
        // Whether the pane's media has loaded is the content's own to say.
        model.loaded = !!entry.content?.loaded?.();
        model.inspectOffered = !!onInspect && !!inspectableKind(model);
        model.inspectable = model.inspectOffered && !!inspectKind(model);
        entry.model = model;
        entry.sourceButton.textContent = `${sourceLabel(model, { driverLabel: sourceHost.driverLabel })} ▾`;
        entry.sourceButton.setAttribute("aria-expanded", String(picker?.index === index));
        entry.chip.textContent = model.chip || "";
        entry.chip.style.flexBasis = model.runMessage ? "min(14ch, 40%)" : "0";
        // "Matched through the model chain" for a reattributed KJ preview.
        entry.chip.title = [model.chip, model.chipTitle].filter(Boolean).join(" · ");
        const signature = actionSignature(model);
        if (entry.actionSignature !== signature) {
            entry.actionSignature = signature;
            entry.actions.replaceChildren(...actionsFor(index, model));
        }
        syncInspect(entry, model);
        entry.bar.title = model.runnable && !model.runnable.show ? model.runnable.reason : "";
        if (model.source.kind === "view") showMessage(entry, model.message || null);
        else if (model.source.kind === "composite") showMessage(entry, null);
        // One pane: its bar sits in the viewport header, no extra row.
        const barHome = single ? headerSlot : entry.el;
        if (entry.bar.parentElement !== barHome) {
            if (single) headerSlot.replaceChildren(entry.bar);
            else entry.el.insertBefore(entry.bar, entry.body);
        }
        entry.bar.style.padding = single ? "0" : `2px ${SPACE.s1}px`;
        // In the header the bar takes the free width; in a cell it keeps its
        // height. Either way its buttons wrap to a second line when the pane is
        // narrow; in the header they wrap among themselves, so the source keeps
        // enough width to be read.
        entry.bar.style.flex = single ? "1 1 auto" : "0 0 auto";
        entry.bar.style.flexWrap = single ? "nowrap" : "wrap";
        entry.sourceButton.style.minWidth = single ? "72px" : "0";
        // A long name gives way before the buttons wrap.
        entry.sourceButton.style.flexShrink = single ? "1000" : "1";
        entry.actions.style.flex = "0 1 auto";
        entry.actions.style.flexWrap = "wrap";
        entry.actions.style.justifyContent = "flex-end";
        return { entry, model };
    }

    function render() {
        frame = null;
        if (destroyed) return;
        const record = coordinator.layout();
        const count = paneCount(record), arrangement = effectiveArrangement(record);
        // The picker opened at its button's old spot: a new layout closes it.
        const shape = `${count}:${arrangement}`;
        if (picker && lastShape !== null && shape !== lastShape) closePicker();
        lastShape = shape;
        const grid = paneGrid(count, record.arrangement);
        root.style.cssText = "flex:1;display:grid;gap:2px;min-height:0;position:relative;overflow:hidden;"
            + `grid-template-columns:${grid.gridTemplateColumns};grid-template-rows:${grid.gridTemplateRows};`;
        paintLayoutControl();
        for (let i = count; i < cells.length; i++) {
            if (!cells[i]) continue;
            destroyContent(cells[i]);
            cells[i].el.remove();
            cells[i].bar.remove();
            cells[i] = null;
        }
        cells.length = Math.min(cells.length, count);
        if (picker && picker.index >= count) closePicker();
        let compositeBody = null;
        models = [];
        for (let i = 0; i < count; i++) {
            const { entry, model } = renderPane(i, count === 1);
            models.push(model);
            entry.el.style.gridRow = grid.spans[i];
            if (entry.el.parentElement !== root || root.children[i] !== entry.el) root.insertBefore(entry.el, root.children[i] || null);
            if (model.source.kind === "composite") compositeBody = entry.body;
        }
        if (count !== 1 && headerSlot.childElementCount) headerSlot.replaceChildren();
        placeComposite(compositeBody);
        refreshPicker();
        try { onModels(models); } catch (error) { console.warn("[Sonder] pane models listener failed:", error); }
    }

    function schedule() {
        if (frame === null && !destroyed) frame = requestAnimationFrame(render);
    }

    function closePicker() {
        const open = picker;
        picker = null;
        open?.close();
    }
    function togglePicker(index, anchor) {
        if (picker?.index === index) { closePicker(); return; }
        closePicker();
        const sections = currentSections();
        coordinator.setPickerOpen(true);
        const handle = openPanePicker({
            anchor, sections, current: coordinator.layout().panes[index]?.source,
            onPick: value => {
                if (value.source) coordinator.assign(index, value.source);
                else if (value.candidate) void coordinator.createView(index, value.candidate, value.feed ? { feed: value.feed } : undefined);
            },
            onClose: () => {
                if (picker?.handle === handle) picker = null;
                coordinator.setPickerOpen(false);
                schedule();
            },
        });
        picker = { index, close: () => handle.close(), handle, signature: JSON.stringify(sections) };
        schedule();
    }
    function currentSections() {
        const view = coordinator.controlsView() || {};
        return pickerSections({
            views: view.views || [], candidates: view.view_candidates || [], drivers: sourceHost.driverLanes(),
            samplingCandidates: view.view_sampling_candidates || [], seen: coordinator.liveSeen(), nodeState: coordinator.nodeState,
            // A Relay error (two Relays, a muted one) leaves no Views and no candidates: say why.
            viewsError: view.views_error || view.error || null, viewsReady: view.state === "ready",
            subgraphNames: view.subgraph_names || null,
        });
    }
    // The Controls view moved on while the picker is open: refresh it in place.
    function refreshPicker() {
        if (!picker) return;
        const sections = currentSections();
        const signature = JSON.stringify(sections);
        if (signature === picker.signature) return;
        picker.signature = signature;
        picker.handle.update(sections);
    }

    // Who has the sound changed (a Mute/Unmute press, Inspect): the bars say so.
    const unsubscribeAudio = audio?.subscribe?.(() => schedule()) || (() => {});
    schedule();
    return {
        update: schedule,
        // The overlay closed: focus goes back to the button that opened it, if it is still there.
        focusInspect(index) {
            cells[index]?.actions.querySelector?.("[data-sonder-pane-inspect]")?.focus?.({ preventScroll: true });
        },
        destroy() {
            if (destroyed) return;
            destroyed = true;
            unsubscribeAudio();
            keyOff();
            document.removeEventListener("contextmenu", swallowKeyMenu, true);
            if (frame !== null) cancelAnimationFrame(frame);
            closePicker();
            for (const timer of zoomTimers.values()) clearTimeout(timer);
            for (const entry of cells) if (entry) { destroyContent(entry); entry.el.remove(); entry.bar.remove(); }
            cells.length = 0;
            headerSlot.remove();
            layoutControl.remove();
            root.style.cssText = rootStyle;
            placeComposite(null, { restore: true });
        },
    };
}

