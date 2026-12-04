"""Direct coverage for the page-level project-version fetch patch."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    return subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_fetch_patch_stamps_latest_version_and_preserves_explicit_if_match():
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    script = f"""
const calls=[];
const nativeFetch=async (input,init={{}})=>{{
  calls.push({{url:String(input),ifMatch:new Headers(init.headers||{{}}).get("If-Match")||""}});
  return new Response(JSON.stringify({{ok:true}}),{{status:200,headers:{{
    "Content-Type":"application/json",
    "X-Sonder-Project-Id":"project",
    "X-Sonder-Project-Modified-At":"2026-08-29T12:00:00",
  }}}});
}};
globalThis.window={{fetch:nativeFetch}};
const mod=await import({json.dumps(module_url)});
mod.rememberProjectVersion("project","2026-08-29T11:00:00");
mod.installProjectVersionFetchPatch();
await window.fetch("http://x/sonder-editor/project/project/scenes",{{method:"PUT"}});
await window.fetch("http://x/sonder-editor/project/project/scenes",{{
  method:"PUT",headers:{{"If-Match":"snapshot-version"}},
}});
console.log(JSON.stringify({{calls,version:mod.getProjectVersion("project")}}));
"""

    result = json.loads(_run_node(script))

    assert result == {
        "calls": [
            {"url": "http://x/sonder-editor/project/project/scenes",
             "ifMatch": "2026-08-29T11:00:00"},
            {"url": "http://x/sonder-editor/project/project/scenes",
             "ifMatch": "snapshot-version"},
        ],
        "version": "2026-08-29T12:00:00",
    }


def test_remember_project_version_ignores_late_lower_get_response():
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    script = f"""
let release;
const delayed=new Promise((resolve)=>{{release=resolve;}});
globalThis.window={{fetch:async()=>{{
  await delayed;
  return new Response(JSON.stringify({{project_id:"project",
    modified_at:"2026-08-29T10:00:00"}}),{{status:200,headers:{{
      "Content-Type":"application/json",
      "X-Sonder-Project-Id":"project",
      "X-Sonder-Project-Modified-At":"2026-08-29T10:00:00",
  }}}});
}}}};
const mod=await import({json.dumps(module_url)});
mod.installProjectVersionFetchPatch();
const request=window.fetch("http://x/sonder-editor/project/project/scenes");
mod.rememberProjectVersion("project","2026-08-29T11:00:00");
release();
await request;
await Promise.resolve();
console.log(JSON.stringify({{version:mod.getProjectVersion("project")}}));
"""

    result = json.loads(_run_node(script))

    assert result == {"version": "2026-08-29T11:00:00"}


# -- write pipeline Phase 2: the write ledger (G7-F01) ---------------------------------

UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"


def test_every_physical_attempt_mints_a_uuid_keeps_its_owner_and_returns_the_answering_id():
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    script = f"""
const sent=[];
let n=0;
globalThis.window={{fetch:async(input,init={{}})=>{{
  n+=1;
  const id=new Headers(init.headers||{{}}).get("X-Sonder-Request-Id");
  sent.push(id);
  if(n===1) return new Response(JSON.stringify({{code:"project_version_conflict",
    actual_modified_at:"v2",expected_modified_at:"v1",project:{{project_id:"project",modified_at:"v2"}}}}),
    {{status:409,headers:{{"Content-Type":"application/json","X-Sonder-Project-Id":"project"}}}});
  return new Response(JSON.stringify({{ok:true}}),{{status:200,headers:{{
    "Content-Type":"application/json","X-Sonder-Project-Id":"project","X-Sonder-Project-Modified-At":"v3"}}}});
}}}};
globalThis.fetch=(...a)=>window.fetch(...a);
const mod=await import({json.dumps(module_url)});
mod.installProjectVersionFetchPatch();
const owner=mod.createWriteOwner("editor");
const result=await mod.postProjectJsonWithReconcile("http://x/sonder-editor/project/project/scenes/s/mutations",
  {{method:"POST",body:"{{}}"}},{{projectId:"project",owner}});
const ledger=mod.getWriteLedger();
const first=ledger.get(sent[0]), second=ledger.get(sent[1]);
mod.adoptWrite(result.requestId);
console.log(JSON.stringify({{sent, requestId:result.requestId, attempts:result.attempts,
  first:[first.ownerId===owner.id, first.state, first.projectId],
  second:[second.ownerId===owner.id, second.version, second.projectId, ledger.get(sent[1]).state]}}));
