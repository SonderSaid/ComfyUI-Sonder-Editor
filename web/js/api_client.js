const projectVersions = new Map();
const projectAliases = new Map();
const projectVersionListeners = new Set();
let fetchPatchInstalled = false;

const STALE_REPLAY_DELAYS_MS = [250, 1000, 4000];
export const REQUEST_ID_HEADER = "X-Sonder-Request-Id";

function normalizeProjectId(projectId) {
    return String(projectId || "").trim();
}

function methodIsMutating(method) {
    return !["GET", "HEAD", "OPTIONS"].includes(String(method || "GET").toUpperCase());
}

// ---------------------------------------------------------------------------
// The write ledger (write pipeline Phase 2, G7-F01)
//
// An open editor must re-read the project when someone else changed it, and must
// not when the change is its own save that it already shows. The server tags each
// `project_updated` with the request id of the commit that caused it
// (`server/write_request.py`); the ledger is the page's half: which ids an editor
// sent, and whether that editor applied the answer.
//
// * An OWNER is one editor surface (a fullscreen `EditorWidget`, the dormant
//   controller, a mounted tab or Sonder App page editor). A write captures its owner
//   when it is enqueued, so retries keep it, and an old editor's write that lands
//   after re-entry stays the old (retired) owner's: the new editor treats it as
//   someone else's change and refreshes.
// * Each physical attempt is one ENTRY, keyed by the UUID it sent. States move one
//   way:
//
//     pending  --reply 2xx with a version--> replied
//     pending  --network error / non-2xx---> not_adopted
//     replied  --adoptWrite---------------> adopted
//     replied  --deferWrite(reads)--------> deferred
//     deferred --every read applied >= v--> adopted
//     deferred --a read ended unapplied---> not_adopted
//     any undecided --owner retired / evicted--> not_adopted
//
//   `adopted` is terminal. `not_adopted` gives way only to `adopted` from a consumer
//   that did apply the answer (adoption wins), which covers coalesced siblings
//   settling in any order.
// * Adoption is recorded BY REQUEST ID at the consumer that applied the answer,
//   never by owner + version: a no-op reply carries the version it loaded, which
//   must not adopt another write's commit.
//
// The page has one ledger (`getWriteLedger`); `createWriteLedger` is exported for
// tests. The project update gate (`project_update_gate.js`) reads it.
// ---------------------------------------------------------------------------

export const LEDGER_STATES = Object.freeze({
    PENDING: "pending",
    REPLIED: "replied",
    DEFERRED: "deferred",
    ADOPTED: "adopted",
    NOT_ADOPTED: "not_adopted",
});

const UNDECIDED = new Set([LEDGER_STATES.PENDING, LEDGER_STATES.REPLIED, LEDGER_STATES.DEFERRED]);

export function isUndecided(entry) {
    return !!entry && UNDECIDED.has(entry.state);
}

function defaultSameProject(first, second) {
    return !!first && !!second && String(first) === String(second);
}

