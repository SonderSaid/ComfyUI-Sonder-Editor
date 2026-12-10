"""Regression tests for the Sonder Editor node execute path."""

import importlib
import os
import sys
import types
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
TEST_PACKAGE = "video_editor_testpkg"



def _generated_commit_through_save(io_nodes):
    """The generated commit, through the test's `io_nodes.save_project` fake. These tests
    stub the save; a run without a base now commits through `save_generated_project`
    (an empty base is a precondition, never a bare save), so it is stubbed the same way."""
    def commit(project, base_modified_at=None, created_ids=None, auto_placement_ids=None, job_outcomes=None):
        project_commit = importlib.import_module(f"{TEST_PACKAGE}.server.project_commit")
        project._applied_job_ids = project_commit.apply_job_outcomes(project, job_outcomes or [])
        io_nodes.save_project(project)
        project._asset_id_remap = {}
        return project
    return commit

def _prompt_node(class_type, inputs=None):
    return {
        "class_type": class_type,
        "inputs": inputs or {},
    }


def _prompt_graph(nodes):
    return {str(node_id): data for node_id, data in nodes.items()}


def _import_editor_node(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    pytest.importorskip("cv2")

    folder_paths = types.SimpleNamespace(get_output_directory=lambda: str(tmp_path))
    monkeypatch.setitem(sys.modules, "folder_paths", folder_paths)

    if TEST_PACKAGE not in sys.modules:
        pkg = types.ModuleType(TEST_PACKAGE)
        pkg.__path__ = [str(ROOT)]
        sys.modules[TEST_PACKAGE] = pkg

    importlib.invalidate_caches()
    module = importlib.import_module(f"{TEST_PACKAGE}.nodes.editor_node")
    _queue_writes_follow(monkeypatch, module)
    return module


def _queue_writes_follow(monkeypatch, module):
    """The Editor's queue claim and failure write live through `project_commit` (Run
    cutoff Phase 2). These tests fake the store by patching the Editor module's
    `save_project`/`load_project`; route the helpers through whatever is patched there
    at call time, so each test's fake still sees every queue write."""
    project_commit = importlib.import_module(f"{TEST_PACKAGE}.server.project_commit")
    for helper in ("claim_queue_job", "fail_queue_job"):
        original = getattr(project_commit, helper)
        if getattr(original, "_follows_editor_store", False):
            original = original._original

        def routed(*args, _original=original, **kwargs):
            saved = (project_commit.save_project, project_commit.load_project)
            project_commit.save_project = lambda *a, **k: module.save_project(*a, **k)
            project_commit.load_project = lambda *a, **k: module.load_project(*a, **k)
            try:
                return _original(*args, **kwargs)
            finally:
                project_commit.save_project, project_commit.load_project = saved

        routed._follows_editor_store = True
        routed._original = original
        monkeypatch.setattr(project_commit, helper, routed)


def _import_io_nodes(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    pytest.importorskip("cv2")

    temp_dir = tmp_path / "temp"
    input_dir = tmp_path / "input"
    temp_dir.mkdir(exist_ok=True)
    input_dir.mkdir(exist_ok=True)
    folder_paths = types.SimpleNamespace(
        get_output_directory=lambda: str(tmp_path),
        get_temp_directory=lambda: str(temp_dir),
        get_input_directory=lambda: str(input_dir),
        filter_files_content_types=lambda files, content_types: files,
    )
    monkeypatch.setitem(sys.modules, "folder_paths", folder_paths)

    if TEST_PACKAGE not in sys.modules:
        pkg = types.ModuleType(TEST_PACKAGE)
        pkg.__path__ = [str(ROOT)]
        sys.modules[TEST_PACKAGE] = pkg

    importlib.invalidate_caches()
    module = importlib.import_module(f"{TEST_PACKAGE}.nodes.io_nodes")
    monkeypatch.setattr(module, "folder_paths", folder_paths)
    return module


def drain_frame_stream(frames_iter, expected_frame_count=None):
    """Consume what Save/Preview hand the encoder, as the real encoder does.

    A fake that ignores its frames would pass every node test with a broken
    stream, so every fake encoder drains through here. Save and Preview stream
    their frames; a whole array means they regressed to the full uint8 copy.
    """
    import numpy as np

    assert not isinstance(frames_iter, np.ndarray), "Save/Preview must stream frames, not pass a whole array"
    assert expected_frame_count and expected_frame_count > 0, "a frame stream needs expected_frame_count"
    count, shape = 0, None
    for frame in frames_iter:
        assert isinstance(frame, np.ndarray) and frame.dtype == np.uint8
        assert frame.ndim == 3 and frame.shape[-1] == 3
        shape = shape or frame.shape
        assert frame.shape == shape
        count += 1
    assert count == expected_frame_count
    return count


def _fake_encode_video_success(io_nodes, calls=None):
    def fake_encode_video(frames_iter, *, preset_id, output_path, fps, audio_path=None, custom_options=None, timeout=90, **kwargs):
        drain_frame_stream(frames_iter, kwargs.get("expected_frame_count"))
        Path(output_path).write_bytes(b"video")
        if audio_path and kwargs.get("audio_sidecar_path"):
            import shutil
            shutil.copyfile(audio_path, kwargs["audio_sidecar_path"])
        if calls is not None:
            calls.append({
                "preset_id": preset_id,
                "output_path": output_path,
                "fps": fps,
                "audio_path": audio_path,
                "custom_options": custom_options,
                "timeout": timeout,
                **kwargs,
            })
        return {**io_nodes.metadata_for_save_preset(preset_id, custom_options),
                "audio_sidecar_ready": bool(audio_path and kwargs.get("audio_sidecar_path"))}

    return fake_encode_video


def test_execute_coerces_context_widgets_to_ints(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 20
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"prompt:{start_frame}-{end_frame}"

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    node = editor_node.SonderEditor()
    result = node.execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start="5",
        selection_end="12",
        pre_context_frames="3",
        post_context_frames="4",
        mask_pre_offset="2",
        mask_post_offset="1",
        take_placement_linked=False,
        take_placement_muted=True,
        take_fit_mode="cover",
        take_crop_position="top",
        take_keep_padding=True,
    )

    assert result[6] == 14
    assert project._execution_context["take_keep_padding"] is True
    assert result[11] == pytest.approx(1 / 24.0)
    assert result[12] == pytest.approx(11 / 24.0)
    assert project._execution_context["pre_context_frames"] == 3
    assert project._execution_context["post_context_frames"] == 4
    assert project._execution_context["mask_pre_offset"] == 2
    assert project._execution_context["mask_post_offset"] == 1
    assert project._execution_context["take_placement_linked"] is False
    assert project._execution_context["take_placement_muted"] is True
    assert project._execution_context["take_fit_mode"] == "cover"
    assert project._execution_context["take_crop_position"] == "top"
    optional_fields = list(editor_node.SonderEditor.INPUT_TYPES()["optional"])
    assert optional_fields[-3:] == ["take_fit_mode", "take_crop_position", "take_keep_padding"]
    assert "render_cache_max_bytes" in optional_fields
    assert "render_cache_enabled" not in optional_fields


@pytest.mark.parametrize("demand", ["prompt", "frames", "queued", "bridge"])
def test_live_removed_reference_sources_run_and_note_the_run_once(
    tmp_path, monkeypatch, demand
):
    """Phase 3b: a live compile whose chips lost removed sources runs, and the
    Editor hands its warnings to run feedback, only when the prompt is used."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    removed = {"code": "reference_source_removed", "attachment_id": "c", "origin": "global",
               "location": "Global", "omitted": "chip", "removed": [], "message": "m"}

    class Scene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 8
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def compile_for_execution(*_args, **_kwargs):
            return {"prompt": "text without the chip", "errors": [], "warnings": [removed]}

    class Project:
        fps = 24.0
        resolution = (4, 4)
        project_dir = str(tmp_path)
        metadata = {}
        template_id = "free"
        frame_constraint = None
        _execution_context = None
        _scene = Scene()

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(_asset_id):
            return None

    notes = []
    monkeypatch.setattr(editor_node, "_note_run_feedback",
                        lambda method, prompt, unique_id, *args: notes.append((method, args)))
    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: Project())
    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs:
            torch.zeros(max(1, end - start), 2, 2, 3))
    monkeypatch.setattr(editor_node.SonderEditor, "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0))
    graph = _prompt_graph({
        "editor": _prompt_node("SonderEditor"),
        "consumer": _prompt_node("Consumer", {
            "input": ["editor", 1 if demand in {"frames", "bridge"} else 5],
        }),
        # Only the Prompt Relay Bridge uses the prompt: it reads the project.
        **({"bridge": _prompt_node("SonderPromptRelayBridge", {"project": ["editor", 0]})}
           if demand == "bridge" else {}),
    })
    queued_kwargs = {}
    if demand == "queued":
        # A job frozen with the omission: its run warns from the frozen compile.
        from server.timeline_state import GenerationJob
        job = GenerationJob(job_id="job-1", scene_id="scene-1", status="pending",
                            selection_start=0, selection_end=8, prompt="frozen text",
                            params={"snapshot_version": 1},
                            compiled_prompt_context={"warnings": [removed]})
        monkeypatch.setattr(editor_node.SonderEditor, "_peek_queue_job",
                            staticmethod(lambda proj: job))
        queued_kwargs = {"render_queue_active": True}
    result = editor_node.SonderEditor().execute(
        project="Existing Project", project_name="Ignored", fps=24.0, width=4, height=4,
        scene_id="scene-1", selection_start=0, selection_end=8, prompt=graph,
        unique_id="editor", **queued_kwargs)
    removed_notes = [args for method, args in notes if method == "note_reference_sources_removed"]
    if demand == "queued":
        assert result[5] == "frozen text"
        assert removed_notes == [("Scene 1", [removed])]
    elif demand in {"prompt", "bridge"}:
        assert result[5] == "text without the chip"
        assert removed_notes == [("Scene 1", [removed])]
    else:
        assert removed_notes == []


@pytest.mark.parametrize("demand", ["prompt", "frames", "unknown"])
def test_live_prompt_blockers_follow_output_demand_gate(
    tmp_path, monkeypatch, caplog, demand
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class BlockingScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 8
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def compile_for_execution(*_args, **_kwargs):
            return {"prompt": "legacy fail-open text", "errors": [{
                "code": "unsupported_attachment_kind", "message": "Rebind it.",
            }]}

    class BlockingProject:
        fps = 24.0
        resolution = (4, 4)
        project_dir = str(tmp_path)
        metadata = {}
        template_id = "free"
        frame_constraint = None
        _execution_context = None
        _scene = BlockingScene()

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(_asset_id):
            return None

    project = BlockingProject()
    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)
    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs:
            torch.zeros(max(1, end - start), 2, 2, 3))
    monkeypatch.setattr(editor_node.SonderEditor, "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0))
    graph = None if demand == "unknown" else _prompt_graph({
        "editor": _prompt_node("SonderEditor"),
        "consumer": _prompt_node("Consumer", {
            "input": ["editor", 5 if demand == "prompt" else 1],
        }),
    })
    kwargs = dict(project="Existing Project", project_name="Ignored", fps=24.0,
                  width=4, height=4, scene_id="scene-1", selection_start=0,
                  selection_end=8, prompt=graph,
                  unique_id=None if demand == "unknown" else "editor")

    if demand == "prompt":
        with pytest.raises(RuntimeError, match="unsupported_attachment_kind"):
            editor_node.SonderEditor().execute(**kwargs)
        return
    caplog.set_level("WARNING", logger="sonder_editor")
    result = editor_node.SonderEditor().execute(**kwargs)
    assert result[5] == "legacy fail-open text"
    if demand == "unknown":
        assert "output demand is unknown" in caplog.text
    else:
        assert "output demand is unknown" not in caplog.text


class _FrameConstraintScene:
    scene_id = "scene-1"
    name = "Scene 1"
    duration_frames = 601
    width = 0
    height = 0
    fps = 24.0
    guide_frames = []

    @staticmethod
    def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
        return f"prompt:{start_frame}-{end_frame}"


class _FrameConstraintProject:
    def __init__(self, project_dir, *, template_id="free", frame_constraint=None):
        self.fps = 24.0
        self.resolution = (4, 4)
        self.project_dir = str(project_dir)
        self.template_id = template_id
        self.frame_constraint = frame_constraint
        self._execution_context = None
        self._scene = _FrameConstraintScene()

    def get_scene(self, scene_id):
        return self._scene if scene_id == self._scene.scene_id else None

    @staticmethod
    def get_asset(asset_id):
        return None


def _patch_render_and_audio(editor_node, monkeypatch):
    torch = importlib.import_module("torch")
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, use_cache=False, **_kwargs: torch.ones(end - start, 4, 4, 3, dtype=torch.float32),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio((end - start) / 24.0),
    )


def test_editor_project_choice_resolves_existing_project_under_base(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project_manager = importlib.import_module(f"{TEST_PACKAGE}.server.project_manager")
    base_dir = tmp_path / "sonder-projects"
    base_dir.mkdir()
    project = project_manager.create_project("Valid Project", base_dir=str(base_dir))

    resolved = editor_node._resolve_project_choice_dir(
        str(base_dir),
        os.path.basename(project.project_dir),
    )

    assert os.path.samefile(resolved, project.project_dir)


@pytest.mark.parametrize(
    "project_token",
    [
        "../outside",
        r"C:\outside\project",
        "/outside/project",
        "bad%2fproject",
        "bad:project",
    ],
)
def test_editor_project_choice_rejects_malformed_project_tokens(tmp_path, monkeypatch, project_token):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    base_dir = tmp_path / "sonder-projects"
    base_dir.mkdir()

    with pytest.raises(ValueError):
        editor_node._resolve_project_choice_dir(str(base_dir), project_token)


def test_editor_execute_rejects_missing_project_after_token_validation(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    base_dir = tmp_path / "sonder-projects"
    base_dir.mkdir()
    monkeypatch.setattr(editor_node, "_get_projects_base_dir", lambda: str(base_dir))

    with pytest.raises(FileNotFoundError, match="No project.json found"):
        editor_node.SonderEditor().execute(
            project="Missing-Project",
            project_name="Ignored",
            fps=24.0,
            width=768,
            height=512,
        )


def _execute_constraint_test(editor_node, project, monkeypatch):
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    return editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=482,
        selection_end=601,
        pre_context_frames=48,
        post_context_frames=0,
    )


def test_execute_rounds_ltx_context_frame_count_up_and_pads_outputs(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    result = _execute_constraint_test(editor_node, project, monkeypatch)

    audio = result[10]
    assert result[6] == 169
    assert tuple(result[1].shape) == (169, 4, 4, 3)
    # Context-first alignment: requested pre=48 sits between LTX boundaries 41 and 49;
    # actual_pre expands by 1 to 49 so the in-point (mask_start) lands on grid without
    # the snap helper extending the mask into already-rendered pre-context.
    # mask_end = 49 + 119 + 0 = 168 is the last real frame, so the mask reaches the
    # contiguous 1-frame pad: 169.
    assert result[11] == pytest.approx(49 / 24.0)
    assert result[12] == pytest.approx(169 / 24.0)
    assert audio["waveform"].shape[-1] >= int((169 / 24.0) * audio["sample_rate"])
    assert project._execution_context["source_frame_count"] == 168
    assert project._execution_context["frame_count"] == 169
    assert project._execution_context["frame_count_padding"] == 1
    assert project._execution_context["template_id"] == "ltx-2.3"
    assert project._execution_context["actual_pre_context_frames"] == 49
    assert project._execution_context["mask_start_frame"] == 49
    assert project._execution_context["mask_end_frame"] == 169


def test_queue_job_frame_constraint_overrides_project(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    queue_job = type(
        "DummyQueueJob",
        (),
        {
            "scene_id": "scene-1",
            "selection_start": 482,
            "selection_end": 601,
            "pre_context_frames": 48,
            "post_context_frames": 0,
            "context_frames": 48,
            "template_id": "custom-job-wins",
            "frame_constraint": {"step": 4, "offset": 0, "min": 1},
            "take_placement_mode": "trimmed",
            "params": {},
            "prompt": "queued",
            "scene_name": "Scene 1",
            "status": "pending",
            "job_id": "job-1",
            "batch_id": "",
            "batch_total": 0,
            "batch_index": 0,
            "guide_frame_snapshots": [],
            "prompt_sections": [],
            "scene_width": 0,
            "scene_height": 0,
            "scene_fps": 0.0,
            "error": "",
            "progress": 0.0,
        },
    )()
    project.generation_queue = [queue_job]

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: None)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_execution_reaches_terminal_save",
        lambda self, prompt, node_id, scope=None: True,
    )
    _patch_render_and_audio(editor_node, monkeypatch)

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=0,
        pre_context_frames=0,
        post_context_frames=0,
        prompt={"1": {"class_type": "SonderEditor", "inputs": {}}},
        unique_id="1",
    )

    # 167 source frames -> next 4n is 168 (job constraint wins over project's 8n+1=169)
    assert result[6] == 168
    assert tuple(result[1].shape) == (168, 4, 4, 3)
    assert project._execution_context["source_frame_count"] == 167
    assert project._execution_context["frame_count"] == 168
    assert project._execution_context["frame_count_padding"] == 1
    assert project._execution_context["template_id"] == "custom-job-wins"


def test_missing_frame_constraint_no_padding(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    project = _FrameConstraintProject(tmp_path, template_id="free", frame_constraint=None)
    result = _execute_constraint_test(editor_node, project, monkeypatch)

    assert result[6] == 167
    assert tuple(result[1].shape) == (167, 4, 4, 3)
    assert project._execution_context["source_frame_count"] == 167
    assert project._execution_context["frame_count"] == 167
    assert project._execution_context["frame_count_padding"] == 0


def test_custom_template_constraint_pads_correctly(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    project = _FrameConstraintProject(
        tmp_path,
        template_id="my-custom-template",
        frame_constraint={"step": 10, "offset": 3, "min": 1},
    )
    result = _execute_constraint_test(editor_node, project, monkeypatch)

    # Context-first alignment with step=10/offset=3: desired mask_start = 48,
    # next grid value is 53, so actual_pre expands by 5 to 53.
    # source = 53+119+0 = 172 -> next 10n+3 is 173 -> padding = 1 (was 6 pre-expansion).
    assert result[6] == 173
    assert tuple(result[1].shape) == (173, 4, 4, 3)
    assert project._execution_context["actual_pre_context_frames"] == 53
    assert project._execution_context["frame_count"] == 173
    assert project._execution_context["frame_count_padding"] == 1
    assert project._execution_context["template_id"] == "my-custom-template"


def test_snap_pixel_to_constraint_helper_covers_boundary_cases(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    snap = editor_node.SonderEditor._snap_pixel_to_constraint
    ltx = {"step": 8, "offset": 1, "min": 1}

    # No constraint / empty / step<=1 -> no-op
    assert snap(48, None, "start") == 48
    assert snap(48, {}, "end") == 48
    assert snap(48, {"step": 1, "offset": 0}, "start") == 48

    # LTX boundary set: 0, 1, 9, 17, 25, 33, 41, 49, ...
    # Exact boundary -> no change either side
    assert snap(41, ltx, "start") == 41
    assert snap(41, ltx, "end") == 41
    assert snap(49, ltx, "start") == 49
    assert snap(49, ltx, "end") == 49
    # Inside latent 6 (pixels 41..48 belong to one latent) -> start floors to 41, end ceils to 49
    assert snap(48, ltx, "start") == 41
    assert snap(48, ltx, "end") == 49
    assert snap(45, ltx, "start") == 41
    assert snap(45, ltx, "end") == 49
    # Pixel 0 -> 0 either side; negative -> 0
    assert snap(0, ltx, "start") == 0
    assert snap(0, ltx, "end") == 0
    assert snap(-5, ltx, "start") == 0
    assert snap(-5, ltx, "end") == 0

    # Custom constraint {step:10, offset:3} -> boundary set 0, 3, 13, 23, 33, 43, 53, ...
    custom = {"step": 10, "offset": 3, "min": 1}
    assert snap(48, custom, "start") == 43
    assert snap(48, custom, "end") == 53
    # Below offset (pixel > 0 but < offset) -> 0 for start, offset for end
    assert snap(2, custom, "start") == 0
    assert snap(2, custom, "end") == 3


def test_execute_expands_pre_context_to_align_mask_with_ltx_boundary(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=482,
        selection_end=601,
        pre_context_frames=48,
        post_context_frames=0,
        mask_pre_offset=10,
        mask_post_offset=0,
    )

    # Independent snaps with mask_pre_offset=10: actual_pre(48) snaps to next G = 49
    # (independent of mask offset). mask_pre_offset(10) snaps to the valid set within
    # actual_pre=49 (= {0, 8, 16, 24, 32, 40, 48, 49}), next >= 10 is 16.
    # mask_start = 49 - 16 = 33; source = 49+119+0 = 168; target = 169; padding = 1;
    # mask_end = 49+119+0 = 168 reaches the last real frame, so it covers the pad: 169.
    assert result[11] == pytest.approx(33 / 24.0)
    assert result[12] == pytest.approx(169 / 24.0)
    assert project._execution_context["actual_pre_context_frames"] == 49
    assert project._execution_context["mask_pre_offset"] == 16
    assert project._execution_context["frame_count_padding"] == 1
    assert project._execution_context["mask_start_frame"] == 33
    assert project._execution_context["mask_end_frame"] == 169


def test_execute_logs_requested_and_effective_render_cache_budget(tmp_path, monkeypatch, caplog):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(tmp_path)
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    caplog.set_level("INFO", logger="sonder_editor")

    editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=1,
        render_cache_max_bytes=5_000_000_000,
        render_queue_active=False,
    )

    assert "render_cache_requested=5000000000" in caplog.text
    assert "render_cache_max_bytes=5000000000" in caplog.text
    assert "render_cache_active=True" in caplog.text


def test_execute_expands_both_sides_for_ltx_alignment(tmp_path, monkeypatch):
    # Exercises pre- AND post-side context expansion in the same render. With pre=8,
    # post=5, mask_pre=0, mask_post=0 on LTX 8n+1: actual_pre grows 8 -> 9
    # (desired mask_start=8, next grid 9); actual_post grows 5 -> 8 ((post-mask)%8=5,
    # so extension=3). source = 9+100+8 = 117; target = 121; padding = 4;
    # mask_start = 9; mask_end = 9+100+0 = 109 ceil-snaps to 113 (the latent that
    # straddles the generation end), short of the post-context, so the pad stays outside.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=100,
        selection_end=200,
        pre_context_frames=8,
        post_context_frames=5,
        mask_pre_offset=0,
        mask_post_offset=0,
    )

    assert result[11] == pytest.approx(9 / 24.0)
    assert result[12] == pytest.approx(113 / 24.0)
    assert project._execution_context["actual_pre_context_frames"] == 9
    assert project._execution_context["actual_post_context_frames"] == 8
    assert project._execution_context["frame_count"] == 121
    assert project._execution_context["frame_count_padding"] == 4
    assert project._execution_context["mask_start_frame"] == 9
    assert project._execution_context["mask_end_frame"] == 113


def test_execute_falls_back_to_floor_snap_at_scene_start(tmp_path, monkeypatch):
    # Scene-edge fallback: selection_start=3 leaves only 3 frames of pre-context
    # available. Requested pre=24 is clamped to 3; desired mask_start=3 needs to
    # reach grid value 9 (extension 6), but available=0 -> expansion is skipped
    # (all-or-nothing) and the floor snap fires as a fallback so mask_start lands
    # on grid by extending the mask back into the available pre-context (the leak
    # the new policy avoids when expansion is possible).
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=3,
        selection_end=100,
        pre_context_frames=24,
        post_context_frames=0,
        mask_pre_offset=0,
        mask_post_offset=0,
    )

    # actual_pre clamped to 3 (scene start); no expansion possible; snap floor 3 -> 1.
    assert project._execution_context["actual_pre_context_frames"] == 3
    assert result[11] == pytest.approx(1 / 24.0)
    assert project._execution_context["mask_start_frame"] == 1


def test_execute_snaps_mask_offsets_independently_of_context_frames(tmp_path, monkeypatch):
    # The core fix: setting a mask offset must NOT inflate the rendered tensor.
    # Inputs pre=24, mask_pre=12, post=24, mask_post=12 -> actual_pre snaps 24 -> 25
    # (independent of mask_pre); actual_post stays 24 (already multiple of step);
    # mask_pre_offset snaps 12 -> 16 (within {0,8,16,24,25}); mask_post_offset
    # snaps 12 -> 16 (within {0,8,16,24}). source = 25+120+24 = 169 (already in G,
    # padding=0). mask_start = 9, mask_end = 161. Crucially: rendered tensor is 169
    # frames, NOT inflated to e.g. 177 (the pre-fix coupled-expansion behavior).
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=100,
        selection_end=220,
        pre_context_frames=24,
        post_context_frames=24,
        mask_pre_offset=12,
        mask_post_offset=12,
    )

    assert result[6] == 169
    assert project._execution_context["actual_pre_context_frames"] == 25
    assert project._execution_context["actual_post_context_frames"] == 24
    assert project._execution_context["mask_pre_offset"] == 16
    assert project._execution_context["mask_post_offset"] == 16
    assert project._execution_context["frame_count"] == 169
    assert project._execution_context["frame_count_padding"] == 0
    assert project._execution_context["mask_start_frame"] == 9
    assert project._execution_context["mask_end_frame"] == 161
    # Sanity vs the post-side bug: if mask_post=0 instead, frame_count should be the
    # same 169. Verifies mask_post does not inflate the tensor.


def test_execute_snaps_stored_off_grid_mask_offsets_from_queue_job(tmp_path, monkeypatch):
    # Backward-compat regression: queued GenerationJob snapshots persisted before
    # the independent-snap rewrite carry raw off-grid mask offsets (e.g. 10). On
    # consume, the new rules snap them up to the nearest valid value (16 for LTX).
    # Verifies the consume path matches the widget-input path.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    queue_job = type(
        "DummyQueueJob",
        (),
        {
            "scene_id": "scene-1",
            "selection_start": 482,
            "selection_end": 601,
            "pre_context_frames": 48,
            "post_context_frames": 0,
            "context_frames": 48,
            "mask_pre_offset": 10,  # off-grid; pre-existing queue snapshot
            "mask_post_offset": 0,
            "template_id": "ltx-2.3",
            "frame_constraint": {"step": 8, "offset": 1, "min": 1},
            "take_placement_mode": "trimmed",
            "params": {},
            "prompt": "queued",
            "scene_name": "Scene 1",
            "status": "pending",
            "job_id": "job-1",
            "batch_id": "",
            "batch_total": 0,
            "batch_index": 0,
            "guide_frame_snapshots": [],
            "prompt_sections": [],
            "scene_width": 0,
            "scene_height": 0,
            "scene_fps": 0.0,
            "error": "",
            "progress": 0.0,
        },
    )()
    project.generation_queue = [queue_job]

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: None)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_execution_reaches_terminal_save",
        lambda self, prompt, node_id, scope=None: True,
    )
    _patch_render_and_audio(editor_node, monkeypatch)

    editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=0,
        pre_context_frames=0,
        post_context_frames=0,
        prompt={"1": {"class_type": "SonderEditor", "inputs": {}}},
        unique_id="1",
    )

    # Same end-state as the widget-input path: actual_pre 48 -> 49, mask_pre 10 -> 16.
    assert project._execution_context["actual_pre_context_frames"] == 49
    assert project._execution_context["mask_pre_offset"] == 16
    assert project._execution_context["mask_start_frame"] == 33
    assert project._execution_context["mask_end_frame"] == 169


def test_execute_first_batch_chunk_with_offset_grown_gen_renders_clean(tmp_path, monkeypatch):
    # Backend side of the frontend's first-chunk fix (resolveBatchChunkSizes): a batch's
    # first chunk sits at scene frame 0, so it has no pre-context to carry the LTX +1.
    # The frontend grows that chunk's gen by `offset` (72 -> 73) so the total lands on G
    # WITHOUT the backend tail-padding a repeated frame. This verifies the grown chunk
    # (selection [0, 73), pre=25) renders as a clean 73-frame tensor with zero padding.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=73,
        pre_context_frames=25,
        post_context_frames=0,
        mask_pre_offset=0,
        mask_post_offset=0,
    )

    # actual_pre clamps to 0 (no frames before scene start); gen=73 is already in G,
    # so total=73 with NO padding (contrast: un-grown gen=72 would round up to 73 with
    # padding=1, a repeated tail frame).
    assert result[6] == 73
    assert project._execution_context["actual_pre_context_frames"] == 0
    assert project._execution_context["frame_count"] == 73
    assert project._execution_context["frame_count_padding"] == 0
    assert project._execution_context["mask_start_frame"] == 0
    assert project._execution_context["mask_end_frame"] == 73


def test_execute_first_batch_chunk_without_offset_grown_gen_needs_padding(tmp_path, monkeypatch):
    # Companion contrast: the SAME chunk un-grown (gen=72) at scene start needs 1 frame
    # of tail padding to satisfy the constraint — which is exactly what the frontend's
    # +offset growth avoids. Locks in the motivation for the first-chunk fix.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=72,
        pre_context_frames=25,
        post_context_frames=0,
        mask_pre_offset=0,
        mask_post_offset=0,
    )

    assert result[6] == 73
    assert project._execution_context["frame_count_padding"] == 1


def test_execute_mask_times_unsnapped_without_frame_constraint(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(tmp_path, template_id="free", frame_constraint=None)
    result = _execute_constraint_test(editor_node, project, monkeypatch)
    # No constraint -> snap is a no-op; raw values pass through.
    # source = 167 (no padding); mask_start_pixel = 48, mask_end_pixel = 167.
    assert result[11] == pytest.approx(48 / 24.0)
    assert result[12] == pytest.approx(167 / 24.0)
    assert project._execution_context["mask_start_frame"] == 48
    assert project._execution_context["mask_end_frame"] == 167


def test_execution_reaches_terminal_save_only_for_linked_editor(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    prompt = _prompt_graph({
        "1": _prompt_node("SonderEditor"),
        "2": _prompt_node("SonderEditor"),
        "3": _prompt_node("SonderSaveVideo", {"project": ["2", 0], "mark_queue_complete": True}),
    })

    node = editor_node.SonderEditor()

    assert node._execution_reaches_terminal_save(prompt, "1") is False
    assert node._execution_reaches_terminal_save(prompt, "2") is True


def test_execution_reaches_terminal_save_requires_toggle(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    prompt = _prompt_graph({
        "1": _prompt_node("SonderEditor"),
        "3": _prompt_node("SonderSaveVideo", {"project": ["1", 0], "mark_queue_complete": False}),
    })

    node = editor_node.SonderEditor()

    assert node._execution_reaches_terminal_save(prompt, "1") is False
    assert node._execution_targets_unmarked_save(prompt, "1") is True


def test_execution_targets_unmarked_save_only_for_linked_editor(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    prompt = _prompt_graph({
        "1": _prompt_node("SonderEditor"),
        "2": _prompt_node("SonderEditor"),
        "3": _prompt_node("SonderSaveVideo", {"project": ["2", 0], "mark_queue_complete": False}),
    })

    node = editor_node.SonderEditor()

    assert node._execution_targets_unmarked_save(prompt, "1") is False
    assert node._execution_targets_unmarked_save(prompt, "2") is True


def test_execution_reaches_terminal_bridge_save(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    prompt = _prompt_graph({
        "1": _prompt_node("SonderEditor"),
        "3": _prompt_node("SonderSaveBridge", {"project": ["1", 0], "mark_queue_complete": True}),
    })

    node = editor_node.SonderEditor()

    assert node._execution_reaches_terminal_save(prompt, "1") is True


def test_empty_execute_result_matches_output_contract(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")

    expected_names = (
        "project", "rendered_frames", "guide_images", "guide_idx", "guide_strengths",
        "prompt", "frame_count", "fps", "width", "height", "audio",
        "mask_start_time", "mask_end_time",
    )
    assert editor_node.SonderEditor.RETURN_NAMES == expected_names
    assert len(editor_node.SonderEditor.RETURN_TYPES) == 13
    assert len(editor_node.SonderEditor.OUTPUT_TOOLTIPS) == 13

    project = timeline_state.TimelineProject(project_dir=str(tmp_path), resolution=(8, 6))
    result = editor_node.SonderEditor._empty_execute_result(project, 24.0, 8, 6)

    assert len(result) == 13
    assert result[0] is project
    assert tuple(result[1].shape) == (1, 6, 8, 3)
    assert tuple(result[2].shape) == (1, 6, 8, 3)
    assert result[3] == ""
    assert result[4] == ""
    assert result[5] == ""
    assert result[6] == 0
    assert result[7] == 24.0
    assert result[8] == 8
    assert result[9] == 6
    assert "waveform" in result[10]
    assert result[11] == 0.0
    assert result[12] == 0.0


def _make_output_demand_project(tmp_path, *, duration_frames=12, with_guide=False):
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    project_dir = tmp_path / "demand-project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    scene = timeline_state.Scene(
        scene_id="scene-1",
        name="Scene 1",
        duration_frames=duration_frames,
    )
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Demand",
        resolution=(64, 48),
        scenes=[scene],
    )
    if with_guide:
        (project_dir / "media" / "guide.png").write_bytes(b"guide")
        scene.guide_frames = [
            timeline_state.GuideFrame(
                frame_index=2,
                asset_id="guide-1",
                strength=0.75,
            ),
        ]
        project.assets = [
            timeline_state.Asset(
                asset_id="guide-1",
                asset_type="image",
                path=os.path.join("media", "guide.png"),
            ),
        ]
    return project, scene


def test_referenced_output_slots_are_strict_scoped_and_zero_based(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    node = editor_node.SonderEditor()
    prompt = _prompt_graph({
        7: _prompt_node("SonderEditor"),
        "8": _prompt_node("SonderEditor"),
        "consumer-a": _prompt_node("Consumer", {
            "project": ["7", 0],
            "frames": [7, 1],
            "other_editor": ["8", 10],
            "ordinary_list": ["not-an-editor", "value"],
        }),
        "consumer-b": _prompt_node("Consumer", {
            "guide_idx": ["7", 3],
            "audio": ["7", 10],
        }),
    })

    assert node.OUTPUT_SLOTS == {
        name: index for index, name in enumerate(node.RETURN_NAMES)
    }
    assert node._referenced_output_slots(prompt, "7") == frozenset({0, 1, 3, 10})
    assert node._referenced_output_slots(prompt, 8) == frozenset({10})


@pytest.mark.parametrize(
    "prompt,unique_id",
    [
        (None, "1"),
        (_prompt_graph({"1": _prompt_node("SonderEditor")}), None),
        (_prompt_graph({"1": _prompt_node("SonderEditor")}), "1"),
        (_prompt_graph({"1": _prompt_node("Other"), "2": _prompt_node("Use", {"x": ["1", 0]})}), "1"),
        (_prompt_graph({"1": _prompt_node("SonderEditor"), "2": _prompt_node("Use", {"x": ["1", True]})}), "1"),
        (_prompt_graph({"1": _prompt_node("SonderEditor"), "2": _prompt_node("Use", {"x": ["1", -1]})}), "1"),
        (_prompt_graph({"1": _prompt_node("SonderEditor"), "2": _prompt_node("Use", {"x": ["1", 13]})}), "1"),
        (_prompt_graph({"1": _prompt_node("SonderEditor"), "2": _prompt_node("Use", {"x": ["1", 0, "extra"]})}), "1"),
    ],
)
def test_referenced_output_slots_fail_open_on_unknown_or_malformed_demand(
    tmp_path, monkeypatch, prompt, unique_id
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    assert editor_node.SonderEditor._referenced_output_slots(prompt, unique_id) is None


def test_known_unused_empty_media_outputs_are_bounded(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    project = timeline_state.TimelineProject(
        project_dir=str(tmp_path),
        resolution=(4096, 4096),
    )

    result = editor_node.SonderEditor._empty_execute_result(
        project,
        24.0,
        4096,
        4096,
        demanded_output_slots=frozenset({0}),
    )

    assert tuple(result[1].shape) == (1, 1, 1, 3)
    assert tuple(result[2].shape) == (1, 1, 1, 3)
    assert tuple(result[10]["waveform"].shape) == (1, 2, 1)


@pytest.mark.parametrize("with_zero_duration_scene", [False, True])
def test_project_only_no_scene_or_zero_duration_uses_bounded_empty_outputs(
    tmp_path, monkeypatch, with_zero_duration_scene
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    scenes = []
    scene_id = ""
    if with_zero_duration_scene:
        scene_id = "scene-1"
        scenes.append(
            timeline_state.Scene(
                scene_id=scene_id,
                name="Empty",
                duration_frames=0,
            )
        )
    project = timeline_state.TimelineProject(
        project_dir=str(tmp_path),
        resolution=(4096, 4096),
        scenes=scenes,
    )
    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=4096,
        height=4096,
        scene_id=scene_id,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "consumer": _prompt_node("Consumer", {"project": ["editor-1", 0]}),
        }),
        unique_id="editor-1",
    )

    assert tuple(result[1].shape) == (1, 1, 1, 3)
    assert tuple(result[2].shape) == (1, 1, 1, 3)
    assert tuple(result[10]["waveform"].shape) == (1, 2, 1)


def test_editor_outputs_are_normalised_to_their_exact_socket_types(tmp_path, monkeypatch):
    # The cache pipeline substitutes only exact str/int/float values, and ComfyUI
    # keys 24 == 24.0 and 0.0 == -0.0 alike, so the Editor canonicalises them.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    np = importlib.import_module("numpy")
    cache_policy = importlib.import_module(f"{TEST_PACKAGE}.nodes.cache_policy")
    Editor = editor_node.SonderEditor

    def normalise(result):
        return cache_policy.normalise_outputs(Editor, result)

    # The slots come from RETURN_TYPES and the EXACT declarations, never a copy.
    assert cache_policy.exact_slots(Editor, "STRING") == (3, 4, 5)
    assert cache_policy.exact_slots(Editor, "INT") == (6, 8, 9)
    assert cache_policy.exact_slots(Editor, "FLOAT") == (7, 11, 12)

    class Text(str):
        def __str__(self):
            return "overridden"

    base = ["project", "frames", "guides", Text("0,8"), "1.0", "prompt", 9.0, 24, np.int64(1280), 720.0,
            "audio", -0.0, np.float32(1.5)]
    out = normalise(tuple(base))
    assert type(out[3]) is str and out[3] == "0,8"
    assert (type(out[6]), out[6]) == (int, 9)
    assert (type(out[7]), out[7]) == (float, 24.0)
    assert (type(out[8]), out[8]) == (int, 1280)
    assert (type(out[9]), out[9]) == (int, 720)
    assert type(out[11]) is float and str(out[11]) == "0.0"
    assert (type(out[12]), out[12]) == (float, 1.5)
    assert out[:3] == ("project", "frames", "guides") and out[10] == "audio"

    # Never invents a value: inexact, absent, NaN, bool or foreign shapes stay as they are.
    odd = list(base)
    odd[6], odd[7], odd[8], odd[9], odd[11] = None, float("nan"), 1280.5, True, 2 ** 60 + 1
    out = normalise(tuple(odd))
    assert out[6] is None and out[7] != out[7] and out[8] == 1280.5 and out[9] is True
    assert type(out[11]) is int
    mocked = ("project", 24)
    assert normalise(mocked) is mocked
    assert normalise(None) is None


def test_editor_normalises_an_integer_project_fps_on_the_empty_and_main_paths(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")

    empty = timeline_state.TimelineProject(project_dir=str(tmp_path), resolution=(64, 48), scenes=[])
    empty.fps = 24  # project.json can hold an integer
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: empty)
    result = editor_node.SonderEditor().execute(
        project="Existing Project", project_name="Ignored", fps=24.0, width=64, height=48,
        prompt=_prompt_graph({"e": _prompt_node("SonderEditor")}), unique_id="e")
    assert (type(result[7]), result[7]) == (float, 24.0)
    assert (type(result[8]), type(result[9])) == (int, int)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene", duration_frames=4)
    project = timeline_state.TimelineProject(project_dir=str(tmp_path), name="Main", resolution=(64, 48),
                                             scenes=[scene])
    project.fps = 24
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: project)
    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames",
                        lambda self, proj, scene, start, end, **_kw: torch.zeros(max(1, end - start), 2, 2, 3))
    monkeypatch.setattr(editor_node.SonderEditor, "_load_scene_audio",
                        lambda self, proj, scene, start, end, **_kw: editor_node._make_silent_audio(1.0))
    result = editor_node.SonderEditor().execute(
        project="Existing Project", project_name="Ignored", fps=24.0, width=64, height=48,
        scene_id="scene-1", selection_start=0, selection_end=4,
        prompt=_prompt_graph({"e": _prompt_node("SonderEditor")}), unique_id="e")
    assert len(result) == 13
    assert (type(result[7]), result[7]) == (float, 24.0)
    assert all(type(result[slot]) is float for slot in (11, 12))
    assert all(type(result[slot]) is int for slot in (6, 8, 9))
    assert all(type(result[slot]) is str for slot in (3, 4, 5))


def test_project_only_execution_skips_media_and_preserves_context(
    tmp_path, monkeypatch, caplog
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project, _scene = _make_output_demand_project(tmp_path, with_guide=True)
    calls = {"render": 0, "guide": 0, "audio": 0, "stash": 0}

    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda *args, **kwargs: calls.__setitem__("render", calls["render"] + 1),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_guide_image",
        lambda *args, **kwargs: calls.__setitem__("guide", calls["guide"] + 1),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda *args, **kwargs: calls.__setitem__("audio", calls["audio"] + 1),
    )
    monkeypatch.setattr(
        editor_node,
        "build_context_reference_stash",
        lambda *args, **kwargs: calls.__setitem__("stash", calls["stash"] + 1),
    )
    caplog.set_level("INFO", logger="sonder_editor")

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=64,
        height=48,
        scene_id="scene-1",
        selection_start=2,
        selection_end=8,
        pre_context_frames=2,
        post_context_frames=2,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "collector-1": _prompt_node("SonderMetadataCollector", {
                "project": ["editor-1", 0],
            }),
            "bridge-1": _prompt_node("SonderSaveBridge", {
                "project": ["collector-1", 0],
                "mark_queue_complete": False,
            }),
            "writer-1": _prompt_node("ExternalWriter", {
                "output_dir": ["bridge-1", 0],
            }),
        }),
        unique_id="editor-1",
    )

    assert calls == {"render": 0, "guide": 0, "audio": 0, "stash": 0}
    assert tuple(result[1].shape) == (1, 1, 1, 3)
    assert tuple(result[2].shape) == (1, 1, 1, 3)
    assert tuple(result[10]["waveform"].shape) == (1, 2, 1)
    assert result[6] == 10
    assert project._execution_context["scene_id"] == "scene-1"
    assert project._execution_context["frame_count"] == 10
    assert project._execution_context["guide_injection"]["entries"][0]["guide_id"]
    assert project._execution_context[editor_node.DRIFT_STASH_CONTEXT_KEY] is None
    assert "outputs=project" in caplog.text
    assert "skipped=rendered_frames,guide_bundle,audio" in caplog.text


def test_project_only_context_feeds_in_pack_prompt_mask_and_guide_bridges(
    tmp_path, monkeypatch
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    prompt_bridge = importlib.import_module(f"{TEST_PACKAGE}.nodes.prompt_bridge")
    masks_bridge = importlib.import_module(f"{TEST_PACKAGE}.nodes.masks_bridge")
    guides_bridge = importlib.import_module(f"{TEST_PACKAGE}.nodes.bridge_nodes")
    driver_bridge = importlib.import_module(f"{TEST_PACKAGE}.nodes.driver_bridge")
    pytest.importorskip("PIL")
    from PIL import Image

    project, scene = _make_output_demand_project(tmp_path, with_guide=True)
    Image.new("RGB", (8, 8), color=(64, 128, 192)).save(
        Path(project.project_dir) / "media" / "guide.png"
    )
    scene.prompt = "global"
    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda *args, **kwargs: pytest.fail("project bridge context rendered frames"),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_guide_image",
        lambda *args, **kwargs: pytest.fail("editor decoded direct guide outputs"),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda *args, **kwargs: pytest.fail("project bridge context mixed audio"),
    )

    prompt = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "prompt-bridge": _prompt_node("SonderPromptRelayBridge", {
            "project": ["editor-1", 0],
        }),
        "mask-bridge": _prompt_node("SonderMasksBridge", {
            "project": ["editor-1", 0],
        }),
        "guides-start": _prompt_node("SonderGuidesBridgeStart", {
            "project": ["editor-1", 0],
        }),
        "driver-selector": _prompt_node("SonderDriverSelector", {
            "project": ["editor-1", 0],
        }),
    })
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=64,
        height=48,
        scene_id="scene-1",
        selection_start=2,
        selection_end=6,
        pre_context_frames=2,
        post_context_frames=2,
        prompt=prompt,
        unique_id="editor-1",
    )

    relay = prompt_bridge.build_window_relay_payload(project)
    masks = masks_bridge.resolve_mask_times(project)
    guide_result = guides_bridge.SonderGuidesBridgeStart().execute(
        project,
        iteration_index=0,
    )
    driver_ref, has_driver = driver_bridge.SonderDriverSelector().execute(project)
    driver_result = driver_bridge.SonderDriverBridge().execute(driver_ref)

    assert tuple(result[1].shape) == (1, 1, 1, 3)
    assert relay["window_start"] == 0
    assert relay["window_end"] == 8
    assert masks["video_mask_start_time"] == pytest.approx(result[11])
    assert masks["video_mask_end_time"] == pytest.approx(result[12])
    assert tuple(guide_result[1].shape) == (1, 48, 64, 3)
    assert guide_result[2] == 2
    assert guide_result[3] == pytest.approx(0.75)
    assert has_driver == 0
    assert tuple(driver_result[0].shape) == (1, 48, 64, 3)
    assert driver_result[2] == 0.0


def test_project_only_queue_peek_preserves_snapshot_context_without_media(
    tmp_path, monkeypatch
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    project, _scene = _make_output_demand_project(tmp_path)
    job = timeline_state.GenerationJob(
        job_id="job-peek",
        scene_id="scene-1",
        selection_start=3,
        selection_end=7,
        pre_context_frames=1,
        post_context_frames=1,
        prompt="frozen prompt",
        status="pending",
        params={"snapshot_version": 1},
    )
    project.generation_queue = [job]
    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda *args, **kwargs: pytest.fail("project-only queue peek rendered frames"),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda *args, **kwargs: pytest.fail("project-only queue peek mixed audio"),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=64,
        height=48,
        scene_id="scene-1",
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "bridge-1": _prompt_node("SonderSaveBridge", {
                "project": ["editor-1", 0],
                "mark_queue_complete": False,
            }),
        }),
        unique_id="editor-1",
    )

    assert job.status == "pending"
    assert result[5] == "frozen prompt"
    assert result[6] == 6
    assert tuple(result[1].shape) == (1, 1, 1, 3)
    assert project._execution_context["queue_job_id"] == ""
    assert project._execution_context["queue_job_ref_id"] == "job-peek"
    assert project._execution_context["context_start"] == 2
    assert project._execution_context["context_end"] == 8


def test_guide_and_audio_demand_materialize_without_rendering(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    project, _scene = _make_output_demand_project(tmp_path, with_guide=True)
    calls = {"render": 0, "guide": 0, "audio": 0}

    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda *args, **kwargs: calls.__setitem__("render", calls["render"] + 1),
    )

    def load_guide(*_args, **_kwargs):
        calls["guide"] += 1
        return torch.ones(48, 64, 3, dtype=torch.float32)

    def load_audio(*_args, **_kwargs):
        calls["audio"] += 1
        return editor_node._make_silent_audio(0.5)

    monkeypatch.setattr(editor_node.SonderEditor, "_load_guide_image", load_guide)
    monkeypatch.setattr(editor_node.SonderEditor, "_load_scene_audio", load_audio)

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=64,
        height=48,
        scene_id="scene-1",
        selection_start=0,
        selection_end=8,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "consumer-1": _prompt_node("Consumer", {
                "project": ["editor-1", 0],
                "guide_idx": ["editor-1", 3],
                "audio": ["editor-1", 10],
            }),
        }),
        unique_id="editor-1",
    )

    assert calls == {"render": 0, "guide": 1, "audio": 1}
    assert tuple(result[1].shape) == (1, 1, 1, 3)
    assert tuple(result[2].shape) == (1, 48, 64, 3)
    assert result[3] == "2"
    assert result[4] == "0.7500"
    assert result[10]["waveform"].shape[-1] > 1


@pytest.mark.parametrize(
    "correction_value,pre_context_frames,expected_render",
    [
        ("__missing__", 4, True),
        (False, 4, False),
        (["toggle-1", 0], 4, True),
        ("__missing__", 0, False),
    ],
)
def test_color_drift_requirement_is_an_implicit_render_demand(
    tmp_path,
    monkeypatch,
    correction_value,
    pre_context_frames,
    expected_render,
):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    project, _scene = _make_output_demand_project(tmp_path)
    calls = {"render": 0, "stash": 0}

    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)

    def render(_self, _project, _scene, start, end, **_kwargs):
        calls["render"] += 1
        return torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32)

    def stash(*_args, **_kwargs):
        calls["stash"] += 1
        return {"reference": True}

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", render)
    monkeypatch.setattr(editor_node, "build_context_reference_stash", stash)

    save_inputs = {
        "project": ["collector-1", 0],
        "frames": ["external-frames", 0],
        "mark_queue_complete": False,
    }
    if correction_value != "__missing__":
        save_inputs["color_drift_correction"] = correction_value
    prompt = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "collector-1": _prompt_node("SonderMetadataCollector", {
            "project": ["editor-1", 0],
        }),
        "external-frames": _prompt_node("ExternalFrames"),
        "toggle-1": _prompt_node("Boolean"),
        "save-1": _prompt_node("SonderSaveVideo", save_inputs),
    })

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=64,
        height=48,
        scene_id="scene-1",
        selection_start=4,
        selection_end=8,
        pre_context_frames=pre_context_frames,
        prompt=prompt,
        unique_id="editor-1",
    )

    assert calls["render"] == int(expected_render)
    assert calls["stash"] == int(expected_render)
    if expected_render:
        assert tuple(result[1].shape) == (4 + pre_context_frames, 2, 2, 3)
        assert project._execution_context[editor_node.DRIFT_STASH_CONTEXT_KEY] == {
            "reference": True,
        }
    else:
        assert tuple(result[1].shape) == (1, 1, 1, 3)
        assert project._execution_context[editor_node.DRIFT_STASH_CONTEXT_KEY] is None


def test_output_demand_transitions_do_not_reuse_placeholders(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    project, _scene = _make_output_demand_project(tmp_path)
    render_calls = []

    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)

    def render(_self, _project, _scene, start, end, **_kwargs):
        render_calls.append((start, end))
        return torch.ones(max(1, end - start), 2, 2, 3, dtype=torch.float32)

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", render)
    node = editor_node.SonderEditor()
    base_kwargs = {
        "project": "Existing Project",
        "project_name": "Ignored",
        "fps": 24.0,
        "width": 64,
        "height": 48,
        "scene_id": "scene-1",
        "selection_start": 0,
        "selection_end": 4,
        "unique_id": "editor-1",
    }
    project_only = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "consumer": _prompt_node("Consumer", {"project": ["editor-1", 0]}),
    })
    frames_used = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "consumer": _prompt_node("Consumer", {"frames": ["editor-1", 1]}),
    })

    first = node.execute(prompt=project_only, **base_kwargs)
    second = node.execute(prompt=frames_used, **base_kwargs)
    third = node.execute(prompt=project_only, **base_kwargs)

    assert tuple(first[1].shape) == (1, 1, 1, 3)
    assert tuple(second[1].shape) == (4, 2, 2, 3)
    assert torch.all(second[1] == 1)
    assert tuple(third[1].shape) == (1, 1, 1, 3)
    assert render_calls == [(0, 4)]


def test_execute_emits_guide_strengths_and_empty_csvs(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True)
    (project_dir / "media" / "guide.png").write_bytes(b"guide")

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene", duration_frames=12)
    scene.guide_frames = [
        timeline_state.GuideFrame(frame_index=1, asset_id="guide-a", strength=0.25),
        timeline_state.GuideFrame(frame_index=4, asset_id="guide-b", strength=0.9, muted=True),
    ]
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Guides",
        resolution=(768, 512),
        scenes=[scene],
    )
    project.assets = [
        timeline_state.Asset(asset_id="guide-a", asset_type="image", path=os.path.join("media", "guide.png")),
        timeline_state.Asset(asset_id="guide-b", asset_type="image", path=os.path.join("media", "guide.png")),
    ]

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_guide_image",
        lambda self, path, asset_type, target_w, target_h, **_kwargs: torch.ones(target_h, target_w, 3, dtype=torch.float32),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=8,
    )

    assert result[3] == "1"
    assert result[4] == "0.2500"
    assert tuple(result[2].shape) == (1, 512, 768, 3)

    scene.guide_track_config = timeline_state.LaneConfig(hidden=True)
    hidden_track_result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=8,
    )

    assert hidden_track_result[3] == ""
    assert hidden_track_result[4] == ""
    assert tuple(hidden_track_result[2].shape) == (1, 512, 768, 3)

    scene.guide_track_config = timeline_state.LaneConfig()
    scene.guide_frames = []
    empty_result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=0,
        selection_end=8,
    )

    assert empty_result[3] == ""
    assert empty_result[4] == ""
    assert tuple(empty_result[2].shape) == (1, 512, 768, 3)


def test_guide_image_output_letterboxes_to_project_canvas(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    cv2 = importlib.import_module("cv2")
    np = importlib.import_module("numpy")

    image_path = tmp_path / "portrait.png"
    portrait_bgr = np.full((4, 2, 3), 255, dtype=np.uint8)
    assert cv2.imwrite(str(image_path), portrait_bgr)

    tensor = editor_node.SonderEditor()._load_guide_image(
        str(image_path),
        "image",
        4,
        4,
        fit_mode="fit",
    )

    assert tuple(tensor.shape) == (4, 4, 3)
    np_tensor = tensor.numpy()
    assert np.allclose(np_tensor[:, 0, :], 0.0)
    assert np.allclose(np_tensor[:, 3, :], 0.0)
    assert np.allclose(np_tensor[:, 1:3, :], 1.0)


def test_render_scene_frames_excludes_motion_driver_clips(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    np = importlib.import_module("numpy")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True)
    (project_dir / "media" / "render.mp4").write_bytes(b"render")
    (project_dir / "media" / "driver.mp4").write_bytes(b"driver")
    project = timeline_state.TimelineProject(project_dir=str(project_dir), name="Render")
    scene = timeline_state.Scene(scene_id="scene-1", duration_frames=1)
    scene.video_lane_configs = [timeline_state.LaneConfig()]
    scene.clips = [
        timeline_state.ClipReference(
            source_path=os.path.join("media", "render.mp4"),
            timeline_start_frame=0,
            timeline_end_frame=1,
            role="render",
        ),
        timeline_state.ClipReference(
            source_path=os.path.join("media", "driver.mp4"),
            timeline_start_frame=0,
            timeline_end_frame=1,
            role="motion_driver",
        ),
    ]

    class FakeCapture:
        def __init__(self, path):
            self.path = path

        def isOpened(self):
            return True

        def set(self, prop, value):
            pass

        def read(self):
            color = [255, 0, 0] if self.path.endswith("render.mp4") else [0, 0, 255]
            return True, np.full((2, 2, 3), color, dtype=np.uint8)

        def release(self):
            pass

    monkeypatch.setattr(editor_node.cv2, "VideoCapture", FakeCapture)

    tensor = editor_node.SonderEditor()._render_scene_frames(project, scene, 0, 1)

    # Render source is blue after BGR->RGB conversion; red would mean the driver leaked in.
    assert float(tensor[..., 2].max()) == pytest.approx(1.0)
    assert float(tensor[..., 0].max()) == pytest.approx(0.0)


def test_render_scene_frames_uses_take_source_in_without_repeating_seam_frame(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    np = importlib.import_module("numpy")

    project_dir = tmp_path / "project"
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True)
    (media_dir / "chunk1.mp4").write_bytes(b"chunk1")
    (media_dir / "chunk2.mp4").write_bytes(b"chunk2")

    project = timeline_state.TimelineProject(project_dir=str(project_dir), resolution=(1, 1))
    scene = timeline_state.Scene(scene_id="scene-1", duration_frames=10)
    scene.video_lane_configs = [timeline_state.LaneConfig(), timeline_state.LaneConfig()]
    scene.clips = [
        timeline_state.ClipReference(
            source_path=os.path.join("media", "chunk1.mp4"),
            timeline_start_frame=0,
            timeline_end_frame=6,
            source_in_frame=0,
            source_out_frame=6,
            total_source_frames=6,
            track_index=0,
        ),
        timeline_state.ClipReference(
            source_path=os.path.join("media", "chunk2.mp4"),
            timeline_start_frame=6,
            timeline_end_frame=10,
            source_in_frame=2,
            source_out_frame=6,
            total_source_frames=6,
            track_index=1,
        ),
    ]

    class NumberedCapture:
        def __init__(self, path):
            self.path = path
            self.pos = 0

        def isOpened(self):
            return True

        def set(self, prop, value):
            if prop == editor_node.cv2.CAP_PROP_POS_FRAMES:
                self.pos = int(value)

        def grab(self):
            self.pos += 1
            return True

        def read(self):
            base = 4 if self.path.endswith("chunk2.mp4") else 0
            value = base + self.pos
            self.pos += 1
            return True, np.full((1, 1, 3), value, dtype=np.uint8)

        def release(self):
            pass

    monkeypatch.setattr(editor_node.cv2, "VideoCapture", NumberedCapture)

    tensor = editor_node.SonderEditor()._render_scene_frames(project, scene, 4, 8)
    values = [round(float(tensor[i, 0, 0, 0]) * 255) for i in range(tensor.shape[0])]

    assert values == [4, 5, 6, 7]


# A queued job freezes Keep padding: absent (jobs queued before it existed) means
# off, whatever the live widget says; only a frozen true turns it on.
@pytest.mark.parametrize("frozen_keep_padding", ["absent", False, True])
def test_execute_peeks_pending_queue_job_without_downstream_save(tmp_path, monkeypatch, frozen_keep_padding):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 40
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=10,
        selection_end=30,
        pre_context_frames=4,
        post_context_frames=6,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )
    if frozen_keep_padding != "absent":
        queue_job.take_keep_padding = frozen_keep_padding

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    save_calls = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: save_calls.append("saved"))
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    node = editor_node.SonderEditor()
    result = node.execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
        }),
        unique_id="editor-1",
        scene_id="scene-1",
        selection_start=2,
        selection_end=8,
        pre_context_frames=1,
        post_context_frames=2,
        take_placement_mode="untrimmed",
        take_keep_padding=frozen_keep_padding is not True,
    )

    # render_queue_active defaults True and a job is pending; with no save node the
    # editor PEEKS the queued snapshot (renders its range) without consuming it. The
    # no-mutation invariants below prove peek != consume.
    assert save_calls == []
    assert queue_job.status == "pending"
    # Queued snapshot 10-30 with pre=4/post=6 → gen window [6, 36) = 30 frames,
    # overriding the live 2-8 selection passed to execute(); mask spans 4/24 → 24/24.
    assert result[5] == "queued prompt"
    assert result[6] == 30
    assert result[11] == pytest.approx(4 / 24.0)
    assert result[12] == pytest.approx(24 / 24.0)
    assert project._execution_context["queue_job_id"] == ""
    # Snapshot reference for read-only consumers (prompt relay bridge) IS set on peek
    assert project._execution_context["queue_job_ref_id"] == "job-1"
    assert project._execution_context["take_placement_mode"] == "untrimmed"
    assert project._execution_context["take_keep_padding"] is (frozen_keep_padding is True)


def test_execute_consumes_pending_queue_job_snapshot(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    guide_dir = tmp_path / "media"
    guide_dir.mkdir(exist_ok=True)
    (guide_dir / "guide.png").write_bytes(b"guide")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 40
        width = 6
        height = 4
        fps = 24.0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=10,
        selection_end=30,
        pre_context_frames=4,
        post_context_frames=6,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[
            {"frame_index": 20, "asset_id": "guide-1", "source": "asset", "strength": 1.0},
        ],
        scene_width=8,
        scene_height=6,
        scene_fps=30.0,
        take_placement_mode="untrimmed",
        take_placement_linked=False,
        take_placement_muted=True,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (7, 5)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            if asset_id != "guide-1":
                return None
            return types.SimpleNamespace(asset_id=asset_id, asset_type="image", path=os.path.join("media", "guide.png"))

    project = DummyProject()
    saved_statuses = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: saved_statuses.append(project.generation_queue[0].status))
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: torch.zeros(
            max(1, end - start),
            scene.height or proj.resolution[1],
            scene.width or proj.resolution[0],
            3,
            dtype=torch.float32,
        ),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_guide_image",
        lambda self, path, asset_type, target_w, target_h, **_kwargs: torch.ones(target_h, target_w, 3, dtype=torch.float32),
    )

    node = editor_node.SonderEditor()
    result = node.execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "save-1": _prompt_node("SonderSaveVideo", {"project": ["editor-1", 0], "mark_queue_complete": True}),
            "guide-use": _prompt_node("TestGuideConsumer", {
                "images": ["editor-1", 2],
                "indices": ["editor-1", 3],
                "strengths": ["editor-1", 4],
            }),
        }),
        unique_id="editor-1",
        scene_id="widget-scene",
        selection_start=1,
        selection_end=2,
        pre_context_frames=0,
        post_context_frames=0,
    )

    assert saved_statuses == ["running"]
    assert project.generation_queue[0].status == "running"
    assert result[3] == "14"
    assert result[4] == "1.0000"
    assert result[5] == "queued prompt"
    assert result[6] == 30
    assert result[7] == 30.0
    assert result[8] == 8
    assert result[9] == 6
    assert project._execution_context["_render_raster_hw"] == (6, 8)
    assert result[11] == pytest.approx(4 / 30.0)
    assert result[12] == pytest.approx(24 / 30.0)
    assert project._execution_context["queue_job_id"] == "job-1"
    # Consume also carries the read-only snapshot reference
    assert project._execution_context["queue_job_ref_id"] == "job-1"
    assert project._execution_context["take_placement_mode"] == "untrimmed"
    # take_placement_linked / take_placement_muted are NOT frozen per job
    # (2026-06-11): the stored job values (False/True above) must be ignored
    # in favor of the live widget inputs (defaults True/False here).
    assert project._execution_context["take_placement_linked"] is True
    assert project._execution_context["take_placement_muted"] is False


def test_consumed_queue_job_renders_snapshot_range(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 96
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=24,
        selection_end=48,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    render_ranges = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: None)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: (
            render_ranges.append((start, end))
            or torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32)
        ),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "save-1": _prompt_node("SonderSaveVideo", {
                "project": ["editor-1", 0],
                "frames": ["editor-1", 1],
                "mark_queue_complete": True,
            }),
        }),
        unique_id="editor-1",
        scene_id="scene-1",
        selection_start=0,
        selection_end=0,
    )

    assert render_ranges == [(24, 48)]
    assert result[5] == "queued prompt"
    assert result[6] == 24
    assert project._execution_context["queue_job_id"] == "job-1"


@pytest.mark.parametrize("queue_status", ["pending", "running"])
def test_unmarked_save_with_active_queue_peeks_without_completion(tmp_path, monkeypatch, queue_status):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 40
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=10,
        selection_end=30,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status=queue_status,
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

    project = DummyProject()
    save_calls = []
    render_ranges = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: save_calls.append(queue_job.status))
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: (
            render_ranges.append((start, end))
            or torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32)
        ),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "save-1": _prompt_node("SonderSaveVideo", {
                "project": ["editor-1", 0],
                "frames": ["editor-1", 1],
                "mark_queue_complete": False,
            }),
        }),
        unique_id="editor-1",
        scene_id="scene-1",
        selection_start=0,
        selection_end=0,
    )

    assert queue_job.status == queue_status
    assert save_calls == []
    assert render_ranges == [(10, 30)]
    assert result[5] == "queued prompt"
    assert result[6] == 20
    assert project._execution_context["selection_start"] == 10
    assert project._execution_context["selection_end"] == 30
    assert project._execution_context["queue_job_id"] == ""


def test_render_queue_inactive_ignores_terminal_save_queue(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 40
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=10,
        selection_end=30,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    save_calls = []
    render_ranges = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: save_calls.append(queue_job.status))
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: (
            render_ranges.append((start, end))
            or torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32)
        ),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "save-1": _prompt_node("SonderSaveVideo", {
                "project": ["editor-1", 0],
                "frames": ["editor-1", 1],
                "mark_queue_complete": True,
            }),
        }),
        unique_id="editor-1",
        scene_id="scene-1",
        selection_start=2,
        selection_end=8,
        render_queue_active=False,
    )

    assert queue_job.status == "pending"
    assert save_calls == []
    assert render_ranges == [(2, 8)]
    assert result[5] == "live:2-8"
    assert result[6] == 6
    assert project._execution_context["queue_job_id"] == ""


def test_consumed_queue_job_zero_range_raises(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 40
        width = 0
        height = 0
        fps = 0
        guide_frames = []

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=10,
        selection_end=10,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
        batch_id="",
        batch_index=0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

    project = DummyProject()
    save_states = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(
        editor_node,
        "save_project",
        lambda proj, **_kwargs: save_states.append((queue_job.status, queue_job.error)),
    )

    with pytest.raises(RuntimeError, match="zero or invalid range"):
        editor_node.SonderEditor().execute(
            project="Existing Project",
            project_name="Ignored",
            fps=24.0,
            width=768,
            height=512,
            prompt=_prompt_graph({
                "editor-1": _prompt_node("SonderEditor"),
                "save-1": _prompt_node("SonderSaveVideo", {"project": ["editor-1", 0], "mark_queue_complete": True}),
            }),
            unique_id="editor-1",
        )

    assert save_states[0][0] == "running"
    assert save_states[-1][0] == "failed"
    assert "zero or invalid range" in save_states[-1][1]
    assert queue_job.status == "failed"


def test_no_active_queue_runs_full_scene(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 18
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = []

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    render_ranges = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda project, **_kwargs: None)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: (
            render_ranges.append((start, end))
            or torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32)
        ),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
        }),
        unique_id="editor-1",
        scene_id="scene-1",
        selection_start=0,
        selection_end=0,
    )

    assert render_ranges == [(0, 18)]
    assert result[5] == "live:0-18"
    assert result[6] == 18


def test_bridge_terminal_consumes_queue_job(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 24
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=4,
        selection_end=12,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    save_calls = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: save_calls.append(project.generation_queue[0].status))
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    node = editor_node.SonderEditor()
    result = node.execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "bridge-1": _prompt_node("SonderSaveBridge", {"project": ["editor-1", 0], "mark_queue_complete": True}),
        }),
        unique_id="editor-1",
    )

    assert save_calls == ["running"]
    assert queue_job.status == "running"
    assert result[5] == "queued prompt"
    assert project._execution_context["queue_job_id"] == "job-1"


def test_editor_to_bridge_marks_queue_complete_round_trip(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    project_manager = importlib.import_module(f"{TEST_PACKAGE}.server.project_manager")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")
    torch = importlib.import_module("torch")
    from PIL import Image

    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    base_dir = tmp_path / "sonder-projects"
    base_dir.mkdir(exist_ok=True)
    project = project_manager.create_project("Bridge_RT", base_dir=str(base_dir))
    project.add_scene(timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=24))
    queue_job = timeline_state.GenerationJob(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=0,
        selection_end=24,
        status="pending",
        prompt="queued prompt",
    )
    project.generation_queue.append(queue_job)
    project_manager.save_project(project)
    project_basename = os.path.basename(project.project_dir)

    monkeypatch.setattr(editor_node, "_get_projects_base_dir", lambda: str(base_dir))
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda *args, **kwargs: pytest.fail("Save Bridge project-only execution rendered frames"),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda *args, **kwargs: pytest.fail("Save Bridge project-only execution mixed audio"),
    )

    with io_nodes._BRIDGE_REGISTRY_LOCK:
        io_nodes._BRIDGE_REGISTRY.clear()
        io_nodes._BRIDGE_PROMPT_WATCHERS.clear()
        io_nodes._BRIDGE_PROMPT_KEY_BY_OBJECT_ID.clear()
        io_nodes._BRIDGE_PROMPT_OBJECT_IDS_BY_KEY.clear()
    io_nodes._BRIDGE_HOOKED_PROMPT_QUEUE_ID = None
    monkeypatch.setattr(io_nodes, "_ensure_prompt_bridge_watcher", lambda *args, **kwargs: None)

    prompt = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "bridge-1": _prompt_node("SonderSaveBridge", {"project": ["editor-1", 0], "mark_queue_complete": True}),
    })

    editor_result = editor_node.SonderEditor().execute(
        project=project_basename,
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=prompt,
        unique_id="editor-1",
    )
    proj_after_editor = editor_result[0]
    assert tuple(editor_result[1].shape) == (1, 1, 1, 3)
    assert tuple(editor_result[10]["waveform"].shape) == (1, 2, 1)
    assert proj_after_editor._execution_context["queue_job_id"] == "job-1"

    bridge = io_nodes.SonderSaveBridge()
    output_dir, _ = bridge.prepare_output(
        proj_after_editor,
        mark_queue_complete=True,
        prompt=prompt,
        unique_id="bridge-1",
    )
    output_path = Path(output_dir) / "result.png"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (2, 2), color=(10, 20, 30)).save(output_path)

    prompt_key = next(iter(io_nodes._BRIDGE_REGISTRY.keys()))[0]
    io_nodes._finalize_prompt_bridges(prompt_key)

    restored = project_manager.load_project(proj_after_editor.project_dir)
    assert len(restored.assets) == 1
    assert restored.generation_queue[0].status == "completed"
    assert restored.generation_queue[0].result_asset_id == restored.assets[0].asset_id


def _execute_with_a_missing_queued_scene(editor_node, tmp_path, monkeypatch):
    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-missing",
        selection_start=0,
        selection_end=24,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self.generation_queue = [queue_job]

        @staticmethod
        def get_scene(scene_id):
            return None

    project = DummyProject()
    save_states = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(
        editor_node,
        "save_project",
        lambda proj, **_kwargs: save_states.append((queue_job.status, queue_job.error)),
    )

    node = editor_node.SonderEditor()
    with pytest.raises(RuntimeError, match="Queued scene not found"):
        node.execute(
            project="Existing Project",
            project_name="Ignored",
            fps=24.0,
            width=768,
            height=512,
            prompt=_prompt_graph({
                "editor-1": _prompt_node("SonderEditor"),
                "save-1": _prompt_node("SonderSaveVideo", {"project": ["editor-1", 0], "mark_queue_complete": True}),
            }),
            unique_id="editor-1",
        )

    return queue_job, save_states


def test_execute_marks_missing_queued_scene_failed(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    queue_job, save_states = _execute_with_a_missing_queued_scene(editor_node, tmp_path, monkeypatch)

    assert save_states[0][0] == "running"
    assert save_states[-1][0] == "failed"
    assert "Queued scene not found" in save_states[-1][1]
    assert queue_job.status == "failed"


def test_consume_resets_stale_running_job(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    job_a = types.SimpleNamespace(
        job_id="job-a",
        status="running",
        error="stale",
        progress=0.5,
    )
    job_b = types.SimpleNamespace(
        job_id="job-b",
        status="pending",
        error="queued",
        progress=0.25,
    )
    project = types.SimpleNamespace(generation_queue=[job_a, job_b])
    save_states = []

    monkeypatch.setattr(
        editor_node,
        "save_project",
        lambda proj, **_kwargs: save_states.append(
            [(job.job_id, job.status, job.error, job.progress) for job in proj.generation_queue]
        ),
    )

    node = editor_node.SonderEditor()
    project, consumed = node._consume_queue_job(project)

    assert consumed is job_a
    assert job_a.status == "running"
    assert job_a.error == ""
    assert job_a.progress == 0.0
    assert job_b.status == "pending"
    assert job_b.error == "queued"
    assert job_b.progress == 0.25
    assert save_states == [[
        ("job-a", "running", "", 0.0),
        ("job-b", "pending", "queued", 0.25),
    ]]


def test_consume_resets_sole_stale_running_job(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    job_a = types.SimpleNamespace(
        job_id="job-a",
        status="running",
        error="stale",
        progress=0.5,
    )
    project = types.SimpleNamespace(generation_queue=[job_a])
    save_states = []

    monkeypatch.setattr(
        editor_node,
        "save_project",
        lambda proj, **_kwargs: save_states.append(
            [(job.job_id, job.status, job.error, job.progress) for job in proj.generation_queue]
        ),
    )

    node = editor_node.SonderEditor()
    project, consumed = node._consume_queue_job(project)

    assert consumed is job_a
    assert job_a.status == "running"
    assert job_a.error == ""
    assert job_a.progress == 0.0
    assert save_states == [[("job-a", "running", "", 0.0)]]


def test_consume_queue_job_uses_pre_claim_version(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    job = types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)
    project = types.SimpleNamespace(
        project_dir="project-dir",
        modified_at="base-version",
        generation_queue=[job],
    )
    save_kwargs = []

    def fake_save(proj, **kwargs):
        save_kwargs.append(kwargs)
        proj.modified_at = "post-claim-version"

    monkeypatch.setattr(editor_node, "save_project", fake_save)

    node = editor_node.SonderEditor()
    project, consumed = node._consume_queue_job(project)

    assert consumed is job
    assert job.base_modified_at == "base-version"
    assert save_kwargs == [{"expected_modified_at": "base-version"}]


def test_consume_queue_job_retries_conflict_instead_of_live_fallback(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    first_job = types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)
    first_project = types.SimpleNamespace(
        project_dir="project-dir",
        modified_at="base-version",
        generation_queue=[first_job],
    )
    retry_job = types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)
    retry_project = types.SimpleNamespace(
        project_dir="project-dir",
        modified_at="new-version",
        generation_queue=[retry_job],
    )
    calls = {"save": 0, "load": 0}

    def fake_save(proj, **kwargs):
        calls["save"] += 1
        if calls["save"] == 1:
            raise editor_node.ProjectVersionConflict(
                project_dir="project-dir",
                expected_modified_at=kwargs.get("expected_modified_at", ""),
                actual_modified_at="new-version",
            )
        proj.modified_at = "post-claim-version"

    def fake_load(project_dir):
        calls["load"] += 1
        assert project_dir == "project-dir"
        return retry_project

    monkeypatch.setattr(editor_node, "save_project", fake_save)
    monkeypatch.setattr(editor_node, "load_project", fake_load)

    node = editor_node.SonderEditor()
    project, consumed = node._consume_queue_job(first_project)

    # Run cutoff Phase 2: the conflict never swaps the model the Editor read for the
    # reload. The claim lands on live by id; the job renders from the read record,
    # which carries the base the claim was made against.
    assert project is first_project
    assert consumed is first_job
    assert retry_job.status == "running"
    assert retry_job.base_modified_at == "new-version"
    assert first_job.base_modified_at == "new-version"
    assert calls == {"save": 2, "load": 1}


@pytest.mark.parametrize("raised, leased_after", [("busy", False), ("after_commit", True)])
def test_a_claim_whose_save_failed_keeps_its_lease_only_if_it_may_have_committed(
        tmp_path, monkeypatch, raised, leased_after):
    """Busy is raised before anything is saved, so the job on disk may be another
    process's claim, which this run's release must not reset. Any other failure can
    follow the commit, and then only this run's release returns the job."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    project = types.SimpleNamespace(
        project_dir="dir-a", modified_at="v1",
        generation_queue=[types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)])
    error = editor_node.ProjectBusyError() if raised == "busy" else OSError("directory sync failed")
    saves = []

    def save(proj, **_kwargs):
        saves.append(1)
        raise error

    monkeypatch.setattr(editor_node, "save_project", save)
    runs.open_release("5", "prompt-5")
    node = editor_node.SonderEditor()
    node._run_lease_key = "5"
    with pytest.raises(OSError) as caught:
        node._consume_queue_job(project)
    assert caught.value is error and len(saves) == 1
    assert runs.holds_lease("dir-a", "job-a") is leased_after
    runs.reset_for_tests()


