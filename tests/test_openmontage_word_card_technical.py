import copy
import json
from pathlib import Path
import tempfile
import unittest

from scripts.openmontage_resolve import plan_sha256
from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
from scripts import openmontage_style as style
from scripts import openmontage_native_history as native


class WordCardTechnicalTests(unittest.TestCase):
    def setUp(self):
        self.plan = {"format": "openmontage-resolve-assembly-1", "source_index_kind": "local_verified",
                     "source_clock_validation": copy.deepcopy(SOURCE_CLOCK_POLICY)}
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        pipeline = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 (Scene)",
            "colorSpaceOutput": "Rec.709 (Scene)", "colorSpaceTimelineGamma": "", "colorSpaceOutputGamma": "",
            "isAutoColorManage": "0", "hdrMasteringOn": "0", "hdrDolbyControlsOn": "0",
            "hdr10PlusControlsOn": "0", "separateColorSpaceAndGamma": "0",
            "timeline_settings": {"useCustomSettings": "0"}}
        self.receipt = {"openmontage_plan_sha256": self.plan["plan_sha256"],
            "timeline_items": [{"id": "one"}, {"id": "two"}],
            "style_variant": {"technical_color_policy": "native_source_profile_cst_sdr_only",
                "manual_recovery_route": True, "framing_policy": style.UNIFORM_FRAMING,
                "texture_policy": style.NO_TEXTURE, "texture_count": 0, "pipeline": pipeline,
                "grade_readback": [{"id": "one"}, {"id": "two"}]}}
        self.variant = self.receipt["style_variant"]

    def test_no_reference_files_needed_for_bound_word_card_pass(self):
        self.assertTrue(style.word_card_technical_variant(self.plan, self.receipt))
        with tempfile.TemporaryDirectory() as root:
            job = Path(root)
            (job / "assembly-plan.json").write_text(json.dumps(self.plan))
            self.assertEqual(style.comparison_state(job, self.receipt, self.plan["plan_sha256"]),
                             {"style_comparison_frames": []})
            with self.assertRaises(ValueError):style.comparison_state(job, self.receipt, "other-plan")
            self.assertIsNone(native.archived_style_basis(job, job, job,
                {"resolve_receipt": self.receipt}))
        self.assertNotIn("picture_check_receipt", self.receipt)
        self.assertNotIn("final_film", self.receipt)

    def test_ordinary_reference_route_keeps_existing_comparison_requirement(self):
        self.variant.pop("technical_color_policy")
        self.assertFalse(style.word_card_technical_variant(self.plan, self.receipt))
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(FileNotFoundError):
                style.comparison_state(Path(root), self.receipt, self.plan["plan_sha256"])

    def test_reference_cannot_use_technical_discriminator_to_skip_comparisons(self):
        self.plan["reference_style_binding"] = {"mode": "remake"}
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.receipt["openmontage_plan_sha256"] = self.plan["plan_sha256"]
        with self.assertRaises(ValueError):
            style.word_card_technical_variant(self.plan, self.receipt)

    def test_route_hash_clock_and_policy_are_closed(self):
        for target, field, value in [(self.plan, "source_index_kind", "windows"),
                (self.plan, "source_clock_validation", {}), (self.plan, "plan_sha256", "f" * 64),
                (self.variant, "technical_color_policy", "anything"),
                (self.variant, "manual_recovery_route", False),
                (self.variant, "framing_policy", style.REFERENCE_FRAMING),
                (self.variant, "texture_policy", style.SUBTLE_GRAIN),
                (self.variant, "texture_count", 1)]:
            with self.subTest(field=field):
                before = copy.deepcopy(target[field]);target[field] = value
                with self.assertRaises(ValueError):style.word_card_technical_variant(self.plan, self.receipt)
                target[field] = before

    def test_complete_native_item_bindings_remain_required(self):
        for grades in [[], [{"id": "one"}], [{"id": "two"}, {"id": "one"}],
                       [{"id": "one"}, {"id": "one"}], [None, {"id": "two"}]]:
            with self.subTest(grades=grades):
                self.variant["grade_readback"] = grades
                with self.assertRaises(ValueError):style.word_card_technical_variant(self.plan, self.receipt)

    def test_HDR_and_custom_timeline_cannot_enter_SDR_technical_route(self):
        for field, value in [("colorSpaceOutput", "Rec.2020 ST2084"), ("hdrMasteringOn", "1"),
                             ("hdrDolbyControlsOn", "1"), ("colorScienceMode", "davinciYRGBColorManaged")]:
            with self.subTest(field=field):
                pipeline = copy.deepcopy(self.variant["pipeline"]);self.variant["pipeline"][field] = value
                with self.assertRaises(ValueError):style.word_card_technical_variant(self.plan, self.receipt)
                self.variant["pipeline"] = pipeline
        self.variant["pipeline"]["timeline_settings"]["useCustomSettings"] = "1"
        with self.assertRaises(ValueError):style.word_card_technical_variant(self.plan, self.receipt)
