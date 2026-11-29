"""Phase 21E-B2 pure bridge: validate a Phase 18B2 bundle and project it.

This module is a read-only adapter around the existing Phase 19 attachment
boundary.  It never saves anything, never mutates its inputs, never touches the
database or source media, and never calls Resolve.  Validation is delegated
wholesale to `attach_phase18b2_artifacts`; the returned updated manifest is
that function's canonical result.

The workbench is a compact, typed projection of the five B2 artifacts intended
for typed clients.  It never embeds raw `artifact_json`/`response_json`
payloads, never fabricates a human review from frame display or self-hashes,
and reports synthetic/pending provenance faithfully.

`import_ready` is fail-closed: the resulting `style_hdr_qc` stage must be
`verified`, the grade receipt `executed_verified` with a live
`davinci_resolve_pro_live` evidence origin, and the visual QC `verified`.
The local B2 builders explicitly refuse to mint an `executed_verified` grade
receipt or a verified QC without real live grade/readback evidence
(`style_hdr_qc_delivery.build_grade_execution_receipt` raises for
`executed_verified`, and the visual QC builder demotes to
`pending_visual_review`), and the validator rejects live-origin claims on any
locally-produced status, so every locally-produced legal bundle stays pending
and `import_ready` is `False` until a live executor supplies the artifacts.
"""
from __future__ import annotations

import copy
import json
from typing import Any

try:
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .production_run import attach_phase18b2_artifacts, validate_production_run_manifest
except ImportError:  # pragma: no cover
    from editing_blueprint import BlueprintError, canonical_sha256
    from production_run import attach_phase18b2_artifacts, validate_production_run_manifest

B2_BUNDLE_KEYS = {"style_card", "grade_plan", "grade_request", "grade_receipt", "qc"}
WORKBENCH_KIND = "phase18b2_workbench.v1"


def phase18b2_import_ready(updated_manifest: dict[str, Any], bundle: dict[str, Any]) -> bool:
    """True only when the projected B2 state is fully verified and importable.

    The quadruple condition is fail-closed: the resulting `style_hdr_qc`
    stage status must be `verified`, the grade receipt `executed_verified`
    with a live `davinci_resolve_pro_live` evidence origin, and the visual QC
    receipt `verified`.  Callers must supply a manifest produced by
    `attach_phase18b2_artifacts`; this predicate never re-validates artifacts.
    """
    if not isinstance(updated_manifest, dict) or not isinstance(bundle, dict):
        return False
    stage = (updated_manifest.get("stages") or {}).get("style_hdr_qc")
    if not isinstance(stage, dict) or stage.get("status") != "verified":
        return False
    receipt = bundle.get("grade_receipt")
    qc = bundle.get("qc")
    return (
        isinstance(receipt, dict)
        and receipt.get("status") == "executed_verified"
        and receipt.get("evidence_origin") == "davinci_resolve_pro_live"
        and isinstance(qc, dict)
        and qc.get("status") == "verified"
    )


