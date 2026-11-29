"""Frame-grounded closed-claim contracts for Native Video v8.

Model prose is candidate narrative.  Machine review is decided only from the
two independent role reports' closed claims, exact frame coverage, grounded
evidence, deterministic canvas preflight, and the existing receipt/provenance
identities.  The adjudicator remains candidate narrative and never casts a
third fact vote.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any, Iterable, Mapping, Sequence


SCHEMA_VERSION = "native-video-v8-contract-3-frame-grounded-closed-claims"
CONFLICT_POLICY_VERSION = "native-video-v8-review-2-closed-claims"
LEGACY_ROLE_CANONICALIZATION_VERSION = (
    "native-video-v8-role-canonicalization-1-semantic-labels"
)
ROLE_CANONICALIZATION_VERSION = (
    "native-video-v8-role-canonicalization-2-deterministic-contract-safe"
)
TEMPORAL_END_CANONICALIZATION_TOLERANCE_SECONDS = 0.125

CLAIM_VALUE_ENUMS: dict[str, tuple[str, ...]] = {
    "visual_content_presence": ("present", "absent", "unknown"),
    "indoor_outdoor": ("indoor", "outdoor", "mixed", "unknown"),
    "day_night": ("day", "night", "mixed", "unknown"),
    "people_presence": ("present", "absent", "unknown"),
    "camera_motion": ("static", "moving", "mixed", "unknown"),
    "subject_motion": ("static", "moving", "mixed", "unknown"),
    "canvas_layout": (
        "full_frame",
        "portrait_insert",
        "other_matted",
        "mixed",
        "unknown",
    ),
    "burned_in_text": ("present", "absent", "unknown"),
    "severe_quality_issue": ("present", "absent", "unknown"),
}
CLAIM_FIELDS = tuple(CLAIM_VALUE_ENUMS)
MODEL_OWNED_CLAIM_FIELDS = tuple(
    field for field in CLAIM_FIELDS if field != "canvas_layout"
)
CRITICAL_CLAIM_FIELDS = (
    "visual_content_presence",
    "people_presence",
    "burned_in_text",
    "severe_quality_issue",
)
SEMANTIC_LABEL_FIELDS: dict[str, tuple[str, ...]] = {
    "setting.category": (
        "town_or_residential",
        "industrial_site",
        "rural_or_farmland",
        "mountain_or_hill",
        "road_or_highway",
    ),
    "subject.category": (
        "vehicle",
        "animal",
        "snow",
        "fields",
        "roads",
        "mountains",
        "buildings",
        "water_or_lake",
        "vegetation",
        "food_or_drink",
        "screen_or_device",
    ),
    "environment.weather": (
        "clear",
        "overcast",
        "rain",
        "snowfall",
        "fog_or_haze",
    ),
    "composition.shot_scale": ("wide", "medium", "close_up", "detail"),
}
SEMANTIC_LABEL_VOCABULARY = tuple(
    label for values in SEMANTIC_LABEL_FIELDS.values() for label in values
)
SEMANTIC_LABEL_TO_FIELD = {
    label: field for field, labels in SEMANTIC_LABEL_FIELDS.items() for label in labels
}

NARRATIVE_KEYS = (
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
)
ROLE_REQUIRED_KEYS = (
    "frame_reads",
    "claims",
    "claim_evidence",
    "semantic_labels",
    *NARRATIVE_KEYS,
)
AGGREGATE_REQUIRED_KEYS = NARRATIVE_KEYS
SCENE_KEYS = ("setting", "indoor_outdoor", "day_night", "weather")
COMPOSITION_KEYS = ("shot_scale", "camera_angle", "framing", "depth")
MOVEMENT_KEYS = (
    "type",
    "start_seconds",
    "end_seconds",
    "direction",
    "evidence",
    "confidence",
)
SHORT_STRING_SCHEMA = {"type": "string", "maxLength": 80}
SUMMARY_STRING_SCHEMA = {"type": "string", "maxLength": 140}
EVENT_STRING_SCHEMA = {"type": "string", "maxLength": 120}
FRAME_OBSERVATION_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 120,
}
PLACEHOLDER_VALUES = {"short", "event", "placeholder"}
AUDIO_ASSERTION_RE = re.compile(
    r"\b(?:hear(?:d|ing)?|listen(?:ed|ing)?|spoken|speaking|dialogue|"
    r"sound(?:track)?|audio|ambience|silent|silence|music)\b",
    re.IGNORECASE,
)


def _narrative_properties(*, aggregate: bool) -> dict[str, Any]:
    temporal_schema: dict[str, Any] = {
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "properties": {
                "start_seconds": {"type": "number"},
                "end_seconds": {"type": "number"},
                "visible_event": EVENT_STRING_SCHEMA,
                "subjects": {
                    "type": "array",
                    "maxItems": 5,
                    "items": SHORT_STRING_SCHEMA,
                },
                "actions": {
                    "type": "array",
                    "maxItems": 5,
                    "items": SHORT_STRING_SCHEMA,
                },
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
    }
    movement_schema: dict[str, Any] = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "type": SHORT_STRING_SCHEMA,
                "start_seconds": {"type": "number"},
                "end_seconds": {"type": "number"},
                "direction": SHORT_STRING_SCHEMA,
                "evidence": EVENT_STRING_SCHEMA,
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": list(MOVEMENT_KEYS),
            "additionalProperties": False,
        },
    }
    if not aggregate:
        temporal_schema["maxItems"] = 4
        movement_schema["maxItems"] = 5
    return {
        "summary": SUMMARY_STRING_SCHEMA,
        "subjects": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "actions": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "scene": {
            "type": "object",
            "properties": {
                "setting": SHORT_STRING_SCHEMA,
                "indoor_outdoor": {"type": "string", "enum": list(CLAIM_VALUE_ENUMS["indoor_outdoor"])},
                "day_night": {"type": "string", "enum": list(CLAIM_VALUE_ENUMS["day_night"])},
                "weather": SHORT_STRING_SCHEMA,
            },
            "required": list(SCENE_KEYS),
            "additionalProperties": False,
        },
        "temporal_segments": temporal_schema,
        "composition": {
            "type": "object",
            "properties": {key: SHORT_STRING_SCHEMA for key in COMPOSITION_KEYS},
            "required": list(COMPOSITION_KEYS),
            "additionalProperties": False,
        },
        "camera_movement": movement_schema,
        "lighting": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "visible_text": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "quality_issues": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "best_moments": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "editorial_uses": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
        "audio_status": {"type": "string", "enum": ["audio_not_reviewed"]},
        "uncertainties": {"type": "array", "maxItems": 5, "items": SHORT_STRING_SCHEMA},
    }


AGGREGATE_REPORT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": _narrative_properties(aggregate=True),
    "required": list(AGGREGATE_REQUIRED_KEYS),
    "additionalProperties": False,
}

ROLE_REPORT_JSON_SCHEMA_TEMPLATE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "frame_reads": {
            "type": "array",
            "minItems": 1,
            "maxItems": 32,
            "items": {
                "type": "object",
                "properties": {
                    "frame_id": {"type": "string", "pattern": r"^f[0-9]{3}$"},
                    "observation": FRAME_OBSERVATION_SCHEMA,
                },
                "required": ["frame_id", "observation"],
                "additionalProperties": False,
            },
        },
        "claims": {
            "type": "object",
            "properties": {
                field: {"type": "string", "enum": list(values)}
                for field, values in CLAIM_VALUE_ENUMS.items()
            },
            "required": list(CLAIM_FIELDS),
            "additionalProperties": False,
        },
        "claim_evidence": {
            "type": "object",
            "properties": {
                field: {
                    "type": "array",
                    "uniqueItems": True,
                    "items": {"type": "integer", "minimum": 0, "maximum": 31},
                }
                for field in CLAIM_FIELDS
            },
            "required": list(CLAIM_FIELDS),
            "additionalProperties": False,
        },
        "semantic_labels": {
            "type": "array",
            "maxItems": 12,
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "enum": list(SEMANTIC_LABEL_VOCABULARY)},
                    "sample_indices": {
                        "type": "array",
                        "minItems": 1,
                        "uniqueItems": True,
                        "items": {"type": "integer", "minimum": 0, "maximum": 31},
                    },
                },
                "required": ["label", "sample_indices"],
                "additionalProperties": False,
            },
        },
        **_narrative_properties(aggregate=False),
    },
    "required": list(ROLE_REQUIRED_KEYS),
    "additionalProperties": False,
}


def frame_ids_for_count(frame_count: int) -> tuple[str, ...]:
    if isinstance(frame_count, bool) or not isinstance(frame_count, int) or not 1 <= frame_count <= 32:
        raise ValueError("frame_count must be an integer in [1,32]")
    return tuple(f"f{index:03d}" for index in range(frame_count))


def role_report_json_schema(
    frame_ids: Sequence[str],
    *,
    canvas_layout: str | None = None,
) -> dict[str, Any]:
    expected = tuple(frame_ids)
    if expected != frame_ids_for_count(len(expected)):
        raise ValueError("frame_ids must be the exact ordered f000.. sequence")
    if canvas_layout is not None and canvas_layout not in CLAIM_VALUE_ENUMS["canvas_layout"]:
        raise ValueError("canvas_layout is invalid")
    schema = deepcopy(ROLE_REPORT_JSON_SCHEMA_TEMPLATE)
    reads = schema["properties"]["frame_reads"]
    reads["minItems"] = len(expected)
    reads["maxItems"] = len(expected)
    reads["items"]["properties"]["frame_id"] = {
        "type": "string",
        "enum": list(expected),
    }
    evidence_properties = schema["properties"]["claim_evidence"]["properties"]
    for field in CLAIM_FIELDS:
        evidence_properties[field]["maxItems"] = len(expected)
        evidence_properties[field]["items"]["maximum"] = len(expected) - 1
    if canvas_layout is not None:
        schema["properties"]["claims"]["properties"]["canvas_layout"] = {
            "type": "string",
            "enum": [canvas_layout],
        }
        canvas_evidence = evidence_properties["canvas_layout"]
        canvas_count = 0 if canvas_layout == "unknown" else len(expected)
        canvas_evidence.clear()
        canvas_evidence.update({
            "type": "array",
            "minItems": canvas_count,
            "maxItems": canvas_count,
            "uniqueItems": True,
            "items": {
                "type": "integer",
                "minimum": 0,
                "maximum": max(0, len(expected) - 1),
            },
        })
    schema["properties"]["semantic_labels"]["items"]["properties"]["sample_indices"]["items"]["maximum"] = len(expected) - 1
    return schema


class ContractError(ValueError):
    """Raised when a model response cannot be accepted by the contract."""


@dataclass(frozen=True)
class ParsedResponse:
    report: dict[str, Any]
    wrapper: str
    raw_sha256: str


def _audio_only_uncertainty(value: Any) -> bool:
    """Return True only for an uncertainty that carries no visual claim.

    The contract deliberately rejects audio assertions because the model is
    given silent RGB frames.  Removing an uncertainty is safe only when the
    whole uncertainty is an audio-review disclaimer; a mixed visual/audio
    sentence remains a strict failure so that prose is never silently edited.
    """

    if not isinstance(value, str) or not AUDIO_ASSERTION_RE.search(value):
        return False
    visual_marker = re.compile(
        r"\b(?:frame|image|video|scene|camera|person|people|vehicle|road|"
        r"building|mountain|water|vegetation|text|lighting|motion|moving|"
        r"static|visible|seen|blur|quality|composition|subject)\b",
        re.IGNORECASE,
    )
    return visual_marker.search(value) is None


def _canonicalize_frame_reads(
    canonical: dict[str, Any],
    expected_frame_ids: Sequence[str],
    operations: list[str],
) -> None:
    reads = canonical.get("frame_reads")
    expected = tuple(str(value) for value in expected_frame_ids)
    if not isinstance(reads, list) or len(reads) != len(expected):
        return
    # Rebinding is safe only when the report has exactly one well-formed
    # observation per supplied position.  A missing/extra/invalid item is not
    # a frame-id-only error and must go through strict validation.
    if any(
        not isinstance(item, dict)
        or set(item) != {"frame_id", "observation"}
        or not isinstance(item.get("frame_id"), str)
        or not isinstance(item.get("observation"), str)
        or not 1 <= len(item["observation"]) <= 120
        or item["observation"].strip().lower() in PLACEHOLDER_VALUES
        for item in reads
    ):
        return
    actual = tuple(str(item["frame_id"]) for item in reads)
    if actual == expected:
        return
    for item, frame_id in zip(reads, expected):
        item["frame_id"] = frame_id
    operations.append("frame_reads:position_rebind_to_manifest")


def _canonicalize_all_sample_evidence(
    canonical: dict[str, Any],
    frame_count: int,
    operations: list[str],
) -> None:
    claims = canonical.get("claims")
    evidence = canonical.get("claim_evidence")
    if not isinstance(claims, dict) or not isinstance(evidence, dict):
        return
    all_indices = list(range(frame_count))
    for field in CLAIM_FIELDS:
        if claims.get(field) not in {"absent", "static"}:
            continue
        value = evidence.get(field)
        if not isinstance(value, list) or value == all_indices:
            continue
        if any(isinstance(item, bool) or not isinstance(item, int) for item in value):
            continue
        evidence[field] = list(all_indices)
        operations.append(
            f"claim_evidence.{field}:all_samples_for_absent_static"
        )


def _canonicalize_temporal_end(
    canonical: dict[str, Any],
    duration_seconds: float,
    operations: list[str],
) -> None:
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, (int, float))
        or not math.isfinite(float(duration_seconds))
        or float(duration_seconds) <= 0
    ):
        return
    segments = canonical.get("temporal_segments")
    if not isinstance(segments, list) or not segments:
        return
    ranges: list[tuple[float, float]] = []
    for item in segments:
        if (
            not isinstance(item, dict)
            or set(item) != {
                "start_seconds",
                "end_seconds",
                "visible_event",
                "subjects",
                "actions",
                "confidence",
            }
        ):
            return
        start = item.get("start_seconds")
        end = item.get("end_seconds")
        if (
            isinstance(start, bool)
            or not isinstance(start, (int, float))
            or not math.isfinite(float(start))
            or isinstance(end, bool)
            or not isinstance(end, (int, float))
            or not math.isfinite(float(end))
        ):
            return
        ranges.append((float(start), float(end)))
    if abs(ranges[0][0]) > 1e-4:
        return
    for index, (start, end) in enumerate(ranges):
        if end <= start + 1e-6:
            return
        if index:
            previous_end = ranges[index - 1][1]
            if abs(start - previous_end) > 1e-4:
                return
    duration = float(duration_seconds)
    last_end = ranges[-1][1]
    difference = abs(last_end - duration)
    if difference <= 1e-4 or difference > TEMPORAL_END_CANONICALIZATION_TOLERANCE_SECONDS:
        return
    segments[-1]["end_seconds"] = duration
    operations.append("temporal_segments:last_end_to_exact_duration")


def canonicalize_role_report(
    report: Mapping[str, Any],
    *,
    frame_ids: Sequence[str] | None = None,
    duration_seconds: float | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Apply only deterministic, semantics-preserving report repairs.

    The supplied frame manifest and chunk duration are the only sources used
    for normalization.  No visual prose, claim value, observation, or
    evidence meaning is inferred.  Any shape or non-unique semantic error is
    left unchanged for strict validation/corrective inference.
    """

    canonical = deepcopy(dict(report)) if isinstance(report, Mapping) else {}
    operations: list[str] = []
    if frame_ids is not None:
        expected_frame_ids = tuple(str(value) for value in frame_ids)
        _canonicalize_frame_reads(canonical, expected_frame_ids, operations)
        _canonicalize_all_sample_evidence(
            canonical,
            len(expected_frame_ids),
            operations,
        )
    if duration_seconds is not None:
        _canonicalize_temporal_end(canonical, float(duration_seconds), operations)

    labels = canonical.get("semantic_labels")
    if isinstance(labels, list):
        normalized: dict[str, set[int]] = {}
        labels_well_formed = True
        for item in labels:
            if (
                not isinstance(item, dict)
                or set(item) != {"label", "sample_indices"}
                or not isinstance(item.get("label"), str)
                or not isinstance(item.get("sample_indices"), list)
                or any(
                    isinstance(index, bool) or not isinstance(index, int)
                    for index in item["sample_indices"]
                )
            ):
                labels_well_formed = False
                break
            normalized.setdefault(str(item["label"]), set()).update(
                int(index) for index in item["sample_indices"]
            )
        if labels_well_formed:
            ordered = [
                {"label": label, "sample_indices": sorted(normalized[label])}
                for label in sorted(normalized)
            ]
            if ordered != labels:
                canonical["semantic_labels"] = ordered
                operations.append("semantic_labels:sorted_unique_sample_union")

    uncertainties = canonical.get("uncertainties")
    if isinstance(uncertainties, list):
        filtered = [
            item for item in uncertainties
            if not _audio_only_uncertainty(item)
        ]
        if filtered != uncertainties:
            canonical["uncertainties"] = filtered
            operations.append("uncertainties:drop_audio_only_assertions")
    return canonical, tuple(operations)


