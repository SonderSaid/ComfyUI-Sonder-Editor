// One notification's DOM, built once and updated in place. Shared by the toast
// stack (`editor_toast_stack.js`) and the run card (`run_card.js`).
//
// A running operation updates several times a second. Rebuilding its buttons on
// each update replaced the one under the pointer between press and release, and
// the click was lost; so nodes are kept, and a write happens only when a value
// changed. That also keeps a screen reader from repeating an unchanged toast.
// Theme-only via editor_theme.js.

import { dismiss, formatElapsed, formatProgress, progressFraction } from "./editor_notifications.js";
import { THEME, TYPE, RADIUS, FONT, MOTION, chromeButtonCss } from "./editor_theme.js";

const STYLE_ID = "sonder-toast-stack-style";
// Above the gallery inspect overlay (99999) + gallery modals (100001/100002),
// the extension.js notice (100000) and the fullscreen overlay (9999).
export const TOAST_Z = 1000100;
// The page corner toasts and the run card share, and the space between them.
export const TOAST_MARGIN = 16;
export const TOAST_GAP = 8;
export const TOAST_MAX_WIDTH = 360;

export function tierAccent(tier) {
    switch (tier) {
        case "success": return THEME.statusCompleted;
        case "warning": return THEME.statusPending;
        case "error": return THEME.statusFailed;
        case "progress":
        case "info":
        default: return THEME.accent;
    }
}

export function ensureToastStyle(doc = document) {
    if (doc.getElementById(STYLE_ID)) return;
    const style = doc.createElement("style");
    style.id = STYLE_ID;
    style.textContent = `
        @keyframes sonder-toast-indet {
            0% { left: -40%; }
            100% { left: 100%; }
        }
        .sonder-toast { transition: opacity ${MOTION.dur} ${MOTION.ease}, transform ${MOTION.dur} ${MOTION.ease}; }
        @media (prefers-reduced-motion: reduce) {
            .sonder-toast { transition: opacity 120ms linear !important; transform: none !important; }
            .sonder-toast-indet-fill { animation: none !important; }
        }
    `;
    (doc.head || doc.documentElement).appendChild(style);
}

export function setText(node, text) {
    const next = String(text ?? "");
    if (node.textContent !== next) node.textContent = next;
}

export function setShown(node, shown, display = "block") {
    const next = shown ? display : "none";
    if (node.style.display !== next) node.style.display = next;
}

function setAttr(node, name, value) {
    if (node.getAttribute(name) !== value) node.setAttribute(name, value);
}

// A pointer click leaves focus where it was, so Space still plays the timeline
// after one instead of pressing the button again; Tab still reaches the button.
export function keepFocusOnPointer(button) {
    button.addEventListener("mousedown", (event) => event.preventDefault());
}

/** Announced politely, or at once for an error; a progress row inside stays silent. */
export function setLiveRegion(node, tier) {
    const isError = tier === "error";
    setAttr(node, "role", isError ? "alert" : "status");
    setAttr(node, "aria-live", isError ? "assertive" : "polite");
}

/** The notification as text, for right-click copy. */
export function notificationText(n) {
    return [n.verb ? `${n.verb}: ${n.message}` : n.message, n.detail].filter(Boolean).join("\n");
}

/** `view`: the window the user clicked in; only a focused one may copy. */
export function copyText(text, view = globalThis) {
    if (!text) return;
    try {
        if (view.navigator.clipboard?.writeText) {
            view.navigator.clipboard.writeText(text);
            return;
        }
    } catch (_) {}
    try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none;";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
    } catch (_) {}
}

export function flashCopied(el) {
    if (el._copiedBadge) el._copiedBadge.remove();
    const badge = document.createElement("div");
    badge.textContent = "Copied";
    badge.style.cssText = `position:absolute; top:6px; right:26px; font-size:${TYPE.t10}px; color:${THEME.statusCompleted}; background:${THEME.bg0}; border:1px solid ${THEME.line2}; border-radius:${RADIUS.r1}px; padding:1px 6px; pointer-events:none; opacity:1; transition:opacity 200ms ease;`;
    el.appendChild(badge);
    el._copiedBadge = badge;
    window.setTimeout(() => { badge.style.opacity = "0"; }, 700);
    window.setTimeout(() => { if (badge.parentNode) badge.remove(); if (el._copiedBadge === badge) el._copiedBadge = null; }, 1000);
}

