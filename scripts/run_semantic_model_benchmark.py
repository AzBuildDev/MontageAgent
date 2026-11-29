#!/usr/bin/env python3
"""Run isolated, local-only semantic vision model benchmarks through Ollama."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterable


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from prepare_semantic_benchmark import (  # noqa: E402
    MIN_HOLDOUT_ITERATION,
    canonical_sha256,
    read_json,
    sha256_file,
    validate_benchmark_output,
    write_json,
)


BENCHMARK_VERSION = "semantic-model-benchmark-v1"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
FRAME_OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 768}
JOINT_OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 32768, "num_predict": 3072}
KEEP_ALIVE = "15m"
MAX_IMAGE_BYTES = 32 * 1024 * 1024


SYSTEM_PROMPT = """You are evaluating local video frames using pixels only.
Never infer content from a filename, folder, timestamp, camera metadata, or a
place name. Report only visible evidence. Write summary_zh in concise Chinese.
Set time_of_day and setting conservatively, using unknown when pixels do not
support a choice. Write facts as 1-12 short concrete Chinese phrases or English
snake_case labels, without repetition. Facts must state visible positive
evidence, never negated guesses. Count only
visible people, including partial people and clear reflections. Copy visible
text conservatively and exactly; use an empty list when it is not legible.
Never emit a visible_text row whose text is empty or whitespace.
Put uncertainty in uncertainties instead of inventing detail. A still frame
cannot prove camera movement, audio, identity, exact location, or capture
platform. Return only JSON matching the supplied schema."""


JOINT_PROMPT = """The images are ordered review frames from one video. Return
one record for every supplied frame in the same order. Use cross-frame evidence
only for clip_summary_zh and temporal_events. clip_summary_zh must be a non-empty
concise Chinese summary of the whole clip. Do not copy a fact from one frame
to another when it is not visible there. Temporal events must be visibly
supported by changes across frames; do not infer audio, dialogue, exact place,
or the recording device. Every frame must have its own non-empty summary_zh;
the clip summary never replaces any frame summary. Write temporal_events as short lowercase English
snake_case labels. Return only JSON matching the supplied schema."""


FRAME_REQUIRED_FIELDS = {
    "frame_index",
    "summary_zh",
    "time_of_day",
    "setting",
    "facts",
    "people_count",
    "quality_issues",
    "visible_text",
    "uncertainties",
}


CONCEPT_ALIASES: dict[str, tuple[str, ...]] = {
    "day": ("daylight", "daytime", "昼", "白天"),
    "night": ("nighttime", "dark_night", "夜", "夜间"),
    "dusk": ("evening", "twilight", "sunset_light", "黄昏", "傍晚"),
    "railway_station": ("train_station", "station_platform", "rail_station", "火车站", "车站", "站台"),
    "railway_tracks": ("railroad_tracks", "train_tracks", "rail_tracks", "铁轨", "铁路轨道"),
    "train_interior": ("inside_train", "train_carriage", "rail_car_interior", "列车车厢", "车厢内"),
    "train_window": ("railcar_window", "window_view_from_train", "列车窗", "车窗"),
    "train_front": ("front_of_train", "train_nose", "列车车头", "车头"),
    "train_side": ("side_of_train", "train_car_side", "列车侧面", "车身"),
    "train": ("railcar", "locomotive", "列车", "火车"),
    "snowfall": ("falling_snow", "heavy_snow", "blizzard", "降雪", "暴雪"),
    "snow": ("snowy", "snow_covered", "积雪", "雪地"),
    "people": ("person", "persons", "traveler", "passenger", "pedestrian", "人", "乘客", "游客"),
    "person_reflection": ("reflected_person", "human_reflection", "人物倒影", "人物反射"),
    "partial_person": ("partially_visible_person", "person_partial", "局部人物"),
    "seated_people": ("seated_person", "sitting_people", "sitting_person", "坐着的人", "坐姿乘客"),
    "standing_person": ("standing_people", "person_standing", "站立人物"),
    "walking": ("person_walking", "people_walking", "walk", "行走", "步行"),
    "phone": ("smartphone", "mobile_phone", "手机"),
    "luggage": ("suitcase", "rolling_bag", "行李", "行李箱"),
    "bags": ("bag", "backpack", "行李包", "包"),
    "backpacks": ("backpack", "背包"),
    "building": ("buildings", "structure", "建筑", "房屋"),
    "buildings": ("building", "houses", "structures", "建筑", "房屋"),
    "street": ("road", "city_road", "街道", "道路"),
    "city_street": ("urban_street", "commercial_street", "城市街道", "商业街"),
    "wet_road": ("wet_street", "rain_wet_road", "湿路", "湿滑道路"),
    "road": ("street", "roadway", "道路", "公路"),
    "roads": ("road", "streets", "道路"),
    "cars": ("car", "vehicle", "vehicles", "automobile", "汽车", "车辆"),
    "taxi": ("cab", "出租车"),
    "streetlight": ("street_lamp", "lamp_post", "路灯"),
    "storefronts": ("storefront", "shops", "shopfronts", "店铺", "商店"),
    "signs": ("sign", "signage", "招牌", "标牌"),
    "water": ("water_surface", "river", "sea", "水面", "水体"),
    "coast": ("coastline", "shore", "seashore", "海岸", "岸边"),
    "sea": ("ocean", "seawater", "海面", "大海"),
    "rock": ("rocks", "rocky", "岩石"),
    "rock_islet": ("rocky_islet", "rock_island", "small_rock_island", "岩石小岛", "岩岛"),
    "beacon": ("navigation_light", "marker_light", "signal_light", "灯标", "航标灯"),
    "distant_lights": ("far_lights", "shore_lights", "远处灯光", "远岸灯光"),
    "trees": ("tree", "forest", "树林", "树木"),
    "fields": ("field", "farmland", "农田", "田地"),
    "parking_area": ("parking_lot", "car_park", "停车场", "停车区域"),
    "wheel_loader": ("front_loader", "yellow_loader", "loader_vehicle", "轮式装载机", "装载机"),
    "foreground_occlusion": ("foreground_blockage", "occluded_foreground", "前景遮挡"),
    "severe_blur": ("very_blurry", "heavy_blur", "严重模糊"),
    "torii": ("torii_gate", "shinto_gate", "鸟居"),
    "shrine": ("shinto_shrine", "shrine_entrance", "神社"),
    "high_view": ("elevated_view", "high_angle_view", "overlook", "高位视角", "俯瞰"),
    "snowy_town": ("snow_covered_town", "winter_town", "雪城", "积雪城镇"),
    "drone": ("aerial_capture", "drone_view", "drone_shot", "航拍", "无人机"),
    "harbor": ("port", "harbour", "港口"),
    "city": ("urban_area", "town", "城市", "城镇"),
    "cranes": ("crane", "port_cranes", "起重机", "吊车"),
    "observation_deck": ("viewing_platform", "lookout_deck", "观景台", "观景平台"),
    "tripod": ("camera_tripod", "三脚架"),
    "camera": ("camera_on_tripod", "相机", "摄影机"),
    "reflection": ("window_reflection", "reflections", "反射", "倒影"),
    "hand_straps": ("hanging_straps", "train_straps", "吊环", "拉手"),
    "equipment": ("train_equipment", "equipment_box", "设备", "设备箱"),
    "platform": ("station_platform", "站台"),
}


QUALITY_ALIASES: dict[str, tuple[str, ...]] = {
    "low_light": ("dark", "dim", "低光", "光线不足"),
    "severe_underexposure": ("very_underexposed", "extremely_dark", "严重欠曝", "极暗"),
    "low_contrast": ("flat_contrast", "低对比度", "反差低"),
    "dark_noise": ("low_light_noise", "image_noise", "暗部噪点", "噪点"),
    "snow_obscuration": ("snow_occlusion", "visibility_reduced_by_snow", "降雪遮挡"),
    "highlight_bloom": ("light_bloom", "blown_highlights", "高光泛光"),
    "background_motion_blur": ("motion_blurred_background", "背景运动模糊"),
    "motion_blur": ("blur_from_motion", "运动模糊"),
    "mild_motion_blur": ("slight_motion_blur", "轻微运动模糊"),
    "severe_blur": ("heavy_blur", "very_blurry", "out_of_focus", "严重模糊", "严重失焦"),
    "foreground_occlusion": ("foreground_blockage", "前景遮挡"),
    "severe_occlusion": ("heavy_occlusion", "严重遮挡"),
    "unusable_frame": ("unusable", "not_usable", "不可用画面"),
    "tree_occlusion": ("branches_occluding", "树木遮挡"),
    "branch_occlusion": ("branches_occluding", "枝条遮挡"),
    "small_distant_subjects": ("tiny_distant_subjects", "远处小主体"),
    "small_text": ("tiny_text", "text_too_small", "小字"),
    "vehicle_occlusion": ("car_occlusion", "车辆遮挡"),
    "close_occlusion": ("close_subject_occlusion", "近景遮挡"),
    "window_reflection": ("glass_reflection", "车窗反射"),
    "strong_window_reflection": ("heavy_window_reflection", "强烈车窗反射"),
    "mild_reflection": ("slight_reflection", "轻微反射"),
    "partial_person_occlusion": ("partial_person", "人物局部遮挡"),
    "tilted_frame": ("dutch_angle", "倾斜画面"),
}


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def safe_slug(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-.")
    return slug[:80] or "unnamed"


def byte_sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def prompt_sha256(mode: str) -> str:
    prompt = SYSTEM_PROMPT if mode == "frame" else f"{SYSTEM_PROMPT}\n\n{JOINT_PROMPT}"
    return byte_sha256(prompt.encode("utf-8"))


def frame_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "frame_index": {"type": "integer", "minimum": 1},
            "summary_zh": {"type": "string"},
            "time_of_day": {"type": "string", "enum": ["day", "dusk", "night", "unknown"]},
            "setting": {"type": "string", "enum": ["indoor", "outdoor", "mixed", "unknown"]},
            "facts": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 12,
            },
            "people_count": {"type": "integer", "minimum": 0},
            "quality_issues": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
            },
            "visible_text": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "minLength": 1},
                        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    },
                    "required": ["text", "confidence"],
                    "additionalProperties": False,
                },
                "maxItems": 10,
            },
            "uncertainties": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        },
        "required": sorted(FRAME_REQUIRED_FIELDS),
        "additionalProperties": False,
    }


def joint_schema(frame_count: int) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "clip_summary_zh": {"type": "string"},
            "temporal_events": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
            "frames": {
                "type": "array",
                "items": frame_schema(),
                "minItems": frame_count,
                "maxItems": frame_count,
            },
        },
        "required": ["clip_summary_zh", "temporal_events", "frames"],
        "additionalProperties": False,
    }


def validate_frame_prediction(value: Any, expected_index: int) -> str | None:
    if not isinstance(value, dict):
        return "prediction is not an object"
    if set(value) != FRAME_REQUIRED_FIELDS:
        return f"frame fields differ: expected {sorted(FRAME_REQUIRED_FIELDS)}, got {sorted(value)}"
    if isinstance(value.get("frame_index"), bool) or value.get("frame_index") != expected_index:
        return f"frame_index must equal {expected_index}"
    if not isinstance(value.get("summary_zh"), str) or not value["summary_zh"].strip():
        return "summary_zh must be a non-empty string"
    if value.get("time_of_day") not in {"day", "dusk", "night", "unknown"}:
        return "time_of_day must be day, dusk, night, or unknown"
    if value.get("setting") not in {"indoor", "outdoor", "mixed", "unknown"}:
        return "setting must be indoor, outdoor, mixed, or unknown"
    for key in ("facts", "quality_issues", "uncertainties"):
        if not isinstance(value.get(key), list) or not all(isinstance(item, str) for item in value[key]):
            return f"{key} must be a string list"
    if not value["facts"]:
        return "facts must be non-empty"
    people_count = value.get("people_count")
    if isinstance(people_count, bool) or not isinstance(people_count, int) or people_count < 0:
        return "people_count must be a non-negative integer"
    visible_text = value.get("visible_text")
    if not isinstance(visible_text, list):
        return "visible_text must be a list"
    for row in visible_text:
        if not isinstance(row, dict) or set(row) != {"text", "confidence"}:
            return "visible_text rows must contain only text and confidence"
        if not isinstance(row["text"], str) or not row["text"].strip() or row["confidence"] not in {"low", "medium", "high"}:
            return "visible_text row has invalid values"
    return None


def validate_prediction(value: Any, mode: str, frame_indices: list[int]) -> str | None:
    if mode == "frame":
        if len(frame_indices) != 1:
            return "frame mode requires exactly one expected frame index"
        return validate_frame_prediction(value, frame_indices[0])
    if not isinstance(value, dict) or set(value) != {"clip_summary_zh", "temporal_events", "frames"}:
        return "joint prediction must contain only clip_summary_zh, temporal_events, and frames"
    if not isinstance(value.get("clip_summary_zh"), str) or not value["clip_summary_zh"].strip():
        return "clip_summary_zh must be a non-empty string"
    if not isinstance(value.get("temporal_events"), list) or not all(
        isinstance(item, str) for item in value["temporal_events"]
    ):
        return "temporal_events must be a string list"
    frames = value.get("frames")
    if not isinstance(frames, list) or len(frames) != len(frame_indices):
        return "joint prediction frame count does not match the supplied images"
    for frame, expected_index in zip(frames, frame_indices):
        error = validate_frame_prediction(frame, expected_index)
        if error:
            return error
    return None


def require_local_endpoint(base_url: str) -> str:
    endpoint = base_url.rstrip("/")
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ValueError("Benchmark refuses non-loopback Ollama endpoints")
    if parsed.path not in {"", "/"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Ollama URL must not contain a path, credentials, query, or fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid Ollama port: {exc}") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Ollama port must be between 1 and 65535")
    return endpoint


def reject_cloud_model(model: str) -> None:
    lowered = model.lower()
    if lowered.endswith(":cloud") or "/cloud" in lowered or lowered.endswith("-cloud"):
        raise ValueError(f"Cloud model tags are forbidden: {model}")


class OllamaClient:
    def __init__(self, base_url: str = DEFAULT_OLLAMA_URL, timeout: int = 300) -> None:
        self.base_url = require_local_endpoint(base_url)
        self.timeout = max(10, min(int(timeout), 1200))

    def request(self, path: str, payload: dict[str, Any] | None = None, *, timeout: int | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers={"Content-Type": "application/json"} if body is not None else {},
            method="POST" if body is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:4000]
            raise RuntimeError(f"Ollama HTTP {exc.code}: {detail}") from exc
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Local Ollama request failed: {exc}") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Ollama response must be a JSON object")
        return result

    def version(self) -> dict[str, Any]:
        return self.request("/api/version", timeout=15)

    def tags(self) -> dict[str, Any]:
        return self.request("/api/tags", timeout=30)

    def ps(self) -> dict[str, Any]:
        try:
            return self.request("/api/ps", timeout=30)
        except RuntimeError as exc:
            return {"error": str(exc), "models": []}

    def model_info(self, model: str) -> dict[str, Any]:
        reject_cloud_model(model)
        rows = [row for row in self.tags().get("models") or [] if isinstance(row, dict)]
        exact = next(
            (row for row in rows if str(row.get("name") or row.get("model") or "") == model),
            None,
        )
        if exact is None and ":" not in model:
            exact = next(
                (
                    row
                    for row in rows
                    if str(row.get("name") or row.get("model") or "") == model
                    or str(row.get("name") or row.get("model") or "").startswith(f"{model}:")
                ),
                None,
            )
        if exact is None:
            raise ValueError(f"Model is not installed locally: {model}")
        resolved = str(exact.get("name") or exact.get("model") or model)
        reject_cloud_model(resolved)
        return {
            "requested_model": model,
            "resolved_model": resolved,
            "digest": str(exact.get("digest") or ""),
            "size_bytes": int(exact.get("size") or 0),
            "modified_at": exact.get("modified_at"),
            "details": exact.get("details") or {},
        }

    def unload(self, model: str) -> dict[str, Any]:
        return self.request(
            "/api/generate",
            {"model": model, "prompt": "", "stream": False, "keep_alive": 0},
            timeout=120,
        )

    def chat(
        self,
        *,
        model: str,
        image_paths: list[Path],
        expected_hashes: list[str],
        prompt: str,
        schema: dict[str, Any],
        options: dict[str, Any],
        system_prompt: str = SYSTEM_PROMPT,
    ) -> dict[str, Any]:
        if len(image_paths) != len(expected_hashes) or not image_paths:
            raise ValueError("image paths and hashes must be non-empty and have equal length")
        images: list[str] = []
        for path, expected_hash in zip(image_paths, expected_hashes):
            data = path.read_bytes()
            if not data or len(data) > MAX_IMAGE_BYTES:
                raise ValueError(f"Image is empty or too large: {path}")
            actual_hash = byte_sha256(data)
            if actual_hash != expected_hash:
                raise ValueError(f"Image hash mismatch: {path}")
            images.append(base64.b64encode(data).decode("ascii"))
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt, "images": images},
            ],
            "stream": False,
            "think": False,
            "format": schema,
            "keep_alive": KEEP_ALIVE,
            "options": options,
        }
        started = time.perf_counter()
        response = self.request("/api/chat", payload, timeout=self.timeout)
        wall_time_ms = round((time.perf_counter() - started) * 1000, 3)
        return {"response": response, "wall_time_ms": wall_time_ms}


def response_metrics(response: dict[str, Any], wall_time_ms: float) -> dict[str, Any]:
    return {
        "wall_time_ms": round(float(wall_time_ms), 3),
        "total_duration_ms": round(float(response.get("total_duration") or 0) / 1_000_000, 3),
        "load_duration_ms": round(float(response.get("load_duration") or 0) / 1_000_000, 3),
        "prompt_eval_duration_ms": round(float(response.get("prompt_eval_duration") or 0) / 1_000_000, 3),
        "eval_duration_ms": round(float(response.get("eval_duration") or 0) / 1_000_000, 3),
        "prompt_eval_count": int(response.get("prompt_eval_count") or 0),
        "eval_count": int(response.get("eval_count") or 0),
    }


def parse_prediction(response: dict[str, Any], mode: str, frame_indices: list[int]) -> tuple[dict[str, Any] | None, str | None]:
    if response.get("done") is False:
        return None, "Ollama returned an incomplete response (done=false), usually from context or runner limits"
    content = (response.get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        return None, "Ollama response content is empty"
    try:
        value = json.loads(content)
    except json.JSONDecodeError as exc:
        return None, f"Ollama returned invalid raw JSON: {exc}"
    error = validate_prediction(value, mode, frame_indices)
    return value, error


def frame_prompt(frame_index: int, timestamp: float) -> str:
    return (
        f"Inspect the supplied still as review frame {frame_index}. "
        f"Its source timestamp is {timestamp:.3f} seconds for ordering only, not visual evidence. "
        "Return the required grounded frame JSON."
    )


def joint_user_prompt(frame_rows: list[dict[str, Any]]) -> str:
    ordering = ", ".join(
        f"image {offset}=frame {int(frame['index'])} at {float(frame.get('time_seconds') or 0):.3f}s"
        for offset, frame in enumerate(frame_rows, 1)
    )
    return f"{JOINT_PROMPT}\nImage order: {ordering}"


def process_rss_snapshot() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,rss=,command="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc), "processes": [], "total_rss_bytes": 0}
    rows = []
    for line in proc.stdout.splitlines():
        if "ollama" not in line.lower():
            continue
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, rss_kib = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        rows.append({"pid": pid, "rss_bytes": rss_kib * 1024, "command": parts[2][:400]})
    return {"processes": rows, "total_rss_bytes": sum(row["rss_bytes"] for row in rows)}


def runtime_snapshot(client: OllamaClient, output_root: Path) -> dict[str, Any]:
    usage = shutil.disk_usage(output_root)
    return {
        "captured_at": utc_now(),
        "ollama_ps": client.ps(),
        "ollama_processes": process_rss_snapshot(),
        "disk": {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free},
    }


def require_free_space(path: Path, minimum_gib: float) -> None:
    free = shutil.disk_usage(path).free
    required = int(minimum_gib * 1024**3)
    if free < required:
        raise RuntimeError(
            f"System disk free space is below the benchmark floor: {free / 1024**3:.2f} GiB < {minimum_gib:.2f} GiB"
        )


def load_split_gold(gold_dir: Path, split: str, iteration: int) -> dict[str, Any]:
    if split == "holdout" and iteration < MIN_HOLDOUT_ITERATION:
        raise ValueError(f"Holdout is locked until iteration {MIN_HOLDOUT_ITERATION}")
    path = gold_dir.expanduser().resolve() / f"{split}.json"
    gold = read_json(path)
    if gold.get("split") != split:
        raise ValueError(f"Gold split mismatch: {path}")
    if split == "holdout" and iteration < int(gold.get("do_not_use_before_iteration") or MIN_HOLDOUT_ITERATION):
        raise ValueError(f"Holdout is locked until iteration {gold.get('do_not_use_before_iteration')}")
    return gold


def dataset_videos(dataset: dict[str, Any], split: str) -> list[dict[str, Any]]:
    videos = [row for row in dataset.get("videos") or [] if row.get("split") == split]
    if not videos:
        raise ValueError(f"Dataset has no videos in split: {split}")
    return videos


def request_id(clip_key: str, frame_indices: list[int], mode: str) -> str:
    suffix = "-".join(f"f{index:02d}" for index in frame_indices)
    return safe_slug(f"{mode}-{clip_key}-{suffix}")


def build_request_record(
    client: OllamaClient,
    *,
    model: str,
    mode: str,
    split: str,
    clip: dict[str, Any],
    frame_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    indices = [int(frame["index"]) for frame in frame_rows]
    image_paths = [Path(str(frame["review_path"])) for frame in frame_rows]
    expected_hashes = [str(frame["review_sha256"]) for frame in frame_rows]
    schema = frame_schema() if mode == "frame" else joint_schema(len(frame_rows))
    prompt = (
        frame_prompt(indices[0], float(frame_rows[0].get("time_seconds") or 0))
        if mode == "frame"
        else joint_user_prompt(frame_rows)
    )
    record: dict[str, Any] = {
        "schema_version": 1,
        "request_id": request_id(str(clip["clip_key"]), indices, mode),
        "started_at": utc_now(),
        "model": model,
        "mode": mode,
        "split": split,
        "clip_key": clip["clip_key"],
        "frame_indices": indices,
        "images": [
            {"path": str(path.resolve()), "sha256": digest}
            for path, digest in zip(image_paths, expected_hashes)
        ],
    }
    try:
        result = client.chat(
            model=model,
            image_paths=image_paths,
            expected_hashes=expected_hashes,
            prompt=prompt,
            schema=schema,
            options=dict(FRAME_OPTIONS if mode == "frame" else JOINT_OPTIONS),
        )
        response = result["response"]
        prediction, error = parse_prediction(response, mode, indices)
        record.update(
            {
                "success": error is None,
                "error": error,
                "prediction": prediction,
                "raw_response": response,
                "metrics": response_metrics(response, result["wall_time_ms"]),
            }
        )
    except Exception as exc:
        record.update(
            {
                "success": False,
                "error": f"{type(exc).__name__}: {exc}",
                "prediction": None,
                "raw_response": None,
                "metrics": {},
            }
        )
    record["finished_at"] = utc_now()
    return record


def _normalize_label(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value)).lower().strip()
    value = re.sub(r"[^0-9a-z\u3040-\u30ff\u3400-\u9fff]+", "_", value)
    return value.strip("_")


def concept_present(values: Iterable[str], concept: str, aliases: dict[str, tuple[str, ...]]) -> bool:
    candidates = (concept, concept.replace("_", " "), *(aliases.get(concept) or ()))
    normalized_candidates = [_normalize_label(item) for item in candidates if _normalize_label(item)]
    for value in values:
        normalized = _normalize_label(value)
        if concept == "people" and normalized in {"passenger_train", "passenger_vehicle", "passenger_luggage"}:
            continue
        if concept == "car" and ("car_number" in normalized or "train_car" in normalized):
            continue
        wrapped = f"_{normalized}_"
        for candidate in normalized_candidates:
            contains_cjk = bool(re.search(r"[\u3040-\u30ff\u3400-\u9fff]", candidate))
            if normalized == candidate or f"_{candidate}_" in wrapped or (contains_cjk and candidate in normalized):
                return True
    return False


def positive_claims(values: Iterable[str]) -> list[str]:
    negation = re.compile(
        r"(?:"
        r"(?:无|没有|未见|看不见)(?:(?:一|任何|明显|可见|具体|清晰)的?)?(?:人|乘客|旅客|游客|行人|人物)"
        r"|无可见|不可见|没有可见"
        r"|no[_ ]people|no (?:obvious |visible |clear )?(?:person|passenger|traveler|tourist|pedestrian|people)s?"
        r"|not visible|without"
        r")",
        flags=re.IGNORECASE,
    )
    claims: list[str] = []
    for value in values:
        clauses = re.split(r"[,，。；;!！?？]|\b(?:and|but)\b|(?:但是|并且|而且|但)", str(value), flags=re.IGNORECASE)
        claims.extend(clause.strip() for clause in clauses if clause.strip() and not negation.search(clause))
    return claims


def contains_han(value: str) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", value))


def normalized_repetition_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(character for character in normalized if character.isalnum())


def normalize_ocr(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(character for character in value if character.isalnum() or "\u3040" <= character <= "\u9fff")


def edit_distance(left: str, right: str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, 1):
        current = [row]
        for column, right_char in enumerate(right, 1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left_char != right_char),
                )
            )
        previous = current
    return previous[-1]


def prediction_frames(record: dict[str, Any]) -> list[dict[str, Any]]:
    prediction = record.get("prediction")
    if not isinstance(prediction, dict):
        return []
    if record.get("mode") == "frame":
        return [prediction]
    return prediction.get("frames") or []


def temporal_match(predicted: list[str], target: str) -> bool:
    def normalize_token(token: str) -> str:
        groups = {
            "approach": {"approach", "approaches", "approaching", "approached"},
            "leave": {"leave", "leaves", "leaving", "left", "depart", "departs", "departing", "departure"},
            "pass": {"pass", "passes", "passing", "passed"},
            "move": {"move", "moves", "moving", "moved"},
            "appear": {"appear", "appears", "appearing", "appeared"},
            "change": {"change", "changes", "changing", "changed"},
            "walk": {"walk", "walks", "walking", "walked"},
            "turn": {"turn", "turns", "turning", "turned"},
        }
        for canonical, values in groups.items():
            if token in values:
                return canonical
        return token

    target_tokens = [normalize_token(token) for token in _normalize_label(target).split("_") if len(token) > 2]
    if not target_tokens:
        return False
    for value in predicted:
        tokens = {normalize_token(token) for token in _normalize_label(value).split("_")}
        overlap = sum(token in tokens for token in target_tokens)
        if overlap / len(target_tokens) >= 0.6:
            return True
    return False


def retrieval_tokens(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    ascii_words = re.findall(r"[a-z0-9]+", normalized)
    han_runs = re.findall(r"[\u3400-\u9fff]+", normalized)
    han_tokens: list[str] = []
    for run in han_runs:
        han_tokens.extend(list(run))
        han_tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return ascii_words + han_tokens


def bm25_rank(query: str, documents: dict[str, str]) -> list[str]:
    tokenized = {key: retrieval_tokens(value) for key, value in documents.items()}
    if not tokenized:
        return []
    query_tokens = retrieval_tokens(query)
    document_count = len(tokenized)
    avg_length = sum(len(tokens) for tokens in tokenized.values()) / max(1, document_count)
    document_frequency = Counter()
    for tokens in tokenized.values():
        document_frequency.update(set(tokens))
    scores: dict[str, float] = {}
    for key, tokens in tokenized.items():
        frequencies = Counter(tokens)
        score = 0.0
        for token in query_tokens:
            frequency = frequencies[token]
            if not frequency:
                continue
            inverse = math.log(1 + (document_count - document_frequency[token] + 0.5) / (document_frequency[token] + 0.5))
            denominator = frequency + 1.5 * (1 - 0.75 + 0.75 * len(tokens) / max(1.0, avg_length))
            score += inverse * frequency * 2.5 / denominator
        scores[key] = score
    return sorted(scores, key=lambda key: (-scores[key], key))


def evaluate_records(records: list[dict[str, Any]], gold: dict[str, Any]) -> dict[str, Any]:
    successful = [record for record in records if record.get("success")]
    frame_map: dict[tuple[str, int], dict[str, Any]] = {}
    schema_frame_map: dict[tuple[str, int], dict[str, Any]] = {}
    attempted_frames: set[tuple[str, int]] = set()
    clip_records: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        clip_key = str(record["clip_key"])
        attempted_frames.update((clip_key, int(index)) for index in record.get("frame_indices") or [])
        if isinstance(record.get("prediction"), dict):
            clip_records.setdefault(clip_key, []).append(record)
        for frame in prediction_frames(record):
            if isinstance(frame, dict) and isinstance(frame.get("frame_index"), int):
                key = (clip_key, int(frame["frame_index"]))
                frame_map[key] = frame
                if record.get("success"):
                    schema_frame_map[key] = frame

    counts = Counter()
    hard_conflicts: list[dict[str, Any]] = []
    ocr_rows: list[dict[str, Any]] = []
    documents: dict[str, str] = {}
    joint_repetition_rows: list[dict[str, Any]] = []
    for record in records:
        if record.get("mode") != "joint" or not isinstance(record.get("prediction"), dict):
            continue
        frames = prediction_frames(record)
        summaries = [normalized_repetition_text(str(frame.get("summary_zh") or "")) for frame in frames]
        fact_sets = [
            tuple(sorted(normalized_repetition_text(str(fact)) for fact in frame.get("facts") or []))
            for frame in frames
        ]
        repeated_summaries = len(summaries) - len(set(summaries))
        repeated_fact_sets = len(fact_sets) - len(set(fact_sets))
        counts["joint_records"] += 1
        counts["joint_frames"] += len(frames)
        counts["repeated_normalized_summaries"] += repeated_summaries
        counts["repeated_normalized_fact_sets"] += repeated_fact_sets
        if repeated_summaries or repeated_fact_sets:
            joint_repetition_rows.append(
                {
                    "clip_key": record.get("clip_key"),
                    "request_id": record.get("request_id"),
                    "frame_count": len(frames),
                    "repeated_normalized_summary_count": repeated_summaries,
                    "repeated_normalized_fact_set_count": repeated_fact_sets,
                }
            )
    for clip in gold.get("clips") or []:
        clip_key = str(clip["clip_key"])
        clip_text_parts: list[str] = []
        all_facts: list[str] = []
        for gold_frame in clip.get("frames") or []:
            counts["expected_frames"] += 1
            key = (clip_key, int(gold_frame["index"]))
            if key not in attempted_frames:
                continue
            counts["attempted_frames"] += 1
            for concept in gold_frame.get("required") or []:
                counts["required_total"] += 1
            for concept in gold_frame.get("optional") or []:
                counts["optional_total"] += 1
            counts["people_total"] += 1
            counts["quality_total"] += len(gold_frame.get("quality") or [])
            frame = frame_map.get(key)
            if frame is None:
                continue
            counts["semantic_frames"] += 1
            if key in schema_frame_map:
                counts["covered_frames"] += 1
            facts = [str(item) for item in frame.get("facts") or []]
            fact_evidence = positive_claims([
                *facts,
                str(frame.get("summary_zh") or ""),
                str(frame.get("time_of_day") or ""),
                str(frame.get("setting") or ""),
            ])
            quality = [str(item) for item in frame.get("quality_issues") or []]
            quality_evidence = [*quality, str(frame.get("summary_zh") or "")]
            all_facts.extend(fact_evidence)
            clip_text_parts.extend([str(frame.get("summary_zh") or ""), *facts, *quality])
            if contains_han(str(frame.get("summary_zh") or "")):
                counts["chinese_summaries"] += 1
            counts["summary_count"] += 1
            for concept in gold_frame.get("required") or []:
                if concept_present(fact_evidence, str(concept), CONCEPT_ALIASES):
                    counts["required_hits"] += 1
            for concept in gold_frame.get("optional") or []:
                if concept_present(fact_evidence, str(concept), CONCEPT_ALIASES):
                    counts["optional_hits"] += 1
            minimum = int(gold_frame.get("people_min") or 0)
            maximum = int(gold_frame.get("people_max") or 0)
            people_count = int(frame.get("people_count") or 0)
            if minimum <= people_count <= maximum:
                counts["people_correct"] += 1
            for issue in gold_frame.get("quality") or []:
                if concept_present(quality_evidence, str(issue), QUALITY_ALIASES):
                    counts["quality_hits"] += 1
            visible_text = [str(row.get("text") or "") for row in frame.get("visible_text") or []]
            clip_text_parts.extend(visible_text)

        positive_summary_claims = []
        for record in clip_records.get(clip_key) or []:
            for frame in prediction_frames(record):
                summary = str(frame.get("summary_zh") or "")
                positive_summary_claims.extend(positive_claims([summary]))
        for concept in clip.get("forbidden_concepts") or []:
            if concept_present([*all_facts, *positive_summary_claims], str(concept), CONCEPT_ALIASES):
                counts["hard_conflicts"] += 1
                hard_conflicts.append({"clip_key": clip_key, "forbidden_concept": concept})

        predicted_temporal: list[str] = []
        for record in clip_records.get(clip_key) or []:
            prediction = record.get("prediction") or {}
            if record.get("mode") == "joint":
                predicted_temporal.extend(str(item) for item in prediction.get("temporal_events") or [])
                clip_text_parts.append(str(prediction.get("clip_summary_zh") or ""))
        for event in clip.get("temporal_events") or []:
            counts["temporal_total"] += 1
            if temporal_match(predicted_temporal, str(event)):
                counts["temporal_hits"] += 1
        expected_temporal = [str(event) for event in clip.get("temporal_events") or []]
        for event in predicted_temporal:
            counts["temporal_predicted_total"] += 1
            if temporal_match(expected_temporal, event):
                counts["temporal_predicted_hits"] += 1

        for target in clip.get("ocr_targets") or []:
            target_text = normalize_ocr(str(target.get("text") or ""))
            candidates: list[str] = []
            covered_target_frame = False
            for frame_index in target.get("frame_indices") or []:
                key = (clip_key, int(frame_index))
                if key in attempted_frames:
                    covered_target_frame = True
                frame = frame_map.get(key)
                if frame:
                    candidates.extend(normalize_ocr(str(row.get("text") or "")) for row in frame.get("visible_text") or [])
            if not covered_target_frame:
                counts["ocr_unscored_targets"] += 1
                continue
            candidates = [candidate for candidate in candidates if candidate]
            distance = min(
                len(target_text),
                min(
                    (0 if target_text and target_text in candidate else edit_distance(target_text, candidate) for candidate in candidates),
                    default=len(target_text),
                ),
            )
            counts["ocr_target_characters"] += len(target_text)
            counts["ocr_edit_distance"] += distance
            counts["ocr_targets"] += 1
            if distance == 0:
                counts["ocr_exact"] += 1
            ocr_rows.append(
                {
                    "clip_key": clip_key,
                    "target": target.get("text"),
                    "best_distance": distance,
                    "target_characters": len(target_text),
                    "candidate_count": len(candidates),
                }
            )
        documents[clip_key] = " ".join(clip_text_parts)

    reciprocal_ranks: list[float] = []
    recall_at_5_hits = 0
    retrieval_rows = []
    for query in gold.get("retrieval_queries") or []:
        ranking = bm25_rank(str(query.get("query_zh") or ""), documents)
        relevant = {str(key) for key in query.get("relevant_clip_keys") or []}
        first_rank = next((index for index, key in enumerate(ranking, 1) if key in relevant), None)
        reciprocal = 1 / first_rank if first_rank else 0.0
        reciprocal_ranks.append(reciprocal)
        if any(key in relevant for key in ranking[:5]):
            recall_at_5_hits += 1
        retrieval_rows.append(
            {"query_zh": query.get("query_zh"), "ranking": ranking[:5], "first_relevant_rank": first_rank}
        )

    def ratio(numerator: str, denominator: str) -> float | None:
        return round(counts[numerator] / counts[denominator], 6) if counts[denominator] else None

    wall_times = [float((record.get("metrics") or {}).get("wall_time_ms") or 0) for record in records]
    return {
        "request_count": len(records),
        "successful_request_count": len(successful),
        "raw_json_schema_success_rate": round(len(successful) / len(records), 6) if records else 0.0,
        "frame_coverage_rate": ratio("covered_frames", "expected_frames"),
        "semantic_frame_coverage_rate": ratio("semantic_frames", "expected_frames"),
        "attempted_frame_count": counts["attempted_frames"],
        "required_fact_recall": ratio("required_hits", "required_total"),
        "optional_fact_recall": ratio("optional_hits", "optional_total"),
        "people_count_accuracy": ratio("people_correct", "people_total"),
        "quality_issue_recall": ratio("quality_hits", "quality_total"),
        "chinese_summary_rate": ratio("chinese_summaries", "summary_count"),
        "hard_conflict_count": counts["hard_conflicts"],
        "hard_conflicts": hard_conflicts,
        "temporal_event_recall": ratio("temporal_hits", "temporal_total"),
        "temporal_event_precision": ratio("temporal_predicted_hits", "temporal_predicted_total"),
        "joint_repetition_gate_pass": (
            counts["repeated_normalized_summaries"] == 0 and counts["repeated_normalized_fact_sets"] == 0
            if counts["joint_records"]
            else None
        ),
        "repeated_normalized_summary_rate": ratio("repeated_normalized_summaries", "joint_frames"),
        "repeated_normalized_fact_set_rate": ratio("repeated_normalized_fact_sets", "joint_frames"),
        "joint_repetition_details": joint_repetition_rows,
        "ocr_character_error_rate": (
            round(counts["ocr_edit_distance"] / counts["ocr_target_characters"], 6)
            if counts["ocr_target_characters"]
            else None
        ),
        "ocr_exact_rate": ratio("ocr_exact", "ocr_targets"),
        "ocr_details": ocr_rows,
        "retrieval_recall_at_5": round(recall_at_5_hits / len(reciprocal_ranks), 6) if reciprocal_ranks else None,
        "retrieval_mrr": round(statistics.fmean(reciprocal_ranks), 6) if reciprocal_ranks else None,
        "retrieval_details": retrieval_rows,
        "mean_wall_time_ms": round(statistics.fmean(wall_times), 3) if wall_times else None,
        "counts": dict(counts),
    }


def percentile(values: list[float], percentage: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    position = (len(ordered) - 1) * percentage
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(ordered[lower], 3)
    weight = position - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 3)


def summarize_performance(records: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for temperature in ("cold", "warm"):
        selected = [record for record in records if record.get("temperature") == temperature]
        successful = [record for record in selected if record.get("success")]
        wall = [float((record.get("metrics") or {}).get("wall_time_ms") or 0) for record in successful]
        load = [float((record.get("metrics") or {}).get("load_duration_ms") or 0) for record in successful]
        result[temperature] = {
            "request_count": len(selected),
            "success_count": len(successful),
            "wall_time_p50_ms": percentile(wall, 0.50),
            "wall_time_p95_ms": percentile(wall, 0.95),
            "load_duration_p50_ms": percentile(load, 0.50),
            "samples": wall,
        }
    return result


def run_directory(
    output_root: Path,
    model_info: dict[str, Any],
    kind: str,
    mode: str,
    split: str,
    run_id: str | None,
) -> Path:
    digest = str(model_info.get("digest") or "unknown")[:12]
    model_dir = output_root / "runs" / f"{safe_slug(str(model_info['resolved_model']))}-{digest}"
    identifier = safe_slug(run_id or f"{kind}-{mode}-{split}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{time.time_ns() % 1_000_000:06d}")
    return model_dir / identifier


def ensure_run_manifest(run_dir: Path, manifest: dict[str, Any], *, resume: bool) -> dict[str, Any]:
    path = run_dir / "run_manifest.json"
    config_hash = canonical_sha256(manifest["configuration"])
    manifest["configuration_sha256"] = config_hash
    if path.exists():
        if not resume:
            raise FileExistsError(f"Run already exists; pass --resume to continue: {run_dir}")
        existing = read_json(path)
        if existing.get("configuration_sha256") != config_hash:
            raise ValueError("Resume configuration does not match the existing run")
        return existing
    run_dir.mkdir(parents=True, exist_ok=False)
    manifest.update({"created_at": utc_now(), "status": "running", "completed_at": None})
    write_json(path, manifest)
    return manifest


def save_record(run_dir: Path, record: dict[str, Any]) -> None:
    write_json(run_dir / "raw" / f"{record['request_id']}.json", record)


def load_or_request(
    run_dir: Path,
    client: OllamaClient,
    *,
    model: str,
    mode: str,
    split: str,
    clip: dict[str, Any],
    frames: list[dict[str, Any]],
    resume: bool,
) -> dict[str, Any]:
    identifier = request_id(str(clip["clip_key"]), [int(frame["index"]) for frame in frames], mode)
    path = run_dir / "raw" / f"{identifier}.json"
    if resume and path.is_file():
        return read_json(path)
    record = build_request_record(
        client,
        model=model,
        mode=mode,
        split=split,
        clip=clip,
        frame_rows=frames,
    )
    save_record(run_dir, record)
    return record


def run_accuracy_or_screen(
    *,
    client: OllamaClient,
    dataset_path: Path,
    gold_dir: Path,
    output_root: Path,
    model: str,
    mode: str,
    split: str,
    iteration: int,
    kind: str,
    run_id: str | None,
    resume: bool,
    minimum_free_gib: float,
) -> dict[str, Any]:
    output_root = validate_benchmark_output(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    require_free_space(output_root, minimum_free_gib)
    model_info = client.model_info(model)
    dataset = read_json(dataset_path)
    gold = load_split_gold(gold_dir, split, iteration)
    if gold.get("dataset_sha256") != dataset.get("dataset_sha256"):
        raise ValueError("Gold and dataset hashes do not match")
    videos = dataset_videos(dataset, split)
    if kind == "screen":
        if mode != "frame":
            raise ValueError("Quick screen currently uses frame mode only")
        preferred = [(0, 1), (1, 0), (2, 2), (4, 4), (5, 3), (6, 3)]
        items = [(videos[clip_offset], [videos[clip_offset]["frames"][frame_offset]]) for clip_offset, frame_offset in preferred if clip_offset < len(videos)]
    elif mode == "frame":
        items = [(clip, [frame]) for clip in videos for frame in clip.get("frames") or []]
    else:
        items = [(clip, list(clip.get("frames") or [])) for clip in videos]

    run_dir = run_directory(output_root, model_info, kind, mode, split, run_id)
    configuration = {
        "benchmark_version": BENCHMARK_VERSION,
        "kind": kind,
        "mode": mode,
        "split": split,
        "iteration": iteration,
        "model": model_info,
        "dataset_path": str(dataset_path.expanduser().resolve()),
        "dataset_sha256": dataset.get("dataset_sha256"),
        "gold_path": str((gold_dir / f"{split}.json").resolve()),
        "gold_byte_sha256": sha256_file(gold_dir / f"{split}.json"),
        "prompt_sha256": prompt_sha256(mode),
        "schema_sha256": canonical_sha256(frame_schema() if mode == "frame" else joint_schema(7)),
        "options": FRAME_OPTIONS if mode == "frame" else JOINT_OPTIONS,
    }
    manifest = ensure_run_manifest(
        run_dir,
        {
            "schema_version": 1,
            "configuration": configuration,
            "ollama_version": client.version(),
            "runtime_before": runtime_snapshot(client, output_root),
        },
        resume=resume,
    )
    records: list[dict[str, Any]] = []
    consecutive_failures = 0
    for clip, frames in items:
        record = load_or_request(
            run_dir,
            client,
            model=str(model_info["resolved_model"]),
            mode=mode,
            split=split,
            clip=clip,
            frames=frames,
            resume=resume,
        )
        records.append(record)
        consecutive_failures = 0 if record.get("success") else consecutive_failures + 1
        write_json(
            run_dir / "progress.json",
            {
                "updated_at": utc_now(),
                "completed_requests": len(records),
                "total_requests": len(items),
                "successful_requests": sum(bool(row.get("success")) for row in records),
                "last_request_id": record.get("request_id"),
            },
        )
        if consecutive_failures >= 3:
            break

    evaluation = evaluate_records(records, gold)
    report = {
        "schema_version": 1,
        "run_dir": str(run_dir),
        "configuration": configuration,
        "evaluation": evaluation,
        "request_errors": [
            {"request_id": row.get("request_id"), "error": row.get("error")}
            for row in records
            if not row.get("success")
        ],
        "runtime_after": runtime_snapshot(client, output_root),
    }
    write_json(run_dir / "report.json", report)
    manifest.update(
        {
            "status": "completed" if len(records) == len(items) else "incomplete",
            "completed_at": utc_now(),
            "request_count": len(records),
            "expected_request_count": len(items),
            "successful_request_count": sum(bool(row.get("success")) for row in records),
            "report_path": str((run_dir / "report.json").resolve()),
        }
    )
    write_json(run_dir / "run_manifest.json", manifest)
    return report


def performance_target(dataset: dict[str, Any], mode: str) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    videos = dataset_videos(dataset, "development")
    if mode == "joint":
        clip = videos[min(6, len(videos) - 1)]
        return "development", clip, list(clip.get("frames") or [])
    clip = videos[min(1, len(videos) - 1)]
    frames = clip.get("frames") or []
    return "development", clip, [frames[0]]


def run_performance(
    *,
    client: OllamaClient,
    dataset_path: Path,
    output_root: Path,
    model: str,
    mode: str,
    repetitions: int,
    run_id: str | None,
    minimum_free_gib: float,
    keep_loaded: bool,
) -> dict[str, Any]:
    output_root = validate_benchmark_output(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    require_free_space(output_root, minimum_free_gib)
    model_info = client.model_info(model)
    dataset = read_json(dataset_path)
    split, clip, frames = performance_target(dataset, mode)
    run_dir = run_directory(output_root, model_info, "performance", mode, split, run_id)
    configuration = {
        "benchmark_version": BENCHMARK_VERSION,
        "kind": "performance",
        "mode": mode,
        "split": split,
        "model": model_info,
        "dataset_path": str(dataset_path.expanduser().resolve()),
        "dataset_sha256": dataset.get("dataset_sha256"),
        "prompt_sha256": prompt_sha256(mode),
        "schema_sha256": canonical_sha256(frame_schema() if mode == "frame" else joint_schema(len(frames))),
        "options": FRAME_OPTIONS if mode == "frame" else JOINT_OPTIONS,
        "repetitions": repetitions,
        "target_clip_key": clip.get("clip_key"),
        "target_frame_indices": [frame.get("index") for frame in frames],
    }
    manifest = ensure_run_manifest(
        run_dir,
        {
            "schema_version": 1,
            "configuration": configuration,
            "ollama_version": client.version(),
            "runtime_before": runtime_snapshot(client, output_root),
        },
        resume=False,
    )
    records: list[dict[str, Any]] = []
    for temperature in ("cold", "warm"):
        for repetition in range(1, repetitions + 1):
            if temperature == "cold":
                try:
                    client.unload(str(model_info["resolved_model"]))
                    time.sleep(0.5)
                except RuntimeError:
                    pass
            record = build_request_record(
                client,
                model=str(model_info["resolved_model"]),
                mode=mode,
                split=split,
                clip=clip,
                frame_rows=frames,
            )
            record["temperature"] = temperature
            record["repetition"] = repetition
            record["request_id"] = f"{temperature}-{repetition:02d}-{record['request_id']}"
            save_record(run_dir, record)
            records.append(record)
    summary = summarize_performance(records)
    runtime_after = runtime_snapshot(client, output_root)
    if not keep_loaded:
        try:
            client.unload(str(model_info["resolved_model"]))
        except RuntimeError:
            pass
    report = {
        "schema_version": 1,
        "run_dir": str(run_dir),
        "configuration": configuration,
        "performance": summary,
        "runtime_after": runtime_after,
        "request_errors": [
            {"request_id": row.get("request_id"), "error": row.get("error")}
            for row in records
            if not row.get("success")
        ],
    }
    write_json(run_dir / "report.json", report)
    manifest.update(
        {
            "status": "completed",
            "completed_at": utc_now(),
            "request_count": len(records),
            "successful_request_count": sum(bool(row.get("success")) for row in records),
            "report_path": str((run_dir / "report.json").resolve()),
        }
    )
    write_json(run_dir / "run_manifest.json", manifest)
    return report


def reevaluate_run(run_dir: Path, gold_dir: Path, *, iteration: int) -> dict[str, Any]:
    run_dir = validate_benchmark_output(run_dir)
    manifest = read_json(run_dir / "run_manifest.json")
    configuration = manifest.get("configuration") or {}
    split = str(configuration.get("split") or "")
    kind = str(configuration.get("kind") or "")
    if kind not in {"screen", "accuracy"} or split not in {"development", "validation", "holdout"}:
        raise ValueError("Only screen or accuracy runs with a gold split can be reevaluated")
    gold = load_split_gold(gold_dir, split, iteration)
    raw_dir = run_dir / "raw"
    records = []
    for path in sorted(raw_dir.glob("*.json")):
        record = read_json(path)
        raw_response = record.get("raw_response")
        mode = str(record.get("mode") or "")
        frame_indices = [int(value) for value in record.get("frame_indices") or []]
        if isinstance(raw_response, dict) and mode in {"frame", "joint"} and frame_indices:
            prediction, error = parse_prediction(raw_response, mode, frame_indices)
            record = {**record, "success": error is None, "error": error, "prediction": prediction}
        records.append(record)
    if not records:
        raise ValueError(f"Run has no raw request records: {run_dir}")
    script_hash = sha256_file(Path(__file__).resolve())
    report = {
        "schema_version": 1,
        "reevaluated_at": utc_now(),
        "run_dir": str(run_dir),
        "run_configuration_sha256": manifest.get("configuration_sha256"),
        "evaluator_script_sha256": script_hash,
        "gold_path": str((gold_dir / f"{split}.json").resolve()),
        "gold_byte_sha256": sha256_file(gold_dir / f"{split}.json"),
        "evaluation": evaluate_records(records, gold),
    }
    output = run_dir / "evaluations" / f"evaluation-{script_hash[:12]}.json"
    write_json(output, report)
    report["report_path"] = str(output.resolve())
    return report


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--mode", choices=("frame", "joint"), required=True)
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--minimum-free-gib", type=float, default=30.0)
    parser.add_argument("--run-id")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    for command in ("screen", "accuracy"):
        subparser = subparsers.add_parser(command)
        add_common_arguments(subparser)
        subparser.add_argument("--gold-dir", required=True, type=Path)
        subparser.add_argument("--split", choices=("development", "validation", "holdout"), default="development")
        subparser.add_argument("--iteration", type=int, default=1)
        subparser.add_argument("--resume", action="store_true")

    performance_parser = subparsers.add_parser("performance")
    add_common_arguments(performance_parser)
    performance_parser.add_argument("--repetitions", type=int, default=3)
    performance_parser.add_argument("--keep-loaded", action="store_true")

    evaluate_parser = subparsers.add_parser("evaluate")
    evaluate_parser.add_argument("--run", required=True, type=Path)
    evaluate_parser.add_argument("--gold-dir", required=True, type=Path)
    evaluate_parser.add_argument("--iteration", type=int, default=1)

    args = parser.parse_args(argv)
    try:
        if args.command == "evaluate":
            report = reevaluate_run(args.run, args.gold_dir, iteration=max(1, args.iteration))
        else:
            client = OllamaClient(args.ollama_url, timeout=args.timeout)
        if args.command in {"screen", "accuracy"}:
            report = run_accuracy_or_screen(
                client=client,
                dataset_path=args.dataset,
                gold_dir=args.gold_dir,
                output_root=args.output,
                model=args.model,
                mode=args.mode,
                split=args.split,
                iteration=max(1, args.iteration),
                kind=args.command,
                run_id=args.run_id,
                resume=args.resume,
                minimum_free_gib=max(0.0, args.minimum_free_gib),
            )
        elif args.command == "performance":
            report = run_performance(
                client=client,
                dataset_path=args.dataset,
                output_root=args.output,
                model=args.model,
                mode=args.mode,
                repetitions=max(1, min(args.repetitions, 10)),
                run_id=args.run_id,
                minimum_free_gib=max(0.0, args.minimum_free_gib),
                keep_loaded=args.keep_loaded,
            )
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    report_path = report.get("report_path") or str(Path(report["run_dir"]) / "report.json")
    print(json.dumps({"success": True, "report_path": str(report_path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
