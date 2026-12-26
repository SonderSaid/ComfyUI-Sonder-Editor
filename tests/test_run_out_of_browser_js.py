"""A run outside its page (feature break Plan C, Phase 4) over the real Core, driver,
log, router, card and settings: the card in its own window, the tab's title, and the
browser's notification. What a browser does with them is checked in the running editor."""
import re

import pytest

from _mini_dom import ROOT, run_js

SETUP = r'''
const S = await import(url('editor_settings.js'));
const T = await import(url('page_title.js'));
const Y = await import(url('run_system_notice.js'));
const { mountRunCard } = await import(url('run_card.js'));
const log = L.createRunLog(), status = R.createRunStatusView({ log });
let at = null; status.subscribe(p => { at = p; });
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
const make = (extra = {}) => driver({ log, ...extra });
const receipt = { receipt: { windows: [{ editor: '1', scene_name: 'Scene 4', generation_start: 0, generation_end: 49, fps: 24 }], jobs: [], requested: [], modes: [] } };
Object.assign(document, { visibilityState: 'visible', listeners: {}, addEventListener(k, f) { (this.listeners[k] ||= []).push(f); }, removeEventListener(k, f) { this.listeners[k] = this.listeners[k].filter(g => g !== f); } });
const see = (seen) => { document.visibilityState = seen ? 'visible' : 'hidden'; for (const f of document.listeners.visibilitychange || []) f(); };
'''

POPOUT = r'''
// Document Picture-in-Picture: one window, opened from a click, telling its page when it goes.
const windows = []; let refuse = null;
window.documentPictureInPicture = { requestWindow: async (size) => { if (refuse) throw new Error(refuse); const heads = [];
    const win = { size, closed: false, intervals: 0, listeners: {}, document: { head: new El('head'), body: new El('body'), createElement: tag => new El(tag), getElementById: () => null },
        addEventListener(k, f) { (this.listeners[k] ||= []).push(f); }, close() { if (this.closed) return; this.closed = true; for (const f of this.listeners.pagehide || []) f(); },
        setInterval(f, ms) { this.intervals += 1; return setInterval(f, ms); }, clearInterval(id) { this.intervals -= 1; clearInterval(id); }, navigator: { clipboard: { writeText: x => { win.copied = x; } } } };
    windows.push(win); return win; } };
const unmount = mountRunCard(document.body, { status, log });
const [card, chip] = document.body.children, chipText = () => visible(chip) && chip.children[0].textContent;
const popOut = async () => { byLabel(card, 'Pop out').fire('click'); await settle(); return windows.at(-1); };
'''

