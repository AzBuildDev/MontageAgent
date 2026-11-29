"""Contract tests for the strict reference brief planner.

Covers: strict evidence gating, one-shot-per-slot ordering, proportional
centisecond scaling with exact sums, fail-closed boundaries (slot cap, too
short target, tampered reviews), search-only discipline for remake/hybrid,
capability-policy deep copies, determinism, input immutability, and
end-to-end compile_remake/compile_hybrid integration.
"""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.blueprint_match import validate_coverage_report
from scripts.contract_schema import validate_schema
from scripts.editing_blueprint import PROFILES, ROUTES, canonical_sha256, route, validate_blueprint
from scripts.hybrid_compiler import compile_hybrid
from scripts.idea_planner import PROFILE_STRATEGY
from scripts.intent_compilers import compile_reference_strict
from scripts.material_inventory import build_material_inventory
from scripts.phase17_contracts import (
    build_reference_frame_review,
    build_reference_mechanical_analysis,
    build_reference_quality_artifact,
)
from scripts.reference_brief_planner import (
    AUDIO_STATUS,
    BLUEPRINT_ID_PREFIX,
    CAPABILITY_POLICY,
    DEFAULT_MAX_SLOTS,
    MAX_MAX_SLOTS,
    MODES,
    PRODUCTION_OPEN_PROFILES,
    REQUIREMENT_ID_IDEA,
    REQUIREMENT_ID_REFERENCE,
    ReferenceBriefPlannerError,
    build_reference_brief,
    validate_reference_brief,
)
from tests.fixtures.build_synthetic_v9 import build_database

ROOT = Path(__file__).resolve().parents[1]
IDEA_SCHEMA = json.loads((ROOT / "contracts/normalized_idea_brief.schema.json").read_text(encoding="utf-8"))

DEFAULT_SHOT_SPECS = [
    {"id": "shot-a", "in_seconds": 0.0, "out_seconds": 1.0},
    {"id": "shot-b", "in_seconds": 1.0, "out_seconds": 2.5},
    {"id": "shot-c", "in_seconds": 2.5, "out_seconds": 4.0},
]

DEFAULT_INTERPRETATIONS = [
    {
        "frame_indices": [1],
        "frame_reads": [{"index": 1, "read": True, "observation": "a cyclist rides across a wide plaza"}],
        "subject": "cyclist", "action": "rides across", "timing": "opening middle",
        "composition": "wide centered", "movement": "steady lateral", "lighting": "bright daylight",
        "quality_control": "sharp stable", "editorial_use": "establishing beat",
    },
    {
        "frame_indices": [1],
        "frame_reads": [{"index": 1, "read": True, "observation": "a bus turns past the lens"}],
        "subject": "bus", "action": "turns away", "timing": "middle beat",
        "composition": "tight follow", "movement": "pan right", "lighting": "golden hour",
        "quality_control": "slight motion blur", "editorial_use": "development beat",
    },
    {
        "frame_indices": [1],
        "frame_reads": [{"index": 1, "read": True, "observation": "street lamps glow above an empty road"}],
        "subject": "street lamps", "action": "glow above road", "timing": "closing beat",
        "composition": "low angle", "movement": "static", "lighting": "night streetlight",
        "quality_control": "clean frame", "editorial_use": "payoff beat",
    },
]

IDEA = "黄昏街头光影漫步 person"


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _generic_interpretations(shots):
    """Distinct, non-template interpretations for arbitrary shot counts."""
    interpretations = []
    for shot in shots:
        shot_id = shot["id"]
        interpretations.append(
            {
                "frame_indices": [1],
                "frame_reads": [{"index": 1, "read": True, "observation": f"observed subject {shot_id}"}],
                "subject": f"subject {shot_id}", "action": f"action {shot_id}", "timing": f"timing {shot_id}",
                "composition": f"composition {shot_id}", "movement": f"movement {shot_id}",
                "lighting": f"lighting {shot_id}", "quality_control": f"quality {shot_id}",
                "editorial_use": f"use {shot_id}",
            }
        )
    return interpretations


