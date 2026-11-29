"""Compilers from normalized local intent contracts into canonical blueprints."""
from __future__ import annotations

import copy
import itertools
import json
import math
from pathlib import Path
from typing import Any

try:
    from .blueprint_match import _fact_matches, build_candidate_set, build_coverage_report, validate_coverage_report
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
    from .material_inventory import validate_material_inventory
except ImportError:
    from blueprint_match import _fact_matches, build_candidate_set, build_coverage_report, validate_coverage_report
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
    from material_inventory import validate_material_inventory

ROOT = Path(__file__).resolve().parents[1]
IDEA_SCHEMA = json.loads((ROOT / "contracts/normalized_idea_brief.schema.json").read_text(encoding="utf-8"))
REFERENCE_SCHEMA = json.loads((ROOT / "contracts/reference_analysis.schema.json").read_text(encoding="utf-8"))


def _sha(value: Any, name: str) -> None:
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value): raise BlueprintError(f"invalid {name}")


def _schema(value: dict[str, Any], schema: dict[str, Any], name: str) -> None:
    try: validate_schema(value, schema)
    except ContractSchemaError as exc: raise BlueprintError(f"{name}: {exc}") from exc


def _inventory_binding(inventory: dict[str, Any]) -> dict[str, str]:
    validate_material_inventory(inventory)
    return {"semantic_database_sha256": inventory["semantic_database_sha256"], "material_inventory_sha256": inventory["material_inventory_sha256"]}


