"""The canvas card's gallery writes on the real controller (write pipeline Phase 5).

Every dormant gallery write goes through the shared conflict handling and, where the
answer carries the committed records, is folded in from that answer and adopted with
no list or summary read after it. The controller is imported whole and driven with a
stubbed `fetch`, the real write ledger (`api_client.js`) and the real asset-mutation
epoch (`asset_refresh_coordinator.js`).
"""
from pathlib import Path

from test_project_mutation_queue import _run_gesture_node

ROOT = Path(__file__).resolve().parents[1]

HARNESS = f"""
        const {{ EditorNodeController }} = await import({(ROOT / 'web/js/editor_node_controller.js').as_uri()!r});
        const api = await import({(ROOT / 'web/js/api_client.js').as_uri()!r});
        const coord = await import({(ROOT / 'web/js/asset_refresh_coordinator.js').as_uri()!r});
        const requests = [], replies = [], listReplies = [];
        // What a list read the test does not script answers: the server's list.
        let serverList = {{ assets: [], folders: [], modified_at: 'v99' }};
        let version = 0;
        const headersOf = (init) => new Headers(init?.headers || {{}});
        globalThis.fetch = async (url, init = {{}}) => {{
            const method = String(init.method || 'GET').toUpperCase();
            const headers = headersOf(init);
            const entry = {{ url: String(url), method, marker: headers.get('X-Sonder-Write-Path'),
                rid: headers.get('X-Sonder-Request-Id') || '', attempt: headers.get('X-Sonder-Gesture-Attempt'),
                body: typeof init.body === 'string' ? JSON.parse(init.body) : null }};
            requests.push(entry);
            if (method === 'GET') {{
                const next = listReplies.shift();
                if (next) return await next(entry);
                return new Response(JSON.stringify(serverList), {{ status: 200 }});
            }}
            const next = replies.shift();
            if (next === 'network') throw new TypeError('Failed to fetch');
            const [status, body] = next;
            version += 1;
            return new Response(JSON.stringify(body), {{ status,
                headers: status < 300 ? {{ 'X-Sonder-Project-Modified-At': `v${{version}}`, 'X-Sonder-Project-Id': 'P' }} : {{}} }});
        }};
        const record = (id, extra = {{}}) => ({{ asset_id: id, name: id, folder: '', favorite: false,
            trashed_at: '', trash_previous_folder: '', has_thumbnail: true, ...extra }});
        const given = [];
        let summaryReads = 0, fullscreenRefreshes = [];
        function makeCard() {{
            const c = Object.create(EditorNodeController.prototype);
            c._writeOwner = api.createWriteOwner('controller');
            c.state = {{ projectDir: 'C:/projects/P', expandedModuleId: 'assets' }};
            c.moduleCache = {{ assets: {{ assets: [record('a', {{ folder: 'Shots' }}), record('b'),
                record('t', {{ trashed_at: 'T', trash_previous_folder: 'Shots' }})],
                folders: ['Shots'], listVersion: 'v0' }} }};
            c.modules = {{ assets: {{ invalidate: (keys) => keys.includes('assets') }},
                preview: {{ invalidate: (keys) => keys.includes('assets') }} }};
            c.moduleStatus = {{ assets: {{}}, preview: {{}} }};
            c._moduleLoadAborters = {{}};
            c._loadModule = () => {{}};
            c._recordDiagEvent = () => {{}};
            c._rememberAssetIds = () => {{}};
            c.refreshSummary = async () => {{ summaryReads += 1; return true; }};
            c._activeDormantAssetGallery = {{ setData: (data) => given.push(data) }};
            c.fullscreenSession = null;
            return c;
        }}
        const reads = () => requests.filter((r) => r.method === 'GET');
        const writes = () => requests.filter((r) => r.method !== 'GET');
        const stateOf = (rid) => api.getWriteLedger().get(rid)?.state;
        const cached = (c, id) => c.moduleCache.assets.assets.find((entry) => entry.asset_id === id);
"""


def _run(body: str) -> None:
    _run_gesture_node(HARNESS + body)


