"""An Editor is connected only while its workflow is on screen: the check the real
controller runs each time a workflow load settles, what leaving clears, and the
answers that arrive after it left."""
from pathlib import Path

from test_mount_in_tab_handoff_js import HARNESS
from test_project_mutation_queue import _run_gesture_node

ROOT = Path(__file__).resolve().parents[1]

SETUP = HARNESS + f"""
        const ids = await import({(ROOT / 'web/js/workflow_tab_id.js').as_uri()!r});
        const graph = (extra = {{}}) => ({{ nodes: [], subgraphs: new Map(),
            getNodeById(id) {{ return this.nodes.find(n => n.id === id) ?? null; }}, ...extra }});
        const tabs = ids.workflowTabIds();
        const store = {{ activeWorkflow: null, openWorkflows: [] }};
        ids.setWorkflowStoreSource(() => store);
        const app = {{ rootGraph: graph() }};
        const A = {{ path: 'a', instanceId: 'a', graph: app.rootGraph }};
        const B = {{ path: 'b', instanceId: 'b', graph: graph() }};
        // A load as ComfyUI runs it: the graph first, the active workflow after it.
        const show = (workflow) => {{
            tabs.close(); app.rootGraph = workflow.graph; store.activeWorkflow = workflow; tabs.settle();
        }};
        let sessions = 0;
        function makeEditor(home = A.graph, {{ project = 'P' }} = {{}}) {{
            const c = Object.create(EditorNodeController.prototype);
            c.node = {{ id: 1, graph: home }};
            home.nodes.push(c.node);
            c._controlsApp = app;
            c.state = {{ projectDir: project && `C:/projects/${{project}}`, lastOwnerSignature: 'sig', activeOwner: {{ host_mode: 'tab' }},
                strandedTabs: [{{}}], pendingTabHandoff: {{ token: 't' }} }};
            c._projectId = () => project;
            c._sourceNodeId = () => 'n1';
            Object.assign(c, {{ _destroyed: false, _workflowTabId: '', _workflow: null, _cachedHostId: '', _projectGeneration: 0,
                _editorSessionId: `first-${{++sessions}}`, _mountedTabWindowName: 'tab-1', _controlsRelay: null, _diagEvents: [],
                fullscreenSession: null, log: [] }});
            c.render = () => {{}};
            c._recordDiagEvent = () => {{}};
            c._resetBridgeAssetTracking = (options) => c.log.push(['bridge', options.clearKnown]);
            c._refreshSummaryThenReloadModules = () => c.log.push(['refresh', c._projectGeneration]);
            c._drainRunRequests = () => c.log.push(['drain']);
            c._setupProjectSync = () => {{
                c._teardownProjectSync();
                if (!c._projectId() || !c._workflowTabId) return;
                c.log.push(['connect', c._hostId(), c._editorSessionId]);
                c._syncConnection = {{ close: () => c.log.push(['close']) }};
                c._syncProjectId = c._projectId(); c._syncHostId = c._hostId(); c._syncSourceNodeId = c._sourceNodeId();
            }};
            tabs.onSettle(() => c._reconcileWorkflow());
            return c;
        }}
        const steps = (c) => c.log.splice(0).map((entry) => entry[0]);
"""


def _run(body: str) -> None:
    _run_gesture_node(SETUP + body, debug=False)


def test_an_editor_connects_on_screen_and_comes_back_as_a_new_one():
    _run("""
        const c = makeEditor();
        show(B);
        assert.equal(c._hostId(), '', 'another workflow came first: no id, nothing sent');
        assert.deepEqual(steps(c), []);
        show(A);
        const home = c._hostId(), session = c._editorSessionId;
        assert.ok(home);
        assert.deepEqual(steps(c), ['connect', 'refresh'], 'its card was read before it was hidden');
        show(A);
        assert.deepEqual(steps(c), [], 'the same workflow again changes nothing');

        show(B);
        assert.equal(c._hostId(), '');
        assert.notEqual(c._editorSessionId, session);
        assert.notEqual(c._mountedTabWindowName, 'tab-1');
        assert.deepEqual([c.state.activeOwner, c.state.lastOwnerSignature, c.state.strandedTabs, c.state.pendingTabHandoff],
            [null, '', [], null]);
        assert.deepEqual(steps(c), ['close', 'bridge']);
        const away = c._editorSessionId;

        show(A);
        assert.equal(c._hostId(), home);
        assert.deepEqual(c.log, [['connect', home, away], ['refresh', 1]]);
    """)


def test_a_changed_id_connects_once_under_the_new_one():
    """Save As gives the copy the original's id: the original reads its own."""
    _run("""
        const c = makeEditor();
        show(A);
        const before = c._hostId(), session = c._editorSessionId;
        steps(c);
        tabs.afterSaveAs(A, { path: 'copy', instanceId: 'copy' });
        show(A);
        assert.notEqual(c._hostId(), before);
        assert.deepEqual(steps(c), ['close', 'bridge', 'connect', 'refresh']);
        assert.notEqual(c._editorSessionId, session);
    """)


