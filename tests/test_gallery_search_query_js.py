"""Readable gallery search (feature break Plan B, Phase 4).

The grammar and word rules (`gallery_search_query.js`), the search lines each
tracked display type gives (`tracked_metadata_renderers.js`), the readable LoRA
`field:` token, and the gallery's use of them: `any:` clauses, plain words that
also find short metadata, and the projection's demand.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"
QUERY = JS / "gallery_search_query.js"
RENDERERS = JS / "tracked_metadata_renderers.js"
COPY = JS / "gallery_copy_values.js"
DETAILS = JS / "asset_provenance_details.js"
GALLERY = JS / "shared_asset_gallery.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is required")


def _run(code):
    completed = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True,
                               text=True, encoding="utf-8", check=False)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _imports():
    return (f"import * as Q from {json.dumps(QUERY.as_uri())};\n"
            f"import * as R from {json.dumps(RENDERERS.as_uri())};\n"
            f"import {{ CONTROLS_TRUNCATED_MARKER }} from {json.dumps(COPY.as_uri())};\n")


def _inner(source, name):
    match = re.search(rf"^    (?:async )?function {name}\(.*?^    \}}\n", source, re.M | re.S)
    assert match, name
    return match[0]


def _module(source, name):
    match = re.search(rf"^function {name}\(.*?^\}}\n", source, re.M | re.S)
    assert match, name
    return match[0]


# A LoRA stack, a Controls section (a capped prompt Control with its kept text, a
# native LoRA stack Control, a model Control), Modes and a generic section.
TRACKED = [
    {"label": "Power LoRA", "display_type": "power_loras", "fields": {
        "power_loras": [
            {"slot": 1, "name": "H3\\H3 Cinematic.safetensors", "strength": 0.7, "enabled": True},
            {"slot": 2, "name": "detail|tweaker 50%.safetensors", "strength": 1, "enabled": False},
        ],
        "enabled_lora_count": 1}},
    {"label": "Controls at run", "display_type": "controls",
     "fields": {"Prompt": "a korean woman walk… [truncated, full value in the source prompt]",
                "Stack": [{"slot": 1, "name": "StaticShotH3.safetensors", "strength": 0.5, "enabled": True,
                           "skipped": False}],
                "Model": "ltx-2.3-22b.safetensors", "Steps": "20"},
     "controls": [{"binding_id": "p", "field": "Prompt", "kind": "STRING"},
                  {"binding_id": "s", "field": "Stack", "kind": "ROWS", "display_type": "native_lora_stack"},
                  {"binding_id": "m", "field": "Model", "kind": "COMBO"},
                  {"binding_id": "n", "field": "Steps", "kind": "INT"}]},
    {"label": "Modes", "display_type": "modes", "fields": {"Camera": "Dolly in", "Look": "Night"}},
    {"label": "KSampler", "fields": {"sampler_name": "euler_ancestral", "scheduler": "karras", "cfg": 3.5,
                                     "tags": ["neon", "rain"], "clip_l": "a long clip text prompt"}},
]
SOURCES = [
    {"source": "prompt", "label": "Prompt", "text": "The Korean woman walking through cyberpunk rain"},
    {"source": "prompt_relay", "label": "Prompt Relay segment 1", "text": "she lights a cigarette in the corridor"},
    {"source": "controls_text", "key": "p", "label": "Prompt",
     "text": "a korean woman walking past neon signs at night"},
    {"source": "scene_name", "label": "Scene", "text": "Alley Chase"},
]


# ---------- grammar ----------

def test_any_clauses_run_to_the_next_any_or_prefixed_token():
    result = _run(_imports() + r"""