"""

    result = json.loads(_run_node(script))

    import re
    assert len(result["sent"]) == 2 and result["sent"][0] != result["sent"][1]
    assert all(re.fullmatch(UUID, value) for value in result["sent"])
    assert result["requestId"] == result["sent"][1]
    assert result["attempts"] == 2
    assert result["first"] == [True, "not_adopted", "project"]
    assert result["second"] == [True, "v3", "project", "adopted"]


def test_an_unowned_attempt_is_not_recorded_and_a_lost_reply_is_not_adopted():
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    script = f"""
let mode="network";
globalThis.window={{fetch:async()=>{{
  if(mode==="network") throw new TypeError("Failed to fetch");
  return new Response("proxy: reply lost",{{status:502}});
}}}};
globalThis.fetch=(...a)=>window.fetch(...a);
const mod=await import({json.dumps(module_url)});
mod.installProjectVersionFetchPatch();
const owner=mod.createWriteOwner("editor");
const ledger=mod.getWriteLedger();
const unowned=mod.withMutationRequestDiagnostics({{method:"POST"}});
const errors=[];
for (const m of ["network","502"]) {{
  mode=m;
  try {{ await mod.postProjectJsonWithReconcile("http://x/sonder-editor/project/project/x",{{method:"POST"}},
    {{projectId:"project",owner,retryOnConflict:false}}); }}
  catch(e) {{ errors.push([m, ledger.get(e.requestId)?.state || "missing"]); }}
}}
console.log(JSON.stringify({{unowned: ledger.get(mod.mutationRequestIdOf(unowned)), errors}}));
"""

    result = json.loads(_run_node(script))

    assert result["unowned"] is None
    assert result["errors"] == [["network", "not_adopted"], ["502", "not_adopted"]]


def test_a_body_that_breaks_after_a_200_is_not_adopted_and_carries_its_id():
    # The editor cannot show an answer it never read, so the commit converges
    # (write pipeline Phase 2; the ledger then refuses to call it adopted).
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    script = f"""
globalThis.window={{fetch:async()=>{{
  const body=new ReadableStream({{start(c){{c.error(new TypeError("network error"));}}}});
  return new Response(body,{{status:200,headers:{{"X-Sonder-Project-Id":"project",
    "X-Sonder-Project-Modified-At":"v2"}}}});
}}}};
globalThis.fetch=(...a)=>window.fetch(...a);
const mod=await import({json.dumps(module_url)});
mod.installProjectVersionFetchPatch();
const owner=mod.createWriteOwner("editor");
let caught=null;
try {{ await mod.postProjectJsonWithReconcile("http://x/sonder-editor/project/project/x",{{method:"POST"}},
  {{projectId:"project",owner,retryOnConflict:false}}); }} catch (e) {{ caught=e; }}
const entry=mod.getWriteLedger().get(caught?.requestId);
console.log(JSON.stringify({{threw:!!caught, state:entry?.state, version:entry?.version}}));
"""

    result = json.loads(_run_node(script))

    assert result == {"threw": True, "state": "not_adopted", "version": "v2"}


def test_a_conflict_on_the_callers_own_if_match_is_not_retried():
    """Write pipeline Phase 3. A retry re-sends the same init, so it would send the
    caller's stale `If-Match` again; the caller re-derives instead. Without one, the
    existing retry (the fetch patch restamps the healed version) still stands."""
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    script = f"""
const sent=[];
globalThis.window={{fetch:async(input,init={{}})=>{{
  sent.push(new Headers(init.headers||{{}}).get("If-Match")||"");
  if(sent.length%2===1) return new Response(JSON.stringify({{code:"project_version_conflict",
    actual_modified_at:"v2",expected_modified_at:"v1",project:{{project_id:"project",modified_at:"v2"}}}}),
    {{status:409,headers:{{"Content-Type":"application/json","X-Sonder-Project-Id":"project"}}}});
  return new Response(JSON.stringify({{ok:true}}),{{status:200,headers:{{
    "Content-Type":"application/json","X-Sonder-Project-Id":"project","X-Sonder-Project-Modified-At":"v3"}}}});
}}}};
globalThis.fetch=(...a)=>window.fetch(...a);
const mod=await import({json.dumps(module_url)});
mod.installProjectVersionFetchPatch();
mod.rememberProjectVersion("project","v1");
let explicit="";
try {{
  await mod.postProjectJsonWithReconcile("http://x/sonder-editor/project/project",
    {{method:"PUT",headers:{{"If-Match":"v1"}},body:"{{}}"}},{{projectId:"project",retryOnConflict:true,maxAttempts:2}});
}} catch(error) {{ explicit=error.code; }}
const explicitSent=sent.splice(0);
const stamped=await mod.postProjectJsonWithReconcile("http://x/sonder-editor/project/project",
  {{method:"PUT",body:"{{}}"}},{{projectId:"project",retryOnConflict:true,maxAttempts:2}});
