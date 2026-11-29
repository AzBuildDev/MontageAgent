import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.blueprint_match import build_candidate_set, build_coverage_report, validate_candidate_set, validate_coverage_report
from scripts.editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
from scripts.intent_compilers import compile_create, compile_discovered_direction, compile_reference, discover_directions, discover_shot_structure
from scripts.material_inventory import InventoryError, build_material_inventory, segment_provenance_receipt_sha256, validate_material_inventory, write_material_inventory
from scripts.native_video_v9_readonly import open_readonly, sha256_file
from scripts.slot_map import validate_slot_map
from tests.fixtures.build_synthetic_v9 import build_database

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = ROOT / "semantic_databases/native-video-v9-r2-dji_001/semantic-index-v9-r2-editing.sqlite"
REAL_SHA = "f5bce9447c0d7c0eaaba5f265b54f73bb84e310ccd89e2a1e54f31f1b520642d"
FIXTURE = json.loads((ROOT / "tests/fixtures/canonical_blueprint.json").read_text(encoding="utf-8"))
NORMALIZED_BRIEF_FIXTURE = json.loads((ROOT / "tests/fixtures/normalized_idea_brief.json").read_text(encoding="utf-8"))
REFERENCE_ANALYSIS_FIXTURE = json.loads((ROOT / "tests/fixtures/reference_analysis.json").read_text(encoding="utf-8"))


def inventory_in_temp():
    temp = tempfile.TemporaryDirectory()
    db = build_database(Path(temp.name) / "synthetic.sqlite")
    return temp, db, build_material_inventory(db)


def blueprint_for(inventory, requirement, profile="story_montage", target=1.5):
    value = copy.deepcopy(FIXTURE)
    value["blueprint_id"] = f"phase16-{profile}"
    value["production_profile"] = profile
    value["delivery_promise"] = route("create", profile)["default_delivery_promise"]
    value["slots"][0]["target_duration_seconds"] = target
    value["slots"][0]["semantic_requirements"] = [requirement]
    value["provenance"]["index_binding"] = {"semantic_database_sha256": inventory["semantic_database_sha256"], "material_inventory_sha256": inventory["material_inventory_sha256"]}
    validate_blueprint(value)
    return value


def rich_direction_inventory(base_inventory):
    """Build a validated inventory whose segments yield more than three discover directions."""
    inventory = copy.deepcopy(base_inventory)
    clips = []
    for index in range(6):
        clip = copy.deepcopy(inventory["clips"][0])
        clip["clip_id"] = f"clip-rich-{index}"
        clip["attempt_id"] = f"attempt-rich-{index}"
        clip["index_sha256"] = "d" * 64
        clip["source_sha256"] = "b" * 64
        clip["editing_policy_sha256"] = "c" * 64
        clip["relative_path"] = f"rich-{index}.mp4"
        segment = clip["segments"][0]
        segment["segment_index"] = 0
        segment["start_seconds"] = float(index)
        segment["end_seconds"] = float(index) + 10.0
        segment["provenance"]["attempt_id"] = clip["attempt_id"]
        segment["provenance"]["chunk_id"] = f"chunk-rich-{index}"
        segment["provenance"]["run_ids"] = {"generator": f"run-rich-{index}"}
        facts, evidence_rows = [], []
        for position, (field, value) in enumerate((("subject.category", f"rich-{index}-a"), ("environment.context", f"rich-{index}-b"))):
            evidence_id = f"rich-ev-{index}-{position}"
            row = copy.deepcopy(segment["evidence"][0])
            row["evidence_id"] = evidence_id
            row["clip_id"] = clip["clip_id"]
            row["attempt_id"] = clip["attempt_id"]
            row["chunk_id"] = segment["provenance"]["chunk_id"]
            row["field_path"] = field
            evidence_rows.append(row)
            fact = copy.deepcopy(segment["stable_facts"][0])
            fact["field"] = field
            fact["value"] = value
            fact["evidence_ids"] = [evidence_id]
            fact["evidence_sha256"] = row["evidence_sha256"]
            fact["evidence_refs"] = [{"evidence_id": evidence_id, "evidence_row_sha256": row["evidence_sha256"], "field_path": row["field_path"], "source_kind": row["source_kind"], "source_run_id": row["source_run_id"], "confidence": row["confidence"], "metrics": row["metrics"]}]
            facts.append(fact)
        segment["stable_facts"] = facts
        segment["candidate_facts"] = []
        segment["disputed_facts"] = []
        segment["evidence"] = evidence_rows
        segment["segment_provenance_receipt_sha256"] = segment_provenance_receipt_sha256(clip_id=clip["clip_id"], attempt_id=clip["attempt_id"], segment_index=0, start_seconds=segment["start_seconds"], end_seconds=segment["end_seconds"], source_sha256=clip["source_sha256"], current_index_sha256=clip["index_sha256"], editing_policy_version=clip["editing_policy_version"], editing_policy_sha256=clip["editing_policy_sha256"], provenance=segment["provenance"], evidence=evidence_rows)
        clip["segments"] = [segment]
        clips.append(clip)
    inventory["clips"] = clips
    inventory["material_inventory_sha256"] = canonical_sha256({key: value for key, value in inventory.items() if key != "material_inventory_sha256"})
    validate_material_inventory(inventory)
    return inventory


