// The Sonder App's jobs as a page asks for them (server/job_line.py): one list on the
// server, for every project and page. DOM-free. Changes come back in the App's own
// status; the Launcher, which has none, reads the list.

const BASE = "/sonder-editor/sdk/jobs";
// A read that hangs is given up, or the page would never ask again. A change is not: it
// may still happen.
const READ_FOR_MS = 15000;

/**
 * @param {Function} request  (path, init) => Promise<Response>, the page's own fetch
 */
export function createJobsClient(request) {
    /** Resolves to { ok, status, payload }; never throws. */
    async function ask(path, body = null) {
        try {
            const response = await request(path, body === null ? { cache: "no-store", signal: globalThis.AbortSignal?.timeout?.(READ_FOR_MS) } : {
                method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
            });
            const payload = await response.json().catch((err) => {
                if (body === null) throw err; // given up halfway: that is no empty list
                return {};
            });
            return { ok: !!response.ok && payload.ok !== false, status: response.status, payload };
        } catch (err) {
            return { ok: false, status: 0, payload: { code: "network", error: String(err?.message || err) } };
        }
    }
    return {
        list: () => ask(BASE),
        /** The list without its jobs: how many, whether paused, what it has to report. */
        summary: () => ask(`${BASE}?summary=1`),
        /** The running job still finishes. */
        pause: () => ask(`${BASE}/pause`, {}),
        resume: () => ask(`${BASE}/resume`, {}),
        /** Exactly these: a job added since the user looked is never touched. */
        cancel: (ids) => ask(`${BASE}/cancel`, { ids }),
        /** Waiting or failed ones; a job that has started is refused (`job_running`). */
        remove: (ids) => ask(`${BASE}/remove`, { ids }),
        /** Failed ones again, at the end, under new ids: `{ renamed: { old: new } }`. */
        retry: (ids) => ask(`${BASE}/retry`, { ids }),
        /** Before another job, or last (`before` null). */
        move: (id, before) => ask(`${BASE}/${encodeURIComponent(id)}/move`, { before }),
        /** The user has read what the list had to say (a damaged list, a copied one). */
        dismissNotice: () => ask(`${BASE}/dismiss`, {}),
    };
}
