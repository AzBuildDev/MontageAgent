#!/usr/bin/env python3
"""Build a local, Resolve-independent semantic index for media folders."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = PROJECT_ROOT / "scripts"
VENDOR_ROOT = PROJECT_ROOT / "vendor/davinci-resolve-mcp"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))
if str(VENDOR_ROOT) not in sys.path:
    sys.path.insert(0, str(VENDOR_ROOT))

try:
    from src.utils import local_vision
except Exception:  # pragma: no cover - handled at runtime
    local_vision = None  # type: ignore[assignment]

try:
    import local_machine_review
except Exception:  # pragma: no cover - handled at runtime
    local_machine_review = None  # type: ignore[assignment]

try:
    import semantic_frame_contract
except Exception:  # pragma: no cover - handled at runtime
    semantic_frame_contract = None  # type: ignore[assignment]


PIPELINE_VERSION = "local-semantic-index-v6"
SCHEMA_VERSION = "5"
INDEX_FILENAME = "semantic-index.sqlite"
DEFAULT_DATABASE_ROOT = PROJECT_ROOT / "semantic_databases"
LEGACY_RESOLVE_ANALYSIS_ROOT = Path(
    os.environ.get(
        "MONTAGE_LEGACY_ANALYSIS_ROOT",
        str(Path.home() / "Documents" / "davinci-resolve-mcp-analysis"),
    )
)
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".mxf", ".mts", ".m2ts", ".mkv", ".avi", ".webm"}
AUDIO_EXTENSIONS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".aiff", ".aif", ".ogg"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".webp", ".bmp"}
PROFILE_FRAME_BUDGETS = {"inventory": 0, "standard": 9, "deep": 15}
SUPPORTED_PROFILES = set(PROFILE_FRAME_BUDGETS)
SAMPLING_ALGORITHM_VERSION = "content-aware-capped-v1"
SAMPLING_INTENSITIES: dict[str, dict[str, Any]] = {
    "economy": {"strategy": "fixed", "floor": 9, "ceiling": 9, "frames_per_minute": 0.0},
    "standard": {"strategy": "adaptive_capped", "floor": 9, "ceiling": 48, "frames_per_minute": 4.0},
    "deep": {"strategy": "adaptive_capped", "floor": 15, "ceiling": 80, "frames_per_minute": 8.0},
}
SUPPORTED_SAMPLING_INTENSITIES = set(SAMPLING_INTENSITIES)
REVIEW_MAX_EDGE = 1920
REVIEW_IMAGE_FORMAT = "jpeg"
REVIEW_IMAGE_QUALITY = 3
VISION_TIMEOUT_PER_FRAME = 300
VISION_PARALLELISM = 1
MINIMUM_FREE_DISK_GIB = 30.0
MODEL_RESIDENCY_POLICY = "sequential-role-unload-v1"
MODEL_RELEASE_WAIT_SECONDS = 20.0


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def vision_runtime_configuration(
    *,
    profile: str,
    vision_mode: str,
    model: str | None,
    sampling_intensity: str,
    machine_review_mode: str = "off",
    review_model: str | None = None,
    review_frame_policy: str = "all",
    review_escalation_policy: str = "original",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    selected_model = model or (
        str(getattr(local_vision, "DEFAULT_VISION_MODEL", "qwen3-vl:8b-instruct"))
        if local_vision is not None
        else "qwen3-vl:8b-instruct"
    )
    vision_requested = profile in {"standard", "deep"} and vision_mode != "off"
    status: dict[str, Any] | None = None
    if vision_requested and local_vision is not None:
        status = local_vision.status(model=selected_model)  # type: ignore[union-attr]
    prompt_material = {
        "system_prompt": str(getattr(local_vision, "SYSTEM_PROMPT", "")),
        "prompt_template_version": str(
            getattr(local_vision, "PROMPT_TEMPLATE_VERSION", "frame-observation-unknown")
        ),
    }
    schema = getattr(local_vision, "FRAME_OBSERVATION_SCHEMA", {})
    inference = {
        "think": bool(getattr(local_vision, "THINK", False)),
        "keep_alive": str(getattr(local_vision, "KEEP_ALIVE", "15m")),
        "options": dict(getattr(local_vision, "INFERENCE_OPTIONS", {"temperature": 0, "num_ctx": 8192})),
        "timeout_per_frame": VISION_TIMEOUT_PER_FRAME,
        "parallelism": VISION_PARALLELISM,
    }
    model_details = (status or {}).get("model_details") or {}
    reviewer_runtime: dict[str, Any] | None = None
    if machine_review_mode != "off" and local_machine_review is not None and local_vision is not None:
        reviewer_runtime, _ = local_machine_review.review_runtime_configuration(local_vision, review_model)
    runtime = {
        "pipeline_version": PIPELINE_VERSION,
        "profile": profile,
        "vision_mode": vision_mode,
        "vision_requested": vision_requested,
        "vision_available": bool(status and status.get("success")),
        "requested_model": selected_model,
        "model_tag": str((status or {}).get("resolved_model") or (status or {}).get("model") or selected_model),
        "model_digest": (status or {}).get("model_digest"),
        "model_family": model_details.get("family"),
        "model_families": model_details.get("families") or [],
        "prompt_sha256": sha256_json(prompt_material),
        "schema_version": str(getattr(local_vision, "FRAME_OBSERVATION_SCHEMA_VERSION", "unknown")),
        "schema_sha256": sha256_json(schema),
        "review_image": {
            "max_edge": REVIEW_MAX_EDGE,
            "format": REVIEW_IMAGE_FORMAT,
            "quality": REVIEW_IMAGE_QUALITY,
        },
        "frame_selection": {
            "algorithm_version": SAMPLING_ALGORITHM_VERSION,
            "intensity": sampling_intensity,
            **(
                SAMPLING_INTENSITIES[sampling_intensity]
                if sampling_intensity in SAMPLING_INTENSITIES
                else {"strategy": "none", "floor": 0, "ceiling": 0, "frames_per_minute": 0.0}
            ),
        },
        "inference": inference,
        "model_residency": {
            "policy": MODEL_RESIDENCY_POLICY,
            "release_wait_seconds": MODEL_RELEASE_WAIT_SECONDS,
        },
        "machine_review": {
            "mode": machine_review_mode,
            "frame_policy": review_frame_policy,
            "escalation_policy": review_escalation_policy,
            "reviewer": reviewer_runtime,
        },
    }
    runtime["configuration_sha256"] = sha256_json(runtime)
    return runtime, status


def run_command(argv: list[str], *, timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def media_type_for(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    return None


def scan_media(input_dir: Path, *, include_images: bool = True) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(input_dir.rglob("*")):
        if not path.is_file():
            continue
        media_type = media_type_for(path)
        if not media_type:
            continue
        if media_type == "image" and not include_images:
            continue
        rows.append({"path": path.resolve(), "media_type": media_type})
    return rows


def count_media(input_dir: Path) -> dict[str, int]:
    counts = {"video": 0, "audio": 0, "image": 0}
    for path in sorted(input_dir.rglob("*")):
        if not path.is_file():
            continue
        media_type = media_type_for(path)
        if media_type in counts:
            counts[media_type] += 1
    return counts


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._-")
    return slug[:80] or "media"


def is_relative_to_path(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def default_output_root(input_dir: Path) -> Path:
    resolved = input_dir.expanduser().resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    return DEFAULT_DATABASE_ROOT / f"{slugify(resolved.name)}-{digest}"


def reject_legacy_resolve_database_path(path: Path, *, label: str) -> None:
    resolved = path.expanduser().resolve()
    if is_relative_to_path(resolved, LEGACY_RESOLVE_ANALYSIS_ROOT):
        raise ValueError(
            f"{label} is inside the disabled legacy Resolve/MCP analysis database path: "
            f"{LEGACY_RESOLVE_ANALYSIS_ROOT}. Use {DEFAULT_DATABASE_ROOT} or pass an explicit new semantic output folder."
        )


def free_disk_gib(path: Path) -> float:
    candidate = path.expanduser()
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return round(shutil.disk_usage(candidate).free / (1024**3), 3)


def disk_capacity_snapshot(output_root: Path) -> dict[str, float]:
    return {
        "minimum_free_gib": MINIMUM_FREE_DISK_GIB,
        "system_free_gib": free_disk_gib(Path("/")),
        "output_free_gib": free_disk_gib(output_root),
    }


def require_disk_capacity(output_root: Path, minimum_free_gib: float) -> dict[str, float]:
    snapshot = disk_capacity_snapshot(output_root)
    snapshot["minimum_free_gib"] = minimum_free_gib
    below = {
        key: value
        for key, value in snapshot.items()
        if key.endswith("_free_gib") and value < minimum_free_gib
    }
    if below:
        details = ", ".join(f"{key}={value:.3f} GiB" for key, value in sorted(below.items()))
        raise RuntimeError(
            f"free disk is below the {minimum_free_gib:.3f} GiB safety floor: {details}"
        )
    return snapshot


def wait_for_disk_capacity(
    output_root: Path,
    minimum_free_gib: float,
    *,
    timeout_seconds: float = MODEL_RELEASE_WAIT_SECONDS,
    poll_seconds: float = 0.5,
) -> dict[str, float]:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        try:
            return require_disk_capacity(output_root, minimum_free_gib)
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(max(0.05, poll_seconds))


def unload_local_model(model: str) -> dict[str, Any]:
    unload = getattr(local_vision, "unload_model", None)
    if not callable(unload):
        return {
            "success": False,
            "local_only": True,
            "model": model,
            "error": "local vision model unload support is unavailable",
        }
    try:
        result = unload(model=model)
    except Exception as exc:  # pragma: no cover - defensive boundary around the local runtime
        return {
            "success": False,
            "local_only": True,
            "model": model,
            "error": f"local vision model unload raised {type(exc).__name__}: {exc}",
        }
    if not isinstance(result, dict):
        return {
            "success": False,
            "local_only": True,
            "model": model,
            "error": "local vision model unload returned an invalid response",
        }
    return result


def ffprobe(path: Path) -> dict[str, Any]:
    if not shutil.which("ffprobe"):
        return {"success": False, "error": "ffprobe not found in PATH"}
    code, stdout, stderr = run_command(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            str(path),
        ],
        timeout=180,
    )
    if code != 0:
        return {"success": False, "error": stderr.strip() or "ffprobe failed"}
    try:
        raw = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        return {"success": False, "error": f"ffprobe returned invalid JSON: {exc}"}
    return {"success": True, "raw": raw, "summary": summarize_probe(raw)}


def parse_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed and parsed not in (float("inf"), float("-inf")) else None


def summarize_probe(raw: dict[str, Any]) -> dict[str, Any]:
    fmt = raw.get("format") if isinstance(raw.get("format"), dict) else {}
    video: list[dict[str, Any]] = []
    audio: list[dict[str, Any]] = []
    for stream in raw.get("streams") or []:
        if not isinstance(stream, dict):
            continue
        if stream.get("codec_type") == "video":
            video.append(
                {
                    "index": stream.get("index"),
                    "codec": stream.get("codec_name"),
                    "width": stream.get("width"),
                    "height": stream.get("height"),
                    "duration_seconds": parse_float(stream.get("duration")),
                    "frame_count": int(stream["nb_frames"])
                    if str(stream.get("nb_frames", "")).isdigit()
                    else None,
                    "avg_frame_rate": stream.get("avg_frame_rate"),
                    "color_primaries": stream.get("color_primaries"),
                    "transfer_characteristics": stream.get("color_transfer"),
                    "matrix_coefficients": stream.get("color_space"),
                }
            )
        elif stream.get("codec_type") == "audio":
            audio.append(
                {
                    "index": stream.get("index"),
                    "codec": stream.get("codec_name"),
                    "sample_rate": int(stream["sample_rate"])
                    if str(stream.get("sample_rate", "")).isdigit()
                    else None,
                    "channels": stream.get("channels"),
                    "duration_seconds": parse_float(stream.get("duration")),
                }
            )
    return {
        "format": {
            "format_name": fmt.get("format_name"),
            "duration_seconds": parse_float(fmt.get("duration")),
            "size_bytes": int(fmt["size"]) if str(fmt.get("size", "")).isdigit() else None,
            "bit_rate": int(fmt["bit_rate"]) if str(fmt.get("bit_rate", "")).isdigit() else None,
            "tags": fmt.get("tags") or {},
        },
        "video": video,
        "audio": audio,
        "chapters": raw.get("chapters") or [],
    }


def duration_from_summary(summary: dict[str, Any]) -> float | None:
    duration = parse_float(((summary.get("format") or {}).get("duration_seconds")))
    if duration is not None:
        return duration
    for group in ("video", "audio"):
        for stream in summary.get(group) or []:
            duration = parse_float(stream.get("duration_seconds"))
            if duration is not None:
                return duration
    return None


def make_clip_id(source_sha256: str, size_bytes: int, duration_seconds: float | None) -> str:
    duration_ms = int(round((duration_seconds or 0.0) * 1000))
    return hashlib.sha256(f"{source_sha256}:{size_bytes}:{duration_ms}".encode("utf-8")).hexdigest()


def sample_times(duration: float | None, budget: int, media_type: str) -> list[dict[str, Any]]:
    if budget <= 0 or media_type not in {"video", "image"}:
        return []
    if media_type == "image":
        return [{"index": 1, "time_seconds": None, "selection_reason": "still_image"}]
    duration = max(0.0, float(duration or 0.0))
    if duration <= 0.05:
        return [{"index": 1, "time_seconds": 0.0, "selection_reason": "single_sample"}]
    count = min(budget, 1 if duration < 2.0 else 3 if duration < 8.0 else budget)
    inset = min(0.5, duration * 0.05)
    if count == 1:
        values = [duration / 2.0]
    else:
        start = inset
        end = max(start, duration - inset)
        values = [start + (end - start) * i / (count - 1) for i in range(count)]
    rows = []
    for idx, value in enumerate(values, 1):
        if idx == 1:
            reason = "clip_start"
        elif idx == len(values):
            reason = "clip_end"
        elif abs(value - duration / 2.0) < max(0.25, duration * 0.05):
            reason = "clip_midpoint"
        else:
            reason = "adaptive_interval"
        rows.append({"index": idx, "time_seconds": round(value, 3), "selection_reason": reason})
    return rows


def resolve_sampling_intensity(profile: str, sampling_intensity: str | None) -> str:
    if profile == "inventory":
        return "none"
    resolved = sampling_intensity or ("deep" if profile == "deep" else "standard")
    if resolved not in SUPPORTED_SAMPLING_INTENSITIES:
        raise ValueError(f"unsupported sampling intensity: {resolved}")
    return resolved


def _parse_scene_score_pairs(stderr: str) -> list[tuple[float, float]]:
    pairs: list[tuple[float, float]] = []
    current_time: float | None = None
    for line in stderr.splitlines():
        time_match = re.search(r"pts_time:([0-9.]+)", line)
        if time_match:
            current_time = parse_float(time_match.group(1))
            continue
        score_match = re.search(r"lavfi\.scene_score=([0-9.]+)", line)
        if score_match and current_time is not None:
            score = parse_float(score_match.group(1))
            if score is not None:
                pairs.append((current_time, score))
                current_time = None
    return pairs


def _adaptive_scene_threshold(pairs: list[tuple[float, float]]) -> tuple[float, dict[str, Any]]:
    values = [score for _timestamp, score in pairs]
    if not values:
        return 0.3, {"source": "fallback", "reason": "no_scores", "chosen": 0.3}
    mean = sum(values) / len(values)
    if len(values) > 1:
        variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
        standard_deviation = math.sqrt(variance)
    else:
        standard_deviation = 0.0
    candidate = mean + 2.5 * standard_deviation
    chosen = max(0.15, min(candidate, 0.4))
    return chosen, {
        "source": "adaptive",
        "score_count": len(values),
        "mean": round(mean, 6),
        "standard_deviation": round(standard_deviation, 6),
        "candidate": round(candidate, 6),
        "chosen": round(chosen, 6),
    }


def detect_scene_changes(source: Path, duration: float | None) -> dict[str, Any]:
    if not shutil.which("ffmpeg"):
        return {"success": False, "error": "ffmpeg not found in PATH", "cut_times": []}
    timeout = int(max(240, min(1800, float(duration or 0.0) * 2.0 + 120)))
    code, _stdout, stderr = run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(source),
            "-an",
            "-vf",
            "scale=320:-2,select='gt(scene,0)',metadata=print:key=lavfi.scene_score,showinfo",
            "-f",
            "null",
            "-",
        ],
        timeout=timeout,
    )
    pairs = _parse_scene_score_pairs(stderr)
    threshold, stats = _adaptive_scene_threshold(pairs)
    if code != 0:
        return {
            "success": False,
            "error": stderr.strip()[-1000:] or "ffmpeg scene detection failed",
            "cut_times": [],
            "threshold": threshold,
            "threshold_stats": stats,
        }
    candidates = sorted(
        (timestamp, score)
        for timestamp, score in pairs
        if score > threshold and timestamp > 0 and (duration is None or timestamp < duration)
    )
    cut_times: list[float] = []
    cut_scores: list[float] = []
    for timestamp, score in candidates:
        if cut_times and timestamp - cut_times[-1] < 0.25:
            if score > cut_scores[-1]:
                cut_times[-1] = round(timestamp, 3)
                cut_scores[-1] = score
            continue
        cut_times.append(round(timestamp, 3))
        cut_scores.append(score)
    return {
        "success": True,
        "source": "ffmpeg_scene_score",
        "cut_times": cut_times,
        "cut_scores": [round(score, 6) for score in cut_scores],
        "threshold": round(threshold, 6),
        "threshold_stats": stats,
        "scanned_score_count": len(pairs),
    }


def _evenly_pick(rows: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    if count <= 0:
        return []
    if len(rows) <= count:
        return list(rows)
    if count == 1:
        return [rows[len(rows) // 2]]
    offsets = sorted({round(index * (len(rows) - 1) / (count - 1)) for index in range(count)})
    return [rows[offset] for offset in offsets]


def content_aware_sample_times(
    source: Path,
    duration: float | None,
    media_type: str,
    intensity: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if media_type == "image":
        rows = sample_times(duration, 1, media_type)
        return rows, {
            "algorithm_version": SAMPLING_ALGORITHM_VERSION,
            "intensity": intensity,
            "strategy": "still_image",
            "selected_frame_count": len(rows),
        }
    if media_type != "video" or intensity == "none":
        return [], {
            "algorithm_version": SAMPLING_ALGORITHM_VERSION,
            "intensity": intensity,
            "strategy": "none",
            "selected_frame_count": 0,
        }
    config = dict(SAMPLING_INTENSITIES[intensity])
    if config["strategy"] == "fixed":
        rows = sample_times(duration, int(config["ceiling"]), media_type)
        return rows, {
            "algorithm_version": SAMPLING_ALGORITHM_VERSION,
            "intensity": intensity,
            **config,
            "selected_frame_count": len(rows),
            "candidate_frame_count": len(rows),
            "scene_detection": {"success": None, "reason": "fixed sampling"},
            "truncated": False,
        }

    resolved_duration = max(0.0, float(duration or 0.0))
    if resolved_duration <= 0.05:
        rows = sample_times(resolved_duration, 1, media_type)
        return rows, {
            "algorithm_version": SAMPLING_ALGORITHM_VERSION,
            "intensity": intensity,
            **config,
            "selected_frame_count": len(rows),
            "candidate_frame_count": len(rows),
            "scene_detection": {"success": None, "reason": "near-zero duration"},
            "truncated": False,
        }
    short_limit = 1 if resolved_duration < 2.0 else 3 if resolved_duration < 8.0 else None
    floor = short_limit or int(config["floor"])
    ceiling = short_limit or int(config["ceiling"])
    scene_detection = detect_scene_changes(source, resolved_duration)
    cut_times = [float(value) for value in scene_detection.get("cut_times") or []]
    boundaries = [0.0, *cut_times, resolved_duration]
    candidates: list[dict[str, Any]] = []

    def add(timestamp: float, reason: str, priority: int, **extra: Any) -> None:
        timestamp = min(max(float(timestamp), 0.0), max(0.0, resolved_duration - 0.001))
        candidates.append(
            {
                "time_seconds": round(timestamp, 3),
                "selection_reason": reason,
                "priority": priority,
                **extra,
            }
        )

    inset = min(0.1, max(0.034, resolved_duration * 0.001))
    add(min(0.5, resolved_duration * 0.05), "first_usable", 0)
    add(resolved_duration / 2.0, "clip_midpoint", 0)
    add(max(0.0, resolved_duration - min(0.5, resolved_duration * 0.05)), "last_usable", 0)
    for shot_index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), 1):
        if end <= start:
            continue
        shot_duration = end - start
        common = {"shot_index": shot_index, "shot_start": round(start, 3), "shot_end": round(end, 3)}
        add((start + end) / 2.0, "shot_representative", 0, **common)
        if shot_duration >= inset * 4:
            add(start + inset, "shot_start", 1, **common)
            add(end - inset, "shot_end", 1, **common)
        if shot_duration > 5.0:
            add(start + shot_duration / 3.0, "shot_progress", 2, **common)
        if shot_duration > 15.0:
            add(start + shot_duration * 2.0 / 3.0, "shot_progress", 2, **common)
        extra_time = start + 30.0
        while extra_time < end - inset:
            add(extra_time, "shot_progress", 2, **common)
            extra_time += 15.0
    for cut_index, timestamp in enumerate(cut_times, 1):
        add(timestamp - inset, "cut_before", 1, cut_index=cut_index)
        add(timestamp + inset, "cut_after", 1, cut_index=cut_index)

    duration_target = int(math.ceil((resolved_duration / 60.0) * float(config["frames_per_minute"])))
    target = min(ceiling, max(floor, duration_target))
    for index in range(target):
        add(resolved_duration * (index + 0.5) / target, "interval_fill", 3)

    deduplicated: list[dict[str, Any]] = []
    seen: set[int] = set()
    for candidate in sorted(candidates, key=lambda row: (int(row["priority"]), float(row["time_seconds"]))):
        key = round(float(candidate["time_seconds"]) / 0.04)
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(candidate)
    content_candidate_count = sum(int(row["priority"]) <= 2 for row in deduplicated)
    desired_count = min(ceiling, max(target, content_candidate_count))
    selected: list[dict[str, Any]] = []
    for priority in range(4):
        group = sorted(
            (row for row in deduplicated if int(row["priority"]) == priority),
            key=lambda row: float(row["time_seconds"]),
        )
        remaining = desired_count - len(selected)
        if remaining <= 0:
            break
        selected.extend(_evenly_pick(group, remaining))
    selected = sorted(selected, key=lambda row: float(row["time_seconds"]))
    rows = []
    for index, row in enumerate(selected, 1):
        cleaned = dict(row)
        cleaned.pop("priority", None)
        cleaned["index"] = index
        rows.append(cleaned)
    return rows, {
        "algorithm_version": SAMPLING_ALGORITHM_VERSION,
        "intensity": intensity,
        **config,
        "effective_floor": floor,
        "effective_ceiling": ceiling,
        "duration_seconds": round(resolved_duration, 3),
        "detected_cut_count": len(cut_times),
        "detected_shot_count": max(0, len(boundaries) - 1),
        "candidate_frame_count": len(deduplicated),
        "content_candidate_count": content_candidate_count,
        "desired_frame_count": desired_count,
        "selected_frame_count": len(rows),
        "truncated": content_candidate_count > ceiling,
        "scene_detection": scene_detection,
    }


def extract_frame(source: Path, output: Path, *, time_seconds: float | None, media_type: str) -> dict[str, Any]:
    output.parent.mkdir(parents=True, exist_ok=True)
    if not shutil.which("ffmpeg"):
        return {"success": False, "error": "ffmpeg not found in PATH", "output": str(output)}
    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if media_type == "video" and time_seconds is not None:
        argv += ["-ss", f"{time_seconds:.3f}"]
    argv += ["-i", str(source), "-frames:v", "1", "-q:v", "2", str(output)]
    code, _stdout, stderr = run_command(argv, timeout=240)
    if code != 0 or not output.is_file():
        return {"success": False, "error": stderr.strip() or "ffmpeg frame extraction failed", "output": str(output)}
    return {"success": True, "output": str(output)}


def create_review_frame(source: Path, output: Path, max_edge: int = 1920) -> dict[str, Any]:
    output.parent.mkdir(parents=True, exist_ok=True)
    if not shutil.which("ffmpeg"):
        return {"success": False, "error": "ffmpeg not found in PATH", "output": str(output)}
    scale = (
        f"scale='if(gt(iw,ih),min({max_edge},iw),-2)':"
        f"'if(gt(iw,ih),-2,min({max_edge},ih))'"
    )
    code, _stdout, stderr = run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-vf",
            scale,
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(output),
        ],
        timeout=180,
    )
    if code != 0 or not output.is_file():
        return {"success": False, "error": stderr.strip() or "ffmpeg review frame creation failed", "output": str(output)}
    return {"success": True, "output": str(output), "max_edge": max_edge}


def ensure_table_columns(
    conn: sqlite3.Connection,
    table: str,
    columns: dict[str, str],
) -> None:
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, declaration in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS metadata (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS media_files (
              clip_id TEXT PRIMARY KEY,
              source_sha256 TEXT NOT NULL,
              file_path TEXT NOT NULL,
              file_name TEXT NOT NULL,
              media_type TEXT NOT NULL,
              size_bytes INTEGER NOT NULL,
              duration_seconds REAL,
              source_status TEXT NOT NULL,
              verification_status TEXT NOT NULL,
              profile TEXT NOT NULL,
              clip_dir TEXT NOT NULL,
              technical_json TEXT,
              error TEXT,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS analysis_runs (
              run_id TEXT PRIMARY KEY,
              clip_id TEXT NOT NULL,
              pipeline_version TEXT NOT NULL,
              profile TEXT NOT NULL,
              started_at TEXT NOT NULL,
              completed_at TEXT,
              status TEXT NOT NULL,
              model_tag TEXT,
              model_digest TEXT,
              prompt_sha256 TEXT,
              schema_sha256 TEXT,
              frame_set_sha256 TEXT,
              inference_json TEXT,
              vision_mode TEXT,
              cache_fingerprint TEXT,
              wall_time_ms REAL,
              reused INTEGER NOT NULL DEFAULT 0,
              FOREIGN KEY (clip_id) REFERENCES media_files(clip_id)
            );
            CREATE TABLE IF NOT EXISTS shots (
              shot_id TEXT PRIMARY KEY,
              clip_id TEXT NOT NULL,
              source_in REAL,
              source_out REAL,
              summary TEXT NOT NULL,
              camera TEXT,
              editorial_uses TEXT,
              verification_status TEXT NOT NULL,
              searchable_text TEXT NOT NULL,
              FOREIGN KEY (clip_id) REFERENCES media_files(clip_id)
            );
            CREATE TABLE IF NOT EXISTS frame_observations (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              clip_id TEXT NOT NULL,
              shot_id TEXT NOT NULL,
              frame_index INTEGER NOT NULL,
              time_seconds REAL,
              original_path TEXT,
              review_path TEXT,
              image_sha256 TEXT,
              observation_json TEXT,
              summary TEXT,
              FOREIGN KEY (clip_id) REFERENCES media_files(clip_id),
              FOREIGN KEY (shot_id) REFERENCES shots(shot_id)
            );
            CREATE TABLE IF NOT EXISTS visible_text (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              clip_id TEXT NOT NULL,
              shot_id TEXT NOT NULL,
              frame_index INTEGER,
              text TEXT NOT NULL,
              location TEXT,
              confidence TEXT
            );
            CREATE TABLE IF NOT EXISTS quality_issues (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              clip_id TEXT NOT NULL,
              shot_id TEXT NOT NULL,
              frame_index INTEGER,
              issue TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transcript_segments (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              clip_id TEXT NOT NULL,
              start_seconds REAL,
              end_seconds REAL,
              text TEXT,
              language TEXT,
              confidence REAL,
              status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evidence_assets (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              clip_id TEXT NOT NULL,
              shot_id TEXT,
              asset_type TEXT NOT NULL,
              path TEXT NOT NULL,
              source_time_seconds REAL,
              frame_index INTEGER,
              sha256 TEXT
            );
            CREATE TABLE IF NOT EXISTS verification_results (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              clip_id TEXT NOT NULL,
              status TEXT NOT NULL,
              checked_at TEXT NOT NULL,
              checker TEXT NOT NULL,
              notes TEXT
            );
            CREATE TABLE IF NOT EXISTS machine_review_runs (
              review_run_id TEXT PRIMARY KEY,
              clip_id TEXT NOT NULL,
              started_at TEXT NOT NULL,
              completed_at TEXT,
              status TEXT NOT NULL,
              model_tag TEXT NOT NULL,
              model_digest TEXT,
              model_family TEXT,
              frame_policy TEXT NOT NULL,
              escalation_policy TEXT NOT NULL DEFAULT 'none',
              required_frame_count INTEGER NOT NULL,
              reviewed_frame_count INTEGER NOT NULL,
              escalated_frame_count INTEGER NOT NULL DEFAULT 0,
              coverage_rate REAL NOT NULL,
              hard_conflict_count INTEGER NOT NULL,
              mild_conflict_count INTEGER NOT NULL,
              prompt_sha256 TEXT,
              schema_sha256 TEXT,
              frame_manifest_sha256 TEXT,
              same_frame_identity_verified INTEGER NOT NULL DEFAULT 0,
              wall_time_ms REAL,
              error TEXT,
              receipt_json TEXT,
              FOREIGN KEY (clip_id) REFERENCES media_files(clip_id)
            );
            CREATE TABLE IF NOT EXISTS machine_review_results (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              review_run_id TEXT NOT NULL,
              clip_id TEXT NOT NULL,
              frame_index INTEGER NOT NULL,
              status TEXT NOT NULL,
              severity TEXT,
              field TEXT,
              generator_json TEXT,
              reviewer_json TEXT,
              conflict_json TEXT,
              explanation_json TEXT,
              escalation_json TEXT,
              FOREIGN KEY (review_run_id) REFERENCES machine_review_runs(review_run_id),
              FOREIGN KEY (clip_id) REFERENCES media_files(clip_id)
            );
            """
        )
        ensure_table_columns(
            conn,
            "analysis_runs",
            {
                "model_tag": "TEXT",
                "model_digest": "TEXT",
                "prompt_sha256": "TEXT",
                "schema_sha256": "TEXT",
                "frame_set_sha256": "TEXT",
                "inference_json": "TEXT",
                "vision_mode": "TEXT",
                "cache_fingerprint": "TEXT",
                "wall_time_ms": "REAL",
                "reused": "INTEGER NOT NULL DEFAULT 0",
            },
        )
        ensure_table_columns(
            conn,
            "machine_review_runs",
            {
                "escalation_policy": "TEXT NOT NULL DEFAULT 'none'",
                "escalated_frame_count": "INTEGER NOT NULL DEFAULT 0",
                "frame_manifest_sha256": "TEXT",
                "same_frame_identity_verified": "INTEGER NOT NULL DEFAULT 0",
            },
        )
        ensure_table_columns(
            conn,
            "machine_review_results",
            {"escalation_json": "TEXT"},
        )
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS shots_fts USING fts5(shot_id UNINDEXED, clip_id UNINDEXED, summary, searchable_text)"
            )
            conn.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('fts_enabled', '1')")
        except sqlite3.OperationalError:
            conn.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('fts_enabled', '0')")
        conn.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)", ("pipeline_version", PIPELINE_VERSION))
        conn.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)", ("schema_version", SCHEMA_VERSION))
        conn.commit()
    finally:
        conn.close()


