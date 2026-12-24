"""The gallery search waits for a pause in typing (feature break Plan B, Phase 1).

The pause helper runs as imported. The gallery's search functions and its two
search-box listeners are sliced from its source onto a small harness with fake
timers, so a burst of typing, Enter, emptying the box, a click on a tracked
value, a reveal and each Compare picker side run the real code.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GALLERY = ROOT / "web" / "js" / "shared_asset_gallery.js"
SETTLE = ROOT / "web" / "js" / "gallery_search_settle.js"

_FUNCTIONS = (
    "adoptTypedSearch", "applyTypedSearch", "addSearchToken", "removeSearchToken",
    "toggleSearchToken", "activeSearchTokens", "searchHasToken", "revealAsset",
    "compareQueryRef", "compareDraftRef", "compareSearchBoxText", "adoptCompareDraft",
    "applyCompareDraft", "resetCompareSearchDrafts", "setCompareQuery",
    "compareSearchTokens", "toggleCompareSearchToken",
)


def _run(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for gallery search tests")
    result = subprocess.run([node, "--input-type=module", "-e", script],
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _source() -> str:
    return GALLERY.read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(source: str, name: str) -> str:
    return re.search(r"^    (?:async )?function " + name + r"\(.*?^    \}\n", source, re.M | re.S)[0]


def _gallery_slice() -> str:
    source = _source()
    settles = re.search(r"^    const searchSettle = createSearchSettle\(.*?^    \};\n", source, re.M | re.S)[0]
    main = re.search(r'^    const scheduleTypedSearch = .*?'
                     r'    searchInput\.addEventListener\("keydown".*?^    \}\);\n', source, re.M | re.S)[0]
    chooser = re.search(r'^        const scheduleSide = .*?'
                        r'        search\.addEventListener\("keydown".*?^        \}\);\n', source, re.M | re.S)[0]
    functions = "\n".join(_function(source, name) for name in _FUNCTIONS)
    return settles, main, chooser, functions


# Fake timers, a search box that records its listeners, and the gallery state
# the sliced functions read. `render` counts paints; `refreshes` counts Compare
# picker repaints.
def _harness(body: str) -> str:
    settles, main, chooser, functions = _gallery_slice()
    return f"""
import {{ createSearchSettle as realSettle, isSearchApplyKey, SEARCH_SETTLE_MS }} from {json.dumps(SETTLE.as_uri())};
let now = 0, nextId = 1;
const timers = new Map();
const advance = (ms) => {{
    now += ms;
    for (const [id, t] of [...timers].sort((a, b) => a[1].at - b[1].at)) {{
        if (t.at <= now && timers.has(id)) {{ timers.delete(id); t.fn(); }}
    }}
}};
const createSearchSettle = (opts) => realSettle({{ ...opts,
    setTimer: (fn, ms) => {{ const id = nextId++; timers.set(id, {{ fn, at: now + ms }}); return id; }},
    clearTimer: (id) => timers.delete(id) }});
const makeBox = () => {{
    const listeners = {{}};
    return {{ value: '', listeners,
        addEventListener(type, fn) {{ listeners[type] = fn; }},
        type(text) {{ this.value = text; listeners.input({{ isComposing: false }}); }},
        compose(text) {{ this.value = text; listeners.input({{ isComposing: true }}); }},
        commit() {{ listeners.compositionend(); }},
        key(key, extra = {{}}) {{ listeners.keydown({{ key, keyCode: 13, isComposing: false, ...extra }}); }} }};
}};
let renders = 0, refreshes = 0;
const render = () => {{ renders += 1; }};
const invalidateOverlayMetadata = () => {{}};
const state = {{ destroyed: false, query: '', allowAutoFocus: false, type: 'all', scopeMode: 'all',
    overlayState: {{ open: false, comparePickerQuery: '', comparePickerQueryB: '',
        comparePickerDraft: null, comparePickerDraftB: null }},
    overlayCompareChoosersRefresh: () => {{ refreshes += 1; }} }};
const searchInput = makeBox();
let external = false;
const isExternalOverlay = () => external;
const data = {{ assets: [{{ asset_id: 'a1', name: 'take_0012.mp4' }}, {{ asset_id: 'a2', name: 'song.wav' }}] }};
const assetMatchesCurrentScope = () => true;
const assetMatchesCurrentFilter = (asset) => asset.name.includes(state.query);
const persistScopeMode = () => {{}}, persistInspectorCollapsed = () => {{}}, clearUsageView = () => {{}};
const revealAssetFolder = () => {{}};
const applySelection = (ids) => {{ render(); return ids; }};
{settles}
{functions}
{main}
const chooserBoxes = {{}};
for (const side of ['A', 'B']) {{
    const search = makeBox();
    chooserBoxes[side] = search;
{chooser}
}}
{body}
"""


def test_settle_helper_restarts_and_cancels():
    result = _run(f"""
