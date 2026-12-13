"""Run Marks the Cutoff, Phase 1b.3, page side: the mounted tab's request client
(needs, seal, no deadline, progress, cancel, release), the View pane's words for a
waiting run, the canvas joining the tab's submission at the post, and the page's
retried report."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"


def _run(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    result = subprocess.run([node, "--input-type=module"], input=script, cwd=ROOT, capture_output=True,
                            encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


def _url(name):
    return json.dumps((JS / name).as_uri())


CLIENT = """
const mod = await import(%(client)s);
const calls = [], bodies = [];
let answers = [];
const fetchImpl = async (u, init) => {
    calls.push([init.method, u]);
    if (init.method === "DELETE") return { ok: true, status: 200, json: async () => ({ ok: true, state: "cancelled" }) };
    bodies.push(JSON.parse(init.body));
    const answer = answers.shift() || { ok: true, state: "pending", waiting: "turn" };
    if (answer === "down") throw new Error("offline");
    if (answer === "nojson") return { ok: false, status: 502, json: async () => { throw new Error("html"); } };
    return { ok: !!answer.ok, status: answer.ok ? 200 : 409, json: async () => answer };
};
const order = [], released = [];
const make = (sealed, extra = {}) => mod.createRunRequestClient({
    identity: () => ({ projectId: "P", hostId: "h", sessionId: "tab" }), apiURL: p => p, fetchImpl,
    flush: async () => { order.push("flush"); return true; },
    needs: async () => { order.push("needs"); return { widget_rev: 7, controls: ["c".repeat(32)] }; },
    seal: () => { order.push("seal"); return sealed; },
    release: sub => released.push(sub),
    pollMs: 1, mint: () => "id-" + bodies.length, ...extra,
});
const out = {};
"""


def test_the_request_names_its_needs_and_submission_and_follows_with_no_deadline():
    out = _run(CLIENT % {"client": _url("run_outputs_client.js")} + """
const progress = [];
answers = [{ ok: true, state: "pending", waiting: "changes", request_id: "id-0" },
    ...Array.from({ length: 40 }, () => ({ ok: true, state: "pending", waiting: "canvas", workflow: "Flow" })),
    "down", { ok: true, state: "claimed" }, { ok: true, state: "queued", prompt_id: "p1" }];
out.queued = await make({ submission: "c1.t.1.aa", pending: true }).runBranch("4", { onProgress: a => progress.push(a) });
out.order = order.splice(0);
out.first = bodies[0];
out.posts = bodies.length;
out.ids = [...new Set(bodies.map(b => b.request_id))];
out.progress = [progress[0], progress[1], progress.find(p => p.state === "reconnecting"), progress.at(-1)];
out.releasedAfterQueued = released.splice(0);
answers = [{ ok: true, state: "refused", code: "controls_rejected", change: { target: "t", reason: "r" } }];
out.refused = await make({ submission: "c1.t.2.bb", pending: true }).runBranch("4");
answers = [{ ok: true, state: "cancelled" }];
out.cancelled = await make({ submission: "c1.t.3.cc", pending: true }).runBranch("4");
answers = [{ ok: false, code: "canvas_host_disconnected" }];
out.lane = await make({ submission: "c1.t.4.dd", pending: true }).runBranch("4");
answers = [{ ok: true, state: "unconfirmed" }];
out.unconfirmed = await make({ submission: "c1.t.5.ee", pending: true }).runBranch("4");
out.released = released.splice(0);
// Audit M1: after the first post, the row ends the follow, never a gate code or a
// reply without JSON; a row the server no longer has reads unknown.
const before = bodies.length;
answers = [{ ok: true, state: "pending", waiting: "turn" }, { ok: false, code: "session_orphaned" }, "nojson",
    { ok: true, state: "queued", prompt_id: "p3" }];
