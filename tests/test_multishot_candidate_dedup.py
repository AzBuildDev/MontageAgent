"""Mode-general cross-slot non-overlap for multi-shot candidate retrieval.

Covers: four-mode packing of one long segment into deterministic disjoint
sub-windows, reservations robustness (out-of-order/adjacent/contained),
per-clip reservation independence, single-slot compatibility, top_k>1
candidate avoidance, tamper rejection, and planner-compiled integration for
create (idea_planner), remake/hybrid (reference_brief_planner), and discover.
"""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts.blueprint_match import _earliest_available_window, build_candidate_set, validate_candidate_set
from scripts.editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
from scripts.hybrid_compiler import compile_hybrid
from scripts.idea_planner import build_brief
from scripts.intent_compilers import (
    compile_create,
    compile_discovered_direction,
    compile_reference_strict,
    discover_directions,
    discover_shot_structure,
)
from scripts.material_inventory import build_material_inventory, segment_provenance_receipt_sha256, validate_material_inventory
from scripts.phase17_contracts import build_reference_frame_review, build_reference_mechanical_analysis, build_reference_quality_artifact
from scripts.reference_brief_planner import build_reference_brief
from tests.fixtures.build_synthetic_v9 import build_database

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests/fixtures/canonical_blueprint.json").read_text(encoding="utf-8"))
REQUIREMENT = {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}
MODE_INTENTS = {"create": ["user_idea"], "discover": ["material_scope"], "remake": ["reference"], "hybrid": ["reference", "user_idea"]}
MODES = ("create", "discover", "remake", "hybrid")


def _resign(inventory: dict) -> dict:
    inventory["material_inventory_sha256"] = canonical_sha256({key: value for key, value in inventory.items() if key != "material_inventory_sha256"})
    validate_material_inventory(inventory)
    return inventory


def _custom_inventory(base_inventory: dict, clips: list[tuple[str, str, list[tuple[float, float]]]]) -> dict:
    """Build a validated inventory from (clip_id, relative_path, [(start, end)]) rows.

    Every segment carries the same stable facts (environment.context=outdoor,
    composition.shot_scale=wide, lighting.editing_light=daylight) and no
    candidate/disputed facts, so a stable-only outdoor/indoor requirement
    yields automatic-eligible candidates.
    """
    inventory = copy.deepcopy(base_inventory)
    built = []
    for clip_index, (clip_id, relative_path, ranges) in enumerate(clips):
        clip = copy.deepcopy(inventory["clips"][0])
        clip["clip_id"] = clip_id
        clip["attempt_id"] = f"attempt-{clip_id}"
        clip["index_sha256"] = f"{clip_index + 1:064x}"
        clip["source_sha256"] = f"{clip_index + 11:064x}"
        clip["editing_policy_sha256"] = f"{clip_index + 21:064x}"
        clip["relative_path"] = relative_path
        segments = []
        for index, (start, end) in enumerate(ranges):
            segment = copy.deepcopy(clip["segments"][0])
            segment["segment_index"] = index
            segment["start_seconds"] = float(start)
            segment["end_seconds"] = float(end)
            segment["provenance"]["attempt_id"] = clip["attempt_id"]
            segment["provenance"]["chunk_id"] = f"chunk-{clip_id}-{index}"
            segment["provenance"]["run_ids"] = {"generator": f"run-{clip_id}-{index}"}
            rows = []
            for position, field in enumerate(("environment.context", "composition.shot_scale", "lighting.editing_light")):
                row = copy.deepcopy(segment["evidence"][position])
                row["evidence_id"] = f"ev-{clip_id}-{index}-{position}"
                row["clip_id"] = clip["clip_id"]
                row["attempt_id"] = clip["attempt_id"]
                row["chunk_id"] = segment["provenance"]["chunk_id"]
                row["field_path"] = field
                rows.append(row)
            facts = []
            for position, (field, value) in enumerate((("environment.context", "outdoor"), ("composition.shot_scale", "wide"), ("lighting.editing_light", "daylight"))):
                fact = copy.deepcopy(segment["stable_facts"][position])
                fact["field"] = field
                fact["value"] = value
                fact["evidence_ids"] = [rows[position]["evidence_id"]]
                fact["evidence_sha256"] = rows[position]["evidence_sha256"]
                fact["evidence_refs"] = [{"evidence_id": rows[position]["evidence_id"], "evidence_row_sha256": rows[position]["evidence_sha256"], "field_path": rows[position]["field_path"], "source_kind": rows[position]["source_kind"], "source_run_id": rows[position]["source_run_id"], "confidence": rows[position]["confidence"], "metrics": rows[position]["metrics"]}]
                facts.append(fact)
            segment["stable_facts"] = facts
            segment["candidate_facts"] = []
            segment["disputed_facts"] = []
            segment["evidence"] = rows
            segment["segment_provenance_receipt_sha256"] = segment_provenance_receipt_sha256(clip_id=clip["clip_id"], attempt_id=clip["attempt_id"], segment_index=index, start_seconds=segment["start_seconds"], end_seconds=segment["end_seconds"], source_sha256=clip["source_sha256"], current_index_sha256=clip["index_sha256"], editing_policy_version=clip["editing_policy_version"], editing_policy_sha256=clip["editing_policy_sha256"], provenance=segment["provenance"], evidence=rows)
            segments.append(segment)
        clip["segments"] = segments
        built.append(clip)
    inventory["clips"] = built
    return _resign(inventory)


