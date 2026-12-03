"""Write pipeline Phase 4, the client half: lane gestures carry the evidence of the
lanes they aim at, read before the paint from the scene the index came from, and an
optimistic lane paint settles by one rule.

The harness is `test_reference_panel_item_writes_js.py`'s: a real `EditorWidget`,
the shipped mutation queue, `_runSceneMutation`, `_fetchScenes`, the deferred-refresh
owner, and the REAL route in a Python child process (`_apply_scene_mutation_batch`),
so every refusal below is the server's own. `refuseNext` / `offlineNext` /
`lostNext` / `offlineGetNext` script the network.
"""

import json

import pytest

from server.timeline_state import (Asset, AudioTrack, ClipReference, LaneConfig, ReferenceEntity,
                                   ReferenceItem, ReferenceLaneRecipe, ReferenceMember, Scene,
                                   TimelineProject)
from test_reference_panel_item_writes_js import run_item_panel


def media_project():
    assets = [
        # No embedded audio: a ruler drop adds one video lane and no extraction runs.
        Asset(asset_id="asset-v", name="v.mp4", asset_type="video", path="media/v.mp4",
              frame_count=20, duration_sec=0.8, has_audio=False),
        Asset(asset_id="asset-s", name="s.wav", asset_type="audio", path="media/s.wav",
              duration_sec=1.0),
        Asset(asset_id="asset-a", name="a.png", asset_type="image", path="media/a.png"),
    ]
    subject = ReferenceEntity(reference_id="entity-1", name="Subject", members=[
        ReferenceMember(member_id="member-a", asset_id="asset-a", name="A")])
    scene = Scene(
        scene_id="scene", duration_frames=100,
        video_lane_count=2,
        video_lane_configs=[LaneConfig(lane_id="lane-v0"), LaneConfig(lane_id="lane-v1")],
        audio_lane_count=1, audio_lane_configs=[LaneConfig(lane_id="lane-a0")],
        motion_driver_lane_count=1, motion_driver_lane_configs=[LaneConfig(lane_id="lane-d0")],
        reference_lane_count=1, reference_lane_configs=[LaneConfig()],
        reference_lane_recipes=[ReferenceLaneRecipe(lane_id="lane-image", media_kind="image", recipe={
            "hard": {"assembly": "batch"}, "soft": {"physical_population": "pictures"}})],
        clips=[
            ClipReference(clip_id="clip-1", source_path="media/v.mp4", timeline_start_frame=0,
                          timeline_end_frame=20, source_out_frame=20, total_source_frames=20,
                          track_index=0),
            ClipReference(clip_id="clip-2", source_path="media/v.mp4", timeline_start_frame=40,
                          timeline_end_frame=60, source_out_frame=20, total_source_frames=20,
                          track_index=1),
        ],
        audio_tracks=[AudioTrack(track_id="audio-1", source_path="media/s.wav",
                                 timeline_start_frame=0, timeline_end_frame=24,
                                 total_source_frames=24, lane_index=0)],
        reference_items=[ReferenceItem(reference_item_id="item-1", lane_index=0, start_frame=10,
                                       end_frame=40, members=[{"entity_id": "entity-1",
                                                               "member_id": "member-a"}])],
    )
    return TimelineProject(project_id="project", assets=assets, references=[subject],
                           scenes=[scene])


PRELUDE = """
const lanes = (scene, family) => (scene[family + '_lane_configs'] || []).map((c) => c.lane_id || '');
const recipes = (scene) => (scene.reference_lane_recipes || []).map((r) => r.lane_id || '');
const video = (id) => (w.assets.video || []).find((a) => a.asset_id === id);
const audio = (id) => (w.assets.audio || []).find((a) => a.asset_id === id);
const counts = (scene) => [scene.video_lane_count, scene.audio_lane_count];
const yes = async (fn) => { const before = globalThis.confirm; globalThis.confirm = () => true;
  try { return await fn(); } finally { globalThis.confirm = before; } };
w._timelineRulerHeight = () => 20;
// Stand-in: the asset index the playback signature reads for media clips.
w._pathToAsset = { 'media/v.mp4': (w.assets.video || [])[0] };
const retryState = () => (w._sceneHealRetry ? { attempt: w._sceneHealRetry.attempt } : null);
"""