def delete_clip_rows(
    conn: sqlite3.Connection,
    clip_id: str,
    *,
    include_analysis_runs: bool = False,
) -> None:
    tables = [
        "shots_fts",
        "verification_results",
        "machine_review_results",
        "machine_review_runs",
        "evidence_assets",
        "transcript_segments",
        "quality_issues",
        "visible_text",
        "frame_observations",
        "shots",
    ]
    if include_analysis_runs:
        tables.append("analysis_runs")
    for table in tables:
        try:
            if table == "shots_fts":
                conn.execute("DELETE FROM shots_fts WHERE clip_id = ?", (clip_id,))
            else:
                conn.execute(f"DELETE FROM {table} WHERE clip_id = ?", (clip_id,))
        except sqlite3.OperationalError:
            continue


def searchable_from_observations(observations: list[dict[str, Any]], fallback: str) -> str:
    parts = [fallback]
    for row in observations:
        obs = row.get("observation") if isinstance(row.get("observation"), dict) else {}
        for key in ("summary", "scene", "composition", "camera_view", "lighting"):
            if obs.get(key):
                parts.append(str(obs[key]))
        for key in ("visible_subjects", "actions", "quality_issues", "uncertainties"):
            parts.extend(str(item) for item in obs.get(key) or [])
        for text_row in obs.get("visible_text") or []:
            if isinstance(text_row, dict) and text_row.get("text"):
                parts.append(str(text_row["text"]))
    return " ".join(part for part in parts if part)


