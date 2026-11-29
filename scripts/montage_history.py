"""Read inactive migration history and rebuild plans from current local evidence.

Old Resolve, picture, music and final approvals never become live task receipts.
This is original-decision recovery, not recovery of a graded native timeline.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

from scripts.montage_workspace_migration import migration_status
from scripts.openmontage_project import reference_choice_candidates, validate_documents
from scripts.openmontage_resolve import _canonical_sha256, plan_sha256
from scripts.semantic_acceptance import load_semantic_policy


def read_record(path: Path, archive: Path) -> dict:
    if (path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(archive.resolve())
            or any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(archive))):
        raise ValueError("历史记录缺失或路径指向归档外：" + path.name)
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("历史记录必须是 JSON 对象：" + path.name)
    _canonical_sha256(document)  # Reject non-finite JSON, bind small records only.
    return document


def archive_root(workspace: Path) -> tuple[Path, dict] | None:
    status = migration_status(workspace)
    if status is None:
        return None
    return workspace / status["history_relative_path"], status


def read_project(archive: Path, job_id: str, *, _seen: frozenset[str] = frozenset()) -> tuple[Path, dict, dict]:
    if not isinstance(job_id, str) or not job_id.startswith("openmontage-app-") or "/" in job_id or "\\" in job_id:
        raise ValueError("请选择此归档中的项目")
    if job_id in _seen:
        raise ValueError("历史创作来源形成循环，不能恢复")
    project = archive / "work" / job_id
    plan = read_record(project / "assembly-plan.json", archive)
    if plan.get("format") != "openmontage-resolve-assembly-1" or plan_sha256(plan) != plan.get("plan_sha256"):
        raise ValueError("历史剪辑计划已改变，不能恢复")
    if (not isinstance(plan.get("shots"), list) or not plan["shots"]
            or not isinstance(plan.get("duration_seconds"), (int, float))
            or isinstance(plan["duration_seconds"], bool) or plan["duration_seconds"] <= 0):
        raise ValueError("历史计划缺少有效镜头或时长")
    documents = {}
    for name in ("asset_manifest", "edit_decisions", "brief", "scene_plan"):
        path = project / (name + ".json")
        if path.exists() or path.is_symlink():
            documents[name] = read_record(path, archive)
    # Older style/effect/speed children kept only the identical assembly plan. Follow
    # their recorded parent identity inside this archive, never an external path
    # or another project's merely similar plan. Partial packets still fail.
    receipt_path = project / "resolve-receipt.json"
    if not documents and receipt_path.exists():
        receipt = read_record(receipt_path, archive)
        parent = (receipt.get("revision_parent") or receipt.get("effects_variant")
                  or receipt.get("style_variant") or receipt.get("retime_variant"))
        if parent:
            if receipt.get("openmontage_plan_sha256") != plan["plan_sha256"]:
                raise ValueError("历史子任务与其原计划绑定不一致")
            parent_id = parent.get("job_id") if receipt.get("revision_parent") else parent.get("parent_job_id")
            _, parent_plan, documents = read_project(archive, parent_id, _seen=_seen | {job_id})
            if parent_plan != plan:
                raise ValueError("历史创作父来源与子任务的完整计划不同")
    return project, plan, documents


def project_revision(plan: dict, documents: dict) -> str:
    return _canonical_sha256({"plan": plan, "documents": documents})


def restore_reference_evidence(workspace: Path, archive: Path, source: Path, binding: dict,
                               reference_material: list) -> tuple[dict, dict]:
    """Rebind an already reviewed reference, without changing its observations.

    Original records are validated against the archive before new records are
    written. The result is evidence reuse, never a new vision/human approval.
    """
    from scripts.phase17_contracts import (validate_reference_frame_review,
        build_reference_quality_artifact, build_reference_frame_review)
    from scripts.openmontage_reference import reference_project_context
    from scripts.candidate_geometry_plan import write_json as write_candidate_json

    def archived_path(value: str) -> str:
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("参考证据路径必须是绝对路径")
        if path.is_relative_to(source):
            path = archive / path.relative_to(source)
            if (path.is_symlink() or not path.is_file()
                    or not path.resolve().is_relative_to(archive.resolve())
                    or any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(archive))):
                raise ValueError("归档参考证据缺失或路径指向归档外：" + path.name)
        # External references are not copied by migration; only their existing
        # exact paths are reusable. The validator checks their original bytes.
        return str(path)

    record_paths = {}
    for key in ("mechanical_analysis_path", "reference_frame_review_path"):
        path = Path(binding[key])
        if not path.is_absolute() or not path.is_relative_to(source):
            raise ValueError("参考分析不属于原工作区，需重新选择参考证据")
        record_paths[key] = path
    records = {key: Path(archived_path(str(path))) for key, path in record_paths.items()}
    mechanical = read_record(records["mechanical_analysis_path"], archive)
    review = read_record(records["reference_frame_review_path"], archive)
    if (binding["mechanical_analysis_sha256"] != mechanical["reference_mechanical_analysis_sha256"]
            or binding["reference_frame_review_sha256"] != review["reference_frame_review_sha256"]
            or binding["reference_source_sha256"] != mechanical["reference_file"]["bytes_sha256"]):
        raise ValueError("历史参考证据与原计划绑定不一致")
    if reference_material != [mechanical["reference_file"]["absolute_path"]]:
        raise ValueError("历史参考素材与原审核来源不一致")
    validate_reference_frame_review(review, mechanical, file_resolver=archived_path)

    relocated = deepcopy(mechanical)
    relocated["reference_file"]["absolute_path"] = archived_path(mechanical["reference_file"]["absolute_path"])
    for shot in relocated["detected_shots"]:
        for frame in shot["frames"]:
            frame["absolute_path"] = archived_path(frame["absolute_path"])
    relocated["reference_mechanical_analysis_sha256"] = _canonical_sha256({
        key: value for key, value in relocated.items() if key != "reference_mechanical_analysis_sha256"})
    quality = review["quality_artifact"]
    sidecar = json.loads(Path(archived_path(quality["sidecar_path"])).read_text(encoding="utf-8"))
    sidecar["mechanical_analysis_sha256"] = relocated["reference_mechanical_analysis_sha256"]
    output = workspace / "work" / ("history-reference-evidence-" + uuid.uuid4().hex)
    output.mkdir(parents=True)
    mechanical_path = output / "reference_mechanical_analysis.json"
    sidecar_path = output / "reference_quality_sidecar.json"
    review_path = output / "reference_frame_review.json"
    write_candidate_json(mechanical_path, relocated)
    write_candidate_json(sidecar_path, sidecar)
    relocated_quality = build_reference_quality_artifact(relocated, reviewed_shots=review["shots"], sidecar_path=str(sidecar_path))
    relocated_review = build_reference_frame_review(relocated, interpretations=review["shots"],
        quality_artifact=relocated_quality, reviewer=review["reviewer"])
    validate_reference_frame_review(relocated_review, relocated)
    write_candidate_json(review_path, relocated_review)
    provenance = {"format": "montage-history-reference-recovery-1", "status": "relocated_existing_evidence",
        "original_binding": deepcopy(binding), "mechanical_analysis_path": str(mechanical_path),
        "reference_frame_review_path": str(review_path), "new_visual_review": False,
        "approvals_transferred": False, "reviewed_shots_sha256": _canonical_sha256(review["shots"])}
    write_candidate_json(output / "reference-recovery.json", provenance)
    context = reference_project_context(relocated, relocated_review, mechanical_path=str(mechanical_path),
        review_path=str(review_path), mode=binding["mode"], profile=binding["profile"],
        duration=binding["target_duration_seconds"], idea=binding.get("idea"))
    return context, provenance


def list_history(workspace: Path) -> dict:
    current = archive_root(workspace)
    if current is None:
        return {"status": "not_migrated", "history_path": None, "source_workspace": None, "projects": []}
    archive, status = current
    projects = []
    for project in sorted((archive / "work").glob("openmontage-app-*")):
        if not project.is_dir() or project.is_symlink():
            continue
        row = {"job_id": project.name, "title": project.name, "route": "unknown", "shot_count": 0,
            "duration_seconds": 0, "revision": None, "can_prepare": False, "blocker": None,
            "historical_final_approved": False, "pending_components": [],
            "can_prepare_native": False, "native_blocker": "此历史记录没有最终原生快照，只能恢复基础计划"}
        try:
            _, plan, documents = read_project(archive, project.name)
            row.update(title=documents.get("brief", {}).get("title") or project.name,
                route="reference" if plan.get("reference_style_binding") else "idea",
                shot_count=len(plan["shots"]), duration_seconds=plan["duration_seconds"],
                revision=project_revision(plan, documents))
            missing = {"asset_manifest", "edit_decisions"} - documents.keys()
            if missing:
                row["blocker"] = "缺少原创作文件：" + ", ".join(sorted(missing))
            elif plan.get("reference_style_binding") and not {"brief", "scene_plan"} <= documents.keys():
                row["blocker"] = "缺少参考复刻的 brief 或 scene_plan；不能丢弃参考后当作想法剪辑恢复"
            elif ("brief" in documents) != ("scene_plan" in documents):
                row["blocker"] = "原创作文件不完整：brief 与 scene_plan 必须同时存在"
            else:
                row["can_prepare"] = True
            receipt_path = project / "resolve-receipt.json"
            if receipt_path.exists():
                receipt = read_record(receipt_path, archive)
                row["pending_components"].append("native_project")
                if receipt.get("effects_variant"):
                    row["pending_components"].append("effects")
                if receipt.get("style_variant"):
                    row["pending_components"].append("style")
                if receipt.get("retime_variant"):
                    row["pending_components"].append("retime")
            if any((project / name).exists() for name in ("music-current.json", "music-import-current.json")):
                row["pending_components"].append("music")
            final_review = project / "final-review-current.json"
            if final_review.exists():
                reviewed = read_record(final_review, archive)
                row["historical_final_approved"] = reviewed.get("final_film") is True and reviewed.get("status") == "completed"
            final_path = project / "final-current.json"
            if row["can_prepare"] and final_path.exists():
                try:
                    final = read_record(final_path, archive)
                    if final.get("native_checkpoint_path"):
                        from scripts.openmontage_native_history import archived_checkpoint
                        checkpoint, _ = archived_checkpoint(archive, Path(status["source_workspace"]), project, plan,
                            codec_workspace=workspace)
                        row.update(can_prepare_native=True, native_blocker=None)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    row["native_blocker"] = str(error)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row.update(can_prepare=False, blocker=str(exc), revision=None)
        projects.append(row)
    return {"status": "archived", "history_path": str(archive), "source_workspace": status["source_workspace"],
            "projects": projects}


def recovery_packet(workspace: Path, job_id: str, revision: str) -> tuple[tuple, dict | None, dict | None, dict]:
    current = archive_root(workspace)
    if current is None:
        raise ValueError("当前工作区没有迁移历史")
    archive, status = current
    project, plan, original = read_project(archive, job_id)
    if project_revision(plan, original) != revision:
        raise ValueError("历史项目在确认后改变，请重新读取")
    if not {"asset_manifest", "edit_decisions"} <= original.keys():
        raise ValueError("缺少原创作文件，无法重建；归档未修改")
    if ("brief" in original) != ("scene_plan" in original):
        raise ValueError("原创作文件不完整：brief 与 scene_plan 必须同时存在")
    if plan.get("reference_style_binding") != original.get("brief", {}).get("metadata", {}).get("mac_reference"):
        raise ValueError("历史参考绑定与原计划不一致；不能替换或丢弃参考")
    policy = load_semantic_policy(workspace)
    if policy is None:
        raise ValueError("请先为新工作区配置沿用已有语义的既定策略；不复用旧审批")
    manifest, edit = original["asset_manifest"], original["edit_decisions"]
    if _canonical_sha256(edit) != plan["edit_decisions_sha256"]:
        raise ValueError("历史 edit_decisions 与计划不一致")
    assets = {asset["id"]: asset for asset in manifest["assets"]}
    cuts = edit["cuts"]
    if len(cuts) != len(plan["shots"]):
        raise ValueError("历史镜头数量与计划不一致")
    identities = []
    for cut, shot in zip(cuts, plan["shots"]):
        asset = assets[cut["source"]]
        if (cut["source"] != shot["asset_id"] or asset["retrieval_candidate_id"] != shot["candidate_id"]
                or cut["in_seconds"] != shot["source_in_seconds"] or cut["out_seconds"] != shot["source_out_seconds"]
                or asset["source_sha256"] != shot["source_sha256"]):
            raise ValueError("历史镜头选择或源范围与计划不一致")
        identities.append({"candidate_id": shot["candidate_id"]})
    # Keep unused video choices as well as used cuts in the original packet.
    identities.extend({"candidate_id": asset["retrieval_candidate_id"]} for asset in manifest["assets"]
                      if asset.get("type") == "video" and asset.get("source_tool") == "personal_footage_search")
    pointer = read_record(workspace / "semantic_databases/native-video-retrieval-v2-active.json", workspace)
    current_assets = reference_choice_candidates(workspace, {"database_sha256": pointer["database_sha256"], "choices": identities})
    rebuilt = []
    for old in manifest["assets"]:
        if old.get("type") != "video" or old.get("source_tool") != "personal_footage_search":
            rebuilt.append(deepcopy(old))  # Deferred assets are not imported or approved.
            continue
        candidate = current_assets.get(old["retrieval_candidate_id"])
        if candidate is None or candidate["source_sha256"] != old["source_sha256"]:
            raise ValueError("原素材段不在当前索引中或版本已变：" + old["id"])
        rebuilt.append({**deepcopy(old), **deepcopy(candidate), "id": old["id"], "scene_id": old["scene_id"]})
    manifest = {**deepcopy(manifest), "assets": rebuilt}
    documents = None
    binding = None
    reference_recovery = None
    if {"brief", "scene_plan"} <= original.keys():
        documents = {**deepcopy(original), "asset_manifest": manifest, "edit_decisions": deepcopy(edit)}
        old_binding = documents["brief"].get("metadata", {}).get("mac_reference")
        if old_binding:
            from scripts.openmontage_reference import validate_reference_project
            context, reference_recovery = restore_reference_evidence(workspace, archive,
                Path(status["source_workspace"]), old_binding, documents["brief"].get("reference_material"))
            documents["brief"]["metadata"]["mac_reference"] = context["reference_binding"]
            documents["brief"]["reference_material"] = context["brief_template"]["reference_material"]
            validate_reference_project(documents, context)
            binding = context["reference_binding"]
        elif plan.get("reference_style_binding"):
            raise ValueError("历史参考绑定缺失；不会恢复为无参考任务")
        validate_documents(workspace, documents)
    elif plan.get("reference_style_binding"):
        raise ValueError("参考复刻缺少原 brief 或 scene_plan")
    project_id = "mac-history-recovery-" + uuid.uuid4().hex
    checkpoints = [{"version": "1.0", "project_id": project_id, "pipeline_type": "documentary-montage",
        "stage": stage, "status": "awaiting_human", "human_approved": False,
        "timestamp": datetime.now(timezone.utc).isoformat(), "artifacts": {name: value}}
        for stage, name, value in (("assets", "asset_manifest", manifest), ("edit", "edit_decisions", edit))]
    provenance = {"format": "montage-history-plan-recovery-1", "history_path": str(archive), "job_id": job_id,
        "revision": revision, "original_plan_sha256": plan["plan_sha256"], "approvals_transferred": False,
        "status": "fresh_plan_only", "native_state_restored": False,
        "pending_components": ["native_project", "picture_review", "style_effects_music_if_present", "final_export_review"]}
    if reference_recovery is not None:
        provenance["reference_evidence_recovery"] = reference_recovery
    return (manifest, deepcopy(edit), *checkpoints), documents, binding, provenance