def run(body, tmp_path, project=None):
    return run_item_panel(PRELUDE + body, tmp_path, project or media_project())


def test_a_ruler_drop_names_the_lane_it_adds_and_the_count_it_saw(tmp_path):
    result = run("""
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    await settle();
    const [ops] = sent;
    const stored = await serverScene();
    return { types: ops.map((op) => op.type), prior: ops[0].expected, offered: ops[0].lane_ids,
      named: ops[1].expected_lanes, storedLanes: lanes(stored, 'video'), clips: stored.clips.length };
    """, tmp_path)
    assert result["types"] == ["set_lane_count", "create_clip"]
    assert result["prior"] == {"lane_count": 2}
    assert result["named"] == {"track_index": result["offered"][0]}
    assert result["storedLanes"][2] == result["offered"][0]
    assert result["clips"] == 3


def test_add_lane_and_lane_removals_carry_their_evidence(tmp_path):
    result = run("""
    await w._addLane('video');
    await settle();
    const add = sent[0][0];
    await w._removeLane('video', 2);
    await settle();
    const remove = sent[1][0];
    await yes(() => w._removeLaneDeletingItems('video', 1));
    await settle();
    const deleteLane = sent[2][0];
    const stored = await serverScene();
    return { add: [add.expected, add.lane_ids.length], remove: [remove.expected.lane_id, remove.item_policy],
      deleted: [deleteLane.expected.lane_id, deleteLane.expected.item_ids],
      stored: [stored.video_lane_count, stored.clips.map((c) => c.clip_id)] };
    """, tmp_path)
    assert result["add"] == [{"lane_count": 2}, 1]
    assert result["remove"][1] == "require_empty" and result["remove"][0]
    assert result["deleted"] == ["lane-v1", ["clip-2"]]
    assert result["stored"] == [1, ["clip-1"]]


def test_a_lane_with_no_id_yet_refuses_locally_and_a_painted_row_is_named_by_its_id(tmp_path):
    result = run("""
    w.activeScene.video_lane_configs[1].lane_id = '';
    await w._removeLane('video', 1);
    const moved = await w._updateItemProperty('clip', 'clip-1', { track_index: 1 });
    const before = sent.length;
    w.activeScene.video_lane_configs[1].lane_id = 'lane-v1';
    // A drop's painted row: since Rollback Phase 2 it carries the durable id its
    // create sends, so a lane delete queued behind the create may name it.
    w.activeScene.clips.push({ clip_id: 'clip-painted-x', track_index: 1, timeline_start_frame: 80,
      timeline_end_frame: 90, role: 'render' });
    await yes(() => w._removeLaneDeletingItems('video', 1));
    await settle();
    return { refusedSent: before, sent: sent.length, moved,
      named: JSON.stringify(sent.at(-1) ?? null).includes('clip-painted-x'),
      saving: toasts.some((t) => /still being saved/.test(t.message)) };
    """, tmp_path)
    # Nothing is sent for the two lane-id refusals; the notice is one (the bus
    # merges repeats). The lane delete is sent, naming the painted row.
    assert result == {"refusedSent": 0, "sent": 1, "moved": "refused", "named": True, "saving": True}


def test_a_refused_ruler_drop_rolls_back_locally_and_heals_through_the_gated_owner(tmp_path):
    result = run("""
    refuseNext('identity_mismatch');
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    const rightAfter = { count: w.activeScene.video_lane_count, configs: w.activeScene.video_lane_configs.length,
      temp: w.activeScene.clips.some((c) => String(c.clip_id).startsWith('temp-')) };
    await settle();
    return { rightAfter, gets: gets.length, now: counts(w.activeScene) };
    """, tmp_path)
    assert result["rightAfter"] == {"count": 2, "configs": 2, "temp": False}
    assert result["gets"] >= 1
    assert result["now"] == [2, 1]


