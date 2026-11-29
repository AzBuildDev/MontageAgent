"""Field-level evidence builders for native-video v9 editing indexes."""

from __future__ import annotations

import math
import statistics
from pathlib import Path
from typing import Any

try:
    from scripts.native_video_canvas_layout import classify_canvas_layout
    from scripts.native_video_contract import strict_json_loads
    from scripts.native_video_editing_contract import (
        LIGHTING_THRESHOLDS,
        MOTION_THRESHOLDS,
        QUALITY_THRESHOLDS,
        EvidenceItem,
        json_sha256,
    )
    from scripts.native_video_mlx_runner import (
        read_video_interval,
        sample_pixels_sha256,
        sample_plan_sha256,
    )
except ModuleNotFoundError:
    from native_video_canvas_layout import classify_canvas_layout
    from native_video_contract import strict_json_loads
    from native_video_editing_contract import (
        LIGHTING_THRESHOLDS,
        MOTION_THRESHOLDS,
        QUALITY_THRESHOLDS,
        EvidenceItem,
        json_sha256,
    )
    from native_video_mlx_runner import (
        read_video_interval,
        sample_pixels_sha256,
        sample_plan_sha256,
    )


MOVING_FLOW_NORM = MOTION_THRESHOLDS["moving"]["flow_norm"]
MOVING_ROTATION_DEGREES = MOTION_THRESHOLDS["moving"]["rotation_degrees"]
MOVING_SCALE_DELTA = MOTION_THRESHOLDS["moving"]["scale_delta"]
STATIC_FLOW_NORM = MOTION_THRESHOLDS["static"]["flow_norm"]
STATIC_ROTATION_DEGREES = MOTION_THRESHOLDS["static"]["rotation_degrees"]
STATIC_SCALE_DELTA = MOTION_THRESHOLDS["static"]["scale_delta"]


def make_evidence(
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str | None,
    field_path: str,
    value: Any,
    source_kind: str,
    source_run_id: str | None = None,
    confidence: str = "medium",
    metrics: dict[str, Any] | None = None,
) -> EvidenceItem:
    metrics = metrics or {}
    payload = {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "chunk_id": chunk_id,
        "field_path": field_path,
        "value": value,
        "source_kind": source_kind,
        "source_run_id": source_run_id,
        "confidence": confidence,
        "metrics": metrics,
    }
    evidence_sha = json_sha256(payload)
    evidence_id = json_sha256(
        {
            "clip_id": clip_id,
            "attempt_id": attempt_id,
            "chunk_id": chunk_id,
            "field_path": field_path,
            "source_kind": source_kind,
            "source_run_id": source_run_id,
            "evidence_sha256": evidence_sha,
        }
    )
    return EvidenceItem(
        evidence_id=evidence_id,
        clip_id=clip_id,
        attempt_id=attempt_id,
        chunk_id=chunk_id,
        field_path=field_path,
        value=value,
        source_kind=source_kind,
        source_run_id=source_run_id,
        confidence=confidence,
        metrics=metrics,
        evidence_sha256=evidence_sha,
    )