def test_marking_a_failed_job_retries_a_busy_project(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    job = types.SimpleNamespace(job_id="job-a", status="running", error="", progress=0.0)
    project = types.SimpleNamespace(project_dir="dir-a", modified_at="v1", generation_queue=[job])
    attempts = []

    def save(proj, **_kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise editor_node.ProjectBusyError()

    monkeypatch.setattr(editor_node, "save_project", save)
    # The failure is written to live by id, each attempt on a fresh read.
    reads = []

    def load(_dir):
        live_job = types.SimpleNamespace(job_id="job-a", status="running", error="", progress=0.0)
        reads.append(live_job)
        return types.SimpleNamespace(project_dir="dir-a", modified_at="v1", generation_queue=[live_job])

    monkeypatch.setattr(editor_node, "load_project", load)
    editor_node.SonderEditor()._mark_queue_job_failed(project, job, "render exploded")
    assert len(attempts) == 3 and len(reads) == 3
    assert (reads[-1].status, reads[-1].error) == ("failed", "render exploded")
    assert job.status == "running"  # the model the Editor read is never written


def test_failing_to_mark_the_job_does_not_replace_the_runs_error(tmp_path, monkeypatch, caplog):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    monkeypatch.setattr(editor_node.SonderEditor, "_mark_queue_job_failed",
                        lambda *_: (_ for _ in ()).throw(RuntimeError("another process held the project")))
    _execute_with_a_missing_queued_scene(editor_node, tmp_path, monkeypatch)
    assert "Could not mark queue job job-1 failed" in caplog.text


def test_mark_queue_job_failed_skips_later_batch_siblings(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    job_a = types.SimpleNamespace(
        job_id="job-a",
        batch_id="batch-1",
        batch_index=0,
        status="pending",
        error="",
        progress=0.0,
    )
    job_b = types.SimpleNamespace(
        job_id="job-b",
        batch_id="batch-1",
        batch_index=1,
        status="running",
        error="",
        progress=0.5,
    )
    job_c = types.SimpleNamespace(
        job_id="job-c",
        batch_id="batch-1",
        batch_index=2,
        status="pending",
        error="",
        progress=0.0,
    )
    job_d = types.SimpleNamespace(
        job_id="job-d",
        batch_id="other-batch",
        batch_index=0,
        status="pending",
        error="",
        progress=0.0,
    )
    project = types.SimpleNamespace(project_dir="dir-a", modified_at="v1",
                                    generation_queue=[job_a, job_b, job_c, job_d])
    save_states = []

    monkeypatch.setattr(editor_node, "load_project", lambda _dir: project)
    monkeypatch.setattr(
        editor_node,
        "save_project",
        lambda proj, **_kwargs: save_states.append(
            [(job.job_id, job.status, job.error, job.progress) for job in proj.generation_queue]
        ),
    )

    node = editor_node.SonderEditor()
    node._mark_queue_job_failed(project, job_b, "render exploded")

    assert job_a.status == "pending"
    assert job_b.status == "failed"
    assert job_b.error == "render exploded"
    assert job_b.progress == 0.0
    assert job_c.status == "failed"
    assert "Skipped after earlier batch failure (job-b)" == job_c.error
    assert job_c.progress == 0.0
    assert job_d.status == "pending"
    assert save_states == [[
        ("job-a", "pending", "", 0.0),
        ("job-b", "failed", "render exploded", 0.0),
        ("job-c", "failed", "Skipped after earlier batch failure (job-b)", 0.0),
        ("job-d", "pending", "", 0.0),
    ]]


def test_stale_running_job_recovered_on_second_execute(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 24
        width = 0
        height = 0
        fps = 0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return f"live:{start_frame}-{end_frame}"

    queue_job = types.SimpleNamespace(
        job_id="job-1",
        scene_id="scene-1",
        selection_start=4,
        selection_end=12,
        pre_context_frames=0,
        post_context_frames=0,
        context_frames=0,
        prompt="queued prompt",
        status="pending",
        error="",
        progress=0.0,
        params={"snapshot_version": 1},
        guide_frame_snapshots=[],
        scene_width=0,
        scene_height=0,
        scene_fps=0.0,
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (768, 512)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return None

    project = DummyProject()
    save_states = []

    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(
        editor_node,
        "save_project",
        lambda proj, **_kwargs: save_states.append(
            [(job.job_id, job.status, job.error, job.progress) for job in proj.generation_queue]
        ),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, **_kwargs: torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )

    node = editor_node.SonderEditor()

    first_result = node.execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "save-1": _prompt_node("SonderSaveVideo", {"project": ["editor-1", 0], "mark_queue_complete": True}),
        }),
        unique_id="editor-1",
    )
    first_job_id = project._execution_context["queue_job_id"]

    queue_job.error = "stale"
    queue_job.progress = 0.5

    second_result = node.execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        prompt=_prompt_graph({
            "editor-1": _prompt_node("SonderEditor"),
            "save-1": _prompt_node("SonderSaveVideo", {"project": ["editor-1", 0], "mark_queue_complete": True}),
        }),
        unique_id="editor-1",
    )
    second_job_id = project._execution_context["queue_job_id"]

    assert first_result[5] == "queued prompt"
    assert second_result[5] == "queued prompt"
    assert first_job_id == "job-1"
    assert second_job_id == "job-1"
    assert queue_job.status == "running"
    assert queue_job.error == ""
    assert queue_job.progress == 0.0
    assert save_states == [
        [("job-1", "running", "", 0.0)],
        [("job-1", "running", "", 0.0)],
    ]


def test_save_video_marks_queue_job_completed(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48, video_lane_count=1)
    queue_job = timeline_state.GenerationJob(job_id="job-1", scene_id="scene-1", status="running")
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Queue Save Test",
        scenes=[scene],
        generation_queue=[queue_job],
    )
    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 4,
        "selection_end": 12,
        "pre_context_frames": 2,
        "post_context_frames": 1,
        "queue_job_id": "job-1",
        "take_fit_mode": "cover",
        "take_crop_position": "top",
    }

    save_calls = []

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: save_calls.append(project.generation_queue[0].status))
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    node = io_nodes.SonderSaveVideo()
    # selection=[4,12) plus pre=2 plus post=1 -> 11 source frames in the rendered tensor.
    frames = torch.zeros(11, 2, 2, 3, dtype=torch.float32)
    result = node.save_video(project, frames, filename_prefix="queued", fps=24.0, mode="Take", mark_queue_complete=True)

    assert save_calls == ["completed"]
    assert project.generation_queue[0].status == "completed"
    assert project.generation_queue[0].progress == 1.0
    assert project.generation_queue[0].completed_at
    assert project.generation_queue[0].result_asset_id
    assert len(project.assets) == 1
    assert len(scene.clips) == 1
    assert len(scene.audio_tracks) == 0
    assert scene.clips[0].timeline_start_frame == 4
    assert scene.clips[0].timeline_end_frame == 12
    assert scene.clips[0].fit_mode == "cover"
    assert scene.clips[0].crop_position == "top"
    assert result["result"][0].endswith(".mp4")


