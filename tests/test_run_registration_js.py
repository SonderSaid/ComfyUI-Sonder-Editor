"""The canvas page's run registration wrapper around api.queuePrompt."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    url = (ROOT / "web" / "js" / "run_registration.js").as_uri()
    script = f"""
const mod = await import({json.dumps(url)});
const controller = (project, host, session) => ({{ _projectId: () => project, _hostId: () => host, _editorSessionId: session }});
const inner = {{ id: 7, _sonderController: controller("P", "page:7", "canvas-s") }};
const root = {{ _nodes: [
    {{ id: 1, _sonderController: controller("P", "page:1", "canvas-s") }},
    {{ id: 5, subgraph: {{ _nodes: [inner] }} }},
    {{ id: 6, subgraph: {{ _nodes: [inner] }} }},
    {{ id: 9 }},
] }};
const out = [];
{body}
console.log("RESULT=" + JSON.stringify(out));
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


def test_stamps_shallow_copies_per_host_and_maps_subgraph_keys():
    (result,) = _run("""
const data = { output: {
    "1": { class_type: "SonderEditor", inputs: {}, _meta: { title: "Editor" } },
    "5:7": { class_type: "SonderEditor", inputs: {} },
    "6:7": { class_type: "SonderEditor", inputs: {} },
    "9": { class_type: "KSampler", inputs: {} },
}, workflow: { id: "wf" } };
const frozen = JSON.stringify(data);
let n = 0;
const { data: sent, registrations } = mod.stampReceipts(data, root, { partial: true, mint: () => `r${++n}` });
out.push({ untouched: JSON.stringify(data) === frozen, sent, registrations });
""")
    assert result["untouched"] is True
    sent = result["sent"]["output"]
    assert sent["1"]["_meta"] == {"title": "Editor", "sonder_receipt": "r1"}
    # One shared definition behind two instance keys: one host, both keys.
    assert sent["5:7"]["_meta"]["sonder_receipt"] == sent["6:7"]["_meta"]["sonder_receipt"] == "r2"
    assert "_meta" not in sent["9"]
    assert result["registrations"] == [
        {"receipt": "r1", "project_id": "P", "host_id": "page:1", "session_id": "canvas-s", "editors": ["1"], "purpose": "branch"},
        {"receipt": "r2", "project_id": "P", "host_id": "page:7", "session_id": "canvas-s", "editors": ["5:7", "6:7"], "purpose": "branch"},
    ]


def test_wrapper_calls_through_at_once_on_api_and_tolerates_failed_registration():
    (result,) = _run("""
const calls = [], posts = [];
const api = {
    apiURL: (p) => "/api" + p,
    queuePrompt: function (number, data, options) { calls.push({ self: this === api, number, data, options }); return Promise.resolve({ prompt_id: "x" }); },
};
let release;
const fetchImpl = (url, init) => { posts.push({ url, body: JSON.parse(init.body) }); return new Promise((r) => { release = r; }); };
const warnings = [];
mod.installRunRegistration({ api, app: { graph: root }, fetchImpl, warn: (m) => warnings.push(m) });
const again = mod.installRunRegistration({ api, app: { graph: root }, fetchImpl });
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} } } };
// Another wrapper calling through with the wrong receiver.
const answer = await api.queuePrompt.call({ notApi: true }, 0, data, { partialExecutionTargets: [] });
const plain = { output: { "9": { class_type: "KSampler", inputs: {} } } };
await api.queuePrompt(0, plain, {});
release({ ok: false, status: 409 });
await new Promise((r) => setTimeout(r, 10));
out.push({ again, answer, calls: calls.map(c => ({ self: c.self, stamped: !!c.data.output["1"]?._meta?.sonder_receipt, same: c.data === plain })),
           posts: posts.map(p => ({ url: p.url, purpose: p.body.purpose, editors: p.body.editors })), original: !!data.output["1"]._meta, warnings: warnings.length });
""")
    assert result["again"] is False
    assert result["answer"] == {"prompt_id": "x"}
    assert result["calls"] == [{"self": True, "stamped": True, "same": False}, {"self": True, "stamped": False, "same": True}]
    assert result["posts"] == [{"url": "/api/sonder-editor/runs/register", "purpose": "run", "editors": ["1"]}]
    assert result["original"] is False
    assert result["warnings"] == 1


