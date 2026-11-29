"""In-memory MLX-VLM runner for native-video v8.

The runner reads only the requested interval from the original video into a
numpy array.  It never creates JPEG/PNG files or a derived video.  ``worker``
mode keeps one model loaded while consuming JSONL requests for one pass.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from scripts.native_video_contract import strict_json_loads
    from scripts.native_video_executables import resolve_media_executable
except ModuleNotFoundError:
    from native_video_contract import strict_json_loads
    from native_video_executables import resolve_media_executable


MODEL_INPUT_MAX_EDGE = 1920
DECODER_POLICY = "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-map0-nostdin-cachehash-timeout-v5"
DEFAULT_DECODE_TIMEOUT_SECONDS = 180.0
MAX_CACHE_FRAMES = 32
MAX_CACHE_METADATA_BYTES = 64 * 1024
MAX_CACHE_HEADER_BYTES = 64 * 1024
MAX_CACHE_PIXEL_BYTES = MAX_CACHE_FRAMES * 3 * MODEL_INPUT_MAX_EDGE * MODEL_INPUT_MAX_EDGE
MODEL_LOAD_COUNT = 0


def validate_worker_request(request: dict[str, Any]) -> None:
    for key in (
        "request_id",
        "clip_id",
        "chunk_id",
        "role",
        "source_sha256",
        "segment_plan_sha256",
        "model_id",
        "model_revision",
        "sample_cache_path",
        "prompt",
    ):
        if not isinstance(request.get(key), str) or not request[key]:
            raise ValueError(f"worker request {key} must be a non-empty string")
    if request["role"] not in {
        "generator",
        "blind_reviewer",
        "adjudicator",
    }:
        raise ValueError("worker request role is invalid")
    try:
        start = float(request["start_seconds"])
        end = float(request["end_seconds"])
        fps = float(request["fps"])
        max_edge = int(request["max_edge"])
        max_tokens = int(request["max_tokens"])
        temperature = float(request.get("temperature", 0.0))
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise ValueError("worker request numeric fields are invalid") from exc
    if (
        not all(math.isfinite(value) for value in (start, end, fps, temperature))
        or start < 0
        or end <= start
        or fps <= 0
        or not 64 <= max_edge <= MODEL_INPUT_MAX_EDGE
        or not 1 <= max_tokens <= 4096
        or temperature < 0
        or request.get("thinking_mode", "disabled")
        not in {"enabled", "disabled", "adaptive"}
    ):
        raise ValueError("worker request numeric fields are out of bounds")
    if len(request["prompt"]) > 2 * 1024 * 1024:
        raise ValueError("worker request prompt exceeds the size limit")
    if request.get("json_schema") is not None and not isinstance(
        request["json_schema"],
        dict,
    ):
        raise ValueError("worker request json_schema must be an object")


@dataclass(frozen=True)
class MemoryVideo:
    frames: Any
    sample_times: tuple[float, ...]
    source_fps: float
    sample_fps: float
    start_seconds: float
    end_seconds: float
    decoder: str = "opencv"
    ffmpeg_argv: tuple[str, ...] = ()
    decode_ms: int | None = None


def sample_plan_sha256(sample_times: tuple[float, ...] | list[float], sample_fps: float) -> str:
    payload = {
        "sample_fps": round(float(sample_fps), 9),
        "sample_times": [round(float(value), 9) for value in sample_times],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def sample_pixels_sha256(frames: Any) -> str:
    payload = json.dumps(
        {"shape": list(frames.shape), "dtype": str(frames.dtype)},
        separators=(",", ":"),
    ).encode("ascii")
    digest = hashlib.sha256(payload)
    digest.update(frames.tobytes(order="C"))
    return digest.hexdigest()


def _pad_one_missing_tail_frame(
    raw: bytes,
    *,
    expected_count: int,
    frame_bytes: int,
    interval_reaches_source_end: bool,
) -> tuple[bytes, bool]:
    """Hold the final decoded frame only for a one-frame EOF rounding shortfall."""
    if len(raw) == expected_count * frame_bytes:
        return raw, False
    actual_count, remainder = divmod(len(raw), frame_bytes)
    if interval_reaches_source_end and remainder == 0 and actual_count == expected_count - 1 and actual_count > 0:
        return raw + raw[-frame_bytes:], True
    return raw, False


def _probe_video_metadata(path: Path) -> tuple[int, float, int, int, float]:
    timeout = float(
        os.environ.get(
            "NATIVE_VIDEO_FFPROBE_TIMEOUT_SECONDS",
            "60",
        )
    )
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("ffprobe timeout must be positive")
    command = [
        resolve_media_executable("ffprobe"),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,nb_frames,duration:format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(
            f"ffprobe timed out after {timeout:g} seconds for {path.name}"
        ) from exc
    if completed.returncode:
        raise ValueError(completed.stderr.strip() or f"Cannot probe video: {path}")
    try:
        payload = json.loads(completed.stdout)
        stream = payload["streams"][0]
        source_fps = float(Fraction(str(stream["r_frame_rate"])))
        duration = float(
            payload.get("format", {}).get("duration")
            or stream.get("duration")
        )
        width = int(stream["width"])
        height = int(stream["height"])
        raw_frames = stream.get("nb_frames")
        total_frames = (
            int(raw_frames)
            if raw_frames not in (None, "", "N/A")
            else max(1, int(round(duration * source_fps)))
        )
    except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"ffprobe returned unusable video metadata for {path}") from exc
    if (
        total_frames <= 0
        or not math.isfinite(source_fps)
        or source_fps <= 0
        or width <= 0
        or height <= 0
        or not math.isfinite(duration)
        or duration <= 0
    ):
        raise ValueError("video has no usable frame rate, dimensions, or duration")
    return total_frames, source_fps, width, height, duration


def read_video_interval(
    path: str | Path,
    *,
    start_seconds: float,
    end_seconds: float,
    fps: float,
    max_edge: int = MODEL_INPUT_MAX_EDGE,
) -> MemoryVideo:
    """Decode a deterministic half-open source interval to memory."""
    if (
        not math.isfinite(float(fps))
        or not math.isfinite(float(start_seconds))
        or not math.isfinite(float(end_seconds))
        or fps <= 0
        or start_seconds < 0
        or end_seconds <= start_seconds
        or max_edge < 64
        or max_edge > MODEL_INPUT_MAX_EDGE
    ):
        raise ValueError("invalid interval, fps, or max_edge")
    import numpy as np

    resolved_path = Path(path).expanduser().resolve(strict=True)
    video_path = str(resolved_path)
    (
        total_frames,
        source_fps,
        source_width,
        source_height,
        duration,
    ) = _probe_video_metadata(resolved_path)
    start = min(float(start_seconds), duration)
    end = min(float(end_seconds), duration)
    if end <= start:
        raise ValueError("interval is outside video duration")
    requested_samples = (end - start) * fps
    if (
        not math.isfinite(requested_samples)
        or requested_samples > MAX_CACHE_FRAMES + 1e-9
    ):
        raise ValueError(
            f"sample plan exceeds the {MAX_CACHE_FRAMES}-frame limit"
        )
    count = max(1, int(math.ceil(requested_samples - 1e-9)))
    times = tuple(min(end - 1e-9, start + index / fps) for index in range(count))
    scale = min(1.0, max_edge / max(source_width, source_height))
    target_width = max(2, int(round(source_width * scale / 2.0)) * 2)
    target_height = max(2, int(round(source_height * scale / 2.0)) * 2)
    common = [
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start:.9f}",
        "-t",
        f"{end - start:.9f}",
        "-i",
        video_path,
        "-map",
        "0:v:0",
        "-an",
        "-vf",
        f"fps=fps={fps:.12g}:start_time=0:round=near,scale={target_width}:{target_height}",
        "-frames:v",
        str(count),
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    # VideoToolbox is a macOS-only fast path.  Windows CUDA deployment uses
    # one software RGB24 decode path so every role sees byte-identical pixels.
    attempts = (
        [
            ([resolve_media_executable("ffmpeg"), "-hwaccel", "videotoolbox", *common], "ffmpeg-videotoolbox"),
            ([resolve_media_executable("ffmpeg"), *common], "ffmpeg-software"),
        ]
        if platform.system() == "Darwin"
        else [([resolve_media_executable("ffmpeg"), *common], "ffmpeg-software")]
    )
    frame_bytes = target_width * target_height * 3
    expected_bytes = count * frame_bytes
    reaches_source_end = duration - end <= max(1.0 / fps, 2.0 / source_fps)
    failures = []
    decode_timeout = float(
        os.environ.get(
            "NATIVE_VIDEO_DECODE_TIMEOUT_SECONDS",
            str(DEFAULT_DECODE_TIMEOUT_SECONDS),
        )
    )
    if not math.isfinite(decode_timeout) or decode_timeout <= 0:
        raise ValueError("decode timeout must be positive")
    decode_started = time.monotonic()
    for command, decoder in attempts:
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                check=False,
                timeout=decode_timeout,
            )
        except subprocess.TimeoutExpired:
            failures.append(
                f"{decoder}: timed out after {decode_timeout:g} seconds"
            )
            continue
        raw, padded_tail = _pad_one_missing_tail_frame(
            completed.stdout,
            expected_count=count,
            frame_bytes=frame_bytes,
            interval_reaches_source_end=reaches_source_end,
        )
        if completed.returncode == 0 and len(raw) == expected_bytes:
            array = np.frombuffer(raw, dtype=np.uint8).reshape(
                count,
                target_height,
                target_width,
                3,
            )
            frames = np.transpose(array, (0, 3, 1, 2))
            effective_fps = len(times) / max(end - start, 1e-9)
            receipt_decoder = f"{decoder}-tail-pad-last" if padded_tail else decoder
            return MemoryVideo(
                frames,
                times,
                source_fps,
                effective_fps,
                start,
                end,
                receipt_decoder,
                tuple(command),
                round((time.monotonic() - decode_started) * 1000),
            )
        failures.append(
            f"{decoder}: rc={completed.returncode}, bytes={len(completed.stdout)}/{expected_bytes}, "
            f"stderr={completed.stderr.decode('utf-8', errors='replace')[-500:]}"
        )
    raise ValueError("ffmpeg interval decode failed: " + " | ".join(failures))


def read_video_samples(
    path: str | Path,
    *,
    sample_times: list[float] | tuple[float, ...],
    max_edge: int = MODEL_INPUT_MAX_EDGE,
) -> MemoryVideo:
    """Decode an explicit, ordered source-time sample plan to memory."""
    import numpy as np

    times = tuple(float(value) for value in sample_times)
    if (
        not times
        or len(times) > MAX_CACHE_FRAMES
        or any(not math.isfinite(value) or value < 0 for value in times)
    ):
        raise ValueError("sample_times must contain finite non-negative seconds")
    if any(current <= previous for previous, current in zip(times, times[1:])):
        raise ValueError("sample_times must be strictly increasing")
    if max_edge < 64 or max_edge > MODEL_INPUT_MAX_EDGE:
        raise ValueError(f"max_edge must be between 64 and {MODEL_INPUT_MAX_EDGE}")
    resolved_path = Path(path).expanduser().resolve(strict=True)
    (
        _total_frames,
        source_fps,
        source_width,
        source_height,
        duration,
    ) = _probe_video_metadata(resolved_path)
    if times[-1] >= duration:
        raise ValueError("sample plan is outside video duration")
    scale = min(1.0, max_edge / max(source_width, source_height))
    target_width = max(2, int(round(source_width * scale / 2.0)) * 2)
    target_height = max(2, int(round(source_height * scale / 2.0)) * 2)
    frame_bytes = target_width * target_height * 3
    timeout = float(
        os.environ.get(
            "NATIVE_VIDEO_DECODE_TIMEOUT_SECONDS",
            str(DEFAULT_DECODE_TIMEOUT_SECONDS),
        )
    )
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("decode timeout must be positive")
    frames = []
    decode_started = time.monotonic()
    last_command: list[str] = []
    for timestamp in times:
        command = [
            resolve_media_executable("ffmpeg"),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{timestamp:.9f}",
            "-i",
            str(resolved_path),
            "-map",
            "0:v:0",
            "-an",
            "-frames:v",
            "1",
            "-vf",
            f"scale={target_width}:{target_height}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
        last_command = command
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError(
                f"ffmpeg explicit sample timed out after {timeout:g} seconds"
            ) from exc
        if completed.returncode or len(completed.stdout) != frame_bytes:
            stderr = completed.stderr.decode("utf-8", errors="replace")[-500:]
            raise ValueError(
                "ffmpeg explicit sample failed: "
                f"rc={completed.returncode}, bytes={len(completed.stdout)}/{frame_bytes}, "
                f"stderr={stderr}"
            )
        frames.append(
            np.frombuffer(completed.stdout, dtype=np.uint8).reshape(
                target_height,
                target_width,
                3,
            )
        )
    array = np.transpose(np.stack(frames, axis=0), (0, 3, 1, 2))
    effective_fps = (
        (len(times) - 1) / (times[-1] - times[0])
        if len(times) > 1
        else 1.0
    )
    return MemoryVideo(
        array,
        times,
        source_fps,
        effective_fps,
        times[0],
        times[-1],
        "ffmpeg-software-explicit",
        tuple(last_command),
        round((time.monotonic() - decode_started) * 1000),
    )


def _atomic_numpy_save(path: Path, frames: Any) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            import numpy as np

            np.save(handle, frames, allow_pickle=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _atomic_text_write(path: Path, text: str) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def write_memory_video_cache(
    memory_video: MemoryVideo,
    cache_path: str | Path,
    *,
    source_sha256: str | None = None,
    clip_id: str | None = None,
    chunk_id: str | None = None,
    segment_plan_sha256: str | None = None,
    requested_fps: float | None = None,
) -> None:
    """Persist one decoded RGB24 sample plan for cross-process model roles."""
    import numpy as np

    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = np.asarray(memory_video.frames)
    if (
        frames.dtype != np.uint8
        or frames.ndim != 4
        or frames.shape[1] != 3
        or not 1 <= frames.shape[0] <= MAX_CACHE_FRAMES
        or not 2 <= frames.shape[2] <= MODEL_INPUT_MAX_EDGE
        or not 2 <= frames.shape[3] <= MODEL_INPUT_MAX_EDGE
        or frames.nbytes > MAX_CACHE_PIXEL_BYTES
    ):
        raise ValueError("sample cache frames must be uint8 NCHW RGB24")
    times = tuple(float(value) for value in memory_video.sample_times)
    if (
        len(times) != frames.shape[0]
        or any(not math.isfinite(value) or value < 0 for value in times)
        or any(current <= previous for previous, current in zip(times, times[1:]))
        or not math.isfinite(float(memory_video.sample_fps))
        or float(memory_video.sample_fps) <= 0
    ):
        raise ValueError("sample cache times and sample_fps are invalid")
    frame_sha = sample_pixels_sha256(frames)
    plan_sha = sample_plan_sha256(
        times,
        memory_video.sample_fps,
    )
    _atomic_numpy_save(path, frames)
    metadata = {
        "cache_format": "native-video-rgb24-npy-v2",
        "sample_times": list(times),
        "source_fps": memory_video.source_fps,
        "sample_fps": memory_video.sample_fps,
        "sample_plan_sha256": plan_sha,
        "sample_pixels_sha256": frame_sha,
        "shape": list(frames.shape),
        "dtype": str(frames.dtype),
        "start_seconds": memory_video.start_seconds,
        "end_seconds": memory_video.end_seconds,
        "decoder": memory_video.decoder,
        "ffmpeg_argv": list(memory_video.ffmpeg_argv),
        "decode_ms": memory_video.decode_ms,
        "source_sha256": source_sha256,
        "clip_id": clip_id,
        "chunk_id": chunk_id,
        "segment_plan_sha256": segment_plan_sha256,
        "requested_fps": requested_fps,
    }
    metadata_path = path.with_suffix(path.suffix + ".json")
    _atomic_text_write(
        metadata_path,
        json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
    )


def read_memory_video_cache(
    cache_path: str | Path,
    *,
    source_sha256: str | None = None,
    clip_id: str | None = None,
    chunk_id: str | None = None,
    segment_plan_sha256: str | None = None,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    requested_fps: float | None = None,
    max_edge: int | None = None,
) -> MemoryVideo:
    """Load a decoded sample cache written by ``write_memory_video_cache``."""
    import numpy as np

    path = Path(cache_path)
    metadata_path = path.with_suffix(path.suffix + ".json")
    if not path.is_file() or not metadata_path.is_file():
        raise ValueError("sample cache data or metadata is missing")
    if metadata_path.stat().st_size > MAX_CACHE_METADATA_BYTES:
        raise ValueError("sample cache metadata exceeds the size limit")
    metadata = strict_json_loads(metadata_path.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or metadata.get("cache_format") != "native-video-rgb24-npy-v2":
        raise ValueError("unsupported or missing sample cache format")
    expected_shape = metadata.get("shape")
    if (
        not isinstance(expected_shape, list)
        or len(expected_shape) != 4
        or any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in expected_shape
        )
    ):
        raise ValueError("sample cache metadata shape is invalid")
    count, channels, height, width = expected_shape
    if (
        not 1 <= count <= MAX_CACHE_FRAMES
        or channels != 3
        or not 2 <= height <= MODEL_INPUT_MAX_EDGE
        or not 2 <= width <= MODEL_INPUT_MAX_EDGE
        or metadata.get("dtype") != "uint8"
    ):
        raise ValueError("sample cache shape or dtype does not match metadata")
    expected_pixel_bytes = count * channels * height * width
    file_size = path.stat().st_size
    if (
        expected_pixel_bytes > MAX_CACHE_PIXEL_BYTES
        or file_size < expected_pixel_bytes
        or file_size > expected_pixel_bytes + MAX_CACHE_HEADER_BYTES
    ):
        raise ValueError("sample cache file size is inconsistent with metadata")
    times = tuple(float(value) for value in metadata["sample_times"])
    sample_fps = float(metadata["sample_fps"])
    source_fps = float(metadata["source_fps"])
    cache_start = float(metadata["start_seconds"])
    cache_end = float(metadata["end_seconds"])
    if (
        len(times) != count
        or any(not math.isfinite(value) or value < 0 for value in times)
        or any(current <= previous for previous, current in zip(times, times[1:]))
        or not math.isfinite(sample_fps)
        or sample_fps <= 0
        or not math.isfinite(source_fps)
        or source_fps <= 0
        or not math.isfinite(cache_start)
        or not math.isfinite(cache_end)
        or cache_end <= cache_start
    ):
        raise ValueError("sample cache timing metadata is invalid")
    if sample_plan_sha256(times, sample_fps) != metadata.get("sample_plan_sha256"):
        raise ValueError("sample cache plan hash does not match metadata")
    expected_identity = {
        "source_sha256": source_sha256,
        "clip_id": clip_id,
        "chunk_id": chunk_id,
        "segment_plan_sha256": segment_plan_sha256,
    }
    for key, expected in expected_identity.items():
        if expected is not None and str(metadata.get(key)) != str(expected):
            raise ValueError(f"sample cache {key} does not match request")
    numeric_expectations = {
        "start_seconds": (start_seconds, cache_start),
        "end_seconds": (end_seconds, cache_end),
        "requested_fps": (requested_fps, metadata.get("requested_fps")),
    }
    for key, (expected, actual) in numeric_expectations.items():
        if expected is None:
            continue
        try:
            if abs(float(actual) - float(expected)) > 1e-6:
                raise ValueError(f"sample cache {key} does not match request")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"sample cache {key} does not match request") from exc
    if max_edge is not None and max(height, width) > int(max_edge):
        raise ValueError("sample cache dimensions exceed the request max_edge")
    mapped = np.load(
        path,
        mmap_mode="r",
        allow_pickle=False,
        max_header_size=MAX_CACHE_HEADER_BYTES,
    )
    if (
        mapped.dtype != np.uint8
        or mapped.ndim != 4
        or list(mapped.shape) != expected_shape
    ):
        raise ValueError("sample cache NPY header does not match metadata")
    frames = np.array(mapped, dtype=np.uint8, order="C", copy=True)
    if sample_pixels_sha256(frames) != metadata.get("sample_pixels_sha256"):
        raise ValueError("sample cache pixel hash does not match metadata")
    return MemoryVideo(
        frames=frames,
        sample_times=times,
        source_fps=source_fps,
        sample_fps=sample_fps,
        start_seconds=cache_start,
        end_seconds=cache_end,
        decoder=str(metadata["decoder"]),
        ffmpeg_argv=tuple(str(value) for value in metadata.get("ffmpeg_argv", [])),
        decode_ms=(
            int(metadata["decode_ms"])
            if metadata.get("decode_ms") is not None
            else None
        ),
    )


def _load_model(model_id: str, revision: str):
    from mlx_vlm import load

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    model_and_processor = load(model_id, revision=revision)
    global MODEL_LOAD_COUNT
    MODEL_LOAD_COUNT += 1
    return model_and_processor


def ensure_model_preserves_samples(processor: Any, memory_video: MemoryVideo) -> None:
    """Fail closed if a processor would silently shorten the shared timeline."""
    video_processor = getattr(processor, "video_processor", None)
    fixed_count = getattr(video_processor, "num_frames", None)
    if (
        isinstance(fixed_count, int)
        and not isinstance(fixed_count, bool)
        and fixed_count > 0
        and len(memory_video.sample_times) > fixed_count
    ):
        raise ValueError(
            "model video processor would reduce "
            f"{len(memory_video.sample_times)} samples to {fixed_count}; "
            "shorten the chunk or lower fps so model-visible timestamps remain exact"
        )


def generate_memory_video(
    model: Any,
    processor: Any,
    *,
    prompt: str,
    memory_video: MemoryVideo,
    max_tokens: int,
    temperature: float,
    thinking_mode: str,
    json_schema: dict[str, Any] | None = None,
) -> str:
    from mlx_vlm import generate
    from mlx_vlm.prompt_utils import apply_chat_template

    ensure_model_preserves_samples(processor, memory_video)
    rendered_prompt = apply_chat_template(
        processor,
        model.config,
        prompt,
        video=["memory://native-video-interval"],
        fps=[memory_video.sample_fps],
        thinking_mode=thinking_mode,
    )
    generation_kwargs: dict[str, Any] = {}
    if json_schema is not None:
        from mlx_vlm.structured import build_json_schema_logits_processor

        generation_kwargs["logits_processors"] = [
            build_json_schema_logits_processor(processor.tokenizer, json_schema)
        ]
    result = generate(
        model,
        processor,
        rendered_prompt,
        # The MLX-VLM 0.6.7 dispatcher applies ``video or None`` internally;
        # wrap the numpy array in a list so its truth value is never tested.
        video=[memory_video.frames],
        fps=memory_video.sample_fps,
        max_tokens=max_tokens,
        temperature=temperature,
        enable_thinking=thinking_mode == "enabled",
        verbose=False,
        **generation_kwargs,
    )
    return str(result.text)


def _memory_for_request(request: dict[str, Any]) -> MemoryVideo:
    cache_path = request.get("sample_cache_path")
    if cache_path:
        return read_memory_video_cache(
            str(cache_path),
            source_sha256=(
                str(request["source_sha256"])
                if request.get("source_sha256") is not None
                else None
            ),
            clip_id=(
                str(request["clip_id"])
                if request.get("clip_id") is not None
                else None
            ),
            chunk_id=(
                str(request["chunk_id"])
                if request.get("chunk_id") is not None
                else None
            ),
            segment_plan_sha256=(
                str(request["segment_plan_sha256"])
                if request.get("segment_plan_sha256") is not None
                else None
            ),
            start_seconds=float(request["start_seconds"]),
            end_seconds=float(request["end_seconds"]),
            requested_fps=float(request["fps"]),
            max_edge=int(request.get("max_edge", MODEL_INPUT_MAX_EDGE)),
        )
    explicit_times = request.get("sample_times")
    max_edge = int(request.get("max_edge", MODEL_INPUT_MAX_EDGE))
    if explicit_times is not None:
        return read_video_samples(
            request["video_path"],
            sample_times=explicit_times,
            max_edge=max_edge,
        )
    return read_video_interval(
        request["video_path"],
        start_seconds=float(request["start_seconds"]),
        end_seconds=float(request["end_seconds"]),
        fps=float(request["fps"]),
        max_edge=max_edge,
    )


def _request(model: Any, processor: Any, request: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        decode_started = time.monotonic()
        memory = _memory_for_request(request)
        cache_load_ms = round((time.monotonic() - decode_started) * 1000)
        generate_started = time.monotonic()
        stdout = generate_memory_video(
            model, processor, prompt=request["prompt"], memory_video=memory,
            max_tokens=int(request["max_tokens"]), temperature=float(request.get("temperature", 0.0)),
            thinking_mode=str(request.get("thinking_mode", "disabled")),
            json_schema=request.get("json_schema"),
        )
        generate_ms = round((time.monotonic() - generate_started) * 1000)
        sample_plan = sample_plan_sha256(memory.sample_times, memory.sample_fps)
        pixel_sha = sample_pixels_sha256(memory.frames)
        return {
            "request_id": request.get("request_id"), "clip_id": request.get("clip_id"),
            "chunk_id": request.get("chunk_id"), "role": request.get("role"),
            "source_sha256": request.get("source_sha256"), "segment_plan_sha256": request.get("segment_plan_sha256"),
            "model_id": request.get("model_id"), "model_revision": request.get("model_revision"),
            "runtime_config": request.get("runtime_config"), "stdout": stdout, "stderr": "", "returncode": 0,
            "sample_count": len(memory.sample_times), "sample_times": list(memory.sample_times),
            "sample_fps": memory.sample_fps, "sample_plan_sha256": sample_plan,
            "sample_width": int(memory.frames.shape[3]), "sample_height": int(memory.frames.shape[2]),
            "sample_pixels_sha256": pixel_sha,
            "decoder": memory.decoder,
            "ffmpeg_argv": list(memory.ffmpeg_argv),
            "decode_ms": (
                memory.decode_ms
                if memory.decode_ms is not None
                else cache_load_ms
            ),
            "preprocess_ms": None,
            "generate_ms": generate_ms,
            "output_tokens": None,
            "peak_vram_mb": None,
            "gpu_utilization_percent": None,
            "model_load_count": MODEL_LOAD_COUNT,
            "wall_time_ms": round((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        return {
            "request_id": request.get("request_id"), "clip_id": request.get("clip_id"),
            "chunk_id": request.get("chunk_id"), "role": request.get("role"),
            "source_sha256": request.get("source_sha256"), "segment_plan_sha256": request.get("segment_plan_sha256"),
            "model_id": request.get("model_id"), "model_revision": request.get("model_revision"),
            "runtime_config": request.get("runtime_config"), "stdout": "", "stderr": str(exc), "returncode": 1,
            "sample_count": None, "sample_times": [], "sample_fps": None, "sample_plan_sha256": None,
            "sample_width": None, "sample_height": None, "sample_pixels_sha256": None,
            "decoder": None,
            "ffmpeg_argv": [],
            "decode_ms": None,
            "preprocess_ms": None,
            "generate_ms": None,
            "output_tokens": None,
            "peak_vram_mb": None,
            "gpu_utilization_percent": None,
            "model_load_count": MODEL_LOAD_COUNT,
            "wall_time_ms": round((time.monotonic() - started) * 1000),
        }


def _worker_protocol_error(
    request: dict[str, Any] | None,
    *,
    model_id: str,
    revision: str,
    error: str,
) -> dict[str, Any]:
    request = request or {}
    return {
        "request_id": request.get("request_id"),
        "clip_id": request.get("clip_id"),
        "chunk_id": request.get("chunk_id"),
        "role": request.get("role"),
        "source_sha256": request.get("source_sha256"),
        "segment_plan_sha256": request.get("segment_plan_sha256"),
        "model_id": model_id,
        "model_revision": revision,
        "runtime_config": request.get("runtime_config"),
        "stdout": "",
        "stderr": error,
        "returncode": 1,
        "sample_count": None,
        "sample_times": [],
        "sample_fps": None,
        "sample_plan_sha256": None,
        "sample_width": None,
        "sample_height": None,
        "sample_pixels_sha256": None,
        "decoder": None,
        "ffmpeg_argv": [],
        "decode_ms": None,
        "preprocess_ms": None,
        "generate_ms": None,
        "output_tokens": None,
        "peak_vram_mb": None,
        "gpu_utilization_percent": None,
        "model_load_count": MODEL_LOAD_COUNT,
        "wall_time_ms": 0,
    }


def worker_main(model_id: str, revision: str) -> int:
    with redirect_stdout(sys.stderr):
        model, processor = _load_model(model_id, revision)
    for line in sys.stdin:
        if not line.strip():
            continue
        request: dict[str, Any] | None = None
        try:
            decoded = strict_json_loads(line)
            if not isinstance(decoded, dict):
                raise TypeError("worker request must be a JSON object")
            request = decoded
            if (
                str(request.get("model_id")) != model_id
                or str(request.get("model_revision")) != revision
            ):
                raise ValueError("worker request model identity mismatch")
            validate_worker_request(request)
            with redirect_stdout(sys.stderr):
                response = _request(model, processor, request)
        except Exception:
            response = _worker_protocol_error(
                request,
                model_id=model_id,
                revision=revision,
                error=traceback.format_exc(),
            )
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def once_main(args: argparse.Namespace) -> int:
    with redirect_stdout(sys.stderr):
        model, processor = _load_model(args.model, args.revision)
        memory = (
            read_video_samples(
                args.video,
                sample_times=strict_json_loads(args.sample_times_json),
                max_edge=args.max_edge,
            )
            if args.sample_times_json
            else read_video_interval(
                args.video,
                start_seconds=args.start_seconds,
                end_seconds=args.end_seconds,
                fps=args.fps,
                max_edge=args.max_edge,
            )
        )
        output = generate_memory_video(
            model, processor, prompt=args.prompt, memory_video=memory,
            max_tokens=args.max_tokens, temperature=args.temperature, thinking_mode=args.thinking_mode,
            json_schema=(
                strict_json_loads(args.json_schema_json)
                if args.json_schema_json
                else None
            ),
        )
    sys.stdout.write(output)
    sys.stdout.flush()
    receipt = {
        "sample_count": len(memory.sample_times),
        "sample_times": list(memory.sample_times),
        "sample_fps": memory.sample_fps,
        "sample_plan_sha256": sample_plan_sha256(memory.sample_times, memory.sample_fps),
        "sample_width": int(memory.frames.shape[3]),
        "sample_height": int(memory.frames.shape[2]),
        "sample_pixels_sha256": sample_pixels_sha256(memory.frames),
        "decoder": memory.decoder,
        "ffmpeg_argv": list(memory.ffmpeg_argv),
        "decode_ms": memory.decode_ms,
        "preprocess_ms": None,
        "generate_ms": None,
        "output_tokens": None,
        "peak_vram_mb": None,
        "gpu_utilization_percent": None,
        "model_load_count": MODEL_LOAD_COUNT,
    }
    sys.stderr.write("NATIVE_VIDEO_RECEIPT:" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="mode", required=True)
    worker = subparsers.add_parser("worker")
    worker.add_argument("--model", required=True)
    worker.add_argument("--revision", required=True)
    once = subparsers.add_parser("once")
    once.add_argument("--model", required=True)
    once.add_argument("--revision", required=True)
    once.add_argument("--video", required=True)
    once.add_argument("--start-seconds", type=float, required=True)
    once.add_argument("--end-seconds", type=float, required=True)
    once.add_argument("--fps", type=float, required=True)
    once.add_argument("--max-edge", type=int, default=MODEL_INPUT_MAX_EDGE)
    once.add_argument("--prompt", required=True)
    once.add_argument("--max-tokens", type=int, required=True)
    once.add_argument("--temperature", type=float, default=0.0)
    once.add_argument("--thinking-mode", choices=("enabled", "disabled", "adaptive"), default="disabled")
    once.add_argument("--sample-times-json")
    once.add_argument("--json-schema-json")
    args = parser.parse_args()
    if args.mode == "worker":
        return worker_main(args.model, args.revision)
    return once_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
