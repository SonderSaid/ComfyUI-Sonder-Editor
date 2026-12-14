"""The editor shows it is loading until its scene is there (Exit wait Phase 2).

From a project's load until its first scene read applies, the editor holds a
placeholder: no scene, 241 frames, an unloaded list of models. Edits made against
it were dropped with no word or applied wrongly (Model changed the project's
template, + Scene made a scene from the placeholder). Now:

* one state, `_sceneLoading()`, set only where `_fetchScenes` applied a read and
  cleared on every project switch;
* the scene controls are inert and dimmed, the scene pill says *Loading…*;
* gestures that are still reachable (References *Add to timeline*, the gallery's
  scene aspect, + Scene, Model) refuse aloud, and the field commits refuse
  without a scene, so no field shows a value that was not applied;
* the key consumer takes the authoring keys, so none reaches the graph behind;
* a failed first read is read again twice (1 s, 2 s), then the editor says
  *Could not load the scene.* with Retry, which a reconnect also presses.

Each case drives the real `EditorWidget` prototype under Node; the DOM, the
network and the render calls are stood in for.
"""

import json
import re
from pathlib import Path

from test_project_mutation_queue import _run_gesture_node


ROOT = Path(__file__).resolve().parents[1]
WIDGET = ROOT / "web" / "js" / "editor_widget.js"
NOTES_URL = (ROOT / "web" / "js" / "editor_notifications.js").as_uri()


def _method(source: str, name: str) -> str:
    start = re.search(rf"\n    (?:async )?{re.escape(name)}\(", source)
    assert start, name
    end = re.search(r"\n    (?:async )?[_a-zA-Z][_a-zA-Z0-9]*\([^)]*\) \{\r?\n", source[start.end():])
    return source[start.start(): start.end() + (end.start() if end else len(source))]


_HOST = f"""
    const notes = await import({NOTES_URL!r});
    const toasts = [];
    // Every message shown, a coalesced update of one slot included.
    notes.subscribe((list) => {{ for (const n of list) {{
        if (!toasts.some((t) => t.id === n.id && t.message === n.message)) {{
            toasts.push({{ id: n.id, message: n.message, source: n.source || '' }});
        }}
    }} }});
    class El {{
        constructor(tag = 'div') {{ this.tagName = tag.toUpperCase(); this.style = {{}};
            this.dataset = {{}}; this.attrs = {{}}; this.children = []; this.parentElement = null;
            this.textContent = ''; this.handlers = {{}}; }}
        toggleAttribute(name, on) {{ if (on) this.attrs[name] = ''; else delete this.attrs[name]; }}
        setAttribute(name, value) {{ this.attrs[name] = String(value); }}
        appendChild(child) {{ child.parentElement?.children.splice(
            child.parentElement.children.indexOf(child), 1);
            this.children.push(child); child.parentElement = this; return child; }}
        replaceChildren(...kids) {{ this.children = []; kids.forEach((k) => this.appendChild(k)); }}
        remove() {{ if (this.parentElement) this.parentElement.children.splice(
            this.parentElement.children.indexOf(this), 1); this.parentElement = null; }}
        addEventListener(type, fn) {{ (this.handlers[type] ||= []).push(fn); }}
        click() {{ for (const fn of this.handlers.click || []) fn({{}}); }}
    }}
    globalThis.document = {{ createElement: (tag) => new El(tag), activeElement: null,
        querySelector() {{ return null; }}, addEventListener() {{}}, removeEventListener() {{}} }};
    globalThis.Element = El;
    const timers = [];
    globalThis.setTimeout = (fn, ms) => {{ timers.push({{ fn, ms }}); return timers.length; }};
    globalThis.clearTimeout = (id) => {{ if (timers[id - 1]) timers[id - 1].fn = null; }};
    const runTimer = () => {{ const t = timers.find((x) => x.fn); const fn = t.fn; t.fn = null; fn(); return t.ms; }};
    const pendingTimers = () => timers.filter((t) => t.fn).map((t) => t.ms);

    function loadingWidget() {{
        const w = makeWidget();
        w.activeScene = null; w.activeSceneId = '';
        w._scenesReadFor = '';
        w._sceneLoadRetry = {{ projectDir: '', count: 0, timer: null, failed: false }};
        w._toolbarSceneGroups = [new El(), new El(), new El()];
        w.timelineCanvas = new El('canvas');
        w._fsSceneWrap = new El(); w._fsAddScene = new El('button');
        w._fsSceneLabel = new El('span');
        w._vpFrameCounter = new El('span'); w._vpFrameLabel = new El();
        const cell = new El(); w._vpCanvas = cell.appendChild(new El('canvas'));
        w._makeBtn = (label) => {{ const b = new El('button'); b.textContent = label; return b; }};
        let fetches = 0, assetReads = 0;
        w._fetchScenes = async () => {{ fetches += 1; return false; }};
        w._fetchAssets = async () => {{ assetReads += 1; return null; }};
        w.counts = () => ({{ fetches, assetReads }});
        w.cell = cell;
        return w;
    }}
    const inertTargets = (w) => [...w._toolbarSceneGroups, w.timelineCanvas, w._fsSceneWrap, w._fsAddScene];
    const overlay = (w) => w.cell.children.find((c) => c.dataset.sonderSceneLoading === 'true') || null;
"""


