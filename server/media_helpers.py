from __future__ import annotations

from functools import lru_cache
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Iterable, Iterator

import cv2
import numpy as np

from .json_text import scrub

logger = logging.getLogger("sonder_editor")


class MediaOperationCancelled(RuntimeError):
    """Raised when a cooperative media operation is cancelled."""


class MediaProbeError(RuntimeError):
    """Raised when media metadata cannot be probed well enough to register safely."""


DEFAULT_SAVE_VIDEO_PRESET = "Compatible MP4"
CUSTOM_SAVE_VIDEO_PRESET = "Custom"
CUSTOM_OUTPUT_KIND_VIDEO = "Video File"
CUSTOM_OUTPUT_KIND_PNG_SEQUENCE = "PNG Sequence"
CUSTOM_OUTPUT_KIND_OPTIONS = [CUSTOM_OUTPUT_KIND_VIDEO, CUSTOM_OUTPUT_KIND_PNG_SEQUENCE]
CUSTOM_CONTAINER_OPTIONS = ["mp4", "mov", "mkv"]
CUSTOM_VIDEO_CODEC_OPTIONS = ["libx264", "libx265", "prores_ks", "ffv1"]
CUSTOM_PIX_FMT_OPTIONS = ["yuv420p", "yuv444p", "yuv422p10le", "gbrp"]
CUSTOM_ENCODER_PRESET_OPTIONS = [
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
]
CUSTOM_AUDIO_CODEC_OPTIONS = ["aac", "pcm_s16le", "flac", "none"]
DEFAULT_TENSOR_MODE = "round"
MIN_SAVE_VIDEO_ENCODE_TIMEOUT_SECONDS = 90
MAX_SAVE_VIDEO_ENCODE_TIMEOUT_SECONDS = 60 * 60

_PRESET_TIMEOUT_SECONDS_PER_MEGAPIXEL_FRAME = {
    "Compatible MP4": 0.35,
    "High Quality MP4": 0.5,
    "Editing Master MP4": 1.5,
    "ProRes 422 HQ": 0.6,
    "Lossless FFV1 (RGB)": 1.0,
}

_CUSTOM_ENCODER_PRESET_TIMEOUT_MULTIPLIER = {
    "ultrafast": 0.2,
    "superfast": 0.25,
    "veryfast": 0.35,
    "faster": 0.5,
    "fast": 0.65,
    "medium": 0.85,
    "slow": 1.0,
    "slower": 1.25,
    "veryslow": 1.5,
}

_CUSTOM_CODEC_TIMEOUT_BASE = {
    "libx264": 0.55,
    "libx265": 0.9,
    "prores_ks": 0.6,
    "ffv1": 1.0,
}

_PIX_FMT_TIMEOUT_MULTIPLIER = {
    "yuv420p": 1.0,
    "yuv444p": 1.25,
    "yuv422p10le": 1.2,
    "gbrp": 1.3,
}

SAVE_VIDEO_PRESET_ORDER = [
    "Compatible MP4",
    "High Quality MP4",
    "Editing Master MP4",
    "ProRes 422 HQ",
    "Lossless FFV1 (RGB)",
    CUSTOM_SAVE_VIDEO_PRESET,
]

# `-g` bounds in-clip seek cost. Without it x264 defaults to keyint=250 (~10.4 s at
# 24 fps), so a seek decodes from the last keyframe and costs time proportional to how
# far into the GOP it lands - measured 214 ms mean / 469 ms max on a 40 s export, versus
# 19/34 ms at `-g 48`. Delivery presets use 48 (2 s, the web convention); 24 measured
# only 11/19 ms, which is below one frame interval and not worth the extra 5% size.
# `-sc_threshold`/`-keyint_min` are deliberately NOT passed: `-g` already sets the
# maximum GOP and scene detection only inserts keyframes earlier, while `-sc_threshold`
# is a libx264 private option whose absence in a future build would fail every encode.
SAVE_VIDEO_PRESETS = {
    "Compatible MP4": {
        "extension": ".mp4",
        "tensor_mode": DEFAULT_TENSOR_MODE,
        "video_args": ["-c:v", "libx264", "-preset", "slow", "-crf", "18", "-pix_fmt", "yuv420p", "-g", "48", "-movflags", "+faststart"],
        "audio_args": ["-c:a", "aac", "-b:a", "192k"],
        "codec": "libx264",
        "pix_fmt": "yuv420p",
        "browser_preview_compatible": True,
        "description": "Browser-safe MP4 for everyday review and sharing with AAC 192 kb/s audio; BT.709 tagged.",
    },
    "High Quality MP4": {
        "extension": ".mp4",
        "tensor_mode": DEFAULT_TENSOR_MODE,
        "video_args": ["-c:v", "libx264", "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p", "-g", "48", "-movflags", "+faststart"],
        "audio_args": ["-c:a", "aac", "-b:a", "256k"],
        "codec": "libx264",
        "pix_fmt": "yuv420p",
        "browser_preview_compatible": True,
        "description": "Browser-safe MP4 with higher visual quality, larger files and AAC 256 kb/s audio; BT.709 tagged.",
    },
    "Editing Master MP4": {
        "extension": ".mp4",
        "tensor_mode": "round",
        # All-intra (`-g 1`): this is a round-trip master, so seeking is the point.
        # Every frame a keyframe makes seek cost constant (69 ms mean, 73 ms max, versus
        # 319/502 long-GOP) and removes the reference-chain and frame-reordering decode
        # burden that `-preset veryslow` otherwise imposes. Costs ~2.3x the file size.
        "video_args": ["-c:v", "libx264", "-preset", "veryslow", "-crf", "10", "-pix_fmt", "yuv444p", "-g", "1", "-movflags", "+faststart"],
        "audio_args": ["-c:a", "flac", "-bits_per_raw_sample", "24"],
        "codec": "libx264",
        "pix_fmt": "yuv444p",
        "browser_preview_compatible": False,
        "description": "MP4, H.264 CRF 10 all-intra, yuv444p, FLAC 24-bit audio, BT.709 tagged; recommended round-trip master. Browser/OS preview not guaranteed.",
    },
    "ProRes 422 HQ": {
        "extension": ".mov",
        "tensor_mode": "round",
        "video_args": ["-c:v", "prores_ks", "-profile:v", "3", "-pix_fmt", "yuv422p10le", "-vendor", "apl0", "-bits_per_mb", "8000"],
        "audio_args": ["-c:a", "pcm_s24le"],
        "codec": "prores_ks",
        "pix_fmt": "yuv422p10le",
        "browser_preview_compatible": False,
        "description": "Large editing handoff file with 10-bit ProRes video and 24-bit PCM audio; BT.709 tagged.",
    },
    "Lossless FFV1 (RGB)": {
        "extension": ".mkv",
        "tensor_mode": "round",
        "video_args": ["-c:v", "ffv1", "-level", "3", "-coder", "1", "-context", "1", "-g", "1", "-slices", "24", "-slicecrc", "1", "-pix_fmt", "gbrp"],
        "audio_args": ["-c:a", "flac", "-bits_per_raw_sample", "24"],
        "codec": "ffv1",
        "pix_fmt": "gbrp",
        "browser_preview_compatible": False,
        "description": "Lossless RGB archive/diagnostic output with 24-bit FLAC audio; very large files.",
    },
    CUSTOM_SAVE_VIDEO_PRESET: {
        "extension": ".mp4",
        "tensor_mode": DEFAULT_TENSOR_MODE,
        "codec": "",
        "pix_fmt": "",
        "browser_preview_compatible": False,
        "description": "Expert export controls for allowlisted video settings or PNG image sequences.",
    },
}

_FFMPEG_PATH: str | None = None
_FFPROBE_PATH: str | None = None


def transient_temp_dir() -> str:
    """Temp dir for transient export work files (the mux WAV). Never the project
    ``media/`` tree — files there get ffprobed by the editor's asset scan mid-life,
    racing their cleanup ``os.remove`` (WinError 32). Uses ComfyUI's temp dir, with
    a system-temp fallback when ``folder_paths`` is unavailable (e.g. unit tests)."""
    try:
        import folder_paths
        temp_dir = folder_paths.get_temp_directory()
    except Exception:
        import tempfile
        temp_dir = tempfile.gettempdir()
    os.makedirs(temp_dir, exist_ok=True)
    return temp_dir


def _first_existing_path(candidates: Iterable[str]) -> str:
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return ""


def _find_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if path:
        return path

    try:
        import imageio_ffmpeg

        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and os.path.isfile(path):
            return path
    except ImportError:
        logger.info("imageio-ffmpeg is not installed; falling back to local ffmpeg candidates.")
    except Exception:
        pass

    import sys

    python_dir = os.path.dirname(sys.executable)
    candidates = [
        os.path.join(python_dir, "ffmpeg.exe"),
        os.path.join(python_dir, "Scripts", "ffmpeg.exe"),
        os.path.join(python_dir, "..", "ffmpeg.exe"),
    ]
    try:
        import folder_paths

        comfy_base = folder_paths.base_path
        sm_data = os.path.dirname(os.path.dirname(comfy_base))
        candidates.extend([
            os.path.join(comfy_base, "ffmpeg.exe"),
            os.path.join(comfy_base, "ffmpeg", "ffmpeg.exe"),
            os.path.join(sm_data, "Assets", "ffmpeg", "ffmpeg.exe"),
            os.path.join(sm_data, "Assets", "ffmpeg", "bin", "ffmpeg.exe"),
        ])
    except Exception:
        pass

    site_binaries = os.path.join(python_dir, "Lib", "site-packages", "imageio_ffmpeg", "binaries")
    if os.path.isdir(site_binaries):
        for filename in os.listdir(site_binaries):
            lowered = filename.lower()
            if "ffmpeg" in lowered and "ffprobe" not in lowered:
                candidates.append(os.path.join(site_binaries, filename))
    candidates.extend([
        r"C:\ffmpeg\bin\ffmpeg.exe",
        os.path.expanduser(r"~\ffmpeg\bin\ffmpeg.exe"),
    ])
    return _first_existing_path(candidates)


