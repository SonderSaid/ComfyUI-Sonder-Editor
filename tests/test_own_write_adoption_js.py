"""Adoption on the real EditorWidget code (write pipeline Phase 2, G7-F01).

The reconcile, `_fetchScenes`, the own-write helpers and the gallery acknowledgement are
sliced from `editor_widget.js` into a harness, the way
`test_summary_refresh_coalescing_js.py` slices the controller, and run with the real
write ledger (`api_client.js`) and the real gate (`project_update_gate.js`). A write the
editor showed is adopted, a deferred one waits for the read that shows it, and every
`_fetchScenes` exit has the outcome the plan's read-exit table gives it.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WIDGET = ROOT / "web" / "js" / "editor_widget.js"


def _between(source, start, end):
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


def _methods():
    source = WIDGET.read_text(encoding="utf-8").replace("\r\n", "\n")
    return "\n".join([
        _between(source, "    _adoptOwnWrite(result) {", "    async _withTimelineMutationCommit("),
        _between(source, "    async _fetchScenes({", "    async _createScene("),
        _between(source, "    _reconcileActiveSceneFromMutation(result, {", "    _discardLastUndo("),
        _between(source, "    _acknowledgeGalleryAssets(fieldsById, reason, { requestId = \"\" } = {}) {",
                 "    _hostAssetRecord("),
        _between(source, "    _committedAssetFields(payload) {", "    async _bulkDeleteAssets("),
    ])


PRELUDE = """
const api = await import(API_URL);
const { createProjectUpdateGate } = await import(GATE_URL);
const { adoptWrite, deferWrite, readApplied, readEnded, getProjectVersion } = api;
const ownWriteRequestId = () => "";
const sessionDiagRecord = () => {};
const markProjectAssetMutation = () => {};
const globalApi = { apiURL: (path) => path };
let fetchPlan = [];
globalThis.fetch = async (url) => {
  const next = fetchPlan.shift();
  if (next === "throw") throw new TypeError("Failed to fetch");
  return next;
};
const response = (status, version, scenes) => ({
  ok: status === 200, status,
  headers: { get: (name) => name === "X-Sonder-Project-Modified-At" ? version
    : (name === "X-Sonder-Project-Id" ? "P" : "") },
  json: async () => ({ scenes }),
});
class Harness {
  constructor() {
    this._writeOwner = api.createWriteOwner("editor");
    this.projectDir = "C:/projects/P";
    this.activeSceneId = "s1";
    this.scenes = [];
    this.assets = { image: [{ asset_id: "a1", folder: "Shots", trashed_at: "" }] };
    this._pathToAsset = {};
    this.isDragging = false;
    this._timelineMutationDepth = 0;
    this._pendingMutations = 0;
    this._sceneFetchSeq = 0;
    this._sceneMutationInvalidationSeq = 0;
    this._sceneHistoryLifecycleOwner = null;
    this.deferred = [];
    this.applied = [];
    this.refuseScene = false;
    this.staleAccept = null;
    this.sceneLoad = [];
  }
  _projectDirName() { return "P"; }
  // Exit wait Phase 2: the opening window's hooks, recorded.
  _markScenesRead(dir) { this.sceneLoad.push(["read", dir]); }
  _noteSceneLoadReadFailed(dir) { this.sceneLoad.push(["failed", dir]); }
  _clearSceneHealRetry() {}
  _hasPendingProjectMutations() { return this._pendingMutations > 0; }
  // The prompt change detector (write pipeline Phase 3) is covered by
  // test_prompt_change_detector_js.py; inert here.
  _noteServerScene() { return []; }
  _shouldDeferSceneRefresh({ ignoreMutationGate = false, ignoreTimelineGate = false } = {}) {
    return !!(this.isDragging
      || (!ignoreMutationGate && !ignoreTimelineGate && this._timelineMutationDepth > 0)
      || (!ignoreMutationGate && this._hasPendingProjectMutations()));
  }
  _deferProjectBackedRefresh(keys) { this.deferred.push(keys); }
  _deferSceneRefresh() { this.deferred.push(["scenes"]); }
  _replaceSceneInList() {}
  _setActiveScene(scene) { if (this.refuseScene) return false; this.applied.push(scene.scene_id); return true; }
  _renderTimeline() {}
  _renderViewportFrame() {}
  _clearProjectNotFound() {}
  _showProjectNotFound() {}
  _markStaleReplayApplied() {}
  _governStaleVersionReplay() { return this.staleAccept; }
  _getWidgetValue() { return "s1"; }
  _referenceLibraryHandle = null;
METHODS
}
const ledger = api.getWriteLedger();
const converged = [];
const gateFor = (editor) => createProjectUpdateGate({
  projectId: () => "P", sameProject: api.sameProject, owners: () => [editor._writeOwner],
  ledger, converge: ({ modifiedAt }) => converged.push(modifiedAt), ownWaitMs: 400, windowMs: 20, maxWaitMs: 50 });
