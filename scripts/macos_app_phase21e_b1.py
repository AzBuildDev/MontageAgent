"""Pure Phase 21E-B1 validation and workbench projection.

This module owns no paths, no manifest persistence, and no command dispatch.
It validates a complete Phase 18B1 bundle against a production-run manifest
through the existing Phase 19 adapter (`production_run.attach_phase18b1_artifacts`)
and projects a compact, typed workbench.  The workbench never contains raw
artifact JSON, vendor response JSON, or confirm tokens, and it never turns a
self-hash or `heard_audio=False` into a claim that audio was actually listened
to or that the user already approved inside the app.
"""
from __future__ import annotations

from typing import Any

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.production_run import attach_phase18b1_artifacts

BUNDLE_KEYS = frozenset({
    "audio_evidence_manifest",
    "caption_plan",
    "finishing_plan",
    "approval_bundle",
    "request",
    "receipt",
})
FORBIDDEN_WORKBENCH_KEYS = frozenset({"artifact_json", "response_json", "confirm_token"})
WORKBENCH_KIND = "phase18b1_bundle"


def _assert_no_forbidden_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_WORKBENCH_KEYS:
                raise BlueprintError(f"workbench must not expose {key}")
            _assert_no_forbidden_keys(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_forbidden_keys(item)


def _project_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "audio_evidence_manifest_sha256": evidence["audio_evidence_manifest_sha256"],
        "origin": evidence["audio_origin"],
        "review_status": evidence["review"]["status"],
        "heard_audio": evidence["review"]["heard_audio"],
        "language": evidence["language"],
        "timeline": {
            "fps": evidence["timeline"]["fps"],
            "start_frame": evidence["timeline"]["start_frame"],
            "end_frame": evidence["timeline"]["end_frame"],
        },
        "cue_count": len(evidence["cues"]),
    }


def _project_caption(caption: dict[str, Any] | None) -> dict[str, Any] | None:
    if caption is None:
        return None
    return {
        "caption_plan_sha256": caption["caption_plan_sha256"],
        "format": caption["format"],
        "profile": caption["profile"],
        "style": caption["style"],
        "safe_area": caption["safe_area"],
        "line_break_policy": caption["line_break_policy"],
        "cues": [
            {
                "cue_id": cue["cue_id"],
                "order": cue["order"],
                "start": cue["start_frame"],
                "end": cue["end_frame"],
                "text": cue["text"],
                "text_sha": cue["cue_text_sha256"],
            }
            for cue in caption["cues"]
        ],
    }


def _compact_measurement(measurement: dict[str, Any] | None) -> dict[str, Any] | None:
    if measurement is None:
        return None
    return {
        "measurement_sha256": measurement["measurement_sha256"],
        "raw_report_sha256": measurement["raw_report_sha256"],
        "loudness": measurement["loudness"],
        "peak": measurement["peak"],
    }


def _project_finishing(finishing: dict[str, Any] | None) -> dict[str, Any] | None:
    if finishing is None:
        return None
    return {
        "audio_finishing_plan_sha256": finishing["audio_finishing_plan_sha256"],
        "status": finishing["status"],
        "profile": finishing["profile"],
        "targets": [
            {
                "track_type": target["track_type"],
                "track_index": target["track_index"],
                "item_index": target["item_index"],
                "timeline_item_id": target["timeline_item_id"],
                "media_pool_item_id": target["media_pool_item_id"],
            }
            for target in finishing["targets"]
        ],
        "operations": [
            {"timeline_item_id": operation["timeline_item_id"], "properties": operation["properties"]}
            for operation in finishing["operations"]
        ],
        "measurement": _compact_measurement(finishing["measurement"]),
        "loudness_target": finishing["loudness_target"],
        "peak_target": finishing["peak_target"],
    }


def _project_approval(approval: dict[str, Any] | None) -> dict[str, Any] | None:
    if approval is None:
        return None
    return {
        "approval_bundle_sha256": approval["approval_bundle_sha256"],
        "subject_kind": approval["subject_kind"],
        "subject_sha256": approval["subject_sha256"],
    }


