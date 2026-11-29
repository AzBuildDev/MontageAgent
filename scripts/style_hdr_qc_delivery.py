"""Pure-local Phase 18B2 finishing and delivery contracts.

This module never connects to Resolve.  A plan is not execution evidence:
grade verification requires a content-bound journal of the real vendor color
actions and their readbacks.  Visual verification additionally requires
decodable rendered images and a strict-review artifact.  Without those
artifacts the only truthful states are plan, dry-run, pending, or failed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

try:
    from PIL import Image
except Exception:  # pragma: no cover - runtime gate reports unavailable decoder
    Image = None

try:
    from .audio_caption_execution import _binding as _b1_binding, validate_audio_evidence_manifest, validate_caption_plan
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import BlueprintError, canonical_sha256, route
except ImportError:  # pragma: no cover
    from audio_caption_execution import _binding as _b1_binding, validate_audio_evidence_manifest, validate_caption_plan
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import BlueprintError, canonical_sha256, route

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = {
    "style_card": "style_card.schema.json",
    "hdr_grade_plan": "hdr_grade_plan.schema.json",
    "grade_execution_request": "grade_execution_request.schema.json",
    "grade_execution_receipt": "grade_execution_receipt.schema.json",
    "visual_qc_receipt": "visual_qc_receipt.schema.json",
    "delivery_profile": "delivery_profile.schema.json",
    "delivery_execution_request": "delivery_execution_request.schema.json",
    "delivery_execution_receipt": "delivery_execution_receipt.schema.json",
}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
LUT_BANNED = re.compile(r"(?:rec\.?\s*709|gamma\s*2\.4|kodak|fuji|fujifilm|print[- ]film|sd\s*r)", re.I)
GRADE_ACTIONS = {
    ("timeline_item_color", "grade_boundary_report"),
    ("timeline_item_color", "grade_version_snapshot"),
    ("timeline_item_color", "probe_node_graph"),
    ("timeline_item_color", "safe_apply_drx"),
}


def _schema(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "contracts" / SCHEMAS[name]).read_text(encoding="utf-8"))


def _finite(value: Any, path: str = "$") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise BlueprintError(f"{path} must be finite")
    if isinstance(value, dict):
        for key, child in value.items(): _finite(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value): _finite(child, f"{path}[{index}]")


def _check(value: Any, name: str) -> None:
    try:
        _finite(value)
        validate_schema(value, _schema(name))
    except ContractSchemaError as exc:
        raise BlueprintError(f"{name}: {exc}") from exc


def _sha(value: Any, label: str) -> None:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise BlueprintError(f"{label} must be lowercase SHA-256")


def _self_hash(value: dict[str, Any], field: str) -> None:
    _sha(value.get(field), field)
    if value[field] != canonical_sha256({k: v for k, v in value.items() if k != field}):
        raise BlueprintError(f"{field} does not match canonical artifact")


def _binding(context: dict[str, Any]) -> dict[str, Any]:
    return _b1_binding(context)


def _binding_check(value: dict[str, Any], context: dict[str, Any]) -> None:
    if value != _binding(context):
        raise BlueprintError("Phase18A executed_verified binding mismatch")


def _file(path_value: str, kind: str) -> dict[str, Any]:
    if not isinstance(path_value, str) or not os.path.isabs(path_value):
        raise BlueprintError(f"{kind} path must be absolute")
    path = Path(path_value)
    if path.is_symlink() or not path.is_file():
        raise BlueprintError(f"{kind} must be a regular non-symlink file")
    data = path.read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _verify_file(record: dict[str, Any], kind: str) -> None:
    actual = _file(record.get("path"), kind)
    if actual != {"path": record.get("path"), "sha256": record.get("sha256"), "size": record.get("size")}:
        raise BlueprintError(f"{kind} bytes/path metadata mismatch")


def _verify_image(record: dict[str, Any]) -> None:
    _verify_file(record, "reference image/rendered frame")
    if Image is None:
        raise BlueprintError("no local image decoder is available")
    try:
        with Image.open(record["path"]) as image:
            image.verify()
    except Exception as exc:
        raise BlueprintError("file is not a decodable image") from exc


def _verify_drx(record: dict[str, Any]) -> None:
    _verify_file(record, "DRX")
    try:
        root = ET.fromstring(Path(record["path"]).read_bytes())
    except Exception as exc:
        raise BlueprintError("DRX is not valid XML") from exc
    if not str(root.tag).lower().endswith("drx") and "drx" not in str(root.tag).lower():
        raise BlueprintError("file is not a DRX document")


def _loc(value: dict[str, Any]) -> tuple[Any, ...]:
    required = {"timeline_item_id", "media_pool_item_id", "track_type", "track_index", "item_index"}
    if not isinstance(value, dict) or set(value) != required:
        raise BlueprintError("timeline item locator is not closed")
    if value["track_type"] != "video" or not isinstance(value["track_index"], int) or value["track_index"] < 1 or not isinstance(value["item_index"], int) or value["item_index"] < 0:
        raise BlueprintError("timeline item locator is invalid")
    if not all(isinstance(value[key], str) and value[key] for key in ("timeline_item_id", "media_pool_item_id")):
        raise BlueprintError("timeline item identity is invalid")
    return value["track_index"], value["item_index"], value["timeline_item_id"]


def build_style_card(context: dict[str, Any], *, style_name: str, reference_words: str | None = None, image_evidence: dict[str, Any] | None = None, palette: dict[str, Any] | None = None, white_balance: dict[str, Any] | None = None, contrast_density: dict[str, Any] | None = None, black_point: str = "retain detail", highlight_behavior: str = "soft PQ roll-off with highlight detail", saturation: str = "restrained", skin_handling: str = "natural skin protection", texture: str = "none unless separately validated", hdr_constraints: list[str] | None = None) -> dict[str, Any]:
    if not isinstance(style_name, str) or not style_name.strip(): raise BlueprintError("style_name is required")
    if image_evidence is not None: _verify_image(image_evidence)
    if reference_words is None and image_evidence is None: reference_words = f"Restrained interpretation of style name '{style_name.strip()}'"
    kind = "words_and_image" if reference_words is not None and image_evidence is not None else "image_evidence" if image_evidence is not None else "words"
    card = {"artifact_version": "phase18b2.style_card.v2", "phase18a_binding": _binding(context), "style_name": style_name.strip(), "reference_source": {"kind": kind, "words": reference_words, "image": image_evidence}, "palette": palette or {"dominant": "cool blue", "accent": "muted amber", "skin": "natural", "neutral": "snow white"}, "white_balance": white_balance or {"direction": "slightly cool", "kelvin_delta": -300}, "contrast_density": contrast_density or {"direction": "moderate density", "contrast": 0.12}, "black_point": black_point, "highlight_behavior": highlight_behavior, "saturation": saturation, "skin_handling": skin_handling, "texture": texture, "hdr_constraints": hdr_constraints or ["preserve PQ/Rec.2020 pipeline", "no SDR or print-film LUT", "protect snow, windows and lamps"], "interpretation": {"mode": "restrained", "reference_is_lut": False, "choices_recorded": True}}
    card["style_card_sha256"] = canonical_sha256(card); _check(card, "style_card"); return card


def validate_style_card(card: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    _check(card, "style_card"); _self_hash(card, "style_card_sha256"); _binding_check(card["phase18a_binding"], context)
    source = card["reference_source"]
    if source["image"] is not None: _verify_image(source["image"])
    if source["kind"] == "words" and not source["words"]: raise BlueprintError("words reference missing")
    if source["kind"] == "image_evidence" and source["image"] is None: raise BlueprintError("image reference missing")
    if source["kind"] == "words_and_image" and (not source["words"] or source["image"] is None): raise BlueprintError("combined reference incomplete")
    if card["interpretation"]["reference_is_lut"] is not False: raise BlueprintError("reference image cannot be a LUT")
    return card


def _validate_drx_validation(value: dict[str, Any], drx: dict[str, Any]) -> dict[str, Any]:
    if set(value) != {"artifact_version", "tool", "tool_version", "drx_sha256", "raw_report_json", "raw_report_sha256", "validation_artifact_sha256"} or value["artifact_version"] != "phase18b2.drx_validation.v1" or value["tool"] != "davinci-resolve-advanced": raise BlueprintError("DRX advanced validation artifact is not closed")
    _self_hash(value, "validation_artifact_sha256")
    if value["drx_sha256"] != drx["sha256"]: raise BlueprintError("DRX validator is bound to another file")
    try: raw = json.loads(value["raw_report_json"])
    except (TypeError, json.JSONDecodeError) as exc: raise BlueprintError("DRX raw report is not JSON") from exc
    if value["raw_report_json"] != json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")) or value["raw_report_sha256"] != canonical_sha256(raw): raise BlueprintError("DRX raw report canonical SHA mismatch")
    required = {"validated", "drx_sha256", "pq_constraints", "node_roles", "node_count"}
    if set(raw) != required or raw["validated"] is not True or raw["drx_sha256"] != drx["sha256"] or "Rec.2020 PQ" not in raw["pq_constraints"] or any(LUT_BANNED.search(str(item)) for item in raw["pq_constraints"]): raise BlueprintError("DRX raw report is not HDR-safe")
    if raw["node_count"] != len(raw["node_roles"]) or raw["node_count"] != drx["node_count"] or raw["node_roles"] != [node["role"] for node in drx["nodes"]]: raise BlueprintError("DRX validator node projection mismatch")
    return value


def build_hdr_grade_plan(context: dict[str, Any], style_card: dict[str, Any], *, targets: list[dict[str, Any]], drx: dict[str, Any], recovery: dict[str, Any], technical_balance_steps: list[str], creative_steps: list[str], drx_validation: dict[str, Any] | None = None, dolby_after_grade: bool = False, status: str = "plan") -> dict[str, Any]:
    validate_style_card(style_card, context)
    if status not in {"plan", "dry_run", "pending", "failed"}: raise BlueprintError("invalid grade plan status")
    if dolby_after_grade: raise BlueprintError("Dolby Vision analysis is deferred until after a verified grade and visual QC")
    if not technical_balance_steps or technical_balance_steps[0] != "exposure_balance" or not creative_steps: raise BlueprintError("technical balance must precede creative look")
    if any(LUT_BANNED.search(str(item)) for item in technical_balance_steps + creative_steps): raise BlueprintError("SDR/print-film look is forbidden on PQ")
    if set(drx) != {"path", "sha256", "size", "node_count", "nodes"}: raise BlueprintError("DRX artifact is not closed")
    _verify_drx(drx)
    if not isinstance(drx["node_count"], int) or drx["node_count"] < 2 or drx["node_count"] != len(drx["nodes"]): raise BlueprintError("DRX node count invalid")
    roles = [node.get("role") for node in drx["nodes"]]
    if any(not isinstance(role, str) or not role for role in roles) or len(set(roles)) != len(roles): raise BlueprintError("DRX node roles/order invalid")
    if drx_validation is not None: _validate_drx_validation(drx_validation, drx)
    if status in {"pending", "failed"} and drx_validation is None: raise BlueprintError("non-plan grade status requires advanced DRX validation")
    if not isinstance(recovery, dict) or set(recovery) != {"version_name", "required"} or recovery["required"] is not True or not recovery["version_name"]: raise BlueprintError("recoverable grade version intent is required")
    normalized = []
    for target in targets:
        _loc(target); normalized.append({key: target[key] for key in ("timeline_item_id", "media_pool_item_id", "track_type", "track_index", "item_index")})
    if not normalized or len({_loc(target) for target in normalized}) != len(normalized): raise BlueprintError("grade targets must be unique")
    normalized.sort(key=_loc)
    plan = {"artifact_version": "phase18b2.hdr_grade_plan.v2", "phase18a_binding": _binding(context), "style_card_sha256": style_card["style_card_sha256"], "color_pipeline": {"timeline_color_space": "Rec.2020 PQ", "output_transfer": "PQ", "technical_before_creative": True}, "recovery": recovery, "drx": drx, "drx_validation": drx_validation, "technical_balance_steps": technical_balance_steps, "creative_steps": creative_steps, "targets": normalized, "dolby_vision": {"allowed": False, "reason": "requires post-grade execution/readback and strict visual QC"}, "status": status}
    plan["hdr_grade_plan_sha256"] = canonical_sha256(plan); _check(plan, "hdr_grade_plan"); return plan


def validate_hdr_grade_plan(plan: dict[str, Any], context: dict[str, Any], style_card: dict[str, Any]) -> dict[str, Any]:
    _check(plan, "hdr_grade_plan"); _self_hash(plan, "hdr_grade_plan_sha256"); _binding_check(plan["phase18a_binding"], context); validate_style_card(style_card, context)
    if plan["style_card_sha256"] != style_card["style_card_sha256"] or plan["color_pipeline"]["technical_before_creative"] is not True: raise BlueprintError("grade plan binding/pipeline mismatch")
    _verify_drx(plan["drx"])
    if plan["drx_validation"] is not None: _validate_drx_validation(plan["drx_validation"], plan["drx"])
    if plan["status"] in {"pending", "failed"} and plan["drx_validation"] is None: raise BlueprintError("grade status lacks advanced validation")
    if len({_loc(target) for target in plan["targets"]}) != len(plan["targets"]): raise BlueprintError("duplicate grade target")
    return plan


def build_grade_execution_request(context: dict[str, Any], grade_plan: dict[str, Any], style_card: dict[str, Any], *, mode: str = "dry_run") -> dict[str, Any]:
    validate_hdr_grade_plan(grade_plan, context, style_card)
    if mode not in {"dry_run", "apply"}: raise BlueprintError("grade execution mode is invalid")
    if mode == "apply" and grade_plan["drx_validation"] is None: raise BlueprintError("apply requires advanced DRX validation")
    steps = []
    sequence = 1
    for target in grade_plan["targets"]:
        vendor_locator = {"locator": target, "timeline_item_id": target["timeline_item_id"], "track_type": target["track_type"], "track_index": target["track_index"], "item_index": target["item_index"]}
        for action, params in (("grade_boundary_report", vendor_locator), ("grade_version_snapshot", vendor_locator), ("probe_node_graph", {**vendor_locator, "phase": "before"}), ("safe_apply_drx", {**vendor_locator, "path": grade_plan["drx"]["path"], "source": "item", "grade_mode": 0, "dry_run": mode == "dry_run"}), ("probe_node_graph", {**vendor_locator, "phase": "after"})):
            steps.append({"sequence": sequence, "tool": "timeline_item_color", "action": action, "params": params}); sequence += 1
    request = {"artifact_version": "phase18b2.grade_execution_request.v1", "phase18a_binding": _binding(context), "hdr_grade_plan_sha256": grade_plan["hdr_grade_plan_sha256"], "style_card_sha256": style_card["style_card_sha256"], "mode": mode, "steps": steps}
    request["grade_execution_request_sha256"] = canonical_sha256(request); _check(request, "grade_execution_request"); return request


def validate_grade_execution_request(request: dict[str, Any], context: dict[str, Any], grade_plan: dict[str, Any], style_card: dict[str, Any]) -> dict[str, Any]:
    _check(request, "grade_execution_request"); _self_hash(request, "grade_execution_request_sha256"); _binding_check(request["phase18a_binding"], context); validate_hdr_grade_plan(grade_plan, context, style_card)
    if request["hdr_grade_plan_sha256"] != grade_plan["hdr_grade_plan_sha256"] or request["style_card_sha256"] != style_card["style_card_sha256"]: raise BlueprintError("grade request dependency mismatch")
    expected = build_grade_execution_request(context, grade_plan, style_card, mode=request["mode"])
    if request != expected: raise BlueprintError("grade execution request is not an exact rebuild")
    return request


def _vendor_error(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("error"), dict) and isinstance(value["error"].get("message"), str) and isinstance(value["error"].get("code"), str)


def _locator_from_response(response: dict[str, Any]) -> str | None:
    item = response.get("item") if isinstance(response, dict) else None
    if isinstance(item, dict): return item.get("id") or (item.get("summary") or {}).get("timeline_item_id")
    return None


def _grade_response_ok(step: dict[str, Any], response: dict[str, Any]) -> bool:
    action = step["action"]
    locator = step["params"]["locator"]
    if action == "grade_boundary_report":
        return set(response) == {"capabilities", "item", "color_groups", "gallery", "timeline_graph"} and _locator_from_response(response) == locator["timeline_item_id"]
    if action == "grade_version_snapshot": return set(response) == {"current", "local", "remote", "errors"} and isinstance(response["local"], list) and isinstance(response["remote"], list) and isinstance(response["errors"], list)
    if action == "probe_node_graph":
        return isinstance(response.get("available"), bool) and isinstance(response.get("source"), str) and (step["params"]["phase"] == "before" or (response["available"] is True and isinstance(response.get("nodes"), list)))
    if action == "safe_apply_drx":
        if step["params"]["dry_run"]: return set(response) == {"success", "path", "source", "grade_mode", "would_apply"} and response["success"] is True and response["would_apply"] is True and response["path"] == step["params"]["path"] and response["source"] == "item"
        return set(response) == {"success", "path", "source"} and response["success"] is True and response["path"] == step["params"]["path"] and response["source"] == "item"
    return False


def build_grade_execution_receipt(request: dict[str, Any], context: dict[str, Any], grade_plan: dict[str, Any], style_card: dict[str, Any], *, responses: list[dict[str, Any]], status: str = "pending", failure_reason: str | None = None, render_receipt_sha256: str | None = None, evidence_origin: str = "local_contract_validation") -> dict[str, Any]:
    validate_grade_execution_request(request, context, grade_plan, style_card)
    if status not in {"dry_run_verified", "executed_verified", "pending", "failed"}: raise BlueprintError("invalid grade execution status")
    if status == "executed_verified" and evidence_origin != "davinci_resolve_pro_live": raise BlueprintError("executed_verified requires an explicit live DaVinci Resolve execution origin")
    if status != "executed_verified" and evidence_origin != "local_contract_validation": raise BlueprintError("non-executed grade receipts cannot claim a live execution origin")
    if len(responses) > len(request["steps"]): raise BlueprintError("grade response journal exceeds request")
    envelopes = [{"sequence": i, "action": request["steps"][i - 1]["action"], "response_json": json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))} for i, response in enumerate(responses, 1)]
    decoded = [json.loads(row["response_json"]) for row in envelopes]
    if status == "failed":
        if not failure_reason or not decoded or len(decoded) > len(request["steps"]) or not _vendor_error(decoded[-1]) or any(_vendor_error(row) or not _grade_response_ok(request["steps"][index], row) for index, row in enumerate(decoded[:-1])): raise BlueprintError("failed grade journal must be a valid success prefix plus one vendor error")
    elif status == "dry_run_verified":
        if request["mode"] != "dry_run" or len(decoded) != len(request["steps"]) or any(_vendor_error(row) or not _grade_response_ok(request["steps"][index], row) for index, row in enumerate(decoded)): raise BlueprintError("invalid grade dry-run journal")
    elif status == "executed_verified":
        if request["mode"] != "apply" or grade_plan["drx_validation"] is None or len(decoded) != len(request["steps"]) or any(_vendor_error(row) or not _grade_response_ok(request["steps"][index], row) for index, row in enumerate(decoded)): raise BlueprintError("complete apply readback is required")
        if any(request["steps"][index]["action"] == "probe_node_graph" and request["steps"][index]["params"]["phase"] == "after" and not row.get("available") for index, row in enumerate(decoded)): raise BlueprintError("after node graph readback is missing")
        _sha(render_receipt_sha256, "render receipt SHA")
    else:
        if failure_reason is not None: raise BlueprintError("failure_reason only belongs on failed grade receipt")
        if responses and (len(decoded) > len(request["steps"]) or any(_vendor_error(row) for row in decoded) or any(not _grade_response_ok(request["steps"][index], row) for index, row in enumerate(decoded))): raise BlueprintError("pending grade cannot contain a fabricated journal")
    if status != "failed":
        version_rows = [row for index, row in enumerate(decoded) if request["steps"][index]["action"] == "grade_version_snapshot"]
        if len(decoded) == len(request["steps"]) and (len(version_rows) != len(grade_plan["targets"]) or any(grade_plan["recovery"]["version_name"] not in row["local"] for row in version_rows)): raise BlueprintError("a grade target lacks the requested recoverable version")
    receipt = {"artifact_version": "phase18b2.grade_execution_receipt.v1", "phase18a_binding": _binding(context), "grade_execution_request_sha256": request["grade_execution_request_sha256"], "hdr_grade_plan_sha256": grade_plan["hdr_grade_plan_sha256"], "mode": request["mode"], "evidence_origin": evidence_origin, "responses": envelopes, "render_receipt_sha256": render_receipt_sha256, "status": status, "failure_reason": failure_reason, "failed_step_sequence": len(responses) if status == "failed" else None, "failed_action": request["steps"][len(responses) - 1]["action"] if status == "failed" else None}
    if status != "failed" and failure_reason is not None: raise BlueprintError("failure_reason only belongs on failed grade receipt")
    receipt["grade_execution_receipt_sha256"] = canonical_sha256(receipt); _check(receipt, "grade_execution_receipt"); validate_grade_execution_receipt(receipt, context, request, grade_plan, style_card); return receipt


def validate_grade_execution_receipt(receipt: dict[str, Any], context: dict[str, Any], request: dict[str, Any], grade_plan: dict[str, Any], style_card: dict[str, Any]) -> dict[str, Any]:
    _check(receipt, "grade_execution_receipt"); _self_hash(receipt, "grade_execution_receipt_sha256"); validate_grade_execution_request(request, context, grade_plan, style_card)
    if (receipt["grade_execution_request_sha256"] != request["grade_execution_request_sha256"]
            or receipt["hdr_grade_plan_sha256"] != grade_plan["hdr_grade_plan_sha256"]
            or receipt["phase18a_binding"] != _binding(context)):
        raise BlueprintError("grade receipt binding mismatch")
    if len(receipt["responses"]) > len(request["steps"]): raise BlueprintError("grade response journal exceeds request")
    decoded = []
    for index, row in enumerate(receipt["responses"], 1):
        if set(row) != {"sequence", "action", "response_json"} or row["sequence"] != index or row["action"] != request["steps"][index - 1]["action"]: raise BlueprintError("grade response sequence/action mismatch")
        parsed = json.loads(row["response_json"])
        if row["response_json"] != json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")): raise BlueprintError("grade response JSON is not canonical")
        if receipt["status"] == "failed":
            if index == len(receipt["responses"]):
                if not _vendor_error(parsed): raise BlueprintError("failed grade receipt must end in one vendor error")
            elif _vendor_error(parsed) or not _grade_response_ok(request["steps"][index - 1], parsed):
                raise BlueprintError("grade failure prefix contains an invalid response")
        elif _vendor_error(parsed) or not _grade_response_ok(request["steps"][index - 1], parsed):
            raise BlueprintError("grade receipt response does not match the real action")
        decoded.append(parsed)
    if receipt["status"] == "failed":
        if not receipt["failure_reason"] or not decoded or receipt["failed_step_sequence"] != len(decoded) or receipt["failed_action"] != request["steps"][len(decoded) - 1]["action"] or not _vendor_error(decoded[-1]): raise BlueprintError("failed grade metadata mismatch")
    elif receipt["failure_reason"] is not None or receipt["failed_step_sequence"] is not None or receipt["failed_action"] is not None: raise BlueprintError("non-failed grade has failure metadata")
    if receipt["status"] != "failed" and len(decoded) == len(request["steps"]):
        version_rows = [row for index, row in enumerate(decoded) if request["steps"][index]["action"] == "grade_version_snapshot"]
        if len(version_rows) != len(grade_plan["targets"]) or any(grade_plan["recovery"]["version_name"] not in row["local"] for row in version_rows): raise BlueprintError("a grade target lacks the requested recoverable version")
    if receipt["status"] == "executed_verified":
        if receipt["evidence_origin"] != "davinci_resolve_pro_live": raise BlueprintError("executed_verified requires a live DaVinci Resolve execution origin")
        if (request["mode"] != "apply" or grade_plan["drx_validation"] is None or receipt["render_receipt_sha256"] is None or len(decoded) != len(request["steps"])): raise BlueprintError("executed grade lacks apply/render evidence")
        version = decoded[1]
        if grade_plan["recovery"]["version_name"] not in version["local"]: raise BlueprintError("grade version snapshot lacks the requested recoverable version")
        after = [row for index, row in enumerate(decoded) if request["steps"][index]["action"] == "probe_node_graph" and request["steps"][index]["params"]["phase"] == "after"]
        if not after or any([node.get("role") or node.get("label") for node in item.get("nodes", [])] != [node["role"] for node in grade_plan["drx"]["nodes"]] for item in after): raise BlueprintError("after node graph is not bound to the DRX projection")
    elif receipt["evidence_origin"] != "local_contract_validation":
        raise BlueprintError("non-executed grade receipts cannot claim a live execution origin")
    if receipt["status"] == "dry_run_verified" and (request["mode"] != "dry_run" or any(step["action"] == "safe_apply_drx" and not step["params"]["dry_run"] for step in request["steps"])): raise BlueprintError("dry-run receipt contains a mutation")
    return receipt


def _strict_review_valid(value: dict[str, Any], frames: list[dict[str, Any]]) -> None:
    required = {"artifact_version", "origin", "commit_receipt_json", "commit_receipt_sha256", "quality_receipt_json", "quality_receipt_sha256", "observations", "random_spot_check", "reviewer", "strict_review_sha256"}
    if set(value) != required or value["artifact_version"] != "phase18b2.phase17_strict_review.v1" or value["origin"] != "resolve_rendered_post_grade" or value["random_spot_check"] is not True: raise BlueprintError("strict Phase17 review artifact is incomplete")
    for json_key, sha_key in (("commit_receipt_json", "commit_receipt_sha256"), ("quality_receipt_json", "quality_receipt_sha256")):
        parsed = json.loads(value[json_key])
        if value[json_key] != json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")) or value[sha_key] != canonical_sha256(parsed) or parsed.get("status") != "verified": raise BlueprintError("strict commit/quality receipt is not verified or canonical")
    observations = value["observations"]
    if not isinstance(observations, list) or {row.get("frame_id") for row in observations} != {frame["frame_id"] for frame in frames} or len(observations) != len(frames): raise BlueprintError("strict review must cover every frame exactly once")
    normalized = []
    for row in observations:
        if set(row) != {"frame_id", "observation"} or not isinstance(row["observation"], str) or not row["observation"].strip(): raise BlueprintError("strict frame observation is incomplete")
        normalized.append(" ".join(row["observation"].lower().split()))
    if len(set(normalized)) != len(normalized): raise BlueprintError("duplicate/template strict observations")
    if value["strict_review_sha256"] != canonical_sha256({key: value[key] for key in value if key != "strict_review_sha256"}): raise BlueprintError("strict review self hash mismatch")


def build_visual_qc_receipt(context: dict[str, Any], grade_plan: dict[str, Any], style_card: dict[str, Any], grade_execution: dict[str, Any], grade_request: dict[str, Any], *, frames: list[dict[str, Any]], strict_review: dict[str, Any] | None = None, status: str | None = None) -> dict[str, Any]:
    validate_hdr_grade_plan(grade_plan, context, style_card); validate_grade_execution_receipt(grade_execution, context, grade_request, grade_plan, style_card)
    target_ids = {target["timeline_item_id"] for target in grade_plan["targets"]}
    if not frames: raise BlueprintError("visual QC needs rendered frames")
    ids = set(); hashes = set(); rows = []
    for frame in frames:
        required = {"frame_id", "phase", "path", "sha256", "size", "time_seconds", "timeline_item_id", "camera_group", "lighting_group", "origin", "duplicate_timeline_id", "resolve_render_receipt_sha256", "grade_execution_receipt_sha256", "description"}
        if set(frame) != required or frame["phase"] not in {"before", "after"} or frame["origin"] not in {"resolve_rendered_post_grade", "synthetic_test"}: raise BlueprintError("frame provenance is not closed")
        if frame["timeline_item_id"] not in target_ids or frame["duplicate_timeline_id"] != _binding(context)["duplicate_timeline"]["id"] or frame["grade_execution_receipt_sha256"] != grade_execution["grade_execution_receipt_sha256"]: raise BlueprintError("frame target/execution binding mismatch")
        if frame["origin"] == "resolve_rendered_post_grade" and (grade_execution["render_receipt_sha256"] is None or frame["resolve_render_receipt_sha256"] != grade_execution["render_receipt_sha256"]): raise BlueprintError("Resolve frame lacks the bound render receipt")
        if frame["origin"] == "synthetic_test" and frame["resolve_render_receipt_sha256"] is not None: raise BlueprintError("synthetic frame cannot carry a render receipt")
        _verify_image({"path": frame["path"], "sha256": frame["sha256"], "size": frame["size"]})
        if frame["frame_id"] in ids or frame["sha256"] in hashes: raise BlueprintError("duplicate frame identity")
        ids.add(frame["frame_id"]); hashes.add(frame["sha256"]); rows.append(frame)
    descriptions = [" ".join(str(row["description"]).lower().split()) for row in rows]
    if len(set(descriptions)) != len(descriptions): raise BlueprintError("duplicate/template rendered frame descriptions")
    coverage = {(target_id, phase) for target_id in target_ids for phase in ("before", "after")}
    pair_counts = {}
    for row in rows: pair_counts[(row["timeline_item_id"], row["phase"])] = pair_counts.get((row["timeline_item_id"], row["phase"]), 0) + 1
    if set(pair_counts) != coverage or any(count != 1 for count in pair_counts.values()): raise BlueprintError("every grade target needs exactly one before and after frame")
    ready = grade_execution["status"] == "executed_verified" and grade_execution["render_receipt_sha256"] is not None and strict_review is not None
    if strict_review is not None: _strict_review_valid(strict_review, rows)
    if status == "verified" and not ready: raise BlueprintError("verified QC requires executed grade/readback and strict review")
    actual_status = "verified" if ready and status == "verified" else "pending_visual_review"
    receipt = {"artifact_version": "phase18b2.visual_qc_receipt.v2", "phase18a_binding": _binding(context), "hdr_grade_plan_sha256": grade_plan["hdr_grade_plan_sha256"], "grade_execution_receipt_sha256": grade_execution["grade_execution_receipt_sha256"], "style_card_sha256": style_card["style_card_sha256"], "frames": rows, "strict_review": strict_review, "status": actual_status}
    receipt["visual_qc_receipt_sha256"] = canonical_sha256(receipt); _check(receipt, "visual_qc_receipt"); return receipt


def validate_visual_qc_receipt(receipt: dict[str, Any], context: dict[str, Any], grade_plan: dict[str, Any], style_card: dict[str, Any], grade_execution: dict[str, Any], grade_request: dict[str, Any]) -> dict[str, Any]:
    _check(receipt, "visual_qc_receipt"); _self_hash(receipt, "visual_qc_receipt_sha256"); _binding_check(receipt["phase18a_binding"], context); validate_hdr_grade_plan(grade_plan, context, style_card); validate_grade_execution_receipt(grade_execution, context, grade_request, grade_plan, style_card)
    if receipt["hdr_grade_plan_sha256"] != grade_plan["hdr_grade_plan_sha256"] or receipt["grade_execution_receipt_sha256"] != grade_execution["grade_execution_receipt_sha256"]: raise BlueprintError("QC dependency mismatch")
    target_ids = {target["timeline_item_id"] for target in grade_plan["targets"]}; pair_counts = {}; ids = set(); hashes = set()
    for frame in receipt["frames"]:
        if frame["timeline_item_id"] not in target_ids or frame["duplicate_timeline_id"] != _binding(context)["duplicate_timeline"]["id"] or frame["grade_execution_receipt_sha256"] != grade_execution["grade_execution_receipt_sha256"]: raise BlueprintError("QC frame provenance/dependency mismatch")
        if frame["origin"] == "resolve_rendered_post_grade" and (grade_execution["render_receipt_sha256"] is None or frame["resolve_render_receipt_sha256"] != grade_execution["render_receipt_sha256"]): raise BlueprintError("Resolve frame lacks the bound render receipt")
        if frame["origin"] == "synthetic_test" and frame["resolve_render_receipt_sha256"] is not None: raise BlueprintError("synthetic frame cannot carry a render receipt")
        _verify_image({"path": frame["path"], "sha256": frame["sha256"], "size": frame["size"]})
        if frame["frame_id"] in ids or frame["sha256"] in hashes: raise BlueprintError("QC frame identity is duplicated")
        ids.add(frame["frame_id"]); hashes.add(frame["sha256"])
        pair = (frame["timeline_item_id"], frame["phase"]); pair_counts[pair] = pair_counts.get(pair, 0) + 1
    if set(pair_counts) != {(target_id, phase) for target_id in target_ids for phase in ("before", "after")} or any(count != 1 for count in pair_counts.values()): raise BlueprintError("QC lacks exact one-to-one target coverage")
    descriptions = [" ".join(str(frame["description"]).lower().split()) for frame in receipt["frames"]]
    if len(set(descriptions)) != len(descriptions): raise BlueprintError("duplicate/template rendered frame descriptions")
    if receipt["strict_review"] is not None: _strict_review_valid(receipt["strict_review"], receipt["frames"])
    if receipt["status"] == "verified" and (grade_execution["status"] != "executed_verified" or receipt["strict_review"] is None): raise BlueprintError("metadata-only QC cannot be verified")
    return receipt


def _dependency_envelope(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None: return None
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")); return {"artifact_sha256": canonical_sha256(value), "artifact_json": raw}


def _validate_dependency_envelope(value: dict[str, Any] | None, context: dict[str, Any], kind: str, manifest: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None: return None
    if set(value) != {"artifact_sha256", "artifact_json"}: raise BlueprintError("dependency envelope is not closed")
    parsed = json.loads(value["artifact_json"])
    if value["artifact_json"] != json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")) or value["artifact_sha256"] != canonical_sha256(parsed): raise BlueprintError("dependency envelope hash mismatch")
    if kind == "audio": validate_audio_evidence_manifest(parsed, context)
    if kind == "caption":
        if manifest is None: raise BlueprintError("caption dependency requires audio evidence")
        validate_caption_plan(parsed, context, manifest)
    return parsed


def build_delivery_profile(context: dict[str, Any], *, profile_id: str, output_root: str, container: str, codec: str, resolution: dict[str, int], fps: dict[str, int], color_space: str, hdr_metadata: dict[str, Any], approval_bundle: dict[str, Any] | None = None, audio_evidence_manifest: dict[str, Any] | None = None, caption_plan: dict[str, Any] | None = None, audio_qc_target: dict[str, Any] | None = None, variants: list[dict[str, Any]] | None = None, source_media_roots: list[str] | None = None) -> dict[str, Any]:
    root = Path(output_root)
    if not os.path.isabs(output_root) or root.is_symlink() or not root.is_dir(): raise BlueprintError("output root must be an existing regular directory")
    for source in source_media_roots or []:
        if str(root) == str(Path(source).absolute()) or str(root).startswith(str(Path(source).absolute()).rstrip(os.sep) + os.sep): raise BlueprintError("delivery root overlaps source media")
    manifest = audio_evidence_manifest; _validate_dependency_envelope(_dependency_envelope(manifest), context, "audio", None)
    if audio_qc_target is not None and manifest is None: raise BlueprintError("audio QC target requires reviewed audio evidence")
    if audio_qc_target is not None:
        if not isinstance(audio_qc_target, dict) or not audio_qc_target or any(key not in {"integrated", "integratedTol", "truePeakMax", "lraMax"} for key in audio_qc_target): raise BlueprintError("audio QC target is invalid")
        _finite(audio_qc_target, "$.audio_qc_target")
    if caption_plan is not None:
        if manifest is None: raise BlueprintError("caption requires audio evidence")
        validate_caption_plan(caption_plan, context, manifest)
    variants = variants or [{"variant_id": "hero", "filename": f"{profile_id}.mov", "language": "original"}]
    names = set()
    for variant in variants:
        if set(variant) != {"variant_id", "filename", "language"} or not re.fullmatch(r"[A-Za-z0-9._-]+", variant["filename"]) or variant["filename"] in names: raise BlueprintError("unsafe/duplicate delivery filename")
        if (root / variant["filename"]).exists() or (root / variant["filename"]).is_symlink(): raise BlueprintError("delivery would overwrite an existing path")
        names.add(variant["filename"])
    profile = {"artifact_version": "phase18b2.delivery_profile.v2", "phase18a_binding": _binding(context), "profile_id": profile_id, "status": "pending_approval", "output_root": str(root), "container": container, "codec": codec, "resolution": resolution, "fps": fps, "color_space": color_space, "hdr_metadata": hdr_metadata, "audio_qc_target": copy.deepcopy(audio_qc_target), "audio_evidence_manifest": _dependency_envelope(manifest), "caption_plan": _dependency_envelope(caption_plan), "variants": variants, "approval_bundle": approval_bundle}
    if approval_bundle is not None:
        payload = {key: profile[key] for key in profile if key not in {"approval_bundle", "status"}}
        _validate_delivery_approval(approval_bundle, context, canonical_sha256(payload)); profile["status"] = "approved"
    profile["delivery_profile_sha256"] = canonical_sha256(profile); _check(profile, "delivery_profile"); return profile


def build_delivery_profile_approval(context: dict[str, Any], profile_payload_sha256: str, *, decision_log: list[dict[str, Any]]) -> dict[str, Any]:
    _sha(profile_payload_sha256, "delivery profile subject SHA"); bundle = {"artifact_version": "phase18b2.delivery_approval.v1", "blueprint_sha256": _binding(context)["blueprint_sha256"], "subject_kind": "delivery_profile", "subject_sha256": profile_payload_sha256, "decision_log": copy.deepcopy(decision_log)}
    _validate_delivery_approval(bundle, context, profile_payload_sha256); bundle["approval_bundle_sha256"] = canonical_sha256(bundle); return bundle


def _validate_delivery_approval(bundle: dict[str, Any], context: dict[str, Any], subject_sha256: str) -> None:
    if not isinstance(bundle, dict) or set(bundle) - {"artifact_version", "blueprint_sha256", "subject_kind", "subject_sha256", "decision_log", "approval_bundle_sha256"} or bundle.get("artifact_version") != "phase18b2.delivery_approval.v1" or bundle.get("blueprint_sha256") != _binding(context)["blueprint_sha256"] or bundle.get("subject_kind") != "delivery_profile" or bundle.get("subject_sha256") != subject_sha256: raise BlueprintError("delivery approval binding invalid")
    if "approval_bundle_sha256" in bundle: _self_hash(bundle, "approval_bundle_sha256")
    previous = "0" * 64; revisions = {}; latest = {}
    for row in bundle.get("decision_log", []):
        if set(row) != {"id", "revision", "actor", "created_at", "decision", "payload", "prev_hash", "entry_hash"} or row["actor"] != "human" or row["decision"] != "human_approval" or set(row["payload"]) != {"stage", "subject_sha256", "approved"} or row["payload"]["stage"] != "delivery_profile" or row["payload"]["subject_sha256"] != subject_sha256 or not isinstance(row["payload"]["approved"], bool) or row["prev_hash"] != previous or row["entry_hash"] != canonical_sha256({k: v for k, v in row.items() if k != "entry_hash"}): raise BlueprintError("delivery approval chain invalid")
        if row["revision"] != revisions.get(row["id"], 0) + 1: raise BlueprintError("delivery approval revisions are not contiguous")
        revisions[row["id"]] = row["revision"]; latest[row["id"]] = row; previous = row["entry_hash"]
    if not latest or not any(row["payload"]["approved"] is True for row in latest.values()): raise BlueprintError("delivery profile lacks latest approved human decision")


def validate_delivery_profile(profile: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    _check(profile, "delivery_profile"); _self_hash(profile, "delivery_profile_sha256"); _binding_check(profile["phase18a_binding"], context)
    manifest = _validate_dependency_envelope(profile["audio_evidence_manifest"], context, "audio", None)
    _validate_dependency_envelope(profile["caption_plan"], context, "caption", manifest)
    if profile["audio_qc_target"] is not None and manifest is None: raise BlueprintError("audio QC target requires reviewed audio evidence")
    if profile["status"] == "approved":
        if profile["approval_bundle"] is None: raise BlueprintError("approved profile lacks approval bundle")
        payload = {key: profile[key] for key in profile if key not in {"approval_bundle", "delivery_profile_sha256", "status"}}
        _validate_delivery_approval(profile["approval_bundle"], context, canonical_sha256(payload))
    elif profile["approval_bundle"] is not None: raise BlueprintError("pending profile cannot carry approval")
    return profile


def _delivery_settings(profile: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
    return {"TargetDir": profile["output_root"], "CustomName": variant["filename"], "ExportVideo": True, "ExportAudio": profile["audio_evidence_manifest"] is not None, "FormatWidth": profile["resolution"]["width"], "FormatHeight": profile["resolution"]["height"], "FrameRate": profile["fps"]["numerator"] / profile["fps"]["denominator"], "ColorSpaceTag": profile["color_space"], "GammaTag": profile["hdr_metadata"].get("transfer", "PQ"), "ExportSubtitle": profile["caption_plan"] is not None}


def _delivery_spec(profile: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
    video: dict[str, Any] = {"width": profile["resolution"]["width"], "height": profile["resolution"]["height"], "fps": profile["fps"]["numerator"] / profile["fps"]["denominator"]}
    color = profile["color_space"].casefold()
    transfer = str(profile["hdr_metadata"].get("transfer", "")).casefold()
    if "2020" in color: video["colorPrimaries"] = "bt2020"
    if transfer == "pq" or "2084" in transfer: video["colorTransfer"] = "smpte2084"
    return {"video": video, "filenameRegex": "^" + re.escape(variant["filename"]) + "$"}


def build_delivery_execution_request(context: dict[str, Any], profile: dict[str, Any], grade_plan: dict[str, Any], qc: dict[str, Any], style_card: dict[str, Any], grade_execution: dict[str, Any], grade_request: dict[str, Any], *, mode: str = "dry_run") -> dict[str, Any]:
    validate_delivery_profile(profile, context); validate_hdr_grade_plan(grade_plan, context, style_card); validate_visual_qc_receipt(qc, context, grade_plan, style_card, grade_execution, grade_request)
    if mode not in {"plan", "dry_run", "execute"}: raise BlueprintError("delivery execution mode is invalid")
    if mode == "execute":
        if profile["status"] != "approved": raise BlueprintError("live delivery requires an approved delivery profile")
        if grade_execution["status"] != "executed_verified" or qc["status"] != "verified": raise BlueprintError("live delivery requires verified live grade and visual QC evidence")
        if profile["audio_evidence_manifest"] is not None and profile["audio_qc_target"] is None: raise BlueprintError("audio delivery requires an approved loudness/peak QC target")
    steps = [{"sequence": 1, "tool": "render", "action": "export_render_boundary_report", "params": {"include_matrix": True, "include_quick_export": True}}]
    for variant in profile["variants"]:
        settings = _delivery_settings(profile, variant)
        steps.append({"sequence": len(steps) + 1, "tool": "render", "action": "validate_render_settings", "params": {"settings": settings}})
        if profile["status"] != "approved":
            continue
        if mode != "execute":
            steps.append({"sequence": len(steps) + 1, "tool": "render", "action": "prepare_render_job", "params": {"target_dir": profile["output_root"], "settings": settings, "format": profile["container"], "codec": profile["codec"], "dry_run": True}})
            continue
        output_path = str(Path(profile["output_root"]) / variant["filename"])
        steps.append({"sequence": len(steps) + 1, "tool": "render", "action": "safe_execute_delivery", "params": {"output_path": output_path, "format": profile["container"], "codec": profile["codec"], "settings": settings, "allow_render": True, "timeout_seconds": 7200}})
        steps.append({"sequence": len(steps) + 1, "tool": "deliverable", "action": "deliverable_qc", "params": {"file": output_path, "filename": variant["filename"], "spec": _delivery_spec(profile, variant)}})
        if profile["audio_evidence_manifest"] is not None:
            steps.append({"sequence": len(steps) + 1, "tool": "deliverable", "action": "loudness_qc", "params": {"file": output_path, "target": copy.deepcopy(profile["audio_qc_target"])}})
    approval = profile["approval_bundle"] if profile["status"] == "approved" else None
    request = {"artifact_version": "phase18b2.delivery_execution_request.v2", "phase18a_binding": _binding(context), "delivery_profile_sha256": profile["delivery_profile_sha256"], "delivery_approval_bundle_sha256": approval["approval_bundle_sha256"] if approval else None, "delivery_approval_subject_sha256": approval["subject_sha256"] if approval else None, "hdr_grade_plan_sha256": grade_plan["hdr_grade_plan_sha256"], "grade_execution_receipt_sha256": grade_execution["grade_execution_receipt_sha256"], "visual_qc_receipt_sha256": qc["visual_qc_receipt_sha256"], "mode": mode, "steps": steps}
    request["delivery_execution_request_sha256"] = canonical_sha256(request); _check(request, "delivery_execution_request"); return request


def validate_delivery_execution_request(request: dict[str, Any], context: dict[str, Any], profile: dict[str, Any], grade_plan: dict[str, Any], qc: dict[str, Any], style_card: dict[str, Any], grade_execution: dict[str, Any], grade_request: dict[str, Any]) -> dict[str, Any]:
    _check(request, "delivery_execution_request"); _self_hash(request, "delivery_execution_request_sha256"); expected = build_delivery_execution_request(context, profile, grade_plan, qc, style_card, grade_execution, grade_request, mode=request["mode"])
    if request != expected: raise BlueprintError("delivery execution request is not an exact rebuild")
    return request


def _delivery_response_ok(action: str, response: dict[str, Any]) -> bool:
    if action == "export_render_boundary_report": return set(response) == {"capabilities", "settings", "matrix", "quick_export"} and all(isinstance(response[key], dict) for key in response)
    if action == "validate_render_settings": return set(response) == {"valid", "unknown_keys", "errors", "settings"} and response["valid"] is True and response["unknown_keys"] == [] and response["errors"] == [] and isinstance(response["settings"], dict)
    if action == "prepare_render_job": return set(response) == {"success", "validation", "format", "codec"} and response["success"] is True and isinstance(response["validation"], dict) and response["validation"].get("valid") is True and response["validation"].get("unknown_keys") == [] and response["validation"].get("errors") == [] and isinstance(response["validation"].get("settings"), dict)
    if action == "safe_execute_delivery":
        required = {"success", "kind", "job_id", "job_status", "job_status_text", "output_path", "output_exists", "output_size", "output_mtime_ns", "format", "codec", "settings", "validation", "upload_enabled", "timed_out", "job_deleted", "render_state_restored"}
        return set(response) == required and response["success"] is True and response["kind"] == "safe_delivery_render_receipt" and response["output_exists"] is True and isinstance(response["output_size"], int) and response["output_size"] > 0 and str(response["job_status_text"]).casefold() in {"complete", "completed"} and response["upload_enabled"] is False and response["timed_out"] is False and response["job_deleted"] is True and isinstance(response["render_state_restored"], dict) and all(response["render_state_restored"].get(key) is True for key in ("settings", "format_and_codec", "mode"))
    if action == "deliverable_qc":
        return response.get("pass") is True and response.get("failed") == [] and response.get("gate") == "review" and isinstance(response.get("fieldCount"), int) and response["fieldCount"] > 0 and isinstance(response.get("fields"), list) and len(response["fields"]) == response["fieldCount"] and all(isinstance(row, dict) and row.get("pass") is True for row in response["fields"])
    if action == "loudness_qc":
        measured = response.get("measured")
        return response.get("pass") is True and response.get("failed") == [] and response.get("gate") == "review" and isinstance(measured, dict) and isinstance(measured.get("integratedLufs"), (int, float)) and isinstance(response.get("checks"), list) and response["checks"] and all(isinstance(row, dict) and row.get("pass") is True for row in response["checks"])
    return False


def _delivery_response_bound_to_step(action: str, response: dict[str, Any], step: dict[str, Any]) -> bool:
    """Validate both the vendor response shape and its request identity.

    The real render server returns a compact response envelope, so the
    request-specific equality checks live here instead of being left to the
    caller or to the outer receipt self-hash.
    """
    if not _delivery_response_ok(action, response):
        return False
    if action == "validate_render_settings":
        return response["settings"] == step["params"]["settings"]
    if action == "prepare_render_job":
        validation = response["validation"]
        return (
            validation["settings"] == step["params"]["settings"]
            and response["format"] == step["params"]["format"]
            and response["codec"] == step["params"]["codec"]
            and validation["settings"].get("TargetDir") == step["params"]["target_dir"]
        )
    if action == "safe_execute_delivery":
        path = Path(response["output_path"])
        if response["output_path"] != step["params"]["output_path"] or response["format"] != step["params"]["format"] or response["codec"] != step["params"]["codec"]:
            return False
        if path.is_symlink() or not path.is_file():
            return False
        stat = path.stat()
        if stat.st_size != response["output_size"] or stat.st_mtime_ns != response["output_mtime_ns"]:
            return False
        return all(response["settings"].get(key) == value for key, value in step["params"]["settings"].items())
    if action in {"deliverable_qc", "loudness_qc"}:
        return response.get("file") == step["params"]["file"]
    return True


def build_delivery_execution_receipt(request: dict[str, Any], context: dict[str, Any], profile: dict[str, Any], grade_plan: dict[str, Any], qc: dict[str, Any], style_card: dict[str, Any], grade_execution: dict[str, Any], grade_request: dict[str, Any], *, responses: list[dict[str, Any]], status: str = "dry_run", failure_reason: str | None = None, evidence_origin: str = "local_contract_validation") -> dict[str, Any]:
    validate_delivery_execution_request(request, context, profile, grade_plan, qc, style_card, grade_execution, grade_request)
    if status not in {"dry_run", "pending", "failed", "verified"}: raise BlueprintError("delivery receipt status is invalid")
    if evidence_origin not in {"local_contract_validation", "davinci_resolve_live"}: raise BlueprintError("delivery evidence origin is invalid")
    if status == "verified" and (request["mode"] != "execute" or evidence_origin != "davinci_resolve_live"): raise BlueprintError("verified delivery requires live Resolve execution")
    if request["mode"] == "execute" and status != "verified" and evidence_origin != "davinci_resolve_live": raise BlueprintError("an attempted live delivery must retain its live execution origin")
    if request["mode"] != "execute" and evidence_origin != "local_contract_validation": raise BlueprintError("a non-live delivery cannot claim live execution")
    if status == "failed" and (not isinstance(failure_reason, str) or not failure_reason.strip()): raise BlueprintError("failed delivery requires a failure reason")
    if len(responses) > len(request["steps"]): raise BlueprintError("delivery response journal exceeds request")
    envelopes = [{"sequence": i, "action": request["steps"][i - 1]["action"], "response_json": json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))} for i, value in enumerate(responses, 1)]; decoded = [json.loads(row["response_json"]) for row in envelopes]
    if status == "failed":
        if not decoded or len(decoded) > len(request["steps"]) or not _vendor_error(decoded[-1]) or any(_vendor_error(value) or not _delivery_response_bound_to_step(request["steps"][index]["action"], value, request["steps"][index]) for index, value in enumerate(decoded[:-1])): raise BlueprintError("delivery failure must be a valid prefix plus one terminal error")
    elif (status in {"dry_run", "verified"} and len(decoded) != len(request["steps"])) or (status == "pending" and not (1 <= len(decoded) < len(request["steps"]))) or any(_vendor_error(value) or not _delivery_response_bound_to_step(request["steps"][index]["action"], value, request["steps"][index]) for index, value in enumerate(decoded)): raise BlueprintError("delivery journal does not match vendor responses")
    if status == "dry_run" and request["mode"] == "execute": raise BlueprintError("execute mode cannot produce a dry-run receipt")
    if status != "failed" and failure_reason is not None: raise BlueprintError("failure_reason only belongs on failed receipt")
    receipt = {"artifact_version": "phase18b2.delivery_execution_receipt.v2", "phase18a_binding": _binding(context), "delivery_execution_request_sha256": request["delivery_execution_request_sha256"], "delivery_profile_sha256": profile["delivery_profile_sha256"], "delivery_approval_bundle_sha256": request["delivery_approval_bundle_sha256"], "delivery_approval_subject_sha256": request["delivery_approval_subject_sha256"], "grade_execution_receipt_sha256": grade_execution["grade_execution_receipt_sha256"], "visual_qc_receipt_sha256": qc["visual_qc_receipt_sha256"], "mode": request["mode"], "evidence_origin": evidence_origin, "responses": envelopes, "status": status, "failure_reason": failure_reason, "failed_step_sequence": len(responses) if status == "failed" else None, "failed_action": request["steps"][len(responses) - 1]["action"] if status == "failed" else None}
    receipt["delivery_execution_receipt_sha256"] = canonical_sha256(receipt); _check(receipt, "delivery_execution_receipt"); validate_delivery_execution_receipt(receipt, context, request, profile, grade_plan, qc, style_card, grade_execution, grade_request); return receipt


def validate_delivery_execution_receipt(receipt: dict[str, Any], context: dict[str, Any], request: dict[str, Any], profile: dict[str, Any], grade_plan: dict[str, Any], qc: dict[str, Any], style_card: dict[str, Any], grade_execution: dict[str, Any], grade_request: dict[str, Any]) -> dict[str, Any]:
    _check(receipt, "delivery_execution_receipt"); _self_hash(receipt, "delivery_execution_receipt_sha256"); validate_delivery_execution_request(request, context, profile, grade_plan, qc, style_card, grade_execution, grade_request)
    if receipt["phase18a_binding"] != _binding(context) or receipt["mode"] != request["mode"] or receipt["delivery_execution_request_sha256"] != request["delivery_execution_request_sha256"] or receipt["delivery_profile_sha256"] != profile["delivery_profile_sha256"] or receipt["delivery_approval_bundle_sha256"] != request["delivery_approval_bundle_sha256"] or receipt["delivery_approval_subject_sha256"] != request["delivery_approval_subject_sha256"] or receipt["grade_execution_receipt_sha256"] != grade_execution["grade_execution_receipt_sha256"] or receipt["visual_qc_receipt_sha256"] != qc["visual_qc_receipt_sha256"]: raise BlueprintError("delivery receipt dependency binding mismatch")
    if receipt["status"] == "verified" and (request["mode"] != "execute" or receipt["evidence_origin"] != "davinci_resolve_live"): raise BlueprintError("verified delivery lacks live Resolve execution evidence")
    if request["mode"] == "execute" and receipt["status"] != "verified" and receipt["evidence_origin"] != "davinci_resolve_live": raise BlueprintError("attempted live delivery lost its live origin")
    if request["mode"] != "execute" and receipt["evidence_origin"] != "local_contract_validation": raise BlueprintError("non-live delivery claims live evidence")
    if len(receipt["responses"]) > len(request["steps"]): raise BlueprintError("delivery response journal exceeds request")
    decoded = []
    for index, row in enumerate(receipt["responses"], 1):
        if row["sequence"] != index or row["action"] != request["steps"][index - 1]["action"]: raise BlueprintError("delivery response sequence/action mismatch")
        parsed = json.loads(row["response_json"])
        if row["response_json"] != json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")): raise BlueprintError("delivery response JSON is not canonical")
        terminal = receipt["status"] == "failed" and index == len(receipt["responses"])
        if terminal:
            if not _vendor_error(parsed): raise BlueprintError("failed delivery must end in one vendor error")
        elif _vendor_error(parsed) or not _delivery_response_bound_to_step(request["steps"][index - 1]["action"], parsed, request["steps"][index - 1]): raise BlueprintError("delivery response does not match the real action")
        step = request["steps"][index - 1]
        if step["action"] == "validate_render_settings" and not terminal and parsed["settings"] != step["params"]["settings"]: raise BlueprintError("render validation settings mismatch")
        if step["action"] == "prepare_render_job" and not terminal:
            validation = parsed["validation"]
            if validation["settings"] != step["params"]["settings"] or parsed["format"] != step["params"]["format"] or parsed["codec"] != step["params"]["codec"] or validation["settings"].get("TargetDir") != step["params"]["target_dir"]: raise BlueprintError("prepare render response is not bound to the request")
        decoded.append(parsed)
    if receipt["status"] == "failed":
        if not receipt["failure_reason"] or not decoded or receipt["failed_step_sequence"] != len(decoded) or receipt["failed_action"] != request["steps"][len(decoded) - 1]["action"] or not _vendor_error(decoded[-1]): raise BlueprintError("failed delivery metadata mismatch")
    elif receipt["failure_reason"] is not None or receipt["failed_step_sequence"] is not None or receipt["failed_action"] is not None or (receipt["status"] in {"dry_run", "verified"} and len(decoded) != len(request["steps"])) or (receipt["status"] == "pending" and not (1 <= len(decoded) < len(request["steps"]))): raise BlueprintError("non-failed delivery metadata/journal mismatch")
    if receipt["status"] == "dry_run" and request["mode"] == "execute": raise BlueprintError("execute mode cannot produce dry-run evidence")
    has_prepare = any(step["action"] == "prepare_render_job" for step in request["steps"])
    has_execute = any(step["action"] == "safe_execute_delivery" for step in request["steps"])
    expected_bundle = profile["approval_bundle"]["approval_bundle_sha256"] if profile["status"] == "approved" else None
    expected_subject = profile["approval_bundle"]["subject_sha256"] if profile["status"] == "approved" else None
    if has_prepare != (profile["status"] == "approved" and request["mode"] != "execute") or has_execute != (profile["status"] == "approved" and request["mode"] == "execute") or request["delivery_approval_bundle_sha256"] != expected_bundle or request["delivery_approval_subject_sha256"] != expected_subject: raise BlueprintError("render/approval boundary mismatch")
    if receipt["status"] == "verified":
        if grade_execution["status"] != "executed_verified" or qc["status"] != "verified": raise BlueprintError("verified delivery is not downstream of verified finishing")
        expected_outputs = {str(Path(profile["output_root"]) / variant["filename"]) for variant in profile["variants"]}
        actual_outputs = {row["output_path"] for step, row in zip(request["steps"], decoded) if step["action"] == "safe_execute_delivery"}
        if actual_outputs != expected_outputs: raise BlueprintError("verified delivery output coverage is incomplete")
    return receipt


__all__ = ["build_style_card", "validate_style_card", "build_hdr_grade_plan", "validate_hdr_grade_plan", "build_grade_execution_request", "validate_grade_execution_request", "build_grade_execution_receipt", "validate_grade_execution_receipt", "build_visual_qc_receipt", "validate_visual_qc_receipt", "build_delivery_profile", "build_delivery_profile_approval", "validate_delivery_profile", "build_delivery_execution_request", "validate_delivery_execution_request", "build_delivery_execution_receipt", "validate_delivery_execution_receipt"]
