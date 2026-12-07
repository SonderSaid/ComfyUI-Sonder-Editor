import { getRunCutoff, writeFor } from "./run_cutoff.js";

// Run Marks the Cutoff (Part 1.2): a slot that writes a route a ComfyUI run reads
// carries a cutoff item from its creation until it settles, so a Run sealed while it
// waits names it. The slot opens its own item (`cutoff: {label, unit}`), adopts one
// it is given (`cutoffItem`, a draft row's), or adopts the reservation of the gesture
// behind its diagnostics (`getRunCutoff().adopt`). The handle lives on the slot, never
// in `diagnostics`, which a merge replaces (M13). `_pump` hands it to `run` as
// `diagnostics.cutoffItem` (with `cutoffWrite`, a write slot, for a unit). An inline
// owner-token write sees the active slot's unit with a write slot of its own (H3),
// or, when the slot's item is plain, an item of its own (audit M1).
// When the slot settles it ends the items it opened and releases the ones it adopted.
export class ProjectMutationQueue {
    constructor({ onIdle = null, cutoff = null } = {}) {
        this._pending = [];
        this._active = null;
        this._activeOwnerToken = null;
        this._coalescingEpoch = 0;
        this._drainWaiters = [];
        this._drainFlushScheduled = false;
        this._pumpScheduled = false;
        this._onIdle = typeof onIdle === "function" ? onIdle : null;
        this._cutoffProvider = typeof cutoff === "function" ? cutoff : null;
    }

    _cutoff() {
        return this._cutoffProvider?.() || getRunCutoff();
    }

    /**
     * A Run sealed its cutoff: no later edit may merge into a slot that was
     * pending at the click, or the Run would wait for an edit made after it.
     */
    sealCoalescing() {
        this._coalescingEpoch += 1;
    }

    // The item a new slot carries: the one it is given, the reservation of its
    // gesture, or one of its own when the write is run-reading (`cutoff`). Returns
    // `{item, opened}`; `opened` items are ended by the slot, the rest released.
    _slotItem({ projectId, cutoff, cutoffItem, diagnostics, label }) {
        const check = this._cutoff();
        if (cutoffItem && !cutoffItem.stub && cutoffItem.id) {
            if (cutoffItem.hold()) return { item: cutoffItem, opened: false };
        }
        if (!cutoff && !cutoffItem) return { item: null, opened: false };
        const reservation = check.adopt?.(diagnostics);
        if (reservation && reservation.hold()) return { item: reservation, opened: false };
        if (!cutoff) return { item: null, opened: false };
        const item = check.open({ projectId, label: cutoff.label || label, unit: !!cutoff.unit,
            owner: diagnostics?.owner || null });
        return { item: item?.stub ? null : item, opened: true };
    }

    // Adopt an incoming item or reservation into an existing slot (a merge): held
    // there, so it ends when the slot ends. The slot keeps its own item.
    _joinItems(slot, { projectId, cutoff, cutoffItem, diagnostics, label }) {
        const check = this._cutoff();
        const incoming = (cutoffItem && !cutoffItem.stub && cutoffItem.id) ? cutoffItem
            : ((cutoff || cutoffItem) ? check.adopt?.(diagnostics) : null);
        if (incoming && incoming !== slot.cutoffItem && !slot.heldItems.includes(incoming)
                && incoming.hold()) {
            slot.heldItems.push(incoming);
        }
        if (!slot.cutoffItem && cutoff) {
            const opened = this._slotItem({ projectId, cutoff, cutoffItem: null, diagnostics, label });
            slot.cutoffItem = opened.item;
            slot.cutoffOpened = opened.opened;
        }
    }

    _settleItems(slot, { failed = false } = {}) {
        const items = slot.heldItems.splice(0);
        if (failed) {
            // A slot whose run threw: no part's verified no-op ends it committed (M5).
            for (const item of [slot.cutoffItem, ...items]) item?.fail?.();
        }
        if (slot.cutoffItem) {
            if (slot.cutoffOpened) slot.cutoffItem.end();
            else slot.cutoffItem.release();
        }
        for (const item of items) item.release();
    }

    // What `run` sees: the slot's item, and a unit's write slot (`writeFor`: its
    // ordinal is assigned when the write is first sent to a run-reading route, and
    // kept for its retries; `run` is called once per slot). Written into the slot's own
    // diagnostics object, so a caller that reads its diagnostics back (queue wait)
    // still sees them; a slot without an item clears what a copy may have carried.
    _runDiagnostics(slot) {
        const diagnostics = slot.diagnostics && typeof slot.diagnostics === "object" ? slot.diagnostics : null;
        if (!diagnostics) {
            return slot.cutoffItem ? { cutoffItem: slot.cutoffItem, cutoffWrite: writeFor(slot.cutoffItem) } : diagnostics;
        }
        diagnostics.cutoffItem = slot.cutoffItem || null;
        diagnostics.cutoffWrite = writeFor(slot.cutoffItem);
        return diagnostics;
    }

