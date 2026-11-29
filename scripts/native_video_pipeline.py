"""Isolated native-video v7 pipeline.

The pipeline keeps source identity, execution chunks, model runs and semantic
segments separate.  Model calls happen outside SQLite write transactions;
every state transition is committed independently so an interrupted run is
recoverable without treating a partial result as verified.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import platform
import sqlite3
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from scripts.native_video_backend import BackendResult, NativeVideoBackend, NativeVideoWorkerBackend
    from scripts.native_video_chunks import build_chunk_plan, chunk_plan_sha256, validate_chunk_plan
    from scripts.native_video_contract import (
        SCHEMA_VERSION,
        REPORT_JSON_SCHEMA,
        CONFLICT_POLICY_VERSION,
        ContractError,
        Conflict,
        canonical_json,
        compare_reports,
        json_sha256,
        machine_status,
        parse_response,
        validate_report,
    )
    from scripts.native_video_store import create_schema
except ModuleNotFoundError:  # Direct ``python scripts/native_video_pipeline.py`` entry.
    from native_video_backend import BackendResult, NativeVideoBackend, NativeVideoWorkerBackend
    from native_video_chunks import build_chunk_plan, chunk_plan_sha256, validate_chunk_plan
    from native_video_contract import (
        SCHEMA_VERSION,
        REPORT_JSON_SCHEMA,
        CONFLICT_POLICY_VERSION,
        ContractError,
        Conflict,
        canonical_json,
        compare_reports,
        json_sha256,
        machine_status,
        parse_response,
        validate_report,
    )
    from native_video_store import create_schema


VIDEO_SUFFIXES = {".mp4", ".mov", ".mxf", ".m4v"}
ROLE_ORDER = ("generator", "blind_reviewer", "adjudicator")
PROMPT_VERSION = b"native-video-v7-prompt-local-time-v8-structured-owned-overlap-configurable-preprocess"
DEFAULT_FPS = 2.0
DEFAULT_CHUNK_SECONDS = 10.0
DEFAULT_OVERLAP_SECONDS = 2.0
MODEL_VISIBLE_FRAME_LIMIT = 32
DECODER_POLICY = "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-v2"
DEFAULT_MODEL_INPUT_MAX_EDGE = 1280
MAX_MODEL_INPUT_EDGE = 1920


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def review_policy_sha256() -> str:
    return hashlib.sha256(CONFLICT_POLICY_VERSION.encode("utf-8")).hexdigest()


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def sampling_plan_sha256(sample_times: Iterable[float], sample_fps: float) -> str:
    payload = {
        "sample_fps": round(float(sample_fps), 9),
        "sample_times": [round(float(value), 9) for value in sample_times],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def ffprobe(path: Path) -> dict[str, Any]:
    command = [
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration,size:stream=codec_name,width,height,r_frame_rate,nb_frames",
        "-of", "json", str(path),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or "ffprobe failed")
    value = json.loads(completed.stdout)
    return {"duration_seconds": float(value["format"]["duration"]), "ffprobe": value}


def prompt_for_report(duration: float, *, global_start: float = 0.0, global_end: float | None = None) -> str:
    """Build a local-time prompt; global range is provenance, not model time."""
    end = float(duration if global_end is None else global_end)
    return (
        "Read the original video interval directly. Return ONLY one complete valid JSON object: no markdown fence, "
        "no commentary, no extra keys, and no equals signs. All start_seconds/end_seconds values MUST be local "
        f"to this interval from 0.0 to {duration}. The source interval is {global_start} to {end} seconds. "
        "camera_movement MUST be an array of OBJECTS with keys type,start_seconds,end_seconds,direction,evidence,confidence; "
        "never strings. uncertainties MUST be an array. Use only visible evidence; use [] when there is no evidence. "
        "Keep the JSON compact: use 1-4 temporal_segments and no more than 5 items in any list. "
        "Split temporal_segments whenever the visible event changes. Segments must be ordered, non-overlapping, "
        "start at 0.0, end at the interval duration, and leave no unexplained gap. "
        "Summary, visible_event, composition values, and movement evidence must describe concrete visible content. "
        "Never output the placeholder words short, event, or placeholder. For an empty or black view, write "
        "no visible content. Schema: {\"summary\":\"no visible content\",\"subjects\":[],\"actions\":[],"
        "\"scene\":{\"setting\":\"\",\"indoor_outdoor\":\"unknown\",\"day_night\":\"unknown\",\"weather\":\"unknown\"},"
        "\"temporal_segments\":[{\"start_seconds\":0.0,"
        f"\"end_seconds\":{duration},\"visible_event\":\"no visible content\",\"subjects\":[],\"actions\":[],\"confidence\":0.0}}],"
        "\"composition\":{\"shot_scale\":\"unknown\",\"camera_angle\":\"unknown\",\"framing\":\"no visible content\",\"depth\":\"no visible content\"},"
        f"\"camera_movement\":[{{\"type\":\"unknown\",\"start_seconds\":0.0,\"end_seconds\":{duration},"
        "\"direction\":\"unknown\",\"evidence\":\"no visible content\",\"confidence\":0.0}}],"
        "\"lighting\":[],\"visible_text\":[],\"quality_issues\":[],\"best_moments\":[],"
        "\"editorial_uses\":[],\"audio_status\":\"audio_not_reviewed\",\"uncertainties\":[]}. "
        "The final JSON key must be exactly \"uncertainties\" and the final character must be }."
    )


def prompt_for_adjudication(
    duration: float,
    generator: dict[str, Any],
    reviewer: dict[str, Any],
    conflicts: Iterable[Conflict],
    *,
    global_start: float = 0.0,
    global_end: float | None = None,
) -> str:
    conflict_text = json.dumps([conflict.__dict__ for conflict in conflicts], ensure_ascii=False, separators=(",", ":"))
    return (
        prompt_for_report(duration, global_start=global_start, global_end=global_end)
        + " You are the final local adjudicator. Read the same original video interval again and compare two "
        + "untrusted reports. Preserve uncertainty; do not silently erase disagreement. Output only the report object. "
        + "REPORT_A=" + json.dumps(generator, ensure_ascii=False, separators=(",", ":"))
        + " REPORT_B=" + json.dumps(reviewer, ensure_ascii=False, separators=(",", ":"))
        + " DETERMINISTIC_CONFLICTS=" + conflict_text
    )


@dataclass(frozen=True)
class ClipIdentity:
    clip_id: str
    source_sha256: str
    source_size: int
    duration_seconds: float
    relative_path: str
    source_root_id: str


def clip_identity(
    path: Path,
    root: Path,
    duration: float | None = None,
    source_root_id: str | None = None,
) -> ClipIdentity:
    """Create a portable identity; host absolute paths never enter clip_id."""
    logical_path = path.absolute()
    logical_root = root.absolute()
    try:
        relative = logical_path.relative_to(logical_root).as_posix()
    except ValueError as exc:
        raise ValueError("source path is outside source root") from exc
    physical_path = path.resolve()
    source_sha = sha256_file(physical_path)
    size = physical_path.stat().st_size
    root_id = source_root_id or logical_root.name
    if not root_id or "/" in root_id or "\\" in root_id:
        raise ValueError("source_root_id must be a stable logical name or UUID")
    identity_text = f"{root_id}\n{source_sha}\n{size}\n{relative}"
    clip_id = hashlib.sha256(identity_text.encode("utf-8")).hexdigest()
    return ClipIdentity(clip_id, source_sha, size, float(duration or 0), relative, root_id)


@dataclass(frozen=True)
class RuntimeConfig:
    fps: float
    max_tokens: int
    temperature: float
    thinking_mode: str
    backend_entrypoint: str
    backend_version: str
    python_version: str
    segment_policy: str
    chunk_seconds: float
    overlap_seconds: float
    segment_plan_sha256: str
    primary_model_id: str
    primary_model_revision: str
    review_model_id: str
    review_model_revision: str
    prompt_sha256: str
    schema_sha256: str
    model_input_max_edge: int

    def as_dict(self, *, role: str, model_id: str, model_revision: str, chunk: dict[str, Any]) -> dict[str, Any]:
        return {
            "fps": self.fps,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "thinking_mode": self.thinking_mode,
            "backend_entrypoint": self.backend_entrypoint,
            "backend_version": self.backend_version,
            "python_version": self.python_version,
            "segment_policy": self.segment_policy,
            "chunk_seconds": self.chunk_seconds,
            "overlap_seconds": self.overlap_seconds,
            "segment_plan_sha256": self.segment_plan_sha256,
            "decoder_policy": DECODER_POLICY,
            "model_input_max_edge": self.model_input_max_edge,
            "role": role,
            "model_id": model_id,
            "model_revision": model_revision,
            "chunk_index": chunk["chunk_index"],
            "chunk_start_seconds": chunk["start_seconds"],
            "chunk_end_seconds": chunk["end_seconds"],
        }


def _backend_provenance(backend: Any) -> tuple[str, str, str]:
    name = str(getattr(backend, "backend_name", backend.__class__.__name__))
    entrypoint = str(getattr(backend, "backend_entrypoint", "custom backend"))
    version = getattr(backend, "backend_version", None)
    if version is None:
        try:
            version = importlib.metadata.version("mlx-vlm")
        except importlib.metadata.PackageNotFoundError:
            version = "unknown"
    return entrypoint, str(version), platform.python_version()


def _failed_result(error: Exception) -> BackendResult:
    return BackendResult(stdout="", stderr=str(error), returncode=1, wall_time_ms=0)


def _insert_run(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    chunk_id: str,
    chunk: dict[str, Any],
    role: str,
    model_id: str,
    revision: str,
    prompt: str,
    runtime: dict[str, Any],
    result: BackendResult,
    parsed: dict[str, Any] | None,
    status: str,
    error: str | None,
) -> str:
    run_id = str(uuid.uuid4())
    now = utc_now()
    raw = json.dumps({
        "stdout": result.stdout,
        "stderr": result.stderr,
        "returncode": result.returncode,
        "sample_count": getattr(result, "sample_count", None),
        "sample_times": list(getattr(result, "sample_times", ()) or ()),
        "sample_fps": getattr(result, "sample_fps", None),
        "sample_plan_sha256": getattr(result, "sample_plan_sha256", None),
        "sample_width": getattr(result, "sample_width", None),
        "sample_height": getattr(result, "sample_height", None),
        "sample_pixels_sha256": getattr(result, "sample_pixels_sha256", None),
        "decoder": getattr(result, "decoder", None),
    }, ensure_ascii=False)
    connection.execute(
        """INSERT INTO native_video_runs(
            run_id,attempt_id,chunk_id,clip_id,role,source_sha256,source_size,source_duration,relative_path,
            source_root_id,model_id,model_revision,backend_name,backend_entrypoint,backend_version,python_version,
            prompt_sha256,schema_sha256,segment_plan_sha256,runtime_config_json,started_at,finished_at,wall_time_ms,
            raw_output_json,parsed_output_json,sample_count,sample_times_json,sample_fps,sample_plan_sha256,
            sample_width,sample_height,sample_pixels_sha256,status,error_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id, attempt_id, chunk_id, identity.clip_id, role, identity.source_sha256, identity.source_size,
            identity.duration_seconds, identity.relative_path, identity.source_root_id, model_id, revision,
            runtime["backend_name"], runtime["backend_entrypoint"], runtime["backend_version"], runtime["python_version"],
            hashlib.sha256(prompt.encode("utf-8")).hexdigest(), runtime["schema_sha256"], runtime["segment_plan_sha256"],
            canonical_json(runtime["config"]), now, now, int(result.wall_time_ms), raw,
            json.dumps(parsed, ensure_ascii=False) if parsed is not None else None,
            getattr(result, "sample_count", None),
            json.dumps(list(getattr(result, "sample_times", ()) or ()), ensure_ascii=False),
            getattr(result, "sample_fps", None), getattr(result, "sample_plan_sha256", None),
            getattr(result, "sample_width", None), getattr(result, "sample_height", None),
            getattr(result, "sample_pixels_sha256", None), status,
            json.dumps({"error": error}, ensure_ascii=False) if error else None,
        ),
    )
    return run_id