MODES_ROOT = """
const manifest = JSON.stringify({ v: 1, bindings: {}, notes: {},
    presets: { a: { name: "Alpha", order: 0, members: {} } },
    preset_categories: { task: { name: "Task", order: 0, choices: ["a"] } } });
root._nodes.push({ id: 20, type: "SonderControlRelay", mode: 0, widgets: [{ name: "manifest", value: manifest }] });
"""


def test_a_run_with_modes_registers_them_read_from_a_copy_and_falls_back_past_the_cap():
    """Phase 3: the receipt's Modes are captured at submission, read as the panel
    reads them, without touching the queued output; past the server's cap (or on
    its 413) the run still registers, without them."""
    (result,) = _run(MODES_ROOT + """
const posts = [];
let refuse = false;
const api = { apiURL: (p) => p, queuePrompt: () => Promise.resolve({ prompt_id: "pm" }) };
const fetchImpl = (url, init) => { const body = JSON.parse(init.body); posts.push({ url, controls: !!body.controls, body });
    return Promise.resolve(refuse && body.controls ? { ok: false, status: 413 } : { ok: true, status: 200 }); };
const registered = [];
mod.installRunRegistration({ api, app: { graph: root }, fetchImpl, onRegistered: (pid) => registered.push(pid) });
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} }, "4": { class_type: "KSampler", inputs: { text: "{a|b}" } } } };
const frozen = JSON.stringify(data);
await api.queuePrompt(0, data, {});
await new Promise((r) => setTimeout(r, 10));
const first = posts[0];
refuse = true;
await api.queuePrompt(0, data, {});
await new Promise((r) => setTimeout(r, 10));
out.push({ untouched: JSON.stringify(data) === frozen, controls: first.controls, editorKey: first.body.controls?.editor_key,
           census: first.body.controls?.relay_census, promptKeys: Object.keys(first.body.controls?.prompt || {}).sort(),
           retried: posts.slice(1).map(p => p.controls), registered,
           small: JSON.parse(mod.registrationBody({ receipt: "r" }, { prompt: { x: "y".repeat(100) } }, 50)) });
""")
    assert result["untouched"] is True and result["controls"] is True
    assert result["editorKey"] == "1"
    assert result["census"]["active"] == 1
    assert result["promptKeys"] == ["1", "4"]
    assert result["retried"] == [True, False]  # the 413 retry drops only the Modes
    assert result["registered"] == ["pm", "pm"]
    assert result["small"] == {"receipt": "r"}


def test_a_workflow_without_modes_sends_none_and_a_preregistered_run_sends_only_them():
    (result,) = _run("""
const posts = [];
const api = { apiURL: (p) => p, queuePrompt: () => Promise.resolve({ prompt_id: "pn" }) };
mod.installRunRegistration({ api, app: { graph: root }, fetchImpl: (url, init) => { posts.push({ url, controls: !!JSON.parse(init.body).controls }); return Promise.resolve({ ok: true }); } });
await api.queuePrompt(0, { output: { "1": { class_type: "SonderEditor", inputs: {} } } }, {});
await new Promise((r) => setTimeout(r, 10));
const plain = posts.slice();
""" + MODES_ROOT + """
posts.length = 0;
const stamped = mod.stampReceipts({ output: { "1": { class_type: "SonderEditor", inputs: {} } } }, root,
    { receiptFor: () => "pre-1" });
out.push({ plain, pre: stamped.registrations.map(r => [r.receipt, r.preregistered === true]) });
""")
    assert result["plain"] == [{"url": "/sonder-editor/runs/register", "controls": False}]
    assert result["pre"] == [["pre-1", True]]