def decode_chunk_frames(
    video_path: Path,
    *,
    chunk: Any,
    run: Any,
) -> tuple[Any, dict[str, Any]]:
    runtime = strict_json_loads(run["runtime_config_json"] or "{}")
    fps = float(runtime.get("fps"))
    max_edge = max(int(run["sample_width"]), int(run["sample_height"]))
    memory = read_video_interval(
        video_path,
        start_seconds=float(chunk["start_seconds"]),
        end_seconds=float(chunk["end_seconds"]),
        fps=fps,
        max_edge=max_edge,
    )
    pixel_sha = sample_pixels_sha256(memory.frames)
    expected_sha = str(run["sample_pixels_sha256"])
    if pixel_sha != expected_sha:
        raise ValueError(
            "decoded RGB24 pixel SHA does not match cached receipt: "
            f"{pixel_sha} != {expected_sha}"
        )
    expected_times = tuple(
        float(value)
        for value in strict_json_loads(run["sample_times_json"] or "[]")
    )
    actual_times = tuple(float(value) for value in memory.sample_times)
    if actual_times != expected_times:
        raise ValueError("decoded sample times do not match cached receipt")
    if len(memory.frames) != int(run["sample_count"]):
        raise ValueError("decoded sample count does not match cached receipt")
    if (
        int(memory.frames.shape[3]) != int(run["sample_width"])
        or int(memory.frames.shape[2]) != int(run["sample_height"])
    ):
        raise ValueError("decoded dimensions do not match cached receipt")
    stored_sample_fps = float(run["sample_fps"])
    if abs(float(memory.sample_fps) - stored_sample_fps) > 1e-5:
        raise ValueError("decoded sample FPS does not match cached receipt")
    actual_plan_sha = sample_plan_sha256(
        actual_times,
        stored_sample_fps,
    )
    if actual_plan_sha != str(run["sample_plan_sha256"]):
        raise ValueError("decoded sample plan does not match cached receipt")
    receipt = {
        "sample_count": int(run["sample_count"]),
        "sample_times": list(actual_times),
        "sample_fps": stored_sample_fps,
        "sample_width": int(run["sample_width"]),
        "sample_height": int(run["sample_height"]),
        "sample_plan_sha256": run["sample_plan_sha256"],
        "sample_pixels_sha256": pixel_sha,
        "decoder": memory.decoder,
        "chunk_start_seconds": float(chunk["start_seconds"]),
        "chunk_end_seconds": float(chunk["end_seconds"]),
    }
    return memory.frames, receipt


def analyze_rgb24_frames(frames: Any) -> dict[str, Any]:
    return {
        "motion": analyze_motion(frames),
        "lighting": analyze_lighting(frames),
        "quality": analyze_quality(frames),
    }


