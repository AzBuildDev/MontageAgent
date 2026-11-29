import json
import subprocess
import tempfile
import unittest
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.native_video_backend import BackendResult, NativeVideoBackend
from scripts.native_video_contract import validate_report
from scripts.native_video_pipeline import _aggregate_reports, run_directory, sampling_plan_sha256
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


def valid_report(duration: float) -> dict:
    return {
        "summary": "one visible test scene",
        "subjects": ["white square"],
        "actions": [],
        "scene": {"setting": "test", "indoor_outdoor": "unknown", "day_night": "unknown", "weather": "unknown"},
        "temporal_segments": [{"start_seconds": 0.0, "end_seconds": duration, "visible_event": "one white square on a red background", "subjects": ["white square"], "actions": [], "confidence": 0.9}],
        "composition": {"shot_scale": "wide", "camera_angle": "front", "framing": "full frame", "depth": "flat graphic view"},
        "camera_movement": [], "lighting": [], "visible_text": [], "quality_issues": [], "best_moments": [], "editorial_uses": [],
        "audio_status": "audio_not_reviewed", "uncertainties": [],
    }


class FinalGateTests(unittest.TestCase):
    def test_v7_shell_offers_detail_modes_and_isolated_default_database(self):
        script = (Path(__file__).resolve().parents[1] / "scripts" / "native_video_v7_experimental.sh").read_text()
        self.assertIn("Video detail [fast/balanced/high]", script)
        self.assertIn("fast) max_edge=960", script)
        self.assertIn('""|balanced) max_edge=1280', script)
        self.assertIn("high) max_edge=1920", script)
        self.assertIn("/native_video_databases/", script)
        self.assertIn('--max-edge "${max_edge}"', script)

    def test_aggregate_keeps_distinct_camera_movement_and_compacts_summary(self):
        first = valid_report(5.0)
        first["summary"] = "first long repeated chunk summary"
        first["camera_movement"] = [{
            "type": "static", "start_seconds": 0.0, "end_seconds": 5.0,
            "direction": "none", "evidence": "frame holds", "confidence": 0.9,
        }]
        second = valid_report(5.0)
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
        self.assertEqual(aggregate["summary"], "Video shows white square, ski lift.")
        self.assertNotIn("chunk summary", aggregate["summary"])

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
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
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
        errors = validate_report(broken, 10.0)
        self.assertTrue(any("placeholder" in error for error in errors))
        self.assertTrue(any("gap" in error for error in errors))

    def test_contract_allows_one_continuous_segment_with_full_coverage(self):
        self.assertEqual(validate_report(valid_report(10.0), 10.0), [])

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
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=red:s=32x32:r=1:d=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(nested / name),
                ], check=True)

            class Backend:
                backend_name = "test"
                backend_entrypoint = "final-gate-test"
                backend_version = "1"

                def run(self, **kwargs):
                    duration = float(kwargs["end_seconds"]) - float(kwargs["start_seconds"])
                    report = valid_report(duration)
                    times = (float(kwargs["start_seconds"]),)
                    return BackendResult(
                        json.dumps(report),
                        "",
                        0,
                        1,
                        sample_count=1,
                        sample_times=times,
                        sample_fps=1.0,
                        sample_plan_sha256=sampling_plan_sha256(times, 1.0),
                        sample_width=32,
                        sample_height=32,
                        sample_pixels_sha256="fake-pixels",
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
