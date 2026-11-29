"""Closed post-assembly picture-repair workflow for production Phase 18A.

This module never connects to Resolve.  It validates the App-captured assembly
readbacks, emits exact capture/repair handoffs for the verified edit duplicate,
and turns their live readbacks into the existing ``executed_verified`` receipt.
The Phase 17 review timeline, source media, original timeline, and Windows
semantic database are never used as mutation targets here.
"""
from __future__ import annotations

import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from .candidate_geometry_job import (
        CandidateGeometryJobError,
        build_job as build_candidate_geometry_job,
        validate_result as validate_candidate_geometry_result,
    )
    from .candidate_geometry_plan import (
        CAPTURE_BUNDLE_FILENAME,
        REPAIR_PLAN_FILENAME,
        write_json,
    )
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .production_run import (
        _phase17_inputs_from_manifest,
        _phase18a_live_policy,
        _parse_artifact,
        _timeline_current,
        _timeline_snapshot_from_live_readback,
        _validated_live_step_results,
        build_phase18a_live_handoff,
        import_phase18a_live_execution_result,
        validate_production_run_manifest,
    )
    from .resolve_execution import (
        _fraction,
        _round_half_up,
        build_executed_execution_receipt,
        build_pending_execution_receipt,
    )
    from .semantic_frame_contract import sha256_file
except ImportError:  # pragma: no cover - direct module execution
    from candidate_geometry_job import (
        CandidateGeometryJobError,
        build_job as build_candidate_geometry_job,
        validate_result as validate_candidate_geometry_result,
    )
    from candidate_geometry_plan import CAPTURE_BUNDLE_FILENAME, REPAIR_PLAN_FILENAME, write_json
    from editing_blueprint import BlueprintError, canonical_sha256
    from production_run import (
        _phase17_inputs_from_manifest,
        _phase18a_live_policy,
        _parse_artifact,
        _timeline_current,
        _timeline_snapshot_from_live_readback,
        _validated_live_step_results,
        build_phase18a_live_handoff,
        import_phase18a_live_execution_result,
        validate_production_run_manifest,
    )
    from resolve_execution import (
        _fraction,
        _round_half_up,
        build_executed_execution_receipt,
        build_pending_execution_receipt,
    )
    from semantic_frame_contract import sha256_file


SCHEMA_VERSION = 1
CAPTURE_HANDOFF_KIND = "phase18a_picture_capture_handoff"
REPAIR_HANDOFF_KIND = "phase18a_picture_repair_handoff"
CAPTURE_RESULT_FILENAME = "phase18a_picture_capture_bundle.json"
PENDING_RECEIPT_FILENAME = "phase18a_pending_execution_receipt.json"
LIVE_RESULT_FILENAME = "phase18a_live_result_bundle.json"
STRUCTURE_PARAMS = {
    "track_types": ["video", "audio", "subtitle"],
    "include_markers": True,
    "include_clip_properties": False,
}


def _phase18a_context(manifest: dict[str, Any]) -> dict[str, Any]:
    validate_production_run_manifest(manifest)
    handoff = build_phase18a_live_handoff(manifest)
    phase17_handoff = _parse_artifact(
        next(
            row for row in manifest["stages"]["phase17_handoff"]["artifacts"]
            if row["artifact_kind"] == "phase17_execution_handoff"
        ),
        manifest["run_id"],
    )
    if phase17_handoff is None:
        raise BlueprintError("Phase 18A requires an attached Phase 17 execution handoff")
    parsed: dict[str, dict[str, Any]] = {}
    for row in manifest["stages"]["phase18a"]["artifacts"]:
        value = _parse_artifact(row, manifest["run_id"])
        if value is None:
            raise BlueprintError("Phase 18A post-assembly does not accept pending artifact envelopes")
        parsed[row["artifact_kind"]] = value
    expected = {
        "resolve_media_inventory",
        "bound_resolve_edit_plan",
        "resolve_execution_request",
        "resolve_execution_receipt",
    }
    if set(parsed) != expected:
        raise BlueprintError("Phase 18A post-assembly requires the complete dry-run artifact set")
    return {
        "handoff": handoff,
        "media_inventory": parsed["resolve_media_inventory"],
        "bound": parsed["bound_resolve_edit_plan"],
        "request": parsed["resolve_execution_request"],
        "phase17_handoff": phase17_handoff,
        "phase17": _phase17_inputs_from_manifest(manifest),
    }


