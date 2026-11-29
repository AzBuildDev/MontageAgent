"""Deterministic contract helpers for native-video v9 editing indexes."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any

try:
    from scripts.native_video_canvas_layout import CANVAS_LAYOUT_VERSION
    from scripts.native_video_contract import (
        CLAIM_VALUE_ENUMS,
        SEMANTIC_LABEL_TO_FIELD,
        SEMANTIC_LABEL_VOCABULARY,
    )
except ModuleNotFoundError:
    from native_video_canvas_layout import CANVAS_LAYOUT_VERSION
    from native_video_contract import (
        CLAIM_VALUE_ENUMS,
        SEMANTIC_LABEL_TO_FIELD,
        SEMANTIC_LABEL_VOCABULARY,
    )


EDITING_POLICY_VERSION = "native-video-v9-editing-index-5-closed-report-aliases"
EDITING_STATUSES = {"index_ready", "index_limited", "technical_failure"}
SEMANTIC_STATUSES = {
    "machine_reviewed",
    "needs_review",
    "rejected_machine_conflict",
    "unverified",
    "verified",
}
CONFIDENCE_LEVELS = {"high", "medium", "low", "unknown"}
SOURCE_KINDS = {
    "qwen_generator",
    "gemma_blind_reviewer",
    "gemma_adjudicator",
    "optical_flow",
    "affine_transform",
    "luminance",
    "image_quality",
    "derived_policy",
}

MOTION_THRESHOLDS = {
    "moving": {
        "flow_norm": 0.0010,
        "rotation_degrees": 0.08,
        "scale_delta": 0.0015,
    },
    "static": {
        "flow_norm": 0.0004,
        "rotation_degrees": 0.03,
        "scale_delta": 0.0007,
    },
}

LIGHTING_THRESHOLDS = {
    "daylight": {"mean_min": 0.42, "p90_min": 0.55},
    "low_light": {"mean_max": 0.22, "p90_max": 0.45},
    "transitional_mean_max": 0.36,
}

QUALITY_THRESHOLDS = {
    "laplacian_variance_usable_min": 8.0,
}

SETTING_LABELS = {
    "town_or_residential": "town / village / residential area",
    "industrial_site": "industrial site / yard / port",
    "rural_or_farmland": "rural / farmland",
    "mountain_or_hill": "mountain / hill",
    "road_or_highway": "road / highway",
}

SUBJECT_LABELS = {
    "snow": "snow",
    "fields": "fields",
    "roads": "roads",
    "mountains": "mountains",
    "buildings": "buildings",
    "water_or_lake": "lake / water",
}

POLICY_ALIASES = {
    "town_or_residential": (
        "town",
        "village",
        "residential",
        "built up",
        "neighborhood",
        "commercial structures",
    ),
    "industrial_site": (
        "industrial",
        "yard",
        "port",
        "factory",
        "warehouse",
        "storage facility",
        "complex",
        "containers",
    ),
    "rural_or_farmland": (
        "rural",
        "farmland",
        "field",
        "fields",
        "agricultural",
        "countryside",
        "farm",
    ),
    "mountain_or_hill": (
        "mountain",
        "mountains",
        "hill",
        "hills",
        "valley",
        "range",
    ),
    "road_or_highway": (
        "road",
        "roads",
        "street",
        "streets",
        "highway",
        "lane",
    ),
    "snow": ("snow", "snowy", "snow-covered", "frozen", "winter"),
    "fields": ("field", "fields", "farmland"),
    "roads": ("road", "roads", "street", "streets", "highway"),
    "mountains": ("mountain", "mountains", "hill", "hills", "range"),
    "buildings": ("building", "buildings", "houses", "structures"),
    "water_or_lake": ("lake", "water", "river", "frozen lake"),
    "overcast": ("overcast", "cloudy", "hazy"),
}

SETTING_CONFLICT_PAIRS = (
    ("industrial_site", "rural_or_farmland"),
    ("industrial_site", "town_or_residential"),
)

AUTO_USABLE_STABLE_FIELDS = frozenset({
    "visual.content_presence",
    "subject.people_presence",
    "subject.category",
    "setting.category",
    "environment.context",
    "environment.weather",
    "lighting.model_time",
    "camera_motion.model_state",
    "subject.motion",
    "composition.shot_scale",
    "composition.canvas_layout",
    "text.burned_in_presence",
    "quality.severe_issue",
    "camera_motion.state",
    "camera_motion.type",
    "lighting.editing_light",
})
INDEX_PROMOTION_FIELDS = frozenset({
    "setting.category",
    "subject.category",
    "environment.weather",
    "composition.shot_scale",
    "environment.context",
    "lighting.model_time",
    "camera_motion.model_state",
    "subject.motion",
})


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def json_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def editing_policy_sha256() -> str:
    payload = {
        "policy_version": EDITING_POLICY_VERSION,
        "fact_layers": ["stable_facts", "candidate_facts", "disputed_facts"],
        "motion_thresholds": MOTION_THRESHOLDS,
        "lighting_thresholds": LIGHTING_THRESHOLDS,
        "quality_thresholds": QUALITY_THRESHOLDS,
        "aliases": POLICY_ALIASES,
        "setting_labels": SETTING_LABELS,
        "subject_labels": SUBJECT_LABELS,
        "setting_conflict_pairs": SETTING_CONFLICT_PAIRS,
        "adjudicator_fact_vote": False,
        "closed_claims_authoritative": True,
        "closed_claim_enums": CLAIM_VALUE_ENUMS,
        "closed_semantic_labels_authoritative": True,
        "closed_semantic_label_vocabulary": SEMANTIC_LABEL_VOCABULARY,
        "semantic_label_field_map": SEMANTIC_LABEL_TO_FIELD,
        "auto_usable_stable_fields": sorted(AUTO_USABLE_STABLE_FIELDS),
        "index_promotion_fields": sorted(INDEX_PROMOTION_FIELDS),
        "canvas_layout_version": CANVAS_LAYOUT_VERSION,
        "evidence_timing_rule": (
            "canonical-receipt-indices-source-times-local-times-minimum-points"
        ),
        "editing_status_policy": (
            "technical-failure-only-for-technical-errors;semantic-defects-limited;"
            "every-ready-segment-requires-promotable-two-role-stable-fact"
        ),
        "fact_evidence_binding": "explicit-evidence-ids-and-recomputed-fact-sha",
        "model_field_evidence_map": (
            "motion-binds-camera-movement-and-summary-v2"
        ),
        "auto_edit_tags": "stable-closed-facts-and-technical-motion-only",
        "open_text_aliases": "candidate-only",
        "aerial_establishing_rule": "disabled-until-grounded-closed-label",
        "technical_evidence_required": True,
        "quality_rule": "sharpness-only-advisory-not-auto-usable",
        "motion_direction_rule": {
            "minimum_normalized_translation": 0.0002,
            "axis_dominance_ratio": 1.25,
            "vote_ratio": 0.6,
            "minimum_votes": 3,
            "image_flow_is_inverted_for_camera_direction": True,
        },
        "motion_speed_thresholds": {
            "slow_below": 0.003,
            "moderate_below": 0.012,
        },
        "optical_flow_parameters": {
            "max_corners": 500,
            "quality_level": 0.01,
            "minimum_distance": 7,
            "block_size": 7,
            "window_size": [21, 21],
            "pyramid_levels": 3,
            "ransac_reprojection_threshold": 3.0,
            "ransac_iterations": 2000,
            "ransac_confidence": 0.99,
        },
    }
    return json_sha256(payload)


def is_sha256(value: Any) -> bool:
    text = str(value)
    return len(text) == 64 and all(ch in "0123456789abcdef" for ch in text.lower())


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    clip_id: str
    attempt_id: str
    chunk_id: str | None
    field_path: str
    value: Any
    source_kind: str
    source_run_id: str | None
    confidence: str
    metrics: dict[str, Any] = field(default_factory=dict)
    evidence_sha256: str = ""

    def as_row(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "clip_id": self.clip_id,
            "attempt_id": self.attempt_id,
            "chunk_id": self.chunk_id,
            "field_path": self.field_path,
            "value_json": canonical_json(self.value),
            "source_kind": self.source_kind,
            "source_run_id": self.source_run_id,
            "confidence": self.confidence,
            "metrics_json": canonical_json(self.metrics),
            "evidence_sha256": self.evidence_sha256,
        }


@dataclass(frozen=True)
class EditingFact:
    field: str
    value: Any
    confidence: str
    usable_for_auto_edit: bool
    support: tuple[str, ...]
    contradictions: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    evidence_sha256: str = ""

    def as_json(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "value": self.value,
            "confidence": self.confidence,
            "usable_for_auto_edit": self.usable_for_auto_edit,
            "support": list(self.support),
            "contradictions": list(self.contradictions),
            "evidence_ids": list(self.evidence_ids),
            "evidence_sha256": self.evidence_sha256,
        }


def make_fact(
    *,
    field: str,
    value: Any,
    confidence: str,
    usable_for_auto_edit: bool,
    support: list[str] | tuple[str, ...],
    contradictions: list[str] | tuple[str, ...] = (),
    evidence_ids: list[str] | tuple[str, ...] = (),
) -> EditingFact:
    support_tuple = tuple(sorted(dict.fromkeys(str(item) for item in support if str(item))))
    contradictions_tuple = tuple(sorted(dict.fromkeys(str(item) for item in contradictions if str(item))))
    evidence_ids_tuple = tuple(
        sorted(dict.fromkeys(str(item) for item in evidence_ids if str(item)))
    )
    payload = {
        "field": field,
        "value": value,
        "confidence": confidence,
        "usable_for_auto_edit": bool(usable_for_auto_edit),
        "support": list(support_tuple),
        "contradictions": list(contradictions_tuple),
        "evidence_ids": list(evidence_ids_tuple),
    }
    return EditingFact(
        field=field,
        value=value,
        confidence=confidence,
        usable_for_auto_edit=bool(usable_for_auto_edit),
        support=support_tuple,
        contradictions=contradictions_tuple,
        evidence_ids=evidence_ids_tuple,
        evidence_sha256=json_sha256(payload),
    )


def validate_fact(fact: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(fact.get("field"), str) or not fact["field"]:
        errors.append("fact.field must be a non-empty string")
    if fact.get("confidence") not in CONFIDENCE_LEVELS:
        errors.append("fact.confidence is invalid")
    if not isinstance(fact.get("usable_for_auto_edit"), bool):
        errors.append("fact.usable_for_auto_edit must be boolean")
    for key in ("support", "contradictions", "evidence_ids"):
        if not isinstance(fact.get(key), list) or any(not isinstance(item, str) for item in fact.get(key, [])):
            errors.append(f"fact.{key} must be a string array")
        elif fact.get(key) != sorted(dict.fromkeys(fact.get(key, []))):
            errors.append(f"fact.{key} must be canonical sorted unique")
    if fact.get("support") and not fact.get("evidence_ids"):
        errors.append("fact with declared support must reference evidence_ids")
    if not is_sha256(fact.get("evidence_sha256")):
        errors.append("fact.evidence_sha256 must be SHA-256")
    else:
        payload = {
            "field": fact.get("field"),
            "value": fact.get("value"),
            "confidence": fact.get("confidence"),
            "usable_for_auto_edit": fact.get("usable_for_auto_edit"),
            "support": sorted(dict.fromkeys(fact.get("support", []))),
            "contradictions": sorted(
                dict.fromkeys(fact.get("contradictions", []))
            ),
            "evidence_ids": sorted(dict.fromkeys(fact.get("evidence_ids", []))),
        }
        if json_sha256(payload) != fact.get("evidence_sha256"):
            errors.append("fact.evidence_sha256 does not match fact payload")
    return errors


def validate_evidence_metrics(metrics: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(metrics, dict):
        return ["evidence metrics must be an object"]
    receipt = metrics.get("sample_receipt")
    if not isinstance(receipt, dict):
        return ["evidence metrics sample_receipt is missing"]
    try:
        sample_times = [float(value) for value in receipt["sample_times"]]
        chunk_start = float(receipt["chunk_start_seconds"])
        sample_count = int(receipt["sample_count"])
    except (KeyError, TypeError, ValueError):
        return ["evidence sample_receipt timing is invalid"]
    if (
        sample_count != len(sample_times)
        or any(not math.isfinite(value) for value in sample_times)
        or sample_times != sorted(dict.fromkeys(sample_times))
    ):
        errors.append("evidence sample_receipt times are not canonical")
    for key in (
        "support_sample_indices",
        "support_sample_times",
        "support_local_times",
    ):
        value = metrics.get(key)
        if not isinstance(value, list):
            errors.append(f"evidence metrics {key} must be an array")
    try:
        indices = [int(value) for value in metrics.get("support_sample_indices", [])]
        support_times = [float(value) for value in metrics.get("support_sample_times", [])]
        local_times = [float(value) for value in metrics.get("support_local_times", [])]
        minimum = int(metrics["support_minimum_points"])
    except (KeyError, TypeError, ValueError):
        errors.append("evidence support timing metrics are invalid")
        return errors
    if indices != sorted(dict.fromkeys(indices)):
        errors.append("support_sample_indices must be canonical sorted unique")
    if any(index < 0 or index >= len(sample_times) for index in indices):
        errors.append("support_sample_indices contains an out-of-range index")
    expected_times = [sample_times[index] for index in indices if 0 <= index < len(sample_times)]
    if support_times != expected_times:
        errors.append("support_sample_times do not map to the receipt")
    if len(local_times) != len(support_times) or any(
        abs(local - (source - chunk_start)) > 1e-6
        for local, source in zip(local_times, support_times)
    ):
        errors.append("support_local_times do not map to source times")
    if minimum < 0 or minimum > len(indices):
        errors.append("support_minimum_points is invalid")
    return errors


def validate_segment_index(segment: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for key in ("start_seconds", "end_seconds"):
        if not isinstance(segment.get(key), (int, float)):
            errors.append(f"segment.{key} must be numeric")
    if (
        isinstance(segment.get("start_seconds"), (int, float))
        and isinstance(segment.get("end_seconds"), (int, float))
        and float(segment["end_seconds"]) <= float(segment["start_seconds"])
    ):
        errors.append("segment end_seconds must be greater than start_seconds")
    reasons = segment.get("adjudication_reasons", [])
    if not isinstance(reasons, list) or any(
        not isinstance(reason, str) or reason not in {
            "hard_conflict",
            "soft_conflict",
            "role_completeness",
            "report_completeness",
            "structured_list_asymmetry",
        }
        for reason in reasons
    ):
        errors.append("segment.adjudication_reasons contains an unknown reason")
    elif reasons != [
        reason
        for reason in (
            "hard_conflict",
            "soft_conflict",
            "role_completeness",
            "report_completeness",
            "structured_list_asymmetry",
        )
        if reason in reasons
    ]:
        errors.append("segment.adjudication_reasons must be canonical ordered unique")
    if "auto_edit_eligible" in segment and not isinstance(
        segment.get("auto_edit_eligible"), bool
    ):
        errors.append("segment.auto_edit_eligible must be boolean")
    if reasons and segment.get("auto_edit_eligible") is True:
        errors.append(
            "segment with adjudication_reasons cannot be auto_edit_eligible"
        )
    for layer in ("stable_facts", "candidate_facts", "disputed_facts"):
        facts = segment.get(layer)
        if not isinstance(facts, list):
            errors.append(f"{layer} must be an array")
            continue
        for fact in facts:
            if not isinstance(fact, dict):
                errors.append(f"{layer} item must be an object")
                continue
            errors.extend(f"{layer}: {error}" for error in validate_fact(fact))
            if layer != "stable_facts" and fact.get("usable_for_auto_edit") is not False:
                errors.append(f"{layer}: candidate/disputed fact cannot be auto-usable")
            if (
                layer == "stable_facts"
                and fact.get("usable_for_auto_edit") is True
                and fact.get("field") not in AUTO_USABLE_STABLE_FIELDS
            ):
                errors.append("stable_facts: field is not allowed for automatic use")
    return errors


def validate_clip_index(index: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if index.get("editing_status") not in EDITING_STATUSES:
        errors.append("editing_status is invalid")
    if index.get("semantic_status") not in SEMANTIC_STATUSES:
        errors.append("semantic_status is invalid")
    if index.get("editing_policy_version") != EDITING_POLICY_VERSION:
        errors.append("editing_policy_version is invalid")
    if index.get("editing_policy_sha256") != editing_policy_sha256():
        errors.append("editing_policy_sha256 is invalid")
    segments = index.get("segments")
    if not isinstance(segments, list) or not segments:
        errors.append("segments must be a non-empty array")
    elif any(not isinstance(item, dict) for item in segments):
        errors.append("segments must contain only objects")
    else:
        for segment in segments:
            errors.extend(validate_segment_index(segment))
        has_adjudication_reasons = any(
            bool(segment.get("adjudication_reasons")) for segment in segments
        )
        if has_adjudication_reasons and index.get("editing_status") == "index_ready":
            errors.append(
                "index_ready cannot contain segments with adjudication_reasons"
            )
        if index.get("editing_status") == "index_ready":
            if index.get("semantic_status") != "machine_reviewed":
                errors.append("index_ready requires machine_reviewed semantic_status")
            for segment in segments:
                promotable = [
                    fact
                    for fact in segment.get("stable_facts", [])
                    if isinstance(fact, dict)
                    and fact.get("usable_for_auto_edit") is True
                    and fact.get("field") in INDEX_PROMOTION_FIELDS
                ]
                if not promotable:
                    errors.append(
                        f"index_ready segment {segment.get('segment_index')} has no promotable stable fact"
                    )
    return errors
