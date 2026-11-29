"""Tests for the deterministic multi-shot idea planner (scripts/idea_planner.py)."""
import copy
import json
import math
import tempfile
import unittest
from pathlib import Path

from scripts.blueprint_match import build_candidate_set, validate_candidate_set, validate_coverage_report
from scripts.contract_schema import validate_schema
from scripts.editing_blueprint import PROFILES, canonical_sha256, route
from scripts.idea_planner import (
    BLUEPRINT_ID_PREFIX,
    CAPABILITY_POLICY,
    DEFAULT_MAX_SLOTS,
    MAX_IDEA_CHARS,
    MAX_MAX_SLOTS,
    MAX_TOTAL_DURATION_SECONDS,
    MIN_SLOT_SECONDS,
    PROFILE_STRATEGY,
    IdeaPlannerError,
    build_brief,
    plan_idea,
    validate_planned_brief,
)
from scripts.intent_compilers import compile_create
from scripts.material_inventory import build_material_inventory
from tests.fixtures.build_synthetic_v9 import build_database

ROOT = Path(__file__).resolve().parents[1]
IDEA_SCHEMA = json.loads((ROOT / "contracts/normalized_idea_brief.schema.json").read_text(encoding="utf-8"))


def _inventory():
    temp = tempfile.TemporaryDirectory()
    database = build_database(Path(temp.name) / "synthetic.sqlite")
    return temp, build_material_inventory(database)


class IdeaPlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp, cls.inventory = _inventory()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def _assert_exact_sum_invariants(self, brief):
        slot_total = sum(slot["target_duration_seconds"] for slot in brief["slots"])
        beat_total = sum(beat["duration_seconds"] for beat in brief["structure"]["beats"])
        self.assertEqual(beat_total, slot_total)
        self.assertEqual(slot_total, brief["deliverables"][0]["duration_seconds"])
        return slot_total

    # --- schema + compile_create end-to-end ---------------------------------

    def test_brief_is_schema_valid_and_compile_create_accepts_it(self):
        for profile in sorted(PROFILES):
            brief = build_brief("城市漫步的黄昏，记录街头光影 person", profile, 17.3)
            validate_planned_brief(brief)
            validate_schema(brief, IDEA_SCHEMA)
            self.assertEqual(brief["brief_version"], "mac-intent-brief-1")
            blueprint, coverage = compile_create(brief, self.inventory)
            self.assertEqual(blueprint["mode"], "create")
            self.assertEqual(blueprint["production_profile"], profile)
            self.assertEqual(blueprint["delivery_promise"], route("create", profile)["default_delivery_promise"])
            self.assertEqual(coverage["blueprint_sha256"], canonical_sha256(blueprint))
            validate_coverage_report(coverage, blueprint, self.inventory)
            self.assertEqual(blueprint["provenance"]["index_binding"]["material_inventory_sha256"], self.inventory["material_inventory_sha256"])

    def test_candidate_set_forward_semantics_with_minimal_inventory(self):
        brief = build_brief("person 产品介绍", "talking_head", 20.0)
        blueprint, _ = compile_create(brief, self.inventory)
        first = build_candidate_set(blueprint, self.inventory, top_k=3)
        second = build_candidate_set(blueprint, self.inventory, top_k=3)
        self.assertEqual(first, second)
        validate_candidate_set(first, blueprint, self.inventory)
        loadable = [slot for slot in first["slots"] if slot["candidates"]]
        self.assertEqual([slot["slot_id"] for slot in loadable], ["s1", "s2", "s3"])
        primaries = [slot["candidates"][0] for slot in loadable]
        for index, primary in enumerate(primaries):
            for other in primaries[index + 1:]:
                self.assertFalse(
                    primary["clip_id"] == other["clip_id"] and primary["source_start_seconds"] < other["source_end_seconds"] and other["source_start_seconds"] < primary["source_end_seconds"],
                    "loadable slot primaries must not overlap the same clip source range",
                )
        for slot in first["slots"][len(loadable):]:
            self.assertEqual(slot["candidates"], [], f"distinct coverage shortage must leave {slot['slot_id']} without candidates")
            self.assertFalse(slot["review_required"], f"empty {slot['slot_id']} must not require review")
        for slot in loadable:
            self.assertTrue(slot["candidates"], f"idea recall should retrieve exploratory candidates for {slot['slot_id']}")
            self.assertTrue(all(not row["automatic_eligible"] and row["candidate_tier"] == "exploratory_only" for row in slot["candidates"]))
        no_match = build_brief("城市漫步的黄昏", "story_montage", 20.0)
        empty_blueprint, _ = compile_create(no_match, self.inventory)
        candidate_set = build_candidate_set(empty_blueprint, self.inventory, top_k=3)
        validate_candidate_set(candidate_set, empty_blueprint, self.inventory)
        loadable = [slot for slot in candidate_set["slots"] if slot["candidates"]]
        self.assertEqual([slot["slot_id"] for slot in loadable], ["s1", "s2", "s3", "s4"])
        primaries = [slot["candidates"][0] for slot in loadable]
        for index, primary in enumerate(primaries):
            for other in primaries[index + 1:]:
                self.assertFalse(
                    primary["clip_id"] == other["clip_id"] and primary["source_start_seconds"] < other["source_end_seconds"] and other["source_start_seconds"] < primary["source_end_seconds"],
                    "loadable slot primaries must not overlap the same clip source range",
                )
        for slot in candidate_set["slots"][len(loadable):]:
            self.assertEqual(slot["candidates"], [], f"distinct coverage shortage must leave {slot['slot_id']} without candidates")
            self.assertFalse(slot["review_required"], f"empty {slot['slot_id']} must not require review")
        for slot in loadable:
            self.assertTrue(slot["candidates"])
            for row in slot["candidates"]:
                self.assertEqual(row["score"], 0)
                self.assertEqual(row["candidate_only_matches"], [])
                self.assertEqual(row["stable_match_basis"], [])
                self.assertEqual(row["disputed_warnings"], [])

    # --- fail-closed inputs --------------------------------------------------

    def test_blank_idea_rejected(self):
        for bad in ("", "   ", "\t\r\n", None, 123, ["idea"]):
            with self.assertRaises(IdeaPlannerError, msg=repr(bad)):
                build_brief(bad, "story_montage", 10.0)

    def test_non_finite_zero_and_negative_durations_rejected(self):
        for bad in (math.nan, math.inf, -math.inf, 0, 0.0, -1, True, False, "30", None):
            with self.assertRaises(IdeaPlannerError, msg=repr(bad)):
                build_brief("idea", "story_montage", bad)

    def test_oversized_inputs_rejected(self):
        with self.assertRaises(IdeaPlannerError): build_brief("x" * (MAX_IDEA_CHARS + 1), "story_montage", 10.0)
        with self.assertRaises(IdeaPlannerError): build_brief("idea", "story_montage", MAX_TOTAL_DURATION_SECONDS + 0.01)
        with self.assertRaises(IdeaPlannerError): build_brief("idea", "not_a_profile", 10.0)
        for bad in (0, 1, 25, 2.0, "12", True):
            with self.assertRaises(IdeaPlannerError, msg=repr(bad)):
                build_brief("idea", "story_montage", 10.0, max_slots=bad)
        with self.assertRaises(IdeaPlannerError): build_brief("idea", "story_montage", 10.0, slot_duration_seconds=11.0)
        with self.assertRaises(IdeaPlannerError): build_brief("idea", "story_montage", 10.0, slot_duration_seconds=6.01)
        with self.assertRaises(IdeaPlannerError): build_brief("idea", "talking_head", 10.0, slot_duration_seconds=8.5)
        with self.assertRaises(IdeaPlannerError): build_brief("idea", "story_montage", 10.0, blueprint_id="   ")

    def test_control_characters_rejected_and_whitespace_normalized(self):
        for bad in ("a\x00b", "a\x1bb", "a\x7fb", "\ud800"):
            with self.assertRaises(IdeaPlannerError, msg=repr(bad)):
                build_brief(bad, "story_montage", 10.0)
        brief = build_brief("line1\nline2\tline3", "story_montage", 10.0)
        self.assertEqual(brief["slots"][0]["visual_query"], "line1 line2 line3")
        self.assertEqual(brief["slots"][0]["semantic_requirements"][0]["accepted_values"], ["line1 line2 line3"])

    def test_unicode_idea_round_trip(self):
        idea = "城市漫步的黄昏，记录街头光影。"
        brief = build_brief(idea, "story_montage", 10.0)
        self.assertEqual(brief["slots"][0]["visual_query"], idea)
        blueprint, coverage = compile_create(brief, self.inventory)
        self.assertEqual(coverage["blueprint_sha256"], canonical_sha256(blueprint))
        self.assertEqual(build_brief(idea, "story_montage", 10.0), brief)

    def test_long_idea_at_limit_accepted(self):
        idea = "长" * MAX_IDEA_CHARS
        brief = build_brief(idea, "story_montage", 10.0)
        self.assertEqual(brief["slots"][0]["visual_query"], idea)
        with self.assertRaises(IdeaPlannerError):
            build_brief(idea + "长", "story_montage", 10.0)

    # --- duration distribution ----------------------------------------------

    def test_very_short_durations_collapse_to_single_slot(self):
        for total in (0.01, 0.3, 0.5, 0.99):
            brief = build_brief("idea", "story_montage", total)
            self.assertEqual(len(brief["slots"]), 1, msg=total)
            self.assertEqual(len(brief["structure"]["beats"]), 1)
            self.assertEqual(brief["slots"][0]["target_duration_seconds"], brief["structure"]["beats"][0]["duration_seconds"])
            self._assert_exact_sum_invariants(brief)
        for total in (1.0, 1.01, 2.0):
            brief = build_brief("idea", "story_montage", total)
            self.assertGreaterEqual(len(brief["slots"]), 2, msg=total)

    def test_float_remainder_sums_are_exact(self):
        totals = [0.1 + 0.2, 1.01, 7.77, 10.1, 17.3, 59.99, 72.0]
        for total in totals:
            brief = build_brief("idea", "story_montage", total)
            slot_total = self._assert_exact_sum_invariants(brief)
            self.assertEqual(round(slot_total * 100), round(total * 100), msg=total)
            self.assertLessEqual(abs(slot_total - total), 0.005 + 1e-9, msg=total)
            durations = [slot["target_duration_seconds"] for slot in brief["slots"]]
            if len(durations) > 1:
                self.assertLessEqual(max(durations) - min(durations), 0.01 + 1e-9, msg=total)
            for duration in durations:
                self.assertLessEqual(abs(duration * 100 - round(duration * 100)), 1e-9, msg=(total, duration))

    def test_per_shot_override_and_editorial_floor(self):
        brief = build_brief("idea", "story_montage", 20.0, slot_duration_seconds=2.5)
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5])
        self._assert_exact_sum_invariants(brief)
        brief = build_brief("idea", "story_montage", 1.01, slot_duration_seconds=0.05)
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [0.5, 0.51])
        self._assert_exact_sum_invariants(brief)

    def test_max_slots_caps_and_respects_request(self):
        brief = build_brief("idea", "story_montage", 10.0, max_slots=2)
        self.assertEqual(len(brief["slots"]), 2)
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [5.0, 5.0])
        self._assert_exact_sum_invariants(brief)
        brief = build_brief("idea", "story_montage", 30.0, max_slots=MAX_MAX_SLOTS)
        self.assertLessEqual(len(brief["slots"]), MAX_MAX_SLOTS)
        self.assertGreaterEqual(len(brief["slots"]), 2)
        with self.assertRaises(IdeaPlannerError) as context:
            build_brief("idea", "story_montage", 30.0, max_slots=2)
        self.assertIn("minimum slot count required is 5", str(context.exception))

    def test_story_montage_ceiling_is_absolute_and_beyond_budget_fails_closed(self):
        budget = DEFAULT_MAX_SLOTS * PROFILE_STRATEGY["story_montage"]["max_shot_seconds"]
        for total in (1.0, 12.0, 30.0, 71.99, budget):
            brief = build_brief("idea", "story_montage", total)
            self.assertLessEqual(max(slot["target_duration_seconds"] for slot in brief["slots"]), 6.0 + 1e-9, msg=total)
            self._assert_exact_sum_invariants(brief)
        with self.assertRaises(IdeaPlannerError) as context:
            build_brief("idea", "story_montage", budget + 1.0)
        self.assertIn("minimum slot count required is 13", str(context.exception))
        with self.assertRaises(IdeaPlannerError) as context:
            build_brief("idea", "story_montage", MAX_TOTAL_DURATION_SECONDS)
        self.assertIn("minimum slot count required is 600", str(context.exception))

    # --- determinism and ids ------------------------------------------------

    def test_determinism_and_blueprint_id_uniqueness(self):
        first = build_brief("同一句话 测试", "story_montage", 17.3)
        second = build_brief("同一句话 测试", "story_montage", 17.3)
        self.assertEqual(first, second)
        self.assertTrue(first["blueprint_id"].startswith(BLUEPRINT_ID_PREFIX))
        self.assertNotEqual(build_brief("同一句话 测试", "story_montage", 17.4)["blueprint_id"], first["blueprint_id"])
        self.assertNotEqual(build_brief("另一句话", "story_montage", 17.3)["blueprint_id"], first["blueprint_id"])
        self.assertNotEqual(build_brief("同一句话 测试", "talking_head", 17.3)["blueprint_id"], first["blueprint_id"])
        self.assertEqual(build_brief("同一句话 测试", "story_montage", 17.3, blueprint_id="custom-1")["blueprint_id"], "custom-1")
        blueprint_a, coverage_a = compile_create(first, self.inventory)
        blueprint_b, coverage_b = compile_create(second, self.inventory)
        self.assertEqual(blueprint_a, blueprint_b)
        self.assertEqual(coverage_a, coverage_b)

    # --- per-profile structure strategy -------------------------------------

    def test_all_profiles_structure_strategy_is_explicit_and_bounded(self):
        self.assertEqual(set(PROFILE_STRATEGY), set(PROFILES))
        for profile, strategy in PROFILE_STRATEGY.items():
            brief = build_brief("person 测试 outdoor", profile, 30.0)
            validate_planned_brief(brief)
            self.assertEqual(brief["deliverables"][0]["kind"], strategy["deliverable_kind"])
            self.assertEqual(brief["structure"]["ending"]["kind"], strategy["ending_kind"])
            roles = [beat["role"] for beat in brief["structure"]["beats"]]
            self.assertEqual(roles[0], strategy["roles"][0])
            self.assertEqual(roles[-1], strategy["roles"][-1])
            self.assertEqual(set(roles[1:-1]), {strategy["roles"][1]})
            self.assertEqual(brief["slots"][0]["semantic_requirements"][0]["field"], strategy["recall_field"])
            roles_by_beat = {beat["id"]: beat["role"] for beat in brief["structure"]["beats"]}
            for slot in brief["slots"]:
                self.assertTrue(slot["editorial_role"].startswith(roles_by_beat[slot["beat_id"]]), slot["editorial_role"])
            # within the default budget every shot respects the profile ceiling
            self.assertLessEqual(30.0, DEFAULT_MAX_SLOTS * strategy["max_shot_seconds"])
            self.assertLessEqual(max(slot["target_duration_seconds"] for slot in brief["slots"]), strategy["max_shot_seconds"] + 1e-9)
            blueprint, _ = compile_create(brief, self.inventory)
            self.assertEqual(blueprint["production_profile"], profile)

    def test_talking_head_and_clip_factory_strategies(self):
        talking = build_brief("person 产品介绍", "talking_head", 60.0)
        self.assertEqual(talking["deliverables"][0]["kind"], "talking_head_cut")
        self.assertEqual([beat["role"] for beat in talking["structure"]["beats"]][0], "opening")
        self.assertEqual([beat["role"] for beat in talking["structure"]["beats"]][-1], "closing")
        self.assertLessEqual(max(slot["target_duration_seconds"] for slot in talking["slots"]), 8.0)
        self._assert_exact_sum_invariants(talking)
        factory = build_brief("person 批量剪辑", "clip_factory", 60.0)
        self.assertEqual(factory["deliverables"][0]["kind"], "batch_clip")
        self.assertEqual([beat["role"] for beat in factory["structure"]["beats"]][0], "lead")
        self.assertEqual([beat["role"] for beat in factory["structure"]["beats"]][-1], "tail")
        self.assertLessEqual(max(slot["target_duration_seconds"] for slot in factory["slots"]), 6.0)
        self._assert_exact_sum_invariants(factory)

    # --- capability policy and search discipline ----------------------------

    def test_capability_policy_is_local_only_and_never_external(self):
        for profile in sorted(PROFILES):
            brief = build_brief("idea", profile, 10.0)
            self.assertEqual(brief["capability_policy"], CAPABILITY_POLICY)
            self.assertEqual(brief["capability_policy"]["policy_mode"], "local_only")
            self.assertIs(brief["capability_policy"]["external_generation"]["enabled"], False)
            self.assertFalse(any(capability.startswith("external_") for capability in brief["capability_policy"]["allowed_capabilities"]))
            blueprint, _ = compile_create(brief, self.inventory)
            self.assertEqual(blueprint["capability_policy"], CAPABILITY_POLICY)

    def test_capability_policy_is_deep_copied_per_brief(self):
        brief = build_brief("idea", "story_montage", 10.0)
        brief["capability_policy"]["external_generation"]["enabled"] = True
        brief["capability_policy"]["allowed_capabilities"].append("external_tts")
        brief["capability_policy"]["approved_records"].append({"id": "r", "provider": "p", "approved": True, "cost_limit": {"currency": "usd", "amount": 1}, "media_export_boundary": "none"})
        self.assertEqual(CAPABILITY_POLICY["policy_mode"], "local_only")
        self.assertIs(CAPABILITY_POLICY["external_generation"]["enabled"], False)
        self.assertEqual(CAPABILITY_POLICY["allowed_capabilities"], [])
        self.assertEqual(CAPABILITY_POLICY["approved_records"], [])
        self.assertNotEqual(brief["capability_policy"], CAPABILITY_POLICY)
        next_brief = build_brief("idea", "story_montage", 10.0)
        self.assertEqual(next_brief["capability_policy"], CAPABILITY_POLICY)
        validate_planned_brief(next_brief)

    def test_override_may_not_exceed_profile_ceiling(self):
        for total in (12.0, 12.01, 72.0):
            brief = build_brief("idea", "story_montage", total, slot_duration_seconds=6.0)
            self.assertLessEqual(max(slot["target_duration_seconds"] for slot in brief["slots"]), 6.0 + 1e-9, msg=total)
            self._assert_exact_sum_invariants(brief)
        with self.assertRaises(IdeaPlannerError) as context:
            build_brief("idea", "story_montage", 10.0, slot_duration_seconds=6.01)
        self.assertIn("max_shot_seconds", str(context.exception))

    def test_idea_never_becomes_a_stable_fact(self):
        for profile in sorted(PROFILES):
            brief = build_brief("黄昏 城市 街道 温暖", profile, 12.0)
            for slot in brief["slots"]:
                self.assertEqual(len(slot["semantic_requirements"]), 1)
                requirement = slot["semantic_requirements"][0]
                self.assertIs(requirement["required"], False)
                self.assertEqual(requirement["eligibility_layer"], "search_only")
                self.assertEqual(requirement["match"], "token")
                self.assertEqual(requirement["accepted_values"], [slot["visual_query"]])
                self.assertEqual(slot["visual_query"], "黄昏 城市 街道 温暖")

    # --- validator-facing ----------------------------------------------------

    def test_validator_rejects_mutated_briefs(self):
        brief = build_brief("person 测试", "story_montage", 10.0)
        mutations = {
            "required search_only": lambda value: value["slots"][0]["semantic_requirements"][0].__setitem__("required", True),
            "stable_only eligibility": lambda value: value["slots"][0]["semantic_requirements"][0].__setitem__("eligibility_layer", "stable_only"),
            "exact match": lambda value: value["slots"][0]["semantic_requirements"][0].__setitem__("match", "exact"),
            "changed recall field": lambda value: value["slots"][0]["semantic_requirements"][0].__setitem__("field", "subject.category"),
            "slot duration drift": lambda value: value["slots"][0].__setitem__("target_duration_seconds", value["slots"][0]["target_duration_seconds"] + 0.01),
            "beat duration drift": lambda value: value["structure"]["beats"][0].__setitem__("duration_seconds", value["structure"]["beats"][0]["duration_seconds"] + 0.01),
            "deliverable duration drift": lambda value: value["deliverables"][0].__setitem__("duration_seconds", value["deliverables"][0]["duration_seconds"] + 0.01),
            "duplicate slot id": lambda value: value["slots"][1].__setitem__("id", value["slots"][0]["id"]),
            "duplicate beat id": lambda value: value["structure"]["beats"][1].__setitem__("id", value["structure"]["beats"][0]["id"]),
            "wrong order": lambda value: value["structure"]["beats"][1].__setitem__("order", 0),
            "unknown beat id": lambda value: value["slots"][0].__setitem__("beat_id", "b99"),
            "blank visual query": lambda value: value["slots"][0].__setitem__("visual_query", "  "),
            "slot not required": lambda value: value["slots"][0].__setitem__("required", False),
            "wrong role": lambda value: value["structure"]["beats"][0].__setitem__("role", "intro"),
            "wrong ending": lambda value: value["structure"]["ending"].__setitem__("kind", "fade"),
            "wrong deliverable kind": lambda value: value["deliverables"][0].__setitem__("kind", "other"),
            "external generation enabled": lambda value: value["capability_policy"]["external_generation"].__setitem__("enabled", True),
            "extra field": lambda value: value.__setitem__("unexpected", True),
            "wrong compiler": lambda value: value.__setitem__("compiler", "other"),
        }
        for name, mutate in mutations.items():
            mutated = copy.deepcopy(brief)
            mutate(mutated)
            with self.assertRaises(IdeaPlannerError, msg=name):
                validate_planned_brief(mutated)
        over_ceiling = copy.deepcopy(brief)
        original = over_ceiling["slots"][0]["target_duration_seconds"]
        over_ceiling["slots"][0]["target_duration_seconds"] = 7.0
        over_ceiling["structure"]["beats"][0]["duration_seconds"] = 7.0
        over_ceiling["deliverables"][0]["duration_seconds"] += 7.0 - original
        with self.assertRaises(IdeaPlannerError):
            validate_planned_brief(over_ceiling)
        with self.assertRaises(IdeaPlannerError):
            validate_planned_brief(brief, idea="different idea")
        with self.assertRaises(IdeaPlannerError):
            validate_planned_brief(brief, production_profile="talking_head")
        with self.assertRaises(IdeaPlannerError):
            validate_planned_brief(brief, total_duration_seconds=99.0)
        with self.assertRaises(IdeaPlannerError):
            validate_planned_brief(brief, max_slots=2)

    def test_validator_accepts_all_produced_briefs_with_context(self):
        for profile in sorted(PROFILES):
            for total in (0.3, 1.0, 10.1, 17.3, 72.0):
                brief = build_brief("测试 outdoor person", profile, total)
                self.assertIs(validate_planned_brief(brief, idea="测试 outdoor person", production_profile=profile, total_duration_seconds=total, max_slots=DEFAULT_MAX_SLOTS), brief)

    def test_plan_idea_alias_matches_builder(self):
        self.assertEqual(plan_idea("idea", "story_montage", 10.0), build_brief("idea", "story_montage", 10.0))


if __name__ == "__main__":
    unittest.main()