def _upsert_root(connection: sqlite3.Connection, *, identity: ClipIdentity, root: Path) -> None:
    now = utc_now()
    connection.execute(
        """INSERT INTO source_roots(source_root_id,logical_name,host_root_path,created_at,updated_at)
           VALUES(?,?,?,?,?)
           ON CONFLICT(source_root_id) DO UPDATE SET host_root_path=excluded.host_root_path, updated_at=excluded.updated_at""",
        (identity.source_root_id, identity.source_root_id, str(root.absolute()), now, now),
    )


def _create_attempt(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    plan: list[dict[str, Any]],
    runtime_config: RuntimeConfig,
) -> tuple[str, dict[int, str]]:
    attempt_id = str(uuid.uuid4())
    now = utc_now()
    connection.execute(
        """INSERT INTO native_video_attempts(
            attempt_id,clip_id,source_sha256,source_size,source_duration,relative_path,source_root_id,
            segment_policy,segment_plan_json,segment_plan_sha256,fps,max_tokens,temperature,thinking_mode,
            backend_entrypoint,backend_version,python_version,primary_model_id,primary_model_revision,
            review_model_id,review_model_revision,prompt_sha256,schema_sha256,status,created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            attempt_id, identity.clip_id, identity.source_sha256, identity.source_size, identity.duration_seconds,
            identity.relative_path, identity.source_root_id, runtime_config.segment_policy, canonical_json(plan),
            runtime_config.segment_plan_sha256, runtime_config.fps, runtime_config.max_tokens, runtime_config.temperature,
            runtime_config.thinking_mode, runtime_config.backend_entrypoint, runtime_config.backend_version,
            runtime_config.python_version, runtime_config.primary_model_id, runtime_config.primary_model_revision,
            runtime_config.review_model_id, runtime_config.review_model_revision, runtime_config.prompt_sha256,
            runtime_config.schema_sha256, "pending", now, now,
        ),
    )
    chunk_ids: dict[int, str] = {}
    for chunk in plan:
        chunk_id = str(uuid.uuid4())
        chunk_ids[int(chunk["chunk_index"])] = chunk_id
        connection.execute(
            """INSERT INTO native_video_chunks(
                chunk_id,attempt_id,clip_id,chunk_index,start_seconds,end_seconds,overlap_before_seconds,
                overlap_after_seconds,plan_json,plan_sha256,status
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                chunk_id, attempt_id, identity.clip_id, chunk["chunk_index"], chunk["start_seconds"], chunk["end_seconds"],
                chunk["overlap_before_seconds"], chunk["overlap_after_seconds"], canonical_json(chunk),
                runtime_config.segment_plan_sha256, "pending",
            ),
        )
    return attempt_id, chunk_ids


