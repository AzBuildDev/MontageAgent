from __future__ import annotations

import re
from typing import Any, Mapping, Sequence


def frame_ids_from_schema(schema: Mapping[str, Any]) -> tuple[str, ...]:
    reads = schema["properties"]["frame_reads"]
    if "prefixItems" in reads:
        return tuple(str(item["properties"]["frame_id"]["enum"][0]) for item in reads["prefixItems"])
    values = reads["items"]["properties"]["frame_id"]["enum"]
    return tuple(str(value) for value in values)


def canvas_from_prompt(prompt: str) -> str:
    match = re.search(r"Deterministic canvas preflight is '([^']+)'", prompt)
    return match.group(1) if match else "unknown"


def valid_role_report(
    duration: float,
    *,
    frame_ids: Sequence[str] = ("f000", "f001"),
    canvas_layout: str = "full_frame",
    camera_motion: str = "static",
    day_night: str = "day",
    indoor_outdoor: str = "outdoor",
    people_presence: str = "absent",
    semantic_labels: Sequence[str] = ("road_or_highway", "roads", "wide"),
) -> dict[str, Any]:
    frame_ids = tuple(frame_ids)
    all_indices = list(range(len(frame_ids)))
    first = [0] if frame_ids else []
    moving_indices = all_indices[:2]
    if camera_motion == "moving" and len(moving_indices) < 2:
        camera_motion = "unknown"
    camera_movement = (
        [{
            "type": "pan" if camera_motion == "moving" else "static",
            "start_seconds": 0.0,
            "end_seconds": duration,
            "direction": "right" if camera_motion == "moving" else "none",
            "evidence": "visible frame-to-frame shift" if camera_motion == "moving" else "fixed framing across samples",
            "confidence": 0.9,
        }]
        if camera_motion in {"moving", "static"}
        else []
    )
    claims = {
        "visual_content_presence": "present",
        "people_presence": people_presence,
        "indoor_outdoor": indoor_outdoor,
        "day_night": day_night if day_night in {"day", "night", "mixed", "unknown"} else "mixed",
        "camera_motion": camera_motion,
        "subject_motion": "static",
        "canvas_layout": canvas_layout,
        "burned_in_text": "absent",
        "severe_quality_issue": "absent",
    }
    claim_evidence = {
        "visual_content_presence": first,
        "people_presence": [] if people_presence == "unknown" else all_indices,
        "indoor_outdoor": [] if indoor_outdoor == "unknown" else first,
        "day_night": [] if claims["day_night"] == "unknown" else (moving_indices if claims["day_night"] == "mixed" else first),
        "camera_motion": [] if camera_motion == "unknown" else (moving_indices if camera_motion == "moving" else all_indices),
        "subject_motion": all_indices,
        "canvas_layout": [] if canvas_layout == "unknown" else all_indices,
        "burned_in_text": all_indices,
        "severe_quality_issue": all_indices,
    }
    labels = sorted(dict.fromkeys(semantic_labels))
    return {
        "frame_reads": [
            {"frame_id": frame_id, "observation": "A visible outdoor test scene."}
            for frame_id in frame_ids
        ],
        "claims": claims,
        "claim_evidence": claim_evidence,
        "semantic_labels": [
            {"label": label, "sample_indices": first}
            for label in labels
        ],
        "summary": "Visible outdoor test scene with a road.",
        "subjects": ["road"],
        "actions": [],
        "scene": {
            "setting": "outdoor road",
            "indoor_outdoor": indoor_outdoor,
            "day_night": claims["day_night"],
            "weather": "clear",
        },
        "temporal_segments": [{
            "start_seconds": 0.0,
            "end_seconds": duration,
            "visible_event": "Outdoor road remains visible.",
            "subjects": ["road"],
            "actions": [],
            "confidence": 0.9,
        }],
        "composition": {
            "shot_scale": "wide",
            "camera_angle": "eye level",
            "framing": "road centered in frame",
            "depth": "deep view",
        },
        "camera_movement": camera_movement,
        "lighting": ["visible daylight"] if claims["day_night"] == "day" else [],
        "visible_text": [],
        "quality_issues": [],
        "best_moments": [],
        "editorial_uses": [],
        "audio_status": "audio_not_reviewed",
        "uncertainties": [],
    }


def valid_report_for_request(
    request: Mapping[str, Any],
    *,
    camera_motion: str = "static",
    day_night: str = "day",
) -> dict[str, Any]:
    duration = float(request["end_seconds"]) - float(request["start_seconds"])
    return valid_role_report(
        duration,
        frame_ids=frame_ids_from_schema(request["json_schema"]),
        canvas_layout=canvas_from_prompt(str(request["prompt"])),
        camera_motion=camera_motion,
        day_night=day_night,
    )


def no_visible_role_report(
    duration: float,
    *,
    frame_ids: Sequence[str] = ("f000", "f001"),
    canvas_layout: str = "full_frame",
) -> dict[str, Any]:
    report = valid_role_report(
        duration,
        frame_ids=frame_ids,
        canvas_layout=canvas_layout,
        semantic_labels=(),
    )
    all_indices = list(range(len(frame_ids)))
    report["claims"].update({
        "visual_content_presence": "absent",
        "people_presence": "absent",
        "indoor_outdoor": "unknown",
        "day_night": "unknown",
        "camera_motion": "unknown",
        "subject_motion": "unknown",
        "burned_in_text": "absent",
        "severe_quality_issue": "absent",
    })
    report["claim_evidence"].update({
        "visual_content_presence": all_indices,
        "people_presence": all_indices,
        "indoor_outdoor": [],
        "day_night": [],
        "camera_motion": [],
        "subject_motion": [],
        "canvas_layout": [] if canvas_layout == "unknown" else all_indices,
        "burned_in_text": all_indices,
        "severe_quality_issue": all_indices,
    })
    report.update({
        "summary": "No visible content.",
        "subjects": [],
        "actions": [],
        "semantic_labels": [],
        "scene": {
            "setting": "unknown",
            "indoor_outdoor": "unknown",
            "day_night": "unknown",
            "weather": "unknown",
        },
        "temporal_segments": [{
            "start_seconds": 0.0,
            "end_seconds": duration,
            "visible_event": "no visible content",
            "subjects": [],
            "actions": [],
            "confidence": 0.9,
        }],
        "composition": {
            "shot_scale": "unknown",
            "camera_angle": "unknown",
            "framing": "unknown",
            "depth": "unknown",
        },
        "camera_movement": [],
        "lighting": [],
        "visible_text": [],
        "quality_issues": [],
        "best_moments": [],
        "editorial_uses": [],
        "uncertainties": [],
    })
    return report
