import json
import math
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.native_video_chunks import (
    MAX_CHUNKS_PER_VIDEO,
    build_chunk_plan,
    chunk_plan_sha256,
    validate_chunk_plan,
)
from scripts.native_video_executables import resolve_media_executable
from scripts.native_video_mlx_runner import (
    MemoryVideo,
    ensure_model_preserves_samples,
    read_video_interval,
    read_video_samples,
)
from scripts.native_video_pipeline import (
    _aggregate_reports,
    _shift_owned_report,
    clip_identity,
    run_directory,
    sampling_plan_sha256,
)
from tests.native_video_claim_fixtures import valid_report_for_request, valid_role_report


def report_for(duration: float) -> dict:
    return valid_role_report(duration)


class Result:
    stderr = ""
    wall_time_ms = 1

    def __init__(
        self,
        report: dict | None,
        start_seconds: float = 0.0,
        end_seconds: float = 1.0,
        fps: float = 1.0,
    ):
        self.returncode = 0 if report is not None else 1
        self.stdout = json.dumps(report, ensure_ascii=False) if report is not None else ""
        duration = float(end_seconds) - float(start_seconds)
        count = max(1, int(math.ceil(duration * fps - 1e-9)))
        self.sample_count = count if report is not None else None
        self.sample_times = tuple(
            min(float(end_seconds) - 1e-9, float(start_seconds) + index / fps)
            for index in range(count)
        ) if report is not None else ()
        self.sample_fps = count / duration if report is not None else None
        self.sample_plan_sha256 = sampling_plan_sha256(self.sample_times, self.sample_fps) if report is not None else None
        self.sample_width = 64 if report is not None else None
        self.sample_height = 64 if report is not None else None
        self.sample_pixels_sha256 = "0" * 64 if report is not None else None
        self.decoder = "test-decoder" if report is not None else None


class ChunkBackend:
    backend_name = "test-backend"
    backend_entrypoint = "tests.test_native_video_phase2.ChunkBackend"
    backend_version = "test-1"

    def __init__(self, *, fail_once: tuple[int, str] | None = None, db_path: Path | None = None):
        self.calls = []
        self.fail_once = fail_once
        self.failed = False
        self.db_path = db_path
        self.saw_pending_attempt = False

    def run(self, **kwargs):
        self.calls.append(kwargs)
        if self.db_path is not None:
            with closing(sqlite3.connect(self.db_path)) as connection:
                row = connection.execute("SELECT status FROM native_video_attempts ORDER BY created_at DESC LIMIT 1").fetchone()
                self.saw_pending_attempt = self.saw_pending_attempt or row is not None
        if self.fail_once and not self.failed and (kwargs["chunk_index"], kwargs.get("role")) == self.fail_once:
            self.failed = True
            return Result(None)
        return Result(
            valid_report_for_request(kwargs),
            kwargs["start_seconds"],
            kwargs["end_seconds"],
            kwargs["fps"],
        )


class PassBackend(ChunkBackend):
    def __init__(self):
        super().__init__()
        self.pass_sizes = []

    def run_pass(self, requests):
        self.pass_sizes.append((requests[0]["role"], len(requests)))
        return [self.run(**request) for request in requests]


