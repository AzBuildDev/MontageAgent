"""Phase 17 local evidence contracts.

This module is deliberately Resolve-free.  JSON Schemas define the closed
world interchange shape; the functions below add cross-artifact identity,
range, receipt, and strict-review semantics which JSON Schema cannot express.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

try:
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from .material_inventory import validate_material_inventory
    from .blueprint_match import validate_candidate_set
    from .semantic_frame_contract import frame_manifest, sha256_file
except ImportError:  # pragma: no cover
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
    from material_inventory import validate_material_inventory
    from blueprint_match import validate_candidate_set
    from semantic_frame_contract import frame_manifest, sha256_file

ROOT = Path(__file__).resolve().parents[1]
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SCHEMA_FILES = {
    "reference_mechanical_analysis": "reference_mechanical_analysis.schema.json",
    "reference_frame_review": "reference_frame_review.schema.json",
    "candidate_review_target": "candidate_review_target.schema.json",
    "candidate_frame_manifest": "candidate_frame_manifest.schema.json",
    "candidate_review_result": "candidate_review_result.schema.json",
    "quality_artifact": "quality_artifact.schema.json",
    "reference_quality_artifact": "reference_quality_artifact.schema.json",
    "deterministic_edit_plan": "deterministic_edit_plan.schema.json",
}


def _schema(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "contracts" / SCHEMA_FILES[name]).read_text(encoding="utf-8"))


def _check_schema(value: Any, name: str) -> None:
    try:
        validate_schema(value, _schema(name))
    except ContractSchemaError as exc:
        raise BlueprintError(f"{name}: {exc}") from exc


def _sha(value: Any, name: str) -> None:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise BlueprintError(f"{name} must be a lowercase SHA-256")


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise BlueprintError(f"{name} must be finite")
    return float(value)


def _positive_range(start: Any, end: Any, name: str) -> None:
    start_f, end_f = _finite(start, f"{name}.start"), _finite(end, f"{name}.end")
    if start_f < 0 or end_f <= start_f:
        raise BlueprintError(f"{name} must be a positive half-open range")


def _unsigned(value: dict[str, Any], field: str) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != field}


def _self_hash(value: dict[str, Any], field: str) -> None:
    _sha(value.get(field), field)
    if value[field] != canonical_sha256(_unsigned(value, field)):
        raise BlueprintError(f"{field} does not match canonical artifact")


def _file_sha(path_value: str) -> str:
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        raise BlueprintError("local evidence paths must be absolute")
    if not path.is_file():
        raise BlueprintError(f"local evidence file is missing: {path}")
    return sha256_file(path)


def _quality_sidecar(path_value: str) -> dict[str, Any]:
    path = Path(path_value).expanduser().resolve()
    if not path.is_file(): raise BlueprintError("quality sidecar is missing")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BlueprintError("quality sidecar must be readable JSON") from exc
    if not isinstance(value, dict): raise BlueprintError("quality sidecar must be an object")
    return value


def _candidate_identity(candidate: dict[str, Any], slot_id: str) -> str:
    payload = {
        "slot_id": slot_id,
        "clip_id": candidate["clip_id"],
        "attempt_id": candidate["attempt_id"],
        "segment_index": candidate["segment_index"],
        "source_start_seconds": candidate["source_start_seconds"],
        "source_end_seconds": candidate["source_end_seconds"],
        "source_sha256": candidate["source_sha256"],
        "segment_provenance_receipt_sha256": candidate["segment_provenance_receipt_sha256"],
    }
    return canonical_sha256(payload)


def _strict_reference_projection(mechanical: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Build the one deterministic mechanical projection accepted by blueprints."""
    reference_file = {
        "sha256": mechanical["reference_file"]["bytes_sha256"],
        "duration_seconds": max(float(shot["out_seconds"]) for shot in mechanical["detected_shots"]),
    }
    shots = []
    for shot in mechanical["detected_shots"]:
        shots.append({
            "id": shot["id"],
            "in_seconds": shot["in_seconds"],
            "out_seconds": shot["out_seconds"],
            "evidence_frames": [
                {
                    "frame_sha256": frame["bytes_sha256"],
                    "frame_receipt_sha256": canonical_sha256(frame),
                    "frame_id": f"{shot['id']}:{frame['index']}",
                    "time_seconds": frame["time_seconds"],
                }
                for frame in shot["frames"]
            ],
        })
    analysis_sha = canonical_sha256({"reference_file": reference_file, "shots": shots})
    analysis_receipt = {"analysis_sha256": analysis_sha, "status": "verified"}
    analysis_receipt["receipt_sha256"] = canonical_sha256(analysis_receipt)
    return reference_file, analysis_receipt, shots


def _strict_reviewed_shots_projection(mechanical: dict[str, Any], review: dict[str, Any]) -> list[dict[str, Any]]:
    reviewed_by_id = {row["shot_id"]: row for row in review["shots"]}
    projected = []
    for shot in mechanical["detected_shots"]:
        visual = reviewed_by_id[shot["id"]]
        projected.append({
            "id": shot["id"],
            "in_seconds": shot["in_seconds"],
            "out_seconds": shot["out_seconds"],
            "evidence_frames": [
                {
                    "frame_sha256": frame["bytes_sha256"],
                    "frame_receipt_sha256": canonical_sha256(frame),
                    "frame_id": f"{shot['id']}:{frame['index']}",
                    "time_seconds": frame["time_seconds"],
                }
                for frame in shot["frames"]
            ],
            **{field: visual[field] for field in _VISUAL_FIELDS},
        })
    return projected


