"""Job-bound technical-color preparation. No Resolve mutations or implicit approvals."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import uuid

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from scripts.source_color_receipts import publish_json as write_json, read_object_with_sha
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import checked_picture, inspect_live, load_job
from scripts.openmontage_source_color import SDR_TARGET, _fingerprint, classify_source_color, collect_source_color
from scripts.openmontage_source_color_job import _native_sources, _raw_pipeline, _read_object, inspection_state
from scripts.openmontage_style import read_grades, supported_pipeline
from scripts.source_color_registry import (
    DJI_MAVIC_4_PRO_DLOG, TECHNICAL_LOOK, resolve_source_color_template, technical_source_recipe, verified_dji_lut,
)

FORMAT = "openmontage-source-color-preparation-1"
READY = "source_color_prepared_pending_execution"
BLOCKED = "source_color_preparation_blocked"



def load_inspection(job: Path, approved_sha: str, path: str) -> tuple[dict, str]:
    state = inspection_state(job, approved_sha)
    if state["source_color_receipt_path"] != path:
        raise ValueError("prepare requires the current exact source color inspection receipt")
    receipt_path = Path(path)
    value, digest = read_object_with_sha(receipt_path)
    pointer = _read_object(job / "source-color-current.json")
    if pointer.get("receipt_path") != path or pointer.get("receipt_sha256") != digest:
        raise ValueError("source color inspection changed while loading")
    return value, digest


def validate_snapshot(value: dict, plan: dict) -> None:
    """A receipt checksum alone cannot establish source or cut coverage."""
    shots = plan["shots"]
    candidates, bindings = value.get("review_candidates"), value.get("native_source_bindings")
    geometry = value.get("review_geometry")
    if (not shots or not isinstance(candidates, list) or not isinstance(bindings, list)
            or not isinstance(geometry, list) or len(geometry) != len(shots)
            or len(candidates) != len(shots) or len(bindings) != len(shots)):
        raise ValueError("refresh source inspection with complete clip, source and geometry coverage")
    seen_items = set()
    for i, (candidate, binding, shot) in enumerate(zip(candidates, bindings, shots), 1):
        if not isinstance(candidate, dict) or not isinstance(binding, dict):
            raise ValueError("invalid source inspection binding")
        if (type(binding.get("cut_index")) is not int or binding["cut_index"] != i
                or binding.get("timeline_item_id") != candidate.get("timeline_item_id")
                or binding.get("media_pool_item_id") != candidate.get("media_pool_item_id")
                or binding.get("source_path") != shot.get("source_path")
                or not isinstance(binding.get("native"), dict)
                or any(not isinstance(binding.get(k), str) or not binding[k]
                       for k in ("source_path", "timeline_item_id", "media_pool_item_id"))
                or not Path(binding["source_path"]).is_absolute()
                or binding["timeline_item_id"] in seen_items):
            raise ValueError("source inspection clip/source binding changed")
        seen_items.add(binding["timeline_item_id"])
    covered, groups = [], set()
    rows = value.get("sources")
    if not isinstance(rows, list) or not rows:
        raise ValueError("source inspection has no evidence")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("evidence"), dict):
            raise ValueError("invalid source evidence row")
        e, cuts = row["evidence"], row.get("cut_indices")
        fp = e.get("fingerprint")
        if (not isinstance(fp, dict) or set(fp) != {"sha256", "size_bytes"}
                or not isinstance(fp["sha256"], str) or len(fp["sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in fp["sha256"])
                or type(fp["size_bytes"]) is not int or fp["size_bytes"] < 0
                or any(not isinstance(e.get(k), dict) for k in ("probe", "embedded", "native"))
                or not isinstance(e.get("source_path"), str)
                or not isinstance(cuts, list) or not cuts
                or any(type(c) is not int or not 1 <= c <= len(shots) for c in cuts)):
            raise ValueError("invalid source fingerprint, evidence or cut coverage")
        group = (e["source_path"], json.dumps(e["native"], sort_keys=True))
        if group in groups:
            raise ValueError("duplicated source/native evidence group")
        groups.add(group)
        for c in cuts:
            if e["source_path"] != bindings[c - 1]["source_path"] or e["native"] != bindings[c - 1]["native"]:
                raise ValueError("source evidence does not match its exact cuts")
        covered.extend(cuts)
        try:
            classification = classify_source_color(e, target_pipeline=SDR_TARGET, current_fingerprint=fp)
        except ValueError as exc:
            if (row.get("status") != "needs_evidence" or "classification" in row
                    or row.get("reason") != str(exc)):
                raise ValueError("unknown source classification was changed") from exc
        else:
            if (row.get("status") != "profile_identified" or row.get("classification") != classification
                    or "reason" in row):
                raise ValueError("source classification was changed")
    if sorted(covered) != list(range(1, len(shots) + 1)):
        raise ValueError("source inspection must cover every cut exactly once")
    try:
        supported_pipeline(value["pipeline"], value["pipeline"].get("timeline_settings", {}))
        expected = "sdr_pipeline_observed"
    except ValueError:
        expected = "unsupported_pipeline"
    if value.get("pipeline_status") != expected:
        raise ValueError("source inspection pipeline classification changed")


def preparation_state(job: Path, approved_sha: str) -> dict:
    empty = {"source_color_preparation_status": None, "source_color_preparation_path": None,
             "source_color_preparation_blockers": None}
    pointer = job / "source-color-preparation-current.json"
    if not pointer.exists() and not pointer.is_symlink():
        return empty
    saved = _read_object(pointer)
    path = Path(saved.get("receipt_path", ""))
    if (not path.is_absolute() or path.parent.resolve() != job.resolve()
            or not path.name.startswith("source-color-preparation-") or path.suffix != ".json"):
        raise ValueError("source color preparation must remain in its job")
    value, digest = read_object_with_sha(path)
    if (digest != saved.get("receipt_sha256") or value.get("format") != FORMAT
            or value.get("job_id") != job.name or value.get("plan_sha256") != approved_sha
            or value.get("status") not in {READY, BLOCKED}
            or value.get("grade_applied") is not False or value.get("visual_verified") is not False
            or not isinstance(value.get("blockers"), list)
            or (value["status"] == READY) != (value["blockers"] == [])):
        raise ValueError("source color preparation binding or status changed")
    # This is UI readback only; execution must revalidate all live inputs.
    return {"source_color_preparation_status": value["status"], "source_color_preparation_path": str(path),
            "source_color_preparation_blockers": sorted({b["code"] for b in value["blockers"]})}


async def prepare_source_color(call, workspace: Path, job: Path, plan: dict, receipt: dict,
                               approved_sha: str, inspection_path: str, *,
                               collector=collect_source_color, fingerprinter=_fingerprint,
                               resolver=resolve_source_color_template, publish=True, look=None,
                               inspection_output_root: Path | None = None) -> dict:
    if look not in (None, "natural_sdr", TECHNICAL_LOOK):
        raise ValueError("unsupported color look")
    snapshot, inspection_sha = load_inspection(job, approved_sha, inspection_path)
    validate_snapshot(snapshot, plan)
    # DJI uses a separately measured LUT. Publish the technical timeline first,
    # so a creative look cannot change the pixels used to verify the transform.
    if look == "natural_sdr" and any(row.get("classification", {}).get("profile") == DJI_MAVIC_4_PRO_DLOG
                                      for row in snapshot["sources"]):
        look = TECHNICAL_LOOK
    if look == "natural_sdr":
        from scripts.openmontage_natural_color import recipe
        resolver = recipe
    elif look == TECHNICAL_LOOK:
        resolver = technical_source_recipe
    if load_job(workspace, str(job / "assembly-plan.json"), approved_sha) != (job, plan, receipt):
        raise ValueError("source color preparation plan changed")
    before = await inspect_live(call, receipt,
        **({"evidence_root": inspection_output_root} if inspection_output_root is not None else {}))
    pipeline = await _raw_pipeline(call)
    native = await _native_sources(call, before[1], plan["shots"])
    if (before != (snapshot["review_timeline"], snapshot["review_candidates"], snapshot["review_geometry"])
            or pipeline != snapshot["pipeline"] or native != snapshot["native_source_bindings"]):
        raise ValueError("source inspection is stale; inspect the current timeline again")
    blockers = []
    if snapshot["pipeline_status"] == "unsupported_pipeline":
        blockers.append({"code": "unsupported_pipeline", "cut_indices": []})
    elif (any(pipeline.get(key) != "Rec.709 Gamma 2.4" for key in ("colorSpaceTimeline", "colorSpaceOutput"))
          or any(pipeline.get(key) not in (None, "", "Gamma 2.4")
                 for key in ("colorSpaceTimelineGamma", "colorSpaceOutputGamma"))):
        # Reference scene matching permits a broader SDR pipeline. A CST with
        # an explicit gamma-2.4 output needs an exactly matching target instead.
        blockers.append({"code": "technical_target_pipeline_unverified", "cut_indices": []})
    checked = checked_picture(job, receipt)
    if checked is None:
        blockers.append({"code": "picture_review_required", "cut_indices": []})
    else:
        expected = [{"transform": row["picture_repair"]["transform_after"],
                     "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]
        if before[2] != expected:
            raise ValueError("picture review geometry changed")
    grades = await read_grades(call, before[1])
    recipes, cuts, identities = {}, [], []
    for row in snapshot["sources"]:
        evidence = row["evidence"]
        fresh = await asyncio.to_thread(collector, evidence["source_path"], native=evidence["native"])
        if fresh != evidence:
            raise ValueError("source metadata or content changed; refresh inspection")
        fingerprint, identity = await asyncio.to_thread(fingerprinter, Path(evidence["source_path"]))
        if fingerprint != evidence["fingerprint"]:
            raise ValueError("source changed after collection")
        identities.append((evidence, identity))
        if row["status"] == "needs_evidence":
            blockers.append({"code": "source_profile_needs_evidence", "cut_indices": row["cut_indices"]})
            continue
        profile = row["classification"]["profile"]
        if profile not in recipes:
            try:
                recipe = resolver(profile, target_pipeline=SDR_TARGET)
                if profile == DJI_MAVIC_4_PRO_DLOG:
                    verified_dji_lut(recipe)
                recipes[profile] = recipe
            except (ValueError, OSError):
                recipes[profile] = None
        recipe = recipes[profile]
        if recipe is None:
            blockers.append({"code": "native_recipe_unverified", "profile": profile,
                             "cut_indices": row["cut_indices"]})
            continue
        for index in row["cut_indices"]:
            cuts.append({"cut_index": index, "source_binding": native[index - 1], "recipe": recipe})
    # Recheck earlier sources after later collections, then all shared/live state.
    for evidence, identity in identities:
        fp, current_identity = await asyncio.to_thread(fingerprinter, Path(evidence["source_path"]))
        if fp != evidence["fingerprint"] or identity != current_identity:
            raise ValueError("source changed during preparation")
    for profile, recipe in recipes.items():
        if recipe is not None and resolver(profile, target_pipeline=SDR_TARGET) != recipe:
            raise ValueError("native source color recipe changed during preparation")
    if (await inspect_live(call, receipt) != before or await _raw_pipeline(call) != pipeline
            or await _native_sources(call, before[1], plan["shots"]) != native
            or await read_grades(call, before[1]) != grades
            or checked_picture(job, receipt) != checked
            or load_job(workspace, str(job / "assembly-plan.json"), approved_sha) != (job, plan, receipt)
            or load_inspection(job, approved_sha, inspection_path) != (snapshot, inspection_sha)):
        raise ValueError("source color preparation changed before publication")
    value = {"format": FORMAT, "job_id": job.name, "plan_sha256": approved_sha,
             "inspection_receipt_path": inspection_path, "inspection_sha256": inspection_sha,
             "status": BLOCKED if blockers else READY, "target_pipeline": SDR_TARGET,
             "pipeline": pipeline, "review_timeline": before[0], "review_candidates": before[1],
             "review_geometry": before[2], "before_grades": grades,
             "cuts": sorted(cuts, key=lambda row: row["cut_index"]), "blockers": blockers,
             "grade_applied": False, "visual_verified": False}
    if look == "natural_sdr":
        from scripts.openmontage_natural_color import preparation_policy
        value.update(look=look, **preparation_policy(cuts))
    elif look == TECHNICAL_LOOK:
        value["look"] = look
    if not publish:
        return value
    path = job / ("source-color-preparation-" + uuid.uuid4().hex + ".json")
    pointer = job / "source-color-preparation-current.json"
    if pointer.is_symlink():
        raise ValueError("source color preparation pointer must remain in its job")
    if len(json.dumps(value).encode()) > 4 * 1024 * 1024:
        raise ValueError("source color preparation exceeds receipt limit")
    write_json(path, value)
    written, digest = read_object_with_sha(path)
    if written != value:
        raise ValueError("source color preparation changed before pointer publication")
    write_json(pointer, {"receipt_path": str(path), "receipt_sha256": digest})
    return {**preparation_state(job, approved_sha),
            **({"color_policy": value["color_policy"], "style_card": value["style_card"],
                "source_conversion_applied": value["source_conversion_applied"]} if look == "natural_sdr" else {}),
            **({"technical_baseline": True} if look == TECHNICAL_LOOK else {}),
            "cut_count": len(plan["shots"]),
            "recipe_bound_cut_count": len(cuts), "grade_applied": False, "visual_verified": False,
            "requires_separate_execution_approval": True}


async def run_source_color_preparation(workspace: Path, plan_path: str, approved_sha: str,
                                       inspection_receipt_path: str, *, look=None) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    if look not in (None, "natural_sdr", TECHNICAL_LOOK):
        raise ValueError("unsupported color look")
    params = {"plan_path": plan_path, "plan_sha256": approved_sha, "inspection_receipt_path": inspection_receipt_path}
    if look is not None:
        params["look"] = look
    internal = await maybe_execute_internal_business(workspace, "prepare_source_color", params)
    if internal is not None:
        return internal
    if look == TECHNICAL_LOOK:
        raise ValueError("独立技术还原需要官方 Resolve 制作任务。")
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    # Reject unbound/malformed receipts before launching the live connection.
    snapshot, _ = load_inspection(job, approved_sha, inspection_receipt_path)
    validate_snapshot(snapshot, plan)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            return await prepare_source_color(call, workspace, job, plan, receipt, approved_sha,
                                              inspection_receipt_path, look=look)