import {{ createSearchSettle, isSearchApplyKey, SEARCH_SETTLE_MS }} from {json.dumps(SETTLE.as_uri())};
const calls = [];
let timer = null;
const settle = createSearchSettle({{ apply: () => calls.push('apply'), delayMs: 100,
    setTimer: (fn) => {{ timer = fn; return 1; }}, clearTimer: () => {{ timer = null; }} }});
settle.schedule(); settle.schedule();
timer();
const afterFire = calls.length;
settle.schedule(); settle.cancel();
console.log(JSON.stringify({{ afterFire, calls: calls.length, cancelled: timer === null,
    delay: SEARCH_SETTLE_MS,
    enter: isSearchApplyKey({{ key: 'Enter', keyCode: 13 }}),
    composing: isSearchApplyKey({{ key: 'Enter', isComposing: true }}),
    ime229: isSearchApplyKey({{ key: 'Enter', keyCode: 229 }}),
    other: isSearchApplyKey({{ key: 'a' }}) }}));
""")
    assert result == {"afterFire": 1, "calls": 1, "cancelled": True, "delay": 250,
                      "enter": True, "composing": False, "ime229": False, "other": False}


def test_a_burst_of_typing_applies_once_after_the_pause():
    result = _run(_harness("""
searchInput.type('c'); advance(100); searchInput.type('ci'); advance(100); searchInput.type('cin');
const during = { renders, query: state.query, box: searchInput.value };
advance(SEARCH_SETTLE_MS - 1);
const justBefore = renders;
advance(1);
console.log(JSON.stringify({ during, justBefore, renders, query: state.query, autoFocus: state.allowAutoFocus }));
"""))
    assert result == {"during": {"renders": 0, "query": "", "box": "cin"}, "justBefore": 0,
                      "renders": 1, "query": "cin", "autoFocus": True}


def test_enter_and_emptying_apply_at_once_but_not_while_composing():
    result = _run(_harness("""
searchInput.type('h3');
searchInput.key('Enter', { isComposing: true });
const composing = [renders, state.query];
searchInput.key('Enter');
const entered = [renders, state.query];
advance(1000);
const noSecond = renders;
searchInput.type('h3x'); searchInput.type('');
const emptied = [renders, state.query];
advance(1000);
searchInput.key('Enter');
console.log(JSON.stringify({ composing, entered, noSecond, emptied, idleEnter: renders }));
"""))
    assert result == {"composing": [0, ""], "entered": [1, "h3"], "noSecond": 1,
                      "emptied": [2, ""], "idleEnter": 2}


def test_only_explicit_search_changes_write_the_box():
    # Any paint (setData, a projection event, a take arriving) reads the applied
    # query and must never write the box, or it would erase pending typing.
    source = _source()
    writers = {name for name in re.findall(r"^    (?:async )?function (\w+)\(", source, re.M)
               if "searchInput.value =" in _function(source, name)}
    assert writers == {"addSearchToken", "removeSearchToken", "revealAsset"}


def test_a_search_landing_during_a_gallery_inspect_waits_for_it_to_close():
    result = _run(_harness("""
searchInput.type('h3');
state.overlayState.open = true;
advance(SEARCH_SETTLE_MS);
const held = [state.query, searchInput.value, renders];
state.overlayState.open = false;
applyTypedSearch();
const closed = [state.query, renders];
external = true; state.overlayState.open = true;
searchInput.type('h3 song');
advance(SEARCH_SETTLE_MS);
console.log(JSON.stringify({ held, closed, external: [state.query, renders] }));
"""))
    assert result == {"held": ["", "h3", 0], "closed": ["h3", 1], "external": ["h3 song", 2]}


def test_nothing_applies_while_an_ime_composes():
    result = _run(_harness("""
searchInput.type('ka');
searchInput.compose('かな');
advance(1000);
const composing = [state.query, renders];
searchInput.commit();
advance(SEARCH_SETTLE_MS);
state.overlayState.open = true;
chooserBoxes.A.compose('かな');
const draft = compareSearchBoxText('A');
advance(1000);
const sideComposing = state.overlayState.comparePickerQuery;
chooserBoxes.A.commit();
advance(SEARCH_SETTLE_MS);
console.log(JSON.stringify({ composing, committed: [state.query, renders], draft, sideComposing,
    sideCommitted: state.overlayState.comparePickerQuery }));
"""))
    assert result == {"composing": ["", 0], "committed": ["かな", 1], "draft": "かな",
                      "sideComposing": "", "sideCommitted": "かな"}


def test_a_click_during_the_pause_keeps_the_typed_text():
    result = _run(_harness("""
searchInput.type('cinem');
toggleSearchToken('field:sampler_name=euler');
const added = [state.query, searchInput.value, renders];
advance(1000);
const settled = renders;
searchInput.type('cinem field:sampler_name=euler lora');
toggleSearchToken('lora');
const typedThenClicked = state.query;
searchInput.type('song');
removeSearchToken('absent');
console.log(JSON.stringify({ added, settled, typedThenClicked, removeAbsent: [state.query, renders] }));
"""))
    assert result == {
        "added": ["cinem field:sampler_name=euler", "cinem field:sampler_name=euler", 1],
        "settled": 1,
        "typedThenClicked": "cinem field:sampler_name=euler",
        "removeAbsent": ["song", 3],
    }


def test_a_reveal_takes_the_typing_into_account_and_cancels_the_pause():
    result = _run(_harness("""
