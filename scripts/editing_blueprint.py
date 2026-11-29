"""Canonical pre-retrieval editing blueprint contract.

The checked-in JSON Schema is the interchange authority. This module only
loads it and applies cross-field semantic rules that JSON Schema cannot safely
express without coupling to the route or another artifact.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

MODES = {"remake", "discover", "create", "hybrid"}
PROFILES = {"story_montage", "talking_head", "clip_factory", "podcast_repurpose", "source_plus_support", "localization", "screen_demo", "explainer_animation"}
INTENT_SOURCES = {"reference", "user_idea", "material_scope"}
DELIVERY_PROMISES = {"source_led", "motion_led", "hybrid", "localization"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SUPPORT_LAYERS = {"captions", "subtitles", "graphics", "code", "stats_card", "voiceover", "music", "sfx"}
CAPABILITIES = {"local_transcription", "local_visual_analysis", "local_subtitles", "local_audio_mix", "local_graphics", "local_screen_capture", "external_image_generation", "external_video_generation", "external_tts", "external_music_generation"}


class BlueprintError(ValueError):
    """Raised when a pre-retrieval blueprint is unsafe or structurally invalid."""


def canonical_sha256(value: Any) -> str:
    return __import__("hashlib").sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contracts" / "editing_blueprint.schema.json"
BLUEPRINT_SCHEMA: dict[str, Any] = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def blueprint_schema() -> dict[str, Any]:
    return BLUEPRINT_SCHEMA


ROUTES: dict[str, dict[str, Any]] = {
    "story_montage": {"required_stages": ["intake", "coverage", "candidate_review", "rough_cut", "final_review", "delivery"], "approval_gates": ["intake", "candidate_review", "rough_cut", "final_review"], "allowed_support_layers": ["captions", "subtitles", "music", "sfx", "graphics"], "allowed_capabilities": ["local_visual_analysis", "local_subtitles", "local_audio_mix"], "default_delivery_promise": "source_led", "allowed_modes": sorted(MODES)},
    "talking_head": {"required_stages": ["intake", "transcript", "candidate_review", "rough_cut", "final_review", "delivery"], "approval_gates": ["intake", "transcript", "rough_cut", "final_review"], "allowed_support_layers": ["captions", "subtitles", "graphics", "music", "sfx"], "allowed_capabilities": ["local_transcription", "local_subtitles", "local_audio_mix", "local_visual_analysis"], "default_delivery_promise": "source_led", "allowed_modes": sorted(MODES)},
    "clip_factory": {"required_stages": ["intake", "coverage", "candidate_review", "rough_cut", "delivery"], "approval_gates": ["intake", "candidate_review", "rough_cut"], "allowed_support_layers": ["captions", "subtitles", "music", "sfx", "graphics"], "allowed_capabilities": ["local_transcription", "local_subtitles", "local_audio_mix", "local_visual_analysis"], "default_delivery_promise": "source_led", "allowed_modes": sorted(MODES)},
    "podcast_repurpose": {"required_stages": ["intake", "transcript", "candidate_review", "rough_cut", "delivery"], "approval_gates": ["intake", "transcript", "candidate_review", "rough_cut"], "allowed_support_layers": ["captions", "subtitles", "music", "sfx", "graphics"], "allowed_capabilities": ["local_transcription", "local_subtitles", "local_audio_mix"], "default_delivery_promise": "source_led", "allowed_modes": ["create", "discover", "hybrid"]},
    "source_plus_support": {"required_stages": ["intake", "coverage", "rough_cut", "support_layers", "final_review", "delivery"], "approval_gates": ["intake", "rough_cut", "support_layers", "final_review"], "allowed_support_layers": sorted(SUPPORT_LAYERS), "allowed_capabilities": sorted(CAPABILITIES), "default_delivery_promise": "hybrid", "allowed_modes": sorted(MODES)},
    "localization": {"required_stages": ["intake", "transcript", "translation_review", "support_layers", "final_review", "delivery"], "approval_gates": ["intake", "transcript", "translation_review", "final_review"], "allowed_support_layers": ["subtitles", "captions", "voiceover", "music", "sfx"], "allowed_capabilities": ["local_transcription", "local_subtitles", "local_audio_mix"], "default_delivery_promise": "localization", "allowed_modes": sorted(MODES)},
    "screen_demo": {"required_stages": ["intake", "coverage", "candidate_review", "rough_cut", "final_review", "delivery"], "approval_gates": ["intake", "candidate_review", "rough_cut", "final_review"], "allowed_support_layers": ["captions", "subtitles", "graphics", "code", "music", "sfx"], "allowed_capabilities": ["local_visual_analysis", "local_subtitles", "local_audio_mix", "local_screen_capture"], "default_delivery_promise": "source_led", "allowed_modes": ["create", "discover", "hybrid"]},
    "explainer_animation": {"required_stages": ["intake", "structure", "support_layers", "rough_cut", "final_review", "delivery"], "approval_gates": ["intake", "structure", "support_layers", "rough_cut", "final_review"], "allowed_support_layers": sorted(SUPPORT_LAYERS), "allowed_capabilities": sorted(CAPABILITIES), "default_delivery_promise": "motion_led", "allowed_modes": ["create", "hybrid"]},
}


def route(mode: str, profile: str) -> dict[str, Any]:
    if mode not in MODES:
        raise BlueprintError("unknown mode")
    if profile not in PROFILES:
        raise BlueprintError("unknown production_profile")
    spec = ROUTES[profile]
    if mode not in spec["allowed_modes"]:
        raise BlueprintError(f"incompatible mode/profile: {mode}+{profile}")
    return {"route_id": f"{mode}+{profile}", "mode": mode, "production_profile": profile, **json.loads(json.dumps(spec))}


def route_sha256(mode: str, profile: str) -> str:
    descriptor = route(mode, profile)
    return canonical_sha256(descriptor)


def _schema_type(value: Any, expected: str) -> bool:
    return {"object": isinstance(value, dict), "array": isinstance(value, list), "string": isinstance(value, str), "integer": isinstance(value, int) and not isinstance(value, bool), "number": isinstance(value, (int, float)) and not isinstance(value, bool), "boolean": isinstance(value, bool)}.get(expected, True)


def _validate_schema_node(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    if "$ref" in schema:
        if not schema["$ref"].startswith("#/$defs/"):
            raise BlueprintError(f"unsupported schema reference at {path}")
        _validate_schema_node(value, BLUEPRINT_SCHEMA["$defs"][schema["$ref"].rsplit("/", 1)[1]], path)
        return
    if "const" in schema and value != schema["const"]: raise BlueprintError(f"{path} does not equal const")
    if "enum" in schema and value not in schema["enum"]: raise BlueprintError(f"{path} is outside enum")
    if "type" in schema and not _schema_type(value, schema["type"]): raise BlueprintError(f"{path} has invalid type")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0): raise BlueprintError(f"{path} is too short")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value): raise BlueprintError(f"{path} has invalid format")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value): raise BlueprintError(f"{path} must be finite")
        if value < schema.get("minimum", value) or value <= schema.get("exclusiveMinimum", float("-inf")) or value > schema.get("maximum", value): raise BlueprintError(f"{path} is outside numeric bounds")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0): raise BlueprintError(f"{path} has too few items")
        if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True, allow_nan=False) for item in value}) != len(value): raise BlueprintError(f"{path} has duplicate items")
        for i, item in enumerate(value): _validate_schema_node(item, schema.get("items", {}), f"{path}[{i}]")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - value.keys()
        if missing: raise BlueprintError(f"{path} missing required fields: {sorted(missing)}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            unknown = set(value) - properties.keys()
            if unknown: raise BlueprintError(f"{path} has unknown fields: {sorted(unknown)}")
        for key, child in properties.items():
            if key in value: _validate_schema_node(value[key], child, f"{path}.{key}")


def _sha(value: Any, name: str) -> None:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value): raise BlueprintError(f"invalid {name}")


def _obj(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict): raise BlueprintError(f"{name} must be an object")
    return value


def _validate_optional_binding(binding: dict[str, Any], evidence: list[dict[str, Any]]) -> None:
    if binding["source_out_seconds"] <= binding["source_in_seconds"]: raise BlueprintError("optional source range must be positive")
    for key in ("source_sha256", "semantic_database_sha256", "current_index_sha256"): _sha(binding[key], key)
    for frame in evidence:
        _sha(frame["frame_sha256"], "frame SHA"); _sha(frame["frame_receipt_sha256"], "frame receipt SHA")


def _validate_external_policy(policy: dict[str, Any]) -> None:
    mode = policy["policy_mode"]
    enabled = policy["external_generation"]["enabled"]
    capabilities = set(policy["allowed_capabilities"])
    if not enabled:
        if mode != "local_only" or any(c.startswith("external_") for c in capabilities): raise BlueprintError("local_only policy cannot allow external generation")
        return
    if mode != "approved_external" or not any(c.startswith("external_") for c in capabilities): raise BlueprintError("enabled external generation requires approved_external and an external capability")
    external = policy["external_generation"]
    for field in ("provider", "approval_reference", "media_export_boundary"):
        if not external.get(field): raise BlueprintError(f"external generation requires {field}")
    cost = _obj(external.get("cost_limit"), "external_generation.cost_limit")
    if not cost.get("currency") or not isinstance(cost.get("amount"), (int, float)) or not math.isfinite(cost["amount"]) or cost["amount"] < 0: raise BlueprintError("external generation requires finite cost_limit")
    records = [r for r in policy["approved_records"] if r["id"] == external["approval_reference"] and r["approved"] is True]
    if len(records) != 1 or records[0]["provider"] != external["provider"] or records[0]["cost_limit"] != cost or records[0]["media_export_boundary"] != external["media_export_boundary"]: raise BlueprintError("external generation approval does not match an approved record")


def validate_blueprint(bp: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(bp, dict): raise BlueprintError("blueprint must be an object")
    _validate_schema_node(bp, BLUEPRINT_SCHEMA)
    missing = set(BLUEPRINT_SCHEMA["required"]) - bp.keys()
    if missing: raise BlueprintError(f"missing required fields: {sorted(missing)}")
    mode, profile = bp["mode"], bp["production_profile"]
    spec = route(mode, profile)
    intents = bp["intent_sources"]
    if not set(intents) <= INTENT_SOURCES or len(set(intents)) != len(intents): raise BlueprintError("invalid intent_sources")
    if mode == "remake" and intents != ["reference"]: raise BlueprintError("remake requires reference as sole intent source")
    if mode == "discover" and "material_scope" not in intents: raise BlueprintError("discover requires material_scope")
    if mode == "create" and "user_idea" not in intents: raise BlueprintError("create requires user_idea")
    if mode == "hybrid" and len(intents) < 2: raise BlueprintError("hybrid requires at least two intent sources")
    if bp["delivery_promise"] != spec["default_delivery_promise"]: raise BlueprintError("delivery_promise does not match profile route")
    policy = _obj(bp["capability_policy"], "capability_policy")
    _validate_external_policy(policy)
    if not set(policy["allowed_capabilities"]).issubset(spec["allowed_capabilities"]): raise BlueprintError("capability is not allowed by profile route")
    if any(layer["kind"] not in spec["allowed_support_layers"] for layer in bp["support_layers"]): raise BlueprintError("support layer is not allowed by profile route")
    structure = bp["structure"]
    beats = structure["beats"]
    beat_ids = [b["id"] for b in beats]
    if len(set(beat_ids)) != len(beat_ids): raise BlueprintError("beat ids must be unique")
    slots = bp["slots"]
    slot_ids = [s["id"] for s in slots]
    if len(set(slot_ids)) != len(slot_ids): raise BlueprintError("slot ids must be unique")
    for slot in slots:
        if slot["beat_id"] not in beat_ids: raise BlueprintError("slot beat_id does not reference a beat")
        if not slot["visual_query"].strip() or not slot["editorial_role"].strip(): raise BlueprintError("slot requires visual_query and editorial_role")
        requirement_ids = [item["id"] for item in slot["semantic_requirements"]]
        if len(set(requirement_ids)) != len(requirement_ids): raise BlueprintError("semantic requirement ids must be unique")
        for requirement in slot["semantic_requirements"]:
            if requirement["required"] and requirement["eligibility_layer"] != "stable_only": raise BlueprintError("required semantic requirements must be stable_only")
        has_binding, has_evidence = "source_binding" in slot, "evidence" in slot
        if has_binding != has_evidence: raise BlueprintError("optional source_binding and evidence must appear as a pair")
        if has_binding: _validate_optional_binding(slot["source_binding"], slot["evidence"])
    coverage = bp["coverage"]
    if any(row["beat_id"] not in beat_ids for row in coverage["beats"]): raise BlueprintError("coverage references unknown beat")
    provenance = bp["provenance"]
    for receipt in provenance["receipts"]: _sha(receipt["sha256"], "provenance receipt")
    for key in ("semantic_database_sha256", "material_inventory_sha256"): _sha(provenance["index_binding"][key], f"provenance {key}")
    reference = bp.get("reference_extension")
    if "reference" in intents:
        reference = _obj(reference, "reference_extension")
        _sha(reference["reference_file"]["sha256"], "reference file SHA")
        for key in ("receipt_sha256", "analysis_sha256"): _sha(reference["analysis_receipt"][key], f"analysis receipt {key}")
        if reference.get("strict_review_receipt_sha256") is not None:
            _sha(reference["strict_review_receipt_sha256"], "strict reference review receipt")
            if not reference.get("reviewed_shots") or not reference.get("visual_grammar"): raise BlueprintError("strict reference receipt requires reviewed_shots and visual_grammar")
            reviewed_ids = [shot["id"] for shot in reference["reviewed_shots"]]
            if reference["visual_grammar"]["shot_ids"] != reviewed_ids: raise BlueprintError("reference visual grammar shot order mismatch")
        for shot in reference["shots"]:
            if shot["out_seconds"] <= shot["in_seconds"]: raise BlueprintError("reference shot range must be positive")
            for frame in shot["evidence_frames"]:
                _sha(frame["frame_sha256"], "reference frame SHA"); _sha(frame["frame_receipt_sha256"], "reference frame receipt SHA")
    elif reference is not None:
        raise BlueprintError("reference_extension requires reference intent source")
    return bp


def load_and_validate(path: str | Path) -> dict[str, Any]:
    return validate_blueprint(json.loads(Path(path).read_text(encoding="utf-8")))
