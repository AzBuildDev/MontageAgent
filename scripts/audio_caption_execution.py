"""Pure-local Phase 18B1 audio, caption, and Fairlight contracts.

This module never imports Resolve and never calls an MCP client.  It turns a
validated Phase 18A ``executed_verified`` receipt into evidence-bound local
artifacts and, only when explicitly requested, a journal of *real* vendored
actions.  The journal is inert until a future live executor supplies every
readback response; a caller supplied boolean can never mint an applied receipt.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

try:
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import BlueprintError, canonical_sha256, route
    from .resolve_execution import validate_resolve_execution_receipt
except ImportError:  # pragma: no cover
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import BlueprintError, canonical_sha256, route
    from resolve_execution import validate_resolve_execution_receipt

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = {
    "audio_evidence_manifest": "audio_evidence_manifest.schema.json",
    "caption_plan": "caption_plan.schema.json",
    "audio_finishing_plan": "audio_finishing_plan.schema.json",
    "audio_caption_execution_request": "audio_caption_execution_request.schema.json",
    "audio_caption_execution_receipt": "audio_caption_execution_receipt.schema.json",
}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SUPPORTED_PROFILES = {"talking_head", "story_montage", "clip_factory"}
CAPTION_LAYER_KINDS = {"captions", "subtitles"}
REAL_ACTIONS = {
    ("timeline", "set_current"),
    ("timeline", "get_current"),
    ("timeline", "get_track_count"),
    ("timeline", "safe_set_audio_properties"),
    ("timeline", "subtitle_generation_probe"),
    ("timeline", "get_transcript"),
    ("timeline_item", "get_unique_id"),
    ("timeline_item", "get_media_pool_item"),
    ("timeline_ai", "create_subtitles"),
}


def _schema(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "contracts" / SCHEMAS[name]).read_text(encoding="utf-8"))


def _check(value: Any, name: str) -> None:
    try:
        validate_schema(value, _schema(name))
    except ContractSchemaError as exc:
        raise BlueprintError(f"{name}: {exc}") from exc


def _sha(value: Any, label: str) -> None:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise BlueprintError(f"{label} must be a lowercase SHA-256")


def _self_hash(value: dict[str, Any], field: str) -> None:
    _sha(value.get(field), field)
    if value[field] != canonical_sha256({k: v for k, v in value.items() if k != field}):
        raise BlueprintError(f"{field} does not match canonical artifact")


def _finite_number(value: Any, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BlueprintError(f"{label} must be a finite number")
    import math
    if not math.isfinite(value):
        raise BlueprintError(f"{label} must be a finite number")


def _approval_rows_valid(decision_log: Any, context: dict[str, Any], *, subject_kind: str, subject_sha256: str, blueprint_sha256: str) -> None:
    if not isinstance(decision_log, list) or not decision_log:
        raise BlueprintError("approval bundle needs a non-empty decision log")
    expected_stages = set(route(context["phase17"]["blueprint"]["mode"], context["phase17"]["blueprint"]["production_profile"])["approval_gates"])
    previous = "0" * 64
    revisions: dict[str, int] = {}
    latest: dict[str, dict[str, Any]] = {}
    for row in decision_log:
        if not isinstance(row, dict) or set(row) != {"id", "revision", "actor", "created_at", "decision", "payload", "prev_hash", "entry_hash"}:
            raise BlueprintError("approval decision row is not closed")
        if not isinstance(row["id"], str) or not row["id"] or not isinstance(row["revision"], int) or isinstance(row["revision"], bool) or row["revision"] < 1 or not isinstance(row["actor"], str) or not row["actor"] or not isinstance(row["created_at"], str) or not row["created_at"]:
            raise BlueprintError("approval decision identity is invalid")
        payload = row["payload"]
        if row["decision"] != "human_approval" or row["actor"] != "human" or not isinstance(payload, dict) or set(payload) != {"blueprint_sha256", "subject_kind", "subject_sha256", "stage", "approved"} or payload["blueprint_sha256"] != blueprint_sha256 or payload["subject_kind"] != subject_kind or payload["subject_sha256"] != subject_sha256 or payload["stage"] not in expected_stages or not isinstance(payload["approved"], bool):
            raise BlueprintError("approval decision is not a legal human route approval")
        _sha(row["prev_hash"], "approval prev_hash"); _sha(row["entry_hash"], "approval entry_hash")
        if row["prev_hash"] != previous or row["entry_hash"] != canonical_sha256({k: v for k, v in row.items() if k != "entry_hash"}):
            raise BlueprintError("approval decision hash chain is invalid")
        expected_revision = revisions.get(row["id"], 0) + 1
        if row["revision"] != expected_revision:
            raise BlueprintError("approval decision revisions must be contiguous")
        revisions[row["id"]] = row["revision"]; latest[row["id"]] = row; previous = row["entry_hash"]
    if not any(row["payload"]["approved"] is True for row in latest.values()):
        raise BlueprintError("approval bundle has no latest non-revoked approval")


def build_audio_approval_bundle(context: dict[str, Any], *, subject_kind: str, subject_sha256: str, decision_log: list[dict[str, Any]]) -> dict[str, Any]:
    if subject_kind not in {"caption_plan", "audio_finishing_plan"}:
        raise BlueprintError("approval subject kind is unsupported")
    _sha(subject_sha256, "approval subject SHA")
    binding = _binding(context)
    bundle = {"artifact_version": "phase18b1.approval.v1", "project_id": context["phase17"]["blueprint"]["blueprint_id"], "blueprint_sha256": binding["blueprint_sha256"], "subject_kind": subject_kind, "subject_sha256": subject_sha256, "decision_log": copy.deepcopy(decision_log)}
    _approval_rows_valid(bundle["decision_log"], context, subject_kind=subject_kind, subject_sha256=subject_sha256, blueprint_sha256=bundle["blueprint_sha256"])
    bundle["approval_bundle_sha256"] = canonical_sha256(bundle)
    return bundle


def validate_audio_approval_bundle(bundle: dict[str, Any], context: dict[str, Any], *, subject_kind: str, subject_sha256: str) -> dict[str, Any]:
    if not isinstance(bundle, dict) or set(bundle) != {"artifact_version", "project_id", "blueprint_sha256", "subject_kind", "subject_sha256", "decision_log", "approval_bundle_sha256"} or bundle["artifact_version"] != "phase18b1.approval.v1" or bundle["project_id"] != context["phase17"]["blueprint"]["blueprint_id"] or bundle["subject_kind"] != subject_kind or bundle["subject_sha256"] != subject_sha256:
        raise BlueprintError("approval bundle binding or shape is invalid")
    _self_hash(bundle, "approval_bundle_sha256")
    expected = _binding(context)["blueprint_sha256"]
    if bundle["blueprint_sha256"] != expected:
        raise BlueprintError("approval bundle blueprint binding mismatch")
    _approval_rows_valid(bundle["decision_log"], context, subject_kind=subject_kind, subject_sha256=subject_sha256, blueprint_sha256=expected)
    return bundle


def build_audio_measurement_artifact(context: dict[str, Any], manifest: dict[str, Any], *, raw_report: dict[str, Any]) -> dict[str, Any]:
    validate_audio_evidence_manifest(manifest, context)
    if not isinstance(raw_report, dict) or set(raw_report) != {"timeline_item_id", "loudness", "peak"} or raw_report["timeline_item_id"] != manifest["phase18a_binding"]["duplicate_timeline"]["id"]:
        raise BlueprintError("measurement raw report must bind the duplicate timeline")
    for key in ("loudness", "peak"):
        value = raw_report[key]
        if value is not None and (not isinstance(value, dict) or set(value) != {"value", "unit"} or not isinstance(value["unit"], str) or not value["unit"]):
            raise BlueprintError("measurement raw report value shape is invalid")
        if value is not None:
            _finite_number(value["value"], f"measurement {key}")
    raw_json = json.dumps(raw_report, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    artifact = {"artifact_version": "phase18b1.measurement.v1", "phase18a_binding": manifest["phase18a_binding"], "audio_evidence_manifest_sha256": manifest["audio_evidence_manifest_sha256"], "raw_report_json": raw_json, "raw_report_sha256": canonical_sha256(raw_report), "loudness": raw_report["loudness"], "peak": raw_report["peak"]}
    artifact["measurement_sha256"] = canonical_sha256(artifact)
    return artifact


def validate_audio_measurement_artifact(artifact: dict[str, Any], context: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(artifact, dict) or set(artifact) != {"artifact_version", "phase18a_binding", "audio_evidence_manifest_sha256", "raw_report_json", "raw_report_sha256", "loudness", "peak", "measurement_sha256"} or artifact["artifact_version"] != "phase18b1.measurement.v1":
        raise BlueprintError("measurement artifact shape is invalid")
    _self_hash(artifact, "measurement_sha256"); validate_audio_evidence_manifest(manifest, context)
    if artifact["phase18a_binding"] != manifest["phase18a_binding"] or artifact["audio_evidence_manifest_sha256"] != manifest["audio_evidence_manifest_sha256"]:
        raise BlueprintError("measurement artifact binding mismatch")
    try: raw = json.loads(artifact["raw_report_json"])
    except (TypeError, json.JSONDecodeError) as exc: raise BlueprintError("measurement raw report is not JSON") from exc
    if artifact["raw_report_json"] != json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")) or canonical_sha256(raw) != artifact["raw_report_sha256"] or raw != {"timeline_item_id": manifest["phase18a_binding"]["duplicate_timeline"]["id"], "loudness": artifact["loudness"], "peak": artifact["peak"]}:
        raise BlueprintError("measurement raw report projection mismatch")
    return artifact


def _frac(value: Any, label: str) -> Fraction:
    try:
        if isinstance(value, dict):
            if set(value) != {"numerator", "denominator"}:
                raise ValueError
            result = Fraction(value["numerator"], value["denominator"])
        else:
            result = Fraction(str(value))
    except (ValueError, TypeError, ZeroDivisionError, KeyError) as exc:
        raise BlueprintError(f"invalid {label} rational") from exc
    if result <= 0:
        raise BlueprintError(f"{label} must be positive")
    return result


def _binding(context: dict[str, Any]) -> dict[str, Any]:
    required = {"executed_receipt", "request", "bound", "inventory", "handoff", "phase17"}
    if not isinstance(context, dict) or set(context) != required:
        raise BlueprintError("Phase18A binding must contain the exact six input artifacts")
    receipt = context["executed_receipt"]
    request = context["request"]
    bound = context["bound"]
    inventory = context["inventory"]
    handoff = context["handoff"]
    phase17 = context["phase17"]
    validate_resolve_execution_receipt(receipt, request, bound, handoff, inventory, phase17)
    if receipt.get("status") != "executed_verified":
        raise BlueprintError("Phase18B1 requires a Phase18A executed_verified receipt")
    duplicate = {
        "id": receipt["duplicate_timeline_id"],
        "name": inventory["duplicate_timeline"]["timeline_name"],
        "index": inventory["duplicate_timeline"]["timeline_index"],
    }
    if duplicate["id"] != inventory["duplicate_timeline"]["timeline_id"]:
        raise BlueprintError("Phase18A duplicate identity is inconsistent")
    return {
        "phase18a_executed_receipt_sha256": receipt["resolve_execution_receipt_sha256"],
        "phase18a_execution_request_sha256": request["resolve_execution_request_sha256"],
        "bound_resolve_edit_plan_sha256": bound["bound_resolve_edit_plan_sha256"],
        "resolve_media_inventory_sha256": inventory["resolve_media_inventory_sha256"],
        "phase17_execution_handoff_sha256": handoff["phase17_execution_handoff_sha256"],
        "blueprint_sha256": canonical_sha256(phase17["blueprint"]),
        "duplicate_timeline": duplicate,
    }


def _check_binding(binding: dict[str, Any], context: dict[str, Any]) -> None:
    expected = _binding(context)
    if binding != expected:
        raise BlueprintError("Phase18A binding is not an exact projection of the executed chain")


def _cue_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_audio_evidence_manifest(
    context: dict[str, Any], *, timeline_fps: dict[str, int], timeline_start_frame: int,
    timeline_end_frame: int, origin: str, evidence_sha256: str, cues: list[dict[str, Any]],
    language: str | None = None, language_evidence_sha256: str | None = None,
    review_evidence: dict[str, Any] | None = None,
    heard_audio: bool = False,
) -> dict[str, Any]:
    binding = _binding(context)
    if origin not in {"local_transcript_review", "resolve_get_transcript_readback"}:
        raise BlueprintError("audio evidence must come from reviewed/heard audio or an exact transcript")
    if heard_audio is not False:
        raise BlueprintError("transcript evidence cannot claim separately heard audio")
    expected_kind = "local_transcript_review" if origin == "local_transcript_review" else "resolve_transcript_readback"
    if not isinstance(review_evidence, dict) or set(review_evidence) != {"artifact_version", "kind", "raw_text", "raw_cues", "raw_sha256"} or review_evidence["artifact_version"] != "phase18b1.audio_review.v1" or review_evidence["kind"] != expected_kind:
        raise BlueprintError("audio evidence requires a closed-world transcript review artifact")
    raw = {"text": review_evidence["raw_text"], "cues": review_evidence["raw_cues"]}
    if review_evidence["raw_sha256"] != canonical_sha256(raw):
        raise BlueprintError("audio review artifact raw SHA mismatch")
    _sha(evidence_sha256, "evidence_sha256")
    fps = _frac(timeline_fps, "timeline_fps")
    if isinstance(timeline_start_frame, bool) or isinstance(timeline_end_frame, bool) or timeline_end_frame <= timeline_start_frame:
        raise BlueprintError("audio evidence timeline range must be half-open and non-empty")
    if language is not None and (not language or not language_evidence_sha256):
        raise BlueprintError("language requires separate evidence")
    if language_evidence_sha256:
        _sha(language_evidence_sha256, "language_evidence_sha256")
    normalized = []
    previous_end = timeline_start_frame
    seen = set()
    for order, cue in enumerate(cues, 1):
        if set(cue) - {"cue_id", "order", "start_frame", "end_frame", "text", "cue_text_sha256", "evidence_sha256", "language", "speaker", "speaker_evidence_sha256"}:
            raise BlueprintError("audio cue contains unknown fields")
        cue_id = cue.get("cue_id")
        start, end, text_value = cue.get("start_frame"), cue.get("end_frame"), cue.get("text")
        if not isinstance(cue_id, str) or not cue_id or cue_id in seen:
            raise BlueprintError("audio cue ids must be unique")
        if isinstance(start, bool) or not isinstance(start, int) or isinstance(end, bool) or not isinstance(end, int) or end <= start:
            raise BlueprintError("audio cue range must be half-open")
        if start < timeline_start_frame or end > timeline_end_frame or start < previous_end:
            raise BlueprintError("audio cue is overlapping or outside the timeline")
        if not isinstance(text_value, str) or not text_value or text_value != text_value.strip():
            raise BlueprintError("audio cue text must be exact, non-empty, and not normalized")
        if cue.get("cue_text_sha256") != _cue_sha(text_value):
            raise BlueprintError("audio cue text SHA mismatch")
        _sha(cue.get("evidence_sha256"), "cue evidence_sha256")
        if cue.get("language") is not None:
            if cue.get("language") != language or not language_evidence_sha256:
                raise BlueprintError("cue language requires manifest evidence and consistency")
        if cue.get("speaker") is not None:
            if not cue.get("speaker") or not cue.get("speaker_evidence_sha256"):
                raise BlueprintError("speaker labels require evidence")
            _sha(cue["speaker_evidence_sha256"], "speaker_evidence_sha256")
        if cue.get("order", order) != order:
            raise BlueprintError("audio cue order is not deterministic")
        row = {"cue_id": cue_id, "order": order, "start_frame": start, "end_frame": end, "text": text_value, "cue_text_sha256": cue["cue_text_sha256"], "evidence_sha256": cue["evidence_sha256"], "language": cue.get("language"), "speaker": cue.get("speaker"), "speaker_evidence_sha256": cue.get("speaker_evidence_sha256")}
        normalized.append(row); seen.add(cue_id); previous_end = end
    raw_text = " ".join(c["text"] for c in normalized if c["text"])
    if review_evidence["raw_text"] != raw_text or review_evidence["raw_cues"] != [{"text": c["text"], "start": c["start_frame"], "end": c["end_frame"]} for c in normalized]:
        raise BlueprintError("audio review artifact does not project the supplied cues")
    if evidence_sha256 != review_evidence["raw_sha256"]:
        raise BlueprintError("review evidence SHA must anchor the manifest evidence SHA")
    for cue, raw_cue in zip(normalized, review_evidence["raw_cues"]):
        if cue["evidence_sha256"] != canonical_sha256(raw_cue):
            raise BlueprintError("cue evidence SHA must bind its raw review cue")
    artifact = {
        "artifact_version": "phase18b1.v1", "phase18a_binding": binding,
        "review": {"status": "reviewed", "origin": origin, "evidence_sha256": evidence_sha256, "heard_audio": False, "transcript_exact": bool(cues), "review_evidence": review_evidence},
        "timeline": {"fps": {"numerator": fps.numerator, "denominator": fps.denominator}, "start_frame": timeline_start_frame, "end_frame": timeline_end_frame},
        "audio_origin": origin, "language": language, "language_evidence_sha256": language_evidence_sha256, "cues": normalized,
    }
    artifact["audio_evidence_manifest_sha256"] = canonical_sha256(artifact)
    _check(artifact, "audio_evidence_manifest")
    return artifact


def validate_audio_evidence_manifest(manifest: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    _check(manifest, "audio_evidence_manifest"); _self_hash(manifest, "audio_evidence_manifest_sha256")
    _check_binding(manifest["phase18a_binding"], context)
    if manifest["audio_origin"] == "audio_not_reviewed" or manifest["review"]["status"] != "reviewed":
        raise BlueprintError("image-only or unreviewed audio cannot become audio evidence")
    expected = build_audio_evidence_manifest(context, timeline_fps=manifest["timeline"]["fps"], timeline_start_frame=manifest["timeline"]["start_frame"], timeline_end_frame=manifest["timeline"]["end_frame"], origin=manifest["audio_origin"], evidence_sha256=manifest["review"]["evidence_sha256"], cues=manifest["cues"], language=manifest["language"], language_evidence_sha256=manifest["language_evidence_sha256"], heard_audio=manifest["review"]["heard_audio"], review_evidence=manifest["review"]["review_evidence"])
    if expected != manifest:
        raise BlueprintError("audio evidence manifest is not the deterministic projection of reviewed evidence")
    return manifest


def _profile_supports_captions(profile: str, phase17: dict[str, Any]) -> bool:
    if profile == "talking_head":
        return True
    if profile not in {"story_montage", "clip_factory"}:
        return False
    layers = phase17["blueprint"].get("support_layers", [])
    if not isinstance(layers, list):
        return False
    return any(
        isinstance(layer, dict)
        and set(layer) == {"id", "kind", "purpose"}
        and isinstance(layer.get("id"), str) and layer["id"]
        and isinstance(layer.get("purpose"), str) and layer["purpose"]
        and layer.get("kind") in CAPTION_LAYER_KINDS
        for layer in layers
    )


def build_caption_plan(
    context: dict[str, Any], manifest: dict[str, Any], *, profile: str,
    deliverable_profile_sha256: str, format: str, style: dict[str, Any],
    safe_area: dict[str, Any], line_break_policy: dict[str, Any],
    text_decisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    validate_audio_evidence_manifest(manifest, context)
    if profile not in SUPPORTED_PROFILES or not _profile_supports_captions(profile, context["phase17"]):
        raise BlueprintError("profile/caption support-layer policy fails closed")
    if profile == "talking_head" and not manifest["cues"]:
        raise BlueprintError("talking_head captions require transcript-first cues")
    _sha(deliverable_profile_sha256, "deliverable_profile_sha256")
    if format not in {"srt", "vtt"}:
        raise BlueprintError("caption sidecar format must be srt or vtt")
    if not isinstance(style, dict) or set(style) != {"name", "font_family", "font_size", "color"}:
        raise BlueprintError("caption style is not the closed-world style policy")
    if not isinstance(safe_area, dict) or set(safe_area) != {"left", "right", "top", "bottom"}:
        raise BlueprintError("caption safe-area policy is incomplete")
    if not isinstance(line_break_policy, dict) or set(line_break_policy) != {"mode", "max_lines", "max_chars_per_line"} or line_break_policy["mode"] not in {"preserve", "single", "double"}:
        raise BlueprintError("caption line-break policy is invalid")
    decisions = text_decisions or [{"cue_id": c["cue_id"], "mode": "verbatim", "proof_sha256": c["cue_text_sha256"]} for c in manifest["cues"]]
    by_id = {row.get("cue_id"): row for row in decisions}
    cues = []
    for source in manifest["cues"]:
        decision = by_id.get(source["cue_id"])
        if not decision or set(decision) != {"cue_id", "mode", "proof_sha256"} or decision["mode"] != "verbatim":
            raise BlueprintError("B1 captions are verbatim-only; edited text requires a later approval contract")
        _sha(decision["proof_sha256"], "text decision proof_sha256")
        if decision["proof_sha256"] != source["cue_text_sha256"]:
            raise BlueprintError("verbatim caption decision does not preserve cue text proof")
        cues.append({"cue_id": source["cue_id"], "order": source["order"], "start_frame": source["start_frame"], "end_frame": source["end_frame"], "text": source["text"], "cue_text_sha256": source["cue_text_sha256"], "text_decision": decision["mode"], "text_decision_proof_sha256": decision["proof_sha256"]})
    if len(by_id) != len(cues):
        raise BlueprintError("caption decisions must cover cues exactly once")
    plan = {"artifact_version": "phase18b1.v1", "phase18a_binding": context and manifest["phase18a_binding"], "audio_evidence_manifest_sha256": manifest["audio_evidence_manifest_sha256"], "profile": profile, "deliverable_profile_sha256": deliverable_profile_sha256, "format": format, "language": manifest["language"], "timeline": manifest["timeline"], "style": style, "safe_area": safe_area, "line_break_policy": line_break_policy, "cues": cues}
    plan["caption_plan_sha256"] = canonical_sha256(plan); _check(plan, "caption_plan")
    return plan


def validate_caption_plan(plan: dict[str, Any], context: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    _check(plan, "caption_plan"); _self_hash(plan, "caption_plan_sha256")
    validate_audio_evidence_manifest(manifest, context)
    if plan["phase18a_binding"] != manifest["phase18a_binding"] or plan["audio_evidence_manifest_sha256"] != manifest["audio_evidence_manifest_sha256"]:
        raise BlueprintError("caption plan evidence binding mismatch")
    expected = build_caption_plan(context, manifest, profile=plan["profile"], deliverable_profile_sha256=plan["deliverable_profile_sha256"], format=plan["format"], style=plan["style"], safe_area=plan["safe_area"], line_break_policy=plan["line_break_policy"], text_decisions=[{"cue_id": c["cue_id"], "mode": c["text_decision"], "proof_sha256": c["text_decision_proof_sha256"]} for c in plan["cues"]])
    if expected != plan:
        raise BlueprintError("caption plan is not the deterministic projection of evidence")
    return plan


def _locator(value: dict[str, Any]) -> dict[str, Any]:
    required = {"track_type", "track_index", "item_index", "timeline_item_id", "media_pool_item_id"}
    if set(value) != required or value["track_type"] != "audio" or not isinstance(value["track_index"], int) or value["track_index"] < 1 or not isinstance(value["item_index"], int) or value["item_index"] < 0:
        raise BlueprintError("audio target locator is unsafe or incomplete")
    if not value["timeline_item_id"] or not value["media_pool_item_id"]:
        raise BlueprintError("audio locator needs timeline and MediaPool identities")
    return value


def build_audio_finishing_plan(context: dict[str, Any], manifest: dict[str, Any], *, profile: str, targets: list[dict[str, Any]], operations: list[dict[str, Any]], capability_readback: dict[str, Any], measurement: dict[str, Any] | None = None, loudness_target: dict[str, Any] | None = None, peak_target: dict[str, Any] | None = None) -> dict[str, Any]:
    validate_audio_evidence_manifest(manifest, context)
    if profile not in SUPPORTED_PROFILES or profile == "clip_factory":
        raise BlueprintError("audio finishing profile is unsupported or clip_factory is not independently executable")
    if not isinstance(capability_readback, list) or not capability_readback:
        raise BlueprintError("audio finishing requires one verified boundary report per target")
    normalized_targets = [_locator(copy.deepcopy(row)) for row in targets]
    if len({(row["track_index"], row["item_index"]) for row in normalized_targets}) != len(normalized_targets):
        raise BlueprintError("audio target locators must be unique")
    if len({row["timeline_item_id"] for row in normalized_targets}) != len(normalized_targets):
        raise BlueprintError("audio target timeline identities must be unique")
    capability_by_id = {}
    normalized_capabilities = []
    for capability in capability_readback:
        if not isinstance(capability, dict) or capability.get("action") != "timeline.audio_mix_capability_report":
            raise BlueprintError("capability evidence must be a content-addressed boundary report")
        if "raw_report_json" in capability:
            allowed_raw_keys = {"action", "timeline_item_id", "media_pool_item_id", "raw_report_json", "response_sha256"}
            allowed_projected_keys = allowed_raw_keys | {"report"}
            if set(capability) not in [allowed_raw_keys, allowed_projected_keys]:
                raise BlueprintError("raw capability evidence has unknown fields")
            if not isinstance(capability["raw_report_json"], str):
                raise BlueprintError("raw capability evidence must be canonical JSON text")
            try:
                raw = json.loads(capability["raw_report_json"])
            except json.JSONDecodeError as exc:
                raise BlueprintError("raw capability evidence is not JSON") from exc
            canonical_json = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if capability["raw_report_json"] != canonical_json or capability["response_sha256"] != canonical_sha256(raw):
                raise BlueprintError("capability response SHA does not bind raw boundary report")
            if set(raw) != {"capabilities", "track", "item", "voice_isolation", "audio_mapping", "transcription", "fairlight_presets", "project_methods", "mix_recommendations"}:
                raise BlueprintError("raw capability report is not the complete vendor boundary shape")
            summary = ((raw.get("item") or {}).get("summary") if isinstance(raw.get("item"), dict) else None)
            supported = (((raw.get("capabilities") or {}).get("supported") or {}).get("item_state") if isinstance(raw.get("capabilities"), dict) else None)
            if not isinstance(summary, dict) or summary.get("timeline_item_id") != capability["timeline_item_id"] or summary.get("media_pool_item_id") != capability["media_pool_item_id"] or summary.get("track_type") != "audio" or not isinstance(summary.get("track_index"), int) or isinstance(summary.get("track_index"), bool):
                raise BlueprintError("raw capability report item summary does not bind locator")
            normalized = {"item_audio_property_readback": isinstance(supported, list) and "timeline item audio property readback" in supported}
            if not normalized["item_audio_property_readback"]:
                raise BlueprintError("capability report does not support audio property readback")
            if "report" in capability and capability["report"] != normalized:
                raise BlueprintError("capability normalized projection does not match raw report")
            capability = {"action": capability["action"], "timeline_item_id": capability["timeline_item_id"], "media_pool_item_id": capability["media_pool_item_id"], "raw_report_json": capability["raw_report_json"], "report": normalized, "response_sha256": capability["response_sha256"]}
        if set(capability) != {"action", "timeline_item_id", "media_pool_item_id", "raw_report_json", "report", "response_sha256"}:
            raise BlueprintError("capability artifact must retain canonical raw evidence")
        _sha(capability["response_sha256"], "capability response_sha256")
        if not isinstance(capability["report"], dict) or set(capability["report"]) != {"item_audio_property_readback"} or capability["report"]["item_audio_property_readback"] is not True:
            raise BlueprintError("capability normalized projection is invalid")
        key = capability["timeline_item_id"]
        if key in capability_by_id:
            raise BlueprintError("duplicate capability evidence")
        capability_by_id[key] = capability
        normalized_capabilities.append(capability)
    if set(capability_by_id) != {row["timeline_item_id"] for row in normalized_targets}:
        raise BlueprintError("capability evidence must cover every target exactly once")
    for target in normalized_targets:
        summary = json.loads(capability_by_id[target["timeline_item_id"]]["raw_report_json"])["item"]["summary"]
        capability = capability_by_id[target["timeline_item_id"]]
        if capability["media_pool_item_id"] != target["media_pool_item_id"] or summary.get("timeline_item_id") != target["timeline_item_id"] or summary.get("media_pool_item_id") != target["media_pool_item_id"] or summary.get("track_index") != target["track_index"] or summary.get("track_type") != target["track_type"]:
            raise BlueprintError("capability item summary track locator mismatch")
    target_ids = {row["timeline_item_id"] for row in normalized_targets}
    operation_ids = [row.get("timeline_item_id") for row in operations] if isinstance(operations, list) else []
    if len(operations) != len(normalized_targets) or len(set(operation_ids)) != len(operation_ids) or set(operation_ids) != target_ids or not operations or any(set(row) != {"timeline_item_id", "properties"} or not isinstance(row["properties"], dict) or not row["properties"] for row in operations):
        raise BlueprintError("audio finishing operations must target explicit locators")
    for row in operations:
        if any(key not in {"Volume", "Pan", "AudioSyncOffsetIsManual", "AudioSyncOffset"} for key in row["properties"]):
            raise BlueprintError("unsupported audio property")
        target = next(item for item in normalized_targets if item["timeline_item_id"] == row["timeline_item_id"])
        capability = capability_by_id[row["timeline_item_id"]]
        if capability["report"].get("item_audio_property_readback") is not True:
            raise BlueprintError("audio operation exceeds the verified capability boundary")
    if loudness_target is not None or peak_target is not None:
        if not measurement:
            raise BlueprintError("loudness/peak target requires a real measurement artifact")
        validate_audio_measurement_artifact(measurement, context, manifest)
        for key, target in (("loudness", loudness_target), ("peak", peak_target)):
            if target is None:
                continue
            if not isinstance(target, dict) or set(target) != {"value", "unit"} or not isinstance(target["unit"], str) or not target["unit"]:
                raise BlueprintError(f"{key} target shape is invalid")
            _finite_number(target["value"], f"{key} target")
            measured = measurement[key]
            if measured is None or measured["unit"] != target["unit"]:
                raise BlueprintError(f"{key} target requires a measurement in the same unit")
    elif measurement is not None:
        raise BlueprintError("measurement artifact is only valid when a loudness or peak target is supplied")
    status = "ready_for_approval"
    normalized_targets = sorted(normalized_targets, key=lambda row: (row["track_index"], row["item_index"], row["timeline_item_id"]))
    plan = {"artifact_version": "phase18b1.v1", "phase18a_binding": manifest["phase18a_binding"], "audio_evidence_manifest_sha256": manifest["audio_evidence_manifest_sha256"], "profile": profile, "status": status, "targets": normalized_targets, "operations": sorted(copy.deepcopy(operations), key=lambda row: row["timeline_item_id"]), "capability_readback": sorted(copy.deepcopy(normalized_capabilities), key=lambda row: row["timeline_item_id"]), "measurement": measurement, "loudness_target": loudness_target, "peak_target": peak_target, "external_generation": False}
    plan["audio_finishing_plan_sha256"] = canonical_sha256(plan); _check(plan, "audio_finishing_plan"); return plan


def validate_audio_finishing_plan(plan: dict[str, Any], context: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    _check(plan, "audio_finishing_plan"); _self_hash(plan, "audio_finishing_plan_sha256")
    validate_audio_evidence_manifest(manifest, context)
    if plan["phase18a_binding"] != manifest["phase18a_binding"] or plan["audio_evidence_manifest_sha256"] != manifest["audio_evidence_manifest_sha256"]:
        raise BlueprintError("audio finishing binding mismatch")
    if plan["status"] not in {"ready_for_approval"}:
        raise BlueprintError("audio finishing plan is not ready_for_approval")
    expected = build_audio_finishing_plan(
        context, manifest, profile=plan["profile"], targets=plan["targets"],
        operations=plan["operations"], capability_readback=plan["capability_readback"],
        measurement=plan["measurement"], loudness_target=plan["loudness_target"],
        peak_target=plan["peak_target"],
    )
    if expected != plan:
        raise BlueprintError("audio finishing plan is not the deterministic projection of evidence")
    return plan


def _current_step(sequence: int, duplicate: dict[str, Any], *, mutation: bool = False) -> list[dict[str, Any]]:
    return [
        {"sequence": sequence, "tool": "timeline", "action": "set_current", "params": {"index": duplicate["index"]}, "readback_required": False},
        {"sequence": sequence + 1, "tool": "timeline", "action": "get_current", "params": {}, "readback_required": True},
    ]


def build_audio_caption_execution_request(context: dict[str, Any], manifest: dict[str, Any], *, caption_plan: dict[str, Any] | None = None, finishing_plan: dict[str, Any] | None = None, approval_bundle: dict[str, Any] | None = None, mode: str = "dry_run", generate_subtitles: bool = False) -> dict[str, Any]:
    validate_audio_evidence_manifest(manifest, context)
    if caption_plan is not None:
        validate_caption_plan(caption_plan, context, manifest)
    if finishing_plan is not None:
        validate_audio_finishing_plan(finishing_plan, context, manifest)
    if mode not in {"dry_run", "generate", "apply", "review"}:
        raise BlueprintError("invalid audio/caption execution mode")
    if mode in {"generate", "apply"}:
        if approval_bundle is None:
            raise BlueprintError("mutation requires a validated approval bundle")
        subject_kind = "caption_plan" if mode == "generate" else "audio_finishing_plan"
        subject_sha256 = caption_plan["caption_plan_sha256"] if mode == "generate" else finishing_plan["audio_finishing_plan_sha256"]
        validate_audio_approval_bundle(approval_bundle, context, subject_kind=subject_kind, subject_sha256=subject_sha256)
    elif approval_bundle is not None:
        raise BlueprintError("non-mutating modes cannot carry a mutation approval bundle")
    if mode == "dry_run" and generate_subtitles:
        raise BlueprintError("dry_run cannot request subtitle generation")
    if mode == "generate" and (not caption_plan or finishing_plan is not None or not generate_subtitles):
        raise BlueprintError("generate mode is exclusively caption generation")
    if mode == "apply" and (not finishing_plan or caption_plan is not None or generate_subtitles):
        raise BlueprintError("apply mode is exclusively persistent audio finishing")
    if mode == "review" and (caption_plan is not None or finishing_plan is not None or generate_subtitles):
        raise BlueprintError("review mode is exclusively a no-change transcript/readback confirmation")
    if mode == "apply" and finishing_plan and finishing_plan.get("status") != "ready_for_approval":
        raise BlueprintError("apply mode requires a ready_for_approval finishing plan")
    if mode == "dry_run" and not (caption_plan or finishing_plan):
        raise BlueprintError("dry_run request has no staged work")
    duplicate = manifest["phase18a_binding"]["duplicate_timeline"]
    steps: list[dict[str, Any]] = []
    seq = 1
    if mode == "review":
        steps += _current_step(seq, duplicate); seq += 2
        steps.append({"sequence": seq, "tool": "timeline", "action": "get_transcript", "params": {"with_timecodes": True}, "readback_required": True}); seq += 1
    # No synthetic macro is used.  This is the exact current-timeline guard.
    if caption_plan and generate_subtitles:
        steps += _current_step(seq, duplicate); seq += 2
        # The fixed vendor normalizer ignores human-readable language/line-break
        # keys unless Resolve enum constants are supplied. B1 deliberately uses
        # vendor defaults; plan settings remain local sidecar policy only.
        steps.append({"sequence": seq, "tool": "timeline", "action": "subtitle_generation_probe", "params": {"settings": {}, "allow_generate": mode == "generate"}, "readback_required": True}); seq += 1
        steps += [{"sequence": seq, "tool": "timeline", "action": "get_track_count", "params": {"track_type": "subtitle"}, "readback_required": True}, {"sequence": seq + 1, "tool": "timeline", "action": "get_transcript", "params": {"with_timecodes": True}, "readback_required": True}]; seq += 2
    if finishing_plan:
        operations_by_id = {op["timeline_item_id"]: op for op in finishing_plan["operations"]}
        for target in finishing_plan["targets"]:
            op = operations_by_id.get(target["timeline_item_id"])
            if op is None:
                raise BlueprintError("finishing operation has no exact target mapping")
            steps += _current_step(seq, duplicate); seq += 2
            params = {"track_type": target["track_type"], "track_index": target["track_index"], "item_index": target["item_index"]}
            steps.append({"sequence": seq, "tool": "timeline_item", "action": "get_unique_id", "params": params, "readback_required": True}); seq += 1
            steps.append({"sequence": seq, "tool": "timeline_item", "action": "get_media_pool_item", "params": params, "readback_required": True}); seq += 1
            steps.append({"sequence": seq, "tool": "timeline", "action": "safe_set_audio_properties", "params": {**params, "properties": op["properties"], "restore": False, "dry_run": mode == "dry_run"}, "readback_required": True}); seq += 1
    request = {"artifact_version": "phase18b1.v1", "phase18a_binding": manifest["phase18a_binding"], "audio_evidence_manifest_sha256": manifest["audio_evidence_manifest_sha256"], "caption_plan_sha256": caption_plan["caption_plan_sha256"] if caption_plan else None, "audio_finishing_plan_sha256": finishing_plan["audio_finishing_plan_sha256"] if finishing_plan else None, "approval_bundle_sha256": approval_bundle["approval_bundle_sha256"] if approval_bundle else None, "item_bindings": copy.deepcopy(finishing_plan["targets"] if finishing_plan else []), "mode": mode, "generate_subtitles": bool(generate_subtitles), "steps": steps, "custom_caption_delivery": "sidecar_only", "external_actions": {"cloud": False, "tts": False, "music_generation": False}}
    request["audio_caption_execution_request_sha256"] = canonical_sha256(request); _check(request, "audio_caption_execution_request"); return request


def validate_audio_caption_execution_request(request: dict[str, Any], context: dict[str, Any], manifest: dict[str, Any], caption_plan: dict[str, Any] | None = None, finishing_plan: dict[str, Any] | None = None, approval_bundle: dict[str, Any] | None = None) -> dict[str, Any]:
    _check(request, "audio_caption_execution_request"); _self_hash(request, "audio_caption_execution_request_sha256")
    validate_audio_evidence_manifest(manifest, context)
    if request["phase18a_binding"] != manifest["phase18a_binding"] or request["audio_evidence_manifest_sha256"] != manifest["audio_evidence_manifest_sha256"]:
        raise BlueprintError("execution request binding mismatch")
    if (request["caption_plan_sha256"] is not None) != (caption_plan is not None):
        raise BlueprintError("caption plan artifact/hash must be supplied together")
    if (request["audio_finishing_plan_sha256"] is not None) != (finishing_plan is not None):
        raise BlueprintError("finishing plan artifact/hash must be supplied together")
    if caption_plan is not None and request["caption_plan_sha256"] != caption_plan["caption_plan_sha256"]:
        raise BlueprintError("execution request caption plan binding mismatch")
    if finishing_plan is not None and request["audio_finishing_plan_sha256"] != finishing_plan["audio_finishing_plan_sha256"]:
        raise BlueprintError("execution request audio finishing plan binding mismatch")
    if (request["approval_bundle_sha256"] is not None) != (approval_bundle is not None):
        raise BlueprintError("approval bundle artifact/hash must be supplied together")
    if approval_bundle is not None:
        subject_kind = "caption_plan" if request["mode"] == "generate" else "audio_finishing_plan"
        subject_sha256 = caption_plan["caption_plan_sha256"] if request["mode"] == "generate" else finishing_plan["audio_finishing_plan_sha256"]
        if request["approval_bundle_sha256"] != approval_bundle["approval_bundle_sha256"]:
            raise BlueprintError("execution request approval bundle binding mismatch")
        validate_audio_approval_bundle(approval_bundle, context, subject_kind=subject_kind, subject_sha256=subject_sha256)
    if finishing_plan is not None and request["item_bindings"] != finishing_plan["targets"]:
        raise BlueprintError("execution request item locator binding mismatch")
    expected = build_audio_caption_execution_request(
        context, manifest, caption_plan=caption_plan, finishing_plan=finishing_plan, approval_bundle=approval_bundle,
        mode=request["mode"], generate_subtitles=request["generate_subtitles"],
    )
    if expected != request:
        raise BlueprintError("execution request is not the exact deterministic projection of supplied plans")
    last = 0
    for step in request["steps"]:
        if step["sequence"] != last + 1 or (step["tool"], step["action"]) not in REAL_ACTIONS:
            raise BlueprintError("execution request has an unknown, reordered, or synthetic MCP step")
        if step["action"] == "set_current" and step["params"] != {"index": manifest["phase18a_binding"]["duplicate_timeline"]["index"]}:
            raise BlueprintError("request selects the wrong duplicate timeline index")
        if step["action"] == "safe_set_audio_properties" and (step["params"].get("restore") is not False or step["params"].get("dry_run") != (request["mode"] == "dry_run")):
            raise BlueprintError("persistent audio write must explicitly use restore:false and correct dry-run mode")
        last = step["sequence"]
    return request


def _response_success(response: dict[str, Any]) -> bool:
    return isinstance(response, dict) and response.get("success") is True


def _is_vendor_error(response: Any) -> bool:
    if not isinstance(response, dict) or set(response) != {"error"} or not isinstance(response["error"], dict):
        return False
    body = response["error"]
    required = {"message", "code", "category", "retryable"}
    return required.issubset(body) and not (set(body) - required - {"reason", "remediation", "state"}) and isinstance(body["message"], str) and isinstance(body["code"], str) and isinstance(body["category"], str) and isinstance(body["retryable"], bool)


def build_audio_caption_execution_receipt(request: dict[str, Any], context: dict[str, Any], manifest: dict[str, Any], *, caption_plan: dict[str, Any] | None = None, finishing_plan: dict[str, Any] | None = None, approval_bundle: dict[str, Any] | None = None, responses: list[dict[str, Any]], status: str, transcript_reviewed: bool = False, sidecar_receipt: dict[str, Any] | None = None, failure_reason: str | None = None, evidence_origin: str = "local_contract_validation") -> dict[str, Any]:
    validate_audio_caption_execution_request(request, context, manifest, caption_plan, finishing_plan, approval_bundle)
    if status not in {"dry_run_verified", "generated_pending_review", "applied_verified", "reviewed_no_change_verified", "failed"}:
        raise BlueprintError("invalid staged receipt status")
    if status in {"applied_verified", "reviewed_no_change_verified"} and evidence_origin != "davinci_resolve_pro_live":
        raise BlueprintError("verified B1 receipts require an explicit live DaVinci Resolve execution origin")
    if status not in {"applied_verified", "reviewed_no_change_verified"} and evidence_origin != "local_contract_validation":
        raise BlueprintError("non-verified B1 receipts cannot claim live execution")
    if status != "failed" and len(responses) != len(request["steps"]):
        raise BlueprintError("non-failed receipt needs one response for every MCP step")
    if status == "failed" and not (1 <= len(responses) <= len(request["steps"])):
        raise BlueprintError("failed receipt needs a non-empty executed prefix")
    if request["mode"] == "dry_run" and status != "dry_run_verified":
        raise BlueprintError("dry_run request can only produce dry_run_verified")
    if request["mode"] == "generate" and status not in {"generated_pending_review", "failed"}:
        raise BlueprintError("generate request can only produce generated_pending_review or failed")
    if request["mode"] == "apply" and status not in {"applied_verified", "failed"}:
        raise BlueprintError("apply request can only produce applied_verified or failed")
    if request["mode"] == "review" and status not in {"reviewed_no_change_verified", "failed"}:
        raise BlueprintError("review request can only produce reviewed_no_change_verified or failed")
    if transcript_reviewed != (status == "reviewed_no_change_verified"):
        raise BlueprintError("transcript_reviewed is reserved for the live no-change review receipt")
    if (status == "failed") != bool(failure_reason):
        raise BlueprintError("failure_reason is only valid for failed receipts")
    if status == "failed" and (not _is_vendor_error(responses[-1]) or any(_is_vendor_error(response) for response in responses[:-1])):
        raise BlueprintError("failed receipt must end with exactly one terminal vendor error")
    if sidecar_receipt is not None and (caption_plan is None or status != "generated_pending_review" or request["mode"] != "generate"):
        raise BlueprintError("sidecar receipt is allowed only with a supplied caption plan")
    if sidecar_receipt is not None:
        _validate_sidecar_receipt(sidecar_receipt, caption_plan, manifest)
    failed_step = request["steps"][len(responses) - 1] if status == "failed" else None
    receipt = {"artifact_version": "phase18b1.v1", "phase18a_binding": manifest["phase18a_binding"], "audio_caption_execution_request_sha256": request["audio_caption_execution_request_sha256"], "audio_evidence_manifest_sha256": manifest["audio_evidence_manifest_sha256"], "evidence_origin": evidence_origin, "status": status, "responses": copy.deepcopy(responses), "transcript_reviewed": transcript_reviewed, "sidecar_present": sidecar_receipt is not None, "sidecar_receipt": sidecar_receipt, "failure_reason": failure_reason if status == "failed" else None, "failed_step_sequence": failed_step["sequence"] if failed_step else None, "failed_action": failed_step["action"] if failed_step else None}
    receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256(receipt); _check(receipt, "audio_caption_execution_receipt")
    validate_audio_caption_execution_receipt(receipt, request, context, manifest, caption_plan, finishing_plan, approval_bundle)
    return receipt


def validate_audio_caption_execution_receipt(receipt: dict[str, Any], request: dict[str, Any], context: dict[str, Any], manifest: dict[str, Any], caption_plan: dict[str, Any] | None = None, finishing_plan: dict[str, Any] | None = None, approval_bundle: dict[str, Any] | None = None) -> dict[str, Any]:
    _check(receipt, "audio_caption_execution_receipt"); _self_hash(receipt, "audio_caption_execution_receipt_sha256")
    validate_audio_caption_execution_request(request, context, manifest, caption_plan, finishing_plan, approval_bundle)
    if (receipt["audio_caption_execution_request_sha256"] != request["audio_caption_execution_request_sha256"]
            or receipt["phase18a_binding"] != manifest["phase18a_binding"]
            or receipt["audio_evidence_manifest_sha256"] != manifest["audio_evidence_manifest_sha256"]):
        raise BlueprintError("execution receipt binding mismatch")
    status = receipt["status"]
    if status != "failed" and len(receipt["responses"]) != len(request["steps"]):
        raise BlueprintError("non-failed receipt response count does not match request")
    if status == "failed" and not (1 <= len(receipt["responses"]) <= len(request["steps"])):
        raise BlueprintError("failed receipt prefix is empty or too long")
    if request["mode"] == "dry_run" and status != "dry_run_verified":
        raise BlueprintError("dry_run request can only produce dry_run_verified")
    if request["mode"] == "generate" and status not in {"generated_pending_review", "failed"}:
        raise BlueprintError("generate request can only produce generated_pending_review or failed")
    if request["mode"] == "apply" and status not in {"applied_verified", "failed"}:
        raise BlueprintError("apply request can only produce applied_verified or failed")
    if request["mode"] == "review" and status not in {"reviewed_no_change_verified", "failed"}:
        raise BlueprintError("review request can only produce reviewed_no_change_verified or failed")
    if status in {"applied_verified", "reviewed_no_change_verified"}:
        expected_mode = "apply" if status == "applied_verified" else "review"
        if receipt["evidence_origin"] != "davinci_resolve_pro_live" or request["mode"] != expected_mode:
            raise BlueprintError("verified B1 receipt requires the matching live DaVinci Resolve execution origin")
    elif receipt["evidence_origin"] != "local_contract_validation":
        raise BlueprintError("non-verified receipts cannot claim a live DaVinci Resolve execution origin")
    if (status == "failed") != bool(receipt["failure_reason"]):
        raise BlueprintError("failure_reason is only valid for failed receipts")
    if status == "failed":
        if not _is_vendor_error(receipt["responses"][-1]) or any(_is_vendor_error(response) for response in receipt["responses"][:-1]):
            raise BlueprintError("failed receipt must have exactly one terminal vendor error")
        failed_step = request["steps"][len(receipt["responses"]) - 1]
        if receipt["failed_step_sequence"] != failed_step["sequence"] or receipt["failed_action"] != failed_step["action"]:
            raise BlueprintError("failed receipt location does not bind the executed prefix")
    elif receipt["failed_step_sequence"] is not None or receipt["failed_action"] is not None:
        raise BlueprintError("non-failed receipt cannot claim a failed step")
    if receipt["sidecar_present"] != (receipt["sidecar_receipt"] is not None):
        raise BlueprintError("sidecar_present must describe the supplied sidecar receipt")
    if receipt["sidecar_receipt"] is not None:
        if caption_plan is None or status != "generated_pending_review" or request["mode"] != "generate":
            raise BlueprintError("sidecar receipt is only valid for generated caption review")
        _validate_sidecar_receipt(receipt["sidecar_receipt"], caption_plan, manifest)
    subtitle_delta = None
    subtitle_count = None
    error_seen = False
    for step, response in zip(request["steps"], receipt["responses"]):
        if _is_vendor_error(response):
            if receipt["status"] != "failed":
                raise BlueprintError("vendor error evidence requires status=failed")
            error_seen = True
            continue
        if error_seen:
            raise BlueprintError("responses after the first failure must preserve vendor error evidence")
        if step["action"] == "get_current":
            expected = manifest["phase18a_binding"]["duplicate_timeline"]
            if response.get("id") != expected["id"] or response.get("name") != expected["name"]:
                raise BlueprintError("response is bound to the wrong current timeline")
        if step["action"] == "subtitle_generation_probe":
            if isinstance(response, dict) and "subtitle_tracks_before" in response:
                subtitle_delta = (response.get("subtitle_tracks_before"), response.get("subtitle_tracks_after"))
            if request["mode"] == "dry_run" and (set(response) != {"success", "would_generate", "settings", "ignored_settings", "note"} or response.get("success") is not True or response.get("would_generate") is not True):
                raise BlueprintError("subtitle dry-run response is not the real vendored shape")
            if request["mode"] == "generate" and (_response_success(response) is not True or response.get("verified") is not True or response.get("subtitle_tracks_after", 0) <= response.get("subtitle_tracks_before", 0) or response.get("settings") != step["params"]["settings"] or response.get("ignored_settings") != []):
                raise BlueprintError("subtitle generation is not readback verified")
        if step["action"] == "safe_set_audio_properties":
            properties = step["params"]["properties"]
            if request["mode"] == "dry_run" and (set(response) != {"success", "would_set", "original"} or response.get("success") is not True or response.get("would_set") != properties or not isinstance(response.get("original"), dict) or set(response["original"]) != set(properties)):
                raise BlueprintError("audio dry-run response is not the real vendored shape")
            if request["mode"] == "apply" and (_response_success(response) is not True or not isinstance(response.get("results"), dict) or not response["results"] or set(response["results"]) != set(properties)):
                raise BlueprintError("audio property write lacks persistent write/readback proof")
            if request["mode"] == "apply":
                for key, row in response["results"].items():
                    if set(row) - {"requested", "original", "write", "readback", "error", "readback_error"} or "restore" in row or row.get("requested") != properties[key] or row.get("write") is not True or row.get("readback") != row.get("requested"):
                        raise BlueprintError("audio property write lacks exact per-key persistent proof")
        if step["action"] == "get_transcript":
            if set(response) != {"text", "cue_count", "has_subtitles", "cues"} or not isinstance(response["cue_count"], int) or response["cue_count"] != len(response["cues"]):
                raise BlueprintError("transcript response is not the exact vendored shape")
            if any(set(cue) != {"text", "start", "end"} or not isinstance(cue["text"], str) or not isinstance(cue["start"], int) or not isinstance(cue["end"], int) or cue["end"] <= cue["start"] for cue in response["cues"]):
                raise BlueprintError("transcript cue shape or range is invalid")
            if any(cue["start"] < manifest["timeline"]["start_frame"] or cue["end"] > manifest["timeline"]["end_frame"] for cue in response["cues"]):
                raise BlueprintError("transcript cue is outside the evidence timeline")
            if any(left["end"] > right["start"] for left, right in zip(response["cues"], response["cues"][1:])):
                raise BlueprintError("transcript cues overlap or are out of order")
            expected_text = " ".join(cue["text"] for cue in response["cues"] if cue["text"])
            if response["text"] != expected_text or any(cue["text"] != source["text"] or cue["start"] != source["start_frame"] or cue["end"] != source["end_frame"] for cue, source in zip(response["cues"], manifest["cues"])) or response["cue_count"] != len(manifest["cues"]) or response["has_subtitles"] != bool(manifest["cues"]):
                raise BlueprintError("transcript readback does not match reviewed audio evidence")
        if step["action"] == "set_current" and response != {"success": True}:
            raise BlueprintError("set_current failed")
        if step["action"] in {"get_unique_id", "get_media_pool_item"}:
            expected = next((row for row in request["item_bindings"] if row["track_index"] == step["params"]["track_index"] and row["item_index"] == step["params"]["item_index"]), None)
            if expected is None:
                raise BlueprintError("item readback has no exact locator binding")
            if step["action"] == "get_unique_id" and (set(response) != {"id"} or response["id"] != expected["timeline_item_id"]):
                raise BlueprintError("timeline item unique-id readback mismatch")
            if step["action"] == "get_media_pool_item" and (set(response) != {"name", "id"} or response["id"] != expected["media_pool_item_id"]):
                raise BlueprintError("MediaPool item identity readback mismatch")
        if step["action"] == "get_track_count" and (set(response) != {"count"} or not isinstance(response["count"], int) or response["count"] < 0):
            raise BlueprintError("track-count readback is not exact")
        if step["action"] == "get_track_count" and step["params"].get("track_type") == "subtitle":
            subtitle_count = response["count"]
    if receipt["transcript_reviewed"] != (receipt["status"] == "reviewed_no_change_verified"):
        raise BlueprintError("transcript review flag does not match the verified no-change review")
    if receipt["status"] == "applied_verified":
        writes = [step for step in request["steps"] if step["action"] == "safe_set_audio_properties"]
        if request["mode"] != "apply" or not writes or any(step["params"].get("restore") is not False or step["params"].get("dry_run") is not False for step in writes):
            raise BlueprintError("applied receipt lacks persistent audio mutation steps")
    if receipt["status"] == "generated_pending_review":
        if request["mode"] != "generate" or [step["action"] for step in request["steps"]] != ["set_current", "get_current", "subtitle_generation_probe", "get_track_count", "get_transcript"]:
            raise BlueprintError("generated receipt lacks the complete subtitle generation chain")
        transcript = next(response for step, response in zip(request["steps"], receipt["responses"]) if step["action"] == "get_transcript")
        if not transcript["has_subtitles"] or transcript["cue_count"] <= 0:
            raise BlueprintError("generated receipt lacks subtitle transcript truth")
        if subtitle_delta is None or subtitle_count != subtitle_delta[1]:
            raise BlueprintError("subtitle track-count readback does not match generation delta")
    if receipt["status"] == "applied_verified":
        has_caption_generation = any(step["action"] in {"subtitle_generation_probe", "create_subtitles"} for step in request["steps"])
        if (has_caption_generation and not receipt["transcript_reviewed"]) or request["mode"] != "apply":
            raise BlueprintError("applied receipt lacks final evidence gate")
    if receipt["status"] == "reviewed_no_change_verified":
        if [step["action"] for step in request["steps"]] != ["set_current", "get_current", "get_transcript"]:
            raise BlueprintError("no-change review lacks the exact current-timeline transcript readback chain")
    if receipt["status"] == "dry_run_verified" and any(step["action"] == "safe_set_audio_properties" and response.get("write") for step, response in zip(request["steps"], receipt["responses"])):
        raise BlueprintError("dry-run response cannot prove a write")
    return receipt


def _timestamp(frame: int, fps: Fraction, separator: str) -> str:
    ms = (Fraction(frame, 1) / fps * 1000)
    rounded = int(ms.numerator // ms.denominator + (1 if (ms.numerator % ms.denominator) * 2 >= ms.denominator else 0))
    hours, rem = divmod(rounded, 3600000); minutes, rem = divmod(rem, 60000); seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def _validate_sidecar_receipt(sidecar: dict[str, Any], plan: dict[str, Any], manifest: dict[str, Any]) -> None:
    if not isinstance(sidecar, dict) or set(sidecar) != {"path", "format", "sha256", "size", "cue_count", "caption_plan_sha256", "audio_evidence_manifest_sha256", "sidecar", "resolve_insertion", "sidecar_receipt_sha256"}:
        raise BlueprintError("sidecar receipt shape is not closed")
    if not isinstance(sidecar["path"], str) or not sidecar["path"] or sidecar["format"] not in {"srt", "vtt"} or not isinstance(sidecar["size"], int) or isinstance(sidecar["size"], bool) or sidecar["size"] < 0 or not isinstance(sidecar["cue_count"], int) or isinstance(sidecar["cue_count"], bool) or sidecar["cue_count"] < 0:
        raise BlueprintError("sidecar receipt contains invalid file metadata")
    if sidecar["sidecar"] is not True or sidecar["resolve_insertion"] != "not_supported_by_public_api":
        raise BlueprintError("sidecar receipt must state the public insertion boundary")
    _sha(sidecar.get("sha256"), "sidecar sha256")
    _sha(sidecar.get("caption_plan_sha256"), "caption_plan_sha256")
    _sha(sidecar.get("audio_evidence_manifest_sha256"), "audio_evidence_manifest_sha256")
    _sha(sidecar.get("sidecar_receipt_sha256"), "sidecar_receipt_sha256")
    if sidecar["sidecar_receipt_sha256"] != canonical_sha256({k: v for k, v in sidecar.items() if k != "sidecar_receipt_sha256"}):
        raise BlueprintError("sidecar receipt self-hash mismatch")
    if sidecar["caption_plan_sha256"] != plan["caption_plan_sha256"] or sidecar["audio_evidence_manifest_sha256"] != manifest["audio_evidence_manifest_sha256"] or sidecar["format"] != plan["format"] or sidecar["cue_count"] != len(plan["cues"]):
        raise BlueprintError("sidecar receipt binding mismatch")
    path = Path(sidecar["path"])
    if not path.exists() or path.is_symlink() or not path.is_file():
        raise BlueprintError("sidecar receipt path must be an existing regular non-symlink file")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sidecar["sha256"] or len(data) != sidecar["size"]:
        raise BlueprintError("sidecar receipt bytes do not match")


def write_caption_sidecar(plan: dict[str, Any], output_root: str, filename: str, *, context: dict[str, Any], manifest: dict[str, Any], expected_sha256: str | None = None) -> dict[str, Any]:
    if "caption_plan_sha256" not in plan:
        raise BlueprintError("sidecar writer accepts only a validated caption plan")
    validate_caption_plan(plan, context, manifest)
    if plan.get("format") not in {"srt", "vtt"} or not isinstance(plan.get("cues"), list):
        raise BlueprintError("sidecar writer received an invalid caption plan")
    root = Path(output_root)
    if not root.is_absolute() or not root.exists() or root.is_symlink() or not root.is_dir():
        raise BlueprintError("sidecar output root must be an existing non-symlink directory")
    if not isinstance(filename, str) or not filename or "\\" in filename or "/" in filename or filename in {".", ".."} or ".." in Path(filename).parts:
        raise BlueprintError("sidecar filename must be a single safe name")
    target = root / filename
    if target.exists() and target.is_symlink():
        raise BlueprintError("sidecar overwrite through symlink is forbidden")
    fps = _frac(plan["timeline"]["fps"], "timeline_fps")
    lines = ["WEBVTT", ""] if plan["format"] == "vtt" else []
    previous_end = plan["timeline"]["start_frame"]
    for index, cue in enumerate(plan["cues"], 1):
        if cue.get("order") != index or cue.get("start_frame", -1) < previous_end or cue.get("end_frame", 0) <= cue.get("start_frame", 0) or cue["end_frame"] > plan["timeline"]["end_frame"]:
            raise BlueprintError("sidecar cue order/range is not a validated half-open projection")
        if cue.get("cue_text_sha256") != _cue_sha(cue.get("text", "")):
            raise BlueprintError("sidecar cue text SHA mismatch")
        previous_end = cue["end_frame"]
        text_value = cue["text"].replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in text_value:
            raise BlueprintError("caption text contains NUL")
        if plan["format"] == "vtt":
            text_value = text_value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            lines += [f"{_timestamp(cue['start_frame'], fps, '.') } --> {_timestamp(cue['end_frame'], fps, '.')}", text_value, ""]
        else:
            lines += [str(index), f"{_timestamp(cue['start_frame'], fps, ',')} --> {_timestamp(cue['end_frame'], fps, ',')}", text_value, ""]
    data = "\n".join(lines).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and expected_sha256 != digest:
        raise BlueprintError("expected sidecar SHA mismatch")
    if target.exists():
        existing = target.read_bytes()
        if hashlib.sha256(existing).hexdigest() != digest:
            raise BlueprintError("refusing to overwrite a mismatching sidecar")
    else:
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(root))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data); handle.flush(); os.fsync(handle.fileno())
            if target.exists():
                if target.is_symlink() or target.read_bytes() != data:
                    raise BlueprintError("sidecar target appeared with mismatching content")
                os.unlink(temp_name)
            else:
                os.replace(temp_name, target)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
    receipt = {"path": str(target), "format": plan["format"], "sha256": digest, "size": len(data), "cue_count": len(plan["cues"]), "caption_plan_sha256": plan["caption_plan_sha256"], "audio_evidence_manifest_sha256": manifest["audio_evidence_manifest_sha256"], "sidecar": True, "resolve_insertion": "not_supported_by_public_api"}
    receipt["sidecar_receipt_sha256"] = canonical_sha256(receipt)
    _validate_sidecar_receipt(receipt, plan, manifest)
    return receipt


__all__ = ["build_audio_evidence_manifest", "validate_audio_evidence_manifest", "build_caption_plan", "validate_caption_plan", "build_audio_approval_bundle", "validate_audio_approval_bundle", "build_audio_measurement_artifact", "validate_audio_measurement_artifact", "build_audio_finishing_plan", "validate_audio_finishing_plan", "build_audio_caption_execution_request", "validate_audio_caption_execution_request", "build_audio_caption_execution_receipt", "validate_audio_caption_execution_receipt", "write_caption_sidecar"]
