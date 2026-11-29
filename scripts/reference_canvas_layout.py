#!/usr/bin/env python3
"""Deterministic outer-canvas layout evidence for extracted reference PNGs."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Sequence


LAYOUT_VALUES = frozenset(("full_frame", "portrait_insert", "other_matted"))


def _edge_run(mask: Iterable[object]) -> int:
    count = 0
    for value in mask:
        if not bool(value):
            break
        count += 1
    return count


def _frame_canvas_layout(path: str | Path, *, edge_distance: float) -> dict | None:
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return None

    try:
        pixels = np.asarray(Image.open(Path(path)).convert("RGB"), dtype=np.float32)
    except (OSError, ValueError):
        return None
    if pixels.ndim != 3 or pixels.shape[2] != 3:
        return None
    height, width, _ = pixels.shape
    if height < 64 or width < 64:
        return None
    full = {"layout": "full_frame", "canvas": [width, height],
            "bounds": [0, 0, width, height], "matte_rgb": None}

    patch_height = max(4, height // 50)
    patch_width = max(4, width // 50)
    corners = np.concatenate(
        (
            pixels[:patch_height, :patch_width].reshape(-1, 3),
            pixels[:patch_height, -patch_width:].reshape(-1, 3),
            pixels[-patch_height:, :patch_width].reshape(-1, 3),
            pixels[-patch_height:, -patch_width:].reshape(-1, 3),
        )
    )
    matte_color = np.median(corners, axis=0)
    # A real matte has effectively one color at all four outer corners. This
    # rejects snow, sky, walls and other low-detail scene content before the
    # straight-band test below.
    if float(corners.std()) > 6.0:
        return full

    distance = np.max(np.abs(pixels - matte_color), axis=2)
    matching = distance <= edge_distance
    column_is_matte = matching.mean(axis=0) >= 0.98
    row_is_matte = matching.mean(axis=1) >= 0.98
    left = _edge_run(column_is_matte)
    right = _edge_run(column_is_matte[::-1])
    top = _edge_run(row_is_matte)
    bottom = _edge_run(row_is_matte[::-1])

    broad_sides = left >= width * 0.05 and right >= width * 0.05
    broad_rows = top >= height * 0.05 and bottom >= height * 0.05
    if not broad_sides and not broad_rows:
        return full

    content_width = width - left - right
    content_height = height - top - bottom
    if content_width <= 0 or content_height <= 0:
        return None
    # Keep the established classification of very thin top/bottom bands. The
    # measured rectangle still retains every visible edge.
    classification_height = content_height if min(top, bottom) >= height * 0.01 else height
    layout = "portrait_insert" if broad_sides and content_width / classification_height < 0.95 else "other_matted"
    return {"layout": layout, "canvas": [width, height],
            "bounds": [left, top, width - right, height - bottom],
            "matte_rgb": [float(value) for value in matte_color]}


def measure_frame_canvas_layout(path: str | Path) -> dict | None:
    """Measure broad static mattes, ignoring low-amplitude compression halos.

    A boundary needs a visible RGB departure greater than 12/255 across the
    straight band. This is geometry evidence, not the looser layout label:
    nearly matte-colored content cannot establish a usable inset rectangle.
    """
    return _frame_canvas_layout(path, edge_distance=12.0)


def detect_frame_canvas_layout(path: str | Path) -> str | None:
    """Preserve the existing layout classification's 3/255 color tolerance."""
    measured = _frame_canvas_layout(path, edge_distance=3.0)
    return measured["layout"] if measured else None


def measure_reference_canvas_layout(frame_paths: Sequence[str | Path]) -> dict | None:
    """A static inset needs the same rectangle/color in all ordered frames."""
    if not frame_paths:
        return None
    frames = [measure_frame_canvas_layout(path) for path in frame_paths]
    first = frames[0]
    if first is None:
        return None
    for frame in frames[1:]:
        if (frame is None or frame["layout"] != first["layout"] or frame["canvas"] != first["canvas"]
                or any(abs(a - b) > 2 for a, b in zip(frame["bounds"], first["bounds"]))
                or (first["matte_rgb"] is not None
                    and any(abs(a - b) > 3 for a, b in zip(frame["matte_rgb"], first["matte_rgb"])) )):
            return None
    return first


def detect_reference_canvas_layout(frame_paths: Sequence[str | Path]) -> str | None:
    """Require one deterministic layout classification across a shot's frames."""
    if not frame_paths:
        return None
    layouts = [detect_frame_canvas_layout(path) for path in frame_paths]
    if any(layout not in LAYOUT_VALUES for layout in layouts):
        return None
    first = layouts[0]
    return first if all(layout == first for layout in layouts) else None