def validate_and_project_phase18b2(
    manifest: dict[str, Any], bundle: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the B2 bundle via the existing attachment boundary and project it.

    Returns ``(updated_manifest, workbench)``.  Neither input is mutated and
    nothing is persisted.  Any contract or provenance violation raises
    ``BlueprintError``.
    """
    if not isinstance(manifest, dict):
        raise BlueprintError("production run manifest must be an object")
    if not isinstance(bundle, dict) or set(bundle) != B2_BUNDLE_KEYS:
        raise BlueprintError(
            "Phase 18B2 bundle must contain exactly style_card, grade_plan, "
            "grade_request, grade_receipt, and qc"
        )
    validate_production_run_manifest(manifest)
    updated = attach_phase18b2_artifacts(manifest, bundle)
    workbench = _project_workbench(updated, bundle)
    return updated, workbench


def _image_record(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    return {"path": value["path"], "sha256": value["sha256"], "size": value["size"]}


def _strict_review_compact(strict: dict[str, Any] | None) -> dict[str, Any]:
    """Typed projection of a validated strict review artifact (or its absence).

    The bridge only projects bundles that passed the attachment boundary, so a
    present ``strict`` already satisfies ``_strict_review_valid``.  Raw
    ``commit_receipt_json``/``quality_receipt_json`` payloads are never
    embedded; only the receipt SHAs and parsed statuses are exposed, along
    with the per-frame observations a user can cross-check.  The absent branch
    projects every field uniformly as nil (``observations`` as ``[]``).
    """
    if strict is None:
        return {
            "present": False,
            "origin": None,
            "reviewer": None,
            "commit_receipt_sha256": None,
            "commit_receipt_status": None,
            "quality_receipt_sha256": None,
            "quality_receipt_status": None,
            "observations": [],
            "random_spot_check": None,
            "strict_review_sha256": None,
        }
    return {
        "present": True,
        "origin": strict["origin"],
        "reviewer": strict["reviewer"],
        "commit_receipt_sha256": strict["commit_receipt_sha256"],
        "commit_receipt_status": json.loads(strict["commit_receipt_json"]).get("status"),
        "quality_receipt_sha256": strict["quality_receipt_sha256"],
        "quality_receipt_status": json.loads(strict["quality_receipt_json"]).get("status"),
        "observations": [
            {"frame_id": row["frame_id"], "observation": row["observation"]}
            for row in strict["observations"]
        ],
        "random_spot_check": strict["random_spot_check"],
        "strict_review_sha256": strict["strict_review_sha256"],
    }


def _project_workbench(updated: dict[str, Any], bundle: dict[str, Any]) -> dict[str, Any]:
    style = bundle["style_card"]
    plan = bundle["grade_plan"]
    request = bundle["grade_request"]
    receipt = bundle["grade_receipt"]
    qc = bundle["qc"]
    drx = plan["drx"]
    validation = plan.get("drx_validation")
    strict = qc.get("strict_review")
    strict_compact = _strict_review_compact(strict)

    workbench = {
        "kind": WORKBENCH_KIND,
        "bundle_sha256": canonical_sha256(bundle),
        "import_ready": phase18b2_import_ready(updated, bundle),
        "resulting_stage_status": updated["stages"]["style_hdr_qc"]["status"],
        "style": {
            "artifact_version": style["artifact_version"],
            "style_name": style["style_name"],
            "reference_source": {
                "kind": style["reference_source"]["kind"],
                "words": style["reference_source"]["words"],
                "image": _image_record(style["reference_source"]["image"]),
            },
            "reference_is_lut": style["interpretation"]["reference_is_lut"],
            "interpretation": {
                "mode": style["interpretation"]["mode"],
                "choices_recorded": style["interpretation"]["choices_recorded"],
            },
            "palette": copy.deepcopy(style["palette"]),
            "white_balance": copy.deepcopy(style["white_balance"]),
            "contrast_density": copy.deepcopy(style["contrast_density"]),
            "black_point": style["black_point"],
            "highlight_behavior": style["highlight_behavior"],
            "saturation": style["saturation"],
            "skin_handling": style["skin_handling"],
            "texture": style["texture"],
            "hdr_constraints": copy.deepcopy(style["hdr_constraints"]),
            "style_card_sha256": style["style_card_sha256"],
        },
        "grade": {
            "artifact_version": plan["artifact_version"],
            "status": plan["status"],
            "color_pipeline": copy.deepcopy(plan["color_pipeline"]),
            "recovery": copy.deepcopy(plan["recovery"]),
            "drx": {
                "path": drx["path"],
                "sha256": drx["sha256"],
                "size": drx["size"],
                "node_count": drx["node_count"],
                "node_roles": [node["role"] for node in drx["nodes"]],
            },
            "drx_validation": {
                "present": validation is not None,
                "tool": validation.get("tool") if validation is not None else None,
                "tool_version": validation.get("tool_version") if validation is not None else None,
                "validation_artifact_sha256": (
                    validation.get("validation_artifact_sha256") if validation is not None else None
                ),
            },
            "targets": copy.deepcopy(plan["targets"]),
            "technical_balance_steps": copy.deepcopy(plan["technical_balance_steps"]),
            "creative_steps": copy.deepcopy(plan["creative_steps"]),
            "dolby_vision": copy.deepcopy(plan["dolby_vision"]),
            "hdr_grade_plan_sha256": plan["hdr_grade_plan_sha256"],
        },
        "request": {
            "mode": request["mode"],
            "steps": [
                {"sequence": step["sequence"], "tool": step["tool"], "action": step["action"]}
                for step in request["steps"]
            ],
            "grade_execution_request_sha256": request["grade_execution_request_sha256"],
        },
        "grade_receipt": {
            "status": receipt["status"],
            "mode": receipt["mode"],
            "evidence_origin": receipt["evidence_origin"],
            "response_count": len(receipt["responses"]),
            "failure": {
                "failure_reason": receipt["failure_reason"],
                "failed_step_sequence": receipt["failed_step_sequence"],
                "failed_action": receipt["failed_action"],
            },
            "render_receipt_sha256": receipt["render_receipt_sha256"],
            "grade_execution_receipt_sha256": receipt["grade_execution_receipt_sha256"],
        },
        "qc": {
            "status": qc["status"],
            "frames": [
                {
                    "frame_id": frame["frame_id"],
                    "phase": frame["phase"],
                    "path": frame["path"],
                    "sha256": frame["sha256"],
                    "size": frame["size"],
                    "time_seconds": frame["time_seconds"],
                    "timeline_item_id": frame["timeline_item_id"],
                    "camera_group": frame["camera_group"],
                    "lighting_group": frame["lighting_group"],
                    "origin": frame["origin"],
                    "description": frame["description"],
                }
                for frame in qc["frames"]
            ],
            "strict_review": strict_compact,
            "visual_qc_receipt_sha256": qc["visual_qc_receipt_sha256"],
        },
        "shas": {
            "style_card_sha256": style["style_card_sha256"],
            "hdr_grade_plan_sha256": plan["hdr_grade_plan_sha256"],
            "grade_execution_request_sha256": request["grade_execution_request_sha256"],
            "grade_execution_receipt_sha256": receipt["grade_execution_receipt_sha256"],
            "visual_qc_receipt_sha256": qc["visual_qc_receipt_sha256"],
            "bundle_sha256": canonical_sha256(bundle),
            "manifest_sha256": updated["production_run_manifest_sha256"],
        },
    }
    return workbench


__all__ = [
    "B2_BUNDLE_KEYS",
    "WORKBENCH_KIND",
    "phase18b2_import_ready",
    "validate_and_project_phase18b2",
]
