"""Jobs in the Sonder App's Launcher (web/js/launcher_jobs.js; feature break Plan D,
Phase 4): the page's one reader of the job list, over the real button, panel and notices,
and the Launcher page itself (sdk_landing.js) booted on a server that only answers."""
import json

import pytest

from _mini_dom import run_js

SETUP = r"""
El.prototype.querySelectorAll = function (q) { return walk(this).filter(n => n !== this && matches(n, q)); };
El.prototype.querySelector = function (q) { return this.querySelectorAll(q)[0] || null; };
const matches = (n, q) => q.split(',').some(p => { p = p.trim(); const data = p.match(/^\[data-([\w-]+)\]$/);
    return data ? data[1].replace(/-(\w)/g, (_, c) => c.toUpperCase()) in n.dataset : n.tagName === p.toUpperCase(); });
const pageListeners = {};
Object.assign(document, { hidden: false, querySelector: () => null, querySelectorAll: () => [],
    addEventListener(k, f) { (pageListeners[k] ||= []).push(f); }, removeEventListener(k, f) { pageListeners[k] = (pageListeners[k] || []).filter(g => g !== f); } });
const seen = (hidden) => { document.hidden = hidden; for (const f of [...(pageListeners.visibilitychange || [])]) f(); };
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const button = (text, root = document.body) => walk(root).find(n => n.tagName === 'BUTTON' && n.textContent === text && visible(n));
const panel = () => walk(document.body).find(n => n.getAttribute('data-sonder-jobs-panel'));
// The job routes. `down`: nobody listens. `hold()` keeps the next answers until it is let go.
const srv = { jobs: [], paused: null, restarted: 0, notice: null, revision: 1, down: false, outputs: [], calls: [], gate: null, closed: null };
srv.hold = () => { let go; srv.gate = new Promise(r => { go = r; }); return () => { srv.gate = null; go(); }; };
srv.reads = () => srv.calls.filter(c => c.startsWith('GET')).length;
const row = (id, state = 'waiting', project = 'P') => ({ id, state, project, workflow: 'Flow', index: 1, count: 1, seeds: { s: id }, modes: [], selection: [0, 22], added: 1, can_retry: state === 'failed' });
async function jobRoutes(path, init = {}) {
    srv.calls.push(`${init.method || 'GET'} ${path}`);
    if (srv.down) throw new TypeError('Failed to fetch');
    const of = s => srv.jobs.filter(j => s.includes(j.state)).length;
    let body = { ok: true };
    if (init.method === 'POST') {
        srv.revision += 1;
        if (path.endsWith('/resume')) { srv.paused = null; srv.restarted = 0; }
        if (path.endsWith('/cancel') || path.endsWith('/remove')) { const { ids } = JSON.parse(init.body); srv.jobs = srv.jobs.filter(j => !ids.includes(j.id)); }
        if (path.endsWith('/dismiss')) srv.notice = null;
        if (path.endsWith('/pause')) srv.paused = { by: 'user', code: '', text: '' };
        if (path.endsWith('/retry')) srv.jobs = srv.jobs.map(j => (JSON.parse(init.body).ids.includes(j.id) ? { ...j, id: `${j.id}2`, state: 'waiting' } : j));
    } else {
        body = srv.closed || { ok: true, text: '', counts: { waiting: of(['waiting', 'saving']), running: of(['sent']), failed: of(['failed']), restarted: srv.restarted },
            paused: srv.paused, notice: srv.notice, revision: srv.revision, output_runs: srv.outputs, ...(path.endsWith('?summary=1') ? {} : { jobs: srv.jobs }) };
        body = JSON.parse(JSON.stringify(body));
    }
    if (srv.gate) await srv.gate;
    return { ok: true, status: 200, json: async () => body };
}
const RESTART = { by: 'restart', code: '', text: '' };
"""

