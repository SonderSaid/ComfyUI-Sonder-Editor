"""Text in Views (feature break Plan A, Phase 3), server side.

- `output_media.normalize`: Preview Any, Easy-Use's several strings and its bare
  string ComfyUI splits, text next to media ignored (KJ Preview Animation), SaveText
  as one file-backed entry, training `files` still unsupported, the 1 MB cut at a
  UTF-8 boundary;
- `run_outputs`: the live `executed` and `finish` record one text; the text budget,
  holds included (drop order, exact counter, `too_large`);
- reads carry no text bodies; a text-only source reads `ok`;
- the text route: kept, history, `full=1`, a hold, the owner check, never sniffed;
- Add to Gallery writes a `.txt` (empty text refused, a repeat is `existing`, the
  whole text from history when the kept copy was cut); staging takes bytes.
"""

import asyncio
import importlib
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import server
from server import (output_assets, output_media, routes, run_output_routes, run_outputs, run_scope, sdk_runs,
                    session_registry as sr, upload_streaming)
from server.project_manager import load_project, save_project
from server.timeline_state import Scene, TimelineProject

PID, HID, CANVAS, TAB = "ZZ-view-text-20261220", "host-A", "canvas-A", "tab-A"
OWNER = ("host", PID, HID)
RECEIPT = "dddddddd-0000-4000-8000-000000000003"
ADD_ROUTE = "/sonder-editor/project/{project_id}/assets/from-output"


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    for name in ("_sessions", "_canvas_hosts", "_handoffs", "_tab_reclaims", "_widget_state", "_widget_sources",
                 "_controls_relay"):
        monkeypatch.setattr(sr, name, {})
    monkeypatch.setattr(sr, "_lock", asyncio.Lock())
    monkeypatch.setattr(sr, "_sdk_secret_for_host", None)
    monkeypatch.setattr(sr, "schedule_project_event", lambda p, e: None)

    async def broadcast(p, e):
        return None
    monkeypatch.setattr(sr, "broadcast_project_event", broadcast)
    monkeypatch.setattr(output_assets, "_history_pick", lambda *_a: None)
    sdk_runs.reset_for_tests()
    run_outputs.reset_for_tests()
    run_scope.reset_for_tests({"SonderEditor": False, "PreviewAny": False, "Pub": False})
    yield
    sdk_runs.reset_for_tests()
    run_outputs.reset_for_tests()
    run_scope.reset_for_tests()


def graph(nodes=("out",)):
    prompt = {"ed": {"class_type": "SonderEditor", "inputs": {}, "_meta": {"sonder_receipt": RECEIPT}},
              "a": {"class_type": "Pub", "inputs": {"v": 1}}}
    for node in nodes:
        prompt[node] = {"class_type": "PreviewAny", "inputs": {"v": ["a", 0], "p": ["ed", 0]},
                        "_meta": {"title": "Story Text"}}
    return prompt


def start_run(prompt_id="p1", nodes=("out",), release="1"):
    sdk_runs.register_receipt(RECEIPT, OWNER, ["ed"]) if prompt_id == "p1" else None
    prompt = graph(nodes)
    sdk_runs.bind_queued(prompt_id, prompt, list(nodes))
    sdk_runs.open_release(release, prompt_id, prompt, list(nodes))
    return prompt


def publish(prompt_id, node, output):
    run_outputs.observe("executing", {"node": node, "display_node": node, "prompt_id": prompt_id})
    run_outputs.observe("executed", {"node": node, "display_node": node, "prompt_id": prompt_id, "output": output})


def entries_of(prompt_id="p1", node="out"):
    return run_outputs.read_run([OWNER], prompt_id)["sources"][node]["entries"]


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# --- Normalize ---------------------------------------------------------------------------

def test_preview_any_publishes_one_text_entry_with_its_key():
    [entry], dropped = output_media.normalize("7", "7", {"text": ("A story about a lighthouse.",)})
    assert dropped == 0
    assert entry["kind"] == "text" and entry["file"] is None and entry["channel_index"] == 0
    assert entry["text"] == "A story about a lighthouse." and entry["truncated"] is False
    assert entry["text_bytes"] == len("A story about a lighthouse.".encode())
    assert entry["text_key"] == f"text:0:{entry['text_rev']}" == output_media.text_key(entry)
    assert output_media.entry_identity(entry) == ("text", "text", 0, entry["text_rev"])


