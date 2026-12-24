"""The Jobs panel (web/js/jobs_panel.js; feature break Plan D, Phase 3), over the real
order module and keyboard root, and a small list that answers as the server does."""
import pytest

from _mini_dom import run_js

SETUP = r"""
const J = await import(url('jobs_panel.js'));
El.prototype.scrollIntoView = () => {};
El.prototype.querySelectorAll = function (tag) { return walk(this).filter(n => n !== this && n.tagName === tag.toUpperCase()); };
// As in a browser: what is taken out of the page loses the focus.
const take = El.prototype.remove; El.prototype.remove = function () { const had = this.contains(document.activeElement); take.call(this); if (had) document.activeElement = document.body; };
document.querySelector = () => null; document.querySelectorAll = () => [];
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const job = (id, state = 'waiting', extra = {}) => ({ id, state, index: 1, count: 1, seeds: { s: id }, reason: null, project: 'P', workflow: 'Flow',
    scene_name: 'Intro', selection: [0, 22], modes: [], queue_active: false, added: clock / 1000, ended: state === 'failed' ? clock / 1000 : null, receipt: null, saving: null,
    canceling: false, project_missing: false, can_retry: state === 'failed', ...extra });
// The list on the server. `hold(name)` keeps that answer until it is let go; `refuse[name]` answers no.
function server(rows, extra = {}) {
    const s = { rows, paused: null, revision: 1, calls: [], refuse: {}, held: {}, reads: 0, down: false, ...extra };
    s.hold = (name) => { let go; s.held[name] = new Promise(r => { go = r; }); return () => { delete s.held[name]; go(); }; };
    const answer = async (name, args, act) => {
        s.calls.push([name, ...args]);
        if (s.held[name]) await s.held[name];
        if (s.refuse[name]) return { ok: false, status: 409, payload: s.refuse[name] };
        const payload = act?.() || {}; s.revision += 1; return { ok: true, status: 200, payload };
    };
    const drop = ids => { s.rows = s.rows.filter(r => !ids.includes(r.id)); };
    s.client = {
        async list() {
            s.reads += 1;
            const count = state => s.rows.filter(r => state.includes(r.state)).length;
            const payload = s.closed || JSON.parse(JSON.stringify({ ok: true, text: '', jobs: s.rows, paused: s.paused, revision: s.revision,
                counts: { running: count(['sent']), waiting: count(['waiting', 'saving']), failed: count(['failed']) } }));
            if (s.held.list) await s.held.list;
            return s.down ? { ok: false, status: 0, payload: { code: 'network' } } : { ok: payload.ok, status: 200, payload };
        },
        pause: () => answer('pause', [], () => { s.paused = { by: 'user' }; }), resume: () => answer('resume', [], () => { s.paused = null; }),
        cancel: ids => answer('cancel', [ids], () => { drop(ids); return { saved: s.saved }; }), remove: ids => answer('remove', [ids], () => { drop(ids); return { saved: s.saved }; }),
        retry: ids => answer('retry', [ids], () => { const took = ids.slice(0, s.room ?? 99), renamed = {};
            for (const id of took) { renamed[id] = `${id}2`; const r = s.rows.find(x => x.id === id); drop([id]); s.rows.push({ ...r, id: `${id}2`, state: 'waiting' }); } return { renamed }; }),
        move: (id, before) => answer('move', [id, before], () => { const r = s.rows.find(x => x.id === id); drop([id]); const at = s.rows.findIndex(x => x.id === before); s.rows.splice(at < 0 ? s.rows.length : at, 0, r); }),
    };
    return s;
}
const told = [];
const open = (s, extra = {}) => J.mountJobsPanel({ client: s.client, notify: n => told.push([n.tier, n.message]), project: 'P', ...extra });
const panel = () => walk(document.body).find(n => n.getAttribute('data-sonder-jobs-panel'));
const items = (root = panel()) => walk(root).filter(n => n.getAttribute('role') === 'listitem' && visible(n));
const seedOf = row => (row.textContent.match(/Seed (\w+) · /) || [])[1];
const seeds = () => items().map(seedOf);
const button = (text, root = panel()) => walk(root).find(n => n.tagName === 'BUTTON' && n.textContent === text && visible(n));
// Hidden in place: it keeps its room, but cannot be seen or pressed.
const seen = text => { const b = button(text); return !!b && b.style.visibility !== 'hidden'; };
const rowOf = id => items().find(r => seedOf(r) === id);
const act = (id, label) => byLabel(rowOf(id), label) || button(label, rowOf(id));
const handle = id => walk(panel()).find(n => n.getAttribute('data-job-handle') === id);
const key = (k, extra = {}) => { const e = { key: k, target: document.activeElement, defaultPrevented: false, stopped: false,
    preventDefault() { this.defaultPrevented = true; }, stopImmediatePropagation() { this.stopped = true; }, ...extra };
    for (const f of [...(window.listeners.keydown || [])]) f(e); return e; };
// Rows of 40 px, in the order they stand.
const layout = () => { for (const row of walk(panel()).filter(n => n.getAttribute('role') === 'listitem')) row.getBoundingClientRect = () => ({ top: items().indexOf(row) * 40, height: 40, left: 0, width: 700 }); };
const names = calls => calls.map(c => c[0]);
"""