def analyze_motion(frames: Any) -> dict[str, Any]:
    try:
        import cv2
        import numpy as np
    except ModuleNotFoundError as exc:
        raise RuntimeError("OpenCV is required for v9 optical-flow evidence") from exc

    array = np.asarray(frames)
    if array.dtype != np.uint8 or array.ndim != 4 or array.shape[1] != 3 or array.shape[0] < 2:
        raise ValueError("frames must be uint8 NCHW RGB24 with at least two samples")
    grays = [
        cv2.cvtColor(np.transpose(frame, (1, 2, 0)), cv2.COLOR_RGB2GRAY)
        for frame in array
    ]
    height, width = grays[0].shape
    diagonal = math.hypot(width, height)
    pair_metrics: list[dict[str, Any]] = []
    camera_direction_votes: list[str] = []
    valid_pair_indices: list[tuple[int, int]] = []
    for pair_index, (before, after) in enumerate(zip(grays, grays[1:])):
        points0 = cv2.goodFeaturesToTrack(
            before,
            maxCorners=500,
            qualityLevel=0.01,
            minDistance=7,
            blockSize=7,
        )
        if points0 is None or len(points0) < 8:
            continue
        points1, status, _errors = cv2.calcOpticalFlowPyrLK(
            before,
            after,
            points0,
            None,
            winSize=(21, 21),
            maxLevel=3,
            criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01),
        )
        if points1 is None or status is None:
            continue
        valid = status.reshape(-1) == 1
        matched0 = points0.reshape(-1, 2)[valid]
        matched1 = points1.reshape(-1, 2)[valid]
        if len(matched0) < 8:
            continue
        deltas = matched1 - matched0
        flow_norm = float(np.median(np.linalg.norm(deltas, axis=1)) / diagonal)
        median_delta = np.median(deltas, axis=0)
        translation_norm = float(np.linalg.norm(median_delta) / diagonal)
        affine, inliers = cv2.estimateAffinePartial2D(
            matched0,
            matched1,
            method=cv2.RANSAC,
            ransacReprojThreshold=3.0,
            maxIters=2000,
            confidence=0.99,
        )
        dx = float(median_delta[0])
        dy = float(median_delta[1])
        rotation_degrees = 0.0
        scale = 1.0
        inlier_ratio = 0.0
        if affine is not None:
            a00, _a01, tx = affine[0]
            a10, _a11, ty = affine[1]
            scale = float(math.sqrt(a00 * a00 + a10 * a10))
            rotation_degrees = float(math.degrees(math.atan2(a10, a00)))
            dx = float(tx)
            dy = float(ty)
            if inliers is not None and len(inliers):
                inlier_ratio = float(inliers.sum() / len(inliers))
        dx_norm = dx / diagonal
        dy_norm = dy / diagonal
        direction = _camera_direction_from_image_flow(dx_norm, dy_norm)
        if direction:
            camera_direction_votes.append(direction)
        pair_metrics.append(
            {
                "flow_norm": flow_norm,
                "translation_norm": translation_norm,
                "rotation_degrees": abs(rotation_degrees),
                "scale_delta": abs(scale - 1.0),
                "scale": scale,
                "image_dx_norm": dx_norm,
                "image_dy_norm": dy_norm,
                "ransac_inlier_ratio": inlier_ratio,
                "tracked_features": int(len(matched0)),
            }
        )
        valid_pair_indices.append((pair_index, pair_index + 1))
    if not pair_metrics:
        return {
            "state": "unknown",
            "type": "unknown",
            "direction": "moving_direction_unspecified",
            "confidence": "unknown",
            "metrics": {"valid_pairs": 0, "valid_pair_indices": []},
        }
    aggregate = {
        key: _median(item[key] for item in pair_metrics)
        for key in (
            "flow_norm",
            "translation_norm",
            "rotation_degrees",
            "scale_delta",
            "scale",
            "image_dx_norm",
            "image_dy_norm",
            "ransac_inlier_ratio",
            "tracked_features",
        )
    }
    aggregate["valid_pairs"] = len(pair_metrics)
    aggregate["valid_pair_indices"] = [list(pair) for pair in valid_pair_indices]
    aggregate["max_flow_norm"] = max(item["flow_norm"] for item in pair_metrics)
    aggregate["max_rotation_degrees"] = max(item["rotation_degrees"] for item in pair_metrics)
    aggregate["max_scale_delta"] = max(item["scale_delta"] for item in pair_metrics)
    aggregate["thresholds"] = {
        "moving": {
            "flow_norm": MOVING_FLOW_NORM,
            "rotation_degrees": MOVING_ROTATION_DEGREES,
            "scale_delta": MOVING_SCALE_DELTA,
        },
        "static": {
            "flow_norm": STATIC_FLOW_NORM,
            "rotation_degrees": STATIC_ROTATION_DEGREES,
            "scale_delta": STATIC_SCALE_DELTA,
        },
    }
    state = _motion_state_from_metrics(aggregate)
    confidence = _motion_confidence(state, aggregate)
    motion_type = _motion_type_from_metrics(state, aggregate)
    direction = _motion_direction_from_metrics(
        state,
        motion_type,
        aggregate,
        camera_direction_votes,
    )
    speed = _motion_speed(aggregate["flow_norm"])
    return {
        "state": state,
        "type": motion_type,
        "direction": direction,
        "speed": speed,
        "confidence": confidence,
        "metrics": aggregate,
    }


def analyze_lighting(frames: Any) -> dict[str, Any]:
    import numpy as np

    array = np.asarray(frames)
    if array.dtype != np.uint8 or array.ndim != 4 or array.shape[1] != 3:
        raise ValueError("frames must be uint8 NCHW RGB24")
    rgb = np.transpose(array, (0, 2, 3, 1)).astype("float32") / 255.0
    luminance = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
    mean = float(np.mean(luminance))
    p10 = float(np.percentile(luminance, 10))
    p90 = float(np.percentile(luminance, 90))
    if (
        mean >= LIGHTING_THRESHOLDS["daylight"]["mean_min"]
        and p90 >= LIGHTING_THRESHOLDS["daylight"]["p90_min"]
    ):
        category = "daylight"
    elif (
        mean <= LIGHTING_THRESHOLDS["low_light"]["mean_max"]
        and p90 <= LIGHTING_THRESHOLDS["low_light"]["p90_max"]
    ):
        category = "low_light"
    elif mean <= LIGHTING_THRESHOLDS["transitional_mean_max"]:
        category = "transitional_light"
    else:
        category = "daylight"
    return {
        "editing_light": category,
        "confidence": "medium" if category == "transitional_light" else "high",
        "metrics": {
            "luminance_mean": mean,
            "luminance_p10": p10,
            "luminance_p90": p90,
        },
    }


