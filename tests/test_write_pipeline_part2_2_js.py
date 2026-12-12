"""Rollback Phase 2, client side: edits name what their author saw.

* A prompt selection entry holds its section by `prompt_id`; the index a wire
  operation names is resolved from it when the operation is built, and its
  evidence is the entry's id, never the row at an index.
* Every `apply_linked` value comes from `_shouldApplyLinked`, so a split half
  still in flight (no local group yet) carries its partner.
* A prompt save that does not move the range sends no range evidence.

Lexical rules hold the first two for code not yet written; the runtime tests
drive the real widget methods (`_run_gesture_node`). The server side is in
`test_write_pipeline_part2_2.py`; the drop paint in
`test_take_restoration_drop_js.py`.
"""

import re
from pathlib import Path

import pytest

from test_project_mutation_queue import _SPLIT_SETUP, _run_gesture_node

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web/js"

_METHOD = re.compile(r"^    (?:async |static )?(_?[A-Za-z]\w*)\(([^)]*)\)\s*\{", re.M)


def _strip_comments(source: str) -> str:
    """Blank `//` and `/* */` comments, keeping every newline and offset."""
    out = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), source, flags=re.S)
    return re.sub(r"(?m)(^|[^:\\])//[^\n]*", lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), out)


def _methods(source: str):
    """(name, params, start, end) of each class method at four-space indent."""
    found = list(_METHOD.finditer(source))
    for index, match in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(source)
        yield match.group(1), match.group(2), match.start(), end


# --------------------------------------------------------------------------
# Lexical rule: every apply_linked value comes from `_shouldApplyLinked`
# --------------------------------------------------------------------------

# The WHOLE right-hand side, up to the `;`: `this._shouldApplyLinked(x) || other`
# is not sourced from the helper (audit #5).
_FROM_SHOULD = re.compile(
    r"(?:const|let)\s+(\w+)\s*=\s*(?:this\._shouldApplyLinked\(\w+\)"
    r"|\w+\.some\(\((\w+)\)\s*=>\s*this\._shouldApplyLinked\(\2\)\))\s*;")


def _guarded(body: str, at: int) -> bool:
    """Whether a block enclosing `at`, at any depth, is opened by an `if` that
    asks `_shouldApplyLinked`."""
    depth = 0
    for cursor in range(at - 1, -1, -1):
        char = body[cursor]
        if char == "}":
            depth += 1
        elif char == "{":
            if depth:
                depth -= 1
                continue
            head = body[body.rfind("\n", 0, cursor) + 1:cursor]
            if re.search(r"\bif\s*\(", head) and "_shouldApplyLinked(" in head:
                return True
    return False


def _apply_linked_violations(source: str, label: str) -> list[str]:
    """Every `apply_linked:` value is `false`, a variable assigned from
    `this._shouldApplyLinked(...)` in the same method, a variable declared
    `false` and set `true` only under an `if` that asks `_shouldApplyLinked`, or
    a parameter every caller fills from one of those. `_shouldApplyLinked`
    itself is exempt by name."""
    code = _strip_comments(source)
    methods = list(_methods(code))
    violations = []

    def method_at(offset):
        return next((m for m in methods if m[2] <= offset < m[3]), None)

    def sourced(name, body, params):
        if re.search(rf"(?:const|let)\s+{name}\s*=\s*false\b", body):
            sets = [m.start() for m in re.finditer(rf"(?<![\w.]){name}\s*=\s*true\b", body)]
            return all(_guarded(body, at) for at in sets)
        if any(m.group(1) == name for m in _FROM_SHOULD.finditer(body)):
            # Sourced at its declaration and never assigned again.
            reassigned = re.findall(rf"(?<![\w.]){name}\s*=(?!=)", body)
            return len(reassigned) == 1
        return None if re.search(rf"(?:^|,)\s*{name}\b", params) else False

    # A property assignment (`op.apply_linked = ...`) is held to the same rule.
    for assign in re.finditer(r"\.apply_linked\s*=(?!=)\s*([^;\n]+)", code):
        if assign.group(1).strip() != "false":
            line = code.count("\n", 0, assign.start()) + 1
            violations.append(f"{label}:{line}: apply_linked assigned outside an operation literal")
    for use in re.finditer(r"apply_linked\s*:\s*([^,}\n]+)", code):
        value = use.group(1).strip()
        line = code.count("\n", 0, use.start()) + 1
        if value == "false":
            continue
        method = method_at(use.start())
        if method is None:
            violations.append(f"{label}:{line}: apply_linked outside a method: {value}")
            continue
        name, params, start, end = method
        if name == "_shouldApplyLinked":
            continue
        if not re.fullmatch(r"[A-Za-z_]\w*", value):
            violations.append(f"{label}:{line} {name}: apply_linked is an expression: {value}")
            continue
        verdict = sourced(value, code[start:end], params)
        if verdict is True:
            continue
        if verdict is None:
            # A parameter: every caller passes false, nothing, or a sourced variable.
            position = [p.strip().split("=")[0].strip() for p in params.split(",")].index(value)
            for call in re.finditer(rf"this\.{name}\(", code):
                caller = method_at(call.start())
                depth, cursor, args, current = 1, call.end(), [], ""
                while depth and cursor < len(code):
                    char = code[cursor]
                    depth += char in "([{"
                    depth -= char in ")]}"
                    if depth == 1 and char == ",":
                        args.append(current.strip()); current = ""
                    elif depth:
                        current += char
                    cursor += 1
                args.append(current.strip())
                argument = args[position] if position < len(args) else ""
                if argument in ("", "false"):
                    continue
                ok = (caller is not None and re.fullmatch(r"[A-Za-z_]\w*", argument)
                      and sourced(argument, code[caller[2]:caller[3]], caller[1]) is True)
                if not ok:
                    line_at = code.count("\n", 0, call.start()) + 1
                    violations.append(f"{label}:{line_at}: {name}(...) passes {argument!r} as apply_linked")
            continue
        violations.append(f"{label}:{line} {name}: {value} is not from _shouldApplyLinked")
    return violations