let n = 0;
const write = (editor, version, extra = {}) => {
  const requestId = `00000000-0000-4000-8000-${String(++n).padStart(12, "0")}`;
  ledger.mint(requestId, editor._writeOwner, "P");
  ledger.replied(requestId, { ok: true, version });
  return { requestId, payload: { scene: { scene_id: "s1" }, ...extra } };
};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const scenes = [{ scene_id: "s1" }];
"""


def _run(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = (f"const API_URL={json.dumps((ROOT / 'web/js/api_client.js').as_uri())};"
              f"const GATE_URL={json.dumps((ROOT / 'web/js/project_update_gate.js').as_uri())};"
              + PRELUDE.replace("METHODS", _methods()).replace("api.apiURL(", "globalApi.apiURL(")
              + body)
    completed = subprocess.run([node, "--input-type=module", "-e", script],
                               capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_a_busy_queue_defers_and_the_replayed_read_adopts_without_converging():
    result = _run("""
const editor = new Harness();
const gate = gateFor(editor);
editor._pendingMutations = 1;                 // another write queued behind this one
const result = write(editor, "v2");
gate.receive({ project_id: "P", modified_at: "v2", request_id: result.requestId });
const handled = editor._reconcileActiveSceneFromMutation(result);
const afterReconcile = ledger.get(result.requestId).state;
editor._pendingMutations = 0;
fetchPlan = [response(200, "v3", scenes)];   // the replayed read, newer still
await editor._fetchScenes({ ignoreMutationGate: true });
await sleep(600);
console.log(JSON.stringify({ handled, afterReconcile, state: ledger.get(result.requestId).state,
  deferred: editor.deferred, converged }));
""")
    assert result == {"handled": True, "afterReconcile": "deferred", "state": "adopted",
                      "deferred": [["scenes"]], "converged": []}


def test_a_drag_commit_through_a_refresh_scenes_false_site_waits_for_its_read():
    result = _run("""
const editor = new Harness();
const gate = gateFor(editor);
const result = write(editor, "v2");
editor.isDragging = true;                    // the next drag started before the answer
editor._reconcileActiveSceneFromMutation(result, { ignoreTimelineGate: true });
gate.receive({ project_id: "P", modified_at: "v2", request_id: result.requestId });
const during = ledger.get(result.requestId).state;
editor.isDragging = false;
fetchPlan = [response(200, "v2", scenes)];
await editor._fetchScenes({ ignoreMutationGate: true });
await sleep(600);
console.log(JSON.stringify({ during, state: ledger.get(result.requestId).state, converged }));
""")
    assert result == {"during": "deferred", "state": "adopted", "converged": []}


def test_an_applied_reconcile_adopts_and_another_scene_defers():
    result = _run("""
const editor = new Harness();
const applied = write(editor, "v2");
editor._reconcileActiveSceneFromMutation(applied);
const other = write(editor, "v3", { scene: { scene_id: "s2" } });
const handledOther = editor._reconcileActiveSceneFromMutation(other);
const refused = write(editor, "v4");
editor.refuseScene = true;
editor._reconcileActiveSceneFromMutation(refused);
console.log(JSON.stringify({ applied: ledger.get(applied.requestId).state,
  other: [handledOther, ledger.get(other.requestId).state], refused: ledger.get(refused.requestId).state }));
""")
    assert result == {"applied": "adopted", "other": [False, "deferred"], "refused": "deferred"}


@pytest.mark.parametrize("exit_kind, expected", [
    ("applied", "adopted"),
    ("superseded", "deferred"),          # keep waiting: the newer fetch applies
    ("mutation_moved", "deferred"),      # keep waiting: re-deferred and replayed
    ("drag_at_apply", "deferred"),       # keep waiting
    ("stale_accepted", "not_adopted"),   # the breaker applied an older version
    ("stale_retry", "deferred"),         # the breaker asked for another read
    ("refused_scene", "not_adopted"),
    ("not_found", "not_adopted"),
    ("network", "not_adopted"),
    ("server_error", "not_adopted"),
])
def test_every_fetch_scenes_exit_has_its_outcome(exit_kind, expected):
    result = _run("""
