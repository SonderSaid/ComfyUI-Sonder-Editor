// One host key per workflow tab per page (Run cutoff Phase 1b.1, bug B).
//
// A mounted tab's host key is `<canvas page>:<workflow tab>:<node>`. ComfyUI gives
// no id that tells two open workflows apart: loading the same JSON twice opens two
// workflows with the same `rootGraph.id`. So each open workflow object gets a
// random id here, kept for the page's lifetime and across a reload of the same
// browser tab through a `{path: id}` map in sessionStorage.
//
// The settle gate: a controller cannot read its workflow while a graph
// configures (`activeWorkflow` is set only afterwards), so it waits for the load
// to finish (`afterLoadGraph`), a load error or a replaced load
// (`onGraphLoadError`), or, if a load ran before the hooks were registered, for
// setup. On a page's first settle the gate also waits for the duplicated-tab probe:
// a duplicated browser tab copies sessionStorage, page id included, and re-mints it.
// The gate needs the frontend's `beforeLoadGraph`, `afterLoadGraph` and
// `onGraphLoadError` hooks (checked on 1.59.15 and 1.60.3). A load that ends with
// neither (a hook of another extension throwing out of the load) opens the gate
// after LOAD_SETTLE_FALLBACK_MS, so Editors never wait for good.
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
    let waiters = [];
    let started = false;
    let loading = false;       // a load hook closed the gate and none settled it yet
    let loadGeneration = 0;    // which close() a fallback timer belongs to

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
        const pending = waiters;
        waiters = [];
        for (const resolve of pending) resolve(settledWorkflow);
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
        /** `beforeLoadGraph`: controllers created from here wait. */
        close() {
            gateOpen = false;
            loading = true;
            const generation = ++loadGeneration;
            setTimer(() => {
                if (loading && generation === loadGeneration) this.settle();
            }, loadFallbackMs);
        },
        /** `afterLoadGraph`, `onGraphLoadError`, or setup: the active workflow is known. */
        settle() {
            settledWorkflow = workflowStore()?.activeWorkflow || null;
            gateOpen = true;
            loading = false;
            rewriteMap();
            release();
        },
        isSettled: () => gateOpen && !(probe && !probe.done),
        /** Setup's fallback: a load that ran before the hooks were registered. Never
         *  while one is running, whose own hook settles it. */
        settleIfIdle() {
            if (!loading && !gateOpen && workflowStore()?.activeWorkflow) this.settle();
        },
        /** Resolves with the workflow active when the gate opened. */
        settled() {
            if (gateOpen && !(probe && !probe.done)) return Promise.resolve(settledWorkflow);
            return new Promise(resolve => waiters.push(resolve));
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
 * The store hooks the ids need: a rename keeps the reload map current, Save As
 * passes the id to the copy, a closed workflow leaves the map. Without
 * `$onAction` (another store shape) the ids still work, and a renamed workflow's
 * reload re-homes its tab instead. Returns whether the hooks were installed.
 */
export function installWorkflowTabIdStoreHooks(ids, store) {
    if (typeof store?.$onAction !== "function") return false;
    store.$onAction(({ name, args, after }) => {
        if (name === "renameWorkflow") after(() => ids.rewriteMap());
        else if (name === "saveAs") after((copy) => ids.afterSaveAs(args?.[0], copy));
        else if (name === "closeWorkflow") after(() => ids.rewriteMap());
    });
    return true;
}
