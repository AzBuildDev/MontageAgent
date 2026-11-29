"""Subprocess backend for direct local MP4/MOV inference via MLX-VLM."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
import importlib.metadata
import json
import threading
from typing import Callable


VIDEO_SUFFIXES = {".mp4", ".mov", ".mxf", ".m4v"}
DEFAULT_LOCAL_QWEN_MODEL_ID = "mlx-community/Qwen3.5-9B-MLX-4bit"
DEFAULT_LOCAL_QWEN_MODEL_REVISION = "938d8919941c6e7efd3c7150eff7fe9d12afa631"


class BackendError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackendResult:
    stdout: str
    stderr: str
    returncode: int
    wall_time_ms: int
    sample_count: int | None = None
    sample_times: tuple[float, ...] = ()
    sample_fps: float | None = None
    sample_plan_sha256: str | None = None
    sample_width: int | None = None
    sample_height: int | None = None
    sample_pixels_sha256: str | None = None
    decoder: str | None = None
    input_kind: str = "native_video"
    frame_paths: tuple[str, ...] = ()
    frame_times: tuple[float, ...] = ()
    frame_evidence: tuple[dict[str, object], ...] = ()
    frame_sha256: tuple[str, ...] = ()
    frame_ids: tuple[str, ...] = ()
    frame_count: int | None = None


def _receipt_from_stderr(stderr: str) -> tuple[str, dict[str, object] | None]:
    """Extract the once-mode receipt without mixing it into model stdout."""
    kept: list[str] = []
    receipt: dict[str, object] | None = None
    prefix = "NATIVE_VIDEO_RECEIPT:"
    for line in stderr.splitlines():
        if line.startswith(prefix):
            try:
                value = json.loads(line[len(prefix):])
                if isinstance(value, dict):
                    receipt = value
                    continue
            except json.JSONDecodeError:
                pass
        kept.append(line)
    return "\n".join(kept), receipt


def _result_from_wire(stdout: str, stderr: str, returncode: int, wall_time_ms: int, receipt: dict[str, object] | None = None) -> BackendResult:
    receipt = receipt or {}
    times = receipt.get("sample_times")
    sample_times = tuple(float(value) for value in times) if isinstance(times, list) else ()
    frame_paths_value = receipt.get("frame_paths")
    frame_paths = tuple(str(value) for value in frame_paths_value) if isinstance(frame_paths_value, list) else ()
    frame_times_value = receipt.get("frame_times")
    frame_times = tuple(float(value) for value in frame_times_value) if isinstance(frame_times_value, list) else ()
    frame_evidence_value = receipt.get("frame_evidence")
    frame_evidence = (
        tuple(dict(value) for value in frame_evidence_value if isinstance(value, dict))
        if isinstance(frame_evidence_value, list)
        else ()
    )
    frame_sha_value = receipt.get("frame_sha256")
    frame_sha256 = tuple(str(value) for value in frame_sha_value) if isinstance(frame_sha_value, list) else ()
    frame_ids_value = receipt.get("frame_ids")
    frame_ids = tuple(str(value) for value in frame_ids_value) if isinstance(frame_ids_value, list) else ()
    return BackendResult(
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        wall_time_ms=wall_time_ms,
        sample_count=int(receipt["sample_count"]) if receipt.get("sample_count") is not None else None,
        sample_times=sample_times,
        sample_fps=float(receipt["sample_fps"]) if receipt.get("sample_fps") is not None else None,
        sample_plan_sha256=str(receipt["sample_plan_sha256"]) if receipt.get("sample_plan_sha256") else None,
        sample_width=int(receipt["sample_width"]) if receipt.get("sample_width") is not None else None,
        sample_height=int(receipt["sample_height"]) if receipt.get("sample_height") is not None else None,
        sample_pixels_sha256=str(receipt["sample_pixels_sha256"]) if receipt.get("sample_pixels_sha256") else None,
        decoder=str(receipt["decoder"]) if receipt.get("decoder") else None,
        input_kind=str(receipt.get("input_kind") or "native_video"),
        frame_paths=frame_paths,
        frame_times=frame_times,
        frame_evidence=frame_evidence,
        frame_sha256=frame_sha256,
        frame_ids=frame_ids,
        frame_count=int(receipt["frame_count"]) if receipt.get("frame_count") is not None else None,
    )


class NativeVideoBackend:
    backend_name = "mlx-vlm"
    backend_entrypoint = "mlx_vlm.generate --video"

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        cwd: str | Path | None = None,
        offline: bool = False,
    ) -> None:
        self.python_executable = python_executable or sys.executable
        self.cwd = str(cwd or Path(__file__).resolve().parents[1])
        self.offline = bool(offline)
        try:
            self.backend_version = importlib.metadata.version("mlx-vlm")
        except importlib.metadata.PackageNotFoundError:
            self.backend_version = "unknown"

    def run(
        self,
        *,
        model_id: str,
        revision: str,
        video_path: str | Path,
        prompt: str,
        fps: float,
        max_edge: int = 1920,
        max_tokens: int,
        temperature: float = 0.0,
        thinking_mode: str = "disabled",
        chunk_id: str | None = None,
        chunk_index: int | None = None,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
        sample_times: list[float] | tuple[float, ...] | None = None,
        json_schema: dict[str, object] | None = None,
        source_sha256: str | None = None,
        segment_plan_sha256: str | None = None,
    ) -> BackendResult:
        path = Path(video_path).expanduser().resolve()
        if not path.is_file():
            raise BackendError(f"video does not exist: {path}")
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise BackendError(f"unsupported video suffix: {path.suffix}")
        if not path.is_absolute():
            raise BackendError("video path must be absolute")
        if fps <= 0 or max_tokens <= 0 or max_edge < 64:
            raise BackendError("fps, max_tokens, and max_edge must be positive")
        if temperature < 0 or thinking_mode not in {"enabled", "disabled", "adaptive"}:
            raise BackendError("temperature or thinking_mode is invalid")
        if start_seconds is not None or end_seconds is not None:
            if start_seconds is None or end_seconds is None or start_seconds < 0 or end_seconds <= start_seconds:
                raise BackendError("chunk start/end must define a positive interval")
            argv = [
                self.python_executable,
                str(Path(self.cwd) / "scripts" / "native_video_mlx_runner.py"),
                "once",
                "--model", model_id,
                "--revision", revision,
                "--video", str(path),
                "--start-seconds", str(start_seconds),
                "--end-seconds", str(end_seconds),
                "--fps", str(fps),
                "--max-edge", str(max_edge),
                "--prompt", prompt,
                "--max-tokens", str(max_tokens),
                "--temperature", str(temperature),
                "--thinking-mode", thinking_mode,
            ]
            if sample_times is not None:
                argv.extend(["--sample-times-json", json.dumps(list(sample_times), separators=(",", ":"))])
            if json_schema is not None:
                argv.extend(["--json-schema-json", json.dumps(json_schema, separators=(",", ":"))])
        else:
            argv = [
                self.python_executable,
                "-m",
                "mlx_vlm.generate",
                "--model", model_id,
                "--revision", revision,
                "--video", str(path),
                "--fps", str(fps),
                "--prompt", prompt,
                "--max-tokens", str(max_tokens),
                "--temperature", str(temperature),
                "--thinking-mode", thinking_mode,
                "--no-verbose",
            ]
        env = os.environ.copy()
        # Xet transport flags belong to model download/setup, not inference.
        # Keeping the runtime environment neutral also makes worker and once
        # execution use the same cached snapshot path.
        env.pop("HF_HUB_DISABLE_XET", None)
        if self.offline:
            env["HF_HUB_OFFLINE"] = "1"
            env["TRANSFORMERS_OFFLINE"] = "1"
        started = time.monotonic()
        completed = subprocess.run(argv, cwd=self.cwd, env=env, capture_output=True, text=True, check=False)
        stderr, receipt = _receipt_from_stderr(completed.stderr)
        return _result_from_wire(
            completed.stdout, stderr, completed.returncode,
            round((time.monotonic() - started) * 1000), receipt,
        )


class NativeVideoWorkerBackend(NativeVideoBackend):
    """One in-memory MLX model worker for one model pass.

    The worker is intentionally short-lived at pass boundaries: Qwen A,
    Gemma B and Gemma C are isolated roles, while every chunk in one pass is
    handled by the same loaded model process.
    """

    backend_entrypoint = "native_video_mlx_runner.py worker"

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._active_process: subprocess.Popen[str] | None = None
        self._process_lock = threading.RLock()
        self._cancel_requested = False
        self._last_run_cancelled = False

    @property
    def active(self) -> bool:
        with self._process_lock:
            return self._active_process is not None

    @property
    def last_run_cancelled(self) -> bool:
        return self._last_run_cancelled

    def cancel(self) -> bool:
        """Terminate the current worker process, if one is running."""
        with self._process_lock:
            process = self._active_process
            if process is None:
                return False
            self._cancel_requested = True
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        return True

    def unload(self) -> bool:
        """Unload the resident model by ending its worker process."""
        return self.cancel()

    def run_pass(
        self,
        requests: list[dict[str, object]],
        *,
        on_item_started: Callable[[int], None] | None = None,
        on_result: Callable[[int, BackendResult], None] | None = None,
    ) -> list[BackendResult]:
        if not requests:
            return []
        model_id = str(requests[0]["model_id"])
        revision_value = requests[0].get("revision")
        if revision_value is None:
            revision_value = requests[0].get("model_revision")
        revision = str(revision_value) if revision_value is not None else None
        if revision is None and model_id == DEFAULT_LOCAL_QWEN_MODEL_ID:
            revision = DEFAULT_LOCAL_QWEN_MODEL_REVISION
        for request in requests:
            request_model = str(request.get("model_id", model_id))
            request_revision_value = request.get("revision")
            if request_revision_value is None:
                request_revision_value = request.get("model_revision")
            request_revision = str(request_revision_value) if request_revision_value is not None else None
            if request_revision is None and request_model == DEFAULT_LOCAL_QWEN_MODEL_ID:
                request_revision = DEFAULT_LOCAL_QWEN_MODEL_REVISION
            if request_model != model_id or request_revision != revision:
                raise BackendError("one resident worker pass must use one model and revision")
        argv = [
            self.python_executable,
            str(Path(self.cwd) / "scripts" / "native_video_mlx_runner.py"),
            "worker", "--model", model_id,
        ]
        if revision is not None:
            argv.extend(["--revision", revision])
        env = os.environ.copy()
        env.pop("HF_HUB_DISABLE_XET", None)
        if self.offline:
            env["HF_HUB_OFFLINE"] = "1"
            env["TRANSFORMERS_OFFLINE"] = "1"
        started = time.monotonic()
        process = subprocess.Popen(
            argv, cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        with self._process_lock:
            self._active_process = process
            self._cancel_requested = False
            self._last_run_cancelled = False
        results: list[BackendResult] = []
        try:
            assert process.stdin is not None
            assert process.stdout is not None
            for request_index, request in enumerate(requests):
                if on_item_started is not None:
                    on_item_started(request_index)
                input_kind = str(request.get("input_kind", "native_video"))
                if input_kind not in {"native_video", "frames"}:
                    raise BackendError(f"unsupported input_kind: {input_kind}")
                wire = {
                    "request_id": request.get("request_id"),
                    "clip_id": request.get("clip_id"),
                    "chunk_id": request.get("chunk_id"),
                    "role": request.get("role"),
                    "source_sha256": request.get("source_sha256"),
                    "segment_plan_sha256": request.get("segment_plan_sha256"),
                    "model_id": model_id,
                    "model_revision": revision,
                    "max_edge": request.get("max_edge", 1920),
                    "prompt": request["prompt"],
                    "max_tokens": request["max_tokens"],
                    "temperature": request.get("temperature", 0.0),
                    "thinking_mode": request.get("thinking_mode", "disabled"),
                    "runtime_config": request.get("runtime_config"),
                    "sample_times": request.get("sample_times"),
                    "json_schema": request.get("json_schema"),
                    "input_kind": input_kind,
                }
                if input_kind == "native_video":
                    wire.update(
                        {
                            "video_path": str(request["video_path"]),
                            "start_seconds": request["start_seconds"],
                            "end_seconds": request["end_seconds"],
                            "fps": request["fps"],
                        }
                    )
                else:
                    frame_paths = request.get("frame_paths")
                    if not isinstance(frame_paths, (list, tuple)) or not frame_paths:
                        raise BackendError("frames request requires a non-empty frame_paths list")
                    wire["frame_paths"] = list(frame_paths)
                    wire["frame_times"] = request.get("frame_times")
                    wire["frame_sha256"] = request.get("frame_sha256")
                    wire["frame_ids"] = request.get("frame_ids")
                process.stdin.write(json.dumps(wire, ensure_ascii=False) + "\n")
                process.stdin.flush()
                response_line = process.stdout.readline()
                if not response_line:
                    self._last_run_cancelled = self._cancel_requested
                    result = BackendResult("", "worker exited before response", 1, round((time.monotonic() - started) * 1000))
                    results.append(result)
                    if on_result is not None:
                        on_result(request_index, result)
                    break
                try:
                    response = json.loads(response_line)
                    result = _result_from_wire(
                        str(response.get("stdout", "")), str(response.get("stderr", "")),
                        int(response.get("returncode", 1)), int(response.get("wall_time_ms", 0)), response,
                    )
                    results.append(result)
                    if on_result is not None:
                        on_result(request_index, result)
                    print(
                        f"[native-video] {request.get('role', 'pass')} "
                        f"{len(results)}/{len(requests)} complete "
                        f"({result.wall_time_ms} ms, rc={result.returncode})",
                        file=sys.stderr,
                        flush=True,
                    )
                except json.JSONDecodeError as exc:
                    result = BackendResult("", f"worker returned non-JSON: {response_line[:200]!r}: {exc}", 1, round((time.monotonic() - started) * 1000))
                    results.append(result)
                    if on_result is not None:
                        on_result(request_index, result)
            while len(results) < len(requests):
                result_index = len(results)
                result = BackendResult("", "worker returned fewer responses", 1, round((time.monotonic() - started) * 1000))
                results.append(result)
                if on_result is not None:
                    on_result(result_index, result)
            return results
        finally:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except BrokenPipeError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            with self._process_lock:
                self._last_run_cancelled = self._cancel_requested
                self._active_process = None
