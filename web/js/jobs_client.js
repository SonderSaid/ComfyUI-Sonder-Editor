// The Sonder App's jobs as a page asks for them (server/job_line.py): one list on the
// server, for every project and page. DOM-free. Changes come back in the App's own
// status; the Launcher, which has none, reads the list.

const BASE = "/sonder-editor/sdk/jobs";

/**
 * @param {Function} request  (path, init) => Promise<Response>, the page's own fetch
 */
export function createJobsClient(request) {
    /** Resolves to { ok, status, payload }; never throws. */
    async function ask(path, body = null) {
        try {
            const response = await request(path, body === null ? { cache: "no-store" } : {
                method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
            });
            const payload = await response.json().catch(() => ({}));
            return { ok: !!response.ok && payload.ok !== false, status: response.status, payload };
        } catch (err) {
            return { ok: false, status: 0, payload: { code: "network", error: String(err?.message || err) } };
        }
    }
    return {
        list: () => ask(BASE),
        resume: () => ask(`${BASE}/resume`, {}),
        /** Exactly these: a job added since the user looked is never touched. */
        cancel: (ids) => ask(`${BASE}/cancel`, { ids }),
        /** The user has read what the list had to say (a damaged list, a copied one). */
        dismissNotice: () => ask(`${BASE}/dismiss`, {}),
    };
}