export function createWriteLedger({
    cap = 512,
    sameProject = defaultSameProject,
    mintOwnerId = () => `owner-${Math.random().toString(16).slice(2)}-${Date.now().toString(36)}`,
} = {}) {
    const entries = new Map();
    const owners = new Map();
    const listeners = new Set();

    const notify = (requestId, entry) => {
        for (const listener of [...listeners]) {
            try {
                listener(requestId, entry);
            } catch (error) {
                console.warn("[Sonder] write ledger listener failed:", error);
            }
        }
    };
    const settle = (requestId, entry, state, extra = {}) => {
        if (!entry || entry.state === state) return false;
        if (entry.state === LEDGER_STATES.ADOPTED) return false;
        if (entry.state === LEDGER_STATES.NOT_ADOPTED && state !== LEDGER_STATES.ADOPTED) return false;
        entry.state = state;
        Object.assign(entry, extra);
        notify(requestId, entry);
        return true;
    };
    const evict = () => {
        while (entries.size > cap) {
            const [requestId, entry] = entries.entries().next().value;
            entries.delete(requestId);
            // Fail safe: an entry nobody can decide any more means "refresh".
            if (isUndecided(entry)) {
                entry.state = LEDGER_STATES.NOT_ADOPTED;
                notify(requestId, entry);
            }
        }
    };

    const ledger = {
        createOwner(label = "") {
            const owner = Object.freeze({ id: String(mintOwnerId()), label: String(label || "") });
            owners.set(owner.id, { owner, retired: false });
            return owner;
        },
        /** Settles every undecided write of the owner as not adopted, at once. */
        retireOwner(owner) {
            const record = owner && owners.get(owner.id);
            if (!record || record.retired) return;
            record.retired = true;
            for (const [requestId, entry] of entries) {
                if (entry.ownerId === owner.id && isUndecided(entry)) {
                    settle(requestId, entry, LEDGER_STATES.NOT_ADOPTED, { reason: "owner_retired" });
                }
            }
        },
        isLiveOwner(owner) {
            const record = owner && owners.get(owner.id);
            return !!record && !record.retired;
        },
        /** A physical attempt with an owner; an attempt without one is not recorded. */
        mint(requestId, owner, projectId = "") {
            const id = String(requestId || "");
            if (!id || !owner?.id) return null;
            const record = owners.get(owner.id);
            const entry = {
                requestId: id,
                ownerId: owner.id,
                projectId: String(projectId || ""),
                sentAt: Date.now(),
                state: LEDGER_STATES.PENDING,
                version: "",
                reads: null,
            };
            entries.set(id, entry);
            // A retired owner's write is undecidable from the start.
            if (!record || record.retired) entry.state = LEDGER_STATES.NOT_ADOPTED;
            evict();
            return entry;
        },
        get(requestId) {
            return entries.get(String(requestId || "")) || null;
        },
        /** The reply's headers arrived: 2xx with a version, or a failure. */
        replied(requestId, { ok, version = "" } = {}) {
            const entry = entries.get(String(requestId || ""));
            if (!entry) return;
            if (!ok || !version) {
                if (entry.state === LEDGER_STATES.PENDING || entry.state === LEDGER_STATES.REPLIED) {
                    settle(entry.requestId, entry, LEDGER_STATES.NOT_ADOPTED,
                        { reason: ok ? "no_version" : "failed" });
                }
                return;
            }
            if (!entry.version) entry.version = String(version);
            if (entry.state === LEDGER_STATES.PENDING) {
                settle(entry.requestId, entry, LEDGER_STATES.REPLIED);
            }
        },
        /** The request never answered (network error, abort). */
        failed(requestId) {
            const entry = entries.get(String(requestId || ""));
            if (entry && (entry.state === LEDGER_STATES.PENDING || entry.state === LEDGER_STATES.REPLIED)) {
                settle(entry.requestId, entry, LEDGER_STATES.NOT_ADOPTED, { reason: "failed" });
            }
        },
        /** The consumer applied this write's answer. Idempotent; wins over a rejection. */
        adopt(requestId) {
            const entry = entries.get(String(requestId || ""));
            if (!entry) return false;
            return settle(entry.requestId, entry, LEDGER_STATES.ADOPTED);
        },
        /**
         * The consumer did not apply the answer but scheduled reads that will. The
         * write is adopted once every named read applies at or after its committed
         * version, and not adopted when one ends without applying.
         */
        defer(requestId, reads = []) {
            const entry = entries.get(String(requestId || ""));
            if (!entry || !isUndecided(entry)) return false;
            const names = [...new Set((reads || []).map(String).filter(Boolean))];
            if (!names.length) return false;
            const pending = new Set(entry.reads ? [...entry.reads] : []);
            for (const name of names) pending.add(name);
            entry.reads = pending;
            if (entry.state !== LEDGER_STATES.DEFERRED) {
                settle(entry.requestId, entry, LEDGER_STATES.DEFERRED);
            } else {
                notify(entry.requestId, entry);
            }
            return true;
        },
        /** A read of `read` applied at `version` for this owner's project. */
        readApplied(owner, projectId, read, version = "") {
            if (!owner?.id || !read) return;
            const applied = String(version || "");
            for (const [requestId, entry] of entries) {
                if (entry.state !== LEDGER_STATES.DEFERRED || entry.ownerId !== owner.id) continue;
                if (!entry.reads?.has(read) || !sameProject(entry.projectId, projectId)) continue;
                // An older read cannot show this commit; the newer one it waits for will.
                if (entry.version && applied && applied < entry.version) continue;
                if (entry.version && !applied) continue;
                entry.reads.delete(read);
                if (!entry.reads.size) settle(requestId, entry, LEDGER_STATES.ADOPTED);
            }
        },
        /** A read of `read` ended without applying: its waiters are not adopted. */
        readEnded(owner, projectId, read) {
            if (!owner?.id || !read) return;
            for (const [requestId, entry] of entries) {
                if (entry.state !== LEDGER_STATES.DEFERRED || entry.ownerId !== owner.id) continue;
                if (!entry.reads?.has(read) || !sameProject(entry.projectId, projectId)) continue;
                settle(requestId, entry, LEDGER_STATES.NOT_ADOPTED, { reason: `read_ended:${read}` });
            }
        },
        subscribe(listener) {
            if (typeof listener !== "function") return () => {};
            listeners.add(listener);
            return () => listeners.delete(listener);
        },
        size() {
            return entries.size;
        },
    };
    return ledger;
}


// A version 4 UUID. The same as `session_ids.js::randomUuid` (getRandomValues on an
// insecure origin, where `crypto.randomUUID` is missing). Kept local because this
// module has no imports: tests and the tab pages load it on its own.
function randomUuid() {
    if (typeof globalThis.crypto?.randomUUID === "function") return globalThis.crypto.randomUUID();
    const values = new Uint8Array(16);
    if (typeof globalThis.crypto?.getRandomValues === "function") {
        globalThis.crypto.getRandomValues(values);
    } else {
        // No Web Crypto at all (no supported browser): still a well-formed id, so a
        // write is never refused for it; the server only uses it to tag a commit.
        for (let index = 0; index < values.length; index += 1) values[index] = Math.floor(Math.random() * 256);
    }
    values[6] = (values[6] & 0x0f) | 0x40;
    values[8] = (values[8] & 0x3f) | 0x80;
    const text = Array.from(values, (value) => value.toString(16).padStart(2, "0")).join("");
    return `${text.slice(0, 8)}-${text.slice(8, 12)}-${text.slice(12, 16)}-${text.slice(16, 20)}-${text.slice(20)}`;
}