def test_an_offline_drop_and_heal_keep_the_paint_retry_and_clear_when_back(tmp_path):
    result = run("""
    offlineNext(); offlineGetNext();
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    await settle();
    const whileDown = { count: w.activeScene.video_lane_count, retry: retryState()?.attempt ?? null };
    await new Promise((r) => setTimeout(r, 2300));
    await settle();
    return { whileDown, back: { count: w.activeScene.video_lane_count, retry: retryState(),
      temp: w.activeScene.clips.some((c) => String(c.clip_id).startsWith('temp-')) },
      stored: (await serverScene()).video_lane_count };
    """, tmp_path)
    # A dead network is not a refusal: the paint stays until a read decides.
    assert result["whileDown"] == {"count": 3, "retry": 0}
    assert result["back"] == {"count": 2, "retry": None, "temp": False}
    assert result["stored"] == 2


def test_a_heal_retry_stops_on_a_scene_switch(tmp_path):
    project = media_project()
    project.scenes.append(Scene(scene_id="scene-2", duration_frames=50))
    result = run("""
    offlineNext(); offlineGetNext();
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    await settle();
    const armed = !!w._sceneHealRetry;
    w._setActiveScene(w.scenes.find((s) => s.scene_id === 'scene-2'));
    return { armed, after: retryState() };
    """, tmp_path, project)
    assert result == {"armed": True, "after": None}


def test_a_lost_reply_retracts_nothing_and_the_read_is_adopted(tmp_path):
    result = run("""
    lostNext();
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    await settle();
    const stored = await serverScene();
    return { shown: counts(w.activeScene), stored: counts(stored),
      clipShown: w.activeScene.clips.some((c) => c.track_index === 2 && !String(c.clip_id).startsWith('temp-')) };
    """, tmp_path)
    assert result == {"shown": [3, 1], "stored": [3, 1], "clipShown": True}


def test_the_next_drop_after_a_phantom_lane_is_refused(tmp_path):
    """While a heal waits for the network, the phantom lane cannot be written: the
    next drop's prior count names it, and the server holds one fewer."""
    result = run("""
    offlineNext(); offlineGetNext();
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    await settle();
    const phantom = w.activeScene.video_lane_count;
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    await settle();
    return { phantom, second: sent[1].map((op) => [op.type, op.expected?.lane_count ?? null]),
      settled: diag('lane_paint_settled').map((e) => [e.reason ?? e.data?.reason, e.definite ?? e.data?.definite]),
      stored: (await serverScene()).video_lane_count };
    """, tmp_path)
    assert result["phantom"] == 3
    assert result["second"][0] == ["set_lane_count", 3]
    # The first drop's outcome was unknown (no answer); the second was refused.
    assert result["settled"] == [["drop_clip_error", False], ["drop_clip_error", True]]
    assert result["stored"] == 2


def test_two_queued_drops_on_an_unchanged_scene_both_land(tmp_path):
    result = run("""
    hold(1);
    const first = w._handleAssetDrop(video('asset-v'), 70, 1);
    await tick(); await tick();
    const second = w._handleAssetDrop(video('asset-v'), 70, 1);
    await release();
    await Promise.all([first, second]);
    await settle();
    const stored = await serverScene();
    return { priors: sent.map((ops) => ops[0].expected.lane_count), stored: stored.video_lane_count,
      clips: stored.clips.length };
    """, tmp_path)
    assert result == {"priors": [2, 3], "stored": 4, "clips": 4}


def test_a_drag_commit_names_the_destination_lane_from_the_pre_drag_scene(tmp_path):
    result = run("""
    const clip = w.activeScene.clips.find((c) => c.clip_id === 'clip-1');
    w.selectedItems = [{ type: 'clip', id: 'clip-1', data: clip }];
    w._dragHistoryEntry = w._pushUndo('move items');
    w._dragScene = w.activeScene;
    w._dragItemsOrig = [{ type: 'clip', id: 'clip-1', data: clip, origStart: 0, origEnd: 20 }];
    w._origAllClipLanes = { 'clip-1': 0 }; w._origAllClipStarts = { 'clip-1': 0 };
    w._origAllAudioLanes = {}; w._origAllAudioStarts = {};
    clip.track_index = 1;
    w._withTimelineMutationCommit = async (_label, fn) => fn();
    await w._commitItemMove(0);
    await settle();
    const op = sent[0][0];
    return { lanes: op.expected_lanes,
      stored: (await serverScene()).clips.find((c) => c.clip_id === 'clip-1').track_index };
    """, tmp_path)
    assert result == {"lanes": {"track_index": "lane-v1"}, "stored": 1}


