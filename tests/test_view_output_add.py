"""Add to Gallery from a View pane (feature break Plan A, Phase 1).

- naming: one scheme with Save Bridge (`server/media_naming.py`), byte-identical;
- `output_assets.resolve`: an output is found by its file in the kept run, a hold,
  then ComfyUI's history; never by index; a file no run published is refused;
- the origin key rides the lean generation summary, read without hydrating;
- `stage_local_copies`: one admission for a whole batch;
- `POST {project}/assets/from-output`: the copy, its folder, name and provenance,
  repeats, Add all in one commit, per-item codes, files already the project's, and
  two concurrent adds of one output.
"""

import asyncio
import importlib
import json
import os
import sys
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import server
from server import media_naming, output_assets, project_storage, routes, run_outputs, run_scope, sdk_runs, upload_streaming
from server.project_manager import load_project, save_project
from server.timeline_state import Asset, Scene, TimelineProject

OWNER = ("host", "proj", "host-1")
R1 = "aaaaaaaa-0000-4000-8000-000000000001"
ROUTE = "/sonder-editor/project/{project_id}/assets/from-output"


@pytest.fixture(autouse=True)
def _clean():
    for module in (sdk_runs, run_outputs):
        module.reset_for_tests()
    run_scope.reset_for_tests({"SonderEditor": False, "PreviewImage": False, "Pub": False,
                               "SonderSaveVideo": False, "SaveImage": False})
    yield
    for module in (sdk_runs, run_outputs):
        module.reset_for_tests()
    run_scope.reset_for_tests()


def graph(nodes=("prev",), class_type="PreviewImage", title="Hero Preview"):
    prompt = {"ed": {"class_type": "SonderEditor", "inputs": {}, "_meta": {"sonder_receipt": R1}},
              "a": {"class_type": "Pub", "inputs": {"v": 1}}}
    for node in nodes:
        prompt[node] = {"class_type": class_type, "inputs": {"v": ["a", 0], "p": ["ed", 0]}, "_meta": {"title": title}}
    return prompt


def start_run(prompt_id="p1", prompt=None, roots=("prev",)):
    sdk_runs.register_receipt(R1, OWNER, ["ed"])
    prompt = prompt or graph(roots)
    sdk_runs.bind_queued(prompt_id, prompt, list(roots), workflow_id="wf")
    sdk_runs.open_release("1", prompt_id, prompt, list(roots))
    return prompt


def publish(prompt_id, node, files, channel="images"):
    run_outputs.observe("executing", {"node": node, "display_node": node, "prompt_id": prompt_id})
    run_outputs.observe("executed", {"node": node, "display_node": node, "prompt_id": prompt_id,
                                     "output": {channel: [dict(f) for f in files]}})


def finish(prompt_id="p1"):
    run_outputs.finish("1", prompt_id, {"outputs": {}, "meta": {}}, "success")
    sdk_runs.close_release("1")


def temp_file(name):
    return {"filename": name, "subfolder": "", "type": "temp"}


# --- Naming ---------------------------------------------------------------------------

def test_bridge_naming_and_added_output_naming_are_one_scheme(tmp_path, monkeypatch):
    from test_save_bridge import TEST_PACKAGE, _import_io_nodes

    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    pack_naming = importlib.import_module(f"{TEST_PACKAGE}.server.media_naming")

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 19, 8, 30, 5)

    for module in (media_naming, pack_naming):
        monkeypatch.setattr(module, "datetime", Frozen)
    project = SimpleNamespace(name="My Project!")
    stem = io_nodes._build_bridge_naming_stem(project, {"scene_name": "Scene / One"}, "hero shot")
    assert stem == "hero_shot_My_Project_Scene_One_20261219-083005"
    assert stem == media_naming.naming_stem("hero shot", "My Project!", "Scene / One")
    assert io_nodes._build_bridge_naming_stem(SimpleNamespace(name=""), {}, "") == "bridge_20261219-083005"
    assert io_nodes._sanitize_bridge_component("__a//b__") == media_naming.sanitize_component("__a//b__") == "a_b"
    assert io_nodes._workflow_digest({"a": 1}) == media_naming.workflow_digest({"a": 1})
    scene = SimpleNamespace(name="Opening")
    name = output_assets.display_name("Preview Image", SimpleNamespace(name="Proj"), scene,
                                      datetime(2026, 12, 19, 8, 30, 5).timestamp(), 3, ".png")
    assert name == "Preview_Image_Proj_Opening_20261219-083005_0003.png"