def fuse_shot(
    clip_id: str,
    duration: float | None,
    observations: list[dict[str, Any]],
    media_type: str,
    file_name: str,
) -> dict[str, Any]:
    shot_id = f"{clip_id}:shot-0001"
    if observations:
        summaries = [
            str((row.get("observation") or {}).get("summary") or "").strip()
            for row in observations
            if isinstance(row.get("observation"), dict)
        ]
        summaries = [value for value in summaries if value]
        summary = " / ".join(summaries[:3]) if summaries else f"{file_name} has local visual observations."
        camera = " | ".join(
            sorted(
                {
                    str((row.get("observation") or {}).get("camera_view") or "").strip()
                    for row in observations
                    if isinstance(row.get("observation"), dict)
                    and (row.get("observation") or {}).get("camera_view")
                }
            )
        )
        uses = "local_visual_candidate"
    else:
        summary = f"technical inventory for {media_type} file; visual semantics are not verified."
        camera = None
        uses = "technical_inventory"
    return {
        "shot_id": shot_id,
        "clip_id": clip_id,
        "source_in": 0.0 if media_type != "image" else None,
        "source_out": duration if media_type != "image" else None,
        "summary": summary,
        "camera": camera,
        "editorial_uses": uses,
        "searchable_text": searchable_from_observations(observations, summary),
    }