def test_an_unclear_workflow_changes_nothing():
    _run("""
        const c = makeEditor();
        show(A);
        const host = c._hostId();
        steps(c);
        // A failed load left this graph on screen, the active workflow owns another.
        tabs.close(); store.activeWorkflow = B; tabs.failed();
        assert.equal(c._hostId(), host);
        assert.deepEqual(steps(c), []);
        // No active workflow at all.
        tabs.close(); store.activeWorkflow = null; tabs.settle();
        assert.equal(c._hostId(), host);
        assert.deepEqual(steps(c), []);
    """)


def test_the_fullscreen_editor_closes_before_the_editor_disconnects():
    _run("""
        const c = makeEditor();
        show(A);
        steps(c);
        let close = null;
        c.fullscreenSession = { destroy() { c.log.push(['exit']); return new Promise((r) => { close = r; }); } };
        c.state.isFullscreenOpen = true;
        c._fullscreenClaim = { projectId: 'P', sessionId: c._editorSessionId, hostId: c._hostId(), sourceNodeId: 'n1' };
        const host = c._hostId(), session = c._editorSessionId;
        c._releaseGraphPreviewSuppression = () => {};
        c.syncStateFromWidgets = () => {};
        c.refreshSummary = async () => false;
        show(B);
        assert.equal(c._hostId(), host, 'still itself while the Exit saves');
        assert.deepEqual(steps(c), ['exit']);
        requests.length = 0;
        c.onFullscreenSessionDestroyed(c.fullscreenSession);
        await settle();
        assert.equal(c._hostId(), '');
        assert.deepEqual(steps(c), ['close', 'bridge']);
        assert.ok(requests.some((r) => r.includes('release')), requests.join());
        assert.notEqual(c._editorSessionId, session);
    """)


def test_an_editor_left_in_a_dropped_subgraph_stays_disconnected():
    """Up to frontend 1.52.7 a switch reuses the root graph and leaves such Editors
    alive: theirs must not take the next workflow's id."""
    _run("""
        const inner = graph({ id: 'sub', rootGraph: A.graph });
        A.graph.subgraphs.set('sub', inner);
        const c = makeEditor(inner);
        show(A);
        assert.ok(c._hostId());
        A.graph.subgraphs.clear();
        show({ ...B, graph: A.graph });
        assert.equal(c._hostId(), '');
        show({ ...B, graph: A.graph });
        assert.equal(c._hostId(), '');
    """)


def test_answers_to_the_old_connection_are_dropped():
    _run("""
        const c = makeEditor();
        show(A);
        steps(c);
        let answer = null;
        globalThis.fetch = (url) => new Promise((r) => { answer = (body) => r(new Response(JSON.stringify(body), { status: 200 })); requests.push(url); });
        c._widgetSeedAnswered = false;
        c._applyRemoteWidgetState = () => c.log.push(['applied']);
        c._seedWidgetState({ scene_id: 's' }, { seed: true });
        await settle();
        const answerSeed = answer;
        show(B); show(A);
        steps(c);
        answerSeed({ ok: true, kept: true, source_tag: 'old', state: { scene_id: 'old' } });
        await settle();
        assert.deepEqual(steps(c), []);
        assert.equal(c._editorSessionTag, '');
        assert.equal(c._widgetSeedAnswered, false, "the new connection's own seed answers it");

        // Off screen there is no key to write under.
        show(B);
        requests.length = 0;
        c._seedWidgetState({ scene_id: 's' }, { seed: true });
        await settle();
        assert.deepEqual(requests, []);
    """)


def test_a_late_fullscreen_claim_is_released_as_it_was_made():
    _run("""
        const c = makeEditor();
        show(A);
        c.state.activeOwner = null;
        const host = c._hostId(), session = c._editorSessionId;
        let claim = null;
        const bodies = [];
        globalThis.fetch = (url, init = {}) => {
            bodies.push([String(url), init.body || '']);
            if (/claim/.test(url)) return new Promise((r) => { claim = () => r(new Response(JSON.stringify({ ok: true, session_tag: 'late', owner: {} }), { status: 200 })); });
            return Promise.resolve(new Response('{}', { status: 200 }));
        };
        globalThis.document = { title: 'ComfyUI' };
        c.syncStateFromWidgets = () => {};
        c._rootEditorKey = () => '1';
        c._workflowId = () => 'w';
        const opening = c.openFullscreen();
        await settle();
        show(B); show(A);
        claim();
        await opening;
        await settle();
        assert.equal(c.fullscreenSession, null);
        assert.equal(alerts.length, 0);
        assert.notEqual(c._editorSessionTag, 'late');
        const released = bodies.filter(([url]) => /release/.test(url)).map(([, body]) => JSON.parse(body));
        assert.equal(released.length, 1);
        assert.equal(released[0].session_id, session);
        assert.equal(released[0].host_id, host);

        // Off screen, Open Editor does nothing.
        show(B);
        bodies.length = 0;
        await c.openFullscreen();
        assert.deepEqual(bodies, []);
    """)


