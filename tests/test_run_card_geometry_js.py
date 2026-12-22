"""Where the run card stands (feature break Plan C, Phase 2): pure geometry."""
from _mini_dom import run_js


def test_a_place_round_trips_clamps_and_survives_bad_values(tmp_path):
    run_js(r'''
const G = await import(url('run_card_geometry.js'));
const size = { width: 300, height: 100 }, view = { width: 1300, height: 900 };
const spots = { tl: [20, 30], tr: [980, 30], bl: [20, 770], br: [980, 770] };
for (const [corner, [left, top]] of Object.entries(spots)) {
    const place = G.toStored({ left, top, ...size }, view);
    assert.deepEqual(place, { corner, dx: 20, dy: 30 });
    assert.deepEqual(G.normalizePlace(JSON.parse(JSON.stringify(place))), place);
    assert.deepEqual(G.toRect(place, size, view), { left, top, ...size });
    // Taller: it grows away from its corner.
    assert.equal(G.toRect(place, { width: 300, height: 200 }, view).top, corner[0] === 't' ? 30 : 670);
    // A wider window keeps the corner; a smaller one keeps the card inside it.
    assert.equal(G.toRect(place, size, { width: 2000, height: 900 }).left, corner[1] === 'l' ? 20 : 1680);
    for (const small of [{ width: 310, height: 110 }, { width: 200, height: 50 }]) {
        const r = G.toRect({ ...place, dx: 600, dy: 400 }, size, small);
        assert.ok(r.left >= 0 && r.top >= 0 && (r.left + 300 <= small.width || r.left === 0) && (r.top + 100 <= small.height || r.top === 0));
    }
}
assert.deepEqual(G.toRect(null, size, view, 16), { left: 984, top: 784, ...size });
for (const bad of [null, 5, 'br', [], {}, { corner: 'xx', dx: 1, dy: 1 }, { corner: 'br', dx: '1', dy: 1 }, { corner: 'br', dx: -1, dy: 1 },
    { corner: 'br', dx: NaN, dy: 1 }, { corner: 'br', dx: 1, dy: Infinity }, { corner: 'br', dx: 1 }]) assert.equal(G.normalizePlace(bad), null);
assert.deepEqual(G.normalizePlace({ corner: 'tl', dx: 1.6, dy: 0, extra: 1 }), { corner: 'tl', dx: 2, dy: 0 });
// Toasts stand in a 360 px column at the bottom right.
const column = { left: 924, right: 1284, bottom: 884 };
const room = (left, top, height = 100) => G.stackRoom({ left, top, width: 300, height }, column, 8);
assert.deepEqual(room(984, 784), { lift: 108, below: -8, above: 776 }, 'the default place');
assert.deepEqual(room(700, 584), { lift: 308, below: 192, above: 576 }, 'partly in the column');
assert.equal(room(600, 784), null, 'beside it'); assert.equal(room(1284, 784), null); assert.equal(room(984, 893), null, 'lower than they start');
// Whatever the height and place: no overlap while either side holds the stack.
for (let top = 0; top <= 800; top += 10) for (const height of [66, 140, 214, 288, 400]) for (const lifted of [true, false]) {
    const r = room(984, top), lift = G.stackLift(r, height, lifted);
    if (height > r.below && height > r.above) continue;
    const end = column.bottom - lift, start = end - height;
    assert.ok(end <= top - 8 || start >= top + 108, `${top} ${height} ${lifted}`);
    if (height <= r.above) assert.ok(start >= 0);
}
assert.equal(G.stackLift(null, 500, true), 0);
const mid = room(984, 600); assert.equal(mid.below, 176);
assert.deepEqual([G.stackLift(mid, 150, false), G.stackLift(mid, 150, true), G.stackLift(mid, 130, true)], [0, 292, 0], 'lifted toasts wait for room to spare');
assert.equal(G.stackLift(room(984, 100, 200), 700, true), 0, 'neither side holds them: the larger one');
''', tmp_path, "geometry")