def test_loading_makes_the_scene_controls_inert_and_says_so_until_the_read_applies():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        assert.equal(w._sceneLoading(), true);
        w._applySceneLoadingState();
        for (const el of inertTargets(w)) {
            assert.ok('inert' in el.attrs);
            assert.equal(el.style.opacity, '0.42');
        }
        assert.equal(w._fsSceneLabel.textContent, 'Loading…');
        assert.equal(w._vpFrameCounter.style.visibility, 'hidden');
        assert.equal(w._vpFrameLabel.style.visibility, 'hidden');
        assert.equal(overlay(w).children[0].textContent, 'Loading scene…');
        assert.equal(overlay(w).dataset.sonderComposite, 'true');

        // A scene read that applied while the state was loading leaves *Loading…*
        // on the pill until the state is applied; the mark applies it.
        w.activeScene = { scene_id: 's1', name: 'Opening' };
        w._updateSceneIdentity('Opening');
        assert.equal(w._fsSceneLabel.textContent, 'Loading…');
        w._markScenesRead('project');
        assert.equal(w._sceneLoading(), false);
        for (const el of inertTargets(w)) {
            assert.ok(!('inert' in el.attrs));
            assert.equal(el.style.opacity, '');
        }
        assert.equal(w._fsSceneLabel.textContent, 'Opening');
        assert.equal(w._vpFrameCounter.style.visibility, '');
        assert.equal(overlay(w), null);

        // A read for a project left behind marks nothing.
        const other = loadingWidget();
        other._markScenesRead('elsewhere');
        assert.equal(other._sceneLoading(), true);
    """)


def test_a_project_with_no_scenes_ends_loading_on_no_scene():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        w._applySceneLoadingState();
        w._markScenesRead('project');
        assert.equal(w._sceneLoading(), false);
        assert.equal(w._fsSceneLabel.textContent, 'No Scene');
        assert.ok(!('inert' in w._fsAddScene.attrs));
        // No project at all is not loading either.
        const none = loadingWidget();
        none.projectDir = '';
        assert.equal(none._sceneLoading(), false);
    """)


def test_a_failed_first_read_is_read_again_twice_then_offers_retry():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        w._applySceneLoadingState();
        w._noteSceneLoadReadFailed('project');
        assert.deepEqual(pendingTimers(), [1000]);
        // A second failure while a re-read is scheduled adds none.
        w._noteSceneLoadReadFailed('project');
        assert.deepEqual(pendingTimers(), [1000]);
        assert.equal(runTimer(), 1000);
        assert.equal(w.counts().fetches, 1);
        w._noteSceneLoadReadFailed('project');
        assert.deepEqual(pendingTimers(), [2000]);
        runTimer();
        assert.equal(w.counts().fetches, 2);
        assert.equal(w._sceneLoadFailed(), false);
        w._noteSceneLoadReadFailed('project');
        assert.deepEqual(pendingTimers(), []);
        assert.equal(w._sceneLoadFailed(), true);
        assert.equal(w._fsSceneLabel.textContent, 'Not loaded');
        assert.equal(overlay(w).children[0].textContent, 'Could not load the scene.');
        const retry = overlay(w).children[1];
        assert.equal(retry.textContent, 'Retry');

        // Retry reads the scene, and the assets whose first read failed too.
        retry.click();
        assert.equal(w._sceneLoadFailed(), false);
        assert.equal(overlay(w).children[0].textContent, 'Loading scene…');
        assert.deepEqual(w.counts(), { fetches: 3, assetReads: 1 });
        // It gets its own two re-reads again.
        w._noteSceneLoadReadFailed('project');
        assert.deepEqual(pendingTimers(), [1000]);
    """)


def test_a_reconnect_reads_a_scene_that_could_not_load_and_nothing_else():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        w.onProjectConnectionRestored();
        assert.equal(w.counts().fetches, 0);
        w._sceneLoadRetry = { projectDir: 'project', count: 2, timer: null, failed: true };
        w.onProjectConnectionRestored();
        assert.equal(w.counts().fetches, 1);
        assert.equal(w._sceneLoadFailed(), false);
        // Loaded: a reconnect reads nothing for this.
        w._markScenesRead('project');
        w.onProjectConnectionRestored();
        assert.equal(w.counts().fetches, 1);
    """)


