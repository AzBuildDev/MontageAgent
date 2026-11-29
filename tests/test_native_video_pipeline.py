import json
import math
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.native_video_executables import resolve_media_executable
from scripts.native_video_pipeline import (
    CORRECTIVE_INFERENCE_VERSION,
    MAX_CORRECTIVE_INFERENCE_ATTEMPTS,
    corrective_prompt_for_report,
    prompt_for_adjudication,
    prompt_for_report,
    run_directory,
    sampling_plan_sha256,
)
from tests.native_video_claim_fixtures import valid_report_for_request, valid_role_report


class FakeResult:
    returncode = 0
    stderr = ""
    wall_time_ms = 1

    def __init__(self, stdout, start_seconds=0.0, end_seconds=1.0, fps=1.0):
        self.stdout = stdout
        duration = float(end_seconds) - float(start_seconds)
        self.sample_count = max(1, int(math.ceil(duration * fps - 1e-9)))
        self.sample_times = tuple(
            min(float(end_seconds) - 1e-9, float(start_seconds) + index / fps)
            for index in range(self.sample_count)
        )
        self.sample_fps = self.sample_count / duration
        self.sample_plan_sha256 = sampling_plan_sha256(self.sample_times, self.sample_fps)
        self.sample_width = 64
        self.sample_height = 64
        self.sample_pixels_sha256 = "0" * 64
        self.decoder = "test-decoder"


