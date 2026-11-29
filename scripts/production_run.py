"""Phase 19 thin production-run orchestration.

This module is deliberately a local adapter.  It compiles the three accepted
entry contracts with the existing compilers, stores complete canonical
artifacts in a closed manifest, and stops at the first evidence or approval
boundary.  It does not call Resolve, inspect a database, or invent a Phase 17
or Phase 18 result.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from .blueprint_match import build_candidate_set, validate_candidate_set, validate_coverage_report
    from .editing_blueprint import BlueprintError, canonical_sha256, route, route_sha256, validate_blueprint
    from .intent_compilers import compile_create, compile_discovered_direction, compile_reference_strict
    from .hybrid_compiler import compile_hybrid
    from .material_inventory import validate_material_inventory
    from .contract_schema import ContractSchemaError, validate_schema
    from .phase17_contracts import build_candidate_review_plan
    from .slot_map import compile_slot_map_from_reviews, validate_slot_map
    from .deterministic_edit_plan import build_deterministic_edit_plan, validate_deterministic_edit_plan
    from .resolve_execution import (
        build_bound_resolve_edit_plan,
        build_dry_run_execution_receipt,
        build_duplicate_handshake,
        build_duplicate_intent_request,
        build_phase17_execution_handoff,
        build_resolve_execution_request,
        build_resolve_media_inventory,
        build_timeline_snapshot,
        rational,
        validate_phase17_execution_handoff,
        validate_resolve_media_inventory,
    )
except ImportError:  # pragma: no cover
    from blueprint_match import build_candidate_set, validate_candidate_set, validate_coverage_report
    from editing_blueprint import BlueprintError, canonical_sha256, route, route_sha256, validate_blueprint
    from intent_compilers import compile_create, compile_discovered_direction, compile_reference_strict
    from hybrid_compiler import compile_hybrid
    from material_inventory import validate_material_inventory
    from contract_schema import ContractSchemaError, validate_schema
    from phase17_contracts import build_candidate_review_plan
    from slot_map import compile_slot_map_from_reviews, validate_slot_map
    from deterministic_edit_plan import build_deterministic_edit_plan, validate_deterministic_edit_plan
    from resolve_execution import (
        build_bound_resolve_edit_plan,
        build_dry_run_execution_receipt,
        build_duplicate_handshake,
        build_duplicate_intent_request,
        build_phase17_execution_handoff,
        build_resolve_execution_request,
        build_resolve_media_inventory,
        build_timeline_snapshot,
        rational,
        validate_phase17_execution_handoff,
        validate_resolve_media_inventory,
    )

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "contracts" / "production_run_manifest.schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
TRANSCRIPT_SCHEMA = json.loads((ROOT / "contracts" / "production_transcript.schema.json").read_text(encoding="utf-8")) if 'ROOT' in globals() else None
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MODES = {"remake", "discover", "create", "hybrid"}
PROFILES = {"story_montage", "talking_head", "clip_factory"}
STAGES = ("entry", "blueprint", "inventory", "coverage", "candidate_set", "transcript", "candidate_review", "slot_map", "edit_plan", "phase17_handoff", "phase18a", "audio_captions", "style_hdr_qc", "delivery")
TRUST_FIELDS = ("blueprint_sha256", "semantic_database_sha256", "material_inventory_sha256", "candidate_set_sha256", "slot_map_sha256", "deterministic_edit_plan_sha256", "phase17_execution_handoff_sha256", "resolve_media_inventory_sha256", "bound_resolve_edit_plan_sha256", "resolve_execution_request_sha256", "resolve_execution_receipt_sha256", "audio_evidence_manifest_sha256", "caption_plan_sha256", "audio_execution_request_sha256", "audio_execution_receipt_sha256", "style_card_sha256", "hdr_grade_plan_sha256", "grade_execution_request_sha256", "grade_execution_receipt_sha256", "visual_qc_receipt_sha256", "delivery_profile_sha256", "delivery_execution_request_sha256", "delivery_execution_receipt_sha256")
NULLABLE_TRUST = set(TRUST_FIELDS[3:])


def _sha(value: Any, label: str) -> None:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise BlueprintError(f"{label} must be a lowercase SHA-256")


def _schema_check(value: dict[str, Any]) -> None:
    try:
        validate_schema(value, SCHEMA)
    except ContractSchemaError as exc:
        raise BlueprintError(f"production run manifest schema: {exc}") from exc


def _transcript_schema_check(value: dict[str, Any]) -> None:
    try:
        validate_schema(value, TRANSCRIPT_SCHEMA)
    except ContractSchemaError as exc:
        raise BlueprintError(f"production transcript schema: {exc}") from exc


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _artifact_json(value: Any, label: str) -> tuple[str, str]:
    if not isinstance(value, dict):
        raise BlueprintError(f"{label} must be a JSON object")
    try:
        raw = _canonical(value)
    except (TypeError, ValueError) as exc:
        raise BlueprintError(f"{label} contains non-finite or non-JSON data") from exc
    return raw, canonical_sha256(value)


def _artifact(run_id: str, value: dict[str, Any], kind: str, source: str) -> dict[str, Any]:
    raw, digest = _artifact_json(value, kind)
    return {"run_id": run_id, "state": "attached", "artifact_kind": kind, "artifact_json": raw, "artifact_sha256": digest, "source": source, "reason": None}


def _pending(run_id: str, kind: str, reason: str) -> dict[str, Any]:
    if not reason:
        raise BlueprintError("pending artifact requires a reason")
    return {"run_id": run_id, "state": "pending", "artifact_kind": kind, "artifact_json": None, "artifact_sha256": None, "source": "system", "reason": reason}


def _parse_artifact(row: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    if not isinstance(row, dict) or row.get("run_id") != run_id:
        raise BlueprintError("artifact envelope belongs to another production run")
    if row["state"] != "attached":
        if row["artifact_json"] is not None or row["artifact_sha256"] is not None or not row.get("reason"):
            raise BlueprintError("pending/unavailable artifact envelope is inconsistent")
        return None
    if not isinstance(row["artifact_json"], str) or row["artifact_sha256"] is None:
        raise BlueprintError("attached artifact must include JSON and SHA")
    try:
        value = json.loads(row["artifact_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise BlueprintError("artifact_json is not JSON") from exc
    if not isinstance(value, dict) or row["artifact_json"] != _canonical(value) or row["artifact_sha256"] != canonical_sha256(value):
        raise BlueprintError("artifact JSON/SHA is not canonical")
    return value


def _stage(status: str, artifacts: list[dict[str, Any]] | None = None, gaps: list[dict[str, Any]] | None = None, evidence_context: str | None = None) -> dict[str, Any]:
    context = evidence_context or {"pending": "none", "proposed": "proposed", "verified": "production_readback", "dry_run": "dry_run", "blocked": "none", "failed": "pending_review"}[status]
    return {"status": status, "artifacts": artifacts or [], "gaps": gaps or [], "evidence_context": context}


def _gap(code: str, stage: str, message: str, severity: str = "blocking") -> dict[str, Any]:
    if severity not in {"blocking", "warning", "informational"}:
        raise BlueprintError("invalid gap severity")
    return {"code": code, "stage": stage, "severity": severity, "message": message}


def _unsigned(value: dict[str, Any], field: str) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != field}


def _run_directory_sha256(parent: Path, run_id: str) -> str:
    resolved = parent.resolve()
    return canonical_sha256({"parent": str(resolved), "run_id": run_id})


def _safe_directory(path: Path, label: str) -> None:
    if not path.is_absolute() or path.is_symlink() or not path.exists() or not path.is_dir():
        raise BlueprintError(f"{label} must be an existing regular directory")


def _validate_manifest_location(path: Path, *, manifest: dict[str, Any] | None = None, allow_missing: bool = False) -> None:
    if not path.is_absolute() or path.name != "manifest.json" or path.is_symlink() or (not allow_missing and not path.exists()) or (path.exists() and not path.is_file()):
        raise BlueprintError("manifest path must be an existing manifest.json regular file")
    if path.exists() and path.stat().st_nlink != 1:
        raise BlueprintError("manifest hardlink is forbidden")
    parent = path.parent
    _safe_directory(parent, "run directory")
    if parent.parent.is_symlink():
        raise BlueprintError("manifest run root is symlinked")
    run_id = manifest["run_id"] if manifest is not None else parent.name
    if parent.name != run_id:
        raise BlueprintError("manifest is in the wrong run directory")
    if manifest is not None and manifest.get("run_directory_sha256") != _run_directory_sha256(parent.parent, run_id):
        raise BlueprintError("manifest run-directory identity mismatch")


def _atomic_write_manifest(path: Path, manifest: dict[str, Any], *, allow_existing: bool) -> None:
    if path.name != "manifest.json" or path.is_symlink() or (path.exists() and not allow_existing):
        raise BlueprintError("unsafe manifest destination")
    parent = path.parent
    _safe_directory(parent, "run directory")
    if path.exists() and path.stat().st_nlink != 1:
        raise BlueprintError("manifest hardlink overwrite is forbidden")
    fd, temp_name = tempfile.mkstemp(prefix=".manifest.", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_canonical(manifest) + "\n")
            handle.flush(); os.fsync(handle.fileno())
        if path.exists() and path.is_symlink():
            raise BlueprintError("manifest target became a symlink")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _fail_clean_empty_target(target: Path) -> None:
    """Remove a just-created run directory only when it is still empty; never touch pre-existing directories or files."""
    try:
        if target.is_dir() and not target.is_symlink() and not any(target.iterdir()):
            target.rmdir()
    except OSError:
        pass


def _trust(blueprint: dict[str, Any], inventory: dict[str, Any], candidate_set: dict[str, Any] | None = None) -> dict[str, Any]:
    result = {key: None for key in TRUST_FIELDS}
    result["blueprint_sha256"] = canonical_sha256(blueprint)
    result["semantic_database_sha256"] = blueprint["provenance"]["index_binding"]["semantic_database_sha256"]
    result["material_inventory_sha256"] = inventory["material_inventory_sha256"]
    if candidate_set is not None:
        result["candidate_set_sha256"] = candidate_set["candidate_set_sha256"]
    return result


def _entry_compile(mode: str, profile: str, entry_artifact: dict[str, Any], inventory: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if mode == "create":
        if set(entry_artifact) != {"brief"}:
            raise BlueprintError("create entry must be {brief}")
        brief = copy.deepcopy(entry_artifact["brief"])
        if not isinstance(brief, dict) or brief.get("production_profile") != profile:
            raise BlueprintError("create brief profile mismatch")
        return compile_create(brief, inventory)
    if mode == "discover":
        required = {"direction", "structure", "slots"}
        if set(entry_artifact) != required:
            raise BlueprintError("discover entry must contain direction, structure, and slots")
        direction = entry_artifact["direction"]
        if not isinstance(direction, dict) or direction.get("production_profile") != profile or direction.get("material_inventory_sha256") != inventory["material_inventory_sha256"]:
            raise BlueprintError("discover direction is not bound to profile/inventory")
        return compile_discovered_direction(direction, inventory, blueprint_id=f"blueprint-{direction['direction_id']}", slots=entry_artifact["slots"], structure=entry_artifact["structure"])
    if mode == "remake":
        required = {"mechanical_analysis", "frame_review", "structure", "slots"}
        if set(entry_artifact) != required:
            raise BlueprintError("remake entry requires strict mechanical and frame review artifacts")
        mechanical = entry_artifact["mechanical_analysis"]
        frame_review = entry_artifact["frame_review"]
        # compile_reference_strict performs the Phase17 strict review gate.
        return compile_reference_strict(mechanical, frame_review, inventory, blueprint_id=f"blueprint-remake-{canonical_sha256(mechanical)[:16]}", profile=profile, structure=entry_artifact["structure"], slots=entry_artifact["slots"])
    if mode == "hybrid":
        required = {"brief", "mechanical_analysis", "frame_review"}
        if set(entry_artifact) != required:
            raise BlueprintError("hybrid entry must be exactly {brief, mechanical_analysis, frame_review}")
        brief = copy.deepcopy(entry_artifact["brief"])
        mechanical = entry_artifact["mechanical_analysis"]
        frame_review = entry_artifact["frame_review"]
        if not isinstance(brief, dict) or brief.get("production_profile") != profile:
            raise BlueprintError("hybrid brief profile mismatch")
        if not isinstance(mechanical, dict) or not isinstance(frame_review, dict):
            raise BlueprintError("hybrid entry requires strict mechanical and frame review artifacts")
        # compile_hybrid binds profile, brief, inventory, and reference SHAs in
        # one content-addressed hybrid blueprint and performs the Phase17
        # strict review gate before any blueprint is emitted.
        return compile_hybrid(brief, mechanical, frame_review, inventory)
    raise BlueprintError("unsupported Phase 19 entry mode")


def _new_manifest(run_id: str, mode: str, profile: str, entry: dict[str, Any], blueprint: dict[str, Any], inventory: dict[str, Any], coverage: dict[str, Any], candidates: dict[str, Any], execution_context: str) -> dict[str, Any]:
    descriptor = route(mode, profile)
    entry_row = _artifact(run_id, entry, "phase19.entry", "supplied")
    foundation_context = "test_only" if execution_context == "test_only" else "production_readback"
    stages = {name: _stage("pending") for name in STAGES}
    stages["entry"] = _stage("verified", [entry_row], evidence_context=foundation_context)
    stages["blueprint"] = _stage("verified", [_artifact(run_id, blueprint, "editing_blueprint", "compiled")], evidence_context=foundation_context)
    stages["inventory"] = _stage("verified", [_artifact(run_id, inventory, "material_inventory", "supplied")], evidence_context=foundation_context)
    stages["coverage"] = _stage("verified", [_artifact(run_id, coverage, "coverage_report", "compiled")], evidence_context=foundation_context)
    stages["candidate_set"] = _stage("verified", [_artifact(run_id, candidates, "candidate_set", "compiled")], evidence_context=foundation_context)
    stages["candidate_review"] = _stage("pending", [], [_gap("candidate-review-required", "candidate_review", "Phase 17 strict frame review has not been attached")])
    trust = _trust(blueprint, inventory, candidates)
    manifest = {"artifact_version": "phase19.production_run_manifest.v1", "run_id": run_id, "mode": mode, "production_profile": profile, "route_id": descriptor["route_id"], "route_sha256": canonical_sha256(descriptor), "execution_context": execution_context, "run_directory_sha256": "0" * 64, "manifest_basename": "manifest.json", "current_stage": "candidate_review", "next_action": "await_approval:intake", "stages": stages, "trust_chain": trust, "gaps": [_gap("candidate-review-required", "candidate_review", "Attach complete Phase 17 strict frame review evidence before slot-map compilation")], "approval_history": [], "checkpoint_history": [], "production_run_manifest_sha256": "0" * 64}
    manifest["production_run_manifest_sha256"] = canonical_sha256(_unsigned(manifest, "production_run_manifest_sha256"))
    _schema_check(manifest)
    return manifest


def _latest_approval(manifest: dict[str, Any], gate: str) -> bool:
    rows = [row for row in manifest["approval_history"] if row["gate"] == gate]
    return bool(rows and rows[-1]["approved"])


def _attached_rows(manifest: dict[str, Any], stage: str) -> list[dict[str, Any]]:
    return [row for row in manifest["stages"][stage]["artifacts"] if row["state"] == "attached"]


def _validate_checkpoint_projection(projection: dict[str, Any], manifest: dict[str, Any]) -> None:
    if set(projection) != {"run_id", "route_sha256", "blueprint_sha256", "current_stage", "next_action", "stage_statuses", "trust_chain_sha256", "approval_head_sha256"}:
        raise BlueprintError("checkpoint projection shape is not closed")
    if projection["run_id"] != manifest["run_id"] or projection["route_sha256"] != manifest["route_sha256"] or projection["blueprint_sha256"] != manifest["trust_chain"]["blueprint_sha256"]:
        raise BlueprintError("checkpoint projection identity mismatch")
    if projection["current_stage"] not in set(STAGES) | {"complete", "blocked"} or not isinstance(projection["next_action"], str) or not projection["next_action"]:
        raise BlueprintError("checkpoint projection state is invalid")
    statuses = projection["stage_statuses"]
    if not isinstance(statuses, dict) or set(statuses) != set(STAGES):
        raise BlueprintError("checkpoint projection does not cover every stage")
    for name, value in statuses.items():
        if not isinstance(value, dict) or set(value) != {"status", "evidence_context", "artifact_sha256"}:
            raise BlueprintError("checkpoint stage projection is not closed")
        if value["status"] not in {"pending", "proposed", "verified", "dry_run", "blocked", "failed"} or value["evidence_context"] not in {"none", "test_only", "production_readback", "proposed", "dry_run", "pending_review"}:
            raise BlueprintError("checkpoint stage projection status is invalid")
        if not isinstance(value["artifact_sha256"], list) or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item) for item in value["artifact_sha256"]):
            raise BlueprintError("checkpoint stage projection artifact hashes are invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", projection["trust_chain_sha256"]) or not re.fullmatch(r"[0-9a-f]{64}", projection["approval_head_sha256"]):
        raise BlueprintError("checkpoint projection hashes are invalid")
    approval_heads = {"0" * 64} | {row["entry_sha256"] for row in manifest["approval_history"]}
    if projection["approval_head_sha256"] not in approval_heads:
        raise BlueprintError("checkpoint projection approval head is not part of this run history")


def _checkpoint_projection(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": manifest["run_id"],
        "route_sha256": manifest["route_sha256"],
        "blueprint_sha256": manifest["trust_chain"]["blueprint_sha256"],
        "current_stage": manifest["current_stage"],
        "next_action": manifest["next_action"],
        "stage_statuses": {name: {"status": stage["status"], "evidence_context": stage["evidence_context"], "artifact_sha256": [row["artifact_sha256"] for row in stage["artifacts"]]} for name, stage in manifest["stages"].items()},
        "trust_chain_sha256": canonical_sha256(manifest["trust_chain"]),
        "approval_head_sha256": manifest["approval_history"][-1]["entry_sha256"] if manifest["approval_history"] else "0" * 64,
    }


def _promote_after_approval(manifest: dict[str, Any], gate: str) -> None:
    if gate == "transcript" and manifest["stages"]["transcript"]["status"] == "proposed":
        manifest["stages"]["transcript"]["status"] = "verified"; manifest["stages"]["transcript"]["evidence_context"] = "test_only" if manifest["execution_context"] == "test_only" else "production_readback"
    if gate == "candidate_review" and manifest["stages"]["candidate_review"]["status"] == "proposed":
        manifest["stages"]["candidate_review"]["status"] = "verified"; manifest["stages"]["candidate_review"]["evidence_context"] = "test_only" if manifest["execution_context"] == "test_only" else "production_readback"
    if gate == "rough_cut":
        for name in ("slot_map", "edit_plan", "phase17_handoff"):
            if manifest["stages"][name]["status"] == "proposed":
                manifest["stages"][name]["status"] = "verified"; manifest["stages"][name]["evidence_context"] = "test_only" if manifest["execution_context"] == "test_only" else "production_readback"


def _required_route(manifest: dict[str, Any]) -> dict[str, Any]:
    return route(manifest["mode"], manifest["production_profile"])


def _first_revoked_gate(manifest: dict[str, Any]) -> str | None:
    for gate in _required_route(manifest)["approval_gates"]:
        rows = [row for row in manifest["approval_history"] if row["gate"] == gate]
        if rows and rows[-1]["approved"] is False:
            return gate
    return None


def _next_action(manifest: dict[str, Any]) -> str:
    stages = manifest["stages"]; spec = _required_route(manifest); required = set(spec["required_stages"]); gates = set(spec["approval_gates"])
    revoked = _first_revoked_gate(manifest)
    if revoked: return f"await_approval:{revoked}"
    if "intake" in gates and not _latest_approval(manifest, "intake"): return "await_approval:intake"
    if manifest["production_profile"] == "talking_head" and stages["transcript"]["status"] != "verified":
        return "attach_transcript_artifact" if not stages["transcript"]["artifacts"] else "await_approval:transcript"
    if "transcript" in gates and not _latest_approval(manifest, "transcript"): return "await_approval:transcript"
    if "candidate_review" in required and stages["candidate_review"]["status"] not in {"proposed", "verified"}: return "attach_phase17_strict_review"
    if "candidate_review" in gates and stages["candidate_review"]["status"] == "proposed": return "await_approval:candidate_review"
    if "candidate_review" in gates and not _latest_approval(manifest, "candidate_review"): return "await_approval:candidate_review"
    if stages["slot_map"]["status"] not in {"proposed", "verified"}: return "compile_slot_map"
    if stages["edit_plan"]["status"] not in {"proposed", "verified"}: return "compile_deterministic_edit_plan"
    if "rough_cut" in gates and not _latest_approval(manifest, "rough_cut"): return "await_approval:rough_cut"
    if stages["phase17_handoff"]["status"] != "verified": return "authorize_phase17_handoff"
    if stages["phase18a"]["status"] != "verified": return "attach_phase18a_execution_artifacts"
    if stages["audio_captions"]["status"] != "verified": return "attach_phase18b1_artifacts"
    if stages["style_hdr_qc"]["status"] != "verified": return "await_live_grade_or_visual_qc"
    if "final_review" in required and not _latest_approval(manifest, "final_review"): return "await_approval:final_review"
    if stages["delivery"]["status"] == "verified": return "complete"
    # The delivery attach boundary is one-shot and artifact-driven: an empty
    # stage is attachable, while any occupied stage (dry_run/pending/failed
    # deferred receipt) is past it because the Phase 21E gate forbids
    # overwriting attached artifacts; readback is the deterministic action.
    if not stages["delivery"]["artifacts"]:
        return "attach_delivery_dry_run_artifacts"
    return "await_delivery_readback"


def _recompute_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest = copy.deepcopy(manifest)
    manifest["next_action"] = _next_action(manifest)
    if manifest["next_action"] == "complete":
        manifest["current_stage"] = "complete"
    elif manifest["production_profile"] == "talking_head" and manifest["stages"]["transcript"]["status"] != "verified": manifest["current_stage"] = "transcript"
    elif manifest["stages"]["candidate_review"]["status"] != "verified": manifest["current_stage"] = "candidate_review"
    elif manifest["stages"]["slot_map"]["status"] != "verified": manifest["current_stage"] = "slot_map"
    elif manifest["stages"]["edit_plan"]["status"] != "verified": manifest["current_stage"] = "edit_plan"
    elif manifest["stages"]["phase17_handoff"]["status"] != "verified": manifest["current_stage"] = "phase17_handoff"
    elif manifest["stages"]["phase18a"]["status"] != "verified": manifest["current_stage"] = "phase18a"
    elif manifest["stages"]["audio_captions"]["status"] != "verified": manifest["current_stage"] = "audio_captions"
    elif manifest["stages"]["style_hdr_qc"]["status"] != "verified": manifest["current_stage"] = "style_hdr_qc"
    else: manifest["current_stage"] = "delivery"
    manifest["production_run_manifest_sha256"] = canonical_sha256(_unsigned(manifest, "production_run_manifest_sha256"))
    return manifest


def _validate_history(manifest: dict[str, Any]) -> None:
    allowed_gates = set(route(manifest["mode"], manifest["production_profile"])["approval_gates"])
    expected_route_sha = manifest["route_sha256"]
    expected_run_id = manifest["run_id"]
    previous = "0" * 64
    for sequence, row in enumerate(manifest["approval_history"], 1):
        if row["sequence"] != sequence or row["previous_entry_sha256"] != previous or row["gate"] not in allowed_gates or row["run_id"] != expected_run_id or row["route_sha256"] != expected_route_sha:
            raise BlueprintError("approval history is not contiguous")
        expected = canonical_sha256(_unsigned(row, "entry_sha256"))
        if row["entry_sha256"] != expected or row["blueprint_sha256"] != manifest["trust_chain"]["blueprint_sha256"]:
            raise BlueprintError("approval history hash or blueprint binding mismatch")
        previous = row["entry_sha256"]

    previous = "0" * 64
    for sequence, row in enumerate(manifest["checkpoint_history"], 1):
        if row["sequence"] != sequence or row["previous_entry_sha256"] != previous or row["entry_sha256"] != canonical_sha256(_unsigned(row, "entry_sha256")) or row["run_id"] != expected_run_id or row["route_sha256"] != expected_route_sha or row["blueprint_sha256"] != manifest["trust_chain"]["blueprint_sha256"]:
            raise BlueprintError("checkpoint history is not contiguous or self-consistent")
        try:
            projection = json.loads(row["manifest_projection_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise BlueprintError("checkpoint projection is not JSON") from exc
        if row["manifest_projection_json"] != _canonical(projection) or row["manifest_projection_sha256"] != canonical_sha256(projection):
            raise BlueprintError("checkpoint projection hash is invalid")
        if not isinstance(projection, dict):
            raise BlueprintError("checkpoint projection is not an object")
        _validate_checkpoint_projection(projection, manifest)
        if row["stage"] != projection.get("current_stage") or row["next_action"] != projection.get("next_action") or row["status"] != projection.get("stage_statuses", {}).get(row["stage"], {}).get("status"):
            raise BlueprintError("checkpoint row does not match its manifest projection")
        previous = row["entry_sha256"]


def _attached(manifest: dict[str, Any], stage: str, kind: str) -> dict[str, Any]:
    rows = [row for row in manifest["stages"][stage]["artifacts"] if row["artifact_kind"] == kind and row["state"] == "attached"]
    if len(rows) != 1: raise BlueprintError(f"stage {stage} must contain exactly one attached {kind}")
    value = _parse_artifact(rows[0], manifest["run_id"])
    if value is None: raise BlueprintError(f"stage {stage} contains an empty {kind}")
    return value


def _phase18b1_approval_subject(context: dict[str, Any], request: dict[str, Any], *, caption: dict[str, Any] | None, finishing: dict[str, Any] | None, approval: dict[str, Any] | None) -> None:
    """Bind a B1 approval bundle to the exact subject of its request mode.

    Mirrors the accepted Phase 18B1 validator: generate approves the caption
    plan, apply approves the audio finishing plan, review carries no staged
    plan, and dry_run carries exactly one unapproved staged plan.
    """
    from .audio_caption_execution import validate_audio_approval_bundle
    mode = request.get("mode") if isinstance(request, dict) else None
    if mode == "generate":
        if caption is None or finishing is not None or approval is None:
            raise BlueprintError("generate mode requires exactly a caption plan with a caption_plan approval")
        validate_audio_approval_bundle(approval, context, subject_kind="caption_plan", subject_sha256=caption["caption_plan_sha256"])
    elif mode == "apply":
        if finishing is None or caption is not None or approval is None:
            raise BlueprintError("apply mode requires exactly a finishing plan with an audio_finishing_plan approval")
        validate_audio_approval_bundle(approval, context, subject_kind="audio_finishing_plan", subject_sha256=finishing["audio_finishing_plan_sha256"])
    elif mode == "review":
        if caption is not None or finishing is not None or approval is not None:
            raise BlueprintError("review cannot carry a mutation plan or approval bundle")
    elif mode == "dry_run":
        if approval is not None or (caption is None) == (finishing is None):
            raise BlueprintError("dry_run requires exactly one caption or audio finishing plan without approval")
    else:
        raise BlueprintError("invalid audio/caption execution mode")


def _validate_attached_semantics(manifest: dict[str, Any]) -> None:
    if manifest["stages"]["phase17_handoff"]["status"] in {"proposed", "verified"}:
        inputs = _phase17_inputs_from_manifest(manifest)
        validate_slot_map(_attached(manifest, "slot_map", "slot_map"), inputs["blueprint"])
        validate_deterministic_edit_plan(_attached(manifest, "edit_plan", "deterministic_edit_plan"), inputs["blueprint"], inputs["slot_map"])
        validate_phase17_execution_handoff(_attached(manifest, "phase17_handoff", "phase17_execution_handoff"), inputs)
    if manifest["stages"]["phase18a"]["artifacts"]:
        required = ("resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt")
        if any(not any(row["artifact_kind"] == kind and row["state"] == "attached" for row in manifest["stages"]["phase18a"]["artifacts"]) for kind in required):
            raise BlueprintError("Phase 18A stage has an incomplete artifact bundle")
        inputs = _phase17_inputs_from_manifest(manifest); handoff = _attached(manifest, "phase17_handoff", "phase17_execution_handoff")
        media = _attached(manifest, "phase18a", "resolve_media_inventory"); bound = _attached(manifest, "phase18a", "bound_resolve_edit_plan"); request = _attached(manifest, "phase18a", "resolve_execution_request"); receipt = _attached(manifest, "phase18a", "resolve_execution_receipt")
        from .resolve_execution import validate_resolve_media_inventory, validate_bound_resolve_edit_plan, validate_resolve_execution_request, validate_resolve_execution_receipt
        validate_resolve_media_inventory(media, handoff, inputs); validate_bound_resolve_edit_plan(bound, handoff, media, inputs); validate_resolve_execution_request(request, bound, handoff, media, inputs); validate_resolve_execution_receipt(receipt, request, bound, handoff, media, inputs)
    if manifest["stages"]["audio_captions"]["artifacts"]:
        kinds = {row["artifact_kind"] for row in manifest["stages"]["audio_captions"]["artifacts"] if row["state"] == "attached"}
        if not {"audio_evidence_manifest", "audio_caption_execution_request", "audio_caption_execution_receipt"} <= kinds: raise BlueprintError("B1 stage has an incomplete mandatory artifact bundle")
        context = _phase18a_context(manifest); evidence = _attached(manifest, "audio_captions", "audio_evidence_manifest"); request = _attached(manifest, "audio_captions", "audio_caption_execution_request"); receipt = _attached(manifest, "audio_captions", "audio_caption_execution_receipt")
        caption = _attached(manifest, "audio_captions", "caption_plan") if "caption_plan" in kinds else None; finishing = _attached(manifest, "audio_captions", "audio_finishing_plan") if "audio_finishing_plan" in kinds else None; approval = _attached(manifest, "audio_captions", "audio_approval_bundle") if "audio_approval_bundle" in kinds else None
        from .audio_caption_execution import validate_audio_evidence_manifest, validate_caption_plan, validate_audio_finishing_plan, validate_audio_caption_execution_request, validate_audio_caption_execution_receipt
        validate_audio_evidence_manifest(evidence, context)
        if caption is not None: validate_caption_plan(caption, context, evidence)
        if finishing is not None: validate_audio_finishing_plan(finishing, context, evidence)
        _phase18b1_approval_subject(context, request, caption=caption, finishing=finishing, approval=approval)
        validate_audio_caption_execution_request(request, context, evidence, caption, finishing, approval); validate_audio_caption_execution_receipt(receipt, request, context, evidence, caption, finishing, approval)
    if manifest["stages"]["style_hdr_qc"]["artifacts"]:
        required = ("style_card", "hdr_grade_plan", "grade_execution_request", "grade_execution_receipt", "visual_qc_receipt")
        if any(not any(row["artifact_kind"] == kind and row["state"] == "attached" for row in manifest["stages"]["style_hdr_qc"]["artifacts"]) for kind in required): raise BlueprintError("B2 stage has an incomplete artifact bundle")
        context = _phase18a_context(manifest); style = _attached(manifest, "style_hdr_qc", "style_card"); plan = _attached(manifest, "style_hdr_qc", "hdr_grade_plan"); request = _attached(manifest, "style_hdr_qc", "grade_execution_request"); receipt = _attached(manifest, "style_hdr_qc", "grade_execution_receipt"); qc = _attached(manifest, "style_hdr_qc", "visual_qc_receipt")
        from .style_hdr_qc_delivery import validate_style_card, validate_hdr_grade_plan, validate_grade_execution_request, validate_grade_execution_receipt, validate_visual_qc_receipt
        validate_style_card(style, context); validate_hdr_grade_plan(plan, context, style); validate_grade_execution_request(request, context, plan, style); validate_grade_execution_receipt(receipt, context, request, plan, style); validate_visual_qc_receipt(qc, context, plan, style, receipt, request)
    if manifest["stages"]["delivery"]["artifacts"]:
        required = {"delivery_profile", "delivery_execution_request", "delivery_execution_receipt"}
        kinds = {row["artifact_kind"] for row in manifest["stages"]["delivery"]["artifacts"] if row["state"] == "attached"}
        if kinds != required:
            raise BlueprintError("delivery stage has an incomplete artifact bundle")
        context = _phase18a_context(manifest)
        style = _attached(manifest, "style_hdr_qc", "style_card")
        plan = _attached(manifest, "style_hdr_qc", "hdr_grade_plan")
        grade_request = _attached(manifest, "style_hdr_qc", "grade_execution_request")
        grade_receipt = _attached(manifest, "style_hdr_qc", "grade_execution_receipt")
        qc = _attached(manifest, "style_hdr_qc", "visual_qc_receipt")
        profile = _attached(manifest, "delivery", "delivery_profile")
        request = _attached(manifest, "delivery", "delivery_execution_request")
        receipt = _attached(manifest, "delivery", "delivery_execution_receipt")
        from .style_hdr_qc_delivery import (validate_delivery_profile, validate_delivery_execution_request,
                                             validate_delivery_execution_receipt, validate_style_card,
                                             validate_hdr_grade_plan, validate_grade_execution_request,
                                             validate_grade_execution_receipt, validate_visual_qc_receipt)
        validate_delivery_profile(profile, context)
        validate_style_card(style, context)
        validate_hdr_grade_plan(plan, context, style)
        validate_grade_execution_request(grade_request, context, plan, style)
        validate_grade_execution_receipt(grade_receipt, context, grade_request, plan, style)
        validate_visual_qc_receipt(qc, context, plan, style, grade_receipt, grade_request)
        validate_delivery_execution_request(request, context, profile, plan, qc, style, grade_receipt, grade_request)
        validate_delivery_execution_receipt(receipt, context, request, profile, plan, qc, style, grade_receipt, grade_request)


def _derived_evidence_context(manifest: dict[str, Any], status: str, has_attached: bool) -> str:
    if status == "pending":
        return "pending_review" if has_attached else "none"
    if status == "proposed":
        return "proposed"
    if status == "dry_run":
        return "dry_run"
    if status == "failed":
        return "pending_review"
    if status == "blocked":
        return "none"
    if status == "verified":
        return "test_only" if manifest["execution_context"] == "test_only" else "production_readback"
    raise BlueprintError("unknown derived stage status")


def _stage_has_attached(manifest: dict[str, Any], name: str) -> bool:
    return bool(_attached_rows(manifest, name))


def _validate_derived_stage_state(manifest: dict[str, Any]) -> None:
    """Replay the outer stage projection from validated inner artifacts and gates."""
    stages = manifest["stages"]
    spec = _required_route(manifest)
    expected: dict[str, str] = {}

    for name in ("entry", "blueprint", "inventory", "coverage", "candidate_set"):
        expected[name] = "verified" if _stage_has_attached(manifest, name) else "pending"

    if manifest["production_profile"] == "talking_head":
        if _stage_has_attached(manifest, "transcript"):
            expected["transcript"] = "verified" if _latest_approval(manifest, "transcript") else "proposed"
        else:
            expected["transcript"] = "pending"
        if _latest_approval(manifest, "transcript") and not _stage_has_attached(manifest, "transcript"):
            raise BlueprintError("transcript approval cannot exist without transcript evidence")
    else:
        expected["transcript"] = "pending"
        if _stage_has_attached(manifest, "transcript") or _latest_approval(manifest, "transcript"):
            raise BlueprintError("transcript evidence or approval is outside the route")

    if _stage_has_attached(manifest, "candidate_review"):
        expected["candidate_review"] = "verified" if "candidate_review" not in spec["approval_gates"] or _latest_approval(manifest, "candidate_review") else "proposed"
    else:
        expected["candidate_review"] = "pending"
    if _latest_approval(manifest, "candidate_review") and not _stage_has_attached(manifest, "candidate_review"):
        raise BlueprintError("candidate-review approval cannot exist without review evidence")

    for name in ("slot_map", "edit_plan", "phase17_handoff"):
        if _stage_has_attached(manifest, name):
            expected[name] = "verified" if _latest_approval(manifest, "rough_cut") else "proposed"
        else:
            expected[name] = "pending"
    if _latest_approval(manifest, "rough_cut") and any(not _stage_has_attached(manifest, name) for name in ("slot_map", "edit_plan", "phase17_handoff")):
        raise BlueprintError("rough-cut approval cannot exist without the complete Phase 17 bundle")

    if _stage_has_attached(manifest, "phase18a"):
        receipt = _attached(manifest, "phase18a", "resolve_execution_receipt")
        expected["phase18a"] = "verified" if receipt.get("status") == "executed_verified" else "pending"
    else:
        expected["phase18a"] = "pending"

    if _stage_has_attached(manifest, "audio_captions"):
        receipt = _attached(manifest, "audio_captions", "audio_caption_execution_receipt")
        expected["audio_captions"] = "verified" if receipt.get("status") in {"applied_verified", "reviewed_no_change_verified"} else "pending"
    else:
        expected["audio_captions"] = "pending"

    if _stage_has_attached(manifest, "style_hdr_qc"):
        grade = _attached(manifest, "style_hdr_qc", "grade_execution_receipt")
        qc = _attached(manifest, "style_hdr_qc", "visual_qc_receipt")
        expected["style_hdr_qc"] = "verified" if grade.get("status") == "executed_verified" and qc.get("status") == "verified" else "pending"
    else:
        expected["style_hdr_qc"] = "pending"

    if _stage_has_attached(manifest, "delivery"):
        receipt = _attached(manifest, "delivery", "delivery_execution_receipt")
        expected["delivery"] = {"dry_run": "dry_run", "pending": "pending", "failed": "failed", "verified": "verified"}.get(receipt.get("status"), "invalid")
        if expected["delivery"] == "invalid":
            raise BlueprintError("delivery stage status is not derived from its receipt")
    else:
        expected["delivery"] = "pending"

    for name, derived in expected.items():
        stage = stages[name]
        if stage["status"] != derived or stage["evidence_context"] != _derived_evidence_context(manifest, derived, _stage_has_attached(manifest, name)):
            raise BlueprintError(f"stage {name} status/evidence_context does not match its validated artifacts")
def validate_production_run_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(manifest, dict): raise BlueprintError("production run manifest must be an object")
    _schema_check(manifest)
    descriptor = route(manifest["mode"], manifest["production_profile"])
    if manifest["route_id"] != descriptor["route_id"] or manifest["route_sha256"] != route_sha256(manifest["mode"], manifest["production_profile"]): raise BlueprintError("route binding mismatch")
    _sha(manifest["run_directory_sha256"], "run directory identity SHA")
    if manifest["run_directory_sha256"] == "0" * 64 or manifest["manifest_basename"] != "manifest.json": raise BlueprintError("run directory identity is not initialized")
    _sha(manifest["production_run_manifest_sha256"], "manifest SHA")
    if manifest["production_run_manifest_sha256"] != canonical_sha256(_unsigned(manifest, "production_run_manifest_sha256")): raise BlueprintError("manifest self-hash mismatch")
    _validate_history(manifest)
    blueprint_row = next((row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint"), None)
    inventory_row = next((row for row in manifest["stages"]["inventory"]["artifacts"] if row["artifact_kind"] == "material_inventory"), None)
    if blueprint_row is None or inventory_row is None: raise BlueprintError("manifest lacks canonical blueprint/inventory")
    blueprint = _parse_artifact(blueprint_row, manifest["run_id"]); inventory = _parse_artifact(inventory_row, manifest["run_id"])
    validate_blueprint(blueprint); validate_material_inventory(inventory)
    if blueprint["mode"] != manifest["mode"] or blueprint["production_profile"] != manifest["production_profile"]: raise BlueprintError("blueprint route identity mismatch")
    if inventory["material_inventory_sha256"] != manifest["trust_chain"]["material_inventory_sha256"] or blueprint["provenance"]["index_binding"]["material_inventory_sha256"] != inventory["material_inventory_sha256"]: raise BlueprintError("inventory trust binding mismatch")
    if manifest["trust_chain"]["blueprint_sha256"] != canonical_sha256(blueprint) or manifest["trust_chain"]["semantic_database_sha256"] != blueprint["provenance"]["index_binding"]["semantic_database_sha256"]: raise BlueprintError("blueprint trust binding mismatch")
    entry_rows = manifest["stages"]["entry"]["artifacts"]
    if len(entry_rows) != 1 or entry_rows[0]["artifact_kind"] != "phase19.entry" or entry_rows[0]["state"] != "attached":
        raise BlueprintError("entry stage must be closed with exactly one attached phase19.entry artifact")
    entry = _parse_artifact(entry_rows[0], manifest["run_id"])
    if entry is None: raise BlueprintError("phase19.entry artifact is empty")
    recompiled_blueprint, recompiled_coverage = _entry_compile(manifest["mode"], manifest["production_profile"], entry, inventory)
    if recompiled_blueprint != blueprint or canonical_sha256(recompiled_blueprint) != manifest["trust_chain"]["blueprint_sha256"]:
        raise BlueprintError("entry does not recompile to the attached blueprint")
    coverage_rows = manifest["stages"]["coverage"]["artifacts"]
    if len(coverage_rows) != 1 or coverage_rows[0]["artifact_kind"] != "coverage_report" or coverage_rows[0]["state"] != "attached":
        raise BlueprintError("coverage stage must be closed with exactly one attached coverage_report artifact")
    coverage = _parse_artifact(coverage_rows[0], manifest["run_id"])
    if coverage is None: raise BlueprintError("coverage_report artifact is empty")
    validate_coverage_report(coverage, blueprint, inventory)
    if coverage != recompiled_coverage:
        raise BlueprintError("coverage report does not match the entry recompilation")
    if manifest["stages"]["transcript"]["artifacts"]:
        transcript = _attached(manifest, "transcript", "production_transcript")
        _validate_transcript_artifact(transcript)
    for stage_name, stage in manifest["stages"].items():
        if stage["status"] in {"verified", "proposed", "dry_run"} and not stage["artifacts"]:
            raise BlueprintError(f"stage {stage_name} claims evidence without artifacts")
        if stage["status"] == "verified" and stage["evidence_context"] not in {"test_only", "production_readback"}:
            raise BlueprintError(f"stage {stage_name} verified context is not evidence")
        if stage["status"] == "proposed" and stage["evidence_context"] != "proposed":
            raise BlueprintError(f"stage {stage_name} proposed context is invalid")
        if stage["status"] == "dry_run" and stage["evidence_context"] != "dry_run":
            raise BlueprintError(f"stage {stage_name} dry-run context is invalid")
        for row in stage["artifacts"]:
            _parse_artifact(row, manifest["run_id"])
            if row["state"] == "attached" and row["artifact_kind"] == "editing_blueprint" and stage_name != "blueprint": raise BlueprintError("blueprint artifact is attached to the wrong stage")
    candidate_row = next((row for row in manifest["stages"]["candidate_set"]["artifacts"] if row["artifact_kind"] == "candidate_set"), None)
    if candidate_row and candidate_row["state"] == "attached":
        candidate = _parse_artifact(candidate_row, manifest["run_id"])
        validate_candidate_set(candidate, blueprint, inventory)
        if manifest["trust_chain"]["candidate_set_sha256"] != candidate["candidate_set_sha256"]: raise BlueprintError("candidate set trust binding mismatch")
    _validate_attached_semantics(manifest)
    _validate_derived_stage_state(manifest)
    if manifest["next_action"] != _next_action(manifest): raise BlueprintError("next_action is not the deterministic projection of stage/approval state")
    expected_stage = _recompute_manifest(manifest)["current_stage"]
    if manifest["current_stage"] != expected_stage: raise BlueprintError("current_stage skips a required stage")
    return manifest


def create_production_run(run_root: str | Path, *, run_id: str, mode: str, production_profile: str, entry_artifact: dict[str, Any], inventory: dict[str, Any], execution_context: str = "production") -> dict[str, Any]:
    if execution_context not in {"production", "test_only"}: raise BlueprintError("invalid execution_context")
    if not isinstance(run_id, str) or not re.fullmatch(r"run-[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id): raise BlueprintError("invalid run_id")
    root = Path(run_root)
    _safe_directory(root, "run root")
    target = root / run_id
    if target.exists() or target.is_symlink(): raise BlueprintError("duplicate or symlinked production run id")
    route(mode, production_profile)
    validate_material_inventory(inventory)
    blueprint, coverage = _entry_compile(mode, production_profile, entry_artifact, inventory)
    validate_blueprint(blueprint); validate_coverage_report(coverage, blueprint, inventory)
    candidates = build_candidate_set(blueprint, inventory); validate_candidate_set(candidates, blueprint, inventory)
    manifest = _new_manifest(run_id, mode, production_profile, entry_artifact, blueprint, inventory, coverage, candidates, execution_context)
    created_target = False
    try:
        target.mkdir()
        created_target = True
        manifest["run_directory_sha256"] = _run_directory_sha256(root, run_id)
        manifest = _recompute_manifest(manifest)
        validate_production_run_manifest(manifest)
        _atomic_write_manifest(target / "manifest.json", manifest, allow_existing=False)
    except BaseException:
        if created_target:
            _fail_clean_empty_target(target)
        raise
    return manifest


def resume_production_run(manifest_path: str | Path) -> dict[str, Any]:
    path = Path(manifest_path)
    if not path.is_absolute() or path.name != "manifest.json" or path.is_symlink() or not path.exists() or not path.is_file() or path.stat().st_nlink != 1:
        raise BlueprintError("manifest path must be an existing manifest.json regular file")
    try: manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc: raise BlueprintError("manifest is not readable JSON") from exc
    _validate_manifest_location(path, manifest=manifest, allow_missing=True)
    return validate_production_run_manifest(manifest)


def _validate_monotonic_continuation(existing: dict[str, Any], candidate: dict[str, Any]) -> None:
    if existing["route_sha256"] != candidate["route_sha256"] or existing["trust_chain"]["blueprint_sha256"] != candidate["trust_chain"]["blueprint_sha256"]:
        raise BlueprintError("saved manifest route or blueprint identity changed")
    for field in ("approval_history", "checkpoint_history"):
        old_rows = existing[field]
        new_rows = candidate[field]
        if len(new_rows) < len(old_rows) or new_rows[:len(old_rows)] != old_rows:
            raise BlueprintError(f"saved manifest {field} is not a monotonic continuation")
    upgrade_stages = {"phase18a", "audio_captions", "style_hdr_qc", "delivery"}
    strength = {
        "phase18a": {"pending": 0, "verified": 1},
        "audio_captions": {"pending": 0, "verified": 1},
        "style_hdr_qc": {"pending": 0, "verified": 1},
        "delivery": {"dry_run": 0, "pending": 1, "failed": 0, "verified": 2},
    }
    for stage in STAGES:
        old_stage = existing["stages"][stage]
        new_stage = candidate["stages"][stage]
        old_rows = _attached_rows(existing, stage)
        new_rows = _attached_rows(candidate, stage)
        if any(row not in new_rows for row in old_rows):
            if stage not in upgrade_stages or old_stage["status"] == "verified" or strength[stage].get(new_stage["status"], -1) <= strength[stage].get(old_stage["status"], -1):
                raise BlueprintError(f"saved manifest removed or replaced attached {stage} evidence")
        if old_stage["status"] == "verified" and new_stage["status"] != "verified":
            raise BlueprintError(f"saved manifest regressed verified stage {stage}")
        if old_stage["status"] in {"proposed", "dry_run"} and new_stage["status"] == "pending":
            raise BlueprintError(f"saved manifest regressed stage {stage}")
    upgrade_fields = {
        "phase18a": {"resolve_media_inventory_sha256", "bound_resolve_edit_plan_sha256", "resolve_execution_request_sha256", "resolve_execution_receipt_sha256"},
        "audio_captions": {"audio_evidence_manifest_sha256", "caption_plan_sha256", "audio_execution_request_sha256", "audio_execution_receipt_sha256"},
        "style_hdr_qc": {"style_card_sha256", "hdr_grade_plan_sha256", "grade_execution_request_sha256", "grade_execution_receipt_sha256", "visual_qc_receipt_sha256"},
        "delivery": {"delivery_profile_sha256", "delivery_execution_request_sha256", "delivery_execution_receipt_sha256"},
    }
    for field in TRUST_FIELDS:
        old_value = existing["trust_chain"][field]
        if old_value is not None and candidate["trust_chain"][field] != old_value:
            changed_by_upgrade = any(field in fields and existing["stages"][stage]["status"] != candidate["stages"][stage]["status"] for stage, fields in upgrade_fields.items())
            if not changed_by_upgrade:
                raise BlueprintError(f"saved manifest regressed trust binding {field}")
    if len(candidate["approval_history"]) == len(existing["approval_history"]) and len(candidate["checkpoint_history"]) == len(existing["checkpoint_history"]):
        order = {name: index for index, name in enumerate(STAGES)}
        if order.get(candidate["current_stage"], len(STAGES)) < order.get(existing["current_stage"], len(STAGES)):
            raise BlueprintError("saved manifest current state is older than the existing state")


def save_production_run(manifest_path: str | Path, manifest: dict[str, Any]) -> dict[str, Any]:
    validate_production_run_manifest(manifest)
    path = Path(manifest_path)
    _validate_manifest_location(path, manifest=manifest)
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            validate_production_run_manifest(existing)
        except Exception as exc:
            raise BlueprintError("existing destination is not the same validated manifest") from exc
        if existing["run_id"] != manifest["run_id"] or existing["run_directory_sha256"] != manifest["run_directory_sha256"]:
            raise BlueprintError("refusing to replace another run manifest")
        _validate_monotonic_continuation(existing, manifest)
    _atomic_write_manifest(path, manifest, allow_existing=True)
    return manifest


def attach_stage_artifacts(manifest: dict[str, Any], stage: str, artifacts: list[dict[str, Any]], *, source: str = "supplied", status: str = "verified") -> dict[str, Any]:
    if stage not in STAGES: raise BlueprintError("unknown production stage")
    if status not in {"pending", "verified", "blocked", "failed"}: raise BlueprintError("invalid stage status")
    if not isinstance(artifacts, list) or not artifacts: raise BlueprintError("stage attachment requires complete artifacts")
    updated = copy.deepcopy(manifest)
    envelopes = [_artifact(updated["run_id"], value, value.get("artifact_version", stage), source) for value in artifacts]
    raise BlueprintError("generic attachment is disabled; use the stage-specific validator adapter")


def _run_core(manifest: dict[str, Any], *, validate: bool = True) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    if validate:
        validate_production_run_manifest(manifest)
    blueprint = _parse_artifact(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint"), manifest["run_id"])
    inventory = _parse_artifact(next(row for row in manifest["stages"]["inventory"]["artifacts"] if row["artifact_kind"] == "material_inventory"), manifest["run_id"])
    candidates = _parse_artifact(next(row for row in manifest["stages"]["candidate_set"]["artifacts"] if row["artifact_kind"] == "candidate_set"), manifest["run_id"])
    entry = _parse_artifact(manifest["stages"]["entry"]["artifacts"][0], manifest["run_id"])
    return blueprint, inventory, candidates, entry


def candidate_review_plan(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build the read-only Phase 17 batch plan for an approved run."""
    validate_production_run_manifest(manifest)
    if manifest["next_action"] != "attach_phase17_strict_review":
        raise BlueprintError("candidate review plan requires the exact attach_phase17_strict_review boundary")
    blueprint, inventory, candidates, entry = _run_core(manifest, validate=False)
    reference_mechanical = entry.get("mechanical_analysis") if manifest["mode"] in {"remake", "hybrid"} else None
    reference_review = entry.get("frame_review") if manifest["mode"] in {"remake", "hybrid"} else None
    return build_candidate_review_plan(
        blueprint,
        candidates,
        inventory,
        reference_mechanical_analysis=reference_mechanical,
        reference_frame_review=reference_review,
    )


