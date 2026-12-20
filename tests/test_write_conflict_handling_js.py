"""The converted browser writes, run with a stubbed `fetch` (write pipeline Phase 5).

The runtime half of the conflict-handling tripwire: each gesture Phase 5 moved onto
the shared handling is driven on the real `EditorWidget` / `EditorNodeController`
code with the real `api_client.js`. Every mutating project request carries the
`X-Sonder-Write-Path: shared` marker; a first-attempt `409 project_version_conflict` is
healed and resent once and lands; a code-less 409 comes back as a usage `conflict`; a
coded refusal is thrown with its code; Add Frame to Guides never falls back to the
extract after a refusal of a send that may have published an image.
"""
from pathlib import Path

from test_project_mutation_queue import _run_gesture_node

ROOT = Path(__file__).resolve().parents[1]

STUB = """
        const requests = [], replies = [];
        globalThis.fetch = async (url, init = {}) => {
            const method = String(init.method || 'GET').toUpperCase();
            const headers = new Headers(init.headers || {});
            requests.push({ url: String(url), method, marker: headers.get('X-Sonder-Write-Path'),
                attempt: headers.get('X-Sonder-Gesture-Attempt'),
                body: typeof init.body === 'string' ? JSON.parse(init.body) : init.body });
            if (method === 'GET') {
                return new Response(JSON.stringify({ assets: [], folders: [], scenes: [], modified_at: 'v99' }),
                    { status: 200 });
            }
            const next = replies.shift();
            if (next === undefined) throw new Error(`unscripted ${method} ${url}`);
            if (next === 'network') throw new TypeError('Failed to fetch');
            const [status, body] = next;
            return new Response(JSON.stringify(body), { status });
        };
        const stale = [409, { code: 'project_version_conflict', actual_modified_at: 'v5', error: 'stale' }];
        const writesOf = () => requests.filter((r) => r.method !== 'GET');
        const projectWrites = () => writesOf().filter((r) => r.url.includes('/sonder-editor/project/'));
        const expectStaleOnceThenLanded = (label, count = 2) => {
            const sent = projectWrites();
            assert.equal(sent.length, count, `${label}: ${JSON.stringify(sent.map((r) => r.method + ' ' + r.url))}`);
            for (const r of sent) assert.equal(r.marker, 'shared', `${label}: ${r.method} ${r.url}`);
            assert.deepEqual(sent.slice(-2).map((r) => r.attempt), ['1', '2'], label);
            requests.length = 0;
        };
"""

FULLSCREEN = STUB + """
        const w = makeWidget();
        w.assets = { image: [{ asset_id: 'a', path: 'media/a.png', asset_type: 'image', name: 'a',
            favorite: false, folder: 'Shots', trashed_at: '', trash_previous_folder: '' }] };
        w._pathToAsset = { 'media/a.png': w.assets.image[0] };
        w._referenceLibraryHandle = null;
        let assetReads = 0, scenesReads = 0;
        w._fetchAssets = async () => { assetReads += 1; };
        w._fetchScenes = async () => { scenesReads += 1; return true; };
        const record = (extra = {}) => ({ asset_id: 'a', name: 'a', folder: 'Shots', favorite: false,
            trashed_at: '', trash_previous_folder: '', ...extra });
"""


