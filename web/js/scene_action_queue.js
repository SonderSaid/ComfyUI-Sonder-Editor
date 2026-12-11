// Scene actions that wait for history (Rollback Phase 4c).
//
// While the editor's own history is busy (an Undo or Redo, a scene lifecycle, a
// pending history commit, a waiting prompt save) a scene action is not refused:
// it waits here, in the order pressed, and runs when history is free. Three
// kinds of item share one FIFO:
//
//   navigate   a user switch: `{ base, step }`. A switcher row is `{ base: id,
//              step: 0 }`; Previous/Next is `{ base: null, step: ±1 }`, counted
//              from the scene active when it runs. Carries the time of the
//              latest press that touched it, for the bound.
//   remote     a remote widget payload (`values`), merged only into a remote
//              item at the tail.
//   lifecycle  a pending grant of a scene-history lifecycle token (create,
//              duplicate, delete of the active scene; the Prompt panel's Format
//              commit and Attach). Never replaced or dropped by a later intent.
//
// DOM-free. The editor owns everything the items act on (the lifecycle token,
// the active scene, history) and drains the queue (`_runWaitingSceneActions`);
// this module owns order, the merge table, the navigation bound's timer and the
// waiting notice's wording.
//
// Every item records `cutoffAfter`, the last Run cutoff when it was made (Run
// cutoff Part 2.4): an action made before a Run never waits for a save held for
// that Run's pin. A merge keeps the item's own (the earliest) value.

/** Widget fields that only mean something for the scene they were set in. One
 *  list for both rules that drop them with a superseded `scene_id`. */
export const SCENE_RELATIVE_FIELDS = Object.freeze([
    "selection_start", "selection_end",
    "pre_context_frames", "post_context_frames",
    "mask_pre_offset", "mask_post_offset",
]);

/** How long a user navigation waits before it is dropped with a notice. Undo
 *  restores of 10-24 s were measured on the CPU server; 60 s covers a slow
 *  restore plus a queued write. Lifecycle items and remote states are never
 *  dropped by it. */
export const SCENE_NAVIGATION_BOUND_MS = 60000;

const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object || {}, key);

/** A copy of `values` without its scene and the fields relative to it. */
export function withoutSceneFields(values) {
    const next = { ...(values || {}) };
    delete next.scene_id;
    for (const name of SCENE_RELATIVE_FIELDS) delete next[name];
    return next;
}

/** Today's merge of a newer remote payload into an older one: a newer payload
 *  naming another scene drops the older one's scene-relative fields. */
export function mergeRemoteValues(older, newer) {
    const base = { ...(older || {}) };
    if (hasOwn(newer, "scene_id") && hasOwn(base, "scene_id")
            && String(newer.scene_id || "") !== String(base.scene_id || "")) {
        for (const name of SCENE_RELATIVE_FIELDS) delete base[name];
    }
    return { ...base, ...(newer || {}) };
}

const now = () => Date.now();

export class SceneActionQueue {
    constructor({
        boundMs = SCENE_NAVIGATION_BOUND_MS,
        onBound = null,
        clock = now,
        setTimer = (fn, ms) => setTimeout(fn, ms),
        clearTimer = (id) => clearTimeout(id),
        cutoffNow = () => 0,
    } = {}) {
        this._items = [];
        this._cutoffNow = typeof cutoffNow === "function" ? cutoffNow : () => 0;
        this._seq = 0;
        this._boundMs = boundMs;
        this._onBound = typeof onBound === "function" ? onBound : null;
        this._clock = clock;
        this._setTimer = setTimer;
        this._clearTimer = clearTimer;
        this._boundTimer = null;
    }

    get size() { return this._items.length; }
    isEmpty() { return this._items.length === 0; }
    items() { return [...this._items]; }
    head() { return this._items[0] || null; }
    hasRemote() { return this._items.some((item) => item.kind === "remote"); }
    /** Items the author pressed: they get the waiting notice and can be refused. */
    userItems() { return this._items.filter((item) => item.kind !== "remote"); }
    navigations() { return this._items.filter((item) => item.kind === "navigate"); }