def test_every_apply_linked_value_comes_from_should_apply_linked():
    violations = []
    for path in sorted(WEB.glob("*.js")):
        violations += _apply_linked_violations(path.read_text(encoding="utf-8"), path.name)
    assert not violations, "\n".join(violations)


def test_the_apply_linked_rule_fails_the_shapes_it_replaced():
    """Seeded with the pre-Phase-2 shapes: a local group decides the flag, so a
    split half in flight (no group yet) mutes alone."""
    fixture = """
class Planted {
    _muteOperationForItem(item, muted, applyLinked = false) {
        return { type: "update_clip", clip_id: item.id, fields: { muted }, apply_linked: applyLinked };
    }

    _buildLinkedMuteOperations(items, muted) {
        for (const item of items) {
            const group = this._linkGroupForItem(item);
            this._muteOperationForItem(item, muted, !!group);
        }
    }

    _toggle(item) {
        const group = this._linkGroupForItem(item);
        const applyLinked = !!group;
        return { type: "update_clip", apply_linked: applyLinked };
    }

    _widened(item) {
        const applyLinked = this._shouldApplyLinked(item) || this._other(item);
        return { type: "update_clip", apply_linked: applyLinked };
    }

    _reassigned(item) {
        let applyLinked = this._shouldApplyLinked(item);
        applyLinked = !!this._linkGroupForItem(item);
        return { type: "update_clip", apply_linked: applyLinked };
    }

    _patched(op) {
        op.apply_linked = true;
        return op;
    }
}
"""
    violations = _apply_linked_violations(fixture, "planted")
    assert any("passes '!!group'" in v for v in violations), violations
    for shape in ("_toggle", "_widened", "_reassigned", "assigned outside"):
        assert any(shape in v for v in violations), (shape, violations)


# --------------------------------------------------------------------------
# Lexical rule: a prompt selection entry is held by its prompt_id
# --------------------------------------------------------------------------

# Any flat object literal that names `type: "prompt"`, in either key order and
# with `id` written out or as a shorthand (audit #5). The id must be written as
# the section's `prompt_id` (or a `promptId` variable): an expression that merely
# mentions it beside an index is refused too.
_OBJECT = re.compile(r"\{[^{}]*\}")
_PROMPT_TYPE = re.compile(r"\btype\s*:\s*[\"']prompt[\"']")
_ID_VALUE = re.compile(r"(?:^|[{,])\s*id\s*(?::\s*([^,}]+))?\s*(?=[,}])")
_HELD_BY_ID = re.compile(
    r"(?:String\()?\s*(?:[\w.?]+\.prompt_id|promptId|sectionId)(?:\s*(?:\?\?|\|\|)\s*\"\")?\s*\)?"
    r"|String\(\s*data\.prompt_id\s*\?\?\s*item\.id\s*\?\?\s*\"\"\s*\)")
# The wire item of a bulk delete keeps the index the server's non-linked delete
# path needs; it is resolved from the entry's id at build time and carries the
# id as evidence. It is not a selection entry.
_WIRE_ITEM_METHODS = {"_mutationItemFromSelection"}


def _prompt_entry_violations(source: str, label: str) -> list[str]:
    code = _strip_comments(source)
    methods = list(_methods(code))
    violations = []
    for match in _OBJECT.finditer(code):
        literal = match.group(0)
        if not _PROMPT_TYPE.search(literal):
            continue
        method = next((m[0] for m in methods if m[2] <= match.start() < m[3]), "")
        if method in _WIRE_ITEM_METHODS:
            continue
        found = _ID_VALUE.search(literal)
        if not found:
            continue  # no id: not an entry (e.g. `{ type: "prompt" }` filters)
        value = (found.group(1) or "id").strip()
        if _HELD_BY_ID.fullmatch(value):
            continue
        line = code.count("\n", 0, match.start()) + 1
        violations.append(f"{label}:{line} {method}: prompt entry id {value!r}")
    return violations


def test_every_prompt_entry_is_held_by_its_prompt_id():
    violations = []
    for path in sorted(WEB.glob("*.js")):
        violations += _prompt_entry_violations(path.read_text(encoding="utf-8"), path.name)
    assert not violations, "\n".join(violations)


