// The page channel of Run Marks the Cutoff (Phase 1, Part 1.2): one WebSocket per
// page to `/sonder-editor/ws?role=page`, owned by the page's cutoff check
// (`run_cutoff.js`), apart from the per-controller project sockets so it outlives
// Exit, controller teardown and project switches. The server side is
// `server/cutoff_channel.py`; everything it decides lives in `server/sdk_runs.py`.
//
// * **Hello.** On every open the page sends `cutoff_hello {page_id, resume?,
//   open_sent}`. `cutoff_ready` gives the page id to use from now on (a server that
//   refused the resume secret mints a new one), the resume secret (kept in memory
//   only), a pool of submission ids, the incarnation, outcomes for the open sent
//   items, and `seq`, the last message the server took.
// * **Outbox.** Every other page message carries `seq`, gap-free, and is kept until
//   `cutoff_ack` answers it. `ok`, `duplicate`, `ignored`, `not_issued`,
//   `duplicate_list`, `other_page`, `malformed` and `unknown_type` drop it (any but
//   `ok`/`duplicate` is logged once per message kind); `gap` or a reconnect resends
//   from the acknowledged number; `error` resends, at most 3 times, then drops it
//   (`onDropped`, so the check can settle that item unknown). `invalid_seq` is a bug.
// * **Watchdog.** The server sends `cutoff_ping` every 10 s; the browser does not
//   notice a server-side close, so after 25 s without one the page closes and
//   reconnects. A seal checks the ping's age itself (`pingFresh`), because a
//   throttled timer cannot be trusted to have run.
// * **The pool** is discarded on any close and on a new incarnation; it is
//   refilled with `cutoff_refill` when fewer than 8 ids are left.
//
// The WebSocket constructor, the clock and the timers are injected so the node tests
// can drive it. The reconnect backoff is `cross_tab_sync.js`'s formula, copied, not
// imported: that module reads `window.comfyAPI` at its top (Part 1.2 R1).

export const PING_STALE_MS = 25000;
export const WATCHDOG_EVERY_MS = 5000;
export const REFILL_BELOW = 8;
export const MAX_ERROR_RESENDS = 3;

const DROP_RESULTS = new Set(["ok", "duplicate", "ignored", "not_issued", "duplicate_list", "other_page",
    "malformed", "unknown_type", "not_owner", "page_unknown", "not_bound", "not_invited", "invalid"]);
const QUIET_RESULTS = new Set(["ok", "duplicate"]);
// Fills the number of a message dropped after repeated errors.
const FILLER_TYPE = "cutoff_skip";

export function reconnectDelayMs(attempt) {
    return Math.min(30000, 1000 * Math.pow(2, attempt));
}