out.throughGate = await make({ submission: "c1.t.6.ff", pending: true }).runBranch("4");
out.follows = bodies.slice(before).map(b => b.follow === true);
answers = [{ ok: true, state: "pending", waiting: "turn" }, { ok: false, code: "unknown_request" }];
out.lost = await make({ submission: "c1.t.7.gg", pending: true }).runBranch("4");
answers = [{ ok: true, state: "pending", waiting: "turn" }, { ok: false, code: "request_conflict" }];
out.conflict = await make({ submission: "c1.t.8.hh", pending: true }).runBranch("4");
out.releasedLater = released.splice(0);
answers = [{ ok: true, state: "queued", prompt_id: "p2" }];
await make({ submission: null, pending: false }).runBranch("4");
out.nothingPending = bodies.at(-1);
out.sealThrows = await make(null, { seal: () => { throw new Error("x"); } }).runBranch("4");
out.cancel = await make(null).cancel("id-9");
out.cancelCall = calls.at(-1);
console.log("RESULT=" + JSON.stringify(out));
""")
    assert out["order"] == ["flush", "needs", "seal"]
    assert out["first"] == {"host_id": "h", "session_id": "tab", "request_id": "id-0", "target": "4",
                            "needs": {"widget_rev": 7, "controls": ["c" * 32]}, "cutoff": {"submission": "c1.t.1.aa"}}
    assert out["queued"] == {"state": "queued", "prompt_id": "p1"}
    assert out["posts"] == 44 and out["ids"] == ["id-0"]  # no deadline: polled until it ended
    assert out["progress"][0] == {"state": "pending", "waiting": "changes", "request_id": "id-0"}
    assert out["progress"][1]["waiting"] == "canvas" and out["progress"][1]["workflow"] == "Flow"
    assert out["progress"][2] == {"state": "reconnecting", "request_id": "id-0"}
    assert out["progress"][3]["state"] == "claimed"
    assert out["releasedAfterQueued"] == []
    assert out["refused"] == {"state": "refused", "code": "controls_rejected", "change": {"target": "t", "reason": "r"}}
    assert out["cancelled"] == {"state": "cancelled"}
    assert out["lane"] == {"state": "refused", "code": "canvas_host_disconnected"}
    assert out["throughGate"] == {"state": "queued", "prompt_id": "p3"}
    assert out["follows"] == [False, True, True, True]
    assert out["lost"] == {"state": "unknown"}
    assert out["conflict"] == {"state": "refused", "code": "request_conflict"}
    assert out["releasedLater"] == ["c1.t.7.gg", "c1.t.8.hh"]
    assert out["unconfirmed"] == {"state": "unconfirmed"}
    # A refusal, a cancel and a lane refusal let go of the sealed edits; an
    # unconfirmed run may have been queued with them, so it keeps them.
    assert out["released"] == ["c1.t.2.bb", "c1.t.3.cc", "c1.t.4.dd"]
    assert "cutoff" not in out["nothingPending"]
    assert out["sealThrows"] == {"state": "refused", "code": "cutoff_seal_failed"}
    assert out["cancel"] == {"ok": True, "code": "", "state": "cancelled"}
    assert out["cancelCall"] == ["DELETE", "/sonder-editor/project/P/runs/requests/id-9?host_id=h&session_id=tab"]


def test_a_released_tab_learns_which_of_its_runs_were_not_started():
    """Validation fixes Phase 2.3 (565): the client keeps each request's settled outcome;
    `ownerEnded()` reads a followed request once more at once (no wait for the poll),
    and a Run still preparing then posts nothing and ends `owner_changed`. A request
    the canvas claimed before the release ends queued, never `owner_changed`."""
    out = _run(CLIENT % {"client": _url("run_outputs_client.js")} + """
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const until = async (check) => { for (let i = 0; i < 200 && !check(); i += 1) await tick(); return check(); };
// A waiting request: the poll is an hour, so only the release's read can end it.
answers = [{ ok: true, state: "pending", waiting: "turn" }, { ok: true, state: "refused", code: "owner_changed" }];
const waiting = make({ submission: "c1.t.1.aa", pending: true }, { pollMs: 3600000 });
const heard = [];
waiting.onSettled(entry => heard.push(entry));
const pending = waiting.runBranch("4");
await until(() => bodies.length === 1);
await tick();
out.beforeRelease = waiting.settled();
waiting.ownerEnded();
waiting.ownerEnded();  // idempotent: one read
out.waiting = await pending;
out.waitingPosts = bodies.length;
out.waitingFollow = bodies.at(-1).follow === true;
out.heard = heard;
out.settled = waiting.settled();
out.releasedSubmission = released.splice(0);
// A request the canvas claimed: the read says claimed, then it is queued.
bodies.length = 0;
answers = [{ ok: true, state: "pending", waiting: "turn" }, { ok: true, state: "claimed" },
    { ok: true, state: "queued", prompt_id: "p9" }];
const claimed = make({ submission: "c1.t.2.bb", pending: true }, { pollMs: 1 });
const claimedRun = claimed.runBranch("4");
await until(() => bodies.length === 1);
claimed.ownerEnded();
out.claimed = await claimedRun;
out.claimedSettled = claimed.settled();
// A Run still committing its panel at the release: nothing is sealed or posted.
bodies.length = 0; order.length = 0;
let openFlush;
const preparing = make({ submission: "c1.t.3.cc", pending: true }, {
    flush: () => new Promise(resolve => { openFlush = resolve; }) });
