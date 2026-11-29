from __future__ import annotations

from contextlib import closing, nullcontext, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from scripts import build_native_video_retrieval_delivery as delivery_module
from scripts.build_native_video_retrieval_delivery import (
    DELIVERY_FILES,
    MANIFEST_EXCLUSIONS,
    RetrievalDeliveryError,
    build_retrieval_delivery,
)
from scripts.native_video_migrations import sha256_file
from scripts.native_video_retrieval_contract import (
    EXPECTED_RETRIEVAL_COLUMNS,
    base_content_sha256,
    build_receipt_sha256,
    canonical_json,
    freeze_model_contract,
    parsed_outputs_sha256,
)


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
HANDOFF_ROOT = (
    WORKSPACE_ROOT
    / "_handoff_build43"
    / "Windows-Retrieval-v1-Handoff-20260810-Build43"
)
SOURCE_DATABASE = (
    HANDOFF_ROOT
    / "accepted-v9-r2-base"
    / "semantic-index-v9-r2-editing.sqlite"
)
MAC_REFERENCE_ROOT = (
    HANDOFF_ROOT / "retrieval-v1" / "mac-acceptance-reference"
)
RETRIEVAL_DDL = (
    WORKSPACE_ROOT / "docs" / "native-video-v9-r2" / "RETRIEVAL_V1_SCHEMA.sql"
)
NOW = "2026-08-11T00:00:00+00:00"
FINISHED = "2026-08-11T00:01:00+00:00"