def test_the_prompt_entry_rule_fails_an_index_entry():
    fixture = """
class Planted {
    _boxSelect(sections) {
        sections.forEach((section, i) => hits.push({ type: "prompt", id: i, data: section }));
    }
    _menu(idx) {
        const sectionHit = { type: "prompt", id: idx, data: sections[idx] };
    }
    _swapped(i) { return { id: i, type: "prompt", data: null }; }
    _shorthand(id) { return { type: "prompt", id, data: null }; }
    _mixed(section, index) { return { type: "prompt", id: section.prompt_id ? index : -1 }; }
    _good(section, promptId) {
        return [{ type: "prompt", id: String(section.prompt_id), data: section },
                { type: "prompt", id: promptId, data: section }];
    }
}
"""
    violations = _prompt_entry_violations(fixture, "planted")
    assert len(violations) == 5, violations
    assert not any("_good" in v for v in violations), violations


# --------------------------------------------------------------------------
# Runtime: prompt selection by id
# --------------------------------------------------------------------------

_PROMPT_SETUP = _SPLIT_SETUP + """
    const sections = () => [
        {prompt_id: 'p-a', start_frame: 0, end_frame: 40, muted: false},
        {prompt_id: 'p-b', start_frame: 40, end_frame: 80, muted: false},
        {prompt_id: 'p-c', start_frame: 80, end_frame: 120, muted: false},
    ];
    function promptWidget() {
        const scene = clipScene();
        scene.prompt_sections = sections();
        const w = splitWidget(scene);
        // The REAL resolvers: the property under test is how they hold a row.
        delete w._findSceneItemBySelection;
        w._assertSelectionIdentity = true;
        w._linkedMuteBlocked = () => false;
        // Every assignment of the selection is checked, wherever it comes from
        // (box select, drag expansion, history restore, reconcile): a prompt
        // entry held by anything but its own `prompt_id` throws (audit #5).
        let selected = [], primary = null;
        Object.defineProperty(w, 'selectedItems', { configurable: true, enumerable: true,
            get() { return selected; },
            set(value) { for (const entry of value || []) w._assertPromptEntry(entry); selected = value; } });
        Object.defineProperty(w, 'selectedItem', { configurable: true, enumerable: true,
            get() { return primary; },
            set(value) { w._assertPromptEntry(value); primary = value; } });
        return w;
    }
"""


def test_a_selected_section_stays_selected_when_another_writer_removes_an_earlier_one():
    """The 2026-12-02 probe: select the last section, another window deletes the
    first, mute. The selection followed the index and muted the section that
    took the old index; now it follows the id."""
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        const entry = w._findSceneItemBySelection('prompt', 'p-c');
        assert.equal(entry.id, 'p-c');
        w.selectedItems = [entry]; w.selectedItem = entry;
        const next = clipScene();
        next.prompt_sections = sections().filter((s) => s.prompt_id !== 'p-a');
        w.activeScene = next;
        w._reconcileSelection();
        assert.deepEqual(w.selectedItems.map((e) => e.id), ['p-c']);
        await w._toggleSelectedMute();
        assert.equal(w.sent.length, 1);
        const [op] = w.sent[0].operations;
        assert.equal(op.type, 'update_prompt_section');
        assert.equal(op.index, 1, 'the index p-c holds NOW');
        assert.deepEqual(op.expected, {prompt_id: 'p-c'}, 'identity only: a mute moves no range');
    """)


def test_an_entry_whose_section_is_gone_is_dropped_and_said_once():
    _run_gesture_node(_PROMPT_SETUP + """
        const seen = captureNotes();
        const w = promptWidget();
        const entry = w._findSceneItemBySelection('prompt', 'p-b');
        w.selectedItems = [entry]; w.selectedItem = entry;
        w.activeScene.prompt_sections = sections().filter((s) => s.prompt_id !== 'p-b');
        await w._toggleSelectedMute();
        assert.equal(w.sent.length, 0, 'nothing is sent for a section that is gone');
        assert.equal(seen.filter((n) => n.source === 'prompt-section-stale').length, 1);
    """)


def test_a_delete_of_a_selection_sends_the_resolved_index_with_the_entry_s_id():
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        const entry = w._findSceneItemBySelection('prompt', 'p-c');
        w.activeScene.prompt_sections.splice(0, 1);
        const item = w._mutationItemFromSelection(entry);
        assert.deepEqual(item, {type: 'prompt', id: 1,
            expected: {start_frame: 80, end_frame: 120, prompt_id: 'p-c'}});
        w.activeScene.prompt_sections.splice(1, 1);
        assert.equal(w._mutationItemFromSelection(entry), null);
    """)


def test_the_selection_identity_assertion_refuses_an_index_entry():
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        assert.throws(() => w._assertPromptEntry({type: 'prompt', id: 0, data: w.activeScene.prompt_sections[0]}),
            /not held by its prompt_id/);
        const hit = w._promptHit(2);
        assert.deepEqual([hit.type, hit.id], ['prompt', 'p-c']);
        assert.equal(w._assertPromptEntry(hit), hit);
    """)


def test_a_duplicated_prompt_id_resolves_to_no_section():
    """One answer everywhere: a duplicated id names no section rather than the
    first one an iteration happens to meet."""
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        w.activeScene.prompt_sections[2].prompt_id = 'p-a';
        assert.equal(w._promptSectionIndexById(w.activeScene, 'p-a'), -1);
        assert.equal(w._findSceneItemBySelection('prompt', 'p-a'), null);
        assert.equal(w._promptSectionIndexById(w.activeScene, 'p-b'), 1);
    """)