    enqueue({ key, label = "", coalesce = true, merge = null, intent = null,
        diagnostics = null, ownerToken = null, sealCoalescing = false, run,
        projectId = "", cutoff = null, cutoffItem = null }) {
        if (!key) {
            return Promise.reject(new Error("Project mutation key is required"));
        }
        if (typeof run !== "function") {
            return Promise.reject(new Error("Project mutation run function is required"));
        }

        // A nested write owned by the currently running item executes inline.
        // Inline work deliberately does not replace `_active` or appear in
        // `_pending`; isActive() stays true and hasPendingKey() sees only real
        // queue slots. Missing, foreign, and stale tokens fail closed by taking
        // the ordinary queue path.
        if (this._runsInline(ownerToken)) {
            if (diagnostics && typeof diagnostics === "object") {
                diagnostics.coalescedCount = 1;
            }
            // An inline write is part of the active slot's logical edit: it carries
            // that slot's item, with an ordinal of its own when the item is a unit.
            // The caller's diagnostics object is shared with the slot's own later
            // writes (an Undo's restore after its reference operations), so the
            // inline write's slot is put back when it finishes: two writes of a unit
            // never share an ordinal.
            const active = this._active;
            if (!active?.cutoffItem) {
                return Promise.resolve().then(() => run(intent, diagnostics, ownerToken));
            }
            // A plain item settles on its write's 2xx, so an inline write (a repair
            // ahead of the slot's own write) never shares it: it gets an item of its
            // own, opened now and ended when it finishes. The slot's item stays
            // unsettled until the slot's own write (audit M1).
            let item = active.cutoffItem;
            let own = null;
            if (!item.unit) {
                own = this._cutoff().open({ projectId, label: cutoff?.label || label,
                    unit: false, owner: diagnostics?.owner || null });
                item = own && !own.stub ? own : null;
            }
            const write = writeFor(item);
            const finish = () => own?.end?.();
            if (!diagnostics || typeof diagnostics !== "object") {
                return Promise.resolve().then(() => run(intent,
                    { cutoffItem: item, cutoffWrite: write }, ownerToken)).finally(finish);
            }
            const prior = { cutoffItem: diagnostics.cutoffItem, cutoffWrite: diagnostics.cutoffWrite };
            Object.assign(diagnostics, { cutoffItem: item, cutoffWrite: write });
            const restore = () => {
                finish();
                if (diagnostics.cutoffItem !== item || diagnostics.cutoffWrite !== write) return;
                diagnostics.cutoffItem = prior.cutoffItem;
                diagnostics.cutoffWrite = prior.cutoffWrite;
            };
            return Promise.resolve().then(() => run(intent, diagnostics, ownerToken))
                .finally(restore);
        }

        // The epoch seals coalescing at a point: a slot pending before it is never
        // merged into after it. Run seals it (`sealCoalescing()`, through the cutoff
        // check), so a later edit never joins a write the Run waits for; so do the
        // sealing writes (Undo, Redo, a lane move), which also have keys of their own.
        if (sealCoalescing) this._coalescingEpoch += 1;
        const coalescingEpoch = this._coalescingEpoch;

        // A write that brings an item of its own (a gesture's reservation, a draft
        // row's item) never merges into another slot: the merged write would carry
        // only that slot's item, and its own would end unsent and fail a Run sealed
        // meanwhile (audit L5). It costs a write of its own instead.
        const bringsItem = this._bringsItem({ cutoff, cutoffItem, diagnostics });

        return new Promise((resolve, reject) => {
            const waiter = { resolve, reject };
            const existing = coalesce !== false && !bringsItem
                ? this._tailSlot(key, coalescingEpoch)
                : null;

            if (existing) {
                if (typeof merge === "function") {
                    existing.intent = merge(existing.intent, intent);
                } else {
                    existing.intent = intent;
                }
                existing.label = label || existing.label;
                existing.coalescedCount += 1;
                existing.diagnostics = diagnostics;
                if (diagnostics && typeof diagnostics === "object") {
                    diagnostics.coalescedCount = existing.coalescedCount;
                }
                existing.run = run;
                existing.waiters.push(waiter);
                this._joinItems(existing, { projectId, cutoff, cutoffItem, diagnostics, label });
            } else {
                if (diagnostics && typeof diagnostics === "object") {
                    diagnostics.coalescedCount = 1;
                }
                const { item, opened } = this._slotItem({ projectId, cutoff, cutoffItem, diagnostics, label });
                this._pending.push({
                    key,
                    label,
                    intent,
                    diagnostics,
                    coalescingEpoch,
                    coalescedCount: 1,
                    run,
                    waiters: [waiter],
                    cutoffItem: item,
                    cutoffOpened: opened,
                    heldItems: [],
                });
            }
            this._schedulePump();
        });
    }

