import hashlib
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
import threading
from unittest import mock

from scripts.native_video_production import (
    PRODUCTION_SCHEMA_VERSION,
    add_human_review,
    connect_project,
    connect_project_readonly,
    create_project,
    default_acceptance_policy,
    enqueue_processing_jobs,
    evaluate_semantic_database,
    export_mac_delivery,
    media_specification_from_probe,
    preflight_project,
    project_state,
    recover_interrupted_jobs,
    retry_job,
    run_queue,
    semantic_anomalies,
    set_queue_state,
    sha256_file,
    verify_delivery,
)
from scripts.native_video_store import create_schema
from scripts.native_video_editing_contract import EDITING_POLICY_VERSION
from scripts.native_video_editing_policy import editing_policy_sha256
from tests.native_video_claim_fixtures import valid_role_report
from scripts.native_video_workbench import (
    RuntimeState,
    make_handler,
    parse_cuda_progress,
    processing_snapshot,
    resolve_dropped_media,
)


def _stable_fact() -> dict:
    return {
        "field": "camera_motion.state",
        "value": "moving",
        "confidence": "high",
        "support": ["optical_flow"],
        "contradictions": [],
        "usable_for_auto_edit": True,
        "evidence_ids": ["evidence-1"],
        "evidence_sha256": "e" * 64,
    }


