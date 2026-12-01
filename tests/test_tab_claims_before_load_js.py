"""The mounted tab and the Sonder App tab claim their session before any project
read and before the editor module loads; a project that fails to load after the
claim gives the claim back (quick wins Phase 4, durable rule: a mounted or App tab
sends no project read before its claim).

`tab_entry.js` runs a page on import, so its source is loaded with every import
stubbed: static imports become stub bindings, dynamic `import()` goes through a
recorder, and `fetch` records every request. The stubbed editor reads the project
the way `EditorWidget.updateProject` does and reports a non-OK read through
`onProjectLoadFailed`, as the real one does (`_reportProjectLoadFailed`)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TAB = ROOT / "web" / "js" / "tab_entry.js"

PROJECT = "Proj A"
PROJECT_PATH = "/api/sonder-editor/project/Proj%20A"

HARNESS = r"""
const trace = [];
const scenario = SCENARIO;
const __statusNode = { textContent: "Loading editor..." };
const el = () => {
    const node = {
        style: { setProperty() {}, cssText: "" }, classList: { add() {}, remove() {} },
        children: [], textContent: "", removed: false,
        append(...c) { this.children.push(...c); }, appendChild(c) { this.children.push(c); return c; },
        prepend(...c) { this.children.unshift(...c); }, replaceChildren() { this.children = []; },
        addEventListener() {}, remove() { this.removed = true; },
    };
    return node;
};
const bodyClasses = new Set();
globalThis.document = {
    documentElement: el(),
    body: Object.assign(el(), { classList: { add: c => bodyClasses.add(c), remove: c => bodyClasses.delete(c) } }),
    createElement: el,
    querySelector: () => null,
    getElementById: id => (id === "status" ? __statusNode : null),
    addEventListener() {},
    visibilityState: "visible",
};
const qs = scenario.mode === "sdk" ? "?mode=sdk&session=sdk-1" : "?handoff=tok&host_id=h1&source_node_id=n1&session_name=w1";
globalThis.window = globalThis;
window.location = { search: qs, pathname: "/sonder-editor/tab/Proj%20A", href: "", replace() {}, assign() {}, reload() {} };
window.name = "";
const listeners = {};
window.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };
window.removeEventListener = (type, fn) => { listeners[type] = (listeners[type] || []).filter(f => f !== fn); };
const firePageHide = () => { trace.push("pagehide"); for (const fn of [...(listeners.pagehide || [])]) fn({ persisted: false }); };
window.localStorage = { getItem: () => null };
window.sessionStorage = { getItem: () => null, setItem() {} };
window.comfyAPI = { api: { api: { apiURL: p => "/api" + p } } };
globalThis.Blob = class { constructor(parts) { this.text = parts.join(""); } };
const sendBeacon = (url, blob) => { trace.push(`beacon ${url} ${blob.text}`); return true; };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { sendBeacon, clipboard: { writeText: async () => {} } } });

const reply = (status, body = {}) => ({ ok: status >= 200 && status < 300, status, json: async () => body, clone() { return this; } });
globalThis.fetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    trace.push(`fetch ${method} ${url}`);
    if (url === "PROJECT_PATH" && method === "GET") {
        if (scenario.projectStatus === 0) throw new TypeError("Failed to fetch");
        return reply(scenario.projectStatus, { project_id: "Proj A", modified_at: "v1" });
    }
    if (/\/sdk\/session\/sdk-1\/state$/.test(url)) return reply(200, { project: "Proj A", template_id: "t1", template_name: "T", values: {} });
    return reply(200, {});
};

// A generic stub: any property is a function returning another stub; strings and
// numbers come out empty.
const generic = () => new Proxy(function () {}, {
    get: (target, key) => {
        if (key === "then") return undefined;
        if (key === Symbol.toPrimitive || key === "toString") return () => "";
        if (!(key in target)) target[key] = () => generic();
        return target[key];
    },
    apply: () => generic(),
});
const displacement = () => { const fn = () => {}; fn.isDisplaced = () => false; return fn; };
const named = {
    createPageDisplacement: displacement,
    mountedRefusalText: () => "Refused by owner",
    mountedSecret: () => "secret",
    storedMountedSecret: () => "",
    // Presence replies reach the Controls host: none may after a failed load.
    createMountedControlsHost: () => { const h = generic(); h.presence = () => trace.push("controls:presence"); return h; },
    newSessionId: prefix => `${prefix}-1`,
    heartbeatAction: () => "own",
    ownerChangeAction: () => "own",
};
const __stub = name => named[name] || generic();

