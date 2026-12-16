// One host key per workflow tab per page (Run cutoff Phase 1b.1, bug B).
//
// A mounted tab's host key is `<canvas page>:<workflow tab>:<node>`. ComfyUI gives
// no id that tells two open workflows apart: loading the same JSON twice opens two
// workflows with the same `rootGraph.id`. So each open workflow object gets a
// random id here, kept for the page's lifetime and across a reload of the same
// browser tab through a `{path: id}` map in sessionStorage.
//
// The settle gate: an Editor cannot read its workflow while a graph loads
// (`activeWorkflow` is set only afterwards). The gate closes when a load begins and
// opens when the last running one ends; every time it opens, each Editor checks
// again which workflow it sits in (`onSettle`), so a wrong answer never lasts. On a
// page's first settle the gate also waits for the duplicated-tab probe: a duplicated
// browser tab copies sessionStorage, page id included, and re-mints it.
//
// What begins and ends a load:
// - `beforeLoadGraph`, then `afterLoadGraph` or `onGraphLoadError` (a failed or
//   replaced load);
// - without those hooks (frontend 1.53.4 and older), `beforeConfigureGraph`, then
//   the workflow store's `openWorkflow`, which also ends an API-format import that
//   fires no load hook (until 1.54.1). This path can go once the oldest supported
//   frontend is 1.54.1;
// - a load that never reports its end is taken as over after LOAD_SETTLE_FALLBACK_MS,
//   so Editors never wait for good.
// Checked on frontends 1.45.20 to 1.61.21.
//
// DOM-free: storage, the workflow store, the channel and timers are injected.

export const CANVAS_INSTANCE_STORAGE_KEY = "sonder-editor-canvas-instance-id";
export const WORKFLOW_TAB_MAP_STORAGE_KEY = "sonder-editor-workflow-tab-ids";
export const CANVAS_PROBE_CHANNEL = "sonder-editor-canvas";
export const CANVAS_PROBE_MS = 150;
export const LOAD_SETTLE_FALLBACK_MS = 15000;

const FALLBACK_WORKFLOW_TAB_ID = "w";

function readMap(storage) {
    try {
        const parsed = JSON.parse(storage?.getItem(WORKFLOW_TAB_MAP_STORAGE_KEY) || "{}");
        return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
    } catch (_err) {
        return {};
    }
}

