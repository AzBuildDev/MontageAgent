"""Keep an exported picture intact while making a soundtrack version.

Resolve duplicates its native timeline, including grades and Fusion layouts.
The child receives no picture, music or final-playback approval from its parent.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import uuid

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from scripts.candidate_geometry_plan import write_json
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_audio import audio_tracks
from scripts.openmontage_effects import read_audio_bindings
from scripts.openmontage_preview import checked_picture, final_audio_binding, final_state, inspect_live, load_job, preview_state
from scripts.openmontage_project import ARTIFACTS
from scripts.openmontage_style import comparison_state, read_grades
from scripts.openmontage_rhythm import rhythm_artifacts, copy_rhythm_artifacts


def rebound_style(style: dict, old_items: list[dict], new_items: list[dict]) -> dict:
    """Change only native item identities; retain the parent's actual look."""
    identities = {old["id"]: new["id"] for old, new in zip(old_items, new_items)}
    result = deepcopy(style)
    for grade in result.get("grade_readback", []):
        grade["id"] = identities[grade["id"]]
    for layout in result.get("layout_readback", []):
        layout["timeline_item_id"] = identities[layout["timeline_item_id"]]
    return result


def grade_picture(rows: list[dict]) -> list[dict]:
    result = deepcopy([row["item"] for row in rows])
    for item in result:
        item.pop("id")
    return result


def audio_picture(tracks: list[dict]) -> list[dict]:
    result = deepcopy(tracks)
    for track in result:
        for item in track["items"]:
            item.pop("id")
    return result


def rebound_effects(effects: dict, old_items: list[dict], new_items: list[dict],
                   raw_items: list[dict], operation: dict) -> dict:
    identities = {old["id"]: new["id"] for old, new in zip(old_items, new_items)}
    result = deepcopy(effects)
    result.update(parent_job_id=operation["parent_job_id"],
        operation_receipt_path=operation["receipt_path"], raw_timeline_items=raw_items,
        binding_method="native_timeline_duplicate_preserved_effects")
    for candidate in result["candidates"]:
        candidate["timeline_item_id"] = identities[candidate["timeline_item_id"]]
    for grade in result["grade_readback"]:
        grade["id"] = identities[grade["id"]]
    for effect in result["effects"]:
        # Older published effects retained the preparation's parent IDs here.
        # Native XML/source checks establish the boundary; bind its actual clips.
        cut = effect["after_cut"]
        effect["left"]["timeline_item_id"] = new_items[cut - 1]["id"]
        effect["right"]["timeline_item_id"] = new_items[cut]["id"]
    return result


def rebound_retime(speed: dict, old_items: list[dict], new_items: list[dict], operation: dict) -> dict:
    """Keep the original map/DRP basis, bind only the copied live identities.

    Curves name the original authoring basis, not the new timeline items.
    verify_variant_live checks the copied SDK ranges and native maps against
    that unchanged basis; inspect_retime_variant checks these new review IDs.
    """
    identities = {old["id"]: new["id"] for old, new in zip(old_items, new_items, strict=True)}
    result = deepcopy(speed)
    result.update(parent_job_id=operation["parent_job_id"],
        operation_receipt_path=operation["receipt_path"],
        binding_method="native_timeline_duplicate_preserved_retime")
    for candidate in result["review_candidates"]:
        candidate["timeline_item_id"] = identities[candidate["timeline_item_id"]]
    for grade in result["grade_readback"]:
        grade["id"] = identities[grade["id"]]
    return result


