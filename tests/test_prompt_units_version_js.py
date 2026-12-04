"""Identity edits are written against the version they were read at (write pipeline Phase 3).

The real `EditorWidget` methods and the real `ProjectMutationQueue` run in node; only the
server is fake: a references read and a project PUT that honours `If-Match` and answers a
conflict with the four-key projection, as `routes.py` does. Every script races its work
against a timeout, so a turn that queues behind its own slot fails instead of hanging.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WIDGET = (ROOT / "web/js/editor_widget.js").as_uri()
QUEUE = (ROOT / "web/js/project_mutation_queue.js").as_uri()
API = (ROOT / "web/js/api_client.js").as_uri()

HEADER = f"""
import assert from 'node:assert/strict';
globalThis.window = {{ comfyAPI: {{ api: {{ api: {{ apiURL: (path) => path }} }} }},
    localStorage: {{ getItem: () => null }}, SONDER_DEBUG_SESSION: false }};
globalThis.location = {{ href: 'http://test/' }};
globalThis.requestAnimationFrame = () => 0;
// Undo's debug trace names the focused element.
globalThis.document = {{ activeElement: null }};
const {{ EditorWidget }} = await import({WIDGET!r});
const {{ ProjectMutationQueue }} = await import({QUEUE!r});
const api = await import({API!r});
const within = (promise, ms, what) => Promise.race([promise, new Promise((_, reject) =>
    setTimeout(() => reject(new Error(`${{what}} did not finish within ${{ms}} ms`)), ms))]);

const unit = (id, name, order) => ({{ semantic_unit_id: id, name, handle: name, order,
    kind: 'subject', sources: [] }});