def _attempt_matches(row: sqlite3.Row, identity: ClipIdentity, config: RuntimeConfig) -> bool:
    return (
        row["source_sha256"] == identity.source_sha256
        and int(row["source_size"]) == identity.source_size
        and abs(float(row["source_duration"]) - identity.duration_seconds) <= 1e-5
        and row["relative_path"] == identity.relative_path
        and row["source_root_id"] == identity.source_root_id
        and row["segment_plan_sha256"] == config.segment_plan_sha256
        and float(row["fps"]) == config.fps
        and int(row["max_tokens"]) == config.max_tokens
        and float(row["temperature"]) == config.temperature
        and row["thinking_mode"] == config.thinking_mode
        and row["backend_entrypoint"] == config.backend_entrypoint
        and row["backend_version"] == config.backend_version
        and row["python_version"] == config.python_version
        and row["primary_model_id"] == config.primary_model_id
        and row["primary_model_revision"] == config.primary_model_revision
        and row["review_model_id"] == config.review_model_id
        and row["review_model_revision"] == config.review_model_revision
        and row["prompt_sha256"] == config.prompt_sha256
        and row["schema_sha256"] == config.schema_sha256
    )


def _find_resume_attempt(connection: sqlite3.Connection, identity: ClipIdentity, config: RuntimeConfig) -> sqlite3.Row | None:
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "SELECT * FROM native_video_attempts WHERE clip_id=? ORDER BY created_at DESC",
        (identity.clip_id,),
    ).fetchall()
    for row in rows:
        if _attempt_matches(row, identity, config):
            return row
    return None


def _load_chunks(connection: sqlite3.Connection, attempt_id: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return connection.execute(
        "SELECT * FROM native_video_chunks WHERE attempt_id=? ORDER BY chunk_index",
        (attempt_id,),
    ).fetchall()


def _load_cached_runs(connection: sqlite3.Connection, attempt_id: str) -> dict[tuple[str, str], tuple[str, dict[str, Any]]]:
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        """SELECT run_id,chunk_id,role,parsed_output_json FROM native_video_runs
           WHERE attempt_id=? AND status='parsed' AND parsed_output_json IS NOT NULL
           ORDER BY finished_at ASC""",
        (attempt_id,),
    ).fetchall()
    cached: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for row in rows:
        cached[(row["chunk_id"], row["role"])] = (row["run_id"], json.loads(row["parsed_output_json"]))
    return cached


