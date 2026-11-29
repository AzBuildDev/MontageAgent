from __future__ import annotations

import ast
import io
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from scripts import native_video_progress as progress
from scripts import native_video_desktop_bridge as bridge


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts" / "native_video_desktop_bridge.py"
CSHARP = ROOT / "launcher" / "NativeVideoSemanticApp.cs"
PROGRESS_PRODUCERS = (
    ROOT / "scripts" / "native_video_cuda_backend.py",
    ROOT / "scripts" / "native_video_pipeline.py",
    ROOT / "scripts" / "build_native_video_editing_index.py",
    ROOT / "scripts" / "build_native_video_retrieval_production.py",
)


def _valid_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": 1,
        "stage": "semantic_analysis",
        "role": "generator",
        "completed": 1,
        "total": 4,
        "wall_time_ms": 12_500,
        "current_file": "clip-001.mp4",
        "chunk_index": 0,
    }
    payload.update(overrides)
    return payload


def _marker(payload: dict[str, object]) -> str:
    return progress.PROGRESS_MARKER_PREFIX + json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=True,
    )


class ProgressMarkerContractTests(unittest.TestCase):
    def test_schema_one_marker_round_trips_with_exact_fields(self) -> None:
        payload = _valid_payload(current_file="snowfield-雪原.mp4", chunk_index=None)
        parsed = progress.parse_progress_marker(_marker(payload))
        self.assertEqual(parsed, payload)
        self.assertEqual(set(parsed or ()), progress.PROGRESS_FIELDS)

    def test_unrelated_lines_and_malformed_markers_are_ignored(self) -> None:
        payload = _valid_payload()
        raw = json.dumps(payload, separators=(",", ":"))
        cases = (
            "ordinary worker output",
            "[native-video-cuda] generator 1/4 complete",
            progress.PROGRESS_MARKER_PREFIX,
            progress.PROGRESS_MARKER_PREFIX + "[]",
            progress.PROGRESS_MARKER_PREFIX + raw + raw,
            progress.PROGRESS_MARKER_PREFIX + "{" + "x" * 65_536,
        )
        for line in cases:
            with self.subTest(line=line[:80]):
                self.assertIsNone(progress.parse_progress_marker(line))

    def test_parser_rejects_schema_extensions_missing_fields_and_duplicate_keys(self) -> None:
        extra = _valid_payload(unexpected="extension")
        missing = _valid_payload()
        del missing["role"]
        duplicate = (
            progress.PROGRESS_MARKER_PREFIX
            + '{"schema":1,"schema":1,"stage":"semantic_analysis",'
            + '"role":"generator","completed":1,"total":4,'
            + '"wall_time_ms":1,"current_file":"clip.mp4","chunk_index":0}'
        )
        for line in (_marker(extra), _marker(missing), duplicate):
            with self.subTest(line=line[:100]):
                self.assertIsNone(progress.parse_progress_marker(line))

    def test_parser_rejects_wrong_types_non_finite_values_and_out_of_range_numbers(self) -> None:
        invalid_payloads = (
            _valid_payload(schema=True),
            _valid_payload(schema="1"),
            _valid_payload(schema=2),
            _valid_payload(role="retrieval"),
            _valid_payload(stage="retrieval_index", role="generator"),
            _valid_payload(completed=True),
            _valid_payload(current_file=123),
            _valid_payload(completed=-1),
            _valid_payload(completed=5),
            _valid_payload(total=0),
            _valid_payload(total=progress.MAX_PROGRESS_UNITS + 1),
            _valid_payload(wall_time_ms=-1),
            _valid_payload(wall_time_ms=1.5),
            _valid_payload(wall_time_ms=math.nan),
            _valid_payload(wall_time_ms=math.inf),
            _valid_payload(chunk_index=True),
            _valid_payload(chunk_index=-1),
            _valid_payload(chunk_index=progress.MAX_PROGRESS_UNITS + 1),
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                self.assertIsNone(progress.parse_progress_marker(_marker(payload)))

    def test_parser_bounds_text_and_removes_directory_components(self) -> None:
        unsafe_values = (
            "",
            ".",
            "..",
            "x" * (progress.MAX_CURRENT_FILE_CHARS + 1),
            "clip.mp4\nforged-marker",
            "clip.mp4\x7fhidden",
        )
        for value in unsafe_values:
            with self.subTest(value=repr(value)):
                self.assertIsNone(
                    progress.parse_progress_marker(
                        _marker(_valid_payload(current_file=value))
                    )
                )

        for private_path in (
            r"C:\Users\private-account\secret-project\clip.mp4",
            "/Users/private-account/secret-project/clip.mp4",
        ):
            with self.subTest(private_path=private_path):
                self.assertIsNone(
                    progress.parse_progress_marker(
                        _marker(_valid_payload(current_file=private_path))
                    )
                )

    def test_emitter_is_explicitly_gated_and_never_leaks_absolute_paths(self) -> None:
        for value in (None, "", "true", "01", " 1", "1 "):
            stream = io.StringIO()
            environment = {} if value is None else {progress.PROGRESS_ENV: value}
            with self.subTest(environment=value), mock.patch.dict(
                os.environ, environment, clear=True
            ):
                emitted = progress.emit_progress_marker(
                    stage="semantic_analysis",
                    role="generator",
                    completed=1,
                    total=4,
                    wall_time_ms=12_500,
                    current_file=r"C:\Users\private-account\secret-project\clip.mp4",
                    chunk_index=0,
                    stream=stream,
                )
                self.assertFalse(emitted)
                self.assertEqual(stream.getvalue(), "")

        stream = io.StringIO()
        with mock.patch.dict(os.environ, {progress.PROGRESS_ENV: "1"}, clear=True):
            self.assertTrue(
                progress.emit_progress_marker(
                    stage="semantic_analysis",
                    role="generator",
                    completed=1,
                    total=4,
                    wall_time_ms=12_500,
                    current_file=r"C:\Users\private-account\secret-project\clip.mp4",
                    chunk_index=0,
                    stream=stream,
                )
            )
        rendered = stream.getvalue()
        self.assertEqual(len(rendered.splitlines()), 1)
        self.assertNotIn("private-account", rendered)
        self.assertNotIn("secret-project", rendered)
        parsed = progress.parse_progress_marker(rendered.rstrip("\n"))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["current_file"], "clip.mp4")

    def test_emitter_fails_closed_for_invalid_input_and_broken_streams(self) -> None:
        class BrokenStream:
            def write(self, _value: str) -> int:
                raise OSError("closed")

            def flush(self) -> None:
                raise AssertionError("flush must not follow a failed write")

        with mock.patch.dict(os.environ, {progress.PROGRESS_ENV: "1"}, clear=True):
            self.assertFalse(
                progress.emit_progress_marker(
                    stage="semantic_analysis",
                    role="generator",
                    completed=2,
                    total=1,
                    wall_time_ms=1,
                    current_file="clip.mp4",
                    chunk_index=0,
                    stream=io.StringIO(),
                )
            )
            self.assertFalse(
                progress.emit_progress_marker(
                    stage="semantic_analysis",
                    role="generator",
                    completed=1,
                    total=1,
                    wall_time_ms=1,
                    current_file="clip.mp4",
                    chunk_index=0,
                    stream=BrokenStream(),
                )
            )

    def test_all_literal_producer_roles_and_stages_match_the_frozen_schema(self) -> None:
        seen_files: set[str] = set()
        for path in PROGRESS_PRODUCERS:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            calls = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "emit_progress_marker"
                )
            ]
            self.assertTrue(calls, f"{path.name} does not emit progress markers")
            seen_files.add(path.name)
            for call in calls:
                keywords = {item.arg: item.value for item in call.keywords if item.arg}
                for key, allowed in (
                    ("stage", progress.ALLOWED_PROGRESS_STAGES),
                    ("role", progress.ALLOWED_PROGRESS_ROLES),
                ):
                    value = keywords.get(key)
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        self.assertIn(
                            value.value,
                            allowed,
                            f"{path.name} emits unsupported {key}={value.value!r}",
                        )
        self.assertEqual(seen_files, {path.name for path in PROGRESS_PRODUCERS})