class NativeVideoPhase2Tests(unittest.TestCase):
    def make_video(self, root: Path, duration: int = 1) -> Path:
        media = root / "clip.mp4"
        subprocess.run([resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=64x64:rate=2:duration={duration}", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media)], check=True)
        return media

    def test_chunk_plan_is_deterministic_and_covers_boundaries(self):
        plan = build_chunk_plan(120.0, policy="segmented", chunk_seconds=60.0, overlap_seconds=2.0)
        self.assertEqual(plan[0]["start_seconds"], 0.0)
        self.assertEqual(plan[-1]["end_seconds"], 120.0)
        self.assertEqual([(item["start_seconds"], item["end_seconds"]) for item in plan], [(0.0, 60.0), (58.0, 118.0), (116.0, 120.0)])
        self.assertEqual(chunk_plan_sha256(plan), chunk_plan_sha256(json.loads(json.dumps(plan))))
        validate_chunk_plan(plan, 120.0)

    def test_chunk_plan_rejects_nonfinite_values_and_excessive_count(self):
        for value in (float("nan"), float("inf")):
            with self.subTest(value), self.assertRaisesRegex(
                ValueError,
                "finite",
            ):
                build_chunk_plan(
                    10.0,
                    policy="segmented",
                    chunk_seconds=value,
                    overlap_seconds=0.0,
                )
        with self.assertRaisesRegex(ValueError, "hard limit"):
            build_chunk_plan(
                float(MAX_CHUNKS_PER_VIDEO + 1),
                policy="segmented",
                chunk_seconds=1.0,
                overlap_seconds=0.0,
            )

    def test_in_memory_runner_reads_interval_without_persistent_frames(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = self.make_video(root, duration=3)
            memory = read_video_interval(media, start_seconds=1.0, end_seconds=3.0, fps=1.0)
            self.assertEqual(memory.frames.shape[0], 2)
            self.assertEqual(memory.start_seconds, 1.0)
            self.assertEqual(memory.end_seconds, 3.0)
            self.assertEqual(list(root.rglob("*.jpg")), [])
            self.assertEqual(list(root.rglob("*.png")), [])

    def test_runner_rejects_hidden_processor_frame_reduction(self):
        class VideoProcessor:
            num_frames = 32

        class Processor:
            video_processor = VideoProcessor()

        long_memory = MemoryVideo(
            frames=None,
            sample_times=tuple(float(index) for index in range(60)),
            source_fps=30.0,
            sample_fps=1.0,
            start_seconds=0.0,
            end_seconds=60.0,
        )
        with self.assertRaisesRegex(ValueError, "would reduce 60 samples to 32"):
            ensure_model_preserves_samples(Processor(), long_memory)

        short_memory = MemoryVideo(
            frames=None,
            sample_times=tuple(index / 2.0 for index in range(30)),
            source_fps=30.0,
            sample_fps=2.0,
            start_seconds=0.0,
            end_seconds=15.0,
        )
        ensure_model_preserves_samples(Processor(), short_memory)

    def test_in_memory_runner_reads_exact_explicit_sample_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = self.make_video(root, duration=3)
            memory = read_video_samples(media, sample_times=[0.5, 2.5])
            self.assertEqual(memory.sample_times, (0.5, 2.5))
            self.assertEqual(memory.frames.shape[0], 2)
            self.assertAlmostEqual(memory.sample_fps, 0.5)

    def test_runtime_provenance_and_chunk_rows_are_actual(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root, duration=3)
            db = Path(temp) / "out" / "native.sqlite"
            backend = ChunkBackend(db_path=db)
            result = run_directory(root, db, backend=backend, primary_model=("q", "qr"), review_model=("g", "gr"), fps=2.0, max_tokens=321, temperature=0.25, segment_policy="segmented", chunk_seconds=1.0, overlap_seconds=0.2, source_root_id="archive-2025")
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(len(backend.calls), 12)
            self.assertTrue(backend.saw_pending_attempt)
            with closing(sqlite3.connect(db)) as connection:
                runtime = json.loads(connection.execute("SELECT runtime_config_json FROM native_video_runs LIMIT 1").fetchone()[0])
                self.assertEqual(runtime["fps"], 2.0)
                self.assertEqual(runtime["max_tokens"], 321)
                self.assertEqual(runtime["temperature"], 0.25)
                self.assertEqual(runtime["thinking_mode"], "disabled")
                self.assertEqual(runtime["segment_policy"], "segmented")
                self.assertTrue(runtime["segment_plan_sha256"])
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_chunks").fetchone()[0], 4)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_segments").fetchone()[0], 1)

    def test_overlap_midpoint_ownership_has_no_gap_or_duplicate_segment(self):
        plan = build_chunk_plan(
            18.0,
            policy="segmented",
            chunk_seconds=10.0,
            overlap_seconds=2.0,
        )
        reports = [
            _shift_owned_report(report_for(10.0), plan[0], 18.0),
            _shift_owned_report(report_for(10.0), plan[1], 18.0),
        ]
        aggregate = _aggregate_reports(reports)
        self.assertIsNotNone(aggregate)
        self.assertEqual(
            [
                (segment["start_seconds"], segment["end_seconds"])
                for segment in aggregate["temporal_segments"]
            ],
            [(0.0, 18.0)],
        )

    def test_shared_model_frame_limit_fails_before_backend_calls(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root, duration=20)
            backend = ChunkBackend()
            with self.assertRaisesRegex(ValueError, "32-frame"):
                run_directory(
                    root,
                    Path(temp) / "out.sqlite",
                    backend=backend,
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    fps=2.0,
                    segment_policy="full",
                )
            self.assertEqual(backend.calls, [])

    def test_three_pass_worker_schedule_loads_one_worker_per_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root, duration=3)
            db = Path(temp) / "out" / "native.sqlite"
            backend = PassBackend()
            self.assertEqual(run_directory(root, db, backend=backend, primary_model=("q", "qr"), review_model=("g", "gr"), segment_policy="segmented", chunk_seconds=1.0, overlap_seconds=0.2, source_root_id="archive-2025"), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(backend.pass_sizes, [("generator", 4), ("blind_reviewer", 4), ("adjudicator", 4)])
            blind_prompts = [call["prompt"] for call in backend.calls if call["role"] == "blind_reviewer"]
            adjudication_prompts = [call["prompt"] for call in backend.calls if call["role"] == "adjudicator"]
            self.assertTrue(blind_prompts)
            self.assertTrue(all("REPORT_A=" not in prompt for prompt in blind_prompts))
            self.assertTrue(all("REPORT_A=" in prompt and "REPORT_B=" in prompt for prompt in adjudication_prompts))

    def test_failed_chunk_resume_only_retries_missing_work(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root, duration=3)
            db = Path(temp) / "out" / "native.sqlite"
            first = ChunkBackend(fail_once=(1, "generator"))
            self.assertEqual(run_directory(root, db, backend=first, primary_model=("q", "qr"), review_model=("g", "gr"), segment_policy="segmented", chunk_seconds=1.0, overlap_seconds=0.2, source_root_id="archive-2025"), [("clip.mp4", "unverified")])
            second = ChunkBackend()
            self.assertEqual(run_directory(root, db, backend=second, primary_model=("q", "qr"), review_model=("g", "gr"), segment_policy="segmented", chunk_seconds=1.0, overlap_seconds=0.2, source_root_id="archive-2025", resume=True), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(len(second.calls), 2)
            self.assertEqual([(call["chunk_index"], call["role"]) for call in second.calls], [(1, "generator"), (1, "adjudicator")])

    def test_resume_ignores_extra_historical_run_in_current_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out" / "native.sqlite"
            first = ChunkBackend()
            run_directory(root, db, backend=first, primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection, connection:
                columns = [row[1] for row in connection.execute("PRAGMA table_info(native_video_runs)")]
                values = list(connection.execute("SELECT * FROM native_video_runs ORDER BY rowid LIMIT 1").fetchone())
                values[columns.index("run_id")] = "historical-extra-run"
                values[columns.index("finished_at")] = "9999-12-31T23:59:59+00:00"
                placeholders = ",".join("?" for _ in columns)
                connection.execute(f"INSERT INTO native_video_runs({','.join(columns)}) VALUES({placeholders})", values)
                connection.execute(
                    "UPDATE native_video_attempts SET status='partial'"
                )
            second = ChunkBackend()
            self.assertEqual(run_directory(root, db, backend=second, primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025", resume=True), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(second.calls, [])

    def test_logical_root_identity_survives_host_remap(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root_a = base / "machine-a"
            root_b = base / "machine-b"
            root_a.mkdir()
            root_b.mkdir()
            source = self.make_video(root_a)
            copied = root_b / source.name
            shutil.copy2(source, copied)
            first = clip_identity(source, root_a, 1.0, "archive-2025")
            second = clip_identity(copied, root_b, 1.0, "archive-2025")
            self.assertEqual(first.clip_id, second.clip_id)
            self.assertEqual(first.relative_path, second.relative_path)
            self.assertEqual(first.source_root_id, second.source_root_id)


if __name__ == "__main__":
    unittest.main()
