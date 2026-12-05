"""Rollback Phase 4c: no user scene gesture reaches a history-busy refusal.

Every user entry point (Previous/Next, a switcher row, both "+ New scene", the
row menu's Duplicate and Delete, the Prompt panel's Format commit and Attach)
goes through `_requestSceneNavigation` or `_awaitSceneLifecycle`, which wait
instead of refusing. The switch refusal stays only in the internal guard,
`_setActiveScene`; the refusing lifecycle (`_beginSceneHistoryLifecycle` and its
"Another scene change…" notice) is gone, its last caller converted (audit L7).
Planted fixtures prove the check fails. The drain itself is covered behaviorally in
`test_scene_action_queue_js.py` (a release whose bar commit and blur start
work raises neither refusal).
"""

import re

from test_prompt_authoring_ux import _method, _source

SWITCH_REFUSAL = "Finish saving, Undo, or Redo before switching scenes."
LIFECYCLE_REFUSAL = "Another scene change is still finishing. Try again in a moment."
WAITING = ("_requestSceneNavigation(", "_awaitSceneLifecycle(")
# A call (`x(`, `x?.(`) or a definition; a mention in a comment does not match.
REFUSING_LIFECYCLE = re.compile(r"_beginSceneHistoryLifecycle\s*(?:\?\.)?\(")


def _panel_slices(panel: str) -> dict:
    start = panel.index("const commit = async (operations, label, history = {}, lifecycleToken = null,")
    commit = panel[start:panel.index('profile.addEventListener("change"', start)]
    start = panel.index("const attachReference = async (owner, target, overrides = null) => {")
    end = panel.index("host._endSceneHistoryLifecycle?.(lifecycleToken)", start)
    return {"panel commit": commit, "panel attachReference": panel[start:end]}


def _violations(widget: str, panel: str) -> list:
    found = []
    handlers = {
        "_cycleScene": _method(widget, "_cycleScene", "_renameScene"),
        "_showSceneDropdown": _method(widget, "_showSceneDropdown", "_showSceneRowMenu"),
        "_createSceneWithinGesture": _method(widget, "_createSceneWithinGesture", "_setActiveScene"),
        "_deleteSceneWithinGesture": _method(widget, "_deleteSceneWithinGesture", "_duplicateScene"),
        "_duplicateSceneWithinGesture": _method(
            widget, "_duplicateSceneWithinGesture", "_allProjectAssetsForGallery"),
        **_panel_slices(panel),
    }
    for name, body in handlers.items():
        if not any(call in body for call in WAITING):
            found.append(f"{name} does not wait")
        if "_beginSceneHistoryLifecycle" in body:
            found.append(f"{name} takes the refusing lifecycle")
        if SWITCH_REFUSAL in body or LIFECYCLE_REFUSAL in body:
            found.append(f"{name} holds a refusal string")
    # The gestures that reach those handlers.
    menu = handlers["_showSceneDropdown"]
    if "action: () => this._requestSceneNavigation({ target: scene })" not in menu:
        found.append("switcher row does not request a navigation")
    if '{ label: "+ New scene", action: () => this._createScene() }' not in menu:
        found.append("switcher + New scene does not create")
    rows = _method(widget, "_showSceneRowMenu", "_showProjectMenu")
    for wired in ('action: () => this._duplicateScene(scene)', 'action: () => this._deleteScene(scene)'):
        if wired not in rows:
            found.append(f"row menu lost {wired}")
    for wired in ('prev.addEventListener("click", () => this._cycleScene(-1));',
                  'next.addEventListener("click", () => this._cycleScene(1));',
                  'addScene.addEventListener("click", () => this._createScene());'):
        if widget.count(wired) != 1:
            found.append(f"header lost {wired}")
    for gesture, within in (("_createScene", "_createSceneWithinGesture"),
                            ("_deleteScene", "_deleteSceneWithinGesture"),
                            ("_duplicateScene", "_duplicateSceneWithinGesture")):
        body = _method(widget, gesture, within)
        if f"this.{within}(" not in body:
            found.append(f"{gesture} does not run {within}")
    # The switch refusal lives only in its internal guard.
    guard = _method(widget, "_setActiveScene", "_refreshDurationInput")
    if widget.count(SWITCH_REFUSAL) != 1 or SWITCH_REFUSAL not in guard:
        found.append(f"switch refusal occurs {widget.count(SWITCH_REFUSAL)} times, or outside its guard")
    if SWITCH_REFUSAL in panel:
        found.append("switch refusal in the Prompt panel")
    # The refusing lifecycle is gone everywhere: no notice, no call, no definition.
    for name, text in (("editor", widget), ("Prompt panel", panel)):
        if LIFECYCLE_REFUSAL in text:
            found.append(f"lifecycle refusal in the {name}")
        if REFUSING_LIFECYCLE.search(text):
            found.append(f"a refusing lifecycle call or definition in the {name}")
    return found


def test_every_user_scene_gesture_waits_and_no_refusal_is_reachable():
    widget, panel = _source("web/js/editor_widget.js"), _source("web/js/editor_prompt_panel.js")
    assert _violations(widget, panel) == []


def test_planted_fixtures_fail():
    widget, panel = _source("web/js/editor_widget.js"), _source("web/js/editor_prompt_panel.js")
    cycle = _method(widget, "_cycleScene", "_renameScene")
    create = _method(widget, "_createSceneWithinGesture", "_setActiveScene")
    planted = {
        "cycle refuses": (widget.replace(cycle, cycle.replace(
            "return this._requestSceneNavigation({ step: dir });",
            f'notifyInfo("{SWITCH_REFUSAL}"); return;')), panel),
        "create refuses": (widget.replace(create, create.replace(
            "await this._awaitSceneLifecycle(", "this._beginSceneHistoryLifecycle(")), panel),
        "row switches directly": (widget.replace(
            "action: () => this._requestSceneNavigation({ target: scene }),",
            "action: () => { if (scene.scene_id !== this.activeSceneId) this._setActiveScene(scene); },"), panel),
        "attach refuses": (widget, panel.replace(
            'await host._awaitSceneLifecycle("attach prompt Reference",',
            'host._beginSceneHistoryLifecycle?.("attach prompt Reference",')),
        "format commit refuses": (widget, panel.replace(
            "const token = lifecycleToken || await host._awaitSceneLifecycle(label,",
            "const token = lifecycleToken || host._beginSceneHistoryLifecycle?.(label,")),
        "the lifecycle refusal back": (widget.replace(
            "    _sceneActionLabel(item) {",
            f'    _plantedRefusal() {{ return "{LIFECYCLE_REFUSAL}"; }}\n    _sceneActionLabel(item) {{'), panel),
        "the refusing lifecycle back": (widget.replace(
            "    _endSceneHistoryLifecycle(token) {",
            "    _beginSceneHistoryLifecycle(label) { return null; }\n    _endSceneHistoryLifecycle(token) {"), panel),
        "a second switch refusal": (widget.replace(
            "    _sceneActionLabel(item) {",
            f'    _plantedRefusal() {{ return "{SWITCH_REFUSAL}"; }}\n    _sceneActionLabel(item) {{'), panel),
        "next unwired": (widget.replace('next.addEventListener("click", () => this._cycleScene(1));',
                                        'next.addEventListener("click", () => this._setActiveScene(this.scenes[0]));'), panel),
    }
    for name, (planted_widget, planted_panel) in planted.items():
        assert planted_widget != widget or planted_panel != panel, f"{name}: fixture did not apply"
        assert _violations(planted_widget, planted_panel), name
