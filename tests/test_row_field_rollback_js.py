"""Rollback Phase 1: failed edits settle on what the server holds.

The real widget methods on the real `ProjectMutationQueue`, against a scripted server
whose answers the test releases one write at a time. The shapes are the ones the
client sees: an HTTP failure has `status` and `payload`, a lost reply has neither, and
a write refused before sending has `notSent`.
"""

import re
from pathlib import Path

import pytest

from test_project_mutation_queue import _run_gesture_node

ROOT = Path(__file__).resolve().parents[1]

_HOST = """
    const bus = await import('./web/js/editor_notifications.js');
    const notices = [];
    const seenNotices = new Set();
    bus.subscribe((list) => {
        for (const n of list || []) {
            // A repeat on screen bumps `count` (source coalescing): each counts.
            const seen = `${n.id}:${n.count || 1}`;
            if (seenNotices.has(seen)) continue;
            seenNotices.add(seen);
            notices.push({ tier: n.tier, message: n.message, source: n.source });
        }
    });
    const said = () => notices.filter((n) => n.source === 'row-field-rollback');
    const tick = async (n = 4) => { for (let i = 0; i < n; i += 1) await new Promise(r => setTimeout(r, 0)); };
    const httpError = (status, code = '') => Object.assign(new Error(`HTTP ${status}`),
        { status, payload: { code, error: `refused ${code}` } });
    const lostReply = () => new TypeError('Failed to fetch');
    function rowHost(scene) {
        const w = makeWidget();
        w.activeScene = scene;
        w.scenes = [scene];
        w.totalFrames = scene.duration_frames || 0;
        const reads = [];
        w._deferProjectBackedRefresh = (keys, reason) => reads.push(reason);
        for (const name of ['_adoptOwnWrite', '_clampTimelineStateToDuration', '_refreshDurationInput',
                '_updateToolbar', '_updateTransportUI', '_syncSceneResolutionControls',
                '_updateViewportHeader', '_resizeViewportCanvas', '_clearSelection', '_hideItemEditor',
                '_buildTrackLayout', '_showToast', '_refreshPromptContextDependencyConsumers']) {
            w[name] = () => {};
        }
        w._pushUndo = () => ({ label: 'x' });
        // A scripted server: each write waits until the test answers it.
        const turns = [];
        w._runSceneMutation = (operations, options) => w._queueProjectMutation({ ...options,
            intent: { sceneId: options.sceneId || scene.scene_id, operations },
            run: async (intent) => {
                const turn = { ops: structuredClone(intent.operations) };
                turns.push(turn);
                return new Promise((resolve, reject) => { turn.ok = resolve; turn.fail = reject; });
            } });
        const answer = (patch) => ({ payload: { scene: { ...structuredClone(scene), ...patch } } });
        return { w, reads, turns, answer };
    }
"""


def _run(body: str) -> None:
    _run_gesture_node(_HOST + body)


# -- the shared helper ----------------------------------------------------------------

def test_the_helper_takes_the_acknowledged_value_from_the_reply_and_reports_ended_runs():
    _run("""
        const w = makeWidget();
        const chains = new Map(), row = { v: 1 };
        const io = { isLive: () => true, read: (f) => row[f], write: (f, v) => { row[f] = v; } };
        const a = w._openFieldWriteChains(chains, 'r', row, { v: 2 }); row.v = 2;
        const b = w._openFieldWriteChains(chains, 'r', row, { v: 3 }); row.v = 3;
        let settled = w._settleFieldWriteChains(chains, a, 'ok', { ...io, acknowledged: () => 20 });
        assert.deepEqual(settled.ended, []);
        assert.equal(a[0].chain.acked, 20, 'the stored value, not the one sent');
        settled = w._settleFieldWriteChains(chains, b, 'failed', io);
        assert.deepEqual(settled.ended, ['v']);
        assert.equal(row.v, 20);
        assert.equal(b[0].chain.run.failed, true);
        assert.equal(b[0].chain.run.last, 'failed');
    """)


def test_an_unknown_outcome_never_restores_and_leaves_the_baseline_unknown_until_a_later_write_lands():
    _run("""
        const w = makeWidget();
        const chains = new Map(), row = { v: 1 };
        const io = { isLive: () => true, read: (f) => row[f], write: (f, v) => { row[f] = v; } };
        const a = w._openFieldWriteChains(chains, 'r', row, { v: 2 }); row.v = 2;
        const b = w._openFieldWriteChains(chains, 'r', row, { v: 3 }); row.v = 3;
        w._settleFieldWriteChains(chains, a, 'unknown', io);
        assert.equal(row.v, 3, 'nothing restored');
        assert.equal(a[0].chain.ackedKnown, false);
        let settled = w._settleFieldWriteChains(chains, b, 'failed', io);
        assert.deepEqual(settled.deferred, ['v'], 'the baseline is unknown: defer, never restore 1');
        assert.equal(row.v, 3);
        // A write queued after the unknown one, accepted, makes it known again.
        const c = w._openFieldWriteChains(chains, 'r', row, { v: 4 }); row.v = 4;
        const d = w._openFieldWriteChains(chains, 'r', row, { v: 5 }); row.v = 5;
        w._settleFieldWriteChains(chains, c, 'unknown', io);
        const e = w._openFieldWriteChains(chains, 'r', row, { v: 6 }); row.v = 6;
        w._settleFieldWriteChains(chains, d, 'ok', io);
        assert.equal(d[0].chain.ackedKnown, true, 'd was sent after c: it decides');
        settled = w._settleFieldWriteChains(chains, e, 'failed', io);
        assert.equal(row.v, 5);
    """)


# -- scene rows: duration and resolution ---------------------------------------------

def _duration_pair(first: str, second: str) -> str:
    return f"""
        const scene = {{ scene_id: 'scene', duration_frames: 720 }};
        const {{ w, reads, turns, answer }} = rowHost(scene);
        const a = w._updateSceneDurationWithinGesture(754);
        await tick();
        const b = w._updateSceneDurationWithinGesture(788);
        await tick();
        assert.equal(turns.length, 1, 'the second edit waits behind the first');
        {first}
        await tick();
        assert.equal(scene.duration_frames, 788, 'the newer paint stays while its write is pending');
        assert.equal(turns.length, 2);
        {second}
        await Promise.all([a, b]);
        await tick();
    """


def test_two_failing_duration_edits_settle_on_the_acknowledged_value_with_one_notice():
    _run(_duration_pair("turns[0].fail(httpError(409));", "turns[1].fail(httpError(409));") + """
        assert.equal(scene.duration_frames, 720);
        assert.equal(w.totalFrames, 720, 'derived state follows the settled value');
        assert.equal(said().length, 1);
        assert.match(said()[0].message, /failed — timeline restored/);
        assert.deepEqual(reads.filter((r) => r.startsWith('row_field')), [],
            'a definite failure that restored reads nothing');
    """)


@pytest.mark.parametrize("failure", ["httpError(500)", "lostReply()"])
def test_two_duration_edits_with_unknown_outcomes_restore_mark_and_read(failure):
    _run(_duration_pair(f"turns[0].fail({failure});", f"turns[1].fail({failure});") + """
        assert.equal(scene.duration_frames, 720, 'the acknowledged value, at once');
        assert.deepEqual(reads.filter((r) => r.startsWith('row_field')), ['row_field_unknown_outcome']);
        assert.equal(said().length, 1);
        assert.match(said()[0].message, /may not have saved — checking the project/);
        assert.ok(w._rowFieldWriteChains.unsettled.has('scene:scene:duration_frames'));
    """)