def test_several_strings_are_several_entries_and_a_split_bare_string_is_joined():
    entries, _ = output_media.normalize("7", "7", {"text": ["one", "two", "three"]})
    assert [(e["text"], e["channel_index"]) for e in entries] == [("one", 0), ("two", 1), ("three", 2)]
    # Easy-Use image.py:177 publishes a bare string; ComfyUI's list flattening splits it.
    [joined], _ = output_media.normalize("7", "7", {"text": list("Width: 512, Height: 512")})
    assert joined["text"] == "Width: 512, Height: 512"
    # Items that are not strings are skipped.
    mixed, _ = output_media.normalize("7", "7", {"text": ["kept", 3, None, "also"]})
    assert [e["text"] for e in mixed] == ["kept", "also"]
    assert [e["channel_index"] for e in mixed] == [0, 3]


def test_text_next_to_media_is_ignored():
    frames = [{"filename": f"f{i}.png", "type": "temp"} for i in range(3)]
    entries, _ = output_media.normalize("9", "9", {"images": frames, "animated": (True,), "text": ["81x512x512"]})
    assert [e["kind"] for e in entries] == ["animated_image"] * 3


def test_savetext_is_one_file_backed_entry_and_training_files_stay_unsupported():
    entries, _ = output_media.normalize("5", "5", {"text": ["the text"],
                                                   "files": [{"filename": "notes.txt", "subfolder": "", "type": "output"}]})
    assert [(e["kind"], e["file"]["filename"], e["mime"]) for e in entries] == [("text", "notes.txt", "text/plain")]
    assert not output_media.is_inline_text(entries[0])
    assert output_media.entry_identity(entries[0]) == ("output", "", "notes.txt")
    training, _ = output_media.normalize("5", "5", {"files": [{"filename": "lora.safetensors", "type": "output"}]})
    assert [(e["channel"], e["kind"]) for e in training] == [("files", "unsupported")]
    for ext, mime in (("md", "text/markdown"), ("json", "application/json"), ("csv", "text/csv")):
        [one], _ = output_media.normalize("5", "5", {"files": [{"filename": f"a.{ext}", "type": "output"}]})
        assert (one["kind"], one["mime"]) == ("text", mime)


def test_a_text_channel_without_strings_reads_unsupported_and_text_beside_an_unsupported_file_shows():
    # Numbers only (a node publishing sizes): unsupported, as before text was shown.
    [entry], _ = output_media.normalize("7", "7", {"text": [512, 512]})
    assert (entry["kind"], entry["channel"]) == ("unsupported", "text")
    # Next to a file that is no text and no media, the node's text is what shows.
    entries, _ = output_media.normalize("7", "7", {"text": ["saved"],
                                                   "files": [{"filename": "lora.safetensors", "type": "output"}]})
    assert [e["kind"] for e in entries] == ["unsupported", "text"]


def test_resolve_text_refuses_odd_keys_and_reads_no_history_for_a_whole_kept_text(monkeypatch):
    start_run()
    publish("p1", "out", {"text": ["kept whole"]})
    [entry] = entries_of()
    reads = []
    reader = lambda *args: reads.append(args) or None
    assert output_assets.resolve_text("p1", "out", "text:\u00b2:abc", history_reader=reader) is None
    # A whole kept text never rebuilds history's texts (each whole, each hashed);
    # history is read at most once, for the run's prompt and finish time.
    rebuilt = []
    monkeypatch.setattr(output_assets, "history_text", lambda *a, **k: rebuilt.append(a) or None)
    found = output_assets.resolve_text("p1", "out", entry["text_key"], history_reader=reader)
    assert found is not None and found.entry["text"] == "kept whole"
    assert rebuilt == [] and len(reads) <= 1


def test_the_limit_cuts_at_a_utf8_boundary_and_hashes_the_whole_text():
    whole = "é" * 10  # 20 bytes
    [cut], _ = output_media.normalize("7", "7", {"text": [whole]}, text_limit=7)
    assert cut["text"] == "ééé" and cut["truncated"] is True and cut["text_bytes"] == 20
    [full], _ = output_media.normalize("7", "7", {"text": [whole]}, text_limit=None)
    assert full["text"] == whole and full["truncated"] is False and full["text_rev"] == cut["text_rev"]
    # The default keeps 1 MiB.
    big = "a" * (output_media.TEXT_ENTRY_MAX_BYTES + 5)
    [kept], _ = output_media.normalize("7", "7", {"text": [big]})
    assert len(kept["text"]) == output_media.TEXT_ENTRY_MAX_BYTES and kept["truncated"] is True
    # A lone surrogate is replaced, never a failure.
    [odd], _ = output_media.normalize("7", "7", {"text": ["a\ud800b"]})
    assert odd["text"] == "a?b"


# --- run_outputs ---------------------------------------------------------------------------

