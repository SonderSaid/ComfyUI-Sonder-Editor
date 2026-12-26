"""The run card and its chip (feature break Plan C, Phase 1) over the real Core,
driver, router and settings; and the settings writes that must redraw nothing else."""
import json
import re
import shutil
import subprocess

import pytest

from _mini_dom import ROOT, run_js

SETUP = r'''
const S = await import(url('editor_settings.js'));
const { mountRunCard } = await import(url('run_card.js'));
const status = R.createRunStatusView();
let writes = 0; S.subscribeEditorSettings(() => { writes += 1; });
const unmount = mountRunCard(document.body, { status });
const [card, chip] = document.body.children, chipMain = chip.children[0];
// The pointer the header holds, so its moves and release arrive from anywhere.
let captured = null; card.children[1].setPointerCapture = id => { captured = id; }; card.children[1].releasePointerCapture = () => { captured = null; };
const compact = () => S.getEditorSettings().notifications.runCard.compact;
'''

CASES = {
    "hide_and_chip": r'''
assert.equal(visible(card), false); assert.equal(visible(chip), false);
const d = driver(); d.applyRecord(running('a', 1)); d.applyRecord(rec('b', 1, 'queued'));
const nodes = walk(card), close = byLabel(card, 'Hide'); moves = 0;
for (let i = 2; i <= 101; i++) d.applyRecord(running('a', i, i % 49));
assert.deepEqual(walk(card), nodes); assert.equal(moves, 0);
assert.ok(visible(card)); assert.equal(card.style.width, '300px'); assert.ok(byText(card, '3/49'));
assert.equal(close.fire('mousedown').defaultPrevented, true, 'a pointer click leaves focus where it was');
close.fire('click');
assert.equal(visible(card), false); assert.ok(visible(chip), 'the canvas has no pill: a chip');
assert.match(chipMain.textContent, /^3\/49 · \d+s$/);
advance(2000); assert.match(chipMain.textContent, /^3\/49 · 2s$/, 'its clock moves');
status.setSurface('editor'); assert.equal(visible(chip), false, 'the editor has the pill');
status.setSurface('canvas'); chipMain.fire('click');
assert.ok(visible(card)); assert.equal(visible(chip), false);
d.applyRecord(rec('a', 200, 'running', { stage: 'saving', elapsed_ms: 100 })); byLabel(card, 'Hide').fire('click');
assert.match(chipMain.textContent, /^Saving the take · /, 'nothing counted: what it does');
unmount(); assert.equal(document.body.children.length, 0);
''',
    "sizes": r'''
const d = driver(); d.applyRecord(running('a', 1, 17)); d.applyRecord(rec('b', 1, 'queued')); d.applyRecord(rec('c', 1, 'queued'));
const toggle = byLabel(card, 'Collapse');
toggle.fire('click'); assert.equal(writes, 1, 'one write'); assert.equal(compact(), true);
assert.ok(visible(byText(card, '17/49 · 0s · +2 waiting'))); assert.equal(visible(byText(card, '17/49')), false);
assert.equal(toggle.getAttribute('aria-label'), 'Expand');
// A failure opens in full; resizing it is for that failure and is not remembered.
d.applyRecord(done('a', 2)); d.applyRecord(done('b', 2)); d.applyRecord(failed('c', 2));
assert.ok(visible(byText(card, 'Failed in VAEDecode'))); assert.equal(toggle.getAttribute('aria-label'), 'Collapse');
toggle.fire('click'); assert.equal(toggle.getAttribute('aria-label'), 'Expand'); assert.equal(writes, 1);
d.applyRecord(running('d', 1)); assert.equal(toggle.getAttribute('aria-label'), 'Expand', 'the remembered size');
toggle.fire('click'); assert.equal(compact(), false);
// A stored size is read back; anything else is the default.
stored.set('sonder-editor-settings', JSON.stringify({ version: 1, notifications: { runCard: { show: 'nope', compact: 'yes', position: { canvas: { corner: 'tl', dx: '1px;', dy: 2 }, editor: { corner: 'br', dx: 4, dy: -1 } } } } }));
const again = await import(url('editor_settings.js') + '?2');
assert.deepEqual(again.getEditorSettings().notifications.runCard, { show: 'card', compact: false, position: { canvas: null, editor: null } });
''',
    "hover_and_expiry": r'''
// The pointer rests on a result while the next run takes the card: the result still expires.
let list = []; N.subscribe(l => { list = l; });
const d = driver(); d.applyRecord(running('a', 1)); card.fire('mouseenter'); d.applyRecord(done('a', 2));
advance(20000); assert.equal(list.length, 1, 'held while hovered');
d.applyRecord(running('b', 1)); assert.equal(list.length, 2);
advance(6000); assert.deepEqual(list.map(n => n.tier), ['progress'], 'a expired in the toasts');
d.applyRecord(done('b', 2)); card.fire('mouseleave'); advance(6000); assert.equal(list.length, 0);
assert.equal(visible(card), false);
// Leaving by ✕ under the pointer holds nothing for the next result.
d.applyRecord(running('c', 1)); card.fire('mouseenter'); byLabel(card, 'Hide').fire('click');
status.showCard(); d.applyRecord(done('c', 2)); advance(6000); assert.equal(list.length, 0);
''',
    "pill": r'''
// The editor's way to the Runs list, and through it back to a hidden card.
const C = await import(url('editor_top_chrome.js'));
const pill = C.makeForegroundPill(); document.body.append(pill);
const page = R.runStatus(); const widget = { _foregroundPill: pill }; C.wireForegroundPill(widget);
let shownCard; page.subscribe(p => { shownCard = p.card; }); page.setSurface('editor');
assert.equal(visible(pill), false);
const list = () => document.body.children.find(n => n.getAttribute('data-sonder-run-list'));
const d = driver({ log: L.runLog() }); d.applyRecord(running('a', 1, 17));
assert.ok(visible(pill)); assert.match(pill.textContent, /^Rendering frames: 17\/49 · \d+s$/);
assert.equal(pill.getAttribute('aria-expanded'), 'false'); assert.equal(pill.fire('mousedown').defaultPrevented, true);
pill.fire('click', { detail: 1 }); pill.fire('click', { detail: 2 }); assert.ok(shownCard, 'the card stays'); assert.equal(pill.getAttribute('aria-expanded'), 'true');
d.applyRecord(running('a', 2, 18)); assert.equal(pill.getAttribute('aria-expanded'), 'true', 'an update leaves it');
pill.fire('click'); assert.equal(list(), undefined, 'and a second click closes it'); pill.fire('click');
byText(list(), 'Hide Card').fire('click'); assert.equal(shownCard, null); assert.equal(list(), undefined); assert.ok(visible(pill));
pill.fire('click'); byText(list(), 'Show Card').fire('click'); assert.ok(shownCard);
advance(3000); assert.match(pill.textContent, /3s$/);
d.applyRecord(failed('a', 3)); assert.equal(pill.textContent, 'Runs', 'it stays'); assert.deepEqual([pill.style.width, pill.tabIndex], ['auto', 0]); assert.match(pill.title, /^Last run: Failed in VAEDecode/);
const red = pill._dot.style.background; d.applyRecord(running('b', 1)); assert.notEqual(pill._dot.style.background, red); d.applyRecord(done('b', 2)); assert.notEqual(pill._dot.style.background, red);
const job = N.notifyProgress({ verb: 'Exporting', message: 'x', foreground: true });
assert.match(pill.textContent, /^Exporting/); pill.fire('click'); assert.ok(list(), 'an export does not close the way in'); pill.fire('click');
// Without a run, and in Off, an export's pill leads nowhere.
page.setMode('off'); assert.match(pill.textContent, /^Exporting/); assert.equal(pill.getAttribute('aria-disabled'), 'true'); assert.equal(pill.getAttribute('aria-expanded'), null);
pill.fire('click'); assert.equal(list(), undefined);
widget._foregroundPillUnsub(); const text = pill.textContent; advance(5000); assert.equal(pill.textContent, text, 'its clock stops with it');
job.dismiss();
''',
    "copy_and_announce": r'''
let copied = ''; Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText: x => { copied = x; } } }, configurable: true });
const d = driver(); d.applyRecord(running('a', 1));
assert.deepEqual([card.getAttribute('role'), card.getAttribute('aria-live')], ['status', 'polite']);
assert.equal(card.fire('contextmenu').defaultPrevented, true); assert.match(copied, /^Rendering frames: /);
d.applyRecord(failed('a', 2)); assert.equal(card.getAttribute('role'), 'alert');
// The setting reaches the router through the card.
let mode; status.subscribe(p => { mode = p; }); d.applyRecord(running('b', 1)); assert.ok(mode.card);
S.updateEditorSettings({ notifications: { runCard: { show: 'pill' } } }); assert.equal(mode.card, null); assert.equal(mode.pill.verb, 'Rendering frames');
// The second click of a double-click on ✕ lands on the chip that replaced it.
S.updateEditorSettings({ notifications: { runCard: { show: 'card' } } }); byLabel(card, 'Hide').fire('click', { detail: 1 });
chipMain.fire('click', { detail: 2 }); assert.ok(visible(chip)); chipMain.fire('click', { detail: 1 }); assert.ok(visible(card));
''',
    "corner": r'''
let inset = null; status.subscribe(p => { inset = p.clearance ? p.clearance.lift - 8 : 0; });
const d = driver(); d.applyRecord(running('a', 1)); card.offsetWidth = 300; card.offsetHeight = 96; observed(card); assert.equal(inset, 96);
byLabel(card, 'Hide').fire('click'); card.offsetHeight = 0; card.offsetWidth = 0; chip.offsetWidth = 90; chip.offsetHeight = 26; observed(chip); assert.equal(inset, 26); assert.deepEqual([chip.style.right, chip.style.bottom], ['268px', '16px'], 'left of the canvas toolbar');
status.showCard(); d.applyRecord(done('a', 2)); advance(6000); chip.offsetHeight = 0; observed(); assert.equal(inset, 0);
''',
    "drag": r'''
const header = card.children[1], size = (w, h) => { card.offsetWidth = w; card.offsetHeight = h; observed(); };
const at = (el = card) => { const r = el.getBoundingClientRect(); return [r.left, r.top]; };
const places = () => S.getEditorSettings().notifications.runCard.position;
const press = (x, y, extra = {}) => header.fire('pointerdown', { pointerId: 1, button: 0, clientX: x, clientY: y, ...extra });
const move = (x, y, extra = {}) => header.fire('pointermove', { pointerId: 1, clientX: x, clientY: y, ...extra });
const drop = (kind = 'pointerup') => header.fire(kind, { pointerId: 1 });
let inset = 0; status.subscribe(p => { inset = p.clearance ? p.clearance.lift - 8 : 0; });
const d = driver(); d.applyRecord(running('a', 1)); size(300, 100);
assert.deepEqual(at(), [984, 784], 'bottom right'); assert.equal(inset, 100);
// A click, a wobble, another button and a press on ▾ or ✕ are no drag.
press(1000, 790); move(1002, 792); drop(); press(1000, 790, { button: 2 }); move(900, 700); drop();
press(1000, 790, { target: byLabel(card, 'Collapse') }); move(900, 700); drop(); press(1000, 790, { target: byLabel(card, 'Runs') }); move(900, 700); drop();
assert.deepEqual([at(), writes], [[984, 784], 0]);
press(1000, 790); move(1000, 794); assert.deepEqual(at(), [984, 788], 'four pixels are a drag'); header.fire('pointercancel', { pointerId: 1 });
assert.equal(header.fire('mousedown').defaultPrevented, true, 'focus stays where it was'); assert.equal(header.style.touchAction, 'none');
// It follows the pointer and stays in the window; one write, at the drop.
press(1000, 790); move(500, 400); assert.deepEqual(at(), [484, 394]); move(-900, 400, { pointerId: 2 }); assert.deepEqual(at(), [484, 394]); assert.equal(captured, 1);
// A second pointer neither takes the drag nor ends it.
header.fire('pointerdown', { pointerId: 2, button: 0, clientX: 490, clientY: 400 }); header.fire('pointerup', { pointerId: 2 }); header.fire('lostpointercapture', { pointerId: 2 }); assert.deepEqual([at(), writes, captured], [[484, 394], 0, 1]);
move(-900, 50); assert.deepEqual(at(), [0, 44]); const held = [card.style.left, card.style.top]; move(-900, 60); assert.deepEqual(at(), [0, 54]); assert.deepEqual([card.style.left, card.style.top], held, 'moved by a transform only'); move(-900, 50);
// It gains a line while held: its top stays under the pointer, and it still fits.
move(500, 880); assert.deepEqual(at(), [484, 800]); size(300, 120); assert.deepEqual(at(), [484, 780]); move(-900, 50); size(300, 100); d.applyRecord(running('a', 2, 9)); assert.deepEqual(at(), [0, 44], 'an update leaves it there');
move(56, 36); assert.deepEqual(at(), [40, 30]); assert.equal(inset, 100, 'toasts wait for the drop'); assert.equal(writes, 0); drop(); assert.equal(card.style.transform, '');
assert.equal(writes, 1); assert.deepEqual(places(), { canvas: { corner: 'tl', dx: 40, dy: 30 }, editor: null });
assert.equal(inset, 0, 'their corner is free'); drop('lostpointercapture'); assert.equal(writes, 1);
size(300, 38); assert.deepEqual(at(), [40, 30], 'it grows and shrinks from its corner');
press(100, 50); move(300, 300); move(100, 50); drop(); assert.equal(writes, 1, 'back where it stood'); assert.deepEqual(at(), [40, 30]);
// The editor views have a place of their own; the chip shares the canvas's.
status.setSurface('editor'); assert.deepEqual(at(), [984, 846]); press(1000, 850); move(1100, 60); drop();
assert.deepEqual(places().editor, { corner: 'tr', dx: 0, dy: 56 });
status.setSurface('canvas'); assert.deepEqual(at(), [40, 30]);
byLabel(card, 'Hide').fire('click'); size(0, 0); chip.offsetWidth = 90; chip.offsetHeight = 26; observed(); assert.deepEqual(at(chip), [40, 30]); chipMain.fire('click'); size(300, 100);
// A smaller window clamps what is drawn, never what is stored.
status.setSurface('editor'); const before = writes; window.innerHeight = 120; window.fire('resize'); assert.deepEqual(at(), [1000, 20]);
// Dropped where the small window holds it: its own place is kept.
press(1010, 30); move(900, 10); move(1010, 30); drop(); assert.equal(writes, before);
window.innerHeight = 900; window.fire('resize'); assert.deepEqual(at(), [1000, 56]); assert.equal(writes, before);
// Double-click on the title puts this surface back; on a button, or in place already, nothing.
header.fire('dblclick', { target: byLabel(card, 'Hide') }); assert.equal(writes, before);
header.fire('dblclick'); assert.equal(writes, before + 1); assert.deepEqual(at(), [984, 784]); header.fire('dblclick'); assert.equal(writes, before + 1);
assert.deepEqual(places(), { canvas: { corner: 'tl', dx: 40, dy: 30 }, editor: null });
assert.equal(inset, 100); assert.equal(header.style.cursor, 'grab'); unmount(); assert.deepEqual(window.listeners.resize, []); assert.equal(inset, 0, 'the toasts get their corner back');
''',
    "drag_interrupted": r'''
const header = card.children[1]; const at = () => { const r = card.getBoundingClientRect(); return [r.left, r.top]; };
const press = () => header.fire('pointerdown', { pointerId: 1, button: 0, clientX: 1000, clientY: 790 });
const move = (x, y) => header.fire('pointermove', { pointerId: 1, clientX: x, clientY: y });
const d = driver(); d.applyRecord(running('a', 1)); card.offsetWidth = 300; card.offsetHeight = 100; observed();
press(); move(500, 400); header.fire('pointercancel', { pointerId: 1 }); assert.deepEqual([at(), writes], [[984, 784], 0], 'put back'); assert.equal(captured, null);
press(); move(500, 400); header.fire('lostpointercapture', { pointerId: 1 }); assert.deepEqual([at(), writes], [[984, 784], 0]);
// A release the page never heard: the next move without a button, or the next press, ends it.
press(); move(500, 400); header.fire('pointermove', { pointerId: 1, buttons: 0, clientX: 300, clientY: 300 }); move(200, 200); assert.deepEqual([at(), writes], [[984, 784], 0]);
press(); move(500, 400); press(); assert.deepEqual(at(), [984, 784]); header.fire('pointerup', { pointerId: 1 }); assert.equal(writes, 0);
// The window shrinks under a held card.
press(); move(1000, 780); window.innerHeight = 500; window.fire('resize'); assert.deepEqual(at(), [984, 400]); window.innerHeight = 900; window.fire('resize'); header.fire('pointercancel', { pointerId: 1 });
// Another tab collapses and moves the card mid-drag: nothing moves until the drop, which keeps the rest.
const other = (runCard) => { stored.set('sonder-editor-settings', JSON.stringify({ version: 1, notifications: { runCard } })); window.fire('storage', { key: 'sonder-editor-settings' }); };
press(); move(500, 400); other({ compact: true, position: { canvas: { corner: 'tl', dx: 5, dy: 5 }, editor: { corner: 'bl', dx: 7, dy: 7 } } });
assert.deepEqual(at(), [484, 394]); assert.ok(byLabel(card, 'Collapse')); header.fire('pointerup', { pointerId: 1 });
assert.ok(byLabel(card, 'Expand')); assert.deepEqual(S.getEditorSettings().notifications.runCard.position, { canvas: { corner: 'tl', dx: 484, dy: 394 }, editor: { corner: 'bl', dx: 7, dy: 7 } });
press(); move(500, 400); other({ position: { canvas: { corner: 'tl', dx: 5, dy: 5 } } }); header.fire('pointercancel', { pointerId: 1 });
assert.deepEqual(at(), [5, 5], 'a cancelled drag takes the other tab\'s');
// The card leaves, or the editor opens, under the pointer: the drag is off.
const n = writes; press(); move(500, 400); status.hideCard(); move(600, 500); header.fire('pointerup', { pointerId: 1 }); assert.equal(writes, n);
status.showCard(); press(); move(500, 400); status.setSurface('editor'); assert.deepEqual(at(), [984, 784]); header.fire('pointerup', { pointerId: 1 }); assert.equal(writes, n);
// A result held by a finger, which has no hover, does not expire until it is let go.
d.applyRecord(done('a', 2)); press(); advance(20000); assert.ok(visible(card)); header.fire('pointerup', { pointerId: 1 }); advance(6000); assert.equal(visible(card), false);
''',
    "chip_drag": r'''
const pointer = { pointerId: 1, button: 0 }, at = (el = chip) => { const r = el.getBoundingClientRect(); return [r.left, r.top]; };
const place = () => S.getEditorSettings().notifications.runCard.position.canvas;
let held = null; chip.setPointerCapture = id => { held = id; }; chip.releasePointerCapture = () => { held = null; };
// The browser hands the press to what is under it; the rest reaches the window first.
const press = (x, y, target = chipMain) => chip.fire('pointerdown', { ...pointer, clientX: x, clientY: y, target });
const move = (x, y, extra = {}) => window.fire('pointermove', { ...pointer, clientX: x, clientY: y, ...extra });
const drop = (kind = 'pointerup') => window.fire(kind, pointer);
const heard = () => ['pointermove', 'pointerup', 'pointercancel'].map(k => (window.listeners[k] || []).length).join();
const swallowed = (detail) => { let stopped = false; chip.fire('click', { detail, stopImmediatePropagation: () => { stopped = true; } }); return stopped; };
const d = driver({ log: L.runLog() }), list = () => document.body.children.find(n => n.getAttribute('data-sonder-run-list'));
d.applyRecord(running('a', 1, 17)); byLabel(card, 'Hide').fire('click');
chip.offsetWidth = 90; chip.offsetHeight = 26; observed(chip); assert.deepEqual(at(), [942, 858]); writes = 0;
// Under four pixels it is a click: nothing held, nothing saved, nothing swallowed.
press(960, 870); assert.equal(held, null, 'captured at the press, the click would miss the button'); move(962, 872); drop();
assert.deepEqual([at(), writes, swallowed(1), heard()], [[942, 858], 0, false, '0,0,0']);
// The first move can already be outside of it. One write, and the click it ends with does nothing.
press(960, 870); move(560, 370); assert.equal(held, 1); assert.deepEqual(at(), [542, 358]); assert.equal(chip.style.cursor, 'grabbing');
move(60, 32); assert.equal(writes, 0); drop(); assert.equal(writes, 1); assert.deepEqual(place(), { corner: 'tl', dx: 42, dy: 20 });
assert.deepEqual([held, chip.style.transform, chip.style.cursor, heard()], [null, '', '', '0,0,0']);
assert.equal(swallowed(0), false, 'Enter works right after a drag'); assert.equal(swallowed(1), true); assert.equal(swallowed(1), false, 'once');
// A drag whose click never came does not eat the click on a button after it.
press(60, 32); move(80, 40); drop(); press(100, 40, byLabel(chip, 'Runs')); assert.equal(swallowed(1), false);
move(400, 400); drop(); assert.equal(writes, 2, 'a press on ☰ or ✕ is no drag'); assert.equal(byLabel(chip, 'Remove until the next run').parentNode, chip);
press(100, 40, byLabel(chip, 'Remove until the next run')); move(400, 400); drop(); assert.equal(writes, 2);
// A touch captured the button by itself and loses that to the chip: the drag goes on.
press(70, 40); move(170, 140); chip.fire('lostpointercapture', { pointerId: 1, target: chipMain }); move(270, 240); assert.deepEqual(at(), [262, 228]);
chip.fire('lostpointercapture', { pointerId: 1 }); assert.deepEqual(at(), [62, 28], 'its own loss puts it back'); assert.equal(writes, 2);
drop(); drop('pointercancel'); assert.equal(writes, 2);
// The card and the chip share the place, and the card keeps its own drag.
status.showCard(); card.offsetWidth = 300; card.offsetHeight = 100; observed(); assert.deepEqual(at(card), [62, 28]);
// The chip's clock goes on while it is held, and the list opened beside it closes.
byLabel(card, 'Hide').fire('click'); byLabel(chip, 'Runs').fire('click', { detail: 1 }); assert.ok(list()); press(70, 40); assert.ok(list(), 'a press alone moves nothing'); move(170, 140); advance(1000); assert.match(chipMain.textContent, /^17\/49 · 1s$/); assert.deepEqual(at(), [162, 128]); assert.equal(list(), undefined);
// The run ends under the pointer: Runs, still held.
d.applyRecord(done('a', 2)); assert.equal(chipMain.textContent, 'Runs'); chip.offsetWidth = 60; observed(chip); move(180, 150); assert.deepEqual(at(), [172, 138]); drop(); assert.equal(writes, 3);
// The next run brings the card: the chip leaves mid-drag and saves nothing.
press(180, 150); move(300, 300); const before = writes; d.applyRecord(running('b', 1)); assert.equal(visible(chip), false); move(500, 500); drop(); assert.deepEqual([writes, heard()], [before, '0,0,0']);
// Gone with the page, mid-press.
byLabel(card, 'Hide').fire('click'); press(180, 150); assert.equal(heard(), '1,1,1'); unmount(); assert.equal(heard(), '0,0,0');
''',
    "settings_panel": r'''
// Run Status and its reset in the real Settings panel, over the real store.
document.addEventListener = document.removeEventListener = () => {};
const P = await import(url('editor_settings_panel.js'));
const held = { _guideHoverPreviewSize: () => 1, _trashRetentionDays: () => 30, _keyboardConsumerId: () => 'panel', _updateSettings: S.updateEditorSettings,
    get _settings() { return S.getEditorSettings(); } };
// Everything else the panel asks its host for is not under test.
const host = new Proxy(held, { get: (t, k) => k in t || !/^_(set(?!tings)|render|hide|toggle|open|reset)/.test(String(k)) ? t[k] : () => '' });
const panel = P.mountEditorSettingsPanel(host); S.subscribeEditorSettings(() => panel.sync());
const { runStatus: select, resetRunCardPosition: reset, toastDurationMs: toast } = panel.controls;
const own = () => S.getEditorSettings().notifications;
assert.deepEqual(select.children.map(o => [o.value, o.textContent]), [['card', 'Card'], ['pill', 'Pill Only'], ['off', 'Off']]);
assert.equal(select.value, 'card'); assert.equal(reset.disabled, true, 'nothing to put back');
const d = driver(); d.applyRecord(running('a', 1)); assert.ok(visible(card));
S.updateEditorSettings({ notifications: { runCard: { compact: true, position: { canvas: { corner: 'tl', dx: 1, dy: 2 }, editor: { corner: 'tr', dx: 3, dy: 4 } } } } });
assert.equal(reset.disabled, false);
// The select changes the mode at once, for the run going on, and nothing else.
select.value = 'off'; select.fire('change'); assert.equal(own().runCard.show, 'off'); assert.equal(visible(card), false); assert.equal(visible(chip), false);
assert.equal(own().runCard.compact, true); assert.equal(own().runCard.position.canvas.corner, 'tl');
select.value = 'card'; select.fire('change'); assert.ok(visible(card));
reset.fire('click'); assert.deepEqual(own().runCard, { show: 'card', compact: true, position: { canvas: null, editor: null } }); assert.equal(reset.disabled, true);
// Using the card leaves a number being typed alone.
toast.value = '9000'; panel.syncRunCard(); assert.equal(toast.value, '9000');
S.updateEditorSettings({ notifications: { errorToastDurationMs: 500 } }); assert.equal(panel.controls.errorToastDurationMs.value, '500');
// The section reset covers all of it, and the open panel follows.
S.updateEditorSettings({ notifications: { toastDurationMs: 9000, runCard: { show: 'pill', position: { editor: { corner: 'tr', dx: 3, dy: 4 } } } } });
assert.equal(select.value, 'pill'); assert.equal(toast.value, '9000'); assert.equal(reset.disabled, false);
const section = walk(panel.element).find(n => n.tagName === 'SECTION' && walk(n).includes(select));
byText(section, 'Reset Section').fire('click');
assert.deepEqual(own(), S.DEFAULT_EDITOR_SETTINGS.notifications); assert.equal(select.value, 'card'); assert.equal(toast.value, '4000'); assert.equal(reset.disabled, true);
''',
}