def test_success_then_failure_restores_the_value_the_reply_stored():
    _run(_duration_pair("turns[0].ok(answer({ duration_frames: 753 }));",
                        "turns[1].fail(httpError(409));") + """
        assert.equal(scene.duration_frames, 753, 'what the server stored, not what was sent');
        assert.equal(said().length, 1);
    """)


def test_failure_then_success_says_nothing():
    _run(_duration_pair("turns[0].fail(httpError(409));",
                        "turns[1].ok(answer({ duration_frames: 788 }));") + """
        assert.equal(scene.duration_frames, 788);
        assert.equal(said().length, 0, 'the server holds the latest value');
    """)


def test_an_unknown_outcome_then_a_definite_failure_defers():
    _run(_duration_pair("turns[0].fail(httpError(500));", "turns[1].fail(httpError(409));") + """
        assert.equal(scene.duration_frames, 788, 'no wrong restore: the first may have landed');
        assert.deepEqual(reads.filter((r) => r.startsWith('row_field')), ['row_field_rollback_deferred']);
        assert.match(said()[0].message, /refreshing from the project/);
        assert.ok(w._rowFieldWriteChains.unsettled.has('scene:scene:duration_frames'));
    """)


def test_a_marked_field_defers_its_next_failure_until_a_write_is_accepted():
    _run(_duration_pair("turns[0].fail(lostReply());", "turns[1].fail(lostReply());") + """
        assert.equal(scene.duration_frames, 720);
        const c = w._updateSceneDurationWithinGesture(800);
        await tick();
        turns[2].fail(httpError(409));
        await c; await tick();
        assert.equal(scene.duration_frames, 800, 'marked: the baseline may not be the server\\'s');
        const d = w._updateSceneDurationWithinGesture(810);
        await tick();
        turns[3].ok(answer({ duration_frames: 810 }));
        await d; await tick();
        assert.ok(!w._rowFieldWriteChains.unsettled.has('scene:scene:duration_frames'),
            'an accepted write clears the mark');
    """)


def test_a_read_that_replaces_the_scene_clears_the_mark():
    _run(_duration_pair("turns[0].fail(lostReply());", "turns[1].fail(lostReply());") + """
        const fresh = { scene_id: 'scene', duration_frames: 754 };
        w.activeScene = fresh; w.scenes = [fresh];
        const c = w._updateSceneDurationWithinGesture(800);
        await tick();
        turns[2].fail(httpError(409));
        await c; await tick();
        assert.equal(fresh.duration_frames, 754, 'a new scene object: the baseline is known');
    """)


def test_two_failing_resolution_edits_settle_on_the_acknowledged_value():
    _run("""
        const scene = { scene_id: 'scene', width: 960, height: 544 };
        const { w, reads, turns } = rowHost(scene);
        const a = w._updateSceneResolutionWithinGesture(1024, 576, { detectSelections: false });
        await tick();
        const b = w._updateSceneResolutionWithinGesture(1280, 720, { detectSelections: false });
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all([a, b]); await tick();
        assert.deepEqual([scene.width, scene.height], [960, 544]);
        assert.equal(said().length, 1);
        assert.match(said()[0].message, /^Scene resolution change failed/);
        assert.equal(notices.filter((n) => n.source === 'project-mutation-failed').length, 0,
            'the queue says nothing for a chain site');
    """)


def test_interleaved_keys_each_settle_on_their_own_acknowledged_value():
    _run("""
        const scene = { scene_id: 'scene', duration_frames: 720, width: 960, height: 544 };
        const { w, turns } = rowHost(scene);
        const pending = [w._updateSceneDurationWithinGesture(754)];
        await tick();
        pending.push(w._updateSceneResolutionWithinGesture(1024, 576, { detectSelections: false }));
        pending.push(w._updateSceneDurationWithinGesture(788));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409)); await tick();
        turns[2].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.deepEqual([scene.duration_frames, scene.width, scene.height], [720, 960, 544]);
        assert.equal(said().length, 2, 'one notice per row run');
    """)


def test_coalesced_siblings_settle_together_with_one_notice():
    _run("""
        const scene = { scene_id: 'scene', duration_frames: 720 };
        const { w, turns } = rowHost(scene);
        const pending = [w._updateSceneDurationWithinGesture(754)];
        await tick();
        pending.push(w._updateSceneDurationWithinGesture(788));
        pending.push(w._updateSceneDurationWithinGesture(800));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        assert.equal(turns.length, 2, 'three edits, two writes');
        assert.equal(turns[1].ops[0].fields.duration_frames, 800);
        turns[1].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.equal(scene.duration_frames, 720);
        assert.equal(said().length, 1);
    """)


def test_a_merged_slot_refused_before_sending_settles_on_the_acknowledged_value():
    _run("""
        const scene = { scene_id: 'scene', duration_frames: 720 };
        const { w, turns, answer } = rowHost(scene);
        const pending = [w._updateSceneDurationWithinGesture(754)];
        await tick();
        pending.push(w._updateSceneDurationWithinGesture(788));
        pending.push(w._updateSceneDurationWithinGesture(800));
        await tick();
        turns[0].ok(answer({ duration_frames: 754 })); await tick();
        turns[1].fail(Object.assign(new Error('not sent'), { notSent: true }));
        await Promise.all(pending); await tick();
        assert.equal(scene.duration_frames, 754, 'the acknowledged value, not the middle paint (788)');
    """)


def test_an_fps_write_queued_between_two_duration_edits_defers():
    _run("""
        const scene = { scene_id: 'scene', duration_frames: 720 };
        const { w, reads, turns } = rowHost(scene);
        const pending = [w._updateSceneDurationWithinGesture(754)];
        await tick();
        pending.push(w._runSceneMutation([{ type: 'update_scene_fields', fields: { fps: 30 } }],
            { key: 'scene:scene:fps', coalesce: false, refreshScenes: false,
              failureMessage: () => null }).catch(() => {}));
        pending.push(w._updateSceneDurationWithinGesture(788));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409)); await tick();
        turns[2].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.equal(scene.duration_frames, 788, 'the FPS write may have retimed it');
        assert.ok(reads.includes('row_field_rollback_deferred'));
    """)


def test_a_project_switch_mid_chain_reads_and_says_nothing_in_the_new_project():
    _run(_duration_pair("turns[0].fail(httpError(409)); w.projectDir = 'other'; w._resetRowFieldWriteState();",
                        "turns[1].fail(lostReply());") + """
        assert.equal(scene.duration_frames, 720, 'its own scene object is still put back');
        assert.deepEqual(reads.filter((r) => r.startsWith('row_field')), []);
        assert.equal(said().length, 0);
        assert.equal(w._rowFieldWriteChains, null, 'nothing reached the new project\\'s state');
    """)


def test_a_duration_limit_refusal_is_worded_once_at_its_settle():
    _run("""
        const scene = { scene_id: 'scene', duration_frames: 720 };
        const { w, turns } = rowHost(scene);
        const a = w._updateSceneDurationWithinGesture(754);
        await tick();
        turns[0].fail(httpError(400, 'duration_limit'));
        await a; await tick();
        assert.equal(scene.duration_frames, 720);
        assert.equal(said().length, 0);
        assert.equal(notices.filter((n) => /Scene duration change refused/.test(n.message)).length, 1);
    """)