def canonicalization_provenance_matches(
    value: Any,
    operations: Sequence[str],
) -> bool:
    """Validate canonicalization metadata, retaining read-only legacy support."""

    if not operations:
        return value is None
    if not isinstance(value, Mapping):
        return False
    if tuple(value.get("operations", ())) != tuple(operations):
        return False
    version = value.get("version")
    if version == ROLE_CANONICALIZATION_VERSION:
        return True
    # Existing databases may contain only the v1 semantic-label operation.
    # They remain auditable, but new operations must use the v2 identifier.
    return (
        version == LEGACY_ROLE_CANONICALIZATION_VERSION
        and set(operations) <= {"semantic_labels:sorted_unique_sample_union"}
    )


@dataclass(frozen=True)
class Conflict:
    kind: str
    field: str
    detail: str


@dataclass(frozen=True)
class ReviewDecision:
    status: str
    reasons: tuple[str, ...]
    conflicts: tuple[Conflict, ...]
    critical_claim_covered_count: int
    critical_claim_expected_count: int
    deterministic_canvas_covered_count: int
    deterministic_canvas_expected_count: int
    comparable_claim_agreement_count: int
    comparable_claim_count: int


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def json_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _unwrap_json(raw_text: str) -> tuple[str, str]:
    text = raw_text.strip()
    if not text:
        raise ContractError("empty model response")
    if text.startswith("```"):
        match = re.fullmatch(
            r"```(?:json)?\s*\n?(.*?)\n?```",
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if not match:
            raise ContractError("malformed markdown JSON fence")
        return match.group(1).strip(), "markdown_json_fence"
    if text.startswith("{") and text.endswith("}"):
        return text, "none"
    raise ContractError("response contains text outside a JSON object")


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ContractError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _reject_nonstandard_number(value: str) -> None:
    raise ContractError(f"non-standard JSON number: {value}")


def strict_json_loads(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=_strict_object,
        parse_constant=_reject_nonstandard_number,
    )


def parse_response(raw_text: str) -> ParsedResponse:
    json_text, wrapper = _unwrap_json(raw_text)
    try:
        value = strict_json_loads(json_text)
    except json.JSONDecodeError as exc:
        raise ContractError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise ContractError("top-level JSON value must be an object")
    return ParsedResponse(
        report=value,
        wrapper=wrapper,
        raw_sha256=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
    )


def _schema_errors(value: Any, schema: Mapping[str, Any]) -> list[str]:
    try:
        from jsonschema import Draft202012Validator

        Draft202012Validator.check_schema(dict(schema))
        validator = Draft202012Validator(dict(schema))
        return [
            f"schema {'.'.join(str(part) for part in error.absolute_path) or '$'}: {error.message}"
            for error in sorted(
                validator.iter_errors(value),
                key=lambda item: tuple(str(part) for part in item.absolute_path),
            )
        ]
    except Exception as exc:
        return [f"JSON schema validation unavailable: {type(exc).__name__}: {exc}"]


def _finite_number(value: Any, path: str, errors: list[str]) -> float | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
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


def _reject_placeholder(
    value: Any,
    path: str,
    errors: list[str],
    *,
    required: bool = False,
) -> None:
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
) -> None:
    if not segments or any(not isinstance(item, dict) for item in segments):
        return
    ranges: list[tuple[float, float]] = []
    for item in segments:
        start = item.get("start_seconds")
        end = item.get("end_seconds")
        if (
            isinstance(start, (int, float))
            and not isinstance(start, bool)
            and math.isfinite(start)
            and isinstance(end, (int, float))
            and not isinstance(end, bool)
            and math.isfinite(end)
        ):
            ranges.append((float(start), float(end)))
    if len(ranges) != len(segments):
        return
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