// The page's ledger. Every physical write attempt sends a fresh UUID; an attempt
// minted with an owner is recorded here, its reply by the fetch patch, and the
// consumer that applies the answer adopts it by id.

const writeLedger = createWriteLedger({
    sameProject: (first, second) => sameProject(first, second),
    mintOwnerId: () => randomUuid(),
});

export function getWriteLedger() {
    return writeLedger;
}

/** One editor surface's identity for its writes. Retire it when the surface goes. */
export function createWriteOwner(label = "") {
    return writeLedger.createOwner(label);
}

export function retireWriteOwner(owner) {
    writeLedger.retireOwner(owner);
}

/** The consumer applied this write's answer (by the request id that answered). */
export function adoptWrite(requestId) {
    return writeLedger.adopt(requestId);
}

/** The consumer did not apply the answer but scheduled these reads, which will. */
export function deferWrite(requestId, reads) {
    return writeLedger.defer(requestId, reads);
}

/** A read of `read` applied at `version` for `owner`'s project. */
export function readApplied(owner, projectId, read, version = "") {
    writeLedger.readApplied(owner, normalizeProjectId(projectId), read, String(version || ""));
}

/** A read of `read` ended without applying: its deferred writes are not adopted. */
export function readEnded(owner, projectId, read) {
    writeLedger.readEnded(owner, normalizeProjectId(projectId), read);
}

function requestIdOf(input, init) {
    try {
        const own = new Headers(init?.headers || {}).get(REQUEST_ID_HEADER);
        if (own) return own;
        return input instanceof Request ? (input.headers.get(REQUEST_ID_HEADER) || "") : "";
    } catch (_) {
        return "";
    }
}

/**
 * The headers every physical write attempt carries: the gesture correlation the
 * enqueue site supplied, and a fresh request id. With an `owner`, the attempt is
 * recorded in the ledger so that editor can recognise its own commit.
 */
export function withMutationRequestDiagnostics(init = {}, attempt = 1, owner = null) {
    const headers = new Headers(init?.headers || {});
    if (!headers.has("X-Sonder-Gesture-Id")) {
        headers.set("X-Sonder-Gesture-Id", "");
    }
    if (!headers.has("X-Sonder-Gesture-Kind")) {
        headers.set("X-Sonder-Gesture-Kind", "unscoped");
    }
    if (!headers.has("X-Sonder-Mutation-Coalesced-Count")) {
        headers.set("X-Sonder-Mutation-Coalesced-Count", "1");
    }
    const requestId = randomUuid();
    headers.set(REQUEST_ID_HEADER, requestId);
    headers.set("X-Sonder-Gesture-Attempt", String(Math.max(1, Number(attempt) || 1)));
    if (owner) writeLedger.mint(requestId, owner);
    return { ...init, headers };
}

/** Set on every attempt `postProjectJsonWithReconcile` sends. */
export const WRITE_PATH_HEADER = "X-Sonder-Write-Path";

// ---------------------------------------------------------------------------
// The run cutoff's hooks (Run Marks the Cutoff, Part 1.2). This module has no
// imports, so the page's check (`run_cutoff.js`) installs itself here:
// * `openFloor(method, url)`: `postProjectJsonWithReconcile` opens one plain item
//   for an untagged run-reading call, spanning its retries (R10);
// * `observeSend(method, url, headers)` / `observeReply(token, response)`: the
//   fetch patch marks a tagged run-reading write sent and records its reply, keyed
//   by the header value; an untagged one that did not come through the helper gets
//   an item at send (the tripwire counts those);
// * `holdFor(method, url, headers)`: a promise a tagged write made after a Run
//   waits on before it is sent, until that run's pin (Part 2.4), or null.
// ---------------------------------------------------------------------------

export const EDIT_ID_HEADER = "X-Sonder-Edit-Id";
let cutoffHooks = null;

export function setRunCutoffHooks(hooks) {
    cutoffHooks = hooks && typeof hooks === "object" ? hooks : null;
}

/**
 * A plain cutoff item for a run-reading request a caller will send later (a
 * queued asset sync), opened now so a Run sealed meanwhile waits for it; null
 * when the route is not run-reading or no check is installed. The caller sends
 * its headers and ends it.
 */
export function openRunReadingItem(method, url) {
    try {
        return cutoffHooks?.openFor?.(method, url) || null;
    } catch (_error) {
        return null;
    }
}

/** The request id an init built by `withMutationRequestDiagnostics` sends, or "". */
export function mutationRequestIdOf(init) {
    return requestIdOf(null, init);
}

// Record the reply of an owned attempt. Idempotent: the fetch patch and
// `fetchProjectJson` may both see the same response.
function recordWriteReply(requestId, response, projectId) {
    const entry = requestId ? writeLedger.get(requestId) : null;
    if (!entry) return;
    if (!entry.projectId && projectId) entry.projectId = normalizeProjectId(projectId);
    writeLedger.replied(requestId, {
        ok: !!response?.ok,
        version: response?.headers?.get?.("X-Sonder-Project-Modified-At") || "",
    });
}

function associateProjectIds(firstProjectId, secondProjectId) {
    const first = normalizeProjectId(firstProjectId);
    const second = normalizeProjectId(secondProjectId);
    if (!first || !second || first === second) return;
    const aliases = new Set([
        first,
        second,
        ...(projectAliases.get(first) || []),
        ...(projectAliases.get(second) || []),
    ]);
    for (const projectId of aliases) {
        projectAliases.set(projectId, aliases);
    }
    shareCertificateStore(aliases);
}

