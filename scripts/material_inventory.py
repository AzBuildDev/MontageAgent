"""Build and validate a deterministic, read-only material inventory from v9-r2."""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

try:
    from .native_video_v9_readonly import open_readonly, sha256_file, verify_schema
    from .contract_schema import ContractSchemaError, validate_schema
    from .native_video_v9_editing_plan import _atomic_write_text, json_sha256
except ImportError:
    from native_video_v9_readonly import open_readonly, sha256_file, verify_schema
    from contract_schema import ContractSchemaError, validate_schema
    from native_video_v9_editing_plan import _atomic_write_text, json_sha256

INVENTORY_SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "contracts/material_inventory.schema.json").read_text(encoding="utf-8"))

INVENTORY_SCHEMA_VERSION = 1
SHA_KEYS = ("source_sha256", "index_sha256", "editing_policy_sha256")


class InventoryError(ValueError):
    pass


def request_inventory_reader() -> Callable[..., dict[str, Any]]:
    """Reuse one DB-bound inventory within one preparation, never across requests."""
    identity = None
    inventory = None

    def read(database: Path, *, expected_sha256: str) -> dict[str, Any]:
        nonlocal identity, inventory
        requested = (database.expanduser().resolve(), expected_sha256)
        if inventory is None:
            loaded = build_material_inventory(database, expected_sha256=expected_sha256)
            identity, inventory = requested, loaded
        elif requested != identity:
            raise InventoryError("material inventory database changed during preparation")
        return inventory

    return read


def _finite(value: Any, name: str) -> float:
    try: result = float(value)
    except (TypeError, ValueError) as exc: raise InventoryError(f"{name} must be numeric") from exc
    if not math.isfinite(result): raise InventoryError(f"{name} must be finite")
    return result


def _json(value: str | None, name: str, expected: type) -> Any:
    if value is None: raise InventoryError(f"{name} is missing")
    try: parsed = json.loads(value)
    except json.JSONDecodeError as exc: raise InventoryError(f"{name} is invalid JSON") from exc
    if not isinstance(parsed, expected): raise InventoryError(f"{name} has wrong JSON type")
    return parsed


def _fact_rows(raw: list[dict[str, Any]], evidence: dict[str, dict[str, Any]], clip_id: str, attempt_id: str, chunk_id: str) -> list[dict[str, Any]]:
    result = []
    for fact in raw:
        if not isinstance(fact, dict) or not fact.get("field") or not fact.get("evidence_sha256"):
            raise InventoryError("fact is missing field/evidence_sha256")
        ids = fact.get("evidence_ids")
        if not isinstance(ids, list) or not ids: raise InventoryError("fact evidence_ids must be non-empty")
        refs = []
        for evidence_id in ids:
            row = evidence.get(str(evidence_id))
            if row is None or row["clip_id"] != clip_id or row["attempt_id"] != attempt_id or row["chunk_id"] != chunk_id:
                raise InventoryError("fact evidence is not traceable to its segment chunk/attempt")
            refs.append({"evidence_id": row["evidence_id"], "evidence_row_sha256": row["evidence_sha256"], "field_path": row["field_path"], "source_kind": row["source_kind"], "source_run_id": row["source_run_id"], "confidence": row["confidence"], "metrics": row["metrics"]})
        item = dict(fact); item["evidence_refs"] = refs
        result.append(item)
    return result


def _fact_projection(fact: dict[str, Any]) -> dict[str, Any]:
    """Projection shared by the relation-table and index_json spot check."""
    return {
        "field": fact.get("field"),
        "value": fact.get("value"),
        "confidence": fact.get("confidence"),
        "usable_for_auto_edit": fact.get("usable_for_auto_edit"),
        "evidence_ids": sorted(str(item) for item in fact.get("evidence_ids", [])),
        "evidence_sha256": fact.get("evidence_sha256"),
        "support": sorted(str(item) for item in fact.get("support", [])),
        "contradictions": sorted(str(item) for item in fact.get("contradictions", [])),
    }


def _fact_list_projection(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted((_fact_projection(fact) for fact in facts), key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False))


