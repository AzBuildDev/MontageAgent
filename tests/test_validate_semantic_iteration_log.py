from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "validate_semantic_iteration_log.py"
SPEC = importlib.util.spec_from_file_location("validate_semantic_iteration_log", SCRIPT_PATH)
assert SPEC and SPEC.loader
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)


def row(iteration: int, evidence: str) -> dict:
    return {
        "iteration": iteration,
        "hypothesis": "A concrete hypothesis",
        "test": "A concrete test",
        "evidence": [evidence],
        "decision": "keep",
        "outcome": "A concrete outcome",
        "holdout_access": iteration >= 91,
    }


class SemanticIterationLogValidatorTests(unittest.TestCase):
    def test_accepts_contiguous_pre_holdout_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "evidence.json"
            evidence.write_text("{}", encoding="utf-8")
            payload = {
                "schema_version": 1,
                "freeze": {
                    "holdout_locked_through_iteration": 90,
                    "sha256": {"evidence.json": "a" * 64},
                },
                "iterations": [row(index, "evidence.json") for index in range(1, 91)],
            }
            result = validator.validate_log(payload, project_root=root, expected_count=90)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["holdout_iteration_count"], 0)

    def test_rejects_holdout_access_before_iteration_91(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "evidence.json"
            evidence.write_text("{}", encoding="utf-8")
            rows = [row(index, "evidence.json") for index in range(1, 91)]
            rows[89]["holdout_access"] = True
            payload = {
                "schema_version": 1,
                "freeze": {
                    "holdout_locked_through_iteration": 90,
                    "sha256": {"evidence.json": "a" * 64},
                },
                "iterations": rows,
            }
            result = validator.validate_log(payload, project_root=root, expected_count=90)
        self.assertFalse(result["success"])
        self.assertIn("iteration 90 holdout_access", " ".join(result["errors"]))

    def test_rejects_missing_evidence(self) -> None:
        payload = {
            "schema_version": 1,
            "iterations": [row(1, "missing.json")],
        }
        result = validator.validate_log(payload, project_root=PROJECT_ROOT, expected_count=1)
        self.assertFalse(result["success"])
        self.assertIn("evidence does not exist", " ".join(result["errors"]))

    def test_requires_holdout_access_from_iteration_91(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "evidence.json"
            evidence.write_text("{}", encoding="utf-8")
            rows = [row(index, "evidence.json") for index in range(1, 92)]
            rows[90]["holdout_access"] = False
            payload = {
                "schema_version": 1,
                "freeze": {
                    "holdout_locked_through_iteration": 90,
                    "sha256": {"evidence.json": "a" * 64},
                },
                "iterations": rows,
            }
            result = validator.validate_log(payload, project_root=root, expected_count=91)
        self.assertFalse(result["success"])
        self.assertIn("iteration 91 holdout_access", " ".join(result["errors"]))


if __name__ == "__main__":
    unittest.main()
