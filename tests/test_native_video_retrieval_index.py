from __future__ import annotations

from contextlib import closing, redirect_stderr
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.build_native_video_retrieval_index import (
    _write_text_exclusive,
    audit_retrieval_index,
    build_retrieval_index_copy,
    deterministic_fake_vector,
    fake_model_contract,
    main as retrieval_cli_main,
)
from scripts.native_video_migrations import sha256_file
from scripts.native_video_editing_contract import EDITING_POLICY_VERSION
from scripts.native_video_editing_policy import editing_policy_sha256
from scripts.native_video_retrieval_contract import (
    BASE_TABLES,
    EXPECTED_RETRIEVAL_COLUMNS,
    MODEL_CONTRACT_FIELDS,
    RETRIEVAL_CONTRACT_VERSION,
    RETRIEVAL_INDEX_COLUMNS,
    RETRIEVAL_INDEX_NAME,
    RETRIEVAL_SCHEMA_VERSION,
    RetrievalContractError,
    base_content_sha256,
    build_receipt_sha256,
    canonical_json,
    encode_float16_le,
    freeze_model_contract,
    migrate_retrieval_schema,
    parsed_outputs_sha256,
    validate_vector_blob,
    vector_sha256,
)
from scripts.native_video_store import create_schema


HASH_A = "a" * 64
HASH_B = "b" * 64
NOW = "2026-07-30T00:00:00+00:00"

MODEL_COLUMNS = (
    "model_key", "model_id", "model_revision", "processor_sha256",
    "embedding_dim", "dtype", "pooling", "l2_normalized",
    "language_profile", "similarity", "contract_json",
    "contract_sha256", "created_at",
)
BUILD_COLUMNS = (
    "build_id", "contract_version", "source_database_sha256_before",
    "source_database_sha256_after", "base_content_sha256_before",
    "base_content_sha256_after", "model_key", "model_contract_sha256",
    "expected_segment_count", "embedded_segment_count",
    "failed_segment_count", "model_run_count_before",
    "model_run_count_after", "parsed_outputs_sha256_before",
    "parsed_outputs_sha256_after", "validation_json", "status",
    "receipt_sha256", "created_at", "finished_at",
)
EMBEDDING_COLUMNS = (
    "clip_id", "attempt_id", "segment_index", "model_key", "build_id",
    "source_sha256", "sample_plan_sha256", "sample_count", "vector_blob",
    "vector_sha256", "created_at",
)
FROZEN_VALIDATION_KEYS = {
    "automatic_verified_count",
    "foreign_key_errors",
    "integrity_check",
    "source_video_mismatch_count",
    "stale_embedding_count",
    "technical_failure_embedding_count",
    "vector_validation_errors",
}