def _minimal_reference_extension() -> dict:
    return {
        "reference_file": {"sha256": "1" * 64, "duration_seconds": 2.0},
        "analysis_receipt": {"receipt_sha256": "2" * 64, "analysis_sha256": "3" * 64, "status": "verified"},
        "shots": [{"id": "ref-1", "in_seconds": 0.0, "out_seconds": 1.0, "evidence_frames": [{"frame_sha256": "4" * 64, "frame_receipt_sha256": "5" * 64}]}],
    }


def _multislot_blueprint(inventory: dict, mode: str, durations: list[float], *, requirement: dict | None = None) -> dict:
    value = copy.deepcopy(FIXTURE)
    value["blueprint_id"] = f"dedup-{mode}-{len(durations)}"
    value["mode"] = mode
    value["delivery_promise"] = route(mode, "story_montage")["default_delivery_promise"]
    value["intent_sources"] = list(MODE_INTENTS[mode])
    value["structure"] = {"beats": [{"id": f"b{i + 1}", "order": i, "role": "hook", "duration_seconds": float(d)} for i, d in enumerate(durations)], "ending": {"kind": "button"}}
    value["slots"] = []
    for index, duration in enumerate(durations):
        slot = copy.deepcopy(FIXTURE["slots"][0])
        slot["id"] = f"s{index + 1}"
        slot["beat_id"] = f"b{index + 1}"
        slot["target_duration_seconds"] = float(duration)
        slot["semantic_requirements"] = [copy.deepcopy(requirement)] if requirement else copy.deepcopy(FIXTURE["slots"][0]["semantic_requirements"])
        value["slots"].append(slot)
    value["coverage"] = {"status": "supported", "beats": [{"beat_id": f"b{i + 1}", "status": "supported", "evidence_refs": ["inventory-evidence-001"]} for i in range(len(durations))]}
    value["provenance"]["index_binding"] = {"semantic_database_sha256": inventory["semantic_database_sha256"], "material_inventory_sha256": inventory["material_inventory_sha256"]}
    if mode in ("remake", "hybrid"):
        value["reference_extension"] = _minimal_reference_extension()
    validate_blueprint(value)
    return value