def test_a_prompt_split_resolves_its_index_from_the_entry_s_id():
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        const entry = w._findSceneItemBySelection('prompt', 'p-c');
        w.activeScene.prompt_sections.splice(0, 1);
        await w._splitItemsAtFrame([entry], 100);
        const [op] = w.sent[0].operations;
        assert.equal(op.type, 'split_prompt_section');
        assert.equal(op.index, 1);
        assert.equal(op.expected.prompt_id, 'p-c');
        const gone = w._planItemSplit({type: 'prompt', id: 'p-gone', data: {}}, 100);
        assert.equal(gone.refusal, 'missing');
    """)


# --------------------------------------------------------------------------
# Runtime: a split half in flight carries its partner
# --------------------------------------------------------------------------

def test_muting_a_split_half_in_flight_carries_its_partner():
    """The split's write is held; the right half has no local group yet (the
    partition is the server's). Its mute is sent `apply_linked: true`, once for
    the closure, so the audio half mutes with it."""
    _run_gesture_node(_SPLIT_SETUP + """
        const scene = clipScene();
        scene.linked_item_groups = [{group_id: 'g1', items: [
            {type: 'clip', id: 'c1'}, {type: 'audio', id: 'a1'}]}];
        const w = splitWidget(scene);
        w._linkedMuteBlocked = () => false;
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        w._runSceneMutation = (operations, options) => w._queueProjectMutation({
            ...options, refreshScenes: false, intent: {operations},
            run: async () => { w.sent.push({operations, options});
                if (operations[0].type === 'split_clip') await gate;
                return {payload: {results: []}}; },
        });
        const split = w._splitItemsAtFrame([{type: 'clip', id: 'c1', data: scene.clips[0]}], 50);
        await new Promise((r) => setTimeout(r, 0));
        const rightClip = scene.clips.find((c) => c.clip_id !== 'c1');
        const rightAudio = scene.audio_tracks.find((t) => t.track_id !== 'a1');
        assert.ok(rightClip && rightAudio, 'both halves painted');
        assert.equal(w._linkGroupForItem({type: 'clip', id: rightClip.clip_id, data: rightClip}), null,
            'no local group for the half yet');
        const half = {type: 'clip', id: rightClip.clip_id, data: rightClip};
        assert.equal(w._splitClosureKey(half),
            w._splitClosureKey({type: 'audio', id: rightAudio.track_id, data: rightAudio}),
            'both halves of one cut share its closure');
        w.selectedItems = [half, {type: 'audio', id: rightAudio.track_id, data: rightAudio}];
        w.selectedItem = half;
        const mute = w._toggleSelectedMute();
        release();
        await split; await mute;
        const muteOps = w.sent.filter((s) => s.operations[0].type !== 'split_clip').flatMap((s) => s.operations);
        assert.equal(muteOps.length, 1, 'one operation for the closure');
        assert.equal(muteOps[0].apply_linked, true);
    """)


def test_a_drag_of_a_split_half_in_flight_takes_its_sibling():
    _run_gesture_node(_SPLIT_SETUP + """
        const scene = clipScene();
        scene.linked_item_groups = [{group_id: 'g1', items: [
            {type: 'clip', id: 'c1'}, {type: 'audio', id: 'a1'}]}];
        const w = splitWidget(scene);
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        w._runSceneMutation = (operations, options) => w._queueProjectMutation({
            ...options, refreshScenes: false, intent: {operations},
            run: async () => { w.sent.push({operations, options}); await gate;
                return {payload: {results: []}}; },
        });
        const split = w._splitItemsAtFrame([{type: 'clip', id: 'c1', data: scene.clips[0]}], 50);
        await new Promise((r) => setTimeout(r, 0));
        const rightClip = scene.clips.find((c) => c.clip_id !== 'c1');
        const rightAudio = scene.audio_tracks.find((t) => t.track_id !== 'a1');
        const expanded = w._expandItemsForDrag([{type: 'clip', id: rightClip.clip_id, data: rightClip}]);
        assert.deepEqual(expanded.map((e) => `${e.type}:${e.id}`).sort(),
            [`audio:${rightAudio.track_id}`, `clip:${rightClip.clip_id}`]);
        release(); await split;
    """)


def test_a_drag_commit_of_halves_in_flight_sends_the_anchor_s_op_with_a_collision_check():
    """Both halves of a split still in flight are dragged, the audio half as the
    anchor, onto another lane. One operation for the closure, the anchor's (so
    the audio's lane is the one sent), `apply_linked: true` from
    `_shouldApplyLinked`, and `validate_lane_collision: true` because the
    partner the server moves is not named in the batch (audit #5)."""
    _run_gesture_node(_SPLIT_SETUP + """
        const scene = clipScene();
        scene.linked_item_groups = [{group_id: 'g1', items: [
            {type: 'clip', id: 'c1'}, {type: 'audio', id: 'a1'}]}];
        scene.video_lane_count = 1; scene.audio_lane_count = 2;
        scene.video_lane_configs = [{lane_id: 'lane-v0'}];
        scene.audio_lane_configs = [{lane_id: 'lane-a0'}, {lane_id: 'lane-a1'}];
        const w = splitWidget(scene);
        let release;
        const gate = new Promise((resolve) => { release = resolve; });
        w._runSceneMutation = (operations, options) => w._queueProjectMutation({
            ...options, refreshScenes: false, intent: {operations},
            run: async () => { w.sent.push({operations, options});
                if (operations[0].type === 'split_clip') await gate;
                return {payload: {results: []}}; },
        });
        const split = w._splitItemsAtFrame([{type: 'clip', id: 'c1', data: scene.clips[0]}], 50);
        await new Promise((r) => setTimeout(r, 0));
        const rightClip = scene.clips.find((c) => c.clip_id !== 'c1');
        const rightAudio = scene.audio_tracks.find((t) => t.track_id !== 'a1');
        assert.equal(w._linkGroupForItem({type: 'audio', id: rightAudio.track_id, data: rightAudio}), null);
        w._hasDriverLaneCollision = () => false;
        w._withTimelineMutationCommit = async (_label, fn) => fn();
        w._dragScene = scene;
        w._dragAnchorType = 'audio'; w._dragAnchorId = rightAudio.track_id;
        w.selectedItems = [{type: 'audio', id: rightAudio.track_id, data: rightAudio},
                           {type: 'clip', id: rightClip.clip_id, data: rightClip}];
        w._dragItemsOrig = [
            {type: 'audio', id: rightAudio.track_id, data: rightAudio, origStart: 50, origEnd: 100},
            {type: 'clip', id: rightClip.clip_id, data: rightClip, origStart: 50, origEnd: 100}];
        w._origAllClipLanes = {[rightClip.clip_id]: 0}; w._origAllClipStarts = {[rightClip.clip_id]: 50};
        w._origAllAudioLanes = {[rightAudio.track_id]: 0}; w._origAllAudioStarts = {[rightAudio.track_id]: 50};
        rightClip.timeline_start_frame = 60; rightClip.timeline_end_frame = 110;
        rightAudio.timeline_start_frame = 60; rightAudio.timeline_end_frame = 110; rightAudio.lane_index = 1;
        const move = w._commitItemMove(10);
        release();
        await split; await move;
        const moveOps = w.sent.filter((s) => s.operations[0].type !== 'split_clip').flatMap((s) => s.operations);
        assert.equal(moveOps.length, 1, 'one operation for the closure');
        const [op] = moveOps;
        assert.equal(op.type, 'update_audio_track', 'the anchor wins');
        assert.equal(op.track_id, rightAudio.track_id);
        assert.equal(op.fields.lane_index, 1, "the anchor's lane");
        assert.equal(op.apply_linked, true);
        assert.equal(op.validate_lane_collision, true, 'the unnamed partner is checked as it moves');
    """)


# --------------------------------------------------------------------------
# Runtime: a drop paints what it sends (the take-restoration drop harness)
# --------------------------------------------------------------------------

from test_take_restoration_drop_js import _run as _run_drop  # noqa: E402

_PLAIN = {"params": {}, "setting": False}


def _creates(result):
    return [op for op in result["sent"][0]["operations"] if op["type"].startswith("create_")]


def test_a_dual_drop_paints_and_sends_the_same_three_ids():
    [result] = _run_drop([dict(_PLAIN)])
    [create] = _creates(result)
    fields = create["fields"]
    painted = result["painted"]
    assert painted["clips"][0]["clip_id"] == fields["clip_id"]
    assert painted["audio"][0]["track_id"] == fields["audio_track_id"]
    assert painted["groups"] == [{"group_id": fields["link_group_id"], "items": [
        {"type": "clip", "id": fields["clip_id"]}, {"type": "audio", "id": fields["audio_track_id"]}]}], \
        "the pair is linked at the paint, before the reply"
    assert [c["clip_id"] for c in result["clips"]] == [fields["clip_id"]]
    assert result["diag"] == []


def test_a_dual_drop_with_linking_off_paints_and_sends_no_group():
    [result] = _run_drop([{**_PLAIN, "link": False}])
    [create] = _creates(result)
    assert "link_group_id" not in create["fields"]
    assert result["painted"]["groups"] == [] and result["groups"] == []
    assert result["diag"] == []


def test_a_reply_under_other_ids_renames_in_place_and_says_so():
    """An older backend re-mints: the painted rows take the reply's ids, the
    painted group follows them, and the rename is recorded."""
    [result] = _run_drop([{**_PLAIN, "replyClipId": "srv-clip", "replyAudioId": "srv-audio",
                           "replyGroupId": "srv-group"}])
    assert [c["clip_id"] for c in result["clips"]] == ["srv-clip"]
    assert [t["track_id"] for t in result["audio"]] == ["srv-audio"]
    assert result["groups"] == [{"group_id": "srv-group", "items": [
        {"type": "clip", "id": "srv-clip"}, {"type": "audio", "id": "srv-audio"}]}]
    assert sorted(kind["kind"] for _name, kind in result["diag"]) == ["audio", "clip", "group"]


def test_a_reply_without_audio_removes_the_painted_audio_and_group():
    [result] = _run_drop([{**_PLAIN, "replyNoAudio": True}])
    assert result["audio"] == [] and result["groups"] == []
    assert len(result["clips"]) == 1


def test_a_refused_drop_rolls_back_its_rows_and_its_group():
    [result] = _run_drop([{**_PLAIN, "refuse": "Clip id clip-x is already in use"}])
    assert result["painted"]["groups"], "the group was painted"
    assert result["clips"] == [] and result["audio"] == [] and result["groups"] == []


def test_an_audio_only_drop_paints_and_sends_one_track_id():
    [result] = _run_drop([{**_PLAIN, "assetType": "audio", "lane": "audio", "rawY": 20}])
    [create] = _creates(result)
    assert create["type"] == "create_audio_track"
    assert result["painted"]["audio"][0]["track_id"] == create["fields"]["track_id"]
    assert [t["track_id"] for t in result["audio"]] == [create["fields"]["track_id"]]


def test_a_driver_drop_paints_and_sends_one_clip_id():
    """The Driver drop is `create_clip` with `role: motion_driver`: the same
    `clip_id` path, painted under the id it sends and kept by the reply."""
    [result] = _run_drop([{**_PLAIN, "lane": "driver", "rawY": 20}])
    [create] = _creates(result)
    fields = create["fields"]
    assert create["type"] == "create_clip" and fields["role"] == "motion_driver"
    assert fields["clip_id"].startswith("clip-")
    assert [c["clip_id"] for c in result["painted"]["clips"]] == [fields["clip_id"]]
    assert [c["clip_id"] for c in result["clips"]] == [fields["clip_id"]]
    assert result["diag"] == []


def test_a_reply_landing_mid_drag_keeps_the_dragged_position_and_object():
    """The reply is folded into the painted row in place, and a field edited
    since the paint keeps its local value: the drag holding the row keeps a
    live object and commits where it was dragged, not where it was dropped."""
    [result] = _run_drop([{**_PLAIN, "dragTo": 250}])
    assert result["keptDraggedObject"] is True
    assert result["clips"][0]["timeline_start_frame"] == 250
    assert result["clips"][0]["timeline_end_frame"] == 290


def test_a_reply_mid_drag_keeps_the_server_s_length_at_the_dragged_start():
    """The painted length is the client's estimate. A pure move since the paint
    keeps the reply's length at the moved start, so the drag's commit does not
    send the estimate and trim the clip on the server (audit #8)."""
    [result] = _run_drop([{**_PLAIN, "dragTo": 250, "replyLength": 52}])
    clip = result["clips"][0]
    assert (clip["timeline_start_frame"], clip["timeline_end_frame"]) == (250, 302)


def test_a_selected_section_stays_selected_when_an_undo_restores_an_earlier_one():
    """The 2026-09-20 route: an ordinary Undo restored a section before the
    selected one, and the index-held selection moved onto a span the author
    never selected."""
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        const entry = w._findSceneItemBySelection('prompt', 'p-b');
        w.selectedItems = [entry]; w.selectedItem = entry;
        w._selectedPromptId = 'p-b';
        const next = clipScene();
        next.prompt_sections = [{prompt_id: 'p-restored', start_frame: 0, end_frame: 20},
            ...sections().map((s) => s.prompt_id === 'p-a' ? {...s, start_frame: 20} : s)];
        w.activeScene = next;
        w._reconcileSelection();
        assert.deepEqual(w.selectedItems.map((e) => [e.id, e.data.start_frame]), [['p-b', 40]]);
        assert.equal(w._selectedPromptId, 'p-b', 'the highlight follows its section');
        await w._toggleSelectedMute();
        const [op] = w.sent[0].operations;
        assert.deepEqual([op.index, op.expected.prompt_id], [2, 'p-b']);
    """)


def test_the_open_section_highlight_is_cleared_when_its_section_is_gone():
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        w._selectedPromptId = 'p-c';
        w.activeScene.prompt_sections = sections().filter((s) => s.prompt_id !== 'p-c');
        w._reconcileSelection();
        assert.equal(w._selectedPromptId, null);
    """)


