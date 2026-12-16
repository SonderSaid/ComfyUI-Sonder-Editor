"""One host key per workflow tab per page (Run cutoff Phase 1b.1, bug B):
`workflow_tab_id.js` ids, its settle gate, the duplicated-tab probe and the store
hooks, on injected storage, store, channel and timers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

SCRIPT = r"""
const m = await import(MODULE_URL);
const out = {};
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };

const memoryStorage = (seed = {}) => {
    const map = new Map(Object.entries(seed));
    return { getItem: k => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)),
             removeItem: k => map.delete(k), dump: () => Object.fromEntries(map) };
};
let counter = 0;
const mint = () => `id${++counter}`;
const workflow = (path, instanceId) => ({ path, instanceId });

// Two workflows from the same JSON get two ids; one object keeps its id.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const a = workflow("workflows/a.json", "inst-a");
    const b = workflow("workflows/b.json", "inst-b");
    store.openWorkflows = [a, b];
    const storage = memoryStorage();
    const ids = m.createWorkflowTabIds({ storage, mint, workflowStore: () => store });
    const idA = ids.idFor(a), idB = ids.idFor(b);
    out.distinct = { differ: idA !== idB, stable: ids.idFor(a) === idA, open: ids.openTabIds(),
        map: JSON.parse(storage.getItem(m.WORKFLOW_TAB_MAP_STORAGE_KEY)), fallback: ids.idFor(null) };

    // A reload of the same browser tab: new objects, ids restored by path.
    const again = m.createWorkflowTabIds({ storage, mint, workflowStore: () => store });
    const a2 = workflow("workflows/a.json", "inst-a2");
    const b2 = workflow("workflows/b.json", "inst-b2");
    store.openWorkflows = [a2, b2];
    out.reload = { a: again.idFor(a2) === idA, b: again.idFor(b2) === idB,
        page: again.canvasInstanceId() === ids.canvasInstanceId() };

    // A stored id already in use on this page is never given to a second workflow.
    const third = m.createWorkflowTabIds({ storage, mint, workflowStore: () => store });
    const first = third.idFor(workflow("workflows/a.json", "x1"));
    const second = third.idFor(workflow("workflows/a.json", "x2"));
    out.in_use = { first: first === idA, second_differs: second !== first };
}

// The settle gate: an Editor asks at every settle, and a load in between is closed.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store });
    ids.start();
    const log = [];
    ids.onSettle(() => { throw new Error("one Editor's failure"); });
    const stop = ids.onSettle(() => log.push(ids.settledWorkflow()?.path));
    const warn = console.warn; let warned = 0; console.warn = () => { warned++; };
    ids.close();
    store.activeWorkflow = workflow("workflows/x.json", "ix");
    ids.settleIfIdle();  // setup during a running load: the load's hook settles it
    ids.opened();        // the store's own action, inside the same load
    const whileLoading = [...log];
    ids.settle();
    const first = [log.length, ids.isSettled()];
    ids.close();
    const closedAgain = ids.isSettled();
    store.activeWorkflow = workflow("workflows/y.json", "iy");
    ids.settle();
    stop();
    ids.close(); ids.settle();
    console.warn = warn;
    out.gate = { whileLoading, first, closedAgain, log, warned };

    // Setup's fallback: a load that ran before the hooks were registered.
    const late = m.createWorkflowTabIds({ storage: memoryStorage(), mint,
        workflowStore: () => ({ activeWorkflow: workflow("workflows/y.json", "iy"), openWorkflows: [] }) });
    late.start();
    const before = late.isSettled();
    late.settleIfIdle();
    out.gate_setup = { before, after: late.isSettled() };
}

// Without load hooks (frontend 1.53.4 and older): a configure closes the gate and the
// store's action opens it, for every workflow, with that workflow.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store });
    ids.start();
    const log = [];
    ids.onSettle(() => log.push(ids.shownId(null) && ids.settledWorkflow().path));
    for (const path of ["a", "b"]) {
        ids.configuring();
        log.push(ids.isSettled());
        store.activeWorkflow = workflow(path);
        ids.opened();
    }
    // An API-format import on 1.53.6: no load hook, the store's action ends it.
    ids.close(); ids.settle();
    store.activeWorkflow = workflow("api");
    ids.opened();
    // Once load hooks were seen, a configure on its own closes nothing (a background Undo).
    ids.configuring();
    out.no_hooks = { log, open: ids.isSettled() };
}