CASES = {
    "words": r"""
const today = new Date(2026, 11, 22, 19, 30).getTime(), at = today / 1000 - 60;
const say = (extra, opts = {}) => { const w = J.jobText(job('7', extra.state, { added: at, ...extra }), { project: 'P', now: today, ...opts }); return [w.title, ...w.lines, w.note]; };
const time = L => L.replace(/\d\d?:\d\d( ?[AP]M)?/g, 'T');
const said = (...a) => say(...a).map(time);
assert.deepEqual(said({ index: 2, count: 3 }), ['Intro · In 0 · Out 22 (22)', 'Flow · Seed 7 · 2 of 3 · added T', '']);
assert.deepEqual(said({ project: 'Other' })[0], 'Other · Intro · In 0 · Out 22 (22)');
assert.deepEqual(said({}, { project: '' })[0], 'P · Intro · In 0 · Out 22 (22)', 'the Launcher has no project of its own');
assert.equal(said({ selection: [5, 5] })[0], 'Intro'); assert.equal(said({ selection: [['4', 0], 9] })[0], 'Intro · Range set by the graph');
assert.equal(said({ selection: [null, null], scene_name: '' })[0], 'Job');
assert.equal(said({ seeds: { a: '1', b: '1', c: '2' } })[1], 'Flow · Seeds 1, 2 · added T'); assert.equal(said({ seeds: {} })[1], 'Flow · added T');
// Which item a job takes is known once it runs, not before.
const windows = [{ editor: '9', scene_name: 'Finale', generation_start: 30, generation_end: 60, fps: 24 }];
assert.equal(said({ queue_active: true })[0], 'Next Render Queue item, or the selection if none is left');
assert.equal(said({ queue_active: true, state: 'sent' })[0], 'Next Render Queue item, or the selection if none is left');
const ran = said({ queue_active: true, state: 'sent', receipt: { windows, jobs: [] } })[0];
assert.equal(ran, 'Finale · In 30 · Out 60 (30) · Render Queue had no pending job — the selection ran');
assert.equal(said({ queue_active: true, state: 'sent', receipt: { windows, jobs: [{ editor: '9', scene_name: 'Finale' }] } })[0], 'Finale · In 30 · Out 60 (30) · Render Queue job: Finale');
assert.equal(said({ state: 'sent', receipt: { windows, jobs: [] } })[0], 'Finale · In 30 · Out 60 (30)');
assert.equal(said({ state: 'saving', saving: { left: 2 } }).at(-1), 'Waiting for 2 edits to save'); assert.equal(said({ state: 'saving' }).at(-1), 'Waiting for edits to save');
assert.equal(said({ canceling: true, state: 'sent' }).at(-1), 'Canceling…'); assert.ok(/project folder/.test(said({ project_missing: true }).at(-1)));
const fail = { state: 'failed', ended: at, reason: { code: 'run_failed', text: 'It broke.' } };
assert.deepEqual(said(fail).slice(1), ['Flow · Seed 7 · failed T', 'It broke.']);
assert.equal(said(fail, { detail: 'ValueError: x' }).at(-1), 'It broke.\nValueError: x'); assert.equal(said(fail, { detail: 'It broke.\nx' }).at(-1), 'It broke.\nx');
// The job's own line on a page that never had the run; the page's own text, which is longer, goes first.
const kept = { ...fail, reason: { ...fail.reason, detail: 'ValueError: x' } };
assert.equal(said(kept).at(-1), 'It broke.\nValueError: x'); assert.equal(said(kept, { detail: 'ValueError: x\nand more' }).at(-1), 'It broke.\nValueError: x\nand more');
assert.equal(said({ ...kept, state: 'waiting' }).at(-1), 'It broke.');
// A refused job's reason ends with its lines, joined and maybe cut: they show once, each on its own line.
const refused = (text, detail) => said({ state: 'failed', ended: at, reason: { code: 'refused', text } }, { detail }).at(-1);
assert.equal(refused("ComfyUI didn't accept this job. A is 3. B is 4.", 'A is 3.\nB is 4.'), "ComfyUI didn't accept this job.\nA is 3.\nB is 4.");
assert.equal(refused("ComfyUI didn't accept this job. A is 3. B i", 'A is 3.\nB is 4.'), "ComfyUI didn't accept this job.\nA is 3.\nB is 4.");
assert.equal(refused("ComfyUI didn't accept this job. A is 3.", ''), "ComfyUI didn't accept this job. A is 3.");
assert.equal(refused('No file x in the folder.', 'x'), 'No file x in the folder.'); assert.equal(refused('No file x here.', 'x\ny'), 'No file x here.\nx\ny');
// What Cancel All asks, and what the header says.
const q = (jobs, runs = [], p = 'P') => J.cancelQuestion(jobs, runs, p);
assert.equal(q([job('1')]), 'Cancel 1 job? Click again.');
assert.equal(q([job('1'), job('2', 'sent'), job('3', 'waiting', { project: 'O' })]), 'Cancel 3 jobs, 1 in other projects? Click again.');
assert.equal(q([job('1')], [{ view: true }, { view: false }]), 'Cancel 1 job and 1 View run and 1 Generate? Click again.');
assert.equal(q([], [{ view: true }]), 'Cancel 1 View run? Click again.'); assert.equal(q([job('1'), job('2')], [], ''), 'Cancel 2 jobs? Click again.');
const state = (paused, running = 0) => J.stateText({ ok: true, paused, counts: { running } });
assert.deepEqual([state(null), state({ by: 'user' }), state({ by: 'user' }, 1), state({ by: 'sonder', text: 'No answer.' })],
    ['', 'Paused.', 'Paused. The running job still finishes.', 'Paused. No answer.']);
assert.ok(/restart/.test(state({ by: 'restart' }))); assert.equal(J.stateText({ ok: false, text: 'Another server.' }), 'Another server.'); assert.equal(J.stateText(null), '');
""",
    "sections": r"""
// What stands where, and which buttons a row has.
const s = server([job('r', 'sent'), job('a'), job('b'), job('x', 'failed', { can_retry: false }), job('y', 'failed')]);
const own = [{ id: 'v', view: true, title: 'View run', lines: ['Flow'], note: 'Running' }, { id: 'g', view: false, title: 'Generate', lines: [], note: 'Waiting for 1 edit to save' }];
const p = open(s, { runs: () => own }); assert.ok(byText(panel(), 'Reading the jobs…') || items().length); await settle();
const heads = () => walk(panel()).filter(n => / · \d+$/.test(n._text) && visible(n)).map(n => n.textContent);
assert.deepEqual(heads(), ['Running · 2', 'Waiting · 3', 'Failed · 2']);
assert.deepEqual(items().map(r => seedOf(r) || r.textContent.slice(0, 8)), ['r', 'View run', 'a', 'b', 'Generate', 'x', 'y']);
assert.ok(!act('a', 'Run Next') && act('b', 'Run Next'), 'the first is next already');
assert.ok(!act('x', 'Run Again') && act('y', 'Run Again'), 'without its timeline a job cannot run again');
assert.ok(!seen('Run All Again'), 'one is no "all"'); assert.ok(!handle('r'), 'only waiting jobs move'); assert.ok(act('r', 'Cancel this job'));
// Between two jobs the section stays; with nothing left the panel says so.
s.rows = [job('b')]; own.length = 0; p.update(); await settle(); assert.deepEqual(heads(), ['Running · 0', 'Waiting · 1']); assert.ok(visible(byText(panel(), 'Nothing is running.')));
s.rows = []; p.update(); await settle(); assert.deepEqual(heads(), []); assert.ok(visible(byText(panel(), 'No jobs. Generate adds them here.'))); assert.equal(button('Cancel All').disabled, true);
// A list that cannot be used says why, and offers nothing.
s.closed = { ok: false, text: 'Another server has the list.', jobs: [], paused: null, counts: {}, revision: 9 }; p.update(); await settle();
assert.ok(byText(panel(), 'Another server has the list.')); assert.equal(button('Pause').disabled, true); assert.ok(!visible(byText(panel(), 'No jobs. Generate adds them here.')));
s.closed = null; s.rows = [job('b')]; p.update(); await settle(); s.down = true; advance(2000); await settle();
assert.ok(byText(panel(), "Couldn't read the jobs. Trying again…")); assert.deepEqual(seeds(), ['b'], 'the last answer stays'); s.down = false; advance(2000); await settle(); assert.ok(!byText(panel(), "Couldn't read the jobs. Trying again…"));
const timersBefore = ticking(); p.close(); assert.equal(ticking(), timersBefore - 1); assert.equal(panel(), undefined); const reads = s.reads; advance(9000); p.update(); await settle(); assert.equal(s.reads, reads, 'closed: it reads no more');
""",
    "press_survives": r"""
// A press on ✕ goes through a hundred updates: no element is taken out, put back or rewritten.
const s = server([job('r', 'sent'), ...[...Array(20)].map((_, i) => job(`a${i}`)), job('f', 'failed')]); const p = open(s); await settle();
const x = act('a5', 'Remove from the list'), before = moves, row = rowOf('a5'), writes = () => walk(panel()).reduce((n, el) => n + el.textWrites, 0), wrote = writes();
for (let i = 0; i < 100; i++) { p.update(); await settle(); }
assert.equal(moves, before); assert.equal(writes(), wrote); assert.equal(rowOf('a5'), row); assert.ok(x.isConnected);
x.fire('click'); await settle(); assert.deepEqual(s.calls, [['remove', ['a5']]]); assert.ok(!seeds().includes('a5'));
// One that starts leaves the others in place, and so does one put first or last.
const cost = async (change) => { const n = moves; change(); p.update(); await settle(); return moves - n; };
assert.equal(await cost(() => { s.rows = s.rows.filter(r => r.id !== 'r').map(r => r.id === 'a0' ? { ...r, state: 'sent' } : r); }), 7, 'one new row of its parts');
assert.equal(await cost(() => { const [r] = s.rows.splice(15, 1); s.rows.splice(1, 0, r); }), 1); assert.equal(await cost(() => { const [r] = s.rows.splice(1, 1); s.rows.splice(18, 0, r); }), 1);
assert.deepEqual(seeds(), s.rows.map(r => r.id));
// The app's status says when the list changed: no read for a revision already drawn.
const reads = s.reads; p.update(s.revision); await settle(); assert.equal(s.reads, reads); p.update(s.revision + 1); await settle(); assert.equal(s.reads, reads + 1); p.close();
""",
    "drag": r"""
const s = server(['a', 'b', 'c', 'd'].map(id => job(id))), own = []; const p = open(s, { runs: () => own }); await settle(); layout();
const down = (id, y, extra = {}) => handle(id).fire('pointerdown', { button: 0, pointerId: 1, clientY: y, ...extra }), move = (id, y) => handle(id).fire('pointermove', { clientY: y }), up = (id, y) => handle(id).fire('pointerup', { clientY: y });
// Moving over the handle alone does nothing, and neither does the right button or a click.
move('a', 150); down('a', 10, { button: 2 }); up('a', 150); await settle(); down('a', 10); up('a', 10); await settle(); assert.deepEqual(s.calls, []);
// An update in the middle of a drag is drawn after the drop, not under the pointer.
down('d', 130); move('d', 45); assert.ok(rowOf('b').style.boxShadow, 'the place is marked'); s.rows.push(job('e')); s.revision += 1; const before = moves;
own.push({ id: 'v', view: true, title: 'View run', lines: [], note: '' }); // a row above would push the others down
p.update(s.revision); advance(2000); await settle(); assert.deepEqual(seeds(), ['a', 'b', 'c', 'd']); assert.equal(moves, before); own.length = 0;
up('d', 45); assert.deepEqual(seeds(), ['a', 'd', 'b', 'c'], 'at once'); assert.ok(!items().some(r => r.style.boxShadow || r.style.opacity)); await settle();
assert.deepEqual(s.calls, [['move', 'd', 'b']]); assert.deepEqual(seeds(), ['a', 'd', 'b', 'c', 'e']); layout();
// Escape ends the drag, not the panel; so does the system taking the pointer.
for (const end of [() => key('Escape'), () => handle('a').fire('pointercancel'), () => handle('a').fire('lostpointercapture')]) { down('a', 10); move('a', 190); end(); await settle(); assert.ok(panel()); assert.ok(!items().some(r => r.style.boxShadow || r.style.opacity)); up('a', 190); await settle(); }
assert.deepEqual(seeds(), ['a', 'd', 'b', 'c', 'e']); assert.equal(s.calls.length, 1);
// Past the last one: the end of the line.
down('a', 10); up('a', 500); await settle(); assert.deepEqual(s.calls.at(-1), ['move', 'a', null]); assert.deepEqual(seeds(), ['d', 'b', 'c', 'e', 'a']);
// The dragged job started meanwhile: the drop is refused and the row stands under Running.
layout(); down('d', 10); move('d', 190); s.rows = s.rows.map(r => r.id === 'd' ? { ...r, state: 'sent' } : r); s.refuse.move = { code: 'job_running' }; up('d', 190); await settle();
assert.deepEqual(seeds(), ['d', 'b', 'c', 'e', 'a']); assert.ok(!handle('d')); assert.deepEqual(told, [['info', 'This job has already started.']]);
// A drop on its own place reads again what the drag held back.
s.refuse = {}; layout(); down('b', 50); s.rows.push(job('z')); p.update(); await settle(); assert.ok(!seeds().includes('z')); up('b', 50); await settle(); assert.ok(seeds().includes('z'));
// At the edge the list scrolls and the marker follows, without a move of the pointer.
layout(); const box = panel().children[1]; box.scrollTop = 0; box.getBoundingClientRect = () => ({ top: 0, height: 100, left: 0, width: 700 }); down('b', 50); move('b', 95); const marked = () => items().findIndex(r => r.style.boxShadow), was = marked();
for (const row of items()) { const at = items().indexOf(row) * 40; row.getBoundingClientRect = () => ({ top: at - box.scrollTop, height: 40, left: 0, width: 700 }); } advance(120); assert.ok(box.scrollTop > 0); assert.ok(marked() > was, `${was} ${marked()}`); key('Escape');
// A pointer that is gone before it can be captured starts nothing: no drag that never ends.
handle('b').setPointerCapture = () => { throw new Error('NotFoundError'); }; const free = ticking(); down('b', 50); assert.equal(ticking(), free); s.rows = s.rows.filter(r => r.id !== 'z'); p.update(); await settle(); assert.ok(!seeds().includes('z'));
delete handle('b').setPointerCapture; const caught = []; handle('b').setPointerCapture = id => caught.push(id); down('b', 50); up('b', 50); assert.deepEqual(caught, [1]);
// Closing in the middle of a drag leaves no timer.
layout(); const ticks = ticking(); down('b', 50); assert.equal(ticking(), ticks + 1); p.close(); assert.equal(ticking(), ticks - 1);
""",
    "moves": r"""
// A refused move puts the row back, says so once, and the next one starts from what is there.
const s = server(['a', 'b', 'c'].map(id => job(id))); const p = open(s); await settle();
s.refuse.move = { code: 'jobs_not_saved', error: 'Disk full.' }; act('c', 'Run Next').fire('click'); assert.deepEqual(seeds(), ['c', 'a', 'b']); await settle();
assert.deepEqual(seeds(), ['a', 'b', 'c']); assert.deepEqual(told, [['error', "Couldn't move the job."]]);
// One that has gone: the new list says it, no error does.
s.refuse.move = { code: 'jobs_gone' }; const c = s.rows.pop(); act('c', 'Run Next').fire('click'); await settle(); assert.deepEqual(seeds(), ['a', 'b']); assert.equal(told.length, 1); s.rows.push(c); s.refuse = {}; p.update(); await settle();
// Keys: the focus stays on the handle, quick presses go out in order, one after the other.
handle('a').focus(); s.calls.length = 0; const go = s.hold('move');
assert.ok(key('ArrowDown').defaultPrevented); key('ArrowDown'); assert.equal(document.activeElement, handle('a')); assert.deepEqual(seeds(), ['b', 'c', 'a']);
p.update(); advance(2000); await settle(); assert.deepEqual(seeds(), ['b', 'c', 'a'], 'an answer from before the move is not drawn'); assert.equal(s.calls.length, 1);
go(); await settle(); assert.deepEqual(s.calls, [['move', 'a', 'c'], ['move', 'a', null]]); assert.deepEqual(seeds(), ['b', 'c', 'a']); assert.equal(document.activeElement, handle('a'));
assert.equal(handle('a').getAttribute('aria-label'), 'Move job 3 of 3'); assert.ok(byText(panel(), 'Job 3 of 3'));
key('ArrowDown'); await settle(); assert.equal(s.calls.length, 2, 'the last place already'); key('ArrowUp'); await settle(); assert.deepEqual(seeds(), ['b', 'a', 'c']); p.close();
""",
    "cancel_all": r"""
const s = server([job('r', 'sent'), job('a'), job('o', 'waiting', { project: 'Other' }), job('f', 'failed')]); const own = [{ id: 'v', view: true, title: 'View run', lines: [], note: '' }], ended = [];
const p = open(s, { runs: () => own, cancelRun: async id => { ended.push(id, s.calls.length); return { ok: true, payload: {} }; } }); await settle();
const all = button('Cancel All'), at = () => all.textContent;
all.fire('click'); assert.equal(at(), 'Cancel 3 jobs, 1 in other projects and 1 View run? Click again.');
// A double click asks; it does not answer.
all.fire('click'); advance(399); all.fire('click'); await settle(); assert.deepEqual(s.calls, []);
// Another page adds a job after the question: it was not in it, and stays.
s.rows.push(job('new')); p.update(); await settle(); assert.ok(seeds().includes('new')); assert.ok(at().startsWith('Cancel 3 jobs'));
advance(1); all.fire('click'); await settle(); assert.deepEqual(s.calls, [['cancel', ['r', 'a', 'o']]]); assert.deepEqual(ended, ['v', 1], 'the jobs first, then the View run'); assert.deepEqual(seeds().filter(Boolean), ['new', 'f']); assert.equal(at(), 'Cancel All');
// Unanswered, the question goes away; so it does when there is nothing left to cancel.
all.fire('click'); advance(4999); assert.notEqual(at(), 'Cancel All'); advance(1); assert.equal(at(), 'Cancel All');
own.length = 0; p.update(); all.fire('click'); s.rows = s.rows.filter(r => r.id === 'f'); p.update(); await settle(); assert.equal(at(), 'Cancel All'); assert.equal(all.disabled, true);
// A removal the server could not save is told: the jobs may come back.
s.saved = false; s.rows.push(job('z')); p.update(); await settle(); act('z', 'Remove from the list').fire('click'); await settle(); assert.deepEqual(told.at(-1), ['warning', "Sonder couldn't save that these jobs were removed."]);
s.refuse.cancel = { code: 'x', error: 'no' }; s.rows.push(job('q', 'sent')); p.update(); await settle(); act('q', 'Cancel this job').fire('click'); await settle(); assert.deepEqual(told.at(-1), ['error', "Couldn't cancel the jobs."]); assert.ok(seeds().includes('q')); p.close();
""",
    "failed": r"""
const s = server([job('f3', 'failed'), job('f2', 'failed', { can_retry: false }), job('f1', 'failed')]); const p = open(s); await settle();
// Oldest first, only those that can; what found no room stays and is told.
s.room = 1; button('Run All Again').fire('click'); await settle(); assert.deepEqual(s.calls, [['retry', ['f1', 'f3']]]); assert.deepEqual(told, [['warning', "1 job couldn't be added."]]);
assert.deepEqual(seeds(), ['f1', 'f3', 'f2'], 'the waiting one first'); s.room = 99; act('f3', 'Run Again').fire('click'); await settle(); assert.deepEqual(s.calls.at(-1), ['retry', ['f3']]);
// Another page ran it already: it is not "still under Failed".
const n = told.length; s.client.retry = async () => { s.rows = s.rows.filter(r => r.state !== 'failed' || r.id === 'f2'); return { ok: true, status: 200, payload: { renamed: {} } }; };
s.rows.push(job('f9', 'failed')); p.update(); await settle(); act('f9', 'Run Again').fire('click'); await settle(); assert.equal(told.length, n); assert.ok(!seeds().includes('f9'));
// Clear Failed asks too: each one holds the only copy of its work.
s.rows.push(job('f4', 'failed')); p.update(); await settle(); const clear = button('Clear Failed'); clear.fire('click'); assert.equal(clear.textContent, 'Remove 2 failed jobs? Click again.'); s.rows.push(job('f5', 'failed')); p.update(); await settle();
advance(400); clear.fire('click'); await settle(); assert.deepEqual(s.calls.at(-1), ['remove', ['f2', 'f4']]); assert.ok(seeds().includes('f5')); p.close();
""",
    "nothing_slides": r"""
// The button that asks stands left of its neighbours, so its question moves none of them.
const s = server([job('a'), job('f1', 'failed')]); const p = open(s); await settle();
const after = b => { const all = b.parentNode.children; return all.slice(all.indexOf(b) + 1).map(n => n.textContent); };
const all = button('Cancel All'), clear = button('Clear Failed'), again = button('Run All Again'), pause = button('Pause');
assert.deepEqual(after(all), ['Pause', 'Close']); assert.deepEqual(after(clear), ['Run All Again']);
// They keep their size; the one that asks may wrap instead of pushing them out.
for (const b of [pause, button('Close'), again]) assert.equal(b.style.flex, '0 0 auto');
assert.equal(all.style.flex, '0 1 auto'); assert.ok(pause.style.minWidth);
// Run All Again starts work without asking: it holds its place while there is nothing for it
// to do, so a second failure cannot put it under a pointer that rests on Clear Failed.
assert.equal(again.style.visibility, 'hidden'); assert.notEqual(again.style.display, 'none'); assert.ok(again.getClientRects().length);
const before = moves; clear.fire('click'); all.fire('click'); s.rows.push(job('f2', 'failed', { index: 2 })); p.update(); await settle();
assert.ok(seen('Run All Again')); assert.ok(/Click again/.test(clear.textContent)); assert.ok(/Click again/.test(all.textContent));
assert.deepEqual([after(all), after(clear)], [['Pause', 'Close'], ['Run All Again']]); assert.equal(again.parentNode, clear.parentNode); assert.ok(moves - before < 12, 'only the new row was put in');
// It hides while it has the focus: the keys stay in the panel.
again.focus(); s.rows = s.rows.filter(r => r.id !== 'f2'); p.update(); await settle(); assert.ok(!seen('Run All Again')); assert.equal(document.activeElement, panel()); p.close();
""",
    "pause": r"""
const s = server([job('a')]); const p = open(s); await settle(); const go = s.hold('pause'), b = button('Pause');
b.fire('click'); b.fire('click'); await settle(); assert.deepEqual(names(s.calls), ['pause'], 'once while it is on its way'); go(); await settle(); assert.equal(b.textContent, 'Resume'); assert.ok(byText(panel(), 'Paused.'));
b.fire('click'); await settle(); assert.deepEqual(names(s.calls), ['pause', 'resume']); assert.equal(b.textContent, 'Pause');
s.refuse.pause = { code: 'x' }; b.fire('click'); await settle(); assert.deepEqual(told, [['error', "Couldn't pause the jobs."]]); assert.equal(b.textContent, 'Pause'); s.refuse = {}; b.fire('click'); await settle(); assert.equal(b.textContent, 'Resume'); p.close();
""",
    "focus_and_keys": r"""
const before = new El('button'); document.body.append(before); before.focus();
const s = server(['a', 'b'].map(id => job(id))); let closed = 0; const p = open(s, { onClose: () => { closed += 1; } }); await settle(); assert.equal(document.activeElement, panel());
// The focused button's row goes: the keys stay in the panel, not on the page under it.
const x = act('a', 'Remove from the list'); x.focus(); x.fire('click'); await settle(); assert.equal(document.activeElement, panel());
// Run Next hides on the row that is now first; the focus does not fall out either.
s.rows = ['a', 'b'].map(id => job(id)); p.update(); await settle(); const next = act('b', 'Run Next'); next.focus(); next.fire('click'); await settle(); assert.ok(panel().contains(document.activeElement)); assert.notEqual(document.activeElement, next);
// The same when the button only hides, in place: the job before it has started.
s.rows = ['a', 'b'].map(id => job(id)); p.update(); await settle(); act('b', 'Run Next').focus(); s.rows[0].state = 'sent'; p.update(); await settle(); assert.equal(document.activeElement, panel());
// No key reaches the editor; typing keys keep their own effect, the editor's chords have none.
for (const k of [' ', 'Delete', 'Enter', 'g']) { const e = key(k); assert.ok(e.stopped && !e.defaultPrevented, k); }
for (const k of ['z', 'Y', 's', 'o']) { const e = key(k, { ctrlKey: true }); assert.ok(e.stopped && e.defaultPrevented, k); } assert.ok(!key('c', { ctrlKey: true }).defaultPrevented);
// Tab goes round inside the panel, past buttons that are off or hidden; from its frame it goes in.
const stops = walk(panel()).filter(n => n.tagName === 'BUTTON' && visible(n) && !n.disabled); stops[0].focus(); assert.ok(!key('Tab').defaultPrevented, 'the browser moves it');
assert.ok(key('Tab', { shiftKey: true }).defaultPrevented); assert.equal(document.activeElement, stops.at(-1)); assert.ok(key('Tab').defaultPrevented); assert.equal(document.activeElement, stops[0]);
panel().focus(); assert.ok(!key('Tab').defaultPrevented); key('Tab', { shiftKey: true }); assert.equal(document.activeElement, stops.at(-1)); before.focus(); key('Tab'); assert.equal(document.activeElement, stops[0]);
// A held Enter or space presses once: it never answers what it asked.
for (const k of ['Enter', ' ']) assert.ok(key(k, { repeat: true }).defaultPrevented); assert.ok(!key('ArrowDown', { repeat: true, target: panel() }).defaultPrevented);
// Keys of an input method are its own.
assert.ok(!key('Escape', { isComposing: true }).stopped); assert.ok(panel());
assert.ok(key('Escape').stopped); assert.equal(panel(), undefined); assert.equal(closed, 1); assert.equal(document.activeElement, before, 'back where it was'); assert.ok(!key('Escape').stopped, 'nothing listens any more');
// A press outside closes it, one inside does not; closing twice is once.
const q = open(s, { onClose: () => { closed += 1; } }); await settle(); const back = panel().parentNode; back.fire('mousedown', { target: panel() }); assert.ok(panel()); back.fire('mousedown'); assert.equal(panel(), undefined); q.close(); assert.equal(closed, 2);
// The focus was outside at the close (another window's field): it is left there.
const other = new El('input'); document.body.append(other); before.focus(); const o = open(s); await settle(); other.focus(); o.close(); assert.equal(document.activeElement, other);
// Closed while an answer is on its way: it draws nothing.
const go = s.hold('list'), r = open(s); await settle(); r.close(); go(); await settle(); assert.equal(panel(), undefined);
""",
    "becoming_jobs": r"""
// A Generate in the question gets its jobs before the answer: the question stands, and its
// run id is still what is sent; the server knows its jobs by it. One that is gone is no error.
const own = [{ id: 'gen', view: false, title: 'Generate', lines: [], note: '' }], runs = []; let answer = { ok: true, payload: {} };
const s = server([]), p = open(s, { runs: () => own, cancelRun: async id => { runs.push(id); s.rows = []; return answer; } }); await settle();
const all = button('Cancel All'); all.fire('click'); assert.equal(all.textContent, 'Cancel 1 Generate? Click again.');
own.length = 0; p.update(); assert.equal(all.textContent, 'Cancel 1 Generate? Click again.', 'between the two there is nothing to see'); assert.equal(all.disabled, true);
s.rows = [job('a'), job('b')]; p.update(); await settle(); assert.equal(all.disabled, false); advance(400); all.fire('click'); await settle(); assert.deepEqual(runs, ['gen']); assert.deepEqual(s.calls, []); assert.deepEqual(seeds(), []);
own.push({ id: 'gone', view: true, title: 'View run', lines: [], note: '' }); answer = { ok: false, payload: { code: 'unknown_run' } }; p.update(); byLabel(panel(), 'Cancel this run').fire('click'); await settle(); assert.deepEqual(told, []);
answer = { ok: false, payload: { code: 'network' } }; byLabel(panel(), 'Cancel this run').fire('click'); await settle(); assert.deepEqual(told, [['error', "Couldn't cancel the run."]]); p.close();
""",
    "read_given_up": r"""
// One list is asked at a time, so one that hangs must end. A change may still happen: it is waited for.
const { createJobsClient } = await import(url('jobs_client.js')), inits = [];
const client = createJobsClient(async (path, init) => { inits.push(init); return { ok: true, status: 200, json: async () => { throw new Error('aborted'); } }; });
const read = await client.list(); assert.ok(inits[0].signal instanceof AbortSignal); assert.deepEqual([read.ok, read.payload.code], [false, 'network'], 'cut off halfway is no empty list');
assert.equal((await client.remove(['a'])).ok, true); assert.equal(inits[1].signal, undefined);
""",
    "slow_and_stale": r"""
const s = server(['a', 'b', 'c', 'd'].map(id => job(id))), p = open(s); await settle(); const slow = "ComfyUI hasn't answered yet. Waiting…";
// An answer asked for before a change is not drawn, also when it comes after the change is done.
s.rows.push(job('x')); let go = s.hold('list'); p.update(); await settle(); act('b', 'Remove from the list').fire('click'); await settle(); s.rows = [job('c'), job('d')];
go(); go = s.hold('list'); await settle(); assert.ok(!seeds().includes('x'), 'the answer from before is not drawn'); go(); await settle(); assert.deepEqual(seeds(), ['c', 'd']);
// A change that hangs is told, and the panel goes on when it answers.
go = s.hold('remove'); act('c', 'Remove from the list').fire('click'); advance(3999); await settle(); assert.ok(!byText(panel(), slow)); advance(1); assert.ok(byText(panel(), slow));
go(); await settle(); assert.ok(!byText(panel(), slow)); assert.deepEqual(seeds(), ['d']); advance(9000); await settle(); assert.ok(!byText(panel(), slow));
// Two quick moves, the second refused: the first stands.
s.rows = ['a', 'b', 'c', 'd'].map(id => job(id)); p.update(); await settle(); const hold = s.hold('list'); act('d', 'Run Next').fire('click'); await settle(); assert.deepEqual(s.rows.map(r => r.id), ['d', 'a', 'b', 'c']);
s.refuse.move = { code: 'x' }; act('c', 'Run Next').fire('click'); assert.deepEqual(seeds(), ['c', 'd', 'a', 'b']); await settle(); assert.deepEqual(seeds(), ['d', 'a', 'b', 'c']); hold(); await settle();
// A page nobody looks at reads nothing.
document.hidden = true; const reads = s.reads; advance(9000); await settle(); assert.equal(s.reads, reads); document.hidden = false; advance(2000); await settle(); assert.ok(s.reads > reads);
// Closed while a change hangs: no timer stays.
const stop = s.hold('remove'); act('a', 'Remove from the list').fire('click'); p.close(); const left = timers.size; stop(); await settle(); assert.equal(timers.size, left);
""",
    "toolbar": r"""
// The Jobs button, the Runs list's Open Jobs and the page's own runs, through the real toolbar.
const gc = await import(url('generate_controls.js')), P = await import(url('run_list_popover.js'));
const s = server([job('r', 'sent'), job('o', 'waiting', { project: 'Other' }), job('x', 'failed', { reason: { code: 'run_failed', text: 'It broke.' } })]), canceled = [], subs = new Set(); let status = null, fetched = 0;
const host = { projectId: 'P', jobs: s.client, details: new Map(), subscribe(f) { subs.add(f); return () => subs.delete(f); }, async cancelRun(id) { canceled.push(id); return { ok: true, payload: {} }; },
    async refreshStatus() { fetched += 1; host.details.set('run-x', 'ValueError: size'); } };
const say = extra => { status = { seq: (status?.seq ?? 0) + 1, runs: [{ run_id: 'run-x', state: 'failed', app_job_id: 'x' }, { run_id: 'run-r', state: 'running', app_job_id: 'r' }, { run_id: 'view', state: 'running', purpose: 'branch', template_name: 'Flow' }],
    jobs: { waiting: 0, total: 1, failed: 1, paused: null, running: null, saving: null, notice: null, revision: s.revision, ...extra } }; for (const f of subs) f(status); };
const plain = (text, title) => { const b = new El('button'); b.textContent = text; b.title = title; return b; };
const controls = gc.createGenerateControls({ host, makeButton: plain, setVariant() {}, makeStepButtons: () => new El('span'), buttonOptions: {} }); document.body.append(controls.element);
const jobsButton = controls.element.children[2], face = () => [jobsButton.textContent, jobsButton.getAttribute('aria-expanded')];
say(); assert.deepEqual(face(), ['Jobs · 1', 'false']); jobsButton.focus(); jobsButton.fire('click'); await settle(); assert.deepEqual(face(), ['Jobs · 1', 'true']);
// ComfyUI's own text needs a read of the page's session; the job's own run is not listed twice.
assert.equal(fetched, 1); assert.ok(rowOf('x').textContent.includes('It broke.') && rowOf('x').textContent.includes('ValueError: size')); assert.equal(items().filter(r => r.textContent.startsWith('View run')).length, 1); assert.equal(items().length, 4);
button('Cancel All').fire('click'); assert.ok(button('Cancel 2 jobs, 1 in other projects and 1 View run? Click again.'), 'the page names its project');
byLabel(panel(), 'Cancel this run').fire('click'); await settle(); assert.deepEqual(canceled, ['view']); assert.deepEqual(s.calls, []);
jobsButton.fire('click'); assert.equal(walk(document.body).filter(n => n.getAttribute('data-sonder-jobs-panel')).length, 1, 'one panel');
s.rows.push(job('n')); s.revision += 1; say(); await settle(); assert.ok(seeds().includes('n'), 'the status brings it at once');
key('Escape'); assert.deepEqual(face(), ['Jobs · 1', 'false']); assert.equal(document.activeElement, jobsButton);
// From the Runs list, and gone with the page.
const log = L.createRunLog(), view = R.createRunStatusView({ log }), chip = new El('button'); document.body.append(chip); view.setSurface('editor', { fixed: true });
driver({ app: true, log, ownerMatch: () => true, failureDetail: async () => '' }).applyAppRuns([{ run_id: 'q', state: 'running' }], { jobs: { waiting: 2, total: 2 } });
P.toggleRunList(chip, { log, status: view }); button('Open Jobs', document.body).fire('click'); await settle(); assert.ok(panel()); assert.ok(!button('Open Jobs', document.body));
controls.destroy(); assert.equal(panel(), undefined); assert.equal(subs.size, 0); P.toggleRunList(chip, { log, status: view }); assert.ok(!button('Open Jobs', document.body));
""",
}


@pytest.mark.parametrize("name", CASES)
def test_jobs_panel(name, tmp_path):
    run_js(SETUP + CASES[name], tmp_path, name)
