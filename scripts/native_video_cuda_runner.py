"""Native Windows CUDA runner for native-video v8.

The runner keeps the accepted v8 wire contract: ``once`` writes model JSON to
stdout and a receipt to stderr, while ``worker`` consumes and emits JSONL.  It
decodes only the requested source interval to RGB24 memory and never writes
frames or derived videos.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from typing import Any

try:
    from scripts.native_video_contract import strict_json_loads
    from scripts.native_video_mlx_runner import (
        MODEL_INPUT_MAX_EDGE,
        MemoryVideo,
        read_video_interval,
        read_video_samples,
        read_memory_video_cache,
        sample_pixels_sha256,
        sample_plan_sha256,
        validate_worker_request,
    )
except ModuleNotFoundError:
    from native_video_contract import strict_json_loads
    from native_video_mlx_runner import (
        MODEL_INPUT_MAX_EDGE,
        MemoryVideo,
        read_video_interval,
        read_video_samples,
        read_memory_video_cache,
        sample_pixels_sha256,
        sample_plan_sha256,
        validate_worker_request,
    )


DECODER_POLICY = "ffmpeg-software-rgb24-tail-pad-map0-nostdin-cachehash-timeout-v5"
SUPPORTED_QUANTIZATION = {"4bit", "8bit", "bf16"}
DEFAULT_QWEN_VIDEO_MAX_PIXELS = 7_000_000
MODEL_LOAD_COUNT = 0


def _complete_json_end(text: str) -> int | None:
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _first_json_object(text: str) -> str:
    end = _complete_json_end(text)
    if end is None:
        return text.strip()
    return text[text.find("{"):end].strip()


def _quantization_mode() -> str:
    mode = os.environ.get("NATIVE_VIDEO_QUANTIZATION", "4bit").strip().lower()
    if mode not in SUPPORTED_QUANTIZATION:
        raise ValueError(
            "NATIVE_VIDEO_QUANTIZATION must be one of "
            + ", ".join(sorted(SUPPORTED_QUANTIZATION))
        )
    return mode


def _load_model(model_id: str, revision: str):
    global MODEL_LOAD_COUNT
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    import torch
    from transformers import AutoModelForMultimodalLM, AutoProcessor, BitsAndBytesConfig
    from transformers.utils import logging as transformers_logging

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable; local video inference requires the RTX 5080")
    transformers_logging.set_verbosity_error()
    mode = _quantization_mode()
    quantization_config = None
    if mode == "4bit":
        quantization_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
        )
    elif mode == "8bit":
        quantization_config = BitsAndBytesConfig(load_in_8bit=True)

    processor = AutoProcessor.from_pretrained(
        model_id,
        revision=revision,
        trust_remote_code=False,
        local_files_only=True,
    )
    load_kwargs: dict[str, Any] = {
        "revision": revision,
        "device_map": "auto",
        "dtype": torch.bfloat16,
        "low_cpu_mem_usage": True,
        "trust_remote_code": False,
        "local_files_only": True,
        "attn_implementation": "sdpa",
    }
    if quantization_config is not None:
        load_kwargs["quantization_config"] = quantization_config
    model = AutoModelForMultimodalLM.from_pretrained(model_id, **load_kwargs)
    model.eval()
    MODEL_LOAD_COUNT += 1
    print(
        json.dumps(
            {
                "event": "model_loaded",
                "model_id": model_id,
                "revision": revision,
                "model_load_count": MODEL_LOAD_COUNT,
                "quantization": mode,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        file=sys.stderr,
        flush=True,
    )
    return model, processor


def _fixed_processor_frame_limit(processor: Any) -> int | None:
    video_processor = getattr(processor, "video_processor", None)
    fixed_count = getattr(video_processor, "num_frames", None)
    if isinstance(fixed_count, int) and not isinstance(fixed_count, bool) and fixed_count > 0:
        return fixed_count
    return None


def ensure_processor_preserves_samples(processor: Any, memory_video: MemoryVideo) -> None:
    fixed_count = _fixed_processor_frame_limit(processor)
    if fixed_count is not None and len(memory_video.sample_times) > fixed_count:
        raise ValueError(
            "model video processor would reduce "
            f"{len(memory_video.sample_times)} samples to {fixed_count}; "
            "shorten the chunk or lower fps"
        )


def _processor_video_kwargs(
    processor: Any,
    memory_video: MemoryVideo,
) -> dict[str, Any]:
    metadata = [[{
        "total_num_frames": len(memory_video.sample_times),
        "fps": float(memory_video.sample_fps),
        "duration": (
            float(memory_video.sample_times[-1] - memory_video.sample_times[0])
            if len(memory_video.sample_times) > 1
            else 0.0
        ),
        "frames_indices": list(range(len(memory_video.sample_times))),
        "height": int(memory_video.frames.shape[2]),
        "width": int(memory_video.frames.shape[3]),
        "video_backend": memory_video.decoder,
    }]]
    videos_kwargs: dict[str, Any] = {
        "video_metadata": metadata,
        "do_sample_frames": False,
    }
    if processor.__class__.__name__ == "Qwen3VLProcessor":
        max_pixels = int(
            os.environ.get(
                "NATIVE_VIDEO_QWEN_MAX_VIDEO_PIXELS",
                str(DEFAULT_QWEN_VIDEO_MAX_PIXELS),
            )
        )
        if max_pixels < 4096:
            raise ValueError(
                "NATIVE_VIDEO_QWEN_MAX_VIDEO_PIXELS must be at least 4096"
            )
        videos_kwargs["size"] = {
            "shortest_edge": 4096,
            "longest_edge": max_pixels,
        }
    return {"videos_kwargs": videos_kwargs}


def _processor_device(model: Any):
    import torch

    try:
        return next(parameter.device for parameter in model.parameters() if parameter.device.type != "meta")
    except StopIteration:
        return torch.device("cuda:0")


def _structured_prefix_allowed_tokens(processor: Any, json_schema: dict[str, Any] | None):
    if json_schema is None:
        return None
    # lm-format-enforcer 0.11 imports this base class from the Transformers 4.x
    # module path. Transformers 5 exports the same class from its package root.
    import transformers.tokenization_utils as tokenization_utils
    from transformers import PreTrainedTokenizerBase

    if not hasattr(tokenization_utils, "PreTrainedTokenizerBase"):
        tokenization_utils.PreTrainedTokenizerBase = PreTrainedTokenizerBase
    from lmformatenforcer import JsonSchemaParser
    from lmformatenforcer.integrations.transformers import (
        build_transformers_prefix_allowed_tokens_fn,
    )

    tokenizer = getattr(processor, "tokenizer", None)
    if tokenizer is None:
        raise RuntimeError("processor has no tokenizer for JSON-schema constrained generation")
    return build_transformers_prefix_allowed_tokens_fn(
        tokenizer,
        JsonSchemaParser(json_schema),
    )


def generate_memory_video(
    model: Any,
    processor: Any,
    *,
    prompt: str,
    memory_video: MemoryVideo,
    max_tokens: int,
    temperature: float,
    thinking_mode: str,
    json_schema: dict[str, Any] | None,
) -> tuple[str, int, int, int]:
    import numpy as np
    import torch

    if temperature != 0.0:
        raise ValueError("accepted Windows v8 runs require deterministic temperature 0")
    preprocess_started = time.monotonic()
    ensure_processor_preserves_samples(processor, memory_video)
    # Transformers' multimodal chat contract accepts decoded THWC uint8 video.
    frames_thwc = np.array(
        np.transpose(memory_video.frames, (0, 2, 3, 1)),
        dtype=np.uint8,
        order="C",
        copy=True,
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "video", "video": frames_thwc},
                {"type": "text", "text": prompt},
            ],
        }
    ]
    template_kwargs = {
        "add_generation_prompt": True,
        "tokenize": True,
        "return_dict": True,
        "return_tensors": "pt",
        "enable_thinking": thinking_mode == "enabled",
        "processor_kwargs": _processor_video_kwargs(
            processor,
            memory_video,
        ),
    }
    inputs = processor.apply_chat_template(messages, **template_kwargs)
    video_grid = inputs.get("video_grid_thw")
    temporal_patch_size = int(
        getattr(getattr(processor, "video_processor", None), "temporal_patch_size", 1)
        or 1
    )
    if video_grid is not None and len(video_grid):
        processor_frame_capacity = int(video_grid[0][0]) * temporal_patch_size
        if processor_frame_capacity < len(memory_video.sample_times):
            raise ValueError(
                "model video processor reduced "
                f"{len(memory_video.sample_times)} samples to at most "
                f"{processor_frame_capacity}"
            )
    input_length = int(inputs["input_ids"].shape[-1])
    device = _processor_device(model)
    inputs = inputs.to(device=device, dtype=torch.bfloat16)
    prefix_allowed_tokens_fn = _structured_prefix_allowed_tokens(
        processor,
        json_schema,
    )
    from transformers import StoppingCriteria, StoppingCriteriaList

    class CompleteJsonStoppingCriteria(StoppingCriteria):
        def __call__(self, input_ids: Any, scores: Any, **kwargs: Any) -> bool:
            generated_ids = input_ids[0][input_length:]
            if generated_ids.numel() == 0:
                return False
            text = processor.decode(generated_ids, skip_special_tokens=True)
            return _complete_json_end(str(text)) is not None

    preprocess_ms = round((time.monotonic() - preprocess_started) * 1000)
    generate_kwargs: dict[str, Any] = {
        "max_new_tokens": int(max_tokens),
        "do_sample": False,
        "use_cache": True,
        "stopping_criteria": StoppingCriteriaList([CompleteJsonStoppingCriteria()]),
    }
    if prefix_allowed_tokens_fn is not None:
        generate_kwargs["prefix_allowed_tokens_fn"] = prefix_allowed_tokens_fn
    generate_started = time.monotonic()
    with torch.inference_mode():
        outputs = model.generate(**inputs, **generate_kwargs)
    generated = outputs[0][input_length:]
    generate_ms = round((time.monotonic() - generate_started) * 1000)
    return (
        _first_json_object(str(processor.decode(generated, skip_special_tokens=True))),
        preprocess_ms,
        generate_ms,
        int(generated.numel()),
    )


def _memory_for_request(request: dict[str, Any]) -> MemoryVideo:
    cache_path = request.get("sample_cache_path")
    if cache_path:
        return read_memory_video_cache(
            str(cache_path),
            source_sha256=(
                str(request["source_sha256"])
                if request.get("source_sha256") is not None
                else None
            ),
            clip_id=(
                str(request["clip_id"])
                if request.get("clip_id") is not None
                else None
            ),
            chunk_id=(
                str(request["chunk_id"])
                if request.get("chunk_id") is not None
                else None
            ),
            segment_plan_sha256=(
                str(request["segment_plan_sha256"])
                if request.get("segment_plan_sha256") is not None
                else None
            ),
            start_seconds=float(request["start_seconds"]),
            end_seconds=float(request["end_seconds"]),
            requested_fps=float(request["fps"]),
            max_edge=int(request.get("max_edge", MODEL_INPUT_MAX_EDGE)),
        )
    explicit_times = request.get("sample_times")
    max_edge = int(request.get("max_edge", MODEL_INPUT_MAX_EDGE))
    if explicit_times is not None:
        return read_video_samples(
            request["video_path"],
            sample_times=explicit_times,
            max_edge=max_edge,
        )
    return read_video_interval(
        request["video_path"],
        start_seconds=float(request["start_seconds"]),
        end_seconds=float(request["end_seconds"]),
        fps=float(request["fps"]),
        max_edge=max_edge,
    )


def _gpu_metrics() -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    try:
        import torch

        if torch.cuda.is_available():
            metrics["peak_torch_allocated_mb"] = round(
                torch.cuda.max_memory_allocated() / (1024 * 1024),
                2,
            )
            metrics["peak_torch_reserved_mb"] = round(
                torch.cuda.max_memory_reserved() / (1024 * 1024),
                2,
            )
    except Exception:
        pass
    try:
        nvidia_smi = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "nvidia-smi.exe"
        )
        if not nvidia_smi.is_file():
            return metrics
        completed = subprocess.run(
            [
                str(nvidia_smi),
                "--query-gpu=utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            first = completed.stdout.strip().splitlines()[0]
            parts = [part.strip() for part in first.split(",")]
            if len(parts) >= 3:
                metrics["gpu_utilization_percent"] = int(float(parts[0]))
                metrics["gpu_memory_used_mb"] = int(float(parts[1]))
                metrics["gpu_memory_total_mb"] = int(float(parts[2]))
    except Exception:
        pass
    return metrics


def _request(model: Any, processor: Any, request: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    common = {
        "request_id": request.get("request_id"),
        "clip_id": request.get("clip_id"),
        "chunk_id": request.get("chunk_id"),
        "role": request.get("role"),
        "source_sha256": request.get("source_sha256"),
        "segment_plan_sha256": request.get("segment_plan_sha256"),
        "model_id": request.get("model_id"),
        "model_revision": request.get("model_revision"),
        "runtime_config": request.get("runtime_config"),
    }
    try:
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.reset_peak_memory_stats()
        except Exception:
            pass
        decode_started = time.monotonic()
        memory = _memory_for_request(request)
        cache_load_ms = round((time.monotonic() - decode_started) * 1000)
        decode_ms = (
            memory.decode_ms
            if memory.decode_ms is not None
            else cache_load_ms
        )
        stdout, preprocess_ms, generate_ms, output_tokens = generate_memory_video(
            model,
            processor,
            prompt=str(request["prompt"]),
            memory_video=memory,
            max_tokens=int(request["max_tokens"]),
            temperature=float(request.get("temperature", 0.0)),
            thinking_mode=str(request.get("thinking_mode", "disabled")),
            json_schema=request.get("json_schema"),
        )
        gpu = _gpu_metrics()
        return {
            **common,
            "stdout": stdout,
            "stderr": "",
            "returncode": 0,
            "decode_ms": decode_ms,
            "preprocess_ms": preprocess_ms,
            "generate_ms": generate_ms,
            "output_tokens": output_tokens,
            "peak_vram_mb": gpu.get("gpu_memory_used_mb")
            or gpu.get("peak_torch_reserved_mb"),
            "gpu_utilization_percent": gpu.get("gpu_utilization_percent"),
            "model_load_count": MODEL_LOAD_COUNT,
            "sample_count": len(memory.sample_times),
            "sample_times": list(memory.sample_times),
            "sample_fps": memory.sample_fps,
            "sample_plan_sha256": sample_plan_sha256(
                memory.sample_times,
                memory.sample_fps,
            ),
            "sample_width": int(memory.frames.shape[3]),
            "sample_height": int(memory.frames.shape[2]),
            "sample_pixels_sha256": sample_pixels_sha256(memory.frames),
            "decoder": memory.decoder,
            "ffmpeg_argv": list(memory.ffmpeg_argv),
            "wall_time_ms": round((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        traceback_text = traceback.format_exc()
        print(
            json.dumps(
                {
                    "event": "request_failed",
                    "request_id": request.get("request_id"),
                    "clip_id": request.get("clip_id"),
                    "chunk_id": request.get("chunk_id"),
                    "role": request.get("role"),
                    "error_type": type(exc).__name__,
                    "traceback": traceback_text,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            file=sys.stderr,
            flush=True,
        )
        try:
            import torch

            if torch.cuda.is_available() and (
                "out of memory" in traceback_text.lower()
                or "cuda error" in traceback_text.lower()
                or isinstance(exc, torch.OutOfMemoryError)
            ):
                torch.cuda.empty_cache()
        except Exception:
            pass
        gpu = _gpu_metrics()
        return {
            **common,
            "stdout": "",
            "stderr": traceback_text,
            "returncode": 1,
            "decode_ms": None,
            "preprocess_ms": None,
            "generate_ms": None,
            "output_tokens": None,
            "peak_vram_mb": gpu.get("gpu_memory_used_mb")
            or gpu.get("peak_torch_reserved_mb"),
            "gpu_utilization_percent": gpu.get("gpu_utilization_percent"),
            "model_load_count": MODEL_LOAD_COUNT,
            "sample_count": None,
            "sample_times": [],
            "sample_fps": None,
            "sample_plan_sha256": None,
            "sample_width": None,
            "sample_height": None,
            "sample_pixels_sha256": None,
            "decoder": None,
            "ffmpeg_argv": [],
            "wall_time_ms": round((time.monotonic() - started) * 1000),
        }


def _worker_protocol_error(
    request: dict[str, Any] | None,
    *,
    model_id: str,
    revision: str,
    error: str,
) -> dict[str, Any]:
    request = request or {}
    return {
        "request_id": request.get("request_id"),
        "clip_id": request.get("clip_id"),
        "chunk_id": request.get("chunk_id"),
        "role": request.get("role"),
        "source_sha256": request.get("source_sha256"),
        "segment_plan_sha256": request.get("segment_plan_sha256"),
        "model_id": model_id,
        "model_revision": revision,
        "stdout": "",
        "stderr": error,
        "returncode": 1,
        "decode_ms": None,
        "preprocess_ms": None,
        "generate_ms": None,
        "output_tokens": None,
        "peak_vram_mb": None,
        "gpu_utilization_percent": None,
        "model_load_count": MODEL_LOAD_COUNT,
        "sample_count": None,
        "sample_times": [],
        "sample_fps": None,
        "sample_plan_sha256": None,
        "sample_width": None,
        "sample_height": None,
        "sample_pixels_sha256": None,
        "decoder": None,
        "ffmpeg_argv": [],
        "wall_time_ms": 0,
    }


def worker_main(model_id: str, revision: str) -> int:
    with redirect_stdout(sys.stderr):
        model, processor = _load_model(model_id, revision)
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            request: dict[str, Any] | None = None
            try:
                decoded = strict_json_loads(line)
                if not isinstance(decoded, dict):
                    raise TypeError("worker request must be a JSON object")
                request = decoded
                if (
                    str(request.get("model_id")) != model_id
                    or str(request.get("model_revision")) != revision
                ):
                    raise ValueError("worker request model identity mismatch")
                validate_worker_request(request)
                with redirect_stdout(sys.stderr):
                    response = _request(model, processor, request)
            except Exception:
                response = _worker_protocol_error(
                    request,
                    model_id=model_id,
                    revision=revision,
                    error=traceback.format_exc(),
                )
            sys.stdout.write(
                json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                + "\n"
            )
            sys.stdout.flush()
    finally:
        del model
        del processor
        gc.collect()
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception:
            pass
    return 0


def once_main(args: argparse.Namespace) -> int:
    with redirect_stdout(sys.stderr):
        model, processor = _load_model(args.model, args.revision)
    request = {
        "model_id": args.model,
        "model_revision": args.revision,
        "video_path": args.video,
        "start_seconds": args.start_seconds,
        "end_seconds": args.end_seconds,
        "fps": args.fps,
        "max_edge": args.max_edge,
        "prompt": args.prompt,
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "thinking_mode": args.thinking_mode,
        "sample_times": (
            strict_json_loads(args.sample_times_json)
            if args.sample_times_json
            else None
        ),
        "json_schema": (
            strict_json_loads(args.json_schema_json)
            if args.json_schema_json
            else None
        ),
    }
    with redirect_stdout(sys.stderr):
        response = _request(model, processor, request)
    if response["returncode"]:
        sys.stderr.write(str(response["stderr"]) + "\n")
        return int(response["returncode"])
    sys.stdout.write(str(response["stdout"]))
    sys.stdout.flush()
    receipt = {
        key: response[key]
        for key in (
            "sample_count",
            "sample_times",
            "sample_fps",
            "sample_plan_sha256",
            "sample_width",
            "sample_height",
            "sample_pixels_sha256",
            "decoder",
            "ffmpeg_argv",
            "decode_ms",
            "preprocess_ms",
            "generate_ms",
            "output_tokens",
            "peak_vram_mb",
            "gpu_utilization_percent",
            "model_load_count",
        )
    }
    sys.stderr.write(
        "NATIVE_VIDEO_RECEIPT:"
        + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="mode", required=True)
    worker = subparsers.add_parser("worker")
    worker.add_argument("--model", required=True)
    worker.add_argument("--revision", required=True)
    once = subparsers.add_parser("once")
    once.add_argument("--model", required=True)
    once.add_argument("--revision", required=True)
    once.add_argument("--video", required=True)
    once.add_argument("--start-seconds", type=float, required=True)
    once.add_argument("--end-seconds", type=float, required=True)
    once.add_argument("--fps", type=float, required=True)
    once.add_argument("--max-edge", type=int, default=MODEL_INPUT_MAX_EDGE)
    once.add_argument("--prompt", required=True)
    once.add_argument("--max-tokens", type=int, required=True)
    once.add_argument("--temperature", type=float, default=0.0)
    once.add_argument(
        "--thinking-mode",
        choices=("enabled", "disabled", "adaptive"),
        default="disabled",
    )
    once.add_argument("--sample-times-json")
    once.add_argument("--json-schema-json")
    args = parser.parse_args()
    if args.mode == "worker":
        return worker_main(args.model, args.revision)
    return once_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