const words = (clause) => clause.map((w) => w.t);
const p = Q.parseGallerySearch('take 12 any:lora cinema 0.7 on ANY: woman  smoking kind:video late any: field:power_loras=a%20b|strength=1|off tracked:Seed');
const spaced = Q.parseGallerySearch('any: lora any:');
console.log(JSON.stringify({
  names: p.nameTerms, plain: p.plainWords.map((e) => [e.term, e.metadata]),
  clauses: p.anyClauses.map(words), kinds: p.kindTerms, tracked: p.trackedTerms,
  field: p.fieldTerms, spaced: spaced.anyClauses.map(words),
  strict: [Q.queryIsStrict(p), Q.queryIsStrict(Q.parseGallerySearch('cinematic')), Q.queryIsStrict(spaced)],
  demand: [Q.queryDemand(p), Q.queryDemand(Q.parseGallerySearch('cinematic')), Q.queryDemand(Q.parseGallerySearch('12')),
           Q.queryDemand(Q.parseGallerySearch('kind:video')), Q.queryDemand(Q.parseGallerySearch('any:'))],
  strongest: [Q.strongestDemand([null, 'background', 'search']), Q.strongestDemand([null, 'background']), Q.strongestDemand([null])],
}));
""")
    # `late` follows a prefixed token, so it is a plain word again; an empty clause is dropped.
    assert result["names"] == ["take", "12", "late"]
    assert result["plain"] == [["take", True], ["12", False], ["late", True]]
    assert result["clauses"] == [["lora", "cinema", "0.7", "on"], ["woman", "smoking"]]
    assert result["kinds"] == ["video"] and result["tracked"] == ["seed"]
    assert result["field"] == [{"name": "power_loras", "value": "a b|strength=1|off", "raw": "a%20b|strength=1|off"}]
    assert result["spaced"] == [["lora"]]
    assert result["strict"] == [True, False, True]
    # A number-only plain word searches names only; `any:` alone asks nothing.
    assert result["demand"] == ["search", "background", None, None, None]
    assert result["strongest"] == ["search", "background", None]


def test_words_fold_case_and_accents_and_keep_numbers_whole():
    result = _run(_imports() + r"""
const t = (text) => Q.searchWords(text).map((w) => w.n === null ? w.t : `#${w.n}`);
console.log(JSON.stringify({
  accents: t('Cinématic NIGHT'), numbers: t('strength=-0.5 1e-3 x2 v1.5 0.70'),
  separators: t('static_shot-h3.safetensors'), cjk: t('模型 % X'),
}));
""")
    assert result["accents"] == ["cinematic", "night"]
    # `x2` is a word, not a number; a version's parts stay apart from the letters.
    assert result["numbers"] == ["strength", "#-0.5", "#0.001", "x2", "v1", "#5", "#0.7"]
    assert result["separators"] == ["static", "shot", "h3", "safetensors"]
    assert result["cjk"] == ["模型", "x"]


def test_word_rules_prefix_value_and_squashed():
    result = _run(_imports() + r"""
const line = Q.normalizeSearchLine('lora H3\\StaticShotH3_v2.safetensors strength 0.7 model 1.0 on');
const m = (query) => Q.lineMatchesWords(line, Q.searchWords(query));
console.log(JSON.stringify({
  prefix: m('lora stat 0.7 on'), wrongNumber: [m('0.75'), m('0.15'), m('7'), m('10')],
  sameValue: [m('1'), m('0.70'), m('1.00')],
  squashed: [m('staticshot'), m('shoth3'), m('hot')], none: m(''),
  cached: Q.normalizeSearchLine('lora H3\\StaticShotH3_v2.safetensors strength 0.7 model 1.0 on') === line,
}));
""")
    assert result["prefix"] is True
    assert result["wrongNumber"] == [False, False, False, False]
    assert result["sameValue"] == [True, True, True]
    # Inside the squashed line only from four characters: `hot` is not a prefix of any word.
    assert result["squashed"] == [True, True, False]
    assert result["none"] is False and result["cached"] is True


# ---------- search lines ----------

def _lines(extra=""):
    return _run(_imports() + f"const TRACKED = {json.dumps(TRACKED)}; const SOURCES = {json.dumps(SOURCES)};\n"
                + r"""
const lines = R.trackedSearchLines(TRACKED, SOURCES);
""" + extra)


def test_each_display_type_gives_lines_as_its_rows_and_cells_read():
    result = _lines(r"""
