from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
import unittest

from scripts.native_video_contract import Conflict, SCHEMA_VERSION
from scripts.native_video_executables import resolve_media_executable
from scripts.native_video_pipeline import (
    DEFAULT_REVIEW_MODE,
    REVIEW_MODES,
    _chunk_needs_adjudication,
    normalize_review_mode,
    run_directory,
)
from tests.native_video_claim_fixtures import valid_report_for_request
from tests.test_native_video_pipeline import FakeResult


ROOT = Path(__file__).resolve().parents[1]


class ReviewModeBackend:
    def __init__(self, *, conflict: bool = False) -> None:
        self.conflict = conflict
        self.calls: list[dict[str, object]] = []

    def run(self, **kwargs):
        self.calls.append(dict(kwargs))
        report = valid_report_for_request(kwargs)
        if self.conflict and kwargs["role"] == "blind_reviewer":
            # Keep the closed claim internally consistent while introducing a
            # real A/B soft conflict.  The adjudicator result is persisted but
            # must not become the final fact vote.
            report["claims"]["day_night"] = "night"
            report["scene"]["day_night"] = "night"
        return FakeResult(
            json.dumps(report, ensure_ascii=False),
            kwargs["start_seconds"],
            kwargs["end_seconds"],
            kwargs["fps"],
        )