def test_outputs_client_routes_hints_to_its_own_host_and_session():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    url = (ROOT / "web" / "js" / "run_outputs_client.js").as_uri()
    script = f"""
const mod = await import({json.dumps(url)});
const urls = [];
const fetchImpl = (u, init) => {{ urls.push({{ u, headers: init?.headers || {{}} }}); return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true }}) }}); }};
const canvas = mod.createRunOutputsClient({{ mode: "canvas", apiURL: p => p, fetchImpl,
    identity: () => ({{ projectId: "P", hostId: "h1", sessionId: "s1" }}) }});
let runIds = [];
const sdk = mod.createRunOutputsClient({{ mode: "sdk", apiURL: p => p, fetchImpl,
    identity: () => ({{ projectId: "P", sessionId: "sdk-1", secret: "x", tabSessionId: "t", runIds: () => runIds }}) }});
const seen = [];
canvas.onOutputsChanged(e => seen.push(["canvas", e.seq]));
const stop = sdk.onOutputsChanged(e => seen.push(["sdk", e.seq]));
const hint = (seq, extra) => ({{ type: "outputs_changed", seq, host_ids: [], run_ids: [], ...extra }});
mod.publishRunEvent("P", hint(1, {{ host_ids: ["h1"] }}));
mod.publishRunEvent("Q", hint(2, {{ host_ids: ["h1"] }}));
runIds = ["r1"];
mod.publishRunEvent("P", hint(3, {{ run_ids: ["r2"] }}));
mod.publishRunEvent("P", hint(4, {{ run_ids: ["r1"] }}));
stop();
mod.publishRunEvent("P", hint(5, {{ run_ids: ["r1"], host_ids: ["h2"] }}));
await canvas.readOutputs(["a", "b"], {{ workflowId: "wf" }});
await sdk.readRun("p 1");
console.log("RESULT=" + JSON.stringify({{ seen, urls }}));
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    out = json.loads(next(l for l in result.stdout.splitlines() if l.startswith("RESULT="))[len("RESULT="):])
    # Hint 1 is the canvas host's (and the SDK, knowing no runs yet, takes any); 2 is
    # another project; 3 is another session's run; 5 arrives after the SDK stopped.
    assert out["seen"] == [["canvas", 1], ["sdk", 1], ["sdk", 4]]
    assert out["urls"][0]["u"] == "/sonder-editor/project/P/runs/outputs?host_id=h1&session_id=s1&sources=a%2Cb&workflow_id=wf"
    assert out["urls"][1]["u"] == "/sonder-editor/sdk/session/sdk-1/runs/p%201?"
    assert out["urls"][1]["headers"] == {"X-Sonder-SDK-Session": "x", "X-Sonder-Tab-Session": "t"}


def test_a_prompt_comfyui_refuses_registers_nothing():
    (result,) = _run("""
const posts = [];
let reply;
const api = { apiURL: (p) => p, queuePrompt: () => reply };
mod.installRunRegistration({ api, app: { graph: root }, fetchImpl: (url, init) => { posts.push(url); return Promise.resolve({ ok: true }); } });
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} } } };
reply = Promise.reject(new Error("prompt_outputs_failed_validation"));
const refused = await api.queuePrompt(0, data, {}).then(() => "resolved", () => "rejected");
reply = Promise.resolve({ error: "no prompt_id" });
await api.queuePrompt(0, data, {});
await new Promise((r) => setTimeout(r, 10));
const before = posts.length;
reply = Promise.resolve({ prompt_id: "p" });
await api.queuePrompt(0, data, {});
await new Promise((r) => setTimeout(r, 10));
out.push({ refused, before, after: posts.length });
""")
    # The caller still sees ComfyUI's refusal; only an accepted prompt registers.
    assert result == {"refused": "rejected", "before": 0, "after": 1}


def _branch(body: str):
    return _run("""
const capPosts = [];
const fetchImpl = (url, init) => {
    if (String(url).includes("/runs/capability")) return Promise.resolve({ ok: true, json: async () => ({ branch: { ok: true, reason: "" } }) });
    capPosts.push({ url, body: JSON.parse(init.body) });
    return Promise.resolve({ ok: true });
};
const output = {
    "1": { class_type: "SonderEditor", inputs: {} },
    "4": { class_type: "PreviewImage", inputs: {} },
    "8": { class_type: "KSampler", inputs: {} },
    "9": { class_type: "SonderControlRelay", inputs: {} },
};
let reply = (data, options) => Promise.resolve({ prompt_id: "pid-" + options.partialExecutionTargets.join(",") });
const api = { apiURL: (p) => p, queuePrompt: (n, data, options) => reply(data, options) };
let deferred = null;
const app = {
    graph: root,
    graphToPrompt: async () => ({ output, workflow: { id: "wf" } }),
    // Native app.queuePrompt: with another queue processing it returns false at once
    // and submits later; otherwise it submits and returns true.
    queuePrompt: async (n, b, ids) => {
        const submit = () => api.queuePrompt(n, { output: { ...output } }, { partialExecutionTargets: ids }).catch(() => {});
        if (deferred) { deferred.push(submit); return false; }
        await submit();
        return true;
    },
};
mod.resetBranchRunsForTests();
mod.installRunRegistration({ api, app, fetchImpl, isOutputNode: (c) => c === "PreviewImage" || c === "SonderControlRelay" });
""" + body)


def test_run_branch_matches_its_queued_prompt_and_refusals():
    (result,) = _branch("""
