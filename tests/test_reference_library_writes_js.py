"""Reference Library writes and the timeline, on the real host paths.

Harness contract: the Reference Lane Setup harness
(``test_reference_panel_item_writes_js.py``) -- a real ``EditorWidget``, the
shipped queue, ``_runVersionedProjectMutation``, ``_fetchScenes`` and
``_setActiveScene`` -- with a route child that also runs Library batches and
asset permanent deletes on the same project it runs scene batches on:

* ``POST /references/mutations`` runs the real
  ``routes._apply_reference_mutation_operations`` and answers with its payload,
  so a delete's staged-item cascade and its per-scene report are the route's;
* ``GET /references`` answers ``routes._references_payload``;
* ``POST /assets/permanent``, ``/assets/bulk-permanent-delete`` and
  ``/assets/empty-trash`` run the real
  ``routes._remove_reference_members_for_assets`` and remove the assets, and
  answer in each handler's shape. The handler's usage check, staging and
  media moves are the asset route's business and are not modelled here.

A test may script the next Library answer as a refusal, a lost answer (the
route commits, the client hears nothing) or an older server's answer (the
route commits and the report is stripped), and may hold a Library write.
"""

import json
import re
import shutil
import subprocess
import sys

import pytest

from server.timeline_state import (
    Asset, LaneConfig, ReferenceEntity, ReferenceItem, ReferenceLaneRecipe,
    ReferenceMember, Scene, TimelineProject,
)
from test_reference_panel_item_writes_js import ROOT, _HARNESS, fixture_project


_ROUTE_CHILD = r"""
import copy, json, sys
sys.path.insert(0, sys.argv[1])
from server import routes
from server.timeline_state import TimelineProject
with open(sys.argv[2], encoding="utf-8") as handle:
    project = TimelineProject.from_dict(json.load(handle))
print("@@ready", flush=True)

def answer(body):
    print("@@" + json.dumps(body, default=str, sort_keys=True), flush=True)

def reload(candidate):
    return TimelineProject.from_dict(json.loads(json.dumps(candidate.to_dict(), default=str)))

for line in sys.stdin:
    request = json.loads(line)
    if request.get("read"):
        answer({"ok": True, "scene": project.get_scene(request["sceneId"]).to_dict()})
        continue
    if request.get("referencesRead"):
        answer({"ok": True, "payload": routes._references_payload(project)})
        continue
    candidate = copy.deepcopy(project)
    try:
        if "references" in request:
            payload = routes._apply_reference_mutation_operations(candidate, request["references"])
        elif "assetDelete" in request:
            kind = request["assetDelete"]
            if kind == "empty-trash":
                asset_ids = [asset.asset_id for asset in candidate.assets if asset.trashed_at]
            else:
                asset_ids = list(request["assetIds"])
            cleanup = routes._remove_reference_members_for_assets(candidate, set(asset_ids))
            for asset_id in asset_ids:
                candidate.remove_asset(asset_id)
            if kind == "single":
                payload = {"deleted": True, "asset_id": asset_ids[0], "usages_orphaned": 0, **cleanup}
            elif kind == "bulk":
                payload = {"deleted": asset_ids, "usages_orphaned": 0, **cleanup}
            else:
                payload = {"deleted": asset_ids, "emptied": len(asset_ids), **cleanup}
        else:
            _committed, payload = routes._apply_scene_mutation_batch(
                candidate, request["sceneId"], request["operations"])
    except routes.ProjectMutationRequestError as exc:
        answer({"ok": False, "status": exc.status, "code": exc.code, "message": exc.message,
                "conflict": exc.details})
        continue
    except Exception as exc:  # the route would answer 500; keep the child alive
        answer({"ok": False, "status": 500, "code": "server_error", "message": repr(exc)})
        continue
    project = reload(candidate)
    answer({"ok": True, "payload": payload})
"""


# Routes the Library and asset endpoints to the child, and everything else to
# the Lane Setup harness's own stand-in.
_LIBRARY = r"""
w._referenceFetchSeq = 0;
w._referenceMutationSeq = 0;
w._referenceOverlays = [];
w._referenceOverlaySeq = 0;
w._fetchAssets = async () => null;
w._fetchRenderQueue = async () => null;
// The Library as the route holds it: a load renumbers member order.
w._references = (await ask({ referencesRead: true })).payload.references;
const libraryScripted = [];
const librarySent = [];
const sceneFetch = globalThis.fetch;
globalThis.fetch = async (url, init = {}) => {
  const path = String(url).split('?')[0];
  const method = String(init.method || 'GET').toUpperCase();
  if (method === 'POST' && /\/references\/mutations$/.test(path)) {
    const operations = JSON.parse(init.body).operations;
    librarySent.push(structuredClone(operations));
    if (holdNext > 0) { holdNext -= 1; await new Promise((resolve, reject) => held.push({resolve, reject})); }
    const script = libraryScripted.shift();
    if (script?.kind === 'refuse') return json(script.status, { error: script.code, code: script.code });
    // No answer, and nothing committed: the request never reached the route.
    if (script?.kind === 'lost-before') throw new TypeError('Failed to fetch');
    const reply = await ask({ references: operations });
    if (script?.kind === 'lost') throw new TypeError('Failed to fetch');
    // The route's `_mutation_json_error`: `conflict` only when the refusal has details.
    if (!reply.ok) return json(reply.status, { error: reply.message, code: reply.code,
      ...(reply.conflict ? { conflict: reply.conflict } : {}) });
    if (script?.kind === 'old-server') {
      for (const result of reply.payload.results) delete result.cascade;
    }
    return json(200, reply.payload);
  }
  if (method === 'GET' && /\/references$/.test(path)) {
    return json(200, (await ask({ referencesRead: true })).payload);
  }
  const assetDelete = /\/assets\/(permanent|bulk-permanent-delete|empty-trash)$/.exec(path);
  if (method === 'POST' && assetDelete) {
    const body = init.body ? JSON.parse(init.body) : {};
    const kind = { 'permanent': 'single', 'bulk-permanent-delete': 'bulk', 'empty-trash': 'empty-trash' }[assetDelete[1]];
    const reply = await ask({ assetDelete: kind, assetIds: body.asset_ids || (body.asset_id ? [body.asset_id] : []) });
    return reply.ok ? json(200, reply.payload) : json(reply.status, { error: reply.message, code: reply.code });
  }
  return sceneFetch(url, init);
};
const libraryRefuseNext = (code, status = 409) => libraryScripted.push({ kind: 'refuse', code, status });
const libraryLostNext = () => libraryScripted.push({ kind: 'lost' });
const oldServerNext = () => libraryScripted.push({ kind: 'old-server' });
const libraryMember = (id) => structuredClone(w._references.flatMap((ref) => ref.members)
  .find((member) => member.member_id === id));
// A Library delete confirms what its cascade removes, counted as the Library
// counts it: from the scenes and Subject units the editor holds (write pipeline 1b).
const geometry = await import(__GEOMETRY__);
const usagesFor = (memberIds, entityIds = []) => geometry.plannedReferenceDeleteUsages(
  w._referenceLibraryData().scenes, w._referenceLibraryData().semanticUnits, memberIds, entityIds);
const memberDeleteExpected = (id) => ({ ...libraryMember(id), usages: usagesFor([id]) });
const removeMember = (id) => w._mutateReferences([{ type: 'delete_member', reference_id: 'entity-1',
  member_id: id, expected: memberDeleteExpected(id) }], 'remove Library member').catch((error) => error);
const rows = (scene = w.activeScene) => Object.fromEntries((scene.reference_items || [])
  .map((row) => [row.reference_item_id, row.members.map((member) => member.member_id)]));
const serverRows = async (sceneId = 'scene') => rows((await ask({ read: true, sceneId })).scene);
const serverLibrary = async () => (await ask({ referencesRead: true })).payload.references;
"""