console.log(JSON.stringify({{explicit,explicitSent,stampedSent:sent,attempts:stamped.attempts}}));
"""

    result = json.loads(_run_node(script))

    assert result["explicit"] == "project_version_conflict"
    assert result["explicitSent"] == ["v1"]
    # The first 409 moved the page to v2; the stamped write sends it, is refused, and retries.
    assert result["stampedSent"] == ["v2", "v2"]
    assert result["attempts"] == 2


# ---------------------------------------------------------------------------
# Rollback Phase 4a: `resolveLostReply`, `isUnknownWriteOutcome`,
# `projectErrorFromAnswer` and `recordReceiptCommit`.
# ---------------------------------------------------------------------------

def _hook_script(body):
    module_url = (ROOT / "web/js/api_client.js").as_uri()
    return f"""
let replies=[];
const sent=[];
globalThis.window={{fetch:async(input,init={{}})=>{{
  sent.push({{id:new Headers(init.headers||{{}}).get("X-Sonder-Request-Id"),
    ifMatch:new Headers(init.headers||{{}}).get("If-Match")||""}});
  const next=replies.shift();
  if(next==="network") throw new TypeError("Failed to fetch");
  return new Response(JSON.stringify(next.body),{{status:next.status,headers:{{
    "Content-Type":"application/json","X-Sonder-Project-Id":"project",
    ...(next.version?{{"X-Sonder-Project-Modified-At":next.version}}:{{}})}}}});
}}}};
globalThis.fetch=(...a)=>window.fetch(...a);
const mod=await import({json.dumps(module_url)});
mod.installProjectVersionFetchPatch();
const owner=mod.createWriteOwner("editor");
const url="http://x/sonder-editor/project/project/scenes/s/mutations";
{body}
"""


def test_a_lost_reply_resolved_from_its_receipt_returns_the_commit():
    script = _hook_script("""
replies=["network"];
const asked=[];
const result=await mod.postProjectJsonWithReconcile(url,{method:"POST",body:"{}"},{
  projectId:"project",owner,retryOnConflict:false,
  resolveLostReply:async(error)=>{ asked.push([error.requestId, "status" in error]);
    return {payload:{scene:{scene_id:"s"}}, version:"v5"}; }});
console.log(JSON.stringify({asked, sent:sent.map(s=>s.id), result:{
  payload:result.payload, requestId:result.requestId, version:result.version,
  fromReceipt:result.fromReceipt, attempts:result.attempts, response:result.response||null}}));
""")
    result = json.loads(_run_node(script))
    assert result["asked"] == [[result["sent"][0], False]]
    assert result["result"] == {"payload": {"scene": {"scene_id": "s"}},
                                "requestId": result["sent"][0], "version": "v5",
                                "fromReceipt": True, "attempts": 1, "response": None}


def test_a_stored_conflict_on_a_retryable_write_is_retried():
    script = _hook_script("""
replies=["network", {status:200, body:{ok:true}, version:"v4"}];
const result=await mod.postProjectJsonWithReconcile(url,{method:"POST",body:"{}"},{
  projectId:"project",owner,retryOnConflict:true,maxAttempts:2,
  resolveLostReply:async(error)=>{ throw mod.projectErrorFromAnswer(409,
    {code:"project_version_conflict",actual_modified_at:"v3",expected_modified_at:"v1",
     project:{project_id:"project",modified_at:"v3"}}, error.requestId, "project"); }});
console.log(JSON.stringify({attempts:result.attempts, ifMatch:sent.map(s=>s.ifMatch),
  version:mod.getProjectVersion("project"), fromReceipt:!!result.fromReceipt}));
""")
    result = json.loads(_run_node(script))
    # The stored conflict healed the map to v3, and the retry sent it.
    assert result == {"attempts": 2, "ifMatch": ["", "v3"], "version": "v4", "fromReceipt": False}


def test_a_stored_conflict_on_a_positional_write_heals_the_version_map():
    script = _hook_script("""
replies=["network"];
let caught=null;
try { await mod.postProjectJsonWithReconcile(url,{method:"POST",body:"{}"},{
  projectId:"project",owner,retryOnConflict:false,maxAttempts:1,
  resolveLostReply:async(error)=>{ throw mod.projectErrorFromAnswer(409,
    {code:"project_version_conflict",actual_modified_at:"v7",expected_modified_at:"v1",
     project:{project_id:"project",modified_at:"v7"}}, error.requestId, "project"); }}); }
catch(e) { caught=e; }
console.log(JSON.stringify({code:caught.code, status:caught.status, sent:sent.length,
  version:mod.getProjectVersion("project")}));
