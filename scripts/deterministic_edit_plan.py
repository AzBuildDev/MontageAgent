"""Resolve-free deterministic logical edit plan builder."""
from __future__ import annotations

import json
from typing import Any

try:
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from .slot_map import validate_slot_map
except ImportError:  # pragma: no cover
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from slot_map import validate_slot_map

from .phase17_contracts import _schema, _self_hash


def _check(value: Any) -> None:
    try:
        validate_schema(value, _schema("deterministic_edit_plan"))
    except ContractSchemaError as exc:
        raise BlueprintError(f"deterministic_edit_plan: {exc}") from exc


def _profile_rule(profile: str, slot: dict[str, Any], ordinal: int) -> tuple[str, str, str]:
    role = slot["editorial_role"].lower()
    if profile == "story_montage":
        return "story-picture", "story", "hard_cut"
    if profile == "talking_head":
        return ("dialogue-anchor" if any(token in role for token in ("talk", "anchor", "speaker", "host")) else "support-broll"), "talking_head", ("dialogue_cut" if "talk" in role or "speaker" in role or "host" in role else "cutaway")
    if profile == "clip_factory":
        return f"factory-output-{ordinal:02d}", "factory_item", "independent_start"
    raise BlueprintError(f"Phase 17 plan has no specialized rule for profile: {profile}")


def build_deterministic_edit_plan(blueprint: dict[str, Any], slot_map: dict[str, Any]) -> dict[str, Any]:
    validate_blueprint(blueprint); validate_slot_map(slot_map, blueprint)
    profile = blueprint["production_profile"]
    accepted = {entry["slot_id"]: entry for entry in slot_map["entries"] if entry["status"] == "accepted"}
    for slot in blueprint["slots"]:
        if slot["required"] and slot["id"] not in accepted: raise BlueprintError("logical plan cannot pass a required blocking gap")
    beats = {beat["id"]: beat for beat in blueprint["structure"]["beats"]}
    tracks: dict[str, dict[str, Any]] = {}
    cursor = 0.0
    ordered_slots = sorted(enumerate(blueprint["slots"], 1), key=lambda item: (beats[item[1]["beat_id"]]["order"], item[0]))
    talking_explicit_roles = profile == "talking_head" and any(any(token in slot["editorial_role"].lower() for token in ("talk", "anchor", "speaker", "host", "b-roll", "broll", "support")) for _, slot in ordered_slots)
    anchor_ranges: list[tuple[float, float]] = []
    support_ordinal = 0
    for ordinal, slot in ordered_slots:
        entry = accepted.get(slot["id"])
        if entry is None: continue
        binding = entry["source_binding"]
        duration = binding["source_out_seconds"] - binding["source_in_seconds"]
        if duration <= 0: raise BlueprintError("plan source duration must be positive")
        role = slot["editorial_role"].lower()
        is_support = profile == "talking_head" and talking_explicit_roles and any(token in role for token in ("b-roll", "broll", "support"))
        track_id, kind, transition = _profile_rule(profile, slot, ordinal)
        if profile == "talking_head" and talking_explicit_roles and not is_support:
            track_id, kind, transition = "dialogue-anchor", "talking_head_anchor", "dialogue_cut"
            start = cursor; anchor_ranges.append((start, start + duration)); cursor = start + duration
        elif is_support:
            if support_ordinal >= len(anchor_ranges): raise BlueprintError("talking-head support B-roll lacks an anchor record range")
            start, anchor_end = anchor_ranges[support_ordinal]; end = anchor_end; support_ordinal += 1
        elif profile == "clip_factory": start = 0.0
        else: start = cursor
        end = start + duration
        if is_support and end > anchor_ranges[support_ordinal - 1][1]: raise BlueprintError("support B-roll exceeds its anchor record range")
        source_path = binding.get("relative_path")
        if not source_path: raise BlueprintError("logical plan requires candidate relative_path from slot-map")
        placement = {"slot_id": slot["id"], "beat_id": slot["beat_id"], "candidate_id": canonical_sha256({"slot_id": slot["id"], "source": binding}), "clip_id": binding["clip_id"], "attempt_id": binding["attempt_id"], "segment_index": binding["segment_index"], "source_path": source_path, "source_sha256": binding["source_sha256"], "current_index_sha256": binding["current_index_sha256"], "provenance_receipt_sha256": next((row["segment_provenance"]["provenance_receipt_sha256"] for row in slot_map["entries"] if row["slot_id"] == slot["id"]), ""), "source_start_seconds": binding["source_in_seconds"], "source_end_seconds": binding["source_out_seconds"], "record_start_seconds": start, "record_end_seconds": end, "transition": transition}
        if is_support: kind = "talking_head_broll"
        tracks.setdefault(track_id, {"track_id": track_id, "kind": kind, "placements": []})["placements"].append(placement)
        if profile != "clip_factory" and not is_support and not (profile == "talking_head" and talking_explicit_roles): cursor = end
    if not tracks: raise BlueprintError("plan requires at least one accepted source")
    for track in tracks.values():
        placements = track["placements"]
        placements.sort(key=lambda item: item["record_start_seconds"])
        for previous, current in zip(placements, placements[1:]):
            if previous["record_end_seconds"] > current["record_start_seconds"]: raise BlueprintError("logical track has an overlap")
            if track["kind"] != "talking_head_broll" and previous["record_end_seconds"] != current["record_start_seconds"]: raise BlueprintError("logical track has a gap")
    record_duration = cursor if profile != "clip_factory" else max(item["record_end_seconds"] for track in tracks.values() for item in track["placements"])
    plan = {"schema_version": 1, "plan_id": f"plan-{blueprint['blueprint_id']}-{profile}", "blueprint_sha256": canonical_sha256(blueprint), "slot_map_sha256": canonical_sha256(slot_map), "production_profile": profile, "timebase": "seconds_half_open", "tracks": list(tracks.values()), "record_duration_seconds": record_duration, "ending": {"kind": blueprint["structure"]["ending"]["kind"], "structure_validated": True}, "resolve_binding_interface": {"status": "unbound_phase17", "media_pool_identity": None, "timeline_fps": None, "timecode_base": None}}
    plan["deterministic_edit_plan_sha256"] = canonical_sha256(plan)
    _check(plan)
    return plan


def validate_deterministic_edit_plan(plan: dict[str, Any], blueprint: dict[str, Any], slot_map: dict[str, Any]) -> dict[str, Any]:
    _check(plan); _self_hash(plan, "deterministic_edit_plan_sha256")
    if plan["blueprint_sha256"] != canonical_sha256(blueprint) or plan["slot_map_sha256"] != canonical_sha256(slot_map): raise BlueprintError("logical plan trust anchor mismatch")
    expected = build_deterministic_edit_plan(blueprint, slot_map)
    if {key: value for key, value in plan.items() if key != "deterministic_edit_plan_sha256"} != {key: value for key, value in expected.items() if key != "deterministic_edit_plan_sha256"}: raise BlueprintError("logical plan is not deterministic")
    return plan