const preparingRun = preparing.runBranch("4");
await until(() => typeof openFlush === "function");
preparing.ownerEnded();
openFlush(true);
out.preparing = await preparingRun;
out.preparingPosts = bodies.length;
out.preparingOrder = order.splice(0);
out.preparingSettled = preparing.settled();
// Sealed at the release, not yet posted: its submission is let go of.
let openNeeds;
const sealing = make({ submission: "c1.t.4.dd", pending: true }, {
    needs: () => new Promise(resolve => { openNeeds = resolve; }) });
const sealingRun = sealing.runBranch("4");
await until(() => typeof openNeeds === "function");
sealing.ownerEnded();
openNeeds({ widget_rev: 1, controls: [] });
out.sealing = await sealingRun;
out.sealingPosts = bodies.length;
out.sealingReleased = released.splice(0);
console.log("RESULT=" + JSON.stringify(out));
process.exit(0);  // the hour-long poll timer would keep node alive
""")
    assert out["beforeRelease"] == []
    assert out["waiting"] == {"state": "refused", "code": "owner_changed"}
    assert out["waitingPosts"] == 2 and out["waitingFollow"] is True
    assert out["heard"] == out["settled"] == [{"request_id": "id-0", "state": "refused", "code": "owner_changed"}]
    assert out["releasedSubmission"] == ["c1.t.1.aa"]
    assert out["claimed"] == {"state": "queued", "prompt_id": "p9"}
    assert out["claimedSettled"] == [{"request_id": "id-0", "state": "queued", "code": ""}]
    assert out["preparing"] == {"state": "refused", "code": "owner_changed"}
    assert out["preparingPosts"] == 0 and out["preparingOrder"] == []
    assert out["preparingSettled"][0]["code"] == "owner_changed"
    assert out["sealing"] == {"state": "refused", "code": "owner_changed"}
    assert out["sealingPosts"] == 0
    assert out["sealingReleased"] == []  # it ended before sealing anything


def test_a_run_the_release_cut_short_still_reads_as_not_started():
    """Audit L5 (validation fixes Phase 2.3): a Run whose Controls flush the release
    itself failed, a first post the owner gate refused once the tab had lost its
    editor, and a release while a follow post was out all end as not started, and the
    last reads again at once instead of after the poll."""
    out = _run(CLIENT % {"client": _url("run_outputs_client.js")} + """
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const until = async (check) => { for (let i = 0; i < 200 && !check(); i += 1) await tick(); return check(); };
// The release fails the pending Controls write: the flush answers false after it.
let openFlush;
const flushing = make({ submission: "c1.t.1.aa", pending: true }, {
    flush: () => new Promise(resolve => { openFlush = resolve; }) });
const flushingRun = flushing.runBranch("4");
await until(() => typeof openFlush === "function");
flushing.ownerEnded();
openFlush(false);
out.flushing = await flushingRun;
out.flushingNotStarted = mod.refusedForOwnerChange(out.flushing);
// The owner gate refused the first post: the tab had already lost its editor.
for (const code of ["not_owner", "session_orphaned", "canvas_host_disconnected"]) {
    answers = [{ ok: false, code }];
    const outcome = await make({ submission: "", pending: false }).runBranch("4");
    (out.gate ||= {})[code] = mod.refusedForOwnerChange(outcome);
}
// Released while a post was out: the read after it does not wait for the poll,
// an hour here, so only the remembered wake can end that wait.
bodies.length = 0;
let holdFirst;
const slowFetch = async (u, init) => {
    bodies.push(JSON.parse(init.body));
    if (bodies.length === 1) await new Promise(resolve => { holdFirst = resolve; });
    const answer = bodies.length >= 2 ? { ok: true, state: "refused", code: "owner_changed" }
        : { ok: true, state: "pending", waiting: "turn" };
    return { ok: true, status: 200, json: async () => answer };
};
const following = make({ submission: "", pending: false }, { fetchImpl: slowFetch, pollMs: 3600000 });
const followingRun = following.runBranch("4");
await until(() => typeof holdFirst === "function");
following.ownerEnded();
const started = Date.now();
holdFirst();
out.following = await followingRun;
out.followingPosts = bodies.length;
out.followingQuick = Date.now() - started < 1000;
console.log("RESULT=" + JSON.stringify(out));
process.exit(0);
""")
    assert out["flushing"] == {"state": "refused", "code": "owner_changed"} and out["flushingNotStarted"]
    assert out["gate"] == {"not_owner": True, "session_orphaned": True, "canvas_host_disconnected": False}
    assert out["following"] == {"state": "refused", "code": "owner_changed"}
    assert out["followingPosts"] == 2 and out["followingQuick"] is True


def _show_released_source():
    source = (JS / "tab_entry.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("        showReleased: (reason, { unconfirmed = [] } = {}) => {")
    end = source.index("\n        },\n    });", start) + len("\n        }")
    return "const showReleased = " + source[start:end].strip()[len("showReleased: "):] + ";"


def test_the_released_blocker_adds_the_line_when_a_waiting_run_was_not_started():
    """Audit L6 (validation fixes Phase 2.3): `showReleased` as shipped, with the real
    request client and wording. A refusal already settled shows the line at once; one
    that arrives after the release shows it then; a claimed Run shows none."""
    out = _run(CLIENT % {"client": _url("run_outputs_client.js")} + """