class InventoryTests(unittest.TestCase):
    def test_synthetic_inventory_is_deterministic_and_tamper_detected(self):
        temp, db, first = inventory_in_temp()
        try:
            second = build_material_inventory(db)
            self.assertEqual(first, second)
            tampered = copy.deepcopy(first); tampered["clips"][0]["relative_path"] = "tampered.mp4"
            with self.assertRaises(InventoryError): validate_material_inventory(tampered)
        finally: temp.cleanup()

    def test_synthetic_index_json_mismatch_and_missing_evidence_fail_closed(self):
        temp, db, _ = inventory_in_temp()
        try:
            connection = sqlite3.connect(db)
            row = connection.execute("select index_json from native_video_editing_indexes").fetchone()[0]
            value = json.loads(row); value["relative_path"] = "wrong.mp4"
            connection.execute("update native_video_editing_indexes set index_json=?", (json.dumps(value),)); connection.commit(); connection.close()
            with self.assertRaises(InventoryError): build_material_inventory(db)
        finally: temp.cleanup()

    def test_index_json_fact_and_segment_identity_mismatches_fail_closed(self):
        for mutation in ("fact", "extra", "missing", "duplicate"):
            temp, db, _ = inventory_in_temp()
            try:
                connection = sqlite3.connect(db)
                row = connection.execute("select index_json from native_video_editing_indexes").fetchone()[0]
                value = json.loads(row)
                if mutation == "fact": value["segments"][0]["stable_facts"][0]["value"] = "tampered"
                elif mutation == "extra": value["segments"].append(copy.deepcopy(value["segments"][0])); value["segments"][-1]["segment_index"] = 2
                elif mutation == "missing": value["segments"] = value["segments"][:1]
                else: value["segments"][1]["segment_index"] = 0
                connection.execute("update native_video_editing_indexes set index_json=?", (json.dumps(value),)); connection.commit(); connection.close()
                with self.assertRaises(InventoryError, msg=mutation): build_material_inventory(db)
            finally: temp.cleanup()

    def test_segment_provenance_receipt_tamper_is_rejected(self):
        temp, db, inventory = inventory_in_temp()
        try:
            tampered = copy.deepcopy(inventory); tampered["clips"][0]["segments"][0]["provenance"]["run_ids"]["generator"] = "tampered"
            tampered["material_inventory_sha256"] = canonical_sha256({key: value for key, value in tampered.items() if key != "material_inventory_sha256"})
            with self.assertRaises(InventoryError): validate_material_inventory(tampered)
        finally: temp.cleanup()
        temp, db, _ = inventory_in_temp()
        try:
            connection = sqlite3.connect(db); connection.execute("delete from native_video_editing_evidence where evidence_id='evidence-0'"); connection.commit(); connection.close()
            with self.assertRaises(InventoryError): build_material_inventory(db)
        finally: temp.cleanup()

    def test_inventory_writer_is_atomic_and_readonly(self):
        temp, db, inventory = inventory_in_temp()
        try:
            before = sha256_file(db)
            with closing(open_readonly(db)) as connection:
                with self.assertRaises(sqlite3.OperationalError): connection.execute("create table forbidden(x integer)")
            output = Path(temp.name) / "inventory.json"; write_material_inventory(inventory, output)
            self.assertEqual(before, sha256_file(db)); self.assertEqual(inventory, json.loads(output.read_text()))
        finally: temp.cleanup()

    def test_inventory_schema_and_cross_field_evidence_are_fail_closed(self):
        temp, db, inventory = inventory_in_temp()
        try:
            unknown = copy.deepcopy(inventory); unknown["clips"][0]["segments"][0]["stable_facts"][0]["untrusted"] = True
            with self.assertRaises(InventoryError): validate_material_inventory(unknown)
            broken = copy.deepcopy(inventory); row = broken["clips"][0]["segments"][0]["evidence"][0]; row["evidence_sha256"] = "f" * 64
            broken["material_inventory_sha256"] = canonical_sha256({key: value for key, value in broken.items() if key != "material_inventory_sha256"})
            with self.assertRaises(InventoryError): validate_material_inventory(broken)
            nonfinite = copy.deepcopy(inventory); nonfinite["clips"][0]["segments"][0]["end_seconds"] = float("nan")
            with self.assertRaises(InventoryError): validate_material_inventory(nonfinite)
        finally: temp.cleanup()

    def test_real_v9_readonly_integration_counts_and_sha(self):
        if not REAL_DB.is_file():
            self.skipTest("private native-video v9-r2 integration database is not present")
        before = sha256_file(REAL_DB)
        inventory = build_material_inventory(REAL_DB, expected_sha256=REAL_SHA)
        self.assertEqual(before, REAL_SHA); self.assertEqual(len(inventory["clips"]), 10); self.assertEqual(sum(len(c["segments"]) for c in inventory["clips"]), 32); self.assertEqual(sum(len(s["evidence"]) for c in inventory["clips"] for s in c["segments"]), 1148)
        self.assertEqual(before, sha256_file(REAL_DB)); validate_material_inventory(inventory)


