from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "run_semantic_reviewer_benchmark.py"
SPEC = importlib.util.spec_from_file_location("run_semantic_reviewer_benchmark", SCRIPT_PATH)
assert SPEC and SPEC.loader
reviewer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reviewer)


def observation() -> dict:
    return {
        "frame_index": 1,
        "summary_zh": "白天积雪铁路站台上有四名旅客。",
        "time_of_day": "day",
        "setting": "outdoor",
        "facts": ["railway_station", "snow", "people", "luggage"],
        "people_count": 4,
        "quality_issues": ["low_contrast"],
        "visible_text": [{"text": "普通", "confidence": "high"}],
        "uncertainties": [],
    }


def case(candidate: dict, expected: str = "pass") -> dict:
    return {
        "case_id": "case-a",
        "clip_key": "clip-a",
        "frame_index": 1,
        "expected": expected,
        "candidate": candidate,
    }


class ReviewerBenchmarkTests(unittest.TestCase):
    def test_matching_candidate_passes(self) -> None:
        candidate = {
            "time_of_day": "day",
            "setting": "outdoor",
            "people_present": True,
            "facts": ["railway_station", "snow", "people", "luggage"],
            "visible_text": ["普通"],
            "quality_issues": ["low_contrast"],
        }
        result = reviewer.compare_candidate(observation(), case(candidate))
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["frame_coverage"], 1.0)

    def test_major_field_disagreements_fail(self) -> None:
        candidate = {
            "time_of_day": "night",
            "setting": "indoor",
            "people_present": False,
            "facts": ["train_interior"],
            "visible_text": [],
            "quality_issues": [],
        }
        result = reviewer.compare_candidate(observation(), case(candidate, "fail"))
        self.assertEqual(result["verdict"], "fail")
        self.assertTrue(any(row["field"] == "time_of_day" for row in result["conflicts"]))
        self.assertTrue(all(row["frame_index"] == 1 for row in result["conflicts"]))

    def test_ocr_and_count_disagreements_need_review(self) -> None:
        candidate = {
            "time_of_day": "day",
            "setting": "outdoor",
            "people_present": True,
            "people_count": 1,
            "facts": ["railway_station", "people"],
            "visible_text": ["特急"],
            "quality_issues": [],
        }
        result = reviewer.compare_candidate(observation(), case(candidate, "needs_review"))
        self.assertEqual(result["verdict"], "needs_review")
        self.assertEqual({row["field"] for row in result["conflicts"]}, {"people_count", "visible_text"})

    def test_unconfirmed_complementary_fact_does_not_force_review(self) -> None:
        candidate = {
            "time_of_day": "day",
            "setting": "outdoor",
            "people_present": True,
            "facts": ["railway_station", "luggage", "backpacks"],
            "visible_text": [],
            "quality_issues": ["snow_obscuration"],
        }
        result = reviewer.compare_candidate(observation(), case(candidate))
        self.assertEqual(result["verdict"], "pass")
        self.assertIn("backpacks", result["unconfirmed_facts"])

    def test_opposite_quality_severity_needs_review(self) -> None:
        observed = observation()
        observed["quality_issues"] = ["severe_blur"]
        candidate = {
            "time_of_day": "day",
            "setting": "outdoor",
            "people_present": True,
            "facts": [],
            "visible_text": [],
            "quality_issues": ["mild_motion_blur"],
        }
        result = reviewer.compare_candidate(observed, case(candidate, "needs_review"))
        self.assertEqual(result["verdict"], "needs_review")
        self.assertEqual(result["conflicts"][0]["field"], "quality_issues")

    def test_explanation_parser_is_raw_json_only(self) -> None:
        valid = {
            "done": True,
            "message": {
                "content": json.dumps(
                    {"conflict_explanations": [{"field": "setting", "explanation_zh": "画面是室外。"}], "uncertainties": []},
                    ensure_ascii=False,
                )
            },
        }
        prediction, error = reviewer.parse_explanation(valid)
        self.assertIsNone(error)
        self.assertEqual(prediction["conflict_explanations"][0]["field"], "setting")
        prediction, error = reviewer.parse_explanation({"done": True, "message": {"content": "```json\n{}\n```"}})
        self.assertIsNone(prediction)
        self.assertIn("markdown fences", error or "")

    def test_case_validation_requires_matching_dataset(self) -> None:
        dataset = {
            "dataset_sha256": "dataset",
            "videos": [{"clip_key": "clip-a", "frames": [{"index": 1, "review_path": "/tmp/a", "review_sha256": "a"}]}],
        }
        document = {"schema_version": 1, "dataset_sha256": "dataset", "cases": [case({"facts": []})]}
        self.assertEqual(len(reviewer.validate_cases(document, dataset)), 1)
        document["dataset_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "hashes do not match"):
            reviewer.validate_cases(document, dataset)


if __name__ == "__main__":
    unittest.main()
