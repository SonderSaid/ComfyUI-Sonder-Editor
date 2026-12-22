// Where the run card stands (plans/feature-break-c-2026-12.md, Phase 2). Pure.
//
// A place is stored as the nearest window corner and the distance from it, so the
// card keeps to its corner when the window changes size and grows inward from it
// when expanded. A stored place is never rewritten to fit a smaller window: it is
// clamped when drawn, and the card returns to it when the window grows back.
// Null is the default place, the bottom-right corner.
//
// Rects are {left, top, width, height}; viewports and sizes {width, height}.

export const RUN_CARD_CORNERS = Object.freeze(["br", "bl", "tr", "tl"]);

// Past any real display; keeps a damaged stored value from reading as a place.
const MAX_OFFSET = 20000;
// What must stay free under the card before lifted toasts go back there.
const SPARE_BELOW = 40;

/** A stored place as this module writes it, or null for anything else. */
export function normalizePlace(value) {
    const { corner, dx, dy } = value && typeof value === "object" ? value : {};
    const usable = (n) => typeof n === "number" && n >= 0 && n <= MAX_OFFSET;
    if (!RUN_CARD_CORNERS.includes(corner) || !usable(dx) || !usable(dy)) return null;
    return { corner, dx: Math.round(dx), dy: Math.round(dy) };
}

const clamp = (value, max) => Math.max(0, Math.min(value, max));

/** The rect moved inside the window; one larger than it keeps its top left in view. */
export function insideViewport(rect, viewport) {
    return {
        ...rect,
        left: clamp(rect.left, viewport.width - rect.width),
        top: clamp(rect.top, viewport.height - rect.height),
    };
}

/** The place for a card dropped at `rect`: its nearest corner and the distance from it. */
export function toStored(rect, viewport) {
    const right = viewport.width - rect.left - rect.width;
    const bottom = viewport.height - rect.top - rect.height;
    return {
        corner: `${rect.top < bottom ? "t" : "b"}${rect.left < right ? "l" : "r"}`,
        dx: Math.max(0, Math.round(Math.min(rect.left, right))),
        dy: Math.max(0, Math.round(Math.min(rect.top, bottom))),
    };
}

/** Where a card of `size` stands now. `margin` is the default place's distance. */
export function toRect(stored, size, viewport, margin = 16) {
    const { corner, dx, dy } = stored || { corner: "br", dx: margin, dy: margin };
    return insideViewport({
        left: corner[1] === "l" ? dx : viewport.width - dx - size.width,
        top: corner[0] === "t" ? dy : viewport.height - dy - size.height,
        ...size,
    }, viewport);
}

/**
 * The room toasts have around the card, in px: `below` it, `above` it, and how far
 * they `lift` from their corner to start above it. Null when it is out of their
 * column. `column` is the toasts' {left, right, bottom}.
 */
export function stackRoom(card, column, gap) {
    if (card.left >= column.right || card.left + card.width <= column.left) return null;
    const lift = Math.round(column.bottom - card.top + gap);
    return lift > 0 ? { lift, below: Math.round(lift - card.height - 2 * gap), above: Math.round(card.top - gap) } : null;
}

/**
 * How far toasts of this total `height` start above their corner: 0 while they fit
 * under the card, or when neither side holds them and more room is under it.
 * `lifted` toasts come down only with room to spare, so a card or toast that gains
 * a line does not throw them back and forth.
 */
export function stackLift(room, height, lifted) {
    if (!room || height <= room.below - (lifted ? SPARE_BELOW : 0) || room.above < room.below) return 0;
    return room.lift;
}