def _index_segment_metadata(segment: dict[str, Any]) -> dict[str, Any]:
    return {
        "motion": segment.get("motion", segment.get("camera_motion")),
        "lighting": segment.get("lighting"),
        "quality": segment.get("quality"),
        "tags": segment.get("tags", segment.get("editor_tags")),
        "provenance": segment.get("provenance"),
    }


def segment_provenance_receipt_sha256(*, clip_id: str, attempt_id: str, segment_index: int, start_seconds: float, end_seconds: float, source_sha256: str, current_index_sha256: str, editing_policy_version: str, editing_policy_sha256: str, provenance: dict[str, Any], evidence: list[dict[str, Any]]) -> str:
    projection = {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "segment_index": segment_index,
        "start_seconds": start_seconds,
        "end_seconds": end_seconds,
        "source_sha256": source_sha256,
        "current_index_sha256": current_index_sha256,
        "editing_policy_version": editing_policy_version,
        "editing_policy_sha256": editing_policy_sha256,
        "chunk_id": provenance.get("chunk_id"),
        "run_ids": provenance.get("run_ids", {}),
        "evidence_identities": sorted(({"evidence_id": str(row["evidence_id"]), "evidence_sha256": str(row["evidence_sha256"])} for row in evidence), key=lambda item: item["evidence_id"]),
    }
    return json_sha256(projection)


def _spot_check_index(index: dict[str, Any], row: sqlite3.Row, attempt: sqlite3.Row) -> None:
    expected = {"clip_id": row["clip_id"], "attempt_id": row["attempt_id"], "relative_path": attempt["relative_path"], "source_sha256": row["source_sha256"], "editing_policy_version": row["editing_policy_version"], "editing_policy_sha256": row["editing_policy_sha256"], "editing_status": row["editing_status"]}
    for key, value in expected.items():
        if index.get(key) != value: raise InventoryError(f"index_json mismatch for {key}: {value!r} != {index.get(key)!r}")