const editor = new Harness();
const result = write(editor, "v5");
deferWrite(result.requestId, ["scenes"]);
api.rememberProjectVersion("P", "v5");
const kind = EXIT;
if (kind === "applied") fetchPlan = [response(200, "v5", scenes)];
if (kind === "superseded") {
  let release; fetchPlan = [new Promise((r) => { release = r; })];
  const pending = editor._fetchScenes({ ignoreMutationGate: true });
  editor._sceneFetchSeq += 1;             // a newer fetch took the generation
  release(response(200, "v5", scenes)); await pending;
}
if (kind === "mutation_moved") {
  let release; fetchPlan = [new Promise((r) => { release = r; })];
  const pending = editor._fetchScenes({ ignoreMutationGate: true });
  editor._sceneMutationInvalidationSeq += 1;
  release(response(200, "v5", scenes)); await pending;
}
if (kind === "drag_at_apply") {
  let release; fetchPlan = [new Promise((r) => { release = r; })];
  const pending = editor._fetchScenes({ ignoreMutationGate: true });
  editor.isDragging = true;
  release(response(200, "v5", scenes)); await pending;
}
if (kind === "stale_accepted") { editor.staleAccept = true; fetchPlan = [response(200, "v4", scenes)]; }
if (kind === "stale_retry") { editor.staleAccept = false; fetchPlan = [response(200, "v4", scenes)]; }
if (kind === "refused_scene") { editor.refuseScene = true; fetchPlan = [response(200, "v5", scenes)]; }
if (kind === "not_found") fetchPlan = [response(404, "", [])];
if (kind === "network") fetchPlan = ["throw"];
if (kind === "server_error") fetchPlan = [response(500, "", [])];
if (fetchPlan.length) await editor._fetchScenes({ ignoreMutationGate: true });
console.log(JSON.stringify({ state: ledger.get(result.requestId).state, sceneLoad: editor.sceneLoad }));
""".replace("EXIT", json.dumps(exit_kind)))
    assert result["state"] == expected
    # Exit wait Phase 2: only the applied read ends the opening window; a server
    # error or no answer counts toward its retry; a 404 has its own screen.
    load = {"applied": [["read", "C:/projects/P"]], "network": [["failed", "C:/projects/P"]],
            "server_error": [["failed", "C:/projects/P"]], "not_found": []}
    if exit_kind in load:
        assert result["sceneLoad"] == load[exit_kind]


def test_the_gallery_acknowledges_from_the_replys_records_and_adopts():
    result = _run("""
const editor = new Harness();
const reply = { trashed: ["a1"], assets: [{ asset_id: "a1", folder: "", trashed_at: "2026-11-28T10:00:00",
  trash_previous_folder: "Shots", name: "a1.png" }] };
const { requestId } = write(editor, "v2");
const fields = editor._committedAssetFields(reply);
editor._acknowledgeGalleryAssets(fields, "asset_trash_complete", { requestId });
const older = editor._committedAssetFields({ trashed: ["a1"] });
console.log(JSON.stringify({ state: ledger.get(requestId).state, asset: editor.assets.image[0], older }));
""")
    assert result["state"] == "adopted"
    assert result["asset"] == {"asset_id": "a1", "folder": "", "trashed_at": "2026-11-28T10:00:00",
                               "trash_previous_folder": "Shots"}
    assert result["older"] is None   # an older server's answer: the host keeps its derived fields


def test_retiring_the_editor_settles_every_undecided_write():
    result = _run("""
const editor = new Harness();
const a = write(editor, "v2"), b = write(editor, "v3");
deferWrite(b.requestId, ["scenes"]);
api.retireWriteOwner(editor._writeOwner);
const late = `00000000-0000-4000-8000-999999999999`;
ledger.mint(late, editor._writeOwner, "P");   // a retry sent after Exit
console.log(JSON.stringify([ledger.get(a.requestId).state, ledger.get(b.requestId).state, ledger.get(late).state]));
""")
    assert result == ["not_adopted", "not_adopted", "not_adopted"]