def test_gallery_writes_fold_their_answers_and_adopt_without_a_read():
    _run("""
        const c = makeCard();
        const galleryBefore = c._activeDormantAssetGallery;
        const original = cached(c, 'a');
        replies.push([200, { ...record('a', { folder: 'Shots', favorite: true }), generation_params: { big: true } }]);
        const updated = await c._updateAssetMetadata('a', { favorite: true });
        assert.equal(updated.favorite, true);
        assert.equal(cached(c, 'a').favorite, true);
        assert.notEqual(cached(c, 'a'), original, 'a new object, never the one the gallery holds');
        assert.equal(original.favorite, false);
        assert.equal(cached(c, 'a').generation_params, undefined, 'the list record stays lean');
        assert.equal(cached(c, 'a').has_thumbnail, true);

        replies.push([200, { trashed: ['b'], assets: [record('b', { trashed_at: 'T1', trash_previous_folder: '' })] }]);
        assert.equal((await c._bulkDeleteAssets(['b'])).status, 'trashed');
        assert.equal(cached(c, 'b').trashed_at, 'T1');

        replies.push([200, { restored: true, asset_id: 't', folder: 'Shots', asset: record('t', { folder: 'Shots' }),
            assets: [record('t', { folder: 'Shots' })] }]);
        await c._restoreAsset('t');
        assert.equal(cached(c, 't').folder, 'Shots');
        assert.equal(cached(c, 't').trashed_at, '');

        replies.push([200, { updated: 1, folders: ['Moved', 'Shots'], assets: [record('a', { folder: 'Moved', favorite: true })] }]);
        await c._bulkMoveAssets(['a'], 'Moved');
        assert.equal(cached(c, 'a').folder, 'Moved');
        assert.deepEqual(c.moduleCache.assets.folders, ['Moved', 'Shots']);

        replies.push([200, { folders: ['Moved', 'New', 'Shots'] }]);
        assert.deepEqual(await c._createAssetFolder('New'), ['Moved', 'New', 'Shots']);
        assert.deepEqual(c.moduleCache.assets.folders, ['Moved', 'New', 'Shots']);

        replies.push([200, { folders: ['New', 'Renamed', 'Shots'], assets_moved: 1,
            assets: [record('a', { folder: 'Renamed', favorite: true })] }]);
        await c._renameAssetFolder('Moved', 'Renamed');
        assert.equal(cached(c, 'a').folder, 'Renamed');
        assert.deepEqual(c.moduleCache.assets.folders, ['New', 'Renamed', 'Shots']);

        assert.equal(reads().length, 0, 'no list read: ' + JSON.stringify(reads()));
        assert.equal(summaryReads, 0);
        assert.equal(writes().length, 6);
        for (const w of writes()) {
            assert.equal(w.marker, 'shared');
            assert.equal(stateOf(w.rid), 'adopted', w.url);
        }
        assert.deepEqual(given, [], 'the gallery that wrote painted it already');
        assert.equal(c._activeDormantAssetGallery, galleryBefore);
    """)


def test_a_stale_version_is_retried_once_and_a_second_favorite_follows_the_first_reply():
    _run("""
        const c = makeCard();
        replies.push([409, { code: 'project_version_conflict', actual_modified_at: 'v9' }]);
        replies.push([200, record('a', { folder: 'Shots', favorite: true })]);
        replies.push([200, record('b', { favorite: true })]);
        await c._updateAssetMetadata('a', { favorite: true });
        await c._updateAssetMetadata('b', { favorite: true });
        assert.deepEqual(writes().map((w) => [w.url.split('/assets/')[1], w.attempt]),
            [['a', '1'], ['a', '2'], ['b', '1']]);
        assert.equal(reads().length, 0);
        assert.equal(cached(c, 'b').favorite, true);
    """)


def test_conflicts_are_told_apart():
    _run("""
        const c = makeCard();
        replies.push([409, { error: 'used', usage_count: 1 }]);
        assert.equal((await c._deleteAsset('a')).status, 'conflict');
        replies.push([409, { code: 'queued_reference_input', error: 'Frozen' }]);
        await assert.rejects(c._deleteAsset('a', true), (error) =>
            error.status === 409 && error.code === 'queued_reference_input');
        replies.push('network');
        await assert.rejects(c._updateAssetMetadata('a', { favorite: true }), (error) => error.status === undefined);
        assert.equal(cached(c, 'a').favorite, false, 'nothing folded without an answer');
    """)


def test_a_list_read_in_flight_across_the_write_is_superseded():
    _run("""
        const c = makeCard();
        let release;
        listReplies.push(() => new Promise((resolve) => { release = () => resolve(new Response(JSON.stringify({
            assets: [record('a', { folder: 'Shots' }), record('b'), record('t', { trashed_at: 'T' })],
            folders: ['Shots'], modified_at: 'old' }), { status: 200 })); }));
        const read = c._refreshAssets({ mode: 'read', reason: 'test' });
        await new Promise((r) => setTimeout(r, 0));
        replies.push([200, record('a', { folder: 'Shots', favorite: true })]);
        serverList = { assets: [record('a', { folder: 'Shots', favorite: true }), record('b'),
            record('t', { trashed_at: 'T' })], folders: ['Shots'], modified_at: 'v99' };
        await c._updateAssetMetadata('a', { favorite: true });
        release();
        const landed = await read;
        // The read sent before the commit never lands: the coordinator re-reads
        // (the epoch moved at the acknowledgement) and that newer list is applied.
        assert.equal(landed.payload.modified_at, 'v99');
        assert.equal(cached(c, 'a').favorite, true);
        assert.ok(given.every((data) => data.assets.find((x) => x.asset_id === 'a').favorite),
            'no list without the favorite reached the gallery');
    """)


def test_a_gallery_mounted_during_the_write_gets_the_records():
    _run("""
        const c = makeCard();
        replies.push([200, record('a', { folder: 'Shots', favorite: true })]);
        const sent = c._updateAssetMetadata('a', { favorite: true });
        const remounted = [];
        c._activeDormantAssetGallery = { setData: (data) => remounted.push(data) };   // collapse + expand
        await sent;
        assert.equal(remounted.length, 1);
        assert.equal(remounted[0].assets.find((x) => x.asset_id === 'a').favorite, true);
        assert.equal(c._dormantAssetGalleryData, remounted[0]);
    """)