class RetrievalDeliveryFixture:
    def __init__(self, root: Path):
        self.root = root
        self.source = root / "source.sqlite"
        self.database = root / "retrieval.sqlite"
        self.selftest = root / "RETRIEVAL_SELFTEST.input.json"
        shutil.copyfile(SOURCE_DATABASE, self.source)
        shutil.copyfile(SOURCE_DATABASE, self.database)
        self.source_sha = sha256_file(self.source)
        self.build_id = "synthetic-accepted-build"
        self.contract = freeze_model_contract(
            {
                "model_id": "fixture/multilingual-vision-text",
                "model_revision": "fixture-immutable-revision",
                "processor_sha256": "a" * 64,
                "embedding_dim": 4,
                "dtype": "float16-le",
                "pooling": "frame_l2_mean_then_l2",
                "l2_normalized": True,
                "language_profile": "zh-en",
                "similarity": "cosine",
            }
        )
        self._build_accepted_database()
        self._write_selftest()

    def _build_accepted_database(self) -> None:
        vector = struct.pack("<4e", 0.5, 0.5, 0.5, 0.5)
        vector_sha = hashlib.sha256(vector).hexdigest()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(RETRIEVAL_DDL.read_text(encoding="utf-8"))
            base_sha = base_content_sha256(connection)
            parsed_sha = parsed_outputs_sha256(connection)
            run_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM native_video_runs"
                ).fetchone()[0]
            )
            connection.execute(
                """
                INSERT INTO native_video_retrieval_models(
                    model_key,model_id,model_revision,processor_sha256,
                    embedding_dim,dtype,pooling,l2_normalized,
                    language_profile,similarity,contract_json,
                    contract_sha256,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    self.contract["model_key"],
                    self.contract["model_id"],
                    self.contract["model_revision"],
                    self.contract["processor_sha256"],
                    self.contract["embedding_dim"],
                    self.contract["dtype"],
                    self.contract["pooling"],
                    1,
                    self.contract["language_profile"],
                    self.contract["similarity"],
                    self.contract["contract_json"],
                    self.contract["contract_sha256"],
                    NOW,
                ),
            )
            expected_rows = connection.execute(
                """
                SELECT
                    segment.clip_id,segment.attempt_id,segment.segment_index,
                    segment.provenance_json,idx.source_sha256
                FROM native_video_editing_segments AS segment
                JOIN native_video_editing_indexes AS idx
                  ON idx.clip_id=segment.clip_id
                 AND idx.attempt_id=segment.attempt_id
                WHERE idx.is_current=1
                  AND idx.editing_status!='technical_failure'
                ORDER BY segment.clip_id,segment.attempt_id,segment.segment_index
                """
            ).fetchall()
            validation = {
                "accepted": True,
                "automatic_verified_count": 0,
                "fake_vectors": False,
                "foreign_key_errors": 0,
                "integrity_check": "ok",
                "non_production": False,
                "pixel_replay_verified": True,
                "production_vectors": True,
                "source_video_mismatch_count": 0,
                "stale_embedding_count": 0,
                "structural_pass": True,
                "technical_failure_embedding_count": 0,
                "vector_validation_errors": 0,
            }
            build = {
                "build_id": self.build_id,
                "contract_version": "native-video-retrieval-contract-1",
                "source_database_sha256_before": self.source_sha,
                "source_database_sha256_after": self.source_sha,
                "base_content_sha256_before": base_sha,
                "base_content_sha256_after": base_sha,
                "model_key": self.contract["model_key"],
                "model_contract_sha256": self.contract["contract_sha256"],
                "expected_segment_count": len(expected_rows),
                "embedded_segment_count": len(expected_rows),
                "failed_segment_count": 0,
                "model_run_count_before": run_count,
                "model_run_count_after": run_count,
                "parsed_outputs_sha256_before": parsed_sha,
                "parsed_outputs_sha256_after": parsed_sha,
                "validation_json": canonical_json(validation),
                "status": "accepted",
                "receipt_sha256": None,
                "created_at": NOW,
                "finished_at": FINISHED,
            }
            build["receipt_sha256"] = build_receipt_sha256(build)
            build_columns = EXPECTED_RETRIEVAL_COLUMNS[
                "native_video_retrieval_builds"
            ]
            connection.execute(
                """
                INSERT INTO native_video_retrieval_builds VALUES
                (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                tuple(build[column] for column in build_columns),
            )
            for row in expected_rows:
                chunk_id = json.loads(row["provenance_json"])["chunk_id"]
                bindings = connection.execute(
                    """
                    SELECT DISTINCT sample_plan_sha256,sample_count
                    FROM native_video_runs
                    WHERE chunk_id=?
                      AND sample_plan_sha256 IS NOT NULL
                      AND sample_count IS NOT NULL
                    """,
                    (chunk_id,),
                ).fetchall()
                if len(bindings) != 1:
                    raise AssertionError("fixture segment lacks one sample binding")
                connection.execute(
                    """
                    INSERT INTO native_video_segment_embeddings(
                        clip_id,attempt_id,segment_index,model_key,build_id,
                        source_sha256,sample_plan_sha256,sample_count,
                        vector_blob,vector_sha256,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        row["clip_id"],
                        row["attempt_id"],
                        row["segment_index"],
                        self.contract["model_key"],
                        self.build_id,
                        row["source_sha256"],
                        bindings[0]["sample_plan_sha256"],
                        bindings[0]["sample_count"],
                        sqlite3.Binary(vector),
                        vector_sha,
                        NOW,
                    ),
                )
            connection.commit()

    def _write_selftest(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            identity = connection.execute(
                """
                SELECT clip_id,attempt_id,segment_index
                FROM native_video_segment_embeddings
                ORDER BY clip_id,attempt_id,segment_index LIMIT 1
                """
            ).fetchone()
        target = {
            "clip_id": identity[0],
            "attempt_id": identity[1],
            "segment_index": int(identity[2]),
        }
        result = {"rank": 1, **target, "similarity": 0.75}
        database_sha = sha256_file(self.database)
        payload = {
            "schema_version": 1,
            "format": "native-video-retrieval-selftest-1",
            "build_id": self.build_id,
            "model_key": self.contract["model_key"],
            "database_sha256_before": database_sha,
            "database_sha256_after": database_sha,
            "status": "accepted",
            "cases": [
                {
                    "query_id": "canary-001-en",
                    "language": "en",
                    "query_text_sha256": hashlib.sha256(b"street").hexdigest(),
                    "expected_segment": target,
                    "results": [result],
                    "passed": True,
                },
                {
                    "query_id": "canary-002-zh",
                    "language": "zh",
                    "query_text_sha256": hashlib.sha256(
                        "街道".encode("utf-8")
                    ).hexdigest(),
                    "expected_segment": target,
                    "results": [result],
                    "passed": True,
                },
            ],
        }
        payload["selftest_sha256"] = hashlib.sha256(
            canonical_json(payload).encode("utf-8")
        ).hexdigest()
        self.selftest.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def refresh_build_receipt(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM native_video_retrieval_builds"
            ).fetchone()
            receipt = build_receipt_sha256(row)
            connection.execute(
                "UPDATE native_video_retrieval_builds SET receipt_sha256=?",
                (receipt,),
            )
            connection.commit()


class NativeVideoRetrievalDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.fixture = RetrievalDeliveryFixture(self.root)
        self.output = self.root / "delivery-v002"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def build(self):
        return build_retrieval_delivery(
            self.fixture.database,
            self.fixture.source,
            self.fixture.selftest,
            self.output,
            mac_reference_root=MAC_REFERENCE_ROOT,
            project_id="retrieval-fixture",
            project_name="Retrieval Fixture",
            delivery_version=2,
        )

    def test_builds_exact_delivery_and_root_level_zip(self):
        database_before = sha256_file(self.fixture.database)
        source_before = sha256_file(self.fixture.source)
        reference_before = sha256_file(
            MAC_REFERENCE_ROOT / "scripts" / "native_video_v9_import.py"
        )

        result = self.build()

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["file_count"], 11)
        self.assertEqual(sha256_file(self.fixture.database), database_before)
        self.assertEqual(sha256_file(self.fixture.source), source_before)
        self.assertEqual(
            sha256_file(MAC_REFERENCE_ROOT / "scripts" / "native_video_v9_import.py"),
            reference_before,
        )
        actual_files = {
            path.relative_to(self.output).as_posix()
            for path in self.output.rglob("*")
            if path.is_file()
        }
        self.assertEqual(actual_files, DELIVERY_FILES)

        manifest = json.loads(
            (self.output / "IMPORT_MANIFEST.json").read_text(encoding="utf-8")
        )
        manifest_paths = {entry["path"] for entry in manifest["files"]}
        self.assertEqual(manifest_paths, DELIVERY_FILES - MANIFEST_EXCLUSIONS)
        self.assertEqual(manifest["database_sha256"], database_before)
        checksums = {
            line.split("  ", 1)[1]: line.split("  ", 1)[0]
            for line in (self.output / "CHECKSUMS.sha256")
            .read_text(encoding="utf-8")
            .splitlines()
        }
        self.assertEqual(checksums.keys(), DELIVERY_FILES - {"CHECKSUMS.sha256"})
        for relative, expected in checksums.items():
            self.assertEqual(sha256_file(self.output / relative), expected)

        combined_schema = (self.output / "DATABASE_SCHEMA.sql").read_bytes()
        expected_schema = (
            WORKSPACE_ROOT
            / "docs"
            / "native-video-v9-r2"
            / "DATABASE_SCHEMA.sql"
        ).read_bytes() + b"\n" + RETRIEVAL_DDL.read_bytes()
        self.assertEqual(combined_schema, expected_schema)

        archive = Path(result["archive_path"])
        with zipfile.ZipFile(archive) as zipped:
            self.assertEqual(set(zipped.namelist()), DELIVERY_FILES)
            self.assertTrue(all("/" not in name for name in zipped.namelist()))
        sha_line = Path(result["archive_sha256_file"]).read_text(encoding="utf-8")
        self.assertEqual(
            sha_line,
            f"{result['archive_sha256']}  {archive.name}\n",
        )
        self.assertEqual(result["mac_importer"]["retrieval_embedded_segment_count"], 32)

    def test_refuses_overwrite(self):
        self.build()
        with self.assertRaises(FileExistsError):
            self.build()

    def test_cli_builds_delivery_with_external_receipt(self):
        receipt = self.root / "delivery-receipt.json"
        argv = [
            "build_native_video_retrieval_delivery.py",
            str(self.fixture.database),
            "--source-database",
            str(self.fixture.source),
            "--selftest",
            str(self.fixture.selftest),
            "--output-directory",
            str(self.output),
            "--mac-reference-root",
            str(MAC_REFERENCE_ROOT),
            "--project-id",
            "retrieval-fixture",
            "--project-name",
            "Retrieval Fixture",
            "--output-json",
            str(receipt),
        ]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(delivery_module.main(), 0)
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "accepted")
        self.assertFalse(receipt.is_relative_to(self.output))

    def test_cli_rejects_receipt_inside_immutable_delivery(self):
        argv = [
            "build_native_video_retrieval_delivery.py",
            str(self.fixture.database),
            "--source-database",
            str(self.fixture.source),
            "--selftest",
            str(self.fixture.selftest),
            "--output-directory",
            str(self.output),
            "--mac-reference-root",
            str(MAC_REFERENCE_ROOT),
            "--project-id",
            "retrieval-fixture",
            "--project-name",
            "Retrieval Fixture",
            "--output-json",
            str(self.output / "receipt.json"),
        ]
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stderr(stderr):
            self.assertEqual(delivery_module.main(), 1)
        self.assertIn("outside immutable delivery", stderr.getvalue())
        self.assertFalse(self.output.exists())

    def test_rejects_failed_build(self):
        with closing(sqlite3.connect(self.fixture.database)) as connection:
            connection.execute(
                "UPDATE native_video_retrieval_builds SET status='failed'"
            )
            connection.commit()
        with self.assertRaisesRegex(RetrievalDeliveryError, "exactly one accepted"):
            self.build()

    def test_rejects_explicit_fake_build(self):
        with closing(sqlite3.connect(self.fixture.database)) as connection:
            validation = json.loads(
                connection.execute(
                    "SELECT validation_json FROM native_video_retrieval_builds"
                ).fetchone()[0]
            )
            validation["fake_vectors"] = True
            connection.execute(
                "UPDATE native_video_retrieval_builds SET validation_json=?",
                (canonical_json(validation),),
            )
            connection.commit()
        self.fixture.refresh_build_receipt()
        with self.assertRaisesRegex(RetrievalDeliveryError, "fake/non-production"):
            self.build()

    def test_rejects_duplicate_validation_key_even_with_lax_receipt(self):
        with closing(sqlite3.connect(self.fixture.database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM native_video_retrieval_builds"
            ).fetchone()
            duplicate = '{"accepted":false,' + str(row["validation_json"])[1:]
            lax_payload = dict(row)
            lax_payload.pop("receipt_sha256")
            lax_payload["validation_json"] = json.loads(duplicate)
            lax_receipt = hashlib.sha256(
                canonical_json(lax_payload).encode("utf-8")
            ).hexdigest()
            connection.execute(
                """
                UPDATE native_video_retrieval_builds
                SET validation_json=?,receipt_sha256=?
                """,
                (duplicate, lax_receipt),
            )
            connection.commit()
        with self.assertRaisesRegex(RetrievalDeliveryError, "receipt SHA"):
            self.build()

    def test_requires_strict_true_production_vectors_marker(self):
        for marker in (None, False, "true"):
            with self.subTest(marker=marker):
                with closing(sqlite3.connect(self.fixture.database)) as connection:
                    validation = json.loads(
                        connection.execute(
                            "SELECT validation_json FROM native_video_retrieval_builds"
                        ).fetchone()[0]
                    )
                    if marker is None:
                        validation.pop("production_vectors", None)
                    else:
                        validation["production_vectors"] = marker
                    connection.execute(
                        "UPDATE native_video_retrieval_builds SET validation_json=?",
                        (canonical_json(validation),),
                    )
                    connection.commit()
                self.fixture.refresh_build_receipt()
                with self.assertRaisesRegex(
                    RetrievalDeliveryError,
                    "fake/non-production",
                ):
                    self.build()
                with closing(sqlite3.connect(self.fixture.database)) as connection:
                    validation["production_vectors"] = True
                    connection.execute(
                        "UPDATE native_video_retrieval_builds SET validation_json=?",
                        (canonical_json(validation),),
                    )
                    connection.commit()
                self.fixture.refresh_build_receipt()

    def test_rejects_boolean_numeric_validation_gates(self):
        with closing(sqlite3.connect(self.fixture.database)) as connection:
            validation = json.loads(
                connection.execute(
                    "SELECT validation_json FROM native_video_retrieval_builds"
                ).fetchone()[0]
            )
            for key in (
                "automatic_verified_count",
                "foreign_key_errors",
                "source_video_mismatch_count",
                "stale_embedding_count",
                "technical_failure_embedding_count",
                "vector_validation_errors",
            ):
                validation[key] = False
            connection.execute(
                "UPDATE native_video_retrieval_builds SET validation_json=?",
                (canonical_json(validation),),
            )
            connection.commit()
        self.fixture.refresh_build_receipt()
        with self.assertRaisesRegex(RetrievalDeliveryError, "validation gates"):
            self.build()

    def test_rejects_non_retrieval_extension_drift_from_source(self):
        with closing(sqlite3.connect(self.fixture.database)) as connection:
            connection.execute(
                "CREATE TABLE future_output_only_state (id INTEGER PRIMARY KEY)"
            )
            connection.execute("INSERT INTO future_output_only_state VALUES (1)")
            connection.commit()
        with self.assertRaisesRegex(
            RetrievalDeliveryError,
            "source-compatible extensions",
        ):
            self.build()

    def test_rejects_selftest_hash_or_database_binding_tamper(self):
        payload = json.loads(self.fixture.selftest.read_text(encoding="utf-8"))
        payload["cases"][0]["query_text_sha256"] = "f" * 64
        self.fixture.selftest.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(RetrievalDeliveryError, "content SHA mismatch"):
            self.build()

    def test_rejects_duplicate_selftest_key_with_lax_equivalent_hash(self):
        original = self.fixture.selftest.read_text(encoding="utf-8")
        self.fixture.selftest.write_text(
            '{"status":"failed",' + original[1:],
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RetrievalDeliveryError, "invalid JSON"):
            self.build()

    def test_rejects_sidecar_and_selftest_symlink(self):
        sidecar = Path(str(self.fixture.source) + "-wal")
        sidecar.write_bytes(b"unexpected")
        with self.assertRaisesRegex(RetrievalDeliveryError, "no SQLite sidecars"):
            self.build()
        sidecar.unlink()

        original_reparse = delivery_module._is_reparse_path

        def mark_broken_sidecar(path):
            return path == sidecar or original_reparse(path)

        with mock.patch.object(
            delivery_module,
            "_is_reparse_path",
            side_effect=mark_broken_sidecar,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "no SQLite sidecars"):
            self.build()

        linked = self.root / "linked-selftest.json"
        try:
            linked.symlink_to(self.fixture.selftest)
        except OSError:
            shutil.copyfile(self.fixture.selftest, linked)
            original_is_symlink = Path.is_symlink

            def marked_symlink(path):
                return path == linked or original_is_symlink(path)

            context = mock.patch.object(Path, "is_symlink", marked_symlink)
        else:
            context = nullcontext()
        with context, self.assertRaisesRegex(RetrievalDeliveryError, "symlink"):
            build_retrieval_delivery(
                self.fixture.database,
                self.fixture.source,
                linked,
                self.output,
                mac_reference_root=MAC_REFERENCE_ROOT,
                project_id="retrieval-fixture",
                project_name="Retrieval Fixture",
            )

    def test_rejects_extra_or_forbidden_staging_files(self):
        original_write_json = delivery_module._write_json

        def write_with_extra(path, payload):
            original_write_json(path, payload)
            if path.name == "DELIVERY_LOCK.json":
                (path.parent / "unexpected.txt").write_text("extra", encoding="utf-8")

        with mock.patch.object(
            delivery_module,
            "_write_json",
            side_effect=write_with_extra,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "allowlist mismatch"):
            self.build()
        self.assertFalse(self.output.exists())

        def write_with_weight(path, payload):
            original_write_json(path, payload)
            if path.name == "DELIVERY_LOCK.json":
                (path.parent / "model.safetensors").write_bytes(b"weight")

        with mock.patch.object(
            delivery_module,
            "_write_json",
            side_effect=write_with_weight,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "forbidden delivery"):
            self.build()

        def write_with_empty_directory(path, payload):
            original_write_json(path, payload)
            if path.name == "DELIVERY_LOCK.json":
                (path.parent / "models").mkdir()

        with mock.patch.object(
            delivery_module,
            "_write_json",
            side_effect=write_with_empty_directory,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "directory"):
            self.build()

        external = self.root / "external-dictionary.md"
        external.write_bytes(
            delivery_module.AUTHORITY_FILES["DATABASE_DICTIONARY.md"][0].read_bytes()
        )

        def write_with_hardlink(path, payload):
            original_write_json(path, payload)
            if path.name == "DELIVERY_LOCK.json":
                packaged = path.parent / "DATABASE_DICTIONARY.md"
                packaged.unlink()
                os.link(external, packaged)

        with mock.patch.object(
            delivery_module,
            "_write_json",
            side_effect=write_with_hardlink,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "hardlink"):
            self.build()

    def test_mac_gate_rejects_manifest_or_post_checksum_tamper(self):
        original_entry = delivery_module._file_entry

        def bad_entry(root, path):
            entry = original_entry(root, path)
            if entry["path"] == "RETRIEVAL_CONTRACT.json":
                entry["sha256"] = "0" * 64
            return entry

        with mock.patch.object(
            delivery_module,
            "_file_entry",
            side_effect=bad_entry,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "Mac importer"):
            self.build()
        self.assertFalse(self.output.exists())

        original_zip = delivery_module._create_root_zip

        def tampered_zip(source, archive):
            (source / "RETRIEVAL_CONTRACT.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            original_zip(source, archive)

        with mock.patch.object(
            delivery_module,
            "_create_root_zip",
            side_effect=tampered_zip,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "Mac importer"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_rejects_staging_or_archive_mutation_after_importer_gate(self):
        original_run = delivery_module._run_reference_command
        for target in ("staging", "archive"):
            with self.subTest(target=target):

                def run_then_mutate(command, *, cwd, label):
                    result = original_run(command, cwd=cwd, label=label)
                    if label == "Build43 Mac importer":
                        if target == "archive":
                            archive = next(
                                Path(value)
                                for value in command
                                if str(value).endswith(".tmp")
                                and Path(value).is_file()
                            )
                            archive.write_bytes(b"corrupt-after-gate")
                        else:
                            staging = next(
                                path
                                for path in self.root.iterdir()
                                if path.is_dir()
                                and path.name.startswith(f".{self.output.name}.")
                                and path.name.endswith(".tmp")
                            )
                            (staging / "RETRIEVAL_CONTRACT.json").write_text(
                                "{}\n",
                                encoding="utf-8",
                            )
                    return result

                with mock.patch.object(
                    delivery_module,
                    "_run_reference_command",
                    side_effect=run_then_mutate,
                ), self.assertRaisesRegex(
                    RetrievalDeliveryError,
                    "changed after",
                ):
                    self.build()
                self.assertFalse(self.output.exists())

    def test_delivery_inventory_rejects_reparse_root_and_identity_swap(self):
        staging = self.root / "staging"
        staging.mkdir()
        (staging / "sentinel.txt").write_text("sentinel", encoding="utf-8")
        original_reparse = delivery_module._is_reparse_path

        def mark_root(path):
            return path == staging or original_reparse(path)

        with mock.patch.object(
            delivery_module,
            "_is_reparse_path",
            side_effect=mark_root,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "delivery root"):
            delivery_module._delivery_inventory(staging)

        snapshot = delivery_module._delivery_snapshot(staging)
        replacement_identity = (snapshot[0][0], snapshot[0][1] + 1)
        with mock.patch.object(
            delivery_module,
            "_delivery_root_identity",
            return_value=replacement_identity,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "changed"):
            delivery_module._require_unchanged_delivery(staging, snapshot)

    def test_cleanup_preserves_replaced_published_directory(self):
        replacement = self.root / "unrelated-directory"
        replacement.mkdir()
        (replacement / "DO_NOT_DELETE.txt").write_text(
            "valuable unrelated directory",
            encoding="utf-8",
        )
        moved_delivery = self.root / "published-delivery-moved-away"
        original_check = delivery_module._require_unchanged_delivery
        swapped = False

        def swap_after_directory_publish(path, expected):
            nonlocal swapped
            if path == self.output and not swapped:
                swapped = True
                path.rename(moved_delivery)
                replacement.rename(path)
                raise RetrievalDeliveryError(
                    "simulated validation failure after directory replacement"
                )
            return original_check(path, expected)

        with mock.patch.object(
            delivery_module,
            "_require_unchanged_delivery",
            side_effect=swap_after_directory_publish,
        ), self.assertRaisesRegex(
            RetrievalDeliveryError,
            "identity-safe cleanup was incomplete.*replaced published delivery directory",
        ):
            self.build()

        self.assertTrue(swapped)
        self.assertEqual(
            (self.output / "DO_NOT_DELETE.txt").read_text(encoding="utf-8"),
            "valuable unrelated directory",
        )
        self.assertTrue(moved_delivery.is_dir())
        self.assertFalse(Path(str(self.output) + ".zip").exists())
        self.assertFalse(Path(str(self.output) + ".zip.sha256").exists())

    def test_cleanup_preserves_replaced_published_archive(self):
        archive = Path(str(self.output) + ".zip")
        replacement = self.root / "unrelated-archive.bin"
        replacement.write_bytes(b"valuable unrelated archive")
        moved_archive = self.root / "published-archive-moved-away.zip"
        original_identity = delivery_module._delivery_file_identity
        swapped = False

        def swap_after_archive_publish(path, *, label):
            nonlocal swapped
            if path == archive and label == "published delivery archive" and not swapped:
                swapped = True
                path.rename(moved_archive)
                replacement.rename(path)
            return original_identity(path, label=label)

        with mock.patch.object(
            delivery_module,
            "_delivery_file_identity",
            side_effect=swap_after_archive_publish,
        ), self.assertRaisesRegex(
            RetrievalDeliveryError,
            "identity-safe cleanup was incomplete.*replaced published delivery archive",
        ):
            self.build()

        self.assertTrue(swapped)
        self.assertEqual(archive.read_bytes(), b"valuable unrelated archive")
        self.assertTrue(moved_archive.is_file())
        self.assertFalse(self.output.exists())
        self.assertFalse(Path(str(archive) + ".sha256").exists())

    def test_cleanup_preserves_replaced_published_archive_sha(self):
        archive = Path(str(self.output) + ".zip")
        archive_sha = Path(str(archive) + ".sha256")
        replacement = self.root / "unrelated-receipt.txt"
        replacement.write_text("valuable unrelated receipt", encoding="utf-8")
        moved_sha = self.root / "published-sha-moved-away.txt"
        original_identity = delivery_module._delivery_file_identity
        swapped = False

        def swap_after_sha_publish(path, *, label):
            nonlocal swapped
            if (
                path == archive_sha
                and label == "published archive SHA receipt"
                and not swapped
            ):
                swapped = True
                path.rename(moved_sha)
                replacement.rename(path)
            return original_identity(path, label=label)

        with mock.patch.object(
            delivery_module,
            "_delivery_file_identity",
            side_effect=swap_after_sha_publish,
        ), self.assertRaisesRegex(
            RetrievalDeliveryError,
            "identity-safe cleanup was incomplete.*replaced published archive SHA receipt",
        ):
            self.build()

        self.assertTrue(swapped)
        self.assertEqual(
            archive_sha.read_text(encoding="utf-8"),
            "valuable unrelated receipt",
        )
        self.assertTrue(moved_sha.is_file())
        self.assertFalse(self.output.exists())
        self.assertFalse(archive.exists())

    def test_identity_safe_cleanup_removes_owned_temporary_artifacts(self):
        original_run = delivery_module._run_reference_command

        def fail_after_archive_creation(command, *, cwd, label):
            if label == "Build43 Mac importer":
                raise RetrievalDeliveryError("simulated importer failure")
            return original_run(command, cwd=cwd, label=label)

        with mock.patch.object(
            delivery_module,
            "_run_reference_command",
            side_effect=fail_after_archive_creation,
        ), self.assertRaisesRegex(RetrievalDeliveryError, "simulated importer failure"):
            self.build()

        self.assertFalse(self.output.exists())
        self.assertFalse(Path(str(self.output) + ".zip").exists())
        self.assertFalse(Path(str(self.output) + ".zip.sha256").exists())
        residuals = [
            path.name
            for path in self.root.iterdir()
            if path.name.startswith(f".{self.output.name}")
            and path.name.endswith((".tmp", ".cleanup"))
        ]
        self.assertEqual(residuals, [])

    def test_identity_safe_cleanup_removes_owned_published_artifacts(self):
        original_unchanged = delivery_module._require_unchanged_delivery
        original_file_identity = delivery_module._delivery_file_identity
        archive = Path(str(self.output) + ".zip")
        archive_sha = Path(str(archive) + ".sha256")

        for target in ("directory", "archive", "archive_sha"):
            with self.subTest(target=target):
                failed = False

                def fail_directory_once(path, expected):
                    nonlocal failed
                    if target == "directory" and path == self.output and not failed:
                        failed = True
                        raise RetrievalDeliveryError(
                            "simulated failure after directory publication"
                        )
                    return original_unchanged(path, expected)

                def fail_file_once(path, *, label):
                    nonlocal failed
                    should_fail = (
                        target == "archive"
                        and path == archive
                        and label == "published delivery archive"
                    ) or (
                        target == "archive_sha"
                        and path == archive_sha
                        and label == "published archive SHA receipt"
                    )
                    if should_fail and not failed:
                        failed = True
                        raise RetrievalDeliveryError(
                            f"simulated failure after {target} publication"
                        )
                    return original_file_identity(path, label=label)

                with (
                    mock.patch.object(
                        delivery_module,
                        "_require_unchanged_delivery",
                        side_effect=fail_directory_once,
                    ),
                    mock.patch.object(
                        delivery_module,
                        "_delivery_file_identity",
                        side_effect=fail_file_once,
                    ),
                    self.assertRaisesRegex(
                        RetrievalDeliveryError,
                        f"simulated failure after {target} publication",
                    ),
                ):
                    self.build()

                self.assertTrue(failed)
                self.assertFalse(self.output.exists())
                self.assertFalse(archive.exists())
                self.assertFalse(archive_sha.exists())
                residuals = [
                    path.name
                    for path in self.root.iterdir()
                    if path.name.startswith(f".{self.output.name}")
                    and path.name.endswith((".tmp", ".cleanup"))
                ]
                self.assertEqual(residuals, [])

    def test_identity_safe_cleanup_removes_partial_temporary_archive(self):
        def fail_during_zip(_source, archive):
            archive.write_bytes(b"partial archive")
            raise RetrievalDeliveryError("simulated ZIP creation failure")

        with mock.patch.object(
            delivery_module,
            "_create_root_zip",
            side_effect=fail_during_zip,
        ), self.assertRaisesRegex(
            RetrievalDeliveryError,
            "simulated ZIP creation failure",
        ):
            self.build()

        residuals = [
            path.name
            for path in self.root.iterdir()
            if path.name.startswith(f".{self.output.name}")
            and path.name.endswith((".tmp", ".cleanup"))
        ]
        self.assertEqual(residuals, [])

    def test_identity_safe_cleanup_removes_partial_temporary_sha_receipt(self):
        with mock.patch.object(
            delivery_module.os,
            "fsync",
            side_effect=OSError("simulated SHA receipt write failure"),
        ), self.assertRaisesRegex(
            OSError,
            "simulated SHA receipt write failure",
        ):
            self.build()

        self.assertFalse(self.output.exists())
        self.assertFalse(Path(str(self.output) + ".zip").exists())
        self.assertFalse(Path(str(self.output) + ".zip.sha256").exists())
        residuals = [
            path.name
            for path in self.root.iterdir()
            if path.name.startswith(f".{self.output.name}")
            and path.name.endswith((".tmp", ".cleanup"))
        ]
        self.assertEqual(residuals, [])

    def test_identity_safe_cleanup_refuses_reparse_paths(self):
        directory = self.root / "cleanup-directory"
        directory.mkdir()
        (directory / "sentinel.txt").write_text("keep", encoding="utf-8")
        file = self.root / "cleanup-file.bin"
        file.write_bytes(b"keep")
        directory_identity = delivery_module._delivery_root_identity(directory)
        file_identity = delivery_module._delivery_file_identity(
            file,
            label="cleanup test file",
        )
        original_reparse = delivery_module._is_reparse_path

        def mark_cleanup_targets(path):
            return path in {directory, file} or original_reparse(path)

        with mock.patch.object(
            delivery_module,
            "_is_reparse_path",
            side_effect=mark_cleanup_targets,
        ):
            with self.assertRaisesRegex(RetrievalDeliveryError, "reparse point"):
                delivery_module._remove_directory_if_identity_matches(
                    directory,
                    directory_identity,
                    label="cleanup test directory",
                )
            with self.assertRaisesRegex(RetrievalDeliveryError, "reparse point"):
                delivery_module._remove_file_if_identity_matches(
                    file,
                    file_identity,
                    label="cleanup test file",
                )

        self.assertEqual(
            (directory / "sentinel.txt").read_text(encoding="utf-8"),
            "keep",
        )
        self.assertEqual(file.read_bytes(), b"keep")

    def test_cli_does_not_overwrite_receipt_that_appears_during_build(self):
        receipt = self.root / "racing-receipt.json"
        sentinel = "external-sentinel"

        def build_with_race(*_args, **_kwargs):
            receipt.write_text(sentinel, encoding="utf-8")
            return {"status": "accepted"}

        argv = [
            "build_native_video_retrieval_delivery.py",
            str(self.fixture.database),
            "--source-database",
            str(self.fixture.source),
            "--selftest",
            str(self.fixture.selftest),
            "--output-directory",
            str(self.output),
            "--mac-reference-root",
            str(MAC_REFERENCE_ROOT),
            "--project-id",
            "retrieval-fixture",
            "--project-name",
            "Retrieval Fixture",
            "--output-json",
            str(receipt),
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(
                delivery_module,
                "build_retrieval_delivery",
                side_effect=build_with_race,
            ),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(delivery_module.main(), 1)
        self.assertEqual(receipt.read_text(encoding="utf-8"), sentinel)


if __name__ == "__main__":
    unittest.main()