/**
 * Whether two project ids name the same project: equal, or known aliases (the
 * canonical project UUID and the folder basename).
 */
export function sameProject(firstProjectId, secondProjectId) {
    const first = normalizeProjectId(firstProjectId);
    const second = normalizeProjectId(secondProjectId);
    if (!first || !second) return false;
    return first === second || !!projectAliases.get(first)?.has(second);
}

// ---------------------------------------------------------------------------
// Change certificates
//
// The server attaches a certificate to a committed scene edit saying which of
// two reads -- the live prompt compile and the Reference bridge read -- that one
// version transition can change (`server/change_certificates.py`). Consumers
// holding a result read at version A may keep it at version B only when an
// UNINTERRUPTED chain of certificates leads from A to B and none of them flags
// their read for their scene. Every doubt -- a missing, malformed, conflicting,
// evicted or discontinuous certificate -- answers "refresh". Certificates are
// ephemeral and page-local; nothing here is persisted.
// ---------------------------------------------------------------------------

const CERTIFICATE_SCHEMA = 1;
const CERTIFICATE_HEADER = "X-Sonder-Change-Certificate";
// Transitions retained per project. Eviction only ever costs a refresh.
const MAX_CERTIFIED_TRANSITIONS = 32;
const CONFLICTED = Symbol("conflicted certificate");
const certificateStores = new Map();

function newCertificateStore() {
    return { transitions: new Map() };
}

function certificateStoreFor(projectId) {
    const normalized = normalizeProjectId(projectId);
    if (!normalized) return null;
    let store = certificateStores.get(normalized);
    if (!store) {
        store = newCertificateStore();
        for (const alias of projectAliases.get(normalized) || [normalized]) {
            certificateStores.set(alias, store);
        }
        certificateStores.set(normalized, store);
    }
    return store;
}

function shareCertificateStore(aliases) {
    const distinct = new Set();
    for (const alias of aliases) {
        const store = certificateStores.get(alias);
        if (store) distinct.add(store);
    }
    // Two ids that each carried their own history are now one project. Their
    // chains were recorded against separate keys and cannot be proven
    // continuous with each other, so continuity restarts rather than merges.
    const populated = [...distinct].filter((store) => store.transitions.size > 0);
    const shared = populated.length > 1 ? newCertificateStore()
        : (populated[0] || [...distinct][0] || newCertificateStore());
    for (const alias of aliases) certificateStores.set(alias, shared);
}

function clearCertificates(projectId) {
    const normalized = normalizeProjectId(projectId);
    for (const alias of projectAliases.get(normalized) || [normalized]) {
        const store = certificateStores.get(alias);
        if (store) store.transitions.clear();
    }
}

function validCertificate(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) return false;
    if (value.schema !== CERTIFICATE_SCHEMA) return false;
    for (const key of ["project_id", "scene_id", "base_modified_at", "modified_at"]) {
        if (typeof value[key] !== "string" || !value[key]) return false;
    }
    if (typeof value.prompt !== "boolean" || typeof value.bridge !== "boolean") return false;
    // Versions are ISO timestamps, so string order is time order; a
    // certificate must describe a transition forwards.
    return value.base_modified_at < value.modified_at;
}

/**
 * Record one server certificate. `reportedVersion` is the version the same
 * response or event reported; a certificate for any other result version is
 * rejected. Returns true when the certificate was accepted (or was already held).
 */
export function registerChangeCertificate(certificate, { projectId = "", reportedVersion = "" } = {}) {
    if (!validCertificate(certificate)) return false;
    if (reportedVersion && String(reportedVersion) !== certificate.modified_at) return false;
    associateProjectIds(projectId, certificate.project_id);
    const store = certificateStoreFor(projectId || certificate.project_id);
    if (!store) return false;
    const record = {
        scene_id: certificate.scene_id,
        modified_at: certificate.modified_at,
        prompt: certificate.prompt,
        bridge: certificate.bridge,
    };
    const existing = store.transitions.get(certificate.base_modified_at);
    if (existing === CONFLICTED) return false;
    if (existing) {
        const same = existing.scene_id === record.scene_id
            && existing.modified_at === record.modified_at
            && existing.prompt === record.prompt && existing.bridge === record.bridge;
        // The same transition described twice with different content means
        // neither can be trusted; the base stays poisoned until a reset.
        if (!same) store.transitions.set(certificate.base_modified_at, CONFLICTED);
        return same;
    }
    store.transitions.set(certificate.base_modified_at, record);
    while (store.transitions.size > MAX_CERTIFIED_TRANSITIONS) {
        store.transitions.delete(store.transitions.keys().next().value);
    }
    return true;
}

/** Register the certificate a `project_updated` websocket event carries, if any. */
export function registerChangeCertificateFromEvent(event) {
    if (!event || typeof event !== "object" || !event.change) return false;
    return registerChangeCertificate(event.change, {
        projectId: event.project_id || "",
        reportedVersion: event.modified_at || "",
    });
}