# -- clip rows: role convert ---------------------------------------------------------

_CONVERT_HOST = """
    function convertHost(extra = {}) {
        const scene = { scene_id: 'scene', video_lane_count: 2, motion_driver_lane_count: 1,
            video_lane_configs: [{}, {}], motion_driver_lane_configs: [{}],
            clips: [{ clip_id: 'c1', role: 'render', track_index: 0, strength: 1, source_path: 'a.mp4' },
                    { clip_id: 'c2', role: 'render', track_index: 1, strength: 1, source_path: 'b.mp4' },
                    { clip_id: 'd0', role: 'motion_driver', track_index: 0, strength: 0.5, source_path: 'c.mp4' }],
            ...extra };
        const host = rowHost(scene);
        const { w } = host;
        w._isLaneLocked = () => false;
        w._clipTrackType = (clip) => clip.role === 'motion_driver' ? 'motion_driver' : 'video';
        w._getAssetForSourcePath = () => ({ asset_type: 'video' });
        w._defaultMotionDriverStrength = () => 0.5;
        w._isLaneHidden = () => false;
        return { scene, ...host };
    }
"""


def test_two_failing_role_converts_of_one_clip_settle_on_its_acknowledged_role():
    _run(_CONVERT_HOST + """
        const { scene, w, turns } = convertHost();
        const clip = scene.clips[0];
        const a = w._convertClipRoleWithinGesture('c1', 'motion_driver');
        await tick();
        const b = w._convertClipRoleWithinGesture('c1', 'render');
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all([a, b]); await tick();
        assert.deepEqual([clip.role, clip.track_index, clip.strength], ['render', 0, 1]);
        assert.equal(said().length, 1);
        assert.match(said()[0].message, /^Clip role change failed/);
    """)


def test_a_definite_convert_refusal_restores_the_clip_then_takes_back_its_driver_lane():
    _run(_CONVERT_HOST + """
        const { scene, w, turns } = convertHost();
        const a = w._convertClipRoleWithinGesture('c1', 'motion_driver');
        await tick();
        assert.equal(scene.motion_driver_lane_count, 2, 'the convert painted a Driver lane');
        turns[0].fail(httpError(409));
        await a; await tick();
        assert.equal(scene.clips[0].role, 'render');
        assert.equal(scene.motion_driver_lane_count, 1, 'its own empty lane is taken back');
        assert.equal(said().length, 1);
    """)


def test_two_lane_growing_converts_both_refused_leave_one_phantom_lane_and_a_read():
    _run(_CONVERT_HOST + """
        const { scene, w, reads, turns } = convertHost();
        const a = w._convertClipRoleWithinGesture('c1', 'motion_driver');
        await tick();
        const b = w._convertClipRoleWithinGesture('c2', 'motion_driver');
        await tick();
        assert.equal(scene.motion_driver_lane_count, 3);
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all([a, b]); await tick();
        assert.deepEqual(scene.clips.slice(0, 2).map((c) => c.role), ['render', 'render']);
        assert.equal(scene.motion_driver_lane_count, 2,
            'accepted residual (refinement 10): one phantom lane until the read');
        assert.ok(reads.includes('convert_clip_role_error'), 'the read that removes it');
        assert.equal(said().length, 2, 'two clips, two runs');
    """)


def test_a_queued_move_of_the_same_clip_makes_a_convert_failure_defer():
    _run(_CONVERT_HOST + """
        const { scene, w, reads, turns } = convertHost();
        const pending = [w._runSceneMutation([{ type: 'update_clip', clip_id: 'c1',
            fields: { timeline_start_frame: 5 } }], { key: 'clip:c1:move', coalesce: false,
            refreshScenes: false, failureMessage: () => null }).catch(() => {})];
        await tick();
        pending.push(w._convertClipRoleWithinGesture('c1', 'motion_driver'));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.equal(scene.clips[0].role, 'motion_driver', 'deferred to the read');
        assert.ok(reads.includes('row_field_rollback_deferred'));
        assert.match(said()[0].message, /refreshing from the project/);
    """)


# -- prompt rows -------------------------------------------------------------------

_PROMPT_HOST = """
    function promptHost(sections, extra = {}) {
        const scene = { scene_id: 'scene', prompt_sections: sections, global_channels: {},
            global_channel_docs: {}, global_attachments: [], prompt: '', ...extra };
        const host = rowHost(scene);
        const { w } = host;
        w._isPromptTrackLocked = () => false;
        w._isGlobalPromptTrackLocked = () => false;
        w._hidePromptEditor = () => {};
        w._promptPanelHandle = { refresh: () => {} };
        w._channelTemplate = () => ({ channels: [] });
        w._takePromptIdentityCreateIntents = () => [];
        w._settlePromptIdentityCreateIntents = () => {};
        w._markPromptIdentityCreatesSending = () => {};
        w._adoptPromptIdentitiesFromMutation = () => {};
        w._finalizePromptIdentityCreationHistory = () => {};
        w._discardUndoEntry = () => true;
        return { scene, ...host };
    }
    const section = (id, start, end, extra = {}) => ({ prompt_id: id, start_frame: start,
        end_frame: end, prompt: '', muted: false, channels: {}, channel_docs: {}, attachments: [],
        global_channel_exceptions: [], ...extra });
"""


def test_two_failing_range_commits_settle_on_the_acknowledged_range_while_offline():
    _run(_PROMPT_HOST + """
        const { scene, w, reads, turns } = promptHost([section('a', 0, 240), section('b', 240, 300)]);
        const a = w._updatePromptSectionWithinGesture(0, { end_frame: 230 }, { promptId: 'a' });
        await tick();
        const b = w._updatePromptSectionWithinGesture(0, { end_frame: 220 }, { promptId: 'a' });
        await tick();
        turns[0].fail(lostReply()); await tick();
        assert.equal(scene.prompt_sections[0].end_frame, 220);
        turns[1].fail(lostReply());
        const results = await Promise.all([a, b]); await tick();
        assert.equal(scene.prompt_sections[0].end_frame, 240, 'the stored range, at once');
        assert.deepEqual(results.map((r) => r.status), ['refused', 'refused'],
            'the draft keeps its text: the save reports a refusal');
        assert.equal(said().length, 0, 'the queue says it, in the draft\\'s words');
        assert.equal(notices.filter((n) => /The Prompt tool keeps your draft/.test(n.message)).length >= 1, true);
        assert.ok(reads.includes('row_field_unknown_outcome'));
    """)


def test_a_range_commit_then_a_text_save_both_failing_restore_both():
    _run(_PROMPT_HOST + """
        const { scene, w, turns } = promptHost([section('a', 0, 240,
            { channels: { visual: 'old' }, prompt: 'old' })]);
        const a = w._updatePromptSectionWithinGesture(0, { end_frame: 230 }, { promptId: 'a' });
        await tick();
        const b = w._updatePromptSectionWithinGesture(0, { channels: { visual: 'new' } }, { promptId: 'a' });
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all([a, b]); await tick();
        const row = scene.prompt_sections[0];
        assert.equal(row.end_frame, 240);
        assert.deepEqual(row.channels, { visual: 'old' }, 'the stored channels, not a recomputed merge');
        assert.equal(row.prompt, 'old', 'the stored prompt text');
    """)


