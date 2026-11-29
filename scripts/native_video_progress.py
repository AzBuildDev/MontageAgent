"""Bounded, privacy-safe progress markers for native-video subprocesses."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping, TextIO


PROGRESS_ENV = "NATIVE_VIDEO_PROGRESS_JSONL"
PROGRESS_SCHEMA = 1
PROGRESS_MARKER_PREFIX = "NATIVE_VIDEO_PROGRESS:"
MAX_PROGRESS_MARKER_CHARS = 2048
MAX_PROGRESS_UNITS = 10_000_000
MAX_PROGRESS_WALL_TIME_MS = 7 * 24 * 60 * 60 * 1000
MAX_CURRENT_FILE_CHARS = 255
ALLOWED_PROGRESS_STAGES = frozenset(
    {"semantic_analysis", "editing_index", "retrieval_index"}
)
ALLOWED_PROGRESS_ROLES = frozenset(
    {"generator", "blind_reviewer", "adjudicator", "video", "editing", "retrieval"}
)
PROGRESS_FIELDS = frozenset(
    {
        "schema",
        "stage",
        "role",
        "completed",
        "total",
        "wall_time_ms",
        "current_file",
        "chunk_index",
    }
)


def _bounded_integer(
    value: Any,
    *,
    minimum: int,
    maximum: int,
    label: str,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{label} is outside its allowed range")
    return value


def safe_progress_basename(value: str | Path | None) -> str | None:
    """Return a bounded filename only, never a directory-bearing path."""

    if value is None:
        return None
    rendered = str(value)
    basename = rendered.replace("\\", "/").rsplit("/", 1)[-1]
    if (
        not basename
        or basename in {".", ".."}
        or len(basename) > MAX_CURRENT_FILE_CHARS
        or any(ord(character) < 32 or ord(character) == 127 for character in basename)
        or any(character in '<>:"/\\|?*' for character in basename)
        or "/" in basename
        or "\\" in basename
    ):
        raise ValueError("current_file must be a safe basename")
    return basename


def validate_progress_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one exact schema-v1 progress payload."""

    if not isinstance(payload, Mapping) or set(payload) != PROGRESS_FIELDS:
        raise ValueError("progress payload fields do not match schema 1")
    schema = _bounded_integer(
        payload["schema"], minimum=PROGRESS_SCHEMA, maximum=PROGRESS_SCHEMA, label="schema"
    )
    stage = payload["stage"]
    role = payload["role"]
    if not isinstance(stage, str) or stage not in ALLOWED_PROGRESS_STAGES:
        raise ValueError("progress stage is not allowed")
    if not isinstance(role, str) or role not in ALLOWED_PROGRESS_ROLES:
        raise ValueError("progress role is not allowed")
    expected_roles = {
        "semantic_analysis": {"generator", "blind_reviewer", "adjudicator", "video"},
        "editing_index": {"editing"},
        "retrieval_index": {"retrieval"},
    }
    if role not in expected_roles[stage]:
        raise ValueError("progress role does not match its stage")
    total = _bounded_integer(
        payload["total"], minimum=1, maximum=MAX_PROGRESS_UNITS, label="total"
    )
    completed = _bounded_integer(
        payload["completed"], minimum=0, maximum=total, label="completed"
    )
    wall_time_ms = _bounded_integer(
        payload["wall_time_ms"],
        minimum=0,
        maximum=MAX_PROGRESS_WALL_TIME_MS,
        label="wall_time_ms",
    )
    raw_current_file = payload["current_file"]
    if raw_current_file is not None and not isinstance(raw_current_file, str):
        raise ValueError("current_file must be a string or null")
    current_file = safe_progress_basename(raw_current_file)
    if raw_current_file is not None and raw_current_file != current_file:
        raise ValueError("current_file marker value must already be a basename")
    raw_chunk_index = payload["chunk_index"]
    chunk_index = (
        None
        if raw_chunk_index is None
        else _bounded_integer(
            raw_chunk_index,
            minimum=0,
            maximum=MAX_PROGRESS_UNITS,
            label="chunk_index",
        )
    )
    return {
        "schema": schema,
        "stage": stage,
        "role": role,
        "completed": completed,
        "total": total,
        "wall_time_ms": wall_time_ms,
        "current_file": current_file,
        "chunk_index": chunk_index,
    }


def _strict_json_object(raw: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    parsed = json.loads(
        raw,
        parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"non-finite JSON number: {value}")
        ),
        object_pairs_hook=reject_duplicates,
    )
    if not isinstance(parsed, dict):
        raise ValueError("progress marker must contain a JSON object")
    return parsed


def parse_progress_marker(line: str) -> dict[str, Any] | None:
    """Parse one marker, returning ``None`` for unrelated or invalid input."""

    if not isinstance(line, str) or not line.startswith(PROGRESS_MARKER_PREFIX):
        return None
    if len(line) > MAX_PROGRESS_MARKER_CHARS:
        return None
    raw = line[len(PROGRESS_MARKER_PREFIX) :]
    try:
        return validate_progress_payload(_strict_json_object(raw))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def emit_progress_marker(
    *,
    stage: str,
    role: str,
    completed: int,
    total: int,
    wall_time_ms: int,
    current_file: str | Path | None,
    chunk_index: int | None,
    stream: TextIO | None = None,
) -> bool:
    """Emit one JSON marker when explicitly enabled, without breaking work."""

    if os.environ.get(PROGRESS_ENV) != "1":
        return False
    try:
        payload = validate_progress_payload(
            {
                "schema": PROGRESS_SCHEMA,
                "stage": stage,
                "role": role,
                "completed": completed,
                "total": total,
                "wall_time_ms": wall_time_ms,
                "current_file": safe_progress_basename(current_file),
                "chunk_index": chunk_index,
            }
        )
        rendered = PROGRESS_MARKER_PREFIX + json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        if len(rendered) > MAX_PROGRESS_MARKER_CHARS:
            return False
        target = stream or sys.stderr
        target.write(rendered + "\n")
        target.flush()
        return True
    except (OSError, TypeError, ValueError):
        return False
