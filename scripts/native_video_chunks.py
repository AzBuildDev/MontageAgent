"""Deterministic execution chunk plans for native-video v8.

Chunks are execution units.  They are deliberately separate from semantic
segments returned by a model.  The plan is canonical JSON so every role can
prove that it saw the same source intervals.
"""

from __future__ import annotations

import math
from typing import Any

try:
    from scripts.native_video_contract import canonical_json, json_sha256
except ModuleNotFoundError:
    from native_video_contract import canonical_json, json_sha256


MAX_CHUNKS_PER_VIDEO = 10_000
CHUNK_KEYS = {
    "chunk_index",
    "start_seconds",
    "end_seconds",
    "overlap_before_seconds",
    "overlap_after_seconds",
}


def _number(value: float) -> float:
    return round(float(value), 6)


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def build_chunk_plan(
    duration_seconds: float,
    *,
    policy: str = "auto",
    chunk_seconds: float = 60.0,
    overlap_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    """Return a monotonic, deterministic list of source-time intervals."""
    duration = _finite_float(duration_seconds, "duration_seconds")
    chunk_size = _finite_float(chunk_seconds, "chunk_seconds")
    overlap = _finite_float(overlap_seconds, "overlap_seconds")
    if duration <= 0:
        raise ValueError("duration_seconds must be a positive finite number")
    if policy not in {"full", "segmented", "auto"}:
        raise ValueError("policy must be full, segmented, or auto")
    if (
        chunk_size <= 0
        or overlap < 0
        or overlap >= chunk_size
    ):
        raise ValueError(
            "chunk_seconds must be finite and positive and overlap must be "
            "finite and in [0, chunk)"
        )
    if policy == "full" or (policy == "auto" and duration <= chunk_size):
        return [{
            "chunk_index": 0,
            "start_seconds": 0.0,
            "end_seconds": _number(duration),
            "overlap_before_seconds": 0.0,
            "overlap_after_seconds": 0.0,
        }]
    estimated_additional_chunks = (
        (duration - chunk_size)
        / (chunk_size - overlap)
    )
    if (
        not math.isfinite(estimated_additional_chunks)
        or estimated_additional_chunks > MAX_CHUNKS_PER_VIDEO
    ):
        raise ValueError(
            f"chunk plan exceeds the hard limit of {MAX_CHUNKS_PER_VIDEO} chunks"
        )
    estimated_chunks = 1 + max(
        0,
        math.ceil(estimated_additional_chunks - 1e-12),
    )
    if estimated_chunks > MAX_CHUNKS_PER_VIDEO:
        raise ValueError(
            f"chunk plan exceeds the hard limit of {MAX_CHUNKS_PER_VIDEO} chunks"
        )

    plan: list[dict[str, Any]] = []
    start = 0.0
    index = 0
    while start < duration - 1e-6:
        end = min(start + chunk_size, duration)
        next_start = max(0.0, end - overlap) if end < duration - 1e-6 else end
        plan.append({
            "chunk_index": index,
            "start_seconds": _number(start),
            "end_seconds": _number(end),
            "overlap_before_seconds": _number(overlap if index else 0.0),
            "overlap_after_seconds": _number(end - next_start if end < duration - 1e-6 else 0.0),
        })
        if end >= duration - 1e-6:
            break
        start = next_start
        index += 1
    plan[-1]["end_seconds"] = _number(duration)
    return plan


def canonical_chunk_plan(plan: list[dict[str, Any]]) -> str:
    return canonical_json(plan)


def chunk_plan_sha256(plan: list[dict[str, Any]]) -> str:
    return json_sha256(plan)


def validate_chunk_plan(plan: list[dict[str, Any]], duration_seconds: float) -> None:
    duration = _finite_float(duration_seconds, "duration_seconds")
    if duration <= 0:
        raise ValueError("duration_seconds must be a positive finite number")
    if not plan:
        raise ValueError("chunk plan must not be empty")
    if len(plan) > MAX_CHUNKS_PER_VIDEO:
        raise ValueError(
            f"chunk plan exceeds the hard limit of {MAX_CHUNKS_PER_VIDEO} chunks"
        )
    if any(
        not isinstance(chunk, dict) or set(chunk) != CHUNK_KEYS
        for chunk in plan
    ):
        raise ValueError("chunk plan item keys do not match the contract")
    if plan[0]["start_seconds"] != 0.0:
        raise ValueError("chunk plan must start at zero")
    previous_end = 0.0
    for expected_index, chunk in enumerate(plan):
        if (
            isinstance(chunk["chunk_index"], bool)
            or chunk["chunk_index"] != expected_index
        ):
            raise ValueError("chunk indexes must be contiguous")
        start = _finite_float(chunk["start_seconds"], "chunk start_seconds")
        end = _finite_float(chunk["end_seconds"], "chunk end_seconds")
        overlap_before = _finite_float(
            chunk["overlap_before_seconds"],
            "chunk overlap_before_seconds",
        )
        overlap_after = _finite_float(
            chunk["overlap_after_seconds"],
            "chunk overlap_after_seconds",
        )
        if overlap_before < 0 or overlap_after < 0:
            raise ValueError("chunk overlap values must be non-negative")
        if not (0 <= start < end <= duration + 1e-6):
            raise ValueError("chunk range is outside source duration")
        if start > previous_end + 1e-6:
            raise ValueError("chunk plan contains a gap")
        expected_overlap_before = 0.0 if expected_index == 0 else previous_end - start
        if abs(overlap_before - expected_overlap_before) > 1e-6:
            raise ValueError("chunk overlap_before does not match adjacent ranges")
        previous_end = end
    for index, chunk in enumerate(plan):
        expected_overlap_after = (
            0.0
            if index == len(plan) - 1
            else float(chunk["end_seconds"])
            - float(plan[index + 1]["start_seconds"])
        )
        if (
            abs(
                float(chunk["overlap_after_seconds"])
                - expected_overlap_after
            )
            > 1e-6
        ):
            raise ValueError("chunk overlap_after does not match adjacent ranges")
    if abs(float(plan[-1]["end_seconds"]) - duration) > 1e-6:
        raise ValueError("last chunk must end at the exact source duration")