class NativeVideoRetrievalContractTests(unittest.TestCase):
    def test_valid_float16_vector(self):
        blob = encode_float16_le([1.0, 0.0, 0.0, 0.0])
        self.assertEqual(
            validate_vector_blob(
                blob,
                embedding_dim=4,
                expected_sha256=vector_sha256(blob),
            ),
            [],
        )

    def test_rejects_wrong_dimension_and_hash(self):
        blob = encode_float16_le([1.0, 0.0])
        errors = validate_vector_blob(
            blob,
            embedding_dim=4,
            expected_sha256="0" * 64,
        )
        self.assertIn("vector_blob length mismatch", errors[0])
        errors = validate_vector_blob(
            blob,
            embedding_dim=2,
            expected_sha256="0" * 64,
        )
        self.assertIn("vector_sha256 mismatch", errors)

    def test_rejects_nan_inf_and_zero(self):
        for values in (
            [math.nan, 0.0],
            [math.inf, 0.0],
            [0.0, 0.0],
        ):
            blob = encode_float16_le(values)
            errors = validate_vector_blob(
                blob,
                embedding_dim=2,
                expected_sha256=vector_sha256(blob),
            )
            self.assertTrue(errors)

    def test_rejects_supplied_model_contract_hash_mismatch(self):
        contract = fake_model_contract(8)
        contract["contract_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "contract_sha256 mismatch"):
            freeze_model_contract(contract)

    def test_model_contract_is_exactly_nine_keys_and_canonical_hash(self):
        contract = fake_model_contract(8)
        payload = json.loads(contract["contract_json"])
        expected_fields = {
            "model_id", "model_revision", "processor_sha256",
            "embedding_dim", "dtype", "pooling", "l2_normalized",
            "language_profile", "similarity",
        }
        self.assertEqual(set(MODEL_CONTRACT_FIELDS), expected_fields)
        self.assertEqual(set(payload), expected_fields)
        self.assertEqual(contract["contract_json"], canonical_json(payload))
        expected_hash = hashlib.sha256(
            contract["contract_json"].encode("utf-8")
        ).hexdigest()
        self.assertEqual(contract["model_key"], expected_hash)
        self.assertEqual(contract["contract_sha256"], expected_hash)

    def test_model_contract_rejects_unknown_keys_and_bad_model_key(self):
        payload = json.loads(fake_model_contract(8)["contract_json"])
        with self.assertRaisesRegex(ValueError, "unexpected model contract fields"):
            freeze_model_contract({**payload, "future_breaking_field": True})
        with self.assertRaisesRegex(ValueError, "model_key must equal"):
            freeze_model_contract({**payload, "model_key": "0" * 64})

    def test_float16_encoding_is_little_endian_and_norm_is_enforced(self):
        blob = encode_float16_le([1.0, -0.5])
        self.assertEqual(blob, struct.pack("<2e", 1.0, -0.5))
        bad_norm = encode_float16_le([0.5, 0.0])
        errors = validate_vector_blob(
            bad_norm,
            embedding_dim=2,
            expected_sha256=vector_sha256(bad_norm),
        )
        self.assertTrue(any("L2 norm mismatch" in error for error in errors))


class NativeVideoRetrievalBuilderTests(unittest.TestCase):
    def _insert_attempt(
        self,
        connection: sqlite3.Connection,
        *,
        attempt_id: str,
        clip_id: str,
        is_current: bool,
        segment_count: int,
        editing_status: str = "index_ready",
    ) -> None:
        connection.execute(
            """
            INSERT INTO native_video_attempts(
                attempt_id,clip_id,source_sha256,source_size,
                source_duration,relative_path,source_root_id,
                segment_policy,segment_plan_json,segment_plan_sha256,
                fps,max_tokens,temperature,thinking_mode,
                backend_entrypoint,backend_version,python_version,
                primary_model_id,primary_model_revision,
                review_model_id,review_model_revision,
                prompt_sha256,schema_sha256,status,
                current_generator_run_id,current_reviewer_run_id,
                current_adjudicator_run_id,created_at,updated_at,
                finished_at,error_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                attempt_id,
                clip_id,
                HASH_A,
                100,
                float(segment_count),
                f"{clip_id}.mp4",
                "root",
                "chunks",
                "[]",
                HASH_B,
                1.0,
                1024,
                0.0,
                "disabled",
                "test",
                "test",
                "3.12",
                "qwen",
                "qrev",
                "gemma",
                "grev",
                HASH_A,
                HASH_B,
                "completed",
                None,
                None,
                None,
                NOW,
                NOW,
                NOW,
                None,
            ),
        )
        role_columns = {
            "generator": "generator_run_id",
            "blind_reviewer": "reviewer_run_id",
            "adjudicator": "adjudicator_run_id",
        }
        report_run_ids: dict[str, str] = {}
        for index in range(segment_count):
            chunk_id = f"{attempt_id}-chunk-{index}"
            plan_sha = f"{index + 1:064x}"
            connection.execute(
                """
                INSERT INTO native_video_chunks(
                    chunk_id,attempt_id,clip_id,chunk_index,
                    start_seconds,end_seconds,overlap_before_seconds,
                    overlap_after_seconds,plan_json,plan_sha256,status,
                    generator_run_id,reviewer_run_id,
                    adjudicator_run_id,error_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    chunk_id,
                    attempt_id,
                    clip_id,
                    100 + index,
                    float(index),
                    float(index + 1),
                    0.0,
                    0.0,
                    "{}",
                    plan_sha,
                    "completed",
                    None,
                    None,
                    None,
                    None,
                ),
            )
            pointers: dict[str, str] = {}
            for role in role_columns:
                run_id = f"{attempt_id}-{index}-{role}"
                pointers[role] = run_id
                report_run_ids.setdefault(role, run_id)
                connection.execute(
                    """
                    INSERT INTO native_video_runs(
                        run_id,attempt_id,chunk_id,clip_id,role,
                        source_sha256,source_size,source_duration,
                        relative_path,source_root_id,model_id,
                        model_revision,backend_name,backend_entrypoint,
                        backend_version,python_version,prompt_sha256,
                        schema_sha256,segment_plan_sha256,
                        runtime_config_json,started_at,finished_at,
                        wall_time_ms,raw_output_json,parsed_output_json,
                        sample_count,sample_times_json,sample_fps,
                        sample_plan_sha256,sample_width,sample_height,
                        sample_pixels_sha256,status,error_json,
                        decode_ms,preprocess_ms,generate_ms,output_tokens,
                        peak_vram_mb,gpu_utilization_percent,
                        model_load_count
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        run_id,
                        attempt_id,
                        chunk_id,
                        clip_id,
                        role,
                        HASH_A,
                        100,
                        float(segment_count),
                        f"{clip_id}.mp4",
                        "root",
                        "model",
                        "revision",
                        "mock",
                        "mock",
                        "mock",
                        "3.12",
                        HASH_A,
                        HASH_B,
                        HASH_B,
                        "{}",
                        NOW,
                        NOW,
                        1,
                        "{}",
                        "{}",
                        2,
                        "[0.0,0.5]",
                        2.0,
                        plan_sha,
                        16,
                        16,
                        HASH_A,
                        "parsed",
                        None,
                        1,
                        1,
                        1,
                        1,
                        1.0,
                        1.0,
                        1,
                    ),
                )
            connection.execute(
                """
                UPDATE native_video_chunks
                SET generator_run_id=?,reviewer_run_id=?,
                    adjudicator_run_id=?
                WHERE chunk_id=?
                """,
                (
                    pointers["generator"],
                    pointers["blind_reviewer"],
                    pointers["adjudicator"],
                    chunk_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO native_video_editing_segments(
                    clip_id,attempt_id,segment_index,start_seconds,
                    end_seconds,stable_facts_json,candidate_facts_json,
                    disputed_facts_json,motion_json,lighting_json,
                    quality_json,editor_tags_json,provenance_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    clip_id,
                    attempt_id,
                    index,
                    float(index),
                    float(index + 1),
                    "[]",
                    "[]",
                    "[]",
                    "{}",
                    "{}",
                    "{}",
                    "[]",
                    json.dumps({"chunk_id": chunk_id}, separators=(",", ":")),
                ),
            )
        connection.execute(
            """
            INSERT INTO native_video_reports(
                clip_id,attempt_id,source_sha256,relative_path,
                generator_run_id,reviewer_run_id,adjudication_run_id,
                final_status,final_report_json,review_policy_sha256,
                is_current,created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                clip_id,
                attempt_id,
                HASH_A,
                f"{clip_id}.mp4",
                report_run_ids["generator"],
                report_run_ids["blind_reviewer"],
                report_run_ids["adjudicator"],
                "machine_reviewed",
                "{}",
                HASH_A,
                int(is_current),
                NOW,
                NOW,
            ),
        )
        connection.execute(
            """
            INSERT INTO native_video_editing_indexes(
                clip_id,attempt_id,source_sha256,editing_status,
                semantic_status,editing_policy_version,
                editing_policy_sha256,index_json,index_sha256,
                is_current,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                clip_id,
                attempt_id,
                HASH_A,
                editing_status,
                "machine_reviewed",
                EDITING_POLICY_VERSION,
                editing_policy_sha256(),
                "{}",
                HASH_B,
                int(is_current),
                NOW,
            ),
        )

    def make_source(self, directory: Path) -> Path:
        database = directory / "source-v9.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            create_schema(connection)
            connection.execute(
                """
                INSERT INTO source_roots(
                    source_root_id,logical_name,host_root_path,
                    created_at,updated_at
                ) VALUES (?,?,?,?,?)
                """,
                ("root", "root", str(directory), NOW, NOW),
            )
            self._insert_attempt(
                connection,
                attempt_id="current-attempt",
                clip_id="current-clip",
                is_current=True,
                segment_count=2,
            )
            self._insert_attempt(
                connection,
                attempt_id="stale-attempt",
                clip_id="stale-clip",
                is_current=False,
                segment_count=1,
            )
            self._insert_attempt(
                connection,
                attempt_id="technical-attempt",
                clip_id="technical-clip",
                is_current=True,
                segment_count=1,
                editing_status="technical_failure",
            )
            connection.commit()
        return database

    def build(self, source: Path, output: Path, **kwargs):
        return build_retrieval_index_copy(
            source,
            output,
            model_contract=fake_model_contract(8),
            vector_provider=deterministic_fake_vector,
            production_vectors=False,
            **kwargs,
        )

    def assert_cli_path_collision(
        self,
        source: Path,
        output: Path,
        output_json: Path,
        *,
        resume: bool = False,
    ) -> str:
        argv = [
            "build_native_video_retrieval_index.py",
            str(source),
            "--output-database",
            str(output),
            "--fake-vectors-for-testing",
            "--output-json",
            str(output_json),
        ]
        if resume:
            argv.append("--resume")
        stderr = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                retrieval_cli_main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("must differ", stderr.getvalue())
        return stderr.getvalue()

    def _insert_embedding_for_attempt(
        self,
        connection: sqlite3.Connection,
        *,
        clip_id: str,
        attempt_id: str,
    ) -> None:
        connection.row_factory = sqlite3.Row
        template = connection.execute(
            "SELECT * FROM native_video_segment_embeddings LIMIT 1"
        ).fetchone()
        segment = connection.execute(
            """
            SELECT segment_index,provenance_json
            FROM native_video_editing_segments
            WHERE clip_id=? AND attempt_id=?
            """,
            (clip_id, attempt_id),
        ).fetchone()
        chunk_id = json.loads(segment["provenance_json"])["chunk_id"]
        binding = connection.execute(
            """
            SELECT DISTINCT sample_plan_sha256,sample_count
            FROM native_video_runs WHERE chunk_id=?
            """,
            (chunk_id,),
        ).fetchone()
        connection.execute(
            """
            INSERT INTO native_video_segment_embeddings(
                clip_id,attempt_id,segment_index,model_key,build_id,
                source_sha256,sample_plan_sha256,sample_count,
                vector_blob,vector_sha256,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                clip_id, attempt_id, segment["segment_index"],
                template["model_key"], template["build_id"], HASH_A,
                binding["sample_plan_sha256"], binding["sample_count"],
                template["vector_blob"], template["vector_sha256"], NOW,
            ),
        )

    def test_frozen_schema_is_exactly_three_tables_and_named_index(self):
        with tempfile.TemporaryDirectory() as temp:
            source = self.make_source(Path(temp))
            with closing(sqlite3.connect(source)) as connection:
                tables_before = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                migrations_before = connection.execute(
                    "SELECT * FROM schema_migrations ORDER BY migration_id"
                ).fetchall()
                base_before = base_content_sha256(connection)
                migrate_retrieval_schema(connection)
                tables_after = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertEqual(
                    tables_after - tables_before,
                    set(EXPECTED_RETRIEVAL_COLUMNS),
                )
                literal_columns = {
                    "native_video_retrieval_models": MODEL_COLUMNS,
                    "native_video_retrieval_builds": BUILD_COLUMNS,
                    "native_video_segment_embeddings": EMBEDDING_COLUMNS,
                }
                self.assertEqual(EXPECTED_RETRIEVAL_COLUMNS, literal_columns)
                for table, expected in literal_columns.items():
                    actual = tuple(
                        row[1] for row in connection.execute(
                            f"PRAGMA table_info({table})"
                        )
                    )
                    self.assertEqual(actual, expected)
                self.assertNotIn(
                    "output_database_sha256",
                    literal_columns["native_video_retrieval_builds"],
                )
                index_rows = connection.execute(
                    f"PRAGMA index_info({RETRIEVAL_INDEX_NAME})"
                ).fetchall()
                self.assertEqual(
                    tuple(row[2] for row in index_rows),
                    RETRIEVAL_INDEX_COLUMNS,
                )
                named = connection.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type='index' AND sql IS NOT NULL
                      AND tbl_name='native_video_segment_embeddings'
                    """
                ).fetchall()
                self.assertEqual(named, [(RETRIEVAL_INDEX_NAME,)])
                self.assertEqual(
                    connection.execute(
                        "SELECT * FROM schema_migrations ORDER BY migration_id"
                    ).fetchall(),
                    migrations_before,
                )
                self.assertEqual(base_content_sha256(connection), base_before)
                self.assertEqual(len(BASE_TABLES), 13)

    def test_schema_migration_rolls_back_if_second_object_creation_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            source = self.make_source(Path(temp))
            with closing(sqlite3.connect(source)) as connection:
                migrations_before = connection.execute(
                    "SELECT * FROM schema_migrations ORDER BY migration_id"
                ).fetchall()
                attempted_tables: list[str] = []

                def deny_second_retrieval_table(
                    action_code, object_name, _arg2, _database, _trigger
                ):
                    if (
                        action_code == sqlite3.SQLITE_CREATE_TABLE
                        and object_name in EXPECTED_RETRIEVAL_COLUMNS
                    ):
                        attempted_tables.append(str(object_name))
                        if len(attempted_tables) == 2:
                            return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                connection.set_authorizer(deny_second_retrieval_table)
                try:
                    with self.assertRaises(sqlite3.DatabaseError):
                        migrate_retrieval_schema(connection)
                finally:
                    connection.set_authorizer(None)

                self.assertEqual(len(attempted_tables), 2)
                self.assertFalse(connection.in_transaction)
                object_names = (
                    *EXPECTED_RETRIEVAL_COLUMNS,
                    RETRIEVAL_INDEX_NAME,
                )
                placeholders = ",".join("?" for _ in object_names)
                remaining = connection.execute(
                    f"""
                    SELECT name FROM sqlite_master
                    WHERE name IN ({placeholders})
                    """,
                    object_names,
                ).fetchall()
                self.assertEqual(remaining, [])
                self.assertEqual(
                    connection.execute(
                        "SELECT * FROM schema_migrations ORDER BY migration_id"
                    ).fetchall(),
                    migrations_before,
                )

                self.assertEqual(
                    migrate_retrieval_schema(connection),
                    [RETRIEVAL_SCHEMA_VERSION],
                )
                self.assertEqual(
                    connection.execute("PRAGMA foreign_keys").fetchone()[0],
                    1,
                )

    def test_schema_migration_rejects_existing_transaction_without_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            source = self.make_source(Path(temp))
            migration_id = "pending-retrieval-migration-test"
            with (
                closing(sqlite3.connect(source)) as connection,
                closing(sqlite3.connect(source)) as observer,
            ):
                connection.execute(
                    "INSERT INTO schema_migrations VALUES (?, ?)",
                    (migration_id, NOW),
                )
                self.assertTrue(connection.in_transaction)
                self.assertEqual(
                    observer.execute(
                        "SELECT COUNT(*) FROM schema_migrations "
                        "WHERE migration_id=?",
                        (migration_id,),
                    ).fetchone()[0],
                    0,
                )

                with self.assertRaisesRegex(
                    RetrievalContractError,
                    "requires no active transaction",
                ):
                    migrate_retrieval_schema(connection)

                self.assertTrue(connection.in_transaction)
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM schema_migrations "
                        "WHERE migration_id=?",
                        (migration_id,),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    observer.execute(
                        "SELECT COUNT(*) FROM schema_migrations "
                        "WHERE migration_id=?",
                        (migration_id,),
                    ).fetchone()[0],
                    0,
                )
                connection.rollback()
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM schema_migrations "
                        "WHERE migration_id=?",
                        (migration_id,),
                    ).fetchone()[0],
                    0,
                )

    def test_additive_build_preserves_source_and_model_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            before = source.read_bytes()
            with closing(sqlite3.connect(source)) as connection:
                base_before = base_content_sha256(connection)
                parsed_before = parsed_outputs_sha256(connection)
                migrations_before = connection.execute(
                    "SELECT * FROM schema_migrations ORDER BY migration_id"
                ).fetchall()
            output = base / "retrieval.sqlite"
            summary = self.build(source, output)
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue(summary["source_database_unchanged"])
            self.assertEqual(summary["status"], "contract_test_passed")
            self.assertFalse(summary["production_accepted"])
            self.assertEqual(summary["expected_segment_count"], 2)
            self.assertEqual(summary["embedded_segment_count"], 2)
            self.assertEqual(
                summary["validation"]["technical_failure_excluded_count"],
                1,
            )
            self.assertEqual(
                summary["validation"]["stale_segment_excluded_count"],
                1,
            )
            self.assertTrue(FROZEN_VALIDATION_KEYS <= summary["validation"].keys())
            self.assertTrue(summary["validation"]["structural_pass"])
            self.assertTrue(summary["validation"]["non_production"])
            self.assertEqual(
                summary["model_run_count_before"],
                summary["model_run_count_after"],
            )
            self.assertEqual(
                summary["parsed_outputs_sha256_before"],
                summary["parsed_outputs_sha256_after"],
            )
            with closing(sqlite3.connect(source)) as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertNotIn(
                    "native_video_segment_embeddings",
                    tables,
                )
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*)
                        FROM native_video_segment_embeddings
                        """
                    ).fetchone()[0],
                    2,
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*)
                        FROM native_video_retrieval_builds
                        WHERE status='accepted'
                        """
                    ).fetchone()[0],
                    0,
                )
                build_row = connection.execute(
                    "SELECT * FROM native_video_retrieval_builds"
                ).fetchone()
                self.assertEqual(build_row["status"], "failed")
                self.assertEqual(
                    build_row["contract_version"],
                    RETRIEVAL_CONTRACT_VERSION,
                )
                self.assertIsNotNone(build_row["finished_at"])
                self.assertEqual(
                    build_row["receipt_sha256"],
                    build_receipt_sha256(build_row),
                )
                validation = json.loads(build_row["validation_json"])
                self.assertTrue(validation["structural_pass"])
                self.assertTrue(validation["non_production"])
                self.assertTrue(FROZEN_VALIDATION_KEYS <= validation.keys())
                self.assertEqual(base_content_sha256(connection), base_before)
                self.assertEqual(
                    build_row["base_content_sha256_before"], base_before
                )
                self.assertEqual(
                    build_row["base_content_sha256_after"], base_before
                )
                self.assertEqual(
                    build_row["parsed_outputs_sha256_before"], parsed_before
                )
                self.assertEqual(
                    build_row["parsed_outputs_sha256_after"], parsed_before
                )
                model_row = connection.execute(
                    "SELECT * FROM native_video_retrieval_models"
                ).fetchone()
                self.assertEqual(
                    set(json.loads(model_row["contract_json"])),
                    set(MODEL_CONTRACT_FIELDS),
                )
                self.assertEqual(model_row["model_key"], model_row["contract_sha256"])
                identities = {
                    tuple(row)
                    for row in connection.execute(
                        """
                        SELECT clip_id,attempt_id,segment_index
                        FROM native_video_segment_embeddings
                        """
                    )
                }
                self.assertEqual(
                    identities,
                    {
                        ("current-clip", "current-attempt", 0),
                        ("current-clip", "current-attempt", 1),
                    },
                )
                output_migrations = [
                    tuple(row) for row in connection.execute(
                        """
                        SELECT migration_id,applied_at
                        FROM schema_migrations ORDER BY migration_id
                        """
                    )
                ]
            with closing(sqlite3.connect(source)) as connection:
                source_migrations = connection.execute(
                    """
                    SELECT migration_id,applied_at
                    FROM schema_migrations ORDER BY migration_id
                    """
                ).fetchall()
            self.assertEqual(output_migrations, source_migrations)
            self.assertEqual(source_migrations, migrations_before)

    def test_new_build_rejects_mixed_or_stale_editing_policy_cohort(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            with closing(sqlite3.connect(source)) as connection, connection:
                connection.execute(
                    """UPDATE native_video_editing_indexes
                       SET editing_policy_sha256=?
                       WHERE attempt_id='current-attempt' AND is_current=1""",
                    ("0" * 64,),
                )
            with self.assertRaisesRegex(
                RuntimeError,
                "mixed/stale editing policy cohort",
            ):
                self.build(source, root / "retrieval.sqlite")

    def test_source_and_output_must_differ(self):
        with tempfile.TemporaryDirectory() as temp:
            source = self.make_source(Path(temp))
            with self.assertRaisesRegex(ValueError, "must differ"):
                self.build(source, source)

    def test_source_and_hardlinked_output_must_differ(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            alias = base / "same-file.sqlite"
            try:
                os.link(source, alias)
            except OSError as exc:
                self.skipTest(f"hard links unavailable: {exc}")
            with self.assertRaisesRegex(ValueError, "must differ"):
                self.build(source, alias, resume=True)

    def test_cli_rejects_output_json_equal_to_database_before_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            source_sha = sha256_file(source)
            for target_kind in ("source", "output"):
                with self.subTest(target_kind=target_kind):
                    output = base / f"new-{target_kind}" / "retrieval.sqlite"
                    output_json = source if target_kind == "source" else output
                    error = self.assert_cli_path_collision(
                        source,
                        output,
                        output_json,
                    )
                    self.assertIn("--output-json", error)
                    self.assertEqual(sha256_file(source), source_sha)
                    self.assertFalse(output.parent.exists())

    def test_cli_rejects_all_source_sidecars_as_output_database(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            source_sha = sha256_file(source)
            for suffix in ("-wal", "-journal", "-shm"):
                with self.subTest(suffix=suffix):
                    output = Path(str(source) + suffix)
                    report = base / f"report{suffix}" / "summary.json"
                    self.assertFalse(output.exists())
                    error = self.assert_cli_path_collision(
                        source,
                        output,
                        report,
                    )
                    self.assertIn("--output-database", error)
                    self.assertEqual(sha256_file(source), source_sha)
                    self.assertFalse(output.exists())
                    self.assertFalse(report.parent.exists())

    def test_cli_rejects_output_json_equal_to_any_sqlite_sidecar(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            source_sha = sha256_file(source)
            for database_kind in ("source", "output"):
                for suffix in ("-wal", "-journal", "-shm"):
                    with self.subTest(
                        database_kind=database_kind,
                        suffix=suffix,
                    ):
                        output = (
                            base
                            / f"new-{database_kind}-{suffix[1:]}"
                            / "retrieval.sqlite"
                        )
                        database = source if database_kind == "source" else output
                        output_json = Path(str(database) + suffix)
                        error = self.assert_cli_path_collision(
                            source,
                            output,
                            output_json,
                        )
                        self.assertIn("--output-json", error)
                        self.assertEqual(sha256_file(source), source_sha)
                        self.assertFalse(output.parent.exists())

    def test_cli_rejects_hardlinked_output_json_without_truncation(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            source_alias = base / "source-summary.json"
            try:
                os.link(source, source_alias)
            except OSError as exc:
                self.skipTest(f"hard links unavailable: {exc}")
            source_sha = sha256_file(source)
            fresh_output = base / "fresh" / "retrieval.sqlite"
            self.assert_cli_path_collision(source, fresh_output, source_alias)
            self.assertEqual(sha256_file(source), source_sha)
            self.assertEqual(sha256_file(source_alias), source_sha)
            self.assertFalse(fresh_output.parent.exists())

            output = base / "retrieval.sqlite"
            self.build(source, output)
            output_alias = base / "output-summary.json"
            os.link(output, output_alias)
            output_sha = sha256_file(output)
            self.assert_cli_path_collision(
                source,
                output,
                output_alias,
                resume=True,
            )
            self.assertEqual(sha256_file(source), source_sha)
            self.assertEqual(sha256_file(output), output_sha)
            self.assertEqual(sha256_file(output_alias), output_sha)

    def test_cli_rejects_existing_output_json_without_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            source_sha = sha256_file(source)
            output = base / "fresh" / "retrieval.sqlite"
            output_json = base / "existing-summary.json"
            sentinel = b"pre-existing receipt must survive\n"
            output_json.write_bytes(sentinel)

            argv = [
                "build_native_video_retrieval_index.py",
                str(source),
                "--output-database",
                str(output),
                "--fake-vectors-for-testing",
                "--output-json",
                str(output_json),
            ]
            stderr = io.StringIO()
            with patch.object(sys, "argv", argv), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    retrieval_cli_main()

            self.assertEqual(raised.exception.code, 2)
            self.assertIn("--output-json already exists", stderr.getvalue())
            self.assertEqual(output_json.read_bytes(), sentinel)
            self.assertEqual(sha256_file(source), source_sha)
            self.assertFalse(output.exists())
            self.assertFalse(output.parent.exists())

    def test_output_json_publish_race_is_no_clobber_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            output_json = base / "summary.json"
            competing = b"competing writer won\n"
            real_link = os.link

            def competing_link(source: Path, destination: Path) -> None:
                self.assertNotEqual(source, destination)
                output_json.write_bytes(competing)
                real_link(source, destination)

            with patch(
                "scripts.build_native_video_retrieval_index.os.link",
                side_effect=competing_link,
            ):
                with self.assertRaises(FileExistsError):
                    _write_text_exclusive(output_json, "new receipt\n")

            self.assertEqual(output_json.read_bytes(), competing)
            self.assertEqual(list(base.glob(".summary.json.*.tmp")), [])

    def test_embeddings_follow_provenance_chunk_sample_binding(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(
                    """
                    SELECT embedding.*,segment.provenance_json
                    FROM native_video_segment_embeddings AS embedding
                    JOIN native_video_editing_segments AS segment
                      USING(clip_id,attempt_id,segment_index)
                    ORDER BY embedding.segment_index
                    """
                ).fetchall()
                self.assertEqual(len(rows), 2)
                for row in rows:
                    chunk_id = json.loads(row["provenance_json"])["chunk_id"]
                    chunk_index = connection.execute(
                        "SELECT chunk_index FROM native_video_chunks WHERE chunk_id=?",
                        (chunk_id,),
                    ).fetchone()[0]
                    self.assertNotEqual(chunk_index, row["segment_index"])
                    bindings = connection.execute(
                        """
                        SELECT DISTINCT sample_plan_sha256,sample_count
                        FROM native_video_runs WHERE chunk_id=?
                        """,
                        (chunk_id,),
                    ).fetchall()
                    self.assertEqual(len(bindings), 1)
                    self.assertEqual(row["sample_plan_sha256"], bindings[0][0])
                    self.assertEqual(row["sample_count"], bindings[0][1])

    def test_build_rejects_nonunique_provenance_sample_binding(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_runs SET sample_plan_sha256=?
                    WHERE run_id='current-attempt-0-generator'
                    """,
                    (HASH_B,),
                )
                connection.commit()
            with self.assertRaisesRegex(RuntimeError, "unique recorded sample binding"):
                self.build(source, base / "retrieval.sqlite")

    def test_resume_completed_build_is_byte_for_byte_noop(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            before = output.read_bytes()
            summary = self.build(source, output, resume=True)
            self.assertTrue(summary["resume_noop"])
            self.assertEqual(summary["built_segment_count"], 0)
            self.assertEqual(output.read_bytes(), before)

    def test_resume_rejects_parsed_output_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_runs
                    SET parsed_output_json=?
                    WHERE run_id=(
                        SELECT run_id FROM native_video_runs LIMIT 1
                    )
                    """,
                    ('{"tampered":true}',),
                )
                connection.commit()
            with self.assertRaisesRegex(
                RuntimeError,
                "parsed outputs",
            ):
                self.build(source, output, resume=True)

    def test_resume_rejects_base_content_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                connection.execute(
                    "UPDATE source_roots SET logical_name='tampered-root'"
                )
                connection.commit()
            with self.assertRaisesRegex(RuntimeError, "base content"):
                self.build(source, output, resume=True)

    def test_resume_rejects_source_database_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    "UPDATE source_roots SET logical_name='changed-source'"
                )
                connection.commit()
            with self.assertRaisesRegex(RuntimeError, "source database"):
                self.build(source, output, resume=True)

    def test_resume_rejects_extra_unknown_build_row(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                row = dict(connection.execute(
                    "SELECT * FROM native_video_retrieval_builds"
                ).fetchone())
                row.update(
                    build_id="unknown-build",
                    validation_json="{}",
                    status="building",
                    receipt_sha256=None,
                    finished_at=None,
                )
                connection.execute(
                    f"INSERT INTO native_video_retrieval_builds VALUES "
                    f"({','.join('?' for _ in BUILD_COLUMNS)})",
                    tuple(row[column] for column in BUILD_COLUMNS),
                )
                connection.commit()
            with self.assertRaisesRegex(RuntimeError, "extra or unknown build row"):
                self.build(source, output, resume=True)

    def test_resume_rejects_cross_build_embedding(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            summary = self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute(
                    """
                    UPDATE native_video_segment_embeddings
                    SET build_id='unknown-build' WHERE rowid=(
                        SELECT min(rowid) FROM native_video_segment_embeddings
                    )
                    """
                )
                connection.commit()
                audit = audit_retrieval_index(
                    connection,
                    contract=fake_model_contract(8),
                    build_id=summary["build_id"],
                )
                self.assertEqual(audit["build_identity_mismatch_count"], 1)
                self.assertEqual(audit["foreign_key_errors"], 1)
            with self.assertRaisesRegex(RuntimeError, "another build"):
                self.build(source, output, resume=True)

    def test_phase_one_api_cannot_mark_fake_vectors_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            with self.assertRaisesRegex(
                ValueError,
                "cannot create an accepted production",
            ):
                build_retrieval_index_copy(
                    source,
                    base / "retrieval.sqlite",
                    model_contract=fake_model_contract(8),
                    vector_provider=deterministic_fake_vector,
                    production_vectors=True,
                )

    def test_failed_build_is_not_accepted_and_resume_reuses_valid_row(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            calls = 0

            def fail_second(segment, contract):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("synthetic interruption")
                return deterministic_fake_vector(segment, contract)

            with self.assertRaisesRegex(
                RuntimeError,
                "synthetic interruption",
            ):
                build_retrieval_index_copy(
                    source,
                    output,
                    model_contract=fake_model_contract(8),
                    vector_provider=fail_second,
                )
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT status
                        FROM native_video_retrieval_builds
                        """
                    ).fetchone()[0],
                    "failed",
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*)
                        FROM native_video_segment_embeddings
                        """
                    ).fetchone()[0],
                    1,
                )
            summary = self.build(source, output, resume=True)
            self.assertEqual(summary["reused_segment_count"], 1)
            self.assertEqual(summary["built_segment_count"], 1)
            self.assertEqual(summary["status"], "contract_test_passed")

    def test_resume_rebuilds_partial_row_with_bad_vector_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            calls = 0

            def fail_second(segment, contract):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("synthetic interruption")
                return deterministic_fake_vector(segment, contract)

            with self.assertRaises(RuntimeError):
                build_retrieval_index_copy(
                    source,
                    output,
                    model_contract=fake_model_contract(8),
                    vector_provider=fail_second,
                )
            with closing(sqlite3.connect(output)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_segment_embeddings
                    SET vector_sha256=?
                    """,
                    ("0" * 64,),
                )
                connection.commit()
            summary = self.build(source, output, resume=True)
            self.assertEqual(summary["reused_segment_count"], 0)
            self.assertEqual(summary["built_segment_count"], 2)

    def test_missing_segment_and_bad_vector_hash_fail_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            contract = fake_model_contract(8)
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute(
                    """
                    DELETE FROM native_video_segment_embeddings
                    WHERE segment_index=1
                    """
                )
                connection.execute(
                    """
                    UPDATE native_video_segment_embeddings
                    SET vector_sha256=?
                    WHERE segment_index=0
                    """,
                    ("0" * 64,),
                )
                connection.commit()
                result = audit_retrieval_index(
                    connection,
                    contract=contract,
                )
            self.assertFalse(result["valid"])
            self.assertTrue(
                any("missing embedding" in error for error in result["errors"])
            )
            self.assertTrue(
                any("vector_sha256 mismatch" in error for error in result["errors"])
            )

    def test_stale_attempt_is_excluded_from_current_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            summary = self.build(source, output)
            self.assertEqual(
                summary["validation"]["stale_segment_excluded_count"],
                1,
            )
            contract = fake_model_contract(8)
            blob = encode_float16_le([1.0] + [0.0] * 7)
            with closing(sqlite3.connect(output)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys=ON")
                build_id = connection.execute(
                    "SELECT build_id FROM native_video_retrieval_builds"
                ).fetchone()[0]
                connection.execute(
                    """
                    INSERT INTO native_video_segment_embeddings(
                        clip_id,attempt_id,segment_index,model_key,
                        build_id,source_sha256,sample_plan_sha256,sample_count,
                        vector_blob,vector_sha256,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        "stale-clip",
                        "stale-attempt",
                        0,
                        contract["model_key"],
                        build_id,
                        HASH_A,
                        f"{1:064x}",
                        2,
                        sqlite3.Binary(blob),
                        vector_sha256(blob),
                        NOW,
                    ),
                )
                connection.commit()
                result = audit_retrieval_index(
                    connection,
                    contract=contract,
                )
            self.assertFalse(result["valid"])
            self.assertEqual(result["stale_embedding_count"], 1)
            self.assertEqual(result["embedded_segment_count"], 2)

    def test_technical_failure_extra_embedding_fails_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            summary = self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                self._insert_embedding_for_attempt(
                    connection,
                    clip_id="technical-clip",
                    attempt_id="technical-attempt",
                )
                connection.commit()
                result = audit_retrieval_index(
                    connection,
                    contract=fake_model_contract(8),
                    build_id=summary["build_id"],
                )
            self.assertFalse(result["valid"])
            self.assertEqual(result["technical_failure_embedding_count"], 1)
            self.assertTrue(any("technical_failure" in e for e in result["errors"]))

    def test_audit_rejects_source_and_sample_binding_mismatches(self):
        cases = (
            ("source_sha256", HASH_B, "source_video_mismatch_count"),
            ("sample_plan_sha256", HASH_B, "sample_binding_mismatch_count"),
            ("sample_count", 99, "sample_binding_mismatch_count"),
        )
        for column, value, counter in cases:
            with self.subTest(column=column), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                source = self.make_source(base)
                output = base / "retrieval.sqlite"
                summary = self.build(source, output)
                with closing(sqlite3.connect(output)) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute(
                        f"""
                        UPDATE native_video_segment_embeddings SET {column}=?
                        WHERE rowid=(SELECT min(rowid)
                                     FROM native_video_segment_embeddings)
                        """,
                        (value,),
                    )
                    connection.commit()
                    result = audit_retrieval_index(
                        connection,
                        contract=fake_model_contract(8),
                        build_id=summary["build_id"],
                    )
                self.assertFalse(result["valid"])
                self.assertEqual(result[counter], 1)

    def test_duplicate_embedding_primary_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            with closing(sqlite3.connect(output)) as connection:
                row = connection.execute(
                    """
                    SELECT *
                    FROM native_video_segment_embeddings
                    LIMIT 1
                    """
                ).fetchone()
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO native_video_segment_embeddings
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        row,
                    )

    def test_technical_failure_current_index_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_editing_indexes
                    SET editing_status='technical_failure'
                    WHERE is_current=1
                    """
                )
                connection.commit()
            output = base / "retrieval.sqlite"
            summary = self.build(source, output)
            self.assertEqual(summary["status"], "contract_test_passed")
            self.assertEqual(summary["expected_segment_count"], 0)
            self.assertEqual(summary["embedded_segment_count"], 0)
            self.assertEqual(
                summary["validation"]["technical_failure_excluded_count"],
                3,
            )
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_segment_embeddings"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM native_video_retrieval_builds
                        WHERE status='accepted'
                        """
                    ).fetchone()[0],
                    0,
                )

    def test_schema_foreign_key_rejects_missing_segment(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            output = base / "retrieval.sqlite"
            self.build(source, output)
            blob = encode_float16_le([1.0] + [0.0] * 7)
            with closing(sqlite3.connect(output)) as connection:
                connection.execute("PRAGMA foreign_keys=ON")
                model_key, build_id = connection.execute(
                    """
                    SELECT model_key,build_id
                    FROM native_video_retrieval_builds
                    """
                ).fetchone()
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        """
                        INSERT INTO native_video_segment_embeddings(
                            clip_id,attempt_id,segment_index,model_key,
                            build_id,source_sha256,sample_plan_sha256,sample_count,
                            vector_blob,vector_sha256,created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            "missing",
                            "missing",
                            0,
                            model_key,
                            build_id,
                            HASH_A,
                            HASH_B,
                            1,
                            sqlite3.Binary(blob),
                            vector_sha256(blob),
                            NOW,
                        ),
                    )

    def test_source_sha_is_stable_across_builder_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            before = sha256_file(source)

            def bad_vector(_segment, _contract):
                return [0.0] * 8

            with self.assertRaisesRegex(ValueError, "must not be zero"):
                build_retrieval_index_copy(
                    source,
                    base / "bad.sqlite",
                    model_contract=fake_model_contract(8),
                    vector_provider=bad_vector,
                )
            self.assertEqual(sha256_file(source), before)

    def test_source_with_retrieval_tables_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            with closing(sqlite3.connect(source)) as connection:
                migrate_retrieval_schema(connection)
                connection.commit()
            with self.assertRaisesRegex(
                ValueError,
                "already contains retrieval tables",
            ):
                self.build(source, base / "copy.sqlite")

    def test_future_compatible_source_table_is_preserved_and_resumable(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            with closing(sqlite3.connect(source)) as connection:
                connection.executescript(
                    """
                    CREATE TABLE future_video_annotations (
                        annotation_id INTEGER PRIMARY KEY,
                        label TEXT NOT NULL,
                        payload BLOB NOT NULL
                    );
                    CREATE INDEX future_video_annotations_label
                        ON future_video_annotations(label);
                    """
                )
                connection.execute(
                    "INSERT INTO future_video_annotations VALUES (?,?,?)",
                    (7, "future-compatible", sqlite3.Binary(b"\x00\xff")),
                )
                connection.commit()
                base_before = base_content_sha256(connection)
                future_schema_before = connection.execute(
                    """
                    SELECT type,name,tbl_name,sql FROM sqlite_master
                    WHERE name IN (
                        'future_video_annotations',
                        'future_video_annotations_label'
                    )
                    ORDER BY type,name
                    """
                ).fetchall()
                future_rows_before = connection.execute(
                    "SELECT * FROM future_video_annotations ORDER BY annotation_id"
                ).fetchall()

            output = base / "retrieval.sqlite"
            summary = self.build(source, output)
            self.assertEqual(summary["status"], "contract_test_passed")
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(base_content_sha256(connection), base_before)
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT type,name,tbl_name,sql FROM sqlite_master
                        WHERE name IN (
                            'future_video_annotations',
                            'future_video_annotations_label'
                        )
                        ORDER BY type,name
                        """
                    ).fetchall(),
                    future_schema_before,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT * FROM future_video_annotations "
                        "ORDER BY annotation_id"
                    ).fetchall(),
                    future_rows_before,
                )
                audit = audit_retrieval_index(
                    connection,
                    contract=fake_model_contract(8),
                    build_id=summary["build_id"],
                )
                self.assertTrue(audit["valid"], audit["errors"])

            before_resume = sha256_file(output)
            resumed = self.build(source, output, resume=True)
            self.assertTrue(resumed["resume_noop"])
            self.assertEqual(sha256_file(output), before_resume)

    def test_source_retrieval_namespace_conflict_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    "CREATE TABLE native_video_retrieval_future (id INTEGER)"
                )
                connection.commit()
            with self.assertRaisesRegex(
                ValueError,
                "retrieval namespace objects",
            ):
                self.build(source, base / "copy.sqlite")

    def test_source_retrieval_namespace_is_case_insensitive(self):
        setups = (
            (
                "table",
                "CREATE TABLE NATIVE_VIDEO_RETRIEVAL_Future (id INTEGER)",
            ),
            (
                "index",
                """
                CREATE TABLE future_annotations (id INTEGER);
                CREATE INDEX Native_Video_Segment_Embeddings_Shadow
                    ON future_annotations(id);
                """,
            ),
        )
        for object_type, setup_sql in setups:
            with self.subTest(object_type=object_type):
                with tempfile.TemporaryDirectory() as temp:
                    base = Path(temp)
                    source = self.make_source(base)
                    with closing(sqlite3.connect(source)) as connection:
                        connection.executescript(setup_sql)
                        connection.commit()
                    with self.assertRaisesRegex(
                        ValueError,
                        "retrieval namespace objects",
                    ):
                        self.build(source, base / "copy.sqlite")

    def test_fresh_build_rejects_unexpected_migration_schema_delta(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.make_source(base)
            original_migrate = migrate_retrieval_schema

            def polluted_migration(connection, *args, **kwargs):
                result = original_migrate(connection, *args, **kwargs)
                connection.execute(
                    "CREATE TABLE accidental_builder_state (id INTEGER)"
                )
                return result

            with patch(
                "scripts.build_native_video_retrieval_index."
                "migrate_retrieval_schema",
                side_effect=polluted_migration,
            ), self.assertRaisesRegex(
                RuntimeError,
                "schema delta mismatch",
            ):
                self.build(source, base / "copy.sqlite")

    def test_source_with_nonempty_sqlite_sidecar_is_rejected(self):
        for suffix in ("-wal", "-journal", "-shm"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                source = self.make_source(base)
                Path(str(source) + suffix).write_bytes(b"not-closed")
                with self.assertRaisesRegex(
                    ValueError,
                    f"non-empty {suffix}",
                ):
                    self.build(source, base / "copy.sqlite")


if __name__ == "__main__":
    unittest.main()