def test_held_run_requests_go_on_when_the_same_workflow_settles():
    _run("""
        const c = makeEditor();
        show(A);
        steps(c);
        c._runRequestsHeld = true;
        show(A);
        assert.deepEqual(steps(c), ['drain']);
    """)


def test_a_destroyed_editor_is_never_asked():
    _run("""
        const c = makeEditor();
        show(A);
        steps(c);
        c._destroyed = true;
        show(B);
        assert.deepEqual(steps(c), []);
    """)


def test_leaving_before_the_socket_opened_is_told_after_the_last_heartbeat():
    _run("""
        const c = makeEditor();
        show(A);
        const host = c._hostId(), session = c._editorSessionId;
        const bodies = [];
        globalThis.fetch = async (url, init) => { bodies.push(JSON.parse(init.body)); return new Response('{}', { status: 200 }); };
        let beat;
        c._canvasHostBeat = new Promise((r) => { beat = r; });
        c._syncConnection = { close: () => false };
        show(B);
        await settle();
        assert.deepEqual(bodies, [], 'the heartbeat in flight would register it again');
        beat();
        await settle();
        assert.deepEqual(bodies, [{ host_id: host, source_node_id: 'n1', session_id: session, leaving: true }]);
        // An open socket says so itself.
        show(A);
        c._canvasHostBeat = Promise.resolve();
        c._canvasHostBeating = false;
        c._syncConnection = { close: () => true };
        show(B);
        await settle();
        assert.equal(bodies.length, 1);
        // Unless a heartbeat is still on its way, which would register the host again.
        show(A);
        c._canvasHostBeat = new Promise((r) => { beat = r; });
        c._canvasHostBeating = true;
        c._syncConnection = { close: () => true };
        show(B);
        beat();
        await settle();
        assert.equal(bodies.length, 2);
        // The same session connected again at once (a retry): it did not leave.
        show(A);
        c._canvasHostBeat = Promise.resolve();
        c._syncConnection = { close: () => false };
        c._setupProjectSync();
        await settle();
        assert.equal(bodies.length, 2);
    """)


def test_a_destroyed_editor_still_releases_its_fullscreen_session():
    """Up to frontend 1.60 a switch destroys the Editor while its fullscreen editor
    saves: the session it leaves behind showed *Owned by Workflow* on return."""
    _run("""
        const c = makeEditor();
        show(A);
        c._releaseGraphPreviewSuppression = () => {};
        c._fullscreenClaim = { projectId: 'P', sessionId: 's', hostId: 'h', sourceNodeId: 'n1' };
        const session = c.fullscreenSession = {};
        c._destroyed = true;
        requests.length = 0;
        c.onFullscreenSessionDestroyed(session);
        await settle();
        assert.equal(requests.filter((r) => /release/.test(r)).length, 1);
    """)


RUNS = f"""
        const runs = await import({(ROOT / 'web/js/run_registration.js').as_uri()!r});
        let posts = 0, build = async () => {{}};
        const api = {{ apiURL: (p) => p, queuePrompt: async () => {{ posts += 1; return {{ prompt_id: 'p' }}; }} }};
        app.graphToPrompt = async () => {{ await build(); return {{ output: {{ 3: {{ class_type: 'PreviewImage', inputs: {{}} }} }} }}; }};
        app.queuePrompt = async (n, count, targets) => api.queuePrompt(n, await app.graphToPrompt(), {{ partialExecutionTargets: targets }});
        runs.installRunRegistration({{ api, app, isOutputNode: () => true, warn: () => {{}},
            cutoff: () => ({{ seal: () => null, post: () => {{}} }}),
            fetchImpl: async () => new Response(JSON.stringify({{ branch: {{ ok: true }} }}), {{ status: 200 }}) }});
"""


def test_a_branch_run_of_a_hidden_editor_never_posts():
    """The controller's own wiring of the check (run_registration.js reads it)."""
    _run(RUNS + """
        const c = makeEditor();
        show(A);
        build = async () => { app.rootGraph = B.graph; };   // the switch, not settled yet
        assert.deepEqual(await c.runBranch('3'), { state: 'refused', code: 'run_workflow_changed' });
        assert.equal(posts, 0);
    """)


