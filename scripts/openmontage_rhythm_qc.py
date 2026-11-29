"""Local beat timing QC. Never certifies audible beats or artistic approval.

Native cut positions come from the final renderer's verified live readback.
Audio comparison samples three bounded windows of the encoded soundtrack;
it does not establish picture-pixel cut detection or continuous listening.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess

from scripts.openmontage_audio import music_state, timeline_duration

METHOD = "estimated_beat_events_on_nominal_frame_grid"


def beat_marker(job: Path, sha: str) -> dict | None:
    path = job / "beat-rhythm.json"
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if (path.is_symlink() or value["job_id"] != job.name or value["plan_sha256"] != sha
            or value["method"] != METHOD):
        raise ValueError("beat timing marker belongs to another job or method")
    return value


def music_binding(job: Path, sha: str, marker: dict) -> dict:
    state = music_state(job, sha)
    if state["music_receipt_path"] is None:
        return {"status": "pending_music"}
    music = json.loads(Path(state["music_receipt_path"]).read_text(encoding="utf-8"))
    options = music["options"]
    request = {"source_path": music["source_path"], "offset_seconds": music["offset_seconds"],
        **{key: options[key] for key in ("fade_in_seconds", "fade_out_seconds", "target_lufs")}}
    return {"status": "bound" if request == marker["music_request"] and not options["loop"] else "music_changed",
        "music_receipt_path": state["music_receipt_path"], "music_request": request,
        "soundtrack_path": state["soundtrack_path"]}


def native_cut_check(job: Path, receipt: dict, basis: dict, marker: dict) -> dict:
    plan = json.loads((job / "assembly-plan.json").read_text(encoding="utf-8"))
    if plan["plan_sha256"] != marker["plan_sha256"] or receipt["shots"] != plan["shots"]:
        raise ValueError("beat timing plan differs from assembled cuts")
    _, rate = timeline_duration(receipt)
    fps = rate["numerator"] / rate["denominator"]
    candidates = basis["candidates"]
    if len(candidates) != len(plan["shots"]):
        raise ValueError("beat timing readback must cover every cut")
    rows = []
    effects = {effect["after_cut"]: effect for effect in receipt.get("effects_variant", {}).get("effects", [])}
    if len(effects) != len(receipt.get("effects_variant", {}).get("effects", [])):
        raise ValueError("beat timing has duplicate transition boundaries")
    for index, (shot, actual) in enumerate(zip(plan["shots"][1:], candidates[1:]), 1):
        expected = round(shot["record_in_seconds"] * fps)
        offset = actual["record_start_frame"] - basis["current"]["start_frame"]
        row = {"boundary_index": index, "planned_frame": expected, "actual_frame": offset,
               "error_frames": offset - expected, "boundary_kind": "hard_cut"}
        if index in effects:
            effect = effects[index]
            if (effect["kind"] != "cross_dissolve" or effect["at_frame"] != actual["record_start_frame"]
                    or effect["start_frame"] + effect["duration_frames"] // 2 != effect["at_frame"]
                    or effect["end_frame"] - effect["start_frame"] != effect["duration_frames"]):
                raise ValueError("transition midpoint differs from the verified native cut")
            row.update(boundary_kind="cross_dissolve_midpoint",
                transition_start_frame=effect["start_frame"] - basis["current"]["start_frame"],
                transition_end_frame=effect["end_frame"] - basis["current"]["start_frame"])
        rows.append(row)
    if set(effects) - {row["boundary_index"] for row in rows}:
        raise ValueError("beat timing transition is outside its native boundaries")
    changes = marker["changes"]
    events = json.loads((job / "beat-analysis.json").read_text(encoding="utf-8"))["events"]
    times = [event["time_seconds"] for event in events]
    if not times or any(not math.isfinite(time) or time < 0 for time in times):
        raise ValueError("beat timing needs finite estimated events")
    for change in changes:
        index = change["boundary_index"]
        if not 1 <= index <= len(rows) or abs(plan["shots"][index]["record_in_seconds"] - change["new_seconds"]) > 1e-8:
            raise ValueError("beat change no longer describes its planned boundary")
        row = rows[index - 1]
        row["estimated_event_distance_seconds"] = min(abs(row["actual_frame"] / fps - time) for time in times)
    return {"status": "matched" if all(row["error_frames"] == 0 for row in rows) else "cut_mismatch",
        "boundary_count": len(rows), "adjusted_boundary_count": len(changes), "boundaries": rows,
        "transition_boundary_count": len(effects),
        "maximum_error_frames": max((abs(row["error_frames"]) for row in rows), default=0), "timeline_rate": rate,
        "maximum_estimated_event_distance_seconds": max(
            (row["estimated_event_distance_seconds"] for row in rows if "estimated_event_distance_seconds" in row), default=None)}


def audio_window(path: Path, start: float, duration: float):
    import numpy as np
    result = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-i", str(path),
        "-map", "0:a:0", "-t", str(duration), "-ac", "1", "-ar", "8000", "-f", "f32le", "pipe:1"],
        capture_output=True, timeout=90)
    if result.returncode:
        raise ValueError("beat audio timing decode failed: " + result.stderr.decode("utf-8", errors="replace")[-3000:])
    return np.frombuffer(result.stdout, dtype="<f4").astype(np.float64)


def compare_samples(reference, encoded, fps: float) -> dict:
    """Bounded FFT lag estimate, with explicit silence/unverifiable outcome."""
    import numpy as np
    count = min(len(reference), len(encoded))
    if count < 8000:
        return {"status": "audio_unverifiable", "reason": "less_than_one_second", "compared_samples": count}
    left, right = encoded[:count].copy(), reference[:count].copy()
    left -= left.mean()
    right -= right.mean()
    if (not np.isfinite(left).all() or not np.isfinite(right).all()
            or np.std(left) < 1e-7 or np.std(right) < 1e-7):
        return {"status": "audio_unverifiable", "reason": "silent_or_nonfinite_samples", "compared_samples": count}
    size = 1 << (2 * count - 1).bit_length()
    correlation = np.fft.irfft(np.fft.rfft(left, size) * np.conj(np.fft.rfft(right, size)), size)
    limit = min(16000, count // 4)  # Search +/-2s, not merely a passing-frame neighbourhood.
    lags = np.arange(-limit, limit + 1)
    lag = int(lags[np.argmax(correlation[lags % size])])
    if lag >= 0:
        left, right = left[lag:], right[:count - lag]
    else:
        left, right = left[:count + lag], right[-lag:]
    coefficient = float(np.corrcoef(left, right)[0, 1])
    matched = math.isfinite(coefficient) and coefficient >= 0.99 and abs(lag / 8000) <= 1 / fps
    return {"status": "matched" if matched else "audio_mismatch", "sample_rate": 8000, "compared_samples": len(left),
        "lag_samples": lag, "lag_seconds": lag / 8000, "correlation": coefficient if math.isfinite(coefficient) else None}


def check_final(job: Path, sha: str, receipt: dict, value: dict) -> dict | None:
    marker = beat_marker(job, sha)
    if marker is None:
        return None
    result = {"plan_sha256": sha, "method": METHOD, "audio_review": "audio_not_reviewed",
        "scope": "native_cut_positions_and_sampled_encoded_audio_not_picture_pixel_cut_detection",
        "event_accuracy": "estimated_not_verified_audible_beats"}
    result["native_cuts"] = native_cut_check(job, receipt, value["render_basis"], marker)
    if value["audio_mode"] == "picture_only":
        return {**result, "status": "picture_only"}
    binding = music_binding(job, sha, marker)
    result["music_binding"] = binding
    if binding["status"] != "bound":
        return {**result, "status": binding["status"]}
    duration, rate = timeline_duration(receipt)
    length = min(12.0, duration)
    starts = sorted({0.0, max(0.0, (duration - length) / 2), max(0.0, duration - length)})
    windows = []
    for start in starts:
        reference = audio_window(Path(binding["soundtrack_path"]), start, length)
        encoded = audio_window(Path(value["output_path"]), start, length)
        windows.append({"start_seconds": start, "duration_seconds": length,
            **compare_samples(reference, encoded, rate["numerator"] / rate["denominator"])})
    result["encoded_audio_windows"] = windows
    statuses = [result["native_cuts"]["status"], *[window["status"] for window in windows]]
    result["status"] = next((status for status in statuses if status != "matched"), "verified_sampled_timing")
    return result


_FINAL_NOT_PROVIDED = object()


def alignment_state(job: Path, sha: str, *, _skip_final: bool = False, _verified_final=_FINAL_NOT_PROVIDED) -> dict:
    marker = beat_marker(job, sha)
    if marker is None:
        return {}
    binding = music_binding(job, sha, marker)
    result = {"status": binding["status"] if binding["status"] != "bound" else "pending_final_check"}
    from scripts.openmontage_preview import load_final_receipt, completed_render_output
    final = (None if _skip_final else load_final_receipt(job, sha)
             if _verified_final is _FINAL_NOT_PROVIDED else _verified_final)
    if final is not None:
        if final["status"] == "rendered_pending_review":
            completed_render_output(final)
            saved = final.get("rhythm_alignment")
            if final["audio_mode"] == "picture_only":
                result = {"status": "picture_only"}
            elif saved and binding["status"] == "bound":
                if (saved["plan_sha256"] == sha and saved["method"] == METHOD
                        and saved.get("music_binding") == binding):
                    result = saved
        elif binding["status"] == "bound":
            result = {"status": "pending_inspection"}
    return {"rhythm_alignment": result}