def _validate_narrative(
    report: Mapping[str, Any],
    duration_seconds: float,
    errors: list[str],
) -> None:
    _reject_placeholder(report.get("summary"), "summary", errors, required=True)
    composition = report.get("composition")
    if isinstance(composition, dict):
        for key in COMPOSITION_KEYS:
            _reject_placeholder(
                composition.get(key),
                f"composition.{key}",
                errors,
                required=True,
            )
    segments = report.get("temporal_segments")
    if isinstance(segments, list):
        for index, segment in enumerate(segments):
            _range_object(
                segment,
                f"temporal_segments[{index}]",
                duration_seconds,
                errors,
            )
            if isinstance(segment, dict):
                _reject_placeholder(
                    segment.get("visible_event"),
                    f"temporal_segments[{index}].visible_event",
                    errors,
                    required=True,
                )
        _validate_segment_coverage(segments, duration_seconds, errors)
    movements = report.get("camera_movement")
    if isinstance(movements, list):
        for index, movement in enumerate(movements):
            path = f"camera_movement[{index}]"
            _range_object(movement, path, duration_seconds, errors)
            if isinstance(movement, dict):
                _reject_placeholder(
                    movement.get("evidence"),
                    f"{path}.evidence",
                    errors,
                    required=True,
                )
    if report.get("audio_status") != "audio_not_reviewed":
        errors.append("audio_status must be audio_not_reviewed")