UNIT = SETUP + r"""
const J = await import(url('launcher_jobs.js'));
const told = [];
const notify = n => { told.push([n.tier, n.message, n.detail || '']); return { alive: () => true, update() {}, dismiss() {} }; };
let bars = null; // under the header, never toasts: those stand on the Launcher's Open button
const said = () => bars.children.map(b => [...b.children[0].children.filter(visible).map(n => n.textContent), b.children.slice(1).map(n => n.textContent).join()]);
const press = label => button(label, bars).fire('click');
const answers = []; let list = false;
const mount = () => { const jobs = J.mountLauncherJobs({ request: jobRoutes, notify, wantsList: () => list, onAnswer: a => answers.push(a) }); bars = jobs.notices; document.body.append(jobs.button, bars); return jobs; };
"""

CASES = {
    "rates": r"""
// Every 2 s while jobs exist, every 15 s otherwise, 5 s when ComfyUI stops answering
// while jobs are known, and never while nobody can see the page.
const jobs = mount(); await settle();
assert.deepEqual(srv.calls, ['GET /sonder-editor/sdk/jobs?summary=1'], 'at once, and only the counts');
assert.deepEqual([jobs.button.textContent, jobs.button.title], ['Jobs', 'No jobs running or waiting']);
const after = async ms => { const before = srv.reads(); advance(ms); await settle(); return srv.reads() - before; };
assert.deepEqual([await after(14999), await after(1)], [0, 1]);
srv.jobs = [row('a', 'failed')]; assert.deepEqual([await after(15000), await after(14999), await after(1)], [1, 0, 1], 'a failed job alone changes nothing by itself');
srv.jobs = [row('a', 'sent'), row('b')]; await after(15000); assert.equal(jobs.button.textContent, 'Jobs · 2');
assert.deepEqual([await after(1999), await after(1)], [0, 1]);
srv.down = true; assert.equal(await after(2000), 1);
assert.deepEqual([jobs.button.textContent, jobs.button.title], ['Jobs · 2', 'Couldn’t read the jobs. Trying again…'], 'they are on disk: the count stands');
assert.deepEqual([await after(4999), await after(1)], [0, 1]);
srv.down = false; await after(5000); assert.equal(jobs.button.title, '2 jobs running or waiting');
seen(true); assert.equal(await after(120000), 0, 'hidden');
seen(false); await settle(); assert.equal(await after(0), 0); assert.equal(await after(2000), 1, 'and it goes on');
const before = srv.reads(); window.fire('focus'); await settle(); assert.equal(srv.reads(), before + 1, 'at once on focus');
seen(true); window.fire('focus'); await settle(); assert.equal(srv.reads(), before + 1);
srv.jobs = []; seen(false); await settle(); assert.equal(srv.reads(), before + 2, 'at once when it is seen again'); assert.equal(jobs.button.textContent, 'Jobs');
// Both events of a return ask once.
const go = srv.hold(); const n = srv.reads(); seen(false); window.fire('focus'); await settle(); go(); await settle(); assert.equal(srv.reads(), n + 1);
// Hidden while an answer was on its way: that one counts, and the page goes quiet.
const back = srv.hold(); srv.jobs = [row('a')]; window.fire('focus'); await settle(); seen(true); back(); await settle();
assert.equal(jobs.button.textContent, 'Jobs · 1'); assert.equal(await after(60000), 0);
""",
    "restart": r"""
// ComfyUI restarts between two polls: the jobs are there again, paused, and the page says
// so with both ways on.
srv.jobs = [row('a', 'sent'), row('b'), row('c')]; const jobs = mount(); await settle(); assert.deepEqual(said(), []);
srv.down = true; advance(2000); await settle(); assert.deepEqual(said(), []);
Object.assign(srv, { down: false, jobs: [row('a'), row('b'), row('c')], paused: RESTART, restarted: 3, revision: 1 }); advance(5000); await settle();
assert.deepEqual(said(), [['3 jobs are waiting from before the restart', 'Resume,Open Jobs']]);
assert.equal(jobs.button.textContent, 'Jobs · Paused'); assert.notEqual(jobs.button.children[0].style.color, '');
// One removed and two added since: it says what Resume starts, in the same bar.
const bar = bars.children[0]; Object.assign(srv, { jobs: [row('b'), row('c'), row('d'), row('e')], restarted: 2 }); advance(2000); await settle();
assert.deepEqual(said(), [['2 jobs are waiting from before the restart', '2 jobs added since then will start too.', 'Resume,Open Jobs']]); assert.equal(bars.children[0], bar);
srv.jobs = srv.jobs.slice(0, 3); advance(2000); await settle(); assert.equal(said()[0][1], '1 job added since then will start too.');
press('Open Jobs'); await settle(); assert.ok(panel()); button('Close', panel()).fire('click');
// Resume is seen at once, without waiting for the next poll.
press('Resume'); await settle();
assert.ok(srv.calls.includes('POST /sonder-editor/sdk/jobs/resume')); assert.deepEqual(said(), []); assert.equal(jobs.button.textContent, 'Jobs · 3'); assert.equal(jobs.button.children[0].style.color, '');
assert.deepEqual(told, []);
""",
    "refused": r"""
// A Resume that never arrived says so; the notice stays, for it is still true.
Object.assign(srv, { jobs: [row('a')], paused: RESTART, restarted: 1 }); mount(); await settle(); assert.equal(said()[0][0], '1 job is waiting from before the restart');
srv.down = true; press('Resume'); await settle();
assert.deepEqual(told, [['error', "Couldn't resume the jobs.", 'Failed to fetch']]); assert.equal(said().length, 1);
""",
    "other_pauses": r"""
// A pause Sonder made says why; one the user made needs no notice; a damaged list is told.
const jobs = mount(); await settle();
Object.assign(srv, { jobs: [row('a'), row('b')], restarted: 1, paused: { by: 'sonder', code: 'folders', text: 'The project folders are gone.' } }); window.fire('focus'); await settle();
assert.deepEqual(said(), [['Jobs are paused', 'The project folders are gone.', 'Resume,Open Jobs']], 'and nothing of jobs added since'); assert.ok(/sl-bad/.test(bars.children[0].className));
srv.paused = { by: 'user', code: '', text: '' }; window.fire('focus'); await settle(); assert.deepEqual(said(), []); assert.equal(jobs.button.textContent, 'Jobs · Paused');
Object.assign(srv, { jobs: [], paused: null, notice: { code: 'damaged', text: 'The list was damaged.' } }); window.fire('focus'); await settle();
assert.deepEqual(said(), [['The list was damaged.', 'Dismiss']]); press('Dismiss'); await settle(); assert.deepEqual(said(), []);
// A list that can't be used: the button says why.
srv.closed = { ok: false, code: 'locked', text: 'Another ComfyUI has the jobs.', counts: { waiting: 0, running: 0, failed: 0, restarted: 0 }, paused: null, notice: null, revision: 0 };
window.fire('focus'); await settle(); assert.deepEqual([jobs.button.textContent, jobs.button.title], ['Jobs', 'Another ComfyUI has the jobs.']);
// While the page wants the jobs it asks for such a list less often.
list = true; window.fire('focus'); await settle(); const n = srv.reads(); advance(4999); await settle(); assert.equal(srv.reads(), n); advance(1); await settle(); assert.equal(srv.reads(), n + 1);
assert.equal(J.jobsOf({ ok: false, error: 'x' }), null); assert.equal(J.jobsOf(undefined), null);
""",
    "change_while_reading": r"""
// A change while an answer is on its way is not left to the next poll.
Object.assign(srv, { jobs: [row('a')], paused: { by: 'user' } }); const jobs = mount(); await settle(); jobs.open(); await settle(); assert.equal(jobs.button.textContent, 'Jobs · Paused');
const go = srv.hold(); window.fire('focus'); await settle(); srv.gate = null; button('Resume', panel()).fire('click'); await settle(); go(); await settle();
assert.equal(jobs.button.textContent, 'Jobs · 1');
""",
    "changes": r"""
// What the panel changes shows on the button at once, not at the next poll.
srv.jobs = [row('f', 'failed')]; const jobs = mount(); await settle(); jobs.open(); await settle();
button('Run Again', panel()).fire('click'); await settle(); assert.equal(jobs.button.textContent, 'Jobs · 1');
button('Pause', panel()).fire('click'); await settle(); assert.equal(jobs.button.textContent, 'Jobs · Paused');
srv.jobs = [row('a'), row('b')]; srv.paused = null; srv.revision += 1; window.fire('focus'); await settle();
button('Cancel All', panel()).fire('click'); advance(700); button('Cancel 2 jobs? Click again.', panel()).fire('click'); await settle(); assert.equal(jobs.button.textContent, 'Jobs');
""",
    "panel": r"""
// The same panel, of every project, over the Launcher; the button takes the focus back.
srv.jobs = [row('a', 'sent'), row('b'), row('c', 'waiting', 'Q'), row('f', 'failed')]; const jobs = mount(); await settle();
assert.equal(jobs.button.getAttribute('aria-expanded'), 'false'); jobs.button.focus(); jobs.button.fire('click'); jobs.button.fire('click'); await settle();
assert.equal(walk(document.body).filter(n => n.getAttribute('data-sonder-jobs-panel')).length, 1); assert.equal(jobs.button.getAttribute('aria-expanded'), 'true');
const text = panel().textContent; assert.ok(text.includes('P · 0–') || /P · /.test(text), text); assert.ok(/Q · /.test(text));
byLabel(panel(), 'Remove from the list').fire('click'); await settle(); assert.ok(srv.calls.includes('POST /sonder-editor/sdk/jobs/remove')); assert.equal(jobs.button.textContent, 'Jobs · 2', 'seen at once');
button('Cancel All', panel()).fire('click'); assert.ok(button('Cancel 2 jobs? Click again.', panel()), 'there are no other projects here');
// Enter is the panel's: it opens no project under it.
const { register, PRIORITY } = await import(url('keyboard_ownership.js')); let under = 0; register({ id: 'launcher', priority: PRIORITY.EDITOR, keydown: () => { under += 1; return true; } });
const key = k => { for (const f of [...window.listeners.keydown]) f({ key: k, target: document.activeElement, preventDefault() {}, stopImmediatePropagation() {} }); };
key('Enter'); assert.equal(under, 0); key('Escape'); assert.ok(!panel()); assert.equal(document.activeElement, jobs.button); assert.equal(jobs.button.getAttribute('aria-expanded'), 'false');
key('Enter'); assert.equal(under, 1);
""",
    "host": r"""
// The host gets every answer, and the jobs themselves while it needs them.
list = true; srv.jobs = []; const jobs = mount(); await settle(); assert.deepEqual(srv.calls, ['GET /sonder-editor/sdk/jobs']); assert.deepEqual(answers[0].payload.jobs, []);
advance(2000); await settle(); assert.equal(srv.reads(), 2, 'often while it follows something'); srv.down = true; advance(2000); await settle(); assert.deepEqual([answers[2].ok, answers[2].status], [false, 0]);
list = false; srv.down = false; advance(5000); await settle(); assert.equal(srv.calls.at(-1), 'GET /sonder-editor/sdk/jobs?summary=1');
// Gone with the page.
srv.jobs = [row('a')]; Object.assign(srv, { paused: RESTART, restarted: 1 }); window.fire('focus'); await settle(); jobs.open(); await settle(); const go = srv.hold(), heard = answers.length; window.fire('focus'); await settle();
jobs.destroy(); go(); await settle(); const n = srv.reads(); advance(60000); window.fire('focus'); seen(false); jobs.open(); await settle();
assert.deepEqual([srv.reads(), answers.length, !!panel(), said().length, timers.size], [n, heard, false, 0, 0]);
srv.gate = null; const quiet = mount(); await settle(); assert.equal(timers.size, 1); quiet.destroy(); assert.equal(timers.size, 0);
""",
}