def _shift_report(report: dict[str, Any], offset: float, duration: float) -> dict[str, Any]:
    value = json.loads(json.dumps(report))
    for key in ("temporal_segments", "camera_movement"):
        for item in value.get(key, []):
            if isinstance(item, dict):
                item["start_seconds"] = round(max(0.0, min(duration, float(item["start_seconds"]) + offset)), 6)
                item["end_seconds"] = round(max(0.0, min(duration, float(item["end_seconds"]) + offset)), 6)
    return value


def _shift_owned_report(
    report: dict[str, Any],
    chunk: dict[str, Any] | sqlite3.Row,
    duration: float,
) -> dict[str, Any]:
    """Globalize a chunk report after assigning each overlap to one owner."""
    value = json.loads(json.dumps(report))
    offset = float(chunk["start_seconds"])
    owner_start = offset + float(chunk["overlap_before_seconds"]) / 2.0
    owner_end = float(chunk["end_seconds"]) - float(chunk["overlap_after_seconds"]) / 2.0
    for key in ("temporal_segments", "camera_movement"):
        owned = []
        for item in value.get(key, []):
            if not isinstance(item, dict):
                continue
            start = max(owner_start, offset + float(item["start_seconds"]))
            end = min(owner_end, offset + float(item["end_seconds"]))
            if end <= start + 1e-6:
                continue
            shifted = dict(item)
            shifted["start_seconds"] = round(max(0.0, min(duration, start)), 6)
            shifted["end_seconds"] = round(max(0.0, min(duration, end)), 6)
            owned.append(shifted)
        value[key] = owned
    return value