console.log(JSON.stringify({ lines: lines.map((l) => [l.text, l.short]), values: lines.map((l) => [l.text, l.value ?? null]),
  noSources: R.trackedSearchLines(TRACKED).length, bad: R.trackedSearchLines(null, null).length }));
""")
    lines = dict(result["lines"])
    texts = [text for text, _ in result["lines"]]
    assert lines["lora H3\\H3 Cinematic.safetensors strength 0.7 on"] is True
    assert lines["lora detail|tweaker 50%.safetensors strength 1 off"] is True
    # A count is not a name: numbers are for `any:`.
    assert lines["Power LoRA enabled_lora_count 1"] is False
    # A Control's kept text replaces its capped preview; the native stack inside Controls reads as LoRA rows.
    assert lines["Prompt a korean woman walking past neon signs at night"] is False
    assert not any("truncated" in text for text in texts)
    assert lines["lora StaticShotH3.safetensors strength 0.5 on"] is True
    assert lines["Model ltx-2.3-22b.safetensors"] is True and lines["Steps 20"] is False
    assert lines["Camera Dolly in"] is False and lines["Look Night"] is False
    assert lines["KSampler sampler_name euler_ancestral"] is True and lines["KSampler scheduler karras"] is True
    # A list field gives a line per element; a CLIP text input is a prompt, never short.
    assert lines["KSampler tags neon"] is False and lines["KSampler tags rain"] is False
    assert lines["KSampler clip_l a long clip text prompt"] is False
    assert lines["prompt The Korean woman walking through cyberpunk rain"] is False
    assert lines["prompt relay she lights a cigarette in the corridor"] is False
    assert lines["scene Alley Chase"] is False
    assert result["noSources"] == len(texts) - 3 and result["bad"] == 0
    # Plain words read a short line's value alone: a LoRA row's name, a field's value.
    values = {text: value for text, value in result["values"]}
    assert values["lora H3\\H3 Cinematic.safetensors strength 0.7 on"] == "H3\\H3 Cinematic.safetensors"
    assert values["KSampler sampler_name euler_ancestral"] == "euler_ancestral"
    assert values["Prompt a korean woman walking past neon signs at night"] == "a korean woman walking past neon signs at night"


def test_a_control_without_kept_text_reads_its_preview_without_the_marker():
    result = _run(_imports() + f"const TRACKED = {json.dumps(TRACKED)};\n" + r"""
const lines = R.trackedSearchLines(TRACKED, []).map((l) => l.text);
console.log(JSON.stringify({ prompt: lines.find((t) => t.startsWith('Prompt ')),
  marker: CONTROLS_TRUNCATED_MARKER }));
""")
    assert result["prompt"] == "Prompt a korean woman walk"
    assert result["marker"].strip() not in result["prompt"]


def test_long_values_and_prompts_are_never_short():
    result = _run(_imports() + r"""
const long = 'x'.repeat(201) + '.safetensors';
const lines = R.trackedSearchLines([{ label: 'Loader', fields: { ckpt_name: long, unet_name: 'flux.gguf',
  positive_prompt: 'model.safetensors', text: 'a vae' } }], []);
console.log(JSON.stringify(lines.map((l) => [l.text.slice(0, 30), l.short])));
""")
    # A model file in a prompt-named field is still short: the value is a file name.
    assert result == [["Loader ckpt_name " + "x" * 13, False], ["Loader unet_name flux.gguf", True],
                      ["Loader positive_prompt model.s", True], ["Loader text a vae", False]]


def test_drawn_rows_and_search_lines_say_the_same_words():
    """Render/search parity: a LoRA row draws the words its search line holds, and no others."""
    fake_dom = r"""
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.style = {}; this.dataset = {}; this.textContent = ''; this.title = ''; }
  get firstChild() { return this.children[0] || null; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.children.push(node); return node; }
  addEventListener() {} setAttribute() {} contains() { return false; }
  get text() { return [this.textContent, ...this.children.map((c) => c.text)].join(' ').trim(); }
}
globalThis.document = { createElement: (tag) => new El(tag) };
"""
    result = _run(_imports() + fake_dom + f"const TRACKED = {json.dumps(TRACKED)};\n" + r"""
