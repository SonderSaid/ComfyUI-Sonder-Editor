"""The Runs list (feature break Plan C, Phase 3) over the real Core, driver, log,
router and card: what it lists, how it opens and closes, and the way into it."""
import re

import pytest

from _mini_dom import ROOT, run_js

SETUP = r'''
const S = await import(url('editor_settings.js'));
const P = await import(url('run_list_popover.js'));
const { mountRunCard } = await import(url('run_card.js'));
const log = L.createRunLog(), status = R.createRunStatusView({ log });
let at = null; status.subscribe(p => { at = p; });
const unmount = mountRunCard(document.body, { status, log });
const [card, chip] = document.body.children, chipMain = chip.children[0];
const list = () => document.body.children.find(n => n.getAttribute('data-sonder-run-list'));
const listed = () => walk(list()).filter(n => n.getAttribute('role') === 'listitem' && visible(n)).map(n => n.children.length ? n.children[0].children[1].textContent : n.textContent);
const open = () => byLabel(visible(card) ? card : chip, 'Runs').fire('click', { detail: 1 });
const press = (target) => window.fire('pointerdown', { target });
const key = (k, extra = {}) => { const e = { key: k, target: document.body, stopped: false, prevented: false, stopImmediatePropagation() { this.stopped = true; }, preventDefault() { this.prevented = true; }, ...extra }; window.fire('keydown', e); return e; };
// `window.fire` copies its event: the handlers' marks are read off the original.
window.fire = function (k, e = {}) { e.type = k; for (const f of [...(this.listeners[k] || [])]) f(e); };
const make = (extra = {}) => driver({ log, ...extra });
const receipt = (from, to) => ({ receipt: { windows: [{ editor: '1', scene_name: 'Scene 4', generation_start: from, generation_end: to, fps: 24 }], jobs: [], requested: [], modes: [{ name: 'Look', status: 'selected', choice: 'Warm' }] } });
'''