def _ordered_unique_indices(
    value: Any,
    *,
    path: str,
    frame_count: int,
    errors: list[str],
) -> list[int] | None:
    if not isinstance(value, list):
        return None
    if any(isinstance(item, bool) or not isinstance(item, int) for item in value):
        return None
    if value != sorted(set(value)):
        errors.append(f"{path} must be sorted and unique")
    if any(item < 0 or item >= frame_count for item in value):
        errors.append(f"{path} contains an out-of-range sample index")
    return list(value)


def _audio_text_values(report: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    for index, item in enumerate(report.get("frame_reads", [])):
        if isinstance(item, dict):
            yield f"frame_reads[{index}].observation", item.get("observation", "")
    yield "summary", report.get("summary", "")
    for key in ("subjects", "actions", "lighting", "quality_issues", "best_moments", "editorial_uses", "uncertainties"):
        for index, value in enumerate(report.get(key, [])):
            yield f"{key}[{index}]", value
    scene = report.get("scene", {})
    if isinstance(scene, dict):
        yield "scene.setting", scene.get("setting", "")
        yield "scene.weather", scene.get("weather", "")
    for index, item in enumerate(report.get("temporal_segments", [])):
        if isinstance(item, dict):
            yield f"temporal_segments[{index}].visible_event", item.get("visible_event", "")
    for index, item in enumerate(report.get("camera_movement", [])):
        if isinstance(item, dict):
            yield f"camera_movement[{index}].evidence", item.get("evidence", "")


def validate_role_report(
    report: dict[str, Any],
    duration_seconds: float,
    *,
    frame_ids: Sequence[str],
    deterministic_canvas_layout: str,
) -> list[str]:
    expected_ids = tuple(frame_ids)
    try:
        schema = role_report_json_schema(expected_ids)
    except ValueError as exc:
        return [str(exc)]
    errors = _schema_errors(report, schema)
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, (int, float))
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0
    ):
        return ["duration_seconds must be a positive finite number", *errors]
    if not isinstance(report, dict):
        return [*errors, "report must be an object"]
    _validate_narrative(report, float(duration_seconds), errors)

    reads = report.get("frame_reads")
    actual_ids = (
        tuple(item.get("frame_id") for item in reads if isinstance(item, dict))
        if isinstance(reads, list)
        else ()
    )
    if actual_ids != expected_ids:
        errors.append("frame_reads must contain the exact ordered frame IDs")
    if isinstance(reads, list):
        for index, item in enumerate(reads):
            if isinstance(item, dict):
                _reject_placeholder(
                    item.get("observation"),
                    f"frame_reads[{index}].observation",
                    errors,
                    required=True,
                )

    claims = report.get("claims")
    evidence = report.get("claim_evidence")
    if isinstance(claims, dict) and isinstance(evidence, dict):
        all_indices = list(range(len(expected_ids)))
        for field in CLAIM_FIELDS:
            value = claims.get(field)
            indices = _ordered_unique_indices(
                evidence.get(field),
                path=f"claim_evidence.{field}",
                frame_count=len(expected_ids),
                errors=errors,
            )
            if indices is None:
                continue
            if value == "unknown" and indices:
                errors.append(f"claim_evidence.{field} must be empty for unknown")
            elif value in {"absent", "static"} and indices != all_indices:
                errors.append(f"claim_evidence.{field} must cover every supplied sample for {value}")
            elif value in {"moving", "mixed"} and len(indices) < 2:
                errors.append(f"claim_evidence.{field} requires at least two samples for {value}")
            elif value not in {"unknown", "absent", "static", "moving", "mixed"} and not indices:
                errors.append(f"claim_evidence.{field} requires at least one supporting sample")
        canvas = claims.get("canvas_layout")
        canvas_indices = evidence.get("canvas_layout")
        if deterministic_canvas_layout not in CLAIM_VALUE_ENUMS["canvas_layout"]:
            errors.append("deterministic canvas layout is invalid")
        elif canvas != deterministic_canvas_layout:
            errors.append("claims.canvas_layout does not match deterministic canvas preflight")
        if canvas == "unknown":
            if canvas_indices != []:
                errors.append("claim_evidence.canvas_layout must be empty for unknown")
        elif canvas_indices != all_indices:
            errors.append("claim_evidence.canvas_layout must cover every supplied sample")

        scene = report.get("scene")
        if isinstance(scene, dict):
            for field in ("indoor_outdoor", "day_night"):
                if scene.get(field) != claims.get(field):
                    errors.append(f"scene.{field} must exactly equal claims.{field}")

        if claims.get("burned_in_text") == "present" and not report.get("visible_text"):
            errors.append("burned_in_text=present requires visible_text")
        if claims.get("severe_quality_issue") == "present" and not report.get("quality_issues"):
            errors.append("severe_quality_issue=present requires quality_issues")
        if claims.get("people_presence") == "present" and claims.get("visual_content_presence") != "present":
            errors.append("people_presence=present requires visual_content_presence=present")
        if claims.get("burned_in_text") == "present" and claims.get("visual_content_presence") != "present":
            errors.append("burned_in_text=present requires visual_content_presence=present")

        if claims.get("visual_content_presence") == "absent":
            for field in ("people_presence", "burned_in_text"):
                if claims.get(field) != "absent":
                    errors.append(f"visual_content_presence=absent requires {field}=absent")
            for field in ("indoor_outdoor", "day_night", "camera_motion", "subject_motion"):
                if claims.get(field) != "unknown":
                    errors.append(f"visual_content_presence=absent requires {field}=unknown")
            for key in ("subjects", "actions", "semantic_labels", "visible_text", "lighting", "best_moments", "editorial_uses"):
                if report.get(key):
                    errors.append(f"visual_content_presence=absent requires empty {key}")
            scene = report.get("scene", {})
            if isinstance(scene, dict):
                for key in ("setting", "weather"):
                    if str(scene.get(key, "")).strip().lower() not in {"", "unknown"}:
                        errors.append(f"visual_content_presence=absent requires scene.{key} blank or unknown")
            composition = report.get("composition", {})
            if isinstance(composition, dict) and any(
                str(composition.get(key, "")).strip().lower() != "unknown"
                for key in COMPOSITION_KEYS
            ):
                errors.append("visual_content_presence=absent requires unknown composition prose")
            for index, segment in enumerate(report.get("temporal_segments", [])):
                if isinstance(segment, dict) and str(segment.get("visible_event", "")).strip().lower() != "no visible content":
                    errors.append(f"temporal_segments[{index}] must use no visible content")
            if report.get("camera_movement"):
                errors.append("visual_content_presence=absent requires empty camera_movement")

    labels = report.get("semantic_labels")
    if isinstance(labels, list):
        label_names = [item.get("label") for item in labels if isinstance(item, dict)]
        if label_names != sorted(set(label_names)):
            errors.append("semantic_labels must be lexicographically ordered and unique")
        for index, item in enumerate(labels):
            if isinstance(item, dict):
                _ordered_unique_indices(
                    item.get("sample_indices"),
                    path=f"semantic_labels[{index}].sample_indices",
                    frame_count=len(expected_ids),
                    errors=errors,
                )
        if labels and isinstance(claims, dict) and claims.get("visual_content_presence") != "present":
            errors.append("semantic labels require visual_content_presence=present")

    if isinstance(claims, dict) and claims.get("visual_content_presence") == "present":
        scene = report.get("scene", {})
        concrete = bool(report.get("subjects")) or bool(report.get("visible_text")) or bool(report.get("quality_issues"))
        concrete = concrete or (
            isinstance(scene, dict)
            and str(scene.get("setting", "")).strip().lower() not in {"", "unknown"}
        )
        concrete = concrete or any(
            isinstance(item, dict)
            and str(item.get("visible_event", "")).strip().lower() != "no visible content"
            for item in report.get("temporal_segments", [])
        )
        if not concrete:
            errors.append("visual_content_presence=present requires concrete visible narrative evidence")

    for path, value in _audio_text_values(report):
        if isinstance(value, str) and AUDIO_ASSERTION_RE.search(value):
            errors.append(f"{path} contains an unsupported audio assertion")
    return list(dict.fromkeys(errors))


