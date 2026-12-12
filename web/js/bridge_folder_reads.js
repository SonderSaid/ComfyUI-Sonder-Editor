// The folder list the Save Bridge pickers suggest, read once for every bridge of
// a project. The server answers `assets/folders` with a full project load under
// the project's lock, so one request per bridge and trigger held that lock and
// the browser's six connections for minutes on a large project.
//
// One request is in flight per project. Its answer is reused briefly while the
// page knows of no newer project version; a commit this page never hears of is
// covered by the time bound alone. Everything here is ephemeral.
//
// `read(projectId, { fresh: true })` takes only an answer to a request sent after
// the call (validation fixes Phase 2.4): a run that registered a new folder label
// makes one such read, so every picker of the project lists it before its first
// click (`bridgePickersMissTheirFolder` decides whether a run needs it).

const REUSE_MS = 5000;

export function createBridgeFolderReads({
    fetchFolders,
    getVersion = () => "",
    now = () => performance.now(),
    reuseMs = REUSE_MS,
}) {
    const projects = new Map();
    // Requests sent so far; each held answer and flight carries its own number.
    let sends = 0;

    // Versions are ISO timestamps, so string order is time order.
    const movedPast = (projectId, version) => String(getVersion(projectId) || "") > version;

    // `after`: an answer counts only if its request was sent after this many sends.
    // `fresh`: a fresh read in flight serves too, so fresh readers share one read.
    function readAfter(projectId, after, fresh) {
        let slot = projects.get(projectId);
        if (!slot) {
            projects.set(projectId, slot = { held: null, flight: null, next: null, nextAfter: 0, nextFresh: false });
        }

        const { held, flight } = slot;
        if (held && held.seq > after && now() - held.at < reuseMs && !movedPast(projectId, held.version)) {
            return Promise.resolve(held.folders);
        }
        if (flight) {
            const serves = flight.seq > after || (fresh && flight.fresh);
            if (serves && !movedPast(projectId, flight.version)) return flight.promise;
            // The project moved after this was sent, so its answer may predate the
            // change, or a fresh read asked for an answer sent after it. Ask again
            // after it, once for everyone who is waiting, for the strictest of them;
            // the answer in hand serves if it turns out to be current.
            slot.nextAfter = Math.max(slot.nextAfter, after);
            slot.nextFresh ||= fresh;
            slot.next ||= flight.promise.catch(() => {}).then(() => {
                const [strictest, wasFresh] = [slot.nextAfter, slot.nextFresh];
                slot.next = null;
                slot.nextAfter = 0;
                slot.nextFresh = false;
                return readAfter(projectId, strictest, wasFresh);
            });
            return slot.next;
        }

        sends += 1;
        const sent = { seq: sends, fresh, version: String(getVersion(projectId) || ""), promise: null };
        slot.flight = sent;
        sent.promise = new Promise((resolve) => resolve(fetchFolders(projectId)))
            .then(({ folders, version }) => {
                slot.held = { folders, version: String(version || ""), at: now(), seq: sent.seq };
                return folders;
            })
            .finally(() => { slot.flight = null; });
        return sent.promise;
    }

    return function read(projectId, { fresh = false } = {}) {
        if (!projectId) return Promise.resolve([]);
        return readAfter(projectId, fresh ? sends : 0, !!fresh);
    };
}

/**
 * Whether a run left a Save Bridge picker whose committed folder label its last
 * read did not list: the run registered that label, so the project's list is
 * stale. `pickers`: `[{ value, listed }]`, `value` the committed label (normalized;
 * blank is Root), `listed` the folders its last read answered (null if none did).
 * A run into existing folders needs no read.
 */
export function bridgePickersMissTheirFolder(pickers) {
    return (pickers || []).some(({ value, listed }) => {
        const label = String(value || "");
        if (!label) return false;
        return !Array.isArray(listed) || !listed.includes(label);
    });
}