def test_every_converted_fullscreen_write_heals_a_stale_version_once_and_lands():
    _run_gesture_node(FULLSCREEN + """
        replies.push(stale, [200, record({ favorite: true })]);
        assert.equal((await w._updateAssetMetadata('a', { favorite: true })).favorite, true);
        expectStaleOnceThenLanded('favorite');

        replies.push(stale, [200, { updated: 1, folders: ['Moved'], assets: [record({ folder: 'Moved' })] }]);
        await w._bulkMoveAssets(['a'], 'Moved');
        assert.equal(w.assets.image[0].folder, 'Moved');
        assert.equal(assetReads, 0, 'bulk move reads nothing');
        expectStaleOnceThenLanded('bulk move');

        replies.push(stale, [200, { folders: ['Moved', 'New'] }]);
        assert.deepEqual(await w._createAssetFolder('New'), ['Moved', 'New']);
        assert.equal(assetReads, 0, 'folder create reads nothing');
        expectStaleOnceThenLanded('folder create');

        replies.push(stale, [200, { folders: ['Renamed'], assets_moved: 1, assets: [record({ folder: 'Renamed' })] }]);
        await w._renameAssetFolder('Moved', 'Renamed');
        assert.equal(w.assets.image[0].folder, 'Renamed');
        assert.equal(assetReads, 0, 'folder rename reads nothing');
        expectStaleOnceThenLanded('folder rename');

        replies.push(stale, [200, { deleted: true, asset_id: 'a', usages_orphaned: 0 }]);
        assert.equal((await w._permanentDeleteAsset('a', false, [])).status, 'deleted');
        assert.deepEqual(requests.at(-1).body, { asset_id: 'a', force: false, confirmed_usage_keys: [] });
        expectStaleOnceThenLanded('permanent delete');

        replies.push(stale, [200, { deleted: ['a'], usages_orphaned: 0 }]);
        assert.equal((await w._bulkPermanentDeleteAssets(['a'], true, ['k1', 'k2', 3])).status, 'deleted');
        assert.deepEqual(requests.at(-1).body, { asset_ids: ['a'], force: true, confirmed_usage_keys: ['k1', 'k2'] });
        expectStaleOnceThenLanded('bulk permanent delete');

        // The timeline label's rename: the metadata write, then the read the gallery needs.
        assetReads = 0;
        replies.push(stale, [200, record({ name: 'Renamed' })]);
        await w._renameAsset(w.assets.image[0], 'Renamed');
        assert.equal(w.assets.image[0].name, 'Renamed');
        assert.equal(assetReads, 1);
        expectStaleOnceThenLanded('timeline rename');
    """)


def test_scene_create_and_saved_selection_add_heal_a_stale_version_once():
    _run_gesture_node(FULLSCREEN + """
        w.scenes = [{ scene_id: 'scene' }];
        w._endSceneHistoryLifecycle = () => {};
        w._defaultNewSceneDuration = () => 48;
        w._promptSavesSentBeforeLeaving = async () => {};
        let switched = null;
        w._setActiveScene = (scene) => { switched = scene.scene_id; return true; };
        replies.push(stale, [201, { scene_id: 'new', name: 'Scene 2' }]);
        await w._createScene();
        assert.equal(switched, 'new');
        assert.deepEqual(w.scenes.map((s) => s.scene_id), ['scene', 'new']);
        expectStaleOnceThenLanded('scene create');

        globalThis.prompt = () => 'Take';
        w.selectionStart = 0; w.selectionEnd = 10; w._selectionDraftAnchor = null;
        w._contextFrameValue = () => 0;
        replies.push(stale, [200, { entry: { name: 'Take' }, index: 0 }]);
        scenesReads = 0;
        await w._saveCurrentSelection();
        assert.equal(scenesReads, 1);
        expectStaleOnceThenLanded('saved selection add');
    """)


def test_a_refused_scene_create_and_selection_add_say_so():
    _run_gesture_node(FULLSCREEN + """
        const { subscribe } = await import(%r);
        let shown = [];
        subscribe((list) => { shown = list.map((item) => item.message); });
        w.scenes = [{ scene_id: 'scene' }];
        w._endSceneHistoryLifecycle = () => {};
        w._defaultNewSceneDuration = () => 48;
        replies.push(stale, stale);
        await w._createScene();
        assert.deepEqual(w.scenes.map((s) => s.scene_id), ['scene'], 'nothing added');
        assert.equal(projectWrites().length, 2, 'retried once, then refused');
        assert.ok(shown.some((m) => m.startsWith('Creating a scene was refused')), JSON.stringify(shown));

        requests.length = 0;
        globalThis.prompt = () => 'Take';
        w.selectionStart = 0; w.selectionEnd = 10; w._selectionDraftAnchor = null;
        w._contextFrameValue = () => 0;
        replies.push(stale, stale);
        await w._saveCurrentSelection();
        assert.equal(projectWrites().length, 2, 'retried once, then refused');
        assert.ok(shown.some((m) => m.startsWith('Saving the selection was refused')), JSON.stringify(shown));
        // An answer that never came is not a refusal.
        requests.length = 0;
        replies.push('network');
        await w._saveCurrentSelection();
        assert.ok(shown.some((m) => m.startsWith('Saving the selection could not be confirmed')), JSON.stringify(shown));
    """ % (ROOT / "web/js/editor_notifications.js").as_uri())