/** A header icon button (✕, collapse). `size` is the glyph's, in px. */
export function makeIconButton(glyph, label, onClick, { size = TYPE.t12, padding = "2px 2px" } = {}) {
    const button = document.createElement("button");
    button.type = "button";
    button.setAttribute("aria-label", label);
    button.textContent = glyph;
    button.style.cssText = `flex:0 0 auto; appearance:none; background:transparent; border:none; color:${THEME.fg2}; cursor:pointer; font-size:${size}px; line-height:1; padding:${padding}; border-radius:${RADIUS.r1}px;`;
    button.addEventListener("mouseenter", () => { button.style.color = THEME.fg0; });
    button.addEventListener("mouseleave", () => { button.style.color = THEME.fg2; });
    button.addEventListener("click", onClick);
    keepFocusOnPointer(button);
    return button;
}

/** Whether this item shows an elapsed clock: any progress with no count, or one that says when it began. */
export function hasClock(n) {
    return n.tier === "progress" && (formatProgress(n.progress) == null || !!n.startedAt);
}

export const elapsedText = (n, now = Date.now()) => formatElapsed(now - (n.startedAt || n.createdAt));

/** Bar, count and clock. `update(n)` keeps its nodes; `tick()` moves the clock. */
export function createProgressRow() {
    const wrap = document.createElement("div");
    // The numbers move several times a second: never announced.
    wrap.setAttribute("aria-live", "off");
    wrap.style.cssText = `margin-top:7px; display:flex; align-items:center; gap:8px;`;
    const track = document.createElement("div");
    track.style.cssText = `position:relative; flex:1 1 auto; height:4px; background:${THEME.bg4}; border-radius:999px; overflow:hidden;`;
    const fill = document.createElement("div");
    track.appendChild(fill);
    const labelCss = `flex:0 0 auto; font-size:${TYPE.t10}px; font-variant-numeric:tabular-nums; color:${THEME.fg2};`;
    const count = document.createElement("span");
    count.style.cssText = labelCss;
    const clock = document.createElement("span");
    clock.style.cssText = labelCss;
    wrap.append(track, count, clock);

    let current = null;
    let fillKind = "";

    function tick(now = Date.now()) {
        if (current && hasClock(current)) setText(clock, elapsedText(current, now));
    }

    function update(n) {
        current = n;
        const running = n.tier === "progress";
        setShown(wrap, running, "flex");
        if (!running) return;
        const accent = tierAccent(n.tier);
        const fraction = progressFraction(n.progress);
        const kind = fraction == null ? "indeterminate" : "determinate";
        if (kind !== fillKind) {
            fillKind = kind;
            if (fraction == null) {
                fill.className = "sonder-toast-indet-fill";
                fill.style.cssText = `position:absolute; top:0; bottom:0; width:40%; background:${accent}; border-radius:999px; animation:sonder-toast-indet 1.1s ${MOTION.ease} infinite;`;
            } else {
                fill.className = "";
                fill.style.cssText = `position:absolute; left:0; top:0; bottom:0; width:0%; background:${accent}; border-radius:999px; transition:width ${MOTION.dur} ${MOTION.ease};`;
            }
        }
        if (fraction != null) {
            const width = `${Math.round(fraction * 100)}%`;
            if (fill.style.width !== width) fill.style.width = width;
        }
        const label = formatProgress(n.progress);
        setShown(count, label != null, "inline");
        setText(count, label ?? "");
        setShown(clock, hasClock(n), "inline");
        tick();
    }

    return { el: wrap, update, tick };
}

// Retry on an error, then the notification's own actions.
function actionsOf(n) {
    const actions = [];
    if (n.tier === "error" && typeof n.onRetry === "function") {
        actions.push({ label: "Retry", variant: "active", fn: () => { try { n.onRetry(); } finally { dismiss(n.id); } } });
    }
    for (const a of Array.isArray(n.actions) ? n.actions : []) {
        if (!a || typeof a.fn !== "function" || !a.label) continue;
        actions.push({
            label: a.label,
            variant: a.variant || "muted",
            fn: () => { try { a.fn(); } finally { if (a.dismiss !== false) dismiss(n.id); } },
        });
    }
    return actions;
}

/**
 * A toast. `update(n)` shows the notification's current state; `setExpanded`
 * shows long text in full with bounded scroll (the stack does so on hover, so a
 * long ffmpeg error stays readable); `tick()` moves the clock. `announced`: the
 * item was already on screen, so its toast is not read out again.
 */