def validate_aggregate_report(
    report: dict[str, Any],
    duration_seconds: float,
) -> list[str]:
    errors = _schema_errors(report, AGGREGATE_REPORT_JSON_SCHEMA)
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, (int, float))
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0
    ):
        return ["duration_seconds must be a positive finite number", *errors]
    if isinstance(report, dict):
        _validate_narrative(report, float(duration_seconds), errors)
    return list(dict.fromkeys(errors))


def require_valid_role_report(
    parsed: ParsedResponse,
    duration_seconds: float,
    *,
    frame_ids: Sequence[str],
    deterministic_canvas_layout: str,
) -> ParsedResponse:
    errors = validate_role_report(
        parsed.report,
        duration_seconds,
        frame_ids=frame_ids,
        deterministic_canvas_layout=deterministic_canvas_layout,
    )
    if errors:
        raise ContractError("; ".join(errors))
    return parsed


def require_valid_aggregate_report(
    parsed: ParsedResponse,
    duration_seconds: float,
) -> ParsedResponse:
    errors = validate_aggregate_report(parsed.report, duration_seconds)
    if errors:
        raise ContractError("; ".join(errors))
    return parsed


def _claim(report: Mapping[str, Any], field: str) -> str:
    claims = report.get("claims")
    return str(claims.get(field, "unknown")) if isinstance(claims, dict) else "unknown"