const ctx = { style: (el) => el, CHROME: {}, formatGenerationValue: R.formatTrackedValue,
  fieldSearchToken: (k, v) => `field:${k}=${v}`, renderFieldGrid: () => document.createElement('div') };
const out = [];
const walk = (el, found = []) => { if (el.tag === 'button') found.push(el); for (const c of el.children || []) walk(c, found); return found; };
for (const [entry, field] of [[TRACKED[0], null], [TRACKED[1], 'Stack']]) {
  const dom = field ? R.renderTrackedFieldBody(entry, field, ctx) : R.renderTrackedSectionBody(entry, ctx).dom;
  const lines = R.trackedSearchLines([entry], []).filter((l) => l.text.startsWith('lora '));
  const rowButtons = walk(dom).filter((b) => / strength /.test(` ${b.text} `) || /\.safetensors/.test(b.text));
  const pairs = rowButtons.map((button, i) => {
    // A drawn row is `<slot>. <name>`, its strengths and its status; the line adds `lora`, drops the slot.
    const drawn = Q.searchWords(button.text.replace(/^\d+\.\s*/, '')).map((w) => w.t);
    const searched = Q.searchWords(lines[i].text).map((w) => w.t).filter((w) => w !== 'lora');
    return { extraDrawn: drawn.filter((w) => !searched.includes(w)), extraSearched: searched.filter((w) => !drawn.includes(w)) };
  });
  out.push({ rows: rowButtons.length, lines: lines.length, pairs });
}
console.log(JSON.stringify(out));
""")
    for section in result:
        assert section["rows"] == section["lines"] > 0
        assert all(pair == {"extraDrawn": [], "extraSearched": []} for pair in section["pairs"]), section


# ---------- readable LoRA token ----------

def test_a_clicked_lora_row_writes_a_readable_exact_token():
    result = _run(_imports() + f"const TRACKED = {json.dumps(TRACKED)};\n" + r"""
const entry = TRACKED[0];
const token = (row) => `field:power_loras=${R.encodePowerLoraFilterValue(row)}`;
const match = (tok, target = entry) => {
  const term = Q.parseGallerySearch(tok).fieldTerms[0];
  return R.trackedFieldMatchForEntry(target, term.name, term.value, term.raw);
};
const rows = entry.fields.power_loras;
const other = { ...entry, fields: { power_loras: [{ ...rows[0], strength: 0.75 }] } };
const offToOn = { ...entry, fields: { power_loras: [{ ...rows[1], enabled: true }] } };
const legacy = 'field:power_loras=' + encodeURIComponent(JSON.stringify({ n: rows[0].name, e: 1, s: '0.7' }));
const strengths = { slot: 1, name: 'a', strength: 1, model_strength: 0.5, clip_strength: '0.25', enabled: true };
console.log(JSON.stringify({
  tokens: rows.map(token), oneToken: rows.map(token).every((t) => Q.parseGallerySearch(t).fieldTerms.length === 1
    && Q.parseGallerySearch(t).nameTerms.length === 0),
  own: rows.map((row) => match(token(row))), otherStrength: match(token(rows[0]), other),
  offToOn: match(token(rows[1]), offToOn), legacy: match(legacy),
  typedUpper: match('field:power_loras=h3\\H3%20CINEMATIC.safetensors|strength=0.70|ON'),
  plainName: match('field:power_loras=cinematic'), strengths: R.encodePowerLoraFilterValue(strengths),
  strengthsMatch: match(token(strengths), { display_type: 'power_loras', fields: { power_loras: [strengths] } }),
  badKey: match('field:power_loras=h3|weight=1|on'),
}));
""")
    assert result["tokens"] == ["field:power_loras=H3\\H3%20Cinematic.safetensors|strength=0.7|on",
                                "field:power_loras=detail%7Ctweaker%2050%25.safetensors|strength=1|off"]
    assert result["oneToken"] is True
    assert result["own"] == [True, True]
    assert result["otherStrength"] is False and result["offToOn"] is False
    # The older JSON form, still in someone's search box, keeps matching.
    assert result["legacy"] is True
    assert result["typedUpper"] is True and result["plainName"] is True
    assert result["strengths"] == "a|strength=1|model=0.5|clip=0.25|on"
    assert result["strengthsMatch"] is True
    # Not the readable shape: falls back to the name substring, which `h3|weight=1|on` is not.
    assert result["badKey"] is False


def test_the_gallery_writes_readable_tokens_without_double_encoding():
    source = GALLERY.read_text(encoding="utf-8")
    token = _inner(source, "fieldSearchToken")
    result = _run(token + r"""