class RuntimeTelemetryComputationTests(unittest.TestCase):
    def test_progress_tracker_computes_rate_average_and_eta_per_stage_role(self) -> None:
        tracker = bridge.AnalysisProgressTracker("operation-1", clock=lambda: 100.0)
        first = tracker.update(_valid_payload(wall_time_ms=12_000), now=112.0)
        self.assertEqual(first["operation_id"], "operation-1")
        self.assertEqual(first["progress"], 0.25)
        self.assertEqual(first["elapsed_seconds"], 12.0)
        self.assertEqual(first["last_unit_seconds"], 12.0)
        self.assertEqual(first["average_unit_seconds"], 12.0)
        self.assertEqual(first["units_per_minute"], 5.0)
        self.assertEqual(first["eta_seconds"], 36.0)

        second = tracker.update(
            _valid_payload(completed=2, wall_time_ms=18_000), now=130.0
        )
        self.assertEqual(second["progress"], 0.5)
        self.assertEqual(second["average_unit_seconds"], 15.0)
        self.assertEqual(second["units_per_minute"], 4.0)
        self.assertEqual(second["eta_seconds"], 30.0)

        # Replayed markers must not skew the moving average or ETA.
        replay = tracker.update(
            _valid_payload(completed=2, wall_time_ms=600_000), now=131.0
        )
        self.assertEqual(replay["average_unit_seconds"], 15.0)
        self.assertEqual(replay["units_per_minute"], 4.0)
        self.assertEqual(replay["eta_seconds"], 30.0)

        reviewer = tracker.update(
            _valid_payload(
                role="blind_reviewer", completed=1, total=4, wall_time_ms=6_000
            ),
            now=136.0,
        )
        self.assertEqual(reviewer["average_unit_seconds"], 6.0)
        self.assertEqual(reviewer["units_per_minute"], 10.0)
        self.assertEqual(reviewer["eta_seconds"], 18.0)

        initialized = tracker.set_video_total(3)
        self.assertEqual(
            (initialized["video_completed"], initialized["video_total"], initialized["video_remaining"]),
            (0, 3, 3),
        )
        video = tracker.update(
            _valid_payload(role="video", completed=1, total=3, wall_time_ms=0, current_file="clip-001.mp4", chunk_index=None),
            now=137.0,
        )
        self.assertEqual(
            (video["video_completed"], video["video_total"], video["video_remaining"]),
            (1, 3, 2),
        )

    def test_progress_tracker_resets_visible_stage_and_bounds_elapsed_time(self) -> None:
        tracker = bridge.AnalysisProgressTracker("operation-2", clock=lambda: 50.0)
        tracker.update(_valid_payload(completed=4, total=4), now=55.0)
        stage = tracker.begin_stage("editing_index", now=40.0)
        self.assertEqual(stage["stage"], "editing_index")
        self.assertIsNone(stage["role"])
        self.assertIsNone(stage["progress"])
        self.assertIsNone(stage["eta_seconds"])
        self.assertEqual(stage["elapsed_seconds"], 0.0)
        self.assertEqual(tracker.snapshot(now=65.0)["elapsed_seconds"], 15.0)

    def test_hardware_normalizers_reject_non_finite_and_out_of_range_values(self) -> None:
        valid_gpu = bridge._normalize_gpu_snapshot(
            {
                "available": True,
                "name": "NVIDIA RTX",
                "utilization_percent": 52,
                "memory_used_mb": 12_345,
                "memory_total_mb": 16_384,
                "temperature_c": 67,
                "power_watts": 280.5,
                "power_limit_watts": 450,
            }
        )
        self.assertTrue(valid_gpu["available"])
        self.assertEqual(valid_gpu["utilization_percent"], 52.0)
        self.assertEqual(valid_gpu["power_watts"], 280.5)

        for value in (True, -1, 101, math.nan, math.inf, "not-a-number"):
            with self.subTest(value=value):
                invalid = bridge._normalize_gpu_snapshot(
                    {
                        **valid_gpu,
                        "available": True,
                        "utilization_percent": value,
                    }
                )
                self.assertFalse(invalid["available"])
                self.assertTrue(
                    all(
                        item is None
                        for key, item in invalid.items()
                        if key != "available"
                    )
                )

        system = bridge._normalize_system_snapshot(
            {
                "available": True,
                "cpu_percent": 35,
                "memory_percent": 45,
                "memory_used_mb": 32_000,
                "memory_total_mb": 64_000,
                "disk_read_mb_s": math.nan,
                "disk_write_mb_s": -1,
            }
        )
        self.assertTrue(system["available"])
        self.assertIsNone(system["disk_read_mb_s"])
        self.assertIsNone(system["disk_write_mb_s"])

    def test_gpu_sampling_failures_and_malformed_output_degrade_to_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "nvidia-smi.exe"
            executable.touch()
            with mock.patch.object(bridge, "NVIDIA_SMI_PATH", executable):
                for failure in (
                    OSError("missing"),
                    subprocess.TimeoutExpired("nvidia-smi", 3),
                ):
                    with self.subTest(failure=type(failure).__name__), mock.patch.object(
                        bridge.subprocess, "run", side_effect=failure
                    ):
                        self.assertEqual(
                            bridge._gpu_snapshot(), bridge._unavailable_gpu_snapshot()
                        )

                malformed = SimpleNamespace(returncode=0, stdout="RTX, NaN, 1, 2, 3, 4, 5\n")
                with mock.patch.object(bridge.subprocess, "run", return_value=malformed):
                    self.assertEqual(
                        bridge._gpu_snapshot(), bridge._unavailable_gpu_snapshot()
                    )

    def test_system_sampler_computes_disk_rates_and_fails_closed(self) -> None:
        class FakePsutil:
            def __init__(self, read_bytes: int, write_bytes: int) -> None:
                self.read_bytes = read_bytes
                self.write_bytes = write_bytes

            @staticmethod
            def cpu_percent(interval=None):
                self = interval
                del self
                return 42.5

            @staticmethod
            def virtual_memory():
                return SimpleNamespace(
                    percent=50.0,
                    used=32 * 1024 * 1024,
                    total=64 * 1024 * 1024,
                )

            def disk_io_counters(self):
                return SimpleNamespace(
                    read_bytes=self.read_bytes,
                    write_bytes=self.write_bytes,
                )

        first, state = bridge._system_snapshot(
            None,
            now=10.0,
            psutil_module=FakePsutil(100 * 1024 * 1024, 200 * 1024 * 1024),
        )
        self.assertTrue(first["available"])
        self.assertIsNone(first["disk_read_mb_s"])
        second, next_state = bridge._system_snapshot(
            state,
            now=12.0,
            psutil_module=FakePsutil(104 * 1024 * 1024, 206 * 1024 * 1024),
        )
        self.assertTrue(second["available"])
        self.assertEqual(second["disk_read_mb_s"], 2.0)
        self.assertEqual(second["disk_write_mb_s"], 3.0)
        self.assertNotEqual(state, next_state)

        class BrokenPsutil:
            @staticmethod
            def cpu_percent(interval=None):
                raise RuntimeError("counter unavailable")

        unavailable, preserved = bridge._system_snapshot(
            state, now=13.0, psutil_module=BrokenPsutil()
        )
        self.assertEqual(unavailable, bridge._unavailable_system_snapshot())
        self.assertEqual(preserved, state)

    def test_sampler_degrades_provider_failures_and_stops_its_thread(self) -> None:
        tracker = bridge.AnalysisProgressTracker("operation-3")
        tracker.update(_valid_payload())
        samples: list[dict[str, object]] = []
        sampled = threading.Event()

        def provider() -> dict[str, object]:
            sampled.set()
            return {
                "gpu": {
                    "available": True,
                    "name": "RTX",
                    "utilization_percent": 50,
                    "memory_used_mb": 8_000,
                    "memory_total_mb": 16_000,
                    "temperature_c": 60,
                    "power_watts": 200,
                    "power_limit_watts": 450,
                },
                "system": {
                    "available": True,
                    "cpu_percent": 30,
                    "memory_percent": 40,
                    "memory_used_mb": 20_000,
                    "memory_total_mb": 50_000,
                    "disk_read_mb_s": 12,
                    "disk_write_mb_s": 3,
                },
            }

        sampler = bridge.AnalysisTelemetrySampler(
            "operation-3",
            tracker,
            samples.append,
            interval_seconds=0.01,
            snapshot_fn=provider,
        )
        sampler.start()
        self.assertTrue(sampled.wait(0.5), "telemetry thread did not sample")
        self.assertTrue(sampler.stop(timeout=1.0))
        self.assertFalse(sampler.is_alive())
        count_after_stop = len(samples)
        time.sleep(0.04)
        self.assertEqual(len(samples), count_after_stop)
        self.assertGreaterEqual(count_after_stop, 1)
        latest = sampler.latest_snapshot()
        self.assertIsNotNone(latest)
        self.assertEqual(latest["gpu"]["utilization_percent"], 50.0)
        self.assertEqual(latest["system"]["disk_read_mb_s"], 12.0)

        broken = bridge.AnalysisTelemetrySampler(
            "operation-4",
            bridge.AnalysisProgressTracker("operation-4"),
            lambda _payload: (_ for _ in ()).throw(RuntimeError("sink failed")),
            snapshot_fn=lambda: (_ for _ in ()).throw(RuntimeError("probe failed")),
        )
        degraded = broken.sample_once()
        self.assertFalse(degraded["gpu"]["available"])
        self.assertFalse(degraded["system"]["available"])
        self.assertTrue(broken.stop())