def test_executed_and_finish_record_one_text():
    start_run()
    publish("p1", "out", {"text": ["hello"]})
    run_outputs.finish("1", "p1", {"outputs": {"out": {"text": ["hello"]}}, "meta": {}}, "success")
    entries = entries_of()
    assert len(entries) == 1 and entries[0]["text"] == "hello"
    assert run_outputs.text_bytes_in_use() == {"runs": 5, "holds": 0}


def test_the_budget_drops_the_oldest_run_text_and_holds_last(monkeypatch):
    monkeypatch.setattr(run_outputs, "TEXT_BUDGET_BYTES", 10)
    start_run("p1")
    publish("p1", "out", {"text": ["aaaa", "bbbb"]})
    assert run_outputs.text_bytes_in_use()["runs"] == 8
    publish("p1", "out", {"text": ["aaaa", "bbbb", "cccc"]})  # one more string: the oldest goes
    entries = entries_of()
    assert [e["text"] for e in entries] == [None, "bbbb", "cccc"]
    assert entries[0]["text_dropped"] is True and entries[0]["text_key"]  # its metadata stays
    assert run_outputs.text_bytes_in_use() == {"runs": 8, "holds": 0}
    # A hold counts and is dropped last: run texts go first.
    code, hold_id = run_outputs.hold([OWNER], OWNER, "p1", "out", 2, None)
    assert code == "ok"
    assert run_outputs.text_bytes_in_use() == {"runs": 4, "holds": 4}
    assert [e["text"] for e in entries_of()] == [None, None, "cccc"]
    # A hold whose text would take held text alone past the budget is refused.
    monkeypatch.setattr(run_outputs, "TEXT_BUDGET_BYTES", 6)
    assert run_outputs.hold([OWNER], OWNER, "p1", "out", 2, None) == ("too_large", "")
    # Release and a prune leave the counter exact.
    assert run_outputs.release([OWNER], hold_id)
    assert run_outputs.text_bytes_in_use() == {"runs": 4, "holds": 0}
    with run_outputs._LOCK:
        run_outputs._prune_locked(set())
    assert run_outputs.text_bytes_in_use() == {"runs": 0, "holds": 0}
    assert not run_outputs._TEXTS


def test_a_dropped_text_can_still_be_held_by_its_metadata(monkeypatch):
    monkeypatch.setattr(run_outputs, "TEXT_BUDGET_BYTES", 4)
    start_run()
    publish("p1", "out", {"text": ["aaaa", "bbbb"]})
    assert entries_of()[0]["text"] is None
    code, hold_id = run_outputs.hold([OWNER], OWNER, "p1", "out", 0, None)
    assert code == "ok" and run_outputs.text_bytes_in_use()["holds"] == 0
    assert run_outputs.held_text([OWNER], hold_id)["entry"]["text"] is None
    assert run_outputs.held_text([("host", PID, "other")], hold_id) is None


# --- Reads and the text route ---------------------------------------------------------------

async def setup_hosts():
    assert (await sr.register_canvas_host(PID, "editor-1", CANVAS, host_id=HID))["ok"]


def client():
    table = web.RouteTableDef()
    run_output_routes.register_run_output_routes(table)
    app = web.Application()
    app.add_routes(table)
    return TestClient(TestServer(app))


def test_reads_carry_no_text_and_a_text_only_source_reads_ok():
    async def scenario():
        await setup_hosts()
        start_run()
        publish("p1", "out", {"text": ["secret words"]})
        async with client() as http:
            auth = {"host_id": HID, "session_id": CANVAS}
            payload = await (await http.get(f"/sonder-editor/project/{PID}/runs/outputs",
                                            params={**auth, "sources": "out"})).json()
            item = payload["sources"]["out"]
            assert item["state"] == "ok"
            [entry] = item["result"]["entries"]
            assert "text" not in entry and entry["available"] is True and entry["text_key"]
            hold = await (await http.post(f"/sonder-editor/project/{PID}/runs/hold",
                                          json={**auth, "prompt_id": "p1", "source": "out", "index": 0})).json()
            assert hold["ok"]
            payload = await (await http.get(f"/sonder-editor/project/{PID}/runs/outputs",
                                            params={**auth, "sources": "out", "keep_holds": hold["hold_id"]})).json()
            [held] = payload["holds"]
            assert held["state"] == "ok" and "text" not in held["entry"] and held["entry"]["available"] is True
            one = await (await http.get(f"/sonder-editor/project/{PID}/runs/p1", params=auth)).json()
            assert "text" not in one["sources"]["out"]["entries"][0]
            assert "secret words" not in str(payload) + str(one)
    run(scenario())


