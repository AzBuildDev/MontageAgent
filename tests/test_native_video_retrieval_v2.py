from __future__ import annotations

from contextlib import closing
import copy
import json
from pathlib import Path
import sqlite3
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from unittest import mock

from scripts.build_native_video_editing_index import build_editing_index_copy
from scripts.build_native_video_retrieval_v2 import build_retrieval_v2_index_copy
from scripts.native_video_contract import Conflict
from scripts.native_video_retrieval_contract import canonical_sha256
from scripts.native_video_migrations import sha256_file
from scripts.native_video_editing_evidence import decode_chunk_frames
from scripts.native_video_editing_policy import report_completeness_dispute
from scripts.native_video_executables import resolve_media_executable
from scripts.native_video_pipeline import run_directory
from scripts.native_video_retrieval_v2 import (
    RETRIEVAL_V2_CONTRACT_VERSION,
    RetrievalV2ContractError,
    adjudication_status_rule,
    build_retrieval_v2_contract_document,
    canonical_adjudication_reasons,
    load_retrieval_v2_contract,
    strict_json_loads,
    validate_retrieval_v2_contract_document,
)
from scripts.search_native_video_retrieval_v2 import (
    RetrievalV2SearchError,
    search_retrieval_v2_index_readonly,
    validate_retrieval_v2_database_readonly,
)
from tests.test_native_video_retrieval_production import (
    NativeVideoRetrievalProductionTests,
    RGBOnlyEncoder,
)
from tests.test_native_video_v9_editing_index import RoleBackend
from tests.native_video_claim_fixtures import valid_role_report


class CompletenessRoleBackend(RoleBackend):
    """Real-video backend used only for the pipeline→v9→v2 regressions.

    It returns the same schema-valid evidence as the existing synthetic
    backend, then introduces one narrowly-scoped completeness defect.  The
    temporal lists stay equal so the aggregate report remains valid; the
    defect is therefore observable as a policy reason rather than as a
    malformed aggregate.
    """

    def __init__(self, defect: str):
        super().__init__(
            {
                "generator": "static",
                "blind_reviewer": "static",
                "adjudicator": "static",
            }
        )
        if defect not in {"report_completeness", "structured_list_asymmetry"}:
            raise ValueError(f"unsupported synthetic completeness defect: {defect}")
        self.defect = defect

    def run(self, **kwargs):
        result = super().run(**kwargs)
        report = json.loads(result.stdout)
        role = str(kwargs["role"])
        if role in {"generator", "blind_reviewer"}:
            # Keep temporal segments equivalent.  Their top-level structured
            # lists are intentionally edited below to exercise the policy.
            report["subjects"] = []
            report["temporal_segments"][0]["subjects"] = []
        if self.defect == "report_completeness":
            if role == "generator":
                report["summary"] = "A snowy mountain is visible."
            else:
                report["summary"] = "Visible outdoor test scene."
        else:
            report["summary"] = "Visible outdoor test scene."
            report["actions"] = []
            report["temporal_segments"][0]["actions"] = []
            if role == "blind_reviewer":
                report["actions"] = ["walking"]
        return replace(result, stdout=json.dumps(report, ensure_ascii=False))


