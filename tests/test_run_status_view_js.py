"""Where run notifications show (feature break Plan C, Phase 1): the router over
the real notification Core and the real run feedback driver, so a change in how
either names or ends a run is caught here."""
import re

import pytest

from _mini_dom import ROOT, run_js

SETUP = r'''
const status = R.createRunStatusView();
let at = null; status.subscribe(p => { at = p; });
const cardText = () => at.card && (at.card.verb || at.card.message);
const toastTexts = () => at.toasts.map(n => n.verb || n.message);
'''

CASES = {
    "hidden_batch": r'''
// ✕ hides the card for the batch, not the run: the pill keeps it, later runs of the
// batch stay hidden, and the result is told as a toast.
const d = driver();
d.applyRecord(running('a', 1)); d.applyRecord(rec('b', 1, 'queued'));
assert.equal(cardText(), 'Rendering frames'); assert.equal(at.card.run.waiting, 1);
assert.deepEqual([at.chip, at.toasts.length], [null, 0]);
status.setSurface('editor'); status.hideCard();
assert.equal(at.card, null); assert.equal(at.chip, null); assert.equal(at.pill?.verb, 'Rendering frames');
// A Run pressed while others are unfinished joins the hidden batch.
d.applyRecord(rec('c', 1, 'queued'));
assert.equal(at.card, null);
d.applyRecord(done('a', 2)); d.applyRecord(running('b', 2));
assert.equal(at.card, null); assert.deepEqual(toastTexts(), ['Take landed on the timeline']);
status.toggleCard(); assert.equal(cardText(), 'Rendering frames'); status.toggleCard(); assert.equal(at.card, null);
d.applyRecord(done('b', 3)); d.applyRecord(running('c', 2)); d.applyRecord(done('c', 3));
assert.equal(at.card, null); assert.equal(at.pill, null);
assert.deepEqual(toastTexts(), ['Take landed on the timeline', 'Take landed on the timeline']);
// The queue drained: the next Run shows the card.
d.applyRecord(running('d', 1));
assert.equal(cardText(), 'Rendering frames');
d.applyRecord(done('d', 2));
assert.equal(cardText(), 'Take landed on the timeline', 'its result shows in the card');
status.hideCard();
assert.equal(at.card, null, 'and ✕ on a result dismisses it');
''',
    "detach_revive": r'''
// A workflow tab switch ends the live item and brings the run back under a new id.
let own = true;
const d = driver({ ownerMatch: () => own });
d.applyRecord(running('a', 1)); const before = at.card.id;
status.hideCard(); assert.equal(at.chip.id, before, 'the canvas keeps a chip');
own = false; d.detach({ watched: () => false });
assert.deepEqual([at.card, at.chip, at.toasts.length], [null, null, 0], 'a hidden run leaves no note');
own = true; d.applyRecord(running('a', 2, 5));
assert.notEqual(at.chip.id, before); assert.equal(at.card, null, 'still hidden');
// Shown again: the switch leaves its note in the card, and coming back replaces it.
status.showCard(); own = false; d.detach({ watched: () => false });
assert.equal(cardText(), 'Still running in another workflow');
own = true; d.applyRecord(running('a', 3, 6));
assert.equal(cardText(), 'Rendering frames'); assert.deepEqual(toastTexts(), []);
d.applyRecord(done('a', 4)); status.hideCard();
assert.deepEqual([at.card, at.toasts.length], [null, 0], 'the old note never comes back');
''',
    "two_workflows": r'''
// ✕ in one workflow survives ✕ in another (audit M1).
let host = 'h1';
const d = driver({ ownerMatch: r => r.host_ids.includes(host) });
const on = (h, pid, seq) => ({ ...running(pid, seq, seq), host_ids: [h] });
const leave = (to) => { host = to; d.detach({ watched: () => false }); };
d.applyRecord(on('h1', 'a', 1)); status.hideCard(); leave('h2');
d.applyRecord(on('h2', 'x', 1)); assert.equal(cardText(), 'Rendering frames', 'the other workflow has its own batch');
status.hideCard(); leave('h1');
d.applyRecord(on('h1', 'a', 2)); assert.equal(at.card, null); assert.ok(at.chip);
// Back before the other workflow's run has left (its item is still the live one):
// the card follows each run's own choice.
leave('h2'); d.applyRecord(on('h2', 'y', 1)); assert.equal(cardText(), 'Rendering frames');
host = 'h1'; d.applyRecord({ ...on('h1', 'a', 3), elapsed_ms: 900 });
assert.equal(at.card, null, 'a leads, and a is hidden');
d.applyRecord(done('a', 4)); assert.equal(cardText(), 'Rendering frames', 'y leads, and y is not');
''',
    "still_running": r'''
// "Still running in another workflow" is said once, and ends with its run.
let own = true; const all = () => { let l; N.subscribe(x => { l = x; })(); return l; };
const d = driver({ ownerMatch: () => own });
d.applyRecord(running('a', 1)); d.applyRecord(rec('b', 1, 'queued'));
own = false; d.detach({ watched: () => false });
assert.equal(cardText(), 'Still running in another workflow'); assert.deepEqual(toastTexts(), []);
assert.equal(all().length, 1, 'the other note does not linger unseen');
advance(1000); own = true; d.applyRecord(done('a', 2));
assert.equal(at.card, null); assert.deepEqual(toastTexts(), ['Take landed on the timeline']);
''',
    "old_failure": r'''
// A sticky failure gives the card to the next run and never takes it back.
const d = driver();
d.applyRecord(running('a', 1)); d.applyRecord(failed('a', 2));
assert.equal(cardText(), 'Failed in VAEDecode');
d.applyRecord(running('b', 1));
assert.equal(cardText(), 'Rendering frames'); assert.deepEqual(toastTexts(), ['Failed in VAEDecode']);
status.hideCard();
assert.equal(at.card, null); assert.deepEqual(toastTexts(), ['Failed in VAEDecode']);
status.showCard(); d.applyRecord(done('b', 2));
assert.equal(cardText(), 'Take landed on the timeline');
advance(6000);
assert.equal(at.card, null, 'b expired'); assert.deepEqual(toastTexts(), ['Failed in VAEDecode']);
''',
    "modes": r'''
// Pill Only and Off.
N.configureNotifications({ warning: 0 });
const d = driver(); status.setSurface('editor');
d.applyRecord(running('a', 1));
status.setMode('pill');
assert.equal(at.card, null); assert.equal(at.pill.verb, 'Rendering frames');
status.toggleCard(); assert.equal(cardText(), 'Rendering frames', 'the pill shows it for this batch'); status.toggleCard();
status.setSurface('canvas'); assert.equal(at.chip, null, 'the chip belongs to the card'); status.setSurface('editor');
// The setting is a newer choice than ✕ or the pill.
status.setMode('card'); status.hideCard(); status.setMode('pill'); status.setMode('card'); assert.equal(cardText(), 'Rendering frames'); status.setMode('pill'); assert.equal(at.card, null);
N.notifyProgress({ verb: 'Exporting', message: 'x', foreground: true, source: 'export' });
assert.equal(at.pill.verb, 'Rendering frames', 'a run leads an export'); assert.deepEqual(toastTexts(), ['Exporting']);
status.setMode('off');
assert.equal(at.card, null); assert.equal(at.pill.verb, 'Exporting', 'a suppressed run never masks the export');
status.toggleCard(); assert.equal(at.card, null);
const all = () => { let l; N.subscribe(x => { l = x; })(); return l; };
d.applyRecord(rec('a', 2, 'cancelled', { elapsed_ms: 60, terminal: { outcome: 'interrupted' } }));
assert.deepEqual(toastTexts(), ['Exporting']);
assert.deepEqual(all().map(n => n.source), ['export'], 'nothing sticky stays unseen in the Core');
d.applyRecord(running('b', 1)); d.applyRecord(failed('b', 2));
assert.deepEqual(toastTexts(), ['Exporting', 'Failed in VAEDecode'], 'failures always show');
// A held run the read no longer lists ends unconfirmed: also told.
d.applyRecord(running('c', 1)); d.applyRead({ ok: true, epoch: 'e1', records: [] });
assert.equal(toastTexts().at(-1), M.UNCONFIRMED_END);
''',
    "app": r'''
// Sonder App: runs come as snapshots, and a failure's detail is fetched.
let answer; const d = driver({ app: true, failureDetail: () => new Promise(r => { answer = r; }) });
status.setSurface('editor', { fixed: true }); status.setSurface('canvas');
assert.equal(at.surface, 'editor', 'a tab page stays an editor');
const run = (id, state) => ({ run_id: id, prompt_id: id, state });
d.applyAppRuns([run('a', 'running'), run('b', 'queued')]);
assert.equal(cardText(), 'Running');
status.hideCard(); d.applyAppRuns([run('a', 'landed'), run('b', 'running')]);
assert.equal(at.card, null); assert.deepEqual(toastTexts(), ['Take landed on the timeline']);
d.applyAppRuns([run('a', 'landed'), run('b', 'failed')]);
assert.equal(at.pill.verb, 'Running', 'still followed while its detail is read');
answer('Out of memory'); for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));
assert.equal(at.pill, null); assert.equal(at.toasts.find(n => n.tier === 'error').detail, 'Out of memory');
// Two runs ending in one snapshot: the followed one resolves in the card when it
// is told first; told after the other, both are toasts and the card goes.
const landed = () => at.toasts.filter(n => n.run?.kind === 'landed' && n.run.role === 'receipt').at(-1);
d.applyAppRuns([run('c', 'running'), run('d', 'queued')]); assert.equal(cardText(), 'Running');
d.applyAppRuns([run('c', 'landed'), run('d', 'landed')]);
assert.equal(cardText(), 'Take landed on the timeline');
d.applyAppRuns([run('e', 'queued'), run('f', 'running')]); assert.equal(cardText(), 'Running');
const count = landed().count;
d.applyAppRuns([run('e', 'landed'), run('f', 'landed')]);
assert.equal(at.card, null); assert.equal(landed().count, count + 2);
''',
    "one_publisher": r'''
// Every presenter ends on the same result, even when one of them changes something
// while it is told, and nothing is dismissed before all have seen it.
const seen = []; let once = true;
const view = R.createRunStatusView();
view.subscribe(p => { if (p.card && once) { once = false; view.hideCard(); } });
let last = null; view.subscribe(p => { last = p; seen.push(!!p.card); });
driver().applyRecord(running('a', 1));
assert.equal(last.card, null); assert.equal(seen.at(-1), false);
const room = { lift: 108, below: -8, above: 700 }, told = seen.length; view.setClearance(room); assert.equal(last.clearance, room);
view.setClearance({ ...room }); assert.equal(seen.length, told + 1, 'the same room is not published again'); view.setClearance(null); assert.equal(last.clearance, null);
''',
}


