"""Deterministic v9 policy for building editing facts from cached v8 evidence."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

try:
    from scripts.native_video_contract import SEMANTIC_LABEL_TO_FIELD
    from scripts.native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        AUTO_USABLE_STABLE_FIELDS,
        INDEX_PROMOTION_FIELDS,
        POLICY_ALIASES,
        SETTING_CONFLICT_PAIRS,
        SETTING_LABELS,
        SUBJECT_LABELS,
        EditingFact,
        EvidenceItem,
        editing_policy_sha256,
        json_sha256,
        make_fact,
    )
    from scripts.native_video_editing_evidence import make_evidence
except ModuleNotFoundError:
    from native_video_contract import SEMANTIC_LABEL_TO_FIELD
    from native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        AUTO_USABLE_STABLE_FIELDS,
        INDEX_PROMOTION_FIELDS,
        POLICY_ALIASES,
        SETTING_CONFLICT_PAIRS,
        SETTING_LABELS,
        SUBJECT_LABELS,
        EditingFact,
        EvidenceItem,
        editing_policy_sha256,
        json_sha256,
        make_fact,
    )
    from native_video_editing_evidence import make_evidence


ROLE_SOURCE_KIND = {
    "generator": "qwen_generator",
    "blind_reviewer": "gemma_blind_reviewer",
    "adjudicator": "gemma_adjudicator",
}

# Closed reasons are shared by the v9 editing policy and the additive v2
# contract.  Keep the order on the wire stable across Windows and the Mac
# receiver.  They are policy reasons, not extra persisted hard/soft conflicts.
ADJUDICATION_REASON_ORDER = (
    "hard_conflict",
    "soft_conflict",
    "role_completeness",
    "report_completeness",
    "structured_list_asymmetry",
)
ADJUDICATION_REASON_SET = frozenset(ADJUDICATION_REASON_ORDER)
STRUCTURED_LIST_COMPLETENESS_FIELDS = (
    "subjects",
    "actions",
    "visible_text",
    "quality_issues",
)
REPORT_SUBJECT_ALIASES = {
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
}
SEMANTIC_SUBJECT_LABELS = frozenset(
    {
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
    }
)


@dataclass(frozen=True)
class AdjudicationStatusRule:
    """Frozen published-status constraint for one closed reason set."""

    priority: str
    allowed_semantic_statuses: tuple[str, ...]
    preferred_semantic_status: str
    editing_status: str = "index_limited"
    auto_edit_eligible: bool = False


def adjudication_status_rule(
    *,
    review_mode: str,
    adjudication_reasons: list[str] | tuple[str, ...],
) -> AdjudicationStatusRule | None:
    """Return the one frozen status rule shared by builders and validators.

    Hard and soft conflicts outrank completeness.  Completeness in turn
    outranks a bare structured-list asymmetry.  A clean dual-model segment has
    no reason-specific status override and remains subject to the ordinary
    evidence and editing gates.
    """

    if review_mode == "fast":
        return AdjudicationStatusRule(
            priority="fast_mode",
            allowed_semantic_statuses=("unverified",),
            preferred_semantic_status="unverified",
        )
    if review_mode not in {"standard", "conflict_review"}:
        raise ValueError(f"unsupported review mode: {review_mode}")
    reason_set = set(adjudication_reasons)
    unknown = reason_set - ADJUDICATION_REASON_SET
    if unknown:
        raise ValueError(
            "unknown adjudication reasons: " + ", ".join(sorted(unknown))
        )
    if "hard_conflict" in reason_set:
        return AdjudicationStatusRule(
            priority="hard_conflict",
            allowed_semantic_statuses=("rejected_machine_conflict",),
            preferred_semantic_status="rejected_machine_conflict",
        )
    if "soft_conflict" in reason_set:
        return AdjudicationStatusRule(
            priority="soft_conflict",
            allowed_semantic_statuses=("needs_review",),
            preferred_semantic_status="needs_review",
        )
    if reason_set & {"role_completeness", "report_completeness"}:
        return AdjudicationStatusRule(
            priority="completeness",
            allowed_semantic_statuses=("unverified",),
            preferred_semantic_status="unverified",
        )
    if "structured_list_asymmetry" in reason_set:
        return AdjudicationStatusRule(
            priority="structured_list_asymmetry",
            allowed_semantic_statuses=("unverified", "needs_review"),
            preferred_semantic_status="needs_review",
        )
    return None


def structured_list_asymmetry(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
) -> bool:
    """Return whether a closed structured list is empty on only one side."""

    if not isinstance(generator, Mapping) or not isinstance(reviewer, Mapping):
        return False
    return any(
        isinstance(generator.get(field), list)
        and isinstance(reviewer.get(field), list)
        and bool(generator[field]) != bool(reviewer[field])
        for field in STRUCTURED_LIST_COMPLETENESS_FIELDS
    )


def report_completeness_dispute(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
) -> bool:
    """Match the v9 report-completeness disputed-fact rule.

    A report that leaves ``subjects`` empty while its free-text summary names
    a closed subject is incomplete even when the other model does not emit a
    corresponding hard/soft conflict.  This must still enter the closed
    adjudication-reason list and close automatic editing eligibility.
    """

    for report in (generator, reviewer):
        if not isinstance(report, Mapping):
            continue
        subjects = report.get("subjects")
        if isinstance(subjects, list) and subjects:
            continue
        if _report_completeness_dispute(report):
            return True
    return False


def _report_completeness_dispute(report: Mapping[str, Any] | None) -> bool:
    """Apply the frozen Retrieval v2 closed subject completeness rule."""

    if not isinstance(report, Mapping):
        return False
    subjects = report.get("subjects")
    if isinstance(subjects, list) and subjects:
        return False
    normalized = re.sub(
        r"\s+",
        " ",
        str(report.get("summary", "") or "")
        .strip()
        .lower()
        .replace("_", " ")
        .replace("-", " "),
    )
    summary_categories = {
        category
        for category, aliases in REPORT_SUBJECT_ALIASES.items()
        if any(alias in normalized for alias in aliases)
    }
    claims = report.get("claims")
    structured_categories: set[str] = set()
    if isinstance(claims, Mapping) and claims.get("people_presence") == "present":
        structured_categories.add("person")
    labels = report.get("semantic_labels")
    if isinstance(labels, list):
        for item in labels:
            if (
                isinstance(item, Mapping)
                and str(item.get("label", "")) in SEMANTIC_SUBJECT_LABELS
            ):
                structured_categories.add(str(item["label"]))
    return bool(summary_categories - structured_categories)


def canonical_adjudication_reasons(
    *,
    conflicts: list[dict[str, str]] | tuple[Any, ...] = (),
    generator: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Derive the closed reasons that make a segment editing-limited.

    ``conflict_count`` is intentionally not part of this helper.  Only
    persisted hard/soft conflict rows count toward that field; completeness
    and role/report provenance reasons never inflate it.
    """

    found: set[str] = set()
    for conflict in conflicts:
        if isinstance(conflict, dict):
            kind = str(conflict.get("kind", ""))
            field = str(conflict.get("field", ""))
        else:
            kind = str(getattr(conflict, "kind", ""))
            field = str(getattr(conflict, "field", ""))
        if kind == "hard":
            found.add("hard_conflict")
        elif kind == "soft":
            found.add("soft_conflict")
        elif kind == "provenance" and (
            field == "role_completeness" or field.startswith("role_completeness.")
        ):
            found.add("role_completeness")
        elif kind == "provenance" and (
            field == "report_completeness" or field.startswith("report_completeness.")
        ):
            found.add("report_completeness")
    if structured_list_asymmetry(generator, reviewer):
        found.add("structured_list_asymmetry")
    if report_completeness_dispute(generator, reviewer):
        found.add("report_completeness")
    return tuple(reason for reason in ADJUDICATION_REASON_ORDER if reason in found)

