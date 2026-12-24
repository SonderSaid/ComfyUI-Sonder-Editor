"""Inspect's At end: Stop / Loop / Next (feature break Plan B, Phase 2).

The next-item rule runs as imported (inspect_overlay_scope.js) and the setting
through the real editor_settings.js. On the overlay, the gallery's real
renderInspectOverlay, renderSingleOverlay (its audio and video branches),
attachEndOfMedia and Play next run on the render harness of
test_view_inspect_items_js, with media elements that record play() and fire
their events when told to.
"""
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from test_view_inspect_items_js import RENDER, _RENDER_FUNCTIONS, _fn, node_run

ROOT = Path(__file__).resolve().parents[1]
SCOPE = ROOT / "web" / "js" / "inspect_overlay_scope.js"
SETTINGS = ROOT / "web" / "js" / "editor_settings.js"
GALLERY = ROOT / "web" / "js" / "shared_asset_gallery.js"


def _run(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for Inspect tests")
    result = subprocess.run([node, "--input-type=module", "-e", script],
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# ── The next playable item ───────────────────────────────────────────────────

def test_next_playable_walks_arrow_order_skips_what_cannot_play_and_wraps():
    result = _run(f"""
import {{ nextPlayableOverlayItem, externalOverlayAsset }} from {json.dumps(SCOPE.as_uri())};
const a = (asset_id, asset_type, extra = {{}}) => ({{ asset_id, asset_type, path: `${{asset_id}}.x`, ...extra }});
const list = [a('v1', 'video'), a('img', 'image'), a('art', 'artifact'), a('gone', 'audio', {{ missing: true }}),
    a('trash', 'video', {{ trashed_at: 1 }}), a('nopath', 'audio', {{ path: '' }}), a('blk', 'video'), a('a1', 'audio'), a('a2', 'audio')];
const blocked = {{ isBlocked: (item) => item.asset_id === 'blk' }};
const next = (id, items = list) => nextPlayableOverlayItem(items, id, blocked)?.asset_id ?? null;
const panes = [externalOverlayAsset({{ id: 'p0', kind: 'video' }}), externalOverlayAsset({{ id: 'p1', kind: 'video', live: true }}),
    externalOverlayAsset({{ id: 'p2', kind: 'image' }}), externalOverlayAsset({{ id: 'p3', kind: 'audio' }})];
console.log(JSON.stringify({{
    fromFirst: next('v1'), fromA1: next('a1'), wraps: next('a2'),
    unknownCurrent: next('nope'), onlyOne: next('v1', [a('v1', 'video'), a('img', 'image')]),
    noneButCurrentImage: next('img', [a('img', 'image')]), empty: next('v1', []),
    panes: [nextPlayableOverlayItem(panes, 'p0')?.asset_id, nextPlayableOverlayItem(panes, 'p3')?.asset_id],
    liveFlag: panes[1].live, unblocked: nextPlayableOverlayItem(list, 'v1')?.asset_id,
}}));
""")
    assert result == {"fromFirst": "a1", "fromA1": "a2", "wraps": "v1", "unknownCurrent": "v1", "onlyOne": "v1",
                      "noneButCurrentImage": None, "empty": None, "panes": ["p3", "p0"], "liveFlag": True,
                      "unblocked": "blk"}


def test_the_setting_defaults_to_stop_and_keeps_only_known_choices():
    def stored(value):
        return {"inspector": {"endOfMedia": value}} if value is not None else None
    script = """
globalThis.window = { localStorage: { getItem: () => STORED, setItem() {} }, addEventListener() {} };
globalThis.localStorage = window.localStorage;
const mod = await import(MODULE);
console.log(JSON.stringify([mod.getEditorSettings().inspector.endOfMedia, [...mod.VALID_END_OF_MEDIA]]));
"""
    results = {}
    for value in (None, "loop", "next", "stop", "shuffle", 3):
        raw = stored(value)
        results[str(value)] = _run(script.replace("STORED", json.dumps(json.dumps(raw)) if raw else "null")
                                   .replace("MODULE", json.dumps(SETTINGS.as_uri())))[0]
    assert results == {"None": "stop", "loop": "loop", "next": "next", "stop": "stop", "shuffle": "stop", "3": "stop"}


# ── The gallery's settings subscriber ────────────────────────────────────────

def test_a_change_of_at_end_alone_skips_the_gallery_render():
    source = GALLERY.read_text(encoding="utf-8").replace("\r\n", "\n")
    block = re.search(r"^    function applyEndOfMediaSetting\(.*?^    const unsubscribeSettings = subscribeEditorSettings\(.*?^    \}\);\n",
                      source, re.M | re.S)[0]
    apply_settings = re.search(r"^    function applyGallerySettings\(.*?^    \}\n", source, re.M | re.S)[0]
    result = _run("""
const VALID_END_OF_MEDIA = new Set(['stop', 'loop', 'next']);
const { onlyRunCardChanged } = await import(SETTINGS_URL);
let listener = null, renders = 0, applied = 0;
const subscribeEditorSettings = (fn) => { listener = fn; return () => {}; };
const base = { gallery: { sortMode: 'newest' }, inspector: { compareLayout: 'divider', endOfMedia: 'stop' } };
const initialSettings = JSON.parse(JSON.stringify(base));
const getEditorSettings = () => JSON.parse(JSON.stringify(base));
const state = { overlayState: { endOfMedia: 'stop', applyEndOfMedia: () => { applied += 1; } } };
const detailLoader = { applySettings: () => false };
const syncDetailDemand = () => {}, updateControlState = () => {}, render = () => { renders += 1; };
const SORT_OPTIONS = [{ value: 'newest' }, { value: 'oldest' }], DEFAULT_SORT_MODE = 'newest';
const normalizeGalleryTab = (v) => v, normalizeGalleryScope = (v) => v, normalizeGalleryView = (v) => v;
const DEFAULT_EDITOR_SETTINGS = { gallery: {} }, DEFAULT_INSPECTOR_SETTINGS = {};
""".replace("SETTINGS_URL", json.dumps(SETTINGS.as_uri())) + apply_settings + block + """
const send = (patch) => listener(JSON.parse(JSON.stringify({ ...base, ...patch, inspector: { ...base.inspector, ...(patch.inspector || {}) } })));
send({ inspector: { endOfMedia: 'next' } });
const onlyAtEnd = [renders, applied, state.overlayState.endOfMedia];
send({ inspector: { endOfMedia: 'next' } });
const unchanged = renders;
send({ inspector: { endOfMedia: 'loop', compareLayout: 'sideBySide' } });
const both = [renders, state.overlayState.endOfMedia, state.overlayState.compareLayout];
send({ gallery: { sortMode: 'oldest' }, inspector: { endOfMedia: 'loop', compareLayout: 'sideBySide' } });
console.log(JSON.stringify({ onlyAtEnd, unchanged, both, other: renders }));
""")
    # An unchanged notification still renders: a control may set its local
    # state and rely on that render.
    assert result == {"onlyAtEnd": [0, 1, "next"], "unchanged": 1, "both": [2, "loop", "sideBySide"], "other": 3}


# ── The overlay ──────────────────────────────────────────────────────────────

_EXTRA_FUNCTIONS = ("applyEndOfMediaSetting", "showOverlayItem", "dropAutoplayIntent", "endOfMediaChoice", "playNextAfterEnded",
                    "attachEndOfMedia", "restoreOverlayMediaPlayback", "renderSingleOverlay")

# The shared harness stands in for the single view; here the real one runs.
_STUB = RENDER[RENDER.index("const renderSingleOverlay = "):RENDER.index("const renderCompareOverlay = ")]

# Media elements that record play() and fire their events when told to; the
# single view's other helpers as no-ops. `blk` is a video that needs a proxy.
_MEDIA = r"""
const VALID_END_OF_MEDIA = new Set(['stop', 'loop', 'next']);
const medias = [];
let refusePlay = false, holdPlay = false;
const makeMedia = (el) => Object.assign(el, { paused: true, ended: false, loop: false, currentTime: 0, readyState: 0, duration: NaN, plays: 0,
    play() { this.plays += 1; if (refusePlay) return Promise.reject(new Error('NotAllowedError'));
        // A play() still pending, rejected later as a teardown would (AbortError).
        if (holdPlay) return new Promise((resolve, reject) => { this.abortPlay = () => reject(new Error('AbortError')); });
        this.paused = false; return Promise.resolve(); },
    pause() { if (this.paused) return; this.paused = true; this.dispatch('pause'); } });
const createElement = document.createElement;
document.createElement = (tag) => { const el = createElement(tag); if (tag === 'video' || tag === 'audio') medias.push(makeMedia(el)); return el; };
const loaded = (m) => { m.readyState = 1; m.duration = 10; m.dispatch('loadedmetadata'); };
// Playing again leaves the end, as a real element does.
const playing = (m) => { m.paused = false; m.ended = false; m.dispatch('playing'); };
const reachEnd = (m) => { m.currentTime = 10; m.ended = true; if (!m.paused) { m.paused = true; m.dispatch('pause'); } m.dispatch('ended'); };
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const blockedIds = new Set(['blk']);
const videoBlocked = (a) => blockedIds.has(a.asset_id);
const loadGalleryMediaAsBlob = () => ({ cleanup() {} });
const renderInteractiveWaveform = () => ({ el: document.createElement('div'), cleanup() {} });
const mountMediaScrubBar = () => ({ el: document.createElement('div'), cleanup() {} });
let decodeFailure = null;
const watchVideoDecodeFailure = (video, onUnavailable) => { decodeFailure = onUnavailable; return () => {}; };
const attachZoomPan = () => () => {}, attachRightClickVideoScrub = () => () => {};
const buildThumbnailUrl = () => '', applyThumbnailPlaceholder = () => {}, blockedNoticeText = () => '', proxyBuildNowButton = () => null;
const renderWaveformPanel = () => ({ el: document.createElement('div'), cleanup() {} });
const configureDecodedImage = () => () => {}, clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const THEME = {}, EXTERNAL_UNPLAYABLE = '';
const shown = () => state.overlayState.assetId;
const latest = () => medias.at(-1);
const atEndLabels = () => labels().filter((t) => ['Stop', 'Loop', 'Next'].includes(t));
const clickLabel = (text) => state.overlayState.overlayEl.find((el) => el.tagName === 'BUTTON' && el.textContent === text).click();
"""


def _run_overlay(assets: str, body: str):
    assert RENDER.count(_STUB) == 1
    missing_stub = "assetIsMissing = () => false"
    assert RENDER.count(missing_stub) == 1
    harness = RENDER.replace(_STUB, "").replace(missing_stub, "assetIsMissing = (a) => !!a?.missing").replace(
        "const data = { assets: [{ asset_id: 'x', asset_type: 'video', name: 'X', path: 'x.mp4' }, "
        "{ asset_id: 'y', asset_type: 'video', name: 'Y', path: 'y.mp4' }] };",
        f"const data = {{ assets: {assets} }};")
    assert harness != RENDER.replace(_STUB, "")
    functions = [name for name in _RENDER_FUNCTIONS if name not in _EXTRA_FUNCTIONS] + list(_EXTRA_FUNCTIONS)
    imports = (f"const {{ nextPlayableOverlayItem }} = await import({json.dumps(SCOPE.as_uri())});\n"
               f"const {{ isTextArtifact }} = await import({json.dumps((GALLERY.parent / 'output_text.js').as_uri())});\n")
    script = harness + imports + _MEDIA + "".join(_fn(name) for name in functions) + body \
        + "\nconsole.log('RESULT=' + JSON.stringify(out));"
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "render.mjs"
        path.write_text(script, encoding="utf-8")
        return node_run(f"await import({json.dumps(path.as_uri())});")


_ASSETS = """[
    { asset_id: 'v1', asset_type: 'video', name: 'V1', path: 'v1.mp4' },
    { asset_id: 'img', asset_type: 'image', name: 'I', path: 'i.png' },
    { asset_id: 'a1', asset_type: 'audio', name: 'A1', path: 'a1.wav' },
    { asset_id: 'blk', asset_type: 'video', name: 'B', path: 'b.mkv' },
    { asset_id: 'a2', asset_type: 'audio', name: 'A2', path: 'a2.wav' },
]"""


def test_next_opens_the_next_playable_item_and_plays_it_through_rebuilds():
    out = _run_overlay(_ASSETS, """
openInspectOverlay(data.assets[0]);
const opened = latest(); loaded(opened);
out.manualOpen = [opened.plays, atEndLabels()];
clickLabel('Next');
out.choice = state.overlayState.endOfMedia;
playing(opened); reachEnd(opened);
out.afterEnd = [shown(), latest().tagName];
// A paint or a proxy rebuilds the item before it can play: the intent holds.
renderInspectOverlay();
const rebuilt = latest(); loaded(rebuilt);
out.rebuilt = [medias.length, rebuilt.plays, rebuilt.currentTime, !!state.overlayState.pendingAutoplay];
playing(rebuilt);
out.cleared = state.overlayState.pendingAutoplay;
reachEnd(rebuilt);
out.second = shown();
const a2 = latest(); loaded(a2); playing(a2); reachEnd(a2);
out.wrapped = [shown(), latest().tagName];
loaded(latest());
out.wrappedPlays = latest().plays;
""")
    assert out["manualOpen"] == [0, ["Stop", "Loop", "Next"]]
    assert out["choice"] == "next"
    assert out["afterEnd"] == ["a1", "AUDIO"]
    assert out["rebuilt"][1:] == [1, 0, True]
    assert out["cleared"] is None
    assert out["second"] == "a2"
    # Past the last: the first, skipping the image and the blocked video.
    assert out["wrapped"] == ["v1", "VIDEO"] and out["wrappedPlays"] == 1


def test_an_end_reached_while_paused_or_stale_never_advances():
    out = _run_overlay(_ASSETS, """
state.overlayState.endOfMedia = 'next';
openInspectOverlay(data.assets[2]);
const first = latest(); loaded(first);
// A seek or click at the very end while paused fires ended too.
reachEnd(first);
out.paused = shown();
playing(first); first.pause();
reachEnd(first);
out.pausedAgain = shown();
// Stop: playing to the end stays put.
state.overlayState.endOfMedia = 'stop';
playing(first); reachEnd(first);
out.stop = shown();
// After close, the old element's end does nothing.
state.overlayState.endOfMedia = 'next';
playing(first);
closeInspectOverlay();
reachEnd(first);
out.closed = [state.overlayState.open, state.overlayState.assetId];
""")
    assert out == {"paused": "a1", "pausedAgain": "a1", "stop": "a1", "closed": [False, ""]}


def test_loop_applies_to_the_live_element_and_the_only_playable_item_replays_in_place():
    out = _run_overlay("""[
    { asset_id: 'a1', asset_type: 'audio', name: 'A1', path: 'a1.wav' },
    { asset_id: 'img', asset_type: 'image', name: 'I', path: 'i.png' },
]""", """
openInspectOverlay(data.assets[0]);
const media = latest(); loaded(media);
clickLabel('Loop');
out.loop = [media.loop, state.overlayState.endOfMedia];
clickLabel('Next');
out.nextLoop = media.loop;
playing(media); reachEnd(media);
out.replay = [shown(), medias.length, media.currentTime, media.plays];
""")
    assert out["loop"] == [True, "loop"]
    assert out["nextLoop"] is False
    assert out["replay"] == ["a1", 1, 0, 1]


def test_a_refused_play_drops_the_intent_and_arrows_or_a_new_open_never_play():
    out = _run_overlay(_ASSETS, """
state.overlayState.endOfMedia = 'next';
openInspectOverlay(data.assets[0]);
const first = latest(); loaded(first); playing(first);
refusePlay = true;
reachEnd(first);
loaded(latest());
await settle();
out.refused = [shown(), state.overlayState.pendingAutoplay];
refusePlay = false;
renderInspectOverlay(); loaded(latest());
out.afterRefusal = latest().plays;
// An arrow while an intent waits leaves it behind.
state.overlayState.pendingAutoplay = { session: state.overlaySession, signature: 's:a2' };
press('ArrowDown');
loaded(latest());
out.arrow = [shown(), latest().plays, state.overlayState.pendingAutoplay];
// A fresh open drops it too.
state.overlayState.pendingAutoplay = { session: state.overlaySession, signature: 's:a2' };
openInspectOverlay(data.assets[4]);
loaded(latest());
out.open = [shown(), latest().plays];
""")
    assert out["refused"] == ["a1", None]
    assert out["afterRefusal"] == 0
    assert out["arrow"] == ["blk", 0, None]
    assert out["open"] == ["a2", 0]


def test_compare_drawing_one_item_has_no_at_end():
    out = _run_overlay("""[
    { asset_id: 'v1', asset_type: 'video', name: 'V1', path: 'v1.mp4' },
    { asset_id: 'img', asset_type: 'image', name: 'I', path: 'i.png' },
]""", """
state.overlayState.endOfMedia = 'loop';
openInspectOverlay(data.assets[0]);
out.single = [atEndLabels().length, latest().loop];
state.overlayState.compareMode = true;
renderInspectOverlay();
out.compare = [atEndLabels().length, latest().loop];
""")
    assert out["single"] == [3, True]
    assert out["compare"] == [0, False]


def test_a_live_sampling_preview_has_no_at_end():
    out = _run_overlay(_ASSETS, """
state.overlayState.endOfMedia = 'loop';
const live = items(['video', 'video']);
live[0].live = true;
inspectExternal(session(live));
out.live = [atEndLabels().length, latest().loop];
press('ArrowDown');
out.other = [atEndLabels().length, latest().loop];
""")
    assert out == {"live": [0, False], "other": [3, True]}


_TWO_VIDEOS = """[
    { asset_id: 'v1', asset_type: 'video', name: 'V1', path: 'v1.mp4' },
    { asset_id: 'v2', asset_type: 'video', name: 'V2', path: 'v2.mp4' },
]"""

_TO_V2 = """
state.overlayState.endOfMedia = 'next';
openInspectOverlay(data.assets[0]);
const first = latest(); loaded(first); playing(first); reachEnd(first);
out.next = [shown(), !!state.overlayState.pendingAutoplay];
"""


def test_a_next_item_that_turns_blocked_before_it_plays_never_starts_later():
    out = _run_overlay(_TWO_VIDEOS, _TO_V2 + """
blockedIds.add('v2');
renderInspectOverlay();
out.blocked = state.overlayState.pendingAutoplay;
blockedIds.delete('v2');
renderInspectOverlay(); loaded(latest());
out.proxyArrived = latest().plays;
""")
    assert out == {"next": ["v2", True], "blocked": None, "proxyArrived": 0}


def test_compare_toggled_before_the_next_item_plays_drops_the_intent():
    out = _run_overlay(_TWO_VIDEOS, _TO_V2 + """
state.overlayState.compareMode = true;
renderInspectOverlay();
state.overlayState.compareMode = false;
renderInspectOverlay(); loaded(latest());
out.back = [shown(), latest().plays, state.overlayState.pendingAutoplay];
""")
    assert out == {"next": ["v2", True], "back": ["v2", 0, None]}


def test_a_next_item_that_cannot_decode_never_starts_on_a_rebuild():
    out = _run_overlay(_TWO_VIDEOS, _TO_V2 + """
decodeFailure({ decode: true });
out.failed = state.overlayState.pendingAutoplay;
renderInspectOverlay(); loaded(latest());
out.rebuilt = latest().plays;
""")
    assert out == {"next": ["v2", True], "failed": None, "rebuilt": 0}


def test_a_choice_from_another_tab_reaches_the_open_element():
    out = _run_overlay(_TWO_VIDEOS, """
openInspectOverlay(data.assets[0]);
const media = latest(); loaded(media);
applyEndOfMediaSetting({ inspector: { endOfMedia: 'loop' } });
out.loop = [media.loop, state.overlayState.endOfMedia];
applyEndOfMediaSetting({ inspector: { endOfMedia: 'shuffle' } });
out.unknown = [media.loop, state.overlayState.endOfMedia];
""")
    assert out == {"loop": [True, "loop"], "unknown": [False, "stop"]}


def test_a_next_item_whose_file_goes_missing_never_starts_when_it_returns():
    out = _run_overlay(_TWO_VIDEOS, _TO_V2 + """
data.assets[1].missing = true;
renderInspectOverlay();
out.missing = state.overlayState.pendingAutoplay;
delete data.assets[1].missing;
renderInspectOverlay(); loaded(latest());
out.back = latest().plays;
""")
    assert out == {"next": ["v2", True], "missing": None, "back": 0}


def test_a_torn_down_play_rejecting_late_keeps_the_intent_for_the_rebuild():
    out = _run_overlay(_TWO_VIDEOS, _TO_V2 + """
holdPlay = true;
const pending = latest(); loaded(pending);
renderInspectOverlay();
pending.abortPlay();
await settle();
out.kept = !!state.overlayState.pendingAutoplay;
holdPlay = false;
renderInspectOverlay(); loaded(latest());
out.plays = latest().plays;
""")
    assert out == {"next": ["v2", True], "kept": True, "plays": 1}
