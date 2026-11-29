from __future__ import annotations

import copy
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch

from scripts.native_video_retrieval_v2 import canonical_sha256
from scripts import search_native_video_retrieval_v2 as search_module
from scripts.search_native_video_retrieval_v2 import (
    RetrievalV2SearchError,
    _segment_conflicts,
    _result_row,
    search_retrieval_v2_readonly,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "native_video_retrieval_v2" / "sqlite"


class SyntheticTextEncoder:
    """Explicit test-only text tower; no model weights are implied."""

    def __init__(self, model_contract: dict[str, object], vector: object):
        self.model_contract = model_contract
        self.vector = vector
        self.calls: list[str] = []

    def encode_text(self, text: str) -> object:
        self.calls.append(text)
        return self.vector


class SearchNativeVideoRetrievalV2MacTests(unittest.TestCase):
    def test_result_uses_validated_segment_status_instead_of_clip_aggregate(self) -> None:
        row = {
            "clip_id": "mixed", "attempt_id": "attempt", "segment_index": 0,
            "start_seconds": 0, "end_seconds": 1, "source_duration": 2,
            "relative_path": "mixed.mp4", "source_sha256": "a" * 64,
            "index_source_sha256": "a" * 64, "sample_plan_sha256": "b" * 64,
            "sample_count": 1, "semantic_status": "needs_review",
            "editing_status": "index_limited",
        }
        coverage = {
            "semantic_status": "unverified", "editing_status": "index_limited",
            "auto_edit_eligible": False, "conflict_count": 0,
            "adjudication_reasons": ["report_completeness"],
        }
        identity = {
            "review_mode": "conflict_review", "contract": {}, "database": {},
            "build": {}, "model": {}, "model_key": "model",
            "contract_sha256": "c" * 64, "retrieval_contract_sha256": "c" * 64,
            "database_sha256": "d" * 64, "database_file": "semantic-index.sqlite",
            "build_id": "build", "index_status": "index_limited",
            "producer_auto_edit": False, "production_ready": True, "test_only": False,
        }
        hit = _result_row(row, similarity=0.2, coverage_segment=coverage, identity=identity, conflicts=[])
        self.assertEqual(hit["semantic_status"], "unverified")
        self.assertEqual(hit["producer_status"]["semantic_status"], "unverified")
        self.assertFalse(hit["auto_edit"])
        self.assertFalse(hit["editing_authorized"])

    def _fixture(self) -> tuple[Path, Path, dict[str, object], object]:
        temporary = Path(self._temporary.name)
        database = temporary / "semantic-index.sqlite"
        contract = temporary / "RETRIEVAL_V2_CONTRACT.json"
        shutil.copyfile(FIXTURE_ROOT / "synthetic-standard.sqlite", database)
        shutil.copyfile(
            FIXTURE_ROOT / "synthetic-standard.contract.json",
            contract,
        )
        payload = json.loads(contract.read_text(encoding="utf-8"))
        with closing(sqlite3.connect(database)) as connection:
            blob = connection.execute(
                "SELECT vector_blob FROM native_video_segment_embeddings"
            ).fetchone()[0]
        vector = struct.unpack("<4e", bytes(blob))
        return database, contract, payload["model"], vector

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self._temporary.cleanup()

    @staticmethod
    def _rehash(payload: dict[str, object]) -> dict[str, object]:
        payload["retrieval_contract_sha256"] = canonical_sha256(
            {
                key: value
                for key, value in payload.items()
                if key != "retrieval_contract_sha256"
            }
        )
        return payload

    @staticmethod
    def _write_json(path: Path, payload: object) -> None:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )

    def test_injected_encoder_ranks_by_cosine_and_returns_bound_recall_metadata(self) -> None:
        database, contract, model, vector = self._fixture()
        before = database.read_bytes()
        encoder = SyntheticTextEncoder(model, vector)

        result = search_retrieval_v2_readonly(
            database,
            contract=contract,
            encoder=encoder,
            query="一条户外道路",
            top_k=1,
        )

        self.assertEqual(encoder.calls, ["一条户外道路"])
        self.assertEqual(result["artifact"], "NATIVE_VIDEO_RETRIEVAL_V2_READONLY_SEARCH")
        self.assertEqual(result["result_count"], 1)
        self.assertFalse(result["production_ready"])
        self.assertTrue(result["test_only"])
        self.assertTrue(result["recall_only"])
        self.assertFalse(result["editing_authorized"])
        self.assertFalse(result["auto_edit"])
        self.assertEqual(result["database_sha256_before"], result["database_sha256_after"])
        self.assertEqual(database.read_bytes(), before)
        self.assertFalse(Path(str(database) + "-wal").exists())
        self.assertFalse(Path(str(database) + "-shm").exists())

        row = result["results"][0]
        self.assertEqual(row["source_time"], {"start_seconds": 0.0, "end_seconds": 1.0})
        self.assertEqual(row["source"]["relative_path"], "fixture-clip")
        self.assertEqual(row["model_key"], model["model_key"])
        self.assertEqual(row["contract_sha256"], result["contract_sha256"])
        self.assertEqual(row["database_sha256"], result["database_sha256"])
        self.assertEqual(row["build_id"], result["build_id"])
        self.assertEqual(row["review_mode"], "standard")
        self.assertEqual(row["producer_status"]["semantic_status"], "machine_reviewed")
        self.assertEqual(row["producer_status"]["editing_status"], "index_ready")
        self.assertTrue(row["producer_status"]["auto_edit_eligible"])
        self.assertEqual(row["conflict_count"], 0)
        self.assertEqual(row["adjudication_reasons"], [])
        self.assertEqual(row["conflicts"], [])
        self.assertTrue(row["recall_only"])
        self.assertFalse(row["editing_authorized"])
        self.assertFalse(row["auto_edit"])
        self.assertFalse(row["production_ready"])
        self.assertTrue(row["test_only"])

    def test_only_winners_expand_conflicts_and_result_metadata(self) -> None:
        # Mock the accepted coverage projection only to count search expansion;
        # this expanded numerical fixture is not a valid producer delivery.
        database, contract, model, vector = self._fixture()
        external = json.loads(contract.read_text())
        accepted = search_module.validate_retrieval_v2_database_readonly(
            database, contract=external, test_only_allow_synthetic_fixture=True)
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            base = dict(next(search_module._candidate_rows(connection, model_key=model["model_key"], build_id=external["build_id"])))
        rows = [{**base, "clip_id": f"fixture-{i}"} for i in range(5)]
        segment = external["coverage"]["segments"][0]
        external["coverage"]["segments"] = [{**segment, "clip_id": value["clip_id"]} for value in rows]
        before = copy.deepcopy(external)
        with patch.object(search_module, "_load_external_contract", return_value=external), \
                patch.object(search_module, "validate_retrieval_v2_database_readonly", return_value=accepted) as validate, \
                patch.object(search_module, "_candidate_rows", return_value=iter(reversed(rows))), \
                patch.object(search_module, "_segment_conflicts", return_value=[]) as details, \
                patch.object(search_module, "_result_row", wraps=search_module._result_row) as payload, \
                patch.object(search_module, "_decode_stored_vector", wraps=search_module._decode_stored_vector) as decode:
            result = search_retrieval_v2_readonly(database, contract=contract, query="fixture",
                                                 encoder=SyntheticTextEncoder(model, vector), top_k=2)
        self.assertEqual(decode.call_count, 5)
        self.assertEqual(details.call_count, 2)
        self.assertEqual(payload.call_count, 2)
        validate.assert_called_once_with(database.resolve(), contract=external, test_only_allow_synthetic_fixture=True)
        self.assertEqual([hit["clip_id"] for hit in result["results"]], ["fixture-0", "fixture-1"])
        self.assertEqual(external, before)
        self.assertFalse(result["production_ready"])
        self.assertEqual(result["database_sha256_before"], result["database_sha256_after"])

    def test_conflict_detail_is_bound_to_segment_chunk_and_contract_count(self) -> None:
        database, _contract, _model, _vector = self._fixture()
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                """
                SELECT s.clip_id, s.attempt_id, s.segment_index, c.chunk_id
                FROM native_video_editing_segments AS s
                JOIN native_video_chunks AS c
                  ON c.clip_id=s.clip_id
                 AND c.attempt_id=s.attempt_id
                 AND c.chunk_index=s.segment_index
                LIMIT 1
                """
            ).fetchone()
            connection.execute(
                """
                INSERT INTO native_video_conflicts(
                    clip_id, attempt_id, chunk_id, conflict_index,
                    kind, field, detail
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    row["clip_id"], row["attempt_id"], row["chunk_id"], 0,
                    "soft", "camera_movement.state", "moving vs static",
                ),
            )
            connection.commit()
            conflicts = _segment_conflicts(
                connection,
                clip_id=row["clip_id"],
                attempt_id=row["attempt_id"],
                segment_index=row["segment_index"],
                expected_count=1,
            )
            self.assertEqual(
                conflicts,
                [{
                    "conflict_index": 0,
                    "kind": "soft",
                    "field": "camera_movement.state",
                    "detail": "moving vs static",
                }],
            )
            with self.assertRaisesRegex(
                RetrievalV2SearchError,
                "count does not match",
            ):
                _segment_conflicts(
                    connection,
                    clip_id=row["clip_id"],
                    attempt_id=row["attempt_id"],
                    segment_index=row["segment_index"],
                    expected_count=0,
                )

    def test_malformed_external_contract_is_rejected_before_query_encoding(self) -> None:
        database, contract, model, vector = self._fixture()
        contract.write_bytes(
            b'{"format":"native-video-retrieval-contract-2",'
            b'"format":"native-video-retrieval-contract-2"}'
        )
        encoder = SyntheticTextEncoder(model, vector)

        with self.assertRaisesRegex(RetrievalV2SearchError, "duplicate JSON key"):
            search_retrieval_v2_readonly(
                database,
                contract=contract,
                encoder=encoder,
                query="road",
            )
        self.assertEqual(encoder.calls, [])

    def test_external_database_hash_mismatch_is_rejected(self) -> None:
        database, contract, model, vector = self._fixture()
        payload = json.loads(contract.read_text(encoding="utf-8"))
        payload["database_sha256"] = "0" * 64
        self._write_json(contract, self._rehash(payload))
        before = database.read_bytes()

        with self.assertRaisesRegex(
            RetrievalV2SearchError,
            "external contract database SHA",
        ):
            search_retrieval_v2_readonly(
                database,
                contract=contract,
                encoder=SyntheticTextEncoder(model, vector),
                query="road",
            )
        self.assertEqual(database.read_bytes(), before)

    def test_sidecar_is_rejected_and_never_created_by_search(self) -> None:
        database, contract, model, vector = self._fixture()
        sidecar = Path(str(database) + "-wal")
        sidecar.write_bytes(b"sentinel")
        with self.assertRaisesRegex(RetrievalV2SearchError, "SQLite sidecars"):
            search_retrieval_v2_readonly(
                database,
                contract=contract,
                encoder=SyntheticTextEncoder(model, vector),
                query="road",
            )
        self.assertEqual(sidecar.read_bytes(), b"sentinel")

    def test_encoder_model_identity_mismatch_is_rejected(self) -> None:
        database, contract, model, vector = self._fixture()
        mismatched = copy.deepcopy(model)
        mismatched.pop("model_key", None)
        mismatched.pop("contract_sha256", None)
        mismatched["model_revision"] = "3" * 40

        with self.assertRaisesRegex(
            RetrievalV2SearchError,
            "encoder model contract does not match",
        ):
            search_retrieval_v2_readonly(
                database,
                contract=contract,
                encoder=SyntheticTextEncoder(mismatched, vector),
                query="road",
            )

    def test_nonfinite_stored_vector_is_rejected_without_mutating_database_again(self) -> None:
        database, contract, model, vector = self._fixture()
        with closing(sqlite3.connect(database)) as connection:
            bad_blob = struct.pack("<4e", math.nan, 0.0, 0.0, 0.0)
            connection.execute(
                """
                UPDATE native_video_segment_embeddings
                SET vector_blob=?, vector_sha256=?
                """,
                (bad_blob, hashlib.sha256(bad_blob).hexdigest()),
            )
            connection.commit()
        payload = json.loads(contract.read_text(encoding="utf-8"))
        payload["database_sha256"] = hashlib.sha256(database.read_bytes()).hexdigest()
        self._write_json(contract, self._rehash(payload))
        before = database.read_bytes()

        with self.assertRaisesRegex(
            RetrievalV2SearchError,
            "vector contains NaN or Inf",
        ):
            search_retrieval_v2_readonly(
                database,
                contract=contract,
                encoder=SyntheticTextEncoder(model, vector),
                query="road",
            )
        self.assertEqual(database.read_bytes(), before)

    def test_nonfinite_query_vector_is_rejected(self) -> None:
        database, contract, model, _vector = self._fixture()
        with self.assertRaisesRegex(RetrievalV2SearchError, "NaN or Inf"):
            search_retrieval_v2_readonly(
                database,
                contract=contract,
                encoder=SyntheticTextEncoder(model, [math.nan] * 4),
                query="road",
            )

    def test_synthetic_fixture_cannot_enter_production_path_or_generic_encoder_fallback(
        self,
    ) -> None:
        database, contract, _model, _vector = self._fixture()
        lock_path = Path(self._temporary.name) / "RETRIEVAL_MODEL_BUNDLE_LOCK.json"
        with patch(
            "scripts.native_video_retrieval_encoder.LocalTransformersVisionTextEncoder.from_bundle_lock"
        ) as loader:
            with self.assertRaisesRegex(
                RetrievalV2SearchError,
                "exact approved SigLIP2 model contract",
            ):
                search_retrieval_v2_readonly(
                    database,
                    contract=contract,
                    model_bundle_lock=lock_path,
                    query="road",
                )
        loader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
