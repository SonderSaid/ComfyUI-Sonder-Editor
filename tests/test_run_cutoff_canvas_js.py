"""Run Marks the Cutoff, Phase 1b.3: the canvas side of a mounted tab's View pane Run.

The real controller methods run against stand-ins (audit M3): widget revisions
apply in order, a gap takes the whole state, nothing older than what the page
holds is applied (audit M2), a new server epoch starts the count again; the
drain waits for its cutoff page, cycles the Controls relay with backoff, gives up
on a change with `not_applied`, applies the claim's state before dispatch, passes
the cutoff, and reports every claimed request, even one whose dispatch threw.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "web" / "js" / "editor_node_controller.js").read_text(encoding="utf-8")


def _method(signature):
    start = SOURCE.index("    " + signature)
    return SOURCE[start:SOURCE.index("\n    }\n", start) + len("\n    }\n")]


METHODS = "".join(_method(s) for s in (
    "_handleWidgetStateChanged(event) {",
    "_widgetRevFresh(rev, epoch) {",
    "_widgetRevFor() {",
    "_noteWidgetRev(value, { whole = false } = {}) {",
    "async _drainRunRequests() {",
))

PRELUDE = """
const delays = [];
const setTimeout = (f, ms) => { delays.push(ms); Promise.resolve().then(f); return 0; };
const BRANCH_WAIT_MS = 2000;
const api = { apiURL: (p) => p };
let pageIdValue = 'canvas-page';
const getRunCutoff = () => ({ pageId: () => pageIdValue });
const reports = [];
const reportRunRequest = (r) => { reports.push(r); return Promise.resolve(true); };
const claims = [];
let answers = [];
const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    claims.push({ url, body });
    const next = answers.shift() || { ok: true, requests: [] };
    return { json: async () => next };
};
class Controller {
    constructor() {
        this.log = []; this._destroyed = false; this._syncSubscribed = true; this._editorSessionTag = 'own';
        this._editorSessionId = 'canvas-session'; this._widgetRev = 0; this._widgetRevHost = 'host-1';
        this._controlsRelay = { cycle: async () => { this.log.push('cycle'); } };
        this.dispatchError = null;
    }
    _projectId() { return 'proj'; }
    _hostId() { return 'host-1'; }
    _nodeInShownGraph() { return this.shown !== false; }
    _sourceNodeId() { return '7'; }
    _recordDiagEvent() {}
    _applyRemoteWidgetState(values, source) { this.log.push(['apply', source, values]); }
    async runBranch(target, options) {
        this.log.push(['run', target, options]);
        if (this.dispatchError) throw this.dispatchError;
        return { state: 'queued', prompt_id: 'p-1' };
    }
METHODS
}
const out = {};
"""


def _run(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = PRELUDE.replace("METHODS", METHODS) + body + '\nconsole.log("RESULT=" + JSON.stringify(out));\n'
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, encoding="utf-8",
                            timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(next(l for l in result.stdout.splitlines() if l.startswith("RESULT="))[len("RESULT="):])


def test_widget_revisions_apply_in_order_take_a_gap_whole_and_never_go_back():
    out = _run("""
const c = new Controller();
const ev = (rev, extra = {}) => c._handleWidgetStateChanged({ project_id: 'proj', host_id: 'host-1', source_node_id: '7',
    rev, rev_epoch: 'E1', source_tag: 'other', values: { scene_id: 'v' + rev }, ...extra });
ev(1, { source_tag: 'own' });                       // own echo: advances, applies nothing
out.afterEcho = [c._widgetRevFor(), c.log.length];
ev(2);                                              // in order: applies
ev(2); ev(1);                                       // a duplicate and an older event: ignored
out.afterStale = [c._widgetRevFor(), c.log.length];
ev(5, { state: { scene_id: 'whole' } });            // a gap: the whole state
ev(7);                                              // a gap with no state: values, no revision
out.afterGap = [c._widgetRevFor(), c.log.map(e => e[1] + ':' + JSON.stringify(e[2]))];
out.olderClaim = c._widgetRevFresh(3, 'E1');        // a claim answer older than what it holds
out.sameClaim = c._widgetRevFresh(5, 'E1');
ev(1, { rev_epoch: 'E2' });                         // the server restarted: counting starts again
out.afterRestart = [c._widgetRevFor(), c.log.length];
""")
    assert out["afterEcho"] == [1, 0]
    assert out["afterStale"] == [2, 1]
    assert out["afterGap"] == [5, ['ws:{"scene_id":"v2"}', 'ws_gap:{"scene_id":"whole"}', 'ws:{"scene_id":"v7"}']]
    assert out["olderClaim"] is False and out["sameClaim"] is True
    assert out["afterRestart"] == [1, 4]


def test_the_drain_waits_for_its_page_cycles_the_relay_then_applies_state_before_it_dispatches():
    out = _run("""