def test_consolidate_reads_its_target_from_the_live_row_not_the_menu_hit(tmp_path):
    result = run("""
    const live = w.activeScene.clips.find((c) => c.clip_id === 'clip-2');
    // The menu was built before a refresh moved clip-2's lane number.
    const menuHit = { type: 'clip', id: 'clip-2', data: { ...live, track_index: 0 } };
    w.selectedItems = [{ type: 'clip', id: 'clip-1', data: w.activeScene.clips[0] },
                       { type: 'clip', id: 'clip-2', data: live }];
    await w._consolidateSelectedItemsToLane(menuHit);
    await settle();
    const op = sent[0][0];
    return { target: op.target_lane, lanes: op.expected_lanes };
    """, tmp_path)
    assert result == {"target": 1, "lanes": {"target_lane": "lane-v1"}}


def test_a_convert_role_burst_in_one_pending_slot_lands(tmp_path):
    """Video -> Driver -> video while the first write is in flight: the later
    conversions queue behind it, and every prior names the count it will meet."""
    result = run("""
    hold(1);
    const first = w._convertClipRole('clip-2', 'motion_driver');
    await tick(); await tick();
    const second = w._convertClipRole('clip-2', 'render');
    await release();
    await Promise.allSettled([first, second]);
    await settle();
    const stored = await serverScene();
    const clip = stored.clips.find((c) => c.clip_id === 'clip-2');
    return { refused: toasts.filter((t) => t.tier === 'error' || t.tier === 'warning').map((t) => t.message),
      role: clip.role, lane: clip.track_index, videoLanes: stored.video_lane_count };
    """, tmp_path)
    assert result["refused"] == []
    assert result["role"] == "render"
    assert result["videoLanes"] == 3 and result["lane"] == 2


def test_a_new_reference_lane_is_named_by_the_editor_and_an_edit_behind_it_lands(tmp_path):
    result = run("""
    const historyEntry = w._pushUndo('add reference item');
    hold(1);
    const staged = w._commitReferenceStageWithinGesture({
      historyEntry, payload: { members: [{ entity_id: 'entity-1', member_id: 'member-a' }] },
      laneIndex: 1, startFrame: 5, laneEntry: null, mediaKind: 'image', allowLaneWrites: true });
    await tick(); await tick();
    const painted = recipes(w.activeScene)[1];
    const entry = { type: 'reference', laneIndex: 1, customName: 'Named', locked: false, hidden: false };
    const rename = w._saveLaneConfig([entry], { undoLabel: 'rename lane', settings: ['name'] });
    await release();
    await Promise.allSettled([staged, rename]);
    await settle();
    const stored = await serverScene();
    const named = (op) => op.lane_ids?.[0] ?? op.expected?.lane_id ?? op.expected_lanes?.lane_index ?? null;
    return { painted, stage: sent[0].map((op) => [op.type, named(op)]),
      rename: sent[1]?.[0]?.expected?.lane_id ?? null, storedRecipe: recipes(stored)[1],
      storedName: stored.reference_lane_configs[1]?.name ?? null,
      configIds: stored.reference_lane_configs.map((c) => c.lane_id || '') };
    """, tmp_path)
    painted = result["painted"]
    assert painted and result["stage"] == [["set_lane_count", painted], ["update_lane_config", painted],
                                           ["create_reference_item", painted]]
    assert result["rename"] == painted
    assert result["storedRecipe"] == painted
    assert result["storedName"] == "Named"
    assert result["configIds"] == ["", ""]