def test_the_text_route_serves_kept_history_full_and_held_text_to_its_owner(monkeypatch):
    history = {"outputs": [("out", {"text": ["the whole long text"]})], "prompt": None, "finished_ms": None}

    async def scenario():
        await setup_hosts()
        start_run()
        publish("p1", "out", {"text": ["the whole long text"]})
        [entry] = entries_of()
        key = entry["text_key"]
        path = f"/sonder-editor/project/{PID}/runs/p1/text"
        auth = {"host_id": HID, "session_id": CANVAS}
        async with client() as http:
            kept = await http.get(path, params={**auth, "source": "out", "key": key})
            assert kept.status == 200 and await kept.text() == "the whole long text"
            assert kept.headers["Content-Type"] == "text/plain; charset=utf-8"
            assert kept.headers["X-Content-Type-Options"] == "nosniff"
            assert kept.headers["X-Sonder-Text-Truncated"] == "0"
            # Not this host's: refused by the gate, or unknown to its owner.
            assert (await http.get(path, params={"host_id": HID, "session_id": "nobody", "source": "out",
                                                 "key": key})).status == 403
            assert (await http.get(f"/sonder-editor/project/{PID}/runs/nope/text",
                                   params={**auth, "source": "out", "key": key})).status == 404
            assert (await http.get(path, params=auth)).status == 400
            # The kept copy cut: full=1 reads history.
            with run_outputs._LOCK:
                run_outputs._DATA["p1"]["nodes"]["out"]["entries"][0].update(text="the whole", truncated=True)
            monkeypatch.setattr(output_assets, "_history_pick", lambda *_a: history)
            cut = await http.get(path, params={**auth, "source": "out", "key": key})
            assert await cut.text() == "the whole" and cut.headers["X-Sonder-Text-Truncated"] == "1"
            full = await http.get(path, params={**auth, "source": "out", "key": key, "full": "1"})
            assert await full.text() == "the whole long text" and full.headers["X-Sonder-Text-Truncated"] == "0"
            # Dropped from memory: history answers, cut as a kept text is (only full=1
            # reads it whole); gone from both: unavailable.
            with run_outputs._LOCK:
                run_outputs._DATA["p1"]["nodes"]["out"]["entries"][0]["text"] = None
            monkeypatch.setattr(output_media, "TEXT_ENTRY_MAX_BYTES", 9)
            part = await http.get(path, params={**auth, "source": "out", "key": key})
            assert await part.text() == "the whole" and part.headers["X-Sonder-Text-Truncated"] == "1"
            assert part.headers["X-Sonder-Text-Bytes"] == str(len("the whole long text"))
            assert await (await http.get(path, params={**auth, "source": "out", "key": key, "full": "1"})).text() \
                == "the whole long text"
            monkeypatch.setattr(output_assets, "_history_pick", lambda *_a: None)
            gone = await http.get(path, params={**auth, "source": "out", "key": key})
            assert gone.status == 404 and (await gone.json())["code"] == "unavailable"
    run(scenario())


def test_the_text_route_reads_a_hold_after_its_run_is_gone():
    async def scenario():
        await setup_hosts()
        start_run()
        publish("p1", "out", {"text": ["<script>alert(1)</script>"]})
        code, hold_id = run_outputs.hold([OWNER], OWNER, "p1", "out", 0, None)
        assert code == "ok"
        with run_outputs._LOCK:
            run_outputs._DATA.clear()
        auth = {"host_id": HID, "session_id": CANVAS}
        async with client() as http:
            held = await http.get(f"/sonder-editor/project/{PID}/runs/p1/text", params={**auth, "hold_id": hold_id})
            assert held.status == 200 and await held.text() == "<script>alert(1)</script>"
            assert held.headers["Content-Type"].startswith("text/plain")
            other = await http.get(f"/sonder-editor/project/{PID}/runs/p1/text", params={**auth, "hold_id": "x" * 32})
            assert other.status == 404 and (await other.json())["code"] == "unknown_hold"
    run(scenario())


# --- Add to Gallery -------------------------------------------------------------------------