def test_a_version_conflict_is_told_in_words_and_never_repeated_as_detail():
    """Validation fixes Phase 2.1 (stale lane, 441): a version conflict's message is
    the one sentence, never its code; the posters that show `error.message` (a drop,
    Writing Apply, the queue's own fallback) read it, and `_notifyMutationRefusal`
    does not repeat it as `detail`."""
    _run_gesture_node(FULLSCREEN + """
        const api = await import(%r);
        const { subscribe } = await import(%r);
        let shown = [];
        subscribe((list) => { shown = list.map((item) => ({ message: item.message, detail: item.detail })); });
        const conflict = api.projectErrorFromAnswer(409, { code: 'project_version_conflict',
            error: 'project_version_conflict', expected_modified_at: 'v4', actual_modified_at: 'v5',
            project: { modified_at: 'v5' } }, 'r1', 'project');
        assert.equal(conflict.message, api.PROJECT_VERSION_CONFLICT_MESSAGE);
        assert.equal(conflict.code, 'project_version_conflict');
        assert.equal(conflict.payload.error, 'project_version_conflict', 'the body is kept as it came');
        assert.equal(conflict.actualModifiedAt, 'v5');
        assert.deepEqual(conflict.project, { modified_at: 'v5' });
        // Every other refusal keeps the server's own words.
        const other = api.projectErrorFromAnswer(409, { code: 'identity_mismatch', error: 'Lane changed.' });
        assert.equal(other.message, 'Lane changed.');
        assert.equal(other.code, undefined);
        // A history conflict keeps its own sentence through the editor's map.
        const history = api.projectErrorFromAnswer(409, { code: 'project_version_conflict',
            error: 'Project kept changing while scene history was applied.' });
        assert.equal(history.message, api.PROJECT_VERSION_CONFLICT_MESSAGE);
        // A notice's detail from the server's body: a conflict's body names only its
        // code, so the detail is the sentence (Reference stage and recipe failures).
        assert.equal(api.projectErrorDetail(conflict), api.PROJECT_VERSION_CONFLICT_MESSAGE);
        assert.equal(api.projectErrorDetail(other), 'Lane changed.');
        assert.equal(api.projectErrorDetail(new Error('Failed to fetch')), 'Failed to fetch');
        assert.equal(api.projectErrorDetail(null), null);

        // The queue's fallback for a caller that shows `error.message`.
        await assert.rejects(w._queueProjectMutation({ key: 'k', label: 'drop clip', refreshScenes: false,
            failureMessage: (error) => error?.message,
            run: async () => { throw conflict; } }));
        await new Promise((resolve) => setTimeout(resolve, 0));
        const queued = shown.find((item) => item.message === api.PROJECT_VERSION_CONFLICT_MESSAGE);
        assert.ok(queued, JSON.stringify(shown));
        assert.ok(!shown.some((item) => item.message.includes('project_version_conflict')), JSON.stringify(shown));

        // `_notifyMutationRefusal`: a sentence, and no detail repeating it.
        w.scenes = [{ scene_id: 'scene' }];
        w._endSceneHistoryLifecycle = () => {};
        w._defaultNewSceneDuration = () => 48;
        replies.push(stale, stale);
        await w._createScene();
        const refused = shown.find((item) => item.message.startsWith('Creating a scene was refused'));
        assert.ok(refused, JSON.stringify(shown));
        assert.equal(refused.detail ?? null, null, JSON.stringify(refused));
        // A failure that is not a conflict keeps its raw text as the detail.
        requests.length = 0;
        globalThis.prompt = () => 'Take';
        w.selectionStart = 0; w.selectionEnd = 10; w._selectionDraftAnchor = null;
        w._contextFrameValue = () => 0;
        replies.push('network');
        await w._saveCurrentSelection();
        const unconfirmed = shown.find((item) => item.message.startsWith('Saving the selection could not be confirmed'));
        assert.equal(unconfirmed?.detail, 'Failed to fetch', JSON.stringify(shown));
    """ % ((ROOT / "web/js/api_client.js").as_uri(), (ROOT / "web/js/editor_notifications.js").as_uri()))


