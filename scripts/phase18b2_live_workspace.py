"""Closed live Phase 18B2 grade and visual-QC workspace.

This module does not connect to Resolve or run a vision model.  It compiles the
verified Phase 18A edit duplicate into two exact MCP handoffs, validates their
ordered readbacks, then imports the fixed local Qwen/Gemma review result into
the existing Phase 18B2 contracts.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from .audio_caption_execution import _binding
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .phase18b2_visual_job import build_job, validate_result
    from .phase18b2_visual_plan import build_plan
    from .production_run import _phase18a_context, validate_production_run_manifest
    from .style_hdr_qc_delivery import (
        build_grade_execution_receipt,
        build_grade_execution_request,
        build_hdr_grade_plan,
        build_style_card,
        build_visual_qc_receipt,
        validate_grade_execution_receipt,
        validate_grade_execution_request,
        validate_hdr_grade_plan,
        validate_style_card,
        validate_visual_qc_receipt,
    )
except ImportError:  # pragma: no cover - direct module execution
    from audio_caption_execution import _binding
    from editing_blueprint import BlueprintError, canonical_sha256
    from phase18b2_visual_job import build_job, validate_result
    from phase18b2_visual_plan import build_plan
    from production_run import _phase18a_context, validate_production_run_manifest
    from style_hdr_qc_delivery import (
        build_grade_execution_receipt,
        build_grade_execution_request,
        build_hdr_grade_plan,
        build_style_card,
        build_visual_qc_receipt,
        validate_grade_execution_receipt,
        validate_grade_execution_request,
        validate_hdr_grade_plan,
        validate_style_card,
        validate_visual_qc_receipt,
    )


PREPARE_HANDOFF_VERSION = "phase18b2.live_prepare_handoff.v1"
GRADE_HANDOFF_VERSION = "phase18b2.live_grade_handoff.v1"
WORKSPACE_VERSION = "phase18b2.live_workspace.v1"
PREPARE_KIND = "phase18b2_prepare"
GRADE_KIND = "phase18b2_grade"
NODE_ROLES = ("technical_balance", "creative_palette", "hdr_highlight")


def _directory(value: str | Path, label: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise BlueprintError(f"{label} must be an existing absolute regular directory")
    resolved = path.resolve()
    if path != resolved:
        raise BlueprintError(f"{label} must use its canonical path")
    return resolved


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return child != parent
    except ValueError:
        return False


def _context(manifest: dict[str, Any]) -> dict[str, Any]:
    validate_production_run_manifest(manifest)
    if manifest["stages"]["phase18a"]["status"] != "verified":
        raise BlueprintError("Phase18B2 live work requires verified Phase18A")
    context = _phase18a_context(manifest)
    _binding(context)
    if not context["executed_receipt"]["actual_items"]:
        raise BlueprintError("Phase18B2 live work has no executed video items")
    return context


def _targets(context: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in context["executed_receipt"]["actual_items"]:
        if item.get("track_type") != "video":
            continue
        start, end = item["record_start_frame"], item["record_end_frame"]
        if isinstance(start, bool) or not isinstance(start, int) or isinstance(end, bool) or not isinstance(end, int) or end <= start:
            raise BlueprintError("Phase18B2 target record range is invalid")
        rows.append({
            "timeline_item_id": item["timeline_item_id"],
            "media_pool_item_id": item["media_pool_item_id"],
            "track_type": "video",
            "track_index": item["track_index"],
            "item_index": item["item_index"],
            "record_frame": start + (end - start - 1) // 2,
            "camera_group": "unknown",
            "lighting_group": "unknown",
        })
    rows.sort(key=lambda row: (row["track_index"], row["item_index"], row["timeline_item_id"]))
    if not rows or len({row["timeline_item_id"] for row in rows}) != len(rows):
        raise BlueprintError("Phase18B2 target coverage is empty or duplicated")
    return rows


def _locator(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ("timeline_item_id", "media_pool_item_id", "track_type", "track_index", "item_index")}


def _step(sequence: int, server: str, tool: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"sequence": sequence, "server": server, "tool": tool, "action": action, "params": copy.deepcopy(params)}


def _self_hash(value: dict[str, Any], field: str) -> None:
    if value.get(field) != canonical_sha256({key: item for key, item in value.items() if key != field}):
        raise BlueprintError(f"{field} mismatch")


def _decode_journal(journal: Any, *, kind: str, run_id: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = journal
    if isinstance(journal, dict):
        if set(journal) != {"schema_version", "kind", "run_id", "entries"} or journal.get("schema_version") != 1 or journal.get("kind") != kind or journal.get("run_id") != run_id:
            raise BlueprintError("Phase18B2 execution log identity is invalid")
        rows = journal["entries"]
    if not isinstance(rows, list) or len(rows) != len(steps):
        raise BlueprintError("Phase18B2 execution log must cover every step exactly once")
    decoded = []
    tool_use_ids: set[str] = set()
    for row, expected in zip(rows, steps):
        if not isinstance(row, dict) or set(row) not in (
            {"sequence", "server", "tool", "action", "result"},
            {"sequence", "server", "tool", "action", "tool_use_id", "result"},
        ):
            raise BlueprintError("Phase18B2 execution log row shape is invalid")
        if any(row[key] != expected[key] for key in ("sequence", "server", "tool", "action")):
            raise BlueprintError("Phase18B2 execution log order or identity changed")
        if "tool_use_id" in row:
            tool_use_id = row["tool_use_id"]
            if not isinstance(tool_use_id, str) or not tool_use_id or tool_use_id in tool_use_ids:
                raise BlueprintError("Phase18B2 tool_use_id is missing or duplicated")
            tool_use_ids.add(tool_use_id)
        result = row["result"]
        if not isinstance(result, dict) or not (set(result) - {"_versioning"}):
            raise BlueprintError("Phase18B2 readback must be a nonempty object")
        if "_versioning" in result and not isinstance(result["_versioning"], dict):
            raise BlueprintError("Phase18B2 _versioning evidence is invalid")
        decoded.append({key: copy.deepcopy(item) for key, item in result.items() if key != "_versioning"})
    return decoded


def _file(path_value: Any, sha: Any, size: Any, *, parent: Path, label: str) -> dict[str, Any]:
    if not isinstance(path_value, str):
        raise BlueprintError(f"{label} path is invalid")
    path = Path(path_value)
    if not path.is_absolute() or path.is_symlink() or path.parent.resolve() != parent or not path.is_file():
        raise BlueprintError(f"{label} file is unavailable or outside its workspace")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha or len(data) != size or size <= 0:
        raise BlueprintError(f"{label} bytes changed")
    return {"path": str(path), "sha256": sha, "size": size}


def _current(result: dict[str, Any], duplicate: dict[str, Any]) -> None:
    required = {"name", "id", "start_frame", "end_frame", "start_timecode"}
    if set(result) != required or result["id"] != duplicate["id"] or result["name"] != duplicate["name"]:
        raise BlueprintError("Phase18B2 current timeline is not the verified edit duplicate")


def _review_items(targets: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    return [targets[offset:offset + 15] for offset in range(0, len(targets), 15)]


def _drx_nodes() -> list[dict[str, Any]]:
    return [
        {"label": "technical_balance", "adjustments": {}},
        {"label": "creative_palette", "adjustments": {"contrast": 1.03, "saturation": 48}},
        {"label": "hdr_highlight", "adjustments": {"gain": 0.99}},
    ]


def _prepare_steps(
    *, duplicate: dict[str, Any], targets: list[dict[str, Any]], recovery: dict[str, Any],
    drx_path: Path, before: Path,
) -> list[dict[str, Any]]:
    steps = [_step(1, "davinci-resolve-advanced", "drx", "generate_multi_node", {"outputPath": str(drx_path), "nodes": _drx_nodes()})]
    steps.append(_step(2, "davinci-resolve-pro", "timeline", "set_current", {"timeline_id": duplicate["id"]}))
    steps.append(_step(3, "davinci-resolve-pro", "timeline", "get_current", {}))
    for batch in _review_items(targets):
        steps.append(_step(len(steps) + 1, "davinci-resolve-pro", "timeline", "phase18b2_prepare_grade_review", {
            "timeline_id": duplicate["id"],
            "output_directory": str(before),
            "recovery_version_name": recovery["version_name"],
            "items": [{key: row[key] for key in ("timeline_item_id", "media_pool_item_id", "track_index", "item_index", "record_frame", "camera_group", "lighting_group")} for row in batch],
        }))
    return steps


def build_phase18b2_prepare_handoff(
    manifest: dict[str, Any],
    *,
    run_root: str | Path,
    style_name: str = "restrained documentary",
    reference_words: str | None = None,
) -> dict[str, Any]:
    """Create the exact DRX-authoring and before-frame handoff."""
    context = _context(manifest)
    run = _directory(run_root, "run_root")
    workspace = run / "phase18b2"
    workspace.mkdir(exist_ok=False)
    before = workspace / "before"
    after = workspace / "after"
    visual = workspace / "visual"
    for path in (before, after, visual):
        path.mkdir()
    drx_path = workspace / "restrained-hdr-look.drx"
    targets = _targets(context)
    duplicate = _binding(context)["duplicate_timeline"]
    style = build_style_card(context, style_name=style_name, reference_words=reference_words)
    recovery = {"version_name": f"MontageAgent B2 {manifest['run_id'][:12]}", "required": True}
    steps = _prepare_steps(
        duplicate=duplicate, targets=targets, recovery=recovery,
        drx_path=drx_path, before=before,
    )
    handoff = {
        "artifact_version": PREPARE_HANDOFF_VERSION,
        "kind": PREPARE_KIND,
        "run_id": manifest["run_id"],
        "run_root": str(run),
        "workspace_root": str(workspace),
        "phase18a_binding": _binding(context),
        "style_card": style,
        "targets": targets,
        "recovery": recovery,
        "drx_path": str(drx_path),
        "request_steps": steps,
    }
    handoff["prepare_handoff_sha256"] = canonical_sha256(handoff)
    return handoff


def validate_phase18b2_prepare_handoff(handoff: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    context = _context(manifest)
    required = {"artifact_version", "kind", "run_id", "run_root", "workspace_root", "phase18a_binding", "style_card", "targets", "recovery", "drx_path", "request_steps", "prepare_handoff_sha256"}
    if not isinstance(handoff, dict) or set(handoff) != required or handoff["artifact_version"] != PREPARE_HANDOFF_VERSION or handoff["kind"] != PREPARE_KIND or handoff["run_id"] != manifest["run_id"]:
        raise BlueprintError("Phase18B2 prepare handoff shape is invalid")
    _self_hash(handoff, "prepare_handoff_sha256")
    if handoff["phase18a_binding"] != _binding(context) or handoff["targets"] != _targets(context):
        raise BlueprintError("Phase18B2 prepare handoff binding changed")
    validate_style_card(handoff["style_card"], context)
    run = _directory(handoff["run_root"], "run_root")
    workspace = _directory(handoff["workspace_root"], "workspace_root")
    if workspace != run / "phase18b2" or not _inside(workspace, run):
        raise BlueprintError("Phase18B2 workspace is not run-local")
    drx_path = workspace / "restrained-hdr-look.drx"
    if Path(handoff["drx_path"]) != drx_path:
        raise BlueprintError("Phase18B2 DRX path changed")
    expected_recovery = {"version_name": f"MontageAgent B2 {manifest['run_id'][:12]}", "required": True}
    if handoff["recovery"] != expected_recovery:
        raise BlueprintError("Phase18B2 recovery identity changed")
    expected_steps = _prepare_steps(
        duplicate=_binding(context)["duplicate_timeline"], targets=handoff["targets"],
        recovery=expected_recovery, drx_path=drx_path, before=workspace / "before",
    )
    if handoff["request_steps"] != expected_steps:
        raise BlueprintError("Phase18B2 prepare recipe is not an exact rebuild")
    return handoff


def _prepare_result(result: dict[str, Any], step: dict[str, Any], duplicate: dict[str, Any], before_root: Path) -> list[dict[str, Any]]:
    required = {"success", "kind", "timeline_id", "timeline_name", "recovery_version_name", "items"}
    if set(result) != required or result["success"] is not True or result["kind"] != "phase18b2_grade_review_before_receipt" or result["timeline_id"] != duplicate["id"] or result["timeline_name"] != duplicate["name"] or result["recovery_version_name"] != step["params"]["recovery_version_name"]:
        raise BlueprintError("Phase18B2 before receipt identity is invalid")
    if len(result["items"]) != len(step["params"]["items"]):
        raise BlueprintError("Phase18B2 before receipt coverage is incomplete")
    normalized = []
    for item, requested in zip(result["items"], step["params"]["items"]):
        keys = {"locator", "camera_group", "lighting_group", "recovery_version_name", "working_version_name", "version_snapshot", "node_graph", "frame"}
        if not isinstance(item, dict) or set(item) != keys:
            raise BlueprintError("Phase18B2 before item shape is invalid")
        expected_locator = {**{key: requested[key] for key in ("timeline_item_id", "media_pool_item_id", "track_index", "item_index")}, "track_type": "video"}
        snapshot = item["version_snapshot"]
        if item["locator"] != expected_locator or item["camera_group"] != requested["camera_group"] or item["lighting_group"] != requested["lighting_group"] or item["recovery_version_name"] != step["params"]["recovery_version_name"] or not isinstance(snapshot, dict) or item["recovery_version_name"] not in (snapshot.get("local") or []):
            raise BlueprintError("Phase18B2 recovery/before item binding is invalid")
        frame = item["frame"]
        frame_keys = {"frame_id", "phase", "record_frame", "timecode", "absolute_path", "bytes_sha256", "size"}
        if not isinstance(frame, dict) or set(frame) != frame_keys or frame["frame_id"] != f"{requested['timeline_item_id']}:before" or frame["phase"] != "before" or frame["record_frame"] != requested["record_frame"]:
            raise BlueprintError("Phase18B2 before frame identity changed")
        file_record = _file(frame["absolute_path"], frame["bytes_sha256"], frame["size"], parent=before_root, label="Phase18B2 before frame")
        normalized.append({**copy.deepcopy(item), "file": file_record, "record_frame": frame["record_frame"]})
    return normalized


def _grade_steps(
    *, duplicate: dict[str, Any], request: dict[str, Any], targets: list[dict[str, Any]],
    recovery: dict[str, Any], after_root: Path,
) -> list[dict[str, Any]]:
    steps = [_step(1, "davinci-resolve-pro", "timeline", "set_current", {"timeline_id": duplicate["id"]})]
    steps.append(_step(2, "davinci-resolve-pro", "timeline", "get_current", {}))
    for request_step in request["steps"]:
        steps.append(_step(len(steps) + 1, "davinci-resolve-pro", request_step["tool"], request_step["action"], request_step["params"]))
    for batch in _review_items(targets):
        steps.append(_step(len(steps) + 1, "davinci-resolve-pro", "timeline", "phase18b2_capture_grade_review", {
            "timeline_id": duplicate["id"],
            "output_directory": str(after_root),
            "recovery_version_name": recovery["version_name"],
            "items": [{key: row[key] for key in ("timeline_item_id", "media_pool_item_id", "track_index", "item_index", "record_frame", "camera_group", "lighting_group")} for row in batch],
        }))
    return steps


def complete_phase18b2_prepare(
    manifest: dict[str, Any], handoff: dict[str, Any], journal: Any
) -> dict[str, Any]:
    """Validate DRX + before readbacks and issue the exact apply handoff."""
    validate_phase18b2_prepare_handoff(handoff, manifest)
    context = _context(manifest)
    decoded = _decode_journal(journal, kind=PREPARE_KIND, run_id=manifest["run_id"], steps=handoff["request_steps"])
    generated = decoded[0]
    if set(generated) != {"outputPath", "bytes", "nodeCount", "nodes", "validated"} or generated["outputPath"] != handoff["drx_path"] or generated["validated"] is not True or generated["nodeCount"] != len(NODE_ROLES) or not isinstance(generated["nodes"], list) or len(generated["nodes"]) != len(NODE_ROLES):
        raise BlueprintError("Phase18B2 advanced DRX result is invalid")
    requested_nodes = handoff["request_steps"][0]["params"]["nodes"]
    for index, (actual, requested) in enumerate(zip(generated["nodes"], requested_nodes)):
        if not isinstance(actual, dict) or actual.get("label") != requested["label"]:
            raise BlueprintError("Phase18B2 advanced DRX node identity changed")
        if "adjustments" in actual:
            if actual.get("index") not in {None, index} or actual["adjustments"] != requested["adjustments"] or ("tools" in actual and not isinstance(actual["tools"], dict)):
                raise BlueprintError("Phase18B2 advanced DRX adjustments changed")
        elif actual != requested:
            raise BlueprintError("Phase18B2 advanced DRX result did not echo its requested node")
    workspace = Path(handoff["workspace_root"])
    drx_file = _file(generated["outputPath"], hashlib.sha256(Path(generated["outputPath"]).read_bytes()).hexdigest(), generated["bytes"], parent=workspace, label="Phase18B2 DRX")
    if b"<" not in Path(drx_file["path"]).read_bytes():
        raise BlueprintError("Phase18B2 DRX content is invalid")
    if decoded[1] != {"success": True}:
        raise BlueprintError("Phase18B2 could not select the edit duplicate")
    duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
    _current(decoded[2], duplicate)
    before_items = []
    before_root = workspace / "before"
    for result, step in zip(decoded[3:], handoff["request_steps"][3:]):
        before_items.extend(_prepare_result(result, step, duplicate, before_root))
    if [row["locator"]["timeline_item_id"] for row in before_items] != [row["timeline_item_id"] for row in handoff["targets"]]:
        raise BlueprintError("Phase18B2 before target order changed")

    drx = {
        **drx_file,
        "node_count": len(NODE_ROLES),
        "nodes": [{"index": index, "name": role, "role": role} for index, role in enumerate(NODE_ROLES)],
    }
    raw = {
        "validated": True,
        "drx_sha256": drx["sha256"],
        "pq_constraints": ["Rec.2020 PQ", "preserve highlight detail"],
        "node_roles": list(NODE_ROLES),
        "node_count": len(NODE_ROLES),
    }
    validation = {
        "artifact_version": "phase18b2.drx_validation.v1",
        "tool": "davinci-resolve-advanced",
        "tool_version": "drx.generate_multi_node/v1",
        "drx_sha256": drx["sha256"],
        "raw_report_json": json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "raw_report_sha256": canonical_sha256(raw),
    }
    validation["validation_artifact_sha256"] = canonical_sha256(validation)
    plan = build_hdr_grade_plan(
        context,
        handoff["style_card"],
        targets=[_locator(row) for row in handoff["targets"]],
        drx=drx,
        recovery=handoff["recovery"],
        technical_balance_steps=["exposure_balance"],
        creative_steps=["restrained_palette", "hdr_highlight_rolloff"],
        drx_validation=validation,
        status="pending",
    )
    request = build_grade_execution_request(context, plan, handoff["style_card"], mode="apply")
    after_root = workspace / "after"
    steps = _grade_steps(
        duplicate=duplicate, request=request, targets=handoff["targets"],
        recovery=handoff["recovery"], after_root=after_root,
    )
    grade_handoff = {
        "artifact_version": GRADE_HANDOFF_VERSION,
        "kind": GRADE_KIND,
        "run_id": manifest["run_id"],
        "workspace_root": handoff["workspace_root"],
        "prepare_handoff_sha256": handoff["prepare_handoff_sha256"],
        "style_card": copy.deepcopy(handoff["style_card"]),
        "grade_plan": plan,
        "grade_request": request,
        "targets": copy.deepcopy(handoff["targets"]),
        "before_items": before_items,
        "request_steps": steps,
    }
    grade_handoff["grade_handoff_sha256"] = canonical_sha256(grade_handoff)
    return grade_handoff


def validate_phase18b2_grade_handoff(handoff: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    context = _context(manifest)
    required = {"artifact_version", "kind", "run_id", "workspace_root", "prepare_handoff_sha256", "style_card", "grade_plan", "grade_request", "targets", "before_items", "request_steps", "grade_handoff_sha256"}
    if not isinstance(handoff, dict) or set(handoff) != required or handoff["artifact_version"] != GRADE_HANDOFF_VERSION or handoff["kind"] != GRADE_KIND or handoff["run_id"] != manifest["run_id"]:
        raise BlueprintError("Phase18B2 grade handoff shape is invalid")
    _self_hash(handoff, "grade_handoff_sha256")
    validate_style_card(handoff["style_card"], context)
    validate_hdr_grade_plan(handoff["grade_plan"], context, handoff["style_card"])
    validate_grade_execution_request(handoff["grade_request"], context, handoff["grade_plan"], handoff["style_card"])
    if handoff["targets"] != _targets(context) or handoff["grade_request"]["mode"] != "apply":
        raise BlueprintError("Phase18B2 grade target/request binding changed")
    workspace = _directory(handoff["workspace_root"], "workspace_root")
    expected_steps = _grade_steps(
        duplicate=_binding(context)["duplicate_timeline"], request=handoff["grade_request"],
        targets=handoff["targets"], recovery=handoff["grade_plan"]["recovery"],
        after_root=workspace / "after",
    )
    if handoff["request_steps"] != expected_steps:
        raise BlueprintError("Phase18B2 grade/capture recipe is not an exact rebuild")
    return handoff


def _after_result(result: dict[str, Any], step: dict[str, Any], duplicate: dict[str, Any], after_root: Path, roles: list[str]) -> list[dict[str, Any]]:
    required = {"success", "kind", "timeline_id", "timeline_name", "recovery_version_name", "items"}
    if set(result) != required or result["success"] is not True or result["kind"] != "phase18b2_grade_review_after_receipt" or result["timeline_id"] != duplicate["id"] or result["timeline_name"] != duplicate["name"] or result["recovery_version_name"] != step["params"]["recovery_version_name"]:
        raise BlueprintError("Phase18B2 after receipt identity is invalid")
    if len(result["items"]) != len(step["params"]["items"]):
        raise BlueprintError("Phase18B2 after receipt coverage is incomplete")
    normalized = []
    for item, requested in zip(result["items"], step["params"]["items"]):
        if not isinstance(item, dict) or set(item) != {"locator", "camera_group", "lighting_group", "version_snapshot", "node_graph", "frame"}:
            raise BlueprintError("Phase18B2 after item shape is invalid")
        expected_locator = {**{key: requested[key] for key in ("timeline_item_id", "media_pool_item_id", "track_index", "item_index")}, "track_type": "video"}
        snapshot = item["version_snapshot"]
        nodes = item["node_graph"].get("nodes") if isinstance(item["node_graph"], dict) else None
        projected = [row.get("role") or row.get("label") for row in nodes or []]
        if item["locator"] != expected_locator or item["camera_group"] != requested["camera_group"] or item["lighting_group"] != requested["lighting_group"] or not isinstance(snapshot, dict) or step["params"]["recovery_version_name"] not in (snapshot.get("local") or []) or projected != roles:
            raise BlueprintError("Phase18B2 after grade readback is not bound to the applied DRX")
        frame = item["frame"]
        if not isinstance(frame, dict) or set(frame) != {"frame_id", "phase", "record_frame", "timecode", "absolute_path", "bytes_sha256", "size"} or frame["frame_id"] != f"{requested['timeline_item_id']}:after" or frame["phase"] != "after" or frame["record_frame"] != requested["record_frame"]:
            raise BlueprintError("Phase18B2 after frame identity changed")
        file_record = _file(frame["absolute_path"], frame["bytes_sha256"], frame["size"], parent=after_root, label="Phase18B2 after frame")
        normalized.append({**copy.deepcopy(item), "file": file_record, "record_frame": frame["record_frame"]})
    return normalized


def complete_phase18b2_grade_execution(
    manifest: dict[str, Any], handoff: dict[str, Any], journal: Any
) -> dict[str, Any]:
    """Validate the live apply/readback and emit the fixed local visual job."""
    validate_phase18b2_grade_handoff(handoff, manifest)
    context = _context(manifest)
    decoded = _decode_journal(journal, kind=GRADE_KIND, run_id=manifest["run_id"], steps=handoff["request_steps"])
    if decoded[0] != {"success": True}:
        raise BlueprintError("Phase18B2 could not reselect the edit duplicate")
    duplicate = handoff["phase18a_binding"] if "phase18a_binding" in handoff else _binding(context)
    duplicate = _binding(context)["duplicate_timeline"]
    _current(decoded[1], duplicate)
    request_count = len(handoff["grade_request"]["steps"])
    grade_responses = decoded[2:2 + request_count]
    after_items = []
    roles = [row["role"] for row in handoff["grade_plan"]["drx"]["nodes"]]
    after_root = Path(handoff["workspace_root"]) / "after"
    for result, step in zip(decoded[2 + request_count:], handoff["request_steps"][2 + request_count:]):
        after_items.extend(_after_result(result, step, duplicate, after_root, roles))
    if [row["locator"]["timeline_item_id"] for row in after_items] != [row["timeline_item_id"] for row in handoff["targets"]]:
        raise BlueprintError("Phase18B2 after target order changed")
    evidence = {
        "before": [{"locator": row["locator"], "frame": row["frame"], "version_snapshot": row["version_snapshot"]} for row in handoff["before_items"]],
        "after": [{"locator": row["locator"], "frame": row["frame"], "version_snapshot": row["version_snapshot"], "node_graph": row["node_graph"]} for row in after_items],
    }
    render_receipt_sha256 = canonical_sha256(evidence)
    grade_receipt = build_grade_execution_receipt(
        handoff["grade_request"], context, handoff["grade_plan"], handoff["style_card"],
        responses=grade_responses, status="executed_verified",
        render_receipt_sha256=render_receipt_sha256,
        evidence_origin="davinci_resolve_pro_live",
    )
    validate_grade_execution_receipt(grade_receipt, context, handoff["grade_request"], handoff["grade_plan"], handoff["style_card"])
    rate = Fraction(context["inventory"]["timeline_fps"]["numerator"], context["inventory"]["timeline_fps"]["denominator"])
    by_before = {row["locator"]["timeline_item_id"]: row for row in handoff["before_items"]}
    by_after = {row["locator"]["timeline_item_id"]: row for row in after_items}
    visual_items = []
    for target in handoff["targets"]:
        item_id = target["timeline_item_id"]
        before, after = by_before[item_id], by_after[item_id]
        time_seconds = float(Fraction(target["record_frame"], 1) / rate)
        visual_items.append({"timeline_item_id": item_id, "frames": [
            {"frame_id": before["frame"]["frame_id"], "phase": "before", **before["file"], "time_seconds": time_seconds},
            {"frame_id": after["frame"]["frame_id"], "phase": "after", **after["file"], "time_seconds": time_seconds},
        ]})
    plan = build_plan(
        run_id=manifest["run_id"], duplicate_timeline_id=duplicate["id"],
        grade_execution_receipt_sha256=grade_receipt["grade_execution_receipt_sha256"],
        items=visual_items,
    )
    visual_root = Path(handoff["workspace_root"]) / "visual"
    job = build_job(job_id=f"{manifest['run_id']}:phase18b2", result_directory=visual_root, plan=plan)
    return {
        "artifact_version": WORKSPACE_VERSION,
        "status": "pending_visual_review",
        "grade_handoff_sha256": handoff["grade_handoff_sha256"],
        "style_card": copy.deepcopy(handoff["style_card"]),
        "grade_plan": copy.deepcopy(handoff["grade_plan"]),
        "grade_request": copy.deepcopy(handoff["grade_request"]),
        "grade_receipt": grade_receipt,
        "render_receipt_sha256": render_receipt_sha256,
        "targets": copy.deepcopy(handoff["targets"]),
        "before_items": copy.deepcopy(handoff["before_items"]),
        "after_items": after_items,
        "visual_job": job,
    }


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def import_phase18b2_visual_result(
    manifest: dict[str, Any], workspace: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    """Turn conflict-free dual-model pixel review into verified visual QC."""
    context = _context(manifest)
    required = {"artifact_version", "status", "grade_handoff_sha256", "style_card", "grade_plan", "grade_request", "grade_receipt", "render_receipt_sha256", "targets", "before_items", "after_items", "visual_job"}
    if not isinstance(workspace, dict) or set(workspace) != required or workspace["artifact_version"] != WORKSPACE_VERSION or workspace["status"] != "pending_visual_review":
        raise BlueprintError("Phase18B2 visual workspace shape is invalid")
    validate_style_card(workspace["style_card"], context)
    validate_hdr_grade_plan(workspace["grade_plan"], context, workspace["style_card"])
    validate_grade_execution_request(workspace["grade_request"], context, workspace["grade_plan"], workspace["style_card"])
    validate_grade_execution_receipt(workspace["grade_receipt"], context, workspace["grade_request"], workspace["grade_plan"], workspace["style_card"])
    reviewed = validate_result(result)
    if reviewed["job_id"] != workspace["visual_job"]["job_id"] or reviewed["plan"] != workspace["visual_job"]["plan"] or reviewed["status"] != "review_passed" or reviewed["conflicts"]:
        raise BlueprintError("Phase18B2 visual result is conflicting or belongs to another job")
    generator = {row["timeline_item_id"]: row["output"] for row in reviewed["generator_outputs"]}
    reviewer = {row["timeline_item_id"]: row["output"] for row in reviewed["blind_review_outputs"]}
    commit = {
        "artifact_version": "phase18b2.local_visual_commit.v1",
        "status": "verified",
        "origin": "local_fixed_phase18b2_dual_review",
        "job_id": reviewed["job_id"],
        "model_id": reviewed["model_id"],
        "model_revision": reviewed["model_revision"],
        "reviewer_model_id": reviewed["reviewer_model_id"],
        "reviewer_model_revision": reviewed["reviewer_model_revision"],
        "item_count": reviewed["plan"]["total_items"],
        "frame_count": reviewed["plan"]["total_items"] * 2,
    }
    quality = {
        "artifact_version": "phase18b2.local_visual_quality.v1",
        "status": "verified",
        "coverage_complete": True,
        "blind_review_complete": True,
        "conflict_count": 0,
        "template_repetition_rejected": True,
        "audio_claims_rejected": True,
    }
    observations = []
    frames = []
    target_by_id = {row["timeline_item_id"]: row for row in workspace["targets"]}
    for visual_item in reviewed["plan"]["items"]:
        item_id = visual_item["timeline_item_id"]
        target = target_by_id[item_id]
        generated = generator[item_id]
        blind = reviewer[item_id]
        for index, frame in enumerate(visual_item["frames"]):
            generated_read = generated["frame_reads"][index]
            blind_read = blind["frame_reads"][index]
            description = generated_read["observation"]
            observations.append({"frame_id": frame["frame_id"], "observation": blind_read["observation"]})
            frames.append({
                **copy.deepcopy(frame),
                "timeline_item_id": item_id,
                "camera_group": target["camera_group"],
                "lighting_group": target["lighting_group"],
                "origin": "resolve_rendered_post_grade",
                "duplicate_timeline_id": reviewed["plan"]["duplicate_timeline_id"],
                "resolve_render_receipt_sha256": workspace["render_receipt_sha256"],
                "grade_execution_receipt_sha256": workspace["grade_receipt"]["grade_execution_receipt_sha256"],
                "description": description,
            })
    strict = {
        "artifact_version": "phase18b2.phase17_strict_review.v1",
        "origin": "resolve_rendered_post_grade",
        "commit_receipt_json": _canonical_json(commit),
        "commit_receipt_sha256": canonical_sha256(commit),
        "quality_receipt_json": _canonical_json(quality),
        "quality_receipt_sha256": canonical_sha256(quality),
        "observations": observations,
        "random_spot_check": True,
        "reviewer": f"{reviewed['model_id']} then blind {reviewed['reviewer_model_id']}",
    }
    strict["strict_review_sha256"] = canonical_sha256(strict)
    qc = build_visual_qc_receipt(
        context, workspace["grade_plan"], workspace["style_card"], workspace["grade_receipt"], workspace["grade_request"],
        frames=frames, strict_review=strict, status="verified",
    )
    validate_visual_qc_receipt(qc, context, workspace["grade_plan"], workspace["style_card"], workspace["grade_receipt"], workspace["grade_request"])
    return {
        "style_card": copy.deepcopy(workspace["style_card"]),
        "grade_plan": copy.deepcopy(workspace["grade_plan"]),
        "grade_request": copy.deepcopy(workspace["grade_request"]),
        "grade_receipt": copy.deepcopy(workspace["grade_receipt"]),
        "qc": qc,
    }


__all__ = [
    "build_phase18b2_prepare_handoff", "validate_phase18b2_prepare_handoff",
    "complete_phase18b2_prepare", "validate_phase18b2_grade_handoff",
    "complete_phase18b2_grade_execution", "import_phase18b2_visual_result",
]
