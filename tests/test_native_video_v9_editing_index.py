import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from scripts.build_native_video_editing_index import build_editing_index_copy
from scripts.audit_native_video_db import _editing_fact_evidence_errors
from scripts.native_video_backend import BackendResult
from scripts.native_video_editing_contract import (
    EDITING_POLICY_VERSION,
    canonical_json,
    editing_policy_sha256,
    json_sha256,
    make_fact,
    validate_clip_index,
    validate_evidence_metrics,
)
from scripts.native_video_editing_evidence import (
    analyze_motion,
    decode_chunk_frames,
    make_evidence,
    technical_evidence_for_chunk,
)
from scripts.native_video_editing_policy import (
    build_segment_editing_index,
    model_evidence_for_report,
    reduce_editing_status,
    semantic_status_for_clip,
)
from scripts.native_video_executables import resolve_media_executable
from scripts.native_video_mlx_runner import (
    read_video_interval,
    sample_pixels_sha256,
)
from scripts.native_video_pipeline import run_directory, sampling_plan_sha256
from scripts.rejudge_native_video_v8 import rejudge_database
from scripts.native_video_store import create_schema, migrate_additive, table_names
from tests.native_video_claim_fixtures import (
    no_visible_role_report,
    valid_report_for_request,
    valid_role_report,
)


def _cv2_available() -> bool:
    try:
        import cv2  # noqa: F401
    except ModuleNotFoundError:
        return False
    return True


def valid_report(duration: float, *, movement: str = "static", setting: str = "rural landscape", day_night: str = "day", subjects=None, labels=None) -> dict:
    report = valid_role_report(
        duration,
        camera_motion=movement,
        day_night=day_night,
        semantic_labels=("road_or_highway", "roads", "wide") if labels is None else labels,
    )
    report["scene"]["setting"] = setting
    if subjects is not None:
        report["subjects"] = subjects
        report["temporal_segments"][0]["subjects"] = subjects
    return report


def model_run(role: str) -> dict:
    run_ids = {"generator": "g", "blind_reviewer": "r", "adjudicator": "a"}
    return {
        "run_id": run_ids[role],
        "sample_count": 2,
        "sample_times_json": "[0.0,5.0]",
        "sample_fps": 0.2,
        "sample_width": 64,
        "sample_height": 64,
        "sample_plan_sha256": "a" * 64,
        "sample_pixels_sha256": "b" * 64,
        "runtime_config_json": '{"chunk_start_seconds":0.0,"chunk_end_seconds":10.0}',
        "raw_output_json": '{"decoder":"test-decoder"}',
    }


class RoleBackend:
    backend_name = "test"
    backend_entrypoint = "tests.test_native_video_v9_editing_index.RoleBackend"
    backend_version = "1"
    decoder_policy = "test-decoder"

    def __init__(self, role_movements: dict[str, str]):
        self.role_movements = role_movements
        self.calls = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        movement = self.role_movements.get(kwargs["role"], "static")
        fps = float(kwargs["fps"])
        memory = read_video_interval(
            kwargs["video_path"],
            start_seconds=float(kwargs["start_seconds"]),
            end_seconds=float(kwargs["end_seconds"]),
            fps=fps,
            max_edge=int(kwargs["max_edge"]),
        )
        count = len(memory.sample_times)
        times = memory.sample_times
        sample_fps = memory.sample_fps
        return BackendResult(
            json.dumps(valid_report_for_request(kwargs, camera_motion=movement), ensure_ascii=False),
            "",
            0,
            1,
            sample_count=count,
            sample_times=times,
            sample_fps=sample_fps,
            sample_plan_sha256=sampling_plan_sha256(times, sample_fps),
            sample_width=int(memory.frames.shape[3]),
            sample_height=int(memory.frames.shape[2]),
            sample_pixels_sha256=sample_pixels_sha256(memory.frames),
            decoder=memory.decoder,
            ffmpeg_argv=("ffmpeg", "-i", str(kwargs["video_path"]), "-f", "rawvideo", "-"),
        )