def test_save_video_repeated_within_one_prompt_places_one_take(tmp_path, monkeypatch):
    # A Save Video upstream of a lazy branch is re-executed under --cache-none; the
    # repeat must not write a second file, asset or take.
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")
    runs = _fresh_sdk_runs(io_nodes)

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)
    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48, video_lane_count=1)
    project = timeline_state.TimelineProject(project_dir=str(project_dir), name="Repeat Save", scenes=[scene])
    project._execution_context = {"scene_id": "scene-1", "scene_name": "Scene 1",
                                  "selection_start": 0, "selection_end": 8}
    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)
    prompt = _prompt_graph({"7": _prompt_node("SonderSaveVideo")})
    runs.open_release("44", "prompt-44", prompt)
    frames = torch.zeros(8, 2, 2, 3, dtype=torch.float32)

    first = io_nodes.SonderSaveVideo().save_video(
        project, frames, filename_prefix="once", mode="Take", prompt=prompt, unique_id="7")
    again = io_nodes.SonderSaveVideo().save_video(
        project, frames, filename_prefix="once", mode="Take", prompt=prompt, unique_id="7")

    # The repeat carries no "ui", so ComfyUI keeps the first preview instead of remounting it.
    assert again == {"result": first["result"]}
    assert len(project.assets) == 1
    assert len(scene.clips) == 1
    runs.reset_for_tests()