def _validate_strict_reference_binding(
    blueprint: dict[str, Any],
    reference_mechanical_analysis: dict[str, Any] | None,
    reference_frame_review: dict[str, Any] | None,
) -> dict[str, str] | None:
    """Require real mechanical/review artifacts for every reference-bearing target.

    Remake always carries a reference extension; a hybrid blueprint carries one
    only when the reference intent source is present.  Create/discover (and
    hybrid without a reference extension) must never accept reference
    artifacts, so the supplied artifacts are only ever bound to a blueprint
    whose reference_extension matches the strict review projections.
    """
    reference_bearing = blueprint["mode"] == "remake" or (blueprint["mode"] == "hybrid" and blueprint.get("reference_extension") is not None)
    if not reference_bearing:
        if reference_mechanical_analysis is not None or reference_frame_review is not None:
            raise BlueprintError("reference artifacts are only valid for remake and reference-bearing hybrid targets")
        return None
    if reference_mechanical_analysis is None or reference_frame_review is None:
        raise BlueprintError("reference-bearing target requires both mechanical analysis and strict frame review artifacts")
    validate_reference_mechanical_analysis(reference_mechanical_analysis)
    validate_reference_frame_review(reference_frame_review, reference_mechanical_analysis)
    extension = blueprint.get("reference_extension") or {}
    if extension.get("strict_review_receipt_sha256") != reference_frame_review["reference_frame_review_sha256"]:
        raise BlueprintError("blueprint strict reference receipt is not bound to the supplied review")
    expected_file, expected_receipt, expected_shots = _strict_reference_projection(reference_mechanical_analysis)
    if extension.get("reference_file") != expected_file or extension.get("analysis_receipt") != expected_receipt or extension.get("shots") != expected_shots:
        raise BlueprintError("blueprint mechanical reference projection does not match the supplied analysis")
    expected_reviewed = _strict_reviewed_shots_projection(reference_mechanical_analysis, reference_frame_review)
    if extension.get("reviewed_shots") != expected_reviewed:
        raise BlueprintError("blueprint reviewed-shot projection does not match the supplied review")
    if (extension.get("visual_grammar") or {}).get("shot_ids") != [shot["id"] for shot in expected_reviewed]:
        raise BlueprintError("blueprint visual grammar does not match reference shot order")
    return {
        "mechanical_analysis_sha256": reference_mechanical_analysis["reference_mechanical_analysis_sha256"],
        "reference_frame_review_sha256": reference_frame_review["reference_frame_review_sha256"],
        "reference_file_sha256": reference_mechanical_analysis["reference_file"]["bytes_sha256"],
        "reviewed_shots_sha256": canonical_sha256(reference_frame_review["shots"]),
    }