class DesktopBridgeTelemetryIntegrationTests(unittest.TestCase):
    @staticmethod
    def _bare_service() -> bridge.DesktopBridgeService:
        service = bridge.DesktopBridgeService.__new__(bridge.DesktopBridgeService)
        service._state_lock = threading.RLock()
        service._analysis_cancel = threading.Event()
        service._analysis_tracker = None
        service._telemetry_sampler = None
        service._latest_telemetry = None
        service._active_child = None
        service._closed = False
        service.config = SimpleNamespace(project_root=ROOT)
        return service

    def test_service_wraps_sampler_payload_as_analysis_telemetry_event(self) -> None:
        service = self._bare_service()
        events: list[dict[str, object]] = []
        service._event_sink = events.append
        service._telemetry_sampler = SimpleNamespace(operation_id="operation-5")
        payload = {
            "operation_id": "operation-5",
            "stage": "semantic_analysis",
            "role": "generator",
            "completed": 1,
            "total": 4,
            "progress": 0.25,
            "current_file": "clip.mp4",
            "chunk_index": 0,
            "elapsed_seconds": 12.0,
            "last_unit_seconds": 12.0,
            "average_unit_seconds": 12.0,
            "units_per_minute": 5.0,
            "eta_seconds": 36.0,
            "gpu": bridge._unavailable_gpu_snapshot(),
            "system": bridge._unavailable_system_snapshot(),
        }
        service._emit_telemetry_payload(payload)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["protocol"], bridge.PROTOCOL)
        self.assertEqual(events[0]["type"], "event")
        self.assertEqual(events[0]["event"], "analysis.telemetry")
        self.assertEqual(events[0]["data"], payload)
        self.assertEqual(service._latest_telemetry, payload)

        service._emit_telemetry_payload({**payload, "operation_id": "stale-operation"})
        self.assertEqual(len(events), 1, "stale telemetry must not cross operations")

    def test_service_stop_joins_and_detaches_the_matching_sampler(self) -> None:
        service = self._bare_service()

        class FakeSampler:
            operation_id = "operation-6"

            def __init__(self) -> None:
                self.timeouts: list[float] = []

            def stop(self, timeout: float = 0.0) -> bool:
                self.timeouts.append(timeout)
                return True

            @staticmethod
            def latest_snapshot() -> dict[str, object]:
                return {"operation_id": "operation-6", "elapsed_seconds": 7.0}

        sampler = FakeSampler()
        service._telemetry_sampler = sampler
        self.assertTrue(service._stop_analysis_telemetry("operation-6"))
        self.assertEqual(sampler.timeouts, [3.0])
        self.assertIsNone(service._telemetry_sampler)
        self.assertEqual(service._latest_telemetry["elapsed_seconds"], 7.0)

    def test_child_reader_accepts_only_valid_same_stage_markers(self) -> None:
        service = self._bare_service()
        service._analysis_tracker = bridge.AnalysisProgressTracker(
            "operation-7", clock=lambda: 100.0
        )
        events: list[tuple[str, dict[str, object]]] = []
        service._emit_analysis = lambda event, **data: events.append((event, data))

        valid = _marker(_valid_payload(current_file="clip.mp4"))
        video_complete = _marker(_valid_payload(role="video", completed=1, total=4, current_file="clip.mp4", chunk_index=None))
        private_path_marker = _marker(
            _valid_payload(current_file=r"C:\Users\private-account\secret-project\clip.mp4")
        )
        wrong_stage = _marker(
            _valid_payload(
                stage="editing_index", role="editing", current_file="other.mp4"
            )
        )
        output = "\n".join(
            (
                "[native-video-cuda] generator 1/4 complete (12500 ms, rc=0)",
                progress.PROGRESS_MARKER_PREFIX + "{" + "x" * 4_096,
                private_path_marker,
                wrong_stage,
                valid,
                video_complete,
            )
        ) + "\n"

        class FakeProcess:
            def __init__(self) -> None:
                self.stdout = io.StringIO(output)

            @staticmethod
            def poll() -> int:
                return 0

            @staticmethod
            def wait(timeout=None) -> int:
                del timeout
                return 0

        popen_arguments: dict[str, object] = {}

        def fake_popen(command, **kwargs):
            popen_arguments["command"] = command
            popen_arguments.update(kwargs)
            return FakeProcess()

        with mock.patch.object(bridge.subprocess, "Popen", side_effect=fake_popen):
            service._run_child(
                ["fake-worker.exe"],
                operation_id="operation-7",
                stage="semantic_analysis",
                message="semantic stage",
                completed=0,
                total=3,
            )

        self.assertEqual(popen_arguments["env"][progress.PROGRESS_ENV], "1")
        detailed = [data for _event, data in events if data.get("role") == "generator"]
        self.assertEqual(len(detailed), 1)
        self.assertEqual(detailed[0]["completed"], 1)
        self.assertEqual(detailed[0]["total"], 4)
        self.assertEqual(detailed[0]["current_file"], "clip.mp4")
        video_events = [data for _event, data in events if data.get("role") == "video"]
        self.assertEqual(len(video_events), 1)
        self.assertEqual(video_events[0]["video_completed"], 1)
        self.assertEqual(video_events[0]["video_total"], 4)
        self.assertEqual(video_events[0]["video_remaining"], 3)
        serialized = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("private-account", serialized)
        self.assertNotIn("secret-project", serialized)
        self.assertNotIn("other.mp4", serialized)


