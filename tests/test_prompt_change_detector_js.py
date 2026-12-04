"""The editor's prompt change detector and Writing Apply's report (write pipeline Phase 3).

Every scene the detector sees here comes from the server: the real mutation batch and the
real restore route (`test_scene_history_delta._Server`), serialized as the editor receives
them. The node side runs the real `EditorWidget` methods (`_noteServerScene`,
`_reportPromptApplyReplaced`) and records what the notification bus shows.
"""

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_prompt_section_changes_js import _server
from test_scene_history_delta import _text_document, _wire

ROOT = Path(__file__).resolve().parents[1]
WIDGET = (ROOT / "web/js/editor_widget.js").as_uri()
NOTES = (ROOT / "web/js/editor_notifications.js").as_uri()

RUNNER = f"""
globalThis.window = {{ comfyAPI: {{ api: {{ api: {{ apiURL: (path) => path }} }} }},
    localStorage: {{ getItem: () => null }}, SONDER_DEBUG_SESSION: false }};
globalThis.location = {{ href: 'http://test/' }};
globalThis.requestAnimationFrame = () => 0;
// The notice window runs on a clock and a timer the test drives.
let clock = 1000000;
Date.now = () => clock;
const timers = [];
globalThis.setTimeout = (fn, ms) => {{ timers.push({{ fn, at: clock + ms }}); return timers.length; }};
globalThis.clearTimeout = () => {{}};
const {{ EditorWidget }} = await import({WIDGET!r});
const notes = await import({NOTES!r});
const shown = [];
notes.subscribe((list) => {{
    for (const n of list) if (!shown.some((s) => s.id === n.id && s.count === n.count))
        shown.push({{ id: n.id, count: n.count, tier: n.tier, source: n.source, message: n.message }});
}});
let text = ''; for await (const chunk of process.stdin) text += chunk;
const events = JSON.parse(text);
const w = Object.create(EditorWidget.prototype);
let project = 'project';
Object.assign(w, {{ projectDir: 'project', activeSceneId: 'scene-1', _destroyed: false }});
w._projectDirName = () => project;
const marks = {{}};
const out = [];
for (const e of events) {{
    if (e.kind === 'read') for (const s of e.scenes) w._noteServerScene(project, s,
        {{ version: e.version, reseed: !!e.reseed }});
    else if (e.kind === 'own') w._noteServerScene(e.project || project, e.scene,
        {{ own: true, historyBefore: e.history_before, version: e.version }});
    else if (e.kind === 'mark') marks[e.name] = w._promptChangeSeq();
    else if (e.kind === 'active') w.activeSceneId = e.scene_id;
    else if (e.kind === 'project') {{ w._resetPromptChangeDetector(); project = e.name; }}
    else if (e.kind === 'wait') {{
        clock += e.ms;
        for (const t of timers.splice(0)) if (t.at <= clock) t.fn(); else timers.push(t);
    }}
    else if (e.kind === 'apply') {{
        // As `_applyPromptSetupWithinGesture`: live notices wait for the Apply.
        const release = w._holdRemotePromptNotices(e.scene.scene_id);
        w._noteServerScene(project, e.scene, {{ own: true, historyBefore: e.history_before, version: e.version }});
        release(w._reportPromptApplyReplaced({{ payload: {{ scene: e.scene,
            ...(e.history_before ? {{ history_before: e.history_before }} : {{}}) }} }},
            e.scene.scene_id, marks[e.from]));
    }}
}}
process.stdout.write(JSON.stringify({{ notes: shown.map((n) => [n.tier, n.source, n.message]),
    marks, seq: w._promptChangeSeq() }}));
"""


def _run(events):
    return [tuple(row) for row in _run_full(events)["notes"]]


