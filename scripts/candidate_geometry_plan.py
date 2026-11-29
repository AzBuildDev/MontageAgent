"""Closed pre-repair visual review for a Phase 17 candidate workspace.

The capture bundle is made only from exact Resolve timeline items and raw
Resolve stills.  Qwen and Gemma independently decide whether a rotation or
mirror correction is required.  This module turns only high-confidence,
matching decisions into explicit Resolve property updates; visible borders,
unknowns, and model disagreements are never converted into guessed fit values.
"""
from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from .candidate_vision_plan import CandidateVisionPlanError
    from .editing_blueprint import canonical_sha256
    from .semantic_frame_contract import sha256_file
except ImportError:  # pragma: no cover - direct module execution
    from candidate_vision_plan import CandidateVisionPlanError
    from editing_blueprint import canonical_sha256
    from semantic_frame_contract import sha256_file


SCHEMA_VERSION = 1
JOB_KIND = "candidate_geometry_review"
RESULT_FILENAME = "local_qwen_candidate_geometry_result.json"
CAPTURE_BUNDLE_FILENAME = "candidate_review_capture_bundle.json"
REPAIR_PLAN_FILENAME = "candidate_review_repair_plan.json"
MIN_NORMAL_BATCH_SIZE = 8
MAX_BATCH_SIZE = 15

WORKSPACE_IDENTITY_KEYS = frozenset(
    (
        "project_id",
        "project_name",
        "original_timeline_id",
        "original_timeline_name",
        "duplicate_timeline_id",
        "duplicate_timeline_name",
    )
)
CAPTURE_KEYS = frozenset(
    ("schema_version", "kind", "status", "run_id", "manifest_sha256", "review_workspace", "batches")
)
CAPTURE_BATCH_KEYS = frozenset(("batch_id", "candidates"))
CAPTURE_CANDIDATE_KEYS = frozenset(
    (
        "candidate_id",
        "slot_id",
        "timeline_item_id",
        "track_index",
        "item_index",
        "media_pool_item_id",
        "record_start_frame",
        "record_end_frame",
        "source_start_frame",
        "source_end_frame",
        "transform_before",
        "crop_before",
        "frames",
    )
)
CAPTURE_FRAME_KEYS = frozenset(
    (
        "index",
        "record_frame",
        "expected_source_frame",
        "time_seconds",
        "timecode",
        "absolute_path",
        "bytes_sha256",
    )
)
PLAN_KEYS = frozenset(
    ("schema_version", "run_id", "manifest_sha256", "total_candidates", "batch_count", "batches")
)
PLAN_BATCH_KEYS = frozenset(("batch_id", "batch_size", "is_tail_batch", "candidate_ids", "candidates"))
PLAN_CANDIDATE_KEYS = frozenset(
    (
        "candidate_id",
        "slot_id",
        "timeline_item_id",
        "track_index",
        "item_index",
        "media_pool_item_id",
        "record_start_frame",
        "record_end_frame",
        "source_start_frame",
        "source_end_frame",
        "transform_before",
        "crop_before",
        "frames",
    )
)
PLAN_FRAME_KEYS = frozenset(("index", "time_seconds", "absolute_path", "bytes_sha256"))

OUTPUT_KEYS = frozenset(
    ("frame_reads", "orientation_correction", "mirror_correction", "border_status", "confidence", "rationale")
)
OUTPUT_READ_KEYS = frozenset(("frame_id", "observation"))
ORIENTATION_VALUES = frozenset(("none", "rotate_90_cw", "rotate_90_ccw", "rotate_180", "unknown"))
MIRROR_VALUES = frozenset(("none", "flip_x", "flip_y", "unknown"))
BORDER_VALUES = frozenset(("ok", "visible_border", "unknown"))
CONFIDENCE_VALUES = frozenset(("high", "medium", "low"))

REPAIR_PLAN_KEYS = frozenset(
    (
        "schema_version",
        "kind",
        "status",
        "run_id",
        "manifest_sha256",
        "duplicate_timeline_id",
        "batch_count",
        "batches",
        "decisions",
        "conflicts",
    )
)