function makeServer(units) {{
    const server = {{ units: structuredClone(units), profiles: [{{ profile_id: 'p', version: '1' }}],
        tick: 1, requests: [], hooks: {{}} }};
    server.version = () => `2026-11-28T10:00:00.${{String(server.tick).padStart(6, '0')}}`;
    server.bump = () => {{ server.tick += 1; }};
    server.renameElsewhere = (id, name) => {{
        server.units = server.units.map((u) => (u.semantic_unit_id === id ? {{ ...u, name }} : u));
        server.bump();
    }};
    const answer = (status, body) => new Response(JSON.stringify(body), {{ status, headers: {{
        'Content-Type': 'application/json', 'X-Sonder-Project-Id': 'project',
        'X-Sonder-Project-Modified-At': server.version() }} }});
    const projection = () => ({{ project_id: 'project', modified_at: server.versionless ? '' : server.version(),
        prompt_semantic_units: structuredClone(server.units),
        prompt_context_profiles: structuredClone(server.profiles) }});
    server.fetch = async (url, init = {{}}) => {{
        const method = String(init.method || 'GET').toUpperCase();
        const headers = new Headers(init.headers || {{}});
        const body = init.body ? JSON.parse(init.body) : null;
        server.requests.push({{ method, url: String(url), ifMatch: headers.get('If-Match') || '', body }});
        if (method === 'GET' && /\\/references$/.test(url)) {{
            const out = answer(200, projection());
            await server.hooks.afterRead?.();
            return out;
        }}
        if (method === 'PUT' && /\\/sonder-editor\\/project\\/project$/.test(url)) {{
            await server.hooks.beforePut?.();
            const ifMatch = headers.get('If-Match') || '';
            if (ifMatch && ifMatch !== server.version()) {{
                return answer(409, {{ code: 'project_version_conflict', error: 'The project changed.',
                    expected_modified_at: ifMatch, actual_modified_at: server.version(),
                    project: projection() }});
            }}
            if (body.prompt_semantic_units) server.units = structuredClone(body.prompt_semantic_units);
            if (body.prompt_context_profiles) server.profiles = structuredClone(body.prompt_context_profiles);
            if (body.create_prompt_context_profile) {{
                const {{ definition, ...identity }} = body.create_prompt_context_profile;
                server.profiles = [...server.profiles, {{ ...identity, ...definition, content_hash: 'h' }}];
            }}
            server.bump();
            return answer(200, projection());
        }}
        throw new Error(`unexpected ${{method}} ${{url}}`);
    }};
    globalThis.fetch = (url, init) => server.fetch(url, init);
    return server;
}}
function makeWidget(server) {{
    const w = Object.create(EditorWidget.prototype);
    Object.assign(w, {{ projectDir: 'project', activeSceneId: 'scene',
        activeScene: {{ scene_id: 'scene', prompt_sections: [] }},
        _activeMutationGesture: null, _timelineMutationDepth: 0, _sceneMutationInvalidationSeq: 0,
        _projectMutationQueue: new ProjectMutationQueue(), _undoStack: [], _redoStack: [],
        _maxUndoSteps: 50, _historyStackRevision: 0,
        _promptSemanticUnits: structuredClone(server.units), _promptContextProfiles: [],
        _deferProjectBackedRefresh: () => {{}}, _renderTimeline: () => {{}},
        _keyboardDebug: () => {{}}, _takeRefusedHistoryStep: () => false }});
    w._projectDirName = () => 'project';
    // As the real Library read: it applies (and returns) its payload only while it
    // is the newest Library read (`shouldApplyReferenceResponse`).
    w._referenceFetchSeq = 0;
    w._fetchReferences = async () => {{
        const seq = ++w._referenceFetchSeq;
        const {{ payload }} = await api.fetchProjectJson(
            '/sonder-editor/project/project/references', {{}}, {{ projectId: 'project' }});
        if (seq !== w._referenceFetchSeq) return null;
        w._promptSemanticUnits = payload.prompt_semantic_units;
        return payload;
    }};
    return w;
}}
const names = (units) => units.map((u) => `${{u.semantic_unit_id}}=${{u.name}}`).join(',');
const rename = (w, id, name) => {{
    const previous = w._promptSemanticUnits.find((u) => u.semantic_unit_id === id);
    return w._applyPromptIdentityChange({{ type: 'upsert', value: {{ ...structuredClone(previous), name }},
        expected: structuredClone(previous) }}, 'edit prompt identities');
}};
"""


def _run(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    result = subprocess.run([node, "--input-type=module"], input=HEADER + body, cwd=ROOT,
                            encoding="utf-8", capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout
    return result.stdout


def test_a_rename_elsewhere_after_the_read_is_refused_and_survives_the_rederive():
    """Case U: the PUT carries the version its units were read at, even though the page
    has already seen a newer one; the refusal's own units and version re-derive it."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1)]);
        const w = makeWidget(server);
        const readAt = server.version();
        server.hooks.afterRead = async () => {
            server.hooks.afterRead = null;
            server.renameElsewhere('b', 'Wanderer2');           // another window
            api.rememberProjectVersion('project', server.version());   // and the page learns it
        };
        await within(rename(w, 'a', 'Ranger2'), 5000, 'rename');
        const puts = server.requests.filter((r) => r.method === 'PUT');
        assert.deepEqual(puts.map((r) => r.ifMatch), [readAt, '2026-11-28T10:00:00.000002']);
        assert.equal(names(server.units), 'a=Ranger2,b=Wanderer2');
        assert.equal(names(w._promptSemanticUnits), 'a=Ranger2,b=Wanderer2');
    """)


def test_a_refusal_that_changed_the_target_is_not_sent_again():
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1)]);
        const w = makeWidget(server);
        server.hooks.afterRead = async () => { server.hooks.afterRead = null; server.renameElsewhere('a', 'Theirs'); };
        await assert.rejects(within(rename(w, 'a', 'Mine'), 5000, 'rename'),
            (error) => error.code === 'prompt_identity_changed_elsewhere');
        assert.equal(server.requests.filter((r) => r.method === 'PUT').length, 1);
        assert.equal(names(server.units), 'a=Theirs,b=Wanderer');
        assert.deepEqual(w._undoStack, []);
    """)


