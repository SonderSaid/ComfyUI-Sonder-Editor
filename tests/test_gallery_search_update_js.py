"""A strict search (`any:`, `tracked:`, `field:`) while the list it searches changes.

The first read of a project shows no rows. Later reads, for example when a take lands,
keep the known matches up under a label that lies over the list, and a read that adds no
row draws nothing again. The gallery's own `render`, Compare picker, matching and change
handler run on the real projection; only the page, the host and the row builders are stubs.
"""
import json
import subprocess

import pytest

from test_gallery_search_query_js import (
    COPY, DETAILS, GALLERY, QUERY, RENDERERS, _inner, _module)

PAGE = r"""
import assert from 'node:assert/strict';
class El {
  constructor(tag) { this.tag = tag; this.style = {}; this.children = []; this.dataset = {}; this.on = {}; this.own = ''; this.scrollTop = 0; this.isConnected = true; this.draws = 0; }
  append(...nodes) { for (const n of nodes) { if (n.parent) n.parent.children = n.parent.children.filter(c => c !== n); n.parent = this; this.children.push(n); } }
  appendChild(node) { this.append(node); return node; }
  insertBefore(node, before) { node.parent = this; const at = before ? this.children.indexOf(before) : this.children.length; assert.ok(at >= 0); this.children.splice(at, 0, node); return node; }
  get firstChild() { return this.children[0] || null; }
  get childElementCount() { return this.children.length; }
  set innerHTML(_) { this.children = []; this.draws += 1; }
  get textContent() { return this.own + this.children.map(c => c.textContent).join(''); } set textContent(v) { this.own = String(v); this.children = []; }
  addEventListener(kind, fn) { this.on[kind] = fn; } setAttribute() {}
}
const document = { createElement: (tag) => new El(tag) };
globalThis.requestAnimationFrame = (fn) => fn();
const style = (el, css) => { el.css = css; el.style.display = /display:none/.test(css) ? 'none' : ''; return el; };
const named = new Proxy({}, { get: (_, key) => String(key) });
const THEME = named, CHROME = named;
const chromeScroller = (el) => el, chromeScrollbarCss = () => '', inputChromeCss = () => '';
const makeActionButton = () => new El('button');
const tick = () => new Promise(r => setTimeout(r, 0)), settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };

// The project: what each asset's metadata says, and the reads under way.
const words = {}, reads = [];
const requestDetails = ({ assetIds, onResult }) => { let done; const promise = new Promise(r => { done = r; });
  reads.push({ ids: assetIds, async land() { for (const id of assetIds) onResult(id, { status: 'ok', revision: 'r', modifiedAt: 'v1', value: { tracked: null, sources: [{ source: 'prompt', label: 'Prompt', text: words[id] }] } }); done(); await settle(); },
    async fail() { onResult(assetIds[0], { status: 'error', error: { message: 'offline' } }); done(); await settle(); } }); return { promise }; };
const asset = (id, text, extra = {}) => { words[id] = text; return { asset_id: id, name: id, asset_type: 'video', provenance_revision: 'r', has_provenance: true, folder: '', ...extra }; };
const state = { query: 'any: lora', type: 'all', scopeMode: 'all', viewMode: 'flat', thumbnailSize: 'S', inspectorCollapsed: true, selectedAssetIds: new Set(), searchUpdateRowsKey: '', liveMedia: null,
  overlayState: { open: false, compareMode: false, comparePickerQuery: '', comparePickerQueryB: '', compareLeftAssetId: '', compareRightAssetId: '', comparePickerSortMode: 'newest' } };
let project = 'p'; const data = { assets: [] }; const dataListVersion = 'v1', detailProjectId = () => project;
const isTrashed = (a) => !!a.trashed, sortAssets = (a) => [...a], sortAssetsByMode = (a) => [...a], assetInCurrentScene = () => true, currentOverlayAsset = () => data.assets[0], sameTypeOverlayAssets = () => data.assets.filter(a => !a.trashed);
const listPane = new El('div'), listScroller = new El('div'), detailPane = new El('div');
const nothing = () => {}; let syncDetailDemand = nothing; const [ensureProjectPrefs, updateControlState, updateLayout, updateFolderOptions, renderBulkToolbar, renderTabs, ensureFocusedAsset, destroyLiveMedia, refreshThumbnailRepairObservation, queueResize, bindRowActivation, renderDetail] = Array(13).fill(nothing);
const refreshCurrentSceneAssetIdsFromHost = () => [], navigableAssets = () => [], thumbnailSizeConfig = () => ({}), selectedAsset = () => null, allFolders = () => ['', 'Shots'], isAncestorCollapsed = () => false, isFolderCollapsed = () => false, normalizeFolderName = (n) => n || '', assetIsMissing = () => false, assetRowGridColumns = () => '', assetRowDragHint = () => '', assetFallbackGlyph = () => '', renderAssetText = (a) => { const el = new El('div'); el.textContent = a.name; return el; };
const assetKindLabel = (t) => t, assetImportedAt = () => 0, compareStrings = (a, b) => a < b ? -1 : a > b ? 1 : 0, formatResolution = () => '', formatDuration = () => '', formatDate = () => '', workflowStatusMeta = () => '', TRASH_FOLDER_COLLAPSE_KEY = 'trash', options = {};
const renderFolderHeader = (name) => { const el = new El('div'); el.header = name || 'Root'; return el; }, renderTrashFolderHeader = () => renderFolderHeader('Trash');
const renderActiveAssetRow = (a) => { const el = new El('div'); el.dataset.assetRow = a.asset_id; return el; };
const overlayPolicy = () => ({ chooserSort: true, chooserSearch: true, chooserHint: () => '' }), overlayItem = (id) => data.assets.find(a => a.asset_id === id), COMPARE_SORT_OPTIONS = [], DEFAULT_SORT_MODE = 'newest';
const compareQueryRef = (side) => side === 'B' ? 'comparePickerQueryB' : 'comparePickerQuery', compareSearchBoxText = () => '', compareDraftRef = compareQueryRef, compareSearchSettles = {}, applyCompareDraft = nothing, isSearchApplyKey = () => false;
"""