console.log(JSON.stringify([fieldSearchToken('power_loras', 'a%20b|on', { encoded: true }),
  fieldSearchToken('seed', 'a b'), fieldSearchToken('seed', 'a%20b')]));
""")
    assert result == ["field:power_loras=a%20b|on", "field:seed=a%20b", "field:seed=a%2520b"]
    for name in ("handleTrackedFieldClick", "handleTrackedFieldContextMenu"):
        assert "{ encoded: !!info.valueEncoded }" in _inner(source, name), name
    renderers = RENDERERS.read_text(encoding="utf-8")
    assert 'fieldSearchToken("power_loras", filterValue, { encoded: true })' in renderers
    assert "valueEncoded: true," in renderers


# ---------- the gallery's matching and demand ----------

def _gallery_harness():
    source = GALLERY.read_text(encoding="utf-8")
    module = "".join(_module(source, name) for name in ("assetDisplayName", "formatGenerationValue", "assetExtension"))
    module += source[source.index("function parseAssetSearchQuery("):source.index("function canOpenWorkflowFor(")]
    block = source[source.index("    function searchEntriesFor("):source.index("    // Compare pickers hold their own queries;")]
    inner = block + "".join(_inner(source, name) for name in (
        "comparePickerHasProjectionDemand", "prepareMetadataSearch", "plainSearchStatusLine", "assetMatchesParsedQuery"))
    return (f"import {{ formatTrackedValue, trackedFieldMatchForEntry, trackedSearchLines }} from {json.dumps(RENDERERS.as_uri())};\n"
            f"import {{ rememberControlsFullText }} from {json.dumps(COPY.as_uri())};\n"
            f"import {{ assetNeedsDetail, searchValueFromProvenance }} from {json.dumps(DETAILS.as_uri())};\n"
            f"import {{ lineMatchesWords, normalizeSearchLine, parseGallerySearch, queryDemand, queryIsStrict, strongestDemand }} "
            f"from {json.dumps(QUERY.as_uri())};\n"
            + module + r"""
const values = new Map(), ensured = [];
const searchProjection = { status: 'loading', get answers() { return this.status === 'ready' || !!this.updating; }, valueFor: (a) => values.get(a.asset_id),
  ensure: (args) => { ensured.push(args.priority); return searchProjection.status; } };
const state = { query: '', overlayState: { open: false, compareMode: false, comparePickerQuery: '', comparePickerQueryB: '' } };
const data = { assets: [] }; const dataListVersion = 1; const detailProjectId = () => 'p';
const renderMetadataSearchStatus = (status, opts) => ({ status, plain: !!opts?.plain });
""" + inner)


def test_any_needs_every_word_in_one_field_and_waits_for_the_first_answer():
    result = _run(_gallery_harness() + f"const TRACKED = {json.dumps(TRACKED)}; const SOURCES = {json.dumps(SOURCES)};\n" + r"""
