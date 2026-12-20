"""Add Frame to Guides on a View pane's video (feature break Plan A, Phase 2).

`POST {project}/assets/output-frame` takes the browser's PNG of the frame the pane
showed and registers it as an image in `Previews/<scene>`, with the run output's
provenance plus the frame. The output is checked as Add to Gallery checks it
(`_check_output_item`): a file the named run published, still the bytes the pane
showed. A Sonder save node's video is allowed (the frame is a new image). The frame
carries no origin key, so a later Add to Gallery of the video still copies it.
"""

import asyncio
import importlib
import io
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import server
from server import output_assets, project_storage, routes, upload_streaming
from server.project_manager import load_project, save_project
from server.timeline_state import Scene, TimelineProject

from test_view_output_add import _clean, finish, graph, publish, start_run, temp_file  # noqa: F401 (fixture)

FRAME_ROUTE = "/sonder-editor/project/{project_id}/assets/output-frame"
ADD_ROUTE = "/sonder-editor/project/{project_id}/assets/from-output"


def png_bytes(size=(16, 9), fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 40, 40)).save(buffer, format=fmt)
    return buffer.getvalue()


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

    async def no_thumbnail(*_a, **_kw):
        return None

    monkeypatch.setattr(module, "_write_derived_thumbnail_best_effort", no_thumbnail)
    monkeypatch.setattr(output_assets, "_history_pick", lambda *_a: None)
    handlers = {r.path: r.handler for r in module.routes if r.method == "POST" and r.path in (FRAME_ROUTE, ADD_ROUTE)}
    return module, handlers, project_dir, temp


def _post_frame(handlers, metadata, file=None):
    """`metadata` as a dict, or as raw JSON text (for values `json.dumps` will not write)."""
    async def scenario():
        app = web.Application()
        app.router.add_post(FRAME_ROUTE, handlers[FRAME_ROUTE])
        async with TestClient(TestServer(app)) as client:
            form = FormData()
            form.add_field("file", png_bytes() if file is None else file, filename="frame.png", content_type="image/png")
            form.add_field("metadata", metadata if isinstance(metadata, str) else json.dumps(metadata))
            response = await client.post("/sonder-editor/project/Proj/assets/output-frame", data=form)
            return response.status, await response.json()
    return asyncio.run(scenario())


def _post_add(handlers, body):
    async def scenario():
        app = web.Application()
        app.router.add_post(ADD_ROUTE, handlers[ADD_ROUTE])
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/sonder-editor/project/Proj/assets/from-output", json=body)
            return response.status, await response.json()
    return asyncio.run(scenario())


def _metadata(name="a.mp4", position=1, frame=12, media_time=0.5, source="prev", **item):
    return {"item": {"prompt_id": "p1", "source": source, "file": temp_file(name), **item},
            "position": position, "frame": frame, "media_time": media_time, "scene_id": "s1", "title": "ignored"}


def _video_run(temp, name="a.mp4"):
    (temp / name).write_bytes(b"video-bytes")
    start_run()
    publish("p1", "prev", [temp_file(name)], channel="gifs")