def test_a_failure_for_a_project_left_or_after_the_read_is_not_counted():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        w._noteSceneLoadReadFailed('elsewhere');
        assert.deepEqual(pendingTimers(), []);
        w._markScenesRead('project');
        w._noteSceneLoadReadFailed('project');
        assert.deepEqual(pendingTimers(), []);
        // A re-read scheduled before a project switch reads nothing for the old one.
        const v = loadingWidget();
        v._noteSceneLoadReadFailed('project');
        v.projectDir = 'next';
        runTimer();
        assert.equal(v.counts().fetches, 0);
    """)


def test_reachable_scene_gestures_refuse_aloud_while_loading():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        let reserved = 0, templateWrites = 0, rebuilt = 0;
        w._reserveRunCutoff = () => { reserved += 1; return null; };
        w._updateProjectTemplateId = async () => { templateWrites += 1; return true; };
        w._rebuildTemplateOptions = () => { rebuilt += 1; };
        w._templateSelect = { value: 'ltx-2.3' };
        w._templateId = 'free';
        await w._createSceneWithinGesture(null);
        await w._handleTemplateSelectionChangeWithinGesture(null);
        assert.equal(reserved, 0);
        assert.equal(templateWrites, 0);
        assert.equal(rebuilt, 1);
        const refusals = toasts.filter((t) => t.source === 'scene-loading');
        assert.equal(refusals.length >= 1, true);
        assert.equal(refusals[0].message, 'The scene is still loading.');
        // Failed: the refusal points at Retry.
        w._sceneLoadRetry = { projectDir: 'project', count: 2, timer: null, failed: true };
        assert.equal(w._refuseWhileSceneLoading(), true);
        assert.ok(toasts.some((t) => t.message === 'The scene could not be loaded. Press Retry first.'));
        // Loaded: nothing refused.
        w._markScenesRead('project');
        assert.equal(w._refuseWhileSceneLoading(), false);
    """)