def test_two_range_commits_re_sort_after_the_restore():
    _run(_PROMPT_HOST + """
        const { scene, w, turns } = promptHost([section('a', 0, 100), section('b', 100, 200)]);
        const a = w._updatePromptSectionWithinGesture(1, { start_frame: 150 }, { promptId: 'b' });
        await tick();
        turns[0].fail(httpError(409));
        await a; await tick();
        assert.deepEqual(scene.prompt_sections.map((s) => [s.prompt_id, s.start_frame]),
            [['a', 0], ['b', 100]]);
    """)


def test_the_acknowledged_value_is_the_reply_s_merged_row():
    _run(_PROMPT_HOST + """
        const { scene, w, turns, answer } = promptHost([section('a', 0, 240,
            { channels: { visual: 'v', speech: 's' } })]);
        const a = w._updatePromptSectionWithinGesture(0, { channels: { visual: 'v2' } }, { promptId: 'a' });
        await tick();
        const b = w._updatePromptSectionWithinGesture(0, { channels: { visual: 'v3' } }, { promptId: 'a' });
        await tick();
        const stored = section('a', 0, 240, { channels: { visual: 'v2', speech: 's' }, prompt: 'stored' });
        turns[0].ok({ payload: { scene: { ...structuredClone(scene), prompt_sections: [stored] } } });
        await tick();
        turns[1].fail(httpError(409));
        await Promise.all([a, b]); await tick();
        const row = scene.prompt_sections[0];
        assert.deepEqual(row.channels, { visual: 'v2', speech: 's' });
        assert.equal(row.prompt, 'stored');
    """)


def test_an_fps_write_between_range_commits_defers():
    _run(_PROMPT_HOST + """
        const { scene, w, turns } = promptHost([section('a', 0, 240)]);
        const pending = [w._updatePromptSectionWithinGesture(0, { end_frame: 230 }, { promptId: 'a' })];
        await tick();
        pending.push(w._runSceneMutation([{ type: 'update_scene_fields', fields: { fps: 30 } }],
            { key: 'scene:scene:fps', coalesce: false, refreshScenes: false,
              failureMessage: () => null }).catch(() => {}));
        pending.push(w._updatePromptSectionWithinGesture(0, { end_frame: 220 }, { promptId: 'a' }));
        await tick();
        for (const turn of [0, 1, 2]) { turns[turn].fail(httpError(409)); await tick(); }
        await Promise.all(pending); await tick();
        assert.equal(scene.prompt_sections[0].end_frame, 220, 'the FPS write may have retimed it');
    """)


def test_a_global_save_with_a_queued_global_prompt_edit_defers():
    _run(_PROMPT_HOST + """
        const { textPromptDocument } = await import('./web/js/prompt_context_chips.js');
        const { scene, w, reads, turns } = promptHost([], { global_channels: { visual: 'g' },
            global_channel_docs: { visual: textPromptDocument('g') } });
        const pending = [w._runSceneMutation([{ type: 'update_scene_fields',
            fields: { prompt_edit: { documents: {}, attachments: {} } } }],
            { key: 'prompt:scene:apply:1', coalesce: false, refreshScenes: false,
              failureMessage: () => null }).catch(() => {})];
        await tick();
        pending.push(w._updateSceneGlobalContextWithinGesture({ visual: 'g2' },
            { visual: textPromptDocument('g2') }, []));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.equal(scene.global_channels.visual, 'g2', 'deferred to the read');
        assert.ok(reads.includes('row_field_rollback_deferred'));
    """)


def test_a_failed_global_save_restores_the_stored_prompt_text():
    _run(_PROMPT_HOST + """
        const { textPromptDocument } = await import('./web/js/prompt_context_chips.js');
        const { scene, w, turns } = promptHost([], { global_channels: { visual: 'g' },
            global_channel_docs: { visual: textPromptDocument('g') }, prompt: 'stored differently' });
        const a = w._updateSceneGlobalContextWithinGesture({ visual: 'g2' },
            { visual: textPromptDocument('g2') }, []);
        await tick();
        turns[0].fail(httpError(409));
        await a; await tick();
        assert.equal(scene.global_channels.visual, 'g');
        assert.equal(scene.prompt, 'stored differently', 'not recomputed from the channels');
    """)


# -- Writing Apply -------------------------------------------------------------------

_APPLY_HOST = """
    function applyHost(extra = {}) {
        const host = promptHost([section('a', 0, 754, { channels: { visual: 'one' } }),
            section('b', 754, 800), section('c', 800, 900)], { duration_frames: 900, ...extra });
        const { w } = host;
        w._settings = {};
        w._promptChangeSeq = () => 0;
        w._holdRemotePromptNotices = () => () => {};
        w._reportPromptApplyReplaced = () => null;
        w._promptSectionsReplacementGuard = () => ({});
        w._newLocalItemId = (kind) => `${kind}-new`;
        w._commitUndoEntry = () => {};
        w._fetchScenes = async () => { host.ungated = (host.ungated || 0) + 1; return true; };
        return host;
    }
    const twoSections = () => ({ global_channels: { visual: 'g' }, global_channel_docs: {},
        sections: [section('x', 0, 450), section('y', 450, 1200)], extendDurationTo: 1200,
        source_fps: 24 });
"""


def test_a_refused_apply_and_extend_puts_everything_back_with_one_notice_and_no_ungated_read():
    _run(_PROMPT_HOST + _APPLY_HOST + """
        const host = applyHost();
        const { scene, w, turns } = host;
        const before = scene.prompt_sections;
        const applied = w._applyPromptSetupWithinGesture(null, twoSections());
        await tick();
        assert.equal(scene.prompt_sections.length, 2);
        assert.equal(scene.duration_frames, 1200);
        turns[0].fail(httpError(409, 'probe_refused'));
        assert.equal(await applied, false); await tick();
        assert.equal(scene.prompt_sections, before, 'the pre-image, the same rows');
        assert.equal(scene.duration_frames, 900);
        assert.equal(w.totalFrames, 900);
        const applyNotices = notices.filter((n) => n.source === 'prompt-apply-refused');
        assert.equal(applyNotices.length, 1);
        assert.match(applyNotices[0].message, /The timeline was restored\\.$/);
        assert.equal(notices.filter((n) => n.source === 'project-mutation-failed').length, 0);
        assert.equal(host.ungated || 0, 0, 'no ungated read');
    """)


def test_a_refused_apply_with_a_later_queued_prompt_edit_defers():
    _run(_PROMPT_HOST + _APPLY_HOST + """
        const host = applyHost();
        const { scene, w, turns } = host;
        const applied = w._applyPromptSetupWithinGesture(null, twoSections());
        await tick();
        const later = w._updatePromptSectionWithinGesture(0, { end_frame: 400 }, { promptId: 'x' });
        await tick();
        turns[0].fail(httpError(409));
        assert.equal(await applied, false); await tick();
        assert.equal(scene.prompt_sections.length, 2, 'a later prompt edit is pending: defer');
        assert.equal(scene.duration_frames, 1200, 'the duration defers with the sections');
        assert.equal(w.totalFrames, 1200);
        assert.equal(said().length, 0, 'one notice: the Apply site says it');
        assert.match(notices.find((n) => n.source === 'prompt-apply-refused').message,
            /Refreshing from the project\\.$/);
        turns[1].fail(httpError(409)); await later;
    """)