class NativeVideoReviewModeTests(unittest.TestCase):
    def _media_root(self, directory: Path) -> Path:
        root = directory / "input"
        root.mkdir()
        media = root / "clip.mp4"
        subprocess.run(
            [
                resolve_media_executable("ffmpeg"),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x64:r=2:d=1",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(media),
            ],
            check=True,
        )
        return root

    def _run(self, mode: str, directory: Path, *, conflict: bool = False):
        root = self._media_root(directory)
        output = directory / "out.sqlite"
        backend = ReviewModeBackend(conflict=conflict)
        result = run_directory(
            root,
            output,
            backend=backend,
            primary_model=("q", "qr"),
            review_model=("g", "gr"),
            review_mode=mode,
        )
        return result, backend, output

    def test_mode_enum_is_strict_and_new_entry_point_defaults_standard(self) -> None:
        self.assertEqual(DEFAULT_REVIEW_MODE, "standard")
        self.assertEqual(REVIEW_MODES, ("fast", "standard", "conflict_review"))
        for mode in REVIEW_MODES:
            self.assertEqual(normalize_review_mode(mode), mode)
        with self.assertRaises(ValueError):
            normalize_review_mode("legacy_full")
        with self.assertRaises(ValueError):
            normalize_review_mode("third_vote")

    def test_fast_calls_only_generator_and_records_unverified_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result, backend, output = self._run("fast", Path(temp))
            self.assertEqual(result, [("clip.mp4", "unverified")])
            self.assertEqual([call["role"] for call in backend.calls], ["generator"])
            with closing(sqlite3.connect(output)) as connection:
                roles = connection.execute(
                    "SELECT role FROM native_video_runs"
                ).fetchall()
                self.assertEqual(roles, [("generator",)])
                runtime = json.loads(
                    connection.execute(
                        "SELECT runtime_config_json FROM native_video_runs"
                    ).fetchone()[0]
                )
                self.assertEqual(runtime["review_mode"], "fast")
                # Fast mode is recall-only, not an incomplete execution.  The
                # generator-only attempt must be completed so v9 can consume
                # it while the semantic report remains unverified.
                self.assertEqual(
                    connection.execute(
                        "SELECT status FROM native_video_attempts"
                    ).fetchone()[0],
                    "completed",
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT final_status FROM native_video_reports WHERE is_current=1"
                    ).fetchone()[0],
                    "unverified",
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT current_reviewer_run_id,current_adjudicator_run_id "
                        "FROM native_video_attempts"
                    ).fetchone(),
                    (None, None),
                )

    def test_two_role_modes_reject_identical_model_identity_before_output_creation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            root = self._media_root(directory)
            output = directory / "must-not-be-created.sqlite"
            backend = ReviewModeBackend()
            with self.assertRaisesRegex(ValueError, "different primary and review"):
                run_directory(
                    root,
                    output,
                    backend=backend,
                    primary_model=("same", "revision"),
                    review_model=("same", "revision"),
                    review_mode="standard",
                )
            self.assertEqual(backend.calls, [])
            self.assertFalse(output.exists())

    def test_standard_is_two_role_review_without_adjudicator(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result, backend, output = self._run("standard", Path(temp))
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(
                [call["role"] for call in backend.calls],
                ["generator", "blind_reviewer"],
            )
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_runs WHERE role='adjudicator'"
                    ).fetchone()[0],
                    0,
                )

    def test_conflict_review_adjudicates_only_real_conflict_and_preserves_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result, backend, output = self._run(
                "conflict_review",
                Path(temp),
                conflict=True,
            )
            self.assertEqual(result, [("clip.mp4", "needs_review")])
            self.assertEqual(
                [call["role"] for call in backend.calls],
                ["generator", "blind_reviewer", "adjudicator"],
            )
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_runs WHERE role='adjudicator'"
                    ).fetchone()[0],
                    1,
                )
                conflict = connection.execute(
                    "SELECT kind,field FROM native_video_conflicts"
                ).fetchone()
                self.assertEqual(conflict, ("soft", "claims.day_night"))
                final_report = json.loads(
                    connection.execute(
                        "SELECT final_report_json FROM native_video_reports"
                    ).fetchone()[0]
                )
                # Both original A/B reports remain the deterministic input;
                # the adjudicator is not allowed to erase this disagreement.
                self.assertEqual(final_report["scene"]["day_night"], "mixed")

    def test_conflict_review_without_conflict_does_not_call_adjudicator(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result, backend, output = self._run("conflict_review", Path(temp))
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])
            self.assertEqual(
                [call["role"] for call in backend.calls],
                ["generator", "blind_reviewer"],
            )
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_runs WHERE role='adjudicator'"
                    ).fetchone()[0],
                    0,
                )

    def test_operational_provenance_failure_does_not_qualify_for_adjudicator(self) -> None:
        generator = {"subjects": ["snow"]}
        reviewer = {"subjects": ["snow"]}
        self.assertFalse(
            _chunk_needs_adjudication(
                generator,
                reviewer,
                [Conflict("provenance", "sample_receipt", "receipt mismatch")],
            )
        )
        self.assertTrue(
            _chunk_needs_adjudication(
                generator,
                reviewer,
                [Conflict("provenance", "role_completeness", "adjudicator missing")],
            )
        )

    def test_resume_identity_does_not_reuse_a_different_review_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            root = self._media_root(directory)
            output = directory / "out.sqlite"
            first = ReviewModeBackend()
            run_directory(
                root,
                output,
                backend=first,
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                review_mode="standard",
            )
            second = ReviewModeBackend()
            result = run_directory(
                root,
                output,
                backend=second,
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                review_mode="fast",
                resume=True,
            )
            self.assertEqual(result, [("clip.mp4", "unverified")])
            self.assertEqual([call["role"] for call in second.calls], ["generator"])
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_attempts"
                    ).fetchone()[0],
                    2,
                )

    def test_frozen_v8_contract_identity_is_unchanged(self) -> None:
        self.assertEqual(
            SCHEMA_VERSION,
            "native-video-v8-contract-3-frame-grounded-closed-claims",
        )
        source = (ROOT / "scripts" / "native_video_contract.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("ROLE_REPORT_JSON_SCHEMA_TEMPLATE", source)
        self.assertNotIn("ALTER TABLE", source)

    def test_bridge_and_powershell_expose_the_same_mode_values(self) -> None:
        bridge = (ROOT / "scripts" / "native_video_desktop_bridge.py").read_text(
            encoding="utf-8"
        )
        powershell = (ROOT / "scripts" / "analyze_videos.ps1").read_text(
            encoding="utf-8"
        )
        launcher = (ROOT / "launcher" / "NativeVideoSemanticApp.cs").read_text(
            encoding="utf-8"
        )
        for value in REVIEW_MODES:
            self.assertIn(value, bridge)
            self.assertIn(value, powershell)
            self.assertIn(value, launcher)
        self.assertIn('"review_mode"', bridge)
        self.assertIn('parameters["review_mode"]', launcher)
        self.assertIn("LegacyFull", powershell)
        self.assertIn("--legacy-full", (ROOT / "scripts" / "native_video_pipeline.py").read_text(encoding="utf-8"))
        self.assertIn("build_native_video_retrieval_v2.py", bridge)
        self.assertIn("search_native_video_retrieval_v2.py", bridge)
        self.assertIn("retrieval_v2_contract.schema.json", (ROOT / "scripts" / "native_video_retrieval_v2.py").read_text(encoding="utf-8"))
        self.assertIn("Retrieval v2", launcher)


if __name__ == "__main__":
    unittest.main()