def _reference_fixture(root: Path, prefix: str = "ref"):
    source = root / f"{prefix}.mov"
    source.write_bytes(f"{prefix}-source".encode())
    frames = []
    for index in range(3):
        frame = root / f"{prefix}-{index}.jpg"
        frame.write_bytes(f"{prefix}-frame-{index}".encode())
        frames.append(frame)
    mechanical = build_reference_mechanical_analysis(
        source,
        detected_shots=[
            {"id": f"shot-{index + 1}", "in_seconds": float(index), "out_seconds": float(index + 1), "frames": [{"time_seconds": index + 0.5, "absolute_path": str(frames[index])}]}
            for index in range(3)
        ],
        ffprobe_receipt={"tool": "synthetic", "version": "fixture"},
    )
    interpretations = [
        {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": f"person walks through a bright opening in shot {index + 1}"}], "subject": "person", "action": "walks forward", "timing": f"beat {index + 1}", "composition": "wide centered", "movement": "slow forward", "lighting": "daylight from left", "quality_control": "sharp stable frame", "editorial_use": f"beat {index + 1}"}
        for index in range(3)
    ]
    normalized = [dict(interpretations[index], shot_id=f"shot-{index + 1}") for index in range(3)]
    quality_path = root / f"{prefix}-quality.json"
    quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 3, "shot_count": 3, "reviewed_shots_sha256": canonical_sha256(normalized)}), encoding="utf-8")
    quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path))
    review = build_reference_frame_review(mechanical, interpretations=interpretations, quality_artifact=quality, reviewer="synthetic_agent")
    return mechanical, review


def _primary(artifact: dict, slot_index: int) -> dict:
    candidates = artifact["slots"][slot_index]["candidates"]
    if not candidates:
        return None
    return next((candidate for candidate in candidates if candidate["automatic_eligible"]), candidates[0])


def _overlap(first: dict, second: dict) -> bool:
    return first["clip_id"] == second["clip_id"] and first["source_start_seconds"] < second["source_end_seconds"] and second["source_start_seconds"] < first["source_end_seconds"]


class EarliestAvailableWindowTests(unittest.TestCase):
    def test_out_of_order_adjacent_and_contained_reservations(self):
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(12.0, 18.0), (0.0, 6.0)]), (6.0, 12.0))
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(0.0, 6.0), (6.0, 12.0)]), (12.0, 18.0))
        self.assertEqual(_earliest_available_window(0.0, 24.0, 6.0, [(12.0, 18.0), (6.0, 12.0), (0.0, 6.0)]), (18.0, 24.0))
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(0.0, 18.0), (4.0, 10.0)]), None)
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(0.0, 6.0), (2.0, 4.0)]), (6.0, 12.0))
        self.assertEqual(_earliest_available_window(0.0, 26.0, 6.0, [(14.0, 20.0), (0.0, 6.0), (6.0, 12.0)]), (20.0, 26.0), "adjacent [0,12) merges; the 2s [12,14) gap is skipped")

    def test_boundary_touching_is_not_overlap_and_never_exceeds_segment_end(self):
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(6.0, 12.0)]), (0.0, 6.0))
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(0.0, 6.0)]), (6.0, 12.0))
        self.assertEqual(_earliest_available_window(0.0, 24.0, 6.0, [(0.0, 6.0), (6.0, 12.0), (12.0, 18.0)]), (18.0, 24.0))
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(0.0, 6.0), (6.0, 12.0), (12.0, 18.0)]), None)
        for segment_start, segment_end, target, reserved in (
            (0.0, 20.0, 6.0, [(0.0, 5.0), (6.0, 11.0)]),
            (8.0, 28.0, 6.0, [(10.0, 16.0)]),
            (0.0, 18.0, 6.0, [(0.0, 6.0), (6.0, 12.0)]),
            (0.0, 0.03, 0.01, []),
        ):
            result = _earliest_available_window(segment_start, segment_end, target, reserved)
            self.assertIsNotNone(result)
            start, end = result
            self.assertGreaterEqual(start, segment_start)
            self.assertLessEqual(end, segment_end)
            self.assertAlmostEqual(end - start, target, places=9)
            self.assertEqual(_earliest_available_window(segment_start, segment_end, target, reserved), result)
        self.assertIsNone(_earliest_available_window(0.0, 20.0, 6.0, [(-5.0, 25.0)]), "a range containing the whole segment blocks it")
        self.assertIsNone(_earliest_available_window(0.0, 20.0, 6.0, [(0.0, 5.0), (6.0, 11.0), (12.0, 17.0)]), "fragmented free windows below target block the segment")

    def test_reservations_outside_segment_are_ignored_and_exact_fit_works(self):
        self.assertEqual(_earliest_available_window(8.0, 28.0, 6.0, [(0.0, 3.0)]), (8.0, 14.0))
        self.assertEqual(_earliest_available_window(0.0, 20.0, 6.0, [(30.0, 40.0)]), (0.0, 6.0))
        self.assertEqual(_earliest_available_window(0.0, 18.0, 6.0, [(0.0, 6.0), (6.0, 12.0)]), (12.0, 18.0))


class MultiShotCandidateDedupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = build_database(Path(self.temp.name) / "synthetic.sqlite")
        self.base_inventory = build_material_inventory(self.database)

    def tearDown(self):
        self.temp.cleanup()

    def test_four_modes_three_slots_pack_one_20s_segment_exactly(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0)])])
        for mode in MODES:
            blueprint = _multislot_blueprint(inventory, mode, [6.0, 6.0, 6.0], requirement=REQUIREMENT)
            first = build_candidate_set(blueprint, inventory, top_k=3)
            second = build_candidate_set(blueprint, inventory, top_k=3)
            self.assertEqual(first, second, mode)
            validate_candidate_set(first, blueprint, inventory)
            expected = ((0.0, 6.0), (6.0, 12.0), (12.0, 18.0))
            for slot_index, (start, end) in enumerate(expected):
                primary = _primary(first, slot_index)
                self.assertIsNotNone(primary, f"{mode} slot {slot_index + 1} must keep a candidate")
                self.assertEqual((primary["source_start_seconds"], primary["source_end_seconds"]), (start, end), f"{mode} slot {slot_index + 1}")
                self.assertEqual((primary["segment_start_seconds"], primary["segment_end_seconds"]), (0.0, 20.0), f"{mode} segment bounds must stay original")
            for first_index, second_index in ((0, 1), (0, 2), (1, 2)):
                self.assertFalse(_overlap(_primary(first, first_index), _primary(first, second_index)), mode)

    def test_third_slot_goes_empty_or_other_segment_when_space_runs_out(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 10.0), (10.0, 16.0)])])
        blueprint = _multislot_blueprint(inventory, "create", [6.0, 6.0, 6.0], requirement=REQUIREMENT)
        artifact = build_candidate_set(blueprint, inventory, top_k=3)
        validate_candidate_set(artifact, blueprint, inventory)
        first = _primary(artifact, 0)
        second = _primary(artifact, 1)
        self.assertEqual((first["segment_index"], first["source_start_seconds"], first["source_end_seconds"]), (0, 0.0, 6.0))
        self.assertEqual((second["segment_index"], second["source_start_seconds"], second["source_end_seconds"]), (1, 10.0, 16.0))
        self.assertEqual(artifact["slots"][2]["candidates"], [], "no contiguous 6s window remains for the third slot")
        self.assertFalse(artifact["slots"][2]["review_required"])

    def test_different_clips_can_reuse_the_same_time_range(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0)]), ("clip-b", "b.mp4", [(0.0, 20.0)])])
        blueprint = _multislot_blueprint(inventory, "create", [6.0, 6.0], requirement=REQUIREMENT)
        artifact = build_candidate_set(blueprint, inventory, top_k=3)
        validate_candidate_set(artifact, blueprint, inventory)
        first = _primary(artifact, 0)
        second = _primary(artifact, 1)
        self.assertEqual((first["clip_id"], first["source_start_seconds"], first["source_end_seconds"]), ("clip-a", 0.0, 6.0))
        self.assertEqual((second["clip_id"], second["source_start_seconds"], second["source_end_seconds"]), ("clip-a", 6.0, 12.0))
        same_range = next(candidate for candidate in artifact["slots"][1]["candidates"] if candidate["clip_id"] == "clip-b")
        self.assertEqual((same_range["source_start_seconds"], same_range["source_end_seconds"]), (0.0, 6.0), "clip-b may reuse the exact range reserved on clip-a")
        self.assertFalse(_overlap(first, same_range), "different clips never share a reservation key")
        self.assertTrue(all(not _overlap(first, candidate) for candidate in artifact["slots"][1]["candidates"]))

    def test_single_slot_behavior_is_compatible_for_all_modes(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0)])])
        for mode in MODES:
            blueprint = _multislot_blueprint(inventory, mode, [6.0], requirement=REQUIREMENT)
            artifact = build_candidate_set(blueprint, inventory, top_k=1)
            validate_candidate_set(artifact, blueprint, inventory)
            primary = _primary(artifact, 0)
            self.assertEqual((primary["source_start_seconds"], primary["source_end_seconds"]), (0.0, 6.0), mode)
            self.assertEqual(primary["segment_start_seconds"], 0.0, mode)
            self.assertEqual(primary["segment_end_seconds"], 20.0, mode)

    def test_top_k_later_slot_candidates_all_avoid_prior_primary(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0), (2.0, 20.0), (4.0, 20.0)])])
        blueprint = _multislot_blueprint(inventory, "create", [6.0, 6.0], requirement=REQUIREMENT)
        artifact = build_candidate_set(blueprint, inventory, top_k=3)
        validate_candidate_set(artifact, blueprint, inventory)
        primary = _primary(artifact, 0)
        self.assertEqual((primary["source_start_seconds"], primary["source_end_seconds"]), (0.0, 6.0))
        self.assertEqual(len(artifact["slots"][0]["candidates"]), 3)
        self.assertEqual(len(artifact["slots"][1]["candidates"]), 3)
        for candidate in artifact["slots"][1]["candidates"]:
            self.assertFalse(_overlap(primary, candidate), "every later candidate must avoid the prior primary")
            self.assertLessEqual(candidate["source_end_seconds"], 20.0)
            self.assertEqual(candidate["segment_end_seconds"], 20.0)

    def test_candidate_provenance_receipt_stays_bound_to_original_segment(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0)])])
        blueprint = _multislot_blueprint(inventory, "create", [6.0, 6.0], requirement=REQUIREMENT)
        artifact = build_candidate_set(blueprint, inventory, top_k=1)
        second = _primary(artifact, 1)
        self.assertEqual((second["source_start_seconds"], second["source_end_seconds"]), (6.0, 12.0))
        self.assertEqual((second["segment_start_seconds"], second["segment_end_seconds"]), (0.0, 20.0))
        segment_receipt = inventory["clips"][0]["segments"][0]["segment_provenance_receipt_sha256"]
        self.assertEqual(second["segment_provenance_receipt_sha256"], segment_receipt)
        validate_candidate_set(artifact, blueprint, inventory)

    def test_tamper_and_validate_rebuild_rejects(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0)])])
        blueprint = _multislot_blueprint(inventory, "create", [6.0, 6.0, 6.0], requirement=REQUIREMENT)
        artifact = build_candidate_set(blueprint, inventory, top_k=1)
        validate_candidate_set(artifact, blueprint, inventory)
        attacks = []
        source_shift = copy.deepcopy(artifact)
        source_shift["slots"][1]["candidates"][0]["source_start_seconds"] = 13.0
        source_shift["slots"][1]["candidates"][0]["source_end_seconds"] = 19.0
        attacks.append(source_shift)
        empty_slot = copy.deepcopy(artifact)
        empty_slot["slots"][2]["candidates"] = []
        attacks.append(empty_slot)
        segment_shift = copy.deepcopy(artifact)
        segment_shift["slots"][2]["candidates"][0]["segment_start_seconds"] = 1.0
        attacks.append(segment_shift)
        for attack in attacks:
            attack["candidate_set_sha256"] = canonical_sha256({key: value for key, value in attack.items() if key != "candidate_set_sha256"})
            with self.assertRaises(Exception): validate_candidate_set(attack, blueprint, inventory)

    def test_create_idea_planner_multislot_integration(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 20.0)])])
        brief = build_brief("outdoor 黄昏街头光影漫步", "story_montage", 18.0, slot_duration_seconds=6.0)
        self.assertEqual([float(slot["target_duration_seconds"]) for slot in brief["slots"]], [6.0, 6.0, 6.0])
        blueprint, _ = compile_create(brief, inventory)
        self.assertEqual(blueprint["mode"], "create")
        artifact = build_candidate_set(blueprint, inventory, top_k=3)
        validate_candidate_set(artifact, blueprint, inventory)
        for slot_index, (start, end) in enumerate(((0.0, 6.0), (6.0, 12.0), (12.0, 18.0))):
            primary = _primary(artifact, slot_index)
            self.assertEqual((primary["source_start_seconds"], primary["source_end_seconds"]), (start, end), f"idea-planner slot {slot_index + 1}")

    def test_remake_reference_brief_planner_integration(self):
        mechanical, review = _reference_fixture(Path(self.temp.name), prefix="remake-ref")
        brief = build_reference_brief(mechanical, review, "talking_head", mode="remake", target_duration_seconds=18.0)
        blueprint, _ = compile_reference_strict(mechanical, review, self.base_inventory, blueprint_id=brief["blueprint_id"], profile=brief["production_profile"], structure=brief["structure"], slots=brief["slots"])
        self.assertEqual(blueprint["mode"], "remake")
        artifact = build_candidate_set(blueprint, self.base_inventory, top_k=2)
        validate_candidate_set(artifact, blueprint, self.base_inventory)
        self.assertTrue(artifact["slots"][0]["candidates"])
        primaries = [_primary(artifact, index) for index in range(len(blueprint["slots"]))]
        for index, primary in enumerate(primaries):
            if primary is None:
                continue
            self.assertLessEqual(primary["source_end_seconds"], primary["segment_end_seconds"])
            for other in primaries[:index]:
                if other is not None:
                    self.assertFalse(_overlap(primary, other), f"remake slot {index + 1} overlaps an earlier primary")
        self.assertIsNone(primaries[2], "18s of coverage cannot fill three 6s windows from the synthetic segments")

    def test_hybrid_reference_brief_planner_integration(self):
        mechanical, review = _reference_fixture(Path(self.temp.name), prefix="hybrid-ref")
        brief = build_reference_brief(mechanical, review, "talking_head", mode="hybrid", user_idea="person 黄昏漫步", target_duration_seconds=18.0)
        blueprint, _ = compile_hybrid(brief, mechanical, review, self.base_inventory)
        self.assertEqual(blueprint["mode"], "hybrid")
        artifact = build_candidate_set(blueprint, self.base_inventory, top_k=2)
        validate_candidate_set(artifact, blueprint, self.base_inventory)
        primaries = [_primary(artifact, index) for index in range(len(blueprint["slots"]))]
        self.assertTrue(primaries[0] is not None and primaries[1] is not None)
        self.assertFalse(_overlap(primaries[0], primaries[1]))

    def test_discover_compiler_multislot_integration(self):
        inventory = _custom_inventory(self.base_inventory, [("clip-a", "a.mp4", [(0.0, 10.0)]), ("clip-b", "b.mp4", [(0.0, 10.0)])])
        direction = discover_directions(inventory)[0]
        structure_and_slots = discover_shot_structure(direction, inventory, 12.0)
        blueprint, _ = compile_discovered_direction(direction, inventory, slots=structure_and_slots["slots"], structure=structure_and_slots["structure"])
        self.assertEqual(blueprint["mode"], "discover")
        self.assertEqual(len(blueprint["slots"]), 2)
        artifact = build_candidate_set(blueprint, inventory, top_k=2)
        validate_candidate_set(artifact, blueprint, inventory)
        first = _primary(artifact, 0)
        second = _primary(artifact, 1)
        self.assertEqual((first["clip_id"], first["source_start_seconds"], first["source_end_seconds"]), ("clip-a", 0.0, 6.0))
        self.assertEqual((second["clip_id"], second["source_start_seconds"], second["source_end_seconds"]), ("clip-b", 0.0, 6.0))
        self.assertFalse(_overlap(first, second))


if __name__ == "__main__":
    unittest.main()