def _target_from_candidate(candidate: dict[str, Any], slot_id: str, blueprint: dict[str, Any], candidate_set: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    candidate_id = _candidate_identity(candidate, slot_id)
    return {
        "candidate_id": candidate_id,
        "slot_id": slot_id,
        "blueprint_sha256": canonical_sha256(blueprint),
        "candidate_set_sha256": candidate_set["candidate_set_sha256"],
        "clip_id": candidate["clip_id"],
        "attempt_id": candidate["attempt_id"],
        "segment_index": candidate["segment_index"],
        "relative_path": candidate["relative_path"],
        "source_sha256": candidate["source_sha256"],
        "current_index_sha256": candidate["current_index_sha256"],
        "semantic_database_sha256": candidate["semantic_database_sha256"],
        "material_inventory_sha256": candidate["material_inventory_sha256"],
        "segment_start_seconds": candidate["segment_start_seconds"],
        "segment_end_seconds": candidate["segment_end_seconds"],
        "source_start_seconds": candidate["source_start_seconds"],
        "source_end_seconds": candidate["source_end_seconds"],
        "editing_policy_version": candidate["editing_policy_version"],
        "editing_policy_sha256": candidate["editing_policy_sha256"],
        "chunk_id": candidate["chunk_id"],
        "segment_provenance_receipt_sha256": candidate["segment_provenance_receipt_sha256"],
        "candidate_set_rank": candidate["rank"],
        "candidate_tier": candidate["candidate_tier"],
        "review_required": True,
        "clip_dir": f"candidate-review/{candidate_id}/clip",
        "vision_token": hashlib.sha256(f"vision:{candidate_id}".encode()).hexdigest()[:16],
        "review_receipt_id": f"review-{candidate_id}",
        "windows_evidence": candidate["evidence_receipts"],
    }


def _candidate_review_context(
    blueprint: dict[str, Any],
    candidate_set: dict[str, Any],
    inventory: dict[str, Any],
    *,
    reference_mechanical_analysis: dict[str, Any] | None = None,
    reference_frame_review: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    validate_blueprint(blueprint)
    validate_material_inventory(inventory)
    strict_reference_binding = _validate_strict_reference_binding(
        blueprint,
        reference_mechanical_analysis,
        reference_frame_review,
    )
    validate_candidate_set(candidate_set, blueprint, inventory)
    targets = [
        _target_from_candidate(candidate, slot["slot_id"], blueprint, candidate_set, inventory)
        for slot in candidate_set["slots"]
        for candidate in slot["candidates"]
    ]
    targets.sort(key=lambda row: (row["slot_id"], row["candidate_set_rank"], row["candidate_id"]))
    return targets, strict_reference_binding


def candidate_review_targets(
    blueprint: dict[str, Any],
    candidate_set: dict[str, Any],
    inventory: dict[str, Any],
    *,
    reference_mechanical_analysis: dict[str, Any] | None = None,
    reference_frame_review: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return canonical ordered candidate targets without imposing a batch."""
    targets, _ = _candidate_review_context(
        blueprint,
        candidate_set,
        inventory,
        reference_mechanical_analysis=reference_mechanical_analysis,
        reference_frame_review=reference_frame_review,
    )
    return targets


def _candidate_review_target_artifact(
    blueprint: dict[str, Any],
    candidate_set: dict[str, Any],
    inventory: dict[str, Any],
    targets: list[dict[str, Any]],
    strict_reference_binding: dict[str, Any] | None,
    *,
    batch_id: str,
    is_tail_batch: bool | None,
) -> dict[str, Any]:
    count = len(targets)
    if not count:
        raise BlueprintError("candidate review target has no candidates; emit a blocking gap outside this artifact")
    if is_tail_batch is None:
        is_tail_batch = count < 8
    artifact = {
        "schema_version": 1,
        "candidate_review_target_id": f"target-{canonical_sha256({'blueprint': canonical_sha256(blueprint), 'candidate_set': candidate_set['candidate_set_sha256'], 'batch_id': batch_id, 'candidate_ids': [row['candidate_id'] for row in targets]})}",
        "blueprint_sha256": canonical_sha256(blueprint),
        "candidate_set_sha256": candidate_set["candidate_set_sha256"],
        "semantic_database_sha256": inventory["semantic_database_sha256"],
        "material_inventory_sha256": inventory["material_inventory_sha256"],
        "batch_id": batch_id,
        "batch_size": count,
        "is_tail_batch": bool(is_tail_batch),
        "candidate_ids": [row["candidate_id"] for row in targets],
        "targets": targets,
    }
    if strict_reference_binding is not None:
        artifact["strict_reference_binding"] = strict_reference_binding
    artifact["candidate_review_target_sha256"] = canonical_sha256(artifact)
    return artifact


def build_candidate_review_target(blueprint: dict[str, Any], candidate_set: dict[str, Any], inventory: dict[str, Any], *, batch_id: str = "batch-1", candidate_ids: list[str] | None = None, is_tail_batch: bool | None = None, reference_mechanical_analysis: dict[str, Any] | None = None, reference_frame_review: dict[str, Any] | None = None) -> dict[str, Any]:
    targets, strict_reference_binding = _candidate_review_context(
        blueprint,
        candidate_set,
        inventory,
        reference_mechanical_analysis=reference_mechanical_analysis,
        reference_frame_review=reference_frame_review,
    )
    allowed_ids = set(candidate_ids) if candidate_ids is not None else None
    if allowed_ids is not None:
        targets = [target for target in targets if target["candidate_id"] in allowed_ids]
    if candidate_ids is not None and {row["candidate_id"] for row in targets} != allowed_ids:
        raise BlueprintError("review batch subset contains an unknown candidate identity")
    return _candidate_review_target_artifact(
        blueprint,
        candidate_set,
        inventory,
        targets,
        strict_reference_binding,
        batch_id=batch_id,
        is_tail_batch=is_tail_batch,
    )


def build_candidate_review_plan(
    blueprint: dict[str, Any],
    candidate_set: dict[str, Any],
    inventory: dict[str, Any],
    *,
    reference_mechanical_analysis: dict[str, Any] | None = None,
    reference_frame_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Split the canonical candidate order into deterministic review batches.

    Full batches contain at most 15 candidates.  A final remainder below 8 is
    explicitly marked as the tail exception already supported by the Phase 17
    contract.  The plan is an ephemeral projection, so it deliberately has no
    additional self-hash; each emitted target retains its existing canonical
    artifact identity.
    """
    targets, strict_reference_binding = _candidate_review_context(
        blueprint,
        candidate_set,
        inventory,
        reference_mechanical_analysis=reference_mechanical_analysis,
        reference_frame_review=reference_frame_review,
    )
    batches = []
    for offset in range(0, len(targets), 15):
        rows = targets[offset:offset + 15]
        is_tail = len(rows) < 8
        target = _candidate_review_target_artifact(
            blueprint,
            candidate_set,
            inventory,
            rows,
            strict_reference_binding,
            batch_id=f"batch-{len(batches) + 1}",
            is_tail_batch=is_tail,
        )
        batches.append(target)

    required_by_slot = {slot["id"]: bool(slot["required"]) for slot in blueprint["slots"]}
    count_by_slot = {slot_id: 0 for slot_id in required_by_slot}
    for target in targets:
        count_by_slot[target["slot_id"]] += 1
    coverage = [
        {
            "slot_id": slot_id,
            "required": required,
            "candidate_count": count_by_slot[slot_id],
            "status": "reviewable" if count_by_slot[slot_id] else ("blocking_gap" if required else "optional_gap"),
        }
        for slot_id, required in required_by_slot.items()
    ]
    return {
        "schema_version": 1,
        "total_candidates": len(targets),
        "batch_count": len(batches),
        "coverage": coverage,
        "batches": batches,
    }


def validate_candidate_review_target(target: dict[str, Any], blueprint: dict[str, Any], candidate_set: dict[str, Any], inventory: dict[str, Any], *, reference_mechanical_analysis: dict[str, Any] | None = None, reference_frame_review: dict[str, Any] | None = None) -> dict[str, Any]:
    validate_blueprint(blueprint); validate_material_inventory(inventory); validate_candidate_set(candidate_set, blueprint, inventory)
    strict_reference_binding = _validate_strict_reference_binding(blueprint, reference_mechanical_analysis, reference_frame_review)
    _check_schema(target, "candidate_review_target"); _self_hash(target, "candidate_review_target_sha256")
    if target["blueprint_sha256"] != canonical_sha256(blueprint) or target["candidate_set_sha256"] != candidate_set["candidate_set_sha256"] or target["semantic_database_sha256"] != inventory["semantic_database_sha256"] or target["material_inventory_sha256"] != inventory["material_inventory_sha256"]:
        raise BlueprintError("candidate review target trust anchor mismatch")
    if target["batch_size"] != len(target["targets"]): raise BlueprintError("candidate review target batch size mismatch")
    if target["candidate_ids"] != [row["candidate_id"] for row in target["targets"]]: raise BlueprintError("candidate_ids must be the ordered target identity list")
    validate_review_batch_size(target["batch_size"], target["is_tail_batch"])
    if strict_reference_binding is None:
        if "strict_reference_binding" in target: raise BlueprintError("non-reference target cannot carry strict reference binding")
    elif target.get("strict_reference_binding") != strict_reference_binding:
        raise BlueprintError("candidate review target strict reference binding mismatch")
    expected = build_candidate_review_target(blueprint, candidate_set, inventory, batch_id=target["batch_id"], candidate_ids=target["candidate_ids"], is_tail_batch=target["is_tail_batch"], reference_mechanical_analysis=reference_mechanical_analysis, reference_frame_review=reference_frame_review)
    if _unsigned(target, "candidate_review_target_sha256") != _unsigned(expected, "candidate_review_target_sha256"):
        raise BlueprintError("candidate review target is not deterministic")
    ids = set()
    for row in target["targets"]:
        if row["candidate_id"] in ids: raise BlueprintError("candidate target identity collision")
        ids.add(row["candidate_id"])
        _positive_range(row["segment_start_seconds"], row["segment_end_seconds"], "segment")
        _positive_range(row["source_start_seconds"], row["source_end_seconds"], "selected source")
        if row["source_start_seconds"] < row["segment_start_seconds"] or row["source_end_seconds"] > row["segment_end_seconds"]: raise BlueprintError("selected range leaves segment")
        if row["candidate_id"] != _candidate_identity(row, row["slot_id"]): raise BlueprintError("candidate identity mismatch")
        if row["clip_dir"] == f"candidate-review/{row['candidate_id']}/clip" and row["vision_token"] == hashlib.sha256(f"vision:{row['candidate_id']}".encode()).hexdigest()[:16] and row["review_receipt_id"] == f"review-{row['candidate_id']}":
            pass
        else: raise BlueprintError("candidate review identity is not bound to selected range")
    return target


def build_candidate_frame_manifest(target: dict[str, Any], *, frame_paths: list[str], frame_times: list[float], frame_origin: str = "ffmpeg_source_test", use_context: str = "synthetic_test", resolve_binding: dict[str, Any] | None = None) -> dict[str, Any]:
    if len(frame_paths) != len(frame_times) or not frame_paths: raise BlueprintError("frame manifest needs ordered frames and times")
    frames = []
    for index, (path, time_seconds) in enumerate(zip(frame_paths, frame_times), 1):
        absolute = str(Path(path).expanduser().resolve())
        if _finite(time_seconds, "frame time") < target["source_start_seconds"] or _finite(time_seconds, "frame time") >= target["source_end_seconds"]: raise BlueprintError("frame time outside selected range")
        frames.append({"index": index, "time_seconds": float(time_seconds), "absolute_path": absolute, "bytes_sha256": _file_sha(absolute)})
    artifact = {"schema_version": 1, "candidate_id": target["candidate_id"], "slot_id": target["slot_id"], "blueprint_sha256": target["blueprint_sha256"], "candidate_set_sha256": target["candidate_set_sha256"], "material_inventory_sha256": target["material_inventory_sha256"], "semantic_database_sha256": target["semantic_database_sha256"], "source_sha256": target["source_sha256"], "current_index_sha256": target["current_index_sha256"], "segment_provenance_receipt_sha256": target["segment_provenance_receipt_sha256"], "source_start_seconds": target["source_start_seconds"], "source_end_seconds": target["source_end_seconds"], "frame_origin": frame_origin, "use_context": use_context, "resolve_binding": resolve_binding, "frames": frames}
    artifact["candidate_frame_manifest_sha256"] = canonical_sha256(artifact)
    return artifact


def validate_candidate_frame_manifest(manifest: dict[str, Any], target: dict[str, Any], *, verify_files: bool = True) -> dict[str, Any]:
    _check_schema(manifest, "candidate_frame_manifest"); _self_hash(manifest, "candidate_frame_manifest_sha256")
    for field in ("blueprint_sha256", "candidate_set_sha256", "material_inventory_sha256", "semantic_database_sha256", "source_sha256", "current_index_sha256", "segment_provenance_receipt_sha256"):
        if manifest[field] != target.get(field): raise BlueprintError(f"frame manifest {field} trust anchor mismatch")
    if manifest["candidate_id"] != target["candidate_id"] or manifest["slot_id"] != target["slot_id"]: raise BlueprintError("frame manifest target mismatch")
    if manifest["source_start_seconds"] != target["source_start_seconds"] or manifest["source_end_seconds"] != target["source_end_seconds"]: raise BlueprintError("frame manifest selected range mismatch")
    if manifest["frame_origin"] == "resolve_rendered_repaired":
        binding = manifest.get("resolve_binding") or {}
        required = {"duplicate_timeline_id", "timeline_item_id", "picture_repair_marker_id", "picture_repair_receipt_sha256"}
        if set(binding) != required: raise BlueprintError("Resolve-rendered manifest requires picture-repair binding")
        _sha(binding["picture_repair_receipt_sha256"], "picture repair receipt")
    elif manifest["frame_origin"] == "ffmpeg_source_test":
        if manifest["use_context"] not in {"synthetic_test", "mechanical_test", "unit_test"}: raise BlueprintError("ffmpeg source frames cannot be production evidence")
    else: raise BlueprintError("unknown frame origin")
    last = 0
    shared_rows = []
    for frame in manifest["frames"]:
        if frame["index"] <= last: raise BlueprintError("frame indices must be ordered")
        last = frame["index"]
        if not manifest["source_start_seconds"] <= frame["time_seconds"] < manifest["source_end_seconds"]: raise BlueprintError("frame outside selected range")
        if verify_files and _file_sha(frame["absolute_path"]) != frame["bytes_sha256"]: raise BlueprintError("frame bytes SHA mismatch")
        shared_rows.append({"index": frame["index"], "time_seconds": frame["time_seconds"], "review_path": frame["absolute_path"], "review_sha256": frame["bytes_sha256"]})
    normalized, error = frame_manifest(shared_rows, verify_files=verify_files)
    if normalized is None: raise BlueprintError(error or "semantic frame contract rejected manifest")
    return manifest


_VISUAL_FIELDS = ("subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use")


def _validate_visual_analysis(analysis: dict[str, Any], manifest: dict[str, Any]) -> str:
    if analysis.get("audio_status") != "audio_not_reviewed": raise BlueprintError("unheard audio must be audio_not_reviewed")
    rows = analysis.get("frames")
    expected_indices = [frame["index"] for frame in manifest["frames"]]
    actual_indices = [row.get("index") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    if actual_indices != expected_indices or len(set(actual_indices)) != len(actual_indices): raise BlueprintError("every supplied frame needs unique ordered read evidence")
    if any(not isinstance(row, dict) or row.get("read") is not True or not str(row.get("observation") or "").strip() for row in rows): raise BlueprintError("frame review is incomplete")
    shots = analysis.get("shots")
    if not isinstance(shots, list) or not shots: raise BlueprintError("strict review needs shot descriptions")
    fingerprints = set()
    for shot in shots:
        if not isinstance(shot, dict) or not shot.get("frame_indices"): raise BlueprintError("every shot needs frame coverage")
        if not set(shot["frame_indices"]) <= {frame["index"] for frame in manifest["frames"]}: raise BlueprintError("shot references an unread frame")
        if any(not str(shot.get(field) or "").strip() for field in _VISUAL_FIELDS): raise BlueprintError("shot visual interpretation is incomplete")
        description = " ".join(str(shot.get(field)) for field in _VISUAL_FIELDS).lower()
        if any(token in description for token in ("b-roll shot", "winter atmosphere", "suitable for montage", "check start stability", "check end stability")): raise BlueprintError("generic template visual description")
        fingerprint = re.sub(r"[^a-z0-9\u3400-\u9fff]+", " ", description).strip()
        if fingerprint in fingerprints: raise BlueprintError("duplicate/template shot descriptions")
        fingerprints.add(fingerprint)
    return canonical_sha256(analysis)


def validate_review_batch_size(batch_size: int, is_tail_batch: bool) -> None:
    if not isinstance(batch_size, int) or batch_size < 1 or batch_size > 15 or (batch_size < 8 and not is_tail_batch):
        raise BlueprintError("review batch must be 8-15, or explicitly marked tail")


def build_candidate_review_result(target: dict[str, Any], manifest: dict[str, Any] | None, analysis: dict[str, Any] | None = None, *, status: str = "accepted", reviewer: str = "agent_visual_review", reason: str | None = None, slot_reasoning: str | None = None, transition_notes: str | None = None, quality_artifact: dict[str, Any] | None = None, source_start_seconds: float | None = None, source_end_seconds: float | None = None) -> dict[str, Any]:
    if status not in {"accepted", "rejected", "blocking_gap"}: raise BlueprintError("unknown review result status")
    if status == "accepted":
        if manifest is None or analysis is None or quality_artifact is None: raise BlueprintError("accepted review requires manifest, visual analysis, and independent quality artifact")
        validate_candidate_frame_manifest(manifest, target)
        if manifest["frame_origin"] != "resolve_rendered_repaired": raise BlueprintError("accepted review requires Resolve-rendered repaired frames")
        analysis_sha = _validate_visual_analysis(analysis, manifest)
        _validate_quality_artifact(quality_artifact, manifest, analysis_sha)
        if not str(slot_reasoning or analysis.get("slot_reasoning") or "").strip() or not str(transition_notes or analysis.get("transition_notes") or "").strip(): raise BlueprintError("accepted review needs explicit slot reasoning and transition notes")
        accepted_start = target["source_start_seconds"] if source_start_seconds is None else _finite(source_start_seconds, "accepted source start")
        accepted_end = target["source_end_seconds"] if source_end_seconds is None else _finite(source_end_seconds, "accepted source end")
        _positive_range(accepted_start, accepted_end, "accepted source")
        if accepted_start < target["source_start_seconds"] or accepted_end > target["source_end_seconds"]: raise BlueprintError("accepted subrange must be inside candidate selected range")
        accepted_frames = [frame["index"] for frame in manifest["frames"] if accepted_start <= frame["time_seconds"] < accepted_end]
        if not accepted_frames: raise BlueprintError("accepted subrange has no frame evidence")
        receipt = {"status": "verified", "candidate_id": target["candidate_id"], "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": analysis_sha, "quality_artifact_sha256": quality_artifact["quality_artifact_sha256"], "reviewer": reviewer, "source_start_seconds": accepted_start, "source_end_seconds": accepted_end, "accepted_frame_indices": accepted_frames}
    if status == "accepted":
        result = {"schema_version": 1, "candidate_review_result_id": f"result-{target['candidate_id']}", "candidate_review_result_sha256": "", "status": status, "candidate_id": target["candidate_id"], "slot_id": target["slot_id"], "blueprint_sha256": target["blueprint_sha256"], "candidate_set_sha256": target["candidate_set_sha256"], "material_inventory_sha256": target["material_inventory_sha256"], "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "source_start_seconds": accepted_start, "source_end_seconds": accepted_end, "accepted_frame_indices": accepted_frames, "reviewer": reviewer, "slot_reasoning": str(slot_reasoning or analysis["slot_reasoning"]), "transition_notes": str(transition_notes or analysis["transition_notes"]), "visual_analysis": analysis, "quality_artifact": quality_artifact, "verified_receipt": receipt}
    else:
        if not reason: raise BlueprintError("rejected/blocking review requires an explicit reason")
        result = {"schema_version": 1, "candidate_review_result_id": f"result-{target['candidate_id']}", "candidate_review_result_sha256": "", "status": status, "candidate_id": target["candidate_id"], "slot_id": target["slot_id"], "blueprint_sha256": target["blueprint_sha256"], "candidate_set_sha256": target["candidate_set_sha256"], "material_inventory_sha256": target["material_inventory_sha256"], ("reason" if status == "rejected" else "gap_id"): reason}
        if status == "blocking_gap": result["reason"] = reason; result["gap_id"] = "review-gap-" + target["slot_id"]
    result["candidate_review_result_sha256"] = canonical_sha256(_unsigned(result, "candidate_review_result_sha256"))
    return result


def validate_candidate_review_result(result: dict[str, Any], target: dict[str, Any], manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    _check_schema(result, "candidate_review_result"); _self_hash(result, "candidate_review_result_sha256")
    if result["candidate_id"] != target["candidate_id"] or result["slot_id"] != target["slot_id"] or result["blueprint_sha256"] != target["blueprint_sha256"] or result["candidate_set_sha256"] != target["candidate_set_sha256"] or result["material_inventory_sha256"] != target["material_inventory_sha256"]: raise BlueprintError("review result trust anchor mismatch")
    if result["status"] == "accepted":
        if manifest is None: raise BlueprintError("accepted review requires frame manifest")
        validate_candidate_frame_manifest(manifest, target)
        if manifest["frame_origin"] != "resolve_rendered_repaired": raise BlueprintError("accepted review requires Resolve-rendered repaired frames")
        if result["manifest_sha256"] != manifest["candidate_frame_manifest_sha256"] or result["verified_receipt"]["manifest_sha256"] != manifest["candidate_frame_manifest_sha256"] or result["verified_receipt"]["candidate_id"] != target["candidate_id"]: raise BlueprintError("review receipt identity mismatch")
        analysis_sha = _validate_visual_analysis(result["visual_analysis"], manifest)
        _validate_quality_artifact(result["quality_artifact"], manifest, analysis_sha)
        if result["verified_receipt"]["status"] != "verified" or result["verified_receipt"]["analysis_sha256"] != analysis_sha or result["verified_receipt"]["quality_artifact_sha256"] != result["quality_artifact"]["quality_artifact_sha256"] or result["verified_receipt"]["reviewer"] != result["reviewer"] or result["verified_receipt"]["source_start_seconds"] != result["source_start_seconds"] or result["verified_receipt"]["source_end_seconds"] != result["source_end_seconds"]: raise BlueprintError("review receipt analysis/quality/range mismatch")
        if not result.get("slot_reasoning") or not result.get("transition_notes"): raise BlueprintError("accepted review reasoning is required")
        _positive_range(result["source_start_seconds"], result["source_end_seconds"], "accepted source")
        if result["source_start_seconds"] < target["source_start_seconds"] or result["source_end_seconds"] > target["source_end_seconds"]: raise BlueprintError("accepted range mismatch")
        expected_indices = [frame["index"] for frame in manifest["frames"] if result["source_start_seconds"] <= frame["time_seconds"] < result["source_end_seconds"]]
        if result.get("accepted_frame_indices") != expected_indices or result["verified_receipt"].get("accepted_frame_indices") != expected_indices: raise BlueprintError("accepted frame evidence set is incomplete or unordered")
    elif result["status"] == "rejected":
        if set(result) - {"schema_version", "candidate_review_result_id", "candidate_review_result_sha256", "status", "candidate_id", "slot_id", "blueprint_sha256", "candidate_set_sha256", "material_inventory_sha256", "reason"}: raise BlueprintError("rejected result contains acceptance fields")
    else:
        if set(result) - {"schema_version", "candidate_review_result_id", "candidate_review_result_sha256", "status", "candidate_id", "slot_id", "blueprint_sha256", "candidate_set_sha256", "material_inventory_sha256", "gap_id", "reason"} or not result.get("gap_id") or not result.get("reason"): raise BlueprintError("blocking gap requires gap_id and reason only")
    return result


def _validate_quality_artifact(quality: dict[str, Any], manifest: dict[str, Any], analysis_sha: str) -> None:
    if not isinstance(quality, dict): raise BlueprintError("quality artifact must be an object")
    _check_schema(quality, "quality_artifact")
    _self_hash(quality, "quality_artifact_sha256")
    sidecar = quality.get("sidecar_path")
    if not sidecar or _file_sha(sidecar) != quality["sidecar_sha256"]: raise BlueprintError("quality artifact requires unchanged sidecar bytes")
    sidecar_value = _quality_sidecar(sidecar)
    if quality["status"] != "verified" or quality["passed"] is not True or quality["manifest_sha256"] != manifest["candidate_frame_manifest_sha256"] or quality["analysis_sha256"] != analysis_sha or quality["frame_count"] != len(manifest["frames"]): raise BlueprintError("quality artifact is not bound to this review")
    expected_sidecar = {"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": analysis_sha, "frame_count": len(manifest["frames"])}
    if any(sidecar_value.get(key) != value for key, value in expected_sidecar.items()): raise BlueprintError("quality sidecar content is not bound to this review")


def build_quality_artifact(manifest: dict[str, Any], analysis: dict[str, Any], *, sidecar_path: str) -> dict[str, Any]:
    """Create an independent quality result after an external/local quality gate.

    The function only packages a caller-supplied gate result; it never claims
    that vendored visual tooling was run.  Callers must pass the sidecar SHA
    produced by that gate.
    """
    absolute = str(Path(sidecar_path).expanduser().resolve()); sidecar = _quality_sidecar(absolute); sidecar_sha256 = _file_sha(absolute)
    expected = {"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(analysis), "frame_count": len(manifest["frames"])}
    if any(sidecar.get(key) != value for key, value in expected.items()): raise BlueprintError("quality sidecar content does not match manifest/analysis")
    artifact = {"schema_version": 1, "status": "verified", "passed": True, "manifest_sha256": expected["manifest_sha256"], "analysis_sha256": expected["analysis_sha256"], "frame_count": expected["frame_count"], "sidecar_sha256": sidecar_sha256, "sidecar_path": absolute}
    artifact["quality_artifact_sha256"] = canonical_sha256(artifact)
    return artifact


def build_reference_quality_artifact(mechanical: dict[str, Any], *, reviewed_shots: list[dict[str, Any]], sidecar_path: str) -> dict[str, Any]:
    absolute = str(Path(sidecar_path).expanduser().resolve()); sidecar = _quality_sidecar(absolute); sidecar_sha256 = _file_sha(absolute)
    reviewed_sha = canonical_sha256(reviewed_shots); frame_count = sum(len(shot["frames"]) for shot in mechanical["detected_shots"]); shot_count = len(mechanical["detected_shots"])
    expected = {"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": frame_count, "shot_count": shot_count, "reviewed_shots_sha256": reviewed_sha}
    if any(sidecar.get(key) != value for key, value in expected.items()): raise BlueprintError("reference quality sidecar content does not match review")
    artifact = {"schema_version": 1, **expected, "sidecar_sha256": sidecar_sha256, "sidecar_path": absolute}
    artifact["quality_artifact_sha256"] = canonical_sha256(artifact)
    return artifact


def build_reference_mechanical_analysis(reference_path: str | Path, *, detected_shots: list[dict[str, Any]], keyframe_limit: int | None = None, ffprobe_receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    path = Path(reference_path).expanduser().resolve()
    if not path.is_file(): raise BlueprintError("reference mechanical adapter accepts local files only")
    source_sha = sha256_file(path)
    if ffprobe_receipt is None:
        try:
            proc = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)], capture_output=True, text=True, check=True)
            ffprobe_receipt = {"tool": "ffprobe", "version": "local", "stdout_sha256": hashlib.sha256(proc.stdout.encode()).hexdigest()}
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BlueprintError(f"ffprobe mechanical analysis failed: {exc}") from exc
    shots = []
    total_frames = 0
    for raw in detected_shots:
        shot = dict(raw); _positive_range(shot.get("in_seconds"), shot.get("out_seconds"), f"shot {shot.get('id')}")
        frames = shot.get("frames") if isinstance(shot.get("frames"), list) else []
        if not frames: raise BlueprintError("every detected shot must retain at least one keyframe")
        normalized = []
        for index, frame in enumerate(frames, 1):
            frame = dict(frame); frame["index"] = index; frame["bytes_sha256"] = _file_sha(frame["absolute_path"])
            if not shot["in_seconds"] <= _finite(frame["time_seconds"], "frame time") < shot["out_seconds"]: raise BlueprintError("mechanical frame outside shot")
            normalized.append(frame)
        total_frames += len(normalized); shot["frames"] = normalized; shots.append(shot)
    if keyframe_limit is not None and keyframe_limit < len(shots): raise BlueprintError("global keyframe limit cannot leave a shot without coverage")
    artifact = {"schema_version": 1, "status": "mechanical_complete", "reference_file": {"absolute_path": str(path), "bytes_sha256": source_sha}, "ffprobe_receipt": ffprobe_receipt, "detected_shots": shots, "keyframe_count": total_frames, "upstream": {"adapter": "local-ffprobe", "version": "local", "commit_or_manifest": "local-runtime", "failed_steps": []}}
    artifact["reference_mechanical_analysis_sha256"] = canonical_sha256(artifact)
    return artifact


def validate_reference_mechanical_analysis(analysis: dict[str, Any], *, verify_files: bool = True,
        file_resolver: Callable[[str], str] | None = None) -> dict[str, Any]:
    _check_schema(analysis, "reference_mechanical_analysis"); _self_hash(analysis, "reference_mechanical_analysis_sha256")
    ref = analysis["reference_file"]
    if verify_files and _file_sha(file_resolver(ref["absolute_path"]) if file_resolver else ref["absolute_path"]) != ref["bytes_sha256"]: raise BlueprintError("reference source bytes changed")
    seen = set()
    for shot in analysis["detected_shots"]:
        if shot["id"] in seen: raise BlueprintError("duplicate reference shot")
        seen.add(shot["id"]); _positive_range(shot["in_seconds"], shot["out_seconds"], "reference shot")
        if not shot["frames"]: raise BlueprintError("reference shot has zero frame coverage")
        for frame in shot["frames"]:
            if not shot["in_seconds"] <= frame["time_seconds"] < shot["out_seconds"]: raise BlueprintError("reference frame outside shot")
            if verify_files and _file_sha(file_resolver(frame["absolute_path"]) if file_resolver else frame["absolute_path"]) != frame["bytes_sha256"]: raise BlueprintError("reference frame bytes changed")
    if analysis["keyframe_count"] != sum(len(shot["frames"]) for shot in analysis["detected_shots"]): raise BlueprintError("mechanical frame count mismatch")
    return analysis


def build_reference_frame_review(mechanical: dict[str, Any], *, interpretations: list[dict[str, Any]], quality_artifact: dict[str, Any], reviewer: str = "agent_visual_review") -> dict[str, Any]:
    validate_reference_mechanical_analysis(mechanical)
    if not interpretations or len(interpretations) != len(mechanical["detected_shots"]): raise BlueprintError("strict reference review needs every shot")
    shots = []
    for shot, interpretation in zip(mechanical["detected_shots"], interpretations):
        row = dict(interpretation); row["shot_id"] = shot["id"]; row.setdefault("frame_indices", [frame["index"] for frame in shot["frames"]]); shots.append(row)
    _validate_reference_quality_artifact(quality_artifact, mechanical, shots)
    artifact = {"schema_version": 1, "status": "verified", "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"], "reviewer": reviewer, "audio_status": "audio_not_reviewed", "quality_artifact": quality_artifact, "shots": shots, "review_receipt": {"status": "verified", "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "quality_artifact_sha256": quality_artifact["quality_artifact_sha256"], "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"], "reviewer": reviewer, "reviewed_shots_sha256": canonical_sha256(shots)}}
    artifact["reference_frame_review_sha256"] = canonical_sha256(artifact)
    return artifact


def validate_reference_frame_review(review: dict[str, Any], mechanical: dict[str, Any], *,
        file_resolver: Callable[[str], str] | None = None) -> dict[str, Any]:
    # Migration can resolve the original paths against an exact archive copy.
    # Hashes and all semantic/coverage gates still apply to the original records.
    validate_reference_mechanical_analysis(mechanical, file_resolver=file_resolver); _check_schema(review, "reference_frame_review"); _self_hash(review, "reference_frame_review_sha256")
    if review["mechanical_analysis_sha256"] != mechanical["reference_mechanical_analysis_sha256"] or review["reference_file_sha256"] != mechanical["reference_file"]["bytes_sha256"]: raise BlueprintError("reference review trust anchor mismatch")
    _validate_reference_quality_artifact(review["quality_artifact"], mechanical, review["shots"], file_resolver=file_resolver)
    if review["audio_status"] != "audio_not_reviewed": raise BlueprintError("reference audio was not reviewed")
    mechanical_ids = {shot["id"]: {frame["index"] for frame in shot["frames"]} for shot in mechanical["detected_shots"]}
    expected_shot_ids = [shot["id"] for shot in mechanical["detected_shots"]]
    if [row["shot_id"] for row in review["shots"]] != expected_shot_ids: raise BlueprintError("reference review shot coverage/order incomplete")
    receipt = review["review_receipt"]
    expected_receipt = {"status": "verified", "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "quality_artifact_sha256": review["quality_artifact"]["quality_artifact_sha256"], "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"], "reviewer": review["reviewer"], "reviewed_shots_sha256": canonical_sha256(review["shots"])}
    if receipt != expected_receipt: raise BlueprintError("reference review receipt is not internally bound")
    for row in review["shots"]:
        if not set(row["frame_indices"]) == mechanical_ids[row["shot_id"]]: raise BlueprintError("reference shot does not cover every mechanical frame")
        reads = row.get("frame_reads")
        expected_indices = sorted(mechanical_ids[row["shot_id"]]); actual_indices = [item.get("index") for item in reads] if isinstance(reads, list) else []
        if actual_indices != expected_indices or len(set(actual_indices)) != len(actual_indices) or any(item.get("read") is not True or not str(item.get("observation") or "").strip() for item in reads): raise BlueprintError("reference frame reading evidence is incomplete")
        if any(not str(row.get(field) or "").strip() for field in _VISUAL_FIELDS): raise BlueprintError("reference visual interpretation incomplete")
    fingerprints = set()
    for row in review["shots"]:
        fingerprint = re.sub(r"[^a-z0-9\u3400-\u9fff]+", " ", " ".join(str(row[field]) for field in _VISUAL_FIELDS).lower()).strip()
        if any(token in fingerprint for token in ("b-roll shot", "winter atmosphere", "suitable for montage", "check start stability", "check end stability")): raise BlueprintError("generic template reference description")
        if fingerprint in fingerprints: raise BlueprintError("duplicate/template reference descriptions")
        fingerprints.add(fingerprint)
    return review


def _validate_reference_quality_artifact(quality: dict[str, Any], mechanical: dict[str, Any], shots: list[dict[str, Any]], *,
        file_resolver: Callable[[str], str] | None = None) -> None:
    _check_schema(quality, "reference_quality_artifact"); _self_hash(quality, "quality_artifact_sha256")
    expected_frames = sum(len(shot["frames"]) for shot in mechanical["detected_shots"])
    if quality["status"] != "verified" or quality["passed"] is not True or quality["mechanical_analysis_sha256"] != mechanical["reference_mechanical_analysis_sha256"] or quality["frame_count"] != expected_frames or quality["shot_count"] != len(shots) or quality["reviewed_shots_sha256"] != canonical_sha256(shots): raise BlueprintError("reference quality artifact is not bound to reviewed content")
    sidecar_path = file_resolver(quality["sidecar_path"]) if file_resolver else quality["sidecar_path"]
    if not sidecar_path or _file_sha(sidecar_path) != quality["sidecar_sha256"]: raise BlueprintError("reference quality sidecar bytes changed")
    sidecar = _quality_sidecar(sidecar_path)
    if any(sidecar.get(key) != quality.get(key) for key in ("status", "passed", "mechanical_analysis_sha256", "frame_count", "shot_count", "reviewed_shots_sha256")): raise BlueprintError("reference quality sidecar content is not bound to reviewed content")
