"""Frame actions on viewport panes, in the browser (feature break Plan A, Phase 2).

- `view_pane_menu.js`: the frame rows for an image, a video, a sampling preview and
  the timeline pane (its top clip), with the lock, a frame not ready and a page where Copy cannot work; the Save Frame file name and the
  frame number;
- `pane_frame_capture.js`: the capture at the right-click, the guide cap, Copy's
  clipboard check and its synchronous write;
- the wiring (source checks): the capture taken when the menu opens and dropped
  after, the scene and playhead frozen then, the three Add to Guides callers sharing
  one tail, Copy written inside the pick;
- the timeline pane's Save and Copy, run: the browser's capture, or the original's
  frame from the server, one read at a time.
"""

import json
import re
from pathlib import Path

from test_view_panes_js import node_run, url

ROOT = Path(__file__).resolve().parents[1]


def _source(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _method(source, name):
    match = re.search(rf"^    (?:async )?{re.escape(name)}\(", source, re.M)
    assert match, name
    end = re.search(r"^    \}$", source[match.end():], re.M)
    return source[match.start():match.end() + end.end()]


def _rows(model, facts="{}"):
    return node_run(f"""
const M = await import({url("view_pane_menu.js")});
const facts = {facts};
const rows = M.paneMenuItems({json.dumps(model)}, facts);
console.log('RESULT=' + JSON.stringify(rows.map(r => r.type === 'separator' ? '-' : [r.id, r.label, !!r.disabled, r.reason || ''])));
""")


def entry(name, kind):
    return {"kind": kind, "file": {"filename": name, "subfolder": "", "type": "temp"}, "available": True}


def view_model(entries, **extra):
    return {"source": {"kind": "view", "viewId": "v"}, "view": {"path": "9", "title": "Preview", "class_type": "PreviewImage"},
            "entries": entries, "entry": entries[0], "itemIndex": 0, "result": {"prompt_id": "p1"}, **extra}


READY = "{ ready: true, width: 4, height: 2, mediaTime: 1.5 }"
BUSY = "{ ready: false, reason: 'The video is still loading this frame' }"


def frame_rows(rows):
    return [row for row in rows if row != "-" and row[0] not in ("add", "add-this", "add-all", "save-file", "reveal")]


def test_a_video_pane_offers_three_frame_actions():
    ready = frame_rows(_rows(view_model([entry("a.mp4", "video")]), f"{{ capture: {READY} }}"))
    assert ready == [["frame-guide", "Add Frame to Guides", False, ""],
                     ["frame-save", "Save Frame as PNG…", False, ""],
                     ["frame-copy", "Copy Frame", False, ""]]
    busy = frame_rows(_rows(view_model([entry("a.mp4", "video")]), f"{{ capture: {BUSY} }}"))
    assert all(row[2] and row[3] == "The video is still loading this frame" for row in busy)
    locked = frame_rows(_rows(view_model([entry("a.mp4", "video")]), f"{{ capture: {READY}, guidesLocked: true }}"))
    assert locked[0] == ["frame-guide", "Add Frame to Guides (locked)", True, "The Guides track is locked"]
    assert not locked[1][2] and not locked[2][2]  # Save and Copy do not touch the Guides track
    no_copy = frame_rows(_rows(view_model([entry("a.mp4", "video")]),
                               f"{{ capture: {READY}, clipboard: 'Copy needs a secure page (localhost or https)' }}"))
    assert no_copy[2] == ["frame-copy", "Copy Frame", True, "Copy needs a secure page (localhost or https)"]
    # A run nobody knows: the frame cannot be registered, but it can still be saved.
    orphan = frame_rows(_rows(view_model([entry("a.mp4", "video")], result=None), f"{{ capture: {READY} }}"))
    assert orphan[0][2] and not orphan[1][2]


def test_an_image_pane_offers_add_to_guides_and_copy_image():
    rows = frame_rows(_rows(view_model([entry("a.png", "image")]), f"{{ capture: {READY} }}"))
    assert rows == [["add-guide", "Add to Guides", False, ""], ["copy-image", "Copy Image", False, ""]]
    # Add to Guides places the file: it needs no captured frame.
    loading = frame_rows(_rows(view_model([entry("a.png", "image")]), "{ capture: null }"))
    assert loading[0] == ["add-guide", "Add to Guides", False, ""] and loading[1][2]
    saver = view_model([entry("thumb.png", "image")])
    saver["view"]["class_type"] = "SonderSaveVideo"
    assert frame_rows(_rows(saver, f"{{ capture: {READY} }}"))[0][2]
    # A .bmp or .tif output is registered as an artifact: it can never be a guide.
    bmp = frame_rows(_rows(view_model([entry("a.bmp", "image")]), f"{{ capture: {READY} }}"))
    assert bmp[0] == ["add-guide", "Add to Guides", True, "Only a PNG, JPEG, WebP or GIF image can be a guide"]
    assert not bmp[1][2]  # Copy Image still works


def test_audio_offers_no_frame_actions_and_sampling_only_save_and_copy():
    audio = _rows(view_model([entry("a.wav", "audio")]), f"{{ capture: {READY} }}")
    assert frame_rows(audio) == []
    sampling = _rows(view_model([entry("a.png", "image")], sampling=True), f"{{ capture: {READY} }}")
    assert sampling == [["frame-save", "Save Frame as PNG…", False, ""], ["frame-copy", "Copy Frame", False, ""]]
    assert _rows(view_model([entry("a.png", "image")], sampling=True), "{ capture: null }") == []


def test_the_timeline_pane_acts_on_its_top_clip():
    model = {"source": {"kind": "composite"}}
    rows = _rows(model, "{ timeline: { clip: { name: 'hero.mp4' } } }")
    assert rows == [["clip-name", "Top clip: hero.mp4", True, ""],
                    ["frame-guide", "Add Frame to Guides", False, ""],
                    ["frame-save", "Save Frame as PNG…", False, ""],
                    ["frame-copy", "Copy Frame", False, ""]]
    none = _rows(model, "{ timeline: { clip: null } }")
    assert none[0][1] == "No clip at the playhead"
    assert all(row[2] and row[3] == "No clip at the playhead" for row in none[1:])
    locked = _rows(model, "{ timeline: { clip: { name: 'a.mp4' } }, guidesLocked: true }")
    assert locked[1] == ["frame-guide", "Add Frame to Guides (locked)", True, "The Guides track is locked"]


def test_the_file_name_and_the_frame_number():
    out = node_run(f"""
const M = await import({url("view_pane_menu.js")});
const when = new Date(2026, 11, 20, 9, 5, 7);
console.log('RESULT=' + JSON.stringify([
    M.frameFileName('Hero Preview', 'My Proj', 'Scene / One', 42, when),
    M.frameFileName('', '', '', 0, when),
    M.frameFileName('__a  b__', 'Proj - One', 'x', 3.6, when),
    M.frameAt(1.5, 24), M.frameAt(0.999999, 30), M.frameAt(-1, 24), M.frameAt(2, 0), M.frameAt(1 / 3, 30),
    M.frameAt(2, undefined),
    // No frame rate: named by the time, never by a guessed frame.
    M.frameFileName('Clip', 'P', 'S', null, when, 1.25),
    M.addFailureText(new Error('Failed to fetch'), 'Add to Guides'),
    M.addFailureText(Object.assign(new Error('x'), {{ status: 500 }}), 'Add to Guides'),
]));
""")
    assert out[0] == "Hero_Preview_My_Proj_Scene_One_20261220-090507_f42.png"
    assert out[1] == "frame_20261220-090507_f0.png"
    # Save Bridge's sanitizer (`media_naming.sanitize_component`), parity-checked below.
    assert out[2] == "a_b_Proj_-_One_x_20261220-090507_f4.png"
    assert out[3:9] == [36, 29, 0, None, 10, None]
    assert out[9] == "Clip_P_S_20261220-090507_t1250ms.png"
    assert out[10] == "Add to Guides got no answer from the server. Check the gallery before trying again."
    assert out[11] == "Add to Guides failed."


def test_the_capture_and_the_guide_cap():
    out = node_run(f"""
const drawn = [];
globalThis.OffscreenCanvas = class {{
    constructor(w, h) {{ this.width = w; this.height = h; }}
    getContext() {{ return {{ drawImage: (src, x, y, w, h) => drawn.push([src.tag || 'canvas', w, h]) }}; }}
    async convertToBlob(opts) {{ return {{ type: opts.type, size: [this.width, this.height] }}; }}
}};
const C = await import({url("pane_frame_capture.js")});
const video = (extra) => ({{ tagName: 'VIDEO', tag: 'video', seeking: false, readyState: 4, videoWidth: 1920, videoHeight: 1080, currentTime: 2.25, ...extra }});
const ok = C.captureElementFrame(video());
const png = await C.capturePng(ok);
const capped = await C.capturePng(ok, 960);
const notCapped = await C.capturePng(ok, 4000);
console.log('RESULT=' + JSON.stringify([
    [ok.ready, ok.width, ok.height, ok.mediaTime],
    png.size, capped.size, notCapped.size,
    C.captureElementFrame(video({{ seeking: true }})),
    C.captureElementFrame(video({{ readyState: 1 }})).reason,
    C.captureElementFrame({{ tagName: 'IMG', complete: false, naturalWidth: 0 }}).reason,
    C.captureElementFrame({{ tagName: 'IMG', tag: 'img', complete: true, naturalWidth: 10, naturalHeight: 20 }}).mediaTime,
    // An image is drawn only at the pick: no canvas at the right-click.
    (() => {{ const n = drawn.length; const c = C.captureElementFrame({{ tagName: 'IMG', tag: 'img', complete: true, naturalWidth: 10, naturalHeight: 20 }}); return [n === drawn.length, !c.canvas, !!c.source]; }})(),
    await C.capturePng(C.captureElementFrame({{ tagName: 'IMG', tag: 'img', complete: true, naturalWidth: 10, naturalHeight: 20 }})).then(b => [b.size, drawn.at(-1)]),
    C.captureElementFrame({{ tagName: 'AUDIO' }}),
    C.captureElementFrame(null),
    C.cappedSize(1080, 1920, 960), C.cappedSize(100, 50, 0),
    drawn[0],
]));
""")
    assert out[0] == [True, 1920, 1080, 2.25]
    assert out[1] == [1920, 1080] and out[2] == [960, 540] and out[3] == [1920, 1080]
    assert out[4] == {"ready": False, "reason": "The video is still loading this frame"}
    assert out[5] == "The video is still loading this frame"
    assert out[6] == "The image is still loading"
    assert out[7] == 0
    assert out[8] == [True, True, True]
    assert out[9] == [[10, 20], ["img", 10, 20]]
    assert out[10] is None and out[11] is None
    assert out[12] == {"width": 540, "height": 960} and out[13] == {"width": 100, "height": 50}
    assert out[14] == ["video", 1920, 1080]  # drawn at the video's own size


def test_copy_needs_a_secure_page_and_takes_the_promise_unawaited():
    out = node_run(f"""
const C = await import({url("pane_frame_capture.js")});
const written = [];
class Item {{ constructor(map) {{ this.map = map; }} }}
const env = {{ isSecureContext: true, ClipboardItem: Item,
    navigator: {{ clipboard: {{ write: (items) => {{ written.push(items[0].map['image/png'] instanceof Promise); return Promise.resolve(); }} }} }} }};
C.copyPngToClipboard(new Promise(() => {{}}), env);
console.log('RESULT=' + JSON.stringify([
    C.clipboardUnavailable(env),
    C.clipboardUnavailable({{ ...env, isSecureContext: false }}),
    C.clipboardUnavailable({{ ...env, ClipboardItem: undefined }}),
    C.clipboardUnavailable({{ ...env, navigator: {{}} }}),
    written,
]));
""")
    assert out[0] == ""
    assert out[1] == out[2] == out[3] == "Copy needs a secure page (localhost or https)"
    assert out[4] == [True]  # the PNG is still being made when the write is called


def test_the_capture_is_taken_when_the_menu_opens_and_dropped_after():
    panes = _source("web/js/view_panes.js")
    open_menu = panes[panes.index("function openPaneMenu("):]
    open_menu = open_menu[:open_menu.index("\n    }\n")]
    assert "cells[index]?.content?.captureFrame?.()" in open_menu
    # Phase 3 adds the text pane's text beside the capture.
    assert "onContextMenu(index, { x, y, model, keyboard, capture, text })" in open_menu
    for module in ("web/js/output_pane_media.js", "web/js/sampling_pane_media.js"):
        assert "captureFrame: () =>" in _source(module) and "captureElementFrame(" in _source(module), module
    widget = _source("web/js/editor_widget.js")
    menu = _method(widget, "_openViewPaneMenu")
    assert "onClose: () => setTimeout(() => { held.capture = null; }, 0)" in menu
    # The scene, the playhead and the timeline's top clip are frozen at the right-click.
    assert "const pressed = { sceneId: String(this.activeSceneId || \"\"), playhead: this.playhead," in menu
    assert "this._timelinePaneTarget(pressed.playhead)" in menu
    assert "guidesLocked: this._isGuideTrackLocked()" in menu
    target = _method(widget, "_timelinePaneTarget")
    assert "this._getClipsAtFrame(playhead).filter((item) => this._isRenderClip(item)).at(-1)" in target


def test_the_pick_and_the_three_add_to_guides_callers():
    widget = _source("web/js/editor_widget.js")
    pick = _method(widget, "_onViewPaneMenuPick")
    # A View frame's PNG is started in the pick, while the capture is held.
    assert "capturePng(capture, this._guideSnapshotMaxLongEdge())" in pick
    assert "this._addClipFrameToGuides(pressed.clip, pressed)" in pick
    out = _method(widget, "_paneFrameOut")
    # Copy is written synchronously in the pick: no wait before the clipboard write.
    copy = out[out.index('if (mode === "copy")'):]
    assert "copyPngToClipboard(png)" in copy and "await" not in out
    # Save and Copy on the timeline read the original, uncapped.
    timeline = _method(widget, "_timelineFramePng")
    assert "captureSourceFrame?.(clip.source_path, sourceFrame, 0)" in timeline
    frame = _method(widget, "_addViewFrameToGuidesWithinGesture")
    assert "/assets/output-frame" in frame and "this._reportFrameNotAdded(error)" in frame
    assert frame.index("_reserveRunCutoff") < frame.index("await ")
    assert frame.index('this._deferOwnWrite(sent, ["assets"])') < frame.index("this._placeGuideFromAsset(")
    image = _method(widget, "_addViewImageToGuidesWithinGesture")
    assert image.index("_reserveRunCutoff") < image.index("await ")
    assert "this._postViewOutputAdds(" in image and "pressed.sceneId" in image
    assert 'this._withMutationGesture("viewFrameToGuides"' in widget
    assert 'this._withMutationGesture("viewImageToGuides"' in widget


FRAME_OUT = ("_paneFrameOut", "_timelineFramePng", "_clipSourceFrames", "_claimFrameRead", "_readOriginalFrame",
             "_endFrameReadNotice")


def _frame_out(body):
    """Save and Copy over the widget's own methods. `sent` lists the server's requests,
    each answered by `answer(i, value)`; `out` what was saved, copied or warned."""
    widget = _source("web/js/editor_widget.js")
    after = "".join(re.findall(r"^const ORIGINAL_FRAME_(?:NOTICE_AFTER|TIMEOUT)_MS = \d+;$", widget, re.M))
    view_url = re.search(r"^export (function buildProjectAssetViewURL\(.*?^\})", widget, re.M | re.S)[1]
    return node_run(f"""
const {{ frameFileName, frameAt }} = await import({url("view_pane_menu.js")});
{after}
const out = [], sent = [], notices = [], timers = [];
globalThis.setTimeout = (fn, ms) => {{ timers.push([fn, ms]); return timers.length; }};
globalThis.clearTimeout = (id) => {{ if (id) timers[id - 1] = null; }};
const slow = (ms = 1000) => timers.forEach((t, i) => {{ if (t?.[1] === ms) {{ timers[i] = null; t[0](); }} }});
const tick = async () => {{ for (let i = 0; i < 30; i++) await null; }};
console.warn = () => {{}};
const api = {{ apiURL: (path) => path }};
{view_url}
globalThis.fetch = (url, {{ signal }} = {{}}) => new Promise((ok, no) => {{
    sent.push({{ url, ok, no }});
    signal?.addEventListener('abort', () => no(signal.reason));
}});
const answer = (i, value) => sent[i].ok(typeof value === 'string' ? {{ ok: true, blob: async () => value }}
    : {{ ok: false, status: 500, json: async () => value }});
const notifyProgress = (n) => {{ notices.push(n.message); return {{ dismiss: () => notices.push('gone') }}; }};
const notifyWarning = (text, {{ detail }}) => out.push(['warned', text, detail]);
const downloadBlob = (blob) => out.push(['saved', blob]);
let clipboard = (png) => png.then((blob) => {{ out.push(['copied', blob]); }});
const copyPngToClipboard = (png) => clipboard(png);
let capturePane = async () => 'pane'; const capturePng = () => capturePane();
class Widget {{
{chr(10).join(_method(widget, name) for name in FRAME_OUT)}
}}
const w = Object.assign(new Widget(), {{ projectDir: '/p/One', _effectiveFps: 24, activeScene: {{ name: 'S' }},
    _projectDirName() {{ return this.projectDir.split('/').pop(); }},
    _ensureViewportSurface: () => ({{ captureSourceFrame: (...args) => capture(...args) }}) }});
let captured = [], capture = async (...args) => {{ captured.push(args); return null; }};
const model = {{ source: {{ kind: 'composite' }} }};
const clip = {{ source_path: 'media/hero.mov', timeline_start_frame: 10, source_in_frame: 5 }};
const asset = {{ asset_id: 'a 1', asset_type: 'video', fps: 48, frame_count: 100 }};
const pressed = (extra = {{}}) => ({{ clip, asset, clipName: 'hero.mov', playhead: 20, dirName: 'One', proxy: true, ...extra }});
const {{ default: assert }} = await import('node:assert/strict');
{body}
console.log('RESULT=true');
""")


def test_a_proxied_clips_frame_comes_from_the_server():
    """The original's native frame: scene frame 15 at 24 is frame 31 of a 48 fps file."""
    _frame_out("""
w._paneFrameOut('save', model, null, pressed()); await tick();
assert.deepEqual(captured, [], 'the browser cannot read it');
assert.equal(sent[0].url, '/sonder-editor/project/One/assets/a%201/frame?index=31');
answer(0, 'png'); await tick(); assert.deepEqual(out, [['saved', 'png']]);
w._paneFrameOut('copy', model, null, pressed({ playhead: 900 })); await tick();
assert.match(sent[1].url, /index=99$/, 'never past the last frame');
answer(1, { error: 'The video has no frame 99' }); await tick();
assert.deepEqual(out[1], ['warned', 'The frame could not be copied.', 'The video has no frame 99']);
""")


def test_a_playable_clip_asks_the_server_only_when_the_capture_fails():
    _frame_out("""
capture = async (...args) => { captured.push(args); return { blob: 'browser' }; };
w._paneFrameOut('copy', model, null, pressed({ proxy: false })); await tick();
assert.deepEqual([captured, sent.length, out], [[['media/hero.mov', 15, 0]], 0, [['copied', 'browser']]]);
capture = async () => null; w._paneFrameOut('save', model, null, pressed({ proxy: false })); await tick(); assert.equal(sent.length, 1);
answer(0, 'one'); await tick();
// The scene, its rate and the project change while the capture runs: nothing of the request does.
capture = async () => { w._effectiveFps = 60; w.projectDir = '/p/Two'; throw new Error('no'); };
w._paneFrameOut('save', model, null, pressed({ proxy: false })); await tick();
assert.equal(sent[1].url, '/sonder-editor/project/One/assets/a%201/frame?index=31');
answer(1, 'two'); await tick(); assert.deepEqual(out.slice(1), [['saved', 'one'], ['saved', 'two']]);
// A clip the gallery does not know: said, not asked.
w._paneFrameOut('save', model, null, pressed({ asset: null, proxy: false })); await tick();
assert.equal(sent.length, 2); assert.deepEqual(out[3], ['warned', 'The frame could not be saved.', "The clip's file is not in the gallery"]);
// An image clip's file is the pressed project's too.
w._paneFrameOut('save', model, null, pressed({ asset: { asset_type: 'image' } })); await tick(); assert.match(sent[2].url, /sonder-projects%2FOne%2Fmedia/);
""")


def test_a_newer_copy_replaces_an_older_one_and_saves_all_finish():
    _frame_out("""
w._paneFrameOut('copy', model, null, pressed()); w._paneFrameOut('save', model, null, pressed({ playhead: 21 }));
w._paneFrameOut('copy', model, null, pressed({ playhead: 22 })); await tick();
// The first copy is off, in silence; the save goes on, then the second copy.
assert.deepEqual(out, []); const at = (i) => Number(sent[i].url.split('=')[1]);
assert.deepEqual(sent.map((_, i) => at(i)).slice(-1), [33], 'one read at a time');
answer(sent.length - 1, 'save'); await tick(); assert.equal(at(sent.length - 1), 35); answer(sent.length - 1, 'copy'); await tick();
assert.deepEqual(out, [['saved', 'save'], ['copied', 'copy']]);
// A View pane's copy replaces a waiting one as well.
w._paneFrameOut('copy', model, null, pressed()); await tick();
w._paneFrameOut('copy', { source: { kind: 'view' }, entry: { kind: 'image' } }, { ready: true }, {}); await tick();
assert.deepEqual(out.slice(2), [['copied', 'pane']]);
// The editor closes: a read under way neither saves nor warns.
w._paneFrameOut('save', model, null, pressed()); await tick(); w._destroyed = true; w._frameSaves.abort(); await tick();
assert.equal(out.length, 3); assert.equal(w._frameReadsWaiting, 0);
""")
    destroy = _method(_source("web/js/editor_widget.js"), "destroy")
    assert "this._frameCopy?.abort();" in destroy and "this._frameSaves?.abort();" in destroy


def test_a_picture_made_too_late_is_dropped():
    """Past the read: a View pane's or an image's PNG takes time to encode as well."""
    _frame_out("""
let made; const view = { source: { kind: 'view' }, entry: { kind: 'image' } };
capturePane = () => new Promise(ok => { made = ok; });
w._paneFrameOut('copy', view, { ready: true }, {}); const first = made;
w._paneFrameOut('copy', view, { ready: true }, {}); made('B'); await tick(); first('A'); await tick();
assert.deepEqual(out, [['copied', 'B']], 'the newer copy stays, and nothing is said');
w._paneFrameOut('save', view, { ready: true }, {}); w._frameSaves.abort(); made('late'); await tick(); assert.equal(out.length, 1);
""")


def test_a_refused_clipboard_ends_its_read():
    _frame_out("""
const unheard = []; process.on('unhandledRejection', (e) => unheard.push(e));
clipboard = async () => { throw Object.assign(new Error('no'), { name: 'NotAllowedError' }); };
w._paneFrameOut('copy', model, null, pressed()); await tick(); slow();
assert.equal(out.length, 1); assert.match(out[0][1], /did not allow copying/);
assert.equal(w._frameReadsWaiting, 0); assert.deepEqual(notices, []);
clipboard = () => { throw new Error('sync'); }; w._paneFrameOut('copy', model, null, pressed()); await tick();
await new Promise(r => setImmediate(r)); assert.equal(out.length, 2); assert.deepEqual(unheard, []);
""")


def test_a_read_that_hangs_does_not_hold_up_the_next():
    _frame_out("""
w._paneFrameOut('save', model, null, pressed()); w._paneFrameOut('save', model, null, pressed()); await tick(); assert.equal(sent.length, 1);
slow(90000); await tick(); assert.deepEqual(out, [['warned', 'The frame could not be saved.', 'Reading the frame took too long']]);
assert.equal(sent.length, 2); answer(1, 'next'); await tick(); assert.deepEqual(out[1], ['saved', 'next']);
""")


def test_reading_says_so_only_when_it_takes_long():
    _frame_out("""
w._paneFrameOut('save', model, null, pressed()); await tick(); assert.equal(timers.filter(t => t?.[1] === 1000).length, 1);
answer(0, 'quick'); await tick(); slow(); assert.deepEqual(notices, []);
w._paneFrameOut('save', model, null, pressed()); w._paneFrameOut('save', model, null, pressed()); await tick(); slow();
assert.deepEqual(notices, ['Reading the original frame…'], 'one for both');
answer(1, 'a'); await tick(); assert.equal(notices.length, 1, 'the second still reads'); answer(2, {}); await tick();
assert.deepEqual(notices, ['Reading the original frame…', 'gone']);
assert.deepEqual(out[2], ['warned', 'The frame could not be saved.', 'The server could not read the frame (500)']);
""")


def test_a_guide_and_a_saved_frame_count_the_same():
    guide = _method(_source("web/js/editor_widget.js"), "_addClipFrameToGuidesWithinGesture")
    assert "this._clipSourceFrames(clip, sourceAsset, pressedPlayhead)" in guide
    assert "rateRatio" not in guide


def test_the_frame_name_parts_match_save_bridges_sanitizer():
    from server import media_naming

    samples = ["Project-MinimaxH3-References-Sample - Testground Performance", "__a  b__", "Scene / One", "é ü x", "a_b-c"]
    out = node_run(f"""
const M = await import({url("view_pane_menu.js")});
const when = new Date(2026, 0, 2, 3, 4, 5);
console.log('RESULT=' + JSON.stringify({json.dumps(samples)}.map(s => M.frameFileName(s, '', '', 0, when))));
""")
    for sample, name in zip(samples, out):
        part = media_naming.sanitize_component(sample) or "frame"
        assert name == f"{part}_20260102-030405_f0.png", sample


def test_guide_image_extensions_mirror_the_gallery():
    from server.timeline_state import IMAGE_ASSET_EXTS

    text = _source("web/js/view_pane_menu.js")
    line = next(l for l in text.splitlines() if l.startswith("export const GUIDE_IMAGE_EXTS"))
    assert sorted(json.loads(line[line.index("["):line.rindex("]") + 1])) == sorted(IMAGE_ASSET_EXTS)