function registerChangeCertificateFromResponse(response, projectId, reportedVersion) {
    const raw = response?.headers?.get?.(CERTIFICATE_HEADER) || "";
    if (!raw) return;
    try {
        registerChangeCertificate(JSON.parse(raw), { projectId, reportedVersion });
    } catch (_error) {
        // A malformed certificate is no certificate: consumers refresh.
    }
}

/**
 * Whether a result read at `fromVersion` still answers at `toVersion` for
 * `dependency` ("prompt" | "bridge") on `sceneId`: true only when certificates
 * chain from one to the other without a gap and none flags that dependency on
 * that scene. A transition on another scene is scene-confined by construction.
 */
export function certifiedUnchanged({ projectId, sceneId, fromVersion, toVersion, dependency } = {}) {
    if (dependency !== "prompt" && dependency !== "bridge") return false;
    const from = String(fromVersion || "");
    const to = String(toVersion || "");
    const scene = String(sceneId || "");
    if (!from || !to || !scene) return false;
    if (from === to) return true;
    if (from > to) return false;
    const store = certificateStores.get(normalizeProjectId(projectId));
    if (!store) return false;
    let version = from;
    for (let step = 0; step <= MAX_CERTIFIED_TRANSITIONS; step += 1) {
        const transition = store.transitions.get(version);
        if (!transition || transition === CONFLICTED) return false;
        if (transition.scene_id === scene && transition[dependency] !== false) return false;
        version = transition.modified_at;
        if (version === to) return true;
        if (version > to) return false;
    }
    return false;
}

/**
 * Whether a project-version notice owes a held bridge read a re-read.
 *
 * `accepted` is the `{url, version}` the consumer last applied, `context` the
 * `{url, projectId, sceneId}` it would read now, `notice` the
 * `{projectId, modifiedAt}` announced. Returns `{refresh, accepted}`: store the
 * returned `accepted`, which advances to the notice's version when certificates
 * prove `dependency` unchanged, so the next notice needs only later
 * certificates. Another project's notice never refreshes. Every doubt does:
 * no held read, a different URL, a missing version, a broken chain, or a
 * `dependency` no certificate covers (an ungated read).
 * Lives here, not beside the coordinator, so it shares this module's
 * certificate store with every consumer.
 */
export function versionStillAnswers(accepted, context, notice = {}, dependency = "") {
    const projectId = String(notice?.projectId || "");
    const modifiedAt = String(notice?.modifiedAt || "");
    if (!context?.url) return { refresh: true, accepted };
    if (projectId && !sameProject(context.projectId, projectId)) {
        return { refresh: false, accepted };
    }
    if (!accepted?.version || accepted.url !== context.url || !modifiedAt) {
        return { refresh: true, accepted };
    }
    if (!certifiedUnchanged({
        projectId: context.projectId, sceneId: context.sceneId,
        fromVersion: accepted.version, toVersion: modifiedAt, dependency,
    })) return { refresh: true, accepted };
    return { refresh: false, accepted: { ...accepted, version: modifiedAt } };
}

