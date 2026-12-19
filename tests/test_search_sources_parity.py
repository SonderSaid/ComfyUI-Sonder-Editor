"""The search projection's sources: one value, built on the server and in the page.

`project_storage.search_sources_value` (the `/assets/search-metadata` batch) and
`asset_provenance_details.searchValueFromProvenance` (an asset whose provenance the page
already holds) must give the same `{tracked, sources}` for the same params, and a batch
resolved through the coordinator's `searchValuesFromPayload` must equal the page's own
reading. The Controls guard (`_controls_kept_text` / `controlsKeptFullText`) is mirrored
too. Feature break Plan B, Phase 3.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from server import project_manager as pm, project_storage as ps
from server.controls_snapshot import FULL_TEXT_KEY, TRUNCATED_MARKER
from server.timeline_state import Asset
from legacy_projects import create_legacy_project

ROOT = Path(__file__).resolve().parents[1]
DETAILS_URL = (ROOT / "web" / "js" / "asset_provenance_details.js").as_uri()
COORDINATOR_URL = (ROOT / "web" / "js" / "asset_refresh_coordinator.js").as_uri()
COPY_URL = (ROOT / "web" / "js" / "gallery_copy_values.js").as_uri()

SHARED_PROMPT = "the woman smoking in the corridor, cinematic, 模型 ünïcode"
CONTROLS = {
    "label": "Controls at run", "display_type": "controls",
    "fields": {
        "Story": "A long story about a tavern" + TRUNCATED_MARKER,
        "Stale": "Starts one way" + TRUNCATED_MARKER,
        "Short": "short text",
        "Cut, no record": "Capped without its record" + TRUNCATED_MARKER,
    },
    "controls": [
        {"field": "Story", "binding_id": "story01", "kind": "STRING", "label": "Story prompt"},
        {"field": "Stale", "binding_id": "stale01", "kind": "STRING"},
        {"field": "Short", "binding_id": "short01", "kind": "STRING"},
        {"field": "Cut, no record", "binding_id": "gone01", "kind": "STRING"},
        "not-a-control", {"binding_id": "nofield"},
    ],
}

PARAMS = {
    "full": {
        "prompt": SHARED_PROMPT,
        "prompt_relay": {"global": "relay global text",
                         "segments": [{"text": "first segment", "start": 0, "end": 10}, {"text": "  "},
                                      "not-a-segment", {"text": "third segment"}],
                         "labels": True, "source": "scene"},
        "scene_name": "Saloon Scene",
        "editor_export": {"scene_name": "Saloon Scene (copy)",
                          "tracked_metadata": [{"label": "Seed", "fields": {"seed": 7}}, CONTROLS]},
        FULL_TEXT_KEY: {"values": {"story01": "A long story about a tavern and its swinging doors",
                                   "stale01": "Starts another way entirely, longer",
                                   "short01": "short text, but no cap"}},
    },
    "same_prompt": {"prompt": SHARED_PROMPT, "scene_name": "Saloon Scene",
                    "editor_export": {"scene_name": "Saloon Scene"}},
    "blank": {"prompt": "   ", "prompt_relay": "not-a-dict", "scene_name": "",
              "editor_export": ["not", "a", "dict"]},
    "odd_tracked": {"editor_export": {"tracked_metadata": "a string"}, "prompt": 7},
    # Unicode spacing that Python's strip() and JS's trim() disagree on: not blank.
    "unicode_space": {"prompt": "\ufeff", "scene_name": "\x85\x1c"},
    "odd_label": {"editor_export": {"tracked_metadata": [{
        "display_type": "controls", "fields": {"F": "head" + TRUNCATED_MARKER},
        "controls": [{"field": "F", "binding_id": "b1", "label": []}]}]},
        FULL_TEXT_KEY: {"values": {"b1": "head and more"}}},
    "empty": {},
}


def _node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    return node


def _js(body):
    script = f"""
const details = await import({json.dumps(DETAILS_URL)});
const coordinator = await import({json.dumps(COORDINATOR_URL)});
const copy = await import({json.dumps(COPY_URL)});
{body}
"""
    completed = subprocess.run([_node(), "--input-type=module", "-e", script],
                               capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(completed.stdout)


def test_server_and_page_read_the_same_sources_from_the_same_params():
    server = {key: ps.search_sources_value(params) for key, params in PARAMS.items()}
    page = _js(f"""
const params = {json.dumps(PARAMS)};
console.log(JSON.stringify(Object.fromEntries(Object.entries(params)
    .map(([key, value]) => [key, details.searchValueFromProvenance(value)]))));
