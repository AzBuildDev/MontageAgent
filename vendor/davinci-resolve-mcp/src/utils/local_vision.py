"""Local-only image inspection through an Ollama vision model.

The module deliberately accepts image files, not source video. Image bytes are
sent only to a loopback Ollama endpoint and are never included in tool output.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import math
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_OLLAMA_URL = os.environ.get(
    "DAVINCI_RESOLVE_MCP_OLLAMA_URL", "http://127.0.0.1:11434"
).rstrip("/")
DEFAULT_VISION_MODEL = os.environ.get(
    "DAVINCI_RESOLVE_MCP_VISION_MODEL", "qwen3-vl:8b-instruct"
)
DEFAULT_TIMEOUT_SECONDS = 180
MAX_TIMEOUT_SECONDS = 600
MAX_BATCH_FRAMES = 15
MAX_PARALLEL_FRAMES = 2
MAX_IMAGE_BYTES = 32 * 1024 * 1024
PROMPT_TEMPLATE_VERSION = "frame-observation-v2"
FRAME_OBSERVATION_SCHEMA_VERSION = "2"
THINK = False
KEEP_ALIVE = "15m"
INFERENCE_OPTIONS: Dict[str, Any] = {"temperature": 0, "num_ctx": 8192}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


FRAME_OBSERVATION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "time_of_day": {"type": "string", "enum": ["day", "dusk", "night", "unknown"]},
        "setting": {"type": "string", "enum": ["indoor", "outdoor", "mixed", "unknown"]},
        "facts": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12},
        "people_count": {"type": "integer", "minimum": 0},
        "visible_subjects": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": {"type": "string"}},
        "scene": {"type": "string"},
        "composition": {"type": "string"},
        "camera_view": {"type": "string"},
        "lighting": {"type": "string"},
        "quality_issues": {"type": "array", "items": {"type": "string"}},
        "visible_text": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "location": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                "required": ["text", "location", "confidence"],
                "additionalProperties": False,
            },
        },
        "uncertainties": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "summary",
        "time_of_day",
        "setting",
        "facts",
        "people_count",
        "visible_subjects",
        "actions",
        "scene",
        "composition",
        "camera_view",
        "lighting",
        "quality_issues",
        "visible_text",
        "uncertainties",
    ],
    "additionalProperties": False,
}


SYSTEM_PROMPT = """You are a frame-grounded video review assistant. Inspect only
the pixels in the supplied still image. Report concrete visible subjects,
actions or action states, scene, composition, camera viewpoint, lighting,
quality problems, and legible text. Set time_of_day and setting conservatively,
using unknown when pixels do not support a choice. Count only visible people,
including clear partial people and reflections. Write facts as 1-12 short,
positive, concrete visible claims without repetition. A single still cannot establish camera
movement, audio, dialogue, exact identity, or exact location; put unresolved
claims in uncertainties. Never infer content from file names, directories,
timestamps, or metadata. In camera_view, describe only visible viewpoint and
framing; do not claim camera movement or an unseen recording platform. Be
concise but concrete: keep the summary under 35 words, each string under 20
words, each list to at most 5 items, and uncertainties to at most 4 items.
Do not omit visible evidence. Return JSON matching the supplied schema."""


def _default_parallelism() -> int:
    try:
        requested = int(os.environ.get("DAVINCI_RESOLVE_MCP_VISION_PARALLELISM", "1"))
    except (TypeError, ValueError):
        requested = 1
    return max(1, min(requested, MAX_PARALLEL_FRAMES))


def _local_endpoint_error(base_url: str) -> Optional[str]:
    try:
        parsed = urllib.parse.urlparse(base_url)
    except ValueError as exc:
        return f"Invalid Ollama URL: {exc}"
    if parsed.scheme not in {"http", "https"}:
        return "Ollama URL must use http or https"
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        return f"Invalid Ollama URL port: {exc}"
    if (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        return "Local vision refuses non-loopback Ollama endpoints; media must stay on this Mac"
    if parsed.path not in {"", "/"}:
        return "Ollama URL must not contain a path"
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        return "Ollama URL port must be between 1 and 65535"
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return "Ollama URL must not contain credentials, query parameters, or fragments"
    return None


def _json_request(
    url: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Ollama response must be a JSON object")
    return result


def _model_names(tags: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for row in tags.get("models") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("model") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _model_present(model: str, installed: List[str]) -> bool:
    if model in installed:
        return True
    if ":" not in model:
        return any(name == model or name.startswith(f"{model}:") for name in installed)
    return False


def _matching_model_row(model: str, tags: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rows = [row for row in tags.get("models") or [] if isinstance(row, dict)]
    for row in rows:
        name = str(row.get("name") or row.get("model") or "").strip()
        if name == model:
            return row
    if ":" not in model:
        for row in rows:
            name = str(row.get("name") or row.get("model") or "").strip()
            if name == model or name.startswith(f"{model}:"):
                return row
    return None


def status(
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    timeout: int = 5,
) -> Dict[str, Any]:
    endpoint = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
    selected_model = str(model or DEFAULT_VISION_MODEL)
    endpoint_error = _local_endpoint_error(endpoint)
    if endpoint_error:
        return {
            "success": False,
            "serving": False,
            "local_only": False,
            "endpoint": endpoint,
            "model": selected_model,
            "error": endpoint_error,
        }
    try:
        tags = _json_request(f"{endpoint}/api/tags", timeout=max(1, min(int(timeout), 30)))
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as exc:
        return {
            "success": False,
            "serving": False,
            "local_only": True,
            "endpoint": endpoint,
            "model": selected_model,
            "ollama_binary": shutil.which("ollama"),
            "error": f"Ollama is not reachable: {exc}",
            "remediation": "Start the local Ollama app or run `ollama serve`.",
        }
    installed = _model_names(tags)
    model_row = _matching_model_row(selected_model, tags)
    present = model_row is not None
    resolved_model = str(
        (model_row or {}).get("name") or (model_row or {}).get("model") or selected_model
    )
    return {
        "success": present,
        "serving": True,
        "local_only": True,
        "endpoint": endpoint,
        "model": selected_model,
        "resolved_model": resolved_model,
        "model_digest": (model_row or {}).get("digest"),
        "model_size_bytes": (model_row or {}).get("size"),
        "model_modified_at": (model_row or {}).get("modified_at"),
        "model_details": (model_row or {}).get("details") or {},
        "model_present": present,
        "ollama_binary": shutil.which("ollama"),
        "installed_models": installed,
        "remediation": None if present else f"Run `ollama pull {selected_model}`.",
    }


def unload_model(
    *,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """Release a locally loaded Ollama model before another model takes over."""
    endpoint = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
    selected_model = str(model or DEFAULT_VISION_MODEL)
    endpoint_error = _local_endpoint_error(endpoint)
    if endpoint_error:
        return {
            "success": False,
            "local_only": False,
            "model": selected_model,
            "error": endpoint_error,
        }
    try:
        requested_timeout = max(1, min(int(timeout), 120))
    except (TypeError, ValueError):
        return {
            "success": False,
            "local_only": True,
            "model": selected_model,
            "error": "timeout must be an integer number of seconds",
        }
    try:
        response = _json_request(
            f"{endpoint}/api/generate",
            payload={"model": selected_model, "keep_alive": 0},
            timeout=requested_timeout,
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        return {
            "success": False,
            "local_only": True,
            "model": selected_model,
            "error": f"Ollama HTTP {exc.code}: {detail}",
        }
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as exc:
        return {
            "success": False,
            "local_only": True,
            "model": selected_model,
            "error": f"Local Ollama model unload failed: {exc}",
        }
    return {
        "success": True,
        "local_only": True,
        "model": str(response.get("model") or selected_model),
        "done": bool(response.get("done", True)),
    }


def _validated_image_path(image_path: str) -> Tuple[Optional[Path], Optional[str]]:
    raw = str(image_path or "").strip()
    if not raw:
        return None, "image_path is required"
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        return None, "image_path must be absolute"
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        return None, f"Image file is not readable: {exc}"
    if not resolved.is_file():
        return None, f"Image path is not a file: {resolved}"
    if resolved.suffix.lower() not in IMAGE_EXTENSIONS:
        return None, f"Unsupported image extension: {resolved.suffix or '<none>'}"
    size = resolved.stat().st_size
    if size <= 0:
        return None, f"Image file is empty: {resolved}"
    if size > MAX_IMAGE_BYTES:
        return None, f"Image exceeds the {MAX_IMAGE_BYTES // (1024 * 1024)}MB local vision limit"
    return resolved, None


def _read_image(path: Path) -> Tuple[str, str, int]:
    data = path.read_bytes()
    return base64.b64encode(data).decode("ascii"), hashlib.sha256(data).hexdigest(), len(data)


def _validated_observation(value: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(value, dict):
        return None, "Vision response is not a JSON object"
    missing = [key for key in FRAME_OBSERVATION_SCHEMA["required"] if key not in value]
    if missing:
        return None, f"Vision response is missing required fields: {missing}"
    unexpected = sorted(set(value) - set(FRAME_OBSERVATION_SCHEMA["properties"]))
    if unexpected:
        return None, f"Vision response contains unexpected fields: {unexpected}"
    for key in ("facts", "visible_subjects", "actions", "quality_issues", "visible_text", "uncertainties"):
        if not isinstance(value.get(key), list):
            return None, f"Vision response field {key!r} must be a list"
    for key in ("facts", "visible_subjects", "actions", "quality_issues", "uncertainties"):
        if not all(isinstance(item, str) for item in value[key]):
            return None, f"Vision response field {key!r} must contain only strings"
    if not value["facts"]:
        return None, "Vision response field 'facts' must not be empty"
    for row in value["visible_text"]:
        if not isinstance(row, dict) or set(row) != {"text", "location", "confidence"}:
            return None, "Vision response visible_text rows must contain text, location, and confidence"
        if not isinstance(row["text"], str) or not isinstance(row["location"], str):
            return None, "Vision response visible_text text and location must be strings"
        if row["confidence"] not in {"low", "medium", "high"}:
            return None, "Vision response visible_text confidence must be low, medium, or high"
    for key in ("summary", "scene", "composition", "camera_view", "lighting"):
        if not isinstance(value.get(key), str):
            return None, f"Vision response field {key!r} must be a string"
    if value.get("time_of_day") not in {"day", "dusk", "night", "unknown"}:
        return None, "Vision response time_of_day is invalid"
    if value.get("setting") not in {"indoor", "outdoor", "mixed", "unknown"}:
        return None, "Vision response setting is invalid"
    people_count = value.get("people_count")
    if isinstance(people_count, bool) or not isinstance(people_count, int) or people_count < 0:
        return None, "Vision response people_count must be a non-negative integer"
    return value, None


def inspect_image(
    image_path: str,
    *,
    prompt: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    frame_index: Optional[int] = None,
    time_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    endpoint = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
    selected_model = str(model or DEFAULT_VISION_MODEL)
    endpoint_error = _local_endpoint_error(endpoint)
    if endpoint_error:
        return {"success": False, "error": endpoint_error, "local_only": False}
    path, path_error = _validated_image_path(image_path)
    if path_error or path is None:
        return {"success": False, "error": path_error, "image_path": str(image_path or "")}

    try:
        requested_timeout = max(10, min(int(timeout), MAX_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        return {"success": False, "error": "timeout must be an integer number of seconds"}
    if frame_index is not None:
        try:
            if isinstance(frame_index, bool):
                raise ValueError
            parsed_frame_index = int(frame_index)
            if float(frame_index) != parsed_frame_index or parsed_frame_index < 1:
                raise ValueError
            frame_index = parsed_frame_index
        except (TypeError, ValueError):
            return {"success": False, "error": "frame_index must be a positive 1-based integer"}
    if time_seconds is not None:
        try:
            time_seconds = float(time_seconds)
            if not math.isfinite(time_seconds):
                raise ValueError
        except (TypeError, ValueError):
            return {"success": False, "error": "time_seconds must be numeric"}
    try:
        image_b64, digest, byte_count = _read_image(path)
    except OSError as exc:
        return {"success": False, "error": f"Image became unreadable: {exc}", "image_path": str(path)}
    if byte_count > MAX_IMAGE_BYTES:
        return {"success": False, "error": "Image grew beyond the local vision size limit while being read", "image_path": str(path)}
    user_prompt = "Inspect this still frame and return the required grounded JSON observation."
    if frame_index is not None:
        user_prompt += f" Treat it as review frame index {frame_index}."
    if time_seconds is not None:
        user_prompt += f" Its source timestamp is {time_seconds:.3f} seconds; the timestamp is context, not visual evidence."
    if prompt:
        user_prompt += f" Additional review focus: {str(prompt)[:4000]}"

    payload = {
        "model": selected_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt, "images": [image_b64]},
        ],
        "stream": False,
        "think": THINK,
        "format": FRAME_OBSERVATION_SCHEMA,
        "keep_alive": KEEP_ALIVE,
        "options": dict(INFERENCE_OPTIONS),
    }
    started = time.perf_counter()
    try:
        response = _json_request(
            f"{endpoint}/api/chat", payload=payload, timeout=requested_timeout
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        return {
            "success": False,
            "error": f"Ollama HTTP {exc.code}: {detail}",
            "image_path": str(path),
            "model": selected_model,
            "local_only": True,
        }
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as exc:
        return {
            "success": False,
            "error": f"Local Ollama vision request failed: {exc}",
            "image_path": str(path),
            "model": selected_model,
            "local_only": True,
        }
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    content = ((response.get("message") or {}).get("content") or "").strip()
    try:
        observation_raw = json.loads(content)
    except json.JSONDecodeError as exc:
        return {
            "success": False,
            "error": f"Ollama returned invalid JSON: {exc}",
            "raw_response": content[:2000],
            "image_path": str(path),
            "model": selected_model,
            "local_only": True,
        }
    observation, observation_error = _validated_observation(observation_raw)
    if observation_error:
        return {
            "success": False,
            "error": observation_error,
            "raw_response": observation_raw,
            "image_path": str(path),
            "model": selected_model,
            "local_only": True,
        }
    return {
        "success": True,
        "local_only": True,
        "model": str(response.get("model") or selected_model),
        "image_path": str(path),
        "image_sha256": digest,
        "image_bytes": byte_count,
        "frame_index": frame_index,
        "time_seconds": time_seconds,
        "observation": observation,
        "metrics": {
            "wall_time_ms": elapsed_ms,
            "total_duration_ms": round(float(response.get("total_duration") or 0) / 1_000_000, 3),
            "load_duration_ms": round(float(response.get("load_duration") or 0) / 1_000_000, 3),
            "prompt_eval_count": int(response.get("prompt_eval_count") or 0),
            "eval_count": int(response.get("eval_count") or 0),
        },
    }


def inspect_frames(
    frame_paths: List[str],
    *,
    timestamps: Optional[List[Optional[float]]] = None,
    frame_indices: Optional[List[int]] = None,
    prompt: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout_per_frame: int = DEFAULT_TIMEOUT_SECONDS,
    parallelism: Optional[int] = None,
) -> Dict[str, Any]:
    if not isinstance(frame_paths, list) or not frame_paths:
        return {"success": False, "error": "frame_paths must be a non-empty list"}
    if len(frame_paths) > MAX_BATCH_FRAMES:
        return {
            "success": False,
            "error": f"At most {MAX_BATCH_FRAMES} frames may be inspected per batch",
            "frame_count": len(frame_paths),
        }
    if timestamps is not None and len(timestamps) != len(frame_paths):
        return {"success": False, "error": "timestamps must match frame_paths length"}
    if frame_indices is not None and len(frame_indices) != len(frame_paths):
        return {"success": False, "error": "frame_indices must match frame_paths length"}
    if frame_indices is None:
        resolved_indices = list(range(1, len(frame_paths) + 1))
    else:
        try:
            resolved_indices = []
            for value in frame_indices:
                if isinstance(value, bool):
                    raise ValueError
                parsed = int(value)
                if float(value) != parsed:
                    raise ValueError
                resolved_indices.append(parsed)
        except (TypeError, ValueError):
            return {"success": False, "error": "frame_indices must contain integers"}
        if any(value < 1 for value in resolved_indices):
            return {"success": False, "error": "frame_indices must contain positive 1-based integers"}
        if len(set(resolved_indices)) != len(resolved_indices):
            return {"success": False, "error": "frame_indices must be unique"}

    if parallelism is None:
        workers = _default_parallelism()
    else:
        try:
            if isinstance(parallelism, bool):
                raise ValueError
            workers = int(parallelism)
        except (TypeError, ValueError):
            return {"success": False, "error": "parallelism must be an integer"}
        if workers < 1 or workers > MAX_PARALLEL_FRAMES:
            return {
                "success": False,
                "error": f"parallelism must be between 1 and {MAX_PARALLEL_FRAMES}",
            }
    workers = min(workers, len(frame_paths))

    started = time.perf_counter()
    def _inspect(offset_and_path: Tuple[int, str]) -> Dict[str, Any]:
        offset, path = offset_and_path
        timestamp = timestamps[offset] if timestamps is not None else None
        return inspect_image(
            str(path),
            prompt=prompt,
            model=model,
            base_url=base_url,
            timeout=timeout_per_frame,
            frame_index=resolved_indices[offset],
            time_seconds=timestamp,
        )

    indexed_paths = list(enumerate(frame_paths))
    if workers == 1:
        rows = [_inspect(item) for item in indexed_paths]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            rows = list(executor.map(_inspect, indexed_paths))
    reviewed = [int(row["frame_index"]) for row in rows if row.get("success")]
    failures = [
        {"frame_index": row.get("frame_index"), "image_path": row.get("image_path"), "error": row.get("error")}
        for row in rows
        if not row.get("success")
    ]
    return {
        "success": not failures and len(rows) == len(frame_paths),
        "status": "complete" if not failures else "incomplete",
        "local_only": all(row.get("local_only", True) for row in rows),
        "model": str(model or DEFAULT_VISION_MODEL),
        "frame_count": len(frame_paths),
        "reviewed_frame_indices": reviewed,
        "frames": rows,
        "failures": failures,
        "metrics": {
            "wall_time_ms": round((time.perf_counter() - started) * 1000, 3),
            "parallelism": workers,
            "ollama_total_duration_ms": round(
                sum(float((row.get("metrics") or {}).get("total_duration_ms") or 0) for row in rows), 3
            ),
            "image_bytes": sum(int(row.get("image_bytes") or 0) for row in rows),
        },
    }