SETTING_CONFLICTS = {
    frozenset(pair)
    for pair in SETTING_CONFLICT_PAIRS
}

@dataclass(frozen=True)
class EditingStatusDecision:
    status: str
    reasons: tuple[str, ...]


def model_evidence_for_report(
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    role: str,
    run: Any,
    report: dict[str, Any],
) -> list[EvidenceItem]:
    if role not in {"generator", "blind_reviewer", "adjudicator"}:
        raise ValueError(f"unsupported role: {role}")
    source_kind = ROLE_SOURCE_KIND[role]
    run_id = str(run["run_id"])
    report_sha = json_sha256(report)
    sample_times = tuple(
        float(value)
        for value in json.loads(run["sample_times_json"] or "[]")
    )
    runtime = json.loads(run["runtime_config_json"] or "{}")
    chunk_start = float(runtime["chunk_start_seconds"])
    receipt = {
        "sample_count": int(run["sample_count"]),
        "sample_times": list(sample_times),
        "sample_fps": float(run["sample_fps"]),
        "sample_width": int(run["sample_width"]),
        "sample_height": int(run["sample_height"]),
        "sample_plan_sha256": str(run["sample_plan_sha256"]),
        "sample_pixels_sha256": str(run["sample_pixels_sha256"]),
        "decoder": json.loads(run["raw_output_json"] or "{}").get("decoder"),
        "chunk_start_seconds": chunk_start,
        "chunk_end_seconds": float(runtime["chunk_end_seconds"]),
    }
    if len(sample_times) != receipt["sample_count"]:
        raise ValueError("run sample receipt count mismatch")

    def metrics(indices: list[int], minimum: int) -> dict[str, Any]:
        ordered = sorted(dict.fromkeys(int(index) for index in indices))
        if any(index < 0 or index >= len(sample_times) for index in ordered):
            raise ValueError("model evidence sample index is out of range")
        return {
            "sample_receipt": receipt,
            "support_sample_indices": ordered,
            "support_sample_times": [sample_times[index] for index in ordered],
            "support_local_times": [
                round(sample_times[index] - chunk_start, 9) for index in ordered
            ],
            "support_minimum_points": minimum,
            "role": role,
            "report_sha256": report_sha,
        }

    evidence: list[EvidenceItem] = []
    claims = report.get("claims", {})
    claim_evidence = report.get("claim_evidence", {})
    for field, value in claims.items():
        indices = list(claim_evidence.get(field, []))
        minimum = 0 if value == "unknown" else 2 if value in {"moving", "mixed"} else 1
        evidence.append(
            make_evidence(
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=chunk_id,
                field_path=f"claims.{field}",
                value=value,
                source_kind=source_kind,
                source_run_id=run_id,
                confidence="unknown" if value == "unknown" else "medium",
                metrics=metrics(indices, minimum),
            )
        )
    for item in report.get("semantic_labels", []):
        label = str(item["label"])
        indices = list(item["sample_indices"])
        evidence.append(
            make_evidence(
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=chunk_id,
                field_path=f"semantic_labels.{label}",
                value=label,
                source_kind=source_kind,
                source_run_id=run_id,
                confidence="medium",
                metrics=metrics(indices, 1),
            )
        )
    all_indices = list(range(len(sample_times)))
    evidence.append(
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="frame_reads",
            value=report.get("frame_reads", []),
            source_kind=source_kind,
            source_run_id=run_id,
            confidence="medium",
            metrics=metrics(all_indices, len(all_indices)),
        )
    )
    for index, value in enumerate(report.get("visible_text", [])):
        evidence.append(
            make_evidence(
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=chunk_id,
                field_path=f"visible_text.{index}",
                value=value,
                source_kind=source_kind,
                source_run_id=run_id,
                confidence="medium",
                metrics=metrics([], 0),
            )
        )
    for field_path in ("summary", "subjects", "actions", "scene.setting", "scene.weather"):
        value = _field_value(report, field_path)
        if value not in (None, "", [], {}):
            evidence.append(
                make_evidence(
                    clip_id=clip_id,
                    attempt_id=attempt_id,
                    chunk_id=chunk_id,
                    field_path=field_path,
                    value=value,
                    source_kind=source_kind,
                    source_run_id=run_id,
                    confidence="medium",
                    metrics=metrics([], 0),
                )
            )
    return evidence