class EditorWidget {
    constructor(node, options) { this.options = options; trace.push("editor:construct"); }
    updateProject(projectId) {
        trace.push("editor:updateProject");
        // EditorWidget._fetchProjectSettings: the editor's own first read.
        fetch(`/api/sonder-editor/project/${encodeURIComponent(projectId)}`).then(resp => {
            if (!resp.ok) this.options.onProjectLoadFailed?.(resp.status);
        }, () => this.options.onProjectLoadFailed?.(0));
    }
    destroy() { trace.push("editor:destroy"); }
    applyWidgetState() {} setViewsHost() {} _enterFullscreen() {} replaceControlsHost() {} refresh() {}
    flushControlsPanel() { return true; } _drainProjectMutations() { return Promise.resolve(); }
}

const session = {
    claimEditorSession: async (projectId, sessionId, mode) => {
        trace.push(`claim ${mode} ${projectId}`);
        return scenario.claimOk ? { ok: true, session_tag: "tag", owner: { status: "active" } } : { ok: false, owner: { host_mode: "tab" } };
    },
    releaseEditorSession: async (projectId, sessionId, force, hostId, sourceNodeId) => {
        trace.push(`release ${projectId} ${hostId} force=${force} source=${sourceNodeId}`);
        return { ok: true };
    },
    // Answers after the project read: a reply still in flight when the load fails
    // must not change the page (it would clear the failure message).
    heartbeatEditorSession: () => new Promise(r => setTimeout(() => r({ ok: true, owner: { status: "active" } }), 20)),
    // The first read is the page's values; later ones are presence polls, answered
    // after the project read (as the heartbeat is).
    getEditorWidgetState: async () => {
        if (!trace.includes("widget_state")) {
            trace.push("widget_state");
            const ok = scenario.widgetStateOk !== false;
            return { http_ok: ok, status: ok ? 200 : 404, values: {}, canvas_host_connected: true };
        }
        trace.push("presence_read");
        await new Promise(r => setTimeout(r, 20));
        return { http_ok: true, status: 200, values: {}, canvas_host_connected: true };
    },
};
const modules = {
    "./api_client.js": { installProjectVersionFetchPatch: () => trace.push("fetch_patch"), getWriteLedger: () => generic(), sameProject: () => true },
    "./editor_session_client.js": session,
    "./editor_widget.js": { EditorWidget },
    "./cross_tab_sync.js": { connectProjectSync: () => ({ close: () => trace.push("sync:close") }) },
    "./keyboard_ownership.js": { register: () => () => {}, PRIORITY: { OVERLAY: 1, EDITOR: 1 } },
    "./project_update_gate.js": { createProjectUpdateGate: () => ({ receive() {}, cancel() {}, reclassify() {} }) },
    "./sdk_host.js": {
        readSdkSecret: () => "secret", forgetSdkSecret: () => trace.push("forget_secret"), SDK_SECRET_HEADER: "X-S",
        writeSdkExitFlag() {},
        SdkWidgetHost: class {
            constructor(o) { Object.assign(this, o); this.values = {}; this.status = { runs: [] }; this.ownerState = "active"; }
            onWorkflowChanged() {} getControlsHost() { return generic(); } refreshStatus() {} refreshRunFeedback() {}
            flushValues() {} drainSaves() {} hasUnsavedValues() { return false; } applyStatus() {} applyRunProgress() {}
            destroy() { trace.push("sdk_host:destroy"); } runBranch() {} setOwnerState(s) { this.ownerState = s; }
        },
        createSdkOwnership: () => ({ start() {}, stop() { trace.push("ownership:stop"); }, handleSessionChanged() {}, handleOwnershipLost() {} }),
    },
};
const __dynImport = async path => {
    trace.push(`import ${path}`);
    // The tab closed while the editor module was still loading.
    if (path === "./editor_widget.js" && scenario.leaveDuringImport) firePageHide();
    if (path === "./editor_widget.js" && scenario.importFails) throw new Error("import failed");
    return modules[path] || generic();
};
"""

RUN = r"""
await main();
for (let i = 0; i < 30; i++) await new Promise(r => setImmediate(r));
await new Promise(r => setTimeout(r, 60));
if (scenario.leaveAfterReady) firePageHide();
console.log(JSON.stringify({ trace, status: __statusNode.textContent, ready: bodyClasses.has("ready") }));
process.exit(0);
"""


def _module_source() -> str:
    source = TAB.read_text(encoding="utf-8").replace("\r\n", "\n")
    lines = []
    for line in source.split("\n"):
        match = re.match(r'^import \{([^}]*)\} from "[^"]+";$', line)
        if match:
            for name in (part.strip() for part in match.group(1).split(",")):
                if name:
                    local = name.split(" as ")[-1].strip()
                    lines.append(f'const {local} = __stub("{local}");')
            continue
        lines.append(line)
    body = "\n".join(lines)
    body = re.sub(r'\bimport\(("\./[^"]+")\)', r"__dynImport(\1)", body)
    # The page starts itself; the harness starts it after the stubs are in place.
    tail = "main().catch((err) => {"
    assert body.count(tail) == 1
    return body[:body.index(tail)]


def _run(tmp_path, scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for the tab startup tests")
    script = (HARNESS.replace("SCENARIO", json.dumps(scenario)).replace("PROJECT_PATH", PROJECT_PATH)
              + _module_source() + RUN)
    path = tmp_path / f"tab_{abs(hash(json.dumps(scenario, sort_keys=True)))}.mjs"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _index(trace, prefix):
    return next((i for i, item in enumerate(trace) if item.startswith(prefix)), None)


PROJECT_READ = f"fetch GET {PROJECT_PATH}"


def test_the_editor_reports_only_a_failed_first_read_once():
    """`EditorWidget._fetchProjectSettings` on the real prototype: a non-OK first read
    reaches `onProjectLoadFailed` once; a failure after a good read, a read for a
    project the editor left, and an editor without the option report nothing."""
    from test_project_mutation_queue import _run_gesture_node

    _run_gesture_node("""
        const statuses = [];
        let answer = 404;
        let reads = 0;
        globalThis.fetch = async () => {
            reads += 1;
            if (answer === 0) throw new TypeError('Failed to fetch');
            return new Response('{"fps": 30}', { status: answer });
        };
        // Retry waits are recorded and run by hand.
        const timers = [];
        globalThis.setTimeout = (fn, ms) => { const t = { fn, ms, cleared: false }; timers.push(t); return t; };
        globalThis.clearTimeout = (t) => { if (t) t.cleared = true; };
        const runTimer = async () => {
            const t = timers.find((x) => !x.cleared && !x.ran);
            t.ran = true;
            t.fn();
            for (let i = 0; i < 10; i++) await Promise.resolve();
            await new Promise((r) => setImmediate(r));
            return t.ms;
        };
        const pending = () => timers.filter((x) => !x.cleared && !x.ran);
        const w = makeWidget();
        Object.assign(w, { projectDir: 'P', _destroyed: false, _projectLoadSettledFor: '',
            _projectLoadRetry: { projectDir: '', count: 0, timer: null },
            _hasPendingProjectMutations: () => false, onProjectLoadFailed: (s) => statuses.push(s),
            // What a good read does after its fields: stubbed.
            _syncSettingsPanelControls() {}, _maybeHealFrameConstraint: async () => {},
            _maybeHealDimensionConstraint: async () => {}, _maybeHealAudioConstraint: async () => {},
            _syncSceneResolutionControls() {}, _updateViewportHeader() {}, _resizeViewportCanvas() {} });

        // A missing project (4xx): told at once, once per project, never retried.
        await w._fetchProjectSettings();
        await w._fetchProjectSettings();
        assert.deepEqual(statuses, [404], 'once per project');
        assert.equal(pending().length, 0, 'a 4xx is not read again');

        // A server error: read again twice (1 s, then 2 s), then told.
        w.projectDir = 'Q';
        answer = 503;
        reads = 0;
        await w._fetchProjectSettings();
        assert.deepEqual(statuses, [404]);
        // A concurrent failing read while a retry waits adds no second retry.
        await w._fetchProjectSettings();
        assert.equal(pending().length, 1);
        assert.equal(await runTimer(), 1000);
        assert.deepEqual(statuses, [404]);
        assert.equal(await runTimer(), 2000);
        assert.deepEqual(statuses, [404, 503], 'told after the retries');
        assert.equal(reads, 4);
        assert.equal(pending().length, 0);

        // No answer at all (status 0) is retried too; a retry that reads the project
        // settles it, and a later failure is the editor's to ride out.
        w.projectDir = 'R';
        answer = 0;
        await w._fetchProjectSettings();
        assert.deepEqual(statuses, [404, 503]);
        answer = 200;
        await runTimer();
        assert.equal(w._projectLoadSettledFor, 'R');
        assert.equal(w.fps, 30, 'the retry read the project');
        answer = 500;
        await w._fetchProjectSettings();
        assert.deepEqual(statuses, [404, 503]);
        assert.equal(pending().length, 0);

        // A good first read, then a server error: nothing told, nothing retried.
        w.projectDir = 'T';
        answer = 200;
        await w._fetchProjectSettings();
        assert.equal(w._projectLoadSettledFor, 'T');
        answer = 500;
        await w._fetchProjectSettings();
        assert.deepEqual(statuses, [404, 503]);
        assert.equal(pending().length, 0);

        // A good answer settles the project before its body is parsed (seconds on a
        // large project): a read failing meanwhile is not a first failure.
        w.projectDir = 'W';
        let releaseBody;
        const body = new Promise((r) => { releaseBody = r; });
        const realFetch = globalThis.fetch;
        let calls = 0;
        globalThis.fetch = async () => {
            calls += 1;
            if (calls === 1) return { ok: true, status: 200, json: () => body };
            return new Response('{}', { status: 500 });
        };
        const slow = w._fetchProjectSettings();
        for (let i = 0; i < 5; i++) await Promise.resolve();
        await w._fetchProjectSettings();
        assert.equal(pending().length, 0, 'no retry for a read beside a good one');
        releaseBody({ fps: 24 });
        await slow;
        assert.deepEqual(statuses, [404, 503]);
        globalThis.fetch = realFetch;

        // No answer, retries exhausted: told with status 0.
        w.projectDir = 'U';
        answer = 0;
        await w._fetchProjectSettings();
        await runTimer();
        await runTimer();
        assert.deepEqual(statuses, [404, 503, 0]);

        // A retry waiting when the editor is destroyed is cleared.
        w.projectDir = 'V';
        answer = 503;
        await w._fetchProjectSettings();
        assert.equal(pending().length, 1);
        w._destroyed = true;
        const before = reads;
        await runTimer();
        assert.equal(reads, before, 'a destroyed editor reads nothing');

        // Fullscreen and the canvas pass no option: nothing to call, nothing retried.
        const plain = makeWidget();
        Object.assign(plain, { projectDir: 'S', _destroyed: false, _projectLoadSettledFor: '',
            _projectLoadRetry: { projectDir: '', count: 0, timer: null },
            _hasPendingProjectMutations: () => false, onProjectLoadFailed: null });
        await plain._fetchProjectSettings();
        assert.equal(plain._projectLoadSettledFor, '');
        assert.equal(pending().length, 0);
    """, debug=False)


@pytest.mark.parametrize("mode", ["", "sdk"])
def test_the_claim_goes_before_any_project_read_and_before_the_editor_import(tmp_path, mode):
    out = _run(tmp_path, {"mode": mode, "claimOk": True, "projectStatus": 200})
    trace = out["trace"]
    claim = _index(trace, "claim ")
    assert claim is not None, trace
    reads = [i for i, item in enumerate(trace) if item == PROJECT_READ]
    assert reads and min(reads) > claim, trace
    assert _index(trace, "import ./editor_widget.js") > claim, trace
    # The version map is learned from responses: the patch is in before the claim.
    assert _index(trace, "fetch_patch") < claim
    # One project read, the editor's own.
    assert len(reads) == 1
    assert out["ready"] is True and "failed" not in out["status"]
    assert not any(item.startswith(("release ", "beacon ")) for item in trace)
    if not mode:
        # The values are read after the claim: a reclaim is what restores them.
        assert _index(trace, "widget_state") > claim, trace


@pytest.mark.parametrize("mode", ["", "sdk"])
def test_a_refused_claim_reads_no_project_and_loads_no_editor(tmp_path, mode):
    out = _run(tmp_path, {"mode": mode, "claimOk": False, "projectStatus": 200})
    trace = out["trace"]
    assert _index(trace, "claim ") is not None
    assert PROJECT_READ not in trace
    assert _index(trace, "import ./editor_widget.js") is None
    assert "editor:construct" not in trace


# How each page gives its claim back: never forced (a forced release would drop
# the mounted tab's reclaim), under the page's own host and source node.
RELEASE = {"": "release Proj A h1 force=false source=n1", "sdk": "release Proj A sdk-1 force=false source="}
BEACON = {
    "": 'beacon /api/sonder-editor/session/Proj%20A/release {"host_id":"h1","source_node_id":"n1","session_id":"tab-1"}',
    "sdk": 'beacon /api/sonder-editor/session/Proj%20A/release {"host_id":"sdk-1","source_node_id":"","session_id":"tab-1"}',
}


@pytest.mark.parametrize("mode", ["", "sdk"])
def test_a_project_that_fails_to_load_after_the_claim_gives_the_claim_back(tmp_path, mode):
    out = _run(tmp_path, {"mode": mode, "claimOk": True, "projectStatus": 404, "leaveAfterReady": True})
    trace = out["trace"]
    read = trace.index(PROJECT_READ)
    release = trace.index(RELEASE[mode])
    assert release > read and _index(trace, "claim ") < read
    assert trace.count(RELEASE[mode]) == 1
    assert "editor:destroy" in trace[read:]
    assert out["status"] == "Project load failed (404)."
    assert out["ready"] is False
    # Closing the page afterwards sends nothing more: the claim is already back.
    assert not any(item.startswith("beacon ") for item in trace), trace
    if mode == "sdk":
        # The session stays: the secret is kept, so the Launcher can open it again.
        assert "forget_secret" not in trace and "ownership:stop" in trace and "sdk_host:destroy" in trace
    else:
        assert "sync:close" in trace
        # A presence reply landing after the failure changes nothing on the page.
        assert "presence_read" in trace
        assert "controls:presence" not in trace[trace.index("editor:destroy"):], trace


def test_a_project_read_with_no_answer_says_so(tmp_path):
    out = _run(tmp_path, {"mode": "", "claimOk": True, "projectStatus": 0})
    assert out["status"] == "Project load failed (the server did not answer)."
    assert RELEASE[""] in out["trace"]


@pytest.mark.parametrize("mode", ["", "sdk"])
def test_a_tab_closed_while_the_editor_loads_gives_its_claim_back(tmp_path, mode):
    """From the claim until the page's own handler exists, leaving still releases."""
    out = _run(tmp_path, {"mode": mode, "claimOk": True, "projectStatus": 200, "leaveDuringImport": True})
    trace = out["trace"]
    hide = trace.index("pagehide")
    assert _index(trace, "claim ") < hide < trace.index("editor:construct")
    assert trace[hide + 1] == BEACON[mode], trace
    assert [item for item in trace if item.startswith("beacon ")] == [BEACON[mode]]