def test_save_node_classes_mirror_the_menu():
    text = (Path(__file__).resolve().parents[1] / "web" / "js" / "view_pane_menu.js").read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if l.startswith("export const SAVE_NODE_CLASSES"))
    assert sorted(json.loads(line[line.index("["):line.rindex("]") + 1])) == sorted(output_assets.SAVE_NODE_CLASSES)


# --- Resolve --------------------------------------------------------------------------

def test_resolve_finds_the_output_by_file_in_the_kept_run():
    start_run()
    publish("p1", "prev", [temp_file("a.png"), temp_file("b.png")])
    found = output_assets.resolve("p1", "prev", temp_file("b.png"), history_reader=lambda *_: None)
    assert found.found_in == "run" and found.entry["file"]["filename"] == "b.png"
    assert (found.class_type, found.title) == ("PreviewImage", "Hero Preview")
    assert output_assets.resolve("p1", "prev", temp_file("c.png"), history_reader=lambda *_: None) is None
    assert output_assets.resolve("p1", "other", temp_file("a.png"), history_reader=lambda *_: None) is None
    assert output_assets.resolve("p1", "prev", {"filename": "../a.png", "type": "temp"},
                                 history_reader=lambda *_: None) is None


def test_resolve_reads_a_hold_after_the_run_is_gone():
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    finish()
    code, _hold = run_outputs.hold([OWNER], OWNER, "p1", "prev", 0, (5, 1))
    assert code == "ok"
    with run_outputs._LOCK:
        run_outputs._DATA.clear()
    found = output_assets.resolve("p1", "prev", temp_file("a.png"), history_reader=lambda *_: None)
    assert found is not None and found.found_in == "hold"


def test_resolve_reads_history_by_file_and_takes_its_prompt_and_time():
    prompt = graph()
    history = {"outputs": [("prev", {"text": ["x"], "images": [temp_file("x.png"), temp_file("y.png")]})],
               "prompt": prompt, "finished_ms": 1766130605000}
    found = output_assets.resolve("gone", "prev", temp_file("y.png"), history_reader=lambda *_: history)
    assert found.found_in == "history" and found.prompt == prompt
    assert found.finished_at == pytest.approx(1766130605.0)
    assert found.title == "Hero Preview"
    assert output_assets.resolve("gone", "prev", temp_file("z.png"), history_reader=lambda *_: history) is None


def test_build_params_basic_and_full_details(tmp_path):
    project = TimelineProject(project_dir=str(tmp_path), name="Proj")
    scene = Scene(scene_id="s1", name="Opening")
    project.scenes.append(scene)
    image = tmp_path / "a.png"
    image.write_bytes(b"png")
    base = output_assets.Resolved(prompt_id="p1", source="prev", real_node="prev",
                                  entry={"channel": "images", "file": temp_file("a.png")}, found_in="history")
    basic = output_assets.build_params(base, project, scene, str(image), "3:9", "k" * 32)
    assert basic["output_origin"]["details"] == "basic" and basic["output_origin"]["key"] == "k" * 32
    assert basic["scene_id"] == "s1" and "selection_start" not in basic
    assert basic["editor_export"]["tracked_metadata"] == []
    assert project_storage.generation_summary(basic)["output_origin_key"] == "k" * 32
    full = output_assets.build_params(output_assets.Resolved(**{**base.__dict__, "prompt": graph()}),
                                      project, None, str(image), "3:9", "k" * 32)
    assert full["output_origin"]["details"] == "full" and "scene_id" not in full


def test_origin_key_is_read_from_the_summary_without_hydrating():
    asset = Asset(asset_id="a1", name="x", asset_type="image", path="media/x.png",
                  generation_params={"output_origin": {"key": "abc"}})
    assert output_assets.asset_origin_key(asset) == "abc"
    asset.__dict__["_generation_unhydrated"] = True
    asset.__dict__["_generation_summary"] = {"output_origin_key": "def"}
    assert output_assets.asset_origin_key(asset) == "def"  # no hydration: no descriptor to read
    assert project_storage.generation_summary({}) == {"has_embedded_workflow": None}


