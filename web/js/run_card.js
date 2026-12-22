// The run card: this page's run, in a place and size of its own
// (plans/feature-break-c-2026-12.md, Phase 1).
//
// A presenter of the notification Core through `run_status_view.js`, mounted once
// per page beside the toast stack. It shows the one item the router places in the
// card, full or on one line, and on the canvas a chip while the card is hidden (the
// editor views have the pill in their top bar). It owns its DOM and listeners and returns
// cleanup; whether it shows, and for which batch, is the router's.

import { formatProgress, pause, resume } from "./editor_notifications.js";
import { getEditorSettings, subscribeEditorSettings, updateEditorSettings } from "./editor_settings.js";
import {
    TOAST_MARGIN, TOAST_Z, copyText, createProgressRow, elapsedText, ensureToastStyle, flashCopied, hasClock,
    keepFocusOnPointer, makeIconButton, notificationText, setLiveRegion, setShown, setText, tierAccent,
} from "./editor_toast_view.js";
import { FONT, RADIUS, THEME, TYPE, statusPillCss } from "./editor_theme.js";
import { isRunFailure, runStatus } from "./run_status_view.js";

export const RUN_CARD_WIDTH = 300;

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

export function mountRunCard(target = document.body, { status = runStatus() } = {}) {
    if (!target) return () => {};
    ensureToastStyle();

    const corner = `position:fixed; right:${TOAST_MARGIN}px; bottom:${TOAST_MARGIN}px; z-index:${TOAST_Z}; box-sizing:border-box;`;

    const card = document.createElement("div");
    card.setAttribute("data-sonder-run-card", "1");
    card.style.cssText = `
        ${corner}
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
    header.style.cssText = `display:flex; align-items:flex-start; gap:6px;`;
    const title = document.createElement("span");
    title.style.cssText = `flex:1 1 auto; min-width:0; font-size:${TYPE.t12}px; font-weight:${TYPE.fwBold}; color:${THEME.fg0}; overflow:hidden; text-overflow:ellipsis;`;
    const meta = document.createElement("span");
    meta.setAttribute("aria-live", "off");
    meta.style.cssText = `flex:0 0 auto; font-size:${TYPE.t10}px; line-height:16px; font-variant-numeric:tabular-nums; color:${THEME.fg2}; white-space:nowrap;`;
    const sizeButton = makeIconButton("▾", "Collapse", () => toggleSize(), { size: TYPE.t16, padding: "0 5px" });
    const closeButton = makeIconButton("✕", "Hide", () => status.hideCard(), { padding: "2px 4px" });
    header.append(title, meta, sizeButton, closeButton);
    const body = document.createElement("div");
    body.style.cssText = `max-height:40vh; overflow-y:auto;`;
    const message = document.createElement("div");
    message.style.cssText = `margin-top:3px; font-size:${TYPE.t11}px; color:${THEME.fg1}; word-break:break-word; white-space:pre-line;`;
    const detail = document.createElement("div");
    detail.style.cssText = `margin-top:2px; font-size:${TYPE.t10}px; color:${THEME.fg2}; word-break:break-word; white-space:pre-line;`;
    body.append(message, detail);
    const progress = createProgressRow();
    card.append(bar, header, body, progress.el);

    const chip = document.createElement("button");
    chip.type = "button";
    chip.setAttribute("data-sonder-run-chip", "1");
    chip.style.cssText = `${statusPillCss({ state: "progress", padding: "4px 9px" })}${corner} display:none; cursor:pointer; font-variant-numeric:tabular-nums; max-width:${RUN_CARD_WIDTH}px;`;
    const dot = document.createElement("span");
    dot.style.cssText = `width:6px; height:6px; border-radius:999px; background:var(--sonder-status-color); flex:0 0 auto;`;
    const chipLabel = document.createElement("span");
    chipLabel.style.cssText = `overflow:hidden; text-overflow:ellipsis; white-space:nowrap;`;
    chip.append(dot, chipLabel);
    // The chip appears where the collapsed card's ✕ was: the second click of a
    // double-click on it must not bring the card back.
    chip.addEventListener("click", (event) => { if (!(event.detail > 1)) status.showCard(); });
    keepFocusOnPointer(chip);
    target.append(card, chip);

    let compactSetting = false;
    let shown = null;         // the item in the card
    let chipItem = null;
    let hovered = false;
    let pausedId = null;      // the result whose countdown the pointer holds
    let failureSize = null;   // { id, compact }: a failure the user resized
    let clockTimer = null;
    let tier = null;

    // A failure opens in full whatever the remembered size, and resizing it is
    // for that failure only.
    const isCompact = (n) => (isRunFailure(n)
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

    // The countdown the pointer holds is the shown item's, and no other's: an
    // item that leaves the card while hovered must still expire.
    function holdCountdown() {
        const id = hovered && shown ? shown.id : null;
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
        if (active && clockTimer == null) clockTimer = window.setInterval(tick, 1000);
        else if (!active && clockTimer != null) {
            window.clearInterval(clockTimer);
            clockTimer = null;
        }
    }

    function draw() {
        const n = shown;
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
            setShown(body, !compact);
            progress.update(n);
            if (compact) setShown(progress.el, false);
            setText(sizeButton, compact ? "▴" : "▾");
            const sizeLabel = compact ? "Expand" : "Collapse";
            sizeButton.setAttribute("aria-label", sizeLabel);
            sizeButton.title = sizeLabel;
            closeButton.setAttribute("aria-label", live ? "Hide" : "Dismiss");
            closeButton.title = live ? "Hide until these runs finish" : "Dismiss";
            const hint = compact ? `${notificationText(n)}\n\nRight-click to copy` : "Right-click to copy";
            if (card.title !== hint) card.title = hint;
        } else {
            // No mouseleave comes from an element that disappears.
            hovered = false;
        }
        setShown(card, !!n);
        if (chipItem) {
            setText(chipLabel, chipText(chipItem));
            const hint = `${notificationText(chipItem)}\n\nClick to show the run card`;
            if (chip.title !== hint) chip.title = hint;
        }
        setShown(chip, !!chipItem, "inline-flex");
        holdCountdown();
        runClock([n, chipItem].some((item) => item && hasClock(item)));
    }

    card.addEventListener("mouseenter", () => { hovered = true; holdCountdown(); });
    card.addEventListener("mouseleave", () => { hovered = false; holdCountdown(); });
    card.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        if (!shown) return;
        copyText(notificationText(shown));
        flashCopied(card);
    });

    // Toasts start above whatever stands in their corner.
    const measure = () => status.setInset((shown && card.offsetHeight) || (chipItem && chip.offsetHeight) || 0);
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    observer?.observe(card);
    observer?.observe(chip);

    function applySettings(settings = getEditorSettings()) {
        const own = settings?.notifications?.runCard;
        compactSetting = own?.compact === true;
        status.setMode(own?.show);
        draw();
    }

    applySettings();
    const unsubscribeSettings = subscribeEditorSettings(applySettings);
    const unsubscribe = status.subscribe((placed) => {
        shown = placed.card;
        chipItem = placed.chip;
        draw();
    });

    return function cleanup() {
        unsubscribe();
        unsubscribeSettings();
        observer?.disconnect();
        runClock(false);
        shown = null;
        holdCountdown();
        status.setInset(0);
        card.remove();
        chip.remove();
    };
}
