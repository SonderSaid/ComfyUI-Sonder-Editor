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
const [card, chip] = document.body.children;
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
assert.match(chip.textContent, /^3\/49 · \d+s$/);
advance(2000); assert.match(chip.textContent, /^3\/49 · 2s$/, 'its clock moves');
status.setSurface('editor'); assert.equal(visible(chip), false, 'the editor has the pill');
status.setSurface('canvas'); chip.fire('click');
assert.ok(visible(card)); assert.equal(visible(chip), false);
d.applyRecord(rec('a', 200, 'running', { stage: 'saving', elapsed_ms: 100 })); byLabel(card, 'Hide').fire('click');
assert.match(chip.textContent, /^Saving the take · /, 'nothing counted: what it does');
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
stored.set('sonder-editor-settings', JSON.stringify({ version: 1, notifications: { runCard: { show: 'nope', compact: 'yes' } } }));
const again = await import(url('editor_settings.js') + '?2');
assert.deepEqual(again.getEditorSettings().notifications.runCard, { show: 'card', compact: false });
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
// The editor's way back to a hidden card.
const C = await import(url('editor_top_chrome.js'));
const pill = C.makeForegroundPill(); document.body.append(pill);
const page = R.runStatus(); const widget = { _foregroundPill: pill }; C.wireForegroundPill(widget);
let shownCard; page.subscribe(p => { shownCard = p.card; }); page.setSurface('editor');
assert.equal(visible(pill), false);
const d = driver(); d.applyRecord(running('a', 1, 17));
assert.ok(visible(pill)); assert.match(pill.textContent, /^Rendering frames: 17\/49 · \d+s$/);
assert.equal(pill.getAttribute('aria-pressed'), 'true'); assert.equal(pill.fire('mousedown').defaultPrevented, true);
pill.fire('click'); assert.equal(shownCard, null); assert.equal(pill.getAttribute('aria-pressed'), 'false'); assert.ok(visible(pill));
pill.fire('click'); assert.ok(shownCard);
advance(3000); assert.match(pill.textContent, /3s$/);
d.applyRecord(done('a', 2)); assert.equal(visible(pill), false);
const job = N.notifyProgress({ verb: 'Exporting', message: 'x', foreground: true });
assert.match(pill.textContent, /^Exporting/); assert.equal(pill.getAttribute('aria-disabled'), 'true'); assert.equal(pill.getAttribute('aria-pressed'), null);
pill.fire('click'); assert.ok(visible(pill));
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
chip.fire('click', { detail: 2 }); assert.ok(visible(chip)); chip.fire('click', { detail: 1 }); assert.ok(visible(card));
''',
    "corner": r'''
let inset = null; status.subscribe(p => { inset = p.inset; });
const d = driver(); d.applyRecord(running('a', 1)); card.offsetHeight = 96; observed(); assert.equal(inset, 96);
byLabel(card, 'Hide').fire('click'); card.offsetHeight = 0; chip.offsetHeight = 26; observed(); assert.equal(inset, 26);
status.showCard(); d.applyRecord(done('a', 2)); advance(6000); chip.offsetHeight = 0; observed(); assert.equal(inset, 0);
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
const runStatus = () => ({{ setSurface: (...a) => calls.push(a) }});
const configureNotifications = () => {{}}, notificationCoreConfig = () => ({{}}), subscribeEditorSettings = () => {{}};
const canvas = () => {{ {block} }};
canvas(); canvas(); assert.deepEqual(calls, ['stack', 'card']);
calls.length = 0; there.clear();
{mount}
mountToastsOnce(); mountToastsOnce();
const surface = ['editor', {{ fixed: true }}];
assert.deepEqual(calls, ['stack', surface, 'card', surface]);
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
    _syncSettingsPanelControls() {{ this.synced = (this.synced || 0) + 1; }}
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