# --- Batch staging --------------------------------------------------------------------

def test_a_batch_stages_under_one_admission_and_releases_it(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_streaming, "UPLOAD_DISK_RESERVE_BYTES", 0)
    media = tmp_path / "media"
    media.mkdir()
    one, two = tmp_path / "one.png", tmp_path / "two.png"
    one.write_bytes(b"1111")
    two.write_bytes(b"22")

    async def scenario():
        async with upload_streaming.stage_local_copies(
                [(str(one), "One.png"), (str(two), "two.png"), (str(tmp_path / "gone.png"), "gone.png")],
                str(media)) as staged:
            assert [item.code for item in staged] == ["", "", "missing_file"]
            assert [Path(item.path).read_bytes() for item in staged[:2]] == [b"1111", b"22"]
            kept = staged[0].path
        assert not Path(kept).exists()
        # The volume lock is free again: a following batch goes through at once.
        async with upload_streaming.stage_local_copies([(str(one), "again.png")], str(media)) as again:
            assert again[0].size == 4

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_staging_refuses_changed_bytes_and_skips_an_unreadable_source(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_streaming, "UPLOAD_DISK_RESERVE_BYTES", 0)
    media = tmp_path / "media"
    media.mkdir()
    one, two, three = (tmp_path / name for name in ("one.png", "two.png", "three.png"))
    for path in (one, two, three):
        path.write_bytes(b"bytes")
    info = os.stat(one)
    real_copy = upload_streaming._copy_into_staging

    def copy(source, *args):
        if source.endswith("three.png"):
            raise OSError(5, "I/O error")
        return real_copy(source, *args)

    monkeypatch.setattr(upload_streaming, "_copy_into_staging", copy)

    async def scenario():
        async with upload_streaming.stage_local_copies(
                [(str(one), "one.png", (info.st_size, info.st_mtime_ns)),
                 (str(two), "two.png", (info.st_size + 1, info.st_mtime_ns)),
                 (str(three), "three.png")], str(media)) as staged:
            assert [item.code for item in staged] == ["", "changed", "copy_failed"]
            assert [bool(item.path) for item in staged] == [True, False, False]

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))
    assert not list((media / upload_streaming.UPLOAD_STAGING_DIRNAME).glob("*.part*"))


# --- The route ------------------------------------------------------------------------

def _setup(tmp_path, monkeypatch):
    output, temp = tmp_path / "output", tmp_path / "temp"
    project_dir = output / "sonder-projects" / "Proj"
    (project_dir / "media").mkdir(parents=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True)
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
    monkeypatch.setattr(module, "_extract_asset_media_metadata", lambda *_a, **_kw: {
        "width": 8, "height": 8, "frame_count": 1, "fps": 0.0, "duration_sec": 0.0, "sample_rate": 0, "has_audio": False})
    monkeypatch.setattr(module, "_regenerate_thumbnail_if_current", lambda *_a, **_kw: None)
    monkeypatch.setattr(output_assets, "_history_pick", lambda *_a: None)
    handler = next(r.handler for r in module.routes if r.method == "POST" and r.path == ROUTE)
    return module, handler, project_dir, temp


def _post_all(handler, bodies):
    async def scenario():
        app = web.Application()
        app.router.add_post(ROUTE, handler)
        async with TestClient(TestServer(app)) as client:
            async def post(body):
                response = await client.post("/sonder-editor/project/Proj/assets/from-output", json=body)
                return response.status, await response.json()
            return await asyncio.gather(*(post(body) for body in bodies))
    return asyncio.run(scenario())


def _item(name, position=1, prompt_id="p1", source="prev", file=None):
    return {"prompt_id": prompt_id, "source": source, "file": file or temp_file(name), "position": position}