def insert_clip(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
    clip_id = record["clip_id"]
    delete_clip_rows(conn, clip_id)
    conn.execute(
        """
        INSERT OR REPLACE INTO media_files (
          clip_id, source_sha256, file_path, file_name, media_type, size_bytes,
          duration_seconds, source_status, verification_status, profile, clip_dir,
          technical_json, error, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            clip_id,
            record["source_sha256"],
            record["file_path"],
            record["file_name"],
            record["media_type"],
            record["size_bytes"],
            record.get("duration_seconds"),
            record.get("source_status", "active"),
            record["verification_status"],
            record["profile"],
            record["clip_dir"],
            json.dumps(record.get("technical") or {}, ensure_ascii=False, sort_keys=True),
            record.get("error"),
            utc_now(),
        ),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO analysis_runs (
          run_id, clip_id, pipeline_version, profile, started_at, completed_at, status,
          model_tag, model_digest, prompt_sha256, schema_sha256, frame_set_sha256,
          inference_json, vision_mode, cache_fingerprint, wall_time_ms, reused
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record["run_id"],
            clip_id,
            PIPELINE_VERSION,
            record["profile"],
            record["started_at"],
            record["completed_at"],
            record["run_status"],
            (record.get("analysis_fingerprint") or {}).get("model_tag"),
            (record.get("analysis_fingerprint") or {}).get("model_digest"),
            (record.get("analysis_fingerprint") or {}).get("prompt_sha256"),
            (record.get("analysis_fingerprint") or {}).get("schema_sha256"),
            (record.get("analysis_fingerprint") or {}).get("frame_set_sha256"),
            canonical_json((record.get("analysis_fingerprint") or {}).get("inference") or {}),
            (record.get("analysis_fingerprint") or {}).get("vision_mode"),
            (record.get("analysis_fingerprint") or {}).get("cache_fingerprint"),
            record.get("wall_time_ms"),
            1 if record.get("reused") else 0,
        ),
    )
    shot = record["shot"]
    conn.execute(
        """
        INSERT OR REPLACE INTO shots (
          shot_id, clip_id, source_in, source_out, summary, camera, editorial_uses,
          verification_status, searchable_text
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            shot["shot_id"],
            clip_id,
            shot.get("source_in"),
            shot.get("source_out"),
            shot["summary"],
            shot.get("camera"),
            shot.get("editorial_uses"),
            record["verification_status"],
            shot["searchable_text"],
        ),
    )
    try:
        conn.execute(
            "INSERT INTO shots_fts (shot_id, clip_id, summary, searchable_text) VALUES (?, ?, ?, ?)",
            (shot["shot_id"], clip_id, shot["summary"], shot["searchable_text"]),
        )
    except sqlite3.OperationalError:
        pass
    for frame in record.get("frames") or []:
        obs = frame.get("vision") if isinstance(frame.get("vision"), dict) else {}
        observation = obs.get("observation") if isinstance(obs.get("observation"), dict) else None
        conn.execute(
            """
            INSERT INTO frame_observations (
              clip_id, shot_id, frame_index, time_seconds, original_path, review_path,
              image_sha256, observation_json, summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clip_id,
                shot["shot_id"],
                frame["index"],
                frame.get("time_seconds"),
                frame.get("original_path"),
                frame.get("review_path"),
                obs.get("image_sha256"),
                json.dumps(observation or {}, ensure_ascii=False, sort_keys=True),
                (observation or {}).get("summary"),
            ),
        )
        for asset_type, key in (("original_frame", "original_path"), ("review_frame", "review_path")):
            if frame.get(key):
                conn.execute(
                    """
                    INSERT INTO evidence_assets (
                      clip_id, shot_id, asset_type, path, source_time_seconds, frame_index, sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clip_id,
                        shot["shot_id"],
                        asset_type,
                        frame[key],
                        frame.get("time_seconds"),
                        frame["index"],
                        frame.get("review_sha256")
                        if asset_type == "review_frame"
                        else frame.get("original_sha256"),
                    ),
                )
        if observation:
            for row in observation.get("visible_text") or []:
                if isinstance(row, dict) and row.get("text"):
                    conn.execute(
                        """
                        INSERT INTO visible_text (clip_id, shot_id, frame_index, text, location, confidence)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clip_id,
                            shot["shot_id"],
                            frame["index"],
                            row.get("text"),
                            row.get("location"),
                            row.get("confidence"),
                        ),
                    )
            for issue in observation.get("quality_issues") or []:
                conn.execute(
                    "INSERT INTO quality_issues (clip_id, shot_id, frame_index, issue) VALUES (?, ?, ?, ?)",
                    (clip_id, shot["shot_id"], frame["index"], str(issue)),
                )
    machine_review = record.get("machine_review") if isinstance(record.get("machine_review"), dict) else None
    if machine_review:
        review_run_id = str(machine_review["review_run_id"])
        reviewer_runtime = machine_review.get("reviewer_runtime") or {}
        conn.execute(
            """
            INSERT OR REPLACE INTO machine_review_runs (
              review_run_id, clip_id, started_at, completed_at, status,
              model_tag, model_digest, model_family, frame_policy, escalation_policy,
              required_frame_count, reviewed_frame_count, escalated_frame_count, coverage_rate,
              hard_conflict_count, mild_conflict_count, prompt_sha256,
              schema_sha256, frame_manifest_sha256, same_frame_identity_verified,
              wall_time_ms, error, receipt_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                review_run_id,
                clip_id,
                machine_review.get("started_at") or record["started_at"],
                machine_review.get("completed_at"),
                machine_review.get("status") or "unverified",
                machine_review.get("review_model") or "unknown",
                machine_review.get("review_model_digest"),
                machine_review.get("review_model_family"),
                machine_review.get("frame_policy") or "all",
                machine_review.get("escalation_policy") or "none",
                int(machine_review.get("required_frame_count") or 0),
                int(machine_review.get("reviewed_frame_count") or 0),
                int(machine_review.get("escalated_frame_count") or 0),
                float(machine_review.get("coverage_rate") or 0),
                int(machine_review.get("hard_conflict_count") or 0),
                int(machine_review.get("mild_conflict_count") or 0),
                reviewer_runtime.get("prompt_sha256"),
                reviewer_runtime.get("schema_sha256"),
                machine_review.get("required_frame_manifest_sha256"),
                int(bool(machine_review.get("same_frame_identity_verified"))),
                machine_review.get("wall_time_ms"),
                machine_review.get("error"),
                canonical_json(machine_review),
            ),
        )
        for frame_result in machine_review.get("frame_results") or []:
            comparison = frame_result.get("comparison") if isinstance(frame_result.get("comparison"), dict) else {}
            conflicts = comparison.get("conflicts") if isinstance(comparison.get("conflicts"), list) else []
            result_rows = conflicts or [None]
            for conflict in result_rows:
                conn.execute(
                    """
                    INSERT INTO machine_review_results (
                      review_run_id, clip_id, frame_index, status, severity, field,
                      generator_json, reviewer_json, conflict_json, explanation_json, escalation_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        review_run_id,
                        clip_id,
                        int(frame_result.get("frame_index") or 0),
                        frame_result.get("status") or "unreviewed",
                        (conflict or {}).get("severity") if isinstance(conflict, dict) else None,
                        (conflict or {}).get("field") if isinstance(conflict, dict) else None,
                        canonical_json(frame_result.get("generator_observation") or {}),
                        canonical_json(frame_result.get("reviewer_observation") or {}),
                        canonical_json(conflict or {}),
                        canonical_json(frame_result.get("explanation") or {}),
                        canonical_json(frame_result.get("escalation") or {}),
                    ),
                )
    conn.execute(
        """
        INSERT INTO verification_results (clip_id, status, checked_at, checker, notes)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            clip_id,
            record["verification_status"],
            utc_now(),
            (machine_review or {}).get("review_model") or "local_semantic_pipeline",
            record.get("verification_notes"),
        ),
    )