def test_a_refused_apply_with_an_earlier_section_save_in_flight_defers():
    _run(_PROMPT_HOST + _APPLY_HOST + """
        const host = applyHost();
        const { scene, w, turns } = host;
        const earlier = w._updatePromptSectionWithinGesture(0, { end_frame: 700 }, { promptId: 'a' });
        await tick();
        const applied = w._applyPromptSetupWithinGesture(null, twoSections());
        await tick();
        turns[0].ok({ payload: { scene: structuredClone(scene) } }); await tick();
        turns[1].fail(httpError(409));
        assert.equal(await applied, false); await earlier; await tick();
        assert.equal(scene.prompt_sections.length, 2, 'the pre-image was not trusted');
    """)


def test_an_apply_with_an_unknown_outcome_restores_nothing_and_reads():
    _run(_PROMPT_HOST + _APPLY_HOST + """
        const host = applyHost();
        const { scene, w, reads, turns } = host;
        const applied = w._applyPromptSetupWithinGesture(null, twoSections());
        await tick();
        turns[0].fail(lostReply());
        assert.equal(await applied, false); await tick();
        assert.equal(scene.prompt_sections.length, 2, 'the paint stays: the read decides');
        assert.equal(scene.duration_frames, 1200, 'never half-restored');
        assert.ok(reads.includes('row_field_rollback_deferred'), 'the duration chain defers and reads');
        assert.match(notices.find((n) => n.source === 'prompt-apply-refused').message,
            /may not have saved — checking the project/);
        assert.equal(host.ungated || 0, 0);
    """)


# -- the rest of section 5 -----------------------------------------------------------

def test_rollback_prompt_physical_attachment_reads_the_route_code_from_the_payload():
    _run("""
        const { rollbackPromptPhysicalAttachment } = await import('./web/js/editor_prompt_panel.js');
        let reads = 0;
        const host = {
            _mutateReferences: async () => { throw Object.assign(new Error('changed'),
                { status: 409, payload: { code: 'identity_mismatch' } }); },
            _fetchReferences: async () => { reads += 1; return true; },
            _references: [],
        };
        await assert.rejects(rollbackPromptPhysicalAttachment(host,
            { referenceOperations: [{ member_id: 'm', fields: { handle: 'a' }, expected: { handle: 'b' } }] }),
            /changed elsewhere/);
        assert.equal(reads, 0, 'identity_mismatch is recognized without the forced Library read');
    """)


def test_every_operation_type_the_client_sends_is_classified_by_every_kind():
    _run("""
        const { SCENE_MUTATION_COALESCING } = await import('./web/js/scene_mutation_coalescing.js');
        const w = makeWidget();
        const unclassified = [];
        for (const type of Object.keys(SCENE_MUTATION_COALESCING)) {
            for (const [kind, field] of [['scene', 'duration_frames'], ['clip', 'role'],
                    ['clip', 'timeline_end_frame'], ['audio', 'timeline_start_frame'],
                    ['reference', 'start_frame'],
                    ['prompt', 'start_frame'], ['global', 'prompt']]) {
                if (w._rowFieldOperationMoves(kind, { type }, 'row', field) === undefined) {
                    unclassified.push(`${kind}:${type}`);
                }
            }
        }
        assert.deepEqual(unclassified, []);
    """)


def test_the_five_error_paths_send_no_ungated_read():
    source = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    for reason in ("delete_lane_items_error", "delete_prompt_error", "move_guide_error",
                   "add_guide_error", "delete_items_error"):
        assert f'reason: "{reason}"' not in source, reason


def test_the_reference_lane_move_retries_a_read_the_network_refused():
    source = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    block = source[source.index('reason: "reference_lane_move_error"') - 200:
                   source.index('reason: "reference_lane_move_error"') + 300]
    assert "reportTransportFailure: true" in block
    assert re.search(r"SCENE_READ_TRANSPORT_FAILED\) this\._armSceneHealRetry\(\)", block)


def test_the_row_field_state_is_replaced_on_project_change_and_destroy():
    widget = (ROOT / "web" / "js" / "editor_widget.js").read_text(encoding="utf-8")
    update = widget.split("    updateProject(projectDir) {", 1)[1].split("\n    }\n", 1)[0]
    destroy = widget.split("    destroy() {", 1)[1].split("\n    }\n", 1)[0]
    assert "this._resetRowFieldWriteState();" in update
    assert "this._resetRowFieldWriteState();" in destroy


# -- audit fixes (Rollback Phase 1 implementation audit) -------------------------------

def test_a_chain_that_outlives_its_scene_object_defers_instead_of_restoring_an_old_value():
    """Audit #1: a read replaced the scene while a duration write was in flight
    (another window had set 900). The chain's acknowledged value (720) describes
    the old object; restoring it onto the new one would show a value the server
    no longer holds."""
    _run("""
        const scene = { scene_id: 'scene', duration_frames: 720 };
        const { w, reads, turns } = rowHost(scene);
        const a = w._updateSceneDurationWithinGesture(754);
        await tick();
        const fresh = { scene_id: 'scene', duration_frames: 900 };
        w.activeScene = fresh; w.scenes = [fresh];
        const b = w._updateSceneDurationWithinGesture(788);
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all([a, b]); await tick();
        assert.equal(fresh.duration_frames, 788, 'not 720, read from the old object');
        assert.ok(reads.includes('row_field_rollback_deferred'));
        assert.match(said()[0].message, /refreshing from the project/);
    """)


def test_a_duration_write_queued_ahead_does_not_hold_back_a_range_restore():
    """Audit #4: a duration write never moves a section's range on the server."""
    _run(_PROMPT_HOST + """
        const { scene, w, turns } = promptHost([section('a', 0, 240)], { duration_frames: 900 });
        const pending = [w._updateSceneDurationWithinGesture(1000)];
        await tick();
        pending.push(w._updatePromptSectionWithinGesture(0, { end_frame: 230 }, { promptId: 'a' }));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.equal(scene.prompt_sections[0].end_frame, 240, 'restored at once');
    """)


def test_a_lost_apply_reply_is_never_guessed_past_by_a_later_duration_edit():
    """Audit #3: Apply & Extend loses its reply, then a duration edit loses its
    own. Guessing the duration back while Apply's sections stay painted would
    half-restore the Apply."""
    _run(_PROMPT_HOST + _APPLY_HOST + """
        const host = applyHost();
        const { scene, w, turns } = host;
        const applied = w._applyPromptSetupWithinGesture(null, twoSections());
        await tick();
        const later = w._updateSceneDurationWithinGesture(1300);
        await tick();
        turns[0].fail(lostReply());
        assert.equal(await applied, false); await tick();
        turns[1].fail(lostReply());
        await later; await tick();
        assert.equal(scene.prompt_sections.length, 2);
        assert.equal(scene.duration_frames, 1300, 'not guessed back past the Apply');
        // It restored nothing and reads: "checking", never "restored".
        assert.match(said()[0].message, /may not have saved — checking the project/);
    """)


