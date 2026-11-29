"""Deterministic contract and conflict rules for native-video v7.

This module is deliberately independent from the v6 frame tables.  Model
output is treated as untrusted text: parsing, range checks, source identity,
and machine-review state are deterministic Python decisions.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable


SCHEMA_VERSION = "native-video-v7-contract-2-final-gates"
CONFLICT_POLICY_VERSION = "native-video-v7-review-3-canonical-scene-timed-aggregate"
REQUIRED_KEYS = {
    "summary",
    "subjects",
    "actions",
    "scene",
    "temporal_segments",
    "composition",
    "camera_movement",
    "lighting",
    "visible_text",
    "quality_issues",
    "best_moments",
    "editorial_uses",
    "audio_status",
    "uncertainties",
}
SCENE_KEYS = {"setting", "indoor_outdoor", "day_night", "weather"}
COMPOSITION_KEYS = {"shot_scale", "camera_angle", "framing", "depth"}
MOVEMENT_KEYS = {"type", "start_seconds", "end_seconds", "direction", "evidence", "confidence"}

REPORT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "subjects": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
        "actions": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
        "scene": {
            "type": "object",
            "properties": {
                "setting": {"type": "string"},
                "indoor_outdoor": {"type": "string"},
                "day_night": {"type": "string"},
                "weather": {"type": "string"},
            },
            "required": sorted(SCENE_KEYS),
            "additionalProperties": False,
        },
        "temporal_segments": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "visible_event": {"type": "string"},
                    "subjects": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
                    "actions": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "required": [
                    "start_seconds",
                    "end_seconds",
                    "visible_event",
                    "subjects",
                    "actions",
                    "confidence",
                ],
                "additionalProperties": False,
            },
        },
        "composition": {
            "type": "object",
            "properties": {
                "shot_scale": {"type": "string"},
                "camera_angle": {"type": "string"},
                "framing": {"type": "string"},
                "depth": {"type": "string"},
            },
            "required": sorted(COMPOSITION_KEYS),
            "additionalProperties": False,
        },
        "camera_movement": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "direction": {"type": "string"},
                    "evidence": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "required": sorted(MOVEMENT_KEYS),
                "additionalProperties": False,
            },
        },
        "lighting": {"type": "array", "maxItems": 5},
        "visible_text": {"type": "array", "maxItems": 5},
        "quality_issues": {"type": "array", "maxItems": 5},
        "best_moments": {"type": "array", "maxItems": 5},
        "editorial_uses": {"type": "array", "maxItems": 5},
        "audio_status": {"type": "string", "enum": ["audio_not_reviewed"]},
        "uncertainties": {"type": "array", "maxItems": 5},
    },
    "required": sorted(REQUIRED_KEYS),
    "additionalProperties": False,
}


class ContractError(ValueError):
    """Raised when a model response cannot be accepted by the v7 contract."""


@dataclass(frozen=True)
class ParsedResponse:
    report: dict[str, Any]
    wrapper: str
    raw_sha256: str


@dataclass(frozen=True)
class Conflict:
    kind: str
    field: str
    detail: str


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def json_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _unwrap_json(raw_text: str) -> tuple[str, str]:
    text = raw_text.strip()
    if not text:
        raise ContractError("empty model response")
    if text.startswith("```"):
        match = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", text, flags=re.DOTALL | re.IGNORECASE)
        if not match:
            raise ContractError("malformed markdown JSON fence")
        return match.group(1).strip(), "markdown_json_fence"
    if text.startswith("{") and text.endswith("}"):
        return text, "none"
    raise ContractError("response contains text outside a JSON object")


def parse_response(raw_text: str) -> ParsedResponse:
    json_text, wrapper = _unwrap_json(raw_text)
    try:
        value = json.loads(json_text)
    except json.JSONDecodeError as exc:
        # MLX can occasionally omit the quote before this one fixed terminal
        # key.  Repair only that exact, unambiguous typo and expose the repair
        # in wrapper metadata; all other malformed output remains rejected.
        repaired, count = re.subn(
            r'("audio_status"\s*:\s*"[^"]*"\s*,\s*)"uncertainties\s*:\s*\[\]\s*\}',
            r'\1"uncertainties":[]}',
            json_text,
        )
        if count != 1:
            raise ContractError(f"invalid JSON: {exc.msg}") from exc
        try:
            value = json.loads(repaired)
            wrapper = f"{wrapper}+syntactic_repair_uncertainties_key"
        except json.JSONDecodeError:
            raise ContractError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise ContractError("top-level JSON value must be an object")
    return ParsedResponse(report=value, wrapper=wrapper, raw_sha256=hashlib.sha256(raw_text.encode("utf-8")).hexdigest())


def _finite_number(value: Any, path: str, errors: list[str]) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        errors.append(f"{path} must be a finite number")
        return None
    return float(value)


def _range_object(item: Any, path: str, duration: float, errors: list[str]) -> None:
    if not isinstance(item, dict):
        errors.append(f"{path} must be an object")
        return
    start = _finite_number(item.get("start_seconds"), f"{path}.start_seconds", errors)
    end = _finite_number(item.get("end_seconds"), f"{path}.end_seconds", errors)
    if start is not None and end is not None:
        if start < 0 or end < 0 or start > end or end > duration + 1e-6:
            errors.append(f"{path} range {start}..{end} is outside 0..{duration}")


PLACEHOLDER_VALUES = {"short", "event", "placeholder"}


def _reject_placeholder(value: Any, path: str, errors: list[str], *, required: bool = False) -> None:
    if not isinstance(value, str):
        if required:
            errors.append(f"{path} must be a non-empty string")
        return
    normalized = value.strip().lower()
    if required and not normalized:
        errors.append(f"{path} must be a non-empty string")
    if normalized in PLACEHOLDER_VALUES:
        errors.append(f"{path} uses forbidden placeholder {normalized!r}")


def _validate_segment_coverage(
    segments: list[Any],
    duration: float,
    errors: list[str],
    *,
    max_temporal_segments: int | None,
) -> None:
    if not segments or any(not isinstance(item, dict) for item in segments):
        return
    ranges: list[tuple[float, float]] = []
    for item in segments:
        start = item.get("start_seconds")
        end = item.get("end_seconds")
        if isinstance(start, (int, float)) and not isinstance(start, bool) and math.isfinite(start) and isinstance(end, (int, float)) and not isinstance(end, bool) and math.isfinite(end):
            ranges.append((float(start), float(end)))
    if len(ranges) != len(segments):
        return
    if max_temporal_segments is not None and len(segments) > max_temporal_segments:
        errors.append(f"temporal_segments must contain no more than {max_temporal_segments} segments")
    if abs(ranges[0][0]) > 1e-4:
        errors.append("temporal_segments must start at 0")
    if abs(ranges[-1][1] - duration) > 1e-4:
        errors.append("temporal_segments must end at the chunk duration")
    for index, (start, end) in enumerate(ranges):
        if end <= start + 1e-6:
            errors.append(f"temporal_segments[{index}] must have positive duration")
        if index and start < ranges[index - 1][1] - 1e-4:
            errors.append(f"temporal_segments[{index}] overlaps the previous segment")
        if index and start > ranges[index - 1][1] + 1e-4:
            errors.append(f"temporal_segments[{index}] leaves an unexplained time gap")


def validate_report(
    report: dict[str, Any],
    duration_seconds: float,
    *,
    max_temporal_segments: int | None = 4,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(duration_seconds, (int, float)) or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return ["duration_seconds must be a positive finite number"]
    missing = sorted(REQUIRED_KEYS - report.keys())
    if missing:
        errors.append(f"missing keys: {', '.join(missing)}")
    if set(report) - REQUIRED_KEYS:
        errors.append(f"unexpected keys: {', '.join(sorted(set(report) - REQUIRED_KEYS))}")
    if not isinstance(report.get("summary"), str):
        errors.append("summary must be a string")
    else:
        _reject_placeholder(report["summary"], "summary", errors, required=True)
    for key in ("subjects", "actions", "lighting", "visible_text", "quality_issues", "best_moments", "editorial_uses", "uncertainties"):
        if not isinstance(report.get(key), list):
            errors.append(f"{key} must be an array")
    scene = report.get("scene")
    if not isinstance(scene, dict):
        errors.append("scene must be an object")
    elif not SCENE_KEYS.issubset(scene):
        errors.append("scene is missing required keys")
    composition = report.get("composition")
    if not isinstance(composition, dict):
        errors.append("composition must be an object")
    elif not COMPOSITION_KEYS.issubset(composition):
        errors.append("composition is missing required keys")
    else:
        for key in COMPOSITION_KEYS:
            _reject_placeholder(composition.get(key), f"composition.{key}", errors, required=True)
    segments = report.get("temporal_segments")
    if not isinstance(segments, list) or not segments:
        errors.append("temporal_segments must be a non-empty array")
    else:
        for index, segment in enumerate(segments):
            _range_object(segment, f"temporal_segments[{index}]", float(duration_seconds), errors)
            if isinstance(segment, dict):
                _reject_placeholder(segment.get("visible_event"), f"temporal_segments[{index}].visible_event", errors, required=True)
                confidence = segment.get("confidence")
                if confidence is not None:
                    value = _finite_number(confidence, f"temporal_segments[{index}].confidence", errors)
                    if value is not None and not 0 <= value <= 1:
                        errors.append(f"temporal_segments[{index}].confidence must be 0..1")
        _validate_segment_coverage(
            segments,
            float(duration_seconds),
            errors,
            max_temporal_segments=max_temporal_segments,
        )
    movements = report.get("camera_movement")
    if not isinstance(movements, list):
        errors.append("camera_movement must be an array")
    else:
        for index, movement in enumerate(movements):
            path = f"camera_movement[{index}]"
            if not isinstance(movement, dict):
                errors.append(f"{path} must be an object")
                continue
            if not MOVEMENT_KEYS.issubset(movement):
                errors.append(f"{path} is missing required keys")
            _reject_placeholder(movement.get("evidence"), f"{path}.evidence", errors, required=True)
            _range_object(movement, path, float(duration_seconds), errors)
            confidence = movement.get("confidence")
            if confidence is not None:
                value = _finite_number(confidence, f"{path}.confidence", errors)
                if value is not None and not 0 <= value <= 1:
                    errors.append(f"{path}.confidence must be 0..1")
    if report.get("audio_status") != "audio_not_reviewed":
        errors.append("audio_status must be audio_not_reviewed unless audio was separately analyzed")
    return errors


def require_valid_report(parsed: ParsedResponse, duration_seconds: float) -> ParsedResponse:
    errors = validate_report(parsed.report, duration_seconds)
    if errors:
        raise ContractError("; ".join(errors))
    return parsed


def _normalized(value: Any) -> str:
    return str(value or "").strip().lower().replace("_", " ").replace("-", " ")


def _confidence(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _scene_category(field: str, value: Any) -> str | None:
    text = _normalized(value)
    if not text or text == "unknown":
        return None
    tokens = set(re.findall(r"[a-z]+", text))
    if field == "day_night":
        matches = {
            category
            for category, aliases in {
                "day": ("day", "daytime", "daylight"),
                "night": ("night", "nighttime"),
                "dawn": ("dawn", "sunrise"),
                "dusk": ("dusk", "sunset", "twilight"),
            }.items()
            if any(alias in tokens for alias in aliases)
        }
    else:
        matches = {
            category
            for category, aliases in {
                "indoor": ("indoor", "inside", "interior"),
                "outdoor": ("outdoor", "outside", "exterior"),
                "mixed": ("mixed", "both"),
            }.items()
            if any(alias in tokens for alias in aliases)
        }
    return next(iter(matches)) if len(matches) == 1 else None


def compare_reports(generator: dict[str, Any], reviewer: dict[str, Any], source_sha_generator: str, source_sha_reviewer: str) -> list[Conflict]:
    conflicts: list[Conflict] = []
    if source_sha_generator != source_sha_reviewer:
        conflicts.append(Conflict("hard", "source_sha256", "generator and reviewer source hashes differ"))
    for field in ("indoor_outdoor", "day_night"):
        left = _scene_category(field, generator.get("scene", {}).get(field))
        right = _scene_category(field, reviewer.get("scene", {}).get(field))
        if left is not None and right is not None and left != right:
            conflicts.append(Conflict("hard", f"scene.{field}", f"{left!r} vs {right!r}"))
    left_movement = [m for m in generator.get("camera_movement", []) if isinstance(m, dict)]
    right_movement = [m for m in reviewer.get("camera_movement", []) if isinstance(m, dict)]
    left_dirs = {_normalized(m.get("direction")) for m in left_movement if _confidence(m.get("confidence")) >= 0.5}
    right_dirs = {_normalized(m.get("direction")) for m in right_movement if _confidence(m.get("confidence")) >= 0.5}
    opposite = {("left", "right"), ("right", "left"), ("up", "down"), ("down", "up")}
    if any((left_dir, right_dir) in opposite for left_dir in left_dirs for right_dir in right_dirs):
        conflicts.append(Conflict("hard", "camera_movement.direction", f"{sorted(left_dirs)} vs {sorted(right_dirs)}"))
    return conflicts


def machine_status(generator: dict[str, Any] | None, reviewer: dict[str, Any] | None, conflicts: Iterable[Conflict], *, generator_valid: bool = True, reviewer_valid: bool = True) -> str:
    if generator is None or reviewer is None or not generator_valid or not reviewer_valid:
        return "unverified"
    conflicts = list(conflicts)
    if any(conflict.kind == "hard" for conflict in conflicts):
        return "rejected_machine_conflict"
    if conflicts:
        return "needs_review"
    return "machine_reviewed"