const { releasedPageText, RUN_NOT_STARTED_LINE } = await import(%(session)s);
const { refusedForOwnerChange } = mod;
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const until = async (check) => { for (let i = 0; i < 200 && !check(); i += 1) await tick(); return check(); };
const diag = [];
const tabDiagRecord = (name) => diag.push(name);
const setStatus = () => {};
const document = { body: { classList: { add() {} } } };
const blocker = { style: {} }, statusPill = { remove() {} };
const window = { close() {} };
let shown = [];
const createPageBlocker = () => ({ show: (view) => shown.push(view.more || "") });
const releaseTab = async (runRequests, reason) => {
    shown = [];
    %(show)s
    showReleased(reason);
    await tick(); await tick();
};
// A Run refused before the release reached this page: the line at once.
answers = [{ ok: false, code: "not_owner" }];
const early = make({ submission: "", pending: false });
await early.runBranch("4");
await releaseTab(early, "force_release");
out.early = shown.slice();
// A Run still waiting: the release reads it once more; its refusal adds the line.
answers = [{ ok: true, state: "pending", waiting: "turn" }, { ok: true, state: "refused", code: "owner_changed" }];
const waiting = make({ submission: "", pending: false }, { pollMs: 3600000 });
const run = waiting.runBranch("4");
await until(() => bodies.length >= 2);
await releaseTab(waiting, "force_release");
await run;
await tick();
out.late = shown.slice();
// A Run the canvas claimed: no line.
answers = [{ ok: true, state: "queued", prompt_id: "p1" }];
const claimed = make({ submission: "", pending: false });
await claimed.runBranch("4");
await releaseTab(claimed, "force_release");
out.claimed = shown.slice();
out.line = RUN_NOT_STARTED_LINE;
out.diag = diag;
console.log("RESULT=" + JSON.stringify(out));
process.exit(0);
""" % {"session": _url("mounted_session.js"), "show": _show_released_source()})
    line = out["line"]
    assert len(out["early"]) == 1 and out["early"][0].startswith(line)
    assert len(out["late"]) == 2 and line not in out["late"][0] and out["late"][1].startswith(line)
    assert out["claimed"] and all(line not in more for more in out["claimed"])
    assert out["diag"].count("tab_released_run_not_started") == 1


def test_the_pane_says_what_a_waiting_run_waits_for_and_offers_cancel_until_claimed():
    out = _run(f"""