@pytest.mark.parametrize(("key", "defers"), [
    ("project:queue:add:x", False),
    ("references:1", True),
])
def test_only_a_render_queue_write_is_neutral_among_writes_without_a_scene(key, defers):
    """Audit #5: a write with operations but no scene is not neutral by accident."""
    _run(f"""
        const scene = {{ scene_id: 'scene', duration_frames: 720 }};
        const {{ w, turns }} = rowHost(scene);
        const pending = [w._queueProjectMutation({{ key: {key!r}, coalesce: false,
            refreshScenes: false, failureMessage: () => null,
            intent: {{ operations: [{{ type: 'delete_job', job_id: 'j' }}] }},
            run: () => new Promise((resolve) => {{ turns.push({{ ok: resolve }}); }}) }})];
        await tick();
        pending.push(w._updateSceneDurationWithinGesture(754));
        await tick();
        turns[0].ok({{ payload: {{}} }}); await tick();
        turns[1].fail(httpError(409));
        await Promise.all(pending); await tick();
        assert.equal(scene.duration_frames, {754 if defers else 720});
    """)


def test_a_convert_refused_as_history_lane_unresolvable_takes_back_its_lane_too():
    """Audit #6: the clip and its lane paint read the outcome the same way."""
    _run(_CONVERT_HOST + """
        const { scene, w, turns } = convertHost();
        const a = w._convertClipRoleWithinGesture('c1', 'motion_driver');
        await tick();
        assert.equal(scene.motion_driver_lane_count, 2);
        turns[0].fail(Object.assign(new Error('unresolvable'), { code: 'history_lane_unresolvable' }));
        await a; await tick();
        assert.equal(scene.clips[0].role, 'render');
        assert.equal(scene.motion_driver_lane_count, 1, 'no phantom lane');
    """)


# -- trims (validation fixes Phase 3) --------------------------------------------------

_TRIM_HOST = r"""
    const TRIM_FIELDS = ['timeline_start_frame', 'timeline_end_frame', 'source_in_frame',
        'source_out_frame', 'start_frame', 'end_frame'];
    function trimHost(extra = {}) {
        const scene = { scene_id: 'scene', duration_frames: 300,
            clips: [{ clip_id: 'c1', role: 'render', track_index: 0, timeline_start_frame: 0,
                timeline_end_frame: 100, source_in_frame: 10, source_out_frame: 110 },
                { clip_id: 'c2', role: 'render', track_index: 0, timeline_start_frame: 150,
                timeline_end_frame: 200, source_out_frame: 50 }],
            audio_tracks: [{ track_id: 'a1', lane_index: 0, timeline_start_frame: 0,
                timeline_end_frame: 100, source_in_frame: 0 }],
            prompt_sections: [section('p1', 0, 100), section('p2', 100, 200)],
            reference_items: [{ reference_item_id: 'r1', lane_index: 0, start_frame: 0,
                end_frame: 100, members: [] }],
            ...extra };
        const host = rowHost(scene);
        const { w } = host;
        w._shouldApplyLinked = () => false;
        w._isPromptTrackLocked = () => false;
        w._discardUnstampableUndoEntry = () => true;
        w._notifyStalePromptEntry = () => {};
        return { scene, ...host };
    }
    const LISTS = { clip: ['clips', 'clip_id'], audio: ['audio_tracks', 'track_id'],
        prompt: ['prompt_sections', 'prompt_id'], reference: ['reference_items', 'reference_item_id'] };
    function rowOf(scene, type, id) {
        const [list, idField] = LISTS[type];
        return scene[list].find((row) => row[idField] === id);
    }
    // What the drag does: note the stored fields, paint, then commit at mouseup.
    function trim(w, scene, type, id, patch) {
        const data = rowOf(scene, type, id);
        const sourceLess = type === 'prompt' || type === 'reference';
        const origStart = sourceLess ? data.start_frame : data.timeline_start_frame;
        const origEnd = sourceLess ? data.end_frame : data.timeline_end_frame;
        const origFields = Object.fromEntries(TRIM_FIELDS.filter((name) => name in data)
            .map((name) => [name, data[name]]));
        Object.assign(data, patch);
        return w._commitTrim({ type, id, data, edge: 'right', origStart, origEnd,
            origStoredEnd: origEnd, origFields, historyEntry: null });
    }
    const queueSaid = () => notices.filter((n) => n.source === 'project-mutation-failed');
    const PATCHES = { clip: ['c1', { timeline_end_frame: 80, source_out_frame: 90 }],
        audio: ['a1', { timeline_start_frame: 20, source_in_frame: 20 }],
        prompt: ['p1', { end_frame: 80 }], reference: ['r1', { end_frame: 80 }] };
"""

_TRIM_KINDS = ["clip", "audio", "prompt", "reference"]


@pytest.mark.parametrize("kind", _TRIM_KINDS)
def test_a_refused_trim_restores_the_stored_edge_with_one_notice(kind):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, reads, turns }} = trimHost();
        const [id, patch] = PATCHES[{kind!r}];
        const before = structuredClone(rowOf(scene, {kind!r}, id));
        const done = trim(w, scene, {kind!r}, id, patch);
        await tick();
        assert.equal(turns.length, 1);
        turns[0].fail(httpError(409, 'project_version_conflict'));
        await done; await tick();
        assert.deepEqual(rowOf(scene, {kind!r}, id), before);
        assert.equal(said().length, 1);
        assert.match(said()[0].message, /^Trim failed — timeline restored/);
        assert.equal(queueSaid().length, 0, 'told once, by the chain');
        assert.deepEqual(reads.filter((r) => r.startsWith('row_field') || r.startsWith('trim_')), ['trim_refused'],
            'restored at once; the one gated read brings what made it refuse (audit finding 2)');
    """)


@pytest.mark.parametrize("kind", _TRIM_KINDS)
def test_two_sequential_failed_trims_restore_the_acknowledged_edge(kind):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, turns }} = trimHost();
        const [id, patch] = PATCHES[{kind!r}];
        const before = structuredClone(rowOf(scene, {kind!r}, id));
        const first = trim(w, scene, {kind!r}, id, patch);
        await tick();
        // The second trim starts from the first's paint, as the timeline shows it.
        const further = Object.fromEntries(Object.entries(patch).map(([k, v]) => [k, v - 5]));
        const second = trim(w, scene, {kind!r}, id, further);
        await tick();
        turns[0].fail(httpError(409, 'project_version_conflict')); await tick();
        assert.deepEqual(Object.fromEntries(Object.keys(further).map((k) =>
            [k, rowOf(scene, {kind!r}, id)[k]])), further, 'the newer paint stays while it is pending');
        turns[1].fail(httpError(409, 'project_version_conflict'));
        await Promise.all([first, second]); await tick();
        assert.deepEqual(rowOf(scene, {kind!r}, id), before,
            'the stored edge, never the first trim\\'s paint');
        assert.equal(said().length, 1);
    """)