class NativeVideoRetrievalV2Tests(unittest.TestCase):
    """Isolated v2 build/search coverage; no production database is opened."""

    @staticmethod
    def _helper() -> NativeVideoRetrievalProductionTests:
        return NativeVideoRetrievalProductionTests(
            "test_pooling_normalizes_frames_before_mean_and_final_l2"
        )

    def _source_for_mode(
        self,
        directory: Path,
        mode: str,
        *,
        conflict: bool = False,
    ) -> tuple[Path, Path, dict[str, object]]:
        helper = self._helper()
        source, _video, frames = helper.make_source(directory)
        model_id = "test/local-pixel-model"
        revision = "1" * 40
        review_model_id = "test/local-review-model"
        review_revision = "2" * 40
        with closing(sqlite3.connect(source)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute(
                """
                UPDATE native_video_attempts
                SET primary_model_id=?,primary_model_revision=?,
                    review_model_id=?,review_model_revision=?,
                    current_reviewer_run_id=NULL,current_adjudicator_run_id=NULL
                """,
                (model_id, revision, review_model_id, review_revision),
            )
            run_rows = connection.execute(
                "SELECT * FROM native_video_runs ORDER BY run_id"
            ).fetchall()
            generator_report = valid_role_report(1.0, frame_ids=("f000",))
            reviewer_report = valid_role_report(
                1.0,
                frame_ids=("f000",),
                day_night="night" if conflict else "day",
            )
            for row in run_rows:
                report = generator_report if row["role"] == "generator" else reviewer_report
                row_model_id = model_id if row["role"] == "generator" else review_model_id
                row_revision = revision if row["role"] == "generator" else review_revision
                runtime = json.loads(row["runtime_config_json"])
                runtime["review_mode"] = mode
                connection.execute(
                    """
                    UPDATE native_video_runs
                    SET model_id=?,model_revision=?,runtime_config_json=?,
                        raw_output_json=?,parsed_output_json=?
                    WHERE run_id=?
                    """,
                    (
                        row_model_id,
                        row_revision,
                        json.dumps(runtime, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(report, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(report, ensure_ascii=False, separators=(",", ":")),
                        row["run_id"],
                    ),
                )

            # The test fixture starts with all three roles.  Reduce it to the
            # exact role set that a real mode would have produced.
            if mode == "fast":
                connection.execute(
                    "UPDATE native_video_reports SET reviewer_run_id=NULL,adjudication_run_id=NULL"
                )
                connection.execute(
                    "UPDATE native_video_chunks SET reviewer_run_id=NULL,adjudicator_run_id=NULL"
                )
                connection.execute(
                    "DELETE FROM native_video_runs WHERE role IN ('blind_reviewer','adjudicator')"
                )
                connection.execute(
                    "UPDATE native_video_editing_segments SET provenance_json=?",
                    (json.dumps({"chunk_id": "chunk-0", "attempt_id": "attempt"}),),
                )
                semantic_status, editing_status = "unverified", "index_limited"
            elif mode == "standard" or not conflict:
                connection.execute(
                    "UPDATE native_video_reports SET adjudication_run_id=NULL"
                )
                connection.execute(
                    "UPDATE native_video_chunks SET adjudicator_run_id=NULL"
                )
                connection.execute(
                    "DELETE FROM native_video_runs WHERE role='adjudicator'"
                )
                semantic_status, editing_status = "machine_reviewed", "index_ready"
            else:
                semantic_status, editing_status = "needs_review", "index_limited"
            connection.execute(
                "UPDATE native_video_attempts SET current_generator_run_id=?",
                ("run-0-generator",),
            )
            if mode != "fast":
                connection.execute(
                    "UPDATE native_video_attempts SET current_reviewer_run_id=?",
                    ("run-0-blind_reviewer",),
                )
            if mode == "conflict_review" and conflict:
                connection.execute(
                    "UPDATE native_video_attempts SET current_adjudicator_run_id=?",
                    ("run-0-adjudicator",),
                )
                connection.execute(
                    """
                    INSERT INTO native_video_conflicts(
                        clip_id,attempt_id,chunk_id,conflict_index,kind,field,detail
                    ) VALUES (?,?,?,?,?,?,?)
                    """,
                    (
                        "clip",
                        "attempt",
                        "chunk-0",
                        0,
                        "soft",
                        "claims.day_night",
                        "generator='day'; reviewer='night'",
                    ),
                )
            connection.execute(
                "UPDATE native_video_reports SET final_status=?,final_report_json=?",
                (
                    semantic_status,
                    json.dumps(generator_report, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            connection.execute(
                """
                UPDATE native_video_editing_indexes
                SET semantic_status=?,editing_status=?
                WHERE is_current=1
                """,
                (semantic_status, editing_status),
            )
            connection.commit()
        lock, _asset = helper.make_bundle_lock(directory)
        return source, lock, frames

    def _build(self, directory: Path, mode: str, *, conflict: bool = False):
        source, lock, frames = self._source_for_mode(
            directory, mode, conflict=conflict
        )
        output = directory / f"{mode}.sqlite"
        contract_path = directory / f"{mode}.contract.json"
        summary_path = directory / f"{mode}.summary.json"
        encoder = RGBOnlyEncoder()
        helper = self._helper()
        # This unit fixture intentionally models only the v2 role/storage
        # rows.  The standalone builder's complete v9 gate is exercised by
        # the dedicated preflight tests below; inject its accepted result so
        # these mode/search tests remain focused on v2 semantics.
        preflight = {
            "source_database_sha256": sha256_file(source),
            "receipt_path": "unit-test-v9-acceptance.json",
            "receipt_sha256": "a" * 64,
            "audit": {},
        }
        with mock.patch(
            "scripts.build_native_video_retrieval_v2._strict_v9_acceptance_preflight",
            return_value=preflight,
        ):
            summary = build_retrieval_v2_index_copy(
                source,
                output,
                bundle_lock=lock,
                expected_bundle_sha256="c" * 64,
                review_mode=mode,
                source_root_override=directory / "media",
                output_json=summary_path,
                output_contract=contract_path,
                encoder=encoder,
                decoder=helper.decoder(frames),
            )
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        return source, output, contract, encoder, summary

    def _real_v9_fixture(
        self,
        directory: Path,
        *,
        review_mode: str = "standard",
        defect: str | None = None,
    ) -> tuple[Path, Path, Path, Path]:
        """Create one closed synthetic v8 DB and its accepted v9 receipt."""

        media = directory / "media"
        media.mkdir()
        video = media / "clip.mp4"
        subprocess.run(
            [
                resolve_media_executable("ffmpeg"),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=64x64:r=4:d=2",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(video),
            ],
            check=True,
        )
        source = directory / "source.sqlite"
        backend = (
            CompletenessRoleBackend(defect)
            if defect is not None
            else RoleBackend(
                {
                    "generator": "moving",
                    "blind_reviewer": "moving",
                    "adjudicator": "moving",
                }
            )
        )
        run_directory(
            media,
            source,
            backend=backend,
            primary_model=("test/local-generator", "1" * 40),
            review_model=("test/local-reviewer", "2" * 40),
            source_root_id="fixture-root",
            chunk_seconds=2.0,
            overlap_seconds=0.0,
            fps=2.0,
            max_edge=64,
            review_mode=review_mode,
        )
        v9 = directory / "v9.sqlite"
        delivery = directory / "v9-delivery"
        acceptance = build_editing_index_copy(
            source,
            v9,
            source_root_override=media,
            output_dir=delivery,
        )
        self.assertTrue(acceptance["acceptance_passed"])
        receipt = delivery / "FINAL_V9_EDITING_INDEX_ACCEPTANCE.json"
        self.assertTrue(receipt.is_file())
        return source, v9, media, receipt

    def _real_v2_build(
        self,
        directory: Path,
        *,
        v9: Path,
        media: Path,
        receipt: Path,
        review_mode: str,
    ) -> tuple[dict[str, object], dict[str, object]]:
        helper = self._helper()
        lock, _asset = helper.make_bundle_lock(directory)
        contract_path = directory / "v2.contract.json"
        summary_path = directory / "v2.summary.json"
        summary = build_retrieval_v2_index_copy(
            v9,
            directory / "v2.sqlite",
            bundle_lock=lock,
            expected_bundle_sha256="c" * 64,
            review_mode=review_mode,
            v9_acceptance_receipt=receipt,
            source_root_override=media,
            output_json=summary_path,
            output_contract=contract_path,
            encoder=RGBOnlyEncoder(),
            decoder=decode_chunk_frames,
        )
        return summary, json.loads(contract_path.read_text(encoding="utf-8"))

    def test_fast_pipeline_v9_v2_is_completed_but_recall_only(self) -> None:
        """Fast mode is executable-complete while remaining semantically unverified."""

        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, v9, media, receipt = self._real_v9_fixture(
                directory,
                review_mode="fast",
            )
            with closing(sqlite3.connect(source)) as connection:
                connection.row_factory = sqlite3.Row
                attempt = connection.execute(
                    "SELECT status,current_reviewer_run_id,current_adjudicator_run_id "
                    "FROM native_video_attempts"
                ).fetchone()
                self.assertEqual(
                    tuple(attempt),
                    ("completed", None, None),
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT final_status FROM native_video_reports WHERE is_current=1"
                    ).fetchone()[0],
                    "unverified",
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT GROUP_CONCAT(role, ',') FROM native_video_runs"
                    ).fetchone()[0],
                    "generator",
                )

            with closing(sqlite3.connect(v9)) as connection:
                connection.row_factory = sqlite3.Row
                editing = connection.execute(
                    "SELECT a.status,i.semantic_status,i.editing_status "
                    "FROM native_video_attempts AS a "
                    "JOIN native_video_editing_indexes AS i "
                    "ON i.attempt_id=a.attempt_id AND i.is_current=1"
                ).fetchone()
                self.assertEqual(
                    tuple(editing),
                    ("completed", "unverified", "index_limited"),
                )

            summary, contract = self._real_v2_build(
                directory,
                v9=v9,
                media=media,
                receipt=receipt,
                review_mode="fast",
            )
            self.assertTrue(summary["v2_accepted"])
            self.assertFalse(contract["capabilities"]["auto_edit"])
            self.assertTrue(contract["capabilities"]["candidate_search"])
            self.assertEqual(
                contract["capabilities"]["index_status"],
                "index_limited",
            )
            segment = contract["coverage"]["segments"][0]
            self.assertEqual(segment["required_roles"], ["generator"])
            self.assertEqual(segment["completed_roles"], ["generator"])
            self.assertEqual(segment["semantic_status"], "unverified")
            self.assertEqual(segment["editing_status"], "index_limited")
            self.assertFalse(segment["auto_edit_eligible"])

            output = directory / "v2.sqlite"
            before = output.read_bytes()
            checked = validate_retrieval_v2_database_readonly(
                output,
                contract=contract,
            )
            self.assertEqual(checked["review_mode"], "fast")
            self.assertFalse(checked["auto_edit"])
            self.assertEqual(checked["index_status"], "index_limited")
            result = search_retrieval_v2_index_readonly(
                output,
                contract=contract,
                encoder=RGBOnlyEncoder(),
                query="snowy road",
                top_k=1,
            )
            self.assertEqual(result["result_count"], 1)
            self.assertEqual(result["index_status"], "index_limited")
            self.assertFalse(result["auto_edit"])
            self.assertEqual(
                result["database_sha256_before"],
                result["database_sha256_after"],
            )
            self.assertEqual(output.read_bytes(), before)

    def test_fast_standalone_builder_fail_closed_without_outputs(self) -> None:
        """Malformed/missing reports and stale generation identity never publish v2."""

        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, clean_v9, media, clean_receipt = self._real_v9_fixture(
                directory,
                review_mode="fast",
            )
            lock, _asset = self._helper().make_bundle_lock(directory)

            tamper_cases = {
                "malformed_report": (
                    "UPDATE native_video_reports SET final_report_json=?",
                    "{",
                    None,
                ),
                "missing_report": (
                    "DELETE FROM native_video_reports WHERE is_current=1",
                    None,
                    None,
                ),
                "prompt_sha256": (
                    "UPDATE native_video_attempts SET prompt_sha256=?",
                    "0" * 64,
                    "stale generation prompt",
                ),
                "schema_sha256": (
                    "UPDATE native_video_attempts SET schema_sha256=?",
                    "0" * 64,
                    "stale dynamic schema bundle",
                ),
                "max_tokens": (
                    "UPDATE native_video_attempts SET max_tokens=?",
                    4097,
                    "stale max-token generation profile",
                ),
            }
            for name, (statement, value, expected_detail) in tamper_cases.items():
                with self.subTest(identity=name):
                    tampered = directory / f"fast-tampered-{name}.sqlite"
                    shutil.copy2(clean_v9, tampered)
                    with closing(sqlite3.connect(tampered)) as connection:
                        if value is None:
                            connection.execute(statement)
                        else:
                            connection.execute(statement, (value,))
                        connection.commit()

                    # Rebind only the v9 database hash so the failure proves
                    # the requested current-report/generation gate, rather
                    # than merely detecting that the SQLite bytes changed.
                    receipt_payload = json.loads(
                        clean_receipt.read_text(encoding="utf-8")
                    )
                    receipt_payload["v9_database_sha256"] = sha256_file(tampered)
                    receipt = directory / f"fast-{name}.receipt.json"
                    receipt.write_text(
                        json.dumps(
                            receipt_payload,
                            ensure_ascii=False,
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )

                    output = directory / f"must-not-be-created-fast-{name}.sqlite"
                    summary = directory / f"fast-{name}.summary.json"
                    contract = directory / f"fast-{name}.contract.json"
                    with self.assertRaises(ValueError) as raised:
                        build_retrieval_v2_index_copy(
                            tampered,
                            output,
                            bundle_lock=lock,
                            expected_bundle_sha256="c" * 64,
                            review_mode="fast",
                            v9_acceptance_receipt=receipt,
                            source_root_override=media,
                            output_json=summary,
                            output_contract=contract,
                            encoder=RGBOnlyEncoder(),
                            decoder=decode_chunk_frames,
                        )
                    if expected_detail is not None:
                        self.assertIn(expected_detail, str(raised.exception))
                    self.assertFalse(output.exists())
                    self.assertFalse(summary.exists())
                    self.assertFalse(contract.exists())

    def test_v2_strict_loader_rejects_duplicate_keys_at_any_nesting_level(self) -> None:
        for payload in (
            b'{"a":1,"a":2}',
            b'{"outer":{"a":1,"a":2}}',
            b'{"values":[{"a":1,"a":2}]}',
            b'{"number":NaN}',
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(RetrievalV2ContractError):
                    strict_json_loads(payload, label="adversarial v2 JSON")

    def test_searcher_rejects_duplicate_contract_before_database_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            contract = directory / "duplicate.contract.json"
            contract.write_bytes(
                b'{"format":"native-video-retrieval-contract-2",'
                b'"format":"native-video-retrieval-contract-2"}'
            )
            missing_database = directory / "must-not-be-inspected.sqlite"
            with self.assertRaisesRegex(
                RetrievalV2SearchError, "external contract is invalid"
            ):
                validate_retrieval_v2_database_readonly(
                    missing_database, contract=contract
                )
            with self.assertRaisesRegex(
                RetrievalV2SearchError, "external contract is invalid"
            ):
                search_retrieval_v2_index_readonly(
                    missing_database,
                    contract=contract,
                    encoder=RGBOnlyEncoder(),
                    query="fixture",
                    top_k=1,
                )
            with self.assertRaises(RetrievalV2ContractError):
                load_retrieval_v2_contract(contract)

    def test_adjudication_reasons_are_closed_and_canonical_per_segment(self) -> None:
        reasons = canonical_adjudication_reasons(
            review_mode="conflict_review",
            conflicts=(
                Conflict("soft", "claims.day_night", "day/night"),
                Conflict("hard", "claims.people_presence", "present/absent"),
                Conflict("provenance", "role_completeness", "missing role"),
                Conflict("provenance", "report_completeness", "missing report"),
            ),
            generator={"subjects": ["snow"], "actions": [], "visible_text": [], "quality_issues": []},
            reviewer={"subjects": [], "actions": [], "visible_text": [], "quality_issues": []},
        )
        self.assertEqual(
            reasons,
            (
                "hard_conflict",
                "soft_conflict",
                "role_completeness",
                "report_completeness",
                "structured_list_asymmetry",
            ),
        )

    def test_coastal_city_summary_is_not_a_closed_completeness_category(self) -> None:
        report = valid_role_report(
            10.0,
            semantic_labels=("buildings", "town_or_residential", "water_or_lake"),
        )
        report["summary"] = "A coastal city seen from above."
        report["subjects"] = []
        self.assertFalse(report_completeness_dispute(report, report))
        self.assertNotIn(
            "report_completeness",
            canonical_adjudication_reasons(
                review_mode="conflict_review",
                conflicts=(),
                generator=report,
                reviewer=report,
            ),
        )

    def test_each_adjudication_reason_builds_a_truthful_deterministic_contract(self) -> None:
        """Every closed reason is representable without inflating conflicts."""

        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, _output, base, _encoder, _summary = self._build(
                directory, "conflict_review", conflict=True
            )
            reason_cases = {
                "hard_conflict": (1, "rejected_machine_conflict"),
                "soft_conflict": (1, "needs_review"),
                "role_completeness": (0, "unverified"),
                "report_completeness": (0, "unverified"),
                "structured_list_asymmetry": (0, "needs_review"),
            }
            for reason, (conflict_count, semantic_status) in reason_cases.items():
                with self.subTest(reason=reason):
                    coverage = copy.deepcopy(base["coverage"])
                    segment = coverage["segments"][0]
                    segment["conflict_count"] = conflict_count
                    segment["adjudication_reasons"] = [reason]
                    segment["adjudicator_required"] = True
                    segment["required_roles"] = [
                        "generator",
                        "blind_reviewer",
                        "adjudicator",
                    ]
                    segment["completed_roles"] = list(segment["required_roles"])
                    segment["semantic_status"] = semantic_status
                    segment["editing_status"] = "index_limited"
                    segment["auto_edit_eligible"] = False
                    capabilities = copy.deepcopy(base["capabilities"])
                    capabilities["auto_edit"] = False
                    capabilities["index_status"] = "index_limited"
                    first = build_retrieval_v2_contract_document(
                        base_database_sha256=base["base_database_sha256"],
                        database_sha256=base["database_sha256"],
                        build_id=base["build_id"],
                        review_mode="conflict_review",
                        model_contract=base["model"],
                        coverage=coverage,
                        build=base["build"],
                        capabilities=capabilities,
                    )
                    second = build_retrieval_v2_contract_document(
                        base_database_sha256=base["base_database_sha256"],
                        database_sha256=base["database_sha256"],
                        build_id=base["build_id"],
                        review_mode="conflict_review",
                        model_contract=base["model"],
                        coverage=coverage,
                        build=base["build"],
                        capabilities=capabilities,
                    )
                    self.assertEqual(first, second)
                    self.assertEqual(
                        first["coverage"]["segments"][0]["adjudication_reasons"],
                        [reason],
                    )
                    self.assertEqual(
                        first["coverage"]["segments"][0]["conflict_count"],
                        1 if reason in {"hard_conflict", "soft_conflict"} else 0,
                    )
                    self.assertTrue(
                        validate_retrieval_v2_contract_document(first)
                    )

    def test_frozen_status_priority_is_shared_by_builder_and_validator(self) -> None:
        """Mac-frozen reason priority rejects every lower-priority status leak."""

        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, _output, base, _encoder, _summary = self._build(
                directory, "conflict_review", conflict=True
            )

            def build_with(
                *,
                reasons: list[str],
                semantic_status: str,
                editing_status: str = "index_limited",
                auto_edit_eligible: bool = False,
                conflict_count: int = 0,
                failing_identity: bool = False,
            ) -> dict[str, object]:
                coverage = copy.deepcopy(base["coverage"])
                segment = coverage["segments"][0]
                segment.update(
                    conflict_count=conflict_count,
                    adjudication_reasons=reasons,
                    semantic_status=semantic_status,
                    editing_status=editing_status,
                    auto_edit_eligible=auto_edit_eligible,
                    adjudicator_required=True,
                    required_roles=["generator", "blind_reviewer", "adjudicator"],
                    completed_roles=["generator", "blind_reviewer", "adjudicator"],
                )
                if failing_identity:
                    segment.update(
                        clip_id="c2b0680a0faf73079ee7ed04db67b7621573f3af9ce9d27f8fbf9ca72d5a7acc",
                        attempt_id="b9bd752d-b5a1-40e1-a003-7815a272801b",
                        segment_index=0,
                    )
                capabilities = copy.deepcopy(base["capabilities"])
                capabilities.update(auto_edit=False, index_status="index_limited")
                return build_retrieval_v2_contract_document(
                    base_database_sha256=base["base_database_sha256"],
                    database_sha256=base["database_sha256"],
                    build_id=base["build_id"],
                    review_mode="conflict_review",
                    model_contract=base["model"],
                    coverage=coverage,
                    build=base["build"],
                    capabilities=capabilities,
                )

            with self.assertRaisesRegex(
                RetrievalV2ContractError,
                "completeness reasons must remain unverified",
            ):
                build_with(
                    reasons=["report_completeness"],
                    semantic_status="needs_review",
                )
            self.assertTrue(
                validate_retrieval_v2_contract_document(
                    build_with(
                        reasons=["report_completeness"],
                        semantic_status="unverified",
                    )
                )
            )
            self.assertTrue(
                validate_retrieval_v2_contract_document(
                    build_with(
                        reasons=["soft_conflict", "report_completeness"],
                        semantic_status="needs_review",
                        conflict_count=1,
                    )
                )
            )
            self.assertTrue(
                validate_retrieval_v2_contract_document(
                    build_with(
                        reasons=["hard_conflict", "report_completeness"],
                        semantic_status="rejected_machine_conflict",
                        conflict_count=1,
                    )
                )
            )
            for allowed in ("unverified", "needs_review"):
                with self.subTest(structured_list_status=allowed):
                    self.assertTrue(
                        validate_retrieval_v2_contract_document(
                            build_with(
                                reasons=["structured_list_asymmetry"],
                                semantic_status=allowed,
                            )
                        )
                    )
            with self.assertRaisesRegex(
                RetrievalV2ContractError,
                "structured_list_asymmetry requires semantic_status",
            ):
                build_with(
                    reasons=["structured_list_asymmetry"],
                    semantic_status="machine_reviewed",
                )
            self.assertTrue(
                validate_retrieval_v2_contract_document(
                    build_with(
                        reasons=[
                            "report_completeness",
                            "structured_list_asymmetry",
                        ],
                        semantic_status="unverified",
                    )
                )
            )
            with self.assertRaisesRegex(
                RetrievalV2ContractError,
                "reason-bearing status must remain index_limited",
            ):
                build_with(
                    reasons=["report_completeness"],
                    semantic_status="unverified",
                    editing_status="index_ready",
                )
            with self.assertRaisesRegex(
                RetrievalV2ContractError,
                "completeness reasons must remain unverified",
            ):
                build_with(
                    reasons=[
                        "report_completeness",
                        "structured_list_asymmetry",
                    ],
                    semantic_status="needs_review",
                    failing_identity=True,
                )

            self.assertEqual(
                adjudication_status_rule(
                    review_mode="conflict_review",
                    adjudication_reasons=(
                        "soft_conflict",
                        "report_completeness",
                    ),
                ).preferred_semantic_status,
                "needs_review",
            )

    def test_one_clip_can_publish_completeness_and_soft_segment_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, _output, base, _encoder, _summary = self._build(
                directory, "conflict_review", conflict=True
            )
            coverage = copy.deepcopy(base["coverage"])
            completeness = coverage["segments"][0]
            completeness.update(
                conflict_count=0,
                adjudication_reasons=["report_completeness"],
                semantic_status="unverified",
                editing_status="index_limited",
                auto_edit_eligible=False,
            )
            soft = copy.deepcopy(completeness)
            soft.update(
                segment_index=int(completeness["segment_index"]) + 1,
                conflict_count=1,
                adjudication_reasons=["soft_conflict"],
                semantic_status="needs_review",
            )
            soft["run_ids"] = {
                role: run_id + "-soft"
                for role, run_id in soft["run_ids"].items()
            }
            coverage["segments"] = [completeness, soft]
            coverage["required_segment_count"] = 2
            coverage["completed_segment_count"] = 2
            build = copy.deepcopy(base["build"])
            build["expected_segment_count"] = 2
            build["embedded_segment_count"] = 2
            capabilities = copy.deepcopy(base["capabilities"])
            capabilities.update(auto_edit=False, index_status="index_limited")
            document = build_retrieval_v2_contract_document(
                base_database_sha256=base["base_database_sha256"],
                database_sha256=base["database_sha256"],
                build_id=base["build_id"],
                review_mode="conflict_review",
                model_contract=base["model"],
                coverage=coverage,
                build=build,
                capabilities=capabilities,
            )
            self.assertTrue(validate_retrieval_v2_contract_document(document))
            statuses = [
                (segment["semantic_status"], segment["editing_status"])
                for segment in document["coverage"]["segments"]
            ]
            self.assertEqual(
                statuses,
                [("unverified", "index_limited"), ("needs_review", "index_limited")],
            )

    def test_each_mode_promotes_and_searches_without_touching_source_or_output_schema(self) -> None:
        for mode in ("fast", "standard", "conflict_review"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as raw:
                directory = Path(raw)
                source, output, contract, encoder, summary = self._build(directory, mode)
                self.assertTrue(summary["v2_accepted"])
                self.assertEqual(contract["format"], RETRIEVAL_V2_CONTRACT_VERSION)
                self.assertEqual(contract["review_mode"], mode)
                segment = contract["coverage"]["segments"][0]
                expected_roles = ["generator"] if mode == "fast" else [
                    "generator",
                    "blind_reviewer",
                ]
                self.assertEqual(segment["required_roles"], expected_roles)
                self.assertEqual(segment["completed_roles"], expected_roles)
                self.assertEqual(set(segment["role_models"]), set(expected_roles))
                self.assertEqual(
                    contract["capabilities"]["auto_edit"], mode != "fast"
                )
                self.assertEqual(
                    contract["capabilities"]["index_status"],
                    "index_limited" if mode == "fast" else "index_ready",
                )
                before = source.read_bytes()
                checked = validate_retrieval_v2_database_readonly(
                    output, contract=contract
                )
                self.assertEqual(checked["review_mode"], mode)
                result = search_retrieval_v2_index_readonly(
                    output,
                    contract=contract,
                    encoder=encoder,
                    query="snowy road",
                    top_k=1,
                )
                self.assertEqual(result["format"], RETRIEVAL_V2_CONTRACT_VERSION)
                self.assertEqual(result["result_count"], 1)
                self.assertEqual(result["database_sha256_before"], result["database_sha256_after"])
                self.assertEqual(source.read_bytes(), before)

    def test_conflict_review_adds_adjudicator_only_for_real_conflict_and_keeps_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, output, contract, _encoder, _summary = self._build(
                directory, "conflict_review", conflict=True
            )
            segment = contract["coverage"]["segments"][0]
            self.assertEqual(
                segment["required_roles"],
                ["generator", "blind_reviewer", "adjudicator"],
            )
            self.assertTrue(segment["adjudicator_required"])
            self.assertGreaterEqual(segment["conflict_count"], 1)
            self.assertEqual(
                segment["role_models"]["adjudicator"]["model_revision"],
                "2" * 40,
            )
            validate_retrieval_v2_database_readonly(output, contract=contract)

    def test_contract_and_database_identity_tampering_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, output, contract, _encoder, _summary = self._build(
                directory, "standard"
            )
            with self.assertRaises(RetrievalV2ContractError):
                validate_retrieval_v2_contract_document(
                    {**contract, "review_mode": "fast"}
                )

            # Recompute the document hash to model a tamperer who knows the
            # JSON format.  The immutable database coverage still rejects it.
            recomputed = copy.deepcopy(contract)
            recomputed["review_mode"] = "fast"
            unsigned = dict(recomputed)
            unsigned.pop("retrieval_contract_sha256")
            recomputed["retrieval_contract_sha256"] = canonical_sha256(unsigned)
            with self.assertRaises(RetrievalV2SearchError):
                validate_retrieval_v2_database_readonly(output, contract=recomputed)

            bad_roles = copy.deepcopy(contract)
            bad_roles["coverage"]["segments"][0]["role_models"]["generator"][
                "model_revision"
            ] = "2" * 40
            unsigned = dict(bad_roles)
            unsigned.pop("retrieval_contract_sha256")
            bad_roles["retrieval_contract_sha256"] = canonical_sha256(unsigned)
            with self.assertRaises(RetrievalV2SearchError):
                validate_retrieval_v2_database_readonly(output, contract=bad_roles)

            bad_hash = copy.deepcopy(contract)
            bad_hash["database_sha256"] = "e" * 64
            with self.assertRaises(RetrievalV2ContractError):
                validate_retrieval_v2_contract_document(bad_hash)

    def test_fast_contract_rejects_forged_status_auto_edit_and_extra_role_run(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, _output, contract, _encoder, _summary = self._build(
                directory, "fast"
            )
            for mutation in (
                lambda value: value["coverage"]["segments"][0].update(
                    semantic_status="machine_reviewed"
                ),
                lambda value: value["coverage"]["segments"][0].update(
                    editing_status="index_ready"
                ),
                lambda value: value["coverage"]["segments"][0].update(
                    auto_edit_eligible=True
                ),
                lambda value: value["capabilities"].update(
                    auto_edit=True, index_status="index_ready"
                ),
                lambda value: value["coverage"]["segments"][0]["run_ids"].update(
                    blind_reviewer="forged-review-run"
                ),
            ):
                forged = copy.deepcopy(contract)
                mutation(forged)
                with self.assertRaises(RetrievalV2ContractError):
                    validate_retrieval_v2_contract_document(forged)

    def test_v2_storage_row_keeps_frozen_v1_marker_and_never_claims_v1_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, output, contract, _encoder, _summary = self._build(
                directory, "fast"
            )
            with closing(sqlite3.connect(output)) as connection:
                row = connection.execute(
                    "SELECT contract_version FROM native_video_retrieval_builds"
                ).fetchone()
                self.assertEqual(row[0], "native-video-retrieval-contract-1")
            self.assertFalse(contract["capabilities"]["frozen_retrieval_v1_compatible"])

    def test_standalone_builder_requires_bound_v9_receipt_before_output_creation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, lock, frames = self._source_for_mode(directory, "fast")
            output = directory / "must-not-be-created.sqlite"
            with self.assertRaisesRegex(ValueError, "v9 acceptance receipt"):
                build_retrieval_v2_index_copy(
                    source,
                    output,
                    bundle_lock=lock,
                    expected_bundle_sha256="c" * 64,
                    review_mode="fast",
                    source_root_override=directory / "media",
                    encoder=RGBOnlyEncoder(),
                    decoder=self._helper().decoder(frames),
                )
            self.assertFalse(output.exists())

    def test_standalone_builder_rejects_duplicate_v9_receipt_before_output_creation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, lock, frames = self._source_for_mode(directory, "fast")
            receipt = directory / "FINAL_V9_EDITING_INDEX_ACCEPTANCE.json"
            receipt.write_bytes(b'{"artifact":"FINAL_V9_EDITING_INDEX_ACCEPTANCE",'
                                b'"artifact":"forged"}')
            output = directory / "must-not-be-created-duplicate.sqlite"
            with self.assertRaisesRegex(ValueError, "strict JSON"):
                build_retrieval_v2_index_copy(
                    source,
                    output,
                    bundle_lock=lock,
                    expected_bundle_sha256="c" * 64,
                    review_mode="fast",
                    v9_acceptance_receipt=receipt,
                    source_root_override=directory / "media",
                    encoder=RGBOnlyEncoder(),
                    decoder=self._helper().decoder(frames),
                )
            self.assertFalse(output.exists())

    def test_standalone_builder_rejects_malformed_v9_before_output_and_source_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, lock, _frames = self._source_for_mode(directory, "fast")
            source.write_bytes(b"not-a-sqlite-database")
            before = source.read_bytes()
            receipt = directory / "FINAL_V9_EDITING_INDEX_ACCEPTANCE.json"
            receipt.write_text(
                '{"artifact":"FINAL_V9_EDITING_INDEX_ACCEPTANCE"}',
                encoding="utf-8",
            )
            output = directory / "must-not-be-created-malformed.sqlite"
            with self.assertRaises(ValueError):
                build_retrieval_v2_index_copy(
                    source,
                    output,
                    bundle_lock=lock,
                    expected_bundle_sha256="c" * 64,
                    review_mode="fast",
                    v9_acceptance_receipt=receipt,
                    source_root_override=directory / "media",
                    encoder=RGBOnlyEncoder(),
                    decoder=self._helper().decoder(_frames),
                )
            self.assertFalse(output.exists())
            self.assertEqual(source.read_bytes(), before)

    def test_builder_rejects_identical_dual_models_before_encoder_loading(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, lock, frames = self._source_for_mode(directory, "standard")
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_attempts
                    SET review_model_id=primary_model_id,
                        review_model_revision=primary_model_revision
                    """
                )
                connection.execute(
                    """
                    UPDATE native_video_runs
                    SET model_id='test/local-pixel-model', model_revision=?
                    WHERE role='blind_reviewer'
                    """,
                    ("1" * 40,),
                )
                connection.commit()
            output = directory / "must-not-be-created-identical-model.sqlite"
            preflight = {
                "source_database_sha256": sha256_file(source),
                "receipt_path": "unit-test-v9-acceptance.json",
                "receipt_sha256": "a" * 64,
                "audit": {},
            }
            with mock.patch(
                "scripts.build_native_video_retrieval_v2._strict_v9_acceptance_preflight",
                return_value=preflight,
            ), mock.patch(
                "scripts.build_native_video_retrieval_v2._load_encoder",
                side_effect=AssertionError("encoder must not load"),
            ):
                with self.assertRaisesRegex(RuntimeError, "model identities must differ"):
                    build_retrieval_v2_index_copy(
                        source,
                        output,
                        bundle_lock=lock,
                        expected_bundle_sha256="c" * 64,
                        review_mode="standard",
                        source_root_override=directory / "media",
                        decoder=self._helper().decoder(frames),
                    )
            self.assertFalse(output.exists())

    def test_standalone_builder_shared_freshness_gate_rejects_prompt_schema_and_max_tokens(self) -> None:
        """A1: each current generation identity is checked before v2 output."""

        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _source, v9, media, receipt = self._real_v9_fixture(
                directory,
                review_mode="standard",
            )
            clean_summary, _clean_contract = self._real_v2_build(
                directory,
                v9=v9,
                media=media,
                receipt=receipt,
                review_mode="standard",
            )
            self.assertTrue(clean_summary["v2_accepted"])

            tamper_cases = {
                "prompt_sha256": (
                    "UPDATE native_video_attempts SET prompt_sha256=?",
                    "0" * 64,
                    "stale generation prompt",
                ),
                "schema_sha256": (
                    "UPDATE native_video_attempts SET schema_sha256=?",
                    "0" * 64,
                    "stale dynamic schema bundle",
                ),
                "max_tokens": (
                    "UPDATE native_video_attempts SET max_tokens=?",
                    4097,
                    "stale max-token generation profile",
                ),
            }
            for name, (statement, value, expected_detail) in tamper_cases.items():
                with self.subTest(identity=name):
                    tampered = directory / f"tampered-{name}.sqlite"
                    shutil.copy2(v9, tampered)
                    with closing(sqlite3.connect(tampered)) as connection:
                        connection.execute(statement, (value,))
                        connection.commit()
                    output = directory / f"must-not-be-created-{name}.sqlite"
                    with self.assertRaises(ValueError) as raised:
                        build_retrieval_v2_index_copy(
                            tampered,
                            output,
                            bundle_lock=directory / "bundle" / "bundle.lock.json",
                            expected_bundle_sha256="c" * 64,
                            review_mode="standard",
                            v9_acceptance_receipt=receipt,
                            source_root_override=media,
                            output_json=directory / f"{name}.summary.json",
                            output_contract=directory / f"{name}.contract.json",
                            encoder=RGBOnlyEncoder(),
                            decoder=decode_chunk_frames,
                        )
                    error_text = str(raised.exception)
                    self.assertIn("requires_fresh_inference", error_text)
                    self.assertIn(expected_detail, error_text)
                    self.assertFalse(output.exists())
                    self.assertFalse((directory / f"{name}.summary.json").exists())
                    self.assertFalse((directory / f"{name}.contract.json").exists())

    def test_pipeline_v9_v2_report_completeness_disables_auto_edit(self) -> None:
        """A2: a report-completeness disputed fact reaches the v2 contract."""

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            for review_mode in ("standard", "conflict_review"):
                with self.subTest(review_mode=review_mode):
                    directory = root / review_mode
                    directory.mkdir()
                    _source, v9, media, receipt = self._real_v9_fixture(
                        directory,
                        review_mode=review_mode,
                        defect="report_completeness",
                    )
                    _summary, contract = self._real_v2_build(
                        directory,
                        v9=v9,
                        media=media,
                        receipt=receipt,
                        review_mode=review_mode,
                    )
                    segment = contract["coverage"]["segments"][0]
                    self.assertIn("report_completeness", segment["adjudication_reasons"])
                    self.assertEqual(segment["conflict_count"], 0)
                    self.assertEqual(segment["semantic_status"], "unverified")
                    self.assertEqual(segment["editing_status"], "index_limited")
                    self.assertFalse(segment["auto_edit_eligible"])
                    self.assertFalse(contract["capabilities"]["auto_edit"])
                    self.assertEqual(
                        contract["capabilities"]["index_status"], "index_limited"
                    )
                    self.assertEqual(
                        segment["adjudicator_required"],
                        review_mode == "conflict_review",
                    )

    def test_pipeline_v9_v2_structured_list_asymmetry_disables_auto_edit(self) -> None:
        """A2: a structured-list asymmetry is closed without fake conflicts."""

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            for review_mode in ("standard", "conflict_review"):
                with self.subTest(review_mode=review_mode):
                    directory = root / review_mode
                    directory.mkdir()
                    _source, v9, media, receipt = self._real_v9_fixture(
                        directory,
                        review_mode=review_mode,
                        defect="structured_list_asymmetry",
                    )
                    _summary, contract = self._real_v2_build(
                        directory,
                        v9=v9,
                        media=media,
                        receipt=receipt,
                        review_mode=review_mode,
                    )
                    segment = contract["coverage"]["segments"][0]
                    self.assertIn("structured_list_asymmetry", segment["adjudication_reasons"])
                    self.assertEqual(segment["conflict_count"], 0)
                    self.assertFalse(segment["auto_edit_eligible"])
                    self.assertFalse(contract["capabilities"]["auto_edit"])
                    self.assertEqual(
                        contract["capabilities"]["index_status"], "index_limited"
                    )
                    self.assertEqual(
                        segment["adjudicator_required"],
                        review_mode == "conflict_review",
                    )

    def test_pipeline_v9_v2_clean_standard_and_conflict_review_promote(self) -> None:
        """A2 positive controls: clean dual-role modes remain promotable."""

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            for review_mode in ("standard", "conflict_review"):
                with self.subTest(review_mode=review_mode):
                    directory = root / review_mode
                    directory.mkdir()
                    _source, v9, media, receipt = self._real_v9_fixture(
                        directory,
                        review_mode=review_mode,
                    )
                    _summary, contract = self._real_v2_build(
                        directory,
                        v9=v9,
                        media=media,
                        receipt=receipt,
                        review_mode=review_mode,
                    )
                    segment = contract["coverage"]["segments"][0]
                    self.assertEqual(segment["adjudication_reasons"], [])
                    self.assertTrue(segment["auto_edit_eligible"])
                    self.assertTrue(contract["capabilities"]["auto_edit"])
                    self.assertEqual(
                        contract["capabilities"]["index_status"], "index_ready"
                    )


if __name__ == "__main__":
    unittest.main()