const queued = await mod.runBranch("4", { hostId: "page:1" });
const notOutput = await mod.runBranch("8");
const relay = await mod.runBranch("9");
const missing = await mod.runBranch("77");
reply = () => Promise.reject(Object.assign(new Error("bad"), { response: { error: { type: "prompt_outputs_failed_validation" }, node_errors: { "4": { errors: [] } } } }));
const refused = await mod.runBranch("4");
await new Promise((r) => setTimeout(r, 10));
out.push({ queued, notOutput, relay, missing, refused, posts: capPosts.map(p => [p.body.purpose, p.body.editors]) });
""")
    assert result["queued"] == {"state": "queued", "prompt_id": "pid-4"}
    assert result["notOutput"] == {"state": "refused", "code": "branch_not_output"}
    assert result["relay"] == {"state": "refused", "code": "branch_not_output"}
    assert result["missing"] == {"state": "refused", "code": "branch_not_in_prompt"}
    assert result["refused"] == {"state": "refused", "code": "prompt_outputs_failed_validation"}
    # Only the accepted branch registered, as a branch.
    assert result["posts"] == [["branch", ["1"]]]


def test_branch_refusal_describes_the_submitted_inputs_and_keeps_the_native_rejection():
    (result,) = _branch(r"""
const badChoice = input_name => ({
    type: "value_not_in_list", message: "private server text", details: "private path",
    extra_info: { input_name, received_value: "untrusted echo", input_config: [["private option"]] },
});
const rejection = Object.assign(new Error("native error"), { response: {
    error: { type: "prompt_outputs_failed_validation" },
    node_errors: {
        "5:7": { errors: [badChoice("scheduler"), badChoice("scheduler"), null] },
        "5:8": { errors: [badChoice("sampler_name")] },
        "5:9": { errors: [badChoice("secret"), { type: "exception_in_validation", details: "private exception" }] },
        "5:10": { errors: [{ type: "value_bigger_than_max", extra_info: { input_name: "width", input_config: ["INT", { max: 64 }] } }] },
        "5:11": { errors: [{ type: "required_input_missing", extra_info: { input_name: "image" } }] },
        "5:12": { errors: [{ type: "required_input_missing", extra_info: { input_name: "second" } }] },
        "5:13": { errors: [{ type: "required_input_missing", extra_info: { input_name: "third" } }] },
    },
} });
let seen;
app.queuePrompt = async (n, b, ids) => {
    const submitted = { ...output,
        "5:7": { class_type: "BasicScheduler", _meta: { title: "Schedule\n\u202e" }, inputs: { scheduler: "bong_tangent" } },
        "5:8": { class_type: "KSamplerSelect", inputs: { sampler_name: "res_2s" } },
        "5:9": { class_type: "CustomCombo", inputs: { secret: "credential-like-value" } },
        "5:10": { class_type: "Latent", inputs: { width: 96 } },
    };
    try { await api.queuePrompt(n, { output: submitted }, { partialExecutionTargets: ids }); }
    catch (error) { seen = error; }
};
reply = () => Promise.reject(rejection);
const outcome = await mod.runBranch("4");
out.push({ outcome, sameRejection: seen === rejection, posts: capPosts.length });
""")
    assert result["sameRejection"] and result["posts"] == 0
    assert set(result["outcome"]) == {"state", "code", "problems"}
    lines = result["outcome"]["problems"]
    assert lines[:2] == [
        "“Schedule · scheduler”: “bong_tangent” isn't one of its choices on this ComfyUI.",
        "“KSamplerSelect · sampler_name”: “res_2s” isn't one of its choices on this ComfyUI.",
    ]
    assert "CustomCombo · secret" in lines[2] and "credential" not in " ".join(lines)
    assert "private" not in " ".join(lines) and "untrusted echo" not in " ".join(lines)
    assert "96 is above its maximum, 64" in lines[4]
    assert len(lines) == 7 and lines[-1].startswith("+2 more.")


def test_run_branch_waits_behind_another_queue_then_gives_up_unconfirmed():
    (result,) = _branch("""