searchInput.type('take');
revealAsset('a1');
const kept = [state.query, searchInput.value, renders];
advance(1000);
const noLatePaint = renders;
searchInput.type('take_9');
revealAsset('a2');
console.log(JSON.stringify({ kept, noLatePaint, cleared: [state.query, searchInput.value] }));
"""))
    assert result == {"kept": ["take", "take", 1], "noLatePaint": 1, "cleared": ["", ""]}


def test_each_compare_side_keeps_its_own_draft_through_refreshes():
    result = _run(_harness("""
state.overlayState.open = true;
chooserBoxes.A.type('foo');
advance(100);
chooserBoxes.B.type('bar');
// A refresh of either side, a take arriving or a projection event, repaints
// both lists; each box is rewritten from compareSearchBoxText.
state.overlayCompareChoosersRefresh();
const boxes = [compareSearchBoxText('A'), compareSearchBoxText('B')];
const applied = [state.overlayState.comparePickerQuery, state.overlayState.comparePickerQueryB];
advance(SEARCH_SETTLE_MS - 100);
const afterA = [state.overlayState.comparePickerQuery, state.overlayState.comparePickerQueryB, refreshes];
advance(100);
const afterB = [state.overlayState.comparePickerQuery, state.overlayState.comparePickerQueryB, refreshes];
console.log(JSON.stringify({ boxes, applied, afterA, afterB,
    drafts: [state.overlayState.comparePickerDraft, state.overlayState.comparePickerDraftB] }));
"""))
    assert result == {"boxes": ["foo", "bar"], "applied": ["", ""], "afterA": ["foo", "", 2],
                      "afterB": ["foo", "bar", 3], "drafts": [None, None]}


def test_compare_enter_click_emptying_and_close():
    result = _run(_harness("""
state.overlayState.open = true;
chooserBoxes.B.type('woman');
chooserBoxes.B.key('Enter');
const entered = [state.overlayState.comparePickerQueryB, refreshes];
chooserBoxes.A.type('cine');
toggleCompareSearchToken('A', 'field:x=1');
const clicked = [state.overlayState.comparePickerQuery, compareSearchBoxText('A')];
chooserBoxes.A.type('');
const emptied = state.overlayState.comparePickerQuery;
chooserBoxes.A.type('late');
chooserBoxes.B.type('late');
resetCompareSearchDrafts();
state.overlayState.open = false;
advance(1000);
const closed = [state.overlayState.comparePickerQuery, state.overlayState.comparePickerQueryB,
    compareSearchBoxText('A'), compareSearchBoxText('B')];
// A stray timer after close applies nothing.
state.overlayState.comparePickerDraft = 'stray';
applyCompareDraft('A');
console.log(JSON.stringify({ entered, clicked, emptied, closed, stray: state.overlayState.comparePickerQuery }));
"""))
    assert result == {"entered": ["woman", 1], "clicked": ["cine field:x=1", "cine field:x=1"],
                      "emptied": "", "closed": ["", "woman", "", "woman"], "stray": ""}


def test_parse_is_memoized_per_query_string():
    source = _source()
    code = source[source.index("function parseAssetSearchQuery("):source.index("// The one authority for which")]
    query_url = (ROOT / "web" / "js" / "gallery_search_query.js").as_uri()
    result = _run(f"import {{ parseGallerySearch }} from {json.dumps(query_url)};\n" + code + """
const a = parseAssetSearchQuery('h3 kind:video'), b = parseAssetSearchQuery('h3 kind:video');
const c = parseAssetSearchQuery('h3');
for (let i = 0; i < 10; i += 1) parseAssetSearchQuery(`q${i}`);
console.log(JSON.stringify({ same: a === b, different: a !== c, names: a.nameTerms, kinds: a.kindTerms,
    evicted: parseAssetSearchQuery('h3 kind:video') !== a, size: parsedSearchQueries.size }));
""")
    assert result == {"same": True, "different": True, "names": ["h3"], "kinds": ["video"],
                      "evicted": True, "size": 8}


def test_the_gallery_wires_the_pause_where_the_plan_says():
    source = _source()
    rows = re.search(r"        const renderRows = \(\{ searchSettled = false \} = \{\}\) => \{.*?^        \};\n", source, re.M | re.S)[0]
    assert "search.value = compareSearchBoxText(side);" in rows
    destroy = _function(source, "destroy")
    assert "searchSettle.cancel();" in destroy
    for name in ("closeInspectOverlay", "startInspectOverlay"):
        assert "resetCompareSearchDrafts();" in _function(source, name), name
    close = _function(source, "closeInspectOverlay")
    # Held typing applies once the overlay is gone.
    assert close.index("state.overlayState.open = false;") < close.index("applyTypedSearch();")
