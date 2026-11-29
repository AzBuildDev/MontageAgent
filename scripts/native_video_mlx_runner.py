"""In-memory MLX-VLM runner for native-video v7.

The runner reads only the requested interval from the original video into a
numpy array.  It never creates JPEG/PNG files or a derived video.  ``worker``
mode keeps one model loaded while consuming JSONL requests for one pass.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


DEFAULT_MODEL_ID = "mlx-community/Qwen3.5-9B-MLX-4bit"
DEFAULT_MODEL_REVISION = "938d8919941c6e7efd3c7150eff7fe9d12afa631"
MODEL_INPUT_MAX_EDGE = 1920
DECODER_POLICY = "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-v2"


@dataclass(frozen=True)
class MemoryVideo:
    frames: Any
    sample_times: tuple[float, ...]
    source_fps: float
    sample_fps: float
    start_seconds: float
    end_seconds: float
    decoder: str = "opencv"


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


def _resize_frame(frame: Any, cv2: Any, max_edge: int = MODEL_INPUT_MAX_EDGE) -> Any:
    height, width = frame.shape[:2]
    longest = max(height, width)
    if longest <= max_edge:
        return frame
    scale = max_edge / longest
    return cv2.resize(
        frame,
        (max(1, round(width * scale)), max(1, round(height * scale))),
        interpolation=cv2.INTER_AREA,
    )


def read_video_interval(
    path: str | Path,
    *,
    start_seconds: float,
    end_seconds: float,
    fps: float,
    max_edge: int = MODEL_INPUT_MAX_EDGE,
) -> MemoryVideo:
    """Decode a deterministic half-open source interval to memory."""
    if fps <= 0 or start_seconds < 0 or end_seconds <= start_seconds or max_edge < 64:
        raise ValueError("invalid interval, fps, or max_edge")
    import cv2
    import numpy as np

    video_path = str(Path(path).expanduser().resolve())
    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        raise ValueError(f"Cannot open video: {video_path}")
    try:
        total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        source_fps = float(capture.get(cv2.CAP_PROP_FPS) or 1.0)
        source_width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        source_height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if total_frames <= 0 or source_fps <= 0:
            raise ValueError("video has no usable frame rate or frame count")
        duration = total_frames / source_fps
    finally:
        capture.release()
    start = min(float(start_seconds), duration)
    end = min(float(end_seconds), duration)
    if end <= start:
        raise ValueError("interval is outside video duration")
    count = max(1, int(math.ceil((end - start) * fps - 1e-9)))
    times = tuple(min(end - 1e-9, start + index / fps) for index in range(count))
    scale = min(1.0, max_edge / max(source_width, source_height))
    target_width = max(2, int(round(source_width * scale / 2.0)) * 2)
    target_height = max(2, int(round(source_height * scale / 2.0)) * 2)
    common = [
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start:.9f}",
        "-t",
        f"{end - start:.9f}",
        "-i",
        video_path,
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
    attempts = [
        (["ffmpeg", "-hwaccel", "videotoolbox", *common], "ffmpeg-videotoolbox"),
        (["ffmpeg", *common], "ffmpeg-software"),
    ]
    frame_bytes = target_width * target_height * 3
    expected_bytes = count * frame_bytes
    reaches_source_end = duration - end <= max(1.0 / fps, 2.0 / source_fps)
    failures = []
    for command, decoder in attempts:
        completed = subprocess.run(command, capture_output=True, check=False)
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
            return MemoryVideo(frames, times, source_fps, effective_fps, start, end, receipt_decoder)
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
    import cv2
    import numpy as np

    times = tuple(float(value) for value in sample_times)
    if not times or any(not math.isfinite(value) or value < 0 for value in times):
        raise ValueError("sample_times must contain finite non-negative seconds")
    if any(current <= previous for previous, current in zip(times, times[1:])):
        raise ValueError("sample_times must be strictly increasing")
    video_path = str(Path(path).expanduser().resolve())
    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        raise ValueError(f"Cannot open video: {video_path}")
    try:
        total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        source_fps = float(capture.get(cv2.CAP_PROP_FPS) or 1.0)
        duration = total_frames / source_fps
        if total_frames <= 0 or source_fps <= 0 or times[-1] >= duration:
            raise ValueError("sample plan is outside video duration")
        frames = []
        for timestamp in times:
            frame_index = min(total_frames - 1, max(0, int(round(timestamp * source_fps))))
            capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
            ok, frame = capture.read()
            if not ok:
                raise ValueError(f"failed to read source frame {frame_index}")
            frame = _resize_frame(frame, cv2, max_edge)
            frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        array = np.transpose(np.stack(frames, axis=0), (0, 3, 1, 2))
        sample_fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 1 else 1.0
        return MemoryVideo(array, times, source_fps, sample_fps, times[0], times[-1], "opencv-explicit")
    finally:
        capture.release()


def _load_model(model_id: str = DEFAULT_MODEL_ID, revision: str | None = None):
    from mlx_vlm import load

    effective_revision = revision
    if effective_revision is None and model_id == DEFAULT_MODEL_ID:
        effective_revision = DEFAULT_MODEL_REVISION
    return load(model_id, revision=effective_revision)


def validate_frame_paths(frame_paths: Any) -> tuple[str, ...]:
    """Validate and retain an ordered list of local image identities.

    The returned strings deliberately retain the caller's absolute spelling;
    the worker must not sort, deduplicate, or silently rewrite frame identity.
    ``mlx_vlm`` performs the actual image decoding below, so a non-image file
    fails at the same local read boundary as the real model call.
    """
    if not isinstance(frame_paths, (list, tuple)) or not frame_paths:
        raise ValueError("frame_paths must be a non-empty ordered list")
    paths: list[str] = []
    for index, value in enumerate(frame_paths):
        if not isinstance(value, str) or not value:
            raise ValueError(f"frame_paths[{index}] must be a non-empty string")
        path = Path(value)
        if not path.is_absolute():
            raise ValueError(f"frame_paths[{index}] must be absolute")
        if not path.is_file():
            raise ValueError(f"frame_paths[{index}] does not name a local file: {value}")
        paths.append(value)
    return tuple(paths)


def validate_frame_times(frame_times: Any, frame_count: int) -> tuple[float, ...] | None:
    """Validate optional frame timestamps without changing their order."""
    if frame_times is None:
        return None
    if not isinstance(frame_times, (list, tuple)) or len(frame_times) != frame_count:
        raise ValueError("frame_times must have one value for every supplied frame")
    times = tuple(float(value) for value in frame_times)
    if any(not math.isfinite(value) or value < 0 for value in times):
        raise ValueError("frame_times must contain finite non-negative seconds")
    return times


def validate_frame_sha256(frame_sha256: Any, frame_count: int) -> tuple[str, ...] | None:
    """Validate caller-provided frame SHA values without calculating hashes."""
    if frame_sha256 is None:
        return None
    if not isinstance(frame_sha256, (list, tuple)) or len(frame_sha256) != frame_count:
        raise ValueError("frame_sha256 must have one value for every supplied frame")
    values = tuple(value for value in frame_sha256)
    if any(not isinstance(value, str) or not value for value in values):
        raise ValueError("frame_sha256 values must be non-empty strings")
    return values


def validate_frame_ids(frame_ids: Any, frame_count: int) -> tuple[str, ...] | None:
    """Validate optional caller frame identities without rewriting them."""
    if frame_ids is None:
        return None
    if not isinstance(frame_ids, (list, tuple)) or len(frame_ids) != frame_count:
        raise ValueError("frame_ids must have one value for every supplied frame")
    values = tuple(value for value in frame_ids)
    if any(not isinstance(value, str) or not value for value in values):
        raise ValueError("frame_ids values must be non-empty strings")
    return values


def _load_frame_image(path: str) -> Any:
    """Read one image through MLX-VLM's local image loader."""
    from mlx_vlm.utils import load_image

    return load_image(path)