class CoverageAndCompilerTests(unittest.TestCase):
    def setUp(self): self.temp, self.db, self.inventory = inventory_in_temp()
    def tearDown(self): self.temp.cleanup()

    def test_supported_weak_missing_and_candidate_disputed_boundaries(self):
        supported = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"})
        report = build_coverage_report(supported, self.inventory); self.assertEqual(report["slots"][0]["status"], "supported"); validate_coverage_report(report, supported, self.inventory)
        weak = blueprint_for(self.inventory, {"id": "r", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "exact", "eligibility_layer": "search_only"})
        self.assertEqual(build_coverage_report(weak, self.inventory)["slots"][0]["status"], "weak")
        missing = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["underwater"], "required": True, "match": "exact", "eligibility_layer": "stable_only"})
        missing_report = build_coverage_report(missing, self.inventory); self.assertEqual(missing_report["slots"][0]["status"], "missing"); self.assertTrue(missing_report["blocking_gaps"])
        disputed = blueprint_for(self.inventory, {"id": "r", "field": "camera_motion.state", "accepted_values": ["moving"], "required": False, "match": "exact", "eligibility_layer": "search_only"})
        self.assertTrue(build_coverage_report(disputed, self.inventory)["slots"][0]["disputed_warnings"])

    def test_create_discover_reference_compilers_and_three_profiles(self):
        fixture_blueprint, fixture_coverage = compile_create(NORMALIZED_BRIEF_FIXTURE, self.inventory); self.assertEqual(fixture_coverage["blueprint_sha256"], canonical_sha256(fixture_blueprint))
        profile_briefs = {
            "story_montage": ("story", "wide establishing movement", "hero_cut"),
            "talking_head": ("talking", "close person explanation", "talking_head_cut"),
            "clip_factory": ("factory", "wide batch clip", "batch_clip"),
        }
        for profile, (blueprint_id, query, deliverable_kind) in profile_briefs.items():
            brief = {"brief_version": "mac-intent-brief-1", "blueprint_id": blueprint_id, "production_profile": profile, "deliverables": [{"id": "out", "kind": deliverable_kind}], "structure": copy.deepcopy(FIXTURE["structure"]), "slots": copy.deepcopy(FIXTURE["slots"])}
            brief["slots"][0]["visual_query"] = query
            compiled, coverage = compile_create(brief, self.inventory); self.assertEqual(compiled["mode"], "create"); self.assertIn("aggregate_status", coverage); self.assertEqual(coverage["blueprint_sha256"], canonical_sha256(compiled))
        directions = discover_directions(self.inventory); self.assertGreaterEqual(len(directions), 2); self.assertGreaterEqual(len(directions[0]["requirements"]), 2); self.assertEqual(directions[0]["material_inventory_sha256"], self.inventory["material_inventory_sha256"])
        structure_and_slots = discover_shot_structure(directions[0], self.inventory, 3.0)
        compiled, _ = compile_discovered_direction(directions[0], self.inventory, slots=structure_and_slots["slots"], structure=structure_and_slots["structure"]); self.assertEqual(compiled["mode"], "discover")
        with self.assertRaises(Exception): compile_discovered_direction(directions[0], self.inventory, slots=FIXTURE["slots"], structure=FIXTURE["structure"])
        reference = REFERENCE_ANALYSIS_FIXTURE
        compiled, coverage = compile_reference(reference, self.inventory, blueprint_id="reference-1", structure=FIXTURE["structure"], slots=FIXTURE["slots"]); self.assertEqual(compiled["mode"], "remake"); self.assertEqual(coverage["blueprint_sha256"], canonical_sha256(compiled)); self.assertIn("reference_extension", compiled)

    def test_discover_directions_limit_is_faithful_and_fail_closed(self):
        rich = rich_direction_inventory(self.inventory)
        all_directions = discover_directions(rich, limit=10)
        self.assertGreaterEqual(len(all_directions), 4)
        self.assertEqual(discover_directions(rich, limit=1), all_directions[:1])
        self.assertEqual(discover_directions(rich, limit=3), all_directions[:3])
        self.assertEqual(discover_directions(rich), all_directions[:3])
        self.assertEqual([item["direction_id"] for item in discover_directions(rich, limit=1)], [all_directions[0]["direction_id"]])
        for bad in (True, False, 0, -1, 11, "3", 3.5, None):
            with self.assertRaises(BlueprintError, msg=f"limit {bad!r} was accepted"): discover_directions(rich, limit=bad)
        unusable = copy.deepcopy(rich)
        for clip in unusable["clips"]:
            for segment in clip["segments"]: segment["quality"]["usable"] = False
        unusable["material_inventory_sha256"] = canonical_sha256({key: value for key, value in unusable.items() if key != "material_inventory_sha256"})
        gap = discover_directions(unusable, limit=10)
        self.assertEqual(len(gap), 1); self.assertTrue(gap[0]["blocking_gaps"]); self.assertEqual(gap[0]["requirements"], [])

    def test_per_beat_mixed_coverage_is_not_aggregate_copy(self):
        value = copy.deepcopy(FIXTURE); value["blueprint_id"] = "mixed"; value["provenance"]["index_binding"] = {"semantic_database_sha256": self.inventory["semantic_database_sha256"], "material_inventory_sha256": self.inventory["material_inventory_sha256"]}
        value["structure"]["beats"].append({"id": "b2", "order": 1, "role": "payoff", "duration_seconds": 2})
        value["slots"].append({"id": "s2", "beat_id": "b2", "required": True, "target_duration_seconds": 1.5, "visual_query": "underwater", "semantic_requirements": [{"id": "under", "field": "environment.context", "accepted_values": ["underwater"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}], "editorial_role": "payoff visual"})
        validate_blueprint(value); report = build_coverage_report(value, self.inventory); self.assertEqual(report["aggregate_status"], "mixed")
        compiled, final_report = compile_create({"brief_version": "mac-intent-brief-1", "blueprint_id": "mixed", "production_profile": "story_montage", "deliverables": value["deliverables"], "structure": value["structure"], "slots": value["slots"]}, self.inventory)
        self.assertEqual(final_report["blueprint_sha256"], canonical_sha256(compiled)); self.assertEqual([beat["status"] for beat in compiled["coverage"]["beats"]], ["supported", "missing"]); self.assertEqual(compiled["coverage"]["status"], "mixed"); self.assertTrue(any(gap["id"] == "coverage-gap-s2" for gap in compiled["gaps"]))

    def test_candidate_sort_tie_break_overlap_and_no_frame_receipt(self):
        candidate_blueprint = blueprint_for(self.inventory, {"id": "r", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "exact", "eligibility_layer": "search_only"}, target=10)
        result = build_candidate_set(candidate_blueprint, self.inventory, top_k=2); validate_candidate_set(result, candidate_blueprint, self.inventory)
        candidates = result["slots"][0]["candidates"]; self.assertEqual([c["segment_index"] for c in candidates], [0, 1]); self.assertTrue(any(c["overlap_group"].startswith("overlap:") for c in candidates)); self.assertTrue(result["slots"][0]["review_required"]); self.assertTrue(all(c["candidate_tier"] == "exploratory_only" for c in candidates))
        self.assertFalse(any("frame" in key for key in json.dumps(result).lower().split()))
        tampered = copy.deepcopy(result); tampered["slots"][0]["candidates"][0]["score"] += 1
        with self.assertRaises(Exception): validate_candidate_set(tampered, candidate_blueprint, self.inventory)

    def test_stable_candidates_still_require_frame_review_and_carry_slot_map_identity(self):
        stable = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=10)
        result = build_candidate_set(stable, self.inventory, top_k=2); validate_candidate_set(result, stable, self.inventory)
        slot_result = result["slots"][0]; self.assertTrue(slot_result["review_required"]); self.assertEqual(sum(candidate["automatic_eligible"] for candidate in slot_result["candidates"]), 1)
        candidate = next(item for item in slot_result["candidates"] if item["automatic_eligible"])
        frame = {"frame_sha256": "e" * 64, "time_seconds": candidate["source_start_seconds"]}
        slot_map = {"schema_version": 1, "slot_map_id": "from-candidate", "blueprint_sha256": canonical_sha256(stable), "material_inventory_sha256": self.inventory["material_inventory_sha256"], "entries": [{"slot_id": "s1", "status": "accepted", "source_binding": {"clip_id": candidate["clip_id"], "attempt_id": candidate["attempt_id"], "segment_index": candidate["segment_index"], "segment_start_seconds": candidate["segment_start_seconds"], "segment_end_seconds": candidate["segment_end_seconds"], "source_in_seconds": candidate["source_start_seconds"], "source_out_seconds": candidate["source_end_seconds"], "source_sha256": candidate["source_sha256"], "semantic_database_sha256": candidate["semantic_database_sha256"], "current_index_sha256": candidate["current_index_sha256"]}, "segment_provenance": {"chunk_id": candidate["chunk_id"], "editing_policy_sha256": candidate["editing_policy_sha256"], "provenance_receipt_sha256": candidate["segment_provenance_receipt_sha256"]}, "windows_index_evidence": candidate["evidence_receipts"], "frame_review_receipt": {"receipt_sha256": "f" * 64, "status": "verified", "batch_id": "batch-1", "reviewer": "human"}, "frame_review_evidence": [frame]}]}
        validate_slot_map(slot_map, stable)

    def test_required_stable_mismatch_is_exploratory_only_and_candidate_tamper_is_rejected(self):
        value = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["underwater"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=1.5)
        value["slots"][0]["semantic_requirements"].append({"id": "candidate", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "exact", "eligibility_layer": "search_only"})
        result = build_candidate_set(value, self.inventory); self.assertTrue(result["slots"][0]["candidates"]); self.assertTrue(all(not item["automatic_eligible"] and item["candidate_tier"] == "exploratory_only" for item in result["slots"][0]["candidates"]))
        for candidate in result["slots"][0]["candidates"]:
            basis_refs = {ref["evidence_id"] for group in (candidate["stable_match_basis"], candidate["candidate_only_matches"], candidate["disputed_warnings"]) for basis in group for ref in basis["evidence_refs"]}
            self.assertEqual(basis_refs, {ref["evidence_id"] for ref in candidate["evidence_receipts"]}); self.assertTrue(candidate["evidence_receipts"])
        tampered = copy.deepcopy(result); tampered["slots"][0]["candidates"][0]["candidate_tier"] = "automatic_eligible"; tampered["candidate_set_sha256"] = canonical_sha256({key: item for key, item in tampered.items() if key != "candidate_set_sha256"})
        with self.assertRaises(Exception): validate_candidate_set(tampered, value)

    def test_overlap_suppression_is_deterministic(self):
        value = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=10)
        first = build_candidate_set(value, self.inventory, top_k=2); second = build_candidate_set(value, self.inventory, top_k=2); self.assertEqual(first, second); self.assertTrue(first["slots"][0]["suppressed_overlaps"]); self.assertEqual(first["slots"][0]["candidates"][1]["candidate_tier"], "exploratory_only")

    def test_schema_unknown_and_reference_malformed_inputs_reject(self):
        brief = {"brief_version": "mac-intent-brief-1", "blueprint_id": "bad", "production_profile": "story_montage", "deliverables": FIXTURE["deliverables"], "structure": FIXTURE["structure"], "slots": FIXTURE["slots"], "unexpected": True}
        with self.assertRaises(Exception): compile_create(brief, self.inventory)
        reference = {"status": "verified", "reference_file": {"sha256": "1" * 64, "duration_seconds": 2}, "analysis_receipt": {"receipt_sha256": "2" * 64, "analysis_sha256": "3" * 64, "status": "verified"}, "shots": [{"id": "ref-1", "in_seconds": 0, "out_seconds": 1, "evidence_frames": [{"frame_sha256": "4" * 64, "frame_receipt_sha256": "5" * 64}]}], "unexpected": True}
        with self.assertRaises(Exception): compile_reference(reference, self.inventory, blueprint_id="bad-ref", structure=FIXTURE["structure"], slots=FIXTURE["slots"])

    def test_candidate_resigned_score_basis_rank_and_suppression_attacks_reject(self):
        blueprint = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=10)
        original = build_candidate_set(blueprint, self.inventory, top_k=2)
        attacks = []
        score = copy.deepcopy(original); score["slots"][0]["candidates"][0]["score"] += 999999; attacks.append(score)
        for key, value in (("value", "underwater"), ("field", "fake.field"), ("requirement_id", "fake-requirement")):
            basis = copy.deepcopy(original); basis["slots"][0]["candidates"][0]["stable_match_basis"][0][key] = value; attacks.append(basis)
        rank = copy.deepcopy(original); rank["slots"][0]["candidates"][0]["rank"] = 99; attacks.append(rank)
        suppression = copy.deepcopy(original); suppression["slots"][0]["suppressed_overlaps"] = []; attacks.append(suppression)
        for attack in attacks:
            attack["candidate_set_sha256"] = canonical_sha256({key: value for key, value in attack.items() if key != "candidate_set_sha256"})
            with self.assertRaises(Exception): validate_candidate_set(attack, blueprint, self.inventory)

    def test_exploratory_candidate_round_trips_strict_slot_map_after_review(self):
        blueprint = blueprint_for(self.inventory, {"id": "r", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "exact", "eligibility_layer": "search_only"}, target=10)
        artifact = build_candidate_set(blueprint, self.inventory, top_k=1); validate_candidate_set(artifact, blueprint, self.inventory)
        candidate = artifact["slots"][0]["candidates"][0]; self.assertFalse(candidate["automatic_eligible"]); self.assertTrue(candidate["evidence_receipts"])
        entry = {"slot_id": "s1", "status": "accepted", "source_binding": {"clip_id": candidate["clip_id"], "attempt_id": candidate["attempt_id"], "segment_index": candidate["segment_index"], "segment_start_seconds": candidate["segment_start_seconds"], "segment_end_seconds": candidate["segment_end_seconds"], "source_in_seconds": candidate["source_start_seconds"], "source_out_seconds": candidate["source_end_seconds"], "source_sha256": candidate["source_sha256"], "semantic_database_sha256": candidate["semantic_database_sha256"], "current_index_sha256": candidate["current_index_sha256"]}, "segment_provenance": {"chunk_id": candidate["chunk_id"], "editing_policy_sha256": candidate["editing_policy_sha256"], "provenance_receipt_sha256": candidate["segment_provenance_receipt_sha256"]}, "windows_index_evidence": candidate["evidence_receipts"], "frame_review_receipt": {"receipt_sha256": "f" * 64, "status": "verified", "batch_id": "exploratory-review", "reviewer": "human"}, "frame_review_evidence": [{"frame_sha256": "e" * 64, "time_seconds": candidate["source_start_seconds"]}]}
        validate_slot_map({"schema_version": 1, "slot_map_id": "exploratory-roundtrip", "blueprint_sha256": canonical_sha256(blueprint), "material_inventory_sha256": self.inventory["material_inventory_sha256"], "entries": [entry]}, blueprint)

    def test_reference_content_receipt_rejects_placeholder_and_shot_tamper(self):
        reference = copy.deepcopy(REFERENCE_ANALYSIS_FIXTURE)
        placeholder = copy.deepcopy(reference); placeholder["analysis_receipt"]["analysis_sha256"] = "3" * 64; placeholder["analysis_receipt"]["receipt_sha256"] = canonical_sha256({"analysis_sha256": "3" * 64, "status": "verified"})
        with self.assertRaises(Exception): compile_reference(placeholder, self.inventory, blueprint_id="placeholder", structure=FIXTURE["structure"], slots=FIXTURE["slots"])
        shot_tamper = copy.deepcopy(reference); shot_tamper["shots"][0]["out_seconds"] = 1.5
        with self.assertRaises(Exception): compile_reference(shot_tamper, self.inventory, blueprint_id="shot-tamper", structure=FIXTURE["structure"], slots=FIXTURE["slots"])

    def test_old_blueprint_rejects_resigned_inventory_trust_anchor(self):
        blueprint = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"})
        resigned = copy.deepcopy(self.inventory); resigned["clips"][0]["segments"][0]["stable_facts"][0]["value"] = "tampered"; resigned["material_inventory_sha256"] = canonical_sha256({key: value for key, value in resigned.items() if key != "material_inventory_sha256"}); validate_material_inventory(resigned)
        with self.assertRaises(Exception): build_coverage_report(blueprint, resigned)
        with self.assertRaises(Exception): build_candidate_set(blueprint, resigned)

    def test_candidate_validation_requires_both_trust_anchors_and_retrieval_parameters(self):
        blueprint = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=10)
        artifact = build_candidate_set(blueprint, self.inventory, top_k=2)
        self.assertEqual(len(artifact["slots"][0]["candidates"]), 2)
        with self.assertRaises(Exception): validate_candidate_set(artifact)
        tampered = copy.deepcopy(artifact); tampered["retrieval_parameters"]["top_k"] = 1; tampered["candidate_set_sha256"] = canonical_sha256({key: value for key, value in tampered.items() if key != "candidate_set_sha256"})
        with self.assertRaises(Exception): validate_candidate_set(tampered, blueprint, self.inventory)


if __name__ == "__main__": unittest.main()