const c = new Controller();
answers = [
    { ok: false, code: 'page_unknown' },
    { ok: true, requests: [], relay_now: ['r1'] },
    { ok: true, requests: [], relay_now: ['r1'] },
    { ok: true, requests: [{ request_id: 'R', target: '4', cutoff: { submission: 'c1.x' },
                             widget_state: { rev: 3, rev_epoch: 'E1', values: { scene_id: 's' } } }] },
];
await c._drainRunRequests();
out.log = c.log;
out.delays = delays;
out.claims = claims.map(x => ({ page: x.body.page_id, rev: x.body.widget_rev, na: x.body.not_applied || '' }));
out.reports = reports;
""")
    assert out["delays"] == [1000, 250, 500]
    assert out["log"] == ["cycle", "cycle", ["apply", "run_claim", {"scene_id": "s"}],
                          ["run", "4", {"receipt": "R", "cutoff": {"submission": "c1.x"}}]]
    assert [c["rev"] for c in out["claims"]] == [0, 0, 0, 0, 3]
    assert all(c["page"] == "canvas-page" and not c["na"] for c in out["claims"])
    assert out["reports"] == [{"projectId": "proj", "hostId": "host-1", "sessionId": "canvas-session",
                               "pageId": "canvas-page", "requestId": "R",
                               "outcome": {"state": "queued", "prompt_id": "p-1"}}]


def test_after_five_relay_cycles_the_claim_names_the_change_not_applied():
    out = _run("""
const c = new Controller();
answers = Array.from({ length: 5 }, () => ({ ok: true, requests: [], relay_now: ['r1'] }));
await c._drainRunRequests();
out.na = claims.map(x => x.body.not_applied || '');
out.delays = delays;
""")
    assert out["na"] == ["", "", "", "", "", "r1"]
    assert out["delays"] == [250, 500, 1000, 2000, 4000]


def test_a_dispatch_that_throws_still_reports_the_claimed_request_refused():
    out = _run("""
const c = new Controller();
c.dispatchError = new Error('boom');
console.warn = () => {};
answers = [{ ok: true, requests: [{ request_id: 'R', target: '4' }] }];
await c._drainRunRequests();
out.reports = reports.map(r => r.outcome);
""")
    assert out["reports"] == [{"state": "refused", "code": "dispatch_failed"}]


def test_a_claim_state_older_than_the_page_holds_is_not_applied():
    out = _run("""
const c = new Controller();
c._widgetRevFresh(undefined, 'E1');
c._noteWidgetRev(8, { whole: true });
answers = [{ ok: true, requests: [{ request_id: 'R', target: '4',
                                     widget_state: { rev: 7, rev_epoch: 'E1', values: { scene_id: 'old' } } }] }];
await c._drainRunRequests();
out.log = c.log.map(e => e[0]);
out.rev = c._widgetRevFor();
""")
    assert out["log"] == ["run"] and out["rev"] == 8


def test_an_editor_off_screen_claims_nothing_until_it_is_back():
    out = _run("""
const c = new Controller();
c.shown = false;
await c._drainRunRequests();
out.away = [claims.length, c._runRequestsHeld];
c.shown = true;
answers = [{ ok: true, requests: [{ request_id: 'R', target: '4' }] }];
await c._drainRunRequests();
out.back = [claims.length, c._runRequestsHeld, reports.length];
""")
    assert out["away"] == [0, True]
    assert out["back"] == [2, False, 1]


def test_a_claim_held_over_a_switch_reports_as_itself_and_the_new_connection_is_served():
    """Away and back while the server holds a claim: the old loop reports the request
    it claimed with the session that claimed it, then the new session claims its own."""
    out = _run("""
const c = new Controller();
let open;
const held = new Promise(resolve => { open = resolve; });
const run = c.runBranch.bind(c);
c.runBranch = async (...args) => { await held; return run(...args); };
answers = [{ ok: true, requests: [{ request_id: 'OLD', target: '4' }] },
           { ok: true, requests: [{ request_id: 'NEW', target: '4' }] }];
const draining = c._drainRunRequests();
for (let i = 0; i < 5; i++) await Promise.resolve();
c._editorSessionId = 'canvas-session-2';       // disconnected and connected again
await c._drainRunRequests();                   // the new connection's request
open();
await draining;
for (let i = 0; i < 40; i++) await Promise.resolve();
out.claims = claims.map(x => x.body.session_id);
out.reports = reports.map(r => [r.requestId, r.sessionId]);
""")
    assert out["claims"] == ["canvas-session", "canvas-session-2", "canvas-session-2"]
    assert out["reports"] == [["OLD", "canvas-session"], ["NEW", "canvas-session-2"]]