def analyze_quality(frames: Any) -> dict[str, Any]:
    try:
        import cv2
        import numpy as np
    except ModuleNotFoundError as exc:
        raise RuntimeError("OpenCV is required for v9 quality evidence") from exc

    array = np.asarray(frames)
    if array.dtype != np.uint8 or array.ndim != 4 or array.shape[1] != 3:
        raise ValueError("frames must be uint8 NCHW RGB24")
    sharpness_values = []
    for frame in array:
        gray = cv2.cvtColor(np.transpose(frame, (1, 2, 0)), cv2.COLOR_RGB2GRAY)
        sharpness_values.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
    sharpness = _median(sharpness_values)
    usable = sharpness >= QUALITY_THRESHOLDS["laplacian_variance_usable_min"]
    return {
        "usable": usable,
        "confidence": "high" if usable else "medium",
        "metrics": {
            "laplacian_variance_median": sharpness,
            "laplacian_variance_min": min(sharpness_values) if sharpness_values else 0.0,
        },
    }


def technical_evidence_for_chunk(
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    frames: Any,
    receipt: dict[str, Any],
) -> tuple[list[EvidenceItem], dict[str, Any]]:
    analysis = analyze_rgb24_frames(frames)
    canvas = classify_canvas_layout(frames)
    analysis["canvas"] = {
        "aggregate": canvas.aggregate,
        "per_frame": list(canvas.per_frame),
        "version": canvas.version,
    }
    sample_times = tuple(float(value) for value in receipt.get("sample_times", []))
    chunk_start = float(receipt.get("chunk_start_seconds", 0.0))

    def support_metrics(
        indices: list[int],
        minimum: int,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        ordered = sorted(dict.fromkeys(indices))
        return {
            "sample_receipt": receipt,
            "support_sample_indices": ordered,
            "support_sample_times": [sample_times[index] for index in ordered],
            "support_local_times": [
                round(sample_times[index] - chunk_start, 9) for index in ordered
            ],
            "support_minimum_points": minimum,
            **extra,
        }

    motion = analysis["motion"]
    lighting = analysis["lighting"]
    quality = analysis["quality"]
    motion_indices = sorted(
        {
            int(index)
            for pair in motion["metrics"].get("valid_pair_indices", [])
            for index in pair
        }
    )
    aggregate_indices = list(range(len(sample_times)))
    evidence = [
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="camera_motion.state",
            value=motion["state"],
            source_kind="optical_flow",
            confidence=motion["confidence"],
            metrics=support_metrics(
                motion_indices,
                2 if motion["state"] in {"moving", "static"} else 0,
                motion["metrics"],
            ),
        ),
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="camera_motion.transform",
            value={
                "type": motion["type"],
                "direction": motion["direction"],
                "speed": motion["speed"],
            },
            source_kind="affine_transform",
            confidence=motion["confidence"],
            metrics=support_metrics(
                motion_indices,
                2 if motion["type"] != "unknown" else 0,
                motion["metrics"],
            ),
        ),
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="lighting.editing_light",
            value=lighting["editing_light"],
            source_kind="luminance",
            confidence=lighting["confidence"],
            metrics=support_metrics(
                aggregate_indices,
                1 if sample_times else 0,
                lighting["metrics"],
            ),
        ),
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="quality.usable",
            value=quality["usable"],
            source_kind="image_quality",
            confidence=quality["confidence"],
            metrics=support_metrics(
                aggregate_indices,
                1 if sample_times else 0,
                quality["metrics"],
            ),
        ),
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="composition.canvas_layout",
            value=canvas.aggregate,
            source_kind="derived_policy",
            confidence="high" if canvas.aggregate != "unknown" else "unknown",
            metrics=support_metrics(
                aggregate_indices,
                1 if sample_times and canvas.aggregate != "unknown" else 0,
                {
                    "canvas_layout": canvas.aggregate,
                    "canvas_per_frame": list(canvas.per_frame),
                    "canvas_layout_version": canvas.version,
                },
            ),
        ),
    ]
    return evidence, analysis