def test_an_open_fullscreen_editor_rereads_its_assets():
    _run("""
        const c = makeCard();
        c.fullscreenSession = { refresh: (keys, options) => fullscreenRefreshes.push([keys, options.assetRefresh.reason]) };
        replies.push([200, record('a', { folder: 'Shots', favorite: true })]);
        await c._updateAssetMetadata('a', { favorite: true });
        assert.deepEqual(fullscreenRefreshes, [[['assets'], 'asset_metadata_complete']]);
    """)


def test_a_project_switch_during_the_write_folds_nothing():
    _run("""
        const c = makeCard();
        replies.push([200, record('a', { folder: 'Shots', favorite: true })]);
        const sent = c._updateAssetMetadata('a', { favorite: true });
        c.state.projectDir = 'C:/projects/Other';
        await sent;
        assert.equal(cached(c, 'a').favorite, false);
        assert.notEqual(stateOf(writes()[0].rid), 'adopted');
    """)


def test_a_server_older_than_the_page_keeps_the_awaited_read():
    _run("""
        const c = makeCard();
        replies.push([200, { updated: 1 }]);   // no records
        await c._bulkMoveAssets(['a'], 'Moved');
        assert.ok(reads().some((r) => r.url.includes('/assets')), JSON.stringify(requests.map((r) => r.url)));
        assert.equal(summaryReads, 1);
        // Deferred to that read, which adopted it once it applied.
        assert.equal(stateOf(writes()[0].rid), 'adopted');
    """)


def test_kept_read_writes_defer_and_a_stale_permanent_delete_deletes():
    _run("""
        const c = makeCard();
        replies.push([409, { code: 'project_version_conflict', actual_modified_at: 'v9' }]);
        replies.push([200, { deleted: true, asset_id: 't', usages_orphaned: 0 }]);
        assert.equal((await c._permanentDeleteAsset('t', false, [])).status, 'deleted');
        assert.deepEqual(writes().map((w) => w.body), [
            { asset_id: 't', force: false, confirmed_usage_keys: [] },
            { asset_id: 't', force: false, confirmed_usage_keys: [] }]);
        assert.equal(stateOf(writes()[1].rid), 'adopted', 'by the list read it deferred to');
        assert.ok(requests.findIndex((r) => r.method === 'GET') > 1, 'the read follows the write');
        assert.equal(summaryReads, 1);
        // Coded refusals are thrown with their code, never offered as a usage question.
        replies.push([409, { code: 'not_in_trash', asset_ids: ['t'], error: 'gone' }]);
        await assert.rejects(c._permanentDeleteAsset('t', false, []), (error) => error.code === 'not_in_trash');
        replies.push([409, { code: 'usages_changed', usage_count: 3, error: 'more', usages: [{ usage_key: 'k' }] }]);
        await assert.rejects(c._bulkPermanentDeleteAssets(['t'], true, ['k0']),
            (error) => error.code === 'usages_changed' && error.payload.usages[0].usage_key === 'k');
        assert.deepEqual(writes().at(-1).body, { asset_ids: ['t'], force: true, confirmed_usage_keys: ['k0'] });
        // A list the gallery did not give is left out, so the server refuses it.
        replies.push([400, { code: 'confirmed_set_required', error: 'confirm again' }]);
        await assert.rejects(c._permanentDeleteAsset('t', true), (error) => error.code === 'confirmed_set_required');
        assert.deepEqual(writes().at(-1).body, { asset_id: 't', force: true });
        replies.push([200, { deleted: ['t'], emptied: 1 }]);
        const before = reads().length;
        await c._emptyTrash(['t']);
        assert.equal(stateOf(writes().at(-1).rid), 'adopted');
        assert.ok(reads().length > before, 'Empty Trash keeps its read');
    """)


def test_a_write_folds_only_the_fields_it_changed():
    """Implementation audit #4: a list read that landed between the commit and the
    reply may hold another window's later rename; the reply must not revert it."""
    _run("""
        const c = makeCard();
        c.moduleCache.assets.assets = c.moduleCache.assets.assets.map((x) =>
            x.asset_id === 'a' ? { ...x, name: 'renamed elsewhere' } : x);
        replies.push([200, record('a', { folder: 'Shots', favorite: true, name: 'a' })]);
        await c._updateAssetMetadata('a', { favorite: true });
        assert.equal(cached(c, 'a').favorite, true);
        assert.equal(cached(c, 'a').name, 'renamed elsewhere');
        replies.push([200, { updated: 1, folders: ['M', 'Shots'], assets: [record('a', { folder: 'M', name: 'a', favorite: false })] }]);
        await c._bulkMoveAssets(['a'], 'M');
        assert.equal(cached(c, 'a').folder, 'M');
        assert.equal(cached(c, 'a').name, 'renamed elsewhere');
        assert.equal(cached(c, 'a').favorite, true, 'a move does not fold the favorite');
    """)