// Overlapping loads: only the last to end opens the gate, and a replaced load
// reported twice (1.57.4) never leaves the count below zero.
{
    const store = { openWorkflows: [], activeWorkflow: workflow("a", "a") };
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store });
    ids.start();
    let settles = 0;
    ids.onSettle(() => { settles++; });
    ids.close(); ids.close();
    ids.settle();
    const afterFirst = [settles, ids.isSettled()];
    ids.failed();
    const afterBoth = [settles, ids.isSettled()];
    ids.failed(); ids.failed();
    ids.close();
    out.overlap = { afterFirst, afterBoth, closed: !ids.isSettled() };
}

// Which workflow is on screen can be unclear: none active, or a load that did not
// finish left a graph the active workflow doesn't own.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store });
    ids.start();
    const graph = {}, other = {};
    ids.close(); ids.settle();
    const none = ids.shownId(graph);
    store.activeWorkflow = { path: "a", instanceId: "a", graph };
    ids.close(); ids.failed();
    const foreign = ids.shownId(other), own = ids.shownId(graph);
    ids.close(); ids.settle();
    out.unclear = { none, foreign, own: !!own, finished: ids.shownId(other) === own };
    const storeless = m.createWorkflowTabIds({ storage: memoryStorage(), mint });
    storeless.start(); storeless.close(); storeless.settle();
    out.unclear.storeless = storeless.shownId(graph);
}

// A load that never reports its end is over after the fallback; a newer load's own
// timer is the one that counts, and a load that settled is not reopened by its timer.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const timers = [];
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store,
        setTimer: (fn, ms) => timers.push({ fn, ms }) });
    ids.start();
    let path = "";
    ids.onSettle(() => { path = ids.settledWorkflow()?.path; });
    ids.close();
    const first = timers.length;
    ids.close();
    store.activeWorkflow = workflow("workflows/z.json", "iz");
    timers[0].fn();
    const staleTimer = ids.isSettled();
    timers[1].fn();
    const fallback = ids.isSettled();
    ids.close();
    ids.settle();
    ids.close();
    timers[2].fn();
    const reclosed = ids.isSettled();
    out.fallback = { first, ms: timers[0].ms, staleTimer, fallback, path, reclosed };
}

// The duplicated-tab probe, on a shared fake channel and a manual timer.
{
    const listeners = new Set();
    const createChannel = () => {
        const channel = { onmessage: null, postMessage(data) {
            for (const other of listeners) if (other !== channel) queueMicrotask(() => other.onmessage?.({ data }));
        } };
        listeners.add(channel);
        return channel;
    };
    const timers = [];
    const setTimer = (fn) => timers.push(fn);
    const flushTimers = () => { while (timers.length) timers.shift()(); };
    const store = () => ({ activeWorkflow: workflow("workflows/a.json", "w"), openWorkflows: [] });

    // The original page: a fresh id, no probe to wait for.
    const originalStorage = memoryStorage();
    const original = m.createWorkflowTabIds({ storage: originalStorage, mint, workflowStore: store, createChannel, setTimer });
    original.start();
    original.settle();
    const originalId = original.canvasInstanceId();

    // A duplicated browser tab copies sessionStorage: it asks, hears "taken", re-mints.
    const copyStorage = memoryStorage(originalStorage.dump());
    const copy = m.createWorkflowTabIds({ storage: copyStorage, mint, workflowStore: store, createChannel, setTimer });
    copy.start();
    copy.settle();
    const waiting = copy.isSettled();
    let copySettled = false;
    copy.onSettle(() => { copySettled = true; });
    await settle();
    flushTimers();
    await settle();
    out.duplicate = { originalKept: original.canvasInstanceId() === originalId,
        reminted: copy.canvasInstanceId() !== originalId,
        stored: copyStorage.getItem(m.CANVAS_INSTANCE_STORAGE_KEY) === copy.canvasInstanceId(),
        mapCleared: !copyStorage.getItem(m.WORKFLOW_TAB_MAP_STORAGE_KEY) || copyStorage.getItem(m.WORKFLOW_TAB_MAP_STORAGE_KEY) === "{}"
            || !Object.values(JSON.parse(copyStorage.getItem(m.WORKFLOW_TAB_MAP_STORAGE_KEY))).includes(original.idFor(store().activeWorkflow)),
        waiting, copySettled };

    // A reload: the original page is gone, nobody answers, the id stays.
    listeners.clear();
    const reloadStorage = memoryStorage({ [m.CANVAS_INSTANCE_STORAGE_KEY]: "kept-id" });
    const reloaded = m.createWorkflowTabIds({ storage: reloadStorage, mint, workflowStore: store, createChannel, setTimer });
    reloaded.start();
    reloaded.settle();
    await settle();
    flushTimers();
    await settle();
    out.reloaded = { id: reloaded.canvasInstanceId(), settled: reloaded.isSettled() };
}