def test_a_pending_create_is_never_published_and_cannot_be_edited():
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        // An identity created with a chip whose save is still in flight: only the overlay has it.
        w._promptSemanticUnits = [...w._promptSemanticUnits, unit('p', 'Pending', 1)];
        w._pendingPromptIdentityCreateIntents = new Map([['p', { attachmentId: 'chip' }]]);
        await within(rename(w, 'a', 'Ranger2'), 5000, 'rename');
        const [put] = server.requests.filter((r) => r.method === 'PUT');
        assert.deepEqual(put.body.prompt_semantic_units.map((u) => u.semantic_unit_id), ['a']);
        w._promptSemanticUnits = [...w._promptSemanticUnits, unit('p', 'Pending', 1)];
        const before = server.requests.length;
        await assert.rejects(rename(w, 'p', 'Renamed'), (error) => error.code === 'prompt_identity_pending'
            && /still being created/.test(error.message));
        assert.equal(server.requests.length, before);
        assert.equal(w._undoStack.length, 1);
    """)


def test_an_identity_edit_records_its_own_step_reserved_at_enqueue():
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1)]);
        const w = makeWidget(server);
        const pending = rename(w, 'a', 'Ranger2');
        assert.equal(w._undoStack.length, 1);
        assert.equal(w._undoStack[0].kind, 'prompt_identity');
        assert.equal(w._undoStack[0].pending, true);
        await within(pending, 5000, 'rename');
        const [entry] = w._undoStack;
        assert.equal(entry.pending, false);
        const renamed = { ...unit('a', 'Ranger', 0), name: 'Ranger2' };
        assert.deepEqual(entry.change, { type: 'upsert', value: unit('a', 'Ranger', 0),
            expected: renamed });
        assert.deepEqual(entry.inverseChange, { type: 'upsert', value: renamed,
            expected: unit('a', 'Ranger', 0) });
        assert.deepEqual(w._undoStack.map((value) => value.kind), ['prompt_identity']);
    """)


def test_undo_of_an_identity_edit_leaves_another_windows_change():
    """Case U2."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1)]);
        const w = makeWidget(server);
        await within(rename(w, 'a', 'Ranger2'), 5000, 'rename');
        server.renameElsewhere('b', 'Wanderer2');
        await within(w._runUndoWithinGesture(null), 5000, 'undo');
        assert.equal(names(server.units), 'a=Ranger,b=Wanderer2');
        assert.equal(w._undoStack.length, 0);
        assert.equal(w._redoStack.at(-1).kind, 'prompt_identity');
        await within(w._runRedoWithinGesture(null), 5000, 'redo');
        assert.equal(names(server.units), 'a=Ranger2,b=Wanderer2');
    """)


def test_undo_and_redo_of_a_delete_follow_what_the_server_stored():
    """A re-created identity is stored with a new `order`; Redo expects that value."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1), unit('c', 'Drifter', 2)]);
        const w = makeWidget(server);
        await within(w._applyPromptIdentityChange({ type: 'delete', semantic_unit_id: 'a',
            expected: unit('a', 'Ranger', 0) }, 'delete prompt identity'), 5000, 'delete');
        assert.equal(names(server.units), 'b=Wanderer,c=Drifter');
        await within(w._runUndoWithinGesture(null), 5000, 'undo');
        assert.deepEqual(server.units.find((u) => u.semantic_unit_id === 'a'), unit('a', 'Ranger', 2));
        await within(w._runRedoWithinGesture(null), 5000, 'redo');
        assert.equal(names(server.units), 'b=Wanderer,c=Drifter');
    """)


def test_two_edits_queued_back_to_back_both_land():
    """The second turn's read is its own: the first turn's trailing Library read
    taking a newer generation must not make it find nothing (audit #1)."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1)]);
        const w = makeWidget(server);
        const first = rename(w, 'a', 'Ranger2');
        const second = rename(w, 'b', 'Wanderer2');
        const settled = await within(Promise.allSettled([first, second]), 5000, 'two renames');
        assert.deepEqual(settled.map((r) => r.status), ['fulfilled', 'fulfilled']);
        assert.equal(names(server.units), 'a=Ranger2,b=Wanderer2');
        assert.equal(w._undoStack.length, 2);
        // A Library read started meanwhile (the sidebar) does not refuse an edit either.
        const third = rename(w, 'a', 'Ranger3');
        void w._fetchReferences();
        await within(third, 5000, 'rename beside a Library read');
        assert.equal(names(server.units), 'a=Ranger3,b=Wanderer2');
    """)