def test_a_gesture_left_with_only_gone_sections_pushes_no_undo_entry():
    """A mute or delete whose prompt entries all went stale sends nothing, so it
    owes no Undo entry: an empty one would clear Redo and cost an extra Undo
    press (audit #4)."""
    _run_gesture_node(_PROMPT_SETUP + """
        const w = promptWidget();
        const entry = w._findSceneItemBySelection('prompt', 'p-b');
        w.selectedItems = [entry]; w.selectedItem = entry;
        w.activeScene.prompt_sections = sections().filter((s) => s.prompt_id !== 'p-b');
        await w._toggleSelectedMute();
        w._referenceItemWriteBarriers = () => [];
        w._snapshotMutationDiagnostics = () => null;
        await w._deleteSelectedItems();
        assert.equal(w.sent.length, 0);
        assert.deepEqual(w.undos, [], 'no Undo entry for a gesture that sent nothing');
    """)


def test_the_prompt_bar_deletes_the_section_it_shows():
    """The inline bar outlives a same-scene refresh, so its Delete names the
    section it shows by `prompt_id`, not the index it opened at (audit #1)."""
    source = (WEB / "editor_widget.js").read_text(encoding="utf-8")
    bar = source[source.index("    _showPromptEditor(section, idx) {"):]
    bar = bar[:bar.index("\n    }\r\n") if "\n    }\r\n" in bar else bar.index("\n    }\n")]
    calls = re.findall(r"this\._deletePromptSection\(([^;]*)\);", bar)
    assert calls, "the bar has a Delete"
    assert all("promptId" in call for call in calls), calls