def build_material_inventory(database: Path, *, expected_sha256: str | None = None) -> dict[str, Any]:
    database = database.expanduser().resolve(strict=True)
    database_sha = sha256_file(database)
    if expected_sha256 and database_sha != expected_sha256.casefold(): raise InventoryError("semantic database SHA mismatch")
    clips: list[dict[str, Any]] = []
    with closing(open_readonly(database)) as connection:
        verify_schema(connection)
        indexes = connection.execute("SELECT * FROM native_video_editing_indexes WHERE is_current=1 ORDER BY clip_id, attempt_id").fetchall()
        for index_row in indexes:
            index_json = _json(index_row["index_json"], "index_json", dict)
            attempt_row = connection.execute("SELECT * FROM native_video_attempts WHERE clip_id=? AND attempt_id=? ORDER BY updated_at DESC LIMIT 1", (index_row["clip_id"], index_row["attempt_id"])).fetchone()
            if attempt_row is None: raise InventoryError("current index has no attempt receipt")
            _spot_check_index(index_json, index_row, attempt_row)
            segments_rows = connection.execute("SELECT * FROM native_video_editing_segments WHERE clip_id=? AND attempt_id=? ORDER BY segment_index", (index_row["clip_id"], index_row["attempt_id"])).fetchall()
            json_segment_list = index_json.get("segments")
            if not isinstance(json_segment_list, list): raise InventoryError("index_json segments must be an array")
            json_indices = [int(segment["segment_index"]) for segment in json_segment_list if isinstance(segment, dict) and "segment_index" in segment]
            if len(json_indices) != len(json_segment_list) or len(set(json_indices)) != len(json_indices): raise InventoryError("index_json has missing or duplicate segment identity")
            relation_indices = [int(segment["segment_index"]) for segment in segments_rows]
            if set(json_indices) != set(relation_indices): raise InventoryError("index_json segment identity set mismatch")
            json_segments = {int(segment["segment_index"]): segment for segment in json_segment_list}
            segments: list[dict[str, Any]] = []
            for segment_row in segments_rows:
                segment_index = int(segment_row["segment_index"]); segment_json = json_segments.get(segment_index)
                if segment_json is None: raise InventoryError("segment missing from index_json")
                start = _finite(segment_row["start_seconds"], "segment start"); end = _finite(segment_row["end_seconds"], "segment end")
                if end <= start: raise InventoryError("invalid segment range")
                for key in ("start_seconds", "end_seconds"):
                    if _finite(segment_json.get(key), f"index_json {key}") != _finite(segment_row[key], key): raise InventoryError("index_json segment range mismatch")
                provenance = _json(segment_row["provenance_json"], "provenance_json", dict)
                chunk_id = str(provenance.get("chunk_id") or "")
                if not chunk_id or provenance.get("attempt_id") != index_row["attempt_id"]: raise InventoryError("invalid segment provenance identity")
                relation_facts = {name: _json(segment_row[f"{name}_facts_json"], f"{name}_facts_json", list) for name in ("stable", "candidate", "disputed")}
                for name in ("stable", "candidate", "disputed"):
                    if _fact_list_projection(relation_facts[name]) != _fact_list_projection(segment_json.get(f"{name}_facts", [])): raise InventoryError(f"index_json {name}_facts mismatch")
                relation_metadata = {"motion": _json(segment_row["motion_json"], "motion_json", dict), "lighting": _json(segment_row["lighting_json"], "lighting_json", dict), "quality": _json(segment_row["quality_json"], "quality_json", dict), "tags": _json(segment_row["editor_tags_json"], "editor_tags_json", list), "provenance": provenance}
                if relation_metadata != _index_segment_metadata(segment_json): raise InventoryError("index_json segment metadata mismatch")
                evidence_rows = connection.execute("SELECT * FROM native_video_editing_evidence WHERE clip_id=? AND attempt_id=? AND chunk_id=? ORDER BY evidence_id", (index_row["clip_id"], index_row["attempt_id"], chunk_id)).fetchall()
                evidence: dict[str, dict[str, Any]] = {}
                for evidence_row in evidence_rows:
                    metrics = _json(evidence_row["metrics_json"], "metrics_json", dict) if evidence_row["metrics_json"] else {}
                    evidence[str(evidence_row["evidence_id"])] = {"evidence_id": str(evidence_row["evidence_id"]), "clip_id": str(evidence_row["clip_id"]), "attempt_id": str(evidence_row["attempt_id"]), "chunk_id": str(evidence_row["chunk_id"]), "field_path": str(evidence_row["field_path"]), "source_kind": str(evidence_row["source_kind"]), "source_run_id": str(evidence_row["source_run_id"] or ""), "confidence": str(evidence_row["confidence"] or ""), "evidence_sha256": str(evidence_row["evidence_sha256"]), "metrics": metrics, "sample_receipt": metrics.get("sample_receipt")}
                stable = _fact_rows(relation_facts["stable"], evidence, str(index_row["clip_id"]), str(index_row["attempt_id"]), chunk_id)
                candidate = _fact_rows(relation_facts["candidate"], evidence, str(index_row["clip_id"]), str(index_row["attempt_id"]), chunk_id)
                disputed = _fact_rows(relation_facts["disputed"], evidence, str(index_row["clip_id"]), str(index_row["attempt_id"]), chunk_id)
                evidence_list = sorted(evidence.values(), key=lambda item: item["evidence_id"])
                segments.append({"segment_index": segment_index, "start_seconds": start, "end_seconds": end, "stable_facts": stable, "candidate_facts": candidate, "disputed_facts": disputed, "motion": relation_metadata["motion"], "lighting": relation_metadata["lighting"], "quality": relation_metadata["quality"], "tags": relation_metadata["tags"], "provenance": provenance, "segment_provenance_receipt_sha256": segment_provenance_receipt_sha256(clip_id=str(index_row["clip_id"]), attempt_id=str(index_row["attempt_id"]), segment_index=segment_index, start_seconds=start, end_seconds=end, source_sha256=str(index_row["source_sha256"]), current_index_sha256=str(index_row["index_sha256"]), editing_policy_version=str(index_row["editing_policy_version"]), editing_policy_sha256=str(index_row["editing_policy_sha256"]), provenance=provenance, evidence=evidence_list), "evidence": evidence_list})
            clips.append({"relative_path": str(index_json["relative_path"]), "source_sha256": str(index_row["source_sha256"]), "clip_id": str(index_row["clip_id"]), "attempt_id": str(index_row["attempt_id"]), "editing_status": str(index_row["editing_status"]), "semantic_status": str(index_row["semantic_status"]), "index_sha256": str(index_row["index_sha256"]), "editing_policy_version": str(index_row["editing_policy_version"]), "editing_policy_sha256": str(index_row["editing_policy_sha256"]), "segments": segments})
    if not clips: raise InventoryError("no current indexes")
    payload = {"schema_version": INVENTORY_SCHEMA_VERSION, "format": "native-video-v9-r2-material-inventory-1", "semantic_database_sha256": database_sha, "clips": clips}
    payload["material_inventory_sha256"] = json_sha256(payload)
    return payload


