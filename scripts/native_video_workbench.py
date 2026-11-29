"""Local-only Windows workbench for Native Video production control."""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlparse
import webbrowser

try:
    from scripts.native_video_production import (
        add_human_review,
        connect_project_readonly,
        discover_media,
        enqueue_processing_jobs,
        evaluate_semantic_database,
        export_mac_delivery,
        inspect_media_specs,
        load_project,
        media_specification_from_probe,
        preflight_project,
        project_state,
        retry_job,
        run_queue,
        set_queue_state,
    )
except ModuleNotFoundError:
    from native_video_production import (
        add_human_review,
        connect_project_readonly,
        discover_media,
        enqueue_processing_jobs,
        evaluate_semantic_database,
        export_mac_delivery,
        inspect_media_specs,
        load_project,
        media_specification_from_probe,
        preflight_project,
        project_state,
        retry_job,
        run_queue,
        set_queue_state,
    )


MAX_REQUEST_BYTES = 1024 * 1024
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
MAX_DROP_FILES = 100
CUDA_PROGRESS_PATTERN = re.compile(
    r"\[native-video-cuda\]\s+"
    r"(?P<role>[a-z_]+)\s+"
    r"(?P<complete>\d+)/(?P<total>\d+)\s+complete\s+"
    r"\((?P<wall_ms>\d+)\s+ms,\s+rc=(?P<returncode>-?\d+)\)"
)
ROLE_ORDER = ("generator", "blind_reviewer", "adjudicator")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RuntimeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.operations: dict[str, dict[str, Any]] = {}

    def start(self, name: str) -> bool:
        with self.lock:
            current = self.operations.get(name)
            if current and current.get("status") == "running":
                return False
            self.operations[name] = {
                "status": "running",
                "error": None,
                "started_at": _utc_now(),
            }
            return True

    def finish(self, name: str, result: Any = None) -> None:
        with self.lock:
            current = self.operations.get(name) or {}
            self.operations[name] = {
                **current,
                "status": "complete",
                "error": None,
                "started_at": current.get("started_at"),
                "finished_at": _utc_now(),
                "progress": 1.0,
                "result": result,
            }

    def update(self, name: str, progress: dict[str, Any]) -> None:
        with self.lock:
            current = self.operations.get(name)
            if not current or current.get("status") != "running":
                return
            current.update(progress)
            current["updated_at"] = _utc_now()

    def fail(self, name: str, error: Exception) -> None:
        with self.lock:
            current = self.operations.get(name) or {}
            self.operations[name] = {
                **current,
                "status": "failed",
                "error": str(error),
                "started_at": current.get("started_at"),
                "finished_at": _utc_now(),
            }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.operations))


def gpu_snapshot() -> dict[str, Any]:
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,"
                "temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {"available": False}
    if completed.returncode or not completed.stdout.strip():
        return {"available": False}
    values = [value.strip() for value in completed.stdout.splitlines()[0].split(",")]
    if len(values) != 5:
        return {"available": False}
    return {
        "available": True,
        "name": values[0],
        "utilization_percent": float(values[1]),
        "memory_used_mb": float(values[2]),
        "memory_total_mb": float(values[3]),
        "temperature_c": float(values[4]),
    }


def _read_text_tail(path: Path, max_bytes: int = 512 * 1024) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as handle:
        size = path.stat().st_size
        handle.seek(max(0, size - max_bytes))
        return handle.read(max_bytes).decode("utf-8", errors="replace")


