"""Subprocess backend for direct local MP4/MOV inference via MLX-VLM."""

from __future__ import annotations

from collections import deque
import math
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
import importlib.metadata
import json

try:
    from scripts.native_video_contract import strict_json_loads
except ModuleNotFoundError:
    from native_video_contract import strict_json_loads


VIDEO_SUFFIXES = {".mp4", ".mov", ".mxf", ".m4v"}
MAX_WORKER_RESPONSE_CHARS = 16 * 1024 * 1024
WORKER_STREAM_CHUNK_CHARS = 4096
DEFAULT_STDERR_TAIL_CHUNKS = 64
_LOCAL_INFERENCE_SECRET_PREFIXES = (
    "ANTHROPIC_",
    "AZURE_OPENAI_",
    "CLAUDE_",
    "DEEPSEEK_",
    "GEMINI_",
    "OPENAI_",
)
_LOCAL_INFERENCE_SECRET_NAMES = {
    "GOOGLE_API_KEY",
    "HF_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
}


class BackendError(RuntimeError):
    pass


def _local_inference_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in tuple(env):
        upper_name = name.upper()
        if (
            upper_name in _LOCAL_INFERENCE_SECRET_NAMES
            or upper_name.startswith(_LOCAL_INFERENCE_SECRET_PREFIXES)
        ):
            env.pop(name, None)
    # Xet transport flags belong to model setup, never local inference.
    env.pop("HF_HUB_DISABLE_XET", None)
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    env["HF_DATASETS_OFFLINE"] = "1"
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    env["TOKENIZERS_PARALLELISM"] = "false"
    env["WANDB_DISABLED"] = "true"
    env["PYTHONUTF8"] = "1"
    return env


def _drain_text_stream(
    stream: object,
    tail: deque[str],
    *,
    log: object | None = None,
) -> None:
    while True:
        chunk = stream.read(WORKER_STREAM_CHUNK_CHARS)
        if not chunk:
            return
        tail.append(chunk)
        if log is not None:
            log.write(chunk)
            log.flush()


def _sample_receipt_mismatch(
    request: dict[str, object],
    response: dict[str, object],
) -> str | None:
    expected = request.get("expected_sample_receipt")
    if expected is None:
        return None
    if not isinstance(expected, dict):
        return "expected_sample_receipt is not an object"
    try:
        if int(response.get("returncode", 1)) != 0:
            return None
    except (TypeError, ValueError):
        return "worker returncode is invalid"
    for key in (
        "sample_count",
        "sample_width",
        "sample_height",
        "sample_plan_sha256",
        "sample_pixels_sha256",
    ):
        if response.get(key) != expected.get(key):
            return (
                f"{key} mismatch with decoded cache: "
                f"expected {expected.get(key)!r}, got {response.get(key)!r}"
            )
    try:
        actual_times = tuple(float(value) for value in response["sample_times"])
        expected_times = tuple(float(value) for value in expected["sample_times"])
        actual_fps = float(response["sample_fps"])
        expected_fps = float(expected["sample_fps"])
    except (KeyError, TypeError, ValueError):
        return "worker sample timing receipt is invalid"
    if actual_times != expected_times:
        return "sample_times mismatch with decoded cache"
    if not math.isfinite(actual_fps) or abs(actual_fps - expected_fps) > 1e-9:
        return "sample_fps mismatch with decoded cache"
    return None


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
    ffmpeg_argv: tuple[str, ...] = ()
    decode_ms: int | None = None
    preprocess_ms: int | None = None
    generate_ms: int | None = None
    output_tokens: int | None = None
    peak_vram_mb: float | None = None
    gpu_utilization_percent: float | None = None
    model_load_count: int | None = None


def _receipt_from_stderr(stderr: str) -> tuple[str, dict[str, object] | None]:
    """Extract the once-mode receipt without mixing it into model stdout."""
    kept: list[str] = []
    receipt: dict[str, object] | None = None
    prefix = "NATIVE_VIDEO_RECEIPT:"
    for line in stderr.splitlines():
        if line.startswith(prefix):
            try:
                value = strict_json_loads(line[len(prefix):])
                if isinstance(value, dict):
                    receipt = value
                    continue
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        kept.append(line)
    return "\n".join(kept), receipt


def _result_from_wire(stdout: str, stderr: str, returncode: int, wall_time_ms: int, receipt: dict[str, object] | None = None) -> BackendResult:
    receipt = receipt or {}
    times = receipt.get("sample_times")
    sample_times = tuple(float(value) for value in times) if isinstance(times, list) else ()
    ffmpeg_argv = receipt.get("ffmpeg_argv")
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
        ffmpeg_argv=tuple(str(value) for value in ffmpeg_argv) if isinstance(ffmpeg_argv, list) else (),
        decode_ms=int(receipt["decode_ms"]) if receipt.get("decode_ms") is not None else None,
        preprocess_ms=int(receipt["preprocess_ms"]) if receipt.get("preprocess_ms") is not None else None,
        generate_ms=int(receipt["generate_ms"]) if receipt.get("generate_ms") is not None else None,
        output_tokens=int(receipt["output_tokens"]) if receipt.get("output_tokens") is not None else None,
        peak_vram_mb=float(receipt["peak_vram_mb"]) if receipt.get("peak_vram_mb") is not None else None,
        gpu_utilization_percent=float(receipt["gpu_utilization_percent"]) if receipt.get("gpu_utilization_percent") is not None else None,
        model_load_count=int(receipt["model_load_count"]) if receipt.get("model_load_count") is not None else None,
    )


