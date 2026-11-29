"""Run a Qwen-only native-video stage benchmark without publishing reports."""

from __future__ import annotations

import argparse
import json
import shutil
import time
import uuid
from pathlib import Path

try:
    from scripts.native_video_chunks import (
        build_chunk_plan,
        chunk_plan_sha256,
        validate_chunk_plan,
    )
    from scripts.native_video_contract import parse_response, validate_role_report
    from scripts.native_video_cuda_backend import NativeVideoCudaWorkerBackend
    from scripts.native_video_mlx_runner import (
        read_video_interval,
        sample_pixels_sha256,
        sample_plan_sha256,
        write_memory_video_cache,
    )
    from scripts.native_video_pipeline import (
        DEFAULT_CHUNK_SECONDS,
        DEFAULT_FPS,
        DEFAULT_MAX_COHORT_CACHE_BYTES,
        DEFAULT_MAX_TOKENS,
        DEFAULT_MODEL_INPUT_MAX_EDGE,
        DEFAULT_OVERLAP_SECONDS,
        _discover_videos,
        _chunk_prompt_context,
        _estimate_decoded_cache_bytes,
        _expected_sample_plan,
        _execute_pass,
        _source_fingerprint,
        _stable_ffprobe,
        _validate_runtime_limits,
        clip_identity,
        prompt_for_report,
    )
except ModuleNotFoundError:
    from native_video_chunks import (
        build_chunk_plan,
        chunk_plan_sha256,
        validate_chunk_plan,
    )
    from native_video_contract import parse_response, validate_role_report
    from native_video_cuda_backend import NativeVideoCudaWorkerBackend
    from native_video_mlx_runner import (
        read_video_interval,
        sample_pixels_sha256,
        sample_plan_sha256,
        write_memory_video_cache,
    )
    from native_video_pipeline import (
        DEFAULT_CHUNK_SECONDS,
        DEFAULT_FPS,
        DEFAULT_MAX_COHORT_CACHE_BYTES,
        DEFAULT_MAX_TOKENS,
        DEFAULT_MODEL_INPUT_MAX_EDGE,
        DEFAULT_OVERLAP_SECONDS,
        _discover_videos,
        _chunk_prompt_context,
        _estimate_decoded_cache_bytes,
        _expected_sample_plan,
        _execute_pass,
        _source_fingerprint,
        _stable_ffprobe,
        _validate_runtime_limits,
        clip_identity,
        prompt_for_report,
    )