@lru_cache(maxsize=8)
def require_audio_ffmpeg(path: str) -> str:
    """Supported audio floor: FFmpeg 7.0 (libavformat 61), including development builds."""
    try:
        result = subprocess.run([path, "-version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=10)
        match = re.search(r"libavformat\s+(\d+)\.", result.stdout or "")
        if result.returncode == 0 and match and int(match.group(1)) >= 61:
            return path
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not verify FFmpeg 7.0 or newer at '{path}': {exc}") from exc
    raise RuntimeError(f"Audio processing requires FFmpeg 7.0 or newer; update the selected binary '{path}' and restart ComfyUI")


def get_ffmpeg_path() -> str:
    global _FFMPEG_PATH
    if _FFMPEG_PATH is None:
        _FFMPEG_PATH = _find_ffmpeg()
    if not _FFMPEG_PATH:
        raise RuntimeError(
            "FFmpeg is not available. Install this custom node's requirements "
            "(including imageio-ffmpeg) or add ffmpeg to PATH."
        )
    return _FFMPEG_PATH


def _find_ffprobe() -> str:
    path = shutil.which("ffprobe")
    if path:
        return path
    ffmpeg = get_ffmpeg_path()
    candidates = []
    if ffmpeg and ffmpeg != "ffmpeg":
        suffix = ".exe" if os.name == "nt" else ""
        candidates.append(os.path.join(os.path.dirname(ffmpeg), f"ffprobe{suffix}"))
    return _first_existing_path(candidates) or "ffprobe"


def get_ffprobe_path() -> str:
    global _FFPROBE_PATH
    if _FFPROBE_PATH is None:
        _FFPROBE_PATH = _find_ffprobe()
    return _FFPROBE_PATH


_TIMECODE_RE = re.compile(r"(?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2}(?:\.\d+)?)")
_DURATION_RE = re.compile(r"Duration:\s*(?P<value>N/A|\d+:\d{2}:\d{2}(?:\.\d+)?)")
_PROGRESS_TIME_RE = re.compile(r"time=(?P<value>\d+:\d{2}:\d{2}(?:\.\d+)?)")
_FRAME_RE = re.compile(r"frame=\s*(?P<value>\d+)")
_VIDEO_SIZE_RE = re.compile(r"(?P<w>\d{2,6})x(?P<h>\d{2,6})(?:\s|,|\[)")
_FPS_RE = re.compile(r"(?P<fps>\d+(?:\.\d+)?)\s*fps\b")


def _finite_positive(value) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _finite_positive_int(value) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _finite_positive_float(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _parse_fraction(value) -> float:
    text = str(value or "").strip()
    if not text or text == "0/0":
        return 0.0
    if "/" in text:
        try:
            left, right = text.split("/", 1)
            numerator = float(left)
            denominator = float(right)
            return numerator / denominator if denominator else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            return 0.0
    return _finite_positive_float(text)


def _timecode_seconds(value: str) -> float:
    match = _TIMECODE_RE.search(str(value or ""))
    if not match:
        return 0.0
    hours = int(match.group("h"))
    minutes = int(match.group("m"))
    seconds = float(match.group("s"))
    return hours * 3600.0 + minutes * 60.0 + seconds


def _duration_from_ffmpeg_text(text: str) -> float:
    match = _DURATION_RE.search(str(text or ""))
    if match and match.group("value") != "N/A":
        duration = _timecode_seconds(match.group("value"))
        if duration > 0:
            return duration
    progress = _PROGRESS_TIME_RE.findall(str(text or ""))
    if progress:
        duration = _timecode_seconds(progress[-1])
        if duration > 0:
            return duration
    return 0.0


def _run_text_command(cmd: list[str], *, timeout: int | float = 30) -> subprocess.CompletedProcess | None:
    # ffmpeg/ffprobe write UTF-8. Without an explicit encoding Windows decodes
    # as cp1252, and a byte cp1252 leaves undefined (a curly quote's 0x9D)
    # kills the reader thread: the output comes back None and nothing raises.
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception as exc:
        logger.debug("media probe command unavailable (%s): %s", cmd[0] if cmd else "", exc)
        return None


def _ffprobe_json(path: str, entries: str, *, select_streams: str = "") -> dict:
    cmd = [get_ffprobe_path(), "-v", "error"]
    if select_streams:
        cmd += ["-select_streams", select_streams]
    cmd += ["-show_entries", entries, "-of", "json", str(path)]
    result = _run_text_command(cmd, timeout=30)
    if not result or result.returncode != 0 or not (result.stdout or "").strip():
        return {}
    try:
        return json.loads(result.stdout or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _ffmpeg_input_text(path: str) -> str:
    result = _run_text_command([get_ffmpeg_path(), "-hide_banner", "-i", str(path)], timeout=30)
    if not result:
        return ""
    return f"{result.stdout or ''}\n{result.stderr or ''}"


def _ffmpeg_decode_null_text(path: str, *, stream: str = "", timeout: int | float = 120) -> tuple[int, str]:
    cmd = [get_ffmpeg_path(), "-hide_banner", "-i", str(path)]
    if stream:
        cmd += ["-map", stream]
    cmd += ["-f", "null", "-"]
    result = _run_text_command(cmd, timeout=timeout)
    if not result:
        return 1, ""
    return int(result.returncode or 0), f"{result.stdout or ''}\n{result.stderr or ''}"


def _mutagen_audio_metadata(path: str) -> tuple[float, int]:
    try:
        from mutagen import File as MutagenFile

        mf = MutagenFile(path)
        info = getattr(mf, "info", None) if mf is not None else None
        duration = _finite_positive_float(getattr(info, "length", 0.0))
        sample_rate = _finite_positive_int(getattr(info, "sample_rate", 0))
        if duration > 0:
            return duration, sample_rate
    except Exception as exc:
        logger.debug("mutagen audio probe failed for %s: %s", path, exc)
    return 0.0, 0


def probe_audio_metadata(path: str) -> dict:
    duration, sample_rate = _mutagen_audio_metadata(path)
    if duration > 0 and sample_rate > 0:
        return {"duration_sec": duration, "sample_rate": sample_rate}
    data = _ffprobe_json(path, "stream=sample_rate,duration:format=duration", select_streams="a:0")
    stream = next(iter(data.get("streams", []) or []), {})
    duration = (_finite_positive_float(stream.get("duration"))
                or _finite_positive_float((data.get("format", {}) or {}).get("duration")) or duration)
    sample_rate = _finite_positive_int(stream.get("sample_rate")) or sample_rate
    if duration <= 0 or sample_rate <= 0:
        text = _ffmpeg_input_text(path)
        duration = duration or _duration_from_ffmpeg_text(text)
        match = re.search(r"Audio:[^\r\n]*?([0-9]+) Hz", text)
        if match:
            sample_rate = int(match.group(1))
    if duration <= 0:
        _returncode, text = _ffmpeg_decode_null_text(path, stream="0:a:0", timeout=120)
        duration = _duration_from_ffmpeg_text(text)
    if duration <= 0 or sample_rate <= 0:
        raise MediaProbeError(f"Could not probe usable audio duration and sample rate for {os.path.basename(path)}")
    return {"duration_sec": duration, "sample_rate": sample_rate}



def probe_audio_duration(path: str) -> float:
    return float(probe_audio_metadata(path).get("duration_sec", 0.0) or 0.0)


def _opencv_video_metadata(path: str) -> dict:
    cap = cv2.VideoCapture(str(path))
    try:
        if not cap.isOpened():
            return {}
        width = _finite_positive_int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = _finite_positive_int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        frame_count = _finite_positive_int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = _finite_positive_float(cap.get(cv2.CAP_PROP_FPS))
        duration = (frame_count / fps) if frame_count > 0 and fps > 0 else 0.0
        if width > 0 and height > 0 and frame_count > 0 and fps > 0 and duration > 0:
            return {
                "width": width,
                "height": height,
                "frame_count": frame_count,
                "fps": fps,
                "duration_sec": duration,
            }
    finally:
        cap.release()
    return {}


def _ffprobe_video_metadata(path: str) -> dict:
    data = _ffprobe_json(
        path,
        "stream=width,height,avg_frame_rate,r_frame_rate,nb_frames,duration,pix_fmt,color_space,color_transfer,color_primaries,color_range:format=duration",
        select_streams="v:0",
    )
    stream = next(iter(data.get("streams", []) or []), {})
    fmt = data.get("format", {}) or {}
    width = _finite_positive_int(stream.get("width"))
    height = _finite_positive_int(stream.get("height"))
    fps = _parse_fraction(stream.get("avg_frame_rate")) or _parse_fraction(stream.get("r_frame_rate"))
    duration = _finite_positive_float(stream.get("duration")) or _finite_positive_float(fmt.get("duration"))
    frame_count = _finite_positive_int(stream.get("nb_frames"))
    if frame_count <= 0 and duration > 0 and fps > 0:
        frame_count = max(1, int(round(duration * fps)))
    if duration <= 0 and frame_count > 0 and fps > 0:
        duration = frame_count / fps
    if width > 0 and height > 0 and frame_count > 0 and fps > 0 and duration > 0:
        metadata = {
            "width": width,
            "height": height,
            "frame_count": frame_count,
            "fps": fps,
            "duration_sec": duration,
        }
        metadata.update(_color_fields_from_probe_values(stream))
        return metadata
    return {}


def _ffmpeg_video_metadata(path: str) -> dict:
    returncode, text = _ffmpeg_decode_null_text(path, stream="0:v:0", timeout=180)
    if returncode != 0 and not text:
        return {}

    video_line = next((line for line in text.splitlines() if " Video:" in line or line.strip().startswith("Stream") and "Video:" in line), "")
    size_match = _VIDEO_SIZE_RE.search(video_line)
    fps_match = _FPS_RE.search(video_line)
    width = _finite_positive_int(size_match.group("w")) if size_match else 0
    height = _finite_positive_int(size_match.group("h")) if size_match else 0
    fps = _finite_positive_float(fps_match.group("fps")) if fps_match else 0.0
    frame_matches = _FRAME_RE.findall(text)
    frame_count = _finite_positive_int(frame_matches[-1]) if frame_matches else 0
    duration = _duration_from_ffmpeg_text(text)
    if frame_count <= 0 and duration > 0 and fps > 0:
        frame_count = max(1, int(round(duration * fps)))
    if duration <= 0 and frame_count > 0 and fps > 0:
        duration = frame_count / fps
    if fps <= 0 and frame_count > 0 and duration > 0:
        fps = frame_count / duration
    if width > 0 and height > 0 and frame_count > 0 and fps > 0 and duration > 0:
        return {
            "width": width,
            "height": height,
            "frame_count": frame_count,
            "fps": fps,
            "duration_sec": duration,
        }
    return {}


def probe_media_has_audio(path: str) -> bool:
    data = _ffprobe_json(path, "stream=codec_type", select_streams="a")
    if any((stream.get("codec_type") == "audio") for stream in data.get("streams", []) or []):
        return True

    result = _run_text_command(
        [get_ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0", "-t", "0.1", "-f", "null", "-"],
        timeout=30,
    )
    return bool(result and result.returncode == 0)


def probe_video_metadata(path: str) -> dict:
    metadata = _ffprobe_video_metadata(path) or _opencv_video_metadata(path) or _ffmpeg_video_metadata(path)
    if not metadata:
        raise MediaProbeError(f"Could not probe usable video metadata for {os.path.basename(path)}")
    metadata["has_audio"] = probe_media_has_audio(path)
    if "color_probed" not in metadata:
        metadata.update(probe_video_color_metadata(path))
    return metadata


def probe_image_metadata(path: str) -> dict:
    try:
        from PIL import Image

        with Image.open(path) as img:
            width, height = img.size
        width = _finite_positive_int(width)
        height = _finite_positive_int(height)
        if width > 0 and height > 0:
            return {"width": width, "height": height}
    except Exception as exc:
        logger.debug("image metadata probe failed for %s: %s", path, exc)
    raise MediaProbeError(f"Could not probe usable image metadata for {os.path.basename(path)}")


# ---------------------------------------------------------------------------
# Source color interpretation
#
# Decoders in this codebase fall into two families: cv2.VideoCapture (fixed
# BT.601 matrix, ignores stream color tags; range IS honored via frame
# properties) and ffmpeg rawvideo extraction (matrix forced explicitly via
# scale=in_color_matrix). The helpers below probe/normalize source color tags,
# decide how a file's YUV should be interpreted, and build the RGB correction
# for cv2-decoded frames when the source matrix differs from cv2's assumption.
# ---------------------------------------------------------------------------

CV2_ASSUMED_MATRIX = "bt601"

COLOR_FIELD_KEYS = ("color_space", "color_transfer", "color_primaries", "color_range")

_COLOR_MATRIX_COEFFS = {
    "bt601": (0.299, 0.587, 0.114),
    "bt709": (0.2126, 0.7152, 0.0722),
    "bt2020": (0.2627, 0.6780, 0.0593),
}

_COLOR_SPACE_TO_MATRIX = {
    "bt709": "bt709",
    "bt601": "bt601",
    "smpte170m": "bt601",
    "bt470bg": "bt601",
    "smpte240m": "bt601",
    "bt2020nc": "bt2020",
    "bt2020ncl": "bt2020",
    "bt2020c": "bt2020",
    "bt2020": "bt2020",
}

_RGB_PIX_FMT_PREFIXES = ("rgb", "bgr", "gbr", "rgba", "bgra", "argb", "abgr", "0rgb", "0bgr")

_HD_COLOR_HEURISTIC_WIDTH = 1280
_HD_COLOR_HEURISTIC_HEIGHT = 720

_COLOR_PROBE_CACHE: dict[str, tuple[str, dict]] = {}
_COLOR_PROBE_CACHE_MAX = 256

_BANNER_PIX_FMT_RE = re.compile(r"(?:^|,\s)((?:yuvj?|rgb|bgr|gbr|gray|nv|pal|p0)[a-z0-9]*)(?:\(([^)]*)\))?")


def _normalize_color_value(value) -> str:
    value = str(value or "").strip().lower()
    if value in ("", "unknown", "unspecified", "na", "n/a", "reserved"):
        return ""
    if value in ("limited", "mpeg"):
        return "tv"
    if value in ("full", "jpeg"):
        return "pc"
    return value


def _color_fields_from_probe_values(stream: dict) -> dict:
    fields = {key: _normalize_color_value(stream.get(key)) for key in COLOR_FIELD_KEYS}
    pix_fmt = str(stream.get("pix_fmt") or "").strip().lower()
    if pix_fmt.startswith(_RGB_PIX_FMT_PREFIXES) and not fields["color_space"]:
        fields["color_space"] = "rgb"
    fields["color_probed"] = True
    return fields


def _parse_color_from_ffmpeg_banner(text: str) -> dict | None:
    """Parse color tags from an `ffmpeg -i` Video stream line.

    Returns None when no Video line exists (tool missing / not a video);
    returns possibly-empty fields when the line is present but untagged.
    Banner grammar: `yuv420p(tv, bt709, progressive)` — a bare colorspace
    token means colorspace/primaries/transfer are all that value, while
    differing values print as `a/b/c` triples.
    """
    video_line = next((line for line in (text or "").splitlines() if "Video:" in line), "")
    if not video_line:
        return None
    fields = {key: "" for key in COLOR_FIELD_KEYS}
    match = _BANNER_PIX_FMT_RE.search(video_line[video_line.index("Video:"):])
    if not match:
        return fields
    pix_fmt = (match.group(1) or "").lower()
    if pix_fmt.startswith(_RGB_PIX_FMT_PREFIXES):
        fields["color_space"] = "rgb"
    for part in (match.group(2) or "").split(","):
        part = part.strip().lower()
        if part in ("tv", "pc"):
            fields["color_range"] = part
        elif "/" in part:
            cs, pr, trc = (part.split("/") + ["", "", ""])[:3]
            fields["color_space"] = _normalize_color_value(cs) or fields["color_space"]
            fields["color_primaries"] = _normalize_color_value(pr)
            fields["color_transfer"] = _normalize_color_value(trc)
        elif part.startswith(("bt", "smpte")):
            value = _normalize_color_value(part)
            fields["color_space"] = value
            fields["color_primaries"] = value
            fields["color_transfer"] = value
    return fields


def probe_video_color_metadata(path: str) -> dict:
    """Probe color tags for a video file: ffprobe JSON first, `ffmpeg -i`
    banner parse as the ffprobe-less fallback (imageio-ffmpeg ships no ffprobe).
    `color_probed` is False only when neither tool produced stream info."""
    result = {key: "" for key in COLOR_FIELD_KEYS}
    result["color_probed"] = False
    try:
        data = _ffprobe_json(
            path,
            "stream=pix_fmt,color_space,color_transfer,color_primaries,color_range",
            select_streams="v:0",
        )
    except Exception:
        data = {}
    stream = next(iter(data.get("streams", []) or []), {}) if data else {}
    if data and stream:
        result.update(_color_fields_from_probe_values(stream))
        return result
    try:
        parsed = _parse_color_from_ffmpeg_banner(_ffmpeg_input_text(path))
    except Exception:
        parsed = None
    if parsed is not None:
        result.update(parsed)
        result["color_probed"] = True
    return result


def _cached_color_probe(abs_path: str) -> dict:
    key = os.path.normcase(os.path.abspath(abs_path))
    try:
        stat = os.stat(abs_path)
        signature = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        return {}
    cached = _COLOR_PROBE_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[1]
    result = probe_video_color_metadata(abs_path)
    if len(_COLOR_PROBE_CACHE) >= _COLOR_PROBE_CACHE_MAX:
        _COLOR_PROBE_CACHE.pop(next(iter(_COLOR_PROBE_CACHE)))
    _COLOR_PROBE_CACHE[key] = (signature, result)
    return result


_HEURISTIC_SIZE_CACHE: dict[str, tuple[str, tuple[int, int]]] = {}
_HEURISTIC_SIZE_LOCK = threading.Lock()


def _cached_heuristic_size(abs_path: str) -> tuple[int, int]:
    """The frame size the untagged-colour heuristic reads, cached like the colour probe.

    Only ``resolve_source_color_interpretation`` uses it: the cache pipeline
    builds a Driver's decode recipe on every prompt, and an untagged clip with
    no asset dimensions would otherwise pay an ffprobe each time. Decoding still
    probes its own frame size uncached (``decode_video_range``).
    """
    key = os.path.normcase(os.path.abspath(abs_path))
    try:
        stat = os.stat(abs_path)
        signature = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        return probe_video_size(abs_path)
    with _HEURISTIC_SIZE_LOCK:
        cached = _HEURISTIC_SIZE_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[1]
    size = probe_video_size(abs_path)
    with _HEURISTIC_SIZE_LOCK:
        while len(_HEURISTIC_SIZE_CACHE) >= _COLOR_PROBE_CACHE_MAX:
            _HEURISTIC_SIZE_CACHE.pop(next(iter(_HEURISTIC_SIZE_CACHE)))
        _HEURISTIC_SIZE_CACHE[key] = (signature, size)
    return size


def _matrix_range_from_color_fields(color_space: str, color_range: str) -> tuple[str, str] | None | str:
    """Map normalized tag values to an interpretation. Returns a (matrix, range)
    tuple, None for RGB content (no matrix applies), or "" when untagged/unmapped."""
    color_space = _normalize_color_value(color_space)
    if color_space == "rgb":
        return None
    matrix = _COLOR_SPACE_TO_MATRIX.get(color_space, "")
    if not matrix:
        return ""
    return (matrix, _normalize_color_value(color_range) or "tv")


def _untagged_interpretation(width, height) -> tuple[str, str]:
    if _finite_positive_int(width) >= _HD_COLOR_HEURISTIC_WIDTH or _finite_positive_int(height) >= _HD_COLOR_HEURISTIC_HEIGHT:
        return ("bt709", "tv")
    return ("bt601", "tv")


def resolve_source_color_interpretation(asset=None, abs_path: str = "", *, allow_probe: bool = True) -> tuple[str, str] | None:
    """Decide how a video source's YUV should be interpreted as RGB.

    Precedence: stored/probed color tags -> RGB content (identity) -> legacy
    self-encode detection via generation_params (pre-color-management exports
    were untagged BT.601) -> resolution heuristic matching browser behavior
    for untagged files. Returns (matrix, range) or None for identity/RGB.
    """
    color_space = ""
    color_range = ""
    width = getattr(asset, "width", 0) if asset is not None else 0
    height = getattr(asset, "height", 0) if asset is not None else 0
    if asset is not None and (getattr(asset, "color_probed", False) or getattr(asset, "color_space", "")):
        color_space = getattr(asset, "color_space", "")
        color_range = getattr(asset, "color_range", "")
    elif allow_probe and abs_path:
        probed = _cached_color_probe(abs_path)
        color_space = probed.get("color_space", "")
        color_range = probed.get("color_range", "")

    interpretation = _matrix_range_from_color_fields(color_space, color_range)
    if interpretation is None or isinstance(interpretation, tuple):
        return interpretation

    generation_params = (asset.inline_generation_params if hasattr(asset, "inline_generation_params")
                         else (getattr(asset, "generation_params", None) or {})) if asset is not None else {}
    is_self_encode = bool(
        generation_params.get("save_preset")
        or (generation_params.get("codec") and generation_params.get("pix_fmt"))
    )
    if is_self_encode and generation_params.get("color_managed"):
        # Color-managed self-encode: its recorded encode color is authoritative
        # even when the file's tags were not (yet) probed.
        gp_interpretation = _matrix_range_from_color_fields(
            generation_params.get("color_space", ""), generation_params.get("color_range", "")
        )
        if gp_interpretation is None or isinstance(gp_interpretation, tuple):
            return gp_interpretation
    if is_self_encode and not generation_params.get("color_managed"):
        if str(generation_params.get("pix_fmt", "")).lower() == "gbrp":
            return None
        return ("bt601", "tv")

    if (not width or not height) and allow_probe and abs_path:
        try:
            width, height = _cached_heuristic_size(abs_path)
        except Exception as exc:
            logger.debug("color heuristic size probe failed for %s: %s", abs_path, exc)
    return _untagged_interpretation(width, height)


def _yuv_encode_matrix(matrix: str, color_range: str) -> tuple[np.ndarray, np.ndarray]:
    """Linear map RGB[0..1] -> digital-normalized [Y', Cb, Cr] plus offset."""
    kr, kg, kb = _COLOR_MATRIX_COEFFS[matrix]
    y_row = np.array([kr, kg, kb], dtype=np.float64)
    cb_row = (np.array([0.0, 0.0, 1.0]) - y_row) / (2.0 * (1.0 - kb))
    cr_row = (np.array([1.0, 0.0, 0.0]) - y_row) / (2.0 * (1.0 - kr))
    if color_range == "pc":
        scale = np.array([1.0, 1.0, 1.0])
        offset = np.array([0.0, 0.5, 0.5])
    else:
        scale = np.array([219.0 / 255.0, 224.0 / 255.0, 224.0 / 255.0])
        offset = np.array([16.0 / 255.0, 128.0 / 255.0, 128.0 / 255.0])
    return np.stack([y_row, cb_row, cr_row]) * scale.reshape(3, 1), offset


def rgb_color_correction_affine(src_matrix: str, src_range: str, assumed_matrix: str, assumed_range: str) -> np.ndarray | None:
    """3x4 affine mapping decoded-with-assumption RGB to source-true RGB.

    RGB_true = D_src @ (E_asm @ RGB_wrong + e_asm - e_src); the offset term is
    nonzero only when the two range interpretations differ. Returns None when
    the correction is identity.
    """
    if src_matrix not in _COLOR_MATRIX_COEFFS or assumed_matrix not in _COLOR_MATRIX_COEFFS:
        return None
    if (src_matrix, src_range) == (assumed_matrix, assumed_range):
        return None
    encode_assumed, offset_assumed = _yuv_encode_matrix(assumed_matrix, assumed_range)
    encode_src, offset_src = _yuv_encode_matrix(src_matrix, src_range)
    decode_src = np.linalg.inv(encode_src)
    linear = decode_src @ encode_assumed
    offset = decode_src @ (offset_assumed - offset_src) * 255.0
    if np.allclose(linear, np.eye(3), atol=1e-9) and np.allclose(offset, 0.0, atol=1e-6):
        return None
    return np.concatenate([linear, offset.reshape(3, 1)], axis=1)


def color_correction_for_interpretation(interpretation: tuple[str, str] | None) -> np.ndarray | None:
    """Correction affine for cv2-decoded RGB given the source interpretation.

    cv2's matrix assumption is fixed BT.601 but its range handling follows the
    frame properties (Phase-0 pinned), so only the matrix is corrected and the
    source's own range is used on both sides of the affine.
    """
    if not interpretation:
        return None
    matrix, color_range = interpretation
    return rgb_color_correction_affine(matrix, color_range, CV2_ASSUMED_MATRIX, color_range)


def apply_rgb_color_correction(frame_rgb: np.ndarray, affine: np.ndarray | None) -> np.ndarray:
    if affine is None:
        return frame_rgb
    return cv2.transform(frame_rgb, affine)


def empty_media_metadata() -> dict:
    return {
        "width": 0,
        "height": 0,
        "frame_count": 0,
        "fps": 0.0,
        "duration_sec": 0.0,
        "sample_rate": 0,
        "has_audio": False,
        "color_space": "",
        "color_transfer": "",
        "color_primaries": "",
        "color_range": "",
        "color_probed": False,
    }


def is_valid_media_metadata(metadata: dict, asset_type: str) -> bool:
    if asset_type == "video":
        return (
            _finite_positive(metadata.get("width"))
            and _finite_positive(metadata.get("height"))
            and _finite_positive(metadata.get("frame_count"))
            and _finite_positive(metadata.get("fps"))
            and _finite_positive(metadata.get("duration_sec"))
        )
    if asset_type == "image":
        return _finite_positive(metadata.get("width")) and _finite_positive(metadata.get("height"))
    if asset_type == "audio":
        return _finite_positive(metadata.get("duration_sec"))
    return True


def validate_media_metadata(metadata: dict, asset_type: str, path: str = "") -> None:
    if not is_valid_media_metadata(metadata, asset_type):
        label = os.path.basename(path) if path else "media"
        raise MediaProbeError(f"Could not probe usable {asset_type} metadata for {label}")


def probe_media_metadata(path: str, asset_type: str, *, strict: bool = False) -> dict:
    metadata = empty_media_metadata()
    try:
        if asset_type == "video":
            metadata.update(probe_video_metadata(path))
            if metadata.get("has_audio"):
                metadata["sample_rate"] = probe_audio_metadata(path)["sample_rate"]
        elif asset_type == "image":
            metadata.update(probe_image_metadata(path))
        elif asset_type == "audio":
            metadata.update(probe_audio_metadata(path))
    except MediaProbeError:
        if strict:
            raise
    if strict:
        validate_media_metadata(metadata, asset_type, path)
    return metadata


def decode_audio_samples(
    path: str,
    *,
    sample_rate: int | None = None,
    channels: int = 1,
    mix_to_mono: bool = True,
    timeout: int | float = 60,
) -> tuple[np.ndarray, int]:
    from .audio_pipeline import resample_filter, stereo_filter
    sample_rate = int(sample_rate or probe_audio_metadata(path)["sample_rate"])
    channels = max(1, int(channels or 1))
    filters = resample_filter(sample_rate)
    if channels == 2:
        filters += "," + stereo_filter()
    try:
        result = subprocess.run(
            [
                get_ffmpeg_path(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-f",
                "f32le",
                "-af",
                filters,
                "-ac",
                str(channels),
                "-ar",
                str(sample_rate),
                "pipe:1",
            ],
            capture_output=True,
            timeout=timeout,
        )
    except Exception as exc:
        raise MediaProbeError(f"Could not decode audio samples for {os.path.basename(path)}: {exc}") from exc
    if result.returncode != 0 or not result.stdout:
        stderr = (result.stderr or b"").decode(errors="replace").strip()
        raise MediaProbeError(f"Could not decode audio samples for {os.path.basename(path)}: {stderr[:240]}")
    samples = np.frombuffer(result.stdout, dtype="<f4").copy()
    if channels > 1:
        samples = samples.reshape(-1, channels)
        if mix_to_mono:
            samples = samples.mean(axis=1)
        else:
            samples = samples.T.copy()
    return samples, sample_rate


def write_audio_wav(path: str, samples: np.ndarray, sample_rate: int) -> None:
    """Write channel-first float32 PCM without clipping; RF64 handles large files."""
    from .audio_pipeline import write_float_wav
    write_float_wav(path, samples, sample_rate)



def _parse_metadata_json(value):
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _workflow_from_metadata_tags(tags: dict):
    if not isinstance(tags, dict):
        return None
    editor_export = None
    for key, value in tags.items():
        normalized = str(key or "").lower()
        if normalized == "workflow":
            parsed = _parse_metadata_json(value)
            if isinstance(parsed, dict):
                return parsed
        elif normalized == "editor_export":
            parsed = _parse_metadata_json(value)
            if isinstance(parsed, dict):
                editor_export = parsed
    workflow = editor_export.get("workflow") if isinstance(editor_export, dict) else None
    return workflow if isinstance(workflow, dict) else None


def _ffmetadata_unescape(value: str) -> str:
    result = []
    escaped = False
    replacements = {"n": "\n", "r": "\r"}
    for char in str(value):
        if escaped:
            result.append(replacements.get(char, char))
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            result.append(char)
    if escaped:
        result.append("\\")
    return "".join(result)


def _split_ffmetadata_line(line: str) -> tuple[str, str] | None:
    escaped = False
    for index, char in enumerate(str(line)):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "=":
            return (_ffmetadata_unescape(line[:index]), _ffmetadata_unescape(line[index + 1:]))
    return None


def _parse_ffmetadata_tags(text: str) -> dict:
    tags = {}
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line == ";FFMETADATA1" or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            continue
        pair = _split_ffmetadata_line(raw_line)
        if not pair:
            continue
        key, value = pair
        if key:
            tags[key] = value
    return tags


def extract_embedded_workflow_metadata(path: str):
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext == ".png":
        try:
            from PIL import Image

            with Image.open(path) as image:
                return _workflow_from_metadata_tags(image.info or {})
        except Exception as exc:
            logger.debug("PNG workflow metadata extraction failed for %s: %s", path, exc)
            return None
    if ext not in {".mp4", ".m4v", ".mov", ".mkv"}:
        return None

    try:
        result = subprocess.run(
            [
                get_ffprobe_path(),
                "-v",
                "quiet",
                "-show_format",
                "-print_format",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout or "{}")
            workflow = _workflow_from_metadata_tags(((data.get("format") or {}).get("tags") or {}))
            if workflow is not None:
                return workflow
        else:
            logger.debug("ffprobe workflow metadata extraction failed for %s: %s", path, (result.stderr or "")[:240])
    except Exception as exc:
        logger.debug("ffprobe workflow metadata extraction failed for %s: %s", path, exc)

    try:
        result = subprocess.run(
            [
                get_ffmpeg_path(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-f",
                "ffmetadata",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if result.returncode != 0:
            logger.debug("ffmpeg workflow metadata extraction failed for %s: %s", path, (result.stderr or "")[:240])
            return None
        return _workflow_from_metadata_tags(_parse_ffmetadata_tags(result.stdout or ""))
    except Exception as exc:
        logger.debug("ffmpeg workflow metadata extraction failed for %s: %s", path, exc)
        return None


def normalize_save_preset(preset_id: str | None) -> str:
    candidate = str(preset_id or "").strip()
    return candidate if candidate in SAVE_VIDEO_PRESETS else DEFAULT_SAVE_VIDEO_PRESET


def output_extension_for_preset(preset_id: str | None) -> str:
    preset = SAVE_VIDEO_PRESETS[normalize_save_preset(preset_id)]
    return str(preset["extension"])


def tensor_mode_for_preset(preset_id: str | None) -> str:
    preset = SAVE_VIDEO_PRESETS[normalize_save_preset(preset_id)]
    return str(preset["tensor_mode"])


def _pick_allowed(value, allowed: list[str], default: str) -> str:
    candidate = str(value or "").strip()
    return candidate if candidate in allowed else default


def _clamp_int(value, min_value: int, max_value: int, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_value, min(max_value, parsed))


def resolve_custom_export_options(options: dict | None = None) -> dict:
    source = options if isinstance(options, dict) else {}
    output_kind = _pick_allowed(
        source.get("custom_output_kind"),
        CUSTOM_OUTPUT_KIND_OPTIONS,
        CUSTOM_OUTPUT_KIND_VIDEO,
    )
    container = _pick_allowed(source.get("custom_container"), CUSTOM_CONTAINER_OPTIONS, "mp4")
    video_codec = _pick_allowed(source.get("custom_video_codec"), CUSTOM_VIDEO_CODEC_OPTIONS, "libx264")
    pix_fmt = _pick_allowed(source.get("custom_pix_fmt"), CUSTOM_PIX_FMT_OPTIONS, "yuv420p")
    encoder_preset = _pick_allowed(source.get("custom_encoder_preset"), CUSTOM_ENCODER_PRESET_OPTIONS, "slow")
    audio_codec = _pick_allowed(source.get("custom_audio_codec"), CUSTOM_AUDIO_CODEC_OPTIONS, "aac")
    tensor_mode = DEFAULT_TENSOR_MODE
    crf = _clamp_int(source.get("custom_crf"), 0, 51, 18)
    audio_bitrate_kbps = _clamp_int(source.get("custom_audio_bitrate_kbps"), 1, 10000, 192)
    png_compression = _clamp_int(source.get("custom_png_compression"), 0, 9, 0)
    return {
        "output_kind": output_kind,
        "container": container,
        "extension": ".png" if output_kind == CUSTOM_OUTPUT_KIND_PNG_SEQUENCE else f".{container}",
        "video_codec": video_codec,
        "pix_fmt": pix_fmt,
        "crf": crf,
        "encoder_preset": encoder_preset,
        "audio_codec": audio_codec,
        "audio_bitrate_kbps": audio_bitrate_kbps,
        "tensor_mode": tensor_mode,
        "png_compression": png_compression,
        "browser_preview_compatible": (
            output_kind == CUSTOM_OUTPUT_KIND_VIDEO
            and container == "mp4"
            and video_codec == "libx264"
            and pix_fmt == "yuv420p"
        ),
    }


def output_extension_for_custom_options(options: dict | None = None) -> str:
    return str(resolve_custom_export_options(options)["extension"])


def save_video_encode_timeout_seconds(
    preset_id: str | None,
    frame_count: int,
    width: int,
    height: int,
    custom_options: dict | None = None,
) -> int:
    preset_id = normalize_save_preset(preset_id)
    frame_count = max(1, int(frame_count or 1))
    width = max(1, int(width or 1))
    height = max(1, int(height or 1))
    megapixel_frames = (frame_count * width * height) / 1_000_000

    if preset_id == CUSTOM_SAVE_VIDEO_PRESET:
        spec = resolve_custom_export_options(custom_options)
        if spec["output_kind"] != CUSTOM_OUTPUT_KIND_VIDEO:
            return MIN_SAVE_VIDEO_ENCODE_TIMEOUT_SECONDS
        seconds_per_mpf = _CUSTOM_CODEC_TIMEOUT_BASE.get(str(spec["video_codec"]), 0.6)
        seconds_per_mpf *= _CUSTOM_ENCODER_PRESET_TIMEOUT_MULTIPLIER.get(str(spec["encoder_preset"]), 1.0)
        seconds_per_mpf *= _PIX_FMT_TIMEOUT_MULTIPLIER.get(str(spec["pix_fmt"]), 1.0)
    else:
        seconds_per_mpf = _PRESET_TIMEOUT_SECONDS_PER_MEGAPIXEL_FRAME.get(
            preset_id,
            _PRESET_TIMEOUT_SECONDS_PER_MEGAPIXEL_FRAME[DEFAULT_SAVE_VIDEO_PRESET],
        )

    estimate = int(math.ceil(megapixel_frames * seconds_per_mpf))
    return max(
        MIN_SAVE_VIDEO_ENCODE_TIMEOUT_SECONDS,
        min(MAX_SAVE_VIDEO_ENCODE_TIMEOUT_SECONDS, estimate),
    )


TENSOR_CONVERSION_MODES = ("round", "truncate")


def check_tensor_conversion_mode(mode: str) -> None:
    if mode not in TENSOR_CONVERSION_MODES:
        raise ValueError(f"Unknown tensor conversion mode: {mode}")


def _batch_shape(tensor) -> tuple[int, ...]:
    shape = getattr(tensor, "shape", None)
    return tuple(int(v) for v in (shape if shape is not None else np.shape(tensor)))


def image_batch_geometry(tensor) -> tuple[int, int, int]:
    """`(frame_count, height, width)` of an IMAGE batch, read from its shape alone."""
    shape = _batch_shape(tensor)
    if len(shape) != 4 or shape[-1] != 3 or min(shape[:3]) <= 0:
        raise ValueError(
            "Expected an IMAGE batch of one or more RGB frames shaped "
            f"(frames, height, width, 3); received shape {shape}"
        )
    return shape[0], shape[1], shape[2]


def _frame_to_numpy(frame) -> np.ndarray:
    # One frame at a time: a GPU batch is never moved, cast or copied whole.
    return frame.detach().cpu().numpy() if hasattr(frame, "detach") else np.asarray(frame)


def _iter_uint8_frames(tensor, mode: str) -> Iterator[np.ndarray]:
    # `scratch` is owned here and is never the input (ComfyUI caches node
    # outputs, so the input must not be written). Every yielded frame is a fresh
    # array: `_non_array_frame_stream` holds frame 0 while the next is produced.
    scratch = None
    for index in range(_batch_shape(tensor)[0]):
        frame = _frame_to_numpy(tensor[index])
        if scratch is None or scratch.shape != frame.shape:
            scratch = np.empty(frame.shape, dtype=np.float32)
        if frame.dtype == np.float32:
            np.multiply(frame, np.float32(255.0), out=scratch)
        else:
            # Cast first, then scale in float32: scaling float64 and casting
            # after would round twice and differ from the whole-batch formula.
            np.copyto(scratch, frame, casting="unsafe")
            np.multiply(scratch, np.float32(255.0), out=scratch)
        if mode == "round":
            np.rint(scratch, out=scratch)
        np.clip(scratch, 0, 255, out=scratch)
        yield scratch.astype(np.uint8)


def iter_tensor_to_uint8_frames(tensor, *, mode: str = "truncate") -> Iterator[np.ndarray]:
    """Yield `tensor_to_uint8_frames` output one frame at a time over the first axis.

    The mode is checked now, not on first use. The channel count is not
    checked; `image_batch_geometry` is the gate for IMAGE batches.
    """
    check_tensor_conversion_mode(mode)
    return _iter_uint8_frames(tensor, mode)


def tensor_to_uint8_frames(tensor, *, mode: str = "truncate") -> np.ndarray:
    check_tensor_conversion_mode(mode)
    shape = _batch_shape(tensor)
    if len(shape) < 2:
        arr = tensor.detach().cpu().numpy() if hasattr(tensor, "detach") else np.asarray(tensor)
        scaled = np.asarray(arr, dtype=np.float32) * 255.0
        if mode == "round":
            scaled = np.rint(scaled)
        return scaled.clip(0, 255).astype(np.uint8)
    out = np.empty(shape, dtype=np.uint8)
    for index, frame in enumerate(_iter_uint8_frames(tensor, mode)):
        out[index] = frame
    return out


# Per-item fit-mode vocabulary (shared with timeline_state defaults / routes validation).
# The default values below ARE the fixed code constants legacy projects deserialize to.
FIT_MODES = ("fit", "pad_edge", "cover", "stretch")
CROP_POSITIONS = ("center", "top", "bottom", "left", "right")
DEFAULT_FIT_MODE = "pad_edge"
DEFAULT_CROP_POSITION = "center"
DEFAULT_REFERENCE_FIT_MODE = "cover"


def resolve_reference_framing(values=None, *, snapshot: bool = False) -> dict[str, str]:
    """Resolve Reference framing without rewriting tolerant stored metadata."""
    values = values if isinstance(values, dict) else {}
    # Queued Reference snapshots predating authored framing used edge padding.
    # Expiry: remove only when support for those persisted jobs is dropped.
    default_mode = DEFAULT_FIT_MODE if snapshot else DEFAULT_REFERENCE_FIT_MODE
    mode = values.get("reference_fit_mode")
    anchor = values.get("reference_crop_position")
    return {
        "fit_mode": mode if isinstance(mode, str) and mode in FIT_MODES else default_mode,
        "crop_position": anchor if isinstance(anchor, str) and anchor in CROP_POSITIONS else DEFAULT_CROP_POSITION,
    }


def _resize_interpolation(src_w: int, src_h: int, dst_w: int, dst_h: int) -> int:
    """Auto interpolation: downscale → INTER_AREA (anti-aliased), upscale → INTER_LANCZOS4 (sharp)."""
    return cv2.INTER_AREA if (dst_w * dst_h) < (src_w * src_h) else cv2.INTER_LANCZOS4


def fit_frame_to_canvas(
    frame_rgb: np.ndarray,
    canvas_w: int,
    canvas_h: int,
    mode: str = DEFAULT_FIT_MODE,
    crop_position: str = DEFAULT_CROP_POSITION,
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Fit a source frame onto a scene-sized canvas.

    Returns (canvas, (x_off, y_off, w, h)) where the bounds are the region to composite:
    `fit` returns the inner content rect so black bars stay transparent to lower layers;
    `pad_edge`/`cover`/`stretch` return the full canvas (the whole frame is content).
    """
    fh, fw = frame_rgb.shape[:2]
    canvas_w = max(1, int(canvas_w))
    canvas_h = max(1, int(canvas_h))
    if fw <= 0 or fh <= 0:
        return np.zeros((canvas_h, canvas_w, 3), dtype=np.uint8), (0, 0, 0, 0)

    mode = mode if mode in FIT_MODES else DEFAULT_FIT_MODE
    crop_position = crop_position if crop_position in CROP_POSITIONS else DEFAULT_CROP_POSITION

    if mode == "stretch":
        interp = _resize_interpolation(fw, fh, canvas_w, canvas_h)
        canvas = cv2.resize(frame_rgb, (canvas_w, canvas_h), interpolation=interp)
        return canvas, (0, 0, canvas_w, canvas_h)

    if mode == "cover":
        scale = max(canvas_w / fw, canvas_h / fh)
        new_w = max(canvas_w, int(round(fw * scale)))
        new_h = max(canvas_h, int(round(fh * scale)))
        interp = _resize_interpolation(fw, fh, new_w, new_h)
        resized = cv2.resize(frame_rgb, (new_w, new_h), interpolation=interp)
        x_extra = new_w - canvas_w
        y_extra = new_h - canvas_h
        if crop_position == "left":
            x_crop = 0
        elif crop_position == "right":
            x_crop = x_extra
        else:
            x_crop = x_extra // 2
        if crop_position == "top":
            y_crop = 0
        elif crop_position == "bottom":
            y_crop = y_extra
        else:
            y_crop = y_extra // 2
        x_crop = max(0, min(x_crop, x_extra))
        y_crop = max(0, min(y_crop, y_extra))
        canvas = np.ascontiguousarray(resized[y_crop:y_crop + canvas_h, x_crop:x_crop + canvas_w])
        return canvas, (0, 0, canvas_w, canvas_h)

    # fit / pad_edge: contain, centered
    scale = min(canvas_w / fw, canvas_h / fh)
    new_w = max(1, int(fw * scale))
    new_h = max(1, int(fh * scale))
    interp = _resize_interpolation(fw, fh, new_w, new_h)
    resized = cv2.resize(frame_rgb, (new_w, new_h), interpolation=interp)
    x_off = (canvas_w - new_w) // 2
    y_off = (canvas_h - new_h) // 2

    if mode == "pad_edge":
        top = y_off
        bottom = canvas_h - new_h - top
        left = x_off
        right = canvas_w - new_w - left
        canvas = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_REPLICATE)
        return canvas, (0, 0, canvas_w, canvas_h)

    # mode == "fit": black bars; return inner content rect so bars are NOT composited
    canvas = np.zeros((canvas_h, canvas_w, 3), dtype=np.uint8)
    canvas[y_off:y_off + new_h, x_off:x_off + new_w] = resized
    return canvas, (x_off, y_off, new_w, new_h)


def resize_frame_to_long_edge(frame_rgb: np.ndarray, target_long_edge: int) -> np.ndarray:
    target = int(target_long_edge or 0)
    if target <= 0:
        return frame_rgb
    h, w = frame_rgb.shape[:2]
    source_long = max(w, h)
    if source_long <= 0 or source_long == target:
        return frame_rgb
    scale = target / source_long
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2.resize(frame_rgb, (new_w, new_h), interpolation=cv2.INTER_LANCZOS4)


def _turned_sideways(stream: dict) -> bool:
    """Whether a stream's rotation swaps its sides, as in a portrait phone clip.

    ffprobe reports the coded size, while ffmpeg turns the picture upright before it
    leaves the decoder, by the display matrix alone (never by a bare `rotate` tag)."""
    for entry in stream.get("side_data_list") or []:
        try:
            return abs(abs(float(entry["rotation"])) % 180 - 90) < 1
        except (KeyError, TypeError, ValueError):
            continue
    return False


def probe_video_size(path: str) -> tuple[int, int]:
    """The size of the frames ffmpeg decodes from `path`: upright, rotation applied."""
    ffprobe = get_ffprobe_path()
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:stream_side_data=rotation",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout or "{}")
            stream = next(iter(data.get("streams", []) or []), {})
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            if width > 0 and height > 0:
                return (height, width) if _turned_sideways(stream) else (width, height)
        logger.debug("ffprobe size probe failed for %s: %s", path, (result.stderr or "").strip()[:240])
    except Exception as exc:
        logger.debug("ffprobe size probe unavailable for %s: %s", path, exc)

    cap = cv2.VideoCapture(str(path))
    try:
        if cap.isOpened():
            # OpenCV 5 turns a rotated picture by itself, 4.11 only when asked.
            cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            if width > 0 and height > 0:
                return width, height
    finally:
        cap.release()
    raise RuntimeError(f"Could not probe video size for {path}")


def decode_video_range(
    path: str,
    start: int,
    end_exclusive: int,
    *,
    target_w: int | None = None,
    target_h: int | None = None,
    color_interpretation: tuple[str, str] | None | str = "auto",
) -> Iterator[np.ndarray]:
    start_frame = max(0, int(start or 0))
    end_frame = max(start_frame, int(end_exclusive or 0))
    frame_count = end_frame - start_frame
    if frame_count <= 0:
        return

    if target_w and target_h:
        width = max(1, int(target_w))
        height = max(1, int(target_h))
    else:
        width, height = probe_video_size(path)

    # Interpretation of the source's YUV: explicit tuple from the caller (asset
    # context), "auto" resolves from tags/heuristic, None = raw legacy decode.
    if color_interpretation == "auto":
        color_interpretation = resolve_source_color_interpretation(None, str(path))
    color_params = ""
    if isinstance(color_interpretation, tuple):
        matrix, color_range = color_interpretation
        if matrix in _COLOR_MATRIX_COEFFS:
            color_params = f"in_color_matrix={matrix}:in_range={color_range or 'tv'}"

    filters = [f"select=between(n\\,{start_frame}\\,{end_frame - 1})"]
    if target_w and target_h:
        filters.append(f"scale={width}:{height}" + (f":{color_params}" if color_params else ""))
    elif color_params:
        filters.append(f"scale={color_params}")
    cmd = [
        get_ffmpeg_path(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-vf",
        ",".join(filters),
        "-vsync",
        "0",
        "-frames:v",
        str(frame_count),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    frame_size = width * height * 3
    timeout = max(30, min(600, frame_count * 5))
    timed_out = threading.Event()
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
        )

        def kill_on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(float(timeout), kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            if proc.stdout is None:
                raise RuntimeError("ffmpeg frame decode failed: stdout pipe was not available")
            for _index in range(frame_count):
                chunks = bytearray()
                while len(chunks) < frame_size:
                    chunk = proc.stdout.read(frame_size - len(chunks))
                    if not chunk:
                        break
                    chunks.extend(chunk)
                if len(chunks) < frame_size:
                    break
                frame = np.frombuffer(chunks, dtype=np.uint8)
                yield frame.reshape((height, width, 3)).copy()
            proc.stdout.close()
            returncode = proc.wait(timeout=5)
            if timed_out.is_set():
                raise _timeout_expired(cmd, timeout, stderr_file)
            if returncode != 0:
                raise RuntimeError(_read_process_stderr(stderr_file).decode(errors="replace")[:500])
        finally:
            timer.cancel()
            if proc.poll() is None:
                _terminate_process(proc)


def decode_video_frame(
    path: str,
    frame_index: int,
    *,
    color_interpretation: tuple[str, str] | None | str = "auto",
) -> np.ndarray | None:
    try:
        return next(
            decode_video_range(path, frame_index, int(frame_index) + 1, color_interpretation=color_interpretation),
            None,
        )
    except Exception as exc:
        logger.warning("ffmpeg frame decode failed for %s frame %s: %s", path, frame_index, exc)
        return None


class FrameReadError(RuntimeError):
    """A frame that could not be read; the message is written for the user."""


def read_original_frame(path: str, frame_index: int, *, color_interpretation) -> tuple[np.ndarray, str]:
    """Native frame `frame_index` of a video as RGB, and what read it.

    ffmpeg, which counts frames from the start of the file. OpenCV steps in only when
    ffmpeg cannot run or decode this file: it jumps to a frame without a time limit and
    may land beside it, so it answers neither for a read that took too long nor for a
    frame past the end."""
    try:
        frame_rgb = next(decode_video_range(
            path, frame_index, frame_index + 1, color_interpretation=color_interpretation), None)
    except subprocess.TimeoutExpired as exc:
        raise FrameReadError(f"Reading frame {frame_index} took too long") from exc
    except Exception as exc:
        logger.warning("ffmpeg frame decode failed for %s frame %s: %s", path, frame_index, exc)
    else:
        if frame_rgb is None:
            raise FrameReadError(f"The video has no frame {frame_index}")
        return frame_rgb, "ffmpeg"

    cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG)
    try:
        if not cap.isOpened():
            raise FrameReadError("Could not open video file")
        cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)  # upright, as in `probe_video_size`
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
        ret, frame_bgr = cap.read()
    finally:
        cap.release()
    if not ret:
        raise FrameReadError(f"Could not read frame {frame_index}")
    frame_rgb = apply_rgb_color_correction(
        cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB), color_correction_for_interpretation(color_interpretation))
    return frame_rgb, "opencv_fallback"


def encode_png(frame_rgb: np.ndarray) -> bytes:
    """A frame as PNG bytes, to send. Level 1 is as fast as none and far smaller."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.fromarray(np.asarray(frame_rgb, dtype=np.uint8), mode="RGB").save(buffer, "PNG", compress_level=1)
    return buffer.getvalue()


def write_png(path: str, frame_rgb: np.ndarray, *, compression: int = 0, metadata: dict[str, str] | None = None) -> None:
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo

    os.makedirs(os.path.dirname(path), exist_ok=True)
    pnginfo = None
    if metadata:
        pnginfo = PngInfo()
        for key, value in metadata.items():
            if not key:
                continue
            # ComfyUI's canvas drag workflow reader is most compatible with
            # plain text PNG chunks. Keep these uncompressed so generated PNGs
            # round-trip through the native workflow drop path.
            # Scrubbed: a lone surrogate can't be encoded and would fail the save.
            pnginfo.add_text(scrub(str(key)), scrub(str(value)), zip=False)
    Image.fromarray(np.asarray(frame_rgb, dtype=np.uint8), mode="RGB").save(
        path,
        compress_level=_clamp_int(compression, 0, 9, 0),
        pnginfo=pnginfo,
    )


_FRAME_SHAPE_ERROR = "frames_iter must provide one or more RGB frames shaped (H, W, 3)"


def _close_iterable(value) -> None:
    close = getattr(value, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _normalize_rgb_frame(frame, *, expected_shape: tuple[int, int, int] | None = None) -> np.ndarray:
    arr = np.asarray(frame)
    if arr.ndim != 3 or arr.shape[-1] != 3 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
        raise ValueError(_FRAME_SHAPE_ERROR)
    if expected_shape is not None and tuple(arr.shape) != tuple(expected_shape):
        raise ValueError("frames_iter must provide same-sized RGB frames")
    if arr.dtype != np.uint8:
        arr = np.asarray(arr).clip(0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


def _non_array_frame_stream(frames_iter: Iterable[np.ndarray]) -> tuple[Iterator[np.ndarray], int, int]:
    source = frames_iter
    iterator = iter(frames_iter)

    def close_source() -> None:
        _close_iterable(iterator)
        if iterator is not source:
            _close_iterable(source)

    try:
        first = _normalize_rgb_frame(next(iterator))
    except StopIteration:
        close_source()
        raise ValueError(_FRAME_SHAPE_ERROR) from None
    except Exception:
        close_source()
        raise

    expected_shape = tuple(first.shape)

    def stream() -> Iterator[np.ndarray]:
        try:
            yield first
            for frame in iterator:
                yield _normalize_rgb_frame(frame, expected_shape=expected_shape)
        finally:
            close_source()

    return stream(), int(first.shape[0]), int(first.shape[1])


def _prepare_frame_stream(frames_iter: Iterable[np.ndarray]) -> tuple[Iterable[np.ndarray], int | None, int, int]:
    if isinstance(frames_iter, np.ndarray):
        frames = _coerce_frames_array(frames_iter)
        frame_count, h, w = frames.shape[:3]
        return frames, int(frame_count), int(h), int(w)
    frames, h, w = _non_array_frame_stream(frames_iter)
    return frames, None, h, w


def _coerce_frames_array(frames_iter: Iterable[np.ndarray]) -> np.ndarray:
    if isinstance(frames_iter, np.ndarray):
        frames = frames_iter
    else:
        stream, _, _ = _non_array_frame_stream(frames_iter)
        frames = np.stack(list(stream), axis=0)
    if frames.ndim != 4 or frames.shape[-1] != 3 or frames.shape[0] <= 0 or frames.shape[1] <= 0 or frames.shape[2] <= 0:
        raise ValueError(_FRAME_SHAPE_ERROR)
    if frames.dtype != np.uint8:
        frames = np.asarray(frames).clip(0, 255).astype(np.uint8)
    return np.ascontiguousarray(frames)


def _read_process_stderr(stderr_file) -> bytes:
    try:
        stderr_file.flush()
        stderr_file.seek(0)
        return stderr_file.read()
    except Exception:
        return b""


_FFMPEG_ERROR_MARKERS = (
    "error", "invalid", "could not", "cannot", "unable", "failed",
    "no such", "not found", "denied", "unsupported", "conversion failed",
    "broken pipe", "permission",
)


def _ffmpeg_failed_message(stderr: bytes) -> str:
    text = stderr.decode(errors="replace").strip()
    if not text:
        return "ffmpeg failed (no stderr captured)."
    # The old head slice only showed ffmpeg's version/configuration banner. A
    # blind tail is also unreliable: per-encoder summary statistics (coded %,
    # kb/s, Qavg) trail AFTER the fatal reason, so the real error gets pushed out
    # of the window. Prefer lines that carry an error marker; fall back to the
    # tail when none are found.
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    err_lines = [ln for ln in lines if any(m in ln.lower() for m in _FFMPEG_ERROR_MARKERS)]
    chosen = err_lines[-6:] if err_lines else lines[-6:]
    out = "\n".join(chosen)
    if len(out) > 600:
        out = out[-600:]
    return f"ffmpeg failed: {out}"


def _timeout_expired(cmd: list, timeout: int | float | None, stderr_file) -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(cmd, timeout, stderr=_read_process_stderr(stderr_file))


def _raise_stream_timeout(proc, cmd: list, timeout: int | float | None, stderr_file) -> None:
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    raise _timeout_expired(cmd, timeout, stderr_file)


def _cancel_requested(cancel_event) -> bool:
    return bool(cancel_event is not None and cancel_event.is_set())


def _terminate_process(proc) -> None:
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _low_priority_popen_kwargs() -> dict:
    """Run a background encode below normal priority, so generation and the editor keep
    the CPU: ``BELOW_NORMAL_PRIORITY_CLASS`` on Windows. Elsewhere the priority is
    lowered after the spawn (``_lower_priority``): ``preexec_fn`` is unsafe in a
    threaded process."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)}
    return {}


def _lower_priority(proc) -> None:
    if os.name == "nt":
        return
    try:
        os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
    except (AttributeError, OSError):
        pass


def run_ffmpeg_command(
    cmd: list,
    *,
    timeout: int | float | None = None,
    cancel_event=None,
    low_priority: bool = False,
    on_poll=None,
    return_stderr: bool = False,
) -> str | None:
    """Run ffmpeg to completion, polling for cancellation and the deadline. With
    ``return_stderr`` the decoded stderr of a successful run is returned."""
    deadline = time.perf_counter() + float(timeout) if timeout is not None else None
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
            **(_low_priority_popen_kwargs() if low_priority else {}),
        )
        if low_priority:
            _lower_priority(proc)
        while True:
            if _cancel_requested(cancel_event):
                _terminate_process(proc)
                raise MediaOperationCancelled("media operation cancelled")
            if on_poll is not None:
                on_poll()

            returncode = proc.poll()
            if returncode is not None:
                stderr = _read_process_stderr(stderr_file)
                if returncode != 0:
                    raise RuntimeError(_ffmpeg_failed_message(stderr))
                return stderr.decode("utf-8", errors="replace") if return_stderr else None

            if deadline is not None and time.perf_counter() >= deadline:
                _terminate_process(proc)
                raise _timeout_expired(cmd, timeout, stderr_file)

            time.sleep(0.1)


def _run_ffmpeg_streaming_frames(
    cmd: list,
    frames: Iterable[np.ndarray],
    *,
    timeout: int | float | None,
    cancel_event=None,
    progress_callback=None,
    frame_count: int | None = None,
) -> None:
    deadline = time.perf_counter() + float(timeout) if timeout is not None else None
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
        )
        timed_out = threading.Event()

        def kill_on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(float(timeout), kill_on_timeout) if timeout is not None else None
        if timer is not None:
            timer.daemon = True
            timer.start()

        broken_pipe = False
        try:
            if proc.stdin is None:
                raise RuntimeError("ffmpeg failed: stdin pipe was not available")

            written = 0
            terminated = False
            try:
                for frame in frames:
                    if _cancel_requested(cancel_event):
                        _terminate_process(proc)
                        terminated = True
                        raise MediaOperationCancelled("media operation cancelled")
                    if timed_out.is_set():
                        _raise_stream_timeout(proc, cmd, timeout, stderr_file)
                    try:
                        proc.stdin.write(memoryview(frame).cast("B"))
                    except (BrokenPipeError, OSError):
                        broken_pipe = True
                        break
                    written += 1
                    if progress_callback is not None:
                        try:
                            progress_callback(written)
                        except Exception:
                            pass
            except BaseException:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                if not terminated and not timed_out.is_set():
                    _terminate_process(proc)
                raise
            finally:
                _close_iterable(frames)

            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                broken_pipe = True

            if timed_out.is_set():
                _raise_stream_timeout(proc, cmd, timeout, stderr_file)

            if _cancel_requested(cancel_event):
                _terminate_process(proc)
                raise MediaOperationCancelled("media operation cancelled")

            if cancel_event is None:
                wait_timeout = None
                if deadline is not None:
                    wait_timeout = max(0.0, deadline - time.perf_counter())
                try:
                    returncode = proc.wait(timeout=wait_timeout)
                except subprocess.TimeoutExpired:
                    _raise_stream_timeout(proc, cmd, timeout, stderr_file)
            else:
                while True:
                    if _cancel_requested(cancel_event):
                        _terminate_process(proc)
                        raise MediaOperationCancelled("media operation cancelled")
                    if hasattr(proc, "poll"):
                        returncode = proc.poll()
                        if returncode is not None:
                            break
                    else:
                        try:
                            returncode = proc.wait(timeout=0.1)
                            break
                        except subprocess.TimeoutExpired:
                            pass
                    if deadline is not None and time.perf_counter() >= deadline:
                        _raise_stream_timeout(proc, cmd, timeout, stderr_file)
                    time.sleep(0.1)
            if timer is not None:
                timer.cancel()

            if timed_out.is_set():
                _raise_stream_timeout(proc, cmd, timeout, stderr_file)

            stderr = _read_process_stderr(stderr_file)
            if returncode != 0:
                raise RuntimeError(_ffmpeg_failed_message(stderr))
            if broken_pipe:
                # ffmpeg closed stdin before the writer loop finished, but exited
                # 0 — it produced a valid file. This is a benign shutdown race:
                # with `-shortest` ffmpeg stops at the (shorter) audio boundary,
                # and fast black/empty-frame encodes drain stdin and finish before
                # Python sends the last frames. Treating broken_pipe as a failure
                # here is what made empty-space/short exports fail with a bogus
                # "ffmpeg failed: <encoder summary stats>" message. Trust the exit
                # code; only log the early close for observability.
                logger.warning(
                    "ffmpeg closed input early (wrote %d/%s frames) but exited 0; treating encode as success",
                    written,
                    frame_count if frame_count is not None else "unknown",
                )
        finally:
            if timer is not None:
                timer.cancel()


def _custom_video_args(spec: dict) -> list[str]:
    codec = str(spec["video_codec"])
    pix_fmt = str(spec["pix_fmt"])
    if codec in {"libx264", "libx265"}:
        args = [
            "-c:v", codec,
            "-preset", str(spec["encoder_preset"]),
            "-crf", str(int(spec["crf"])),
            "-pix_fmt", pix_fmt,
        ]
    elif codec == "prores_ks":
        args = [
            "-c:v", "prores_ks",
            "-profile:v", "3",
            "-pix_fmt", pix_fmt,
            "-vendor", "apl0",
            "-bits_per_mb", "8000",
        ]
    else:
        args = [
            "-c:v", "ffv1",
            "-level", "3",
            "-coder", "1",
            "-context", "1",
            "-g", "1",
            "-slices", "24",
            "-slicecrc", "1",
            "-pix_fmt", pix_fmt,
        ]
    if spec["container"] == "mp4":
        args += ["-movflags", "+faststart"]
    return args


def _custom_audio_args(spec: dict) -> list[str]:
    codec = str(spec["audio_codec"])
    if codec == "none":
        return []
    if codec == "aac":
        return ["-c:a", "aac", "-b:a", f"{int(spec['audio_bitrate_kbps'])}k"]
    return ["-c:a", codec]


def _audio_mode_from_args(args: list[str]) -> str:
    if not args:
        return "none"
    codec = ""
    bitrate = ""
    for idx, value in enumerate(args):
        if value == "-c:a" and idx + 1 < len(args):
            codec = str(args[idx + 1])
        elif value == "-b:a" and idx + 1 < len(args):
            bitrate = str(args[idx + 1])
    return f"{codec} {bitrate}".strip() or "none"


# Encode-side color management: RGB frames are converted to YUV with explicit
# BT.709 coefficients and the stream is tagged through BOTH mechanisms, because
# ffmpeg generations disagree on which one works (verified live 2026-07-05):
#   - setparams frame properties: reach the encoder on 7.x, silently ignored by
#     the encoder/muxer on 4.x (accepted but output stays untagged);
#   - CLI -colorspace/-color_primaries/-color_trc/-color_range output flags:
#     the working mechanism on 4.x-6.x, inert on the bundled 7.1.
# MOV outputs additionally need `-movflags +write_colr` for the colr atom on
# 4.x (default on modern builds, still accepted there). MP4 presets must NOT
# get a second -movflags pair — repeated options override, losing +faststart.
_YUV_ENCODE_PIX_FMTS = {"yuv420p", "yuv444p", "yuv422p10le"}
_EVEN_WIDTH_PIX_FMTS = {"yuv420p", "yuv422p10le"}
_EVEN_HEIGHT_PIX_FMTS = {"yuv420p"}
_ENCODE_SETPARAMS_BT709 = "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
_ENCODE_COLOR_FLAGS_BT709 = [
    "-colorspace", "bt709",
    "-color_primaries", "bt709",
    "-color_trc", "bt709",
    "-color_range", "tv",
]


def _color_args_for_encode(codec: str, pix_fmt: str, width: int, height: int, output_path: str = "",
                           *, input_color: tuple[str, str] | None = None) -> list[str]:
    """BT.709 conversion + tagging args for YUV encodes; [] for RGB.

    ``input_color`` is the source's (matrix, range) when the input is YUV video
    rather than RGB frames (a proxy transcode); None means RGB input, which needs
    no input matrix.

    Subsampled pixel formats require even dimensions — odd inputs are evened
    through the same scale filter (with a warning) instead of failing encoder
    init with a cryptic error."""
    if pix_fmt not in _YUV_ENCODE_PIX_FMTS:
        return []
    input_params = ""
    if isinstance(input_color, tuple) and input_color[0] in _COLOR_MATRIX_COEFFS:
        input_params = f"in_color_matrix={input_color[0]}:in_range={input_color[1] or 'tv'}:"
    width = max(0, int(width or 0))
    height = max(0, int(height or 0))
    size_params = ""
    needs_even_w = pix_fmt in _EVEN_WIDTH_PIX_FMTS and width % 2
    needs_even_h = pix_fmt in _EVEN_HEIGHT_PIX_FMTS and height % 2
    if needs_even_w or needs_even_h:
        out_w = width - (width % 2 if needs_even_w else 0)
        out_h = height - (height % 2 if needs_even_h else 0)
        logger.warning(
            "Evening odd frame dimensions %dx%d -> %dx%d for %s encode",
            width, height, out_w, out_h, pix_fmt,
        )
        size_params = f"{out_w}:{out_h}:"
    args = ["-vf", f"scale={size_params}{input_params}out_color_matrix=bt709:out_range=tv,{_ENCODE_SETPARAMS_BT709}"]
    args += _ENCODE_COLOR_FLAGS_BT709
    if os.path.splitext(str(output_path or ""))[1].lower() == ".mov":
        args += ["-movflags", "+write_colr"]
    return args


def _preset_video_args(preset_id: str, custom_options: dict | None = None) -> list[str]:
    if preset_id == CUSTOM_SAVE_VIDEO_PRESET:
        spec = resolve_custom_export_options(custom_options)
        if spec["output_kind"] != CUSTOM_OUTPUT_KIND_VIDEO:
            raise ValueError("Custom PNG Sequence is not a video encode preset")
        return _custom_video_args(spec)
    return list(SAVE_VIDEO_PRESETS[preset_id]["video_args"])


def _preset_audio_args(preset_id: str, custom_options: dict | None = None) -> list[str]:
    if preset_id == CUSTOM_SAVE_VIDEO_PRESET:
        spec = resolve_custom_export_options(custom_options)
        return _custom_audio_args(spec)
    return list(SAVE_VIDEO_PRESETS[preset_id]["audio_args"])


def _encode_color_metadata(pix_fmt: str) -> dict:
    """Additive generation_params keys describing the encode's color handling.
    YUV encodes are BT.709-converted and tagged; RGB outputs carry the "rgb"
    sentinel. `color_managed: True` also marks post-color-management encodes
    apart from legacy untagged BT.601 exports (see resolve_source_color_interpretation)."""
    if pix_fmt in _YUV_ENCODE_PIX_FMTS:
        return {
            "color_managed": True,
            "color_space": "bt709",
            "color_primaries": "bt709",
            "color_transfer": "bt709",
            "color_range": "tv",
        }
    return {
        "color_managed": True,
        "color_space": "rgb",
        "color_primaries": "",
        "color_transfer": "",
        "color_range": "pc",
    }


def _preset_metadata(preset_id: str, custom_options: dict | None = None) -> dict:
    preset = SAVE_VIDEO_PRESETS[preset_id]
    if preset_id == CUSTOM_SAVE_VIDEO_PRESET:
        spec = resolve_custom_export_options(custom_options)
        extension = str(spec["extension"])
        description = str(preset.get("description") or "")
        audio_mode = "none"
        if spec["output_kind"] == CUSTOM_OUTPUT_KIND_VIDEO:
            audio_mode = _audio_mode_from_args(_custom_audio_args(spec))
        metadata = {
            "label": CUSTOM_SAVE_VIDEO_PRESET,
            "description": description,
            "extension": extension,
            "save_preset": CUSTOM_SAVE_VIDEO_PRESET,
            "codec": "png" if spec["output_kind"] == CUSTOM_OUTPUT_KIND_PNG_SEQUENCE else str(spec["video_codec"]),
            "pix_fmt": "rgb24" if spec["output_kind"] == CUSTOM_OUTPUT_KIND_PNG_SEQUENCE else str(spec["pix_fmt"]),
            "container": "png" if spec["output_kind"] == CUSTOM_OUTPUT_KIND_PNG_SEQUENCE else str(spec["container"]),
            "tensor_mode": str(spec["tensor_mode"]),
            "audio_mode": audio_mode,
            "browser_preview_compatible": bool(spec["browser_preview_compatible"]),
            "custom_output_kind": str(spec["output_kind"]),
            "custom_container": str(spec["container"]),
            "custom_video_codec": str(spec["video_codec"]),
            "custom_pix_fmt": str(spec["pix_fmt"]),
            "custom_crf": int(spec["crf"]),
            "custom_encoder_preset": str(spec["encoder_preset"]),
            "custom_audio_codec": str(spec["audio_codec"]),
            "custom_audio_bitrate_kbps": int(spec["audio_bitrate_kbps"]),
            "custom_png_compression": int(spec["png_compression"]),
        }
        metadata.update(_encode_color_metadata(str(metadata["pix_fmt"])))
        return metadata
    metadata = {
        "label": preset_id,
        "description": str(preset.get("description") or ""),
        "extension": str(preset["extension"]),
        "save_preset": preset_id,
        "codec": str(preset.get("codec") or ""),
        "pix_fmt": str(preset.get("pix_fmt") or ""),
        "container": str(preset["extension"]).lstrip("."),
        "tensor_mode": str(preset["tensor_mode"]),
        "audio_mode": _audio_mode_from_args(list(preset.get("audio_args") or [])),
        "browser_preview_compatible": bool(preset.get("browser_preview_compatible", True)),
    }
    metadata.update(_encode_color_metadata(str(metadata["pix_fmt"])))
    return metadata


def metadata_for_save_preset(preset_id: str | None, custom_options: dict | None = None) -> dict:
    return _preset_metadata(normalize_save_preset(preset_id), custom_options)


def _escape_ffmetadata(value: str) -> str:
    text = str(value)
    replacements = {
        "\\": "\\\\",
        "=": "\\=",
        ";": "\\;",
        "#": "\\#",
        "\n": "\\n",
        "\r": "\\r",
    }
    return "".join(replacements.get(char, char) for char in text)


def _write_ffmetadata_file(metadata: dict[str, str]) -> str:
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        delete=False,
        suffix=".ffmetadata",
    )
    try:
        handle.write(";FFMETADATA1\n")
        for key, value in metadata.items():
            if not key:
                continue
            # Backstop: a lone surrogate cannot be written as UTF-8 and used to
            # fail the save. JSON payloads arrive ASCII-escaped instead
            # (`json_text.dumps_utf8`); anything else is scrubbed here.
            line = f"{_escape_ffmetadata(str(key))}={_escape_ffmetadata(str(value))}\n"
            handle.write(scrub(line))
        return handle.name
    finally:
        handle.close()


def _video_args_with_metadata_movflags(video_args: list[str], output_path: str) -> list[str]:
    ext = os.path.splitext(str(output_path or ""))[1].lower()
    if ext not in {".mp4", ".m4v", ".mov"}:
        return video_args
    args = list(video_args)
    for index, value in enumerate(args):
        if value != "-movflags" or index + 1 >= len(args):
            continue
        flags = str(args[index + 1] or "")
        if "use_metadata_tags" not in flags:
            prefix = "+" if flags.startswith("+") else ""
            normalized = flags.lstrip("+")
            parts = [part for part in normalized.split("+") if part]
            parts.append("use_metadata_tags")
            args[index + 1] = prefix + "+".join(parts)
        return args
    args += ["-movflags", "+use_metadata_tags"]
    return args


def _encode_video_prepared(
    frames_iter: Iterable[np.ndarray],
    *,
    preset_id: str,
    output_path: str,
    fps: float,
    audio_path: str | None = None,
    custom_options: dict | None = None,
    timeout: int = 90,
    cancel_event=None,
    embed_metadata: dict[str, str] | None = None,
    progress_callback=None,
    expected_frame_count: int | None = None,
) -> dict:
    preset_id = normalize_save_preset(preset_id)
    if preset_id == CUSTOM_SAVE_VIDEO_PRESET:
        custom_spec = resolve_custom_export_options(custom_options)
        if custom_spec["output_kind"] != CUSTOM_OUTPUT_KIND_VIDEO:
            raise ValueError("Custom PNG Sequence must be saved through the PNG sequence path")
    audio_args = _preset_audio_args(preset_id, custom_options)
    frames, frame_count, h, w = _prepare_frame_stream(frames_iter)
    # `_prepare_frame_stream` only knows the length of an in-memory array. Streaming
    # callers (timeline export) pass a generator and must declare the count so the
    # audio mux below can still bound the output by the video's own duration.
    total_frames = frame_count if frame_count is not None else _finite_positive_int(expected_frame_count)
    fps_value = max(0.001, float(fps or 24.0))
    cmd = [
        get_ffmpeg_path(),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{w}x{h}",
        "-r",
        str(fps_value),
        "-i",
        "pipe:0",
    ]

    has_audio = bool(audio_path) and bool(audio_args)
    if has_audio:
        cmd += ["-i", str(audio_path)]

    ffmetadata_path = ""
    if embed_metadata:
        ffmetadata_path = _write_ffmetadata_file(embed_metadata)
        cmd += ["-i", ffmetadata_path]
        metadata_input_index = 2 if has_audio else 1
    else:
        metadata_input_index = -1

    video_args = _preset_video_args(preset_id, custom_options)
    if preset_id == CUSTOM_SAVE_VIDEO_PRESET:
        encode_codec = str(custom_spec["video_codec"])
        encode_pix_fmt = str(custom_spec["pix_fmt"])
    else:
        preset = SAVE_VIDEO_PRESETS[preset_id]
        encode_codec = str(preset.get("codec") or "")
        encode_pix_fmt = str(preset.get("pix_fmt") or "")
    video_args = video_args + _color_args_for_encode(encode_codec, encode_pix_fmt, w, h, output_path)
    if embed_metadata:
        video_args = _video_args_with_metadata_movflags(video_args, output_path)
    cmd += video_args
    if embed_metadata:
        cmd += ["-map_metadata", str(metadata_input_index)]
    if has_audio:
        cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy"]
        # Audio was already padded/trimmed and verified to this video window.
        # Keep every requested video frame; copying audio must never use -shortest.
        cmd += ["-t", f"{total_frames / fps_value:.12f}"]
    elif embed_metadata:
        cmd += ["-map", "0:v:0"]
    cmd += [str(output_path), "-y"]

    started_at = time.perf_counter()
    try:
        _run_ffmpeg_streaming_frames(
            cmd,
            frames,
            timeout=timeout,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )
    except subprocess.TimeoutExpired:
        logger.warning("ffmpeg timeout: encode_video output=%s", output_path)
        raise
    except MediaOperationCancelled:
        try:
            if os.path.isfile(output_path):
                os.remove(output_path)
        except OSError:
            pass
        raise
    finally:
        if ffmetadata_path:
            try:
                os.remove(ffmetadata_path)
            except OSError:
                pass
    frame_count_label = frame_count if frame_count is not None else "streamed"
    logger.debug("ffmpeg encode complete output=%s frames=%s duration=%.2fs", output_path, frame_count_label, time.perf_counter() - started_at)
    return _preset_metadata(preset_id, custom_options)


def _audio_codec_bitrate_from_args(args: list[str]) -> tuple[str, int | None]:
    codec = ""
    bitrate_kbps: int | None = None
    for idx, value in enumerate(args):
        if value == "-c:a" and idx + 1 < len(args):
            codec = str(args[idx + 1])
        elif value == "-b:a" and idx + 1 < len(args):
            raw = str(args[idx + 1]).strip().lower()
            try:
                if raw.endswith("k"):
                    bitrate_kbps = int(float(raw[:-1]))
                else:
                    bitrate_kbps = max(1, int(float(raw) / 1000.0))
            except (TypeError, ValueError):
                bitrate_kbps = None
    return codec, bitrate_kbps


def audio_only_export_spec(
    preset_id: str | None,
    custom_options: dict | None = None,
) -> dict:
    preset_id = normalize_save_preset(preset_id)
    from .audio_pipeline import delivery_precision
    audio_args = _preset_audio_args(preset_id, custom_options)
    codec, bitrate_kbps = _audio_codec_bitrate_from_args(audio_args)
    bits = None
    if "-bits_per_raw_sample" in audio_args:
        bits = int(audio_args[audio_args.index("-bits_per_raw_sample") + 1])

    if codec == "none" or not codec:
        raise ValueError("Selected preset does not define an audio codec for audio-only export")
    if codec in {"aac", "alac"}:
        extension = ".m4a"
        container = "m4a"
    elif codec in {"pcm_s16le", "pcm_s24le"}:
        extension = ".wav"
        container = "wav"
    elif codec == "flac":
        extension = ".flac"
        container = "flac"
    else:
        raise ValueError(f"Unsupported audio-only codec: {codec}")

    metadata = _preset_metadata(preset_id, custom_options)
    metadata.update({
        "codec": codec,
        "pix_fmt": "",
        "container": container,
        "extension": extension,
        "audio_only": True,
        "video_stream": False,
        "audio_mode": f"{codec} {bitrate_kbps}k".strip() if codec == "aac" and bitrate_kbps else codec,
    })
    return {
        "codec": codec,
        "container": container,
        "extension": extension,
        "bitrate_kbps": bitrate_kbps,
        "bits": delivery_precision(codec, bits),
        "metadata": metadata,
    }


def discard_audio_file(path):
    """Best-effort recovery cleanup must not destroy an otherwise valid result."""
    try:
        if path and os.path.isfile(path):
            os.remove(path)
        return True
    except OSError as exc:
        logger.warning("Could not remove incomplete audio file %s: %s", path, exc)
        return False


def audio_failure_alert(output_path, exc):
    reason = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return f"Saved {os.path.basename(output_path)} without audio: {reason[:400]}"


def encode_video(
    frames_iter: Iterable[np.ndarray], *, preset_id: str, output_path: str, fps: float,
    audio_path: str | None = None, custom_options: dict | None = None, timeout: int = 90,
    cancel_event=None, embed_metadata: dict[str, str] | None = None, progress_callback=None,
    expected_frame_count: int | None = None, audio_sidecar_path: str | None = None,
    work_dir: str | None = None, allow_audio_fallback: bool = False,
) -> dict:
    """Verify audio before video work; Save/Preview may retain video if preparation fails."""
    from contextlib import ExitStack
    from .audio_pipeline import copy_audio_file, prepared_audio
    args = _preset_audio_args(normalize_save_preset(preset_id), custom_options)
    frames, count, _h, _w = _prepare_frame_stream(frames_iter)
    count = count if count is not None else _finite_positive_int(expected_frame_count)
    kwargs = dict(preset_id=preset_id, output_path=output_path, fps=fps,
                  custom_options=custom_options, timeout=timeout, cancel_event=cancel_event,
                  embed_metadata=embed_metadata, progress_callback=progress_callback,
                  expected_frame_count=count)
    try:
        with ExitStack() as stack:
            delivery, alerts = None, []
            if audio_path and args:
                if count <= 0:
                    raise ValueError("Audio-bearing video exports require an authoritative frame count")
                try:
                    delivery = stack.enter_context(prepared_audio(
                        audio_path, args, duration=count / max(.001, float(fps or 24.0)),
                        cancel_event=cancel_event, timeout=timeout, work_dir=work_dir))
                except MediaOperationCancelled:
                    raise
                except Exception as exc:
                    if not allow_audio_fallback:
                        raise
                    logger.warning("Audio preparation failed for %s: %s", output_path, exc)
                    alerts.append(audio_failure_alert(output_path, exc))
            # Only preparation is recoverable. A video failure must never retry
            # an exhausted stream or mask the original encoder error.
            metadata = _encode_video_prepared(frames, audio_path=delivery[0] if delivery else None, **kwargs)
            metadata["has_audio"] = delivery is not None
            metadata["audio_sidecar_ready"] = False
            if delivery:
                _, prepared, result = delivery
                metadata["audio_processing"] = result
                metadata["warnings"] = result["warnings"]
                if audio_sidecar_path:
                    try:
                        copy_audio_file(prepared, audio_sidecar_path, cancel_event=cancel_event)
                        metadata["audio_sidecar_ready"] = True
                    except MediaOperationCancelled:
                        raise
                    except Exception as exc:
                        logger.warning("Prepared take audio copy failed for %s: %s", output_path, exc)
                        discard_audio_file(audio_sidecar_path)
                        alerts.append(f"Saved {os.path.basename(output_path)}, but its timeline audio could not be created")
            if alerts:
                metadata["alerts"] = alerts
            return metadata
    except BaseException:
        for path in (output_path, audio_sidecar_path):
            discard_audio_file(path)
        raise
    finally:
        close = getattr(frames, "close", None)
        if close:
            close()


def encode_audio(
    input_wav: str, output_path: str, *, codec: str, container: str,
    bitrate_kbps: int | None = None, timeout: int | float | None = 90,
    cancel_event=None, bits: int | None = None, audio_sidecar_path: str | None = None,
    work_dir: str | None = None,
) -> dict:
    """Encode verified delivery audio, preserving the prepared float sidecar if requested."""
    from .audio_pipeline import copy_audio_file, prepared_audio
    if container not in {"m4a", "wav", "flac"}:
        raise ValueError(f"Unsupported audio container: {container}")
    args = ["-c:a", codec]
    if codec == "aac":
        args += ["-b:a", f"{bitrate_kbps or 192}k"]
    if bits:
        args += ["-bits_per_raw_sample", str(bits)]
    try:
        with prepared_audio(input_wav, args, timeout=timeout, cancel_event=cancel_event, work_dir=work_dir) as (encoded, prepared, result):
            copy_audio_file(encoded, output_path, cancel_event=cancel_event)
            if audio_sidecar_path:
                copy_audio_file(prepared, audio_sidecar_path, cancel_event=cancel_event)
            return {"audio_processing": result, "warnings": result["warnings"]}
    except BaseException:
        for path in (output_path, audio_sidecar_path):
            discard_audio_file(path)
        raise


# ── Proxy media ───────────────────────────────────────────────────────────────
# Browser-playable copies of video Chromium cannot decode. The policy (which
# sources need one, where they live, when they build) is `server/proxy_media.py`;
# these are only the ffmpeg/ffprobe halves.

_BANNER_INPUT_FORMAT_RE = re.compile(r"Input #0,\s*(?P<format>.+?),\s*from\s")
_BANNER_VIDEO_CODEC_RE = re.compile(r"Video:\s*(?P<codec>[A-Za-z0-9_]+)(?:\s*\((?P<paren>[^)]*)\))?")
_FFMPEG_FRAME_COUNT_RE = re.compile(r"frame=\s*(?P<value>\d+)")


def probe_video_stream_info(path: str) -> dict:
    """``{format_name, codec_name, profile, pix_fmt, probed}`` of the first video stream.

    ffprobe first, the ``ffmpeg -i`` banner otherwise (imageio-ffmpeg ships no
    ffprobe). Nothing is decoded. ``probed`` is False when neither tool answered."""
    info = {"format_name": "", "codec_name": "", "profile": "", "pix_fmt": "", "probed": False}
    try:
        data = _ffprobe_json(path, "stream=codec_name,profile,pix_fmt:format=format_name", select_streams="v:0")
    except Exception:
        data = {}
    stream = next(iter(data.get("streams", []) or []), {}) if data else {}
    if stream:
        info.update({
            "format_name": str((data.get("format") or {}).get("format_name") or "").lower(),
            "codec_name": str(stream.get("codec_name") or "").lower(),
            "profile": str(stream.get("profile") or "").lower(),
            "pix_fmt": str(stream.get("pix_fmt") or "").lower(),
            "probed": True,
        })
        return info
    text = _ffmpeg_input_text(path)
    video_line = next((line for line in (text or "").splitlines() if "Video:" in line), "")
    if not video_line:
        return info
    format_match = _BANNER_INPUT_FORMAT_RE.search(text)
    codec_match = _BANNER_VIDEO_CODEC_RE.search(video_line)
    pix_match = _BANNER_PIX_FMT_RE.search(video_line[video_line.index("Video:"):])
    paren = (codec_match.group("paren") or "") if codec_match else ""
    info.update({
        "format_name": (format_match.group("format") if format_match else "").strip().lower(),
        "codec_name": (codec_match.group("codec") if codec_match else "").lower(),
        # "(avc1 / 0x31637661)" is a fourcc, not a profile.
        "profile": "" if "/" in paren else paren.strip().lower(),
        "pix_fmt": (pix_match.group(1) if pix_match else "").lower(),
        "probed": True,
    })
    return info


def _count_timeout(path: str) -> float:
    """Reading the whole file: a minute plus a second per 50 MB (an HDD-safe pace)."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return 60.0 + size / 50_000_000


def count_video_packets(path: str, *, cancel_event=None, low_priority: bool = False) -> int:
    """Packets in the first video stream, without decoding: an ``ffmpeg`` stream copy
    into the null muxer (ffprobe is often absent). Cancellable. 0 when it cannot be
    counted. An edit list can make this larger than what decodes; see
    ``count_decoded_frames``."""
    try:
        text = run_ffmpeg_command(
            [get_ffmpeg_path(), "-hide_banner", "-nostdin", "-i", str(path), "-map", "0:v:0",
             "-c", "copy", "-f", "null", "-"],
            timeout=_count_timeout(path), cancel_event=cancel_event, low_priority=low_priority,
            return_stderr=True,
        )
    except MediaOperationCancelled:
        raise
    except Exception:
        return 0
    matches = _FFMPEG_FRAME_COUNT_RE.findall(text or "")
    return _finite_positive_int(matches[-1]) if matches else 0


def count_decoded_frames(path: str, *, cancel_event=None, low_priority: bool = False) -> int:
    """Frames the first video stream decodes to (an edit list drops some packets). A
    full decode: used only when the packet count and a proxy disagree."""
    try:
        text = run_ffmpeg_command(
            [get_ffmpeg_path(), "-hide_banner", "-nostdin", "-threads", str(proxy_thread_cap()),
             "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "null", "-"],
            timeout=_count_timeout(path) * 4, cancel_event=cancel_event, low_priority=low_priority,
            return_stderr=True,
        )
    except MediaOperationCancelled:
        raise
    except Exception:
        return 0
    matches = _FFMPEG_FRAME_COUNT_RE.findall(text or "")
    return _finite_positive_int(matches[-1]) if matches else 0


def proxy_encode_timeout_seconds(preset_id: str, frame_count: int, width: int, height: int) -> int:
    """A proxy decodes a heavy source and encodes at below-normal priority: the Save
    Video estimate for its preset plus a decode allowance, three times over."""
    frames = max(1, int(frame_count or 1))
    megapixel_frames = frames * max(1, int(width or 1)) * max(1, int(height or 1)) / 1_000_000
    decode_seconds = 30 + int(math.ceil(megapixel_frames * 0.1))
    encode_seconds = save_video_encode_timeout_seconds(preset_id, frames, width, height)
    return int(min(6 * MAX_SAVE_VIDEO_ENCODE_TIMEOUT_SECONDS, (encode_seconds + decode_seconds) * 3))


def proxy_thread_cap() -> int:
    """Half the logical cores, at least 2: bounds x264's frame threads and so its RAM."""
    return max(2, (os.cpu_count() or 2) // 2)


def encode_proxy(
    source_path: str,
    output_path: str,
    *,
    preset_id: str,
    width: int,
    height: int,
    frame_count: int,
    input_color: tuple[str, str] | None,
    timeout: int | float | None,
    cancel_event=None,
    low_priority: bool = True,
    threads: int | None = None,
    progress_callback=None,
) -> None:
    """Transcode ``source_path`` to a browser-playable MP4 at full resolution.

    Video uses the Save Video preset's own arguments with BT.709 conversion from the
    source's interpretation; audio is a lossless FLAC copy of the first audio stream
    (absent when the source has none). Every source packet becomes one output frame
    (``-fps_mode passthrough`` bounded by ``-frames:v``), so the caller can check parity."""
    spec = SAVE_VIDEO_PRESETS.get(preset_id) or {}
    if spec.get("codec") != "libx264":
        raise ValueError(f"Not a proxy preset: {preset_id}")
    pix_fmt = str(spec.get("pix_fmt") or "yuv420p")
    video_args = list(spec["video_args"])
    thread_cap = str(int(threads or proxy_thread_cap()))
    cmd = [
        get_ffmpeg_path(), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        # Decoder threads too: ProRes/FFV1 decoders otherwise take every core, and RAM.
        "-threads", thread_cap,
        "-i", str(source_path),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
        "-fps_mode", "passthrough",
    ]
    if frame_count and int(frame_count) > 0:
        cmd += ["-frames:v", str(int(frame_count))]
    cmd += _color_args_for_encode(str(spec.get("codec") or ""), pix_fmt, width, height, output_path,
                                  input_color=input_color)
    cmd += video_args
    cmd += ["-threads", thread_cap]
    cmd += ["-c:a", "flac", "-bits_per_raw_sample", "24"]
    progress_path = ""
    on_poll = None
    if progress_callback is not None:
        handle = tempfile.NamedTemporaryFile(prefix="sonder_proxy_progress_", suffix=".txt",
                                             dir=transient_temp_dir(), delete=False)
        handle.close()
        progress_path = handle.name
        cmd += ["-progress", progress_path, "-stats_period", "0.5"]
        polled = {"at": 0.0, "frame": -1}

        def on_poll():
            now = time.monotonic()
            if now - polled["at"] < 0.5:
                return
            polled["at"] = now
            try:
                with open(progress_path, "rb") as progress_file:
                    progress_file.seek(0, os.SEEK_END)
                    progress_file.seek(max(0, progress_file.tell() - 512))
                    tail = progress_file.read().decode("ascii", errors="ignore")
            except OSError:
                return
            matches = _FFMPEG_FRAME_COUNT_RE.findall(tail)
            frame = _finite_positive_int(matches[-1]) if matches else 0
            if frame != polled["frame"]:
                polled["frame"] = frame
                try:
                    progress_callback(frame)
                except Exception:
                    pass

    cmd += ["-f", "mp4", str(output_path)]
    try:
        run_ffmpeg_command(cmd, timeout=timeout, cancel_event=cancel_event, low_priority=low_priority,
                           on_poll=on_poll)
    finally:
        if progress_path:
            try:
                os.remove(progress_path)
            except OSError:
                pass
