"""`web/js/prompt_section_changes.js`, fed with sections the server produced.

The change detector compares two server copies of a scene: a mutation reply, a scenes read,
or the scene an own reply's `history_before` rebuilds. These tests take both sides from the
real mutation batch and from a save-and-load of the same scene, so a projection that reads a
field the two serializations disagree on fails here, not as a false notice in the editor.
"""

import copy
import json
import subprocess
from pathlib import Path

import pytest

from server import scene_history_delta as delta_module
from server.timeline_state import LaneConfig, PromptSection, Scene
from test_scene_history_delta import _Server, _text_document, _wire

ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "web/js/prompt_section_changes.js").as_uri()


def _diff(pairs):
    """`promptSectionDiff(before, after)` for each (before sections, after sections)."""
    script = f"""
        import {{ promptSectionDiff, describePromptSectionChanges }} from {MODULE!r};
        let text = ''; for await (const chunk of process.stdin) text += chunk;
        const out = JSON.parse(text).map(([before, after]) => {{
            const changes = promptSectionDiff(before, after);
            return [changes, describePromptSectionChanges(changes)];
        }});
        process.stdout.write(JSON.stringify(out));
    """
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            input=json.dumps(pairs), capture_output=True, text=True,
                            encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _section(prompt_id, start, end, text, **extra):
    raw = {"prompt_id": prompt_id, "start_frame": start, "end_frame": end,
           "channels": {"visual": text}, "channel_docs": {"visual": _text_document(text, f"n-{prompt_id}")}}
    raw.update(extra)
    return PromptSection.from_dict(raw)


def _scene(duration_frames=90, **values):
    return Scene(scene_id="scene-1", duration_frames=duration_frames, video_lane_count=2,
                 video_lane_configs=[LaneConfig(), LaneConfig()], **values)


def _server(monkeypatch, tmp_path):
    return _Server(monkeypatch, tmp_path, _scene(prompt_sections=[
        _section("a", 0, 30, "first"),
        _section("b", 30, 60, "second", attachments=[{
            "attachment_id": "chip1", "kind": "reference", "source": {"semantic_unit_ids": ["u1"]}}]),
        _section("c", 60, 90, "third"),
    ]))


def _sections(scene_dict):
    return _wire(scene_dict)["prompt_sections"]


def _reloaded(scene):
    return _sections(Scene.from_dict(_wire(scene.to_dict())).to_dict())


def _edit(server, index, fields):
    section = server.scene.to_dict()["prompt_sections"][index]
    # A direct prompt write names the exact current value of each field it writes.
    expected = {"prompt_id": section["prompt_id"],
                **{key: section[key] for key in fields if key in section}}
    return server.write({"type": "update_prompt_section", "index": index, "fields": fields,
                         "expected": expected})