def test_staging_writes_bytes_under_the_same_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_streaming, "UPLOAD_DISK_RESERVE_BYTES", 0)
    media = tmp_path / "media"
    media.mkdir()
    one = tmp_path / "one.png"
    one.write_bytes(b"1111")

    async def scenario():
        async with upload_streaming.stage_local_copies([(b"some text", "Story.txt"), (str(one), "one.png")],
                                                       str(media)) as staged:
            assert [item.code for item in staged] == ["", ""]
            assert Path(staged[0].path).read_bytes() == b"some text" and staged[0].size == 9
            assert staged[0].path.endswith(".txt") and staged[0].source_path == ""
            kept = staged[0].path
        assert not Path(kept).exists()

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def _setup_route(tmp_path, monkeypatch):
    output, temp = tmp_path / "output", tmp_path / "temp"
    project_dir = output / "sonder-projects" / "Proj"
    (project_dir / "media").mkdir(parents=True)
    temp.mkdir()
    dirs = {"output": str(output), "temp": str(temp), "input": str(tmp_path / "input")}
    monkeypatch.setitem(sys.modules, "folder_paths", types.SimpleNamespace(get_directory_by_type=dirs.get))
    project = TimelineProject(project_dir=str(project_dir), name="Proj")
    project.scenes.append(Scene(scene_id="s1", name="Opening"))
    save_project(project)
    monkeypatch.setattr(server, "PromptServer", SimpleNamespace(instance=SimpleNamespace(routes=web.RouteTableDef())),
                        raising=False)
    module = importlib.reload(routes)
    monkeypatch.setattr(upload_streaming, "UPLOAD_DISK_RESERVE_BYTES", 0)
    monkeypatch.setattr(module, "_load_project_from_request", lambda _request, **_kw: load_project(str(project_dir)))
    handler = next(r.handler for r in module.routes if r.method == "POST" and r.path == ADD_ROUTE)
    return handler, project_dir


def _post(handler, body):
    async def scenario():
        app = web.Application()
        app.router.add_post(ADD_ROUTE, handler)
        async with TestClient(TestServer(app)) as http:
            response = await http.post("/sonder-editor/project/Proj/assets/from-output", json=body)
            return response.status, await response.json()
    return asyncio.run(scenario())


def _text_item(key, position=1):
    return {"prompt_id": "p1", "source": "out", "key": key, "position": position}


def test_add_to_gallery_writes_a_txt_with_its_provenance(tmp_path, monkeypatch):
    handler, project_dir = _setup_route(tmp_path, monkeypatch)
    start_run()
    publish("p1", "out", {"text": ["Chapter one.\nIt was dark.", "", "Chapter two."]})
    keys = [entry["text_key"] for entry in entries_of()]
    status, body = _post(handler, {"items": [_text_item(keys[0]), _text_item(keys[1], 2), _text_item(keys[2], 3)],
                                   "scene_id": "s1", "title": ""})
    assert status == 201, body
    first, empty, third = body["items"]
    assert empty == {"position": 2, "code": "empty_text"}
    project = load_project(str(project_dir))
    asset = project.get_asset(first["asset_id"])
    assert (asset.asset_type, asset.artifact_kind, asset.folder) == ("artifact", "text", "Previews/Opening")
    assert asset.name.startswith("Story_Text_Proj_Opening_") and asset.name.endswith("_0001.txt")
    assert Path(project_dir, asset.path).read_bytes() == "Chapter one.\nIt was dark.".encode()
    origin = asset.generation_params["output_origin"]
    assert origin["text_key"] == keys[0] and origin["file"] == {} and origin["key"]
    assert project.get_asset(third["asset_id"]).name.endswith("_0003.txt")
    # A repeat is the same asset; nothing is written again.
    status, again = _post(handler, {"items": [_text_item(keys[0])], "scene_id": "s1"})
    assert status == 200 and again["items"] == [{"position": 1, "asset_id": first["asset_id"], "existing": True}]
    assert not list((project_dir / "media" / upload_streaming.UPLOAD_STAGING_DIRNAME).glob("*.part*"))


def test_add_to_gallery_takes_the_whole_text_from_history_when_the_kept_copy_was_cut(tmp_path, monkeypatch):
    handler, project_dir = _setup_route(tmp_path, monkeypatch)
    start_run()
    publish("p1", "out", {"text": ["all of it"]})
    [entry] = entries_of()
    with run_outputs._LOCK:
        run_outputs._DATA["p1"]["nodes"]["out"]["entries"][0].update(text="all", truncated=True)
    monkeypatch.setattr(output_assets, "_history_pick",
                        lambda *_a: {"outputs": [("out", {"text": ["all of it"]})], "prompt": None, "finished_ms": None})
    status, body = _post(handler, {"items": [_text_item(entry["text_key"])], "scene_id": "s1"})
    assert status == 201, body
    asset = load_project(str(project_dir)).get_asset(body["items"][0]["asset_id"])
    assert Path(project_dir, asset.path).read_text(encoding="utf-8") == "all of it"
    # A key no run published is refused.
    status, body = _post(handler, {"items": [_text_item("text:0:ffffffffffffffff")], "scene_id": "s1"})
    assert body["items"] == [{"position": 1, "code": "not_in_run"}]