def frame_set_sha256(
    frames: list[dict[str, Any]],
    *,
    verify_files: bool = False,
) -> str | None:
    rows: list[dict[str, Any]] = []
    for frame in frames:
        row = {
            "index": int(frame["index"]),
            "time_seconds": frame.get("time_seconds"),
            "original_sha256": frame.get("original_sha256"),
            "review_sha256": frame.get("review_sha256"),
        }
        if verify_files:
            for path_key, digest_key in (
                ("original_path", "original_sha256"),
                ("review_path", "review_sha256"),
            ):
                raw_path = frame.get(path_key)
                stored_digest = frame.get(digest_key)
                if not raw_path or not stored_digest:
                    return None
                candidate = Path(str(raw_path))
                if not candidate.is_file() or sha256_file(candidate) != stored_digest:
                    return None
        rows.append(row)
    return sha256_json(rows)


def existing_current_record(
    clip_dir: Path,
    source_sha256: str,
    profile: str,
    runtime: dict[str, Any],
) -> dict[str, Any] | None:
    clip_json = clip_dir / "clip.json"
    if not clip_json.is_file():
        return None
    try:
        record = read_json(clip_json)
    except (OSError, json.JSONDecodeError):
        return None
    fingerprint = record.get("analysis_fingerprint")
    frames = record.get("frames") if isinstance(record.get("frames"), list) else []
    current_frame_set = frame_set_sha256(frames, verify_files=True)
    expected_cache_fingerprint = sha256_json(
        {
            "configuration_sha256": runtime.get("configuration_sha256"),
            "frame_set_sha256": current_frame_set,
        }
    )
    if (
        record.get("source_sha256") == source_sha256
        and record.get("profile") == profile
        and record.get("pipeline_version") == PIPELINE_VERSION
        and isinstance(fingerprint, dict)
        and fingerprint.get("configuration_sha256") == runtime.get("configuration_sha256")
        and current_frame_set is not None
        and fingerprint.get("frame_set_sha256") == current_frame_set
        and fingerprint.get("cache_fingerprint") == expected_cache_fingerprint
    ):
        return record
    return None