def test_field_commits_without_a_scene_apply_nothing_and_show_the_real_value():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        w.totalFrames = 241;
        let durationRefreshes = 0, selectionRefreshes = 0, drafts = 0, updates = 0;
        w._refreshDurationInput = () => { durationRefreshes += 1; };
        w._refreshSelectionInputs = () => { selectionRefreshes += 1; };
        w._setSelectionDraft = () => { drafts += 1; };
        w._updateSceneDuration = () => { updates += 1; };
        assert.equal(w._commitSceneDurationInput('300').status, 'refused');
        assert.equal(w.totalFrames, 241);
        assert.equal(durationRefreshes, 1);
        assert.equal(updates, 0);
        assert.equal(w._commitManualSelectionEndpoint('start', 40).status, 'refused');
        assert.equal(w._commitManualSelectionEndpoint('end', 80).status, 'refused');
        assert.equal(drafts, 0);
        assert.equal(selectionRefreshes, 2);
    """)


def test_the_key_consumer_takes_authoring_keys_while_loading_and_escape_still_exits():
    _run_gesture_node(_HOST + """
        window.addEventListener = () => {}; window.removeEventListener = () => {};
        const w = loadingWidget();
        w.isFullscreen = true;
        w.selectedItems = [{ type: 'clip', id: 'c' }];
        let deletes = 0, undos = 0, plays = 0, exits = 0, ins = 0;
        w._deleteSelectedItems = () => { deletes += 1; };
        w._undo = async () => { undos += 1; };
        w._redo = async () => { undos += 1; };
        w._togglePlayback = () => { plays += 1; };
        w._requestExitFullscreen = async () => { exits += 1; };
        w._commitManualSelectionEndpoint = () => { ins += 1; };
        w._keyboardConsumerId = (name) => `test-${name}`;
        w._setupKeyboardEvents();
        const key = (k, extra = {}) => w._editorKeyConsumer({ key: k, ctrlKey: false,
            metaKey: false, shiftKey: false, target: null, ...extra });
        // Taken, and stopped before the graph: a symbol (PRESERVE_DEFAULT) or true.
        for (const k of ['Delete', 'Backspace', ' ', 'i', 'o', 'c']) {
            const result = key(k);
            assert.ok(result === true || typeof result === 'symbol', k);
        }
        assert.equal(key('z', { ctrlKey: true }), true);
        assert.equal(key('y', { ctrlKey: true }), true);
        // Ctrl+V is not an editor shortcut: it goes on as it does once loaded
        // (the paste itself is held by the editor's paste consumer).
        assert.equal(key('v', { ctrlKey: true }), false);
        assert.equal(typeof key('c', { ctrlKey: true }), 'symbol');
        assert.deepEqual({ deletes, undos, plays, ins }, { deletes: 0, undos: 0, plays: 0, ins: 0 });
        // Keys the editor never takes go on as usual (the gallery's Enter and
        // up/down arrows, the Launcher's tiles, the browser's Ctrl+R).
        for (const k of ['Enter', 'ArrowUp', 'ArrowDown', 'r', 'Tab']) assert.equal(key(k), false, k);
        assert.equal(key('r', { ctrlKey: true }), false);
        // Delete still goes to a gallery that owns the selection.
        w._assetGallery = { hasSelectionOwnership: () => true };
        assert.equal(key('Delete'), false);
        w._assetGallery = null;
        assert.equal(key('Escape'), true);
        assert.equal(exits, 1);
        // Loaded: the same keys act again.
        w._markScenesRead('project');
        assert.equal(key('Delete'), true);
        assert.equal(deletes, 1);
    """)


def test_the_keys_taken_while_loading_are_the_keys_the_editor_shortcuts_take():
    source = WIDGET.read_text(encoding="utf-8")
    taken = re.search(r"const SCENE_LOADING_TAKEN_KEYS = new Set\(\[(.*?)\]\);", source, re.S)
    assert taken
    declared = set(json.loads("[" + taken.group(1).strip().rstrip(",") + "]"))
    start = source.index("            // ── Escape ──")
    end = source.index("            return false;\n        };", start) if "            return false;\n        };" in source \
        else source.index("            return false;\r\n        };", start)
    shortcuts = source[start:end]
    handled = {k.lower() for k in re.findall(r'\bkey === "([^"]+)"', shortcuts)} - {"escape"}
    assert declared == handled, (sorted(declared - handled), sorted(handled - declared))


def test_with_the_composite_in_no_pane_the_notice_and_retry_cover_the_viewport():
    _run_gesture_node(_HOST + """
        const w = loadingWidget();
        w._fsViewportContent = new El();
        w._vpCompositePark = w.cell;           // parked: no pane shows the Composite
        w._applySceneLoadingState();
        const notice = w._fsViewportContent.children.find((c) => c.dataset.sonderSceneLoading === 'true');
        assert.ok(notice, 'the notice is on the viewport, not in the off-screen park');
        assert.equal(overlay(w), null);
        w._sceneLoadRetry = { projectDir: 'project', count: 2, timer: null, failed: true };
        w._applySceneLoadingState();
        assert.equal(notice.children[1]?.textContent, 'Retry');
    """)


def test_the_loading_state_is_set_only_by_an_applied_read_and_cleared_on_a_switch():
    source = WIDGET.read_text(encoding="utf-8")
    fetch = _method(source, "_fetchScenes")
    # Marked once, directly before the applied read's `return true`.
    assert fetch.count("this._markScenesRead(fetchedProjectDir);") == 1
    assert re.search(r"this\._markScenesRead\(fetchedProjectDir\);\s*return true;", fetch)
    assert fetch.count("this._noteSceneLoadReadFailed(fetchedProjectDir);") == 2
    # Nothing else assigns the state.
    assigns = re.findall(r"this\._scenesReadFor = ([^;]+);", source)
    assert sorted(assigns) == ['""', '""', "projectDir"], assigns
    update = _method(source, "updateProject")
    assert 'this._scenesReadFor = "";' in update
    assert "this._applySceneLoadingState();" in update
    assert "loading: !!projectDir" in update
    # `_enterFullscreen` applies the state to the chrome it built, never "No Scene".
    enter = _method(source, "_enterFullscreen")
    assert "this._applySceneLoadingState();" in enter
    assert '"No Scene"' not in enter
    # The References *Add to timeline* and the gallery's scene aspect refuse aloud.
    assert re.search(r"addToTimeline: \(payload\) => \{\s*if \(this\._refuseWhileSceneLoading\(\)\) return;", source)
    assert re.search(r"onSetSceneAspectRatio: \(width, height\) => \{\s*if \(this\._refuseWhileSceneLoading\(\)\) return;", source)
    # A refusal that changed nothing clears itself (Notification System).
    assert '{ source: "scene-loading", transient: true }' in _method(source, "_refuseWhileSceneLoading")


def test_the_gallery_says_loading_assets_only_when_its_host_asks():
    gallery = (ROOT / "web" / "js" / "shared_asset_gallery.js").read_text(encoding="utf-8")
    assert "data.loading = !!payload.loading;" in gallery
    assert '(data.loading ? "Loading assets…" : "No assets in this project yet.' in gallery
    # The node card never sets it.
    controller = (ROOT / "web" / "js" / "editor_node_controller.js").read_text(encoding="utf-8")
    assert "loading:" not in re.sub(r"//.*", "", controller.split("mountSharedAssetGallery", 1)[-1][:4000])