def test_a_split_half_stays_linked_after_the_reply_when_adoption_is_deferred():
    """The split's reply carries the halves' canonical groups; the scene's own
    adoption may be deferred (a busy queue, a drag), and the in-flight entries
    are released when the split settles. The groups are written locally from
    the reply, so a mute in that gap still carries the partner (audit #2)."""
    _run_gesture_node(_SPLIT_SETUP + """
        const scene = clipScene();
        scene.linked_item_groups = [{group_id: 'g1', items: [
            {type: 'clip', id: 'c1'}, {type: 'audio', id: 'a1'}]}];
        const w = splitWidget(scene);
        w._runSceneMutation = (operations, options) => w._queueProjectMutation({
            ...options, refreshScenes: false, intent: {operations},
            run: async () => {
                w.sent.push({operations, options});
                const halves = Object.entries(operations[0].right_ids || {})
                    .map(([key, id]) => ({type: key.split(':')[0], id}));
                return {payload: {results: [], scene: {scene_id: 'scene', linked_item_groups: [
                    {group_id: 'g1', items: [{type: 'clip', id: 'c1'}, {type: 'audio', id: 'a1'}]},
                    {group_id: 'g-right', items: halves}]}}};
            },
        });
        // `_reconcileActiveSceneFromMutation` is stubbed: the scene is NOT adopted.
        await w._splitItemsAtFrame([{type: 'clip', id: 'c1', data: scene.clips[0]}], 50);
        const right = scene.clips.find((c) => c.clip_id !== 'c1');
        const half = {type: 'clip', id: right.clip_id, data: right};
        assert.equal(w._optimisticSplitHalves.size, 0, 'the in-flight entries are released');
        assert.equal(w._shouldApplyLinked(half), true, 'linked from the reply');
        assert.equal(w._linkGroupForItem(half)?.group_id, 'g-right');
    """)