def run_library(body, tmp_path, project=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the Reference Library writes harness")
    project = project or fixture_project()
    project_file = tmp_path / "project.json"
    project_file.write_text(json.dumps(project.to_dict()), encoding="utf-8")
    scenes = [scene.to_dict() for scene in project.scenes]
    assets = {}
    for asset in project.assets:
        assets.setdefault(asset.asset_type, []).append(asset.to_dict())
    fixture = {"scenes": scenes, "sceneIds": [scene["scene_id"] for scene in scenes],
               "assets": assets,
               "references": [reference.to_dict() for reference in project.references]}
    script = (_HARNESS
              .replace("__PYTHON__", json.dumps(sys.executable))
              .replace("__CHILD__", json.dumps(_ROUTE_CHILD))
              .replace("__ROOT__", json.dumps(str(ROOT)))
              .replace("__PROJECT_FILE__", json.dumps(str(project_file)))
              .replace("__WIDGET__", json.dumps((ROOT / "web/js/editor_widget.js").as_uri()))
              .replace("__QUEUE__", json.dumps((ROOT / "web/js/project_mutation_queue.js").as_uri()))
              .replace("__PANEL__", json.dumps((ROOT / "web/js/editor_reference_panel.js").as_uri()))
              .replace("__NOTES__", json.dumps((ROOT / "web/js/editor_notifications.js").as_uri()))
              .replace("__FIXTURE__", json.dumps(fixture, sort_keys=True))
              .replace("__BODY__", _LIBRARY.replace(
                  "__GEOMETRY__", json.dumps((ROOT / "web/js/scene_reference_geometry.js").as_uri()))
                  + body))
    completed = subprocess.run([node, "--input-type=module"], input=script,
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=120)
    assert completed.returncode == 0, completed.stderr or completed.stdout
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _staged_elsewhere_project():
    """The Lane Setup fixture plus a second scene staging member-c alone."""
    project = fixture_project()
    project.scenes.append(Scene(
        scene_id="scene-b", duration_frames=100, reference_lane_count=1,
        reference_lane_configs=[LaneConfig()],
        reference_lane_recipes=[ReferenceLaneRecipe(lane_id="lane-b", media_kind="image")],
        reference_items=[ReferenceItem(reference_item_id="far", lane_index=0, start_frame=0,
                                       end_frame=20, members=[
                                           {"entity_id": "entity-1", "member_id": "member-c"}])]))
    return project


# The fixture's scene: item-1 stages members a and b, item-2 member c alone,
# item-4 the audio member s.
FIXTURE_ROWS = {"item-1": ["member-a", "member-b"], "item-2": ["member-c"], "item-4": ["member-s"]}


def test_removing_the_only_member_of_a_staged_item_takes_its_bar_off_the_timeline(tmp_path):
    result = run_library("""
    await removeMember('member-c');
    await settle();
    return { local: rows(), server: await serverRows(), gets: gets.length,
      mismatches: diag('reference_cascade_heal').length };
    """, tmp_path)
    expected = {key: value for key, value in FIXTURE_ROWS.items() if key != "item-2"}
    assert result == {"local": expected, "server": expected, "gets": 0, "mismatches": 0}


def test_a_thinned_item_keeps_its_other_member_and_its_next_panel_edit_lands(tmp_path):
    result = run_library("""
    const before = w.activeScene.reference_items.find((row) => row.reference_item_id === 'item-1');
    const beforeMembers = before.members;
    await removeMember('member-a');
    await settle();
    const thinned = { members: rows()['item-1'], sameRow: before === item('item-1'),
      newArray: item('item-1').members !== beforeMembers };
    const outcome = await w._writeReferenceItemFromPanel('item-1', { strength: 0.5 }, 'change reference strength');
    await settle();
    const stored = (await ask({ read: true, sceneId: 'scene' })).scene.reference_items
      .find((row) => row.reference_item_id === 'item-1');
    return { thinned, outcome, stored: stored.strength, storedMembers: stored.members.map((m) => m.member_id),
      gets: gets.length, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["thinned"] == {"members": ["member-b"], "sameRow": True, "newArray": True}
    assert result["outcome"] == "ok"
    assert result["stored"] == 0.5 and result["storedMembers"] == ["member-b"]
    assert result["gets"] == 0 and result["toasts"] == []


def test_a_delete_reaches_the_scene_the_author_is_not_looking_at(tmp_path):
    result = run_library("""
    const far = w.scenes.find((scene) => scene.scene_id === 'scene-b');
    await removeMember('member-c');
    await settle();
    return { far: rows(far), farServer: await serverRows('scene-b'), active: rows(), gets: gets.length,
      mismatches: diag('reference_cascade_heal').length };
    """, tmp_path, project=_staged_elsewhere_project())
    assert result["far"] == result["farServer"] == {}
    assert "item-2" not in result["active"]
    assert result["gets"] == 0 and result["mismatches"] == 0


def test_an_older_server_without_the_report_is_healed_by_one_gated_scenes_read(tmp_path):
    result = run_library("""
    oldServerNext();
    const pending = removeMember('member-c');
    const readsWhileQueued = gets.length;
    await pending;
    await settle(12);
    return { readsWhileQueued, gets: gets.length, local: rows(),
      reasons: diag('reference_cascade_heal').map((event) => event.reason ?? event.data?.reason) };
    """, tmp_path)
    assert result["readsWhileQueued"] == 0
    assert result["gets"] == 1
    assert "item-2" not in result["local"]
    assert result["reasons"] == ["no_report"]


def test_a_delete_that_settles_during_a_drag_touches_nothing_until_the_drag_ends(tmp_path):
    result = run_library("""
    w.isDragging = true;
    await removeMember('member-c');
    await settle(12);
    const during = { local: rows(), gets: gets.length };
    w.isDragging = false;
    w._replayDeferredProjectBackedRefresh();
    await settle(12);
    return { during, after: rows(), gets: gets.length,
      reasons: diag('reference_cascade_heal').map((event) => event.reason ?? event.data?.reason) };
    """, tmp_path)
    assert result["during"] == {"local": FIXTURE_ROWS, "gets": 0}
    assert "item-2" not in result["after"] and result["gets"] == 1
    assert result["reasons"] == ["gesture_active"]


def test_a_panel_edit_queued_before_the_delete_and_refused_rolls_back_onto_the_thinned_row(tmp_path):
    """The panel write settles first (the queue is serial) and rolls its field
    back; the delete then thins the row. Nothing needs a read."""
    result = run_library("""
    hold(1);
    refuseNext('identity_mismatch');
    const editing = w._writeReferenceItemFromPanel('item-1', { strength: 0.5 }, 'change reference strength');
    const removing = removeMember('member-a');
    await release();
    await editing; await removing;
    await settle(12);
    const row = item('item-1');
    return { members: rows()['item-1'], strength: row.strength, server: await serverRows(), gets: gets.length };
    """, tmp_path)
    assert result["members"] == ["member-b"] and result["strength"] == 1
    assert result["server"]["item-1"] == ["member-b"]
    assert result["gets"] == 0


def test_a_member_edit_painted_behind_a_delete_that_thins_its_row_converges_on_the_server(tmp_path):
    """The delete runs first and replaces the row's members; the member write
    behind it names the removed member and is refused, and its rollback sees
    that the members are no longer its paint, so it defers to a read."""
    result = run_library("""
    hold(1);
    const removing = removeMember('member-a');
    const moving = w._editReferenceItemMembersFromPanel('item-1',
      { kind: 'move', memberId: 'member-b', direction: -1 }, 'reorder reference members');
    await release();
    await removing; await moving;
    await settle(16);
    return { local: rows(), server: await serverRows() };
    """, tmp_path)
    assert result["local"] == result["server"]
    assert result["server"]["item-1"] == ["member-b"]


def test_a_permanent_asset_delete_of_a_staged_members_asset_reaches_the_timeline(tmp_path):
    result = run_library("""
    const outcome = await w._permanentDeleteAssetWithinGesture(null, 'asset-c', true);
    await settle();
    return { status: outcome.status, local: rows(), server: await serverRows(), gets: gets.length,
      mismatches: diag('reference_cascade_heal').length };
    """, tmp_path)
    expected = {key: value for key, value in FIXTURE_ROWS.items() if key != "item-2"}
    assert result == {"status": "deleted", "local": expected, "server": expected, "gets": 0,
                      "mismatches": 0}


def test_two_objects_for_one_scene_are_both_painted_and_checked_once(tmp_path):
    """After a refused scene switch the active scene can be a second object for
    a scene the list also holds."""
    result = run_library("""
    w.activeScene = structuredClone(w.scenes[0]);
    const listed = w.scenes[0];
    await removeMember('member-c');
    await settle();
    return { active: rows(), listed: rows(listed), gets: gets.length,
      mismatches: diag('reference_cascade_heal').length };
    """, tmp_path)
    expected = {key: value for key, value in FIXTURE_ROWS.items() if key != "item-2"}
    assert result == {"active": expected, "listed": expected, "gets": 0, "mismatches": 0}


def test_a_refused_delete_changes_nothing_on_the_timeline(tmp_path):
    result = run_library("""
    libraryRefuseNext('identity_mismatch');
    const outcome = await removeMember('member-c');
    await settle();
    return { refused: outcome?.payload?.code ?? null, local: rows(), gets: gets.length };
    """, tmp_path)
    assert result == {"refused": "identity_mismatch", "local": FIXTURE_ROWS, "gets": 0}


def test_a_delete_whose_answer_was_lost_is_healed_by_a_scenes_read(tmp_path):
    result = run_library("""
    libraryLostNext();
    await removeMember('member-c');
    await settle(16);
    return { local: rows(), server: await serverRows(), gets: gets.length,
      reasons: diag('reference_cascade_heal').map((event) => event.reason ?? event.data?.reason) };
    """, tmp_path)
    assert result["local"] == result["server"]
    assert "item-2" not in result["server"]
    assert result["gets"] == 1 and result["reasons"] == ["unconfirmed"]


def test_bulk_delete_and_empty_trash_reach_the_timeline_too(tmp_path):
    project = fixture_project()
    project.get_asset("asset-c").trashed_at = "2026-09-30T00:00:00"
    result = run_library("""
    const bulk = await w._bulkPermanentDeleteAssetsWithinGesture(null, ['asset-s'], true);
    await settle();
    const afterBulk = rows();
    const emptied = await w._emptyTrashWithinGesture(null);
    await settle();
    return { statuses: [bulk.status, emptied.status], afterBulk, local: rows(), server: await serverRows(),
      gets: gets.length, heals: diag('reference_cascade_heal').length };
    """, tmp_path, project=project)
    assert result["statuses"] == ["deleted", "deleted"]
    assert result["afterBulk"] == {"item-1": ["member-a", "member-b"], "item-2": ["member-c"]}
    assert result["local"] == result["server"] == {"item-1": ["member-a", "member-b"]}
    assert result["gets"] == 0 and result["heals"] == 0


def test_a_scenes_read_served_before_an_asset_delete_cannot_put_its_bars_back(tmp_path):
    """The asset routes run outside the mutation queue, so the adoption
    invalidates a scenes read already in flight; it replays after instead."""
    result = run_library("""
    const inner = globalThis.fetch;
    let gateOpen = null;
    globalThis.fetch = async (url, init = {}) => {
      const path = String(url).split('?')[0];
      if (String(init.method || 'GET').toUpperCase() === 'GET' && /\\/scenes$/.test(path) && !gateOpen) {
        const response = await inner(url, init);   // served now, before the delete
        await new Promise((resolve) => { gateOpen = resolve; });
        return response;                            // delivered after it
      }
      return inner(url, init);
    };
    const reading = w._fetchScenes({ ignoreMutationGate: true, reason: 'test' });
    await settle(8);
    await w._permanentDeleteAssetWithinGesture(null, 'asset-c', true);
    await settle();
    gateOpen();
    await reading;
    await settle(12);
    return { local: rows(), server: await serverRows() };
    """, tmp_path)
    assert "item-2" not in result["server"]
    assert result["local"] == result["server"]


def test_an_unpainted_member_write_on_a_thinned_row_is_healed_by_a_read(tmp_path):
    """A role patch is sent unpainted, and the route re-canonicalizes the row's
    members when it applies, so the local thinning cannot be vouched for."""
    result = run_library("""
    hold(1);
    const removing = removeMember('member-a');
    const patching = w._editReferenceItemMembersFromPanel('item-1',
      { kind: 'patch', memberId: 'member-b', patch: { role: 'identity' } }, 'role');
    await settle(4);
    await release();
    await removing; await patching;
    await settle(16);
    return { local: rows(), server: await serverRows(), gets: gets.length,
      reasons: diag('reference_cascade_heal').map((event) => event.reason ?? event.data?.reason) };
    """, tmp_path)
    assert result["reasons"] == ["unpainted_member_write"]
    assert result["local"] == result["server"]
    assert result["gets"] == 1


def test_a_reported_scene_the_editor_does_not_hold_is_healed_by_a_read(tmp_path):
    result = run_library("""
    // Confirmed while the editor held every scene, as the Library counts it.
    const expected = memberDeleteExpected('member-c');
    w.scenes = w.scenes.filter((scene) => scene.scene_id !== 'scene-b');
    await w._mutateReferences([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected }], 'remove Library member').catch((error) => error);
    await settle(12);
    return { gets: gets.length,
      reasons: diag('reference_cascade_heal').map((event) => event.reason ?? event.data?.reason) };
    """, tmp_path, project=_staged_elsewhere_project())
    assert result == {"gets": 1, "reasons": ["scene_not_held"]}


def test_the_item_editor_open_on_a_removed_item_closes(tmp_path):
    result = run_library("""
    const hidden = [];
    w._hideItemEditor = () => hidden.push(w.selectedItem?.id ?? null);
    w._reconcileSelection = EditorWidget.prototype._reconcileSelection;
    w._clearSelection = EditorWidget.prototype._clearSelection;
    const row = item('item-2');
    w.selectedItems = [{ type: 'reference', id: 'item-2', data: row }];
    w.selectedItem = w.selectedItems[0];
    await removeMember('member-c');
    await settle();
    return { hidden: hidden.length > 0, selected: w.selectedItems.map((hit) => hit.id) };
    """, tmp_path)
    assert result == {"hidden": True, "selected": []}


def test_an_ordered_write_queued_behind_the_delete_takes_the_thinned_scene_as_its_undo_baseline(tmp_path):
    """A Library slot names no scene, so without the cascade the next ordered
    write's Undo before-state would be the pre-cascade scene, and undoing an
    unrelated edit would bring the deleted member back."""
    from server.scene_history_merge import merge_scene_history

    result = run_library("""
    hold(1);
    const first = w._writeReferenceItemFromPanel('item-4', { strength: 0.5 }, 'change reference strength');
    const removing = removeMember('member-a');
    const second = w._writeReferenceItemFromPanel('item-2', { strength: 0.25 }, 'change reference strength');
    await release();
    await first; await removing; await second;
    await settle(16);
    const entry = w._undoStack[w._undoStack.length - 1];
    return { before: entry.snapshot, post: entry.postSnapshot, stored: await serverScene() };
    """, tmp_path)
    members = {row["reference_item_id"]: [member["member_id"] for member in row["members"]]
               for row in result["before"]["reference_items"]}
    assert members["item-1"] == ["member-b"]
    merged = merge_scene_history(result["post"], result["before"], result["stored"])
    restored = {row["reference_item_id"]: row for row in merged["reference_items"]}
    assert [member["member_id"] for member in restored["item-1"]["members"]] == ["member-b"]
    assert restored["item-2"]["strength"] == 1


# -- Phase 2: Library edits and deletes paint first, on the real route -------------
#
# The real Library is mounted on the harness DOM. Two patches let it run there:
# its `innerHTML = ""` rebuild clears children, and its double-quoted
# `[data-...="..."]` lookups return nothing (the scroll bookkeeping they feed
# is not under test here).
_LIBRARY_UI = r"""
Object.defineProperty(N.prototype, 'innerHTML', { configurable: true,
  get() { return ''; }, set(_value) { this.textContent = ''; } });
const { mountReferenceLibrary } = await import(__LIBRARY_MODULE__);
const libraryEl = document.createElement('div');
document.body.appendChild(libraryEl);
const library = mountReferenceLibrary(libraryEl, {
  getData: () => w._referenceLibraryData(),
  mutate: (operations) => w._mutateReferences(operations),
  mutatePaintFirst: (operations, options) => w._mutateReferencesPaintFirst(operations, options),
  confirm: () => true, pickAsset: () => {}, assetPreviewUrl: () => null, notify: () => {},
});
w._referenceLibraryHandle = library;
w._allProjectAssetsForGallery = () => Object.values(w.assets || {}).flat();
const libNodes = () => walk(libraryEl);
const libButtons = (text, scope = libraryEl) => walk(scope).filter((n) => n.tagName === 'BUTTON' && n.textContent === text);
const libField = (label) => libNodes().find((n) => ['INPUT', 'TEXTAREA', 'SELECT'].includes(n.tagName)
  && n.getAttribute('aria-label') === label);
const libType = (label, value) => { const f = libField(label); f.value = value; f.dispatch('input'); };
const libClick = (text, scope) => libButtons(text, scope)[0].dispatch('click');
const libCard = (name) => libNodes().find((n) => n.tagName === 'SECTION'
  && walk(n).some((c) => c.textContent === name));
const libManage = () => { const m = libButtons('Manage')[0]; if (m.getAttribute('aria-pressed') !== 'true') m.dispatch('click'); };
const libEditIdentity = (name) => { libManage(); libClick('Edit', libCard(name)); };
const libOpenCard = (name) => { const card = libCard(name); if (!libButtons('+ Member', card).length) card.children[0].dispatch('click'); };
const libMemberControl = (name, memberName, label) => {
  const line = walk(libCard(name)).find((n) => n.tagName === 'BUTTON' && n.textContent.startsWith(`${name} · ${memberName} —`));
  return line.parentElement.children.at(-1).children.find((n) => n.textContent === label);
};
"""


def run_library_ui(body, tmp_path, project=None):
    return run_library(_LIBRARY_UI.replace(
        "__LIBRARY_MODULE__", json.dumps((ROOT / "web/js/editor_reference_library.js").as_uri())) + body,
        tmp_path, project=project)


def test_save_reopen_and_save_again_inside_the_first_write_keeps_both(tmp_path):
    result = run_library_ui("""
    hold(1);
    libEditIdentity('Subject');
    libType('Name', 'Subject One');
    libClick('Save');
    const closed = !libField('Name');
    libEditIdentity('Subject One');
    libType('Name', 'Subject Two');
    libClick('Save');
    await release();
    await settle(12);
    const stored = (await serverLibrary()).find((ref) => ref.reference_id === 'entity-1');
    return { closed, sent: librarySent.map((ops) => [ops[0].fields, ops[0].expected]),
      stored: stored.name, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["closed"] is True
    assert result["sent"] == [[{"name": "Subject One"}, {"name": "Subject"}],
                              [{"name": "Subject Two"}, {"name": "Subject One"}]]
    assert result["stored"] == "Subject Two"
    assert result["toasts"] == []


def test_edit_a_member_then_remove_it_inside_the_first_write_keeps_both(tmp_path):
    result = run_library_ui("""
    hold(1);
    libOpenCard('Subject');
    libMemberControl('Subject', 'C', 'Edit').dispatch('click');
    libType('Prompt', 'edited prompt');
    libClick('Save');
    libMemberControl('Subject', 'C', 'Remove').dispatch('click');
    const barGone = !item('item-2');
    await release();
    await settle(12);
    const stored = (await serverLibrary()).find((ref) => ref.reference_id === 'entity-1');
    return { barGone, types: librarySent.map((ops) => ops[0].type),
      removeGuardPrompt: librarySent[1]?.[0]?.expected?.prompt,
      members: stored.members.map((m) => m.member_id), local: rows(), server: await serverRows(),
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["barGone"] is True, "the staged item leaves when the Remove is clicked"
    assert result["types"] == ["update_member", "delete_member"]
    assert result["removeGuardPrompt"] == "edited prompt"
    assert "member-c" not in result["members"]
    assert result["local"] == result["server"] and "item-2" not in result["server"]
    assert result["toasts"] == []


def test_a_description_edit_leaves_a_name_changed_elsewhere_alone(tmp_path):
    result = run_library_ui("""
    libEditIdentity('Subject');
    // Another writer renames it while the form is open.
    await ask({ references: [{ type: 'update_reference', reference_id: 'entity-1',
      fields: { name: 'Renamed Elsewhere' }, expected: { name: 'Subject' } }] });
    libType('Description', 'one line');
    libClick('Save');
    await settle(12);
    const stored = (await serverLibrary()).find((ref) => ref.reference_id === 'entity-1');
    return { sent: librarySent[0][0], name: stored.name, description: stored.description };
    """, tmp_path)
    assert result["sent"]["fields"] == {"description": "one line"}
    assert result["sent"]["expected"] == {"description": ""}
    assert result["name"] == "Renamed Elsewhere"
    assert result["description"] == "one line"


def test_a_name_edit_against_a_name_changed_elsewhere_is_refused(tmp_path):
    result = run_library_ui("""
    libEditIdentity('Subject');
    await ask({ references: [{ type: 'update_reference', reference_id: 'entity-1',
      fields: { name: 'Renamed Elsewhere' }, expected: { name: 'Subject' } }] });
    libType('Name', 'Mine');
    libClick('Save');
    await settle(12);
    const stored = (await serverLibrary()).find((ref) => ref.reference_id === 'entity-1');
    return { sent: librarySent[0][0], name: stored.name, draft: libField('Name')?.value ?? null,
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["sent"]["fields"] == {"name": "Mine"}
    assert result["sent"]["expected"] == {"name": "Subject"}
    assert result["name"] == "Renamed Elsewhere"
    assert result["draft"] == "Mine"
    assert result["toasts"] == ["Reference changed elsewhere — Library refreshed."]


def test_a_member_delete_then_its_reference_delete_both_refused_bring_the_item_back_whole(tmp_path):
    result = run_library("""
    hold(1);
    libraryRefuseNext('invalid_reference_mutation', 400);
    libraryRefuseNext('identity_mismatch');
    const removing = removeMember('member-a');
    const shown = w._referenceLibraryData().references.find((ref) => ref.reference_id === 'entity-1');
    const deleting = w._mutateReferencesPaintFirst([{ type: 'delete_reference', reference_id: 'entity-1',
      expected: { name: shown.name, kind: shown.kind, reference_class: shown.reference_class,
        description: shown.description || '', visual_intent: shown.visual_intent || 'preserve',
        audio_intent: shown.audio_intent || 'reference_characteristics',
        member_ids: shown.members.map((m) => m.member_id),
        members: shown.members.map(({ pendingStatus, pendingInert, pendingCreate, ...m }) => m),
        usages: usagesFor(shown.members.map((m) => m.member_id), ['entity-1']) } }]).catch((error) => error);
    const painted = rows();
    await release();
    await removing; await deleting;
    await settle(12);
    return { painted, local: rows(), server: await serverRows(), gets: gets.length,
      deferred: diag('reference_cascade_rollback_deferred').length };
    """, tmp_path)
    assert result["painted"] == {}
    assert result["local"] == FIXTURE_ROWS == result["server"]
    assert result["gets"] == 0 and result["deferred"] == 0


def test_a_refused_member_delete_behind_a_panel_edit_of_its_item_converges(tmp_path):
    result = run_library("""
    hold(1);
    const editing = w._writeReferenceItemFromPanel('item-1', { strength: 0.5 }, 'change reference strength');
    libraryRefuseNext('identity_mismatch');
    const removing = w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-a', expected: memberDeleteExpected('member-a') }]).catch((error) => error);
    const painted = rows()['item-1'];
    await release();
    await editing; await removing;
    await settle(16);
    const local = w.activeScene.reference_items.find((row) => row.reference_item_id === 'item-1');
    const server = (await ask({ read: true, sceneId: 'scene' })).scene.reference_items
      .find((row) => row.reference_item_id === 'item-1');
    return { painted, local: [local.members.map((m) => m.member_id), local.strength],
      server: [server.members.map((m) => m.member_id), server.strength] };
    """, tmp_path)
    assert result["painted"] == ["member-b"]
    assert result["local"] == result["server"] == [["member-a", "member-b"], 0.5]


def test_a_lost_delete_keeps_its_bars_hidden_and_a_read_that_still_holds_it_brings_them_back(tmp_path):
    result = run_library("""
    libraryScripted.push({ kind: 'lost-before' });
    const outcome = await w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: memberDeleteExpected('member-c') }]).catch((error) => error);
    // Kept hidden once the answer is lost: the delete may have landed.
    const hidden = !item('item-2');
    // The lost answer's own Library read decides: the member is still there.
    await settle(12);
    return { status: outcome?.status ?? null, hidden, back: rows(), server: await serverRows(),
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["status"] is None
    assert result["hidden"] is True
    assert result["back"] == FIXTURE_ROWS == result["server"]
    assert "A Reference Library change was not saved." in result["toasts"]


def test_the_lane_setup_picker_hides_a_member_being_deleted_and_staging_refuses_it(tmp_path):
    result = run_library(r"""
    hold(1);
    const removing = w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: memberDeleteExpected('member-c') }]).catch((error) => error);
    mount();
    nodes().find((n) => n.tagName === 'BUTTON' && n.textContent === '+ Add item').dispatch('click');
    const offered = nodes().filter((n) => n.tagName === 'BUTTON' && n.title === 'Stage this member')
      .map((n) => n.textContent);
    const staged = await w._stageReferenceItemOnLane(
      { members: [{ entity_id: 'entity-1', member_id: 'member-c' }] }, 0, 80);
    await release();
    await removing;
    await settle(8);
    return { offered, staged, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert "Subject · C" not in result["offered"]
    assert "Subject · A" in result["offered"]
    assert result["staged"] == "refused"
    assert "That Library member is being deleted." in result["toasts"]


def test_a_lost_delete_that_did_land_releases_its_holds_and_heals_with_one_read(tmp_path):
    result = run_library("""
    libraryLostNext();
    await w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: memberDeleteExpected('member-c') }]).catch((error) => error);
    const hidden = !item('item-2');
    await settle(16);
    return { hidden, local: rows(), server: await serverRows(), gets: gets.length,
      holds: w._referenceItemWrites?.cascadeHolds?.size ?? 0,
      reasons: diag('reference_cascade_heal').map((event) => event.reason ?? event.data?.reason),
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["hidden"] is True
    assert result["local"] == result["server"] and "item-2" not in result["server"]
    assert result["holds"] == 0
    assert result["reasons"] == ["unconfirmed_saved"] and result["gets"] == 1
    assert "A Reference Library change was not saved." not in result["toasts"]


def test_a_member_being_deleted_is_not_offered_to_chip_creation_until_the_delete_settles(tmp_path):
    """A chip is durable and its scene write never checks the member, so the
    chip pickers read the Library minus what a delete in flight takes away."""
    result = run_library("""
    hold(1);
    const removing = w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: memberDeleteExpected('member-c') }]).catch((error) => error);
    const offered = () => w._referencesOfferable().flatMap((ref) => ref.members.map((m) => m.member_id));
    const during = { offered: offered(), deleting: w._referenceMemberBeingDeleted('member-c'),
      acknowledged: w._references.flatMap((ref) => ref.members.map((m) => m.member_id)) };
    await release();
    await removing;
    await settle(8);
    return { during, after: offered(), deleting: w._referenceMemberBeingDeleted('member-c') };
    """, tmp_path)
    assert "member-c" not in result["during"]["offered"]
    assert result["during"]["deleting"] is True
    assert "member-c" in result["during"]["acknowledged"], "acknowledged data is untouched"
    assert "member-c" not in result["after"] and result["deleting"] is False


def test_a_gesture_made_while_a_refused_delete_was_queued_cannot_undo_the_delete_into_the_server(tmp_path):
    """Phase 2 audit #1: the cascade is painted at enqueue, so a gesture made in
    the window snapshots the painted scene at its press. Its entry's
    before-state is replaced by its own write's `history_before`: what the
    server held, read from no extra request (Undo across takes, Phase 2)."""
    from server.scene_history_merge import merge_scene_history

    result = run_library("""
    hold(1);
    libraryRefuseNext('identity_mismatch');
    const removing = w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: memberDeleteExpected('member-c') }]).catch((error) => error);
    const painted = rows();
    const entry = w._pushUndo('change strength');
    const writing = w._runSceneMutation([{ type: 'update_reference_item', reference_item_id: 'item-4',
      fields: { strength: 0.5 }, expected: { strength: 1 } }],
      { key: 'test', label: 'change strength', historyEntry: entry, coalesce: false, refreshScenes: false });
    await release();
    await removing; await writing.catch((error) => error);
    await settle(16);
    const top = w._undoStack[w._undoStack.length - 1];
    return { painted, local: rows(), server: await serverRows(),
      before: top?.snapshot, post: top?.postSnapshot, stored: await serverScene() };
    """, tmp_path)
    assert "item-2" not in result["painted"]
    assert result["local"] == result["server"] == FIXTURE_ROWS
    before = [row["reference_item_id"] for row in result["before"]["reference_items"]]
    assert "item-2" in before, "the before-state is the server's, not the refused paint"
    merged = merge_scene_history(result["post"], result["before"], result["stored"])
    assert [row["reference_item_id"] for row in merged["reference_items"]] == \
        [row["reference_item_id"] for row in result["stored"]["reference_items"]]


def test_a_lost_edit_then_an_accepted_remove_of_the_same_member_says_nothing_about_the_edit(tmp_path):
    """Phase 2 audit #4: an update whose target a later delete removed is moot."""
    result = run_library("""
    libraryLostNext();
    const shown = () => w._referenceLibraryData().references.flatMap((ref) => ref.members)
      .find((m) => m.member_id === 'member-c');
    const editing = w._mutateReferencesPaintFirst([{ type: 'update_member', reference_id: 'entity-1',
      member_id: 'member-c', fields: { prompt: 'edited' }, expected: { prompt: libraryMember('member-c').prompt ?? '' } }])
      .catch((error) => error);
    const { pendingStatus, pendingInert, ...guard } = shown();
    const removing = w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: { ...guard, usages: usagesFor(['member-c']) } }]).catch((error) => error);
    await editing; await removing;
    await settle(16);
    const stored = (await serverLibrary()).flatMap((ref) => ref.members).map((m) => m.member_id);
    return { stored, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert "member-c" not in result["stored"]
    assert "A Reference Library change was not saved." not in result["toasts"]


def test_a_delete_answered_item_not_found_leaves_a_thinned_row_to_the_heal(tmp_path):
    """Phase 2 audit #6: for a Library delete, `item_not_found` means the member
    is already gone, so the server's cascade has run; the thinned row is not
    given its removed member back."""
    result = run_library("""
    libraryRefuseNext('item_not_found', 404);
    await w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-a', expected: memberDeleteExpected('member-a') }]).catch((error) => error);
    const right = rows()['item-1'];
    await settle(12);
    return { right, reasons: diag('reference_cascade_rollback_deferred').map((event) => event.reason ?? event.data?.reason),
      gets: gets.length };
    """, tmp_path)
    assert result["right"] == ["member-b"]
    assert result["reasons"] == ["item_not_found"]
    assert result["gets"] == 1


# --- Library paint-first Phase 3: client-minted ids --------------------------

# The Library as the route serves it, `client_ids` included, so the host mints.
_ADOPT = """
    w._applyReferencePayload((await ask({ referencesRead: true })).payload);
    const newMember = () => w._mutateReferencesPaintFirst([{ type: 'create_member', reference_id: 'entity-1',
      fields: { asset_id: 'asset-c', name: 'New', tags: [], prompt: '', crop: null,
        source_start_sec: 0, source_end_sec: null } }]).catch((error) => error);
    const mintedId = () => w._referenceOverlays.at(-1).createdId;
    const stageAt80 = (memberId) => w._stageReferenceItemOnLane(
      { members: [{ entity_id: 'entity-1', member_id: memberId }] }, 0, 80);
    const staged = (source) => Object.entries(source).filter(([, members]) =>
      members.length === 1 && members[0] === minted).map(([id]) => id);
    let minted = '';
"""


def test_a_member_staged_while_its_create_saves_lands_behind_it(tmp_path):
    result = run_library(_ADOPT + """
    hold();
    const creating = newMember();
    minted = mintedId();
    const staging = stageAt80(minted);
    await settle();
    const painted = staged(rows());
    const offered = w._referencesOfferable().flatMap((ref) => ref.members).some((m) => m.member_id === minted);
    await release();
    const outcome = await staging;
    await creating;
    await settle(12);
    const stored = (await serverLibrary()).flatMap((ref) => ref.members).map((m) => m.member_id);
    return { minted, painted: painted.length, offered, outcome, local: staged(rows()).length,
      server: staged(await serverRows()).length, stored: stored.includes(minted),
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert len(result["minted"]) == 32
    assert result["painted"] == 1, "the bar shows before the member's create answers"
    assert result["offered"] is False, "a chip picker does not offer a member still saving"
    assert result["outcome"] == "ok"
    assert result["local"] == result["server"] == 1
    assert result["stored"] is True
    assert result["toasts"] == []


def test_a_stage_behind_a_refused_create_rolls_back_and_says_why(tmp_path):
    result = run_library(_ADOPT + """
    libraryRefuseNext('invalid_reference_member', 400);
    const creating = newMember();
    minted = mintedId();
    const outcome = await stageAt80(minted);
    await creating;
    await settle(12);
    return { outcome, local: rows(), server: await serverRows(),
      shown: w._referencesView().flatMap((ref) => ref.members).some((m) => m.member_id === minted),
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["outcome"] == "failed"
    assert result["local"] == result["server"] == FIXTURE_ROWS
    assert result["shown"] is False
    assert "The new Library member was not saved, so it could not be staged." in result["toasts"]


def test_a_minted_member_can_be_removed_before_its_create_answers(tmp_path):
    result = run_library(_ADOPT + """
    hold();
    const creating = newMember();
    minted = mintedId();
    const shown = w._referencesView().flatMap((ref) => ref.members).find((m) => m.member_id === minted);
    const { pendingStatus, pendingCreate, ...guard } = shown;
    const removing = w._mutateReferencesPaintFirst([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: minted, expected: { ...guard, usages: usagesFor([minted]) } }]).catch((error) => error);
    await release();
    const created = await creating;
    const removed = await removing;
    await settle(12);
    const stored = (await serverLibrary()).flatMap((ref) => ref.members).map((m) => m.member_id);
    return { created: created?.status ?? 'ok', removed: removed?.status ?? 'ok',
      stored: stored.includes(minted), overlays: w._referenceOverlays.length,
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result == {"created": "ok", "removed": "ok", "stored": False, "overlays": 0, "toasts": []}


# --- Library paint-first Phase 4: Reference Prompting and custom recipes ------

# The Library as the route serves it, a gesture-id recorder, and a fork of the
# image lane (`lane-image`, detached) into a new custom recipe.
_PHASE4 = """
    w._applyReferencePayload((await ask({ referencesRead: true })).payload);
    const gestureOf = [];
    const innerFetch = globalThis.fetch;
    globalThis.fetch = async (url, init = {}) => {
      const headers = new Headers(init.headers || {});
      if (String(init.method || 'GET').toUpperCase() === 'POST') {
        gestureOf.push([String(url).split('?')[0].split('/').slice(-2).join('/'),
          headers.get('X-Sonder-Gesture-Id') || '']);
      }
      return innerFetch(url, init);
    };
    const laneRecipe = () => w.activeScene.reference_lane_recipes[0];
    const fork = (name = 'Fork') => {
      const recipe = structuredClone(laneRecipe());
      return w._forkReferenceRecipe({
        entry: { ...w._trackLayout[0] }, expectedLaneId: 'lane-image',
        fields: { name, media_kind: 'image', hard: { assembly: 'batch' }, soft: {} },
        laneRecipeFor: (recipeId) => ({ ...recipe, recipe_id: recipeId,
          recipe: { ...(recipe.recipe || {}), name } }),
      });
    };
    const serverRecipes = async () => (await ask({ referencesRead: true })).payload.reference_recipes;
    const serverLane = async () => (await ask({ read: true, sceneId: 'scene' })).scene.reference_lane_recipes[0];
"""


def test_a_fork_creates_its_recipe_and_points_the_lane_in_one_gesture(tmp_path):
    result = run_library(_PHASE4 + """
    const before = w._undoStack.length;
    const forking = fork();
    const minted = laneRecipe().recipe_id;
    const shown = w._referenceRecipesView().some((entry) => entry.id === minted);
    const outcome = await forking;
    await settle(12);
    return { minted, shown, outcome, gestures: gestureOf, undo: w._undoStack.length - before,
      lane: laneRecipe().recipe_id, server: (await serverLane()).recipe_id,
      stored: (await serverRecipes()).map((entry) => entry.id), toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert re.fullmatch(r"custom:[0-9a-f]{32}", result["minted"])
    assert result["shown"] is True
    assert result["outcome"] == "ok"
    paths = [path for path, _ in result["gestures"]]
    assert paths == ["references/mutations", "scene/mutations"]
    ids = {gesture for _, gesture in result["gestures"]}
    assert len(ids) == 1 and "" not in ids, "the create and the lane write share one gesture"
    assert result["undo"] == 1
    assert result["lane"] == result["server"] == result["minted"]
    assert result["minted"] in result["stored"]
    assert result["toasts"] == []


def test_a_refused_fork_returns_the_lane_to_its_recipe_with_one_message(tmp_path):
    result = run_library(_PHASE4 + """
    // What is on screen at the end: failures sharing a source fold into one
    // toast, whose message the later one would overwrite and whose count it
    // would bump.
    let onScreen = [];
    notes.subscribe((list) => { onScreen = list.map((n) => [n.message, n.count]); });
    const previous = laneRecipe().recipe_id;
    libraryRefuseNext('invalid_reference_recipe', 400);
    const outcome = await fork();
    await settle(12);
    return { previous, outcome, lane: laneRecipe().recipe_id, server: (await serverLane()).recipe_id,
      stored: (await serverRecipes()).length, shown: w._referenceRecipesView().length, onScreen };
    """, tmp_path)
    assert result["outcome"] == "failed"
    assert result["lane"] == result["server"] == result["previous"]
    assert result["stored"] == 0 and result["shown"] == 0
    assert result["onScreen"] == [["The custom recipe could not be created.", 1]]


def test_a_recipe_renamed_while_its_create_saves_keeps_both(tmp_path):
    result = run_library(_PHASE4 + """
    hold();
    const forking = fork('First');
    const minted = laneRecipe().recipe_id;
    const shown = w._referenceRecipesView().find((entry) => entry.id === minted);
    const expected = { id: shown.id, name: shown.name, media_kind: shown.media_kind,
      hard: { ...shown.hard }, soft: { ...shown.soft } };
    const renaming = w._updateReferenceRecipe({ recipeId: minted, expected, fields: { name: 'Second' } });
    const painted = w._referenceRecipesView().find((entry) => entry.id === minted)?.name;
    await release();
    const outcomes = [await forking, await renaming];
    await settle(12);
    const stored = (await serverRecipes()).find((entry) => entry.id === minted);
    return { painted, outcomes, name: stored?.name, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result == {"painted": "Second", "outcomes": ["ok", "ok"], "name": "Second", "toasts": []}


def test_a_recipe_delete_paints_first_and_detaches_the_lane_after_it_saves(tmp_path):
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    const recipe = w._referenceRecipesView()[0];
    const expected = { id: recipe.id, name: recipe.name, media_kind: recipe.media_kind,
      hard: { ...recipe.hard }, soft: { ...recipe.soft } };
    let detachedWhileSaving = null;
    hold();
    const deleting = w._deleteReferenceRecipe({ recipeId: recipe.id, expected, detach: async () => {
      const entry = { ...w._trackLayout[0], referenceRecipe: { ...laneRecipe(), recipe_id: '' } };
      await w._saveLaneConfig([entry], { expectedLaneId: 'lane-image', undoLabel: 'change lane recipe' });
    } });
    const goneAtOnce = !w._referenceRecipesView().some((entry) => entry.id === recipe.id);
    detachedWhileSaving = laneRecipe().recipe_id === '';
    await release();
    const outcome = await deleting;
    await settle(12);
    const deleteGesture = gestureOf.at(-2)?.[1], detachGesture = gestureOf.at(-1)?.[1];
    return { goneAtOnce, detachedWhileSaving, outcome, lane: laneRecipe().recipe_id,
      server: (await serverLane()).recipe_id, stored: (await serverRecipes()).length,
      sameGesture: !!deleteGesture && deleteGesture === detachGesture };
    """, tmp_path)
    assert result == {"goneAtOnce": True, "detachedWhileSaving": False, "outcome": "ok",
                      "lane": "", "server": "", "stored": 0, "sameGesture": True}


def test_a_refused_recipe_delete_leaves_the_lane_attached(tmp_path):
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    const recipe = w._referenceRecipesView()[0];
    libraryRefuseNext('identity_mismatch', 409);
    let detached = false;
    const outcome = await w._deleteReferenceRecipe({ recipeId: recipe.id, expected: { id: recipe.id },
      detach: async () => { detached = true; } });
    await settle(12);
    return { outcome, detached, lane: laneRecipe().recipe_id === recipe.id,
      shown: w._referenceRecipesView().some((entry) => entry.id === recipe.id) };
    """, tmp_path)
    assert result == {"outcome": "failed", "detached": False, "lane": True, "shown": True}


def test_a_handle_edit_then_attach_materializes_behind_it_and_does_not_own_it(tmp_path):
    result = run_library(_PHASE4 + """
    const editing = w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-a',
      drawn: { handle: '' }, fields: { handle: 'Typed' }, label: 'edit physical Reference handle' });
    const shown = w._referenceMemberForRef({ member_id: 'member-a' }).member.handle;
    const stored = w._referenceStoredHandle('member-a');
    const materialized = await w._materializeReferenceMemberHandle({ referenceId: 'entity-1',
      memberId: 'member-a', suggestion: 'A', expectedHandle: 'Typed' });
    await editing;
    await settle(8);
    const server = (await serverLibrary()).flatMap((ref) => ref.members).find((m) => m.member_id === 'member-a');
    return { shown, stored, materialized, server: server.handle, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result == {"shown": "Typed", "stored": "", "server": "Typed", "toasts": [],
                      "materialized": {"handle": "Typed", "ownsHandle": False}}


def test_an_attach_behind_a_refused_handle_edit_aborts(tmp_path):
    result = run_library(_PHASE4 + """
    libraryRefuseNext('handle_collision', 409);
    const editing = w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-a',
      drawn: { handle: '' }, fields: { handle: 'Taken' } }).catch((error) => error?.status);
    let attached = 'ok';
    try {
      await w._materializeReferenceMemberHandle({ referenceId: 'entity-1', memberId: 'member-a',
        suggestion: 'A', expectedHandle: 'Taken' });
    } catch (error) { attached = error?.payload?.code || error?.code || 'refused'; }
    const refused = await editing;
    await settle(8);
    const server = (await serverLibrary()).flatMap((ref) => ref.members).find((m) => m.member_id === 'member-a');
    return { refused, attached, server: server.handle,
      shown: w._referenceMemberForRef({ member_id: 'member-a' }).member.handle,
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["refused"] == 409
    assert result["attached"] == "identity_mismatch"
    assert result["server"] == "" and result["shown"] == ""
    assert "That handle is already used by another Reference or prompt identity." in result["toasts"]


def test_save_defaults_twice_keeps_both_and_a_change_elsewhere_is_refused(tmp_path):
    result = run_library(_PHASE4 + """
    // The panel has not re-rendered between the two Saves: both drew prompt ''.
    const first = w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-b',
      drawn: { prompt: '' }, fields: { prompt: 'one' } });
    const second = w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-b',
      drawn: { prompt: '' }, fields: { prompt: 'two' } });
    const sentGuards = [];
    await first; await second;
    await settle(8);
    const afterTwo = (await serverLibrary()).flatMap((ref) => ref.members).find((m) => m.member_id === 'member-b').prompt;
    // Another writer changes the prompt; a panel that drew the old value is refused.
    await ask({ references: [{ type: 'update_member', reference_id: 'entity-1', member_id: 'member-b',
      fields: { prompt: 'elsewhere' }, expected: { prompt: 'two' } }] });
    const stale = await w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-b',
      drawn: { prompt: 'two' }, fields: { prompt: 'mine' } }).then(() => 'ok', (error) => error?.status);
    await settle(8);
    const final = (await serverLibrary()).flatMap((ref) => ref.members).find((m) => m.member_id === 'member-b').prompt;
    return { afterTwo, stale, final, guards: librarySent.slice(0, 2).map((ops) => ops[0].expected) };
    """, tmp_path)
    assert result["afterTwo"] == "two"
    assert result["guards"] == [{"prompt": ""}, {"prompt": "one"}]
    assert result["stale"] == 409 and result["final"] == "elsewhere"


def test_a_lost_fork_that_landed_is_not_reported_unsaved(tmp_path):
    """Phase 4 audit #1: the deciding read must compare recipe overlays with the
    recipes it carries, not the list from before it."""
    result = run_library(_PHASE4 + """
    libraryLostNext();
    const outcome = await fork();
    await settle(12);
    const minted = laneRecipe().recipe_id;
    await w._fetchReferences({ force: true, ignoreMutationGate: true, reason: 'decide' });
    await settle(8);
    return { outcome, lane: minted === (await serverLane()).recipe_id,
      stored: (await serverRecipes()).some((entry) => entry.id === minted),
      shown: w._referenceRecipesView().some((entry) => entry.id === minted),
      overlays: w._referenceOverlays.length, toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["outcome"] == "failed", "the answer was lost"
    assert result["lane"] and result["stored"] and result["shown"]
    assert result["overlays"] == 0
    assert "A Reference Library change was not saved." not in result["toasts"]


def test_a_lost_recipe_delete_that_landed_is_not_reported_unsaved(tmp_path):
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    const recipe = w._referenceRecipesView()[0];
    libraryLostNext();
    await w._deleteReferenceRecipe({ recipeId: recipe.id, expected: { id: recipe.id, name: recipe.name,
      media_kind: recipe.media_kind, hard: { ...recipe.hard }, soft: { ...recipe.soft } } });
    await settle(8);
    await w._fetchReferences({ force: true, ignoreMutationGate: true, reason: 'decide' });
    await settle(8);
    return { stored: (await serverRecipes()).length, shown: w._referenceRecipesView().length,
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["stored"] == 0 and result["shown"] == 0
    assert "A Reference Library change was not saved." not in result["toasts"]


def test_an_attach_behind_a_cleared_handle_materializes_the_suggestion_and_owns_it(tmp_path):
    """Phase 4 audit #3: a handle cleared while its clear is saving is expected
    as an empty handle, so the route materializes the suggestion behind it."""
    result = run_library(_PHASE4 + """
    await w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-a',
      drawn: { handle: '' }, fields: { handle: 'Old' } });
    await settle(8);
    const clearing = w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-a',
      drawn: { handle: 'Old' }, fields: { handle: '' } });
    const materialized = await w._materializeReferenceMemberHandle({ referenceId: 'entity-1',
      memberId: 'member-a', suggestion: 'Suggested', expectedHandle: '' });
    await clearing;
    await settle(8);
    const server = (await serverLibrary()).flatMap((ref) => ref.members).find((m) => m.member_id === 'member-a');
    return { materialized, server: server.handle };
    """, tmp_path)
    assert result == {"materialized": {"handle": "Suggested", "ownsHandle": True}, "server": "Suggested"}


def test_an_attach_behind_a_refused_edit_of_a_stored_handle_aborts(tmp_path):
    """Phase 4 audit #6: with a handle already stored, a refused edit ahead of
    the materialize stops the attach instead of going on under the old handle."""
    result = run_library(_PHASE4 + """
    await w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-a',
      drawn: { handle: '' }, fields: { handle: 'Orig' } });
    await settle(8);
    libraryRefuseNext('handle_collision', 409);
    const editing = w._writePromptReferenceMember({ referenceId: 'entity-1', memberId: 'member-a',
      drawn: { handle: 'Orig' }, fields: { handle: 'Taken' } }).catch((error) => error?.status);
    let attached = 'ok';
    try {
      await w._materializeReferenceMemberHandle({ referenceId: 'entity-1', memberId: 'member-a',
        suggestion: 'A', expectedHandle: 'Taken' });
    } catch (error) { attached = 'aborted'; }
    await editing;
    return { attached };
    """, tmp_path)
    assert result == {"attached": "aborted"}


# --- Backlog step 1, Phase 6: a lost recipe delete, and refused removals -------

def _recipe_expected():
    return """
    const recipe = w._referenceRecipesView()[0];
    const expected = { id: recipe.id, name: recipe.name, media_kind: recipe.media_kind,
      hard: { ...recipe.hard }, soft: { ...recipe.soft } };
    """


def test_a_lost_recipe_delete_that_landed_detaches_its_lane_as_its_own_undo_step(tmp_path):
    """The deciding read says the delete landed: the lane that named the recipe
    is detached then, in a gesture of its own, since the delete's own detach
    never ran (its answer was lost)."""
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    """ + _recipe_expected() + """
    libraryLostNext();
    let detachedAtOnce = false;
    // The lost answer's own Library read decides it, right after the loss.
    const outcome = await w._deleteReferenceRecipe({ recipeId: recipe.id, expected, detachLane: { laneId: 'lane-image' },
      detach: async () => { detachedAtOnce = true; } });
    await settle(16);
    await w._fetchReferences({ force: true, ignoreMutationGate: true, reason: 'decide' });
    await settle(16);
    return { outcome, detachedAtOnce, lane: laneRecipe().recipe_id,
      laneId: laneRecipe().lane_id, server: (await serverLane()).recipe_id,
      undo: w._undoStack.map((entry) => entry.label).filter((label) => label === "detach deleted recipe"),
      toasts: toasts.map((t) => t.message) };
    """, tmp_path)
    assert result["outcome"] == "failed" and result["detachedAtOnce"] is False
    assert result["lane"] == result["server"] == ""
    assert result["laneId"] == "lane-image"
    assert result["undo"] == ["detach deleted recipe"]
    assert "A Reference Library change was not saved." not in result["toasts"]