deferred = [];
const first = mod.runBranch("4");
await new Promise((r) => setTimeout(r, 20));
const busy = await mod.runBranch("4");
// The queue frees up: the deferred submit runs and answers the waiting caller.
await deferred.shift()();
const answered = await first;
// Deferred again, never submitted within the wait: unconfirmed, and the slot frees.
const realTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => realTimeout(fn, ms >= 30000 ? 5 : ms);
const second = await mod.runBranch("4");
globalThis.setTimeout = realTimeout;
const late = deferred.shift();
deferred = null;
await late();
await new Promise((r) => setTimeout(r, 10));
const after = await mod.runBranch("4");
out.push({ busy, answered, second, after, purposes: capPosts.map(p => p.body.purpose) });
""")
    assert result["busy"] == {"state": "busy"}
    assert result["answered"] == {"state": "queued", "prompt_id": "pid-4"}
    assert result["second"] == {"state": "unconfirmed"}
    assert result["after"] == {"state": "queued", "prompt_id": "pid-4"}
    # The late submit still registered (observed), answering no caller.
    assert result["purposes"] == ["branch", "branch", "branch"]


def test_a_branch_never_queues_another_workflow():
    """The asking Editor's workflow left the screen: while the prompt was built, or
    while ComfyUI held the submission behind another (frontend 1.60 builds it then)."""
    (result,) = _branch("""
let shown = false, posts = 0;
reply = () => { posts++; return Promise.resolve({ prompt_id: "p" }); };
const early = await mod.runBranch("4", { shown: () => shown });
shown = true;
deferred = [];
const waiting = mod.runBranch("4", { shown: () => shown });
await new Promise((r) => setTimeout(r, 20));
shown = false;
const held = deferred.shift();
deferred = null;
await held().catch(() => {});
const late = await waiting;
shown = true;
const after = await mod.runBranch("4", { shown: () => shown });
await new Promise((r) => setTimeout(r, 10));
out.push({ early, late, after, posts, registered: capPosts.length });
""")
    changed = {"state": "refused", "code": "run_workflow_changed"}
    assert result["early"] == changed and result["late"] == changed
    assert result["after"] == {"state": "queued", "prompt_id": "p"}
    assert result["posts"] == 1 and result["registered"] == 1


def test_a_mounted_request_runs_under_its_preregistered_receipt():
    (result,) = _branch("""
let stamped = null;
reply = (data, options) => { stamped = data.output["1"]._meta.sonder_receipt; return Promise.resolve({ prompt_id: "p" }); };
const outcome = await mod.runBranch("4", { receipt: "rrrrrrrr-0000-4000-8000-000000000001", hostId: "page:1" });
await new Promise((r) => setTimeout(r, 10));
out.push({ outcome, stamped, posts: capPosts.length });
""")
    assert result["outcome"] == {"state": "queued", "prompt_id": "p"}
    assert result["stamped"] == "rrrrrrrr-0000-4000-8000-000000000001"
    assert result["posts"] == 0  # registered server-side at claim


def test_a_mounted_branch_request_flushes_first_and_reuses_one_id():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    url = (ROOT / "web" / "js" / "run_outputs_client.js").as_uri()
    script = f"""
const mod = await import({json.dumps(url)});
const order = [], bodies = [];
let answers = [];
const fetchImpl = async (u, init) => {{
    const body = JSON.parse(init.body);
    bodies.push(body);
    order.push("post");
    const answer = answers.shift() || {{ ok: true, state: "pending" }};
    return {{ ok: !!answer.ok, status: answer.ok ? 200 : 409, json: async () => answer }};
}};
const make = (flush) => mod.createRunRequestClient({{
    identity: () => ({{ projectId: "P", hostId: "h", sessionId: "tab" }}), apiURL: p => p, fetchImpl,
    flush, pollMs: 1, waitMs: 2000, mint: () => "id-" + bodies.length,
}});
const unsaved = await make(async () => false).runBranch("4");
answers = [{{ ok: true, state: "pending" }}, {{ ok: true, state: "claimed" }}, {{ ok: true, state: "queued", prompt_id: "p1", request_id: "x" }}];
const queued = await make(async () => {{ order.push("flush"); return true; }}).runBranch("4");
const ids = new Set(bodies.map(b => b.request_id));
answers = [{{ ok: false, code: "not_owner" }}];
const refused = await make(async () => true).runBranch("4");
answers = [{{ ok: true, state: "pending" }}, {{ ok: true, state: "refused", code: "prompt_outputs_failed_validation",
    problems: ["Check Scheduler", "Check Sampler"] }}];