def test_a_format_re_create_carries_the_marker_and_is_retried_once():
    """Rollback Phase 4b (R5): a format step's Redo is an identity write
    (`create_prompt_context_profile`), so a version conflict is retried once,
    where the whole-list restore it replaces was never resent."""
    _run_gesture_node(FULLSCREEN + """
        w._fetchReferences = async () => {};
        replies.push(stale, stale);
        await assert.rejects(w._applyPromptProfileHistoryStep({ kind: 'prompt_profile', action: 'create',
            label: 'create prompt format', create: { profile_id: 'q', version: '1', name: 'Q', definition: {} } },
            { operation: 'redo' }),
            (error) => error.code === 'project_version_conflict');
        const sent = projectWrites();
        assert.equal(sent.length, 2, 'an identity write is retried once');
        for (const r of sent) assert.equal(r.marker, 'shared');
    """)


ADD_FRAME = FULLSCREEN + """
        w.activeScene = { scene_id: 'scene', fps: 24, guide_frames: [] };
        w.playhead = 12;
        w._isGuideTrackLocked = () => false;
        w._getAssetForSourcePath = () => ({ asset_id: 'v', asset_type: 'video', path: 'media/clip.mp4', fps: 24, frame_count: 100 });
        w._resolveGuideSnapshotTargetLongEdge = () => 512;
        let capture = async () => ({ blob: new Blob(['png']), targetLongEdge: 512, sourceWidth: 8, sourceHeight: 6 });
        w._ensureViewportSurface = () => ({ captureSourceFrame: (...args) => capture(...args) });
        const guides = [];
        w._seedFitDefaults = (fields) => fields;
        w._newLocalItemId = () => 'guide-1';
        w._defaultGuideStrength = () => 1;
        w._guideReplacementGuard = () => ({});
        w._pushUndo = () => ({});
        w._applyLocalCreateGuide = () => {};
        w._renderSceneAfterLocalMutation = () => {};
        w._deferProjectBackedRefresh = () => {};
        w._runSceneMutation = async (ops) => { guides.push(ops[0].fields.asset_id); };
        const clip = { source_path: 'media/clip.mp4', timeline_start_frame: 0, source_in_frame: 0 };
        const paths = () => projectWrites().map((r) => r.url.split('/assets/')[1]);
"""


def test_add_frame_heals_a_stale_snapshot_once_and_adds_one_guide():
    _run_gesture_node(ADD_FRAME + """
        replies.push(stale, [201, { asset_id: 'frame-1' }]);
        await w._addClipFrameToGuides(clip);
        assert.deepEqual(paths(), ['viewport_snapshot', 'viewport_snapshot']);
        assert.ok(projectWrites().every((r) => r.marker === 'shared'));
        assert.deepEqual(guides, ['frame-1']);
    """)


def test_add_frame_never_falls_back_to_extract_after_a_send_that_may_have_published():
    _run_gesture_node(ADD_FRAME + """
        for (const outcome of [
            [409, { code: 'derived_image_conflict', error: 'The project changed while the frame was saved. Try again.' }],
            [500, { error: 'disk full' }],
            'network',
        ]) {
            requests.length = 0;
            assetReads = 0;
            replies.push(outcome);
            await w._addClipFrameToGuides(clip);
            assert.deepEqual(paths(), ['viewport_snapshot'], JSON.stringify(outcome));
            assert.deepEqual(guides, []);
            if (outcome === 'network') assert.equal(assetReads, 1, 'an unconfirmed frame reloads the assets');
        }
    """)


