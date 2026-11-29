from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "check_semantic_resolve_match.py"
SPEC = importlib.util.spec_from_file_location("check_semantic_resolve_match", SCRIPT_PATH)
assert SPEC and SPEC.loader
matcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(matcher)


class SemanticResolveMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="semantic-resolve-match-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.media_a = self.temp / "A.mov"
        self.media_b = self.temp / "B.mov"
        self.media_a.write_bytes(b"a")
        self.media_b.write_bytes(b"b")

    def test_compare_passes_when_verified_paths_match(self) -> None:
        index_rows = [
            {
                "clip_id": "a",
                "file_path": str(self.media_a),
                "verification_status": "verified",
                "source_status": "current",
            }
        ]
        resolve_rows = [{"file_path": str(self.media_a), "clip_name": "A.mov"}]

        result = matcher.compare(
            index_rows,
            resolve_rows,
            required_status="verified",
            allow_extra_resolve=False,
        )

        self.assertTrue(result["success"], result)
        self.assertEqual(result["counts"]["matched"], 1)

    def test_compare_blocks_missing_extra_and_unverified_for_editing(self) -> None:
        index_rows = [
            {
                "clip_id": "a",
                "file_path": str(self.media_a),
                "verification_status": "unverified",
                "source_status": "current",
            }
        ]
        resolve_rows = [{"file_path": str(self.media_b), "clip_name": "B.mov"}]

        result = matcher.compare(
            index_rows,
            resolve_rows,
            required_status="verified",
            allow_extra_resolve=False,
        )

        self.assertFalse(result["success"], result)
        self.assertEqual(result["counts"]["missing_in_resolve"], 1)
        self.assertEqual(result["counts"]["extra_in_resolve"], 1)
        self.assertEqual(result["counts"]["bad_status"], 0)

    def test_machine_reviewed_threshold_accepts_machine_and_human_review_only(self) -> None:
        resolve_rows = [{"file_path": str(self.media_a), "clip_name": "A.mov"}]
        for status, expected in (
            ("machine_reviewed", True),
            ("verified", True),
            ("unverified", False),
            ("needs_review", False),
            ("rejected_machine_conflict", False),
        ):
            with self.subTest(status=status):
                result = matcher.compare(
                    [
                        {
                            "clip_id": "a",
                            "file_path": str(self.media_a),
                            "verification_status": status,
                            "source_status": "current",
                        }
                    ],
                    resolve_rows,
                    required_status="machine_reviewed",
                    allow_extra_resolve=False,
                )
                self.assertEqual(result["success"], expected, result)

    def test_unverified_threshold_still_rejects_conflicted_results(self) -> None:
        resolve_rows = [{"file_path": str(self.media_a), "clip_name": "A.mov"}]
        for status, expected in (
            ("unverified", True),
            ("machine_reviewed", True),
            ("verified", True),
            ("needs_review", False),
            ("rejected", False),
        ):
            with self.subTest(status=status):
                result = matcher.compare(
                    [
                        {
                            "clip_id": "a",
                            "file_path": str(self.media_a),
                            "verification_status": status,
                            "source_status": "current",
                        }
                    ],
                    resolve_rows,
                    required_status="unverified",
                    allow_extra_resolve=False,
                )
                self.assertEqual(result["success"], expected, result)

    def test_read_index_and_inventory_json_normalize_paths(self) -> None:
        db = self.temp / "semantic-index.sqlite"
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                """
                CREATE TABLE media_files (
                  clip_id TEXT, file_path TEXT, file_name TEXT, media_type TEXT,
                  size_bytes INTEGER, verification_status TEXT, source_status TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO media_files VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("a", str(self.media_a), "A.mov", "video", 1, "verified", "current"),
            )
            conn.commit()
        finally:
            conn.close()
        inventory = self.temp / "inventory.json"
        inventory.write_text(
            json.dumps({"clips": [{"file_path": str(self.media_a), "clip_name": "A.mov"}]}),
            encoding="utf-8",
        )

        index_rows = matcher.read_index(db)
        resolve_rows, status = matcher.read_inventory_json(inventory)
        result = matcher.compare(
            index_rows,
            resolve_rows,
            required_status="verified",
            allow_extra_resolve=False,
        )

        self.assertTrue(status["ok"])
        self.assertTrue(result["success"], result)

    def test_rejects_legacy_resolve_analysis_index_path(self) -> None:
        legacy = matcher.LEGACY_RESOLVE_ANALYSIS_ROOT / "2026-248ed1cd3d" / "index.sqlite"
        with self.assertRaisesRegex(ValueError, "Legacy Resolve/MCP"):
            matcher.validate_semantic_index_path(legacy)

    def test_rejects_non_semantic_index_filename(self) -> None:
        with self.assertRaisesRegex(ValueError, "semantic-index.sqlite"):
            matcher.validate_semantic_index_path(self.temp / "index.sqlite")


if __name__ == "__main__":
    unittest.main()
