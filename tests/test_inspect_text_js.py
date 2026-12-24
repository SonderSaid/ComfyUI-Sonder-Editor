"""Text in Inspect (feature break Plan A, Phase 4).

- `output_text.js`: which assets are text, the cut note, the Range plan with an
  asset's own size, one `/view` read, a file that grew past its known size;
- `output_pane_text.js`: Inspect's own words (note, labels, the copy notice);
- `view_inspect_items.js`: a text pane is an item that reads through `loadText`,
  never the media cache;
- `inspect_overlay_scope.js`: Compare never takes text, At end's Next skips it;
- `shared_asset_gallery.js`: the text stage (sliced from the gallery onto stubs):
  Range, the empty file, the cut note from Content-Range, textContent only, Wrap,
  Copy, a pane's text; the side inspector's opening lines; the routing, Fit and
  Compare, the keys and the settings subscriber, from the source.
"""
import json
import re

from test_view_panes_js import FAKE_DOM, JS, node_run, url

GALLERY = JS / "shared_asset_gallery.js"
MIB = 1024 * 1024


def gallery_source():
    return GALLERY.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_text_assets_the_cut_note_the_range_with_a_size_and_one_view_read():
    out = node_run(f"""
const T = await import({url("output_text.js")});
const out = {{}};
const a = (path, type = 'artifact', extra = {{}}) => ({{ asset_type: type, path, ...extra }});
out.text = [a('notes/a.txt'), a('b.MD'), a('c.json'), a('d.csv'), a('e.log'), a('', 'artifact', {{ name: 'f.Txt' }})].map(T.isTextArtifact);
out.not = [a('a.png', 'image'), a('m.safetensors'), a('noext'), a('.txt'), a('a.txt', 'image'), null].map(T.isTextArtifact);
out.notes = [T.textCutNote(0), T.textCutNote({MIB}), T.textCutNote({3 * MIB}), T.textCutNote({int(3.25 * MIB)}), T.textCutNote({12 * MIB + 5}),
    T.textCutNote({MIB + 1}), T.textCutNote({MIB + 40000})];
out.ranges = [T.fileTextRange({{ size: 0 }}), T.fileTextRange({{ size: {MIB} }}), T.fileTextRange({{ size: {MIB + 1} }}),
    T.fileTextRange({{ size: null }}), T.fileTextRange({{ size: 'x' }}), T.fileTextRange({{ revision: '5:1', size: {4 * MIB} }})]
    .map(p => p.range);
const calls = [];
const fetchImpl = async (target, init) => (calls.push([target, init?.headers?.Range ?? null, !!init?.signal]),
    target === 'gone' ? {{ ok: false, status: 404 }}
        : {{ ok: true, status: 206, headers: {{ get: k => (k === 'Content-Range' ? 'bytes 0-2/9000' : null) }},
            arrayBuffer: async () => new TextEncoder().encode('abc').buffer }});
const read = await T.fetchTextFile(fetchImpl, 'view://a', {{ range: 'bytes=0-9', signal: new AbortController().signal }});
out.read = [read.ok, read.total, new TextDecoder().decode(read.buffer)];
out.gone = await T.fetchTextFile(fetchImpl, 'gone');
out.calls = calls;
// A file that grew past the size it was known by: read without a Range, shown cut.
const big = new Uint8Array({MIB} + 10).fill(97);
const cache = T.createOutputTextCache({{ fetchFile: async (entry, opts) => ({{ ok: true, status: 200, buffer: big.buffer, total: undefined, range: opts.range }}) }});
const grown = await cache.load('g', {{ kind: 'text', file: 'view://g', size: 10 }}, null);
out.grown = [grown.text.length, grown.truncated, grown.bytes];
const whole = await cache.load('g', {{ kind: 'text', file: 'view://g', size: 10 }}, null, {{ full: true }});
out.whole = [whole.text.length, whole.truncated];
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["text"] == [True] * 6
    assert out["not"] == [False] * 6
    assert out["notes"] == ["Showing the first 1 MB", "Showing the first 1 MB", "Showing the first 1 MB of 3 MB",
                            "Showing the first 1 MB of 3.3 MB", "Showing the first 1 MB of 12 MB",
                            "Showing the first 1 MB of more than 1 MB", "Showing the first 1 MB of more than 1 MB"]
    # A Range only past the limit, or when the size is unknown; the revision wins over `size`.
    assert out["ranges"] == [None, None, f"bytes=0-{MIB - 1}", f"bytes=0-{MIB - 1}", f"bytes=0-{MIB - 1}", None]
    assert out["read"] == [True, 9000, "abc"]
    assert out["gone"] == {"ok": False, "status": 404}
    assert out["calls"] == [["view://a", "bytes=0-9", True], ["gone", None, False]]
    assert out["grown"] == [MIB, True, MIB + 10]
    assert out["whole"] == [MIB + 10, False]


TEXT_BOX = FAKE_DOM + r"""
const P = await import(PANE_URL);
const out = {};
const settle = async () => { for (let i = 0; i < 6; i++) await new Promise(r => setTimeout(r, 0)); };
"""


def test_the_text_box_takes_inspects_words():
    out = node_run(TEXT_BOX.replace("PANE_URL", url("output_pane_text.js")) + """
const words = { note: r => `first part of ${r.bytes}`, whole: 'Open the whole file', label: 'Text file', empty: 'Empty file',
    longCopy: 'Use Open the whole file instead.' };
const container = document.createElement('div');
const box = P.mountOutputText({ container, words, load: async () => ({ text: 'abc', truncated: true, bytes: 77 }) });
await settle();
const text = container.find(e => e.dataset?.sonderPaneText);
const whole = container.find(e => e.dataset?.sonderTextWhole);
out.words = [whole.textContent, whole.parentElement.children[0].textContent, text.getAttribute('aria-label'), box.box() === text];
out.handle = box.textHandle().longCopy;
// Off a secure page, a text shown in part says Inspect's sentence.
const said = [];
P.copyText(box.textHandle(), m => said.push(m), { isSecureContext: false });
out.said = said;
const empty = document.createElement('div');
P.mountOutputText({ container: empty, words, load: async () => ({ text: '', truncated: false, bytes: 0 }) });
await settle();
out.empty = empty.find(e => e.dataset?.sonderPaneText).textContent;
// A pane keeps its own words.
const pane = document.createElement('div');
const paneBox = P.mountOutputText({ container: pane, load: async () => ({ text: 'x', truncated: true, bytes: 5 }) });
await settle();
out.pane = [pane.find(e => e.dataset?.sonderTextWhole).textContent, paneBox.textHandle().longCopy.includes("Save File")];
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["words"] == ["Open the whole file", "first part of 77", "Text file", True]
    assert out["handle"] == "Use Open the whole file instead."
    assert out["said"] == ["Use Open the whole file instead."]
    assert out["empty"] == "Empty file"
    assert out["pane"] == ["Open the whole text", True]


def test_a_text_pane_is_an_inspect_item_read_through_load_text():
    out = node_run(f"""
const {{ openInspectSession, inspectKind, inspectableKind, NOTE_NEWER }} = await import({url("view_inspect_items.js")});
const out = {{}};
const acquired = [];
const cache = {{ acquire(entry, holder) {{ acquired.push(entry.kind); return {{ ready: Promise.resolve({{ url: 'blob:x' }}), release() {{}} }}; }} }};
const textEntry = (key = 'text:0:abcd') => ({{ kind: 'text', file: null, text_key: key, source: '9', available: true }});
const model = (index, key, extra = {{}}) => ({{ index, source: {{ kind: 'view', viewId: 'v' + index }},
    view: {{ view_id: 'v' + index, label: 'Answer', class_type: 'PreviewAny', title: 'Model Answer' }},
    entry: textEntry(key), entries: [textEntry(key)], itemIndex: 0, loaded: true, condition: null, held: false,
    contentKey: 'text:p1:9:' + key, ...extra }});
out.kinds = [inspectableKind(model(0, 'k')), inspectKind(model(0, 'k')), inspectKind(model(0, 'k', {{ loaded: false }}))];
const loads = [];
let fail = false;
const loadText = async (m, opts) => (loads.push([m.index, !!opts.full]),
    fail ? {{ error: 'unavailable' }} : {{ text: opts.full ? 'whole' : 'part', truncated: !opts.full, bytes: 9 }});
const s = openInspectSession({{ models: [model(0, 'k0'), model(1, 'k1')], cache, anchorIndex: 0, loadText }});
out.ready = await s.ready;
await new Promise(r => setTimeout(r, 0));
out.items = s.items.map(i => [i.id, i.kind, i.key, i.details.find(([k]) => k === 'Kind')[1]]);
out.part = await s.textOf('pane:0');
out.full = await s.textOf('pane:0', {{ full: true }});
out.notText = await s.textOf('pane:9');
out.loads = loads;
out.acquired = acquired;
// The pane moved on to a newer text: the item says so and keeps its own.
s.refresh([model(0, 'k2'), model(1, 'k1')]);
out.note = s.items[0].note === NOTE_NEWER;
s.release();
out.released = await s.textOf('pane:0');
// Without a reader, a text pane is no item; a text that can't be read opens nothing.
const none = openInspectSession({{ models: [model(0, 'k')], cache, anchorIndex: 0 }});
out.none = await none.ready;
fail = true;
const gone = openInspectSession({{ models: [model(0, 'k')], cache, anchorIndex: 0, loadText }});
out.gone = await gone.ready;
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["kinds"] == ["text", "text", None]
    assert out["ready"] == {"ok": True}
    assert out["items"] == [["pane:0", "text", "file:text:p1:9:k0", "Text"], ["pane:1", "text", "file:text:p1:9:k1", "Text"]]
    assert out["part"] == {"text": "part", "truncated": True, "bytes": 9}
    assert out["full"] == {"text": "whole", "truncated": False, "bytes": 9}
    assert out["notText"] == {"error": "failed"}
    # One read per item at open (the pane's cache answers it), one whole read on demand.
    # The last read is the session that could not read its text.
    assert out["loads"] == [[0, False], [1, False], [0, False], [0, True], [0, False]]
    assert out["acquired"] == []
    assert out["note"] is True
    assert out["released"] == {"error": "failed"}
    assert out["none"] == {"error": "nothing"}
    assert out["gone"] == {"error": "unavailable"}


def test_compare_never_takes_text_and_at_end_skips_it():
    out = node_run(f"""
const S = await import({url("inspect_overlay_scope.js")});
const out = {{}};
out.comparable = [{{ asset_type: 'image' }}, {{ asset_type: 'video' }}, {{ asset_type: 'audio' }},
    {{ asset_type: 'artifact' }}, {{ asset_type: 'text', external: true }}, null].map(S.isComparableOverlayItem);
out.external = S.externalOverlayAsset({{ id: 'pane:0', kind: 'text', title: 'Answer · Pane 1' }}).asset_type;
const items = [
    {{ asset_id: 'v1', asset_type: 'video', path: 'a.mp4' }},
    {{ asset_id: 't1', asset_type: 'artifact', path: 'a.txt' }},
    {{ asset_id: 'p1', asset_type: 'text', external: true, path: '' }},
    {{ asset_id: 'v2', asset_type: 'video', path: 'b.mp4' }},
];
out.next = [S.nextPlayableOverlayItem(items, 'v1')?.asset_id, S.nextPlayableOverlayItem(items, 't1')?.asset_id,
    S.nextPlayableOverlayItem(items.slice(1, 3), 't1')];
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["comparable"] == [True, True, True, False, False, False]
    assert out["external"] == "text"
    assert out["next"] == ["v2", "v2", None]


def _text_section():
    source = gallery_source()
    start = source.index("    // ---------- Text stage (Plan A Phase 4)")
    end = source.index("    function renderSingleOverlay(")
    return source[start:end]


STAGE = FAKE_DOM + r"""
const { createOutputTextCache, decodeTextBytes, fetchTextFile, isTextArtifact, textCutNote } = await import(TEXT_URL);
const { mountOutputText, selectPaneText } = await import(PANE_URL);
const { keepFocusOnPointer } = await import(TOAST_URL);
const out = {};
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); };
const style = (el, css) => { el.style.cssText = css; return el; };
const makeActionButton = (variant = '') => { const b = document.createElement('button'); b.dataset.variant = variant; return b; };
const setActionButtonVariant = (b, v) => { b.dataset.variant = v; };
const CHROME = { textDim: '#888', text: '#eee' }, THEME = { fg1: '#ccc' };
let projectDir = 'P';
const currentProjectDir = () => projectDir;
const buildAssetViewUrl = (dir, path) => (path ? `view://${path}` : '');
const notes = [], settings = [];
const notifyWarning = (message, opts) => notes.push([message, opts.source]);
const persistInspectorSetting = (key, value) => settings.push([key, value]);
const state = { overlaySession: 1, overlayState: { textWrap: true, cleanupFns: [], external: null, applyTextWrap: null, textBox: null, textScroll: null } };
// /view: a Range is answered with its part and the file's size, like aiohttp's FileResponse.
const files = new Map();
const fetches = [];
globalThis.fetch = async (target, init = {}) => {
    const range = init.headers?.Range ?? null;
    fetches.push([target, range]);
    const bytes = files.get(target);
    if (!bytes) return { ok: false, status: 404 };
    if (range && bytes.length === 0) return { ok: false, status: 416 };
    const [, from, to] = /bytes=(\d+)-(\d+)/.exec(range || 'bytes=0-0') || [];
    const part = range ? bytes.slice(Number(from), Number(to) + 1) : bytes;
    return { ok: true, status: range ? 206 : 200, arrayBuffer: async () => part.buffer.slice(part.byteOffset, part.byteOffset + part.length),
        headers: { get: k => (k === 'Content-Range' && range ? `bytes ${from}-${Number(from) + part.length - 1}/${bytes.length}` : null) } };
};
const enc = s => new TextEncoder().encode(s);
const host = () => { const el = document.createElement('div'); document.body.appendChild(el); return el; };
const boxIn = el => el.find(e => e.dataset?.sonderPaneText);
const button = (el, label) => el.find(e => e.tagName === 'BUTTON' && e.textContent === label);
"""


def run_stage(body):
    script = (STAGE.replace("TEXT_URL", url("output_text.js")).replace("PANE_URL", url("output_pane_text.js"))
              .replace("TOAST_URL", url("editor_toast_view.js")) + _text_section() + body + "\nconsole.log('RESULT=' + JSON.stringify(out));")
    return node_run(script)


def test_inspect_text_stage_reads_the_first_megabyte_and_shows_characters():
    out = run_stage(f"""
files.set('view://notes/big.txt', new Uint8Array({3 * MIB}).fill(98));
files.set('view://notes/small.md', enc('<script>alert(1)</script>\\n# title'));
files.set('view://notes/empty.txt', new Uint8Array(0));
const asset = (id, path, size) => ({{ asset_id: id, asset_type: 'artifact', path, size_bytes: size }});
// Small: no Range, markup as characters, no cut note.
const small = host();
renderTextStage(asset('s', 'notes/small.md', 31), small);
await settle();
out.small = [boxIn(small).textContent, boxIn(small).children.length, small.find(e => e.dataset?.sonderTextWhole).parentElement.style.display];
// Large: the first MiB by Range, the note from Content-Range.
const big = host();
renderTextStage(asset('b', 'notes/big.txt', {3 * MIB}), big);
await settle();
const whole = big.find(e => e.dataset?.sonderTextWhole);
out.big = [boxIn(big).textContent.length, whole.parentElement.children[0].textContent, whole.textContent, whole.parentElement.style.display];
// Empty: read without a Range, says so.
const empty = host();
renderTextStage(asset('e', 'notes/empty.txt', 0), empty);
await settle();
out.empty = boxIn(empty).textContent;
// Size unknown and empty: the Range's 416 reads as empty.
const unknown = host();
renderTextStage({{ asset_id: 'u', asset_type: 'artifact', path: 'notes/empty.txt' }}, unknown);
await settle();
out.unknown = boxIn(unknown).textContent;
// Gone: says so, no text.
const gone = host();
renderTextStage(asset('g', 'notes/gone.txt', 4), gone);
await settle();
out.gone = gone.find(e => e.tagName === 'DIV' && e.textContent === 'This file is no longer there.') ? 'said' : 'silent';
out.fetches = fetches;
// Again: the cache answers, nothing is read.
const again = host();
renderTextStage(asset('b', 'notes/big.txt', {3 * MIB}), again);
await settle();
out.again = fetches.length;
""")
    assert out["small"] == ["<script>alert(1)</script>\n# title", 0, "none"]
    assert out["big"] == [MIB, "Showing the first 1 MB of 3 MB", "Open the whole file", "flex"]
    assert out["empty"] == "Empty file"
    assert out["unknown"] == "Empty file"
    assert out["gone"] == "said"
    # Always by Range, whatever size the asset was listed with: a stale size never reads more.
    assert out["fetches"] == [[f"view://notes/{name}", f"bytes=0-{MIB - 1}"]
                              for name in ("small.md", "big.txt", "empty.txt", "empty.txt", "gone.txt")]
    assert out["again"] == 5


def test_inspect_text_stage_wrap_copy_and_cleanup():
    out = run_stage(f"""
files.set('view://a.txt', new Uint8Array({MIB + 5}).fill(99));
const written = [];
globalThis.ClipboardItem = class {{ constructor(items) {{ this.items = items; }} }};
globalThis.isSecureContext = true;
Object.defineProperty(globalThis, 'navigator', {{ configurable: true,
    value: {{ clipboard: {{ write: async items => {{ for (const i of items) {{ const blob = await i.items['text/plain']; if (blob.type !== 'text/plain') throw new TypeError(blob.type); written.push((await blob.text()).length); }} }} }} }} }});
const el = host();
renderTextStage({{ asset_id: 'a', asset_type: 'artifact', path: 'a.txt', size_bytes: {MIB + 5} }}, el);
const copy = button(el, 'Copy');
copy.click();
out.early = notes.slice();
await settle();
const box = boxIn(el), wrap = button(el, 'Wrap');
out.wrap = [box.style.whiteSpace, wrap.dataset.variant, wrap.getAttribute('aria-pressed')];
// A press on either keeps the keys in the text.
let kept = 0; for (const b of [wrap, copy]) b.dispatch('mousedown', {{ preventDefault() {{ kept++; }} }});
out.pressKeeps = kept;
wrap.click();
out.unwrapped = [box.style.whiteSpace, wrap.dataset.variant, state.overlayState.textWrap, settings];
// The setting changed elsewhere (another tab): the stage takes it in place.
state.overlayState.textWrap = true;
state.overlayState.applyTextWrap();
out.applied = [box.style.whiteSpace, wrap.dataset.variant];
out.textBox = state.overlayState.textBox === box;
// Copy reads the whole file: one read without a Range.
copy.click();
await settle();
out.written = written;
out.lastFetch = fetches.at(-1);
state.overlayState.cleanupFns.splice(0).forEach(fn => fn());
out.cleaned = [state.overlayState.applyTextWrap, state.overlayState.textBox, el.find(e => e.dataset?.sonderPaneText)];
""")
    assert out["early"] == [["The file has not loaded yet.", "gallery"]]
    assert out["wrap"] == ["pre-wrap", "active", "true"]
    assert out["unwrapped"] == ["pre", "subtle", False, [["textWrap", False]]]
    assert out["applied"] == ["pre-wrap", "active"]
    assert out["textBox"] is True
    assert out["pressKeeps"] == 2
    assert out["written"] == [MIB + 5]
    assert out["lastFetch"] == ["view://a.txt", None]
    assert out["cleaned"] == [None, None, None]


def test_inspect_text_stage_keeps_its_scroll_across_a_rebuild_and_keys_texts_per_project():
    out = run_stage("""
files.set('view://a.txt', enc('x\\n'.repeat(500)));
const a = { asset_id: 'a', asset_type: 'artifact', path: 'a.txt', size_bytes: 1000 };
const first = host();
renderTextStage(a, first);
await settle();
boxIn(first).scrollTop = 420; boxIn(first).scrollLeft = 7;
// A rebuild of the same item (S, Metadata): cleanup, then the stage again.
state.overlayState.cleanupFns.splice(0).forEach(fn => fn());
const again = host();
renderTextStage(a, again);
await settle();
out.kept = [boxIn(again).scrollTop, boxIn(again).scrollLeft];
// Another item, or another Inspect, starts at the top.
state.overlayState.cleanupFns.splice(0).forEach(fn => fn());
state.overlaySession += 1;
const reopened = host();
renderTextStage(a, reopened);
await settle();
out.reopened = boxIn(reopened).scrollTop ?? 0;
// The same asset id in another project is another text.
const before = fetches.length;
projectDir = 'Q';
renderTextStage(a, host());
await settle();
out.otherProject = fetches.length - before;
""")
    assert out["kept"] == [420, 7]
    assert out["reopened"] == 0
    assert out["otherProject"] == 1


def test_inspect_text_stage_reads_a_panes_text_through_its_session():
    out = run_stage("""
const asked = [];
let answer = { text: 'pane text', truncated: true, bytes: 3 * 1024 * 1024 };
state.overlayState.external = { textOf: async (id, opts) => (asked.push([id, !!opts.full]), answer) };
const el = host();
renderTextStage({ asset_id: 'pane:1', asset_type: 'text', external: true }, el);
await settle();
const whole = el.find(e => e.dataset?.sonderTextWhole);
out.pane = [boxIn(el).textContent, whole.parentElement.children[0].textContent, whole.textContent, button(el, 'Copy').title];
answer = { error: 'unavailable' };
const gone = host();
renderTextStage({ asset_id: 'pane:2', asset_type: 'text', external: true }, gone);
await settle();
out.gone = gone.find(e => e.tagName === 'DIV' && e.textContent === 'This text is no longer kept. Run again to see it.') ? 'said' : 'silent';
out.asked = asked;
out.fetches = fetches.length;
""")
    assert out["pane"] == ["pane text", "Showing the first 1 MB of 3 MB", "Open the whole text", "Copy the whole text"]
    assert out["gone"] == "said"
    assert out["asked"] == [["pane:1", False], ["pane:2", False]]
    assert out["fetches"] == 0


def test_side_inspector_opening_lines_read_four_kilobytes_once():
    out = run_stage("""
files.set('view://long.txt', new Uint8Array(10000).fill(100));
files.set('view://short.txt', enc('one\\ntwo'));
files.set('view://empty.txt', new Uint8Array(0));
const a = (id, path, size) => ({ asset_id: id, asset_type: 'artifact', path, size_bytes: size });
out.long = await textAssetHead(a('l', 'long.txt', 10000));
out.long = [out.long.text.length, out.long.more];
out.short = await textAssetHead(a('s', 'short.txt', 7));
out.empty = await textAssetHead(a('e', 'empty.txt', 0));
out.cached = await textAssetHead(a('l', 'long.txt', 10000)) && fetches.length;
out.failed = await textAssetHead(a('g', 'gone.txt', 3));
files.set('view://gone.txt', enc('now'));
out.retried = await textAssetHead(a('g', 'gone.txt', 3));
out.fetches = fetches.slice();
for (let i = 0; i < 40; i++) { files.set(`view://n${i}.txt`, enc('x')); await textAssetHead(a(`n${i}`, `n${i}.txt`, 1)); }
out.kept = textHeads.size;
""")
    assert out["long"] == [4096, True]
    assert out["short"] == {"text": "one\ntwo", "more": False}
    assert out["empty"] == {"text": "", "more": False}
    assert out["cached"] == 3
    assert out["failed"] == {"error": "failed"}
    assert out["retried"] == {"text": "now", "more": False}
    assert out["fetches"] == [[f"view://{name}", "bytes=0-4095"]
                              for name in ("long.txt", "short.txt", "empty.txt", "gone.txt", "gone.txt")]
    assert out["kept"] == 32


def test_overlay_routes_text_hides_fit_and_compare_and_keeps_copy_keys():
    source = gallery_source()
    single = re.search(r"^    function renderSingleOverlay\(.*?^    \}\n", source, re.M | re.S)[0]
    # Text first (a text asset or a pane's text), then any other artifact, before media.
    text_at = single.index("if (isTextArtifact(asset) || (asset.external && asset.asset_type === \"text\"))")
    other_at = single.index('none.textContent = "No preview for this kind of file";')
    assert text_at < other_at < single.index('if (asset.asset_type === "image")')
    assert "renderTextStage(asset, content);" in single
    same = re.search(r"^    function sameTypeOverlayAssets\(.*?^    \}\n", source, re.M | re.S)[0]
    assert "if (!isComparableOverlayItem(asset)) return [];" in same
    assert "if (mediaShown) toolbarActions.appendChild(fitBtn);" in source
    assert "if (mediaShown || overlay.compareMode) toolbarActions.appendChild(compareBtn);" in source
    keys = re.search(r"^        const keyDownHandler = \(event\) => \{.*?^        \};\n", source, re.M | re.S)[0]
    text_keys = keys.index("const textBox = overlay.textBox?.isConnected ? overlay.textBox : null;")
    # Before any shortcut, the Ctrl/Cmd branch and C (Compare) included.
    assert text_keys < keys.index("if (event.ctrlKey || event.metaKey || event.altKey) return shouldCaptureOverlayShortcut(event);")
    assert text_keys < keys.index('if (event.key === "c" || event.key === "C")')
    assert 'if (key === "a") { selectPaneText(textBox); return true; }' in keys
    assert 'if (key === "c" || key === "x" || key === "insert") return PRESERVE_DEFAULT;' in keys
    # Home/End are overlay keys elsewhere; in the text they scroll.
    assert 'if (["home", "end", "pageup", "pagedown"].includes(key)) return PRESERVE_DEFAULT;' in keys
    capture = re.search(r"^const OVERLAY_CAPTURE_KEYS = new Set\(\[(.*?)\]\);", source, re.M | re.S)[1]
    assert '"Home"' in capture and '"End"' in capture
    # The side inspector: opening lines through textContent, Open in Inspect.
    assert "void textAssetHead(asset).then((result) => {" in source
    assert 'openText.textContent = "Open in Inspect";' in source
    section = _text_section()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert banned not in section
    assert "galleryTexts.destroy();" in source and "textHeads.clear();" in source


def test_inspect_text_wrap_setting_defaults_on_and_a_change_alone_skips_the_gallery_render():
    out = node_run(f"""
globalThis.window = {{ localStorage: {{ getItem() {{ return null; }}, setItem() {{}} }}, addEventListener() {{}}, dispatchEvent() {{}} }};
globalThis.localStorage = window.localStorage;
const S = await import({url("editor_settings.js")});
console.log('RESULT=' + JSON.stringify([S.DEFAULT_EDITOR_SETTINGS.inspector.textWrap, S.getEditorSettings().inspector.textWrap]));
""")
    assert out == [True, True]
    source = gallery_source()
    block = re.search(r"^    function applyEndOfMediaSetting\(.*?^    const unsubscribeSettings = subscribeEditorSettings\(.*?^    \}\);\n",
                      source, re.M | re.S)[0]
    apply_settings = re.search(r"^    function applyGallerySettings\(.*?^    \}\n", source, re.M | re.S)[0]
    result = node_run("""
const VALID_END_OF_MEDIA = new Set(['stop', 'loop', 'next']);
const { onlyRunCardChanged } = await import(SETTINGS_URL);
let listener = null, renders = 0, wraps = 0;
const subscribeEditorSettings = (fn) => { listener = fn; return () => {}; };
const base = { gallery: { sortMode: 'newest' }, inspector: { compareLayout: 'divider', endOfMedia: 'stop', textWrap: true } };
const initialSettings = JSON.parse(JSON.stringify(base));
const getEditorSettings = () => JSON.parse(JSON.stringify(base));
const state = { overlayState: { endOfMedia: 'stop', textWrap: true, applyEndOfMedia: () => {}, applyTextWrap: () => { wraps += 1; } } };
const detailLoader = { applySettings: () => false };
const syncDetailDemand = () => {}, updateControlState = () => {}, render = () => { renders += 1; };
const SORT_OPTIONS = [{ value: 'newest' }], DEFAULT_SORT_MODE = 'newest';
const normalizeGalleryTab = (v) => v, normalizeGalleryScope = (v) => v, normalizeGalleryView = (v) => v;
const DEFAULT_EDITOR_SETTINGS = { gallery: {} }, DEFAULT_INSPECTOR_SETTINGS = {};
""".replace("SETTINGS_URL", url("editor_settings.js")) + apply_settings + block + """
const send = (patch) => listener(JSON.parse(JSON.stringify({ ...base, ...patch, inspector: { ...base.inspector, ...(patch.inspector || {}) } })));
send({ inspector: { textWrap: false } });
const only = [renders, wraps, state.overlayState.textWrap];
send({ inspector: { textWrap: false, compareLayout: 'sideBySide' } });
console.log('RESULT=' + JSON.stringify({ only, other: [renders, state.overlayState.textWrap] }));
""")
    assert result == {"only": [0, 1, False], "other": [1, False]}
