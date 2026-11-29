from __future__ import annotations

import copy
import json
import tempfile
import types
import unittest
from pathlib import Path

from scripts.blueprint_match import build_candidate_set
from scripts.candidate_vision_job import (
    CandidateVisionJobError,
    CandidateVisionJobRunner,
    build_job,
    load_result as load_candidate_result,
    validate_job,
)
from scripts.candidate_vision_plan import (
    CandidateVisionPlanError,
    assemble_candidate_review_bundle,
    build_candidate_vision_plan,
    candidate_frame_id,
    compare_candidate_claims,
    validate_candidate_model_output,
    validate_candidate_review_workspace_receipt,
    validate_candidate_vision_plan,
)
from scripts.editing_blueprint import canonical_sha256
from scripts.local_qwen_vision_provider import VisionEvidence, VisionObservation
from scripts.phase17_contracts import (
    build_candidate_review_plan,
    validate_candidate_frame_manifest,
    validate_candidate_review_result,
)
from scripts.semantic_frame_contract import sha256_file
from tests.test_phase16 import blueprint_for, inventory_in_temp


class CandidateVisionPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.db, self.inventory = inventory_in_temp()
        self.root = Path(self.temp.name)
        self.blueprint = blueprint_for(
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
        self.candidates = build_candidate_set(self.blueprint, self.inventory, top_k=2)
        self.review_plan = build_candidate_review_plan(self.blueprint, self.candidates, self.inventory)
        self.manifest_sha = "a" * 64
        self.receipt = self._workspace_receipt()
        self.vision_plan = build_candidate_vision_plan(self.review_plan, self.receipt)

    def tearDown(self):
        self.temp.cleanup()

    def _workspace_receipt(self) -> dict:
        batches = []
        for batch in self.review_plan["batches"]:
            rows = []
            for position, target in enumerate(batch["targets"], 1):
                duration = target["source_end_seconds"] - target["source_start_seconds"]
                times = [
                    target["source_start_seconds"] + duration * 0.25,
                    target["source_start_seconds"] + duration * 0.75,
                ]
                frames = []
                for frame_index, timestamp in enumerate(times, 1):
                    path = self.root / f"{target['candidate_id']}-{frame_index}.png"
                    path.write_bytes(f"candidate-{position}-frame-{frame_index}".encode())
                    frames.append(
                        {
                            "index": frame_index,
                            "time_seconds": timestamp,
                            "absolute_path": str(path),
                            "bytes_sha256": sha256_file(path),
                        }
                    )
                repair = {
                    "status": "checked_no_change",
                    "duplicate_timeline_id": "timeline-review",
                    "timeline_item_id": f"item-{position}",
                    "marker_id": f"repair-{position}",
                    "transform_before": {"RotationAngle": 0, "FlipX": False, "FlipY": False},
                    "crop_before": {"CropLeft": 0, "CropRight": 0, "CropTop": 0, "CropBottom": 0},
                    "transform_after": {"RotationAngle": 0, "FlipX": False, "FlipY": False},
                    "crop_after": {"CropLeft": 0, "CropRight": 0, "CropTop": 0, "CropBottom": 0},
                    "verification_status": "verified",
                }
                repair["receipt_sha256"] = canonical_sha256(repair)
                rows.append(
                    {
                        "candidate_id": target["candidate_id"],
                        "slot_id": target["slot_id"],
                        "timeline_item_id": f"item-{position}",
                        "track_index": 2,
                        "item_index": position - 1,
                        "media_pool_item_id": f"media-{position}",
                        "source_start_seconds": target["source_start_seconds"],
                        "source_end_seconds": target["source_end_seconds"],
                        "picture_repair": repair,
                        "frames": frames,
                    }
                )
            batches.append({"batch_id": batch["batch_id"], "candidates": rows})
        return {
            "schema_version": 1,
            "kind": "candidate_review_workspace_receipt",
            "status": "repaired_frames_verified",
            "run_id": "run-candidate-vision",
            "manifest_sha256": self.manifest_sha,
            "review_workspace": {
                "project_id": "project-1",
                "project_name": "Project",
                "original_timeline_id": "timeline-original",
                "original_timeline_name": "Original",
                "duplicate_timeline_id": "timeline-review",
                "duplicate_timeline_name": "Original Montage Review",
            },
            "batches": batches,
        }

    def _output(self, candidate: dict, *, accepted: bool = True, field_tag: str = "generator") -> dict:
        frame_ids = [candidate_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        return {
            "frame_reads": [
                {"frame_id": frame_id, "observation": f"{field_tag} reads concrete person and street detail in {frame_id}"}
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
            "decision": "accepted" if accepted else "rejected",
            "decision_reason": "clear stable action supports the requested beat" if accepted else "visible shake makes the action unusable",
            "slot_reasoning": "the visible action and scale match the requested opening beat",
            "transition_notes": "cut after the subject completes the visible crossing movement",
            "subject": f"{field_tag} sees one person beside the wet street",
            "action": "the person crosses from left toward the brighter storefront",
            "timing": "movement develops across both ordered review frames",
            "composition": "wide street view with the subject held in the left third",
            "movement": "slow lateral subject motion with a steady camera",
            "lighting": "soft daylight reflects from the wet pavement",
            "quality_control": "focus and exposure remain usable with no visible border",
            "editorial_use": "usable as an establishing opening before a closer detail",
        }

    def _outputs(self) -> tuple[list[dict], list[dict]]:
        generator, reviewer = [], []
        for batch in self.vision_plan["batches"]:
            for candidate in batch["candidates"]:
                generator.append({"candidate_id": candidate["candidate_id"], "output": self._output(candidate)})
                reviewer.append({"candidate_id": candidate["candidate_id"], "output": self._output(candidate, field_tag="reviewer")})
        return generator, reviewer

    def test_workspace_receipt_and_plan_preserve_exact_batch_frame_order(self):
        validate_candidate_review_workspace_receipt(self.receipt, self.review_plan)
        self.assertEqual(self.vision_plan["batch_count"], self.review_plan["batch_count"])
        self.assertEqual(self.vision_plan["total_candidates"], self.review_plan["total_candidates"])
        self.assertNotIn("candidate_vision_plan_sha256", self.vision_plan)
        validate_candidate_vision_plan(self.vision_plan, self.review_plan, self.receipt)
        flattened = [row["candidate_id"] for batch in self.vision_plan["batches"] for row in batch["candidates"]]
        expected = [row["candidate_id"] for batch in self.review_plan["batches"] for row in batch["targets"]]
        self.assertEqual(flattened, expected)

    def test_workspace_rejects_stale_frame_bytes_and_fake_no_change_repair(self):
        stale = copy.deepcopy(self.receipt)
        Path(stale["batches"][0]["candidates"][0]["frames"][0]["absolute_path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(CandidateVisionPlanError, "frame bytes changed"):
            validate_candidate_review_workspace_receipt(stale, self.review_plan)

        self.receipt = self._workspace_receipt()
        changed = copy.deepcopy(self.receipt)
        repair = changed["batches"][0]["candidates"][0]["picture_repair"]
        repair["transform_after"]["RotationAngle"] = 90
        repair["receipt_sha256"] = canonical_sha256({key: value for key, value in repair.items() if key != "receipt_sha256"})
        with self.assertRaisesRegex(CandidateVisionPlanError, "no-change repair modified"):
            validate_candidate_review_workspace_receipt(changed, self.review_plan)

    def test_model_output_requires_every_frame_in_order_and_concrete_visuals(self):
        candidate = self.vision_plan["batches"][0]["candidates"][0]
        output = self._output(candidate)
        frame_ids = [candidate_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
        validate_candidate_model_output(output, frame_ids, context="candidate")
        reversed_reads = copy.deepcopy(output)
        reversed_reads["frame_reads"].reverse()
        with self.assertRaisesRegex(CandidateVisionPlanError, "out of order"):
            validate_candidate_model_output(reversed_reads, frame_ids, context="candidate")
        generic = copy.deepcopy(output)
        generic["subject"] = "b-roll shot"
        generic["action"] = "suitable for montage"
        with self.assertRaisesRegex(CandidateVisionPlanError, "generic"):
            validate_candidate_model_output(generic, frame_ids, context="candidate")

    def test_hard_geometry_and_decision_conflicts_are_deterministic(self):
        left = self._output(self.vision_plan["batches"][0]["candidates"][0])["claims"]
        right = copy.deepcopy(left)
        right["orientation"] = "rotate_90_cw"
        right["border_fit"] = "needs_fit"
        fields = [row["field"] for row in compare_candidate_claims("candidate", left, right)]
        self.assertEqual(fields, ["orientation", "border_fit"])

    def test_assembler_selects_one_ranked_candidate_and_builds_strict_phase17_bundle(self):
        generator, reviewer = self._outputs()
        bundle = assemble_candidate_review_bundle(
            review_plan=self.review_plan,
            workspace_receipt=self.receipt,
            vision_plan=self.vision_plan,
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=self.root / "candidate-output",
            reviewer_model_id="gemma-test",
            reviewer_model_revision="b" * 64,
        )
        self.assertEqual(bundle["schema_version"], 1)
        results = [row for batch in bundle["batches"] for row in batch["review_results"]]
        accepted = [row for row in results if row["status"] == "accepted"]
        rejected = [row for row in results if row["status"] == "rejected"]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(rejected), len(results) - 1)
        manifests = {key: value for batch in bundle["batches"] for key, value in batch["manifests"].items()}
        self.assertEqual(set(manifests), {accepted[0]["candidate_id"]})
        target = next(row for batch in self.review_plan["batches"] for row in batch["targets"] if row["candidate_id"] == accepted[0]["candidate_id"])
        validate_candidate_frame_manifest(manifests[accepted[0]["candidate_id"]], target)
        validate_candidate_review_result(accepted[0], target, manifests[accepted[0]["candidate_id"]])

    def test_overlapping_candidates_are_selected_in_blueprint_coverage_order(self):
        review_plan = copy.deepcopy(self.review_plan)
        receipt = copy.deepcopy(self.receipt)
        targets = [row for batch in review_plan["batches"] for row in batch["targets"]]
        candidates = [row for batch in receipt["batches"] for row in batch["candidates"]]
        self.assertGreaterEqual(len(targets), 2)
        targets[0]["slot_id"] = "z-opening"
        targets[1]["slot_id"] = "a-closing"
        candidates[0]["slot_id"] = "z-opening"
        candidates[1]["slot_id"] = "a-closing"
        targets[1]["source_sha256"] = targets[0]["source_sha256"]
        targets[1]["source_start_seconds"] = targets[0]["source_start_seconds"]
        targets[1]["source_end_seconds"] = targets[0]["source_end_seconds"]
        candidates[1]["source_start_seconds"] = candidates[0]["source_start_seconds"]
        candidates[1]["source_end_seconds"] = candidates[0]["source_end_seconds"]
        for left, right in zip(candidates[0]["frames"], candidates[1]["frames"]):
            right["time_seconds"] = left["time_seconds"]
        review_plan["coverage"] = [
            {"slot_id": "z-opening", "required": True, "candidate_count": 1},
            {"slot_id": "a-closing", "required": True, "candidate_count": 1},
        ]
        vision_plan = build_candidate_vision_plan(review_plan, receipt)
        generator, reviewer = [], []
        for batch in vision_plan["batches"]:
            for candidate in batch["candidates"]:
                generator.append({"candidate_id": candidate["candidate_id"], "output": self._output(candidate)})
                reviewer.append({"candidate_id": candidate["candidate_id"], "output": self._output(candidate, field_tag="reviewer")})
        bundle = assemble_candidate_review_bundle(
            review_plan=review_plan,
            workspace_receipt=receipt,
            vision_plan=vision_plan,
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=self.root / "coverage-order",
            reviewer_model_id="gemma-test",
            reviewer_model_revision="b" * 64,
        )
        accepted = [
            row
            for batch in bundle["batches"]
            for row in batch["review_results"]
            if row["status"] == "accepted"
        ]
        self.assertEqual([row["slot_id"] for row in accepted], ["z-opening"])

    def test_conflicted_required_slot_emits_one_blocking_gap_and_no_manifest(self):
        generator, reviewer = self._outputs()
        for row in reviewer:
            row["output"]["decision"] = "rejected"
            row["output"]["decision_reason"] = "blind review found unstable framing"
        bundle = assemble_candidate_review_bundle(
            review_plan=self.review_plan,
            workspace_receipt=self.receipt,
            vision_plan=self.vision_plan,
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=self.root / "candidate-conflict",
            reviewer_model_id="gemma-test",
            reviewer_model_revision="b" * 64,
        )
        results = [row for batch in bundle["batches"] for row in batch["review_results"]]
        self.assertEqual(sum(row["status"] == "blocking_gap" for row in results), 1)
        self.assertEqual(sum(row["status"] == "accepted" for row in results), 0)
        self.assertTrue(all(not batch["manifests"] for batch in bundle["batches"]))

    def test_candidate_job_is_closed_and_bound_to_workspace(self):
        receipt_path = self.root / "candidate_review_workspace_receipt.json"
        receipt_path.write_text(json.dumps(self.receipt), encoding="utf-8")
        job = build_job(job_id="candidate-run-candidate-vision", review_plan=self.review_plan, workspace_receipt_path=receipt_path)
        self.assertEqual(validate_job(job), job)
        extra = copy.deepcopy(job)
        extra["prompt"] = "arbitrary"
        with self.assertRaisesRegex(Exception, "shape is not closed"):
            validate_job(extra)

    def test_candidate_runner_streams_qwen_and_gemma_then_persists_closed_result(self):
        receipt_path = self.root / "candidate_review_workspace_receipt.json"
        receipt_path.write_text(json.dumps(self.receipt), encoding="utf-8")
        job = build_job(job_id="candidate-run-candidate-vision", review_plan=self.review_plan, workspace_receipt_path=receipt_path)
        test_case = self

        class FakeQwen:
            def __init__(self):
                self.unloaded = False

            def run_plan(self, plan, *, on_item_started=None, on_observation=None):
                observations = []
                by_id = {row["candidate_id"]: row for batch in test_case.vision_plan["batches"] for row in batch["candidates"]}
                for index, task in enumerate(plan.tasks):
                    if on_item_started:
                        on_item_started(index, task)
                    observation = VisionObservation(
                        item_id=task.item_id,
                        input_kind="frames",
                        report=test_case._output(by_id[task.item_id]),
                        evidence=tuple(
                            VisionEvidence(
                                frame_index,
                                task.frame_paths[frame_index],
                                task.frame_times[frame_index],
                                "frame",
                                task.frame_sha256[frame_index],
                                task.frame_ids[frame_index],
                            )
                            for frame_index in range(len(task.frame_paths))
                        ),
                    )
                    observations.append(observation)
                    if on_observation:
                        on_observation(index, observation)
                return types.SimpleNamespace(status="completed", error=None, observations=tuple(observations))

            def cancel(self):
                return True

            def unload(self):
                self.unloaded = True
                return True

        class FakeReviewer:
            def __init__(self):
                self.unloaded = False

            def run_plan(self, plan, *, on_item_started=None, on_output=None):
                by_id = {row["candidate_id"]: row for batch in test_case.vision_plan["batches"] for row in batch["candidates"]}
                outputs = []
                for index, task in enumerate(plan.tasks):
                    if on_item_started:
                        on_item_started(index, task)
                    output = test_case._output(by_id[task.item_id], field_tag="reviewer")
                    outputs.append(output)
                    if on_output:
                        on_output(index, task, output)
                return outputs

            def cancel(self):
                return True

            def unload(self):
                self.unloaded = True
                return True

        events = []
        qwen = FakeQwen()
        reviewer = FakeReviewer()
        runner = CandidateVisionJobRunner(
            job,
            emit=events.append,
            qwen_factory=lambda: qwen,
            reviewer_factory=lambda: reviewer,
        )
        result_path = runner.run()
        self.assertTrue(qwen.unloaded)
        self.assertTrue(reviewer.unloaded)
        self.assertEqual(
            [row["review_kind"] for row in events if row["type"] == "review_started"],
            ["qwen_generation", "gemma_blind_review"],
        )
        result, loaded_receipt = load_candidate_result(result_path, receipt_path)
        self.assertEqual(result["status"], "review_completed")
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(loaded_receipt["run_id"], self.receipt["run_id"])

        tampered = copy.deepcopy(result)
        tampered["generator_outputs"][0]["output"]["frame_reads"].reverse()
        result_path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaises(CandidateVisionJobError):
            load_candidate_result(result_path, receipt_path)


if __name__ == "__main__":
    unittest.main()
