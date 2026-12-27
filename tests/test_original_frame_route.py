"""A video's original frame as a PNG (feature break fine tuning, December 2026).

`GET {project}/assets/{asset_id}/frame?index=N` gives Save Frame and Copy Frame the
frame of a clip the browser cannot read; Add Frame to Guides reads the same way
(`media_helpers.read_original_frame`). Real clips: frame N is a flat grey that says N.
"""

import asyncio
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from server import media_helpers, project_manager as pm
from server.timeline_state import Asset, ClipReference, Scene

from test_security_phase1_routes import DummyRequest, _load_route_module, _route_handler

ROUTE = "/sonder-editor/project/{project_id}/assets/{asset_id}/frame"
STEP = 8


def ffmpeg(*args):
    subprocess.run([media_helpers.get_ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True, capture_output=True)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    root = tmp_path_factory.mktemp("frames")
    grey = ["-f", "lavfi", "-i", f"color=gray:size=64x32:rate=24:duration=1,format=yuv420p,geq=lum='20+{STEP}*N':cb=128:cr=128"]
    ffmpeg(*grey, "-c:v", "prores_ks", "-profile:v", "3", "-pix_fmt", "yuv422p10le", str(root / "hero.mov"))
    # Frames stored out of order: the count must follow the picture, not the file.
    ffmpeg(*grey, "-c:v", "libx264", "-bf", "3", "-pix_fmt", "yuv420p", str(root / "bframes.mp4"))
    # A portrait phone clip: 64x32 on disk, turned upright by its rotation. Left red, right blue.
    ffmpeg("-f", "lavfi", "-i", "color=red:size=32x32:rate=24:duration=0.25", "-f", "lavfi",
           "-i", "color=blue:size=32x32:rate=24:duration=0.25", "-filter_complex", "hstack", "-c:v", "libx264",
           "-pix_fmt", "yuv420p", str(root / "flat.mp4"))
    for turn in (90, 180):
        ffmpeg("-display_rotation:v:0", str(turn), "-i", str(root / "flat.mp4"), "-c", "copy", str(root / f"turned{turn}.mp4"))
    return root


def number(rgb):
    """The frame number a grey picture stands for."""
    return round((float(np.asarray(rgb, dtype=float).mean()) * 219 / 255 + 16 - 20) / STEP)


@pytest.fixture
def project(tmp_path, clips, monkeypatch):
    routes = _load_route_module(monkeypatch)
    made = pm.create_project("Film", base_dir=str(tmp_path))
    root = Path(made.project_dir)
    (root / "media").mkdir(exist_ok=True)
    for name in ("hero.mov", "bframes.mp4"):
        (root / "media" / name).write_bytes((clips / name).read_bytes())
        made.assets.append(Asset(asset_id=name.split(".")[0], asset_type="video", path=f"media/{name}",
                                 width=64, height=32, fps=24.0, frame_count=24))
    made.assets.append(Asset(asset_id="still", asset_type="image", path="media/still.png"))
    made.assets.append(Asset(asset_id="gone", asset_type="video", path="media/gone.mov"))
    # Saved before `total_source_frames` existed: an ordinary load repairs it on disk.
    made.scenes.append(Scene(name="Old", clips=[ClipReference(source_path="media/hero.mov", source_out_frame=24)]))
    pm.save_project(made, notify=False)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    return SimpleNamespace(routes=routes, root=root, name=root.name)


def ask(project, asset_id, query, *, gone=False):
    request = DummyRequest(match_info={"project_id": project.name, "asset_id": asset_id}, query=query)
    request.transport = SimpleNamespace(is_closing=lambda: gone)
    return _route_handler(project.routes, "GET", ROUTE)(request)


def get(project, asset_id, **query):
    return asyncio.run(ask(project, asset_id, query))


def error(response):
    return json.loads(response.body)["error"]


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_the_frame_asked_for_at_full_size(project):
    for asset_id in ("hero", "bframes"):
        for index in (0, 1, 13, 23):
            response = get(project, asset_id, index=str(index))
            assert (response.status, response.content_type) == (200, "image/png")
            assert response.headers["Cache-Control"] == "no-store"
            picture = Image.open(io.BytesIO(response.body))
            assert picture.size == (64, 32)
            assert number(picture) == index, asset_id


def test_it_writes_nothing(project):
    stored = pm.load_project(str(project.root))
    assert stored.backfill_total_source_frames(), "an ordinary load would save a repair here"
    before = files(project.root)
    assert get(project, "hero", index="3").status == 200
    assert files(project.root) == before


def test_what_is_refused(project):
    for index in ("", "-1", "1.5", "abc", "\u0663", "1" * 10):
        assert get(project, "hero", index=index).status == 400, index
    assert get(project, "hero").status == 400
    assert get(project, "still", index="0").status == 400, "an image has no frame"
    assert get(project, "nobody", index="0").status == 404
    assert get(project, "gone", index="0").status == 404
    assert get(SimpleNamespace(routes=project.routes, name="Nothing"), "hero", index="0").status == 404


def test_past_the_end_says_so_and_never_gives_a_neighbour(project, monkeypatch):
    # Without ffprobe the size probe opens the file through OpenCV, which is fine.
    monkeypatch.setattr(media_helpers, "probe_video_size", lambda path: (64, 32))
    monkeypatch.setattr(media_helpers.cv2, "VideoCapture", lambda *a: pytest.fail("a jump may land beside it"))
    response = get(project, "hero", index="24")
    assert (response.status, error(response)) == (500, "The video has no frame 24")


def test_a_read_that_takes_too_long_is_not_tried_again(project, monkeypatch):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired([str(project.root)], 30)
        yield

    monkeypatch.setattr(media_helpers, "decode_video_range", slow)
    monkeypatch.setattr(media_helpers.cv2, "VideoCapture", lambda *a: pytest.fail("it has no time limit"))
    response = get(project, "hero", index="5")
    assert (response.status, error(response)) == (500, "Reading frame 5 took too long")


def test_opencv_reads_what_ffmpeg_cannot(project, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError(f"cannot decode {project.root}")
        yield

    monkeypatch.setattr(media_helpers, "decode_video_range", broken)
    response = get(project, "bframes", index="7")
    assert response.status == 200
    assert number(Image.open(io.BytesIO(response.body))) == 7
    # Neither can: the answer holds no path.
    (project.root / "media" / "hero.mov").write_bytes(b"not a video")
    response = get(project, "hero", index="0")
    assert response.status == 500 and str(project.root) not in response.text


def test_a_page_that_has_gone_gets_no_decode(project, monkeypatch):
    """aiohttp does not stop a handler whose page aborted: those still waiting give up."""
    reads = []
    real = project.routes.read_original_frame
    monkeypatch.setattr(project.routes, "read_original_frame",
                        lambda path, index, **k: (reads.append(index), real(path, index, **k))[1])

    async def several():
        return await asyncio.gather(*(ask(project, "hero", {"index": str(i)}, gone=i < 4) for i in range(5)))

    assert [r.status for r in asyncio.run(several())] == [499, 499, 499, 499, 200]
    assert reads == [4]


def test_a_guide_gets_the_same_pixels(project):
    stored = pm.load_project(str(project.root))
    handler = _route_handler(project.routes, "POST", "/sonder-editor/project/{project_id}/assets/extract_frame")
    made = asyncio.run(handler(DummyRequest(match_info={"project_id": project.name}, method="POST",
                                            body={"asset_id": "hero", "frame_index": 9})))
    assert made.status == 201, made.text
    guide = Image.open(project.root / json.loads(made.body)["path"])
    frame = Image.open(io.BytesIO(get(project, "hero", index="9").body))
    assert np.array_equal(np.asarray(guide), np.asarray(frame))
    assert len(pm.load_project(str(project.root)).assets) == len(stored.assets) + 1


def _ffprobe_says(monkeypatch, stream):
    """ffprobe as installed on other machines: it reports the coded size, unturned."""
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if cmd[0] != "ffprobe-here":
            return real(cmd, *args, **kwargs)
        assert "stream_side_data=rotation" in cmd[cmd.index("-show_entries") + 1]
        return SimpleNamespace(returncode=0, stdout=json.dumps({"streams": [stream]}), stderr="")

    monkeypatch.setattr(media_helpers, "get_ffprobe_path", lambda: "ffprobe-here")
    monkeypatch.setattr(media_helpers.subprocess, "run", run)


@pytest.mark.parametrize("probe", ["none", "side_data"])
def test_a_portrait_phone_clip_comes_out_upright(clips, monkeypatch, probe):
    if probe == "side_data":
        _ffprobe_says(monkeypatch, {"width": 64, "height": 32, "side_data_list": [{}, {"rotation": -90}]})
    path = str(clips / "turned90.mp4")
    assert media_helpers.probe_video_size(path) == (32, 64)
    frame, mode = media_helpers.read_original_frame(path, 2, color_interpretation=("bt601", "tv"))
    assert (frame.shape, mode) == ((64, 32, 3), "ffmpeg")
    # Each half is one colour from edge to edge: a scrambled frame mixes them.
    halves = [frame[4:28], frame[36:60]]
    assert sorted(int(np.argmax(half.reshape(-1, 3).mean(axis=0))) for half in halves) == [0, 2]
    assert all(half.reshape(-1, 3).std(axis=0).max() < 12 for half in halves)


@pytest.mark.parametrize("stream, turned", [
    ({"side_data_list": [{"rotation": -90}]}, True), ({"side_data_list": [{"rotation": 270}]}, True),
    ({"side_data_list": [{"side_data_type": "x"}, {"rotation": "90"}]}, True),
    ({"side_data_list": [{"rotation": 180}]}, False), ({"side_data_list": [{"rotation": 45}]}, False),
    ({"side_data_list": [None, {"rotation": "?"}]}, False), ({}, False),
    # ffmpeg does not turn a file by its tag alone.
    ({"tags": {"rotate": "90"}}, False),
])
def test_which_rotations_swap_the_sides(stream, turned):
    assert media_helpers._turned_sideways(stream) is turned


def test_opencv_gives_a_portrait_phone_clip_upright_too(clips, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("ffmpeg cannot decode this")

    monkeypatch.setattr(media_helpers, "decode_video_range", refuse)
    frame, mode = media_helpers.read_original_frame(str(clips / "turned90.mp4"), 2, color_interpretation=None)
    assert (frame.shape, mode) == ((64, 32, 3), "opencv_fallback")


def test_a_half_turn_keeps_its_sides(clips, monkeypatch):
    _ffprobe_says(monkeypatch, {"width": 64, "height": 32, "side_data_list": [{"rotation": 180}]})
    path = str(clips / "turned180.mp4")
    assert media_helpers.probe_video_size(path) == (64, 32)
    assert media_helpers.read_original_frame(path, 0, color_interpretation=None)[0].shape == (32, 64, 3)