const M = await import({_url("views_model.js")});
const out = {{
    chips: [{{state: "pending", waiting: "canvas", workflow: "Flow"}}, {{state: "pending", waiting: "canvas"}},
        {{state: "pending", waiting: "changes"}}, {{state: "pending", waiting: "turn"}}, {{state: "claimed"}},
        {{state: "reconnecting"}}, {{state: "queued"}}, null].map(M.requestChip),
    cancel: [M.cancelAvailability({{state: "starting", settled: false, request: {{state: "pending"}}}}),
        M.cancelAvailability({{state: "starting", settled: false, request: {{state: "claimed"}}}})],
    outcomes: [M.normalizeOutcome({{state: "cancelled"}}, "mounted"), M.normalizeOutcome({{state: "unknown"}}, "mounted"),
        M.normalizeOutcome({{state: "unknown"}}, "canvas"),
        M.normalizeOutcome({{state: "refused", code: "controls_rejected", change: {{target: "t", reason: "Out of range"}}}}, "mounted")],
    words: ["owner_changed", "controls_rejected", "controls_unknown", "controls_not_applied", "cutoff_not_issued",
        "cutoff_lost", "cutoff_join_failed", "cutoff_seal_failed"].map(code => M.refusalText({{code}})),
    notices: M.REQUEST_NOTICES,
}};
console.log("RESULT=" + JSON.stringify(out));
""")
    assert out["chips"] == ['Open "Flow" on the ComfyUI page to run', "Open its workflow on the ComfyUI page to run",
                            "Waiting for the canvas to apply your changes", "Waiting for the canvas",
                            "Starting on the canvas", "Reconnecting…", None, None]
    assert out["cancel"][0] == {"show": True, "enabled": True, "reason": "Cancel this run"}
    assert out["cancel"][1]["show"] and not out["cancel"][1]["enabled"]
    assert out["outcomes"][:3] == [{"state": "cancelled"}, {"state": "unknown"}, {"state": "unconfirmed"}]
    assert out["outcomes"][3]["message"] == "A Controls change was refused: Out of range"
    assert all(word and "Sonder could not run" not in word for word in out["words"])
    # Every code is worded; a lane refusal and a seal failure of the tab say the same.
    assert len(set(out["words"])) == len(out["words"]) - 1
    assert out["notices"]["unknown"] == "The canvas closed while starting this run. Check ComfyUI's queue."


def test_a_tab_run_joins_the_tabs_submission_and_the_report_retries_until_acknowledged():
    out = _run(f"""
const R = await import({_url("run_registration.js")});
const joined = [];
const cutoff = {{ joinRun: sub => joined.push(sub), seal: () => {{ throw new Error("must not seal"); }} }};
const data = {{ output: {{ "5": {{ class_type: "SonderEditor", inputs: {{}} }}, "9": {{ class_type: "Out", inputs: {{}} }} }} }};
const out = {{}};
const tabRun = R.joinTabRun(data, "c1.t.1.aa", cutoff, () => "host-A");
out.joined = joined;
out.stamp = tabRun.data.output["5"]._meta.sonder_cutoff;
out.submission = tabRun.submission;
out.untouched = !data.output["5"]._meta;
out.noEditor = R.joinTabRun({{ output: {{ "9": {{ class_type: "Out", inputs: {{}} }} }} }}, "c1.t.1.aa", cutoff).submission;
try {{ R.joinTabRun(data, "c1.t.1.aa", {{ joinRun: () => {{ throw new Error("boom"); }} }}); }}
catch (error) {{ out.failed = error.message; }}
const replies = [null, {{ status: 503, body: {{ ok: false }} }}, {{ status: 200, body: {{ ok: true }} }}];
const sent = [], timers = [];
const fetchImpl = async (url, init) => {{
    sent.push([url, JSON.parse(init.body)]);
    const reply = replies.shift();
    if (!reply) throw new Error("offline");
    return {{ status: reply.status, json: async () => reply.body }};
}};
const setTimer = (fn, ms) => {{ timers.push(ms); queueMicrotask(fn); }};
const args = {{ projectId: "P", hostId: "h", sessionId: "canvas", pageId: "page-1", requestId: "r1",
    outcome: {{ state: "queued", prompt_id: "p1" }} }};
out.acked = await R.reportRunRequest(args, {{ fetchImpl, setTimer }});
out.sent = sent.length;
out.body = sent[0][1];
out.url = sent[0][0];
out.timers = timers;
replies.push({{ status: 409, body: {{ ok: false, code: "not_claimer" }} }});
out.stopped = await R.reportRunRequest({{ ...args, requestId: "r2" }}, {{ fetchImpl, setTimer }});
out.sentAfter = sent.length;
console.log("RESULT=" + JSON.stringify(out));
""")
    assert out["joined"] == ["c1.t.1.aa"] and out["submission"] is None and out["untouched"]
    assert out["stamp"]["id"] == "c1.t.1.aa" and out["stamp"]["h"] == "host-A"
    assert out["noEditor"] is None
    assert out["failed"] == "Sonder could not record this run's pending edits"
    assert out["acked"] is True and out["sent"] == 3 and out["timers"] == [500, 1000]
    assert out["url"] == "/sonder-editor/project/P/runs/requests/r1/report"
    assert out["body"] == {"host_id": "h", "session_id": "canvas", "page_id": "page-1",
                           "outcome": {"state": "queued", "prompt_id": "p1"}}
    assert out["stopped"] is False and out["sentAfter"] == 4
