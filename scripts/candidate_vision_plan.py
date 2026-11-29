"""Deterministic local-vision planning and Phase 17 candidate assembly.

This module never calls Resolve or a model.  It accepts only a live workspace
receipt whose ordered frames were rendered from a named review duplicate after
picture repair, binds those frames to the existing candidate review plan, and
reduces independent Qwen/Gemma outputs to the existing Phase 17 bundle shape.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .phase17_contracts import (
        build_candidate_frame_manifest,
        build_candidate_review_result,
        build_quality_artifact,
    )
    from .semantic_frame_contract import sha256_file
except ImportError:  # pragma: no cover - direct module execution
    from editing_blueprint import BlueprintError, canonical_sha256
    from phase17_contracts import (
        build_candidate_frame_manifest,
        build_candidate_review_result,
        build_quality_artifact,
    )
    from semantic_frame_contract import sha256_file


SCHEMA_VERSION = 1
JOB_KIND = "candidate_frame_review"
RESULT_FILENAME = "local_qwen_candidate_result.json"
BUNDLE_FILENAME = "phase17_review_bundle.json"
MIN_NORMAL_BATCH_SIZE = 8
MAX_BATCH_SIZE = 15
MAX_FIELD_CHARS = 128 * 1024
MAX_RESULT_BYTES = 32 * 1024 * 1024

VISUAL_FIELDS = (
    "subject",
    "action",
    "timing",
    "composition",
    "movement",
    "lighting",
    "quality_control",
    "editorial_use",
)
MODEL_CLAIM_FIELDS = (
    "indoor_outdoor",
    "day_night",
    "people_presence",
    "camera_motion",
    "severe_quality_issue",
    "orientation",
    "mirror",
    "border_fit",
)
MODEL_CLAIM_VALUES = {
    "indoor_outdoor": frozenset(("indoor", "outdoor", "mixed", "unknown")),
    "day_night": frozenset(("day", "night", "mixed", "unknown")),
    "people_presence": frozenset(("present", "absent", "unknown")),
    "camera_motion": frozenset(("static", "moving", "mixed", "unknown")),
    "severe_quality_issue": frozenset(("present", "absent", "unknown")),
    "orientation": frozenset(("normal", "rotate_90_cw", "rotate_90_ccw", "rotate_180", "unknown")),
    "mirror": frozenset(("none", "flip_x", "flip_y", "unknown")),
    "border_fit": frozenset(("ok", "needs_fit", "unknown")),
}

MODEL_OUTPUT_KEYS = frozenset(
    ("frame_reads", "claims", "decision", "decision_reason", "slot_reasoning", "transition_notes", *VISUAL_FIELDS)
)
MODEL_READ_KEYS = frozenset(("frame_id", "observation"))
MODEL_CLAIM_KEYS = frozenset(MODEL_CLAIM_FIELDS)
PLAN_KEYS = frozenset(("schema_version", "run_id", "manifest_sha256", "total_candidates", "batch_count", "batches"))
BATCH_KEYS = frozenset(("batch_id", "batch_size", "is_tail_batch", "candidate_ids", "candidates"))
CANDIDATE_TASK_KEYS = frozenset(
    (
        "candidate_id",
        "slot_id",
        "candidate_set_rank",
        "clip_id",
        "source_sha256",
        "source_start_seconds",
        "source_end_seconds",
        "duplicate_timeline_id",
        "timeline_item_id",
        "picture_repair_status",
        "picture_repair_marker_id",
        "picture_repair_receipt_sha256",
        "frames",
    )
)
FRAME_KEYS = frozenset(("index", "time_seconds", "absolute_path", "bytes_sha256"))

WORKSPACE_KEYS = frozenset(
    ("schema_version", "kind", "status", "run_id", "manifest_sha256", "review_workspace", "batches")
)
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
WORKSPACE_BATCH_KEYS = frozenset(("batch_id", "candidates"))
WORKSPACE_CANDIDATE_KEYS = frozenset(
    (
        "candidate_id",
        "slot_id",
        "timeline_item_id",
        "track_index",
        "item_index",
        "media_pool_item_id",
        "source_start_seconds",
        "source_end_seconds",
        "picture_repair",
        "frames",
    )
)
REPAIR_KEYS = frozenset(
    (
        "status",
        "duplicate_timeline_id",
        "timeline_item_id",
        "marker_id",
        "transform_before",
        "crop_before",
        "transform_after",
        "crop_after",
        "verification_status",
        "receipt_sha256",
    )
)

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SUMMARY_RE = re.compile(r"[^a-z0-9\u3400-\u9fff]+")
_PLACEHOLDER_RE = re.compile(r"\b(?:placeholder|todo|tbd|fill\s+in|describe\s+here)\b", re.IGNORECASE)
_AUDIO_CLAIM_RE = re.compile(
    r"\b(?:audio|dialogue|spoken\s+words?|speech|voice(?:over)?|sound(?:track)?|silence|ambience|ambient\s+sound|music)\b",
    re.IGNORECASE,
)
_GENERIC_VISUALS = (
    "b-roll shot",
    "winter atmosphere",
    "suitable for montage",
    "check start stability",
    "check end stability",
)


class CandidateVisionPlanError(BlueprintError):
    pass


def _fail(message: str) -> None:
    raise CandidateVisionPlanError(message)


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        _fail(f"{label} must be finite")
    return float(value)


def _nonblank(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > MAX_FIELD_CHARS:
        _fail(f"{label} must be a bounded nonblank string")
    return value


def _sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        _fail(f"{label} must be a lowercase SHA-256")
    return value


def _normalize(value: str) -> str:
    return _SUMMARY_RE.sub(" ", value.casefold()).strip()


def _reject_audio_claim(value: str, label: str) -> None:
    match = _AUDIO_CLAIM_RE.search(value)
    if not match:
        return
    context = value[max(0, match.start() - 12) : min(len(value), match.end() + 24)].casefold()
    if re.search(
        r"\b(?:audio|dialogue|spoken\s+words?|speech|voice(?:over)?|sound(?:track)?|silence|ambience|ambient\s+sound|music)\b\s*"
        r"(?:(?:is|was|were|sounds?|heard|present|absent|clear|unclear|reviewed|contains?)\b|[:=])",
        context,
    ):
        _fail(f"{label} must not make an audio claim")


def candidate_frame_id(candidate_id: str, frame_index: int) -> str:
    return f"{candidate_id}:frame-{frame_index}"


def candidate_model_output_schema(frame_ids: Sequence[str]) -> dict[str, Any]:
    identities = list(frame_ids)
    if not identities or len(set(identities)) != len(identities) or any(not isinstance(value, str) or not value for value in identities):
        _fail("candidate model frame identities must be unique nonblank strings")
    properties: dict[str, Any] = {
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
        "claims": {
            "type": "object",
            "properties": {
                field: {"type": "string", "enum": sorted(MODEL_CLAIM_VALUES[field])}
                for field in MODEL_CLAIM_FIELDS
            },
            "required": list(MODEL_CLAIM_FIELDS),
            "additionalProperties": False,
        },
        "decision": {"type": "string", "enum": ["accepted", "rejected"]},
        "decision_reason": {"type": "string"},
        "slot_reasoning": {"type": "string"},
        "transition_notes": {"type": "string"},
    }
    properties.update({field: {"type": "string"} for field in VISUAL_FIELDS})
    return {
        "type": "object",
        "properties": properties,
        "required": list(MODEL_OUTPUT_KEYS),
        "additionalProperties": False,
    }


def validate_candidate_model_output(value: Any, frame_ids: Sequence[str], *, context: str) -> dict[str, Any]:
    identities = list(frame_ids)
    if not isinstance(value, dict) or set(value) != MODEL_OUTPUT_KEYS:
        _fail(f"{context} shape is not closed")
    reads = value.get("frame_reads")
    if not isinstance(reads, list) or len(reads) != len(identities):
        _fail(f"{context} frame reads are incomplete")
    normalized_reads: list[dict[str, str]] = []
    for position, (row, frame_id) in enumerate(zip(reads, identities), 1):
        if not isinstance(row, dict) or set(row) != MODEL_READ_KEYS or row.get("frame_id") != frame_id:
            _fail(f"{context} frame reads are missing, duplicated, or out of order")
        observation = _nonblank(row.get("observation"), f"{context} frame {position} observation")
        if _PLACEHOLDER_RE.search(observation) or _normalize(observation) in {"frame", "image", "frame read", "placeholder"}:
            _fail(f"{context} frame {position} needs a concrete observation")
        _reject_audio_claim(observation, f"{context} frame {position}")
        normalized_reads.append({"frame_id": frame_id, "observation": observation})
    claims = value.get("claims")
    if not isinstance(claims, dict) or set(claims) != MODEL_CLAIM_KEYS:
        _fail(f"{context} claims shape is not closed")
    normalized_claims: dict[str, str] = {}
    for field in MODEL_CLAIM_FIELDS:
        claim = claims.get(field)
        if claim not in MODEL_CLAIM_VALUES[field]:
            _fail(f"{context} claim {field} is invalid")
        normalized_claims[field] = claim
    decision = value.get("decision")
    if decision not in {"accepted", "rejected"}:
        _fail(f"{context} decision is invalid")
    normalized: dict[str, Any] = {
        "frame_reads": normalized_reads,
        "claims": normalized_claims,
        "decision": decision,
    }
    prose_fields = ("decision_reason", "slot_reasoning", "transition_notes", *VISUAL_FIELDS)
    for field in prose_fields:
        prose = _nonblank(value.get(field), f"{context} {field}")
        if _PLACEHOLDER_RE.search(prose):
            _fail(f"{context} contains placeholder prose")
        _reject_audio_claim(prose, f"{context} {field}")
        normalized[field] = prose
    fingerprint = _normalize(" ".join(normalized[field] for field in VISUAL_FIELDS))
    if not fingerprint or any(_normalize(token) in fingerprint for token in _GENERIC_VISUALS):
        _fail(f"{context} visual description is generic")
    return normalized


def compare_candidate_claims(candidate_id: str, generator: Mapping[str, str], reviewer: Mapping[str, str]) -> list[dict[str, str]]:
    if set(generator) != MODEL_CLAIM_KEYS or set(reviewer) != MODEL_CLAIM_KEYS:
        _fail("candidate claim comparison requires the closed claim shape")
    conflicts: list[dict[str, str]] = []
    opposite_pairs = {
        "indoor_outdoor": frozenset(("indoor", "outdoor")),
        "day_night": frozenset(("day", "night")),
        "people_presence": frozenset(("present", "absent")),
        "severe_quality_issue": frozenset(("present", "absent")),
        "border_fit": frozenset(("ok", "needs_fit")),
    }
    for field in MODEL_CLAIM_FIELDS:
        left, right = generator[field], reviewer[field]
        hard = False
        if field in opposite_pairs:
            hard = frozenset((left, right)) == opposite_pairs[field]
        elif field in {"orientation", "mirror"}:
            hard = left != right and "unknown" not in {left, right}
        if hard:
            conflicts.append({
                "candidate_id": candidate_id,
                "kind": "hard",
                "field": field,
                "generator": left,
                "reviewer": right,
            })
    return conflicts


def _validate_frame(row: Any, *, source_start: float, source_end: float, context: str) -> dict[str, Any]:
    if not isinstance(row, dict) or set(row) != FRAME_KEYS:
        _fail(f"{context} frame shape is not closed")
    index = row.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or index < 1:
        _fail(f"{context} frame index is invalid")
    timestamp = _finite(row.get("time_seconds"), f"{context} frame time")
    if timestamp < source_start or timestamp >= source_end:
        _fail(f"{context} frame is outside the candidate range")
    path_text = _nonblank(row.get("absolute_path"), f"{context} frame path")
    path = Path(path_text)
    if not path.is_absolute() or not path.is_file():
        _fail(f"{context} frame path is not an absolute existing file")
    digest = _sha(row.get("bytes_sha256"), f"{context} frame SHA")
    if sha256_file(path) != digest:
        _fail(f"{context} frame bytes changed")
    return {"index": index, "time_seconds": timestamp, "absolute_path": str(path), "bytes_sha256": digest}


def _validate_picture_repair(value: Any, *, duplicate_timeline_id: str, timeline_item_id: str, context: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != REPAIR_KEYS:
        _fail(f"{context} picture repair shape is not closed")
    if value.get("status") not in {"checked_no_change", "repaired", "unresolved_rejected"} or value.get("verification_status") != "verified":
        _fail(f"{context} picture repair is not verified")
    if value.get("duplicate_timeline_id") != duplicate_timeline_id or value.get("timeline_item_id") != timeline_item_id:
        _fail(f"{context} picture repair identity mismatch")
    _nonblank(value.get("marker_id"), f"{context} repair marker")
    for field in ("transform_before", "crop_before", "transform_after", "crop_after"):
        if not isinstance(value.get(field), dict):
            _fail(f"{context} {field} must be an object")
    if value["status"] == "checked_no_change" and (
        value["transform_before"] != value["transform_after"] or value["crop_before"] != value["crop_after"]
    ):
        _fail(f"{context} no-change repair modified picture geometry")
    if value["status"] == "unresolved_rejected" and (
        value["transform_before"] != value["transform_after"] or value["crop_before"] != value["crop_after"]
    ):
        _fail(f"{context} unresolved repair modified picture geometry")
    if value["status"] == "repaired" and value["transform_before"] == value["transform_after"] and value["crop_before"] == value["crop_after"]:
        _fail(f"{context} repaired receipt contains no geometry change")
    receipt_sha = _sha(value.get("receipt_sha256"), f"{context} repair receipt")
    unsigned = {key: item for key, item in value.items() if key != "receipt_sha256"}
    if canonical_sha256(unsigned) != receipt_sha:
        _fail(f"{context} picture repair receipt SHA mismatch")
    return dict(value)


def validate_candidate_review_workspace_receipt(receipt: Any, review_plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(receipt, dict) or set(receipt) != WORKSPACE_KEYS:
        _fail("candidate review workspace receipt shape is not closed")
    if receipt.get("schema_version") != SCHEMA_VERSION or receipt.get("kind") != "candidate_review_workspace_receipt" or receipt.get("status") != "repaired_frames_verified":
        _fail("candidate review workspace receipt is not complete")
    _nonblank(receipt.get("run_id"), "workspace run_id")
    _sha(receipt.get("manifest_sha256"), "workspace manifest SHA")
    identity = receipt.get("review_workspace")
    if not isinstance(identity, dict) or set(identity) != WORKSPACE_IDENTITY_KEYS:
        _fail("candidate review workspace identity shape is not closed")
    for key in WORKSPACE_IDENTITY_KEYS:
        _nonblank(identity.get(key), f"workspace {key}")
    if identity["original_timeline_id"] == identity["duplicate_timeline_id"] or identity["original_timeline_name"] == identity["duplicate_timeline_name"]:
        _fail("candidate review workspace must be a distinct duplicate timeline")

    plan_batches = review_plan.get("batches") if isinstance(review_plan, dict) else None
    receipt_batches = receipt.get("batches")
    if not isinstance(plan_batches, list) or not isinstance(receipt_batches, list) or len(plan_batches) != len(receipt_batches) or not plan_batches:
        _fail("candidate review workspace does not cover the review plan batches")
    for batch_position, (planned, actual) in enumerate(zip(plan_batches, receipt_batches), 1):
        if not isinstance(planned, dict) or not isinstance(actual, dict) or set(actual) != WORKSPACE_BATCH_KEYS:
            _fail(f"workspace batch {batch_position} shape is invalid")
        if actual.get("batch_id") != planned.get("batch_id"):
            _fail("candidate review workspace batch order changed")
        planned_targets = planned.get("targets")
        candidate_rows = actual.get("candidates")
        if not isinstance(planned_targets, list) or not isinstance(candidate_rows, list) or len(planned_targets) != len(candidate_rows):
            _fail("candidate review workspace candidate coverage is incomplete")
        for target, row in zip(planned_targets, candidate_rows):
            if not isinstance(target, dict) or not isinstance(row, dict) or set(row) != WORKSPACE_CANDIDATE_KEYS:
                _fail("candidate review workspace candidate shape is invalid")
            if row.get("candidate_id") != target.get("candidate_id") or row.get("slot_id") != target.get("slot_id"):
                _fail("candidate review workspace candidate order or identity changed")
            if row.get("source_start_seconds") != target.get("source_start_seconds") or row.get("source_end_seconds") != target.get("source_end_seconds"):
                _fail("candidate review workspace source range changed")
            for integer_key in ("track_index", "item_index"):
                integer = row.get(integer_key)
                if isinstance(integer, bool) or not isinstance(integer, int) or integer < (1 if integer_key == "track_index" else 0):
                    _fail(f"candidate review workspace {integer_key} is invalid")
            timeline_item_id = _nonblank(row.get("timeline_item_id"), "workspace timeline item id")
            _nonblank(row.get("media_pool_item_id"), "workspace media pool item id")
            repair = _validate_picture_repair(
                row.get("picture_repair"),
                duplicate_timeline_id=identity["duplicate_timeline_id"],
                timeline_item_id=timeline_item_id,
                context=f"candidate {target['candidate_id']}",
            )
            frames = row.get("frames")
            if not isinstance(frames, list) or not frames:
                _fail("candidate review workspace needs repaired frames for every candidate")
            normalized_frames = [
                _validate_frame(
                    frame,
                    source_start=float(target["source_start_seconds"]),
                    source_end=float(target["source_end_seconds"]),
                    context=f"candidate {target['candidate_id']}",
                )
                for frame in frames
            ]
            if [frame["index"] for frame in normalized_frames] != list(range(1, len(normalized_frames) + 1)):
                _fail("candidate review workspace frame indices must be contiguous and ordered")
            if any(current["time_seconds"] <= previous["time_seconds"] for previous, current in zip(normalized_frames, normalized_frames[1:])):
                _fail("candidate review workspace frame times must be strictly increasing")
            row["picture_repair"] = repair
            row["frames"] = normalized_frames
    return receipt


def build_candidate_vision_plan(review_plan: dict[str, Any], workspace_receipt: dict[str, Any]) -> dict[str, Any]:
    receipt = validate_candidate_review_workspace_receipt(workspace_receipt, review_plan)
    workspace_batches = {batch["batch_id"]: batch for batch in receipt["batches"]}
    batches: list[dict[str, Any]] = []
    total = 0
    for target_batch in review_plan["batches"]:
        workspace_batch = workspace_batches[target_batch["batch_id"]]
        rows_by_id = {row["candidate_id"]: row for row in workspace_batch["candidates"]}
        tasks: list[dict[str, Any]] = []
        for target in target_batch["targets"]:
            row = rows_by_id[target["candidate_id"]]
            repair = row["picture_repair"]
            task = {
                "candidate_id": target["candidate_id"],
                "slot_id": target["slot_id"],
                "candidate_set_rank": target["candidate_set_rank"],
                "clip_id": target["clip_id"],
                "source_sha256": target["source_sha256"],
                "source_start_seconds": target["source_start_seconds"],
                "source_end_seconds": target["source_end_seconds"],
                "duplicate_timeline_id": receipt["review_workspace"]["duplicate_timeline_id"],
                "timeline_item_id": row["timeline_item_id"],
                "picture_repair_status": repair["status"],
                "picture_repair_marker_id": repair["marker_id"],
                "picture_repair_receipt_sha256": repair["receipt_sha256"],
                "frames": [dict(frame) for frame in row["frames"]],
            }
            tasks.append(task)
        batches.append({
            "batch_id": target_batch["batch_id"],
            "batch_size": len(tasks),
            "is_tail_batch": target_batch["is_tail_batch"],
            "candidate_ids": [task["candidate_id"] for task in tasks],
            "candidates": tasks,
        })
        total += len(tasks)
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": receipt["run_id"],
        "manifest_sha256": receipt["manifest_sha256"],
        "total_candidates": total,
        "batch_count": len(batches),
        "batches": batches,
    }


def validate_candidate_vision_plan(plan: Any, review_plan: dict[str, Any], workspace_receipt: dict[str, Any]) -> dict[str, Any]:
    expected = build_candidate_vision_plan(review_plan, workspace_receipt)
    if not isinstance(plan, dict) or set(plan) != PLAN_KEYS or plan != expected:
        _fail("candidate vision plan does not match the current repaired workspace")
    for batch in plan["batches"]:
        if set(batch) != BATCH_KEYS or batch["batch_size"] != len(batch["candidates"]):
            _fail("candidate vision batch shape is invalid")
        if batch["candidate_ids"] != [row["candidate_id"] for row in batch["candidates"]]:
            _fail("candidate vision batch identities are not ordered")
        size = batch["batch_size"]
        if size < 1 or size > MAX_BATCH_SIZE or (size < MIN_NORMAL_BATCH_SIZE and not batch["is_tail_batch"]):
            _fail("candidate vision batch size is invalid")
        for task in batch["candidates"]:
            if set(task) != CANDIDATE_TASK_KEYS:
                _fail("candidate vision task shape is not closed")
    return plan


def _task_by_id(plan: dict[str, Any], candidate_id: str) -> dict[str, Any]:
    matches = [
        row
        for batch in plan["batches"]
        for row in batch["candidates"]
        if row["candidate_id"] == candidate_id
    ]
    if len(matches) != 1:
        _fail("candidate model output binding is missing or ambiguous")
    return matches[0]


def bind_candidate_model_output(plan: dict[str, Any], candidate_id: str, model_output: Any) -> tuple[dict[str, Any], dict[str, str]]:
    task = _task_by_id(plan, candidate_id)
    frame_ids = [candidate_frame_id(candidate_id, frame["index"]) for frame in task["frames"]]
    semantic = validate_candidate_model_output(model_output, frame_ids, context=f"candidate {candidate_id}")
    analysis = {
        "audio_status": "audio_not_reviewed",
        "frames": [
            {"index": frame["index"], "read": True, "observation": read["observation"]}
            for frame, read in zip(task["frames"], semantic["frame_reads"])
        ],
        "shots": [
            {
                "shot_id": candidate_id,
                "frame_indices": [frame["index"] for frame in task["frames"]],
                **{field: semantic[field] for field in VISUAL_FIELDS},
            }
        ],
        "slot_reasoning": semantic["slot_reasoning"],
        "transition_notes": semantic["transition_notes"],
    }
    return {"semantic": semantic, "analysis": analysis}, dict(semantic["claims"])


def _output_rows(rows: Any, plan: dict[str, Any], label: str) -> list[dict[str, Any]]:
    tasks = [row for batch in plan["batches"] for row in batch["candidates"]]
    if not isinstance(rows, list) or len(rows) != len(tasks):
        _fail(f"{label} coverage is incomplete")
    normalized: list[dict[str, Any]] = []
    for expected, row in zip(tasks, rows):
        if not isinstance(row, dict) or set(row) != {"candidate_id", "output"} or row.get("candidate_id") != expected["candidate_id"]:
            _fail(f"{label} order or identity changed")
        frame_ids = [candidate_frame_id(expected["candidate_id"], frame["index"]) for frame in expected["frames"]]
        normalized.append({
            "candidate_id": expected["candidate_id"],
            "output": validate_candidate_model_output(row["output"], frame_ids, context=f"{label} candidate {expected['candidate_id']}"),
        })
    return normalized


def validate_candidate_result_payload(
    generator_outputs: Any,
    reviewer_outputs: Any,
    plan: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    generated = _output_rows(generator_outputs, plan, "generator outputs")
    reviewed = _output_rows(reviewer_outputs, plan, "blind review outputs")
    conflicts: list[dict[str, str]] = []
    for left, right in zip(generated, reviewed):
        conflicts.extend(compare_candidate_claims(left["candidate_id"], left["output"]["claims"], right["output"]["claims"]))
        if left["output"]["decision"] != right["output"]["decision"]:
            conflicts.append({
                "candidate_id": left["candidate_id"],
                "kind": "hard",
                "field": "decision",
                "generator": left["output"]["decision"],
                "reviewer": right["output"]["decision"],
            })
    encoded = json.dumps([generated, reviewed, conflicts], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_RESULT_BYTES:
        _fail("candidate vision result exceeds the size cap")
    return generated, reviewed, conflicts


def _candidate_is_eligible(task: dict[str, Any], generator: dict[str, Any], reviewer: dict[str, Any], conflicts: list[dict[str, str]]) -> bool:
    if task["picture_repair_status"] == "unresolved_rejected" or conflicts or generator["decision"] != "accepted" or reviewer["decision"] != "accepted":
        return False
    for output in (generator, reviewer):
        claims = output["claims"]
        if claims["severe_quality_issue"] != "absent":
            return False
        if claims["orientation"] != "normal" or claims["mirror"] != "none" or claims["border_fit"] != "ok":
            return False
    return True


def _overlaps_selected(task: dict[str, Any], selected: list[dict[str, Any]]) -> bool:
    for other in selected:
        if task["candidate_id"] == other["candidate_id"]:
            return True
        if task["source_sha256"] == other["source_sha256"] and (
            task["source_start_seconds"] < other["source_end_seconds"]
            and other["source_start_seconds"] < task["source_end_seconds"]
        ):
            return True
    return False


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    temporary = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def assemble_candidate_review_bundle(
    *,
    review_plan: dict[str, Any],
    workspace_receipt: dict[str, Any],
    vision_plan: dict[str, Any],
    generator_outputs: Any,
    reviewer_outputs: Any,
    output_directory: str | Path,
    reviewer_model_id: str,
    reviewer_model_revision: str,
) -> dict[str, Any]:
    plan = validate_candidate_vision_plan(vision_plan, review_plan, workspace_receipt)
    generated, reviewed, conflicts = validate_candidate_result_payload(generator_outputs, reviewer_outputs, plan)
    generated_by_id = {row["candidate_id"]: row["output"] for row in generated}
    reviewed_by_id = {row["candidate_id"]: row["output"] for row in reviewed}
    conflicts_by_id: dict[str, list[dict[str, str]]] = {}
    for conflict in conflicts:
        conflicts_by_id.setdefault(conflict["candidate_id"], []).append(conflict)

    targets = [row for batch in review_plan["batches"] for row in batch["targets"]]
    tasks = {row["candidate_id"]: row for batch in plan["batches"] for row in batch["candidates"]}
    targets_by_slot: dict[str, list[dict[str, Any]]] = {}
    for target in targets:
        targets_by_slot.setdefault(target["slot_id"], []).append(target)
    required_by_slot = {row["slot_id"]: bool(row["required"]) for row in review_plan.get("coverage", [])}

    selected_ids: set[str] = set()
    selected_tasks: list[dict[str, Any]] = []
    slot_order = [row["slot_id"] for row in review_plan.get("coverage", [])]
    slot_order.extend(slot_id for slot_id in targets_by_slot if slot_id not in slot_order)
    for slot_id in slot_order:
        if slot_id not in targets_by_slot:
            continue
        ordered = sorted(targets_by_slot[slot_id], key=lambda row: (row["candidate_set_rank"], row["candidate_id"]))
        for target in ordered:
            candidate_id = target["candidate_id"]
            task = tasks[candidate_id]
            if _candidate_is_eligible(task, generated_by_id[candidate_id], reviewed_by_id[candidate_id], conflicts_by_id.get(candidate_id, [])) and not _overlaps_selected(task, selected_tasks):
                selected_ids.add(candidate_id)
                selected_tasks.append(task)
                break

    gap_id_by_slot: dict[str, str] = {}
    for slot_id, slot_targets in targets_by_slot.items():
        if required_by_slot.get(slot_id, True) and not any(row["candidate_id"] in selected_ids for row in slot_targets):
            first = min(slot_targets, key=lambda row: (row["candidate_set_rank"], row["candidate_id"]))
            gap_id_by_slot[slot_id] = first["candidate_id"]

    output_root = Path(output_directory).expanduser().resolve()
    batches_out: list[dict[str, Any]] = []
    for target_batch in review_plan["batches"]:
        batch_results: list[dict[str, Any]] = []
        batch_manifests: dict[str, dict[str, Any]] = {}
        for target in target_batch["targets"]:
            candidate_id = target["candidate_id"]
            task = tasks[candidate_id]
            generator = generated_by_id[candidate_id]
            reviewer = reviewed_by_id[candidate_id]
            candidate_conflicts = conflicts_by_id.get(candidate_id, [])
            if candidate_id in selected_ids:
                frame_manifest = build_candidate_frame_manifest(
                    target,
                    frame_paths=[frame["absolute_path"] for frame in task["frames"]],
                    frame_times=[frame["time_seconds"] for frame in task["frames"]],
                    frame_origin="resolve_rendered_repaired",
                    use_context="production_accepted",
                    resolve_binding={
                        "duplicate_timeline_id": task["duplicate_timeline_id"],
                        "timeline_item_id": task["timeline_item_id"],
                        "picture_repair_marker_id": task["picture_repair_marker_id"],
                        "picture_repair_receipt_sha256": task["picture_repair_receipt_sha256"],
                    },
                )
                bound, _ = bind_candidate_model_output(plan, candidate_id, generator)
                analysis = bound["analysis"]
                quality_path = output_root / "quality" / f"{candidate_id}.json"
                quality_value = {
                    "status": "verified",
                    "passed": True,
                    "manifest_sha256": frame_manifest["candidate_frame_manifest_sha256"],
                    "analysis_sha256": canonical_sha256(analysis),
                    "frame_count": len(task["frames"]),
                    "reviewer_model_id": reviewer_model_id,
                    "reviewer_model_revision": reviewer_model_revision,
                    "blind_review_claims": reviewer["claims"],
                    "hard_conflict_count": len(candidate_conflicts),
                }
                _write_json(quality_path, quality_value)
                quality = build_quality_artifact(frame_manifest, analysis, sidecar_path=str(quality_path))
                result = build_candidate_review_result(
                    target,
                    frame_manifest,
                    analysis,
                    quality_artifact=quality,
                    reviewer="local_qwen_gemma_review",
                )
                batch_manifests[candidate_id] = frame_manifest
            elif gap_id_by_slot.get(target["slot_id"]) == candidate_id:
                reason = "required slot has no candidate that passed repaired-frame Qwen/Gemma review"
                result = build_candidate_review_result(target, None, status="blocking_gap", reason=reason)
            else:
                if candidate_conflicts:
                    reason = "Qwen/Gemma hard conflict: " + ", ".join(sorted({row["field"] for row in candidate_conflicts}))
                elif generator["decision"] == "rejected" or reviewer["decision"] == "rejected":
                    reason = generator["decision_reason"] if generator["decision"] == "rejected" else reviewer["decision_reason"]
                elif not _candidate_is_eligible(task, generator, reviewer, []):
                    reason = "repaired-frame quality or geometry gate did not pass"
                else:
                    reason = "higher-ranked non-duplicate candidate selected for this slot"
                result = build_candidate_review_result(target, None, status="rejected", reason=reason)
            batch_results.append(result)
        batches_out.append({
            "review_target": target_batch,
            "review_results": batch_results,
            "manifests": batch_manifests,
        })
    return {"schema_version": 1, "batches": batches_out}


__all__ = [
    "BUNDLE_FILENAME",
    "CandidateVisionPlanError",
    "JOB_KIND",
    "MODEL_CLAIM_FIELDS",
    "MODEL_CLAIM_KEYS",
    "MODEL_CLAIM_VALUES",
    "RESULT_FILENAME",
    "VISUAL_FIELDS",
    "assemble_candidate_review_bundle",
    "bind_candidate_model_output",
    "build_candidate_vision_plan",
    "candidate_frame_id",
    "candidate_model_output_schema",
    "compare_candidate_claims",
    "validate_candidate_model_output",
    "validate_candidate_result_payload",
    "validate_candidate_review_workspace_receipt",
    "validate_candidate_vision_plan",
]