def test_save_video_take_placement_mode_controls_trimmed_vs_untrimmed(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48)
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Take Placement Test",
        scenes=[scene],
    )

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    node = io_nodes.SonderSaveVideo()

    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 10,
        "selection_end": 14,
        "actual_pre_context_frames": 2,
        "actual_post_context_frames": 1,
        "frame_count_padding": 2,
        "take_placement_mode": "trimmed",
    }
    node.save_video(project, torch.zeros(9, 2, 2, 3, dtype=torch.float32), filename_prefix="trimmed", fps=24.0, mode="Take")
    trimmed = scene.clips[-1]

    assert trimmed.timeline_start_frame == 10
    assert trimmed.timeline_end_frame == 14
    assert trimmed.source_in_frame == 2
    assert trimmed.source_out_frame == 6
    assert trimmed.source_origin_frame == 0
    assert trimmed.total_source_frames == 7
    assert trimmed.fit_mode == "pad_edge"
    assert trimmed.crop_position == "center"

    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 20,
        "selection_end": 24,
        "actual_pre_context_frames": 2,
        "actual_post_context_frames": 1,
        "frame_count_padding": 2,
        "take_placement_mode": "untrimmed",
        "take_fit_mode": "invalid",
        "take_crop_position": "invalid",
    }
    node.save_video(project, torch.zeros(10, 2, 2, 3, dtype=torch.float32), filename_prefix="untrimmed", fps=24.0, mode="Take")
    untrimmed = scene.clips[-1]

    assert untrimmed.timeline_start_frame == 18
    assert untrimmed.timeline_end_frame == 26
    assert untrimmed.source_in_frame == 0
    assert untrimmed.source_out_frame == 8
    assert untrimmed.source_origin_frame == 0
    assert untrimmed.total_source_frames == 8
    assert untrimmed.fit_mode == "pad_edge"
    assert untrimmed.crop_position == "center"


