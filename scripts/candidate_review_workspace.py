"""Live Phase 17 candidate-review workspace handoffs and receipts.

The module never connects to Resolve.  It emits closed, ordered handoffs for
the App-owned Claude session, validates the returned live MCP readbacks, and
projects them into the capture/repair receipts consumed by the fixed local
Qwen/Gemma jobs.  Source files, the original timeline, and the Windows semantic
database are read-only throughout this workflow.
"""
from __future__ import annotations

import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from .candidate_geometry_plan import validate_candidate_capture_bundle
    from .candidate_vision_plan import validate_candidate_review_workspace_receipt
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .production_run import (
        _phase18a_live_policy,
        _resolve_rate,
        _timeline_current,
        _timeline_rate_and_drop_frame,
        _timeline_snapshot_from_live_readback,
        _validated_live_step_results,
        candidate_review_plan,
        validate_production_run_manifest,
    )
    from .resolve_execution import (
        _ceil,
        _fraction,
        _round_half_up,
        _validate_append_response,
        build_duplicate_handshake,
        build_duplicate_intent_request,
        build_timeline_snapshot,
        rational,
        validate_duplicate_handshake,
    )
    from .semantic_frame_contract import sha256_file
except ImportError:  # pragma: no cover - direct module execution
    from candidate_geometry_plan import validate_candidate_capture_bundle
    from candidate_vision_plan import validate_candidate_review_workspace_receipt
    from editing_blueprint import BlueprintError, canonical_sha256
    from production_run import (
        _phase18a_live_policy,
        _resolve_rate,
        _timeline_current,
        _timeline_rate_and_drop_frame,
        _timeline_snapshot_from_live_readback,
        _validated_live_step_results,
        candidate_review_plan,
        validate_production_run_manifest,
    )
    from resolve_execution import (
        _ceil,
        _fraction,
        _round_half_up,
        _validate_append_response,
        build_duplicate_handshake,
        build_duplicate_intent_request,
        build_timeline_snapshot,
        rational,
        validate_duplicate_handshake,
    )
    from semantic_frame_contract import sha256_file


SCHEMA_VERSION = 1
STRUCTURE_PARAMS = {
    "track_types": ["video", "audio", "subtitle"],
    "include_markers": True,
    "include_clip_properties": False,
}
BOOTSTRAP_KIND = "candidate_review_bootstrap_handoff"
DUPLICATE_KIND = "candidate_review_duplicate_handoff"
ASSEMBLY_KIND = "candidate_review_assembly_handoff"
CAPTURE_KIND = "candidate_review_capture_handoff"
REPAIR_KIND = "candidate_review_repair_handoff"