async def create_music_version(call, workspace: Path, plan_path: str, approved_sha: str) -> dict:
    parent, plan, receipt = load_job(workspace, plan_path, approved_sha)
    rhythm = rhythm_artifacts(parent, approved_sha)
    state = final_state(parent, approved_sha)
    if (state["final_status"] not in {"completed", "rendered_pending_review"}
            or state["final_audio_mode"] not in {"picture_only", "prepared_music"}):
        raise ValueError("new music version requires an exported picture; inspect unfinished exports first")
    checked = checked_picture(parent, receipt)
    if checked is None:
        raise ValueError("finish the original picture check before making a music version")
    before = await inspect_live(call, receipt)
    expected = [{"transform": row["picture_repair"]["transform_after"],
                 "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]
    if before[2] != expected:
        raise ValueError("original picture changed; check its current frames first")
    parent_audio = await final_audio_binding(call, parent, receipt, approved_sha, state["final_audio_mode"], before[0])
    audio_bindings = await read_audio_bindings(call, parent_audio)
    settings = (await call("project_manager", "project_settings_snapshot"))["settings"]
    grades = grade_picture(await read_grades(call, before[1]))
    parent_preview = preview_state(parent, receipt, approved_sha)
    from scripts.openmontage_retime_effects import review_frame_counts
    effect_count, speed_total = review_frame_counts(receipt)
    speed_count = speed_total - 3 * len(receipt.get('retime_variant', {}).get('curves', []))
    if (parent_preview["picture_check_status"] != "verified_existing"
            or len(parent_preview["picture_frames"]) != len(plan["shots"]) * 3 + effect_count + speed_count):
        raise ValueError("original comparison frames are not current; inspect its picture first")
    comparisons = comparison_state(parent, receipt, approved_sha)["style_comparison_frames"]
    if (receipt.get("style_variant") and not receipt.get("effects_variant") and
            (not receipt.get("retime_variant") or receipt['retime_variant'].get('reference_style_baseline'))
            and [row["path"] for row in comparisons] != [row["path"] for row in parent_preview["picture_frames"]]):
        raise ValueError("original reference comparisons are not current; inspect its picture first")
    child = workspace / "work" / ("openmontage-app-" + uuid.uuid4().hex)
    child.mkdir()
    write_json(child / "assembly-plan.json", plan)
    for name in ARTIFACTS:
        path = parent / (name + ".json")
        if path.is_file():
            write_json(child / path.name, json.loads(path.read_text()))
    operation = {"status": "execution_started", "job_id": child.name, "plan_sha256": approved_sha,
        "parent_job_id": parent.name, "parent_plan_path": plan_path,
        "receipt_path": str(child / "music-version-operation.json"), "final_film": False,
        "picture_approval_inherited": False, "audio_review": "audio_not_reviewed",
        "parent_audio": parent_audio, "parent_audio_bindings": audio_bindings}
    def save():
        write_json(child / "music-version-operation.json", operation)
        write_json(child / "execution-attempt.json", operation)
    save()
    try:
        backup = child / "BeforeMusicVersion.drp"
        await call("project_manager", "save")
        await call("project_manager", "export_project", {"name": receipt["project"]["name"],
            "path": str(backup), "with_stills_and_luts": True})
        if not backup.is_file() or backup.stat().st_size == 0:
            raise ValueError("recoverable pre-version project export is missing")
        operation["project_backup"] = str(backup)
        if await inspect_live(call, receipt) != before or final_state(parent, approved_sha) != state:
            raise ValueError("original changed before timeline duplication")
        if (await final_audio_binding(call, parent, receipt, approved_sha, state["final_audio_mode"], before[0]) != parent_audio
                or await read_audio_bindings(call, parent_audio) != audio_bindings):
            raise ValueError("original soundtrack changed before timeline duplication")
        name = "OpenMontage Music Version " + child.name[-12:]
        response = await call("timeline", "duplicate", {"name": name})
        operation["duplicate_response"] = response
        save()
        rows = (await call("timeline", "list"))["timelines"]
        matches = [row for row in rows if row["name"] == name]
        originals = [row for row in rows if row["id"] == before[0]["id"]]
        if (response.get("success") is not True or response.get("name") != name or len(matches) != 1
                or len(originals) != 1 or matches[0]["id"] == before[0]["id"]):
            raise ValueError("new native timeline could not be uniquely identified; do not repeat the operation")
        duplicate = matches[0]
        operation["working_timeline"] = duplicate
        save()
        await call("timeline", "set_current", {"index": duplicate["index"]})
        raw_items = (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"]
        parent_raw = receipt.get("effects_variant", {}).get("raw_timeline_items", receipt["timeline_items"])
        keys = ("name", "start", "end", "duration")
        if (len({item["id"] for item in raw_items}) != len(raw_items)
                or {item["id"] for item in raw_items} & {item["id"] for item in parent_raw}
                or [{k: item[k] for k in keys} for item in raw_items] != [{k: item[k] for k in keys} for item in parent_raw]):
            raise ValueError("new timeline did not preserve the original cut layout")
        indices = [row["item_index"] for row in before[1]] if receipt.get("effects_variant") else list(range(len(raw_items)))
        items = [raw_items[index] for index in indices]
        variant = deepcopy(receipt)
        for key in ("picture_check_receipt", "picture_preview", "project_export"):
            variant.pop(key, None)
        variant.update(source_timeline=originals[0], working_timeline=duplicate,
            timeline_items=items, project_export=str(backup),
            revision_parent={"job_id": parent.name, "plan_path": plan_path,
                "plan_sha256": approved_sha, "picture_frames": parent_preview["picture_frames"],
                "comparison_frames": comparisons, "geometry": before[2]})
        if receipt.get("style_variant"):
            variant["style_variant"] = rebound_style(receipt["style_variant"], receipt["timeline_items"], items)
        if receipt.get("effects_variant"):
            variant["effects_variant"] = rebound_effects(receipt["effects_variant"], receipt["timeline_items"], items, raw_items, operation)
        if receipt.get("retime_variant"):
            variant["retime_variant"] = rebound_retime(receipt["retime_variant"], receipt["timeline_items"], items, operation)
        current, candidates, geometry = await inspect_live(call, variant)
        if (geometry != before[2] or grade_picture(await read_grades(call, candidates)) != grades
                or (await call("project_manager", "project_settings_snapshot"))["settings"] != settings):
            raise ValueError("new version did not preserve the picture, grades or pipeline")
        copied_audio = await audio_tracks(call)
        copied_ids = [item["id"] for track in copied_audio for item in track["items"]]
        parent_ids = {item["id"] for track in parent_audio for item in track["items"]}
        if (audio_picture(copied_audio) != audio_picture(parent_audio)
                or len(set(copied_ids)) != len(copied_ids)
                or set(copied_ids) & (parent_ids | {item["id"] for item in parent_raw + raw_items})
                or await read_audio_bindings(call, copied_audio) != audio_bindings):
            raise ValueError("copied soundtrack source, trims or identities changed; nothing removed")
        if copied_ids:
            if (await call("timeline", "get_current"))["id"] != duplicate["id"]:
                raise ValueError("new timeline selection changed before removing its copied soundtrack")
            operation.update(copied_audio=copied_audio, soundtrack_removal="started")
            save()
            response = await call("timeline", "delete_clips", {"clip_ids": copied_ids, "ripple": False})
            operation.update(soundtrack_removal_response=response)
            save()
            if response.get("success") is not True:
                raise ValueError("copied soundtrack removal was not confirmed; do not repeat the operation")
        if any(track["items"] for track in await audio_tracks(call)):
            raise ValueError("copied soundtrack remains in the new version")
        if await inspect_live(call, variant) != (current, candidates, geometry):
            raise ValueError("new picture changed while removing its copied soundtrack")
        operation["soundtrack_removal"] = "verified_empty_child_audio"
        await call("timeline", "set_current", {"index": originals[0]["index"]})
        if (await inspect_live(call, receipt) != before or grade_picture(await read_grades(call, before[1])) != grades
                or await final_audio_binding(call, parent, receipt, approved_sha, state["final_audio_mode"], before[0]) != parent_audio
                or await read_audio_bindings(call, parent_audio) != audio_bindings):
            raise ValueError("original picture changed while creating the version")
        await call("timeline", "set_current", {"index": duplicate["index"]})
        if await inspect_live(call, variant) != (current, candidates, geometry):
            raise ValueError("new version selection changed")
        await call("project_manager", "save")
        operation.update(status="assembled_pending_audio_render", original_unchanged=True,
            picture_unchanged=True, requires_fresh_picture_review=True)
        save()
        copy_rhythm_artifacts(parent, child, approved_sha, rhythm)
        if receipt.get("effects_variant"):
            write_json(child / "effects-job-operation.json", {**operation,
                "status": "effects_variant_pending_review", "canonical_job_created": True,
                "effects_job_id": child.name, "effects_plan_path": str(child / "assembly-plan.json"),
                "binding_method": "native_timeline_duplicate_preserved_effects"})
        if receipt.get("retime_variant"):
            write_json(child / "retime-job-operation.json", {**operation,
                "status": "retime_variant_pending_review", "canonical_job_created": True,
                "retime_job_id": child.name, "retime_plan_path": str(child / "assembly-plan.json"),
                "retime_variant": variant["retime_variant"],
                "binding_method": "native_timeline_duplicate_preserved_retime"})
        write_json(child / "resolve-receipt.json", variant)
        return {"job_id": child.name, "plan_path": str(child / "assembly-plan.json"),
            "plan_sha256": approved_sha, "status": operation["status"], "working_timeline": duplicate,
            "parent_job_id": parent.name, "final_film": False}
    except BaseException as error:
        operation.update(status="execution_failed_requires_inspection", error=str(error), failure_message=str(error))
        save()
        raise


async def run_music_version(workspace: Path, plan_path: str, approved_sha: str) -> dict:
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            await call("resolve_control", "launch")
            return await create_music_version(call, workspace, plan_path, approved_sha)