class FakeBackend:
    def __init__(self, report):
        self.report = report
        self.prompts = []

    def run(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        return FakeResult(
            json.dumps(valid_report_for_request(kwargs), ensure_ascii=False),
            kwargs["start_seconds"],
            kwargs["end_seconds"],
            kwargs["fps"],
        )


class CorrectiveBackend:
    def __init__(self, *, always_invalid: bool = False, invalid_field: str = "summary"):
        self.prompts = []
        self.always_invalid = always_invalid
        self.invalid_field = invalid_field

    def run(self, **kwargs):
        prompt = str(kwargs["prompt"])
        self.prompts.append(prompt)
        report = valid_report_for_request(kwargs)
        if self.always_invalid or (
            kwargs["role"] in {"generator", "blind_reviewer"}
            and "CORRECTIVE_INFERENCE_VERSION=" not in prompt
        ):
            if self.invalid_field == "uncertainties":
                report["uncertainties"] = ["silent audio"]
            else:
                report[self.invalid_field] = "Audio not reviewed for this interval."
        return FakeResult(
            json.dumps(report, ensure_ascii=False),
            kwargs["start_seconds"],
            kwargs["end_seconds"],
            kwargs["fps"],
        )


class CanonicalizationBackend:
    def __init__(self):
        self.prompts = []

    def run(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        report = valid_report_for_request(kwargs)
        duration = float(kwargs["end_seconds"]) - float(kwargs["start_seconds"])
        if kwargs["role"] == "generator":
            report["uncertainties"] = [
                "No audio content reviewed for potential ambient sounds or narration."
            ]
            report["temporal_segments"][0]["end_seconds"] = duration - 0.1
        elif kwargs["role"] == "blind_reviewer":
            report["frame_reads"] = list(reversed(report["frame_reads"]))
            report["claim_evidence"]["people_presence"] = [0]
            report["claim_evidence"]["camera_motion"] = [0]
        return FakeResult(
            json.dumps(report, ensure_ascii=False),
            kwargs["start_seconds"],
            kwargs["end_seconds"],
            kwargs["fps"],
        )


def valid_report(duration):
    return valid_role_report(duration)


class NativeVideoPipelineTests(unittest.TestCase):
    def test_blind_prompt_does_not_contain_generator_report(self):
        manifest = [{"frame_id": "f000", "sample_index": 0, "local_seconds": 0.0, "source_seconds": 0.0}]
        prompt = prompt_for_report(10.0, sample_manifest=manifest, canvas_layout="full_frame")
        self.assertNotIn("REPORT_A", prompt)
        self.assertNotIn("generator output", prompt.lower())

    def test_adjudicator_prompt_contains_both_reports_only_after_both_exist(self):
        a = valid_report(10.0)
        b = valid_report(10.0)
        manifest = [{"frame_id": "f000", "sample_index": 0, "local_seconds": 0.0, "source_seconds": 0.0}]
        prompt = prompt_for_adjudication(10.0, a, b, [], sample_manifest=manifest, canvas_layout="full_frame")
        self.assertIn("REPORT_A=", prompt)
        self.assertIn("REPORT_B=", prompt)

    def test_corrective_inference_records_failed_provenance_and_strict_current_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run([
                resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1",
                "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media),
            ], check=True)
            output = Path(temp) / "out" / "native.sqlite"
            backend = CorrectiveBackend()
            result = run_directory(
                root,
                output,
                backend=backend,
                primary_model=("a", "ra"),
                review_model=("b", "rb"),
            )
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(len(backend.prompts), 5)
            self.assertTrue(all(
                prompt.count("CORRECTIVE_INFERENCE_VERSION=") <= 1
                for prompt in backend.prompts
            ))
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                failed = connection.execute(
                    "SELECT role,status,error_json FROM native_video_runs WHERE status='failed' ORDER BY rowid"
                ).fetchall()
                self.assertEqual([row["role"] for row in failed], ["generator", "blind_reviewer"])
                current = connection.execute(
                    """
                    SELECT r.role,r.status,r.runtime_config_json,p.previous_run_id
                    FROM native_video_runs r
                    JOIN (
                        SELECT role,run_id,
                               json_extract(runtime_config_json,'$.corrective_inference.previous_run_id') AS previous_run_id
                        FROM native_video_runs WHERE status='parsed'
                    ) p ON p.run_id=r.run_id
                    WHERE r.status='parsed' AND r.role IN ('generator','blind_reviewer')
                    ORDER BY r.role
                    """
                ).fetchall()
                self.assertEqual(len(current), 2)
                for row in current:
                    provenance = json.loads(row["runtime_config_json"])["corrective_inference"]
                    self.assertEqual(provenance["version"], CORRECTIVE_INFERENCE_VERSION)
                    self.assertEqual(provenance["attempt"], 1)
                    failed_row = connection.execute(
                        "SELECT status,parsed_output_json FROM native_video_runs WHERE run_id=?",
                        (provenance["previous_run_id"],),
                    ).fetchone()
                    self.assertEqual(failed_row["status"], "failed")
                    self.assertIsNone(failed_row["parsed_output_json"])
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0],
                    "ok",
                )

    def test_real_failure_shapes_canonicalize_and_strict_audit_recomputes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run([
                resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1",
                "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media),
            ], check=True)
            output = Path(temp) / "out" / "native.sqlite"
            backend = CanonicalizationBackend()
            result = run_directory(
                root,
                output,
                backend=backend,
                primary_model=("a", "ra"),
                review_model=("b", "rb"),
            )
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(len(backend.prompts), 3)
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(
                    "SELECT role,status,runtime_config_json FROM native_video_runs WHERE status='parsed' ORDER BY role"
                ).fetchall()
                operations = {
                    row["role"]: json.loads(row["runtime_config_json"])[
                        "canonicalization"
                    ]["operations"]
                    for row in rows
                    if "canonicalization" in json.loads(row["runtime_config_json"])
                }
                self.assertIn(
                    "uncertainties:drop_audio_only_assertions",
                    operations["generator"],
                )
                self.assertIn(
                    "temporal_segments:last_end_to_exact_duration",
                    operations["generator"],
                )
                self.assertIn(
                    "frame_reads:position_rebind_to_manifest",
                    operations["blind_reviewer"],
                )
                self.assertIn(
                    "claim_evidence.people_presence:all_samples_for_absent_static",
                    operations["blind_reviewer"],
                )
                self.assertIn(
                    "claim_evidence.camera_motion:all_samples_for_absent_static",
                    operations["blind_reviewer"],
                )
            audit = subprocess.run(
                [str(Path(".venv/python.exe")), "scripts/audit_native_video_db.py", str(output), "--database-only"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
            audit_payload = json.loads(audit.stdout)
            self.assertEqual(audit_payload["integrity_check"], "ok")
            self.assertTrue(audit_payload["database_unchanged_during_audit"])
            self.assertEqual(audit_payload["parsed_contract_error_count"], 0)
            self.assertEqual(audit_payload["review_recompute_error_count"], 0)

    def test_corrective_inference_is_bounded_and_does_not_promote_invalid_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run([
                resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1",
                "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media),
            ], check=True)
            output = Path(temp) / "out" / "native.sqlite"
            backend = CorrectiveBackend(always_invalid=True)
            result = run_directory(
                root,
                output,
                backend=backend,
                primary_model=("a", "ra"),
                review_model=("b", "rb"),
            )
            self.assertEqual(result, [("clip.mp4", "unverified")])
            # Each independent role gets one original request plus exactly the
            # bounded number of corrective requests; no adjudicator can run
            # without two valid role reports.
            self.assertEqual(len(backend.prompts), 2 * (1 + MAX_CORRECTIVE_INFERENCE_ATTEMPTS))
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0],
                    2 * (1 + MAX_CORRECTIVE_INFERENCE_ATTEMPTS),
                )
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM native_video_runs WHERE status='parsed'").fetchone()[0],
                    0,
                )

    def test_corrective_prompt_is_deterministic_and_bounded_to_failed_fields(self):
        base = "BASE-PROMPT"
        previous = json.dumps({
            "uncertainties": ["Audio not reviewed."],
            "summary": "this field must not be copied into a compact audio correction",
        })
        errors = ("uncertainties[0] contains an unsupported audio assertion",)
        first = corrective_prompt_for_report(base, previous, errors, attempt=1)
        second = corrective_prompt_for_report(base, previous, errors, attempt=1)
        self.assertEqual(first, second)
        self.assertIn(CORRECTIVE_INFERENCE_VERSION, first)
        self.assertIn(errors[0], first)
        self.assertIn("Audio not reviewed.", first)
        self.assertNotIn("this field must not be copied", first)
        self.assertNotIn("PREVIOUS_RAW_OUTPUT_BEGIN", first)
        huge = "x" * 100_000
        bounded = corrective_prompt_for_report(
            base,
            json.dumps({"uncertainties": [huge]}),
            errors,
            attempt=1,
        )
        self.assertLess(len(bounded), 20_000)

    def test_oom_result_is_classified_and_never_retried(self):
        class OomBackend:
            def __init__(self):
                self.prompts = []

            def run(self, **kwargs):
                self.prompts.append(kwargs["prompt"])
                result = FakeResult("", kwargs["start_seconds"], kwargs["end_seconds"], kwargs["fps"])
                result.returncode = 1
                result.stderr = "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 3.7 GiB"
                return result

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run([
                resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1",
                "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media),
            ], check=True)
            output = Path(temp) / "out" / "native.sqlite"
            backend = OomBackend()
            result = run_directory(
                root,
                output,
                backend=backend,
                primary_model=("a", "ra"),
                review_model=("b", "rb"),
            )
            self.assertEqual(result, [("clip.mp4", "unverified")])
            self.assertEqual(len(backend.prompts), 2)
            with closing(sqlite3.connect(output)) as connection:
                errors = [
                    row[0]
                    for row in connection.execute(
                        "SELECT error_json FROM native_video_runs WHERE error_json LIKE '%inference_oom%'"
                    )
                ]
                self.assertEqual(len(errors), 2)

    def test_run_directory_writes_sqlite_and_never_creates_frame_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "input"
            root.mkdir()
            media = root / "clip.mp4"
            subprocess.run([resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media)], check=True)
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
            subprocess.run([resolve_media_executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=2:d=1", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(media)], check=True)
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