@pytest.mark.parametrize("mode", ["", "sdk"])
def test_once_the_page_is_up_its_own_pagehide_releases_once(tmp_path, mode):
    out = _run(tmp_path, {"mode": mode, "claimOk": True, "projectStatus": 200, "leaveAfterReady": True})
    assert [item for item in out["trace"] if item.startswith("beacon ")] == [BEACON[mode]], out["trace"]


@pytest.mark.parametrize("mode", ["", "sdk"])
def test_an_editor_that_cannot_load_gives_the_claim_back_once(tmp_path, mode):
    out = _run(tmp_path, {"mode": mode, "claimOk": True, "projectStatus": 200, "importFails": True,
                          "leaveAfterReady": True})
    trace = out["trace"]
    assert trace.count(RELEASE[mode]) == 1
    assert out["status"] == "The editor could not load. Reload this tab to try again."
    assert "editor:construct" not in trace and PROJECT_READ not in trace
    assert not any(item.startswith("beacon ") for item in trace), trace


def test_unreadable_values_give_the_claim_back_instead_of_starting_on_defaults(tmp_path):
    out = _run(tmp_path, {"mode": "", "claimOk": True, "projectStatus": 200, "widgetStateOk": False})
    trace = out["trace"]
    assert RELEASE[""] in trace
    assert "editor:construct" not in trace
    assert out["status"] == "The editor could not load. Reload this tab to try again."