def inspect_with_local_vision(
    frames: list[dict[str, Any]],
    *,
    vision_mode: str,
    model: str | None,
    vision_status: dict[str, Any] | None = None,
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any] | None]:
    if not frames:
        return "unverified", "no visual frames generated", frames, None
    if vision_mode == "off":
        return "unverified", "local vision disabled by --vision off", frames, None
    if local_vision is None:
        if vision_mode == "required":
            raise RuntimeError("local_vision module could not be imported")
        return "unverified", "local_vision module unavailable", frames, None
    if semantic_frame_contract is None:
        if vision_mode == "required":
            raise RuntimeError("semantic frame identity contract could not be imported")
        return "unverified", "semantic frame identity contract unavailable", frames, None
    status = vision_status or local_vision.status(model=model)  # type: ignore[union-attr]
    if not status.get("success"):
        if vision_mode == "required":
            raise RuntimeError(f"local vision unavailable: {status.get('error') or status.get('remediation')}")
        return "unverified", f"local vision unavailable: {status.get('error') or status.get('remediation')}", frames, status
    result = semantic_frame_contract.inspect_frame_batches(
        local_vision,
        frames,
        model=model,
        timeout_per_frame=VISION_TIMEOUT_PER_FRAME,
        parallelism=VISION_PARALLELISM,
    )
    if not result.get("success"):
        if vision_mode == "required":
            raise RuntimeError(f"local vision frame inspection failed: {result.get('error') or result.get('failures')}")
        return "unverified", f"local vision frame inspection failed: {result.get('error') or result.get('failures')}", frames, result
    identity = semantic_frame_contract.validate_vision_receipt(frames, result, verify_files=True)
    result["frame_identity"] = identity
    if not identity.get("success"):
        if vision_mode == "required":
            raise RuntimeError(f"generator frame identity verification failed: {identity.get('error')}")
        return "unverified", f"generator frame identity verification failed: {identity.get('error')}", frames, result
    by_index = {int(row["frame_index"]): row for row in result.get("frames") or [] if row.get("success")}
    for frame in frames:
        if int(frame["index"]) in by_index:
            frame["vision"] = by_index[int(frame["index"])]
    return "unverified", "local vision complete; independent semantic audit still required", frames, result


