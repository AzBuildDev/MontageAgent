"""Pure Phase 21E delivery validation and workbench projection.

This module owns no paths, no manifest persistence, and no command dispatch.
It validates a complete Phase 18B2 delivery bundle against a production-run
manifest through the existing Phase 19 adapter
(`production_run.attach_phase18b2_delivery_artifacts`) and projects a compact,
typed workbench.  The workbench never contains raw artifact JSON, vendor
response JSON, or confirm tokens.  A verified claim is exposed only when the
validated receipt contains the complete live render and deliverable-QC chain.
"""
from __future__ import annotations

import copy
import json
from typing import Any

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.production_run import attach_phase18b2_delivery_artifacts

BUNDLE_KEYS = frozenset({
    "profile",
    "grade_plan",
    "style_card",
    "grade_execution",
    "grade_request",
    "qc",
    "request",
    "receipt",
})
FORBIDDEN_WORKBENCH_KEYS = frozenset({"artifact_json", "response_json", "confirm_token"})
WORKBENCH_KIND = "phase18b2_delivery_bundle"

_RENDER_START_ACTIONS = frozenset({"start", "start_render", "render_start", "safe_execute_delivery"})


def _is_render_start(step: Any) -> bool:
    """True only for a render-tool step that starts a render (render.start)."""
    return (
        isinstance(step, dict)
        and step.get("tool") == "render"
        and step.get("action") in _RENDER_START_ACTIONS
    )


def _assert_no_forbidden_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_WORKBENCH_KEYS:
                raise BlueprintError(f"workbench must not expose {key}")
            _assert_no_forbidden_keys(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_forbidden_keys(item)


def delivery_import_ready(updated: Any, bundle: Any) -> bool:
    """True for a valid deferred handoff or a fully verified live delivery."""
    if not isinstance(updated, dict) or not isinstance(bundle, dict):
        return False
    receipt = bundle.get("receipt")
    if not isinstance(receipt, dict):
        return False
    if receipt.get("status") == "verified":
        return updated.get("next_action") == "complete" and receipt.get("evidence_origin") == "davinci_resolve_live"
    return updated.get("next_action") == "await_delivery_readback" and receipt.get("status") in {"dry_run", "pending"}


def _project_profile(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivery_profile_sha256": profile["delivery_profile_sha256"],
        "status": profile["status"],
        "output_root": profile["output_root"],
        "container": profile["container"],
        "codec": profile["codec"],
        "resolution": copy.deepcopy(profile["resolution"]),
        "fps": copy.deepcopy(profile["fps"]),
        "color_space": profile["color_space"],
        "hdr_metadata": copy.deepcopy(profile["hdr_metadata"]),
        "variants": [
            {
                "variant_id": variant["variant_id"],
                "filename": variant["filename"],
                "language": variant["language"],
            }
            for variant in profile["variants"]
        ],
    }


def _project_approval(profile: dict[str, Any]) -> dict[str, Any] | None:
    approval = profile["approval_bundle"]
    if approval is None:
        return None
    return {
        "present": True,
        "approval_bundle_sha256": approval["approval_bundle_sha256"],
        "subject_kind": approval["subject_kind"],
        "subject_sha256": approval["subject_sha256"],
    }


def _project_dependency(envelope: dict[str, Any] | None) -> dict[str, Any]:
    if envelope is None:
        return {"present": False, "artifact_sha256": None}
    return {"present": True, "artifact_sha256": envelope["artifact_sha256"]}


def _project_dependencies(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "audio_evidence_manifest": _project_dependency(profile["audio_evidence_manifest"]),
        "caption_plan": _project_dependency(profile["caption_plan"]),
    }


def _project_request(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivery_execution_request_sha256": request["delivery_execution_request_sha256"],
        "mode": request["mode"],
        "steps": [
            {"sequence": step["sequence"], "tool": step["tool"], "action": step["action"]}
            for step in request["steps"]
        ],
        "contains_render_start": any(_is_render_start(step) for step in request["steps"]),
    }


def _project_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    output_files = []
    for row in receipt["responses"]:
        if row["action"] != "safe_execute_delivery":
            continue
        response = json.loads(row["response_json"])
        output_files.append({"path": response["output_path"], "size": response["output_size"], "mtime_ns": response["output_mtime_ns"]})
    return {
        "delivery_execution_receipt_sha256": receipt["delivery_execution_receipt_sha256"],
        "status": receipt["status"],
        "mode": receipt["mode"],
        "evidence_origin": receipt["evidence_origin"],
        "response_count": len(receipt["responses"]),
        "output_files": output_files,
        "failure_reason": receipt["failure_reason"],
        "failed_step_sequence": receipt["failed_step_sequence"],
        "failed_action": receipt["failed_action"],
    }


def _workbench(updated: dict[str, Any], bundle: dict[str, Any]) -> dict[str, Any]:
    profile = bundle["profile"]
    return {
        "kind": WORKBENCH_KIND,
        "bundle_sha256": canonical_sha256(bundle),
        "import_ready": delivery_import_ready(updated, bundle),
        "resulting_stage_status": updated["stages"]["delivery"]["status"],
        "resulting_manifest_sha256": updated["production_run_manifest_sha256"],
        "profile": _project_profile(profile),
        "approval": _project_approval(profile),
        "dependencies": _project_dependencies(profile),
        "request": _project_request(bundle["request"]),
        "receipt": _project_receipt(bundle["receipt"]),
        "key_shas": {
            "delivery_profile_sha256": profile["delivery_profile_sha256"],
            "delivery_execution_request_sha256": bundle["request"]["delivery_execution_request_sha256"],
            "delivery_execution_receipt_sha256": bundle["receipt"]["delivery_execution_receipt_sha256"],
            "hdr_grade_plan_sha256": bundle["grade_plan"]["hdr_grade_plan_sha256"],
            "style_card_sha256": bundle["style_card"]["style_card_sha256"],
            "grade_execution_request_sha256": bundle["grade_request"]["grade_execution_request_sha256"],
            "grade_execution_receipt_sha256": bundle["grade_execution"]["grade_execution_receipt_sha256"],
            "visual_qc_receipt_sha256": bundle["qc"]["visual_qc_receipt_sha256"],
        },
    }


def validate_and_project_delivery(manifest: dict[str, Any], bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the delivery bundle against the manifest and project the workbench.

    Returns ``(updated_manifest, workbench)``.  The replay is fully in memory:
    nothing is saved and neither input is mutated.  Invalid bundles raise
    ``BlueprintError`` from the Phase 19 adapter validation.
    """
    if not isinstance(bundle, dict) or set(bundle) != BUNDLE_KEYS:
        raise BlueprintError(
            "delivery bundle must contain exactly profile, grade_plan, style_card, "
            "grade_execution, grade_request, qc, request, and receipt"
        )
    updated = attach_phase18b2_delivery_artifacts(manifest, bundle)
    workbench = _workbench(updated, bundle)
    _assert_no_forbidden_keys(workbench)
    return updated, workbench


__all__ = [
    "BUNDLE_KEYS",
    "FORBIDDEN_WORKBENCH_KEYS",
    "WORKBENCH_KIND",
    "validate_and_project_delivery",
    "delivery_import_ready",
]