// Save As of a saved workflow opens a copy: the copy takes the id, the original a new one.
{
    const original = workflow("workflows/a.json", "o");
    const copyWf = workflow("workflows/a-copy.json", "c");
    const store = { openWorkflows: [original, copyWf], activeWorkflow: copyWf };
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store });
    const before = ids.idFor(original);
    ids.afterSaveAs(original, copyWf);
    out.save_as = { copy: ids.idFor(copyWf) === before, original: ids.idFor(original) !== before };
    // In place (a temporary workflow is renamed, same object): nothing moves.
    const temp = workflow("workflows/Unsaved Workflow.json", "t");
    const tid = ids.idFor(temp);
    ids.afterSaveAs(temp, temp);
    out.save_as_in_place = ids.idFor(temp) === tid;
}

// The store hooks: what each action tells the ids, keys read before it runs.
{
    const actions = [];
    const store = { openWorkflows: [], $onAction: fn => actions.push(fn) };
    const calls = [];
    const fake = { keyOf: w => w.path, opened: () => calls.push(["opened"]), afterSaveAs: (a, b) => calls.push(["saveAs", a.path, b]),
        renamed: (w, key) => calls.push(["renamed", w.path, key]), closed: (key, temporary) => calls.push(["closed", key, temporary]) };
    const installed = m.installWorkflowTabIdStoreHooks(fake, store);
    const w = { path: "w", isTemporary: true };
    const fire = (name, args, result, during = () => {}) => {
        const afters = [];
        actions[0]({ name, args, after: fn => afters.push(fn) });
        during();
        afters.forEach(fn => fn(result));
    };
    fire("openWorkflow", [w]);
    fire("renameWorkflow", [w, "new"], undefined, () => { w.path = "new"; });
    fire("saveAs", [w, "name"], "copy");
    fire("closeWorkflow", [w], undefined, () => { w.isTemporary = false; });
    out.hooks = { installed, calls, missing: m.installWorkflowTabIdStoreHooks(fake, {}) };
}

// No `instanceId` (before frontend 1.55): the id is keyed by path, so a rename moves
// it and the next unsaved workflow, or one after a closed unsaved one, gets its own.
{
    const live = { openWorkflows: [] };
    const storage = memoryStorage();
    const ids = m.createWorkflowTabIds({ storage, mint, workflowStore: () => live });
    const a = workflow("Unsaved Workflow.json");
    live.openWorkflows = [a];
    const idA = ids.idFor(a);
    a.path = "workflows/a.json";
    ids.renamed(a, "Unsaved Workflow.json");
    const next = workflow("Unsaved Workflow.json");
    live.openWorkflows = [a, next];
    const idNext = ids.idFor(next);
    live.openWorkflows = [a];
    ids.closed("Unsaved Workflow.json", true);
    const third = workflow("Unsaved Workflow.json");
    live.openWorkflows = [a, third];
    const idThird = ids.idFor(third);
    out.by_path = { kept: ids.idFor(a) === idA, distinct: new Set([idA, idNext, idThird]).size };

    // A saved workflow that closes keeps its id for the next time it opens here, and
    // leaves the reload map.
    live.openWorkflows = [third];
    ids.closed("workflows/a.json", false);
    out.closed = { reopened: ids.idFor(a) === idA, map: null };
    live.openWorkflows = [third];
    ids.rewriteMap();
    out.closed.map = Object.keys(JSON.parse(storage.getItem(m.WORKFLOW_TAB_MAP_STORAGE_KEY)));
}

// On screen: the shown root's own nodes, and Editors inside its live subgraphs only.
{
    const graph = (extra = {}) => ({ nodes: [], subgraphs: new Map(), getNodeById(id) { return this.nodes.find(n => n.id === id) ?? null; }, ...extra });
    const put = (g, id) => { const n = { id, graph: g }; g.nodes.push(n); return n; };
    const root = graph({ id: "root" }), other = graph({ id: "other" });
    const inner = graph({ id: "sub", rootGraph: root });
    root.subgraphs.set("sub", inner);
    const top = put(root, 1), nested = put(inner, 2), elsewhere = put(other, 1);
    const shown = [top, nested, elsewhere, { id: 9, graph: null }, null].map(n => m.isNodeShown(n, root));
    // Up to 1.52.7 a switch reuses the root and drops its subgraphs; the old Editor
    // in one lives on. Another workflow with the same subgraph id brings its own.
    root.subgraphs.clear();
    const abandoned = m.isNodeShown(nested, root);
    root.subgraphs.set("sub", graph({ id: "sub", rootGraph: root }));
    out.shown = { shown, abandoned, replaced: m.isNodeShown(nested, root) };
}

