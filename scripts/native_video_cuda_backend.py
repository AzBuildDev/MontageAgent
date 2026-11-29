"""Subprocess backend for the native Windows CUDA video runner."""

from __future__ import annotations

import atexit
from collections import deque
import importlib.metadata
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from scripts.native_video_contract import strict_json_loads
    from scripts.native_video_progress import emit_progress_marker
    from scripts.native_video_backend import (
        VIDEO_SUFFIXES,
        BackendError,
        BackendResult,
        DEFAULT_STDERR_TAIL_CHUNKS,
        MAX_WORKER_RESPONSE_CHARS,
        _drain_text_stream,
        _local_inference_env,
        _receipt_from_stderr,
        _result_from_wire,
        _sample_receipt_mismatch,
    )
except ModuleNotFoundError:
    from native_video_contract import strict_json_loads
    from native_video_progress import emit_progress_marker
    from native_video_backend import (
        VIDEO_SUFFIXES,
        BackendError,
        BackendResult,
        DEFAULT_STDERR_TAIL_CHUNKS,
        MAX_WORKER_RESPONSE_CHARS,
        _drain_text_stream,
        _local_inference_env,
        _receipt_from_stderr,
        _result_from_wire,
        _sample_receipt_mismatch,
    )


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "missing"


def _terminate_process_tree(process: subprocess.Popen[str] | Any) -> None:
    if not isinstance(process, subprocess.Popen):
        process.kill()
        return
    if os.name == "nt" and process.poll() is None:
        taskkill = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "taskkill.exe"
        )
        if taskkill.is_file():
            try:
                subprocess.run(
                    [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
            except subprocess.TimeoutExpired:
                pass
        if process.poll() is None:
            process.kill()
    elif process.poll() is None:
        process.kill()


class NativeVideoCudaBackend:
    backend_name = "transformers-cuda"
    backend_entrypoint = "native_video_cuda_runner.py once"
    decoder_policy = "ffmpeg-software-rgb24-tail-pad-map0-nostdin-cachehash-timeout-v5"

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        cwd: str | Path | None = None,
        request_timeout_seconds: float | None = None,
    ) -> None:
        self.python_executable = python_executable or sys.executable
        self.cwd = str(cwd or Path(__file__).resolve().parents[1])
        self.backend_version = canonical_backend_version()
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
        role: str = "generator",
        chunk_id: str | None = None,
        chunk_index: int | None = None,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
        sample_times: list[float] | tuple[float, ...] | None = None,
        json_schema: dict[str, object] | None = None,
        source_sha256: str | None = None,
        segment_plan_sha256: str | None = None,
        **_: Any,
    ) -> BackendResult:
        path = Path(video_path).expanduser().resolve()
        if not path.is_file():
            raise BackendError(f"video does not exist: {path}")
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise BackendError(f"unsupported video suffix: {path.suffix}")
        if start_seconds is None or end_seconds is None:
            raise BackendError("CUDA runner requires a bounded source interval")
        if (
            not math.isfinite(float(start_seconds))
            or not math.isfinite(float(end_seconds))
            or start_seconds < 0
            or end_seconds <= start_seconds
        ):
            raise BackendError("chunk start/end must define a positive interval")
        if (
            not math.isfinite(float(fps))
            or fps <= 0
            or not 1 <= max_tokens <= 4096
            or not 64 <= max_edge <= 1920
            or not math.isfinite(float(temperature))
            or temperature < 0
            or len(prompt) > 2 * 1024 * 1024
            or thinking_mode not in {"enabled", "disabled", "adaptive"}
        ):
            raise BackendError(
                "fps, max_tokens, max_edge, temperature, or prompt is invalid"
            )
        argv = [
            self.python_executable,
            str(Path(self.cwd) / "scripts" / "native_video_cuda_runner.py"),
            "once",
            "--model",
            model_id,
            "--revision",
            revision,
            "--video",
            str(path),
            "--start-seconds",
            str(start_seconds),
            "--end-seconds",
            str(end_seconds),
            "--fps",
            str(fps),
            "--max-edge",
            str(max_edge),
            "--prompt",
            prompt,
            "--max-tokens",
            str(max_tokens),
            "--temperature",
            str(temperature),
            "--thinking-mode",
            thinking_mode,
        ]
        if sample_times is not None:
            argv.extend(
                [
                    "--sample-times-json",
                    json.dumps(list(sample_times), separators=(",", ":")),
                ]
            )
        if json_schema is not None:
            argv.extend(
                [
                    "--json-schema-json",
                    json.dumps(json_schema, separators=(",", ":")),
                ]
            )
        started = time.monotonic()
        try:
            completed = subprocess.run(
                argv,
                cwd=self.cwd,
                env=_runtime_env(),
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
            result = BackendResult(
                "",
                (
                    "CUDA one-shot runner timed out after "
                    f"{self.request_timeout_seconds:g} seconds\n{stderr}"
                ).rstrip(),
                1,
                round((time.monotonic() - started) * 1000),
            )
            emit_progress_marker(
                stage="semantic_analysis",
                role=role,
                completed=1,
                total=1,
                wall_time_ms=max(0, int(result.wall_time_ms)),
                current_file=path.name,
                chunk_index=chunk_index,
            )
            return result
        stderr, receipt = _receipt_from_stderr(completed.stderr)
        result = _result_from_wire(
            completed.stdout,
            stderr,
            completed.returncode,
            round((time.monotonic() - started) * 1000),
            receipt,
        )
        emit_progress_marker(
            stage="semantic_analysis",
            role=role,
            completed=1,
            total=1,
            wall_time_ms=max(0, int(result.wall_time_ms)),
            current_file=path.name,
            chunk_index=chunk_index,
        )
        return result


class NativeVideoCudaWorkerBackend(NativeVideoCudaBackend):
    backend_entrypoint = "native_video_cuda_runner.py worker"

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        cwd: str | Path | None = None,
        request_timeout_seconds: float | None = None,
        stderr_tail_lines: int = DEFAULT_STDERR_TAIL_CHUNKS,
        max_restarts_per_pass: int = 3,
    ) -> None:
        super().__init__(
            python_executable=python_executable,
            cwd=cwd,
            request_timeout_seconds=request_timeout_seconds,
        )
        self._worker_process: subprocess.Popen[str] | None = None
        self._worker_model: tuple[str, str] | None = None
        if not 1 <= stderr_tail_lines <= 256:
            raise ValueError("stderr tail chunks must be between 1 and 256")
        self._worker_stderr: deque[str] = deque(maxlen=stderr_tail_lines)
        self._worker_stderr_thread: threading.Thread | None = None
        self._worker_stdout_thread: threading.Thread | None = None
        self._worker_stdout_queue: queue.Queue[str | None] | None = None
        self._worker_stderr_path: Path | None = None
        if max_restarts_per_pass < 0:
            raise ValueError("max_restarts_per_pass cannot be negative")
        self.max_restarts_per_pass = int(max_restarts_per_pass)
        atexit.register(self.close)

    @staticmethod
    def _is_fatal_cuda_error(stderr: str) -> bool:
        lowered = stderr.lower()
        return any(
            marker in lowered
            for marker in (
                "out of memory",
                "torch.outofmemoryerror",
                "cuda error",
                "cublas",
                "illegal memory access",
            )
        )

    def _start_worker(
        self,
        model_id: str,
        revision: str,
    ) -> subprocess.Popen[str]:
        self.close()
        argv = [
            self.python_executable,
            str(Path(self.cwd) / "scripts" / "native_video_cuda_runner.py"),
            "worker",
            "--model",
            model_id,
            "--revision",
            revision,
        ]
        log_dir = (
            Path(os.environ["NATIVE_VIDEO_WORKER_LOG_DIR"])
            if os.environ.get("NATIVE_VIDEO_WORKER_LOG_DIR")
            else Path(self.cwd) / "results" / "worker-logs"
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        process = subprocess.Popen(
            argv,
            cwd=self.cwd,
            env=_runtime_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="strict",
            bufsize=1,
        )
        stdin_stream = process.stdin
        stdout_stream = process.stdout
        stderr_stream = process.stderr
        if (
            stdin_stream is None
            or stdout_stream is None
            or stderr_stream is None
        ):
            _terminate_process_tree(process)
            raise BackendError("CUDA worker did not expose all required pipes")
        self._worker_process = process
        self._worker_model = (model_id, revision)
        stderr_tail: deque[str] = deque(maxlen=self._worker_stderr.maxlen)
        stdout_queue: queue.Queue[str | None] = queue.Queue(maxsize=2)
        self._worker_stderr = stderr_tail
        self._worker_stdout_queue = stdout_queue
        stderr_path = log_dir / (
            "native-video-cuda-worker-"
            + time.strftime("%Y%m%d-%H%M%S")
            + f"-{process.pid}-{uuid.uuid4().hex[:8]}.stderr.log"
        )
        self._worker_stderr_path = stderr_path

        def consume_stderr() -> None:
            try:
                log = stderr_path.open("a", encoding="utf-8", errors="replace")
            except OSError as exc:
                stderr_tail.append(f"stderr log open failed: {exc}\n")
                _drain_text_stream(stderr_stream, stderr_tail)
                return
            with log:
                log.write(
                    json.dumps(
                        {
                            "event": "worker_started",
                            "pid": process.pid,
                            "argv": argv,
                            "model_id": model_id,
                            "revision": revision,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                _drain_text_stream(stderr_stream, stderr_tail, log=log)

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

        self._worker_stderr_thread = threading.Thread(
            target=consume_stderr,
            daemon=True,
        )
        self._worker_stderr_thread.start()
        self._worker_stdout_thread = threading.Thread(
            target=consume_stdout,
            daemon=True,
        )
        self._worker_stdout_thread.start()
        return process

    def _ensure_worker(
        self,
        model_id: str,
        revision: str,
    ) -> subprocess.Popen[str]:
        process = self._worker_process
        if (
            process is None
            or process.poll() is not None
            or self._worker_model != (model_id, revision)
        ):
            process = self._start_worker(model_id, revision)
        return process

    def close(self) -> None:
        process = self._worker_process
        stderr_thread = self._worker_stderr_thread
        stdout_thread = self._worker_stdout_thread
        self._worker_process = None
        self._worker_model = None
        self._worker_stderr_thread = None
        self._worker_stdout_thread = None
        self._worker_stdout_queue = None
        if process is None:
            return
        stderr_path = self._worker_stderr_path
        try:
            if process.stdin is not None:
                process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(process)
            process.wait(timeout=10)
        if stderr_thread is not None:
            stderr_thread.join(timeout=5)
        if stdout_thread is not None:
            stdout_thread.join(timeout=5)
        if stderr_thread is not None and stderr_thread.is_alive() and process.stderr is not None:
            process.stderr.close()
            stderr_thread.join(timeout=1)
        if stdout_thread is not None and stdout_thread.is_alive() and process.stdout is not None:
            process.stdout.close()
            stdout_thread.join(timeout=1)
        if stderr_path is not None:
            try:
                with stderr_path.open("a", encoding="utf-8", errors="replace") as log:
                    log.write(
                        json.dumps(
                            {
                                "event": "worker_exited",
                                "pid": process.pid,
                                "returncode": process.returncode,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            except OSError:
                pass

    def _worker_stderr_text(self) -> str:
        tail = "".join(self._worker_stderr)
        if self._worker_stderr_path is not None:
            return (
                f"CUDA worker stderr tail follows; full_log_path={self._worker_stderr_path}\n"
                + tail
            )
        return tail

    def _read_response_line(self, process: subprocess.Popen[str]) -> str | None:
        stdout_queue = self._worker_stdout_queue
        if stdout_queue is None:
            return None
        try:
            line = stdout_queue.get(timeout=self.request_timeout_seconds)
        except queue.Empty:
            try:
                _terminate_process_tree(process)
            finally:
                return None
        return line

    @staticmethod
    def _identity_mismatch(request: dict[str, object], response: dict[str, Any]) -> str | None:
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
            if expected is None:
                continue
            actual = response.get(key)
            if str(actual) != str(expected):
                return f"{key} mismatch: expected {expected!r}, got {actual!r}"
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
        process = self._ensure_worker(model_id, revision)
        results: list[BackendResult] = []
        healthy = True
        restart_count = 0
        try:
            for request in requests:
                exit_code = process.poll()
                if exit_code is not None:
                    healthy = False
                    stderr_text = self._worker_stderr_text()
                    results.append(
                        BackendResult(
                            "",
                            f"CUDA worker exited before request write; exit_code={exit_code}\n{stderr_text}",
                            int(exit_code),
                            0,
                        )
                    )
                    self.close()
                    if (
                        len(results) < len(requests)
                        and restart_count < self.max_restarts_per_pass
                    ):
                        restart_count += 1
                        process = self._ensure_worker(model_id, revision)
                        healthy = True
                        continue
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
                    stdin_stream = process.stdin
                    if stdin_stream is None:
                        raise OSError("CUDA worker stdin is unavailable")
                    stdin_stream.write(
                        json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
                        + "\n"
                    )
                    stdin_stream.flush()
                except (BrokenPipeError, OSError) as exc:
                    healthy = False
                    exit_code = process.poll()
                    stderr_text = self._worker_stderr_text()
                    results.append(
                        BackendResult(
                            "",
                            (
                                f"CUDA worker write failed: {exc}; "
                                f"exit_code={exit_code}\n{stderr_text}"
                            ),
                            int(exit_code if exit_code is not None else 1),
                            0,
                        )
                    )
                    self.close()
                    if (
                        len(results) < len(requests)
                        and restart_count < self.max_restarts_per_pass
                    ):
                        restart_count += 1
                        process = self._ensure_worker(model_id, revision)
                        healthy = True
                        continue
                    break
                response_line = self._read_response_line(process)
                if not response_line:
                    healthy = False
                    exit_code = process.poll()
                    stderr_text = self._worker_stderr_text()
                    results.append(
                        BackendResult(
                            "",
                            (
                                "CUDA worker exited or timed out before response; "
                                f"exit_code={exit_code}\n{stderr_text}"
                            ),
                            int(exit_code if exit_code is not None else 1),
                            0,
                        )
                    )
                    self.close()
                    if (
                        len(results) < len(requests)
                        and restart_count < self.max_restarts_per_pass
                    ):
                        restart_count += 1
                        process = self._ensure_worker(model_id, revision)
                        healthy = True
                        continue
                    break
                try:
                    if len(response_line) > MAX_WORKER_RESPONSE_CHARS:
                        raise ValueError("worker response exceeds the protocol size limit")
                    response = strict_json_loads(response_line)
                    if not isinstance(response, dict):
                        raise TypeError("worker response must be a JSON object")
                    mismatch = self._identity_mismatch(request, response)
                    if mismatch:
                        healthy = False
                        result = BackendResult(
                            "",
                            f"CUDA worker response identity mismatch: {mismatch}",
                            1,
                            int(response.get("wall_time_ms", 0) or 0),
                        )
                        results.append(result)
                        self.close()
                        if (
                            len(results) < len(requests)
                            and restart_count < self.max_restarts_per_pass
                        ):
                            restart_count += 1
                            process = self._ensure_worker(model_id, revision)
                            healthy = True
                            continue
                        break
                    result = _result_from_wire(
                        str(response.get("stdout", "")),
                        str(response.get("stderr", "")),
                        int(response.get("returncode", 1)),
                        int(response.get("wall_time_ms", 0)),
                        response,
                    )
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    healthy = False
                    result = BackendResult(
                        "",
                        f"CUDA worker returned invalid JSON: {exc}",
                        1,
                        0,
                    )
                results.append(result)
                print(
                    f"[native-video-cuda] {request.get('role', 'pass')} "
                    f"{len(results)}/{len(requests)} complete "
                    f"({result.wall_time_ms} ms, rc={result.returncode})",
                    file=sys.stderr,
                    flush=True,
                )
                emit_progress_marker(
                    stage="semantic_analysis",
                    role=str(request.get("role", "generator")),
                    completed=len(results),
                    total=len(requests),
                    wall_time_ms=max(0, int(result.wall_time_ms)),
                    current_file=str(request.get("video_path", "")),
                    chunk_index=request.get("chunk_index"),  # type: ignore[arg-type]
                )
                if result.returncode and self._is_fatal_cuda_error(result.stderr):
                    print(
                        "[native-video-cuda] fatal CUDA error; restarting worker "
                        "before next request",
                        file=sys.stderr,
                        flush=True,
                    )
                    self.close()
                    if (
                        len(results) < len(requests)
                        and restart_count < self.max_restarts_per_pass
                    ):
                        restart_count += 1
                        process = self._ensure_worker(model_id, revision)
                        if process.stdin is None:
                            raise BackendError(
                                "restarted CUDA worker stdin is unavailable"
                            )
                        healthy = True
                    elif len(results) < len(requests):
                        healthy = False
                        break
                elif not healthy:
                    self.close()
                    if (
                        len(results) < len(requests)
                        and restart_count < self.max_restarts_per_pass
                    ):
                        restart_count += 1
                        process = self._ensure_worker(model_id, revision)
                        if process.stdin is None:
                            raise BackendError(
                                "restarted CUDA worker stdin is unavailable"
                            )
                        healthy = True
                    elif len(results) < len(requests):
                        break
            while len(results) < len(requests):
                results.append(
                    BackendResult(
                        "",
                        "CUDA worker returned fewer responses",
                        1,
                        0,
                    )
                )
            return results
        finally:
            if process.poll() is not None:
                healthy = False
            if not healthy:
                self.close()


def _runtime_env() -> dict[str, str]:
    env = _local_inference_env()
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    return env


def canonical_backend_version() -> str:
    payload = {
        "torch": _package_version("torch"),
        "transformers": _package_version("transformers"),
        "bitsandbytes": _package_version("bitsandbytes"),
        "lm-format-enforcer": _package_version("lm-format-enforcer"),
        "quantization": os.environ.get(
            "NATIVE_VIDEO_QUANTIZATION",
            "4bit",
        ),
        "qwen_video_max_pixels": int(
            os.environ.get(
                "NATIVE_VIDEO_QWEN_MAX_VIDEO_PIXELS",
                "7000000",
            )
        ),
        "runner_protocol": (
            "worker-jsonl-cache-id-current-id-receipt-bind-bounded-io-"
            "timeout-restart-secret-scrub-v11"
        ),
        "decoder_policy": NativeVideoCudaBackend.decoder_policy,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))