CASES = {
    "pop_out_and_back": POPOUT + r'''
const d = make(); d.applyRecord({ ...running('a', 1), ...receipt }); d.applyRecord(rec('b', 1, 'queued')); card.offsetHeight = 96; card.fire('mouseenter');
assert.ok(visible(byLabel(card, 'Pop out'))); byLabel(card, 'Pop out').fire('click'); byLabel(card, 'Pop out').fire('click'); await settle();
assert.equal(windows.length, 1, 'a second click opens no other'); const win = windows[0]; assert.deepEqual(win.size, { width: 300, height: 130 });
assert.equal(card.parentNode, win.document.body); assert.deepEqual([card.style.position, card.style.right, card.style.width], ['relative', 'auto', '100%']);
assert.equal(win.document.head.children.length, 2, 'its fonts and its animation');
for (const label of ['Runs', 'Pop out', 'Collapse', 'Hide']) assert.equal(visible(byLabel(card, label)), false, label);
assert.equal(at.live, false, 'nothing to show or hide in the page'); assert.equal(at.clearance, null, 'and nothing for its toasts to clear');
card.fire('mouseenter');
// It moves with the run by its own window's clock, and is not dragged.
assert.equal(win.intervals, 1); advance(2000); assert.ok(byText(card, '2s'));
card.children[1].fire('pointerdown', { pointerId: 1, button: 0, clientX: 5, clientY: 5 }); card.children[1].fire('pointermove', { pointerId: 1, buttons: 1, clientX: 90, clientY: 90 });
assert.equal(card.style.transform, '');
card.fire('contextmenu'); assert.match(win.copied, /^Rendering frames: /, 'copied through the window that has the focus');
// Between runs it keeps the last one, and takes the next batch.
d.applyRecord(rec('b', 2, 'removed')); d.applyRecord({ ...done('a', 3), ...receipt }); assert.ok(byText(card, 'Take landed on the timeline')); assert.equal(at.toasts.filter(n => n.run?.kind === 'landed').length, 0);
advance(6000); assert.equal(at.card, null); assert.ok(visible(card)); assert.ok(byText(card, 'Take landed on the timeline')); assert.match(card.textContent, /Ended [\s\S]*Scene 4 · In 0/); assert.equal(win.intervals, 0);
assert.ok(visible(chip), 'the canvas keeps its way to the list');
d.applyRecord(running('c', 1)); assert.ok(byText(card, 'Rendering frames')); assert.equal(chipText(), 'Runs', 'also while one goes'); assert.equal(win.intervals, 1);
// The chip left in the page drags; the card in its window stays put, and comes back to the shared place.
chip.offsetWidth = 60; chip.offsetHeight = 26; observed(chip); chip.fire('pointerdown', { pointerId: 1, button: 0, clientX: 980, clientY: 870, target: chip.children[0] });
window.fire('pointermove', { pointerId: 1, clientX: 60, clientY: 40 }); window.fire('pointerup', { pointerId: 1 }); assert.equal(card.style.transform, '');
const { corner } = S.getEditorSettings().notifications.runCard.position.canvas; assert.equal(corner, 'tl'); S.updateEditorSettings({ notifications: { runCard: { position: { canvas: null } } } });
// Closing it brings the card back where it was.
card.style.right = 'auto'; win.close(); assert.equal(win.intervals, 0); assert.deepEqual(document.body.children, [card, chip]);
assert.deepEqual([card.style.position, card.style.right, card.style.bottom, card.style.width], ['fixed', '16px', '16px', '300px']);
assert.ok(visible(byLabel(card, 'Pop out'))); assert.ok(visible(byLabel(card, 'Hide'))); assert.equal(at.live, true); advance(1000); assert.ok(byText(card, '1s'));
''',
    "pop_out_modes": POPOUT + r'''
// A collapsed card has no room for the button; the window shows it in full, a hidden batch too.
const d = make(); d.applyRecord({ ...running('a', 1), ...receipt }); byLabel(card, 'Collapse').fire('click'); assert.equal(visible(byLabel(card, 'Pop out')), false); byLabel(card, 'Expand').fire('click');
let win = await popOut(); S.updateEditorSettings({ notifications: { runCard: { compact: true } } }); assert.ok(visible(byText(card, 'In 0 · Out 49 (49) · Live selection'))); S.updateEditorSettings({ notifications: { runCard: { compact: false } } });
S.updateEditorSettings({ notifications: { runCard: { show: 'pill' } } }); assert.ok(at.card, 'Pill Only keeps it'); assert.equal(win.closed, false);
status.setSurface('editor'); assert.ok(at.card); assert.equal(at.pill.id, at.card.id); status.setSurface('canvas');
// Off, and a page that lets its runs go, close it.
S.updateEditorSettings({ notifications: { runCard: { show: 'off' } } }); assert.ok(win.closed); assert.equal(card.parentNode, document.body); assert.equal(at.poppedOut, false); assert.equal(visible(card), false);
S.updateEditorSettings({ notifications: { runCard: { show: 'card' } } }); assert.ok(visible(card)); win = await popOut(); assert.equal(win.closed, false);
d.destroy(); advance(10); assert.ok(win.closed); assert.equal(visible(card), false);
const e = make(); e.applyRecord(running('z', 1)); win = await popOut();
unmount(); assert.ok(win.closed); assert.equal(document.body.children.length, 0);
''',
    "pop_out_failures": POPOUT + r'''
// An earlier run's failure stands as a toast in the page, which nobody sees: the window names it.
const d = make(); for (const k of ['a', 'b', 'c']) d.applyRecord({ ...running(k, 1), ...receipt }); const win = await popOut();
const names = () => walk(card).find(n => n.textContent.startsWith('Earlier: ') && !n.children.length && visible(n))?.textContent;
assert.equal(names(), undefined); d.applyRecord(done('a', 2)); assert.equal(names(), undefined, 'a take that landed is no news'); d.applyRecord(failed('b', 2)); assert.equal(names(), 'Earlier: Failed in VAEDecode'); assert.ok(byText(card, 'Rendering frames'));
d.applyRecord(done('c', 2)); advance(6000); assert.ok(byText(card, 'Take landed on the timeline')); assert.equal(names(), 'Earlier: Failed in VAEDecode');
N.notify({ tier: 'error', message: 'Export failed', source: 'x' }); assert.equal(names(), 'Earlier: Failed in VAEDecode', 'runs only');
win.close(); d.applyRecord(running('e', 1)); assert.ok(visible(card)); assert.ok(at.toasts.some(n => n.message === 'Failed in VAEDecode')); assert.equal(names(), undefined, 'in the page the toast says it');
''',
    "pop_out_between_runs": POPOUT + r'''
// The ✕ on the chip holds until the next batch, also while a run goes on in the window.
let own = true; const d = make({ ownerMatch: () => own }); d.applyRecord({ ...running('a', 1), ...receipt }); let win = await popOut(); d.applyRecord({ ...done('a', 2), ...receipt });
d.applyRecord(running('b', 1)); assert.equal(chipText(), 'Runs'); byLabel(chip, 'Remove until the next run').fire('click'); assert.equal(chipText(), false);
d.applyRecord(running('b', 2, 9)); assert.equal(chipText(), false, 'not back with the next count'); d.applyRecord(done('b', 3)); advance(6000); assert.equal(chipText(), false); d.applyRecord(running('c', 1)); assert.equal(chipText(), 'Runs');
// Runs left in another workflow are what the page last knew, not the result before them.
own = false; d.detach({ watched: () => false }); advance(60000); assert.equal(at.card, null); assert.ok(byText(card, '1 run went on in another workflow')); assert.equal(win.closed, false);
own = true; d.applyRecord({ ...done('c', 2), ...receipt }); advance(60000); assert.ok(byText(card, 'Take landed on the timeline'));
d.destroy(); assert.ok(win.closed);
// A first run that never started is no result; the window stays for the next one.
const e = make(); e.applyRecord(rec('q', 1, 'queued')); win = await popOut(); e.applyRecord(rec('q', 2, 'removed')); for (const n of at.toasts) N.dismiss(n.id); if (at.card) N.dismiss(at.card.id); advance(60000);
assert.equal(at.hasRuns, false); assert.equal(win.closed, false); assert.ok(byText(card, 'No run going on')); e.applyRecord(running('r', 1)); assert.ok(byText(card, 'Rendering frames'));
e.destroy(); assert.ok(win.closed, 'a page that let its runs go before any ended');
''',
    "pop_out_unseen_end": POPOUT + r'''
// A run read about after it ended has no time of its own.
const d = make(); d.applyRecord({ ...running('a', 1), ...receipt }); await popOut(); log.ended({ key: 'z', promptId: 'z', kind: 'landed', tier: 'success', title: 'Take landed on the timeline', endedAt: null, lines: ['Scene 9'] });
d.applyRecord(rec('a', 2, 'removed')); for (const n of [...at.toasts, at.card].filter(Boolean)) N.dismiss(n.id); assert.ok(byText(card, 'Scene 9')); assert.ok(!card.textContent.includes('Ended'));
''',
    "pop_out_gestures": POPOUT + r'''
const lists = () => document.body.children.length - (card.parentNode === document.body ? 2 : 1), header = card.children[1], pop = byLabel(card, 'Pop out');
const d = make(); d.applyRecord({ ...running('a', 1), ...receipt }); card.offsetWidth = 300; card.offsetHeight = 171;
// A press on the button is no drag, and a double-click on it does not put the card back.
S.updateEditorSettings({ notifications: { runCard: { position: { canvas: { corner: 'tl', dx: 40, dy: 40 } } } } }); const place = () => S.getEditorSettings().notifications.runCard.position.canvas; assert.ok(place());
header.fire('pointerdown', { target: pop, pointerId: 1, button: 0, clientX: 5, clientY: 5 }); header.fire('pointermove', { pointerId: 1, buttons: 1, clientX: 90, clientY: 90 }); assert.equal(card.style.transform, ''); header.fire('dblclick', { target: pop }); assert.ok(place());
// Popped out in the middle of a drag, with the list open: both end.
byLabel(card, 'Runs').fire('click'); assert.equal(lists(), 1); header.fire('pointerdown', { pointerId: 1, button: 0, clientX: 5, clientY: 5 }); header.fire('pointermove', { pointerId: 1, buttons: 1, clientX: 90, clientY: 90 }); assert.notEqual(card.style.transform, '');
pop.fire('mouseenter'); const hot = pop.style.color; const win = await popOut(); assert.equal(lists(), 0); assert.equal(card.style.transform, ''); assert.equal(win.size.height, 171, 'as tall as the card it was');
assert.deepEqual([card.style.minHeight, card.style.maxWidth], ['100vh', 'none']); header.fire('dblclick'); assert.ok(place(), 'nothing to put back there');
// The list opened from the chip goes with the chip; the pointer that opened the window holds nothing in the page.
card.fire('mouseenter'); byLabel(chip, 'Remove until the next run'); chip.children[0].fire('click'); d.applyRecord({ ...done('b', 1), ...receipt }); win.close(); assert.equal(lists(), 0); assert.notEqual(pop.style.color, hot);
assert.match(card.style.maxWidth, /^calc/); d.applyRecord({ ...done('a', 3), ...receipt }); assert.ok(at.card); advance(6000); assert.equal(at.card, null, 'the result expires');
''',
    "pop_out_refused": POPOUT + r'''
const d = make(); d.applyRecord(running('a', 1)); refuse = 'no user activation'; await popOut();
assert.equal(windows.length, 0); assert.equal(card.parentNode, document.body); assert.equal(at.toasts[0].message, 'The browser did not open the run window'); assert.equal(at.toasts[0].detail, refuse);
refuse = null; assert.ok(await popOut(), 'and it can be tried again');
// The page goes while the browser opens it: nothing is left open.
windows.at(-1).close(); byLabel(card, 'Pop out').fire('click'); unmount(); await settle(); assert.ok(windows.at(-1).closed); assert.equal(windows.length, 2);
// A window that cannot be dressed does not stay behind, blank.
const real = window.documentPictureInPicture.requestWindow; window.documentPictureInPicture.requestWindow = async (s) => { const w = await real(s); w.document.body = null; return w; };
const { openRunWindow } = await import(url('run_popout.js')); await assert.rejects(openRunWindow({ width: 1, height: 1 })); assert.ok(windows.at(-1).closed);
''',
    "no_pop_out_support": r'''
mountRunCard(document.body, { status, log }); const d = make(); d.applyRecord(running('a', 1));
assert.equal(visible(byLabel(document.body.children[0], 'Pop out')), false); assert.ok(visible(byLabel(document.body.children[0], 'Hide')));
''',
    "title": r'''
let title = 'Sonder Editor', wrote = 0; Object.defineProperty(document, 'title', { get: () => title, set: v => { title = v; wrote += 1; } });
const page = T.createPageTitle({ log, status }); const first = make(); first.applyRecord(running('0', 1)); assert.match(title, / · Sonder Editor$/, 'the name the page came with'); first.destroy(); wrote = 0; page.setBase('My Project · Sonder Editor'); assert.equal(title, 'My Project · Sonder Editor');
const d = make(); advance(5000); d.applyRecord({ ...rec('a', 1, 'running', { stage: 'loading_models', elapsed_ms: 100 }) });
assert.match(title, /^[A-Z][^·]* · My Project · Sonder Editor$/); wrote = 0;
// At most once a second, and the last count is not lost.
for (let i = 2; i < 42; i++) { d.applyRecord(running('a', i, i)); advance(250); } assert.ok(wrote >= 9 && wrote <= 11, String(wrote)); advance(1000);
assert.equal(title, '41/49 Rendering frames · My Project · Sonder Editor');
d.applyRecord(running('a', 50, 42)); page.setBase('Renamed · Sonder Editor'); assert.equal(title, '42/49 Rendering frames · Renamed · Sonder Editor', 'a new name at once');
// Seen, it goes back to the name; hidden, the result stays until the tab is looked at.
d.applyRecord(done('a', 60)); assert.equal(title, 'Renamed · Sonder Editor'); advance(3000); assert.equal(title, 'Renamed · Sonder Editor');
see(false); d.applyRecord(running('b', 1)); d.applyRecord(rec('c', 1, 'queued')); d.applyRecord(done('b', 2)); assert.equal(title, 'Queued · Renamed · Sonder Editor');
d.applyRecord(running('c', 2)); d.applyRecord(failed('c', 3)); assert.equal(title, 'Failed in VAEDecode · Renamed · Sonder Editor'); see(false); assert.match(title, /^Failed/);
see(true); assert.equal(title, 'Renamed · Sonder Editor'); see(false); assert.equal(title, 'Renamed · Sonder Editor', 'once');
// Off tells nothing here either; a page that lets its runs go keeps its name.
see(true); d.applyRecord(running('e', 1)); advance(1000); assert.match(title, /^1\/49/); status.setMode('off'); assert.equal(title, 'Renamed · Sonder Editor'); see(false); d.applyRecord(done('e', 2)); assert.equal(title, 'Renamed · Sonder Editor', 'a hidden result neither'); see(true); d.applyRecord(running('g', 1)); status.setMode('pill'); assert.match(title, /^1\/49/); d.applyRecord(running('g', 2, 2)); d.applyRecord(running('g', 3, 3)); assert.equal(timers.size, 1 + ticking(), 'one write waits');
d.destroy(); assert.equal(title, 'Renamed · Sonder Editor'); d.applyRecord(running('h', 1)); d.applyRecord(running('h', 2, 2)); page.destroy(); d.destroy(); assert.equal(document.listeners.visibilitychange.length, 0); assert.equal(timers.size, 0);
''',
    "notices": r'''
const told = []; let on = true, seen = false; const show = n => told.push(n);
const notices = Y.createRunSystemNotice({ log, enabled: () => on, inView: () => seen, show }); const d = make();
const batch = async (...keys) => { for (const k of keys) d.applyRecord({ ...rec(k, 1, 'queued'), ...receipt }); for (const k of keys) d.applyRecord({ ...running(k, 2), ...receipt }); };
// One run: its own result, under its own tag.
await batch('a'); d.applyRecord({ ...done('a', 3), ...receipt }); await settle(); assert.deepEqual(told, [{ title: 'Take landed on the timeline', body: 'Scene 4 · In 0 · Out 49 (49) · Live selection', tag: 'sonder-run:a' }]);
// A batch: once, when it is over; a failure in the middle at once.
told.length = 0; await batch('b', 'c', 'e'); d.applyRecord(done('b', 3)); await settle(); assert.equal(told.length, 0);
d.applyRecord(failed('c', 3)); await settle(); assert.deepEqual(told.map(n => [n.title, n.tag]), [['Failed in VAEDecode', 'sonder-run:c']]);
d.applyRecord({ ...done('e', 3), ...receipt }); await settle(); assert.equal(told.length, 2); assert.deepEqual([told[1].title, told[1].tag], ['3 runs ended, 1 failed', 'sonder-run:e']); assert.match(told[1].body, /^Last: Take landed on the timeline\nScene 4/);
// The next batch counts from zero. One that ends in a cancel or a removal still tells what finished; a cancel alone says nothing.
told.length = 0; const cancel = k => d.applyRecord(rec(k, 9, 'cancelled', { elapsed_ms: 60, terminal: { outcome: 'interrupted' } }));
await batch('f', 'g'); d.applyRecord(done('f', 3)); cancel('g'); await settle(); assert.deepEqual(told.map(n => n.title), ['Take landed on the timeline']);
told.length = 0; await batch('h'); d.applyRecord(rec('i', 1, 'queued')); d.applyRecord(done('h', 3)); d.applyRecord(rec('i', 2, 'removed')); await settle(); assert.equal(told.length, 1);
told.length = 0; await batch('j'); cancel('j'); await settle(); assert.equal(told.length, 0);
await batch('k', 'l'); d.applyRecord(failed('k', 3)); cancel('l'); await settle(); assert.equal(told.length, 1, 'a failure is told once');
// In view, turned off, or its runs handed over: nothing. A batch partly seen counts whole.
told.length = 0; seen = true; await batch('m', 'n'); d.applyRecord(failed('m', 3)); seen = false; d.applyRecord(done('n', 3)); await settle(); assert.deepEqual(told.map(n => n.title), ['2 runs ended, 1 failed']);
told.length = 0; seen = true; await batch('o'); d.applyRecord(done('o', 3)); await settle(); seen = false; on = false; await batch('p'); d.applyRecord(done('p', 3)); await settle(); on = true;
await batch('q', 'r'); d.applyRecord(done('q', 3)); d.destroy(); await settle(); assert.equal(told.length, 0);
// A batch that went well counts no failures; one that fails throughout is told at its first and at its end.
const f = make(); told.length = 0; for (const k of ['t', 'u']) f.applyRecord(running(k, 1)); f.applyRecord(done('t', 2)); f.applyRecord(done('u', 2)); await settle(); assert.deepEqual(told.map(n => n.title), ['2 runs ended']);
told.length = 0; const many = [...'0123456789']; for (const k of many) f.applyRecord(running(k, 1)); for (const k of many) f.applyRecord(failed(k, 2)); await settle(); assert.deepEqual(told.map(n => n.title), ['Failed in VAEDecode', '10 runs ended, 10 failed']);
// A first failure the user saw does not silence the one they did not; a later one is not lost with a cancel.
told.length = 0; for (const k of ['v', 'w', 'x', 'y']) f.applyRecord(running(k, 1)); seen = true; f.applyRecord(failed('v', 2)); await settle(); seen = false; f.applyRecord(failed('w', 2)); await settle(); assert.equal(told.length, 1); f.applyRecord(failed('x', 2)); await settle(); assert.equal(told.length, 1);
f.applyRecord(rec('y', 9, 'cancelled', { elapsed_ms: 60, terminal: { outcome: 'interrupted' } })); await settle(); assert.deepEqual(told.map(n => n.title), ['Failed in VAEDecode', '3 runs ended, 3 failed']); f.destroy();
// The Sonder App's runs have a prompt id of their own, which is not their key.
told.length = 0; log.publish([{ key: 'app-1', promptId: 'p-1' }]); log.ended({ key: 'app-1', promptId: 'p-1', kind: 'landed', tier: 'success', title: 'T', lines: [] }); log.publish([]); await settle(); assert.equal(told[0].tag, 'sonder-run:p-1'); log.clear();
// What ended before a page's notifier started is not news.
log.ended({ key: 'old', promptId: 'old', kind: 'landed', tier: 'success', title: 'Old', lines: [] }); await settle(); const again = Y.createRunSystemNotice({ log, enabled: () => true, inView: () => false, show }); told.length = 0; log.publish([{ key: 'n', promptId: 'n' }]); log.publish([]); await settle(); assert.equal(told.length, 0); again.destroy();
notices.destroy(); told.length = 0; const late = make(); late.applyRecord(running('s', 1)); late.applyRecord(done('s', 2)); await settle(); assert.equal(told.length, 0);
''',
    "notices_between_pages": r'''
// Three pages over one channel that delivers to the others, as a browser does.
const ports = []; const port = () => { const p = { onmessage: null, postMessage(data) { for (const q of ports) if (q !== p) queueMicrotask(() => q.onmessage?.({ data })); }, close() { this.closed = true; } }; ports.push(p); return p; };
const told = [], cleared = []; const pages = ['canvas', 'tab', 'app'].map(name => { const own = L.createRunLog(); const page = { name, seen: false, log: own, d: driver({ log: own }) };
    page.stop = Y.createRunSystemNotice({ log: own, enabled: () => true, inView: (last) => page.seen || (!!page.last && last), show: n => told.push([name, n.tag]), hide: tag => cleared.push([name, tag]), channel: port() }); return page; });
const [canvas, tab, app] = pages; const both = (r) => { canvas.d.applyRecord(r); tab.d.applyRecord(r); };
const wait = async () => { await settle(); advance(200); await settle(); };
both(running('a', 1)); both(done('a', 2)); await settle(); advance(150); await settle(); assert.equal(told.length, 0, 'the others are asked first'); await wait();
assert.deepEqual(told, [['canvas', 'sonder-run:a'], ['tab', 'sonder-run:a']], 'one tag: the browser shows one');
// Looking at either page clears what both sent, once.
tab.stop.seen(); await settle(); assert.deepEqual(cleared, [['tab', 'sonder-run:a'], ['canvas', 'sonder-run:a']]); canvas.stop.seen(); app.stop.seen(); await settle(); assert.equal(cleared.length, 2);
// A page in view that lists the run answers for all; one that does not, does not.
told.length = 0; tab.seen = true; both(running('b', 1)); both(done('b', 2)); await wait(); assert.equal(told.length, 0);
tab.seen = false; app.seen = true; both(running('c', 1)); both(done('c', 2)); await wait(); assert.equal(told.length, 2);
// Still running there counts too; and looking at the page meanwhile settles it.
told.length = 0; app.seen = false; tab.seen = true; both(running('e', 1)); canvas.d.applyRecord(done('e', 2)); await wait(); assert.equal(told.length, 0);
tab.seen = false; canvas.d.applyRecord(running('f', 1)); canvas.d.applyRecord(done('f', 2)); await settle(); canvas.seen = true; await wait(); assert.equal(told.length, 0);
// A popped out card in the other page answers for the run that ends the batch, not for a failure before it.
told.length = 0; canvas.seen = false; tab.last = true; both(running('g', 1)); both(running('h', 1)); both(failed('g', 2)); await wait(); assert.deepEqual(told, [['canvas', 'sonder-run:g'], ['tab', 'sonder-run:g']]); both(done('h', 2)); await wait(); assert.equal(told.length, 2);
for (const p of pages) p.stop.destroy(); assert.ok(ports.every(p => p.closed && !p.onmessage));
''',
    "notices_on_the_page": r'''
// The page's own wiring: the setting, the permission, the popped out card, and a click.
const shown = []; let permission = 'default', answer = 'denied'; const channels = [];
window.Notification = class { constructor(title, o) { Object.assign(this, { title, ...o }); shown.push(this); } close() { this.closed = true; } static get permission() { return permission; } static async requestPermission() { permission = answer; return answer; } };
globalThis.BroadcastChannel = class { constructor(name) { channels.push(name); } postMessage() {} close() {} };
let focused = 0; window.focus = () => { focused += 1; };
const page = L.runLog(), d = driver({ log: page }); Y.installRunSystemNotice(); assert.equal(channels.length, 1);
let n = 0; const run = async () => { const k = `r${++n}`; d.applyRecord(running(k, 1)); d.applyRecord(done(k, 2)); await settle(); advance(200); await settle(); };
see(false); await run(); assert.equal(shown.length, 0, 'off until turned on');
assert.equal(await Y.askToNotify(), false); S.updateEditorSettings({ notifications: { systemNotifications: true } }); await run(); assert.equal(shown.length, 0, 'the browser refuses');
answer = 'granted'; assert.equal(await Y.askToNotify(), true); await run(); assert.equal(shown.length, 1); shown[0].onclick(); assert.equal(focused, 1); assert.ok(shown[0].closed);
await run(); see(true); assert.ok(shown[1].closed, 'coming back clears it'); await run(); assert.equal(shown.length, 2);
see(false); R.runStatus().setPoppedOut(true); await run(); assert.equal(shown.length, 2, 'the small window shows it'); const fail = async () => { for (const k of ['f1', 'f2']) d.applyRecord(running(k + n, 1)); d.applyRecord(failed('f1' + n, 2)); await settle(); advance(200); await settle(); };
await fail(); assert.equal(shown.length, 3, 'but only names a failure before the last'); d.applyRecord(done('f2' + n, 2)); await settle(); advance(200); await settle(); assert.equal(shown.length, 3);
R.runStatus().setPoppedOut(false); await run(); assert.equal(shown.length, 4); see(true); assert.ok(shown.every(x => x.closed), 'coming back clears them all');
window.isSecureContext = false; assert.equal(Y.canNotify(), false); assert.equal(Y.notifyAllowed(), false); assert.equal(await Y.askToNotify(), false);
''',
    "notices_setting": r'''
let permission = 'default', answer = 'denied'; window.Notification = class { static get permission() { return permission; } static async requestPermission() { permission = answer; return answer; } };
const P = await import(url('editor_settings_panel.js'));
const held = { _guideHoverPreviewSize: () => 1, _trashRetentionDays: () => 30, _keyboardConsumerId: () => 'panel', _updateSettings: S.updateEditorSettings, get _settings() { return S.getEditorSettings(); } };
const host = new Proxy(held, { get: (t, k) => k in t || !/^_(set(?!tings)|render|hide|toggle|open|reset)/.test(String(k)) ? t[k] : () => '' });
const panel = P.mountEditorSettingsPanel(host); S.subscribeEditorSettings(() => panel.sync()); const box = panel.controls.systemNotifications, own = () => S.getEditorSettings().notifications.systemNotifications;
const click = async (on) => { box.checked = on; box.fire('change'); await settle(); };
assert.equal(box.checked, false); assert.equal(box.disabled, false); await click(true); assert.equal(box.checked, false); assert.equal(own(), false);
let list = []; N.subscribe(l => { list = l; }); assert.equal(list[0].message, 'The browser does not allow notifications from this page');
answer = 'granted'; await click(true); assert.equal(own(), true); assert.equal(box.checked, true); await click(false); assert.equal(own(), false); await click(true);
// Turning it off asks the browser nothing.
let asks = 0; const plain = window.Notification.requestPermission; window.Notification.requestPermission = async () => { asks += 1; return answer; }; await click(false); assert.equal(asks, 0); assert.equal(own(), false); window.Notification.requestPermission = plain;
// Unticked while the browser still asks: the later choice stands.
await click(false); let reply; const ask = window.Notification.requestPermission; window.Notification.requestPermission = () => new Promise(r => { reply = r; }); await click(true); box.checked = false; box.fire('change'); await settle(); reply(); await settle(); assert.equal(own(), false); assert.equal(box.checked, false);
window.Notification.requestPermission = ask; await click(true); assert.equal(own(), true);
// Taken back in the browser: the box does not promise what will not come.
permission = 'denied'; panel.sync(); assert.equal(box.checked, false);
stored.set('sonder-editor-settings', JSON.stringify({ version: 1, notifications: { systemNotifications: 'yes' } })); assert.equal((await import(url('editor_settings.js') + '?2')).getEditorSettings().notifications.systemNotifications, false);
window.isSecureContext = false; panel.cleanup(); held._settingsPanel = held._settingsPanelControls = null; const other = P.mountEditorSettingsPanel(host).controls.systemNotifications; assert.notEqual(other, box); assert.equal(other.disabled, true);
''',
}


@pytest.mark.parametrize("name", CASES)
def test_a_run_outside_its_page(name, tmp_path):
    run_js(SETUP + CASES[name], tmp_path, name)


def test_the_tab_pages_have_one_title_writer():
    """`page_title.js` alone writes the title of a tab page; the canvas title is ComfyUI's."""
    writers = {path.name for path in (ROOT / "web/js").glob("*.js")
               if re.search(r"\bdocument\.title\s*=[^=]|\bdoc\.title\s*=[^=]", path.read_text(encoding="utf-8"))}
    assert writers == {"page_title.js", "run_popout.js"}  # the second names its own window
    tab = (ROOT / "web/js/tab_entry.js").read_text(encoding="utf-8")
    assert tab.count("pageTitle().setBase(") == 3
    assert "page_title.js" not in (ROOT / "web/js/extension.js").read_text(encoding="utf-8")
