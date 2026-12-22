"""Toasts update in place (feature break Plan C, Phase 1): a button under the
pointer keeps its element while progress counts, so its click is never lost."""
import pytest

from _mini_dom import run_js

SETUP = r'''
const { mountToastStack } = await import(url('editor_toast_stack.js'));
const status = R.createRunStatusView();
const unmount = mountToastStack(document.body, { status });
const stack = document.body.children.at(-1);
const tick = () => stack.children.map(el => el.textContent);
'''

CASES = {
    "buttons_survive_updates": r'''
let calls = [];
const h = N.notifyProgress({ verb: 'Regenerating thumbnails', message: '0 done', progress: { current: 0, total: 100 },
    actions: [{ label: 'Cancel', variant: 'warning', dismiss: false, fn: () => calls.push('first') }] });
const el = stack.children[0], before = walk(el), cancel = byText(el, 'Cancel'), close = byLabel(el, 'Dismiss');
moves = 0;
for (let i = 1; i <= 100; i++) h.update({ message: `${i} done`, progress: { current: i, total: 100 },
    actions: [{ label: 'Cancel', variant: 'warning', dismiss: false, fn: () => calls.push(i) }] });
assert.deepEqual(walk(el), before, 'the same nodes'); assert.equal(moves, 0, 'none taken out and put back');
assert.ok(byText(el, '100/100')); assert.ok(byText(el, '100 done'));
cancel.fire('click'); assert.deepEqual(calls, [100], 'the latest handler'); assert.equal(stack.children.length, 1);
// A new label or variant makes a new button; the bar leaves with the progress.
h.update({ actions: [{ label: 'Cancel', variant: 'muted', dismiss: false, fn() {} }] });
assert.notEqual(byText(el, 'Cancel'), cancel);
h.resolve({ tier: 'error', message: 'Stopped', actions: null, onRetry: () => calls.push('retry') });
assert.equal(visible(byText(el, '100/100')), false); assert.equal(el.getAttribute('role'), 'alert');
byText(el, 'Retry').fire('click'); assert.equal(calls.at(-1), 'retry');
advance(500); assert.equal(stack.children.length, 0, 'Retry closes its toast');
''',
    "text_and_clock": r'''
const h = N.notifyProgress({ verb: 'Exporting', message: 'Scene 1', detail: 'two lines\nhere' });
const el = stack.children[0], title = byText(el, 'Exporting');
assert.ok(visible(byText(el, 'two lines\nhere'))); assert.ok(byText(el, '0s'));
advance(3000); assert.ok(byText(el, '3s'), 'an uncounted step still moves');
const writes = title.textWrites; h.update({ message: 'Scene 1' });
assert.equal(title.textWrites, writes, 'an unchanged title is not written, so not announced again');
assert.equal(byText(el, '3s').parentNode.getAttribute('aria-live'), 'off');
h.resolve({ message: 'Done', detail: 'Saved' });
assert.ok(byText(el, 'Done')); assert.ok(visible(byText(el, 'Saved'))); assert.equal(timers.size, 1, 'only its own countdown is left');
N.notify({ message: 'Again', source: 's' }); N.notify({ message: 'Again', source: 's' });
assert.ok(visible(byText(stack, '×2')));
''',
    "hover_exit_copy": r'''
let copied = ''; Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText: x => { copied = x; } } }, configurable: true });
const say = () => N.notify({ message: 'Saved', detail: 'a.mp4', source: 's' }); say();
const el = stack.children[0]; el.fire('contextmenu'); assert.equal(copied, 'Saved\na.mp4'); advance(1100);
el.fire('mouseenter'); advance(20000); assert.equal(el.isConnected, true, 'held under the pointer');
say(); advance(20000); assert.equal(el.isConnected, true, 'a repeat does not restart its countdown there');
el.fire('mouseleave'); advance(4500); assert.equal(el.isConnected, false);
// The same item back while its old element still leaves: a fresh element, in order.
let publish; const own = { subscribe: fn => { publish = fn; return () => {}; } };
const off = mountToastStack(document.body, { status: own }); const list = document.body.children.at(-1);
const item = (id) => ({ id, tier: 'info', message: id, count: 1 });
publish({ toasts: [item('a'), item('b')] }); const old = list.children[0];
publish({ toasts: [item('b')] }); publish({ toasts: [item('b'), item('c')] });
assert.equal(list.children[0], old, 'still leaving'); assert.deepEqual(list.children.map(c => c.children[1].children[0].textContent), ['a', 'b', 'c']);
moves = 0; publish({ toasts: [item('b'), item('c')] }); assert.equal(moves, 0, 'nothing moves around it');
advance(200); assert.equal(list.children.length, 2); off();
// A button keeps focus where it was, so Space still plays.
N.notify({ message: 'x', source: 'q', actions: [{ label: 'Go', fn() {} }] });
assert.equal(byText(stack, 'Go').fire('mousedown').defaultPrevented, true); assert.equal(byLabel(stack, 'Dismiss').fire('mousedown').defaultPrevented, true);
''',
    "room": r'''
// The stack stands under the card while it fits there by its own height, else above it.
let publish; const own = { subscribe: fn => { publish = fn; return () => {}; } };
const off = mountToastStack(document.body, { status: own }); const list = document.body.children.at(-1);
const item = (id) => ({ id, tier: 'error', message: id, count: 1 }); const toasts = [item('a'), item('b')];
const bottom = () => Number.parseFloat(list.style.bottom), grow = (h) => { list.offsetHeight = h; observed(list); };
const room = { lift: 400, below: 200, above: 500 };
publish({ toasts }); assert.equal(bottom(), 16); publish({ toasts, clearance: room }); assert.equal(bottom(), 16);
grow(200); assert.equal(bottom(), 16); grow(214); assert.equal(bottom(), 416, 'a third toast does not fit');
grow(190); assert.equal(bottom(), 416, 'no going back and forth'); grow(160); assert.equal(bottom(), 16);
// A toast that grows under the pointer stays; the side is chosen when it leaves.
const el = list.children[0]; el.fire('mouseenter'); grow(300); assert.equal(bottom(), 16); el.fire('mouseleave'); assert.equal(bottom(), 416);
el.fire('mouseenter'); publish({ toasts, clearance: { ...room, lift: 414 } }); assert.equal(bottom(), 430, 'it still follows the card'); grow(20); assert.equal(bottom(), 430);
publish({ toasts, clearance: null }); assert.equal(bottom(), 16, 'the card left'); publish({ toasts, clearance: { lift: 108, below: -8, above: 700 } }); assert.equal(bottom(), 124, 'and one that appears under the pointer is cleared'); off();
assert.equal(observers.size, 1, 'only the first stack still watches');
''',
    "order_and_corner": r'''
// An older failure that leaves the run card goes above newer toasts, which stay put.
const d = driver(); d.applyRecord(running('a', 1)); d.applyRecord(failed('a', 2));
advance(10); N.notifyWarning('later', { source: 'w' });
const later = stack.children[0]; assert.equal(stack.children.length, 1, 'the card holds the failure');
moves = 0; d.applyRecord(running('b', 1));
assert.deepEqual(stack.children.map(c => !!byText(c, 'Failed in VAEDecode')), [true, false]);
assert.equal(stack.children[1], later);
// The card has read that failure out: its toast is not announced again.
assert.deepEqual([stack.children[0].getAttribute('role'), stack.children[0].getAttribute('aria-live')], ['group', null]);
assert.equal(later.getAttribute('role'), 'status');
status.setClearance({ lift: 88, below: -8, above: 700 }); assert.equal(stack.style.bottom, '104px'); status.setClearance(null); assert.equal(stack.style.bottom, '16px');
unmount(); assert.equal(document.body.children.length, 0);
''',
}


@pytest.mark.parametrize("name", CASES)
def test_toasts_update_in_place(tmp_path, name):
    run_js(SETUP + CASES[name], tmp_path, name)
