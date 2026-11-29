#!/usr/bin/env python3
"""Independent local visual review for semantic-index frame observations."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sys
import time
import unicodedata
import urllib.error
from pathlib import Path
from typing import Any


SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

import semantic_frame_contract


DEFAULT_REVIEW_MODEL = "gemma4:12b"
REVIEW_PROMPT_VERSION = "blind-machine-review-v1"
REVIEW_SCHEMA_VERSION = "1"
EXPLANATION_PROMPT_VERSION = "machine-conflict-explanation-v1"
REVIEW_INFERENCE_OPTIONS = {"temperature": 0, "num_ctx": 8192}
EXPLANATION_INFERENCE_OPTIONS = {"temperature": 0, "num_ctx": 8192, "num_predict": 512}

EXPLANATION_SYSTEM_PROMPT = """You explain conflicts between a generator's
frame observation and an independent blind reviewer observation. Use only the
supplied image pixels and the two JSON observations. Explain the listed
deterministic conflicts briefly in Chinese. Do not override their severity,
invent new facts, infer metadata, or claim audio. Return only matching JSON."""

EXPLANATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "conflict_explanations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string", "minLength": 1},
                    "explanation_zh": {"type": "string", "minLength": 1},
                },
                "required": ["field", "explanation_zh"],
                "additionalProperties": False,
            },
        },
        "uncertainties": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["conflict_explanations", "uncertainties"],
    "additionalProperties": False,
}

CATEGORY_PATTERNS: dict[str, tuple[str, ...]] = {
    "people": ("person", "people", "passenger", "pedestrian", "traveler", "tourist", "人", "乘客", "行人", "游客"),
    "train": ("train", "railcar", "locomotive", "列车", "火车"),
    "car": ("car", "automobile", "vehicle", "sedan", "van", "汽车", "车辆", "面包车"),
    "railway_station": ("railway station", "train station", "station platform", "rail platform", "火车站", "铁路站", "站台", "月台"),
    "train_interior": ("train interior", "inside train", "train carriage", "列车内", "车厢内", "火车车厢"),
    "city_street": ("city street", "urban street", "commercial street", "城市街道", "商业街"),
    "beach": ("beach", "seashore", "sandy shore", "沙滩", "海滩"),
    "torii": ("torii", "鸟居"),
    "shrine": ("shrine", "神社"),
    "snow": ("snow", "snowfall", "snowy", "雪", "积雪", "降雪"),
}

INCOMPATIBLE_CATEGORIES: dict[str, tuple[str, ...]] = {
    "railway_station": ("beach", "torii", "shrine"),
    "train_interior": ("beach", "city_street", "torii", "shrine"),
    "city_street": ("train_interior", "torii", "shrine"),
    "beach": ("railway_station", "train_interior", "torii", "shrine"),
    "torii": ("railway_station", "train_interior", "city_street", "beach"),
    "shrine": ("railway_station", "train_interior", "city_street", "beach"),
}

QUALITY_GROUPS: dict[str, tuple[str, ...]] = {
    "mild_blur": ("mild blur", "slight blur", "mild_motion_blur", "轻微模糊", "轻微运动模糊"),
    "severe_blur": ("severe blur", "heavy blur", "very blurry", "out of focus", "unusable", "严重模糊", "严重失焦", "不可用"),
}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def review_runtime_configuration(local_vision: Any, model: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    selected = model or DEFAULT_REVIEW_MODEL
    status = local_vision.status(model=selected)
    details = status.get("model_details") or {}
    runtime = {
        "prompt_version": REVIEW_PROMPT_VERSION,
        "schema_version": REVIEW_SCHEMA_VERSION,
        "model_tag": str(status.get("resolved_model") or status.get("model") or selected),
        "model_digest": status.get("model_digest"),
        "model_family": details.get("family"),
        "model_families": details.get("families") or [],
        "prompt_sha256": hashlib.sha256(str(getattr(local_vision, "SYSTEM_PROMPT", "")).encode("utf-8")).hexdigest(),
        "schema_sha256": sha256_json(getattr(local_vision, "FRAME_OBSERVATION_SCHEMA", {})),
        "explanation_prompt_version": EXPLANATION_PROMPT_VERSION,
        "explanation_prompt_sha256": hashlib.sha256(EXPLANATION_SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
        "explanation_schema_sha256": sha256_json(EXPLANATION_SCHEMA),
        "inference": dict(REVIEW_INFERENCE_OPTIONS),
        "local_only": bool(status.get("local_only")),
        "available": bool(status.get("success")),
    }
    runtime["configuration_sha256"] = sha256_json(runtime)
    return runtime, status


def select_review_frames(frames: list[dict[str, Any]], policy: str) -> list[dict[str, Any]]:
    candidates = [frame for frame in frames if isinstance((frame.get("vision") or {}).get("observation"), dict)]
    if policy == "all" or len(candidates) <= 3:
        return candidates
    if policy == "keyframes":
        offsets = sorted({0, len(candidates) // 2, len(candidates) - 1})
        return [candidates[offset] for offset in offsets]
    if policy != "suspicious":
        raise ValueError(f"Unsupported review frame policy: {policy}")
    suspicious = []
    for frame in candidates:
        observation = (frame.get("vision") or {}).get("observation") or {}
        low_ocr = any(str(row.get("confidence") or "") == "low" for row in observation.get("visible_text") or [] if isinstance(row, dict))
        if observation.get("uncertainties") or observation.get("quality_issues") or low_ocr:
            suspicious.append(frame)
    if suspicious:
        return suspicious
    return [candidates[0], candidates[len(candidates) // 2], candidates[-1]]


def normalize_text(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value)).casefold()
    return re.sub(r"\s+", " ", normalized).strip()


def observation_evidence(observation: dict[str, Any]) -> str:
    values = [
        observation.get("summary"),
        observation.get("scene"),
        observation.get("composition"),
        observation.get("camera_view"),
        observation.get("lighting"),
        *(observation.get("facts") or []),
        *(observation.get("visible_subjects") or []),
        *(observation.get("actions") or []),
    ]
    return normalize_text(" | ".join(str(value) for value in values if value))


def categories(observation: dict[str, Any]) -> set[str]:
    evidence = observation_evidence(observation)
    result: set[str] = set()
    for category, patterns in CATEGORY_PATTERNS.items():
        if any(normalize_text(pattern) in evidence for pattern in patterns):
            result.add(category)
    if int(observation.get("people_count") or 0) > 0:
        result.add("people")
    return result


def normalize_ocr(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(character for character in normalized if character.isalnum() or "\u3040" <= character <= "\u9fff")


def quality_groups(observation: dict[str, Any]) -> set[str]:
    evidence = normalize_text(" | ".join(str(value) for value in observation.get("quality_issues") or []))
    return {
        group
        for group, patterns in QUALITY_GROUPS.items()
        if any(normalize_text(pattern) in evidence for pattern in patterns)
    }


def compare_observations(generator: dict[str, Any], reviewer: dict[str, Any], frame_index: int) -> dict[str, Any]:
    conflicts: list[dict[str, Any]] = []
    unconfirmed: list[dict[str, Any]] = []

    def conflict(field: str, generated: Any, reviewed: Any, severity: str, reason: str) -> None:
        conflicts.append(
            {
                "field": field,
                "frame_index": frame_index,
                "generator_value": generated,
                "reviewer_value": reviewed,
                "severity": severity,
                "reason": reason,
            }
        )

    generated_time = str(generator.get("time_of_day") or "unknown")
    reviewed_time = str(reviewer.get("time_of_day") or "unknown")
    if generated_time != "unknown" and reviewed_time != "unknown" and generated_time != reviewed_time:
        severity = "hard" if {generated_time, reviewed_time} == {"day", "night"} else "mild"
        conflict("time_of_day", generated_time, reviewed_time, severity, "time-of-day disagreement")

    generated_setting = str(generator.get("setting") or "unknown")
    reviewed_setting = str(reviewer.get("setting") or "unknown")
    compatible_settings = generated_setting == reviewed_setting or "unknown" in {generated_setting, reviewed_setting} or "mixed" in {generated_setting, reviewed_setting}
    if not compatible_settings:
        severity = "hard" if {generated_setting, reviewed_setting} == {"indoor", "outdoor"} else "mild"
        conflict("setting", generated_setting, reviewed_setting, severity, "indoor/outdoor disagreement")

    generated_people = int(generator.get("people_count") or 0)
    reviewed_people = int(reviewer.get("people_count") or 0)
    if (generated_people > 0) != (reviewed_people > 0):
        conflict("people_presence", generated_people, reviewed_people, "hard", "visible-person presence disagreement")
    elif generated_people > 0 and generated_people != reviewed_people:
        conflict("people_count", generated_people, reviewed_people, "mild", "visible-person count disagreement")

    generator_categories = categories(generator)
    reviewer_categories = categories(reviewer)
    for generated_category in sorted(generator_categories):
        opposites = set(INCOMPATIBLE_CATEGORIES.get(generated_category, ()))
        found = sorted(opposites & reviewer_categories)
        if found:
            conflict("scene_category", generated_category, found, "hard", "mutually incompatible scene categories")
        elif generated_category not in reviewer_categories:
            unconfirmed.append({"field": "scene_category", "generator_value": generated_category})

    generator_text = [normalize_ocr(row.get("text")) for row in generator.get("visible_text") or [] if isinstance(row, dict)]
    reviewer_text = [normalize_ocr(row.get("text")) for row in reviewer.get("visible_text") or [] if isinstance(row, dict)]
    reviewer_text = [value for value in reviewer_text if value]
    for raw, normalized in zip(generator.get("visible_text") or [], generator_text):
        if normalized and not any(normalized in value or value in normalized for value in reviewer_text):
            conflict("visible_text", raw.get("text") if isinstance(raw, dict) else raw, reviewer_text, "mild", "generator OCR is not independently confirmed")

    generator_quality = quality_groups(generator)
    reviewer_quality = quality_groups(reviewer)
    if "mild_blur" in generator_quality and "severe_blur" in reviewer_quality:
        conflict("quality_issues", "mild_blur", "severe_blur", "mild", "blur severity disagreement")
    if "severe_blur" in generator_quality and "mild_blur" in reviewer_quality:
        conflict("quality_issues", "severe_blur", "mild_blur", "mild", "blur severity disagreement")

    verdict = "pass"
    if any(row["severity"] == "hard" for row in conflicts):
        verdict = "fail"
    elif conflicts:
        verdict = "needs_review"
    return {
        "frame_index": frame_index,
        "verdict": verdict,
        "conflicts": conflicts,
        "unconfirmed": unconfirmed,
        "generator_categories": sorted(generator_categories),
        "reviewer_categories": sorted(reviewer_categories),
    }


def _validate_explanation(value: Any) -> str | None:
    if not isinstance(value, dict) or set(value) != {"conflict_explanations", "uncertainties"}:
        return "explanation fields differ"
    if not isinstance(value["conflict_explanations"], list) or not isinstance(value["uncertainties"], list):
        return "explanation lists are invalid"
    if not all(isinstance(item, str) for item in value["uncertainties"]):
        return "explanation uncertainties must be strings"
    for row in value["conflict_explanations"]:
        if not isinstance(row, dict) or set(row) != {"field", "explanation_zh"}:
            return "conflict explanation fields differ"
        if not all(isinstance(row[key], str) and row[key].strip() for key in row):
            return "conflict explanation values must be non-empty strings"
    return None


def explain_conflicts(
    local_vision: Any,
    *,
    image_path: str,
    model: str,
    generator: dict[str, Any],
    reviewer: dict[str, Any],
    conflicts: list[dict[str, Any]],
    timeout: int,
) -> dict[str, Any]:
    endpoint = str(getattr(local_vision, "DEFAULT_OLLAMA_URL", "http://127.0.0.1:11434")).rstrip("/")
    endpoint_error = local_vision._local_endpoint_error(endpoint)
    if endpoint_error:
        return {"success": False, "error": endpoint_error, "local_only": False}
    path, path_error = local_vision._validated_image_path(image_path)
    if path_error or path is None:
        return {"success": False, "error": path_error, "local_only": True}
    image_b64, image_sha256, _ = local_vision._read_image(path)
    user_prompt = (
        f"Generator observation: {canonical_json(generator)}\n"
        f"Blind reviewer observation: {canonical_json(reviewer)}\n"
        f"Deterministic conflicts: {canonical_json(conflicts)}"
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": EXPLANATION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt, "images": [image_b64]},
        ],
        "stream": False,
        "think": False,
        "format": EXPLANATION_SCHEMA,
        "keep_alive": str(getattr(local_vision, "KEEP_ALIVE", "15m")),
        "options": dict(EXPLANATION_INFERENCE_OPTIONS),
    }
    started = time.perf_counter()
    try:
        response = local_vision._json_request(f"{endpoint}/api/chat", payload=payload, timeout=max(10, int(timeout)))
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as exc:
        return {"success": False, "error": f"Local conflict explanation failed: {exc}", "local_only": True}
    wall_time_ms = round((time.perf_counter() - started) * 1000, 3)
    content = ((response.get("message") or {}).get("content") or "").strip()
    try:
        value = json.loads(content)
    except json.JSONDecodeError as exc:
        return {"success": False, "error": f"Conflict explanation returned invalid JSON: {exc}", "local_only": True}
    validation_error = _validate_explanation(value)
    if validation_error:
        return {"success": False, "error": validation_error, "raw_response": value, "local_only": True}
    return {
        "success": True,
        "local_only": True,
        "model": str(response.get("model") or model),
        "image_path": str(path),
        "image_sha256": image_sha256,
        "explanation": value,
        "metrics": {
            "wall_time_ms": wall_time_ms,
            "total_duration_ms": round(float(response.get("total_duration") or 0) / 1_000_000, 3),
            "load_duration_ms": round(float(response.get("load_duration") or 0) / 1_000_000, 3),
            "prompt_eval_count": int(response.get("prompt_eval_count") or 0),
            "eval_count": int(response.get("eval_count") or 0),
        },
    }


def independent_model_error(generator_runtime: dict[str, Any], reviewer_runtime: dict[str, Any]) -> str | None:
    generator_tag = str(generator_runtime.get("model_tag") or "")
    reviewer_tag = str(reviewer_runtime.get("model_tag") or "")
    generator_digest = str(generator_runtime.get("model_digest") or "")
    reviewer_digest = str(reviewer_runtime.get("model_digest") or "")
    if generator_tag and reviewer_tag and generator_tag == reviewer_tag:
        return "review model must differ from the generator model"
    if generator_digest and reviewer_digest and generator_digest == reviewer_digest:
        return "review model digest must differ from the generator digest"
    generator_family = str(generator_runtime.get("model_family") or "")
    reviewer_family = str(reviewer_runtime.get("model_family") or "")
    if generator_family and reviewer_family and generator_family == reviewer_family:
        return "review model family must differ from the generator family"
    return None


def review_frames(
    local_vision: Any,
    frames: list[dict[str, Any]],
    *,
    generator_runtime: dict[str, Any],
    review_model: str | None = None,
    frame_policy: str = "all",
    escalation_policy: str = "original",
    expected_frame_manifest_sha256: str | None = None,
    timeout_per_frame: int = 300,
    parallelism: int = 1,
) -> dict[str, Any]:
    if escalation_policy not in {"none", "original"}:
        raise ValueError(f"Unsupported review escalation policy: {escalation_policy}")
    started = time.perf_counter()
    started_at = utc_now()
    reviewer_runtime, status = review_runtime_configuration(local_vision, review_model)
    selected_model = reviewer_runtime["model_tag"]
    independent_error = independent_model_error(generator_runtime, reviewer_runtime)
    required_frames = [frame for frame in frames if isinstance((frame.get("vision") or {}).get("observation"), dict)]
    selected_frames = select_review_frames(frames, frame_policy)
    required_manifest_sha256, required_manifest_error = semantic_frame_contract.frame_manifest_sha256(
        required_frames,
        verify_files=False,
    )
    generator_receipt = {
        "success": bool(selected_frames),
        "frames": [frame.get("vision") or {} for frame in selected_frames],
    }
    generator_identity = semantic_frame_contract.validate_vision_receipt(
        selected_frames,
        generator_receipt,
        verify_files=False,
    )
    base_result = {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "started_at": started_at,
        "completed_at": None,
        "review_model": selected_model,
        "review_model_digest": reviewer_runtime.get("model_digest"),
        "review_model_family": reviewer_runtime.get("model_family"),
        "frame_policy": frame_policy,
        "escalation_policy": escalation_policy,
        "required_frame_indices": [int(frame["index"]) for frame in required_frames],
        "selected_frame_indices": [int(frame["index"]) for frame in selected_frames],
        "required_frame_manifest_sha256": required_manifest_sha256,
        "generator_frame_manifest_sha256": generator_identity.get("frame_manifest_sha256"),
        "reviewer_frame_manifest_sha256": None,
        "same_frame_identity_verified": False,
        "frame_identity_contract_version": semantic_frame_contract.CONTRACT_VERSION,
        "reviewer_runtime": reviewer_runtime,
        "local_only": bool(status.get("local_only")),
    }
    if required_manifest_error or not required_manifest_sha256:
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": f"invalid required frame manifest: {required_manifest_error}",
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    if expected_frame_manifest_sha256 and required_manifest_sha256 != expected_frame_manifest_sha256:
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": "required frame manifest differs from the generator handoff",
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    if not generator_identity.get("success"):
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": f"generator frame receipt failed identity verification: {generator_identity.get('error')}",
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    if not status.get("success"):
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": status.get("error") or status.get("remediation") or "review model unavailable",
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    if independent_error:
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": independent_error,
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    if not selected_frames:
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": "no generator-observed frames are available for independent review",
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }

    receipt = semantic_frame_contract.inspect_frame_batches(
        local_vision,
        selected_frames,
        model=selected_model,
        timeout_per_frame=timeout_per_frame,
        parallelism=parallelism,
    )
    reviewer_identity = semantic_frame_contract.validate_vision_receipt(
        selected_frames,
        receipt,
        verify_files=False,
    )
    same_frame_identity_verified = bool(
        reviewer_identity.get("success")
        and generator_identity.get("frame_manifest_sha256")
        == reviewer_identity.get("frame_manifest_sha256")
    )
    base_result["reviewer_frame_manifest_sha256"] = reviewer_identity.get("frame_manifest_sha256")
    base_result["same_frame_identity_verified"] = same_frame_identity_verified
    if not same_frame_identity_verified:
        return {
            **base_result,
            "success": False,
            "status": "unverified",
            "error": f"reviewer frame receipt failed identity verification: {reviewer_identity.get('error')}",
            "reviewed_frame_count": 0,
            "required_frame_count": len(required_frames),
            "coverage_rate": 0.0,
            "frame_results": [],
            "review_receipt": receipt,
            "completed_at": utc_now(),
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    by_index = {int(row["frame_index"]): row for row in receipt.get("frames") or [] if row.get("success")}
    frame_results: list[dict[str, Any]] = []
    all_conflicts: list[dict[str, Any]] = []
    explanation_failures = 0
    escalation_attempts = 0
    escalation_successes = 0
    escalation_failures = 0
    for frame in selected_frames:
        frame_index = int(frame["index"])
        reviewer_row = by_index.get(frame_index)
        generator_observation = ((frame.get("vision") or {}).get("observation") or {})
        if reviewer_row is None or not isinstance(reviewer_row.get("observation"), dict):
            frame_results.append(
                {
                    "frame_index": frame_index,
                    "status": "unreviewed",
                    "error": next((row.get("error") for row in receipt.get("failures") or [] if int(row.get("frame_index") or 0) == frame_index), "review failed"),
                }
            )
            continue
        reviewer_observation = reviewer_row["observation"]
        comparison = compare_observations(generator_observation, reviewer_observation, frame_index)
        initial_reviewer_observation = None
        initial_comparison = None
        escalation = None
        explanation_image_path = str(frame["review_path"])
        if comparison["verdict"] == "needs_review" and escalation_policy == "original":
            escalation_attempts += 1
            original_path = frame.get("original_path")
            if not original_path:
                escalation_failures += 1
                escalation = {"success": False, "error": "original frame is unavailable"}
            else:
                escalation_receipt = local_vision.inspect_frames(
                    [str(original_path)],
                    timestamps=[frame.get("time_seconds")],
                    frame_indices=[frame_index],
                    model=selected_model,
                    timeout_per_frame=timeout_per_frame,
                    parallelism=1,
                )
                escalation_row = next(
                    (
                        row
                        for row in escalation_receipt.get("frames") or []
                        if row.get("success") and int(row.get("frame_index") or 0) == frame_index
                    ),
                    None,
                )
                if escalation_row is None or not isinstance(escalation_row.get("observation"), dict):
                    escalation_failures += 1
                    escalation = {
                        "success": False,
                        "error": "original-frame review failed",
                        "receipt": escalation_receipt,
                    }
                else:
                    escalation_successes += 1
                    initial_reviewer_observation = reviewer_observation
                    initial_comparison = comparison
                    reviewer_observation = escalation_row["observation"]
                    comparison = compare_observations(generator_observation, reviewer_observation, frame_index)
                    explanation_image_path = str(original_path)
                    escalation = {
                        "success": True,
                        "image_path": str(original_path),
                        "image_sha256": escalation_row.get("image_sha256"),
                        "initial_reviewer_observation": initial_reviewer_observation,
                        "initial_comparison": initial_comparison,
                        "final_reviewer_observation": reviewer_observation,
                        "final_comparison": comparison,
                        "metrics": escalation_row.get("metrics") or {},
                    }
        explanation = None
        if comparison["conflicts"]:
            explanation = explain_conflicts(
                local_vision,
                image_path=explanation_image_path,
                model=selected_model,
                generator=generator_observation,
                reviewer=reviewer_observation,
                conflicts=comparison["conflicts"],
                timeout=timeout_per_frame,
            )
            if not explanation.get("success"):
                explanation_failures += 1
        all_conflicts.extend(comparison["conflicts"])
        frame_results.append(
            {
                "frame_index": frame_index,
                "status": comparison["verdict"],
                "image_sha256": reviewer_row.get("image_sha256"),
                "generator_observation": generator_observation,
                "reviewer_observation": reviewer_observation,
                "initial_reviewer_observation": initial_reviewer_observation,
                "initial_comparison": initial_comparison,
                "comparison": comparison,
                "escalation": escalation,
                "explanation": explanation,
                "review_metrics": reviewer_row.get("metrics") or {},
            }
        )

    reviewed_count = sum("comparison" in row for row in frame_results)
    required_count = len(required_frames)
    coverage = reviewed_count / required_count if required_count else 0.0
    has_hard = any(row.get("severity") == "hard" for row in all_conflicts)
    has_mild = any(row.get("severity") == "mild" for row in all_conflicts)
    if has_hard:
        final_status = "rejected_machine_conflict"
    elif has_mild or coverage < 1.0 or frame_policy != "all" or explanation_failures or escalation_failures or not same_frame_identity_verified:
        final_status = "needs_review"
    else:
        final_status = "machine_reviewed"
    success = reviewed_count == len(selected_frames)
    return {
        **base_result,
        "success": success,
        "status": final_status,
        "error": None if success else "independent review was incomplete",
        "explanation_complete": explanation_failures == 0,
        "escalation_complete": escalation_failures == 0,
        "reviewed_frame_count": reviewed_count,
        "required_frame_count": required_count,
        "coverage_rate": round(coverage, 6),
        "conflict_count": len(all_conflicts),
        "hard_conflict_count": sum(row.get("severity") == "hard" for row in all_conflicts),
        "mild_conflict_count": sum(row.get("severity") == "mild" for row in all_conflicts),
        "explanation_failure_count": explanation_failures,
        "escalation_attempt_count": escalation_attempts,
        "escalated_frame_count": escalation_successes,
        "escalation_failure_count": escalation_failures,
        "frame_results": frame_results,
        "review_receipt": receipt,
        "completed_at": utc_now(),
        "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
    }