def process_media_file(
    row: dict[str, Any],
    *,
    input_root: Path,
    output_root: Path,
    profile: str,
    sampling_intensity: str,
    vision_mode: str,
    model: str | None,
    machine_review_mode: str,
    review_model: str | None,
    review_frame_policy: str,
    review_escalation_policy: str,
    minimum_free_gib: float,
    runtime: dict[str, Any],
    vision_status: dict[str, Any] | None,
) -> dict[str, Any]:
    started_at = utc_now()
    started_perf = time.perf_counter()
    source = Path(row["path"])
    media_type = row["media_type"]
    stat = source.stat()
    source_hash = sha256_file(source)
    technical = ffprobe(source)
    summary = technical.get("summary") if technical.get("success") else {}
    duration = duration_from_summary(summary) if isinstance(summary, dict) else None
    clip_id = make_clip_id(source_hash, int(stat.st_size), duration)
    clip_dir = output_root / "clips" / f"{slugify(source.stem)}-{clip_id[:12]}"
    current = existing_current_record(clip_dir, source_hash, profile, runtime)
    if current:
        current = dict(current)
        current["run_id"] = f"{clip_id}:{time.time_ns()}"
        current["started_at"] = started_at
        current["source_status"] = "active"
        current["run_status"] = "skipped_current"
        current["completed_at"] = utc_now()
        current["wall_time_ms"] = round((time.perf_counter() - started_perf) * 1000, 3)
        current["reused"] = True
        write_json(clip_dir / "clip.json", current)
        return current

    original_dir = clip_dir / "frames" / "original"
    review_dir = clip_dir / "frames" / "review_1920"
    frame_rows: list[dict[str, Any]] = []
    extraction_errors: list[dict[str, Any]] = []
    frame_samples, sampling_report = content_aware_sample_times(
        source,
        duration,
        media_type,
        sampling_intensity,
    )
    for sample in frame_samples:
        index = int(sample["index"])
        original = original_dir / f"sampled_{index:04d}.jpg"
        review = review_dir / f"sampled_{index:04d}.jpg"
        extracted = extract_frame(source, original, time_seconds=sample.get("time_seconds"), media_type=media_type)
        if not extracted.get("success"):
            extraction_errors.append({"frame_index": index, **extracted})
            continue
        reviewed = create_review_frame(original, review, max_edge=REVIEW_MAX_EDGE)
        if not reviewed.get("success"):
            extraction_errors.append({"frame_index": index, **reviewed})
            continue
        frame_rows.append(
            {
                "index": index,
                "time_seconds": sample.get("time_seconds"),
                "selection_reason": sample.get("selection_reason"),
                "original_path": str(original.resolve()),
                "review_path": str(review.resolve()),
                "original_sha256": sha256_file(original),
                "review_sha256": sha256_file(review),
            }
        )

    vision_receipt = None
    machine_review_receipt = None
    model_residency: dict[str, Any] = {
        "policy": MODEL_RESIDENCY_POLICY,
        "transitions": [],
    }
    verification_status = "unverified"
    verification_notes = "technical inventory only"
    if profile in {"standard", "deep"} and media_type in {"video", "image"}:
        verification_status, verification_notes, frame_rows, vision_receipt = inspect_with_local_vision(
            frame_rows,
            vision_mode=vision_mode,
            model=model,
            vision_status=vision_status,
        )
        if machine_review_mode != "off" and any(isinstance(frame.get("vision"), dict) for frame in frame_rows):
            if local_machine_review is None or local_vision is None:
                if machine_review_mode == "required":
                    raise RuntimeError("local machine review module is unavailable")
                verification_notes += "; independent machine review module unavailable"
            else:
                expected_frame_manifest_sha256 = None
                if semantic_frame_contract is None:
                    raise RuntimeError("semantic frame identity contract is unavailable before review")
                expected_frame_manifest_sha256, frame_manifest_error = semantic_frame_contract.frame_manifest_sha256(
                    frame_rows,
                    verify_files=True,
                )
                generator_identity = (vision_receipt or {}).get("frame_identity") or {}
                if frame_manifest_error or not expected_frame_manifest_sha256:
                    raise RuntimeError(f"cannot verify shared frame manifest before review: {frame_manifest_error}")
                if generator_identity.get("frame_manifest_sha256") != expected_frame_manifest_sha256:
                    raise RuntimeError("generator receipt no longer matches the shared frame manifest")
                generator_model = str(runtime.get("model_tag") or model or "qwen3-vl:8b-instruct")
                generator_release = unload_local_model(generator_model)
                model_residency["transitions"].append(
                    {"stage": "generator_before_reviewer", **generator_release}
                )
                if not generator_release.get("success"):
                    if machine_review_mode == "required":
                        raise RuntimeError(
                            f"cannot safely release generator before review: {generator_release.get('error')}"
                        )
                    verification_notes += "; independent review skipped because generator release failed"
                else:
                    model_residency["disk_before_reviewer"] = wait_for_disk_capacity(
                        output_root,
                        minimum_free_gib,
                    )
                    selected_review_model = str(
                        review_model
                        or getattr(local_machine_review, "DEFAULT_REVIEW_MODEL", "gemma4:12b")
                    )
                    try:
                        machine_review_receipt = local_machine_review.review_frames(
                            local_vision,
                            frame_rows,
                            generator_runtime=runtime,
                            review_model=review_model,
                            frame_policy=review_frame_policy,
                            escalation_policy=review_escalation_policy,
                            expected_frame_manifest_sha256=expected_frame_manifest_sha256,
                            timeout_per_frame=VISION_TIMEOUT_PER_FRAME,
                            parallelism=VISION_PARALLELISM,
                        )
                    finally:
                        reviewer_release = unload_local_model(selected_review_model)
                        model_residency["transitions"].append(
                            {"stage": "reviewer_after_review", **reviewer_release}
                        )
                        if reviewer_release.get("success"):
                            model_residency["disk_after_reviewer"] = wait_for_disk_capacity(
                                output_root,
                                minimum_free_gib,
                            )
                    if not reviewer_release.get("success"):
                        raise RuntimeError(
                            f"cannot safely release reviewer after review: {reviewer_release.get('error')}"
                        )
                if machine_review_receipt is None:
                    machine_review_receipt = {
                        "success": False,
                        "status": "unverified",
                        "error": "independent machine review did not run",
                    }
                machine_review_receipt["model_residency"] = model_residency
                machine_review_receipt["review_run_id"] = f"{clip_id}:review:{time.time_ns()}"
                if machine_review_receipt.get("success") and (
                    not machine_review_receipt.get("same_frame_identity_verified")
                    or machine_review_receipt.get("required_frame_manifest_sha256")
                    != expected_frame_manifest_sha256
                ):
                    machine_review_receipt["success"] = False
                    machine_review_receipt["status"] = "unverified"
                    machine_review_receipt["error"] = "Qwen and Gemma did not prove an identical frame manifest"
                if machine_review_receipt.get("success"):
                    verification_status = str(machine_review_receipt.get("status") or "needs_review")
                    verification_notes = (
                        f"independent local review {verification_status}; "
                        f"coverage={machine_review_receipt.get('reviewed_frame_count', 0)}/"
                        f"{machine_review_receipt.get('required_frame_count', 0)}; "
                        f"hard_conflicts={machine_review_receipt.get('hard_conflict_count', 0)}; "
                        f"mild_conflicts={machine_review_receipt.get('mild_conflict_count', 0)}"
                    )
                elif machine_review_mode == "required":
                    raise RuntimeError(f"independent machine review failed: {machine_review_receipt.get('error')}")
                else:
                    verification_notes += f"; independent machine review incomplete: {machine_review_receipt.get('error')}"
    if extraction_errors and media_type in {"video", "image"}:
        verification_status = "rejected"
        verification_notes = f"frame extraction/review failed for {len(extraction_errors)} frame(s)"

    observations = [
        {"observation": ((frame.get("vision") or {}).get("observation") or {})}
        for frame in frame_rows
        if isinstance(frame.get("vision"), dict)
    ]
    shot = fuse_shot(clip_id, duration, observations, media_type, source.name)
    fingerprint = dict(runtime)
    fingerprint["frame_set_sha256"] = frame_set_sha256(frame_rows)
    fingerprint["cache_fingerprint"] = sha256_json(
        {
            "configuration_sha256": fingerprint["configuration_sha256"],
            "frame_set_sha256": fingerprint["frame_set_sha256"],
        }
    )
    record = {
        "pipeline_version": PIPELINE_VERSION,
        "run_id": f"{clip_id}:{int(time.time_ns())}",
        "started_at": started_at,
        "completed_at": utc_now(),
        "run_status": "complete" if not extraction_errors else "complete_with_errors",
        "clip_id": clip_id,
        "source_sha256": source_hash,
        "file_path": str(source.resolve()),
        "file_name": source.name,
        "relative_path": str(source.resolve().relative_to(input_root)) if source.resolve().is_relative_to(input_root) else source.name,
        "media_type": media_type,
        "size_bytes": int(stat.st_size),
        "duration_seconds": duration,
        "source_status": "active",
        "verification_status": verification_status,
        "verification_notes": verification_notes,
        "profile": profile,
        "sampling_intensity": sampling_intensity,
        "sampling": sampling_report,
        "clip_dir": str(clip_dir.resolve()),
        "technical": technical,
        "frames": frame_rows,
        "frame_extraction_errors": extraction_errors,
        "vision_receipt": vision_receipt,
        "machine_review": machine_review_receipt,
        "model_residency": model_residency,
        "analysis_fingerprint": fingerprint,
        "shot": shot,
        "audio_status": "audio_not_reviewed" if media_type in {"video", "audio"} else "not_applicable",
        "wall_time_ms": round((time.perf_counter() - started_perf) * 1000, 3),
        "reused": False,
    }
    write_json(clip_dir / "clip.json", record)
    write_json(clip_dir / "technical.json", technical)
    if frame_rows:
        write_json(clip_dir / "frame_observations.json", {"frames": frame_rows})
    if vision_receipt:
        write_json(clip_dir / "local_vision_receipt.json", vision_receipt)
    if machine_review_receipt:
        write_json(clip_dir / "machine_review.json", machine_review_receipt)
    write_json(
        clip_dir / "quality_verification.json",
        {
            "status": verification_status,
            "checked_at": utc_now(),
            "checker": "local_semantic_pipeline",
            "notes": verification_notes,
            "independent_semantic_audit": (
                "machine_complete"
                if verification_status == "machine_reviewed"
                else "machine_conflict"
                if verification_status == "rejected_machine_conflict"
                else "partial_machine_review"
                if verification_status == "needs_review"
                else "required"
                if verification_status == "unverified"
                else "not_passed"
            ),
            "machine_review_coverage_rate": (machine_review_receipt or {}).get("coverage_rate"),
            "machine_review_model": (machine_review_receipt or {}).get("review_model"),
            "same_frame_identity_verified": bool(
                (machine_review_receipt or {}).get("same_frame_identity_verified")
            ),
            "frame_manifest_sha256": (machine_review_receipt or {}).get(
                "required_frame_manifest_sha256"
            ),
        },
    )
    return record


def remove_derived_clip_dir(clip_dir: str, output_root: Path) -> None:
    candidate = Path(clip_dir).expanduser().resolve()
    clips_root = (output_root / "clips").resolve()
    if candidate != clips_root and is_relative_to_path(candidate, clips_root):
        shutil.rmtree(candidate, ignore_errors=True)


def reconcile_source_scope(
    conn: sqlite3.Connection,
    seen_clip_ids: set[str],
    *,
    include_images: bool,
    output_root: Path,
) -> tuple[int, int]:
    rows = conn.execute(
        "SELECT clip_id, file_path, media_type, clip_dir FROM media_files"
    ).fetchall()
    missing = 0
    excluded_images = 0
    for clip_id, file_path, media_type, clip_dir in rows:
        if clip_id in seen_clip_ids:
            continue
        if media_type == "image" and not include_images:
            delete_clip_rows(conn, str(clip_id), include_analysis_runs=True)
            conn.execute("DELETE FROM media_files WHERE clip_id = ?", (clip_id,))
            remove_derived_clip_dir(str(clip_dir), output_root)
            excluded_images += 1
            continue
        if not Path(str(file_path)).exists():
            try:
                conn.execute("DELETE FROM shots_fts WHERE clip_id = ?", (clip_id,))
            except sqlite3.OperationalError:
                pass
            conn.execute(
                "UPDATE media_files SET source_status = 'missing', updated_at = ? WHERE clip_id = ?",
                (utc_now(), clip_id),
            )
            missing += 1
    return missing, excluded_images


