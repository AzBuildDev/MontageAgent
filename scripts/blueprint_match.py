"""Coverage feasibility and deterministic candidate recall for v9 inventory."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

try:
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from .material_inventory import InventoryError, segment_provenance_receipt_sha256, validate_material_inventory
except ImportError:
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from material_inventory import InventoryError, segment_provenance_receipt_sha256, validate_material_inventory

ROOT = Path(__file__).resolve().parents[1]
COVERAGE_SCHEMA = json.loads((ROOT / "contracts/coverage_report.schema.json").read_text(encoding="utf-8"))
CANDIDATE_SCHEMA = json.loads((ROOT / "contracts/candidate_set.schema.json").read_text(encoding="utf-8"))
SHA = re.compile(r"^[0-9a-f]{64}$")


def _finite(value: Any, name: str) -> float:
    try: result = float(value)
    except (TypeError, ValueError) as exc: raise BlueprintError(f"{name} must be numeric") from exc
    if not math.isfinite(result): raise BlueprintError(f"{name} must be finite")
    return result


def _token(value: Any) -> str:
    return " ".join(str(value).casefold().replace("_", " ").replace("-", " ").split()) if value is not None else ""


def _value_matches(value: Any, accepted: list[Any], mode: str) -> bool:
    value_token = _token(value)
    return any((value == wanted if mode == "exact" else _token(wanted) in value_token or value_token in _token(wanted)) for wanted in accepted)


def _fact_matches(facts: list[dict[str, Any]], requirement: dict[str, Any], *, layer: str, require_usable: bool = True) -> list[dict[str, Any]]:
    return [fact for fact in facts if fact.get("field") == requirement["field"] and (not require_usable or fact.get("usable_for_auto_edit") is True) and _value_matches(fact.get("value"), requirement["accepted_values"], requirement["match"]) and (layer == "any" or requirement["eligibility_layer"] == layer)]


def _usable(segment: dict[str, Any], clip: dict[str, Any], target_duration: float) -> bool:
    return clip["editing_status"] == "index_ready" and _finite(segment["end_seconds"], "segment end") - _finite(segment["start_seconds"], "segment start") >= target_duration and segment.get("quality", {}).get("usable") is True


def _earliest_available_window(segment_start: float, segment_end: float, target_duration: float, reserved: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Earliest half-open [start, start+target) window inside the segment that
    avoids every reserved range for the same clip.  Boundary-touching is not
    an overlap.  Pure and deterministic; the returned end never exceeds
    segment_end and None means no contiguous window of target length remains.
    """
    blocked = sorted((start, end) for start, end in reserved if end > segment_start and start < segment_end)
    merged: list[tuple[float, float]] = []
    for start, end in blocked:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    cursor = segment_start
    for start, end in merged:
        if cursor + target_duration <= start:
            return cursor, cursor + target_duration
        if end > cursor:
            cursor = end
    if cursor + target_duration <= segment_end:
        return cursor, cursor + target_duration
    return None


def _fact_basis(facts: list[dict[str, Any]], requirement: dict[str, Any], layer: str = "stable_only", *, require_usable: bool = True) -> list[dict[str, Any]]:
    result = []
    for fact in _fact_matches(facts, requirement, layer=layer, require_usable=require_usable):
        result.append({"requirement_id": requirement["id"], "field": fact.get("field"), "value": fact.get("value"), "fact_evidence_sha256": fact.get("evidence_sha256"), "evidence_refs": fact.get("evidence_refs", [])})
    return result


def _all_segments(inventory: dict[str, Any]):
    for clip in inventory["clips"]:
        for segment in clip["segments"]:
            yield clip, segment


def _artifact_schema(value: dict[str, Any], schema: dict[str, Any], path: str = "$") -> None:
    try: validate_schema(value, schema, path=path)
    except ContractSchemaError as exc: raise BlueprintError(str(exc)) from exc


def _hash_checked(artifact: dict[str, Any], field: str) -> None:
    expected = artifact.get(field)
    unsigned = {key: value for key, value in artifact.items() if key != field}
    if expected != canonical_sha256(unsigned): raise BlueprintError(f"{field} mismatch")


