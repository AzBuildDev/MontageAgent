"""Inspect exact assembled sources before technical normalization.

This stage captures metadata, not a grade or visual approval. Source profiles
remain separate from independently validated CST recipes and HDR support.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import uuid

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from scripts.source_color_receipts import publish_json as write_json, read_object_with_sha
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import inspect_live, load_job
from scripts.openmontage_source_color import collect_source_color, classify_source_color, DOLBY_TARGET, SDR_TARGET
from scripts.openmontage_style import PIPELINE_KEYS, supported_pipeline

FORMAT = "openmontage-source-color-inspection-1"
MAX_RECEIPT_BYTES = 4 * 1024 * 1024
MAX_TOOL_RESPONSE_BYTES = 12 * 1024


def _tool_summary(state: dict, value: dict) -> dict:
    """Keep model-visible counts intact; full evidence stays in the hashed receipt."""
    groups = {}
    for row in value["sources"]:
        classification = row.get("classification", {})
        key = (row["status"], classification.get("profile"), row.get("reason"))
        if key not in groups:
            groups[key] = {"status": key[0], "profile": key[1], "source_count": 0,
                           "cut_count": 0, "cut_indices_sample": []}
            if key[2] is not None:
                groups[key]["reason"] = key[2][:160]
                groups[key]["reason_truncated"] = len(key[2]) > 160
            if "normalization" in classification:
                groups[key]["normalization"] = classification["normalization"]
        group = groups[key]
        group["source_count"] += 1
        group["cut_count"] += len(row["cut_indices"])
        available = 12 - len(group["cut_indices_sample"])
        group["cut_indices_sample"].extend(row["cut_indices"][:available])
    summary = {key: value[key] for key in ("format", "status", "pipeline_status", "grade_applied",
               "cst_mapping_verified", "visual_verified", "snapshot_only")}
    summary.update(source_groups=list(groups.values())[:8], total_group_count=len(groups),
                   full_evidence_in_receipt=True)
    if "target_pipeline" in value:
        summary["target_pipeline"] = value["target_pipeline"]
        capabilities = value["dolby_capabilities"]
        summary["dolby_capabilities"] = {
            "analysis_method_exposed": capabilities["analysis_method_exposed"],
            "metadata_export_versions": capabilities["metadata_export_versions"],
            "related_preset_count": len(capabilities["related_presets"]),
        }
        if "hdr_project_target_verified" in value:
            summary["hdr_project_target_verified"] = value["hdr_project_target_verified"]
    result = {**state, "inspection": summary}
    while True:
        summary["omitted_group_count"] = len(groups) - len(summary["source_groups"])
        summary["omitted_source_count"] = len(value["sources"]) - sum(
            group["source_count"] for group in summary["source_groups"])
        for group in summary["source_groups"]:
            group["omitted_cut_index_count"] = group["cut_count"] - len(group["cut_indices_sample"])
        # Measure escaped, indented JSON too: MCP/CLI may pretty-print the result.
        if len(json.dumps(result, ensure_ascii=True, indent=2).encode()) <= MAX_TOOL_RESPONSE_BYTES:
            return result
        if not summary["source_groups"]:
            raise ValueError("source color tool summary exceeds response size limit")
        summary["source_groups"].pop()


async def _raw_pipeline(call) -> dict:
    settings = (await call("project_manager", "project_settings_snapshot"))["settings"]
    custom = (await call("timeline", "get_setting", {"name": "useCustomSettings"}))["settings"]
    return {**{key: settings.get(key) for key in PIPELINE_KEYS},
            "timeline_settings": {"useCustomSettings": custom}}


def _read_object(path: Path) -> dict:
    return read_object_with_sha(path, MAX_RECEIPT_BYTES)[0]


def inspection_target(plan: dict) -> str:
    return DOLBY_TARGET if plan.get("finishing_intent", {}).get("delivery") == "dolby_vision" else SDR_TARGET


def _validate_dolby_capabilities(value: dict) -> None:
    keys = {"analysis_method_exposed", "metadata_export_versions", "related_presets", "project_settings"}
    project_keys = {"colorSpaceTimeline", "colorSpaceOutput", "hdrMasteringOn",
                    "hdrDolbyControlsOn", "hdrDolbyVersion", "hdrDolbyMasterDisplay"}
    if (not isinstance(value, dict) or set(value) != keys
            or type(value["analysis_method_exposed"]) is not bool
            or not isinstance(value["metadata_export_versions"], list)
            or value["metadata_export_versions"] !=
                [version for version in ("2.9", "4.0", "5.1") if version in value["metadata_export_versions"]]
            or not isinstance(value["related_presets"], list) or len(value["related_presets"]) > 512
            or any(not isinstance(name, str) or not 0 < len(name) <= 256 or "\0" in name
                   for name in value["related_presets"])
            or value["related_presets"] != sorted(set(value["related_presets"]))
            or not isinstance(value["project_settings"], dict) or set(value["project_settings"]) != project_keys
            or any(label is not None and (not isinstance(label, str) or len(label) > 128 or "\0" in label)
                   for label in value["project_settings"].values())):
        raise ValueError("invalid native Dolby delivery capability snapshot")


def _hdr_project_target_verified(pipeline: dict, capabilities: dict) -> bool:
    from scripts.resolve_official_actions import HDR_PROBE_SETTINGS
    readback = capabilities["project_settings"]
    return (pipeline.get("timeline_settings") == {"useCustomSettings": "0"}
            and all(pipeline.get(key) == value for key, value in HDR_PROBE_SETTINGS.items() if key in PIPELINE_KEYS)
            and all(HDR_PROBE_SETTINGS.get(key) == value for key, value in readback.items()))


def inspection_state(job: Path, approved_sha: str, *, target_pipeline: str = SDR_TARGET) -> dict:
    """Canonical disk readback describes a snapshot, never current live state."""
    empty = {"source_color_status": None, "source_color_receipt_path": None,
             "source_color_known_count": None, "source_color_total_count": None,
             "source_color_blockers": None}
    pointer = job / "source-color-current.json"
    if not pointer.exists() and not pointer.is_symlink():
        return empty
    saved = _read_object(pointer)
    path = Path(saved.get("receipt_path", ""))
    if (not path.is_absolute() or path.parent.resolve() != job.resolve()
            or not path.name.startswith("source-color-inspection-") or path.suffix != ".json"):
        raise ValueError("source color inspection must remain in its job")
    value, digest = read_object_with_sha(path, MAX_RECEIPT_BYTES)
    if (digest != saved.get("receipt_sha256")
            or value.get("format") != FORMAT or value.get("job_id") != job.name
            or value.get("plan_sha256") != approved_sha
            or value.get("target_pipeline", SDR_TARGET) != target_pipeline
            or (target_pipeline == DOLBY_TARGET and value.get("pipeline_status") != "hdr_pipeline_requires_native_verification")
            or value.get("status") != "metadata_inspected_pending_normalization"
            or value.get("grade_applied") is not False or value.get("cst_mapping_verified") is not False
            or value.get("visual_verified") is not False or value.get("snapshot_only") is not True
            or not isinstance(value.get("sources"), list) or not value["sources"]
            or not isinstance(value.get("blockers"), list)):
        raise ValueError("source color inspection binding or status changed")
    if target_pipeline == DOLBY_TARGET:
        _validate_dolby_capabilities(value.get("dolby_capabilities"))
        if "hdr_project_target_verified" in value:
            if (type(value["hdr_project_target_verified"]) is not bool or
                    value["hdr_project_target_verified"] != _hdr_project_target_verified(
                        value["pipeline"], value["dolby_capabilities"])):
                raise ValueError("HDR project target evidence changed")
    known = 0
    for row in value["sources"]:
        if (not isinstance(row, dict) or row.get("status") not in {"profile_identified", "needs_evidence"}
                or not isinstance(row.get("evidence"), dict)
                or not isinstance(row["evidence"].get("fingerprint"), dict)):
            raise ValueError("invalid source color inspection row")
        if row["status"] == "profile_identified":
            expected = classify_source_color(row["evidence"], target_pipeline=target_pipeline,
                                            current_fingerprint=row["evidence"].get("fingerprint"))
            if row.get("classification") != expected:
                raise ValueError("source color classification changed")
            known += 1
    return {"source_color_status": value["status"], "source_color_receipt_path": str(path),
            "source_color_known_count": known, "source_color_total_count": len(value["sources"]),
            "source_color_blockers": value["blockers"]}


async def _native_sources(call, candidates: list[dict], shots: list[dict]) -> list[dict]:
    if len(candidates) != len(shots) or not shots:
        raise ValueError("source color inspection requires all exact job cuts")
    rows = []
    for index, (candidate, shot) in enumerate(zip(candidates, shots)):
        locator = {"track_type": "video", "track_index": 1,
                   "item_index": candidate.get("item_index", index)}
        identity = await call("timeline_item", "get_unique_id", locator)
        media = await call("timeline_item", "get_media_pool_item", locator)
        if (identity.get("id") != candidate["timeline_item_id"]
                or media.get("id") != candidate["media_pool_item_id"]):
            raise ValueError("source color clip identity changed")
        props = (await call("media_pool_item", "get_clip_property", {"clip_id": media["id"]}))["properties"]
        source = Path(shot["source_path"])
        if (not source.is_absolute() or not isinstance(props.get("File Path"), str)
                or Path(props["File Path"]).resolve() != source.resolve()):
            raise ValueError("source color media path changed")
        rows.append({"cut_index": index + 1, "timeline_item_id": identity["id"],
                     "media_pool_item_id": media["id"], "source_path": str(source),
                     "native": {key: props[key] for key in ("Input Color Space", "Input Gamma") if key in props}})
    return rows


async def inspect_source_color(call, workspace: Path, job: Path, plan: dict,
                               receipt: dict, approved_sha: str, *, collector=collect_source_color) -> dict:
    before = await inspect_live(call, receipt)
    pipeline = await _raw_pipeline(call)
    native = await _native_sources(call, before[1], plan["shots"])
    target_pipeline = inspection_target(plan)
    blockers = ["CST recipes and native grade application require separate preparation and verification"]
    if target_pipeline == DOLBY_TARGET:
        dolby_capabilities = await call("capability", "dolby_delivery", {})
        _validate_dolby_capabilities(dolby_capabilities)
        pipeline_status = "hdr_pipeline_requires_native_verification"
        hdr_project_verified = _hdr_project_target_verified(pipeline, dolby_capabilities)
        if not hdr_project_verified:
            blockers.append("The observed project or timeline does not match the supported Rec.2020 PQ target")
        blockers.append("Per-source HDR mappings require native verification before grading")
        if not dolby_capabilities["analysis_method_exposed"] or "4.0" not in dolby_capabilities["metadata_export_versions"]:
            blockers.append("Native Dolby Vision analysis or 4.0 metadata export is unavailable")
    else:
        try:
            supported_pipeline(pipeline, pipeline.get("timeline_settings", {}))
            pipeline_status = "sdr_pipeline_observed"
        except ValueError:
            pipeline_status = "unsupported_pipeline"
            blockers.append("Current pipeline needs a separately verified color-managed or HDR normalization route")
    sources, by_binding = [], {}
    for row in native:
        binding = (row["source_path"], json.dumps(row["native"], sort_keys=True))
        if binding not in by_binding:
            try:
                evidence = await asyncio.to_thread(collector, row["source_path"], native=row["native"])
            except ValueError as exc:
                raise ValueError(f"source color inspection failed at cut {row['cut_index']} "
                                 f"({Path(row['source_path']).name}): {exc}") from exc
            record = {"evidence": evidence, "cut_indices": [], "status": "profile_identified"}
            try:
                record["classification"] = classify_source_color(
                    evidence, target_pipeline=target_pipeline, current_fingerprint=evidence["fingerprint"])
            except ValueError as exc:
                record.update(status="needs_evidence", reason=str(exc))
            by_binding[binding] = record
            sources.append(record)
        by_binding[binding]["cut_indices"].append(row["cut_index"])
        if (target_pipeline == DOLBY_TARGET
                and by_binding[binding]["evidence"]["fingerprint"]["sha256"]
                != plan["shots"][row["cut_index"] - 1].get("source_sha256")):
            raise ValueError(f"HDR source fingerprint differs from the assembly plan at cut {row['cut_index']}")
    if (await inspect_live(call, receipt) != before or await _raw_pipeline(call) != pipeline
            or await _native_sources(call, before[1], plan["shots"]) != native):
        raise ValueError("source color inspection changed while reading source metadata")
    if target_pipeline == DOLBY_TARGET and await call("capability", "dolby_delivery", {}) != dolby_capabilities:
        raise ValueError("native Dolby delivery capabilities changed during source preflight")
    if any(row["status"] == "needs_evidence" for row in sources):
        blockers.append("Some sources have missing or conflicting source color evidence")
    value = {"format": FORMAT, "job_id": job.name, "plan_sha256": approved_sha,
             "status": "metadata_inspected_pending_normalization", "pipeline": pipeline,
             "pipeline_status": pipeline_status, "review_timeline": before[0],
             "review_candidates": before[1], "review_geometry": before[2], "native_source_bindings": native,
             "sources": sources, "blockers": blockers, "grade_applied": False,
             "cst_mapping_verified": False, "visual_verified": False, "snapshot_only": True}
    if target_pipeline == DOLBY_TARGET:
        value["target_pipeline"] = target_pipeline
        value["dolby_capabilities"] = dolby_capabilities
        value["hdr_project_target_verified"] = hdr_project_verified
    pointer = job / "source-color-current.json"
    if pointer.is_symlink():
        raise ValueError("source color pointer must remain in the job")
    path = job / ("source-color-inspection-" + uuid.uuid4().hex + ".json")
    write_json(path, value)
    if path.stat().st_size > MAX_RECEIPT_BYTES:
        raise ValueError("source color inspection exceeds receipt size limit")
    written, digest = read_object_with_sha(path, MAX_RECEIPT_BYTES)
    if written != value:
        raise ValueError("source color inspection changed before pointer publication")
    write_json(pointer, {"receipt_path": str(path), "receipt_sha256": digest})
    return _tool_summary(inspection_state(job, approved_sha, target_pipeline=target_pipeline), value)


async def run_source_color_inspection(workspace: Path, plan_path: str, approved_sha: str) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, "inspect_source_color", {"plan_path": plan_path, "plan_sha256": approved_sha})
    if internal is not None:
        return internal
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await inspect_source_color(call, workspace, job, plan, receipt, approved_sha)