def _business_result(result: Any, required_keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(result, dict) or set(result) - {"_versioning"} != required_keys:
        raise BlueprintError(f"{label} MCP result shape is invalid")
    if "_versioning" in result and not isinstance(result["_versioning"], dict):
        raise BlueprintError(f"{label} versioning evidence is invalid")
    return {key: result[key] for key in required_keys}


def _plan_id(manifest: dict[str, Any]) -> str:
    return f"candidate-review-{manifest['run_id'].removeprefix('run-')}"


def _manifest_context(manifest: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_production_run_manifest(manifest)
    plan = candidate_review_plan(manifest)
    return plan, {
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "plan_id": _plan_id(manifest),
    }


def build_candidate_review_bootstrap_handoff(manifest: dict[str, Any]) -> dict[str, Any]:
    _, context = _manifest_context(manifest)
    steps = [
        {"sequence": 1, "tool": "resolve_control", "action": "launch", "params": {}, "readback_required": True},
        {"sequence": 2, "tool": "project_manager", "action": "get_current", "params": {}, "readback_required": True},
        {"sequence": 3, "tool": "timeline", "action": "list", "params": {}, "readback_required": True},
        {"sequence": 4, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
        {"sequence": 5, "tool": "timeline", "action": "probe_timeline_structure", "params": copy.deepcopy(STRUCTURE_PARAMS), "readback_required": True},
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": BOOTSTRAP_KIND,
        **context,
        "execution_context": "production",
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def build_candidate_review_duplicate_handoff(manifest: dict[str, Any], bootstrap_execution: dict[str, Any]) -> dict[str, Any]:
    bootstrap = build_candidate_review_bootstrap_handoff(manifest)
    results = _validated_live_step_results(bootstrap_execution, bootstrap)
    if results[0]["result"].get("success") is not True:
        raise BlueprintError("Resolve launch did not return success for candidate review")
    project = results[1]["result"]
    if not isinstance(project, dict) or set(project) != {"name", "id"} or not project["name"] or not project["id"]:
        raise BlueprintError("candidate review requires a real current Resolve project")
    original = _timeline_snapshot_from_live_readback(results[2]["result"], results[3]["result"], results[4]["result"])
    duplicate_name = f"{original['timeline_name']} {_plan_id(manifest)}"
    intent = build_duplicate_intent_request(
        plan_id=_plan_id(manifest),
        original_timeline_id=original["timeline_id"],
        original_timeline_name=original["timeline_name"],
        requested_duplicate_name=duplicate_name,
    )
    steps = [
        {"sequence": 1, "tool": "timeline", "action": "get_current", "target_timeline_id": original["timeline_id"], "params": {}, "readback_required": True},
        {"sequence": 2, "tool": "timeline", "action": "duplicate", "target_timeline_id": original["timeline_id"], "params": {"name": duplicate_name}, "readback_required": True},
        {"sequence": 3, "tool": "timeline", "action": "list", "params": {}, "readback_required": True},
        {"sequence": 4, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
        {"sequence": 5, "tool": "timeline", "action": "probe_timeline_structure", "params": copy.deepcopy(STRUCTURE_PARAMS), "readback_required": True},
        {"sequence": 6, "tool": "timeline", "action": "get_setting", "params": {"name": ""}, "readback_required": True},
        {"sequence": 7, "tool": "media_pool", "action": "phase18a_inventory_snapshot", "params": {}, "readback_required": True},
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": DUPLICATE_KIND,
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": "production",
        "plan_id": _plan_id(manifest),
        "project": {"project_id": project["id"], "project_name": project["name"]},
        "original_timeline": original,
        "duplicate_intent": intent,
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def _duplicate_context(manifest: dict[str, Any], bootstrap_execution: dict[str, Any], duplicate_execution: dict[str, Any]):
    handoff = build_candidate_review_duplicate_handoff(manifest, bootstrap_execution)
    results = _validated_live_step_results(duplicate_execution, handoff)
    current = _timeline_current(results[0]["result"])
    original = handoff["original_timeline"]
    if current["id"] != original["timeline_id"] or current["name"] != original["timeline_name"]:
        raise BlueprintError("original timeline changed before candidate-review duplication")
    duplicate_response = _business_result(
        results[1]["result"], {"success", "name"}, "candidate-review duplicate"
    )
    expected_response = {"success": True, "name": handoff["duplicate_intent"]["requested_duplicate_name"]}
    if duplicate_response != expected_response:
        raise BlueprintError("candidate-review timeline.duplicate response is not exact")
    duplicate_current = _timeline_current(results[3]["result"])
    duplicate = _timeline_snapshot_from_live_readback(results[2]["result"], duplicate_current, results[4]["result"])
    handshake = build_duplicate_handshake(
        handoff["duplicate_intent"],
        project_id=handoff["project"]["project_id"],
        original_snapshot=original,
        duplicate_snapshot=duplicate,
        mcp_response=duplicate_response,
        timeline_list_readback=results[2]["result"],
    )
    validate_duplicate_handshake(handshake, handoff["duplicate_intent"], project_id=handoff["project"]["project_id"])
    timeline_fps, drop_frame = _timeline_rate_and_drop_frame(results[5]["result"], duplicate_current["start_timecode"])
    return {
        "handoff": handoff,
        "results": results,
        "original": original,
        "duplicate": duplicate,
        "duplicate_current": duplicate_current,
        "timeline_list": results[2]["result"],
        "handshake": handshake,
        "timeline_fps": timeline_fps,
        "drop_frame": drop_frame,
        "inventory": results[6]["result"],
    }


def _safe_relative_path(value: Any) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise BlueprintError("candidate source relative_path is invalid")
    path = Path(value.replace("\\", "/"))
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise BlueprintError("candidate source relative_path is unsafe")
    return path


def _live_media_bindings(review_plan: dict[str, Any], inventory: Any) -> tuple[str, dict[str, dict[str, Any]]]:
    if not isinstance(inventory, dict) or set(inventory) != {"media_pool_id", "clips"} or not isinstance(inventory["clips"], list):
        raise BlueprintError("candidate review media-pool inventory response is invalid")
    clips = inventory["clips"]
    seen_ids = set()
    for clip in clips:
        if not isinstance(clip, dict) or set(clip) != {"id", "name", "file_path", "fps", "frames"}:
            raise BlueprintError("candidate review media-pool clip row is invalid")
        if not isinstance(clip["id"], str) or not clip["id"] or clip["id"] in seen_ids:
            raise BlueprintError("candidate review media-pool ids are invalid")
        seen_ids.add(clip["id"])
    roots: set[Path] = set()
    file_hashes: dict[Path, str] = {}
    bindings: dict[str, dict[str, Any]] = {}
    for target in [row for batch in review_plan["batches"] for row in batch["targets"]]:
        relative = _safe_relative_path(target["relative_path"])
        matches = []
        for clip in clips:
            raw_path = clip["file_path"]
            if not isinstance(raw_path, str) or not raw_path:
                continue
            absolute = Path(raw_path).expanduser()
            if not absolute.is_absolute():
                continue
            absolute = absolute.resolve()
            if len(absolute.parts) < len(relative.parts) or tuple(absolute.parts[-len(relative.parts):]) != relative.parts:
                continue
            root = absolute
            for _ in relative.parts:
                root = root.parent
            if (root / relative).resolve() == absolute:
                matches.append((clip, absolute, root))
        if len(matches) != 1:
            raise BlueprintError("Resolve media pool must contain exactly one item for every review candidate source")
        clip, absolute, root = matches[0]
        if not absolute.is_file():
            raise BlueprintError("candidate review source file is missing")
        file_hashes.setdefault(absolute, sha256_file(absolute))
        if file_hashes[absolute] != target["source_sha256"]:
            raise BlueprintError("candidate review source bytes differ from the indexed source")
        try:
            duration_frames = int(str(clip["frames"]).strip())
        except (TypeError, ValueError) as exc:
            raise BlueprintError("candidate review media Frames value is invalid") from exc
        if duration_frames <= 0:
            raise BlueprintError("candidate review media Frames must be positive")
        roots.add(root)
        bindings[target["candidate_id"]] = {
            "candidate_id": target["candidate_id"],
            "slot_id": target["slot_id"],
            "media_pool_item_id": clip["id"],
            "absolute_path": str(absolute),
            "source_sha256": target["source_sha256"],
            "source_fps": _resolve_rate(clip["fps"], "candidate media FPS"),
            "duration_frames": duration_frames,
            "source_start_seconds": target["source_start_seconds"],
            "source_end_seconds": target["source_end_seconds"],
        }
    if len(roots) != 1:
        raise BlueprintError("candidate sources must resolve under one canonical media root")
    return str(next(iter(roots))), bindings


def _placements(review_plan: dict[str, Any], bindings: dict[str, dict[str, Any]], *, timeline_fps: dict[str, int], record_start: int, track_index: int):
    timeline_rate = _fraction(timeline_fps, "candidate timeline FPS", positive=True)
    cursor = int(record_start)
    rows = []
    for target in [row for batch in review_plan["batches"] for row in batch["targets"]]:
        binding = bindings[target["candidate_id"]]
        source_rate = _fraction(binding["source_fps"], "candidate source FPS", positive=True)
        source_start = _ceil(_fraction(target["source_start_seconds"], "candidate source start") * source_rate)
        source_end = _ceil(_fraction(target["source_end_seconds"], "candidate source end") * source_rate)
        if source_end <= source_start or source_end > binding["duration_frames"]:
            raise BlueprintError("candidate source range is outside the Resolve media item")
        record_duration = _round_half_up(Fraction(source_end - source_start) * timeline_rate / source_rate)
        if record_duration < 1:
            raise BlueprintError("candidate range is shorter than one timeline frame")
        rows.append({
            **binding,
            "source_start_frame": source_start,
            "source_end_frame": source_end,
            "record_start_frame": cursor,
            "record_end_frame": cursor + record_duration,
            "track_index": track_index,
        })
        cursor += record_duration
    return rows


def build_candidate_review_assembly_handoff(
    manifest: dict[str, Any],
    bootstrap_execution: dict[str, Any],
    duplicate_execution: dict[str, Any],
    *,
    output_root: str | Path,
) -> dict[str, Any]:
    review_plan, _ = _manifest_context(manifest)
    context = _duplicate_context(manifest, bootstrap_execution, duplicate_execution)
    root = Path(output_root).expanduser().resolve()
    if not root.is_absolute():
        raise BlueprintError("candidate review output root must be absolute")
    root.mkdir(parents=True, exist_ok=True)
    media_root, bindings = _live_media_bindings(review_plan, context["inventory"])
    video_tracks = [row for row in context["duplicate"]["tracks"] if row["track_type"] == "video"]
    track_index = len(video_tracks) + 1
    placements = _placements(
        review_plan,
        bindings,
        timeline_fps=context["timeline_fps"],
        record_start=max(context["duplicate_current"]["end_frame"], context["duplicate_current"]["start_frame"]),
        track_index=track_index,
    )
    clip_infos = [
        {
            "media_pool_item_id": row["media_pool_item_id"],
            "start_frame": row["source_start_frame"],
            "end_frame": row["source_end_frame"],
            "record_frame": row["record_start_frame"],
            "track_index": track_index,
            "media_type": 1,
            "record_frame_mode": "absolute",
        }
        for row in placements
    ]
    duplicate = context["duplicate"]
    original = context["original"]
    duplicate_identity = {"action": "get_current", "timeline_id": duplicate["timeline_id"], "timeline_name": duplicate["timeline_name"]}
    original_identity = {"action": "get_current", "timeline_id": original["timeline_id"], "timeline_name": original["timeline_name"]}
    steps = [
        {"sequence": 1, "tool": "timeline", "action": "set_current", "target_timeline_id": duplicate["timeline_id"], "params": {"index": duplicate["timeline_index"]}, "readback_required": True},
        {"sequence": 2, "tool": "timeline", "action": "get_current", "target_timeline_id": duplicate["timeline_id"], "params": {}, "expected_readback": duplicate_identity, "readback_required": True},
        {"sequence": 3, "tool": "timeline", "action": "add_track", "target_timeline_id": duplicate["timeline_id"], "params": {"track_type": "video", "options": {"index": track_index}}, "readback_required": True},
        {"sequence": 4, "tool": "timeline", "action": "get_track_count", "target_timeline_id": duplicate["timeline_id"], "params": {"track_type": "video"}, "expected_readback": {"action": "get_track_count", "track_type": "video", "count": track_index}, "readback_required": True},
        {"sequence": 5, "tool": "timeline", "action": "get_current", "target_timeline_id": duplicate["timeline_id"], "params": {}, "expected_readback": duplicate_identity, "readback_required": True},
        {"sequence": 6, "tool": "media_pool", "action": "append_to_timeline", "target_timeline_id": duplicate["timeline_id"], "params": {"clip_infos": clip_infos}, "readback_required": True},
        {"sequence": 7, "tool": "timeline", "action": "probe_timeline_structure", "target_timeline_id": duplicate["timeline_id"], "params": copy.deepcopy(STRUCTURE_PARAMS), "readback_required": True},
        {"sequence": 8, "tool": "timeline", "action": "set_current", "target_timeline_id": original["timeline_id"], "params": {"index": original["timeline_index"]}, "readback_required": True},
        {"sequence": 9, "tool": "timeline", "action": "get_current", "target_timeline_id": original["timeline_id"], "params": {}, "expected_readback": original_identity, "readback_required": True},
        {"sequence": 10, "tool": "timeline", "action": "probe_timeline_structure", "target_timeline_id": original["timeline_id"], "params": copy.deepcopy(STRUCTURE_PARAMS), "readback_required": True},
        {"sequence": 11, "tool": "timeline", "action": "set_current", "target_timeline_id": duplicate["timeline_id"], "params": {"index": duplicate["timeline_index"]}, "readback_required": True},
        {"sequence": 12, "tool": "timeline", "action": "get_current", "target_timeline_id": duplicate["timeline_id"], "params": {}, "expected_readback": duplicate_identity, "readback_required": True},
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": ASSEMBLY_KIND,
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": "production",
        "project": context["handoff"]["project"],
        "original_timeline": original,
        "duplicate_timeline": duplicate,
        "duplicate_handshake": context["handshake"],
        "timeline_fps": context["timeline_fps"],
        "drop_frame": context["drop_frame"],
        "media_root": media_root,
        "review_plan": review_plan,
        "track_index": track_index,
        "placements": placements,
        "output_root": str(root),
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def _snapshot_with_review_items(before: dict[str, Any], placements: list[dict[str, Any]], item_ids: list[str], track_index: int):
    tracks = copy.deepcopy(before["tracks"])
    tracks.append({
        "track_type": "video",
        "track_index": track_index,
        "items": [
            {
                "timeline_item_id": item_id,
                "media_pool_item_id": placement["media_pool_item_id"],
                "record_start_frame": placement["record_start_frame"],
                "record_end_frame": placement["record_end_frame"],
            }
            for placement, item_id in zip(placements, item_ids)
        ],
    })
    return build_timeline_snapshot(
        before["timeline_id"],
        before["timeline_name"],
        timeline_index=before["timeline_index"],
        timeline_start_frame=before["timeline_start_frame"],
        tracks=tracks,
    )


def _sample_frames(placement: dict[str, Any]) -> list[dict[str, Any]]:
    record_duration = placement["record_end_frame"] - placement["record_start_frame"]
    source_duration = placement["source_end_frame"] - placement["source_start_frame"]
    offsets = sorted(set(min(record_duration - 1, max(0, _round_half_up(Fraction(record_duration) * fraction))) for fraction in (Fraction(1, 4), Fraction(1, 2), Fraction(3, 4))))
    source_rate = _fraction(placement["source_fps"], "candidate source FPS", positive=True)
    frames = []
    for index, offset in enumerate(offsets, 1):
        source_offset = _round_half_up(Fraction(offset * source_duration, record_duration))
        expected_source = placement["source_start_frame"] + source_offset
        frames.append({
            "index": index,
            "record_frame": placement["record_start_frame"] + offset,
            "expected_source_frame": expected_source,
            "source_time_seconds": float(Fraction(expected_source, 1) / source_rate),
        })
    return frames


def build_candidate_review_capture_handoff(handoff: dict[str, Any], assembly_execution: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(handoff, dict) or handoff.get("kind") != ASSEMBLY_KIND:
        raise BlueprintError("candidate capture requires the canonical assembly handoff")
    results = _validated_live_step_results(assembly_execution, handoff)
    for index in (0, 2, 7, 10):
        result = _business_result(
            results[index]["result"], {"success"}, "candidate review assembly mutation"
        )
        if result["success"] is not True:
            raise BlueprintError("candidate review assembly mutation did not return exact success")
    for index, expected in ((1, handoff["duplicate_timeline"]), (4, handoff["duplicate_timeline"]), (8, handoff["original_timeline"]), (11, handoff["duplicate_timeline"])):
        current = _timeline_current(results[index]["result"])
        if current["id"] != expected["timeline_id"] or current["name"] != expected["timeline_name"]:
            raise BlueprintError("candidate review current timeline readback changed")
    if results[3]["result"] != {"count": handoff["track_index"]}:
        raise BlueprintError("candidate review track-count readback changed")
    timeline_list = handoff["duplicate_handshake"]["timeline_list_readback"]
    duplicate_after = _timeline_snapshot_from_live_readback(timeline_list, results[1]["result"], results[6]["result"])
    original_after = _timeline_snapshot_from_live_readback(timeline_list, results[8]["result"], results[9]["result"])
    if original_after != handoff["original_timeline"]:
        raise BlueprintError("original timeline changed during candidate review assembly")
    track = next((row for row in duplicate_after["tracks"] if row["track_type"] == "video" and row["track_index"] == handoff["track_index"]), None)
    if track is None or len(track["items"]) != len(handoff["placements"]):
        raise BlueprintError("candidate review track does not contain every planned item")
    item_ids = [row["timeline_item_id"] for row in track["items"]]
    expected_after = _snapshot_with_review_items(handoff["duplicate_timeline"], handoff["placements"], item_ids, handoff["track_index"])
    if duplicate_after != expected_after:
        raise BlueprintError("candidate review duplicate structure differs from the exact assembly plan")
    actual_items = [{"timeline_item_id": item_id} for item_id in item_ids]
    append_result = dict(results[5]["result"])
    versioning = append_result.pop("_versioning", None)
    if versioning is not None and not isinstance(versioning, dict):
        raise BlueprintError("candidate review append versioning evidence is invalid")
    _validate_append_response(append_result, actual_items, handoff["duplicate_timeline"])

    by_id = {row["candidate_id"]: (row, item_ids[index]) for index, row in enumerate(handoff["placements"])}
    batches = []
    for batch in handoff["review_plan"]["batches"]:
        output_directory = Path(handoff["output_root"]) / batch["batch_id"] / "raw"
        output_directory.mkdir(parents=True, exist_ok=True)
        candidates = []
        for target in batch["targets"]:
            placement, item_id = by_id[target["candidate_id"]]
            candidates.append({
                "candidate_id": target["candidate_id"],
                "timeline_item_id": item_id,
                "track_index": handoff["track_index"],
                "item_index": item_ids.index(item_id),
                "media_pool_item_id": placement["media_pool_item_id"],
                "record_start_frame": placement["record_start_frame"],
                "record_end_frame": placement["record_end_frame"],
                "source_start_frame": placement["source_start_frame"],
                "source_end_frame": placement["source_end_frame"],
                "frames": _sample_frames(placement),
            })
        batches.append({
            "batch_id": batch["batch_id"],
            "tool": "timeline",
            "action": "candidate_review_capture",
            "target_timeline_id": handoff["duplicate_timeline"]["timeline_id"],
            "params": {
                "timeline_id": handoff["duplicate_timeline"]["timeline_id"],
                "output_directory": str(output_directory),
                "candidates": candidates,
            },
            "readback_required": True,
            "requires_explicit_human_confirmation": True,
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": CAPTURE_KIND,
        "run_id": handoff["run_id"],
        "manifest_sha256": handoff["manifest_sha256"],
        "review_workspace": {
            "project_id": handoff["project"]["project_id"],
            "project_name": handoff["project"]["project_name"],
            "original_timeline_id": handoff["original_timeline"]["timeline_id"],
            "original_timeline_name": handoff["original_timeline"]["timeline_name"],
            "duplicate_timeline_id": handoff["duplicate_timeline"]["timeline_id"],
            "duplicate_timeline_name": handoff["duplicate_timeline"]["timeline_name"],
        },
        "review_plan": handoff["review_plan"],
        "batch_count": len(batches),
        "batches": batches,
        "approval_policy": handoff["approval_policy"],
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def _batch_execution(execution: Any, handoff: dict[str, Any], label: str) -> list[dict[str, Any]]:
    if not isinstance(execution, dict) or set(execution) != {"schema_version", "handoff", "batch_results"}:
        raise BlueprintError(f"{label} execution shape is not closed")
    if execution.get("schema_version") != SCHEMA_VERSION or execution.get("handoff") != handoff:
        raise BlueprintError(f"{label} execution is not bound to the canonical handoff")
    rows = execution.get("batch_results")
    if not isinstance(rows, list) or len(rows) != len(handoff["batches"]):
        raise BlueprintError(f"{label} execution does not cover every batch")
    for expected, row in zip(handoff["batches"], rows):
        if not isinstance(row, dict) or set(row) != {"batch_id", "tool", "action", "result"}:
            raise BlueprintError(f"{label} batch result shape is invalid")
        if row["batch_id"] != expected["batch_id"] or row["tool"] != expected["tool"] or row["action"] != expected["action"] or not isinstance(row["result"], dict):
            raise BlueprintError(f"{label} batch result identity changed")
    return rows


def build_candidate_review_capture_bundle(handoff: dict[str, Any], capture_execution: dict[str, Any]) -> dict[str, Any]:
    if handoff.get("kind") != CAPTURE_KIND:
        raise BlueprintError("candidate capture bundle requires a capture handoff")
    execution_rows = _batch_execution(capture_execution, handoff, "candidate capture")
    batches = []
    for batch, executed in zip(handoff["batches"], execution_rows):
        result = executed["result"]
        if set(result) != {"success", "kind", "timeline_id", "timeline_name", "candidate_count", "candidates"}:
            raise BlueprintError("candidate capture MCP result shape is invalid")
        if result["success"] is not True or result["kind"] != "candidate_review_capture_receipt" or result["timeline_id"] != handoff["review_workspace"]["duplicate_timeline_id"] or result["timeline_name"] != handoff["review_workspace"]["duplicate_timeline_name"]:
            raise BlueprintError("candidate capture MCP result is not bound to the review duplicate")
        requests = batch["params"]["candidates"]
        output_directory = Path(batch["params"]["output_directory"]).resolve()
        if result["candidate_count"] != len(requests) or len(result["candidates"]) != len(requests):
            raise BlueprintError("candidate capture MCP result coverage is incomplete")
        candidates = []
        planned_batch = next(row for row in handoff["review_plan"]["batches"] if row["batch_id"] == batch["batch_id"])
        for request, target, actual in zip(requests, planned_batch["targets"], result["candidates"]):
            expected_keys = {
                "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                "record_start_frame", "record_end_frame", "source_start_frame", "source_end_frame",
                "transform_before", "crop_before", "frames",
            }
            if not isinstance(actual, dict) or set(actual) != expected_keys:
                raise BlueprintError("candidate capture item shape is invalid")
            for key in (
                "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                "record_start_frame", "record_end_frame", "source_start_frame", "source_end_frame",
            ):
                if actual[key] != request[key]:
                    raise BlueprintError(f"candidate capture readback mismatch at {key}")
            if not isinstance(actual["transform_before"], dict) or not isinstance(actual["crop_before"], dict):
                raise BlueprintError("candidate capture lacks geometry readback")
            if len(actual["frames"]) != len(request["frames"]):
                raise BlueprintError("candidate capture frame coverage is incomplete")
            frames = []
            for expected_frame, frame in zip(request["frames"], actual["frames"]):
                if not isinstance(frame, dict) or set(frame) != {
                    "index", "record_frame", "expected_source_frame", "time_seconds", "timecode", "absolute_path", "bytes_sha256"
                }:
                    raise BlueprintError("candidate capture frame shape is invalid")
                for left, right in (("index", "index"), ("record_frame", "record_frame"), ("expected_source_frame", "expected_source_frame"), ("time_seconds", "source_time_seconds")):
                    if frame[left] != expected_frame[right]:
                        raise BlueprintError("candidate capture frame identity changed")
                path = Path(frame["absolute_path"])
                if not path.is_absolute() or path.is_symlink() or path.parent.resolve() != output_directory or not path.is_file() or sha256_file(path) != frame["bytes_sha256"]:
                    raise BlueprintError("candidate capture frame bytes are unavailable or changed")
                frames.append(dict(frame))
            candidates.append({
                **{key: actual[key] for key in expected_keys if key not in {"frames"}},
                "slot_id": target["slot_id"],
                "frames": frames,
            })
        batches.append({"batch_id": batch["batch_id"], "candidates": candidates})
    value = {
        "schema_version": SCHEMA_VERSION,
        "kind": "candidate_review_capture_bundle",
        "status": "captured_frames_verified",
        "run_id": handoff["run_id"],
        "manifest_sha256": handoff["manifest_sha256"],
        "review_workspace": handoff["review_workspace"],
        "batches": batches,
    }
    validate_candidate_capture_bundle(value, handoff["review_plan"])
    return value


def _repair_plan_shape(plan: Any, capture_bundle: dict[str, Any]) -> dict[str, Any]:
    required = {
        "schema_version", "kind", "status", "run_id", "manifest_sha256", "duplicate_timeline_id",
        "batch_count", "batches", "decisions", "conflicts",
    }
    if not isinstance(plan, dict) or set(plan) != required or plan.get("schema_version") != SCHEMA_VERSION or plan.get("kind") != "candidate_review_repair_plan" or plan.get("status") != "ready_for_controlled_execution":
        raise BlueprintError("candidate repair plan shape is invalid")
    if plan["run_id"] != capture_bundle["run_id"] or plan["manifest_sha256"] != capture_bundle["manifest_sha256"] or plan["duplicate_timeline_id"] != capture_bundle["review_workspace"]["duplicate_timeline_id"]:
        raise BlueprintError("candidate repair plan binding is stale")
    if plan["batch_count"] != len(plan["batches"]) or [row["batch_id"] for row in plan["batches"]] != [row["batch_id"] for row in capture_bundle["batches"]]:
        raise BlueprintError("candidate repair plan batch coverage changed")
    captured_rows = [row for batch in capture_bundle["batches"] for row in batch["candidates"]]
    captured_by_id = {row["candidate_id"]: row for row in captured_rows}
    request_rows: list[dict[str, Any]] = []
    request_keys = {
        "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
        "record_start_frame", "record_end_frame", "source_start_frame", "source_end_frame", "frames",
        "repair_status", "transform_before", "crop_before", "transform_updates", "crop_updates",
        "marker_id", "rationale",
    }
    for planned_batch, captured_batch in zip(plan["batches"], capture_bundle["batches"]):
        if not isinstance(planned_batch, dict) or set(planned_batch) != {
            "batch_id", "tool", "action", "params", "readback_required", "requires_explicit_human_confirmation"
        }:
            raise BlueprintError("candidate repair batch shape is invalid")
        if planned_batch["batch_id"] != captured_batch["batch_id"] or planned_batch["tool"] != "timeline" or planned_batch["action"] != "candidate_review_apply_repairs" or planned_batch["readback_required"] is not True or planned_batch["requires_explicit_human_confirmation"] is not True:
            raise BlueprintError("candidate repair batch identity or policy changed")
        params = planned_batch["params"]
        if not isinstance(params, dict) or set(params) != {"timeline_id", "output_directory", "candidates"} or params["timeline_id"] != plan["duplicate_timeline_id"]:
            raise BlueprintError("candidate repair batch params are invalid")
        output_directory = Path(params["output_directory"])
        if not output_directory.is_absolute() or not output_directory.is_dir():
            raise BlueprintError("candidate repair output directory is unavailable")
        candidates = params["candidates"]
        captured_candidates = captured_batch["candidates"]
        if not isinstance(candidates, list) or len(candidates) != len(captured_candidates):
            raise BlueprintError("candidate repair request coverage is incomplete")
        for request, captured in zip(candidates, captured_candidates):
            if not isinstance(request, dict) or set(request) != request_keys or request["candidate_id"] != captured["candidate_id"]:
                raise BlueprintError("candidate repair request identity or shape changed")
            for key in (
                "timeline_item_id", "track_index", "item_index", "media_pool_item_id", "record_start_frame",
                "record_end_frame", "source_start_frame", "source_end_frame", "transform_before", "crop_before",
            ):
                if request[key] != captured[key]:
                    raise BlueprintError(f"candidate repair request differs from capture at {key}")
            expected_frames = [
                {
                    "index": frame["index"],
                    "record_frame": frame["record_frame"],
                    "expected_source_frame": frame["expected_source_frame"],
                    "source_time_seconds": frame["time_seconds"],
                }
                for frame in captured["frames"]
            ]
            if request["frames"] != expected_frames:
                raise BlueprintError("candidate repair frame binding changed")
            status = request["repair_status"]
            transform_updates = request["transform_updates"]
            crop_updates = request["crop_updates"]
            if status not in {"checked_no_change", "repaired", "unresolved_rejected"} or not isinstance(transform_updates, dict) or not isinstance(crop_updates, dict):
                raise BlueprintError("candidate repair decision is invalid")
            if set(transform_updates) - {"RotationAngle", "FlipX", "FlipY"} or crop_updates:
                raise BlueprintError("candidate repair plan contains an unapproved fit or transform update")
            if (status == "repaired") != bool(transform_updates):
                raise BlueprintError("candidate repair status does not match its updates")
            before = request["transform_before"]
            for key, value in transform_updates.items():
                if key == "RotationAngle":
                    prior = before.get(key)
                    if isinstance(prior, bool) or not isinstance(prior, (int, float)) or isinstance(value, bool) or not isinstance(value, (int, float)) or value - prior not in {90, -90, 180}:
                        raise BlueprintError("candidate rotation update is not a reviewed right-angle correction")
                elif not isinstance(value, bool) or value == bool(before.get(key)):
                    raise BlueprintError("candidate mirror update is not an explicit toggle")
            if request["marker_id"] != f"montage-picture-repair:{request['candidate_id']}" or not isinstance(request["rationale"], str) or not request["rationale"].strip():
                raise BlueprintError("candidate repair marker or rationale is invalid")
            request_rows.append(request)
    if [row["candidate_id"] for row in request_rows] != [row["candidate_id"] for row in captured_rows]:
        raise BlueprintError("candidate repair request order changed")
    decisions = plan["decisions"]
    if not isinstance(decisions, list) or len(decisions) != len(request_rows):
        raise BlueprintError("candidate repair decisions are incomplete")
    for decision, request in zip(decisions, request_rows):
        expected = {
            "candidate_id": request["candidate_id"],
            "status": request["repair_status"],
            "transform_updates": request["transform_updates"],
            "crop_updates": request["crop_updates"],
            "rationale": request["rationale"],
        }
        if decision != expected:
            raise BlueprintError("candidate repair decision summary changed")
    if not isinstance(plan["conflicts"], list):
        raise BlueprintError("candidate repair conflicts must be a list")
    for conflict in plan["conflicts"]:
        if not isinstance(conflict, dict) or set(conflict) != {"candidate_id", "kind", "field", "generator", "reviewer"} or conflict["kind"] != "hard" or conflict["candidate_id"] not in captured_by_id:
            raise BlueprintError("candidate repair conflict row is invalid")
        decision = next(row for row in decisions if row["candidate_id"] == conflict["candidate_id"])
        if decision["status"] != "unresolved_rejected":
            raise BlueprintError("candidate with a hard geometry conflict was not rejected")
    return plan


def build_candidate_review_repair_handoff(
    *,
    review_plan: dict[str, Any],
    capture_bundle: dict[str, Any],
    repair_plan: dict[str, Any],
) -> dict[str, Any]:
    validate_candidate_capture_bundle(capture_bundle, review_plan)
    plan = _repair_plan_shape(repair_plan, capture_bundle)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": REPAIR_KIND,
        "run_id": plan["run_id"],
        "manifest_sha256": plan["manifest_sha256"],
        "review_workspace": capture_bundle["review_workspace"],
        "batch_count": plan["batch_count"],
        "batches": plan["batches"],
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def build_candidate_review_workspace_receipt(
    *,
    review_plan: dict[str, Any],
    capture_bundle: dict[str, Any],
    repair_plan: dict[str, Any],
    repair_execution: dict[str, Any],
) -> dict[str, Any]:
    repair_handoff = build_candidate_review_repair_handoff(
        review_plan=review_plan,
        capture_bundle=capture_bundle,
        repair_plan=repair_plan,
    )
    rows = _batch_execution(repair_execution, repair_handoff, "candidate repair")
    capture_by_id = {row["candidate_id"]: row for batch in capture_bundle["batches"] for row in batch["candidates"]}
    target_by_id = {row["candidate_id"]: row for batch in review_plan["batches"] for row in batch["targets"]}
    batches = []
    for planned_batch, executed in zip(repair_plan["batches"], rows):
        result = executed["result"]
        result = _business_result(
            result,
            {"success", "kind", "status", "timeline_id", "timeline_name", "candidate_count", "candidates"},
            "candidate repair",
        )
        if result["success"] is not True or result["kind"] != "candidate_review_repair_receipt" or result["status"] != "repaired_frames_verified" or result["timeline_id"] != repair_plan["duplicate_timeline_id"] or result["timeline_name"] != capture_bundle["review_workspace"]["duplicate_timeline_name"]:
            raise BlueprintError("candidate repair MCP result is not verified")
        requests = planned_batch["params"]["candidates"]
        output_directory = Path(planned_batch["params"]["output_directory"]).resolve()
        if result["candidate_count"] != len(requests) or len(result["candidates"]) != len(requests):
            raise BlueprintError("candidate repair MCP coverage is incomplete")
        candidates = []
        for request, actual in zip(requests, result["candidates"]):
            expected_keys = {
                "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                "source_start_frame", "source_end_frame", "picture_repair", "frames",
            }
            if not isinstance(actual, dict) or set(actual) != expected_keys:
                raise BlueprintError("candidate repair item shape is invalid")
            for key in ("candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id", "source_start_frame", "source_end_frame"):
                if actual[key] != request[key]:
                    raise BlueprintError(f"candidate repair readback mismatch at {key}")
            repair = actual["picture_repair"]
            if not isinstance(repair, dict) or set(repair) != {
                "status", "duplicate_timeline_id", "timeline_item_id", "marker_id", "transform_before",
                "crop_before", "transform_after", "crop_after", "verification_status", "receipt_sha256",
            }:
                raise BlueprintError("candidate repair picture receipt shape is invalid")
            if repair.get("status") != request["repair_status"] or repair.get("duplicate_timeline_id") != repair_plan["duplicate_timeline_id"] or repair.get("timeline_item_id") != request["timeline_item_id"] or repair.get("marker_id") != request["marker_id"] or repair.get("transform_before") != request["transform_before"] or repair.get("crop_before") != request["crop_before"] or repair.get("verification_status") != "verified":
                raise BlueprintError("candidate repair receipt does not project the approved repair request")
            expected_transform_after = {**request["transform_before"], **request["transform_updates"]}
            expected_crop_after = {**request["crop_before"], **request["crop_updates"]}
            if repair["transform_after"] != expected_transform_after or repair["crop_after"] != expected_crop_after:
                raise BlueprintError("candidate repair geometry readback contains an unplanned change")
            unsigned = {key: value for key, value in repair.items() if key != "receipt_sha256"}
            if repair.get("receipt_sha256") != canonical_sha256(unsigned):
                raise BlueprintError("candidate repair receipt SHA mismatch")
            if len(actual["frames"]) != len(request["frames"]):
                raise BlueprintError("candidate repaired frame coverage is incomplete")
            frames = []
            for expected_frame, frame in zip(request["frames"], actual["frames"]):
                if not isinstance(frame, dict) or set(frame) != {
                    "index", "record_frame", "expected_source_frame", "time_seconds", "timecode", "absolute_path", "bytes_sha256"
                }:
                    raise BlueprintError("candidate repaired frame shape is invalid")
                if frame["index"] != expected_frame["index"] or frame["record_frame"] != expected_frame["record_frame"] or frame["expected_source_frame"] != expected_frame["expected_source_frame"] or frame["time_seconds"] != expected_frame["source_time_seconds"]:
                    raise BlueprintError("candidate repaired frame identity changed")
                path = Path(frame["absolute_path"])
                if not path.is_absolute() or path.is_symlink() or path.parent.resolve() != output_directory or not path.is_file() or sha256_file(path) != frame["bytes_sha256"]:
                    raise BlueprintError("candidate repaired frame bytes changed")
                frames.append({
                    "index": frame["index"],
                    "time_seconds": frame["time_seconds"],
                    "absolute_path": frame["absolute_path"],
                    "bytes_sha256": frame["bytes_sha256"],
                })
            captured = capture_by_id[request["candidate_id"]]
            target = target_by_id[request["candidate_id"]]
            candidates.append({
                "candidate_id": request["candidate_id"],
                "slot_id": target["slot_id"],
                "timeline_item_id": request["timeline_item_id"],
                "track_index": request["track_index"],
                "item_index": request["item_index"],
                "media_pool_item_id": request["media_pool_item_id"],
                "source_start_seconds": target["source_start_seconds"],
                "source_end_seconds": target["source_end_seconds"],
                "picture_repair": repair,
                "frames": frames,
            })
            if captured["timeline_item_id"] != request["timeline_item_id"]:
                raise BlueprintError("candidate repair target differs from the raw capture target")
        batches.append({"batch_id": planned_batch["batch_id"], "candidates": candidates})
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "kind": "candidate_review_workspace_receipt",
        "status": "repaired_frames_verified",
        "run_id": capture_bundle["run_id"],
        "manifest_sha256": capture_bundle["manifest_sha256"],
        "review_workspace": capture_bundle["review_workspace"],
        "batches": batches,
    }
    validate_candidate_review_workspace_receipt(receipt, review_plan)
    return receipt


__all__ = [
    "ASSEMBLY_KIND",
    "BOOTSTRAP_KIND",
    "CAPTURE_KIND",
    "DUPLICATE_KIND",
    "REPAIR_KIND",
    "build_candidate_review_assembly_handoff",
    "build_candidate_review_bootstrap_handoff",
    "build_candidate_review_capture_bundle",
    "build_candidate_review_capture_handoff",
    "build_candidate_review_duplicate_handoff",
    "build_candidate_review_repair_handoff",
    "build_candidate_review_workspace_receipt",
]