@pytest.mark.parametrize("name", CASES)
def test_the_run_card(tmp_path, name):
    run_js(SETUP + CASES[name], tmp_path, name)


def test_both_pages_mount_the_card_beside_the_stack(tmp_path):
    """The canvas page in its setup, a tab page in `mountToastsOnce` as an editor
    for good; twice changes nothing."""
    tab = (ROOT / "web/js/tab_entry.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    mount = re.search(r"^function mountToastsOnce\(\) \{.*?^\}\n", tab, re.M | re.S)[0]
    assert tab.count("    mountToastsOnce();\n") == 2, "Mount in Tab and the Sonder App"
    canvas = (ROOT / "web/js/extension.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    setup = canvas.split("\n    setup() {", 1)[1]
    block = setup[:setup.index("installWorkflowTabIdStoreHooks(")]
    block = block[block.index('if (!document.querySelector("[data-sonder-toast-stack]"))'):]
    run_js(f"""
const calls = []; const there = new Set();
document.querySelector = s => there.has(s) || null;
const mountToastStack = () => {{ calls.push('stack'); there.add('[data-sonder-toast-stack]'); }};
const mountRunCard = () => {{ calls.push('card'); there.add('[data-sonder-run-card]'); }};
const installRunSystemNotice = () => calls.push('notices');
const runStatus = () => ({{ setSurface: (...a) => calls.push(a) }});
const configureNotifications = () => {{}}, notificationCoreConfig = () => ({{}}), subscribeEditorSettings = () => {{}};
const canvas = () => {{ {block} }};
canvas(); canvas(); assert.deepEqual(calls, ['stack', 'card', 'notices']);
calls.length = 0; there.clear();
{mount}
mountToastsOnce(); mountToastsOnce();
const surface = ['editor', {{ fixed: true }}];
assert.deepEqual(calls, ['stack', surface, 'card', 'notices', surface]);
""", tmp_path, "mounts")


def test_a_run_card_write_refreshes_neither_the_editor_nor_the_gallery(tmp_path):
    """Both settings subscribers, taken from their sources: a `runCard` change
    alone skips the refresh; anything else, an unchanged notification included,
    still runs it. The widget adopts the settings and syncs an open panel."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    widget = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    method = re.search(r"^    _handleSettingsChange\(settings\) \{.*?^    \}\n", widget, re.M | re.S)[0]
    gallery = (ROOT / "web/js/shared_asset_gallery.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    block = re.search(r"^    const overlayOnlyOf = .*?^    const unsubscribeSettings = subscribeEditorSettings\(.*?^    \}\);\n",
                      gallery, re.M | re.S)[0]
    script = f"""
import assert from 'node:assert/strict';
const {{ getEditorSettings, onlyRunCardChanged }} = await import({json.dumps((ROOT / 'web/js/editor_settings.js').as_uri())});
const base = getEditorSettings();
const change = (patch) => {{ const next = structuredClone(base); patch(next.notifications); return next; }};
const collapsed = change(n => {{ n.runCard.compact = true; }});
const editor = new (class {{
{method}
    _settingsPanelHandle = {{ syncRunCard: () => {{ this.synced = (this.synced || 0) + 1; }} }};
    _activeTrackCollapseSignature() {{ throw new Error('full refresh'); }}
}})();
editor._settings = base;
editor._handleSettingsChange(collapsed);
assert.equal(editor._settings, collapsed); assert.equal(editor.synced, 1);
assert.throws(() => editor._handleSettingsChange(structuredClone(collapsed)), /full refresh/, 'unchanged');
assert.throws(() => editor._handleSettingsChange(change(n => {{ n.runCard.compact = false; n.toastDurationMs = 9000; }})), /full refresh/);

let listener = null, renders = 0, wraps = 0;
const subscribeEditorSettings = fn => {{ listener = fn; }};
const initialSettings = base, applyEndOfMediaSetting = () => {{}}, applyTextWrapSetting = () => {{ wraps += 1; }};
const detailLoader = {{ applySettings: () => false }}, syncDetailDemand = () => {{}}, applyGallerySettings = () => {{ renders += 1; }};
{block}
listener(collapsed); assert.equal(renders, 0);
listener(structuredClone(collapsed)); assert.equal(renders, 1, 'unchanged');
const wrapped = structuredClone(collapsed); wrapped.inspector.textWrap = !wrapped.inspector.textWrap;
listener(wrapped); assert.deepEqual([renders, wraps], [1, 1], 'Wrap alone, after a card change, still skips the render');
listener(change(n => {{ n.toastDurationMs = 9000; }})); assert.equal(renders, 2);
console.log('ok');
"""
    path = tmp_path / "writes.mjs"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert result.returncode == 0, result.stderr
