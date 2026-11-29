"""Production control plane for the local Native Video pipeline.

Operational state lives in a project database. Accepted semantic databases are
opened read-only and are never used as a task queue.
"""

from __future__ import annotations

import argparse
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable
import uuid
import zipfile
from datetime import datetime, timezone

try:
    from scripts.native_video_contract import (
        CRITICAL_CLAIM_FIELDS,
        MODEL_OWNED_CLAIM_FIELDS,
    )
    from scripts.native_video_executables import resolve_media_executable
except ModuleNotFoundError:
    from native_video_contract import CRITICAL_CLAIM_FIELDS, MODEL_OWNED_CLAIM_FIELDS
    from native_video_executables import resolve_media_executable


PRODUCTION_SCHEMA_VERSION = "native-video-production-control-1"
PRODUCTION_SOFTWARE_VERSION = "native-video-windows-production-2"
PIPELINE_CONFIG_VERSION = "native-video-pipeline-config-1"
ACCEPTANCE_POLICY_VERSION = "native-video-production-acceptance-2"
VIDEO_SUFFIXES = {".mp4", ".mov", ".mxf", ".m4v"}
QUEUE_STATES = {"running", "paused", "cancelled"}
TERMINAL_JOB_STATES = {
    "accepted",
    "limited",
    "technical_failure",
    "cancelled",
    "invalidated",
}


PROJECT_SCHEMA_SQL = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    project_directory TEXT NOT NULL,
    media_root TEXT NOT NULL,
    output_root TEXT NOT NULL,
    cache_root TEXT NOT NULL,
    semantic_database TEXT NOT NULL,
    semantic_database_mode TEXT NOT NULL CHECK (
        semantic_database_mode IN ('readonly','working')
    ),
    target_language TEXT NOT NULL,
    detail_profile TEXT NOT NULL,
    gpu_device TEXT NOT NULL,
    pipeline_config_json TEXT NOT NULL,
    pipeline_config_sha256 TEXT NOT NULL,
    acceptance_policy_json TEXT NOT NULL,
    acceptance_policy_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_files (
    media_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    sha256 TEXT,
    duration REAL,
    fps REAL,
    width INTEGER,
    height INTEGER,
    codec TEXT,
    decode_status TEXT NOT NULL,
    identity_status TEXT NOT NULL,
    duplicate_of_media_id TEXT,
    estimated_cache_bytes INTEGER,
    preflight_json TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id,relative_path),
    FOREIGN KEY(project_id) REFERENCES projects(project_id),
    FOREIGN KEY(duplicate_of_media_id) REFERENCES media_files(media_id)
);
CREATE TABLE IF NOT EXISTS processing_jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    media_id TEXT NOT NULL,
    job_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    resume_mode TEXT NOT NULL,
    requested_role TEXT,
    command_json TEXT NOT NULL,
    last_error_json TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id),
    FOREIGN KEY(media_id) REFERENCES media_files(media_id)
);
CREATE TABLE IF NOT EXISTS job_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    stage TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES processing_jobs(job_id)
);
CREATE TABLE IF NOT EXISTS queue_control (
    project_id TEXT PRIMARY KEY,
    desired_state TEXT NOT NULL CHECK (
        desired_state IN ('running','paused','cancelled')
    ),
    updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);
CREATE TABLE IF NOT EXISTS human_reviews (
    review_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    previous_json TEXT NOT NULL,
    new_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    software_version TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);
CREATE TABLE IF NOT EXISTS acceptance_checks (
    check_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    semantic_database_sha256 TEXT NOT NULL,
    acceptance_policy_sha256 TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    passed INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id)
);
CREATE TABLE IF NOT EXISTS export_packages (
    package_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    delivery_version INTEGER NOT NULL,
    output_directory TEXT NOT NULL,
    archive_path TEXT NOT NULL,
    package_sha256 TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    acceptance_check_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(project_id,delivery_version),
    FOREIGN KEY(project_id) REFERENCES projects(project_id),
    FOREIGN KEY(acceptance_check_id) REFERENCES acceptance_checks(check_id)
);
CREATE INDEX IF NOT EXISTS processing_jobs_project_status
ON processing_jobs(project_id,status,created_at);
CREATE INDEX IF NOT EXISTS job_events_job_created
ON job_events(job_id,created_at);
CREATE INDEX IF NOT EXISTS human_reviews_target
ON human_reviews(project_id,target_type,target_id,reviewed_at);
"""


class ClosingConnection(sqlite3.Connection):
    """SQLite connection whose context manager also releases the file handle."""

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def json_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_write_json(path: str | Path, value: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(target)


def default_acceptance_policy() -> dict[str, Any]:
    return {
        "version": ACCEPTANCE_POLICY_VERSION,
        "minimum_time_coverage_ratio": 0.95,
        "minimum_stable_facts_per_minute": 1.0,
        "maximum_technical_failures": 0,
        "maximum_empty_segments": 0,
        "maximum_empty_model_runs": 0,
        "maximum_timestamp_errors": 0,
        "maximum_duplicate_segments": 0,
        "maximum_missing_role_chunks": 0,
        "maximum_incomplete_attempts": 0,
        "maximum_automatic_verified": 0,
        "require_source_sha256": True,
        "require_preflight_inventory": True,
        "maximum_media_sha_mismatches": 0,
        "comparable_claim_agreement_ratio_advisory_minimum": 0.5,
    }


def initialize_project_database(connection: sqlite3.Connection) -> None:
    connection.executescript(PROJECT_SCHEMA_SQL)
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(projects)")
    }
    if "semantic_database_mode" not in columns:
        connection.execute(
            """
            ALTER TABLE projects
            ADD COLUMN semantic_database_mode TEXT NOT NULL DEFAULT 'working'
            """
        )
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(migration_id,applied_at)
        VALUES(?,?)
        """,
        (PRODUCTION_SCHEMA_VERSION, utc_now()),
    )
    connection.commit()