def test_a_deferred_detach_skips_a_lane_that_no_longer_names_the_recipe(tmp_path):
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    """ + _recipe_expected() + """
    hold();
    libraryLostNext();
    const deleting = w._deleteReferenceRecipe({ recipeId: recipe.id, expected, detachLane: { laneId: 'lane-image' },
      detach: async () => {} });
    // The author picks another recipe for the lane while the delete saves.
    const switching = w._saveLaneConfig([{ ...w._trackLayout[0], referenceRecipe: { ...laneRecipe(),
      recipe_id: 'sonder:minimax_h3_picture' } }], { expectedLaneId: 'lane-image', undoLabel: 'change lane recipe' });
    await release();
    await deleting; await switching;
    await settle(16);
    await w._fetchReferences({ force: true, ignoreMutationGate: true, reason: 'decide' });
    await settle(16);
    return { lane: laneRecipe().recipe_id, server: (await serverLane()).recipe_id,
      undo: w._undoStack.filter((entry) => entry.label === 'detach deleted recipe').length,
      skipped: diag('recipe_detach_skipped').map((e) => e.reason ?? e.payload?.reason ?? e.data?.reason) };
    """, tmp_path)
    assert result["lane"] == result["server"] == "sonder:minimax_h3_picture"
    assert result["undo"] == 0
    assert result["skipped"] == ["recipe_changed"]


def test_a_lost_recipe_delete_that_did_not_land_detaches_nothing(tmp_path):
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    """ + _recipe_expected() + """
    libraryScripted.push({ kind: 'lost-before' });
    await w._deleteReferenceRecipe({ recipeId: recipe.id, expected, detachLane: { laneId: 'lane-image' },
      detach: async () => {} });
    await settle(8);
    const undoBefore = w._undoStack.length;
    await w._fetchReferences({ force: true, ignoreMutationGate: true, reason: 'decide' });
    await settle(16);
    return { lane: laneRecipe().recipe_id === recipe.id, undo: w._undoStack.length - undoBefore };
    """, tmp_path)
    assert result == {"lane": True, "undo": 0}


