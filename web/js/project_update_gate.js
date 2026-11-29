// The one decision every `project_updated` handler makes (write pipeline Phase 2, G7-F01):
// is this commit one this surface already shows, or must it converge (re-read)?
//
// Used by the editor node controller (dormant card and fullscreen editor) and by both
// tab pages (mounted tab, Sonder App), so there is one authority instead of mirrored
// copies. It replaced a version check ("skip when the page has seen this
// `modified_at`"), which was wrong both ways because every response on the page
// records the version it carries: a read landing inside the debounce hid another
// writer's change for good, and a slow reply made an own save look remote.
//
// Rule: an event is OWN only when it names a request id that one of `owners()` sent
// (the write ledger in `api_client.js`), committed at the event's version, and that
// owner applied (adopted) the answer. Everything else is REMOTE and converges:
// no id (node, generated, export, sync and other-process saves; an older server),
// an id this page never sent, another editor's or a retired editor's id, a reused id
// at another version, or an own write that was not adopted. Absence means refresh.
//
// * Every event is classified on arrival, not only the latest of a burst. Another
//   project is ignored; the second alias emission of one commit counts once.
// * Remote events converge once per trailing window: `windowMs` after the last
//   remote event, and never later than `maxWaitMs` after the first, so a burst gives
//   one convergence and continuous events cannot starve it. A remote event never
//   waits for an own one.
// * An own write still undecided (no reply yet, replied but not yet applied, or
//   waiting for a deferred read) is re-classified on every ledger change for its id,
//   and converts to remote `ownWaitMs` after its event arrived. Every undecided
//   state is bounded from the event's arrival, not from the send, so a long
//   streamed import is judged by when its commit was announced.
//
// Pure: no DOM, no `comfyAPI`. Timers and the clock are injected for tests.

// The ledger states it reads (`api_client.js`, the write ledger).
const ADOPTED = "adopted";
const NOT_ADOPTED = "not_adopted";

const RECENT_EVENT_LIMIT = 64;

export function createProjectUpdateGate({
    projectId,
    sameProject,
    owners,
    ledger,
    converge,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
    now = () => Date.now(),
    windowMs = 250,
    maxWaitMs = 1000,
    ownWaitMs = 15000,
    onDecision = null,
} = {}) {
    const currentProjectId = typeof projectId === "function" ? projectId : () => projectId;
    const isSameProject = typeof sameProject === "function"
        ? sameProject
        : (first, second) => !!first && first === second;
    const ownerList = typeof owners === "function" ? owners : () => owners || [];
    const recent = [];
    const watched = new Map();
    let pendingRemote = [];
    let windowTimer = null;
    let firstRemoteAt = null;
    let cancelled = false;

    const record = (decision, event, extra = {}) => {
        if (typeof onDecision !== "function") return;
        try {
            onDecision({ decision, modified_at: event?.modified_at || "",
                request_id: event?.request_id || "", ...extra });
        } catch (_) { /* diagnostics never fail a decision */ }
    };

    const ownerIds = () => new Set(ownerList().filter(Boolean).map((owner) => owner.id));

    /** "own" (nothing to do), "remote" (converge) or "undecided" (wait). */
    const classify = (event) => {
        const requestId = String(event?.request_id || "");
        if (!requestId) return { verdict: "remote", why: "no_request_id" };
        const entry = ledger?.get?.(requestId);
        if (!entry) return { verdict: "remote", why: "unknown_request_id" };
        if (!ownerIds().has(entry.ownerId)) return { verdict: "remote", why: "other_owner" };
        const version = String(event?.modified_at || "");
        if (entry.version && version && entry.version !== version) {
            return { verdict: "remote", why: "version_mismatch" };
        }
        // Adopted with no committed version (a 2xx without one) is no proof of this commit.
        if (entry.state === ADOPTED) return entry.version
            ? { verdict: "own", why: "adopted" } : { verdict: "remote", why: "adopted_without_version" };
        if (entry.state === NOT_ADOPTED) {
            return { verdict: "remote", why: entry.reason || "not_adopted" };
        }
        return { verdict: "undecided", why: entry.state };
    };

    const fireWindow = () => {
        windowTimer = null;
        if (cancelled || !pendingRemote.length) return;
        const events = pendingRemote;
        pendingRemote = [];
        firstRemoteAt = null;
        const modifiedAt = events.reduce((newest, event) => {
            const version = String(event?.modified_at || "");
            return version > newest ? version : newest;
        }, "");
        try {
            converge({ modifiedAt, events });
        } catch (error) {
            console.warn("[Sonder] project update convergence failed:", error);
        }
    };

    const scheduleRemote = (event, why) => {
        if (cancelled) return;
        record("remote", event, { why });
        pendingRemote.push(event);
        const at = now();
        if (firstRemoteAt === null) firstRemoteAt = at;
        if (windowTimer !== null) clearTimer(windowTimer);
        const untilMax = Math.max(0, firstRemoteAt + maxWaitMs - at);
        windowTimer = setTimer(fireWindow, Math.min(windowMs, untilMax));
    };

    const unwatch = (requestId) => {
        const watch = watched.get(requestId);
        if (!watch) return null;
        watched.delete(requestId);
        if (watch.timer !== null) clearTimer(watch.timer);
        return watch;
    };

    const resolveWatched = (requestId, { expired = false } = {}) => {
        const watch = watched.get(requestId);
        if (!watch) return;
        const { verdict, why } = classify(watch.event);
        if (verdict === "undecided" && !expired) return;
        unwatch(requestId);
        if (verdict === "own") {
            record("own", watch.event, { why, waited_ms: now() - watch.arrivedAt });
            return;
        }
        scheduleRemote(watch.event, expired && verdict === "undecided" ? `own_wait_expired:${why}` : why);
    };

    const unsubscribe = ledger?.subscribe?.((requestId) => {
        if (!cancelled && watched.has(requestId)) resolveWatched(requestId);
    }) || (() => {});

    const seen = (event) => {
        const key = `${event?.modified_at || ""}\u0000${event?.request_id || ""}`;
        if (recent.includes(key)) return true;
        recent.push(key);
        if (recent.length > RECENT_EVENT_LIMIT) recent.shift();
        return false;
    };

    return {
        receive(event) {
            if (cancelled || !event) return;
            if (!isSameProject(event.project_id, currentProjectId())) return;
            if (seen(event)) return;
            const { verdict, why } = classify(event);
            if (verdict === "own") {
                record("own", event, { why });
                return;
            }
            if (verdict === "remote") {
                scheduleRemote(event, why);
                return;
            }
            const requestId = String(event.request_id);
            // One id tags one commit; a second event naming a watched id is not
            // provably ours, so it converges rather than replacing the first.
            if (watched.has(requestId)) {
                scheduleRemote(event, "repeated_request_id");
                return;
            }
            const watch = { event, arrivedAt: now(), timer: null };
            watched.set(requestId, watch);
            watch.timer = setTimer(() => {
                watch.timer = null;
                resolveWatched(requestId, { expired: true });
            }, ownWaitMs);
            record("waiting", event, { why });
        },
        /** Re-judge every undecided event (an owner left `owners()`). */
        reclassify() {
            for (const requestId of [...watched.keys()]) resolveWatched(requestId);
        },
        pending() {
            return { remote: pendingRemote.length, waiting: watched.size };
        },
        cancel() {
            cancelled = true;
            if (windowTimer !== null) clearTimer(windowTimer);
            windowTimer = null;
            for (const requestId of [...watched.keys()]) unwatch(requestId);
            pendingRemote = [];
            unsubscribe();
        },
    };
}