def normalize_phase17_review_bundle(
    manifest: dict[str, Any], review_bundle: dict[str, Any]
) -> tuple[dict[str, Any] | list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Validate legacy or multi-batch input against the run's exact plan.

    The legacy three-field object remains accepted.  A multi-batch bundle is
    ``{"schema_version": 1, "batches": [legacy-shape, ...]}``.  No new
    caller-supplied digest is introduced: each target is compared with the
    deterministic target produced from the frozen run artifacts.
    """
    if not isinstance(review_bundle, dict):
        raise BlueprintError("Phase 17 review bundle must be an object")
    legacy_keys = {"review_target", "review_results", "manifests"}
    is_legacy = set(review_bundle) == legacy_keys
    if is_legacy:
        batches = [review_bundle]
    elif set(review_bundle) == {"schema_version", "batches"} and review_bundle.get("schema_version") == 1 and isinstance(review_bundle.get("batches"), list):
        batches = review_bundle["batches"]
    else:
        raise BlueprintError("Phase 17 review bundle must contain exactly review_target, review_results, and manifests, or exactly schema_version=1 and batches")
    if not batches or any(not isinstance(batch, dict) or set(batch) != legacy_keys for batch in batches):
        raise BlueprintError("Phase 17 review bundle contains an invalid batch")

    plan = candidate_review_plan(manifest)
    expected_targets = plan["batches"]
    if len(batches) != len(expected_targets):
        raise BlueprintError("Phase 17 review bundle does not cover the exact candidate batch plan")

    review_targets: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    manifests: dict[str, dict[str, Any]] = {}
    result_ids: set[str] = set()
    target_ids: set[str] = set()
    for index, (batch, expected_target) in enumerate(zip(batches, expected_targets), 1):
        target = batch["review_target"]
        batch_results = batch["review_results"]
        batch_manifests = batch["manifests"]
        if target != expected_target:
            raise BlueprintError(f"Phase 17 batch {index} target does not match the current run plan")
        if not isinstance(batch_results, list) or not isinstance(batch_manifests, dict):
            raise BlueprintError(f"Phase 17 batch {index} results/manifests shape is invalid")
        allowed = set(target["candidate_ids"])
        if target_ids & allowed:
            raise BlueprintError("Phase 17 candidate appears in multiple batches")
        target_ids.update(allowed)
        for result in batch_results:
            candidate_id = result.get("candidate_id") if isinstance(result, dict) else None
            if candidate_id not in allowed:
                raise BlueprintError(f"Phase 17 batch {index} result is outside its target")
            if candidate_id in result_ids:
                raise BlueprintError("Phase 17 review result is duplicated across batches")
            result_ids.add(candidate_id)
            results.append(result)
        for candidate_id, frame_manifest in batch_manifests.items():
            if candidate_id not in allowed or not isinstance(frame_manifest, dict) or frame_manifest.get("candidate_id") != candidate_id:
                raise BlueprintError(f"Phase 17 batch {index} frame manifest is outside its target")
            if candidate_id in manifests:
                raise BlueprintError("Phase 17 frame manifest is duplicated across batches")
            manifests[candidate_id] = frame_manifest
        review_targets.append(target)

    target_value: dict[str, Any] | list[dict[str, Any]] = review_targets[0] if is_legacy else review_targets
    return target_value, results, manifests, batches


def attach_phase17_review(manifest: dict[str, Any], review_bundle: dict[str, Any]) -> dict[str, Any]:
    """Compile the single shared Phase 17 adapter for all supported entry modes.

    The bundle is intentionally complete: a target, every frame manifest,
    every review result, and the source artifacts needed by the existing
    strict validators.  No caller supplied strict SHA is accepted as a
    substitute.
    """
    blueprint, inventory, candidates, entry = _run_core(manifest)
    if not _latest_approval(manifest, "intake"):
        raise BlueprintError("intake approval was revoked")
    reference_mechanical = entry.get("mechanical_analysis") if manifest["mode"] in {"remake", "hybrid"} else None
    reference_review = entry.get("frame_review") if manifest["mode"] in {"remake", "hybrid"} else None
    if manifest["mode"] in {"remake", "hybrid"} and (reference_mechanical is None or reference_review is None):
        raise BlueprintError("reference-bearing review requires the strict reference artifacts from the entry")
    review_targets, review_results, manifests, _ = normalize_phase17_review_bundle(manifest, review_bundle)
    slot_map = compile_slot_map_from_reviews(blueprint, candidates, review_targets, review_results, manifests, inventory, reference_mechanical_analysis=reference_mechanical, reference_frame_review=reference_review)
    plan = build_deterministic_edit_plan(blueprint, slot_map)
    inputs = {"blueprint": blueprint, "candidate_set": candidates, "review_target": review_targets, "review_results": review_results, "manifests": manifests, "slot_map": slot_map, "plan": plan, "inventory": inventory}
    if reference_mechanical is not None: inputs["reference_mechanical_analysis"] = reference_mechanical
    if reference_review is not None: inputs["reference_frame_review"] = reference_review
    handoff = build_phase17_execution_handoff(inputs)
    validate_phase17_execution_handoff(handoff, inputs)
    updated = copy.deepcopy(manifest)
    candidate_status = "proposed" if "candidate_review" in _required_route(updated)["approval_gates"] else "verified"
    candidate_context = "proposed" if candidate_status == "proposed" else ("test_only" if updated["execution_context"] == "test_only" else "production_readback")
    target_artifacts = review_targets if isinstance(review_targets, list) else [review_targets]
    updated["stages"]["candidate_review"] = _stage(candidate_status, [*[_artifact(updated["run_id"], value, "candidate_review_target", "phase17") for value in target_artifacts], *[_artifact(updated["run_id"], value, "candidate_review_result", "phase17") for value in review_results], *[_artifact(updated["run_id"], value, "candidate_frame_manifest", "phase17") for value in manifests.values()]], evidence_context=candidate_context)
    updated["stages"]["slot_map"] = _stage("proposed", [_artifact(updated["run_id"], slot_map, "slot_map", "phase17")])
    updated["stages"]["edit_plan"] = _stage("proposed", [_artifact(updated["run_id"], plan, "deterministic_edit_plan", "phase17")])
    updated["stages"]["phase17_handoff"] = _stage("proposed", [_artifact(updated["run_id"], handoff, "phase17_execution_handoff", "phase17")])
    updated["trust_chain"]["slot_map_sha256"] = canonical_sha256(slot_map)
    updated["trust_chain"]["deterministic_edit_plan_sha256"] = plan["deterministic_edit_plan_sha256"]
    updated["trust_chain"]["phase17_execution_handoff_sha256"] = handoff["phase17_execution_handoff_sha256"]
    updated["gaps"] = [_gap("phase18a-pending", "phase18a", "Phase 18A Resolve execution/readback is not attached")]
    return _recompute_manifest(updated)


def _validate_transcript_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    _transcript_schema_check(artifact)
    try:
        source = json.loads(artifact["source_artifact_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise BlueprintError("transcript source artifact is not JSON") from exc
    if not isinstance(source, dict) or artifact["source_artifact_json"] != _canonical(source) or artifact["source_artifact_sha256"] != canonical_sha256(source):
        raise BlueprintError("transcript source artifact is not canonical/content addressed")
    if artifact["source_kind"] == "validated_transcript_review":
        if set(source) != {"artifact_version", "kind", "raw_text", "raw_cues", "raw_sha256"} or source["artifact_version"] != "phase18b1.audio_review.v1":
            raise BlueprintError("transcript source is not a closed review artifact")
        review_raw = {"text": source["raw_text"], "cues": source["raw_cues"]}
        if source["raw_sha256"] != canonical_sha256(review_raw) or source["kind"] != artifact["origin"]:
            raise BlueprintError("transcript review source binding is invalid")
    else:
        if not isinstance(source.get("review"), dict) or source.get("review", {}).get("status") != "reviewed" or source.get("review", {}).get("origin") != artifact["origin"]:
            raise BlueprintError("audio evidence source is not reviewed or has the wrong origin")
        source_review = source["review"].get("review_evidence")
        if not isinstance(source_review, dict) or source_review.get("raw_sha256") != canonical_sha256({"text": source_review.get("raw_text"), "cues": source_review.get("raw_cues")}):
            raise BlueprintError("audio evidence source lacks strict raw review evidence")
        source_raw = {"text": source_review["raw_text"], "cues": source_review["raw_cues"]}
    if artifact["raw_sha256"] != canonical_sha256({"text": artifact["raw_text"], "cues": artifact["raw_cues"]}):
        raise BlueprintError("transcript raw SHA mismatch")
    expected_raw = source_raw if artifact["source_kind"] == "validated_audio_evidence_manifest" else {"text": source["raw_text"], "cues": source["raw_cues"]}
    if {"text": artifact["raw_text"], "cues": artifact["raw_cues"]} != expected_raw:
        raise BlueprintError("transcript projection does not match source evidence")
    previous_end = -1
    for cue in artifact["raw_cues"]:
        if cue["end"] <= cue["start"] or cue["start"] < previous_end or not cue["text"] or cue["text"] != cue["text"].strip():
            raise BlueprintError("transcript cue range/text is invalid")
        previous_end = cue["end"]
    if artifact["raw_text"] != " ".join(cue["text"] for cue in artifact["raw_cues"]):
        raise BlueprintError("transcript aggregate text is not the exact cue projection")
    if artifact["transcript_sha256"] != canonical_sha256(_unsigned(artifact, "transcript_sha256")):
        raise BlueprintError("transcript self-hash mismatch")
    return artifact


def attach_transcript_artifact(manifest: dict[str, Any], artifact: dict[str, Any]) -> dict[str, Any]:
    if manifest["production_profile"] != "talking_head": raise BlueprintError("transcript gate is only part of talking_head")
    validate_production_run_manifest(manifest); _validate_transcript_artifact(artifact)
    if not _latest_approval(manifest, "intake"): raise BlueprintError("intake approval is required before transcript attachment")
    updated = copy.deepcopy(manifest)
    updated["stages"]["transcript"] = _stage("proposed", [_artifact(updated["run_id"], artifact, "production_transcript", "supplied")])
    updated["gaps"] = [_gap("transcript-approval-required", "transcript", "Transcript evidence is attached and awaits the route transcript approval")]
    return _recompute_manifest(updated)


def _phase17_inputs_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    blueprint, inventory, candidates, entry = _run_core(manifest, validate=False)
    target_rows = [row for row in manifest["stages"]["candidate_review"]["artifacts"] if row["artifact_kind"] == "candidate_review_target"]
    if not target_rows: raise BlueprintError("Phase 17 target is not attached")
    parsed_targets = [_parse_artifact(row, manifest["run_id"]) for row in target_rows]
    review_targets: dict[str, Any] | list[dict[str, Any]] = parsed_targets[0] if len(parsed_targets) == 1 else parsed_targets
    results = [_parse_artifact(row, manifest["run_id"]) for row in manifest["stages"]["candidate_review"]["artifacts"] if row["artifact_kind"] == "candidate_review_result"]
    manifests = {}
    for row in manifest["stages"]["candidate_review"]["artifacts"]:
        if row["artifact_kind"] == "candidate_frame_manifest":
            value = _parse_artifact(row, manifest["run_id"]); manifests[value["candidate_id"]] = value
    slot_map = _parse_artifact(next(row for row in manifest["stages"]["slot_map"]["artifacts"] if row["artifact_kind"] == "slot_map"), manifest["run_id"])
    plan = _parse_artifact(next(row for row in manifest["stages"]["edit_plan"]["artifacts"] if row["artifact_kind"] == "deterministic_edit_plan"), manifest["run_id"])
    handoff = _parse_artifact(next(row for row in manifest["stages"]["phase17_handoff"]["artifacts"] if row["artifact_kind"] == "phase17_execution_handoff"), manifest["run_id"])
    inputs = {"blueprint": blueprint, "candidate_set": candidates, "review_target": review_targets, "review_results": results, "manifests": manifests, "slot_map": slot_map, "plan": plan, "inventory": inventory}
    if manifest["mode"] in {"remake", "hybrid"}:
        inputs["reference_mechanical_analysis"] = entry["mechanical_analysis"]
        inputs["reference_frame_review"] = entry["frame_review"]
    validate_phase17_execution_handoff(handoff, inputs)
    return inputs


_PHASE18A_STRUCTURE_PARAMS = {
    "track_types": ["video", "audio", "subtitle"],
    "include_markers": False,
    "include_clip_properties": False,
}


def _phase18a_live_policy() -> dict[str, Any]:
    return {
        "human_approval_required": True,
        "ephemeral_confirm_token_required_at_execution": True,
        "confirm_token_persisted": False,
        "timeline_versioning_required": True,
    }


def _require_phase18a_bootstrap_boundary(manifest: dict[str, Any]) -> None:
    validate_production_run_manifest(manifest)
    if manifest["execution_context"] != "production":
        raise BlueprintError("Phase 18A live bootstrap requires execution_context=production")
    if manifest["next_action"] != "attach_phase18a_execution_artifacts":
        raise BlueprintError("Phase 18A live bootstrap requires the exact attach_phase18a_execution_artifacts boundary")
    if _attached_rows(manifest, "phase18a"):
        raise BlueprintError("Phase 18A live bootstrap requires an empty Phase 18A stage")


def build_phase18a_bootstrap_handoff(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build the read-only launch/project/original-timeline probe recipe.

    The recipe contains no Resolve identity invented by the planner.  Direct
    Resolve readbacks are consumed by ``build_phase18a_duplicate_handoff``
    before any duplicate mutation becomes eligible.
    """
    _require_phase18a_bootstrap_boundary(manifest)
    inputs = _phase17_inputs_from_manifest(manifest)
    steps = [
        {"sequence": 1, "tool": "resolve_control", "action": "launch", "params": {}, "readback_required": True},
        {"sequence": 2, "tool": "project_manager", "action": "get_current", "params": {}, "readback_required": True},
        {"sequence": 3, "tool": "timeline", "action": "list", "params": {}, "readback_required": True},
        {"sequence": 4, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
        {"sequence": 5, "tool": "timeline", "action": "probe_timeline_structure", "params": copy.deepcopy(_PHASE18A_STRUCTURE_PARAMS), "readback_required": True},
    ]
    return {
        "schema_version": 1,
        "kind": "phase18a_bootstrap_handoff",
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": "production",
        "plan_id": inputs["plan"]["plan_id"],
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def _validated_live_step_results(execution: Any, handoff: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(execution, dict) or set(execution) != {"schema_version", "handoff", "results"}:
        raise BlueprintError("Phase 18A live execution result must be a closed handoff/results object")
    if execution.get("schema_version") != 1 or execution.get("handoff") != handoff:
        raise BlueprintError("Phase 18A live execution result is not bound to the current canonical handoff")
    results = execution.get("results")
    steps = handoff["request_steps"]
    if not isinstance(results, list) or len(results) != len(steps):
        raise BlueprintError("Phase 18A live execution result does not contain every ordered step")
    for expected, row in zip(steps, results):
        if not isinstance(row, dict) or set(row) != {"sequence", "tool", "action", "result"}:
            raise BlueprintError("Phase 18A live step result has an invalid shape")
        if any(row[key] != expected[key] for key in ("sequence", "tool", "action")):
            raise BlueprintError("Phase 18A live step result order/tool/action mismatch")
        if not isinstance(row["result"], dict):
            raise BlueprintError("Phase 18A live step result must contain an object readback")
    return results


def _timeline_list_rows(readback: Any) -> list[dict[str, Any]]:
    if not isinstance(readback, dict) or set(readback) != {"timelines"} or not isinstance(readback["timelines"], list) or not readback["timelines"]:
        raise BlueprintError("Phase 18A requires the exact timeline.list response")
    rows = readback["timelines"]
    seen_ids: set[str] = set()
    seen_indexes: set[int] = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"name", "id", "index"}
            or not isinstance(row.get("name"), str)
            or not row["name"]
            or not isinstance(row.get("id"), str)
            or not row["id"]
            or isinstance(row.get("index"), bool)
            or not isinstance(row.get("index"), int)
            or row["index"] < 1
        ):
            raise BlueprintError("timeline.list contains an invalid identity row")
        if row["id"] in seen_ids or row["index"] in seen_indexes:
            raise BlueprintError("timeline.list contains duplicate identities")
        seen_ids.add(row["id"])
        seen_indexes.add(row["index"])
    return rows


def _timeline_current(readback: Any) -> dict[str, Any]:
    required = {"name", "id", "start_frame", "end_frame", "start_timecode"}
    if not isinstance(readback, dict) or set(readback) != required:
        raise BlueprintError("Phase 18A requires the exact timeline.get_current response")
    if not isinstance(readback["name"], str) or not readback["name"] or not isinstance(readback["id"], str) or not readback["id"]:
        raise BlueprintError("timeline.get_current lacks a real timeline identity")
    for key in ("start_frame", "end_frame"):
        if isinstance(readback[key], bool) or not isinstance(readback[key], int):
            raise BlueprintError(f"timeline.get_current {key} must be an integer")
    if not isinstance(readback["start_timecode"], str) or not readback["start_timecode"]:
        raise BlueprintError("timeline.get_current lacks start_timecode")
    return readback


def _timeline_snapshot_from_live_readback(
    timeline_list: dict[str, Any], current: dict[str, Any], structure: Any
) -> dict[str, Any]:
    rows = _timeline_list_rows(timeline_list)
    current = _timeline_current(current)
    if not isinstance(structure, dict):
        raise BlueprintError("timeline structure readback must be an object")
    for key in ("name", "id", "start_frame", "tracks"):
        if key not in structure:
            raise BlueprintError(f"timeline structure readback lacks {key}")
    if structure["name"] != current["name"] or structure["id"] != current["id"] or structure["start_frame"] != current["start_frame"]:
        raise BlueprintError("timeline structure readback is for a different current timeline")
    identity_rows = [row for row in rows if row["name"] == current["name"] and row["id"] == current["id"]]
    if len(identity_rows) != 1:
        raise BlueprintError("timeline.list does not contain exactly one current timeline identity")
    raw_tracks = structure["tracks"]
    if not isinstance(raw_tracks, dict) or set(raw_tracks) != {"video", "audio", "subtitle"}:
        raise BlueprintError("timeline structure must contain video/audio/subtitle track blocks")
    tracks: list[dict[str, Any]] = []
    for track_type in ("video", "audio", "subtitle"):
        block = raw_tracks[track_type]
        if not isinstance(block, dict) or not isinstance(block.get("track_count"), int) or isinstance(block.get("track_count"), bool) or not isinstance(block.get("tracks"), list):
            raise BlueprintError("timeline structure track block is invalid")
        if block["track_count"] != len(block["tracks"]):
            raise BlueprintError("timeline structure track count/readback mismatch")
        for expected_index, raw_track in enumerate(block["tracks"], 1):
            if not isinstance(raw_track, dict) or raw_track.get("track_index") != expected_index or not isinstance(raw_track.get("items"), list):
                raise BlueprintError("timeline structure track ordering is invalid")
            items = []
            for item in raw_track["items"]:
                if not isinstance(item, dict):
                    raise BlueprintError("timeline structure item is invalid")
                timeline_item_id = item.get("timeline_item_id")
                media_pool_item_id = item.get("media_pool_item_id")
                start = item.get("start")
                end = item.get("end")
                if not isinstance(timeline_item_id, str) or not timeline_item_id or not isinstance(media_pool_item_id, str) or not media_pool_item_id:
                    raise BlueprintError("timeline structure item lacks stable Resolve ids")
                if isinstance(start, bool) or not isinstance(start, int) or isinstance(end, bool) or not isinstance(end, int):
                    raise BlueprintError("timeline structure item frame range is invalid")
                items.append({
                    "timeline_item_id": timeline_item_id,
                    "media_pool_item_id": media_pool_item_id,
                    "record_start_frame": start,
                    "record_end_frame": end,
                })
            tracks.append({"track_type": track_type, "track_index": expected_index, "items": items})
    identity = identity_rows[0]
    return build_timeline_snapshot(
        current["id"],
        current["name"],
        timeline_index=identity["index"],
        timeline_start_frame=current["start_frame"],
        tracks=tracks,
    )


def build_phase18a_duplicate_handoff(manifest: dict[str, Any], preflight_execution: dict[str, Any]) -> dict[str, Any]:
    """Validate direct preflight readbacks and emit the one-duplicate recipe."""
    bootstrap = build_phase18a_bootstrap_handoff(manifest)
    results = _validated_live_step_results(preflight_execution, bootstrap)
    if results[0]["result"].get("success") is not True:
        raise BlueprintError("Resolve launch did not return success")
    project = results[1]["result"]
    if set(project) != {"name", "id"} or not isinstance(project["name"], str) or not project["name"] or not isinstance(project["id"], str) or not project["id"]:
        raise BlueprintError("project_manager.get_current did not return a real project identity")
    original = _timeline_snapshot_from_live_readback(results[2]["result"], results[3]["result"], results[4]["result"])
    duplicate_name = f"{original['timeline_name']} {bootstrap['plan_id']}"
    intent = build_duplicate_intent_request(
        plan_id=bootstrap["plan_id"],
        original_timeline_id=original["timeline_id"],
        original_timeline_name=original["timeline_name"],
        requested_duplicate_name=duplicate_name,
    )
    steps = [
        {"sequence": 1, "tool": "timeline", "action": "get_current", "target_timeline_id": original["timeline_id"], "params": {}, "readback_required": True},
        {"sequence": 2, "tool": "timeline", "action": "duplicate", "target_timeline_id": original["timeline_id"], "params": {"name": duplicate_name}, "readback_required": True},
        {"sequence": 3, "tool": "timeline", "action": "list", "params": {}, "readback_required": True},
        {"sequence": 4, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
        {"sequence": 5, "tool": "timeline", "action": "probe_timeline_structure", "params": copy.deepcopy(_PHASE18A_STRUCTURE_PARAMS), "readback_required": True},
        {"sequence": 6, "tool": "timeline", "action": "get_setting", "params": {"name": ""}, "readback_required": True},
        {"sequence": 7, "tool": "media_pool", "action": "phase18a_inventory_snapshot", "params": {}, "readback_required": True},
    ]
    return {
        "schema_version": 1,
        "kind": "phase18a_duplicate_execution_handoff",
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": "production",
        "plan_id": bootstrap["plan_id"],
        "project": {"project_id": project["id"], "project_name": project["name"]},
        "original_timeline": original,
        "duplicate_intent": intent,
        "request_steps": steps,
        "approval_policy": _phase18a_live_policy(),
        "requires_explicit_human_confirmation": True,
        "live_executor": "davinci-resolve-pro",
    }


def _resolve_rate(value: Any, label: str) -> dict[str, int]:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise BlueprintError(f"{label} must be a positive Resolve frame rate")
    try:
        numeric = float(value)
    except ValueError as exc:
        raise BlueprintError(f"{label} must be a positive Resolve frame rate") from exc
    if not math.isfinite(numeric) or numeric <= 0:
        raise BlueprintError(f"{label} must be a positive Resolve frame rate")
    standards = (
        (23.976, Fraction(24000, 1001)),
        (29.97, Fraction(30000, 1001)),
        (47.952, Fraction(48000, 1001)),
        (59.94, Fraction(60000, 1001)),
        (119.88, Fraction(120000, 1001)),
    )
    for display, rate in standards:
        if abs(numeric - display) < 0.0006:
            return rational(rate)
    return rational(Fraction(str(value)))


def _resolve_bool(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    raise BlueprintError(f"{label} is not a Resolve boolean readback")


def _timeline_rate_and_drop_frame(settings_readback: Any, start_timecode: str) -> tuple[dict[str, int], bool]:
    if not isinstance(settings_readback, dict) or set(settings_readback) != {"settings"} or not isinstance(settings_readback["settings"], dict):
        raise BlueprintError("timeline.get_setting did not return the complete settings object")
    settings = settings_readback["settings"]
    frame_rate = settings.get("timelineFrameRate")
    if frame_rate is None:
        raise BlueprintError("timeline settings lack timelineFrameRate")
    drop_value = settings.get("timelineDropFrameTimecode")
    drop_frame = _resolve_bool(drop_value, "timelineDropFrameTimecode") if drop_value is not None else ";" in start_timecode
    return _resolve_rate(frame_rate, "timelineFrameRate"), drop_frame


def _required_live_media_rows(
    handoff: dict[str, Any], inventory_readback: Any
) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(inventory_readback, dict) or set(inventory_readback) != {"media_pool_id", "clips"} or not isinstance(inventory_readback["clips"], list):
        raise BlueprintError("media_pool.phase18a_inventory_snapshot returned an invalid object")
    clips = inventory_readback["clips"]
    by_id: set[str] = set()
    for clip in clips:
        if not isinstance(clip, dict) or set(clip) != {"id", "name", "file_path", "fps", "frames"}:
            raise BlueprintError("Phase 18A media-pool snapshot contains an invalid clip row")
        if not isinstance(clip["id"], str) or not clip["id"] or clip["id"] in by_id:
            raise BlueprintError("Phase 18A media-pool snapshot contains duplicate or empty ids")
        by_id.add(clip["id"])
    required_sources: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
    for placement in handoff["placements"]:
        source = placement["source_identity"]
        identity = (source["clip_id"], source["attempt_id"], source["segment_index"], source["source_sha256"], source["relative_path"])
        required_sources[identity] = source
    roots: set[Path] = set()
    media_rows: list[dict[str, Any]] = []
    used_media_ids: set[str] = set()
    for source in required_sources.values():
        relative = Path(source["relative_path"])
        if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise BlueprintError("Phase 17 source relative_path is not safe")
        matches: list[tuple[dict[str, Any], Path, Path]] = []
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
            raise BlueprintError("Resolve media pool must contain exactly one clip for every Phase 17 source path")
        clip, absolute, root = matches[0]
        if clip["id"] in used_media_ids:
            raise BlueprintError("one Resolve media-pool item cannot satisfy multiple Phase 17 source identities")
        used_media_ids.add(clip["id"])
        roots.add(root)
        frames = clip["frames"]
        try:
            frames = int(str(frames).strip())
        except (TypeError, ValueError) as exc:
            raise BlueprintError("Resolve media Frames property is not an integer") from exc
        if frames <= 0:
            raise BlueprintError("Resolve media Frames property must be positive")
        media_rows.append({
            "resolve_media_pool_item_id": clip["id"],
            "absolute_path": str(absolute),
            "source_sha256": source["source_sha256"],
            "clip_id": source["clip_id"],
            "attempt_id": source["attempt_id"],
            "segment_index": source["segment_index"],
            "source_fps": _resolve_rate(clip["fps"], "media FPS"),
            "duration_frames": frames,
        })
    if len(roots) != 1:
        raise BlueprintError("Phase 17 source paths do not resolve to one canonical media root")
    return str(next(iter(roots))), media_rows


def prepare_phase18a_from_live_bootstrap(
    manifest: dict[str, Any],
    preflight_execution: dict[str, Any],
    duplicate_execution: dict[str, Any],
) -> dict[str, Any]:
    """Compile and attach Phase 18A artifacts from direct live readbacks.

    This is still Resolve-free: it validates the App-captured tool results,
    verifies source bytes through the existing production inventory contract,
    and returns the updated manifest.  The caller owns the atomic manifest save.
    """
    duplicate_handoff = build_phase18a_duplicate_handoff(manifest, preflight_execution)
    results = _validated_live_step_results(duplicate_execution, duplicate_handoff)
    original_current = _timeline_current(results[0]["result"])
    original = duplicate_handoff["original_timeline"]
    if original_current["id"] != original["timeline_id"] or original_current["name"] != original["timeline_name"]:
        raise BlueprintError("current timeline changed before the duplicate operation")
    duplicate_response = results[1]["result"]
    if duplicate_response != {"success": True, "name": duplicate_handoff["duplicate_intent"]["requested_duplicate_name"]}:
        raise BlueprintError("timeline.duplicate did not return the exact successful response")
    duplicate_current = _timeline_current(results[3]["result"])
    duplicate = _timeline_snapshot_from_live_readback(results[2]["result"], duplicate_current, results[4]["result"])
    handshake = build_duplicate_handshake(
        duplicate_handoff["duplicate_intent"],
        project_id=duplicate_handoff["project"]["project_id"],
        original_snapshot=original,
        duplicate_snapshot=duplicate,
        mcp_response=duplicate_response,
        timeline_list_readback=results[2]["result"],
    )
    timeline_fps, drop_frame = _timeline_rate_and_drop_frame(results[5]["result"], duplicate_current["start_timecode"])
    inputs = _phase17_inputs_from_manifest(manifest)
    phase17_handoff = _attached(manifest, "phase17_handoff", "phase17_execution_handoff")
    media_root, media_rows = _required_live_media_rows(phase17_handoff, results[6]["result"])
    media_inventory = build_resolve_media_inventory(
        phase17_handoff,
        inputs,
        project_id=duplicate_handoff["project"]["project_id"],
        project_name=duplicate_handoff["project"]["project_name"],
        original_snapshot=original,
        duplicate_snapshot=duplicate,
        timeline_fps=timeline_fps,
        timecode_base=duplicate_current["start_timecode"],
        drop_frame=drop_frame,
        media_root=media_root,
        media_pool_rows=media_rows,
        duplicate_handshake=handshake,
        duplicate_intent=duplicate_handoff["duplicate_intent"],
        use_context="production",
        verify_files=True,
    )
    return prepare_phase18a_dry_run(manifest, media_inventory)


def prepare_phase18a_dry_run(manifest: dict[str, Any], media_inventory: dict[str, Any]) -> dict[str, Any]:
    """Compile and attach the Phase 18A dry-run chain from verified Phase 17 artifacts.

    The caller supplies only the media inventory; inputs and handoff come from
    the manifest's verified Phase 17 artifacts and are never caller-selectable.
    The dry-run receipt keeps the outer phase18a stage pending, and a second
    prepare is rejected even though the next_action stays unchanged.
    """
    validate_production_run_manifest(manifest)
    if manifest["next_action"] != "attach_phase18a_execution_artifacts":
        raise BlueprintError("Phase 18A dry-run prepare requires the exact attach_phase18a_execution_artifacts boundary")
    if _attached_rows(manifest, "phase18a"):
        raise BlueprintError("Phase 18A already has attached artifacts; dry-run prepare must not run twice")
    if not isinstance(media_inventory, dict):
        raise BlueprintError("Phase 18A dry-run prepare requires a media inventory object")
    expected_context = "production" if manifest["execution_context"] == "production" else "synthetic_test"
    if media_inventory.get("use_context") != expected_context:
        raise BlueprintError(f"Phase 18A dry-run prepare with execution_context={manifest['execution_context']} requires media_inventory.use_context={expected_context}")
    inputs = _phase17_inputs_from_manifest(manifest)
    handoff = _attached(manifest, "phase17_handoff", "phase17_execution_handoff")
    validate_resolve_media_inventory(media_inventory, handoff, inputs)
    bound = build_bound_resolve_edit_plan(handoff, media_inventory, inputs)
    request = build_resolve_execution_request(bound, handoff, media_inventory, inputs)
    receipt = build_dry_run_execution_receipt(request, bound, handoff, media_inventory, inputs)
    return attach_phase18a_artifacts(manifest, {"media_inventory": media_inventory, "bound_edit_plan": bound, "request": request, "receipt": receipt})


def attach_phase18a_artifacts(manifest: dict[str, Any], artifacts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Attach the complete Phase 18A chain; dry-run/pending stays pending."""
    required = {"media_inventory", "bound_edit_plan", "request", "receipt"}
    if not isinstance(artifacts, dict) or set(artifacts) != required:
        raise BlueprintError("Phase 18A attachment requires media inventory, bound plan, request, and receipt")
    if manifest["stages"]["phase17_handoff"]["status"] != "verified": raise BlueprintError("Phase 18A requires a verified Phase 17 handoff")
    inputs = _phase17_inputs_from_manifest(manifest)
    from .resolve_execution import validate_resolve_execution_receipt, validate_resolve_execution_request, validate_bound_resolve_edit_plan, validate_resolve_media_inventory
    handoff = _parse_artifact(next(row for row in manifest["stages"]["phase17_handoff"]["artifacts"] if row["artifact_kind"] == "phase17_execution_handoff"), manifest["run_id"])
    validate_resolve_media_inventory(artifacts["media_inventory"], handoff, inputs)
    validate_bound_resolve_edit_plan(artifacts["bound_edit_plan"], handoff, artifacts["media_inventory"], inputs)
    validate_resolve_execution_request(artifacts["request"], artifacts["bound_edit_plan"], handoff, artifacts["media_inventory"], inputs)
    validate_resolve_execution_receipt(artifacts["receipt"], artifacts["request"], artifacts["bound_edit_plan"], handoff, artifacts["media_inventory"], inputs)
    updated = copy.deepcopy(manifest)
    phase18a_status = "verified" if artifacts["receipt"].get("status") == "executed_verified" else "pending"
    updated["stages"]["phase18a"] = _stage(phase18a_status, [_artifact(updated["run_id"], artifacts["media_inventory"], "resolve_media_inventory", "phase18"), _artifact(updated["run_id"], artifacts["bound_edit_plan"], "bound_resolve_edit_plan", "phase18"), _artifact(updated["run_id"], artifacts["request"], "resolve_execution_request", "phase18"), _artifact(updated["run_id"], artifacts["receipt"], "resolve_execution_receipt", "phase18")], evidence_context=("test_only" if updated["execution_context"] == "test_only" else "production_readback") if phase18a_status == "verified" else "pending_review")
    updated["trust_chain"].update({"resolve_media_inventory_sha256": artifacts["media_inventory"]["resolve_media_inventory_sha256"], "bound_resolve_edit_plan_sha256": artifacts["bound_edit_plan"]["bound_resolve_edit_plan_sha256"], "resolve_execution_request_sha256": artifacts["request"]["resolve_execution_request_sha256"], "resolve_execution_receipt_sha256": artifacts["receipt"]["resolve_execution_receipt_sha256"]})
    if artifacts["receipt"].get("status") != "executed_verified": updated["gaps"] = [_gap("phase18a-live-readback-pending", "phase18a", "Phase 18A is not executed_verified; later phases cannot claim completion")]
    return _recompute_manifest(updated)


PHASE18A_ARTIFACT_KINDS = ("resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt")


def _validate_phase18a_context_parity(manifest: dict[str, Any], media_inventory: dict[str, Any]) -> None:
    """Require exact execution-context parity between the run and its media inventory."""
    expected = {"production": "production", "test_only": "synthetic_test"}.get(manifest["execution_context"])
    if expected is None:
        raise BlueprintError("invalid production run execution_context")
    if media_inventory.get("use_context") != expected:
        raise BlueprintError(f"Phase 18A context parity: execution_context={manifest['execution_context']} requires media inventory use_context={expected}")


def build_phase18a_live_handoff(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build the read-only Phase 18A live execution handoff from the pending dry-run bundle.

    The handoff binds run id, manifest SHA, the four artifact SHAs, original and
    duplicate identity, the assembly steps, and the guarded approval policy.  It
    never generates, accepts, or persists a confirm token, never calls Resolve,
    and never mutates the manifest.
    """
    validate_production_run_manifest(manifest)
    if manifest["next_action"] != "attach_phase18a_execution_artifacts":
        raise BlueprintError("Phase 18A live handoff requires the exact attach_phase18a_execution_artifacts boundary")
    media = _attached(manifest, "phase18a", "resolve_media_inventory")
    bound = _attached(manifest, "phase18a", "bound_resolve_edit_plan")
    request = _attached(manifest, "phase18a", "resolve_execution_request")
    receipt = _attached(manifest, "phase18a", "resolve_execution_receipt")
    if {row["artifact_kind"] for row in _attached_rows(manifest, "phase18a")} != set(PHASE18A_ARTIFACT_KINDS):
        raise BlueprintError("Phase 18A live handoff requires exactly one attached artifact of each Phase 18A kind")
    if receipt.get("status") != "dry_run_verified":
        raise BlueprintError("Phase 18A live handoff requires the current dry_run_verified non-live receipt")
    _validate_phase18a_context_parity(manifest, media)
    inputs = _phase17_inputs_from_manifest(manifest)
    handoff = _attached(manifest, "phase17_handoff", "phase17_execution_handoff")
    from .resolve_execution import validate_resolve_media_inventory, validate_bound_resolve_edit_plan, validate_resolve_execution_request, validate_resolve_execution_receipt
    validate_resolve_media_inventory(media, handoff, inputs)
    validate_bound_resolve_edit_plan(bound, handoff, media, inputs)
    validate_resolve_execution_request(request, bound, handoff, media, inputs)
    validate_resolve_execution_receipt(receipt, request, bound, handoff, media, inputs)
    policy = copy.deepcopy(request["approval_policy"])
    if policy.get("human_approval_required") is not True or policy.get("ephemeral_confirm_token_required_at_execution") is not True or policy.get("confirm_token_persisted") is not False:
        raise BlueprintError("Phase 18A live handoff approval policy is not the guarded human-confirmation policy")
    return {
        "schema_version": 1,
        "kind": "phase18a_live_execution_handoff",
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest["production_run_manifest_sha256"],
        "execution_context": manifest["execution_context"],
        "use_context": media["use_context"],
        "resolve_media_inventory_sha256": media["resolve_media_inventory_sha256"],
        "bound_resolve_edit_plan_sha256": bound["bound_resolve_edit_plan_sha256"],
        "resolve_execution_request_sha256": request["resolve_execution_request_sha256"],
        "resolve_execution_receipt_sha256": receipt["resolve_execution_receipt_sha256"],
        "original_timeline_id": request["original_timeline_id"],
        "original_timeline_name": media["original_timeline"]["timeline_name"],
        "duplicate_timeline_id": request["duplicate_timeline_id"],
        "duplicate_timeline_name": media["duplicate_timeline"]["timeline_name"],
        "request_steps": copy.deepcopy(request["steps"]),
        "approval_policy": policy,
        "requires_explicit_human_confirmation": True,
        "ephemeral_confirm_token_required": True,
        "confirm_token_persisted": False,
        "live_executor": "davinci-resolve-pro",
    }


def import_phase18a_live_execution_result(manifest: dict[str, Any], result_bundle: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Import the Phase 18A executed_verified result on top of the pending dry-run bundle.

    Only the receipt may change: media inventory, bound plan and request must be
    canonical-identical to the attached pending bundle, and the receipt must pass
    the existing live receipt validator.  Delegates to attach_phase18a_artifacts
    and never mutates the input manifest or bundle.
    """
    validate_production_run_manifest(manifest)
    required = {"media_inventory", "bound_edit_plan", "request", "receipt"}
    if not isinstance(result_bundle, dict) or set(result_bundle) != required:
        raise BlueprintError("Phase 18A live import requires a closed media inventory, bound plan, request, and receipt bundle")
    if manifest["next_action"] != "attach_phase18a_execution_artifacts":
        raise BlueprintError("Phase 18A live import requires the exact attach_phase18a_execution_artifacts boundary")
    if not _attached_rows(manifest, "phase18a"):
        raise BlueprintError("Phase 18A live import is an early call; no pending dry-run bundle is attached")
    media = _attached(manifest, "phase18a", "resolve_media_inventory")
    bound = _attached(manifest, "phase18a", "bound_resolve_edit_plan")
    request = _attached(manifest, "phase18a", "resolve_execution_request")
    receipt = _attached(manifest, "phase18a", "resolve_execution_receipt")
    if receipt.get("status") == "executed_verified":
        raise BlueprintError("Phase 18A is already imported as executed_verified; repeat verified import is rejected")
    if receipt.get("status") != "dry_run_verified":
        raise BlueprintError("Phase 18A live import requires the pending dry_run_verified foundation")
    _validate_phase18a_context_parity(manifest, media)
    for key, attached_value in (("media_inventory", media), ("bound_edit_plan", bound), ("request", request)):
        if canonical_sha256(result_bundle[key]) != canonical_sha256(attached_value):
            raise BlueprintError(f"Phase 18A live import {key} is not canonical-identical to the pending dry-run bundle")
    incoming_receipt = result_bundle["receipt"]
    if not isinstance(incoming_receipt, dict) or incoming_receipt.get("status") != "executed_verified":
        raise BlueprintError("Phase 18A live import requires an executed_verified receipt; failed/pending/dry-run receipts are not completion")
    inputs = _phase17_inputs_from_manifest(manifest)
    handoff = _attached(manifest, "phase17_handoff", "phase17_execution_handoff")
    from .resolve_execution import validate_resolve_media_inventory, validate_bound_resolve_edit_plan, validate_resolve_execution_request, validate_resolve_execution_receipt
    validate_resolve_media_inventory(result_bundle["media_inventory"], handoff, inputs)
    validate_bound_resolve_edit_plan(result_bundle["bound_edit_plan"], handoff, result_bundle["media_inventory"], inputs)
    validate_resolve_execution_request(result_bundle["request"], result_bundle["bound_edit_plan"], handoff, result_bundle["media_inventory"], inputs)
    validate_resolve_execution_receipt(incoming_receipt, result_bundle["request"], result_bundle["bound_edit_plan"], handoff, result_bundle["media_inventory"], inputs)
    return attach_phase18a_artifacts(manifest, result_bundle)


def _phase18a_context(manifest: dict[str, Any]) -> dict[str, Any]:
    inputs = _phase17_inputs_from_manifest(manifest)
    handoff = _parse_artifact(next(row for row in manifest["stages"]["phase17_handoff"]["artifacts"] if row["artifact_kind"] == "phase17_execution_handoff"), manifest["run_id"])
    media = _parse_artifact(next(row for row in manifest["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_media_inventory"), manifest["run_id"])
    bound = _parse_artifact(next(row for row in manifest["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "bound_resolve_edit_plan"), manifest["run_id"])
    request = _parse_artifact(next(row for row in manifest["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_request"), manifest["run_id"])
    receipt = _parse_artifact(next(row for row in manifest["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_receipt"), manifest["run_id"])
    return {"executed_receipt": receipt, "request": request, "bound": bound, "inventory": media, "handoff": handoff, "phase17": inputs}


def attach_phase18b1_artifacts(manifest: dict[str, Any], artifacts: dict[str, Any]) -> dict[str, Any]:
    """Validate B1 with its complete artifacts; pending caption generation stays pending."""
    required = {"audio_evidence_manifest", "caption_plan", "finishing_plan", "approval_bundle", "request", "receipt"}
    if not isinstance(artifacts, dict) or set(artifacts) != required: raise BlueprintError("B1 attachment requires the complete evidence/plan/request/receipt bundle")
    if manifest["stages"]["phase18a"]["status"] != "verified": raise BlueprintError("B1 requires executed_verified Phase 18A")
    from .audio_caption_execution import validate_audio_evidence_manifest, validate_caption_plan, validate_audio_finishing_plan, validate_audio_caption_execution_request, validate_audio_caption_execution_receipt
    context = _phase18a_context(manifest); evidence = artifacts["audio_evidence_manifest"]
    validate_audio_evidence_manifest(evidence, context)
    caption = artifacts["caption_plan"]; finishing = artifacts["finishing_plan"]; approval = artifacts["approval_bundle"]
    if caption is not None: validate_caption_plan(caption, context, evidence)
    if finishing is not None: validate_audio_finishing_plan(finishing, context, evidence)
    _phase18b1_approval_subject(context, artifacts["request"], caption=caption, finishing=finishing, approval=approval)
    validate_audio_caption_execution_request(artifacts["request"], context, evidence, caption, finishing, approval)
    validate_audio_caption_execution_receipt(artifacts["receipt"], artifacts["request"], context, evidence, caption, finishing, approval)
    updated = copy.deepcopy(manifest)
    rows = [_artifact(updated["run_id"], evidence, "audio_evidence_manifest", "phase18")]
    for value, kind in ((caption, "caption_plan"), (finishing, "audio_finishing_plan"), (approval, "audio_approval_bundle")):
        if value is not None: rows.append(_artifact(updated["run_id"], value, kind, "phase18"))
    rows.extend((_artifact(updated["run_id"], artifacts["request"], "audio_caption_execution_request", "phase18"), _artifact(updated["run_id"], artifacts["receipt"], "audio_caption_execution_receipt", "phase18")))
    status = "verified" if artifacts["receipt"].get("status") in {"applied_verified", "reviewed_no_change_verified"} else "pending"
    updated["stages"]["audio_captions"] = _stage(status, rows, evidence_context=("test_only" if updated["execution_context"] == "test_only" else "production_readback") if status == "verified" else "pending_review")
    updated["trust_chain"].update({"audio_evidence_manifest_sha256": evidence["audio_evidence_manifest_sha256"], "caption_plan_sha256": caption["caption_plan_sha256"] if caption else None, "audio_execution_request_sha256": artifacts["request"]["audio_caption_execution_request_sha256"], "audio_execution_receipt_sha256": artifacts["receipt"]["audio_caption_execution_receipt_sha256"]})
    if status != "verified": updated["gaps"] = [_gap("audio-caption-review-pending", "audio_captions", "B1 receipt is dry-run, generated-pending-review, or failed")]
    return _recompute_manifest(updated)


def attach_phase18b2_artifacts(manifest: dict[str, Any], artifacts: dict[str, Any]) -> dict[str, Any]:
    """Validate the B2 bundle while preserving its local pending boundary."""
    required = {"style_card", "grade_plan", "grade_request", "grade_receipt", "qc"}
    if not isinstance(artifacts, dict) or set(artifacts) != required: raise BlueprintError("B2 attachment requires style, grade, execution, and QC artifacts")
    if manifest["stages"]["phase18a"]["status"] != "verified": raise BlueprintError("B2 requires executed_verified Phase 18A")
    from .style_hdr_qc_delivery import validate_style_card, validate_hdr_grade_plan, validate_grade_execution_request, validate_grade_execution_receipt, validate_visual_qc_receipt
    context = _phase18a_context(manifest)
    validate_style_card(artifacts["style_card"], context)
    validate_hdr_grade_plan(artifacts["grade_plan"], context, artifacts["style_card"])
    validate_grade_execution_request(artifacts["grade_request"], context, artifacts["grade_plan"], artifacts["style_card"])
    validate_grade_execution_receipt(artifacts["grade_receipt"], context, artifacts["grade_request"], artifacts["grade_plan"], artifacts["style_card"])
    validate_visual_qc_receipt(artifacts["qc"], context, artifacts["grade_plan"], artifacts["style_card"], artifacts["grade_receipt"], artifacts["grade_request"])
    updated = copy.deepcopy(manifest)
    rows = [_artifact(updated["run_id"], artifacts[key], kind, "phase18") for key, kind in (("style_card", "style_card"), ("grade_plan", "hdr_grade_plan"), ("grade_request", "grade_execution_request"), ("grade_receipt", "grade_execution_receipt"), ("qc", "visual_qc_receipt"))]
    b2_status = "verified" if artifacts["qc"].get("status") == "verified" and artifacts["grade_receipt"].get("status") == "executed_verified" else "pending"
    updated["stages"]["style_hdr_qc"] = _stage(b2_status, rows, evidence_context=_derived_evidence_context(updated, b2_status, True))
    updated["trust_chain"].update({"style_card_sha256": artifacts["style_card"]["style_card_sha256"], "hdr_grade_plan_sha256": artifacts["grade_plan"]["hdr_grade_plan_sha256"], "grade_execution_request_sha256": artifacts["grade_request"]["grade_execution_request_sha256"], "grade_execution_receipt_sha256": artifacts["grade_receipt"]["grade_execution_receipt_sha256"], "visual_qc_receipt_sha256": artifacts["qc"]["visual_qc_receipt_sha256"]})
    updated["gaps"] = [] if updated["stages"]["style_hdr_qc"]["status"] == "verified" else [_gap("b2-visual-or-live-review-pending", "style_hdr_qc", "B2 local contract has no verified live grade/readback and visual commit")]
    return _recompute_manifest(updated)


def attach_phase18b2_delivery_artifacts(manifest: dict[str, Any], artifacts: dict[str, Any]) -> dict[str, Any]:
    """Attach and replay a complete deferred or live-verified delivery contract."""
    required = {"profile", "grade_plan", "style_card", "grade_execution", "grade_request", "qc", "request", "receipt"}
    if not isinstance(artifacts, dict) or set(artifacts) != required: raise BlueprintError("delivery attachment requires profile, grade, QC, request, and receipt artifacts")
    if manifest["stages"]["phase18a"]["status"] != "verified": raise BlueprintError("delivery requires verified Phase 18A evidence")
    from .style_hdr_qc_delivery import validate_delivery_profile, validate_delivery_execution_request, validate_delivery_execution_receipt, validate_hdr_grade_plan, validate_style_card, validate_grade_execution_request, validate_grade_execution_receipt, validate_visual_qc_receipt
    context = _phase18a_context(manifest)
    validate_delivery_profile(artifacts["profile"], context)
    validate_style_card(artifacts["style_card"], context); validate_hdr_grade_plan(artifacts["grade_plan"], context, artifacts["style_card"])
    validate_grade_execution_request(artifacts["grade_request"], context, artifacts["grade_plan"], artifacts["style_card"]); validate_grade_execution_receipt(artifacts["grade_execution"], context, artifacts["grade_request"], artifacts["grade_plan"], artifacts["style_card"])
    validate_visual_qc_receipt(artifacts["qc"], context, artifacts["grade_plan"], artifacts["style_card"], artifacts["grade_execution"], artifacts["grade_request"])
    validate_delivery_execution_request(artifacts["request"], context, artifacts["profile"], artifacts["grade_plan"], artifacts["qc"], artifacts["style_card"], artifacts["grade_execution"], artifacts["grade_request"])
    validate_delivery_execution_receipt(artifacts["receipt"], context, artifacts["request"], artifacts["profile"], artifacts["grade_plan"], artifacts["qc"], artifacts["style_card"], artifacts["grade_execution"], artifacts["grade_request"])
    if artifacts["receipt"].get("status") not in {"dry_run", "pending", "failed", "verified"}: raise BlueprintError("delivery receipt status is invalid")
    updated = copy.deepcopy(manifest)
    rows = [_artifact(updated["run_id"], artifacts[key], kind, "phase18") for key, kind in (("profile", "delivery_profile"), ("request", "delivery_execution_request"), ("receipt", "delivery_execution_receipt"))]
    status = {"dry_run": "dry_run", "pending": "pending", "failed": "failed", "verified": "verified"}[artifacts["receipt"]["status"]]
    gaps = [] if status == "verified" else [_gap("delivery-live-deferred", "delivery", "Delivery render/readback or QC is still incomplete")]
    updated["stages"]["delivery"] = _stage(status, rows, gaps, evidence_context=_derived_evidence_context(updated, status, True))
    updated["trust_chain"].update({"delivery_profile_sha256": artifacts["profile"]["delivery_profile_sha256"], "delivery_execution_request_sha256": artifacts["request"]["delivery_execution_request_sha256"], "delivery_execution_receipt_sha256": artifacts["receipt"]["delivery_execution_receipt_sha256"]})
    return _recompute_manifest(updated)


def record_approval(manifest: dict[str, Any], gate: str, *, approved: bool, actor: str = "human") -> dict[str, Any]:
    if actor != "human" or not isinstance(gate, str) or gate not in route(manifest["mode"], manifest["production_profile"])["approval_gates"]: raise BlueprintError("only a legal human route approval is accepted")
    validate_production_run_manifest(manifest)
    current_action = manifest["next_action"]
    if approved:
        if current_action != f"await_approval:{gate}":
            raise BlueprintError("approval must target the exact current route gate")
    elif not _latest_approval(manifest, gate):
        raise BlueprintError("revocation must target a currently effective approved gate")
    updated = copy.deepcopy(manifest); history = updated["approval_history"]
    previous = history[-1]["entry_sha256"] if history else "0" * 64
    row = {"sequence": len(history) + 1, "run_id": updated["run_id"], "route_sha256": updated["route_sha256"], "gate": gate, "actor": actor, "approved": approved, "blueprint_sha256": updated["trust_chain"]["blueprint_sha256"], "previous_entry_sha256": previous, "entry_sha256": "0" * 64}
    row["entry_sha256"] = canonical_sha256(_unsigned(row, "entry_sha256")); history.append(row)
    if approved: _promote_after_approval(updated, gate)
    return _recompute_manifest(updated)


def save_checkpoint(manifest: dict[str, Any]) -> dict[str, Any]:
    validate_production_run_manifest(manifest)
    updated = copy.deepcopy(manifest); history = updated["checkpoint_history"]
    previous = history[-1]["entry_sha256"] if history else "0" * 64
    projection = _checkpoint_projection(updated); projection_json = _canonical(projection)
    row = {"sequence": len(history) + 1, "run_id": updated["run_id"], "route_sha256": updated["route_sha256"], "blueprint_sha256": updated["trust_chain"]["blueprint_sha256"], "stage": updated["current_stage"], "status": updated["stages"].get(updated["current_stage"], {"status": "pending"}).get("status", "pending"), "next_action": updated["next_action"], "manifest_projection_json": projection_json, "manifest_projection_sha256": canonical_sha256(projection), "previous_entry_sha256": previous, "entry_sha256": "0" * 64}
    row["entry_sha256"] = canonical_sha256(_unsigned(row, "entry_sha256")); history.append(row)
    return _recompute_manifest(updated)


def next_action(manifest: dict[str, Any]) -> str:
    validate_production_run_manifest(manifest)
    return manifest["next_action"]


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Phase 19 local production run manifest"); sub = parser.add_subparsers(dest="command", required=True)
    resume = sub.add_parser("resume"); resume.add_argument("manifest")
    nxt = sub.add_parser("next-action"); nxt.add_argument("manifest")
    args = parser.parse_args()
    manifest = resume_production_run(args.manifest)
    if args.command == "next-action": print(manifest["next_action"])
    else: print(_canonical(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())


__all__ = ["create_production_run", "resume_production_run", "save_production_run", "validate_production_run_manifest", "attach_stage_artifacts", "attach_transcript_artifact", "candidate_review_plan", "normalize_phase17_review_bundle", "attach_phase17_review", "build_phase18a_bootstrap_handoff", "build_phase18a_duplicate_handoff", "prepare_phase18a_from_live_bootstrap", "prepare_phase18a_dry_run", "attach_phase18a_artifacts", "build_phase18a_live_handoff", "import_phase18a_live_execution_result", "attach_phase18b1_artifacts", "attach_phase18b2_artifacts", "attach_phase18b2_delivery_artifacts", "record_approval", "save_checkpoint", "next_action"]
