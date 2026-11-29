"""Prepare independent idea-cut variants from music energy or estimated beats.

Energy comes from upstream; beat events come from optional local Librosa. No Resolve mutation,
source write, music import, reused picture approval or reference retiming.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import json
import math
from pathlib import Path

from scripts.candidate_geometry_plan import write_json
from scripts.openmontage_audio import music_state
from scripts.openmontage_preview import checked_picture, load_job
from scripts.openmontage_project import ARTIFACTS, validate_documents
from scripts.openmontage_resolve import _canonical_sha256
from scripts.openmontage_beats import detect_beats

MAX_SHIFT = 0.75
MIN_HOLD = 0.5


def energy_changes(profile: list[dict], offset: float, duration: float) -> dict[float, float]:
    if not math.isfinite(offset) or offset < 0 or not math.isfinite(duration) or duration <= 0:
        raise ValueError("music offset and cut duration must be finite positive-range seconds")
    points = []
    for row in profile:
        time, loudness = row["time_seconds"], row["loudness_lufs"]
        if (type(time) not in (int, float) or type(loudness) not in (int, float)
                or not math.isfinite(time) or not math.isfinite(loudness)
                or time < 0 or (points and time <= points[-1][0])):
            raise ValueError("upstream energy points must be finite and time ordered")
        points.append((time, loudness))
    return {round(time - offset, 6): abs(loudness - previous_loudness)
        for (previous_time, previous_loudness), (time, loudness) in zip(points, points[1:])
        if 0 < time - offset < duration and time - previous_time <= 1.01
        and min(previous_loudness, loudness) > -100 and abs(loudness - previous_loudness) >= 3}


def retime_documents(documents: dict, profile: list[dict], offset: float) -> tuple[dict, list[dict]]:
    return _retime_documents(documents, energy_changes(profile, offset, documents["brief"]["target_duration_seconds"]), "energy")


def retime_beat_documents(documents: dict, analysis: dict, fps: float) -> tuple[dict, list[dict]]:
    """Snap estimated events to the nominal timeline grid, not loudness steps.

    Native mixed/source-FPS assembly still needs its normal range readback;
    a planned grid point is not proof of the rendered cut's audible alignment.
    """
    if type(fps) not in (int, float) or not math.isfinite(fps) or fps <= 0:
        raise ValueError("beat timing needs the assembled timeline frame rate")
    total = documents["brief"]["target_duration_seconds"]
    points = {}
    previous = -1.0
    for row in analysis["events"]:
        time, strength = row["time_seconds"], row["onset_strength"]
        if (type(time) not in (int, float) or type(strength) not in (int, float)
                or not math.isfinite(time) or not math.isfinite(strength)
                or time <= previous or time < 0 or not 0 <= strength <= 1):
            raise ValueError("beat events must have ordered finite times and normalized onset strength")
        previous = time
        snapped = round(time * fps) / fps
        if 0 < snapped < total:
            points[snapped] = max(points.get(snapped, 0), 12 * strength)
    revised, summary = _retime_documents(documents, points, "beat")
    metadata = revised["edit_decisions"]["metadata"]["beat_rhythm"]
    metadata.update(detector=analysis["method"], estimated_bpm=analysis["estimated_bpm"],
        nominal_timeline_fps=fps, frame_alignment="planned_grid_requires_native_readback",
        event_accuracy=analysis["accuracy"])
    return revised, summary


def _retime_documents(documents: dict, changes: dict[float, float], method: str) -> tuple[dict, list[dict]]:
    """Keep order, source starts and total; reallocate holds within source range."""
    brief = documents["brief"]
    if brief.get("reference_material") or brief.get("metadata", {}).get("mac_reference"):
        raise ValueError("reference cuts preserve reference pacing; fit music without retiming")
    scenes = documents["scene_plan"]["scenes"]
    cuts = documents["edit_decisions"]["cuts"]
    assets = {row["id"]: row for row in documents["asset_manifest"]["assets"]}
    total = brief["target_duration_seconds"]
    if len(scenes) != len(cuts) or len(cuts) < 2:
        raise ValueError("rhythm adjustment needs at least two ordered scene cuts")
    slots = {row["id"]: row for row in documents["scene_plan"].get("metadata", {}).get("slots", [])}
    cursor, old_boundaries, limits, minimums = 0.0, [], [], []
    for scene, cut in zip(scenes, cuts):
        asset = assets[cut["source"]]
        hold = cut["out_seconds"] - cut["in_seconds"]
        if (asset["scene_id"] != scene["id"] or abs(scene["start_seconds"] - cursor) > 1e-8
                or abs(scene["end_seconds"] - cursor - hold) > 1e-8
                or hold < MIN_HOLD or cut.get("speed", 1) != 1
                or any(cut.get(key, "cut") != "cut" for key in ("transition_in", "transition_out"))):
            raise ValueError("rhythm adjustment requires contiguous normal-speed hard-cut scenes")
        minimum = slots.get(scene["id"], {}).get("min_duration", MIN_HOLD)
        if type(minimum) not in (int, float) or not math.isfinite(minimum) or minimum < 0:
            raise ValueError("scene minimum duration must be finite nonnegative seconds")
        minimums.append(Decimal(str(max(MIN_HOLD, minimum))))
        cursor = scene["end_seconds"]
        old_boundaries.append(cursor)
        limits.append(Decimal(str(asset["source_out_seconds"])) - Decimal(str(cut["in_seconds"])))
    if abs(cursor - total) > 1e-8:
        raise ValueError("scene/cut duration differs from the brief")
    # A small dynamic program avoids greedy moves that would overrun the next
    # source or make an adjacent hold too short. Original boundaries stay viable.
    paths = {0.0: (0.0, [0.0])}
    for index, old in enumerate(old_boundaries):
        candidates = [total] if index == len(cuts) - 1 else sorted({old, *(
            time for time in changes if abs(time - old) <= MAX_SHIFT)})
        following = {}
        for end in candidates:
            viable = [(cost + (end - old) ** 2 - (0.25 * min(changes.get(end, 0), 12)
                       if index < len(cuts) - 1 else 0), path + [end])
                for start, (cost, path) in paths.items()
                if minimums[index] <= Decimal(str(end)) - Decimal(str(start)) <= limits[index]]
            if viable:
                following[end] = min(viable, key=lambda value: (value[0], value[1]))
        paths = following
    if total not in paths:
        raise ValueError("no rhythm arrangement fits the source ranges")
    boundaries = paths[total][1]
    summary = [{"boundary_index": index + 1, "old_seconds": old, "new_seconds": boundaries[index + 1],
                ("energy_step_lufs" if method == "energy" else "beat_onset_strength"): changes.get(boundaries[index + 1], 0) / (12 if method == "beat" else 1)}
        for index, old in enumerate(old_boundaries[:-1]) if abs(old - boundaries[index + 1]) > 1e-8]
    if not summary:
        raise ValueError("no useful nearby " + method + " changes; original pacing is preserved")
    revised = deepcopy(documents)
    for index, (scene, cut) in enumerate(zip(revised["scene_plan"]["scenes"], revised["edit_decisions"]["cuts"])):
        start, end = boundaries[index:index + 2]
        scene.update(start_seconds=start, end_seconds=end)
        cut["out_seconds"] = float(Decimal(str(cut["in_seconds"])) + Decimal(str(end)) - Decimal(str(start)))
        cut["reason"] += ("; separate approximate music-energy timing variant" if method == "energy"
            else "; separate estimated beat-event timing variant")
    holds = {scene["id"]: round(scene["end_seconds"] - scene["start_seconds"], 6)
        for scene in revised["scene_plan"]["scenes"]}
    for slot in revised["scene_plan"].get("metadata", {}).get("slots", []):
        slot["target_hold_seconds"] = holds[slot["id"]]
    revised["brief"]["title"] += " · " + ("音乐能量节奏版" if method == "energy" else "音乐节拍节奏版")
    revised["edit_decisions"].setdefault("metadata", {})[method + "_rhythm"] = {
        "method": "upstream_one_second_loudness_changes_not_beats" if method == "energy" else "estimated_beat_events_on_nominal_frame_grid",
        "max_boundary_shift_seconds": MAX_SHIFT,
        "minimum_hold_seconds": MIN_HOLD, "declared_scene_minimums_preserved": True,
        "changes": summary, "audio_review": "audio_not_reviewed"}
    return revised, summary


def prepare_energy_rhythm(workspace: Path, plan_path: str, approved_sha: str,
                          music_receipt_path: str, prepare_project) -> dict:
    return _prepare_rhythm(workspace, plan_path, approved_sha, music_receipt_path, prepare_project, "energy")


def prepare_beat_rhythm(workspace: Path, plan_path: str, approved_sha: str,
                        music_receipt_path: str, prepare_project) -> dict:
    return _prepare_rhythm(workspace, plan_path, approved_sha, music_receipt_path, prepare_project, "beat")


def _prepare_rhythm(workspace: Path, plan_path: str, approved_sha: str,
                    music_receipt_path: str, prepare_project, method: str) -> dict:
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    if receipt.get("retime_variant"):
        raise ValueError("prepare cut rhythm from the parent before its independent speed variant")
    if receipt.get("effects_variant"):
        raise ValueError("retiming effects is not supported yet; prepare rhythm from the parent, then prepare fresh transitions")
    if plan.get("reference_style_binding") or receipt.get("style_variant"):
        raise ValueError("reference cuts preserve reference pacing; fit music without retiming")
    if checked_picture(job, receipt) is None:
        raise ValueError("finish original picture checks before preparing a rhythm variant")
    if (job / "music-apply-attempt.json").exists():
        raise ValueError("prepare the rhythm variant before music import; existing audio is preserved")
    state = music_state(job, approved_sha)
    if state["music_receipt_path"] != music_receipt_path:
        raise ValueError("selected music changed; refresh before preparing rhythm")
    music = json.loads(Path(music_receipt_path).read_text())
    if music["options"]["loop"]:
        raise ValueError("looped music rhythm timing is not supported; keep pacing or use a longer track")
    documents = {name: json.loads((job / (name + ".json")).read_text()) for name in ARTIFACTS}
    if _canonical_sha256(documents["edit_decisions"]) != plan["edit_decisions_sha256"]:
        raise ValueError("original cut decisions changed")
    validate_documents(workspace, documents)
    analysis = None
    if method == "energy":
        energy = json.loads((Path(music_receipt_path).parent / "upstream-energy.json").read_text())
        revised, summary = retime_documents(documents, energy["energy_profile"], music["offset_seconds"])
    else:
        analysis = detect_beats(Path(state["soundtrack_path"]))
        revised, summary = retime_beat_documents(documents, analysis, receipt["timeline_fps"])
    validate_documents(workspace, revised)
    # The same fixed preparation entry revalidates the frozen DB/source evidence,
    # schemas and assembly rules. It never executes Resolve or copies approvals.
    prepared = prepare_project({"workspace_root": str(workspace), "project_json": json.dumps(revised, ensure_ascii=False)})
    new_job = Path(prepared["plan_path"]).parent
    options = music["options"]
    variant = {"job_id": new_job.name, "plan_sha256": prepared["plan_sha256"],
        "source_job_id": job.name, "source_plan_sha256": approved_sha, "changes": summary,
        "method": "upstream_one_second_loudness_changes_not_beats" if method == "energy" else "estimated_beat_events_on_nominal_frame_grid",
        "status": "prepared_pending_execution",
        "music_request": {"source_path": music["source_path"], "offset_seconds": music["offset_seconds"],
            "fade_in_seconds": options["fade_in_seconds"], "fade_out_seconds": options["fade_out_seconds"],
            "target_lufs": options["target_lufs"]}, "audio_review": "audio_not_reviewed", "final_film": False}
    if analysis is not None:
        write_json(new_job / "beat-analysis.json", analysis)
    write_json(new_job / (method + "-rhythm.json"), variant)
    return {**prepared, "rhythm_variant": variant}


def rhythm_state(job: Path, plan_sha: str) -> dict:
    paths = [job / name for name in ("energy-rhythm.json", "beat-rhythm.json") if (job / name).exists()]
    if not paths:
        return {}
    if len(paths) != 1:
        raise ValueError("rhythm job has conflicting energy and beat markers")
    path = paths[0]
    value = json.loads(path.read_text())
    if path.is_symlink() or value["job_id"] != job.name or value["plan_sha256"] != plan_sha:
        raise ValueError("rhythm variant belongs to another prepared job")
    return {"rhythm_source_job_id": value["source_job_id"], "rhythm_changes": value["changes"],
            "rhythm_method": value["method"],
            "rhythm_music_request": value["music_request"]}


def rhythm_artifacts(job: Path, plan_sha: str) -> dict[str, dict]:
    """Preserve timing evidence when a derivative keeps the exact same plan.

    Music approval, final QC and rendered outputs are not timing provenance.
    Keeping the original request lets changed music invalidate old beat claims.
    """
    state = rhythm_state(job, plan_sha)
    if not state:
        return {}
    beat = (job / "beat-rhythm.json").exists()
    name = "beat-rhythm.json" if beat else "energy-rhythm.json"
    expected = "estimated_beat_events_on_nominal_frame_grid" if beat else "upstream_one_second_loudness_changes_not_beats"
    value = json.loads((job / name).read_text())
    if value["method"] != expected:
        raise ValueError("rhythm marker method does not match its artifact")
    result = {name: value}
    if beat:
        path = job / "beat-analysis.json"
        if path.is_symlink():
            raise ValueError("beat analysis must remain in its parent job")
        analysis = json.loads(path.read_text())
        if not analysis["events"]:
            raise ValueError("beat provenance requires its original estimated events")
        result["beat-analysis.json"] = analysis
    return result


def copy_rhythm_artifacts(parent: Path, child: Path, plan_sha: str, before: dict[str, dict]) -> None:
    if rhythm_artifacts(parent, plan_sha) != before:
        raise ValueError("parent rhythm evidence changed during derivative creation")
    for name, original in before.items():
        value = deepcopy(original)
        if name != "beat-analysis.json":
            value.update(job_id=child.name, variant_parent_job_id=parent.name,
                status="preserved_pending_fresh_check", audio_review="audio_not_reviewed", final_film=False)
        write_json(child / name, value)