VIEW_FRAME = ADD_FRAME + """
        w.activeSceneId = 'scene';
        w._findAssetById = () => null;
        const model = { entry: { kind: 'video', fps: 24, file: { filename: 'a.mp4', subfolder: '', type: 'temp' } },
            itemIndex: 0, result: { prompt_id: 'p1' }, view: { path: '9', title: 'Clip' } };
        const viewCapture = { ready: true, width: 8, height: 6, mediaTime: 0.5 };
        const pressed = (extra = {}) => ({ sceneId: 'scene', playhead: 12, dirName: w._projectDirName(), ...extra });
        const viewFrame = (extra) => w._addViewFrameToGuides(model, viewCapture, Promise.resolve(new Blob(['png'])), pressed(extra));
"""


def test_a_view_pane_frame_is_resent_once_when_stale_and_adds_one_guide():
    """Plan A Phase 2: the View pane's frame posts to `output-frame`; a stale version is
    refused before the body is read, so it is resent once; then the shared tail places
    one guide."""
    _run_gesture_node(VIEW_FRAME + """
        replies.push(stale, [201, { asset_id: 'frame-1' }]);
        await viewFrame();
        assert.deepEqual(paths(), ['output-frame', 'output-frame']);
        assert.deepEqual(guides, ['frame-1']);
    """)


def test_a_view_pane_frame_that_may_have_published_is_never_resent():
    _run_gesture_node(VIEW_FRAME + """
        for (const outcome of [
            [409, { code: 'derived_image_conflict', error: 'The project changed while the frame was saved. Try again.' }],
            [500, { error: 'disk full' }],
            'network',
        ]) {
            requests.length = 0;
            replies.push(outcome);
            await viewFrame();
            assert.deepEqual(paths(), ['output-frame'], JSON.stringify(outcome));
            assert.deepEqual(guides, []);
        }
    """)


def test_the_shared_tail_places_no_guide_after_a_scene_change_a_lock_or_a_non_image():
    _run_gesture_node(VIEW_FRAME + """
        // The scene changed while the frame was saved.
        replies.push([201, { asset_id: 'frame-1' }]);
        await viewFrame({ sceneId: 'earlier' });
        assert.deepEqual(guides, []);
        // The track was locked meanwhile: checked at the click and again in the tail.
        let lockReads = 0;
        w._isGuideTrackLocked = () => lockReads++ > 0;
        replies.push([201, { asset_id: 'frame-2' }]);
        await viewFrame();
        assert.deepEqual(guides, []);
        assert.equal(lockReads, 2);
        // An asset that is not an image is never a guide.
        w._isGuideTrackLocked = () => false;
        w._findAssetById = () => ({ asset_id: 'frame-3', asset_type: 'artifact' });
        replies.push([201, { asset_id: 'frame-3' }]);
        await viewFrame();
        assert.deepEqual(guides, []);
        w._findAssetById = () => null;
        replies.push([201, { asset_id: 'frame-4' }]);
        await viewFrame();
        assert.deepEqual(guides, ['frame-4']);
    """)


def test_add_frame_falls_back_to_extract_only_for_an_unusable_snapshot_or_a_failed_capture():
    _run_gesture_node(ADD_FRAME + """
        replies.push([400, { error: 'Invalid snapshot image' }], [201, { asset_id: 'frame-x' }]);
        await w._addClipFrameToGuides(clip);
        assert.deepEqual(paths(), ['viewport_snapshot', 'extract_frame']);
        assert.deepEqual(guides, ['frame-x']);
        requests.length = 0;
        capture = async () => { throw new Error('decode failed'); };
        replies.push(stale, [201, { asset_id: 'frame-y' }]);
        await w._addClipFrameToGuides(clip);
        assert.deepEqual(paths(), ['extract_frame', 'extract_frame'], 'a stale extract is resent once');
        assert.deepEqual(guides, ['frame-x', 'frame-y']);
        requests.length = 0;
        replies.push([409, { code: 'derived_image_conflict', error: 'changed' }]);
        await w._addClipFrameToGuides(clip);
        assert.deepEqual(paths(), ['extract_frame']);
        assert.deepEqual(guides, ['frame-x', 'frame-y']);
    """)