export function createToastView(first, { announced = false } = {}) {
    let current = first;
    let tier = null;
    let expanded = false;
    let actions = [];
    let actionsShape = "";

    const el = document.createElement("div");
    el.className = "sonder-toast";
    el.style.cssText = `
        position: relative;
        pointer-events: auto;
        box-sizing: border-box;
        min-width: 240px;
        max-width: ${TOAST_MAX_WIDTH}px;
        background: ${THEME.bg2};
        border: 1px solid ${THEME.line2};
        border-radius: ${RADIUS.r3}px;
        box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
        padding: 9px 11px 9px 14px;
        font-family: ${FONT.sans};
        color: ${THEME.fg1};
        overflow: hidden;
        opacity: 0;
        transform: translateX(12px);
    `;
    const bar = document.createElement("span");
    bar.style.cssText = `position:absolute; left:0; top:0; bottom:0; width:3px;`;

    const header = document.createElement("div");
    header.style.cssText = `display:flex; align-items:center; gap:8px;`;
    const title = document.createElement("span");
    title.style.cssText = `flex:1 1 auto; min-width:0; font-size:${TYPE.t12}px; font-weight:${TYPE.fwBold}; color:${THEME.fg0};`;
    const badge = document.createElement("span");
    badge.style.cssText = `flex:0 0 auto; font-size:${TYPE.t10}px; font-weight:${TYPE.fwMed}; color:${THEME.fg2}; background:${THEME.bg3}; border:1px solid ${THEME.line2}; border-radius:${RADIUS.r1}px; padding:0 5px; line-height:16px;`;
    const close = makeIconButton("✕", "Dismiss", () => dismiss(current.id));
    header.append(title, badge, close);

    // pre-line: a detail's lines (a run receipt, a list of problems) stay lines.
    const message = document.createElement("div");
    message.style.cssText = `margin-top:3px; font-size:${TYPE.t11}px; color:${THEME.fg1}; word-break:break-word; white-space:pre-line;`;
    const detail = document.createElement("div");
    detail.style.cssText = `margin-top:2px; font-size:${TYPE.t10}px; color:${THEME.fg2}; word-break:break-word; white-space:pre-line;`;
    const progress = createProgressRow();
    const row = document.createElement("div");
    row.style.cssText = `margin-top:8px; display:flex; gap:6px; justify-content:flex-end;`;
    el.append(bar, header, message, detail, progress.el, row);

    function applyExpand() {
        title.style.display = "block";
        title.style.whiteSpace = expanded ? "normal" : "nowrap";
        title.style.overflow = expanded ? "auto" : "hidden";
        title.style.textOverflow = expanded ? "clip" : "ellipsis";
        title.style.wordBreak = expanded ? "break-word" : "normal";
        title.style.maxHeight = expanded ? "30vh" : "";
        // Two lines until hovered.
        const shown = !!message.textContent;
        setShown(message, shown, expanded ? "block" : "-webkit-box");
        message.style.webkitBoxOrient = expanded ? "" : "vertical";
        message.style.webkitLineClamp = expanded ? "" : "2";
        message.style.maxHeight = expanded ? "40vh" : "";
        message.style.overflowY = expanded ? "auto" : "hidden";
    }

    function update(n) {
        current = n;
        if (tier !== n.tier) {
            const quiet = announced && tier === null;
            tier = n.tier;
            bar.style.background = tierAccent(tier);
            if (quiet) el.setAttribute("role", "group");
            else setLiveRegion(el, tier);
        }
        setText(title, n.verb || n.message || "");
        setShown(badge, n.count > 1, "inline");
        setText(badge, n.count > 1 ? `×${n.count}` : "");
        // The message is the title when there is no verb; the detail then takes its place.
        const had = !!message.textContent;
        setText(message, (n.verb ? n.message : n.detail) || "");
        if (had !== !!message.textContent) applyExpand();
        setText(detail, n.verb && n.detail ? n.detail : "");
        setShown(detail, !!detail.textContent);
        progress.update(n);

        actions = actionsOf(n);
        const shape = JSON.stringify(actions.map((a) => [a.label, a.variant]));
        if (shape !== actionsShape) {
            actionsShape = shape;
            row.replaceChildren(...actions.map((a, index) => {
                const button = document.createElement("button");
                button.type = "button";
                button.textContent = a.label;
                button.style.cssText = chromeButtonCss({ variant: a.variant, padding: "3px 9px", fontSize: `${TYPE.t10}px` });
                // The latest handler, whatever the item has become since.
                button.addEventListener("click", () => actions[index]?.fn());
                keepFocusOnPointer(button);
                return button;
            }));
        }
        setShown(row, actions.length > 0, "flex");
        const hint = [n.detail, "Hover to expand · right-click to copy"].filter(Boolean).join("\n\n");
        if (el.title !== hint) el.title = hint;
    }

    el.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        copyText(notificationText(current));
        flashCopied(el);
    });
    update(first);
    applyExpand();

    return {
        el,
        update,
        tick: progress.tick,
        clock: () => hasClock(current),
        setExpanded(next) { expanded = !!next; applyExpand(); },
    };
}
