"""Text in Views in the browser modules (feature break Plan A, Phase 3).

- `output_text.js`: the Range plan for a text file, the decode of a cut read,
  the per-page text cache (failures not kept, `full` never kept, eviction);
- `output_media_cache.js` `entryKey`: an inline text by its run, node and key;
- `views_model.js`: the text player, the Wrap option, the unavailable wording;
- `run_outputs_client.js` `fetchText`: the route and its headers in every host;
- `views_coordinator.js`: a text pane's request, by its hold once held;
- `output_pane_text.js`: textContent only, Wrap, the banner, Copy, empty text;
- `view_panes.js`: Wrap and Copy instead of Fit for a text pane;
- `view_pane_menu.js`: Add to Gallery, Copy Text and Save File… on a text pane.
"""

import json

from test_view_panes_js import COORDINATOR, FAKE_DOM, JS, node_run, run_coordinator, url


def text_entry(**extra):
    return {"index": 0, "kind": "text", "file": None, "mime": "text/plain", "source": "9", "channel": "text",
            "channel_index": 0, "text_key": "text:0:abcd", "text_rev": "abcd", "text_bytes": 5, "truncated": False,
            "available": True, **extra}


def test_text_file_range_decode_and_the_text_cache():
    out = node_run(f"""
const T = await import({url("output_text.js")});
const out = {{}};
out.ranges = [T.fileTextRange({{ revision: '100:5' }}), T.fileTextRange({{ revision: '{2 * 1024 * 1024}:5' }}),
    T.fileTextRange({{ revision: '' }})];
// A cut read ends inside a character: its broken tail goes, nothing else.
const bytes = new TextEncoder().encode('héllo €');
out.cut = T.decodeTextBytes(bytes.slice(0, bytes.length - 1).buffer, true);
out.whole = T.decodeTextBytes(bytes.buffer, false);
const inline = [], files = [];
let failNext = false;
const cache = T.createOutputTextCache({{
    fetchInline: async (request, opts) => (inline.push([request.key, !!opts.full]),
        failNext ? (failNext = false, {{ ok: false, status: 404, code: 'unavailable' }})
            : {{ ok: true, status: 200, text: opts.full ? 'whole' : 'part', truncated: !opts.full, bytes: 9 }}),
    fetchFile: async (entry, opts) => (files.push(opts.range),
        {{ ok: true, status: opts.range ? 206 : 200, buffer: new TextEncoder().encode('abc').buffer, total: opts.range ? 2000000 : 3 }}),
    maxChars: 10,
}});
const entry = {{ kind: 'text', file: null, text_key: 'k' }};
out.first = await cache.load('a', entry, {{ key: 'k' }});
out.again = await cache.load('a', entry, {{ key: 'k' }});
out.full = await cache.load('a', entry, {{ key: 'k' }}, {{ full: true }});
out.fullAgain = await cache.load('a', entry, {{ key: 'k' }}, {{ full: true }});
failNext = true;
out.failed = await cache.load('b', entry, {{ key: 'k2' }});
out.retried = await cache.load('b', entry, {{ key: 'k2' }});
out.inline = inline;
const file = {{ kind: 'text', file: {{ filename: 'a.txt', type: 'output' }}, revision: '2000000:1' }};
out.file = await cache.load('f', file, null);
out.files = files;
out.small = await cache.load('g', {{ kind: 'text', file: {{ filename: 'b.txt' }}, revision: '3:1' }}, null);
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["ranges"][0]["range"] is None
    assert out["ranges"][1]["range"] == "bytes=0-1048575"
    # An unknown size reads with a Range too (the pane never takes more than 1 MB).
    assert out["ranges"][2]["range"] == "bytes=0-1048575"
    assert out["cut"] == "héllo "
    assert out["whole"] == "héllo €"
    assert out["first"] == {"text": "part", "truncated": True, "bytes": 9}
    assert out["full"] == {"text": "whole", "truncated": False, "bytes": 9}
    assert out["failed"] == {"error": "unavailable"}
    assert out["retried"]["text"] == "part"
    # Kept once; `full` asked each time and never kept; a failure asked again.
    assert out["inline"] == [["k", False], ["k", True], ["k", True], ["k2", False], ["k2", False]]
    assert out["file"]["truncated"] is True and out["file"]["bytes"] == 2000000
    assert out["small"] == {"text": "abc", "truncated": False, "bytes": 3}
    assert out["files"] == ["bytes=0-1048575", None]


def test_entry_key_player_wrap_and_unavailable_wording():
    out = node_run(f"""
const {{ entryKey, fileKey }} = await import({url("output_media_cache.js")});
const V = await import({url("views_model.js")});
const text = {json.dumps(text_entry())};
const out = {{
    key: entryKey(text, 'p1'), other: entryKey(text, 'p2'), keyless: entryKey({{ ...text, text_key: '' }}, 'p1'),
    file: entryKey({{ kind: 'text', file: {{ filename: 'a.txt', subfolder: '', type: 'output' }} }}, 'p1')
        === fileKey({{ kind: 'text', file: {{ filename: 'a.txt', subfolder: '', type: 'output' }} }}),
    player: [V.entryPlayer(text), V.entryPlayer({{ kind: 'text', file: {{ filename: 'a.txt' }} }}),
        V.entryPlayer({{ kind: 'unsupported', file: null }})],
    wrap: [V.defaultPane(0).wrap, V.normalizePane({{ wrap: false }}, 0).wrap, V.normalizePane({{}}, 0).wrap],
    gone: V.mediaStatus('text_unavailable'),
}};
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["key"] == "text:p1:9:text:0:abcd"
    assert out["other"] != out["key"]
    assert out["keyless"] == ""
    assert out["file"] is True
    assert out["player"] == ["text", "text", "unsupported"]
    assert out["wrap"] == [True, False, True]
    assert out["gone"]["chip"] == "Unavailable"


def test_run_outputs_client_fetches_text_in_every_host():
    out = node_run(f"""
const {{ createRunOutputsClient }} = await import({url("run_outputs_client.js")});
const calls = [];
const headers = new Map([['X-Sonder-Text-Truncated', '1'], ['X-Sonder-Text-Bytes', '2000000']]);
const fetchImpl = async (u, init = {{}}) => (calls.push([u, init.headers || null]),
    u.includes('gone') ? {{ ok: false, status: 404, json: async () => ({{ ok: false, code: 'unavailable' }}) }}
        : {{ ok: true, status: 200, headers: {{ get: k => headers.get(k) || null }}, text: async () => 'hello' }});
const sdk = createRunOutputsClient({{ mode: 'sdk', apiURL: p => p, fetchImpl,
    identity: () => ({{ projectId: 'P', sessionId: 's1', secret: 'k', tabSessionId: 'tab-1', runIds: () => [], workflowId: 't2' }}) }});
const canvas = createRunOutputsClient({{ mode: 'canvas', apiURL: p => p, fetchImpl,
    identity: () => ({{ projectId: 'P', hostId: 'h1', sessionId: 'e1', workflowId: 'wf' }}) }});
const out = {{}};
out.sdk = await sdk.fetchText({{ promptId: 'p1', source: '9', key: 'text:0:ab' }});
out.held = await canvas.fetchText({{ promptId: 'p1', holdId: 'h7' }}, {{ full: true }});
out.gone = await canvas.fetchText({{ promptId: 'gone', source: '9', key: 'text:0:ab' }});
out.calls = calls.map(([u, h]) => [u, !!h && !!(h['X-Sonder-SDK-Secret'] || h['x-sonder-sdk-secret'] || Object.keys(h).length)]);
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["sdk"] == {"ok": True, "status": 200, "text": "hello", "truncated": True, "bytes": 2000000}
    assert out["calls"][0][0].startswith("/sonder-editor/sdk/session/s1/runs/p1/text?")
    assert "source=9" in out["calls"][0][0] and "key=text%3A0%3Aab" in out["calls"][0][0]
    assert out["calls"][1][0].startswith("/sonder-editor/project/P/runs/p1/text?host_id=h1&session_id=e1")
    assert "hold_id=h7" in out["calls"][1][0] and "full=1" in out["calls"][1][0] and "source=" not in out["calls"][1][0]
    assert out["gone"] == {"ok": False, "status": 404, "code": "unavailable"}


def test_coordinator_gives_a_text_pane_its_request_and_its_hold():
    out = run_coordinator("""
const texts = [];
client.fetchText = async (request, opts) => (texts.push([request, !!opts.full]),
    { ok: true, status: 200, text: 'hi', truncated: false, bytes: 2 });
c.setVisible(true); c.setLayout({count: 2}); c.assign(1, {kind: 'view', viewId: 'a'}); await settle();
const entry = { index: 0, kind: 'text', file: null, source: '9', text_key: 'text:0:ab', text_rev: 'ab', available: true };
answer.sources = { '9': { state: 'ok', result: { prompt_id: 'p1', fresh: true, run: {}, entries: [entry] } } };
client.hint(); await settle();
let model = c.paneModel(1);
out.model = [model.textRequest, model.contentKey];
out.loaded = await c.loadText(model);
out.again = await c.loadText(model);
answer.holds = [{ hold_id: 'h1', state: 'ok', prompt_id: 'p1', entry, run: {} }];
await c.hold(1); await settle(); client.hint(); await settle();
model = c.paneModel(1);
out.held = [model.held, model.textRequest, model.contentKey];
out.full = await c.loadText(model, { full: true });
out.texts = texts;
out.notText = await c.loadText({ entry: { kind: 'image' } });
""")
    assert out["model"] == [{"promptId": "p1", "source": "9", "key": "text:0:ab", "holdId": ""}, "text:p1:9:text:0:ab"]
    assert out["loaded"] == {"text": "hi", "truncated": False, "bytes": 2}
    # Held: read by its hold, under the same key (the pane does not remount).
    assert out["held"] == [True, {"promptId": "p1", "source": "9", "key": "text:0:ab", "holdId": "h1"}, "text:p1:9:text:0:ab"]
    assert out["texts"] == [[{"promptId": "p1", "source": "9", "key": "text:0:ab", "holdId": ""}, False],
                            [{"promptId": "p1", "source": "9", "key": "text:0:ab", "holdId": "h1"}, True]]
    assert out["notText"] == {"error": "failed"}


TEXT_PANE = FAKE_DOM + r"""
const P = await import(PANE_URL);
const out = {};
const settle = async () => { for (let i = 0; i < 6; i++) await new Promise(r => setTimeout(r, 0)); };
const written = [];
globalThis.ClipboardItem = class { constructor(items) { this.items = items; } };
// As Firefox: a blob whose type is not exactly the item's is refused.
const plain = async item => { const blob = await item.items['text/plain']; if (blob.type !== 'text/plain') throw new TypeError(`type ${blob.type}`); return blob; };
globalThis.isSecureContext = true;
Object.defineProperty(globalThis, 'navigator', { configurable: true,
    value: { clipboard: { write: async items => { for (const i of items) written.push(await (await plain(i)).text()); } } } });
"""


def run_pane(body):
    return node_run(TEXT_PANE.replace("PANE_URL", url("output_pane_text.js")) + body + "\nconsole.log('RESULT=' + JSON.stringify(out));")


def test_text_pane_shows_text_as_characters_wraps_and_copies_the_whole_text():
    out = run_pane("""
const container = document.createElement('div');
const loads = [], conditions = [];
const markup = '<script>alert(1)</script>\\n<b>bold</b>';
const pane = P.mountOutputText({ container, wrap: true, onCondition: c => conditions.push(c),
    load: async opts => (loads.push(!!opts.full), opts.full ? { text: markup + ' and the rest', truncated: false, bytes: 99 }
        : { text: markup, truncated: true, bytes: 99 }) });
await settle();
const box = container.find(e => e.dataset?.sonderPaneText);
out.text = box.textContent;
out.children = box.children.length;
out.wrap = box.style.whiteSpace;
pane.setWrap(false);
out.nowrap = box.style.whiteSpace;
const note = container.find(e => e.dataset?.sonderTextWhole)?.parentElement;
out.note = [note.style.display, note.textContent.startsWith(P.TRUNCATED_NOTE)];
out.loaded = [pane.loaded(), conditions];
pane.copyAll(); await settle();
out.written = written;
out.handle = pane.textHandle().shown.truncated;
out.loads = loads;
pane.destroy();
out.gone = container.children.length;
// Empty text: says so; a text that is gone: the pane's unavailable wording.
const empty = document.createElement('div');
P.mountOutputText({ container: empty, load: async () => ({ text: '', truncated: false, bytes: 0 }) });
await settle();
out.empty = empty.find(e => e.dataset?.sonderPaneText).textContent;
const goneConditions = [];
P.mountOutputText({ container: document.createElement('div'), onCondition: c => goneConditions.push(c),
    load: async () => ({ error: 'unavailable' }) });
await settle();
out.unavailable = goneConditions;
""")
    # textContent: the markup is characters, no element made from it.
    assert out["text"] == "<script>alert(1)</script>\n<b>bold</b>"
    assert out["children"] == 0
    assert out["wrap"] == "pre-wrap" and out["nowrap"] == "pre"
    assert out["note"] == ["flex", True]
    assert out["loaded"] == [True, [None]]
    # Copy reads the whole text when the pane shows a part.
    assert out["written"] == ["<script>alert(1)</script>\n<b>bold</b> and the rest"]
    assert out["loads"] == [False, True]
    assert out["handle"] is True
    assert out["gone"] == 0
    assert out["empty"] == "Empty text"
    assert out["unavailable"] == ["text_unavailable"]


def test_text_pane_bar_has_wrap_and_copy_and_no_fit_link_or_sound():
    script = COORDINATOR.replace("COORD_URL", url("views_coordinator.js")).replace("AUDIO_URL", url("audio_ownership.js")) + f"""
const {{ mountViewPanes }} = await import({url("view_panes.js")});
const root = document.createElement('div');
const header = document.createElement('div');
document.body.append(root, header);
const sourceHost = {{ driverLanes: () => [], driverLabel: i => `Driver ${{i + 1}}`, getScene: () => ({{ guide_frames: [] }}),
    sceneAspect: () => 16 / 9, frame: () => 0, totalFrames: () => 48, isGuideTrackHidden: () => false, clock: {{ subscribe: () => () => {{}} }} }};
client.fetchText = async () => ({{ ok: true, status: 200, text: '<b>hello</b>', truncated: false, bytes: 12 }});
c.setVisible(true);
const panes = mountViewPanes({{ root, header, coordinator: c, audio, sourceHost, cache: {{}}, placeComposite() {{}} }});
globalThis.onCoordinatorChange = () => panes.update();
c.setLayout({{count: 2}}); c.assign(1, {{kind: 'view', viewId: 'a'}}); await settle();
const entry = {json.dumps(text_entry())};
answer.sources = {{ '9': {{ state: 'ok', result: {{ prompt_id: 'p1', fresh: true, run: {{}}, entries: [entry] }} }} }};
client.hint(); await settle(); flushRaf(); await settle(); flushRaf();
const cell = root.children[1];
out.labels = cell.all(e => e.tagName === 'BUTTON').map(b => b.textContent);
const wrap = cell.all(e => e.tagName === 'BUTTON' && e.textContent === 'Wrap')[0];
out.pressed = wrap?.getAttribute('aria-pressed');
out.text = cell.find(e => e.dataset?.sonderPaneText)?.textContent ?? null;
const box = cell.find(e => e.dataset?.sonderPaneText);
wrap.click(); flushRaf(); await settle(); flushRaf();
out.wrapped = [c.layout().panes[1].wrap, box.style.whiteSpace, cell.find(e => e.dataset?.sonderPaneText) === box];
panes.destroy();
"""
    out = node_run(script + "\nconsole.log('RESULT=' + JSON.stringify(out));")
    assert "Wrap" in out["labels"] and "Copy" in out["labels"]
    assert "Fit" not in out["labels"] and "Link" not in out["labels"]
    assert out["pressed"] == "true"
    assert out["text"] == "<b>hello</b>"
    # Wrap off: stored on the pane, applied to the same box (no remount, no re-read).
    assert out["wrapped"] == [False, "pre", True]


def _rows(model, facts="{}"):
    return node_run(f"""
const M = await import({url("view_pane_menu.js")});
const facts = {facts};
const rows = M.paneMenuItems({json.dumps(model)}, facts);
console.log('RESULT=' + JSON.stringify(rows.map(r => r.type === 'separator' ? '-' : [r.id, r.label, !!r.disabled])));
""")


def view_model(entries, index=0, **extra):
    return {"source": {"kind": "view", "viewId": "v"}, "view": {"path": "9", "title": "Preview Any", "class_type": "PreviewAny"},
            "entries": entries, "entry": entries[index] if entries else None, "itemIndex": index,
            "result": {"prompt_id": "p1"}, **extra}


def test_text_pane_menu_rows_items_and_keys():
    loaded = "{ text: { shown: { text: 'hi' } }, clipboard: '' }"
    rows = _rows(view_model([text_entry()]), loaded)
    assert rows == [["add", "Add to Gallery", False], "-", ["copy-text", "Copy Text", False], "-",
                    ["save-file", "Save File…", False]]
    # Not loaded yet: Copy Text and Save File… wait; Add to Gallery does not.
    waiting = _rows(view_model([text_entry()]), "{ text: null, clipboard: '' }")
    assert waiting == [["add", "Add to Gallery", False], "-", ["copy-text", "Copy Text", True], "-",
                       ["save-file", "Save File…", True]]
    two = _rows(view_model([text_entry(), text_entry(index=1, channel_index=1, text_key="text:1:ef")]), loaded)
    assert two[:2] == [["add-this", "Add this text to Gallery", False], ["add-all", "Add all 2 to Gallery", False]]
    # A text file a node saved (SaveText): a file like any other, saved from /view.
    saved = _rows(view_model([text_entry(file={"filename": "a.txt", "subfolder": "", "type": "output"}, text_key="")]),
                  "{ text: null, clipboard: '' }")
    assert saved[-1] == ["save-file", "Save File…", False]
    out = node_run(f"""
const M = await import({url("view_pane_menu.js")});
const entry = {json.dumps(text_entry())};
const model = {json.dumps(view_model([text_entry()]))};
console.log('RESULT=' + JSON.stringify({{
    item: M.outputItem(model, entry, 1),
    key: M.addedOutputKey('p1', '9', entry),
    refusal: M.addRefusalText('empty_text'),
    name: M.textFileName('Preview Any', 'Proj', 'Scene 1', 2, new Date(2026, 11, 20, 9, 5, 7)),
}}));
""")
    assert out["item"] == {"prompt_id": "p1", "source": "9", "file": None, "position": 1, "key": "text:0:abcd"}
    assert out["key"] == json.dumps(["p1", "9", "text", "text:0:abcd"], separators=(",", ":"))
    assert "empty text" in out["refusal"]
    assert out["name"] == "Preview_Any_Proj_Scene_1_20261220-090507_0002.txt"


def test_copy_off_a_secure_page_copies_a_whole_shown_text_and_says_why_not_for_a_part():
    out = run_pane("""
const notes = [];
const copied = [];
const env = { isSecureContext: false, navigator: {}, document: { body: document.body,
    createElement: tag => { const el = document.createElement(tag); el.select = () => {}; return el; },
    execCommand: cmd => { copied.push(cmd); return true; } } };
const wholeBlob = () => { throw new Error('not read'); };
P.copyText({ shown: { text: 'all of it', truncated: false }, wholeBlob }, m => notes.push(m), env);
P.copyText({ shown: { text: 'part', truncated: true }, wholeBlob }, m => notes.push(m), env);
out.copied = copied;
out.notes = notes;
out.leftover = document.body.children.length;
""")
    assert out["copied"] == ["copy"]
    assert len(out["notes"]) == 1 and "needs a secure page" in out["notes"][0] and "Save File" in out["notes"][0]
    assert out["leftover"] == 0


def test_text_pane_keys_select_and_copy_natively_and_never_reach_timeline_shortcuts():
    out = run_pane("""
const box = document.createElement('div'); box.dataset.sonderPaneText = 'true';
const inner = document.createElement('span'); box.appendChild(inner);
const other = document.createElement('div');
box.closest = sel => (sel === P.PANE_TEXT_SELECTOR ? box : null);
inner.closest = box.closest;
other.closest = () => null;
let selected = null;
const doc = { createRange: () => ({ selectNodeContents: n => { selected = n; } }),
    getSelection: () => ({ removeAllRanges() {}, addRange() {} }) };
P.selectPaneText(box, doc);
out.found = [P.paneTextBoxFor(inner) === box, P.paneTextBoxFor(other, null), P.paneTextBoxFor(other, inner) === box];
out.selected = selected === box;
""")
    assert out["found"] == [True, None, True]
    assert out["selected"] is True
    widget = (JS / "editor_widget.js").read_text(encoding="utf-8")
    consumer = widget[widget.index("this._editorKeyConsumer = (e) => {"):]
    exemption = consumer.index("paneTextBoxFor(activeTarget, activeElement)")
    # Before the editor's own shortcuts (X clears In/Out, C razor, A animatic).
    assert exemption < consumer.index('if (key === "x" || key === "X")')
    assert exemption < consumer.index('if (key === "c" || key === "C")')
    block = consumer[exemption:exemption + 400]
    assert 'normalizedKey === "a") { selectPaneText(paneText); return true; }' in block
    assert '["c", "x", "insert"].includes(normalizedKey)) return PRESERVE_DEFAULT' in block
    assert "box.tabIndex = 0" in (JS / "output_pane_text.js").read_text(encoding="utf-8")


def test_copy_text_row_off_a_secure_page_and_the_hold_refusal_for_size():
    insecure = "'Copy needs a secure page (localhost or https)'"
    whole = _rows(view_model([text_entry()]), "{ text: { shown: { text: 'hi', truncated: false } }, clipboard: %s }" % insecure)
    part = _rows(view_model([text_entry()]), "{ text: { shown: { text: 'hi', truncated: true } }, clipboard: %s }" % insecure)
    assert whole[2] == ["copy-text", "Copy Text", False]
    assert part[2] == ["copy-text", "Copy Text", True]
    coordinator = (JS / "views_coordinator.js").read_text(encoding="utf-8")
    assert 'answerHold.code === "too_large" ? "This text can\'t be held' in coordinator


def test_text_modules_never_parse_markup_and_the_limit_matches_the_server():
    for name in ("output_text.js", "output_pane_text.js"):
        source = (JS / name).read_text(encoding="utf-8")
        assert "innerHTML" not in source and "insertAdjacentHTML" not in source and "outerHTML" not in source, name
    import re
    server = (JS.parents[1] / "server" / "output_media.py").read_text(encoding="utf-8")
    client = (JS / "output_text.js").read_text(encoding="utf-8")
    assert re.search(r"^TEXT_ENTRY_MAX_BYTES = 1024 \* 1024$", server, re.M)
    assert re.search(r"^export const TEXT_SHOW_MAX_BYTES = 1024 \* 1024;$", client, re.M)


def test_a_copy_whose_read_and_write_both_fail_is_one_notice_and_no_unhandled_rejection():
    out = node_run(TEXT_PANE.replace("PANE_URL", url("output_pane_text.js")) + f"""
const T = await import({url("output_text.js")});
const unhandled = [], notes = [];
process.on('unhandledRejection', error => unhandled.push(String(error)));
console.warn = () => {{}};
// The item takes a promise inside the click, before the text is read.
let taken = null;
T.copyTextToClipboard(new Promise(() => {{}}), {{ ClipboardItem: class {{ constructor(items) {{ taken = items['text/plain'] instanceof Promise; }} }},
    navigator: {{ clipboard: {{ write: async () => {{}} }} }} }});
out.taken = taken;
// Save File and Open the whole text keep the charset.
out.saved = T.textBlob('x').type;
// This write never looks at the item, so nobody else handles its promise.
navigator.clipboard.write = async () => {{ throw new Error('no clipboard'); }};
P.copyText({{ shown: {{ text: 'a', truncated: true }}, wholeBlob: async () => {{ throw new Error('no read'); }} }}, (...args) => notes.push(args));
await settle(); await settle();
out.notes = notes;
out.unhandled = unhandled;
console.log('RESULT=' + JSON.stringify(out));
""")
    assert out["taken"] is True
    assert out["saved"] == "text/plain;charset=utf-8"
    assert out["notes"] == [["The text could not be copied.", "no read"]]
    assert out["unhandled"] == []
