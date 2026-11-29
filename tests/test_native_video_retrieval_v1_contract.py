from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import unittest

from scripts.native_video_retrieval_v1_validate import (
    EXPECTED_COLUMNS,
    MODEL_FIELDS,
    RetrievalValidationError,
    _build_receipt_payload,
    base_content_sha256,
    canonical_json_bytes,
    canonical_sha256,
    parsed_outputs_sha256,
    validate_retrieval_database,
    validate_retrieval_selftest,
)
from scripts.native_video_v9_readonly import sha256_file
from scripts.native_video_v9_import import import_delivery, verify_delivery


ROOT = Path(__file__).resolve().parents[1]
SOURCE_DATABASE = (
    ROOT
    / "semantic_databases"
    / "native-video-v9-r2-dji_001"
    / "semantic-index-v9-r2-editing.sqlite"
)
DDL = ROOT / "docs" / "native-video-v9-r2" / "RETRIEVAL_V1_SCHEMA.sql"
CONTRACT_SCHEMA = ROOT / "contracts" / "retrieval_contract.schema.json"
SELFTEST_SCHEMA = ROOT / "contracts" / "retrieval_selftest.schema.json"
PROMPT = ROOT / "WINDOWS_CLIP_RETRIEVAL_V1_PROMPT_20260730.md"