def _unique_values(values: Iterable[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for value in values:
        key = canonical_json(value)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _merge_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministically de-duplicate only semantically equivalent overlaps."""
    merged: list[dict[str, Any]] = []
    for segment in sorted(segments, key=lambda item: (float(item["start_seconds"]), float(item["end_seconds"]), canonical_json(item))):
        start, end = float(segment["start_seconds"]), float(segment["end_seconds"])
        if "visible_event" in segment:
            signature = (
                "event",
                tuple(sorted(str(value).strip().lower() for value in segment.get("subjects", []))),
                tuple(sorted(str(value).strip().lower() for value in segment.get("actions", []))),
                str(segment.get("visible_event", "")).strip().lower(),
            )
        else:
            signature = (
                "movement",
                str(segment.get("type", "")).strip().lower(),
                str(segment.get("direction", "")).strip().lower(),
            )
        duplicate = False
        for existing in merged:
            e_start, e_end = float(existing["start_seconds"]), float(existing["end_seconds"])
            overlap = max(0.0, min(end, e_end) - max(start, e_start))
            union = max(end, e_end) - min(start, e_start)
            if "visible_event" in existing:
                existing_signature = (
                    "event",
                    tuple(sorted(str(value).strip().lower() for value in existing.get("subjects", []))),
                    tuple(sorted(str(value).strip().lower() for value in existing.get("actions", []))),
                    str(existing.get("visible_event", "")).strip().lower(),
                )
            else:
                existing_signature = (
                    "movement",
                    str(existing.get("type", "")).strip().lower(),
                    str(existing.get("direction", "")).strip().lower(),
                )
            adjacent = start <= e_end + 1e-4
            equivalent_overlap = union > 0 and overlap / union >= 0.5
            if (adjacent or equivalent_overlap) and signature == existing_signature:
                existing["start_seconds"] = min(e_start, start)
                existing["end_seconds"] = max(e_end, end)
                duplicate = True
                break
        if not duplicate:
            merged.append(segment)
    return merged


def _aggregate_reports(reports: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not reports:
        return None
    first = json.loads(json.dumps(reports[0]))
    for key in ("subjects", "actions", "lighting", "visible_text", "quality_issues", "best_moments", "editorial_uses", "uncertainties"):
        first[key] = _unique_values(item for report in reports for item in report.get(key, []))
    first["temporal_segments"] = _merge_segments([item for report in reports for item in report.get("temporal_segments", [])])
    first["camera_movement"] = _merge_segments([item for report in reports for item in report.get("camera_movement", [])])
    subject_text = ", ".join(str(value).strip() for value in first["subjects"][:12] if str(value).strip())
    action_text = ", ".join(str(value).strip() for value in first["actions"][:8] if str(value).strip())
    summary_parts = []
    if subject_text:
        summary_parts.append(f"Video shows {subject_text}.")
    if action_text:
        summary_parts.append(f"Visible actions include {action_text}.")
    first["summary"] = " ".join(summary_parts) or next(
        (str(report["summary"]).strip() for report in reports if str(report.get("summary", "")).strip()),
        "no visible content",
    )
    return first


def _record_run(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    chunk_row: sqlite3.Row,
    role: str,
    model_id: str,
    revision: str,
    prompt: str,
    config: RuntimeConfig,
    backend_name: str,
    result: BackendResult,
    parsed: dict[str, Any] | None,
    status: str,
    error: str | None,
    parser_wrapper: str | None = None,
) -> str:
    runtime = {
        "backend_name": backend_name,
        "backend_entrypoint": config.backend_entrypoint,
        "backend_version": config.backend_version,
        "python_version": config.python_version,
        "schema_sha256": config.schema_sha256,
        "segment_plan_sha256": config.segment_plan_sha256,
        "config": config.as_dict(role=role, model_id=model_id, model_revision=revision, chunk=dict(chunk_row)),
    }
    with connection:
        run_id = _insert_run(
            connection, identity=identity, attempt_id=attempt_id, chunk_id=chunk_row["chunk_id"], chunk=dict(chunk_row),
            role=role, model_id=model_id, revision=revision, prompt=prompt, runtime=runtime, result=result,
            parsed=parsed, status=status, error=error,
        )
        column = {"generator": "generator_run_id", "blind_reviewer": "reviewer_run_id", "adjudicator": "adjudicator_run_id"}[role]
        chunk_status = {"generator": "generator_complete", "blind_reviewer": "reviewer_complete", "adjudicator": "complete"}[role] if parsed else "failed"
        if parser_wrapper:
            connection.execute("UPDATE native_video_runs SET raw_output_json=json_set(raw_output_json, '$.parser_wrapper', ?) WHERE run_id=?", (parser_wrapper, run_id))
        connection.execute(f"UPDATE native_video_chunks SET {column}=?, status=?, error_json=? WHERE chunk_id=?", (run_id, chunk_status, json.dumps({"error": error}) if error else None, chunk_row["chunk_id"]))
        attempt_column = {"generator": "current_generator_run_id", "blind_reviewer": "current_reviewer_run_id", "adjudicator": "current_adjudicator_run_id"}[role]
        connection.execute("UPDATE native_video_attempts SET " + attempt_column + "=?, status=?, updated_at=? WHERE attempt_id=?", (run_id, "running" if parsed else "failed", utc_now(), attempt_id))
    return run_id


def _sample_receipt_errors(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    chunks: list[sqlite3.Row],
    run_ids: dict[tuple[str, str], str],
) -> list[tuple[str, str]]:
    """Return per-chunk receipt failures; no receipt means unverified."""
    errors: list[tuple[str, str]] = []
    connection.row_factory = sqlite3.Row
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        receipts: list[tuple[str, tuple[Any, ...]]] = []
        for role in ROLE_ORDER:
            run_id = run_ids.get((chunk_id, role))
            if not run_id:
                errors.append((chunk_id, f"missing {role} run for sample receipt"))
                continue
            row = connection.execute(
                """SELECT source_sha256,chunk_id,runtime_config_json,sample_count,sample_times_json,
                          sample_fps,sample_plan_sha256,sample_width,sample_height,sample_pixels_sha256
                   FROM native_video_runs WHERE run_id=?""",
                (run_id,),
            ).fetchone()
            if row is None:
                errors.append((chunk_id, f"run {run_id} is missing from sample receipt lookup"))
                continue
            try:
                times = json.loads(row["sample_times_json"] or "null")
                runtime = json.loads(row["runtime_config_json"] or "{}")
            except json.JSONDecodeError:
                errors.append((chunk_id, f"{role} sample receipt is not valid JSON"))
                continue
            if (
                not isinstance(times, list)
                or row["sample_count"] is None
                or row["sample_fps"] is None
                or not row["sample_plan_sha256"]
                or row["sample_width"] is None
                or row["sample_height"] is None
                or not row["sample_pixels_sha256"]
            ):
                errors.append((chunk_id, f"{role} sample receipt is incomplete"))
                continue
            if int(row["sample_count"]) != len(times):
                errors.append((chunk_id, f"{role} sample_count does not match sample_times"))
            calculated = sampling_plan_sha256(times, float(row["sample_fps"]))
            if calculated != row["sample_plan_sha256"]:
                errors.append((chunk_id, f"{role} sample_plan_sha256 does not match sample_times/sample_fps"))
            if row["source_sha256"] != identity.source_sha256 or row["chunk_id"] != chunk_id:
                errors.append((chunk_id, f"{role} source or chunk identity differs"))
            receipts.append((role, (
                row["source_sha256"], float(runtime.get("fps")) if runtime.get("fps") is not None else None,
                int(row["sample_count"]), tuple(round(float(value), 9) for value in times),
                round(float(row["sample_fps"]), 9), row["sample_plan_sha256"],
                int(row["sample_width"]), int(row["sample_height"]), row["sample_pixels_sha256"],
            )))
        if len(receipts) == len(ROLE_ORDER):
            first = receipts[0][1]
            for role, receipt in receipts[1:]:
                if receipt != first:
                    errors.append((chunk_id, f"{role} sample receipt differs from {receipts[0][0]}"))
    return errors


def _call_backend(backend: Any, **kwargs: Any) -> BackendResult:
    try:
        return backend.run(**kwargs)
    except Exception as exc:
        return _failed_result(exc)


def _execute_pass(backend: Any, requests: list[dict[str, Any]]) -> list[BackendResult]:
    """Use one persistent model worker per pass when the backend provides it."""
    if not requests:
        return []
    run_pass = getattr(backend, "run_pass", None)
    if callable(run_pass):
        try:
            return list(run_pass(requests))
        except Exception as exc:
            return [_failed_result(exc) for _ in requests]
    return [_call_backend(backend, **request) for request in requests]


def _parse_result(result: BackendResult, duration: float) -> tuple[dict[str, Any] | None, str | None, str | None]:
    try:
        if result.returncode:
            raise ContractError(f"backend return code {result.returncode}: {result.stderr.strip()}")
        candidate = parse_response(result.stdout)
        errors = validate_report(candidate.report, duration)
        if errors:
            raise ContractError("; ".join(errors))
        return candidate.report, None, candidate.wrapper
    except (ContractError, json.JSONDecodeError) as exc:
        return None, str(exc), None


def _publish_report(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    run_ids: dict[tuple[str, str], str],
    final_status: str,
    final_report: dict[str, Any] | None,
    conflicts: list[tuple[str | None, Conflict]],
) -> None:
    with connection:
        connection.execute("UPDATE native_video_reports SET is_current=0 WHERE clip_id=?", (identity.clip_id,))
        connection.execute(
            """INSERT INTO native_video_reports(
                clip_id,attempt_id,source_sha256,relative_path,generator_run_id,reviewer_run_id,adjudication_run_id,
                final_status,final_report_json,review_policy_sha256,is_current,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(clip_id,attempt_id) DO UPDATE SET final_status=excluded.final_status,
                final_report_json=excluded.final_report_json,review_policy_sha256=excluded.review_policy_sha256,
                is_current=1,updated_at=excluded.updated_at""",
            (
                identity.clip_id, attempt_id, identity.source_sha256, identity.relative_path,
                next((run_id for (chunk_id, role), run_id in run_ids.items() if role == "generator"), None),
                next((run_id for (chunk_id, role), run_id in run_ids.items() if role == "blind_reviewer"), None),
                next((run_id for (chunk_id, role), run_id in run_ids.items() if role == "adjudicator"), None),
                final_status, json.dumps(final_report, ensure_ascii=False) if final_report else None,
                review_policy_sha256(), 1, utc_now(), utc_now(),
            ),
        )
        connection.execute("DELETE FROM native_video_segments WHERE clip_id=? AND attempt_id=?", (identity.clip_id, attempt_id))
        connection.execute("DELETE FROM native_video_conflicts WHERE clip_id=? AND attempt_id=?", (identity.clip_id, attempt_id))
        if final_report:
            for index, segment in enumerate(final_report.get("temporal_segments", [])):
                connection.execute("INSERT INTO native_video_segments VALUES (?,?,?,?,?,?)", (identity.clip_id, attempt_id, index, segment["start_seconds"], segment["end_seconds"], json.dumps(segment, ensure_ascii=False),))
        for index, (chunk_id, conflict) in enumerate(conflicts):
            connection.execute("INSERT INTO native_video_conflicts VALUES (?,?,?,?,?,?,?)", (identity.clip_id, attempt_id, chunk_id, index, conflict.kind, conflict.field, conflict.detail))
        status = "completed" if final_report and final_status != "unverified" else ("partial" if run_ids else "failed")
        connection.execute("UPDATE native_video_attempts SET status=?, updated_at=?, finished_at=? WHERE attempt_id=?", (status, utc_now(), utc_now(), attempt_id))


def process_clip(
    connection: sqlite3.Connection,
    *,
    path: Path,
    root: Path,
    backend: Any,
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    fps: float = DEFAULT_FPS,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    thinking_mode: str = "disabled",
    segment_policy: str = "auto",
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE,
    source_root_id: str | None = None,
    resume: bool = False,
) -> str:
    if max_edge < 64 or max_edge > MAX_MODEL_INPUT_EDGE:
        raise ValueError(f"max_edge must be between 64 and {MAX_MODEL_INPUT_EDGE}")
    duration = ffprobe(path)["duration_seconds"]
    identity = clip_identity(path, root, duration, source_root_id)
    plan = build_chunk_plan(duration, policy=segment_policy, chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds)
    validate_chunk_plan(plan, duration)
    for chunk in plan:
        sample_count = max(
            1,
            int(math.ceil((float(chunk["end_seconds"]) - float(chunk["start_seconds"])) * fps - 1e-9)),
        )
        if sample_count > MODEL_VISIBLE_FRAME_LIMIT:
            raise ValueError(
                f"chunk {chunk['chunk_index']} would produce {sample_count} samples, above the "
                f"{MODEL_VISIBLE_FRAME_LIMIT}-frame shared-model limit; shorten --chunk-seconds or lower --fps"
            )
    plan_sha = chunk_plan_sha256(plan)
    backend_entrypoint, backend_version, python_version = _backend_provenance(backend)
    prompt_sha = hashlib.sha256(PROMPT_VERSION).hexdigest()
    config = RuntimeConfig(
        fps=float(fps), max_tokens=int(max_tokens), temperature=float(temperature), thinking_mode=thinking_mode,
        backend_entrypoint=backend_entrypoint, backend_version=backend_version, python_version=python_version,
        segment_policy=segment_policy, chunk_seconds=float(chunk_seconds), overlap_seconds=float(overlap_seconds),
        segment_plan_sha256=plan_sha, primary_model_id=primary_model[0], primary_model_revision=primary_model[1],
        review_model_id=review_model[0], review_model_revision=review_model[1], prompt_sha256=prompt_sha,
        schema_sha256=json_sha256({
            "contract": SCHEMA_VERSION,
            "json_schema": REPORT_JSON_SCHEMA,
            "decoder_policy": DECODER_POLICY,
            "model_input_max_edge": max_edge,
        }),
        model_input_max_edge=int(max_edge),
    )
    with connection:
        _upsert_root(connection, identity=identity, root=root)
    attempt_row = _find_resume_attempt(connection, identity, config) if resume else None
    if attempt_row is None:
        with connection:
            attempt_id, chunk_ids = _create_attempt(connection, identity=identity, plan=plan, runtime_config=config)
    else:
        attempt_id = attempt_row["attempt_id"]
        chunk_ids = {row["chunk_index"]: row["chunk_id"] for row in _load_chunks(connection, attempt_id)}
    chunks = _load_chunks(connection, attempt_id)
    cached = _load_cached_runs(connection, attempt_id)
    reports: dict[tuple[str, str], dict[str, Any]] = {key: value[1] for key, value in cached.items()}
    run_ids: dict[tuple[str, str], str] = {key: value[0] for key, value in cached.items()}
    conflicts: list[tuple[str | None, Conflict]] = []

    for role, model in (("generator", primary_model), ("blind_reviewer", review_model)):
        pending: list[tuple[sqlite3.Row, str, dict[str, Any]]] = []
        for chunk_row in chunks:
            key = (chunk_row["chunk_id"], role)
            if key in reports:
                continue
            local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
            prompt = prompt_for_report(local_duration, global_start=float(chunk_row["start_seconds"]), global_end=float(chunk_row["end_seconds"]))
            pending.append((chunk_row, prompt, {
                "role": role, "model_id": model[0], "revision": model[1], "video_path": path, "prompt": prompt,
                "fps": config.fps, "max_tokens": config.max_tokens, "temperature": config.temperature,
                "max_edge": config.model_input_max_edge,
                "thinking_mode": config.thinking_mode, "chunk_id": chunk_row["chunk_id"], "chunk_index": chunk_row["chunk_index"],
                "start_seconds": chunk_row["start_seconds"], "end_seconds": chunk_row["end_seconds"],
                "source_sha256": identity.source_sha256, "segment_plan_sha256": config.segment_plan_sha256,
                "clip_id": identity.clip_id,
                "json_schema": REPORT_JSON_SCHEMA,
            }))
        for (chunk_row, prompt, request), result in zip(pending, _execute_pass(backend, [item[2] for item in pending])):
            key = (chunk_row["chunk_id"], role)
            local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
            parsed, error, parser_wrapper = _parse_result(result, local_duration)
            run_id = _record_run(
                connection, identity=identity, attempt_id=attempt_id, chunk_row=chunk_row, role=role,
                model_id=model[0], revision=model[1], prompt=prompt, config=config, backend_name=backend.__class__.__name__,
                result=result, parsed=parsed, status="parsed" if parsed else "failed", error=error, parser_wrapper=parser_wrapper,
            )
            if parsed:
                reports[key] = parsed
                run_ids[key] = run_id

    for chunk_row in chunks:
        chunk_id = chunk_row["chunk_id"]
        a_key, b_key = (chunk_id, "generator"), (chunk_id, "blind_reviewer")
        if a_key in reports and b_key in reports:
            conflicts.extend((chunk_id, conflict) for conflict in compare_reports(reports[a_key], reports[b_key], identity.source_sha256, identity.source_sha256))

    pending_adjudication: list[tuple[sqlite3.Row, str, dict[str, Any]]] = []
    for chunk_row in chunks:
        chunk_id = chunk_row["chunk_id"]
        a_key, b_key, c_key = (chunk_id, "generator"), (chunk_id, "blind_reviewer"), (chunk_id, "adjudicator")
        if c_key in reports or a_key not in reports or b_key not in reports:
            continue
        local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
        local_conflicts = [conflict for conflict_id, conflict in conflicts if conflict_id == chunk_id]
        prompt = prompt_for_adjudication(local_duration, reports[a_key], reports[b_key], local_conflicts, global_start=float(chunk_row["start_seconds"]), global_end=float(chunk_row["end_seconds"]))
        pending_adjudication.append((chunk_row, prompt, {
            "role": "adjudicator", "model_id": review_model[0], "revision": review_model[1], "video_path": path, "prompt": prompt,
            "fps": config.fps, "max_tokens": config.max_tokens, "temperature": config.temperature,
            "max_edge": config.model_input_max_edge,
            "thinking_mode": config.thinking_mode, "chunk_id": chunk_id, "chunk_index": chunk_row["chunk_index"],
            "start_seconds": chunk_row["start_seconds"], "end_seconds": chunk_row["end_seconds"],
            "source_sha256": identity.source_sha256, "segment_plan_sha256": config.segment_plan_sha256, "clip_id": identity.clip_id,
            "json_schema": REPORT_JSON_SCHEMA,
        }))
    for (chunk_row, prompt, request), result in zip(pending_adjudication, _execute_pass(backend, [item[2] for item in pending_adjudication])):
        chunk_id = chunk_row["chunk_id"]
        c_key = (chunk_id, "adjudicator")
        local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
        parsed, error, parser_wrapper = _parse_result(result, local_duration)
        run_id = _record_run(
            connection, identity=identity, attempt_id=attempt_id, chunk_row=chunk_row, role="adjudicator",
            model_id=review_model[0], revision=review_model[1], prompt=prompt, config=config, backend_name=backend.__class__.__name__,
            result=result, parsed=parsed, status="parsed" if parsed else "failed", error=error, parser_wrapper=parser_wrapper,
        )
        if parsed:
            reports[c_key] = parsed
            run_ids[c_key] = run_id

    all_complete = all((row["chunk_id"], role) in reports for row in chunks for role in ROLE_ORDER)
    final_status = "unverified"
    final_report = None
    if all_complete:
        sample_errors = _sample_receipt_errors(connection, identity=identity, chunks=chunks, run_ids=run_ids)
        conflicts.extend((chunk_id, Conflict("provenance", "sample_receipt", detail)) for chunk_id, detail in sample_errors)
        final_status = "unverified" if sample_errors else machine_status(
            {"temporal_segments": []}, {"temporal_segments": []}, [conflict for _, conflict in conflicts],
        )
        if final_status == "machine_reviewed" and not all((row["chunk_id"], "adjudicator") in reports for row in chunks):
            final_status = "unverified"
        final_report = _aggregate_reports([
            _shift_owned_report(reports[(row["chunk_id"], "adjudicator")], row, identity.duration_seconds)
            for row in chunks
        ])
        aggregate_errors = (
            validate_report(final_report, identity.duration_seconds, max_temporal_segments=None)
            if final_report
            else ["aggregate report is missing"]
        )
        if aggregate_errors:
            final_status = "unverified"
            conflicts.extend(
                (None, Conflict("provenance", "aggregate_contract", detail))
                for detail in aggregate_errors
            )
    _publish_report(connection, identity=identity, attempt_id=attempt_id, run_ids=run_ids, final_status=final_status, final_report=final_report, conflicts=conflicts)
    return final_status


def _resume_status(connection: sqlite3.Connection, identity: ClipIdentity, primary_model: tuple[str, str], review_model: tuple[str, str], fps: float, max_tokens: int = 4096, temperature: float = 0.0, thinking_mode: str = "disabled", segment_policy: str = "auto", chunk_seconds: float = DEFAULT_CHUNK_SECONDS, overlap_seconds: float = DEFAULT_OVERLAP_SECONDS, max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE, backend: Any | None = None) -> str | None:
    """Return only the current matching attempt's status, never all historical runs."""
    backend = backend or NativeVideoWorkerBackend()
    plan = build_chunk_plan(identity.duration_seconds, policy=segment_policy, chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds)
    entrypoint, version, python_version = _backend_provenance(backend)
    schema_sha = json_sha256({
        "contract": SCHEMA_VERSION,
        "json_schema": REPORT_JSON_SCHEMA,
        "decoder_policy": DECODER_POLICY,
        "model_input_max_edge": max_edge,
    })
    config = RuntimeConfig(float(fps), int(max_tokens), float(temperature), thinking_mode, entrypoint, version, python_version, segment_policy, float(chunk_seconds), float(overlap_seconds), chunk_plan_sha256(plan), primary_model[0], primary_model[1], review_model[0], review_model[1], hashlib.sha256(PROMPT_VERSION).hexdigest(), schema_sha, int(max_edge))
    attempt = _find_resume_attempt(connection, identity, config)
    if attempt is None:
        return None
    connection.row_factory = sqlite3.Row
    report = connection.execute(
        "SELECT final_status,review_policy_sha256 FROM native_video_reports WHERE clip_id=? AND attempt_id=? AND is_current=1",
        (identity.clip_id, attempt["attempt_id"]),
    ).fetchone()
    if report and attempt["status"] == "completed" and report["review_policy_sha256"] == review_policy_sha256():
        return str(report[0])
    return None


def run_directory(
    input_dir: str | Path,
    output_db: str | Path,
    *,
    backend: Any | None = None,
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    fps: float = DEFAULT_FPS,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    thinking_mode: str = "disabled",
    segment_policy: str = "auto",
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE,
    source_root_id: str | None = None,
    resume: bool = False,
    media_file: str | Path | None = None,
) -> list[tuple[str, str]]:
    root = Path(input_dir).expanduser().resolve()
    output = Path(output_db).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"input directory does not exist: {root}")
    if output.name != "semantic-index.sqlite" and output.suffix != ".sqlite":
        raise ValueError("output must be a SQLite database")
    if "semantic_databases" in output.parts:
        raise ValueError("native-video benchmark/pipeline output cannot be inside formal semantic_databases")
    if root in output.parents:
        raise ValueError("output must not be inside input directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    if media_file is not None:
        selected = Path(media_file).expanduser()
        if not selected.is_absolute():
            selected = root / selected
        selected = selected.resolve()
        if not selected.is_file() or selected.suffix.lower() not in VIDEO_SUFFIXES:
            raise ValueError(f"media file does not exist or is not a supported video: {selected}")
        try:
            selected.relative_to(root)
        except ValueError as exc:
            raise ValueError("media file must be inside the source root") from exc
        videos = [selected]
    else:
        videos = sorted(path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES)
    backend = backend or NativeVideoWorkerBackend()
    connection = sqlite3.connect(output, timeout=30)
    try:
        create_schema(connection)
        results = []
        logical_root_id = source_root_id or root.name
        for path in videos:
            duration = ffprobe(path)["duration_seconds"]
            identity = clip_identity(path, root, duration, logical_root_id)
            status = _resume_status(connection, identity, primary_model, review_model, fps, max_tokens, temperature, thinking_mode, segment_policy, chunk_seconds, overlap_seconds, max_edge, backend) if resume else None
            if status is None:
                status = process_clip(
                    connection, path=path, root=root, backend=backend, primary_model=primary_model, review_model=review_model,
                    fps=fps, max_tokens=max_tokens, temperature=temperature, thinking_mode=thinking_mode,
                    segment_policy=segment_policy, chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds,
                    max_edge=max_edge,
                    source_root_id=logical_root_id, resume=resume,
                )
            results.append((path.name, status))
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        return results
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--source-root-id", default=None, help="Stable logical root name/UUID; host path is stored only as a mapping")
    parser.add_argument("--primary-model", default="mlx-community/Qwen3.5-9B-MLX-4bit")
    parser.add_argument("--primary-revision", required=True)
    parser.add_argument("--review-model", default="mlx-community/gemma-4-12B-it-4bit")
    parser.add_argument("--review-revision", required=True)
    parser.add_argument("--fps", type=float, default=DEFAULT_FPS)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--thinking-mode", choices=("enabled", "disabled", "adaptive"), default="disabled")
    parser.add_argument("--segment-policy", choices=("full", "segmented", "auto"), default="auto")
    parser.add_argument("--chunk-seconds", type=float, default=DEFAULT_CHUNK_SECONDS)
    parser.add_argument("--overlap-seconds", type=float, default=DEFAULT_OVERLAP_SECONDS)
    parser.add_argument("--max-edge", type=int, default=DEFAULT_MODEL_INPUT_MAX_EDGE)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--media-file", default=None, help="Process only this file, as an absolute path or path relative to --input")
    args = parser.parse_args()
    results = run_directory(
        args.input, args.output, primary_model=(args.primary_model, args.primary_revision), review_model=(args.review_model, args.review_revision),
        fps=args.fps, max_tokens=args.max_tokens, temperature=args.temperature, thinking_mode=args.thinking_mode,
        segment_policy=args.segment_policy, chunk_seconds=args.chunk_seconds, overlap_seconds=args.overlap_seconds,
        max_edge=args.max_edge,
        source_root_id=args.source_root_id, resume=args.resume,
        media_file=args.media_file,
    )
    print(json.dumps({"results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