    _item(kind, fields) {
        this._seq += 1;
        let cutoffAfter = 0;
        try {
            cutoffAfter = Number(this._cutoffNow()) || 0;
        } catch (_error) {
            cutoffAfter = 0;
        }
        return { id: this._seq, kind, cutoffAfter, ...fields };
    }

    /** Remove one item, wherever it is. */
    remove(item) {
        const index = this._items.indexOf(item);
        if (index < 0) return false;
        this._items.splice(index, 1);
        this._armBound();
        return true;
    }

    /** Put an item back at the head (a run that could not happen, R12). */
    putBack(item) {
        if (this._items.includes(item)) return;
        this._items.unshift(item);
        this._armBound();
    }

    /** A user navigation. `{ target }` (a switcher row) or `{ step }` (prev/next).
     *  Returns `{ item, merged, stripped }`: `stripped` is the remote item whose
     *  scene it took, when the tail was one. */
    pushNavigation({ target = null, step = 0 } = {}) {
        const at = this._clock();
        const tail = this._items[this._items.length - 1] || null;
        if (tail?.kind === "navigate") {
            if (target) {
                // A switcher row replaces a waiting switch.
                tail.base = String(target);
                tail.step = 0;
            } else {
                // Two presses move two scenes, counted from the waiting target.
                tail.step += Number(step) || 0;
            }
            tail.at = at;
            this._armBound();
            return { item: tail, merged: true, stripped: null };
        }
        let stripped = null;
        if (tail?.kind === "remote" && hasOwn(tail.values, "scene_id")) {
            // The author's press is newer than the remote's scene: the remote's
            // other fields still apply, its scene and the fields relative to it
            // do not. A remote naming no scene runs before the switch, on the
            // scene its fields were set in, and keeps them.
            tail.values = withoutSceneFields(tail.values);
            stripped = tail;
            // Nothing left to apply: the item goes, so it holds no deferred
            // state (`hasDeferredWidgetState`) for a payload that is empty.
            if (!Object.keys(tail.values).length) this._items.pop();
        }
        const item = this._item("navigate", {
            base: target ? String(target) : null,
            step: target ? 0 : (Number(step) || 0),
            at,
            strippedRemote: !!stripped,
        });
        this._items.push(item);
        this._armBound();
        return { item, merged: false, stripped };
    }

    /** A remote widget payload. Returns `{ item, droppedNavigations }`. With
     *  `older`, the payload predates everything queued (the drag buffer, which
     *  only fills while nothing waits): it goes to the head, under a head remote. */
    pushRemote(values, { older = false } = {}) {
        const payload = { ...(values || {}) };
        if (older) return this._pushOlderRemote(payload);
        const namesScene = hasOwn(payload, "scene_id");
        let droppedNavigations = [];
        if (namesScene) {
            // A newer remote scene wins over every waiting user navigation, and
            // over the scene of every earlier remote.
            droppedNavigations = this.navigations();
            this._items = this._items.filter((item) => item.kind !== "navigate");
        }
        const tail = this._items[this._items.length - 1] || null;
        if (namesScene) {
            for (const item of this._items) {
                if (item.kind === "remote" && item !== tail) item.values = withoutSceneFields(item.values);
            }
        }
        let item;
        if (tail?.kind === "remote") {
            tail.values = mergeRemoteValues(tail.values, payload);
            item = tail;
        } else {
            item = this._item("remote", { values: payload });
            this._items.push(item);
        }
        this._armBound();
        return { item, droppedNavigations };
    }