def parse_cuda_progress(text: str) -> dict[str, Any]:
    """Parse the real persistent-worker progress written to a job log."""
    matches = list(CUDA_PROGRESS_PATTERN.finditer(text))
    if not matches:
        return {
            "available": False,
            "role": None,
            "progress": None,
            "average_request_ms": None,
            "last_request_ms": None,
            "failed_request_count": 0,
        }
    last = matches[-1]
    role = last.group("role")
    complete = int(last.group("complete"))
    total = max(1, int(last.group("total")))
    role_progress = min(1.0, max(0.0, complete / total))
    progress = None
    if role in ROLE_ORDER:
        progress = min(
            1.0,
            (ROLE_ORDER.index(role) + role_progress) / len(ROLE_ORDER),
        )
    wall_times = [int(match.group("wall_ms")) for match in matches]
    role_states = []
    active_index = ROLE_ORDER.index(role) if role in ROLE_ORDER else -1
    for index, role_name in enumerate(ROLE_ORDER):
        role_states.append(
            {
                "role": role_name,
                "status": (
                    "complete"
                    if active_index > index
                    else "active"
                    if active_index == index
                    else "pending"
                ),
                "progress": role_progress if active_index == index else (
                    1.0 if active_index > index else 0.0
                ),
            }
        )
    return {
        "available": True,
        "role": role,
        "role_complete": complete,
        "role_total": total,
        "role_progress": role_progress,
        "progress": progress,
        "average_request_ms": round(sum(wall_times) / len(wall_times)),
        "last_request_ms": wall_times[-1],
        "failed_request_count": sum(
            int(match.group("returncode")) != 0
            for match in matches
        ),
        "role_states": role_states,
    }


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def processing_snapshot(
    state: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build truthful progress, speed and ETA metrics from jobs and log output."""
    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    jobs = list(state.get("jobs") or [])
    latest_by_path: dict[str, dict[str, Any]] = {}
    for job in jobs:
        latest_by_path.setdefault(str(job.get("relative_path") or ""), job)
    current = next(
        (job for job in latest_by_path.values() if job.get("status") == "running"),
        None,
    )
    log_progress = parse_cuda_progress("")
    elapsed_seconds = 0.0
    current_duration = 0.0
    if current:
        project_directory = Path(
            str(state.get("project", {}).get("project_directory") or "")
        )
        log_path = (
            project_directory
            / "logs"
            / f"{current['job_id']}.stderr.log"
        )
        log_progress = parse_cuda_progress(_read_text_tail(log_path))
        started_at = _parse_timestamp(current.get("started_at"))
        if started_at:
            elapsed_seconds = max(
                0.0,
                (current_time - started_at).total_seconds(),
            )
        current_duration = float(current.get("media_duration") or 0.0)

    terminal = {"accepted", "limited", "technical_failure"}
    historical_media_seconds = 0.0
    historical_wall_seconds = 0.0
    completed_job_count = 0
    for job in latest_by_path.values():
        if job.get("status") not in terminal:
            continue
        started_at = _parse_timestamp(job.get("started_at"))
        completed_at = _parse_timestamp(job.get("completed_at"))
        duration = float(job.get("media_duration") or 0.0)
        if started_at and completed_at and completed_at > started_at:
            historical_wall_seconds += (
                completed_at - started_at
            ).total_seconds()
            historical_media_seconds += duration
        completed_job_count += 1
    historical_speed = (
        historical_media_seconds / historical_wall_seconds
        if historical_wall_seconds > 0
        else None
    )

    current_progress = log_progress.get("progress")
    current_speed = None
    if (
        current_progress is not None
        and current_progress > 0
        and current_duration > 0
        and elapsed_seconds > 0
    ):
        current_speed = current_duration * current_progress / elapsed_seconds
    effective_speed = current_speed or historical_speed
    current_eta = None
    if current and effective_speed and effective_speed > 0:
        remaining_fraction = (
            1.0 - float(current_progress)
            if current_progress is not None
            else 1.0
        )
        current_eta = max(
            0.0,
            current_duration * remaining_fraction / effective_speed,
        )

    total_work = 0.0
    completed_work = 0.0
    for job in latest_by_path.values():
        duration = float(job.get("media_duration") or 0.0)
        weight = duration if duration > 0 else 1.0
        total_work += weight
        if job.get("status") in terminal:
            completed_work += weight
        elif current and job.get("job_id") == current.get("job_id"):
            completed_work += weight * float(current_progress or 0.0)
    overall_progress = (
        min(1.0, completed_work / total_work)
        if total_work > 0
        else 0.0
    )
    queue_eta = (
        max(0.0, total_work - completed_work) / effective_speed
        if effective_speed and effective_speed > 0
        else None
    )
    return {
        "overall_progress": overall_progress,
        "queue_eta_seconds": queue_eta,
        "historical_realtime_factor": historical_speed,
        "completed_job_count": completed_job_count,
        "total_job_count": len(latest_by_path),
        "current": (
            {
                "job_id": current.get("job_id"),
                "relative_path": current.get("relative_path"),
                "stage": current.get("stage"),
                "elapsed_seconds": elapsed_seconds,
                "media_duration_seconds": current_duration,
                "progress": current_progress,
                "realtime_factor": current_speed,
                "eta_seconds": current_eta,
                "log_progress": log_progress,
            }
            if current
            else None
        ),
    }


def _disk_usage(path_value: Any) -> dict[str, Any] | None:
    if not path_value:
        return None
    path = Path(str(path_value)).expanduser()
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {
        "path": str(path),
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "free_ratio": usage.free / usage.total if usage.total else 0.0,
    }


def storage_snapshot(project: dict[str, Any]) -> dict[str, Any]:
    return {
        key: _disk_usage(project.get(field))
        for key, field in (
            ("media", "media_root"),
            ("cache", "cache_root"),
            ("delivery", "output_root"),
        )
    }


def resolve_dropped_media(
    project_database: str | Path,
    files: list[dict[str, Any]],
    *,
    inspector: Any = inspect_media_specs,
) -> dict[str, Any]:
    """Match browser drop metadata to media already present under media_root."""
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list")
    if len(files) > MAX_DROP_FILES:
        raise ValueError(f"at most {MAX_DROP_FILES} dropped files are supported")
    with connect_project_readonly(project_database) as connection:
        project = load_project(connection)
        media_root = Path(project["media_root"]).resolve(strict=True)
        inventory_rows = {
            str(row["relative_path"]): dict(row)
            for row in connection.execute(
                """
                SELECT relative_path,file_size,duration,fps,width,height,codec,
                       decode_status,identity_status,preflight_json
                FROM media_files
                WHERE project_id=?
                """,
                (project["project_id"],),
            )
        }
    discovered: list[tuple[Path, str, int]] = []
    for path in discover_media(media_root):
        try:
            resolved = path.resolve(strict=True)
            relative = resolved.relative_to(media_root).as_posix()
            discovered.append((resolved, relative, resolved.stat().st_size))
        except (OSError, ValueError):
            continue
    by_name: dict[str, list[tuple[Path, str, int]]] = {}
    by_relative = {
        relative.casefold(): (path, relative, size)
        for path, relative, size in discovered
    }
    for item in discovered:
        by_name.setdefault(item[0].name.casefold(), []).append(item)

    results = []
    for index, raw in enumerate(files):
        if not isinstance(raw, dict):
            raise ValueError("each dropped file must be an object")
        client_id = str(raw.get("client_id") or index)
        raw_name = str(raw.get("name") or "")
        name = Path(raw_name).name
        if not name or name != raw_name:
            results.append(
                {
                    "client_id": client_id,
                    "name": raw_name,
                    "status": "invalid_name",
                }
            )
            continue
        try:
            size = int(raw.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        relative_hint = str(raw.get("relative_path") or "").replace("\\", "/")
        hint_parts = [
            part
            for part in relative_hint.split("/")
            if part not in {"", "."}
        ]
        exact = None
        if hint_parts and ".." not in hint_parts:
            exact = by_relative.get("/".join(hint_parts).casefold())
        candidates = [exact] if exact else list(by_name.get(name.casefold(), []))
        candidates = [item for item in candidates if item is not None]
        if size > 0:
            same_size = [item for item in candidates if item[2] == size]
            if same_size:
                candidates = same_size
        if not candidates:
            results.append(
                {
                    "client_id": client_id,
                    "name": name,
                    "status": "outside_media_root",
                }
            )
            continue
        if len(candidates) > 1:
            results.append(
                {
                    "client_id": client_id,
                    "name": name,
                    "status": "ambiguous",
                    "candidates": [item[1] for item in candidates[:5]],
                }
            )
            continue
        path, relative, actual_size = candidates[0]
        inventory = inventory_rows.get(relative)
        specification = None
        if inventory and int(inventory["file_size"] or 0) == actual_size:
            try:
                preflight = json.loads(inventory["preflight_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                preflight = {}
            specification = (
                preflight.get("specification")
                if isinstance(preflight, dict)
                else None
            )
            if not isinstance(specification, dict):
                specification = media_specification_from_probe(
                    (
                        preflight.get("ffprobe")
                        if isinstance(preflight, dict)
                        and isinstance(preflight.get("ffprobe"), dict)
                        else {}
                    ),
                    fallback=inventory,
                )
        spec_error = None
        if not isinstance(specification, dict):
            try:
                specification = inspector(path)
            except (OSError, RuntimeError, ValueError) as exc:
                specification = None
                spec_error = str(exc)
        results.append(
            {
                "client_id": client_id,
                "name": name,
                "status": "matched",
                "relative_path": relative,
                "file_size": actual_size,
                "inventory_status": (
                    inventory.get("decode_status") if inventory else "not_scanned"
                ),
                "identity_status": (
                    inventory.get("identity_status") if inventory else "unknown"
                ),
                "specification": specification,
                "specification_error": spec_error,
            }
        )
    return {
        "media_root": str(media_root),
        "results": results,
        "matched_count": sum(
            item["status"] == "matched"
            for item in results
        ),
    }


def _background(
    runtime: RuntimeState,
    name: str,
    function: Any,
    *args: Any,
    **kwargs: Any,
) -> bool:
    if not runtime.start(name):
        return False

    def execute() -> None:
        try:
            runtime.finish(name, function(*args, **kwargs))
        except Exception as exc:
            runtime.fail(name, exc)

    threading.Thread(target=execute, daemon=True).start()
    return True


def make_handler(
    project_database: Path,
    token: str,
    runtime: RuntimeState,
) -> type[BaseHTTPRequestHandler]:
    web_root = Path(__file__).resolve().parents[1] / "workbench"
    state_lock = threading.Lock()
    last_good_state: dict[str, Any] | None = None
    cached_response: dict[str, Any] | None = None
    cached_response_at = 0.0

    def current_state() -> dict[str, Any]:
        nonlocal last_good_state, cached_response, cached_response_at
        with state_lock:
            now = time.monotonic()
            if (
                cached_response is not None
                and now - cached_response_at < 0.75
            ):
                return copy.deepcopy(cached_response)
            try:
                base_state = project_state(project_database)
                last_good_state = copy.deepcopy(base_state)
                stale = False
                error = None
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                if last_good_state is None:
                    raise
                base_state = copy.deepcopy(last_good_state)
                stale = True
                error = str(exc)
            base_state["state_stale"] = stale
            base_state["state_error"] = error
            base_state["runtime"] = runtime.snapshot()
            base_state["gpu"] = gpu_snapshot()
            base_state["processing_telemetry"] = processing_snapshot(base_state)
            base_state["storage"] = storage_snapshot(base_state["project"])
            cached_response = copy.deepcopy(base_state)
            cached_response_at = now
            return base_state

    class WorkbenchHandler(BaseHTTPRequestHandler):
        server_version = "NativeVideoWorkbench/1"

        def _host_allowed(self) -> bool:
            host = self.headers.get("Host", "").split(":", 1)[0].lower()
            return host in ALLOWED_HOSTS

        def _origin_allowed(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            parsed = urlparse(origin)
            return parsed.hostname in {"127.0.0.1", "localhost", "::1"}

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_REQUEST_BYTES:
                raise ValueError("invalid request size")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("request body must be an object")
            return payload

        def _authorized(self) -> bool:
            return (
                self._host_allowed()
                and self._origin_allowed()
                and secrets.compare_digest(
                    self.headers.get("X-Workbench-Token", ""),
                    token,
                )
            )

        def do_GET(self) -> None:
            if not self._host_allowed():
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            path = urlparse(self.path).path
            if path == "/api/state":
                try:
                    self._json(HTTPStatus.OK, current_state())
                except (
                    OSError,
                    RuntimeError,
                    ValueError,
                    sqlite3.Error,
                ) as exc:
                    self._json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": f"project state unavailable: {exc}"},
                    )
                return
            if path == "/":
                source = web_root / "index.html"
                body = source.read_text(encoding="utf-8").replace(
                    "__WORKBENCH_TOKEN__",
                    token,
                ).encode("utf-8")
                content_type = "text/html; charset=utf-8"
            elif path == "/app.css":
                body = (web_root / "app.css").read_bytes()
                content_type = "text/css; charset=utf-8"
            elif path == "/app.js":
                body = (web_root / "app.js").read_bytes()
                content_type = "text/javascript; charset=utf-8"
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if not self._authorized():
                self._json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "request not authorized"},
                )
                return
            try:
                payload = self._read_json()
                path = urlparse(self.path).path
                if path == "/api/preflight":
                    selected = payload.get("selected_relative_paths")
                    if selected is not None and (
                        not isinstance(selected, list)
                        or any(not isinstance(value, str) for value in selected)
                    ):
                        raise ValueError(
                            "selected_relative_paths must be a list of strings"
                        )
                    started = _background(
                        runtime,
                        "preflight",
                        preflight_project,
                        project_database,
                        full_decode=bool(payload.get("full_decode", False)),
                        max_videos=payload.get("max_videos"),
                        selected_relative_paths=selected,
                        progress_callback=lambda progress: runtime.update(
                            "preflight",
                            progress,
                        ),
                    )
                    result = {"started": started}
                elif path == "/api/media/resolve":
                    result = resolve_dropped_media(
                        project_database,
                        payload.get("files"),
                    )
                elif path == "/api/jobs/enqueue":
                    selected = payload.get("relative_paths")
                    if selected is not None and (
                        not isinstance(selected, list)
                        or any(not isinstance(value, str) for value in selected)
                    ):
                        raise ValueError(
                            "relative_paths must be a list of strings"
                        )
                    result = {
                        "job_ids": enqueue_processing_jobs(
                            project_database,
                            relative_paths=selected,
                            max_attempts=int(payload.get("max_attempts", 2)),
                            resume_mode=str(
                                payload.get("resume_mode", "missing_only")
                            ),
                        )
                    }
                elif path == "/api/queue/start":
                    set_queue_state(project_database, "running")
                    result = {
                        "started": _background(
                            runtime,
                            "queue",
                            run_queue,
                            project_database,
                        )
                    }
                elif path == "/api/control":
                    state = str(payload["state"])
                    set_queue_state(project_database, state)
                    result = {"queue_state": state}
                elif path == "/api/jobs/retry":
                    retry_job(
                        project_database,
                        str(payload["job_id"]),
                        resume_mode=str(
                            payload.get("resume_mode", "missing_only")
                        ),
                    )
                    result = {"status": "pending"}
                elif path == "/api/reviews":
                    result = {
                        "review_id": add_human_review(
                            project_database,
                            target_type=str(payload["target_type"]),
                            target_id=str(payload["target_id"]),
                            decision=str(payload["decision"]),
                            previous=payload.get("previous"),
                            new_value=payload.get("new_value"),
                            reason=str(payload["reason"]),
                            reviewer=str(payload["reviewer"]),
                        )
                    }
                elif path == "/api/acceptance":
                    result = evaluate_semantic_database(project_database)
                elif path == "/api/delivery":
                    started = _background(
                        runtime,
                        "delivery",
                        export_mac_delivery,
                        project_database,
                    )
                    result = {"started": started}
                else:
                    self._json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "unknown endpoint"},
                    )
                    return
                self._json(HTTPStatus.OK, result)
            except (
                KeyError,
                OSError,
                RuntimeError,
                ValueError,
                json.JSONDecodeError,
            ) as exc:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc)},
                )

        def log_message(self, format: str, *args: Any) -> None:
            return

    return WorkbenchHandler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-db", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("workbench may listen only on the local loopback interface")
    project_database = Path(args.project_db).expanduser().resolve(strict=True)
    token = secrets.token_urlsafe(32)
    runtime = RuntimeState()
    handler = make_handler(project_database, token, runtime)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    url = f"http://{args.host}:{server.server_port}/"
    print(url, flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