class RetrievalV1Fixture:
    def __init__(self, root: Path):
        self.root = root
        self.source = root / "source.sqlite"
        self.database = root / "retrieval.sqlite"
        self.contract_path = root / "RETRIEVAL_CONTRACT.json"
        self.selftest_path = root / "RETRIEVAL_SELFTEST.json"
        shutil.copyfile(SOURCE_DATABASE, self.source)
        shutil.copyfile(SOURCE_DATABASE, self.database)
        self.source_sha = sha256_file(self.source)
        self.build_id = "retrieval-build-test-1"
        self.created_at = "2026-08-10T00:00:00Z"
        self.finished_at = "2026-08-10T00:01:00Z"
        self.model_contract = {
            "model_id": "test/multilingual-vision-text",
            "model_revision": "0123456789abcdef",
            "processor_sha256": "a" * 64,
            "embedding_dim": 4,
            "dtype": "float16-le",
            "pooling": "frame_l2_mean_then_l2",
            "l2_normalized": True,
            "language_profile": "zh-en",
            "similarity": "cosine",
        }
        self.model_key = canonical_sha256(self.model_contract)
        self.vector = struct.pack("<4e", 0.5, 0.5, 0.5, 0.5)
        self._build_database()
        self._write_contract()
        self._write_selftest()

    def _build_database(self) -> None:
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(DDL.read_text(encoding="utf-8"))
        base_sha = base_content_sha256(connection)
        parsed_sha = parsed_outputs_sha256(connection)
        run_count = int(
            connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        )
        connection.execute(
            """
            INSERT INTO native_video_retrieval_models VALUES
            (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                self.model_key,
                self.model_contract["model_id"],
                self.model_contract["model_revision"],
                self.model_contract["processor_sha256"],
                self.model_contract["embedding_dim"],
                self.model_contract["dtype"],
                self.model_contract["pooling"],
                1,
                self.model_contract["language_profile"],
                self.model_contract["similarity"],
                canonical_json_bytes(self.model_contract).decode("utf-8"),
                self.model_key,
                self.created_at,
            ),
        )
        expected_rows = connection.execute(
            """
            SELECT s.clip_id, s.attempt_id, s.segment_index, s.provenance_json,
                   i.source_sha256
            FROM native_video_editing_segments AS s
            JOIN native_video_editing_indexes AS i
              ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
            WHERE i.is_current=1 AND i.editing_status!='technical_failure'
            ORDER BY s.clip_id, s.attempt_id, s.segment_index
            """
        ).fetchall()
        validation = {
            "automatic_verified_count": 0,
            "foreign_key_errors": 0,
            "integrity_check": "ok",
            "source_video_mismatch_count": 0,
            "stale_embedding_count": 0,
            "technical_failure_embedding_count": 0,
            "vector_validation_errors": 0,
        }
        connection.execute(
            """
            INSERT INTO native_video_retrieval_builds VALUES
            (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                self.build_id,
                "native-video-retrieval-contract-1",
                self.source_sha,
                self.source_sha,
                base_sha,
                base_sha,
                self.model_key,
                self.model_key,
                len(expected_rows),
                0,
                0,
                run_count,
                run_count,
                parsed_sha,
                parsed_sha,
                "{}",
                "building",
                None,
                self.created_at,
                None,
            ),
        )
        vector_sha = hashlib.sha256(self.vector).hexdigest()
        for row in expected_rows:
            chunk_id = json.loads(row["provenance_json"])["chunk_id"]
            bindings = connection.execute(
                """
                SELECT DISTINCT sample_plan_sha256, sample_count
                FROM native_video_runs
                WHERE chunk_id=? AND sample_plan_sha256 IS NOT NULL
                """,
                (chunk_id,),
            ).fetchall()
            self._assert_one_binding(bindings, chunk_id)
            connection.execute(
                """
                INSERT INTO native_video_segment_embeddings VALUES
                (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row["clip_id"],
                    row["attempt_id"],
                    row["segment_index"],
                    self.model_key,
                    self.build_id,
                    row["source_sha256"],
                    bindings[0]["sample_plan_sha256"],
                    bindings[0]["sample_count"],
                    self.vector,
                    vector_sha,
                    self.created_at,
                ),
            )
        connection.execute(
            """
            UPDATE native_video_retrieval_builds
            SET embedded_segment_count=?, validation_json=?, finished_at=?
            WHERE build_id=?
            """,
            (
                len(expected_rows),
                canonical_json_bytes(validation).decode("utf-8"),
                self.finished_at,
                self.build_id,
            ),
        )
        row = connection.execute(
            "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
            (self.build_id,),
        ).fetchone()
        receipt_payload = _build_receipt_payload(
            row, EXPECTED_COLUMNS["native_video_retrieval_builds"]
        )
        receipt_payload["status"] = "accepted"
        receipt = canonical_sha256(receipt_payload)
        connection.execute(
            """
            UPDATE native_video_retrieval_builds
            SET status='accepted', receipt_sha256=?
            WHERE build_id=?
            """,
            (receipt, self.build_id),
        )
        connection.commit()
        connection.close()

    @staticmethod
    def _assert_one_binding(rows: list[sqlite3.Row], chunk_id: str) -> None:
        if len(rows) != 1:
            raise AssertionError(f"fixture chunk {chunk_id} lacks one sample binding")

    def _write_contract(self) -> None:
        model = {
            "model_key": self.model_key,
            **self.model_contract,
            "contract_sha256": self.model_key,
        }
        payload = {
            "schema_version": 1,
            "format": "native-video-retrieval-contract-1",
            "base_database_contract": "native-video-v9-r2",
            "base_database_sha256": self.source_sha,
            "database_file": "semantic-index.sqlite",
            "build_id": self.build_id,
            "model": model,
        }
        payload["retrieval_contract_sha256"] = canonical_sha256(payload)
        self.contract_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _write_selftest(self) -> None:
        connection = sqlite3.connect(self.database)
        identity = connection.execute(
            """
            SELECT clip_id, attempt_id, segment_index
            FROM native_video_segment_embeddings
            ORDER BY clip_id, attempt_id, segment_index
            LIMIT 1
            """
        ).fetchone()
        connection.close()
        target = {
            "clip_id": identity[0],
            "attempt_id": identity[1],
            "segment_index": identity[2],
        }
        result = {"rank": 1, **target, "similarity": 0.75}
        database_sha = sha256_file(self.database)
        payload = {
            "schema_version": 1,
            "format": "native-video-retrieval-selftest-1",
            "build_id": self.build_id,
            "model_key": self.model_key,
            "database_sha256_before": database_sha,
            "database_sha256_after": database_sha,
            "status": "accepted",
            "cases": [
                {
                    "query_id": "canary-en",
                    "language": "en",
                    "query_text_sha256": hashlib.sha256(b"street").hexdigest(),
                    "expected_segment": target,
                    "results": [result],
                    "passed": True,
                },
                {
                    "query_id": "canary-zh",
                    "language": "zh",
                    "query_text_sha256": hashlib.sha256("街道".encode()).hexdigest(),
                    "expected_segment": target,
                    "results": [result],
                    "passed": True,
                },
            ],
        }
        payload["selftest_sha256"] = canonical_sha256(payload)
        self.selftest_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def refresh_build_receipt(self, connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
            (self.build_id,),
        ).fetchone()
        receipt = canonical_sha256(
            _build_receipt_payload(
                row, EXPECTED_COLUMNS["native_video_retrieval_builds"]
            )
        )
        connection.execute(
            "UPDATE native_video_retrieval_builds SET receipt_sha256=? WHERE build_id=?",
            (receipt, self.build_id),
        )

    def make_delivery(self) -> Path:
        delivery = self.root / "delivery"
        delivery.mkdir()
        shutil.copyfile(self.database, delivery / "semantic-index.sqlite")
        shutil.copyfile(self.contract_path, delivery / "RETRIEVAL_CONTRACT.json")
        shutil.copyfile(self.selftest_path, delivery / "RETRIEVAL_SELFTEST.json")
        shutil.copyfile(
            DDL,
            delivery / "RETRIEVAL_V1_SCHEMA.sql",
        )
        shutil.copyfile(
            ROOT / "docs" / "native-video-v9-r2" / "RETRIEVAL_V1_FROZEN_CONTRACT.md",
            delivery / "RETRIEVAL_V1_FROZEN_CONTRACT.md",
        )
        (delivery / "DATABASE_SCHEMA.sql").write_text(
            (ROOT / "docs" / "native-video-v9-r2" / "DATABASE_SCHEMA.sql").read_text(
                encoding="utf-8"
            )
            + "\n"
            + DDL.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        shutil.copyfile(
            ROOT / "docs" / "native-video-v9-r2" / "DATABASE_DICTIONARY.md",
            delivery / "DATABASE_DICTIONARY.md",
        )
        database_sha = sha256_file(delivery / "semantic-index.sqlite")
        (delivery / "DELIVERY_LOCK.json").write_text(
            json.dumps(
                {
                    "database_sha256": database_sha,
                    "delivery_version": 2,
                    "immutable_delivery": True,
                    "project_id": "retrieval-test",
                }
            ),
            encoding="utf-8",
        )
        (delivery / "FINAL_ACCEPTANCE_SUMMARY.json").write_text(
            json.dumps({"database_sha256": database_sha, "passed": True}),
            encoding="utf-8",
        )
        files = []
        for path in sorted(delivery.iterdir()):
            if path.is_file():
                files.append(
                    {
                        "path": path.name,
                        "bytes": path.stat().st_size,
                        "sha256": sha256_file(path),
                    }
                )
        (delivery / "IMPORT_MANIFEST.json").write_text(
            json.dumps(
                {
                    "database_file": "semantic-index.sqlite",
                    "database_sha256": database_sha,
                    "delivery_version": 2,
                    "files": files,
                    "project_id": "retrieval-test",
                    "project_name": "Retrieval Test",
                }
            ),
            encoding="utf-8",
        )
        checksum_paths = sorted(delivery.iterdir())
        (delivery / "CHECKSUMS.sha256").write_text(
            "".join(
                f"{sha256_file(path)}  {path.name}\n"
                for path in checksum_paths
                if path.name != "CHECKSUMS.sha256"
            ),
            encoding="utf-8",
        )
        return delivery


class NativeVideoRetrievalV1ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        if not SOURCE_DATABASE.is_file():
            self.skipTest("private native-video v9-r2 integration database is not present")
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.fixture = RetrievalV1Fixture(self.root)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def validate(self) -> dict:
        return validate_retrieval_database(
            self.fixture.database,
            source_database=self.fixture.source,
            contract_path=self.fixture.contract_path,
            schema_path=CONTRACT_SCHEMA,
        )

    def test_frozen_contract_accepts_complete_additive_delivery(self):
        source_before = self.fixture.source.read_bytes()
        result = self.validate()
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["expected_segment_count"], 32)
        self.assertEqual(result["embedded_segment_count"], 32)
        self.assertEqual(result["dtype"], "float16-le")
        self.assertEqual(self.fixture.source.read_bytes(), source_before)

    def test_exact_schema_has_no_self_referential_output_database_sha(self):
        connection = sqlite3.connect(self.fixture.database)
        columns = tuple(
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(native_video_retrieval_builds)"
            )
        )
        connection.close()
        self.assertEqual(
            columns,
            EXPECTED_COLUMNS["native_video_retrieval_builds"],
        )
        self.assertNotIn("output_database_sha256", columns)

    def test_vector_hash_mismatch_is_rejected(self):
        connection = sqlite3.connect(self.fixture.database)
        connection.execute(
            "UPDATE native_video_segment_embeddings SET vector_blob=? WHERE rowid=(SELECT min(rowid) FROM native_video_segment_embeddings)",
            (struct.pack("<4e", 1.0, 0.0, 0.0, 0.0),),
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RetrievalValidationError, "vector BLOB SHA"):
            self.validate()

    def test_partial_segment_coverage_is_rejected(self):
        connection = sqlite3.connect(self.fixture.database)
        connection.execute(
            "DELETE FROM native_video_segment_embeddings WHERE rowid=(SELECT min(rowid) FROM native_video_segment_embeddings)"
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RetrievalValidationError, "exactly cover"):
            self.validate()

    def test_base_table_mutation_is_rejected_even_when_sqlite_is_valid(self):
        connection = sqlite3.connect(self.fixture.database)
        connection.execute(
            "UPDATE native_video_attempts SET backend_version=backend_version || '-changed' WHERE rowid=(SELECT min(rowid) FROM native_video_attempts)"
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RetrievalValidationError, "receipts do not match"):
            self.validate()

    def test_model_contract_mirror_mismatch_is_rejected(self):
        connection = sqlite3.connect(self.fixture.database)
        connection.execute(
            "UPDATE native_video_retrieval_models SET model_revision='changed'"
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RetrievalValidationError, "does not mirror"):
            self.validate()

    def test_external_contract_content_hash_is_enforced(self):
        payload = json.loads(self.fixture.contract_path.read_text(encoding="utf-8"))
        payload["database_file"] = "other.sqlite"
        self.fixture.contract_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(RetrievalValidationError):
            self.validate()

    def test_selftest_contract_accepts_bilingual_read_only_canaries(self):
        payload = validate_retrieval_selftest(
            self.fixture.selftest_path,
            database_sha256=sha256_file(self.fixture.database),
            build_id=self.fixture.build_id,
            model_key=self.fixture.model_key,
            schema_path=SELFTEST_SCHEMA,
        )
        self.assertEqual({case["language"] for case in payload["cases"]}, {"zh", "en"})

    def test_selftest_database_binding_is_enforced(self):
        with self.assertRaisesRegex(RetrievalValidationError, "database"):
            validate_retrieval_selftest(
                self.fixture.selftest_path,
                database_sha256="f" * 64,
                build_id=self.fixture.build_id,
                model_key=self.fixture.model_key,
                schema_path=SELFTEST_SCHEMA,
            )

    def test_prompt_routes_windows_to_frozen_authority(self):
        text = PROMPT.read_text(encoding="utf-8")
        self.assertIn("RETRIEVAL_V1_FROZEN_CONTRACT.md", text)
        self.assertIn("RETRIEVAL_V1_SCHEMA.sql", text)
        self.assertIn("不得写回 SQLite 自身", text)

    def test_model_contract_is_exactly_the_nine_frozen_fields(self):
        self.assertEqual(set(self.fixture.model_contract), set(MODEL_FIELDS))
        altered = copy.deepcopy(self.fixture.model_contract)
        altered["future_breaking_field"] = True
        self.assertNotEqual(canonical_sha256(altered), self.fixture.model_key)

    def test_mac_importer_strictly_accepts_retrieval_v1_delivery(self):
        delivery = self.fixture.make_delivery()
        result = verify_delivery(delivery)
        self.assertEqual(
            result["retrieval_contract_version"],
            "native-video-retrieval-contract-1",
        )
        self.assertEqual(result["retrieval_model_key"], self.fixture.model_key)
        self.assertEqual(result["retrieval_embedded_segment_count"], 32)

    def test_import_activation_preserves_retrieval_binding(self):
        delivery = self.fixture.make_delivery()
        destination = self.root / "installed"
        active = self.root / "active.json"
        result = import_delivery(
            delivery,
            destination,
            active_config=active,
            activate=True,
        )
        active_payload = json.loads(active.read_text(encoding="utf-8"))
        self.assertEqual(result["retrieval_model_key"], self.fixture.model_key)
        self.assertEqual(active_payload["retrieval_model_key"], self.fixture.model_key)
        self.assertEqual(
            Path(result["database_path"]).stat().st_mode & 0o777,
            0o444,
        )


if __name__ == "__main__":
    unittest.main()
