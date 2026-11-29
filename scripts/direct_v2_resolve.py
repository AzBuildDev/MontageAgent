#!/usr/bin/env python3
"""Execute one reviewed direct-v2 cut through the user-scoped Resolve Pro MCP."""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

try:
    from scripts.candidate_geometry_plan import write_json
    from scripts.material_inventory import build_material_inventory
    from scripts.native_video_retrieval_v2 import sha256_file, validate_retrieval_v2_database_readonly
except ModuleNotFoundError:
    from candidate_geometry_plan import write_json
    from material_inventory import build_material_inventory
    from native_video_retrieval_v2 import sha256_file, validate_retrieval_v2_database_readonly


class DirectResolveError(ValueError):
    pass


def validate_cut_plan(plan: dict[str, Any], pointer_path: Path) -> list[dict[str, Any]]:
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    if plan.get("format") != "direct-v2-deepseek-cut-1" or plan.get("model") != "deepseek-flash":
        raise DirectResolveError("cut plan is not from the direct DeepSeek route")
    if pointer.get("database_sha256") != plan.get("database_sha256"):
        raise DirectResolveError("cut plan is bound to a different Windows database")
    database = Path(pointer["database_path"])
    accepted = validate_retrieval_v2_database_readonly(
        database, contract=database.parent / "RETRIEVAL_V2_CONTRACT.json",
        expected_database_sha256=pointer["database_sha256"],
    )
    if not accepted["production_ready"]:
        raise DirectResolveError("cut plan requires an accepted Windows database")
    inventory = build_material_inventory(database, expected_sha256=accepted["database_sha256"])
    indexed = {
        (clip["clip_id"], segment["segment_index"]): (clip, segment)
        for clip in inventory["clips"] for segment in clip["segments"]
    }
    shots = plan.get("shots")
    if not isinstance(shots, list) or not shots:
        raise DirectResolveError("cut plan has no reviewed shots")
    record_end = 0.0
    identities: set[str] = set()
    for shot in shots:
        source = Path(shot["source_path"])
        candidate_id = shot.get("candidate_id", "")
        if not isinstance(candidate_id, str) or ":" not in candidate_id:
            raise DirectResolveError("cut shot has no Windows candidate identity")
        clip_id, segment_text = candidate_id.rsplit(":", 1)
        try:
            binding = indexed[(clip_id, int(segment_text))]
        except (KeyError, ValueError) as exc:
            raise DirectResolveError("cut shot is not a current Windows segment") from exc
        clip, segment = binding
        if (shot["source_sha256"] != clip["source_sha256"]
                or not source.as_posix().endswith("/" + clip["relative_path"])
                or not segment["start_seconds"] <= shot["source_in_seconds"]
                < shot["source_out_seconds"] <= segment["end_seconds"]):
            raise DirectResolveError("cut shot differs from current Windows source evidence")
        if not source.is_file() or sha256_file(source) != shot["source_sha256"]:
            raise DirectResolveError(f"source media changed: {source}")
        if shot["source_sha256"] in identities:
            raise DirectResolveError("direct cut repeats a source clip")
        identities.add(shot["source_sha256"])
        values = [shot[key] for key in (
            "source_in_seconds", "source_out_seconds", "record_in_seconds", "record_out_seconds"
        )]
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
               for value in values):
            raise DirectResolveError("cut contains non-finite time")
        source_in, source_out, record_in, record_out = values
        if source_in < 0 or source_out <= source_in or abs(record_in - record_end) > 1e-5:
            raise DirectResolveError("cut has invalid source range or record gap")
        if abs((record_out - record_in) - (source_out - source_in)) > 1e-5:
            raise DirectResolveError("cut source and record durations differ")
        record_end = record_out
    if abs(record_end - plan["duration_seconds"]) > 1e-5:
        raise DirectResolveError("cut duration does not match the shots")
    return shots


def source_frames(shot: dict[str, Any], fps: float) -> tuple[int, int]:
    if not math.isfinite(fps) or fps <= 0:
        raise DirectResolveError("Resolve source frame rate is invalid")
    start = math.ceil(shot["source_in_seconds"] * fps - 1e-6)
    end = math.ceil(shot["source_out_seconds"] * fps - 1e-6)
    if end <= start:
        raise DirectResolveError("reviewed cut became empty at source frame rate")
    return start, end


