"""Deterministic outer-edge canvas-layout classification for decoded RGB24.

The implementation consumes only the in-memory CHW/NCHW uint8 cache used by
the model roles.  It never writes pixels, frames, or source media.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np


CANVAS_LAYOUT_VERSION = "native-video-canvas-layout-1-outer-edge-matte"
CANVAS_LAYOUT_VALUES = frozenset(
    {"full_frame", "portrait_insert", "other_matted", "mixed", "unknown"}
)


@dataclass(frozen=True)
class CanvasLayoutResult:
    version: str
    per_frame: tuple[str, ...]
    aggregate: str


def _edge_run(values: np.ndarray, *, from_end: bool = False) -> int:
    ordered = values[::-1] if from_end else values
    false_indices = np.flatnonzero(~ordered)
    return int(false_indices[0]) if false_indices.size else int(ordered.size)


def classify_frame_canvas_layout(frame: Any) -> str:
    """Classify one CHW uint8 RGB frame, returning ``unknown`` on bad input."""

    if not isinstance(frame, np.ndarray) or frame.ndim != 3:
        return "unknown"
    if frame.dtype != np.uint8 or frame.shape[0] != 3:
        return "unknown"
    height = int(frame.shape[1])
    width = int(frame.shape[2])
    if height < 64 or width < 64:
        return "unknown"

    image = np.transpose(frame, (1, 2, 0))
    patch_height = max(4, height // 50)
    patch_width = max(4, width // 50)
    corners = np.concatenate(
        (
            image[:patch_height, :patch_width].reshape(-1, 3),
            image[:patch_height, -patch_width:].reshape(-1, 3),
            image[-patch_height:, :patch_width].reshape(-1, 3),
            image[-patch_height:, -patch_width:].reshape(-1, 3),
        ),
        axis=0,
    ).astype(np.float32)
    if not np.isfinite(corners).all() or float(np.std(corners)) > 6.0:
        return "full_frame"

    matte = np.median(corners, axis=0)
    distance = np.max(np.abs(image.astype(np.float32) - matte), axis=2)
    matches = distance <= 3.0
    row_matte = np.mean(matches, axis=1) >= 0.98
    column_matte = np.mean(matches, axis=0) >= 0.98

    top = _edge_run(row_matte)
    bottom = _edge_run(row_matte, from_end=True)
    left = _edge_run(column_matte)
    right = _edge_run(column_matte, from_end=True)

    broad_row = top >= 0.05 * height or bottom >= 0.05 * height
    broad_side = left >= 0.05 * width or right >= 0.05 * width
    if not broad_row and not broad_side:
        return "full_frame"
    if broad_row and not broad_side:
        return "other_matted"

    # One-percent top/bottom runs are treated as actual inset boundaries for
    # the remaining content aspect ratio.  Smaller rows are edge noise.
    top_inset = top if top >= 0.01 * height else 0
    bottom_inset = bottom if bottom >= 0.01 * height else 0
    content_width = width - left - right
    content_height = height - top_inset - bottom_inset
    if content_width <= 0 or content_height <= 0:
        return "unknown"
    content_ratio = float(content_width) / float(content_height)
    return "portrait_insert" if content_ratio < 0.95 else "other_matted"


def classify_canvas_layout(cache: Any) -> CanvasLayoutResult:
    """Classify a CHW frame or NCHW cache and reduce its exact frame results."""

    if not isinstance(cache, np.ndarray):
        return CanvasLayoutResult(CANVAS_LAYOUT_VERSION, ("unknown",), "unknown")
    frames = cache[np.newaxis, ...] if cache.ndim == 3 else cache
    if frames.ndim != 4 or frames.shape[0] <= 0:
        return CanvasLayoutResult(CANVAS_LAYOUT_VERSION, ("unknown",), "unknown")
    per_frame = tuple(classify_frame_canvas_layout(frame) for frame in frames)
    if "unknown" in per_frame:
        aggregate = "unknown"
    else:
        concrete = set(per_frame)
        aggregate = next(iter(concrete)) if len(concrete) == 1 else "mixed"
    return CanvasLayoutResult(CANVAS_LAYOUT_VERSION, per_frame, aggregate)