class NativeVideoBackend:
    backend_name = "mlx-vlm"
    backend_entrypoint = "mlx_vlm.generate --video"

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        cwd: str | Path | None = None,
        request_timeout_seconds: float | None = None,
    ) -> None:
        self.python_executable = python_executable or sys.executable
        self.cwd = str(cwd or Path(__file__).resolve().parents[1])
        try:
            self.backend_version = importlib.metadata.version("mlx-vlm")
        except importlib.metadata.PackageNotFoundError:
            self.backend_version = "unknown"
        self.request_timeout_seconds = float(
            request_timeout_seconds
            if request_timeout_seconds is not None
            else os.environ.get("NATIVE_VIDEO_WORKER_TIMEOUT_SECONDS", "900")
        )
        if (
            not math.isfinite(self.request_timeout_seconds)
            or self.request_timeout_seconds <= 0
        ):
            raise ValueError("request timeout must be positive")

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
        if (
            not math.isfinite(float(fps))
            or fps <= 0
            or not 1 <= max_tokens <= 4096
            or not 64 <= max_edge <= 1920
            or len(prompt) > 2 * 1024 * 1024
        ):
            raise BackendError("fps, max_tokens, max_edge, or prompt is invalid")
        if (
            not math.isfinite(float(temperature))
            or temperature < 0
            or thinking_mode not in {"enabled", "disabled", "adaptive"}
        ):
            raise BackendError("temperature or thinking_mode is invalid")
        if start_seconds is not None or end_seconds is not None:
            if (
                start_seconds is None
                or end_seconds is None
                or not math.isfinite(float(start_seconds))
                or not math.isfinite(float(end_seconds))
                or start_seconds < 0
                or end_seconds <= start_seconds
            ):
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
        env = _local_inference_env()
        started = time.monotonic()
        try:
            completed = subprocess.run(
                argv,
                cwd=self.cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.request_timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            stderr = (
                exc.stderr.decode(errors="replace")
                if isinstance(exc.stderr, bytes)
                else str(exc.stderr or "")
            )
            return BackendResult(
                "",
                (
                    "MLX one-shot runner timed out after "
                    f"{self.request_timeout_seconds:g} seconds\n{stderr}"
                ).rstrip(),
                1,
                round((time.monotonic() - started) * 1000),
            )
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

    @staticmethod
    def _identity_mismatch(
        request: dict[str, object],
        response: dict[str, object],
    ) -> str | None:
        checks = {
            "request_id": request.get("request_id"),
            "clip_id": request.get("clip_id"),
            "chunk_id": request.get("chunk_id"),
            "role": request.get("role"),
            "source_sha256": request.get("source_sha256"),
            "segment_plan_sha256": request.get("segment_plan_sha256"),
            "model_id": request.get("model_id"),
            "model_revision": request.get("revision"),
        }
        for key, expected in checks.items():
            if expected is not None and str(response.get(key)) != str(expected):
                return f"{key} mismatch: expected {expected!r}, got {response.get(key)!r}"
        return _sample_receipt_mismatch(request, response)

    def run_pass(self, requests: list[dict[str, object]]) -> list[BackendResult]:
        if not requests:
            return []
        model_id = str(requests[0]["model_id"])
        revision = str(requests[0]["revision"])
        if any(
            str(item["model_id"]) != model_id
            or str(item["revision"]) != revision
            for item in requests
        ):
            raise BackendError("one worker pass must use one pinned model revision")
        argv = [
            self.python_executable,
            str(Path(self.cwd) / "scripts" / "native_video_mlx_runner.py"),
            "worker", "--model", model_id, "--revision", revision,
        ]
        env = _local_inference_env()
        started = time.monotonic()
        log_dir = (
            Path(os.environ["NATIVE_VIDEO_WORKER_LOG_DIR"])
            if os.environ.get("NATIVE_VIDEO_WORKER_LOG_DIR")
            else Path(self.cwd) / "results" / "worker-logs"
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        process = subprocess.Popen(
            argv, cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="strict", bufsize=1,
        )
        stdin_stream = process.stdin
        stdout_stream = process.stdout
        stderr_stream = process.stderr
        if (
            stdin_stream is None
            or stdout_stream is None
            or stderr_stream is None
        ):
            process.kill()
            raise BackendError("MLX worker did not expose all required pipes")
        stdout_queue: queue.Queue[str | None] = queue.Queue(maxsize=2)
        stderr_tail: deque[str] = deque(
            maxlen=DEFAULT_STDERR_TAIL_CHUNKS
        )
        stderr_path = log_dir / (
            "native-video-mlx-worker-"
            + time.strftime("%Y%m%d-%H%M%S")
            + f"-{process.pid}-{uuid.uuid4().hex[:8]}.stderr.log"
        )

        def consume_stdout() -> None:
            try:
                while line := stdout_stream.readline(
                    MAX_WORKER_RESPONSE_CHARS + 1
                ):
                    try:
                        stdout_queue.put_nowait(line)
                    except queue.Full:
                        continue
            finally:
                try:
                    stdout_queue.put_nowait(None)
                except queue.Full:
                    pass

        def consume_stderr() -> None:
            try:
                log = stderr_path.open("a", encoding="utf-8", errors="replace")
            except OSError as exc:
                stderr_tail.append(f"stderr log open failed: {exc}\n")
                _drain_text_stream(stderr_stream, stderr_tail)
                return
            with log:
                _drain_text_stream(stderr_stream, stderr_tail, log=log)

        stdout_thread = threading.Thread(target=consume_stdout, daemon=True)
        stderr_thread = threading.Thread(target=consume_stderr, daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        results: list[BackendResult] = []
        try:
            for request in requests:
                exit_code = process.poll()
                if exit_code is not None:
                    results.append(
                        BackendResult(
                            "",
                            (
                                "MLX worker exited before request write; "
                                f"exit_code={exit_code}; full_log_path={stderr_path}\n"
                                + "".join(stderr_tail)
                            ),
                            int(exit_code),
                            round((time.monotonic() - started) * 1000),
                        )
                    )
                    break
                wire = {
                    "request_id": request.get("request_id"),
                    "clip_id": request.get("clip_id"),
                    "chunk_id": request.get("chunk_id"),
                    "role": request.get("role"),
                    "source_sha256": request.get("source_sha256"),
                    "segment_plan_sha256": request.get("segment_plan_sha256"),
                    "model_id": model_id,
                    "model_revision": revision,
                    "video_path": str(request["video_path"]),
                    "start_seconds": request["start_seconds"],
                    "end_seconds": request["end_seconds"],
                    "fps": request["fps"],
                    "max_edge": request.get("max_edge", 1920),
                    "prompt": request["prompt"],
                    "max_tokens": request["max_tokens"],
                    "temperature": request.get("temperature", 0.0),
                    "thinking_mode": request.get("thinking_mode", "disabled"),
                    "runtime_config": request.get("runtime_config"),
                    "sample_times": request.get("sample_times"),
                    "sample_cache_path": request.get("sample_cache_path"),
                    "json_schema": request.get("json_schema"),
                }
                try:
                    stdin_stream.write(
                        json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
                        + "\n"
                    )
                    stdin_stream.flush()
                except (BrokenPipeError, OSError) as exc:
                    results.append(
                        BackendResult(
                            "",
                            (
                                f"MLX worker write failed: {exc}; "
                                f"exit_code={process.poll()}; full_log_path={stderr_path}\n"
                                + "".join(stderr_tail)
                            ),
                            int(process.poll() or 1),
                            round((time.monotonic() - started) * 1000),
                        )
                    )
                    break
                try:
                    response_line = stdout_queue.get(
                        timeout=self.request_timeout_seconds
                    )
                except queue.Empty:
                    process.kill()
                    response_line = None
                if not response_line:
                    results.append(
                        BackendResult(
                            "",
                            (
                                "MLX worker exited or timed out before response; "
                                f"exit_code={process.poll()}; full_log_path={stderr_path}\n"
                                + "".join(stderr_tail)
                            ),
                            int(process.poll() or 1),
                            round((time.monotonic() - started) * 1000),
                        )
                    )
                    break
                try:
                    if len(response_line) > MAX_WORKER_RESPONSE_CHARS:
                        raise ValueError("worker response exceeds the protocol size limit")
                    response = strict_json_loads(response_line)
                    if not isinstance(response, dict):
                        raise TypeError("worker response must be a JSON object")
                    mismatch = self._identity_mismatch(request, response)
                    if mismatch:
                        raise ValueError(f"worker response identity mismatch: {mismatch}")
                    result = _result_from_wire(
                        str(response.get("stdout", "")), str(response.get("stderr", "")),
                        int(response.get("returncode", 1)), int(response.get("wall_time_ms", 0)), response,
                    )
                    results.append(result)
                    print(
                        f"[native-video] {request.get('role', 'pass')} "
                        f"{len(results)}/{len(requests)} complete "
                        f"({result.wall_time_ms} ms, rc={result.returncode})",
                        file=sys.stderr,
                        flush=True,
                    )
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    results.append(
                        BackendResult(
                            "",
                            f"MLX worker returned invalid response: {exc}",
                            1,
                            round((time.monotonic() - started) * 1000),
                        )
                    )
                    process.kill()
                    break
            while len(results) < len(requests):
                results.append(BackendResult("", "worker returned fewer responses", 1, round((time.monotonic() - started) * 1000)))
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
            stdout_thread.join(timeout=5)
            stderr_thread.join(timeout=5)