def _tool_json(result: Any) -> dict[str, Any]:
    blocks = [block.text for block in result.content if block.type == "text"]
    if result.isError or len(blocks) != 1:
        raise DirectResolveError("Resolve MCP returned an error or non-JSON result")
    value = json.loads(blocks[0])
    if not isinstance(value, dict) or value.get("success") is False or "error" in value:
        raise DirectResolveError(f"Resolve rejected operation: {value}")
    return value


def _server_from_config(config_path: Path) -> StdioServerParameters:
    raise DirectResolveError('旧 MCP 已停用；请使用 Blackmagic 官方连接。')


def verify_assembly_frames(shots: list[dict[str, Any]], media: dict[str, dict[str, Any]],
                           structure: dict[str, Any], timeline_fps: float,
                           native_ranges: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    if len(structure["tracks"]["video"]["tracks"]) != 1:
        raise DirectResolveError("assembly has unexpected video tracks")
    items = [item for track in structure["tracks"]["video"]["tracks"] for item in track["items"]]
    if len(items) != len(shots):
        raise DirectResolveError("assembly has unexpected video items")
    items.sort(key=lambda item: item["start"])
    if any(left["end"] != right["start"] for left, right in zip(items, items[1:])):
        raise DirectResolveError("assembly has a gap or overlap")
    if items[0]["start"] != structure["start_frame"] or items[-1]["end"] != structure["end_frame"]:
        raise DirectResolveError("assembly start or ending differs from item coverage")
    qc = []
    for index, (shot, item) in enumerate(zip(shots, items)):
        row = media[shot["source_path"]]
        start, end = source_frames(shot, float(row["fps"]))
        if item["media_pool_item_id"] != row["id"] or item["source_start"] != start:
            raise DirectResolveError("assembled item source identity/range differs from plan")
        # Vendor structure source_end is derived from timeline duration. Native
        # Resolve 21.1 getters return the actual half-open source range.
        if native_ranges is not None:
            actual = native_ranges[index]
            # Resolve 21.1 clamps GetSourceEndFrame to the last available
            # frame index when the item reaches EOF. The half-open ending
            # still equals Frames: prove it with zero remaining handle and
            # the exact same-rate timeline duration, not a one-frame tolerance.
            eof_end = (end == int(row.get("frames", -1))
                       and actual["source_end"] == end - 1
                       and actual.get("right_offset") == 0
                       and abs(float(row["fps"]) - timeline_fps) < 1e-6
                       and item["duration"] == end - start)
            if (actual["timeline_item_id"] != item["timeline_item_id"]
                    or actual["source_start"] != start
                    or (actual["source_end"] != end and not eof_end)):
                raise DirectResolveError("native assembled source range differs from plan")
        elif abs(float(row["fps"]) - timeline_fps) >= 1e-6:
            raise DirectResolveError("mixed-FPS assembly needs native source range readback")
        if abs(float(row["fps"]) - timeline_fps) < 1e-6 and item["source_end"] != end:
            raise DirectResolveError("assembled item source end differs from plan")
        expected_duration = (end - start) * timeline_fps / float(row["fps"])
        if abs(item["duration"] - expected_duration) > 1:
            raise DirectResolveError("assembled item duration differs from frame binding")
        qc.append({"timeline_item_id": item["timeline_item_id"], "source_start": start,
                   "source_end": end, "actual_duration_frames": item["duration"]})
    return qc


def native_ranges_from_structure(structure: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tracks = structure["tracks"]["video"]["tracks"]
    if len(tracks) != 1 or tracks[0]["track_index"] != 1:
        raise DirectResolveError("assembly has unexpected video tracks")
    rows = sorted(tracks[0]["items"], key=lambda row: row["start"])
    if len(rows) != len(items):
        raise DirectResolveError("native source readback has unexpected video items")
    native_ranges = []
    for row, item in zip(rows, items, strict=True):
        if (row["timeline_item_id"], row["start"], row["end"]) != (item["id"], item["start"], item["end"]):
            raise DirectResolveError("native source readback disagrees with timeline item identity or range")
        if any(type(row.get(field)) is not int
               for field in ("source_start", "native_source_end", "right_offset")):
            raise DirectResolveError("assembly source snapshot lacks exact native source frames")
        native_ranges.append({"timeline_item_id": row["timeline_item_id"], "source_start": row["source_start"],
                              "source_end": row["native_source_end"], "right_offset": row["right_offset"]})
    return native_ranges


async def execute_cut(
    plan: dict[str, Any], *, pointer_path: Path, config_path: Path,
    project_name: str, output_root: Path,
) -> dict[str, Any]:
    shots = validate_cut_plan(plan, pointer_path)
    return await execute_shots(
        shots, config_path=config_path, project_name=project_name,
        output_root=output_root,
        source_timeline_name="Hokkaido Direct Source",
        work_timeline_name="Hokkaido Direct Cut",
    )


async def previous_resolve_context(call) -> tuple[dict | None, dict | None, dict]:
    """An empty project/project-manager screen is a valid new-edit starting point."""
    snapshot = await call("project_manager", "probe_project_lifecycle")
    project = await call("project_manager", "get_current") if snapshot["current_project"] is not None else None
    timeline = None
    if project is not None and (await call("timeline", "list"))["timelines"]:
        timeline = await call("timeline", "get_current")
    return project, timeline, {"projects": snapshot["projects"]}


async def initialize_new_sdr_project(call, project: dict) -> dict:
    """Establish the technical target only on the just-created empty project."""
    from scripts.openmontage_style import PIPELINE_KEYS
    if (not project.get("id") or not str(project.get("name", "")).startswith("_mcp_")
            or await call("project_manager", "get_current") != project
            or (await call("timeline", "list"))["timelines"]
            or (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]):
        raise DirectResolveError("SDR initialization requires the exact new empty test project")
    before = (await call("project_manager", "project_settings_snapshot"))["settings"]
    requested = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 Gamma 2.4",
                 "colorSpaceOutput": "Rec.709 Gamma 2.4", "separateColorSpaceAndGamma": "0",
                 "isAutoColorManage": "0", "hdrMasteringOn": "0", "hdrDolbyControlsOn": "0",
                 "hdr10PlusControlsOn": "0"}
    changes = {k: v for k, v in requested.items() if before.get(k) != v}
    if (await call("project_manager", "get_current") != project
            or (await call("timeline", "list"))["timelines"]
            or (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]):
        raise DirectResolveError("new project changed before SDR settings write")
    written = (await call("project_manager", "safe_set_project_settings",
                          {"settings": changes, "restore": False, "expected_project_id": project["id"],
                           "require_empty_project": True})) if changes else {"success": True, "results": {}}
    after = (await call("project_manager", "project_settings_snapshot"))["settings"]
    if (written.get("success") is not True or any(after.get(k) != v for k, v in requested.items())
            or any(after.get(k) not in (None, "", "Gamma 2.4")
                   for k in ("colorSpaceTimelineGamma", "colorSpaceOutputGamma"))
            or await call("project_manager", "get_current") != project):
        raise DirectResolveError("new project SDR settings failed exact native readback; inspect retained project")
    return {"format": "openmontage-new-project-sdr-1", "project": project,
            "before": {k: before.get(k) for k in PIPELINE_KEYS}, "requested": requested,
            "readback": {k: after.get(k) for k in PIPELINE_KEYS}, "native_write": written}


async def initialize_new_dolby_project(call, project: dict) -> dict:
    """Set the native PQ working space before any source or timeline exists."""
    from scripts.resolve_official_actions import HDR_PROBE_SETTINGS

    if (not project.get("id") or not str(project.get("name", "")).startswith("_mcp_OpenMontage_")
            or (await call("timeline", "list"))["timelines"]
            or (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]):
        raise DirectResolveError("Dolby Vision initialization requires the owned empty production project")
    initial = await call("project_manager", "project_settings_snapshot")
    if initial["project"] != project:
        raise DirectResolveError("Dolby Vision project identity changed before settings")
    before = {key:initial["settings"].get(key) for key in HDR_PROBE_SETTINGS}
    requested = dict(HDR_PROBE_SETTINGS)
    writes = {}
    for key,value in requested.items():
        # Preserve the order verified by the native HDR diagnostic. Earlier
        # setters can modify later defaults, so check each value fresh.
        observed = await call("project_manager", "project_settings_snapshot")
        if observed["project"] != project:
            raise DirectResolveError("Dolby Vision project changed during initialization")
        if observed["settings"].get(key) == value:
            continue
        result = await call("project_manager", "safe_set_project_settings", {
            "settings":{key:value},"restore":False,"expected_project_id":project["id"],
            "require_empty_project":True})
        if result.get("success") is not True or result["results"][key]["readback"] != value:
            raise DirectResolveError("Dolby Vision setting did not roundtrip")
        writes[key] = result["results"][key]
    final = await call("project_manager", "project_settings_snapshot")
    after = {key:final["settings"].get(key) for key in requested}
    if final["project"] != project or after != requested:
        raise DirectResolveError("Dolby Vision settings failed exact native readback")
    return {"format":"openmontage-new-project-dolby-1","project":project,"before":before,
            "requested":requested,"readback":after,"native_writes":writes,
            "input_mapping_verified":False,"grade_applied":False}


PRODUCTION_FRAME_RATES = frozenset(("source", "23.976", "24", "25", "29.97", "30", "50", "59.94", "60"))


async def execute_shots(
    shots: list[dict[str, Any]], *, config_path: Path,
    project_name: str, output_root: Path,
    source_timeline_name: str, work_timeline_name: str,
    match_source_frame_rate: bool = False,
    timeline_frame_rate: str = "source",
    source_clock_validation: dict | None = None,
    initialize_sdr_pipeline: bool = False,
    initialize_dolby_pipeline: bool = False,
) -> dict[str, Any]:
    """Assemble prevalidated source ranges in a new project and duplicate timeline."""
    if not shots:
        raise DirectResolveError("reviewed shot list is empty")
    if not isinstance(timeline_frame_rate, str) or timeline_frame_rate not in PRODUCTION_FRAME_RATES:
        raise DirectResolveError("unsupported requested timeline frame rate")
    if source_clock_validation is not None:
        from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
        if source_clock_validation != SOURCE_CLOCK_POLICY:
            raise DirectResolveError("unknown source clock validation policy")
    if not project_name.startswith("_mcp_"):
        raise DirectResolveError("new local project name must start with _mcp_")
    output_root = output_root.resolve()
    export_path = output_root / f"{project_name}.drp"
    if export_path.exists():
        raise DirectResolveError("target DRP already exists; refusing to overwrite")
    output_root.mkdir(parents=True, exist_ok=True)
    async def assemble(call):
        await call("resolve_control", "launch")
        previous_project, previous_timeline, existing = await previous_resolve_context(call)
        if project_name in existing.get("projects", []):
            raise DirectResolveError("target Resolve project already exists; refusing to overwrite")
        await call("project_manager", "safe_project_create", {"name": project_name})
        current_project = await call("project_manager", "get_current")
        if current_project.get("name") != project_name:
            await call("project_manager", "load", {"name": project_name})
            current_project = await call("project_manager", "get_current")
        if current_project.get("name") != project_name:
            raise DirectResolveError("new Resolve project was not selected")
        pipeline_initialization = None
        if initialize_dolby_pipeline:
            pipeline_initialization = await initialize_new_dolby_project(call, current_project)
            write_json(output_root / "new-project-dolby-initialization.json", pipeline_initialization)
        elif initialize_sdr_pipeline:
            pipeline_initialization = await initialize_new_sdr_project(call, current_project)
            write_json(output_root / "new-project-sdr-initialization.json", pipeline_initialization)
        media_paths = list(dict.fromkeys(shot["source_path"] for shot in shots))
        imported = await call("media_pool", "safe_import_media", {"paths": media_paths})
        media = await call("media_pool", "phase18a_inventory_snapshot")
        by_path = {row["file_path"]: row for row in media["clips"] if row["file_path"]}
        if not set(media_paths) <= set(by_path):
            raise DirectResolveError(f"Resolve did not import all selected source media: {imported}")
        if match_source_frame_rate or timeline_frame_rate != "source":
            fps = float(by_path[shots[0]["source_path"]]["fps"] if timeline_frame_rate == "source" else timeline_frame_rate)
            if not math.isfinite(fps) or fps <= 0:
                raise DirectResolveError("source FPS is invalid")
            await call("project_manager", "safe_set_project_settings", {
                "settings": {"timelineFrameRate": str(fps) if timeline_frame_rate == "source" else timeline_frame_rate,
                             "timelineResolutionWidth": "1920",
                             "timelineResolutionHeight": "1080"},
                "restore": False,
            })

        def clip_info(shot: dict[str, Any], record_frame: int) -> dict[str, Any]:
            row = by_path[shot["source_path"]]
            start, end = source_frames(shot, float(row["fps"]))
            if end > int(row["frames"]):
                raise DirectResolveError("cut reaches beyond Resolve media-pool source length")
            return {"media_pool_item_id": row["id"], "start_frame": start,
                    "end_frame": end, "record_frame": record_frame,
                    "track_index": 1, "media_type": 1}

        source = await call("media_pool", "create_timeline_from_clips", {
            "name": source_timeline_name,
            "if_exists": "fail",
            "clip_infos": [clip_info(shots[0], 0)],
        })
        timelines = await call("timeline", "list")
        source_rows = [row for row in timelines["timelines"] if row["name"] == source_timeline_name]
        if len(source_rows) != 1 or source_rows[0]["id"] != source["id"]:
            raise DirectResolveError("source timeline identity was not read back")
        await call("timeline", "set_current", {"index": source_rows[0]["index"]})
        source_items = await call("timeline", "get_items", {"track_type": "video", "index": 1})
        if len(source_items["items"]) != 1:
            raise DirectResolveError("source timeline did not contain exactly the first shot")
        await call("timeline", "duplicate", {"name": work_timeline_name})
        timeline_rows = (await call("timeline", "list"))["timelines"]
        work_rows = [row for row in timeline_rows if row["name"] == work_timeline_name]
        if len(work_rows) != 1 or work_rows[0]["id"] == source_rows[0]["id"]:
            raise DirectResolveError("working timeline duplicate is missing or aliases source")
        await call("timeline", "set_current", {"index": work_rows[0]["index"]})
        work_current = await call("timeline", "get_current")
        if work_current["id"] != work_rows[0]["id"]:
            raise DirectResolveError("working duplicate is not current")
        timeline_fps = float((await call("timeline", "get_setting", {"name": "timelineFrameRate"}))["settings"])
        if timeline_frame_rate != "source":
            from scripts.openmontage_source_clock import native_rate
            if native_rate(timeline_fps) != native_rate(timeline_frame_rate):
                raise DirectResolveError("Resolve did not retain the requested timeline frame rate")
        appended = []
        for shot in shots[1:]:
            current = await call("timeline", "get_current")
            relative_record_frame = current["end_frame"] - current["start_frame"]
            response = await call("media_pool", "append_to_timeline", {
                "clip_infos": [clip_info(shot, relative_record_frame)]
            })
            if response.get("count") != 1 or response.get("verified_operation", {}).get("status") == "contradicted":
                raise DirectResolveError("Resolve append readback did not verify exactly one shot")
            appended.append(response)
        work_items = await call("timeline", "get_items", {"track_type": "video", "index": 1})
        items = sorted(work_items["items"], key=lambda row: row["start"])
        if len(items) != len(shots):
            raise DirectResolveError("working timeline shot count differs from reviewed plan")
        if any(left["end"] != right["start"] for left, right in zip(items, items[1:])):
            raise DirectResolveError("working timeline has a gap or overlap")
        # Actual frame bindings, not just names/counts, must match each selected source.
        structure = await call("timeline", "probe_timeline_structure")
        clock_proof = None
        if source_clock_validation is not None:
            from scripts.openmontage_source_clock import capture_source_clock
            native_ranges = native_ranges_from_structure(structure, items)
            frame_qc, clock_proof = await capture_source_clock(call, output_root, shots, by_path,
                structure, timeline_fps, native_ranges)
        else:
            native_ranges = []
            for index in range(len(items)):
                locator = {"track_type": "video", "track_index": 1, "item_index": index}
                identity = await call("timeline_item", "get_unique_id", locator)
                start = await call("timeline_item", "get_source_start_frame", locator)
                end = await call("timeline_item", "get_source_end_frame", locator)
                right = await call("timeline_item", "get_right_offset", locator)
                native_ranges.append({"timeline_item_id": identity["id"],
                                      "source_start": start["frame"], "source_end": end["frame"],
                                      "right_offset": right["offset"]})
            frame_qc = verify_assembly_frames(shots, by_path, structure, timeline_fps, native_ranges)
        await call("timeline", "set_current", {"index": source_rows[0]["index"]})
        source_after = await call("timeline", "get_items", {"track_type": "video", "index": 1})
        if source_after != source_items:
            raise DirectResolveError("source timeline changed during direct edit")
        await call("timeline", "set_current", {"index": work_rows[0]["index"]})
        await call("project_manager", "save")
        receipt = {
            "status": "assembled_pending_export", "project": current_project,
            "previous_project": previous_project,
            "previous_timeline": previous_timeline,
            "source_timeline": source_rows[0], "working_timeline": work_rows[0],
            "shots": shots, "timeline_items": items,
            "append_count": len(appended), "project_export": None,
            "timeline_fps": timeline_fps, "frame_qc": frame_qc,
            "native_source_ranges": native_ranges,
        }
        if clock_proof is not None:
            receipt["source_clock_validation"] = clock_proof
        if pipeline_initialization is not None:
            key = "dolby_pipeline_initialization" if initialize_dolby_pipeline else "sdr_pipeline_initialization"
            receipt[key] = pipeline_initialization
        write_json(output_root / "resolve-receipt.json", receipt)
        await call("project_manager", "export_project", {
            "name": project_name, "path": str(export_path), "with_stills_and_luts": False,
        })
        if not export_path.is_file():
            raise DirectResolveError("Resolve reported export success but DRP is missing")
        receipt["status"] = "assembled_pending_human_confirmation"
        receipt["project_export"] = str(export_path)
        receipt["editing_authorized"] = False
        receipt["human_confirmation_required"] = True
        write_json(output_root / "resolve-receipt.json", receipt)
        return receipt

    from scripts.resolve_internal_transport import native_business_call
    internal_call = native_business_call()
    if internal_call is not None:
        return await assemble(internal_call)
    server = _server_from_config(config_path)
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await assemble(call)


async def finalize_existing(
    plan: dict[str, Any], *, pointer_path: Path, config_path: Path,
    project_name: str, output_root: Path,
) -> dict[str, Any]:
    """Finish an already assembled project without creating or appending again."""
    shots = validate_cut_plan(plan, pointer_path)
    output_root = output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    async with stdio_client(_server_from_config(config_path)) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()

            async def call(tool: str, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))

            await call("resolve_control", "launch")
            project = await call("project_manager", "get_current")
            if project.get("name") != project_name:
                raise DirectResolveError("finalize requires the exact existing project to be current")
            timelines = (await call("timeline", "list"))["timelines"]
            source = next((row for row in timelines if row["name"] == "Hokkaido Direct Source"), None)
            work = next((row for row in timelines if row["name"] == "Hokkaido Direct Cut"), None)
            if source is None or work is None or source["id"] == work["id"]:
                raise DirectResolveError("source/working timeline identity is missing")
            await call("timeline", "set_current", {"index": source["index"]})
            source_items = (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"]
            if len(source_items) != 1 or source_items[0]["name"] != Path(shots[0]["source_path"]).name:
                raise DirectResolveError("source timeline is not the expected unchanged first shot")
            await call("timeline", "set_current", {"index": work["index"]})
            items = sorted((await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"], key=lambda row: row["start"])
            if [item["name"] for item in items] != [Path(shot["source_path"]).name for shot in shots]:
                raise DirectResolveError("working timeline does not match reviewed shot order")
            if any(left["end"] != right["start"] for left, right in zip(items, items[1:])):
                raise DirectResolveError("working timeline has a gap or overlap")
            await call("project_manager", "save")
            export_path = output_root / f"{project_name}.drp"
            await call("project_manager", "export_project", {
                "name": project_name, "path": str(export_path), "with_stills_and_luts": False,
            })
            if not export_path.is_file():
                raise DirectResolveError("Resolve did not create the DRP")
            receipt = {
                "status": "assembled_verified", "project": project,
                "source_timeline": source, "working_timeline": work,
                "shots": shots, "timeline_items": items,
                "project_export": str(export_path),
            }
            write_json(output_root / "resolve-receipt.json", receipt)
            return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--pointer", type=Path, required=True)
    parser.add_argument("--mcp-config", type=Path, required=True)
    parser.add_argument("--project-name", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--finalize-existing", action="store_true")
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    operation = finalize_existing if args.finalize_existing else execute_cut
    receipt = asyncio.run(operation(
        plan, pointer_path=args.pointer, config_path=args.mcp_config,
        project_name=args.project_name, output_root=args.output_root,
    ))
    print(json.dumps({"project": receipt["project"]["name"],
                      "timeline": receipt["working_timeline"]["name"],
                      "shots": len(receipt["timeline_items"]),
                      "export": receipt["project_export"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