def _business_result(result: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(result, dict) or set(result) - {"_versioning"} != keys:
        raise BlueprintError(f"{label} Resolve result shape is invalid")
    if "_versioning" in result and not isinstance(result["_versioning"], dict):
        raise BlueprintError(f"{label} versioning evidence is invalid")
    return {key: copy.deepcopy(result[key]) for key in keys}


def _assembly_context(manifest: dict[str, Any], assembly_execution: dict[str, Any]) -> dict[str, Any]:
    context = _phase18a_context(manifest)
    results = _validated_live_step_results(assembly_execution, context["handoff"])
    request = context["request"]
    bound = context["bound"]

    append_index = next(
        index for index, step in enumerate(request["steps"])
        if step["tool"] == "media_pool" and step["action"] == "append_to_timeline"
    )
    append_result = _business_result(
        results[append_index]["result"],
        {"success", "count", "items", "verified_operation"},
        "Phase 18A append",
    )
    if append_result["success"] is not True:
        raise BlueprintError("Phase 18A append did not succeed")
    clip_infos = request["steps"][append_index]["params"]["clip_infos"]
    returned = append_result["items"]
    if append_result["count"] != len(clip_infos) or len(returned) != len(clip_infos):
        raise BlueprintError("Phase 18A append result coverage is incomplete")

    unmatched = list(bound["expected_structure"]["planned_items"])
    placements = []
    for clip_info, item in zip(clip_infos, returned):
        timeline_item_id = item.get("timeline_item_id") if isinstance(item, dict) else None
        if not isinstance(timeline_item_id, str) or not timeline_item_id:
            raise BlueprintError("Phase 18A append result lacks a real timeline item id")
        matches = [
            row for row in unmatched
            if row["media_pool_item_id"] == clip_info["media_pool_item_id"]
            and row["source_start_frame"] == clip_info["start_frame"]
            and row["source_end_frame"] == clip_info["end_frame"]
            and row["record_start_frame"] == clip_info["record_frame"]
            and row["track_index"] == clip_info["track_index"]
        ]
        if len(matches) != 1:
            raise BlueprintError("Phase 18A append order cannot be bound to one planned placement")
        placement = copy.deepcopy(matches[0])
        unmatched.remove(matches[0])
        placement["timeline_item_id"] = timeline_item_id
        placements.append(placement)
    if unmatched:
        raise BlueprintError("Phase 18A append did not cover every planned placement")

    track_receipts = []
    for ordinal, track in enumerate(bound["track_creation_steps"], 1):
        add_index = next(
            index for index, step in enumerate(request["steps"])
            if step["action"] == "add_track"
            and step["params"]["options"]["index"] == track["track_index"]
        )
        current_step, add_step, count_step = (
            request["steps"][add_index - 1],
            request["steps"][add_index],
            request["steps"][add_index + 1],
        )
        current = results[add_index - 1]["result"]
        add = _business_result(results[add_index]["result"], {"success"}, "Phase 18A add track")
        count = results[add_index + 1]["result"]
        track_receipts.append({
            "sequence": ordinal,
            "target_timeline_id": context["media_inventory"]["duplicate_timeline"]["timeline_id"],
            "track_type": track["track_type"],
            "track_index": track["track_index"],
            "expected_count": track["expected_count"],
            "current_readback_sequence": current_step["sequence"],
            "current_readback": copy.deepcopy(current),
            "add_track_sequence": add_step["sequence"],
            "add_track_response": add,
            "get_track_count_sequence": count_step["sequence"],
            "get_track_count_response": copy.deepcopy(count),
        })

    return {
        **context,
        "assembly_results": results,
        "append_response": append_result,
        "placements": placements,
        "track_creation_receipts": track_receipts,
    }


def _sample_frames(placement: dict[str, Any]) -> list[dict[str, Any]]:
    record_duration = placement["record_end_frame_absolute"] - placement["record_start_frame_absolute"]
    source_duration = placement["source_end_frame"] - placement["source_start_frame"]
    offsets = sorted({
        min(record_duration - 1, max(0, _round_half_up(Fraction(record_duration) * fraction)))
        for fraction in (Fraction(1, 4), Fraction(1, 2), Fraction(3, 4))
    })
    source_rate = _fraction(placement["source_fps"], "Phase 18A source FPS", positive=True)
    frames = []
    for index, offset in enumerate(offsets, 1):
        source_offset = _round_half_up(Fraction(offset * source_duration, record_duration))
        source_frame = placement["source_start_frame"] + source_offset
        frames.append({
            "index": index,
            "record_frame": placement["record_start_frame_absolute"] + offset,
            "expected_source_frame": source_frame,
            "source_time_seconds": float(Fraction(source_frame, 1) / source_rate),
        })
    return frames


def _review_plan(placements: list[dict[str, Any]]) -> dict[str, Any]:
    batches = []
    for offset in range(0, len(placements), 15):
        rows = placements[offset:offset + 15]
        batch_id = f"phase18a-batch-{len(batches) + 1:03d}"
        batches.append({
            "batch_id": batch_id,
            "batch_size": len(rows),
            "is_tail_batch": len(rows) < 8,
            "targets": [
                {
                    "candidate_id": row["execution_placement_id"],
                    "slot_id": row["slot_id"],
                    "source_start_seconds": float(Fraction(row["source_start_frame"], 1) / _fraction(row["source_fps"], "source FPS", positive=True)),
                    "source_end_seconds": float(Fraction(row["source_end_frame"], 1) / _fraction(row["source_fps"], "source FPS", positive=True)),
                }
                for row in rows
            ],
        })
    return {"schema_version": 1, "batches": batches}


def build_phase18a_picture_capture_handoff(
    manifest: dict[str, Any],
    assembly_execution: dict[str, Any],
    *,
    output_root: str | Path,
) -> dict[str, Any]:
    context = _assembly_context(manifest, assembly_execution)
    root = Path(output_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    plan = _review_plan(context["placements"])
    duplicate = context["media_inventory"]["duplicate_timeline"]
    original = context["media_inventory"]["original_timeline"]
    steps = []

    def add(tool: str, action: str, params: dict[str, Any], target: str | None = None) -> None:
        row = {
            "sequence": len(steps) + 1,
            "tool": tool,
            "action": action,
            "params": copy.deepcopy(params),
            "readback_required": True,
        }
        if target is not None:
            row["target_timeline_id"] = target
        steps.append(row)

    add("timeline", "set_current", {"index": duplicate["timeline_index"]}, duplicate["timeline_id"])
    add("timeline", "get_current", {}, duplicate["timeline_id"])
    add("timeline", "probe_timeline_structure", STRUCTURE_PARAMS, duplicate["timeline_id"])
    by_id = {row["execution_placement_id"]: row for row in context["placements"]}
    for batch in plan["batches"]:
        output_directory = root / batch["batch_id"] / "raw"
        output_directory.mkdir(parents=True, exist_ok=True)
        add("timeline", "phase18a_picture_capture", {
            "timeline_id": duplicate["timeline_id"],
            "output_directory": str(output_directory),
            "items": [
                {
                    "execution_placement_id": target["candidate_id"],
                    "timeline_item_id": by_id[target["candidate_id"]]["timeline_item_id"],
                    "media_pool_item_id": by_id[target["candidate_id"]]["media_pool_item_id"],
                    "track_index": by_id[target["candidate_id"]]["track_index"],
                    "record_start_frame": by_id[target["candidate_id"]]["record_start_frame_absolute"],
                    "record_end_frame": by_id[target["candidate_id"]]["record_end_frame_absolute"],
                    "source_start_frame": by_id[target["candidate_id"]]["source_start_frame"],
                    "source_end_frame": by_id[target["candidate_id"]]["source_end_frame"],
                    "frames": _sample_frames(by_id[target["candidate_id"]]),
                }
                for target in batch["targets"]
            ],
        }, duplicate["timeline_id"])
    add("timeline", "set_current", {"index": original["timeline_index"]}, original["timeline_id"])
    add("timeline", "get_current", {}, original["timeline_id"])
    add("timeline", "probe_timeline_structure", STRUCTURE_PARAMS, original["timeline_id"])
    add("timeline", "set_current", {"index": duplicate["timeline_index"]}, duplicate["timeline_id"])
    add("timeline", "get_current", {}, duplicate["timeline_id"])
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": CAPTURE_HANDOFF_KIND,
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": "production",
        "execution_workspace": {
            "project_id": context["media_inventory"]["project"]["project_id"],
            "project_name": context["media_inventory"]["project"]["project_name"],
            "original_timeline_id": original["timeline_id"],
            "original_timeline_name": original["timeline_name"],
            "duplicate_timeline_id": duplicate["timeline_id"],
            "duplicate_timeline_name": duplicate["timeline_name"],
        },
        "review_plan": plan,
        "output_root": str(root),
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def _capture_execution_context(
    manifest: dict[str, Any],
    assembly_execution: dict[str, Any],
    capture_execution: dict[str, Any],
    *,
    output_root: str | Path,
) -> dict[str, Any]:
    assembly = _assembly_context(manifest, assembly_execution)
    handoff = build_phase18a_picture_capture_handoff(
        manifest, assembly_execution, output_root=output_root
    )
    results = _validated_live_step_results(capture_execution, handoff)
    duplicate = assembly["media_inventory"]["duplicate_timeline"]
    original = assembly["media_inventory"]["original_timeline"]
    if _business_result(results[0]["result"], {"success"}, "select duplicate") != {"success": True}:
        raise BlueprintError("Phase 18A capture did not select the duplicate")
    duplicate_current = _timeline_current(results[1]["result"])
    if duplicate_current["id"] != duplicate["timeline_id"] or duplicate_current["name"] != duplicate["timeline_name"]:
        raise BlueprintError("Phase 18A capture current timeline is not the duplicate")
    timeline_list = assembly["media_inventory"]["duplicate_handshake"]["timeline_list_readback"]
    duplicate_after = _timeline_snapshot_from_live_readback(timeline_list, results[1]["result"], results[2]["result"])

    capture_steps = [
        (index, step) for index, step in enumerate(handoff["request_steps"])
        if step["action"] == "phase18a_picture_capture"
    ]
    batches = []
    actual_items = []
    placement_by_id = {row["execution_placement_id"]: row for row in assembly["placements"]}
    for (result_index, step), batch in zip(capture_steps, handoff["review_plan"]["batches"]):
        result = results[result_index]["result"]
        required = {"success", "kind", "timeline_id", "timeline_name", "item_count", "items"}
        if not isinstance(result, dict) or set(result) != required:
            raise BlueprintError("Phase 18A picture capture result shape is invalid")
        if result["success"] is not True or result["kind"] != "phase18a_picture_capture_receipt" or result["timeline_id"] != duplicate["timeline_id"] or result["timeline_name"] != duplicate["timeline_name"]:
            raise BlueprintError("Phase 18A picture capture is not bound to the edit duplicate")
        requests = step["params"]["items"]
        if result["item_count"] != len(requests) or len(result["items"]) != len(requests):
            raise BlueprintError("Phase 18A picture capture coverage is incomplete")
        output_directory = Path(step["params"]["output_directory"]).resolve()
        captured = []
        target_by_id = {row["candidate_id"]: row for row in batch["targets"]}
        for request, item in zip(requests, result["items"]):
            expected_keys = {
                "execution_placement_id", "timeline_item_id", "media_pool_item_id", "track_index", "item_index",
                "record_start_frame", "record_end_frame", "source_start_frame", "source_end_frame",
                "transform_before", "crop_before", "frames",
            }
            if not isinstance(item, dict) or set(item) != expected_keys:
                raise BlueprintError("Phase 18A captured item shape is invalid")
            for key in request:
                if key != "frames" and item.get(key) != request[key]:
                    raise BlueprintError(f"Phase 18A captured item changed at {key}")
            if not isinstance(item["item_index"], int) or item["item_index"] < 0:
                raise BlueprintError("Phase 18A capture lacks the item locator index")
            if not isinstance(item["transform_before"], dict) or not isinstance(item["crop_before"], dict):
                raise BlueprintError("Phase 18A capture lacks picture properties")
            frames = []
            if len(item["frames"]) != len(request["frames"]):
                raise BlueprintError("Phase 18A capture frame coverage is incomplete")
            for expected_frame, frame in zip(request["frames"], item["frames"]):
                keys = {"index", "record_frame", "expected_source_frame", "time_seconds", "timecode", "absolute_path", "bytes_sha256"}
                if not isinstance(frame, dict) or set(frame) != keys:
                    raise BlueprintError("Phase 18A captured frame shape is invalid")
                for left, right in (("index", "index"), ("record_frame", "record_frame"), ("expected_source_frame", "expected_source_frame"), ("time_seconds", "source_time_seconds")):
                    if frame[left] != expected_frame[right]:
                        raise BlueprintError("Phase 18A captured frame identity changed")
                path = Path(frame["absolute_path"])
                if not path.is_absolute() or path.is_symlink() or path.parent.resolve() != output_directory or not path.is_file() or sha256_file(path) != frame["bytes_sha256"]:
                    raise BlueprintError("Phase 18A captured frame bytes are unavailable or changed")
                frames.append(copy.deepcopy(frame))
            placement = placement_by_id[item["execution_placement_id"]]
            actual_items.append({
                "execution_placement_id": placement["execution_placement_id"],
                "timeline_item_id": item["timeline_item_id"],
                "media_pool_item_id": item["media_pool_item_id"],
                "track_type": "video",
                "track_index": item["track_index"],
                "item_index": item["item_index"],
                "source_start_frame": item["source_start_frame"],
                "source_end_frame": item["source_end_frame"],
                "record_start_frame": item["record_start_frame"],
                "record_start_frame_relative": placement["record_start_frame"],
                "record_end_frame": item["record_end_frame"],
            })
            target = target_by_id[item["execution_placement_id"]]
            captured.append({
                "candidate_id": item["execution_placement_id"],
                "slot_id": target["slot_id"],
                **{key: copy.deepcopy(item[key]) for key in expected_keys if key not in {"execution_placement_id", "frames"}},
                "frames": frames,
            })
        batches.append({"batch_id": batch["batch_id"], "candidates": captured})

    tail = 3 + len(capture_steps)
    if _business_result(results[tail]["result"], {"success"}, "select original") != {"success": True}:
        raise BlueprintError("Phase 18A capture did not select the original for immutability readback")
    original_current = _timeline_current(results[tail + 1]["result"])
    if original_current["id"] != original["timeline_id"] or original_current["name"] != original["timeline_name"]:
        raise BlueprintError("Phase 18A original timeline identity changed")
    original_after = _timeline_snapshot_from_live_readback(timeline_list, results[tail + 1]["result"], results[tail + 2]["result"])
    if _business_result(results[tail + 3]["result"], {"success"}, "restore duplicate") != {"success": True}:
        raise BlueprintError("Phase 18A capture did not restore the edit duplicate")
    restored = _timeline_current(results[tail + 4]["result"])
    if restored["id"] != duplicate["timeline_id"] or restored["name"] != duplicate["timeline_name"]:
        raise BlueprintError("Phase 18A capture did not finish on the edit duplicate")

    capture_bundle = {
        "schema_version": 1,
        "kind": "candidate_review_capture_bundle",
        "status": "captured_frames_verified",
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "review_workspace": copy.deepcopy(handoff["execution_workspace"]),
        "batches": batches,
    }
    pending = build_pending_execution_receipt(
        assembly["request"], assembly["bound"], assembly["phase17_handoff"],
        assembly["media_inventory"], assembly["phase17"],
        mcp_response=assembly["append_response"],
        actual_items=actual_items,
        after_snapshot=duplicate_after,
        original_after_snapshot=original_after,
        track_creation_receipts=assembly["track_creation_receipts"],
    )
    return {
        **assembly,
        "capture_handoff": handoff,
        "capture_results": results,
        "review_plan": handoff["review_plan"],
        "capture_bundle": capture_bundle,
        "pending_receipt": pending,
    }


def complete_phase18a_picture_capture(
    manifest: dict[str, Any],
    assembly_execution: dict[str, Any],
    capture_execution: dict[str, Any],
    *,
    output_root: str | Path,
) -> dict[str, Any]:
    context = _capture_execution_context(
        manifest, assembly_execution, capture_execution, output_root=output_root
    )
    root = Path(output_root).resolve()
    capture_path = write_json(root / CAPTURE_RESULT_FILENAME, context["capture_bundle"])
    # CandidateGeometryJob intentionally consumes the same strict frame schema;
    # this final-timeline workflow supplies a separate run-local root and result.
    try:
        job = build_candidate_geometry_job(
            job_id=f"phase18a-geometry-{manifest['run_id'].removeprefix('run-')}",
            review_plan=context["review_plan"],
            capture_bundle_path=capture_path,
        )
    except CandidateGeometryJobError as exc:
        raise BlueprintError(str(exc)) from exc
    write_json(root / PENDING_RECEIPT_FILENAME, context["pending_receipt"])
    return {
        "status": "assembled_pending_picture_repair",
        "capture_bundle_path": str(capture_path),
        "pending_receipt_path": str(root / PENDING_RECEIPT_FILENAME),
        "job": job,
    }


def _validated_geometry(
    context: dict[str, Any], result_path: str | Path, *, output_root: str | Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    root = Path(output_root).resolve()
    result = Path(result_path).resolve()
    expected = root / "local_qwen_candidate_geometry_result.json"
    if result != expected or not result.is_file():
        raise BlueprintError("Phase 18A geometry result path is not the fixed run-local result")
    import json

    value = json.loads(result.read_text(encoding="utf-8"))
    try:
        normalized, capture = validate_candidate_geometry_result(
            value, root / CAPTURE_RESULT_FILENAME
        )
    except CandidateGeometryJobError as exc:
        raise BlueprintError(str(exc)) from exc
    if capture != context["capture_bundle"] or normalized["review_plan"] != context["review_plan"]:
        raise BlueprintError("Phase 18A geometry result is stale")
    repair_path = Path(normalized["repair_plan_path"]).resolve()
    if repair_path != root / REPAIR_PLAN_FILENAME:
        raise BlueprintError("Phase 18A geometry result points to another repair plan")
    repair_plan = json.loads(repair_path.read_text(encoding="utf-8"))
    return normalized, repair_plan


def build_phase18a_picture_repair_handoff(
    manifest: dict[str, Any],
    assembly_execution: dict[str, Any],
    capture_execution: dict[str, Any],
    *,
    geometry_result_path: str | Path,
    output_root: str | Path,
) -> dict[str, Any]:
    context = _capture_execution_context(
        manifest, assembly_execution, capture_execution, output_root=output_root
    )
    _, repair_plan = _validated_geometry(context, geometry_result_path, output_root=output_root)
    unresolved = [row for row in repair_plan["decisions"] if row["status"] == "unresolved_rejected"]
    if unresolved:
        raise BlueprintError(
            f"Phase 18A picture repair has {len(unresolved)} unresolved item(s); manual review is required"
        )
    duplicate = context["media_inventory"]["duplicate_timeline"]
    original = context["media_inventory"]["original_timeline"]
    steps = []

    def add(action: str, params: dict[str, Any], target: str) -> None:
        steps.append({
            "sequence": len(steps) + 1,
            "tool": "timeline",
            "action": action,
            "target_timeline_id": target,
            "params": copy.deepcopy(params),
            "readback_required": True,
        })

    add("set_current", {"index": duplicate["timeline_index"]}, duplicate["timeline_id"])
    add("get_current", {}, duplicate["timeline_id"])
    capture_by_id = {
        row["candidate_id"]: row
        for batch in context["capture_bundle"]["batches"] for row in batch["candidates"]
    }
    for batch in repair_plan["batches"]:
        items = []
        for request in batch["params"]["candidates"]:
            updates = copy.deepcopy(request["transform_updates"])
            if set(updates) == {"RotationAngle"}:
                angle = updates["RotationAngle"]
                if isinstance(angle, bool) or not isinstance(angle, (int, float)):
                    raise BlueprintError("Phase 18A rotation update is not numeric")
                updates["RotationAngle"] = float(angle) % 360.0
            if not updates:
                repair_action = "confirmed_no_change"
            elif set(updates) == {"RotationAngle"}:
                repair_action = "rotation"
            elif set(updates) in ({"FlipX"}, {"FlipY"}):
                repair_action = "mirror"
            else:
                raise BlueprintError("Phase 18A cannot represent a combined or arbitrary automatic repair")
            captured = capture_by_id[request["candidate_id"]]
            marker_data = "phase18a.picture-repair:" + canonical_sha256({
                "duplicate_timeline_id": duplicate["timeline_id"],
                "timeline_item_id": request["timeline_item_id"],
                "repair_intent": "post_append_picture_repair",
            })
            items.append({
                "execution_placement_id": request["candidate_id"],
                "timeline_item_id": request["timeline_item_id"],
                "media_pool_item_id": request["media_pool_item_id"],
                "track_index": request["track_index"],
                "item_index": request["item_index"],
                "record_start_frame": request["record_start_frame"],
                "record_start_frame_relative": next(
                    row["record_start_frame_relative"] for row in context["pending_receipt"]["actual_items"]
                    if row["timeline_item_id"] == request["timeline_item_id"]
                ),
                "record_end_frame": request["record_end_frame"],
                "source_start_frame": request["source_start_frame"],
                "source_end_frame": request["source_end_frame"],
                "repair_action": repair_action,
                "transform_before": request["transform_before"],
                "crop_before": request["crop_before"],
                "transform_updates": updates,
                "crop_updates": request["crop_updates"],
                "marker_custom_data": marker_data,
                "rationale": request["rationale"],
                "frames": [
                    {
                        "index": frame["index"],
                        "record_frame": frame["record_frame"],
                        "expected_source_frame": frame["expected_source_frame"],
                        "source_time_seconds": frame["time_seconds"],
                        "before_path": frame["absolute_path"],
                        "before_sha256": frame["bytes_sha256"],
                    }
                    for frame in captured["frames"]
                ],
            })
        output_directory = Path(output_root).resolve() / "repaired_frames" / batch["batch_id"]
        output_directory.mkdir(parents=True, exist_ok=True)
        add("phase18a_apply_picture_repairs", {
            "timeline_id": duplicate["timeline_id"],
            "output_directory": str(output_directory),
            "items": items,
        }, duplicate["timeline_id"])
    add("probe_timeline_structure", STRUCTURE_PARAMS, duplicate["timeline_id"])
    add("set_current", {"index": original["timeline_index"]}, original["timeline_id"])
    add("get_current", {}, original["timeline_id"])
    add("probe_timeline_structure", STRUCTURE_PARAMS, original["timeline_id"])
    add("set_current", {"index": duplicate["timeline_index"]}, duplicate["timeline_id"])
    add("get_current", {}, duplicate["timeline_id"])
    add("probe_timeline_structure", STRUCTURE_PARAMS, duplicate["timeline_id"])
    return {
        "schema_version": 1,
        "kind": REPAIR_HANDOFF_KIND,
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": "production",
        "execution_workspace": copy.deepcopy(context["capture_handoff"]["execution_workspace"]),
        "geometry_result_path": str(Path(geometry_result_path).resolve()),
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def complete_phase18a_picture_repairs(
    manifest: dict[str, Any],
    assembly_execution: dict[str, Any],
    capture_execution: dict[str, Any],
    repair_execution: dict[str, Any],
    *,
    geometry_result_path: str | Path,
    output_root: str | Path,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    context = _capture_execution_context(
        manifest, assembly_execution, capture_execution, output_root=output_root
    )
    handoff = build_phase18a_picture_repair_handoff(
        manifest, assembly_execution, capture_execution,
        geometry_result_path=geometry_result_path, output_root=output_root,
    )
    results = _validated_live_step_results(repair_execution, handoff)
    duplicate = context["media_inventory"]["duplicate_timeline"]
    original = context["media_inventory"]["original_timeline"]
    if _business_result(results[0]["result"], {"success"}, "repair select duplicate") != {"success": True}:
        raise BlueprintError("Phase 18A repair did not select the duplicate")
    current = _timeline_current(results[1]["result"])
    if current["id"] != duplicate["timeline_id"] or current["name"] != duplicate["timeline_name"]:
        raise BlueprintError("Phase 18A repair current timeline is not the duplicate")
    repair_indexes = [
        index for index, step in enumerate(handoff["request_steps"])
        if step["action"] == "phase18a_apply_picture_repairs"
    ]
    receipts = []
    for index in repair_indexes:
        required = {"success", "kind", "status", "timeline_id", "timeline_name", "item_count", "items"}
        result = _business_result(
            results[index]["result"], required, "Phase 18A picture repair"
        )
        if result["success"] is not True or result["kind"] != "phase18a_picture_repair_receipt" or result["status"] != "repaired_frames_verified" or result["timeline_id"] != duplicate["timeline_id"] or result["timeline_name"] != duplicate["timeline_name"]:
            raise BlueprintError("Phase 18A picture repair result is not bound to the duplicate")
        expected_items = handoff["request_steps"][index]["params"]["items"]
        if result["item_count"] != len(expected_items) or len(result["items"]) != len(expected_items):
            raise BlueprintError("Phase 18A picture repair result coverage is incomplete")
        for expected, actual in zip(expected_items, result["items"]):
            if not isinstance(actual, dict) or set(actual) != {"execution_placement_id", "timeline_item_id", "picture_repair_receipt", "frames"}:
                raise BlueprintError("Phase 18A picture repair item shape is invalid")
            if actual["execution_placement_id"] != expected["execution_placement_id"] or actual["timeline_item_id"] != expected["timeline_item_id"]:
                raise BlueprintError("Phase 18A picture repair item identity changed")
            receipts.append(actual["picture_repair_receipt"])

    structure_index = repair_indexes[-1] + 1
    timeline_list = context["media_inventory"]["duplicate_handshake"]["timeline_list_readback"]
    duplicate_after = _timeline_snapshot_from_live_readback(
        timeline_list, results[1]["result"], results[structure_index]["result"]
    )
    if duplicate_after != context["pending_receipt"]["after_snapshot"]:
        raise BlueprintError("Phase 18A picture repair changed timeline structure")
    if _business_result(results[structure_index + 1]["result"], {"success"}, "repair select original") != {"success": True}:
        raise BlueprintError("Phase 18A repair did not select original for final proof")
    original_after = _timeline_snapshot_from_live_readback(
        timeline_list, results[structure_index + 2]["result"], results[structure_index + 3]["result"]
    )
    if original_after != original:
        raise BlueprintError("original timeline changed during Phase 18A picture repair")
    if _business_result(results[structure_index + 4]["result"], {"success"}, "repair restore duplicate") != {"success": True}:
        raise BlueprintError("Phase 18A repair did not restore duplicate")
    final_current = _timeline_current(results[structure_index + 5]["result"])
    final_duplicate = _timeline_snapshot_from_live_readback(
        timeline_list, results[structure_index + 5]["result"], results[structure_index + 6]["result"]
    )
    if final_current["id"] != duplicate["timeline_id"] or final_duplicate != duplicate_after:
        raise BlueprintError("Phase 18A final duplicate readback changed")

    executed = build_executed_execution_receipt(
        context["pending_receipt"], receipts, context["request"], context["bound"],
        context["phase17_handoff"], context["media_inventory"], context["phase17"],
    )
    result_bundle = {
        "media_inventory": context["media_inventory"],
        "bound_edit_plan": context["bound"],
        "request": context["request"],
        "receipt": executed,
    }
    updated = import_phase18a_live_execution_result(manifest, result_bundle)
    result_path = write_json(Path(output_root).resolve() / LIVE_RESULT_FILENAME, result_bundle)
    return updated, result_bundle, result_path


__all__ = [
    "CAPTURE_HANDOFF_KIND",
    "CAPTURE_RESULT_FILENAME",
    "LIVE_RESULT_FILENAME",
    "PENDING_RECEIPT_FILENAME",
    "REPAIR_HANDOFF_KIND",
    "build_phase18a_picture_capture_handoff",
    "build_phase18a_picture_repair_handoff",
    "complete_phase18a_picture_capture",
    "complete_phase18a_picture_repairs",
]
