"""Translate OpenMontage personal-footage cuts into a Resolve assembly.

The preparation function is read-only. Execution requires the exact prepared
plan hash. Legacy projects require human-approved stage checkpoints; the user's
Mac development policy accepts existing semantics without fabricating approvals.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable

try:
    from scripts.semantic_acceptance import load_semantic_policy, segment_semantics
except ModuleNotFoundError:
    from semantic_acceptance import load_semantic_policy, segment_semantics

try:
    from scripts.candidate_geometry_plan import write_json
    from scripts.material_inventory import build_material_inventory
    from scripts.native_video_retrieval_v2 import (
        sha256_file, validate_retrieval_v2_database_readonly,
    )
except ModuleNotFoundError:
    from candidate_geometry_plan import write_json
    from material_inventory import build_material_inventory
    from native_video_retrieval_v2 import sha256_file, validate_retrieval_v2_database_readonly


class OpenMontageResolveError(ValueError):
    pass


def _canonical_sha256(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_sha256(plan: dict[str, Any]) -> str:
    unsigned = {key: value for key, value in plan.items() if key != "plan_sha256"}
    return _canonical_sha256(unsigned)


def _approved_checkpoint(
    checkpoint: dict[str, Any], stage: str, artifact_name: str,
    artifact: dict[str, Any],
    semantic_policy: dict[str, Any] | None = None,
) -> None:
    if (checkpoint.get("pipeline_type") != "documentary-montage"
            or checkpoint.get("stage") != stage
            or (semantic_policy is None and (checkpoint.get("status") != "completed"
                or checkpoint.get("human_approved") is not True))
            or (semantic_policy is not None and checkpoint.get("status") not in
                {"completed", "awaiting_human"})
            or checkpoint.get("artifacts", {}).get(artifact_name) != artifact):
        raise OpenMontageResolveError(
            f"{stage} checkpoint is not human-approved for this {artifact_name}"
        )


def _time(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise OpenMontageResolveError(f"{field} must be a finite number")
    return float(value)


def _current_conflicts(
    database: Path, clip_id: str, attempt_id: str,
    segment_index: int, expected_count: int,
) -> list[dict[str, Any]]:
    try:
        from scripts.retrieval_v2_semantic_readback import _open_immutable, _segment_conflicts
    except ModuleNotFoundError:
        from retrieval_v2_semantic_readback import _open_immutable, _segment_conflicts
    with closing(_open_immutable(database)) as connection:
        return _segment_conflicts(
            connection, clip_id=clip_id, attempt_id=attempt_id,
            segment_index=segment_index, expected_count=expected_count,
        )


def build_assembly_plan(
    asset_manifest: dict[str, Any], edit_decisions: dict[str, Any],
    assets_checkpoint: dict[str, Any], edit_checkpoint: dict[str, Any],
    pointer_path: Path,
    *, semantic_policy: dict[str, Any] | None = None,
    reference_binding: dict[str, Any] | None = None,
    _inventory_reader: Callable[..., dict[str, Any]] | None = None,
    local_pointer_path: Path | None = None,
) -> dict[str, Any]:
    """Bind upstream cuts to the current accepted Windows segments and media."""
    if local_pointer_path is not None:
        if reference_binding is not None or _inventory_reader is not None:
            raise OpenMontageResolveError("local idea choices cannot inherit Windows or reference bindings")
        from scripts.openmontage_local_index import build_local_plan
        return build_local_plan(asset_manifest, edit_decisions, assets_checkpoint, edit_checkpoint,
                                local_pointer_path, semantic_policy=semantic_policy)
    if edit_decisions.get("metadata", {}).get("local_index_binding") is not None:
        raise OpenMontageResolveError("local choices require their separate local-index route")
    if semantic_policy is not None and (semantic_policy.get("format") != "mac-semantic-acceptance-1"
            or semantic_policy.get("mode") != "accept_existing_prefer_qwen4b"
            or not semantic_policy.get("authorization_note")):
        raise OpenMontageResolveError("invalid semantic acceptance policy")
    _approved_checkpoint(assets_checkpoint, "assets", "asset_manifest", asset_manifest, semantic_policy)
    _approved_checkpoint(edit_checkpoint, "edit", "edit_decisions", edit_decisions, semantic_policy)
    if assets_checkpoint.get("project_id") != edit_checkpoint.get("project_id"):
        raise OpenMontageResolveError("assets and edit checkpoints belong to different projects")
    if (edit_decisions.get("version") != "1.0"
            or edit_decisions.get("renderer_family") != "documentary-montage"
            or edit_decisions.get("render_runtime") != "resolve"):
        raise OpenMontageResolveError("edit decisions are not a Resolve documentary edit")
    if edit_decisions.get("transitions"):
        raise OpenMontageResolveError("global transitions are not supported in the rough assembly")

    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    database = Path(pointer["database_path"])
    accepted = validate_retrieval_v2_database_readonly(
        database, contract=database.parent / "RETRIEVAL_V2_CONTRACT.json",
        expected_database_sha256=pointer["database_sha256"],
    )
    if not accepted["production_ready"]:
        raise OpenMontageResolveError("Windows Retrieval v2 database is not production-ready")
    reader = _inventory_reader if _inventory_reader is not None else build_material_inventory
    inventory = reader(database, expected_sha256=accepted["database_sha256"])
    indexed = {
        (clip["clip_id"], clip["attempt_id"], segment["segment_index"]): (clip, segment)
        for clip in inventory["clips"] for segment in clip["segments"]
    }
    assets = {asset["id"]: asset for asset in asset_manifest["assets"]}
    if len(assets) != len(asset_manifest["assets"]):
        raise OpenMontageResolveError("asset IDs must be unique")
    cuts = edit_decisions.get("cuts")
    if not isinstance(cuts, list) or not cuts:
        raise OpenMontageResolveError("edit has no cuts")

    shots = []
    record_in = 0.0
    verified_source_hashes: dict[Path, str] = {}
    for cut in cuts:
        if cut.get("speed", 1.0) != 1.0 or cut.get("layer", "primary") != "primary":
            raise OpenMontageResolveError("speed changes and extra video layers are not yet supported")
        if (cut.get("transform") or cut.get("transition_in") not in (None, "cut")
                or cut.get("transition_out") not in (None, "cut")
                or cut.get("transition_duration", 0) != 0):
            raise OpenMontageResolveError("transforms and non-cut transitions are not yet supported")
        asset = assets.get(cut["source"])
        if not asset or asset.get("type") != "video" or asset.get("source_tool") != "personal_footage_search":
            raise OpenMontageResolveError("cut must name a personal-footage video asset")
        candidate_id = asset.get("retrieval_candidate_id")
        if not isinstance(candidate_id, str) or candidate_id.count(":") != 2:
            raise OpenMontageResolveError("asset has no complete Retrieval v2 segment identity")
        clip_id, attempt_id, index_text = candidate_id.rsplit(":", 2)
        try:
            clip, segment = indexed[(clip_id, attempt_id, int(index_text))]
        except (KeyError, ValueError) as exc:
            raise OpenMontageResolveError("asset is not a current Windows segment") from exc
        evidence = asset.get("retrieval_evidence") or {}
        if (evidence.get("database_sha256") != accepted["database_sha256"]
                or (semantic_policy is None and (evidence.get("frame_review_status") != "verified"
                    or not evidence.get("frame_evidence")))
                or evidence.get("editing_authorized") is not False):
            raise OpenMontageResolveError("asset lacks bound frame review or preserves no recall gate")
        supplied_conflicts = evidence.get("conflicts")
        if not isinstance(supplied_conflicts, list):
            raise OpenMontageResolveError("asset must preserve Retrieval v2 conflict detail")
        actual_conflicts = _current_conflicts(
            database, clip_id, attempt_id, int(index_text), len(supplied_conflicts)
        )
        if supplied_conflicts != actual_conflicts:
            raise OpenMontageResolveError("asset conflict detail differs from current Windows evidence")
        if actual_conflicts and not evidence.get("human_resolution_note") and semantic_policy is None:
            raise OpenMontageResolveError("asset has unresolved model conflicts")
        source = Path(asset["path"])
        if (not source.is_absolute() or not source.is_file()
                or not source.as_posix().endswith("/" + clip["relative_path"])):
            raise OpenMontageResolveError("asset source is missing or differs from Windows provenance")
        if asset.get("source_sha256") != clip["source_sha256"]:
            raise OpenMontageResolveError("asset source SHA differs from Windows provenance")
        if source not in verified_source_hashes:
            verified_source_hashes[source] = sha256_file(source)
        if verified_source_hashes[source] != clip["source_sha256"]:
            raise OpenMontageResolveError("source media changed after indexing")
        source_in = _time(cut["in_seconds"], "cut.in_seconds")
        source_out = _time(cut["out_seconds"], "cut.out_seconds")
        if not (segment["start_seconds"] <= source_in < source_out <= segment["end_seconds"]
                and asset["source_in_seconds"] <= source_in
                and source_out <= asset["source_out_seconds"]):
            raise OpenMontageResolveError("cut extends beyond its reviewed Windows segment")
        duration = source_out - source_in
        shots.append({
            "asset_id": asset["id"], "candidate_id": candidate_id,
            "source_path": str(source), "source_sha256": clip["source_sha256"],
            "source_in_seconds": source_in, "source_out_seconds": source_out,
            "record_in_seconds": record_in, "record_out_seconds": record_in + duration,
            "reason": cut.get("reason", ""),
        })
        if semantic_policy is not None:
            shots[-1]["semantic_selection"] = segment_semantics(
                database, clip_id, attempt_id, int(index_text),
            )
            shots[-1]["original_conflicts"] = actual_conflicts
        record_in += duration

    plan = {
        "format": "openmontage-resolve-assembly-1",
        "database_path": str(database),
        "database_sha256": accepted["database_sha256"],
        "edit_decisions_sha256": _canonical_sha256(edit_decisions),
        "deferred_components": [
            name for name in ("audio", "music", "subtitles", "overlays", "end_tag")
            if edit_decisions.get(name) and (
                not isinstance(edit_decisions[name], dict) or edit_decisions[name].get("enabled") is not False)
        ],
        "assets_checkpoint_project_id": assets_checkpoint.get("project_id"),
        "shots": shots, "duration_seconds": record_in,
        "editing_authorized": False, "human_confirmation_required": True,
        "delivery_status": "assembly_only_no_audio_or_render",
    }
    if semantic_policy is not None:
        plan["semantic_policy"] = semantic_policy
        plan["semantic_confirmation_required"] = False
    if reference_binding is not None:
        plan["reference_style_binding"] = reference_binding
    plan["plan_sha256"] = plan_sha256(plan)
    return plan


async def execute_assembly_plan(
    plan: dict[str, Any], *, approved_plan_sha256: str,
    asset_manifest: dict[str, Any], edit_decisions: dict[str, Any],
    assets_checkpoint: dict[str, Any], edit_checkpoint: dict[str, Any],
    pointer_path: Path,
    config_path: Path, project_name: str, output_root: Path,
    semantic_policy: dict[str, Any] | None = None,
    reference_binding: dict[str, Any] | None = None,
    finishing_brief: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a new Resolve project only after an exact approved-plan replay."""
    if approved_plan_sha256 != plan.get("plan_sha256") or plan_sha256(plan) != approved_plan_sha256:
        raise OpenMontageResolveError("approved plan SHA does not match the requested edit")
    current = build_assembly_plan(
        asset_manifest, edit_decisions, assets_checkpoint, edit_checkpoint, pointer_path,
        semantic_policy=semantic_policy, reference_binding=reference_binding,
        **({"local_pointer_path": pointer_path.parent / "local-semantic-active.json"}
           if plan.get("source_index_kind") == "local_verified" else {}),
    )
    if "resolve_backend" in plan:
        from scripts.resolve_task_backend import OFFICIAL, task_backend
        from scripts.resolve_internal_transport import native_business_call
        from scripts.resolve_production_backend import OfficialProductionBackend
        if (plan["resolve_backend"] != OFFICIAL
                or task_backend(config_path.parent.parent, str(output_root / "assembly-plan.json"),
                                approved_plan_sha256)["backend"] != OFFICIAL
                or not isinstance(native_business_call(), OfficialProductionBackend)):
            raise OpenMontageResolveError("official plan requires the pinned official production executor")
        current = {**current, "resolve_backend": OFFICIAL}
        if "finishing_intent" in plan or "finishing_evidence" in plan:
            from scripts.macos_app_bridge import _openmontage_finishing_intent, _openmontage_finishing_evidence
            intent = _openmontage_finishing_intent({"brief": finishing_brief or {}}, len(current["shots"]))
            if intent is None:
                raise OpenMontageResolveError("official finishing plan requires its original production brief")
            current["finishing_intent"] = intent
            if "finishing_evidence" in plan:
                current["finishing_evidence"] = _openmontage_finishing_evidence(current, intent)
        from scripts.production_model import plan_binding, picture_plan_setting
        if (provider := plan_binding(plan)) is not None:
            current["production_model"] = provider
        if (picture := picture_plan_setting(plan)) is not None:
            current["picture_model"] = picture
        current["plan_sha256"] = plan_sha256(current)
    if current != plan:
        raise OpenMontageResolveError("plan differs from current approved assets or source evidence")
    try:
        from scripts.direct_v2_resolve import execute_shots
    except ModuleNotFoundError:
        from direct_v2_resolve import execute_shots
    dolby = plan.get("finishing_intent", {}).get("delivery") == "dolby_vision"
    receipt = await execute_shots(
        plan["shots"], config_path=config_path, project_name=project_name,
        output_root=output_root, source_timeline_name="OpenMontage Source",
        work_timeline_name="OpenMontage Assembly",
        match_source_frame_rate=True,
        timeline_frame_rate=plan.get("finishing_intent", {}).get("timeline_frame_rate", "source"),
        initialize_sdr_pipeline=not dolby,
        **({"initialize_dolby_pipeline": True} if dolby else {}),
        **({"source_clock_validation": plan["source_clock_validation"]}
           if plan.get("source_index_kind") == "local_verified" else {}),
    )
    receipt["openmontage_plan_sha256"] = approved_plan_sha256
    receipt["status"] = "assembled_pending_audio_render"
    receipt["deferred_components"] = plan["deferred_components"]
    receipt["edit_decisions_sha256"] = plan["edit_decisions_sha256"]
    receipt["editing_authorized"] = False
    receipt["human_confirmation_required"] = True
    receipt["semantic_confirmation_required"] = semantic_policy is None
    write_json(output_root / "resolve-receipt.json", receipt)
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "execute"))
    parser.add_argument("--asset-manifest", type=Path, required=True)
    parser.add_argument("--edit-decisions", type=Path, required=True)
    parser.add_argument("--assets-checkpoint", type=Path, required=True)
    parser.add_argument("--edit-checkpoint", type=Path, required=True)
    parser.add_argument("--pointer", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--approved-plan-sha256")
    parser.add_argument("--mcp-config", type=Path)
    parser.add_argument("--project-name")
    parser.add_argument("--output-root", type=Path)
    args = parser.parse_args()
    semantic_policy = load_semantic_policy(args.pointer.resolve().parent.parent)
    manifest = json.loads(args.asset_manifest.read_text(encoding="utf-8"))
    edit = json.loads(args.edit_decisions.read_text(encoding="utf-8"))
    checkpoint = json.loads(args.assets_checkpoint.read_text(encoding="utf-8"))
    edit_checkpoint = json.loads(args.edit_checkpoint.read_text(encoding="utf-8"))
    if args.operation == "prepare":
        if args.plan.exists():
            parser.error("plan path already exists")
        plan = build_assembly_plan(manifest, edit, checkpoint, edit_checkpoint, args.pointer,
                                   semantic_policy=semantic_policy)
        write_json(args.plan, plan)
        print(json.dumps({"status": "plan_ready", "plan_path": str(args.plan),
                          "plan_sha256": plan["plan_sha256"],
                          "shot_count": len(plan["shots"]),
                          "editing_authorized": False}, ensure_ascii=False))
        return 0
    if not (args.approved_plan_sha256 and args.mcp_config and args.project_name and args.output_root):
        parser.error("execute requires approved plan SHA, MCP config, project name and output root")
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    receipt = asyncio.run(execute_assembly_plan(
        plan, approved_plan_sha256=args.approved_plan_sha256,
        asset_manifest=manifest, edit_decisions=edit,
        assets_checkpoint=checkpoint, edit_checkpoint=edit_checkpoint,
        pointer_path=args.pointer,
        config_path=args.mcp_config, project_name=args.project_name,
        output_root=args.output_root,
        semantic_policy=semantic_policy,
    ))
    print(json.dumps({"status": receipt["status"],
                      "project": receipt["project"]["name"],
                      "timeline": receipt["working_timeline"]["name"],
                      "project_export": receipt["project_export"],
                      "openmontage_plan_sha256": receipt["openmontage_plan_sha256"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