export function projectIdFromUrl(url) {
    const match = String(url || "").match(/\/sonder-editor\/project\/([^/?#]+)/);
    return match ? decodeURIComponent(match[1]) : "";
}

/**
 * Observe durable project-version movement. Every mutation response passes
 * through the version map, so this is the one page-level signal that catches
 * same-tab and cross-tab project writes alike — graph-side surfaces that cache
 * project-derived shape subscribe here instead of opening their own socket.
 * Returns an unsubscribe function. Listener errors never reach the caller.
 */
export function onProjectVersionChanged(callback) {
    if (typeof callback !== "function") return () => {};
    projectVersionListeners.add(callback);
    return () => projectVersionListeners.delete(callback);
}

function emitProjectVersionChanged(projectId, modifiedAt) {
    for (const listener of [...projectVersionListeners]) {
        try {
            listener(projectId, modifiedAt);
        } catch (error) {
            console.warn("[Sonder] project version listener failed:", error);
        }
    }
}

export function rememberProjectVersion(projectId, modifiedAt) {
    const normalizedProjectId = normalizeProjectId(projectId);
    if (!normalizedProjectId || !modifiedAt) return;
    // Monotonic (mutation-integrity F3): the fetch patch records versions from
    // EVERY response including GETs, so an out-of-order stale GET response must
    // never move the map backwards (it would regress If-Match headers and
    // defeat version-gated apply checks). modified_at is an ISO timestamp —
    // lexicographic compare is order-correct, incl. the zero-microsecond
    // short form. Legitimate backward jumps use resetProjectVersion through
    // the stale-response breaker or lower-actual 409 recovery path below.
    const next = String(modifiedAt);
    const current = projectVersions.get(normalizedProjectId) || "";
    if (current && next < current) return;
    projectVersions.set(normalizedProjectId, next);
    if (next !== current) emitProjectVersionChanged(normalizedProjectId, next);
}

export function resetProjectVersion(projectId, modifiedAt) {
    const normalizedProjectId = normalizeProjectId(projectId);
    if (!normalizedProjectId || !modifiedAt) return;
    const next = String(modifiedAt);
    const aliases = projectAliases.get(normalizedProjectId) || new Set([normalizedProjectId]);
    let changed = false;
    for (const alias of aliases) {
        changed = changed || (projectVersions.get(alias) || "") !== next;
        projectVersions.set(alias, next);
    }
    // A backward jump means the map was ahead of the server; no chain recorded
    // against those versions can be trusted to connect to what follows.
    clearCertificates(normalizedProjectId);
    if (changed) emitProjectVersionChanged(normalizedProjectId, next);
}

export function createStaleReplayGovernor() {
    let activeProjectId = "";
    let servedVersion = "";
    let consecutiveRejections = 0;

    const reset = (projectId = "") => {
        activeProjectId = normalizeProjectId(projectId);
        servedVersion = "";
        consecutiveRejections = 0;
    };

    return {
        reject(projectId, rawServedVersion) {
            const normalizedProjectId = normalizeProjectId(projectId);
            const nextServedVersion = String(rawServedVersion || "");
            if (normalizedProjectId !== activeProjectId) {
                reset(normalizedProjectId);
            }
            if (nextServedVersion === servedVersion) {
                consecutiveRejections += 1;
            } else {
                servedVersion = nextServedVersion;
                consecutiveRejections = 1;
            }
            if (consecutiveRejections > STALE_REPLAY_DELAYS_MS.length) {
                const rejectionCount = consecutiveRejections;
                reset(normalizedProjectId);
                return { action: "accept", rejectionCount };
            }
            return {
                action: "retry",
                delayMs: STALE_REPLAY_DELAYS_MS[consecutiveRejections - 1],
                rejectionCount: consecutiveRejections,
            };
        },
        reset,
    };
}

export function rememberProjectVersionFromPayload(payload, fallbackProjectId = "") {
    if (!payload || typeof payload !== "object") return;
    const project = payload.project && typeof payload.project === "object" ? payload.project : payload;
    const projectId = normalizeProjectId(project.project_id);
    const fallback = normalizeProjectId(fallbackProjectId);
    associateProjectIds(projectId, fallback);
    if (project.modified_at && projectId) {
        rememberProjectVersion(projectId, project.modified_at);
    }
    if (project.modified_at && fallback && fallback !== projectId) {
        rememberProjectVersion(fallback, project.modified_at);
    }
}

export function rememberProjectVersionFromResponse(response, fallbackProjectId = "") {
    if (!response?.headers) return;
    const headerProjectId = response.headers.get?.("X-Sonder-Project-Id") || "";
    const headerModifiedAt = response.headers.get?.("X-Sonder-Project-Modified-At") || "";
    const projectId = normalizeProjectId(headerProjectId);
    const fallback = normalizeProjectId(fallbackProjectId);
    associateProjectIds(projectId, fallback);
    // Before the version is remembered: remembering it notifies consumers, and
    // they must be able to see the certificate for the transition they are told of.
    registerChangeCertificateFromResponse(response, fallback || projectId, headerModifiedAt);
    if (headerModifiedAt) {
        if (projectId) rememberProjectVersion(projectId, headerModifiedAt);
        if (fallback && fallback !== projectId) rememberProjectVersion(fallback, headerModifiedAt);
    }
}

export function getProjectVersion(projectId) {
    return projectVersions.get(normalizeProjectId(projectId)) || "";
}

function withProjectVersionHeader(input, init = {}, fallbackProjectId = "") {
    const requestUrl = typeof input === "string" ? input : input?.url;
    const method = String(init?.method || input?.method || "GET").toUpperCase();
    const projectId = normalizeProjectId(fallbackProjectId || projectIdFromUrl(requestUrl));
    let nextInit = init || {};

    if (projectId && methodIsMutating(method)) {
        const version = getProjectVersion(projectId);
        if (version) {
            const headers = new Headers(input instanceof Request ? input.headers : undefined);
            new Headers(nextInit.headers || {}).forEach((value, key) => headers.set(key, value));
            if (!headers.has("If-Match")) {
                headers.set("If-Match", version);
                nextInit = { ...nextInit, headers };
            }
        }
    }

    return { init: nextInit, projectId };
}

async function parseResponsePayload(response) {
    const text = await response.text();
    if (!text) return null;
    try {
        return JSON.parse(text);
    } catch (_error) {
        return text;
    }
}

export async function fetchProjectJson(input, init = {}, { projectId: fallbackProjectId = "" } = {}) {
    const { init: nextInit, projectId } = withProjectVersionHeader(input, init, fallbackProjectId);
    const requestId = requestIdOf(input, nextInit);
    let response;
    try {
        response = await fetch(input, nextInit);
    } catch (error) {
        if (requestId) writeLedger.failed(requestId);
        if (error && typeof error === "object") error.requestId = requestId;
        throw error;
    }
    recordWriteReply(requestId, response, projectId);
    rememberProjectVersionFromResponse(response, projectId);
    let payload;
    try {
        payload = await parseResponsePayload(response);
    } catch (error) {
        // Headers, then a body that broke: the editor cannot apply an answer it
        // never read, so the commit (if any) is not adopted.
        if (requestId) writeLedger.failed(requestId);
        if (error && typeof error === "object") error.requestId = requestId;
        throw error;
    }
    if (!response.ok) {
        throw projectErrorFromAnswer(response.status, payload, requestId, projectId);
    }
    if (payload && typeof payload === "object") {
        rememberProjectVersionFromPayload(payload, projectId);
    }

    return { response, payload, requestId };
}

/**
 * What a refused version check says to the user: the one sentence for it. The
 * server's body names only the code, and every poster that shows `error.message`
 * would otherwise print `project_version_conflict` (validation fixes Phase 2.1).
 * The editor's per-context variants (`PROJECT_ERROR_MESSAGES`) default to it.
 */
export const PROJECT_VERSION_CONFLICT_MESSAGE =
    "The project changed elsewhere before this could be saved. Try again.";

/**
 * The error a non-2xx project answer throws, from its status and body. Shared by
 * `fetchProjectJson` and an answer learned later from a request receipt (Rollback
 * Phase 4a), so both read the same: it records the version the body carries first,
 * as an answer does, so a stored conflict heals the version map too. A version
 * conflict's message is a sentence, never its code; `code`, `payload` and the
 * versions keep the machine facts.
 */
export function projectErrorFromAnswer(status, payload, requestId = "", projectId = "") {
    if (payload && typeof payload === "object") {
        rememberProjectVersionFromPayload(payload, projectId);
    }
    const versionConflict = status === 409 && payload?.code === "project_version_conflict";
    const message = versionConflict
        ? PROJECT_VERSION_CONFLICT_MESSAGE
        : payload && typeof payload === "object"
            ? (payload.error || payload.message || `Request failed: ${status}`)
            : (payload || `Request failed: ${status}`);
    const error = new Error(message);
    error.status = status;
    error.payload = payload;
    error.requestId = requestId;
    if (versionConflict) {
        error.code = "project_version_conflict";
        error.expectedModifiedAt = payload.expected_modified_at || "";
        error.actualModifiedAt = payload.actual_modified_at || "";
        error.project = payload.project || null;
    }
    return error;
}

/**
 * The server's own words for a refused project write, for a notice's detail: a
 * version conflict's sentence (its body's `error` is only the code), else the
 * body's `error`, else the error's message (validation fixes Phase 2.1).
 */
export function projectErrorDetail(error) {
    if (!error) return null;
    if (error.code === "project_version_conflict") return error.message || PROJECT_VERSION_CONFLICT_MESSAGE;
    const payload = error.payload && typeof error.payload === "object" ? error.payload : null;
    return payload?.error || error.message || null;
}

/**
 * Whether a failed write may have committed: no answer at all (no `status`), a 5xx
 * other than the project-busy 503 (which publishes nothing), or the server's
 * `request_superseded` 409, which says the request id was already seen.
 */
export function isUnknownWriteOutcome(error) {
    if (!error || typeof error !== "object") return false;
    const status = error.status;
    if (!Number.isInteger(status)) return true;
    if (status >= 500) return !(status === 503 && error.payload?.code === "project_busy");
    return status === 409 && error.payload?.code === "request_superseded";
}

/**
 * A commit learned from its request receipt instead of its lost reply: what the
 * reply's headers would have recorded. The certificate first, then the ledger
 * entry's version (it fills the version and moves no settled state), then the map.
 */
export function recordReceiptCommit(requestId, projectId, { version = "", certificate = null } = {}) {
    const committed = String(version || "");
    if (certificate && committed) {
        registerChangeCertificate(certificate, { projectId, reportedVersion: committed });
    }
    if (requestId) writeLedger.replied(requestId, { ok: true, version: committed });
    if (committed) rememberProjectVersion(projectId, committed);
}

// Versioned project write with immediate heal-and-retry from the 409 body.
// Unlike the scenes/queue governor (blind timed backoff for GETs that only learn
// staleness from a header), a versioned POST receives a 409 whose body already
// carries `actual_modified_at` plus the four-key project healing projection,
// so it can adopt the correct version and retry at once. Returns fetchProjectJson's `{ response, payload }`
// plus an `attempts` count so callers can emit reconcile diagnostics, and the
// `requestId` of the attempt that answered: the id its consumer adopts.
// `owner` (one editor surface, `createWriteOwner`) records every attempt in the
// write ledger; a retry keeps it.
// `resolveLostReply(error)` (opt-in, Rollback Phase 4a) is asked when an attempt
// failed in a way that may have committed (`isUnknownWriteOutcome`) and names its
// request id. It returns `{payload, version}` for a commit learned from the
// request's receipt (the result is then `fromReceipt`), or throws: an answer
// learned that way (a refusal) goes through the same retry decision as one that
// arrived, and any other error ends the write.
export async function postProjectJsonWithReconcile(
    url,
    init = {},
    {
        projectId = "", retryOnConflict = true, maxAttempts = 2, owner = null,
        resolveLostReply = null,
    } = {},
) {
    // A caller's own `If-Match` is the version its body was derived from. A
    // retry re-sends the same init, so it would send that version again and be
    // refused again: the caller re-derives from the conflict instead (write
    // pipeline Phase 3). `_runSceneMutation` already turns retry off for one.
    const callerIfMatch = new Headers(init?.headers || {}).get("If-Match") || "";
    // The run cutoff's floor (R10): an untagged run-reading call is one plain item
    // for all its attempts. A write a queue slot or gesture registered carries its
    // edit id already and opens nothing here.
    const floorItem = cutoffHooks && !new Headers(init?.headers || {}).has(EDIT_ID_HEADER)
        ? cutoffHooks.openFloor?.(String(init?.method || "GET"), url) || null : null;
    try {
        return await postAttempts();
    } finally {
        floorItem?.end?.();
    }

    async function postAttempts() {
        let attempt = 0;
        while (true) {
            attempt += 1;
            // A retry is another physical request, not another user gesture. Keep
            // the gesture headers supplied by the enqueue site, but mint request
            // identity and attempt ordinal here for every actual send.
            const attemptInit = withMutationRequestDiagnostics(init, attempt, owner);
            // Every attempt says it came through the shared conflict handling (write
            // pipeline Phase 5): the runtime tripwire counts writes without it. No CORS
            // or CSP middleware reads custom headers, and the server ignores it.
            attemptInit.headers.set(WRITE_PATH_HEADER, "shared");
            if (floorItem) {
                for (const [name, value] of Object.entries(floorItem.headers?.() || {})) attemptInit.headers.set(name, value);
            }
            const explicitIfMatch = new Headers(attemptInit.headers || {}).get("If-Match") || "";
            const sentVersion = String(explicitIfMatch || getProjectVersion(projectId) || "")
                .replace(/^W\//, "")
                .replace(/^"|"$/g, "");
            try {
                const result = await fetchProjectJson(url, attemptInit, { projectId });
                return { ...result, attempts: attempt };
            } catch (caught) {
                let error = caught;
                if (typeof resolveLostReply === "function" && error?.requestId
                        && isUnknownWriteOutcome(error)) {
                    try {
                        const learned = await resolveLostReply(error);
                        return {
                            payload: learned?.payload ?? null,
                            requestId: error.requestId,
                            version: String(learned?.version || ""),
                            fromReceipt: true,
                            attempts: attempt,
                        };
                    } catch (resolved) {
                        error = resolved;
                    }
                }
                if (
                    retryOnConflict
                    && !callerIfMatch
                    && error?.code === "project_version_conflict"
                    && attempt < maxAttempts
                ) {
                    // fetchProjectJson already forward-adopted the 409's version
                    // (monotonic). A *lower* actual means the client map is poisoned
                    // ahead of the server, so force it back across both aliases. The
                    // fetch patch restamps If-Match from the healed map on the retry.
                    const actualVersion = String(error.actualModifiedAt || "");
                    if (actualVersion && sentVersion && actualVersion < sentVersion) {
                        resetProjectVersion(projectId, actualVersion);
                    }
                    if (error.project) {
                        rememberProjectVersionFromPayload(error.project, projectId);
                    }
                    continue;
                }
                throw error;
            }
        }
    }
}

export function installProjectVersionFetchPatch() {
    if (fetchPatchInstalled || typeof window === "undefined" || typeof window.fetch !== "function") return;
    fetchPatchInstalled = true;
    const nativeFetch = window.fetch.bind(window);

    window.fetch = async (input, init = {}) => {
        const requestUrl = typeof input === "string" ? input : input?.url;
        const method = String(init?.method || input?.method || "GET").toUpperCase();
        // Run cutoff holds (Part 2.4): a tagged write made after a Run waits for that
        // run's pin here when no queue held it, before its version is stamped, so it
        // carries the version the pre-click writes left.
        if (cutoffHooks?.holdFor && methodIsMutating(method)) {
            let held = null;
            try {
                const headers = new Headers(input instanceof Request ? input.headers : undefined);
                new Headers(init?.headers || {}).forEach((value, key) => headers.set(key, value));
                held = cutoffHooks.holdFor(method, requestUrl, headers) || null;
            } catch (error) {
                console.warn("[Sonder] run cutoff could not check a write's hold:", error);
            }
            if (held) await held;
        }
        let { init: nextInit, projectId } = withProjectVersionHeader(input, init);
        // An owned write attempt learns its reply here, whichever helper sent it.
        const requestId = methodIsMutating(method) ? requestIdOf(input, nextInit) : "";
        const entry = requestId ? writeLedger.get(requestId) : null;
        if (entry && !entry.projectId && projectId) entry.projectId = projectId;
        // The run cutoff (Part 1.2): a run-reading write is marked sent and its reply
        // recorded by the edit id its headers carry; an untagged one not sent through
        // the shared helper gets an item here, and its headers.
        let cutoffToken = null;
        if (cutoffHooks && methodIsMutating(method)) {
            try {
                const headers = new Headers(input instanceof Request ? input.headers : undefined);
                new Headers(nextInit?.headers || {}).forEach((value, key) => headers.set(key, value));
                cutoffToken = cutoffHooks.observeSend?.(method, requestUrl, headers) || null;
                // The floor's headers, or a unit's write slot made an ordinal.
                if (cutoffToken?.changed) nextInit = { ...nextInit, headers };
            } catch (error) {
                console.warn("[Sonder] run cutoff could not observe a write:", error);
            }
        }

        let response;
        try {
            response = await nativeFetch(input, nextInit);
        } catch (error) {
            if (entry) writeLedger.failed(requestId);
            if (cutoffToken) cutoffHooks?.observeReply?.(cutoffToken, null);
            throw error;
        }
        if (cutoffToken) cutoffHooks?.observeReply?.(cutoffToken, response);
        if (entry) recordWriteReply(requestId, response, projectId);
        if (projectId) {
            rememberProjectVersionFromResponse(response, projectId);
            response.clone().json()
                .then((payload) => rememberProjectVersionFromPayload(payload, projectId))
                .catch(() => {});
        }
        return response;
    };
}
