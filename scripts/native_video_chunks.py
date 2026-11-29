"""Deterministic execution chunk plans for native-video v7.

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


def _number(value: float) -> float:
    return round(float(value), 6)


def build_chunk_plan(
    duration_seconds: float,
    *,
    policy: str = "auto",
    chunk_seconds: float = 60.0,
    overlap_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    """Return a monotonic, deterministic list of source-time intervals."""
    duration = float(duration_seconds)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("duration_seconds must be a positive finite number")
    if policy not in {"full", "segmented", "auto"}:
        raise ValueError("policy must be full, segmented, or auto")
    if chunk_seconds <= 0 or overlap_seconds < 0 or overlap_seconds >= chunk_seconds:
        raise ValueError("chunk_seconds must be positive and overlap must be in [0, chunk)")
    if policy == "full" or (policy == "auto" and duration <= chunk_seconds):
        return [{
            "chunk_index": 0,
            "start_seconds": 0.0,
            "end_seconds": _number(duration),
            "overlap_before_seconds": 0.0,
            "overlap_after_seconds": 0.0,
        }]

    plan: list[dict[str, Any]] = []
    start = 0.0
    index = 0
    while start < duration - 1e-6:
        end = min(start + chunk_seconds, duration)
        next_start = max(0.0, end - overlap_seconds) if end < duration - 1e-6 else end
        plan.append({
            "chunk_index": index,
            "start_seconds": _number(start),
            "end_seconds": _number(end),
            "overlap_before_seconds": _number(overlap_seconds if index else 0.0),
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
    duration = float(duration_seconds)
    if not plan:
        raise ValueError("chunk plan must not be empty")
    if plan[0]["start_seconds"] != 0.0:
        raise ValueError("chunk plan must start at zero")
    previous_end = 0.0
    for expected_index, chunk in enumerate(plan):
        if chunk["chunk_index"] != expected_index:
            raise ValueError("chunk indexes must be contiguous")
        start = float(chunk["start_seconds"])
        end = float(chunk["end_seconds"])
        if not (0 <= start < end <= duration + 1e-6):
            raise ValueError("chunk range is outside source duration")
        if start > previous_end + 1e-6:
            raise ValueError("chunk plan contains a gap")
        previous_end = end
    if abs(float(plan[-1]["end_seconds"]) - duration) > 1e-6:
        raise ValueError("last chunk must end at the exact source duration")
