"""Run and score the deterministic 120-second native-video semantic canary."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from scripts.native_video_backend import NativeVideoWorkerBackend
    from scripts.native_video_chunks import build_chunk_plan, chunk_plan_sha256
    from scripts.native_video_executables import resolve_media_executable
    from scripts.native_video_pipeline import sha256_file
except ModuleNotFoundError:
    from native_video_backend import NativeVideoWorkerBackend
    from native_video_chunks import build_chunk_plan, chunk_plan_sha256
    from native_video_executables import resolve_media_executable
    from native_video_pipeline import sha256_file


def canary_prompt(local_duration: float, fps: float) -> str:
    sample_count = max(1, int(math.ceil(local_duration * fps - 1e-9)))
    return (
        f"Inspect the entire original video interval directly. This input interval is {local_duration:.6f} seconds. "
        f"It contains {sample_count} ordered samples at {fps:.6f} samples per second. "
        "Return ONLY one valid JSON object: the first character must be { and the final character must be }. "
        "Do not use markdown, commentary, or a code fence. Use local seconds on the 0.0 to interval-duration time axis, "
        "never normalized 0-1 values. Identify every distinct visual stage in chronological order. "
        "Consecutive samples with the same background, object count, shape, and motion are ONE stage. "
        "Never emit one stage per sampled frame. Return no more than three stages for this interval and do not assume equal stage lengths. "
        "Background color means the dominant full-frame color; ignore compression brightness changes and do not invent black sub-stages. "
        "Do not split a stage solely because an object changes position, because that position change is motion. "
        "Count only the solid white geometric objects visible in each stage, including moving objects. "
        "For each stage report local start_seconds and end_seconds, the dominant background_color, the integer object_count, "
        "the object_shape, and the white object's motion_direction. Use one of none, left-to-right, right-to-left, up, or down when possible. "
        "Use concrete visible evidence from the video. Do not invent stages or merge stages that visibly differ. "
        "The exact output schema is: {\"stages\":[{\"start_seconds\":0.0,\"end_seconds\":0.0,"
        "\"background_color\":\"unknown\",\"object_count\":0,\"object_shape\":\"unknown\","
        "\"motion_direction\":\"none\"}]}"
    )


CANARY_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "stages": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "background_color": {
                        "type": "string",
                        "enum": ["red", "green", "blue", "yellow", "unknown"],
                    },
                    "object_count": {"type": "integer", "minimum": 0},
                    "object_shape": {
                        "type": "string",
                        "enum": ["square", "rectangle", "vertical bar", "bar", "none", "unknown"],
                    },
                    "motion_direction": {
                        "type": "string",
                        "enum": ["none", "left-to-right", "right-to-left", "up", "down"],
                    },
                },
                "required": [
                    "start_seconds",
                    "end_seconds",
                    "background_color",
                    "object_count",
                    "object_shape",
                    "motion_direction",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["stages"],
    "additionalProperties": False,
}

MOTION_PROBE_SCHEMA = {
    "type": "object",
    "properties": {
        "first": {
            "type": "string",
            "enum": ["left", "center", "right"],
        },
        "middle": {
            "type": "string",
            "enum": ["left", "center", "right"],
        },
        "last": {
            "type": "string",
            "enum": ["left", "center", "right"],
        },
    },
    "required": ["first", "middle", "last"],
    "additionalProperties": False,
}


def motion_probe_prompt(sample_count: int) -> str:
    sample_label = "three" if sample_count == 3 else str(sample_count)
    return (
        f"Inspect {sample_label} chronological samples from the same original video interval. "
        "Track the group of solid white geometric objects. For the first, middle, and last sample, classify the group "
        "horizontal center as exactly left, center, or right within that sample own frame. "
        "Return only required JSON."
    )


def motion_from_regions(report: Any) -> str:
    if not isinstance(report, dict):
        return "unknown"
    order = {"left": 0, "center": 1, "right": 2}
    first = order.get(_text(report.get("first")))
    last = order.get(_text(report.get("last")))
    if first is None or last is None:
        return "unknown"
    if last > first:
        return "left-to-right"
    if last < first:
        return "right-to-left"
    return "none"


def _text(value: Any) -> str:
    return str(value or "").strip().lower().replace("_", " ").replace("-", " ")


def _contains_alias(value: Any, aliases: set[str]) -> bool:
    text = _text(value)
    return any(alias in text for alias in aliases)


def _direction(value: Any) -> str:
    text = _text(value)
    if "left" in text and "right" in text:
        if text.index("left") < text.index("right"):
            return "left-to-right"
        return "right-to-left"
    if text in {"none", "static", "stationary", "still", "no movement"}:
        return "none"
    return text


def _color(value: Any) -> str:
    text = _text(value)
    for name in ("red", "green", "blue", "yellow"):
        if name in text:
            return name
    return text


def _mode(values: list[Any], default: Any) -> Any:
    usable = [value for value in values if value not in (None, "")]
    if not usable:
        return default
    return Counter(str(value) for value in usable).most_common(1)[0][0]


def aggregate_chunk_reports(chunk_reports: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    """Assign overlap to one chunk, then merge compatible adjacent stages."""
    observations: list[dict[str, Any]] = []
    for chunk, report in chunk_reports:
        offset = float(chunk["start_seconds"])
        owner_start = offset + float(chunk.get("overlap_before_seconds", 0.0)) / 2.0
        owner_end = float(chunk["end_seconds"]) - float(chunk.get("overlap_after_seconds", 0.0)) / 2.0
        for stage in report.get("stages", []):
            if not isinstance(stage, dict):
                continue
            try:
                start = max(owner_start, float(stage["start_seconds"]) + offset)
                end = min(owner_end, float(stage["end_seconds"]) + offset)
            except (KeyError, TypeError, ValueError):
                continue
            if end <= start:
                continue
            observations.append({**stage, "start_seconds": start, "end_seconds": end, "_color": _color(stage.get("background_color"))})
    observations.sort(key=lambda item: (item["start_seconds"], item["end_seconds"], item["_color"]))
    groups: list[dict[str, Any]] = []
    for item in observations:
        if groups and item["_color"] and item["_color"] == groups[-1]["_color"] and item["start_seconds"] <= groups[-1]["end_seconds"] + 1.0:
            group = groups[-1]
            group["end_seconds"] = max(group["end_seconds"], item["end_seconds"])
            group["items"].append(item)
        else:
            groups.append({"_color": item["_color"], "start_seconds": item["start_seconds"], "end_seconds": item["end_seconds"], "items": [item]})
    stages: list[dict[str, Any]] = []
    for group in groups:
        items = group["items"]
        counts = [item.get("object_count") for item in items if isinstance(item.get("object_count"), int) and not isinstance(item.get("object_count"), bool)]
        stages.append({
            "start_seconds": round(group["start_seconds"], 3),
            "end_seconds": round(group["end_seconds"], 3),
            "background_color": _mode([item.get("background_color") for item in items], group["_color"]),
            "object_count": int(Counter(counts).most_common(1)[0][0]) if counts else 0,
            "object_shape": _mode([item.get("object_shape") for item in items], "unknown"),
            "motion_direction": _mode([_direction(item.get("motion_direction")) for item in items], "unknown"),
        })
    return {"stages": stages}


def _parse_canary_json(raw: str) -> tuple[Any, bool, str | None]:
    text = raw.strip()
    try:
        return json.loads(text), True, None
    except (json.JSONDecodeError, TypeError) as exc:
        match = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", text, flags=re.DOTALL | re.IGNORECASE)
        if match:
            try:
                return json.loads(match.group(1).strip()), False, "markdown_json_fence"
            except json.JSONDecodeError:
                pass
        return None, False, str(exc)


def score_report(report: Any, gold: dict[str, Any], *, tolerance_seconds: float = 3.0) -> dict[str, Any]:
    expected = list(gold.get("stages", []))
    result: dict[str, Any] = {
        "valid_json": isinstance(report, dict),
        "stage_count": 0,
        "expected_stage_count": len(expected),
        "stages": [],
        "passed": False,
    }
    if not isinstance(report, dict) or not isinstance(report.get("stages"), list):
        result["reason"] = "top-level object or stages array missing"
        return result
    stages = report["stages"]
    result["stage_count"] = len(stages)
    for index, target in enumerate(expected):
        candidate = stages[index] if index < len(stages) and isinstance(stages[index], dict) else {}
        try:
            start_error = abs(float(candidate.get("start_seconds")) - float(target["start_seconds"]))
            end_error = abs(float(candidate.get("end_seconds")) - float(target["end_seconds"]))
        except (TypeError, ValueError):
            start_error = end_error = math.inf
        expected_color = set(target.get("allowed_colors", [target.get("background_color", "")]))
        expected_shape = set(target.get("allowed_shapes", [target.get("object_shape", "")]))
        shape_ok = _contains_alias(candidate.get("object_shape"), expected_shape)
        color_ok = _contains_alias(candidate.get("background_color"), expected_color)
        count_ok = candidate.get("object_count") == target.get("object_count")
        direction_ok = _direction(candidate.get("motion_direction")) == target.get("motion_direction")
        stage_result = {
            "index": index,
            "time_ok": start_error <= tolerance_seconds and end_error <= tolerance_seconds,
            "start_error_seconds": start_error,
            "end_error_seconds": end_error,
            "color_ok": color_ok,
            "object_count_ok": count_ok,
            "shape_ok": shape_ok,
            "motion_direction_ok": direction_ok,
            "cross_chunk_event": bool(target.get("cross_chunk_event")),
        }
        stage_result["passed"] = all(stage_result[key] for key in ("time_ok", "color_ok", "object_count_ok", "shape_ok", "motion_direction_ok"))
        result["stages"].append(stage_result)
    result["no_extra_stage"] = len(stages) == len(expected)
    result["cross_chunk_events_ok"] = all(
        item["passed"] for item, target in zip(result["stages"], expected) if target.get("cross_chunk_event")
    )
    result["passed"] = bool(
        result["valid_json"] and result["no_extra_stage"] and len(result["stages"]) == len(expected)
        and all(item["passed"] for item in result["stages"])
        and result["cross_chunk_events_ok"]
    )
    return result


def _ffprobe_duration(path: Path) -> float:
    completed = subprocess.run(
        [
            resolve_media_executable("ffprobe"),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True, text=True, check=True, timeout=60,
    )
    return float(completed.stdout.strip())


def _canary_backend(name: str):
    if name == "cuda":
        try:
            from scripts.native_video_cuda_backend import NativeVideoCudaWorkerBackend
        except ModuleNotFoundError:
            from native_video_cuda_backend import NativeVideoCudaWorkerBackend
        return NativeVideoCudaWorkerBackend(cwd=Path(__file__).resolve().parents[1])
    if name == "mlx":
        return NativeVideoWorkerBackend(cwd=Path(__file__).resolve().parents[1])
    raise ValueError(f"unsupported canary backend: {name}")


def run_canary(
    video: Path,
    gold_path: Path,
    output_dir: Path,
    *,
    model_id: str,
    revision: str,
    repeat: int = 2,
    fps: float = 1.0,
    max_tokens: int = 4096,
    chunk_seconds: float = 60.0,
    overlap_seconds: float = 2.0,
    backend_name: str = "cuda" if sys.platform == "win32" else "mlx",
) -> dict[str, Any]:
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    source_sha = sha256_file(video)
    if gold.get("fixture_sha256") != source_sha:
        raise ValueError(f"gold fixture SHA does not match video: {source_sha}")
    duration = _ffprobe_duration(video)
    output_dir.mkdir(parents=True, exist_ok=True)
    plan = build_chunk_plan(
        duration,
        policy="segmented",
        chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds,
    )
    plan_sha = chunk_plan_sha256(plan)
    attempts: list[dict[str, Any]] = []
    backend = _canary_backend(backend_name)
    for index in range(1, repeat + 1):
        scene_requests = []
        for chunk in plan:
            local_duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
            scene_requests.append({
                "request_id": f"canary-{index}-{chunk['chunk_index']}", "clip_id": "semantic-canary", "chunk_id": str(chunk["chunk_index"]),
                "role": "semantic_canary", "model_id": model_id, "revision": revision, "video_path": video,
                "start_seconds": chunk["start_seconds"], "end_seconds": chunk["end_seconds"], "fps": fps,
                "prompt": canary_prompt(local_duration, fps), "max_tokens": max_tokens, "temperature": 0.0,
                "thinking_mode": "disabled", "source_sha256": source_sha, "segment_plan_sha256": plan_sha,
                "json_schema": CANARY_JSON_SCHEMA,
            })
        motion_probes = list(gold.get("motion_probes", []))
        motion_requests = []
        for probe_index, probe in enumerate(motion_probes):
            sample_times = [float(value) for value in probe["sample_times"]]
            motion_requests.append({
                "request_id": f"canary-{index}-motion-{probe_index}",
                "clip_id": "semantic-canary",
                "chunk_id": f"motion-{probe_index}",
                "role": "semantic_canary_motion",
                "model_id": model_id,
                "revision": revision,
                "video_path": video,
                "start_seconds": sample_times[0],
                "end_seconds": sample_times[-1],
                "fps": (len(sample_times) - 1) / (sample_times[-1] - sample_times[0]),
                "sample_times": sample_times,
                "prompt": motion_probe_prompt(len(sample_times)),
                "max_tokens": min(max_tokens, 256),
                "temperature": 0.0,
                "thinking_mode": "disabled",
                "source_sha256": source_sha,
                "segment_plan_sha256": plan_sha,
                "json_schema": MOTION_PROBE_SCHEMA,
            })
        all_results = backend.run_pass(scene_requests + motion_requests)
        scene_results = all_results[:len(scene_requests)]
        motion_results = all_results[len(scene_requests):]
        chunk_records: list[dict[str, Any]] = []
        parsed_chunks: list[tuple[dict[str, Any], dict[str, Any]]] = []
        strict_json = True
        for chunk, result in zip(plan, scene_results):
            report, legal_json, parse_error = _parse_canary_json(result.stdout) if result.returncode == 0 else (None, False, result.stderr)
            strict_json = strict_json and legal_json
            if isinstance(report, dict):
                parsed_chunks.append((chunk, report))
            chunk_records.append({
                "chunk_index": chunk["chunk_index"], "start_seconds": chunk["start_seconds"], "end_seconds": chunk["end_seconds"],
                "returncode": result.returncode, "stderr": result.stderr, "raw_output": result.stdout,
                "strict_json": legal_json, "parse_error": parse_error, "parsed_report": report,
                "sample_count": result.sample_count, "sample_times": list(result.sample_times),
                "sample_fps": result.sample_fps, "sample_plan_sha256": result.sample_plan_sha256,
            })
        report = aggregate_chunk_reports(parsed_chunks)
        probe_records: list[dict[str, Any]] = []
        for probe_index, (probe, result) in enumerate(zip(motion_probes, motion_results)):
            parsed, legal_json, parse_error = (
                _parse_canary_json(result.stdout)
                if result.returncode == 0
                else (None, False, result.stderr)
            )
            strict_json = strict_json and legal_json
            direction = motion_from_regions(parsed)
            stage_index = int(probe["stage_index"])
            if 0 <= stage_index < len(report.get("stages", [])) and direction != "unknown":
                report["stages"][stage_index]["motion_direction"] = direction
            probe_records.append({
                "probe_index": probe_index,
                "stage_index": stage_index,
                "sample_times_requested": list(probe["sample_times"]),
                "returncode": result.returncode,
                "stderr": result.stderr,
                "raw_output": result.stdout,
                "strict_json": legal_json,
                "parse_error": parse_error,
                "parsed_report": parsed,
                "derived_motion_direction": direction,
                "sample_count": result.sample_count,
                "sample_times": list(result.sample_times),
                "sample_fps": result.sample_fps,
                "sample_plan_sha256": result.sample_plan_sha256,
            })
        score = score_report(report, gold)
        score["strict_json"] = strict_json
        score["passed"] = bool(score.get("passed") and strict_json)
        record = {
            "attempt": index,
            "model_id": model_id,
            "revision": revision,
            "source_sha256": source_sha,
            "duration_seconds": duration,
            "fps": fps,
            "max_tokens": max_tokens,
            "chunk_seconds": chunk_seconds,
            "overlap_seconds": overlap_seconds,
            "temperature": 0.0,
            "thinking_mode": "disabled",
            "segment_plan": plan,
            "segment_plan_sha256": plan_sha,
            "chunks": chunk_records,
            "motion_probes": probe_records,
            "parsed_report": report,
            "score": score,
        }
        (output_dir / f"attempt-{index}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        attempts.append(record)
    close_backend = getattr(backend, "close", None)
    if callable(close_backend):
        close_backend()
    summary = {
        "model_id": model_id,
        "revision": revision,
        "source_sha256": source_sha,
        "gold_sha256": sha256_file(gold_path),
        "repeat": repeat,
        "passed_count": sum(1 for item in attempts if item["score"].get("passed")),
        "passed_2_of_2": repeat == 2 and all(item["score"].get("passed") for item in attempts),
        "attempts": [{"attempt": item["attempt"], "passed": item["score"].get("passed", False), "score": item["score"]} for item in attempts],
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True)
    parser.add_argument("--gold", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--fps", type=float, default=1.0)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--chunk-seconds", type=float, default=60.0)
    parser.add_argument("--overlap-seconds", type=float, default=2.0)
    parser.add_argument(
        "--backend",
        choices=("cuda", "mlx"),
        default="cuda" if sys.platform == "win32" else "mlx",
    )
    args = parser.parse_args()
    summary = run_canary(
        Path(args.video).expanduser().resolve(), Path(args.gold).expanduser().resolve(), Path(args.output_dir).expanduser().resolve(),
        model_id=args.model, revision=args.revision, repeat=args.repeat, fps=args.fps, max_tokens=args.max_tokens,
        chunk_seconds=args.chunk_seconds, overlap_seconds=args.overlap_seconds,
        backend_name=args.backend,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["passed_2_of_2"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