@pytest.mark.parametrize("name", CASES)
def test_jobs_in_the_launcher(name, tmp_path):
    run_js(UNIT + CASES[name], tmp_path, name)


# ── The page ──

PAGE = SETUP + r"""
// What the Launcher draws needs a little more than the fake DOM has.
class List { constructor(el) { this.el = el; } add(...c) { for (const x of c) if (!this.contains(x)) this.el.className = `${this.el.className || ''} ${x}`.trim(); } contains(c) { return String(this.el.className || '').split(' ').includes(c); }
    toggle(c, on) { if (on) this.add(c); else this.el.className = String(this.el.className || '').split(' ').filter(x => x !== c).join(' '); } }
const make = document.createElement;
document.createElement = tag => { const node = make(tag); node.style = new Proxy(node.style, { get: (t, k) => (k === 'setProperty' ? () => {} : t[k]), set: (t, k, v) => { t[k] = v; return true; } }); node.scrollTo = () => {}; return node; };
Object.defineProperty(El.prototype, 'classList', { get() { return new List(this); } });
El.prototype.replaceWith = function (node) { this.parentNode.insertBefore(node, this); this.remove(); };
El.prototype.prepend = function (...nodes) { for (const node of nodes.reverse()) this._place(node, 0); };
document.createTextNode = text => { const node = new El('#text'); node.textContent = text; return node; };
// As in a browser: what is taken out of the page, even to be put back, loses the focus.
const take = El.prototype.remove; El.prototype.remove = function () { const had = this.contains(document.activeElement); take.call(this); if (had) document.activeElement = document.body; };
const app = new El('div'); document.body.append(app); document.body.dataset.sonderLauncher = 'true'; document.documentElement = new El('html');
document.getElementById = id => (id === 'app' ? app : null);
Object.assign(window, { location: { pathname: '/sonder-editor/app', origin: 'http://127.0.0.1:1', reload() {} }, matchMedia: () => ({ matches: false, addEventListener() {} }) });
globalThis.location = window.location; globalThis.matchMedia = window.matchMedia;
globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
const session = new Map(); const store = { getItem: k => session.get(k) ?? null, setItem: (k, v) => session.set(k, v), removeItem: k => session.delete(k) };
globalThis.sessionStorage = window.sessionStorage = store;
const other = [], lists = { templates: [], projects: [] };
globalThis.fetch = window.fetch = async (path, init) => {
    if (path.startsWith('/sonder-editor/sdk/jobs')) return jobRoutes(path, init);
    other.push(path);
    const body = path.endsWith('/templates') ? { templates: lists.templates } : path.endsWith('/projects') ? { projects: lists.projects, workflow_order: [], unreadable: [], linked_hidden_count: 0 } : path.endsWith('/status') ? { ok: true, install: { ready: true } } : {};
    return { ok: true, status: 200, json: async () => body };
};
const exited = (extra = {}) => session.set('sonder-sdk-exit', JSON.stringify({ session_id: 'sdk-1', project: 'P', template_id: 't', template_name: 'Flow', ...extra }));
const boot = async () => { await import(url('sdk_landing.js')); await settle(); };
const exitSaid = () => walk(app).find(n => 'sonderExitNotice' in n.dataset)?.children[0]?.textContent ?? '';
"""