export function createCutoffChannel({
    url,
    WebSocketImpl = globalThis.WebSocket,
    now = () => Date.now(),
    setTimer = (callback, ms) => setTimeout(callback, ms),
    clearTimer = (handle) => clearTimeout(handle),
    pageId: initialPageId = "",
    surface = "",
    openSent = () => [],
    onReady = () => {},
    onMessage = () => {},
    onDropped = () => {},
    log = (...args) => console.warn("[Sonder] run cutoff channel:", ...args),
} = {}) {
    let ws = null;
    let pageId = String(initialPageId || "");
    let resume = "";
    let incarnation = "";
    let ready = false;
    let closed = false;
    let attempt = 0;
    let reconnectTimer = null;
    let watchdogTimer = null;
    let lastPingAt = 0;
    let openedAt = null;       // when the socket opened, until `cutoff_ready`
    let nextSeq = 1;
    let outbox = [];          // [{seq, message, errors}]
    let pool = [];
    let refillPending = false;
    const loggedResults = new Set();
    let bugSignals = 0;

    const transmit = (payload) => {
        if (!ws || !ready || ws.readyState !== 1) return false;
        try {
            ws.send(JSON.stringify(payload));
            return true;
        } catch (_error) {
            return false;
        }
    };

    // The highest number sent before the last full resend: a `gap` answering a copy
    // sent before it is stale, so one gap episode costs one resend (audit L3).
    let resentThrough = 0;
    const resendAll = () => {
        resentThrough = outbox.length ? outbox[outbox.length - 1].seq : 0;
        for (const entry of outbox) transmit({ ...entry.message, seq: entry.seq });
    };

    const scheduleReconnect = () => {
        if (closed || reconnectTimer) return;
        const delay = reconnectDelayMs(attempt++);
        reconnectTimer = setTimer(() => {
            reconnectTimer = null;
            connect();
        }, delay);
    };

    const dropConnection = () => {
        ready = false;
        openedAt = null;
        // The pool is unconfirmed once the socket closed (refinement 8).
        pool = [];
        refillPending = false;
        const socket = ws;
        ws = null;
        if (socket) {
            socket.onopen = socket.onmessage = socket.onclose = socket.onerror = null;
            try { socket.close(); } catch (_error) { /* already closed */ }
        }
    };

    const watchdog = () => {
        watchdogTimer = null;
        if (closed) return;
        if (ready && now() - lastPingAt > PING_STALE_MS) {
            // A half-open socket: the server's close never reached the browser.
            dropConnection();
            scheduleReconnect();
        } else if (!ready && ws && openedAt !== null && now() - openedAt > PING_STALE_MS) {
            // Open, hello sent, no `cutoff_ready`: every Run would stamp a `page.` id
            // for as long as it lasts. Start over (audit L3).
            dropConnection();
            scheduleReconnect();
        }
        watchdogTimer = setTimer(watchdog, WATCHDOG_EVERY_MS);
    };

    const sayHello = () => {
        if (!ws || ws.readyState !== 1) return;
        const hello = { type: "cutoff_hello", page_id: pageId };
        // What this page is, for the overlap notice's words (Part 2.5).
        if (surface) hello.surface = surface;
        if (resume) {
            hello.resume = resume;
            // Only a page that can resume names its open sent items: a new identity
            // has no facts for them, and the check re-lists them instead (R4).
            hello.open_sent = [...(openSent() || [])].slice(0, 512);
        } else {
            hello.open_sent = [];
        }
        try { ws.send(JSON.stringify(hello)); } catch (_error) { /* reconnects */ }
    };

    const maybeRefill = () => {
        if (!ready || refillPending || pool.length >= REFILL_BELOW) return;
        refillPending = true;
        send({ type: "cutoff_refill" });
    };

    const handleAck = (message) => {
        const seq = message.seq;
        const result = String(message.result || "");
        const index = outbox.findIndex((entry) => entry.seq === seq);
        const entry = index >= 0 ? outbox[index] : null;
        if (result === "gap") {
            if (Number.isInteger(seq) && seq <= resentThrough) return;
            resendAll();
            return;
        }
        if (result === "error") {
            if (!entry) return;
            entry.errors += 1;
            if (entry.errors > MAX_ERROR_RESENDS && entry.message.type !== FILLER_TYPE) {
                log("message dropped after repeated errors", entry.message.type);
                if (entry.message.type === "cutoff_refill") refillPending = false;
                const dropped = entry.message;
                // Its number is filled with a message the server takes and answers
                // `unknown_type`, so later numbers stay as they are: renumbering them
                // could let a late acknowledgement of an old number drop the wrong one.
                entry.message = { type: FILLER_TYPE };
                entry.errors = 0;
                onDropped(dropped);
                resendAll();
            } else {
                resendAll();
            }
            return;
        }
        if (result === "invalid_seq") {
            bugSignals += 1;
            log("bug: the server refused a sequence number", seq);
            if (entry) outbox.splice(index, 1);
            return;
        }
        if (!entry) return;
        outbox.splice(index, 1);
        if (entry.message.type === "cutoff_refill" && result !== "ok") refillPending = false;
        if (!QUIET_RESULTS.has(result) && entry.message.type !== FILLER_TYPE) {
            const key = `${entry.message.type}:${result}`;
            if (!loggedResults.has(key)) {
                loggedResults.add(key);
                log(`${entry.message.type} answered ${result}`);
            }
            if (result === "malformed") bugSignals += 1;
        }
        if (!DROP_RESULTS.has(result)) log("unexpected acknowledgement", result);
    };

    const handleReady = (message) => {
        const newPageId = String(message.page_id || "");
        const newIncarnation = String(message.incarnation || "");
        const identityChanged = !message.resumed || newPageId !== pageId
            || (incarnation && newIncarnation !== incarnation);
        pageId = newPageId || pageId;
        resume = String(message.resume || "");
        incarnation = newIncarnation;
        pool = Array.isArray(message.ids) ? message.ids.filter((id) => typeof id === "string") : [];
        refillPending = false;
        ready = true;
        openedAt = null;
        resentThrough = 0;
        attempt = 0;
        lastPingAt = now();
        const acked = Number.isInteger(message.seq) && message.seq >= 0 ? message.seq : 0;
        if (identityChanged) {
            // Nothing in the outbox belongs to the new identity (its submissions and
            // items were the old page's): the check re-lists what it still needs.
            outbox = [];
            nextSeq = acked + 1;
        } else {
            // Messages at or below the acknowledged number were taken; renumber the
            // rest from there, in order (R4).
            outbox = outbox.filter((entry) => entry.seq > acked);
            nextSeq = acked + 1;
            for (const entry of outbox) entry.seq = nextSeq++;
        }
        onReady({
            pageId, incarnation, identityChanged, resumed: !!message.resumed,
            outcomes: Array.isArray(message.outcomes) ? message.outcomes : [],
            // A resume names the page's live submissions (Part 2.4): a hold for one
            // the server no longer has ends.
            live: Array.isArray(message.live) ? message.live.filter((id) => typeof id === "string") : null,
        });
        resendAll();
        maybeRefill();
    };

    const handle = (message) => {
        if (!message || typeof message !== "object") return;
        switch (message.type) {
            case "cutoff_ready": handleReady(message); return;
            case "cutoff_ack": handleAck(message); return;
            case "cutoff_ids":
                refillPending = false;
                for (const id of Array.isArray(message.ids) ? message.ids : []) {
                    if (typeof id === "string") pool.push(id);
                }
                return;
            case "cutoff_ping": lastPingAt = now(); return;
            case "cutoff_error":
                if (message.code === "no_hello") {
                    ready = false;
                    openedAt = now();
                    sayHello();
                }
                return;
            default:
                onMessage(message);
        }
    };

    function connect() {
        if (closed || ws) return;
        let socket;
        try {
            socket = new WebSocketImpl(typeof url === "function" ? url() : url);
        } catch (error) {
            log("socket creation failed", error?.message || error);
            scheduleReconnect();
            return;
        }
        ws = socket;
        socket.onopen = () => {
            if (ws !== socket) return;
            openedAt = now();
            sayHello();
        };
        socket.onmessage = (event) => {
            if (ws !== socket) return;
            let message = null;
            try { message = JSON.parse(event.data); } catch (_error) { return; }
            handle(message);
        };
        socket.onclose = () => {
            if (ws !== socket) return;
            dropConnection();
            scheduleReconnect();
        };
        socket.onerror = () => {};
    }

    function send(message) {
        const entry = { seq: nextSeq++, message, errors: 0 };
        outbox.push(entry);
        transmit({ ...message, seq: entry.seq });
        return entry.seq;
    }

    return {
        start() {
            if (closed) return;
            connect();
            if (!watchdogTimer) watchdogTimer = setTimer(watchdog, WATCHDOG_EVERY_MS);
        },
        stop() {
            closed = true;
            if (reconnectTimer) clearTimer(reconnectTimer);
            if (watchdogTimer) clearTimer(watchdogTimer);
            reconnectTimer = watchdogTimer = null;
            dropConnection();
        },
        send,
        /** A pool id, only while the channel is ready and its last ping is fresh. */
        takeId() {
            if (!this.pingFresh() || !pool.length) return null;
            const id = pool.shift();
            maybeRefill();
            return id;
        },
        pingFresh() {
            return ready && now() - lastPingAt < PING_STALE_MS;
        },
        pageId: () => pageId,
        isReady: () => ready,
        poolSize: () => pool.length,
        outboxSize: () => outbox.length,
        bugSignals: () => bugSignals,
        // Tests: feed a message as if it arrived.
        _handle: handle,
    };
}
