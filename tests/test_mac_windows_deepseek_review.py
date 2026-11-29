from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from io import BytesIO
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts.mac_windows_deepseek_review import (
    MacEvidenceReviewError,
    build_windows_review_intake,
    confirmation_queue,
    record_human_decisions,
    supplemental_requests,
)
from scripts.deepseek_candidate_supplement import (
    API_URL,
    DeepSeekSupplementError,
    review_request,
)
from scripts.native_video_retrieval_v2 import sha256_file
from scripts import macos_app_bridge as bridge


class MacWindowsDeepSeekReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.contract = self.root / "RETRIEVAL_V2_CONTRACT.json"
        self.contract.write_text("{}")
        self.database = self.root / "semantic-index.sqlite"
        self.frame = self.root / "repaired.png"
        self.frame.write_bytes(b"repaired frame")
        self.target = {
            "candidate_id": "d" * 64, "slot_id": "opening", "clip_id": "clip",
            "attempt_id": "attempt", "segment_index": 0, "chunk_id": "chunk",
            "source_sha256": "b" * 64, "semantic_database_sha256": "",
            "segment_start_seconds": 0.0, "segment_end_seconds": 3.0,
            "source_start_seconds": 1.0, "source_end_seconds": 2.0,
        }
        self.review_plan = {
            "total_candidates": 1,
            "batches": [{"targets": [self.target]}],
        }
        self.receipt = {"kind": "test-receipt"}
        self.vision_plan = {
            "run_id": "run-test", "manifest_sha256": "a" * 64,
            "batches": [{"candidates": [{
                "candidate_id": self.target["candidate_id"],
                "source_sha256": self.target["source_sha256"],
                "source_start_seconds": 1.0, "source_end_seconds": 2.0,
                "frames": [{"index": 1, "time_seconds": 1.5,
                            "absolute_path": str(self.frame), "bytes_sha256": sha256_file(self.frame)}],
            }]}],
        }
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript("""
                CREATE TABLE native_video_editing_segments
                    (clip_id TEXT, attempt_id TEXT, segment_index INTEGER,
                     start_seconds REAL, end_seconds REAL,
                     stable_facts_json TEXT, candidate_facts_json TEXT,
                     disputed_facts_json TEXT, motion_json TEXT, lighting_json TEXT,
                     quality_json TEXT, editor_tags_json TEXT, provenance_json TEXT);
                CREATE TABLE native_video_editing_indexes
                    (clip_id TEXT, attempt_id TEXT, source_sha256 TEXT, is_current INTEGER);
                CREATE TABLE native_video_runs
                    (run_id TEXT, clip_id TEXT, attempt_id TEXT, role TEXT,
                     model_id TEXT, model_revision TEXT, source_sha256 TEXT,
                     chunk_id TEXT, sample_times_json TEXT, parsed_output_json TEXT);
                CREATE TABLE native_video_chunks
                    (clip_id TEXT, attempt_id TEXT, chunk_index INTEGER, chunk_id TEXT);
                CREATE TABLE native_video_conflicts
                    (clip_id TEXT, attempt_id TEXT, chunk_id TEXT,
                     conflict_index INTEGER, kind TEXT, field TEXT, detail TEXT);
            """)
            connection.execute(
                "INSERT INTO native_video_editing_segments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("clip", "attempt", 0, 0, 3, *(["{}"] * 8)),
            )
            connection.execute("INSERT INTO native_video_editing_indexes VALUES (?,?,?,?)", ("clip", "attempt", "b" * 64, 1))
            connection.execute("INSERT INTO native_video_chunks VALUES (?,?,?,?)", ("clip", "attempt", 0, "chunk"))
            connection.execute("INSERT INTO native_video_conflicts VALUES (?,?,?,?,?,?,?)", ("clip", "attempt", "chunk", 0, "soft", "camera_motion", "models differ"))
            report = json.dumps({"frame_reads": [{"frame_id": "f000", "observation": "coast"}],
                                 "claims": {"camera_motion": "moving"}, "summary": "coast"})
            for role, run_id in (("generator", "g"), ("blind_reviewer", "r")):
                connection.execute("INSERT INTO native_video_runs VALUES (?,?,?,?,?,?,?,?,?,?)", (run_id, "clip", "attempt", role, role, "rev", "b" * 64, "chunk", "[1.5]", report))
            connection.commit()
        self.target["semantic_database_sha256"] = sha256_file(self.database)
        self.coverage = {
            "clip_id": "clip", "attempt_id": "attempt", "segment_index": 0,
            "completed_roles": ["generator", "blind_reviewer"],
            "run_ids": {"generator": "g", "blind_reviewer": "r"},
            "role_models": {
                "generator": {"model_id": "generator", "model_revision": "rev"},
                "blind_reviewer": {"model_id": "blind_reviewer", "model_revision": "rev"},
            },
            "semantic_status": "needs_review", "adjudication_reasons": ["soft_conflict"],
            "conflict_count": 1,
        }
        self.external = {"coverage": {"segments": [self.coverage]}, "review_mode": "standard"}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _build(self):
        with (
            patch("scripts.mac_windows_deepseek_review.load_retrieval_v2_contract", return_value=self.external),
            patch("scripts.mac_windows_deepseek_review.validate_retrieval_v2_database_readonly", return_value={
                "production_ready": True, "test_only": False,
                "database_sha256": sha256_file(self.database),
            }),
            patch("scripts.mac_windows_deepseek_review.validate_candidate_review_workspace_receipt", return_value=self.receipt),
            patch("scripts.mac_windows_deepseek_review.build_candidate_vision_plan", return_value=self.vision_plan),
        ):
            return build_windows_review_intake(
                review_plan=self.review_plan, workspace_receipt=self.receipt,
                contract_path=self.contract, database_path=self.database,
            )

    def test_exact_source_time_model_conflicts_and_frames_remain_pending(self):
        result = self._build()
        row = result["candidates"][0]
        self.assertEqual(row["windows_status"], "needs_review")
        self.assertEqual(row["conflicts"][0]["field"], "camera_motion")
        self.assertEqual(set(row["roles"]), {"generator", "blind_reviewer"})
        self.assertEqual(set(row["windows_facts"]), {
            "stable_facts", "candidate_facts", "disputed_facts", "motion",
            "lighting", "quality", "editor_tags", "provenance",
        })
        self.assertTrue(row["supplemental_required"])
        self.assertTrue(row["human_confirmation_required"])
        self.assertFalse(row["editing_authorized"])
        self.assertFalse(result["editing_authorized"])

    def test_unrelated_old_v9_candidate_is_rejected(self):
        self.target["source_sha256"] = "c" * 64
        with self.assertRaisesRegex(MacEvidenceReviewError, "source hash"):
            self._build()

    def test_wrong_database_and_segment_range_are_rejected(self):
        self.target["semantic_database_sha256"] = "0" * 64
        with self.assertRaisesRegex(MacEvidenceReviewError, "different semantic database"):
            self._build()
        self.target["semantic_database_sha256"] = sha256_file(self.database)
        self.target["segment_end_seconds"] = 4.0
        with self.assertRaisesRegex(MacEvidenceReviewError, "segment time"):
            self._build()

    def test_modified_frame_and_wrong_role_are_rejected(self):
        self.frame.write_bytes(b"different frame")
        with self.assertRaisesRegex(MacEvidenceReviewError, "frame bytes changed"):
            self._build()
        self.vision_plan["batches"][0]["candidates"][0]["frames"][0]["bytes_sha256"] = sha256_file(self.frame)
        self.coverage["role_models"]["generator"]["model_id"] = "other"
        with self.assertRaisesRegex(MacEvidenceReviewError, "model role"):
            self._build()

    def test_symlinked_authority_is_rejected(self):
        link = self.root / "linked.sqlite"
        link.symlink_to(self.database)
        with self.assertRaisesRegex(MacEvidenceReviewError, "symlinks"):
            build_windows_review_intake(
                review_plan=self.review_plan, workspace_receipt=self.receipt,
                contract_path=self.contract, database_path=link,
            )

    def test_bridge_uses_only_active_v2_pair_and_never_authorizes_editing(self):
        review_root = self.root / "runs" / "run-test" / bridge.CANDIDATE_REVIEW_DIRNAME
        review_root.mkdir(parents=True)
        manifest_path = review_root.parent / "manifest.json"
        receipt_path = review_root / bridge.CANDIDATE_WORKSPACE_RECEIPT_FILENAME
        receipt_path.write_text(json.dumps(self.receipt))
        authority = self.root / "semantic_databases" / "accepted"
        authority.mkdir(parents=True)
        database = authority / "semantic-index.sqlite"
        contract = authority / "RETRIEVAL_V2_CONTRACT.json"
        database.write_bytes(self.database.read_bytes())
        contract.write_bytes(self.contract.read_bytes())
        pointer_path = authority.parent / "native-video-retrieval-v2-active.json"
        pointer = {
            "format": "native-video-retrieval-v2-active-database-1",
            "database_path": str(database),
            "database_sha256": sha256_file(database),
            "recall_only": True, "editing_authorized": False,
            "review_mode": "standard",
        }
        pointer_path.write_text(json.dumps(pointer))
        intake = self._build()
        intake["database_sha256"] = sha256_file(database)
        with (
            patch.object(bridge, "_candidate_review_context", return_value=(manifest_path, {"run_id": "run-test"}, self.review_plan)),
            patch.object(bridge, "_summary", return_value={"run_id": "run-test"}),
            patch.object(bridge, "build_windows_review_intake", return_value=intake) as build,
        ):
            result = bridge._preview_windows_evidence_review_command({}, self.root)
            self.assertEqual(build.call_args.kwargs["database_path"], database)
            self.assertEqual(build.call_args.kwargs["contract_path"], contract)
            self.assertFalse(result["intake"]["editing_authorized"])
            self.assertEqual(len(result["supplemental_requests"]), 1)
            pointer["database_sha256"] = "0" * 64
            pointer_path.write_text(json.dumps(pointer))
            with self.assertRaisesRegex(Exception, "pointer does not match"):
                bridge._preview_windows_evidence_review_command({}, self.root)

    def _supplement(self, intake):
        request = supplemental_requests(intake)[0]
        frame_id = request["frames"][0]["frame_id"]
        output = {
            "frame_reads": [{"frame_id": frame_id, "observation": "Coastal houses, snow and a moving aerial camera are visible."}],
            "claims": {
                "indoor_outdoor": "outdoor", "day_night": "day", "people_presence": "absent",
                "camera_motion": "static", "severe_quality_issue": "absent",
                "orientation": "normal", "mirror": "none", "border_fit": "ok",
            },
            "decision": "accepted", "decision_reason": "Coastal establishing view remains in focus.",
            "slot_reasoning": "The visible coast can establish the location before the next shot.",
            "transition_notes": "Cut after the coastline reaches the center of frame.",
            "subject": "Snowy houses and a coastal beach are visible from above.",
            "action": "The aerial camera moves over the houses toward the water.",
            "timing": "The shore appears throughout this selected frame interval.",
            "composition": "The beach divides the built-up foreground from the sea.",
            "movement": "The background drifts slowly while the camera tracks forward.",
            "lighting": "Soft overcast light keeps the snow and water visible.",
            "quality_control": "No crop border, mirror or severe exposure problem is visible.",
            "editorial_use": "A wide opening view before a tighter shot of the town.",
        }
        return [{
            "candidate_id": request["candidate_id"], "model_id": "deepseek-flash",
            "frame_sha256": {frame_id: request["frames"][0]["bytes_sha256"]},
            "output": output,
        }]

    def test_supplement_preserves_disagreement_and_requires_user(self):
        intake = self._build()
        request = supplemental_requests(intake)[0]
        self.assertEqual(request["question_fields"], ["camera_motion"])
        results = self._supplement(intake)
        queue = confirmation_queue(intake, results)
        item = queue["candidates"][0]
        self.assertEqual(item["windows_conflicts"][0]["detail"], "models differ")
        self.assertEqual(item["deepseek_disagreements"][0]["field"], "camera_motion")
        self.assertEqual(item["repaired_frames"][0]["absolute_path"], str(self.frame))
        self.assertFalse(queue["editing_authorized"])
        decision = {
            "candidate_id": item["candidate_id"], "reviewer": "user",
            "decision": "accept", "reason": "I reviewed the repaired frame and accept this shot.",
            "seen_frame_sha256": item["frame_sha256"],
            "acknowledged_conflicts": [
                "windows:0:camera_motion",
                "deepseek:generator:camera_motion",
                "deepseek:blind_reviewer:camera_motion",
            ],
        }
        with self.assertRaisesRegex(MacEvidenceReviewError, "all model disagreements"):
            record_human_decisions(queue, [{**decision, "acknowledged_conflicts": []}])
        receipt = record_human_decisions(queue, [decision])
        self.assertEqual(receipt["decisions"][0]["status"], "confirmed_pending_phase17")
        self.assertFalse(receipt["editing_authorized"])

    def test_clean_windows_consensus_needs_no_deepseek_call(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DELETE FROM native_video_conflicts")
            connection.commit()
        self.target["semantic_database_sha256"] = sha256_file(self.database)
        self.coverage["semantic_status"] = "machine_reviewed"
        self.coverage["adjudication_reasons"] = []
        self.coverage["conflict_count"] = 0
        intake = self._build()
        self.assertEqual(supplemental_requests(intake), [])
        queue = confirmation_queue(intake, [])
        item = queue["candidates"][0]
        receipt = record_human_decisions(queue, [{
            "candidate_id": item["candidate_id"], "reviewer": "user",
            "decision": "accept", "reason": "I inspected the repaired frame.",
            "seen_frame_sha256": item["frame_sha256"],
            "acknowledged_conflicts": [],
        }])
        self.assertFalse(receipt["editing_authorized"])

    def test_bridge_reviews_only_disputes_and_keeps_human_gate(self):
        intake = self._build()
        requests = supplemental_requests(intake)
        run_root = self.root / "run-test"
        review_root = run_root / bridge.CANDIDATE_REVIEW_DIRNAME
        review_root.mkdir(parents=True)
        preview = {
            "intake": intake,
            "supplemental_requests": requests,
            "summary": {"run_id": "run-test"},
        }
        with (
            patch.object(bridge, "_preview_windows_evidence_review_command", return_value=preview),
            patch.object(bridge, "_candidate_review_context", return_value=(run_root / "manifest.json", {}, {})),
            patch.object(bridge, "review_request", return_value=self._supplement(intake)[0]) as review,
            patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "test-token"}),
        ):
            result = bridge._review_windows_evidence_disputes_command({}, self.root)
        review.assert_called_once()
        self.assertEqual(review.call_args.kwargs["workspace_root"], self.root)
        self.assertEqual(result["supplemental_review_count"], 1)
        self.assertEqual(result["status"], "awaiting_human_confirmation")
        self.assertFalse(result["confirmation_queue"]["editing_authorized"])
        self.assertEqual(result["confirmation_queue"]["candidates"][0]["status"], "awaiting_human_confirmation")
        self.assertTrue((review_root / bridge.WINDOWS_CONFIRMATION_QUEUE_FILENAME).is_file())

        item = result["confirmation_queue"]["candidates"][0]
        decisions = [{
            "candidate_id": item["candidate_id"], "reviewer": "user",
            "decision": "accept", "reason": "I inspected the repaired frame and acknowledge the motion disagreement.",
            "seen_frame_sha256": item["frame_sha256"],
            "acknowledged_conflicts": [
                "windows:0:camera_motion", "deepseek:generator:camera_motion",
                "deepseek:blind_reviewer:camera_motion",
            ],
        }]
        with (
            patch.object(bridge, "_preview_windows_evidence_review_command", return_value=preview),
            patch.object(bridge, "_candidate_review_context", return_value=(run_root / "manifest.json", {}, {})),
        ):
            confirmed = bridge._confirm_windows_evidence_command(
                {"decisions_json": json.dumps(decisions)}, self.root
            )
        self.assertFalse(confirmed["editing_authorized"])
        self.assertEqual(confirmed["human_decisions"]["decisions"][0]["status"], "confirmed_pending_phase17")
        self.assertTrue((review_root / bridge.WINDOWS_HUMAN_DECISIONS_FILENAME).is_file())
        self.frame.write_bytes(b"changed after queue")
        with (
            patch.object(bridge, "_preview_windows_evidence_review_command", return_value=preview),
            patch.object(bridge, "_candidate_review_context", return_value=(run_root / "manifest.json", {}, {})),
        ):
            with self.assertRaisesRegex(Exception, "changed after DeepSeek"):
                bridge._confirm_windows_evidence_command({"decisions_json": json.dumps(decisions)}, self.root)

    def test_bridge_clean_consensus_never_sends_frames_or_needs_credential(self):
        run_root = self.root / "clean-run"
        (run_root / bridge.CANDIDATE_REVIEW_DIRNAME).mkdir(parents=True)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DELETE FROM native_video_conflicts")
            connection.commit()
        self.target["semantic_database_sha256"] = sha256_file(self.database)
        self.coverage.update(semantic_status="machine_reviewed", adjudication_reasons=[], conflict_count=0)
        intake = self._build()
        with (
            patch.object(bridge, "_preview_windows_evidence_review_command", return_value={
                "intake": intake, "supplemental_requests": [], "summary": {},
            }),
            patch.object(bridge, "_candidate_review_context", return_value=(run_root / "manifest.json", {}, {})),
            patch.object(bridge, "review_request") as review,
            patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "", "DEEPSEEK_API_KEY": ""}),
        ):
            result = bridge._review_windows_evidence_disputes_command({}, self.root)
        review.assert_not_called()
        self.assertEqual(result["supplemental_review_count"], 0)
        self.assertFalse(result["confirmation_queue"]["editing_authorized"])

    def test_bridge_dispute_without_credential_does_not_send_or_save(self):
        intake = self._build()
        with (
            patch.object(bridge, "_preview_windows_evidence_review_command", return_value={
                "intake": intake, "supplemental_requests": supplemental_requests(intake), "summary": {},
            }),
            patch.object(bridge, "review_request") as review,
            patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "", "DEEPSEEK_API_KEY": ""}),
        ):
            with self.assertRaisesRegex(Exception, "credential is missing"):
                bridge._review_windows_evidence_disputes_command({}, self.root)
        review.assert_not_called()

    def test_supplement_rejects_wrong_model_missing_frames_and_stale_pixels(self):
        intake = self._build()
        result = self._supplement(intake)
        with self.assertRaisesRegex(MacEvidenceReviewError, "coverage"):
            confirmation_queue(intake, [])
        result[0]["model_id"] = "deepseek-v4-pro"
        with self.assertRaisesRegex(MacEvidenceReviewError, "approved DeepSeek"):
            confirmation_queue(intake, result)
        result[0]["model_id"] = "deepseek-flash"
        result[0]["frame_sha256"] = {}
        with self.assertRaisesRegex(MacEvidenceReviewError, "all repaired frame"):
            confirmation_queue(intake, result)
        result = self._supplement(intake)
        self.frame.write_bytes(b"different after model review")
        with self.assertRaisesRegex(MacEvidenceReviewError, "changed after DeepSeek"):
            confirmation_queue(intake, result)

    def test_direct_api_worker_sends_only_selected_frame_and_validates_response(self):
        intake = self._build()
        request = supplemental_requests(intake)[0]
        expected = self._supplement(intake)[0]
        calls = []

        def fake_open(http, timeout):
            calls.append((http, timeout))
            return BytesIO(json.dumps({
                "type": "message", "model": "deepseek-flash",
                "content": [{"type": "text", "text": json.dumps(expected["output"])}],
            }).encode())

        result = review_request(request, workspace_root=self.root, token="test-token", opener=fake_open)
        self.assertEqual(result["candidate_id"], request["candidate_id"])
        self.assertEqual(calls[0][0].full_url, API_URL)
        payload = json.loads(calls[0][0].data)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(sum(block["type"] == "image" for block in payload["messages"][0]["content"]), 1)
        self.assertNotIn("test-token", json.dumps(result))
        request["frames"][0]["bytes_sha256"] = "0" * 64
        with self.assertRaisesRegex(DeepSeekSupplementError, "do not match"):
            review_request(request, workspace_root=self.root, token="test-token", opener=fake_open)

    def test_direct_api_worker_refuses_outside_workspace(self):
        intake = self._build()
        request = supplemental_requests(intake)[0]
        (self.root / "other").mkdir()
        with self.assertRaisesRegex(DeepSeekSupplementError, "inside the workspace"):
            review_request(request, workspace_root=self.root / "other", token="test-token")


if __name__ == "__main__":
    unittest.main()