def build_coverage_report(blueprint: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    validate_blueprint(blueprint); validate_material_inventory(inventory)
    inventory_sha = inventory["material_inventory_sha256"]
    binding = blueprint["provenance"]["index_binding"]
    if binding["material_inventory_sha256"] != inventory_sha or binding["semantic_database_sha256"] != inventory["semantic_database_sha256"]: raise BlueprintError("coverage inventory trust anchor mismatch")
    reports = []; blocking = []
    for slot in blueprint["slots"]:
        requirements = slot["semantic_requirements"]
        stable_supports = []; candidate_hints = []; disputed = []; usable_count = 0
        for clip, segment in _all_segments(inventory):
            if not _usable(segment, clip, float(slot["target_duration_seconds"])): continue
            usable_count += 1
            stable = []; candidate = []; dispute = []
            for requirement in requirements:
                stable.extend(_fact_basis(segment["stable_facts"], requirement))
                candidate.extend(_fact_basis(segment["candidate_facts"], requirement, layer="any", require_usable=False))
                dispute.extend(_fact_basis(segment["disputed_facts"], requirement, layer="any", require_usable=False))
            if stable: stable_supports.append({"beat_id": slot["beat_id"], "clip_id": clip["clip_id"], "attempt_id": clip["attempt_id"], "segment_index": segment["segment_index"], "basis": stable})
            if candidate: candidate_hints.append({"beat_id": slot["beat_id"], "clip_id": clip["clip_id"], "attempt_id": clip["attempt_id"], "segment_index": segment["segment_index"], "basis": candidate})
            if dispute: disputed.append({"beat_id": slot["beat_id"], "clip_id": clip["clip_id"], "attempt_id": clip["attempt_id"], "segment_index": segment["segment_index"], "basis": dispute})
        required = [requirement for requirement in requirements if requirement["required"]]
        supported = [item for item in stable_supports if all(_fact_matches(next(segment["stable_facts"] for c, segment in _all_segments(inventory) if c["clip_id"] == item["clip_id"] and c["attempt_id"] == item["attempt_id"] and segment["segment_index"] == item["segment_index"]), req, layer="stable_only") for req in required)]
        if supported: status = "supported"
        elif candidate_hints or stable_supports or disputed: status = "weak"
        else: status = "missing"
        if slot["required"] and status == "missing": blocking.append({"slot_id": slot["id"], "beat_id": slot["beat_id"], "reason": "no usable stable or traceable exploratory candidate"})
        reports.append({"slot_id": slot["id"], "status": status, "stable_supports": stable_supports, "candidate_only_hints": candidate_hints, "disputed_warnings": disputed, "usable_segment_count": usable_count})
    statuses = [item["status"] for item in reports]
    aggregate = "supported" if all(s == "supported" for s in statuses) else "missing" if all(s == "missing" for s in statuses) else "weak" if all(s == "weak" for s in statuses) else "mixed"
    report = {"schema_version": 1, "coverage_report_id": f"coverage-{blueprint['blueprint_id']}", "blueprint_sha256": canonical_sha256(blueprint), "material_inventory_sha256": inventory_sha, "aggregate_status": aggregate, "slots": reports, "blocking_gaps": blocking}
    report["coverage_report_sha256"] = canonical_sha256(report)
    return report


def validate_coverage_report(report: dict[str, Any], blueprint: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    validate_blueprint(blueprint); validate_material_inventory(inventory)
    _artifact_schema(report, COVERAGE_SCHEMA); _hash_checked(report, "coverage_report_sha256")
    if report["blueprint_sha256"] != canonical_sha256(blueprint) or report["material_inventory_sha256"] != inventory["material_inventory_sha256"]: raise BlueprintError("coverage trust anchor mismatch")
    expected = build_coverage_report(blueprint, inventory)
    if {key: value for key, value in report.items() if key != "coverage_report_sha256"} != {key: value for key, value in expected.items() if key != "coverage_report_sha256"}: raise BlueprintError("coverage artifact does not match frozen blueprint/inventory")
    if len({slot["slot_id"] for slot in report["slots"]}) != len(report["slots"]): raise BlueprintError("coverage slot ids must be unique")
    return report


def _lexical_score(query: str, segment: dict[str, Any]) -> int:
    haystack = " ".join(_token(tag) for tag in segment.get("tags", []))
    return sum(1 for token in _token(query).split() if token and token in haystack)


def _candidate_fact_matches(segment: dict[str, Any], requirements: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    result = []
    for requirement in requirements:
        for basis in _fact_basis(segment[field], requirement, layer="any" if field != "stable_facts" else "stable_only", require_usable=field == "stable_facts"):
            basis = dict(basis); basis["evidence_refs"] = [_candidate_evidence(ref, segment["provenance"]["chunk_id"]) for ref in basis.get("evidence_refs", [])]; result.append(basis)
    return result


def _candidate_evidence(ref: dict[str, Any], chunk_id: str) -> dict[str, Any]:
    return {"evidence_id": ref["evidence_id"], "evidence_sha256": ref["evidence_row_sha256"], "field_path": ref["field_path"], "source_kind": ref["source_kind"], "chunk_id": chunk_id}


def _candidate_receipt(candidate: dict[str, Any]) -> str:
    return segment_provenance_receipt_sha256(
        clip_id=candidate["clip_id"], attempt_id=candidate["attempt_id"], segment_index=candidate["segment_index"],
        start_seconds=candidate["segment_start_seconds"], end_seconds=candidate["segment_end_seconds"],
        source_sha256=candidate["source_sha256"], current_index_sha256=candidate["current_index_sha256"],
        editing_policy_version=candidate["editing_policy_version"], editing_policy_sha256=candidate["editing_policy_sha256"],
        provenance={"chunk_id": candidate["chunk_id"], "run_ids": candidate["run_ids"]},
        evidence=candidate["segment_evidence_identities"],
    )


SCORER_VERSION = "stable-fact-lexical-v1"


def _unique_candidate_evidence(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique = {(item["evidence_id"], item["evidence_sha256"]): item for group in groups for basis in group for item in basis.get("evidence_refs", [])}
    return [unique[key] for key in sorted(unique)]


def build_candidate_set(blueprint: dict[str, Any], inventory: dict[str, Any], top_k: int = 5, *, scorer_version: str = SCORER_VERSION) -> dict[str, Any]:
    validate_blueprint(blueprint); validate_material_inventory(inventory)
    if not isinstance(top_k, int) or top_k < 1: raise BlueprintError("top_k must be positive")
    if scorer_version != SCORER_VERSION: raise BlueprintError("unsupported candidate scorer version")
    binding = blueprint["provenance"]["index_binding"]
    if binding["material_inventory_sha256"] != inventory["material_inventory_sha256"] or binding["semantic_database_sha256"] != inventory["semantic_database_sha256"]: raise BlueprintError("candidate inventory trust anchor mismatch")
    slot_outputs = []
    reserved_ranges: list[tuple[str, float, float]] = []
    cross_slot_dedup = len(blueprint["slots"]) > 1
    for slot in blueprint["slots"]:
        candidates = []
        for clip, segment in _all_segments(inventory):
            if not _usable(segment, clip, float(slot["target_duration_seconds"])): continue
            requirements = slot["semantic_requirements"]
            stable_basis = _candidate_fact_matches(segment, requirements, "stable_facts")
            candidate_basis = _candidate_fact_matches(segment, requirements, "candidate_facts")
            disputed = _candidate_fact_matches(segment, requirements, "disputed_facts")
            required_ok = all(_fact_matches(segment["stable_facts"], req, layer="stable_only") for req in requirements if req["required"])
            if not required_ok and not candidate_basis and not disputed: continue
            target = float(slot["target_duration_seconds"]); segment_start = float(segment["start_seconds"]); segment_end = float(segment["end_seconds"])
            start = segment_start; end = start + target
            if cross_slot_dedup:
                clip_reserved = [(range_start, range_end) for clip_id, range_start, range_end in reserved_ranges if clip_id == clip["clip_id"]]
                available = _earliest_available_window(segment_start, segment_end, target, clip_reserved)
                if available is None: continue
                start, end = available
            score = len(stable_basis) * 100 + len(candidate_basis) * 10 + _lexical_score(slot["visual_query"], segment)
            candidate = {"score": score, "relative_path": clip["relative_path"], "source_sha256": clip["source_sha256"], "clip_id": clip["clip_id"], "attempt_id": clip["attempt_id"], "segment_index": segment["segment_index"], "semantic_database_sha256": inventory["semantic_database_sha256"], "material_inventory_sha256": inventory["material_inventory_sha256"], "current_index_sha256": clip["index_sha256"], "segment_start_seconds": segment_start, "segment_end_seconds": segment_end, "source_start_seconds": start, "source_end_seconds": end, "editing_policy_version": clip["editing_policy_version"], "editing_policy_sha256": clip["editing_policy_sha256"], "chunk_id": segment["provenance"]["chunk_id"], "run_ids": segment["provenance"].get("run_ids", {}), "segment_provenance_receipt_sha256": segment["segment_provenance_receipt_sha256"], "segment_evidence_identities": [{"evidence_id": row["evidence_id"], "evidence_sha256": row["evidence_sha256"]} for row in segment["evidence"]], "stable_match_basis": stable_basis if required_ok else [], "candidate_only_matches": candidate_basis, "disputed_warnings": disputed, "evidence_receipts": _unique_candidate_evidence(stable_basis, candidate_basis, disputed), "candidate_tier": "automatic_eligible" if required_ok and not candidate_basis and not disputed and stable_basis else "exploratory_only", "automatic_eligible": bool(required_ok and not candidate_basis and not disputed and stable_basis), "overlap_group": f"{clip['clip_id']}:{segment['segment_index']}"}
            if candidate["segment_provenance_receipt_sha256"] != _candidate_receipt(candidate): raise BlueprintError("inventory segment provenance receipt mismatch")
            candidates.append(candidate)
        if blueprint["mode"] == "discover":
            candidates.sort(key=lambda item: (0 if item["automatic_eligible"] else 1, -item["score"], item["relative_path"], item["segment_index"], item["source_start_seconds"]))
        else:
            candidates.sort(key=lambda item: (-item["score"], item["relative_path"], item["segment_index"], item["source_start_seconds"]))
        selected = candidates[:top_k]
        for rank, candidate in enumerate(selected, 1): candidate["rank"] = rank
        automatic_pool = []
        suppressed_overlaps = []
        for candidate in selected:
            overlaps = [other for other in selected if other is not candidate and other["clip_id"] == candidate["clip_id"] and candidate["source_start_seconds"] < other["source_end_seconds"] and other["source_start_seconds"] < candidate["source_end_seconds"]]
            candidate["overlap_group"] = f"overlap:{candidate['clip_id']}:{min([candidate['segment_index'], *[other['segment_index'] for other in overlaps]])}" if overlaps else f"unique:{candidate['clip_id']}:{candidate['segment_index']}"
            if candidate["automatic_eligible"] and any(other["clip_id"] == candidate["clip_id"] and other["source_start_seconds"] < candidate["source_end_seconds"] and candidate["source_start_seconds"] < other["source_end_seconds"] for other in automatic_pool):
                owner = next(other for other in automatic_pool if other["clip_id"] == candidate["clip_id"] and other["source_start_seconds"] < candidate["source_end_seconds"] and candidate["source_start_seconds"] < other["source_end_seconds"])
                candidate["automatic_eligible"] = False; candidate["candidate_tier"] = "exploratory_only"; candidate["suppression_reason"] = f"overlap_suppressed_by_rank_{owner['rank']}"; suppressed_overlaps.append({"rank": candidate["rank"], "suppressed_by_rank": owner["rank"], "reason": "overlapping source range"})
            if candidate["automatic_eligible"]: automatic_pool.append(candidate)
        if cross_slot_dedup and selected:
            primary = next((candidate for candidate in selected if candidate["automatic_eligible"]), selected[0])
            reserved_ranges.append((primary["clip_id"], primary["source_start_seconds"], primary["source_end_seconds"]))
        slot_outputs.append({"slot_id": slot["id"], "review_required": bool(selected), "suppressed_overlaps": suppressed_overlaps, "candidates": selected})
    artifact = {"schema_version": 1, "candidate_set_id": f"candidates-{blueprint['blueprint_id']}", "blueprint_sha256": canonical_sha256(blueprint), "semantic_database_sha256": inventory["semantic_database_sha256"], "material_inventory_sha256": inventory["material_inventory_sha256"], "retrieval_parameters": {"top_k": top_k, "scorer_version": scorer_version}, "slots": slot_outputs}
    artifact["candidate_set_sha256"] = canonical_sha256(artifact)
    return artifact


def validate_candidate_set(candidate_set: dict[str, Any], blueprint: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    """Validate only against the frozen blueprint/inventory trust anchors.

    The expected artifact is rebuilt from recorded retrieval parameters and
    compared without its self-hash, preventing self-consistent tampering.
    """
    if blueprint is None or inventory is None: raise BlueprintError("candidate validation requires blueprint and frozen inventory")
    validate_blueprint(blueprint); validate_material_inventory(inventory)
    _artifact_schema(candidate_set, CANDIDATE_SCHEMA); _hash_checked(candidate_set, "candidate_set_sha256")
    if candidate_set["blueprint_sha256"] != canonical_sha256(blueprint): raise BlueprintError("candidate blueprint SHA mismatch")
    if candidate_set["semantic_database_sha256"] != inventory["semantic_database_sha256"] or candidate_set["material_inventory_sha256"] != inventory["material_inventory_sha256"]: raise BlueprintError("candidate set inventory identity mismatch")
    parameters = candidate_set["retrieval_parameters"]
    expected = build_candidate_set(blueprint, inventory, top_k=parameters["top_k"], scorer_version=parameters["scorer_version"])
    unsigned = {key: value for key, value in candidate_set.items() if key != "candidate_set_sha256"}
    expected_unsigned = {key: value for key, value in expected.items() if key != "candidate_set_sha256"}
    if unsigned != expected_unsigned: raise BlueprintError("candidate artifact does not match deterministic retrieval")
    return candidate_set
