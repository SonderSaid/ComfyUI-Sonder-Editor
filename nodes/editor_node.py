"""Sonder Editor — single node that serves as the project/scene/timeline editor.

Outputs everything the sampler needs based on the current timeline selection:
guide images, frame indices, prompt, frame count, fps, resolution, audio.
"""

import copy
import math
import os
import logging
import time

import cv2
import numpy as np
import torch
import folder_paths

from ..server.project_file_lock import ProjectBusyError
from ..server.project_manager import ProjectVersionConflict, load_project, create_project, save_project
from ..server.project_storage import PROJECT_STORAGE_UNREADABLE_MESSAGE, ProjectStorageError
from ..server import external_links
from ..server import prompt_channel_templates
from ..server import prompt_graph
from ..server import prompt_payload
from ..server import run_outputs
from ..server import run_cutoff
from ..server import run_scope
from ..server import sdk_runs
from ..server import view_timing
from .prompt_once import call_key as prompt_call_key, run_once_per_prompt
from . import cache_identity, editor_media
from .cache_policy import (
    ALWAYS_RUNS, CONTENT, CONTENT_INVALIDATION, DEFERRED_INVALIDATION, DEFERS, DESCRIPTOR, EXACT, NAN_FINGERPRINT,
    PER_RUN, normalise_outputs,
)
from ..server.editor_inputs import editor_optional_inputs
from ..server.session_registry import project_event_aliases
from ..server.timeline_state import (
    ClipReference, GuideFrame, TimelineProject, Scene, effective_scene_fps,
)
from ..server.guide_collision import driver_window_span, resolve_execution_window, resolve_guide_collisions
from ..server.media_helpers import (
    CROP_POSITIONS,
    DEFAULT_CROP_POSITION,
    DEFAULT_FIT_MODE,
    FIT_MODES,
    MediaOperationCancelled,
    apply_rgb_color_correction,
    color_correction_for_interpretation,
    decode_video_frame,
    fit_frame_to_canvas,
    resolve_source_color_interpretation,
)
from ..server.color_correction import (
    DRIFT_MIN_REFERENCE_FRAMES,
    DRIFT_STASH_CONTEXT_KEY,
    build_context_reference_stash,
    select_context_reference_indices,
)
from ..server.path_security import (
    PathSecurityError,
    path_within,
    resolve_existing_project_path,
    safe_route_token,
)
from ..server.audio_grid import audio_grid_plan, valid_audio_grid as _valid_audio_grid
from ..server.timeline_renderer import TimelineRenderCancelled, render_scene_frames

logger = logging.getLogger("sonder_editor")


def _make_silent_audio(duration_sec: float, sample_rate: int = 48000) -> dict:
    """Create a silent AUDIO dict compatible with ComfyUI's AUDIO format."""
    num_samples = int(duration_sec * sample_rate)
    waveform = torch.zeros(1, 2, num_samples, dtype=torch.float32)  # (batch, channels, samples)
    return {"waveform": waveform, "sample_rate": sample_rate}

CREATE_NEW = "+ Create New"


def _comfy_model_management():
    """ComfyUI's interrupt flag owner, or None outside ComfyUI (tests, tools)."""
    try:
        import comfy.model_management as model_management
    except Exception:
        return None
    return model_management


def _is_comfy_interrupt(exc: BaseException, model_management) -> bool:
    interrupt_type = getattr(model_management, "InterruptProcessingException", None)
    return isinstance(interrupt_type, type) and isinstance(exc, interrupt_type)


class _ComfyInterruptSignal:
    """``is_set`` for the renderer and audio mix: whether ComfyUI was asked to
    interrupt. Reading it leaves the request in place for the Editor to raise."""

    def __init__(self, model_management):
        self.model_management = model_management

    def is_set(self) -> bool:
        if self.model_management is None:
            return False
        try:
            return bool(self.model_management.processing_interrupted())
        except Exception:
            return False

    def raise_if_set(self) -> None:
        """Raise ComfyUI's interrupt now if one was requested (clearing it, as native nodes do)."""
        if self.model_management is not None:
            self.model_management.throw_exception_if_processing_interrupted()

    def raise_cancelled(self, cancelled: BaseException) -> None:
        """Turn a renderer or audio cancellation caused by this signal into ComfyUI's interrupt."""
        if self.model_management is None:
            raise cancelled
        self.raise_if_set()
        # The request was cleared between the check that cancelled and here.
        raise self.model_management.InterruptProcessingException() from cancelled


class _RenderProgressBar:
    """The Editor node's native progress bar for its render.

    Below max while frames are rendering; max only once the render and its
    padding are done, so "max while the node still runs" means preparing graph
    inputs. A restarted count gets a new bar, because ComfyUI's throttle would
    hold a reused one at its old value. Never fails a render; ComfyUI's
    progress hook raising its interrupt is let through.
    """

    def __init__(self, model_management):
        self.model_management = model_management
        self.bar = None
        self.done = -1
        self.total = 0
        self.unavailable = False

    def _send(self, value: int, total: int, *, restart: bool) -> None:
        if self.unavailable:
            return
        try:
            if self.bar is None or restart:
                import comfy.utils

                self.bar = comfy.utils.ProgressBar(max(1, int(total)))
            self.bar.update_absolute(int(value), max(1, int(total)))
        except Exception as exc:
            if _is_comfy_interrupt(exc, self.model_management):
                # Expiry: cores before ComfyUI 0.20 derive the interrupt from
                # Exception; drop once the pack requires 0.20 or later.
                raise
            self.unavailable = True
            logger.debug("Editor render progress unavailable", exc_info=True)

    def __call__(self, done: int, total: int) -> None:
        restart = done < self.done
        self.done = done
        self.total = total
        self._send(min(done, max(0, total - 1)), total, restart=restart)

    def finish(self, total: int) -> None:
        total = self.total or total
        self._send(total, total, restart=False)


def _snapshot_guides_carry_fit(queue_job) -> bool:
    """Whether a queued job's guide snapshots recorded their fit and crop. Jobs
    queued before that keep rendering with the defaults (never rewritten at rest)."""
    snapshots = [item for item in (getattr(queue_job, "guide_frame_snapshots", []) or []) if isinstance(item, dict)]
    return bool(snapshots) and all("fit_mode" in item for item in snapshots)


_RUN_FEEDBACK_WARNED: set = set()


def _note_run_feedback(method: str, prompt, unique_id, *args) -> None:
    """Tell run feedback what this run is doing; never fails a render. A failure
    warns once per method, so a drifted signature can't silently drop receipts."""
    try:
        from ..server import run_feedback
        getattr(run_feedback, method)(prompt, unique_id, *args)
    except Exception:
        if method not in _RUN_FEEDBACK_WARNED:
            _RUN_FEEDBACK_WARNED.add(method)
            logger.warning("Run feedback note %s failed; run notifications may lack it", method, exc_info=True)


def _executing_prompt_id(prompt) -> str:
    """The id ComfyUI queued this executing prompt under: its executing context,
    else the trusted release record of this exact prompt object; "" when neither says."""
    try:
        from comfy_execution.utils import get_executing_context
        context = get_executing_context()
        prompt_id = getattr(context, "prompt_id", None) if context is not None else None
        if isinstance(prompt_id, str) and prompt_id:
            return prompt_id
    except Exception:
        pass
    key = sdk_runs.trusted_key_for_prompt(prompt)
    record = sdk_runs.record_snapshot(key) if key else None
    return str((record or {}).get("prompt_id") or "")


def _coerce_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_projects_base_dir():
    return os.path.join(folder_paths.get_output_directory(), "sonder-projects")


def _resolve_project_choice_dir(base_dir: str, project: str) -> str:
    try:
        project_id = safe_route_token(project, "project")
    except PathSecurityError as exc:
        raise ValueError(str(exc)) from exc

    base_real = os.path.realpath(base_dir)
    lexical_project_dir = os.path.abspath(os.path.join(base_real, project_id))
    project_dir = lexical_project_dir if external_links.is_enabled() else os.path.realpath(lexical_project_dir)
    if not path_within(base_real, project_dir):
        raise ValueError("Project path escapes configured base directory")
    return project_dir


def _list_project_choices():
    """Return dropdown choices: '+ Create New' followed by existing project dir names."""
    base = _get_projects_base_dir()
    entries = [CREATE_NEW]
    if os.path.isdir(base):
        base_real = os.path.realpath(base)
        trust_links = external_links.is_enabled()
        for name in sorted(os.listdir(base_real)):
            if not trust_links and external_links.is_reparse_child(base_real, name):
                continue
            if os.path.isfile(os.path.join(base_real, name, "project.json")):
                entries.append(name)
    return entries


def _list_scene_choices():
    """Placeholder — actual scene list is populated by the frontend."""
    return [CREATE_NEW]


def _project_file_exists(proj) -> bool:
    """Whether the project a queue save named still exists: a guarded save raises
    `FileNotFoundError` for a removed one, which then refuses instead of retrying."""
    return os.path.isfile(os.path.join(str(getattr(proj, "project_dir", "") or ""), "project.json"))


