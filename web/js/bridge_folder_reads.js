// The folder list the Save Bridge pickers suggest, read once for every bridge of
// a project. The server answers `assets/folders` with a full project load under
// the project's lock, so one request per bridge and trigger held that lock and
// the browser's six connections for minutes on a large project.
//
// One request is in flight per project. Its answer is reused briefly while the
// page knows of no newer project version; a commit this page never hears of is
// covered by the time bound alone. Everything here is ephemeral.

const REUSE_MS = 5000;

export function createBridgeFolderReads({
    fetchFolders,
    getVersion = () => "",
    now = () => performance.now(),
    reuseMs = REUSE_MS,
}) {
    const projects = new Map();

    // Versions are ISO timestamps, so string order is time order.
    const movedPast = (projectId, version) => String(getVersion(projectId) || "") > version;

    function read(projectId) {
        if (!projectId) return Promise.resolve([]);
        let slot = projects.get(projectId);
        if (!slot) projects.set(projectId, slot = { held: null, flight: null, next: null });

        const { held, flight } = slot;
        if (held && now() - held.at < reuseMs && !movedPast(projectId, held.version)) {
            return Promise.resolve(held.folders);
        }
        if (flight) {
            if (!movedPast(projectId, flight.version)) return flight.promise;
            // The project moved after this was sent, so its answer may predate the
            // change. Ask again after it, once for everyone who is waiting; the
            // answer in hand serves if it turns out to be current.
            slot.next ||= flight.promise.catch(() => {}).then(() => {
                slot.next = null;
                return read(projectId);
            });
            return slot.next;
        }

        const sent = { version: String(getVersion(projectId) || ""), promise: null };
        slot.flight = sent;
        sent.promise = new Promise((resolve) => resolve(fetchFolders(projectId)))
            .then(({ folders, version }) => {
                slot.held = { folders, version: String(version || ""), at: now() };
                return folders;
            })
            .finally(() => { slot.flight = null; });
        return sent.promise;
    }

    return read;
}