# --------------------------------------------------------------------------
# Attach Reference names its section by prompt_id, dialog to send (audit #3)
# --------------------------------------------------------------------------

def test_the_attach_dialog_names_its_section_by_prompt_id():
    """The target options carry the section's `prompt_id` (a Writing id holds a
    colon), so a section added before it while the dialog is open cannot move
    the attachment onto its neighbour."""
    import json
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for attach dialog coverage")
    module_url = (WEB / "prompt_identity_panel.js").as_uri()
    script = f"""
class N {{
  constructor(tag) {{ this.tagName=String(tag).toUpperCase(); this.children=[];
    this.childNodes=this.children; this.style={{cssText:"",setProperty(){{}}}};
    this.dataset={{}}; this.attributes={{}}; this.options=[]; this.value="";
    this.textContent=""; this.title=""; this.disabled=false; this.multiple=false;
    this._handlers={{}}; }}
  appendChild(c) {{ this.children.push(c); c.parentElement=this;
    if (c.tagName === "OPTION") this.options.push(c); return c; }}
  append(...cs) {{ cs.forEach((c) => c?.tagName && this.appendChild(c)); }}
  addEventListener(t,h) {{ (this._handlers[t] ||= []).push(h); }}
  removeEventListener() {{}}
  setAttribute(k,v) {{ this.attributes[k]=String(v); }}
  getAttribute(k) {{ return this.attributes[k] ?? null; }}
  insertAdjacentElement(_pos, el) {{ this.parentElement?.appendChild(el); return el; }}
  querySelector() {{ return null; }}
  querySelectorAll() {{ return []; }}
  get selectedOptions() {{ return this.options.filter((o) =>
    o.selected === true || (!this.multiple && String(o.value) === String(this.value))); }}
  focus() {{}}
  remove() {{ const p=this.parentElement; if(!p) return;
    p.children.splice(p.children.indexOf(this),1); }}
}}
globalThis.document={{createElement:(t)=>new N(t),
  createTextNode:(t)=>({{nodeType:3,nodeValue:t}}),
  body:new N("body"),activeElement:null}};
globalThis.window={{addEventListener(){{}},removeEventListener(){{}}}};
globalThis.CSS={{escape:(v)=>String(v)}};
globalThis.Node={{TEXT_NODE:3}};
const mod=await import({json.dumps(module_url)});
const calls=[];
const root=new N("div");
mod.mountPromptIdentityPanel(root, {{
  profile: {{
    physical_populations:[{{key:"pictures",label:"Picture",
      source_key:"picture_ids",label_template:"<Picture {{n}}>"}}],
    identity_kinds:[{{key:"subject",label:"Subject"}}],
    capabilities:{{reference:{{derived:{{}}}}}},
  }},
  candidate: {{setup_manifest:{{pictures:[{{member_id:"member-1",
    asset_id:"asset-1",role:"identity",slot_number:1}}]}}}},
  references:[{{reference_id:"reference-1",name:"Woman",members:[
    {{member_id:"member-1",name:"Portrait",asset_id:"asset-1",
      handle:"CharacterSheet",prompt:"library prose"}}]}}],
  semanticUnits:[],
  scene:{{prompt_sections:[
    {{prompt_id:"p-a",start_frame:0,end_frame:40}},
    {{prompt_id:"draft:1d69-b",start_frame:40,end_frame:80}},
    {{start_frame:80,end_frame:120}}]}},
  attachReference: async (owner,target) => {{ calls.push(target); return true; }},
}});
const find=(pred)=>{{ const out=[]; const walk=(n)=>{{ if(pred(n)) out.push(n);
  n.children.forEach(walk); }}; walk(root); walk(document.body); return out; }};
find((n)=>n.tagName==="BUTTON"&&n.textContent==="Attach...")[0]._handlers.click.forEach((h)=>h());
const select=find((n)=>n.tagName==="SELECT"&&n.options.some((o)=>o.value==="global"))[0];
const values=select.options.map((o)=>o.value);
select.value="section:draft:1d69-b";
await find((n)=>n.tagName==="BUTTON"&&n.textContent==="Attach")[0]._handlers.click[0]();
console.log(JSON.stringify({{values, calls}}));
"""
    result = json.loads(subprocess.run(
        [node, "--input-type=module", "-e", script], capture_output=True,
        text=True, encoding="utf-8", check=True).stdout)
    # A section with no id yet (still saving) is not offered.
    assert result["values"] == ["global", "section:p-a", "section:draft:1d69-b"]
    assert result["calls"] == [{"scope": "section", "promptId": "draft:1d69-b"}]


