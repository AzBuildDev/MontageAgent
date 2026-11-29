from __future__ import annotations

from contextlib import redirect_stderr
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from scripts.native_video_migrations import sha256_file
from scripts.native_video_retrieval_documents import (
    validate_retrieval_selftest_document,
)
from scripts.run_native_video_retrieval_selftest import (
    CANARY_FORMAT,
    RetrievalSelftestError,
    main as selftest_main,
    run_retrieval_selftest_readonly,
    validate_canary_spec,
)
from tests import test_native_video_retrieval_search as search_test_support


class AlternatingEncoder(search_test_support.FakeTextEncoder):
    def __init__(self, contract: dict[str, object], vectors: list[np.ndarray]):
        super().__init__(contract, vectors[0])
        self.vectors = vectors
        self.index = 0

    def encode_text(self, text: str):
        self.calls.append(text)
        value = self.vectors[self.index % len(self.vectors)]
        self.index += 1
        return value


class RetrievalSelftestTests(unittest.TestCase):
    @staticmethod
    def canary_spec(expected: dict[str, object]) -> dict[str, object]:
        return {
            "schema_version": 1,
            "format": CANARY_FORMAT,
            "cases": [
                {
                    "query_id": "canary-en",
                    "language": "en",
                    "query_text": "street scene",
                    "expected_segment": expected,
                    "top_k": 2,
                },
                {
                    "query_id": "canary-zh",
                    "language": "zh",
                    "query_text": "街道场景",
                    "expected_segment": expected,
                    "top_k": 2,
                },
            ],
        }

    def fixture(self, root: Path):
        support = search_test_support.RetrievalSearchTests(
            "test_search_is_readonly_deterministic_and_returns_target"
        )
        _source, database, model, contract = support.make_accepted_fixture(root)
        with np.errstate(all="raise"):
            vector = support.first_vector(database)
        expected = {
            "clip_id": "current-clip",
            "attempt_id": "current-attempt",
            "segment_index": 0,
        }
        return database, model, contract, vector, expected

    def test_bilingual_selftest_is_schema_valid_readonly_and_hides_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, model, contract, vector, expected = self.fixture(root)
            before = sha256_file(database)
            encoder = search_test_support.FakeTextEncoder(model, vector)
            payload = run_retrieval_selftest_readonly(
                database,
                contract=contract,
                encoder=encoder,
                canaries=self.canary_spec(expected),
            )
            validate_retrieval_selftest_document(
                payload,
                expected_database_sha256=before,
                expected_build_id=str(contract["build_id"]),
                expected_model_key=str(contract["model"]["model_key"]),
            )
            self.assertEqual({case["language"] for case in payload["cases"]}, {"zh", "en"})
            self.assertEqual(len(encoder.calls), 4)
            self.assertNotIn("street scene", repr(payload))
            self.assertNotIn("街道场景", repr(payload))
            self.assertEqual(payload["database_sha256_before"], before)
            self.assertEqual(payload["database_sha256_after"], before)
            self.assertEqual(sha256_file(database), before)

    def test_selftest_rejects_unstable_repeated_query_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, model, contract, vector0, expected = self.fixture(root)
            support = search_test_support.RetrievalSearchTests(
                "test_search_is_readonly_deterministic_and_returns_target"
            )
            with np.errstate(all="raise"):
                # Negating the target vector makes its closest result the other segment.
                vector1 = -support.first_vector(database)
            encoder = AlternatingEncoder(model, [vector0, vector1])
            with self.assertRaisesRegex(RetrievalSelftestError, "unstable ordering"):
                run_retrieval_selftest_readonly(
                    database,
                    contract=contract,
                    encoder=encoder,
                    canaries=self.canary_spec(expected),
                )

    def test_selftest_rejects_missing_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, model, contract, vector, _expected = self.fixture(root)
            missing = {
                "clip_id": "missing-clip",
                "attempt_id": "missing-attempt",
                "segment_index": 0,
            }
            with self.assertRaisesRegex(RetrievalSelftestError, "did not recall"):
                run_retrieval_selftest_readonly(
                    database,
                    contract=contract,
                    encoder=search_test_support.FakeTextEncoder(model, vector),
                    canaries=self.canary_spec(missing),
                )

    def test_canary_spec_is_closed_world_and_requires_both_languages(self) -> None:
        expected = {
            "clip_id": "clip",
            "attempt_id": "attempt",
            "segment_index": 0,
        }
        value = self.canary_spec(expected)
        value["cases"][1]["language"] = "en"
        with self.assertRaisesRegex(RetrievalSelftestError, "Chinese and English"):
            validate_canary_spec(value)
        extra = self.canary_spec(expected)
        extra["cases"][0]["notes"] = "forbidden"
        with self.assertRaisesRegex(RetrievalSelftestError, "fields are not exact"):
            validate_canary_spec(extra)

    def test_canaries_require_safe_ids_and_a_shared_bilingual_target(self) -> None:
        target = {
            "clip_id": "clip-a",
            "attempt_id": "attempt-a",
            "segment_index": 0,
        }
        unsafe = self.canary_spec(target)
        unsafe["cases"][0]["query_id"] = "street scene\nforged"
        with self.assertRaisesRegex(RetrievalSelftestError, "safe ASCII"):
            validate_canary_spec(unsafe)

        different = self.canary_spec(target)
        different["cases"][1]["expected_segment"] = {
            "clip_id": "clip-b",
            "attempt_id": "attempt-b",
            "segment_index": 1,
        }
        with self.assertRaisesRegex(RetrievalSelftestError, "same known segment"):
            validate_canary_spec(different)

    def test_cli_rejects_output_json_database_collision_before_model_load(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, _model, _contract, _vector, _expected = self.fixture(root)
            before = sha256_file(database)
            argv = [
                "run_native_video_retrieval_selftest.py",
                str(database),
                "--contract",
                str(root / "missing-contract.json"),
                "--canaries",
                str(root / "missing-canaries.json"),
                "--model-bundle-lock",
                str(root / "missing-lock.json"),
                "--device",
                "cpu",
                "--expected-bundle-sha256",
                "a" * 64,
                "--output-json",
                str(database),
            ]
            stderr = io.StringIO()
            with patch.object(sys, "argv", argv), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    selftest_main()
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("must differ", stderr.getvalue())
            self.assertEqual(sha256_file(database), before)

    def test_cli_rejects_canary_collision_before_model_load(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, _model, _contract, _vector, _expected = self.fixture(root)
            bundle = root / "bundle"
            bundle.mkdir()
            contract = root / "contract.json"
            contract.write_text("contract", encoding="utf-8")
            canaries = root / "canaries.json"
            canaries.write_text("canary-sentinel", encoding="utf-8")
            lock = bundle / "lock.json"
            lock.write_text("lock", encoding="utf-8")
            argv = [
                "run_native_video_retrieval_selftest.py",
                str(database),
                "--contract",
                str(contract),
                "--canaries",
                str(canaries),
                "--model-bundle-lock",
                str(lock),
                "--expected-bundle-sha256",
                "a" * 64,
                "--device",
                "cpu",
                "--output-json",
                str(canaries),
            ]
            with (
                patch.object(sys, "argv", argv),
                patch(
                    "scripts.run_native_video_retrieval_selftest._load_local_encoder"
                ) as loader,
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                selftest_main()
            loader.assert_not_called()
            self.assertEqual(canaries.read_text(encoding="utf-8"), "canary-sentinel")


if __name__ == "__main__":
    unittest.main()
