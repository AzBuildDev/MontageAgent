"""Bind a local recall handoff to existing immutable native-v9 evidence."""
from __future__ import annotations

from typing import Any

try:
    from .editing_blueprint import canonical_sha256
    from .material_inventory import validate_material_inventory
    from .semantic_search import validate_local_candidate_review_handoff_artifact
except ImportError:  # pragma: no cover - direct script import
    from editing_blueprint import canonical_sha256
    from material_inventory import validate_material_inventory
    from semantic_search import validate_local_candidate_review_handoff_artifact


COVERAGE_FORMAT = "montage-local-candidate-native-v9-coverage-1"
READY_STATUS = "native_v9_evidence_available"
MISSING_STATUS = "requires_native_v9_analysis"


def _range_coverage(candidate: dict[str, Any], segments: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    start = float(candidate["source_in_seconds"])
    end = float(candidate["source_out_seconds"])
    overlapping = [
        segment for segment in segments
        if float(segment["end_seconds"]) > start and float(segment["start_seconds"]) < end
    ]
    overlapping.sort(key=lambda row: (float(row["start_seconds"]), float(row["end_seconds"]), row["segment_index"]))
    cursor = start
    for segment in overlapping:
        segment_start = max(start, float(segment["start_seconds"]))
        segment_end = min(end, float(segment["end_seconds"]))
        if segment_start > cursor + 1e-9:
            return False, overlapping
        cursor = max(cursor, segment_end)
        if cursor >= end - 1e-9:
            return True, overlapping
    return False, overlapping


def inspect_local_candidate_native_v9_coverage(
    handoff: dict[str, Any], inventory: dict[str, Any], *, database_path: str,
) -> dict[str, Any]:
    validate_local_candidate_review_handoff_artifact(handoff)
    validate_material_inventory(inventory)
    clips_by_sha: dict[str, list[dict[str, Any]]] = {}
    for clip in inventory["clips"]:
        clips_by_sha.setdefault(clip["source_sha256"], []).append(clip)
    results: list[dict[str, Any]] = []
    available = 0
    for candidate in handoff["candidates"]:
        matches = clips_by_sha.get(candidate["source"]["source_sha256"], [])
        row: dict[str, Any] = {
            "ordinal": candidate["ordinal"],
            "candidate_id": candidate["candidate_id"],
            "source_sha256": candidate["source"]["source_sha256"],
            "source_in_seconds": candidate["source_in_seconds"],
            "source_out_seconds": candidate["source_out_seconds"],
            "native_clip_id": None,
            "native_attempt_id": None,
            "segments": [],
        }
        if not matches:
            row.update({"status": "missing_native_v9_source", "reason": "source SHA-256 is absent from the active native-v9 inventory"})
        elif len(matches) != 1:
            row.update({"status": "ambiguous_native_v9_source", "reason": "source SHA-256 resolves to multiple native-v9 clips"})
        else:
            clip = matches[0]
            covered, overlaps = _range_coverage(candidate, clip["segments"])
            row["native_clip_id"] = clip["clip_id"]
            row["native_attempt_id"] = clip["attempt_id"]
            row["segments"] = [{
                "segment_index": segment["segment_index"],
                "start_seconds": segment["start_seconds"],
                "end_seconds": segment["end_seconds"],
                "current_index_sha256": clip["index_sha256"],
                "editing_policy_version": clip["editing_policy_version"],
                "editing_policy_sha256": clip["editing_policy_sha256"],
                "chunk_id": segment["provenance"]["chunk_id"],
                "segment_provenance_receipt_sha256": segment["segment_provenance_receipt_sha256"],
                "evidence_identities": sorted([
                    {"evidence_id": evidence["evidence_id"], "evidence_sha256": evidence["evidence_sha256"]}
                    for evidence in segment["evidence"]
                ], key=lambda item: item["evidence_id"]),
            } for segment in overlaps]
            if covered:
                row.update({"status": "native_v9_evidence_available", "reason": None})
                available += 1
            else:
                row.update({"status": "native_v9_range_not_covered", "reason": "native-v9 segments do not continuously cover the selected source range"})
        results.append(row)
    complete = available == len(results)
    artifact = {
        "schema_version": 1,
        "format": COVERAGE_FORMAT,
        "status": READY_STATUS if complete else MISSING_STATUS,
        "local_handoff_sha256": handoff["handoff_sha256"],
        "native_v9": {
            "database_path": database_path,
            "semantic_database_sha256": inventory["semantic_database_sha256"],
            "material_inventory_sha256": inventory["material_inventory_sha256"],
        },
        "candidate_count": len(results),
        "available_count": available,
        "missing_count": len(results) - available,
        "candidates": results,
        "authority": {
            "recall_only": True,
            "editing_authorized": False,
            "phase17_compatible": False,
            "run_created": False,
        },
        "next_action": (
            "select_openmontage_intent_and_build_deterministic_candidate_set"
            if complete else "generate_missing_native_v9_evidence"
        ),
    }
    artifact["coverage_sha256"] = canonical_sha256(artifact)
    return artifact
