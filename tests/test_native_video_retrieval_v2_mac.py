from __future__ import annotations

import copy
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch

import scripts.native_video_retrieval_v2 as retrieval_v2

from scripts.native_video_retrieval_v2 import (
    ADJUDICATION_REASON_ORDER,
    AUTHORITY_INPUT_SHA256,
    RETRIEVAL_V2_SCHEMA_SHA256,
    RetrievalV2ContractError,
    RetrievalV2DeliveryError,
    build_retrieval_v2_contract_document,
    canonical_adjudication_reasons,
    canonical_sha256,
    segment_status_from_evidence,
    load_retrieval_v2_contract,
    strict_json_loads,
    validate_retrieval_v2_contract_document,
    validate_retrieval_v2_database_readonly,
    validate_retrieval_v2_delivery,
    validate_retrieval_v2_delivery_path,
    _build_receipt_payload,
    _validate_vector,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "native_video_retrieval_v2"
CONTRACT_FIXTURE_ROOT = FIXTURE_ROOT / "contracts"
SQLITE_FIXTURE_ROOT = FIXTURE_ROOT / "sqlite"


class NativeVideoRetrievalV2MacTests(unittest.TestCase):
    def _fixture(self, name: str) -> dict[str, object]:
        return load_retrieval_v2_contract(CONTRACT_FIXTURE_ROOT / name)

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

    @staticmethod
    def _copy_synthetic_delivery(delivery: Path) -> tuple[Path, Path]:
        delivery.mkdir(parents=True, exist_ok=True)
        database = delivery / "semantic-index.sqlite"
        contract = delivery / "RETRIEVAL_V2_CONTRACT.json"
        shutil.copyfile(
            SQLITE_FIXTURE_ROOT / "synthetic-standard.sqlite",
            database,
        )
        shutil.copyfile(
            SQLITE_FIXTURE_ROOT / "synthetic-standard.contract.json",
            contract,
        )
        return database, contract

    def _refresh_synthetic_hashes(
        self,
        database: Path,
        contract: Path,
        *,
        source_sha256: str | None = None,
    ) -> dict[str, object]:
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            base_content = retrieval_v2.base_content_sha256(connection)
            parsed_outputs = retrieval_v2.parsed_outputs_sha256(connection)
            if source_sha256 is not None:
                connection.execute(
                    """
                    UPDATE native_video_retrieval_builds
                    SET source_database_sha256_before=?,
                        source_database_sha256_after=?
                    """,
                    (source_sha256, source_sha256),
                )
            connection.execute(
                """
                UPDATE native_video_retrieval_builds
                SET base_content_sha256_before=?,
                    base_content_sha256_after=?,
                    parsed_outputs_sha256_before=?,
                    parsed_outputs_sha256_after=?
                """,
                (base_content, base_content, parsed_outputs, parsed_outputs),
            )
            connection.commit()
            build = connection.execute(
                "SELECT * FROM native_video_retrieval_builds"
            ).fetchone()
            self.assertIsNotNone(build)
            receipt_sha256 = canonical_sha256(_build_receipt_payload(build))
            connection.execute(
                "UPDATE native_video_retrieval_builds SET receipt_sha256=?",
                (receipt_sha256,),
            )
            connection.commit()

        payload = load_retrieval_v2_contract(contract)
        if source_sha256 is not None:
            payload["base_database_sha256"] = source_sha256
            payload["build"]["source_database_sha256_before"] = source_sha256
            payload["build"]["source_database_sha256_after"] = source_sha256
        payload["build"]["base_content_sha256_before"] = base_content
        payload["build"]["base_content_sha256_after"] = base_content
        payload["build"]["parsed_outputs_sha256_before"] = parsed_outputs
        payload["build"]["parsed_outputs_sha256_after"] = parsed_outputs
        payload["database_sha256"] = hashlib.sha256(database.read_bytes()).hexdigest()
        self._write_json(contract, self._rehash(payload))
        return payload

    def test_authority_inputs_are_the_accepted_kit_bytes(self) -> None:
        expected = {
            "contracts/retrieval_v2_contract.schema.json": RETRIEVAL_V2_SCHEMA_SHA256,
            "contracts/MODE_SEMANTICS.json": AUTHORITY_INPUT_SHA256[
                "contracts/MODE_SEMANTICS.json"
            ],
            "contracts/REASON_SYNTHESIS.json": AUTHORITY_INPUT_SHA256[
                "contracts/REASON_SYNTHESIS.json"
            ],
            "contracts/siglip2_model_lock_metadata.json": AUTHORITY_INPUT_SHA256[
                "contracts/siglip2_model_lock_metadata.json"
            ],
        }
        for relative_path, expected_sha in expected.items():
            with self.subTest(relative_path=relative_path):
                actual_sha = hashlib.sha256(
                    (ROOT / relative_path).read_bytes()
                ).hexdigest()
                self.assertEqual(actual_sha, expected_sha)

    def test_eight_kit_contract_fixtures_have_expected_acceptance(self) -> None:
        expected = {
            "fast.contract.json": ("fast", (), False, "index_limited"),
            "standard.contract.json": ("standard", (), True, "index_ready"),
            "conflict_review-clean.contract.json": (
                "conflict_review",
                (),
                True,
                "index_ready",
            ),
            "conflict_review-hard.contract.json": (
                "conflict_review",
                ("hard_conflict",),
                False,
                "index_limited",
            ),
            "conflict_review-soft.contract.json": (
                "conflict_review",
                ("soft_conflict",),
                False,
                "index_limited",
            ),
            "conflict_review-role-completeness.contract.json": (
                "conflict_review",
                ("role_completeness",),
                False,
                "index_limited",
            ),
            "conflict_review-report-completeness.contract.json": (
                "conflict_review",
                ("report_completeness",),
                False,
                "index_limited",
            ),
            "conflict_review-structured-list-asymmetry.contract.json": (
                "conflict_review",
                ("structured_list_asymmetry",),
                False,
                "index_limited",
            ),
        }
        self.assertEqual(len(list(CONTRACT_FIXTURE_ROOT.glob("*.json"))), 8)
        for name, (mode, reasons, auto_edit, index_status) in expected.items():
            with self.subTest(fixture=name):
                payload = self._fixture(name)
                segment = payload["coverage"]["segments"][0]
                self.assertEqual(payload["review_mode"], mode)
                self.assertEqual(tuple(segment["adjudication_reasons"]), reasons)
                self.assertEqual(payload["capabilities"]["auto_edit"], auto_edit)
                self.assertEqual(
                    payload["capabilities"]["index_status"], index_status
                )
                self.assertEqual(
                    segment["adjudicator_required"],
                    mode == "conflict_review" and bool(reasons),
                )

    def test_strict_loader_rejects_invalid_utf8_duplicate_keys_and_nonfinite_numbers(self) -> None:
        invalid_values = (
            b"\xff",
            b'{"a":1,"a":2}',
            b'{"outer":{"a":1,"a":2}}',
            b'{"values":[{"a":1,"a":2}]}',
            b'{"number":NaN}',
            b'{"number":Infinity}',
            b'{"number":-Infinity}',
            b'{"number":1e999}',
            b'{"number":-1e999}',
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(RetrievalV2ContractError):
                    strict_json_loads(value, label="Mac v2 adversarial JSON")

    def test_unknown_missing_and_mixed_shaped_contracts_fail_closed(self) -> None:
        base = self._fixture("standard.contract.json")
        mutations = {
            "missing_root_field": lambda value: value.pop("coverage"),
            "unknown_root_field": lambda value: value.update(extra=True),
            "schema_version_float": lambda value: value.update(schema_version=2.0),
            "candidate_search_integer": lambda value: value["capabilities"].update(
                candidate_search=1
            ),
            "frozen_compatibility_integer": lambda value: value["capabilities"].update(
                frozen_retrieval_v1_compatible=0
            ),
            "mixed_coverage_shape": lambda value: value["coverage"].update(
                segments={}
            ),
            "mixed_role_shape": lambda value: value["coverage"]["segments"][0][
                "run_ids"
            ].update(generator=[]),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                forged = copy.deepcopy(base)
                mutate(forged)
                with self.assertRaises(RetrievalV2ContractError):
                    validate_retrieval_v2_contract_document(forged)

    def test_unknown_mode_and_v1_external_contract_are_rejected(self) -> None:
        unknown_mode = copy.deepcopy(self._fixture("standard.contract.json"))
        unknown_mode["review_mode"] = "legacy_full"
        with self.assertRaises(RetrievalV2ContractError):
            validate_retrieval_v2_contract_document(unknown_mode)

        v1 = {
            "schema_version": 1,
            "format": "native-video-retrieval-contract-1",
            "base_database_contract": "native-video-v9-r2",
            "base_database_sha256": "a" * 64,
            "database_file": "semantic-index.sqlite",
            "build_id": "v1-forbidden",
            "model": {},
            "retrieval_contract_sha256": "0" * 64,
        }
        with self.assertRaises(RetrievalV2ContractError):
            validate_retrieval_v2_contract_document(v1)

    def test_same_model_identity_is_rejected_even_when_attacker_rehashes_contract(self) -> None:
        forged = copy.deepcopy(self._fixture("standard.contract.json"))
        role_models = forged["coverage"]["segments"][0]["role_models"]
        role_models["blind_reviewer"] = copy.deepcopy(role_models["generator"])
        self._rehash(forged)
        with self.assertRaisesRegex(
            RetrievalV2ContractError, "model identities must differ"
        ):
            validate_retrieval_v2_contract_document(forged)

    def test_bad_build_receipt_and_contract_hash_are_rejected(self) -> None:
        bad_receipt = copy.deepcopy(self._fixture("standard.contract.json"))
        bad_receipt["build"]["source_database_sha256_after"] = "f" * 64
        self._rehash(bad_receipt)
        with self.assertRaisesRegex(RetrievalV2ContractError, "source database"):
            validate_retrieval_v2_contract_document(bad_receipt)

        bad_hash = copy.deepcopy(self._fixture("standard.contract.json"))
        bad_hash["retrieval_contract_sha256"] = "0" * 64
        with self.assertRaisesRegex(RetrievalV2ContractError, "content SHA"):
            validate_retrieval_v2_contract_document(bad_hash)

    def test_completeness_reasons_cannot_promote_semantic_status(self) -> None:
        forged = copy.deepcopy(
            self._fixture("conflict_review-report-completeness.contract.json")
        )
        forged["coverage"]["segments"][0]["semantic_status"] = "machine_reviewed"
        self._rehash(forged)
        with self.assertRaisesRegex(RetrievalV2ContractError, "completeness reasons"):
            validate_retrieval_v2_contract_document(forged)

    def test_reason_synthesis_is_closed_and_canonical(self) -> None:
        reasons = canonical_adjudication_reasons(
            review_mode="conflict_review",
            conflicts=(
                {"kind": "soft", "field": "claims.day_night"},
                {"kind": "hard", "field": "claims.people_presence"},
                {"kind": "provenance", "field": "role_completeness"},
                {"kind": "provenance", "field": "report_completeness.summary"},
            ),
            generator={"subjects": ["road"], "actions": [], "visible_text": [], "quality_issues": []},
            reviewer={"subjects": [], "actions": [], "visible_text": [], "quality_issues": []},
        )
        self.assertEqual(reasons, ADJUDICATION_REASON_ORDER)

    def test_report_completeness_is_synthesized_from_role_reports(self) -> None:
        reasons = canonical_adjudication_reasons(
            review_mode="standard",
            generator={
                "subjects": [],
                "semantic_labels": [{"label": "roads"}],
                "summary": "A snowy mountain is visible.",
            },
            reviewer={
                "subjects": [],
                "semantic_labels": [{"label": "roads"}],
                "summary": "Visible outdoor test scene.",
            },
        )
        self.assertEqual(reasons, ("report_completeness",))

    def test_report_completeness_uses_closed_aliases_not_broad_city_inference(self) -> None:
        report = {
            "subjects": [],
            "semantic_labels": [
                {"label": "buildings"},
                {"label": "town_or_residential"},
                {"label": "water_or_lake"},
            ],
            "summary": "Aerial view of a coastal city with a rocky shoreline under an overcast sky.",
        }
        self.assertEqual(
            canonical_adjudication_reasons(
                review_mode="standard", generator=report, reviewer=report
            ),
            (),
        )

    def test_segment_status_precedence_does_not_copy_clip_aggregate(self) -> None:
        cases = (
            ("fast", (), "needs_review", "index_limited", ("unverified", "index_limited")),
            ("standard", ("hard_conflict", "soft_conflict"), "needs_review", "index_limited", ("rejected_machine_conflict", "index_limited")),
            ("standard", ("soft_conflict", "report_completeness"), "unverified", "index_limited", ("needs_review", "index_limited")),
            ("standard", ("report_completeness", "structured_list_asymmetry"), "needs_review", "index_limited", ("unverified", "index_limited")),
            ("standard", ("structured_list_asymmetry",), "machine_reviewed", "index_ready", ("needs_review", "index_limited")),
            ("standard", (), "machine_reviewed", "index_ready", ("machine_reviewed", "index_ready")),
        )
        for mode, reasons, clip_semantic, clip_editing, expected in cases:
            with self.subTest(mode=mode, reasons=reasons):
                self.assertEqual(
                    segment_status_from_evidence(
                        review_mode=mode,
                        reasons=reasons,
                        clip_semantic_status=clip_semantic,
                        clip_editing_status=clip_editing,
                    ),
                    expected,
                )

    def test_database_coverage_reconstructs_mixed_status_segments(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            database = Path(raw) / "mixed.sqlite"
            shutil.copyfile(SQLITE_FIXTURE_ROOT / "synthetic-standard.sqlite", database)
            with closing(sqlite3.connect(database)) as connection:
                connection.row_factory = sqlite3.Row

                def duplicate(table: str, old_where: str, args: tuple[str, ...], changes: dict[str, object]) -> None:
                    row = dict(connection.execute(f"SELECT * FROM {table} WHERE {old_where}", args).fetchone())
                    row.update(changes)
                    columns = tuple(row)
                    connection.execute(
                        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                        tuple(row.values()),
                    )

                duplicate(
                    "native_video_chunks", "chunk_id=?", ("chunk-0",),
                    {
                        "chunk_id": "chunk-1", "chunk_index": 1,
                        "start_seconds": 1.0, "end_seconds": 2.0,
                        "generator_run_id": "run-1-generator",
                        "reviewer_run_id": "run-1-blind_reviewer",
                    },
                )
                for role in ("generator", "blind_reviewer"):
                    duplicate(
                        "native_video_runs", "run_id=?", (f"run-0-{role}",),
                        {"run_id": f"run-1-{role}", "chunk_id": "chunk-1"},
                    )
                duplicate(
                    "native_video_editing_segments", "segment_index=0", (),
                    {
                        "segment_index": 1, "start_seconds": 1.0,
                        "end_seconds": 2.0,
                        "provenance_json": json.dumps({
                            "chunk_id": "chunk-1", "attempt_id": "attempt",
                            "run_ids": {
                                "generator": "run-1-generator",
                                "blind_reviewer": "run-1-blind_reviewer",
                            },
                        }),
                    },
                )
                connection.execute(
                    "UPDATE native_video_editing_indexes SET semantic_status='needs_review', editing_status='index_limited'"
                )
                connection.executemany(
                    "INSERT INTO native_video_conflicts (clip_id, attempt_id, chunk_id, conflict_index, kind, field, detail) VALUES ('clip', 'attempt', ?, ?, ?, ?, 'fixture evidence')",
                    (
                        ("chunk-0", 0, "provenance", "report_completeness.summary"),
                        ("chunk-1", 1, "soft", "claims.day_night"),
                    ),
                )
                connection.commit()
                coverage, _ = retrieval_v2._database_coverage(
                    connection,
                    review_mode="standard",
                    test_only_allow_synthetic_fixture=True,
                )
            segments = coverage["segments"]
            self.assertEqual([segment["semantic_status"] for segment in segments], ["unverified", "needs_review"])
            self.assertEqual([segment["editing_status"] for segment in segments], ["index_limited", "index_limited"])
            self.assertEqual([segment["conflict_count"] for segment in segments], [0, 1])
            self.assertEqual([segment["adjudication_reasons"] for segment in segments], [["report_completeness"], ["soft_conflict"]])

    def test_contract_builder_is_deterministic_and_v2_only(self) -> None:
        source = self._fixture("standard.contract.json")
        first = build_retrieval_v2_contract_document(
            base_database_sha256=source["base_database_sha256"],
            database_sha256=source["database_sha256"],
            build_id=source["build_id"],
            review_mode=source["review_mode"],
            model_contract=source["model"],
            coverage=source["coverage"],
            build=source["build"],
            capabilities=source["capabilities"],
        )
        second = build_retrieval_v2_contract_document(
            base_database_sha256=source["base_database_sha256"],
            database_sha256=source["database_sha256"],
            build_id=source["build_id"],
            review_mode=source["review_mode"],
            model_contract=source["model"],
            coverage=source["coverage"],
            build=source["build"],
            capabilities=source["capabilities"],
        )
        self.assertEqual(first, second)
        self.assertEqual(first["format"], "native-video-retrieval-contract-2")

    def test_delivery_path_is_immutable_and_returns_recall_only_metadata(self) -> None:
        database_fixture = SQLITE_FIXTURE_ROOT / "synthetic-standard.sqlite"
        contract_fixture = SQLITE_FIXTURE_ROOT / "synthetic-standard.contract.json"
        with tempfile.TemporaryDirectory() as raw:
            delivery = Path(raw)
            database = delivery / "semantic-index.sqlite"
            contract = delivery / "RETRIEVAL_V2_CONTRACT.json"
            shutil.copyfile(database_fixture, database)
            shutil.copyfile(contract_fixture, contract)
            before = database.read_bytes()
            result = validate_retrieval_v2_delivery_path(
                delivery,
                test_only_allow_synthetic_fixture=True,
            )
            self.assertEqual(result["status"], "test_only")
            self.assertEqual(result["state"], "test_only")
            self.assertTrue(result["test_only"])
            self.assertFalse(result["production_ready"])
            self.assertTrue(result["recall_only"])
            self.assertTrue(result["candidate_search"])
            self.assertFalse(result["auto_edit"])
            self.assertFalse(result["auto_edit_eligible"])
            self.assertEqual(result["index_status"], "index_limited")
            self.assertFalse(result["editing_authorized"])
            self.assertTrue(result["producer_capabilities"]["auto_edit"])
            self.assertEqual(result["producer_capabilities"]["index_status"], "index_ready")
            self.assertEqual(result["acceptance"]["status"], "test_only")
            self.assertEqual(result["acceptance"]["state"], "test_only")
            self.assertFalse(result["acceptance"]["production_ready"])
            self.assertEqual(result["review_mode"], "standard")
            self.assertEqual(result["embedded_segment_count"], 1)
            self.assertEqual(database.read_bytes(), before)
            self.assertFalse((delivery / "semantic-index.sqlite-wal").exists())
            self.assertFalse((delivery / "semantic-index.sqlite-shm").exists())
            alias_result = validate_retrieval_v2_delivery(
                delivery,
                test_only_allow_synthetic_fixture=True,
            )
            self.assertEqual(alias_result["database_sha256"], result["database_sha256"])
            direct_database = delivery / "v2.sqlite"
            shutil.copyfile(database_fixture, direct_database)
            readonly_result = validate_retrieval_v2_database_readonly(
                direct_database,
                contract=contract,
                test_only_allow_synthetic_fixture=True,
            )
            self.assertEqual(readonly_result["build_id"], result["build_id"])

    def test_production_delivery_rejects_generic_model_and_seam_is_marked_test_only(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            delivery = Path(raw)
            self._copy_synthetic_delivery(delivery)
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError,
                "exact approved SigLIP2 model contract",
            ):
                validate_retrieval_v2_delivery_path(delivery)
            result = validate_retrieval_v2_delivery_path(
                delivery,
                test_only_allow_synthetic_fixture=True,
            )
            self.assertEqual(result["status"], "test_only")
            self.assertEqual(result["state"], "test_only")
            self.assertTrue(result["test_only"])
            self.assertFalse(result["production_ready"])
            self.assertFalse(result["auto_edit"])
            self.assertFalse(result["auto_edit_eligible"])
            self.assertFalse(result["editing_authorized"])

    def test_required_runs_must_be_parsed_error_free_and_schema_valid_after_rehash(self) -> None:
        mutations = {
            "failed_status": (
                "UPDATE native_video_runs SET status='failed' WHERE role='generator'",
                "successfully parsed",
            ),
            "non_empty_error": (
                "UPDATE native_video_runs SET error_json='{\"error\":\"boom\"}' WHERE role='generator'",
                "contains an error",
            ),
            "empty_report": (
                "UPDATE native_video_runs SET parsed_output_json='{}' WHERE role='generator'",
                "role schema",
            ),
            "conflicting_runtime_modes": (
                "UPDATE native_video_runs SET runtime_config_json='{" +
                "\"review_mode\":\"standard\",\"config\":{\"review_mode\":\"fast\"}}' "
                "WHERE role='generator'",
                "review_mode fields disagree",
            ),
        }
        for name, (statement, message) in mutations.items():
            with self.subTest(mutation=name), tempfile.TemporaryDirectory() as raw:
                delivery = Path(raw)
                database, contract = self._copy_synthetic_delivery(delivery)
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute(statement)
                    connection.commit()
                self._refresh_synthetic_hashes(database, contract)
                with self.assertRaisesRegex(RetrievalV2DeliveryError, message):
                    validate_retrieval_v2_delivery_path(
                        delivery,
                        test_only_allow_synthetic_fixture=True,
                    )

    def test_runtime_binding_accepts_flat_v9_config_without_loosening_identity(self) -> None:
        schema_sha = "a" * 64
        plan_sha = "b" * 64
        row = {
            "schema_sha256": schema_sha,
            "segment_plan_sha256": plan_sha,
            "model_id": "Qwen/Qwen3.5-9B",
            "model_revision": "c" * 40,
        }
        flat = {
            "role_schema_sha256": schema_sha,
            "segment_plan_sha256": plan_sha,
            "model_id": row["model_id"],
            "model_revision": row["model_revision"],
            "role": "generator",
            "review_mode": "fast",
        }
        retrieval_v2._validate_runtime_binding(
            row, flat, role="generator", review_mode="fast"
        )
        wrapped = {"schema_sha256": schema_sha, "config": flat}
        retrieval_v2._validate_runtime_binding(
            row, wrapped, role="generator", review_mode="fast"
        )
        for field, wrong in (
            ("role_schema_sha256", "d" * 64),
            ("segment_plan_sha256", "e" * 64),
            ("model_revision", "f" * 40),
            ("review_mode", "standard"),
        ):
            with self.subTest(field=field):
                altered = {**flat, field: wrong}
                with self.assertRaises(RetrievalV2DeliveryError):
                    retrieval_v2._validate_runtime_binding(
                        row, altered, role="generator", review_mode="fast"
                    )
        with self.assertRaisesRegex(RetrievalV2DeliveryError, "schema hash"):
            retrieval_v2._validate_runtime_binding(
                row,
                {**flat, "schema_sha256": "0" * 64},
                role="generator",
                review_mode="fast",
            )

    def test_closed_delivery_rejects_external_symlink_and_dangling_sidecar_paths(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            workspace = Path(raw)
            delivery = workspace / "delivery"
            delivery.mkdir()
            outside_contract = workspace / "outside-contract.json"
            shutil.copyfile(
                SQLITE_FIXTURE_ROOT / "synthetic-standard.contract.json",
                outside_contract,
            )
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError,
                "inside the delivery path",
            ):
                validate_retrieval_v2_delivery_path(
                    delivery,
                    contract_path=outside_contract,
                    test_only_allow_synthetic_fixture=True,
                )

            symlink_delivery = workspace / "symlink-contract"
            symlink_delivery.mkdir()
            (symlink_delivery / "RETRIEVAL_V2_CONTRACT.json").symlink_to(
                outside_contract
            )
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError,
                "non-symlink",
            ):
                validate_retrieval_v2_delivery_path(
                    symlink_delivery,
                    test_only_allow_synthetic_fixture=True,
                )

            database_delivery = workspace / "database-symlink"
            database_delivery.mkdir()
            contract = database_delivery / "RETRIEVAL_V2_CONTRACT.json"
            shutil.copyfile(outside_contract, contract)
            real_dir = database_delivery / "real"
            real_dir.mkdir()
            real_database = real_dir / "semantic-index.sqlite"
            shutil.copyfile(
                SQLITE_FIXTURE_ROOT / "synthetic-standard.sqlite",
                real_database,
            )
            database_link = database_delivery / "semantic-index.sqlite"
            database_link.symlink_to(real_database)
            for kwargs in ({}, {"database_path": database_link}):
                with self.subTest(database_path=kwargs):
                    with self.assertRaisesRegex(
                        RetrievalV2DeliveryError,
                        "regular file",
                    ):
                        validate_retrieval_v2_delivery_path(
                            database_delivery,
                            test_only_allow_synthetic_fixture=True,
                            **kwargs,
                        )

            sidecar_delivery = workspace / "dangling-sidecar"
            sidecar_database, _ = self._copy_synthetic_delivery(sidecar_delivery)
            dangling = Path(str(sidecar_database) + "-wal")
            dangling.symlink_to(workspace / "missing-wal")
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError,
                "unexpected SQLite sidecar",
            ):
                validate_retrieval_v2_delivery_path(
                    sidecar_delivery,
                    test_only_allow_synthetic_fixture=True,
                )

    def test_source_database_is_rechecked_after_its_read(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            workspace = Path(raw)
            delivery = workspace / "delivery"
            delivery.mkdir()
            database, contract = self._copy_synthetic_delivery(delivery)
            source = workspace / "source.sqlite"
            shutil.copyfile(
                SQLITE_FIXTURE_ROOT / "synthetic-standard.sqlite",
                source,
            )
            source_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
            self._refresh_synthetic_hashes(
                database,
                contract,
                source_sha256=source_sha256,
            )
            original_base_content = retrieval_v2.base_content_sha256
            calls = 0

            def mutate_source_after_read(connection: sqlite3.Connection) -> str:
                nonlocal calls
                calls += 1
                value = original_base_content(connection)
                if calls == 2:
                    source.write_bytes(source.read_bytes() + b"changed-after-read")
                return value

            with patch.object(
                retrieval_v2,
                "base_content_sha256",
                side_effect=mutate_source_after_read,
            ):
                with self.assertRaisesRegex(
                    RetrievalV2DeliveryError,
                    "changed during read-only validation",
                ):
                    validate_retrieval_v2_delivery_path(
                        delivery,
                        source_database=source,
                        test_only_allow_synthetic_fixture=True,
                    )

    def test_float16_norm_accepts_round_trip_and_rejects_two_percent_window(self) -> None:
        for value in (0.99, 1.01):
            blob = struct.pack("<e", value)
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    RetrievalV2DeliveryError,
                    "L2 norm is outside bounds",
                ):
                    _validate_vector(
                        blob,
                        hashlib.sha256(blob).hexdigest(),
                        1,
                    )
        blob = struct.pack("<e", 1.0)
        self.assertEqual(
            _validate_vector(blob, hashlib.sha256(blob).hexdigest(), 1),
            1.0,
        )

    def test_delivery_rejects_database_hash_before_database_inspection(self) -> None:
        contract = self._fixture("standard.contract.json")
        with tempfile.TemporaryDirectory() as raw:
            delivery = Path(raw)
            (delivery / "semantic-index.sqlite").write_bytes(b"not-a-database")
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError, "external contract database SHA"
            ):
                validate_retrieval_v2_delivery_path(
                    delivery,
                    contract=contract,
                    test_only_allow_synthetic_fixture=True,
                )

    def test_delivery_strict_load_precedes_missing_database(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            delivery = Path(raw)
            duplicate_contract = delivery / "RETRIEVAL_V2_CONTRACT.json"
            duplicate_contract.write_bytes(
                b'{"format":"native-video-retrieval-contract-2",'
                b'"format":"native-video-retrieval-contract-2"}'
            )
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError, "duplicate JSON key"
            ):
                validate_retrieval_v2_delivery_path(delivery)
            with self.assertRaisesRegex(
                RetrievalV2DeliveryError, "duplicate JSON key"
            ):
                validate_retrieval_v2_database_readonly(
                    delivery / "v2.sqlite",
                    contract=duplicate_contract,
                )


if __name__ == "__main__":
    unittest.main()
