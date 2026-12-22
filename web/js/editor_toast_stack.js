// Bottom-right toast-stack presenter for the Sonder Editor notification system.
//
// Page-level chrome: mounted once per page (canvas page from extension.js, tab
// page from tab_entry.js) at page entry, page-lifetime — NOT tied to fullscreen
// enter/exit. Works because fullscreen is a position:fixed overlay on the same
// document.body as the dormant canvas, so one page-level stack serves both.
//
// Shows what the run router (run_status_view.js) places here: every ordinary
// notification, and the run items that are not in the run card. Each toast's DOM
// is `createToastView`, updated in place. Owns its DOM/listeners and returns
// cleanup. No backdrop-filter (durable rule). No keydown listener — dismissal is
// pointer/✕/hover-pause + aria-live; if Esc-dismiss is ever added it MUST go
// through keyboard_ownership.js at PRIORITY.OVERLAY.

import { pause, resume } from "./editor_notifications.js";
import { TOAST_GAP, TOAST_MARGIN, TOAST_MAX_WIDTH, TOAST_Z, createToastView, ensureToastStyle } from "./editor_toast_view.js";
import { stackLift } from "./run_card_geometry.js";
import { runStatus } from "./run_status_view.js";

const EXIT_MS = 180;

export function mountToastStack(target = document.body, { status = runStatus() } = {}) {
    if (!target) return () => {};
    ensureToastStyle();

    const container = document.createElement("div");
    container.setAttribute("data-sonder-toast-stack", "1");
    container.style.cssText = `
        position: fixed;
        right: ${TOAST_MARGIN}px;
        bottom: ${TOAST_MARGIN}px;
        display: flex;
        flex-direction: column;
        align-items: flex-end;
        gap: ${TOAST_GAP}px;
        z-index: ${TOAST_Z};
        pointer-events: none;
        max-width: ${TOAST_MAX_WIDTH}px;
    `;
    target.appendChild(container);

    const views = new Map(); // id -> toast view
    const leaving = new Set(); // elements playing their exit
    let clockTimer = null;
    let hoveredId = null;
    let inCard = null; // the item the run card last held
    let room = null; // around the run card, while it stands in this column
    let lift = 0; // px above the corner, to clear it

    function runClock(active) {
        if (active && clockTimer == null) {
            clockTimer = window.setInterval(() => {
                const now = Date.now();
                for (const view of views.values()) view.tick(now);
            }, 1000);
        } else if (!active && clockTimer != null) {
            window.clearInterval(clockTimer);
            clockTimer = null;
        }
    }

    function createToast(n) {
        // The run card has read it out already.
        const view = createToastView(n, { announced: n.id === inCard });
        // Hover pauses the auto-dismiss countdown (no-op for sticky tiers) and
        // expands long text; leaving collapses + resumes.
        view.el.addEventListener("mouseenter", () => { hoveredId = n.id; view.setExpanded(true); pause(n.id); });
        view.el.addEventListener("mouseleave", () => { hoveredId = null; view.setExpanded(false); resume(n.id); settle(); });
        // Slide-in on next frame (reduced-motion forces fade-only via CSS).
        requestAnimationFrame(() => {
            view.el.style.opacity = "1";
            view.el.style.transform = "translateX(0)";
        });
        return view;
    }

    function removeWithExit(id, view) {
        // An item can leave for the run card while hovered: its countdown goes on.
        if (hoveredId === id) hoveredId = null;
        resume(id);
        view.el.style.opacity = "0";
        view.el.style.transform = "translateX(12px)";
        leaving.add(view.el);
        window.setTimeout(() => { leaving.delete(view.el); view.el.remove(); }, EXIT_MS);
    }

    // Under the run card or above it, by the stack's own height. A toast grows under
    // the pointer: until it leaves, the side stays, or the toast would jump away.
    function settle(next = room) {
        const held = hoveredId && room && next;
        room = next;
        lift = held ? (lift && room.lift) : stackLift(room, container.offsetHeight, lift > 0);
        const bottom = `${TOAST_MARGIN + lift}px`;
        if (container.style.bottom !== bottom) container.style.bottom = bottom;
    }
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(() => settle()) : null;
    observer?.observe(container);

    function render({ toasts, clearance = null, card }) {
        // Reading the stack's height lays out the page: only when the room changed.
        if (clearance !== room) settle(clearance);
        const seen = new Set();
        for (const n of toasts) {
            seen.add(n.id);
            const view = views.get(n.id);
            if (view) view.update(n);
            else views.set(n.id, createToast(n));
        }
        for (const [id, view] of [...views]) {
            if (seen.has(id)) continue;
            views.delete(id);
            removeWithExit(id, view);
        }
        // Oldest first, newest at the bottom. An element already in place is never
        // moved: moving one under the pointer loses the click in progress.
        let next = container.firstChild;
        for (const n of toasts) {
            while (next && leaving.has(next)) next = next.nextSibling;
            const { el } = views.get(n.id);
            if (el === next) next = next.nextSibling;
            else container.insertBefore(el, next);
        }
        // A repeat of the message restarts its countdown: not under the pointer.
        if (hoveredId) pause(hoveredId);
        inCard = card?.id ?? null;
        runClock([...views.values()].some((view) => view.clock()));
    }

    const unsubscribe = status.subscribe(render);

    return function cleanup() {
        unsubscribe();
        observer?.disconnect();
        runClock(false);
        container.remove();
        views.clear();
    };
}