const detailed = await make(async () => true).runBranch("4");
console.log("RESULT=" + JSON.stringify({{ unsaved, queued, ids: [...ids], order, refused, detailed,
    detailIds: bodies.slice(-2).map(b => b.request_id), first: bodies[0] }}));
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    out = json.loads(next(l for l in result.stdout.splitlines() if l.startswith("RESULT="))[len("RESULT="):])
    assert out["unsaved"] == {"state": "refused", "code": "controls_unsaved"}
    assert out["queued"] == {"state": "queued", "prompt_id": "p1"}
    assert out["order"][:4] == ["flush", "post", "post", "post"]
    assert out["ids"] == ["id-0"]  # the queued request posted three times under one id
    # Phase 1b.3: what the run needs, named at the post.
    assert out["first"] == {"host_id": "h", "session_id": "tab", "request_id": "id-0", "target": "4",
                            "needs": {"widget_rev": 0, "controls": []}}
    assert out["refused"] == {"state": "refused", "code": "not_owner"}
    assert out["detailed"] == {"state": "refused", "code": "prompt_outputs_failed_validation",
                               "problems": ["Check Scheduler", "Check Sampler"]}
    assert out["detailIds"] == ["id-4", "id-4"]


# -- Run Marks the Cutoff, Part 1.2: the seal and the stamp -------------------------------

FAKE_CUTOFF = """
const calls = [];
const sealOptions = [];
const fakeCutoff = (sealed) => ({
    seal: (options) => { calls.push("seal"); sealOptions.push(options); if (sealed instanceof Error) throw sealed; return sealed; },
    release: (id) => calls.push(`release:${id}`),
    posted: (id, pid) => calls.push(`posted:${id}:${pid}`),
});
"""


def test_the_stamp_marks_every_editor_and_says_whether_edits_are_pending():
    (result,) = _run(FAKE_CUTOFF + """
const data = { output: { "1": { class_type: "SonderEditor", inputs: {}, _meta: { title: "E" } },
    "2": { class_type: "SonderEditor", inputs: {} }, "3": { class_type: "KSampler", inputs: {} } } };
const frozen = JSON.stringify(data);
const pending = mod.sealRun(data, fakeCutoff({ submission: "s1", pending: true }));
const pooled = mod.sealRun(data, fakeCutoff({ submission: "s3", pending: false }));
const nothing = mod.sealRun(data, fakeCutoff({ submission: null, pending: false }));
const noEditor = { output: { "3": { class_type: "KSampler", inputs: {} } } };
const skipped = mod.sealRun(noEditor, fakeCutoff({ submission: "s2", pending: true }));
out.push({ untouched: JSON.stringify(data) === frozen, sent: pending.data.output, submission: pending.submission,
    pooled: pooled.data.output, pooledSubmission: pooled.submission,
    nothing: nothing.data.output, nothingSubmission: nothing.submission,
    noEditorSame: skipped.data === noEditor, calls, sealOptions });
""")
    assert result["untouched"] is True
    assert result["sent"]["1"]["_meta"] == {"title": "E", "sonder_cutoff": {"id": "s1", "p": 1}}
    assert result["sent"]["2"]["_meta"] == {"sonder_cutoff": {"id": "s1", "p": 1}}
    assert "_meta" not in result["sent"]["3"]
    assert result["submission"] == "s1"
    # Part 2.3: nothing pending still stamps every Editor, so each run reads a pin:
    # with the pool's id `{id, p: 0}` (reported after the post), without one `{p: 0}`.
    assert result["pooled"]["2"]["_meta"] == {"sonder_cutoff": {"id": "s3", "p": 0}}
    assert result["pooledSubmission"] == "s3"
    assert result["nothing"]["2"]["_meta"] == {"sonder_cutoff": {"p": 0}}
    assert result["nothingSubmission"] is None
    # R9: a prompt without an Editor never seals.
    assert result["noEditorSame"] is True
    assert result["calls"] == ["seal", "seal", "seal"]
    assert result["sealOptions"] == [{"withId": True}] * 3