@pytest.mark.parametrize("kind", _TRIM_KINDS)
def test_a_success_then_a_failure_restores_the_edge_the_reply_stored(kind):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, turns, answer }} = trimHost();
        const [id, patch] = PATCHES[{kind!r}];
        const first = trim(w, scene, {kind!r}, id, patch);
        await tick();
        const further = Object.fromEntries(Object.entries(patch).map(([k, v]) => [k, v - 5]));
        const second = trim(w, scene, {kind!r}, id, further);
        await tick();
        // The server stored one frame off what was sent (it clamps), as a reply can.
        const [list, idField] = LISTS[{kind!r}];
        const stored = Object.fromEntries(Object.entries(patch).map(([k, v]) => [k, v + 1]));
        const reply = answer({{}});
        const storedRow = reply.payload.scene[list].find((row) => row[idField] === id);
        Object.assign(storedRow, stored);
        turns[0].ok(reply); await tick();
        turns[1].fail(httpError(409, 'project_version_conflict'));
        await Promise.all([first, second]); await tick();
        for (const [k, v] of Object.entries(stored)) assert.equal(rowOf(scene, {kind!r}, id)[k], v, k);
    """)


@pytest.mark.parametrize(("kind", "blocker"), [
    ("clip", "{ type: 'update_clip', clip_id: 'c1', fields: { timeline_start_frame: 5 } }"),
    ("clip", "{ type: 'update_scene_fields', fields: { fps: 30 } }"),
    ("audio", "{ type: 'update_clip', clip_id: 'c2', apply_linked: true, fields: { timeline_start_frame: 155 } }"),
    ("audio", "{ type: 'set_lane_count', lane_type: 'audio', count: 2 }"),
    ("prompt", "{ type: 'delete_prompt_section', index: 1 }"),
    ("reference", "{ type: 'update_reference_item', reference_item_id: 'r1', fields: { start_frame: 5 } }"),
    ("reference", "{ type: 'bulk_delete_items', items: [{ type: 'reference', id: 'r1' }] }"),
])
def test_a_trim_behind_a_pending_write_that_can_move_its_row_defers(kind, blocker):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, reads, turns }} = trimHost();
        const [id, patch] = PATCHES[{kind!r}];
        const pending = [w._runSceneMutation([{blocker}], {{ key: 'other', coalesce: false,
            refreshScenes: false, failureMessage: () => null }}).catch(() => {{}})];
        await tick();
        pending.push(trim(w, scene, {kind!r}, id, patch));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409, 'project_version_conflict'));
        await Promise.all(pending); await tick();
        for (const [k, v] of Object.entries(patch)) {{
            assert.equal(rowOf(scene, {kind!r}, id)[k], v, 'deferred to the read: ' + k);
        }}
        assert.ok(reads.includes('row_field_rollback_deferred'));
        assert.match(said()[0].message, /^Trim failed — refreshing from the project/);
    """)


@pytest.mark.parametrize(("kind", "neutral"), [
    ("clip", "{ type: 'update_scene_fields', fields: { duration_frames: 400 } }"),
    ("audio", "{ type: 'update_clip', clip_id: 'c2', fields: { timeline_start_frame: 155 } }"),
    ("reference", "{ type: 'update_lane_config', lane_type: 'reference', lane_index: 0, fields: { locked: false } }"),
])
def test_a_write_that_cannot_move_the_row_does_not_hold_back_the_restore(kind, neutral):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, turns }} = trimHost();
        const [id, patch] = PATCHES[{kind!r}];
        const before = structuredClone(rowOf(scene, {kind!r}, id));
        const pending = [w._runSceneMutation([{neutral}], {{ key: 'other', coalesce: false,
            refreshScenes: false, failureMessage: () => null }}).catch(() => {{}})];
        await tick();
        pending.push(trim(w, scene, {kind!r}, id, patch));
        await tick();
        turns[0].fail(httpError(409)); await tick();
        turns[1].fail(httpError(409, 'project_version_conflict'));
        await Promise.all(pending); await tick();
        assert.deepEqual(rowOf(scene, {kind!r}, id), before);
    """)


def test_an_added_source_in_frame_is_deleted_by_the_restore():
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, turns } = trimHost();
        const clip = rowOf(scene, 'clip', 'c2');
        assert.ok(!('source_in_frame' in clip));
        const done = trim(w, scene, 'clip', 'c2', { timeline_start_frame: 160, source_in_frame: 10 });
        await tick();
        assert.equal(turns[0].ops[0].fields.source_in_frame, 10);
        turns[0].fail(httpError(409, 'project_version_conflict'));
        await done; await tick();
        assert.ok(!('source_in_frame' in clip), 'the field the drag added is deleted');
        assert.equal(clip.timeline_start_frame, 150);
    """)


@pytest.mark.parametrize("exit", ["locked", "gone"])
def test_an_early_return_restores_the_paint_and_sends_nothing(exit):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, turns }} = trimHost();
        const row = rowOf(scene, 'prompt', 'p1');
        if ({exit!r} === 'locked') w._isPromptTrackLocked = () => true;
        else w._promptSectionIndexById = () => -1;
        await trim(w, scene, 'prompt', 'p1', {{ end_frame: 80 }});
        await tick();
        assert.equal(turns.length, 0, 'nothing sent');
        assert.equal(row.end_frame, 100, 'the drag\\'s paint goes back');
        assert.equal(said().length, 0);
    """)


@pytest.mark.parametrize(("code", "message"), [
    ("track_locked", "Lane is locked"),
    ("lane_collision", "Clip would overlap another clip on the lane"),
    ("invalid_range", "Clip range is invalid"),
])
def test_a_refusal_the_server_explains_is_told_once_in_its_words(code, message):
    _run(_PROMPT_HOST + _TRIM_HOST + f"""
        const {{ scene, w, turns }} = trimHost();
        const clip = rowOf(scene, 'clip', 'c1');
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].fail(Object.assign(new Error({message!r}), {{ status: 409,
            payload: {{ code: {code!r}, error: {message!r} }} }}));
        await done; await tick();
        assert.equal(clip.timeline_end_frame, 100, 'restored');
        assert.deepEqual(queueSaid().map((n) => [n.tier, n.message]), [['warning', {message!r}]]);
        assert.equal(said().length, 0, 'the chain says nothing more');
    """)


def test_a_trim_that_loses_its_reply_restores_marks_and_reads_without_its_own_notice():
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, reads, turns } = trimHost();
        const clip = rowOf(scene, 'clip', 'c1');
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        // The receipt resolver ends unresolved and has told it once.
        turns[0].fail(Object.assign(new Error('reply lost'), { receiptUnresolved: true, replyLostTold: true }));
        await done; await tick();
        assert.equal(clip.timeline_end_frame, 100, 'the acknowledged edge, at once');
        assert.ok(reads.includes('row_field_unknown_outcome'));
        assert.equal(said().length, 0, 'the resolver\\'s warning is the one notice');
        assert.equal(queueSaid().length, 0);
        // Still offline: the next trim of the same edge loses its reply too and
        // guesses again rather than staying painted until a read lands.
        const again = trim(w, scene, 'clip', 'c1', { timeline_end_frame: 70, source_out_frame: 80 });
        await tick();
        turns[1].fail(Object.assign(new Error('reply lost'), { receiptUnresolved: true, replyLostTold: true }));
        await again; await tick();
        assert.equal(clip.timeline_end_frame, 100);
        assert.equal(said().length, 0);
    """)


