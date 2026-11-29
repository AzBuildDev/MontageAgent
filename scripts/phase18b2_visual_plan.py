"""Closed Phase 18B2 before/after visual-review contracts.

This module binds exactly two Resolve-rendered frames to each timeline item.
It deliberately produces review evidence only; it cannot mint a visual-QC
receipt or a ``verified`` production state.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
JOB_KIND = "phase18b2_before_after_review"
RESULT_FILENAME = "phase18b2_local_visual_result.json"
QWEN_MODEL_ID = "mlx-community/Qwen3.5-9B-MLX-4bit"
QWEN_MODEL_REVISION = "938d8919941c6e7efd3c7150eff7fe9d12afa631"
GEMMA_MODEL_ID = "mlx-community/gemma-4-12B-it-4bit"
GEMMA_MODEL_REVISION = "73bcf09092aa277861d5a191b989b666f7f32e8f"

FRAME_KEYS = frozenset(("frame_id", "phase", "path", "sha256", "size", "time_seconds"))
ITEM_KEYS = frozenset(("timeline_item_id", "frames"))
PLAN_KEYS = frozenset(("schema_version", "job_kind", "run_id", "duplicate_timeline_id", "grade_execution_receipt_sha256", "total_items", "items"))
READ_VISUAL_FIELDS = ("hdr_highlights", "blacks_whites", "skin_tones", "saturation", "geometry")
READ_KEYS = frozenset(("frame_id", "phase", "observation", *READ_VISUAL_FIELDS))
COMPARISON_FIELDS = ("hdr_highlights", "blacks_whites", "skin_tones", "saturation", "geometry", "overall")
CLAIM_FIELDS = ("clipped_highlights", "crushed_blacks", "skin_tone_issue", "saturation_issue", "geometry_change")
OUTPUT_KEYS = frozenset(("frame_reads", "comparison", "claims"))
CLAIM_VALUES = frozenset(("present", "absent", "unknown"))
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_PLACEHOLDER_RE = re.compile(r"\b(?:placeholder|todo|tbd|same as (?:before|after)|not reviewed|not analyzed)\b", re.IGNORECASE)
_AUDIO_CLAIM_RE = re.compile(
    r"\b(?:silent|silence|dialogue|voice|speaker|music|soundtrack|audio|ambient sound|room tone)\b",
    re.IGNORECASE,
)
_GENERIC_PROSE = frozenset(
    (
        "frame",
        "image",
        "before frame",
        "after frame",
        "looks good",
        "no issue",
        "unchanged",
        "unknown",
    )
)


class Phase18B2VisualPlanError(ValueError):
    pass


def _fail(message: str) -> None:
    raise Phase18B2VisualPlanError(message)


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text(value: Any, label: str, *, minimum: int = 1) -> str:
    if not isinstance(value, str) or len(value.strip()) < minimum:
        _fail(f"{label} is required")
    return value.strip()


def _frame(value: Any, expected_phase: str, item_id: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != FRAME_KEYS:
        _fail(f"{item_id} {expected_phase} frame identity is not closed")
    if value.get("phase") != expected_phase:
        _fail(f"{item_id} frames must be ordered before then after")
    frame_id = _text(value.get("frame_id"), f"{item_id} {expected_phase} frame_id")
    path_value = _text(value.get("path"), f"{item_id} {expected_phase} path")
    path = Path(path_value)
    if not path.is_absolute() or not path.is_file():
        _fail(f"{item_id} {expected_phase} path must be an existing absolute file")
    sha = value.get("sha256")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or _sha_file(path) != sha:
        _fail(f"{item_id} {expected_phase} frame sha256 is stale")
    size = value.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0 or path.stat().st_size != size:
        _fail(f"{item_id} {expected_phase} frame size is stale")
    time_seconds = value.get("time_seconds")
    if isinstance(time_seconds, bool) or not isinstance(time_seconds, (int, float)) or not math.isfinite(float(time_seconds)) or float(time_seconds) < 0:
        _fail(f"{item_id} {expected_phase} time_seconds is invalid")
    return {**value, "frame_id": frame_id, "path": str(path.resolve()), "time_seconds": float(time_seconds)}


def validate_plan(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != PLAN_KEYS:
        _fail("Phase18B2 visual plan shape is not closed")
    if value.get("schema_version") != SCHEMA_VERSION or value.get("job_kind") != JOB_KIND:
        _fail("Phase18B2 visual plan version or kind is unsupported")
    for key in ("run_id", "duplicate_timeline_id"):
        _text(value.get(key), key)
    receipt_sha = value.get("grade_execution_receipt_sha256")
    if not isinstance(receipt_sha, str) or not SHA_RE.fullmatch(receipt_sha):
        _fail("grade_execution_receipt_sha256 is invalid")
    items = value.get("items")
    if not isinstance(items, list) or not items or value.get("total_items") != len(items):
        _fail("Phase18B2 visual plan item coverage is invalid")
    normalized_items: list[dict[str, Any]] = []
    item_ids: set[str] = set()
    frame_ids: set[str] = set()
    paths: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict) or set(raw) != ITEM_KEYS:
            _fail("Phase18B2 visual item shape is not closed")
        item_id = _text(raw.get("timeline_item_id"), "timeline_item_id")
        if item_id in item_ids:
            _fail("duplicate timeline_item_id is forbidden")
        item_ids.add(item_id)
        frames = raw.get("frames")
        if not isinstance(frames, list) or len(frames) != 2:
            _fail(f"{item_id} must contain exactly one before and one after frame")
        bound = [_frame(frames[0], "before", item_id), _frame(frames[1], "after", item_id)]
        if bound[0]["time_seconds"] != bound[1]["time_seconds"]:
            _fail(f"{item_id} before/after frames must represent the same timeline time")
        for frame in bound:
            if frame["frame_id"] in frame_ids or frame["path"] in paths:
                _fail("duplicate frame identity or path is forbidden")
            frame_ids.add(frame["frame_id"])
            paths.add(frame["path"])
        normalized_items.append({"timeline_item_id": item_id, "frames": bound})
    return {**value, "items": normalized_items}


def build_plan(*, run_id: str, duplicate_timeline_id: str, grade_execution_receipt_sha256: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    return validate_plan({
        "schema_version": SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "run_id": run_id,
        "duplicate_timeline_id": duplicate_timeline_id,
        "grade_execution_receipt_sha256": grade_execution_receipt_sha256,
        "total_items": len(items),
        "items": items,
    })


def model_output_schema(frame_ids: list[str]) -> dict[str, Any]:
    if len(frame_ids) != 2 or len(set(frame_ids)) != 2 or any(not isinstance(value, str) or not value for value in frame_ids):
        _fail("Phase18B2 model schema requires two unique frame identities")
    read_properties = {
        "frame_id": {"type": "string", "enum": frame_ids},
        "phase": {"type": "string", "enum": ["before", "after"]},
        "observation": {"type": "string", "minLength": 24},
        **{field: {"type": "string", "minLength": 12} for field in READ_VISUAL_FIELDS},
    }
    return {
        "type": "object", "additionalProperties": False, "required": sorted(OUTPUT_KEYS),
        "properties": {
            "frame_reads": {
                "type": "array",
                "minItems": 2,
                "maxItems": 2,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": sorted(READ_KEYS),
                    "properties": read_properties,
                },
            },
            "comparison": {"type": "object", "additionalProperties": False, "required": list(COMPARISON_FIELDS), "properties": {key: {"type": "string", "minLength": 12} for key in COMPARISON_FIELDS}},
            "claims": {"type": "object", "additionalProperties": False, "required": list(CLAIM_FIELDS), "properties": {key: {"enum": sorted(CLAIM_VALUES)} for key in CLAIM_FIELDS}},
        },
    }


def _normalized(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", text.casefold())


def _prose(value: Any, label: str, *, minimum: int) -> str:
    text = _text(value, label, minimum=minimum)
    normalized = _normalized(text)
    if _PLACEHOLDER_RE.search(text) or normalized in {_normalized(item) for item in _GENERIC_PROSE}:
        _fail(f"{label} is placeholder or generic prose")
    if _AUDIO_CLAIM_RE.search(text):
        _fail(f"{label} makes an audio claim from still frames")
    return text


def validate_model_output(value: Any, frame_ids: list[str], *, context: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != OUTPUT_KEYS:
        _fail(f"{context} output shape is not closed")
    reads = value.get("frame_reads")
    if not isinstance(reads, list) or len(reads) != 2:
        _fail(f"{context} must read exactly two frames")
    normalized_reads: list[dict[str, str]] = []
    for index, (row, frame_id, phase) in enumerate(zip(reads, frame_ids, ("before", "after"))):
        if not isinstance(row, dict) or set(row) != READ_KEYS or row.get("frame_id") != frame_id or row.get("phase") != phase:
            _fail(f"{context} frame reads are missing, duplicated, or out of order")
        normalized_read = {
            "frame_id": frame_id,
            "phase": phase,
            "observation": _prose(row.get("observation"), f"{context} frame {index} observation", minimum=24),
        }
        for field in READ_VISUAL_FIELDS:
            normalized_read[field] = _prose(row.get(field), f"{context} frame {index} {field}", minimum=12)
        read_fingerprints = [_normalized(normalized_read[field]) for field in ("observation", *READ_VISUAL_FIELDS)]
        if len(set(read_fingerprints)) != len(read_fingerprints):
            _fail(f"{context} frame {index} repeats template prose across visual fields")
        normalized_reads.append(normalized_read)
    before_signature = _normalized("|".join(normalized_reads[0][field] for field in ("observation", *READ_VISUAL_FIELDS)))
    after_signature = _normalized("|".join(normalized_reads[1][field] for field in ("observation", *READ_VISUAL_FIELDS)))
    if before_signature == after_signature:
        _fail(f"{context} repeated before/after observation is template-like")
    comparison = value.get("comparison")
    if not isinstance(comparison, dict) or set(comparison) != set(COMPARISON_FIELDS):
        _fail(f"{context} comparison coverage is incomplete")
    normalized_comparison = {key: _prose(comparison[key], f"{context} {key}", minimum=12) for key in COMPARISON_FIELDS}
    if len({_normalized(text) for text in normalized_comparison.values()}) != len(COMPARISON_FIELDS):
        _fail(f"{context} comparison is template-like")
    claims = value.get("claims")
    if not isinstance(claims, dict) or set(claims) != set(CLAIM_FIELDS) or any(claims[key] not in CLAIM_VALUES for key in CLAIM_FIELDS):
        _fail(f"{context} closed claims are invalid")
    return {"frame_reads": normalized_reads, "comparison": normalized_comparison, "claims": dict(claims)}


def compare_outputs(item_id: str, generated: dict[str, Any], reviewed: dict[str, Any]) -> list[dict[str, str]]:
    conflicts: list[dict[str, str]] = []
    for field in CLAIM_FIELDS:
        left, right = generated["claims"][field], reviewed["claims"][field]
        if left != "unknown" and right != "unknown" and left != right:
            conflicts.append({"timeline_item_id": item_id, "field": field, "generator": left, "reviewer": right})
    return conflicts


def reject_cross_item_templates(rows: list[dict[str, Any]], label: str) -> None:
    seen: dict[str, str] = {}
    for row in rows:
        item_id, output = row["timeline_item_id"], row["output"]
        prose = "|".join(
            text
            for read in output["frame_reads"]
            for text in (read["observation"], *(read[field] for field in READ_VISUAL_FIELDS))
        ) + "|" + "|".join(output["comparison"].values())
        # Model-written item/frame labels and counters cannot make repeated prose unique.
        for identity in (item_id, *(read["frame_id"] for read in output["frame_reads"])):
            prose = re.sub(re.escape(identity), "", prose, flags=re.IGNORECASE)
        signature = re.sub(r"\d+", "", _normalized(prose))
        if signature in seen:
            _fail(f"{label} repeats a normalized template for {seen[signature]} and {item_id}")
        seen[signature] = item_id


__all__ = [name for name in globals() if name.startswith(("build_", "validate_", "compare_", "reject_")) or name in {"Phase18B2VisualPlanError", "JOB_KIND", "RESULT_FILENAME", "QWEN_MODEL_ID", "QWEN_MODEL_REVISION", "GEMMA_MODEL_ID", "GEMMA_MODEL_REVISION", "SCHEMA_VERSION"}]