class CandidateGeometryPlanError(CandidateVisionPlanError):
    pass


def _fail(message: str) -> None:
    raise CandidateGeometryPlanError(message)


def _nonblank(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        _fail(f"{label} must be a nonblank string")
    return value


def _integer(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        _fail(f"{label} must be an integer >= {minimum}")
    return value


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        _fail(f"{label} must be finite")
    return float(value)


def geometry_frame_id(candidate_id: str, frame_index: int) -> str:
    return f"{candidate_id}:raw-frame-{frame_index}"


def candidate_geometry_output_schema(frame_ids: Sequence[str]) -> dict[str, Any]:
    identities = list(frame_ids)
    if not identities or len(set(identities)) != len(identities):
        _fail("geometry frame identities must be nonempty and unique")
    return {
        "type": "object",
        "properties": {
            "frame_reads": {
                "type": "array",
                "minItems": len(identities),
                "maxItems": len(identities),
                "items": {
                    "type": "object",
                    "properties": {
                        "frame_id": {"type": "string", "enum": identities},
                        "observation": {"type": "string"},
                    },
                    "required": ["frame_id", "observation"],
                    "additionalProperties": False,
                },
            },
            "orientation_correction": {"type": "string", "enum": sorted(ORIENTATION_VALUES)},
            "mirror_correction": {"type": "string", "enum": sorted(MIRROR_VALUES)},
            "border_status": {"type": "string", "enum": sorted(BORDER_VALUES)},
            "confidence": {"type": "string", "enum": sorted(CONFIDENCE_VALUES)},
            "rationale": {"type": "string"},
        },
        "required": list(OUTPUT_KEYS),
        "additionalProperties": False,
    }


def validate_candidate_geometry_output(value: Any, frame_ids: Sequence[str], *, context: str) -> dict[str, Any]:
    identities = list(frame_ids)
    if not isinstance(value, dict) or set(value) != OUTPUT_KEYS:
        _fail(f"{context} shape is not closed")
    reads = value.get("frame_reads")
    if not isinstance(reads, list) or len(reads) != len(identities):
        _fail(f"{context} frame coverage is incomplete")
    normalized_reads = []
    for position, (row, frame_id) in enumerate(zip(reads, identities), 1):
        if not isinstance(row, dict) or set(row) != OUTPUT_READ_KEYS or row.get("frame_id") != frame_id:
            _fail(f"{context} frame reads are missing, duplicated, or out of order")
        observation = _nonblank(row.get("observation"), f"{context} frame {position} observation")
        normalized_reads.append({"frame_id": frame_id, "observation": observation})
    orientation = value.get("orientation_correction")
    mirror = value.get("mirror_correction")
    border = value.get("border_status")
    confidence = value.get("confidence")
    if orientation not in ORIENTATION_VALUES or mirror not in MIRROR_VALUES:
        _fail(f"{context} correction decision is invalid")
    if border not in BORDER_VALUES or confidence not in CONFIDENCE_VALUES:
        _fail(f"{context} border/confidence decision is invalid")
    return {
        "frame_reads": normalized_reads,
        "orientation_correction": orientation,
        "mirror_correction": mirror,
        "border_status": border,
        "confidence": confidence,
        "rationale": _nonblank(value.get("rationale"), f"{context} rationale"),
    }


def _target_rows(review_plan: dict[str, Any]) -> list[dict[str, Any]]:
    batches = review_plan.get("batches") if isinstance(review_plan, dict) else None
    if not isinstance(batches, list) or not batches:
        _fail("candidate review plan has no batches")
    return [row for batch in batches for row in batch.get("targets", [])]


def validate_candidate_capture_bundle(bundle: Any, review_plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(bundle, dict) or set(bundle) != CAPTURE_KEYS:
        _fail("candidate capture bundle shape is not closed")
    if bundle.get("schema_version") != SCHEMA_VERSION or bundle.get("kind") != "candidate_review_capture_bundle" or bundle.get("status") != "captured_frames_verified":
        _fail("candidate capture bundle is not complete")
    _nonblank(bundle.get("run_id"), "capture run_id")
    manifest_sha = bundle.get("manifest_sha256")
    if not isinstance(manifest_sha, str) or len(manifest_sha) != 64:
        _fail("capture manifest SHA is invalid")
    workspace = bundle.get("review_workspace")
    if not isinstance(workspace, dict) or set(workspace) != WORKSPACE_IDENTITY_KEYS:
        _fail("capture workspace identity shape is not closed")
    for key in WORKSPACE_IDENTITY_KEYS:
        _nonblank(workspace.get(key), f"capture workspace {key}")
    if workspace["duplicate_timeline_id"] == workspace["original_timeline_id"]:
        _fail("capture workspace must use a duplicate timeline")

    planned_batches = review_plan["batches"]
    actual_batches = bundle.get("batches")
    if not isinstance(actual_batches, list) or len(actual_batches) != len(planned_batches):
        _fail("capture bundle batch coverage is incomplete")
    for batch_position, (planned, actual) in enumerate(zip(planned_batches, actual_batches), 1):
        if not isinstance(actual, dict) or set(actual) != CAPTURE_BATCH_KEYS or actual.get("batch_id") != planned.get("batch_id"):
            _fail(f"capture batch {batch_position} identity changed")
        planned_targets = planned.get("targets")
        candidates = actual.get("candidates")
        if not isinstance(planned_targets, list) or not isinstance(candidates, list) or len(candidates) != len(planned_targets):
            _fail(f"capture batch {batch_position} candidate coverage is incomplete")
        for target, candidate in zip(planned_targets, candidates):
            if not isinstance(candidate, dict) or set(candidate) != CAPTURE_CANDIDATE_KEYS:
                _fail("capture candidate shape is not closed")
            if candidate.get("candidate_id") != target.get("candidate_id") or candidate.get("slot_id") != target.get("slot_id"):
                _fail("capture candidate identity or order changed")
            for key in ("timeline_item_id", "media_pool_item_id"):
                _nonblank(candidate.get(key), f"capture candidate {key}")
            _integer(candidate.get("track_index"), "capture track index", minimum=1)
            _integer(candidate.get("item_index"), "capture item index")
            record_start = _integer(candidate.get("record_start_frame"), "capture record start")
            record_end = _integer(candidate.get("record_end_frame"), "capture record end")
            source_start = _integer(candidate.get("source_start_frame"), "capture source start")
            source_end = _integer(candidate.get("source_end_frame"), "capture source end")
            if record_end <= record_start or source_end <= source_start:
                _fail("capture candidate source/record ranges are inconsistent")
            if not isinstance(candidate.get("transform_before"), dict) or not isinstance(candidate.get("crop_before"), dict):
                _fail("capture candidate geometry is missing")
            frames = candidate.get("frames")
            if not isinstance(frames, list) or not frames:
                _fail("capture candidate frames are missing")
            for frame_position, frame in enumerate(frames, 1):
                if not isinstance(frame, dict) or set(frame) != CAPTURE_FRAME_KEYS or frame.get("index") != frame_position:
                    _fail("capture frame shape or order is invalid")
                record_frame = _integer(frame.get("record_frame"), "capture record frame")
                expected_source = _integer(frame.get("expected_source_frame"), "capture source frame")
                if not record_start <= record_frame < record_end:
                    _fail("capture frame lies outside its timeline item")
                record_duration = record_end - record_start
                source_duration = source_end - source_start
                record_offset = record_frame - record_start
                mapped_source = source_start + (
                    (2 * record_offset * source_duration + record_duration) // (2 * record_duration)
                )
                if expected_source != mapped_source:
                    _fail("capture frame source mapping changed")
                timestamp = _finite(frame.get("time_seconds"), "capture frame time")
                if not float(target["source_start_seconds"]) <= timestamp < float(target["source_end_seconds"]):
                    _fail("capture frame time lies outside the candidate source range")
                path = Path(_nonblank(frame.get("absolute_path"), "capture frame path"))
                if not path.is_absolute() or not path.is_file():
                    _fail("capture frame path is not an absolute existing file")
                if sha256_file(path) != frame.get("bytes_sha256"):
                    _fail("capture frame bytes changed")
                _nonblank(frame.get("timecode"), "capture frame timecode")
    return bundle


def build_candidate_geometry_plan(review_plan: dict[str, Any], capture_bundle: dict[str, Any]) -> dict[str, Any]:
    capture = validate_candidate_capture_bundle(capture_bundle, review_plan)
    planned_by_batch = {row["batch_id"]: row for row in review_plan["batches"]}
    batches = []
    total = 0
    for captured_batch in capture["batches"]:
        planned = planned_by_batch[captured_batch["batch_id"]]
        planned_by_id = {row["candidate_id"]: row for row in planned["targets"]}
        candidates = []
        for row in captured_batch["candidates"]:
            target = planned_by_id[row["candidate_id"]]
            candidates.append({
                "candidate_id": row["candidate_id"],
                "slot_id": target["slot_id"],
                "timeline_item_id": row["timeline_item_id"],
                "track_index": row["track_index"],
                "item_index": row["item_index"],
                "media_pool_item_id": row["media_pool_item_id"],
                "record_start_frame": row["record_start_frame"],
                "record_end_frame": row["record_end_frame"],
                "source_start_frame": row["source_start_frame"],
                "source_end_frame": row["source_end_frame"],
                "transform_before": dict(row["transform_before"]),
                "crop_before": dict(row["crop_before"]),
                "frames": [
                    {
                        "index": frame["index"],
                        "time_seconds": frame["time_seconds"],
                        "absolute_path": frame["absolute_path"],
                        "bytes_sha256": frame["bytes_sha256"],
                    }
                    for frame in row["frames"]
                ],
            })
        batch_size = len(candidates)
        is_tail = bool(planned.get("is_tail_batch"))
        if not 1 <= batch_size <= MAX_BATCH_SIZE or (batch_size < MIN_NORMAL_BATCH_SIZE and not is_tail):
            _fail("geometry batch size violates the candidate review plan")
        batches.append({
            "batch_id": captured_batch["batch_id"],
            "batch_size": batch_size,
            "is_tail_batch": is_tail,
            "candidate_ids": [row["candidate_id"] for row in candidates],
            "candidates": candidates,
        })
        total += batch_size
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": capture["run_id"],
        "manifest_sha256": capture["manifest_sha256"],
        "total_candidates": total,
        "batch_count": len(batches),
        "batches": batches,
    }


def validate_candidate_geometry_plan(plan: Any, review_plan: dict[str, Any], capture_bundle: dict[str, Any]) -> dict[str, Any]:
    expected = build_candidate_geometry_plan(review_plan, capture_bundle)
    if not isinstance(plan, dict) or set(plan) != PLAN_KEYS or plan != expected:
        _fail("candidate geometry plan does not match the current capture bundle")
    for batch in plan["batches"]:
        if set(batch) != PLAN_BATCH_KEYS:
            _fail("candidate geometry batch shape is not closed")
        for candidate in batch["candidates"]:
            if set(candidate) != PLAN_CANDIDATE_KEYS:
                _fail("candidate geometry task shape is not closed")
            if any(set(frame) != PLAN_FRAME_KEYS for frame in candidate["frames"]):
                _fail("candidate geometry frame shape is not closed")
    return plan


def _output_rows(value: Any, plan: dict[str, Any], label: str) -> list[dict[str, Any]]:
    candidates = [row for batch in plan["batches"] for row in batch["candidates"]]
    if not isinstance(value, list) or len(value) != len(candidates):
        _fail(f"{label} candidate coverage is incomplete")
    rows = []
    for candidate, row in zip(candidates, value):
        if not isinstance(row, dict) or set(row) != {"candidate_id", "output"} or row.get("candidate_id") != candidate["candidate_id"]:
            _fail(f"{label} candidate order or shape changed")
        frame_ids = [geometry_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        rows.append({
            "candidate_id": candidate["candidate_id"],
            "output": validate_candidate_geometry_output(row["output"], frame_ids, context=f"{label} {candidate['candidate_id']}"),
        })
    return rows


def compare_candidate_geometry(candidate_id: str, generator: Mapping[str, Any], reviewer: Mapping[str, Any]) -> list[dict[str, str]]:
    conflicts = []
    for field in ("orientation_correction", "mirror_correction", "border_status"):
        if generator[field] != reviewer[field]:
            conflicts.append({
                "candidate_id": candidate_id,
                "kind": "hard",
                "field": field,
                "generator": str(generator[field]),
                "reviewer": str(reviewer[field]),
            })
    return conflicts


def validate_candidate_geometry_result_payload(generator_outputs: Any, reviewer_outputs: Any, plan: dict[str, Any]):
    generated = _output_rows(generator_outputs, plan, "generator geometry")
    reviewed = _output_rows(reviewer_outputs, plan, "blind geometry review")
    conflicts = []
    for left, right in zip(generated, reviewed):
        conflicts.extend(compare_candidate_geometry(left["candidate_id"], left["output"], right["output"]))
    return generated, reviewed, conflicts


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return default
    return float(value)


def _repair_decision(candidate: dict[str, Any], generator: dict[str, Any], reviewer: dict[str, Any], conflicts: list[dict[str, str]]):
    unknown = (
        generator["orientation_correction"] == "unknown"
        or reviewer["orientation_correction"] == "unknown"
        or generator["mirror_correction"] == "unknown"
        or reviewer["mirror_correction"] == "unknown"
        or generator["border_status"] != "ok"
        or reviewer["border_status"] != "ok"
        or generator["confidence"] != "high"
        or reviewer["confidence"] != "high"
    )
    if conflicts or unknown:
        return {
            "candidate_id": candidate["candidate_id"],
            "status": "unresolved_rejected",
            "transform_updates": {},
            "crop_updates": {},
            "rationale": "Automatic picture repair was withheld because the two visual checks disagreed, were uncertain, or found a border that requires manual fit judgment.",
        }
    transform_updates: dict[str, Any] = {}
    orientation = generator["orientation_correction"]
    delta = {"none": 0.0, "rotate_90_cw": 90.0, "rotate_90_ccw": -90.0, "rotate_180": 180.0}[orientation]
    if delta:
        transform_updates["RotationAngle"] = _number(candidate["transform_before"].get("RotationAngle")) + delta
    mirror = generator["mirror_correction"]
    if mirror == "flip_x":
        transform_updates["FlipX"] = not bool(candidate["transform_before"].get("FlipX"))
    elif mirror == "flip_y":
        transform_updates["FlipY"] = not bool(candidate["transform_before"].get("FlipY"))
    status = "repaired" if transform_updates else "checked_no_change"
    return {
        "candidate_id": candidate["candidate_id"],
        "status": status,
        "transform_updates": transform_updates,
        "crop_updates": {},
        "rationale": (
            "Qwen and Gemma independently agreed on the visible orientation, mirror state, and absence of fit borders; "
            f"orientation correction={orientation}, mirror correction={mirror}."
        ),
    }


def assemble_candidate_repair_plan(
    *,
    review_plan: dict[str, Any],
    capture_bundle: dict[str, Any],
    geometry_plan: dict[str, Any],
    generator_outputs: Any,
    reviewer_outputs: Any,
    output_directory: str | Path,
) -> dict[str, Any]:
    plan = validate_candidate_geometry_plan(geometry_plan, review_plan, capture_bundle)
    generated, reviewed, conflicts = validate_candidate_geometry_result_payload(generator_outputs, reviewer_outputs, plan)
    generated_by_id = {row["candidate_id"]: row["output"] for row in generated}
    reviewed_by_id = {row["candidate_id"]: row["output"] for row in reviewed}
    conflict_by_id: dict[str, list[dict[str, str]]] = {}
    for row in conflicts:
        conflict_by_id.setdefault(row["candidate_id"], []).append(row)
    captured_by_id = {
        row["candidate_id"]: row
        for batch in capture_bundle["batches"]
        for row in batch["candidates"]
    }
    root = Path(output_directory).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    batches = []
    decisions = []
    for batch in plan["batches"]:
        repaired_dir = root / batch["batch_id"] / "repaired"
        repaired_dir.mkdir(parents=True, exist_ok=True)
        requests = []
        for candidate in batch["candidates"]:
            candidate_id = candidate["candidate_id"]
            decision = _repair_decision(
                candidate,
                generated_by_id[candidate_id],
                reviewed_by_id[candidate_id],
                conflict_by_id.get(candidate_id, []),
            )
            decisions.append(decision)
            captured = captured_by_id[candidate_id]
            requests.append({
                "candidate_id": candidate_id,
                "timeline_item_id": candidate["timeline_item_id"],
                "track_index": candidate["track_index"],
                "item_index": candidate["item_index"],
                "media_pool_item_id": candidate["media_pool_item_id"],
                "record_start_frame": candidate["record_start_frame"],
                "record_end_frame": candidate["record_end_frame"],
                "source_start_frame": candidate["source_start_frame"],
                "source_end_frame": candidate["source_end_frame"],
                "frames": [
                    {
                        "index": frame["index"],
                        "record_frame": frame["record_frame"],
                        "expected_source_frame": frame["expected_source_frame"],
                        "source_time_seconds": frame["time_seconds"],
                    }
                    for frame in captured["frames"]
                ],
                "repair_status": decision["status"],
                "transform_before": candidate["transform_before"],
                "crop_before": candidate["crop_before"],
                "transform_updates": decision["transform_updates"],
                "crop_updates": decision["crop_updates"],
                "marker_id": f"montage-picture-repair:{candidate_id}",
                "rationale": decision["rationale"],
            })
        batches.append({
            "batch_id": batch["batch_id"],
            "tool": "timeline",
            "action": "candidate_review_apply_repairs",
            "params": {
                "timeline_id": capture_bundle["review_workspace"]["duplicate_timeline_id"],
                "output_directory": str(repaired_dir),
                "candidates": requests,
            },
            "readback_required": True,
            "requires_explicit_human_confirmation": True,
        })
    value = {
        "schema_version": SCHEMA_VERSION,
        "kind": "candidate_review_repair_plan",
        "status": "ready_for_controlled_execution",
        "run_id": plan["run_id"],
        "manifest_sha256": plan["manifest_sha256"],
        "duplicate_timeline_id": capture_bundle["review_workspace"]["duplicate_timeline_id"],
        "batch_count": len(batches),
        "batches": batches,
        "decisions": decisions,
        "conflicts": conflicts,
    }
    if set(value) != REPAIR_PLAN_KEYS:
        _fail("candidate repair plan shape is not closed")
    return value


def write_json(path: str | Path, value: Mapping[str, Any]) -> Path:
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    temporary = target.parent / f".{target.name}.{os.getpid()}.tmp"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return target


__all__ = [
    "CAPTURE_BUNDLE_FILENAME",
    "CandidateGeometryPlanError",
    "JOB_KIND",
    "REPAIR_PLAN_FILENAME",
    "RESULT_FILENAME",
    "assemble_candidate_repair_plan",
    "build_candidate_geometry_plan",
    "candidate_geometry_output_schema",
    "compare_candidate_geometry",
    "geometry_frame_id",
    "validate_candidate_capture_bundle",
    "validate_candidate_geometry_output",
    "validate_candidate_geometry_plan",
    "validate_candidate_geometry_result_payload",
    "write_json",
]
