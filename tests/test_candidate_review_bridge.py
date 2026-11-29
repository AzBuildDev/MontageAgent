from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from scripts import macos_app_bridge as bridge_module
from scripts.candidate_geometry_job import (
    GEMMA_MODEL_ID,
    GEMMA_MODEL_REVISION,
    RESULT_FILENAME as GEOMETRY_RESULT_FILENAME,
)
from scripts.candidate_geometry_plan import (
    REPAIR_PLAN_FILENAME,
    assemble_candidate_repair_plan,
    geometry_frame_id,
    write_json,
)
from scripts.candidate_vision_job import RESULT_FILENAME as VISION_RESULT_FILENAME
from scripts.candidate_vision_plan import candidate_frame_id
from scripts.editing_blueprint import canonical_sha256
from scripts.local_qwen_vision_provider import DEFAULT_MODEL_ID, DEFAULT_MODEL_REVISION
from scripts.production_run import resume_production_run, save_production_run
from scripts.semantic_frame_contract import sha256_file
from tests import test_candidate_review_workspace as workspace_module


class CandidateReviewBridgeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workspace_module.CandidateReviewWorkspaceTests(
            "test_mixed_fps_roundtrip_produces_verified_repaired_workspace"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.run_id = self.fixture.manifest["run_id"]
        self.manifest_path = self.root / self.run_id / "manifest.json"
        save_production_run(self.manifest_path, self.fixture.manifest)
        self.initial_manifest_bytes = self.manifest_path.read_bytes()
        self.common = {
            "workspace_root": str(self.root),
            "run_root": str(self.root),
            "run_id": self.run_id,
        }

    def call(self, command: str, **params) -> dict:
        return json.loads(
            bridge_module.handle_line(
                json.dumps({"command": command, "params": {**self.common, **params}}) + "\n"
            )
        )

    @staticmethod
    def _rebind_execution(execution: dict, handoff: dict) -> dict:
        rebound = copy.deepcopy(execution)
        rebound["handoff"] = copy.deepcopy(handoff)
        for row, step in zip(rebound["results"], handoff["request_steps"]):
            row["sequence"] = step["sequence"]
            row["tool"] = step["tool"]
            row["action"] = step["action"]
        return rebound

    def _capture_execution(self, handoff: dict) -> dict:
        rows = []
        for batch in handoff["batches"]:
            candidates = []
            output_directory = Path(batch["params"]["output_directory"])
            for request in batch["params"]["candidates"]:
                frames = []
                for planned in request["frames"]:
                    path = output_directory / f"{request['candidate_id'][:8]}-{planned['index']}.png"
                    path.write_bytes(f"bridge-raw-{request['candidate_id']}-{planned['index']}".encode())
                    frames.append({
                        "index": planned["index"],
                        "record_frame": planned["record_frame"],
                        "expected_source_frame": planned["expected_source_frame"],
                        "time_seconds": planned["source_time_seconds"],
                        "timecode": f"00:00:20:{planned['index']:02d}",
                        "absolute_path": str(path),
                        "bytes_sha256": sha256_file(path),
                    })
                candidates.append({
                    **{key: request[key] for key in (
                        "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                        "record_start_frame", "record_end_frame", "source_start_frame", "source_end_frame",
                    )},
                    "transform_before": {"RotationAngle": 0.0, "FlipX": False, "FlipY": False},
                    "crop_before": {"CropLeft": 0.0, "CropRight": 0.0, "CropTop": 0.0, "CropBottom": 0.0},
                    "frames": frames,
                })
            rows.append({
                "batch_id": batch["batch_id"],
                "tool": batch["tool"],
                "action": batch["action"],
                "result": {
                    "success": True,
                    "kind": "candidate_review_capture_receipt",
                    "timeline_id": handoff["review_workspace"]["duplicate_timeline_id"],
                    "timeline_name": handoff["review_workspace"]["duplicate_timeline_name"],
                    "candidate_count": len(candidates),
                    "candidates": candidates,
                },
            })
        return {"schema_version": 1, "handoff": copy.deepcopy(handoff), "batch_results": rows}

    @staticmethod
    def _geometry_output(candidate: dict, tag: str) -> dict:
        frame_ids = [geometry_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        return {
            "frame_reads": [
                {"frame_id": frame_id, "observation": f"{tag} sees upright edges and a filled frame in {frame_id}"}
                for frame_id in frame_ids
            ],
            "orientation_correction": "none",
            "mirror_correction": "none",
            "border_status": "ok",
            "confidence": "high",
            "rationale": f"{tag} checked visible verticals, faces, text direction, and all four image edges.",
        }

    def _write_geometry_result(self, job: dict) -> Path:
        generator = []
        reviewer = []
        for batch in job["plan"]["batches"]:
            for candidate in batch["candidates"]:
                generator.append({"candidate_id": candidate["candidate_id"], "output": self._geometry_output(candidate, "qwen")})
                reviewer.append({"candidate_id": candidate["candidate_id"], "output": self._geometry_output(candidate, "gemma")})
        capture_path = Path(job["capture_bundle_path"])
        capture = json.loads(capture_path.read_text())
        repair_plan = assemble_candidate_repair_plan(
            review_plan=job["review_plan"],
            capture_bundle=capture,
            geometry_plan=job["plan"],
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=capture_path.parent / "repaired_frames",
        )
        repair_path = write_json(capture_path.parent / REPAIR_PLAN_FILENAME, repair_plan)
        result = {
            "schema_version": 1,
            "job_kind": "candidate_geometry_review",
            "job_id": job["job_id"],
            "status": "repair_plan_ready",
            "provider": "local_qwen",
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "run_id": job["run_id"],
            "manifest_sha256": job["manifest_sha256"],
            "capture_bundle_path": str(capture_path),
            "review_plan": job["review_plan"],
            "plan": job["plan"],
            "generator_outputs": generator,
            "blind_review_outputs": reviewer,
            "conflicts": [],
            "repair_plan_path": str(repair_path),
        }
        return write_json(capture_path.parent / GEOMETRY_RESULT_FILENAME, result)

    def _repair_execution(self, handoff: dict) -> dict:
        rows = []
        for batch in handoff["batches"]:
            candidates = []
            output_directory = Path(batch["params"]["output_directory"])
            for request in batch["params"]["candidates"]:
                frames = []
                for planned in request["frames"]:
                    path = output_directory / f"{request['candidate_id'][:8]}-{planned['index']}.png"
                    path.write_bytes(f"bridge-repaired-{request['candidate_id']}-{planned['index']}".encode())
                    frames.append({
                        "index": planned["index"],
                        "record_frame": planned["record_frame"],
                        "expected_source_frame": planned["expected_source_frame"],
                        "time_seconds": planned["source_time_seconds"],
                        "timecode": f"00:00:20:{planned['index']:02d}",
                        "absolute_path": str(path),
                        "bytes_sha256": sha256_file(path),
                    })
                repair = {
                    "status": request["repair_status"],
                    "duplicate_timeline_id": handoff["review_workspace"]["duplicate_timeline_id"],
                    "timeline_item_id": request["timeline_item_id"],
                    "marker_id": request["marker_id"],
                    "transform_before": request["transform_before"],
                    "crop_before": request["crop_before"],
                    "transform_after": {**request["transform_before"], **request["transform_updates"]},
                    "crop_after": {**request["crop_before"], **request["crop_updates"]},
                    "verification_status": "verified",
                }
                repair["receipt_sha256"] = canonical_sha256(repair)
                candidates.append({
                    **{key: request[key] for key in (
                        "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                        "source_start_frame", "source_end_frame",
                    )},
                    "picture_repair": repair,
                    "frames": frames,
                })
            rows.append({
                "batch_id": batch["batch_id"],
                "tool": batch["tool"],
                "action": batch["action"],
                "result": {
                    "success": True,
                    "kind": "candidate_review_repair_receipt",
                    "status": "repaired_frames_verified",
                    "timeline_id": handoff["review_workspace"]["duplicate_timeline_id"],
                    "timeline_name": handoff["review_workspace"]["duplicate_timeline_name"],
                    "candidate_count": len(candidates),
                    "candidates": candidates,
                    "_versioning": {"analysis_run_id": "bridge-review", "archived": True},
                },
            })
        return {"schema_version": 1, "handoff": copy.deepcopy(handoff), "batch_results": rows}

    @staticmethod
    def _vision_output(candidate: dict, tag: str) -> dict:
        frame_ids = [candidate_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        return {
            "frame_reads": [
                {"frame_id": frame_id, "observation": f"{tag} reads a person crossing a wet street beside storefront detail in {frame_id}"}
                for frame_id in frame_ids
            ],
            "claims": {
                "indoor_outdoor": "outdoor",
                "day_night": "day",
                "people_presence": "present",
                "camera_motion": "moving",
                "severe_quality_issue": "absent",
                "orientation": "normal",
                "mirror": "none",
                "border_fit": "ok",
            },
            "decision": "accepted",
            "decision_reason": "clear stable action supports the requested beat",
            "slot_reasoning": "the visible crossing action and wide scale match the requested opening beat",
            "transition_notes": "cut after the subject completes the visible crossing movement",
            "subject": f"{tag} sees one person beside the wet street",
            "action": "the person crosses from left toward a brighter storefront",
            "timing": "movement develops across the ordered review frames",
            "composition": "wide street view with the subject held in the left third",
            "movement": "slow lateral subject motion with a steady camera",
            "lighting": "soft daylight reflects from the wet pavement",
            "quality_control": "focus and exposure remain usable with no visible border",
            "editorial_use": "usable as an establishing opening before a closer detail",
        }

    def _write_vision_result(self, job: dict) -> Path:
        generator = []
        reviewer = []
        for batch in job["plan"]["batches"]:
            for candidate in batch["candidates"]:
                generator.append({"candidate_id": candidate["candidate_id"], "output": self._vision_output(candidate, "qwen")})
                reviewer.append({"candidate_id": candidate["candidate_id"], "output": self._vision_output(candidate, "gemma")})
        result = {
            "schema_version": 1,
            "job_kind": "candidate_frame_review",
            "job_id": job["job_id"],
            "status": "review_completed",
            "provider": "local_qwen",
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "run_id": job["run_id"],
            "manifest_sha256": job["manifest_sha256"],
            "workspace_receipt_path": job["workspace_receipt_path"],
            "review_plan": job["review_plan"],
            "plan": job["plan"],
            "generator_outputs": generator,
            "blind_review_outputs": reviewer,
            "conflicts": [],
        }
        return write_json(Path(job["workspace_receipt_path"]).parent / VISION_RESULT_FILENAME, result)

    def test_bridge_runs_candidate_workspace_to_phase17_preview_then_existing_attach(self):
        bootstrap = self.call("build_candidate_review_bootstrap_handoff")
        self.assertTrue(bootstrap["ok"], bootstrap)
        duplicate = self.call(
            "build_candidate_review_duplicate_handoff",
            preflight_execution=self.fixture.bootstrap_execution,
        )
        self.assertTrue(duplicate["ok"], duplicate)
        assembly = self.call(
            "build_candidate_review_assembly_handoff",
            preflight_execution=self.fixture.bootstrap_execution,
            duplicate_execution=self.fixture.duplicate_execution,
        )
        self.assertTrue(assembly["ok"], assembly)
        assembly_execution = self._rebind_execution(
            self.fixture.assembly_execution, assembly["result"]["handoff"]
        )
        capture = self.call(
            "build_candidate_review_capture_handoff",
            preflight_execution=self.fixture.bootstrap_execution,
            duplicate_execution=self.fixture.duplicate_execution,
            assembly_execution=assembly_execution,
        )
        self.assertTrue(capture["ok"], capture)
        capture_execution = self._capture_execution(capture["result"]["handoff"])
        completed_capture = self.call(
            "complete_candidate_review_capture",
            preflight_execution=self.fixture.bootstrap_execution,
            duplicate_execution=self.fixture.duplicate_execution,
            assembly_execution=assembly_execution,
            capture_execution=capture_execution,
        )
        self.assertTrue(completed_capture["ok"], completed_capture)
        self.assertEqual(self.manifest_path.read_bytes(), self.initial_manifest_bytes)

        geometry_result_path = self._write_geometry_result(completed_capture["result"]["job"])
        geometry = self.call("import_candidate_geometry_result", result_path=str(geometry_result_path))
        self.assertTrue(geometry["ok"], geometry)
        repair_execution = self._repair_execution(geometry["result"]["handoff"])
        repaired = self.call(
            "complete_candidate_review_repairs",
            result_path=str(geometry_result_path),
            repair_execution=repair_execution,
        )
        self.assertTrue(repaired["ok"], repaired)

        vision_result_path = self._write_vision_result(repaired["result"]["job"])
        preview = self.call("import_candidate_vision_result", result_path=str(vision_result_path))
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["result"]["status"], "phase17_bundle_preview_ready")
        self.assertTrue(preview["result"]["review_workbench"]["import_ready"])
        self.assertEqual(preview["result"]["review_workbench"]["accepted_count"], 1)
        self.assertEqual(self.manifest_path.read_bytes(), self.initial_manifest_bytes)

        attached = self.call(
            "attach_phase17_review",
            review_bundle_path=preview["result"]["review_bundle_path"],
        )
        self.assertTrue(attached["ok"], attached)
        resumed = resume_production_run(self.manifest_path)
        self.assertNotEqual(self.manifest_path.read_bytes(), self.initial_manifest_bytes)
        self.assertEqual(resumed["stages"]["candidate_review"]["status"], "proposed")
        self.assertEqual(resumed["next_action"], "await_approval:candidate_review")

    def test_stale_geometry_result_and_unknown_params_do_not_touch_manifest(self):
        response = self.call("build_candidate_review_bootstrap_handoff", prompt="arbitrary")
        self.assertFalse(response["ok"])
        self.assertIn("unsupported", response["error"]["message"])
        missing = self.call(
            "import_candidate_geometry_result",
            result_path=str(self.root / "elsewhere.json"),
        )
        self.assertFalse(missing["ok"])
        self.assertEqual(self.manifest_path.read_bytes(), self.initial_manifest_bytes)


if __name__ == "__main__":
    unittest.main()