def _grounded(report: Mapping[str, Any], field: str) -> bool:
    claims = report.get("claims")
    evidence = report.get("claim_evidence")
    if not isinstance(claims, dict) or not isinstance(evidence, dict):
        return False
    value = claims.get(field)
    indices = evidence.get(field)
    return value != "unknown" and isinstance(indices, list) and bool(indices)


def compare_reports(
    generator: Mapping[str, Any],
    reviewer: Mapping[str, Any],
    source_sha_generator: str,
    source_sha_reviewer: str,
) -> list[Conflict]:
    conflicts: list[Conflict] = []
    if source_sha_generator != source_sha_reviewer:
        conflicts.append(
            Conflict(
                "provenance",
                "source_sha256",
                "generator and reviewer source hashes differ",
            )
        )

    hard_fields = (
        "visual_content_presence",
        "people_presence",
        "burned_in_text",
        "severe_quality_issue",
    )
    for field in hard_fields:
        left = _claim(generator, field)
        right = _claim(reviewer, field)
        is_hard = (
            {left, right} == {"present", "absent"}
            or (
                field == "burned_in_text"
                and "present" in {left, right}
                and left != right
            )
        )
        if is_hard:
            conflicts.append(
                Conflict(
                    "hard",
                    f"claims.{field}",
                    f"generator={left!r}; reviewer={right!r}",
                )
            )

    advisory_opposites = {
        "indoor_outdoor": {"indoor", "outdoor"},
        "day_night": {"day", "night"},
        "camera_motion": {"static", "moving"},
        "subject_motion": {"static", "moving"},
    }
    for field, opposite in advisory_opposites.items():
        left = _claim(generator, field)
        right = _claim(reviewer, field)
        if {left, right} == opposite:
            conflicts.append(
                Conflict(
                    "soft",
                    f"claims.{field}",
                    f"generator={left!r}; reviewer={right!r}",
                )
            )
    order = {field: index for index, field in enumerate(CLAIM_FIELDS)}
    return sorted(
        conflicts,
        key=lambda item: (
            0 if item.kind == "provenance" else 1 if item.kind == "hard" else 2,
            order.get(item.field.removeprefix("claims."), -1),
            item.field,
            item.detail,
        ),
    )