def test_a_refused_drop_on_an_existing_lane_leaves_a_later_add_lane_paint(tmp_path):
    """Audit #1 (2026-11-30): a drop onto an existing lane paints no lane, so its
    settle must not take back the lane Add Lane painted while the drop was queued."""
    result = run("""
    // No take lookup: it awaits before the paint, and Add Lane must land while the
    // drop's write is in flight, not before the drop has painted.
    w._settings = w._settings || {};
    w._settings.timelineBehavior = { ...(w._settings.timelineBehavior || {}), restoreTakePlacement: false };
    w._buildTrackLayout();
    w._trackLayout = [{ type: 'video', laneIndex: 1, collapsed: false }];
    w._layoutIndexFromRawY = () => 0;
    refuseNext('identity_mismatch');
    const drop = w._handleAssetDrop(video('asset-v'), 70, 50);
    const add = w._addLane('video');
    const paintedByAdd = w.activeScene.video_lane_count;
    await drop;
    const afterDropSettles = { count: w.activeScene.video_lane_count,
      configs: w.activeScene.video_lane_configs.length,
      temp: w.activeScene.clips.some((c) => String(c.clip_id).startsWith('temp-')) };
    await add; await settle();
    return { paintedByAdd, afterDropSettles, final: w.activeScene.video_lane_count,
      stored: (await serverScene()).video_lane_count,
      sent: sent.map((batch) => batch.map((op) => op.type)) };
    """, tmp_path)
    # The drop was sent and refused; Add Lane was sent after it and landed.
    assert result["sent"] == [["create_clip"], ["set_lane_count"]]
    assert result["paintedByAdd"] == 3
    assert result["afterDropSettles"] == {"count": 3, "configs": 3, "temp": False}
    assert result["final"] == 3 and result["stored"] == 3


def test_a_5xx_answer_is_an_unknown_outcome_and_the_read_decides(tmp_path):
    """Audit #2: a commit followed by a failed reply also answers 5xx, so a 5xx
    retracts nothing; the gated read decides (here: nothing was committed)."""
    result = run("""
    refuseNext('server_error', 502);
    await w._handleAssetDrop(video('asset-v'), 70, 1);
    const rightAfter = w.activeScene.video_lane_count;
    await settle();
    return { rightAfter, gets: gets.length, now: counts(w.activeScene),
      settled: diag('lane_paint_settled').map((d) => d.definite) };
    """, tmp_path)
    assert result["rightAfter"] == 3
    assert result["settled"] == [False]
    assert result["gets"] >= 1
    assert result["now"] == [2, 1]


def test_a_refused_add_lane_shows_the_lanes_changed_notice(tmp_path):
    """Measured with a render (2026-11-30): Add Lane passes no failure message of its
    own, so a lane refusal showed "add lane failed — timeline restored." The server
    marks its lane refusals (`conflict.reason`), and the shared failure path shows
    their text; an `identity_mismatch` without the mark keeps the fallback."""
    result = run("""
    // Another window adds a video lane; this page still shows two.
    const other = await ask({ sceneId: 'scene', operations: [{ type: 'set_lane_count',
      lane_type: 'video', count: 3, lane_ids: ['other-window-lane'], expected: { lane_count: 2 } }] });
    await w._addLane('video');
    await settle();
    const lane = toasts.filter((t) => t.source === 'project-mutation-failed').map((t) => t.message);
    const stored = await serverScene();
    // A repeat on the same source updates that notice in place: read the bus's latest.
    let latest = null;
    notes.subscribe((list) => { const n = list.find((x) => x.source === 'project-mutation-failed');
      if (n) latest = n.message; });
    refuseNext('identity_mismatch');
    await w._addLane('video');
    await settle();
    const unmarked = [latest];
    return { other: other.ok, lane, stored: lanes(stored, 'video'), unmarked };
    """, tmp_path)
    assert result["other"] is True
    assert result["lane"] == ["The lanes changed since this was aimed (another window or a "
                              "finished render), so nothing was changed."]
    assert result["stored"] == ["lane-v0", "lane-v1", "other-window-lane"]
    assert result["unmarked"] == ["add lane failed — timeline restored."]