def test_a_reply_and_the_same_scene_loaded_again_compare_equal(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    _before, reply = _edit(server, 0, {"muted": True})
    [(changes, _text)] = _diff([[reply["prompt_sections"], _reloaded(server.scene)]])
    assert changes == []


@pytest.mark.parametrize("label, fields, kinds", [
    ("text", lambda s: {"channels": {**s["channels"], "visual": "first, more"},
                        "channel_docs": {**s["channel_docs"], "visual": _text_document("first, more", "n-a")}},
     ["text"]),
    ("mute", lambda s: {"muted": True}, ["muted"]),
    ("exception", lambda s: {"global_channel_exceptions": ["summary"]}, ["exceptions"]),
    ("bounds", lambda s: {"end_frame": 25}, ["bounds"]),
])
def test_each_kind_of_change_is_named(label, fields, kinds, monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    seen = _reloaded(server.scene)
    section = server.scene.to_dict()["prompt_sections"][0]
    _before, reply = _edit(server, 0, fields(section))
    [(changes, text)] = _diff([[seen, reply["prompt_sections"]]])
    assert changes == [{"prompt_id": "a", "position": 0, "kinds": kinds}], label
    assert text == f"section 1 ({', '.join('timing' if k == 'bounds' else k for k in kinds)})"


def test_a_removed_chip_is_named(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    seen = _reloaded(server.scene)
    _before, reply = _edit(server, 1, {"attachments": []})
    [(changes, text)] = _diff([[seen, reply["prompt_sections"]]])
    assert changes == [{"prompt_id": "b", "position": 1, "kinds": ["chips"]}]
    assert text == "section 2 (chips)"


def test_sections_added_and_removed_by_a_replace(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    seen = _reloaded(server.scene)
    scene = server.scene.to_dict()
    replacement = [copy.deepcopy(scene["prompt_sections"][0]),
                   _wire(_section("d", 30, 90, "new").to_dict())]
    _before, reply = server.write({"type": "replace_prompt_sections", "sections": replacement,
                                   "expected": {"sections": scene["prompt_sections"]}})
    [(changes, _text)] = _diff([[seen, reply["prompt_sections"]]])
    assert changes == [
        {"prompt_id": "b", "position": 1, "kinds": ["removed"]},
        {"prompt_id": "d", "position": 1, "kinds": ["added"]},
        {"prompt_id": "c", "position": 2, "kinds": ["removed"]},
    ]


def test_the_scene_history_before_rebuilds_is_the_scene_before_the_write(monkeypatch, tmp_path):
    """What the detector compares an own reply through: `history_before`, rebuilt in the
    browser, against the copy seen before. A change from elsewhere that the own write
    merged over shows; the own write does not."""
    server = _server(monkeypatch, tmp_path)
    seen = _reloaded(server.scene)
    _edit(server, 2, {"muted": True})          # another editor; this one never read it
    before, after = _edit(server, 0, {"global_channel_exceptions": ["summary"]})   # own
    [(remote, _), (own, _)] = _diff([[seen, before["prompt_sections"]],
                                     [before["prompt_sections"], after["prompt_sections"]]])
    assert remote == [{"prompt_id": "c", "position": 2, "kinds": ["muted"]}]
    assert own == [{"prompt_id": "a", "position": 0, "kinds": ["exceptions"]}]


def test_legacy_sections_compare_by_content_not_minted_ids(monkeypatch, tmp_path):
    raw = _wire(_scene(duration_frames=60).to_dict())
    raw["prompt_sections"] = [
        {"prompt_id": "keep", "start_frame": 0, "end_frame": 30, "prompt": "legacy text",
         "future_section": {"nested": [1, 2]}},
        {"prompt_id": "two", "start_frame": 30, "end_frame": 60,
         "channel_docs": {"visual": {"schema": "prompt_document_v1",
                                     "nodes": [{"type": "text", "text": "no node id"}]}}},
    ]
    first, second = (_sections(Scene.from_dict(copy.deepcopy(raw)).to_dict()) for _ in range(2))
    without_ids = copy.deepcopy(raw)
    for section in without_ids["prompt_sections"]:
        section.pop("prompt_id")
    minted_a, minted_b = (_sections(Scene.from_dict(copy.deepcopy(without_ids)).to_dict())
                          for _ in range(2))
    # Since Rollback Phase 2 the load mint is deterministic (scene id and position), so
    # two loads of a section stored without an id agree on it before a save persists it.
    assert [s["prompt_id"] for s in minted_a] == [s["prompt_id"] for s in minted_b]
    assert all(s["prompt_id"] for s in minted_a)
    [(same, _), (unrelated, _)] = _diff([[first, second], [minted_a, minted_b]])
    assert same == []
    assert unrelated == []


def test_an_attachment_stored_without_an_id_reads_the_same_on_every_load(monkeypatch, tmp_path):
    """The server mints a new id for it on each load until the scene is saved."""
    raw = _wire(_scene(duration_frames=60).to_dict())
    doc = {"schema": "prompt_document_v1", "nodes": [{"type": "text", "node_id": "t", "text": "x"}]}
    raw["prompt_sections"] = [{"prompt_id": "keep", "start_frame": 0, "end_frame": 30,
                               "channel_docs": {"visual": doc},
                               "attachments": [{"kind": "reference", "source": {"semantic_unit_ids": ["u"]}},
                                               {"attachment_id": "dup", "kind": "custom"},
                                               {"attachment_id": "dup", "kind": "custom"}]}]
    first, second = (_sections(Scene.from_dict(copy.deepcopy(raw)).to_dict()) for _ in range(2))
    assert first[0]["attachments"][0]["attachment_id"] != second[0]["attachments"][0]["attachment_id"]
    [(changes, _)] = _diff([[first, second]])
    assert changes == []


def test_a_split_text_node_reads_the_same(monkeypatch, tmp_path):
    one = _wire(_section("a", 0, 30, "hello world").to_dict())
    split = copy.deepcopy(one)
    split["channel_docs"]["visual"]["nodes"] = [
        {"type": "text", "node_id": "x", "text": "hello "},
        {"type": "text", "node_id": "y", "text": "world"}]
    [(changes, _)] = _diff([[[one], [split]]])
    assert changes == []


# --------------------------------------------------------------------------
# The server side the detector and Writing Apply rely on
# --------------------------------------------------------------------------

def test_a_committed_replace_answers_with_the_sections_it_replaced(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    scene = server.scene.to_dict()
    replacement = copy.deepcopy(scene["prompt_sections"])
    replacement[1]["muted"] = True
    _changed, payload = server.routes._apply_scene_mutation_batch(
        server.project, "scene-1", [{"type": "replace_prompt_sections", "sections": replacement,
                                     "expected": {"sections": scene["prompt_sections"]}}])
    history_before = payload["history_before"]
    members = history_before["members"]["prompt_sections"]
    assert list(members["fields"]) == ["b"] and members["fields"]["b"]["muted"] is False
    [(changes, _)] = _diff([[_rebuilt(payload)["prompt_sections"], payload["scene"]["prompt_sections"]]])
    assert changes == [{"prompt_id": "b", "position": 1, "kinds": ["muted"]}]


def test_sections_that_repeat_an_id_travel_whole_in_fields(monkeypatch, tmp_path):
    server = _server(monkeypatch, tmp_path)
    # A document that repeats an id (a load would mint a new one, so set it in place).
    server.scene.prompt_sections[2].prompt_id = "a"
    _changed, payload = server.routes._apply_scene_mutation_batch(
        server.project, "scene-1", [{"type": "update_scene_fields", "fields": {"name": "Renamed"}},
                                    {"type": "update_prompt_section", "index": 1,
                                     "fields": {"muted": True}, "expected": {"prompt_id": "b"}}])
    history_before = payload["history_before"]
    assert "prompt_sections" in history_before["fields"]
    assert "prompt_sections" not in history_before["members"]
    rebuilt = _rebuilt(payload)
    assert [s["muted"] for s in rebuilt["prompt_sections"]] == [False, False, False]
    assert not delta_module.is_empty(history_before)


def _rebuilt(payload):
    script = f"""
        import {{ sceneBeforeFromDelta }} from {(ROOT / "web/js/scene_history_delta.js").as_uri()!r};
        let text = ''; for await (const chunk of process.stdin) text += chunk;
        const [scene, delta] = JSON.parse(text);
        process.stdout.write(JSON.stringify(sceneBeforeFromDelta(scene, delta)));
    """
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            input=json.dumps([_wire(payload["scene"]), _wire(payload["history_before"])]),
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)
