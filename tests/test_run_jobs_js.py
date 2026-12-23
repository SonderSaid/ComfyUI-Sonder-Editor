"""A list of jobs as the page tells it (feature break Plan D, Phase 2), over the real
Core, driver, log, router, Runs list and system notifier: the jobs run one at a time, so
between two of them nothing is active, and the batch goes on all the same."""
import pytest

from _mini_dom import run_js

SETUP = r"""
const Y = await import(url('run_system_notice.js'));
const P = await import(url('run_list_popover.js'));
const log = L.createRunLog(), status = R.createRunStatusView({ log });
let at = null; status.subscribe(p => { at = p; }); status.setSurface('editor', { fixed: true });
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
const told = []; Y.createRunSystemNotice({ log, enabled: () => true, inView: () => false, show: n => told.push(n) });
const make = (extra = {}) => driver({ app: true, log, ownerMatch: () => true, failureDetail: async () => '', ...extra });
const run = (id, state) => ({ run_id: id, prompt_id: `p-${id}`, state, template_name: 'Flow' });
const jobs = (waiting, extra = {}) => ({ waiting, total: waiting, paused: null, running: null, saving: null, ...extra });
const card = () => at.card && (at.card.verb || at.card.message);
const live = () => N.getSnapshot?.() ?? (() => { let l; N.subscribe(x => { l = x; })(); return l; })();
const progress = () => live().find(n => n.tier === 'progress');
"""

