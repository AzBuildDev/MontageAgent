"""Build an accepted Retrieval v2 candidate index from a v9-r2 copy.

Retrieval v2 is the production retrieval path for the selectable review modes.
It uses the same closed-copy and RGB24/float16 vector mechanics as Retrieval
v1, but validates role coverage from the selected mode and writes an
independent v2 contract.  The frozen v1 builder and its three-role gate are
not called for v2 and are not changed by this module.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Mapping

try:
    from scripts.audit_native_video_db import (
        _current_attempt_errors as _v9_current_attempt_errors,
        _editing_index_audit as _v9_editing_index_audit,
        _ffmpeg_argv_portability_errors as _v9_ffmpeg_argv_portability_errors,
        _latest_attempt_errors as _v9_latest_attempt_errors,
        _schema_contract_errors as _v9_schema_contract_errors,
    )
    from scripts.build_native_video_retrieval_index import (
        RETRIEVAL_TABLES,
        _current_segment_rows,
        _database_families_overlap,
        _database_snapshot,
        _extension_content_sha256,
        _open_readonly,
        _retrieval_schema_errors,
        _schema_object_inventory,
        _table_names,
        _upsert_model_contract,
        _validate_source_database,
        _verify_fresh_migration_delta,
        audit_retrieval_index,
    )
    from scripts.build_native_video_retrieval_production import (
        SegmentMediaBinding,
        _bundle_inventory_paths,
        _encode_rgb24_vector,
        _encoder_contract,
        _hash_source_videos,
        _load_encoder,
        _replay_rgb24,
        _receipt_tuple,
        _require_production_closed_database,
        _safe_video_path,
        _validate_role_run,
        _video_identity_map,
    )
    from scripts.native_video_contract import Conflict, compare_reports
    from scripts.native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        editing_policy_sha256,
    )
    from scripts.native_video_migrations import backup_closed_database, sha256_file
    from scripts.native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        build_receipt_sha256,
        canonical_json,
        migrate_retrieval_schema,
        parsed_outputs_sha256,
    )
    from scripts.native_video_pipeline import current_generation_freshness_errors
    from scripts.native_video_retrieval_v2 import (
        RETRIEVAL_V2_CONTRACT_VERSION,
        RETRIEVAL_V2_MODES,
        SHA256_RE,
        adjudication_status_rule,
        build_retrieval_v2_contract_document,
        canonical_adjudication_reasons,
        strict_json_loads,
        v2_build_id,
    )
    from scripts.native_video_editing_evidence import decode_chunk_frames
    from scripts.native_video_progress import emit_progress_marker
except ModuleNotFoundError:
    from audit_native_video_db import (
        _current_attempt_errors as _v9_current_attempt_errors,
        _editing_index_audit as _v9_editing_index_audit,
        _ffmpeg_argv_portability_errors as _v9_ffmpeg_argv_portability_errors,
        _latest_attempt_errors as _v9_latest_attempt_errors,
        _schema_contract_errors as _v9_schema_contract_errors,
    )
    from build_native_video_retrieval_index import (
        RETRIEVAL_TABLES,
        _current_segment_rows,
        _database_families_overlap,
        _database_snapshot,
        _extension_content_sha256,
        _open_readonly,
        _retrieval_schema_errors,
        _schema_object_inventory,
        _table_names,
        _upsert_model_contract,
        _validate_source_database,
        _verify_fresh_migration_delta,
        audit_retrieval_index,
    )
    from build_native_video_retrieval_production import (
        SegmentMediaBinding,
        _bundle_inventory_paths,
        _encode_rgb24_vector,
        _encoder_contract,
        _hash_source_videos,
        _load_encoder,
        _replay_rgb24,
        _receipt_tuple,
        _require_production_closed_database,
        _safe_video_path,
        _validate_role_run,
        _video_identity_map,
    )
    from native_video_contract import Conflict, compare_reports
    from native_video_editing_contract import EDITING_POLICY_VERSION, editing_policy_sha256
    from native_video_migrations import backup_closed_database, sha256_file
    from native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        build_receipt_sha256,
        canonical_json,
        migrate_retrieval_schema,
        parsed_outputs_sha256,
    )
    from native_video_pipeline import current_generation_freshness_errors
    from native_video_retrieval_v2 import (
        RETRIEVAL_V2_CONTRACT_VERSION,
        RETRIEVAL_V2_MODES,
        SHA256_RE,
        adjudication_status_rule,
        build_retrieval_v2_contract_document,
        canonical_adjudication_reasons,
        strict_json_loads,
        v2_build_id,
    )
    from native_video_editing_evidence import decode_chunk_frames
    from native_video_progress import emit_progress_marker


V2_VALIDATION_MARKERS = {
    "accepted": True,
    "v2_accepted": True,
    "fake_vectors": False,
    "non_production": False,
    "production_vectors": True,
    "pixel_replay_verified": True,
    "structural_pass": True,
    "frozen_retrieval_v1_compatible": False,
}
V2_FROZEN_GATES = {
    "automatic_verified_count": 0,
    "foreign_key_errors": 0,
    "integrity_check": "ok",
    "source_video_mismatch_count": 0,
    "stale_embedding_count": 0,
    "technical_failure_embedding_count": 0,
    "vector_validation_errors": 0,
}


def _mode_roles(review_mode: str) -> tuple[str, ...]:
    if review_mode == "fast":
        return ("generator",)
    return ("generator", "blind_reviewer")


def _json_object(raw: Any, *, label: str) -> dict[str, Any]:
    try:
        value = strict_json_loads(raw, label=label)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} is invalid JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{label} must be an object")
    return value


def _resolve_v9_acceptance_receipt(
    source: Path,
    requested: str | Path | None,
) -> Path:
    """Resolve the signed-by-hash v9 acceptance receipt for ``source``.

    The standalone builder cannot rely on a Desktop Bridge having performed
    the editing-index stage.  A receipt is therefore mandatory at this
    boundary.  Discovery is intentionally limited to the source directory so
    a stale receipt from another generation cannot be selected implicitly.
    """

    if requested is not None:
        path = Path(requested).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"v9 acceptance receipt does not exist: {path}")
        return path
    candidates = (
        source.parent / "EDITING_INDEX_SUMMARY.json",
        source.parent / "FINAL_V9_EDITING_INDEX_ACCEPTANCE.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise ValueError(
        "standalone v2 builder requires a v9 acceptance receipt via "
        "--v9-acceptance-receipt (or an "
        "adjacent EDITING_INDEX_SUMMARY.json/FINAL_V9_EDITING_INDEX_ACCEPTANCE.json)"
    )


def _strict_v9_acceptance_preflight(
    source: Path,
    *,
    acceptance_receipt: str | Path | None,
    source_root_override: Path | None,
) -> dict[str, Any]:
    """Run the complete read-only v9 acceptance gate before output creation.

    This deliberately calls the same strict-audit primitives used by the
    Desktop Bridge: schema, current report cohort, raw/parsed replay,
    receipts, role pointers, aggregate/rejudge recomputation, portability,
    latest-attempt, and v9 editing evidence/media replay.  The receipt is
    parsed by the common v2 loader and is bound to the exact source database
    bytes by ``v9_database_sha256``.
    """

    receipt_path = _resolve_v9_acceptance_receipt(source, acceptance_receipt)
    try:
        receipt_raw = receipt_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read v9 acceptance receipt: {receipt_path}") from exc
    try:
        receipt = _json_object(
            receipt_raw,
            label=f"v9 acceptance receipt {receipt_path.name}",
        )
    except (RuntimeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(
            "v9 acceptance receipt is not strict JSON: " + receipt_path.name
        ) from exc
    # Do not inspect the source SQLite before the receipt has passed the
    # common strict v2 decoder.  A duplicate-key receipt must fail before any
    # database gate can observe or publish an artifact.
    _require_production_closed_database(source, label="source")
    receipt_sha256 = sha256_file(receipt_path)
    errors: list[str] = []

    def require(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    def sha_field(name: str) -> str | None:
        value = receipt.get(name)
        require(
            isinstance(value, str) and SHA256_RE.fullmatch(value) is not None,
            f"receipt {name} is not a lowercase SHA-256",
        )
        return value if isinstance(value, str) else None

    def exact_zero(name: str) -> None:
        require(
            type(receipt.get(name)) is int and receipt.get(name) == 0,
            f"receipt reports non-zero {name}",
        )

    def exact_nonnegative_int(name: str) -> int | None:
        value = receipt.get(name)
        require(
            type(value) is int and value >= 0,
            f"receipt {name} is not a non-negative integer",
        )
        return value if type(value) is int else None

    require(
        receipt.get("artifact") == "FINAL_V9_EDITING_INDEX_ACCEPTANCE",
        "receipt artifact is not FINAL_V9_EDITING_INDEX_ACCEPTANCE",
    )
    require(
        receipt.get("acceptance_passed") is True,
        "v9 acceptance receipt is not accepted",
    )
    require(
        receipt.get("editing_policy_version") == EDITING_POLICY_VERSION,
        "receipt editing policy version is stale",
    )
    require(
        receipt.get("editing_policy_sha256") == editing_policy_sha256(),
        "receipt editing policy SHA-256 is stale",
    )
    receipt_source_before = sha_field("source_database_sha256_before")
    receipt_source_after = sha_field("source_database_sha256_after")
    receipt_database_sha = sha_field("v9_database_sha256")
    require(
        receipt_source_before is not None
        and receipt_source_before == receipt_source_after,
        "receipt source database hash changed during v9 build",
    )
    require(
        receipt.get("source_database_unchanged") is True,
        "receipt source_database_unchanged is not true",
    )
    require(
        receipt.get("sqlite_integrity_check") == "ok",
        "receipt SQLite integrity check is not ok",
    )
    exact_zero("foreign_key_error_count")
    require(
        type(receipt.get("before_run_count")) is int
        and type(receipt.get("after_run_count")) is int
        and receipt.get("before_run_count") == receipt.get("after_run_count"),
        "receipt model-run cohort changed during v9 build",
    )
    exact_zero("added_model_runs")
    exact_zero("automatic_verified_count")
    exact_zero("technical_failure_count")
    for name in (
        "missing_editing_index_count",
        "evidence_sha_mismatch_count",
        "technical_evidence_missing_chunk_count",
        "source_video_sha_mismatch_count",
    ):
        exact_zero(name)
    receipt_clip_count = exact_nonnegative_int("clip_count")
    receipt_segment_count = exact_nonnegative_int("segment_count")
    receipt_expected_segment_count = exact_nonnegative_int(
        "expected_segment_count"
    )
    for before, after, label in (
        ("before_run_count", "after_run_count", "model-run count"),
        ("source_database_sha256_before", "source_database_sha256_after", "source database hash"),
    ):
        require(
            receipt.get(before) == receipt.get(after),
            f"receipt {label} changed",
        )
    clip_results = receipt.get("clip_results")
    require(isinstance(clip_results, list), "receipt clip_results is not an array")
    if not isinstance(clip_results, list):
        clip_results = []
    for index, item in enumerate(clip_results):
        if not isinstance(item, dict):
            errors.append(f"receipt clip_results[{index}] is not an object")
            continue
        identity = str(item.get("relative_path") or item.get("clip_id") or index)
        require(
            item.get("source_video_unchanged") is True,
            f"receipt clip {identity} source video changed",
        )
        item_before = item.get("source_video_sha256_before")
        item_after = item.get("source_video_sha256_after")
        require(
            isinstance(item_before, str)
            and SHA256_RE.fullmatch(item_before) is not None
            and isinstance(item_after, str)
            and SHA256_RE.fullmatch(item_after) is not None
            and item_before == item_after,
            f"receipt clip {identity} source video hash changed or is invalid",
        )
        require(
            type(item.get("technical_failure_count")) is int
            and item.get("technical_failure_count") == 0
            and not item.get("technical_failures"),
            f"receipt clip {identity} has technical failures",
        )
        require(
            type(item.get("model_run_count_before")) is int
            and type(item.get("model_run_count_after")) is int
            and item.get("model_run_count_before")
            == item.get("model_run_count_after"),
            f"receipt clip {identity} model-run cohort changed",
        )
        require(
            isinstance(item.get("parsed_outputs_sha256_before"), str)
            and SHA256_RE.fullmatch(item["parsed_outputs_sha256_before"]) is not None
            and isinstance(item.get("parsed_outputs_sha256_after"), str)
            and SHA256_RE.fullmatch(item["parsed_outputs_sha256_after"]) is not None
            and item.get("parsed_outputs_sha256_before")
            == item.get("parsed_outputs_sha256_after"),
            f"receipt clip {identity} parsed-output cohort changed",
        )

    source_sha_before = sha256_file(source)
    require(
        receipt_database_sha == source_sha_before,
        "v9 acceptance receipt is not bound to the source database SHA-256",
    )

    audit: dict[str, Any] = {
        "integrity_check": None,
        "foreign_key_error_count": None,
        "generation_freshness_errors": [],
        "schema_errors": [],
        "current_attempt_errors": [],
        "ffmpeg_argv_errors": [],
        "latest_attempt_errors": [],
        "editing_index": None,
        "current_report_count": 0,
        "current_index_count": 0,
        "current_segment_count": 0,
        "current_chunk_count": 0,
    }
    try:
        # This is deliberately the same read-only generation gate used by
        # cached rejudge.  It runs before any destination copy, retrieval
        # migration, encoder load, or output JSON creation.  A stale prompt,
        # dynamic schema bundle, max-token profile, or run-level profile is a
        # hard ``requires_fresh_inference`` failure.
        try:
            with closing(_open_readonly(source)) as freshness_connection:
                freshness_errors = current_generation_freshness_errors(
                    freshness_connection
                )
        except Exception as exc:
            freshness_errors = [
                f"generation freshness gate failed: {type(exc).__name__}: {exc}"
            ]
        audit["generation_freshness_errors"] = list(freshness_errors)
        errors.extend(
            f"requires_fresh_inference: {detail}" for detail in freshness_errors
        )
        with closing(_open_readonly(source)) as connection:
            integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
            audit["integrity_check"] = integrity
            audit["foreign_key_error_count"] = len(foreign_keys)
            require(integrity == "ok", f"strict v9 audit integrity_check={integrity!r}")
            require(not foreign_keys, f"strict v9 audit found {len(foreign_keys)} foreign-key errors")

            schema_errors = _v9_schema_contract_errors(connection)
            audit["schema_errors"] = list(schema_errors)
            errors.extend(f"strict v9 schema: {error}" for error in schema_errors)

            current_reports = connection.execute(
                "SELECT clip_id,attempt_id,source_sha256,relative_path,final_status "
                "FROM native_video_reports WHERE is_current=1 ORDER BY clip_id"
            ).fetchall()
            current_indexes = connection.execute(
                "SELECT clip_id,attempt_id,source_sha256,editing_status,semantic_status,index_sha256 "
                "FROM native_video_editing_indexes WHERE is_current=1 ORDER BY clip_id"
            ).fetchall()
            current_chunks = connection.execute(
                "SELECT c.clip_id,c.attempt_id,c.chunk_id,c.chunk_index "
                "FROM native_video_chunks c JOIN native_video_reports r "
                "ON r.attempt_id=c.attempt_id WHERE r.is_current=1 "
                "ORDER BY c.clip_id,c.attempt_id,c.chunk_index"
            ).fetchall()
            current_segments = connection.execute(
                "SELECT s.clip_id,s.attempt_id,s.segment_index "
                "FROM native_video_editing_segments s JOIN native_video_editing_indexes i "
                "ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id "
                "WHERE i.is_current=1 AND i.editing_status!='technical_failure' "
                "ORDER BY s.clip_id,s.attempt_id,s.segment_index"
            ).fetchall()
            audit["current_report_count"] = len(current_reports)
            audit["current_index_count"] = len(current_indexes)
            audit["current_chunk_count"] = len(current_chunks)
            audit["current_segment_count"] = len(current_segments)
            report_by_key = {
                (str(row["clip_id"]), str(row["attempt_id"])): row
                for row in current_reports
            }
            index_by_key = {
                (str(row["clip_id"]), str(row["attempt_id"])): row
                for row in current_indexes
            }
            segment_counts: dict[tuple[str, str], int] = {}
            for row in current_segments:
                key = (str(row["clip_id"]), str(row["attempt_id"]))
                segment_counts[key] = segment_counts.get(key, 0) + 1

            def receipt_count_map(name: str) -> dict[str, int]:
                value = receipt.get(name)
                valid = isinstance(value, dict) and all(
                    isinstance(key, str)
                    and type(count) is int
                    and count >= 0
                    for key, count in value.items()
                )
                require(valid, f"receipt {name} is not a non-negative count map")
                return dict(value) if valid else {}

            receipt_editing_counts = receipt_count_map("editing_status_counts")
            receipt_semantic_counts = receipt_count_map("semantic_status_counts")
            actual_editing_counts: dict[str, int] = {}
            actual_semantic_counts: dict[str, int] = {}
            for row in current_indexes:
                editing_status = str(row["editing_status"])
                semantic_status = str(row["semantic_status"])
                actual_editing_counts[editing_status] = (
                    actual_editing_counts.get(editing_status, 0) + 1
                )
                actual_semantic_counts[semantic_status] = (
                    actual_semantic_counts.get(semantic_status, 0) + 1
                )
            require(
                receipt_editing_counts == actual_editing_counts,
                "receipt editing_status_counts does not match the current editing cohort",
            )
            require(
                receipt_semantic_counts == actual_semantic_counts,
                "receipt semantic_status_counts does not match the current editing cohort",
            )
            require(
                receipt_clip_count == len(current_reports),
                "receipt clip_count does not match the current report cohort",
            )
            require(
                receipt_segment_count == len(current_segments),
                "receipt segment_count does not match the current editing cohort",
            )
            require(
                receipt_expected_segment_count == len(current_chunks),
                "receipt expected_segment_count does not match the current chunk cohort",
            )
            receipt_clip_keys = {
                (str(item.get("clip_id")), str(item.get("attempt_id")))
                for item in clip_results
                if isinstance(item, dict)
            }
            report_clip_keys = {
                (str(row["clip_id"]), str(row["attempt_id"]))
                for row in current_reports
            }
            require(
                len(clip_results) == len(current_reports)
                and receipt_clip_keys == report_clip_keys,
                "receipt clip_results does not match the current report cohort",
            )
            for item in clip_results:
                if not isinstance(item, dict):
                    continue
                key = (str(item.get("clip_id")), str(item.get("attempt_id")))
                report_row = report_by_key.get(key)
                index_row = index_by_key.get(key)
                require(
                    report_row is not None and index_row is not None,
                    f"receipt clip {key} is not a current report/editing-index pair",
                )
                if report_row is None or index_row is None:
                    continue
                require(
                    item.get("relative_path") == report_row["relative_path"]
                    and item.get("original_final_status") == report_row["final_status"],
                    f"receipt clip {key} report identity/status differs from the current report",
                )
                require(
                    item.get("semantic_status") == index_row["semantic_status"]
                    and item.get("editing_status") == index_row["editing_status"],
                    f"receipt clip {key} status differs from the current editing index",
                )
                require(
                    item.get("index_sha256") == index_row["index_sha256"],
                    f"receipt clip {key} index SHA differs from the current editing index",
                )
                require(
                    type(item.get("segment_count")) is int
                    and item.get("segment_count") == segment_counts.get(key, 0),
                    f"receipt clip {key} segment count differs from the current editing cohort",
                )
                actual_run_count = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_runs WHERE attempt_id=?",
                        (key[1],),
                    ).fetchone()[0]
                )
                require(
                    type(item.get("model_run_count_before")) is int
                    and type(item.get("model_run_count_after")) is int
                    and item.get("model_run_count_before")
                    == item.get("model_run_count_after")
                    == actual_run_count,
                    f"receipt clip {key} model-run count differs from the current attempt",
                )
            require(bool(current_reports), "strict v9 audit has no current reports")
            report_keys = {
                (str(row["clip_id"]), str(row["attempt_id"]))
                for row in current_reports
            }
            index_keys = {
                (str(row["clip_id"]), str(row["attempt_id"]))
                for row in current_indexes
            }
            require(
                report_keys == index_keys,
                "strict v9 report/editing-index cohorts differ",
            )
            require(
                len(current_indexes) == len(current_reports),
                "strict v9 has multiple or missing current editing indexes",
            )
            require(
                len(current_segments) == len(current_chunks),
                "strict v9 editing segment/chunk cohorts differ",
            )
            for row in current_reports:
                require(
                    str(row["final_status"]) != "verified",
                    f"strict v9 report {row['relative_path']} is automatically verified",
                )
            for row in current_indexes:
                require(
                    str(row["editing_status"]) != "technical_failure",
                    f"strict v9 editing index {row['clip_id']} is technical_failure",
                )
                require(
                    str(row["source_sha256"]) == str(
                        next(
                            (
                                report["source_sha256"]
                                for report in current_reports
                                if report["clip_id"] == row["clip_id"]
                                and report["attempt_id"] == row["attempt_id"]
                            ),
                            "",
                        )
                    ),
                    f"strict v9 editing index {row['clip_id']} source hash differs from report",
                )

            if not schema_errors:
                try:
                    current_errors = _v9_current_attempt_errors(connection)
                    audit["current_attempt_errors"] = [
                        list(group) for group in current_errors
                    ]
                    labels = (
                        "chunk_plan",
                        "pointers",
                        "receipts",
                        "parsed_replay",
                        "policy",
                        "aggregate_rejudge",
                    )
                    for label, group in zip(labels, current_errors):
                        errors.extend(
                            f"strict v9 {label}: {detail}" for detail in group
                        )
                    ffmpeg_errors = _v9_ffmpeg_argv_portability_errors(connection)
                    latest_errors = _v9_latest_attempt_errors(connection)
                    audit["ffmpeg_argv_errors"] = list(ffmpeg_errors)
                    audit["latest_attempt_errors"] = list(latest_errors)
                    errors.extend(
                        f"strict v9 ffmpeg argv: {detail}" for detail in ffmpeg_errors
                    )
                    errors.extend(
                        f"strict v9 latest attempt: {detail}" for detail in latest_errors
                    )
                    editing_audit = _v9_editing_index_audit(
                        connection,
                        source_root_override=(
                            str(source_root_override) if source_root_override else None
                        ),
                        verify_media=True,
                    )
                    audit["editing_index"] = editing_audit
                    for name, value in (
                        ("missing_current_indexes", editing_audit["missing_current_indexes"]),
                        ("duplicate_current_indexes", editing_audit["duplicate_current_indexes"]),
                        ("index_sha_errors", editing_audit["index_sha_errors"]),
                        ("evidence_sha_errors", editing_audit["evidence_sha_errors"]),
                        ("policy_errors", editing_audit["policy_errors"]),
                        ("segment_errors", editing_audit["segment_errors"]),
                        ("fact_evidence_errors", editing_audit["fact_evidence_errors"]),
                        ("derivation_errors", editing_audit["derivation_errors"]),
                    ):
                        errors.extend(f"strict v9 {name}: {detail}" for detail in value)
                    for name in (
                        "source_video_sha_mismatch_count",
                        "technical_failure_count",
                    ):
                        require(
                            int(editing_audit[name]) == 0,
                            f"strict v9 editing audit reports {name}",
                        )
                    require(
                        bool(editing_audit["present"]),
                        "strict v9 editing index is absent",
                    )
                    require(
                        bool(editing_audit["media_evidence_verified"]),
                        "strict v9 media evidence replay did not pass",
                    )
                except Exception as exc:
                    errors.append(
                        f"strict v9 deep audit failed: {type(exc).__name__}: {exc}"
                    )
            else:
                errors.append("strict v9 deep audit was skipped because schema is invalid")
    except Exception as exc:
        errors.append(f"strict v9 database audit failed: {type(exc).__name__}: {exc}")

    source_sha_after = sha256_file(source)
    require(
        source_sha_after == source_sha_before,
        "source database changed during strict v9 preflight",
    )
    try:
        _require_production_closed_database(source, label="source")
    except Exception as exc:
        errors.append(f"source database is not closed after preflight: {exc}")
    if errors:
        # Keep the failure bounded and deterministic while retaining enough
        # context for the build log and handoff report.
        unique_errors = list(dict.fromkeys(errors))
        raise ValueError(
            "v2 source v9 acceptance preflight failed: "
            + "; ".join(unique_errors[:20])
        )
    return {
        "receipt_path": str(receipt_path),
        "receipt_sha256": receipt_sha256,
        "source_database_sha256": source_sha_before,
        "receipt": receipt,
        "audit": audit,
    }


def _run_report(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    role: str,
    identity: str,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    source_sha256: str,
    relative_path: str,
    source_root_id: str,
    expected_model_id: str,
    expected_model_revision: str,
    review_mode: str,
) -> tuple[sqlite3.Row, dict[str, Any]]:
    row = connection.execute(
        "SELECT * FROM native_video_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"{identity}: current {role} run is missing")
    _validate_role_run(
        row,
        role=role,
        identity=identity,
        clip_id=clip_id,
        attempt_id=attempt_id,
        chunk_id=chunk_id,
        source_sha256=source_sha256,
        relative_path=relative_path,
        source_root_id=source_root_id,
    )
    if str(row["model_id"]) != expected_model_id or str(row["model_revision"]) != expected_model_revision:
        raise RuntimeError(f"{identity}: {role} model identity mismatch")
    report = _json_object(row["parsed_output_json"], label=f"{identity}: {role} report")
    runtime = _json_object(row["runtime_config_json"], label=f"{identity}: {role} runtime")
    stored_mode = runtime.get("review_mode")
    if stored_mode is None and isinstance(runtime.get("config"), dict):
        stored_mode = runtime["config"].get("review_mode")
    if stored_mode != review_mode:
        raise RuntimeError(
            f"{identity}: {role} review_mode mismatch ({stored_mode!r} != {review_mode!r})"
        )
    return row, report


def _persisted_segment_conflicts(
    connection: sqlite3.Connection,
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    identity: str,
) -> list[Conflict]:
    """Load only the current persisted conflicts for one v2 segment.

    ``conflict_count`` is intentionally derived from this table, never from a
    fresh comparison alone.  The v9 strict audit below still proves that the
    persisted rows reproduce the current A/B reports.
    """

    rows = connection.execute(
        """
        SELECT kind,field,detail
        FROM native_video_conflicts
        WHERE clip_id=? AND attempt_id=? AND chunk_id=?
        ORDER BY conflict_index
        """,
        (clip_id, attempt_id, chunk_id),
    ).fetchall()
    conflicts: list[Conflict] = []
    for row in rows:
        kind = str(row["kind"])
        field = str(row["field"])
        detail = str(row["detail"])
        if kind not in {"hard", "soft", "provenance"}:
            raise RuntimeError(f"{identity}: persisted conflict kind is invalid")
        if not field or not detail:
            raise RuntimeError(f"{identity}: persisted conflict identity is empty")
        conflicts.append(Conflict(kind, field, detail))
    return conflicts


def _coverage_segment(
    connection: sqlite3.Connection,
    segment: Mapping[str, Any],
    *,
    review_mode: str,
) -> dict[str, Any]:
    clip_id = str(segment["clip_id"])
    attempt_id = str(segment["attempt_id"])
    segment_index = int(segment["segment_index"])
    identity = f"{clip_id}:{attempt_id}:{segment_index}"
    attempt = connection.execute(
        "SELECT * FROM native_video_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if attempt is None or str(attempt["clip_id"]) != clip_id:
        raise RuntimeError(f"{identity}: current attempt is missing")
    if str(attempt["status"]) not in {"completed", "partial"}:
        raise RuntimeError(f"{identity}: attempt is not a completed or partial analysis")
    chunk = connection.execute(
        "SELECT * FROM native_video_chunks WHERE chunk_id=?",
        (str(segment["chunk_id"]),),
    ).fetchone()
    if chunk is None or str(chunk["attempt_id"]) != attempt_id or str(chunk["clip_id"]) != clip_id:
        raise RuntimeError(f"{identity}: current chunk identity is invalid")
    if int(chunk["chunk_index"]) != segment_index:
        raise RuntimeError(f"{identity}: chunk index does not match segment index")
    report_row = connection.execute(
        "SELECT * FROM native_video_reports WHERE clip_id=? AND attempt_id=? AND is_current=1",
        (clip_id, attempt_id),
    ).fetchone()
    if report_row is None:
        raise RuntimeError(f"{identity}: current report is missing")
    semantic_status = str(report_row["final_status"])
    editing_row = connection.execute(
        "SELECT * FROM native_video_editing_indexes WHERE clip_id=? AND attempt_id=? AND is_current=1",
        (clip_id, attempt_id),
    ).fetchone()
    if editing_row is None:
        raise RuntimeError(f"{identity}: current editing index is missing")
    editing_status = str(editing_row["editing_status"])
    if editing_status == "technical_failure":
        raise RuntimeError(f"{identity}: technical_failure segment cannot enter v2")
    if review_mode == "fast" and (
        semantic_status != "unverified" or editing_status != "index_limited"
    ):
        raise RuntimeError(
            f"{identity}: fast mode requires unverified/index_limited status"
        )
    if str(editing_row["editing_policy_version"]) != EDITING_POLICY_VERSION or str(
        editing_row["editing_policy_sha256"]
    ) != editing_policy_sha256():
        raise RuntimeError(f"{identity}: editing policy is stale")

    expected_roles = _mode_roles(review_mode)
    pointers = {
        "generator": chunk["generator_run_id"],
        "blind_reviewer": chunk["reviewer_run_id"],
        "adjudicator": chunk["adjudicator_run_id"],
    }
    if review_mode == "fast" and any(pointers[role] for role in ("blind_reviewer", "adjudicator")):
        raise RuntimeError(f"{identity}: fast mode contains an unexpected review run")
    if review_mode == "standard" and pointers["adjudicator"]:
        raise RuntimeError(f"{identity}: standard mode contains an adjudicator run")
    if not all(isinstance(pointers[role], str) and pointers[role] for role in expected_roles):
        missing = [role for role in expected_roles if not pointers[role]]
        raise RuntimeError(f"{identity}: missing required roles: {', '.join(missing)}")
    observed_roles = {
        str(row[0])
        for row in connection.execute(
            "SELECT role FROM native_video_runs WHERE attempt_id=? AND chunk_id=?",
            (attempt_id, str(segment["chunk_id"])),
        )
    }
    allowed_roles = set(expected_roles)
    if review_mode == "conflict_review" and pointers["adjudicator"]:
        allowed_roles.add("adjudicator")
    unexpected_roles = sorted(observed_roles - allowed_roles)
    if unexpected_roles:
        raise RuntimeError(
            f"{identity}: review mode contains unexpected roles: "
            + ", ".join(unexpected_roles)
        )

    relative_path = str(attempt["relative_path"])
    source_root_id = str(attempt["source_root_id"])
    role_rows: dict[str, sqlite3.Row] = {}
    reports: dict[str, dict[str, Any]] = {}
    role_models: dict[str, dict[str, str]] = {}
    for role in expected_roles:
        expected_model_id = str(attempt["primary_model_id"] if role == "generator" else attempt["review_model_id"])
        expected_revision = str(attempt["primary_model_revision"] if role == "generator" else attempt["review_model_revision"])
        row, report = _run_report(
            connection,
            str(pointers[role]),
            role=role,
            identity=identity,
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=str(segment["chunk_id"]),
            source_sha256=str(segment["source_sha256"]),
            relative_path=relative_path,
            source_root_id=source_root_id,
            expected_model_id=expected_model_id,
            expected_model_revision=expected_revision,
            review_mode=review_mode,
        )
        role_rows[role] = row
        reports[role] = report
        role_models[role] = {
            "model_id": str(row["model_id"]),
            "model_revision": str(row["model_revision"]),
        }
    if review_mode in {"standard", "conflict_review"} and (
        role_models["generator"]["model_id"],
        role_models["generator"]["model_revision"],
    ) == (
        role_models["blind_reviewer"]["model_id"],
        role_models["blind_reviewer"]["model_revision"],
    ):
        raise RuntimeError(
            f"{identity}: generator and blind_reviewer model identities must differ"
        )

    computed_conflicts: list[Conflict] = []
    if "blind_reviewer" in reports:
        computed_conflicts = list(
            compare_reports(
                reports["generator"],
                reports["blind_reviewer"],
                str(segment["source_sha256"]),
                str(segment["source_sha256"]),
            )
        )
    persisted_conflicts = _persisted_segment_conflicts(
        connection,
        clip_id=clip_id,
        attempt_id=attempt_id,
        chunk_id=str(segment["chunk_id"]),
        identity=identity,
    )
    persisted_model_conflicts = sorted(
        (
            conflict.kind,
            conflict.field,
            conflict.detail,
        )
        for conflict in persisted_conflicts
        if conflict.kind in {"hard", "soft"}
    )
    computed_model_conflicts = sorted(
        (
            conflict.kind,
            conflict.field,
            conflict.detail,
        )
        for conflict in computed_conflicts
        if conflict.kind in {"hard", "soft"}
    )
    if persisted_model_conflicts != computed_model_conflicts:
        raise RuntimeError(
            f"{identity}: persisted hard/soft conflicts do not match current role reports"
        )
    conflicts = persisted_conflicts
    adjudication_reasons = canonical_adjudication_reasons(
        review_mode=review_mode,
        conflicts=conflicts,
        generator=reports.get("generator"),
        reviewer=reports.get("blind_reviewer"),
    )
    # Completeness/provenance reasons are carried in every dual-model mode,
    # but only conflict_review asks the blind reviewer model to adjudicate.
    # Standard must remain a two-role delivery while still closing automatic
    # editing eligibility on the reason itself.
    adjudicator_required = (
        review_mode == "conflict_review" and bool(adjudication_reasons)
    )
    if review_mode == "conflict_review":
        if adjudicator_required and not pointers["adjudicator"]:
            raise RuntimeError(f"{identity}: conflict_review lacks required adjudicator")
        if not adjudicator_required and pointers["adjudicator"]:
            raise RuntimeError(f"{identity}: conflict_review has an unnecessary adjudicator")
        if adjudicator_required:
            expected_model_id = str(attempt["review_model_id"])
            expected_revision = str(attempt["review_model_revision"])
            row, _report = _run_report(
                connection,
                str(pointers["adjudicator"]),
                role="adjudicator",
                identity=identity,
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=str(segment["chunk_id"]),
                source_sha256=str(segment["source_sha256"]),
                relative_path=relative_path,
                source_root_id=source_root_id,
                expected_model_id=expected_model_id,
                expected_model_revision=expected_revision,
                review_mode=review_mode,
            )
            role_rows["adjudicator"] = row
            role_models["adjudicator"] = {
                "model_id": str(row["model_id"]),
                "model_revision": str(row["model_revision"]),
            }
            expected_roles = expected_roles + ("adjudicator",)

    # Every run contributing to a segment must carry the same decoder receipt
    # as the generator.  This binds v2 to the exact sampled pixels without
    # requiring a new SQLite column.
    receipts = {
        role: _receipt_tuple(row, identity=f"{identity}:{role}")
        for role, row in role_rows.items()
    }
    if len(set(receipts.values())) != 1:
        raise RuntimeError(f"{identity}: role sample receipts differ")
    generator_receipt = receipts["generator"]
    if (
        str(segment["sample_plan_sha256"]) != generator_receipt[3]
        or int(segment["sample_count"]) != generator_receipt[0]
    ):
        raise RuntimeError(f"{identity}: segment sample binding mismatch")
    run_ids = {role: str(pointers[role]) for role in expected_roles}
    conflict_count = sum(1 for conflict in conflicts if conflict.kind in {"hard", "soft"})
    status_rule = adjudication_status_rule(
        review_mode=review_mode,
        adjudication_reasons=adjudication_reasons,
    )
    if status_rule is not None:
        if semantic_status not in status_rule.allowed_semantic_statuses:
            semantic_status = status_rule.preferred_semantic_status
        editing_status = status_rule.editing_status
    auto_edit_eligible = (
        review_mode != "fast"
        and semantic_status == "machine_reviewed"
        and editing_status == "index_ready"
        and conflict_count == 0
        and not adjudication_reasons
    )
    return {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "segment_index": segment_index,
        "required_roles": list(expected_roles),
        "completed_roles": list(expected_roles),
        "run_ids": run_ids,
        "role_models": role_models,
        "conflict_count": conflict_count,
        "adjudication_reasons": list(adjudication_reasons),
        "adjudicator_required": adjudicator_required,
        "auto_edit_eligible": auto_edit_eligible,
        "semantic_status": semantic_status,
        "editing_status": editing_status,
    }


def collect_v2_coverage(
    connection: sqlite3.Connection,
    *,
    review_mode: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if review_mode not in RETRIEVAL_V2_MODES:
        raise ValueError(f"unsupported Retrieval v2 review mode: {review_mode}")
    segments, _exclusions = _current_segment_rows(
        connection,
        require_current_editing_policy=True,
    )
    coverage_segments = [
        _coverage_segment(connection, segment, review_mode=review_mode)
        for segment in segments
    ]
    coverage_segments.sort(
        key=lambda item: (item["clip_id"], item["attempt_id"], item["segment_index"])
    )
    coverage = {
        "required_segment_count": len(coverage_segments),
        "completed_segment_count": len(coverage_segments),
        "segments": coverage_segments,
    }
    return coverage, segments


def _resolve_v2_binding(
    connection: sqlite3.Connection,
    segment: Mapping[str, Any],
    coverage_segment: Mapping[str, Any],
    *,
    source_root_override: Path | None,
) -> SegmentMediaBinding:
    clip_id = str(segment["clip_id"])
    attempt_id = str(segment["attempt_id"])
    segment_index = int(segment["segment_index"])
    identity = f"{clip_id}:{attempt_id}:{segment_index}"
    row = connection.execute(
        """
        SELECT s.start_seconds AS segment_start_seconds,
               s.end_seconds AS segment_end_seconds,
               s.provenance_json,
               i.source_sha256 AS index_source_sha256,
               i.editing_status,i.is_current,i.editing_policy_version,
               i.editing_policy_sha256,a.clip_id AS attempt_clip_id,
               a.source_sha256 AS attempt_source_sha256,a.source_size,
               a.relative_path,a.source_root_id,sr.host_root_path
        FROM native_video_editing_segments s
        JOIN native_video_editing_indexes i
          ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
        JOIN native_video_attempts a ON a.attempt_id=s.attempt_id
        JOIN native_video_reports r
          ON r.clip_id=i.clip_id AND r.attempt_id=i.attempt_id
         AND r.is_current=1
        JOIN source_roots sr ON sr.source_root_id=a.source_root_id
        WHERE s.clip_id=? AND s.attempt_id=? AND s.segment_index=?
          AND i.is_current=1 AND i.editing_status!='technical_failure'
        """,
        (clip_id, attempt_id, segment_index),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"{identity}: eligible segment disappeared")
    if not (
        int(row["is_current"]) == 1
        and str(row["editing_status"]) != "technical_failure"
        and str(row["editing_policy_version"]) == EDITING_POLICY_VERSION
        and str(row["editing_policy_sha256"]) == editing_policy_sha256()
        and str(row["attempt_clip_id"]) == clip_id
        and str(row["index_source_sha256"]) == str(segment["source_sha256"])
        and str(row["attempt_source_sha256"]) == str(segment["source_sha256"])
    ):
        raise RuntimeError(f"{identity}: segment/source identity mismatch")
    provenance = _json_object(row["provenance_json"], label=f"{identity}: provenance")
    if provenance.get("chunk_id") != str(segment["chunk_id"]):
        raise RuntimeError(f"{identity}: provenance chunk identity mismatch")
    chunk = connection.execute(
        "SELECT * FROM native_video_chunks WHERE chunk_id=?",
        (str(segment["chunk_id"]),),
    ).fetchone()
    if chunk is None:
        raise RuntimeError(f"{identity}: chunk is missing")
    if (
        str(chunk["attempt_id"]) != attempt_id
        or str(chunk["clip_id"]) != clip_id
        or int(chunk["chunk_index"]) != segment_index
        or abs(float(chunk["start_seconds"]) - float(row["segment_start_seconds"])) > 1e-6
        or abs(float(chunk["end_seconds"]) - float(row["segment_end_seconds"])) > 1e-6
    ):
        raise RuntimeError(f"{identity}: chunk/segment identity mismatch")
    generator_id = str(coverage_segment["run_ids"]["generator"])
    generator_run = connection.execute(
        "SELECT * FROM native_video_runs WHERE run_id=?",
        (generator_id,),
    ).fetchone()
    if generator_run is None:
        raise RuntimeError(f"{identity}: generator run is missing")
    receipt = _receipt_tuple(generator_run, identity=f"{identity}:generator")
    root = source_root_override or Path(str(row["host_root_path"]))
    video_path = _safe_video_path(root, str(row["relative_path"]), identity=identity)
    if video_path.stat().st_size != int(row["source_size"]):
        raise RuntimeError(f"{identity}: source video size changed")
    return SegmentMediaBinding(
        clip_id=clip_id,
        attempt_id=attempt_id,
        segment_index=segment_index,
        chunk_id=str(segment["chunk_id"]),
        generator_run_id=generator_id,
        video_path=video_path,
        source_sha256=str(segment["source_sha256"]),
        sample_plan_sha256=str(receipt[3]),
        sample_count=int(receipt[0]),
        sample_pixels_sha256=str(receipt[6]),
        chunk=dict(chunk),
        generator_run=dict(generator_run),
    )


def _insert_v2_build_row(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source_sha256: str,
    snapshot: Mapping[str, Any],
    contract: Mapping[str, Any],
    expected_segment_count: int,
) -> None:
    validation = {
        "accepted": False,
        "v2_accepted": False,
        "fake_vectors": False,
        "non_production": False,
        "production_vectors": True,
        "pixel_replay_verified": False,
        "structural_pass": False,
        "frozen_retrieval_v1_compatible": False,
        "phase": "embedding",
    }
    row = {
        "build_id": build_id,
        # The frozen SQLite DDL CHECK permits only the v1 storage marker.
        # v2 identity is carried by the external v2 contract; changing this
        # column would be a schema/protocol mutation and is intentionally
        # forbidden.
        "contract_version": RETRIEVAL_CONTRACT_VERSION,
        "source_database_sha256_before": source_sha256,
        "source_database_sha256_after": source_sha256,
        "base_content_sha256_before": snapshot["base_content_sha256"],
        "base_content_sha256_after": snapshot["base_content_sha256"],
        "model_key": contract["model_key"],
        "model_contract_sha256": contract["contract_sha256"],
        "expected_segment_count": expected_segment_count,
        "embedded_segment_count": 0,
        "failed_segment_count": 0,
        "model_run_count_before": snapshot["model_run_count"],
        "model_run_count_after": snapshot["model_run_count"],
        "parsed_outputs_sha256_before": snapshot["parsed_outputs_sha256"],
        "parsed_outputs_sha256_after": snapshot["parsed_outputs_sha256"],
        "validation_json": canonical_json(validation),
        "status": "building",
        "receipt_sha256": None,
        "created_at": _utc_now(),
        "finished_at": None,
    }
    connection.execute(
        """
        INSERT INTO native_video_retrieval_builds(
            build_id,contract_version,source_database_sha256_before,
            source_database_sha256_after,base_content_sha256_before,
            base_content_sha256_after,model_key,model_contract_sha256,
            expected_segment_count,embedded_segment_count,failed_segment_count,
            model_run_count_before,model_run_count_after,
            parsed_outputs_sha256_before,parsed_outputs_sha256_after,
            validation_json,status,receipt_sha256,created_at,finished_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        tuple(row[field] for field in (
            "build_id", "contract_version", "source_database_sha256_before",
            "source_database_sha256_after", "base_content_sha256_before",
            "base_content_sha256_after", "model_key", "model_contract_sha256",
            "expected_segment_count", "embedded_segment_count", "failed_segment_count",
            "model_run_count_before", "model_run_count_after",
            "parsed_outputs_sha256_before", "parsed_outputs_sha256_after",
            "validation_json", "status", "receipt_sha256", "created_at", "finished_at",
        )),
    )


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _finalize_v2_build_row(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source_sha256_after: str,
    base_sha256_after: str,
    expected_segment_count: int,
    embedded_segment_count: int,
    validation: Mapping[str, Any],
) -> sqlite3.Row:
    existing = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if existing is None:
        raise RuntimeError("v2 build row is missing during finalization")
    values = {
        "source_database_sha256_after": source_sha256_after,
        "base_content_sha256_after": base_sha256_after,
        "embedded_segment_count": embedded_segment_count,
        "failed_segment_count": 0,
        "model_run_count_after": int(
            connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        ),
        "parsed_outputs_sha256_after": parsed_outputs_sha256(connection),
        "validation_json": canonical_json(dict(validation)),
        "status": "accepted",
        "finished_at": _utc_now(),
    }
    candidate = dict(existing)
    candidate.update(values)
    receipt_sha256 = build_receipt_sha256(candidate)
    connection.execute(
        """
        UPDATE native_video_retrieval_builds
        SET source_database_sha256_after=?,base_content_sha256_after=?,
            embedded_segment_count=?,failed_segment_count=?,
            model_run_count_after=?,parsed_outputs_sha256_after=?,
            validation_json=?,status=?,receipt_sha256=?,finished_at=?
        WHERE build_id=?
        """,
        tuple(values[key] for key in (
            "source_database_sha256_after", "base_content_sha256_after",
            "embedded_segment_count", "failed_segment_count",
            "model_run_count_after", "parsed_outputs_sha256_after",
            "validation_json", "status",
        )) + (receipt_sha256, values["finished_at"], build_id),
    )
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("v2 build row disappeared while finalizing")
    if build_receipt_sha256(row) != row["receipt_sha256"]:
        raise RuntimeError("v2 build receipt SHA mismatch during finalization")
    return row