def test_every_converted_dormant_write_heals_a_stale_version_once_and_classifies_refusals():
    controller_url = (ROOT / "web/js/editor_node_controller.js").as_uri()
    api_url = (ROOT / "web/js/api_client.js").as_uri()
    _run_gesture_node(STUB + f"""
        const {{ EditorNodeController }} = await import({controller_url!r});
        const api = await import({api_url!r});
        const c = Object.create(EditorNodeController.prototype);
        c._writeOwner = api.createWriteOwner('controller');
        c.state = {{ projectDir: 'C:/projects/P', expandedModuleId: '' }};
        c.moduleCache = {{ assets: {{ assets: [{{ asset_id: 'a', folder: '', trashed_at: '' }}], folders: [] }} }};
        c.modules = {{}};
        c.moduleStatus = {{}};
        c._recordDiagEvent = () => {{}};
        c._reloadExpandedModuleIfNeeded = () => {{}};
        c._refreshAfterAssetMutation = async () => {{}};
        c._activeDormantAssetGallery = null;
        c.fullscreenSession = null;
        const rec = (extra = {{}}) => ({{ asset_id: 'a', name: 'a', folder: '', favorite: false,
            trashed_at: '', trash_previous_folder: '', ...extra }});
        const gestures = [
            ['favorite', () => c._updateAssetMetadata('a', {{ favorite: true }}), rec({{ favorite: true }})],
            ['trash', () => c._deleteAsset('a'), {{ trashed: true, assets: [rec({{ trashed_at: 'T' }})] }}],
            ['restore', () => c._restoreAsset('a'), {{ restored: true, assets: [rec()] }}],
            ['bulk trash', () => c._bulkDeleteAssets(['a']), {{ trashed: ['a'], assets: [rec({{ trashed_at: 'T' }})] }}],
            ['bulk restore', () => c._bulkRestoreAssets(['a']), {{ restored: ['a'], unchanged: [], assets: [rec()] }}],
            ['bulk move', () => c._bulkMoveAssets(['a'], 'M'), {{ updated: 1, folders: ['M'], assets: [rec({{ folder: 'M' }})] }}],
            ['folder create', () => c._createAssetFolder('N'), {{ folders: ['M', 'N'] }}],
            ['folder rename', () => c._renameAssetFolder('M', 'R'), {{ folders: ['N', 'R'], assets: [rec({{ folder: 'R' }})] }}],
            ['permanent', () => c._permanentDeleteAsset('a', false, 0), {{ deleted: true, asset_id: 'a' }}],
            ['bulk permanent', () => c._bulkPermanentDeleteAssets(['a'], false, 0), {{ deleted: ['a'] }}],
            ['empty trash', () => c._emptyTrash(['a']), {{ deleted: ['a'] }}],
            ['folder delete', () => c._deleteAssetFolder('R', false, []), {{ trashed_folder: 'R', trashed_asset_ids: [] }}],
        ];
        for (const [label, run, body] of gestures) {{
            replies.push(stale, [200, body]);
            await run();
            expectStaleOnceThenLanded(label);
        }}
        replies.push([409, {{ error: 'used', usage_count: 1 }}]);
        assert.equal((await c._deleteAsset('a')).status, 'conflict');
        replies.push([409, {{ error: 'used', usage_count: 1 }}]);
        assert.equal((await c._permanentDeleteAsset('a', false, 0)).status, 'conflict');
        replies.push([409, {{ code: 'not_in_trash', asset_ids: ['a'], error: 'gone' }}]);
        await assert.rejects(c._permanentDeleteAsset('a', false, 0),
            (error) => error.status === 409 && error.code === 'not_in_trash');
        assert.equal(projectWrites().length, 3, 'coded and usage refusals are not resent');
    """)