def _common(blueprint_id: str, mode: str, profile: str, delivery: str, intents: list[str], brief: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    route(mode, profile)
    binding = _inventory_binding(inventory)
    return {"schema_version": 1, "blueprint_id": blueprint_id, "mode": mode, "intent_sources": intents, "production_profile": profile, "delivery_promise": delivery, "deliverables": brief["deliverables"], "support_layers": brief.get("support_layers", []), "capability_policy": brief.get("capability_policy", {"policy_mode": "local_only", "allowed_capabilities": [], "external_generation": {"enabled": False}, "approved_records": []}), "structure": brief["structure"], "slots": brief["slots"], "coverage": {"status": "missing", "beats": [{"beat_id": beat["id"], "status": "missing", "evidence_refs": []} for beat in brief["structure"]["beats"]]}, "provenance": {"compiler": brief.get("compiler", "local-intent-compiler"), "receipts": [{"id": "intent-brief", "kind": "normalized_intent", "sha256": canonical_sha256(brief)}], "index_binding": binding}, "confidence": {"overall": 0.0, "basis": "machine_only"}, "gaps": [], "decision_references": []}


def _validate_brief(brief: dict[str, Any]) -> None:
    _schema(brief, IDEA_SCHEMA, "normalized idea brief")
    profile = brief["production_profile"]
    spec = route("create", profile)
    if brief.get("delivery_promise", spec["default_delivery_promise"]) != spec["default_delivery_promise"]: raise BlueprintError("normalized brief delivery promise does not match profile")
    beat_ids = [beat["id"] for beat in brief["structure"]["beats"]]
    if len(set(beat_ids)) != len(beat_ids): raise BlueprintError("normalized brief beat ids must be unique")
    slot_ids = [slot["id"] for slot in brief["slots"]]
    if len(set(slot_ids)) != len(slot_ids): raise BlueprintError("normalized brief slot ids must be unique")
    for slot in brief["slots"]:
        if slot["beat_id"] not in beat_ids: raise BlueprintError("normalized brief slot beat_id is unknown")
        requirement_ids = [requirement["id"] for requirement in slot["semantic_requirements"]]
        if len(set(requirement_ids)) != len(requirement_ids): raise BlueprintError("normalized brief requirement ids must be unique")
        for requirement in slot["semantic_requirements"]:
            if requirement["required"] and requirement["eligibility_layer"] != "stable_only": raise BlueprintError("required normalized requirement must be stable_only")


def _validate_reference_analysis(reference_analysis: dict[str, Any]) -> None:
    _schema(reference_analysis, REFERENCE_SCHEMA, "reference analysis")
    expected_analysis = canonical_sha256({"reference_file": reference_analysis["reference_file"], "shots": reference_analysis["shots"]})
    if reference_analysis["analysis_receipt"]["analysis_sha256"] != expected_analysis: raise BlueprintError("reference analysis content SHA mismatch")
    receipt_unsigned = {key: value for key, value in reference_analysis["analysis_receipt"].items() if key != "receipt_sha256"}
    if reference_analysis["analysis_receipt"]["receipt_sha256"] != canonical_sha256(receipt_unsigned): raise BlueprintError("reference receipt content SHA mismatch")
    shot_ids = [shot["id"] for shot in reference_analysis["shots"]]
    if len(set(shot_ids)) != len(shot_ids): raise BlueprintError("reference shot ids must be unique")
    for shot in reference_analysis["shots"]:
        if shot["out_seconds"] <= shot["in_seconds"]: raise BlueprintError("reference shot range must be positive")
        for frame in shot["evidence_frames"]:
            if "time_seconds" in frame and not shot["in_seconds"] <= frame["time_seconds"] <= shot["out_seconds"]: raise BlueprintError("reference frame is outside shot range")


def _status(statuses: list[str]) -> str:
    unique = set(statuses)
    if len(unique) == 1: return statuses[0]
    return "mixed"


def _evidence_ids(items: list[dict[str, Any]]) -> list[str]:
    return sorted({ref["evidence_id"] for item in items for basis in item.get("basis", []) for ref in basis.get("evidence_refs", [])})


def _finalize(blueprint: dict[str, Any], inventory: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two-pass finalization: assess, write blueprint state, then hash coverage."""
    assessment = build_coverage_report(blueprint, inventory)
    report_by_slot = {slot["slot_id"]: slot for slot in assessment["slots"]}
    beats = []
    gaps = []
    for beat in blueprint["structure"]["beats"]:
        slot_reports = [report_by_slot[slot["id"]] for slot in blueprint["slots"] if slot["beat_id"] == beat["id"]]
        beat_status = _status([item["status"] for item in slot_reports]) if slot_reports else "missing"
        beat_evidence = _evidence_ids([item for report in slot_reports for key in ("stable_supports", "candidate_only_hints", "disputed_warnings") for item in report[key]])
        beats.append({"beat_id": beat["id"], "status": beat_status, "evidence_refs": beat_evidence})
        for report in slot_reports:
            if report["status"] != "supported":
                gaps.append({"id": f"coverage-gap-{report['slot_id']}", "severity": "blocking" if report["status"] == "missing" and next(slot for slot in blueprint["slots"] if slot["id"] == report["slot_id"])["required"] else "warning", "description": f"slot {report['slot_id']} coverage is {report['status']}", "status": "open"})
    blueprint["coverage"] = {"status": assessment["aggregate_status"], "beats": beats}
    blueprint["gaps"] = gaps
    confidence = {"supported": 0.9, "weak": 0.5, "missing": 0.0, "mixed": 0.35}[assessment["aggregate_status"]]
    blueprint["confidence"] = {"overall": confidence, "basis": "machine_only"}
    validate_blueprint(blueprint)
    final_report = build_coverage_report(blueprint, inventory)
    validate_coverage_report(final_report, blueprint, inventory)
    if final_report["blueprint_sha256"] != canonical_sha256(blueprint): raise BlueprintError("coverage blueprint SHA finalization mismatch")
    if final_report["aggregate_status"] != blueprint["coverage"]["status"]: raise BlueprintError("coverage status finalization mismatch")
    return blueprint, final_report


def compile_create(brief: dict[str, Any], inventory: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile an Agent-normalized idea brief; no natural-language parsing occurs here."""
    _validate_brief(brief)
    profile = brief["production_profile"]
    blueprint = _common(brief["blueprint_id"], "create", profile, brief.get("delivery_promise", route("create", profile)["default_delivery_promise"]), ["user_idea"], brief, inventory)
    validate_blueprint(blueprint)
    return _finalize(blueprint, inventory)


def _fact_key(fact: dict[str, Any]) -> tuple[str, str]:
    return str(fact["field"]), json.dumps(fact["value"], sort_keys=True, ensure_ascii=False, allow_nan=False)


def discover_directions(inventory: dict[str, Any], profile: str = "story_montage", limit: int = 3) -> list[dict[str, Any]]:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10:
        raise BlueprintError("limit must be an integer within 1..10")
    validate_material_inventory(inventory); route("discover", profile)
    combinations: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}
    for clip in inventory["clips"]:
        for segment in clip["segments"]:
            if clip["editing_status"] != "index_ready" or segment.get("quality", {}).get("usable") is not True: continue
            facts = [fact for fact in segment["stable_facts"] if fact.get("usable_for_auto_edit") is True]
            unique_facts = {_fact_key(fact): fact for fact in facts}
            for size in range(2, min(3, len(unique_facts)) + 1):
                for keys in itertools.combinations(sorted(unique_facts), size):
                    record = combinations.setdefault(keys, {"count": 0, "evidence_ids": set(), "segments": set()})
                    record["count"] += 1; record["segments"].add((clip["clip_id"], clip["attempt_id"], segment["segment_index"]))
                    for key in keys: record["evidence_ids"].update(ref["evidence_id"] for ref in unique_facts[key].get("evidence_refs", []))
    ranked = sorted(combinations.items(), key=lambda item: (-item[1]["count"], -len(item[0]), item[0]))
    directions = []
    signatures: list[set[tuple[str, str]]] = []
    for index, (keys, record) in enumerate(ranked, 1):
        key_set = set(keys)
        if any(key_set <= previous for previous in signatures): continue
        signatures.append(key_set)
        requirements = [{"id": f"direction-{index}-r{position}", "field": field, "accepted_values": [json.loads(value)], "required": True, "match": "exact", "eligibility_layer": "stable_only"} for position, (field, value) in enumerate(keys, 1)]
        directions.append({"direction_id": f"discover-{profile}-{len(directions) + 1}", "production_profile": profile, "title": " + ".join(f"{field}={json.loads(value)}" for field, value in keys), "requirements": requirements, "supported_fields": [{"field": field, "value": json.loads(value), "segment_count": record["count"], "evidence_ids": sorted(record["evidence_ids"])} for field, value in keys], "weak_beats": [], "missing_beats": [], "blocking_gaps": [], "material_inventory_sha256": inventory["material_inventory_sha256"]})
        if len(directions) >= limit: break
    if not directions:
        directions.append({"direction_id": f"discover-{profile}-gap", "production_profile": profile, "title": "insufficient stable co-occurrence", "requirements": [], "supported_fields": [], "weak_beats": [], "missing_beats": [], "blocking_gaps": [{"id": "discover-gap", "reason": "no two-field stable evidence combination"}], "material_inventory_sha256": inventory["material_inventory_sha256"]})
    return directions


def _finite_seconds(value: Any, name: str) -> float:
    try: result = float(value)
    except (TypeError, ValueError) as exc: raise BlueprintError(f"{name} must be numeric") from exc
    if not math.isfinite(result): raise BlueprintError(f"{name} must be finite")
    return result


def discover_shot_structure(direction: dict[str, Any], inventory: dict[str, Any], total_duration_seconds: float, *, max_shot_duration_seconds: float = 6.0) -> dict[str, Any]:
    """Split a discover total output duration into real per-shot slot durations.

    Total output duration and per-shot slot duration are distinct concepts: a
    montage is planned with a per-shot duration ceiling (`max_shot_duration_seconds`,
    default 6.0 for story montage).  Starting from the smallest shot count that
    respects the ceiling, the planner looks for the first count where at least
    that many distinct segments satisfying every required stable fact can each
    fill `total / count` seconds; retrieval may crop a longer segment down to a
    slot target, so no exact duration sums are required.  Slots are
    approximately equal and their durations sum exactly to the total (the last
    slot absorbs the floating-point remainder).  Raises BlueprintError when no
    shot count up to the number of distinct support segments is feasible, so an
    unsupported direction is not compilable at that total duration.
    """
    validate_material_inventory(inventory)
    profile = direction.get("production_profile"); route("discover", profile)
    if direction.get("material_inventory_sha256") != inventory["material_inventory_sha256"]: raise BlueprintError("discover direction inventory SHA mismatch")
    if direction.get("blocking_gaps") or not direction.get("requirements"): raise BlueprintError("discover direction is not compilable")
    total = _finite_seconds(total_duration_seconds, "target_duration_seconds")
    if total <= 0 or total > 3600: raise BlueprintError("target_duration_seconds must be within 0..3600")
    max_shot = _finite_seconds(max_shot_duration_seconds, "max_shot_duration_seconds")
    if max_shot <= 0 or max_shot > 3600: raise BlueprintError("max_shot_duration_seconds must be within 0..3600")
    support = []
    for clip in inventory["clips"]:
        if clip["editing_status"] != "index_ready": continue
        for segment in clip["segments"]:
            if segment.get("quality", {}).get("usable") is not True: continue
            if not all(_fact_matches(segment["stable_facts"], requirement, layer="stable_only") for requirement in direction["requirements"]): continue
            duration = _finite_seconds(segment["end_seconds"], "segment end") - _finite_seconds(segment["start_seconds"], "segment start")
            support.append(duration)
    if not support: raise BlueprintError("discover direction has no usable stable support segment")
    minimum_shots = max(1, math.ceil(total / max_shot))
    targets = None
    for shot_count in range(minimum_shots, len(support) + 1):
        per_shot = total / shot_count
        candidate_targets = [per_shot] * (shot_count - 1) + [total - per_shot * (shot_count - 1)]
        if sum(1 for duration in support if duration >= max(candidate_targets)) >= shot_count:
            targets = candidate_targets
            break
    if targets is None:
        raise BlueprintError(f"discover direction is not compilable at target_duration_seconds={total:g}: fewer than {minimum_shots} distinct stable support segments can fill per-shot slots of at most {max_shot:g}s")
    beats = [{"id": f"b{index + 1}", "order": index, "role": "material_hook", "duration_seconds": float(target)} for index, target in enumerate(targets)]
    slots = [{"id": f"s{index + 1}", "beat_id": f"b{index + 1}", "required": True, "target_duration_seconds": float(target), "visual_query": direction["title"], "semantic_requirements": copy.deepcopy(direction["requirements"]), "editorial_role": "material-supported candidate; strict frame review required"} for index, target in enumerate(targets)]
    return {"structure": {"beats": beats, "ending": {"kind": "button"}}, "slots": slots}


def _require_discover_candidate_support(blueprint: dict[str, Any], inventory: dict[str, Any]) -> None:
    """Fail-closed discover gate: every required slot must keep at least one
    automatic-eligible candidate whose stable basis covers all required stable
    facts after deterministic cross-slot retrieval dedup."""
    candidate_artifact = build_candidate_set(blueprint, inventory)
    by_slot = {row["slot_id"]: row["candidates"] for row in candidate_artifact["slots"]}
    for slot in blueprint["slots"]:
        if not slot["required"]: continue
        required_ids = {requirement["id"] for requirement in slot["semantic_requirements"] if requirement["required"]}
        rows = by_slot.get(slot["id"], [])
        if not any(row["automatic_eligible"] and required_ids <= {basis["requirement_id"] for basis in row["stable_match_basis"]} for row in rows):
            raise BlueprintError(f"discover direction is not compilable: required slot {slot['id']} has no automatic-eligible candidate satisfying all required stable facts at target_duration_seconds={slot['target_duration_seconds']}")


def compile_discovered_direction(direction: dict[str, Any], inventory: dict[str, Any], *, blueprint_id: str | None = None, slots: list[dict[str, Any]] | None = None, structure: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_material_inventory(inventory)
    profile = direction.get("production_profile"); route("discover", profile)
    if direction.get("material_inventory_sha256") != inventory["material_inventory_sha256"]: raise BlueprintError("discover direction inventory SHA mismatch")
    if direction.get("blocking_gaps") or not direction.get("requirements"): raise BlueprintError("discover direction is not compilable")
    if not slots or not structure: raise BlueprintError("selected discover direction requires normalized slots and structure")
    selected_slots = copy.deepcopy(slots)
    direction_keys = {(req["field"], json.dumps(req["accepted_values"], sort_keys=True, ensure_ascii=False)) for req in direction["requirements"]}
    related = False
    for slot in selected_slots:
        for req in slot["semantic_requirements"]:
            if (req["field"], json.dumps(req["accepted_values"], sort_keys=True, ensure_ascii=False)) in direction_keys: related = True
    if not related: raise BlueprintError("selected slots are unrelated to discover direction")
    for slot in selected_slots:
        existing_keys = {(req["field"], json.dumps(req["accepted_values"], sort_keys=True, ensure_ascii=False)) for req in slot["semantic_requirements"]}
        existing_ids = {req["id"] for req in slot["semantic_requirements"]}
        for req in direction["requirements"]:
            key = (req["field"], json.dumps(req["accepted_values"], sort_keys=True, ensure_ascii=False))
            if key not in existing_keys and req["id"] not in existing_ids:
                slot["semantic_requirements"].append(copy.deepcopy(req)); existing_keys.add(key); existing_ids.add(req["id"])
    brief = {"brief_version": "mac-intent-brief-1", "blueprint_id": blueprint_id or direction["direction_id"], "production_profile": profile, "deliverables": [{"id": "hero", "kind": "hero_cut"}], "structure": structure, "slots": selected_slots, "support_layers": [], "capability_policy": {"policy_mode": "local_only", "allowed_capabilities": [], "external_generation": {"enabled": False}, "approved_records": []}}
    _validate_brief(brief)
    blueprint = _common(brief["blueprint_id"], "discover", profile, route("discover", profile)["default_delivery_promise"], ["material_scope"], brief, inventory)
    validate_blueprint(blueprint)
    blueprint, report = _finalize(blueprint, inventory)
    _require_discover_candidate_support(blueprint, inventory)
    return blueprint, report


def compile_reference(reference_analysis: dict[str, Any], inventory: dict[str, Any], *, blueprint_id: str, profile: str = "story_montage", structure: dict[str, Any], slots: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_material_inventory(inventory); route("remake", profile); _validate_reference_analysis(reference_analysis)
    brief = {"brief_version": "mac-intent-brief-1", "blueprint_id": blueprint_id, "production_profile": profile, "deliverables": [{"id": "hero", "kind": "hero_cut"}], "structure": structure, "slots": slots, "support_layers": [], "capability_policy": {"policy_mode": "local_only", "allowed_capabilities": [], "external_generation": {"enabled": False}, "approved_records": []}}
    _validate_brief(brief)
    blueprint = _common(blueprint_id, "remake", profile, route("remake", profile)["default_delivery_promise"], ["reference"], brief, inventory)
    blueprint["reference_extension"] = {"reference_file": reference_analysis["reference_file"], "analysis_receipt": reference_analysis["analysis_receipt"], "shots": reference_analysis["shots"]}
    validate_blueprint(blueprint)
    return _finalize(blueprint, inventory)


def compile_reference_strict(reference_mechanical_analysis: dict[str, Any], reference_frame_review: dict[str, Any], inventory: dict[str, Any], *, blueprint_id: str, profile: str = "story_montage", structure: dict[str, Any], slots: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Upgrade a local mechanical reference only after strict frame review.

    Phase 16's `compile_reference` remains a compatibility compiler for its
    content-addressed mechanical fixture.  This Phase 17 entry point is the
    only path that places a frame-review receipt into a remake blueprint.
    """
    try:
        from .phase17_contracts import validate_reference_frame_review, validate_reference_mechanical_analysis, _strict_reference_projection, _strict_reviewed_shots_projection
    except ImportError:  # pragma: no cover
        from phase17_contracts import validate_reference_frame_review, validate_reference_mechanical_analysis, _strict_reference_projection, _strict_reviewed_shots_projection
    validate_reference_mechanical_analysis(reference_mechanical_analysis)
    validate_reference_frame_review(reference_frame_review, reference_mechanical_analysis)
    reference_file, receipt, shots = _strict_reference_projection(reference_mechanical_analysis)
    mechanical_contract = {"status": "verified", "reference_file": reference_file, "analysis_receipt": receipt, "shots": shots}
    _schema(mechanical_contract, REFERENCE_SCHEMA, "strict reference contract")
    blueprint, _ = compile_reference(mechanical_contract, inventory, blueprint_id=blueprint_id, profile=profile, structure=structure, slots=slots)
    blueprint["reference_extension"]["strict_review_receipt_sha256"] = reference_frame_review["reference_frame_review_sha256"]
    reviewed_shots = _strict_reviewed_shots_projection(reference_mechanical_analysis, reference_frame_review)
    blueprint["reference_extension"]["reviewed_shots"] = reviewed_shots
    blueprint["reference_extension"]["visual_grammar"] = {"version": "reference-frame-review-v1", "shot_ids": [shot["id"] for shot in reviewed_shots]}
    validate_blueprint(blueprint)
    return _finalize(blueprint, inventory)