def test_a_definite_refusal_after_a_lost_reply_still_defers():
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, reads, turns } = trimHost();
        const clip = rowOf(scene, 'clip', 'c1');
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].fail(Object.assign(new Error('reply lost'), { receiptUnresolved: true, replyLostTold: true }));
        await done; await tick();
        const again = trim(w, scene, 'clip', 'c1', { timeline_end_frame: 70, source_out_frame: 80 });
        await tick();
        turns[1].fail(httpError(409, 'project_version_conflict'));
        await again; await tick();
        assert.equal(clip.timeline_end_frame, 70,
            'the first trim may have landed: a definite refusal is no evidence of 100');
        assert.ok(reads.includes('row_field_rollback_deferred'));
    """)


def test_a_trim_that_saves_is_reconciled_after_its_settle():
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, turns, answer } = trimHost();
        const order = [];
        const settle = w._settleRowFieldChains.bind(w);
        w._settleRowFieldChains = (...args) => { order.push('settle'); return settle(...args); };
        w._reconcileActiveSceneFromMutation = () => { order.push('reconcile'); return true; };
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].ok(answer({}));
        await done; await tick();
        assert.deepEqual(order, ['settle', 'reconcile']);
        assert.equal(said().length, 0);
        assert.equal(w._rowFieldWriteChains.chains.size, 0, 'no chain left open');
    """)


def test_a_role_change_failure_is_told_when_a_trim_of_the_same_clip_saves():
    """Audit finding 1: each site on a row is told its own failure. A role change
    that fails while a trim of the same clip is queued is told when the row goes
    idle, even though the trim (the row's last write) saved."""
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, turns, answer } = trimHost();
        const clip = rowOf(scene, 'clip', 'c1');
        const chains = w._openRowFieldChains('clip', scene, 'scene:clip:c1', 'c1', clip,
            { strength: 0.5 }, { ownKey: 'clip:c1:role' });
        clip.strength = 0.5;
        let roleErr = null;
        const role = w._runSceneMutation([{ type: 'update_clip', clip_id: 'c1', fields: { strength: 0.5 } }],
            { key: 'clip:c1:role', coalesce: false, refreshScenes: false, failureMessage: () => null })
            .catch((e) => { roleErr = e; });
        await tick();
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].fail(httpError(409, 'project_version_conflict'));
        await role; await tick();
        w._settleRowFieldChains(chains, { result: undefined, error: roleErr }, {
            isLive: () => true, read: (f) => clip[f], write: (f, v) => { clip[f] = v; },
            label: 'Clip role change' });
        assert.equal(said().length, 0, 'the row still has the trim in flight');
        turns[1].ok(answer({}));
        await done; await tick();
        assert.deepEqual(said().map((n) => n.message), ['Clip role change failed — timeline restored.']);
    """)


def test_a_trim_failure_is_told_when_a_text_save_of_the_same_section_saves():
    """Audit finding 1: a refused trim of a prompt section is told when a later
    save of the section's text (another site, other fields) succeeds."""
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, turns, answer } = trimHost();
        const sec = rowOf(scene, 'prompt', 'p1');
        const done = trim(w, scene, 'prompt', 'p1', { end_frame: 80 });
        await tick();
        const chains = w._openRowFieldChains('prompt', scene, 'scene:prompt:p1', 'p1', sec,
            { prompt: 'new' }, { ownKey: 'prompt:scene:p1:fields' });
        sec.prompt = 'new';
        const save = w._runSceneMutation([{ type: 'update_scene_fields', fields: { name: 'x' } }],
            { key: 'prompt:scene:p1:fields', coalesce: false, refreshScenes: false, failureMessage: () => null });
        await tick();
        turns[0].fail(httpError(409, 'project_version_conflict'));
        await done; await tick();
        assert.equal(sec.end_frame, 100, 'restored at once');
        assert.equal(said().length, 0, 'told when the row is idle');
        turns[1].ok(answer({}));
        const reply = await save; await tick();
        w._settleRowFieldChains(chains, { result: reply }, {
            isLive: () => true, read: (f) => sec[f], write: (f, v) => { sec[f] = v; } });
        assert.deepEqual(said().map((n) => n.message), ['Trim failed — timeline restored.']);
    """)


def test_a_trim_failure_is_not_told_when_a_later_save_of_the_same_field_saves():
    """The server holds the author's latest value for the field the trim failed
    on, written by the prompt panel: nothing to tell, and nothing restored."""
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, turns, answer } = trimHost();
        const sec = rowOf(scene, 'prompt', 'p1');
        const done = trim(w, scene, 'prompt', 'p1', { end_frame: 80 });
        await tick();
        const chains = w._openRowFieldChains('prompt', scene, 'scene:prompt:p1', 'p1', sec,
            { end_frame: 90 }, { ownKey: 'prompt:scene:p1:fields' });
        sec.end_frame = 90;
        const save = w._runSceneMutation([{ type: 'update_prompt_section', prompt_id: 'p1', fields: { end_frame: 90 } }],
            { key: 'prompt:scene:p1:fields', coalesce: false, refreshScenes: false, failureMessage: () => null });
        await tick();
        turns[0].fail(httpError(409, 'project_version_conflict'));
        await done; await tick();
        assert.equal(sec.end_frame, 90, 'a later write of the field is in flight');
        turns[1].ok(answer({ prompt_sections: [section('p1', 0, 90), section('p2', 100, 200)] }));
        const reply = await save; await tick();
        w._settleRowFieldChains(chains, { result: reply }, {
            isLive: () => true, read: (f) => sec[f], write: (f, v) => { sec[f] = v; },
            acknowledged: (f) => reply?.scene?.prompt_sections?.find((s) => s.prompt_id === 'p1')?.[f] });
        assert.equal(sec.end_frame, 90);
        assert.equal(said().length, 0);
    """)


def test_a_trim_refused_because_its_clip_is_gone_restores_and_reads_the_scene():
    """Audit finding 2: a definite refusal can mean the timeline is stale (the
    clip was deleted on another server, which sends this page no update). The
    edge goes back at once and one gated scenes read brings the deletion."""
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, reads, turns } = trimHost();
        const clip = rowOf(scene, 'clip', 'c1');
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].fail(httpError(404, 'item_not_found'));
        await done; await tick();
        assert.equal(clip.timeline_end_frame, 100);
        assert.deepEqual(reads.filter((r) => r.startsWith('trim_') || r.startsWith('row_field')), ['trim_refused']);
    """)


def test_a_busy_project_is_a_definite_failure_not_an_unknown_one():
    """Audit finding 4: the project-busy 503 publishes nothing (`isUnknownWriteOutcome`),
    so a trim it refuses restores and says it failed; it does not guess, mark
    or say it may not have saved."""
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, reads, turns } = trimHost();
        const clip = rowOf(scene, 'clip', 'c1');
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].fail(httpError(503, 'project_busy'));
        await done; await tick();
        assert.equal(clip.timeline_end_frame, 100);
        assert.deepEqual(said().map((n) => n.message), ['Trim failed — timeline restored.']);
        assert.equal(w._rowFieldWriteChains.unsettled.size, 0, 'nothing marked unknown');
        assert.ok(!reads.includes('row_field_unknown_outcome'));
    """)


def test_a_trim_whose_reconcile_throws_reads_the_scene_instead_of_failing_silently():
    """Audit finding 6: the drag's caller swallows a rejection, so a settle or
    reconcile that throws arms the gated scenes read."""
    _run(_PROMPT_HOST + _TRIM_HOST + """
        const { scene, w, reads, turns, answer } = trimHost();
        w._reconcileActiveSceneFromMutation = () => { throw new Error('boom'); };
        const done = trim(w, scene, 'clip', 'c1', PATCHES.clip[1]);
        await tick();
        turns[0].ok(answer({}));
        await done; await tick();
        assert.ok(reads.includes('trim_settle_error'));
        assert.equal(w._rowFieldWriteChains.chains.size, 0, 'the chain settled before the throw');
    """)