_ORDER = """
const order = (scene = w.activeScene) => (scene.reference_items || []).map((row) => row.reference_item_id);
const serverOrder = async () => order((await ask({ read: true, sceneId: 'scene' })).scene);
const deleteMember = (key) => w._mutateReferencesPaintFirst([{ type: 'delete_member',
  reference_id: 'entity-1', member_id: `member-${key}`, expected: memberDeleteExpected(`member-${key}`) }])
  .catch((error) => error);
"""


@pytest.mark.parametrize("first,second", [("c", "s"), ("s", "c")])
def test_two_refused_deletes_removing_rows_of_one_scene_restore_its_order(first, second, tmp_path):
    """Each hold kept the index its row had when IT was removed, against an
    array the other removal had already shortened. Restored one by one they
    could come back in a different order from the server's, so a restore with
    another removal of that scene still outstanding is left to the gated
    scenes read, which is exact."""
    result = run_library(_ORDER + f"""
    hold(1);
    libraryRefuseNext('identity_mismatch');
    libraryRefuseNext('identity_mismatch');
    const one = deleteMember('{first}');
    const two = deleteMember('{second}');
    const painted = order();
    await release();
    await one; await two;
    await settle(16);
    return {{ painted, local: order(), server: await serverOrder() }};
    """, tmp_path)
    assert result["painted"] == ["item-1"]
    assert result["local"] == result["server"] == ["item-1", "item-2", "item-4"]


