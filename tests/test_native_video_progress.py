from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from scripts.native_video_desktop_bridge import (
    AnalysisProgressTracker,
    AnalysisTelemetrySampler,
    BridgeError,
    DesktopBridgeService,
    MAX_CHILD_ERROR_SUMMARY_CHARS,
    _safe_child_error_summary,
    _system_snapshot,
)
from scripts.native_video_progress import (
    PROGRESS_ENV,
    PROGRESS_FIELDS,
    PROGRESS_MARKER_PREFIX,
    emit_progress_marker,
    parse_progress_marker,
)


def _marker(**overrides):
    payload = {
        "schema": 1,
        "stage": "semantic_analysis",
        "role": "generator",
        "completed": 1,
        "total": 4,
        "wall_time_ms": 2500,
        "current_file": "clip.mp4",
        "chunk_index": 0,
    }
    payload.update(overrides)
    return PROGRESS_MARKER_PREFIX + json.dumps(payload, separators=(",", ":"))


def test_progress_marker_is_env_gated_and_emits_only_a_basename():
    stream = io.StringIO()
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop(PROGRESS_ENV, None)
        assert not emit_progress_marker(
            stage="editing_index",
            role="editing",
            completed=1,
            total=2,
            wall_time_ms=100,
            current_file=r"D:\private\camera\clip.mp4",
            chunk_index=None,
            stream=stream,
        )
    assert stream.getvalue() == ""

    with patch.dict(os.environ, {PROGRESS_ENV: "1"}):
        assert emit_progress_marker(
            stage="editing_index",
            role="editing",
            completed=1,
            total=2,
            wall_time_ms=100,
            current_file=r"D:\private\camera\clip.mp4",
            chunk_index=None,
            stream=stream,
        )
    parsed = parse_progress_marker(stream.getvalue().strip())
    assert parsed is not None
    assert set(parsed) == PROGRESS_FIELDS
    assert parsed["current_file"] == "clip.mp4"
    assert "private" not in stream.getvalue()


def test_progress_marker_rejects_schema_smuggling_and_invalid_values():
    assert parse_progress_marker("ordinary child output") is None
    assert parse_progress_marker(_marker(completed=True)) is None
    assert parse_progress_marker(_marker(total=0)) is None
    assert parse_progress_marker(_marker(wall_time_ms=float("nan"))) is None
    assert parse_progress_marker(_marker(current_file="../clip.mp4")) is None
    assert parse_progress_marker(_marker(current_file="clip\nsecret.mp4")) is None
    assert parse_progress_marker(_marker(stage="editing_index", role="generator")) is None
    assert parse_progress_marker(_marker(extra="not allowed")) is None
    duplicate = _marker()[:-1] + ',"total":99}'
    assert parse_progress_marker(duplicate) is None
    assert parse_progress_marker(PROGRESS_MARKER_PREFIX + "{" + "x" * 3000) is None


def test_progress_tracker_calculates_deterministic_speed_and_eta():
    tracker = AnalysisProgressTracker("op-1", clock=lambda: 100.0)
    first = tracker.update(
        parse_progress_marker(_marker(completed=1, wall_time_ms=2000)),
        now=103.0,
    )
    second = tracker.update(
        parse_progress_marker(_marker(completed=2, wall_time_ms=4000)),
        now=108.0,
    )
    replay = tracker.update(
        parse_progress_marker(_marker(completed=2, wall_time_ms=600_000)),
        now=109.0,
    )
    assert first["elapsed_seconds"] == 3.0
    assert first["last_unit_seconds"] == 2.0
    assert first["units_per_minute"] == 30.0
    assert first["eta_seconds"] == 6.0
    assert second["average_unit_seconds"] == 3.0
    assert second["units_per_minute"] == 20.0
    assert second["eta_seconds"] == 6.0
    assert replay["average_unit_seconds"] == 3.0


class _FakePsutil:
    def __init__(self, read_bytes: int, write_bytes: int) -> None:
        self.read_bytes = read_bytes
        self.write_bytes = write_bytes

    @staticmethod
    def cpu_percent(interval=None):
        assert interval is None
        return 25.0

    @staticmethod
    def virtual_memory():
        return SimpleNamespace(percent=50.0, used=4 * 1024**3, total=8 * 1024**3)

    def disk_io_counters(self):
        return SimpleNamespace(
            read_bytes=self.read_bytes,
            write_bytes=self.write_bytes,
        )


def test_system_snapshot_rates_and_exception_fallback_are_bounded():
    first, state = _system_snapshot(
        None,
        now=10.0,
        psutil_module=_FakePsutil(10 * 1024**2, 20 * 1024**2),
    )
    second, _ = _system_snapshot(
        state,
        now=12.0,
        psutil_module=_FakePsutil(14 * 1024**2, 26 * 1024**2),
    )
    assert first["available"] is True
    assert first["disk_read_mb_s"] is None
    assert second["disk_read_mb_s"] == 2.0
    assert second["disk_write_mb_s"] == 3.0

    failed, retained = _system_snapshot(
        state,
        now=12.0,
        psutil_module=SimpleNamespace(cpu_percent=lambda interval=None: 0 / 0),
    )
    assert failed["available"] is False
    assert retained == state