SCENE = r"""
const searchUpdateNote = makeSearchUpdateNote();
listPane.append(listScroller, searchUpdateNote);
const searchProjection = createSearchProjection({ ownerId: 'g', requestDetails, cancelDetails: nothing, onChange: () => handleSearchProjectionChange() });
const LABEL = 'Also reading new files…', LOADING = 'Loading metadata for search…';
// What a list shows, in order: rows by id, anything else by its text; and whether the label lies over it.
const see = (list, note) => [...list.children.map(el => el.dataset.assetRow || el.header || el.textContent), ...(note.style.display === 'none' ? [] : [note.textContent])];
const main = () => see(listScroller, searchUpdateNote);
const one = asset('one', 'lora cinematic'), two = asset('two', 'lora night'), none = asset('none', 'plain');
const land = (...added) => { data.assets = [...added, ...data.assets]; render(); };
const start = async () => { data.assets = [one, two, none]; render(); assert.deepEqual(main(), [LOADING]); await reads.shift().land(); assert.deepEqual(main(), ['one', 'two']); };
"""


def _scene(case, folder):
    source = GALLERY.read_text(encoding="utf-8").replace("\r\n", "\n")
    module = "".join(_module(source, name) for name in ("assetDisplayName", "formatGenerationValue", "assetExtension"))
    module += source[source.index("function parseAssetSearchQuery("):source.index("function canOpenWorkflowFor(")]
    block = source[source.index("    function searchEntriesFor("):source.index("    const initialSettings = getEditorSettings();")]
    inner = block + "".join(_inner(source, name) for name in (
        "assetMatchesCurrentScope", "assetMatchesCurrentFilter", "assetMatchesParsedQuery", "filteredAssets", "trashedAssets",
        "folderAssets", "compareFilteredCandidates", "renderCompareChooser", "handleSearchProjectionChange", "render"))
    # A file: the script is too long for a command line on Windows.
    script = folder / "case.mjs"
    script.write_text(
        f"import {{ formatTrackedValue, trackedFieldMatchForEntry, trackedSearchLines }} from {json.dumps(RENDERERS.as_uri())};\n"
        f"import {{ rememberControlsFullText }} from {json.dumps(COPY.as_uri())};\n"
        f"import {{ assetNeedsDetail, createSearchProjection, searchValueFromProvenance }} from {json.dumps(DETAILS.as_uri())};\n"
        f"import {{ lineMatchesWords, normalizeSearchLine, parseGallerySearch, queryDemand, queryIsStrict, strongestDemand }} "
        f"from {json.dumps(QUERY.as_uri())};\n"
        + PAGE + module + inner + SCENE + case + "\nconsole.log('ran');\n", encoding="utf-8")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", check=False)
    assert done.returncode == 0 and done.stdout.strip() == "ran", done.stderr