def read_frame_images(frame_paths: tuple[str, ...] | list[str]) -> tuple[Any, ...]:
    """Read every supplied frame, preserving the exact input order."""
    paths = validate_frame_paths(frame_paths)
    return tuple(_load_frame_image(path) for path in paths)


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
        try:
            from mlx_vlm.structured import build_json_schema_logits_processor
        except (ImportError, AttributeError):
            pass
        else:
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


def generate_frame_images(
    model: Any,
    processor: Any,
    *,
    prompt: str,
    frame_paths: tuple[str, ...] | list[str],
    max_tokens: int,
    temperature: float,
    thinking_mode: str,
    json_schema: dict[str, Any] | None = None,
) -> str:
    """Generate one ordered observation from explicitly supplied local frames."""
    from mlx_vlm import generate
    from mlx_vlm.prompt_utils import apply_chat_template

    paths = validate_frame_paths(frame_paths)
    images = read_frame_images(paths)
    rendered_prompt = apply_chat_template(
        processor,
        model.config,
        prompt,
        num_images=len(images),
        thinking_mode=thinking_mode,
    )
    generation_kwargs: dict[str, Any] = {}
    if json_schema is not None:
        try:
            from mlx_vlm.structured import build_json_schema_logits_processor
        except (ImportError, AttributeError):
            # Structured generation is a runtime capability of MLX-VLM.  The
            # local worker remains usable with a compatible older runtime,
            # while the provider still supplies the schema whenever supported.
            pass
        else:
            generation_kwargs["logits_processors"] = [
                build_json_schema_logits_processor(processor.tokenizer, json_schema)
            ]
    result = generate(
        model,
        processor,
        rendered_prompt,
        # Passing the complete loaded-image list is intentional: MLX-VLM must
        # read and bind every supplied frame, rather than only the first one.
        image=list(images),
        max_tokens=max_tokens,
        temperature=temperature,
        enable_thinking=thinking_mode == "enabled",
        verbose=False,
        **generation_kwargs,
    )
    return str(result.text)