def _strict_fixture(root: Path, prefix: str = "ref", shot_specs=None, interpretations=None):
    shot_specs = shot_specs if shot_specs is not None else DEFAULT_SHOT_SPECS
    if interpretations is None:
        interpretations = DEFAULT_INTERPRETATIONS if len(shot_specs) == len(DEFAULT_INTERPRETATIONS) else _generic_interpretations(shot_specs)
    source = root / f"{prefix}.mov"
    source.write_bytes(f"{prefix}-source".encode())
    shots = []
    for shot_index, spec in enumerate(shot_specs, 1):
        frame_path = root / f"{prefix}-{shot_index}.jpg"
        frame_path.write_bytes(f"{prefix}-frame-{shot_index}".encode())
        midpoint = (spec["in_seconds"] + spec["out_seconds"]) / 2.0
        shots.append({**spec, "frames": [{"time_seconds": midpoint, "absolute_path": str(frame_path)}]})
    mechanical = build_reference_mechanical_analysis(
        source, detected_shots=shots, ffprobe_receipt={"tool": "synthetic", "version": "fixture"}
    )
    if len(interpretations) != len(shots):
        raise AssertionError("interpretation count must match shot count")
    normalized = [dict(interp, shot_id=shot["id"]) for interp, shot in zip(interpretations, shots)]
    quality_path = root / f"{prefix}-quality.json"
    quality_path.write_text(
        json.dumps(
            {
                "status": "verified", "passed": True,
                "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
                "frame_count": sum(len(shot["frames"]) for shot in shots),
                "shot_count": len(shots),
                "reviewed_shots_sha256": canonical_sha256(normalized),
            }
        ),
        encoding="utf-8",
    )
    quality = build_reference_quality_artifact(mechanical, reviewed_shots=normalized, sidecar_path=str(quality_path))
    review = build_reference_frame_review(mechanical, interpretations=interpretations, quality_artifact=quality, reviewer="synthetic_agent")
    return mechanical, review


def _oversized_brief():
    """A structurally valid 25-slot remake brief that exceeds the hard slot cap."""
    count = 25
    roles = ["hook"] + ["development"] * (count - 2) + ["payoff"]
    beats = [{"id": f"b{index + 1}", "order": index, "role": roles[index], "duration_seconds": 0.01} for index in range(count)]
    slots = []
    for index in range(count):
        slots.append(
            {
                "id": f"s{index + 1}",
                "beat_id": f"b{index + 1}",
                "required": True,
                "target_duration_seconds": 0.01,
                "visual_query": f"reference shot gap-{index}: subject s{index}; action a{index}; composition c{index}; movement m{index}; lighting l{index}; quality_control q{index}",
                "semantic_requirements": [
                    {
                        "id": REQUIREMENT_ID_REFERENCE,
                        "field": PROFILE_STRATEGY["story_montage"]["recall_field"],
                        "accepted_values": [f"grammar {index}"],
                        "required": False,
                        "match": "token",
                        "eligibility_layer": "search_only",
                    }
                ],
                "editorial_role": f"hook beat; reference shot gap-{index}: timing t{index}; editorial_use u{index}; reference grammar only; no stable facts; audio_status audio_not_reviewed",
            }
        )
    return {
        "brief_version": "mac-intent-brief-1",
        "blueprint_id": "oversized",
        "production_profile": "story_montage",
        "delivery_promise": route("remake", "story_montage")["default_delivery_promise"],
        "deliverables": [{"id": "hero", "kind": PROFILE_STRATEGY["story_montage"]["deliverable_kind"], "duration_seconds": 0.25}],
        "structure": {"beats": beats, "ending": {"kind": PROFILE_STRATEGY["story_montage"]["ending_kind"]}},
        "slots": slots,
        "support_layers": [],
        "capability_policy": copy.deepcopy(CAPABILITY_POLICY),
        "compiler": "reference-brief-planner-v1",
    }


def _mechanical_dict(source: Path, shots: list[dict]) -> dict:
    artifact = {
        "schema_version": 1,
        "status": "mechanical_complete",
        "reference_file": {"absolute_path": str(source), "bytes_sha256": _sha256_bytes(source)},
        "ffprobe_receipt": {"tool": "synthetic", "version": "fixture"},
        "detected_shots": shots,
        "keyframe_count": sum(len(shot["frames"]) for shot in shots),
        "upstream": {"adapter": "local-ffprobe", "version": "local", "commit_or_manifest": "local-runtime", "failed_steps": []},
    }
    artifact["reference_mechanical_analysis_sha256"] = canonical_sha256(artifact)
    return artifact


class ReferenceBriefPlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inventory_temp = tempfile.TemporaryDirectory()
        cls.inventory = build_material_inventory(build_database(Path(cls.inventory_temp.name) / "synthetic.sqlite"))

    @classmethod
    def tearDownClass(cls):
        cls.inventory_temp.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.mechanical, self.review = _strict_fixture(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def _assert_exact_sums(self, brief):
        slot_total = sum(slot["target_duration_seconds"] for slot in brief["slots"])
        beat_total = sum(beat["duration_seconds"] for beat in brief["structure"]["beats"])
        self.assertEqual(beat_total, slot_total)
        self.assertEqual(slot_total, brief["deliverables"][0]["duration_seconds"])
        for slot in brief["slots"]:
            self.assertGreaterEqual(slot["target_duration_seconds"], 0.01)
            self.assertEqual(round(slot["target_duration_seconds"] * 100.0) * 0.01, slot["target_duration_seconds"])
        return slot_total

    # --- normal remake / hybrid ---------------------------------------------

    def test_remake_brief_contract(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        validate_schema(brief, IDEA_SCHEMA)
        self.assertEqual(brief["brief_version"], "mac-intent-brief-1")
        self.assertEqual(brief["production_profile"], "story_montage")
        self.assertEqual(brief["delivery_promise"], route("remake", "story_montage")["default_delivery_promise"])
        self.assertEqual(brief["deliverables"][0]["kind"], PROFILE_STRATEGY["story_montage"]["deliverable_kind"])
        self.assertEqual([slot["id"] for slot in brief["slots"]], ["s1", "s2", "s3"])
        self.assertEqual([beat["id"] for beat in brief["structure"]["beats"]], ["b1", "b2", "b3"])
        self.assertEqual([beat["role"] for beat in brief["structure"]["beats"]], ["hook", "development", "payoff"])
        self.assertEqual(brief["structure"]["ending"]["kind"], PROFILE_STRATEGY["story_montage"]["ending_kind"])
        total = self._assert_exact_sums(brief)
        self.assertEqual(total, 4.0)  # default reference duration (max out_seconds)
        for index, row in enumerate(self.review["shots"]):
            query = brief["slots"][index]["visual_query"]
            self.assertIn(row["shot_id"], query)
            for field in ("subject", "action", "composition", "movement", "lighting", "quality_control"):
                self.assertIn(row[field], query)
            role = brief["slots"][index]["editorial_role"]
            self.assertIn(row["timing"], role)
            self.assertIn(row["editorial_use"], role)
        self.assertEqual(validate_reference_brief(brief, mode="remake"), brief)

    def test_hybrid_brief_contract(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=IDEA, target_duration_seconds=30.0)
        validate_schema(brief, IDEA_SCHEMA)
        self._assert_exact_sums(brief)
        for slot in brief["slots"]:
            self.assertTrue(slot["visual_query"].endswith(f"| user idea: {IDEA}"))
            self.assertIn("user idea search-only recall", slot["editorial_role"])
            requirements = slot["semantic_requirements"]
            self.assertEqual(len(requirements), 1)
            self.assertEqual(requirements[0]["id"], REQUIREMENT_ID_IDEA)
            self.assertEqual(requirements[0]["accepted_values"], [IDEA])
        # reference grammar still present and order preserved
        self.assertEqual([slot["visual_query"].split("reference shot ")[1].split(":")[0] for slot in brief["slots"]], ["shot-a", "shot-b", "shot-c"])
        self.assertEqual(validate_reference_brief(brief, mode="hybrid", user_idea=IDEA), brief)

    # --- profiles ------------------------------------------------------------

    def test_all_eight_profiles_plan_hybrid(self):
        for profile in sorted(PROFILES):
            brief = build_reference_brief(self.mechanical, self.review, profile, mode="hybrid", user_idea=IDEA, target_duration_seconds=17.3)
            validate_schema(brief, IDEA_SCHEMA)
            self.assertEqual(brief["deliverables"][0]["kind"], PROFILE_STRATEGY[profile]["deliverable_kind"])
            self.assertEqual(brief["delivery_promise"], route("hybrid", profile)["default_delivery_promise"])
            self.assertEqual(brief["structure"]["ending"]["kind"], PROFILE_STRATEGY[profile]["ending_kind"])
            self.assertEqual(len(brief["slots"]), 3)  # shot count, never profile-adjusted
            self.assertEqual(
                [requirement["field"] for requirement in brief["slots"][0]["semantic_requirements"]],
                [PROFILE_STRATEGY[profile]["recall_field"]],
            )
            self._assert_exact_sums(brief)

    def test_all_profiles_that_allow_remake_plan_remake(self):
        remake_profiles = sorted(profile for profile in PROFILES if "remake" in ROUTES[profile]["allowed_modes"])
        self.assertEqual(remake_profiles, sorted({"story_montage", "talking_head", "clip_factory", "source_plus_support", "localization"}))
        for profile in remake_profiles:
            brief = build_reference_brief(self.mechanical, self.review, profile, mode="remake")
            validate_schema(brief, IDEA_SCHEMA)
            self.assertEqual(brief["deliverables"][0]["kind"], PROFILE_STRATEGY[profile]["deliverable_kind"])
            self.assertEqual(validate_reference_brief(brief, mode="remake"), brief)

    def test_production_open_profiles_match_production_run(self):
        self.assertEqual(PRODUCTION_OPEN_PROFILES, frozenset({"story_montage", "talking_head", "clip_factory"}))

    def test_remake_rejected_for_profiles_without_remake_route(self):
        for profile in ("podcast_repurpose", "screen_demo", "explainer_animation"):
            with self.assertRaises(ReferenceBriefPlannerError, msg=profile):
                build_reference_brief(self.mechanical, self.review, profile, mode="remake")

    # --- duration scaling -----------------------------------------------------

    def test_proportional_scaling_and_largest_remainder(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=30.0)
        # shots are 1.0 / 1.5 / 1.5 of a 4.0s reference -> 7.5 / 11.25 / 11.25
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [7.5, 11.25, 11.25])
        self._assert_exact_sums(brief)
        self.assertEqual(brief["deliverables"][0]["duration_seconds"], 30.0)

    def test_largest_remainder_tie_breaks_by_shot_order(self):
        specs = [
            {"id": "a", "in_seconds": 0.0, "out_seconds": 1.0},
            {"id": "b", "in_seconds": 1.0, "out_seconds": 2.0},
            {"id": "c", "in_seconds": 2.0, "out_seconds": 3.0},
        ]
        mechanical, review = _strict_fixture(self.root, prefix="tie", shot_specs=specs)
        brief = build_reference_brief(mechanical, review, "story_montage", mode="remake", target_duration_seconds=10.0)
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [3.34, 3.33, 3.33])
        self.assertEqual(brief["deliverables"][0]["duration_seconds"], 10.0)
        self._assert_exact_sums(brief)

    def test_largest_remainder_assigns_extra_to_largest_fraction(self):
        specs = [
            {"id": "a", "in_seconds": 0.0, "out_seconds": 1.0},
            {"id": "b", "in_seconds": 1.0, "out_seconds": 3.0},
            {"id": "c", "in_seconds": 3.0, "out_seconds": 6.0},
        ]
        mechanical, review = _strict_fixture(self.root, prefix="frac", shot_specs=specs)
        brief = build_reference_brief(mechanical, review, "story_montage", mode="remake", target_duration_seconds=20.0)
        # raw fractions are 1/3, 2/3, 0 -> the 2/3 shot receives the extra centisecond
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [3.33, 6.67, 10.0])
        self.assertEqual(brief["deliverables"][0]["duration_seconds"], 20.0)

    def test_quantized_targets_round_deterministically(self):
        low = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=17.334)
        self.assertEqual(low["deliverables"][0]["duration_seconds"], 17.33)
        self.assertEqual(round(low["deliverables"][0]["duration_seconds"] * 100.0), 1733)
        self._assert_exact_sums(low)
        high = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=17.339)
        self.assertEqual(high["deliverables"][0]["duration_seconds"], 17.34)
        self.assertNotEqual(low["blueprint_id"], high["blueprint_id"])

    def test_default_duration_equals_detected_shot_content_total(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        content_duration = sum(float(shot["out_seconds"]) - float(shot["in_seconds"]) for shot in self.mechanical["detected_shots"])
        self.assertEqual(brief["deliverables"][0]["duration_seconds"], content_duration)
        # contiguous fixture: content total equals the canonical projection duration
        self.assertEqual(content_duration, max(float(shot["out_seconds"]) for shot in self.mechanical["detected_shots"]))

    def test_gap_between_shots_never_disguised_as_coverage(self):
        specs = [
            {"id": "first", "in_seconds": 0.0, "out_seconds": 1.0},
            {"id": "second", "in_seconds": 2.0, "out_seconds": 3.0},
        ]
        mechanical, review = _strict_fixture(self.root, prefix="gap", shot_specs=specs)
        default = build_reference_brief(mechanical, review, "story_montage", mode="remake")
        self.assertEqual(default["deliverables"][0]["duration_seconds"], 2.0)
        self.assertEqual([slot["target_duration_seconds"] for slot in default["slots"]], [1.0, 1.0])
        self._assert_exact_sums(default)
        explicit = build_reference_brief(mechanical, review, "story_montage", mode="remake", target_duration_seconds=3.0)
        self.assertEqual([slot["target_duration_seconds"] for slot in explicit["slots"]], [1.5, 1.5])
        self.assertEqual(explicit["deliverables"][0]["duration_seconds"], 3.0)
        self._assert_exact_sums(explicit)

    def test_explicit_target_changes_slot_durations_not_shot_order(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=8.0)
        self.assertEqual([slot["target_duration_seconds"] for slot in brief["slots"]], [2.0, 3.0, 3.0])
        self.assertEqual([slot["id"] for slot in brief["slots"]], ["s1", "s2", "s3"])
        self.assertEqual([slot["beat_id"] for slot in brief["slots"]], ["b1", "b2", "b3"])

    # --- fail-closed boundaries -----------------------------------------------

    def test_too_many_shots_fail_closed_with_report(self):
        specs = [{"id": f"s{index:02d}", "in_seconds": float(index), "out_seconds": float(index + 1)} for index in range(25)]
        mechanical, review = _strict_fixture(self.root, prefix="many", shot_specs=specs)
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            build_reference_brief(mechanical, review, "story_montage", mode="remake", max_slots=24)
        message = str(caught.exception)
        self.assertIn("25 shots", message)
        self.assertIn("max_slots=24", message)
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", max_slots=1)
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(mechanical, review, "story_montage", mode="remake", max_slots=25)  # 25 shots can never fit the 1..24 cap
        specs24 = [{"id": f"s{index:02d}", "in_seconds": float(index), "out_seconds": float(index + 1)} for index in range(24)]
        mechanical24, review24 = _strict_fixture(self.root, prefix="exact24", shot_specs=specs24)
        brief = build_reference_brief(mechanical24, review24, "story_montage", mode="remake", max_slots=24)
        self.assertEqual(len(brief["slots"]), 24)

    def test_max_slots_boundaries(self):
        for bad in (0, -1, 25, 26, True, 3.0, "24"):
            with self.assertRaises(ReferenceBriefPlannerError, msg=str(bad)):
                build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", max_slots=bad)
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", max_slots=DEFAULT_MAX_SLOTS)
        self.assertEqual(len(brief["slots"]), 3)
        self.assertEqual(MAX_MAX_SLOTS, 24)

    def test_target_too_short_fail_closed(self):
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=0.02)
        self.assertIn("too short", str(caught.exception))

    def test_target_that_zeroes_one_shot_fail_closed(self):
        specs = [
            {"id": "tiny", "in_seconds": 0.0, "out_seconds": 0.001},
            {"id": "long", "in_seconds": 0.001, "out_seconds": 1.0},
        ]
        mechanical, review = _strict_fixture(self.root, prefix="tiny", shot_specs=specs)
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            build_reference_brief(mechanical, review, "story_montage", mode="remake")
        self.assertIn("too short", str(caught.exception))

    def test_invalid_targets_fail_closed(self):
        for bad in (0.0, -3.0, 0.001, 3601.0, "fast", float("nan"), True):
            with self.assertRaises(ReferenceBriefPlannerError, msg=str(bad)):
                build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=bad)

    # --- strict evidence gating -------------------------------------------------

    def test_unverified_review_status_fail_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["status"] = "rejected"
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")

    def test_incomplete_frame_reads_fail_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["shots"][0]["frame_reads"][0]["read"] = False
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")
        missing_reads = copy.deepcopy(self.review)
        missing_reads["shots"][1]["frame_reads"] = []
        missing_reads["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in missing_reads.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, missing_reads, "story_montage", mode="remake")

    def test_missing_or_extra_review_mapping_fail_closed(self):
        missing = copy.deepcopy(self.review)
        missing["shots"] = missing["shots"][:-1]
        missing["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in missing.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, missing, "story_montage", mode="remake")
        extra = copy.deepcopy(self.review)
        extra["shots"].append(copy.deepcopy(extra["shots"][0]))
        extra["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in extra.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, extra, "story_montage", mode="remake")

    def test_scrambled_review_order_fail_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["shots"] = list(reversed(tampered["shots"]))
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")

    def test_frame_index_mismatch_fail_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["shots"][0]["frame_indices"] = [99]
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")

    def test_empty_visual_field_fail_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["shots"][1]["subject"] = ""
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")

    def test_tampered_source_bytes_fail_closed(self):
        source = Path(self.mechanical["reference_file"]["absolute_path"])
        source.write_bytes(b"changed-source-bytes")
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")

    def test_stale_review_receipt_fail_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["review_receipt"]["reviewer"] = "spoofed"
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")

    # --- shot ordering ----------------------------------------------------------

    def test_duplicate_shot_ids_fail_closed(self):
        source = self.root / "dup.mov"
        source.write_bytes(b"dup")
        frames = []
        shots = []
        for index, (start, end) in enumerate(((0.0, 1.0), (1.0, 2.0))):
            frame = self.root / f"dup-{index}.jpg"
            frame.write_bytes(f"dup-frame-{index}".encode())
            frames.append(frame)
            shots.append(
                {
                    "id": "dup",
                    "in_seconds": start,
                    "out_seconds": end,
                    "frames": [{"index": 1, "time_seconds": (start + end) / 2.0, "absolute_path": str(frame), "bytes_sha256": _sha256_bytes(frame)}],
                }
            )
        mechanical = _mechanical_dict(source, shots)
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(mechanical, self.review, "story_montage", mode="remake")

    def test_overlapping_shots_fail_closed(self):
        specs = [
            {"id": "a", "in_seconds": 0.0, "out_seconds": 1.0},
            {"id": "b", "in_seconds": 0.5, "out_seconds": 2.0},
        ]
        mechanical, review = _strict_fixture(self.root, prefix="overlap", shot_specs=specs)
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            build_reference_brief(mechanical, review, "story_montage", mode="remake")
        self.assertIn("overlapping", str(caught.exception))

    def test_reversed_shots_fail_closed(self):
        specs = [
            {"id": "b", "in_seconds": 1.0, "out_seconds": 2.0},
            {"id": "a", "in_seconds": 0.0, "out_seconds": 1.0},
        ]
        mechanical, review = _strict_fixture(self.root, prefix="rev", shot_specs=specs)
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            build_reference_brief(mechanical, review, "story_montage", mode="remake")
        self.assertIn("overlapping", str(caught.exception))

    def test_non_positive_shot_range_fail_closed(self):
        source = self.root / "badrange.mov"
        source.write_bytes(b"badrange")
        frame = self.root / "badrange-1.jpg"
        frame.write_bytes(b"frame")
        shots = [
            {
                "id": "bad",
                "in_seconds": 2.0,
                "out_seconds": 1.0,
                "frames": [{"index": 1, "time_seconds": 1.5, "absolute_path": str(frame), "bytes_sha256": _sha256_bytes(frame)}],
            }
        ]
        mechanical = _mechanical_dict(source, shots)
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(mechanical, self.review, "story_montage", mode="remake")

    # --- capability policy -------------------------------------------------------

    def test_capability_policy_is_deep_copied_per_call(self):
        first = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        second = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        self.assertIsNot(first["capability_policy"], CAPABILITY_POLICY)
        self.assertIsNot(first["capability_policy"], second["capability_policy"])
        self.assertEqual(first["capability_policy"], CAPABILITY_POLICY)
        first["capability_policy"]["policy_mode"] = "approved_external"
        self.assertEqual(second["capability_policy"], CAPABILITY_POLICY)
        self.assertEqual(CAPABILITY_POLICY["policy_mode"], "local_only")
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        self.assertEqual(brief["capability_policy"]["external_generation"], {"enabled": False})
        self.assertEqual(brief["capability_policy"]["allowed_capabilities"], [])
        self.assertEqual(brief["capability_policy"]["approved_records"], [])

    # --- audio --------------------------------------------------------------------

    def test_audio_not_reviewed_enforced_and_never_claimed(self):
        self.assertEqual(AUDIO_STATUS, "audio_not_reviewed")
        self.assertEqual(self.review["audio_status"], AUDIO_STATUS)
        tampered = copy.deepcopy(self.review)
        tampered["audio_status"] = "dialogue_reviewed"
        tampered["reference_frame_review_sha256"] = canonical_sha256(
            {key: value for key, value in tampered.items() if key != "reference_frame_review_sha256"}
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, tampered, "story_montage", mode="remake")
        for mode, kwargs in (("remake", {}), ("hybrid", {"user_idea": IDEA})):
            brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode=mode, **kwargs)
            for slot in brief["slots"]:
                self.assertIn(f"audio_status {AUDIO_STATUS}", slot["editorial_role"])
                text = slot["visual_query"] + " " + slot["editorial_role"]
                for claim in ("对白", "dialogue", "silence", "ambience", "静音", "旁白"):
                    self.assertNotIn(claim, text)

    # --- search-only discipline ---------------------------------------------------

    def test_idea_never_becomes_stable_fact(self):
        for mode, kwargs in (("remake", {}), ("hybrid", {"user_idea": IDEA})):
            brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode=mode, **kwargs)
            for slot in brief["slots"]:
                for requirement in slot["semantic_requirements"]:
                    self.assertFalse(requirement["required"])
                    self.assertEqual(requirement["eligibility_layer"], "search_only")
        remake = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        for slot in remake["slots"]:
            self.assertEqual([requirement["id"] for requirement in slot["semantic_requirements"]], [REQUIREMENT_ID_REFERENCE])
            self.assertNotIn(IDEA, slot["visual_query"])

    def test_mode_discipline_fail_closed(self):
        for bad_mode in ("create", "discover", "unknown"):
            with self.assertRaises(ReferenceBriefPlannerError, msg=bad_mode):
                build_reference_brief(self.mechanical, self.review, "story_montage", mode=bad_mode)
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", user_idea=IDEA)
        with self.assertRaises(ReferenceBriefPlannerError):
            build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid")
        for bad_idea in ("", "   ", "\x00idea", "x" * 2001, 123):
            with self.assertRaises(ReferenceBriefPlannerError, msg=repr(bad_idea)):
                build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=bad_idea)

    # --- determinism / immutability ------------------------------------------------

    def test_deterministic_canonical_json_and_id_sensitivity(self):
        first = build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=IDEA, target_duration_seconds=30.0)
        second = build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=IDEA, target_duration_seconds=30.0)
        self.assertEqual(canonical_sha256(first), canonical_sha256(second))
        self.assertEqual(first["blueprint_id"], second["blueprint_id"])
        self.assertTrue(first["blueprint_id"].startswith(BLUEPRINT_ID_PREFIX))
        variants = []
        variants.append(build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea="另一个想法", target_duration_seconds=30.0))
        variants.append(build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=IDEA, target_duration_seconds=31.0))
        variants.append(build_reference_brief(self.mechanical, self.review, "talking_head", mode="hybrid", user_idea=IDEA, target_duration_seconds=30.0))
        variants.append(build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake"))
        for variant in variants:
            self.assertNotEqual(variant["blueprint_id"], first["blueprint_id"])

    def test_review_evidence_change_changes_derived_id(self):
        interpretations = copy.deepcopy(DEFAULT_INTERPRETATIONS)
        interpretations[0]["subject"] = "skater"
        other_mechanical, other_review = _strict_fixture(self.root, prefix="alt", interpretations=interpretations)
        base = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        altered = build_reference_brief(other_mechanical, other_review, "story_montage", mode="remake")
        self.assertNotEqual(base["blueprint_id"], altered["blueprint_id"])

    def test_explicit_blueprint_id_honored(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", blueprint_id="explicit-brief-1")
        self.assertEqual(brief["blueprint_id"], "explicit-brief-1")
        for bad in ("", "   "):
            with self.assertRaises(ReferenceBriefPlannerError, msg=repr(bad)):
                build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", blueprint_id=bad)

    def test_inputs_never_mutated(self):
        mechanical_before = canonical_sha256(self.mechanical)
        review_before = canonical_sha256(self.review)
        build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=IDEA, target_duration_seconds=12.5)
        self.assertEqual(canonical_sha256(self.mechanical), mechanical_before)
        self.assertEqual(canonical_sha256(self.review), review_before)
        self.assertEqual(self.review["audio_status"], AUDIO_STATUS)
        self.assertEqual([shot["id"] for shot in self.mechanical["detected_shots"]], ["shot-a", "shot-b", "shot-c"])

    # --- validator ------------------------------------------------------------------

    def test_validate_rejects_tampered_structure(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["target_duration_seconds"] += 0.1
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["semantic_requirements"][0]["id"] = "foreign"
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["required"] = False
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["capability_policy"]["external_generation"]["enabled"] = True
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["semantic_requirements"][0]["accepted_values"] = ["a", "b"]
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["semantic_requirements"][0]["accepted_values"] = [""]
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["semantic_requirements"][0]["accepted_values"] = [123]
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][0]["semantic_requirements"][0]["match"] = "exact"
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake")
        oversized = _oversized_brief()
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            validate_reference_brief(oversized, mode="remake")
        self.assertIn("at most 24", str(caught.exception))

    def test_validate_rejects_evidence_mismatch(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["slots"][1]["visual_query"] = tampered["slots"][1]["visual_query"].replace("bus", "train")
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review)
        tampered = copy.deepcopy(brief)
        tampered["structure"]["beats"][0]["duration_seconds"] = 1.23
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review)

    def test_validate_rejects_foreign_evidence(self):
        interpretations = copy.deepcopy(DEFAULT_INTERPRETATIONS)
        interpretations[0]["subject"] = "skater"
        interpretations[1]["action"] = "glides away"
        other_mechanical, other_review = _strict_fixture(self.root, prefix="foreign", interpretations=interpretations)
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(brief, mode="remake", mechanical_analysis=other_mechanical, frame_review=other_review)

    def test_validate_rejects_tampered_derived_blueprint_id(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        validate_reference_brief(brief, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review)
        tampered = copy.deepcopy(brief)
        tampered["blueprint_id"] = "tampered"
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review)

    def test_explicit_blueprint_id_requires_expected(self):
        explicit = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", blueprint_id="explicit-brief-1")
        self.assertEqual(explicit["blueprint_id"], "explicit-brief-1")
        # independent validation without expected rejects a non-derived id
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(explicit, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review)
        # explicit expected validates, wrong expected rejects
        validate_reference_brief(
            explicit, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review,
            expected_blueprint_id="explicit-brief-1",
        )
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(
                explicit, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review,
                expected_blueprint_id="wrong-id",
            )
        # id tampering is only detectable when no explicit expected is declared;
        # with a declared expected the caller owns that assertion
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        tampered = copy.deepcopy(brief)
        tampered["blueprint_id"] = "tampered"
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(tampered, mode="remake", mechanical_analysis=self.mechanical, frame_review=self.review)

    def test_expected_blueprint_id_must_be_non_empty_string(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        for bad in ("", "   ", 123, None):
            if bad is None:
                validate_reference_brief(brief, mode="remake", expected_blueprint_id=None)
                continue
            with self.assertRaises(ReferenceBriefPlannerError, msg=repr(bad)):
                validate_reference_brief(brief, mode="remake", expected_blueprint_id=bad)

    def test_expected_blueprint_id_enforced_without_artifacts(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        validate_reference_brief(brief, mode="remake", expected_blueprint_id=brief["blueprint_id"])
        with self.assertRaises(ReferenceBriefPlannerError) as caught:
            validate_reference_brief(brief, mode="remake", expected_blueprint_id="wrong")
        self.assertIn("expected_blueprint_id", str(caught.exception))
        # declaring the tampered value as expected is the caller's own assertion
        # (identical to an intentional explicit id), so it passes

    def test_validate_requires_artifact_pair(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake")
        with self.assertRaises(ReferenceBriefPlannerError):
            validate_reference_brief(brief, mode="remake", mechanical_analysis=self.mechanical)

    # --- compile integration ----------------------------------------------------------

    def test_compile_remake_end_to_end(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="remake", target_duration_seconds=20.0)
        blueprint, coverage = compile_reference_strict(
            self.mechanical,
            self.review,
            self.inventory,
            blueprint_id=brief["blueprint_id"],
            profile=brief["production_profile"],
            structure=brief["structure"],
            slots=brief["slots"],
        )
        validate_blueprint(blueprint)
        validate_coverage_report(coverage, blueprint, self.inventory)
        self.assertEqual(blueprint["mode"], "remake")
        self.assertEqual(blueprint["blueprint_id"], brief["blueprint_id"])
        self.assertEqual(blueprint["intent_sources"], ["reference"])
        extension = blueprint["reference_extension"]
        self.assertEqual(extension["strict_review_receipt_sha256"], self.review["reference_frame_review_sha256"])
        self.assertEqual(extension["visual_grammar"]["shot_ids"], ["shot-a", "shot-b", "shot-c"])
        self.assertEqual([slot["id"] for slot in blueprint["slots"]], ["s1", "s2", "s3"])
        self.assertEqual(float(extension["reference_file"]["duration_seconds"]), 4.0)

    def test_compile_hybrid_end_to_end(self):
        brief = build_reference_brief(self.mechanical, self.review, "story_montage", mode="hybrid", user_idea=IDEA, target_duration_seconds=20.0)
        blueprint, coverage = compile_hybrid(brief, self.mechanical, self.review, self.inventory)
        validate_blueprint(blueprint)
        validate_coverage_report(coverage, blueprint, self.inventory)
        self.assertEqual(blueprint["mode"], "hybrid")
        self.assertEqual(blueprint["blueprint_id"], brief["blueprint_id"])
        self.assertEqual(blueprint["intent_sources"], ["reference", "user_idea", "material_scope"])
        extension = blueprint["reference_extension"]
        self.assertEqual(extension["strict_review_receipt_sha256"], self.review["reference_frame_review_sha256"])
        self.assertEqual([shot["id"] for shot in extension["reviewed_shots"]], ["shot-a", "shot-b", "shot-c"])
        for slot in blueprint["slots"]:
            self.assertTrue(any(requirement["id"] == REQUIREMENT_ID_IDEA for requirement in slot["semantic_requirements"]))
        self.assertEqual(blueprint["delivery_promise"], route("hybrid", "story_montage")["default_delivery_promise"])

    def test_compile_integration_hybrid_other_profiles(self):
        for profile in ("talking_head", "clip_factory"):
            brief = build_reference_brief(self.mechanical, self.review, profile, mode="hybrid", user_idea=IDEA)
            blueprint, _ = compile_hybrid(brief, self.mechanical, self.review, self.inventory)
            self.assertEqual(blueprint["production_profile"], profile)


if __name__ == "__main__":
    unittest.main()
