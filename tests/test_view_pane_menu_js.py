"""The viewport pane menu in the browser (feature break Plan A, Phase 1).

- `view_pane_menu.js`: the rows for each kind of pane, In Gallery, save nodes,
  the Save Bridge cache, held and unavailable panes; the file-role mapping;
- `view_panes.js`: one `contextmenu` listener per pane, Shift + right-click left
  to the browser, Shift+F10 on a focused pane;
- `editor_context_menu.js`: `onClose` runs once however the menu closes;
- the widget's wiring (source checks).
"""

import json
from pathlib import Path

from test_view_panes_js import COORDINATOR, FAKE_DOM, node_run, url

ROOT = Path(__file__).resolve().parents[1]


def _source(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _rows(model, facts="{}"):
    return node_run(f"""
const M = await import({url("view_pane_menu.js")});
const facts = {facts};
const rows = M.paneMenuItems({json.dumps(model)}, facts);
console.log('RESULT=' + JSON.stringify(rows.map(r => r.type === 'separator' ? '-' : [r.id, r.label, !!r.disabled])));
""")


def image(name, kind="image", **extra):
    return {"kind": kind, "file": {"filename": name, "subfolder": "", "type": "temp"}, "available": True, **extra}


def view_model(entries, index=0, **extra):
    return {"source": {"kind": "view", "viewId": "v"}, "view": {"path": "9", "title": "Preview", "class_type": "PreviewImage"},
            "entries": entries, "entry": entries[index] if entries else None, "itemIndex": index,
            "result": {"prompt_id": "p1"}, **extra}


def test_menu_rows_for_each_kind_of_pane():
    one = _rows(view_model([image("a.png")]))
    # Phase 2's frame rows sit between Add to Gallery and Save File… (no frame
    # captured here, so Copy Image is off; Add to Guides needs none).
    assert one == [["add", "Add to Gallery", False], "-", ["add-guide", "Add to Guides", False],
                   ["copy-image", "Copy Image", True], "-", ["save-file", "Save File…", False]]
    many = _rows(view_model([image("a.png"), image("b.png"), {"kind": "unsupported", "file": None}], index=1))
    assert many[:2] == [["add-this", "Add this image to Gallery", False], ["add-all", "Add all 2 to Gallery", False]]
    held = _rows(view_model([image("a.png"), image("b.png")], held=True))
    assert held[0] == ["add", "Add to Gallery", False]
    video = _rows(view_model([image("a.mp4", "video"), image("b.mp4", "video")]))
    assert video[0][1] == "Add this video to Gallery"
    gone = _rows(view_model([image("a.png", available=False)]))
    assert gone == [["add", "Add to Gallery", True], "-", ["add-guide", "Add to Guides", True],
                    ["copy-image", "Copy Image", True], "-", ["save-file", "Save File…", True]]
    adding = _rows(view_model([image("a.png")]), "{ adding: true }")
    assert adding[0] == ["add", "Adding…", True]
    no_run = _rows(view_model([image("a.png")], result=None))
    assert no_run[0] == ["add", "Add to Gallery", True]
    # No menu: the browser's own shows (a timeline pane without a scene, a
    # sampling pane with nothing shown).
    assert _rows({"source": {"kind": "composite"}}) == []
    assert _rows(view_model([image("a.png")], sampling=True)) == []
    assert _rows(view_model([{"kind": "unsupported", "file": None}])) == []


def test_in_gallery_save_nodes_and_the_bridge_cache():
    facts = "{ inGallery: e => e.file.filename === 'a.png' ? 'asset-1' : '', role: e => M.projectFileRole(e.file, 'Proj') }"
    shown = _rows(view_model([image("a.png")]), facts)
    assert shown[0] == ["reveal", "In Gallery · Reveal", False]
    # Add all stays when the shown one is in the gallery; off once all are.
    pair = view_model([image("a.png"), image("b.png")])
    assert _rows(pair, facts)[:2] == [["reveal", "In Gallery · Reveal", False], ["add-all", "Add all 2 to Gallery", False]]
    every = "{ inGallery: () => 'asset-1', role: () => ({ role: '' }) }"
    assert _rows(pair, every)[:2] == [["reveal", "In Gallery · Reveal", False], ["add-all", "Add all 2 to Gallery", True]]
    save = view_model([image("thumb.png")])
    save["view"]["class_type"] = "SonderSaveVideo"
    assert _rows(save, facts)[0] == ["saved", "Saved by Sonder Save Video", True]
    bridge = view_model([{"kind": "image", "available": True,
                          "file": {"filename": "x.png", "subfolder": "sonder-projects/Proj/cache/bridge_out/p_7", "type": "output"}}])
    assert _rows(bridge, facts)[0] == ["bridge-reveal", "Saved by Save Bridge · Reveal", False]
    media = view_model([{"kind": "image", "available": True,
                         "file": {"filename": "x.png", "subfolder": "sonder-projects/Proj/media", "type": "output"}}])
    assert _rows(media, facts)[0] == ["saved", "Saved by a save node", True]  # not listed yet


def test_file_roles_keys_and_request_items():
    out = node_run(f"""
const M = await import({url("view_pane_menu.js")});
const f = (subfolder, type = 'output') => ({{ filename: 'x.png', subfolder, type }});
console.log('RESULT=' + JSON.stringify([
    M.projectFileRole(f('sonder-projects/Proj/media/Takes'), 'Proj'),
    M.projectFileRole(f('sonder-projects\\\\Proj\\\\cache\\\\bridge_out\\\\a'), 'Proj'),
    M.projectFileRole(f('sonder-projects/Other/media'), 'Proj'),
    M.projectFileRole(f('sonder-projects/Proj/media', 'temp'), 'Proj'),
    M.projectFileRole(f(''), ''),
    M.addedOutputKey('p1', '9', {{ file: f(''), revision: '3:4' }}) === M.addedOutputKey('p1', '9', {{ file: f(''), revision: '3:4' }}),
    M.addedOutputKey('p1', '9', {{ file: f(''), revision: '3:4' }}) === M.addedOutputKey('p1', '9', {{ file: f(''), revision: '3:5' }}),
    M.addedOutputKey('', '9', {{ file: f('') }}),
    M.outputItem({{ result: {{ prompt_id: 'p1' }}, view: {{ path: '9' }} }}, {{ file: {{ filename: 'x.png', subfolder: '', type: 'temp', extra: 1 }} }}, 2),
    M.outputItem({{ result: {{ prompt_id: 'p1' }}, view: {{ path: '9' }} }}, {{ file: {{ filename: 'x.png' }}, revision: '3:4' }}, 1).revision,
    // An asset's stored Windows path and the `/view` path name one file.
    M.projectPathKey('media\\\\Clip.MP4') === M.projectPathKey('./media/clip.mp4'),
    M.projectPathKey('media/a.png') === M.projectPathKey('media/b.png'),
    M.addingKey(0, {{ view: {{ path: '9' }} }}) === M.addingKey(0, {{ view: {{ path: '12' }} }}),
    M.addFailureText(new Error('Failed to fetch')),
    M.addFailureText(Object.assign(new Error('C:\\\\secret\\\\path: boom'), {{ status: 500 }})),
    M.addRefusalText('changed'),
]));
""")
    assert out[0] == {"role": "media", "sourcePath": "media/Takes/x.png"}
    assert out[1] == {"role": "bridge"}
    assert out[2] == out[3] == out[4] == {"role": ""}
    assert out[5] is True and out[6] is False and out[7] == ""
    assert out[8] == {"prompt_id": "p1", "source": "9", "file": {"filename": "x.png", "subfolder": "", "type": "temp"}, "position": 2}
    assert out[9] == "3:4"
    assert out[10] is True and out[11] is False
    assert out[12] is False  # a pane switched to another node is not "Adding…"
    # Never the raw error: a written sentence (its detail goes in the notice's detail).
    assert out[13] == "Add to Gallery got no answer from the server. Check the gallery before trying again."
    assert out[14] == "Add to Gallery failed."
    assert out[15] == "was rewritten after this pane showed it"


def test_a_pane_right_click_opens_the_menu_and_shift_leaves_it_to_the_browser():
    script = COORDINATOR.replace("COORD_URL", url("views_coordinator.js")).replace("AUDIO_URL", url("audio_ownership.js")) + f"""
const {{ mountViewPanes }} = await import({url("view_panes.js")});
const root = document.createElement('div');
const header = document.createElement('div');
document.body.append(root, header);
const sourceHost = {{ driverLanes: () => [], driverLabel: i => `Driver ${{i + 1}}`, getScene: () => ({{ guide_frames: [] }}),
    sceneAspect: () => 16 / 9, frame: () => 0, totalFrames: () => 48, isGuideTrackHidden: () => false, clock: {{ subscribe: () => () => {{}} }} }};
c.setVisible(true);
const calls = [];
let menuAnswer = true;
const panes = mountViewPanes({{ root, header, coordinator: c, audio, sourceHost, cache: {{}}, placeComposite: () => {{}},
    onContextMenu: (index, request) => {{ calls.push([index, request.x, request.y, !!request.model, request.keyboard]); return menuAnswer; }} }});
flushRaf();
const body = root.find(el => el.dataset.sonderPaneBody === '0');
let prevented = 0;
const fire = extra => body.dispatch('contextmenu', {{ clientX: 10, clientY: 20, preventDefault() {{ prevented++; }}, ...extra }});
fire({{}});
fire({{ shiftKey: true }});
menuAnswer = false;
fire({{}});
out.mouse = [calls.slice(), prevented, body.tabIndex];
out.listeners = (body.listeners.contextmenu || []).length;
// Zoom and pan cancel a press on an image or a video: the pane takes the focus all the
// same. Not from a control, another button, or a press the browser handles itself.
const press = extra => {{ document.activeElement = null; body.dispatch('mousedown', {{ button: 0, defaultPrevented: true, ...extra }}); return document.activeElement === body; }};
const on = control => ({{ closest: selector => (control && selector.split(', ').includes(control) ? {{}} : null) }});
out.press = [press({{ target: on('') }}), press({{ target: on('button') }}), press({{ target: on('input') }}),
    press({{ target: on(''), button: 2 }}), press({{ target: on(''), defaultPrevented: false }})];
// Shift+F10 on the focused pane, through keyboard ownership.
menuAnswer = true;
body.focus();
const consumed = [];
for (const f of (winListeners.keydown || [])) f({{ key: 'F10', shiftKey: true, target: body, preventDefault() {{ consumed.push('pd'); }},
    stopImmediatePropagation() {{ consumed.push('stop'); }}, stopPropagation() {{}} }});
out.keyboard = [calls.at(-1), consumed.length > 0];
// The Menu key: its release fires `contextmenu` on whatever has focus (our menu's
// first row by then); that one event is swallowed, a later right-click is not.
for (const f of (winListeners.keydown || [])) f({{ key: 'ContextMenu', target: body, preventDefault() {{}},
    stopImmediatePropagation() {{}}, stopPropagation() {{}} }});
const swallowed = [];
const docFire = () => {{ const ev = {{ defaultPrevented: false, preventDefault() {{ this.defaultPrevented = true; }}, stopPropagation() {{}} }};
    for (const f of (docListeners.contextmenu || [])) f(ev); return ev.defaultPrevented; }};
swallowed.push(docFire(), docFire());
out.menuKey = [calls.at(-1)[4], swallowed];
panes.destroy();
out.afterDestroy = (winListeners.keydown || []).length;
out.docAfterDestroy = (docListeners.contextmenu || []).length;
"""
    out = node_run(script + "\nconsole.log('RESULT=' + JSON.stringify(out));")
    calls, prevented, tab_index = out["mouse"]
    assert calls == [[0, 10, 20, True, False], [0, 10, 20, True, False]]  # the Shift press never reached the host
    assert prevented == 1 and tab_index == 0
    assert out["listeners"] == 1
    assert out["press"] == [True, False, False, False, False]
    assert out["keyboard"][0] == [0, 200, 150, True, True] and out["keyboard"][1]
    assert out["menuKey"] == [True, [True, False]]
    assert out["docAfterDestroy"] == 0


def test_context_menu_on_close_runs_once_however_it_closes():
    out = node_run(FAKE_DOM + f"""
const {{ openContextMenu }} = await import({url("editor_context_menu.js")});
const log = [];
const items = [{{ label: 'Pick', action: () => log.push('action') }}];
const first = openContextMenu({{ items, onClose: () => log.push('close1') }});
const row = document.body.find(el => el.attributes.role === 'menuitem');
row.click();
first();
const second = openContextMenu({{ items, onClose: () => log.push('close2') }});
openContextMenu({{ items, onClose: () => log.push('close3') }});  // the next menu closes this one
for (const f of (winListeners.keydown || [])) f({{ key: 'Escape', target: document.body, preventDefault() {{}},
    stopImmediatePropagation() {{}}, stopPropagation() {{}} }});
console.log('RESULT=' + JSON.stringify(log));
""")
    assert out == ["close1", "action", "close2", "close3"]


def test_the_widget_wires_the_menu_add_and_the_shortcut_overlay():
    panes = _source("web/js/view_panes.js")
    widget = _source("web/js/editor_widget.js")
    assert panes.count('body.addEventListener("contextmenu"') == 1
    assert "if (event.shiftKey) return; // the browser's own menu" in panes
    assert "onContextMenu: (index, request) => this._openViewPaneMenu(index, request)" in widget
    assert 'this._withMutationGesture("viewOutputAdd"' in widget
    add = widget[widget.index("async _addViewOutputsToGalleryWithinGesture"):]
    add = add[:add.index("\n    }\n")]
    # The send is shared with a View pane image's Add to Guides (Plan A Phase 2).
    assert "this._postViewOutputAdds(diagnostics, index, model, picked)" in add
    send = widget[widget.index("    async _postViewOutputAdds("):]
    send = send[:send.index("\n    }\n")]
    assert "/assets/from-output" in send and "retryOnConflict: false, maxAttempts: 1" in send
    assert 'this._deferOwnWrite(sent, ["assets"])' in send and "this._adoptOwnWrite(sent)" in send
    # The project is checked before the answer is adopted or any asset read.
    assert send.index("this._projectDirName() !== dirName") < send.index("this._deferOwnWrite(sent")
    assert "detail: projectErrorDetail(error)" in send
    lookup = widget[widget.index("    _viewOutputAssetId("):]
    assert "this._assetForProjectPath(role.sourcePath)" in lookup[:lookup.index("\n    }\n")]
    assert 'label: "Reveal"' in add
    assert '["Shift+F10 / Menu", "Open that menu on the focused pane"]' in widget
    assert '["Shift+Right-click", "The browser\'s own menu"]' in widget