def adjudicator_consistency_errors(
    generator: Mapping[str, Any],
    reviewer: Mapping[str, Any],
    adjudicator: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    for field in CLAIM_FIELDS:
        left = _claim(generator, field)
        right = _claim(reviewer, field)
        candidate = _claim(adjudicator, field)
        if left == right and left != "unknown":
            allowed = {left, "unknown"}
            if "mixed" in CLAIM_VALUE_ENUMS[field]:
                allowed.add("mixed")
            if candidate not in allowed:
                errors.append(
                    f"adjudicator cannot override agreed claims.{field}: {left!r} -> {candidate!r}"
                )
    return errors


def reduce_review_decision(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
    conflicts: Iterable[Conflict],
    *,
    generator_errors: Sequence[str] = (),
    reviewer_errors: Sequence[str] = (),
    adjudicator: Mapping[str, Any] | None = None,
    adjudicator_errors: Sequence[str] = (),
    receipt_match: bool = True,
    prompt_identity_valid: bool = True,
    schema_identity_valid: bool = True,
    deterministic_canvas_layout: str | None = None,
    require_reviewer: bool = True,
    require_adjudicator: bool = True,
    review_mode: str = "legacy_full",
) -> ReviewDecision:
    canonical_conflicts = tuple(conflicts)
    reasons: list[str] = []
    invalid = False
    if generator is None:
        reasons.append("generator_report_missing")
        invalid = True
    if require_reviewer and reviewer is None:
        reasons.append("blind_reviewer_report_missing")
        invalid = True
    if generator_errors:
        reasons.append("generator_report_invalid")
        invalid = True
    if reviewer_errors:
        reasons.append("blind_reviewer_report_invalid")
        invalid = True
    if require_adjudicator and adjudicator is None:
        reasons.append("adjudicator_report_missing")
        invalid = True
    if adjudicator_errors:
        reasons.append("adjudicator_report_invalid")
        invalid = True
    if not receipt_match:
        reasons.append("sample_receipt_mismatch")
        invalid = True
    if not prompt_identity_valid:
        reasons.append("prompt_identity_mismatch")
        invalid = True
    if not schema_identity_valid:
        reasons.append("schema_identity_mismatch")
        invalid = True
    if any(conflict.kind == "provenance" for conflict in canonical_conflicts):
        reasons.append("provenance_conflict")
        invalid = True

    report_set = [generator]
    if require_reviewer:
        report_set.append(reviewer)
    critical_expected = len(CRITICAL_CLAIM_FIELDS) * len(report_set)
    critical_covered = 0
    comparable = 0
    agreements = 0
    if generator is not None:
        for report in report_set:
            if report is None:
                continue
            critical_covered += sum(
                int(_grounded(report, field)) for field in CRITICAL_CLAIM_FIELDS
            )
        if reviewer is not None:
            for field in MODEL_OWNED_CLAIM_FIELDS:
                left = _claim(generator, field)
                right = _claim(reviewer, field)
                if left != "unknown" and right != "unknown":
                    comparable += 1
                    agreements += int(left == right)
    if critical_covered != critical_expected:
        reasons.append("missing_critical_claim_coverage")

    canvas_covered = int(
        deterministic_canvas_layout
        in {"full_frame", "portrait_insert", "other_matted", "mixed"}
    )
    if not canvas_covered:
        reasons.append("deterministic_canvas_unknown")

    if review_mode == "fast":
        # Fast recognition is intentionally never a verified/machine-reviewed
        # artifact, even when its single report is contract-valid.
        reasons.append("fast_mode_unverified")
        status = "unverified"
    elif invalid:
        status = "unverified"
    elif any(conflict.kind == "hard" for conflict in canonical_conflicts):
        reasons.append("hard_claim_conflict")
        status = "rejected_machine_conflict"
    elif (
        any(conflict.kind == "soft" for conflict in canonical_conflicts)
        or critical_covered != critical_expected
        or not canvas_covered
    ):
        if any(conflict.kind == "soft" for conflict in canonical_conflicts):
            reasons.append("advisory_claim_conflict")
        status = "needs_review"
    else:
        status = "machine_reviewed"
    return ReviewDecision(
        status=status,
        reasons=tuple(dict.fromkeys(reasons)),
        conflicts=canonical_conflicts,
        critical_claim_covered_count=critical_covered,
        critical_claim_expected_count=critical_expected,
        deterministic_canvas_covered_count=canvas_covered,
        deterministic_canvas_expected_count=1,
        comparable_claim_agreement_count=agreements,
        comparable_claim_count=comparable,
    )