class NativeRuntimeDetailsUiContractTests(unittest.TestCase):
    def test_csharp_handles_analysis_telemetry_and_every_runtime_field_group(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        event_start = source.index("private void OnBridgeEvent")
        event_end = source.index("private void ApplyAnalysisProgress", event_start)
        event_handler = source[event_start:event_end]
        self.assertIn('eventName == "analysis.telemetry"', event_handler)
        self.assertIn("ApplyRuntimeDetails", event_handler)

        required_keys = (
            "completed",
            "total",
            "progress",
            "elapsed_seconds",
            "units_per_minute",
            "average_unit_seconds",
            "eta_seconds",
            "gpu",
            "name",
            "utilization_percent",
            "memory_used_mb",
            "memory_total_mb",
            "temperature_c",
            "power_watts",
            "power_limit_watts",
            "system",
            "cpu_percent",
            "memory_percent",
            "disk_read_mb_s",
            "disk_write_mb_s",
        )
        details_start = source.index("private void ApplyRuntimeDetails")
        details_end = source.index("private void RefreshRuntimeDetails", details_start)
        details_source = source[details_start:details_end]
        for key in required_keys:
            with self.subTest(key=key):
                self.assertIn('"' + key + '"', details_source)

    def test_runtime_details_are_collapsible_accessible_and_hidden_by_default(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        interface_start = source.index("private void BuildInterface")
        interface_end = source.index("private Control BuildHeader", interface_start)
        interface = source[interface_start:interface_end]
        self.assertIn("new RowStyle(SizeType.Absolute, 0F)", interface)
        self.assertIn("runtimeDetailsPanel.Visible = false", interface)

        toggle_start = source.index("private void SetDetailsExpanded")
        toggle_end = source.index("private void ResetRuntimeDetailsForNewAnalysis", toggle_start)
        toggle = source[toggle_start:toggle_end]
        self.assertIn("runtimeDetailsPanel.Visible = expanded", toggle)
        self.assertIn("expanded ? RuntimeDetailsHeight : 0F", toggle)
        self.assertIn("AccessibleName", toggle)
        self.assertIn("detailsToggleButton.Click", source)

        runtime_panel_start = source.index("private Control BuildRuntimeDetails")
        runtime_panel_end = source.index("private static Label MakeRuntimeGroupTitle", runtime_panel_start)
        runtime_panel = source[runtime_panel_start:runtime_panel_end]
        self.assertIn("AccessibleName", runtime_panel)
        for label in ("GPU", "CPU"):
            self.assertIn(label, runtime_panel)

    def test_ui_numeric_parsing_is_finite_and_missing_readings_have_safe_fallbacks(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        number_start = source.index("private static double? NumberOrNull")
        number_end = source.index("private void RefreshRuntimeDetails", number_start)
        number_parser = source[number_start:number_end]
        self.assertIn("raw is bool", number_parser)
        self.assertIn("double.IsNaN", number_parser)
        self.assertIn("double.IsInfinity", number_parser)
        self.assertIn("return null", number_parser)
        self.assertIn("catch", number_parser)

        format_start = source.index("private static string FormatProgress")
        format_end = source.index("private async Task LoadLibraryAsync", format_start)
        formatters = source[format_start:format_end]
        self.assertIn("Math.Max(0.0, Math.Min(100.0, value))", formatters)
        for method in (
            "FormatPercentValue",
            "FormatDuration",
            "FormatRate",
            "FormatMemoryPair",
            "FormatDiskRate",
        ):
            with self.subTest(method=method):
                self.assertIn(method, formatters)


if __name__ == "__main__":
    unittest.main()