def test_save_video_untrimmed_take_audio_and_video_exclude_constraint_padding(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48)
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Untrimmed Padding Test",
        scenes=[scene],
    )
    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 8,
        "selection_end": 12,
        "actual_pre_context_frames": 1,
        "actual_post_context_frames": 1,
        "frame_count_padding": 3,
        "take_placement_mode": "untrimmed",
    }

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    node = io_nodes.SonderSaveVideo()
    frames = torch.zeros(9, 2, 2, 3, dtype=torch.float32)
    sample_rate = 48000
    audio = {
        "waveform": torch.zeros(1, 2, int(round((9 / 24.0) * sample_rate)), dtype=torch.float32),
        "sample_rate": sample_rate,
    }
    node.save_video(project, frames, filename_prefix="untrimmed_padding", fps=24.0, mode="Take", audio=audio)

    clip = scene.clips[-1]
    audio_track = scene.audio_tracks[-1]
    assert (clip.timeline_start_frame, clip.timeline_end_frame) == (7, 13)
    assert (clip.source_in_frame, clip.source_out_frame) == (0, 6)
    assert clip.total_source_frames == 6
    assert (audio_track.timeline_start_frame, audio_track.timeline_end_frame) == (7, 13)
    assert audio_track.source_in_frame == 0
    assert audio_track.total_source_frames == 6


def test_save_video_take_trimmed_with_mask_offsets(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48)
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Take Mask Offset Test",
        scenes=[scene],
    )

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    node = io_nodes.SonderSaveVideo()

    # actual_pre=2, actual_post=2, selection=[10,15), padding=2 -> total_frames=11
    # mask_pre=1, mask_post=1
    # Expected:
    #   source_in     = max(0, 2 - 1) = 1
    #   hidden_tail   = (2 - 1) + 2 = 3
    #   source_out    = 11 - 3 = 8
    #   timeline_start = 10 - 1 = 9
    #   timeline_end   = 15 + 1 = 16
    #   source_origin = 0
    #   total_source  = 11 - 2 = 9
    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 10,
        "selection_end": 15,
        "actual_pre_context_frames": 2,
        "actual_post_context_frames": 2,
        "mask_pre_offset": 1,
        "mask_post_offset": 1,
        "frame_count_padding": 2,
        "take_placement_mode": "trimmed",
    }
    node.save_video(project, torch.zeros(11, 2, 2, 3, dtype=torch.float32), filename_prefix="mask", fps=24.0, mode="Take")
    clip = scene.clips[-1]

    assert clip.timeline_start_frame == 9
    assert clip.timeline_end_frame == 16
    assert clip.source_in_frame == 1
    assert clip.source_out_frame == 8
    assert clip.source_origin_frame == 0
    assert clip.total_source_frames == 9


def test_save_video_take_trimmed_ignores_automatic_mask_snap(tmp_path, monkeypatch):
    # Mirrors the LTX 8n+1 snap from test_execute_snaps_mask_pre_offset_below_ltx_boundary:
    # the renderer floors mask_start from 38 -> 33 to include the straddling latent, so the
    # visible take retains the authored extension without the automatic five frames.
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=700)
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Take Snap Test",
        scenes=[scene],
    )

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 482,
        "selection_end": 601,
        "actual_pre_context_frames": 48,
        "actual_post_context_frames": 0,
        "mask_pre_offset": 10,
        "mask_post_offset": 0,
        "mask_start_frame": 33,
        "mask_end_frame": 169,
        "frame_count_padding": 2,
        "take_placement_mode": "trimmed",
    }
    node = io_nodes.SonderSaveVideo()
    node.save_video(project, torch.zeros(169, 2, 2, 3, dtype=torch.float32), filename_prefix="snap", fps=24.0, mode="Take")
    clip = scene.clips[-1]

    # Authored Mask Pre=10 extends selection start 482 to 472.
    assert clip.timeline_start_frame == 472
    # Available source is frame_count minus padding: 169-2 = 167; timeline 434+167=601.
    assert clip.timeline_end_frame == 601
    assert clip.source_in_frame == 38
    assert clip.source_out_frame == 167
    assert clip.total_source_frames == 167


def test_save_video_take_trimmed_pre_context_does_not_create_tail_ghost(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48)
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Take No Tail Ghost Test",
        scenes=[scene],
    )

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)

    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 10,
        "selection_end": 14,
        "actual_pre_context_frames": 2,
        "actual_post_context_frames": 0,
        "frame_count_padding": 0,
        "take_placement_mode": "trimmed",
    }

    node = io_nodes.SonderSaveVideo()
    node.save_video(project, torch.zeros(6, 2, 2, 3, dtype=torch.float32), filename_prefix="pre_only", fps=24.0, mode="Take")
    clip = scene.clips[-1]

    visible_duration = clip.timeline_end_frame - clip.timeline_start_frame
    left_trimmed = clip.source_in_frame - clip.source_origin_frame
    right_trimmed = clip.total_source_frames - visible_duration - left_trimmed

    assert clip.timeline_start_frame == 10
    assert clip.timeline_end_frame == 14
    assert clip.source_in_frame == 2
    assert clip.source_origin_frame == 0
    assert clip.total_source_frames == 6
    assert left_trimmed == 2
    assert right_trimmed == 0


def test_save_video_take_mode_creates_audio_track_when_audio_present(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True, exist_ok=True)
    (project_dir / "cache" / "thumbnails").mkdir(parents=True, exist_ok=True)

    scene = timeline_state.Scene(scene_id="scene-1", name="Scene 1", duration_frames=48, video_lane_count=1, audio_lane_count=1)
    scene.clips.append(timeline_state.ClipReference(
        source_path="media/existing.mp4",
        timeline_start_frame=0,
        timeline_end_frame=4,
        source_out_frame=4,
        total_source_frames=4,
        track_index=0,
    ))
    scene.audio_tracks.append(timeline_state.AudioTrack(
        source_path="media/existing.wav",
        timeline_start_frame=0,
        timeline_end_frame=4,
        total_source_frames=4,
        lane_index=0,
    ))
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        name="Take Audio Test",
        scenes=[scene],
    )
    project._execution_context = {
        "scene_id": "scene-1",
        "scene_name": "Scene 1",
        "selection_start": 8,
        "selection_end": 12,
        "pre_context_frames": 1,
        "post_context_frames": 1,
        "take_placement_linked": True,
        "take_placement_muted": True,
    }

    saved_audio_paths = []

    def fake_write_audio_wav(path, samples, sample_rate):
        from server.audio_pipeline import write_float_wav
        write_float_wav(path, samples, sample_rate)
        saved_audio_paths.append(path)

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes))
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)
    monkeypatch.setattr(io_nodes, "write_audio_wav", fake_write_audio_wav)

    node = io_nodes.SonderSaveVideo()
    frames = torch.zeros(5, 2, 2, 3, dtype=torch.float32)
    sample_rate = 44100
    audio = {
        "waveform": torch.zeros(1, 2, int(round((5 / 24.0) * sample_rate)), dtype=torch.float32),
        "sample_rate": sample_rate,
    }

    node.save_video(project, frames, filename_prefix="take_audio", fps=24.0, mode="Take", audio=audio)

    video_assets = [asset for asset in project.assets if asset.asset_type == "video"]
    audio_assets = [asset for asset in project.assets if asset.asset_type == "audio"]
    assert len(video_assets) == 1
    assert len(audio_assets) == 1
    assert video_assets[0].has_audio is True
    assert audio_assets[0].folder == "Takes/Scene 1"
    assert len(scene.clips) == 2
    assert len(scene.audio_tracks) == 2
    assert scene.clips[-1].track_index == 1
    assert scene.clips[-1].muted is True
    assert scene.audio_tracks[-1].lane_index == 1
    assert scene.audio_tracks[-1].muted is True
    assert scene.video_lane_count == 2
    assert len(scene.video_lane_configs) == 2
    assert scene.audio_lane_count == 2
    assert len(scene.audio_lane_configs) == 2
    assert scene.audio_tracks[-1].timeline_start_frame == 8
    assert scene.audio_tracks[-1].timeline_end_frame == 12
    assert scene.audio_tracks[-1].source_in_frame == 1
    assert scene.audio_tracks[-1].source_origin_frame == 0
    assert scene.audio_tracks[-1].total_source_frames == 5
    assert scene.linked_item_groups[-1]["items"] == [
        {"type": "clip", "id": scene.clips[-1].clip_id},
        {"type": "audio", "id": scene.audio_tracks[-1].track_id},
    ]
    assert len(saved_audio_paths) == 1  # Only supplied AUDIO is written; the encoder owns the sidecar.
    assert (project_dir / audio_assets[0].path).is_file()


def test_save_video_passes_audio_and_computed_timeout_to_encoder(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    thumbnail_service = importlib.import_module(f"{TEST_PACKAGE}.server.thumbnail_service")

    class DummyProject:
        def __init__(self):
            self.project_dir = str(tmp_path)
            self.assets = []

        def add_asset(self, asset):
            self.assets.append(asset)

    captured = []

    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes, captured))
    monkeypatch.setattr(io_nodes, "save_video_encode_timeout_seconds", lambda *args, **kwargs: 1234)
    monkeypatch.setattr(io_nodes, "save_project", lambda project: None)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    monkeypatch.setattr(thumbnail_service, "ensure_thumbnail", lambda *args, **kwargs: None)
    monkeypatch.setattr(io_nodes, "write_audio_wav", lambda *args, **kwargs: None)

    node = io_nodes.SonderSaveVideo()
    frames = torch.zeros(2, 2, 2, 3, dtype=torch.float32)
    audio = {
        "waveform": torch.zeros(1, 2, 64, dtype=torch.float32),
        "sample_rate": 44100,
    }

    node.save_video(DummyProject(), frames, filename_prefix="audio", fps=24.0, audio=audio)

    assert captured[-1]["timeout"] == 1234
    assert captured[-1]["audio_path"]
    assert captured[-1]["preset_id"] == "Compatible MP4"


def test_preview_routes_through_shared_encoder(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    captured = []
    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes, captured))
    monkeypatch.setattr(io_nodes, "save_video_encode_timeout_seconds", lambda *args, **kwargs: 1234)

    node = io_nodes.SonderPreviewVideo()
    frames = torch.zeros(2, 2, 2, 3, dtype=torch.float32)
    result = node.preview(frames, fps=24.0)

    # Preview now shares SonderSaveVideo's streaming encoder + computed timeout instead of
    # building a whole raw-video payload with a fixed 90s timeout.
    assert captured[-1]["timeout"] == 1234
    assert captured[-1]["preset_id"] == "Compatible MP4"
    assert not captured[-1]["audio_path"]

    descriptor = result["ui"]["sonder_video"][0]
    assert descriptor["type"] == "temp"
    assert descriptor["has_audio"] is False
    assert descriptor["filename"].endswith(".mp4")


def test_preview_muxes_audio_into_player(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    captured = []
    monkeypatch.setattr(io_nodes, "encode_video", _fake_encode_video_success(io_nodes, captured))
    monkeypatch.setattr(io_nodes, "write_audio_wav", lambda *args, **kwargs: None)

    node = io_nodes.SonderPreviewVideo()
    frames = torch.zeros(2, 2, 2, 3, dtype=torch.float32)
    audio = {"waveform": torch.zeros(1, 2, 64, dtype=torch.float32), "sample_rate": 44100}
    result = node.preview(frames, fps=24.0, audio=audio)

    assert captured[-1]["audio_path"]
    assert result["ui"]["sonder_video"][0]["has_audio"] is True


def test_render_scene_frames_ignores_legacy_monolithic_cache(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)

    cache_dir = tmp_path / "cache" / "renders"
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Legacy monolithic cache files remain visible to retention but are never
    # accepted by the block renderer.
    cache_path = cache_dir / "scene-1_hash_cm2.pt"
    cache_path.write_bytes(b"corrupt")

    class DummyScene:
        scene_id = "scene-1"
        width = 0
        height = 0
        video_lane_configs = []
        clips = []

    project = types.SimpleNamespace(project_dir=str(tmp_path), resolution=(8, 6))
    removed = []

    def fail_load(*args, **kwargs):
        raise AssertionError("legacy monolithic cache must not be loaded")

    monkeypatch.setattr(editor_node.torch, "load", fail_load)
    monkeypatch.setattr(editor_node.os, "remove", lambda path: removed.append(path))

    node = editor_node.SonderEditor()
    result = node._render_scene_frames(project, DummyScene(), 0, 4)

    assert str(cache_path) not in removed
    assert cache_path.exists()
    assert tuple(result.shape) == (4, 6, 8, 3)


def test_render_scene_frames_can_disable_cache_writes(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    cv2 = importlib.import_module("cv2")
    np = importlib.import_module("numpy")

    project_dir = tmp_path / "project"
    (project_dir / "media").mkdir(parents=True)
    (project_dir / "media" / "clip.mp4").write_bytes(b"clip")
    project = timeline_state.TimelineProject(project_dir=str(project_dir), resolution=(1, 1))
    scene = timeline_state.Scene(scene_id="scene-1", duration_frames=2)
    scene.video_lane_configs = [timeline_state.LaneConfig()]
    scene.clips = [
        timeline_state.ClipReference(
            source_path=os.path.join("media", "clip.mp4"),
            timeline_start_frame=0,
            timeline_end_frame=2,
        )
    ]

    class FakeCapture:
        def __init__(self, _path):
            pass

        def isOpened(self):
            return True

        def set(self, prop, value):
            pass

        def read(self):
            return True, np.full((1, 1, 3), 255, dtype=np.uint8)

        def release(self):
            pass

    monkeypatch.setattr(editor_node.cv2, "VideoCapture", FakeCapture)

    result = editor_node.SonderEditor()._render_scene_frames(project, scene, 0, 2, use_cache=False)

    assert tuple(result.shape) == (2, 1, 1, 3)
    assert not (project_dir / "cache" / "renders").exists()


def test_load_scene_audio_caps_track_to_timeline_trim(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    media_dir = tmp_path / "media"
    media_dir.mkdir()
    audio_path = media_dir / "audio.wav"
    audio_path.write_bytes(b"audio")

    sample_rate = 44100
    fps = 44100.0
    # 0.1 s: without mutagen the probe falls back to ffmpeg, whose centisecond
    # duration reads a sub-10 ms file as zero and refuses it.
    waveform = (torch.arange(4410, dtype=torch.float32) / 10000.0).unsqueeze(0)
    stereo_samples = editor_node.np.vstack([waveform.numpy(), waveform.numpy()])

    from scipy.io import wavfile
    wavfile.write(audio_path, sample_rate, stereo_samples.T)

    track = types.SimpleNamespace(
        muted=False,
        lane_index=0,
        timeline_start_frame=10,
        timeline_end_frame=20,
        source_path=os.path.join("media", "audio.wav"),
        source_in_frame=50,
        volume=1.0,
    )
    scene = types.SimpleNamespace(
        fps=fps,
        audio_tracks=[track],
        audio_lane_configs=[],
    )
    project = types.SimpleNamespace(
        fps=fps,
        project_dir=str(tmp_path),
    )

    node = editor_node.SonderEditor()
    audio = node._load_scene_audio(project, scene, 0, 40)

    mixed = audio["waveform"][0, 0]
    assert mixed.shape[-1] == 40
    assert torch.allclose(mixed[:10], torch.zeros(10))
    assert torch.allclose(mixed[10:20], waveform[0, 50:60])
    assert torch.allclose(mixed[20:], torch.zeros(20))



def test_load_scene_audio_omits_missing_source_and_returns_silence(tmp_path, monkeypatch):
    editor = _import_editor_node(tmp_path, monkeypatch)
    state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    project = state.TimelineProject(project_dir=str(tmp_path), fps=24)
    scene = state.Scene(audio_tracks=[state.AudioTrack(source_path="missing.wav",timeline_end_frame=12)])
    result = editor.SonderEditor()._load_scene_audio(project,scene,0,12)
    assert result["sample_rate"] == 48000
    assert tuple(result["waveform"].shape) == (1,2,24000)
    assert result["waveform"].count_nonzero() == 0



def test_load_scene_audio_refuses_corrupt_audible_source(tmp_path, monkeypatch):
    editor = _import_editor_node(tmp_path, monkeypatch)
    state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    (tmp_path / "bad.wav").write_bytes(b"bad")
    project = state.TimelineProject(project_dir=str(tmp_path),fps=24)
    scene = state.Scene(audio_tracks=[state.AudioTrack(source_path="bad.wav",timeline_end_frame=24)])
    with pytest.raises(RuntimeError, match="Could not probe usable audio"):
        editor.SonderEditor()._load_scene_audio(project,scene,0,24)



def test_execute_applies_guide_driver_collision_manifest(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    torch = pytest.importorskip("torch")

    project_dir = tmp_path / "project"
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "guide.png").write_bytes(b"guide")
    (media_dir / "driver.mp4").write_bytes(b"driver")
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        fps=24.0,
        resolution=(8, 8),
        template_id="ltx",
        frame_constraint={"step": 8, "offset": 1},
    )
    project.assets = [
        timeline_state.Asset(asset_id="guide-asset", asset_type="image", path="media/guide.png"),
        timeline_state.Asset(asset_id="driver-asset", asset_type="video", path="media/driver.mp4"),
    ]
    scene = timeline_state.Scene(scene_id="scene", duration_frames=121)
    scene.guide_frames = [
        timeline_state.GuideFrame(guide_id="guide-1", frame_index=0, asset_id="guide-asset")
    ]
    scene.clips = [
        timeline_state.ClipReference(
            clip_id="driver-1",
            source_path="media/driver.mp4",
            timeline_start_frame=0,
            timeline_end_frame=121,
            role="motion_driver",
            track_index=0,
        )
    ]
    project.scenes = [scene]
    monkeypatch.setattr(editor_node, "load_project", lambda _path: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, active_scene, start, end, **kwargs: torch.zeros(end - start, 8, 8, 3),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, active_scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_guide_image",
        lambda self, *args, **kwargs: torch.zeros(8, 8, 3),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=8,
        height=8,
        scene_id="scene",
        selection_start=0,
        selection_end=121,
        render_queue_active=False,
    )

    assert result[3] == "2"
    manifest = result[0]._execution_context["guide_injection"]
    assert manifest["entries"][0]["original_local_idx"] == 0
    assert manifest["entries"][0]["effective_local_idx"] == 2
    assert manifest["predicted_unresolved"] is False


def test_collision_manifest_counts_the_driver_padding_tail(tmp_path, monkeypatch):
    # LTX: 10 real frames round up to 17. The Driver from frame 2 reaches the window's
    # end, so the Bridge holds its last frame over the 7-frame tail and the collision
    # model counts that tail: coordinate 9 is the Driver's, and the guide there moves.
    # tests/test_guide_collision_routes.py pins the same outcome for the enqueue prediction.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    timeline_state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    torch = pytest.importorskip("torch")

    project_dir = tmp_path / "project"
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "guide.png").write_bytes(b"guide")
    (media_dir / "driver.mp4").write_bytes(b"driver")
    project = timeline_state.TimelineProject(
        project_dir=str(project_dir),
        fps=24.0,
        resolution=(8, 8),
        template_id="ltx",
        frame_constraint={"step": 8, "offset": 1},
    )
    project.assets = [
        timeline_state.Asset(asset_id="guide-asset", asset_type="image", path="media/guide.png"),
        timeline_state.Asset(asset_id="driver-asset", asset_type="video", path="media/driver.mp4"),
    ]
    scene = timeline_state.Scene(scene_id="scene", duration_frames=10)
    scene.guide_frames = [
        timeline_state.GuideFrame(guide_id="guide-1", frame_index=9, asset_id="guide-asset")
    ]
    scene.clips = [
        timeline_state.ClipReference(
            clip_id="driver-1",
            source_path="media/driver.mp4",
            timeline_start_frame=2,
            timeline_end_frame=10,
            role="motion_driver",
            track_index=0,
        )
    ]
    project.scenes = [scene]
    monkeypatch.setattr(editor_node, "load_project", lambda _path: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, active_scene, start, end, **kwargs: torch.zeros(end - start, 8, 8, 3),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, active_scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0),
    )
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_guide_image",
        lambda self, *args, **kwargs: torch.zeros(8, 8, 3),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=8,
        height=8,
        scene_id="scene",
        selection_start=0,
        selection_end=10,
        render_queue_active=False,
    )

    manifest = result[0]._execution_context["guide_injection"]
    assert manifest["frame_count"] == 17
    assert manifest["driver_coords"][0]["pixel_len"] == 15
    assert manifest["driver_coords"][0]["coords"] == [1, 9]
    assert manifest["entries"][0]["original_local_idx"] == 9
    assert manifest["entries"][0]["effective_local_idx"] == 10


# --- Grid padding fill (frame_count_padding) ---
# A SonderMasksBridge Freeze collapses a channel's mask, so the fabricated pad is
# KEPT rather than regenerated. These lock the remedy - an in-distribution fill on
# both channels. They cannot reach the failure condition itself (Freeze + padding +
# a real sampler); that is a manual test.


def _ramp_audio(torch, samples, *, channels=2, batch=1, sample_rate=44100):
    """Non-zero, strictly varying waveform - a level check alone cannot tell a
    mirror from a DC hold, so the tests assert sample identity against this."""
    ramp = torch.arange(1, samples + 1, dtype=torch.float32) / float(max(1, samples))
    return {
        "waveform": ramp.reshape(1, 1, samples).repeat(batch, channels, 1),
        "sample_rate": sample_rate,
    }