class SonderEditor:
    """The Sonder Editor node — project management, scene editing, and timeline
    control all in one node.

    Setup mode: create/select projects and scenes.
    Editor mode: timeline + asset gallery (handled by frontend JS).

    Outputs are computed based on the selected timeline range.
    """

    CATEGORY = "Sonder"
    RETURN_TYPES = ("SONDER_PROJECT", "IMAGE", "IMAGE", "STRING", "STRING",
                    "STRING", "INT", "FLOAT", "INT", "INT", "AUDIO", "FLOAT", "FLOAT")
    RETURN_NAMES = (
        "project", "rendered_frames", "guide_images", "guide_idx", "guide_strengths",
        "prompt", "frame_count", "fps", "width", "height", "audio",
        "mask_start_time", "mask_end_time",
    )
    OUTPUT_SLOTS = {name: index for index, name in enumerate(RETURN_NAMES)}
    # How each output meets ComfyUI's cache (nodes/cache_policy.py). EXACT values
    # reach their consumers as literals; guide images reach them through a carrier
    # keyed by a digest of their content (CONTENT); frames and audio through a
    # carrier keyed by their recipe and source content, before they are rendered
    # (DESCRIPTOR, deferred: nodes/editor_media.py).
    SONDER_CACHE_POLICY = {
        "project": PER_RUN,
        "rendered_frames": DESCRIPTOR,
        "guide_images": CONTENT,
        "guide_idx": EXACT,
        "guide_strengths": EXACT,
        "prompt": EXACT,
        "frame_count": EXACT,
        "fps": EXACT,
        "width": EXACT,
        "height": EXACT,
        "audio": DESCRIPTOR,
        "mask_start_time": EXACT,
        "mask_end_time": EXACT,
    }
    SONDER_CACHE_DEFERRED = DEFERS(outputs=("rendered_frames", "audio"))
    SONDER_CACHE_INVALIDATION = {
        "rendered_frames": DEFERRED_INVALIDATION,
        "guide_images": CONTENT_INVALIDATION,
        "audio": DEFERRED_INVALIDATION,
    }
    SONDER_CACHE_EXECUTION = ALWAYS_RUNS(NAN_FINGERPRINT)
    OUTPUT_TOOLTIPS = (
        "The project object. Connect to Sonder Save Video.",
        "Composited video frames from the timeline (all visible clips layered with opacity).",
        "Guide frame images as an IMAGE batch tensor. Connect to LTX guiders.",
        "Comma-separated frame indices for each guide image (e.g., '0,96').",
        "Comma-separated guide strengths aligned with guide_idx.",
        "The prompt text for the selected timeline section.",
        "Number of frames in the selected section.",
        "Project FPS.",
        "Project width in pixels.",
        "Project height in pixels.",
        "Audio for the selected section (if any).",
        "Seconds offset within output where generation starts. Wire to temporal mask start_time.",
        "Seconds offset within output where generation ends. Wire to temporal mask end_time.",
    )
    FUNCTION = "execute"
    DESCRIPTION = (
        "Build and render video scenes with timeline clips, guides, prompts, takes, and project assets."
    )

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "project": (_list_project_choices(), {
                    "tooltip": "Select an existing project or '+ Create New'.",
                }),
                "project_name": ("STRING", {
                    "default": "My Project",
                    "tooltip": "Name for new project. Only used with '+ Create New'.",
                }),
                "fps": ("FLOAT", {
                    "default": 24.0, "min": 1.0, "max": 120.0, "step": 0.001,
                    "tooltip": "Frame rate. Only used when creating a new project.",
                }),
                "width": ("INT", {
                    "default": 1280, "min": 64, "max": 4096, "step": 8,
                    "tooltip": "Video width. Only used when creating a new project.",
                }),
                "height": ("INT", {
                    "default": 720, "min": 64, "max": 4096, "step": 8,
                    "tooltip": "Video height. Only used when creating a new project.",
                }),
            },
            "optional": editor_optional_inputs(),
            "hidden": {
                "prompt": "PROMPT",
                "unique_id": "UNIQUE_ID",
            },
        }

    @classmethod
    def IS_CHANGED(s, **kwargs):
        return float("nan")

    @staticmethod
    def _minimal_image_output():
        return torch.zeros(1, 1, 1, 3, dtype=torch.float32)

    @staticmethod
    def _minimal_audio_output(sample_rate: int = 48000):
        return {
            "waveform": torch.zeros(1, 2, 1, dtype=torch.float32),
            "sample_rate": sample_rate,
        }

    @classmethod
    def _empty_execute_result(
        cls,
        proj: TimelineProject,
        proj_fps: float,
        proj_w: int,
        proj_h: int,
        demanded_output_slots=None,
    ):
        demand_unknown = demanded_output_slots is None
        frames_needed = demand_unknown or cls.OUTPUT_SLOTS["rendered_frames"] in demanded_output_slots
        guides_needed = demand_unknown or bool(
            {
                cls.OUTPUT_SLOTS["guide_images"],
                cls.OUTPUT_SLOTS["guide_idx"],
                cls.OUTPUT_SLOTS["guide_strengths"],
            }
            & set(demanded_output_slots)
        )
        audio_needed = demand_unknown or cls.OUTPUT_SLOTS["audio"] in demanded_output_slots
        rendered_image = (
            torch.zeros(1, proj_h, proj_w, 3, dtype=torch.float32)
            if frames_needed
            else cls._minimal_image_output()
        )
        guide_image = (
            torch.zeros(1, proj_h, proj_w, 3, dtype=torch.float32)
            if guides_needed
            else cls._minimal_image_output()
        )
        silent_audio = _make_silent_audio(1.0) if audio_needed else cls._minimal_audio_output()
        return (
            proj,
            rendered_image,
            guide_image,
            "",
            "",
            "",
            0,
            proj_fps,
            proj_w,
            proj_h,
            silent_audio,
            0.0,
            0.0,
        )

    @staticmethod
    def _execution_template_id(proj: TimelineProject, queue_job=None) -> str:
        if queue_job:
            template_id = str(getattr(queue_job, "template_id", "") or "")
            if template_id:
                return template_id
        return str(getattr(proj, "template_id", "") or "free")

    @staticmethod
    def _execution_frame_constraint(proj: TimelineProject, queue_job=None) -> dict | None:
        if queue_job:
            job_constraint = getattr(queue_job, "frame_constraint", None)
            if isinstance(job_constraint, dict) and job_constraint:
                return job_constraint
        proj_constraint = getattr(proj, "frame_constraint", None)
        if isinstance(proj_constraint, dict) and proj_constraint:
            return proj_constraint
        return None

    @staticmethod
    def _execution_audio_constraint(proj: TimelineProject, queue_job=None) -> dict | None:
        """The audio grid `{rate, block}` this run serves Editor audio on, or None.

        A queued job's own value wins: `{rate, block}`, or `{"off": True}` for a job made
        for a template without a grid. A job without one (made before the grid existed,
        or by a browser that did not know the project's template) uses the project's.
        Stored values are kept raw; only the value used is validated here, and anything
        that is not exactly a supported grid means no grid.
        """
        def checked(value, source):
            grid = _valid_audio_grid(value)
            if grid is None and isinstance(value, dict) and value:
                logger.warning("Sonder Editor: the %s audio grid %r is not a supported {rate, block}; "
                               "this run uses no audio grid.", source, value)
            return grid

        if queue_job:
            job_value = getattr(queue_job, "audio_constraint", None)
            if isinstance(job_value, dict) and job_value:
                if job_value.get("off") is True:
                    return None
                return checked(job_value, "queued job's")
        return checked(getattr(proj, "audio_constraint", None), "project's")

    @staticmethod
    def _snap_pixel_to_constraint(pixel: int, frame_constraint: dict | None, side: str) -> int:
        # Boundary set in pixel-frame space: {0} ∪ {step*k + offset : k ≥ 0}.
        # side="start" floors to boundary ≤ pixel; side="end" ceils to boundary ≥ pixel.
        # No-op when constraint is missing or step <= 1, so "free" template scenes are unchanged.
        # Used to align mask_start_time / mask_end_time so downstream latent maskers
        # (e.g. kjnodes LTXVAudioVideoMask) include the full requested generation region.
        if not frame_constraint or "step" not in frame_constraint:
            return pixel
        step = max(1, _coerce_int(frame_constraint.get("step"), 1))
        offset = _coerce_int(frame_constraint.get("offset"), 0)
        if step <= 1:
            return pixel
        if pixel <= 0:
            return 0
        if pixel < offset:
            return 0 if side == "start" else offset
        k = (pixel - offset) / step
        if side == "start":
            return offset + math.floor(k) * step
        return offset + math.ceil(k) * step

    @staticmethod
    def _pad_image_batch_to_frame_count(frames: torch.Tensor, target_count: int) -> torch.Tensor:
        if not torch.is_tensor(frames) or frames.ndim < 1:
            return frames
        current_count = int(frames.shape[0])
        pad_count = max(0, _coerce_int(target_count, current_count) - current_count)
        if pad_count <= 0 or current_count <= 0:
            return frames
        repeat_shape = [pad_count] + [1] * (frames.ndim - 1)
        return torch.cat([frames, frames[-1:].repeat(*repeat_shape)], dim=0)

    @staticmethod
    def _pad_audio_to_frame_count(audio: dict, target_frame_count: int, fps: float) -> dict:
        if not isinstance(audio, dict) or fps <= 0:
            return audio
        waveform = audio.get("waveform")
        sample_rate = _coerce_int(audio.get("sample_rate"), 0)
        # ndim guard mirrors _pad_image_batch_to_frame_count; shape[-1] raises on a 0-dim tensor.
        if not torch.is_tensor(waveform) or waveform.ndim < 1 or sample_rate <= 0:
            return audio
        target_samples = math.ceil((max(0, _coerce_int(target_frame_count, 0)) / fps) * sample_rate)
        return SonderEditor._mirror_pad_audio(audio, target_samples)

    @staticmethod
    def _pad_audio_to_grid(audio: dict, grid: dict) -> dict:
        """Mirror-pad the mix to exactly the grid plan's `total_len` (never a trim).

        The mixer is deterministic, so a mix of any length but the plan's `mix_len` is a
        fault: raise it as the Editor's failure rather than publish a length the run's
        context does not describe.
        """
        waveform = audio.get("waveform") if isinstance(audio, dict) else None
        if not torch.is_tensor(waveform) or waveform.ndim < 1:
            raise RuntimeError("Sonder Editor: the audio mix returned no waveform.")
        if int(audio.get("sample_rate") or 0) != int(grid["rate"]) or int(waveform.shape[-1]) != int(grid["mix_len"]):
            raise RuntimeError(
                "Sonder Editor: the audio mix returned {} samples at {} Hz; the audio grid expected {} at {} Hz."
                .format(int(waveform.shape[-1]), audio.get("sample_rate"), grid["mix_len"], grid["rate"]))
        return SonderEditor._mirror_pad_audio(audio, int(grid["total_len"]))

    @staticmethod
    def _mirror_pad_audio(audio: dict, target_samples: int) -> dict:
        waveform = audio.get("waveform")
        current_samples = int(waveform.shape[-1])
        if current_samples >= target_samples:
            return audio

        # Grid padding is fabricated, and it is frequently KEPT rather than regenerated -
        # pinned as ground truth at every sampling step. Two ways in: a SonderMasksBridge
        # Freeze collapses that channel's mask to zero width, and, more commonly, the pad
        # sits at the tensor tail AFTER post-context, so a render whose Mask Post stops
        # short of the last real frame leaves the pad outside the mask with no Freeze
        # involved. The fill must stay inside this channel's natural
        # statistics: mirror the tail, never append digital silence (a spectral cliff no
        # recording contains) and never hold one sample (constant DC). Confirmed by manual
        # test 2026-08-28: silence here really did corrupt the generated video's head.
        # Reflect excludes the boundary sample, so
        # amplitude is continuous at the seam; do not add a taper, which would reintroduce the
        # level notch this removes. Peak is unchanged, so nothing can clip.
        #
        # A hand-rolled gather, not F.pad(mode="reflect"): reflect raises once pad >= current,
        # which is reachable (H3 step 17 / offset 5 rounds a 6-frame source to 22, so 16 pad
        # frames against 6 real). The triangle-wave index is periodic and therefore total for
        # every N >= 2 - the never-block guarantee is the arithmetic, not a swallowed
        # exception. Under two samples there is nothing to reflect and no signal to be
        # discontinuous with, so zeros are correct; that branch is defensive only, since the
        # padder runs solely inside the `audio_needed` branch where N is a full render window.
        # The pad is bounded by `step - 1` frames only because getFrameConstraint emits just
        # {step, offset}; round_up_frame_count also honours a `min` key, which would make it
        # unbounded. The gather is length-agnostic, so a custom template carrying `min`
        # degrades to a longer mirror rather than breaking.
        if current_samples >= 2:
            period = 2 * (current_samples - 1)
            positions = torch.arange(current_samples, target_samples,
                                     device=waveform.device) % period
            index = torch.where(positions < current_samples, positions, period - positions)
            tail = waveform.index_select(-1, index)
        else:
            pad_shape = list(waveform.shape)
            pad_shape[-1] = target_samples - current_samples
            tail = waveform.new_zeros(pad_shape)

        next_audio = dict(audio)
        next_audio["waveform"] = torch.cat([waveform, tail], dim=-1)
        return next_audio

    @staticmethod
    def _queue_snapshot_version(queue_job) -> int:
        if not queue_job:
            return 0
        params = getattr(queue_job, "params", {}) or {}
        if not isinstance(params, dict):
            return 0
        return max(0, _coerce_int(params.get("snapshot_version", 0), 0))

    @staticmethod
    def _prompt_linked_node_id(value):
        return prompt_graph.linked_node_id(value)

    @staticmethod
    def _prompt_bool(value) -> bool:
        return prompt_graph.prompt_bool(value)

    @staticmethod
    def _coerce_bool(value, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off"}:
                return False
        return default

    @classmethod
    def _prompt_node_inputs(cls, prompt, node_id):
        return prompt_graph.node_inputs(prompt, node_id)

    @classmethod
    def _referenced_output_slots(cls, prompt, unique_id, scope=None):
        """Return directly referenced zero-based output slots, or None when unsafe.

        Comfy prompt links are exact ``[upstream_node_id, output_slot]`` pairs.
        Unknown or malformed demand deliberately fails open so legacy execution
        remains the compatibility fallback. ``scope`` (what this execution runs)
        leaves out consumers that will not run; None means the whole prompt.
        """
        if not isinstance(prompt, dict) or unique_id in {None, ""}:
            return None
        target_id = str(unique_id)
        matching_entries = [
            node
            for node_id, node in prompt.items()
            if str(node_id) == target_id and isinstance(node, dict)
        ]
        if len(matching_entries) != 1:
            return None
        if str(matching_entries[0].get("class_type") or "") != "SonderEditor":
            return None

        referenced = set()
        output_count = len(cls.RETURN_NAMES)
        for node_id, node in prompt.items():
            if not isinstance(node, dict):
                continue
            if scope is not None and str(node_id) not in scope:
                continue
            inputs = node.get("inputs", {})
            if not isinstance(inputs, dict):
                continue
            for value in inputs.values():
                if not isinstance(value, (list, tuple)) or not value:
                    continue
                source_id = value[0]
                if isinstance(source_id, bool) or not isinstance(source_id, (str, int)):
                    continue
                if str(source_id) != target_id:
                    continue
                if len(value) != 2:
                    return None
                output_slot = value[1]
                if (
                    isinstance(output_slot, bool)
                    or not isinstance(output_slot, int)
                    or output_slot < 0
                    or output_slot >= output_count
                ):
                    return None
                referenced.add(output_slot)

        return frozenset(referenced) if referenced else None

    @classmethod
    def _upstream_reaches_editor(cls, prompt, source_id, editor_id) -> bool:
        return prompt_graph.upstream_reaches(prompt, source_id, editor_id)

    @classmethod
    def _execution_reaches_color_correcting_save_video(cls, prompt, unique_id, scope=None) -> bool:
        """Whether this editor feeds a Save Video that may use its drift stash and will run."""
        if not isinstance(prompt, dict) or unique_id in {None, ""}:
            return False
        for node_id, node in prompt.items():
            if not isinstance(node, dict) or node.get("class_type") != "SonderSaveVideo":
                continue
            if scope is not None and str(node_id) not in scope:
                continue
            inputs = node.get("inputs", {})
            if not isinstance(inputs, dict):
                continue
            correction_value = inputs.get("color_drift_correction", True)
            correction_enabled = (
                True
                if isinstance(correction_value, (list, tuple))
                else cls._coerce_bool(correction_value, True)
            )
            if not correction_enabled:
                continue
            project_source = cls._prompt_linked_node_id(inputs.get("project"))
            if cls._upstream_reaches_editor(prompt, project_source, unique_id):
                return True
        return False

    @classmethod
    def _execution_reaches_prompt_relay_bridge(cls, prompt, unique_id, scope=None) -> bool:
        """Whether a Prompt Relay Bridge that will run reads this editor's project.

        The Bridge compiles the same live window itself but has no prompt id to
        tell run feedback with, so the Editor notes removed sources for it."""
        if not isinstance(prompt, dict) or unique_id in {None, ""}:
            return False
        for node_id, node in prompt.items():
            if not isinstance(node, dict) or node.get("class_type") != "SonderPromptRelayBridge":
                continue
            if scope is not None and str(node_id) not in scope:
                continue
            inputs = node.get("inputs", {})
            if not isinstance(inputs, dict):
                continue
            project_source = cls._prompt_linked_node_id(inputs.get("project"))
            if cls._upstream_reaches_editor(prompt, project_source, unique_id):
                return True
        return False

    @classmethod
    def _log_output_demand(
        cls,
        demanded_output_slots,
        *,
        render_needed: bool,
        guide_bundle_needed: bool,
        audio_needed: bool,
        implicit_render_reason: str = "",
    ):
        if demanded_output_slots is None:
            demand_label = "unknown"
        else:
            demand_label = ",".join(
                cls.RETURN_NAMES[index] for index in sorted(demanded_output_slots)
            )
        skipped = []
        if not render_needed:
            skipped.append("rendered_frames")
        if not guide_bundle_needed:
            skipped.append("guide_bundle")
        if not audio_needed:
            skipped.append("audio")
        logger.info(
            "output demand: outputs=%s render=%s guides=%s audio=%s "
            "implicit_render=%s skipped=%s",
            demand_label,
            render_needed,
            guide_bundle_needed,
            audio_needed,
            implicit_render_reason or "none",
            ",".join(skipped) if skipped else "none",
        )

    @classmethod
    def _execution_reaches_save_with_mark(cls, prompt, unique_id, expected_mark_queue_complete: bool, scope=None) -> bool:
        return prompt_graph.execution_reaches_save_with_mark(prompt, unique_id, expected_mark_queue_complete, scope)

    @classmethod
    def _execution_reaches_terminal_save(cls, prompt, unique_id, scope=None) -> bool:
        return cls._execution_reaches_save_with_mark(prompt, unique_id, True, scope)

    @classmethod
    def _execution_targets_unmarked_save(cls, prompt, unique_id, scope=None) -> bool:
        return cls._execution_reaches_save_with_mark(prompt, unique_id, False, scope)

    @staticmethod
    def _peek_queue_job(proj: TimelineProject):
        from ..server.project_storage import hydrate_job
        queue = getattr(proj, "generation_queue", []) or []
        for desired_status in ("running", "pending"):
            for job in queue:
                if (getattr(job, "status", "pending") or "pending").lower() == desired_status:
                    return hydrate_job(proj, job)
        return None

    def _consume_queue_job(self, proj: TimelineProject):
        last_conflict = None
        for _attempt in range(3):
            queue = getattr(proj, "generation_queue", []) or []
            # Always a precondition: `""` is "this project has no version yet", and the
            # claim gives it its first one (a versionless project is never refused).
            base_modified_at = str(getattr(proj, "modified_at", "") or "")
            # A new consume pass means a fresh ComfyUI prompt execution. Any prior
            # running job therefore never completed and must be retried.
            for job in queue:
                if (job.status or "pending").lower() == "running":
                    job.status = "pending"
                    job.error = ""
                    job.progress = 0.0
            for job in queue:
                if (job.status or "pending").lower() != "pending":
                    continue
                job.status = "running"
                job.error = ""
                job.progress = 0.0
                job.base_modified_at = base_modified_at
                # Lease before the claim is saved, so no window exists in which a
                # saved `running` job has no run responsible for returning it.
                lease_key = getattr(self, "_run_lease_key", "")
                if lease_key:
                    sdk_runs.take_lease(lease_key, getattr(proj, "project_dir", ""), job.job_id)
                try:
                    save_project(proj, expected_modified_at=base_modified_at)
                except ProjectVersionConflict as exc:
                    # The claim was not saved; a lease left on it could reset a
                    # claim someone else saved in the meantime.
                    if lease_key:
                        sdk_runs.settle_lease(getattr(proj, "project_dir", ""), job.job_id)
                    last_conflict = exc
                    try:
                        proj = load_project(proj.project_dir)
                    except FileNotFoundError as missing:
                        # A versioned project that was removed conflicts first ("" on disk).
                        raise RuntimeError(
                            "The project was removed while its queued job was being claimed.") from missing
                    break
                except ProjectBusyError:
                    # Another process held the project, so nothing was saved: the same
                    # rule. Any other failure can follow the commit and keeps the lease.
                    if lease_key:
                        sdk_runs.settle_lease(getattr(proj, "project_dir", ""), job.job_id)
                    raise
                except FileNotFoundError as exc:
                    if _project_file_exists(proj):
                        raise  # another file: it can follow the commit, so the lease stays
                    # The project was removed, so nothing was saved and nothing is left
                    # to return the job to.
                    if lease_key:
                        sdk_runs.settle_lease(getattr(proj, "project_dir", ""), job.job_id)
                    raise RuntimeError(
                        "The project was removed while its queued job was being claimed.") from exc
                from ..server.project_storage import hydrate_job
                return proj, hydrate_job(proj, job)
            else:
                return proj, None
        raise RuntimeError("Queue job claim conflicted with an editor save; retry the prompt.") from last_conflict

    def _mark_later_batch_jobs_failed(self, proj: TimelineProject, queue_job):
        batch_id = str(getattr(queue_job, "batch_id", "") or "")
        if not proj or not batch_id:
            return

        queue = getattr(proj, "generation_queue", []) or []
        failed_queue_index = None
        failed_job_id = str(getattr(queue_job, "job_id", "") or "")
        failed_batch_index = _coerce_int(getattr(queue_job, "batch_index", 0), 0)

        for idx, job in enumerate(queue):
            if job is queue_job or (failed_job_id and getattr(job, "job_id", "") == failed_job_id):
                failed_queue_index = idx
                break

        skip_error = f"Skipped after earlier batch failure ({failed_job_id or 'unknown job'})"
        for idx, job in enumerate(queue):
            if job is queue_job:
                continue
            if str(getattr(job, "batch_id", "") or "") != batch_id:
                continue
            if (getattr(job, "status", "pending") or "pending").lower() != "pending":
                continue

            job_batch_index = _coerce_int(getattr(job, "batch_index", 0), 0)
            is_later_chunk = job_batch_index > failed_batch_index
            if failed_queue_index is not None and idx > failed_queue_index:
                is_later_chunk = True
            if not is_later_chunk:
                continue

            job.status = "failed"
            job.error = skip_error
            job.progress = 0.0

    def _mark_queue_job_failed(self, proj: TimelineProject, queue_job, error_message: str):
        if not proj or not queue_job:
            return
        job_id = str(getattr(queue_job, "job_id", "") or "")
        last_conflict = None
        for _attempt in range(3):
            # Always a precondition, `""` included (see `_consume_queue_job`).
            base_modified_at = str(getattr(proj, "modified_at", "") or "")
            target = queue_job
            if job_id:
                target = next(
                    (job for job in (getattr(proj, "generation_queue", []) or []) if getattr(job, "job_id", "") == job_id),
                    queue_job,
                )
            target.status = "failed"
            target.error = str(error_message)
            target.progress = 0.0
            self._mark_later_batch_jobs_failed(proj, target)
            try:
                save_project(proj, expected_modified_at=base_modified_at)
                sdk_runs.settle_lease(getattr(proj, "project_dir", ""), target.job_id)
                return
            except ProjectVersionConflict as exc:
                last_conflict = exc
                try:
                    proj = load_project(proj.project_dir)
                except FileNotFoundError as missing:
                    sdk_runs.settle_lease(getattr(proj, "project_dir", ""), target.job_id)
                    raise RuntimeError(
                        "The project was removed before its failed job could be recorded.") from missing
            except ProjectBusyError as exc:
                last_conflict = exc  # nothing was saved: the same save again
            except FileNotFoundError as exc:
                if _project_file_exists(proj):
                    raise
                # The project was removed: there is no job left to mark, and the lease
                # must not outlive it.
                sdk_runs.settle_lease(getattr(proj, "project_dir", ""), target.job_id)
                raise RuntimeError(
                    "The project was removed before its failed job could be recorded.") from exc
        raise RuntimeError("Failed to mark queue job failed after concurrent editor saves.") from last_conflict

    @staticmethod
    def _project_aliases(proj: TimelineProject) -> list[str]:
        return project_event_aliases(proj)

    @staticmethod
    def _run_token(prompt, unique_id) -> str:
        node = prompt.get(str(unique_id)) if isinstance(prompt, dict) and unique_id not in (None, "") else None
        meta = node.get("_meta") if isinstance(node, dict) else None
        token = meta.get("sonder_run") if isinstance(meta, dict) else None
        return token.strip() if isinstance(token, str) else ""

    def _bind_run(self, proj: TimelineProject, prompt, unique_id) -> tuple[str, str]:
        """Bind this execution to its queue run; refuse a stale SDK token.

        Runs before anything is claimed or saved. Returns the trusted run key (empty
        when the prompt did not come through ComfyUI's queue) and the run token.
        """
        aliases = self._project_aliases(proj)
        key = sdk_runs.trusted_key_for_prompt(prompt)
        if key:
            sdk_runs.note_project(key, proj.project_dir, aliases)
        token = self._run_token(prompt, unique_id)
        if token:
            verdict = sdk_runs.claim_token(token, aliases, key)
            if verdict != sdk_runs.TOKEN_OK:
                raise RuntimeError(self._token_refusal(verdict))
        return key, token

    @staticmethod
    def _token_refusal(verdict: str) -> str:
        # A repeat within one prompt never gets here (run_once_per_prompt), so a
        # used token means the prompt itself was queued again.
        if verdict == sdk_runs.TOKEN_USED:
            return ("This Sonder App take already ran. Queuing its prompt again from ComfyUI "
                    "is not supported; Generate again in the Sonder App.")
        if verdict == sdk_runs.TOKEN_MISMATCH:
            return "This Sonder App take belongs to another project. Generate it from that project's Sonder App."
        # A finished run's token is forgotten, so re-queuing its prompt lands here too.
        return ("This Sonder App take is no longer known: its prompt was queued again from ComfyUI, "
                "its session ended, or it expired. Generate again in the Sonder App.")

    def execute(self, project, project_name, fps, width, height,
                scene_id="", selection_start=0, selection_end=0,
                pre_context_frames=0, post_context_frames=0,
                mask_pre_offset=0, mask_post_offset=0,
                prompt=None, unique_id=None, take_placement_mode="trimmed",
                take_placement_linked=True, take_placement_muted=False,
                render_cache_max_bytes=0, render_queue_active=True,
                take_fit_mode=DEFAULT_FIT_MODE, take_crop_position=DEFAULT_CROP_POSITION,
                take_keep_padding=False):
        # A repeat within one prompt must not claim the run token or a queue job
        # again, or hand downstream nodes a second project object. Outputs are
        # normalised once here, so every return path and the memo carry them.
        # fps, width and height can arrive from project.json as the other numeric
        # type; normalise_outputs makes every EXACT slot exactly its socket's type.
        # Only the cache pipeline's early run asks to defer the render and mix
        # (nodes/editor_media.py); any other call settles a slot still deferred
        # before it returns, so no node ever receives the marker.
        defer = editor_media.deferral_requested(unique_id)
        result = run_once_per_prompt(prompt, unique_id, "SonderEditor", lambda: normalise_outputs(SonderEditor, self._execute_once(
            project, project_name, fps, width, height,
            scene_id=scene_id, selection_start=selection_start, selection_end=selection_end,
            pre_context_frames=pre_context_frames, post_context_frames=post_context_frames,
            mask_pre_offset=mask_pre_offset, mask_post_offset=mask_post_offset,
            prompt=prompt, unique_id=unique_id, take_placement_mode=take_placement_mode,
            take_placement_linked=take_placement_linked, take_placement_muted=take_placement_muted,
            render_cache_max_bytes=render_cache_max_bytes, render_queue_active=render_queue_active,
            take_fit_mode=take_fit_mode, take_crop_position=take_crop_position,
            take_keep_padding=take_keep_padding, defer=defer,
        )))
        return result if defer else editor_media.settle_scheduled(prompt, unique_id, result)

    def _materialization_failed(self, proj, queue_job, consumed: bool, run_key: str, exc: BaseException) -> None:
        """A render or mix failed outside ``_execute_once`` (deferred, settled later in the run).

        An interrupt is not a failure, and a source changed mid-run leaves the
        claimed job to the run's release (pending). Any other failure marks a
        consumed job failed, as ``_execute_once`` does, but only while this run
        still leases it: a save that already completed the job is never undone.
        """
        model_management = _comfy_model_management()
        if not isinstance(exc, Exception) or _is_comfy_interrupt(exc, model_management):
            return
        if isinstance(exc, cache_identity.SourceChanged) or proj is None or queue_job is None or not consumed:
            return
        if not sdk_runs.holds_lease(getattr(proj, "project_dir", ""), getattr(queue_job, "job_id", ""), key=run_key):
            return
        try:
            self._mark_queue_job_failed(
                proj, queue_job,
                PROJECT_STORAGE_UNREADABLE_MESSAGE if isinstance(exc, ProjectStorageError) else str(exc))
        except Exception:
            logger.warning("Marking the queue job failed after a late render failure failed", exc_info=True)

    def _execute_once(self, project, project_name, fps, width, height,
                      scene_id="", selection_start=0, selection_end=0,
                      pre_context_frames=0, post_context_frames=0,
                      mask_pre_offset=0, mask_post_offset=0,
                      prompt=None, unique_id=None, take_placement_mode="trimmed",
                      take_placement_linked=True, take_placement_muted=False,
                      render_cache_max_bytes=0, render_queue_active=True,
                      take_fit_mode=DEFAULT_FIT_MODE, take_crop_position=DEFAULT_CROP_POSITION,
                      take_keep_padding=False, defer=False):
        base_dir = _get_projects_base_dir()
        execute_started_at = time.perf_counter()
        render_cache_requested = render_cache_max_bytes
        selection_start = max(0, _coerce_int(selection_start, 0))
        selection_end = max(0, _coerce_int(selection_end, 0))
        pre_context_frames = max(0, _coerce_int(pre_context_frames, 0))
        post_context_frames = max(0, _coerce_int(post_context_frames, 0))
        mask_pre_offset = max(0, _coerce_int(mask_pre_offset, 0))
        mask_post_offset = max(0, _coerce_int(mask_post_offset, 0))
        take_placement_mode = take_placement_mode if take_placement_mode in ("trimmed", "untrimmed") else "trimmed"
        take_placement_linked = self._coerce_bool(take_placement_linked, True)
        take_placement_muted = self._coerce_bool(take_placement_muted, False)
        take_keep_padding = self._coerce_bool(take_keep_padding, False)
        take_fit_mode = str(take_fit_mode or DEFAULT_FIT_MODE).strip().lower()
        if take_fit_mode not in FIT_MODES:
            take_fit_mode = DEFAULT_FIT_MODE
        take_crop_position = str(take_crop_position or DEFAULT_CROP_POSITION).strip().lower()
        if take_crop_position not in CROP_POSITIONS:
            take_crop_position = DEFAULT_CROP_POSITION
        render_cache_max_bytes = _coerce_int(render_cache_max_bytes, 0)
        if render_cache_max_bytes < -1 or render_cache_max_bytes > 9_007_199_254_740_991:
            render_cache_max_bytes = 0
        render_cache_active = render_cache_max_bytes != 0
        render_cache_budget = None if render_cache_max_bytes == -1 else render_cache_max_bytes
        render_queue_active = self._coerce_bool(render_queue_active, True)
        # What this execution runs (ComfyUI's queued output nodes and their
        # inputs). A partial run that leaves out a save peeks rather than takes a
        # queue job no save will complete. None (unknown) is the whole prompt.
        execution_scope = run_scope.for_prompt(prompt)
        demanded_output_slots = self._referenced_output_slots(prompt, unique_id, execution_scope)
        demand_unknown = demanded_output_slots is None
        render_explicitly_needed = (
            demand_unknown
            or self.OUTPUT_SLOTS["rendered_frames"] in demanded_output_slots
        )
        guide_bundle_needed = demand_unknown or bool(
            {
                self.OUTPUT_SLOTS["guide_images"],
                self.OUTPUT_SLOTS["guide_idx"],
                self.OUTPUT_SLOTS["guide_strengths"],
            }
            & set(demanded_output_slots)
        )
        audio_needed = demand_unknown or self.OUTPUT_SLOTS["audio"] in demanded_output_slots
        prompt_needed = (not demand_unknown
                         and self.OUTPUT_SLOTS["prompt"] in demanded_output_slots)
        color_correcting_save_reached = self._execution_reaches_color_correcting_save_video(
            prompt, unique_id, execution_scope
        )
        proj = None
        queue_job = None
        queue_job_consumed = False
        run_key = ""
        # ComfyUI checks for an interrupt only between nodes; the Editor checks
        # at its own stages and inside the render and audio mix.
        interrupt = _ComfyInterruptSignal(_comfy_model_management())

        try:
            # Before a project is created or a Sonder App run token is consumed.
            interrupt.raise_if_set()
            # --- Load or create project ---
            if project == CREATE_NEW:
                proj = create_project(
                    name=project_name,
                    fps=fps,
                    width=int(width),
                    height=int(height),
                    base_dir=base_dir,
                )
            else:
                project_dir = _resolve_project_choice_dir(base_dir, project)
                # The read gate (Run Marks the Cutoff): a run stamped with pending
                # edits waits here until this project's pre-cutoff edits committed,
                # and fails if one did not. It holds nothing; no stamp costs a lookup.
                run_cutoff.await_read(
                    prompt, lambda: _executing_prompt_id(prompt), unique_id, project_dir, interrupt,
                    stage=lambda left: _note_run_feedback("note_waiting", prompt, unique_id, left))
                proj = load_project(project_dir)

            proj_fps = proj.fps
            proj_w, proj_h = proj.resolution
            execution_base_modified_at = getattr(proj, "modified_at", "")

            run_key, run_token = self._bind_run(proj, prompt, unique_id)
            run_key = run_key or ""
            terminal_save_reached = self._execution_reaches_terminal_save(prompt, unique_id, execution_scope)
            unmarked_save_reached = self._execution_targets_unmarked_save(prompt, unique_id, execution_scope)
            queue_length = len(getattr(proj, "generation_queue", []) or [])
            queue_job_mode = ""
            # Before a claim, so an interrupted run never saves one only to return it.
            interrupt.raise_if_set()
            if render_queue_active and terminal_save_reached:
                if not run_key:
                    logger.warning(
                        "Claiming a queue job without a queue-hook run key; it is not leased, "
                        "so only the next consume can reset it if this run fails.")
                self._run_lease_key = run_key
                try:
                    proj, queue_job = self._consume_queue_job(proj)
                finally:
                    self._run_lease_key = ""
                queue_job_consumed = queue_job is not None
                queue_job_mode = "consume" if queue_job else ""
                if run_token and queue_job is not None:
                    sdk_runs.note_token_job(run_token, queue_job.job_id)
                if queue_job is not None:
                    # Every run, not only SDK tokens: the release names the job it took.
                    sdk_runs.note_claimed_job(run_key, queue_job.job_id)
            elif render_queue_active:
                # Peek the queued snapshot for any non-consume queue-active case,
                # including when no save node is wired (e.g. preview/show-any-only
                # quick tests). Peek renders the queued range without claiming,
                # completing, or otherwise mutating the job or the project.
                queue_job = self._peek_queue_job(proj)
                queue_job_mode = "peek" if queue_job else ""
            if queue_job is not None:
                # Before the render, so the run's notification names the job from its first frame.
                _note_run_feedback("note_job", prompt, unique_id, queue_job, queue_job_mode)
            # After a claim, the run's release returns the leased job to pending.
            interrupt.raise_if_set()
            snapshot_version = self._queue_snapshot_version(queue_job)
            if queue_job:
                execution_base_modified_at = getattr(queue_job, "base_modified_at", "") or getattr(proj, "modified_at", "")
            if queue_job:
                scene_id = queue_job.scene_id or scene_id
                selection_start = max(0, _coerce_int(getattr(queue_job, "selection_start", 0), 0))
                selection_end = max(0, _coerce_int(getattr(queue_job, "selection_end", 0), 0))
                pre_context_frames = max(0, _coerce_int(getattr(queue_job, "pre_context_frames", 0), 0))
                post_context_frames = max(0, _coerce_int(getattr(queue_job, "post_context_frames", 0), 0))
                mask_pre_offset = max(0, _coerce_int(getattr(queue_job, "mask_pre_offset", 0), 0))
                mask_post_offset = max(0, _coerce_int(getattr(queue_job, "mask_post_offset", 0), 0))
            logger.info(
                "execute begin: scene_id=%s selection=%d-%d terminal_save=%s unmarked_save=%s "
                "render_cache_requested=%r render_cache_max_bytes=%d render_cache_active=%s "
                "render_queue_active=%s "
                "queue_length=%d queue_job_mode=%s queue_job_id=%s snapshot_range=%s-%s",
                scene_id or "",
                selection_start,
                selection_end,
                terminal_save_reached,
                unmarked_save_reached,
                render_cache_requested,
                render_cache_max_bytes,
                render_cache_active,
                render_queue_active,
                queue_length,
                queue_job_mode,
                getattr(queue_job, "job_id", "") if queue_job else "",
                getattr(queue_job, "selection_start", "") if queue_job else "",
                getattr(queue_job, "selection_end", "") if queue_job else "",
            )

            # --- Find active scene ---
            scene = None
            if scene_id:
                scene = proj.get_scene(scene_id)

            if queue_job and not scene:
                raise RuntimeError(f"Queued scene not found: {scene_id}")

            # New queue jobs freeze scene-level overrides even when the live scene changes.
            if scene and queue_job and snapshot_version > 0:
                scene = copy.deepcopy(scene)
                scene.width = max(0, _coerce_int(getattr(queue_job, "scene_width", 0), 0))
                scene.height = max(0, _coerce_int(getattr(queue_job, "scene_height", 0), 0))
                try:
                    scene.fps = max(0.0, float(getattr(queue_job, "scene_fps", 0.0) or 0.0))
                except (TypeError, ValueError):
                    scene.fps = 0.0

            # --- Scene-level overrides (resolution + fps) ---
            if scene and scene.width > 0:
                proj_w = scene.width
            if scene and scene.height > 0:
                proj_h = scene.height
            if scene and hasattr(scene, "fps") and scene.fps > 0:
                proj_fps = scene.fps

            # --- If no scene, return defaults ---
            if not scene:
                self._log_output_demand(
                    demanded_output_slots,
                    render_needed=False,
                    guide_bundle_needed=False,
                    audio_needed=False,
                    implicit_render_reason="no_scene",
                )
                logger.info(
                    "execute end: scene_id=%s frames=%d duration=%.2fs",
                    scene_id or "",
                    0,
                    time.perf_counter() - execute_started_at,
                )
                return self._empty_execute_result(
                    proj,
                    proj_fps,
                    proj_w,
                    proj_h,
                    demanded_output_slots=demanded_output_slots,
                )

            # --- Determine render range ---
            # If selection is set, use it; otherwise render the full scene
            if selection_end > selection_start:
                render_start = selection_start
                render_end = selection_end
                if queue_job:
                    render_end = min(render_end, scene.duration_frames)
                    if render_end <= render_start:
                        raise RuntimeError(
                            f"Queued selection is outside scene bounds: {selection_start}-{selection_end}"
                        )
            else:
                if queue_job:
                    raise RuntimeError(
                        f"Queued selection has zero or invalid range: {selection_start}-{selection_end}"
                    )
                render_start = 0
                render_end = scene.duration_frames
                if render_end <= 0:
                    self._log_output_demand(
                        demanded_output_slots,
                        render_needed=False,
                        guide_bundle_needed=False,
                        audio_needed=False,
                        implicit_render_reason="zero_duration",
                    )
                    return self._empty_execute_result(
                        proj,
                        proj_fps,
                        proj_w,
                        proj_h,
                        demanded_output_slots=demanded_output_slots,
                    )

            # --- Context frame expansion (asymmetric pre/post) ---
            # generation_start/end = the actual new frames to generate (original selection)
            # context extends the render range to include surrounding frames for temporal consistency
            generation_start = render_start
            generation_end = render_end
            template_id = self._execution_template_id(proj, queue_job)
            frame_constraint = self._execution_frame_constraint(proj, queue_job)

            # Independent snaps for the four sections — mask offsets do NOT inflate the
            # rendered tensor (the bug fixed here). The LTX +1 (offset=1) lives once at
            # the start of the total tensor and is carried by `actual_pre` when pre > 0,
            # or by a constraint-valid generation length when pre == 0. Exact semantic
            # ranges may instead carry the difference as `frame_count_padding`. Post
            # never carries the +1. Mask offsets snap to the valid grid-difference
            # set within their context cap — they only choose which already-rendered
            # frames are masked, not how many frames get rendered.
            #
            # Scene-edge fallback: when expansion can't reach the next grid value
            # because of scene bounds, expansion is skipped (all-or-nothing) and the
            # `_snap_pixel_to_constraint` helper below fires on the mask boundary as a
            # last resort. In the common case the helper is a no-op since boundaries
            # are already on grid by construction.
            requested_mask_pre_offset = mask_pre_offset
            requested_mask_post_offset = mask_post_offset
            execution_window = resolve_execution_window(
                scene_duration=scene.duration_frames,
                selection_start=generation_start,
                selection_end=generation_end,
                pre_context_frames=pre_context_frames,
                post_context_frames=post_context_frames,
                mask_pre_offset=mask_pre_offset,
                mask_post_offset=mask_post_offset,
                frame_constraint=frame_constraint,
            )
            actual_pre = execution_window["actual_pre"]
            actual_post = execution_window["actual_post"]
            mask_pre_offset = execution_window["mask_pre_offset"]
            mask_post_offset = execution_window["mask_post_offset"]
            render_start = execution_window["render_start"]
            render_end = execution_window["render_end"]
            context_start = render_start
            context_end = render_end
            source_frame_count = execution_window["source_frame_count"]
            target_frame_count = execution_window["frame_count"]
            frame_count = target_frame_count
            frame_count_padding = execution_window["frame_count_padding"]
            logger.info(
                "render frame plan: scene_id=%s template=%s constraint=%s source_frames=%d padded_frames=%d padding=%d",
                scene.scene_id,
                template_id,
                frame_constraint or "none",
                source_frame_count,
                target_frame_count,
                frame_count_padding,
            )

            # Mask times - seconds offset within the output tensor for downstream temporal masks.
            # Boundaries are snapped outward to the active template's frame constraint grid
            # (start floors, end ceils) so latent maskers like LTXVAudioVideoMask include the
            # full requested generation region without dropping the straddling boundary latent.
            # The grid padding sits at the tensor tail after post-context, so the mask reaches it
            # only when it already covers the last real frame; otherwise it stops at Mask Post.
            mask_start_pixel = generation_start - context_start - mask_pre_offset
            mask_end_pixel = generation_end - context_start + mask_post_offset
            mask_start_pixel = max(0, self._snap_pixel_to_constraint(mask_start_pixel, frame_constraint, "start"))
            mask_end_pixel = self._snap_pixel_to_constraint(mask_end_pixel, frame_constraint, "end")
            if mask_end_pixel >= source_frame_count:
                mask_end_pixel = target_frame_count
            mask_end_pixel = min(mask_end_pixel, target_frame_count)
            mask_start_time = mask_start_pixel / proj_fps if proj_fps > 0 else 0.0
            mask_end_time = mask_end_pixel / proj_fps if proj_fps > 0 else 0.0

            drift_step = 1
            if isinstance(frame_constraint, dict):
                drift_step = max(1, _coerce_int(frame_constraint.get("step"), 1))
            implicit_drift_render = False
            if color_correcting_save_reached and not render_explicitly_needed:
                reference_indices = select_context_reference_indices(
                    frame_count=target_frame_count,
                    source_frame_count=source_frame_count,
                    mask_start_frame=mask_start_pixel,
                    mask_end_frame=mask_end_pixel,
                    step=drift_step,
                )
                implicit_drift_render = len(reference_indices) >= DRIFT_MIN_REFERENCE_FRAMES
            render_needed = render_explicitly_needed or implicit_drift_render
            self._log_output_demand(
                demanded_output_slots,
                render_needed=render_needed,
                guide_bundle_needed=guide_bundle_needed,
                audio_needed=audio_needed,
                implicit_render_reason="color_drift_reference" if implicit_drift_render else "",
            )

            # What this run renders, for its notification's receipt: before any frame.
            _note_run_feedback("note_window", prompt, unique_id, {
                "scene_id": scene.scene_id, "scene_name": getattr(scene, "name", "") or "",
                "generation_start": generation_start, "generation_end": generation_end,
                "render_start": render_start, "render_end": render_end,
                "frame_count": frame_count, "frame_count_padding": frame_count_padding,
                "source_frame_count": source_frame_count, "fps": float(proj_fps or 0.0),
                "queue": queue_job_mode or "live",
            }, project_event_aliases(proj))

            # --- Render composited frames ---
            # The render and the audio mix are plans (nodes/editor_media.py): built
            # here from the live scene, materialized from their recipe. Without
            # deferral each is materialized right where it always ran.
            frames_slot = self.OUTPUT_SLOTS["rendered_frames"]
            audio_slot = self.OUTPUT_SLOTS["audio"]
            run_proj, run_scene = proj, scene
            published: dict = {}
            stash_args = {}

            def materialize_frames(request):
                # The window, cache flag and padding come from the request (rebuilt from
                # the recipe JSON when there is one), never from this call's locals.
                if request is not None:
                    start, end = request.start, request.end
                    use_cache, padding = request.use_cache, request.padding_target
                else:
                    start, end = render_start, render_end
                    use_cache = render_cache_active
                    padding = target_frame_count if frame_count_padding > 0 else 0
                interrupt.raise_if_set()
                render_started_at = time.perf_counter()
                _note_run_feedback("note_stage", prompt, unique_id, "rendering")
                logger.info("render start: scene_id=%s range=%d-%d", run_scene.scene_id, start, end)
                logger.info("render stage=rendering scene_id=%s frames=%d elapsed=%.2fs",
                            run_scene.scene_id, end - start,
                            render_started_at - execute_started_at)
                progress_bar = _RenderProgressBar(interrupt.model_management)
                try:
                    frames = self._render_scene_frames(
                        run_proj,
                        run_scene,
                        start,
                        end,
                        use_cache=use_cache,
                        cache_max_bytes=render_cache_budget,
                        cancel_event=interrupt,
                        progress=progress_bar,
                        request=request,
                    )
                except TimelineRenderCancelled as cancelled:
                    interrupt.raise_cancelled(cancelled)
                if padding > 0:
                    frames = self._pad_image_batch_to_frame_count(frames, padding)
                progress_bar.finish(end - start)
                logger.info(
                    "render end: scene_id=%s frames=%d duration=%.2fs",
                    run_scene.scene_id,
                    int(frames.shape[0]) if torch.is_tensor(frames) and frames.ndim else 0,
                    time.perf_counter() - render_started_at,
                )
                return frames

            def settled(slot, value):
                # A deferred render settled later in the run (from ComfyUI's cache or
                # rendered): its drift reference joins the context published below,
                # before any node can read it.
                if slot != frames_slot or not stash_args:
                    return
                try:
                    published[DRIFT_STASH_CONTEXT_KEY] = build_context_reference_stash(value, **stash_args)
                except Exception as e:
                    logger.warning("color drift stash failed: scene_id=%s error=%s", run_scene.scene_id, e)

            pending = editor_media.PendingMedia(
                key=run_key, call_key=prompt_call_key(unique_id) if defer else "", deferred=bool(defer),
                on_accept=settled if defer else None,
                on_failure=lambda exc: self._materialization_failed(
                    run_proj, queue_job, queue_job_consumed, run_key, exc))
            if render_needed:
                pending.add(frames_slot, editor_media.frames_plan(
                    proj, scene, render_start, render_end, use_cache=render_cache_active,
                    padding_target=target_frame_count if frame_count_padding > 0 else 0,
                    materialize=materialize_frames))
                # A render only the drift reference needs is never deferred: nothing
                # consumes the frames, so nothing could reuse them.
                if defer and render_explicitly_needed and pending.can_defer(frames_slot):
                    rendered_frames = editor_media.DEFERRED
                else:
                    rendered_frames = pending.value(frames_slot)
            else:
                rendered_frames = self._minimal_image_output()
            interrupt.raise_if_set()
            logger.info("render stage=preparing_inputs scene_id=%s elapsed=%.2fs",
                        scene.scene_id, time.perf_counter() - execute_started_at)
            _note_run_feedback("note_stage", prompt, unique_id, "preparing_inputs")

            # --- Gather guide frames within render range ---
            guide_images = []
            guide_indices = []
            guide_strengths = []
            guide_frames = list(scene.guide_frames)
            guide_track_hidden = bool(getattr(getattr(scene, "guide_track_config", None), "hidden", False))
            if queue_job and snapshot_version > 0:
                guide_frames = []
                for guide_index, guide in enumerate(getattr(queue_job, "guide_frame_snapshots", []) or []):
                    if not isinstance(guide, dict):
                        continue
                    guide_data = dict(guide)
                    guide_data["guide_id"] = str(guide_data.get("guide_id") or f"legacy-guide-{guide_index}")
                    guide_frames.append(GuideFrame.from_dict(guide_data))
                guide_track_hidden = False

            proj_metadata = getattr(proj, "metadata", None)
            proj_metadata = proj_metadata if isinstance(proj_metadata, dict) else {}
            auto_offset_enabled = proj_metadata.get("guide_collision_auto_offset", True) is not False
            if queue_job:
                job_params = getattr(queue_job, "params", {}) or {}
                if isinstance(job_params, dict) and "guide_collision_auto_offset" in job_params:
                    auto_offset_enabled = job_params.get("guide_collision_auto_offset") is not False

            structural_guides = []
            guide_identity_by_object = {}
            seen_guide_ids = set()
            for guide_index, guide in enumerate(guide_frames):
                idx = _coerce_int(getattr(guide, "frame_index", 0), 0)
                if idx == -1:
                    idx = scene.duration_frames - 1
                if not (render_start <= idx < render_end):
                    continue
                asset = proj.get_asset(getattr(guide, "asset_id", ""))
                if asset is None:
                    continue
                asset_path = resolve_existing_project_path(
                    proj, asset.path,
                    purpose=f"guide asset {getattr(asset, 'asset_id', '') or '(unknown)'}",
                )
                if not asset_path or not os.path.isfile(asset_path):
                    continue
                guide_id = str(getattr(guide, "guide_id", "") or f"legacy-guide-{guide_index}")
                if guide_id in seen_guide_ids:
                    guide_id = f"{guide_id}#{guide_index}"
                    logger.warning("duplicate guide_id normalized for execution: %s", guide_id)
                seen_guide_ids.add(guide_id)
                guide_identity_by_object[id(guide)] = guide_id
                structural_guides.append({
                    "guide_id": guide_id,
                    "bridge_override_key": f"{getattr(guide, 'asset_id', '')}:{idx}",
                    "local_idx": idx - render_start,
                })

            structural_drivers = []
            driver_source = list(getattr(scene, "clips", []) or [])
            if queue_job and snapshot_version > 0:
                driver_source = [
                    ClipReference.from_dict(item)
                    for item in (getattr(queue_job, "driver_clip_snapshots", []) or [])
                    if isinstance(item, dict)
                ]
            for driver in driver_source:
                if getattr(driver, "role", "render") != "motion_driver":
                    continue
                span = driver_window_span(
                    getattr(driver, "timeline_start_frame", 0),
                    getattr(driver, "timeline_end_frame", 0),
                    render_start,
                    render_end,
                    frame_count_padding,
                )
                if span is None:
                    continue
                asset_lookup = getattr(proj, "asset_for_source_path", None)
                asset = asset_lookup(getattr(driver, "source_path", "") or "") if callable(asset_lookup) else None
                if asset is None or getattr(asset, "asset_type", "") != "video":
                    continue
                driver_path = resolve_existing_project_path(
                    proj, asset.path,
                    purpose=f"driver asset {getattr(asset, 'asset_id', '') or '(unknown)'}",
                )
                if not driver_path or not os.path.isfile(driver_path):
                    continue
                structural_drivers.append({
                    "clip_id": str(getattr(driver, "clip_id", "") or ""),
                    "lane_index": _coerce_int(getattr(driver, "track_index", 0)),
                    "local_idx": span["local_idx"],
                    "pixel_len": span["real_len"] + span["tail_len"],
                })

            guide_injection = resolve_guide_collisions(
                guides=structural_guides,
                drivers=structural_drivers,
                frame_count=target_frame_count,
                frame_constraint=frame_constraint,
                auto_offset_enabled=auto_offset_enabled,
            )
            guide_injection.update({
                "schema": "sonder_guide_injection_v1",
                "auto_offset_enabled": bool(auto_offset_enabled),
                "frame_constraint": dict(frame_constraint) if isinstance(frame_constraint, dict) else None,
                "frame_count": target_frame_count,
            })
            guide_entry_by_id = {
                entry.get("guide_id"): entry for entry in guide_injection.get("entries", [])
            }
            for entry in guide_injection.get("entries", []):
                if entry.get("collided") and auto_offset_enabled:
                    logger.info(
                        "guide auto-offset: guide=%s %s -> %s collider=%s",
                        entry.get("guide_id"), entry.get("original_local_idx"),
                        entry.get("effective_local_idx"), entry.get("collided_with"),
                    )
            if guide_injection.get("predicted_unresolved"):
                logger.warning(
                    "unresolved guide/driver coordinate collisions predicted: count=%s auto_offset=%s",
                    guide_injection.get("unresolved_collision_count", 0), auto_offset_enabled,
                )
            # Best-effort graph warning only. CSV outputs and Guides Bridge are
            # alternative injection paths; using both duplicates the actual
            # graph injection even though the logical guide manifest is stable.
            if isinstance(prompt, dict) and unique_id is not None:
                editor_id = str(unique_id)
                csv_guide_outputs_used = False
                guides_bridge_used = False
                for node_data in prompt.values():
                    if not isinstance(node_data, dict):
                        continue
                    inputs = node_data.get("inputs") or {}
                    if not isinstance(inputs, dict):
                        continue
                    for value in inputs.values():
                        if (
                            isinstance(value, (list, tuple)) and len(value) >= 2
                            and str(value[0]) == editor_id
                            and _coerce_int(value[1], -1) in {2, 3, 4}
                        ):
                            csv_guide_outputs_used = True
                    if str(node_data.get("class_type") or "") == "SonderGuidesBridgeStart":
                        project_link = inputs.get("project")
                        if (
                            isinstance(project_link, (list, tuple)) and len(project_link) >= 2
                            and str(project_link[0]) == editor_id
                        ):
                            guides_bridge_used = True
                if csv_guide_outputs_used and guides_bridge_used:
                    logger.warning(
                        "Both SonderEditor guide CSV outputs and SonderGuidesBridgeStart are wired; "
                        "these are alternative injection paths and duplicate guide injection is unsupported."
                    )

            if guide_bundle_needed:
                for guide in guide_frames:
                    if guide_track_hidden or getattr(guide, "muted", False):
                        continue
                    idx = guide.frame_index
                    if idx == -1:
                        idx = scene.duration_frames - 1

                    if render_start <= idx < render_end:
                        asset = proj.get_asset(guide.asset_id)
                        if asset:
                            asset_path = resolve_existing_project_path(
                                proj,
                                asset.path,
                                purpose=f"guide asset {getattr(asset, 'asset_id', '') or '(unknown)'}",
                            )
                            if os.path.isfile(asset_path):
                                interrupt.raise_if_set()
                                img = self._load_guide_image(
                                    asset_path, asset.asset_type, proj_w, proj_h,
                                    fit_mode=getattr(guide, "fit_mode", "pad_edge"),
                                    crop_position=getattr(guide, "crop_position", "center"),
                                    asset=asset,
                                )
                                if img is not None:
                                    guide_images.append(img)
                                    local_idx = idx - render_start
                                    entry = guide_entry_by_id.get(guide_identity_by_object.get(id(guide), ""))
                                    if entry and auto_offset_enabled:
                                        local_idx = _coerce_int(entry.get("effective_local_idx"), local_idx)
                                    guide_indices.append(str(local_idx))
                                    guide_strengths.append(f"{getattr(guide, 'strength', 1.0):.4f}")

                if guide_images:
                    guide_tensor = torch.stack(guide_images, dim=0)
                    indices_str = ",".join(guide_indices)
                    strengths_str = ",".join(guide_strengths)
                else:
                    guide_tensor = torch.zeros(1, proj_h, proj_w, 3, dtype=torch.float32)
                    indices_str = ""
                    strengths_str = ""
            else:
                guide_tensor = self._minimal_image_output()
                indices_str = ""
                strengths_str = ""

            # --- Get prompt for render range ---
            # Template-owned label policy plus the project delimiter govern live
            # composition; queued jobs use their frozen envelope instead.
            prompt_labels_on = False
            prompt_delimiter = "."
            prompt_threshold = 10.0
            reference_threshold = 0.0
            proj_metadata = getattr(proj, "metadata", None)
            if isinstance(proj_metadata, dict):
                prompt_delimiter = str(proj_metadata.get("prompt_section_delimiter", ".") or "")
                try:
                    prompt_threshold = float(proj_metadata.get("prompt_frame_threshold", 10.0) or 0.0)
                except (TypeError, ValueError):
                    prompt_threshold = 10.0
                try:
                    reference_threshold = float(
                        proj_metadata.get("reference_frame_threshold", 0.0) or 0.0)
                except (TypeError, ValueError):
                    reference_threshold = 0.0
            # A frozen job's params win, so an un-composed snapshot still uses
            # the channel template it was enqueued under.
            prompt_template = prompt_channel_templates.resolve_channel_template(
                proj_metadata, getattr(queue_job, "params", None) if queue_job else None)
            if queue_job:
                queue_params = getattr(queue_job, "params", None)
                if isinstance(queue_params, dict):
                    prompt_labels_on = queue_params.get("prompt_channel_labels", False) is True
            # Shot timestamps need the EFFECTIVE rate: a scene inheriting
            # project FPS stores 0.0, which would silently drop every stamp.
            prompt_fps = effective_scene_fps(proj, scene)
            prompt_warnings = []
            if queue_job:
                prompt_text = getattr(queue_job, "prompt", "")
                # The frozen compile's warnings: a source removed before enqueue
                # warns again when the job runs (Phase 3b).
                frozen_context = getattr(queue_job, "compiled_prompt_context", None)
                if isinstance(frozen_context, dict):
                    prompt_warnings = list(frozen_context.get("warnings") or [])
                if snapshot_version <= 0 and not prompt_text:
                    prompt_text = scene.get_prompt_for_range(
                        render_start, render_end,
                        labels_on=prompt_labels_on, delimiter=prompt_delimiter,
                        boundary_threshold_pct=prompt_threshold,
                        template=prompt_template, fps=prompt_fps)
            else:
                compile_for_execution = getattr(scene, "compile_for_execution", None)
                if callable(compile_for_execution):
                    compiled_prompt = compile_for_execution(
                        proj, render_start, render_end,
                        labels_on=prompt_labels_on, delimiter=prompt_delimiter,
                        boundary_threshold_pct=prompt_threshold,
                        reference_threshold_pct=reference_threshold,
                        template=prompt_template, fps=prompt_fps)
                else:
                    # Compatibility for lightweight third-party/test scene
                    # adapters; persisted Scene always owns the shared compiler.
                    compiled_prompt = {"prompt": scene.get_prompt_for_range(
                        render_start, render_end,
                        labels_on=prompt_labels_on, delimiter=prompt_delimiter,
                        boundary_threshold_pct=prompt_threshold,
                        template=prompt_template, fps=prompt_fps), "errors": []}
                prompt_text = compiled_prompt.get("prompt", "")
                prompt_warnings = list(compiled_prompt.get("warnings") or [])
                prompt_errors = list(compiled_prompt.get("errors") or [])
                if prompt_errors:
                    first = prompt_errors[0]
                    detail = f"{first.get('code', 'prompt_context_error')}: {first.get('message', 'Prompt Context compilation failed.')}"
                    if prompt_needed:
                        raise RuntimeError(f"Sonder live prompt refused — {detail}")
                    if demand_unknown:
                        logger.warning(
                            "Sonder live Prompt Context has blocking diagnostics; "
                            "output demand is unknown, so execution keeps the legacy "
                            "fail-open prompt string: %s", detail)
            # Chips left out because their Reference sources were removed: one
            # warning in this run's notice. Not when the prompt goes unused --
            # the Editor's prompt output and a Prompt Relay Bridge reading its
            # project are the two ways a run uses it.
            if (prompt_needed or demand_unknown
                    or self._execution_reaches_prompt_relay_bridge(prompt, unique_id, execution_scope)):
                _note_run_feedback("note_reference_sources_removed", prompt, unique_id,
                                   getattr(scene, "name", "") or "", prompt_warnings)

            # --- Audio grid: the template's encoder rate and crop block. Served at that
            # rate and padded to whole blocks, the stock VAE encode skips its resample and
            # its centre crop removes nothing, so encoded audio starts on the window's
            # first frame. Planned here, once, so the context can describe a deferred mix.
            audio_grid = None
            if audio_needed:
                grid_value = self._execution_audio_constraint(proj, queue_job)
                if grid_value is not None:
                    audio_grid = audio_grid_plan(
                        render_start, render_end, effective_scene_fps(proj, scene), grid_value,
                        frame_target=frame_count if frame_count_padding > 0 else 0)

            # --- Load audio from scene's audio tracks for the render range ---
            def materialize_audio(request):
                # As for the frames: the window, padding and grid come from the request.
                if request is not None:
                    start, end = request["start"], request["end"]
                    padding, pad_fps = request["padding_target"], request["pad_fps"]
                    grid = request.get("audio_grid")
                else:
                    start, end = render_start, render_end
                    padding, pad_fps = (frame_count if frame_count_padding > 0 else 0), proj_fps
                    grid = audio_grid
                interrupt.raise_if_set()
                try:
                    mixed = self._load_scene_audio(run_proj, run_scene, start, end,
                                                   cancel_event=interrupt, request=request,
                                                   **({"rate": grid["rate"]} if grid else {}))
                except MediaOperationCancelled as cancelled:
                    interrupt.raise_cancelled(cancelled)
                if grid:
                    return self._pad_audio_to_grid(mixed, grid)
                if padding > 0:
                    mixed = self._pad_audio_to_frame_count(mixed, padding, pad_fps)
                return mixed

            if audio_needed:
                pending.add(audio_slot, editor_media.audio_plan(
                    proj, scene, render_start, render_end,
                    padding_target=frame_count if frame_count_padding > 0 else 0, pad_fps=proj_fps,
                    materialize=materialize_audio, audio_grid=audio_grid))
                if defer and pending.can_defer(audio_slot):
                    audio = editor_media.DEFERRED
                else:
                    audio = pending.value(audio_slot)
            else:
                audio = self._minimal_audio_output()

            # --- Queue snapshots freeze take placement MODE and Keep padding;
            # linked/muted are live editing preferences resolved from the hidden
            # widgets at execution (user decision 2026-06-11 — never frozen per job). ---
            if queue_job:
                raw_mode = getattr(queue_job, "take_placement_mode", None)
                if raw_mode in ("trimmed", "untrimmed"):
                    take_placement_mode = raw_mode
                take_keep_padding = getattr(queue_job, "take_keep_padding", False) is True

            # Drift-correction reference: downsampled copies of the mask-protected
            # context frames, paired by index at save time (never persisted — the
            # `_` prefix is stripped by _public_execution_context).
            drift_stash = None
            interrupt.raise_if_set()
            stash_args.update(
                frame_count=frame_count,
                source_frame_count=source_frame_count,
                mask_start_frame=mask_start_pixel,
                mask_end_frame=mask_end_pixel,
                frame_constraint=frame_constraint,
            )
            if render_needed and not editor_media.is_deferred(rendered_frames):
                try:
                    drift_stash = build_context_reference_stash(rendered_frames, **stash_args)
                except Exception as e:
                    logger.warning("color drift stash failed: scene_id=%s error=%s", scene.scene_id, e)

            # Last check before this run's context is published to downstream nodes.
            interrupt.raise_if_set()
            # --- Attach execution context for downstream nodes (e.g., SonderSaveVideo Take mode) ---
            proj._execution_context = {
                "scene_id": scene.scene_id,
                "scene_name": scene.name,
                "_render_raster_hw": (proj_h, proj_w),
                "selection_start": generation_start,
                "selection_end": generation_end,
                "context_start": context_start,
                "context_end": context_end,
                "pre_context_frames": actual_pre,
                "post_context_frames": actual_post,
                "placement_fps": float(proj_fps),
                "requested_mask_pre_offset": requested_mask_pre_offset,
                "requested_mask_post_offset": requested_mask_post_offset,
                "actual_pre_context_frames": actual_pre,
                "actual_post_context_frames": actual_post,
                "mask_pre_offset": mask_pre_offset,
                "mask_post_offset": mask_post_offset,
                "mask_start_frame": mask_start_pixel,
                "mask_end_frame": mask_end_pixel,
                DRIFT_STASH_CONTEXT_KEY: drift_stash,
                "template_id": template_id,
                "frame_constraint": frame_constraint,
                "source_frame_count": source_frame_count,
                "frame_count": frame_count,
                "frame_count_padding": frame_count_padding,
                # The audio grid this run served Editor audio on (absent without one):
                # the AUDIO is `audio_sample_count` samples at `audio_sample_rate`, a whole
                # number of blocks, with `audio_grid_padding_samples` of mirrored tail
                # beyond the window and frame padding.
                **({"audio_constraint": {"rate": audio_grid["rate"], "block": audio_grid["block"]},
                    "audio_sample_rate": audio_grid["rate"],
                    "audio_sample_count": audio_grid["total_len"],
                    "audio_grid_padding_samples": audio_grid["grid_padding"]} if audio_grid else {}),
                "take_placement_mode": take_placement_mode,
                "take_keep_padding": take_keep_padding,
                "take_placement_linked": take_placement_linked,
                "take_placement_muted": take_placement_muted,
                "take_fit_mode": take_fit_mode,
                "take_crop_position": take_crop_position,
                "prompt": prompt_text,
                "guide_injection": guide_injection,
                # Consume-only completion handle for save nodes — do NOT set on peek
                "queue_job_id": queue_job.job_id if queue_job and queue_job_consumed else "",
                # Snapshot reference for read-only consumers (prompt relay bridge):
                # set on BOTH peek and consume. Peek runs (queue-active, no Sonder
                # terminal save) are the mainline relay workflow; keying off the
                # consume-only handle would silently resolve LIVE prompt state.
                "queue_job_ref_id": queue_job.job_id if queue_job else "",
                "base_modified_at": execution_base_modified_at,
            }
            if editor_media.is_deferred(rendered_frames) or editor_media.is_deferred(audio):
                # The settle writes the drift reference into this published context.
                published = proj._execution_context
                pending_registered = sdk_runs.remember_pending(run_key, pending.call_key, pending)
                if not pending_registered:
                    # No run record to keep it on: settle now, as the stock path would.
                    pending.deferred = False
                    pending.on_accept = None
                    if editor_media.is_deferred(rendered_frames):
                        rendered_frames = pending.value(frames_slot)
                        try:
                            published[DRIFT_STASH_CONTEXT_KEY] = build_context_reference_stash(
                                rendered_frames, **stash_args)
                        except Exception as e:
                            logger.warning("color drift stash failed: scene_id=%s error=%s", scene.scene_id, e)
                    if editor_media.is_deferred(audio):
                        audio = pending.value(audio_slot)
            # What this run actually rendered, for its observed outputs (Output
            # Views): the queued window when a job supplied it, never live state.
            try:
                run_outputs.note_editor_context(prompt, unique_id, {
                    "project_folder": os.path.basename(os.path.normpath(getattr(proj, "project_dir", "") or "")),
                    "scene_id": scene.scene_id,
                    "start_modified_at": execution_base_modified_at,
                    "fps": float(proj_fps or 0.0),
                    "generation_start": generation_start,
                    "generation_end": generation_end,
                    "render_start": render_start,
                    "render_end": render_end,
                    "actual_pre": actual_pre,
                    "actual_post": actual_post,
                    "frame_count": frame_count,
                    "frame_count_padding": frame_count_padding,
                    "source_frame_count": source_frame_count,
                    "mask_start_frame": mask_start_pixel,
                    "mask_end_frame": mask_end_pixel,
                    "queue": queue_job_mode or "live",
                    "queue_job_ref_id": queue_job.job_id if queue_job else "",
                }, content=lambda: view_timing.scene_content_record(
                    scene, fps=proj_fps, width=proj_w, height=proj_h, render_start=render_start, render_end=render_end,
                    driver_source=driver_source, guide_frames=guide_frames, guide_track_hidden=guide_track_hidden,
                    snapshot_window=((max(0, selection_start - pre_context_frames),
                                      min(scene.duration_frames, selection_end + post_context_frames))
                                     if queue_job and snapshot_version > 0 else None),
                    # The Driver Bridge reads a queued run's lane visibility from the job.
                    driver_configs=(list(getattr(queue_job, "driver_lane_configs", []) or [])
                                    if queue_job and snapshot_version > 0 else None),
                    # Read from the raw entries: GuideFrame.from_dict fills the defaults.
                    snapshot_guide_fit=bool(queue_job and snapshot_version > 0
                                            and _snapshot_guides_carry_fit(queue_job)),
                ))
            except Exception:
                logger.exception("Recording the executed editor context failed")
            logger.info(
                "execute end: scene_id=%s frames=%d duration=%.2fs",
                scene.scene_id,
                frame_count,
                time.perf_counter() - execute_started_at,
            )

            return (
                proj,
                rendered_frames,
                guide_tensor,
                indices_str,
                strengths_str,
                prompt_text,
                frame_count,
                proj_fps,
                proj_w,
                proj_h,
                audio,
                mask_start_time,
                mask_end_time,
            )
        except Exception as e:
            if _is_comfy_interrupt(e, interrupt.model_management):
                # A cancellation is not a failure: the run's release returns a
                # claimed job to pending. Expiry: only cores before ComfyUI 0.20
                # derive the interrupt from Exception; drop once 0.20 is required.
                raise
            logger.warning(
                "execute failed: scene_id=%s duration=%.2fs error=%s",
                scene_id or "",
                time.perf_counter() - execute_started_at,
                e,
            )
            if (proj is not None and queue_job is not None and queue_job_consumed
                    and not isinstance(e, cache_identity.SourceChanged)):
                # `GenerationJob.error` is a serialized field: it is written into
                # `project.json` and served by `GET /project/{id}/queue`. A path written
                # here is permanent — no later redaction reaches a value already on
                # disk — so this is the one transport where the shaping has to happen
                # before the write rather than at the response boundary.
                try:
                    self._mark_queue_job_failed(
                        proj, queue_job,
                        PROJECT_STORAGE_UNREADABLE_MESSAGE
                        if isinstance(e, ProjectStorageError) else str(e))
                except Exception:
                    # The run failed for `e`, whatever marking the job ran into; the
                    # run's release returns the job it still leases to pending.
                    logger.exception("Could not mark queue job %s failed", getattr(queue_job, "job_id", ""))
            raise

    def _render_scene_frames(self, proj: TimelineProject, scene: Scene,
                              render_start: int, render_end: int,
                              *, use_cache: bool = True,
                              cache_max_bytes: int | None = None,
                              cancel_event=None, progress=None, request=None) -> torch.Tensor:
        """Composite all visible video clips into frames for the given range.

        Returns (N, H, W, 3) float32 RGB tensor. Uses caching to skip
        re-rendering when the scene hasn't changed. With ``request``
        (``RenderRequest``) nothing is read from ``proj`` or ``scene``.
        """
        return render_scene_frames(
            proj,
            scene,
            render_start,
            render_end,
            use_cache=use_cache,
            cache_max_bytes=cache_max_bytes,
            cancel_event=cancel_event,
            progress=progress,
            request=request,
        )

    @staticmethod
    def _fit_frame_to_canvas(frame_bgr: np.ndarray, canvas_w: int, canvas_h: int,
                             mode: str = "pad_edge", crop_position: str = "center"):
        """Resize frame to fit canvas per fit mode (letterbox/edge-pad/cover/stretch).

        Returns:
            tuple: (canvas, (x_off, y_off, new_w, new_h)) — placed frame and content bounds.
        """
        frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        placed_rgb, bounds = fit_frame_to_canvas(frame_rgb, canvas_w, canvas_h,
                                                 mode=mode, crop_position=crop_position)
        return cv2.cvtColor(placed_rgb, cv2.COLOR_RGB2BGR), bounds

    def _load_guide_image(self, path: str, asset_type: str,
                          target_w: int, target_h: int,
                          fit_mode: str = "pad_edge", crop_position: str = "center",
                          asset=None) -> torch.Tensor | None:
        """Load an image file and return as (H, W, 3) float32 RGB tensor."""
        try:
            if asset_type == "video":
                interpretation = resolve_source_color_interpretation(asset, path)
                frame_rgb = decode_video_frame(path, 0, color_interpretation=interpretation)
                if frame_rgb is None:
                    cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG)
                    try:
                        if not cap.isOpened():
                            return None
                        ret, frame_bgr = cap.read()
                        if not ret:
                            return None
                        frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                        frame_rgb = apply_rgb_color_correction(
                            frame_rgb, color_correction_for_interpretation(interpretation)
                        )
                    finally:
                        cap.release()
            else:
                # Load image
                frame_bgr = cv2.imread(path, cv2.IMREAD_COLOR)
                if frame_bgr is None:
                    return None
                frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)

            rgb, _bounds = fit_frame_to_canvas(frame_rgb, target_w, target_h,
                                               mode=fit_mode, crop_position=crop_position)

            # Convert to float32 tensor
            tensor = torch.from_numpy(rgb.astype(np.float32) / 255.0)
            return tensor

        except Exception as e:
            logger.warning("Failed to load guide image %s: %s", path, e)
            return None

    def _load_scene_audio(self, proj: TimelineProject, scene: Scene,
                          sel_start: int, sel_end: int, *, cancel_event=None, request=None, rate=None) -> dict:
        """Use the same unbounded float mix and sample clock as timeline export.

        With ``request`` (resolved sources and rate) nothing is read from ``proj`` or ``scene``.
        ``rate`` (the audio grid's) mixes at that rate instead of the highest source rate.
        """
        from ..server.audio_pipeline import scene_audio_samples
        # `rate` only with a grid: a run without one calls the mixer exactly as before.
        extra = {"rate": rate} if rate else {}
        samples, sample_rate = scene_audio_samples(proj, scene, sel_start, sel_end, cancel_event=cancel_event,
                                                   request=request, **extra)
        return {"waveform": torch.from_numpy(samples).unsqueeze(0), "sample_rate": sample_rate}
