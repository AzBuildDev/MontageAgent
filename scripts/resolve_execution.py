"""Phase 18A Resolve binding contracts.

This module is deliberately Resolve-free.  It compiles a verified Phase 17
evidence chain into a two-stage, closed-world execution protocol:

* ``duplicate_intent`` names only the original and the requested plan name.
  Resolve creates the duplicate and returns the real id in a readback.
* ``post_duplicate_assembly`` consumes that verified readback.  It never calls
  ``timeline.duplicate`` and never predicts a future Resolve id.

The live MCP remains the only writer.  Unit tests use plain JSON fixtures and
must not launch Resolve or touch the vendor bridge, media, or databases.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from .blueprint_match import validate_candidate_set
    from .contract_schema import ContractSchemaError, validate_schema
    from .deterministic_edit_plan import validate_deterministic_edit_plan
    from .editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from .material_inventory import validate_material_inventory
    from .phase17_contracts import (
        validate_candidate_frame_manifest,
        validate_candidate_review_result,
        validate_candidate_review_target,
    )
    from .slot_map import validate_slot_map
except ImportError:  # pragma: no cover
    from blueprint_match import validate_candidate_set
    from contract_schema import ContractSchemaError, validate_schema
    from deterministic_edit_plan import validate_deterministic_edit_plan
    from editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from material_inventory import validate_material_inventory
    from phase17_contracts import validate_candidate_frame_manifest, validate_candidate_review_result, validate_candidate_review_target
    from slot_map import validate_slot_map


ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = {
    "phase17_execution_handoff": "phase17_execution_handoff.schema.json",
    "resolve_media_inventory": "resolve_media_inventory.schema.json",
    "bound_resolve_edit_plan": "bound_resolve_edit_plan.schema.json",
    "resolve_execution_request": "resolve_execution_request.schema.json",
    "resolve_execution_receipt": "resolve_execution_receipt.schema.json",
}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _schema(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "contracts" / SCHEMAS[name]).read_text(encoding="utf-8"))


def _check(value: Any, name: str) -> None:
    try:
        validate_schema(value, _schema(name))
    except ContractSchemaError as exc:
        raise BlueprintError(f"{name}: {exc}") from exc


def _unsigned(value: dict[str, Any], field: str) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != field}


def _sha(value: Any, label: str) -> None:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise BlueprintError(f"{label} must be a lowercase SHA-256")


def _self_hash(value: dict[str, Any], field: str) -> None:
    _sha(value.get(field), field)
    if value[field] != canonical_sha256(_unsigned(value, field)):
        raise BlueprintError(f"{field} does not match canonical artifact")


def _fraction(value: Any, label: str, *, positive: bool = False) -> Fraction:
    try:
        if isinstance(value, dict):
            numerator = value["numerator"]
            denominator = value["denominator"]
            if any(isinstance(part, bool) or not isinstance(part, int) for part in (numerator, denominator)):
                raise ValueError
            result = Fraction(numerator, denominator)
        elif isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError
        else:
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError
            result = Fraction(str(value))
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise BlueprintError(f"invalid rational {label}") from exc
    if positive and result <= 0:
        raise BlueprintError(f"{label} must be positive")
    return result


def rational(value: Fraction | int) -> dict[str, int]:
    result = Fraction(value)
    return {"numerator": result.numerator, "denominator": result.denominator}


def _ceil(value: Fraction) -> int:
    return -((-value.numerator) // value.denominator)


def _round_half_up(value: Fraction) -> int:
    if value < 0:
        return -_round_half_up(-value)
    quotient, remainder = divmod(value.numerator, value.denominator)
    return quotient + (1 if remainder * 2 >= value.denominator else 0)


def _safe_relative_path(value: Any, label: str = "relative_path") -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise BlueprintError(f"{label} must be a non-empty relative path")
    candidate = value.replace("\\", "/")
    path = Path(candidate)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise BlueprintError(f"{label} contains an unsafe path traversal")
    return candidate


def _canonical_root(value: Any) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise BlueprintError("media_root must be an absolute path")
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise BlueprintError("media_root must be absolute")
    return raw.resolve()


def _within(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _snapshot_content(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {"timeline_start_frame": snapshot["timeline_start_frame"], "tracks": snapshot["tracks"]}


def build_timeline_snapshot(
    timeline_id: str,
    timeline_name: str,
    *,
    timeline_index: int,
    timeline_start_frame: int = 0,
    tracks: list[dict[str, Any]],
) -> dict[str, Any]:
    if not str(timeline_id) or not str(timeline_name) or isinstance(timeline_index, bool) or int(timeline_index) < 1:
        raise BlueprintError("timeline snapshot needs id and name")
    normalized_tracks = []
    seen_tracks: set[tuple[str, int]] = set()
    seen_items: set[str] = set()
    for track in sorted(tracks, key=lambda row: (str(row["track_type"]), int(row["track_index"]))):
        identity = (str(track["track_type"]), int(track["track_index"]))
        if identity in seen_tracks or identity[1] < 1:
            raise BlueprintError("duplicate or invalid timeline track identity")
        seen_tracks.add(identity)
        items = []
        for item in sorted(track.get("items", []), key=lambda row: (int(row["record_start_frame"]), str(row["timeline_item_id"]))):
            item_id = str(item["timeline_item_id"])
            start, end = int(item["record_start_frame"]), int(item["record_end_frame"])
            if not item_id or item_id in seen_items or end <= start:
                raise BlueprintError("invalid or duplicate timeline item")
            seen_items.add(item_id)
            items.append({
                "timeline_item_id": item_id,
                "media_pool_item_id": str(item["media_pool_item_id"]),
                "record_start_frame": start,
                "record_end_frame": end,
            })
        for previous, current in zip(items, items[1:]):
            if current["record_start_frame"] < previous["record_end_frame"]:
                raise BlueprintError("timeline snapshot contains overlapping items")
        normalized_tracks.append({"track_type": identity[0], "track_index": identity[1], "items": items})
    snapshot = {
        "timeline_id": str(timeline_id),
        "timeline_name": str(timeline_name),
        "timeline_index": int(timeline_index),
        "timeline_start_frame": int(timeline_start_frame),
        "tracks": normalized_tracks,
    }
    snapshot["snapshot_sha256"] = canonical_sha256(snapshot)
    return snapshot


def _validate_snapshot(snapshot: dict[str, Any]) -> None:
    if not isinstance(snapshot, dict) or snapshot.get("snapshot_sha256") != canonical_sha256(_unsigned(snapshot, "snapshot_sha256")):
        raise BlueprintError("timeline snapshot SHA mismatch")
    if not isinstance(snapshot.get("timeline_index"), int) or isinstance(snapshot.get("timeline_index"), bool) or snapshot["timeline_index"] < 1:
        raise BlueprintError("timeline snapshot index is missing or invalid")
    if not isinstance(snapshot.get("tracks"), list):
        raise BlueprintError("timeline snapshot tracks are missing")
    track_ids: set[tuple[str, int]] = set()
    item_ids: set[str] = set()
    for track in snapshot["tracks"]:
        identity = (track.get("track_type"), track.get("track_index"))
        if identity in track_ids or not isinstance(identity[1], int) or identity[1] < 1:
            raise BlueprintError("duplicate or invalid timeline track identity")
        track_ids.add(identity)
        previous_end = None
        for item in track["items"]:
            item_id = item.get("timeline_item_id")
            if not item_id or item_id in item_ids or item["record_end_frame"] <= item["record_start_frame"]:
                raise BlueprintError("invalid or duplicate timeline item")
            item_ids.add(item_id)
            if previous_end is not None and item["record_start_frame"] < previous_end:
                raise BlueprintError("timeline snapshot contains overlapping items")
            previous_end = item["record_end_frame"]


def _validate_timeline_list_readback(readback: dict[str, Any], original_snapshot: dict[str, Any], duplicate_snapshot: dict[str, Any]) -> None:
    if not isinstance(readback, dict) or set(readback) != {"timelines"} or not isinstance(readback["timelines"], list) or not readback["timelines"]:
        raise BlueprintError("duplicate handshake requires the exact timeline.list response shape")
    rows = readback["timelines"]
    seen_ids: set[str] = set(); seen_indexes: set[int] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"name", "id", "index"} or not isinstance(row["name"], str) or not row["name"] or not isinstance(row["id"], str) or not row["id"] or isinstance(row["index"], bool) or not isinstance(row["index"], int) or row["index"] < 1:
            raise BlueprintError("timeline.list contains an invalid timeline identity row")
        if row["id"] in seen_ids or row["index"] in seen_indexes:
            raise BlueprintError("timeline.list contains duplicate timeline identities")
        seen_ids.add(row["id"]); seen_indexes.add(row["index"])
    for label, snapshot in (("original", original_snapshot), ("duplicate", duplicate_snapshot)):
        expected = {"name": snapshot["timeline_name"], "id": snapshot["timeline_id"], "index": snapshot["timeline_index"]}
        if sum(row == expected for row in rows) != 1:
            raise BlueprintError(f"timeline.list does not contain exactly one matching {label} timeline identity")


def _phase17_parts(inputs: dict[str, Any]) -> tuple[Any, ...]:
    required = {"blueprint", "candidate_set", "review_target", "review_results", "manifests", "slot_map", "plan", "inventory"}
    allowed = required | {"reference_mechanical_analysis", "reference_frame_review"}
    if not isinstance(inputs, dict) or set(inputs) - allowed or not required <= set(inputs):
        raise BlueprintError("phase17 input bundle is incomplete or contains unknown fields")
    return tuple(inputs[key] for key in ("blueprint", "candidate_set", "review_target", "review_results", "manifests", "slot_map", "plan", "inventory"))


def _validated_review_targets(
    review_target: dict[str, Any] | list[dict[str, Any]],
    blueprint: dict[str, Any],
    candidate_set: dict[str, Any],
    inventory: dict[str, Any],
    inputs: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    artifacts = review_target if isinstance(review_target, list) else [review_target]
    if not artifacts:
        raise BlueprintError("Phase17 review target collection is empty")
    targets: dict[str, dict[str, Any]] = {}
    for artifact in artifacts:
        validate_candidate_review_target(
            artifact,
            blueprint,
            candidate_set,
            inventory,
            reference_mechanical_analysis=inputs.get("reference_mechanical_analysis"),
            reference_frame_review=inputs.get("reference_frame_review"),
        )
        for row in artifact["targets"]:
            if row["candidate_id"] in targets:
                raise BlueprintError("Phase17 review target collection contains duplicate candidates")
            targets[row["candidate_id"]] = row
    return artifacts, targets


def _review_target_binding(artifacts: list[dict[str, Any]]) -> str:
    if len(artifacts) == 1:
        return artifacts[0]["candidate_review_target_sha256"]
    return canonical_sha256([artifact["candidate_review_target_sha256"] for artifact in artifacts])


def build_phase17_execution_handoff(inputs: dict[str, Any]) -> dict[str, Any]:
    blueprint, candidate_set, review_target, review_results, manifests, slot_map, plan, inventory = _phase17_parts(inputs)
    validate_blueprint(blueprint)
    validate_material_inventory(inventory)
    validate_candidate_set(candidate_set, blueprint, inventory)
    review_targets, targets = _validated_review_targets(review_target, blueprint, candidate_set, inventory, inputs)
    validate_slot_map(slot_map, blueprint)
    validate_deterministic_edit_plan(plan, blueprint, slot_map)
    accepted_by_slot: dict[str, tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {}
    seen_results: set[str] = set()
    for result in review_results:
        if result.get("candidate_id") in seen_results:
            raise BlueprintError("duplicate Phase17 review result identity")
        seen_results.add(result.get("candidate_id"))
        target = targets.get(result.get("candidate_id"))
        if target is None:
            raise BlueprintError("review result is outside the Phase17 review target")
        manifest = manifests.get(result["candidate_id"])
        validate_candidate_review_result(result, target, manifest)
        if result["status"] == "accepted":
            validate_candidate_frame_manifest(manifest, target)
            if result["slot_id"] in accepted_by_slot:
                raise BlueprintError("multiple accepted results for one execution slot")
            accepted_by_slot[result["slot_id"]] = (target, manifest, result)
    placements = []
    for track in plan["tracks"]:
        for placement in track["placements"]:
            bundle = accepted_by_slot.get(placement["slot_id"])
            if bundle is None:
                raise BlueprintError("plan placement lacks an accepted Phase17 review")
            target, manifest, result = bundle
            for plan_key, target_key in (("clip_id", "clip_id"), ("attempt_id", "attempt_id"), ("segment_index", "segment_index"), ("source_sha256", "source_sha256"), ("source_path", "relative_path")):
                if placement[plan_key] != target[target_key]:
                    raise BlueprintError("plan placement does not project the accepted target")
            if placement["source_start_seconds"] != result["source_start_seconds"] or placement["source_end_seconds"] != result["source_end_seconds"]:
                raise BlueprintError("plan source range does not project the accepted review")
            if manifest["frame_origin"] != "resolve_rendered_repaired" or manifest["use_context"] != "production_accepted":
                raise BlueprintError("execution handoff requires production repaired review frames")
            binding = manifest.get("resolve_binding") or {}
            accepted_frames = [frame for frame in manifest["frames"] if frame["index"] in result["accepted_frame_indices"]]
            if [frame["index"] for frame in accepted_frames] != result["accepted_frame_indices"]:
                raise BlueprintError("handoff accepted frame order mismatch")
            placements.append({
                "execution_placement_id": canonical_sha256({"track_id": track["track_id"], "placement": placement}),
                "slot_id": placement["slot_id"],
                "track_id": track["track_id"],
                "plan_candidate_id": placement["candidate_id"],
                "target_candidate_id": target["candidate_id"],
                "candidate_frame_manifest_sha256": manifest["candidate_frame_manifest_sha256"],
                "candidate_review_result_sha256": result["candidate_review_result_sha256"],
                "verified_receipt_sha256": canonical_sha256(result["verified_receipt"]),
                "accepted_frame_sha256": [frame["bytes_sha256"] for frame in accepted_frames],
                "review_timeline_id": binding["duplicate_timeline_id"],
                "review_timeline_item_id": binding["timeline_item_id"],
                "picture_repair_marker_id": binding["picture_repair_marker_id"],
                "picture_repair_receipt_sha256": binding["picture_repair_receipt_sha256"],
                "source_identity": {
                    "clip_id": target["clip_id"], "attempt_id": target["attempt_id"], "segment_index": target["segment_index"],
                    "relative_path": _safe_relative_path(target["relative_path"]), "source_sha256": target["source_sha256"],
                    "source_start_seconds": result["source_start_seconds"], "source_end_seconds": result["source_end_seconds"],
                },
            })
    artifact = {
        "schema_version": 1,
        "status": "verified",
        "blueprint_sha256": canonical_sha256(blueprint),
        "candidate_set_sha256": candidate_set["candidate_set_sha256"],
        "candidate_review_target_sha256": _review_target_binding(review_targets),
        "slot_map_sha256": canonical_sha256(slot_map),
        "deterministic_edit_plan_sha256": plan["deterministic_edit_plan_sha256"],
        "placements": placements,
    }
    artifact["phase17_execution_handoff_sha256"] = canonical_sha256(artifact)
    _check(artifact, "phase17_execution_handoff")
    return artifact


def validate_phase17_execution_handoff(handoff: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    _check(handoff, "phase17_execution_handoff")
    _self_hash(handoff, "phase17_execution_handoff_sha256")
    if handoff != build_phase17_execution_handoff(inputs):
        raise BlueprintError("Phase17 execution handoff is not the deterministic projection of its evidence")
    return handoff


def _duplicate_intent_core(intent: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "request_kind": "duplicate_intent",
        "status": "duplicate_intent",
        "plan_id": intent["plan_id"],
        "original_timeline_id": intent["original_timeline_id"],
        "original_timeline_name": intent["original_timeline_name"],
        "requested_duplicate_name": intent["requested_duplicate_name"],
        "steps": [{
            "sequence": 1, "tool": "timeline", "action": "duplicate",
            "target_timeline_id": intent["original_timeline_id"],
            "params": {"name": intent["requested_duplicate_name"]},
            "readback_required": True,
        }],
    }


def build_duplicate_intent_request(*, plan_id: str, original_timeline_id: str, original_timeline_name: str, requested_duplicate_name: str) -> dict[str, Any]:
    if not plan_id or not original_timeline_id or not original_timeline_name or not requested_duplicate_name:
        raise BlueprintError("duplicate intent requires original identity and plan name")
    if plan_id not in requested_duplicate_name:
        raise BlueprintError("duplicate name must include plan id")
    artifact = _duplicate_intent_core({"plan_id": plan_id, "original_timeline_id": original_timeline_id, "original_timeline_name": original_timeline_name, "requested_duplicate_name": requested_duplicate_name})
    artifact["resolve_execution_request_sha256"] = canonical_sha256(artifact)
    _check(artifact, "resolve_execution_request")
    return artifact


def validate_duplicate_intent_request(intent: dict[str, Any]) -> dict[str, Any]:
    _check(intent, "resolve_execution_request")
    if intent.get("request_kind") != "duplicate_intent":
        raise BlueprintError("request is not a duplicate intent")
    _self_hash(intent, "resolve_execution_request_sha256")
    core = _duplicate_intent_core(intent)
    if _unsigned(intent, "resolve_execution_request_sha256") != core:
        raise BlueprintError("duplicate intent is not deterministic")
    if "duplicate_timeline_id" in intent or "snapshot" in json.dumps(intent, sort_keys=True):
        raise BlueprintError("duplicate intent must not predict a future Resolve id or snapshot")
    return intent


def build_duplicate_handshake(
    intent: dict[str, Any], *, project_id: str, original_snapshot: dict[str, Any], duplicate_snapshot: dict[str, Any], mcp_response: dict[str, Any], timeline_list_readback: dict[str, Any]
) -> dict[str, Any]:
    validate_duplicate_intent_request(intent)
    _validate_snapshot(original_snapshot); _validate_snapshot(duplicate_snapshot)
    _validate_timeline_list_readback(timeline_list_readback, original_snapshot, duplicate_snapshot)
    if original_snapshot["timeline_id"] != intent["original_timeline_id"] or original_snapshot["timeline_name"] != intent["original_timeline_name"]:
        raise BlueprintError("duplicate handshake original timeline does not match intent")
    if duplicate_snapshot["timeline_id"] == original_snapshot["timeline_id"] or duplicate_snapshot["timeline_name"] == original_snapshot["timeline_name"] or duplicate_snapshot["timeline_index"] == original_snapshot["timeline_index"]:
        raise BlueprintError("duplicate handshake did not create a distinct timeline")
    if duplicate_snapshot["timeline_name"] != intent["requested_duplicate_name"] or intent["plan_id"] not in duplicate_snapshot["timeline_name"]:
        raise BlueprintError("duplicate readback name does not match the requested plan name")
    if _snapshot_content(original_snapshot) != _snapshot_content(duplicate_snapshot):
        raise BlueprintError("duplicate initial snapshot is not an exact copy of original")
    if (
        not isinstance(mcp_response, dict)
        or set(mcp_response) != {"success", "name"}
        or mcp_response.get("success") is not True
        or mcp_response.get("name") != duplicate_snapshot["timeline_name"]
    ):
        raise BlueprintError("duplicate handshake requires the exact successful timeline.duplicate response")
    artifact = {
        "schema_version": 1,
        "status": "verified",
        "project_id": str(project_id),
        "duplicate_intent_sha256": intent["resolve_execution_request_sha256"],
        "original_timeline": original_snapshot,
        "duplicate_timeline": duplicate_snapshot,
        "mcp_response": copy.deepcopy(mcp_response),
        "mcp_response_sha256": canonical_sha256(mcp_response),
        "timeline_list_readback": copy.deepcopy(timeline_list_readback),
        "timeline_list_readback_sha256": canonical_sha256(timeline_list_readback),
        "copy_relation_verified": True,
    }
    artifact["duplicate_handshake_sha256"] = canonical_sha256(artifact)
    return artifact


def validate_duplicate_handshake(handshake: dict[str, Any], intent: dict[str, Any], *, project_id: str | None = None) -> dict[str, Any]:
    validate_duplicate_intent_request(intent)
    schema = _schema("resolve_media_inventory")
    try:
        validate_schema(handshake, schema["$defs"]["handshake"], root=schema)
    except ContractSchemaError as exc:
        raise BlueprintError(f"duplicate handshake schema: {exc}") from exc
    _validate_snapshot(handshake["original_timeline"]); _validate_snapshot(handshake["duplicate_timeline"])
    if handshake["timeline_list_readback_sha256"] != canonical_sha256(handshake["timeline_list_readback"]):
        raise BlueprintError("timeline.list readback SHA mismatch")
    if handshake.get("duplicate_intent_sha256") != intent["resolve_execution_request_sha256"] or (project_id is not None and handshake.get("project_id") != str(project_id)):
        raise BlueprintError("duplicate handshake intent/project trust anchor mismatch")
    expected = build_duplicate_handshake(intent, project_id=handshake["project_id"], original_snapshot=handshake["original_timeline"], duplicate_snapshot=handshake["duplicate_timeline"], mcp_response=handshake["mcp_response"], timeline_list_readback=handshake["timeline_list_readback"])
    _sha(handshake.get("duplicate_handshake_sha256"), "duplicate_handshake_sha256")
    if handshake != expected:
        raise BlueprintError("duplicate handshake is not a verified readback")
    return handshake


def _media_identity(row: dict[str, Any]) -> tuple[Any, ...]:
    return (row["clip_id"], row["attempt_id"], row["segment_index"], row["source_sha256"], row["absolute_path"])


def build_resolve_media_inventory(
    handoff: dict[str, Any], phase17_inputs: dict[str, Any], *, project_id: str, project_name: str,
    original_snapshot: dict[str, Any], duplicate_snapshot: dict[str, Any], timeline_fps: dict[str, int],
    timecode_base: str, drop_frame: bool, media_root: str, media_pool_rows: list[dict[str, Any]],
    duplicate_handshake: dict[str, Any] | None = None, duplicate_intent: dict[str, Any] | None = None,
    use_context: str = "synthetic_test", verify_files: bool = False,
) -> dict[str, Any]:
    validate_phase17_execution_handoff(handoff, phase17_inputs)
    if duplicate_handshake is None or duplicate_intent is None:
        raise BlueprintError("media inventory requires a verified duplicate handshake and its intent")
    validate_duplicate_handshake(duplicate_handshake, duplicate_intent, project_id=project_id)
    _validate_snapshot(original_snapshot); _validate_snapshot(duplicate_snapshot)
    if original_snapshot != duplicate_handshake["original_timeline"] or duplicate_snapshot != duplicate_handshake["duplicate_timeline"]:
        raise BlueprintError("inventory snapshot is not the exact duplicate handshake readback")
    if _snapshot_content(original_snapshot) != _snapshot_content(duplicate_snapshot):
        raise BlueprintError("duplicate initial snapshot is not an exact original copy")
    if original_snapshot["timeline_id"] == duplicate_snapshot["timeline_id"] or original_snapshot["timeline_name"] == duplicate_snapshot["timeline_name"]:
        raise BlueprintError("Resolve inventory requires a distinct duplicate timeline")
    rate = _fraction(timeline_fps, "timeline_fps", positive=True)
    source_root = _canonical_root(media_root)
    if use_context not in {"synthetic_test", "production"}:
        raise BlueprintError("unknown Resolve inventory use context")
    if use_context == "production" and not verify_files:
        raise BlueprintError("production media inventory must verify source bytes")
    normalized_rows = []
    ids: set[str] = set()
    identities: set[tuple[Any, ...]] = set()
    for raw in media_pool_rows:
        media_id = str(raw.get("resolve_media_pool_item_id", ""))
        if not media_id or media_id in ids:
            raise BlueprintError("resolve_media_pool_item_id must be globally unique")
        ids.add(media_id)
        raw_path = Path(str(raw.get("absolute_path", ""))).expanduser()
        if not raw_path.is_absolute():
            raise BlueprintError("Resolve media paths must be absolute")
        absolute_path = raw_path.resolve()
        if not _within(source_root, absolute_path):
            raise BlueprintError("Resolve media path escapes media_root")
        source_sha = raw.get("source_sha256")
        _sha(source_sha, "source_sha256")
        source_rate = _fraction(raw["source_fps"], "source_fps", positive=True)
        duration_frames = int(raw["duration_frames"])
        if duration_frames <= 0:
            raise BlueprintError("media duration_frames must be positive")
        if verify_files:
            if not absolute_path.is_file() or hashlib.sha256(absolute_path.read_bytes()).hexdigest() != source_sha:
                raise BlueprintError("Resolve media bytes do not match the Windows source SHA")
        row = {
            "resolve_media_pool_item_id": media_id, "absolute_path": str(absolute_path), "source_sha256": source_sha,
            "clip_id": str(raw["clip_id"]), "attempt_id": str(raw["attempt_id"]), "segment_index": int(raw["segment_index"]),
            "source_fps": rational(source_rate), "duration_frames": duration_frames,
            "duration_seconds": rational(Fraction(duration_frames, 1) / source_rate),
        }
        identity = _media_identity(row)
        if identity in identities:
            raise BlueprintError("duplicate Resolve media identity row")
        identities.add(identity)
        row["identity_receipt_sha256"] = canonical_sha256(row)
        normalized_rows.append(row)
    by_identity = {}
    for row in normalized_rows:
        by_identity[_media_identity(row)] = row
    mappings = []
    for placement in handoff["placements"]:
        source = placement["source_identity"]
        relative = _safe_relative_path(source["relative_path"])
        expected_path = (source_root / relative).resolve()
        matches = [row for row in normalized_rows if row["clip_id"] == source["clip_id"] and row["attempt_id"] == source["attempt_id"] and row["segment_index"] == source["segment_index"] and row["source_sha256"] == source["source_sha256"] and row["absolute_path"] == str(expected_path)]
        if len(matches) != 1:
            raise BlueprintError("Resolve media mapping requires exactly one path+SHA+v9 identity match")
        row = matches[0]
        mappings.append({"execution_placement_id": placement["execution_placement_id"], "target_candidate_id": placement["target_candidate_id"], "resolve_media_pool_item_id": row["resolve_media_pool_item_id"], "identity_receipt_sha256": row["identity_receipt_sha256"]})
    artifact = {
        "schema_version": 1, "status": "verified", "use_context": use_context,
        "phase17_execution_handoff_sha256": handoff["phase17_execution_handoff_sha256"],
        "project": {"project_id": str(project_id), "project_name": str(project_name)},
        "duplicate_intent": duplicate_intent,
        "duplicate_handshake": duplicate_handshake,
        "original_timeline": original_snapshot, "duplicate_timeline": duplicate_snapshot,
        "timeline_fps": rational(rate), "timecode_base": str(timecode_base), "drop_frame": bool(drop_frame),
        "media_root": str(source_root), "media_pool_rows": normalized_rows, "mappings": mappings,
    }
    artifact["resolve_media_inventory_sha256"] = canonical_sha256(artifact)
    _check(artifact, "resolve_media_inventory")
    return artifact


def validate_resolve_media_inventory(inventory: dict[str, Any], handoff: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    _check(inventory, "resolve_media_inventory")
    _self_hash(inventory, "resolve_media_inventory_sha256")
    expected = build_resolve_media_inventory(
        handoff, phase17_inputs, project_id=inventory["project"]["project_id"], project_name=inventory["project"]["project_name"],
        original_snapshot=inventory["original_timeline"], duplicate_snapshot=inventory["duplicate_timeline"], timeline_fps=inventory["timeline_fps"],
        timecode_base=inventory["timecode_base"], drop_frame=inventory["drop_frame"], media_root=inventory["media_root"], media_pool_rows=inventory["media_pool_rows"],
        duplicate_handshake=inventory["duplicate_handshake"], duplicate_intent=inventory["duplicate_intent"], use_context=inventory["use_context"], verify_files=inventory["use_context"] == "production",
    )
    if inventory != expected:
        raise BlueprintError("Resolve media inventory is not deterministic")
    return inventory


def _track_index(track_id: str) -> int:
    return 2 if track_id == "support-broll" else 1


def _collision(snapshot: dict[str, Any], track_type: str, track_index: int, start: int, end: int) -> bool:
    for track in snapshot["tracks"]:
        if track["track_type"] == track_type and track["track_index"] == track_index:
            return any(start < item["record_end_frame"] and item["record_start_frame"] < end for item in track["items"])
    return False


def validate_talking_head_broll_ranges(bound_tracks: list[dict[str, Any]]) -> None:
    anchors = [placement for track in bound_tracks if track["track_id"] == "dialogue-anchor" for placement in track["placements"]]
    broll = [placement for track in bound_tracks if track["kind"] == "talking_head_broll" for placement in track["placements"]]
    for item in broll:
        if not any(anchor["record_start_frame"] <= item["record_start_frame"] and item["record_end_frame"] <= anchor["record_end_frame"] for anchor in anchors):
            raise BlueprintError("talking-head B-Roll leaves every anchor range")


def build_bound_resolve_edit_plan(handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    validate_phase17_execution_handoff(handoff, phase17_inputs)
    validate_resolve_media_inventory(media_inventory, handoff, phase17_inputs)
    plan = phase17_inputs["plan"]
    if plan["production_profile"] == "clip_factory":
        raise BlueprintError("clip_factory requires independent execution units; Phase18A v1 fails closed")
    timeline_rate = _fraction(media_inventory["timeline_fps"], "timeline_fps", positive=True)
    media_by_id = {row["resolve_media_pool_item_id"]: row for row in media_inventory["media_pool_rows"]}
    mapping_by_execution = {row["execution_placement_id"]: row for row in media_inventory["mappings"]}
    handoff_by_execution = {row["execution_placement_id"]: row for row in handoff["placements"]}
    if len(mapping_by_execution) != len(media_inventory["mappings"]):
        raise BlueprintError("duplicate execution placement mapping")
    bound_tracks = []
    expected_items = []
    required_track_ids: set[int] = set()
    track_ids: set[str] = set()
    for logical_track in plan["tracks"]:
        track_id = logical_track["track_id"]
        if track_id in track_ids:
            raise BlueprintError("duplicate logical track id")
        track_ids.add(track_id)
        track_index = _track_index(track_id); required_track_ids.add(track_index)
        placements = []
        for logical in logical_track["placements"]:
            placement_id = next((row["execution_placement_id"] for row in handoff["placements"] if row["slot_id"] == logical["slot_id"]), None)
            if placement_id is None or placement_id not in handoff_by_execution:
                raise BlueprintError("logical placement lacks an exact handoff placement")
            transfer = handoff_by_execution[placement_id]
            if logical["candidate_id"] != transfer["plan_candidate_id"]:
                raise BlueprintError("bound plan candidate binding mismatch")
            mapping = mapping_by_execution.get(placement_id)
            if mapping is None or mapping["target_candidate_id"] != transfer["target_candidate_id"]:
                raise BlueprintError("bound plan media mapping mismatch")
            media = media_by_id.get(mapping["resolve_media_pool_item_id"])
            if media is None:
                raise BlueprintError("bound plan references an unknown media-pool identity")
            source_rate = _fraction(media["source_fps"], "source_fps", positive=True)
            source_start = _ceil(_fraction(logical["source_start_seconds"], "source_start") * source_rate)
            source_end = _ceil(_fraction(logical["source_end_seconds"], "source_end") * source_rate)
            if source_end <= source_start:
                raise BlueprintError("placement is shorter than one usable source frame")
            if source_start < 0 or source_end > media["duration_frames"]:
                raise BlueprintError("bound source frame range exceeds Resolve media duration")
            record_start = _round_half_up(_fraction(logical["record_start_seconds"], "record_start") * timeline_rate)
            record_end = _round_half_up(_fraction(logical["record_end_seconds"], "record_end") * timeline_rate)
            converted_duration = _round_half_up(Fraction(source_end - source_start, 1) * timeline_rate / source_rate)
            duration = record_end - record_start
            drift = abs(duration - converted_duration)
            if record_end <= record_start or drift > 1:
                raise BlueprintError("source-to-record duration drift exceeds one timeline frame")
            absolute_start = media_inventory["duplicate_timeline"]["timeline_start_frame"] + record_start
            absolute_end = media_inventory["duplicate_timeline"]["timeline_start_frame"] + record_end
            if _collision(media_inventory["duplicate_timeline"], "video", track_index, absolute_start, absolute_end):
                raise BlueprintError("planned placement collides with existing duplicate occupancy")
            item = {
                "execution_placement_id": placement_id, "slot_id": logical["slot_id"], "media_pool_item_id": media["resolve_media_pool_item_id"], "track_index": track_index,
                "source_start_frame": source_start, "source_end_frame": source_end, "record_start_frame": record_start, "record_end_frame": record_end,
                "record_start_frame_absolute": absolute_start, "record_end_frame_absolute": absolute_end,
                "source_fps": media["source_fps"], "timeline_fps": media_inventory["timeline_fps"], "duration_drift_frames": drift,
            }
            placements.append(item); expected_items.append(item)
        bound_tracks.append({"track_id": track_id, "kind": logical_track["kind"], "track_type": "video", "track_index": track_index, "placements": placements})
    for track in bound_tracks:
        rows = sorted(track["placements"], key=lambda row: row["record_start_frame"])
        for previous, current in zip(rows, rows[1:]):
            if previous["record_end_frame"] > current["record_start_frame"]:
                raise BlueprintError("bound track overlap")
            if track["kind"] != "talking_head_broll" and previous["record_end_frame"] != current["record_start_frame"]:
                raise BlueprintError("bound primary track gap")
    if plan["production_profile"] == "talking_head":
        validate_talking_head_broll_ranges(bound_tracks)
    existing_tracks = {(row["track_type"], row["track_index"]) for row in media_inventory["duplicate_timeline"]["tracks"]}
    existing_video_count = max((index for track_type, index in existing_tracks if track_type == "video"), default=0)
    track_creation_steps = []
    for index in sorted(required_track_ids):
        if ("video", index) not in existing_tracks:
            existing_video_count += 1
            track_creation_steps.append({"track_type": "video", "track_index": index, "expected_count": existing_video_count})
    expected_items.sort(key=lambda row: (row["track_index"], row["record_start_frame"], row["execution_placement_id"]))
    primary = [row for track in bound_tracks if track["kind"] != "talking_head_broll" for row in track["placements"]]
    expected = {
        "duplicate_timeline_id": media_inventory["duplicate_timeline"]["timeline_id"],
        "existing_snapshot_sha256": media_inventory["duplicate_timeline"]["snapshot_sha256"],
        "planned_items": expected_items,
        "expected_record_end_frame_relative": max(row["record_end_frame"] for row in primary),
        "expected_record_end_frame_absolute": max(row["record_end_frame_absolute"] for row in primary),
    }
    expected["expected_structure_sha256"] = canonical_sha256(expected)
    artifact = {
        "schema_version": 1, "status": "dry_run_bound",
        "deterministic_edit_plan_sha256": plan["deterministic_edit_plan_sha256"], "phase17_execution_handoff_sha256": handoff["phase17_execution_handoff_sha256"], "resolve_media_inventory_sha256": media_inventory["resolve_media_inventory_sha256"],
        "project": media_inventory["project"],
        "original_timeline": {"timeline_id": media_inventory["original_timeline"]["timeline_id"], "timeline_name": media_inventory["original_timeline"]["timeline_name"], "timeline_index": media_inventory["original_timeline"]["timeline_index"], "snapshot_sha256": media_inventory["original_timeline"]["snapshot_sha256"]},
        "duplicate_timeline": {"timeline_id": media_inventory["duplicate_timeline"]["timeline_id"], "timeline_name": media_inventory["duplicate_timeline"]["timeline_name"], "timeline_index": media_inventory["duplicate_timeline"]["timeline_index"], "snapshot_sha256": media_inventory["duplicate_timeline"]["snapshot_sha256"], "duplicate_handshake_sha256": media_inventory["duplicate_handshake"]["duplicate_handshake_sha256"]},
        "conversion_policy": {"seconds_input": "decimal_string_fraction", "source_boundary": "ceil_timestamp_half_open", "record_boundary": "round_half_up_shared", "record_frame_mode": "relative_to_timeline_start", "max_record_drift_frames": 1},
        "tracks": bound_tracks, "track_creation_steps": track_creation_steps, "expected_structure": expected,
    }
    artifact["bound_resolve_edit_plan_sha256"] = canonical_sha256(artifact)
    _check(artifact, "bound_resolve_edit_plan")
    return artifact


def validate_bound_resolve_edit_plan(bound: dict[str, Any], handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    _check(bound, "bound_resolve_edit_plan"); _self_hash(bound, "bound_resolve_edit_plan_sha256")
    if bound != build_bound_resolve_edit_plan(handoff, media_inventory, phase17_inputs):
        raise BlueprintError("bound Resolve plan is not deterministic")
    return bound


def _assembly_steps(bound: dict[str, Any]) -> list[dict[str, Any]]:
    steps = []
    sequence = 1
    duplicate = bound["duplicate_timeline"]
    current_readback = {"action": "get_current", "timeline_id": duplicate["timeline_id"], "timeline_name": duplicate["timeline_name"]}
    steps.append({"sequence": sequence, "tool": "timeline", "action": "set_current", "target_timeline_id": duplicate["timeline_id"], "params": {"index": duplicate["timeline_index"]}, "expected_readback": current_readback, "readback_required": True}); sequence += 1
    steps.append({"sequence": sequence, "tool": "timeline", "action": "get_current", "target_timeline_id": duplicate["timeline_id"], "params": {}, "expected_readback": current_readback, "readback_required": True}); sequence += 1
    for row in bound["track_creation_steps"]:
        steps.append({"sequence": sequence, "tool": "timeline", "action": "get_current", "target_timeline_id": duplicate["timeline_id"], "params": {}, "expected_readback": current_readback, "readback_required": True}); sequence += 1
        steps.append({"sequence": sequence, "tool": "timeline", "action": "add_track", "target_timeline_id": duplicate["timeline_id"], "params": {"track_type": row["track_type"], "options": {"index": row["track_index"]}}, "readback_required": True}); sequence += 1
        steps.append({"sequence": sequence, "tool": "timeline", "action": "get_track_count", "target_timeline_id": duplicate["timeline_id"], "params": {"track_type": row["track_type"]}, "expected_readback": {"action": "get_track_count", "track_type": row["track_type"], "count": row["expected_count"]}, "readback_required": True}); sequence += 1
    clip_infos = []
    for track in bound["tracks"]:
        for item in track["placements"]:
            # These are wrapper/MCP input keys. The vendor adapter resolves
            # media_pool_item_id to Resolve's internal mediaPoolItem object;
            # callers must not send that internal object key themselves.
            clip_infos.append({"media_pool_item_id": item["media_pool_item_id"], "start_frame": item["source_start_frame"], "end_frame": item["source_end_frame"], "record_frame": item["record_start_frame"], "track_index": item["track_index"], "media_type": 1, "record_frame_mode": "relative"})
    clip_infos.sort(key=lambda row: (row["track_index"], row["record_frame"], row["media_pool_item_id"]))
    steps.append({"sequence": sequence, "tool": "timeline", "action": "get_current", "target_timeline_id": duplicate["timeline_id"], "params": {}, "expected_readback": current_readback, "readback_required": True}); sequence += 1
    steps.append({"sequence": sequence, "tool": "media_pool", "action": "append_to_timeline", "target_timeline_id": bound["duplicate_timeline"]["timeline_id"], "params": {"clip_infos": clip_infos, "end_frame_semantics": "exclusive"}, "readback_required": True}); sequence += 1
    return steps


def build_resolve_execution_request(bound: dict[str, Any], handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    validate_bound_resolve_edit_plan(bound, handoff, media_inventory, phase17_inputs)
    original_id = bound["original_timeline"]["timeline_id"]
    duplicate_id = bound["duplicate_timeline"]["timeline_id"]
    if duplicate_id == original_id or duplicate_id != media_inventory["duplicate_timeline"]["timeline_id"]:
        raise BlueprintError("assembly request must target the verified duplicate id")
    artifact = {
        "schema_version": 1, "request_kind": "post_duplicate_assembly", "status": "synthetic_dry_run" if media_inventory["use_context"] == "synthetic_test" else "production_pending_approval",
        "plan_id": phase17_inputs["plan"]["plan_id"], "bound_resolve_edit_plan_sha256": bound["bound_resolve_edit_plan_sha256"], "phase17_execution_handoff_sha256": handoff["phase17_execution_handoff_sha256"], "resolve_media_inventory_sha256": media_inventory["resolve_media_inventory_sha256"],
        "duplicate_handshake_sha256": media_inventory["duplicate_handshake"]["duplicate_handshake_sha256"], "original_timeline_id": original_id, "duplicate_timeline_id": duplicate_id,
        "post_append_picture_repair_required": True,
        "post_append_repair_gate": {"stage": "orchestrator_policy", "required": True, "locator_readback_required": True, "rendered_before_after_required": True, "marker_readback_required": True, "must_complete_before": "executed_verified"},
        "approval_policy": {"human_approval_required": True, "ephemeral_confirm_token_required_at_execution": True, "confirm_token_persisted": False, "timeline_versioning_required": True},
        "steps": _assembly_steps(bound),
    }
    artifact["idempotency_key"] = canonical_sha256({"bound": bound["bound_resolve_edit_plan_sha256"], "duplicate": duplicate_id, "handshake": media_inventory["duplicate_handshake"]["duplicate_handshake_sha256"]})
    artifact["resolve_execution_request_sha256"] = canonical_sha256(artifact)
    _check(artifact, "resolve_execution_request")
    return artifact


def validate_resolve_execution_request(request: dict[str, Any], bound: dict[str, Any], handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    _check(request, "resolve_execution_request")
    _self_hash(request, "resolve_execution_request_sha256")
    if request.get("request_kind") != "post_duplicate_assembly":
        raise BlueprintError("assembly validator refuses duplicate-intent requests")
    expected = build_resolve_execution_request(bound, handoff, media_inventory, phase17_inputs)
    if request != expected:
        raise BlueprintError("Resolve assembly request is not deterministic")
    if request["original_timeline_id"] == request["duplicate_timeline_id"] or request["duplicate_timeline_id"] != media_inventory["duplicate_timeline"]["timeline_id"]:
        raise BlueprintError("assembly request targets a non-verified or original timeline")
    if any(step["action"] == "duplicate" for step in request["steps"]):
        raise BlueprintError("assembly request must not re-duplicate")
    if any(step["target_timeline_id"] != request["duplicate_timeline_id"] for step in request["steps"]):
        raise BlueprintError("assembly mutation targets the wrong timeline")
    if len(request["steps"]) < 3 or request["steps"][0]["action"] != "set_current" or request["steps"][0]["params"] != {"index": media_inventory["duplicate_timeline"]["timeline_index"]}:
        raise BlueprintError("assembly must explicitly select the verified duplicate timeline index")
    if request["steps"][1]["action"] != "get_current" or request["steps"][1]["params"] != {} or request["steps"][1].get("expected_readback") != {"action": "get_current", "timeline_id": request["duplicate_timeline_id"], "timeline_name": media_inventory["duplicate_timeline"]["timeline_name"]}:
        raise BlueprintError("assembly must read back the selected current duplicate before mutation")
    for index, step in enumerate(request["steps"]):
        if step["action"] == "add_track" and step["params"] != {"track_type": "video", "options": {"index": step["params"]["options"]["index"]}}:
            raise BlueprintError("add_track payload must use the vendor options.index contract")
        if step["action"] == "add_track":
            previous = request["steps"][index - 1]
            if previous["action"] != "get_current" or previous.get("expected_readback") != {"action": "get_current", "timeline_id": request["duplicate_timeline_id"], "timeline_name": media_inventory["duplicate_timeline"]["timeline_name"]}:
                raise BlueprintError("add_track must follow a verified current duplicate readback")
            following = request["steps"][index + 1] if index + 1 < len(request["steps"]) else None
            if following is None or following["action"] != "get_track_count" or following["params"] != {"track_type": "video"} or following.get("expected_readback") != {"action": "get_track_count", "track_type": "video", "count": next(row["expected_count"] for row in bound["track_creation_steps"] if row["track_index"] == step["params"]["options"]["index"])}:
                raise BlueprintError("add_track must be followed by the exact get_track_count readback")
        if step["action"] == "get_track_count" and step.get("expected_readback", {}).get("action") != "get_track_count":
            raise BlueprintError("get_track_count step lacks its expected topology readback")
    append_index = next((index for index, step in enumerate(request["steps"]) if step["action"] == "append_to_timeline"), None)
    if append_index is None or append_index == 0 or request["steps"][append_index - 1]["action"] != "get_current":
        raise BlueprintError("append must follow a verified current duplicate readback")
    if request["post_append_repair_gate"] != {"stage": "orchestrator_policy", "required": True, "locator_readback_required": True, "rendered_before_after_required": True, "marker_readback_required": True, "must_complete_before": "executed_verified"}:
        raise BlueprintError("post-append repair must be an explicit orchestrator gate")
    return request


def _expected_bound_items(bound: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for track in bound["tracks"]:
        for item in track["placements"]:
            rows.append({"execution_placement_id": item["execution_placement_id"], "timeline_item_id": None, "media_pool_item_id": item["media_pool_item_id"], "track_type": track["track_type"], "track_index": item["track_index"], "item_index": 0, "source_start_frame": item["source_start_frame"], "source_end_frame": item["source_end_frame"], "record_start_frame": item["record_start_frame_absolute"], "record_start_frame_relative": item["record_start_frame"], "record_end_frame": item["record_end_frame_absolute"]})
    rows.sort(key=lambda row: (row["track_type"], row["track_index"], row["record_start_frame"], row["execution_placement_id"]))
    next_index: dict[tuple[str, int], int] = {}
    for row in rows:
        key = (row["track_type"], row["track_index"])
        row["item_index"] = next_index.get(key, 0)
        next_index[key] = row["item_index"] + 1
    return rows


def build_dry_run_execution_receipt(request: dict[str, Any], bound: dict[str, Any], handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    validate_resolve_execution_request(request, bound, handoff, media_inventory, phase17_inputs)
    receipt = {
        "schema_version": 1, "status": "dry_run_verified", "evidence_origin": "local_contract_validation", "resolve_execution_request_sha256": request["resolve_execution_request_sha256"], "bound_resolve_edit_plan_sha256": bound["bound_resolve_edit_plan_sha256"], "duplicate_handshake_sha256": media_inventory["duplicate_handshake"]["duplicate_handshake_sha256"], "original_timeline_id": request["original_timeline_id"], "duplicate_timeline_id": request["duplicate_timeline_id"], "mcp_response": None, "mcp_response_sha256": None, "actual_items": [], "track_creation_receipts": [], "picture_repair_receipts": [], "before_snapshot": media_inventory["duplicate_timeline"], "after_snapshot": None, "original_after_snapshot": media_inventory["original_timeline"], "qc": {"source_ranges_valid": True, "gap_overlap_valid": True, "ending_valid": False, "original_unchanged": True, "repair_complete": False}, "failure_reason": None,
    }
    receipt["resolve_execution_receipt_sha256"] = canonical_sha256(receipt)
    _check(receipt, "resolve_execution_receipt")
    return receipt


def _expected_after_snapshot(before: dict[str, Any], actual_items: list[dict[str, Any]]) -> dict[str, Any]:
    tracks = copy.deepcopy(before["tracks"])
    by_track = {(track["track_type"], track["track_index"]): track for track in tracks}
    for item in actual_items:
        track = by_track.get(("video", item["track_index"]))
        if track is None:
            track = {"track_type": "video", "track_index": item["track_index"], "items": []}; tracks.append(track); by_track[("video", item["track_index"])] = track
        track["items"].append({"timeline_item_id": item["timeline_item_id"], "media_pool_item_id": item["media_pool_item_id"], "record_start_frame": item["record_start_frame"], "record_end_frame": item["record_end_frame"]})
    return build_timeline_snapshot(before["timeline_id"], before["timeline_name"], timeline_index=before["timeline_index"], timeline_start_frame=before["timeline_start_frame"], tracks=tracks)


def _normalize_actual_items(actual_items: list[dict[str, Any]], bound: dict[str, Any], postflight_snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    expected = _expected_bound_items(bound)
    rows = sorted(copy.deepcopy(actual_items), key=lambda row: (row["track_index"], row["record_start_frame"], row["execution_placement_id"]))
    if len(rows) != len(expected):
        raise BlueprintError("actual appended item count mismatch")
    item_ids: set[str] = set()
    postflight_indexes: dict[str, int] = {}
    for track in postflight_snapshot["tracks"]:
        for item_index, snapshot_item in enumerate(track["items"]):
            postflight_indexes[snapshot_item["timeline_item_id"]] = item_index
    for want, got in zip(expected, rows):
        if not got.get("timeline_item_id") or got["timeline_item_id"] in item_ids:
            raise BlueprintError("actual appended items have missing or duplicate Resolve ids")
        item_ids.add(got["timeline_item_id"])
        for key in want:
            if key not in {"timeline_item_id", "item_index"} and got.get(key) != want[key]:
                raise BlueprintError(f"actual appended item mismatch at {key}")
        if got.get("timeline_item_id") not in postflight_indexes or got.get("item_index") != postflight_indexes[got["timeline_item_id"]]:
            raise BlueprintError("actual item locator index does not match the full postflight track order")
    return rows


def _readback_item_ids(readback: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for group in (readback.get("tracks") or {}).values():
        for track in group.get("tracks", []):
            ids.extend(track.get("item_ids", []))
    return ids


def _validate_append_response(mcp_response: dict[str, Any], actual_items: list[dict[str, Any]], duplicate_timeline: dict[str, Any]) -> None:
    schema = _schema("resolve_execution_receipt")
    try:
        validate_schema(mcp_response, schema["$defs"]["append_response"], root=schema)
    except ContractSchemaError as exc:
        raise BlueprintError(f"append MCP response: {exc}") from exc
    expected_count = len(actual_items)
    if mcp_response.get("success") is not True or mcp_response.get("count") != expected_count:
        raise BlueprintError("append MCP response did not report the exact successful placement count")
    returned = mcp_response["items"]
    if len(returned) != expected_count:
        raise BlueprintError("append MCP response returned the wrong item count")
    for index, (returned_item, actual_item) in enumerate(zip(returned, actual_items)):
        if not returned_item.get("timeline_item_id") or returned_item["timeline_item_id"] != actual_item["timeline_item_id"]:
            raise BlueprintError(f"append MCP returned timeline item mismatch at index {index}")

    operation = mcp_response["verified_operation"]
    if operation["name"] != "media_pool.append_to_timeline" or operation["verified"] is not True or operation["verification_status"] != "readback_verified":
        raise BlueprintError("append MCP response lacks verified readback operation evidence")
    if operation["execution"]["success"] is not True or operation["execution"]["attempted"] is not True:
        raise BlueprintError("append MCP execution evidence is not successful")
    if operation["requested"]["mode"] != "clip_infos" or operation["requested"]["clip_info_count"] != expected_count or operation["requested"]["expected_count"] != expected_count:
        raise BlueprintError("append MCP requested-count evidence is inconsistent")
    if operation["preflight"]["ok"] is not True or operation["preflight"]["current_timeline_available"] is not True or operation["preflight"]["expected_item_count_delta"] != expected_count:
        raise BlueprintError("append MCP preflight evidence is inconsistent")
    readback = operation["readback"]
    before, after = readback["before"], readback["after"]
    for label, value in (("before", before), ("after", after)):
        if value["available"] is not True or value["timeline"]["id"] != duplicate_timeline["timeline_id"] or value["timeline"]["name"] != duplicate_timeline["timeline_name"]:
            raise BlueprintError(f"append MCP {label} readback is not bound to the verified duplicate current timeline")
    if readback["before_item_count"] != before["item_count"] or readback["after_item_count"] != after["item_count"]:
        raise BlueprintError("append MCP readback count fields do not match timeline readback")
    if readback["after_item_count"] - readback["before_item_count"] != expected_count or readback["item_count_delta"] != expected_count or readback["expected_item_count_delta"] != expected_count:
        raise BlueprintError("append MCP readback item-count delta is inconsistent")
    before_ids = _readback_item_ids(before)
    after_ids = _readback_item_ids(after)
    if any(item["timeline_item_id"] in before_ids for item in actual_items) or not all(item["timeline_item_id"] in after_ids for item in actual_items):
        raise BlueprintError("append MCP readback does not prove the returned items were newly appended")
    journal = operation["journal_event"]
    if journal["type"] != "timeline.appended" or journal["success"] is not True or journal["verified"] is not True or journal["expected_count"] != expected_count or journal["item_count_delta"] != expected_count:
        raise BlueprintError("append MCP journal evidence is inconsistent")


def _validate_track_creation_receipts(receipts: list[dict[str, Any]], request: dict[str, Any], bound: dict[str, Any], duplicate_timeline: dict[str, Any], *, required: bool) -> None:
    expected_rows = bound["track_creation_steps"]
    if not required and not receipts:
        return
    if len(receipts) != len(expected_rows):
        raise BlueprintError("track creation receipts do not exactly cover the planned add_track steps")
    schema = _schema("resolve_execution_receipt")
    for ordinal, (row, receipt) in enumerate(zip(expected_rows, receipts), 1):
        try:
            validate_schema(receipt, schema["$defs"]["track_creation_receipt"], root=schema)
        except ContractSchemaError as exc:
            raise BlueprintError(f"track creation receipt: {exc}") from exc
        add_index = next((index for index, step in enumerate(request["steps"]) if step["action"] == "add_track" and step["params"]["options"]["index"] == row["track_index"]), None)
        if add_index is None or add_index == 0 or add_index + 1 >= len(request["steps"]):
            raise BlueprintError("track creation receipt is not bound to an ordered request step")
        current_step, add_step, count_step = request["steps"][add_index - 1], request["steps"][add_index], request["steps"][add_index + 1]
        expected_sequences = {"sequence": ordinal, "target_timeline_id": duplicate_timeline["timeline_id"], "track_type": row["track_type"], "track_index": row["track_index"], "expected_count": row["expected_count"], "current_readback_sequence": current_step["sequence"], "add_track_sequence": add_step["sequence"], "get_track_count_sequence": count_step["sequence"]}
        for key, value in expected_sequences.items():
            if receipt[key] != value:
                raise BlueprintError(f"track creation receipt mismatch at {key}")
        current = receipt["current_readback"]
        if current["id"] != duplicate_timeline["timeline_id"] or current["name"] != duplicate_timeline["timeline_name"]:
            raise BlueprintError("track creation current-timeline readback is not the verified duplicate")
        if receipt["add_track_response"] != {"success": True}:
            raise BlueprintError("track creation add_track did not succeed exactly")
        if receipt["get_track_count_response"] != {"count": row["expected_count"]}:
            raise BlueprintError("track creation get_track_count does not match expected topology")


def _validate_post_append_state(actual_items: list[dict[str, Any]], after_snapshot: dict[str, Any], original_after_snapshot: dict[str, Any], bound: dict[str, Any], media_inventory: dict[str, Any]) -> list[dict[str, Any]]:
    _validate_snapshot(after_snapshot); _validate_snapshot(original_after_snapshot)
    if original_after_snapshot != media_inventory["original_timeline"]:
        raise BlueprintError("original timeline changed during execution")
    if after_snapshot["timeline_id"] != media_inventory["duplicate_timeline"]["timeline_id"] or after_snapshot["timeline_name"] != media_inventory["duplicate_timeline"]["timeline_name"]:
        raise BlueprintError("postflight snapshot is for the wrong duplicate")
    normalized = _normalize_actual_items(actual_items, bound, after_snapshot)
    expected_snapshot = _expected_after_snapshot(media_inventory["duplicate_timeline"], normalized)
    if after_snapshot != expected_snapshot:
        raise BlueprintError("actual postflight snapshot does not exactly match expected items/occupancy")
    return normalized


def _recomputed_qc(actual_items: list[dict[str, Any]], bound: dict[str, Any], *, repairs_complete: bool) -> dict[str, bool]:
    by_track: dict[int, list[dict[str, Any]]] = {}
    primary_tracks = {track["track_index"] for track in bound["tracks"] if track["kind"] != "talking_head_broll"}
    for item in actual_items:
        by_track.setdefault(item["track_index"], []).append(item)
    gap_overlap_valid = True
    for index, rows in by_track.items():
        rows.sort(key=lambda row: row["record_start_frame"])
        for previous, current in zip(rows, rows[1:]):
            if previous["record_end_frame"] > current["record_start_frame"]:
                gap_overlap_valid = False
            if index in primary_tracks and previous["record_end_frame"] != current["record_start_frame"]:
                gap_overlap_valid = False
    expected_end = bound["expected_structure"]["expected_record_end_frame_absolute"]
    primary = [item for item in actual_items if item["track_index"] in primary_tracks]
    ending_valid = bool(primary) and max(item["record_end_frame"] for item in primary) == expected_end
    return {"source_ranges_valid": True, "gap_overlap_valid": gap_overlap_valid, "ending_valid": ending_valid, "original_unchanged": True, "repair_complete": repairs_complete}


def build_pending_execution_receipt(request: dict[str, Any], bound: dict[str, Any], handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any], *, mcp_response: dict[str, Any], actual_items: list[dict[str, Any]], after_snapshot: dict[str, Any], original_after_snapshot: dict[str, Any], track_creation_receipts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    validate_resolve_execution_request(request, bound, handoff, media_inventory, phase17_inputs)
    normalized = _validate_post_append_state(actual_items, after_snapshot, original_after_snapshot, bound, media_inventory)
    if not isinstance(mcp_response, dict) or not mcp_response:
        raise BlueprintError("pending receipt requires a real MCP response object")
    if track_creation_receipts is None:
        raise BlueprintError("pending receipt requires exact track creation readback receipts")
    _validate_track_creation_receipts(track_creation_receipts, request, bound, media_inventory["duplicate_timeline"], required=True)
    _validate_append_response(mcp_response, normalized, media_inventory["duplicate_timeline"])
    receipt = {
        "schema_version": 1, "status": "assembled_pending_repair", "evidence_origin": "davinci_resolve_pro_readback", "resolve_execution_request_sha256": request["resolve_execution_request_sha256"], "bound_resolve_edit_plan_sha256": bound["bound_resolve_edit_plan_sha256"], "duplicate_handshake_sha256": media_inventory["duplicate_handshake"]["duplicate_handshake_sha256"], "original_timeline_id": request["original_timeline_id"], "duplicate_timeline_id": request["duplicate_timeline_id"], "mcp_response": copy.deepcopy(mcp_response), "mcp_response_sha256": canonical_sha256(mcp_response), "actual_items": normalized, "track_creation_receipts": copy.deepcopy(track_creation_receipts), "picture_repair_receipts": [], "before_snapshot": media_inventory["duplicate_timeline"], "after_snapshot": after_snapshot, "original_after_snapshot": original_after_snapshot, "qc": {**_recomputed_qc(normalized, bound, repairs_complete=False), "ending_valid": False}, "failure_reason": None,
    }
    receipt["resolve_execution_receipt_sha256"] = canonical_sha256(receipt)
    _check(receipt, "resolve_execution_receipt")
    return receipt


def validate_picture_repair_receipt(receipt: dict[str, Any], actual_item: dict[str, Any], duplicate_timeline_id: str) -> None:
    schema = _schema("resolve_execution_receipt")
    try:
        validate_schema(receipt, schema["$defs"]["repair"], root=schema)
    except ContractSchemaError as exc:
        raise BlueprintError(f"picture repair schema: {exc}") from exc
    required = {"status", "evidence_origin", "duplicate_timeline_id", "timeline_item_id", "media_pool_item_id", "target", "locator", "locator_readback", "repair_action", "before_frame_sha256", "after_frame_sha256", "marker", "properties_before", "properties_after", "rotation_confirmed", "mirror_confirmed", "fit_reason", "picture_repair_receipt_sha256"}
    if set(receipt) != required or receipt["status"] != "verified" or receipt["evidence_origin"] != "davinci_resolve_pro_live":
        raise BlueprintError("picture repair receipt is not a live closed-world receipt")
    _sha(receipt["before_frame_sha256"], "before_frame_sha256"); _sha(receipt["after_frame_sha256"], "after_frame_sha256")
    if receipt["picture_repair_receipt_sha256"] != canonical_sha256(_unsigned(receipt, "picture_repair_receipt_sha256")):
        raise BlueprintError("picture repair receipt SHA mismatch")
    marker = receipt["marker"]
    if receipt["duplicate_timeline_id"] != duplicate_timeline_id or receipt["timeline_item_id"] != actual_item["timeline_item_id"] or receipt["media_pool_item_id"] != actual_item["media_pool_item_id"]:
        raise BlueprintError("picture repair receipt item identity mismatch")
    if receipt["target"] != {"timeline_id": duplicate_timeline_id, "timeline_item_id": actual_item["timeline_item_id"]}:
        raise BlueprintError("picture repair receipt lacks the exact timeline-item target")
    expected_locator = {"track_type": actual_item["track_type"], "track_index": actual_item["track_index"], "item_index": actual_item["item_index"]}
    if receipt["locator"] != expected_locator or receipt["locator_readback"] != {"id": actual_item["timeline_item_id"]}:
        raise BlueprintError("picture repair locator readback does not resolve to the actual appended timeline item")
    expected_custom_data = "phase18a.picture-repair:" + canonical_sha256({"duplicate_timeline_id": duplicate_timeline_id, "timeline_item_id": actual_item["timeline_item_id"], "repair_intent": "post_append_picture_repair"})
    if marker["custom_data"] != expected_custom_data or marker["frame"] != actual_item["record_start_frame_relative"] or marker["add_response"] != {"success": True, "frame": marker["frame"]}:
        raise BlueprintError("picture repair marker add response is not bound to the item and relative frame")
    for lookup_name in ("get_by_custom_data_response", "get_all_response"):
        lookup = marker[lookup_name]
        candidates = []
        for frame_key, data in lookup["markers"].items():
            if data.get("customData") == marker["custom_data"]:
                candidates.append((frame_key, data))
        if len(candidates) != 1 or int(float(candidates[0][0])) != marker["frame"]:
            raise BlueprintError(f"picture repair marker {lookup_name} does not prove exact relative-frame readback")
    before = receipt["properties_before"]; after = receipt["properties_after"]
    transform_keys = set(before["transform"]); crop_keys = set(before["crop"])
    if before.keys() != after.keys() or set(after["transform"]) != transform_keys or set(after["crop"]) != crop_keys:
        raise BlueprintError("picture repair property evidence shape mismatch")
    transform_diff = {key for key in transform_keys if before["transform"][key] != after["transform"][key]}
    crop_diff = {key for key in crop_keys if before["crop"][key] != after["crop"][key]}
    action = receipt["repair_action"]
    if action == "confirmed_no_change":
        if transform_diff or crop_diff or receipt["before_frame_sha256"] != receipt["after_frame_sha256"] or receipt["rotation_confirmed"] or receipt["mirror_confirmed"] or receipt["fit_reason"] is not None:
            raise BlueprintError("confirmed-no-change repair receipt changed structured properties or evidence")
    elif receipt["before_frame_sha256"] == receipt["after_frame_sha256"]:
        raise BlueprintError("changed picture repair needs distinct rendered before/after evidence")
    elif action == "rotation":
        if not receipt["rotation_confirmed"] or receipt["mirror_confirmed"] or receipt["fit_reason"] is not None or transform_diff != {"RotationAngle"} or crop_diff or after["transform"]["RotationAngle"] == before["transform"]["RotationAngle"]:
            raise BlueprintError("rotation repair changed properties outside a confirmed RotationAngle change")
    elif action == "mirror":
        if receipt["rotation_confirmed"] or not receipt["mirror_confirmed"] or receipt["fit_reason"] is not None or not transform_diff or not transform_diff <= {"FlipX", "FlipY"} or crop_diff:
            raise BlueprintError("mirror repair changed properties outside a confirmed FlipX/FlipY change")
    elif action == "fit_crop":
        reason = receipt["fit_reason"]
        allowed_transform = {"Pan", "Tilt", "ZoomX", "ZoomY"}
        allowed_crop = crop_keys
        if receipt["rotation_confirmed"] or receipt["mirror_confirmed"] or not isinstance(reason, dict) or reason["visible_borders"] is not True or before["transform"]["RotationAngle"] != reason["rotation_angle"] or after["transform"]["RotationAngle"] != reason["rotation_angle"] or not (transform_diff & allowed_transform or crop_diff) or not transform_diff <= allowed_transform or not crop_diff <= allowed_crop:
            raise BlueprintError("fit/crop repair is not justified by visible borders from a confirmed rotation")
    else:
        raise BlueprintError("unknown picture repair action")


def build_executed_execution_receipt(
    pending_receipt: dict[str, Any], picture_repair_receipts: list[dict[str, Any]],
    request: dict[str, Any], bound: dict[str, Any], handoff: dict[str, Any],
    media_inventory: dict[str, Any], phase17_inputs: dict[str, Any],
) -> dict[str, Any]:
    if pending_receipt.get("status") != "assembled_pending_repair":
        raise BlueprintError("executed receipt must be staged from an assembled pending receipt")
    validate_resolve_execution_receipt(pending_receipt, request, bound, handoff, media_inventory, phase17_inputs)
    receipt = copy.deepcopy(pending_receipt)
    receipt["status"] = "executed_verified"; receipt["evidence_origin"] = "davinci_resolve_pro_live"; receipt["picture_repair_receipts"] = copy.deepcopy(picture_repair_receipts)
    for item in receipt["actual_items"]:
        repair = next((row for row in receipt["picture_repair_receipts"] if row.get("timeline_item_id") == item["timeline_item_id"]), None)
        if repair is None:
            raise BlueprintError("executed receipt needs one repair receipt per item")
        validate_picture_repair_receipt(repair, item, receipt["duplicate_timeline_id"])
    receipt["qc"] = _recomputed_qc(receipt["actual_items"], bound, repairs_complete=True)
    receipt.pop("resolve_execution_receipt_sha256", None)
    receipt["resolve_execution_receipt_sha256"] = canonical_sha256(receipt)
    _check(receipt, "resolve_execution_receipt")
    validate_resolve_execution_receipt(receipt, request, bound, handoff, media_inventory, phase17_inputs)
    return receipt


def validate_resolve_execution_receipt(receipt: dict[str, Any], request: dict[str, Any], bound: dict[str, Any], handoff: dict[str, Any], media_inventory: dict[str, Any], phase17_inputs: dict[str, Any]) -> dict[str, Any]:
    _check(receipt, "resolve_execution_receipt"); _self_hash(receipt, "resolve_execution_receipt_sha256")
    validate_resolve_execution_request(request, bound, handoff, media_inventory, phase17_inputs)
    if receipt["resolve_execution_request_sha256"] != request["resolve_execution_request_sha256"] or receipt["bound_resolve_edit_plan_sha256"] != bound["bound_resolve_edit_plan_sha256"] or receipt["duplicate_handshake_sha256"] != media_inventory["duplicate_handshake"]["duplicate_handshake_sha256"]:
        raise BlueprintError("execution receipt input SHA mismatch")
    if receipt["original_timeline_id"] != request["original_timeline_id"] or receipt["duplicate_timeline_id"] != request["duplicate_timeline_id"]:
        raise BlueprintError("execution receipt timeline mismatch")
    if receipt["original_after_snapshot"] != media_inventory["original_timeline"] or receipt["before_snapshot"] != media_inventory["duplicate_timeline"]:
        raise BlueprintError("execution receipt before/original snapshot mismatch")
    if receipt["mcp_response"] is not None and receipt["mcp_response_sha256"] != canonical_sha256(receipt["mcp_response"]):
        raise BlueprintError("MCP response SHA mismatch")
    status = receipt["status"]
    if status == "dry_run_verified":
        if receipt != build_dry_run_execution_receipt(request, bound, handoff, media_inventory, phase17_inputs):
            raise BlueprintError("dry-run receipt is not deterministic")
        return receipt
    if status == "failed":
        if not receipt["failure_reason"] or receipt["qc"]["original_unchanged"] is not True:
            raise BlueprintError("failed receipt needs a reason and original immutability proof")
        return receipt
    if receipt["mcp_response"] is None or receipt["after_snapshot"] is None:
        raise BlueprintError("live receipt lacks MCP response or after snapshot")
    _validate_track_creation_receipts(receipt["track_creation_receipts"], request, bound, media_inventory["duplicate_timeline"], required=True)
    normalized = _validate_post_append_state(receipt["actual_items"], receipt["after_snapshot"], receipt["original_after_snapshot"], bound, media_inventory)
    _validate_append_response(receipt["mcp_response"], normalized, media_inventory["duplicate_timeline"])
    if normalized != receipt["actual_items"]:
        raise BlueprintError("actual item ordering is not canonical")
    if status == "assembled_pending_repair":
        pending_qc = {**_recomputed_qc(normalized, bound, repairs_complete=False), "ending_valid": False}
        if receipt["picture_repair_receipts"] or receipt["qc"] != pending_qc or receipt["qc"]["repair_complete"] or receipt["qc"]["ending_valid"]:
            raise BlueprintError("pending repair cannot claim completion")
        return receipt
    if status != "executed_verified" or receipt["evidence_origin"] != "davinci_resolve_pro_live":
        raise BlueprintError("unknown or non-live completed execution receipt")
    repairs = {row["timeline_item_id"]: row for row in receipt["picture_repair_receipts"]}
    if len(repairs) != len(normalized) or set(repairs) != {row["timeline_item_id"] for row in normalized}:
        raise BlueprintError("executed receipt lacks exactly one repair receipt per actual item")
    for item in normalized:
        validate_picture_repair_receipt(repairs[item["timeline_item_id"]], item, request["duplicate_timeline_id"])
    expected_qc = _recomputed_qc(normalized, bound, repairs_complete=True)
    if receipt["qc"] != expected_qc or receipt["qc"] != {"source_ranges_valid": True, "gap_overlap_valid": True, "ending_valid": True, "original_unchanged": True, "repair_complete": True}:
        raise BlueprintError("executed receipt QC is not a recomputed verified postflight")
    return receipt


__all__ = [
    "build_timeline_snapshot", "build_phase17_execution_handoff", "validate_phase17_execution_handoff", "build_duplicate_intent_request", "validate_duplicate_intent_request", "build_duplicate_handshake", "validate_duplicate_handshake", "build_resolve_media_inventory", "validate_resolve_media_inventory", "build_bound_resolve_edit_plan", "validate_bound_resolve_edit_plan", "validate_talking_head_broll_ranges", "build_resolve_execution_request", "validate_resolve_execution_request", "build_dry_run_execution_receipt", "build_pending_execution_receipt", "build_executed_execution_receipt", "validate_picture_repair_receipt", "validate_resolve_execution_receipt", "rational",
]