def validate_material_inventory(inventory: dict[str, Any]) -> dict[str, Any]:
    try: validate_schema(inventory, INVENTORY_SCHEMA)
    except ContractSchemaError as exc: raise InventoryError(str(exc)) from exc
    if not isinstance(inventory, dict) or inventory.get("schema_version") != 1 or not isinstance(inventory.get("clips"), list) or not inventory.get("clips"): raise InventoryError("invalid material inventory envelope")
    material_hash = inventory.get("material_inventory_sha256")
    unsigned = {key: value for key, value in inventory.items() if key != "material_inventory_sha256"}
    if material_hash != json_sha256(unsigned): raise InventoryError("material inventory hash mismatch")
    for clip in inventory["clips"]:
        if len({segment["segment_index"] for segment in clip["segments"]}) != len(clip["segments"]): raise InventoryError("duplicate segment index")
        for key in SHA_KEYS:
            if not isinstance(clip.get(key), str) or len(clip[key]) != 64: raise InventoryError(f"invalid inventory {key}")
        for segment in clip.get("segments", []):
            start = _finite(segment.get("start_seconds"), "segment start"); end = _finite(segment.get("end_seconds"), "segment end")
            if end <= start: raise InventoryError("invalid inventory segment range")
            provenance = segment["provenance"]
            evidence_rows = {row["evidence_id"]: row for row in segment["evidence"]}
            for row in evidence_rows.values():
                if row["clip_id"] != clip["clip_id"] or row["attempt_id"] != clip["attempt_id"] or row["chunk_id"] != provenance["chunk_id"]: raise InventoryError("evidence row identity does not match segment provenance")
            for fact_group in ("stable_facts", "candidate_facts", "disputed_facts"):
                for fact in segment[fact_group]:
                    refs = {ref["evidence_id"]: ref for ref in fact["evidence_refs"]}
                    if set(fact["evidence_ids"]) != set(refs) or not set(refs).issubset(evidence_rows): raise InventoryError("fact evidence references are not traceable")
                    for evidence_id, ref in refs.items():
                        if ref["evidence_row_sha256"] != evidence_rows[evidence_id]["evidence_sha256"]: raise InventoryError("fact evidence row SHA mismatch")
            expected_receipt = segment_provenance_receipt_sha256(clip_id=clip["clip_id"], attempt_id=clip["attempt_id"], segment_index=segment["segment_index"], start_seconds=start, end_seconds=end, source_sha256=clip["source_sha256"], current_index_sha256=clip["index_sha256"], editing_policy_version=clip["editing_policy_version"], editing_policy_sha256=clip["editing_policy_sha256"], provenance=provenance, evidence=list(evidence_rows.values()))
            if segment["segment_provenance_receipt_sha256"] != expected_receipt: raise InventoryError("segment provenance receipt mismatch")
    return inventory


def write_material_inventory(inventory: dict[str, Any], output: Path) -> Path:
    validate_material_inventory(inventory); output = output.expanduser().resolve(); output.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(output, json.dumps(inventory, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return output