def connect_project(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(Path(path), factory=ClosingConnection)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    initialize_project_database(connection)
    return connection


def connect_project_readonly(path: str | Path) -> sqlite3.Connection:
    """Open a changing project database without taking a schema write lock."""
    resolved = Path(path).expanduser().resolve(strict=True)
    connection = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro",
        uri=True,
        timeout=2.0,
        factory=ClosingConnection,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=2000")
    return connection


def open_immutable_database(path: str | Path) -> sqlite3.Connection:
    resolved = Path(path).expanduser().resolve(strict=True)
    connection = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro&immutable=1",
        uri=True,
        factory=ClosingConnection,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _runtime_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def create_project(
    project_directory: str | Path,
    *,
    name: str,
    media_root: str | Path,
    semantic_database: str | Path,
    output_root: str | Path | None = None,
    cache_root: str | Path | None = None,
    target_language: str = "zh-CN",
    detail_profile: str = "balanced",
    gpu_device: str = "cuda:0",
    runtime_manifest_path: str | Path | None = None,
    acceptance_policy: dict[str, Any] | None = None,
    semantic_database_mode: str = "auto",
) -> dict[str, Any]:
    project_dir = Path(project_directory).expanduser().resolve()
    media = Path(media_root).expanduser().resolve(strict=True)
    semantic = Path(semantic_database).expanduser().resolve()
    output = (
        Path(output_root).expanduser().resolve()
        if output_root
        else project_dir / "deliveries"
    )
    cache = (
        Path(cache_root).expanduser().resolve()
        if cache_root
        else project_dir / "cache"
    )
    manifest_path = (
        Path(runtime_manifest_path).expanduser().resolve(strict=True)
        if runtime_manifest_path
        else Path(__file__).resolve().parents[1] / "config" / "windows_runtime.json"
    )
    if detail_profile not in {"fast", "balanced", "high"}:
        raise ValueError("detail_profile must be fast, balanced or high")
    if semantic_database_mode not in {"auto", "readonly", "working"}:
        raise ValueError(
            "semantic_database_mode must be auto, readonly or working"
        )
    effective_database_mode = (
        "readonly"
        if semantic_database_mode == "auto" and semantic.exists()
        else "working"
        if semantic_database_mode == "auto"
        else semantic_database_mode
    )
    if project_dir.exists() and any(project_dir.iterdir()):
        raise FileExistsError(f"project directory is not empty: {project_dir}")
    project_dir.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    (project_dir / "logs").mkdir(exist_ok=True)

    runtime = _runtime_manifest(manifest_path)
    pipeline_config = {
        "version": PIPELINE_CONFIG_VERSION,
        "detail_profile": detail_profile,
        "target_language": target_language,
        "gpu_device": gpu_device,
        "runtime_manifest": runtime,
        "runtime_manifest_sha256": sha256_file(manifest_path),
        "production_software_version": PRODUCTION_SOFTWARE_VERSION,
    }
    policy = acceptance_policy or default_acceptance_policy()
    project_id = str(uuid.uuid4())
    created = utc_now()
    payload = {
        "project_id": project_id,
        "name": name,
        "project_directory": str(project_dir),
        "project_database": str(project_dir / "project.sqlite"),
        "media_root": str(media),
        "output_root": str(output),
        "cache_root": str(cache),
        "semantic_database": str(semantic),
        "semantic_database_mode": effective_database_mode,
        "target_language": target_language,
        "detail_profile": detail_profile,
        "gpu_device": gpu_device,
        "pipeline_config": pipeline_config,
        "pipeline_config_sha256": json_sha256(pipeline_config),
        "acceptance_policy": policy,
        "acceptance_policy_sha256": json_sha256(policy),
        "created_at": created,
    }
    database = project_dir / "project.sqlite"
    with connect_project(database) as connection:
        connection.execute(
            """
            INSERT INTO projects(
                project_id,name,project_directory,media_root,output_root,
                cache_root,semantic_database,semantic_database_mode,
                target_language,detail_profile,
                gpu_device,pipeline_config_json,pipeline_config_sha256,
                acceptance_policy_json,acceptance_policy_sha256,status,
                created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                project_id,
                name,
                str(project_dir),
                str(media),
                str(output),
                str(cache),
                str(semantic),
                effective_database_mode,
                target_language,
                detail_profile,
                gpu_device,
                canonical_json(pipeline_config),
                payload["pipeline_config_sha256"],
                canonical_json(policy),
                payload["acceptance_policy_sha256"],
                "configured",
                created,
                created,
            ),
        )
        connection.execute(
            """
            INSERT INTO queue_control(project_id,desired_state,updated_at)
            VALUES(?,?,?)
            """,
            (project_id, "paused", created),
        )
    atomic_write_json(project_dir / "project.json", payload)
    return payload


def load_project(connection: sqlite3.Connection) -> sqlite3.Row:
    rows = connection.execute("SELECT * FROM projects").fetchall()
    if len(rows) != 1:
        raise RuntimeError(
            f"project database must contain exactly one project, found {len(rows)}"
        )
    return rows[0]


def _source_fingerprint(path: Path) -> tuple[int, int]:
    stat_result = path.stat()
    return int(stat_result.st_size), int(stat_result.st_mtime_ns)


def _parse_fraction(value: str | None) -> float:
    if not value or value in {"0/0", "N/A"}:
        return 0.0
    if "/" not in value:
        return float(value)
    numerator, denominator = value.split("/", 1)
    denominator_value = float(denominator)
    return float(numerator) / denominator_value if denominator_value else 0.0


def _run_checked(
    argv: list[str],
    *,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        shell=False,
    )


def media_specification_from_probe(
    probe: dict[str, Any],
    *,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the capture-facing fields that are useful in the workbench."""
    safe_fallback = fallback or {}
    streams = probe.get("streams")
    stream_rows = streams if isinstance(streams, list) else []
    video = next(
        (
            row
            for row in stream_rows
            if isinstance(row, dict) and row.get("codec_type") == "video"
        ),
        next((row for row in stream_rows if isinstance(row, dict)), {}),
    )
    audio = next(
        (
            row
            for row in stream_rows
            if isinstance(row, dict) and row.get("codec_type") == "audio"
        ),
        {},
    )
    format_value = (
        probe.get("format")
        if isinstance(probe.get("format"), dict)
        else {}
    )
    tag_sources = [
        value
        for value in (
            format_value.get("tags"),
            video.get("tags"),
        )
        if isinstance(value, dict)
    ]
    normalized_tags = {
        str(key).casefold(): value
        for source in tag_sources
        for key, value in source.items()
    }

    def tag(*names: str) -> str | None:
        for name in names:
            value = normalized_tags.get(name.casefold())
            if value is not None and value != "":
                return str(value)
        return None

    def number(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def integer(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    duration = number(
        format_value.get("duration")
        or video.get("duration")
        or safe_fallback.get("duration")
    )
    fps = _parse_fraction(
        str(
            video.get("avg_frame_rate")
            or video.get("r_frame_rate")
            or safe_fallback.get("fps")
            or "0"
        )
    )
    camera_make = tag(
        "com.apple.quicktime.make",
        "make",
        "camera_make",
    )
    camera_model = tag(
        "com.apple.quicktime.model",
        "model",
        "camera_model",
    )
    encoder = tag(
        "encoder",
        "com.apple.quicktime.software",
        "software",
    )
    camera_parts = [
        value
        for value in (camera_make, camera_model)
        if value
    ]
    camera_label = " ".join(dict.fromkeys(camera_parts)) or encoder
    rotation = tag("rotate")
    if rotation is None:
        side_data = video.get("side_data_list")
        if isinstance(side_data, list):
            rotation_value = next(
                (
                    item.get("rotation")
                    for item in side_data
                    if isinstance(item, dict) and item.get("rotation") is not None
                ),
                None,
            )
            rotation = (
                str(rotation_value)
                if rotation_value is not None
                else None
            )
    return {
        "camera_label": camera_label,
        "camera_make": camera_make,
        "camera_model": camera_model,
        "encoder": encoder,
        "recorded_at": tag("creation_time", "date"),
        "duration": duration,
        "fps": fps or number(safe_fallback.get("fps")),
        "width": integer(video.get("width") or safe_fallback.get("width")),
        "height": integer(video.get("height") or safe_fallback.get("height")),
        "codec": str(
            video.get("codec_name")
            or safe_fallback.get("codec")
            or "unknown"
        ),
        "codec_long_name": video.get("codec_long_name"),
        "profile": video.get("profile"),
        "pixel_format": video.get("pix_fmt"),
        "bit_rate": integer(
            video.get("bit_rate")
            or format_value.get("bit_rate")
        ),
        "container": (
            format_value.get("format_long_name")
            or format_value.get("format_name")
        ),
        "color_space": video.get("color_space"),
        "color_transfer": video.get("color_transfer"),
        "color_primaries": video.get("color_primaries"),
        "color_range": video.get("color_range"),
        "rotation": rotation,
        "audio_codec": audio.get("codec_name"),
        "audio_channels": integer(audio.get("channels")),
        "audio_sample_rate": integer(audio.get("sample_rate")),
    }


def inspect_media_specs(
    path: str | Path,
    *,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Read media specifications without hashing, decoding or copying media."""
    source = Path(path).expanduser().resolve(strict=True)
    before = _source_fingerprint(source)
    completed = _run_checked(
        [
            resolve_media_executable("ffprobe"),
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(source),
        ],
        timeout=timeout_seconds,
    )
    if completed.returncode:
        raise RuntimeError(
            completed.stderr.strip()
            or f"ffprobe failed with return code {completed.returncode}"
        )
    probe = json.loads(completed.stdout)
    specification = media_specification_from_probe(probe)
    if (
        float(specification["duration"] or 0) <= 0
        or int(specification["width"] or 0) <= 0
        or int(specification["height"] or 0) <= 0
        or float(specification["fps"] or 0) <= 0
    ):
        raise RuntimeError("ffprobe returned unusable media specifications")
    after = _source_fingerprint(source)
    if before != after:
        raise RuntimeError("source changed while reading specifications")
    return {
        "file_name": source.name,
        "file_size": before[0],
        **specification,
    }


def probe_media(
    path: str | Path,
    *,
    full_decode: bool = False,
    sample_fps: float = 2.0,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    source = Path(path).expanduser().resolve(strict=True)
    before = _source_fingerprint(source)
    ffprobe_argv = [
        resolve_media_executable("ffprobe"),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(source),
    ]
    probe_result = _run_checked(ffprobe_argv, timeout=timeout_seconds)
    if probe_result.returncode:
        raise RuntimeError(
            probe_result.stderr.strip()
            or f"ffprobe failed with return code {probe_result.returncode}"
        )
    probe = json.loads(probe_result.stdout)
    streams = probe.get("streams")
    if not isinstance(streams, list) or not streams:
        raise RuntimeError("ffprobe did not return video stream 0:v:0")
    stream = streams[0]
    format_value = probe.get("format") if isinstance(probe.get("format"), dict) else {}
    duration = float(format_value.get("duration") or stream.get("duration") or 0.0)
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    fps = _parse_fraction(
        str(stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0")
    )
    if duration <= 0 or width <= 0 or height <= 0 or fps <= 0:
        raise RuntimeError("ffprobe returned unusable duration, dimensions or fps")

    smoke_times = sorted(
        {
            0.0,
            round(max(0.0, duration / 2.0), 6),
            round(max(0.0, duration - min(0.25, duration / 2.0)), 6),
        }
    )
    smoke_results: list[dict[str, Any]] = []
    for sample_time in smoke_times:
        argv = [
            resolve_media_executable("ffmpeg"),
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{sample_time:.6f}",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ]
        completed = _run_checked(argv, timeout=timeout_seconds)
        smoke_results.append(
            {
                "time_seconds": sample_time,
                "returncode": completed.returncode,
                "stderr_tail": completed.stderr[-4000:],
            }
        )
        if completed.returncode:
            raise RuntimeError(
                f"decode smoke failed at {sample_time:.3f}s: "
                f"{completed.stderr[-2000:]}"
            )

    full_decode_result: dict[str, Any] | None = None
    if full_decode:
        argv = [
            resolve_media_executable("ffmpeg"),
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-f",
            "null",
            "-",
        ]
        completed = _run_checked(
            argv,
            timeout=max(timeout_seconds, duration * 4.0 + 60.0),
        )
        full_decode_result = {
            "returncode": completed.returncode,
            "stderr_tail": completed.stderr[-8000:],
        }
        if completed.returncode:
            raise RuntimeError(
                f"full decode failed: {completed.stderr[-4000:]}"
            )

    source_sha = sha256_file(source)
    after = _source_fingerprint(source)
    if before != after:
        raise RuntimeError("source changed during preflight")
    return {
        "file_size": before[0],
        "sha256": source_sha,
        "duration": duration,
        "fps": fps,
        "width": width,
        "height": height,
        "codec": str(stream.get("codec_name") or "unknown"),
        "decode_status": "ok",
        "smoke_decode": smoke_results,
        "full_decode": full_decode_result,
        "ffprobe": probe,
        "specification": media_specification_from_probe(
            probe,
            fallback={
                "duration": duration,
                "fps": fps,
                "width": width,
                "height": height,
                "codec": str(stream.get("codec_name") or "unknown"),
            },
        ),
        "estimated_cache_bytes": round(
            duration * sample_fps * width * height * 3
        ),
    }


def discover_media(root: str | Path) -> list[Path]:
    media_root = Path(root).expanduser().resolve(strict=True)
    return sorted(
        (
            path
            for path in media_root.rglob("*")
            if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES
        ),
        key=lambda item: item.relative_to(media_root).as_posix().casefold(),
    )


def _normalize_relative_path_selection(
    values: Iterable[str] | None,
    *,
    field_name: str,
) -> set[str] | None:
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be an iterable of relative paths")
    normalized: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError(f"{field_name} must contain only strings")
        raw = value.strip()
        candidate = Path(raw)
        if (
            not raw
            or candidate.anchor
            or candidate.drive
            or ".." in candidate.parts
            or candidate.as_posix() == "."
        ):
            raise ValueError(
                f"{field_name} must contain only safe relative paths"
            )
        normalized.add(candidate.as_posix())
    return normalized


def preflight_project(
    project_database: str | Path,
    *,
    full_decode: bool = False,
    max_videos: int | None = None,
    selected_relative_paths: Iterable[str] | None = None,
    probe: Callable[..., dict[str, Any]] = probe_media,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    database = Path(project_database).expanduser().resolve(strict=True)
    with connect_project(database) as connection:
        project = load_project(connection)
        media_root = Path(project["media_root"])
        selected = _normalize_relative_path_selection(
            selected_relative_paths,
            field_name="selected_relative_paths",
        )
        paths = discover_media(media_root)
        if selected is not None:
            paths = [
                path
                for path in paths
                if path.relative_to(media_root).as_posix() in selected
            ]
        if max_videos is not None:
            if max_videos <= 0:
                raise ValueError("max_videos must be positive")
            paths = paths[:max_videos]
        total_paths = len(paths)
        if progress_callback:
            progress_callback(
                {
                    "phase": "inventory",
                    "completed": 0,
                    "total": total_paths,
                    "progress": 0.0,
                    "current_relative_path": None,
                }
            )

        existing_rows = {
            row["relative_path"]: row
            for row in connection.execute(
                "SELECT * FROM media_files WHERE project_id=?",
                (project["project_id"],),
            )
        }
        seen_sha: dict[str, str] = {}
        results: list[dict[str, Any]] = []
        for index, path in enumerate(paths):
            relative = path.relative_to(media_root).as_posix()
            if progress_callback:
                progress_callback(
                    {
                        "phase": "probing",
                        "completed": index,
                        "total": total_paths,
                        "progress": index / total_paths if total_paths else 0.0,
                        "current_relative_path": relative,
                    }
                )
            now = utc_now()
            old = existing_rows.get(relative)
            try:
                metadata = probe(path, full_decode=full_decode)
                source_sha = str(metadata["sha256"])
                duplicate_of = seen_sha.get(source_sha)
                media_id = (
                    str(old["media_id"])
                    if old is not None
                    else hashlib.sha256(
                        f"{project['project_id']}\0{relative}".encode("utf-8")
                    ).hexdigest()
                )
                if duplicate_of is None:
                    duplicate_row = connection.execute(
                        """
                        SELECT media_id
                        FROM media_files
                        WHERE project_id=? AND sha256=? AND relative_path!=?
                        ORDER BY relative_path
                        LIMIT 1
                        """,
                        (project["project_id"], source_sha, relative),
                    ).fetchone()
                    duplicate_of = (
                        str(duplicate_row["media_id"]) if duplicate_row else None
                    )
                if duplicate_of is None:
                    seen_sha[source_sha] = media_id
                identity_status = (
                    "changed"
                    if old is not None
                    and old["sha256"]
                    and old["sha256"] != source_sha
                    else "current"
                )
                preflight_payload = {
                    **metadata,
                    "relative_path": relative,
                    "duplicate": duplicate_of is not None,
                    "identity_status": identity_status,
                    "preflight_at": now,
                }
                connection.execute(
                    """
                    INSERT INTO media_files(
                        media_id,project_id,relative_path,file_name,file_size,
                        sha256,duration,fps,width,height,codec,decode_status,
                        identity_status,duplicate_of_media_id,
                        estimated_cache_bytes,preflight_json,
                        discovered_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(project_id,relative_path) DO UPDATE SET
                        file_name=excluded.file_name,
                        file_size=excluded.file_size,
                        sha256=excluded.sha256,
                        duration=excluded.duration,
                        fps=excluded.fps,
                        width=excluded.width,
                        height=excluded.height,
                        codec=excluded.codec,
                        decode_status=excluded.decode_status,
                        identity_status=excluded.identity_status,
                        duplicate_of_media_id=excluded.duplicate_of_media_id,
                        estimated_cache_bytes=excluded.estimated_cache_bytes,
                        preflight_json=excluded.preflight_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        media_id,
                        project["project_id"],
                        relative,
                        path.name,
                        int(metadata["file_size"]),
                        source_sha,
                        float(metadata["duration"]),
                        float(metadata["fps"]),
                        int(metadata["width"]),
                        int(metadata["height"]),
                        str(metadata["codec"]),
                        "ok",
                        identity_status,
                        duplicate_of,
                        int(metadata["estimated_cache_bytes"]),
                        canonical_json(preflight_payload),
                        now,
                        now,
                    ),
                )
                if identity_status == "changed":
                    connection.execute(
                        """
                        UPDATE processing_jobs
                        SET status='invalidated',stage='source_changed',
                            completed_at=?,updated_at=?,
                            last_error_json=?
                        WHERE media_id=? AND status NOT IN (
                            'cancelled','invalidated'
                        )
                        """,
                        (
                            now,
                            now,
                            canonical_json(
                                {
                                    "code": "SOURCE_SHA_CHANGED",
                                    "previous_sha256": old["sha256"],
                                    "current_sha256": source_sha,
                                }
                            ),
                            media_id,
                        ),
                    )
                results.append(
                    {
                        "relative_path": relative,
                        "status": "ok",
                        "sha256": source_sha,
                        "duplicate": duplicate_of is not None,
                        "identity_status": identity_status,
                    }
                )
            except Exception as exc:
                media_id = (
                    str(old["media_id"])
                    if old is not None
                    else hashlib.sha256(
                        f"{project['project_id']}\0{relative}".encode("utf-8")
                    ).hexdigest()
                )
                error_payload = {
                    "relative_path": relative,
                    "decode_status": "failed",
                    "error": str(exc),
                    "preflight_at": now,
                }
                connection.execute(
                    """
                    INSERT INTO media_files(
                        media_id,project_id,relative_path,file_name,file_size,
                        sha256,duration,fps,width,height,codec,decode_status,
                        identity_status,duplicate_of_media_id,
                        estimated_cache_bytes,preflight_json,
                        discovered_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(project_id,relative_path) DO UPDATE SET
                        file_size=excluded.file_size,
                        decode_status=excluded.decode_status,
                        identity_status=excluded.identity_status,
                        preflight_json=excluded.preflight_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        media_id,
                        project["project_id"],
                        relative,
                        path.name,
                        path.stat().st_size if path.exists() else 0,
                        old["sha256"] if old is not None else None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        "failed",
                        "unusable",
                        None,
                        None,
                        canonical_json(error_payload),
                        now,
                        now,
                    ),
                )
                results.append(
                    {
                        "relative_path": relative,
                        "status": "failed",
                        "error": str(exc),
                    }
                )
            if progress_callback:
                completed = index + 1
                progress_callback(
                    {
                        "phase": "probing",
                        "completed": completed,
                        "total": total_paths,
                        "progress": (
                            completed / total_paths if total_paths else 1.0
                        ),
                        "current_relative_path": relative,
                    }
                )

        selected_relatives = {
            path.relative_to(media_root).as_posix() for path in paths
        }
        if progress_callback:
            progress_callback(
                {
                    "phase": "finalizing",
                    "completed": total_paths,
                    "total": total_paths,
                    "progress": 1.0,
                    "current_relative_path": None,
                }
            )
        if selected is None and max_videos is None:
            for relative, row in existing_rows.items():
                if relative not in selected_relatives:
                    connection.execute(
                        """
                        UPDATE media_files
                        SET decode_status='missing',identity_status='missing',
                            updated_at=?
                        WHERE media_id=?
                        """,
                        (utc_now(), row["media_id"]),
                    )
        connection.execute(
            "UPDATE projects SET status='preflighted',updated_at=? WHERE project_id=?",
            (utc_now(), project["project_id"]),
        )
        connection.commit()
        all_rows = connection.execute(
            "SELECT * FROM media_files WHERE project_id=?",
            (project["project_id"],),
        ).fetchall()
        summary = {
            "project_id": project["project_id"],
            "scanned_count": len(results),
            "inventory_count": len(all_rows),
            "decode_ok_count": sum(row["decode_status"] == "ok" for row in all_rows),
            "decode_failed_count": sum(
                row["decode_status"] in {"failed", "missing"} for row in all_rows
            ),
            "duplicate_count": sum(
                row["duplicate_of_media_id"] is not None for row in all_rows
            ),
            "sha_ready_count": sum(bool(row["sha256"]) for row in all_rows),
            "total_duration_seconds": sum(
                float(row["duration"] or 0.0) for row in all_rows
            ),
            "estimated_cache_bytes": sum(
                int(row["estimated_cache_bytes"] or 0) for row in all_rows
            ),
            "results": results,
            "generated_at": utc_now(),
        }
        atomic_write_json(
            Path(project["project_directory"]) / "preflight-summary.json",
            summary,
        )
        return summary


def _pipeline_command(project: sqlite3.Row, media: sqlite3.Row) -> list[str]:
    root = Path(__file__).resolve().parents[1]
    python = root / ".venv" / "python.exe"
    if not python.exists():
        python = Path(sys.executable)
    config = json.loads(project["pipeline_config_json"])
    runtime = config["runtime_manifest"]
    max_edge = int(runtime["detail_max_edges"][project["detail_profile"]])
    return [
        str(python),
        str(root / "scripts" / "native_video_pipeline.py"),
        "--backend",
        "cuda",
        "--input",
        project["media_root"],
        "--output",
        project["semantic_database"],
        "--media-file",
        media["relative_path"],
        "--primary-model",
        runtime["primary_model"]["id"],
        "--primary-revision",
        runtime["primary_model"]["revision"],
        "--review-model",
        runtime["review_model"]["id"],
        "--review-revision",
        runtime["review_model"]["revision"],
        "--fps",
        str(runtime["fps"]),
        "--chunk-seconds",
        str(runtime["chunk_seconds"]),
        "--overlap-seconds",
        str(runtime["overlap_seconds"]),
        "--max-edge",
        str(max_edge),
        "--max-tokens",
        str(runtime["max_tokens"]),
        "--temperature",
        "0",
        "--thinking-mode",
        "disabled",
        "--max-cohort-videos",
        "1",
        "--max-cohort-cache-bytes",
        str(runtime.get("max_cohort_cache_bytes", 8589934592)),
        "--resume",
    ]


def _record_event(
    connection: sqlite3.Connection,
    job_id: str,
    event_type: str,
    stage: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO job_events(
            job_id,event_type,stage,message,payload_json,created_at
        ) VALUES(?,?,?,?,?,?)
        """,
        (
            job_id,
            event_type,
            stage,
            message,
            canonical_json(payload or {}),
            utc_now(),
        ),
    )


def enqueue_processing_jobs(
    project_database: str | Path,
    *,
    relative_paths: Iterable[str] | None = None,
    max_attempts: int = 2,
    resume_mode: str = "missing_only",
) -> list[str]:
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    if resume_mode not in {"missing_only", "new_attempt"}:
        raise ValueError("resume_mode must be missing_only or new_attempt")
    selected = _normalize_relative_path_selection(
        relative_paths,
        field_name="relative_paths",
    )
    with connect_project(project_database) as connection:
        project = load_project(connection)
        if project["semantic_database_mode"] != "working":
            raise RuntimeError(
                "processing queue is disabled because the semantic database "
                "is mounted read-only"
            )
        rows = connection.execute(
            """
            SELECT * FROM media_files
            WHERE project_id=? AND decode_status='ok'
              AND identity_status='current'
            ORDER BY relative_path
            """,
            (project["project_id"],),
        ).fetchall()
        jobs: list[str] = []
        for media in rows:
            if selected is not None and media["relative_path"] not in selected:
                continue
            active = connection.execute(
                """
                SELECT job_id
                FROM processing_jobs
                WHERE media_id=? AND status NOT IN (
                    'accepted','limited','technical_failure',
                    'cancelled','invalidated'
                )
                LIMIT 1
                """,
                (media["media_id"],),
            ).fetchone()
            if active:
                continue
            job_id = str(uuid.uuid4())
            command = _pipeline_command(project, media)
            if resume_mode == "new_attempt":
                command = [value for value in command if value != "--resume"]
            now = utc_now()
            connection.execute(
                """
                INSERT INTO processing_jobs(
                    job_id,project_id,media_id,job_kind,status,stage,
                    attempt_count,max_attempts,resume_mode,requested_role,
                    command_json,last_error_json,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id,
                    project["project_id"],
                    media["media_id"],
                    "semantic_recognition",
                    "pending",
                    "queued",
                    0,
                    max_attempts,
                    resume_mode,
                    None,
                    canonical_json(command),
                    None,
                    now,
                    now,
                ),
            )
            _record_event(
                connection,
                job_id,
                "queued",
                "queued",
                f"{media['relative_path']} queued",
                {"resume_mode": resume_mode},
            )
            jobs.append(job_id)
        connection.execute(
            "UPDATE projects SET status='queued',updated_at=? WHERE project_id=?",
            (utc_now(), project["project_id"]),
        )
        connection.commit()
        return jobs


def set_queue_state(project_database: str | Path, state: str) -> None:
    if state not in QUEUE_STATES:
        raise ValueError(f"invalid queue state: {state}")
    with connect_project(project_database) as connection:
        project = load_project(connection)
        connection.execute(
            """
            INSERT INTO queue_control(project_id,desired_state,updated_at)
            VALUES(?,?,?)
            ON CONFLICT(project_id) DO UPDATE SET
                desired_state=excluded.desired_state,
                updated_at=excluded.updated_at
            """,
            (project["project_id"], state, utc_now()),
        )
        if state == "cancelled":
            connection.execute(
                """
                UPDATE processing_jobs
                SET status='cancelled',stage='cancelled',
                    completed_at=?,updated_at=?
                WHERE project_id=? AND status IN ('pending','retry_wait')
                """,
                (utc_now(), utc_now(), project["project_id"]),
            )
        connection.commit()


def retry_job(
    project_database: str | Path,
    job_id: str,
    *,
    resume_mode: str = "missing_only",
) -> None:
    if resume_mode not in {"missing_only", "new_attempt"}:
        raise ValueError("invalid resume_mode")
    with connect_project(project_database) as connection:
        row = connection.execute(
            "SELECT * FROM processing_jobs WHERE job_id=?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise KeyError(job_id)
        if row["status"] not in TERMINAL_JOB_STATES:
            raise RuntimeError("only terminal jobs can be retried")
        project = load_project(connection)
        media = connection.execute(
            "SELECT * FROM media_files WHERE media_id=?",
            (row["media_id"],),
        ).fetchone()
        if media["decode_status"] != "ok" or media["identity_status"] != "current":
            raise RuntimeError("media is not currently eligible for retry")
        command = _pipeline_command(project, media)
        if resume_mode == "new_attempt":
            command = [value for value in command if value != "--resume"]
        connection.execute(
            """
            UPDATE processing_jobs
            SET status='pending',stage='queued',attempt_count=0,
                resume_mode=?,command_json=?,last_error_json=NULL,
                started_at=NULL,completed_at=NULL,updated_at=?
            WHERE job_id=?
            """,
            (resume_mode, canonical_json(command), utc_now(), job_id),
        )
        _record_event(
            connection,
            job_id,
            "retry_requested",
            "queued",
            "manual retry requested",
            {"resume_mode": resume_mode},
        )
        connection.commit()


def recover_interrupted_jobs(connection: sqlite3.Connection, project_id: str) -> int:
    rows = connection.execute(
        """
        SELECT job_id FROM processing_jobs
        WHERE project_id=? AND status='running'
        """,
        (project_id,),
    ).fetchall()
    for row in rows:
        connection.execute(
            """
            UPDATE processing_jobs
            SET status='pending',stage='recovered',updated_at=?
            WHERE job_id=?
            """,
            (utc_now(), row["job_id"]),
        )
        _record_event(
            connection,
            row["job_id"],
            "recovered",
            "recovered",
            "interrupted job returned to the pending queue",
        )
    connection.commit()
    return len(rows)


def _drain_stream(stream: Any, path: Path, tail: deque[str]) -> None:
    with path.open("a", encoding="utf-8", errors="replace") as log:
        for line in iter(stream.readline, ""):
            log.write(line)
            log.flush()
            tail.append(line)


def _run_job_process(
    command: list[str],
    *,
    project_database: Path,
    project_id: str,
    log_directory: Path,
    job_id: str,
) -> tuple[int, str, str, bool]:
    log_directory.mkdir(parents=True, exist_ok=True)
    stdout_path = log_directory / f"{job_id}.stdout.log"
    stderr_path = log_directory / f"{job_id}.stderr.log"
    stdout_tail: deque[str] = deque(maxlen=100)
    stderr_tail: deque[str] = deque(maxlen=200)
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP
            if os.name == "nt"
            else 0
        ),
    )
    assert process.stdout is not None
    assert process.stderr is not None
    stdout_thread = threading.Thread(
        target=_drain_stream,
        args=(process.stdout, stdout_path, stdout_tail),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_drain_stream,
        args=(process.stderr, stderr_path, stderr_tail),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    cancelled = False
    while process.poll() is None:
        time.sleep(0.5)
        with connect_project(project_database) as connection:
            state = connection.execute(
                "SELECT desired_state FROM queue_control WHERE project_id=?",
                (project_id,),
            ).fetchone()
        if state and state["desired_state"] == "cancelled":
            cancelled = True
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
            break
    returncode = process.wait()
    stdout_thread.join(timeout=5)
    stderr_thread.join(timeout=5)
    return returncode, "".join(stdout_tail), "".join(stderr_tail), cancelled


def _status_after_success(
    semantic_database: str | Path,
    relative_path: str,
) -> tuple[str, str]:
    database = Path(semantic_database)
    if not database.exists():
        return "technical_failure", "semantic_database_missing"
    with open_immutable_database(database) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "native_video_editing_indexes" in tables:
            row = connection.execute(
                """
                SELECT i.editing_status,i.semantic_status
                FROM native_video_editing_indexes i
                JOIN native_video_attempts a ON a.attempt_id=i.attempt_id
                WHERE i.is_current=1 AND a.relative_path=?
                LIMIT 1
                """,
                (relative_path,),
            ).fetchone()
            if row:
                if row["editing_status"] == "technical_failure":
                    return "technical_failure", row["semantic_status"]
                if row["editing_status"] == "index_limited":
                    return "limited", row["semantic_status"]
                return "accepted", row["semantic_status"]
        row = connection.execute(
            """
            SELECT final_status
            FROM native_video_reports
            WHERE is_current=1 AND relative_path=?
            LIMIT 1
            """,
            (relative_path,),
        ).fetchone()
        if row is None:
            return "technical_failure", "current_report_missing"
        if row["final_status"] in {"unverified", "rejected_machine_conflict"}:
            return "limited", row["final_status"]
        return "accepted", row["final_status"]


def run_queue(
    project_database: str | Path,
    *,
    executor: Callable[
        [list[str], Path, str, Path, str],
        tuple[int, str, str, bool],
    ]
    | None = None,
) -> dict[str, Any]:
    database = Path(project_database).expanduser().resolve(strict=True)
    execute = executor or (
        lambda command, db, project_id, logs, job_id: _run_job_process(
            command,
            project_database=db,
            project_id=project_id,
            log_directory=logs,
            job_id=job_id,
        )
    )
    completed: list[str] = []
    with connect_project(database) as connection:
        project = load_project(connection)
        recover_interrupted_jobs(connection, project["project_id"])
        connection.execute(
            "UPDATE queue_control SET desired_state='running',updated_at=? "
            "WHERE project_id=?",
            (utc_now(), project["project_id"]),
        )
        connection.commit()
    while True:
        with connect_project(database) as connection:
            project = load_project(connection)
            control = connection.execute(
                "SELECT desired_state FROM queue_control WHERE project_id=?",
                (project["project_id"],),
            ).fetchone()
            state = control["desired_state"] if control else "paused"
            if state in {"paused", "cancelled"}:
                return {
                    "queue_state": state,
                    "completed_job_ids": completed,
                }
            job = connection.execute(
                """
                SELECT j.*,m.relative_path
                FROM processing_jobs j
                JOIN media_files m ON m.media_id=j.media_id
                WHERE j.project_id=? AND j.status IN ('pending','retry_wait')
                ORDER BY j.created_at,j.job_id
                LIMIT 1
                """,
                (project["project_id"],),
            ).fetchone()
            if job is None:
                connection.execute(
                    "UPDATE queue_control SET desired_state='paused',updated_at=? "
                    "WHERE project_id=?",
                    (utc_now(), project["project_id"]),
                )
                connection.execute(
                    "UPDATE projects SET status='idle',updated_at=? "
                    "WHERE project_id=?",
                    (utc_now(), project["project_id"]),
                )
                connection.commit()
                return {
                    "queue_state": "idle",
                    "completed_job_ids": completed,
                }
            now = utc_now()
            connection.execute(
                """
                UPDATE processing_jobs
                SET status='running',stage='recognizing',
                    attempt_count=attempt_count+1,
                    started_at=COALESCE(started_at,?),updated_at=?
                WHERE job_id=?
                """,
                (now, now, job["job_id"]),
            )
            _record_event(
                connection,
                job["job_id"],
                "started",
                "recognizing",
                f"{job['relative_path']} processing started",
                {"attempt": int(job["attempt_count"]) + 1},
            )
            connection.execute(
                "UPDATE projects SET status='processing',updated_at=? "
                "WHERE project_id=?",
                (now, project["project_id"]),
            )
            connection.commit()
            command = json.loads(job["command_json"])
            project_id = str(project["project_id"])
            log_directory = Path(project["project_directory"]) / "logs"
        returncode, stdout_tail, stderr_tail, cancelled = execute(
            command,
            database,
            project_id,
            log_directory,
            str(job["job_id"]),
        )
        with connect_project(database) as connection:
            project = load_project(connection)
            current = connection.execute(
                "SELECT * FROM processing_jobs WHERE job_id=?",
                (job["job_id"],),
            ).fetchone()
            now = utc_now()
            if cancelled:
                final_status = "cancelled"
                stage = "cancelled"
                error = {"code": "USER_CANCELLED", "returncode": returncode}
            elif returncode == 0:
                final_status, stage = _status_after_success(
                    project["semantic_database"],
                    job["relative_path"],
                )
                error = None
            elif int(current["attempt_count"]) < int(current["max_attempts"]):
                final_status = "pending"
                stage = "retry_wait"
                error = {
                    "code": "PROCESS_FAILED_RETRYING",
                    "returncode": returncode,
                    "stderr_tail": stderr_tail[-8000:],
                }
            else:
                final_status = "technical_failure"
                stage = "failed"
                error = {
                    "code": "PROCESS_FAILED",
                    "returncode": returncode,
                    "stdout_tail": stdout_tail[-4000:],
                    "stderr_tail": stderr_tail[-12000:],
                }
            connection.execute(
                """
                UPDATE processing_jobs
                SET status=?,stage=?,last_error_json=?,
                    completed_at=CASE WHEN ? IN (
                        'accepted','limited','technical_failure','cancelled'
                    ) THEN ? ELSE NULL END,
                    updated_at=?
                WHERE job_id=?
                """,
                (
                    final_status,
                    stage,
                    canonical_json(error) if error else None,
                    final_status,
                    now,
                    now,
                    job["job_id"],
                ),
            )
            _record_event(
                connection,
                job["job_id"],
                final_status,
                stage,
                f"{job['relative_path']} -> {final_status}",
                {"returncode": returncode, "error": error},
            )
            connection.commit()
            if final_status in TERMINAL_JOB_STATES:
                completed.append(str(job["job_id"]))


def add_human_review(
    project_database: str | Path,
    *,
    target_type: str,
    target_id: str,
    decision: str,
    previous: Any,
    new_value: Any,
    reason: str,
    reviewer: str,
) -> str:
    if not reason.strip() or not reviewer.strip():
        raise ValueError("reason and reviewer are required")
    allowed_decisions = {
        "accept_qwen",
        "accept_gemma",
        "keep_disputed",
        "exclude_from_planning",
        "confirm_stable",
        "reject_fact",
    }
    if decision not in allowed_decisions:
        raise ValueError(f"invalid review decision: {decision}")
    review_id = str(uuid.uuid4())
    with connect_project(project_database) as connection:
        project = load_project(connection)
        connection.execute(
            """
            INSERT INTO human_reviews(
                review_id,project_id,target_type,target_id,decision,
                previous_json,new_json,reason,reviewer,software_version,
                reviewed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                review_id,
                project["project_id"],
                target_type,
                target_id,
                decision,
                canonical_json(previous),
                canonical_json(new_value),
                reason.strip(),
                reviewer.strip(),
                PRODUCTION_SOFTWARE_VERSION,
                utc_now(),
            ),
        )
        connection.commit()
    return review_id


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _merge_coverage(
    intervals: list[tuple[float, float]],
    duration: float,
) -> float:
    if duration <= 0:
        return 0.0
    normalized = sorted(
        (
            max(0.0, start),
            min(duration, end),
        )
        for start, end in intervals
        if end > start
    )
    covered = 0.0
    current_start: float | None = None
    current_end: float | None = None
    for start, end in normalized:
        if current_start is None:
            current_start, current_end = start, end
        elif start <= float(current_end):
            current_end = max(float(current_end), end)
        else:
            covered += float(current_end) - current_start
            current_start, current_end = start, end
    if current_start is not None:
        covered += float(current_end) - current_start
    return min(1.0, covered / duration)


def _fact_layers(segment: dict[str, Any]) -> Iterable[tuple[str, dict[str, Any]]]:
    for layer in ("stable_facts", "candidate_facts", "disputed_facts"):
        values = segment.get(layer)
        if not isinstance(values, list):
            continue
        for fact in values:
            if isinstance(fact, dict):
                yield layer, fact


def _check(
    check_id: str,
    *,
    actual: Any,
    threshold: Any,
    passed: bool,
    severity: str = "error",
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "actual": actual,
        "threshold": threshold,
        "passed": bool(passed),
        "severity": severity,
    }


def run_strict_audit(
    semantic_database: str | Path,
    *,
    expected_count: int | None = None,
) -> dict[str, Any]:
    database = Path(semantic_database).expanduser().resolve(strict=True)
    before = sha256_file(database)
    project_python = (
        Path(__file__).resolve().parents[1] / ".venv" / "python.exe"
    )
    python_executable = (
        project_python if project_python.exists() else Path(sys.executable)
    )
    argv = [
        str(python_executable),
        str(Path(__file__).resolve().with_name("audit_native_video_db.py")),
        str(database),
    ]
    if expected_count is not None:
        argv.extend(("--expected-count", str(expected_count)))
    environment = os.environ.copy()
    environment["PYTHONUTF8"] = "1"
    completed = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
        env=environment,
    )
    after = sha256_file(database)
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        payload = {
            "raw_stdout": completed.stdout[-12000:],
            "raw_stderr": completed.stderr[-12000:],
        }
    return {
        "passed": completed.returncode == 0 and before == after,
        "returncode": completed.returncode,
        "database_sha256_before": before,
        "database_sha256_after": after,
        "database_unchanged": before == after,
        "audit": payload,
        "stderr_tail": completed.stderr[-12000:],
    }


def evaluate_semantic_database(
    project_database: str | Path,
    *,
    persist: bool = True,
    strict_audit_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project_db = Path(project_database).expanduser().resolve(strict=True)
    with connect_project(project_db) as project_connection:
        project = load_project(project_connection)
        policy = json.loads(project["acceptance_policy_json"])
        semantic_path = Path(project["semantic_database"])
        semantic_sha = sha256_file(semantic_path)
        with open_immutable_database(semantic_path) as connection:
            tables = _table_names(connection)
            required = {
                "native_video_attempts",
                "native_video_chunks",
                "native_video_runs",
                "native_video_reports",
                "native_video_editing_indexes",
            }
            missing_tables = sorted(required - tables)
            if missing_tables:
                raise RuntimeError(
                    "semantic database is missing required tables: "
                    + ", ".join(missing_tables)
                )
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_key_errors = len(
                connection.execute("PRAGMA foreign_key_check").fetchall()
            )
            index_rows = connection.execute(
                """
                SELECT i.*,a.relative_path,a.source_duration,a.status AS attempt_status
                FROM native_video_editing_indexes i
                JOIN native_video_attempts a ON a.attempt_id=i.attempt_id
                WHERE i.is_current=1
                ORDER BY a.relative_path
                """
            ).fetchall()
            metrics: dict[str, Any] = {
                "video_count": len(index_rows),
                "segment_count": 0,
                "total_duration_seconds": 0.0,
                "covered_duration_seconds": 0.0,
                "time_coverage_ratio": 0.0,
                "stable_fact_count": 0,
                "auto_edit_stable_fact_count": 0,
                "candidate_fact_count": 0,
                "disputed_fact_count": 0,
                "low_confidence_fact_count": 0,
                "empty_segment_count": 0,
                "timestamp_error_count": 0,
                "duplicate_segment_count": 0,
                "technical_failure_count": 0,
                "index_limited_count": 0,
                "index_ready_count": 0,
                "automatic_verified_count": 0,
                "source_sha_missing_count": 0,
                "machine_reviewed_clip_count": 0,
                "needs_review_clip_count": 0,
                "rejected_machine_conflict_clip_count": 0,
                "unverified_clip_count": 0,
                "verified_clip_count": 0,
                "index_ready_clip_count": 0,
                "index_limited_clip_count": 0,
                "technical_failure_clip_count": 0,
                "index_ready_segment_count": 0,
                "index_limited_segment_count": 0,
                "technical_failure_segment_count": 0,
                "critical_claim_covered_count": 0,
                "critical_claim_expected_count": 0,
                "critical_claim_coverage_ratio": 0.0,
                "deterministic_canvas_covered_count": 0,
                "deterministic_canvas_expected_count": 0,
                "deterministic_canvas_coverage_ratio": 0.0,
                "comparable_claim_agreement_count": 0,
                "comparable_claim_count": 0,
                "comparable_claim_agreement_ratio": 0.0,
                "index_ready_coverage_failure_count": 0,
            }
            capabilities: list[dict[str, Any]] = []
            indexed_sources: dict[str, str] = {}
            total_coverage_seconds = 0.0
            for row in index_rows:
                index = json.loads(row["index_json"])
                indexed_sources[str(row["relative_path"])] = str(
                    row["source_sha256"]
                )
                segments = index.get("segments", [])
                if not isinstance(segments, list):
                    segments = []
                duration = float(row["source_duration"])
                metrics["total_duration_seconds"] += duration
                metrics["segment_count"] += len(segments)
                intervals: list[tuple[float, float]] = []
                seen_ranges: set[tuple[float, float]] = set()
                clip_disputed = 0
                clip_stable = 0
                for segment in segments:
                    if not isinstance(segment, dict):
                        metrics["empty_segment_count"] += 1
                        continue
                    start = float(segment.get("start_seconds", -1.0))
                    end = float(segment.get("end_seconds", -1.0))
                    if start < 0 or end <= start or end > duration + 1e-6:
                        metrics["timestamp_error_count"] += 1
                    else:
                        intervals.append((start, end))
                    key = (round(start, 6), round(end, 6))
                    if key in seen_ranges:
                        metrics["duplicate_segment_count"] += 1
                    seen_ranges.add(key)
                    fact_count = 0
                    for layer, fact in _fact_layers(segment):
                        fact_count += 1
                        if layer == "stable_facts":
                            metrics["stable_fact_count"] += 1
                            clip_stable += 1
                            if fact.get("usable_for_auto_edit") is True:
                                metrics["auto_edit_stable_fact_count"] += 1
                        elif layer == "candidate_facts":
                            metrics["candidate_fact_count"] += 1
                        else:
                            metrics["disputed_fact_count"] += 1
                            clip_disputed += 1
                        if fact.get("confidence") in {"low", "unknown"}:
                            metrics["low_confidence_fact_count"] += 1
                    if fact_count == 0:
                        metrics["empty_segment_count"] += 1
                coverage = _merge_coverage(intervals, duration)
                total_coverage_seconds += coverage * duration
                status = str(row["editing_status"])
                metrics[f"{status}_count"] += 1
                semantic_status = str(row["semantic_status"])
                metrics[f"{semantic_status}_clip_count"] += 1
                metrics[f"{status}_clip_count"] += 1
                metrics[f"{status}_segment_count"] += len(segments)
                if row["semantic_status"] == "verified":
                    metrics["automatic_verified_count"] += 1
                if not row["source_sha256"]:
                    metrics["source_sha_missing_count"] += 1
                limitation_codes: list[str] = []
                conflict_kinds = {
                    str(item[0])
                    for item in connection.execute(
                        "SELECT DISTINCT kind FROM native_video_conflicts WHERE attempt_id=?",
                        (row["attempt_id"],),
                    )
                }
                if status == "technical_failure":
                    limitation_codes.append("TECHNICAL_FAILURE")
                if status == "index_limited":
                    reasons = set(index.get("editing_status_reasons", []))
                    if "hard" in conflict_kinds:
                        limitation_codes.append("HARD_CLAIM_CONFLICT")
                    if "soft" in conflict_kinds:
                        limitation_codes.append("ADVISORY_CLAIM_CONFLICT")
                    if any("critical" in str(reason) for reason in reasons):
                        limitation_codes.append("MISSING_CRITICAL_COVERAGE")
                    if any("semantic_insufficiency" in str(reason) for reason in reasons):
                        limitation_codes.append("SEMANTIC_INSUFFICIENCY")
                    if any(
                        fact.get("field") == "camera_motion.model_state"
                        and "optical_flow" in fact.get("contradictions", [])
                        for segment in segments
                        for fact in segment.get("disputed_facts", [])
                    ):
                        limitation_codes.append("TECHNICAL_MODEL_DISAGREEMENT")
                if coverage < float(policy["minimum_time_coverage_ratio"]):
                    limitation_codes.append("LOW_SEMANTIC_COVERAGE")
                if clip_stable == 0:
                    limitation_codes.append("LOW_CONFIDENCE_OUTPUT")
                if status == "technical_failure":
                    allowed: list[str] = []
                    blocked = [
                        "generic_search",
                        "stable_fact_search",
                        "shot_planning",
                    ]
                elif limitation_codes:
                    allowed = ["generic_search", "stable_fact_search"]
                    blocked = [
                        "shot_planning",
                        "candidate_fact_planning",
                        "disputed_fact_planning",
                        "identity_filter",
                        "location_filter",
                    ]
                else:
                    allowed = [
                        "generic_search",
                        "stable_fact_search",
                        "editor_tag_search",
                        "shot_planning",
                    ]
                    blocked = [
                        "candidate_fact_planning",
                        "disputed_fact_planning",
                    ]
                capabilities.append(
                    {
                        "clip_id": row["clip_id"],
                        "attempt_id": row["attempt_id"],
                        "relative_path": row["relative_path"],
                        "editing_status": status,
                        "semantic_status": row["semantic_status"],
                        "time_coverage_ratio": coverage,
                        "stable_fact_count": clip_stable,
                        "disputed_fact_count": clip_disputed,
                        "limitation_codes": sorted(set(limitation_codes)),
                        "allowed_capabilities": allowed,
                        "blocked_capabilities": blocked,
                    }
                )
            metrics["covered_duration_seconds"] = total_coverage_seconds
            total_duration = float(metrics["total_duration_seconds"])
            metrics["time_coverage_ratio"] = (
                total_coverage_seconds / total_duration
                if total_duration > 0
                else 0.0
            )
            metrics["uncovered_duration_seconds"] = max(
                0.0,
                total_duration - total_coverage_seconds,
            )
            minutes = total_duration / 60.0
            metrics["stable_facts_per_minute"] = (
                metrics["stable_fact_count"] / minutes if minutes else 0.0
            )
            metrics["candidate_segments_per_minute"] = (
                metrics["candidate_fact_count"] / minutes if minutes else 0.0
            )
            current_attempt_ids = [row["attempt_id"] for row in index_rows]
            if current_attempt_ids:
                placeholders = ",".join("?" for _ in current_attempt_ids)
                chunk_rows = connection.execute(
                    f"""
                    SELECT attempt_id,chunk_id,generator_run_id,reviewer_run_id,
                           adjudicator_run_id
                    FROM native_video_chunks
                    WHERE attempt_id IN ({placeholders})
                    """,
                    current_attempt_ids,
                ).fetchall()
                missing_role_chunks = sum(
                    not all(
                        (
                            row["generator_run_id"],
                            row["reviewer_run_id"],
                            row["adjudicator_run_id"],
                        )
                    )
                    for row in chunk_rows
                )
                current_run_ids = sorted(
                    {
                        str(run_id)
                        for row in chunk_rows
                        for run_id in (
                            row["generator_run_id"],
                            row["reviewer_run_id"],
                            row["adjudicator_run_id"],
                        )
                        if run_id
                    }
                )
                empty_model_runs = 0
                if current_run_ids:
                    run_placeholders = ",".join("?" for _ in current_run_ids)
                    current_runs = connection.execute(
                        f"""
                        SELECT parsed_output_json,status
                        FROM native_video_runs
                        WHERE run_id IN ({run_placeholders})
                        """,
                        current_run_ids,
                    ).fetchall()
                    for run in current_runs:
                        if (
                            run["status"] != "parsed"
                            or not run["parsed_output_json"]
                        ):
                            empty_model_runs += 1
                            continue
                        try:
                            parsed = json.loads(run["parsed_output_json"])
                        except json.JSONDecodeError:
                            empty_model_runs += 1
                            continue
                        if parsed in ({}, [], None, ""):
                            empty_model_runs += 1
                    performance = connection.execute(
                        f"""
                        SELECT
                            COALESCE(SUM(decode_ms),0) AS decode_ms,
                            COALESCE(SUM(preprocess_ms),0) AS preprocess_ms,
                            COALESCE(SUM(generate_ms),0) AS generate_ms,
                            COALESCE(SUM(output_tokens),0) AS output_tokens,
                            COALESCE(MAX(peak_vram_mb),0) AS peak_vram_mb,
                            COALESCE(AVG(gpu_utilization_percent),0)
                                AS average_gpu_utilization_percent,
                            COALESCE(MAX(model_load_count),0)
                                AS model_load_count,
                            COALESCE(SUM(model_load_count),0)
                                AS model_load_receipt_sum
                        FROM native_video_runs
                        WHERE run_id IN ({run_placeholders})
                        """,
                        current_run_ids,
                    ).fetchone()
                    metrics["performance"] = dict(performance)
                else:
                    metrics["performance"] = {
                        "decode_ms": 0,
                        "preprocess_ms": 0,
                        "generate_ms": 0,
                        "output_tokens": 0,
                        "peak_vram_mb": 0,
                        "average_gpu_utilization_percent": 0,
                        "model_load_count": 0,
                        "model_load_receipt_sum": 0,
                    }
                metrics["empty_model_run_count"] = empty_model_runs
                ready_attempts = {
                    str(item["attempt_id"])
                    for item in index_rows
                    if item["editing_status"] == "index_ready"
                }
                for chunk in chunk_rows:
                    reports: list[dict[str, Any]] = []
                    canvas_values: list[str] = []
                    chunk_critical_covered = 0
                    for run_id in (
                        chunk["generator_run_id"],
                        chunk["reviewer_run_id"],
                    ):
                        metrics["critical_claim_expected_count"] += len(
                            CRITICAL_CLAIM_FIELDS
                        )
                        if not run_id:
                            continue
                        run = connection.execute(
                            "SELECT parsed_output_json,runtime_config_json FROM native_video_runs WHERE run_id=?",
                            (run_id,),
                        ).fetchone()
                        if run is None or not run["parsed_output_json"]:
                            continue
                        try:
                            report = json.loads(run["parsed_output_json"])
                            runtime = json.loads(run["runtime_config_json"] or "{}")
                        except json.JSONDecodeError:
                            continue
                        reports.append(report)
                        canvas_values.append(str(runtime.get("canvas_layout", "unknown")))
                        claims = report.get("claims", {})
                        claim_evidence = report.get("claim_evidence", {})
                        for field in CRITICAL_CLAIM_FIELDS:
                            if (
                                claims.get(field) != "unknown"
                                and isinstance(claim_evidence.get(field), list)
                                and bool(claim_evidence[field])
                            ):
                                metrics["critical_claim_covered_count"] += 1
                                chunk_critical_covered += 1
                    metrics["deterministic_canvas_expected_count"] += 1
                    if (
                        len(canvas_values) == 2
                        and canvas_values[0] == canvas_values[1]
                        and canvas_values[0]
                        in {"full_frame", "portrait_insert", "other_matted", "mixed"}
                    ):
                        metrics["deterministic_canvas_covered_count"] += 1
                    if len(reports) == 2:
                        left_claims = reports[0].get("claims", {})
                        right_claims = reports[1].get("claims", {})
                        for field in MODEL_OWNED_CLAIM_FIELDS:
                            left = left_claims.get(field, "unknown")
                            right = right_claims.get(field, "unknown")
                            if left != "unknown" and right != "unknown":
                                metrics["comparable_claim_count"] += 1
                                if left == right:
                                    metrics["comparable_claim_agreement_count"] += 1
                    if (
                        str(chunk["attempt_id"]) in ready_attempts
                        and chunk_critical_covered
                        != len(CRITICAL_CLAIM_FIELDS) * 2
                    ):
                        metrics["index_ready_coverage_failure_count"] += 1
                critical_expected = int(metrics["critical_claim_expected_count"])
                metrics["critical_claim_coverage_ratio"] = (
                    int(metrics["critical_claim_covered_count"]) / critical_expected
                    if critical_expected else 0.0
                )
                canvas_expected = int(metrics["deterministic_canvas_expected_count"])
                metrics["deterministic_canvas_coverage_ratio"] = (
                    int(metrics["deterministic_canvas_covered_count"]) / canvas_expected
                    if canvas_expected else 0.0
                )
                comparable = int(metrics["comparable_claim_count"])
                metrics["comparable_claim_agreement_ratio"] = (
                    int(metrics["comparable_claim_agreement_count"]) / comparable
                    if comparable else 0.0
                )
                metrics["missing_role_chunk_count"] = missing_role_chunks
                metrics["incomplete_attempt_count"] = sum(
                    row["attempt_status"] not in {"complete", "completed"}
                    for row in index_rows
                )
            else:
                metrics["critical_claim_coverage_ratio"] = 0.0
                metrics["deterministic_canvas_coverage_ratio"] = 0.0
                metrics["comparable_claim_agreement_ratio"] = 0.0
                metrics["missing_role_chunk_count"] = 0
                metrics["incomplete_attempt_count"] = 0
                metrics["empty_model_run_count"] = 0
                metrics["performance"] = {
                    "decode_ms": 0,
                    "preprocess_ms": 0,
                    "generate_ms": 0,
                    "output_tokens": 0,
                    "peak_vram_mb": 0,
                    "average_gpu_utilization_percent": 0,
                    "model_load_count": 0,
                    "model_load_receipt_sum": 0,
                }

        inventory = {
            str(row["relative_path"]): row
            for row in project_connection.execute(
                """
                SELECT relative_path,sha256,decode_status,identity_status
                FROM media_files
                WHERE project_id=?
                """,
                (project["project_id"],),
            )
        }
        preflight_missing = [
            relative_path
            for relative_path in indexed_sources
            if relative_path not in inventory
            or inventory[relative_path]["decode_status"] != "ok"
            or inventory[relative_path]["identity_status"] != "current"
        ]
        media_sha_mismatches = [
            relative_path
            for relative_path, source_sha in indexed_sources.items()
            if relative_path in inventory
            and inventory[relative_path]["sha256"] != source_sha
        ]
        metrics["preflight_inventory_count"] = len(inventory)
        metrics["preflight_missing_current_video_count"] = len(
            preflight_missing
        )
        metrics["media_sha_mismatch_count"] = len(media_sha_mismatches)
        metrics["media_sha_mismatch_examples"] = media_sha_mismatches[:10]

        checks = [
            _check(
                "sqlite_integrity",
                actual=integrity,
                threshold="ok",
                passed=integrity == "ok",
            ),
            _check(
                "foreign_keys",
                actual=foreign_key_errors,
                threshold=0,
                passed=foreign_key_errors == 0,
            ),
            _check(
                "video_count",
                actual=metrics["video_count"],
                threshold=">0",
                passed=metrics["video_count"] > 0,
            ),
            _check(
                "time_coverage_ratio",
                actual=metrics["time_coverage_ratio"],
                threshold=policy["minimum_time_coverage_ratio"],
                passed=metrics["time_coverage_ratio"]
                >= policy["minimum_time_coverage_ratio"],
            ),
            _check(
                "stable_facts_per_minute",
                actual=metrics["stable_facts_per_minute"],
                threshold=policy["minimum_stable_facts_per_minute"],
                passed=metrics["stable_facts_per_minute"]
                >= policy["minimum_stable_facts_per_minute"],
            ),
            _check(
                "technical_failures",
                actual=metrics["technical_failure_count"],
                threshold=policy["maximum_technical_failures"],
                passed=metrics["technical_failure_count"]
                <= policy["maximum_technical_failures"],
            ),
            _check(
                "empty_segments",
                actual=metrics["empty_segment_count"],
                threshold=policy["maximum_empty_segments"],
                passed=metrics["empty_segment_count"]
                <= policy["maximum_empty_segments"],
            ),
            _check(
                "empty_model_runs",
                actual=metrics["empty_model_run_count"],
                threshold=policy["maximum_empty_model_runs"],
                passed=metrics["empty_model_run_count"]
                <= policy["maximum_empty_model_runs"],
            ),
            _check(
                "timestamp_errors",
                actual=metrics["timestamp_error_count"],
                threshold=policy["maximum_timestamp_errors"],
                passed=metrics["timestamp_error_count"]
                <= policy["maximum_timestamp_errors"],
            ),
            _check(
                "duplicate_segments",
                actual=metrics["duplicate_segment_count"],
                threshold=policy["maximum_duplicate_segments"],
                passed=metrics["duplicate_segment_count"]
                <= policy["maximum_duplicate_segments"],
            ),
            _check(
                "missing_role_chunks",
                actual=metrics["missing_role_chunk_count"],
                threshold=policy["maximum_missing_role_chunks"],
                passed=metrics["missing_role_chunk_count"]
                <= policy["maximum_missing_role_chunks"],
            ),
            _check(
                "incomplete_attempts",
                actual=metrics["incomplete_attempt_count"],
                threshold=policy["maximum_incomplete_attempts"],
                passed=metrics["incomplete_attempt_count"]
                <= policy["maximum_incomplete_attempts"],
            ),
            _check(
                "automatic_verified",
                actual=metrics["automatic_verified_count"],
                threshold=policy["maximum_automatic_verified"],
                passed=metrics["automatic_verified_count"]
                <= policy["maximum_automatic_verified"],
            ),
            _check(
                "source_sha256",
                actual=metrics["source_sha_missing_count"],
                threshold=0,
                passed=(
                    not policy["require_source_sha256"]
                    or metrics["source_sha_missing_count"] == 0
                ),
            ),
            _check(
                "preflight_inventory",
                actual=metrics["preflight_missing_current_video_count"],
                threshold=0,
                passed=(
                    not policy.get("require_preflight_inventory", True)
                    or metrics["preflight_missing_current_video_count"] == 0
                ),
            ),
            _check(
                "media_sha_matches_semantic_index",
                actual=metrics["media_sha_mismatch_count"],
                threshold=policy.get("maximum_media_sha_mismatches", 0),
                passed=metrics["media_sha_mismatch_count"]
                <= policy.get("maximum_media_sha_mismatches", 0),
            ),
            _check(
                "comparable_claim_agreement_ratio",
                actual=metrics["comparable_claim_agreement_ratio"],
                threshold=policy["comparable_claim_agreement_ratio_advisory_minimum"],
                passed=metrics["comparable_claim_agreement_ratio"]
                >= policy["comparable_claim_agreement_ratio_advisory_minimum"],
                severity="warning",
            ),
            _check(
                "index_ready_critical_claim_coverage",
                actual=metrics["index_ready_coverage_failure_count"],
                threshold=0,
                passed=metrics["index_ready_coverage_failure_count"] == 0,
            ),
            _check(
                "strict_native_video_audit",
                actual=(
                    strict_audit_result["returncode"]
                    if strict_audit_result is not None
                    else "not_run"
                ),
                threshold=0,
                passed=(
                    bool(strict_audit_result["passed"])
                    if strict_audit_result is not None
                    else False
                ),
                severity="error" if strict_audit_result is not None else "warning",
            ),
        ]
        passed = all(
            item["passed"] for item in checks if item["severity"] == "error"
        )
        result = {
            "check_id": str(uuid.uuid4()),
            "project_id": project["project_id"],
            "semantic_database": str(semantic_path),
            "semantic_database_sha256": semantic_sha,
            "pipeline_config_sha256": project["pipeline_config_sha256"],
            "acceptance_policy_version": policy["version"],
            "acceptance_policy_sha256": project["acceptance_policy_sha256"],
            "checks": checks,
            "metrics": metrics,
            "capabilities": capabilities,
            "strict_audit": strict_audit_result,
            "passed": passed,
            "generated_at": utc_now(),
        }
        if persist:
            project_connection.execute(
                """
                INSERT INTO acceptance_checks(
                    check_id,project_id,semantic_database_sha256,
                    acceptance_policy_sha256,checks_json,metrics_json,
                    capabilities_json,passed,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    result["check_id"],
                    project["project_id"],
                    semantic_sha,
                    project["acceptance_policy_sha256"],
                    canonical_json(checks),
                    canonical_json(metrics),
                    canonical_json(capabilities),
                    int(passed),
                    result["generated_at"],
                ),
            )
            project_connection.execute(
                "UPDATE projects SET status=?,updated_at=? WHERE project_id=?",
                (
                    "accepted" if passed else "acceptance_failed",
                    utc_now(),
                    project["project_id"],
                ),
            )
            project_connection.commit()
            atomic_write_json(
                Path(project["project_directory"]) / "quality-report.json",
                result,
            )
        return result


def semantic_anomalies(
    semantic_database: str | Path,
    *,
    reviewed_target_ids: set[str] | None = None,
    limit: int = 2000,
) -> list[dict[str, Any]]:
    reviewed = reviewed_target_ids or set()
    anomalies: list[dict[str, Any]] = []
    database = Path(semantic_database).expanduser()
    if not database.is_file():
        return anomalies
    with open_immutable_database(database) as connection:
        if "native_video_editing_indexes" not in _table_names(connection):
            return anomalies
        rows = connection.execute(
            """
            SELECT i.index_json,a.relative_path,a.source_duration
            FROM native_video_editing_indexes i
            JOIN native_video_attempts a ON a.attempt_id=i.attempt_id
            WHERE i.is_current=1
            ORDER BY a.relative_path
            """
        )
        for row in rows:
            try:
                index = json.loads(row["index_json"])
            except json.JSONDecodeError:
                anomalies.append(
                    {
                        "target_id": hashlib.sha256(
                            f"{row['relative_path']}:invalid-index".encode()
                        ).hexdigest(),
                        "kind": "invalid_index_json",
                        "relative_path": row["relative_path"],
                        "segment_index": None,
                        "start_seconds": None,
                        "end_seconds": None,
                        "field": "index_json",
                        "value": None,
                        "confidence": "unknown",
                        "reviewed": False,
                    }
                )
                continue
            if index.get("editing_status") == "technical_failure":
                target_id = hashlib.sha256(
                    f"{index.get('clip_id')}:technical_failure".encode()
                ).hexdigest()
                anomalies.append(
                    {
                        "target_id": target_id,
                        "kind": "technical_failure",
                        "relative_path": row["relative_path"],
                        "segment_index": None,
                        "start_seconds": None,
                        "end_seconds": None,
                        "field": "editing_status",
                        "value": index.get("technical_failures", []),
                        "confidence": "unknown",
                        "reviewed": target_id in reviewed,
                    }
                )
            for segment in index.get("segments", []):
                if not isinstance(segment, dict):
                    continue
                segment_index = segment.get("segment_index")
                start = segment.get("start_seconds")
                end = segment.get("end_seconds")
                try:
                    invalid_time = (
                        float(start) < 0
                        or float(end) <= float(start)
                        or float(end) > float(row["source_duration"]) + 1e-6
                    )
                except (TypeError, ValueError):
                    invalid_time = True
                if invalid_time:
                    target_id = hashlib.sha256(
                        (
                            f"{index.get('clip_id')}:{segment_index}:"
                            "timestamp"
                        ).encode()
                    ).hexdigest()
                    anomalies.append(
                        {
                            "target_id": target_id,
                            "kind": "timestamp_error",
                            "relative_path": row["relative_path"],
                            "segment_index": segment_index,
                            "start_seconds": start,
                            "end_seconds": end,
                            "field": "time_range",
                            "value": [start, end],
                            "confidence": "unknown",
                            "reviewed": target_id in reviewed,
                        }
                    )
                for layer, fact in _fact_layers(segment):
                    if (
                        layer == "stable_facts"
                        and fact.get("confidence") not in {"low", "unknown"}
                    ):
                        continue
                    target_id = str(
                        fact.get("evidence_sha256")
                        or hashlib.sha256(
                            canonical_json(
                                {
                                    "clip_id": index.get("clip_id"),
                                    "segment_index": segment_index,
                                    "layer": layer,
                                    "fact": fact,
                                }
                            ).encode("utf-8")
                        ).hexdigest()
                    )
                    anomalies.append(
                        {
                            "target_id": target_id,
                            "kind": (
                                "candidate_fact"
                                if layer == "candidate_facts"
                                else "disputed_fact"
                                if layer == "disputed_facts"
                                else "low_confidence_fact"
                            ),
                            "relative_path": row["relative_path"],
                            "segment_index": segment_index,
                            "start_seconds": start,
                            "end_seconds": end,
                            "field": fact.get("field"),
                            "value": fact.get("value"),
                            "confidence": fact.get("confidence"),
                            "support": fact.get("support", []),
                            "contradictions": fact.get(
                                "contradictions",
                                [],
                            ),
                            "reviewed": target_id in reviewed,
                        }
                    )
                    if len(anomalies) >= limit:
                        return anomalies
    return anomalies


def project_state(project_database: str | Path) -> dict[str, Any]:
    with connect_project_readonly(project_database) as connection:
        project = dict(load_project(connection))
        project["pipeline_config"] = json.loads(project.pop("pipeline_config_json"))
        project["acceptance_policy"] = json.loads(
            project.pop("acceptance_policy_json")
        )
        media_counts = {
            row["decode_status"]: row["count"]
            for row in connection.execute(
                """
                SELECT decode_status,COUNT(*) AS count
                FROM media_files GROUP BY decode_status
                """
            )
        }
        job_counts = {
            row["status"]: row["count"]
            for row in connection.execute(
                """
                SELECT status,COUNT(*) AS count
                FROM processing_jobs GROUP BY status
                """
            )
        }
        control = connection.execute(
            "SELECT desired_state FROM queue_control"
        ).fetchone()
        recent_events = [
            dict(row)
            for row in connection.execute(
                """
                SELECT e.*,m.relative_path
                FROM job_events e
                JOIN processing_jobs j ON j.job_id=e.job_id
                JOIN media_files m ON m.media_id=j.media_id
                ORDER BY e.event_id DESC LIMIT 50
                """
            )
        ]
        media_items = []
        for row in connection.execute(
            """
            SELECT media_id,relative_path,file_size,sha256,duration,fps,
                   width,height,codec,decode_status,identity_status,
                   duplicate_of_media_id,estimated_cache_bytes,
                   preflight_json,updated_at
            FROM media_files
            ORDER BY relative_path
            LIMIT 2000
            """
        ):
            item = dict(row)
            try:
                preflight = json.loads(item.pop("preflight_json"))
            except (TypeError, ValueError, json.JSONDecodeError):
                preflight = {}
            specification = (
                preflight.get("specification")
                if isinstance(preflight, dict)
                else None
            )
            if not isinstance(specification, dict):
                specification = media_specification_from_probe(
                    (
                        preflight.get("ffprobe")
                        if isinstance(preflight, dict)
                        and isinstance(preflight.get("ffprobe"), dict)
                        else {}
                    ),
                    fallback=item,
                )
            item["specification"] = specification
            media_items.append(item)
        jobs = [
            dict(row)
            for row in connection.execute(
                """
                SELECT j.job_id,m.relative_path,j.status,j.stage,
                       j.attempt_count,j.max_attempts,j.resume_mode,
                       j.created_at,j.started_at,j.completed_at,
                       j.last_error_json,m.duration AS media_duration,
                       m.file_size AS media_file_size
                FROM processing_jobs j
                JOIN media_files m ON m.media_id=j.media_id
                ORDER BY j.created_at DESC
                LIMIT 2000
                """
            )
        ]
        reviews = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM human_reviews ORDER BY reviewed_at DESC LIMIT 100"
            )
        ]
        reviewed_target_ids = {str(row["target_id"]) for row in reviews}
        anomalies = semantic_anomalies(
            project["semantic_database"],
            reviewed_target_ids=reviewed_target_ids,
        )
        acceptance = connection.execute(
            """
            SELECT * FROM acceptance_checks
            ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()
        exports = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM export_packages ORDER BY delivery_version DESC"
            )
        ]
        return {
            "project": project,
            "queue_state": control["desired_state"] if control else "paused",
            "media_counts": media_counts,
            "job_counts": job_counts,
            "media_items": media_items,
            "jobs": jobs,
            "recent_events": recent_events,
            "human_reviews": reviews,
            "anomalies": anomalies,
            "latest_acceptance": (
                {
                    **dict(acceptance),
                    "checks": json.loads(acceptance["checks_json"]),
                    "metrics": json.loads(acceptance["metrics_json"]),
                    "capabilities": json.loads(
                        acceptance["capabilities_json"]
                    ),
                }
                if acceptance
                else None
            ),
            "exports": exports,
        }


def _delivery_file_entry(root: Path, path: Path) -> dict[str, Any]:
    return {
        "path": path.relative_to(root).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def verify_delivery(directory: str | Path) -> dict[str, Any]:
    root = Path(directory).expanduser().resolve(strict=True)
    manifest_path = root / "IMPORT_MANIFEST.json"
    summary_path = root / "FINAL_ACCEPTANCE_SUMMARY.json"
    database_path = root / "semantic-index.sqlite"
    required = [manifest_path, summary_path, database_path]
    errors: list[str] = []
    for path in required:
        if not path.is_file():
            errors.append(f"missing required file: {path.name}")
    if errors:
        return {"verified": False, "errors": errors}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    listed_paths: set[str] = set()
    for entry in manifest.get("files", []):
        relative = str(entry["path"])
        listed_paths.add(relative)
        path = root / relative
        if not path.is_file():
            errors.append(f"manifest file missing: {relative}")
            continue
        if sha256_file(path) != entry["sha256"]:
            errors.append(f"manifest SHA mismatch: {relative}")
        if path.stat().st_size != int(entry["bytes"]):
            errors.append(f"manifest size mismatch: {relative}")
    for required_name in (
        "semantic-index.sqlite",
        "FINAL_ACCEPTANCE_SUMMARY.json",
    ):
        if required_name not in listed_paths:
            errors.append(f"manifest does not list {required_name}")
    database_sha = sha256_file(database_path)
    if database_sha != manifest.get("database_sha256"):
        errors.append("database SHA does not match manifest")
    with open_immutable_database(database_path) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        tables = _table_names(connection)
        automatic_verified = 0
        missing_source_sha = 0
        if "native_video_editing_indexes" in tables:
            automatic_verified += connection.execute(
                """
                SELECT COUNT(*) FROM native_video_editing_indexes
                WHERE is_current=1 AND semantic_status='verified'
                """
            ).fetchone()[0]
            missing_source_sha += connection.execute(
                """
                SELECT COUNT(*) FROM native_video_editing_indexes
                WHERE is_current=1 AND (
                    source_sha256 IS NULL OR length(source_sha256)!=64
                )
                """
            ).fetchone()[0]
        if integrity != "ok":
            errors.append(f"integrity_check={integrity}")
        if foreign_keys:
            errors.append(f"foreign_key_check={len(foreign_keys)}")
        if automatic_verified:
            errors.append(f"automatic verified rows={automatic_verified}")
        if missing_source_sha:
            errors.append(f"missing source SHA rows={missing_source_sha}")
    forbidden_suffixes = {
        ".mp4",
        ".mov",
        ".mxf",
        ".m4v",
        ".jpg",
        ".jpeg",
        ".png",
        ".npy",
        ".safetensors",
        ".bin",
    }
    forbidden = [
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in forbidden_suffixes
    ]
    if forbidden:
        errors.append("delivery contains forbidden media or model files")
    return {
        "verified": not errors,
        "errors": errors,
        "database_sha256": database_sha,
        "integrity_check": integrity,
        "foreign_key_errors": len(foreign_keys),
        "automatic_verified_count": automatic_verified,
        "missing_source_sha_count": missing_source_sha,
        "forbidden_media_model_count": len(forbidden),
        "manifest_file_count": len(manifest.get("files", [])),
    }


def export_mac_delivery(project_database: str | Path) -> dict[str, Any]:
    database = Path(project_database).expanduser().resolve(strict=True)
    with connect_project(database) as initial_connection:
        initial_project = load_project(initial_connection)
        with open_immutable_database(
            initial_project["semantic_database"]
        ) as semantic_connection:
            expected_count = semantic_connection.execute(
                """
                SELECT COUNT(*) FROM native_video_editing_indexes
                WHERE is_current=1
                """
            ).fetchone()[0]
        strict_audit = run_strict_audit(
            initial_project["semantic_database"],
            expected_count=expected_count,
        )
    quality = evaluate_semantic_database(
        database,
        persist=True,
        strict_audit_result=strict_audit,
    )
    if not quality["passed"]:
        raise RuntimeError("formal delivery refused: acceptance checks failed")
    with connect_project(database) as connection:
        project = load_project(connection)
        acceptance = connection.execute(
            "SELECT * FROM acceptance_checks WHERE check_id=?",
            (quality["check_id"],),
        ).fetchone()
        previous = connection.execute(
            """
            SELECT COALESCE(MAX(delivery_version),0)
            FROM export_packages WHERE project_id=?
            """,
            (project["project_id"],),
        ).fetchone()[0]
        version = int(previous) + 1
        safe_name = "".join(
            character
            if character.isalnum() or character in {"-", "_"}
            else "_"
            for character in project["name"]
        ).strip("_") or "native-video"
        final = (
            Path(project["output_root"])
            / f"{safe_name}_delivery_v{version:03d}"
        )
        if final.exists():
            raise FileExistsError(f"delivery directory already exists: {final}")
        staging = final.with_name(f".{final.name}.{uuid.uuid4().hex}.tmp")
        staging.mkdir(parents=True)
        diagnostics = staging / "diagnostics"
        diagnostics.mkdir()
        semantic_copy = staging / "semantic-index.sqlite"
        shutil.copy2(project["semantic_database"], semantic_copy)
        copied_sha = sha256_file(semantic_copy)
        if copied_sha != quality["semantic_database_sha256"]:
            raise RuntimeError("semantic database changed during delivery copy")

        check_summary = {
            "acceptance_version": ACCEPTANCE_POLICY_VERSION,
            "acceptance_policy_sha256": project["acceptance_policy_sha256"],
            "pipeline_config_sha256": project["pipeline_config_sha256"],
            "database_sha256": copied_sha,
            "passed": quality["passed"],
            "checks": quality["checks"],
            "metrics": quality["metrics"],
            "generated_at": utc_now(),
        }
        atomic_write_json(
            staging / "FINAL_ACCEPTANCE_SUMMARY.json",
            check_summary,
        )
        failed_jobs = [
            dict(row)
            for row in connection.execute(
                """
                SELECT j.job_id,m.relative_path,j.status,j.stage,
                       j.last_error_json
                FROM processing_jobs j
                JOIN media_files m ON m.media_id=j.media_id
                WHERE j.status IN ('technical_failure','invalidated')
                ORDER BY m.relative_path
                """
            )
        ]
        atomic_write_json(
            diagnostics / "FAILED_ITEMS.json",
            {"items": failed_jobs},
        )
        job_counts = {
            row["status"]: row["count"]
            for row in connection.execute(
                """
                SELECT status,COUNT(*) AS count
                FROM processing_jobs GROUP BY status
                """
            )
        }
        atomic_write_json(
            diagnostics / "RUN_SUMMARY.json",
            {
                "job_counts": job_counts,
                "quality_metrics": quality["metrics"],
            },
        )
        reviews = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM human_reviews ORDER BY reviewed_at"
            )
        ]
        atomic_write_json(
            diagnostics / "HUMAN_REVIEWS.json",
            {"reviews": reviews},
        )
        lock_payload = {
            "delivery_version": version,
            "project_id": project["project_id"],
            "database_sha256": copied_sha,
            "created_at": utc_now(),
            "immutable_delivery": True,
        }
        atomic_write_json(staging / "DELIVERY_LOCK.json", lock_payload)
        (staging / "DELIVERY_README.txt").write_text(
            "Native Video formal Mac handoff.\n"
            "Open semantic-index.sqlite read-only.\n"
            "Automatic planning may use only stable facts marked "
            "usable_for_auto_edit=true.\n"
            "Candidate facts are search hints; disputed facts require review.\n"
            "Do not upload media, frames, this database or semantic exports "
            "to cloud APIs.\n",
            encoding="utf-8",
        )
        base_files = sorted(
            (
                path
                for path in staging.rglob("*")
                if path.is_file()
                and path.name not in {
                    "IMPORT_MANIFEST.json",
                    "CHECKSUMS.sha256",
                }
            ),
            key=lambda item: item.relative_to(staging).as_posix(),
        )
        with open_immutable_database(semantic_copy) as semantic_connection:
            migrations = [
                row[0]
                for row in semantic_connection.execute(
                    "SELECT migration_id FROM schema_migrations ORDER BY applied_at"
                )
            ]
            models = [
                dict(row)
                for row in semantic_connection.execute(
                    """
                    SELECT DISTINCT
                        primary_model_id,primary_model_revision,
                        review_model_id,review_model_revision,
                        backend_entrypoint,backend_version,
                        prompt_sha256,schema_sha256
                    FROM native_video_attempts
                    JOIN native_video_editing_indexes USING(attempt_id)
                    WHERE native_video_editing_indexes.is_current=1
                    ORDER BY primary_model_id,review_model_id
                    """
                )
            ]
        manifest = {
            "manifest_version": "native-video-mac-import-1",
            "project_id": project["project_id"],
            "project_name": project["name"],
            "delivery_version": version,
            "database_file": "semantic-index.sqlite",
            "acceptance_file": "FINAL_ACCEPTANCE_SUMMARY.json",
            "database_sha256": copied_sha,
            "schema_migrations": migrations,
            "pipeline_config_sha256": project["pipeline_config_sha256"],
            "acceptance_policy_sha256": project["acceptance_policy_sha256"],
            "models": models,
            "metrics": quality["metrics"],
            "capabilities": quality["capabilities"],
            "human_review_count": len(reviews),
            "files": [
                _delivery_file_entry(staging, path) for path in base_files
            ],
            "generated_at": utc_now(),
        }
        atomic_write_json(staging / "IMPORT_MANIFEST.json", manifest)
        checksum_files = sorted(
            (
                path
                for path in staging.rglob("*")
                if path.is_file() and path.name != "CHECKSUMS.sha256"
            ),
            key=lambda item: item.relative_to(staging).as_posix(),
        )
        (staging / "CHECKSUMS.sha256").write_text(
            "".join(
                f"{sha256_file(path)}  {path.relative_to(staging).as_posix()}\n"
                for path in checksum_files
            ),
            encoding="utf-8",
        )
        verification = verify_delivery(staging)
        if not verification["verified"]:
            raise RuntimeError(
                "simulated Mac verification failed: "
                + "; ".join(verification["errors"])
            )
        staging.replace(final)
        archive_path = final.with_suffix(".zip")
        if archive_path.exists():
            raise FileExistsError(f"delivery archive already exists: {archive_path}")
        with zipfile.ZipFile(
            archive_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for path in sorted(
                (item for item in final.rglob("*") if item.is_file()),
                key=lambda item: item.relative_to(final).as_posix(),
            ):
                archive.write(path, path.relative_to(final).as_posix())
        package_sha = sha256_file(archive_path)
        manifest_sha = sha256_file(final / "IMPORT_MANIFEST.json")
        package_id = str(uuid.uuid4())
        connection.execute(
            """
            INSERT INTO export_packages(
                package_id,project_id,delivery_version,output_directory,
                archive_path,package_sha256,manifest_sha256,
                acceptance_check_id,status,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                package_id,
                project["project_id"],
                version,
                str(final),
                str(archive_path),
                package_sha,
                manifest_sha,
                acceptance["check_id"],
                "verified",
                utc_now(),
            ),
        )
        connection.execute(
            "UPDATE projects SET status='delivered',updated_at=? WHERE project_id=?",
            (utc_now(), project["project_id"]),
        )
        connection.commit()
        return {
            "package_id": package_id,
            "delivery_version": version,
            "output_directory": str(final),
            "archive_path": str(archive_path),
            "package_sha256": package_sha,
            "manifest_sha256": manifest_sha,
            "database_sha256": copied_sha,
            "verification": verification,
        }


def _json_argument(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--project-directory", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--media-root", required=True)
    create.add_argument("--semantic-database", required=True)
    create.add_argument("--output-root")
    create.add_argument("--cache-root")
    create.add_argument("--target-language", default="zh-CN")
    create.add_argument(
        "--detail-profile",
        choices=("fast", "balanced", "high"),
        default="balanced",
    )
    create.add_argument("--gpu-device", default="cuda:0")
    create.add_argument(
        "--semantic-database-mode",
        choices=("auto", "readonly", "working"),
        default="auto",
    )

    preflight = subparsers.add_parser("preflight")
    preflight.add_argument("--project-db", required=True)
    preflight.add_argument("--full-decode", action="store_true")
    preflight.add_argument("--max-videos", type=int)

    enqueue = subparsers.add_parser("enqueue")
    enqueue.add_argument("--project-db", required=True)
    enqueue.add_argument("--media", action="append")
    enqueue.add_argument("--max-attempts", type=int, default=2)
    enqueue.add_argument(
        "--resume-mode",
        choices=("missing_only", "new_attempt"),
        default="missing_only",
    )

    queue = subparsers.add_parser("run-queue")
    queue.add_argument("--project-db", required=True)

    control = subparsers.add_parser("control")
    control.add_argument("--project-db", required=True)
    control.add_argument(
        "--state",
        required=True,
        choices=tuple(sorted(QUEUE_STATES)),
    )

    retry = subparsers.add_parser("retry")
    retry.add_argument("--project-db", required=True)
    retry.add_argument("--job-id", required=True)
    retry.add_argument(
        "--resume-mode",
        choices=("missing_only", "new_attempt"),
        default="missing_only",
    )

    review = subparsers.add_parser("review")
    review.add_argument("--project-db", required=True)
    review.add_argument("--target-type", required=True)
    review.add_argument("--target-id", required=True)
    review.add_argument("--decision", required=True)
    review.add_argument("--previous", type=_json_argument, required=True)
    review.add_argument("--new-value", type=_json_argument, required=True)
    review.add_argument("--reason", required=True)
    review.add_argument("--reviewer", required=True)

    quality = subparsers.add_parser("quality")
    quality.add_argument("--project-db", required=True)

    delivery = subparsers.add_parser("deliver")
    delivery.add_argument("--project-db", required=True)

    status = subparsers.add_parser("status")
    status.add_argument("--project-db", required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "create":
            result = create_project(
                args.project_directory,
                name=args.name,
                media_root=args.media_root,
                semantic_database=args.semantic_database,
                output_root=args.output_root,
                cache_root=args.cache_root,
                target_language=args.target_language,
                detail_profile=args.detail_profile,
                gpu_device=args.gpu_device,
                semantic_database_mode=args.semantic_database_mode,
            )
        elif args.command == "preflight":
            result = preflight_project(
                args.project_db,
                full_decode=args.full_decode,
                max_videos=args.max_videos,
            )
        elif args.command == "enqueue":
            result = {
                "job_ids": enqueue_processing_jobs(
                    args.project_db,
                    relative_paths=args.media,
                    max_attempts=args.max_attempts,
                    resume_mode=args.resume_mode,
                )
            }
        elif args.command == "run-queue":
            result = run_queue(args.project_db)
        elif args.command == "control":
            set_queue_state(args.project_db, args.state)
            result = {"queue_state": args.state}
        elif args.command == "retry":
            retry_job(
                args.project_db,
                args.job_id,
                resume_mode=args.resume_mode,
            )
            result = {"job_id": args.job_id, "status": "pending"}
        elif args.command == "review":
            result = {
                "review_id": add_human_review(
                    args.project_db,
                    target_type=args.target_type,
                    target_id=args.target_id,
                    decision=args.decision,
                    previous=args.previous,
                    new_value=args.new_value,
                    reason=args.reason,
                    reviewer=args.reviewer,
                )
            }
        elif args.command == "quality":
            result = evaluate_semantic_database(args.project_db)
        elif args.command == "deliver":
            result = export_mac_delivery(args.project_db)
        elif args.command == "status":
            result = project_state(args.project_db)
        else:
            raise RuntimeError(f"unsupported command: {args.command}")
    except (
        FileNotFoundError,
        FileExistsError,
        KeyError,
        OSError,
        RuntimeError,
        ValueError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "quality":
        return 0 if result["passed"] else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