""")
    assert page == server
    full = server["full"]["sources"]
    assert [(row["source"], row["label"]) for row in full] == [
        ("prompt", "Prompt"),
        ("prompt_relay", "Prompt Relay global"),
        ("prompt_relay", "Prompt Relay segment 1"),
        ("prompt_relay", "Prompt Relay segment 4"),
        ("controls_text", "Story prompt"),
        ("scene_name", "Scene"),
        ("scene_name", "Scene"),
    ]
    # Only the Control whose full text extends its capped preview; never the stale
    # record, the uncapped value or a capped one without a record.
    assert full[4] == {"source": "controls_text", "key": "story01", "label": "Story prompt",
                       "text": "A long story about a tavern and its swinging doors"}
    assert [row["text"] for row in full[5:]] == ["Saloon Scene", "Saloon Scene (copy)"]
    assert server["same_prompt"]["sources"][-1:] == [{"source": "scene_name", "label": "Scene", "text": "Saloon Scene"}]
    assert server["blank"] == {"tracked": None, "sources": []}
    assert server["odd_tracked"] == {"tracked": "a string", "sources": []}
    assert server["empty"] == {"tracked": None, "sources": []}
    assert [row["text"] for row in server["unicode_space"]["sources"]] == ["\ufeff", "\x85\x1c"]
    assert server["odd_label"]["sources"][0]["label"] == "F"
    # tracked is the stored value itself, untouched.
    assert server["full"]["tracked"] == PARAMS["full"]["editor_export"]["tracked_metadata"]


def test_the_controls_guard_is_the_same_on_both_sides():
    head = "Head of a value"
    cases = [
        [head + TRUNCATED_MARKER, head + " and the rest"],
        [head + TRUNCATED_MARKER, head],
        [head + TRUNCATED_MARKER, "Other" + head + " longer and longer"],
        [head, head + " and the rest"],
        [head + TRUNCATED_MARKER, None],
        [None, "x"],
        [TRUNCATED_MARKER, "anything"],
    ]
    server = [ps._controls_kept_text(preview, full) for preview, full in cases]
    page = _js(f"""
console.log(JSON.stringify({json.dumps(cases)}.map(([preview, full]) => copy.controlsKeptFullText(preview, full))));
""")
    assert page == server == [head + " and the rest", None, None, None, None, None, "anything"]


@pytest.mark.parametrize("cold", [True, False])
def test_a_route_batch_resolves_to_what_the_page_reads_and_sends_each_text_once(tmp_path, cold):
    # A no-bump save keeps a legacy project inline; a bumping save separates provenance.
    created = create_legacy_project("Search sources", tmp_path)
    project = pm.load_project(created.project_dir)
    project.assets = [Asset(asset_id=key, name=f"{key}.mp4", asset_type="video", path=f"media/{key}.mp4",
                            generation_params=params) for key, params in PARAMS.items()]
    pm.save_project(project, notify=False, bump_modified_at=cold)
    batch = ps.read_asset_search_metadata_batch(created.project_dir, list(PARAMS))
    # The shared prompt and scene name travel once.
    assert batch["search_texts"].count(SHARED_PROMPT) == 1
    assert batch["search_texts"].count("Saloon Scene") == 1
    assert len(batch["search_texts"]) == len(set(batch["search_texts"]))
    first = batch["search_sources"]["full"][0]["text"]
    assert batch["search_sources"]["same_prompt"][0]["text"] == first
    assert batch["search_sources"]["empty"] == []
    assert batch["tracked_metadata"]["full"] == PARAMS["full"]["editor_export"]["tracked_metadata"]
    resolved = _js(f"""
const params = {json.dumps(PARAMS)};
const batch = {json.dumps(batch)};
const values = coordinator.searchValuesFromPayload(batch);
const own = Object.fromEntries(Object.keys(params).map((key) => [key, details.searchValueFromProvenance(params[key])]));
console.log(JSON.stringify({{ values, own }}));
""")
    assert resolved["values"] == resolved["own"]


def test_an_older_server_or_a_bad_index_yields_no_sources():
    result = _js("""
console.log(JSON.stringify([
    coordinator.searchValuesFromPayload({ tracked_metadata: { a: [1], b: null } }),
    coordinator.searchValuesFromPayload({ tracked_metadata: { a: null }, search_texts: ["x"],
        search_sources: { a: [{ source: "prompt", label: "Prompt", text: 0 }, { source: "prompt", label: "P", text: 5 },
            { source: "prompt", label: "P", text: "0" }, null] } }),
    coordinator.searchValuesFromPayload(null),
]));
""")
    assert result == [
        {"a": {"tracked": [1], "sources": []}, "b": {"tracked": None, "sources": []}},
        {"a": {"tracked": None, "sources": [{"source": "prompt", "label": "Prompt", "text": "x"}]}},
        {},
    ]


def test_the_gallery_searches_the_tracked_half_of_a_projection_value():
    source = (ROOT / "web" / "js" / "shared_asset_gallery.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    value_fn = re.search(r"^function trackedEntriesFromValue\(.*?^\}\n", source, re.M | re.S)[0]
    entries_fn = re.search(r"^    function searchEntriesFor\(.*?^    \}\n", source, re.M | re.S)[0]
    result = _js("""
const trackedEntriesMemo = new WeakMap();
const trackedEntriesFromParams = () => ['from params'];
const searchProjection = { valueFor: (asset) => asset.value };
""" + value_fn + entries_fn + """
console.log(JSON.stringify([
    searchEntriesFor({ value: { tracked: [{ label: 'L' }, 'not-an-entry'], sources: [{ source: 'prompt', label: 'Prompt', text: 'p' }] } }),
    searchEntriesFor({ value: { tracked: null, sources: [] } }),
    searchEntriesFor({ value: undefined, generation_params: {} }),
]));
""")
    assert result == [[{"label": "L"}], [], ["from params"]]
