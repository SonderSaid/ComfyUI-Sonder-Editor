// The Launcher's Jobs: the header button, the panel behind it (`jobs_panel.js`), the
// notices (`jobs_notice.js`) as bars under the header, where they don't cover **Open** as a
// toast would, and the reads behind them (the open panel reads for itself). The Launcher has no live
// connection, so it asks: often while jobs exist, seldom otherwise, never while nobody can
// see it.
//
// Module contract: the host (`sdk_landing.js`) brings the request, places `button` and
// `notices` and hears every answer; this module owns them, the timer, its listeners and the
// panel.
// Nothing happens on import; `destroy()` takes everything away.

import { createJobsClient } from './jobs_client.js';
import { createJobsNotice } from './jobs_notice.js';
import { dressJobsButton, mountJobsPanel } from './jobs_panel.js';
import { setShown, setText } from './editor_toast_view.js';
import { button as makeButton, el } from './launcher_view.js';

const BUSY_MS = 2000, IDLE_MS = 15000;
// Jobs are known or wanted, and ComfyUI doesn't answer or can't use its list.
const RETRY_MS = 5000;
const CHANGES = ['pause', 'resume', 'cancel', 'remove', 'retry', 'move', 'dismissNotice'];

/** An answer of `/sdk/jobs` as the ``jobs`` of an App's status, for the shared button and
 *  notices; null when it is none. No job is this page's own, so `others` names only what was
 *  added since a restart. */
export function jobsOf(payload) {
    if (!payload?.counts) return null;
    const { waiting = 0, running = 0, failed = 0, restarted = 0 } = payload.counts;
    return {
        ok: payload.ok !== false, text: payload.text || '', waiting, total: waiting + running, failed, restarted,
        others: payload.paused?.by === 'restart' && restarted ? waiting - restarted : 0,
        paused: payload.paused || null, notice: payload.notice || null, revision: payload.revision ?? null,
    };
}

/** `jobs_notice.js`'s `show`: one bar in `host` per notice, until it is over. A bar that goes
 *  hands the focus on through `left`: on nothing, the next Enter would open a project. */
function bars(host, left) {
    return ({ tier, message, detail, actions }) => {
        const bar = el('div', `sl-notice sl-${tier === 'error' ? 'bad' : 'warn'}`), text = el('div'), title = el('div'), more = el('div', 'sl-dim');
        bar.setAttribute('role', 'status');
        more.style.whiteSpace = 'pre-line';
        const say = (words) => { setText(title, words.message); setText(more, words.detail || ''); setShown(more, !!words.detail); };
        say({ message, detail });
        text.append(title, more);
        bar.append(text, ...actions.map(({ label, fn, variant }) => makeButton(label, fn, { primary: variant === 'active' })));
        host.append(bar);
        return { alive: () => true, update: say, dismiss: () => { const had = bar.contains(document.activeElement); bar.remove(); if (had) left(); } };
    };
}

/**
 * @param {object} args
 * @param {Function} args.request     (path, init) => Promise<Response>
 * @param {Function} args.notify      editor_notifications.notify
 * @param {Function} [args.wantsList] () => whether the host needs the jobs, not just their count
 * @param {Function} [args.onAnswer]  ({ ok, status, payload }) of every read
 * @param {Function} [args.onChange]  (name) => void: this page changed the jobs; before they are read again
 * @param {Function} [args.onOpen]    before the panel opens
 * @param {Function} [args.timecodeMode] () => "frames" | "timecode"
 */
export function mountLauncherJobs({ request, notify, wantsList = () => false, onAnswer = null, onChange = null, onOpen = null, timecodeMode }) {
    const server = createJobsClient(request);
    let latest = null, failed = false, panel = null, destroyed = false;
    let timer = null, reading = null, again = false;

    // Whatever this page changes, it reads again at once.
    const client = { ...server };
    for (const name of CHANGES) client[name] = async (...args) => { const result = await server[name](...args); onChange?.(name); void read(); return result; };

    const button = makeButton('', () => open());
    button.dataset.focusKey = 'jobs'; // the Launcher draws its header anew around it
    const say = dressJobsButton(button);
    const notices = el('div'), focusButton = () => button.focus({ preventScroll: true });
    const notice = createJobsNotice({ notify, client, show: bars(notices, focusButton), openJobs: () => open(),
        othersText: count => `${count} job${count === 1 ? '' : 's'} added since then will start too.` });

    function open() {
        if (destroyed || panel) return;
        onOpen?.();
        const opener = document.activeElement;
        panel = mountJobsPanel({ client, notify, timecodeMode, onClose: () => {
            panel = null; button.setAttribute('aria-expanded', 'false');
            if (!opener?.isConnected) focusButton(); // its notice is over; otherwise the panel gives it back
        } });
        button.setAttribute('aria-expanded', 'true');
    }

    function take(result) {
        const jobs = jobsOf(result.payload);
        failed = !jobs;
        if (jobs) { latest = jobs; notice.apply(jobs); panel?.update(jobs.revision); }
        say(latest);
        // The jobs are on disk: the last count stands until ComfyUI answers again.
        if (failed) button.title = 'Couldn’t read the jobs. Trying again…';
        onAnswer?.(result);
    }

    function schedule() {
        clearTimeout(timer);
        if (destroyed) return;
        const busy = !!latest?.total || wantsList();
        timer = setTimeout(() => void read(), !busy ? IDLE_MS : failed || latest?.ok === false ? RETRY_MS : BUSY_MS);
    }

    /** Resolves once an answer asked for from now on was taken. Hidden, it asks for nothing
     *  and sets no timer: being seen again starts it. */
    function read() {
        if (destroyed || document.hidden) return Promise.resolve();
        if (reading) { again = true; return reading; }
        clearTimeout(timer);
        reading = (async () => {
            try {
                do {
                    again = false;
                    const result = await (wantsList() ? server.list() : server.summary());
                    if (destroyed) return;
                    take(result);
                } while (again);
            } finally { reading = null; schedule(); }
        })();
        return reading;
    }

    const look = () => { if (!reading) void read(); };
    window.addEventListener('focus', look);
    document.addEventListener('visibilitychange', look);
    say(null);
    void read();

    return {
        button, notices, open, read,
        destroy() {
            destroyed = true;
            clearTimeout(timer);
            window.removeEventListener('focus', look);
            document.removeEventListener('visibilitychange', look);
            panel?.close();
            notice.destroy();
        },
    };
}