def _record_v2_failure(connection: sqlite3.Connection, *, build_id: str, error: BaseException) -> None:
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        return
    validation = {
        **V2_VALIDATION_MARKERS,
        "accepted": False,
        "v2_accepted": False,
        "phase": "failed",
        "error_type": type(error).__name__,
        "error": str(error)[:320],
    }
    connection.execute(
        """
        UPDATE native_video_retrieval_builds
        SET validation_json=?,status='failed',receipt_sha256=NULL,finished_at=?
        WHERE build_id=?
        """,
        (canonical_json(validation), _utc_now(), build_id),
    )


def _write_text_exclusive(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"output JSON already exists: {path}")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_public_paths(
    source_database: str | Path,
    output_database: str | Path,
    bundle_lock: str | Path,
    *,
    expected_bundle_sha256: str,
    output_json: str | Path | None,
    output_contract: str | Path | None,
    resume: bool,
) -> tuple[Path, Path, Path, Path | None, Path | None]:
    source = Path(source_database).expanduser().resolve()
    destination = Path(output_database).expanduser().resolve()
    lock = Path(bundle_lock).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"source database does not exist: {source}")
    if not lock.is_file():
        raise ValueError(f"verified local bundle lock does not exist: {lock}")
    if not isinstance(expected_bundle_sha256, str) or len(expected_bundle_sha256) != 64 or any(
        char not in "0123456789abcdef" for char in expected_bundle_sha256
    ):
        raise ValueError("expected bundle SHA-256 must be lowercase hex")
    if _database_families_overlap(source, destination):
        raise ValueError("v2 output database must differ from source database family")
    if destination.exists() and not resume:
        raise FileExistsError(f"output database already exists: {destination}")
    output_json_path = Path(output_json).expanduser().resolve() if output_json else None
    output_contract_path = Path(output_contract).expanduser().resolve() if output_contract else None
    for path, label in ((output_json_path, "output summary"), (output_contract_path, "output contract")):
        if path is not None and path.exists():
            raise FileExistsError(f"{label} already exists: {path}")
    # Parse the lock inventory before model loading so output paths cannot
    # overlap a verified model file.
    inventory = _bundle_inventory_paths(lock)
    bundle_root = lock.parent.resolve(strict=True)
    for path in (destination, output_json_path, output_contract_path):
        if path is not None and path.is_relative_to(bundle_root):
            raise ValueError("v2 outputs must be outside the model bundle")
        if path is not None and any(_database_families_overlap(path, member) for member in inventory):
            raise ValueError("v2 output overlaps a model bundle file")
    return source, destination, lock, output_json_path, output_contract_path


