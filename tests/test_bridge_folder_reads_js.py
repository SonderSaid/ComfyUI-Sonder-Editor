"""The Save Bridge pickers share one folders read per project.

Every graph load used to send one `assets/folders` request per bridge and
trigger (42 for six bridges), each a full project load under the project lock.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "web" / "js" / "bridge_folder_reads.js").as_uri()
API_CLIENT = (ROOT / "web" / "js" / "api_client.js").as_uri()
EXTENSION = ROOT / "web" / "js" / "extension.js"


def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout)


def _between(source, start, end):
    start_index = source.index(start)
    return source[start_index:source.index(end, start_index)]


HARNESS = f"""
const {{ createBridgeFolderReads }} = await import({json.dumps(MODULE)});
const sent = [];
const versions = {{}};
let clock = 0;
const read = createBridgeFolderReads({{
    fetchFolders: (projectId) => new Promise((resolve, reject) => sent.push({{ projectId, resolve, reject }})),
    getVersion: (projectId) => versions[projectId] || "",
    now: () => clock,
    reuseMs: 5000,
}});
const answer = (index, folders, version) => sent[index].resolve({{ folders, version }});
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
"""


def test_one_read_is_in_flight_per_project_and_repeats_reuse_it():
    result = _run_node(HARNESS + """
const first = Array.from({ length: 6 }, () => read("a"));
const other = read("b");
const duringFlight = sent.map((request) => request.projectId);
// The page learns the version while the request is out (the Editor card's own
// reads); the answer carries it, so nothing more is asked.
versions.a = "2026-01-01T00:00:01";
const late = read("a");
answer(0, ["Shots"], "2026-01-01T00:00:01");
answer(1, [], "2026-01-01T00:00:00");
const values = await Promise.all([...first, late, other]);
await settle();
clock = 4999;
const withinWindow = await read("a");
const afterRepeat = sent.length;
const none = await read("");
console.log(JSON.stringify({ duringFlight, values, withinWindow, afterRepeat, none, total: sent.length }));
""")
    assert result == {
        "duringFlight": ["a", "b"],
        "values": [["Shots"]] * 7 + [[]],
        "withinWindow": ["Shots"],
        "afterRepeat": 2,
        "none": [],
        "total": 2,
    }


def test_a_newer_project_version_or_an_old_answer_reads_again():
    result = _run_node(HARNESS + """
versions.a = "2026-01-01T00:00:01";
const first = read("a");
answer(0, ["Old"], "2026-01-01T00:00:01");
await first;
await settle();
// A folder change this page made: the held answer is for an older version.
versions.a = "2026-01-01T00:00:02";
const changed = read("a");
const afterChange = sent.length;
// A second change while that read is out: no second request until it returns.
versions.a = "2026-01-01T00:00:03";
const waiting = [read("a"), read("a")];
const whileOut = sent.length;
answer(1, ["Middle"], "2026-01-01T00:00:02");
const changedValue = await changed;
await settle();
const afterFirstReturns = sent.length;
answer(2, ["New"], "2026-01-01T00:00:03");
const waitingValues = await Promise.all(waiting);
await settle();
const held = await read("a");
// A change nobody announced is covered by the time bound.
clock = 5000;
read("a");
console.log(JSON.stringify({ afterChange, whileOut, changedValue, afterFirstReturns, waitingValues, held, total: sent.length }));
""")
    assert result == {
        "afterChange": 2,
        "whileOut": 2,
        "changedValue": ["Middle"],
        "afterFirstReturns": 3,
        "waitingValues": [["New"], ["New"]],
        "held": ["New"],
        "total": 4,
    }


def test_a_failed_read_is_not_held():
    result = _run_node(HARNESS + """
const both = [read("a"), read("a")];
sent[0].reject(new Error("offline"));
const failures = (await Promise.allSettled(both)).map((outcome) => outcome.status);
const retry = read("a");
answer(1, ["Back"], "v1");
const value = await retry;
// A fetch that throws instead of rejecting fails the same way.
const throwing = createBridgeFolderReads({ fetchFolders: () => { throw new Error("no"); } });
const thrown = [];
await throwing("a").catch((error) => thrown.push(error.message));
await throwing("a").catch((error) => thrown.push(error.message));
console.log(JSON.stringify({ failures, value, thrown, total: sent.length }));
""")
    assert result == {
        "failures": ["rejected", "rejected"],
        "value": ["Back"],
        "thrown": ["no", "no"],
        "total": 2,
    }


def test_a_folder_write_from_this_page_ends_reuse_through_the_page_version_map():
    """The real version map, filled by the real fetch patch from a route reply.

    The pickers ask by folder name; the reply names the project's own id.
    """
    result = _run_node(f"""