def test_a_frame_lands_in_previews_scene_with_the_frame_in_its_provenance(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    status, body = _post_frame(handlers, _metadata(frame=12, media_time=0.5))
    assert status == 201, body
    asset = load_project(str(project_dir)).get_asset(body["asset_id"])
    assert asset.asset_type == "image" and (asset.width, asset.height) == (16, 9)
    assert asset.folder == "Previews/Opening"
    assert asset.name.startswith("Hero_Preview_Proj_Opening_") and asset.name.endswith("_0001_f12.png")
    origin = asset.generation_params["output_origin"]
    assert origin["prompt_id"] == "p1" and origin["title"] == "Hero Preview"
    assert origin["frame"] == {"index": 12, "media_time": 0.5}
    # Not the output itself: no origin key, so the video can still be added.
    assert not project_storage.generation_summary(asset.generation_params).get("output_origin_key")
    assert Path(project_dir, asset.path).read_bytes() == png_bytes()
    assert (temp / "a.mp4").read_bytes() == b"video-bytes"


def test_the_frame_does_not_stop_the_video_being_added_after(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    assert _post_frame(handlers, _metadata())[0] == 201
    status, body = _post_add(handlers, {"items": [{"prompt_id": "p1", "source": "prev", "file": temp_file("a.mp4"),
                                                   "position": 1}], "scene_id": "s1"})
    assert status == 201, body
    assert not body["items"][0].get("existing")
    assert len(load_project(str(project_dir)).assets) == 2


def test_a_saved_video_is_a_frame_source(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    (project_dir / "media" / "take.mp4").write_bytes(b"video")
    start_run(prompt=graph(("save",), class_type="SonderSaveVideo", title="Save"), roots=("save",))
    media_file = {"filename": "take.mp4", "subfolder": "sonder-projects/Proj/media", "type": "output"}
    publish("p1", "save", [media_file], channel="sonder_video")
    metadata = _metadata(source="save")
    metadata["item"]["file"] = media_file
    status, body = _post_frame(handlers, metadata)
    assert status == 201, body
    assert load_project(str(project_dir)).get_asset(body["asset_id"]).name.endswith("_0001_f12.png")


def test_refusals_name_their_code(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    # A file the run never published, a file gone, a path outside ComfyUI's folders.
    (temp / "other.mp4").write_bytes(b"x")
    assert _post_frame(handlers, _metadata("other.mp4")) == (
        404, {"error": "ComfyUI no longer keeps this output's run.", "code": "not_in_run"})
    assert _post_frame(handlers, _metadata("gone.mp4"))[1]["code"] == "missing_file"
    bad = _metadata()
    bad["item"]["file"] = {"filename": "../a.mp4", "subfolder": "", "type": "temp"}
    assert _post_frame(handlers, bad) == (400, {"error": "The output's file is not one ComfyUI serves.",
                                               "code": "invalid_file"})
    # Rewritten since the pane showed it: its frame would carry false provenance.
    assert _post_frame(handlers, _metadata(revision="1:1")) == (
        409, {"error": "The output's file was rewritten after the pane showed it.", "code": "changed"})
    assert load_project(str(project_dir)).assets == []


def test_the_body_is_validated_before_anything_is_written(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    assert _post_frame(handlers, {"position": 1})[0] == 400  # no item
    assert _post_frame(handlers, _metadata(position=0))[0] == 400
    assert _post_frame(handlers, _metadata(position=True))[0] == 400
    assert _post_frame(handlers, _metadata(), file=png_bytes(fmt="JPEG")) == (
        415, {"error": "The frame must be a PNG image"})
    assert _post_frame(handlers, _metadata(), file=b"not an image")[0] == 400
    # A nonsense time or frame is read as 0, never stored as given.
    status, body = _post_frame(handlers, _metadata(frame=-4, media_time="nan"))
    assert status == 201, body
    origin = load_project(str(project_dir)).get_asset(body["asset_id"]).generation_params["output_origin"]
    assert origin["frame"] == {"index": 0, "media_time": 0.0}
    assert len(load_project(str(project_dir)).assets) == 1


def test_an_output_no_longer_kept_anywhere_is_refused(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    finish()
    from server import run_outputs

    with run_outputs._LOCK:
        run_outputs._DATA.clear()
    status, body = _post_frame(handlers, _metadata())
    assert (status, body.get("code")) == (404, "not_in_run")


def test_the_route_is_registered_as_a_versioned_write():
    from server import project_write_registry

    text = (Path(project_write_registry.__file__)).read_text(encoding="utf-8")
    assert 'f"POST {P}/assets/output-frame": _versioned(run_reads=False)' in text


def test_a_frame_from_an_output_without_a_frame_rate_is_named_by_its_time(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    status, body = _post_frame(handlers, _metadata(frame=None, media_time=1.25))
    assert status == 201, body
    asset = load_project(str(project_dir)).get_asset(body["asset_id"])
    assert asset.name.endswith("_0001_t1250ms.png")
    assert asset.generation_params["output_origin"]["frame"] == {"index": None, "media_time": 1.25}


def test_an_overflowing_frame_number_is_read_as_zero(tmp_path, monkeypatch):
    _module, handlers, project_dir, temp = _setup(tmp_path, monkeypatch)
    _video_run(temp)
    raw = json.dumps(_metadata()).replace('"frame": 12', '"frame": 1e999')
    status, body = _post_frame(handlers, raw)
    assert status == 201, body
    assert load_project(str(project_dir)).get_asset(body["asset_id"]).name.endswith("_f0.png")