def test_add_copies_a_preview_into_previews_scene_with_its_provenance(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png-bytes")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png")], "scene_id": "s1", "title": "ignored"}])
    assert status == 201, body
    [result] = body["items"]
    assert result["position"] == 1 and result["asset_id"] and not result.get("existing")
    project = load_project(str(project_dir))
    asset = project.get_asset(result["asset_id"])
    assert asset.folder == "Previews/Opening"
    assert asset.name.startswith("Hero_Preview_Proj_Opening_") and asset.name.endswith("_0001.png")
    assert os.path.basename(asset.path).split("_", 1)[1] == asset.name  # the disk name adds `<hex8>_`
    assert Path(project_dir, asset.path).read_bytes() == b"png-bytes"
    params = asset.generation_params
    assert params["output_origin"]["prompt_id"] == "p1" and params["output_origin"]["title"] == "Hero Preview"
    assert params["scene_id"] == "s1" and "selection_start" not in params
    assert (temp / "a.png").exists()  # copied, never moved
    assert not list((project_dir / "media" / upload_streaming.UPLOAD_STAGING_DIRNAME).glob("*.part*"))


def test_added_assets_get_thumbnails_without_reloading_the_project(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png")
    (temp / "b.png").write_bytes(b"png2")
    start_run()
    publish("p1", "prev", [temp_file("a.png"), temp_file("b.png")])
    made = []

    def fake_thumbnail(asset_type, source, target):
        made.append(asset_type)
        Path(target).write_bytes(b"thumb")
        return True

    monkeypatch.setattr(module, "ensure_thumbnail", fake_thumbnail)
    monkeypatch.setattr(module, "_regenerate_thumbnail_if_current",
                        lambda *_a, **_kw: pytest.fail("the batch path reloads nothing"))
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png", 1), _item("b.png", 2)]}])
    assert status == 201 and made == ["image", "image"]
    project = load_project(str(project_dir))
    for result in body["items"]:
        assert os.path.isfile(module._asset_thumbnail_path(project, project.get_asset(result["asset_id"])))
    # A file changed after its commit keeps no thumbnail from the old bytes.
    asset = project.get_asset(body["items"][0]["asset_id"])
    os.remove(module._asset_thumbnail_path(project, asset))
    Path(project_dir, asset.path).write_bytes(b"changed-bytes")
    module._thumbnails_for_new_assets(project, [asset])
    assert not os.path.isfile(module._asset_thumbnail_path(project, asset))


def test_a_repeat_answers_existing_and_copies_nothing(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    [(_s, first)] = _post_all(handler, [{"items": [_item("a.png")], "scene_id": "s1"}])
    files = sorted(p.name for p in (project_dir / "media").iterdir() if p.is_file())
    [(status, again)] = _post_all(handler, [{"items": [_item("a.png")], "scene_id": "s1"}])
    assert status == 200
    assert again["items"] == [{"position": 1, "asset_id": first["items"][0]["asset_id"], "existing": True}]
    assert sorted(p.name for p in (project_dir / "media").iterdir() if p.is_file()) == files


def test_two_concurrent_adds_of_one_output_make_one_asset(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    answers = _post_all(handler, [{"items": [_item("a.png")]}, {"items": [_item("a.png")]}])
    ids = {body["items"][0]["asset_id"] for _status, body in answers}
    assert len(ids) == 1
    project = load_project(str(project_dir))
    assert len(project.assets) == 1
    assert len([p for p in (project_dir / "media").iterdir() if p.is_file()]) == 1


def test_a_repeat_decided_by_the_first_load_publishes_nothing(tmp_path, monkeypatch):
    # The second of two concurrent adds waits on the upload lock through the first
    # one's commit, so its commit's first load already sees that asset: its copy is
    # never published into media/, where a media sync could find it.
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    published = []
    real_replace = module.atomic_replace
    monkeypatch.setattr(module, "atomic_replace", lambda src, dst: (published.append(dst), real_replace(src, dst))[1])
    answers = _post_all(handler, [{"items": [_item("a.png")]}, {"items": [_item("a.png")]}])
    assert sorted(bool(body["items"][0].get("existing")) for _status, body in answers) == [False, True]
    assert len(published) == 1


def test_a_file_rewritten_since_the_pane_showed_it_is_refused(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    info = os.stat(temp / "a.png")
    stale = {**_item("a.png"), "revision": f"{info.st_size}:{info.st_mtime_ns - 1}"}
    [(status, body)] = _post_all(handler, [{"items": [stale]}])
    assert status == 200 and body["items"] == [{"position": 1, "code": "changed"}]
    assert not load_project(str(project_dir)).assets
    shown = {**_item("a.png"), "revision": f"{info.st_size}:{info.st_mtime_ns}"}
    [(status, body)] = _post_all(handler, [{"items": [shown]}])
    assert status == 201 and body["items"][0]["asset_id"]


def test_a_held_output_whose_file_changed_since_is_refused(tmp_path, monkeypatch):
    # A hold keeps the bytes it showed (`stat`): a later run that rewrote the same
    # temp name must not be copied under the held run's provenance.
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"run two")
    held = {"entry": {"kind": "image", "file": temp_file("a.png")}, "found_in": "hold", "editors": [],
            "editor_context": None, "stat": (3, 1)}
    monkeypatch.setattr(run_outputs, "entry_for", lambda *_a: dict(held))
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png")]}])
    assert body["items"] == [{"position": 1, "code": "changed"}]
    info = os.stat(temp / "a.png")
    held["stat"] = (info.st_size, info.st_mtime_ns)
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png")]}])
    assert status == 201 and body["items"][0]["asset_id"]


def test_two_nodes_with_one_title_get_their_own_names(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"one")
    (temp / "b.png").write_bytes(b"two")
    start_run(prompt=graph(("prev", "prev2")), roots=("prev", "prev2"))
    publish("p1", "prev", [temp_file("a.png")])
    publish("p1", "prev2", [temp_file("b.png")])
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png"), _item("b.png", source="prev2")],
                                            "scene_id": "s1"}])
    assert status == 201
    project = load_project(str(project_dir))
    names = [project.get_asset(item["asset_id"]).name for item in body["items"]]
    assert len(set(names)) == 2
    assert names[0].endswith("_0001.png") and names[1].endswith("_0001_prev2.png")


