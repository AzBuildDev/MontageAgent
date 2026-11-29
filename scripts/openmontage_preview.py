"""Job-bound preview adapter; Resolve renders and OpenMontage inspects output.

No source hashing, transcoding, inferred picture approval, or generic shell tool.
Frame extraction is a review aid, not automatic semantic/geometry acceptance.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from scripts.candidate_geometry_plan import write_json
from scripts.direct_v2_resolve import _server_from_config, _tool_json, verify_assembly_frames
from scripts.openmontage_project import engine_root
from scripts.openmontage_resolve import plan_sha256


def load_job(workspace: Path, plan_path: str, approved_sha: str) -> tuple[Path, dict, dict]:
    path = Path(plan_path)
    if (not path.is_absolute() or path.name != "assembly-plan.json" or path.is_symlink()
            or path.parent.is_symlink() or not path.parent.name.startswith("openmontage-app-")
            or path.parent.resolve().parent != (workspace / "work").resolve()):
        raise ValueError("preview requires a generated OpenMontage job")
    continuation_marked=any(os.path.lexists(path.parent/name) for name in (
        'capture-continuation-pending.json','inherited-recovery-environment.json','capture-continuation-publication.json'))
    if continuation_marked and not os.path.lexists(path.parent/'capture-continuation-publication.json'):
        raise ValueError('capture continuation publication is incomplete')
    plan = json.loads(path.read_text(encoding="utf-8"))
    if (plan.get("format") != "openmontage-resolve-assembly-1"
            or plan.get("plan_sha256") != approved_sha or plan_sha256(plan) != approved_sha):
        raise ValueError("OpenMontage preview plan changed")
    receipt_path = path.parent / "resolve-receipt.json"
    if receipt_path.is_symlink():
        raise ValueError("Resolve receipt must remain in the job")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if (receipt.get("openmontage_plan_sha256") != approved_sha
            or receipt.get("status") != "assembled_pending_audio_render"
            or receipt.get("shots") != plan["shots"]
            or receipt["source_timeline"]["id"] == receipt["working_timeline"]["id"]):
        raise ValueError("preview requires the exact assembled working duplicate")
    if plan.get("source_index_kind") == "local_verified":
        from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
        if (plan.get("source_clock_validation") != SOURCE_CLOCK_POLICY
                or receipt.get("source_clock_validation", {}).get("policy") != SOURCE_CLOCK_POLICY):
            raise ValueError("local preview requires its declared native source clock proof")
    if receipt.get("effects_variant"):
        operation = path.parent / "effects-job-operation.json"
        if operation.is_symlink():
            raise ValueError("effect job operation must remain in the child")
        value = json.loads(operation.read_text(encoding="utf-8"))
        if (value["status"] != "effects_variant_pending_review" or value["canonical_job_created"] is not True
                or value["effects_job_id"] != path.parent.name or value["plan_sha256"] != approved_sha
                or value["receipt_path"] != receipt["effects_variant"]["operation_receipt_path"]):
            raise ValueError("effect task publication did not complete")
    if receipt.get('retime_variant'):
        variant = receipt['retime_variant']
        operation = path.parent / 'retime-job-operation.json'
        if operation.is_symlink() or Path(variant['workspace_root']).resolve() != workspace.resolve():
            raise ValueError('speed task must remain in its published workspace')
        value = json.loads(operation.read_text(encoding="utf-8"))
        if (value['status'] != 'retime_variant_pending_review' or value['canonical_job_created'] is not True
                or value['retime_job_id'] != path.parent.name or value['plan_sha256'] != approved_sha
                or value['receipt_path'] != variant['operation_receipt_path']
                or value['retime_variant'] != variant):
            raise ValueError('speed task publication did not complete')
    recovery_marked = any(os.path.lexists(path.parent / name) for name in
                          ('recovery-publication.json','source-color-recovery.json','recovery-publication-pending.json'))
    if recovery_marked and (not isinstance(receipt.get('source_color_variant'),dict)
            or receipt['source_color_variant'].get('publication_kind') != 'checkpoint_recovery'):
        raise ValueError('recovery publication cannot be downgraded to an ordinary task')
    from scripts.openmontage_creative_publication import KIND, PENDING, SEAL
    creative_marked = any(os.path.lexists(path.parent / name) for name in (PENDING, SEAL))
    if creative_marked and (not isinstance(receipt.get('source_color_variant'),dict)
            or receipt['source_color_variant'].get('publication_kind') != KIND):
        raise ValueError('creative publication cannot be downgraded to an ordinary task')
    if receipt.get('source_color_variant'):
        variant = receipt['source_color_variant']
        if not isinstance(variant, dict):
            raise ValueError('technical color variant is malformed')
        if 'publication_kind' in variant:
            if variant['publication_kind'] == KIND:
                from scripts.openmontage_creative_publication import validate_creative_job
                validate_creative_job(workspace, path.parent, plan, approved_sha, receipt)
            elif variant['publication_kind'] == 'checkpoint_recovery':
                from scripts.resolve_color_recovery_publication import validate_checkpoint_recovery
                validate_checkpoint_recovery(workspace, path.parent, plan, approved_sha, receipt)
            else:
                raise ValueError('unknown technical color publication kind')
        else:
            from scripts.source_color_receipts import read_object_with_sha
            operation_path = path.parent / 'source-color-operation.json'
            operation, _ = read_object_with_sha(operation_path)
            if (receipt['source_color_variant'].get('operation_receipt_path') != str(operation_path)
                    or operation.get('format') != 'openmontage-source-color-execution-1'
                    or operation.get('receipt_path') != str(operation_path)
                    or operation.get('status') != 'source_color_applied_pending_picture_review'
                    or operation.get('canonical_job_created') is not True
                    or operation.get('grade_applied') is not True
                    or operation.get('visual_verified') is not False
                    or operation.get('parent_job_id') != receipt['source_color_variant'].get('parent_job_id')
                    or operation.get('working_timeline') != receipt['working_timeline']
                    or operation.get('child_plan_path') != str(path)
                    or operation.get('plan_sha256') != approved_sha):
                raise ValueError('technical color child publication did not complete')
            variant = receipt["source_color_variant"]
            if "color_policy" in variant or "color_policy" in operation:
                from scripts.openmontage_natural_color import MIXED_POLICY, validate_mixed_child
                if operation.get("color_policy") == MIXED_POLICY:
                    validate_mixed_child(operation, variant, receipt["timeline_items"], path.parent)
                else:
                    from scripts.openmontage_natural_color import POLICY, CARD, digest
                    if (variant.get("color_policy") != POLICY or operation.get("color_policy") != POLICY
                            or variant.get("style_card_sha256") != digest(CARD)
                            or operation.get("style_card_sha256") != digest(CARD)
                            or operation.get("style_card") != CARD
                            or variant.get("source_conversion_applied") is not False
                            or operation.get("source_conversion_applied") is not False
                            or len(operation.get("applied", [])) != len(plan["shots"])
                            or any(row.get("proof", {}).get("color_policy") != POLICY
                                   or row.get("proof", {}).get("native_readback_verified") is not True
                                   for row in operation["applied"])):
                        raise ValueError("natural SDR child policy or native readback changed")
    if continuation_marked:
        from scripts.resolve_capture_continuation import validate_capture_continuation
        validate_capture_continuation(workspace,path,approved_sha)
    return path.parent.resolve(), plan, receipt


def checked_picture(job: Path, receipt: dict, *, _color_lease=None) -> dict | None:
    """Existing frame-grounded repair receipt; never infer one from file presence."""
    if receipt.get("style_variant"):
        from scripts.openmontage_style import rejected_style
        if rejected_style(job, receipt["openmontage_plan_sha256"]) is not None:
            return None
    variant = receipt.get('source_color_variant')
    if isinstance(variant,dict) and variant.get('publication_kind')=='creative_finishing':
        from scripts.openmontage_creative_publication import REVIEW
        from scripts.resolve_color_lineage import bind_color_lineage
        from scripts.resolve_color_child_binding import _Files
        files = _Files()
        plan=files.obj(job/'assembly-plan.json',job)
        bound=bind_color_lineage(job.parent.parent,job,plan,receipt['openmontage_plan_sha256'],receipt,_lease=_color_lease)
        return files.obj(job/REVIEW,job,bound['anchors'][str(job/REVIEW)])
    raw = receipt.get("picture_check_receipt")
    current = job / "picture-check-current.json"
    if current.is_file():
        if current.is_symlink():
            raise ValueError("picture review pointer must remain in the job")
        pointer = json.loads(current.read_text(encoding="utf-8"))
        if pointer["plan_sha256"] != receipt["openmontage_plan_sha256"]:
            raise ValueError("picture review belongs to another plan")
        raw = pointer["receipt_path"]
    if not raw:
        return None
    path = Path(raw)
    if path.is_symlink() or path.parent.resolve() != job or not path.is_file():
        raise ValueError("picture check receipt must remain in this job")
    checked = json.loads(path.read_text(encoding="utf-8"))
    from scripts.resolve_task_backend import _has_backend_marker
    if _has_backend_marker(job / 'assembly-plan.json') or 'official_review' in checked:
        variant = receipt.get('source_color_variant')
        if 'source_color_variant' in receipt:
            # A verified new capture invalidates the old approval. Keep the old
            # receipt as evidence, but never block review of the new frames.
            proof=checked.get('official_review')
            if (isinstance(proof,dict) and proof.get('format')=='montage-recovered-picture-review-1'
                    and set(proof)=={'format','journal_directory','capture_receipt_sha256'}
                    and isinstance(proof.get('capture_receipt_sha256'),str)
                    and re.fullmatch(r'[0-9a-f]{64}',proof['capture_receipt_sha256'])):
                from scripts.resolve_color_review_binding import bind_color_capture_for_review
                options={} if _color_lease is None else {'_lease':_color_lease}
                current=bind_color_capture_for_review(job.parent.parent,job/'assembly-plan.json',
                    receipt['openmontage_plan_sha256'],**options)
                path_now=current['capture_proof']['receipt_path']
                if proof['capture_receipt_sha256']!=current['anchors'][path_now]:
                    return None
            from scripts.resolve_recovered_timeline_backend import validate_published_recovered_review
            options={} if _color_lease is None else {'_lease':_color_lease}
            validate_published_recovered_review(job.parent.parent, str(job / 'assembly-plan.json'),
                                               receipt['openmontage_plan_sha256'], path, checked, **options)
        else:
            from scripts.resolve_picture_backend import validate_published_review
            validate_published_review(job, receipt['openmontage_plan_sha256'], path, checked)
    if receipt.get('source_color_variant') and checked.get('source_color_review') not in {'explicit_frame_observations', 'explicitly_adopted_ai_observations'}:
        raise ValueError('technical color requires a new explicit color review')
    if receipt.get("effects_variant"):
        from scripts.openmontage_effects import checked_effect_frames
        checked_effect_frames(job, receipt, checked)
    if receipt.get('retime_variant'):
        from scripts.openmontage_retime_job import checked_retime_frames
        checked_retime_frames(job, receipt, checked)
    expected_ids = [item["id"] for item in receipt["timeline_items"]]
    candidates = checked.get("candidates", [])
    if (checked.get("success") is not True or checked.get("status") != "repaired_frames_verified"
            or checked.get("timeline_id") != receipt["working_timeline"]["id"]
            or checked.get("candidate_count") != len(expected_ids)
            or [row.get("timeline_item_id") for row in candidates] != expected_ids):
        raise ValueError("picture check does not cover this working duplicate")
    for row in candidates:
        repair = row.get("picture_repair", {})
        if (repair.get("verification_status") != "verified"
                or repair.get("status") not in {"checked_no_change", "repaired"}
                or repair.get("timeline_item_id") != row["timeline_item_id"]
                or repair.get("duplicate_timeline_id") != checked["timeline_id"]
                or len(row.get("frames", [])) != 3):
            raise ValueError("picture repair verification is incomplete")
        for frame in row["frames"]:
            image = Path(frame["absolute_path"])
            if image.is_symlink() or not image.resolve().is_relative_to(job) or not image.is_file():
                raise ValueError("checked picture frame is missing or outside the job")
    return checked


def _capture_object(path,binding):
    if binding is None:return json.loads(path.read_text(encoding='utf-8'))
    from scripts.resolve_internal_instance import _owned_bytes
    from scripts.resolve_official_mcp import decode_json
    import hashlib
    raw,_=_owned_bytes(path)
    if binding['anchors'].get(str(path))!=hashlib.sha256(raw).hexdigest():
        raise ValueError('color capture changed after evidence binding')
    return decode_json(raw)


def load_picture_capture(job: Path, approved_sha: str, *, _color_lease=None) -> tuple[dict, dict]:
    """Read the current successful capture without fabricating review flags."""
    from scripts.openmontage_style import rejected_style
    if rejected_style(job, approved_sha) is not None:
        raise ValueError("rejected style cannot become a picture approval; prepare a new variant")
    receipt = json.loads((job / 'resolve-receipt.json').read_text(encoding='utf-8'))
    binding=None
    if 'source_color_variant' in receipt:
        from scripts.resolve_color_review_binding import bind_color_capture_for_review
        options={} if _color_lease is None else {'_lease':_color_lease}
        binding=bind_color_capture_for_review(job.parent.parent,job/'assembly-plan.json',approved_sha,**options)
    current = _capture_object(job/'preview-current.json',binding)
    if current["job_id"] != job.name or current["plan_sha256"] != approved_sha:
        raise ValueError("picture capture belongs to another job or plan")
    path = Path(current["frame_capture_receipt"])
    if (path.is_symlink() or path.parent.is_symlink() or path.name != "operation.json"
            or path.parent.parent.resolve() != job or not path.parent.name.startswith("preview-")):
        raise ValueError("picture capture must remain in this job")
    capture = _capture_object(path,binding)
    if (capture["operation"] != "frames" or capture["status"] != "frames_ready_for_review"
            or capture["job_id"] != job.name or capture["plan_sha256"] != approved_sha
            or capture["frames"] != current["frames"]):
        raise ValueError("review must cover the current successful frame capture")
    for frame in capture["frames"]:
        image = Path(frame["path"])
        if image.is_symlink() or not image.resolve().is_relative_to(path.parent) or not image.is_file():
            raise ValueError("reviewed capture frame is missing or outside its operation")
    if _color_lease is not None:
        from scripts.resolve_color_lineage import validate_color_read_lease
        validate_color_read_lease(_color_lease,job.parent.parent,job.name,approved_sha)
    return capture, current


def load_picture_review(job: Path, approved_sha: str, reviews: list[dict], *, _color_lease=None) -> tuple[dict, dict]:
    """Require an explicit observation for every frame of the current capture."""
    options={} if _color_lease is None else {'_color_lease':_color_lease}
    capture, current = load_picture_capture(job, approved_sha, **options)
    path = Path(current["frame_capture_receipt"])
    frames = capture["frames"]
    if not isinstance(reviews, list) or len(reviews) != len(frames):
        raise ValueError("picture review must cover every supplied frame")
    color_receipt = json.loads((job / "resolve-receipt.json").read_text(encoding="utf-8"))
    styled = bool(color_receipt.get("style_variant") or color_receipt.get('source_color_variant'))
    flags = ("orientation_correct", "mirror_checked", "framing_acceptable") + (("color_acceptable",) if styled else ())
    for review, frame in zip(reviews, frames):
        if (set(review) != {"path", "observation", *flags}
                or review["path"] != frame["path"]
                or any(review[key] is not True for key in flags)
                or not isinstance(review["observation"], str) or not review["observation"].strip()
                or len(review["observation"]) > 2000):
            raise ValueError("each frame needs an explicit geometry observation; repair defects before confirming")
        image = Path(frame["path"])
        if image.is_symlink() or not image.resolve().is_relative_to(path.parent) or not image.is_file():
            raise ValueError("reviewed capture frame is missing or outside its operation")
    return capture, current


def _picture_review_inputs(workspace: Path, plan_path: str, approved_sha: str,
                           reviews: list[dict], ai_report_path: str | None, *, _color_lease=None):
    job, _, receipt = load_job(workspace, plan_path, approved_sha)
    options={} if _color_lease is None else {'_color_lease':_color_lease}
    if ai_report_path is not None:
        from scripts.openmontage_picture_ai import accepted_ai_reviews
        if reviews != accepted_ai_reviews(workspace, plan_path, approved_sha, ai_report_path, **options):
            raise ValueError("AI observations differ from the current model report")
    capture, _ = load_picture_review(job, approved_sha, reviews, **options)
    return job, receipt, capture


async def _commit_picture_review_with_inputs(call, workspace: Path, plan_path: str,
        approved_sha: str, reviews: list[dict], inputs, ai_report_path: str | None,
        *, before_publish=None, _color_lease=None) -> dict:
    from scripts.resolve_task_backend import _has_backend_marker
    if _has_backend_marker(plan_path) and before_publish is None:
        raise ValueError('official picture review requires its publication guard')
    job, receipt, capture = inputs
    options={} if _color_lease is None else {'_color_lease':_color_lease}
    if _has_backend_marker(plan_path) and 'source_color_variant' in receipt and _color_lease is None:
        raise ValueError('official color review requires its exact producer guard')
    timeline, candidates, geometry = await inspect_live(call, receipt)
    if (timeline != capture["review_timeline"] or not same_picture_candidates(candidates, capture["review_candidates"])
            or geometry != capture["review_geometry"]):
        raise ValueError("picture changed after capture; extract and review fresh frames")
    if candidates != capture["review_candidates"]:
        require_exact_capture_clock(capture)
    # Recheck the current capture after the live read; no mutations or source hashes.
    fresh, _ = load_picture_review(job, approved_sha, reviews, **options)
    if fresh != capture:
        raise ValueError("picture capture changed during confirmation")
    if ai_report_path is not None:
        from scripts.openmontage_picture_ai import accepted_ai_reviews
        if reviews != accepted_ai_reviews(workspace, plan_path, approved_sha, ai_report_path, **options):
            raise ValueError("AI report changed during confirmation")
    method = "explicitly_adopted_ai_observations" if ai_report_path else "explicit_frame_observations"
    checked = {"success": True, "status": "repaired_frames_verified", "review_method": method,
        "plan_sha256": approved_sha, "timeline_id": timeline["id"], "candidate_count": len(candidates),
        "candidates": []}
    if ai_report_path is not None:
        from scripts.production_model import job_binding, model_id
        checked.update(ai_report_path=ai_report_path, model_id=model_id(job_binding(job)), human_frames_viewed=False)
    for index, (candidate, live) in enumerate(zip(candidates, geometry), 1):
        frames = [frame for frame in capture["frames"] if frame["cut_index"] == index
                  and frame.get("frame_kind") not in {"native_effect", "native_retime"}]
        if len(frames) != 3:
            raise ValueError("each cut requires its first, middle and last frame")
        checked["candidates"].append({"timeline_item_id": candidate["timeline_item_id"],
            "frames": [{"absolute_path": frame["path"], "record_frame": frame["record_frame"]} for frame in frames],
            "frame_observations": [review for review in reviews if review["path"] in {f["path"] for f in frames}],
            "picture_repair": {"verification_status": "verified", "status": "checked_no_change",
                "timeline_item_id": candidate["timeline_item_id"], "duplicate_timeline_id": timeline["id"],
                "transform_after": live["transform"], "crop_after": live["crop"]}})
    path = job / ("picture-check-" + uuid.uuid4().hex + ".json")
    if receipt.get("style_variant"):
        checked["style_color_review"] = method
    if receipt.get('source_color_variant'):
        checked['source_color_review'] = method
    if receipt.get("effects_variant"):
        effect_frames = [frame for frame in capture["frames"] if frame.get("frame_kind") == "native_effect"]
        checked["effects_review"] = {"status": method, "frames": effect_frames,
            "observations": [review for review in reviews if review["path"] in {frame["path"] for frame in effect_frames}]}
        from scripts.openmontage_effects import checked_effect_frames
        checked_effect_frames(job, receipt, checked)
    if receipt.get('retime_variant'):
        speed_frames = [frame for frame in capture['frames'] if frame.get('retime_sample')]
        checked['retime_review'] = {'status': method, 'frames': speed_frames,
            'observations': [review for review in reviews if review['path'] in {f['path'] for f in speed_frames}]}
        from scripts.openmontage_retime_job import checked_retime_frames
        checked_retime_frames(job, receipt, checked)
    if before_publish is not None:
        checked['official_review'] = await before_publish(path, checked)
    write_json(path, checked)
    write_json(job / "picture-check-current.json", {"plan_sha256": approved_sha, "receipt_path": str(path)})
    return {"status": "picture_checked", "receipt_path": str(path), "final_film": False}


async def commit_picture_review_with_call(call, workspace: Path, plan_path: str,
        approved_sha: str, reviews: list[dict], *, ai_report_path: str | None = None,
        before_publish=None) -> dict:
    from scripts.resolve_color_lineage import color_guard_read_lease
    lease=color_guard_read_lease(before_publish,'prepare_recovered_picture_review')
    inputs = _picture_review_inputs(workspace, plan_path, approved_sha, reviews, ai_report_path, _color_lease=lease)
    return await _commit_picture_review_with_inputs(
        call, workspace, plan_path, approved_sha, reviews, inputs, ai_report_path,
        before_publish=before_publish, _color_lease=lease)


async def commit_picture_review(workspace: Path, plan_path: str, approved_sha: str, reviews: list[dict],
                                *, ai_report_path: str | None = None) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, "commit_picture_review", {
        "plan_path": plan_path, "plan_sha256": approved_sha, "reviews": reviews,
        "ai_report_path": ai_report_path})
    if internal is not None:
        return internal
    inputs = _picture_review_inputs(workspace, plan_path, approved_sha, reviews, ai_report_path)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await _commit_picture_review_with_inputs(
                call, workspace, plan_path, approved_sha, reviews, inputs, ai_report_path)


def probe_preview(workspace: Path, output: Path) -> dict:
    """Reuse the separately installed upstream post-render inspector, unchanged."""
    root = engine_root(workspace)
    if root is None:
        raise ValueError("OpenMontage engine is required to inspect the preview")
    # This inspector uses stdlib/ffmpeg only. Reuse the App Bridge interpreter;
    # starting the external checkout's separate venv can stall in getpath before
    # any upstream code runs (observed with Python 3.14 under the App).
    from scripts.resolve_internal_transport import business_inspector_python
    python = business_inspector_python()
    script = ("import json,sys; sys.path.insert(0,sys.argv[1]); "
              "from pathlib import Path; from tools.video.video_compose import VideoCompose; "
              "print(json.dumps(VideoCompose()._run_final_review(Path(sys.argv[2]))))")
    # The separate inspector also owns subprocess text decoding internally.
    # Its UTF-8 mode does not change the embedded Resolve interpreter's locale.
    result = subprocess.run([str(python), "-X", "utf8", "-c", script, str(root), str(output)],
                            cwd=workspace, capture_output=True, text=True, encoding="utf-8", timeout=150,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    if result.returncode:
        raise ValueError(f"OpenMontage preview inspection failed (exit {result.returncode}): {result.stderr.strip()}")
    return json.loads(result.stdout)


def preview_state(job: Path, receipt: dict, approved_sha: str, *, _color_lease=None) -> dict:
    options={} if _color_lease is None else {'_color_lease':_color_lease}
    checked = checked_picture(job, receipt, **options)
    state = {"picture_check_status": "verified_existing" if checked else "pending",
             "picture_check_method": checked.get("review_method") if checked else None,
             "picture_check_ai_report_path": checked.get("ai_report_path") if checked else None,
             "picture_preview": None, "preview_status": None, "picture_frames": [], "frame_capture_receipt": None}
    path = job / "preview-current.json"
    if path.is_file() and not path.is_symlink():
        value = json.loads(path.read_text(encoding="utf-8"))
        if value["job_id"] != job.name or value["plan_sha256"] != approved_sha:
            raise ValueError("preview readback belongs to another job or plan")
        variant = receipt.get('source_color_variant')
        if 'source_color_variant' in receipt:
            try:
                _,value=load_picture_capture(job,approved_sha,**options)
            except (ValueError, OSError, KeyError, TypeError):
                state.update(preview_status='capture_requires_inspection',picture_check_status='pending',
                    picture_check_method=None,picture_check_ai_report_path=None)
                return state
        state["preview_status"] = value["status"]
        state["picture_frames"] = value["frames"]
        state["frame_capture_receipt"] = value.get("frame_capture_receipt")
        if checked is not None and value.get("review_geometry") is not None:
            reviewed_geometry = [{"transform": row["picture_repair"]["transform_after"],
                                  "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]
            if reviewed_geometry != value["review_geometry"]:
                state["picture_check_status"] = "pending"
        preview = value.get("picture_preview") or receipt.get("picture_preview")
    else:
        preview = receipt.get("picture_preview")
    if preview:
        output = Path(preview)
        if output.is_symlink() or not output.resolve().is_relative_to(job) or not output.is_file():
            raise ValueError("preview readback does not name an existing job output")
        state["picture_preview"] = str(output)
    for frame in state["picture_frames"]:
        image = Path(frame["path"])
        if image.is_symlink() or not image.resolve().is_relative_to(job) or not image.is_file():
            raise ValueError("preview review frame is unavailable")
    return state


async def open_working_copy(call, receipt: dict) -> dict:
    """Explicit navigation only. Caller confirms saving before a project switch.

    No folder/database switch, guessed import, duplicate or editorial operation.
    Opening verifies identity, not layout, media availability or picture quality.
    """
    target = receipt["project"]
    working = receipt["working_timeline"]
    if not all(isinstance(row.get(key), str) and row[key] for row in (target, working)
               for key in ("id", "name")) or working["id"] == receipt["source_timeline"]["id"]:
        raise ValueError("任务没有完整的已有项目与工作副本身份")
    await call("resolve_control", "launch")
    snapshot = await call("project_manager", "probe_project_lifecycle")
    current = (await call("project_manager", "get_current")
               if snapshot["current_project"] is not None else None)
    if current is not None and (await call("render", "is_rendering"))["rendering"]:
        raise ValueError("Resolve 正在渲染；结束后再打开工作副本")
    switched = current is None or current["id"] != target["id"]
    saved = False
    if switched:
        if current is not None and current["name"] == target["name"]:
            raise ValueError("同名 Resolve 项目的身份不同；未切换或重建")
        if snapshot["projects"].count(target["name"]) != 1:
            raise ValueError("当前项目文件夹未找到唯一的已有项目：" + target["name"]
                             + "；请定位原本地项目库和文件夹，不会自动导入或重建")
        if current is not None:
            # Saving an unnamed/transient project opens a native modal dialog.
            # Require saved-folder evidence rather than guessing localized names.
            if snapshot["projects"].count(current["name"]) != 1:
                raise ValueError("当前项目文件夹未确认当前项目已保存；请先在 Resolve 手动保存当前未命名或未确认保存的项目，再回来打开工作副本；未保存或切换项目")
            if (await call("project_manager", "save")).get("success") is not True:
                raise ValueError("当前 Resolve 项目保存失败；未切换项目")
            saved = True
            if await call("project_manager", "get_current") != current:
                raise ValueError("保存期间当前 Resolve 项目已改变；未继续切换")
        if (await call("project_manager", "load", {"name": target["name"]})).get("success") is not True:
            raise ValueError("已有 Resolve 项目打开失败；不会自动重试：" + target["name"])
    project = await call("project_manager", "get_current")
    if project != target:
        raise ValueError("打开后的 Resolve 项目身份或名称不匹配；停止操作，请检查当前项目")
    rows = (await call("timeline", "list"))["timelines"]
    matches = [row for row in rows if row["id"] == working["id"] and row["name"] == working["name"]]
    if len(matches) != 1:
        raise ValueError("已有工作副本未找到或身份不唯一；不会选择原时间线或创建副本")
    row = matches[0]
    if (await call("timeline", "set_current", {"index": row["index"]})).get("success") is not True:
        raise ValueError("工作副本选择失败；不会自动重试")
    timeline = await call("timeline", "get_current")
    if (timeline.get("id"), timeline.get("name")) != (working["id"], working["name"]):
        raise ValueError("Resolve 实际当前时间线不是此任务的工作副本")
    if await call("project_manager", "get_current") != target:
        raise ValueError("选择工作副本期间 Resolve 项目已改变")
    return {"status": "opened_existing_working_copy", "project": project,
            "working_timeline": {"id": timeline["id"], "name": timeline["name"]},
            "project_switched": switched, "previous_project_saved": saved}


async def run_open_working_copy(workspace: Path, plan_path: str, approved_sha: str) -> dict:
    from scripts.resolve_task_backend import require_legacy, _has_backend_marker, task_backend, OFFICIAL
    if _has_backend_marker(plan_path) and task_backend(workspace, plan_path, approved_sha)['backend'] == OFFICIAL:
        # This internal route remains excluded from the public command whitelist
        # until the official navigation adapter passes native acceptance.
        from scripts.resolve_navigation_backend import navigate_existing_assembly
        result = await navigate_existing_assembly(workspace, plan_path, approved_sha)
        return {**result, 'job_id': Path(plan_path).parent.name, 'plan_sha256': approved_sha}
    require_legacy(workspace, plan_path, approved_sha)
    job, _, receipt = load_job(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            result = await open_working_copy(call, receipt)
    return {**result, "job_id": job.name, "plan_sha256": approved_sha}


async def inspect_live(call, receipt: dict, *, evidence_root: Path | None = None) -> tuple[dict, list[dict], list[dict]]:
    await call("resolve_control", "launch")
    project = await call("project_manager", "get_current")
    if project.get("id") != receipt["project"]["id"]:
        raise ValueError("请先在 Resolve 打开项目：" + receipt["project"]["name"])
    current = await call("timeline", "get_current")
    if current.get("id") != receipt["working_timeline"]["id"]:
        raise ValueError("请先在 Resolve 选择此任务的工作副本：" + receipt["working_timeline"]["name"])
    fps = float((await call("timeline", "get_setting", {"name": "timelineFrameRate"}))["settings"])
    if not math.isfinite(fps) or fps <= 0 or abs(fps - receipt["timeline_fps"]) > 0.001:
        raise ValueError("working timeline frame rate changed")
    items = (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"]
    raw_indices = list(range(len(items)))
    structure = await call("timeline", "probe_timeline_structure")
    if receipt.get("effects_variant"):
        from scripts.openmontage_effects import inspect_variant_layout
        items, raw_indices = await inspect_variant_layout(call, receipt, current, items, structure)
    keys = ("id", "name", "start", "end", "duration")
    if ([{key: row[key] for key in keys} for row in items]
            != [{key: row[key] for key in keys} for row in receipt["timeline_items"]]
            or not items or current["start_frame"] != items[0]["start"]
            or current["end_frame"] != items[-1]["end"]):
        raise ValueError("working timeline layout changed")
    # Inspect the linked files, even when Resolve still has cached pictures.
    # Generated transition rows are excluded by inspect_variant_layout above.
    tracks = structure.get("tracks", {}).get("video", {}).get("tracks", [])
    source_rows = tracks[0].get("items", []) if tracks else []
    for item in items:
        linked = [row for row in source_rows if row.get("timeline_item_id") == item["id"]]
        if len(linked) != 1:
            raise ValueError("picture media availability is unverified: " + item["name"])
        row = linked[0]
        status = str(row.get("media_status") or "").lower()
        if (row.get("file_exists") is not True or not row.get("file_path")
                or any(word in status for word in ("offline", "missing", "离线", "丢失"))):
            raise ValueError("画面素材离线或可用性未核实，请连接源媒体后重新检查：" + item["name"])
    media = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
    by_path = {row["file_path"]: row for row in media if row["file_path"]}
    native = []
    geometry = []
    for index, item in zip(raw_indices, items):
        locator = {"track_type": "video", "track_index": 1, "item_index": index}
        identity = await call("timeline_item", "get_unique_id", locator)
        native.append({"timeline_item_id": identity["id"],
            "source_start": (await call("timeline_item", "get_source_start_frame", locator))["frame"],
            "source_end": (await call("timeline_item", "get_source_end_frame", locator))["frame"],
            "right_offset": (await call("timeline_item", "get_right_offset", locator))["offset"]})
        geometry.append({"transform": await call("timeline_item", "get_transform", locator),
                         "crop": await call("timeline_item", "get_crop", locator)})
    if receipt.get('retime_variant'):
        from scripts.openmontage_retime_job import inspect_retime_variant
        candidates, _ = await inspect_retime_variant(call, receipt, current, native, media)
        if geometry != receipt['retime_variant']['geometry']:
            raise ValueError('native speed picture geometry changed')
        verified_ranges = []
    else:
        if receipt.get("source_clock_validation") is not None:
            from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY, capture_source_clock
            if receipt["source_clock_validation"].get("policy") != SOURCE_CLOCK_POLICY:
                raise ValueError("working source clock validation policy changed")
            source_clock_output = (Path(receipt["project_export"]).parent / "live-source-clock-evidence"
                                   if evidence_root is None else Path(evidence_root))
            if evidence_root is not None and (not source_clock_output.is_absolute()
                    or source_clock_output.resolve() != source_clock_output):
                raise ValueError("source clock evidence directory must be canonical and absolute")
            verified_ranges, _ = await capture_source_clock(call,
                source_clock_output,
                receipt["shots"], by_path, structure, fps, native)
        else:
            verified_ranges = verify_assembly_frames(receipt["shots"], by_path, structure, fps, native)
        candidates = []
    for index, (item, source, shot) in enumerate(zip(items, verified_ranges, receipt["shots"])):
        duration = item["end"] - item["start"]
        projection = dict(native[index]) if source.get("source_clock") else source
        if (source.get("source_clock") and projection["source_end"] == projection["source_start"] + duration - 1
                and int(by_path[shot["source_path"]]["frames"]) == projection["source_end"] + 1
                and projection.get("right_offset") == 0
                and float(by_path[shot["source_path"]]["fps"]) == fps):
            projection["source_end"] += 1
        source_duration = projection["source_end"] - projection["source_start"]
        frames = []
        for frame_index, offset in enumerate((0, duration // 2, duration - 1), 1):
            source_frame = projection["source_start"] + (2 * offset * source_duration + duration) // (2 * duration)
            frames.append({"index": frame_index, "record_frame": item["start"] + offset,
                "expected_source_frame": source_frame,
                "source_time_seconds": source_frame / float(by_path[shot["source_path"]]["fps"])})
        candidates.append({"candidate_id": "preview-cut-" + str(index + 1),
            "timeline_item_id": item["id"], "track_index": 1, "item_index": raw_indices[index],
            "media_pool_item_id": by_path[shot["source_path"]]["id"],
            "record_start_frame": item["start"], "record_end_frame": item["end"],
            "source_start_frame": projection["source_start"], "source_end_frame": projection["source_end"],
            "frames": frames})
        if source.get("source_clock"):
            candidates[-1]["source_clock"] = source["source_clock"]
    if receipt.get("effects_variant"):
        from scripts.openmontage_effects import single_clip_frames
        single_clip_frames(candidates, receipt["effects_variant"]["effects"], {row["id"]: row for row in media},
            **({'curves': receipt['retime_variant']['curves']} if receipt.get('retime_variant') else {}))
        from scripts.openmontage_style import read_grades, read_pipeline
        variant = receipt["effects_variant"]
        if (await read_pipeline(call) != variant["pipeline"]
                or [row["item"] for row in await read_grades(call, candidates)] != variant["grade_readback"]):
            raise ValueError("effect color pipeline or existing grades changed")
    technical = receipt.get('source_color_variant')
    if technical:
        from scripts.openmontage_source_color_job import _raw_pipeline
        from scripts.openmontage_style import read_grades
        if (await _raw_pipeline(call) != technical['pipeline']
                or [row['item'] for row in await read_grades(call, candidates)] != technical['grade_readback']):
            raise ValueError('technical color pipeline or grades changed; review a new variant')
    style_variant = receipt.get("style_variant")
    if style_variant and style_variant.get("pipeline"):
        from scripts.openmontage_style import read_pipeline
        if await read_pipeline(call) != style_variant["pipeline"]:
            raise ValueError("styled color pipeline changed; inspect a new variant")
    if style_variant and style_variant.get("grade_readback"):
        from scripts.openmontage_style import read_grades
        if [row["item"] for row in await read_grades(call, candidates)] != style_variant["grade_readback"]:
            raise ValueError("styled grade versions or nodes changed; reapply/review through a new variant")
    if style_variant and style_variant.get("layout_readback"):
        from scripts.openmontage_reference_animation import verify_reference_layouts
        await verify_reference_layouts(call, style_variant["layout_readback"])
    return current, candidates, geometry


def _picture_candidate_basis(candidate: dict) -> dict:
    """Separate verified FCPXML clocks from volatile integer getter evidence.

    Getter projections still bind each capture request exactly. They are not
    the picture source range when inspect_live has independently verified the
    rational FCPXML range. Reject malformed derived projections before removing
    only those derived fields from a cross-inspection comparison.
    """
    from copy import deepcopy
    from fractions import Fraction
    value = deepcopy(candidate)
    clock = value.get("source_clock")
    if not isinstance(clock, dict):
        return value
    from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY, native_rate
    if clock.get("format") != SOURCE_CLOCK_POLICY["format"]:
        raise ValueError("unsupported picture source clock")
    source_rate, timeline_rate = Fraction(clock["source_rate"]), Fraction(clock["timeline_rate"])
    start, end = Fraction(clock["source_start"]), Fraction(clock["source_end"])
    duration = value["record_end_frame"] - value["record_start_frame"]
    raw = clock["native_getter_projection"]
    if (source_rate <= 0 or timeline_rate <= 0 or start < 0 or end <= start
            or duration <= 0 or end - start != duration * source_rate / timeline_rate
            or raw["timeline_item_id"] != value["timeline_item_id"]
            or any(type(raw[k]) is not int or raw[k] < 0 for k in ("source_start", "source_end", "right_offset"))
            or value["source_start_frame"] != raw["source_start"]):
        raise ValueError("picture source clock projection is invalid")
    projected_end = raw["source_end"]
    if value["source_end_frame"] != projected_end:
        if not (value["source_end_frame"] == projected_end + 1 == end
                and projected_end == raw["source_start"] + duration - 1
                and raw["right_offset"] == 0 and source_rate == timeline_rate):
            raise ValueError("picture source clock end projection is invalid")
    if len(value["frames"]) != 3:
        raise ValueError("picture source clock sampling is incomplete")
    projected_duration = value["source_end_frame"] - value["source_start_frame"]
    projection_rates = [float(source_rate)]
    display_rate = round(float(source_rate), 3)
    if native_rate(display_rate) == source_rate:
        projection_rates.append(display_rate)
    for index, (frame, offset) in enumerate(zip(value["frames"], (0, duration // 2, duration - 1)), 1):
        expected = raw["source_start"] + (2 * offset * projected_duration + duration) // (2 * duration)
        if (frame["index"] != index or frame["record_frame"] != value["record_start_frame"] + offset
                or frame["expected_source_frame"] != expected
                or frame["source_time_seconds"] not in [expected / rate for rate in projection_rates]):
            raise ValueError("picture source clock frame projection is invalid")
        del frame["expected_source_frame"], frame["source_time_seconds"]
    del clock["native_getter_projection"]
    del value["source_start_frame"], value["source_end_frame"]
    return value


def same_picture_candidates(left: list[dict], right: list[dict]) -> bool:
    if left == right:
        return True
    try:
        return (len(left) == len(right) and
                [_picture_candidate_basis(row) for row in left] ==
                [_picture_candidate_basis(row) for row in right])
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        return False


def require_exact_capture_clock(capture: dict) -> None:
    """Never transfer an old approval using only a similar frame or getter."""
    from fractions import Fraction
    for index, candidate in enumerate(capture["review_candidates"], 1):
        clock = candidate["source_clock"]
        frames = [f for f in capture["frames"] if f["cut_index"] == index]
        if len(frames) != 3:
            raise ValueError("exact source clock capture coverage is incomplete")
        for frame, sample in zip(frames, candidate["frames"]):
            offset = sample["record_frame"] - candidate["record_start_frame"]
            position = Fraction(clock["source_start"]) + offset * Fraction(clock["source_rate"]) / Fraction(clock["timeline_rate"])
            if (frame["record_frame"] != sample["record_frame"]
                    or frame.get("source_time_basis") != "live_fcpxml_resolve_source_clock"
                    or frame.get("source_position_frames") != str(position)
                    or frame.get("source_time_seconds") != float(position / Fraction(clock["source_rate"]))):
                raise ValueError("capture lacks its exact source clock frame binding; extract fresh frames")


def review_frames(capture: dict, candidates: list[dict], timeline_id: str, frame_dir: Path) -> list[dict]:
    if (capture.get("timeline_id") != timeline_id
            or capture.get("candidate_count") != len(candidates)
            or len(capture["candidates"]) != len(candidates)):
        raise ValueError("Resolve review capture belongs to another timeline or scope")
    binding_keys = ("candidate_id", "timeline_item_id", "track_index", "item_index",
                    "media_pool_item_id", "record_start_frame", "record_end_frame",
                    "source_start_frame", "source_end_frame")
    frames = []
    for candidate, requested in zip(capture["candidates"], candidates):
        if any(candidate[key] != requested[key] for key in binding_keys):
            raise ValueError("Resolve review capture binding changed")
        if len(candidate["frames"]) != len(requested["frames"]):
            raise ValueError("Resolve did not return every requested frame")
        for frame, requested_frame in zip(candidate["frames"], requested["frames"]):
            if (any(frame[key] != requested_frame[key] for key in ("index", "record_frame", "expected_source_frame"))
                    or frame["time_seconds"] != requested_frame["source_time_seconds"]):
                raise ValueError("Resolve review frame binding changed")
            image = Path(frame["absolute_path"])
            if image.is_symlink() or not image.resolve().is_relative_to(frame_dir) or not image.is_file():
                raise ValueError("Resolve review frame is missing or outside its output")
            frames.append({"path": str(image), "cut_index": requested.get("cut_index", candidate["item_index"] + 1),
                           "record_frame": frame["record_frame"]})
    return frames


async def capture_frames(call, candidates: list[dict], timeline_id: str, output: Path) -> list[dict]:
    # Resolve 21's ExportCurrentFrameAsStill fails on Deliver. Use its real
    # Color page transiently; this changes no grades or clip properties.
    page = (await call("resolve_control", "get_page"))["page"]
    frames = []
    frame_dir = output / "frames"
    frame_dir.mkdir()
    capture_error = None
    try:
        if page != "color":
            await call("resolve_control", "open_page", {"page": "color"})
            if (await call("resolve_control", "get_page"))["page"] != "color":
                raise ValueError("Resolve did not open the Color page for still export")
        for offset in range(0, len(candidates), 15):
            batch = candidates[offset:offset + 15]
            capture = await call("timeline", "candidate_review_capture", {
                "timeline_id": timeline_id, "candidates": batch,
                "output_directory": str(frame_dir)})
            write_json(output / f"capture-{offset // 15 + 1}.json", capture)
            frames.extend(review_frames(capture, batch, timeline_id, frame_dir))
    except BaseException as exc:
        capture_error = exc
        raise
    finally:
        if page != "color":
            try:
                await call("resolve_control", "open_page", {"page": page})
                if (await call("resolve_control", "get_page"))["page"] != page:
                    raise ValueError("Resolve preview could not restore the original page")
            except BaseException as restore_error:
                if capture_error is None:
                    raise
                capture_error.add_note("Original page restoration also failed: " + type(restore_error).__name__)
    return frames


async def capture_job_frames(call, receipt: dict, current: dict, candidates: list[dict], output: Path) -> list[dict]:
    if receipt.get('retime_variant'):
        from scripts.openmontage_retime_job import capture_retime_job_frames
        return await capture_retime_job_frames(call, receipt, current, candidates, output)
    frames = await capture_frames(call, candidates, current["id"], output)
    if receipt.get("source_clock_validation") is not None:
        from fractions import Fraction
        for frame in frames:
            candidate = candidates[frame["cut_index"] - 1]
            clock = candidate["source_clock"]
            offset = frame["record_frame"] - candidate["record_start_frame"]
            position = Fraction(clock["source_start"]) + offset * Fraction(clock["source_rate"]) / Fraction(clock["timeline_rate"])
            frame.update(source_position_frames=str(position),
                source_time_seconds=float(position / Fraction(clock["source_rate"])),
                source_time_basis="live_fcpxml_resolve_source_clock")
    if receipt.get("effects_variant"):
        from scripts.openmontage_effects import capture_dissolve_frames
        variant = receipt["effects_variant"]
        clips = [{"item": item} for item in receipt["timeline_items"]]
        composites = await capture_dissolve_frames(call, current, variant["raw_timeline_items"],
            {"status": "native_effect_structure_verified", "clips": clips}, variant["effects"],
            receipt["timeline_fps"], output / "effect-frames")
        frames.extend({**row, "frame_kind": "native_effect", "cut_index": row["after_cut"]} for row in composites)
    return frames


async def execute_movie(call, output: Path, receipt: dict, *, with_audio: bool) -> None:
    """One native delivery job. Inspection is separately repeatable, rendering is not."""
    render = await call("render", "safe_execute_delivery", {
        "output_path": str(output), "format": "mp4", "codec": "H264",
        "settings": {"SelectAllFrames": True, "ExportVideo": True, "ExportAudio": with_audio,
            "FormatWidth": 1920, "FormatHeight": 1080, "FrameRate": receipt["timeline_fps"]},
        "allow_render": True, "timeout_seconds": 900})
    write_json(output.parent / "render.json", render)
    if (render.get("output_path") != str(output) or not output.is_file() or output.is_symlink()
            or output.stat().st_size != render.get("output_size") or render.get("upload_enabled") is not False):
        raise ValueError("Resolve render did not produce the exact local output")


async def inspect_movie(workspace: Path, output: Path, receipt: dict, current: dict,
                        *, with_audio: bool, strict_frames: bool = False, review_path: Path | None = None) -> dict:
    review = await asyncio.to_thread(probe_preview, workspace, output)
    probe = review["checks"]["technical_probe"]
    if not math.isfinite(probe["fps"]) or not math.isfinite(probe["duration_seconds"]):
        raise ValueError("rendered media does not match its picture/audio duration contract")
    write_json(review_path or output.parent / "upstream-review.json", review)
    expected_duration = (current["end_frame"] - current["start_frame"]) / receipt["timeline_fps"]
    native = None
    if strict_frames:
        native = await asyncio.to_thread(probe_delivery_streams, output, receipt, current, with_audio)
    duration = native["video_duration_seconds"] if native else probe["duration_seconds"]
    if (not probe["valid_container"] or probe["resolution"] != "1920x1080" or probe["codec"] != "h264"
            or probe["has_audio"] is not with_audio
            or not math.isfinite(probe["fps"]) or not math.isfinite(probe["duration_seconds"])
            or abs(probe["fps"] - receipt["timeline_fps"]) > 0.001
            or abs(duration - expected_duration) > 2 / receipt["timeline_fps"]):
        raise ValueError("rendered media does not match its picture/audio duration contract")
    if native:
        probe = {**probe, "native_streams": native}
    return probe


async def render_movie(call, workspace: Path, output: Path, receipt: dict, current: dict,
                       *, with_audio: bool, strict_frames: bool = False) -> dict:
    await execute_movie(call, output, receipt, with_audio=with_audio)
    return await inspect_movie(workspace, output, receipt, current, with_audio=with_audio, strict_frames=strict_frames)


def validate_delivery_streams(raw: dict, receipt: dict, current: dict, with_audio: bool) -> dict:
    from fractions import Fraction
    from scripts.openmontage_audio import timeline_duration
    videos = [row for row in raw["streams"] if row["codec_type"] == "video"]
    audios = [row for row in raw["streams"] if row["codec_type"] == "audio"]
    if len(videos) != 1 or len(audios) != int(with_audio):
        raise ValueError("delivery needs exactly one picture stream and the selected audio stream")
    video = videos[0]
    _, rate = timeline_duration(receipt)
    frames = current["end_frame"] - current["start_frame"]
    fps = float(Fraction(video["avg_frame_rate"]))
    duration = float(video["duration"])
    expected = frames * rate["denominator"] / rate["numerator"]
    if (int(video["nb_frames"]) != frames or video["codec_name"] != "h264"
            or video["width"] != 1920 or video["height"] != 1080
            or not math.isfinite(fps) or abs(fps - rate["numerator"] / rate["denominator"]) > 0.001
            or not math.isfinite(duration) or abs(duration - expected) > 0.00001
            or abs(float(video["start_time"])) > 0.00001):
        raise ValueError("delivery picture stream differs from the exact planned frames")
    result = {"video_frames": frames, "video_fps": fps, "video_duration_seconds": duration}
    if audios:
        audio = audios[0]
        audio_duration = float(audio["duration"])
        # Resolve 21.1 AAC includes encoder priming/tail packets. This is a
        # separate, bounded audio packet check, never a video-frame tolerance.
        packet_seconds = 1024 / 48000
        if (audio["codec_name"] != "aac" or int(audio["sample_rate"]) != 48000 or audio["channels"] != 2
                or not math.isfinite(audio_duration) or abs(float(audio["start_time"])) > 1 / 48000
                or audio_duration < duration - packet_seconds or audio_duration > duration + 4 * packet_seconds):
            raise ValueError("delivery AAC stream differs from the prepared stereo soundtrack")
        result.update(audio_codec="aac", audio_channels=2, audio_sample_rate=48000,
            audio_duration_seconds=audio_duration, audio_padding_seconds=audio_duration - duration)
    return result


def probe_delivery_streams(output: Path, receipt: dict, current: dict, with_audio: bool) -> dict:
    from scripts.openmontage_audio import run_command
    raw = json.loads(run_command(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)], timeout=30).stdout)
    result = validate_delivery_streams(raw, receipt, current, with_audio)
    write_json(output.parent / "native-streams.json", {"raw": raw, "validated": result})
    return result


@asynccontextmanager
async def _stdio_preview_call(workspace: Path):
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            yield call


@asynccontextmanager
async def _provided_preview_call(call):
    yield call


async def run_preview_with_call(call, workspace: Path, plan_path: str, approved_sha: str,
                                operation: str = "frames", *, before_publish=None) -> dict:
    """Run the existing capture lifecycle through a trusted native callback."""
    if before_publish is not None and (operation != 'frames' or not callable(before_publish)):
        raise ValueError('capture publication guard is a trusted frames-only callback')
    from scripts.resolve_color_lineage import color_guard_read_lease
    lease=color_guard_read_lease(before_publish,'capture_picture')
    return await _run_preview_with_context(
        _provided_preview_call(call), workspace, plan_path, approved_sha, operation,
        before_publish=before_publish, _color_lease=lease)


async def run_preview(workspace: Path, plan_path: str, approved_sha: str, operation: str) -> dict:
    if operation not in {"frames", "render"}:
        raise ValueError("unsupported preview operation")
    if operation == "frames":
        from scripts.resolve_internal_transport import maybe_execute_internal_business
        internal = await maybe_execute_internal_business(workspace, "capture_picture", {
            "plan_path": plan_path, "plan_sha256": approved_sha})
        if internal is not None:
            return internal
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    return await _run_preview_with_context(
        _stdio_preview_call(workspace), workspace, plan_path, approved_sha, operation)


async def _run_preview_with_context(call_context, workspace: Path, plan_path: str, approved_sha: str, operation: str,
                                    *, before_publish=None, _color_lease=None) -> dict:
    if operation not in {"frames", "render"}:
        raise ValueError("unsupported preview operation")
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    variant = receipt.get('source_color_variant')
    if (operation == 'frames' and isinstance(variant, dict)
            and variant.get('publication_kind') == 'checkpoint_recovery' and before_publish is None):
        raise ValueError('recovered capture requires its trusted publication guard')
    from scripts.resolve_owned_capture import is_owned_capture_guard
    owned_guard=is_owned_capture_guard(before_publish)
    from scripts.resolve_task_backend import _has_backend_marker
    if operation=='frames' and isinstance(variant,dict) and variant and _has_backend_marker(job/'assembly-plan.json') and not owned_guard:
        raise ValueError('official color capture requires its owned publication guard')
    options={} if _color_lease is None else {'_color_lease':_color_lease}
    checked = checked_picture(job, receipt, **options)
    if operation == "render" and checked is None:
        raise ValueError("先完成真实画面检查；提取帧不等于已审核")
    previous = preview_state(job, receipt, approved_sha, **options)
    output = job / ("preview-" + uuid.uuid4().hex)
    output.mkdir()
    result = {"job_id": job.name, "plan_sha256": approved_sha, "operation": operation,
        "status": "started", "picture_verification": "pending", "picture_preview": None,
        "frames": [], "final_film": False, "audio_review": "audio_not_reviewed"}
    write_json(output / "operation.json", result)
    owned_attempted=False
    try:
        async with call_context as call:
            current, candidates, geometry = await inspect_live(call, receipt)
            if checked is not None:
                unchanged = True
                for row, live in zip(checked["candidates"], geometry):
                    repair = row["picture_repair"]
                    if (repair["transform_after"] != live["transform"]
                            or repair["crop_after"] != live["crop"]):
                        unchanged = False
                if not unchanged and operation == "render":
                    raise ValueError("画面几何已改变，请重新检查，不沿用旧审核")
                if unchanged:
                    result["picture_verification"] = "verified_existing_geometry"
            result["review_geometry"] = geometry
            if operation == "frames":
                result["frames"] = await capture_job_frames(call, receipt, current, candidates, output)
                result.update(review_timeline=current, review_candidates=candidates, review_geometry=geometry,
                              frame_capture_receipt=str(output / "operation.json"))
                result["status"] = "frames_ready_for_review"
            else:
                preview = output / "PicturePreview.mp4"
                probe = await render_movie(call, workspace, preview, receipt, current, with_audio=False)
                result.update(status="picture_preview_ready", picture_preview=str(preview), technical_probe=probe)
            after, after_candidates, after_geometry = await inspect_live(call, receipt)
            if (after != current or not same_picture_candidates(after_candidates, candidates) or after_geometry != geometry):
                raise ValueError("timeline changed during preview operation")
        proposed={**result,"receipt_path":str(output/"operation.json"),
            "frames":result["frames"] or previous["picture_frames"],
            "frame_capture_receipt":result.get("frame_capture_receipt") or previous["frame_capture_receipt"],
            "picture_preview":result["picture_preview"] or previous["picture_preview"]}
        if owned_guard:
            from scripts.resolve_owned_capture import publish_owned_capture,_failed
            owner=before_publish.__self__
            owned_attempted=True
            try:
                ticket=await before_publish(result,_publication=proposed)
                result["receipt_path"]=str(output/"operation.json")
                publish_owned_capture(ticket,result,proposed)
            except BaseException as error:
                _failed(owner,error);raise
        else:
            if before_publish is not None:await before_publish(result)
            result["receipt_path"]=str(output/"operation.json")
            write_json(output/"operation.json",result)
            write_json(job/"preview-current.json",proposed)
        return result
    except BaseException:
        if not owned_attempted:
            result["status"] = "failed_requires_inspection"
            write_json(output / "operation.json", result)
        raise


async def final_audio_binding(call, job: Path, receipt: dict, approved_sha: str, mode: str, current: dict) -> list[dict]:
    from scripts.openmontage_audio import applied_music_state, audio_tracks, music_state, verify_audio_binding
    tracks = await audio_tracks(call)
    if mode == "picture_only":
        if any(row["items"] for row in tracks) or applied_music_state(job, approved_sha)["music_apply_status"] is not None:
            raise ValueError("silent delivery requires an empty, unmodified audio timeline")
        return tracks
    if mode != "prepared_music":
        raise ValueError("select prepared_music or explicitly choose picture_only")
    state = applied_music_state(job, approved_sha)
    if state["music_apply_status"] != "soundtrack_applied_pending_listening_render":
        raise ValueError("soundtrack must have a verified one-shot import before delivery")
    applied = json.loads(Path(state["music_apply_receipt_path"]).read_text(encoding="utf-8"))
    music = music_state(job, approved_sha)
    if (applied["working_timeline_id"] != current["id"] or tracks != applied["after_audio"]
            or music["music_receipt_path"] != applied["music_receipt_path"]):
        raise ValueError("soundtrack changed since import")
    track_index = applied["track_index"]
    if (await call("timeline", "get_track_enabled", {"track_type": "audio", "index": track_index}))["enabled"] is not True:
        raise ValueError("soundtrack track is muted")
    locator = {"track_type": "audio", "track_index": track_index, "item_index": 0}
    identity = (await call("timeline_item", "get_unique_id", locator))["id"]
    start = (await call("timeline_item", "get_source_start_frame", locator))["frame"]
    end = (await call("timeline_item", "get_source_end_frame", locator))["frame"]
    start_time = (await call("timeline_item", "get_source_start_time", locator))["time"]
    end_time = (await call("timeline_item", "get_source_end_time", locator))["time"]
    structure = await call("timeline", "probe_timeline_structure")
    bound = structure["tracks"]["audio"]["tracks"][track_index - 1]["items"][0]
    prepared = json.loads(Path(music["music_receipt_path"]).read_text(encoding="utf-8"))
    if applied.get("pcm_sample_clock") is not None:
        from scripts.openmontage_source_clock import pcm_sample_clock
        if pcm_sample_clock(Path(music["soundtrack_path"])) != applied["pcm_sample_clock"]:
            raise ValueError("recovered soundtrack PCM changed since native inspection")
    verify_audio_binding(tracks[track_index - 1]["items"][0], bound, identity, start, end,
        applied["media_pool_item_id"], applied["timeline_item"]["id"], current, current["end_frame"] - current["start_frame"],
        source_start_time=start_time, source_end_time=end_time, technical_probe=prepared["technical_probe"])
    native = applied["native_audio_readback"]
    if start != native["source_start"] or end != native["source_end_native"]:
        raise ValueError("soundtrack actual source-frame readback changed since import")
    properties = (await call("media_pool_item", "get_clip_property", {"clip_id": applied["media_pool_item_id"]}))["properties"]
    if properties["File Path"] != music["soundtrack_path"]:
        raise ValueError("soundtrack media was relinked")
    return tracks


def load_final_receipt(job: Path, approved_sha: str) -> dict | None:
    pointer = job / "final-current.json"
    if not pointer.exists():
        return None
    value = json.loads(pointer.read_text(encoding="utf-8"))
    path = Path(value["receipt_path"])
    if (pointer.is_symlink() or path.is_symlink() or path.parent.is_symlink()
            or path.parent.parent.resolve() != job or value["job_id"] != job.name
            or value["plan_sha256"] != approved_sha or json.loads(path.read_text(encoding="utf-8")) != value):
        raise ValueError("final render receipt belongs to another job or changed")
    from scripts.resolve_task_backend import _has_backend_marker, task_backend, OFFICIAL
    plan = job/'assembly-plan.json'
    official = _has_backend_marker(plan) and task_backend(job.parent.parent, str(plan), approved_sha)['backend'] == OFFICIAL
    if official and 'completion_reconciliation' in value:
        from scripts.resolve_completed_delivery import validate_publication
        validate_publication(job.parent.parent,job,approved_sha,value)
    elif official:
        from scripts.resolve_recovered_delivery_backend import validate_published_recovered_delivery
        validate_published_recovered_delivery(job.parent.parent, job, approved_sha, value)
    elif 'official_delivery' in value or 'completion_reconciliation' in value:
        raise ValueError('official delivery receipt requires its exact official task binding')
    return value


def completed_render_output(value: dict) -> Path:
    path = Path(value["receipt_path"])
    output = Path(value["output_path"])
    if (output.is_symlink() or output.parent != path.parent or not output.is_file()
            or output.stat().st_size != value["output_size"] or output.stat().st_mtime_ns != value["output_mtime_ns"]):
        raise ValueError("final output changed or is missing; render a new output")
    return output


def final_state(job: Path, approved_sha: str, *, _verified_receipt_sink: list | None = None) -> dict:
    from scripts.resolve_delivery_restart import _FinalSelectionRead
    pending_receipts=[] if _verified_receipt_sink is not None else None
    with _FinalSelectionRead(job,approved_sha) as read:
        result=_final_state(job,approved_sha,_verified_receipt_sink=pending_receipts,_read_scope=read)
    if _verified_receipt_sink is not None:_verified_receipt_sink.extend(pending_receipts)
    return result


def _final_state(job: Path, approved_sha: str, *, _verified_receipt_sink: list | None, _read_scope) -> dict:
    state = {"final_status": None, "final_output": None, "final_receipt_path": None, "final_audio_mode": None,
             "final_can_reinspect": False}
    from scripts.resolve_completed_delivery import INTENT as COMPLETED_INTENT
    if os.path.lexists(job/COMPLETED_INTENT):
        from scripts.resolve_completed_delivery import completed_final_state
        return completed_final_state(job,approved_sha,_verified_receipt_sink=_verified_receipt_sink)
    official_attempt = False
    if os.path.lexists(job/'native-official-delivery'):
        from scripts.resolve_task_backend import _has_backend_marker, task_backend, OFFICIAL
        plan = job/'assembly-plan.json'
        official_attempt = _has_backend_marker(plan) and task_backend(job.parent.parent, str(plan), approved_sha)['backend'] == OFFICIAL
        if official_attempt:
            from scripts.resolve_delivery_restart import delivery_restart_recovery_state, INTENT
            from scripts.resolve_delivery_start_restart import delivery_start_recovery_state
            from scripts.resolve_recovered_delivery_backend import delivery_publication_recovery_state
            state['final_attempt_generation']=0
            start_recovery=delivery_start_recovery_state(job,approved_sha,_read_scope=_read_scope)
            if start_recovery is not None:
                state['final_attempt_generation']=1
                return {**state,'final_status':start_recovery,'final_audio_mode':'prepared_music'}
            # Old settings-only failures and partially retired transactions have a separate action.
            old = job/'native-official-delivery'
            if os.path.lexists(job/INTENT) or not os.path.lexists(old/'create-verified.json'):
                restart = delivery_restart_recovery_state(job, approved_sha,_read_scope=_read_scope)
                if restart is not None:
                    return {**state, 'final_status':restart, 'final_audio_mode':'prepared_music'}
            try:
                selection = _read_scope.select(job,approved_sha)
                state['final_attempt_generation']={'initial':0,'restart':1,'restart_after_no_start':2}[selection['mode']]
                selected = Path(selection['attempt_path'])
                recovery = delivery_publication_recovery_state(job, approved_sha) if os.path.lexists(selected) else None
            except (OSError, ValueError, KeyError, TypeError):
                recovery = 'publication_recovery_blocked'
            if recovery is not None:
                return {**state, 'final_status':recovery, 'final_audio_mode':'prepared_music'}
    try:
        value = load_final_receipt(job, approved_sha)
    except (OSError, ValueError, KeyError, TypeError):
        if not official_attempt:
            raise
        return {**state, 'final_status':'publication_recovery_blocked', 'final_audio_mode':'prepared_music'}
    if _verified_receipt_sink is not None:
        _verified_receipt_sink.append(value)
    if value is None:
        return state
    path = Path(value["receipt_path"])
    state.update(final_status=value["status"], final_receipt_path=str(path), final_audio_mode=value["audio_mode"])
    if value["status"] in {"failed_requires_inspection", "rendered_pending_inspection", "rendered_pending_review"} and "render_basis" in value and "output_path" in value:
        completed_render_output(value)
        state["final_can_reinspect"] = True
    if value["status"] != "rendered_pending_review":
        return state
    output = completed_render_output(value)
    state["final_output"] = str(output)
    review_path = job / "final-review-current.json"
    if review_path.exists():
        review = json.loads(review_path.read_text(encoding="utf-8"))
        if review_path.is_symlink() or review["job_id"] != job.name or review["plan_sha256"] != approved_sha:
            raise ValueError("final review belongs to another job")
        if review["render_receipt_path"] == str(path):
            if review["status"] != "completed" or review["final_film"] is not True or review["output_path"] != str(output):
                raise ValueError("final playback confirmation changed")
            validate_final_review(review["review"], value["audio_mode"])
            state.update(final_status="completed", final_receipt_path=str(review_path), final_can_reinspect=False)
    return state


def validate_final_review(review: dict, audio_mode: str) -> None:
    if (not isinstance(review, dict) or set(review) != {"watched_full", "audio_heard", "observation"}
            or review["watched_full"] is not True
            or review["audio_heard"] is not (audio_mode == "prepared_music")
            or not isinstance(review["observation"], str) or not review["observation"].strip()
            or len(review["observation"]) > 2000):
        raise ValueError("watch the full output, hear its audio when present, and record the actual observation")


def commit_final_review(workspace: Path, plan_path: str, approved_sha: str, render_receipt_path: str, review: dict) -> dict:
    job, _, _ = load_job(workspace, plan_path, approved_sha)
    state = final_state(job, approved_sha)
    if state["final_status"] != "rendered_pending_review" or state["final_receipt_path"] != render_receipt_path:
        raise ValueError("review must target the current unconfirmed final render; refresh this job")
    validate_final_review(review, state["final_audio_mode"])
    result = {"job_id": job.name, "plan_sha256": approved_sha, "status": "completed",
        "render_receipt_path": render_receipt_path, "output_path": state["final_output"], "review": review,
        "review_method": "explicit_playback_observation", "final_film": True}
    write_json(job / "final-review-current.json", result)
    return result


async def render_final(call, workspace: Path, job: Path, receipt: dict, approved_sha: str, audio_mode: str) -> dict:
    from scripts.openmontage_audio import source_snapshot
    if final_state(job, approved_sha)["final_status"] in {"started", "reinspecting", "rendered_pending_inspection"}:
        raise ValueError("a render is already started; inspect its receipt before another render")
    checked = checked_picture(job, receipt)
    if checked is None:
        raise ValueError("finish picture checks before final delivery")
    current, candidates, geometry = await inspect_live(call, receipt)
    if geometry != [{"transform": row["picture_repair"]["transform_after"], "crop": row["picture_repair"]["crop_after"]}
                    for row in checked["candidates"]]:
        raise ValueError("picture geometry changed; review fresh frames")
    if (await call("timeline", "get_track_enabled", {"track_type": "video", "index": 1}))["enabled"] is not True:
        raise ValueError("picture track is disabled")
    audio = await final_audio_binding(call, job, receipt, approved_sha, audio_mode, current)
    original = await source_snapshot(call, receipt)
    output = job / ("final-" + uuid.uuid4().hex)
    output.mkdir()
    path = output / "operation.json"
    result = {"job_id": job.name, "plan_sha256": approved_sha, "receipt_path": str(path),
        "status": "started", "audio_mode": audio_mode, "final_film": False, "audio_review": "audio_not_reviewed",
        "render_basis": {"current": current, "candidates": candidates, "geometry": geometry, "audio": audio, "original": original}}
    write_json(path, result)
    write_json(job / "final-current.json", result)
    try:
        movie = output / "Film.mp4"
        from scripts.openmontage_native_history import capture_native_checkpoint
        checkpoint = await capture_native_checkpoint(call, job, receipt, approved_sha,
            result["render_basis"], output)
        result["native_checkpoint_path"] = checkpoint["receipt_path"]
        write_json(path, result)
        write_json(job / "final-current.json", result)
        if audio_mode == "prepared_music":
            from scripts.openmontage_audio import write_music_credits
            result["credits_path"] = str(write_music_credits(output, json.loads((job / "music-current.json").read_text(encoding="utf-8"))))
        await execute_movie(call, movie, receipt, with_audio=audio_mode == "prepared_music")
        result.update(status="rendered_pending_inspection", output_path=str(movie),
            output_size=movie.stat().st_size, output_mtime_ns=movie.stat().st_mtime_ns)
        write_json(path, result)
        write_json(job / "final-current.json", result)
        await inspect_final_output(call, workspace, job, receipt, approved_sha, result)
    except BaseException as error:
        result.update(status="failed_requires_inspection", error=str(error))
        raise
    finally:
        write_json(path, result)
        write_json(job / "final-current.json", result)
    return result


async def verify_render_basis(call, job: Path, receipt: dict, approved_sha: str, value: dict) -> None:
    from scripts.openmontage_audio import source_snapshot
    basis = value["render_basis"]
    fresh = await inspect_live(call, receipt)
    if ((await call("timeline", "get_track_enabled", {"track_type": "video", "index": 1}))["enabled"] is not True
            or await final_audio_binding(call, job, receipt, approved_sha, value["audio_mode"], basis["current"]) != basis["audio"]):
        raise ValueError("picture, audio or original timeline changed during render or inspection")
    original = await source_snapshot(call, receipt)
    if fresh != (basis["current"], basis["candidates"], basis["geometry"]) or original != basis["original"]:
        from scripts.openmontage_native_history import verify_reopened_render_basis
        proof = await verify_reopened_render_basis(call, job, receipt, approved_sha, value, fresh, original)
        value["native_basis_reinspection"] = proof


async def inspect_final_output(call, workspace: Path, job: Path, receipt: dict, approved_sha: str, value: dict) -> None:
    movie = completed_render_output(value)
    basis = value["render_basis"]
    review_path = Path(value["receipt_path"]).with_name(Path(value["receipt_path"]).stem + "-upstream-review.json")
    probe = await inspect_movie(workspace, movie, receipt, basis["current"],
        with_audio=value["audio_mode"] == "prepared_music", strict_frames=True, review_path=review_path)
    # A complete decode checks corruption, not subjective visual/audio quality.
    from scripts.openmontage_audio import measure_loudness, run_command
    await asyncio.to_thread(run_command, ["ffmpeg", "-v", "error", "-xerror", "-i", str(movie),
        "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"], timeout=300)
    if value["audio_mode"] == "prepared_music":
        value["output_loudness"] = await asyncio.to_thread(measure_loudness, movie, -18)
    from scripts.openmontage_rhythm_qc import check_final
    alignment = await asyncio.to_thread(check_final, job, approved_sha, receipt, value)
    if alignment is not None:
        value["rhythm_alignment"] = alignment
    await verify_render_basis(call, job, receipt, approved_sha, value)
    completed_render_output(value)
    value.update(status="rendered_pending_review", technical_probe=probe, decode_status="passed", upstream_review_path=str(review_path),
        original_unchanged=True, review_geometry=basis["geometry"], review_audio=basis["audio"])


async def reinspect_final(call, workspace: Path, job: Path, receipt: dict, approved_sha: str, render_receipt_path: str) -> dict:
    state = final_state(job, approved_sha)
    if not state["final_can_reinspect"] or state["final_receipt_path"] != render_receipt_path:
        raise ValueError("reinspection needs the current completed render and saved before snapshots; refresh this job")
    prior = load_final_receipt(job, approved_sha)
    movie = completed_render_output(prior)
    render_path = movie.parent / "render.json"
    if render_path.is_symlink():
        raise ValueError("reinspection requires the exact completed local render receipt")
    native_render = json.loads(render_path.read_text(encoding="utf-8"))
    if (native_render.get("output_path") != str(movie) or native_render.get("output_size") != prior["output_size"]
            or native_render.get("upload_enabled") is not False):
        raise ValueError("reinspection requires the exact completed local render receipt")
    await verify_render_basis(call, job, receipt, approved_sha, prior)
    path = movie.parent / ("inspection-" + uuid.uuid4().hex + ".json")
    value = {**prior, "receipt_path": str(path), "reinspection_of": render_receipt_path, "status": "reinspecting"}
    for key in ("error", "technical_probe", "decode_status", "output_loudness", "original_unchanged", "review_geometry", "review_audio", "upstream_review_path", "rhythm_alignment"):
        value.pop(key, None)
    write_json(path, value)
    write_json(job / "final-current.json", value)
    try:
        await inspect_final_output(call, workspace, job, receipt, approved_sha, value)
    except BaseException as error:
        value.update(status="failed_requires_inspection", error=str(error))
        raise
    finally:
        write_json(path, value)
        write_json(job / "final-current.json", value)
    return value


async def run_final_render(workspace: Path, plan_path: str, approved_sha: str, audio_mode: str) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, "render_final", {
        "plan_path": plan_path, "plan_sha256": approved_sha, "audio_mode": audio_mode})
    if internal is not None:
        return internal
    job, _, receipt = load_job(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await render_final(call, workspace, job, receipt, approved_sha, audio_mode)


async def run_final_reinspection(workspace: Path, plan_path: str, approved_sha: str, render_receipt_path: str) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, "reinspect_final", {
        "plan_path": plan_path, "plan_sha256": approved_sha, "render_receipt_path": render_receipt_path})
    if internal is not None:
        return internal
    job, _, receipt = load_job(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await reinspect_final(call, workspace, job, receipt, approved_sha, render_receipt_path)