def test_attach_resolves_its_section_in_the_scene_held_now_and_refuses_a_gone_one():
    """The panel does not rebuild while the dialog is open, so the scene it
    rendered is stale: the index is resolved in the editor's current scene by
    the one id resolver, a section that no longer resolves is refused before
    any handle is materialized, and the evidence is the id alone."""
    panel = (WEB / "editor_prompt_panel.js").read_text(encoding="utf-8")
    attach = panel[panel.index("const attachReference = async (owner, target, overrides = null) => {"):]
    attach = attach[:attach.index("identityPanelCleanup = mountPromptIdentityPanel(")]
    planner = attach.index("const planAttachment = (liveScene) => {")
    live = attach.index("liveScene.scene_id !== scene.scene_id")
    resolve = attach.index("host._promptSectionIndexById(liveScene, target.promptId)")
    refuse = attach.index("if (scoped && !section?.prompt_id) return null;")
    prepare = attach.index("let plan = planAttachment(host.activeScene)")
    assert planner < live < resolve < refuse < prepare
    assert prepare < attach.index("if (!plan) throw new Error(gone)") < attach.index(
        "host._materializeReferenceMemberHandle?.(")
    refresh = attach.index("await host._fetchScenes(")
    assert refresh < attach.index("plan = planAttachment(host.activeScene)", refresh)
    assert "liveScene.prompt_sections?.[sectionIndex]" in attach
    assert "scene.prompt_sections?.[" not in attach.replace("liveScene.prompt_sections", "")
    assert "target?.sectionIndex" not in attach
    assert "expected: { prompt_id: section.prompt_id }," in attach


def test_a_trim_or_drag_of_a_section_another_writer_removed_sends_nothing_and_owes_no_undo():
    """A trim and a move push their Undo entry at mousedown. When the section
    is gone by the commit, nothing is sent, the entry is discarded (it would
    cost an extra Undo press) and the author is told once each."""
    _run_gesture_node(_PROMPT_SETUP + """
        const seen = captureNotes();
        const w = promptWidget();
        w._withTimelineMutationCommit = async (_label, fn) => fn();
        w._hasDriverLaneCollision = () => false;
        const discarded = [];
        w._discardUnstampableUndoEntry = (entry) => { discarded.push(entry?.label); };
        const section = w.activeScene.prompt_sections[1];
        w.activeScene.prompt_sections = sections().filter((s) => s.prompt_id !== 'p-b');
        await w._commitTrim({type: 'prompt', id: 'p-b', data: section, origStart: 40, origEnd: 80,
            historyEntry: w._pushUndo('trim')});
        assert.equal(seen.filter((n) => n.source === 'prompt-section-stale').length, 1, 'the trim tells');
        const seenMove = captureNotes();
        const entry = {type: 'prompt', id: 'p-b', data: section};
        w.selectedItems = [entry]; w.selectedItem = entry;
        w._dragScene = w.activeScene;
        w._dragHistoryEntry = w._pushUndo('move items');
        w._dragItemsOrig = [{...entry, origStart: 40, origEnd: 80}];
        await w._commitItemMove(10);
        assert.equal(w.sent.length, 0);
        assert.deepEqual(discarded, ['trim', 'move items']);
        assert.equal(seenMove.filter((n) => n.source === 'prompt-section-stale').length, 1, 'the move tells');
    """)