def test_a_waiting_identity_step_does_not_hold_the_scene():
    """Its reserved Undo step is project-scoped (audit #2)."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        let release;
        const slow = w._queueProjectMutation({ key: 'slow', coalesce: false, refreshScenes: false,
            run: () => new Promise((resolve) => { release = resolve; }) });
        const edit = rename(w, 'a', 'Ranger2');
        assert.equal(w._undoStack[0].pending, true);
        assert.equal(w._hasPendingHistoryCommit(), false);
        w._undoStack.push({ sceneId: 'scene', snapshot: {}, label: 'scene edit', pending: true });
        assert.equal(w._hasPendingHistoryCommit(), true);
        w._undoStack.pop();
        await new Promise((resolve) => setTimeout(resolve, 20));
        release(null);
        await within(Promise.all([slow, edit]), 5000, 'queued edit');
    """)


def test_a_versionless_read_is_not_sent_under_a_version_the_page_knows():
    """The fetch patch would stamp the newest version seen on a PUT with no `If-Match`."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        api.rememberProjectVersion('project', server.version());
        server.versionless = true;
        await assert.rejects(within(rename(w, 'a', 'Ranger2'), 5000, 'rename'),
            /could not be loaded safely/);
        assert.equal(server.requests.filter((r) => r.method === 'PUT').length, 0);
        assert.deepEqual(w._undoStack, []);
    """)


def test_a_history_write_records_no_step_of_its_own():
    """Undo, Redo and rollbacks pass `recordUndo: false`: their step is the caller's."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        const previous = unit('a', 'Ranger', 0);
        await within(w._applyPromptIdentityChange({ type: 'upsert', value: { ...previous, name: 'X' },
            expected: previous }, 'rollback', { recordUndo: false }), 5000, 'rollback');
        assert.deepEqual(w._undoStack, []);
        assert.equal(names(server.units), 'a=X');
    """)


def test_a_lost_reply_is_settled_by_a_read():
    """The PUT committed but its answer was lost: the read that follows proves it, so the
    edit succeeds and its Undo step is recorded once; nothing is sent twice."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0), unit('b', 'Wanderer', 1)]);
        const w = makeWidget(server);
        const inner = server.fetch;
        let lose = true;
        globalThis.fetch = async (url, init = {}) => {
            const response = await inner(url, init);
            if (lose && String(init.method || '').toUpperCase() === 'PUT') {
                lose = false;
                throw new TypeError('Failed to fetch');     // committed, answer lost
            }
            return response;
        };
        await within(rename(w, 'a', 'Ranger2'), 5000, 'rename');
        assert.equal(server.requests.filter((r) => r.method === 'PUT').length, 1);
        assert.equal(names(server.units), 'a=Ranger2,b=Wanderer');
        assert.equal(w._undoStack.length, 1);
        assert.equal(w._undoStack[0].pending, false);
        assert.equal(w._undoStack[0].change.value.name, 'Ranger');
    """)


def test_a_lost_reply_whose_target_changed_elsewhere_says_so():
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        const inner = server.fetch;
        globalThis.fetch = async (url, init = {}) => {
            if (String(init.method || '').toUpperCase() === 'PUT') {
                server.renameElsewhere('a', 'Theirs');     // never committed; then the answer is lost
                throw new TypeError('Failed to fetch');
            }
            return inner(url, init);
        };
        await assert.rejects(within(rename(w, 'a', 'Mine'), 5000, 'rename'),
            (error) => error.code === 'prompt_identity_changed_elsewhere');
        assert.deepEqual(w._undoStack, []);
    """)


def test_a_format_step_re_creates_one_format_and_leaves_identities_alone():
    """Rollback Phase 4b: a format step's Redo sends its own create body, never a
    list, and no identity rides along."""
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        const out = await w._applyPromptProfileHistoryStep({ kind: 'prompt_profile', action: 'create',
            label: 'create prompt format', create: { profile_id: 'q', version: '1', name: 'Q', definition: {} } },
            { operation: 'redo' });
        const [put] = server.requests.filter((r) => r.method === 'PUT');
        assert.deepEqual(Object.keys(put.body), ['create_prompt_context_profile']);
        assert.equal(names(server.units), 'a=Ranger');
        assert.deepEqual(server.profiles.map((p) => p.profile_id), ['p', 'q']);
        assert.equal(out.opposite.action, 'delete');
        assert.deepEqual(out.opposite.identity, { profile_id: 'q', version: '1', name: 'Q', content_hash: 'h' });
    """)


