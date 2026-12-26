// The run card: this page's run, in a place and size of its own
// (plans/feature-break-c-2026-12.md, Phases 1 to 4).
//
// A presenter of the notification Core through `run_status_view.js`, mounted once
// per page beside the toast stack. It shows the one item the router places in the
// card, full or on one line, and on the canvas a chip while the card is hidden, or
// while nothing runs and there are results to look up (the editor views have the
// pill in their top bar). Dragged by its header, it keeps one place for the canvas
// and one for the editor views (`run_card_geometry.js`); the chip drags too, and
// shares the canvas's place with the card. Popped out, the same card stands in a window of its own
// (`run_popout.js`), also between runs. It owns its DOM and listeners and returns
// cleanup; whether it shows, and for which batch, is the router's.

import { formatProgress, notify, pause, resume } from "./editor_notifications.js";
import { getEditorSettings, subscribeEditorSettings, updateEditorSettings } from "./editor_settings.js";
import {
    TOAST_GAP, TOAST_MARGIN, TOAST_MAX_WIDTH, TOAST_Z, copyText, createProgressRow, elapsedText, ensureToastStyle, flashCopied, hasClock,
    keepFocusOnPointer, makeIconButton, notificationText, setLiveRegion, setShown, setText, tierAccent,
} from "./editor_toast_view.js";
import { FONT, RADIUS, THEME, TYPE, statusPillCss } from "./editor_theme.js";
import { insideViewport, stackRoom, toRect, toStored } from "./run_card_geometry.js";
import { closeRunList, elsewhereText, endedText, markRunsButton, toggleRunList } from "./run_list_popover.js";
import { runLog } from "./run_log.js";
import { canPopOut, openRunWindow } from "./run_popout.js";
import { isRunFailure, runStatus } from "./run_status_view.js";

export const RUN_CARD_WIDTH = 300;
// Where the chip stands until the card is moved: left of ComfyUI's canvas toolbar
// (252 px wide in the corner, the minimap above it), which it would cover for good.
const CHIP_PLACE = Object.freeze({ corner: "br", dx: 268, dy: TOAST_MARGIN });
// Pointer travel before a press on the header or the chip is a drag.
const DRAG_THRESHOLD = 4;
// The card's own window at least: room for the lines a run gains.
const POPOUT_MIN_HEIGHT = 130;

const titleOf = (n) => n.verb || n.message || "";
const waitingText = (n) => (n.run?.waiting > 0 ? `+${n.run.waiting} waiting` : "");

/** The collapsed card's numbers: "17/49 · 1:42 · +2 waiting"; empty for a result. */
export function compactMeta(n, now = Date.now()) {
    if (n.tier !== "progress") return "";
    return [formatProgress(n.progress), hasClock(n) ? elapsedText(n, now) : "", waitingText(n)].filter(Boolean).join(" · ");
}

/** The chip: the count and clock, or what the run is doing when nothing is counted. */
export function chipText(n, now = Date.now()) {
    return [formatProgress(n.progress) ?? titleOf(n), hasClock(n) ? elapsedText(n, now) : ""].filter(Boolean).join(" · ");
}

