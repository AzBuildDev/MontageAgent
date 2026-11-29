"""Generate the deterministic native-video semantic canary and matching gold."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


WIDTH = 640
HEIGHT = 360
FPS = 2.0
DURATION_SECONDS = 120.0

STAGES = (
    {
        "start_seconds": 0.0,
        "end_seconds": 44.0,
        "background_color": "red",
        "bgr": (0, 0, 255),
        "object_count": 1,
        "object_shape": "square",
        "motion_direction": "none",
        "cross_chunk_event": False,
    },
    {
        "start_seconds": 44.0,
        "end_seconds": 66.0,
        "background_color": "green",
        "bgr": (0, 150, 0),
        "object_count": 2,
        "object_shape": "square",
        "motion_direction": "left-to-right",
        "cross_chunk_event": True,
    },
    {
        "start_seconds": 66.0,
        "end_seconds": 100.0,
        "background_color": "blue",
        "bgr": (255, 0, 0),
        "object_count": 1,
        "object_shape": "vertical bar",
        "motion_direction": "none",
        "cross_chunk_event": False,
    },
    {
        "start_seconds": 100.0,
        "end_seconds": 120.0,
        "background_color": "yellow",
        "bgr": (0, 255, 255),
        "object_count": 3,
        "object_shape": "square",
        "motion_direction": "right-to-left",
        "cross_chunk_event": True,
    },
)


def _stage_at(seconds: float) -> dict:
    for stage in STAGES:
        if stage["start_seconds"] <= seconds < stage["end_seconds"]:
            return stage
    return STAGES[-1]


def render_frame(seconds: float):
    import cv2
    import numpy as np

    stage = _stage_at(seconds)
    frame = np.full((HEIGHT, WIDTH, 3), stage["bgr"], dtype=np.uint8)
    local_duration = stage["end_seconds"] - stage["start_seconds"]
    progress = min(1.0, max(0.0, (seconds - stage["start_seconds"]) / local_duration))
    if stage["background_color"] == "red":
        cv2.rectangle(frame, (250, 120), (389, 259), (255, 255, 255), -1)
    elif stage["background_color"] == "green":
        x = round(35 + progress * 470)
        cv2.rectangle(frame, (x, 65), (x + 99, 164), (255, 255, 255), -1)
        cv2.rectangle(frame, (x, 205), (x + 99, 304), (255, 255, 255), -1)
    elif stage["background_color"] == "blue":
        cv2.rectangle(frame, (280, 45), (359, 314), (255, 255, 255), -1)
    else:
        x = round(515 - progress * 450)
        for y in (35, 145, 255):
            cv2.rectangle(frame, (x, y), (x + 79, y + 69), (255, 255, 255), -1)
    return frame


def validate_frame(seconds: float, frame) -> dict:
    import cv2
    import numpy as np

    mask = np.all(frame >= 245, axis=2).astype("uint8") * 255
    component_count, _, stats, centroids = cv2.connectedComponentsWithStats(mask)
    components = [
        {
            "area": int(stats[index, cv2.CC_STAT_AREA]),
            "center_x": round(float(centroids[index, 0]), 3),
            "center_y": round(float(centroids[index, 1]), 3),
        }
        for index in range(1, component_count)
        if int(stats[index, cv2.CC_STAT_AREA]) >= 1000
    ]
    return {"seconds": seconds, "object_count": len(components), "components": components}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def generate_fixture(output_video: Path, output_gold: Path) -> dict:
    import cv2

    output_video.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(
        str(output_video),
        cv2.VideoWriter_fourcc(*"mp4v"),
        FPS,
        (WIDTH, HEIGHT),
    )
    if not writer.isOpened():
        raise RuntimeError(f"cannot create canary video: {output_video}")
    try:
        for frame_index in range(round(DURATION_SECONDS * FPS)):
            writer.write(render_frame(frame_index / FPS))
    finally:
        writer.release()

    capture = cv2.VideoCapture(str(output_video))
    checks = []
    try:
        for seconds, expected_count in (
            (1.0, 1),
            (45.0, 2),
            (65.0, 2),
            (67.0, 1),
            (101.0, 3),
            (119.0, 3),
        ):
            capture.set(cv2.CAP_PROP_POS_FRAMES, round(seconds * FPS))
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError(f"cannot decode generated canary at {seconds}s")
            check = validate_frame(seconds, frame)
            if check["object_count"] != expected_count:
                raise RuntimeError(
                    f"generated canary has {check['object_count']} objects at {seconds}s; expected {expected_count}"
                )
            checks.append(check)
    finally:
        capture.release()
    checks_by_time = {check["seconds"]: check for check in checks}
    if not (
        checks_by_time[45.0]["components"][0]["center_x"]
        < checks_by_time[65.0]["components"][0]["center_x"]
    ):
        raise RuntimeError("generated green objects do not move left-to-right")
    if not (
        checks_by_time[101.0]["components"][0]["center_x"]
        > checks_by_time[119.0]["components"][0]["center_x"]
    ):
        raise RuntimeError("generated yellow objects do not move right-to-left")

    gold_stages = []
    aliases = {
        "red": ["red", "crimson"],
        "green": ["green", "emerald"],
        "blue": ["blue", "azure"],
        "yellow": ["yellow", "gold"],
    }
    shape_aliases = {
        "square": ["square", "rectangle", "box"],
        "vertical bar": ["vertical bar", "rectangle", "bar", "vertical rectangle"],
    }
    for stage in STAGES:
        gold_stages.append({
            key: value
            for key, value in stage.items()
            if key not in {"bgr"}
        } | {
            "allowed_colors": aliases[stage["background_color"]],
            "allowed_shapes": shape_aliases[stage["object_shape"]],
        })
    gold = {
        "fixture": output_video.name,
        "fixture_sha256": _sha256(output_video),
        "duration_seconds": DURATION_SECONDS,
        "time_tolerance_seconds": 3.0,
        "generator": "scripts/generate_native_video_semantic_canary.py",
        "pixel_self_check": checks,
        "motion_probes": [
            {"stage_index": 1, "sample_times": [45.0, 55.0, 65.0]},
            {"stage_index": 3, "sample_times": [101.0, 110.0, 119.0]},
        ],
        "stages": gold_stages,
    }
    output_gold.write_text(json.dumps(gold, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return gold


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-video", required=True)
    parser.add_argument("--output-gold", required=True)
    args = parser.parse_args()
    result = generate_fixture(Path(args.output_video), Path(args.output_gold))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
