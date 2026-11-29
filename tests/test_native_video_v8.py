import json
import math
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from contextlib import closing
from io import StringIO
from pathlib import Path
from unittest import mock

from scripts import native_video_pipeline
from scripts import native_video_backend
from scripts import benchmark_qwen_stage
from scripts import native_video_mlx_runner
from scripts import native_video_cuda_runner
from scripts import native_video_cuda_backend
from scripts import native_video_executables
from scripts.native_video_backend import BackendResult
from scripts.native_video_cuda_backend import NativeVideoCudaWorkerBackend
from scripts.native_video_pipeline import (
    _cohort_paths,
    run_directory,
    sampling_plan_sha256,
)
from scripts.rejudge_native_video_v8 import rejudge_copy, rejudge_database
from tests.native_video_claim_fixtures import valid_report_for_request, valid_role_report


def valid_report(duration: float, *, movement: str = "static", day_night: str = "day") -> dict:
    return valid_role_report(duration, camera_motion=movement, day_night=day_night)


class RoleBackend:
    backend_name = "test"
    backend_entrypoint = "tests.test_native_video_v8.RoleBackend"
    backend_version = "1"

    def __init__(self, role_movements: dict[str, str]):
        self.role_movements = role_movements
        self.calls = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        duration = float(kwargs["end_seconds"]) - float(kwargs["start_seconds"])
        movement = self.role_movements.get(kwargs["role"], "static")
        fps = float(kwargs["fps"])
        count = max(1, int(math.ceil(duration * fps - 1e-9)))
        times = tuple(
            min(
                float(kwargs["end_seconds"]) - 1e-9,
                float(kwargs["start_seconds"]) + index / fps,
            )
            for index in range(count)
        )
        sample_fps = count / duration
        return BackendResult(
            json.dumps(valid_report_for_request(kwargs, camera_motion=movement), ensure_ascii=False),
            "",
            0,
            1,
            sample_count=count,
            sample_times=times,
            sample_fps=sample_fps,
            sample_plan_sha256=sampling_plan_sha256(times, sample_fps),
            sample_width=64,
            sample_height=64,
            sample_pixels_sha256="0" * 64,
            decoder="test-decoder",
            ffmpeg_argv=("ffmpeg", "-i", str(kwargs["video_path"]), "-f", "rawvideo", "-"),
        )


class CountingBackend(RoleBackend):
    def __init__(self):
        super().__init__({})
        self.pass_calls = 0
        self.worker_starts = 0

    def run_pass(self, requests):
        self.pass_calls += 1
        return [self.run(**request) for request in requests]