def _remove_benchmark_cache(output: Path, cache_dir: Path) -> None:
    expected = output.parent.resolve() / (output.stem + "-cache")
    if cache_dir.absolute() != expected.absolute():
        raise RuntimeError("refusing to remove an unrecognized benchmark cache path")
    if not cache_dir.exists():
        return
    is_junction = getattr(cache_dir, "is_junction", lambda: False)
    if cache_dir.is_symlink() or is_junction():
        raise RuntimeError("refusing to recursively remove a linked benchmark cache")
    resolved = cache_dir.resolve(strict=True)
    if resolved.parent != output.parent.resolve():
        raise RuntimeError("benchmark cache escaped the output directory")
    shutil.rmtree(resolved)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output-json", required=True)
    parser.add_argument("--source-root-id")
    parser.add_argument("--max-videos", type=int, default=10)
    parser.add_argument("--model", default="Qwen/Qwen3.5-9B")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--fps", type=float, default=DEFAULT_FPS)
    parser.add_argument("--chunk-seconds", type=float, default=DEFAULT_CHUNK_SECONDS)
    parser.add_argument("--overlap-seconds", type=float, default=DEFAULT_OVERLAP_SECONDS)
    parser.add_argument("--max-edge", type=int, default=DEFAULT_MODEL_INPUT_MAX_EDGE)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument(
        "--max-cache-bytes",
        type=int,
        default=DEFAULT_MAX_COHORT_CACHE_BYTES,
    )
    args = parser.parse_args()

    root = Path(args.input).expanduser().resolve()
    output = Path(args.output_json).expanduser().resolve()
    if not root.is_dir():
        parser.error("--input must be an existing directory")
    if root in output.parents:
        parser.error("--output-json must not be inside the source directory")
    if args.max_videos <= 0:
        parser.error("--max-videos must be positive")
    _validate_runtime_limits(
        fps=args.fps,
        max_tokens=args.max_tokens,
        temperature=0.0,
        chunk_seconds=args.chunk_seconds,
        overlap_seconds=args.overlap_seconds,
        max_edge=args.max_edge,
        max_cohort_cache_bytes=args.max_cache_bytes,
    )
    videos = _discover_videos(
        root,
        max_videos=args.max_videos,
        max_discovered_videos=args.max_videos,
    )
    logical_root_id = args.source_root_id or str(
        uuid.uuid5(uuid.NAMESPACE_URL, str(root))
    )
    precomputed: list[
        tuple[
            Path,
            float,
            list[dict[str, object]],
            tuple[int, int, int, int],
        ]
    ] = []
    estimated_cache_bytes = 0
    for video in videos:
        probe, source_fingerprint = _stable_ffprobe(video)
        duration = float(probe["duration_seconds"])
        plan = build_chunk_plan(
            duration,
            policy="auto",
            chunk_seconds=args.chunk_seconds,
            overlap_seconds=args.overlap_seconds,
        )
        validate_chunk_plan(plan, duration)
        for chunk in plan:
            sample_count, _, _ = _expected_sample_plan(
                float(chunk["start_seconds"]),
                float(chunk["end_seconds"]),
                args.fps,
            )
        estimated_cache_bytes += _estimate_decoded_cache_bytes(
            plan,
            fps=args.fps,
            max_edge=args.max_edge,
        )
        if estimated_cache_bytes > args.max_cache_bytes:
            raise ValueError(
                "Qwen benchmark decoded-cache estimate exceeds "
                f"--max-cache-bytes ({estimated_cache_bytes} > "
                f"{args.max_cache_bytes})"
            )
        precomputed.append((video, duration, plan, source_fingerprint))

    output.parent.mkdir(parents=True, exist_ok=True)
    cache_dir = output.parent / (output.stem + "-cache")
    _remove_benchmark_cache(output, cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    requests: list[dict[str, object]] = []
    chunk_records: list[dict[str, object]] = []
    decode_started = time.monotonic()
    try:
        for video_index, (
            video,
            duration,
            plan,
            source_fingerprint,
        ) in enumerate(precomputed):
            identity = clip_identity(
                video,
                root,
                duration,
                logical_root_id,
                expected_fingerprint=source_fingerprint,
            )
            plan_sha256 = chunk_plan_sha256(plan)
            for chunk in plan:
                sample_count, _, _ = _expected_sample_plan(
                    float(chunk["start_seconds"]),
                    float(chunk["end_seconds"]),
                    args.fps,
                )
                cache_path = cache_dir / f"video-{video_index:03d}-chunk-{int(chunk['chunk_index']):04d}.rgb24.npy"
                if _source_fingerprint(video) != identity.source_fingerprint:
                    raise RuntimeError(
                        f"source changed before benchmark decode: {video.name}"
                    )
                memory = read_video_interval(
                    video,
                    start_seconds=float(chunk["start_seconds"]),
                    end_seconds=float(chunk["end_seconds"]),
                    fps=args.fps,
                    max_edge=args.max_edge,
                )
                if _source_fingerprint(video) != identity.source_fingerprint:
                    raise RuntimeError(
                        f"source changed during benchmark decode: {video.name}"
                    )
                local_duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
                chunk_id = f"{identity.clip_id}:{int(chunk['chunk_index'])}"
                write_memory_video_cache(
                    memory,
                    cache_path,
                    source_sha256=identity.source_sha256,
                    clip_id=identity.clip_id,
                    chunk_id=chunk_id,
                    segment_plan_sha256=plan_sha256,
                    requested_fps=args.fps,
                )
                context = _chunk_prompt_context(cache_path, chunk)
                prompt = prompt_for_report(
                    local_duration,
                    sample_manifest=context.sample_manifest,
                    canvas_layout=context.canvas_layout,
                    canvas_version=context.canvas_version,
                    role="generator",
                    global_start=float(chunk["start_seconds"]),
                    global_end=float(chunk["end_seconds"]),
                )
                requests.append({
                    "request_id": chunk_id,
                    "clip_id": identity.clip_id,
                    "chunk_id": chunk_id,
                    "role": "generator",
                    "model_id": args.model,
                    "revision": args.revision,
                    "video_path": str(video),
                    "start_seconds": float(chunk["start_seconds"]),
                    "end_seconds": float(chunk["end_seconds"]),
                    "fps": args.fps,
                    "max_edge": args.max_edge,
                    "prompt": prompt,
                    "max_tokens": args.max_tokens,
                    "temperature": 0.0,
                    "thinking_mode": "disabled",
                    "source_sha256": identity.source_sha256,
                    "segment_plan_sha256": plan_sha256,
                    "sample_cache_path": str(cache_path),
                    "json_schema": context.role_schema,
                })
                chunk_records.append({
                    "relative_path": identity.relative_path,
                    "chunk_index": int(chunk["chunk_index"]),
                    "start_seconds": float(chunk["start_seconds"]),
                    "end_seconds": float(chunk["end_seconds"]),
                    "expected_sample_count": sample_count,
                    "sample_count": len(memory.sample_times),
                    "sample_plan_sha256": sample_plan_sha256(memory.sample_times, memory.sample_fps),
                    "sample_pixels_sha256": sample_pixels_sha256(memory.frames),
                    "sample_width": int(memory.frames.shape[3]),
                    "sample_height": int(memory.frames.shape[2]),
                    "frame_ids": list(context.frame_ids),
                    "canvas_layout": context.canvas_layout,
                })
        decode_elapsed = round((time.monotonic() - decode_started) * 1000)
        backend = NativeVideoCudaWorkerBackend()
        inference_started = time.monotonic()
        try:
            results = _execute_pass(backend, requests)
        finally:
            backend.close()
        inference_elapsed = round((time.monotonic() - inference_started) * 1000)
        rows = []
        for record, result in zip(chunk_records, results):
            parse_error = None
            validation_errors: list[str] = []
            if result.returncode == 0:
                try:
                    candidate = parse_response(result.stdout)
                    validation_errors = validate_role_report(
                        candidate.report,
                        float(record["end_seconds"]) - float(record["start_seconds"]),
                        frame_ids=record["frame_ids"],
                        deterministic_canvas_layout=record["canvas_layout"],
                    )
                except Exception as exc:
                    parse_error = f"{type(exc).__name__}: {exc}"
            rows.append({
                **record,
                "returncode": result.returncode,
                "stderr": result.stderr if result.returncode else "",
                "parse_error": parse_error,
                "validation_errors": validation_errors,
                "wall_time_ms": result.wall_time_ms,
                "decode_ms": result.decode_ms,
                "preprocess_ms": result.preprocess_ms,
                "generate_ms": result.generate_ms,
                "output_tokens": result.output_tokens,
                "peak_vram_mb": result.peak_vram_mb,
                "gpu_utilization_percent": result.gpu_utilization_percent,
                "model_load_count": result.model_load_count,
            })
        payload = {
            "input": str(root),
            "video_count": len(videos),
            "chunk_count": len(requests),
            "estimated_cache_bytes": estimated_cache_bytes,
            "max_cache_bytes": args.max_cache_bytes,
            "max_edge": args.max_edge,
            "max_tokens": args.max_tokens,
            "decode_elapsed_ms": decode_elapsed,
            "inference_elapsed_ms": inference_elapsed,
            "total_elapsed_ms": decode_elapsed + inference_elapsed,
            "all_success": all(
                row["returncode"] == 0
                and row["parse_error"] is None
                and not row["validation_errors"]
                for row in rows
            ),
            "model_load_counts": sorted({
                row["model_load_count"]
                for row in rows
                if row["model_load_count"] is not None
            }),
            "rows": rows,
        }
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "output_json": str(output),
            "video_count": payload["video_count"],
            "chunk_count": payload["chunk_count"],
            "total_elapsed_ms": payload["total_elapsed_ms"],
            "all_success": payload["all_success"],
            "model_load_counts": payload["model_load_counts"],
        }, ensure_ascii=False))
        return 0 if payload["all_success"] else 1
    finally:
        _remove_benchmark_cache(output, cache_dir)


if __name__ == "__main__":
    raise SystemExit(main())