def build_index(
    *,
    input_dir: Path,
    output_root: Path | None,
    profile: str,
    sampling_intensity: str | None = None,
    vision_mode: str,
    model: str | None,
    include_images: bool = True,
    machine_review_mode: str = "off",
    review_model: str | None = None,
    review_frame_policy: str = "all",
    review_escalation_policy: str = "original",
    minimum_free_gib: float = MINIMUM_FREE_DISK_GIB,
) -> dict[str, Any]:
    input_dir = input_dir.expanduser().resolve()
    output_was_defaulted = output_root is None
    output_root = default_output_root(input_dir) if output_root is None else output_root.expanduser().resolve()
    reject_legacy_resolve_database_path(output_root, label="output")
    if not input_dir.is_dir():
        raise ValueError(f"input is not a directory: {input_dir}")
    if is_relative_to_path(output_root, input_dir):
        raise ValueError("semantic index output must be outside the input media directory")
    if minimum_free_gib < 0:
        raise ValueError("minimum free disk threshold cannot be negative")
    if profile not in SUPPORTED_PROFILES:
        raise ValueError(f"unsupported profile: {profile}")
    resolved_sampling_intensity = resolve_sampling_intensity(profile, sampling_intensity)
    if machine_review_mode not in {"off", "auto", "required"}:
        raise ValueError(f"unsupported machine review mode: {machine_review_mode}")
    if review_frame_policy not in {"all", "keyframes", "suspicious"}:
        raise ValueError(f"unsupported review frame policy: {review_frame_policy}")
    if review_escalation_policy not in {"none", "original"}:
        raise ValueError(f"unsupported review escalation policy: {review_escalation_policy}")
    if machine_review_mode != "off" and (profile == "inventory" or vision_mode == "off"):
        raise ValueError("machine review requires standard/deep profile with local vision enabled")
    runtime, vision_status = vision_runtime_configuration(
        profile=profile,
        vision_mode=vision_mode,
        model=model,
        sampling_intensity=resolved_sampling_intensity,
        machine_review_mode=machine_review_mode,
        review_model=review_model,
        review_frame_policy=review_frame_policy,
        review_escalation_policy=review_escalation_policy,
    )
    if machine_review_mode != "off":
        if local_machine_review is None:
            if machine_review_mode == "required":
                raise RuntimeError("local machine review module is unavailable")
        else:
            reviewer_runtime = ((runtime.get("machine_review") or {}).get("reviewer") or {})
            independence_error = local_machine_review.independent_model_error(runtime, reviewer_runtime)
            if independence_error:
                raise ValueError(independence_error)
            if machine_review_mode == "required" and not reviewer_runtime.get("available"):
                raise RuntimeError("required independent review model is unavailable")
    disk_at_start = require_disk_capacity(output_root, minimum_free_gib)
    output_root.mkdir(parents=True, exist_ok=True)
    init_db(output_root / INDEX_FILENAME)
    discovered_counts = count_media(input_dir)
    media_rows = scan_media(input_dir, include_images=include_images)
    processed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for media_row in media_rows:
        try:
            require_disk_capacity(output_root, minimum_free_gib)
            processed.append(
                process_media_file(
                    media_row,
                    input_root=input_dir,
                    output_root=output_root,
                    profile=profile,
                    sampling_intensity=resolved_sampling_intensity,
                    vision_mode=vision_mode,
                    model=model,
                    machine_review_mode=machine_review_mode,
                    review_model=review_model,
                    review_frame_policy=review_frame_policy,
                    review_escalation_policy=review_escalation_policy,
                    minimum_free_gib=minimum_free_gib,
                    runtime=runtime,
                    vision_status=vision_status,
                )
            )
            require_disk_capacity(output_root, minimum_free_gib)
        except Exception as exc:
            failures.append({"file_path": str(media_row["path"]), "error": f"{type(exc).__name__}: {exc}"})
            if "free disk is below" in str(exc):
                break

    conn = sqlite3.connect(output_root / INDEX_FILENAME)
    try:
        for record in processed:
            insert_clip(conn, record)
        missing, excluded_images = reconcile_source_scope(
            conn,
            {record["clip_id"] for record in processed},
            include_images=include_images,
            output_root=output_root,
        )
        conn.commit()
    finally:
        conn.close()
    counts: dict[str, int] = {
        "pending": 0,
        "unverified": 0,
        "needs_review": 0,
        "machine_reviewed": 0,
        "rejected_machine_conflict": 0,
        "rejected": 0,
        "verified": 0,
    }
    for record in processed:
        status = str(record.get("verification_status") or "unverified")
        counts[status] = counts.get(status, 0) + 1
    disk_at_end = disk_capacity_snapshot(output_root)
    disk_at_end["minimum_free_gib"] = minimum_free_gib
    manifest = {
        "success": not failures,
        "pipeline_version": PIPELINE_VERSION,
        "input_dir": str(input_dir),
        "output_root": str(output_root),
        "default_output": output_was_defaulted,
        "default_database_root": str(DEFAULT_DATABASE_ROOT),
        "index_path": str((output_root / INDEX_FILENAME).resolve()),
        "profile": profile,
        "sampling_intensity": resolved_sampling_intensity,
        "vision_mode": vision_mode,
        "machine_review_mode": machine_review_mode,
        "review_model": review_model or getattr(local_machine_review, "DEFAULT_REVIEW_MODEL", "gemma4:12b"),
        "review_frame_policy": review_frame_policy,
        "review_escalation_policy": review_escalation_policy,
        "include_images": bool(include_images),
        "discovered_media_counts": discovered_counts,
        "skipped_image_count": 0 if include_images else discovered_counts.get("image", 0),
        "excluded_image_count": excluded_images,
        "model": runtime["model_tag"],
        "analysis_configuration": runtime,
        "disk_at_start": disk_at_start,
        "disk_at_end": disk_at_end,
        "started_at": processed[0]["started_at"] if processed else utc_now(),
        "completed_at": utc_now(),
        "media_count": len(media_rows),
        "processed_count": len(processed),
        "failure_count": len(failures),
        "missing_count": missing,
        "verification_counts": counts,
        "clips": [
            {
                "clip_id": record["clip_id"],
                "file_name": record["file_name"],
                "media_type": record["media_type"],
                "verification_status": record["verification_status"],
                "clip_dir": record["clip_dir"],
            }
            for record in processed
        ],
        "failures": failures,
    }
    write_json(output_root / "manifest.json", manifest)
    write_json(output_root / "reports" / "summary.json", manifest)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Local folder containing source media.")
    parser.add_argument(
        "--output",
        type=Path,
        help=f"Semantic index output folder. Defaults to {DEFAULT_DATABASE_ROOT}/<input-name>-<hash>.",
    )
    parser.add_argument("--profile", choices=sorted(SUPPORTED_PROFILES), default="standard")
    parser.add_argument(
        "--sampling-intensity",
        choices=sorted(SUPPORTED_SAMPLING_INTENSITIES),
        default=None,
        help="Frame sampling strength: economy=fixed 9, standard=content-aware up to 48, deep=content-aware up to 80.",
    )
    parser.add_argument("--vision", choices=["auto", "required", "off"], default="auto")
    parser.add_argument("--model", default=None, help="Ollama vision model name; defaults to qwen3-vl:8b-instruct.")
    parser.add_argument(
        "--machine-review",
        nargs="?",
        const="auto",
        choices=["off", "auto", "required"],
        default="off",
        help="Run an independent local reviewer. With no value, this means auto; use required to fail on incomplete review.",
    )
    parser.add_argument(
        "--review-model",
        default=None,
        help="Independent Ollama reviewer model; defaults to gemma4:12b.",
    )
    parser.add_argument(
        "--review-frame-policy",
        choices=["all", "keyframes", "suspicious"],
        default="all",
        help="Frames seen by the reviewer. Only all can produce machine_reviewed.",
    )
    parser.add_argument(
        "--review-escalation",
        choices=["none", "original"],
        default="original",
        help="At most once per mild-conflict frame, let the reviewer revisit the original-resolution frame.",
    )
    parser.add_argument(
        "--minimum-free-gib",
        type=float,
        default=MINIMUM_FREE_DISK_GIB,
        help="Stop before derived analysis reduces system or output storage below this free-space floor.",
    )
    image_group = parser.add_mutually_exclusive_group()
    image_group.add_argument(
        "--include-images",
        action="store_true",
        default=True,
        help="Include still image files in scanning and local semantic analysis. This is the default.",
    )
    image_group.add_argument(
        "--exclude-images",
        action="store_false",
        dest="include_images",
        help="Skip still image files entirely; they will not be sampled, analyzed, or written to the index.",
    )
    args = parser.parse_args(argv)
    try:
        manifest = build_index(
            input_dir=args.input,
            output_root=args.output,
            profile=args.profile,
            sampling_intensity=args.sampling_intensity,
            vision_mode=args.vision,
            model=args.model,
            include_images=args.include_images,
            machine_review_mode=args.machine_review,
            review_model=args.review_model,
            review_frame_policy=args.review_frame_policy,
            review_escalation_policy=args.review_escalation,
            minimum_free_gib=args.minimum_free_gib,
        )
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if manifest.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