def _frame_evidence(
    frame_paths: tuple[str, ...],
    frame_times: tuple[float, ...] | None,
    frame_sha256: tuple[str, ...] | None = None,
    frame_ids: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for index, path in enumerate(frame_paths):
        item: dict[str, Any] = {
            "index": index,
            "absolute_path": path,
            "time_seconds": frame_times[index] if frame_times is not None else None,
        }
        if frame_sha256 is not None:
            item["sha256"] = frame_sha256[index]
        if frame_ids is not None:
            item["frame_id"] = frame_ids[index]
        evidence.append(item)
    return evidence


def _wire_identity(request: dict[str, Any]) -> dict[str, Any]:
    """Return the shared v7 identity fields without changing their names."""
    model_id = request.get("model_id")
    model_revision = request.get("model_revision")
    if model_id == DEFAULT_MODEL_ID and model_revision is None:
        model_revision = DEFAULT_MODEL_REVISION
    return {
        "request_id": request.get("request_id"),
        "clip_id": request.get("clip_id"),
        "chunk_id": request.get("chunk_id"),
        "role": request.get("role"),
        "source_sha256": request.get("source_sha256"),
        "segment_plan_sha256": request.get("segment_plan_sha256"),
        "model_id": model_id,
        "model_revision": model_revision,
        "runtime_config": request.get("runtime_config"),
    }


def _failure_response(
    request: dict[str, Any],
    exc: Exception,
    *,
    input_kind: str,
    frame_paths: tuple[str, ...] = (),
    frame_times: tuple[float, ...] | None = None,
    frame_sha256: tuple[str, ...] | None = None,
    frame_ids: tuple[str, ...] | None = None,
    started: float,
) -> dict[str, Any]:
    response = {
        **_wire_identity(request),
        "stdout": "",
        "stderr": str(exc),
        "returncode": 1,
        "sample_count": None,
        "sample_times": [],
        "sample_fps": None,
        "sample_plan_sha256": None,
        "sample_width": None,
        "sample_height": None,
        "sample_pixels_sha256": None,
        "decoder": None,
        "wall_time_ms": round((time.monotonic() - started) * 1000),
        "input_kind": input_kind,
    }
    if input_kind == "frames":
        response.update(
            {
                "input_kind": "frames",
                "frame_count": len(frame_paths),
                "frame_paths": list(frame_paths),
                "frame_times": list(frame_times) if frame_times is not None else [],
                "frame_sha256": list(frame_sha256) if frame_sha256 is not None else [],
                "frame_ids": list(frame_ids) if frame_ids is not None else [],
                "frame_evidence": _frame_evidence(frame_paths, frame_times, frame_sha256, frame_ids),
            }
        )
    return response


def _request(model: Any, processor: Any, request: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    input_kind = str(request.get("input_kind", "native_video"))
    frame_paths: tuple[str, ...] = ()
    frame_times: tuple[float, ...] | None = None
    frame_sha256: tuple[str, ...] | None = None
    frame_ids: tuple[str, ...] | None = None
    try:
        if input_kind == "frames":
            frame_paths = validate_frame_paths(request.get("frame_paths"))
            frame_times = validate_frame_times(request.get("frame_times"), len(frame_paths))
            frame_sha256 = validate_frame_sha256(request.get("frame_sha256"), len(frame_paths))
            frame_ids = validate_frame_ids(request.get("frame_ids"), len(frame_paths))
            stdout = generate_frame_images(
                model,
                processor,
                prompt=request["prompt"],
                frame_paths=frame_paths,
                max_tokens=int(request["max_tokens"]),
                temperature=float(request.get("temperature", 0.0)),
                thinking_mode=str(request.get("thinking_mode", "disabled")),
                json_schema=request.get("json_schema"),
            )
            return {
                **_wire_identity(request),
                "stdout": stdout,
                "stderr": "",
                "returncode": 0,
                "sample_count": None,
                "sample_times": [],
                "sample_fps": None,
                "sample_plan_sha256": None,
                "sample_width": None,
                "sample_height": None,
                "sample_pixels_sha256": None,
                "decoder": None,
                "input_kind": "frames",
                "frame_count": len(frame_paths),
                "frame_paths": list(frame_paths),
                "frame_times": list(frame_times) if frame_times is not None else [],
                "frame_sha256": list(frame_sha256) if frame_sha256 is not None else [],
                "frame_ids": list(frame_ids) if frame_ids is not None else [],
                "frame_evidence": _frame_evidence(frame_paths, frame_times, frame_sha256, frame_ids),
                "wall_time_ms": round((time.monotonic() - started) * 1000),
            }
        if input_kind != "native_video":
            raise ValueError(f"unsupported input_kind: {input_kind}")
        explicit_times = request.get("sample_times")
        max_edge = int(request.get("max_edge", MODEL_INPUT_MAX_EDGE))
        if explicit_times is not None:
            memory = read_video_samples(request["video_path"], sample_times=explicit_times, max_edge=max_edge)
        else:
            memory = read_video_interval(
                request["video_path"], start_seconds=float(request["start_seconds"]),
                end_seconds=float(request["end_seconds"]), fps=float(request["fps"]), max_edge=max_edge,
            )
        stdout = generate_memory_video(
            model, processor, prompt=request["prompt"], memory_video=memory,
            max_tokens=int(request["max_tokens"]), temperature=float(request.get("temperature", 0.0)),
            thinking_mode=str(request.get("thinking_mode", "disabled")),
            json_schema=request.get("json_schema"),
        )
        sample_plan = sample_plan_sha256(memory.sample_times, memory.sample_fps)
        pixel_sha = sample_pixels_sha256(memory.frames)
        return {
            **_wire_identity(request), "stdout": stdout, "stderr": "", "returncode": 0,
            "sample_count": len(memory.sample_times), "sample_times": list(memory.sample_times),
            "sample_fps": memory.sample_fps, "sample_plan_sha256": sample_plan,
            "sample_width": int(memory.frames.shape[3]), "sample_height": int(memory.frames.shape[2]),
            "sample_pixels_sha256": pixel_sha,
            "decoder": memory.decoder,
            "input_kind": "native_video",
            "wall_time_ms": round((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        return _failure_response(
            request,
            exc,
            input_kind=input_kind,
            frame_paths=frame_paths,
            frame_times=frame_times,
            frame_sha256=frame_sha256,
            frame_ids=frame_ids,
            started=started,
        )


def worker_main(model_id: str = DEFAULT_MODEL_ID, revision: str | None = None) -> int:
    model, processor = _load_model(model_id, revision)
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        response = _request(model, processor, request)
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


def once_main(args: argparse.Namespace) -> int:
    model, processor = _load_model(args.model, args.revision)
    memory = (
        read_video_samples(args.video, sample_times=json.loads(args.sample_times_json), max_edge=args.max_edge)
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
        json_schema=json.loads(args.json_schema_json) if args.json_schema_json else None,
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
    }
    sys.stderr.write("NATIVE_VIDEO_RECEIPT:" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="mode", required=True)
    worker = subparsers.add_parser("worker")
    worker.add_argument("--model", default=DEFAULT_MODEL_ID)
    worker.add_argument("--revision")
    once = subparsers.add_parser("once")
    once.add_argument("--model", default=DEFAULT_MODEL_ID)
    once.add_argument("--revision")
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