def test_pad_audio_tail_mirrors_instead_of_appending_silence(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    audio = _ramp_audio(torch, 1000, sample_rate=1000)
    padded = editor_node.SonderEditor._pad_audio_to_frame_count(audio, 1100, 1000.0)

    waveform = padded["waveform"]
    assert tuple(waveform.shape) == (1, 2, 1100)
    original = audio["waveform"][0, 0]
    tail = waveform[0, 0, 1000:]

    assert float(tail.abs().max()) > 0.0
    # Reflect excludes the boundary sample: the fill starts at x[N-2], not x[N-1].
    expected = torch.stack([original[998 - k] for k in range(100)])
    assert torch.equal(tail, expected)

    def rms(chunk):
        return float((chunk.double() ** 2).mean().sqrt())

    assert rms(tail) == pytest.approx(rms(waveform[0, 0, 900:1000]), rel=0.05)


def test_pad_audio_mirror_tiles_when_padding_exceeds_signal_length(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    # The real reachable case: MiniMax H3 (step 17, offset 5) rounds a 6-frame source
    # up to 22, so 16 pad frames stand against 6 real ones. This is why the fill is a
    # hand-rolled gather - F.pad(mode="reflect") raises once pad >= current.
    audio = _ramp_audio(torch, 6, channels=1, sample_rate=6)
    padded = editor_node.SonderEditor._pad_audio_to_frame_count(audio, 22, 6.0)

    got = padded["waveform"][0, 0]
    assert tuple(padded["waveform"].shape) == (1, 1, 22)
    original = audio["waveform"][0, 0]
    assert set(got.tolist()) <= set(original.tolist())
    # Triangle wave carried past a full period (10 samples), never out of range.
    order = [0, 1, 2, 3, 4, 5, 4, 3, 2, 1, 0, 1, 2, 3, 4, 5, 4, 3, 2, 1, 0, 1]
    assert torch.equal(got, torch.stack([original[i] for i in order]))


def test_pad_audio_single_sample_signal_pads_with_zeros_not_dc(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    audio = {"waveform": torch.full((1, 2, 1), 0.75), "sample_rate": 10}
    padded = editor_node.SonderEditor._pad_audio_to_frame_count(audio, 6, 10.0)

    tail = padded["waveform"][0, 0, 1:]
    assert tuple(padded["waveform"].shape) == (1, 2, 6)
    assert torch.equal(tail, torch.zeros(5))
    # A constant hold would be DC, which is the other out-of-distribution fill.
    assert not bool((tail == 0.75).any())


def test_pad_audio_zero_length_signal_pads_to_target(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    audio = {"waveform": torch.zeros(1, 2, 0), "sample_rate": 10}
    padded = editor_node.SonderEditor._pad_audio_to_frame_count(audio, 4, 10.0)

    assert tuple(padded["waveform"].shape) == (1, 2, 4)
    assert float(padded["waveform"].abs().max()) == 0.0


def test_pad_audio_preserves_batch_channels_and_silence(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    # Mirroring silence yields silence: a timeline with no audio under the window
    # must not gain invented sound.
    silent = {"waveform": torch.zeros(1, 2, 100, dtype=torch.float32), "sample_rate": 100}
    padded_silent = editor_node.SonderEditor._pad_audio_to_frame_count(silent, 150, 100.0)
    assert tuple(padded_silent["waveform"].shape) == (1, 2, 150)
    assert float(padded_silent["waveform"].abs().max()) == 0.0

    left = torch.arange(1, 11, dtype=torch.float32)
    right = torch.arange(101, 111, dtype=torch.float32)
    stacked = torch.stack([left, right]).reshape(1, 2, 10)
    padded = editor_node.SonderEditor._pad_audio_to_frame_count(
        {"waveform": stacked, "sample_rate": 10}, 14, 10.0)

    result = padded["waveform"]
    assert tuple(result.shape) == (1, 2, 14)
    assert result.dtype is torch.float32
    # Each channel mirrors its own tail; index_select touches only the last axis.
    assert torch.equal(result[0, 0, 10:], torch.tensor([9.0, 8.0, 7.0, 6.0]))
    assert torch.equal(result[0, 1, 10:], torch.tensor([109.0, 108.0, 107.0, 106.0]))


def test_pad_audio_early_returns_leave_input_unchanged(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    ok = _ramp_audio(torch, 50, sample_rate=10)
    cases = [
        (["not-a-dict"], 100, 10.0),
        ({"waveform": None, "sample_rate": 10}, 100, 10.0),
        ({"waveform": torch.tensor(1.0), "sample_rate": 10}, 100, 10.0),
        (ok, 100, 0.0),
        (ok, 100, -24.0),
        ({"waveform": ok["waveform"], "sample_rate": 0}, 100, 10.0),
        (ok, 1, 10.0),
    ]
    for audio, target, fps in cases:
        assert editor_node.SonderEditor._pad_audio_to_frame_count(audio, target, fps) is audio


def test_pad_audio_never_raises_across_degenerate_shapes(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    for ndim in (1, 2, 3):
        for samples in (0, 1, 2, 3):
            for target in (1, 5, 50):
                shape = [1] * (ndim - 1) + [samples]
                audio = {"waveform": torch.zeros(*shape), "sample_rate": 10}
                padded = editor_node.SonderEditor._pad_audio_to_frame_count(audio, target, 10.0)
                assert isinstance(padded, dict)
                # Exact length, not just ">= samples": a function that returned its input
                # unchanged would satisfy the weaker bound and this sweep would never fail.
                # sample_rate == fps here, so target_samples == target.
                assert int(padded["waveform"].shape[-1]) == max(samples, target)


def test_execute_padded_audio_tail_is_not_fabricated_silence(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    project = _FrameConstraintProject(
        tmp_path,
        template_id="ltx-2.3",
        frame_constraint={"step": 8, "offset": 1, "min": 1},
    )
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_render_scene_frames",
        lambda self, proj, scene, start, end, use_cache=False, **_kwargs:
            torch.ones(end - start, 4, 4, 3, dtype=torch.float32),
    )
    # `_load_scene_audio` floors where the padder ceils, so a full-length real return is
    # still short of the target - if it were not, the padder would no-op and this would
    # pass vacuously. The length assertion below is what keeps that honest.
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs:
            _ramp_audio(torch, int(((end - start) / 24.0) * 44100)),
    )

    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=482,
        selection_end=601,
        pre_context_frames=48,
        post_context_frames=0,
    )

    assert project._execution_context["frame_count_padding"] == 1
    audio = result[10]
    waveform = audio["waveform"][0, 0]
    source_samples = int((168 / 24.0) * 44100)
    assert int(waveform.shape[-1]) > source_samples

    tail = waveform[source_samples:]

    def rms(chunk):
        return float((chunk.double() ** 2).mean().sqrt())

    assert float(tail.abs().max()) > 0.0
    # The defect measured the pad 340x quieter than the audio before it.
    assert rms(tail) == pytest.approx(
        rms(waveform[source_samples - tail.numel():source_samples]), rel=0.05)


def test_pad_image_batch_tail_repeats_last_real_frame(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")

    # Parity lock for the video channel: it is already in-distribution because it holds
    # real content at full level. A "simplification" to torch.zeros would be the pixel
    # equivalent of the silence defect.
    frames = torch.stack([torch.full((2, 2, 3), float(i)) for i in range(1, 5)])
    padded = editor_node.SonderEditor._pad_image_batch_to_frame_count(frames, 7)

    assert tuple(padded.shape) == (7, 2, 2, 3)
    assert torch.equal(padded[:4], frames)
    for i in range(4, 7):
        assert torch.equal(padded[i], frames[-1])
        assert float(padded[i].abs().max()) > 0.0

    # Documented asymmetry: at zero frames video returns short rather than emitting
    # black, where audio returns zeros at full length. Do not "fix" this into parity.
    empty = torch.zeros(0, 2, 2, 3)
    short = editor_node.SonderEditor._pad_image_batch_to_frame_count(empty, 5)
    assert tuple(short.shape) == (0, 2, 2, 3)


H3 = {"step": 17, "offset": 5, "min": 1}
LTX = {"step": 8, "offset": 1, "min": 1}


@pytest.mark.parametrize(
    ("constraint", "scene", "selection", "pre", "post", "mask_post", "frame_count", "mask_end"),
    [
        # Aligned H3: post-context grew to the grid, so ceil-snapping the real end lands
        # where the old "+ padding" term did. Values unchanged by the fix.
        (H3, 601, (300, 400), 34, 34, 0, 175, 141),
        (H3, 601, (300, 400), 34, 34, 17, 175, 158),
        (H3, 601, (300, 400), 34, 34, 34, 175, 175),
        # The scene end cuts post-context to 20 and padding grows to 16. The old term
        # pushed the mask to 158 / 175 / 175, regenerating real post frames past Mask Post.
        (H3, 420, (300, 400), 34, 34, 0, 175, 141),
        (H3, 420, (300, 400), 34, 34, 17, 175, 158),
        (H3, 420, (300, 400), 34, 34, 20, 175, 175),
        # LTX, post cut to 5 at the scene end (padding 7): the old term reached 121.
        (LTX, 205, (100, 200), 8, 5, 0, 121, 113),
        (LTX, 205, (100, 200), 8, 5, 5, 121, 121),
        # A `min` constraint pads past one grid step (28 real -> 41).
        ({"step": 8, "offset": 1, "min": 41}, 601, (100, 120), 0, 7, 0, 41, 25),
        ({"step": 8, "offset": 1, "min": 41}, 601, (100, 120), 0, 7, 8, 41, 41),
    ],
)
def test_mask_reaches_the_padding_only_when_mask_post_covers_the_post_context(
    tmp_path, monkeypatch, constraint, scene, selection, pre, post, mask_post, frame_count, mask_end,
):
    # The pad sits at the tensor tail AFTER post-context ([pre | gen | post | pad]), so a
    # contiguous mask covers it only when it already reaches the last real frame. Before
    # the fix, mask_end added frame_count_padding before post-context: harmless where
    # post-context is on the grid, but wherever the scene end cut it short the mask ran
    # past Mask Post into frames the user asked to keep (sonder_editor_bugs.md, "Grid
    # padding lands outside the generation mask whenever post-context is present").
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    project = _FrameConstraintProject(tmp_path, template_id="test", frame_constraint=constraint)
    project._scene.duration_frames = scene
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    _patch_render_and_audio(editor_node, monkeypatch)
    result = editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=768,
        height=512,
        scene_id="scene-1",
        selection_start=selection[0],
        selection_end=selection[1],
        pre_context_frames=pre,
        post_context_frames=post,
        mask_post_offset=mask_post,
    )

    ctx = project._execution_context
    assert ctx["frame_count"] == frame_count
    assert ctx["frame_count_padding"] > 0
    assert ctx["mask_end_frame"] == mask_end
    assert result[12] == pytest.approx(mask_end / 24.0)
    # Covering the post-context always reaches the pad. The converse does not hold in
    # general: a grid-snapped end can reach the last real frame with Mask Post short of it.
    if ctx["mask_post_offset"] >= ctx["actual_post_context_frames"]:
        assert mask_end == frame_count


@pytest.mark.parametrize("preset", ["Compatible MP4", "Editing Master MP4"])
def test_save_video_real_audio_sidecar_shares_verified_gain(tmp_path, monkeypatch, preset):
    io = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    import numpy as np
    from scipy.io import wavfile
    state = importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state")
    scene = state.Scene(scene_id="audio-qa", duration_frames=12)
    project = state.TimelineProject(project_dir=str(tmp_path), name="Audio QA", scenes=[scene])
    (tmp_path / "media").mkdir(exist_ok=True)
    project._execution_context = {"scene_id": scene.scene_id, "selection_start": 0,
                                  "selection_end": 12, "pre_context_frames": 0, "post_context_frames": 0}
    monkeypatch.setattr(io, "_save_generated_project", lambda *a, **k: None)
    original = (1.3 * torch.sin(torch.arange(9600) * (2 * np.pi * 400 / 96000))).repeat(1, 2, 1)
    supplied = {"waveform": original.clone(), "sample_rate": 96000}
    result = io.SonderSaveVideo().save_video(project, torch.zeros(12, 32, 32, 3),
                                            filename_prefix="audio_qa", fps=24, mode="Take",
                                            audio=supplied, save_preset=preset)
    video = next(a for a in project.assets if a.asset_type == "video")
    sidecar = next(a for a in project.assets if a.asset_type == "audio")
    processing = video.generation_params["audio_processing"]
    rate, samples = wavfile.read(tmp_path / sidecar.path)
    assert rate == sidecar.sample_rate == 96000
    assert samples.shape == (48000, 2)
    np.testing.assert_allclose(samples[:9600].T, original.numpy()[0] * processing["gain"], atol=1e-7)
    assert not np.any(samples[9600:])
    assert torch.equal(supplied["waveform"], original)
    assert result["ui"]["sonder_video"][0]["warnings"] == processing["warnings"]


def test_editor_idle_audio_uses_empty_scene_rate(tmp_path, monkeypatch):
    editor = _import_editor_node(tmp_path, monkeypatch)
    assert editor._make_silent_audio(1)['sample_rate'] == 48000
    assert editor.SonderEditor._minimal_audio_output()['sample_rate'] == 48000


@pytest.mark.parametrize('surface', ['save', 'preview'])
@pytest.mark.parametrize('fault', ['nan', 'empty', 'verification'])
def test_unpreparable_supplied_audio_preserves_video_with_alert(tmp_path, monkeypatch, surface, fault):
    io = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module('torch')
    state = importlib.import_module(f'{TEST_PACKAGE}.server.timeline_state')
    audio_module = importlib.import_module(f'{TEST_PACKAGE}.server.audio_pipeline')
    media = importlib.import_module(f'{TEST_PACKAGE}.server.media_helpers')
    scene = state.Scene(scene_id='qa', duration_frames=4)
    project = state.TimelineProject(project_dir=str(tmp_path), name='Fallback QA', scenes=[scene])
    (tmp_path / 'media').mkdir(exist_ok=True)
    project._execution_context = {'scene_id': 'qa', 'selection_start': 0, 'selection_end': 4}
    monkeypatch.setattr(io, '_save_generated_project', lambda *a, **k: None)
    samples = torch.full((1, 2, 0 if fault == 'empty' else 4800), .1)
    if fault == 'nan':
        samples[0, 0, 12] = float('nan')
    if fault == 'verification':
        original = audio_module.measure_peaks
        def failed_verification(path, **kwargs):
            result = original(path, **kwargs)
            if os.path.basename(path) == 'decoded.wav':
                result['peak'] = 1.2
            return result
        monkeypatch.setattr(audio_module, 'measure_peaks', failed_verification)
    audio = {'waveform': samples.clone(), 'sample_rate': 48000}
    frames = torch.zeros(4, 32, 32, 3)
    if surface == 'save':
        result = io.SonderSaveVideo().save_video(project, frames, filename_prefix='recover', fps=24,
                                                mode='Take', audio=audio)
        path = Path(result['result'][0])
        assert len(project.assets) == 1 and not project.assets[0].has_audio
        assert len(scene.clips) == 1 and not scene.audio_tracks and not scene.linked_item_groups
    else:
        result = io.SonderPreviewVideo().preview(frames, fps=24, audio=audio)
        path = tmp_path / 'temp' / result['ui']['sonder_video'][0]['filename']
    descriptor = result['ui']['sonder_video'][0]
    assert descriptor['has_audio'] is False
    assert len(descriptor['alerts']) == 1 and path.name in descriptor['alerts'][0]
    assert 'without audio' in descriptor['alerts'][0]
    assert descriptor['warnings'] == [] and descriptor['audio_processing'] == {}
    assert 'Audio:' not in media._ffmpeg_input_text(path)
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        assert cap.get(cv2.CAP_PROP_FRAME_COUNT) == 4
    finally:
        cap.release()
    torch.testing.assert_close(audio['waveform'], samples, equal_nan=True)
    assert not list((tmp_path / 'temp').glob('_tmp_*'))
    assert not list((tmp_path / 'temp').glob('sonder_audio_delivery_*'))


@pytest.mark.parametrize('fault', ['copy', 'placement'])
def test_save_audio_sidecar_failure_keeps_delivered_audio_and_warns(tmp_path, monkeypatch, fault):
    io = _import_io_nodes(tmp_path, monkeypatch)
    torch = importlib.import_module('torch')
    state = importlib.import_module(f'{TEST_PACKAGE}.server.timeline_state')
    audio_module = importlib.import_module(f'{TEST_PACKAGE}.server.audio_pipeline')
    thumbs = importlib.import_module(f'{TEST_PACKAGE}.server.thumbnail_service')
    scene = state.Scene(scene_id='qa', duration_frames=4)
    project = state.TimelineProject(project_dir=str(tmp_path), name='Sidecar QA', scenes=[scene])
    (tmp_path / 'media').mkdir(exist_ok=True)
    project._execution_context = {'scene_id': 'qa', 'selection_start': 0, 'selection_end': 4}
    monkeypatch.setattr(io, '_save_generated_project', lambda *a, **k: None)
    if fault == 'copy':
        def fail_copy(src, target, **kwargs):
            Path(target).write_bytes(b'partial')
            raise OSError('test sidecar disk failure')
        monkeypatch.setattr(audio_module, 'copy_audio_file', fail_copy)
    else:
        def fail_audio_thumb(kind, *args, **kwargs):
            if kind == 'audio':
                raise OSError('test placement failure')
        monkeypatch.setattr(thumbs, 'ensure_thumbnail', fail_audio_thumb)
    result = io.SonderSaveVideo().save_video(project, torch.zeros(4, 32, 32, 3), fps=24, mode='Take',
        audio={'waveform': torch.full((1, 2, 4800), .1), 'sample_rate': 48000})
    descriptor = result['ui']['sonder_video'][0]
    assert descriptor['has_audio'] and descriptor['alerts']
    assert len(project.assets) == 1 and project.assets[0].has_audio
    assert len(scene.clips) == 1 and not scene.audio_tracks and not scene.linked_item_groups
    assert not list((tmp_path / 'media').glob('*_audio.wav'))


# ---------------------------------------------------------------------------
# The third transport, and the only one that is permanent: a claimed queue job's
# failure is written into `project.json` and served back by GET /project/{id}/queue.
# `str(e)` there means an absolute server path is saved into the user's project file,
# where no later redaction can reach it.
# ---------------------------------------------------------------------------

STORAGE_SENTINEL_PATH = r"C:\__SECRET_ABSOLUTE_PATH__\state\ab.json"


def test_queue_job_failure_never_writes_a_server_path_into_the_project(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    from server.project_manager import create_project, load_project
    from server.timeline_state import GenerationJob, Scene

    # Take the class and the copy from the node's own module, not from `server.*`.
    # `_import_editor_node` loads the pack under an alias package, so
    # `<alias>.server.project_storage.ProjectStorageError` is a different class object
    # from `server.project_storage.ProjectStorageError` and an `isinstance` check in the
    # node would never match a class raised from the other. ComfyUI imports the pack
    # once, so that split exists only in this harness — raising the node's own class is
    # what reproduces production, and importing from `server.*` here would fail the test
    # for a reason that cannot happen in the product.
    ProjectStorageError = editor_node.ProjectStorageError
    PROJECT_STORAGE_UNREADABLE_MESSAGE = editor_node.PROJECT_STORAGE_UNREADABLE_MESSAGE

    base = tmp_path / "projects"
    base.mkdir()
    created = create_project("Queue failure", 24.0, 64, 64, "free", str(base))
    project = load_project(created.project_dir)
    scene = Scene(scene_id="scene-1", name="Scene", duration_frames=8)
    project.add_scene(scene)
    job = GenerationJob(job_id="job-1", scene_id="scene-1", status="running",
                        selection_start=0, selection_end=4)
    project.generation_queue = [job]
    from server.project_manager import save_project as real_save
    real_save(project, notify=False)

    loaded = load_project(created.project_dir)
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: loaded)
    monkeypatch.setattr(editor_node, "_resolve_project_choice_dir",
                        lambda _base, _choice: created.project_dir)
    monkeypatch.setattr(editor_node.SonderEditor, "_execution_reaches_terminal_save",
                        lambda self, prompt, unique_id, scope=None: True)
    monkeypatch.setattr(editor_node.SonderEditor, "_consume_queue_job",
                        lambda self, proj: (proj, proj.generation_queue[0]))

    def unreadable_storage(*_args, **_kwargs):
        raise ProjectStorageError(
            f"provenance_ab: missing or unreadable component: {STORAGE_SENTINEL_PATH}")

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", unreadable_storage)

    with pytest.raises(ProjectStorageError):
        editor_node.SonderEditor().execute(
            project="Queue failure", project_name="Queue failure", fps=24.0,
            width=64, height=64, scene_id="scene-1",
            selection_start=0, selection_end=4)

    # Assert on the decoded value, not the raw file text: `json.dumps` escapes the
    # backslashes in a Windows path, so a substring check against the document would
    # pass today while the path is sitting in it.
    saved_job = load_project(created.project_dir).generation_queue[0]
    assert saved_job.status == "failed"
    assert saved_job.error == PROJECT_STORAGE_UNREADABLE_MESSAGE
    assert STORAGE_SENTINEL_PATH not in saved_job.error
    assert "__SECRET_ABSOLUTE_PATH__" not in (
        Path(created.project_dir) / "project.json").read_text(encoding="utf-8")


# --- Run release, claim leases and SDK run tokens (SDK v2 Phase 2a) ---------------


def _fresh_sdk_runs(module):
    module.sdk_runs.reset_for_tests()
    return module.sdk_runs


def test_claim_is_leased_before_its_save(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    runs.open_release("12", "prompt-12", prompt)

    job = types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)
    project = types.SimpleNamespace(project_dir="dir-a", modified_at="v1", generation_queue=[job])
    leases_at_save = []

    def fake_save(proj, **_kwargs):
        with runs._LOCK:
            leases_at_save.append([dict(lease) for lease in runs._RELEASES["12"]["leases"]])

    monkeypatch.setattr(editor_node, "save_project", fake_save)
    node = editor_node.SonderEditor()
    node._run_lease_key = "12"
    node._consume_queue_job(project)

    assert leases_at_save == [[{"project_dir": "dir-a", "job_id": "job-a"}]]
    runs.reset_for_tests()


@pytest.mark.parametrize("live_jobs, leased", [
    # The read job is still pending on live: the retry leases it once.
    (("job-b", "job-a"), ["job-a"]),
    # It was deleted on live: skipped. job-b was staged after the read, so this run
    # never claims it (Run cutoff Phase 2: candidates are the jobs the Editor read).
    (("job-b",), []),
])
def test_claim_retry_re_leases_instead_of_adding(tmp_path, monkeypatch, live_jobs, leased):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    runs.open_release("13", "prompt-13")
    first = types.SimpleNamespace(project_dir="dir-a", modified_at="v1",
                                  generation_queue=[types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)])
    retry = types.SimpleNamespace(project_dir="dir-a", modified_at="v2",
                                  generation_queue=[types.SimpleNamespace(job_id=job_id, status="pending", error="", progress=0.0)
                                                    for job_id in live_jobs])
    saves = {"n": 0}

    def fake_save(proj, **kwargs):
        saves["n"] += 1
        if saves["n"] == 1:
            raise editor_node.ProjectVersionConflict(
                project_dir="dir-a", expected_modified_at="v1", actual_modified_at="v2")

    monkeypatch.setattr(editor_node, "save_project", fake_save)
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: retry)
    node = editor_node.SonderEditor()
    node._run_lease_key = "13"
    _project, claimed = node._consume_queue_job(first)

    assert (claimed.job_id if claimed else None) == (leased[0] if leased else None)
    assert runs.close_release("13")["leases"] == [{"project_dir": "dir-a", "job_id": job_id} for job_id in leased]


def test_bind_run_notes_the_project_for_a_trusted_prompt_only(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    project = types.SimpleNamespace(project_id="proj-id", project_dir=str(tmp_path / "My Folder"))
    trusted = _prompt_graph({"1": _prompt_node("SonderEditor")})
    untrusted = _prompt_graph({"1": _prompt_node("SonderEditor")})
    runs.open_release("21", "prompt-21", trusted)
    node = editor_node.SonderEditor()

    assert node._bind_run(project, trusted, "1") == ("21", "")
    assert node._bind_run(project, untrusted, "1") == ("", "")
    record = runs.close_release("21")
    assert record["projects"] == {str(tmp_path / "My Folder"): ["My Folder", "proj-id"]}


def test_bind_run_refuses_an_unknown_used_or_foreign_token(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    project = types.SimpleNamespace(project_id="proj-id", project_dir=str(tmp_path / "proj"))
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    prompt["1"]["_meta"] = {"title": "Sonder Editor", "sonder_run": "tok-1"}
    node = editor_node.SonderEditor()

    with pytest.raises(RuntimeError, match="no longer known: its prompt was queued again"):
        node._bind_run(project, prompt, "1")

    runs.register_token("tok-1", ["someone-else"])
    with pytest.raises(RuntimeError, match="belongs to another project"):
        node._bind_run(project, prompt, "1")

    runs.register_token("tok-1", ["proj-id"])
    assert node._bind_run(project, prompt, "1") == ("", "tok-1")
    # Only a re-queued prompt reaches a used token: a repeat within one prompt
    # returns the first result before binding (run_once_per_prompt).
    with pytest.raises(RuntimeError, match="already ran. Queuing its prompt again"):
        node._bind_run(project, prompt, "1")
    runs.reset_for_tests()


def test_execute_repeated_within_one_prompt_reuses_its_first_result(tmp_path, monkeypatch):
    # ComfyUI re-executes a finished Editor when a lazy input pulls it back in under
    # --cache-none or RAM-pressure eviction: the repeat must not claim again.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    prompt["1"]["_meta"] = {"title": "Sonder Editor", "sonder_run": "tok-1"}
    runs.register_token("tok-1", ["proj-id"])
    runs.open_release("31", "prompt-31", prompt)
    calls = []
    project = types.SimpleNamespace(project_id="proj-id", project_dir=str(tmp_path / "proj"))

    def fake_execute_once(self, *args, **kwargs):
        calls.append(kwargs["unique_id"])
        self._bind_run(project, kwargs["prompt"], kwargs["unique_id"])
        return (project, object())

    monkeypatch.setattr(editor_node.SonderEditor, "_execute_once", fake_execute_once)
    first = editor_node.SonderEditor().execute("p", "n", 24, 64, 64, prompt=prompt, unique_id="1")
    # ComfyUI's null object cache gives the repeat a fresh instance.
    again = editor_node.SonderEditor().execute("p", "n", 24, 64, 64, prompt=prompt, unique_id="1")

    assert again is first
    assert calls == ["1"]
    assert runs.token_state("tok-1")["state"] == "executing"
    record = runs.close_release("31")
    assert "results" not in record
    runs.reset_for_tests()


def test_execute_is_not_remembered_without_a_queue_run_or_after_a_failure(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    untrusted = _prompt_graph({"1": _prompt_node("SonderEditor")})
    trusted = _prompt_graph({"1": _prompt_node("SonderEditor")})
    runs.open_release("32", "prompt-32", trusted)
    outcomes = [RuntimeError("render failed"), ("second",)]
    calls = []

    def fake_execute_once(self, *args, **kwargs):
        calls.append(kwargs["prompt"] is trusted)
        result = outcomes.pop(0) if kwargs["prompt"] is trusted else ("untrusted", len(calls))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(editor_node.SonderEditor, "_execute_once", fake_execute_once)
    node = editor_node.SonderEditor()
    # No queue hook opened this prompt: every execution runs.
    assert node.execute("p", "n", 24, 64, 64, prompt=untrusted, unique_id="1") == ("untrusted", 1)
    assert node.execute("p", "n", 24, 64, 64, prompt=untrusted, unique_id="1") == ("untrusted", 2)
    # A failed first execution records nothing, so a later one runs.
    with pytest.raises(RuntimeError, match="render failed"):
        node.execute("p", "n", 24, 64, 64, prompt=trusted, unique_id="1")
    assert node.execute("p", "n", 24, 64, 64, prompt=trusted, unique_id="1") == ("second",)
    assert calls == [False, False, True, True]
    runs.reset_for_tests()


def test_a_stored_early_run_failure_is_replayed_before_the_token_claim_or_body(tmp_path, monkeypatch):
    # The cache pipeline ran the Editor early and it raised: the scheduled Editor
    # raises the same failure and never checks its token, claims or renders again.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    prompt["1"]["_meta"] = {"title": "Sonder Editor", "sonder_run": "tok-1"}
    runs.register_token("tok-1", ["proj-id"])
    runs.open_release("33", "prompt-33", prompt)
    calls = []

    def fake_execute_once(self, *args, **kwargs):
        calls.append(kwargs["unique_id"])
        return ("ran",)

    monkeypatch.setattr(editor_node.SonderEditor, "_execute_once", fake_execute_once)
    stored = RuntimeError("claim conflict exhausted")
    assert runs.remember_failure("33", importlib.import_module(f"{TEST_PACKAGE}.nodes.prompt_once").call_key("1"), stored)

    with pytest.raises(RuntimeError) as raised:
        editor_node.SonderEditor().execute("p", "n", 24, 64, 64, prompt=prompt, unique_id="1")
    assert raised.value is stored
    assert calls == []
    assert runs.token_state("tok-1")["state"] == "registered"
    # A stored cancellation replays as a fresh interrupt, never the body.
    runs.remember_failure("33", "2#0", runs.CANCELLED)
    with pytest.raises(BaseException) as cancelled:
        editor_node.SonderEditor().execute("p", "n", 24, 64, 64, prompt=prompt, unique_id="2")
    assert type(cancelled.value).__name__ in {"InterruptProcessingException", "RuntimeError"}
    assert calls == []
    runs.reset_for_tests()


def test_a_stored_failure_is_not_replayed_for_another_call_or_an_untrusted_prompt(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    trusted = _prompt_graph({"1": _prompt_node("SonderEditor"), "2": _prompt_node("SonderEditor")})
    untrusted = _prompt_graph({"1": _prompt_node("SonderEditor")})
    runs.open_release("34", "prompt-34", trusted)
    runs.remember_failure("34", "1#0", RuntimeError("stored"))
    calls = []

    def fake_execute_once(self, *args, **kwargs):
        calls.append((kwargs["prompt"] is trusted, kwargs["unique_id"]))
        return ("ran", kwargs["unique_id"])

    monkeypatch.setattr(editor_node.SonderEditor, "_execute_once", fake_execute_once)
    node = editor_node.SonderEditor()
    assert node.execute("p", "n", 24, 64, 64, prompt=trusted, unique_id="2") == ("ran", "2")
    assert node.execute("p", "n", 24, 64, 64, prompt=untrusted, unique_id="1") == ("ran", "1")
    assert calls == [(True, "2"), (False, "1")]
    runs.reset_for_tests()


def test_editor_reads_its_own_run_token(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor"), "2": _prompt_node("SonderEditor")})
    prompt["2"]["_meta"] = {"sonder_run": "  tok-2 "}
    run_token = editor_node.SonderEditor._run_token
    assert run_token(prompt, "2") == "tok-2"
    assert run_token(prompt, "1") == ""
    assert run_token(prompt, None) == ""
    assert run_token(None, "2") == ""


def _install_hooks_on_fake_queue(io_nodes, monkeypatch, calls):
    class FakeQueue:
        def __init__(self):
            self.items = []

        def get(self, timeout=None):
            item = self.items.pop(0)
            return item, 0

        def task_done(self, item_id, history_result, status=None, process_item=None):
            calls.append(("comfy_task_done", item_id))

    queue = FakeQueue()
    monkeypatch.setattr(io_nodes, "_load_prompt_server_instance", lambda: types.SimpleNamespace(prompt_queue=queue))
    monkeypatch.setattr(io_nodes, "_BRIDGE_HOOKED_PROMPT_QUEUE_ID", None)
    assert io_nodes._install_bridge_prompt_queue_hooks()
    return queue


def test_queue_hooks_open_a_release_and_close_it_after_bridge_finalization(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    calls = []
    queue = _install_hooks_on_fake_queue(io_nodes, monkeypatch, calls)
    monkeypatch.setattr(io_nodes, "_finalize_prompt_bridges",
                        lambda key, source="", outcome="": calls.append(("finalize", key)))
    original_release = io_nodes._release_prompt_run
    monkeypatch.setattr(io_nodes, "_release_prompt_run",
                        lambda key, status: (calls.append(("release", key)), original_release(key, status)))

    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    queue.items.append((1, "prompt-uuid", prompt, {}, []))
    queue.get()
    assert runs.trusted_key_for_prompt(prompt) == "0"
    assert runs._RELEASES["0"]["prompt_id"] == "prompt-uuid"

    status = types.SimpleNamespace(status_str="success", completed=True, messages=[])
    queue.task_done(0, {}, status=status)
    assert calls == [("comfy_task_done", 0), ("finalize", "0"), ("release", "0")]
    assert not runs.is_trusted("0")


def test_fallback_prompt_keys_are_never_trusted(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    key, source = io_nodes._resolve_bridge_prompt_key(prompt)
    assert key
    assert not runs.is_trusted(key)
    assert runs.trusted_key_for_prompt(prompt) == ""


def _release_fixture(io_nodes, monkeypatch, job_status):
    job = types.SimpleNamespace(job_id="job-a", status=job_status, error="", progress=0.4)
    project = types.SimpleNamespace(project_dir="dir-a", modified_at="v1", generation_queue=[job])
    loads, saves, events = [], [], []
    monkeypatch.setattr(io_nodes, "load_project", lambda d: (loads.append(d), project)[1])
    monkeypatch.setattr(io_nodes, "save_project", lambda proj, **kw: saves.append(kw))
    monkeypatch.setattr(io_nodes, "schedule_project_event", lambda alias, event: events.append((alias, event)))
    return job, loads, saves, events


def _open_leased_run(runs, key="5"):
    runs.open_release(key, "prompt-5")
    runs.note_project(key, "dir-a", ["proj-id", "Folder"])
    runs.take_lease(key, "dir-a", "job-a")


def test_release_returns_a_job_once_a_busy_project_is_free(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    job, loads, saves, _events = _release_fixture(io_nodes, monkeypatch, "running")
    attempts = []

    def busy_twice(_project, **kwargs):
        job_status = job.status
        attempts.append(job_status)
        if len(attempts) < 3:
            job.status = "running"  # each attempt reloads the stored job
            raise io_nodes.ProjectBusyError()
        saves.append(kwargs)

    monkeypatch.setattr(io_nodes, "save_project", busy_twice)
    _open_leased_run(runs)
    io_nodes._release_prompt_run("5", types.SimpleNamespace(
        status_str="error", messages=[("execution_interrupted", {})]))
    assert attempts == ["pending"] * 3 and len(loads) == 3 and len(saves) == 1
    assert job.status == "pending"
    runs.reset_for_tests()


def test_release_returns_a_failed_runs_job_to_pending_and_announces_it(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    job, loads, saves, events = _release_fixture(io_nodes, monkeypatch, "running")
    _open_leased_run(runs)
    status = types.SimpleNamespace(status_str="error", completed=False, messages=[
        ("execution_start", {}),
        ("execution_error", {"node_type": "KSampler", "exception_message": "C:\\secret\\path failed"}),
    ])

    payloads = []
    remove = runs.add_run_finished_listener(payloads.append)
    io_nodes._release_prompt_run("5", status)
    remove()
    assert "secret" in payloads[0]["detail"]
    assert "secret" not in str(events)

    assert (job.status, job.progress) == ("pending", 0.0)
    assert job.error == "The run failed in KSampler before this job completed."
    assert "secret" not in job.error
    assert saves == [{"expected_modified_at": "v1"}]
    assert sorted(alias for alias, _ in events) == ["Folder", "proj-id"]
    event = events[0][1]
    assert event["type"] == "run_finished"
    assert event["outcome"] == "error"
    assert event["leased_job_ids"] == ["job-a"]
    assert event["returned_job_ids"] == ["job-a"]


def test_release_after_an_interrupt_says_so(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    job, _loads, _saves, events = _release_fixture(io_nodes, monkeypatch, "running")
    _open_leased_run(runs)
    status = types.SimpleNamespace(status_str="error", completed=False,
                                   messages=[("execution_interrupted", {})])
    io_nodes._release_prompt_run("5", status)
    assert job.status == "pending"
    assert job.error == "The run was interrupted before this job completed."
    assert events[0][1]["outcome"] == "interrupted"


def test_a_run_that_fails_before_its_editor_reports_its_token_once_in_process(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    _job, _loads, _saves, events = _release_fixture(io_nodes, monkeypatch, "pending")
    runs.register_token("tok-early", ["proj-id", "Folder"])
    prompt = {"1": {"class_type": "SonderEditor", "inputs": {}, "_meta": {"sonder_run": "tok-early"}}}
    runs.open_release("5", "prompt-5", prompt)
    payloads = []
    runs.add_run_finished_listener(payloads.append)

    io_nodes._release_prompt_run("5", types.SimpleNamespace(status_str="error", messages=[
        ("execution_error", {"node_type": "CheckpointLoaderSimple"}),
    ]))

    assert sorted(alias for alias, _ in events) == ["Folder", "proj-id"]
    assert all(event["run_token"] == "tok-early" for _, event in events)
    assert len(payloads) == 1
    assert payloads[0]["run_token"] == "tok-early" and payloads[0]["outcome"] == "error"
    assert payloads[0]["prompt_id"] == "prompt-5"
    assert runs.claim_token("tok-early", ["proj-id"]) == runs.TOKEN_UNKNOWN


def test_release_leaves_a_job_that_is_no_longer_running_alone(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    job, loads, saves, events = _release_fixture(io_nodes, monkeypatch, "failed")
    _open_leased_run(runs)
    io_nodes._release_prompt_run("5", types.SimpleNamespace(status_str="error", messages=[]))
    assert job.status == "failed"
    assert saves == []
    assert events[0][1]["returned_job_ids"] == []


def test_a_completed_and_saved_job_is_settled_so_release_reads_nothing(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    job, loads, saves, events = _release_fixture(io_nodes, monkeypatch, "running")
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    _open_leased_run(runs)
    project = types.SimpleNamespace(project_dir="dir-a", generation_queue=[job])
    io_nodes._save_generated_project(
        project, job_outcomes=io_nodes._job_outcome("job-a", "5", "completed", result_asset_id="asset-1"))
    assert len(saves) == 1
    assert (job.status, job.result_asset_id) == ("completed", "asset-1")

    io_nodes._release_prompt_run("5", types.SimpleNamespace(status_str="success", messages=[]))
    assert loads == []
    assert len(saves) == 1
    assert events[0][1]["outcome"] == "success"
    assert events[0][1]["leased_job_ids"] == []


def test_every_noted_run_is_announced_once_even_without_a_lease(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    _job, loads, _saves, events = _release_fixture(io_nodes, monkeypatch, "pending")
    runs.open_release("8", "prompt-8")
    runs.note_project("8", "dir-a", ["proj-id"])
    io_nodes._release_prompt_run("8", types.SimpleNamespace(status_str="success", messages=[]))
    io_nodes._release_prompt_run("8", types.SimpleNamespace(status_str="success", messages=[]))
    assert loads == []
    assert [(alias, event["type"]) for alias, event in events] == [("proj-id", "run_finished")]


def test_release_tells_both_listeners_what_the_saves_did(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    _job, _loads, _saves, events = _release_fixture(io_nodes, monkeypatch, "pending")
    runs.open_release("8", "prompt-8")
    runs.note_project("8", "dir-a", ["proj-id"])
    runs.note_saved_to_project("8", "v2", placed=["take-1"], gallery=["bridge-1", "bridge-2"])
    payloads = []
    remove = runs.add_run_finished_listener(payloads.append)
    io_nodes._release_prompt_run("8", types.SimpleNamespace(status_str="success", messages=[]))
    remove()
    event = events[0][1]
    assert (event["take_saved"], event["placed_count"], event["gallery_count"]) == (True, 1, 2)
    assert (payloads[0]["take_saved"], payloads[0]["placed_count"], payloads[0]["gallery_count"]) == (True, 1, 2)


def test_execute_binds_the_run_before_claiming_and_leases_under_its_key(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    from server.project_manager import create_project, load_project
    from server.timeline_state import GenerationJob, Scene

    base = tmp_path / "projects"
    base.mkdir()
    created = create_project("Lease order", 24.0, 64, 64, "free", str(base))
    project = load_project(created.project_dir)
    project.add_scene(Scene(scene_id="scene-1", name="Scene", duration_frames=8))
    project.generation_queue = [GenerationJob(job_id="job-1", scene_id="scene-1", status="pending",
                                              selection_start=0, selection_end=4)]
    from server.project_manager import save_project as real_save
    real_save(project, notify=False)
    loaded = load_project(created.project_dir)

    order = []
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: loaded)
    monkeypatch.setattr(editor_node, "_resolve_project_choice_dir", lambda _base, _choice: created.project_dir)
    monkeypatch.setattr(editor_node.SonderEditor, "_execution_reaches_terminal_save",
                        lambda self, prompt, unique_id, scope=None: True)
    monkeypatch.setattr(editor_node.SonderEditor, "_bind_run",
                        lambda self, proj, prompt, unique_id: (order.append("bind"), ("run-7", ""))[1])

    def fake_consume(self, proj):
        order.append(("consume", getattr(self, "_run_lease_key", None)))
        return proj, None

    monkeypatch.setattr(editor_node.SonderEditor, "_consume_queue_job", fake_consume)

    def stop(*_args, **_kwargs):
        raise RuntimeError("stop after claim")

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", stop)
    node = editor_node.SonderEditor()
    with pytest.raises(Exception):
        node.execute(project="Lease order", project_name="Lease order", fps=24.0, width=64, height=64,
                     scene_id="scene-1", selection_start=0, selection_end=4)

    assert order == ["bind", ("consume", "run-7")]
    assert node._run_lease_key == ""


def test_returning_a_job_retries_a_save_conflict(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    jobs = [types.SimpleNamespace(job_id="job-a", status="running", error="", progress=0.4) for _ in range(2)]
    projects = [types.SimpleNamespace(project_dir="dir-a", modified_at=f"v{i}", generation_queue=[jobs[i]])
                for i in range(2)]
    loads, saves = [], []
    def fake_load(project_dir):
        loads.append(project_dir)
        return projects[len(loads) - 1]

    monkeypatch.setattr(io_nodes, "load_project", fake_load)

    def fake_save(proj, **kwargs):
        saves.append(kwargs["expected_modified_at"])
        if len(saves) == 1:
            raise io_nodes.ProjectVersionConflict(project_dir="dir-a", expected_modified_at="v0",
                                                  actual_modified_at="v1")

    monkeypatch.setattr(io_nodes, "save_project", fake_save)
    assert io_nodes._return_leased_job_to_pending("dir-a", "job-a", "note")
    assert saves == ["v0", "v1"]
    assert (jobs[1].status, jobs[1].error) == ("pending", "note")


def test_a_failed_completion_save_keeps_the_lease(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    _open_leased_run(runs)
    job = types.SimpleNamespace(job_id="job-a", status="running", error="", progress=0.4)
    project = types.SimpleNamespace(project_dir="dir-a", generation_queue=[job])
    outcomes = io_nodes._job_outcome("job-a", "5", "completed", result_asset_id="asset-1")

    def failing_save(proj):
        raise OSError("disk full")

    monkeypatch.setattr(io_nodes, "save_project", failing_save)
    monkeypatch.setattr(io_nodes, "save_generated_project", _generated_commit_through_save(io_nodes))
    with pytest.raises(OSError):
        io_nodes._save_generated_project(project, job_outcomes=outcomes)
    with runs._LOCK:
        assert runs._RELEASES["5"]["leases"] == [{"project_dir": "dir-a", "job_id": "job-a"}]

    job.status = "running"  # the failed commit wrote nothing
    monkeypatch.setattr(io_nodes, "save_project", lambda proj: None)
    io_nodes._save_generated_project(project, job_outcomes=outcomes)
    with runs._LOCK:
        assert runs._RELEASES["5"]["leases"] == []


def test_a_raising_task_done_still_releases_the_run(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    _fresh_sdk_runs(io_nodes)
    calls = []

    class RaisingQueue:
        def get(self, timeout=None):
            return (1, "prompt-x", {"1": {"class_type": "X", "inputs": {}}}, {}, []), 0

        def task_done(self, item_id, history_result, status=None, process_item=None):
            raise RuntimeError("history write failed")

    queue = RaisingQueue()
    monkeypatch.setattr(io_nodes, "_load_prompt_server_instance", lambda: types.SimpleNamespace(prompt_queue=queue))
    monkeypatch.setattr(io_nodes, "_BRIDGE_HOOKED_PROMPT_QUEUE_ID", None)
    assert io_nodes._install_bridge_prompt_queue_hooks()
    monkeypatch.setattr(io_nodes, "_finalize_prompt_bridges", lambda key, source="", outcome="": calls.append("finalize"))
    monkeypatch.setattr(io_nodes, "_release_prompt_run", lambda key, status: calls.append("release"))
    queue.get()
    with pytest.raises(RuntimeError):
        queue.task_done(0, {}, status=None)
    assert calls == ["finalize", "release"]


def test_an_sdk_run_that_never_reached_its_editor_is_still_announced(tmp_path, monkeypatch):
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    _job, _loads, _saves, events = _release_fixture(io_nodes, monkeypatch, "pending")
    runs.register_token("tok-9", ["proj-id", "Folder"])
    prompt = _prompt_graph({"1": _prompt_node("SonderEditor")})
    prompt["1"]["_meta"] = {"sonder_run": "tok-9"}
    runs.open_release("9", "prompt-9", prompt)
    io_nodes._release_prompt_run("9", types.SimpleNamespace(
        status_str="error", messages=[("execution_error", {"node_type": "UNETLoader"})]))
    assert sorted(alias for alias, _ in events) == ["Folder", "proj-id"]
    assert all(event["outcome"] == "error" and event["leased_job_ids"] == [] for _, event in events)


@pytest.mark.parametrize("roots, expected", [(["3"], "peek"), (["2", "3"], "consume"), (None, "consume")])
def test_execute_consumes_only_when_a_marked_save_runs(tmp_path, monkeypatch, roots, expected):
    """The real execute reads the scope ComfyUI queued (outputs_to_execute) through
    its open release record: a branch on the preview peeks, the full run consumes,
    and unknown scope keeps the whole-prompt behaviour."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    from server.project_manager import create_project, load_project
    from server.timeline_state import GenerationJob, Scene

    base = tmp_path / "projects"
    base.mkdir()
    created = create_project("Scoped", 24.0, 64, 64, "free", str(base))
    project = load_project(created.project_dir)
    project.add_scene(Scene(scene_id="scene-1", name="Scene", duration_frames=8))
    project.generation_queue = [GenerationJob(job_id="job-1", scene_id="scene-1", status="pending",
                                              selection_start=0, selection_end=4)]
    from server.project_manager import save_project as real_save
    real_save(project, notify=False)
    loaded = load_project(created.project_dir)
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: loaded)
    monkeypatch.setattr(editor_node, "_resolve_project_choice_dir", lambda _base, _choice: created.project_dir)
    monkeypatch.setattr(editor_node.SonderEditor, "_bind_run", lambda self, proj, prompt, unique_id: ("k", ""))
    seen = []
    monkeypatch.setattr(editor_node.SonderEditor, "_consume_queue_job",
                        lambda self, proj: (seen.append("consume"), (proj, None))[1])
    monkeypatch.setattr(editor_node.SonderEditor, "_peek_queue_job",
                        staticmethod(lambda proj: seen.append("peek")))

    def stop(*_args, **_kwargs):
        raise RuntimeError("stop after the queue decision")

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", stop)
    prompt = {
        "1": {"class_type": "SonderEditor", "inputs": {}},
        "2": {"class_type": "SonderSaveVideo", "inputs": {"project": ["1", 0], "frames": ["1", 1], "mark_queue_complete": True}},
        "3": {"class_type": "PreviewImage", "inputs": {"images": ["1", 1]}},
    }
    runs, scope = editor_node.sdk_runs, editor_node.run_scope
    runs.reset_for_tests()
    scope.reset_for_tests({"SonderEditor": False, "SonderSaveVideo": False, "PreviewImage": False})
    runs.open_release("k", "p1", prompt, roots)
    with pytest.raises(Exception):
        editor_node.SonderEditor().execute(project="Scoped", project_name="Scoped", fps=24.0, width=64, height=64,
                                           scene_id="scene-1", selection_start=0, selection_end=4,
                                           render_queue_active=True, prompt=prompt, unique_id="1")
    runs.reset_for_tests()
    scope.reset_for_tests()
    assert seen[:1] == [expected]


def test_post_frames_the_mask_now_preserves_make_color_drift_render(tmp_path, monkeypatch):
    # H3, scene end at 429 cuts post-context to 29 and padding grows to 12 (129 -> 141).
    # The mask now stops at 107 instead of running past Mask Post to 124, so real post
    # frames 124..128 are preserved and become color-drift references: a color-correcting
    # Save Video downstream now makes the Editor render. Before the fix there were none.
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    project = _FrameConstraintProject(tmp_path, template_id="minimax-h3", frame_constraint={"step": 17, "offset": 5})
    project._scene.duration_frames = 429
    monkeypatch.setattr(editor_node, "load_project", lambda _project_dir: project)
    calls = {"render": 0, "stash": 0}

    def render(_self, _project, _scene, start, end, **_kwargs):
        calls["render"] += 1
        return torch.zeros(max(1, end - start), 2, 2, 3, dtype=torch.float32)

    def stash(*_args, **kwargs):
        calls["stash"] += 1
        return {"reference": True}

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", render)
    monkeypatch.setattr(
        editor_node.SonderEditor,
        "_load_scene_audio",
        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio((end - start) / 24.0),
    )
    monkeypatch.setattr(editor_node, "build_context_reference_stash", stash)
    prompt = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "collector-1": _prompt_node("SonderMetadataCollector", {"project": ["editor-1", 0]}),
        "external-frames": _prompt_node("ExternalFrames"),
        "save-1": _prompt_node("SonderSaveVideo", {
            "project": ["collector-1", 0],
            "frames": ["external-frames", 0],
            "mark_queue_complete": False,
        }),
    })

    editor_node.SonderEditor().execute(
        project="Existing Project",
        project_name="Ignored",
        fps=24.0,
        width=64,
        height=48,
        scene_id="scene-1",
        selection_start=300,
        selection_end=400,
        pre_context_frames=0,
        post_context_frames=34,
        prompt=prompt,
        unique_id="editor-1",
    )

    ctx = project._execution_context
    assert (ctx["source_frame_count"], ctx["frame_count"], ctx["mask_end_frame"]) == (129, 141, 107)
    assert calls == {"render": 1, "stash": 1}


def _queued_guide_run(tmp_path, monkeypatch, snapshot_extra, real_feedback=False):
    """One consumed queued job with one guide; returns the guide loader's kwargs,
    the order of run feedback notes against the render, and the content records
    the Editor noted for its run. With ``real_feedback`` the prompt is bound and
    trusted, and run feedback's own broadcasts are recorded in the order instead."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    torch = importlib.import_module("torch")
    (tmp_path / "media").mkdir(exist_ok=True)
    (tmp_path / "media" / "guide.png").write_bytes(b"guide")

    class DummyScene:
        scene_id = "scene-1"
        name = "Scene 1"
        duration_frames = 40
        width = 6
        height = 4
        fps = 24.0
        guide_frames = []

        @staticmethod
        def get_prompt_for_range(start_frame, end_frame, labels_on=True, delimiter=".", boundary_threshold_pct=0.0, **kwargs):
            return "live"

    queue_job = types.SimpleNamespace(
        job_id="job-1", scene_id="scene-1", scene_name="Scene 1", batch_id="b", batch_index=0, batch_total=2,
        selection_start=10, selection_end=30, pre_context_frames=0, post_context_frames=0, context_frames=0,
        prompt="queued prompt", status="pending", error="", progress=0.0, params={"snapshot_version": 1},
        guide_frame_snapshots=[{"frame_index": 20, "asset_id": "guide-1", "source": "asset", "strength": 1.0,
                                **snapshot_extra}],
        scene_width=8, scene_height=6, scene_fps=24.0, take_placement_mode="trimmed",
    )

    class DummyProject:
        def __init__(self):
            self.fps = 24.0
            self.resolution = (7, 5)
            self.project_dir = str(tmp_path)
            self._execution_context = None
            self._scene = DummyScene()
            self.generation_queue = [queue_job]

        def get_scene(self, scene_id):
            return self._scene if scene_id == self._scene.scene_id else None

        @staticmethod
        def get_asset(asset_id):
            return types.SimpleNamespace(asset_id=asset_id, asset_type="image", path=os.path.join("media", "guide.png"))

    project = DummyProject()
    order, loads = [], []
    monkeypatch.setattr(editor_node, "load_project", lambda project_dir: project)
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **_kwargs: None)

    def render(self, proj, scene, start, end, **_kwargs):
        order.append("render")
        return torch.zeros(max(1, end - start), 4, 6, 3, dtype=torch.float32)

    monkeypatch.setattr(editor_node.SonderEditor, "_render_scene_frames", render)
    monkeypatch.setattr(editor_node.SonderEditor, "_load_scene_audio",
                        lambda self, proj, scene, start, end, **_kwargs: editor_node._make_silent_audio(1.0))

    def load_guide(self, path, asset_type, target_w, target_h, **kwargs):
        loads.append(kwargs)
        return torch.ones(target_h, target_w, 3, dtype=torch.float32)

    monkeypatch.setattr(editor_node.SonderEditor, "_load_guide_image", load_guide)
    contexts = []
    monkeypatch.setattr(editor_node.run_outputs, "note_editor_context",
                        lambda prompt, unique_id, context, content=None: contexts.append(content() if content else None))
    prompt = _prompt_graph({
        "editor-1": _prompt_node("SonderEditor"),
        "save-1": _prompt_node("SonderSaveVideo", {"project": ["editor-1", 0], "mark_queue_complete": True,
                                                   "frames": ["editor-1", 1]}),
        "guide-use": _prompt_node("TestGuideConsumer", {"images": ["editor-1", 2], "indices": ["editor-1", 3],
                                                        "strengths": ["editor-1", 4]}),
    })
    if real_feedback:
        run_feedback = importlib.import_module(f"{TEST_PACKAGE}.server.run_feedback")
        sdk_runs = editor_node.sdk_runs
        sdk_runs.reset_for_tests()
        run_feedback.reset_for_tests()
        monkeypatch.setattr(run_feedback, "REAP_INTERVAL_SEC", 3600.0)
        receipt = "11111111-2222-4333-8444-555555555555"
        prompt["editor-1"]["_meta"] = {"sonder_receipt": receipt}
        assert sdk_runs.register_receipt(receipt, ("host", "proj", "host-1"))[0] == "ok"
        assert sdk_runs.bind_queued("p1", prompt) is not None
        assert sdk_runs.open_release("k1", "p1", prompt)
        run_feedback._HOOKS["emit"] = lambda alias, event: order.append(("emit", event["record"]))
        run_feedback.on_bound("p1", prompt)
        run_feedback.on_started("p1")
    else:
        monkeypatch.setattr(editor_node, "_note_run_feedback", lambda method, prompt, unique_id, *args: order.append(
            (method, args[0] if method == "note_stage" else None)))
    try:
        editor_node.SonderEditor().execute(
            project="Existing Project", project_name="Ignored", fps=24.0, width=768, height=512,
            prompt=prompt, unique_id="editor-1", scene_id="widget-scene", selection_start=1, selection_end=2,
            pre_context_frames=0, post_context_frames=0,
        )
    finally:
        if real_feedback:
            run_feedback.reset_for_tests()
            sdk_runs.reset_for_tests()
    return loads, order, contexts


def test_a_queued_guide_renders_with_the_fit_and_crop_its_snapshot_recorded(tmp_path, monkeypatch):
    loads, _order, contexts = _queued_guide_run(tmp_path, monkeypatch, {"fit_mode": "cover", "crop_position": "left"})
    assert [(k["fit_mode"], k["crop_position"]) for k in loads] == [("cover", "left")]
    # The run's content record compares the guides' fit too (the Editor's wiring).
    assert [record["guide_fit"] for record in contexts] == [True]


def test_a_queued_guide_from_an_older_job_keeps_the_defaults(tmp_path, monkeypatch):
    loads, _order, contexts = _queued_guide_run(tmp_path, monkeypatch, {})
    assert [(k["fit_mode"], k["crop_position"]) for k in loads] == [("pad_edge", "center")]
    assert [record["guide_fit"] for record in contexts] == [False]


def test_run_feedback_names_the_job_and_window_before_the_first_frame(tmp_path, monkeypatch):
    _loads, order, _contexts = _queued_guide_run(tmp_path, monkeypatch, {})
    render_at = order.index("render")
    assert order.index(("note_job", None)) < render_at and order.index(("note_window", None)) < render_at
    assert order.index(("note_stage", "rendering")) < render_at < order.index(("note_stage", "preparing_inputs"))


def test_the_editor_drives_real_run_feedback_through_its_trusted_prompt(tmp_path, monkeypatch):
    """No stand-in for the notes: the Editor's calls reach run feedback with the
    signatures it has, resolved through the trusted prompt (audit 3A #13)."""
    _loads, order, _contexts = _queued_guide_run(tmp_path, monkeypatch, {}, real_feedback=True)
    render_at = order.index("render")
    before = [item[1] for item in order[:render_at] if isinstance(item, tuple)]
    receipt = next(record["receipt"] for record in reversed(before) if "receipt" in record)
    assert [(job["job_id"], job["mode"]) for job in receipt["jobs"]] == [("job-1", "consume")]
    assert [window["queue"] for window in receipt["windows"]] == ["consume"]
    assert before[-1]["stage"] == "rendering"
    after = [item[1] for item in order[render_at:] if isinstance(item, tuple)]
    assert after and after[-1]["stage"] == "preparing_inputs"


# -- write pipeline 1c: the queue saves are always guarded -----------------------------

def test_a_versionless_project_is_claimed_on_its_empty_version(tmp_path, monkeypatch):
    """No bare fallback: `""` is "no version yet", and the claim gives it its first one."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    job = types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)
    project = types.SimpleNamespace(project_dir="dir-a", modified_at="", generation_queue=[job])
    saves = []
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **kwargs: saves.append(kwargs))

    _project, claimed = editor_node.SonderEditor()._consume_queue_job(project)

    assert claimed is job and saves == [{"expected_modified_at": ""}]


def test_a_versionless_failed_job_is_marked_on_its_empty_version(tmp_path, monkeypatch):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    job = types.SimpleNamespace(job_id="job-a", status="running", error="", progress=0.0)
    project = types.SimpleNamespace(project_dir="dir-a", modified_at=None, generation_queue=[job])
    saves = []
    monkeypatch.setattr(editor_node, "save_project", lambda proj, **kwargs: saves.append(kwargs))
    monkeypatch.setattr(editor_node, "load_project", lambda _dir: project)

    editor_node.SonderEditor()._mark_queue_job_failed(project, job, "render exploded")

    assert saves == [{"expected_modified_at": ""}]


@pytest.mark.parametrize("method", ["claim", "mark_failed"])
def test_a_removed_project_settles_the_lease_and_refuses(tmp_path, monkeypatch, method):
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    status = "pending" if method == "claim" else "running"
    job = types.SimpleNamespace(job_id="job-a", status=status, error="", progress=0.0)
    project = types.SimpleNamespace(project_dir=str(tmp_path / "gone"), modified_at="",
                                    generation_queue=[job])

    def removed(proj, **_kwargs):
        raise FileNotFoundError("Project file not found")

    monkeypatch.setattr(editor_node, "save_project", removed)
    runs.open_release("5", "prompt-5")
    node = editor_node.SonderEditor()
    node._run_lease_key = "5"
    if method == "mark_failed":
        runs.take_lease("5", project.project_dir, "job-a")
    with pytest.raises(RuntimeError, match="removed"):
        if method == "claim":
            node._consume_queue_job(project)
        else:
            node._mark_queue_job_failed(project, job, "render exploded")
    assert runs.holds_lease(project.project_dir, "job-a") is False
    runs.reset_for_tests()


def test_a_missing_file_that_is_not_the_project_keeps_the_claims_lease(tmp_path, monkeypatch):
    """Only a removed `project.json` refuses; another missing file can follow the commit."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(editor_node)
    project_dir = tmp_path / "here"
    project_dir.mkdir()
    (project_dir / "project.json").write_text("{}", encoding="utf-8")
    job = types.SimpleNamespace(job_id="job-a", status="pending", error="", progress=0.0)
    project = types.SimpleNamespace(project_dir=str(project_dir), modified_at="v1", generation_queue=[job])
    error = FileNotFoundError("a component went missing")

    def save(proj, **_kwargs):
        raise error

    monkeypatch.setattr(editor_node, "save_project", save)
    runs.open_release("5", "prompt-5")
    node = editor_node.SonderEditor()
    node._run_lease_key = "5"
    with pytest.raises(FileNotFoundError) as caught:
        node._consume_queue_job(project)
    assert caught.value is error
    assert runs.holds_lease(str(project_dir), "job-a") is True
    runs.reset_for_tests()


@pytest.mark.parametrize("method", ["claim", "mark_failed"])
def test_a_removed_versioned_project_refuses_clearly_with_the_real_save(tmp_path, monkeypatch, method):
    """A project with a version, removed before the save: the guarded save conflicts
    first ("" on disk), and the reload finds no project. Both still refuse clearly and
    settle the lease (audit 1c, finding 3)."""
    editor_node = _import_editor_node(tmp_path, monkeypatch)
    pm = sys.modules[editor_node.__package__.rsplit(".", 1)[0] + ".server.project_manager"]
    runs = _fresh_sdk_runs(editor_node)
    project = pm.create_project("Gone", 24, 64, 64, "free", str(tmp_path / "projects"))
    pm.save_project(project, notify=False)
    project = pm.load_project(project.project_dir)
    assert project.modified_at
    status = "pending" if method == "claim" else "running"
    job = types.SimpleNamespace(job_id="job-a", status=status, error="", progress=0.0,
                                base_modified_at="", batch_id="", batch_index=0)
    project.generation_queue = [job]
    os.remove(os.path.join(project.project_dir, "project.json"))
    runs.open_release("5", "prompt-5")
    node = editor_node.SonderEditor()
    node._run_lease_key = "5"
    if method == "mark_failed":
        runs.take_lease("5", project.project_dir, "job-a")
    with pytest.raises(RuntimeError, match="removed"):
        if method == "claim":
            node._consume_queue_job(project)
        else:
            node._mark_queue_job_failed(project, job, "boom")
    assert runs.holds_lease(project.project_dir, "job-a") is False
    runs.reset_for_tests()


def test_a_late_release_after_a_reclaim_leaves_the_new_runs_job_running(tmp_path, monkeypatch):
    """Run cutoff Phase 2: a job has one lease. Run 6 reclaimed run 5's job (taking
    its lease), so run 5's late release has nothing of its own to return."""
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    job, loads, saves, _events = _release_fixture(io_nodes, monkeypatch, "running")
    _open_leased_run(runs, "5")
    runs.open_release("6", "prompt-6")
    runs.take_lease("6", "dir-a", "job-a")

    io_nodes._release_prompt_run("5", types.SimpleNamespace(
        status_str="error", messages=[("execution_interrupted", {})]))

    assert job.status == "running" and saves == []
    assert runs.lease_holder("dir-a", "job-a") == "6"
    # Even a lease it still listed is refused while another open run holds the job.
    assert io_nodes._return_leased_job_to_pending("dir-a", "job-a", "late") is False
    runs.reset_for_tests()


def test_a_generated_commit_that_wrote_nothing_is_never_noted_as_the_runs_save(tmp_path, monkeypatch):
    """Audit 2.2, finding 8: an outcome-only commit whose job no longer applies writes
    nothing, so the run is not told its output reached the project."""
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    runs = _fresh_sdk_runs(io_nodes)
    runs.open_release("7", "prompt-7")
    noop = types.SimpleNamespace(modified_at="v9", _generated_commit_noop=True)
    io_nodes._note_saved_to_project("7", noop, gallery=["a1"])
    assert runs.record_snapshot("7")["saved_to_project"] is False
    io_nodes._note_saved_to_project("7", types.SimpleNamespace(modified_at="v9"), gallery=["a1"])
    assert runs.record_snapshot("7")["saved_to_project"] is True
    runs.reset_for_tests()