def test_sampler_emits_fixed_nested_hardware_and_stops_without_orphan():
    tracker = AnalysisProgressTracker("op-sampler")
    tracker.begin_stage("semantic_analysis")
    events = []

    def snapshot():
        return {
            "gpu": {
                "available": True,
                "name": "Test GPU",
                "utilization_percent": 50,
                "memory_used_mb": 1000,
                "memory_total_mb": 2000,
                "temperature_c": 60,
                "power_watts": 100,
                "power_limit_watts": 200,
            },
            "system": {
                "available": True,
                "cpu_percent": 25,
                "memory_percent": 50,
                "memory_used_mb": 4000,
                "memory_total_mb": 8000,
                "disk_read_mb_s": 1,
                "disk_write_mb_s": 2,
            },
        }

    sampler = AnalysisTelemetrySampler(
        "op-sampler",
        tracker,
        events.append,
        interval_seconds=0.01,
        snapshot_fn=snapshot,
    )
    sampler.start()
    deadline = time.monotonic() + 1
    while not events and time.monotonic() < deadline:
        time.sleep(0.005)
    assert events
    assert events[0]["state"] == "running"
    assert events[0]["gpu"]["name"] == "Test GPU"
    assert sampler.stop(timeout=1)
    assert not sampler.is_alive()


def test_bridge_child_accepts_only_structured_marker_and_never_raw_output():
    service = object.__new__(DesktopBridgeService)
    service.config = SimpleNamespace(project_root=Path.cwd())
    service._analysis_cancel = threading.Event()
    service._state_lock = threading.RLock()
    service._analysis_tracker = AnalysisProgressTracker("op-child")
    service._active_child = None
    events = []
    service._event_sink = events.append
    line = _marker(current_file="clip.mp4")
    command = [
        sys.executable,
        "-c",
        "import sys; print('PRIVATE PROMPT D:/secret'); "
        f"print({line!r}, file=sys.stderr, flush=True)",
    ]
    service._run_child(
        command,
        operation_id="op-child",
        stage="semantic_analysis",
        message="semantic",
        completed=0,
        total=3,
    )
    progress_events = [event for event in events if event["event"] == "analysis.progress"]
    assert len(progress_events) == 2
    assert progress_events[0]["data"]["progress"] is None
    data = progress_events[-1]["data"]
    assert data["completed"] == 1
    assert data["current_file"] == "clip.mp4"
    assert data["average_unit_seconds"] == 2.5
    assert "PRIVATE" not in json.dumps(events, ensure_ascii=False)


def test_bridge_child_forwards_configured_offline_model_cache_root():
    with tempfile.TemporaryDirectory() as temp:
        model_cache = Path(temp) / "approved-cache"
        model_cache.mkdir()
        service = object.__new__(DesktopBridgeService)
        service.config = SimpleNamespace(
            project_root=Path.cwd(),
            model_cache_root=model_cache,
        )
        service._analysis_cancel = threading.Event()
        service._state_lock = threading.RLock()
        service._analysis_tracker = AnalysisProgressTracker("op-cache")
        service._active_child = None
        service._event_sink = lambda _event: None
        expected_home = json.dumps(str(model_cache))
        expected_hub = json.dumps(str(model_cache / "hub"))
        command = [
            sys.executable,
            "-c",
            (
                "import os; "
                f"assert os.environ['HF_HOME'] == {expected_home!s}; "
                f"assert os.environ['HF_HUB_CACHE'] == {expected_hub!s}"
            ),
        ]
        service._run_child(
            command,
            operation_id="op-cache",
            stage="semantic_analysis",
            message="semantic",
            completed=0,
            total=3,
        )


def test_child_failure_exposes_only_bounded_sanitized_error_summary():
    service = object.__new__(DesktopBridgeService)
    service.config = SimpleNamespace(project_root=Path.cwd())
    service._analysis_cancel = threading.Event()
    service._state_lock = threading.RLock()
    service._analysis_tracker = AnalysisProgressTracker("op-failed")
    service._active_child = None
    service._event_sink = lambda event: None
    private_path = r"D:\private-account\secret-project\broken.mp4"
    command = [
        sys.executable,
        "-c",
        f"import sys; print({('Error: ' + private_path + ': Invalid data ' + 'x' * 600)!r}); sys.exit(7)",
    ]

    try:
        service._run_child(
            command,
            operation_id="op-failed",
            stage="semantic_analysis",
            message="semantic",
            completed=0,
            total=3,
        )
    except BridgeError as error:
        assert error.code == "analysis_stage_failed"
        summary = error.details["error_summary"]
        assert "broken.mp4" in summary
        assert "Invalid data" in summary
        assert "private-account" not in summary
        assert "secret-project" not in summary
        assert len(summary) <= MAX_CHILD_ERROR_SUMMARY_CHARS
        assert summary.endswith("…")
        assert summary in error.message
    else:
        raise AssertionError("non-zero child exit must raise BridgeError")


def test_child_error_summary_ignores_progress_and_unrelated_raw_output():
    assert _safe_child_error_summary([_marker(), "PRIVATE PROMPT D:/secret"]) is None