export function createWorkflowTabIds({
    storage = null,
    mint,
    workflowStore = () => null,
    createChannel = null,
    probeMs = CANVAS_PROBE_MS,
    loadFallbackMs = LOAD_SETTLE_FALLBACK_MS,
    setTimer = (fn, ms) => setTimeout(fn, ms),
} = {}) {
    // instanceId of a workflow object -> its tab id.
    const ids = new Map();
    let instanceId = "";
    let channel = null;
    let probe = null;          // the first settle's probe, a promise
    let gateOpen = false;
    let settledWorkflow = null;
    let certain = false;       // the settle came from a load that finished
    const listeners = new Set();
    let started = false;
    let hooked = false;        // this frontend fires `beforeLoadGraph`
    let running = 0;           // loads begun and not ended yet
    let loadGeneration = 0;    // which begun load a fallback timer belongs to

    const keyOf = workflow => (workflow && (workflow.instanceId || workflow.path)) || "";

    const openWorkflows = () => {
        const store = workflowStore();
        const list = store?.openWorkflows;
        return Array.isArray(list) ? list : [];
    };

    const storedInstance = () => {
        try { return storage?.getItem(CANVAS_INSTANCE_STORAGE_KEY) || ""; } catch (_err) { return ""; }
    };

    const writeInstance = (value) => {
        try { storage?.setItem(CANVAS_INSTANCE_STORAGE_KEY, value); } catch (_err) {}
    };

    const remint = () => {
        instanceId = mint();
        writeInstance(instanceId);
        ids.clear();
        try { storage?.removeItem(WORKFLOW_TAB_MAP_STORAGE_KEY); } catch (_err) {}
    };

    /** This page's id, read lazily: a duplicated tab re-mints it at its first settle. */
    const canvasInstanceId = () => {
        if (!instanceId) {
            instanceId = storedInstance();
            if (!instanceId) {
                instanceId = mint();
                writeInstance(instanceId);
            }
        }
        return instanceId;
    };

    /** The tab ids of every open workflow, kept for a reload of this browser tab. */
    const rewriteMap = () => {
        if (!storage) return;
        const stored = readMap(storage);
        const used = new Set(ids.values());
        const next = {};
        for (const workflow of openWorkflows()) {
            const path = workflow?.path;
            if (!path) continue;
            const id = ids.get(keyOf(workflow)) || (!used.has(stored[path]) ? stored[path] : "");
            if (id) next[path] = id;
        }
        try { storage.setItem(WORKFLOW_TAB_MAP_STORAGE_KEY, JSON.stringify(next)); } catch (_err) {}
    };

    /** The tab id of a workflow object, minted once, or restored by path after a reload. */
    const idFor = (workflow) => {
        const key = keyOf(workflow);
        if (!key) return FALLBACK_WORKFLOW_TAB_ID;
        let id = ids.get(key);
        if (id) return id;
        const restored = readMap(storage)[workflow.path];
        const inUse = new Set(ids.values());
        id = restored && !inUse.has(restored) ? restored : mint();
        ids.set(key, id);
        rewriteMap();
        return id;
    };

    /** Ids of the workflows open on this page, for the server's re-home rule. */
    const openTabIds = () => {
        const stored = readMap(storage);
        const out = [];
        for (const workflow of openWorkflows()) {
            const id = ids.get(keyOf(workflow)) || stored[workflow?.path];
            if (id && !out.includes(id)) out.push(id);
        }
        return out;
    };

    const release = () => {
        if (!gateOpen || (probe && !probe.done)) return;
        for (const listener of [...listeners]) {
            // One Editor's failure never keeps the others waiting.
            try { listener(); } catch (error) { console.warn("[Sonder] A workflow check failed:", error); }
        }
    };

    const begin = () => {
        gateOpen = false;
        running += 1;
        const generation = ++loadGeneration;
        setTimer(() => {
            if (running && generation === loadGeneration) open(false);
        }, loadFallbackMs);
    };

    const open = (finished) => {
        running = 0;
        settledWorkflow = workflowStore()?.activeWorkflow || null;
        certain = finished;
        gateOpen = true;
        rewriteMap();
        release();
    };

    // Loads can overlap until frontend 1.57: only the last one to end opens the gate.
    const end = (finished) => {
        running = Math.max(0, running - 1);
        if (!running) open(finished);
    };

    /**
     * Every page answers a probe for its own id, once its own probe is done; a page
     * that starts with an id already in sessionStorage (a reload, or a duplicated
     * browser tab, which copies sessionStorage) asks first, and re-mints the id if
     * a live page answers. A reload's original is gone, so nobody answers it.
     */
    const startProbe = () => {
        const asked = storedInstance();
        const state = { done: !asked };
        probe = state;
        if (createChannel) {
            try { channel = createChannel(CANVAS_PROBE_CHANNEL); } catch (_err) { channel = null; }
        }
        if (channel) {
            channel.onmessage = (event) => {
                const data = event?.data || {};
                if (data.type === "probe" && data.id && state.done && data.id === canvasInstanceId()) {
                    try { channel.postMessage({ type: "taken", id: data.id }); } catch (_err) {}
                } else if (data.type === "taken" && data.id === asked && !state.done) {
                    // A live page already uses this id: this one is its duplicate.
                    remint();
                }
            };
        }
        if (!asked || !channel) {
            state.done = true;
            return;
        }
        instanceId = asked;
        try { channel.postMessage({ type: "probe", id: asked }); } catch (_err) {}
        setTimer(() => {
            state.done = true;
            release();
        }, probeMs);
    };

    return {
        /** Called once, before any controller asks: starts the duplicated-tab probe. */
        start() {
            if (started) return;
            started = true;
            startProbe();
        },
        /** `beforeLoadGraph`: Editors created from here wait. */
        close() {
            hooked = true;
            begin();
        },
        /** `beforeConfigureGraph`, on a frontend without `beforeLoadGraph`. With it, a
         *  graph can also configure with no closing hook (a background Undo). */
        configuring() {
            if (!hooked) begin();
        },
        /** `afterLoadGraph`: the active workflow is the one on screen. */
        settle() {
            end(true);
        },
        /** `onGraphLoadError`: a failed or replaced load. */
        failed() {
            end(false);
        },
        /** The store opened a workflow. A running load's own hooks say when it ends. */
        opened() {
            if (!(hooked && running)) end(true);
        },
        isSettled: () => gateOpen && !(probe && !probe.done),
        /** Setup's fallback: a load that ran before the hooks were registered. Never
         *  while one is running, whose own end settles it. */
        settleIfIdle() {
            if (!running && !gateOpen && workflowStore()?.activeWorkflow) open(true);
        },
        /** Calls `listener` each time the gate opens. Returns its unsubscribe. */
        onSettle(listener) {
            listeners.add(listener);
            return () => listeners.delete(listener);
        },
        /** The workflow active when the gate opened. */
        settledWorkflow: () => settledWorkflow,
        /**
         * The tab id of the workflow on screen, or "" while ComfyUI can't say which
         * one that is: none is active yet, or a load that did not finish left a graph
         * the active workflow doesn't own (frontend 1.61 names the owner).
         */
        shownId(rootGraph) {
            if (!settledWorkflow) return workflowStore() ? "" : FALLBACK_WORKFLOW_TAB_ID;
            const owned = settledWorkflow.graph;
            if (!certain && owned && rootGraph && owned !== rootGraph) return "";
            return idFor(settledWorkflow);
        },
        keyOf,
        /** A rename: ids keyed by path (no `instanceId` before frontend 1.55) follow it. */
        renamed(workflow, oldKey) {
            const key = keyOf(workflow);
            const id = ids.get(oldKey);
            if (id && key && key !== oldKey) {
                ids.delete(oldKey);
                ids.set(key, id);
            }
            rewriteMap();
        },
        /** A closed unsaved workflow's path is used again by the next one. */
        closed(key, temporary) {
            if (temporary) ids.delete(key);
            rewriteMap();
        },
        /**
         * The store's `saveAs` opens a copy beside the original and loads it: the
         * copy takes the original's id, so a tab mounted from it follows the copy
         * (Save As as the user means it), and the original gets a new one.
         */
        afterSaveAs(original, copy) {
            const originalKey = keyOf(original);
            const copyKey = keyOf(copy);
            const id = ids.get(originalKey);
            if (!id || !copyKey || copyKey === originalKey) return;
            ids.set(copyKey, id);
            ids.set(originalKey, mint());
            rewriteMap();
        },
        rewriteMap,
        idFor,
        openTabIds,
        canvasInstanceId,
    };
}

