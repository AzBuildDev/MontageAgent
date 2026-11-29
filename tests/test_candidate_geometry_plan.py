from __future__ import annotations

import copy
import json
import tempfile
import types
import unittest
from pathlib import Path

from scripts.blueprint_match import build_candidate_set
from scripts.candidate_geometry_job import CandidateGeometryJobRunner, build_job, validate_result
from scripts.candidate_geometry_plan import (
    CandidateGeometryPlanError,
    assemble_candidate_repair_plan,
    build_candidate_geometry_plan,
    candidate_geometry_output_schema,
    geometry_frame_id,
    validate_candidate_capture_bundle,
    validate_candidate_geometry_output,
    validate_candidate_geometry_plan,
)
from scripts.local_qwen_vision_provider import VisionEvidence, VisionObservation
from scripts.phase17_contracts import build_candidate_review_plan
from scripts.semantic_frame_contract import sha256_file
from tests.test_phase16 import blueprint_for, inventory_in_temp


class CandidateGeometryPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.db, self.inventory = inventory_in_temp()
        self.root = Path(self.temp.name)
        blueprint = blueprint_for(
            self.inventory,
            {
                "id": "r",
                "field": "environment.context",
                "accepted_values": ["outdoor", "indoor"],
                "required": True,
                "match": "exact",
                "eligibility_layer": "stable_only",
            },
            target=5,
        )
        candidates = build_candidate_set(blueprint, self.inventory, top_k=2)
        self.review_plan = build_candidate_review_plan(blueprint, candidates, self.inventory)
        self.capture = self._capture_bundle()
        self.plan = build_candidate_geometry_plan(self.review_plan, self.capture)

    def tearDown(self):
        self.temp.cleanup()

    def _capture_bundle(self):
        batches = []
        sequence = 0
        for batch in self.review_plan["batches"]:
            rows = []
            for target in batch["targets"]:
                sequence += 1
                record_start = 1000 + sequence * 100
                source_start = 200 + sequence * 50
                duration_frames = 48
                duration_seconds = target["source_end_seconds"] - target["source_start_seconds"]
                frames = []
                for index, fraction in enumerate((0.25, 0.75), 1):
                    relative_frame = 12 if index == 1 else 36
                    path = self.root / f"raw-{sequence}-{index}.png"
                    path.write_bytes(f"raw candidate {sequence} frame {index}".encode())
                    frames.append({
                        "index": index,
                        "record_frame": record_start + relative_frame,
                        "expected_source_frame": source_start + relative_frame,
                        "time_seconds": target["source_start_seconds"] + duration_seconds * fraction,
                        "timecode": f"00:00:{sequence:02d}:{relative_frame % 24:02d}",
                        "absolute_path": str(path),
                        "bytes_sha256": sha256_file(path),
                    })
                rows.append({
                    "candidate_id": target["candidate_id"],
                    "slot_id": target["slot_id"],
                    "timeline_item_id": f"item-{sequence}",
                    "track_index": 2,
                    "item_index": sequence - 1,
                    "media_pool_item_id": f"media-{sequence}",
                    "record_start_frame": record_start,
                    "record_end_frame": record_start + duration_frames,
                    "source_start_frame": source_start,
                    "source_end_frame": source_start + duration_frames,
                    "transform_before": {"RotationAngle": 0.0, "FlipX": False, "FlipY": False},
                    "crop_before": {"CropLeft": 0.0, "CropRight": 0.0, "CropTop": 0.0, "CropBottom": 0.0},
                    "frames": frames,
                })
            batches.append({"batch_id": batch["batch_id"], "candidates": rows})
        return {
            "schema_version": 1,
            "kind": "candidate_review_capture_bundle",
            "status": "captured_frames_verified",
            "run_id": "run-candidate-geometry",
            "manifest_sha256": "a" * 64,
            "review_workspace": {
                "project_id": "project-1",
                "project_name": "Project",
                "original_timeline_id": "timeline-original",
                "original_timeline_name": "Original",
                "duplicate_timeline_id": "timeline-review",
                "duplicate_timeline_name": "Original Montage Candidate Review",
            },
            "batches": batches,
        }

    def _output(self, candidate, *, orientation="none", mirror="none", border="ok", confidence="high", tag="qwen"):
        ids = [geometry_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        return {
            "frame_reads": [
                {"frame_id": frame_id, "observation": f"{tag} sees upright building edges and no empty border in {frame_id}"}
                for frame_id in ids
            ],
            "orientation_correction": orientation,
            "mirror_correction": mirror,
            "border_status": border,
            "confidence": confidence,
            "rationale": f"{tag} independently checked verticals, faces, text direction, and image edges.",
        }

    def _outputs(self, **overrides):
        generator, reviewer = [], []
        for batch in self.plan["batches"]:
            for candidate in batch["candidates"]:
                generator.append({"candidate_id": candidate["candidate_id"], "output": self._output(candidate, **overrides)})
                reviewer.append({"candidate_id": candidate["candidate_id"], "output": self._output(candidate, tag="gemma", **overrides)})
        return generator, reviewer

    def test_capture_and_plan_preserve_resolve_frame_binding(self):
        validate_candidate_capture_bundle(self.capture, self.review_plan)
        validate_candidate_geometry_plan(self.plan, self.review_plan, self.capture)
        self.assertEqual(self.plan["total_candidates"], self.review_plan["total_candidates"])
        self.assertNotIn("plan_sha256", self.plan)
        changed = copy.deepcopy(self.capture)
        Path(changed["batches"][0]["candidates"][0]["frames"][0]["absolute_path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(CandidateGeometryPlanError, "frame bytes changed"):
            validate_candidate_capture_bundle(changed, self.review_plan)

    def test_geometry_output_schema_requires_exact_order(self):
        candidate = self.plan["batches"][0]["candidates"][0]
        ids = [geometry_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        output = self._output(candidate, orientation="rotate_90_cw")
        validate_candidate_geometry_output(output, ids, context="candidate")
        self.assertFalse(candidate_geometry_output_schema(ids)["additionalProperties"])
        output["frame_reads"].reverse()
        with self.assertRaisesRegex(CandidateGeometryPlanError, "out of order"):
            validate_candidate_geometry_output(output, ids, context="candidate")

    def test_consensus_creates_only_explicit_rotation_and_no_fit_guess(self):
        generator, reviewer = self._outputs(orientation="rotate_90_cw")
        repair = assemble_candidate_repair_plan(
            review_plan=self.review_plan,
            capture_bundle=self.capture,
            geometry_plan=self.plan,
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=self.root / "repair-workspace",
        )
        self.assertEqual(repair["status"], "ready_for_controlled_execution")
        requests = [row for batch in repair["batches"] for row in batch["params"]["candidates"]]
        self.assertTrue(all(row["repair_status"] == "repaired" for row in requests))
        self.assertTrue(all(row["transform_updates"] == {"RotationAngle": 90.0} for row in requests))
        self.assertTrue(all(row["crop_updates"] == {} for row in requests))
        self.assertTrue(all(Path(batch["params"]["output_directory"]).is_dir() for batch in repair["batches"]))

    def test_disagreement_or_visible_border_is_unresolved_without_mutation(self):
        generator, reviewer = self._outputs()
        reviewer[0]["output"]["orientation_correction"] = "rotate_180"
        generator[1]["output"]["border_status"] = "visible_border"
        reviewer[1]["output"]["border_status"] = "visible_border"
        repair = assemble_candidate_repair_plan(
            review_plan=self.review_plan,
            capture_bundle=self.capture,
            geometry_plan=self.plan,
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=self.root / "repair-conflicts",
        )
        requests = [row for batch in repair["batches"] for row in batch["params"]["candidates"]]
        self.assertTrue(all(row["repair_status"] == "unresolved_rejected" for row in requests[:2]))
        self.assertTrue(all(row["transform_updates"] == {} and row["crop_updates"] == {} for row in requests[:2]))
        self.assertEqual(repair["conflicts"][0]["field"], "orientation_correction")

    def test_geometry_runner_persists_result_and_repair_plan(self):
        capture_path = self.root / "candidate_review_capture_bundle.json"
        capture_path.write_text(json.dumps(self.capture), encoding="utf-8")
        job = build_job(job_id="candidate-geometry-job", review_plan=self.review_plan, capture_bundle_path=capture_path)
        test_case = self

        class FakeQwen:
            def run_plan(self, plan, *, on_item_started=None, on_observation=None):
                observations = []
                by_id = {row["candidate_id"]: row for batch in test_case.plan["batches"] for row in batch["candidates"]}
                for index, task in enumerate(plan.tasks):
                    if on_item_started:
                        on_item_started(index, task)
                    observation = VisionObservation(
                        item_id=task.item_id,
                        input_kind="frames",
                        report=test_case._output(by_id[task.item_id]),
                        evidence=tuple(
                            VisionEvidence(i, task.frame_paths[i], task.frame_times[i], "frame", task.frame_sha256[i], task.frame_ids[i])
                            for i in range(len(task.frame_paths))
                        ),
                    )
                    observations.append(observation)
                    if on_observation:
                        on_observation(index, observation)
                return types.SimpleNamespace(status="completed", error=None, observations=tuple(observations))

            def cancel(self): return True
            def unload(self): return True

        class FakeReviewer:
            def run_plan(self, plan, *, on_item_started=None, on_output=None):
                by_id = {row["candidate_id"]: row for batch in test_case.plan["batches"] for row in batch["candidates"]}
                outputs = []
                for index, task in enumerate(plan.tasks):
                    if on_item_started:
                        on_item_started(index, task)
                    output = test_case._output(by_id[task.item_id], tag="gemma")
                    outputs.append(output)
                    if on_output:
                        on_output(index, task, output)
                return outputs

            def cancel(self): return True
            def unload(self): return True

        events = []
        runner = CandidateGeometryJobRunner(
            job,
            emit=events.append,
            qwen_factory=FakeQwen,
            reviewer_factory=FakeReviewer,
        )
        result_path = runner.run()
        result, _ = validate_result(json.loads(result_path.read_text()), capture_path)
        self.assertEqual(result["status"], "repair_plan_ready")
        self.assertTrue(Path(result["repair_plan_path"]).is_file())
        self.assertEqual(
            [row["review_kind"] for row in events if row["type"] == "review_started"],
            ["qwen_geometry", "gemma_geometry_blind_review"],
        )


if __name__ == "__main__":
    unittest.main()