def _project_request(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "audio_caption_execution_request_sha256": request["audio_caption_execution_request_sha256"],
        "steps": [
            {
                "sequence": step["sequence"],
                "tool": step["tool"],
                "action": step["action"],
                "readback_required": step["readback_required"],
            }
            for step in request["steps"]
        ],
        "custom_caption_delivery": request["custom_caption_delivery"],
        "external_actions": request["external_actions"],
    }


def _project_sidecar(sidecar: dict[str, Any] | None) -> dict[str, Any] | None:
    if sidecar is None:
        return None
    return {
        "path": sidecar["path"],
        "format": sidecar["format"],
        "sha256": sidecar["sha256"],
        "size": sidecar["size"],
        "cue_count": sidecar["cue_count"],
        "resolve_insertion": sidecar["resolve_insertion"],
        "sidecar_receipt_sha256": sidecar["sidecar_receipt_sha256"],
    }


def _project_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "audio_caption_execution_receipt_sha256": receipt["audio_caption_execution_receipt_sha256"],
        "evidence_origin": receipt["evidence_origin"],
        "sidecar_present": receipt["sidecar_present"],
        "sidecar": _project_sidecar(receipt["sidecar_receipt"]),
        "failure_reason": receipt["failure_reason"],
        "failed_step": receipt["failed_step_sequence"],
        "failed_action": receipt["failed_action"],
    }


def phase18b1_import_ready(updated: Any, bundle: Any) -> bool:
    """True only when a live-origin applied receipt left captions verified.

    Fails closed on malformed inputs, any other receipt status, or a receipt
    that does not originate from the live DaVinci Resolve execution path.
    """
    if not isinstance(updated, dict) or not isinstance(bundle, dict):
        return False
    stage = updated.get("stages", {}).get("audio_captions")
    receipt = bundle.get("receipt")
    if not isinstance(stage, dict) or not isinstance(receipt, dict):
        return False
    return (
        stage.get("status") == "verified"
        and receipt.get("status") in {"applied_verified", "reviewed_no_change_verified"}
        and receipt.get("evidence_origin") == "davinci_resolve_pro_live"
    )


def _workbench(updated: dict[str, Any], bundle: dict[str, Any]) -> dict[str, Any]:
    evidence = bundle["audio_evidence_manifest"]
    request = bundle["request"]
    receipt = bundle["receipt"]
    return {
        "kind": WORKBENCH_KIND,
        "bundle_sha256": canonical_sha256(bundle),
        "import_ready": phase18b1_import_ready(updated, bundle),
        "resulting_stage_status": updated["stages"]["audio_captions"]["status"],
        "receipt_status": receipt["status"],
        "execution_mode": request["mode"],
        "resulting_manifest_sha256": updated["production_run_manifest_sha256"],
        "evidence": _project_evidence(evidence),
        "caption": _project_caption(bundle["caption_plan"]),
        "finishing": _project_finishing(bundle["finishing_plan"]),
        "approval": _project_approval(bundle["approval_bundle"]),
        "request": _project_request(request),
        "receipt": _project_receipt(receipt),
    }


def validate_and_project_phase18b1(manifest: dict[str, Any], bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the bundle against the manifest and project the compact workbench.

    Returns ``(updated_manifest, workbench)``.  The replay is fully in memory:
    nothing is saved and neither input is mutated.  Invalid bundles raise
    ``BlueprintError`` from the Phase 19 adapter validation.
    """
    if not isinstance(bundle, dict) or set(bundle) != BUNDLE_KEYS:
        raise BlueprintError(
            "Phase 18B1 bundle must contain exactly audio_evidence_manifest, caption_plan, "
            "finishing_plan, approval_bundle, request, and receipt"
        )
    updated = attach_phase18b1_artifacts(manifest, bundle)
    workbench = _workbench(updated, bundle)
    _assert_no_forbidden_keys(workbench)
    return updated, workbench


__all__ = [
    "BUNDLE_KEYS",
    "FORBIDDEN_WORKBENCH_KEYS",
    "WORKBENCH_KIND",
    "validate_and_project_phase18b1",
    "phase18b1_import_ready",
]