const take = { asset_id: 'a', name: 'take_0012.mp4', provenance_revision: 'r1' };
values.set('a', { tracked: TRACKED, sources: SOURCES });
const m = (q) => assetMatchesParsedQuery(take, parseAssetSearchQuery(q));
const loading = m('any: lora cinematic 0.7 on');
searchProjection.updating = true; const updating = [m('any: lora cinematic 0.7 on'), m('any: nowhere')]; searchProjection.updating = false;
searchProjection.status = 'ready';
console.log(JSON.stringify({ loading, updating,
  oneRow: m('any: lora cinematic 0.7 on'), wrongState: m('any: lora cinematic 0.7 off'),
  acrossRows: m('any: cinematic 0.5'), prompt: m('any: korean woman cyberpunk'),
  promptAndScene: m('any: korean alley'), relay: m('any: the woman smoking in the corridor'),
  relayHit: m('any: lights cigarette corridor'), kept: m('any: neon signs night'),
  twoClauses: m('any: lora cinema 0.7 on any: alley chase'), oneFails: m('any: lora cinema any: nowhere'),
  name: m('any: take 12'), mode: m('any: camera dolly'), marker: m('any: truncated source'),
  withField: m('any: euler field:power_loras=h3%5Ch3%20cinematic.safetensors|strength=0.7|on'),
}));
""")
    assert result["loading"] is False
    # While only an update loads, the values already read answer.
    assert result["updating"] == [True, False]
    assert result["oneRow"] is True and result["wrongState"] is False
    # `cinematic` and `0.5` are in two different LoRA rows: no one field holds both.
    assert result["acrossRows"] is False
    assert result["prompt"] is True and result["promptAndScene"] is False
    assert result["relay"] is False and result["relayHit"] is True and result["kept"] is True
    assert result["twoClauses"] is True and result["oneFails"] is False
    assert result["name"] is True and result["mode"] is True and result["marker"] is False
    assert result["withField"] is True


def test_plain_words_find_names_first_and_short_metadata_never_prompts():
    result = _run(_gallery_harness() + f"const TRACKED = {json.dumps(TRACKED)}; const SOURCES = {json.dumps(SOURCES)};\n" + r"""
const take = { asset_id: 'a', name: 'take_0012.mp4', provenance_revision: 'r1' };
const inline = { asset_id: 'b', name: 'still.png', provenance_revision: 'r1',
  generation_params: { prompt: 'neon city', editor_export: { tracked_metadata: TRACKED } } };
const plain = { asset_id: 'c', name: 'notes.txt' };
const m = (asset, q) => assetMatchesParsedQuery(asset, parseAssetSearchQuery(q));
const before = [m(take, '12'), m(take, 'cinematic'), m(inline, 'cinematic'), m(plain, 'cinematic')];
values.set('a', { tracked: TRACKED, sources: SOURCES });
console.log(JSON.stringify({ before,
  adopted: m(take, 'cinematic'), number: [m(take, '0.7'), m(take, '5')], twoWords: m(take, 'euler karras'),
  prompt: [m(take, 'korean'), m(take, 'cyberpunk'), m(take, 'corridor'), m(take, 'alley'), m(take, 'dolly')],
  nameAndLora: m(take, 'take cinematic'), missing: m(take, 'take nowhere'),
  inline: [m(inline, 'staticshot'), m(inline, 'neon')], status: searchProjection.status,
  labels: ['clip', 'lora', 'on', 'off', 'strength', 'ksampler', 'sampler', 'scheduler', 'name', 'model', 'power']
    .filter((word) => m(take, word)),
  values: ['euler', 'karras', 'ltx', 'staticshot', 'tweaker', 'safetensors'].map((word) => m(take, word)),
  memo: searchLinesFor(inline) === searchLinesFor(inline) && searchValueFor(inline) === searchValueFor(inline),
  empty: searchValueFor(plain).sources.length,
}));
""")
    # Before the projection answers, names match and adopted values join; inline records answer at once.
    assert result["before"] == [True, False, True, False]
    assert result["adopted"] is True
    # A number alone searches names only (`take_0012.mp4` has neither 0.7 nor 5).
    assert result["number"] == [False, False]
    assert result["twoWords"] is True
    # Prompts, relay text, scene names and Modes are for `any:`; plain words never reach them.
    assert result["prompt"] == [False, False, False, False, False]
    assert result["nameAndLora"] is True and result["missing"] is False
    assert result["inline"] == [True, False]
    # Only a short line's value answers plain words, never its labels, keys or on/off.
    assert result["labels"] == []
    assert result["values"] == [True, True, True, True, True, True]
    assert result["status"] == "loading" and result["memo"] is True and result["empty"] == 0


def test_the_projection_is_asked_at_the_strongest_demand_showing():
    result = _run(_gallery_harness() + r"""