    _pushOlderRemote(payload) {
        // Anything queued is newer. A newer scene intent (a navigation, a remote
        // naming a scene) takes this payload's scene away.
        const newerScene = this._items.some((item) => item.kind === "navigate"
            || (item.kind === "remote" && hasOwn(item.values, "scene_id")));
        const values = newerScene ? withoutSceneFields(payload) : payload;
        if (newerScene && hasOwn(payload, "scene_id")) {
            // A host that already holds this payload's scene (the mounted tab
            // applies values before the editor sees them) is written back if
            // the navigation that took it is dropped (4c audit L6).
            for (const item of this._items) {
                if (item.kind === "navigate") item.strippedRemote = true;
            }
        }
        const head = this._items[0] || null;
        let item;
        if (head?.kind === "remote") {
            head.values = mergeRemoteValues(values, head.values);
            item = head;
        } else {
            item = this._item("remote", { values });
            this._items.unshift(item);
        }
        return { item, droppedNavigations: [] };
    }

    /** A pending lifecycle grant. `resolve` is the waiter's. `reservation`: the
     *  gesture's Run cutoff item, which a staged Render Queue job does not wait for
     *  while the action has not started (Run cutoff Phase 3, audit M1). */
    pushLifecycle({ label = "scene change", noticeLabel = "", leavesScene = false,
        sceneId = null, dropNotice = true, resolve, reservation = null } = {}) {
        const item = this._item("lifecycle", {
            label: String(label || "scene change"),
            noticeLabel: String(noticeLabel || ""),
            leavesScene: !!leavesScene,
            sceneId: sceneId == null ? null : String(sceneId),
            dropNotice: dropNotice !== false,
            resolve: typeof resolve === "function" ? resolve : () => {},
            settled: false,
            reservation: reservation || null,
        });
        this._items.push(item);
        return item;
    }

    /** Settle a lifecycle item exactly once. */
    static settle(item, token) {
        if (!item || item.kind !== "lifecycle" || item.settled) return false;
        item.settled = true;
        item.resolve(token);
        return true;
    }

    /** Remove and return every item `filter` accepts (every item by default). */
    take(filter = () => true) {
        const taken = this._items.filter(filter);
        if (!taken.length) return taken;
        this._items = this._items.filter((item) => !taken.includes(item));
        this._armBound();
        return taken;
    }

    // ── The navigation bound ─────────────────────────────────────────────────

    /** Navigations whose latest press is `boundMs` old or older. */
    expiredNavigations(at = this._clock()) {
        return this.navigations().filter((item) => at - item.at >= this._boundMs);
    }

    _armBound() {
        if (this._boundTimer !== null) {
            this._clearTimer(this._boundTimer);
            this._boundTimer = null;
        }
        const waiting = this.navigations();
        if (!waiting.length || !this._onBound) return;
        const due = Math.min(...waiting.map((item) => item.at + this._boundMs));
        this._boundTimer = this._setTimer(() => {
            this._boundTimer = null;
            this._onBound();
            this._armBound();
        }, Math.max(0, due - this._clock()));
    }

    dispose() {
        if (this._boundTimer !== null) this._clearTimer(this._boundTimer);
        this._boundTimer = null;
        this._items = [];
    }
}

/** What the waiting notice says. `cause` names what is busy ("Undo", "the
 *  current scene change"...); `targetName(item)` names a navigation's target;
 *  `null` when nothing the author pressed waits (remote states raise none). */
export function sceneActionNotice(items, { cause = "the current change", targetName = () => "" } = {}) {
    const pressed = (items || []).filter((item) => item.kind !== "remote");
    if (!pressed.length) return null;
    const navigates = pressed.some((item) => item.kind === "navigate");
    const label = (item) => item.kind === "navigate"
        ? `Switch to “${targetName(item) || "another scene"}”`
        : (item.noticeLabel || item.label);
    let message;
    let detail = null;
    if (pressed.length === 1) {
        const [item] = pressed;
        message = item.kind === "navigate"
            ? `Switching to “${targetName(item) || "another scene"}” after ${cause} finishes.`
            : `${label(item)} will run after ${cause} finishes.`;
    } else {
        message = `${pressed.length} scene actions will run after ${cause} finishes.`;
        detail = pressed.map(label).join(" · ");
    }
    return { message, detail, navigates };
}
