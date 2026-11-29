from __future__ import annotations

import copy
import unittest

from scripts.native_video_retrieval_contract import freeze_model_contract
from scripts.native_video_retrieval_documents import (
    RetrievalDocumentError,
    build_retrieval_contract_document,
    build_retrieval_selftest_document,
    validate_retrieval_contract_document,
    validate_retrieval_selftest_document,
)


HASH_A = "a" * 64
HASH_B = "b" * 64


def model_contract() -> dict[str, object]:
    return freeze_model_contract(
        {
            "model_id": "example/multilingual-vision-text",
            "model_revision": "1" * 40,
            "processor_sha256": "2" * 64,
            "embedding_dim": 4,
            "dtype": "float16-le",
            "pooling": "frame_l2_mean_then_l2",
            "l2_normalized": True,
            "language_profile": "zh-en",
            "similarity": "cosine",
        }
    )


def result(similarity: float = 0.75) -> dict[str, object]:
    return {
        "rank": 1,
        "clip_id": "clip-1",
        "attempt_id": "attempt-1",
        "segment_index": 0,
        "similarity": similarity,
    }


def cases() -> list[dict[str, object]]:
    target = {
        "clip_id": "clip-1",
        "attempt_id": "attempt-1",
        "segment_index": 0,
    }
    return [
        {
            "query_id": "canary-001-en",
            "language": "en",
            "query_text_sha256": "3" * 64,
            "expected_segment": target,
            "results": [result()],
            "passed": True,
        },
        {
            "query_id": "canary-002-zh",
            "language": "zh",
            "query_text_sha256": "4" * 64,
            "expected_segment": target,
            "results": [result()],
            "passed": True,
        },
    ]


class RetrievalDocumentTests(unittest.TestCase):
    def test_contract_builder_is_schema_exact_and_canonical(self) -> None:
        contract = build_retrieval_contract_document(
            base_database_sha256=HASH_A,
            build_id="build-1",
            model_contract=model_contract(),
        )
        validated = validate_retrieval_contract_document(
            contract,
            expected_base_database_sha256=HASH_A,
            expected_build_id="build-1",
            expected_model_contract=model_contract(),
        )
        self.assertEqual(validated, contract)
        self.assertEqual(validated["model"]["model_key"], validated["model"]["contract_sha256"])

    def test_contract_rejects_extra_field_and_hash_tamper(self) -> None:
        contract = build_retrieval_contract_document(
            base_database_sha256=HASH_A,
            build_id="build-1",
            model_contract=model_contract(),
        )
        extra = {**contract, "output_database_sha256": HASH_B}
        with self.assertRaisesRegex(RetrievalDocumentError, "schema error"):
            validate_retrieval_contract_document(extra)
        tampered = {**contract, "build_id": "build-2"}
        with self.assertRaisesRegex(RetrievalDocumentError, "content SHA mismatch"):
            validate_retrieval_contract_document(tampered)

    def test_selftest_builder_covers_exact_languages_and_hash(self) -> None:
        payload = build_retrieval_selftest_document(
            build_id="build-1",
            model_key=model_contract()["model_key"],
            database_sha256_before=HASH_A,
            database_sha256_after=HASH_A,
            cases=cases(),
        )
        validated = validate_retrieval_selftest_document(
            payload,
            expected_database_sha256=HASH_A,
            expected_build_id="build-1",
            expected_model_key=model_contract()["model_key"],
        )
        self.assertEqual(validated, payload)

    def test_selftest_rejects_language_gap_extra_field_and_hash_tamper(self) -> None:
        payload = build_retrieval_selftest_document(
            build_id="build-1",
            model_key=model_contract()["model_key"],
            database_sha256_before=HASH_A,
            database_sha256_after=HASH_A,
            cases=cases(),
        )
        only_english = copy.deepcopy(payload)
        only_english["cases"][1]["language"] = "en"
        only_english.pop("selftest_sha256")
        from scripts.native_video_retrieval_contract import canonical_sha256

        only_english["selftest_sha256"] = canonical_sha256(only_english)
        with self.assertRaisesRegex(RetrievalDocumentError, "Chinese and English"):
            validate_retrieval_selftest_document(only_english)

        extra = copy.deepcopy(payload)
        extra["cases"][0]["query_text"] = "street"
        with self.assertRaisesRegex(RetrievalDocumentError, "schema error"):
            validate_retrieval_selftest_document(extra)

        tampered = {**payload, "database_sha256_after": HASH_B}
        with self.assertRaisesRegex(RetrievalDocumentError, "content SHA mismatch"):
            validate_retrieval_selftest_document(tampered)

    def test_selftest_rejects_unstable_order_missing_target_and_duplicate_query(self) -> None:
        base_cases = cases()
        first = base_cases[0]
        first["results"] = [
            {
                "rank": 1,
                "clip_id": "z",
                "attempt_id": "attempt-1",
                "segment_index": 0,
                "similarity": 0.5,
            },
            {
                "rank": 2,
                "clip_id": "a",
                "attempt_id": "attempt-1",
                "segment_index": 0,
                "similarity": 0.5,
            },
        ]
        with self.assertRaisesRegex(RetrievalDocumentError, "ordering is unstable"):
            build_retrieval_selftest_document(
                build_id="build-1",
                model_key=model_contract()["model_key"],
                database_sha256_before=HASH_A,
                database_sha256_after=HASH_A,
                cases=base_cases,
            )

        missing = cases()
        missing[0]["expected_segment"] = {
            "clip_id": "missing",
            "attempt_id": "attempt-1",
            "segment_index": 0,
        }
        with self.assertRaisesRegex(RetrievalDocumentError, "was not recalled"):
            build_retrieval_selftest_document(
                build_id="build-1",
                model_key=model_contract()["model_key"],
                database_sha256_before=HASH_A,
                database_sha256_after=HASH_A,
                cases=missing,
            )

        duplicate = cases()
        duplicate[1]["query_id"] = duplicate[0]["query_id"]
        with self.assertRaisesRegex(RetrievalDocumentError, "must be unique"):
            build_retrieval_selftest_document(
                build_id="build-1",
                model_key=model_contract()["model_key"],
                database_sha256_before=HASH_A,
                database_sha256_after=HASH_A,
                cases=duplicate,
            )


if __name__ == "__main__":
    unittest.main()