# --------------------------------------------------------------------------
# The real queue: nested turns run inline in their own slot
# --------------------------------------------------------------------------

def test_an_identity_undo_runs_inline_in_its_slot_with_a_write_queued_behind():
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        await within(rename(w, 'a', 'Ranger2'), 5000, 'rename');
        const order = [];
        server.hooks.beforePut = async () => { order.push('identity put'); };
        const entry = w._undoStack[0];
        const claim = { id: 'claim' };
        entry.claimedBy = claim;
        // As `_runUndo` enqueues it: its own slot, whose owner token the turn must use.
        const undo = w._projectMutationQueue.enqueue({ key: 'history:undo:claim', coalesce: false,
            run: (_intent, diagnostics, ownerToken) =>
                w._runUndoWithinGesture(diagnostics, entry, claim, ownerToken) });
        const behind = w._queueProjectMutation({ key: 'prompt:scene:edit', coalesce: false,
            refreshScenes: false, run: async () => { order.push('ordinary write'); return null; } });
        await within(Promise.all([undo, behind]), 5000, 'undo with a write queued behind');
        assert.deepEqual(order, ['identity put', 'ordinary write']);
        assert.equal(names(server.units), 'a=Ranger');
    """)


def test_a_refused_receipt_inside_a_scene_mutation_slot_restores_the_identity():
    _run("""
        const server = makeServer([{ ...unit('a', 'Ranger', 0), name: 'Ranger2' }]);
        const w = makeWidget(server);
        const entry = { sceneId: 'scene', label: 'attach', restoreToken: 'tok',
            _ambiguousAuxiliaryState: { promptIdentityApplied: true },
            inversePromptIdentityChange: { type: 'upsert', value: unit('a', 'Ranger', 0),
                expected: { ...unit('a', 'Ranger', 0), name: 'Ranger2' } } };
        const ambiguity = { entry, sourceStack: [entry], restoreToken: 'tok', operation: 'undo' };
        // History recovery is reached from inside an ordinary scene-mutation slot.
        const slot = w._queueProjectMutation({ key: 'scene:scene:mutation', coalesce: false,
            refreshScenes: false, stampHistory: false,
            run: (_intent, _diagnostics, ownerToken) =>
                w._finalizeRefusedHistoryAmbiguity(ambiguity, ownerToken, null) });
        assert.equal(await within(slot, 5000, 'recovery inside a slot'), true);
        assert.equal(names(server.units), 'a=Ranger');
    """)


def test_a_queued_identity_edit_keeps_its_undo_position():
    _run("""
        const server = makeServer([unit('a', 'Ranger', 0)]);
        const w = makeWidget(server);
        let release;
        const slow = w._queueProjectMutation({ key: 'slow', coalesce: false, refreshScenes: false,
            run: () => new Promise((resolve) => { release = resolve; }) });
        const edit = rename(w, 'a', 'Ranger2');
        const later = { sceneId: 'scene', snapshot: {}, label: 'a later edit' };
        w._undoStack.push(later);
        await new Promise((resolve) => setTimeout(resolve, 20));
        release(null);
        await within(Promise.all([slow, edit]), 5000, 'queued edit');
        assert.equal(w._undoStack.length, 2);
        assert.equal(w._undoStack[0].kind, 'prompt_identity');
        assert.equal(w._undoStack[0].pending, false);
        assert.equal(w._undoStack[1], later);
    """)


def test_every_nested_identity_write_passes_its_slots_owner_token():
    """A nested caller without the token would queue behind its own slot."""
    source = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    calls = [m.start() for m in re.finditer(r"await this\._applyPromptIdentityChange\(", source)]
    assert len(calls) == 7
    for start in calls:
        options = source[start:source.index(");", start)]
        assert "ownerToken" in options and "historyOrderContext" in options, options