const ask = (q) => prepareMetadataSearch(parseAssetSearchQuery(q));
const out = { none: ask('kind:video'), plain: ask('cinematic'), strict: ask('any: lora') };
state.overlayState = { open: true, compareMode: true, comparePickerQuery: 'tracked:seed', comparePickerQueryB: '' };
state.query = 'cinematic';
out.raised = ask('cinematic');
out.demand = [projectionDemand(), comparePickerHasProjectionDemand()];
state.overlayState.compareMode = false;
out.closed = [projectionDemand(), comparePickerHasProjectionDemand()];
state.query = '';
out.idle = projectionDemand();
out.lines = [plainSearchStatusLine(parseAssetSearchQuery('cinematic'), 'loading'),
  plainSearchStatusLine(parseAssetSearchQuery('cinematic'), 'error'),
  plainSearchStatusLine(parseAssetSearchQuery('cinematic'), 'ready'),
  plainSearchStatusLine(parseAssetSearchQuery('any: x'), 'loading'),
  plainSearchStatusLine(parseAssetSearchQuery('12'), 'loading')];
console.log(JSON.stringify({ ...out, ensured }));
""")
    assert result["none"] == "ready"
    # A plain search from the main box is raised to `search` while a Compare picker holds a strict query.
    assert result["ensured"] == ["background", "search", "search"]
    assert result["demand"] == ["search", True] and result["closed"] == ["background", False]
    assert result["idle"] is None
    assert result["lines"] == [{"status": "loading", "plain": True}, {"status": "error", "plain": True}, None, None, None]


def test_the_gallery_wires_demand_where_the_plan_says():
    source = GALLERY.read_text(encoding="utf-8")
    assert "queryHasMetadataTerms" not in source and "comparePickerHasMetadataQuery" not in source
    render = _inner(source, "render")
    assert "if (!projectionDemand()) searchProjection.idle();" in render
    assert "plainSearchStatusLine(metadataQuery, metadataSearchStatus)" in render
    change = _inner(source, "handleSearchProjectionChange")
    assert "if (queryDemand(parseAssetSearchQuery(state.query)) && !searchUpdateChangedNothing()) render();" in change
    assert "        if (comparePickerHasProjectionDemand()) {" in change
    # Both pickers learn that the read ended, so either can skip its redraw.
    assert "chooserA.refresh(reason);" in source and "chooserB.refresh(reason);" in source
    set_data = _inner(source, "setData")
    # The projection is ensured before the additive insert, so values adopted at once are there.
    assert set_data.index("if (!strictList && queryDemand(listQuery)) prepareMetadataSearch(listQuery);") \
        < set_data.index("if (strictList || !tryRenderAdditiveData(")
    # The quiet line stands in for the empty message, in the list and the Compare chooser.
    assert "listScroller.appendChild(plainStatus);\n            renderedAnything = true;" in render.replace("\r\n", "\n")
    assert 'plainStatus ? "No root names match."' in render
    assert "if (plainStatus) list.insertBefore(plainStatus, list.firstChild);" in source
    assert "} else if (!naturalRows.length && !plainStatus) {" in source
    # A Compare removal waits for the projection's answer only for a strict picker query.
    assert 'prepareMetadataSearch(query);\n            if (queryIsStrict(query) && !searchProjection.answers) return null;' \
        in source.replace("\r\n", "\n")
    assert source.count('placeholder = "Search · any: lora cinematic"') == 1
    assert source.count("placeholder = `Search ${side} · any: lora cinematic`") == 1
    assert source.count("search.title = SEARCH_HELP;") == 1 and source.count("searchInput.title = SEARCH_HELP;") == 1
    assert 'const SEARCH_HELP = "Plain words search names' in source
