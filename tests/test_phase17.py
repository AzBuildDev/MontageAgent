from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts.blueprint_match import build_candidate_set
from scripts.candidate_review import (
    build_candidate_frame_manifest,
    build_candidate_review_plan,
    build_candidate_review_result,
    build_candidate_review_target,
    validate_candidate_frame_manifest,
    validate_candidate_review_result,
    validate_candidate_review_target,
)
from scripts.deterministic_edit_plan import build_deterministic_edit_plan, validate_deterministic_edit_plan
from scripts.editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
from scripts.hybrid_compiler import compile_hybrid
from scripts.intent_compilers import compile_discovered_direction, compile_reference, compile_reference_strict, discover_directions, discover_shot_structure
from scripts.phase17_contracts import (
    build_quality_artifact,
    build_reference_frame_review,
    build_reference_mechanical_analysis,
    build_reference_quality_artifact,
    validate_reference_frame_review,
    validate_reference_mechanical_analysis,
    validate_review_batch_size,
)
from scripts.slot_map import compile_slot_map_from_reviews, validate_slot_map
from tests.test_phase16 import FIXTURE, NORMALIZED_BRIEF_FIXTURE, REFERENCE_ANALYSIS_FIXTURE, blueprint_for, inventory_in_temp


class Phase17Tests(unittest.TestCase):
    def setUp(self):
        self.temp, self.db, self.inventory = inventory_in_temp()
        self.blueprint = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=5)
        self.candidate_set = build_candidate_set(self.blueprint, self.inventory, top_k=2)
        self.target_artifact = build_candidate_review_target(self.blueprint, self.candidate_set, self.inventory)
        self.target = self.target_artifact["targets"][0]
        self.frame_path = Path(self.temp.name) / "review-frame.jpg"
        self.frame_path.write_bytes(b"phase17-frame")
        self.frame_path2 = Path(self.temp.name) / "review-frame-2.jpg"
        self.frame_path2.write_bytes(b"phase17-frame-two")
        self.manifest = build_candidate_frame_manifest(self.target, frame_paths=[str(self.frame_path), str(self.frame_path2)], frame_times=[self.target["source_start_seconds"], self.target["source_start_seconds"] + 1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": "item-1", "picture_repair_marker_id": "repair-1", "picture_repair_receipt_sha256": "d" * 64})
        self.analysis = {"audio_status": "audio_not_reviewed", "slot_reasoning": "frames 1 and 2 show the selected outdoor opening", "transition_notes": "cut after visible motion resolves", "frames": [{"index": 1, "read": True, "observation": "snow and person visible"}, {"index": 2, "read": True, "observation": "person continues walking"}], "shots": [{"shot_id": "shot-1", "frame_indices": [1, 2], "subject": "person", "action": "walking", "timing": "opening beat", "composition": "wide centered", "movement": "slow forward", "lighting": "daylight", "quality_control": "sharp and stable", "editorial_use": "opening"}]}
        self.quality_path = Path(self.temp.name) / "quality.json"
        self.quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": self.manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8")
        self.quality = build_quality_artifact(self.manifest, self.analysis, sidecar_path=str(self.quality_path))
        self.accepted = build_candidate_review_result(self.target, self.manifest, self.analysis, quality_artifact=self.quality)

    def tearDown(self):
        self.temp.cleanup()

    def _strict_reference_fixture(self):
        root = Path(self.temp.name)
        source = root / "target-reference.mov"; source.write_bytes(b"target-reference")
        frame = root / "target-reference.jpg"; frame.write_bytes(b"target-frame")
        mechanical = build_reference_mechanical_analysis(source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"})
        interpretation = {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "person crosses the bright opening"}], "subject": "person", "action": "walks forward", "timing": "opening middle", "composition": "wide centered", "movement": "slow forward", "lighting": "daylight from left", "quality_control": "sharp stable frame", "editorial_use": "opening beat"}
        normalized = [dict(interpretation, shot_id="shot-1")]
        quality_path = root / "target-reference-quality.json"; quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 1, "shot_count": 1, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path))
        review = build_reference_frame_review(mechanical, interpretations=[interpretation], quality_artifact=quality, reviewer="synthetic_agent")
        blueprint, _ = compile_reference_strict(mechanical, review, self.inventory, blueprint_id="strict-target", structure=FIXTURE["structure"], slots=FIXTURE["slots"])
        candidates = build_candidate_set(blueprint, self.inventory, top_k=1)
        return blueprint, candidates, mechanical, review

    def _strict_hybrid_fixture(self):
        _, _, mechanical, review = self._strict_reference_fixture()
        brief = copy.deepcopy(NORMALIZED_BRIEF_FIXTURE)
        brief["blueprint_id"] = "phase17-hybrid-target"
        brief["slots"][0]["semantic_requirements"] = [
            {"id": "r1", "field": "environment.context", "accepted_values": ["outdoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"},
            {"id": "r2", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "token", "eligibility_layer": "search_only"},
        ]
        blueprint, _ = compile_hybrid(brief, mechanical, review, self.inventory)
        candidates = build_candidate_set(blueprint, self.inventory, top_k=1)
        return blueprint, candidates, mechanical, review

    def _hybrid_review_bundle(self, blueprint, candidates, mechanical, review):
        target_artifact = build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        target = target_artifact["targets"][0]
        token = target["candidate_id"][:8]
        frame1 = Path(self.temp.name) / f"hybrid-{token}-1.jpg"; frame1.write_bytes(b"hybrid-frame-1")
        frame2 = Path(self.temp.name) / f"hybrid-{token}-2.jpg"; frame2.write_bytes(b"hybrid-frame-2")
        manifest = build_candidate_frame_manifest(target, frame_paths=[str(frame1), str(frame2)], frame_times=[target["source_start_seconds"], target["source_start_seconds"] + .25], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-hybrid-duplicate", "timeline_item_id": "item-hybrid", "picture_repair_marker_id": "repair-hybrid", "picture_repair_receipt_sha256": "d" * 64})
        analysis = {"audio_status": "audio_not_reviewed", "slot_reasoning": "frames ground the selected hybrid source", "transition_notes": "cut after visible motion", "frames": [{"index": 1, "read": True, "observation": "person in a wide opening"}, {"index": 2, "read": True, "observation": "person continues walking"}], "shots": [{"shot_id": "shot-1", "frame_indices": [1, 2], "subject": "person", "action": "walking", "timing": "opening", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "stable", "editorial_use": "opening"}]}
        quality_path = Path(self.temp.name) / f"hybrid-quality-{token}.json"
        quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(analysis), "frame_count": 2}), encoding="utf-8")
        quality = build_quality_artifact(manifest, analysis, sidecar_path=str(quality_path))
        result = build_candidate_review_result(target, manifest, analysis, quality_artifact=quality)
        return target_artifact, {target["candidate_id"]: manifest}, [result]

    def test_target_has_row_trust_anchors_and_unique_same_source_identity(self):
        validate_candidate_review_target(self.target_artifact, self.blueprint, self.candidate_set, self.inventory)
        rows = self.target_artifact["targets"]
        self.assertTrue(all(row["blueprint_sha256"] == canonical_sha256(self.blueprint) and row["candidate_set_sha256"] == self.candidate_set["candidate_set_sha256"] for row in rows))
        self.assertEqual(len({row["clip_dir"] for row in rows}), len(rows)); self.assertEqual(len({row["vision_token"] for row in rows}), len(rows)); self.assertEqual(len({row["review_receipt_id"] for row in rows}), len(rows))

    def test_target_subset_tail_and_batch_boundaries(self):
        bad = copy.deepcopy(self.target_artifact); bad["is_tail_batch"] = False; bad["candidate_review_target_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "candidate_review_target_sha256"})
        with self.assertRaises(BlueprintError): validate_candidate_review_target(bad, self.blueprint, self.candidate_set, self.inventory)
        too_large = copy.deepcopy(self.target_artifact); too_large["batch_size"] = 16; too_large["candidate_ids"] = too_large["candidate_ids"] + ["1" * 64] * 14
        too_large["candidate_review_target_sha256"] = canonical_sha256({k: v for k, v in too_large.items() if k != "candidate_review_target_sha256"})
        with self.assertRaises(Exception): validate_candidate_review_target(too_large, self.blueprint, self.candidate_set, self.inventory)

    def test_candidate_review_plan_splits_32_candidates_without_loss_or_extra_hash(self):
        blueprint = copy.deepcopy(self.blueprint)
        base_slot = copy.deepcopy(blueprint["slots"][0])
        blueprint["slots"] = []
        for index in range(16):
            slot = copy.deepcopy(base_slot)
            slot["id"] = f"batch-slot-{index + 1}"
            slot["target_duration_seconds"] = 0.2
            blueprint["slots"].append(slot)
        validate_blueprint(blueprint)
        candidates = build_candidate_set(blueprint, self.inventory, top_k=2)
        plan = build_candidate_review_plan(blueprint, candidates, self.inventory)
        self.assertEqual(plan["total_candidates"], 32)
        self.assertEqual(plan["batch_count"], 3)
        self.assertEqual([batch["batch_size"] for batch in plan["batches"]], [15, 15, 2])
        self.assertEqual([batch["is_tail_batch"] for batch in plan["batches"]], [False, False, True])
        self.assertNotIn("candidate_review_plan_sha256", plan, "ephemeral batching must not add a redundant plan self-hash")
        candidate_ids = [candidate_id for batch in plan["batches"] for candidate_id in batch["candidate_ids"]]
        self.assertEqual(len(candidate_ids), len(set(candidate_ids)))
        self.assertEqual(len(candidate_ids), plan["total_candidates"])
        self.assertTrue(all(row["status"] == "reviewable" and row["candidate_count"] == 2 for row in plan["coverage"]))
        self.assertEqual(plan, build_candidate_review_plan(blueprint, candidates, self.inventory))

    def test_frame_bytes_path_time_and_order_tamper_rejected(self):
        validate_candidate_frame_manifest(self.manifest, self.target)
        for mutation in ("bytes_sha256", "absolute_path", "time_seconds"):
            tampered = copy.deepcopy(self.manifest)
            tampered["frames"][0][mutation] = ("b" * 64 if mutation == "bytes_sha256" else "/tmp/missing-frame.jpg" if mutation == "absolute_path" else self.target["source_end_seconds"])
            tampered["candidate_frame_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "candidate_frame_manifest_sha256"})
            with self.assertRaises(Exception, msg=mutation): validate_candidate_frame_manifest(tampered, self.target)
        duplicate = copy.deepcopy(self.manifest); duplicate["frames"][1]["index"] = 1; duplicate["candidate_frame_manifest_sha256"] = canonical_sha256({k: v for k, v in duplicate.items() if k != "candidate_frame_manifest_sha256"})
        with self.assertRaises(Exception): validate_candidate_frame_manifest(duplicate, self.target)
        range_tamper = copy.deepcopy(self.manifest); range_tamper["source_start_seconds"] += .25; range_tamper["candidate_frame_manifest_sha256"] = canonical_sha256({k: v for k, v in range_tamper.items() if k != "candidate_frame_manifest_sha256"})
        with self.assertRaises(Exception): validate_candidate_frame_manifest(range_tamper, self.target)

    def test_accepted_subrange_filters_frame_evidence_and_is_bound_to_receipt(self):
        result = build_candidate_review_result(self.target, self.manifest, self.analysis, quality_artifact=self.quality, source_start_seconds=self.target["source_start_seconds"] + .5, source_end_seconds=self.target["source_end_seconds"] - .5)
        validate_candidate_review_result(result, self.target, self.manifest); slot_map = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [result], {self.target["candidate_id"]: self.manifest}, self.inventory); entry = slot_map["entries"][0]; self.assertEqual(entry["source_binding"]["source_in_seconds"], result["source_start_seconds"]); self.assertTrue(all(result["source_start_seconds"] <= frame["time_seconds"] < result["source_end_seconds"] for frame in entry["frame_review_evidence"]))

    def test_accepted_frame_set_delete_add_and_order_attacks_rejected(self):
        result = build_candidate_review_result(self.target, self.manifest, self.analysis, quality_artifact=self.quality, source_start_seconds=self.target["source_start_seconds"] + .5, source_end_seconds=self.target["source_end_seconds"] - .5)
        for indices in ([1], [2, 1], [2, 1, 2]):
            tampered = copy.deepcopy(result); tampered["accepted_frame_indices"] = list(indices); tampered["verified_receipt"]["accepted_frame_indices"] = list(indices); tampered["candidate_review_result_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "candidate_review_result_sha256"})
            with self.assertRaises(Exception, msg=str(indices)): validate_candidate_review_result(tampered, self.target, self.manifest)

    def test_blocking_gap_requires_reason_and_gap_id(self):
        gap = build_candidate_review_result(self.target, None, None, status="blocking_gap", reason="no strict review evidence"); validate_candidate_review_result(gap, self.target)
        tampered = copy.deepcopy(gap); tampered.pop("reason"); tampered["candidate_review_result_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "candidate_review_result_sha256"})
        with self.assertRaises(Exception): validate_candidate_review_result(tampered, self.target)

    def test_reference_review_receipt_all_fields_are_bound_after_outer_resign(self):
        _, _, mechanical, review = self._strict_reference_fixture()
        for field, value in (("mechanical_analysis_sha256", "f" * 64), ("quality_artifact_sha256", "e" * 64), ("reference_file_sha256", "d" * 64), ("reviewer", "spoofed-agent"), ("reviewed_shots_sha256", "c" * 64), ("status", "unverified")):
            tampered = copy.deepcopy(review); tampered["review_receipt"][field] = value; tampered["reference_frame_review_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "reference_frame_review_sha256"})
            with self.assertRaises(Exception, msg=field):
                validate_reference_frame_review(tampered, mechanical)

    def test_remake_target_requires_real_reference_artifacts_and_exact_binding(self):
        blueprint, candidates, mechanical, review = self._strict_reference_fixture()
        target = build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        validate_candidate_review_target(target, blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        self.assertEqual(target["strict_reference_binding"]["reference_frame_review_sha256"], review["reference_frame_review_sha256"])

        forged, _ = compile_reference(REFERENCE_ANALYSIS_FIXTURE, self.inventory, blueprint_id="forged-strict", structure=FIXTURE["structure"], slots=FIXTURE["slots"])
        forged["reference_extension"]["strict_review_receipt_sha256"] = "f" * 64
        forged["reference_extension"]["reviewed_shots"] = copy.deepcopy(blueprint["reference_extension"]["reviewed_shots"])
        forged["reference_extension"]["visual_grammar"] = copy.deepcopy(blueprint["reference_extension"]["visual_grammar"])
        validate_blueprint(forged)
        forged_candidates = build_candidate_set(forged, self.inventory, top_k=1)
        with self.assertRaises(Exception):
            build_candidate_review_target(forged, forged_candidates, self.inventory)

    def test_remake_target_rejects_wrong_mechanical_review_and_projection(self):
        blueprint, candidates, mechanical, review = self._strict_reference_fixture()
        other_source = Path(self.temp.name) / "other-reference.mov"; other_source.write_bytes(b"other-reference")
        wrong_mechanical = build_reference_mechanical_analysis(other_source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(Path(self.temp.name) / "target-reference.jpg")}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"})
        with self.assertRaises(Exception):
            build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=wrong_mechanical, reference_frame_review=review)

        wrong_review = copy.deepcopy(review); wrong_review["reviewer"] = "other-agent"; wrong_review["review_receipt"]["reviewer"] = "other-agent"; wrong_review["reference_frame_review_sha256"] = canonical_sha256({k: v for k, v in wrong_review.items() if k != "reference_frame_review_sha256"})
        with self.assertRaises(Exception):
            build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=wrong_review)

        wrong_projection = copy.deepcopy(blueprint); wrong_projection["reference_extension"]["reviewed_shots"][0]["subject"] = "underwater object"; validate_blueprint(wrong_projection)
        wrong_candidates = build_candidate_set(wrong_projection, self.inventory, top_k=1)
        with self.assertRaises(Exception):
            build_candidate_review_target(wrong_projection, wrong_candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)

    def test_non_remake_target_rejects_reference_artifact_arguments(self):
        _, _, mechanical, review = self._strict_reference_fixture()
        with self.assertRaises(Exception):
            build_candidate_review_target(self.blueprint, self.candidate_set, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)

    def test_discover_target_still_rejects_reference_artifact_arguments(self):
        directions = discover_directions(self.inventory)
        structure_and_slots = discover_shot_structure(directions[0], self.inventory, 3.0)
        blueprint, _ = compile_discovered_direction(directions[0], self.inventory, slots=structure_and_slots["slots"], structure=structure_and_slots["structure"])
        candidates = build_candidate_set(blueprint, self.inventory, top_k=1)
        build_candidate_review_target(blueprint, candidates, self.inventory)
        _, _, mechanical, review = self._strict_reference_fixture()
        with self.assertRaises(Exception):
            build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)

    def test_hybrid_target_carries_strict_binding_and_complete_phase17_chain(self):
        blueprint, candidates, mechanical, review = self._strict_hybrid_fixture()
        target_artifact = build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        validate_candidate_review_target(target_artifact, blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        self.assertEqual(target_artifact["strict_reference_binding"]["mechanical_analysis_sha256"], mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(target_artifact["strict_reference_binding"]["reference_frame_review_sha256"], review["reference_frame_review_sha256"])
        self.assertEqual(target_artifact["strict_reference_binding"]["reference_file_sha256"], mechanical["reference_file"]["bytes_sha256"])
        target, manifests, results = self._hybrid_review_bundle(blueprint, candidates, mechanical, review)
        self.assertEqual(target, target_artifact)
        slot_map = compile_slot_map_from_reviews(blueprint, candidates, target_artifact, results, manifests, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        validate_slot_map(slot_map, blueprint)
        plan = build_deterministic_edit_plan(blueprint, slot_map)
        validate_deterministic_edit_plan(plan, blueprint, slot_map)
        self.assertTrue(slot_map["entries"])
        self.assertEqual(slot_map["entries"][0]["source_binding"]["clip_id"], target_artifact["targets"][0]["clip_id"])

    def test_hybrid_target_missing_or_wrong_strict_artifacts_rejected(self):
        blueprint, candidates, mechanical, review = self._strict_hybrid_fixture()
        with self.assertRaises(Exception):
            build_candidate_review_target(blueprint, candidates, self.inventory)
        wrong = self._review_for_other_mechanical()
        with self.assertRaises(Exception):
            build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=wrong)
        tampered_target = build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)
        tampered_target["strict_reference_binding"]["reference_frame_review_sha256"] = "f" * 64
        tampered_target["candidate_review_target_sha256"] = canonical_sha256({k: v for k, v in tampered_target.items() if k != "candidate_review_target_sha256"})
        with self.assertRaises(Exception):
            validate_candidate_review_target(tampered_target, blueprint, candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)

    def _review_for_other_mechanical(self):
        root = Path(self.temp.name)
        other_source = root / "phase17-other-reference.mov"; other_source.write_bytes(b"phase17-other-reference")
        other_frame = root / "phase17-other-frame.jpg"; other_frame.write_bytes(b"phase17-other-frame")
        mechanical = build_reference_mechanical_analysis(other_source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(other_frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"})
        interpretation = {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "a runner crosses the frame"}], "subject": "runner", "action": "sprints", "timing": "middle", "composition": "medium", "movement": "fast forward", "lighting": "overcast", "quality_control": "sharp", "editorial_use": "middle beat"}
        normalized = [dict(interpretation, shot_id="shot-1")]
        quality_path = root / "phase17-other-quality.json"; quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 1, "shot_count": 1, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path))
        return build_reference_frame_review(mechanical, interpretations=[interpretation], quality_artifact=quality, reviewer="synthetic_agent")

    def test_hybrid_without_reference_extension_rejects_artifacts(self):
        blueprint, candidates, mechanical, review = self._strict_hybrid_fixture()
        plain = copy.deepcopy(blueprint)
        plain["intent_sources"] = ["user_idea", "material_scope"]
        plain.pop("reference_extension")
        validate_blueprint(plain)
        plain_candidates = build_candidate_set(plain, self.inventory, top_k=1)
        build_candidate_review_target(plain, plain_candidates, self.inventory)
        with self.assertRaises(Exception):
            build_candidate_review_target(plain, plain_candidates, self.inventory, reference_mechanical_analysis=mechanical, reference_frame_review=review)

    def test_talking_short_broll_can_leave_overlay_gap_without_overlap(self):
        bp = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, profile="talking_head", target=5)
        bp["slots"] = []
        for index, role in enumerate(("anchor speaker", "anchor host", "support b-roll", "support b-roll"), 1):
            slot = copy.deepcopy(FIXTURE["slots"][0]); slot["id"] = f"short-{index}"; slot["editorial_role"] = role; slot["beat_id"] = "b1"; bp["slots"].append(slot)
        from scripts.editing_blueprint import validate_blueprint
        validate_blueprint(bp)
        candidates = build_candidate_set(bp, self.inventory, top_k=2)
        target_artifact = build_candidate_review_target(bp, candidates, self.inventory)
        role_by_slot = {slot["id"]: slot["editorial_role"].lower() for slot in bp["slots"]}

        def make_results(*, short_support: bool, short_anchor: bool = False):
            results, manifests = [], {}
            for row in target_artifact["targets"]:
                if row["candidate_set_rank"] != 1:
                    continue
                manifest = build_candidate_frame_manifest(row, frame_paths=[str(self.frame_path), str(self.frame_path2)], frame_times=[row["source_start_seconds"], row["source_start_seconds"] + 1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": row["slot_id"], "picture_repair_marker_id": "repair-1", "picture_repair_receipt_sha256": "d" * 64})
                quality_path = Path(self.temp.name) / f"short-quality-{short_support}-{short_anchor}-{row['slot_id']}.json"
                quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8")
                quality = build_quality_artifact(manifest, self.analysis, sidecar_path=str(quality_path))
                is_support = "support" in role_by_slot[row["slot_id"]]
                shorten = (is_support and short_support) or ((not is_support) and short_anchor)
                end = row["source_start_seconds"] + ((row["source_end_seconds"] - row["source_start_seconds"]) / 2 if shorten else row["source_end_seconds"] - row["source_start_seconds"])
                results.append(build_candidate_review_result(row, manifest, self.analysis, quality_artifact=quality, source_end_seconds=end))
                manifests[row["candidate_id"]] = manifest
            return results, manifests

        results, manifests = make_results(short_support=True)
        slot_map = compile_slot_map_from_reviews(bp, candidates, target_artifact, results, manifests, self.inventory)
        plan = build_deterministic_edit_plan(bp, slot_map)
        anchor = next(track for track in plan["tracks"] if track["track_id"] == "dialogue-anchor")["placements"]
        broll = next(track for track in plan["tracks"] if track["track_id"] == "support-broll")["placements"]
        self.assertEqual(len(anchor), 2); self.assertEqual(len(broll), 2)
        self.assertEqual(anchor[0]["record_start_seconds"], 0.0)
        self.assertEqual(anchor[0]["record_end_seconds"], anchor[1]["record_start_seconds"])
        self.assertTrue(all(item["record_start_seconds"] >= anchor[i]["record_start_seconds"] and item["record_end_seconds"] <= anchor[i]["record_end_seconds"] for i, item in enumerate(broll)))
        self.assertLess(broll[0]["record_end_seconds"], broll[1]["record_start_seconds"])

        over_results, over_manifests = make_results(short_support=False, short_anchor=True)
        over_map = compile_slot_map_from_reviews(bp, candidates, target_artifact, over_results, over_manifests, self.inventory)
        with self.assertRaises(Exception):
            build_deterministic_edit_plan(bp, over_map)

    def test_candidate_receipt_identity_and_range_spoof_rejected_after_outer_resign(self):
        for field, value in (("candidate_id", "f" * 64), ("manifest_sha256", "e" * 64), ("analysis_sha256", "d" * 64), ("quality_artifact_sha256", "c" * 64), ("reviewer", "spoof"), ("source_start_seconds", 2.0)):
            tampered = copy.deepcopy(self.accepted); tampered["verified_receipt"][field] = value; tampered["candidate_review_result_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "candidate_review_result_sha256"})
            with self.assertRaises(Exception, msg=field): validate_candidate_review_result(tampered, self.target, self.manifest)

    def test_batch_contract_has_real_7_non_tail_and_16_overflow_boundaries(self):
        with self.assertRaises(Exception): validate_review_batch_size(7, False)
        validate_review_batch_size(7, True)
        with self.assertRaises(Exception): validate_review_batch_size(16, True)

    def test_ffmpeg_origin_cannot_be_production_accepted(self):
        manifest = build_candidate_frame_manifest(self.target, frame_paths=[str(self.frame_path)], frame_times=[self.target["source_start_seconds"]], frame_origin="ffmpeg_source_test", use_context="synthetic_test")
        with self.assertRaises(Exception): build_candidate_review_result(self.target, manifest, self.analysis, quality_artifact=self.quality)

    def test_independent_quality_artifact_binding_and_tamper(self):
        validate_candidate_review_result(self.accepted, self.target, self.manifest)
        tampered = copy.deepcopy(self.accepted); tampered["quality_artifact"]["frame_count"] = 9; tampered["quality_artifact"]["quality_artifact_sha256"] = canonical_sha256({k: v for k, v in tampered["quality_artifact"].items() if k != "quality_artifact_sha256"}); tampered["candidate_review_result_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "candidate_review_result_sha256"})
        with self.assertRaises(Exception): validate_candidate_review_result(tampered, self.target, self.manifest)

    def test_quality_sidecar_sha_swap_and_resign_rejected(self):
        swapped_path = Path(self.temp.name) / "quality-swapped.json"; swapped_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": canonical_sha256(self.analysis), "analysis_sha256": self.manifest["candidate_frame_manifest_sha256"], "frame_count": 2}), encoding="utf-8")
        with self.assertRaises(Exception): build_quality_artifact(self.manifest, self.analysis, sidecar_path=str(swapped_path))

    def test_quality_builder_requires_real_sidecar_not_arbitrary_sha(self):
        with self.assertRaises(Exception): build_quality_artifact(self.manifest, self.analysis, sidecar_path=str(Path(self.temp.name) / "missing-quality.json"))
        self.quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": "0" * 64, "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 1}), encoding="utf-8")
        with self.assertRaises(Exception): build_quality_artifact(self.manifest, self.analysis, sidecar_path=str(self.quality_path))

    def test_partial_unread_and_duplicate_template_reviews_rejected(self):
        unread = copy.deepcopy(self.analysis); unread["frames"][0]["read"] = False
        with self.assertRaises(Exception): build_candidate_review_result(self.target, self.manifest, unread, quality_artifact=self.quality)
        duplicate_read = copy.deepcopy(self.analysis); duplicate_read["frames"][1]["index"] = 1
        with self.assertRaises(Exception): build_candidate_review_result(self.target, self.manifest, duplicate_read, quality_artifact=self.quality)
        generic = copy.deepcopy(self.analysis); generic["shots"][0]["subject"] = "b-roll shot"; generic["shots"][0]["action"] = "suitable for montage"
        with self.assertRaises(Exception): build_candidate_review_result(self.target, self.manifest, generic, quality_artifact=self.quality)
        duplicate = copy.deepcopy(self.analysis); duplicate["shots"].append(copy.deepcopy(duplicate["shots"][0])); duplicate["shots"][1]["shot_id"] = "shot-2"
        with self.assertRaises(Exception): build_candidate_review_result(self.target, self.manifest, duplicate, quality_artifact=self.quality)

    def test_rejected_and_blocking_gap_do_not_require_manifest(self):
        rejected = build_candidate_review_result(self.target, None, None, status="rejected", reason="frame could not be read")
        gap = build_candidate_review_result(self.target, None, None, status="blocking_gap", reason="no review receipt")
        validate_candidate_review_result(rejected, self.target); validate_candidate_review_result(gap, self.target)

    def test_slot_map_required_gap_and_optional_rejection(self):
        gap = build_candidate_review_result(self.target, None, None, status="blocking_gap", reason="review unavailable")
        slot_map = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [gap], {}, self.inventory)
        self.assertEqual(slot_map["entries"][0]["status"], "blocking_gap")
        optional = copy.deepcopy(self.blueprint); optional["slots"][0]["required"] = False
        from scripts.editing_blueprint import validate_blueprint
        validate_blueprint(optional); candidates = build_candidate_set(optional, self.inventory, top_k=2); target = build_candidate_review_target(optional, candidates, self.inventory); row = target["targets"][0]; result = build_candidate_review_result(row, None, None, status="rejected", reason="not editorially usable")
        compiled = compile_slot_map_from_reviews(optional, candidates, target, [result], {}, self.inventory)
        self.assertEqual(compiled["entries"][0]["status"], "rejected")

    def test_slot_map_rejects_half_open_source_out_frame(self):
        slot_map = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [self.accepted], {self.target["candidate_id"]: self.manifest}, self.inventory)
        tampered = copy.deepcopy(slot_map); tampered["entries"][0]["frame_review_evidence"][0]["time_seconds"] = tampered["entries"][0]["source_binding"]["source_out_seconds"]
        with self.assertRaises(Exception): validate_slot_map(tampered, self.blueprint)

    def test_slot_map_accepted_roundtrip_is_lossless(self):
        compiled = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [self.accepted], {self.target["candidate_id"]: self.manifest}, self.inventory)
        self.assertEqual(compiled["entries"][0]["source_binding"]["clip_id"], self.target["clip_id"]); self.assertEqual(compiled["entries"][0]["source_binding"]["relative_path"], self.target["relative_path"]); self.assertEqual(compiled["entries"][0]["frame_review_receipt"]["batch_id"], self.target_artifact["batch_id"]); self.assertTrue(compiled["entries"][0]["windows_index_evidence"]); validate_slot_map(compiled, self.blueprint)

    def test_duplicate_accepted_slot_rejected(self):
        with self.assertRaises(Exception): compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [self.accepted, copy.deepcopy(self.accepted)], {self.target["candidate_id"]: self.manifest}, self.inventory)

    def test_logical_plan_deterministic_and_unbound(self):
        slot_map = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [self.accepted], {self.target["candidate_id"]: self.manifest}, self.inventory)
        plan = build_deterministic_edit_plan(self.blueprint, slot_map); self.assertEqual(plan, build_deterministic_edit_plan(self.blueprint, slot_map)); self.assertEqual(plan["timebase"], "seconds_half_open"); self.assertEqual(plan["resolve_binding_interface"]["status"], "unbound_phase17"); validate_deterministic_edit_plan(plan, self.blueprint, slot_map)

    def test_logical_plan_tamper_and_required_ending_claim_rejected(self):
        slot_map = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [self.accepted], {self.target["candidate_id"]: self.manifest}, self.inventory); plan = build_deterministic_edit_plan(self.blueprint, slot_map)
        tampered = copy.deepcopy(plan); tampered["tracks"][0]["placements"][0]["record_end_seconds"] += 1; tampered["deterministic_edit_plan_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "deterministic_edit_plan_sha256"})
        with self.assertRaises(Exception): validate_deterministic_edit_plan(tampered, self.blueprint, slot_map)

    def test_plan_orders_two_beats_and_keeps_half_open_ranges(self):
        bp = copy.deepcopy(self.blueprint); bp["structure"]["beats"] = [{"id": "b1", "order": 1, "role": "payoff", "duration_seconds": 5}, {"id": "b0", "order": 0, "role": "opening", "duration_seconds": 5}]; first = copy.deepcopy(bp["slots"][0]); first["id"] = "late"; first["beat_id"] = "b1"; second = copy.deepcopy(bp["slots"][0]); second["id"] = "early"; second["beat_id"] = "b0"; bp["slots"] = [first, second]
        from scripts.editing_blueprint import validate_blueprint
        validate_blueprint(bp); cs = build_candidate_set(bp, self.inventory, top_k=2); target = build_candidate_review_target(bp, cs, self.inventory); results = []; manifests = {}; accepted_ranges = []
        rows_by_slot = {}
        for row in target["targets"]: rows_by_slot.setdefault(row["slot_id"], []).append(row)
        for slot_id, rows in rows_by_slot.items():
            chosen = next((row for row in sorted(rows, key=lambda item: item["candidate_set_rank"]) if not any(row["clip_id"] == clip_id and row["source_start_seconds"] < end and start < row["source_end_seconds"] for clip_id, start, end in accepted_ranges)), None)
            self.assertIsNotNone(chosen, f"no non-overlapping candidate for slot {slot_id}")
            manifest = build_candidate_frame_manifest(chosen, frame_paths=[str(self.frame_path), str(self.frame_path2)], frame_times=[chosen["source_start_seconds"], chosen["source_start_seconds"] + 1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": chosen["slot_id"], "picture_repair_marker_id": "repair-1", "picture_repair_receipt_sha256": "d" * 64}); path = Path(self.temp.name) / f"order-{chosen['slot_id']}.json"; path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8"); q = build_quality_artifact(manifest, self.analysis, sidecar_path=str(path)); result = build_candidate_review_result(chosen, manifest, self.analysis, quality_artifact=q); results.append(result); manifests[chosen["candidate_id"]] = manifest; accepted_ranges.append((chosen["clip_id"], chosen["source_start_seconds"], chosen["source_end_seconds"]))
        self.assertEqual(len({(clip_id, start, end) for clip_id, start, end in accepted_ranges}), 2, "the two slots must accept distinct non-overlapping source ranges")
        sm = compile_slot_map_from_reviews(bp, cs, target, results, manifests, self.inventory); plan = build_deterministic_edit_plan(bp, sm); placements = plan["tracks"][0]["placements"]; self.assertEqual([item["beat_id"] for item in placements], ["b0", "b1"]); self.assertEqual(placements[0]["record_end_seconds"], placements[1]["record_start_seconds"]); self.assertLess(placements[0]["record_start_seconds"], placements[0]["record_end_seconds"])

    def test_story_montage_rejects_accepted_overlapping_source_ranges(self):
        bp = copy.deepcopy(self.blueprint); bp["structure"]["beats"] = [{"id": "b1", "order": 1, "role": "payoff", "duration_seconds": 5}, {"id": "b0", "order": 0, "role": "opening", "duration_seconds": 5}]; first = copy.deepcopy(bp["slots"][0]); first["id"] = "late"; first["beat_id"] = "b1"; second = copy.deepcopy(bp["slots"][0]); second["id"] = "early"; second["beat_id"] = "b0"; bp["slots"] = [first, second]
        from scripts.editing_blueprint import validate_blueprint
        validate_blueprint(bp); cs = build_candidate_set(bp, self.inventory, top_k=2); target = build_candidate_review_target(bp, cs, self.inventory)

        def accept(row, *, source_end_seconds=None, tag=""):
            manifest = build_candidate_frame_manifest(row, frame_paths=[str(self.frame_path), str(self.frame_path2)], frame_times=[row["source_start_seconds"], row["source_start_seconds"] + 1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": row["slot_id"], "picture_repair_marker_id": "repair-1", "picture_repair_receipt_sha256": "d" * 64})
            path = Path(self.temp.name) / f"overlap-{tag}-{row['slot_id']}-{row['candidate_set_rank']}.json"; path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8"); q = build_quality_artifact(manifest, self.analysis, sidecar_path=str(path))
            return build_candidate_review_result(row, manifest, self.analysis, quality_artifact=q, source_end_seconds=source_end_seconds), manifest

        legal_results, legal_manifests = [], {}
        for row in target["targets"]:
            if row["candidate_set_rank"] != 1: continue
            result, manifest = accept(row, tag="legal"); legal_results.append(result); legal_manifests[row["candidate_id"]] = manifest
        slot_map = compile_slot_map_from_reviews(bp, cs, target, legal_results, legal_manifests, self.inventory)
        self.assertEqual([entry["slot_id"] for entry in slot_map["entries"] if entry["status"] == "accepted"], ["late", "early"], "rank-1 primaries are cross-slot distinct, so the legal chain compiles")

        by_slot_rank = {(row["slot_id"], row["candidate_set_rank"]): row for row in target["targets"]}
        late_rank2 = by_slot_rank[("late", 2)]; early_rank1 = by_slot_rank[("early", 1)]
        self.assertTrue(late_rank2["source_start_seconds"] < early_rank1["source_end_seconds"] and early_rank1["source_start_seconds"] < late_rank2["source_end_seconds"], "the late rank-2 target must overlap the early rank-1 target on the same clip")
        overlap_results, overlap_manifests = [], {}
        for row in (late_rank2, early_rank1):
            crafted_end = late_rank2["source_start_seconds"] + 4 if row is late_rank2 else row["source_end_seconds"]
            result, manifest = accept(row, source_end_seconds=crafted_end, tag="overlap")
            self.assertEqual(result["verified_receipt"]["source_start_seconds"], result["source_start_seconds"], "accepted receipt must be re-signed to the crafted range")
            self.assertEqual(result["verified_receipt"]["source_end_seconds"], result["source_end_seconds"], "accepted receipt must be re-signed to the crafted range")
            overlap_results.append(result); overlap_manifests[row["candidate_id"]] = manifest
        with self.assertRaisesRegex(BlueprintError, "overlapping source ranges"): compile_slot_map_from_reviews(bp, cs, target, overlap_results, overlap_manifests, self.inventory)

    def test_three_profile_rules_are_structurally_distinct(self):
        kinds = {}
        for profile in ("story_montage", "talking_head", "clip_factory"):
            bp = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, profile=profile, target=5); cs = build_candidate_set(bp, self.inventory, top_k=2); target = build_candidate_review_target(bp, cs, self.inventory); row = target["targets"][0]; manifest = build_candidate_frame_manifest(row, frame_paths=[str(self.frame_path), str(self.frame_path2)], frame_times=[row["source_start_seconds"], row["source_start_seconds"] + 1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": "item-1", "picture_repair_marker_id": "repair-1", "picture_repair_receipt_sha256": "d" * 64}); analysis = copy.deepcopy(self.analysis); path = Path(self.temp.name) / f"quality-{profile}.json"; path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(analysis), "frame_count": 2}), encoding="utf-8"); q = build_quality_artifact(manifest, analysis, sidecar_path=str(path)); result = build_candidate_review_result(row, manifest, analysis, quality_artifact=q); sm = compile_slot_map_from_reviews(bp, cs, target, [result], {row["candidate_id"]: manifest}, self.inventory); plan = build_deterministic_edit_plan(bp, sm); kinds[profile] = ([(t["track_id"], t["kind"]) for t in plan["tracks"]], plan["tracks"][0]["placements"][0]["transition"])
        self.assertEqual(len(set(json.dumps(value, sort_keys=True) for value in kinds.values())), 3)

    def test_talking_head_anchor_and_broll_tracks_are_contiguous_and_distinct(self):
        bp = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, profile="talking_head", target=5); bp["slots"] = []
        for index, role in enumerate(("anchor speaker", "anchor host", "support b-roll", "support b-roll"), 1):
            slot = copy.deepcopy(FIXTURE["slots"][0]); slot["id"] = f"s{index}"; slot["editorial_role"] = role; slot["beat_id"] = "b1"; slot["target_duration_seconds"] = 4.5; bp["slots"].append(slot)
        from scripts.editing_blueprint import validate_blueprint
        validate_blueprint(bp); candidates = build_candidate_set(bp, self.inventory, top_k=2); target_artifact = build_candidate_review_target(bp, candidates, self.inventory); results = []; manifests = {}
        for row in target_artifact["targets"]:
            if row["candidate_set_rank"] != 1: continue
            manifest = build_candidate_frame_manifest(row, frame_paths=[str(self.frame_path), str(self.frame_path2)], frame_times=[row["source_start_seconds"], row["source_start_seconds"] + 1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-duplicate", "timeline_item_id": row["slot_id"], "picture_repair_marker_id": "repair-1", "picture_repair_receipt_sha256": "d" * 64})
            path = Path(self.temp.name) / f"anchor-quality-{row['slot_id']}.json"; path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8"); quality = build_quality_artifact(manifest, self.analysis, sidecar_path=str(path)); results.append(build_candidate_review_result(row, manifest, self.analysis, quality_artifact=quality)); manifests[row["candidate_id"]] = manifest
        self.assertEqual(len(results), 4, "all four 4.5s slots must stay inside the 18s distinct coverage")
        slot_map = compile_slot_map_from_reviews(bp, candidates, target_artifact, results, manifests, self.inventory); plan = build_deterministic_edit_plan(bp, slot_map); self.assertEqual({track["track_id"] for track in plan["tracks"]}, {"dialogue-anchor", "support-broll"}); self.assertEqual(sorted(len(track["placements"]) for track in plan["tracks"]), [2, 2]); anchor = next(track for track in plan["tracks"] if track["track_id"] == "dialogue-anchor")["placements"]; broll = next(track for track in plan["tracks"] if track["track_id"] == "support-broll")["placements"]; self.assertEqual([(x["record_start_seconds"], x["record_end_seconds"]) for x in anchor], [(0.0, 4.5), (4.5, 9.0)]); self.assertTrue(all(broll[i]["record_start_seconds"] >= anchor[i]["record_start_seconds"] and broll[i]["record_end_seconds"] <= anchor[i]["record_end_seconds"] for i in range(2)))
        chosen = target_artifact["targets"][2]; chosen_manifest = manifests[chosen["candidate_id"]]; guard_path = Path(self.temp.name) / "anchor-subrange-guard.json"; guard_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": chosen_manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8")
        with self.assertRaises(BlueprintError): build_candidate_review_result(chosen, chosen_manifest, self.analysis, quality_artifact=build_quality_artifact(chosen_manifest, self.analysis, sidecar_path=str(guard_path)), source_end_seconds=chosen["source_end_seconds"] + 1)

    def test_reference_mechanical_hash_range_and_zero_shot_fail_closed(self):
        root = Path(self.temp.name); source = root / "reference.mov"; source.write_bytes(b"reference"); frame = root / "reference.jpg"; frame.write_bytes(b"ref-frame")
        mechanical = build_reference_mechanical_analysis(source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"}); validate_reference_mechanical_analysis(mechanical)
        tampered = copy.deepcopy(mechanical); tampered["detected_shots"][0]["frames"][0]["bytes_sha256"] = "f" * 64; tampered["reference_mechanical_analysis_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "reference_mechanical_analysis_sha256"})
        with self.assertRaises(Exception): validate_reference_mechanical_analysis(tampered)
        with self.assertRaises(Exception): build_reference_mechanical_analysis(source, detected_shots=[{"id": "empty", "in_seconds": 0, "out_seconds": 1, "frames": []}], ffprobe_receipt={"tool": "synthetic"})

    def test_reference_review_requires_every_frame_audio_and_quality(self):
        root = Path(self.temp.name); source = root / "reference.mov"; source.write_bytes(b"reference"); frame = root / "reference.jpg"; frame.write_bytes(b"ref-frame")
        mechanical = build_reference_mechanical_analysis(source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"})
        interpretation = {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "visible subject action"}], "subject": "person", "action": "walks", "timing": "middle", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "sharp", "editorial_use": "opening"}
        normalized = [dict(interpretation, shot_id="shot-1")]
        quality_path = Path(self.temp.name) / "reference-quality.json"; quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 1, "shot_count": 1, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path)); review = build_reference_frame_review(mechanical, interpretations=[interpretation], quality_artifact=quality, reviewer="synthetic_agent"); validate_reference_frame_review(review, mechanical)
        bad = copy.deepcopy(review); bad["shots"][0]["frame_reads"].append(copy.deepcopy(bad["shots"][0]["frame_reads"][0])); bad["reference_frame_review_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "reference_frame_review_sha256"})
        with self.assertRaises(Exception): validate_reference_frame_review(bad, mechanical)

    def test_reference_quality_is_bound_to_reviewed_shot_content(self):
        root = Path(self.temp.name); source = root / "reference2.mov"; source.write_bytes(b"reference2"); frame = root / "reference2.jpg"; frame.write_bytes(b"ref-frame2")
        mechanical = build_reference_mechanical_analysis(source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"}); interpretation = {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "visible subject action"}], "subject": "person", "action": "walks", "timing": "middle", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "sharp", "editorial_use": "opening"}; normalized = [dict(interpretation, shot_id="shot-1")]; path = root / "reference-quality2.json"; path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 1, "shot_count": 1, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8"); quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(path)); review = build_reference_frame_review(mechanical, interpretations=[interpretation], quality_artifact=quality, reviewer="synthetic_agent"); bad = copy.deepcopy(review); bad["shots"][0]["subject"] = "underwater object"; bad["reference_frame_review_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "reference_frame_review_sha256"})
        with self.assertRaises(Exception): validate_reference_frame_review(bad, mechanical)

    def test_strict_reference_compiler_requires_verified_frame_review_and_preserves_receipt(self):
        root = Path(self.temp.name); source = root / "strict-reference.mov"; source.write_bytes(b"strict-reference"); frame = root / "strict-reference.jpg"; frame.write_bytes(b"strict-frame")
        mechanical = build_reference_mechanical_analysis(source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "fixture"}); interpretation = {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "visible subject action"}], "subject": "person", "action": "walks", "timing": "middle", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "sharp", "editorial_use": "opening"}; normalized = [dict(interpretation, shot_id="shot-1")]; quality_path = root / "strict-quality.json"; quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 1, "shot_count": 1, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8"); quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path)); review = build_reference_frame_review(mechanical, interpretations=[interpretation], quality_artifact=quality, reviewer="synthetic_agent")
        blueprint, coverage = compile_reference_strict(mechanical, review, self.inventory, blueprint_id="strict-reference", structure=FIXTURE["structure"], slots=FIXTURE["slots"]); self.assertEqual(blueprint["reference_extension"]["strict_review_receipt_sha256"], review["reference_frame_review_sha256"]); self.assertEqual(coverage["blueprint_sha256"], canonical_sha256(blueprint))
        reviewed_by_id = {shot["shot_id"]: shot for shot in review["shots"]}
        for shot in blueprint["reference_extension"]["reviewed_shots"]:
            source = reviewed_by_id[shot["id"]]
            for field in ("subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use"):
                self.assertEqual(shot[field], source[field])
        bad = copy.deepcopy(review); bad["mechanical_analysis_sha256"] = "f" * 64; bad["reference_frame_review_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "reference_frame_review_sha256"})
        with self.assertRaises(Exception): compile_reference_strict(mechanical, bad, self.inventory, blueprint_id="strict-bad", structure=FIXTURE["structure"], slots=FIXTURE["slots"])

    def test_weak_compatibility_remake_cannot_enter_phase17_candidate_review(self):
        weak, _ = compile_reference(REFERENCE_ANALYSIS_FIXTURE, self.inventory, blueprint_id="weak-remake", structure=FIXTURE["structure"], slots=FIXTURE["slots"])
        candidates = build_candidate_set(weak, self.inventory, top_k=1)
        with self.assertRaises(Exception): build_candidate_review_target(weak, candidates, self.inventory)

    def test_schema_files_are_closed_world_and_parseable(self):
        root = Path(__file__).parents[1] / "contracts"
        names = ["reference_mechanical_analysis.schema.json", "reference_frame_review.schema.json", "candidate_review_target.schema.json", "candidate_frame_manifest.schema.json", "candidate_review_result.schema.json", "deterministic_edit_plan.schema.json", "quality_artifact.schema.json", "reference_quality_artifact.schema.json"]
        for name in names:
            value = json.loads((root / name).read_text(encoding="utf-8")); self.assertFalse(value.get("additionalProperties", True), name)
            def assert_closed(node, path=name):
                if isinstance(node, dict):
                    if node.get("type") == "object": self.assertFalse(node.get("additionalProperties", True), path)
                    for key, child in node.items(): assert_closed(child, f"{path}:{key}")
                elif isinstance(node, list):
                    for index, child in enumerate(node): assert_closed(child, f"{path}[{index}]")
            assert_closed(value)
        quality = json.loads((root / "quality_artifact.schema.json").read_text(encoding="utf-8"))
        self.assertIn("sidecar_path", quality["required"])


if __name__ == "__main__":
    unittest.main()