@pytest.mark.parametrize("name", CASES)
def test_run_items_are_placed(tmp_path, name):
    run_js(SETUP + CASES[name], tmp_path, name)


def test_only_the_fullscreen_owner_moves_the_canvas_surface():
    """Destroying an editor that is not the fullscreen one must not turn the
    page back into a canvas: the signal sits with the owner's own writes."""
    source = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    signals = re.findall(r"EditorWidget\._activeFullscreen = (this|null);\n\s+runStatus\(\)\.setSurface\(\"(\w+)\"\);", source)
    assert signals == [("this", "editor"), ("null", "canvas"), ("null", "canvas")]
    assert source.count("setSurface(") == 3
    destroy = source.rsplit("if (EditorWidget._activeFullscreen === this) {", 1)[1][:160]
    assert 'setSurface("canvas")' in destroy
    leave = source.split("    _exitFullscreen() {", 1)[1].split("\n    _toggleFullscreen", 1)[0]
    assert leave.index("if (!this.isFullscreen) return;") < leave.index('setSurface("canvas")')


def test_the_pill_answers_while_a_scene_loads():
    """The toolbar's groups go inert while a scene loads, and a pill among them
    re-wrapped the toolbar: it stands in the editor's top bar instead."""
    chrome = (ROOT / "web/js/editor_top_chrome.js").read_text(encoding="utf-8")
    toolbar = chrome.split("export function buildEditorToolbar(widget) {", 1)[1]
    assert re.findall(r"widget\._foregroundPill\b", toolbar) == ["widget._foregroundPill"], "made there, placed nowhere"
    widget = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    assert widget.count("toolbarButtons.prepend(this._foregroundPill)") == 1
    loading = widget.split("    _applySceneLoadingState() {", 1)[1].split("for (const element of targets)", 1)[0]
    assert "_foregroundPill" not in loading and "toolbarButtons" not in loading