PAGE_CASES = {
    "header": r"""
// The button stands in the header, stays the same one when the page is drawn again, and
// keeps the focus. Without an Exit the page asks only for the counts.
srv.jobs = [row('a')]; await boot(); const jobs = button('Jobs · 1'); assert.ok(jobs); assert.equal(exitSaid(), '');
assert.ok(srv.calls.every(c => c.endsWith('?summary=1'))); jobs.focus(); advance(2000); await settle();
const search = walk(app).find(n => n.dataset.focusKey === 'workflow-search'); search.value = 'x'; jobs.focus(); for (const f of search.listeners.input) f(); await settle();
assert.equal(button('Jobs · 1'), jobs); assert.equal(document.activeElement, jobs); assert.ok(app.contains(jobs));
walk(app).find(n => n.title === 'Launcher preferences').fire('click'); const menu = () => walk(document.body).find(n => n.className === 'sl-popup'); assert.ok(menu());
jobs.fire('click'); await settle(); assert.ok(panel()); assert.ok(!menu(), 'an open menu gives way'); window.fire('pagehide'); await settle(); assert.ok(!panel()); const n = srv.reads(); advance(60000); await settle(); assert.equal(srv.reads(), n);
""",
    "exit": r"""
// After an Exit the notice counts the project's takes until the last ends, keeps what it
// said while ComfyUI doesn't answer, and offers the panel. Then the page asks less again.
exited(); srv.jobs = [row('a', 'sent'), row('b'), row('c', 'waiting', 'Q')]; await boot();
assert.equal(exitSaid(), '2 takes are still generating in P with Flow.'); assert.equal(srv.calls[0], 'GET /sonder-editor/sdk/jobs');
srv.down = true; advance(2000); await settle(); assert.equal(exitSaid(), '2 takes are still generating in P with Flow.');
srv.down = false; srv.jobs = [row('b'), row('c', 'waiting', 'Q')]; advance(5000); await settle(); assert.equal(exitSaid(), '1 take is still generating in P with Flow.');
button('Open Jobs').fire('click'); await settle(); assert.ok(panel()); button('Close', panel()).fire('click');
srv.jobs = [row('c', 'waiting', 'Q')]; advance(2000); await settle(); assert.equal(exitSaid(), 'No more takes are running or waiting in P.');
advance(2000); await settle(); assert.equal(srv.calls.at(-1), 'GET /sonder-editor/sdk/jobs?summary=1'); assert.equal(exitSaid(), 'No more takes are running or waiting in P.'); assert.ok(!button('Open Jobs'));
""",
    "exit_cancel": r"""
// Paused since a restart: both bars stand, and Resume is one click away.
exited(); srv.jobs = [row('a')]; Object.assign(srv, { paused: RESTART, restarted: 1 }); await boot();
assert.equal(exitSaid(), '1 take is waiting in P with Flow. Jobs are paused.'); button('Resume').fire('click'); await settle(); assert.equal(exitSaid(), '1 take is still generating in P with Flow.'); assert.ok(!button('Resume'));
// Its Cancel asks twice, takes exactly this project's jobs, and shows at once.
srv.jobs = [row('a', 'sent'), row('b'), row('c', 'waiting', 'Q')]; advance(2000); await settle();
button('Cancel').fire('click'); advance(2000); await settle(); assert.ok(!srv.calls.some(c => c.endsWith('/cancel')));
button('Cancel takes? Click again').fire('click'); await settle();
assert.deepEqual(srv.jobs.map(j => j.id), ['c']); assert.equal(exitSaid(), 'No more takes are running or waiting in P.'); assert.ok(button('Jobs · 1'));
""",
    "exit_again": r"""
// Run Again in the panel brings a take back: the notice counts again, also when an answer
// that was asked for before comes in between.
exited(); srv.jobs = [row('a', 'sent'), row('f', 'failed')]; await boot(); srv.jobs = [row('f', 'failed')]; advance(2000); await settle(); assert.equal(exitSaid(), 'No more takes are running or waiting in P.');
button('Jobs').fire('click'); await settle(); const go = srv.hold(); window.fire('focus'); await settle(); srv.gate = null;
button('Run Again', panel()).fire('click'); await settle(); go(); await settle(); assert.equal(exitSaid(), '1 take is still generating in P with Flow.');
srv.jobs = []; advance(2000); await settle(); assert.equal(exitSaid(), 'No more takes are running or waiting in P.');
""",
    "focus": r"""
// The focus never falls on nothing, where the next Enter would open the project.
const opened = () => other.filter(p => p.endsWith('/session/open')).length, active = () => document.activeElement;
const key = (k, extra = {}) => { for (const f of [...window.listeners.keydown]) f({ key: k, target: active(), preventDefault() {}, stopImmediatePropagation() {}, ...extra }); };
lists.templates = [{ template_id: 't', name: 'Flow', source_name: '', validation: {} }]; lists.projects = [{ folder: 'P', name: 'P', modified_at: 1, workflow: 't' }];
exited(); srv.jobs = [row('a'), row('b')]; Object.assign(srv, { paused: RESTART, restarted: 2 }); await boot(); const jobs = button('Jobs · Paused');
// The page is drawn again under a focused notice.
const search = walk(app).find(n => n.dataset.focusKey === 'workflow-search'), again = () => { for (const f of search.listeners.input) f(); };
const resume = button('Resume'); resume.focus(); again(); assert.equal(active(), resume); assert.ok(app.contains(resume));
const order = app.children.map(n => n.className || (n.children[0]?.className ? 'jobs' : '')); assert.deepEqual(order.slice(0, 3), ['sl-header', 'jobs', 'sl-notice']);
const cancel = button('Cancel'); cancel.focus(); again(); assert.equal(active(), button('Cancel')); assert.notEqual(active(), cancel);
// The exit notice counts on: its button keeps the focus.
button('Open Jobs', app.children[2]).focus(); srv.jobs = [row('b')]; advance(2000); await settle(); assert.equal(active(), button('Open Jobs', app.children[2]));
// The panel was opened from a notice that is over when it closes.
button('Open Jobs', app.children[1]).focus(); active().fire('click'); await settle(); button('Resume', panel()).fire('click'); await settle(); key('Escape'); assert.ok(!panel()); assert.equal(active(), jobs);
// The notice goes under its own button.
Object.assign(srv, { paused: RESTART, restarted: 1 }); advance(2000); await settle(); button('Resume').focus(); active().fire('click'); await settle(); assert.ok(!button('Resume')); assert.equal(active(), jobs);
button('Cancel').focus(); srv.jobs = []; advance(2000); await settle(); assert.equal(active(), jobs);
// A held Enter opens nothing; a pressed one does, as ever.
document.activeElement = document.body; key('Enter', { repeat: true }); await settle(); assert.equal(opened(), 0); key('Enter'); await settle(); assert.equal(opened(), 1);
""",
    "exit_without_list": r"""
// A list that can't be used says nothing of the takes; the page keeps asking for it.
exited(); srv.closed = { ok: false, code: 'locked', text: 'No.', counts: { waiting: 0, running: 0, failed: 0 }, jobs: [], output_runs: [] }; await boot(); assert.equal(exitSaid(), '');
srv.closed = null; srv.jobs = [row('a')]; advance(5000); await settle(); assert.equal(exitSaid(), '1 take is still generating in P with Flow.');
""",
    "exit_nothing": r"""
exited(); await boot(); assert.equal(exitSaid(), ''); srv.jobs = [row('a')]; advance(15000); await settle(); assert.equal(exitSaid(), '', 'added later, elsewhere'); assert.ok(button('Jobs · 1'));
""",
}


@pytest.mark.parametrize("name", PAGE_CASES)
def test_the_launcher_page_shows_its_jobs(name, tmp_path):
    run_js(PAGE + PAGE_CASES[name], tmp_path, name)
