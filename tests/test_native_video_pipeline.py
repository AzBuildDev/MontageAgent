import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.native_video_pipeline import prompt_for_adjudication, prompt_for_report, run_directory, sampling_plan_sha256


class FakeResult:
    returncode = 0
    stderr = ""
    wall_time_ms = 1

    def __init__(self, stdout, start_seconds=0.0):
        self.stdout = stdout
        self.sample_count = 1
        self.sample_times = (float(start_seconds),)
        self.sample_fps = 1.0
        self.sample_plan_sha256 = sampling_plan_sha256(self.sample_times, self.sample_fps)
        self.sample_width = 64
        self.sample_height = 64
        self.sample_pixels_sha256 = "fake-pixels"


class FakeBackend:
    def __init__(self, report):
        self.report = report
        self.prompts = []

    def run(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        return FakeResult(json.dumps(self.report, ensure_ascii=False), kwargs["start_seconds"])


def valid_report(duration):
    return {
        "summary": "test",
        "subjects": [], "actions": [],
        "scene": {"setting": "unknown", "indoor_outdoor": "unknown", "day_night": "unknown", "weather": "unknown"},
        "temporal_segments": [{"start_seconds": 0.0, "end_seconds": duration, "visible_event": "test", "subjects": [], "actions": [], "confidence": 0.5}],
        "composition": {"shot_scale": "unknown", "camera_angle": "unknown", "framing": "wide framing", "depth": "deep view"},
        "camera_movement": [], "lighting": [], "visible_text": [], "quality_issues": [], "best_moments": [], "editorial_uses": [],
        "audio_status": "audio_not_reviewed", "uncertainties": [],
    }


class NativeVideoPipelineTests(unittest.TestCase):
    def test_blind_prompt_does_not_contain_generator_report(self):
        prompt = prompt_for_report(10.0)
        self.assertNotIn("REPORT_A", prompt)
        self.assertNotIn("generator output", prompt.lower())

    def test_adjudicator_prompt_contains_both_reports_only_after_both_exist(self):
        a = valid_report(10.0)
        b = valid_report(10.0)
        prompt = prompt_for_adjudication(10.0, a, b, [])
        self.assertIn("REPORT_A=", prompt)
        self.assertIn("REPORT_B=", prompt)

    def test_run_directory_writes_sqlite_and_never_creates_frame_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media)], check=True)
            output = Path(temp) / "out" / "native.sqlite"
            backend = FakeBackend(valid_report(1.0))
            result = run_directory(root, output, backend=backend, primary_model=("a", "ra"), review_model=("b", "rb"))
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(len(backend.prompts), 3)
            self.assertNotIn("REPORT_A=", backend.prompts[1])
            self.assertIn("REPORT_A=", backend.prompts[2])
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0], 3)
                self.assertEqual(connection.execute("SELECT final_status FROM native_video_reports").fetchone()[0], "machine_reviewed")
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(list(root.rglob("*.jpg")), [])
            self.assertEqual(list(root.rglob("*.png")), [])

    def test_resume_reuses_only_matching_three_role_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media)], check=True)
            output = Path(temp) / "out" / "native.sqlite"
            first_backend = FakeBackend(valid_report(1.0))
            run_directory(root, output, backend=first_backend, primary_model=("a", "ra"), review_model=("b", "rb"))
            second_backend = FakeBackend(valid_report(1.0))
            self.assertEqual(run_directory(root, output, backend=second_backend, primary_model=("a", "ra"), review_model=("b", "rb"), resume=True), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(second_backend.prompts, [])
            changed_backend = FakeBackend(valid_report(1.0))
            run_directory(root, output, backend=changed_backend, primary_model=("a", "changed"), review_model=("b", "rb"), resume=True)
            self.assertEqual(len(changed_backend.prompts), 3)


if __name__ == "__main__":
    unittest.main()