def _semantic_database(path: Path, *, relative_path: str = "clip.mp4") -> None:
    connection = sqlite3.connect(path)
    create_schema(connection)
    now = "2026-07-28T00:00:00+00:00"
    source_sha = "a" * 64
    attempt_id = "attempt-1"
    chunk_id = "chunk-1"
    role_report_json = json.dumps(valid_role_report(10.0), ensure_ascii=False)
    connection.execute(
        """
        INSERT INTO source_roots(
            source_root_id,logical_name,host_root_path,created_at,updated_at
        ) VALUES(?,?,?,?,?)
        """,
        ("root", "root", str(path.parent), now, now),
    )
    connection.execute(
        """
        INSERT INTO native_video_attempts(
            attempt_id,clip_id,source_sha256,source_size,source_duration,
            relative_path,source_root_id,segment_policy,segment_plan_json,
            segment_plan_sha256,fps,max_tokens,temperature,thinking_mode,
            backend_entrypoint,backend_version,python_version,
            primary_model_id,primary_model_revision,
            review_model_id,review_model_revision,prompt_sha256,
            schema_sha256,status,current_generator_run_id,
            current_reviewer_run_id,current_adjudicator_run_id,
            created_at,updated_at,finished_at,error_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            attempt_id,
            "clip-1",
            source_sha,
            100,
            10.0,
            relative_path,
            "root",
            "segmented",
            "{}",
            "b" * 64,
            2.0,
            4096,
            0.0,
            "disabled",
            "runner.py",
            "backend-1",
            "3.13",
            "qwen",
            "q-rev",
            "gemma",
            "g-rev",
            "c" * 64,
            "d" * 64,
            "completed",
            "run-g",
            "run-r",
            "run-a",
            now,
            now,
            now,
            None,
        ),
    )
    connection.execute(
        """
        INSERT INTO native_video_chunks(
            chunk_id,attempt_id,clip_id,chunk_index,start_seconds,end_seconds,
            overlap_before_seconds,overlap_after_seconds,plan_json,
            plan_sha256,status,generator_run_id,reviewer_run_id,
            adjudicator_run_id,error_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            chunk_id,
            attempt_id,
            "clip-1",
            0,
            0.0,
            10.0,
            0.0,
            0.0,
            "{}",
            "b" * 64,
            "complete",
            "run-g",
            "run-r",
            "run-a",
            None,
        ),
    )
    for run_id, role, model, revision in (
        ("run-g", "generator", "qwen", "q-rev"),
        ("run-r", "blind_reviewer", "gemma", "g-rev"),
        ("run-a", "adjudicator", "gemma", "g-rev"),
    ):
        connection.execute(
            """
            INSERT INTO native_video_runs(
                run_id,attempt_id,chunk_id,clip_id,role,source_sha256,
                source_size,source_duration,relative_path,source_root_id,
                model_id,model_revision,backend_name,backend_entrypoint,
                backend_version,python_version,prompt_sha256,schema_sha256,
                segment_plan_sha256,runtime_config_json,started_at,
                finished_at,wall_time_ms,raw_output_json,parsed_output_json,
                sample_count,sample_times_json,sample_fps,sample_plan_sha256,
                sample_width,sample_height,sample_pixels_sha256,
                decode_ms,preprocess_ms,generate_ms,output_tokens,
                peak_vram_mb,gpu_utilization_percent,model_load_count,
                status,error_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                attempt_id,
                chunk_id,
                "clip-1",
                role,
                source_sha,
                100,
                10.0,
                relative_path,
                "root",
                model,
                revision,
                "mock",
                "runner.py",
                "backend-1",
                "3.13",
                "c" * 64,
                "d" * 64,
                "b" * 64,
                "{}",
                now,
                now,
                100,
                '{"stdout":"{}"}',
                role_report_json,
                2,
                "[0,5]",
                2.0,
                "f" * 64,
                960,
                540,
                "1" * 64,
                10,
                5,
                50,
                100,
                1000.0,
                50.0,
                1,
                "parsed",
                None,
            ),
        )
    connection.execute(
        """
        INSERT INTO native_video_reports(
            clip_id,attempt_id,source_sha256,relative_path,generator_run_id,
            reviewer_run_id,adjudication_run_id,final_status,
            final_report_json,review_policy_sha256,is_current,
            created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "clip-1",
            attempt_id,
            source_sha,
            relative_path,
            "run-g",
            "run-r",
            "run-a",
            "machine_reviewed",
            "{}",
            "2" * 64,
            1,
            now,
            now,
        ),
    )
    segment = {
        "segment_index": 0,
        "start_seconds": 0.0,
        "end_seconds": 10.0,
        "stable_facts": [_stable_fact()],
        "candidate_facts": [],
        "disputed_facts": [],
        "editor_tags": ["moving"],
    }
    index = {
        "clip_id": "clip-1",
        "attempt_id": attempt_id,
        "relative_path": relative_path,
        "source_sha256": source_sha,
        "editing_status": "index_ready",
        "semantic_status": "machine_reviewed",
        "segments": [segment],
    }
    connection.execute(
        """
        INSERT INTO native_video_editing_indexes(
            clip_id,attempt_id,source_sha256,editing_status,semantic_status,
            editing_policy_version,editing_policy_sha256,index_json,
            index_sha256,is_current,created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "clip-1",
            attempt_id,
            source_sha,
            "index_ready",
            "machine_reviewed",
            EDITING_POLICY_VERSION,
            editing_policy_sha256(),
            json.dumps(index),
            "4" * 64,
            1,
            now,
        ),
    )
    connection.execute(
        """
        INSERT INTO native_video_editing_segments(
            clip_id,attempt_id,segment_index,start_seconds,end_seconds,
            stable_facts_json,candidate_facts_json,disputed_facts_json,
            motion_json,lighting_json,quality_json,editor_tags_json,
            provenance_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "clip-1",
            attempt_id,
            0,
            0.0,
            10.0,
            json.dumps([_stable_fact()]),
            "[]",
            "[]",
            "{}",
            "{}",
            "{}",
            '["moving"]',
            "{}",
        ),
    )
    connection.commit()
    connection.close()


class NativeVideoProductionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.media_root = self.root / "media"
        self.media_root.mkdir()
        self.semantic = self.root / "semantic.sqlite"
        _semantic_database(self.semantic)
        self.project_dir = self.root / "project"
        policy = default_acceptance_policy()
        policy["require_preflight_inventory"] = False
        self.project = create_project(
            self.project_dir,
            name="Test Project",
            media_root=self.media_root,
            semantic_database=self.semantic,
            acceptance_policy=policy,
            semantic_database_mode="working",
        )
        self.project_db = Path(self.project["project_database"])

    def tearDown(self):
        self.temporary.cleanup()

    def _probe(self, path, *, full_decode=False):
        data = Path(path).read_bytes()
        return {
            "file_size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "duration": 10.0,
            "fps": 25.0,
            "width": 1920,
            "height": 1080,
            "codec": "hevc",
            "decode_status": "ok",
            "smoke_decode": [],
            "full_decode": {"returncode": 0} if full_decode else None,
            "ffprobe": {},
            "estimated_cache_bytes": 1000,
        }

    def test_project_schema_and_hashes_are_frozen(self):
        payload = json.loads(
            (self.project_dir / "project.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload["project_id"], self.project["project_id"])
        self.assertEqual(len(payload["pipeline_config_sha256"]), 64)
        self.assertEqual(len(payload["acceptance_policy_sha256"]), 64)
        with connect_project(self.project_db) as connection:
            migrations = {
                row[0]
                for row in connection.execute(
                    "SELECT migration_id FROM schema_migrations"
                )
            }
        self.assertIn(PRODUCTION_SCHEMA_VERSION, migrations)

    def test_working_project_state_is_available_before_semantic_database_exists(self):
        empty_project = create_project(
            self.root / "empty-project",
            name="Empty Working Project",
            media_root=self.media_root,
            semantic_database=self.root / "not-created-yet.sqlite",
            semantic_database_mode="working",
        )
        state = project_state(empty_project["project_database"])
        self.assertEqual(state["project"]["semantic_database_mode"], "working")
        self.assertEqual(state["anomalies"], [])
        self.assertEqual(state["media_items"], [])

    def test_readonly_state_does_not_compete_for_project_writer_lock(self):
        with connect_project(self.project_db) as writer:
            writer.execute(
                "UPDATE queue_control SET desired_state='running'"
            )
            state = project_state(self.project_db)
            self.assertEqual(state["queue_state"], "paused")
            with connect_project_readonly(self.project_db) as reader:
                self.assertEqual(
                    reader.execute(
                        "SELECT desired_state FROM queue_control"
                    ).fetchone()[0],
                    "paused",
                )

    def test_preflight_detects_duplicates_and_writes_inventory(self):
        (self.media_root / "a.mp4").write_bytes(b"same")
        (self.media_root / "b.mp4").write_bytes(b"same")
        summary = preflight_project(self.project_db, probe=self._probe)
        self.assertEqual(summary["inventory_count"], 2)
        self.assertEqual(summary["decode_ok_count"], 2)
        self.assertEqual(summary["duplicate_count"], 1)
        self.assertEqual(summary["sha_ready_count"], 2)

    def test_preflight_reports_truthful_per_file_progress(self):
        (self.media_root / "a.mp4").write_bytes(b"a")
        (self.media_root / "b.mp4").write_bytes(b"b")
        updates = []
        preflight_project(
            self.project_db,
            probe=self._probe,
            progress_callback=updates.append,
        )
        self.assertEqual(updates[0]["phase"], "inventory")
        self.assertEqual(updates[0]["total"], 2)
        self.assertEqual(updates[-1]["phase"], "finalizing")
        self.assertEqual(updates[-1]["completed"], 2)
        self.assertEqual(updates[-1]["progress"], 1.0)
        probing = [
            update
            for update in updates
            if update["phase"] == "probing"
            and update["current_relative_path"]
        ]
        self.assertTrue(
            any(update["current_relative_path"] == "a.mp4" for update in probing)
        )
        self.assertTrue(
            any(update["current_relative_path"] == "b.mp4" for update in probing)
        )

    def test_explicit_media_selection_never_expands_to_all_media(self):
        (self.media_root / "a.mp4").write_bytes(b"a")
        (self.media_root / "b.mp4").write_bytes(b"b")
        empty = preflight_project(
            self.project_db,
            selected_relative_paths=[],
            probe=self._probe,
        )
        self.assertEqual(empty["inventory_count"], 0)
        selected = preflight_project(
            self.project_db,
            selected_relative_paths=["a.mp4"],
            probe=self._probe,
        )
        self.assertEqual(selected["inventory_count"], 1)
        self.assertEqual(enqueue_processing_jobs(self.project_db, relative_paths=[]), [])
        self.assertEqual(
            len(
                enqueue_processing_jobs(
                    self.project_db,
                    relative_paths=["a.mp4"],
                )
            ),
            1,
        )
        with self.assertRaisesRegex(ValueError, "relative_paths"):
            enqueue_processing_jobs(
                self.project_db,
                relative_paths="a.mp4",
            )
        with self.assertRaisesRegex(ValueError, "selected_relative_paths"):
            preflight_project(
                self.project_db,
                selected_relative_paths=["../outside.mp4"],
                probe=self._probe,
            )

    def test_media_specification_exposes_camera_color_and_audio(self):
        specification = media_specification_from_probe(
            {
                "format": {
                    "duration": "12.5",
                    "bit_rate": "91000000",
                    "format_long_name": "QuickTime / MOV",
                    "tags": {
                        "encoder": "DJI Air3s",
                        "creation_time": "2026-01-01T00:00:00Z",
                    },
                },
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "hevc",
                        "codec_long_name": "H.265 / HEVC",
                        "profile": "Main 10",
                        "pix_fmt": "yuv420p10le",
                        "width": 3840,
                        "height": 2160,
                        "avg_frame_rate": "60000/1001",
                        "color_space": "bt709",
                        "color_transfer": "bt709",
                        "color_primaries": "bt709",
                    },
                    {
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "channels": 2,
                        "sample_rate": "48000",
                    },
                ],
            }
        )
        self.assertEqual(specification["camera_label"], "DJI Air3s")
        self.assertAlmostEqual(specification["fps"], 59.94005994)
        self.assertEqual(specification["profile"], "Main 10")
        self.assertEqual(specification["pixel_format"], "yuv420p10le")
        self.assertEqual(specification["audio_codec"], "aac")
        self.assertEqual(specification["audio_sample_rate"], 48000)

    def test_drop_resolution_matches_only_media_inside_configured_root(self):
        media = self.media_root / "clip.mp4"
        media.write_bytes(b"video")
        specification = {
            "duration": 10.0,
            "fps": 25.0,
            "width": 1920,
            "height": 1080,
            "codec": "hevc",
        }
        resolved = resolve_dropped_media(
            self.project_db,
            [
                {
                    "client_id": "inside",
                    "name": "clip.mp4",
                    "size": media.stat().st_size,
                },
                {
                    "client_id": "outside",
                    "name": "elsewhere.mp4",
                    "size": 99,
                },
            ],
            inspector=lambda _path: specification,
        )
        self.assertEqual(resolved["matched_count"], 1)
        self.assertEqual(resolved["results"][0]["relative_path"], "clip.mp4")
        self.assertEqual(
            resolved["results"][0]["specification"],
            specification,
        )
        self.assertEqual(
            resolved["results"][1]["status"],
            "outside_media_root",
        )

    def test_processing_snapshot_uses_real_cuda_log_progress(self):
        media = self.media_root / "clip.mp4"
        media.write_bytes(b"video")
        preflight_project(self.project_db, probe=self._probe)
        job_id = enqueue_processing_jobs(self.project_db)[0]
        with connect_project(self.project_db) as connection:
            connection.execute(
                """
                UPDATE processing_jobs
                SET status='running',stage='recognizing',
                    started_at='2026-07-28T00:00:00+00:00'
                WHERE job_id=?
                """,
                (job_id,),
            )
            connection.commit()
        logs = self.project_dir / "logs"
        logs.mkdir(exist_ok=True)
        (logs / f"{job_id}.stderr.log").write_text(
            "\n".join(
                [
                    "[native-video-cuda] generator 1/2 complete (1000 ms, rc=0)",
                    "[native-video-cuda] generator 2/2 complete (1100 ms, rc=0)",
                    "[native-video-cuda] blind_reviewer 1/2 complete (1200 ms, rc=0)",
                ]
            ),
            encoding="utf-8",
        )
        parsed = parse_cuda_progress(
            "[native-video-cuda] adjudicator 2/4 complete "
            "(900 ms, rc=0)"
        )
        self.assertAlmostEqual(parsed["progress"], 5 / 6)
        snapshot = processing_snapshot(
            project_state(self.project_db),
            now=datetime(
                2026,
                7,
                28,
                0,
                1,
                40,
                tzinfo=timezone.utc,
            ),
        )
        self.assertAlmostEqual(snapshot["current"]["progress"], 0.5)
        self.assertAlmostEqual(
            snapshot["current"]["realtime_factor"],
            0.05,
        )
        self.assertAlmostEqual(snapshot["current"]["eta_seconds"], 100.0)

    def test_source_change_invalidates_previous_job(self):
        media = self.media_root / "clip.mp4"
        media.write_bytes(b"first")
        preflight_project(self.project_db, probe=self._probe)
        jobs = enqueue_processing_jobs(self.project_db)
        with connect_project(self.project_db) as connection:
            connection.execute(
                "UPDATE processing_jobs SET status='accepted' WHERE job_id=?",
                (jobs[0],),
            )
            connection.commit()
        media.write_bytes(b"second")
        summary = preflight_project(self.project_db, probe=self._probe)
        self.assertEqual(summary["results"][0]["identity_status"], "changed")
        with connect_project(self.project_db) as connection:
            status = connection.execute(
                "SELECT status FROM processing_jobs WHERE job_id=?",
                (jobs[0],),
            ).fetchone()[0]
        self.assertEqual(status, "invalidated")

    def test_queue_completes_successful_matching_media(self):
        (self.media_root / "clip.mp4").write_bytes(b"video")
        preflight_project(self.project_db, probe=self._probe)
        jobs = enqueue_processing_jobs(self.project_db)

        def executor(command, database, project_id, logs, job_id):
            self.assertIn("--resume", command)
            return 0, "ok", "", False

        result = run_queue(self.project_db, executor=executor)
        self.assertEqual(result["queue_state"], "idle")
        self.assertEqual(result["completed_job_ids"], jobs)
        with connect_project(self.project_db) as connection:
            status = connection.execute(
                "SELECT status FROM processing_jobs WHERE job_id=?",
                (jobs[0],),
            ).fetchone()[0]
        self.assertEqual(status, "accepted")

    def test_queue_recovers_interrupted_job(self):
        (self.media_root / "clip.mp4").write_bytes(b"video")
        preflight_project(self.project_db, probe=self._probe)
        job_id = enqueue_processing_jobs(self.project_db)[0]
        with connect_project(self.project_db) as connection:
            connection.execute(
                "UPDATE processing_jobs SET status='running' WHERE job_id=?",
                (job_id,),
            )
            connection.commit()
            self.assertEqual(
                recover_interrupted_jobs(
                    connection,
                    self.project["project_id"],
                ),
                1,
            )
            status = connection.execute(
                "SELECT status FROM processing_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()[0]
        self.assertEqual(status, "pending")

    def test_pause_cancel_and_retry_are_persistent(self):
        (self.media_root / "clip.mp4").write_bytes(b"video")
        preflight_project(self.project_db, probe=self._probe)
        job_id = enqueue_processing_jobs(self.project_db)[0]
        set_queue_state(self.project_db, "cancelled")
        with connect_project(self.project_db) as connection:
            status = connection.execute(
                "SELECT status FROM processing_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()[0]
        self.assertEqual(status, "cancelled")
        retry_job(self.project_db, job_id)
        state = project_state(self.project_db)
        self.assertEqual(state["jobs"][0]["status"], "pending")

    def test_readonly_semantic_database_refuses_queue_writes(self):
        (self.media_root / "clip.mp4").write_bytes(b"video")
        preflight_project(self.project_db, probe=self._probe)
        with connect_project(self.project_db) as connection:
            connection.execute(
                "UPDATE projects SET semantic_database_mode='readonly'"
            )
            connection.commit()
        with self.assertRaises(RuntimeError):
            enqueue_processing_jobs(self.project_db)

    def test_human_reviews_are_append_only(self):
        first = add_human_review(
            self.project_db,
            target_type="fact",
            target_id="fact-1",
            decision="keep_disputed",
            previous={"value": "a"},
            new_value={"value": "a"},
            reason="models disagree",
            reviewer="tester",
        )
        second = add_human_review(
            self.project_db,
            target_type="fact",
            target_id="fact-1",
            decision="exclude_from_planning",
            previous={"value": "a"},
            new_value={"eligible": False},
            reason="insufficient evidence",
            reviewer="tester",
        )
        self.assertNotEqual(first, second)
        with connect_project(self.project_db) as connection:
            rows = connection.execute(
                "SELECT decision FROM human_reviews ORDER BY reviewed_at,review_id"
            ).fetchall()
        self.assertEqual(len(rows), 2)

    def test_quality_metrics_use_only_current_role_pointers(self):
        with closing(sqlite3.connect(self.semantic)) as connection:
            connection.execute(
                """
                INSERT INTO native_video_runs(
                    run_id,attempt_id,chunk_id,clip_id,role,source_sha256,
                    source_size,source_duration,relative_path,source_root_id,
                    model_id,model_revision,backend_name,backend_entrypoint,
                    backend_version,python_version,prompt_sha256,schema_sha256,
                    segment_plan_sha256,runtime_config_json,started_at,
                    finished_at,wall_time_ms,raw_output_json,parsed_output_json,
                    status,error_json
                ) SELECT
                    'historical-failure',attempt_id,NULL,clip_id,'generator',
                    source_sha256,source_size,source_duration,relative_path,
                    source_root_id,primary_model_id,primary_model_revision,
                    'mock',backend_entrypoint,backend_version,python_version,
                    prompt_sha256,schema_sha256,segment_plan_sha256,'{}',
                    created_at,updated_at,1,'{}',NULL,'failed','{}'
                FROM native_video_attempts LIMIT 1
                """
            )
            connection.commit()
        result = evaluate_semantic_database(self.project_db)
        self.assertTrue(result["passed"])
        self.assertEqual(result["metrics"]["empty_model_run_count"], 0)
        self.assertEqual(result["metrics"]["video_count"], 1)
        self.assertEqual(result["metrics"]["segment_count"], 1)
        self.assertEqual(result["metrics"]["time_coverage_ratio"], 1.0)

    def test_quality_capabilities_block_candidate_and_disputed_planning(self):
        result = evaluate_semantic_database(self.project_db)
        capability = result["capabilities"][0]
        self.assertIn("shot_planning", capability["allowed_capabilities"])
        self.assertIn(
            "disputed_fact_planning",
            capability["blocked_capabilities"],
        )

    def test_anomaly_queue_lists_candidates_and_tracks_review(self):
        with closing(sqlite3.connect(self.semantic)) as connection:
            row = connection.execute(
                "SELECT index_json FROM native_video_editing_indexes"
            ).fetchone()
            index = json.loads(row[0])
            candidate = {
                **_stable_fact(),
                "field": "subject.category",
                "value": "possible lighthouse",
                "usable_for_auto_edit": False,
                "evidence_sha256": "9" * 64,
            }
            index["segments"][0]["candidate_facts"] = [candidate]
            connection.execute(
                "UPDATE native_video_editing_indexes SET index_json=?",
                (json.dumps(index),),
            )
            connection.commit()
        anomalies = semantic_anomalies(self.semantic)
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["kind"], "candidate_fact")
        add_human_review(
            self.project_db,
            target_type="fact",
            target_id=anomalies[0]["target_id"],
            decision="keep_disputed",
            previous=candidate,
            new_value=candidate,
            reason="still uncertain",
            reviewer="tester",
        )
        state = project_state(self.project_db)
        self.assertTrue(state["anomalies"][0]["reviewed"])

    def test_formal_delivery_is_versioned_and_self_verified(self):
        strict = {
            "passed": True,
            "returncode": 0,
            "database_unchanged": True,
        }
        with mock.patch(
            "scripts.native_video_production.run_strict_audit",
            return_value=strict,
        ):
            first = export_mac_delivery(self.project_db)
            second = export_mac_delivery(self.project_db)
        self.assertEqual(first["delivery_version"], 1)
        self.assertEqual(second["delivery_version"], 2)
        self.assertNotEqual(first["archive_path"], second["archive_path"])
        verification = verify_delivery(first["output_directory"])
        self.assertTrue(verification["verified"])
        self.assertEqual(verification["forbidden_media_model_count"], 0)
        self.assertEqual(
            first["database_sha256"],
            sha256_file(self.semantic),
        )

    def test_delivery_refuses_failed_acceptance(self):
        with closing(sqlite3.connect(self.semantic)) as connection:
            index = json.loads(
                connection.execute(
                    "SELECT index_json FROM native_video_editing_indexes"
                ).fetchone()[0]
            )
            index["segments"] = []
            connection.execute(
                "UPDATE native_video_editing_indexes SET index_json=?",
                (json.dumps(index),),
            )
            connection.commit()
        with mock.patch(
            "scripts.native_video_production.run_strict_audit",
            return_value={
                "passed": True,
                "returncode": 0,
                "database_unchanged": True,
            },
        ):
            with self.assertRaises(RuntimeError):
                export_mac_delivery(self.project_db)

    def test_delivery_verifier_detects_tamper(self):
        with mock.patch(
            "scripts.native_video_production.run_strict_audit",
            return_value={
                "passed": True,
                "returncode": 0,
                "database_unchanged": True,
            },
        ):
            delivery = export_mac_delivery(self.project_db)
        summary = (
            Path(delivery["output_directory"])
            / "FINAL_ACCEPTANCE_SUMMARY.json"
        )
        summary.write_text("{}", encoding="utf-8")
        result = verify_delivery(delivery["output_directory"])
        self.assertFalse(result["verified"])
        self.assertTrue(
            any("SHA mismatch" in error for error in result["errors"])
        )

    def test_workbench_is_local_and_requires_token_for_writes(self):
        handler = make_handler(
            self.project_db,
            "test-token",
            RuntimeState(),
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/api/state")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            connection.close()

            connection = HTTPConnection("127.0.0.1", server.server_port)
            connection.request(
                "POST",
                "/api/control",
                body='{"state":"paused"}',
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
            connection.close()

            connection = HTTPConnection("127.0.0.1", server.server_port)
            connection.request(
                "POST",
                "/api/control",
                body='{"state":"paused"}',
                headers={
                    "Content-Type": "application/json",
                    "X-Workbench-Token": "test-token",
                },
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_runtime_state_exposes_live_operation_progress(self):
        runtime = RuntimeState()
        self.assertTrue(runtime.start("preflight"))
        runtime.update(
            "preflight",
            {
                "phase": "probing",
                "completed": 3,
                "total": 10,
                "progress": 0.3,
                "current_relative_path": "clip.mp4",
            },
        )
        running = runtime.snapshot()["preflight"]
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["completed"], 3)
        self.assertEqual(running["progress"], 0.3)
        self.assertEqual(running["current_relative_path"], "clip.mp4")
        runtime.finish("preflight", {"scanned_count": 10})
        complete = runtime.snapshot()["preflight"]
        self.assertEqual(complete["status"], "complete")
        self.assertEqual(complete["progress"], 1.0)

    def test_workbench_keeps_last_good_state_during_transient_lock(self):
        handler = make_handler(
            self.project_db,
            "test-token",
            RuntimeState(),
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/api/state")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            first = json.loads(response.read())
            self.assertFalse(first["state_stale"])
            connection.close()

            time.sleep(0.8)
            with mock.patch(
                "scripts.native_video_workbench.project_state",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                connection = HTTPConnection(
                    "127.0.0.1",
                    server.server_port,
                )
                connection.request("GET", "/api/state")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                cached = json.loads(response.read())
                self.assertTrue(cached["state_stale"])
                self.assertIn("database is locked", cached["state_error"])
                self.assertEqual(
                    cached["project"]["project_id"],
                    first["project"]["project_id"],
                )
                connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_workbench_coalesces_burst_state_requests(self):
        with mock.patch(
            "scripts.native_video_workbench.project_state",
            wraps=project_state,
        ) as state_reader:
            handler = make_handler(
                self.project_db,
                "test-token",
                RuntimeState(),
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(
                target=server.serve_forever,
                daemon=True,
            )
            thread.start()
            try:
                for _ in range(5):
                    connection = HTTPConnection(
                        "127.0.0.1",
                        server.server_port,
                    )
                    connection.request("GET", "/api/state")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    connection.close()
                self.assertEqual(state_reader.call_count, 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