CASES = {
    "one_batch": r"""
// Three jobs with a gap after each: the hidden card stays hidden, one live item follows
// them all, and one notification goes out, after the last.
const d = make(); d.applyAppRuns([], { jobs: jobs(3) });
assert.equal(card(), 'Starting the next job'); assert.equal(at.card.run.waiting, 2); assert.equal(at.card.detail, '+2 waiting');
const id = progress().id;
d.applyAppRuns([run('a', 'running')], { jobs: jobs(2) }); assert.equal(card(), 'Running'); assert.equal(at.card.run.waiting, 2);
assert.equal(progress().id, id); status.hideCard();
const seen = []; log.subscribe(s => seen.push([s.active.length, s.results.length, s.waiting, s.more]));
seen.length = 0; d.applyAppRuns([run('a', 'landed')], { jobs: jobs(2) }); await settle();
assert.ok(seen.every(([active, , , more]) => active > 0 || more), 'the result and what waits are one step');
assert.equal(progress().id, id, 'the same item through the gap'); assert.equal(progress().verb, 'Starting the next job');
assert.equal(at.card, null); assert.deepEqual(told, []);
d.applyAppRuns([run('a', 'landed'), run('b', 'running')], { jobs: jobs(1) }); assert.equal(at.card, null);
d.applyAppRuns([run('a', 'landed'), run('b', 'landed')], { jobs: jobs(1) }); await settle(); assert.equal(at.card, null); assert.deepEqual(told, []);
d.applyAppRuns([run('b', 'landed'), run('c', 'running')], { jobs: jobs(0) }); await settle(); assert.deepEqual(told, []);
d.applyAppRuns([run('b', 'landed'), run('c', 'landed')], { jobs: jobs(0) }); await settle();
assert.deepEqual(told.map(n => n.title), ['3 runs ended']); assert.equal(at.card, null); assert.equal(progress(), undefined);
// The next Generate is a batch of its own.
d.applyAppRuns([run('c', 'landed')], { jobs: jobs(1) }); assert.equal(card(), 'Starting the next job');
""",
    "gap_words": r"""
// What the next job waits for, and since when.
assert.deepEqual(M.nextJobLine(jobs(1, { running: { project: 'Other', workflow: 'W' } })), { verb: 'Waiting for a job in Other', note: 'One job runs at a time', progress: null });
assert.equal(M.nextJobLine(jobs(1)).verb, 'Starting the next job');
const saving = M.nextJobLine(jobs(1, { saving: { left: 2, kinds: [], text: 'Waiting for 2 edits to save' } })); assert.notEqual(saving.verb, 'Starting the next job');
const d = make(); d.applyAppRuns([], { jobs: jobs(2, { running: { project: 'Other', workflow: 'W' } }) });
assert.equal(card(), 'Waiting for a job in Other'); const since = at.card.startedAt; assert.ok(since);
advance(4000); d.applyAppRuns([], { jobs: jobs(2) }); assert.equal(card(), 'Starting the next job'); assert.equal(at.card.startedAt, since);
d.applyAppRuns([run('a', 'running')], { jobs: jobs(1) }); advance(9000);
d.applyAppRuns([run('a', 'landed')], { jobs: jobs(1) }); assert.equal(at.card.startedAt, since + 13000, 'a new gap, a new clock');
""",
    "sent_again": r"""
// A try taken back before it ran leaves the runs and is waiting again: no result.
const d = make(); d.applyAppRuns([run('a', 'queued')], { jobs: jobs(0) });
d.applyAppRuns([], { jobs: jobs(1) }); await settle(); assert.equal(card(), 'Starting the next job'); assert.equal(log.state().results.length, 0);
d.applyAppRuns([run('a2', 'running')], { jobs: jobs(0) }); d.applyAppRuns([run('a2', 'landed')], { jobs: jobs(0) }); await settle();
assert.deepEqual(told.map(n => n.title), ['Take landed on the timeline']);
""",
    "waiting_alone": r"""
// Jobs that wait behind a pause, with nothing active: their number is still news to the
// Runs list, and so is that one comes next.
const seen = []; log.subscribe(s => seen.push([s.waiting, s.more]));
log.publish([], 0, { waiting: 2 }); log.publish([], 0, { waiting: 1 }); log.publish([], 0, { waiting: 1 }); log.publish([], 0, { waiting: 1, more: true });
assert.deepEqual(seen, [[2, false], [1, false], [1, true]]);
log.ended({ key: 'a' }, { waiting: 1 }); log.ended({ key: 'b' }, { waiting: 3, more: true }); assert.deepEqual(seen.slice(3), [[1, false], [3, true]]);
""",
    "pause_with_nothing_waiting": r"""
// Sonder's pause is news only to a page whose jobs it stops, and again after a Resume.
const d = make(), why = { by: 'sonder', code: 'unreachable', text: 'x' }; d.applyAppRuns([], { jobs: jobs(1) });
d.applyAppRuns([], { jobs: jobs(0, { paused: why, total: 3 }) }); await settle(); assert.deepEqual(told, []);
for (let i = 0; i < 2; i++) { d.applyAppRuns([], { jobs: jobs(1) }); d.applyAppRuns([], { jobs: jobs(1, { paused: why }) }); await settle(); }
assert.deepEqual(told.map(n => n.title), ['Jobs are paused', 'Jobs are paused']);
""",
    "removed": r"""
// The last waiting job goes: the batch is over, told as what ended in it.
const d = make(); d.applyAppRuns([run('a', 'running')], { jobs: jobs(1) });
d.applyAppRuns([run('a', 'landed')], { jobs: jobs(1) }); await settle(); assert.deepEqual(told, []);
d.applyAppRuns([run('a', 'landed')], { jobs: jobs(0) }); await settle(); assert.deepEqual(told.map(n => n.title), ['Take landed on the timeline']);
assert.equal(progress(), undefined); assert.equal(log.state().active.length, 0);
""",
    "reload_in_a_gap": r"""
// What ended before the page came is not told; what still waits is followed.
const d = make(); d.applyAppRuns([run('old', 'landed')], { primed: false, jobs: jobs(2) }); await settle();
assert.equal(card(), 'Starting the next job'); assert.equal(at.card.run.waiting, 1); assert.equal(log.state().results.length, 0);
d.applyAppRuns([run('old', 'landed'), run('b', 'running')], { jobs: jobs(1) }); d.applyAppRuns([run('b', 'landed')], { jobs: jobs(1) }); await settle(); assert.deepEqual(told, []);
""",
    "paused": r"""
// A pause ends the batch. Sonder's own is a failure to be told of, also with no run
// before it, and once; the user's and a restart's are not.
const d = make(); const why = { by: 'sonder', code: 'unreachable', text: "Sonder couldn't reach ComfyUI." };
d.applyAppRuns([], { jobs: jobs(2) }); d.applyAppRuns([], { jobs: jobs(2, { paused: why }) }); await settle();
assert.equal(progress(), undefined); assert.equal(at.card, null); assert.deepEqual(told.map(n => [n.title, n.body]), [['Jobs are paused', why.text]]);
assert.deepEqual([log.state().results[0].title, log.state().results[0].tier, log.state().waiting, log.state().more], ['Jobs are paused', 'error', 2, false]);
d.applyAppRuns([], { jobs: jobs(1, { paused: why }) }); await settle(); assert.equal(told.length, 1);
// After runs that ended, the pause is still the news.
told.length = 0; d.applyAppRuns([run('a', 'running')], { jobs: jobs(1) }); d.applyAppRuns([run('a', 'landed')], { jobs: jobs(1) }); await settle();
d.applyAppRuns([run('a', 'landed')], { jobs: jobs(1, { paused: why }) }); await settle(); assert.deepEqual(told.map(n => n.title), ['Jobs are paused']);
// Also after a failure that was told at once: not "2 runs ended".
told.length = 0; d.applyAppRuns([run('b', 'running')], { jobs: jobs(1) }); d.applyAppRuns([run('b', 'failed')], { jobs: jobs(1) }); await settle(); assert.equal(told.length, 1);
d.applyAppRuns([run('b', 'failed')], { jobs: jobs(1, { paused: why }) }); await settle(); assert.deepEqual(told.slice(1).map(n => n.title), ['Jobs are paused']);
told.length = 0; for (const by of ['user', 'restart']) { d.applyAppRuns([], { jobs: jobs(1) }); d.applyAppRuns([], { jobs: jobs(1, { paused: { by, code: '', text: '' } }) }); await settle(); } assert.deepEqual(told, []);
// Found on opening the page: the toast says it (`jobs_notice.js`), nothing is logged as new.
const count = log.state().results.length; const e = make(); e.applyAppRuns([], { primed: false, jobs: jobs(1, { paused: why }) }); await settle();
assert.equal(log.state().results.length, count); assert.deepEqual(told, []);
""",
    "title": r"""
// The tab's title goes from one job to the next, without the bare name in between.
document.addEventListener ||= () => {}; document.removeEventListener ||= () => {}; document.title ??= '';
const T = await import(url('page_title.js')); const page = T.createPageTitle({ log, status }); page.setBase('My Project');
const d = make(); advance(2000); d.applyAppRuns([run('a', 'running')], { jobs: jobs(1) }); advance(2000); assert.equal(document.title, 'Running · My Project');
const names = []; let title = document.title; Object.defineProperty(document, 'title', { get: () => title, set: v => { title = v; names.push(v); } });
advance(100); d.applyAppRuns([run('a', 'landed')], { jobs: jobs(1) }); await settle();
advance(300); d.applyAppRuns([run('a', 'landed'), run('b', 'running')], { jobs: jobs(0) }); advance(1500);
assert.ok(!names.includes('My Project'), names.join('|'));
d.applyAppRuns([run('a', 'landed'), run('b', 'landed')], { jobs: jobs(0) }); await settle(); assert.equal(title, 'My Project', 'after the last at once'); page.destroy();
""",
    "runs_list": r"""
// The Runs list says how many wait, in one line, never the one it already follows.
assert.deepEqual([0, 1, 5].map(P.waitingJobsText), ['', '1 job waiting', '5 jobs waiting']);
const d = make(); d.applyAppRuns([], { jobs: jobs(3) });
assert.deepEqual([log.state().active.map(r => r.title), log.state().waiting], [['Starting the next job'], 2]);
d.applyAppRuns([run('a', 'running')], { jobs: jobs(2) }); assert.equal(log.state().waiting, 2);
const anchor = new El('button'); document.body.append(anchor); P.toggleRunList(anchor, { log, status });
const lines = () => walk(document.body).filter(n => n.getAttribute('role') === 'listitem' && visible(n)).map(n => n.textContent);
const open = () => walk(document.body).find(n => n.tagName === 'BUTTON' && n.textContent === 'Open Jobs' && visible(n));
assert.ok(lines().some(t => t.startsWith('2 jobs waiting')), lines().join('|')); assert.ok(!open(), 'a page without the Jobs panel offers no way to it');
P.toggleRunList(anchor, { log, status }); let opened = 0; P.setJobsOpener(() => { opened += 1; }); P.toggleRunList(anchor, { log, status });
open().fire('click'); assert.equal(opened, 1); assert.ok(!lines().length, 'the list gives way to the panel');
P.toggleRunList(anchor, { log, status }); d.applyAppRuns([run('a', 'running')], { jobs: jobs(0) }); assert.ok(!lines().some(t => /waiting/.test(t))); assert.ok(!open());
P.setJobsOpener(null);
""",
}


@pytest.mark.parametrize("name", CASES)
def test_jobs_on_the_page(name, tmp_path):
    run_js(SETUP + CASES[name], tmp_path, name)