def _motion_state_from_metrics(metrics: dict[str, Any]) -> str:
    flow = float(metrics["flow_norm"])
    rotation = float(metrics["rotation_degrees"])
    scale_delta = float(metrics["scale_delta"])
    if (
        flow >= MOVING_FLOW_NORM
        or rotation >= MOVING_ROTATION_DEGREES
        or scale_delta >= MOVING_SCALE_DELTA
    ):
        return "moving"
    if (
        flow <= STATIC_FLOW_NORM
        and rotation <= STATIC_ROTATION_DEGREES
        and scale_delta <= STATIC_SCALE_DELTA
    ):
        return "static"
    return "unknown"


def _motion_confidence(state: str, metrics: dict[str, Any]) -> str:
    if state == "unknown":
        return "unknown"
    pairs = int(metrics.get("valid_pairs", 0))
    inliers = float(metrics.get("ransac_inlier_ratio", 0.0))
    if pairs >= 3 and inliers >= 0.5:
        return "high"
    if pairs >= 2:
        return "medium"
    return "low"


def _motion_type_from_metrics(state: str, metrics: dict[str, Any]) -> str:
    if state == "static":
        return "static"
    if state == "unknown":
        return "unknown"
    has_translation = float(metrics["translation_norm"]) >= MOVING_FLOW_NORM
    has_scale = float(metrics["scale_delta"]) >= MOVING_SCALE_DELTA
    has_rotation = float(metrics["rotation_degrees"]) >= MOVING_ROTATION_DEGREES
    if has_rotation:
        return "rotation_or_orbit"
    if has_translation and has_scale:
        return "translation_and_scale"
    if has_scale:
        return "scale"
    if has_translation or float(metrics["flow_norm"]) >= MOVING_FLOW_NORM:
        return "global_translation"
    return "moving_unspecified"


def _motion_direction_from_metrics(
    state: str,
    motion_type: str,
    metrics: dict[str, Any],
    votes: list[str],
) -> str:
    if state == "static":
        return "none"
    if state == "unknown":
        return "moving_direction_unspecified"
    if motion_type == "rotation_or_orbit":
        return "rotation_or_orbit"
    if motion_type in {"scale", "translation_and_scale"}:
        scale = float(metrics.get("scale", 1.0))
        if scale >= 1.0 + MOVING_SCALE_DELTA:
            return "push_in_or_zoom"
        if scale <= 1.0 - MOVING_SCALE_DELTA:
            return "pull_out_or_zoom"
    if votes:
        counts = {value: votes.count(value) for value in set(votes)}
        direction = max(counts, key=counts.get)
        required = max(3, math.ceil(0.6 * max(1, int(metrics.get("valid_pairs", 0)))))
        if counts[direction] >= required:
            return f"moving_{direction}_global"
    return "moving_direction_unspecified"


def _camera_direction_from_image_flow(dx_norm: float, dy_norm: float) -> str | None:
    minimum = 0.0002
    if abs(dx_norm) > abs(dy_norm) * 1.25 and abs(dx_norm) > minimum:
        return "right" if dx_norm < 0 else "left"
    if abs(dy_norm) > abs(dx_norm) * 1.25 and abs(dy_norm) > minimum:
        return "down" if dy_norm < 0 else "up"
    return None


def _motion_speed(flow_norm: float) -> str:
    if flow_norm < MOVING_FLOW_NORM:
        return "none_or_unknown"
    if flow_norm < 0.003:
        return "slow"
    if flow_norm < 0.012:
        return "moderate"
    return "fast"


def _median(values: Any) -> float:
    values = [float(value) for value in values]
    if not values:
        return 0.0
    return float(statistics.median(values))