CASES = {
    "a landing take keeps the rows": r"""
await start(); const drawn = listScroller.draws;
land(asset('take', 'lora cinematic'));
assert.deepEqual(main(), ['one', 'two', LABEL]); assert.ok(!listScroller.children.includes(searchUpdateNote));
assert.match(searchUpdateNote.css, /position:absolute.*pointer-events:none/); assert.match(GALLERY_PANE, /position:relative/);
assert.deepEqual(reads[0].ids, ['take']); await reads.shift().land();
assert.deepEqual(main(), ['take', 'one', 'two']); assert.equal(listScroller.draws, drawn + 2);
""",
    "a take that does not match draws once": r"""
await start(); const drawn = listScroller.draws; const rows = [...listScroller.children];
land(asset('take', 'plain')); const kept = [...listScroller.children]; assert.deepEqual(main(), ['one', 'two', LABEL]);
await reads.shift().land(); assert.deepEqual(main(), ['one', 'two']);
assert.equal(listScroller.draws, drawn + 1); assert.deepEqual(listScroller.children, kept);
// Trash counts as rows too, and a paint that is not an update's never stands in for one.
data.assets = data.assets.map(a => a.asset_id === 'two' ? { ...a, trashed: 1 } : a); land(asset('gone', 'lora', { trashed: 1 }));
assert.deepEqual(main().slice(0, 3), ['one', 'Trash', 'two']); await reads.shift().land(); assert.deepEqual(main(), ['one', 'Trash', 'gone', 'two']);
const once = listScroller.draws; land(asset('other', 'plain')); await reads.shift().land(); assert.deepEqual(main(), ['one', 'Trash', 'gone', 'two']); assert.equal(listScroller.draws, once + 1);
const more = listScroller.draws; handleSearchProjectionChange(); assert.equal(listScroller.draws, more + 1);
""",
    "without a known match it says it is loading": r"""
await start(); state.query = 'any: harbor'; render(); assert.deepEqual(main(), ['No assets match the current filter.']);
land(asset('take', 'harbor')); assert.deepEqual(main(), [LOADING]);
await reads.shift().land(); assert.deepEqual(main(), ['take']);
state.query = 'any: nowhere'; land(asset('next', 'x')); assert.deepEqual(main(), [LOADING]);
await reads.shift().land(); assert.deepEqual(main(), ['No assets match the current filter.']);
""",
    "a failed update keeps the rows under its error": r"""
await start(); land(asset('take', 'lora'));
await reads.shift().fail(); assert.deepEqual(main(), ['Metadata search unavailable: offlineRetry', 'one', 'two']);
listScroller.children[0].children[1].on.click(); await settle(); assert.deepEqual(main(), ['one', 'two', LABEL]);
await reads.shift().land(); assert.deepEqual(main(), ['take', 'one', 'two']);
""",
    "a first read shows no rows, not even those whose name matches": r"""
state.query = 'any: one'; const many = Array.from({ length: 3 }, (_, i) => asset(`one ${i}`, 'x')); data.assets = many; render(); assert.deepEqual(main(), [LOADING]);
render(); assert.deepEqual(main(), [LOADING]); await reads.shift().land(); assert.deepEqual(main(), many.map(a => a.asset_id));
""",
    "a failed first read shows no rows": r"""
data.assets = [one, two]; render(); await reads.shift().fail(); assert.deepEqual(main(), ['Metadata search unavailable: offlineRetry']);
""",
    "another project starts over": r"""
await start(); project = 'q'; render(); assert.deepEqual(main(), [LOADING]);
await reads.shift().land(); assert.deepEqual(main(), ['one', 'two']);
""",
    "a trashed asset leaves at once": r"""
await start(); land(asset('take', 'plain')); data.assets = data.assets.filter(a => a !== one); render(); assert.deepEqual(main(), ['two', LABEL]);
while (reads.length) await reads.shift().land(); assert.deepEqual(main(), ['two']);
""",
    "folders keep their rows": r"""
state.viewMode = 'folders'; data.assets = [one, { ...two, folder: 'Shots' }]; render(); assert.deepEqual(main(), [LOADING]); await reads.shift().land();
assert.deepEqual(main(), ['Root', 'one', 'Shots', 'two']); land(asset('take', 'lora')); assert.deepEqual(main(), ['Root', 'one', 'Shots', 'two', LABEL]);
await reads.shift().land(); assert.deepEqual(main(), ['Root', 'take', 'one', 'Shots', 'two']);
""",
    "a root folder without a match says so only once the read is done": r"""
state.viewMode = 'folders'; data.assets = [{ ...one, folder: 'Shots' }, none]; render(); await reads.shift().land();
const NONE = 'No root assets match the current filter.', YET = 'No root matches yet.'; assert.deepEqual(main(), ['Root', NONE, 'Shots', 'one']);
land(asset('take', 'plain')); assert.deepEqual(main(), ['Root', YET, 'Shots', 'one', LABEL]); const drawn = listScroller.draws;
await reads.shift().land(); assert.deepEqual(main(), ['Root', NONE, 'Shots', 'one']); assert.equal(listScroller.draws, drawn);
land(asset('bad', 'plain')); await reads.shift().fail(); assert.deepEqual(main(), ['Metadata search unavailable: offlineRetry', 'Root', YET, 'Shots', 'one']);
""",
    "a paint that threw is drawn again when the read ends": r"""
await start(); syncDetailDemand = () => { syncDetailDemand = nothing; throw new Error('once'); };
assert.throws(() => land(asset('take', 'plain')), /once/); const drawn = listScroller.draws;
await reads.shift().land(); assert.deepEqual(main(), ['one', 'two']); assert.equal(listScroller.draws, drawn + 1);
""",
    "plain words and other searches show no label": r"""
state.query = 'one'; data.assets = [one, two]; render(); assert.deepEqual(main(), ['Also searching LoRA, model and sampler names…', 'one']);
await reads.shift().land(); assert.deepEqual(main(), ['one']); land(asset('take', 'x')); assert.deepEqual(main(), ['Also searching LoRA, model and sampler names…', 'one']);
state.query = 'any: lora'; render(); assert.deepEqual(main(), ['one', 'two', LABEL]); state.query = ''; render(); assert.deepEqual(main(), ['take', 'one', 'two']);
""",
    "each compare picker does the same": r"""
state.query = ''; data.assets = [one, two, none]; Object.assign(state.overlayState, { open: true, compareMode: true, comparePickerQuery: 'any: lora', comparePickerQueryB: 'any: night' });
const pickers = ['A', 'B'].map(side => renderCompareChooser(side, 'one', nothing, nothing, side));
state.overlayCompareChoosersRefresh = (reason) => pickers.forEach(p => p.refresh(reason));
const lists = pickers.map(p => p.el.children.find(c => /overflow:auto/.test(c.css))), notes = pickers.map(p => p.el.children.find(c => c.textContent === LABEL));
const picker = (i) => see({ children: lists[i].children.map(el => /cursor:pointer/.test(el.css) ? { dataset: { assetRow: el.children[1].children[0].textContent } } : el) }, notes[i]);
assert.deepEqual([picker(0), picker(1)], [[LOADING], [LOADING]]); await reads.shift().land(); assert.deepEqual([picker(0), picker(1)], [['one', 'two'], ['two']]);
const arrive = (a) => { data.assets = [a, ...data.assets]; state.overlayCompareChoosersRefresh(); };
arrive(asset('take', 'lora cinematic')); assert.deepEqual([picker(0), picker(1)], [['one', 'two', LABEL], ['two', LABEL]]);
assert.ok(pickers.every(p => /position:relative/.test(p.el.css)));
const drawn = lists.map(l => l.draws); await reads.shift().land();
assert.deepEqual([picker(0), picker(1)], [['take', 'one', 'two'], ['two']]); assert.deepEqual(lists.map((l, i) => l.draws - drawn[i]), [1, 0]);
arrive(asset('bad', 'lora')); await reads.shift().fail(); assert.deepEqual(picker(1), ['Metadata search unavailable: offlineRetry', 'two']);
state.overlayState.comparePickerQueryB = 'any: harbor'; state.overlayCompareChoosersRefresh(); assert.deepEqual(picker(1), ['Metadata search unavailable: offlineRetry']);
""",
}


@pytest.mark.parametrize("name", CASES)
def test_a_strict_search_while_the_list_changes(name, tmp_path):
    source = GALLERY.read_text(encoding="utf-8")
    pane = source[source.index("const listPane = "):].split("\n", 1)[0]
    _scene(f"const GALLERY_PANE = {json.dumps(pane)};\n" + CASES[name], tmp_path)