def _run_full(events):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    result = subprocess.run([node, "--input-type=module", "-e", RUNNER], input=json.dumps(events),
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


class _Flow:
    """A server scene and the events the editor would see, in order."""

    def __init__(self, monkeypatch, tmp_path):
        self.server = _server(monkeypatch, tmp_path)
        self.tick = 0
        self.events = []

    def version(self):
        self.tick += 1
        return f"2026-11-28T12:00:00.{self.tick:06d}"

    def read(self):
        self.events.append({"kind": "read", "scenes": [_wire(self.server.scene.to_dict())],
                            "version": self.version()})

    def commit(self, *operations):
        _changed, payload = self.server.routes._apply_scene_mutation_batch(
            self.server.project, "scene-1", list(operations))
        self.server.reload()
        return {"scene": _wire(payload["scene"]),
                "history_before": _wire(payload.get("history_before")), "version": self.version()}

    def own(self, *operations):
        self.events.append({"kind": "own", **self.commit(*operations)})

    def remote(self, *operations):
        self.commit(*operations)          # nothing reaches this editor

    def section(self, index):
        return self.server.scene.to_dict()["prompt_sections"][index]

    def edit(self, index, fields):
        section = self.section(index)
        return {"type": "update_prompt_section", "index": index, "fields": fields,
                "expected": {"prompt_id": section["prompt_id"],
                             **{key: section[key] for key in fields if key in section}}}

    def text(self, index, value):
        section = self.section(index)
        return self.edit(index, {"channels": {**section["channels"], "visual": value},
                                 "channel_docs": {**section["channel_docs"],
                                                  "visual": _text_document(value, f"t-{index}")}})

    def mark(self, name):
        self.events.append({"kind": "mark", "name": name})

    def apply(self, sections, mark, *, history=True):
        """Writing Apply: replace the sections with a draft's."""
        current = self.server.scene.to_dict()["prompt_sections"]
        step = self.commit({"type": "replace_prompt_sections", "sections": copy.deepcopy(sections),
                            "expected": {"sections": current}})
        if not history:
            step.pop("history_before")
        self.events.append({"kind": "apply", "from": mark, **step})

    def run(self):
        return _run(self.events)


REMOTE = "prompt-remote-change"
REPLACED = "prompt-apply-replaced"


def test_a_read_that_shows_a_change_made_elsewhere_is_noticed(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    assert flow.run() == [("warning", REMOTE,
                           "Another editor changed this scene's prompts: section 2 (muted).")]


def test_an_own_edit_is_never_noticed(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.own(flow.edit(0, {"muted": True}))
    flow.read()
    flow.own(flow.text(1, "mine"))
    flow.read()
    assert flow.run() == []


def test_a_change_elsewhere_merged_into_an_own_answer_is_noticed(monkeypatch, tmp_path):
    """No read in between: the own answer's `history_before` shows it."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.remote(flow.edit(2, {"muted": True}))
    flow.own(flow.edit(0, {"global_channel_exceptions": ["summary"]}))
    flow.read()
    assert flow.run() == [("warning", REMOTE,
                           "Another editor changed this scene's prompts: section 3 (muted).")]


def test_own_undo_and_redo_then_a_read_are_not_noticed(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    before = _wire(flow.server.scene.to_dict())
    flow.own(flow.text(0, "edited"))
    after = _wire(flow.server.scene.to_dict())
    for base, target in ((after, before), (before, after)):        # Undo, then Redo
        status, payload = flow.server.restore(base, target)
        assert status == 200, payload
        flow.events.append({"kind": "own", "scene": _wire(payload["scene"]),
                            "history_before": _wire(payload.get("history_before")),
                            "version": flow.version()})
        flow.read()
    assert flow.run() == []


def test_an_own_answer_without_history_is_taken_silently(monkeypatch, tmp_path):
    """The channel-template switch rewrites every section and answers with no
    `history_before`: its scenes become the copies, and the next read is quiet."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    step = flow.commit(flow.text(0, "recollapsed"))
    flow.events.append({"kind": "own", "scene": step["scene"], "version": step["version"]})
    flow.read()
    assert flow.run() == []


def test_switching_scene_or_project_is_not_noticed(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.events.append({"kind": "active", "scene_id": "another"})
    flow.read()
    flow.events.append({"kind": "active", "scene_id": "scene-1"})
    flow.read()
    flow.events.append({"kind": "project", "name": "other"})
    flow.read()                        # another project's first read only seeds
    stale = flow.commit(flow.edit(0, {"muted": True}))
    flow.events.append({"kind": "own", "project": "project", **stale})   # an answer for the old one
    assert flow.run() == []


def test_a_change_on_another_scene_is_logged_but_not_noticed(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.events.append({"kind": "active", "scene_id": "another"})
    flow.read()
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    assert flow.run() == []


def test_an_older_copy_is_not_news(monkeypatch, tmp_path):
    """A read answered before an own commit, applied after its answer."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    old = _wire(flow.server.scene.to_dict())
    flow.own(flow.edit(0, {"muted": True}))
    flow.events.append({"kind": "read", "scenes": [old], "version": "2026-11-28T11:00:00.000000"})
    flow.read()
    assert flow.run() == []


def test_one_notice_per_window_and_later_changes_join_the_next(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.remote(flow.edit(0, {"muted": True}))
    flow.read()
    flow.events.append({"kind": "wait", "ms": 3000})
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    flow.events.append({"kind": "wait", "ms": 3000})
    flow.remote(flow.text(1, "theirs"))
    flow.read()
    flow.events.append({"kind": "wait", "ms": 5000})
    assert flow.run() == [
        ("warning", REMOTE, "Another editor changed this scene's prompts: section 1 (muted)."),
        ("warning", REMOTE, "Another editor changed this scene's prompts: section 2 (text, muted)."),
    ]


# --------------------------------------------------------------------------
# Writing Apply names what it replaced (W1–W3 of the plan)
# --------------------------------------------------------------------------

def _draft(flow):
    return copy.deepcopy(flow.server.scene.to_dict()["prompt_sections"])


def test_w1_apply_names_text_added_elsewhere(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.remote(flow.text(1, "second, and theirs"))
    flow.read()
    flow.apply(draft, "fork")
    assert flow.run()[-1] == ("warning", REPLACED, "Apply replaced changes made elsewhere: "
                              "section 2 (text). Undo can restore them now.")


def test_w2_apply_names_a_mute_the_editor_already_showed(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.remote(flow.edit(0, {"muted": True}))
    flow.read()
    flow.apply(draft, "fork")
    assert flow.run()[-1] == ("warning", REPLACED, "Apply replaced changes made elsewhere: "
                              "section 1 (muted). Undo can restore them now.")


def test_w3_apply_names_a_removed_chip_and_an_exception_merged_into_its_own_answer(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.remote(flow.edit(1, {"attachments": []}))
    flow.remote(flow.edit(0, {"global_channel_exceptions": ["summary"]}))
    flow.apply(draft, "fork")                         # no read in between
    # First seen in Apply's own answer: Apply reports them, once.
    assert flow.run() == [("warning", REPLACED, "Apply replaced changes made elsewhere: "
                           "section 1 (exceptions), section 2 (chips). Undo can restore them now.")]


def test_apply_after_own_edits_only_says_nothing(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.own(flow.edit(0, {"muted": True}))
    flow.own(flow.text(2, "mine"))
    draft[1]["muted"] = True
    flow.apply(draft, "fork")
    assert flow.run() == []


def test_a_change_elsewhere_the_draft_already_matches_is_not_named(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    draft[1]["muted"] = True            # the author made the same change in the draft
    draft[0]["muted"] = True            # and one of their own
    flow.apply(draft, "fork")
    notes = flow.run()
    assert [n for n in notes if n[1] == REPLACED] == []


def test_an_own_section_delete_then_apply_says_nothing(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    current = flow.server.scene.to_dict()["prompt_sections"]
    flow.own({"type": "replace_prompt_sections", "sections": copy.deepcopy(current[:2]),
              "expected": {"sections": current}})
    draft = _draft(flow)
    draft[0]["muted"] = True
    flow.apply(draft, "fork")
    assert flow.run() == []


def test_a_second_apply_from_after_the_first_names_nothing_old(monkeypatch, tmp_path):
    """Apply, then Restore the applied draft as a stash, edit, and Apply again: the
    stash forks where the first Apply left the scene, so the change it already
    reported is not named a second time."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.remote(flow.text(1, "theirs"))
    flow.read()
    flow.apply(draft, "fork")
    flow.mark("stash")
    draft[1]["muted"] = True
    flow.apply(draft, "stash")
    replaced = [n for n in flow.run() if n[1] == REPLACED]
    assert replaced == [("warning", REPLACED, "Apply replaced changes made elsewhere: "
                         "section 2 (text). Undo can restore them now.")]


def test_an_answer_without_history_says_it_could_not_check(monkeypatch, tmp_path):
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    draft[0]["muted"] = True
    flow.apply(draft, "fork", history=False)
    assert flow.run() == [("info", "prompt-apply-unchecked",
                           "Apply could not check for changes made elsewhere.")]


# --------------------------------------------------------------------------
# Every path that brings a server scene into the editor passes the seam
# --------------------------------------------------------------------------

def _methods(source):
    """method name -> body, for the class methods of editor_widget.js (a line indented
    exactly four spaces that opens a call is a method; statements sit deeper)."""
    keywords = {"if", "for", "while", "switch", "return", "catch", "function"}
    starts = [(m.start(), m.group(1)) for m in re.finditer(
        r"^    (?:async )?(?:static )?([_A-Za-z]\w*)\(", source, re.M)
        if m.group(1) not in keywords]
    return {name: source[start:(starts[i + 1][0] if i + 1 < len(starts) else len(source))]
            for i, (start, name) in enumerate(starts)}


def test_every_path_that_brings_a_server_scene_passes_the_change_detector():
    source = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    methods = _methods(source)
    seam = "_noteServerScene("
    # Where server scenes come from, by route, and where each is handled.
    sources = {
        r"/scenes`\)": "the scenes read",
        r"/scenes/\$\{[^}]+\}/mutations`": "a scene mutation answer",
        r"/restore`": "an Undo/Redo restore answer",
        r"/restore-token/": "a restore receipt",
        r"\[PROJECT_TEMPLATE_KEY\]: frozen": "the channel-template switch's scenes",
    }
    found = {}
    for pattern, what in sources.items():
        owners = [name for name, body in methods.items() if re.search(pattern, body)]
        assert owners, f"no method sends {what}"
        found[what] = owners
    # A scene mutation answer is noted where every one of them is sent.
    assert seam in methods["_runVersionedProjectMutation"]
    # Both posters post through `_postSceneMutation` (Rollback Phase 4a), which
    # sends through `_runVersionedProjectMutation`.
    assert "_runVersionedProjectMutation(" in methods["_postSceneMutation"]
    for owner in found["a scene mutation answer"]:
        assert ("_runVersionedProjectMutation(" in methods[owner]
                or "this._postSceneMutation(" in methods[owner]), (
            f"{owner} posts scene mutations without _runVersionedProjectMutation")
    for what in ("the scenes read", "an Undo/Redo restore answer", "a restore receipt",
                 "the channel-template switch's scenes"):
        for owner in found[what]:
            if owner == "_createSceneWithinGesture":
                continue                      # a new scene: its first sight only seeds
            assert seam in methods[owner], f"{owner} brings {what} in without {seam}"
    # Nothing else replaces the editor's scene list with a server's.
    assigners = [name for name, body in methods.items()
                 if re.search(r"this\.scenes = (?!\[\];)", body)]
    assert assigners == ["_fetchScenes"], assigners
    # The runner above stands in for these two wirings.
    assert "_holdRemotePromptNotices(" in methods["_applyPromptSetupWithinGesture"]
    assert re.search(r"reseed = staleAccepted \|\| this\._hasPendingProjectMutations\(\)",
                     methods["_fetchScenes"])


# --------------------------------------------------------------------------
# From the implementation audit
# --------------------------------------------------------------------------

def test_the_change_count_survives_a_project_switch(monkeypatch, tmp_path):
    """A Writing draft's fork position from before a project switch must not read as
    later than a change made after it (audit #3)."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    flow.mark("before")
    flow.events.append({"kind": "project", "name": "other"})
    flow.events.append({"kind": "project", "name": "project"})
    flow.read()
    flow.remote(flow.edit(0, {"muted": True}))
    flow.read()
    result = _run_full(flow.events)
    assert result["marks"]["before"] == 1 and result["seq"] == 2


def test_an_apply_that_renews_every_section_id_still_reports(monkeypatch, tmp_path):
    """Both sides of an Apply come from one commit, so no shared id is no reason to
    skip it (audit #5)."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    draft = _draft(flow)
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    for index, section in enumerate(draft):
        section["prompt_id"] = f"new-{index}"
    flow.apply(draft, "fork")
    assert flow.run()[-1] == ("warning", REPLACED, "Apply replaced changes made elsewhere: "
                              "section 2 (muted). Undo can restore them now.")


def test_an_own_answer_already_seen_in_a_read_is_not_reported(monkeypatch, tmp_path):
    """A read served after an own commit, applied before its answer (audit #6). Only a
    read that skips the mutation gate can land then; `_fetchScenes` takes a read applied
    while own writes are queued silently (`reseed`), and the answer at the version that
    read already showed is not compared."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    step = flow.commit(flow.edit(0, {"muted": True}))
    flow.events.append({"kind": "read", "scenes": [_wire(flow.server.scene.to_dict())],
                        "version": step["version"], "reseed": True})
    flow.events.append({"kind": "own", **step})
    flow.read()
    assert flow.run() == []


def test_an_accepted_older_read_restarts_the_copies(monkeypatch, tmp_path):
    """After the stale breaker accepts an older version, later copies still compare
    (audit #7)."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()                                                  # version 1
    flow.events.append({"kind": "read", "scenes": [_wire(flow.server.scene.to_dict())],
                        "version": "2026-11-28T13:00:00.000000"})   # far ahead
    flow.events.append({"kind": "read", "scenes": [_wire(flow.server.scene.to_dict())],
                        "version": flow.version(), "reseed": True})  # accepted back
    flow.remote(flow.edit(1, {"muted": True}))
    flow.read()
    assert flow.run() == [("warning", REMOTE,
                           "Another editor changed this scene's prompts: section 2 (muted).")]


def test_notices_held_by_an_apply_that_does_not_name_them_still_show(monkeypatch, tmp_path):
    """A change elsewhere merged into an Apply's answer that the Apply did not replace
    is still noticed once the Apply is done (audit #13)."""
    flow = _Flow(monkeypatch, tmp_path)
    flow.read()
    flow.mark("fork")
    flow.remote(flow.edit(2, {"muted": True}))
    draft = _draft(flow)                       # already has section 3 muted
    draft[0]["muted"] = True
    flow.apply(draft, "fork")
    assert flow.run() == [("warning", REMOTE,
                           "Another editor changed this scene's prompts: section 3 (muted).")]
