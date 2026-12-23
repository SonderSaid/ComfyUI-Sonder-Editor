// Where a dragged or keyed job goes among the waiting ones. Pure, for `jobs_panel.js`.

/** The place at height `y` between `rects` ({top, height}, in order): how many are above it. */
export function dropIndex(rects, y) {
    let index = 0;
    for (const { top, height } of rects) if (y > top + height / 2) index += 1;
    return index;
}

/**
 * Job `id` of `ids` put at `index` among the others: `{ before, ids }`, the id it now
 * stands before (null: last) and the new order, or null when nothing changes.
 */
export function moveRequest(ids, id, index) {
    const from = ids.indexOf(id);
    if (from < 0) return null;
    const others = ids.filter((other) => other !== id);
    const at = Math.max(0, Math.min(others.length, index));
    if (at === from) return null;
    return { before: others[at] ?? null, ids: [...others.slice(0, at), id, ...others.slice(at)] };
}