// Blocked storage never throws.
{
    const blocked = { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); },
                      removeItem() { throw new Error("blocked"); } };
    const ids = m.createWorkflowTabIds({ storage: blocked, mint, workflowStore: () => ({ openWorkflows: [] }) });
    out.blocked = { page: !!ids.canvasInstanceId(), id: !!ids.idFor(workflow("workflows/a.json", "a")) };
}

console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def results():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    header = f"const MODULE_URL={json.dumps((JS / 'workflow_tab_id.js').as_uri())};"
    run = subprocess.run([node, "--input-type=module", "-e", header + SCRIPT], capture_output=True,
                         text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_the_same_json_opened_twice_gets_two_ids(results):
    d = results["distinct"]
    assert d["differ"] is True and d["stable"] is True and len(d["open"]) == 2
    assert set(d["map"]) == {"workflows/a.json", "workflows/b.json"}
    assert d["fallback"] == "w"


def test_a_reload_restores_ids_by_path_and_never_twice(results):
    assert results["reload"] == {"a": True, "b": True, "page": True}
    assert results["in_use"] == {"first": True, "second_differs": True}


def test_editors_are_asked_at_every_settle(results):
    assert results["gate"] == {"whileLoading": [], "first": [1, True], "closedAgain": False,
                               "log": ["workflows/x.json", "workflows/y.json"], "warned": 3}
    assert results["gate_setup"] == {"before": False, "after": True}


def test_the_store_opens_the_gate_where_there_are_no_load_hooks(results):
    assert results["no_hooks"] == {"log": [False, "a", False, "b", "b", "api"], "open": True}


def test_overlapping_loads_open_the_gate_once_the_last_ends(results):
    assert results["overlap"] == {"afterFirst": [0, False], "afterBoth": [1, True], "closed": True}


def test_an_unclear_workflow_has_no_id(results):
    assert results["unclear"] == {"none": "", "foreign": "", "own": True, "finished": True, "storeless": "w"}


def test_an_editor_is_on_screen_only_in_the_shown_graph(results):
    assert results["shown"] == {"shown": [True, True, False, False, False], "abandoned": False, "replaced": False}


def test_a_load_without_a_closing_hook_opens_the_gate_after_the_fallback(results):
    assert results["fallback"] == {"first": 1, "ms": 15000, "staleTimer": False, "fallback": True,
                                   "path": "workflows/z.json", "reclosed": False}


def test_a_duplicated_tab_remints_and_a_reload_keeps_its_id(results):
    d = results["duplicate"]
    assert d["originalKept"] and d["reminted"] and d["stored"] and d["mapCleared"]
    assert d["waiting"] is False and d["copySettled"] is True
    assert results["reloaded"] == {"id": "kept-id", "settled": True}


def test_save_as_passes_the_id_to_the_copy(results):
    assert results["save_as"] == {"copy": True, "original": True}
    assert results["save_as_in_place"] is True


def test_the_store_hooks_tell_the_ids_with_the_old_key(results):
    hooks = results["hooks"]
    assert hooks["installed"] is True and hooks["missing"] is False
    assert hooks["calls"] == [["opened"], ["renamed", "new", "w"], ["saveAs", "new", "copy"], ["closed", "new", True]]


def test_a_path_used_again_never_brings_an_id_back(results):
    assert results["by_path"] == {"kept": True, "distinct": 3}
    assert results["closed"] == {"reopened": True, "map": ["Unsaved Workflow.json"]}


def test_blocked_storage_never_throws(results):
    assert results["blocked"] == {"page": True, "id": True}


def test_the_canvas_page_wires_the_hooks():
    ext = (JS / "extension.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "setWorkflowStoreSource(() => app.extensionManager?.workflow ?? null);" in ext
    for hook in ("beforeLoadGraph() {", "beforeConfigureGraph() {", "afterLoadGraph() {", "onGraphLoadError() {"):
        assert hook in ext, hook
    assert "installWorkflowTabIdStoreHooks(workflowTabIds(), app.extensionManager?.workflow);" in ext
    controller = (JS / "editor_node_controller.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "if (!this._workflowTabId) return \"\";" in controller
    assert "`${this._canvasInstanceId}:${this._workflowTabId}:${sourceNodeId}`" in controller
    assert "workflowTabIds().onSettle(() => this._reconcileWorkflow())" in controller