def build_segment_editing_index(
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    segment_index: int,
    start_seconds: float,
    end_seconds: float,
    reports_by_role: dict[str, dict[str, Any]],
    run_ids_by_role: dict[str, str],
    technical_analysis: dict[str, Any],
    technical_evidence: list[EvidenceItem],
    model_evidence: list[EvidenceItem],
    stored_conflicts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    stored_conflicts = stored_conflicts or []
    generator = reports_by_role.get("generator", {})
    reviewer = reports_by_role.get("blind_reviewer", {})
    stable: list[EditingFact] = []
    candidate: list[EditingFact] = []
    disputed: list[EditingFact] = []

    evidence_by_source = _evidence_by_source(model_evidence + technical_evidence)
    technical_motion = technical_analysis["motion"]
    technical_light = technical_analysis["lighting"]
    technical_quality = technical_analysis["quality"]
    stable.extend(_technical_motion_facts(technical_motion, evidence_by_source))
    stable.extend(_technical_lighting_quality_facts(technical_light, technical_quality, evidence_by_source))
    stable.extend(_technical_canvas_facts(technical_analysis.get("canvas", {}), evidence_by_source))

    model_categories = {
        "generator": _semantic_categories(generator),
        "blind_reviewer": _semantic_categories(reviewer),
    }
    stable.extend(_model_agreement_facts(model_categories, evidence_by_source))
    candidate.extend(_model_candidate_facts(model_categories, evidence_by_source))
    disputed.extend(_model_disputed_facts(model_categories, evidence_by_source))
    candidate.extend(_action_candidate_facts(reports_by_role, evidence_by_source))
    disputed.extend(
        _motion_disputed_facts(
            reports_by_role,
            technical_motion,
            evidence_by_source,
        )
    )
    candidate.extend(
        _motion_candidate_facts(
            reports_by_role,
            technical_motion,
            evidence_by_source,
        )
    )
    disputed.extend(_completeness_facts(reports_by_role, evidence_by_source))
    disputed.extend(_stored_conflict_facts(stored_conflicts, evidence_by_source))
    adjudication_reasons = canonical_adjudication_reasons(
        conflicts=stored_conflicts,
        generator=generator,
        reviewer=reviewer,
    )

    stable_json = _dedupe_facts(stable)
    candidate_json = _dedupe_facts(candidate)
    disputed_json = _dedupe_facts(disputed)
    promotable_facts = [
        fact
        for fact in stable_json
        if fact.get("usable_for_auto_edit") is True
        and fact.get("field") in INDEX_PROMOTION_FIELDS
    ]
    editor_tags = _editor_tags(stable_json, technical_motion)
    motion_json = {
        "state": technical_motion["state"],
        "type": technical_motion["type"],
        "direction": technical_motion["direction"],
        "speed": technical_motion.get("speed", "unknown"),
        "confidence": technical_motion["confidence"],
        "source": "optical_flow_and_affine_transform",
    }
    lighting_json = {
        "editing_light": _editing_light_for_segment(
            technical_light["editing_light"],
            disputed_json,
        ),
        "confidence": technical_light["confidence"],
        "source": "luminance",
    }
    quality_json = {
        "usable": technical_quality["usable"],
        "confidence": technical_quality["confidence"],
        "source": "image_quality",
    }
    stable_subjects = _stable_subjects(stable_json)
    environment = _environment(stable_json, lighting_json)
    uncertainties = _uncertainties(disputed_json, motion_json)
    segment = {
        "segment_index": segment_index,
        "start_seconds": round(float(start_seconds), 6),
        "end_seconds": round(float(end_seconds), 6),
        "stable_subjects": stable_subjects,
        "environment": environment,
        "camera_motion": motion_json,
        "lighting": lighting_json,
        "quality": quality_json,
        "candidate_actions": _candidate_actions(candidate_json),
        "setting_candidates": _setting_candidates(candidate_json),
        "editor_tags": editor_tags,
        "uncertainties": uncertainties,
        "editor_summary": _editor_summary(
            stable_subjects,
            environment,
            motion_json,
            editor_tags,
            candidate_json,
            disputed_json,
        ),
        "stable_facts": stable_json,
        "candidate_facts": candidate_json,
        "disputed_facts": disputed_json,
        # Keep the closed reason list in the v9 index JSON so its validator,
        # downstream v2 builder, and Mac receiver observe the same policy
        # decision.  This does not add a SQLite column or change the frozen
        # Retrieval v1 DDL.
        "adjudication_reasons": list(adjudication_reasons),
        "auto_edit_eligible": bool(promotable_facts and not adjudication_reasons),
        "provenance": {
            "chunk_id": chunk_id,
            "attempt_id": attempt_id,
            "run_ids": run_ids_by_role,
            "model_fact_vote_roles": ["generator", "blind_reviewer"],
            "adjudicator_used_for_fact_vote": False,
            "technical_sources": sorted(
                [
                    "optical_flow",
                    "affine_transform",
                    "luminance",
                    "image_quality",
                    *( ["derived_policy"] if technical_analysis.get("canvas") else [] ),
                ]
            ),
            "editing_policy_version": EDITING_POLICY_VERSION,
            "editing_policy_sha256": editing_policy_sha256(),
        },
    }
    return segment


def clip_index_json(
    *,
    clip_id: str,
    attempt_id: str,
    source_sha256: str,
    relative_path: str,
    original_semantic_status: str,
    semantic_status: str,
    editing_status: str,
    segments: list[dict[str, Any]],
    technical_failures: list[str],
    editing_status_reasons: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "source_sha256": source_sha256,
        "relative_path": relative_path,
        "original_final_status": original_semantic_status,
        "semantic_status": semantic_status,
        "editing_status": editing_status,
        "editing_policy_version": EDITING_POLICY_VERSION,
        "editing_policy_sha256": editing_policy_sha256(),
        "segments": segments,
        "technical_failures": technical_failures,
        "editing_status_reasons": list(editing_status_reasons),
    }


def editing_status_for_clip(
    *,
    segments: list[dict[str, Any]],
    technical_failures: list[str],
    hard_conflict_count: int,
    original_semantic_status: str = "machine_reviewed",
) -> str:
    return reduce_editing_status(
        segments=segments,
        technical_failures=technical_failures,
        hard_conflict_count=hard_conflict_count,
        original_semantic_status=original_semantic_status,
    ).status


def reduce_editing_status(
    *,
    segments: list[dict[str, Any]],
    technical_failures: list[str],
    hard_conflict_count: int,
    original_semantic_status: str,
) -> EditingStatusDecision:
    reasons: list[str] = []
    if technical_failures:
        return EditingStatusDecision("technical_failure", ("technical_evidence_failure",))
    if original_semantic_status != "machine_reviewed":
        reasons.append(f"semantic_status_{original_semantic_status}")
    if hard_conflict_count:
        reasons.append("hard_claim_conflict")
    for segment in segments:
        reasons_for_segment = segment.get("adjudication_reasons", ())
        if isinstance(reasons_for_segment, (list, tuple)):
            for reason in reasons_for_segment:
                if reason in ADJUDICATION_REASON_SET:
                    reasons.append(
                        f"adjudication_{reason}"
                    )
        stable = [
            fact
            for fact in segment.get("stable_facts", [])
            if fact.get("usable_for_auto_edit")
            and fact.get("field") in AUTO_USABLE_STABLE_FIELDS
        ]
        promotable = [
            fact for fact in stable if fact.get("field") in INDEX_PROMOTION_FIELDS
        ]
        if not promotable:
            reasons.append(f"segment_{segment.get('segment_index')}_semantic_insufficiency")
    status = "index_limited" if reasons else "index_ready"
    return EditingStatusDecision(status, tuple(dict.fromkeys(reasons)))


def semantic_status_for_clip(
    *,
    original_status: str,
    segments: list[dict[str, Any]],
) -> str:
    if original_status == "verified":
        return original_status
    adjudication_reasons = tuple(
        reason
        for reason in ADJUDICATION_REASON_ORDER
        if any(
            reason in segment.get("adjudication_reasons", ())
            for segment in segments
        )
    )
    status_rule = adjudication_status_rule(
        review_mode="conflict_review",
        adjudication_reasons=adjudication_reasons,
    )
    if status_rule is not None:
        return status_rule.preferred_semantic_status
    technical_model_motion_conflicts = [
        fact
        for segment in segments
        for fact in segment.get("disputed_facts", [])
        if fact.get("field") == "camera_motion.model_state"
        and "optical_flow" in fact.get("contradictions", [])
    ]
    if original_status == "machine_reviewed" and technical_model_motion_conflicts:
        return "needs_review"
    return original_status


def _technical_motion_facts(
    motion: dict[str, Any],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    state_evidence = evidence_by_source.get(("camera_motion.state", "optical_flow"), [])
    transform_evidence = evidence_by_source.get(("camera_motion.transform", "affine_transform"), [])
    facts = [
        _fact_from_evidence(
            field="camera_motion.state",
            value=motion["state"],
            confidence=motion["confidence"],
            usable_for_auto_edit=motion["state"] in {"moving", "static"},
            support=["optical_flow"],
            evidence=state_evidence,
        ),
        _fact_from_evidence(
            field="camera_motion.type",
            value=motion["type"],
            confidence=motion["confidence"],
            usable_for_auto_edit=motion["type"] in {"global_translation", "translation_and_scale", "scale", "rotation_or_orbit", "static"},
            support=["affine_transform"],
            evidence=transform_evidence,
        ),
        _fact_from_evidence(
            field="camera_motion.direction",
            value=motion["direction"],
            confidence=motion["confidence"],
            usable_for_auto_edit=False,
            support=["affine_transform"],
            evidence=transform_evidence,
        ),
    ]
    return facts


def _technical_lighting_quality_facts(
    lighting: dict[str, Any],
    quality: dict[str, Any],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    return [
        _fact_from_evidence(
            field="lighting.editing_light",
            value=lighting["editing_light"],
            confidence=lighting["confidence"],
            usable_for_auto_edit=lighting["editing_light"] != "unknown",
            support=["luminance"],
            evidence=evidence_by_source.get(("lighting.editing_light", "luminance"), []),
        ),
        _fact_from_evidence(
            field="quality.usable",
            value=quality["usable"],
            confidence=quality["confidence"],
            usable_for_auto_edit=False,
            support=["image_quality"],
            evidence=evidence_by_source.get(
                ("quality.usable", "image_quality"),
                [],
            ),
        ),
    ]


def _technical_canvas_facts(
    canvas: dict[str, Any],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    value = canvas.get("aggregate")
    if value not in {"full_frame", "portrait_insert", "other_matted", "mixed"}:
        return []
    return [
        _fact_from_evidence(
            field="composition.canvas_layout",
            value=value,
            confidence="high",
            usable_for_auto_edit=True,
            support=["derived_policy"],
            evidence=evidence_by_source.get(
                ("composition.canvas_layout", "derived_policy"),
                [],
            ),
        )
    ]


def _model_agreement_facts(
    model_categories: dict[str, dict[str, set[str]]],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    left = model_categories["generator"]
    right = model_categories["blind_reviewer"]
    for field in sorted(set(left) | set(right)):
        shared = left.get(field, set()) & right.get(field, set())
        for value in sorted(shared):
            facts.append(
                _fact_from_evidence(
                    field=field,
                    value=value,
                    confidence="high",
                    usable_for_auto_edit=True,
                    support=["qwen_generator", "gemma_blind_reviewer"],
                    evidence=_model_field_evidence(field, evidence_by_source, value=value),
                )
            )
    return facts


def _model_candidate_facts(
    model_categories: dict[str, dict[str, set[str]]],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    left = model_categories["generator"]
    right = model_categories["blind_reviewer"]
    for role, source in (("generator", "qwen_generator"), ("blind_reviewer", "gemma_blind_reviewer")):
        own = model_categories[role]
        other = right if role == "generator" else left
        for field, values in sorted(own.items()):
            for value in sorted(values - other.get(field, set())):
                incompatible = [
                    other_value
                    for other_value in other.get(field, set())
                    if _label_values_incompatible(field, value, other_value)
                    and _label_supports_overlap(
                        field,
                        value,
                        source,
                        other_value,
                        "gemma_blind_reviewer" if role == "generator" else "qwen_generator",
                        evidence_by_source,
                    )
                ]
                if incompatible:
                    continue
                facts.append(
                    _fact_from_evidence(
                        field=field,
                        value=value,
                        confidence="medium",
                        usable_for_auto_edit=False,
                        support=[source],
                        evidence=_model_field_evidence(field, evidence_by_source, value=value),
                    )
                )
    return facts


def _model_disputed_facts(
    model_categories: dict[str, dict[str, set[str]]],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    left = model_categories["generator"]
    right = model_categories["blind_reviewer"]
    for field in ("setting.category", "composition.shot_scale"):
        left_values = left.get(field, set())
        right_values = right.get(field, set())
        for left_value in sorted(left_values):
            if any(
                _label_values_incompatible(field, left_value, right_value)
                and _label_supports_overlap(
                    field,
                    left_value,
                    "qwen_generator",
                    right_value,
                    "gemma_blind_reviewer",
                    evidence_by_source,
                )
                for right_value in right_values
            ):
                facts.append(
                    _fact_from_evidence(
                        field=field,
                        value=left_value,
                        confidence="medium",
                        usable_for_auto_edit=False,
                        support=["qwen_generator"],
                        contradictions=["gemma_blind_reviewer"],
                        evidence=_model_field_evidence(field, evidence_by_source, value=left_value),
                    )
                )
        for right_value in sorted(right_values):
            if any(
                _label_values_incompatible(field, right_value, left_value)
                and _label_supports_overlap(
                    field,
                    right_value,
                    "gemma_blind_reviewer",
                    left_value,
                    "qwen_generator",
                    evidence_by_source,
                )
                for left_value in left_values
            ):
                facts.append(
                    _fact_from_evidence(
                        field=field,
                        value=right_value,
                        confidence="medium",
                        usable_for_auto_edit=False,
                        support=["gemma_blind_reviewer"],
                        contradictions=["qwen_generator"],
                        evidence=_model_field_evidence(field, evidence_by_source, value=right_value),
                    )
                )
    return facts


def _action_candidate_facts(
    reports_by_role: dict[str, dict[str, Any]],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    for role, source in (("generator", "qwen_generator"), ("blind_reviewer", "gemma_blind_reviewer")):
        report = reports_by_role.get(role, {})
        actions = report.get("actions", [])
        if not isinstance(actions, list):
            continue
        for action in sorted({str(item).strip().lower() for item in actions if str(item).strip()}):
            facts.append(
                _fact_from_evidence(
                    field="action.candidate",
                    value=action,
                    confidence="medium",
                    usable_for_auto_edit=False,
                    support=[source],
                    evidence=_model_field_evidence("actions", evidence_by_source),
                )
            )
    return facts


def _motion_disputed_facts(
    reports_by_role: dict[str, dict[str, Any]],
    technical_motion: dict[str, Any],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    technical_state = technical_motion["state"]
    generator_state = _model_motion_state(reports_by_role.get("generator", {}))
    reviewer_state = _model_motion_state(reports_by_role.get("blind_reviewer", {}))
    if (
        generator_state not in {"moving", "static"}
        or generator_state != reviewer_state
        or technical_state not in {"moving", "static"}
        or generator_state == technical_state
    ):
        return []
    return [
        _fact_from_evidence(
            field="camera_motion.model_state",
            value=generator_state,
            confidence="high",
            usable_for_auto_edit=False,
            support=["qwen_generator", "gemma_blind_reviewer"],
            contradictions=["optical_flow"],
            evidence=(
                _model_field_evidence(
                    "camera_motion.model_state",
                    evidence_by_source,
                    value=generator_state,
                )
                + evidence_by_source.get(
                    ("camera_motion.state", "optical_flow"),
                    [],
                )
            ),
        )
    ]


def _motion_candidate_facts(
    reports_by_role: dict[str, dict[str, Any]],
    technical_motion: dict[str, Any],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    if technical_motion["state"] != "moving":
        return facts
    for role, source in (("generator", "qwen_generator"), ("blind_reviewer", "gemma_blind_reviewer")):
        direction = _model_motion_direction(reports_by_role.get(role, {}))
        if not direction:
            continue
        facts.append(
            _fact_from_evidence(
                field="camera_motion.model_direction",
                value=direction,
                confidence=_model_motion_confidence(reports_by_role[role]),
                usable_for_auto_edit=False,
                support=[source],
                evidence=_model_field_evidence("camera_movement", evidence_by_source),
            )
        )
    return facts


def _completeness_facts(
    reports_by_role: dict[str, dict[str, Any]],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    for role, source in (("generator", "qwen_generator"), ("blind_reviewer", "gemma_blind_reviewer")):
        report = reports_by_role.get(role, {})
        subjects = report.get("subjects")
        if isinstance(subjects, list) and subjects:
            continue
        if _report_completeness_dispute(report):
            facts.append(
                _fact_from_evidence(
                    field="report_completeness.subjects",
                    value="subjects_empty_but_summary_mentions_subjects",
                    confidence="medium",
                    usable_for_auto_edit=False,
                    support=[source],
                    contradictions=["derived_policy"],
                    evidence=_model_field_evidence("summary", evidence_by_source),
                )
            )
    return facts


def _stored_conflict_facts(
    stored_conflicts: list[dict[str, str]],
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> list[EditingFact]:
    facts: list[EditingFact] = []
    field_map = {
        "claims.visual_content_presence": "visual.content_presence",
        "claims.people_presence": "subject.people_presence",
        "claims.indoor_outdoor": "environment.context",
        "claims.day_night": "lighting.model_time",
        "claims.camera_motion": "camera_motion.model_state",
        "claims.subject_motion": "subject.motion",
        "claims.burned_in_text": "text.burned_in_presence",
        "claims.severe_quality_issue": "quality.severe_issue",
    }
    for conflict in stored_conflicts:
        if conflict.get("kind") not in {"hard", "soft"}:
            continue
        claim_path = str(conflict.get("field", ""))
        fact_field = field_map.get(claim_path)
        match = re.fullmatch(
            r"generator=(['\"])(.*?)\1; reviewer=(['\"])(.*?)\3",
            str(conflict.get("detail", "")),
        )
        if fact_field is None or match is None:
            continue
        values = (match.group(2), match.group(4))
        for value, source, other in (
            (values[0], "qwen_generator", "gemma_blind_reviewer"),
            (values[1], "gemma_blind_reviewer", "qwen_generator"),
        ):
            evidence = [
                item
                for item in evidence_by_source.get((claim_path, source), [])
                if item.value == value
            ]
            facts.append(
                _fact_from_evidence(
                    field=fact_field,
                    value=value,
                    confidence="medium",
                    usable_for_auto_edit=False,
                    support=[source],
                    contradictions=[other, "derived_policy"],
                    evidence=evidence,
                )
            )
    return facts


def _semantic_categories(report: dict[str, Any]) -> dict[str, set[str]]:
    categories: dict[str, set[str]] = {}
    claims = report.get("claims", {}) if isinstance(report.get("claims"), dict) else {}
    claim_fields = {
        "visual_content_presence": "visual.content_presence",
        "people_presence": "subject.people_presence",
        "indoor_outdoor": "environment.context",
        "day_night": "lighting.model_time",
        "camera_motion": "camera_motion.model_state",
        "subject_motion": "subject.motion",
        "burned_in_text": "text.burned_in_presence",
        "severe_quality_issue": "quality.severe_issue",
    }
    for claim, field in claim_fields.items():
        value = claims.get(claim)
        if value not in {None, "unknown", "mixed"}:
            categories.setdefault(field, set()).add(str(value))
    if claims.get("people_presence") == "present":
        categories.setdefault("subject.category", set()).add("person")
    for item in report.get("semantic_labels", []):
        if not isinstance(item, dict):
            continue
        label = str(item.get("label", ""))
        field = SEMANTIC_LABEL_TO_FIELD.get(label)
        if field:
            categories.setdefault(field, set()).add(label)
    return categories


def _categories_from_text(text: str) -> set[str]:
    normalized = _normalized(text)
    found: set[str] = set()
    for category, aliases in POLICY_ALIASES.items():
        if any(alias in normalized for alias in aliases):
            found.add(category)
    return found


def _model_light_category(report: dict[str, Any]) -> str | None:
    scene = report.get("scene", {}) if isinstance(report.get("scene"), dict) else {}
    text = _normalized(
        " ".join(
            [
                str(scene.get("day_night", "")),
                str(scene.get("weather", "")),
                " ".join(str(item) for item in report.get("lighting", []) if isinstance(item, str)),
            ]
        )
    )
    if "night" in text:
        return "low_light"
    if any(token in text for token in ("dusk", "twilight", "dawn", "sunset", "blue hour")):
        return "transitional_light"
    if "day" in text or "daylight" in text:
        return "daylight"
    return None


def _model_motion_state(report: dict[str, Any]) -> str:
    claims = report.get("claims", {})
    if isinstance(claims, dict) and claims.get("camera_motion") in {"moving", "static"}:
        return str(claims["camera_motion"])
    return "unknown"


def _model_motion_direction(report: dict[str, Any]) -> str | None:
    movements = report.get("camera_movement", [])
    if not isinstance(movements, list):
        return None
    for movement in movements:
        if not isinstance(movement, dict):
            continue
        text = _normalized(" ".join(str(movement.get(key, "")) for key in ("type", "direction", "evidence")))
        for direction in ("right", "left", "up", "down"):
            if direction in text:
                prefix = "pan_" if "pan" in text else "model_"
                return prefix + direction
    return None


def _model_motion_confidence(report: dict[str, Any]) -> str:
    values: list[float] = []
    movements = report.get("camera_movement", [])
    if isinstance(movements, list):
        for movement in movements:
            if isinstance(movement, dict) and isinstance(movement.get("confidence"), (int, float)):
                values.append(float(movement["confidence"]))
    if not values:
        return "low"
    confidence = max(values)
    if confidence >= 0.8:
        return "high"
    if confidence >= 0.5:
        return "medium"
    return "low"


def _field_value(report: dict[str, Any], field_path: str) -> Any:
    value: Any = report
    for part in field_path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _evidence_by_source(evidence: list[EvidenceItem]) -> dict[tuple[str, str], list[EvidenceItem]]:
    result: dict[tuple[str, str], list[EvidenceItem]] = {}
    for item in evidence:
        result.setdefault((item.field_path, item.source_kind), []).append(item)
    return result


def _model_field_evidence(
    field: str,
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
    *,
    value: Any | None = None,
) -> list[EvidenceItem]:
    claim_paths = {
        "visual.content_presence": "claims.visual_content_presence",
        "subject.people_presence": "claims.people_presence",
        "environment.context": "claims.indoor_outdoor",
        "lighting.model_time": "claims.day_night",
        "camera_motion.model_state": "claims.camera_motion",
        "subject.motion": "claims.subject_motion",
        "text.burned_in_presence": "claims.burned_in_text",
        "quality.severe_issue": "claims.severe_quality_issue",
    }
    evidence_value = value
    if field == "subject.category" and value == "person":
        field_paths = ("claims.people_presence",)
        evidence_value = "present"
    elif field in claim_paths:
        field_paths = (claim_paths[field],)
    elif field in {
        "setting.category",
        "subject.category",
        "environment.weather",
        "composition.shot_scale",
    } and value is not None:
        field_paths = (f"semantic_labels.{value}",)
    elif field == "camera_movement":
        field_paths = ("claims.camera_motion",)
    else:
        field_paths = (field,)
    items: list[EvidenceItem] = []
    for field_path in field_paths:
        for source_kind in ("qwen_generator", "gemma_blind_reviewer", "gemma_adjudicator"):
            items.extend(
                item
                for item in evidence_by_source.get((field_path, source_kind), [])
                if evidence_value is None or item.value == evidence_value
            )
    return items


def _fact_from_evidence(
    *,
    field: str,
    value: Any,
    confidence: str,
    usable_for_auto_edit: bool,
    support: list[str],
    evidence: list[EvidenceItem],
    contradictions: list[str] | None = None,
) -> EditingFact:
    allowed_sources = set(support) | set(contradictions or [])
    evidence_ids = [
        item.evidence_id
        for item in evidence
        if item.source_kind in allowed_sources
    ]
    return make_fact(
        field=field,
        value=value,
        confidence=confidence,
        usable_for_auto_edit=usable_for_auto_edit,
        support=support,
        contradictions=contradictions or [],
        evidence_ids=evidence_ids,
    )


def _has_setting_conflict(value: str, others: set[str]) -> bool:
    return any(frozenset({value, other}) in SETTING_CONFLICTS for other in others)


def _has_light_conflict(value: str, others: set[str]) -> bool:
    if not others:
        return False
    return value in {"daylight", "transitional_light", "low_light"} and any(other != value for other in others)


def _label_values_incompatible(field: str, left: str, right: str) -> bool:
    if left == right:
        return False
    if field == "setting.category":
        return frozenset({left, right}) in SETTING_CONFLICTS
    if field == "composition.shot_scale":
        return True
    return False


def _label_supports_overlap(
    field: str,
    left_value: str,
    left_source: str,
    right_value: str,
    right_source: str,
    evidence_by_source: dict[tuple[str, str], list[EvidenceItem]],
) -> bool:
    left_items = _model_field_evidence(
        field,
        evidence_by_source,
        value=left_value,
    )
    right_items = _model_field_evidence(
        field,
        evidence_by_source,
        value=right_value,
    )
    left_indices = {
        int(index)
        for item in left_items
        if item.source_kind == left_source
        for index in item.metrics.get("support_sample_indices", [])
    }
    right_indices = {
        int(index)
        for item in right_items
        if item.source_kind == right_source
        for index in item.metrics.get("support_sample_indices", [])
    }
    return bool(left_indices & right_indices)


def _dedupe_facts(facts: list[EditingFact]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fact in sorted(facts, key=lambda item: (item.field, json.dumps(item.value, sort_keys=True), item.evidence_sha256)):
        value = fact.as_json()
        key = json_sha256({"field": value["field"], "value": value["value"], "support": value["support"], "contradictions": value["contradictions"]})
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _editor_tags(
    stable: list[dict[str, Any]],
    motion: dict[str, Any],
) -> list[str]:
    tags: list[str] = []
    values = {str(fact.get("value")) for fact in stable}
    if "wide" in values:
        tags.append("wide")
    for category, tag in (
        ("snow", "snow"),
        ("rural_or_farmland", "rural"),
        ("town_or_residential", "built-up"),
        ("industrial_site", "industrial"),
        ("mountain_or_hill", "mountain"),
        ("road_or_highway", "road"),
        ("overcast", "overcast"),
    ):
        if category in values:
            tags.append(tag)
    if motion["state"] == "moving":
        tags.append("moving")
    if motion.get("speed") == "slow":
        tags.append("slow")
    return sorted(dict.fromkeys(tags))


def _stable_subjects(stable: list[dict[str, Any]]) -> list[str]:
    subjects = []
    for fact in stable:
        if fact.get("field") == "subject.category":
            subjects.append(SUBJECT_LABELS.get(str(fact.get("value")), str(fact.get("value"))))
    return sorted(dict.fromkeys(subjects))


def _environment(stable: list[dict[str, Any]], lighting: dict[str, Any]) -> list[str]:
    values = []
    for fact in stable:
        if fact.get("field") == "environment.context":
            values.append(str(fact.get("value")))
        if fact.get("field") == "environment.weather" and fact.get("value") == "overcast":
            values.append("overcast")
    if lighting["editing_light"] != "unknown":
        values.append(lighting["editing_light"])
    return sorted(dict.fromkeys(values))


def _candidate_actions(candidate: list[dict[str, Any]]) -> list[str]:
    return sorted(
        str(fact.get("value"))
        for fact in candidate
        if fact.get("field") == "action.candidate"
    )


def _setting_candidates(candidate: list[dict[str, Any]]) -> list[str]:
    values = []
    for fact in candidate:
        if fact.get("field") == "setting.category":
            values.append(SETTING_LABELS.get(str(fact.get("value")), str(fact.get("value"))))
    return sorted(dict.fromkeys(values))


def _uncertainties(disputed: list[dict[str, Any]], motion: dict[str, Any]) -> list[str]:
    values = []
    if motion["direction"] == "moving_direction_unspecified":
        values.append("precise camera direction")
    for fact in disputed:
        field = str(fact.get("field"))
        if field == "setting.category":
            values.append("precise setting category")
        elif field == "lighting.model_time":
            values.append("model-reported time of day")
        elif field == "camera_motion.model_state":
            values.append("model-reported camera motion")
        elif field.startswith("report_completeness"):
            values.append("model report completeness")
    return sorted(dict.fromkeys(values))


def _editing_light_for_segment(technical_light: str, disputed: list[dict[str, Any]]) -> str:
    model_lights = {
        str(fact.get("value"))
        for fact in disputed
        if fact.get("field") == "lighting.model_time"
    }
    if {"transitional_light", "low_light"}.issubset(model_lights):
        return "low_light_or_transitional"
    return technical_light


def _editor_summary(
    stable_subjects: list[str],
    environment: list[str],
    motion: dict[str, Any],
    editor_tags: list[str],
    candidate: list[dict[str, Any]],
    disputed: list[dict[str, Any]],
) -> str:
    subject_text = (
        ", ".join(stable_subjects[:4])
        if stable_subjects
        else "No independently stable subject; candidate descriptions remain unverified."
    )
    environment_text = ", ".join(environment[:4]) or "unknown environment"
    motion_text = motion["state"]
    if motion["state"] == "moving":
        motion_text = f"{motion.get('speed', 'unknown')} {motion['direction']} {motion['type']}"
    parts = [
        f"{subject_text} in {environment_text}.",
        f"Camera motion: {motion_text}.",
    ]
    if "establishing-shot" in editor_tags:
        parts.append("Suitable as an establishing shot.")
    if candidate:
        parts.append("Candidate details remain unconfirmed.")
    if disputed:
        parts.append("Some model claims are disputed.")
    return " ".join(parts)[:280]


def _normalized(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower().replace("_", " ").replace("-", " "))