let version = "2026-01-01T00:00:01";
const reply = (payload) => new Response(JSON.stringify(payload), {{ headers: {{
    "X-Sonder-Project-Id": "uuid-1", "X-Sonder-Project-Modified-At": payload.modified_at }} }});
let reads = 0;
globalThis.window = {{ fetch: async (url, init = {{}}) => {{
    if (init.method === "POST") version = "2026-01-01T00:00:02";
    else reads += 1;
    return reply({{ project_id: "uuid-1", modified_at: version, folders: [version] }});
}} }};
const api = await import({json.dumps(API_CLIENT)});
const {{ createBridgeFolderReads }} = await import({json.dumps(MODULE)});
api.installProjectVersionFetchPatch();
const url = "/sonder-editor/project/My%20Folder/assets/folders";
const read = createBridgeFolderReads({{
    fetchFolders: async () => {{
        const data = await (await window.fetch(url)).json();
        return {{ folders: data.folders, version: data.modified_at }};
    }},
    getVersion: api.getProjectVersion,
}});
const first = await read("My Folder");
await read("My Folder");
const readsBeforeWrite = reads;
await window.fetch(url, {{ method: "POST", body: "{{}}" }});
const after = await read("My Folder");
console.log(JSON.stringify({{ first, readsBeforeWrite, after, reads }}));
""")
    assert result == {
        "first": ["2026-01-01T00:00:01"],
        "readsBeforeWrite": 1,
        "after": ["2026-01-01T00:00:02"],
        "reads": 2,
    }


def test_a_graph_load_asks_once_per_bridge_and_connection_changes_wait_for_it():
    source = EXTENSION.read_text(encoding="utf-8")
    normalization = _between(source, "function normalizeFolderValue", "function projectIdFromProjectValue")
    picker = _between(source, "function buildBridgeFolderOptions", "const pendingBridgeEditorNodeIds")
    observer = (ROOT / "web" / "js" / "widget_value_observer.js").as_uri()
    result = _run_node(f"""
const {{ observeWidgetValue }} = await import({json.dumps(observer)});
const {{ createBridgeFolderReads }} = await import({json.dumps(MODULE)});
{normalization}
const THEME = {{}}, FONT = {{}};
const chromeInputCss = () => "";
const setWidgetHidden = () => false, commitWidgetVisibility = () => {{}};
function style(el) {{ return el; }}
const app = {{ configuringGraph: false, graph: {{ setDirtyCanvas() {{}} }} }};
function getSaveBridgeProjectId(node) {{ return node.linked ? "project-1" : ""; }}
const requests = [];
const listProjectAssetFolders = createBridgeFolderReads({{
    fetchFolders: async (projectId) => {{ requests.push(projectId); return {{ folders: ["Shots"], version: "v1" }}; }},
}});
class Element {{
  constructor() {{ this.value = ""; this.children = []; }}
  append(...c) {{ this.children.push(...c); }}
  appendChild(c) {{ this.children.push(c); }}
  setAttribute() {{}}
  set innerHTML(v) {{ this.children = []; }}
  addEventListener() {{}}
}}
const document = {{ createElement: () => new Element() }};
{picker}
const makeNode = () => ({{ linked: false, addDOMWidget() {{ return {{}}; }},
  widgets: [{{ name: "target_folder", value: "", options: {{}} }}] }});
const tick = () => new Promise((resolve) => setTimeout(resolve, 5));
const nodes = Array.from({{ length: 6 }}, makeNode);
nodes.forEach(installBridgeFolderPicker);
app.configuringGraph = true;
for (const node of nodes) {{
    node.linked = true;
    for (let i = 0; i < 6; i += 1) node.onConnectionsChange();
    node.onConfigure();
}}
const duringConfigure = requests.length;
app.configuringGraph = false;
await tick();
const afterLoad = requests.length;
const choices = nodes.map((node) => node.widgets[0].options.values);
// A link made by hand still syncs, from the held answer.
nodes[0].onConnectionsChange();
await tick();
console.log(JSON.stringify({{ duringConfigure, afterLoad, choices, afterLink: requests.length }}));
""")
    assert result == {
        "duringConfigure": 0,
        "afterLoad": 1,
        "choices": [["", "Shots"]] * 6,
        "afterLink": 1,
    }
