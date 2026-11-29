from __future__ import annotations

from contextlib import closing, redirect_stderr
import hashlib
import json
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import scripts.search_native_video_retrieval as search_module
from scripts.build_native_video_retrieval_index import (
    build_retrieval_index_copy,
    deterministic_fake_vector,
    fake_model_contract,
)
from scripts.native_video_migrations import sha256_file
from scripts.native_video_retrieval_contract import (
    build_receipt_sha256,
    canonical_sha256,
    decode_float16_le,
    freeze_model_contract,
)
from scripts.native_video_retrieval_documents import (
    build_retrieval_contract_document,
)
from scripts.search_native_video_retrieval import (
    RetrievalSearchError,
    main as search_main,
    search_retrieval_index_readonly,
)
from tests import test_native_video_retrieval_index as retrieval_test_support


class FakeTextEncoder:
    def __init__(self, contract: dict[str, object], vector: object):
        self.model_contract = contract
        self.vector = vector
        self.calls: list[str] = []

    def encode_text(self, text: str):
        self.calls.append(text)
        if text == "too long":
            raise ValueError("query exceeds model token limit")
        return self.vector


class RetrievalSearchTests(unittest.TestCase):
    def make_accepted_fixture(
        self,
        directory: Path,
        *,
        model: dict[str, object] | None = None,
    ) -> tuple[Path, Path, dict[str, object], dict[str, object]]:
        helper = retrieval_test_support.NativeVideoRetrievalBuilderTests(
            "test_source_and_output_must_differ"
        )
        source = helper.make_source(directory)
        database = directory / "accepted-retrieval.sqlite"
        if model is None:
            model = freeze_model_contract(
                {
                    "model_id": "fixture/multilingual-vision-text",
                    "model_revision": "0123456789abcdef0123456789abcdef01234567",
                    "processor_sha256": "a" * 64,
                    "embedding_dim": 8,
                }
            )
        summary = build_retrieval_index_copy(
            source,
            database,
            model_contract=model,
            vector_provider=deterministic_fake_vector,
            production_vectors=False,
        )
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM native_video_retrieval_builds"
            ).fetchone()
            candidate = dict(row)
            candidate["status"] = "accepted"
            validation = json.loads(candidate["validation_json"])
            validation.update(
                {
                    "accepted": True,
                    "fake_vectors": False,
                    "non_production": False,
                    "pixel_replay_verified": True,
                    "production_vectors": True,
                    "structural_pass": True,
                }
            )
            candidate["validation_json"] = json.dumps(
                validation,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            receipt = build_receipt_sha256(candidate)
            connection.execute(
                """
                UPDATE native_video_retrieval_builds
                SET status='accepted',validation_json=?,receipt_sha256=?
                WHERE build_id=?
                """,
                (candidate["validation_json"], receipt, row["build_id"]),
            )
            connection.commit()
        contract = build_retrieval_contract_document(
            base_database_sha256=sha256_file(source),
            build_id=str(summary["build_id"]),
            model_contract=model,
        )
        return source, database, model, contract

    @staticmethod
    def first_vector(database: Path) -> np.ndarray:
        with closing(sqlite3.connect(database)) as connection:
            blob = connection.execute(
                """
                SELECT vector_blob FROM native_video_segment_embeddings
                ORDER BY clip_id,attempt_id,segment_index LIMIT 1
                """
            ).fetchone()[0]
        return np.asarray(decode_float16_le(bytes(blob)), dtype=np.float32)

    def test_search_is_readonly_deterministic_and_returns_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            encoder = FakeTextEncoder(model, self.first_vector(database))
            before = sha256_file(database)
            first = search_retrieval_index_readonly(
                database,
                contract=contract,
                encoder=encoder,
                query="street",
                top_k=2,
            )
            second = search_retrieval_index_readonly(
                database,
                contract=contract,
                encoder=encoder,
                query="street",
                top_k=2,
            )
            self.assertEqual(first["results"], second["results"])
            self.assertEqual(first["results"][0]["segment_index"], 0)
            self.assertEqual(first["query_text_sha256"], hashlib.sha256(b"street").hexdigest())
            self.assertEqual(first["database_sha256_before"], before)
            self.assertEqual(first["database_sha256_after"], before)
            self.assertEqual(sha256_file(database), before)
            self.assertFalse(any(Path(str(database) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")))

    def test_cosine_ties_use_frozen_identity_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            with closing(sqlite3.connect(database)) as connection:
                first = connection.execute(
                    """
                    SELECT vector_blob,vector_sha256
                    FROM native_video_segment_embeddings
                    ORDER BY clip_id,attempt_id,segment_index LIMIT 1
                    """
                ).fetchone()
                connection.execute(
                    """
                    UPDATE native_video_segment_embeddings
                    SET vector_blob=?,vector_sha256=?
                    """,
                    first,
                )
                connection.commit()
            encoder = FakeTextEncoder(model, self.first_vector(database))
            result = search_retrieval_index_readonly(
                database,
                contract=contract,
                encoder=encoder,
                query="street",
                top_k=2,
            )
            identities = [
                (row["clip_id"], row["attempt_id"], row["segment_index"])
                for row in result["results"]
            ]
            self.assertEqual(identities, sorted(identities))
            self.assertAlmostEqual(
                result["results"][0]["similarity"],
                result["results"][1]["similarity"],
                places=12,
            )

    def test_rejects_empty_long_bad_dimension_nan_and_contract_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            good = self.first_vector(database)
            for query, vector, pattern in (
                (" ", good, "non-whitespace"),
                ("too long", good, "token limit"),
                ("query", [1.0], "dimension"),
                ("query", [float("nan")] * 8, "NaN or Inf"),
                ("query", [0.0] * 8, "non-zero"),
                ("query", np.ones(8, dtype=np.complex64) * (1 + 1j), "complex"),
            ):
                with self.subTest(pattern=pattern):
                    with self.assertRaisesRegex(RetrievalSearchError, pattern):
                        search_retrieval_index_readonly(
                            database,
                            contract=contract,
                            encoder=FakeTextEncoder(model, vector),
                            query=query,
                        )
            mismatch = dict(model)
            mismatch["model_revision"] = "other-revision"
            mismatch.pop("model_key")
            mismatch.pop("contract_sha256")
            mismatch.pop("contract_json")
            with self.assertRaisesRegex(RetrievalSearchError, "does not match"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(mismatch, good),
                    query="query",
                )

    def test_rejects_bad_blob_stale_and_technical_embeddings(self) -> None:
        for mutation, pattern in (
            (
                "UPDATE native_video_segment_embeddings "
                f"SET vector_sha256='{'0' * 64}' WHERE segment_index=0",
                "vector_sha256 mismatch",
            ),
            (
                "UPDATE native_video_editing_indexes SET is_current=0 WHERE clip_id='current-clip'",
                "stale or non-current",
            ),
            (
                "UPDATE native_video_editing_indexes SET editing_status='technical_failure' WHERE clip_id='current-clip'",
                "technical_failure embedding",
            ),
        ):
            with self.subTest(pattern=pattern), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                _source, database, model, contract = self.make_accepted_fixture(root)
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute(mutation)
                    connection.commit()
                with self.assertRaisesRegex(RetrievalSearchError, pattern):
                    search_retrieval_index_readonly(
                        database,
                        contract=contract,
                        encoder=FakeTextEncoder(model, self.first_vector(database)),
                        query="query",
                    )

    def test_rejects_external_contract_tamper_and_database_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            tampered = {**contract, "build_id": "other"}
            with self.assertRaisesRegex(ValueError, "content SHA mismatch"):
                search_retrieval_index_readonly(
                    database,
                    contract=tampered,
                    encoder=FakeTextEncoder(model, self.first_vector(database)),
                    query="query",
                )
            wrong_base = build_retrieval_contract_document(
                base_database_sha256="f" * 64,
                build_id=str(contract["build_id"]),
                model_contract=model,
            )
            with self.assertRaisesRegex(RetrievalSearchError, "base database SHA"):
                search_retrieval_index_readonly(
                    database,
                    contract=wrong_base,
                    encoder=FakeTextEncoder(model, self.first_vector(database)),
                    query="query",
                )
            vector = self.first_vector(database)
            sidecar = Path(str(database) + "-wal")
            sidecar.write_bytes(b"not closed")
            with self.assertRaisesRegex(RetrievalSearchError, "no SQLite sidecars"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(model, vector),
                    query="query",
                )
            sidecar.unlink()
            original_reparse = search_module._is_reparse_path

            def mark_broken_sidecar(path):
                return path == sidecar or original_reparse(path)

            with patch.object(
                search_module,
                "_is_reparse_path",
                side_effect=mark_broken_sidecar,
            ), self.assertRaisesRegex(RetrievalSearchError, "no SQLite sidecars"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(model, vector),
                    query="query",
                )

    def test_rejects_duplicate_validation_key_even_with_lax_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            good_vector = self.first_vector(database)
            with closing(sqlite3.connect(database)) as connection:
                connection.row_factory = sqlite3.Row
                row = connection.execute(
                    "SELECT * FROM native_video_retrieval_builds"
                ).fetchone()
                duplicate = '{"accepted":false,' + str(row["validation_json"])[1:]
                lax_payload = dict(row)
                lax_payload.pop("receipt_sha256")
                lax_payload["validation_json"] = json.loads(duplicate)
                lax_receipt = canonical_sha256(lax_payload)
                connection.execute(
                    """
                    UPDATE native_video_retrieval_builds
                    SET validation_json=?,receipt_sha256=?
                    """,
                    (duplicate, lax_receipt),
                )
                connection.commit()
            with self.assertRaisesRegex(RetrievalSearchError, "receipt SHA-256"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(model, good_vector),
                    query="query",
                )

    def test_rejects_phase_one_fake_model_and_boolean_numeric_gates(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fake = fake_model_contract(8)
            _source, database, _model, contract = self.make_accepted_fixture(
                root,
                model=fake,
            )
            with self.assertRaisesRegex(RetrievalSearchError, "fake-vector"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(fake, self.first_vector(database)),
                    query="query",
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            good_vector = self.first_vector(database)
            with closing(sqlite3.connect(database)) as connection:
                connection.row_factory = sqlite3.Row
                row = connection.execute(
                    "SELECT * FROM native_video_retrieval_builds"
                ).fetchone()
                candidate = dict(row)
                validation = json.loads(candidate["validation_json"])
                for key in (
                    "automatic_verified_count",
                    "foreign_key_errors",
                    "source_video_mismatch_count",
                    "stale_embedding_count",
                    "technical_failure_embedding_count",
                    "vector_validation_errors",
                ):
                    validation[key] = False
                candidate["validation_json"] = json.dumps(
                    validation,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                candidate["receipt_sha256"] = build_receipt_sha256(candidate)
                connection.execute(
                    """
                    UPDATE native_video_retrieval_builds
                    SET validation_json=?,receipt_sha256=?
                    """,
                    (
                        candidate["validation_json"],
                        candidate["receipt_sha256"],
                    ),
                )
                connection.commit()
            with self.assertRaisesRegex(RetrievalSearchError, "validation gates"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(model, good_vector),
                    query="query",
                )

    def test_rejects_current_base_or_parsed_output_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            good_vector = self.first_vector(database)
            with closing(sqlite3.connect(database)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_runs
                    SET parsed_output_json='{"tampered":true}'
                    WHERE run_id=(SELECT run_id FROM native_video_runs LIMIT 1)
                    """
                )
                connection.commit()
            with self.assertRaisesRegex(RetrievalSearchError, "parsed-output SHA"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(model, good_vector),
                    query="query",
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, model, contract = self.make_accepted_fixture(root)
            good_vector = self.first_vector(database)
            with closing(sqlite3.connect(database)) as connection:
                connection.row_factory = sqlite3.Row
                clip_id = str(
                    connection.execute(
                        """
                        SELECT clip_id FROM native_video_editing_indexes
                        WHERE is_current=1 ORDER BY clip_id LIMIT 1
                        """
                    ).fetchone()[0]
                )
                connection.execute(
                    "UPDATE native_video_editing_indexes SET is_current=0 WHERE clip_id=?",
                    (clip_id,),
                )
                connection.execute(
                    "DELETE FROM native_video_segment_embeddings WHERE clip_id=?",
                    (clip_id,),
                )
                remaining = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_segment_embeddings"
                    ).fetchone()[0]
                )
                row = connection.execute(
                    "SELECT * FROM native_video_retrieval_builds"
                ).fetchone()
                candidate = dict(row)
                candidate["expected_segment_count"] = remaining
                candidate["embedded_segment_count"] = remaining
                candidate["receipt_sha256"] = build_receipt_sha256(candidate)
                connection.execute(
                    """
                    UPDATE native_video_retrieval_builds
                    SET expected_segment_count=?,embedded_segment_count=?,receipt_sha256=?
                    """,
                    (
                        remaining,
                        remaining,
                        candidate["receipt_sha256"],
                    ),
                )
                connection.commit()
            with self.assertRaisesRegex(RetrievalSearchError, "base content SHA"):
                search_retrieval_index_readonly(
                    database,
                    contract=contract,
                    encoder=FakeTextEncoder(model, good_vector),
                    query="query",
                )

    def test_cli_rejects_output_json_database_collision_before_loading_model(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, _model, _contract = self.make_accepted_fixture(root)
            before = sha256_file(database)
            argv = [
                "search_native_video_retrieval.py",
                str(database),
                "--contract",
                str(root / "missing-contract.json"),
                "--model-bundle-lock",
                str(root / "missing-lock.json"),
                "--device",
                "cpu",
                "--expected-bundle-sha256",
                "a" * 64,
                "--query",
                "query",
                "--output-json",
                str(database),
            ]
            stderr = io.StringIO()
            with patch.object(sys, "argv", argv), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    search_main()
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("must differ", stderr.getvalue())
            self.assertEqual(sha256_file(database), before)

    def test_cli_rejects_input_collision_and_existing_output_before_model_load(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _source, database, _model, _contract = self.make_accepted_fixture(root)
            inputs = root / "inputs"
            bundle = root / "bundle"
            inputs.mkdir()
            bundle.mkdir()
            contract = inputs / "contract.json"
            contract.write_text("contract-sentinel", encoding="utf-8")
            lock = bundle / "lock.json"
            lock.write_text("lock-sentinel", encoding="utf-8")
            unrelated = root / "already-exists.json"
            unrelated.write_text("output-sentinel", encoding="utf-8")
            for output, marker in (
                (contract, "contract-sentinel"),
                (lock, "lock-sentinel"),
                (unrelated, "output-sentinel"),
            ):
                argv = [
                    "search_native_video_retrieval.py",
                    str(database),
                    "--contract",
                    str(contract),
                    "--model-bundle-lock",
                    str(lock),
                    "--expected-bundle-sha256",
                    "a" * 64,
                    "--device",
                    "cpu",
                    "--query",
                    "query",
                    "--output-json",
                    str(output),
                ]
                with (
                    patch.object(sys, "argv", argv),
                    patch(
                        "scripts.search_native_video_retrieval._load_local_encoder"
                    ) as loader,
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit),
                ):
                    search_main()
                loader.assert_not_called()
                self.assertEqual(output.read_text(encoding="utf-8"), marker)


if __name__ == "__main__":
    unittest.main()