let pageIds = null;
let pageStore = () => null;

/** The page's one instance (canvas page only); `extension.js` names the store. */
export function workflowTabIds() {
    if (!pageIds) {
        const storage = (() => { try { return globalThis.sessionStorage || null; } catch (_err) { return null; } })();
        pageIds = createWorkflowTabIds({
            storage,
            mint: () => {
                const values = new Uint8Array(8);
                globalThis.crypto.getRandomValues(values);
                return Array.from(values, value => value.toString(16).padStart(2, "0")).join("");
            },
            workflowStore: () => pageStore(),
            createChannel: typeof BroadcastChannel === "function" ? name => new BroadcastChannel(name) : null,
        });
    }
    return pageIds;
}

export function setWorkflowStoreSource(source) {
    pageStore = typeof source === "function" ? source : () => null;
}

/**
 * The node sits in the graph on screen. An Editor inside a subgraph counts while its
 * subgraph is one of that graph's: up to frontend 1.52.7 a workflow switch leaves
 * such Editors alive, their old subgraph still pointing at the reused root graph.
 */
export function isNodeShown(node, shownRoot) {
    const graph = node?.graph;
    if (!graph || graph.getNodeById?.(node.id) !== node) return false;
    const root = graph.rootGraph || graph;
    if (shownRoot && root !== shownRoot) return false;
    return graph === root || root.subgraphs?.get?.(graph.id) === graph;
}

/**
 * The store hooks the ids need: an opened workflow ends a load that has no hooks of
 * its own, a rename moves the id and keeps the reload map current, Save As passes the
 * id to the copy, a closed workflow leaves the map. Without `$onAction` (another
 * store shape) the ids still work, and a renamed workflow's reload re-homes its tab
 * instead. Returns whether the hooks were installed.
 */
export function installWorkflowTabIdStoreHooks(ids, store) {
    if (typeof store?.$onAction !== "function") return false;
    store.$onAction(({ name, args, after }) => {
        const workflow = args?.[0];
        if (name === "openWorkflow") after(() => ids.opened());
        else if (name === "saveAs") after((copy) => ids.afterSaveAs(workflow, copy));
        else if (name === "renameWorkflow" || name === "closeWorkflow") {
            // Read before the action changes them.
            const key = ids.keyOf(workflow);
            const temporary = !!workflow?.isTemporary;
            after(() => (name === "renameWorkflow" ? ids.renamed(workflow, key) : ids.closed(key, temporary)));
        }
    });
    return true;
}
