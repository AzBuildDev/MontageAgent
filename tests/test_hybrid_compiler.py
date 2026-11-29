"""Strict hybrid compiler contract tests."""
from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from scripts.blueprint_match import build_candidate_set, validate_candidate_set, validate_coverage_report
from scripts.editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
from scripts.hybrid_compiler import (
    COMPILER_NAME,
    HYBRID_INTENT_SOURCES,
    VISUAL_GRAMMAR_VERSION,
    _validate_hybrid_intent_sources,
    compile_hybrid,
)
from scripts.phase17_contracts import (
    build_reference_frame_review,
    build_reference_mechanical_analysis,
    build_reference_quality_artifact,
)
from tests.test_phase16 import NORMALIZED_BRIEF_FIXTURE, inventory_in_temp


class HybridCompilerTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.db, self.inventory = inventory_in_temp()
        self.mechanical, self.review = self._strict_reference_fixture()
        self.brief = self._hybrid_brief()

    def tearDown(self):
        self.temp.cleanup()

    def _strict_reference_fixture(self, prefix="hybrid-ref"):
        root = Path(self.temp.name)
        source = root / f"{prefix}.mov"
        source.write_bytes(f"{prefix}-source".encode())
        first = root / f"{prefix}-1.jpg"; first.write_bytes(b"hybrid-frame-one")
        second = root / f"{prefix}-2.jpg"; second.write_bytes(b"hybrid-frame-two")
        mechanical = build_reference_mechanical_analysis(
            source,
            detected_shots=[
                {"id": "ref-shot-a", "in_seconds": 0.0, "out_seconds": 1.0, "frames": [{"time_seconds": 0.5, "absolute_path": str(first)}]},
                {"id": "ref-shot-b", "in_seconds": 1.0, "out_seconds": 2.5, "frames": [{"time_seconds": 1.75, "absolute_path": str(second)}]},
            ],
            ffprobe_receipt={"tool": "synthetic", "version": "fixture"},
        )
        interpretations = [
            {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "person crosses a bright opening"}], "subject": "person", "action": "walks forward", "timing": "opening middle", "composition": "wide centered", "movement": "slow forward", "lighting": "daylight from left", "quality_control": "sharp stable frame", "editorial_use": "opening beat"},
            {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "vehicle turns past the lens"}], "subject": "vehicle", "action": "turns away", "timing": "closing beat", "composition": "tight follow", "movement": "pan right", "lighting": "golden hour", "quality_control": "slight motion blur", "editorial_use": "closing beat"},
        ]
        normalized = [dict(interpretations[0], shot_id="ref-shot-a"), dict(interpretations[1], shot_id="ref-shot-b")]
        quality_path = root / f"{prefix}-quality.json"
        quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 2, "shot_count": 2, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path))
        review = build_reference_frame_review(mechanical, interpretations=interpretations, quality_artifact=quality, reviewer="synthetic_agent")
        return mechanical, review

    def _hybrid_brief(self):
        brief = copy.deepcopy(NORMALIZED_BRIEF_FIXTURE)
        brief["blueprint_id"] = "hybrid-story-001"
        brief["slots"][0]["semantic_requirements"] = [
            {"id": "r1", "field": "environment.context", "accepted_values": ["outdoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"},
            {"id": "r2", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "token", "eligibility_layer": "search_only"},
        ]
        return brief

    def test_hybrid_blueprint_and_coverage_contract(self):
        blueprint, coverage = compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        self.assertEqual(blueprint["mode"], "hybrid")
        self.assertEqual(blueprint["intent_sources"], list(HYBRID_INTENT_SOURCES))
        self.assertEqual(blueprint["delivery_promise"], route("hybrid", "story_montage")["default_delivery_promise"])
        self.assertEqual(blueprint["provenance"]["compiler"], COMPILER_NAME)
        extension = blueprint["reference_extension"]
        self.assertEqual(extension["strict_review_receipt_sha256"], self.review["reference_frame_review_sha256"])
        self.assertEqual(extension["visual_grammar"], {"version": VISUAL_GRAMMAR_VERSION, "shot_ids": ["ref-shot-a", "ref-shot-b"]})
        self.assertEqual([shot["id"] for shot in extension["reviewed_shots"]], extension["visual_grammar"]["shot_ids"])
        self.assertEqual([shot["id"] for shot in extension["shots"]], ["ref-shot-a", "ref-shot-b"])
        validate_blueprint(blueprint)
        validate_coverage_report(coverage, blueprint, self.inventory)
        self.assertEqual(coverage["blueprint_sha256"], canonical_sha256(blueprint))
        self.assertEqual(coverage["aggregate_status"], "supported")
        self.assertEqual(blueprint["coverage"]["status"], coverage["aggregate_status"])
        self.assertEqual(blueprint["slots"], self.brief["slots"])
        self.assertEqual(blueprint["structure"], self.brief["structure"])

    def test_deterministic_and_inputs_never_mutated(self):
        brief_before = copy.deepcopy(self.brief)
        mechanical_before = copy.deepcopy(self.mechanical)
        review_before = copy.deepcopy(self.review)
        inventory_before = copy.deepcopy(self.inventory)
        first, first_coverage = compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        second, second_coverage = compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        self.assertEqual(first, second)
        self.assertEqual(first_coverage, second_coverage)
        self.assertEqual(self.brief, brief_before)
        self.assertEqual(self.mechanical, mechanical_before)
        self.assertEqual(self.review, review_before)
        self.assertEqual(self.inventory, inventory_before)
        self.assertIsNot(first["slots"], self.brief["slots"])
        self.assertIsNot(first["structure"], self.brief["structure"])

    def test_receipts_are_content_addressed(self):
        blueprint, _ = compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        receipts = {receipt["id"]: receipt for receipt in blueprint["provenance"]["receipts"]}
        self.assertEqual(set(receipts), {"intent-brief", "reference-mechanical-analysis", "reference-frame-review", "material-inventory"})
        self.assertEqual(receipts["intent-brief"]["sha256"], canonical_sha256(self.brief))
        self.assertEqual(receipts["reference-mechanical-analysis"]["sha256"], self.mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(receipts["reference-frame-review"]["sha256"], self.review["reference_frame_review_sha256"])
        self.assertEqual(receipts["material-inventory"]["sha256"], self.inventory["material_inventory_sha256"])
        self.assertEqual(blueprint["provenance"]["index_binding"]["material_inventory_sha256"], self.inventory["material_inventory_sha256"])
        self.assertEqual(blueprint["provenance"]["index_binding"]["semantic_database_sha256"], self.inventory["semantic_database_sha256"])

    def test_mechanical_without_frame_review_rejected(self):
        with self.assertRaises(BlueprintError):
            compile_hybrid(self.brief, self.mechanical, None, self.inventory)

    def test_forged_frame_review_rejected(self):
        other_mechanical, _ = self._strict_reference_fixture(prefix="hybrid-other")
        self.assertNotEqual(other_mechanical["reference_mechanical_analysis_sha256"], self.mechanical["reference_mechanical_analysis_sha256"])
        with self.assertRaises(BlueprintError):
            compile_hybrid(self.brief, self.mechanical, self._review_for_mechanical(other_mechanical), self.inventory)
        template = copy.deepcopy(self.review)
        template["shots"][0]["subject"] = "b-roll shot"
        template["reference_frame_review_sha256"] = canonical_sha256({key: value for key, value in template.items() if key != "reference_frame_review_sha256"})
        with self.assertRaises(BlueprintError):
            compile_hybrid(self.brief, self.mechanical, template, self.inventory)

    def _review_for_mechanical(self, mechanical):
        root = Path(self.temp.name)
        normalized = [{"shot_id": shot["id"], "frame_indices": [frame["index"] for frame in shot["frames"]], "frame_reads": [{"index": frame["index"], "read": True, "observation": f"observed frame {frame['index']}"} for frame in shot["frames"]], "subject": f"subject-{shot['id']}", "action": "moves", "timing": "middle", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "sharp", "editorial_use": "beat"} for shot in mechanical["detected_shots"]]
        quality_path = root / f"forged-{mechanical['reference_mechanical_analysis_sha256'][:8]}.json"
        quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": sum(len(shot["frames"]) for shot in mechanical["detected_shots"]), "shot_count": len(mechanical["detected_shots"]), "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path))
        return build_reference_frame_review(mechanical, interpretations=[{"frame_indices": row["frame_indices"], "frame_reads": row["frame_reads"], "subject": row["subject"], "action": row["action"], "timing": row["timing"], "composition": row["composition"], "movement": row["movement"], "lighting": row["lighting"], "quality_control": row["quality_control"], "editorial_use": row["editorial_use"]} for row in normalized], quality_artifact=quality, reviewer="synthetic_agent")

    def test_profile_mismatch_rejected(self):
        promise_mismatch = copy.deepcopy(self.brief)
        promise_mismatch["delivery_promise"] = "motion_led"
        with self.assertRaises(BlueprintError):
            compile_hybrid(promise_mismatch, self.mechanical, self.review, self.inventory)
        unknown_profile = copy.deepcopy(self.brief)
        unknown_profile["production_profile"] = "unknown_profile"
        with self.assertRaises(BlueprintError):
            compile_hybrid(unknown_profile, self.mechanical, self.review, self.inventory)

    def test_reference_sha_mismatch_rejected(self):
        Path(self.mechanical["detected_shots"][0]["frames"][0]["absolute_path"]).write_bytes(b"changed-bytes")
        with self.assertRaises(BlueprintError):
            compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        stale = copy.deepcopy(self.review)
        stale["reference_frame_review_sha256"] = "f" * 64
        with self.assertRaises(BlueprintError):
            compile_hybrid(self.brief, self.mechanical, stale, self.inventory)

    def test_empty_or_single_intent_rejected(self):
        for intents in ([], ["reference"], ["user_idea", "material_scope"], ["reference", "user_idea", "material_scope", "reference"]):
            with self.assertRaises(BlueprintError, msg=str(intents)):
                _validate_hybrid_intent_sources(intents)
        _validate_hybrid_intent_sources(list(HYBRID_INTENT_SOURCES))
        tampered = dict(copy.deepcopy(compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)[0]))
        tampered["intent_sources"] = ["user_idea"]
        with self.assertRaises(BlueprintError):
            validate_blueprint(tampered)

    def test_tampered_receipt_rejected(self):
        tampered = copy.deepcopy(self.review)
        tampered["review_receipt"]["reviewer"] = "spoofed-agent"
        tampered["reference_frame_review_sha256"] = canonical_sha256({key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"})
        with self.assertRaises(BlueprintError):
            compile_hybrid(self.brief, self.mechanical, tampered, self.inventory)

    def test_mutated_input_rejected(self):
        empty_deliverables = copy.deepcopy(self.brief)
        empty_deliverables["deliverables"] = []
        with self.assertRaises(BlueprintError):
            compile_hybrid(empty_deliverables, self.mechanical, self.review, self.inventory)
        unknown_beat = copy.deepcopy(self.brief)
        unknown_beat["slots"][0]["beat_id"] = "missing-beat"
        with self.assertRaises(BlueprintError):
            compile_hybrid(unknown_beat, self.mechanical, self.review, self.inventory)

    def test_invalid_idea_search_requirement_rejected(self):
        required_search = copy.deepcopy(self.brief)
        required_search["slots"][0]["semantic_requirements"][1]["required"] = True
        with self.assertRaises(BlueprintError):
            compile_hybrid(required_search, self.mechanical, self.review, self.inventory)
        fuzzy_match = copy.deepcopy(self.brief)
        fuzzy_match["slots"][0]["semantic_requirements"][1]["match"] = "fuzzy"
        with self.assertRaises(BlueprintError):
            compile_hybrid(fuzzy_match, self.mechanical, self.review, self.inventory)

    def test_reference_never_becomes_material_facts(self):
        leak = copy.deepcopy(self.brief)
        leak["slots"][0]["semantic_requirements"].append({"id": "leak", "field": "reference.shot_id", "accepted_values": ["ref-shot-a"], "required": False, "match": "exact", "eligibility_layer": "search_only"})
        with self.assertRaises(BlueprintError):
            compile_hybrid(leak, self.mechanical, self.review, self.inventory)
        blueprint, _ = compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        shot_ids = {shot["id"] for shot in blueprint["reference_extension"]["reviewed_shots"]}
        for slot in blueprint["slots"]:
            for requirement in slot["semantic_requirements"]:
                self.assertFalse(str(requirement["field"]).startswith("reference."))
                self.assertFalse(set(map(str, requirement["accepted_values"])) & shot_ids)

    def test_coverage_and_candidates_come_from_material_inventory(self):
        blueprint, coverage = compile_hybrid(self.brief, self.mechanical, self.review, self.inventory)
        self.assertTrue(coverage["slots"][0]["stable_supports"])
        self.assertEqual(coverage["slots"][0]["stable_supports"][0]["clip_id"], self.inventory["clips"][0]["clip_id"])
        candidate_set = build_candidate_set(blueprint, self.inventory, top_k=2)
        validate_candidate_set(candidate_set, blueprint, self.inventory)
        self.assertTrue(candidate_set["slots"][0]["candidates"])
        self.assertTrue(all(candidate["clip_id"] in {clip["clip_id"] for clip in self.inventory["clips"]} for candidate in candidate_set["slots"][0]["candidates"]))


if __name__ == "__main__":
    unittest.main()