""")
    result = json.loads(_run_node(script))
    assert result == {"code": "project_version_conflict", "status": 409, "sent": 1,
                      "version": "v7"}


def test_which_failures_query_the_receipt():
    script = _hook_script("""
const cases=[
  ["network", "network"],
  ["500", {status:500, body:{error:"boom"}}],
  ["superseded", {status:409, body:{error:"x", code:"request_superseded"}}],
  ["busy", {status:503, body:{error:"busy", code:"project_busy"}}],
  ["refused", {status:404, body:{error:"gone", code:"item_not_found"}}],
  ["conflict", {status:409, body:{code:"project_version_conflict", actual_modified_at:"v2",
     expected_modified_at:"v1", project:{project_id:"project", modified_at:"v2"}}}],
];
const out={};
for (const [name, reply] of cases) {
  replies=[reply];
  let asked=false;
  try { await mod.postProjectJsonWithReconcile(url,{method:"POST",body:"{}"},{
    projectId:"project",owner,retryOnConflict:false,
    resolveLostReply:async(error)=>{ asked=true; throw error; }}); }
  catch(e) {}
  out[name]=asked;
}
out.helper=[mod.isUnknownWriteOutcome({}), mod.isUnknownWriteOutcome({status:502}),
  mod.isUnknownWriteOutcome({status:503,payload:{code:"project_busy"}}),
  mod.isUnknownWriteOutcome({status:409,payload:{code:"request_superseded"}}),
  mod.isUnknownWriteOutcome({status:409,payload:{code:"identity_mismatch"}}),
  mod.isUnknownWriteOutcome({status:400})];
console.log(JSON.stringify(out));
""")
    result = json.loads(_run_node(script))
    assert result == {"network": True, "500": True, "superseded": True, "busy": False,
                      "refused": False, "conflict": False,
                      "helper": [True, True, False, True, False, False]}


def test_without_a_hook_a_lost_reply_throws_unchanged():
    script = _hook_script("""
replies=["network"];
let caught=null;
try { await mod.postProjectJsonWithReconcile(url,{method:"POST",body:"{}"},{
  projectId:"project",owner,retryOnConflict:false}); } catch(e) { caught=e; }
console.log(JSON.stringify({message:caught.message, hasStatus:"status" in caught}));
""")
    result = json.loads(_run_node(script))
    assert result == {"message": "Failed to fetch", "hasStatus": False}


def test_record_receipt_commit_fills_the_ledger_certificate_and_map():
    script = _hook_script("""
replies=["network"];
let caught=null;
try { await mod.postProjectJsonWithReconcile(url,{method:"POST",body:"{}"},{
  projectId:"project",owner,retryOnConflict:false}); } catch(e) { caught=e; }
const ledger=mod.getWriteLedger();
const before=ledger.get(caught.requestId).state;
mod.rememberProjectVersion("project","v1");
mod.recordReceiptCommit(caught.requestId,"project",{version:"v2",certificate:{
  schema:1, project_id:"project", scene_id:"s", base_modified_at:"v1", modified_at:"v2",
  prompt:false, bridge:false}});
const entry=ledger.get(caught.requestId);
const afterState=entry.state, afterVersion=entry.version;
mod.adoptWrite(caught.requestId);
console.log(JSON.stringify({before, afterState, afterVersion, adopted:entry.state,
  version:mod.getProjectVersion("project"),
  certified:mod.certifiedUnchanged({projectId:"project",sceneId:"s",fromVersion:"v1",
    toVersion:"v2",dependency:"prompt"})}));
""")
    result = json.loads(_run_node(script))
    # The ledger keeps its settled state; the version is filled; adoption still wins.
    assert result == {"before": "not_adopted", "afterState": "not_adopted", "afterVersion": "v2",
                      "adopted": "adopted", "version": "v2", "certified": True}


def test_project_error_from_answer_reads_like_an_answer():
    script = _hook_script("""
const conflict=mod.projectErrorFromAnswer(409,{code:"project_version_conflict",
  actual_modified_at:"v9",expected_modified_at:"v1",project:{project_id:"project",modified_at:"v9"}},
  "rid","project");
const refused=mod.projectErrorFromAnswer(404,{error:"Clip not found",code:"item_not_found"},"rid","project");
console.log(JSON.stringify({c:[conflict.status,conflict.code,conflict.actualModifiedAt,conflict.requestId,
  conflict.project.modified_at], r:[refused.status,refused.message,refused.payload.code],
  version:mod.getProjectVersion("project")}));
""")
    result = json.loads(_run_node(script))
    assert result == {"c": [409, "project_version_conflict", "v9", "rid", "v9"],
                      "r": [404, "Clip not found", "item_not_found"], "version": "v9"}