def test_add_all_commits_once_with_a_result_per_item(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    for name in ("a.png", "b.png", "c.png", "nope.png"):
        (temp / name).write_bytes(name.encode())
    start_run()
    publish("p1", "prev", [temp_file("a.png"), temp_file("b.png"), temp_file("c.png")])
    (temp / "b.png").unlink()  # deleted from ComfyUI's temp folder before the add
    saves = []
    real_save = module.save_project
    monkeypatch.setattr(module, "save_project", lambda project, **kw: (saves.append(1), real_save(project, **kw))[1])
    items = [_item("a.png", 1), _item("b.png", 2), _item("c.png", 3), _item("nope.png", 4)]
    [(status, body)] = _post_all(handler, [{"items": items, "scene_id": "s1"}])
    assert status == 201 and len(saves) == 1
    codes = [(item["position"], item.get("code", "")) for item in body["items"]]
    assert codes == [(1, ""), (2, "missing_file"), (3, ""), (4, "not_in_run")]
    names = sorted(asset.name for asset in load_project(str(project_dir)).assets)
    assert [name[-9:] for name in names] == ["_0001.png", "_0003.png"]


def test_files_already_the_projects_are_never_copied(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    # A Sonder Save Video's video in media, and its PNG-sequence thumbnail in temp.
    (project_dir / "media" / "take.mp4").write_bytes(b"video")
    project = load_project(str(project_dir))
    project.assets.append(Asset(asset_id="take", name="take.mp4", asset_type="video", path="media/take.mp4"))
    save_project(project, expected_modified_at=project.modified_at)
    (temp / "sonder_savepng_x.png").write_bytes(b"thumb")
    prompt = graph(("save",), class_type="SonderSaveVideo", title="Save")
    start_run(prompt=prompt, roots=("save",))
    media_file = {"filename": "take.mp4", "subfolder": "sonder-projects/Proj/media", "type": "output"}
    publish("p1", "save", [media_file], channel="sonder_video")
    publish("p1", "save", [temp_file("sonder_savepng_x.png")])
    [(status, body)] = _post_all(handler, [{"items": [
        _item("", 1, source="save", file=media_file), _item("sonder_savepng_x.png", 2, source="save")]}])
    assert status == 200
    assert body["items"] == [{"position": 1, "asset_id": "take", "existing": True},
                             {"position": 2, "code": "saved_by_save_node"}]
    assert len(load_project(str(project_dir)).assets) == 1


def test_a_rewritten_project_file_still_answers_by_its_role(tmp_path, monkeypatch):
    """`changed` is decided after the role check (Phase 2's `_check_output_item` kept
    that order): a project file the pane showed at another revision is still the
    project's, never `changed`."""
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (project_dir / "media" / "take.mp4").write_bytes(b"video")
    project = load_project(str(project_dir))
    project.assets.append(Asset(asset_id="take", name="take.mp4", asset_type="video", path="media/take.mp4"))
    save_project(project, expected_modified_at=project.modified_at)
    (temp / "sonder_savepng_x.png").write_bytes(b"thumb")
    start_run(prompt=graph(("save",), class_type="SonderSaveVideo", title="Save"), roots=("save",))
    media_file = {"filename": "take.mp4", "subfolder": "sonder-projects/Proj/media", "type": "output"}
    publish("p1", "save", [media_file], channel="sonder_video")
    publish("p1", "save", [temp_file("sonder_savepng_x.png")])
    stale = [dict(_item("", 1, source="save", file=media_file), revision="1:1"),
             dict(_item("sonder_savepng_x.png", 2, source="save"), revision="1:1")]
    [(status, body)] = _post_all(handler, [{"items": stale}])
    assert status == 200
    assert body["items"] == [{"position": 1, "asset_id": "take", "existing": True},
                             {"position": 2, "code": "saved_by_save_node"}]


def test_a_save_bridge_cache_file_answers_with_the_asset_the_bridge_registered(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    cache = project_dir / "cache" / "bridge_out" / "p1_7"
    cache.mkdir(parents=True)
    (cache / "out_00001_.png").write_bytes(b"one")
    (cache / "out_00002_.png").write_bytes(b"two")
    try:
        os.link(cache / "out_00001_.png", project_dir / "media" / "stem_0001.png")
    except OSError:
        pytest.skip("hard links are not available here")
    project = load_project(str(project_dir))
    project.assets.append(Asset(asset_id="bridged", name="stem_0001.png", asset_type="image", path="media/stem_0001.png"))
    save_project(project, expected_modified_at=project.modified_at)
    start_run(prompt=graph(("saver",), class_type="SaveImage", title="Save Image"), roots=("saver",))
    files = [{"filename": f"out_0000{i}_.png", "subfolder": "sonder-projects/Proj/cache/bridge_out/p1_7", "type": "output"}
             for i in (1, 2)]
    publish("p1", "saver", files)
    [(_status, body)] = _post_all(handler, [{"items": [_item("", 1, source="saver", file=files[0]),
                                                       _item("", 2, source="saver", file=files[1])]}])
    assert body["items"] == [{"position": 1, "asset_id": "bridged", "existing": True},
                             {"position": 2, "code": "saved_by_save_node"}]


def test_requests_that_name_no_run_file_are_refused(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (temp / "a.png").write_bytes(b"png")
    (tmp_path / "secret.png").write_bytes(b"secret")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    [(status, body)] = _post_all(handler, [{"items": [
        _item("", 1, file={"filename": "secret.png", "subfolder": "..", "type": "temp"}),
        _item("a.png", 2, prompt_id="p9"),
        _item("a.png", 3, source="other"),
    ]}])
    assert [item.get("code") for item in body["items"]] == ["invalid_file", "not_in_run", "not_in_run"]
    assert load_project(str(project_dir)).assets == []
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png", 0)]}])
    assert status == 400
    [(status, body)] = _post_all(handler, [{"items": [_item("a.png", i + 1) for i in range(65)]}])
    assert status == 413 and body["code"] == "too_many"


def test_a_linked_file_is_never_copied(tmp_path, monkeypatch):
    module, handler, project_dir, temp = _setup(tmp_path, monkeypatch)
    (tmp_path / "secret.png").write_bytes(b"secret")
    try:
        os.symlink(tmp_path / "secret.png", temp / "a.png")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    start_run()
    publish("p1", "prev", [temp_file("a.png")])
    [(_status, body)] = _post_all(handler, [{"items": [_item("a.png")]}])
    assert body["items"] == [{"position": 1, "code": "missing_file"}]
