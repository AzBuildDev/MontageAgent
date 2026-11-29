"""Strict post-retrieval slot-map contract with mutually exclusive states."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

try:
    from .editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
except ImportError:
    from editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contracts" / "slot_map.schema.json"
SLOT_MAP_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
SHA = re.compile(r"^[0-9a-f]{64}$")


def slot_map_schema() -> dict[str, Any]: return SLOT_MAP_SCHEMA


def _type(value: Any, expected: str) -> bool:
    return {"object": isinstance(value, dict), "array": isinstance(value, list), "string": isinstance(value, str), "integer": isinstance(value, int) and not isinstance(value, bool), "number": isinstance(value, (int, float)) and not isinstance(value, bool)}.get(expected, True)


def _schema(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    if "$ref" in schema:
        _schema(value, SLOT_MAP_SCHEMA["$defs"][schema["$ref"].rsplit("/", 1)[1]], path); return
    if "const" in schema and value != schema["const"]: raise BlueprintError(f"{path} const mismatch")
    if "enum" in schema and value not in schema["enum"]: raise BlueprintError(f"{path} enum mismatch")
    if "type" in schema and not _type(value, schema["type"]): raise BlueprintError(f"{path} type mismatch")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0): raise BlueprintError(f"{path} too short")
        if "pattern" in schema and not SHA.fullmatch(value): raise BlueprintError(f"{path} invalid SHA")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value): raise BlueprintError(f"{path} must be finite")
        if value < schema.get("minimum", value) or value <= schema.get("exclusiveMinimum", float("-inf")): raise BlueprintError(f"{path} numeric bound")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0): raise BlueprintError(f"{path} too few items")
        for i, item in enumerate(value): _schema(item, schema.get("items", {}), f"{path}[{i}]")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - value.keys()
        if missing: raise BlueprintError(f"{path} missing {sorted(missing)}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False and set(value) - props.keys(): raise BlueprintError(f"{path} has unknown fields")
        for key, child in props.items():
            if key in value: _schema(value[key], child, f"{path}.{key}")


def _sha(value: Any, name: str) -> None:
    if not isinstance(value, str) or not SHA.fullmatch(value): raise BlueprintError(f"invalid {name}")


def _validate_binding(binding: dict[str, Any], blueprint: dict[str, Any]) -> None:
    _sha(binding["source_sha256"], "source_sha256")
    if binding["semantic_database_sha256"] != blueprint["provenance"]["index_binding"]["semantic_database_sha256"]: raise BlueprintError("source database SHA does not match blueprint")
    _sha(binding["current_index_sha256"], "current_index_sha256")
    if binding["segment_end_seconds"] <= binding["segment_start_seconds"]: raise BlueprintError("segment range must be positive")
    if binding["source_out_seconds"] <= binding["source_in_seconds"]: raise BlueprintError("source range must be positive")
    if binding["source_in_seconds"] < binding["segment_start_seconds"] or binding["source_out_seconds"] > binding["segment_end_seconds"]: raise BlueprintError("selected source range must be inside segment range")


def validate_slot_map(slot_map: dict[str, Any], blueprint: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(slot_map, dict): raise BlueprintError("slot_map must be an object")
    _schema(slot_map, SLOT_MAP_SCHEMA)
    validate_blueprint(blueprint)
    blueprint_sha = canonical_sha256(blueprint)
    if slot_map["blueprint_sha256"] != blueprint_sha: raise BlueprintError("slot_map blueprint SHA mismatch")
    if slot_map["material_inventory_sha256"] != blueprint["provenance"]["index_binding"]["material_inventory_sha256"]: raise BlueprintError("material inventory SHA does not match blueprint")
    slots = {slot["id"]: slot for slot in blueprint["slots"]}
    entries = slot_map["entries"]
    if len({entry["slot_id"] for entry in entries}) != len(entries): raise BlueprintError("duplicate slot map entry")
    by_id = {entry["slot_id"]: entry for entry in entries}
    if set(by_id) - set(slots): raise BlueprintError("slot map references unknown slot")
    for slot_id, slot in slots.items():
        entry = by_id.get(slot_id)
        if entry is None:
            if slot["required"]: raise BlueprintError("required unmatched slot must be blocking_gap")
            continue
        status = entry["status"]
        if status == "accepted":
            if set(entry) - {"slot_id", "status", "source_binding", "segment_provenance", "windows_index_evidence", "frame_review_receipt", "frame_review_evidence"}: raise BlueprintError("accepted entry has forbidden gap/rejection fields")
            required_accepted_fields = {"source_binding", "segment_provenance", "windows_index_evidence", "frame_review_receipt", "frame_review_evidence"}
            if not required_accepted_fields <= set(entry): raise BlueprintError("accepted entry is missing its complete evidence bundle")
            _validate_binding(entry["source_binding"], blueprint)
            provenance = entry["segment_provenance"]
            _sha(provenance["editing_policy_sha256"], "editing policy SHA"); _sha(provenance["provenance_receipt_sha256"], "provenance receipt SHA")
            chunks = {item["chunk_id"] for item in entry["windows_index_evidence"]}
            if chunks != {provenance["chunk_id"]}: raise BlueprintError("Windows evidence chunk does not match segment provenance")
            for item in entry["windows_index_evidence"]: _sha(item["evidence_sha256"], "Windows evidence SHA")
            receipt = entry["frame_review_receipt"]
            _sha(receipt["receipt_sha256"], "frame review receipt SHA")
            for frame in entry["frame_review_evidence"]:
                _sha(frame["frame_sha256"], "frame SHA")
                if frame["time_seconds"] < entry["source_binding"]["source_in_seconds"] or frame["time_seconds"] >= entry["source_binding"]["source_out_seconds"]: raise BlueprintError("frame time is outside selected half-open source range")
        elif status == "rejected":
            if slot["required"] or set(entry) != {"slot_id", "status", "reason"}: raise BlueprintError("required unmatched slot must be blocking_gap; rejected entry may contain only reason")
        else:
            if not slot["required"] or set(entry) != {"slot_id", "status", "gap_id", "reason"}: raise BlueprintError("blocking_gap entry is invalid")
    if blueprint["production_profile"] == "story_montage":
        accepted_entries = [entry for entry in entries if entry["status"] == "accepted"]
        for index, first in enumerate(accepted_entries):
            for second in accepted_entries[index + 1:]:
                if first["source_binding"]["clip_id"] != second["source_binding"]["clip_id"]: continue
                first_start, first_end = first["source_binding"]["source_in_seconds"], first["source_binding"]["source_out_seconds"]
                second_start, second_end = second["source_binding"]["source_in_seconds"], second["source_binding"]["source_out_seconds"]
                if first_start < second_end and second_start < first_end:
                    raise BlueprintError(f"accepted slots reuse overlapping source ranges on the same clip: {first['slot_id']} and {second['slot_id']}")
    return slot_map


def load_and_validate(path: str | Path, blueprint: dict[str, Any]) -> dict[str, Any]:
    return validate_slot_map(json.loads(Path(path).read_text(encoding="utf-8")), blueprint)


def compile_slot_map_from_reviews(
    blueprint: dict[str, Any],
    candidate_set: dict[str, Any],
    review_target: dict[str, Any] | list[dict[str, Any]],
    review_results: list[dict[str, Any]],
    manifests: dict[str, dict[str, Any]],
    inventory: dict[str, Any],
    *,
    reference_mechanical_analysis: dict[str, Any] | None = None,
    reference_frame_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile strict slot-map entries from validated Phase 17 review artifacts.

    This function intentionally receives no database/path lookup.  Candidate
    identity and Windows evidence are copied from the candidate-set target;
    accepted status is granted only by a validated, frame-grounded review.
    """
    try:
        from .phase17_contracts import (
            validate_candidate_frame_manifest,
            validate_candidate_review_result,
            validate_candidate_review_target,
        )
    except ImportError:  # pragma: no cover
        from phase17_contracts import validate_candidate_frame_manifest, validate_candidate_review_result, validate_candidate_review_target

    review_targets = review_target if isinstance(review_target, list) else [review_target]
    if not review_targets:
        raise BlueprintError("candidate review target collection is empty")
    target_by_id: dict[str, dict[str, Any]] = {}
    batch_by_id: dict[str, str] = {}
    for target_artifact in review_targets:
        validate_candidate_review_target(target_artifact, blueprint, candidate_set, inventory, reference_mechanical_analysis=reference_mechanical_analysis, reference_frame_review=reference_frame_review)
        for row in target_artifact["targets"]:
            candidate_id = row["candidate_id"]
            if candidate_id in target_by_id:
                raise BlueprintError("candidate review target collection contains duplicate candidates")
            target_by_id[candidate_id] = row
            batch_by_id[candidate_id] = target_artifact["batch_id"]
    result_by_slot: dict[str, dict[str, Any]] = {}
    for result in review_results:
        target = target_by_id.get(result.get("candidate_id"))
        if target is None:
            raise BlueprintError("review result references a target outside the validated target artifact")
        manifest = manifests.get(result["candidate_id"])
        validate_candidate_review_result(result, target, manifest)
        if result["status"] == "accepted":
            if result["slot_id"] in result_by_slot:
                raise BlueprintError("multiple accepted candidates for one slot")
            result_by_slot[result["slot_id"]] = result

    slots = {slot["id"]: slot for slot in blueprint["slots"]}
    entries: list[dict[str, Any]] = []
    for slot_id, slot in slots.items():
        result = result_by_slot.get(slot_id)
        if result is None:
            if slot["required"]:
                entries.append({"slot_id": slot_id, "status": "blocking_gap", "gap_id": f"review-gap-{slot_id}", "reason": "no accepted frame-grounded candidate"})
            else:
                rejected = next((row for row in review_results if row.get("slot_id") == slot_id and row.get("status") == "rejected"), None)
                if rejected:
                    entries.append({"slot_id": slot_id, "status": "rejected", "reason": rejected["reason"]})
            continue
        target = target_by_id[result["candidate_id"]]
        manifest = manifests[result["candidate_id"]]
        receipt = result["verified_receipt"]
        entries.append({
            "slot_id": slot_id,
            "status": "accepted",
            "source_binding": {
                "relative_path": target["relative_path"], "clip_id": target["clip_id"], "attempt_id": target["attempt_id"], "segment_index": target["segment_index"],
                "segment_start_seconds": target["segment_start_seconds"], "segment_end_seconds": target["segment_end_seconds"],
                "source_in_seconds": result["source_start_seconds"], "source_out_seconds": result["source_end_seconds"],
                "source_sha256": target["source_sha256"], "semantic_database_sha256": target["semantic_database_sha256"], "current_index_sha256": target["current_index_sha256"],
            },
            "segment_provenance": {"chunk_id": target["chunk_id"], "editing_policy_sha256": target["editing_policy_sha256"], "provenance_receipt_sha256": target["segment_provenance_receipt_sha256"]},
            "windows_index_evidence": target["windows_evidence"],
            "frame_review_receipt": {"receipt_sha256": canonical_sha256(receipt), "status": "verified", "batch_id": batch_by_id[result["candidate_id"]], "reviewer": receipt["reviewer"]},
            "frame_review_evidence": [{"frame_id": f"{target['candidate_id']}:{frame['index']}", "frame_sha256": frame["bytes_sha256"], "time_seconds": frame["time_seconds"]} for frame in manifest["frames"] if frame["index"] in result["accepted_frame_indices"]],
        })
    artifact = {"schema_version": 1, "slot_map_id": f"slot-map-{blueprint['blueprint_id']}-phase17", "blueprint_sha256": canonical_sha256(blueprint), "material_inventory_sha256": inventory["material_inventory_sha256"], "entries": entries}
    return validate_slot_map(artifact, blueprint)