class QuantizedBackend(CountingBackend):
    def __init__(self, quantization: str):
        super().__init__()
        self.backend_version = json.dumps(
            {
                "torch": "test",
                "transformers": "test",
                "bitsandbytes": "test",
                "lm-format-enforcer": "test",
                "quantization": quantization,
                "qwen_video_max_pixels": 7000000,
                "decoder_policy": "test-decoder",
                "runner_protocol": "ignored-test-protocol",
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        self.decoder_policy = "test-decoder"


class VersionedDecoderBackend(CountingBackend):
    def __init__(self, decoder_policy: str, runner_protocol: str):
        super().__init__()
        self.backend_version = json.dumps(
            {
                "torch": "test",
                "transformers": "test",
                "bitsandbytes": "test",
                "lm-format-enforcer": "test",
                "quantization": "4bit",
                "qwen_video_max_pixels": 7000000,
                "decoder_policy": decoder_policy,
                "runner_protocol": runner_protocol,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        self.decoder_policy = decoder_policy


class FakeStdin:
    def __init__(self):
        self.writes = []

    def write(self, value):
        self.writes.append(value)

    def flush(self):
        pass

    def close(self):
        pass


class FakeProcess:
    pid = 123
    returncode = None
    stderr = None
    stdout = None

    def __init__(self):
        self.stdin = FakeStdin()
        self.killed = False

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = 9

    def wait(self, timeout=None):
        return self.returncode


class WorkerHarness(NativeVideoCudaWorkerBackend):
    def __init__(self, response_line=None):
        super().__init__(request_timeout_seconds=0.01)
        self.process = FakeProcess()
        self._worker_model = ("model", "rev")
        self._worker_process = self.process
        self._worker_stdout_queue = queue.Queue()
        if response_line is not None:
            self._worker_stdout_queue.put(response_line)

    def _ensure_worker(self, model_id, revision):
        self._worker_model = (model_id, revision)
        return self.process

    def close(self):
        self._worker_process = None


class NativeVideoV8Tests(unittest.TestCase):
    def make_video(self, root: Path) -> Path:
        media = root / "clip.mp4"
        subprocess.run([
            native_video_executables.resolve_media_executable("ffmpeg"),
            "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
            "-i", "color=c=red:s=64x64:r=1:d=1", "-an", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", str(media),
        ], check=True)
        return media

    def audit_database(
        self,
        database: Path,
        *,
        expected_count: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        argv = [
            sys.executable,
            "scripts/audit_native_video_db.py",
            str(database),
        ]
        if expected_count is not None:
            argv.extend(["--expected-count", str(expected_count)])
        return subprocess.run(
            argv,
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cached_rejudge_does_not_add_runs_and_restores_motion_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            backend = RoleBackend({"generator": "moving", "blind_reviewer": "static", "adjudicator": "moving"})
            run_directory(root, db, backend=backend, primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("UPDATE native_video_reports SET final_status='machine_reviewed'")
                connection.execute("DELETE FROM native_video_conflicts")
                before_runs = connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
            summary = rejudge_database(db)
            self.assertEqual(summary["added_model_runs"], 0)
            self.assertEqual(summary["before_run_count"], before_runs)
            self.assertEqual(summary["status_counts"], {"needs_review": 1})
            self.assertEqual(summary["conflict_counts"]["soft"], 1)
            self.assertEqual(summary["conflict_counts"]["motion_state_soft"], 0)

    def test_cached_rejudge_copy_preserves_source_bytes_and_adds_no_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            source = Path(temp) / "source.sqlite"
            destination = Path(temp) / "rejudged.sqlite"
            run_directory(
                root,
                source,
                backend=RoleBackend({
                    "generator": "moving",
                    "blind_reviewer": "static",
                    "adjudicator": "moving",
                }),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            before = source.read_bytes()
            summary = rejudge_copy(source, destination)
            self.assertTrue(summary["source_unchanged"])
            self.assertEqual(summary["added_model_runs"], 0)
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue(destination.is_file())
            self.assertEqual(summary["status_counts"], {"needs_review": 1})

    def test_cached_rejudge_fails_closed_on_runtime_identity_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "copy.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id, runtime_text = connection.execute(
                    """
                    SELECT r.run_id,r.runtime_config_json
                    FROM native_video_chunks c
                    JOIN native_video_runs r ON r.run_id=c.adjudicator_run_id
                    """
                ).fetchone()
                runtime = json.loads(runtime_text)
                runtime["chunk_id"] = "wrong-chunk"
                runtime["role"] = "generator"
                connection.execute(
                    "UPDATE native_video_runs SET runtime_config_json=? WHERE run_id=?",
                    (json.dumps(runtime), run_id),
                )
                before_runs = connection.execute(
                    "SELECT COUNT(*) FROM native_video_runs"
                ).fetchone()[0]
            summary = rejudge_database(db)
            self.assertEqual(summary["added_model_runs"], 0)
            self.assertEqual(summary["status"], "requires_fresh_inference")
            self.assertIn("runtime", " ".join(summary["eligibility_errors"]).lower())
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0], before_runs)

    def test_old_profile_rejudge_requires_fresh_inference_without_side_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            backend = RoleBackend({})
            run_directory(root, db, backend=backend, primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("UPDATE native_video_attempts SET prompt_sha256='legacy-v7-prompt', schema_sha256='legacy-v7-schema'")
            before = db.read_bytes()
            summary = rejudge_database(db)
            self.assertEqual(summary["added_model_runs"], 0)
            self.assertEqual(summary["status"], "requires_fresh_inference")
            self.assertEqual(db.read_bytes(), before)

            resume_backend = CountingBackend()
            self.assertEqual(
                run_directory(root, db, backend=resume_backend, primary_model=("q", "qr"), review_model=("g", "gr"), resume=True),
                [("clip.mp4", "machine_reviewed")],
            )
            self.assertEqual(len(resume_backend.calls), 3)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_attempts").fetchone()[0], 2)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0], 6)

    def test_cached_rejudge_rejects_invalid_role_json_without_side_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            destination = Path(temp) / "rejudged.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id = connection.execute(
                    "SELECT run_id FROM native_video_runs WHERE role='generator'"
                ).fetchone()[0]
                connection.execute(
                    "UPDATE native_video_runs SET parsed_output_json='not-json' WHERE run_id=?",
                    (run_id,),
                )
            before = db.read_bytes()

            summary = rejudge_database(db)

            self.assertEqual(summary["status"], "requires_fresh_inference")
            self.assertIn("parsed json invalid", " ".join(summary["eligibility_errors"]).lower())
            self.assertEqual(db.read_bytes(), before)

            copy_summary = rejudge_copy(db, destination)
            self.assertEqual(copy_summary["status"], "requires_fresh_inference")
            self.assertFalse(copy_summary["destination_created"])
            self.assertFalse(destination.exists())
            self.assertEqual(db.read_bytes(), before)

    def test_cached_rejudge_rejects_raw_parsed_mismatch_without_side_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id, parsed_text = connection.execute(
                    "SELECT run_id,parsed_output_json FROM native_video_runs WHERE role='generator'"
                ).fetchone()
                parsed = json.loads(parsed_text)
                parsed["summary"] = "Changed without changing raw stdout."
                connection.execute(
                    "UPDATE native_video_runs SET parsed_output_json=? WHERE run_id=?",
                    (json.dumps(parsed), run_id),
                )
            before = db.read_bytes()

            summary = rejudge_database(db)

            self.assertEqual(summary["status"], "requires_fresh_inference")
            self.assertIn("differs from raw stdout", " ".join(summary["eligibility_errors"]).lower())
            self.assertEqual(db.read_bytes(), before)

    def test_cached_rejudge_rejects_invalid_claim_evidence_without_side_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id, parsed_text, raw_text = connection.execute(
                    """
                    SELECT run_id,parsed_output_json,raw_output_json
                    FROM native_video_runs
                    WHERE role='generator'
                    """
                ).fetchone()
                parsed = json.loads(parsed_text)
                parsed["claim_evidence"]["visual_content_presence"] = [999]
                raw = json.loads(raw_text)
                raw["stdout"] = json.dumps(parsed)
                connection.execute(
                    """
                    UPDATE native_video_runs
                    SET parsed_output_json=?,raw_output_json=?
                    WHERE run_id=?
                    """,
                    (json.dumps(parsed), json.dumps(raw), run_id),
                )
            before = db.read_bytes()

            summary = rejudge_database(db)

            self.assertEqual(summary["status"], "requires_fresh_inference")
            self.assertIn("claim_evidence", " ".join(summary["eligibility_errors"]))
            self.assertEqual(db.read_bytes(), before)

    def test_partial_resume_uses_current_adjudicator_pointer_not_newest_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                columns = [
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(native_video_runs)"
                    )
                ]
                original = list(
                    connection.execute(
                        """
                        SELECT *
                        FROM native_video_runs
                        WHERE role='adjudicator'
                        """
                    ).fetchone()
                )
                original_run_id = original[columns.index("run_id")]
                historical = json.loads(
                    original[columns.index("parsed_output_json")]
                )
                historical["scene"]["setting"] = "HISTORICAL EXTRA SETTING"
                original[columns.index("run_id")] = "historical-extra-adjudicator"
                original[columns.index("parsed_output_json")] = json.dumps(
                    historical,
                    ensure_ascii=False,
                )
                original[columns.index("finished_at")] = (
                    "9999-12-31T23:59:59+00:00"
                )
                placeholders = ",".join("?" for _ in columns)
                connection.execute(
                    f"""
                    INSERT INTO native_video_runs({','.join(columns)})
                    VALUES({placeholders})
                    """,
                    original,
                )
                connection.execute(
                    "UPDATE native_video_attempts SET status='partial'"
                )

            backend = CountingBackend()
            self.assertEqual(
                run_directory(
                    root,
                    db,
                    backend=backend,
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    source_root_id="archive-2025",
                    resume=True,
                ),
                [("clip.mp4", "machine_reviewed")],
            )
            self.assertEqual(backend.calls, [])
            with closing(sqlite3.connect(db)) as connection:
                current_pointer = connection.execute(
                    "SELECT adjudicator_run_id FROM native_video_chunks"
                ).fetchone()[0]
                final_report = json.loads(
                    connection.execute(
                        """
                        SELECT final_report_json
                        FROM native_video_reports
                        WHERE is_current=1
                        """
                    ).fetchone()[0]
                )
            self.assertEqual(current_pointer, original_run_id)
            self.assertNotEqual(
                final_report["scene"]["setting"],
                "HISTORICAL EXTRA SETTING",
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "scripts/audit_native_video_db.py",
                    str(db),
                    "--expected-count",
                    "1",
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout)

    def test_same_960_profile_resume_zero_calls_but_1920_cache_misses(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(root, db, backend=RoleBackend({}), primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025", max_edge=960)
            same = CountingBackend()
            self.assertEqual(run_directory(root, db, backend=same, primary_model=("q", "qr"), review_model=("g", "gr"), resume=True, max_edge=960), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(same.calls, [])
            self.assertEqual(same.pass_calls, 0)

            changed = CountingBackend()
            self.assertEqual(run_directory(root, db, backend=changed, primary_model=("q", "qr"), review_model=("g", "gr"), resume=True, max_edge=1920), [("clip.mp4", "machine_reviewed")])
            self.assertGreater(len(changed.calls), 0)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_attempts").fetchone()[0], 2)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0], 6)

    def test_completed_v3_decoder_cache_resumes_under_whitelisted_v5_hardening(self):
        v3 = "ffmpeg-software-rgb24-tail-pad-map0-nostdin-cache-v3"
        v5 = (
            "ffmpeg-software-rgb24-tail-pad-map0-nostdin-"
            "cachehash-timeout-v5"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            initial = VersionedDecoderBackend(v3, "worker-v4")
            run_directory(
                root,
                db,
                backend=initial,
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )

            hardened = VersionedDecoderBackend(v5, "worker-v8")
            self.assertEqual(
                run_directory(
                    root,
                    db,
                    backend=hardened,
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    resume=True,
                ),
                [("clip.mp4", "machine_reviewed")],
            )
            self.assertEqual(hardened.calls, [])
            self.assertEqual(hardened.pass_calls, 0)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_attempts"
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_runs"
                    ).fetchone()[0],
                    3,
                )

    def test_partial_resume_decodes_only_chunks_with_missing_roles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            subprocess.run(
                [
                    native_video_executables.resolve_media_executable("ffmpeg"),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=64x64:r=1:d=12",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(root / "clip.mp4"),
                ],
                check=True,
            )
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                chunks = connection.execute(
                    """
                    SELECT chunk_id,adjudicator_run_id
                    FROM native_video_chunks
                    ORDER BY chunk_index
                    """
                ).fetchall()
                self.assertEqual(len(chunks), 2)
                missing_chunk_id, missing_run_id = chunks[-1]
                connection.execute(
                    """
                    UPDATE native_video_chunks
                    SET adjudicator_run_id=NULL,status='partial'
                    WHERE chunk_id=?
                    """,
                    (missing_chunk_id,),
                )
                connection.execute(
                    """
                    UPDATE native_video_attempts
                    SET current_adjudicator_run_id=NULL,status='partial'
                    """
                )
                connection.execute(
                    "UPDATE native_video_runs SET status='failed' WHERE run_id=?",
                    (missing_run_id,),
                )

            resumed = CountingBackend()
            with mock.patch(
                "scripts.native_video_mlx_runner.read_video_interval",
                wraps=native_video_mlx_runner.read_video_interval,
            ) as decode:
                result = run_directory(
                    root,
                    db,
                    backend=resumed,
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    source_root_id="archive-2025",
                    resume=True,
                )
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(decode.call_count, 1)
            self.assertEqual(len(resumed.calls), 1)
            self.assertEqual(resumed.calls[0]["role"], "adjudicator")

    def test_unrecognized_decoder_change_starts_new_attempt(self):
        v3 = "ffmpeg-software-rgb24-tail-pad-map0-nostdin-cache-v3"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=VersionedDecoderBackend(v3, "worker-v4"),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )

            changed = VersionedDecoderBackend("unknown-decoder-v6", "worker-v9")
            self.assertEqual(
                run_directory(
                    root,
                    db,
                    backend=changed,
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    resume=True,
                ),
                [("clip.mp4", "machine_reviewed")],
            )
            self.assertEqual(len(changed.calls), 3)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_attempts"
                    ).fetchone()[0],
                    2,
                )

    def test_single_video_cache_miss_probes_and_hashes_source_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            with (
                mock.patch(
                    "scripts.native_video_pipeline.ffprobe",
                    wraps=native_video_pipeline.ffprobe,
                ) as probe,
                mock.patch(
                    "scripts.native_video_pipeline.sha256_file",
                    wraps=native_video_pipeline.sha256_file,
                ) as source_hash,
            ):
                run_directory(
                    root,
                    db,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    source_root_id="archive-2025",
                )
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(source_hash.call_count, 1)

    def test_video_cohort_reuses_precomputed_probe_and_hashes_each_source_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            first = self.make_video(root)
            shutil.copy2(first, root / "clip-2.mp4")
            db = Path(temp) / "out.sqlite"
            with (
                mock.patch(
                    "scripts.native_video_pipeline.ffprobe",
                    wraps=native_video_pipeline.ffprobe,
                ) as probe,
                mock.patch(
                    "scripts.native_video_pipeline.sha256_file",
                    wraps=native_video_pipeline.sha256_file,
                ) as source_hash,
            ):
                run_directory(
                    root,
                    db,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    source_root_id="archive-2025",
                )
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(source_hash.call_count, 2)

    def test_prompt_revision_and_quantization_changes_cache_miss(self):
        cases = (
            ("prompt", lambda connection: connection.execute("UPDATE native_video_attempts SET prompt_sha256='not-whitelisted-prompt'"), {}, {}),
            ("model_revision", lambda connection: None, {"primary_model": ("q", "changed")}, {}),
            ("quantization", lambda connection: None, {"backend": QuantizedBackend("8bit")}, {"backend": QuantizedBackend("4bit")}),
        )
        for _name, mutate, resume_kwargs, initial_kwargs in cases:
            with self.subTest(_name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "input"
                root.mkdir()
                self.make_video(root)
                db = Path(temp) / "out.sqlite"
                initial_backend = initial_kwargs.get("backend", RoleBackend({}))
                run_directory(root, db, backend=initial_backend, primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
                with closing(sqlite3.connect(db)) as connection, connection:
                    before_attempts = connection.execute("SELECT COUNT(*) FROM native_video_attempts").fetchone()[0]
                    before_runs = connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
                    mutate(connection)
                backend = resume_kwargs.pop("backend", CountingBackend())
                primary_model = resume_kwargs.pop("primary_model", ("q", "qr"))
                self.assertEqual(
                    run_directory(root, db, backend=backend, primary_model=primary_model, review_model=("g", "gr"), resume=True),
                    [("clip.mp4", "machine_reviewed")],
                )
                self.assertGreater(len(getattr(backend, "calls", [])), 0)
                with closing(sqlite3.connect(db)) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_attempts").fetchone()[0], before_attempts + 1)
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0], before_runs + 3)

    def test_partial_attempt_with_unlisted_prompt_starts_new_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute(
                    "UPDATE native_video_attempts SET status='partial', prompt_sha256='not-whitelisted-prompt'"
                )
                before_attempts = connection.execute(
                    "SELECT COUNT(*) FROM native_video_attempts"
                ).fetchone()[0]
                before_runs = connection.execute(
                    "SELECT COUNT(*) FROM native_video_runs"
                ).fetchone()[0]

            backend = CountingBackend()
            self.assertEqual(
                run_directory(
                    root,
                    db,
                    backend=backend,
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    source_root_id="archive-2025",
                    resume=True,
                ),
                [("clip.mp4", "machine_reviewed")],
            )
            self.assertEqual(len(backend.calls), 3)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM native_video_attempts").fetchone()[0],
                    before_attempts + 1,
                )
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0],
                    before_runs + 3,
                )

    def test_strict_audit_rejects_schema_valid_tampered_parsed_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(root, db, backend=RoleBackend({"generator": "static", "blind_reviewer": "static", "adjudicator": "static"}), primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection, connection:
                generator_run_id = connection.execute("SELECT generator_run_id FROM native_video_chunks").fetchone()[0]
                current = json.loads(connection.execute("SELECT parsed_output_json FROM native_video_runs WHERE run_id=?", (generator_run_id,)).fetchone()[0])
                tampered = valid_report(1.0, movement="moving")
                tampered["scene"] = current["scene"]
                connection.execute("UPDATE native_video_runs SET parsed_output_json=? WHERE run_id=?", (json.dumps(tampered, ensure_ascii=False), generator_run_id))
            completed = subprocess.run([sys.executable, "scripts/audit_native_video_db.py", str(db)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 2)
            self.assertRegex(completed.stdout, r'"(policy_application_error_count|review_recompute_error_count)": [1-9]')

    def test_strict_audit_rejects_technical_unverified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(root, db, backend=RoleBackend({}), primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("UPDATE native_video_reports SET final_status='unverified'")
            completed = subprocess.run([sys.executable, "scripts/audit_native_video_db.py", str(db)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 2)
            self.assertIn('"technical_unverified_count": 1', completed.stdout)

    def test_strict_audit_rejects_absolute_path_in_historical_ffmpeg_argv(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id, raw_json = connection.execute(
                    """
                    SELECT run_id,raw_output_json
                    FROM native_video_runs
                    ORDER BY run_id
                    LIMIT 1
                    """
                ).fetchone()
                raw = json.loads(raw_json)
                raw["ffmpeg_argv"] = [
                    "ffmpeg.exe",
                    "-nostdin",
                    "-i",
                    r"D:\private\source-video.mp4",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ]
                connection.execute(
                    "UPDATE native_video_runs SET raw_output_json=? WHERE run_id=?",
                    (json.dumps(raw, ensure_ascii=False), run_id),
                )
            completed = self.audit_database(db, expected_count=1)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertEqual(report["ffmpeg_argv_portability_error_count"], 1)

    def test_strict_audit_rejects_newer_unreported_partial_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.row_factory = sqlite3.Row
                cloned = dict(
                    connection.execute(
                        """
                        SELECT *
                        FROM native_video_attempts
                        ORDER BY created_at DESC
                        LIMIT 1
                        """
                    ).fetchone()
                )
                cloned.update(
                    attempt_id="00000000-0000-0000-0000-000000000001",
                    status="partial",
                    current_generator_run_id=None,
                    current_reviewer_run_id=None,
                    current_adjudicator_run_id=None,
                    created_at="9999-01-01T00:00:00+00:00",
                    updated_at="9999-01-01T00:00:00+00:00",
                    finished_at=None,
                    error_json=None,
                )
                columns = list(cloned)
                connection.execute(
                    f"""
                    INSERT INTO native_video_attempts({",".join(columns)})
                    VALUES({",".join("?" for _ in columns)})
                    """,
                    [cloned[column] for column in columns],
                )
            completed = self.audit_database(db, expected_count=1)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertEqual(report["latest_attempt_error_count"], 2)

    def test_strict_audit_rejects_wrong_current_pointer_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(root, db, backend=RoleBackend({}), primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection, connection:
                reviewer_run_id = connection.execute("SELECT reviewer_run_id FROM native_video_chunks").fetchone()[0]
                connection.execute("UPDATE native_video_chunks SET generator_run_id=?", (reviewer_run_id,))
            completed = subprocess.run([sys.executable, "scripts/audit_native_video_db.py", str(db)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 2)
            self.assertIn('"pointer_identity_error_count":', completed.stdout)

    def test_strict_audit_rejects_tampered_report_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute(
                    """
                    UPDATE native_video_reports
                    SET source_sha256='tampered-source',relative_path='tampered.mp4'
                    WHERE is_current=1
                    """
                )
            completed = subprocess.run(
                [sys.executable, "scripts/audit_native_video_db.py", str(db)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertRegex(
                completed.stdout,
                r'"pointer_identity_error_count": [1-9]',
            )

    def test_strict_audit_rejects_duplicate_current_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
                max_edge=960,
            )
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
                max_edge=1920,
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute(
                    "DROP INDEX native_video_reports_one_current_per_clip"
                )
                connection.execute(
                    "UPDATE native_video_reports SET is_current=1"
                )
            completed = subprocess.run(
                [sys.executable, "scripts/audit_native_video_db.py", str(db)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn('"duplicate_current_clip_count": 1', completed.stdout)

    def test_strict_audit_rejects_final_report_not_bound_to_current_adjudicator(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                report = json.loads(
                    connection.execute(
                        """
                        SELECT final_report_json
                        FROM native_video_reports
                        WHERE is_current=1
                        """
                    ).fetchone()[0]
                )
                report["scene"]["setting"] = "historical extra setting"
                connection.execute(
                    """
                    UPDATE native_video_reports
                    SET final_report_json=?
                    WHERE is_current=1
                    """,
                    (json.dumps(report, ensure_ascii=False),),
                )
            completed = subprocess.run(
                [sys.executable, "scripts/audit_native_video_db.py", str(db)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertRegex(
                completed.stdout,
                r'"(policy_application_error_count|review_recompute_error_count)": [1-9]',
            )

    def test_strict_audit_rejects_empty_current_report_set(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "empty.sqlite"
            with closing(sqlite3.connect(db)) as connection:
                native_video_pipeline.create_schema(connection)
                connection.commit()
            completed = subprocess.run(
                [sys.executable, "scripts/audit_native_video_db.py", str(db)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn('"empty_current_report_set": true', completed.stdout)

    def test_strict_audit_reports_old_schema_without_traceback(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "old.sqlite"
            with closing(sqlite3.connect(db)) as connection, connection:
                native_video_pipeline.create_schema(connection)
                connection.execute("DROP TABLE native_video_policy_applications")
                connection.execute(
                    "DROP INDEX native_video_reports_one_current_per_clip"
                )
                connection.execute("DELETE FROM schema_migrations")
            completed = self.audit_database(db)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            self.assertNotIn("Traceback", completed.stderr)
            report = json.loads(completed.stdout)
            self.assertEqual(report["schema_error_count"], 3)

    def test_strict_audit_is_byte_for_byte_read_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            before = db.read_bytes()
            before_mtime_ns = db.stat().st_mtime_ns
            completed = self.audit_database(db, expected_count=1)
            self.assertEqual(completed.returncode, 0, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertTrue(report["read_only_audit"])
            self.assertTrue(report["database_unchanged_during_audit"])
            self.assertEqual(db.read_bytes(), before)
            self.assertEqual(db.stat().st_mtime_ns, before_mtime_ns)
            self.assertFalse(Path(str(db) + "-wal").exists())
            self.assertFalse(Path(str(db) + "-journal").exists())

    def test_strict_audit_rejects_three_roles_with_same_wrong_sample_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            wrong_times = [0.0]
            wrong_plan_sha = sampling_plan_sha256(wrong_times, 1.0)
            with closing(sqlite3.connect(db)) as connection, connection:
                rows = connection.execute(
                    "SELECT run_id,raw_output_json FROM native_video_runs"
                ).fetchall()
                for run_id, raw_text in rows:
                    raw = json.loads(raw_text)
                    raw.update({
                        "sample_count": 1,
                        "sample_times": wrong_times,
                        "sample_fps": 1.0,
                        "sample_plan_sha256": wrong_plan_sha,
                    })
                    connection.execute(
                        """
                        UPDATE native_video_runs
                        SET sample_count=1,sample_times_json=?,sample_fps=1.0,
                            sample_plan_sha256=?,raw_output_json=?
                        WHERE run_id=?
                        """,
                        (
                            json.dumps(wrong_times),
                            wrong_plan_sha,
                            json.dumps(raw),
                            run_id,
                        ),
                    )
            completed = self.audit_database(db)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertGreaterEqual(report["receipt_mismatch_count"], 3)
            self.assertTrue(
                any(
                    "chunk sampling plan" in item
                    for item in report["receipt_mismatch_examples"]
                )
            )

    def test_strict_audit_rejects_raw_receipt_column_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id, raw_text = connection.execute(
                    "SELECT run_id,raw_output_json FROM native_video_runs LIMIT 1"
                ).fetchone()
                raw = json.loads(raw_text)
                raw["sample_width"] = 999
                connection.execute(
                    "UPDATE native_video_runs SET raw_output_json=? WHERE run_id=?",
                    (json.dumps(raw), run_id),
                )
            completed = self.audit_database(db)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertGreater(report["receipt_mismatch_count"], 0)
            self.assertTrue(
                any(
                    "raw receipt sample_width differs" in item
                    for item in report["receipt_mismatch_examples"]
                )
            )

    def test_strict_audit_rejects_duplicate_keys_in_persisted_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                run_id, parsed = connection.execute(
                    """
                    SELECT r.run_id,r.parsed_output_json
                    FROM native_video_chunks c
                    JOIN native_video_runs r ON r.run_id=c.generator_run_id
                    """
                ).fetchone()
                duplicate = '{"summary":"shadow",' + parsed.lstrip()[1:]
                connection.execute(
                    "UPDATE native_video_runs SET parsed_output_json=? WHERE run_id=?",
                    (duplicate, run_id),
                )
            completed = self.audit_database(db)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertGreater(report["parsed_contract_error_count"], 0)
            self.assertGreater(report["review_recompute_error_count"], 0)

    def test_strict_audit_rejects_tampered_chunk_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(
                root,
                db,
                backend=RoleBackend({}),
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="archive-2025",
            )
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute(
                    "UPDATE native_video_chunks SET end_seconds=0.75"
                )
            completed = self.audit_database(db)
            self.assertEqual(completed.returncode, 2, completed.stdout)
            report = json.loads(completed.stdout)
            self.assertGreater(report["chunk_plan_integrity_error_count"], 0)

    def test_worker_response_identity_mismatch_fails_closed(self):
        response = {
            "request_id": "wrong",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
            "wall_time_ms": 1,
        }
        backend = WorkerHarness(json.dumps(response) + "\n")
        result = backend.run_pass([self.request()])
        self.assertEqual(result[0].returncode, 1)
        self.assertIn("identity mismatch", result[0].stderr)

    def test_worker_response_sample_receipt_must_match_decoded_cache(self):
        request = self.request()
        request["expected_sample_receipt"] = {
            "sample_count": 1,
            "sample_times": [0.0],
            "sample_fps": 1.0,
            "sample_plan_sha256": "sample-plan",
            "sample_width": 32,
            "sample_height": 32,
            "sample_pixels_sha256": "a" * 64,
        }
        response = {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
            "wall_time_ms": 1,
            **request["expected_sample_receipt"],
            "sample_pixels_sha256": "b" * 64,
        }
        backend = WorkerHarness(json.dumps(response) + "\n")
        result = backend.run_pass([request])
        self.assertEqual(result[0].returncode, 1)
        self.assertIn("sample_pixels_sha256 mismatch", result[0].stderr)

    def test_persistent_mlx_and_cuda_wires_preserve_dynamic_schema_and_cache(self):
        schema = native_video_pipeline.role_report_json_schema(("f000",))
        request = {
            **self.request(),
            "json_schema": schema,
        }
        response = {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
            "wall_time_ms": 1,
        }

        cuda = WorkerHarness(json.dumps(response) + "\n")
        self.assertEqual(cuda.run_pass([request])[0].returncode, 0)
        cuda_wire = json.loads(cuda.process.stdin.writes[0])
        self.assertEqual(cuda_wire["json_schema"], schema)
        self.assertEqual(cuda_wire["sample_cache_path"], "cache.npy")

        class PipeProcess(FakeProcess):
            def __init__(self):
                super().__init__()
                self.stdout = StringIO(json.dumps(response) + "\n")
                self.stderr = StringIO("")

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

        process = PipeProcess()
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            native_video_backend.subprocess,
            "Popen",
            return_value=process,
        ), mock.patch.dict(
            os.environ,
            {"NATIVE_VIDEO_WORKER_LOG_DIR": temp},
        ):
            mlx = native_video_backend.NativeVideoWorkerBackend(
                cwd=Path(temp), request_timeout_seconds=1,
            )
            self.assertEqual(mlx.run_pass([request])[0].returncode, 0)
        mlx_wire = json.loads(process.stdin.writes[0])
        self.assertEqual(mlx_wire["json_schema"], schema)
        self.assertEqual(mlx_wire["sample_cache_path"], "cache.npy")

    def test_worker_non_object_json_is_a_structured_protocol_failure(self):
        backend = WorkerHarness("[]\n")
        result = backend.run_pass([self.request()])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].returncode, 1)
        self.assertIn("JSON object", result[0].stderr)

    def test_worker_protocol_failure_restarts_and_continues_next_request(self):
        response = {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
            "wall_time_ms": 1,
        }
        backend = WorkerHarness()
        backend._worker_stdout_queue.put("[]\n")
        backend._worker_stdout_queue.put(json.dumps(response) + "\n")
        result = backend.run_pass([self.request(), self.request()])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].returncode, 1)
        self.assertEqual(result[1].returncode, 0)

    def test_worker_oom_restarts_before_next_request(self):
        oom = {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "",
            "stderr": "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 3.7 GiB",
            "returncode": 1,
            "wall_time_ms": 1,
        }
        success = {
            **oom,
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
        }
        backend = WorkerHarness()
        backend._worker_stdout_queue.put(json.dumps(oom) + "\n")
        backend._worker_stdout_queue.put(json.dumps(success) + "\n")
        result = backend.run_pass([self.request(), self.request()])
        self.assertEqual(result[0].returncode, 1)
        self.assertIn("out of memory", result[0].stderr.lower())
        self.assertEqual(result[1].returncode, 0)

    def test_cuda_runner_malformed_request_does_not_exit_worker(self):
        valid_request = {
            **self.request(),
            "model_revision": "rev",
        }
        success_response = {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
            "wall_time_ms": 1,
        }
        stdin = StringIO("[]\n" + json.dumps(valid_request) + "\n")
        stdout = StringIO()
        stderr = StringIO()
        with (
            mock.patch.object(
                native_video_cuda_runner,
                "_load_model",
                return_value=(object(), object()),
            ),
            mock.patch.object(
                native_video_cuda_runner,
                "_request",
                return_value=success_response,
            ),
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(sys, "stderr", stderr),
        ):
            returncode = native_video_cuda_runner.worker_main("model", "rev")
        responses = [
            json.loads(line)
            for line in stdout.getvalue().splitlines()
            if line.strip()
        ]
        self.assertEqual(returncode, 0)
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["returncode"], 1)
        self.assertIn("JSON object", responses[0]["stderr"])
        self.assertEqual(responses[1]["returncode"], 0)

    def test_mlx_runner_malformed_request_does_not_exit_worker(self):
        valid_request = {
            **self.request(),
            "model_revision": "rev",
        }
        success_response = {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "model_revision": "rev",
            "stdout": "{}",
            "stderr": "",
            "returncode": 0,
            "wall_time_ms": 1,
        }
        stdin = StringIO("[]\n" + json.dumps(valid_request) + "\n")
        stdout = StringIO()
        stderr = StringIO()
        with (
            mock.patch.object(
                native_video_mlx_runner,
                "_load_model",
                return_value=(object(), object()),
            ),
            mock.patch.object(
                native_video_mlx_runner,
                "_request",
                return_value=success_response,
            ),
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(sys, "stderr", stderr),
        ):
            returncode = native_video_mlx_runner.worker_main("model", "rev")
        responses = [
            json.loads(line)
            for line in stdout.getvalue().splitlines()
            if line.strip()
        ]
        self.assertEqual(returncode, 0)
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["returncode"], 1)
        self.assertIn("JSON object", responses[0]["stderr"])
        self.assertEqual(responses[1]["returncode"], 0)

    def test_worker_request_limits_require_bound_cache(self):
        request = {
            **self.request(),
            "model_revision": "rev",
        }
        native_video_mlx_runner.validate_worker_request(request)
        for key, value in (
            ("sample_cache_path", ""),
            ("max_tokens", 4097),
            ("max_edge", 1921),
            ("fps", float("nan")),
        ):
            with self.subTest(key), self.assertRaises(ValueError):
                native_video_mlx_runner.validate_worker_request({
                    **request,
                    key: value,
                })

    def test_worker_timeout_restarts_and_returns_structured_failure(self):
        backend = WorkerHarness()
        result = backend.run_pass([self.request()])
        self.assertNotEqual(result[0].returncode, 0)
        self.assertIn("timed out", result[0].stderr)
        self.assertTrue(backend.process.killed)

    def test_worker_stderr_failure_path_returns_tail_and_log_path_only(self):
        with tempfile.TemporaryDirectory() as temp:
            backend = WorkerHarness()
            backend._worker_stderr_path = Path(temp) / "worker.stderr.log"
            backend._worker_stderr_path.write_text("full log line that must not be read\n", encoding="utf-8")
            backend._worker_stderr.append("tail line")
            text = backend._worker_stderr_text()
            self.assertIn("full_log_path=", text)
            self.assertIn("tail line", text)
        self.assertNotIn("full log line that must not be read", text)

    def test_worker_stderr_tail_is_bounded_by_fixed_chunks(self):
        content = "x" * (
            native_video_backend.WORKER_STREAM_CHUNK_CHARS * 5
        )
        tail: deque[str] = deque(maxlen=2)
        full_log = StringIO()
        native_video_backend._drain_text_stream(
            StringIO(content),
            tail,
            log=full_log,
        )
        self.assertEqual(full_log.getvalue(), content)
        self.assertLessEqual(
            len("".join(tail)),
            native_video_backend.WORKER_STREAM_CHUNK_CHARS * 2,
        )

    def test_cache_attempt_id_traversal_is_rejected_without_deleting_sibling(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "out.sqlite"
            victim = Path(temp) / "victim"
            victim.mkdir()
            sentinel = victim / "DO_NOT_DELETE.txt"
            sentinel.write_text("keep", encoding="utf-8")
            with closing(sqlite3.connect(db)) as connection:
                connection.execute("CREATE TABLE marker(value TEXT)")
                connection.commit()
                with self.assertRaisesRegex(ValueError, "canonical UUID"):
                    native_video_pipeline._prepare_sample_caches(
                        connection,
                        attempt_id=r"..\victim",
                        path=Path(temp) / "unused.mp4",
                        identity=object(),
                        chunks=[],
                        config=object(),
                    )
            self.assertTrue(victim.is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    def test_sample_cache_is_removed_when_publish_raises(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            with (
                mock.patch(
                    "scripts.native_video_pipeline._publish_report",
                    side_effect=RuntimeError("synthetic publish failure"),
                ),
                self.assertRaisesRegex(RuntimeError, "synthetic publish failure"),
            ):
                run_directory(
                    root,
                    db,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    source_root_id="archive-2025",
                )
            cache_root = Path(temp) / ".native-video-cache"
            self.assertFalse(cache_root.exists() and any(cache_root.iterdir()))

    def test_sample_cache_rejects_pixel_tampering(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "chunk.rgb24.npy"
            memory = native_video_mlx_runner.MemoryVideo(
                frames=np.zeros((1, 3, 2, 2), dtype=np.uint8),
                sample_times=(0.0,),
                source_fps=1.0,
                sample_fps=1.0,
                start_seconds=0.0,
                end_seconds=1.0,
                decoder="test",
            )
            native_video_mlx_runner.write_memory_video_cache(memory, cache)
            loaded = native_video_mlx_runner.read_memory_video_cache(cache)
            self.assertEqual(loaded.frames.shape, (1, 3, 2, 2))
            tampered = np.load(cache, allow_pickle=False)
            tampered[0, 0, 0, 0] = 1
            with cache.open("wb") as handle:
                np.save(handle, tampered, allow_pickle=False)
            with self.assertRaisesRegex(ValueError, "pixel hash"):
                native_video_mlx_runner.read_memory_video_cache(cache)

    def test_decoder_enforces_limits_without_spawning_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "clip.mp4"
            video.write_bytes(b"local-test-video")
            with (
                mock.patch.object(
                    native_video_mlx_runner,
                    "_probe_video_metadata",
                    return_value=(100, 30.0, 32, 32, 100.0),
                ),
                mock.patch.object(
                    native_video_mlx_runner.subprocess,
                    "run",
                ) as ffmpeg,
            ):
                with self.assertRaisesRegex(ValueError, "32-frame"):
                    native_video_mlx_runner.read_video_interval(
                        video,
                        start_seconds=0.0,
                        end_seconds=10.0,
                        fps=4.0,
                        max_edge=64,
                    )
                with self.assertRaisesRegex(ValueError, "max_edge"):
                    native_video_mlx_runner.read_video_interval(
                        video,
                        start_seconds=0.0,
                        end_seconds=1.0,
                        fps=1.0,
                        max_edge=1921,
                    )
                with self.assertRaisesRegex(ValueError, "invalid interval"):
                    native_video_mlx_runner.read_video_interval(
                        video,
                        start_seconds=0.0,
                        end_seconds=1.0,
                        fps=float("nan"),
                        max_edge=64,
                    )
            ffmpeg.assert_not_called()

    def test_mlx_request_uses_bound_cache_without_redecoding_source(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "chunk.rgb24.npy"
            memory = native_video_mlx_runner.MemoryVideo(
                frames=np.zeros((1, 3, 2, 2), dtype=np.uint8),
                sample_times=(0.0,),
                source_fps=1.0,
                sample_fps=1.0,
                start_seconds=0.0,
                end_seconds=1.0,
                decoder="test-decoder",
                decode_ms=123,
            )
            native_video_mlx_runner.write_memory_video_cache(
                memory,
                cache,
                source_sha256="a" * 64,
                clip_id="clip",
                chunk_id="chunk",
                segment_plan_sha256="b" * 64,
                requested_fps=1.0,
            )
            request = {
                "request_id": "request",
                "clip_id": "clip",
                "chunk_id": "chunk",
                "role": "generator",
                "source_sha256": "a" * 64,
                "segment_plan_sha256": "b" * 64,
                "model_id": "model",
                "model_revision": "revision",
                "video_path": "must-not-be-opened.mp4",
                "start_seconds": 0.0,
                "end_seconds": 1.0,
                "fps": 1.0,
                "max_edge": 64,
                "prompt": "{}",
                "max_tokens": 1,
                "sample_cache_path": str(cache),
            }
            with (
                mock.patch.object(
                    native_video_mlx_runner,
                    "read_video_interval",
                    side_effect=AssertionError("source was re-decoded"),
                ),
                mock.patch.object(
                    native_video_mlx_runner,
                    "read_video_samples",
                    side_effect=AssertionError("source was re-decoded"),
                ),
                mock.patch.object(
                    native_video_mlx_runner,
                    "generate_memory_video",
                    return_value="{}",
                ),
            ):
                response = native_video_mlx_runner._request(
                    object(),
                    object(),
                    request,
                )
            self.assertEqual(response["returncode"], 0)
            self.assertEqual(response["decode_ms"], 123)
            self.assertEqual(
                response["sample_pixels_sha256"],
                native_video_mlx_runner.sample_pixels_sha256(memory.frames),
            )

    def test_sample_cache_identity_and_shape_are_bounded(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "chunk.rgb24.npy"
            memory = native_video_mlx_runner.MemoryVideo(
                frames=np.zeros((1, 3, 2, 2), dtype=np.uint8),
                sample_times=(0.0,),
                source_fps=1.0,
                sample_fps=1.0,
                start_seconds=0.0,
                end_seconds=1.0,
                decoder="test",
            )
            native_video_mlx_runner.write_memory_video_cache(
                memory,
                cache,
                source_sha256="a" * 64,
                clip_id="clip",
                chunk_id="chunk",
                segment_plan_sha256="b" * 64,
                requested_fps=1.0,
            )
            with self.assertRaisesRegex(ValueError, "source_sha256"):
                native_video_mlx_runner.read_memory_video_cache(
                    cache,
                    source_sha256="c" * 64,
                )
            metadata_path = cache.with_suffix(cache.suffix + ".json")
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata["shape"] = [33, 3, 2, 2]
            metadata_path.write_text(
                json.dumps(metadata),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "shape"):
                native_video_mlx_runner.read_memory_video_cache(cache)

    def test_qwen_benchmark_uses_bound_cache(self):
        import numpy as np

        class BenchmarkBackend:
            def __init__(self):
                self.requests = []

            def run_pass(self, requests):
                self.requests.extend(requests)
                results = []
                for request in requests:
                    memory = native_video_mlx_runner.read_memory_video_cache(
                        request["sample_cache_path"],
                        source_sha256=request["source_sha256"],
                        clip_id=request["clip_id"],
                        chunk_id=request["chunk_id"],
                        segment_plan_sha256=request["segment_plan_sha256"],
                        start_seconds=request["start_seconds"],
                        end_seconds=request["end_seconds"],
                        requested_fps=request["fps"],
                        max_edge=request["max_edge"],
                    )
                    self.assert_memory(memory)
                    results.append(
                        BackendResult(
                            json.dumps(valid_report_for_request(request)),
                            "",
                            0,
                            1,
                        )
                    )
                return results

            @staticmethod
            def assert_memory(memory):
                if memory.frames.shape != (2, 3, 64, 64):
                    raise AssertionError(memory.frames.shape)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            video = root / "clip.mp4"
            video.write_bytes(b"local-test-video")
            output = Path(temp) / "benchmark.json"
            fingerprint = native_video_pipeline._source_fingerprint(video)
            memory = native_video_mlx_runner.MemoryVideo(
                frames=np.zeros((2, 3, 64, 64), dtype=np.uint8),
                sample_times=(0.0, 0.5),
                source_fps=1.0,
                sample_fps=2.0,
                start_seconds=0.0,
                end_seconds=1.0,
                decoder="test-decoder",
            )
            backend = BenchmarkBackend()
            argv = [
                "benchmark_qwen_stage.py",
                "--input",
                str(root),
                "--output-json",
                str(output),
                "--revision",
                "revision",
                "--max-videos",
                "1",
                "--max-edge",
                "64",
                "--max-cache-bytes",
                "1048576",
            ]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(
                    benchmark_qwen_stage,
                    "_stable_ffprobe",
                    return_value=(
                        {"duration_seconds": 1.0},
                        fingerprint,
                    ),
                ),
                mock.patch.object(
                    benchmark_qwen_stage,
                    "read_video_interval",
                    return_value=memory,
                ),
                mock.patch.object(
                    benchmark_qwen_stage,
                    "NativeVideoCudaWorkerBackend",
                    return_value=backend,
                ),
            ):
                self.assertEqual(benchmark_qwen_stage.main(), 0)
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(payload["all_success"])
            self.assertEqual(len(backend.requests), 1)
            self.assertEqual(
                len(backend.requests[0]["segment_plan_sha256"]),
                64,
            )

    def test_qwen_benchmark_cache_limit_fails_before_decode(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            video = root / "clip.mp4"
            video.write_bytes(b"local-test-video")
            output = Path(temp) / "benchmark.json"
            fingerprint = native_video_pipeline._source_fingerprint(video)
            argv = [
                "benchmark_qwen_stage.py",
                "--input",
                str(root),
                "--output-json",
                str(output),
                "--revision",
                "revision",
                "--max-videos",
                "1",
                "--max-edge",
                "64",
                "--max-cache-bytes",
                "1",
            ]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(
                    benchmark_qwen_stage,
                    "_stable_ffprobe",
                    return_value=(
                        {"duration_seconds": 1.0},
                        fingerprint,
                    ),
                ),
                mock.patch.object(
                    benchmark_qwen_stage,
                    "read_video_interval",
                ) as decode,
                self.assertRaisesRegex(ValueError, "cache estimate"),
            ):
                benchmark_qwen_stage.main()
            decode.assert_not_called()
            self.assertFalse(output.exists())

    def test_backend_pass_cardinality_mismatch_fails_every_request(self):
        class ShortBackend:
            def run_pass(self, requests):
                return [BackendResult("", "", 0, 1)]

        results = native_video_pipeline._execute_pass(
            ShortBackend(),
            [{"request_id": "one"}, {"request_id": "two"}],
        )
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.returncode for result in results))
        self.assertTrue(
            all("response count mismatch" in result.stderr for result in results)
        )

    def test_cache_root_link_is_rejected_before_directory_creation(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "out.sqlite"
            with closing(sqlite3.connect(db)) as connection:
                connection.execute("CREATE TABLE marker(value TEXT)")
                connection.commit()
                with (
                    mock.patch.object(
                        native_video_pipeline,
                        "_path_is_link",
                        side_effect=lambda path: path.name == ".native-video-cache",
                    ),
                    self.assertRaisesRegex(RuntimeError, "root must not be"),
                ):
                    native_video_pipeline._sample_cache_dir(
                        connection,
                        "00000000-0000-0000-0000-000000000001",
                    )

    def test_offline_environment_overrides_conflicting_parent_values(self):
        with mock.patch.dict(
            os.environ,
            {
                "ANTHROPIC_AUTH_TOKEN": "must-not-reach-worker",
                "ANTHROPIC_BASE_URL": "https://example.invalid",
                "DEEPSEEK_API_KEY": "must-not-reach-worker",
                "HF_TOKEN": "must-not-reach-worker",
                "HF_HUB_OFFLINE": "0",
                "TRANSFORMERS_OFFLINE": "0",
                "HF_HUB_DISABLE_TELEMETRY": "0",
            },
        ):
            environment = native_video_cuda_backend._runtime_env()
        self.assertEqual(environment["HF_HUB_OFFLINE"], "1")
        self.assertEqual(environment["TRANSFORMERS_OFFLINE"], "1")
        self.assertEqual(environment["HF_DATASETS_OFFLINE"], "1")
        self.assertEqual(environment["HF_HUB_DISABLE_TELEMETRY"], "1")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", environment)
        self.assertNotIn("ANTHROPIC_BASE_URL", environment)
        self.assertNotIn("DEEPSEEK_API_KEY", environment)
        self.assertNotIn("HF_TOKEN", environment)

    def test_bounded_cache_cohort_splits_by_video_and_bytes(self):
        paths = [(Path(f"clip-{index}.mp4"), [{"start_seconds": 0.0, "end_seconds": 1.0}]) for index in range(3)]
        self.assertEqual([[p.name for p in group] for group in _cohort_paths(paths, fps=1.0, max_edge=10, max_videos=2, max_cache_bytes=1000)], [["clip-0.mp4", "clip-1.mp4"], ["clip-2.mp4"]])
        self.assertEqual([[p.name for p in group] for group in _cohort_paths(paths, fps=1.0, max_edge=10, max_videos=10, max_cache_bytes=500)], [["clip-0.mp4"], ["clip-1.mp4"], ["clip-2.mp4"]])

    def test_directory_discovery_rejects_empty_and_unbounded_roots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            db = Path(temp) / "out.sqlite"
            with self.assertRaisesRegex(ValueError, "no supported video"):
                run_directory(
                    root,
                    db,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                )
            (root / "a.mp4").write_bytes(b"not decoded")
            (root / "b.mp4").write_bytes(b"not decoded")
            with self.assertRaisesRegex(ValueError, "hard discovery limit"):
                run_directory(
                    root,
                    db,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    max_discovered_videos=1,
                )
            with self.assertRaisesRegex(ValueError, "cannot exceed"):
                run_directory(
                    root,
                    db,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    max_videos=2,
                    max_discovered_videos=1,
                )

    def test_formal_database_directory_check_is_case_insensitive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            output = Path(temp) / "Semantic_Databases" / "out.sqlite"
            with self.assertRaisesRegex(ValueError, "formal semantic_databases"):
                run_directory(
                    root,
                    output,
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                )

    def test_multi_video_path_validates_max_edge_before_decode(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            (root / "a.mp4").write_bytes(b"not decoded")
            (root / "b.mp4").write_bytes(b"not decoded")
            with self.assertRaisesRegex(ValueError, "max_edge"):
                run_directory(
                    root,
                    Path(temp) / "out.sqlite",
                    backend=RoleBackend({}),
                    primary_model=("q", "qr"),
                    review_model=("g", "gr"),
                    max_edge=1921,
                )

    def test_ffprobe_timeout_is_bounded_and_structured(self):
        timeout = subprocess.TimeoutExpired(["ffprobe"], 1)
        with mock.patch(
            "scripts.native_video_pipeline.subprocess.run",
            side_effect=timeout,
        ):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                native_video_pipeline.ffprobe(
                    Path("clip.mp4"),
                    timeout_seconds=1,
                )

    def test_generated_source_root_id_is_not_leaf_name(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "DJI_001"
            root.mkdir()
            self.make_video(root)
            db = Path(temp) / "out.sqlite"
            first = RoleBackend({})
            run_directory(root, db, backend=first, primary_model=("q", "qr"), review_model=("g", "gr"))
            with closing(sqlite3.connect(db)) as connection:
                root_id = connection.execute("SELECT source_root_id FROM source_roots").fetchone()[0]
            self.assertNotEqual(root_id, "DJI_001")
            self.assertGreaterEqual(len(root_id), 32)
            second = CountingBackend()
            self.assertEqual(run_directory(root, db, backend=second, primary_model=("q", "qr"), review_model=("g", "gr"), resume=True), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(second.calls, [])

    def test_existing_root_mapping_is_reused_and_missing_moved_root_id_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "DJI_001"
            root.mkdir()
            media = self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(root, db, backend=RoleBackend({}), primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="DJI_001")
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("SELECT source_root_id FROM source_roots").fetchone()[0], "DJI_001")

            same_root_backend = CountingBackend()
            self.assertEqual(run_directory(root, db, backend=same_root_backend, primary_model=("q", "qr"), review_model=("g", "gr"), resume=True), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(same_root_backend.calls, [])

            moved = Path(temp) / "moved" / "DJI_001"
            moved.mkdir(parents=True)
            shutil.copy2(media, moved / "clip.mp4")
            with self.assertRaisesRegex(ValueError, "source_root_id is required"):
                run_directory(moved, db, backend=CountingBackend(), primary_model=("q", "qr"), review_model=("g", "gr"), resume=True)
            remap_backend = CountingBackend()
            self.assertEqual(run_directory(moved, db, backend=remap_backend, primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="DJI_001", resume=True), [("clip.mp4", "machine_reviewed")])
            self.assertEqual(remap_backend.calls, [])

    def test_ffmpeg_argv_does_not_persist_absolute_media_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = self.make_video(root)
            db = Path(temp) / "out.sqlite"
            run_directory(root, db, backend=RoleBackend({}), primary_model=("q", "qr"), review_model=("g", "gr"), source_root_id="archive-2025")
            with closing(sqlite3.connect(db)) as connection:
                raw = json.loads(connection.execute("SELECT raw_output_json FROM native_video_runs LIMIT 1").fetchone()[0])
            self.assertIn("{source_root}/clip.mp4", raw["ffmpeg_argv"])
            self.assertNotIn(str(media), raw["ffmpeg_argv"])
            portable = native_video_pipeline._portable_ffmpeg_argv(
                (
                    r"C:\trusted-tools\ffmpeg.exe",
                    "-i",
                    str(media),
                    "-f",
                    "rawvideo",
                    "-",
                ),
                "clip.mp4",
            )
            self.assertEqual(portable[0], "ffmpeg.exe")
            self.assertIn("{source_root}/clip.mp4", portable)
            self.assertNotIn(str(media), portable)

    def test_media_executable_override_must_be_absolute_and_existing(self):
        with mock.patch.dict(
            os.environ,
            {"NATIVE_VIDEO_FFMPEG_PATH": "relative-ffmpeg.exe"},
        ):
            with self.assertRaisesRegex(ValueError, "must be an absolute path"):
                native_video_executables.resolve_media_executable("ffmpeg")
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp).resolve() / "ffmpeg.exe"
            executable.write_bytes(b"test")
            with mock.patch.dict(
                os.environ,
                {"NATIVE_VIDEO_FFMPEG_PATH": str(executable)},
            ):
                self.assertEqual(
                    native_video_executables.resolve_media_executable("ffmpeg"),
                    str(executable.resolve()),
                )

    @staticmethod
    def request():
        return {
            "request_id": "req",
            "clip_id": "clip",
            "chunk_id": "chunk",
            "role": "generator",
            "source_sha256": "sha",
            "segment_plan_sha256": "plan",
            "model_id": "model",
            "revision": "rev",
            "video_path": "clip.mp4",
            "start_seconds": 0.0,
            "end_seconds": 1.0,
            "fps": 1.0,
            "max_edge": 64,
            "max_tokens": 1,
            "prompt": "{}",
            "sample_cache_path": "cache.npy",
        }


if __name__ == "__main__":
    unittest.main()