CASES = {
    "order_and_rows": r'''
// The running run, those waiting, then results, newest first; rows keep their nodes.
const d = make();
d.applyRecord({ ...running('a', 1, 17), ...receipt(0, 49) }); d.applyRecord({ ...rec('b', 1, 'queued'), ...receipt(49, 98) }); d.applyRecord(rec('c', 1, 'queued'));
open(); assert.deepEqual(listed(), ['Rendering frames', 'Queued', 'Queued']);
assert.ok(byText(list(), '17/49 · 0s')); assert.ok(byText(list(), 'Scene 4 · In 0 · Out 49 (49) · Live selection\nLook: Warm'));
assert.equal(walk(list()).filter(n => /Waiting in ComfyUI/.test(n._text)).length, 0);
const nodes = walk(list()); moves = 0; advance(1000); assert.ok(byText(list(), '17/49 · 1s'), 'with no update from the run'); advance(1000); d.applyRecord(running('a', 2, 18));
assert.deepEqual(walk(list()), nodes); assert.equal(moves, 0); assert.ok(byText(list(), '18/49 · 2s'), 'its clock moves');
const first = clock; d.applyRecord({ ...done('a', 3), ...receipt(0, 49) }); d.applyRecord(running('b', 2));
assert.deepEqual(listed(), ['Rendering frames', 'Queued', 'Take landed on the timeline']);
assert.ok(byText(list(), P.endedText(first)));
advance(60000); d.applyRecord(failed('b', 3)); d.applyRecord(done('c', 2));
assert.deepEqual(listed(), ['Take landed on the timeline', 'Failed in VAEDecode', 'Take landed on the timeline']);
assert.deepEqual(log.state().results.map(r => r.key), ['c', 'b', 'a']); assert.equal(log.state().active.length, 0);
assert.match(P.endedText(first, first + 3 * 86400000), /, /, 'with its date on another day');
assert.equal(P.endedText(first, first).includes(', '), false, 'and without it today');
d.applyRecord(rec('p', 1, 'queued')); d.applyRecord(running('s', 1)); assert.deepEqual(log.state().active.map(r => [r.key, !!r.startedAt]), [['s', true], ['p', false]], 'the running run leads one queued before it'); for (const k of ['p', 's']) d.applyRecord(rec(k, 2, 'removed'));
d.applyRecord(running('g', 1)); d.applyRecord(rec('g', 2, 'completed', { terminal: { outcome: 'success', placed_count: 1, gallery_count: 2 } })); assert.deepEqual(log.state().results[0].lines, ['Also saved 2 to the Asset Gallery']); d.applyRecord({ ...running('j', 1), receipt: { ...receipt(0, 9).receipt, jobs: [{ editor: '1', scene_name: 'Scene 9' }], modes: [] } }); assert.deepEqual(log.state().active[0].lines, ['In 0 · Out 9 (9) · Render Queue job: Scene 9'], 'a job names its own scene'); d.applyRecord(rec('j', 2, 'removed'));
let copied = ''; Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText: x => { copied = x; } } }, configurable: true });
walk(list()).filter(n => n.listeners.contextmenu).at(-1).fire('contextmenu'); assert.equal(copied, 'Take landed on the timeline\nScene 4 · In 0 · Out 49 (49) · Live selection\nLook: Warm');
''',
    "cap": r'''
// The last ten results. Runs that never started are no results: Cancel All keeps the list.
const d = make();
for (let i = 0; i < 12; i++) { d.applyRecord(running(`r${i}`, 1)); d.applyRecord(done(`r${i}`, 2)); }
assert.deepEqual(log.state().results.map(r => r.key), Array.from({ length: 10 }, (_, i) => `r${11 - i}`));
d.applyRecord(running('x', 1)); for (let i = 0; i < 12; i++) d.applyRecord(rec(`q${i}`, 1, 'queued'));
assert.equal(log.state().active.length, 13);
for (let i = 0; i < 6; i++) d.applyRecord(rec(`q${i}`, 2, 'removed'));
for (let i = 6; i < 12; i++) d.applyRecord(rec(`q${i}`, 2, 'cancelled', { terminal: { outcome: 'cancelled' } }));
assert.equal(log.state().active.length, 1); assert.equal(log.state().results[0].key, 'r11');
d.applyRecord(rec('x', 2, 'cancelled', { elapsed_ms: 60, terminal: { outcome: 'interrupted' } })); assert.deepEqual([log.state().results[0].title, log.state().results.length], ['Canceled', 10]);
log.ended({ key: 'r11', tier: 'success', title: 'again', endedAt: clock, lines: [] }); assert.deepEqual(log.state().results.slice(0, 3).map(r => r.key), ['r11', 'x', 'r10'], 'one row for each run');
log.ended({ key: 'x', tier: 'success', title: 'again', endedAt: clock, lines: [] });
// A read that finds a run already ended lists nothing.
d.applyRead({ ok: true, epoch: 'e1', records: [done('old', 5)] }); assert.equal(log.state().results[0].key, 'x');
d.destroy(); assert.deepEqual(log.state(), { active: [], elsewhere: 0, results: [], waiting: 0, more: false, cleared: 1 });
''',
    "elsewhere": r'''
// A workflow tab switch: a count, not a row for each, and gone when they are followed again.
let own = true; const d = make({ ownerMatch: () => own });
d.applyRecord(running('r', 1)); d.applyRecord(done('r', 2));
d.applyRecord(running('a', 1)); for (let i = 0; i < 12; i++) d.applyRecord(rec(`q${i}`, 1, 'queued'));
own = false; d.detach({ watched: () => false });
assert.deepEqual([log.state().active.length, log.state().elsewhere, log.state().results.map(r => r.key)], [0, 13, ['r']]);
advance(6000); assert.ok(visible(chip)); chipMain.fire('click', { detail: 1 });
assert.deepEqual(listed(), ['13 runs went on in another workflow', 'Take landed on the timeline']);
own = true; d.applyRecord(running('a', 2)); assert.equal(log.state().elsewhere, 12); assert.deepEqual(listed(), ['Rendering frames', '12 runs went on in another workflow', 'Take landed on the timeline']);
d.applyRecord(done('a', 3)); for (let i = 0; i < 11; i++) d.applyRecord(rec(`q${i}`, 2, 'removed')); assert.equal(listed()[0], '1 run went on in another workflow'); d.applyRecord(rec('q11', 2, 'removed'));
assert.deepEqual(log.state().results.map(r => r.key), ['a', 'r']); assert.equal(log.state().elsewhere, 0);
''',
    "app": r'''
// Sonder App: the workflow is named, a failure has its fetched detail, and runs that left the session go.
let answer; const d = make({ app: true, failureDetail: () => new Promise(r => { answer = r; }) });
status.setSurface('editor', { fixed: true });
const run = (id, state) => ({ run_id: id, prompt_id: `p-${id}`, state, template_name: 'My Flow' });
d.applyAppRuns([run('old', 'landed')], { primed: false }); assert.equal(at.hasRuns, false, 'a reload replays nothing');
d.applyAppRuns([run('a', 'running'), run('b', 'queued'), run('c', 'queued')]); assert.equal(log.state().active.length, 3);
assert.deepEqual(log.state().active[1], { key: 'b', promptId: 'p-b', title: 'Queued', progress: null, startedAt: null, lines: ['My Flow'] });
d.applyAppRuns([run('a', 'running'), run('b', 'queued')]); assert.equal(log.state().active.length, 2, 'c left the session');
d.applyAppRuns([run('a', 'failed'), run('b', 'queued')]); answer('Out of memory'); for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));
assert.deepEqual([log.state().results[0].title, log.state().results[0].lines], ['Take failed', ['Out of memory', 'My Flow']]);
assert.deepEqual(log.state().active.map(r => r.key), ['b']);
d.applyAppRuns([]); assert.equal(log.state().active.length, 0); assert.equal(log.state().results.length, 1, 'a result stays');
''',
    "open_and_close": r'''
let logged = 0, routed = 0; for (const [source, add] of [[log, n => { logged += n; }], [status, n => { routed += n; }]]) {
    const real = source.subscribe; source.subscribe = fn => { const stop = real(fn); add(1); return () => { add(-1); stop(); }; }; }
const d = make(); d.applyRecord(running('a', 1)); const button = byLabel(card, 'Runs'), before = ticking();
assert.equal(key('Escape').stopped, false, 'closed: Escape is not taken');
assert.equal(button.fire('mousedown').defaultPrevented, true);
open(); assert.ok(list()); assert.equal(button.getAttribute('aria-expanded'), 'true');
press(button); open(); assert.equal(list(), undefined, 'its own button closes it'); assert.equal(button.getAttribute('aria-expanded'), 'false');
open(); press(walk(list()).at(-1)); assert.ok(list(), 'a press inside'); assert.equal(list().fire('mousedown').defaultPrevented, true);
press(card); assert.equal(list(), undefined, 'a press elsewhere');
// Escape closes only the list, not while composing; other keys pass, except from inside it.
open(); assert.equal(key('Escape', { isComposing: true }).stopped, false); assert.equal(key(' ').stopped, false); assert.ok(list());
const inner = key(' ', { target: list() }); assert.deepEqual([inner.stopped, inner.prevented], [true, false]);
const escape = key('Escape'); assert.deepEqual([escape.stopped, escape.prevented], [true, true]); assert.equal(list(), undefined);
assert.equal(key('Escape').stopped, false); assert.equal(window.__SONDER_KEYBOARD_OWNERSHIP__.listConsumers().some(c => c.id === 'run-list'), false); assert.equal(window.listeners.pointerdown.length, 0); assert.equal(window.listeners.resize.length, 1, 'the card\'s own'); assert.deepEqual([logged, routed, ticking()], [0, 0, before], 'nothing left behind');
// A pointer leaves the focus where it was; the keyboard takes it in, and Escape brings it back.
document.activeElement = null; open(); assert.equal(document.activeElement, null); press(card);
button.fire('click', { detail: 0 }); assert.equal(document.activeElement.textContent, 'Hide Card');
key('Escape', { target: document.activeElement }); assert.equal(document.activeElement, button);
document.activeElement = document.body; open(); key('Escape'); assert.equal(document.activeElement, document.body, 'it was never inside');
button.fire('click', { detail: 0 }); button.fire('click', { detail: 2 }); assert.ok(list(), 'a double-click opens once');
key('Escape');
// It goes with the page's view and with the setting, and with the card.
open(); status.setSurface('editor'); assert.equal(list(), undefined); open(); status.setMode('off'); assert.equal(list(), undefined);
status.setMode('card'); open(); window.fire('resize'); assert.equal(list(), undefined); open(); unmount(); assert.equal(document.body.children.length, 0);
''',
    "card_button": r'''
// Show Card and Hide Card at the top, only while a run is live.
const d = make(); d.applyRecord(running('a', 1)); open();
assert.ok(visible(byText(list(), 'Hide Card'))); byText(list(), 'Hide Card').fire('click'); assert.equal(at.card, null); assert.equal(list(), undefined);
byLabel(chip, 'Runs').fire('click', { detail: 1 }); byText(list(), 'Show Card').fire('click'); assert.ok(at.card);
open(); d.applyRecord(done('a', 2)); assert.ok(visible(card)); assert.equal(walk(list()).some(n => n.tagName === 'BUTTON' && visible(n)), false, 'a result has neither');
advance(6000); assert.equal(at.card, null); assert.ok(list(), 'the list stays when the card it came from goes');
d.applyRecord(running('b', 1)); assert.ok(visible(byText(list(), 'Hide Card')));
// By keyboard: the focus stays in the list when its button goes, and never lands on something hidden.
press(card); const button = byLabel(card, 'Runs'), scroller = () => walk(list()).find(n => n.getAttribute('role') === 'list');
button.fire('click', { detail: 0 }); assert.equal(document.activeElement.textContent, 'Hide Card'); d.applyRecord(done('b', 2)); assert.equal(document.activeElement, scroller());
key('Escape', { target: scroller() }); assert.equal(document.activeElement, button);
button.fire('click', { detail: 0 }); assert.equal(document.activeElement, scroller(), 'no run: the rows, which scroll'); const held = document.activeElement; advance(6000); assert.equal(visible(card), false);
key('Escape', { target: held }); assert.equal(list(), undefined); assert.equal(document.activeElement, held, 'its opener is out of sight');
d.applyRecord(running('c', 1)); byLabel(card, 'Hide').fire('click'); const chipList = byLabel(chip, 'Runs'); chipList.fire('click', { detail: 0 });
document.activeElement.fire('click', { detail: 0 }); assert.ok(at.card); assert.equal(document.activeElement.textContent, 'Show Card', 'the chip is gone');
''',
    "idle_chip": r'''
// After the first run the canvas keeps a chip that leads to the list.
assert.equal(visible(chip), false); const d = make();
d.applyRecord(running('a', 1)); d.applyRecord(done('a', 2)); assert.equal(visible(chip), false, 'the card has the result');
advance(6000); assert.ok(visible(chip)); assert.equal(chipMain.textContent, 'Runs'); assert.equal(at.idle.tier, 'success');
const green = chipMain.children[0].style.background, x = byLabel(chip, 'Remove until the next run'); assert.equal(visible(byLabel(chip, 'Runs')), false);
chipMain.fire('click', { detail: 2 }); x.fire('click', { detail: 2 }); assert.ok(visible(chip)); assert.equal(list(), undefined, 'the second click of a double-click on the card');
chipMain.fire('click', { detail: 1 }); assert.deepEqual(listed(), ['Take landed on the timeline']); press(card);
x.fire('click', { detail: 1 }); assert.equal(visible(chip), false); assert.equal(at.hasRuns, true);
status.setSurface('editor'); assert.equal(at.idle.key, 'a', 'the pill stays'); status.setSurface('canvas'); assert.equal(at.idle, null);
d.applyRecord(running('b', 1)); byLabel(card, 'Hide').fire('click'); assert.ok(visible(byLabel(chip, 'Runs'))); assert.equal(visible(x), false);
d.applyRecord(failed('b', 2)); assert.equal(chipMain.textContent, 'Runs', 'back with the next run, beside its toast'); assert.notEqual(chipMain.children[0].style.background, green);
// Toasts clear it, and it keeps the card's place.
let room; status.subscribe(p => { room = p.clearance; }); chip.offsetWidth = 70; chip.offsetHeight = 26; observed(chip); assert.equal(room.lift, 34);
status.setMode('pill'); assert.equal(visible(chip), false); assert.equal(at.hasRuns, true); status.setMode('off'); assert.equal(at.hasRuns, false); assert.equal(at.idle, null); status.setSurface('editor'); assert.equal(at.idle, null, 'nor in the editor');
''',
    "place": r'''
// Beside its anchor, on the side with more room, inside the window; over it when neither has any.
const anchor = document.createElement('button'); document.body.append(anchor);
const at2 = (left, top, width, height, w = 1300, h = 900) => { window.innerWidth = w; window.innerHeight = h; Object.assign(anchor.style, { left: `${left}px`, top: `${top}px` }); anchor.offsetWidth = width; anchor.offsetHeight = height;
    P.toggleRunList(anchor, { status, log }); const s = list().style, r = [s.left, s.top, s.bottom, s.maxHeight]; P.closeRunList(); return r; };
const d = make(); d.applyRecord(running('a', 1));
assert.deepEqual(at2(1100, 20, 160, 20), ['920px', '48px', 'auto', '480px'], 'under the pill');
assert.deepEqual(at2(984, 784, 300, 100), ['944px', 'auto', '124px', '480px'], 'above the card');
assert.deepEqual(at2(10, 300, 300, 100, 1300, 600), ['8px', 'auto', '308px', '284px'], 'as high as the room');
assert.deepEqual(at2(384, 49, 300, 95, 700, 160), ['344px', '8px', 'auto', '144px'], 'over the card');
assert.deepEqual(at2(10, 10, 100, 20, 300, 600), ['8px', '38px', 'auto', '480px'], 'a window narrower than the list');
''',
    "server_restart": r'''
// ComfyUI stops mid-batch: the runs that never started do not push the results out, and
// neither they nor those left elsewhere linger.
let own = true; const d = make({ ownerMatch: () => own });
for (let i = 0; i < 5; i++) { d.applyRecord(running(`r${i}`, 1)); d.applyRecord(done(`r${i}`, 2)); }
d.applyRecord(running('x', 1)); for (let i = 0; i < 12; i++) d.applyRecord(rec(`q${i}`, 1, 'queued'));
const saw = clock; advance(3600000); d.applyRead({ ok: true, epoch: 'e2', records: [] });
assert.deepEqual(log.state().results.map(r => r.key), ['x', 'r4', 'r3', 'r2', 'r1', 'r0']);
assert.deepEqual(log.state().results.slice(0, 2).map(r => [r.title, r.endedAt]), [[M.UNCONFIRMED_END, null], ['Take landed on the timeline', saw]]);
// Left in another workflow, then ComfyUI restarts: the count goes.
d.applyRecord({ ...running('y', 1), epoch: 'e2' }); own = false; d.detach({ watched: () => false }); assert.equal(log.state().elsewhere, 1);
own = true; d.applyRead({ ok: true, epoch: 'e2', records: [] }); assert.equal(log.state().elsewhere, 1); d.applyRead({ ok: true, epoch: 'e3', records: [] }); assert.equal(log.state().elsewhere, 0);
d.applyRecord({ ...running('z', 1), epoch: 'e3' }); own = false; d.detach({ watched: () => false }); own = true; d.applyRecord({ ...running('w', 1), epoch: 'e4' }); assert.equal(log.state().elsewhere, 0);
''',
    "ended_unseen": r'''
// A run found ended on coming back has no time: the page did not see it.
let own = true; const d = make({ ownerMatch: () => own }); d.applyRecord(running('a', 1)); d.applyRecord(running('b', 1)); open();
own = false; d.detach({ watched: () => false });
// The page's first runs, all left: the list stays, and the card's button opens it.
assert.deepEqual(listed(), ['2 runs went on in another workflow']); press(chip); assert.ok(visible(card)); open(); assert.ok(list());
advance(3600000); own = true; d.applyRead({ ok: true, epoch: 'e1', records: [done('a', 5), running('b', 6)] });
assert.deepEqual(listed(), ['Rendering frames', 'Take landed on the timeline']); assert.equal(log.state().results[0].endedAt, null);
assert.equal(walk(list()).filter(n => n.getAttribute('role') === 'listitem').at(-1).children[0].children[2].textContent, '');
d.applyRecord(done('b', 7)); assert.equal(log.state().results[0].endedAt, clock, 'seen as it happened');
// A driver that goes takes the list and the chip with it.
d.destroy(); advance(6000); assert.equal(at.hasRuns, false); assert.equal(at.idle, null); assert.equal(list(), undefined);
''',
    "publishes": r'''
// A run's updates reach the log and the open list; the router is told once each.
const d = make(); d.applyRecord(running('a', 1)); let told = 0; status.subscribe(() => { told += 1; }); told = 0;
for (let i = 2; i < 22; i++) d.applyRecord(running('a', i, i)); assert.equal(told, 20);
// The log can change alone, and is followed then too.
d.applyRecord(done('a', 30)); advance(6000); assert.equal(at.idle.key, 'a'); log.clear(); assert.deepEqual([at.hasRuns, at.idle], [false, null]);
''',
}


@pytest.mark.parametrize("name", CASES)
def test_the_runs_list(tmp_path, name):
    run_js(SETUP + CASES[name], tmp_path, name)


def test_every_page_gives_its_driver_the_log():
    for name in ("extension.js", "tab_entry.js", "generate_controls.js"):
        source = (ROOT / "web/js" / name).read_text(encoding="utf-8")
        call = re.search(r"createRunFeedbackDriver\(\{(.*?)ownerMatch", source, re.S)[1]
        assert "log: runLog()," in call, name
