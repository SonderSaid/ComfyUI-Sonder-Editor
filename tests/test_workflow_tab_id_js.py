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

// The settle gate: a controller created during a load waits for it to settle.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store });
    ids.start();
    const log = [];
    ids.close();
    ids.settled().then(w => log.push(["first", w?.path]));
    store.activeWorkflow = workflow("workflows/x.json", "ix");
    await settle();
    const whileLoading = [...log];
    ids.settleIfIdle();  // setup during a running load: the load's hook settles it
    await settle();
    const afterIdle = [...log];
    ids.settle();
    await settle();
    const afterSettle = [...log];
    ids.settled().then(w => log.push(["open", w?.path]));
    await settle();
    out.gate = { whileLoading, afterIdle, afterSettle, log, settled: ids.isSettled() };

    // Setup's fallback: a load that ran before the hooks were registered.
    const late = m.createWorkflowTabIds({ storage: memoryStorage(), mint,
        workflowStore: () => ({ activeWorkflow: workflow("workflows/y.json", "iy"), openWorkflows: [] }) });
    late.start();
    const before = late.isSettled();
    late.settleIfIdle();
    out.gate_setup = { before, after: late.isSettled() };
}

// A load that ends with no hook (another extension's hook threw) opens the gate
// after the fallback; a newer load's own timer is the one that counts.
{
    const store = { openWorkflows: [], activeWorkflow: null };
    const timers = [];
    const ids = m.createWorkflowTabIds({ storage: memoryStorage(), mint, workflowStore: () => store,
        setTimer: (fn, ms) => timers.push({ fn, ms }) });
    ids.start();
    ids.close();
    const first = timers.length;
    ids.close();
    store.activeWorkflow = workflow("workflows/z.json", "iz");
    timers[0].fn();
    const staleTimer = ids.isSettled();
    timers[1].fn();
    const fallback = ids.isSettled();
    let path = "";
    await ids.settled().then(w => { path = w?.path; });
    // A load that settled through its hook is not reopened by its old timer.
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
    copy.settled().then(() => { copySettled = true; });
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

// The store hooks: rename and close rewrite the map; Save As passes the id on.
{
    const actions = [];
    const store = { openWorkflows: [], $onAction: fn => actions.push(fn) };
    const calls = [];
    const fake = { rewriteMap: () => calls.push("rewrite"), afterSaveAs: (a, b) => calls.push(["saveAs", a, b]) };
    const installed = m.installWorkflowTabIdStoreHooks(fake, store);
    const fire = (name, args, result) => actions[0]({ name, args, after: fn => fn(result) });
    fire("renameWorkflow", ["w"]);
    fire("saveAs", ["orig", "name"], "copy");
    fire("closeWorkflow", ["w"]);
    fire("openWorkflow", ["w"]);
    out.hooks = { installed, calls, missing: m.installWorkflowTabIdStoreHooks(fake, {}) };

    // A closed workflow leaves the reload map.
    const a = workflow("workflows/a.json", "a"), b = workflow("workflows/b.json", "b");
    const live = { openWorkflows: [a, b] };
    const storage = memoryStorage();
    const ids = m.createWorkflowTabIds({ storage, mint, workflowStore: () => live });
    ids.idFor(a); ids.idFor(b);
    live.openWorkflows = [a];
    ids.rewriteMap();
    out.closed = Object.keys(JSON.parse(storage.getItem(m.WORKFLOW_TAB_MAP_STORAGE_KEY)));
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


def test_a_controller_waits_for_the_load_to_settle(results):
    gate = results["gate"]
    assert gate["whileLoading"] == [] and gate["afterIdle"] == []
    assert gate["afterSettle"] == [["first", "workflows/x.json"]]
    assert gate["log"][-1] == ["open", "workflows/x.json"] and gate["settled"] is True
    assert results["gate_setup"] == {"before": False, "after": True}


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


def test_the_store_hooks_keep_the_map_current(results):
    hooks = results["hooks"]
    assert hooks["installed"] is True and hooks["missing"] is False
    assert hooks["calls"] == ["rewrite", ["saveAs", "orig", "copy"], "rewrite"]
    assert results["closed"] == ["workflows/a.json"]


def test_blocked_storage_never_throws(results):
    assert results["blocked"] == {"page": True, "id": True}


def test_the_canvas_page_wires_the_hooks_and_the_controller_waits():
    ext = (JS / "extension.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "setWorkflowStoreSource(() => app.extensionManager?.workflow ?? null);" in ext
    for hook in ("beforeLoadGraph() {", "afterLoadGraph() {", "onGraphLoadError() {"):
        assert hook in ext, hook
    assert "installWorkflowTabIdStoreHooks(workflowTabIds(), app.extensionManager?.workflow);" in ext
    controller = (JS / "editor_node_controller.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "if (!this._workflowTabId) return \"\";" in controller
    assert "`${this._canvasInstanceId}:${this._workflowTabId}:${sourceNodeId}`" in controller
    assert "if (!(await this._whenWorkflowTabReady())) return;" in controller