def build_retrieval_v2_index_copy(
    source_database: str | Path,
    output_database: str | Path,
    *,
    bundle_lock: str | Path,
    expected_bundle_sha256: str,
    review_mode: str,
    v9_acceptance_receipt: str | Path | None = None,
    source_root_override: str | Path | None = None,
    resume: bool = False,
    device: str = "cuda",
    dtype: str | None = None,
    output_json: str | Path | None = None,
    output_contract: str | Path | None = None,
    encoder: Any | None = None,
    decoder: Any = decode_chunk_frames,
) -> dict[str, Any]:
    if review_mode not in RETRIEVAL_V2_MODES:
        raise ValueError(f"review_mode must be one of {', '.join(RETRIEVAL_V2_MODES)}")
    source, destination, lock, output_json_path, output_contract_path = _validate_public_paths(
        source_database,
        output_database,
        bundle_lock,
        expected_bundle_sha256=expected_bundle_sha256,
        output_json=output_json,
        output_contract=output_contract,
        resume=resume,
    )
    root_override = Path(source_root_override).expanduser().resolve() if source_root_override else None
    if root_override is not None and not root_override.is_dir():
        raise ValueError("source root override must be an existing directory")
    v9_preflight = _strict_v9_acceptance_preflight(
        source,
        acceptance_receipt=v9_acceptance_receipt,
        source_root_override=root_override,
    )
    if sha256_file(source) != str(v9_preflight["source_database_sha256"]):
        raise ValueError("source database changed after strict v9 preflight")
    _validate_source_database(source)
    owned_encoder = encoder is None
    try:
        source_sha_before = str(v9_preflight["source_database_sha256"])
        with closing(_open_readonly(source)) as source_connection:
            source_snapshot = _database_snapshot(source_connection)
            source_non_retrieval_schema = _schema_object_inventory(
                source_connection, include_retrieval=False
            )
            source_extension_sha256 = _extension_content_sha256(source_connection)
            coverage, source_segments = collect_v2_coverage(
                source_connection,
                review_mode=review_mode,
            )
        if sha256_file(source) != source_sha_before:
            raise RuntimeError("source database changed before v2 output creation")
        # Coverage (including the dual-model identity gate) is derived before
        # loading SigLIP2, so an invalid standard/conflict_review pair cannot
        # trigger model initialization or any inference.
        if encoder is None:
            encoder = _load_encoder(
                lock,
                device=device,
                dtype=dtype,
                expected_bundle_sha256=expected_bundle_sha256,
            )
        model_contract = _encoder_contract(encoder)
        build_id = v2_build_id(
            base_database_sha256=source_sha_before,
            model_contract=model_contract,
            review_mode=review_mode,
        )
        copied = False
        if not destination.exists():
            if sha256_file(source) != source_sha_before:
                raise RuntimeError("source database changed before v2 database copy")
            backup_closed_database(source, destination)
            copied = True
        _require_production_closed_database(destination, label="output")
        with closing(sqlite3.connect(destination, timeout=30)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            tables_before = _table_names(connection)
            schema_before = _schema_object_inventory(connection)
            migrate_retrieval_schema(connection)
            if not (RETRIEVAL_TABLES & tables_before):
                _verify_fresh_migration_delta(
                    schema_before,
                    _schema_object_inventory(connection),
                )
            if _retrieval_schema_errors(connection):
                raise RuntimeError("v2 output retrieval table schema is invalid")
            if _schema_object_inventory(connection, include_retrieval=False) != source_non_retrieval_schema:
                raise RuntimeError("v2 migration changed the frozen schema")
            if _extension_content_sha256(connection) != source_extension_sha256:
                raise RuntimeError("v2 migration changed future-compatible content")
            if _database_snapshot(connection) != source_snapshot:
                raise RuntimeError("v2 migration changed frozen base content")
            connection.execute("BEGIN IMMEDIATE")
            _upsert_model_contract(connection, model_contract)
            existing = connection.execute(
                "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
                (build_id,),
            ).fetchone()
            if existing is None:
                _insert_v2_build_row(
                    connection,
                    build_id=build_id,
                    source_sha256=source_sha_before,
                    snapshot=source_snapshot,
                    contract=model_contract,
                    expected_segment_count=len(source_segments),
                )
            elif not resume or str(existing["contract_version"]) != RETRIEVAL_CONTRACT_VERSION:
                raise RuntimeError("v2 output build identity does not match requested mode")
            connection.commit()

            coverage_by_key = {
                (item["clip_id"], item["attempt_id"], int(item["segment_index"])): item
                for item in coverage["segments"]
            }
            bindings = [
                _resolve_v2_binding(
                    connection,
                    segment,
                    coverage_by_key[(segment["clip_id"], segment["attempt_id"], int(segment["segment_index"]))],
                    source_root_override=root_override,
                )
                for segment in source_segments
            ]
            videos = _video_identity_map(bindings)
            _hash_source_videos(videos)
            built_count = 0
            for segment_number, binding in enumerate(bindings, start=1):
                frames = _replay_rgb24(binding, decoder=decoder)
                try:
                    blob, digest = _encode_rgb24_vector(
                        encoder,
                        frames,
                        contract=model_contract,
                        identity=binding.identity,
                    )
                finally:
                    del frames
                connection.execute(
                    """
                    INSERT INTO native_video_segment_embeddings(
                        clip_id,attempt_id,segment_index,model_key,build_id,
                        source_sha256,sample_plan_sha256,sample_count,
                        vector_blob,vector_sha256,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(clip_id,attempt_id,segment_index,model_key)
                    DO UPDATE SET build_id=excluded.build_id,
                        source_sha256=excluded.source_sha256,
                        sample_plan_sha256=excluded.sample_plan_sha256,
                        sample_count=excluded.sample_count,
                        vector_blob=excluded.vector_blob,
                        vector_sha256=excluded.vector_sha256,
                        created_at=excluded.created_at
                    """,
                    (
                        binding.clip_id,
                        binding.attempt_id,
                        binding.segment_index,
                        model_contract["model_key"],
                        build_id,
                        binding.source_sha256,
                        binding.sample_plan_sha256,
                        binding.sample_count,
                        sqlite3.Binary(blob),
                        digest,
                        _utc_now(),
                    ),
                )
                built_count += 1
                emit_progress_marker(
                    stage="retrieval_index",
                    role="retrieval_v2",
                    completed=segment_number,
                    total=len(bindings),
                    wall_time_ms=0,
                    current_file=binding.video_path.name,
                    chunk_index=int(binding.chunk["chunk_index"]),
                )
            connection.commit()
            _hash_source_videos(videos)
            validation = audit_retrieval_index(
                connection,
                contract=model_contract,
                build_id=build_id,
            )
            if not validation["valid"]:
                raise RuntimeError(
                    "v2 retrieval validation failed: "
                    + "; ".join(validation["errors"][:10])
                )
            if _database_snapshot(connection)["base_content_sha256"] != source_snapshot["base_content_sha256"]:
                raise RuntimeError("v2 build changed frozen base content")
            source_sha_after = sha256_file(source)
            if source_sha_after != source_sha_before:
                raise RuntimeError("source database changed during v2 build")
            validation_receipt = {
                **validation,
                **V2_VALIDATION_MARKERS,
                "review_mode": review_mode,
                "v9_acceptance_receipt_sha256": v9_preflight["receipt_sha256"],
                "v9_source_database_sha256": v9_preflight["source_database_sha256"],
                "coverage_segment_count": len(coverage["segments"]),
                "auto_edit_eligible_segment_count": sum(
                    int(item["auto_edit_eligible"]) for item in coverage["segments"]
                ),
                "pixel_replay_built_segment_count": built_count,
                "source_video_verified_count": len(videos),
            }
            finalized = _finalize_v2_build_row(
                connection,
                build_id=build_id,
                source_sha256_after=source_sha_after,
                base_sha256_after=str(source_snapshot["base_content_sha256"]),
                expected_segment_count=len(source_segments),
                embedded_segment_count=int(validation["embedded_segment_count"]),
                validation=validation_receipt,
            )
            if str(finalized["status"]) != "accepted":
                raise RuntimeError("v2 build did not finalize as accepted")
            # The receipt hash is part of the frozen retrieval table contract;
            # unlike the external database SHA it can be stored in SQLite.
            receipt_sha = build_receipt_sha256(finalized)
            connection.execute(
                "UPDATE native_video_retrieval_builds SET receipt_sha256=? WHERE build_id=?",
                (receipt_sha, build_id),
            )
            connection.commit()
            finalized = connection.execute(
                "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
                (build_id,),
            ).fetchone()
            if finalized is None or build_receipt_sha256(finalized) != finalized["receipt_sha256"]:
                raise RuntimeError("v2 build receipt SHA mismatch")
        _require_production_closed_database(destination, label="output")
        database_sha = sha256_file(destination)
        auto_edit = (
            review_mode != "fast"
            and bool(coverage["segments"])
            and all(item["auto_edit_eligible"] for item in coverage["segments"])
        )
        capabilities = {
            "candidate_search": True,
            "auto_edit": auto_edit,
            "frozen_retrieval_v1_compatible": False,
            "index_status": (
                "index_ready"
                if auto_edit
                else "index_limited"
            ),
        }
        build_metadata = {
            "status": "accepted",
            "source_database_sha256_before": source_sha_before,
            "source_database_sha256_after": source_sha_before,
            "base_content_sha256_before": source_snapshot["base_content_sha256"],
            "base_content_sha256_after": source_snapshot["base_content_sha256"],
            "model_run_count_before": source_snapshot["model_run_count"],
            "model_run_count_after": source_snapshot["model_run_count"],
            "parsed_outputs_sha256_before": source_snapshot["parsed_outputs_sha256"],
            "parsed_outputs_sha256_after": source_snapshot["parsed_outputs_sha256"],
            "expected_segment_count": len(source_segments),
            "embedded_segment_count": len(source_segments),
            "failed_segment_count": 0,
            "validation": validation_receipt,
        }
        contract_document = build_retrieval_v2_contract_document(
            base_database_sha256=source_sha_before,
            database_sha256=database_sha,
            build_id=build_id,
            review_mode=review_mode,
            model_contract=model_contract,
            coverage=coverage,
            build=build_metadata,
            capabilities=capabilities,
        )
        if output_contract_path is not None:
            _write_text_exclusive(
                output_contract_path,
                json.dumps(contract_document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
        summary = {
            "artifact": "NATIVE_VIDEO_RETRIEVAL_V2_BUILD",
            "format": RETRIEVAL_V2_CONTRACT_VERSION,
            "review_mode": review_mode,
            "v2_accepted": True,
            "production_accepted": True,
            "source_database": str(source),
            "source_database_sha256_before": source_sha_before,
            "source_database_sha256_after": source_sha_before,
            "database": str(destination),
            "database_sha256": database_sha,
            "build_id": build_id,
            "model_contract": model_contract,
            "coverage": coverage,
            "capabilities": capabilities,
            "validation": validation_receipt,
            "v9_acceptance": {
                "receipt_path": v9_preflight["receipt_path"],
                "receipt_sha256": v9_preflight["receipt_sha256"],
                "source_database_sha256": v9_preflight["source_database_sha256"],
                "strict_audit": v9_preflight["audit"],
            },
            "built_segment_count": len(source_segments),
            "copied_source_database": copied,
        }
        if output_contract_path is not None:
            summary["retrieval_contract"] = str(output_contract_path)
            summary["retrieval_contract_sha256"] = contract_document["retrieval_contract_sha256"]
            summary["retrieval_contract_file_sha256"] = sha256_file(output_contract_path)
        if output_json_path is not None:
            _write_text_exclusive(
                output_json_path,
                json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
        return summary
    except BaseException as exc:
        # If the destination was created here, retain a failed v2 receipt for
        # auditability; never turn an error into an accepted artifact.
        if destination.exists():
            try:
                with closing(sqlite3.connect(destination, timeout=30)) as failure_connection:
                    failure_connection.row_factory = sqlite3.Row
                    if "build_id" in locals():
                        _record_v2_failure(
                            failure_connection,
                            build_id=build_id,
                            error=exc,
                        )
                        failure_connection.commit()
            except Exception:
                pass
        raise
    finally:
        if owned_encoder:
            close = getattr(encoder, "close", None)
            if callable(close):
                close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Closed accepted v9-r2 editing database")
    parser.add_argument("--output-database", required=True)
    parser.add_argument("--bundle-lock", required=True)
    parser.add_argument("--expected-bundle-sha256", required=True)
    parser.add_argument("--review-mode", choices=RETRIEVAL_V2_MODES, required=True)
    parser.add_argument(
        "--v9-acceptance-receipt",
        help=(
            "Strict FINAL_V9_EDITING_INDEX_ACCEPTANCE.json receipt bound to "
            "the source database; defaults to an adjacent receipt"
        ),
    )
    parser.add_argument("--source-root-override")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--device", choices=("cuda", "cpu", "mps"), default="cuda")
    parser.add_argument("--dtype", default=None)
    parser.add_argument("--output-json")
    parser.add_argument("--output-contract")
    args = parser.parse_args()
    summary = build_retrieval_v2_index_copy(
        args.database,
        args.output_database,
        bundle_lock=args.bundle_lock,
        expected_bundle_sha256=args.expected_bundle_sha256,
        review_mode=args.review_mode,
        v9_acceptance_receipt=args.v9_acceptance_receipt,
        source_root_override=args.source_root_override,
        resume=args.resume,
        device=args.device,
        dtype=args.dtype,
        output_json=args.output_json,
        output_contract=args.output_contract,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if summary["v2_accepted"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