def test_choosing_a_project_connects_at_once():
    _run("""
        const c = makeEditor(A.graph, { project: '' });
        show(A);
        steps(c);
        Object.assign(c, { projectName: '', syncStateFromWidgets() {}, _invalidateModules() {}, _announceRenderWindowChanged() {},
            _setWidgetValue() {}, _projectId: () => 'P', _healProjectConstraints: async () => null, refreshSummary: async () => null });
        c.state._projectReadyQueue = [];
        void Promise.resolve(c.updateProject('C:/projects/P', 'P')).catch(() => {});
        assert.ok(steps(c).includes('connect'));
    """)


def test_a_claim_answered_before_the_switch_settled_is_released():
    _run("""
        const c = makeEditor();
        show(A);
        c._rootEditorKey = () => '1';
        c._workflowId = () => 'w';
        globalThis.document = { title: 'ComfyUI' };
        const urls = [];
        globalThis.fetch = async (url) => {
            urls.push(String(url));
            if (/claim/.test(url)) { tabs.close(); app.rootGraph = B.graph; }
            return new Response(JSON.stringify({ ok: true, owner: {} }), { status: 200 });
        };
        await assert.rejects(c._claimFullscreenSession());
        assert.equal(urls.filter((url) => /release/.test(url)).length, 1);
    """)


def test_a_handoff_answered_after_the_workflow_left_opens_nothing():
    _run("""
        const c = makeEditor();
        show(A);
        Object.assign(c, { fullscreenSession: { destroy() {} }, _ensureFullscreenSessionOwner: async () => {},
            _workflowId: () => 'w', _rootEditorKey: () => '1', _startOwnerPolling() {} });
        const real = globalThis.fetch;
        globalThis.fetch = async (url, init) => {
            if (/handoff$/.test(url)) { c.fullscreenSession = null; show(B); }
            return real(url, init);
        };
        await c.mountFullscreenInTab();
        assert.equal(c.state.pendingTabHandoff, null);
        assert.equal(tabWindow.closed, true);
        assert.equal(tabWindow.location.href, undefined);
        assert.equal(alerts.length, 0);
    """)


def test_the_first_owner_read_belongs_to_its_connection():
    _run("""
        const c = makeEditor();
        show(A);
        delete c._setupProjectSync;
        const owners = [];
        Object.assign(c, { getControlsHost: () => ({ subscribe: () => () => {}, getView: () => null, setMountedVisible() {}, isWriting: () => false }), _workflowId: () => 'w', _workflowInfo: () => ({}), _startCanvasHostHeartbeat() {},
            _startWidgetStateFallbackPolling() {}, _startOwnerPolling() {}, _closingWriteOwners: new Set(),
            _applyOwnerState: (_owner, why) => owners.push(why) });
        globalThis.document = { title: 'ComfyUI' };
        window.location = { href: 'http://x/' };
        globalThis.WebSocket = class { static OPEN = 1; send() {} close() {} };
        const answers = [];
        globalThis.fetch = (url) => new Promise((r) => {
            const reply = () => r(new Response('{"owner":null}', { status: 200 }));
            if (/\/session\/P(\?|$)/.test(url)) answers.push(reply); else reply();
        });
        c._setupProjectSync();
        await settle();
        show(B); show(A);
        await settle();
        assert.equal(answers.length, 2);
        answers[0]();
        await settle();
        assert.deepEqual(owners, []);
        answers[1]();
        await settle();
        assert.deepEqual(owners, ['initial']);
    """)


def test_an_open_socket_says_the_canvas_left_and_a_closed_one_reports_it_did_not():
    _run(f"""
        const {{ connectProjectSync }} = await import({(ROOT / 'web/js/cross_tab_sync.js').as_uri()!r});
        const sent = [];
        window.location = {{ href: 'http://x/' }};
        globalThis.WebSocket = class {{ static OPEN = 1; constructor() {{ this.readyState = state; }} send(t) {{ sent.push(JSON.parse(t).type); }} close() {{}} }};
        let state = 1;
        const told = connectProjectSync('P', {{}}, {{ role: 'canvas_host', hostId: 'h' }}).close();
        state = 0;
        const untold = connectProjectSync('P', {{}}, {{ role: 'canvas_host', hostId: 'h' }}).close();
        assert.deepEqual([told, untold, sent], [true, false, ['unregister_host']]);
    """)


def test_wiring_the_check_cannot_be_dropped():
    def method(source, start, end):
        source = source.replace("\r\n", "\n")
        return source[source.index(start):][:source[source.index(start):].index(end)]
    js = ROOT / "web" / "js"
    destroy = method((js / "editor_node_controller.js").read_text(encoding="utf-8"), "\n    destroy() {\n        if (this._destroyed) return;", "\n    }\n")
    assert "this._stopWorkflowChecks?.();" in destroy
    failed = method((js / "extension.js").read_text(encoding="utf-8"), "onGraphLoadError() {", "\n    },")
    assert "workflowTabIds().failed();" in failed
