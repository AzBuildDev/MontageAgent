import json
import math
import subprocess
import tempfile
import unittest
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.native_video_backend import BackendResult, NativeVideoBackend
from scripts.native_video_contract import validate_aggregate_report, validate_role_report
from scripts.native_video_executables import resolve_media_executable
from scripts.native_video_pipeline import _aggregate_reports, _shift_owned_report, run_directory, sampling_plan_sha256
from scripts.native_video_semantic_canary import (
    aggregate_chunk_reports,
    canary_prompt,
    motion_from_regions,
    motion_probe_prompt,
)
from scripts.generate_native_video_semantic_canary import render_frame, validate_frame
from scripts.native_video_mlx_runner import (
    _pad_one_missing_tail_frame,
    read_video_interval,
    sample_pixels_sha256,
)
from tests.native_video_claim_fixtures import valid_report_for_request, valid_role_report


def valid_report(duration: float) -> dict:
    return valid_role_report(duration)


def _cv2_available() -> bool:
    try:
        import cv2  # noqa: F401
    except ModuleNotFoundError:
        return False
    return True


class FinalGateTests(unittest.TestCase):
    def test_v7_shell_offers_detail_modes_and_isolated_default_database(self):
        script = (Path(__file__).resolve().parents[1] / "scripts" / "native_video_v7_experimental.sh").read_text()
        self.assertIn("Video detail [fast/balanced/high]", script)
        self.assertIn("fast) max_edge=960", script)
        self.assertIn('""|balanced) max_edge=960', script)
        self.assertIn("high) max_edge=1920", script)
        self.assertIn("--max-tokens 4096", script)
        self.assertIn("/native_video_databases/", script)
        self.assertIn('--max-edge "${max_edge}"', script)

    def test_aggregate_keeps_distinct_camera_movement_and_compacts_summary(self):
        first = valid_report(5.0)
        first["summary"] = "first long repeated chunk summary"
        first["camera_movement"] = [{
            "type": "static", "start_seconds": 0.0, "end_seconds": 5.0,
            "direction": "none", "evidence": "frame holds", "confidence": 0.9,
        }]
        second = _shift_owned_report(
            valid_report(5.0),
            {"start_seconds": 5.0, "end_seconds": 10.0,
             "overlap_before_seconds": 0.0, "overlap_after_seconds": 0.0},
            10.0,
        )
        second["summary"] = "second long repeated chunk summary"
        second["subjects"] = ["ski lift"]
        second["camera_movement"] = [{
            "type": "pan", "start_seconds": 5.0, "end_seconds": 10.0,
            "direction": "right", "evidence": "background shifts left", "confidence": 0.9,
        }]
        aggregate = _aggregate_reports([first, second])
        self.assertEqual(
            [(item["type"], item["direction"]) for item in aggregate["camera_movement"]],
            [("static", "none"), ("pan", "right")],
        )
        self.assertEqual(aggregate["summary"], "Video shows road, ski lift.")
        self.assertNotIn("chunk summary", aggregate["summary"])

    def test_aggregate_bounds_repeated_string_lists_without_losing_full_span(self):
        reports = []
        for index in range(8):
            item = valid_report(1.0)
            item["subjects"] = [f"subject {index}"]
            item["lighting"] = [f"lighting {index}"]
            item["best_moments"] = [f"moment {index}"]
            item["editorial_uses"] = [f"use {index}"]
            reports.append(_shift_owned_report(
                item,
                {"start_seconds": float(index), "end_seconds": float(index + 1),
                 "overlap_before_seconds": 0.0, "overlap_after_seconds": 0.0},
                8.0,
            ))
        aggregate = _aggregate_reports(reports)
        self.assertIsNotNone(aggregate)
        for key in (
            "subjects",
            "lighting",
            "best_moments",
            "editorial_uses",
        ):
            self.assertEqual(len(aggregate[key]), 5)
            self.assertEqual(aggregate[key][0].split()[-1], "0")
            self.assertEqual(aggregate[key][-1].split()[-1], "7")
        self.assertLessEqual(len(aggregate["summary"]), 140)
        self.assertEqual(
            validate_aggregate_report(aggregate, 8.0),
            [],
        )

    def test_tail_padding_is_limited_to_one_frame_at_source_end(self):
        raw = b"AAAABBBBCCCC"
        padded, used = _pad_one_missing_tail_frame(
            raw,
            expected_count=4,
            frame_bytes=4,
            interval_reaches_source_end=True,
        )
        self.assertTrue(used)
        self.assertEqual(padded, b"AAAABBBBCCCCCCCC")
        for reaches_end, short_raw in ((False, raw), (True, b"AAAABBBB")):
            unchanged, used = _pad_one_missing_tail_frame(
                short_raw,
                expected_count=4,
                frame_bytes=4,
                interval_reaches_source_end=reaches_end,
            )
            self.assertFalse(used)
            self.assertEqual(unchanged, short_raw)

    def test_uniform_decoder_is_deterministic_and_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "decode.mp4"
            subprocess.run([
                resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                "-i", "testsrc2=s=2048x64:r=4:d=2", "-an", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", str(video),
            ], check=True)
            first = read_video_interval(video, start_seconds=0.0, end_seconds=2.0, fps=2.0, max_edge=1920)
            second = read_video_interval(video, start_seconds=0.0, end_seconds=2.0, fps=2.0, max_edge=1920)
            self.assertEqual(first.sample_times, (0.0, 0.5, 1.0, 1.5))
            self.assertEqual(first.sample_times, second.sample_times)
            self.assertEqual(first.frames.shape, (4, 3, 60, 1920))
            self.assertLessEqual(max(first.frames.shape[2:]), 1920)
            self.assertTrue(first.decoder.startswith("ffmpeg-"))
            self.assertEqual(first.decoder, second.decoder)
            self.assertEqual(sample_pixels_sha256(first.frames), sample_pixels_sha256(second.frames))

    def test_canary_prompt_requests_stage_level_not_frame_level_output(self):
        prompt = canary_prompt(15.0, 2.0)
        self.assertIn("30 ordered samples", prompt)
        self.assertIn("Never emit one stage per sampled frame", prompt)
        self.assertIn("do not assume equal stage lengths", prompt)

    @unittest.skipUnless(_cv2_available(), "opencv is not installed in this environment")
    def test_generated_canary_frames_match_declared_objects_and_motion(self):
        samples = {
            1.0: (1, 319.5),
            45.0: (2, None),
            65.0: (2, None),
            67.0: (1, 319.5),
            101.0: (3, None),
            119.0: (3, None),
        }
        checks = {seconds: validate_frame(seconds, render_frame(seconds)) for seconds in samples}
        for seconds, (count, center_x) in samples.items():
            self.assertEqual(checks[seconds]["object_count"], count)
            if center_x is not None:
                self.assertAlmostEqual(checks[seconds]["components"][0]["center_x"], center_x, places=1)
        self.assertLess(checks[45.0]["components"][0]["center_x"], checks[65.0]["components"][0]["center_x"])
        self.assertGreater(checks[101.0]["components"][0]["center_x"], checks[119.0]["components"][0]["center_x"])

    def test_motion_probe_derives_direction_from_frame_local_regions(self):
        self.assertIn("within that sample own frame", motion_probe_prompt(3))
        self.assertEqual(
            motion_from_regions({"first": "left", "last": "right"}),
            "left-to-right",
        )
        self.assertEqual(
            motion_from_regions({"first": "right", "last": "left"}),
            "right-to-left",
        )

    def test_canary_aggregation_assigns_overlap_to_one_owner(self):
        plan = [
            {
                "chunk_index": 0,
                "start_seconds": 0.0,
                "end_seconds": 15.0,
                "overlap_before_seconds": 0.0,
                "overlap_after_seconds": 2.0,
            },
            {
                "chunk_index": 1,
                "start_seconds": 13.0,
                "end_seconds": 28.0,
                "overlap_before_seconds": 2.0,
                "overlap_after_seconds": 0.0,
            },
        ]
        aggregate = aggregate_chunk_reports([
            (
                plan[0],
                {
                    "stages": [{
                        "start_seconds": 0.0,
                        "end_seconds": 15.0,
                        "background_color": "red",
                        "object_count": 1,
                        "object_shape": "square",
                        "motion_direction": "none",
                    }]
                },
            ),
            (
                plan[1],
                {
                    "stages": [
                        {
                            "start_seconds": 0.0,
                            "end_seconds": 2.0,
                            "background_color": "green",
                            "object_count": 2,
                            "object_shape": "square",
                            "motion_direction": "left-to-right",
                        },
                        {
                            "start_seconds": 2.0,
                            "end_seconds": 15.0,
                            "background_color": "blue",
                            "object_count": 1,
                            "object_shape": "bar",
                            "motion_direction": "none",
                        },
                    ]
                },
            ),
        ])
        self.assertEqual(
            [
                (item["start_seconds"], item["end_seconds"], item["background_color"])
                for item in aggregate["stages"]
            ],
            [(0.0, 14.0, "red"), (14.0, 15.0, "green"), (15.0, 28.0, "blue")],
        )

    def test_contract_rejects_placeholders_and_bad_segment_coverage(self):
        broken = valid_report(10.0)
        broken["summary"] = "short"
        broken["temporal_segments"] = [
            {"start_seconds": 0.0, "end_seconds": 3.0, "visible_event": "first visible event", "subjects": [], "actions": [], "confidence": 0.8},
            {"start_seconds": 4.0, "end_seconds": 10.0, "visible_event": "second visible event", "subjects": [], "actions": [], "confidence": 0.8},
        ]
        errors = validate_role_report(
            broken, 10.0, frame_ids=("f000", "f001"),
            deterministic_canvas_layout="full_frame",
        )
        self.assertTrue(any("placeholder" in error for error in errors))
        self.assertTrue(any("gap" in error for error in errors))

    def test_contract_allows_one_continuous_segment_with_full_coverage(self):
        self.assertEqual(validate_role_report(
            valid_report(10.0), 10.0, frame_ids=("f000", "f001"),
            deterministic_canvas_layout="full_frame",
        ), [])

    def test_once_backend_uses_subcommand_and_parses_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "clip.mp4"
            video.write_bytes(b"not decoded because subprocess is mocked")
            completed = SimpleNamespace(
                stdout="{}",
                stderr='NATIVE_VIDEO_RECEIPT:{"sample_count":2,"sample_times":[0.0,1.0],"sample_fps":1.0,"sample_plan_sha256":"abc"}\n',
                returncode=0,
            )
            backend = NativeVideoBackend(cwd=temp)
            with patch("scripts.native_video_backend.subprocess.run", return_value=completed) as mocked:
                result = backend.run(
                    model_id="q", revision="r", video_path=video, prompt="{}", fps=1.0,
                    max_tokens=10, start_seconds=0.0, end_seconds=2.0,
                )
            argv = mocked.call_args.args[0]
            self.assertEqual(argv[2], "once")
            self.assertEqual(result.sample_count, 2)
            self.assertEqual(result.sample_times, (0.0, 1.0))
            self.assertEqual(result.sample_plan_sha256, "abc")

    def test_once_backend_passes_explicit_samples_and_json_schema(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "clip.mp4"
            video.write_bytes(b"mock")
            completed = SimpleNamespace(stdout="{}", stderr="", returncode=0)
            backend = NativeVideoBackend(cwd=temp)
            with patch("scripts.native_video_backend.subprocess.run", return_value=completed) as mocked:
                backend.run(
                    model_id="q",
                    revision="r",
                    video_path=video,
                    prompt="{}",
                    fps=1.0,
                    max_tokens=10,
                    start_seconds=1.0,
                    end_seconds=3.0,
                    sample_times=[1.0, 2.0],
                    json_schema={"type": "object"},
                )
            argv = mocked.call_args.args[0]
            self.assertEqual(json.loads(argv[argv.index("--sample-times-json") + 1]), [1.0, 2.0])
            self.assertEqual(json.loads(argv[argv.index("--json-schema-json") + 1]), {"type": "object"})

    def test_media_file_limits_scope_to_one_relative_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "archive"
            nested = root / "nested"
            nested.mkdir(parents=True)
            for name in ("one.mp4", "two.mp4"):
                subprocess.run([
                    resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=red:s=64x64:r=1:d=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(nested / name),
                ], check=True)

            class Backend:
                backend_name = "test"
                backend_entrypoint = "final-gate-test"
                backend_version = "1"

                def run(self, **kwargs):
                    duration = float(kwargs["end_seconds"]) - float(kwargs["start_seconds"])
                    report = valid_report_for_request(kwargs)
                    fps = float(kwargs["fps"])
                    sample_count = max(
                        1,
                        int(math.ceil(duration * fps - 1e-9)),
                    )
                    times = tuple(
                        min(
                            float(kwargs["end_seconds"]) - 1e-9,
                            float(kwargs["start_seconds"]) + index / fps,
                        )
                        for index in range(sample_count)
                    )
                    sample_fps = sample_count / duration
                    return BackendResult(
                        json.dumps(report),
                        "",
                        0,
                        1,
                        sample_count=sample_count,
                        sample_times=times,
                        sample_fps=sample_fps,
                        sample_plan_sha256=sampling_plan_sha256(times, sample_fps),
                        sample_width=64,
                        sample_height=64,
                        sample_pixels_sha256="0" * 64,
                        decoder="test-decoder",
                    )

            db = Path(temp) / "out.sqlite"
            result = run_directory(
                root, db, backend=Backend(), primary_model=("q", "qr"), review_model=("g", "gr"),
                source_root_id="hkd-2025", media_file="nested/one.mp4",
            )
            self.assertEqual(result, [("one.mp4", "machine_reviewed")])
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0], 3)
                self.assertEqual(connection.execute("SELECT relative_path FROM native_video_attempts").fetchone()[0], "nested/one.mp4")


if __name__ == "__main__":
    unittest.main()