def test_a_refused_panel_delete_beside_a_refused_library_delete_restores_the_order(tmp_path):
    """The Lane Setup delete's hold follows the same rule."""
    result = run_library(_ORDER + """
    hold(1);
    refuseNext('identity_mismatch');
    libraryRefuseNext('identity_mismatch');
    const deleting = w._deleteReferenceItemFromPanel('item-2');
    const removing = deleteMember('s');
    const painted = order();
    await release();
    await deleting; await removing;
    await settle(16);
    return { painted, local: order(), server: await serverOrder() };
    """, tmp_path)
    assert result["painted"] == ["item-1"]
    assert result["local"] == result["server"] == ["item-1", "item-2", "item-4"]


def test_a_detach_waits_for_a_recipe_edit_still_saving_and_copies_what_the_lane_holds(tmp_path):
    """The detach copies the lane's recipe whole. A field edit still saving may
    yet fail; copying its paint would save the value the author was told was
    lost (the Phase 5 residual). The delete is acknowledged while an edit made
    during its save is still queued and then refused: the detach waits for it.
    (A lost answer is decided only once the queue drains, so the wait matters on
    the acknowledged path.)"""
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    """ + _recipe_expected() + """
    hold();  // the delete
    const deleting = w._deleteReferenceRecipe({ recipeId: recipe.id, expected, detachLane: { laneId: 'lane-image' } });
    refuseNext('identity_mismatch');
    const editing = w._saveLaneConfig([{ ...w._trackLayout[0] }], { expectedLaneId: 'lane-image',
      undoLabel: 'change lane recipe', rollbackRecipe: true, recipePatch: { hard: { max_members: 3 } } });
    const painted = laneRecipe().recipe.hard?.max_members;
    await release();
    await deleting; await editing;
    await settle(20);
    const server = await serverLane();
    return { painted, patch: w._laneRecipePatch, serverId: server.recipe_id,
      serverMax: server.recipe.hard?.max_members ?? null, local: laneRecipe().recipe.hard?.max_members ?? null };
    """, tmp_path)
    assert result["patch"] is True and result["painted"] == 3
    assert result["serverId"] == ""
    assert result["serverMax"] is None and result["local"] is None


def test_an_acknowledged_recipe_delete_detaches_the_named_lane_in_its_gesture(tmp_path):
    """The host detaches the lane `detachLane` names, as the delete's own
    gesture and its own Undo step, with no closure from the panel."""
    result = run_library(_PHASE4 + """
    await fork();
    await settle(12);
    """ + _recipe_expected() + """
    const outcome = await w._deleteReferenceRecipe({ recipeId: recipe.id, expected,
      detachLane: { laneId: 'lane-image' } });
    await settle(12);
    const deleteGesture = gestureOf.at(-2)?.[1], detachGesture = gestureOf.at(-1)?.[1];
    return { outcome, lane: laneRecipe().recipe_id, server: (await serverLane()).recipe_id,
      sameGesture: !!deleteGesture && deleteGesture === detachGesture,
      undo: w._undoStack.filter((entry) => entry.label === 'detach deleted recipe').length };
    """, tmp_path)
    assert result == {"outcome": "ok", "lane": "", "server": "", "sameGesture": True, "undo": 1}


def test_a_delete_refused_because_its_placements_changed_re_reads_the_scenes(tmp_path):
    """The usages refusal is the one a scenes read fixes: the next attempt counts the
    placements the server holds now, so the author is never stuck."""
    result = run_library("""
    const stale = memberDeleteExpected('member-c');
    stale.usages = { reference_items: {}, semantic_unit_ids: [] };
    const outcome = await w._mutateReferences([{ type: 'delete_member', reference_id: 'entity-1',
      member_id: 'member-c', expected: stale }], 'remove Library member').catch((error) => error);
    await settle(12);
    const retried = await removeMember('member-c');
    await settle(12);
    return { refused: outcome?.payload?.code ?? null, carried: !!outcome?.payload?.conflict?.usages,
      gets: gets.length, server: await serverRows() };
    """, tmp_path)
    assert result["refused"] == "identity_mismatch" and result["carried"] is True
    assert result["gets"] >= 1
    assert "item-2" not in result["server"]