    /**
     * The pending slot an enqueue with these options would merge into, or null
     * when it would take a slot of its own or run inline. The same decision
     * `enqueue` makes, asked beforehand, so a caller that keeps per-slot state
     * (the widget's undo entry) cannot disagree with the queue about it. The
     * slot is the queue's; read it, never write it.
     */
    coalesceTarget(key, { coalesce = true, ownerToken = null, sealCoalescing = false,
        cutoff = null, cutoffItem = null, diagnostics = null } = {}) {
        if (!key || coalesce === false || sealCoalescing || this._runsInline(ownerToken)
                || this._bringsItem({ cutoff, cutoffItem, diagnostics })) {
            return null;
        }
        return this._tailSlot(key, this._coalescingEpoch);
    }

    // A write with an item of its own never merges (see `enqueue`, audit L5).
    _bringsItem({ cutoff, cutoffItem, diagnostics }) {
        return !!((cutoffItem && !cutoffItem.stub && cutoffItem.id)
            || ((cutoff || cutoffItem) && this._cutoff().adopt?.(diagnostics)));
    }

    /**
     * Only the LAST pending slot is ever merged into. Merging into an earlier
     * one would send a gesture ahead of writes authored before it: a different
     * key enqueued between two members of a burst would land physically after
     * the merged write, so its Undo would revert the later member's change and
     * the Undo after that would be refused. Physical write order therefore
     * equals authoring order. A burst of one key still costs one write per
     * in-flight window, because nothing else enqueues while it is typed.
     */
    _tailSlot(key, coalescingEpoch) {
        const tail = this._pending[this._pending.length - 1];
        return tail && tail.key === key && tail.coalescingEpoch === coalescingEpoch
            ? tail : null;
    }

    _runsInline(ownerToken) {
        return !!ownerToken && !!this._active && ownerToken === this._activeOwnerToken;
    }

    hasPending() {
        return this._pending.length > 0;
    }

    // Any pending slot, not only the tail, so it no longer predicts whether an
    // enqueue coalesces -- `coalesceTarget` does. Only the queue's own tests
    // call it; remove it when they assert through `coalesceTarget` instead.
    hasPendingKey(key, { currentEpochOnly = false } = {}) {
        return this._pending.some((mutation) => mutation.key === key
            && (!currentEpochOnly
                || mutation.coalescingEpoch === this._coalescingEpoch));
    }

    isActive() {
        return !!this._active;
    }

    /**
     * The running slot, then every pending one, oldest first, as `{ key,
     * intent }`. For callers that must know whether a write they did not make
     * is still unsettled -- a local rollback cannot trust a baseline another
     * writer has painted over. Read it, never write it; an inline owner-token
     * write runs inside its owner's slot and is not listed separately.
     */
    slots() {
        const slots = this._active ? [this._active] : [];
        return [...slots, ...this._pending].map(({ key, intent }) => ({ key, intent }));
    }

    /** The cutoff items of the running and pending slots (tests, diagnostics). */
    cutoffItems() {
        const slots = this._active ? [this._active, ...this._pending] : [...this._pending];
        return slots.flatMap((slot) => [slot.cutoffItem, ...(slot.heldItems || [])].filter(Boolean));
    }

    isBusy() {
        return this.isActive() || this.hasPending();
    }

    drain(_reason = "drain") {
        if (!this.isBusy()) return Promise.resolve();
        return new Promise((resolve) => {
            this._drainWaiters.push(resolve);
            this._schedulePump();
        });
    }

    _schedulePump() {
        if (this._pumpScheduled) return;
        this._pumpScheduled = true;
        queueMicrotask(() => {
            this._pumpScheduled = false;
            void this._pump();
        });
    }

    async _pump() {
        if (this._active) return;
        while (this._pending.length > 0) {
            const mutation = this._pending.shift();
            this._active = mutation;
            const ownerToken = {};
            this._activeOwnerToken = ownerToken;
            try {
                const result = await mutation.run(
                    mutation.intent, this._runDiagnostics(mutation), ownerToken);
                this._settleItems(mutation);
                for (const waiter of mutation.waiters) {
                    waiter.resolve(result);
                }
            } catch (error) {
                this._settleItems(mutation, { failed: true });
                for (const waiter of mutation.waiters) {
                    waiter.reject(error);
                }
            } finally {
                if (this._activeOwnerToken === ownerToken) {
                    this._activeOwnerToken = null;
                }
                this._active = null;
            }
        }
        this._flushDrainWaiters();
    }

    _flushDrainWaiters() {
        if (this.isBusy() || this._drainFlushScheduled) return;
        this._drainFlushScheduled = true;
        // Mutation waiter continuations may enqueue dependent writes. Give
        // those same-turn continuations one microtask to declare their work
        // before drain waiters observe a stable idle boundary.
        queueMicrotask(() => {
            this._drainFlushScheduled = false;
            if (this.isBusy()) return;
            const waiters = this._drainWaiters.splice(0);
            for (const resolve of waiters) {
                resolve();
            }
            this._onIdle?.();
        });
    }
}