class NativeVideoV9EditingIndexTests(unittest.TestCase):
    def build_real_fixture(self, base: Path):
        media_root = base / "media"
        media_root.mkdir()
        video = media_root / "clip.mp4"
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
                "testsrc2=s=64x64:r=4:d=2",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(video),
            ],
            check=True,
        )
        source_db = base / "source.sqlite"
        backend = RoleBackend(
            {
                "generator": "static",
                "blind_reviewer": "static",
                "adjudicator": "static",
            }
        )
        result = run_directory(
            media_root,
            source_db,
            backend=backend,
            primary_model=("q", "qr"),
            review_model=("g", "gr"),
            source_root_id="test-root",
            chunk_seconds=2.0,
            overlap_seconds=0.0,
            fps=2.0,
            max_edge=64,
        )
        self.assertEqual(len(result), 1)
        output_db = base / "v9.sqlite"
        summary = build_editing_index_copy(source_db, output_db)
        self.assertTrue(summary["acceptance_passed"])
        return source_db, output_db

    def run_strict_audit(self, database: Path):
        return subprocess.run(
            [
                sys.executable,
                "scripts/audit_native_video_db.py",
                str(database),
                "--expected-count",
                "1",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            check=False,
        )

    def technical_fixture(self, *, state="moving", direction="moving_right_global"):
        motion = {
            "state": state,
            "type": "global_translation" if state == "moving" else state,
            "direction": direction if state == "moving" else "none",
            "speed": "slow" if state == "moving" else "none_or_unknown",
            "confidence": "high",
            "metrics": {"valid_pairs": 4, "flow_norm": 0.002, "translation_norm": 0.002},
        }
        lighting = {
            "editing_light": "daylight",
            "confidence": "high",
            "metrics": {"luminance_mean": 0.5},
        }
        quality = {
            "usable": True,
            "confidence": "high",
            "metrics": {"laplacian_variance_median": 20.0},
        }
        evidence = [
            make_evidence(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                field_path="camera_motion.state",
                value=motion["state"],
                source_kind="optical_flow",
                confidence="high",
                metrics=motion["metrics"],
            ),
            make_evidence(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                field_path="camera_motion.transform",
                value={"type": motion["type"], "direction": motion["direction"], "speed": motion["speed"]},
                source_kind="affine_transform",
                confidence="high",
                metrics=motion["metrics"],
            ),
            make_evidence(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                field_path="lighting.editing_light",
                value=lighting["editing_light"],
                source_kind="luminance",
                confidence="high",
                metrics=lighting["metrics"],
            ),
            make_evidence(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                field_path="quality.usable",
                value=True,
                source_kind="image_quality",
                confidence="high",
                metrics=quality["metrics"],
            ),
        ]
        return {"motion": motion, "lighting": lighting, "quality": quality}, evidence

    def model_evidence(self, reports):
        evidence = []
        for role, report in reports.items():
            evidence.extend(
                model_evidence_for_report(
                    clip_id="clip",
                    attempt_id="attempt",
                    chunk_id="chunk",
                    role=role,
                    run=model_run(role),
                    report=report,
                )
            )
        return evidence

    def segment_for_reports(
        self,
        generator,
        reviewer,
        *,
        adjudicator=None,
        stored_conflicts=None,
        canvas=False,
    ):
        adjudicator = generator if adjudicator is None else adjudicator
        reports = {
            "generator": generator,
            "blind_reviewer": reviewer,
            "adjudicator": adjudicator,
        }
        technical, technical_evidence = self.technical_fixture()
        if canvas:
            technical["canvas"] = {
                "aggregate": "full_frame",
                "per_frame": ["full_frame", "full_frame"],
                "version": "test-canvas",
            }
            technical_evidence.append(
                make_evidence(
                    clip_id="clip",
                    attempt_id="attempt",
                    chunk_id="chunk",
                    field_path="composition.canvas_layout",
                    value="full_frame",
                    source_kind="derived_policy",
                    confidence="high",
                    metrics={"test": True},
                )
            )
        return build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role=reports,
            run_ids_by_role={
                "generator": "g",
                "blind_reviewer": "r",
                "adjudicator": "a",
            },
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=self.model_evidence(reports),
            stored_conflicts=stored_conflicts,
        )

    def test_v9_tables_are_added_additively(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "db.sqlite"
            with closing(sqlite3.connect(db)) as connection:
                create_schema(connection)
                connection.commit()
                tables = table_names(connection)
                self.assertIn("native_video_editing_indexes", tables)
                self.assertIn("native_video_editing_segments", tables)
                self.assertIn("native_video_editing_evidence", tables)
                self.assertIn("native_video_editing_policy_applications", tables)
                self.assertEqual(migrate_additive(connection, applied_at="again"), [])

    def test_rejudge_invalidates_current_editing_index_and_preserves_old_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _source_db, database = self.build_real_fixture(base)
            with closing(sqlite3.connect(database)) as connection:
                before = connection.execute(
                    """
                    SELECT index_json,index_sha256
                    FROM native_video_editing_indexes
                    WHERE is_current=1
                    """
                ).fetchone()
                self.assertIsNotNone(before)

            summary = rejudge_database(database)

            self.assertEqual(summary["status"], "rejudged")
            with closing(sqlite3.connect(database)) as connection:
                current_count = connection.execute(
                    "SELECT COUNT(*) FROM native_video_editing_indexes WHERE is_current=1"
                ).fetchone()[0]
                after = connection.execute(
                    "SELECT is_current,index_json,index_sha256 FROM native_video_editing_indexes"
                ).fetchone()
            self.assertEqual(current_count, 0)
            self.assertEqual(after[0], 0)
            self.assertEqual(after[1], before[0])
            self.assertEqual(after[2], before[1])
            audit = self.run_strict_audit(database)
            self.assertEqual(audit.returncode, 2)
            self.assertIn("missing", (audit.stdout + audit.stderr).lower())

            rebuilt = base / "rebuilt.sqlite"
            rebuild_summary = build_editing_index_copy(database, rebuilt)
            self.assertTrue(rebuild_summary["acceptance_passed"])
            self.assertEqual(self.run_strict_audit(rebuilt).returncode, 0)

    def test_model_agreement_stable_and_single_model_candidate(self):
        technical, technical_evidence = self.technical_fixture()
        generator = valid_report(10.0, labels=("roads", "snow", "wide"))
        reviewer = valid_report(10.0, labels=("snow", "wide"))
        model_evidence = []
        for role, report in (("generator", generator), ("blind_reviewer", reviewer), ("adjudicator", generator)):
            from scripts.native_video_editing_policy import model_evidence_for_report
            model_evidence.extend(
                model_evidence_for_report(
                    clip_id="clip",
                    attempt_id="attempt",
                    chunk_id="chunk",
                    role=role,
                    run=model_run(role),
                    report=report,
                )
            )
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={"generator": generator, "blind_reviewer": reviewer, "adjudicator": generator},
            run_ids_by_role={"generator": "g", "blind_reviewer": "r", "adjudicator": "a"},
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        stable_pairs = {(fact["field"], fact["value"]) for fact in segment["stable_facts"]}
        candidate_pairs = {(fact["field"], fact["value"]) for fact in segment["candidate_facts"]}
        self.assertIn(("subject.category", "snow"), stable_pairs)
        self.assertIn(("subject.category", "roads"), candidate_pairs)

    def test_adjudicator_cannot_clear_stored_conflict_or_vote_stable_fact(self):
        generator = valid_report(10.0, day_night="day")
        reviewer = valid_report(10.0, day_night="night")
        adjudicator = valid_report(10.0, day_night="day")
        segment = self.segment_for_reports(
            generator,
            reviewer,
            adjudicator=adjudicator,
            stored_conflicts=[{
                "kind": "soft",
                "field": "claims.day_night",
                "detail": "generator='day'; reviewer='night'",
            }],
        )
        disputed = {
            (fact["field"], fact["value"])
            for fact in segment["disputed_facts"]
        }
        stable = {
            (fact["field"], fact["value"])
            for fact in segment["stable_facts"]
        }
        self.assertIn(("lighting.model_time", "day"), disputed)
        self.assertIn(("lighting.model_time", "night"), disputed)
        self.assertNotIn(("lighting.model_time", "day"), stable)
        self.assertFalse(segment["provenance"]["adjudicator_used_for_fact_vote"])

    def test_disjoint_incompatible_label_supports_remain_candidates(self):
        generator = valid_report(
            10.0,
            labels=("rural_or_farmland",),
        )
        reviewer = valid_report(
            10.0,
            labels=("industrial_site",),
        )
        generator["semantic_labels"][0]["sample_indices"] = [0]
        reviewer["semantic_labels"][0]["sample_indices"] = [1]
        segment = self.segment_for_reports(generator, reviewer)
        candidates = {
            (fact["field"], fact["value"])
            for fact in segment["candidate_facts"]
        }
        disputed = {
            (fact["field"], fact["value"])
            for fact in segment["disputed_facts"]
        }
        self.assertIn(("setting.category", "rural_or_farmland"), candidates)
        self.assertIn(("setting.category", "industrial_site"), candidates)
        self.assertFalse(
            any(field == "setting.category" for field, _value in disputed)
        )

    def test_open_aerial_prose_never_promotes_or_tags(self):
        generator = valid_report(10.0)
        reviewer = valid_report(10.0)
        generator["summary"] = "An aerial establishing view follows the road."
        generator["scene"]["setting"] = "aerial view above a road"
        generator["editorial_uses"] = ["aerial establishing shot"]
        segment = self.segment_for_reports(generator, reviewer)
        self.assertNotIn("aerial", segment["editor_tags"])
        self.assertNotIn("establishing", segment["editor_tags"])
        projected_values = {
            str(fact["value"]).lower()
            for layer in ("stable_facts", "candidate_facts", "disputed_facts")
            for fact in segment[layer]
        }
        self.assertFalse(any("aerial" in value for value in projected_values))

    def test_claim_and_open_text_evidence_preserve_bound_receipt_times(self):
        report = valid_report(10.0)
        report["claims"]["burned_in_text"] = "present"
        report["claim_evidence"]["burned_in_text"] = [0]
        report["visible_text"] = ["EXIT"]
        evidence = model_evidence_for_report(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            role="generator",
            run=model_run("generator"),
            report=report,
        )
        claim = next(
            item for item in evidence
            if item.field_path == "claims.burned_in_text"
        )
        open_text = next(
            item for item in evidence if item.field_path == "visible_text.0"
        )
        self.assertEqual(claim.metrics["support_sample_indices"], [0])
        self.assertEqual(claim.metrics["support_sample_times"], [0.0])
        self.assertEqual(claim.metrics["support_local_times"], [0.0])
        self.assertEqual(open_text.metrics["support_sample_indices"], [])
        self.assertEqual(open_text.metrics["support_sample_times"], [])
        self.assertEqual(open_text.metrics["sample_receipt"]["sample_times"], [0.0, 5.0])
        self.assertEqual(validate_evidence_metrics(claim.metrics), [])
        bad_metrics = json.loads(json.dumps(claim.metrics))
        bad_metrics["support_sample_times"] = [5.0]
        self.assertIn(
            "support_sample_times do not map to the receipt",
            validate_evidence_metrics(bad_metrics),
        )

    def test_fact_audit_rejects_a_missing_declared_model_support_source(self):
        generator_evidence = make_evidence(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            field_path="semantic_labels.roads",
            value="roads",
            source_kind="qwen_generator",
            source_run_id="g",
            confidence="medium",
            metrics={"test": True},
        )
        fact = make_fact(
            field="subject.category",
            value="roads",
            confidence="high",
            usable_for_auto_edit=True,
            support=["qwen_generator", "gemma_blind_reviewer"],
            evidence_ids=[generator_evidence.evidence_id],
        ).as_json()
        index = {
            "segments": [{
                "provenance": {"chunk_id": "chunk"},
                "stable_facts": [fact],
                "candidate_facts": [],
                "disputed_facts": [],
            }],
        }

        class Rows(list):
            def fetchall(self):
                return self

        class Connection:
            def execute(self, sql):
                if "FROM native_video_editing_evidence e" in sql:
                    return Rows([{
                        "evidence_id": generator_evidence.evidence_id,
                        "clip_id": "clip",
                        "attempt_id": "attempt",
                        "chunk_id": "chunk",
                        "source_kind": "qwen_generator",
                    }])
                return Rows([{
                    "clip_id": "clip",
                    "attempt_id": "attempt",
                    "relative_path": "clip.mp4",
                    "index_json": json.dumps(index),
                }])

        self.assertIn(
            "clip.mp4: fact does not bind all declared evidence sources",
            _editing_fact_evidence_errors(Connection()),
        )

    def test_technical_only_and_non_promoting_filters_cannot_make_ready(self):
        technical, technical_evidence = self.technical_fixture()
        technical["canvas"] = {
            "aggregate": "full_frame",
            "per_frame": ["full_frame", "full_frame"],
            "version": "test-canvas",
        }
        technical_evidence.append(
            make_evidence(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                field_path="composition.canvas_layout",
                value="full_frame",
                source_kind="derived_policy",
                confidence="high",
                metrics={"test": True},
            )
        )
        technical_only = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={},
            run_ids_by_role={},
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=[],
        )
        decision = reduce_editing_status(
            segments=[technical_only],
            technical_failures=[],
            hard_conflict_count=0,
            original_semantic_status="machine_reviewed",
        )
        self.assertEqual(decision.status, "index_limited")
        self.assertIn("segment_0_semantic_insufficiency", decision.reasons)

        absent = no_visible_role_report(10.0)
        filtered = self.segment_for_reports(absent, absent, canvas=True)
        filtered_decision = reduce_editing_status(
            segments=[filtered],
            technical_failures=[],
            hard_conflict_count=0,
            original_semantic_status="machine_reviewed",
        )
        self.assertEqual(filtered_decision.status, "index_limited")
        self.assertTrue(
            any(
                fact["field"] in {
                    "text.burned_in_presence",
                    "composition.canvas_layout",
                }
                for fact in filtered["stable_facts"]
            )
        )

        ready = self.segment_for_reports(
            valid_report(10.0, labels=("roads",)),
            valid_report(10.0, labels=("roads",)),
            canvas=True,
        )
        ready_decision = reduce_editing_status(
            segments=[ready],
            technical_failures=[],
            hard_conflict_count=0,
            original_semantic_status="machine_reviewed",
        )
        self.assertEqual(ready_decision.status, "index_ready")

    def test_canvas_replay_and_technical_serialization_are_deterministic(self):
        rng = np.random.default_rng(42)
        frames = rng.integers(0, 255, size=(2, 3, 64, 64), dtype=np.uint8)
        analysis = {
            "motion": {
                "state": "static",
                "type": "static",
                "direction": "none",
                "speed": "none_or_unknown",
                "confidence": "high",
                "metrics": {"valid_pair_indices": [[0, 1]]},
            },
            "lighting": {
                "editing_light": "daylight",
                "confidence": "high",
                "metrics": {"luminance_mean": 0.5},
            },
            "quality": {
                "usable": True,
                "confidence": "high",
                "metrics": {"laplacian_variance_median": 20.0},
            },
        }
        receipt = {
            "sample_count": 2,
            "sample_times": [0.0, 5.0],
            "sample_fps": 0.2,
            "sample_width": 64,
            "sample_height": 64,
            "sample_plan_sha256": "a" * 64,
            "sample_pixels_sha256": sample_pixels_sha256(frames),
            "decoder": "test",
            "chunk_start_seconds": 0.0,
            "chunk_end_seconds": 10.0,
        }
        with mock.patch(
            "scripts.native_video_editing_evidence.analyze_rgb24_frames",
            return_value=analysis,
        ):
            first_evidence, first_analysis = technical_evidence_for_chunk(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                frames=frames,
                receipt=receipt,
            )
            second_evidence, second_analysis = technical_evidence_for_chunk(
                clip_id="clip",
                attempt_id="attempt",
                chunk_id="chunk",
                frames=frames,
                receipt=receipt,
            )
        self.assertEqual(first_analysis["canvas"], second_analysis["canvas"])
        self.assertEqual(
            [item.as_row() for item in first_evidence],
            [item.as_row() for item in second_evidence],
        )
        self.assertEqual(
            {item.source_kind for item in first_evidence},
            {
                "optical_flow",
                "affine_transform",
                "luminance",
                "image_quality",
                "derived_policy",
            },
        )
        canvas = next(
            item for item in first_evidence
            if item.source_kind == "derived_policy"
        )
        self.assertEqual(canvas.value, "full_frame")
        self.assertEqual(canvas.metrics["support_sample_times"], [0.0, 5.0])
        self.assertTrue(
            all(not validate_evidence_metrics(item.metrics) for item in first_evidence)
        )
        reports = {
            "generator": valid_report(10.0, labels=("roads",)),
            "blind_reviewer": valid_report(10.0, labels=("roads",)),
            "adjudicator": valid_report(10.0, labels=("roads",)),
        }
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role=reports,
            run_ids_by_role={
                "generator": "g",
                "blind_reviewer": "r",
                "adjudicator": "a",
            },
            technical_analysis=first_analysis,
            technical_evidence=first_evidence,
            model_evidence=self.model_evidence(reports),
        )
        self.assertEqual(segment["lighting"]["source"], "luminance")
        self.assertEqual(segment["quality"]["source"], "image_quality")
        self.assertEqual(
            segment["provenance"]["technical_sources"],
            [
                "affine_transform",
                "derived_policy",
                "image_quality",
                "luminance",
                "optical_flow",
            ],
        )
        self.assertEqual(json.loads(json.dumps(segment)), segment)

    def test_receipt_replay_preserves_sample_pixels_and_source_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "source.mp4"
            video.write_bytes(b"immutable source bytes")
            frames = np.arange(2 * 3 * 4 * 4, dtype=np.uint8).reshape(2, 3, 4, 4)
            memory = SimpleNamespace(
                frames=frames,
                sample_times=(1.0, 6.0),
                sample_fps=0.2,
                decoder="test-decoder",
            )
            run = {
                "runtime_config_json": json.dumps({"fps": 0.2}),
                "sample_width": 4,
                "sample_height": 4,
                "sample_pixels_sha256": sample_pixels_sha256(frames),
                "sample_times_json": "[1.0,6.0]",
                "sample_count": 2,
                "sample_fps": 0.2,
                "sample_plan_sha256": sampling_plan_sha256((1.0, 6.0), 0.2),
            }
            before = hashlib.sha256(video.read_bytes()).hexdigest()
            with mock.patch(
                "scripts.native_video_editing_evidence.read_video_interval",
                return_value=memory,
            ):
                replayed_frames, receipt = decode_chunk_frames(
                    video,
                    chunk={"start_seconds": 0.0, "end_seconds": 10.0},
                    run=run,
                )
            after = hashlib.sha256(video.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertTrue(np.array_equal(replayed_frames, frames))
            self.assertEqual(receipt["sample_times"], [1.0, 6.0])
            self.assertEqual(
                receipt["sample_pixels_sha256"],
                sample_pixels_sha256(frames),
            )

    def test_candidate_setting_does_not_become_editor_tag(self):
        technical, technical_evidence = self.technical_fixture()
        generator = valid_report(10.0, setting="rural landscape", labels=("rural_or_farmland", "wide"))
        reviewer = valid_report(10.0, setting="unclassified location", labels=("wide",))
        from scripts.native_video_editing_policy import (
            model_evidence_for_report,
        )

        model_evidence = []
        for role, report in (
            ("generator", generator),
            ("blind_reviewer", reviewer),
            ("adjudicator", generator),
        ):
            model_evidence.extend(
                model_evidence_for_report(
                    clip_id="clip",
                    attempt_id="attempt",
                    chunk_id="chunk",
                    role=role,
                    run=model_run(role),
                    report=report,
                )
            )
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={
                "generator": generator,
                "blind_reviewer": reviewer,
                "adjudicator": generator,
            },
            run_ids_by_role={
                "generator": "g",
                "blind_reviewer": "r",
                "adjudicator": "a",
            },
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        self.assertIn(
            ("setting.category", "rural_or_farmland"),
            {
                (fact["field"], fact["value"])
                for fact in segment["candidate_facts"]
            },
        )
        self.assertNotIn("rural", segment["editor_tags"])

    def test_rural_vs_industrial_is_disputed_not_stable(self):
        technical, technical_evidence = self.technical_fixture()
        generator = valid_report(10.0, setting="rural landscape", labels=("rural_or_farmland", "wide"))
        reviewer = valid_report(10.0, setting="industrial yard", labels=("industrial_site", "wide"))
        from scripts.native_video_editing_policy import model_evidence_for_report
        model_evidence = []
        for role, report in (("generator", generator), ("blind_reviewer", reviewer), ("adjudicator", generator)):
            model_evidence.extend(model_evidence_for_report(clip_id="clip", attempt_id="attempt", chunk_id="chunk", role=role, run=model_run(role), report=report))
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={"generator": generator, "blind_reviewer": reviewer, "adjudicator": generator},
            run_ids_by_role={"generator": "g", "blind_reviewer": "r", "adjudicator": "a"},
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        disputed_pairs = {(fact["field"], fact["value"]) for fact in segment["disputed_facts"]}
        stable_pairs = {(fact["field"], fact["value"]) for fact in segment["stable_facts"]}
        self.assertIn(("setting.category", "rural_or_farmland"), disputed_pairs)
        self.assertIn(("setting.category", "industrial_site"), disputed_pairs)
        self.assertNotIn(("setting.category", "rural_or_farmland"), stable_pairs)

    def test_open_subject_prose_does_not_create_completeness_dispute(self):
        technical, technical_evidence = self.technical_fixture()
        generator = valid_report(10.0, subjects=[])
        reviewer = valid_report(10.0, subjects=["snowy fields"])
        from scripts.native_video_editing_policy import model_evidence_for_report
        model_evidence = []
        for role, report in (("generator", generator), ("blind_reviewer", reviewer), ("adjudicator", generator)):
            model_evidence.extend(model_evidence_for_report(clip_id="clip", attempt_id="attempt", chunk_id="chunk", role=role, run=model_run(role), report=report))
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={"generator": generator, "blind_reviewer": reviewer, "adjudicator": generator},
            run_ids_by_role={"generator": "g", "blind_reviewer": "r", "adjudicator": "a"},
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        completeness = [fact for fact in segment["disputed_facts"] if fact["field"] == "report_completeness.subjects"]
        self.assertTrue(completeness)
        self.assertTrue(all(not fact["usable_for_auto_edit"] for fact in completeness))

    def test_coastal_city_summary_does_not_create_completeness_dispute(self):
        technical, technical_evidence = self.technical_fixture()
        labels = ("buildings", "town_or_residential", "water_or_lake")
        generator = valid_report(10.0, subjects=[], labels=labels)
        reviewer = valid_report(10.0, subjects=[], labels=labels)
        generator["summary"] = "A coastal city seen from above."
        reviewer["summary"] = "A coastal city beside blue water."
        from scripts.native_video_editing_policy import model_evidence_for_report
        model_evidence = []
        for role, report in (
            ("generator", generator),
            ("blind_reviewer", reviewer),
            ("adjudicator", generator),
        ):
            model_evidence.extend(
                model_evidence_for_report(
                    clip_id="clip",
                    attempt_id="attempt",
                    chunk_id="chunk",
                    role=role,
                    run=model_run(role),
                    report=report,
                )
            )
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={
                "generator": generator,
                "blind_reviewer": reviewer,
                "adjudicator": generator,
            },
            run_ids_by_role={"generator": "g", "blind_reviewer": "r", "adjudicator": "a"},
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        completeness = [
            fact
            for fact in segment["disputed_facts"]
            if fact["field"] == "report_completeness.subjects"
        ]
        self.assertEqual(completeness, [])

    def test_technical_motion_overrides_static_model_vote_without_auto_direction(self):
        technical, technical_evidence = self.technical_fixture(state="moving", direction="moving_right_global")
        generator = valid_report(10.0, movement="static")
        reviewer = valid_report(10.0, movement="unknown")
        from scripts.native_video_editing_policy import model_evidence_for_report
        model_evidence = []
        for role, report in (("generator", generator), ("blind_reviewer", reviewer), ("adjudicator", generator)):
            model_evidence.extend(model_evidence_for_report(clip_id="clip", attempt_id="attempt", chunk_id="chunk", role=role, run=model_run(role), report=report))
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={"generator": generator, "blind_reviewer": reviewer, "adjudicator": generator},
            run_ids_by_role={"generator": "g", "blind_reviewer": "r", "adjudicator": "a"},
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        stable = {(fact["field"], fact["value"], fact["usable_for_auto_edit"]) for fact in segment["stable_facts"]}
        self.assertIn(("camera_motion.state", "moving", True), stable)
        self.assertIn(("camera_motion.direction", "moving_right_global", False), stable)
        self.assertFalse(any(fact["field"] == "camera_motion.model_state" for fact in segment["disputed_facts"]))
        self.assertEqual(semantic_status_for_clip(original_status="machine_reviewed", segments=[segment]), "machine_reviewed")

    @unittest.skipUnless(_cv2_available(), "OpenCV not installed")
    def test_synthetic_translation_reports_camera_right(self):
        base = np.zeros((6, 3, 96, 96), dtype=np.uint8)
        texture = np.zeros((96, 96), dtype=np.uint8)
        texture[16::16, 16::16] = 255
        for index in range(base.shape[0]):
            shifted = np.roll(texture, -index * 2, axis=1)
            base[index, 0] = shifted
            base[index, 1] = shifted
            base[index, 2] = shifted
        motion = analyze_motion(base)
        self.assertEqual(motion["state"], "moving")
        self.assertEqual(motion["type"], "global_translation")
        self.assertEqual(motion["direction"], "moving_right_global")

    @unittest.skipUnless(_cv2_available(), "OpenCV not installed")
    def test_static_frames_report_static(self):
        rng = np.random.default_rng(1)
        frame = rng.integers(0, 255, size=(3, 96, 96), dtype=np.uint8)
        frames = np.stack([frame for _ in range(5)], axis=0)
        motion = analyze_motion(frames)
        self.assertEqual(motion["state"], "static")

    def test_index_contract_rejects_policy_tamper(self):
        index = {
            "editing_status": "index_limited",
            "semantic_status": "machine_reviewed",
            "editing_policy_version": EDITING_POLICY_VERSION,
            "editing_policy_sha256": editing_policy_sha256(),
            "segments": [{
                "start_seconds": 0.0,
                "end_seconds": 1.0,
                "stable_facts": [],
                "candidate_facts": [],
                "disputed_facts": [],
            }],
        }
        self.assertEqual(validate_clip_index(index), [])
        index["editing_policy_sha256"] = "0" * 64
        self.assertTrue(validate_clip_index(index))

    def test_fact_payload_tamper_is_rejected(self):
        technical, technical_evidence = self.technical_fixture()
        generator = valid_report(10.0)
        reviewer = valid_report(10.0)
        from scripts.native_video_editing_policy import (
            model_evidence_for_report,
        )

        model_evidence = []
        for role, report in (
            ("generator", generator),
            ("blind_reviewer", reviewer),
            ("adjudicator", generator),
        ):
            model_evidence.extend(
                model_evidence_for_report(
                    clip_id="clip",
                    attempt_id="attempt",
                    chunk_id="chunk",
                    role=role,
                    run=model_run(role),
                    report=report,
                )
            )
        segment = build_segment_editing_index(
            clip_id="clip",
            attempt_id="attempt",
            chunk_id="chunk",
            segment_index=0,
            start_seconds=0.0,
            end_seconds=10.0,
            reports_by_role={
                "generator": generator,
                "blind_reviewer": reviewer,
                "adjudicator": generator,
            },
            run_ids_by_role={
                "generator": "g",
                "blind_reviewer": "r",
                "adjudicator": "a",
            },
            technical_analysis=technical,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
        )
        index = {
            "editing_status": "index_ready",
            "semantic_status": "machine_reviewed",
            "editing_policy_version": EDITING_POLICY_VERSION,
            "editing_policy_sha256": editing_policy_sha256(),
            "segments": [segment],
        }
        self.assertEqual(validate_clip_index(index), [])
        index["segments"][0]["stable_facts"][0]["value"] = "fabricated"
        self.assertTrue(validate_clip_index(index))

    @unittest.skipUnless(_cv2_available(), "OpenCV not installed")
    def test_decode_disabled_cannot_pass_acceptance(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source_db, _output_db = self.build_real_fixture(base)
            diagnostic_db = base / "diagnostic.sqlite"
            summary = build_editing_index_copy(
                source_db,
                diagnostic_db,
                decode_video=False,
            )
            self.assertFalse(summary["acceptance_passed"])
            self.assertEqual(
                summary["editing_status_counts"],
                {"technical_failure": 1},
            )
            self.assertGreater(
                summary["technical_evidence_missing_chunk_count"],
                0,
            )

    @unittest.skipUnless(_cv2_available(), "OpenCV not installed")
    def test_strict_audit_replays_media_and_rejects_v9_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            _source_db, output_db = self.build_real_fixture(base)
            self.assertEqual(self.run_strict_audit(output_db).returncode, 0)

            no_evidence = base / "no-evidence.sqlite"
            shutil.copy2(output_db, no_evidence)
            with closing(sqlite3.connect(no_evidence)) as connection:
                connection.execute(
                    "DELETE FROM native_video_editing_evidence"
                )
                connection.commit()
            self.assertEqual(
                self.run_strict_audit(no_evidence).returncode,
                2,
            )

            no_segments = base / "no-segments.sqlite"
            shutil.copy2(output_db, no_segments)
            with closing(sqlite3.connect(no_segments)) as connection:
                connection.execute(
                    "DELETE FROM native_video_editing_segments"
                )
                connection.commit()
            self.assertEqual(
                self.run_strict_audit(no_segments).returncode,
                2,
            )

            fake_fact = base / "fake-fact.sqlite"
            shutil.copy2(output_db, fake_fact)
            with closing(sqlite3.connect(fake_fact)) as connection:
                row = connection.execute(
                    """
                    SELECT clip_id,attempt_id,index_json
                    FROM native_video_editing_indexes
                    WHERE is_current=1
                    """
                ).fetchone()
                index = json.loads(row[2])
                fact = index["segments"][0]["stable_facts"][0]
                fact["value"] = "fabricated"
                fact["evidence_sha256"] = json_sha256(
                    {
                        "field": fact["field"],
                        "value": fact["value"],
                        "confidence": fact["confidence"],
                        "usable_for_auto_edit": fact[
                            "usable_for_auto_edit"
                        ],
                        "support": fact["support"],
                        "contradictions": fact["contradictions"],
                        "evidence_ids": fact["evidence_ids"],
                    }
                )
                payload = canonical_json(index)
                digest = json_sha256(index)
                connection.execute(
                    """
                    UPDATE native_video_editing_indexes
                    SET index_json=?,index_sha256=?
                    WHERE clip_id=? AND attempt_id=?
                    """,
                    (payload, digest, row[0], row[1]),
                )
                connection.execute(
                    """
                    UPDATE native_video_editing_policy_applications
                    SET index_sha256=?,application_id=?
                    WHERE clip_id=? AND attempt_id=?
                    """,
                    (
                        digest,
                        json_sha256(
                            {
                                "clip_id": row[0],
                                "attempt_id": row[1],
                                "policy": editing_policy_sha256(),
                                "index_sha256": digest,
                            }
                        ),
                        row[0],
                        row[1],
                    ),
                )
                connection.execute(
                    """
                    UPDATE native_video_editing_segments
                    SET stable_facts_json=?
                    WHERE clip_id=? AND attempt_id=? AND segment_index=0
                    """,
                    (
                        canonical_json(
                            index["segments"][0]["stable_facts"]
                        ),
                        row[0],
                        row[1],
                    ),
                )
                connection.commit()
            self.assertEqual(
                self.run_strict_audit(fake_fact).returncode,
                2,
            )

            bad_run = base / "bad-run.sqlite"
            shutil.copy2(output_db, bad_run)
            with closing(sqlite3.connect(bad_run)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_editing_evidence
                    SET source_run_id='nonexistent-run'
                    WHERE evidence_id=(
                        SELECT evidence_id
                        FROM native_video_editing_evidence
                        WHERE source_kind='qwen_generator'
                        LIMIT 1
                    )
                    """
                )
                connection.commit()
            self.assertEqual(
                self.run_strict_audit(bad_run).returncode,
                2,
            )

    @unittest.skipUnless(_cv2_available(), "OpenCV not installed")
    def test_resume_summary_includes_existing_current_indexes(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source_db, output_db = self.build_real_fixture(base)
            before = output_db.read_bytes()
            summary = build_editing_index_copy(
                source_db,
                output_db,
                resume=True,
            )
            self.assertTrue(summary["acceptance_passed"])
            self.assertEqual(summary["built_clip_count"], 0)
            self.assertEqual(summary["skipped_existing_clip_count"], 1)
            self.assertEqual(summary["clip_count"], 1)
            self.assertEqual(summary["segment_count"], 1)
            self.assertEqual(
                summary["editing_status_counts"],
                {"index_limited": 1},
            )
            self.assertEqual(output_db.read_bytes(), before)

    @unittest.skipUnless(_cv2_available(), "OpenCV not installed")
    def test_builder_copies_db_and_adds_index_without_model_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            media_root = base / "media"
            media_root.mkdir()
            video = media_root / "clip.mp4"
            subprocess.run([
                resolve_media_executable("ffmpeg"),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x64:r=1:d=1",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(video),
            ], check=True)
            source_db = base / "source.sqlite"
            backend = RoleBackend({"generator": "static", "blind_reviewer": "static", "adjudicator": "static"})
            result = run_directory(
                media_root,
                source_db,
                backend=backend,
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="test-root",
                chunk_seconds=1.0,
                overlap_seconds=0.0,
                fps=1.0,
            )
            self.assertEqual(result, [("clip.mp4", "machine_reviewed")])

            def fake_decode(_video_path, *, chunk, run):
                return np.zeros((2, 3, 32, 32), dtype=np.uint8), {
                    "sample_count": 2,
                    "sample_fps": 1.0,
                    "sample_width": 32,
                    "sample_height": 32,
                    "sample_plan_sha256": run["sample_plan_sha256"],
                    "sample_pixels_sha256": run["sample_pixels_sha256"],
                    "decoder": "test",
                    "decode_ms": 0,
                }

            def fake_technical(
                *,
                clip_id,
                attempt_id,
                chunk_id,
                frames,
                receipt,
            ):
                technical, evidence = self.technical_fixture(state="moving", direction="moving_right_global")
                fixed = []
                for item in evidence:
                    fixed.append(
                        make_evidence(
                            clip_id=clip_id,
                            attempt_id=attempt_id,
                            chunk_id=chunk_id,
                            field_path=item.field_path,
                            value=item.value,
                            source_kind=item.source_kind,
                            confidence=item.confidence,
                            metrics=item.metrics,
                        )
                    )
                return fixed, technical

            output_db = base / "v9.sqlite"
            with mock.patch("scripts.build_native_video_editing_index.decode_chunk_frames", side_effect=fake_decode), mock.patch("scripts.build_native_video_editing_index.technical_evidence_for_chunk", side_effect=fake_technical):
                summary = build_editing_index_copy(source_db, output_db)
            self.assertTrue(summary["source_database_unchanged"])
            self.assertEqual(summary["added_model_runs"], 0)
            self.assertEqual(summary["editing_status_counts"], {"index_limited": 1})
            self.assertEqual(summary["semantic_status_counts"], {"needs_review": 1})
            with closing(sqlite3.connect(output_db)) as connection:
                row = connection.execute("SELECT editing_status,semantic_status FROM native_video_editing_indexes").fetchone()
                self.assertEqual(row, ("index_limited", "needs_review"))
if __name__ == "__main__":
    unittest.main()