def test_a_seal_that_fails_refuses_the_run_before_the_post():
    (result,) = _run(FAKE_CUTOFF + """
const posted = [];
const api = { apiURL: (p) => p, queuePrompt: (n, d) => { posted.push(d); return Promise.resolve({ prompt_id: "p" }); } };
mod.installRunRegistration({ api, app: { graph: root }, fetchImpl: () => Promise.resolve({ ok: true }),
    cutoff: () => fakeCutoff(new Error("Sonder could not record this run's pending edits (too many)")) });
const editorRun = { output: { "1": { class_type: "SonderEditor", inputs: {} } } };
let thrown = "", sync = false;
let returned;
try { returned = api.queuePrompt(0, editorRun, {}); } catch (_error) { sync = true; }
try { await returned; } catch (error) { thrown = error.message; }
const other = await api.queuePrompt(0, { output: { "3": { class_type: "KSampler", inputs: {} } } }, {});
out.push({ thrown, sync, posts: posted.length, other: other.prompt_id });
""")
    assert result["thrown"] == "Sonder could not record this run's pending edits (too many)"
    # A rejected promise, never a synchronous throw, like any refused post (audit L4).
    assert result["sync"] is False
    assert result["posts"] == 1  # only the run without an Editor was posted


def test_post_outcomes_release_a_refusal_and_report_an_accepted_or_lost_post():
    (result,) = _run(FAKE_CUTOFF + """
const answers = [Promise.resolve({ prompt_id: "pid" }),
    Promise.reject(Object.assign(new Error("bad"), { response: { error: { type: "prompt_outputs_failed" } } })),
    Promise.reject(new TypeError("Failed to fetch")),
    Promise.resolve({})];
let i = 0;
let n = 0;
const api = { apiURL: (p) => p, queuePrompt: () => answers[i++] };
mod.installRunRegistration({ api, app: { graph: root }, fetchImpl: () => Promise.resolve({ ok: true }),
    cutoff: () => fakeCutoff({ submission: `s${++n}`, pending: true }) });
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} } } };
for (let k = 0; k < 4; k += 1) await api.queuePrompt(0, data, {}).catch(() => {});
await new Promise((r) => setTimeout(r, 0));
const page = mod.reportPost({ release: () => calls.push("page-release"), posted: () => calls.push("page-posted") },
    "page.x", { state: "posted", promptId: "p" });
out.push(calls.filter((c) => c !== "seal"));
""")
    assert result == ["posted:s1:pid", "release:s2", "posted:s3:null", "posted:s4:null"]


def test_the_wrapper_stamps_what_it_is_given_on_either_side_of_rgthree():
    """rgthree's wrapper prunes `output` for a selected-outputs run. Outer, this
    wrapper stamps every Editor and rgthree keeps the stamps on what it keeps;
    inner, it stamps only what rgthree kept. Either way each posted Editor
    carries the stamp and the post is not delayed."""
    result = _run(FAKE_CUTOFF + """
const prune = (data) => ({ ...data, output: Object.fromEntries(Object.entries(data.output).filter(([k]) => k !== "2")) });
const build = (order) => {
    const posted = [];
    const api = { apiURL: (p) => p, queuePrompt: (n, d) => { posted.push(d); return Promise.resolve({ prompt_id: "p" }); } };
    const rgthree = () => { const inner = api.queuePrompt; api.queuePrompt = function (n, d, ...rest) { return inner.call(this, n, prune(d), ...rest); }; };
    const sonder = () => { delete api.__sonderRunRegistration; mod.installRunRegistration({ api, app: { graph: root },
        fetchImpl: () => Promise.resolve({ ok: true }), cutoff: () => fakeCutoff({ submission: "s1", pending: true }) }); };
    if (order === "sonder-inner") { sonder(); rgthree(); } else { rgthree(); sonder(); }
    return { api, posted };
};
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} }, "2": { class_type: "SonderEditor", inputs: {} } } };
for (const order of ["sonder-inner", "sonder-outer"]) {
    const { api, posted } = build(order);
    await api.queuePrompt(0, data, {});
    out.push({ order, keys: Object.keys(posted[0].output), stamp: posted[0].output["1"]._meta?.sonder_cutoff });
}
""")
    for row in result:
        assert row["keys"] == ["1"]
        # `h`: the canvas host the Editor runs on (Phase 1b.2).
        assert row["stamp"] == {"id": "s1", "p": 1, "h": "page:1"}


# -- Run cutoff Part 1.3: a call the Controls wait did not start --------------------------