export function mountRunCard(target = document.body, { status = runStatus(), log = runLog() } = {}) {
    if (!target) return () => {};
    ensureToastStyle();

    const fixed = `position:fixed; z-index:${TOAST_Z}; box-sizing:border-box;`;

    const card = document.createElement("div");
    card.setAttribute("data-sonder-run-card", "1");
    card.style.cssText = `
        ${fixed}
        display: none;
        width: ${RUN_CARD_WIDTH}px;
        max-width: calc(100vw - ${TOAST_MARGIN * 2}px);
        background: ${THEME.bg2};
        border: 1px solid ${THEME.line2};
        border-radius: ${RADIUS.r3}px;
        box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
        padding: 9px 11px 9px 14px;
        font-family: ${FONT.sans};
        color: ${THEME.fg1};
        overflow: hidden;
    `;
    const bar = document.createElement("span");
    bar.style.cssText = `position:absolute; left:0; top:0; bottom:0; width:3px;`;
    const header = document.createElement("div");
    // It reaches over the card's padding: all of the top edge takes the drag.
    header.style.cssText = `display:flex; align-items:flex-start; gap:6px; margin:-9px -11px 0 -14px; padding:9px 11px 0 14px; cursor:grab; user-select:none; touch-action:none;`;
    keepFocusOnPointer(header);
    const title = document.createElement("span");
    title.style.cssText = `flex:1 1 auto; min-width:0; font-size:${TYPE.t12}px; font-weight:${TYPE.fwBold}; color:${THEME.fg0}; overflow:hidden; text-overflow:ellipsis;`;
    const meta = document.createElement("span");
    meta.setAttribute("aria-live", "off");
    meta.style.cssText = `flex:0 0 auto; font-size:${TYPE.t10}px; line-height:16px; font-variant-numeric:tabular-nums; color:${THEME.fg2}; white-space:nowrap;`;
    // Both open the Runs list, beside the whole card or chip.
    const makeListButton = (anchor, options) => {
        const button = makeIconButton("☰", "Runs", (event) => {
            if (!(event.detail > 1)) toggleRunList(button, { anchor, event, status, log });
        }, options);
        button.title = "Runs";
        markRunsButton(button);
        return button;
    };
    const listButton = makeListButton(card, { padding: "2px 4px" });
    const popButton = makeIconButton("⧉", "Pop out", () => popOut(), { padding: "2px 4px" });
    popButton.title = "Pop out into a small window that stays on top";
    const sizeButton = makeIconButton("▾", "Collapse", () => toggleSize(), { size: TYPE.t16, padding: "0 5px" });
    const closeButton = makeIconButton("✕", "Hide", () => status.hideCard(), { padding: "2px 4px" });
    header.append(title, meta, listButton, popButton, sizeButton, closeButton);
    const body = document.createElement("div");
    body.style.cssText = `max-height:40vh; overflow-y:auto;`;
    const message = document.createElement("div");
    message.style.cssText = `margin-top:3px; font-size:${TYPE.t11}px; color:${THEME.fg1}; word-break:break-word; white-space:pre-line;`;
    const detail = document.createElement("div");
    detail.style.cssText = `margin-top:2px; font-size:${TYPE.t10}px; color:${THEME.fg2}; word-break:break-word; white-space:pre-line;`;
    // The popped-out card only: an earlier run's failure stands in the page, unseen.
    const failure = document.createElement("div");
    failure.style.cssText = `display:none; margin-top:2px; font-size:${TYPE.t10}px; color:${tierAccent("error")}; word-break:break-word;`;
    body.append(message, detail, failure);
    const progress = createProgressRow();
    card.append(bar, header, body, progress.el);

    const chip = document.createElement("div");
    chip.setAttribute("data-sonder-run-chip", "1");
    chip.style.cssText = `${statusPillCss({ state: "progress", padding: "0 4px 0 0" })}${fixed} display:none; gap:0; max-width:${RUN_CARD_WIDTH}px; user-select:none; touch-action:none;`;
    const chipMain = document.createElement("button");
    chipMain.type = "button";
    chipMain.style.cssText = `appearance:none; display:inline-flex; align-items:center; gap:6px; min-width:0; background:transparent; border:none; color:inherit; font:inherit; font-variant-numeric:tabular-nums; padding:4px 4px 4px 9px; cursor:pointer;`;
    const dot = document.createElement("span");
    dot.style.cssText = `width:6px; height:6px; border-radius:999px; flex:0 0 auto;`;
    const chipLabel = document.createElement("span");
    chipLabel.style.cssText = `overflow:hidden; text-overflow:ellipsis; white-space:nowrap;`;
    chipMain.append(dot, chipLabel);
    const chipList = makeListButton(chip, { padding: "4px" });
    // The chip of a moved card appears where the collapsed card's ✕ was: the second
    // click of a double-click on it must neither bring the card back nor remove the chip.
    chipMain.addEventListener("click", (event) => {
        if (event.detail > 1) return;
        if (chipItem) { closeRunList(); status.showCard(); }
        else toggleRunList(chipMain, { anchor: chip, event, status, log });
    });
    const chipClose = makeIconButton("✕", "Remove until the next run", (event) => { if (!(event.detail > 1)) status.hideIdle(); }, { padding: "4px" });
    chipClose.title = "Remove until the next run";
    keepFocusOnPointer(chipMain);
    chip.append(chipMain, chipList, chipClose);
    target.append(card, chip);

    let compactSetting = false;
    let shown = null;         // the item in the card
    let chipItem = null;      // the live run in the chip
    let idle = null;          // the newest result, while the chip only leads to the list
    let hovered = false;
    let pausedId = null;      // the result whose countdown the pointer holds
    let failureSize = null;   // { id, compact }: a failure the user resized
    let surface = "canvas";
    let places = { canvas: null, editor: null };
    let drag = null;          // a press on the header or the chip (`el`); `rect` once it has moved
    let dropClick = false;    // the click that ends a drag of the chip is still to come
    let settingsWaiting = false;
    let clockTimer = null;
    let clockView = window;   // whose clock it is: a hidden page's own one stalls
    let pop = null;           // the card's own window
    let popping = false;
    let popCleared = 0;       // `log.cleared` when it opened: more means the runs were let go
    let failures = [];        // the failed runs the page shows as toasts, newest first
    let mounted = true;
    let drawn = null;         // what the card says: `shown`, or popped out the last run
    let tier = null;

    // A failure opens in full whatever the remembered size, and resizing it is
    // for that failure only.
    const isCompact = (n) => !pop && (isRunFailure(n)
        ? failureSize?.id === n.id && failureSize.compact
        : compactSetting);

    function toggleSize() {
        if (!shown) return;
        const compact = !isCompact(shown);
        if (isRunFailure(shown)) {
            failureSize = { id: shown.id, compact };
            draw();
            return;
        }
        // One settings write, which redraws the card through its subscription.
        updateEditorSettings({ notifications: { runCard: { compact } } });
    }

    // Held by a hover or a drag (touch has no hover). The countdown the pointer holds is
    // the shown item's, and no other's: an item that leaves the card while hovered must
    // still expire. Not in the card's own window, which keeps the last run: Chrome
    // reports the pointer that opened it as over the card there, and never as gone.
    function holdCountdown() {
        const id = (hovered || drag?.el === card) && shown && !pop ? shown.id : null;
        if (pausedId && pausedId !== id) resume(pausedId);
        pausedId = id;
        if (id) pause(id);
    }

    function tick() {
        const now = Date.now();
        progress.tick(now);
        if (shown) setText(meta, isCompact(shown) ? compactMeta(shown, now) : "");
        if (chipItem) setText(chipLabel, chipText(chipItem, now));
    }

    function runClock(active) {
        if (active && clockTimer == null) {
            clockView = pop || window;
            clockTimer = clockView.setInterval(tick, 1000);
        } else if (!active && clockTimer != null) {
            clockView.clearInterval(clockTimer);
            clockTimer = null;
        }
    }

    // Between runs the card's own window keeps the last one.
    function lastRun() {
        const { elsewhere, results: [last] } = log.state();
        // Those are the page's newest: an older result would read as theirs.
        if (elsewhere > 0) return { tier: "info", message: elsewhereText(elsewhere) };
        if (!last) return { tier: "info", message: "No run going on" };
        const lines = last.endedAt ? [`Ended ${endedText(last.endedAt)}`, ...last.lines] : last.lines;
        return { tier: last.tier, message: last.title, detail: lines.join("\n") };
    }

    function draw() {
        const n = drawn = shown || (pop ? lastRun() : null);
        if (n) {
            const compact = isCompact(n);
            const live = n.tier === "progress";
            if (tier !== n.tier) {
                tier = n.tier;
                bar.style.background = tierAccent(tier);
                setLiveRegion(card, tier);
            }
            setText(title, titleOf(n));
            title.style.whiteSpace = compact ? "nowrap" : "normal";
            setText(meta, compact ? compactMeta(n) : "");
            setShown(meta, compact && live, "inline");
            setText(message, (n.verb ? n.message : n.detail) || "");
            setText(detail, n.verb && n.detail ? n.detail : "");
            setShown(message, !!message.textContent);
            setShown(detail, !!detail.textContent);
            const [failed, ...more] = pop ? failures : [];
            setText(failure, failed ? `Earlier: ${titleOf(failed)}${more.length ? ` and ${more.length} more` : ""}` : "");
            setShown(failure, !!failed);
            setShown(body, !compact);
            progress.update(n);
            if (compact) setShown(progress.el, false);
            setText(sizeButton, compact ? "▴" : "▾");
            const sizeLabel = compact ? "Expand" : "Collapse";
            sizeButton.setAttribute("aria-label", sizeLabel);
            sizeButton.title = sizeLabel;
            closeButton.setAttribute("aria-label", live ? "Hide" : "Dismiss");
            closeButton.title = live ? "Hide until these runs finish" : "Dismiss";
            const gestures = "Drag the title to move, double-click it to put back · right-click to copy";
            const hint = pop ? "Right-click to copy" : compact ? `${notificationText(n)}\n\n${gestures}` : gestures;
            if (card.title !== hint) card.title = hint;
            for (const button of [listButton, sizeButton, closeButton]) setShown(button, !pop, "inline");
            setShown(popButton, !pop && !compact && canPopOut(), "inline");
        } else {
            // No mouseleave comes from an element that disappears.
            hovered = false;
        }
        setShown(card, !!n);
        if (chipItem) {
            setText(chipLabel, chipText(chipItem));
            const hint = `${notificationText(chipItem)}\n\nClick to show the run card · drag to move`;
            if (chipMain.title !== hint) chipMain.title = hint;
            chipMain.removeAttribute("aria-haspopup");
            chipMain.removeAttribute("aria-expanded");
        } else if (idle) {
            setText(chipLabel, "Runs");
            chipMain.title = `Last run: ${idle.title}\nClick for the list of runs · drag to move`;
            markRunsButton(chipMain);
        }
        const colour = tierAccent(chipItem ? "progress" : idle?.tier);
        if (dot.style.background !== colour) dot.style.background = colour;
        setShown(chipList, !!chipItem, "inline");
        setShown(chipClose, !chipItem, "inline");
        setShown(chip, !!(chipItem || idle), "inline-flex");
        holdCountdown();
        runClock([n, chipItem].some((item) => item && hasClock(item)));
    }

    card.addEventListener("mouseenter", () => { hovered = true; holdCountdown(); });
    card.addEventListener("mouseleave", () => { hovered = false; holdCountdown(); });
    card.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        if (!drawn) return;
        copyText(notificationText(drawn), pop || undefined);
        flashCopied(card);
    });

    const viewport = () => ({
        width: document.documentElement?.clientWidth || window.innerWidth,
        height: document.documentElement?.clientHeight || window.innerHeight,
    });

    // Anchored to the place's corner, so a card that grows does so inward.
    function anchor(el, rect, corner, view) {
        const right = view.width - rect.left - rect.width;
        const bottom = view.height - rect.top - rect.height;
        const [left, top] = [corner[1] === "l", corner[0] === "t"];
        el.style.left = left ? `${rect.left}px` : "auto";
        el.style.right = left ? "auto" : `${right}px`;
        el.style.top = top ? `${rect.top}px` : "auto";
        el.style.bottom = top ? "auto" : `${bottom}px`;
    }

    // Puts the card and the chip in their place, inside the window, and tells the
    // toasts what to clear. Runs when a size, the window, the place or the surface
    // changes, not on a run's updates. One that appears changes size, so it is
    // placed then, before it is painted.
    function place() {
        if (observer && !shown && !chipItem && !idle) { status.setClearance(null); return; }
        const view = viewport();
        if (drag) Object.assign(drag, { view, size: { width: drag.el.offsetWidth, height: drag.el.offsetHeight } });
        let room = null;
        for (const [el, up] of [[card, !!shown && !pop], [chip, !!(chipItem || idle)]]) {
            if (el === drag?.el && drag.rect) {
                moveTo(drag.rect);
                continue;
            }
            if (el === card && pop) continue;
            const size = { width: el.offsetWidth, height: el.offsetHeight };
            const stored = places[surface] || (el === chip ? CHIP_PLACE : null);
            const rect = toRect(stored, size, view, TOAST_MARGIN);
            anchor(el, rect, stored?.corner || "br", view);
            if (!up || !size.height) continue;
            const edge = view.width - TOAST_MARGIN;
            room = stackRoom(rect, { left: edge - TOAST_MAX_WIDTH, right: edge, bottom: view.height - TOAST_MARGIN }, TOAST_GAP);
        }
        // Toasts wait for the drop: moving them along would redraw every presenter.
        if (!drag?.rect) status.setClearance(room);
    }
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(place) : null;
    observer?.observe(card);
    observer?.observe(chip);
    window.addEventListener("resize", place);

    // ── Drag ──
    // One for the card, held by its header, and the chip, held anywhere but on ☰ and ✕.
    // What moves is only translated, from sizes read before it moved: a changed
    // `left` or a size read makes the editor's whole page lay out again (about 9 ms).
    function moveTo(to) {
        drag.rect = insideViewport({ left: to.left, top: to.top, ...drag.size }, drag.view);
        drag.el.style.transform = `translate(${drag.rect.left - drag.left}px, ${drag.rect.top - drag.top}px)`;
    }
    const onButton = (event) => [listButton, popButton, sizeButton, closeButton].includes(event.target);
    const savePlace = (next) => updateEditorSettings({ notifications: { runCard: { position: { [surface]: next } } } });

    function press(event, el, grip) {
        const { left, top, width, height } = el.getBoundingClientRect();
        drag = { el, grip, pointerId: event.pointerId, x: event.clientX, y: event.clientY, left, top, size: { width, height }, view: viewport(), rect: null };
    }
    const capture = () => { try { drag.grip.setPointerCapture?.(drag.pointerId); } catch (_) { /* the pointer is gone */ } };

    function endDrag(drop) {
        if (!drag) return;
        const { el, grip, rect, pointerId, left, top } = drag;
        drag = null;
        hearChipDrag(false);
        el.style.transform = "";
        grip.style.cursor = el === card ? "grab" : "";
        try { grip.releasePointerCapture?.(pointerId); } catch (_) { /* already released */ }
        const waiting = settingsWaiting;
        settingsWaiting = false;
        // The one write, which places the card through its subscription. A drop where
        // it stood writes nothing: an unchanged setting redraws the gallery, and a
        // card a small window holds inside would lose its place.
        if (drop && rect && Math.hypot(rect.left - left, rect.top - top) >= 1) savePlace(toStored(rect, viewport()));
        else if (waiting) applySettings();
        else if (rect) place();
        holdCountdown();
    }

    header.addEventListener("pointerdown", (event) => {
        // The same pointer pressing again: its release was never heard.
        if (event.pointerId === drag?.pointerId) endDrag(false);
        if (drag || pop || !shown || event.button !== 0 || onButton(event)) return;
        press(event, card, header);
        capture();
        holdCountdown();
    });
    function onMove(event) {
        if (event.pointerId !== drag?.pointerId) return;
        // Released where this page could not hear it, as over a browser dialog.
        if (event.buttons === 0) { endDrag(false); return; }
        const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
        if (!drag.rect) {
            if (Math.hypot(dx, dy) < DRAG_THRESHOLD) return;
            // Held by its top left, so a line added meanwhile does not move it.
            anchor(drag.el, { left: drag.left, top: drag.top, ...drag.size }, "tl", drag.view);
            drag.grip.style.cursor = "grabbing";
            if (drag.el === chip) {
                closeRunList(); // it stands beside where the chip was
                dropClick = true;
                capture();
            }
        }
        moveTo({ left: drag.left + dx, top: drag.top + dy });
    }
    const onEnd = (drop) => (event) => { if (event.pointerId === drag?.pointerId) endDrag(drop); };
    const [onDrop, onCancel] = [onEnd(true), onEnd(false)];
    header.addEventListener("pointermove", onMove);
    header.addEventListener("pointerup", onDrop);
    header.addEventListener("pointercancel", onCancel);
    header.addEventListener("lostpointercapture", onCancel);
    header.addEventListener("dblclick", (event) => {
        if (!onButton(event) && !pop && places[surface]) savePlace(null);
    });

    // The chip is a button: captured at the press, its click would go to the capturing
    // element. So it is captured once it moves, and until then, as it is small enough for
    // a quick pointer to leave before the first move, the window hears the pointer.
    function hearChipDrag(on) {
        const set = on ? "addEventListener" : "removeEventListener";
        window[set]("pointermove", onMove, true);
        window[set]("pointerup", onDrop, true);
        window[set]("pointercancel", onCancel, true);
    }
    chip.addEventListener("pointerdown", (event) => {
        dropClick = false;
        if (event.pointerId === drag?.pointerId) endDrag(false);
        if (drag || event.button !== 0 || [chipList, chipClose].includes(event.target)) return;
        press(event, chip, chip);
        hearChipDrag(true);
    });
    // A touch or a pen captures the pressed button by itself; it loses that to the chip's
    // own capture, and the loss bubbles here.
    chip.addEventListener("lostpointercapture", (event) => { if (event.target === chip) onCancel(event); });
    // A drag ends with a click on the chip or its button; one from the keyboard has no `detail`.
    chip.addEventListener("click", (event) => {
        if (!dropClick || !event.detail) return;
        dropClick = false;
        event.stopImmediatePropagation();
    }, true);

    // ── The card's own window ──
    // The card itself moves over, so there is one of it. The window closes itself (its
    // ✕, another Picture-in-Picture window, this page going) or by `popIn`.
    function dress() {
        const out = !!pop;
        Object.assign(card.style, {
            position: out ? "relative" : "fixed", left: "auto", top: "auto", right: "auto", bottom: "auto",
            width: out ? "100%" : `${RUN_CARD_WIDTH}px`,
            maxWidth: out ? "none" : `calc(100vw - ${TOAST_MARGIN * 2}px)`,
            minHeight: out ? "100vh" : "",
            borderWidth: out ? "0" : "1px",
            borderRadius: out ? "0" : `${RADIUS.r3}px`,
        });
        header.style.cursor = out ? "default" : "grab";
        body.style.maxHeight = out ? "none" : "40vh";
    }

    async function popOut() {
        if (pop || popping) return;
        popping = true;
        let win = null;
        try {
            win = await openRunWindow({ width: RUN_CARD_WIDTH, height: Math.max(POPOUT_MIN_HEIGHT, card.offsetHeight) });
        } catch (error) {
            notify({ tier: "warning", message: "The browser did not open the run window", detail: error?.message, source: "run-popout", transient: true });
        }
        popping = false;
        if (!win) return;
        if (!mounted) { win.close(); return; }
        endDrag(false);
        closeRunList();
        runClock(false);
        pop = win;
        popCleared = log.state().cleared || 0;
        win.addEventListener("pagehide", () => { if (pop === win) popIn(); });
        win.document.body.append(card);
        dress();
        status.setPoppedOut(true);
    }

    function popIn() {
        const win = pop;
        if (!win) return;
        closeRunList();
        runClock(false);
        pop = null;
        // No mouseleave came to the page when the card left it.
        hovered = false;
        popButton.style.color = THEME.fg2;
        target.insertBefore(card, chip);
        dress();
        status.setPoppedOut(false);
        place();
        win.close();
    }

    function applySettings(settings = getEditorSettings()) {
        // Another tab's change waits for the drop: nothing moves under the pointer.
        if (drag) { settingsWaiting = true; return; }
        const own = settings?.notifications?.runCard;
        compactSetting = own?.compact === true;
        places = own?.position || { canvas: null, editor: null };
        status.setMode(own?.show);
        draw();
        place();
    }

    applySettings();
    const unsubscribeSettings = subscribeEditorSettings(applySettings);
    const unsubscribe = status.subscribe((placed) => {
        // What is dragged left, or the editor opened or closed around it: the drag is off.
        const held = drag?.el === card ? placed.card : placed.chip || placed.idle;
        if (drag && (!held || placed.surface !== surface)) endDrag(false);
        const moved = placed.surface !== surface;
        surface = placed.surface;
        shown = placed.card;
        chipItem = placed.chip;
        idle = placed.surface === "canvas" ? placed.idle : null;
        failures = placed.toasts.filter((n) => n.run && isRunFailure(n)).sort((a, b) => b.updatedAt - a.updatedAt);
        draw();
        if (moved) place();
        // Off, or a page that let its runs go: nothing more will show in it.
        if (pop && (placed.mode === "off" || (log.state().cleared || 0) > popCleared)) popIn();
    });

    return function cleanup() {
        mounted = false;
        unsubscribe();
        unsubscribeSettings();
        window.removeEventListener("resize", place);
        hearChipDrag(false);
        drag = null;
        popIn();
        closeRunList();
        observer?.disconnect();
        runClock(false);
        shown = null;
        holdCountdown();
        status.setClearance(null);
        card.remove();
        chip.remove();
    };
}