def test_a_branch_call_the_controls_wait_refused_settles_its_intent_at_once():
    (result,) = _branch("""
const realTimeout = globalThis.setTimeout;
// Any 30 s branch wait would answer `unconfirmed` within 5 ms: the refusals must come first.
globalThis.setTimeout = (fn, ms) => realTimeout(fn, ms >= 30000 ? 5 : ms);
const outcomes = [];
for (const code of ["controls_unsaved", "controls_cancelled", "run_workflow_changed"]) {
    // What controls_run_wait.js does: onRefused(args, code), then resolve false.
    app.queuePrompt = async (...args) => { mod.refuseBranchIntent(args, code); return false; };
    outcomes.push(await mod.runBranch("4"));
}
// The object form of ComfyUI's third argument names the targets too.
app.queuePrompt = async (n, b) => { mod.refuseBranchIntent([n, b, { queueNodeIds: ["4"] }], "controls_unsaved"); return false; };
outcomes.push(await mod.runBranch("4"));
// Another call's refusal (a full Run, other targets) leaves the intent waiting.
app.queuePrompt = async () => { mod.refuseBranchIntent([0, 1, {}], "controls_unsaved"); mod.refuseBranchIntent([0, 1, ["8"]], "controls_unsaved"); return false; };
outcomes.push(await mod.runBranch("4"));
globalThis.setTimeout = realTimeout;
out.push({ outcomes, posts: capPosts.length });
""")
    assert result["outcomes"] == [
        {"state": "refused", "code": "controls_unsaved"},
        {"state": "refused", "code": "controls_cancelled"},
        {"state": "refused", "code": "run_workflow_changed"},
        {"state": "refused", "code": "controls_unsaved"},
        {"state": "unconfirmed"},
    ]
    assert result["posts"] == 0


def test_the_seal_has_no_barrier_hook_and_app_queue_prompt_is_left_to_the_controls_wait():
    source = (ROOT / "web" / "js" / "run_registration.js").read_text(encoding="utf-8")
    assert "barrierRefusal" not in source
    assert "app.queuePrompt = " not in source and "app.queuePrompt=" not in source


# -- Run cutoff Phase 1b.2: every Editor names its canvas host ----------------------------


def test_each_editor_is_stamped_with_its_host_and_nothing_pending_stamps_p_0():
    (pending, nothing) = _run(FAKE_CUTOFF + """
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} },
    "5:7": { class_type: "SonderEditor", inputs: {} }, "9": { class_type: "KSampler", inputs: {} } } };
const hostFor = mod.editorHostFor(root);
const a = mod.sealRun(data, fakeCutoff({ submission: "s1", pending: true }), hostFor);
const b = mod.sealRun(data, fakeCutoff({ submission: null, pending: false }), hostFor);
const stamps = (r) => Object.fromEntries(Object.entries(r.data.output).map(([k, n]) => [k, n._meta?.sonder_cutoff || null]));
out.push(stamps(a), [stamps(b), b.submission]);
""")
    assert pending == {"1": {"id": "s1", "p": 1, "h": "page:1"}, "5:7": {"id": "s1", "p": 1, "h": "page:7"},
                       "9": None}
    assert nothing == [{"1": {"p": 0, "h": "page:1"}, "5:7": {"p": 0, "h": "page:7"}, "9": None}, None]


def test_an_editor_with_no_host_and_nothing_pending_is_stamped_p_0():
    """Part 2.3: no Editor of a Sonder page's run is left unstamped (it reads a pin)."""
    (result,) = _run(FAKE_CUTOFF + """
const data = { output: { "1": { class_type: "SonderEditor", inputs: {} } } };
const r = mod.sealRun(data, fakeCutoff({ submission: null, pending: false }));
out.push({ same: r.data === data, meta: r.data.output["1"]._meta, untouched: !("_meta" in data.output["1"]) });
""")
    assert result == {"same": False, "meta": {"sonder_cutoff": {"p": 0}}, "untouched": True}


def test_the_host_needs_no_session_on_the_canvas():
    (result,) = _run("""
const bare = { _nodes: [{ id: 1, _sonderController: { _hostId: () => "page:1" } },
                        { id: 2, _sonderController: { _hostId: () => "page:2", _destroyed: true } }] };
const hostFor = mod.editorHostFor(bare);
out.push([hostFor("1"), hostFor("2"), hostFor("3")]);
""")
    assert result == ["page:1", "", ""]
