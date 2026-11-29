"""Strictly audit a closed native-video SQLite database without mutating it."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

try:
    from scripts.native_video_contract import (
        ContractError,
        canonicalize_role_report,
        canonicalization_provenance_matches,
        json_sha256,
        parse_response,
        strict_json_loads,
        validate_role_report,
    )
    from scripts.native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        editing_policy_sha256,
        validate_evidence_metrics,
        validate_clip_index,
    )
    from scripts.native_video_editing_evidence import (
        decode_chunk_frames,
        technical_evidence_for_chunk,
    )
    from scripts.native_video_editing_policy import (
        build_segment_editing_index,
        clip_index_json,
        reduce_editing_status,
        model_evidence_for_report,
        semantic_status_for_clip,
    )
    from scripts.native_video_pipeline import (
        ClipIdentity,
        _attempt_review_mode,
        _attempt_run_count,
        _attempt_chunk_plan_errors,
        _conflict_fingerprint,
        _current_role_pointer_errors,
        _current_pointer_parsed_outputs_sha256,
        _policy_application_integrity_errors,
        _prompt_context_from_runtime,
        _recompute_current_review,
        _sample_receipt_errors,
        _stored_conflicts,
    )
    from scripts.native_video_store import NATIVE_VIDEO_SCHEMA_VERSION
except ModuleNotFoundError:
    from native_video_contract import (
        ContractError,
        canonicalize_role_report,
        canonicalization_provenance_matches,
        json_sha256,
        parse_response,
        strict_json_loads,
        validate_role_report,
    )
    from native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        editing_policy_sha256,
        validate_evidence_metrics,
        validate_clip_index,
    )
    from native_video_editing_evidence import (
        decode_chunk_frames,
        technical_evidence_for_chunk,
    )
    from native_video_editing_policy import (
        build_segment_editing_index,
        clip_index_json,
        reduce_editing_status,
        model_evidence_for_report,
        semantic_status_for_clip,
    )
    from native_video_pipeline import (
        ClipIdentity,
        _attempt_review_mode,
        _attempt_run_count,
        _attempt_chunk_plan_errors,
        _conflict_fingerprint,
        _current_role_pointer_errors,
        _current_pointer_parsed_outputs_sha256,
        _policy_application_integrity_errors,
        _prompt_context_from_runtime,
        _recompute_current_review,
        _sample_receipt_errors,
        _stored_conflicts,
    )
    from native_video_store import NATIVE_VIDEO_SCHEMA_VERSION


REQUIRED_COLUMNS = {
    "schema_migrations": set("migration_id applied_at".split()),
    "source_roots": set(
        "source_root_id logical_name host_root_path created_at updated_at".split()
    ),
    "native_video_attempts": set(
        """
        attempt_id clip_id source_sha256 source_size source_duration
        relative_path source_root_id segment_policy segment_plan_json
        segment_plan_sha256 fps max_tokens temperature thinking_mode
        backend_entrypoint backend_version python_version primary_model_id
        primary_model_revision review_model_id review_model_revision
        prompt_sha256 schema_sha256 status current_generator_run_id
        current_reviewer_run_id current_adjudicator_run_id created_at
        updated_at finished_at error_json
        """.split()
    ),
    "native_video_chunks": set(
        """
        chunk_id attempt_id clip_id chunk_index start_seconds end_seconds
        overlap_before_seconds overlap_after_seconds plan_json plan_sha256
        status generator_run_id reviewer_run_id adjudicator_run_id error_json
        """.split()
    ),
    "native_video_runs": set(
        """
        run_id attempt_id chunk_id clip_id role source_sha256 source_size
        source_duration relative_path source_root_id model_id model_revision
        backend_name backend_entrypoint backend_version python_version
        prompt_sha256 schema_sha256 segment_plan_sha256 runtime_config_json
        started_at finished_at wall_time_ms raw_output_json parsed_output_json
        sample_count sample_times_json sample_fps sample_plan_sha256
        sample_width sample_height sample_pixels_sha256 decode_ms
        preprocess_ms generate_ms output_tokens peak_vram_mb
        gpu_utilization_percent model_load_count status error_json
        """.split()
    ),
    "native_video_reports": set(
        """
        clip_id attempt_id source_sha256 relative_path generator_run_id
        reviewer_run_id adjudication_run_id final_status final_report_json
        review_policy_sha256 is_current created_at updated_at
        """.split()
    ),
    "native_video_segments": set(
        """
        clip_id attempt_id segment_index start_seconds end_seconds segment_json
        """.split()
    ),
    "native_video_conflicts": set(
        """
        clip_id attempt_id chunk_id conflict_index kind field detail
        """.split()
    ),
    "native_video_policy_applications": set(
        """
        application_id clip_id attempt_id source_sha256 relative_path
        review_policy_sha256 contract_schema_version conflict_policy_version
        generation_prompt_sha256 generation_schema_sha256 status_before
        status_after model_run_count_before model_run_count_after
        parsed_outputs_sha256_before parsed_outputs_sha256_after
        validation_json application_kind applied_at
        """.split()
    ),
}

EDITING_REQUIRED_COLUMNS = {
    "native_video_editing_indexes": set(
        """
        clip_id attempt_id source_sha256 editing_status semantic_status
        editing_policy_version editing_policy_sha256 index_json index_sha256
        is_current created_at
        """.split()
    ),
    "native_video_editing_segments": set(
        """
        clip_id attempt_id segment_index start_seconds end_seconds
        stable_facts_json candidate_facts_json disputed_facts_json motion_json
        lighting_json quality_json editor_tags_json provenance_json
        """.split()
    ),
    "native_video_editing_evidence": set(
        """
        evidence_id clip_id attempt_id chunk_id field_path value_json source_kind
        source_run_id confidence metrics_json evidence_sha256
        """.split()
    ),
    "native_video_editing_policy_applications": set(
        """
        application_id clip_id attempt_id source_sha256 relative_path
        editing_policy_version editing_policy_sha256 semantic_status_before
        semantic_status_after editing_status_after model_run_count_before
        model_run_count_after parsed_outputs_sha256_before
        parsed_outputs_sha256_after source_video_sha256_before
        source_video_sha256_after index_sha256 validation_json
        application_kind applied_at
        """.split()
    ),
}

V8_SCHEMA_VERSION = (
    "native-video-v8-review-policy-cache-rejudge-4-current-report-unique"
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _schema_contract_errors(connection: sqlite3.Connection) -> list[str]:
    errors: list[str] = []
    objects = {
        (row[0], row[1])
        for row in connection.execute(
            """
            SELECT type,name
            FROM sqlite_master
            WHERE type IN ('table','index')
            """
        )
    }
    for table, required_columns in REQUIRED_COLUMNS.items():
        if ("table", table) not in objects:
            errors.append(f"required table is missing: {table}")
            continue
        actual_columns = {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})")
        }
        missing_columns = sorted(required_columns - actual_columns)
        if missing_columns:
            errors.append(
                f"{table} is missing columns: {', '.join(missing_columns)}"
            )
    if (
        "native_video_reports" in REQUIRED_COLUMNS
        and ("index", "native_video_reports_one_current_per_clip") not in objects
    ):
        errors.append(
            "required unique current-report index is missing: "
            "native_video_reports_one_current_per_clip"
        )
    if ("table", "schema_migrations") in objects:
        has_editing_schema = any(
            ("table", table) in objects
            for table in EDITING_REQUIRED_COLUMNS
        )
        required_migration = (
            NATIVE_VIDEO_SCHEMA_VERSION
            if has_editing_schema
            else V8_SCHEMA_VERSION
        )
        row = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?",
            (required_migration,),
        ).fetchone()
        if row is None:
            errors.append(
                f"schema migration marker is missing: "
                f"{required_migration}"
            )
    editing_tables_present = any(("table", table) in objects for table in EDITING_REQUIRED_COLUMNS)
    if editing_tables_present:
        for table, required_columns in EDITING_REQUIRED_COLUMNS.items():
            if ("table", table) not in objects:
                errors.append(f"v9 editing table is missing: {table}")
                continue
            actual_columns = {
                str(row[1])
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
            missing_columns = sorted(required_columns - actual_columns)
            if missing_columns:
                errors.append(
                    f"{table} is missing columns: {', '.join(missing_columns)}"
                )
        if ("index", "native_video_editing_indexes_one_current_per_clip") not in objects:
            errors.append(
                "required v9 unique current-index index is missing: "
                "native_video_editing_indexes_one_current_per_clip"
            )
        if (
            "attempt_id"
            in EDITING_REQUIRED_COLUMNS["native_video_editing_evidence"]
            and (
                "index",
                "native_video_editing_evidence_one_source_field",
            )
            not in objects
        ):
            errors.append(
                "required v9 evidence uniqueness index is missing: "
                "native_video_editing_evidence_one_source_field"
            )
        if ("table", "native_video_editing_evidence") in objects:
            foreign_targets = {
                (str(row[2]), str(row[3]), str(row[4]))
                for row in connection.execute(
                    "PRAGMA foreign_key_list(native_video_editing_evidence)"
                )
            }
            for expected in {
                ("native_video_attempts", "attempt_id", "attempt_id"),
                ("native_video_chunks", "chunk_id", "chunk_id"),
                ("native_video_runs", "source_run_id", "run_id"),
            }:
                if expected not in foreign_targets:
                    errors.append(
                        "native_video_editing_evidence is missing foreign "
                        f"key {expected[1]}->{expected[0]}.{expected[2]}"
                    )
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument(
        "--expected-count",
        type=int,
        default=None,
        help="Require exactly this many current clip reports",
    )
    parser.add_argument(
        "--source-root-override",
        help="Override source_roots.host_root_path for v9 media replay",
    )
    parser.add_argument(
        "--database-only",
        action="store_true",
        help=(
            "Skip v9 media replay for diagnostics; a database with current "
            "v9 indexes will not pass formal acceptance"
        ),
    )
    args = parser.parse_args()
    if args.expected_count is not None and args.expected_count <= 0:
        parser.error("--expected-count must be positive")
    path = Path(args.database).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"database does not exist: {path}")
    database_sha256_before = sha256_file(path)
    blocking_sidecars = []
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size > 0:
            blocking_sidecars.append(
                {
                    "path": str(sidecar),
                    "size": sidecar.stat().st_size,
                }
            )
    if blocking_sidecars:
        database_sha256_after = sha256_file(path)
        print(json.dumps({
            "database": str(path),
            "database_sha256": database_sha256_after,
            "database_sha256_before": database_sha256_before,
            "database_sha256_after": database_sha256_after,
            "database_unchanged_during_audit": (
                database_sha256_after == database_sha256_before
            ),
            "checkpoint": ["not_performed", "read_only"],
            "read_only_audit": True,
            "blocking_sidecars": blocking_sidecars,
            "error": (
                "non-empty SQLite WAL/journal requires a separately created "
                "closed snapshot; strict audit will not checkpoint or mutate it"
            ),
        }, ensure_ascii=False, indent=2))
        return 2
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro&immutable=1",
        uri=True,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        checkpoint = ("not_performed", "read_only")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        schema_errors = _schema_contract_errors(connection)
        statuses: dict[str, int] = {}
        processed = 0
        duplicate_current_rows: list[sqlite3.Row | tuple[object, ...]] = []
        incomplete_attempts = 0
        missing_roles = 0
        plan_errors: list[str] = []
        pointer_errors: list[str] = []
        receipt_errors: list[str] = []
        parsed_contract_errors: list[str] = []
        ffmpeg_argv_errors: list[str] = []
        latest_attempt_errors: list[str] = []
        policy_errors: list[str] = []
        review_errors: list[str] = []
        editing_audit = _empty_editing_audit()
        try:
            statuses = {
                row[0]: row[1]
                for row in connection.execute(
                    """
                    SELECT final_status, COUNT(*)
                    FROM native_video_reports
                    WHERE is_current=1
                    GROUP BY final_status
                    """
                )
            }
            processed = connection.execute(
                "SELECT COUNT(*) FROM native_video_reports WHERE is_current=1"
            ).fetchone()[0]
            duplicate_current_rows = connection.execute(
                """
                SELECT clip_id,COUNT(*)
                FROM native_video_reports
                WHERE is_current=1
                GROUP BY clip_id
                HAVING COUNT(*)>1
                """
            ).fetchall()
            incomplete_attempts = connection.execute(
                """
                SELECT COUNT(*)
                FROM native_video_reports r
                JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
                WHERE r.is_current=1 AND a.status!='completed'
                """
            ).fetchone()[0]
            missing_roles = connection.execute(
                """
                SELECT COUNT(*)
                FROM native_video_reports r
                JOIN native_video_chunks c ON c.attempt_id=r.attempt_id
                WHERE r.is_current=1
                  AND c.generator_run_id IS NULL
                """
            ).fetchone()[0]
        except sqlite3.DatabaseError as exc:
            schema_errors.append(
                f"status snapshot query failed: {type(exc).__name__}: {exc}"
            )
        verified = statuses.get("verified", 0)
        current_unverified = statuses.get("unverified", 0)
        if not schema_errors:
            try:
                (
                    plan_errors,
                    pointer_errors,
                    receipt_errors,
                    parsed_contract_errors,
                    policy_errors,
                    review_errors,
                ) = _current_attempt_errors(connection)
                ffmpeg_argv_errors = _ffmpeg_argv_portability_errors(connection)
                latest_attempt_errors = _latest_attempt_errors(connection)
                editing_audit = _editing_index_audit(
                    connection,
                    source_root_override=args.source_root_override,
                    verify_media=not args.database_only,
                )
            except sqlite3.DatabaseError as exc:
                schema_errors.append(
                    f"deep audit query failed: {type(exc).__name__}: {exc}"
                )
        invalid_receipts = len(receipt_errors)
    finally:
        connection.close()
    database_sha256_after = sha256_file(path)
    database_unchanged = database_sha256_after == database_sha256_before
    report = {
        "database": str(path),
        "database_sha256": database_sha256_after,
        "database_sha256_before": database_sha256_before,
        "database_sha256_after": database_sha256_after,
        "database_unchanged_during_audit": database_unchanged,
        "checkpoint": list(checkpoint or ()),
        "read_only_audit": True,
        "blocking_sidecars": [],
        "integrity_check": integrity,
        "foreign_key_error_count": len(foreign_keys),
        "schema_error_count": len(schema_errors),
        "schema_error_examples": schema_errors[:10],
        "processed_count": processed,
        "expected_count": args.expected_count,
        "empty_current_report_set": processed == 0,
        "duplicate_current_clip_count": len(duplicate_current_rows),
        "duplicate_current_clip_examples": [
            {"clip_id": row[0], "count": row[1]}
            for row in duplicate_current_rows[:10]
        ],
        "status_counts": statuses,
        "invalid_parsed_receipt_count": invalid_receipts,
        "technical_unverified_count": current_unverified,
        "current_incomplete_attempt_count": incomplete_attempts,
        "missing_role_chunk_count": missing_roles,
        "chunk_plan_integrity_error_count": len(plan_errors),
        "chunk_plan_integrity_error_examples": plan_errors[:10],
        "pointer_identity_error_count": len(pointer_errors),
        "pointer_identity_error_examples": pointer_errors[:10],
        "receipt_mismatch_count": len(receipt_errors),
        "receipt_mismatch_examples": receipt_errors[:10],
        "parsed_contract_error_count": len(parsed_contract_errors),
        "parsed_contract_error_examples": parsed_contract_errors[:10],
        "ffmpeg_argv_portability_error_count": len(ffmpeg_argv_errors),
        "ffmpeg_argv_portability_error_examples": ffmpeg_argv_errors[:10],
        "latest_attempt_error_count": len(latest_attempt_errors),
        "latest_attempt_error_examples": latest_attempt_errors[:10],
        "policy_application_error_count": len(policy_errors),
        "policy_application_error_examples": policy_errors[:10],
        "review_recompute_error_count": len(review_errors),
        "review_recompute_error_examples": review_errors[:10],
        "v9_editing_index_present": editing_audit["present"],
        "v9_editing_status_counts": editing_audit["status_counts"],
        "v9_semantic_status_counts": editing_audit["semantic_status_counts"],
        "v9_missing_current_index_count": len(editing_audit["missing_current_indexes"]),
        "v9_missing_current_index_examples": editing_audit["missing_current_indexes"][:10],
        "v9_duplicate_current_index_count": len(editing_audit["duplicate_current_indexes"]),
        "v9_duplicate_current_index_examples": editing_audit["duplicate_current_indexes"][:10],
        "v9_technical_failure_count": editing_audit["technical_failure_count"],
        "v9_index_sha_mismatch_count": len(editing_audit["index_sha_errors"]),
        "v9_index_sha_mismatch_examples": editing_audit["index_sha_errors"][:10],
        "v9_evidence_sha_mismatch_count": len(editing_audit["evidence_sha_errors"]),
        "v9_evidence_sha_mismatch_examples": editing_audit["evidence_sha_errors"][:10],
        "v9_policy_application_error_count": len(editing_audit["policy_errors"]),
        "v9_policy_application_error_examples": editing_audit["policy_errors"][:10],
        "v9_source_video_sha_mismatch_count": editing_audit["source_video_sha_mismatch_count"],
        "v9_segment_binding_error_count": len(
            editing_audit["segment_errors"]
        ),
        "v9_segment_binding_error_examples": editing_audit[
            "segment_errors"
        ][:10],
        "v9_fact_evidence_error_count": len(
            editing_audit["fact_evidence_errors"]
        ),
        "v9_fact_evidence_error_examples": editing_audit[
            "fact_evidence_errors"
        ][:10],
        "v9_derivation_error_count": len(
            editing_audit["derivation_errors"]
        ),
        "v9_derivation_error_examples": editing_audit[
            "derivation_errors"
        ][:10],
        "v9_media_evidence_verified": editing_audit[
            "media_evidence_verified"
        ],
        "automatic_verified_count": verified,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if (
        integrity == "ok"
        and database_unchanged
        and not foreign_keys
        and not schema_errors
        and not invalid_receipts
        and not verified
        and not current_unverified
        and not incomplete_attempts
        and not missing_roles
        and not plan_errors
        and not pointer_errors
        and not receipt_errors
        and not parsed_contract_errors
        and not ffmpeg_argv_errors
        and not latest_attempt_errors
        and not policy_errors
        and not review_errors
        and (
            not editing_audit["present"]
            or (
                not editing_audit["missing_current_indexes"]
                and not editing_audit["duplicate_current_indexes"]
                and not editing_audit["technical_failure_count"]
                and not editing_audit["index_sha_errors"]
                and not editing_audit["evidence_sha_errors"]
                and not editing_audit["policy_errors"]
                and not editing_audit["source_video_sha_mismatch_count"]
                and not editing_audit["segment_errors"]
                and not editing_audit["fact_evidence_errors"]
                and not editing_audit["derivation_errors"]
                and editing_audit["media_evidence_verified"]
            )
        )
        and processed > 0
        and not duplicate_current_rows
        and (
            args.expected_count is None
            or processed == args.expected_count
        )
    ) else 2


def _empty_editing_audit() -> dict[str, Any]:
    return {
        "present": False,
        "status_counts": {},
        "semantic_status_counts": {},
        "missing_current_indexes": [],
        "duplicate_current_indexes": [],
        "technical_failure_count": 0,
        "index_sha_errors": [],
        "evidence_sha_errors": [],
        "policy_errors": [],
        "source_video_sha_mismatch_count": 0,
        "segment_errors": [],
        "fact_evidence_errors": [],
        "derivation_errors": [],
        "media_evidence_verified": False,
    }


def _editing_index_audit(
    connection: sqlite3.Connection,
    *,
    source_root_override: str | None,
    verify_media: bool,
) -> dict[str, Any]:
    objects = {
        (row[0], row[1])
        for row in connection.execute(
            "SELECT type,name FROM sqlite_master WHERE type IN ('table','index')"
        )
    }
    if ("table", "native_video_editing_indexes") not in objects:
        return _empty_editing_audit()
    total_index_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM native_video_editing_indexes"
        ).fetchone()[0]
    )
    if total_index_count == 0:
        return _empty_editing_audit()
    current_index_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM native_video_editing_indexes WHERE is_current=1"
        ).fetchone()[0]
    )
    result = _empty_editing_audit()
    result["present"] = True
    result["missing_current_indexes"] = [
        str(row[0])
        for row in connection.execute(
            """
            SELECT r.relative_path
            FROM native_video_reports r
            LEFT JOIN native_video_editing_indexes i
              ON i.clip_id=r.clip_id
             AND i.attempt_id=r.attempt_id
             AND i.is_current=1
            WHERE r.is_current=1 AND i.clip_id IS NULL
            ORDER BY r.relative_path
            """
        )
    ]
    if current_index_count == 0:
        return result
    result["status_counts"] = {
        row[0]: row[1]
        for row in connection.execute(
            """
            SELECT editing_status,COUNT(*)
            FROM native_video_editing_indexes
            WHERE is_current=1
            GROUP BY editing_status
            """
        )
    }
    result["semantic_status_counts"] = {
        row[0]: row[1]
        for row in connection.execute(
            """
            SELECT semantic_status,COUNT(*)
            FROM native_video_editing_indexes
            WHERE is_current=1
            GROUP BY semantic_status
            """
        )
    }
    result["duplicate_current_indexes"] = [
        {"clip_id": row[0], "count": row[1]}
        for row in connection.execute(
            """
            SELECT clip_id,COUNT(*)
            FROM native_video_editing_indexes
            WHERE is_current=1
            GROUP BY clip_id
            HAVING COUNT(*)>1
            """
        )
    ]
    result["technical_failure_count"] = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_indexes
            WHERE is_current=1 AND editing_status='technical_failure'
            """
        ).fetchone()[0]
    )
    result["index_sha_errors"] = _editing_index_sha_errors(connection)
    result["evidence_sha_errors"] = _editing_evidence_sha_errors(connection)
    result["policy_errors"] = _editing_policy_application_errors(connection)
    result["segment_errors"] = _editing_segment_errors(connection)
    result["fact_evidence_errors"] = _editing_fact_evidence_errors(
        connection
    )
    result["source_video_sha_mismatch_count"] = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_policy_applications p
            JOIN native_video_editing_indexes i
              ON i.clip_id=p.clip_id
             AND i.attempt_id=p.attempt_id
             AND i.is_current=1
            WHERE p.source_video_sha256_before IS NULL
               OR p.source_video_sha256_after IS NULL
               OR p.source_video_sha256_before != i.source_sha256
               OR p.source_video_sha256_after != i.source_sha256
            """
        ).fetchone()[0]
    )
    pre_replay_errors = (
        result["index_sha_errors"]
        or result["evidence_sha_errors"]
        or result["policy_errors"]
        or result["segment_errors"]
        or result["fact_evidence_errors"]
        or result["source_video_sha_mismatch_count"]
    )
    if verify_media and not pre_replay_errors:
        result["derivation_errors"] = _editing_derivation_errors(
            connection,
            source_root_override=source_root_override,
        )
        result["media_evidence_verified"] = not result[
            "derivation_errors"
        ]
    elif verify_media:
        result["derivation_errors"] = [
            "v9 media evidence replay was blocked by database evidence "
            "binding errors"
        ]
    else:
        result["derivation_errors"] = [
            "v9 media evidence replay was not performed"
        ]
    return result


def _editing_index_sha_errors(connection: sqlite3.Connection) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT clip_id,attempt_id,relative_path,index_json,index_sha256,
               editing_policy_sha256,editing_status,semantic_status
        FROM native_video_editing_indexes i
        JOIN native_video_reports r USING(clip_id,attempt_id)
        WHERE i.is_current=1
        ORDER BY relative_path
        """
    ).fetchall()
    for row in rows:
        try:
            index = strict_json_loads(row["index_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(f"{row['relative_path']}: index_json is invalid")
            continue
        calculated = json_sha256(index)
        if calculated != row["index_sha256"]:
            errors.append(
                f"{row['relative_path']}: index_sha256 mismatch "
                f"({calculated} != {row['index_sha256']})"
            )
        if row["editing_policy_sha256"] != editing_policy_sha256():
            errors.append(f"{row['relative_path']}: editing policy SHA mismatch")
        validation_errors = validate_clip_index(index)
        if validation_errors:
            errors.append(
                f"{row['relative_path']}: index contract error: "
                f"{validation_errors[0]}"
            )
        if index.get("editing_status") != row["editing_status"]:
            errors.append(f"{row['relative_path']}: index editing_status differs from row")
        if index.get("semantic_status") != row["semantic_status"]:
            errors.append(f"{row['relative_path']}: index semantic_status differs from row")
    return errors


def _editing_evidence_sha_errors(connection: sqlite3.Connection) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT e.*,c.attempt_id AS chunk_attempt_id,
               c.generator_run_id,c.reviewer_run_id,c.adjudicator_run_id,
               r.run_id AS joined_run_id,r.attempt_id AS run_attempt_id,
               r.chunk_id AS run_chunk_id,r.clip_id AS run_clip_id,
               r.role AS run_role
        FROM native_video_editing_evidence e
        JOIN native_video_editing_indexes i
          ON i.clip_id=e.clip_id
         AND i.attempt_id=e.attempt_id
         AND i.is_current=1
        LEFT JOIN native_video_chunks c ON c.chunk_id=e.chunk_id
        LEFT JOIN native_video_runs r ON r.run_id=e.source_run_id
        ORDER BY e.evidence_id
        """
    ).fetchall()
    expected_roles = {
        "qwen_generator": ("generator", "generator_run_id"),
        "gemma_blind_reviewer": (
            "blind_reviewer",
            "reviewer_run_id",
        ),
        "gemma_adjudicator": ("adjudicator", "adjudicator_run_id"),
    }
    for row in rows:
        try:
            value = strict_json_loads(row["value_json"])
            metrics = strict_json_loads(row["metrics_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(f"{row['evidence_id']}: evidence JSON is invalid")
            continue
        payload = {
            "clip_id": row["clip_id"],
            "attempt_id": row["attempt_id"],
            "chunk_id": row["chunk_id"],
            "field_path": row["field_path"],
            "value": value,
            "source_kind": row["source_kind"],
            "source_run_id": row["source_run_id"],
            "confidence": row["confidence"],
            "metrics": metrics,
        }
        calculated = json_sha256(payload)
        if calculated != row["evidence_sha256"]:
            errors.append(
                f"{row['evidence_id']}: evidence_sha256 mismatch "
                f"({calculated} != {row['evidence_sha256']})"
            )
        calculated_id = json_sha256(
            {
                "clip_id": row["clip_id"],
                "attempt_id": row["attempt_id"],
                "chunk_id": row["chunk_id"],
                "field_path": row["field_path"],
                "source_kind": row["source_kind"],
                "source_run_id": row["source_run_id"],
                "evidence_sha256": row["evidence_sha256"],
            }
        )
        if calculated_id != row["evidence_id"]:
            errors.append(f"{row['evidence_id']}: evidence_id mismatch")
        for detail in validate_evidence_metrics(metrics):
            errors.append(f"{row['evidence_id']}: {detail}")
        if row["chunk_attempt_id"] != row["attempt_id"]:
            errors.append(f"{row['evidence_id']}: chunk attempt mismatch")
        expected_role = expected_roles.get(row["source_kind"])
        if expected_role is None:
            if row["source_run_id"] is not None:
                errors.append(
                    f"{row['evidence_id']}: technical evidence has "
                    "source_run_id"
                )
            continue
        role, pointer_column = expected_role
        if (
            row["joined_run_id"] is None
            or row["run_role"] != role
            or row["run_attempt_id"] != row["attempt_id"]
            or row["run_chunk_id"] != row["chunk_id"]
            or row["run_clip_id"] != row["clip_id"]
            or row["source_run_id"] != row[pointer_column]
        ):
            errors.append(
                f"{row['evidence_id']}: model evidence source run "
                "is not the current role pointer"
            )
    coverage_rows = connection.execute(
        """
        SELECT c.chunk_id,c.attempt_id,r.relative_path,
               COUNT(e.evidence_id) AS evidence_count,
               COUNT(DISTINCT CASE
                   WHEN e.source_kind IN (
                        'optical_flow','affine_transform',
                        'luminance','image_quality','derived_policy'
                   )
                   THEN e.source_kind
               END) AS technical_kind_count
        FROM native_video_chunks c
        JOIN native_video_reports r
          ON r.attempt_id=c.attempt_id AND r.is_current=1
        LEFT JOIN native_video_editing_evidence e
          ON e.attempt_id=c.attempt_id AND e.chunk_id=c.chunk_id
        GROUP BY c.chunk_id,c.attempt_id,r.relative_path
        """
    ).fetchall()
    for row in coverage_rows:
        if int(row["evidence_count"]) == 0:
            errors.append(
                f"{row['relative_path']} {row['chunk_id']}: "
                "editing evidence is missing"
            )
        elif int(row["technical_kind_count"]) != 5:
            errors.append(
                f"{row['relative_path']} {row['chunk_id']}: "
                "required technical evidence kinds are incomplete"
            )
    return errors


def _editing_segment_errors(
    connection: sqlite3.Connection,
) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT i.clip_id,i.attempt_id,r.relative_path,i.index_json
        FROM native_video_editing_indexes i
        JOIN native_video_reports r USING(clip_id,attempt_id)
        WHERE i.is_current=1
        ORDER BY r.relative_path
        """
    ).fetchall()
    json_columns = {
        "stable_facts": "stable_facts_json",
        "candidate_facts": "candidate_facts_json",
        "disputed_facts": "disputed_facts_json",
        "camera_motion": "motion_json",
        "lighting": "lighting_json",
        "quality": "quality_json",
        "editor_tags": "editor_tags_json",
        "provenance": "provenance_json",
    }
    for row in rows:
        try:
            index = strict_json_loads(row["index_json"])
            expected_segments = index["segments"]
        except (
            KeyError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ):
            errors.append(f"{row['relative_path']}: index segments invalid")
            continue
        stored = connection.execute(
            """
            SELECT *
            FROM native_video_editing_segments
            WHERE clip_id=? AND attempt_id=?
            ORDER BY segment_index
            """,
            (row["clip_id"], row["attempt_id"]),
        ).fetchall()
        if len(stored) != len(expected_segments):
            errors.append(
                f"{row['relative_path']}: normalized segment count differs "
                "from index_json"
            )
            continue
        for expected, actual in zip(expected_segments, stored):
            if (
                int(expected.get("segment_index", -1))
                != int(actual["segment_index"])
                or float(expected.get("start_seconds", -1))
                != float(actual["start_seconds"])
                or float(expected.get("end_seconds", -1))
                != float(actual["end_seconds"])
            ):
                errors.append(
                    f"{row['relative_path']}: segment identity/time mismatch"
                )
                continue
            for index_key, column in json_columns.items():
                try:
                    stored_value = strict_json_loads(actual[column])
                except (
                    TypeError,
                    ValueError,
                    json.JSONDecodeError,
                ):
                    errors.append(
                        f"{row['relative_path']}: {column} is invalid"
                    )
                    continue
                if stored_value != expected.get(index_key):
                    errors.append(
                        f"{row['relative_path']}: {column} differs from "
                        "index_json"
                    )
    return errors


def _editing_fact_evidence_errors(
    connection: sqlite3.Connection,
) -> list[str]:
    errors: list[str] = []
    evidence_rows = connection.execute(
        """
        SELECT e.evidence_id,e.clip_id,e.attempt_id,e.chunk_id,e.source_kind
        FROM native_video_editing_evidence e
        JOIN native_video_editing_indexes i
          ON i.clip_id=e.clip_id
         AND i.attempt_id=e.attempt_id
         AND i.is_current=1
        """
    ).fetchall()
    evidence = {
        str(row["evidence_id"]): row
        for row in evidence_rows
    }
    indexes = connection.execute(
        """
        SELECT i.clip_id,i.attempt_id,r.relative_path,i.index_json
        FROM native_video_editing_indexes i
        JOIN native_video_reports r USING(clip_id,attempt_id)
        WHERE i.is_current=1
        ORDER BY r.relative_path
        """
    ).fetchall()
    for row in indexes:
        try:
            index = strict_json_loads(row["index_json"])
        except (
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ):
            continue
        for segment in index.get("segments", []):
            chunk_id = (
                segment.get("provenance", {}).get("chunk_id")
                if isinstance(segment, dict)
                else None
            )
            for layer in (
                "stable_facts",
                "candidate_facts",
                "disputed_facts",
            ):
                for fact in segment.get(layer, []):
                    allowed_sources = set(fact.get("support", [])) | set(
                        fact.get("contradictions", [])
                    )
                    referenced_sources: set[str] = set()
                    for evidence_id in fact.get("evidence_ids", []):
                        item = evidence.get(str(evidence_id))
                        if item is None:
                            errors.append(
                                f"{row['relative_path']}: fact references "
                                f"missing evidence {evidence_id}"
                            )
                            continue
                        if (
                            item["clip_id"] != row["clip_id"]
                            or item["attempt_id"] != row["attempt_id"]
                            or item["chunk_id"] != chunk_id
                        ):
                            errors.append(
                                f"{row['relative_path']}: fact evidence "
                                "identity mismatch"
                            )
                        if item["source_kind"] not in allowed_sources:
                            errors.append(
                                f"{row['relative_path']}: fact evidence "
                                "source is not declared by the fact"
                            )
                        referenced_sources.add(
                            str(item["source_kind"])
                        )
                    required_sources = set(fact.get("support", []))
                    if not required_sources.issubset(referenced_sources):
                        errors.append(
                            f"{row['relative_path']}: fact does not bind "
                            "all declared evidence sources"
                        )
    return errors


def _editing_derivation_errors(
    connection: sqlite3.Connection,
    *,
    source_root_override: str | None,
) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT a.*,r.final_status AS current_final_status,
               i.index_json,s.host_root_path
        FROM native_video_reports r
        JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
        JOIN source_roots s ON s.source_root_id=a.source_root_id
        JOIN native_video_editing_indexes i
          ON i.clip_id=r.clip_id
         AND i.attempt_id=r.attempt_id
         AND i.is_current=1
        WHERE r.is_current=1
        ORDER BY r.relative_path
        """
    ).fetchall()
    for row in rows:
        relative_path = str(row["relative_path"])
        try:
            chunks = connection.execute(
                """
                SELECT *
                FROM native_video_chunks
                WHERE attempt_id=?
                ORDER BY chunk_index
                """,
                (row["attempt_id"],),
            ).fetchall()
            review_mode = _attempt_review_mode(connection, row, list(chunks))
            pointer_errors, run_ids = _current_role_pointer_errors(
                connection,
                row,
                list(chunks),
                review_mode=review_mode,
            )
            if pointer_errors:
                errors.append(
                    f"{relative_path}: current role pointers are invalid"
                )
                continue
            root = (
                Path(source_root_override)
                if source_root_override
                else Path(str(row["host_root_path"]))
            )
            video_path = root / relative_path
            source_sha_before = sha256_file(video_path)
            if source_sha_before != row["source_sha256"]:
                errors.append(
                    f"{relative_path}: source video SHA mismatch"
                )
                continue
            expected_segments: list[dict[str, Any]] = []
            expected_evidence: list[dict[str, Any]] = []
            for chunk in chunks:
                chunk_id = str(chunk["chunk_id"])
                reports_by_role: dict[str, dict[str, Any]] = {}
                run_ids_by_role: dict[str, str] = {}
                model_evidence = []
                generator_run = None
                for role in (
                    "generator",
                    "blind_reviewer",
                    "adjudicator",
                ):
                    run_id = run_ids.get((chunk_id, role))
                    if not run_id:
                        continue
                    run = connection.execute(
                        "SELECT * FROM native_video_runs WHERE run_id=?",
                        (run_id,),
                    ).fetchone()
                    report = strict_json_loads(run["parsed_output_json"])
                    reports_by_role[role] = report
                    run_ids_by_role[role] = run_id
                    if role in {"generator", "blind_reviewer"}:
                        model_evidence.extend(
                            model_evidence_for_report(
                                clip_id=str(row["clip_id"]),
                                attempt_id=str(row["attempt_id"]),
                                chunk_id=chunk_id,
                                role=role,
                                run=run,
                                report=report,
                            )
                        )
                    if role == "generator":
                        generator_run = run
                frames, receipt = decode_chunk_frames(
                    video_path,
                    chunk=chunk,
                    run=generator_run,
                )
                technical_evidence, analysis = (
                    technical_evidence_for_chunk(
                        clip_id=str(row["clip_id"]),
                        attempt_id=str(row["attempt_id"]),
                        chunk_id=chunk_id,
                        frames=frames,
                        receipt=receipt,
                    )
                )
                conflicts = [
                    dict(item)
                    for item in connection.execute(
                        """
                        SELECT kind,field,detail
                        FROM native_video_conflicts
                        WHERE attempt_id=? AND chunk_id=?
                        ORDER BY conflict_index
                        """,
                        (row["attempt_id"], chunk_id),
                    )
                ]
                expected_segments.append(
                    build_segment_editing_index(
                        clip_id=str(row["clip_id"]),
                        attempt_id=str(row["attempt_id"]),
                        chunk_id=chunk_id,
                        segment_index=int(chunk["chunk_index"]),
                        start_seconds=float(chunk["start_seconds"]),
                        end_seconds=float(chunk["end_seconds"]),
                        reports_by_role=reports_by_role,
                        run_ids_by_role=run_ids_by_role,
                        technical_analysis=analysis,
                        technical_evidence=technical_evidence,
                        model_evidence=model_evidence,
                        stored_conflicts=conflicts,
                    )
                )
                expected_evidence.extend(
                    item.as_row()
                    for item in model_evidence + technical_evidence
                )
            source_sha_after = sha256_file(video_path)
            if source_sha_after != source_sha_before:
                errors.append(
                    f"{relative_path}: source video changed during replay"
                )
                continue
            hard_conflict_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM native_video_conflicts
                    WHERE attempt_id=? AND kind='hard'
                    """,
                    (row["attempt_id"],),
                ).fetchone()[0]
            )
            semantic_status = semantic_status_for_clip(
                original_status=str(row["current_final_status"]),
                segments=expected_segments,
            )
            editing_decision = reduce_editing_status(
                segments=expected_segments,
                technical_failures=[],
                hard_conflict_count=hard_conflict_count,
                original_semantic_status=semantic_status,
            )
            editing_status = editing_decision.status
            expected_index = clip_index_json(
                clip_id=str(row["clip_id"]),
                attempt_id=str(row["attempt_id"]),
                source_sha256=str(row["source_sha256"]),
                relative_path=relative_path,
                original_semantic_status=str(row["current_final_status"]),
                semantic_status=semantic_status,
                editing_status=editing_status,
                segments=expected_segments,
                technical_failures=[],
                editing_status_reasons=editing_decision.reasons,
            )
            stored_index = strict_json_loads(row["index_json"])
            if expected_index != stored_index:
                errors.append(
                    f"{relative_path}: stored index cannot be reproduced "
                    "from current runs and decoded RGB24 evidence"
                )
            stored_evidence = [
                dict(item)
                for item in connection.execute(
                    """
                    SELECT evidence_id,clip_id,attempt_id,chunk_id,
                           field_path,value_json,source_kind,source_run_id,
                           confidence,metrics_json,evidence_sha256
                    FROM native_video_editing_evidence
                    WHERE clip_id=? AND attempt_id=?
                    ORDER BY evidence_id
                    """,
                    (row["clip_id"], row["attempt_id"]),
                )
            ]
            expected_evidence.sort(key=lambda item: item["evidence_id"])
            if stored_evidence != expected_evidence:
                errors.append(
                    f"{relative_path}: stored evidence cannot be "
                    "reproduced from current runs and decoded RGB24"
                )
        except Exception as exc:
            errors.append(
                f"{relative_path}: media evidence replay failed: "
                f"{type(exc).__name__}: {exc}"
            )
    return errors


def _editing_policy_application_errors(connection: sqlite3.Connection) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT p.*,i.editing_status,i.semantic_status,
               i.index_sha256 AS row_index_sha256,
               i.source_sha256 AS index_source_sha256
        FROM native_video_editing_policy_applications p
        JOIN native_video_editing_indexes i
          ON i.clip_id=p.clip_id AND i.attempt_id=p.attempt_id AND i.is_current=1
        ORDER BY p.relative_path
        """
    ).fetchall()
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (str(row["clip_id"]), str(row["attempt_id"]))
        if key in seen:
            errors.append(f"{row['relative_path']}: duplicate v9 policy application")
            continue
        seen.add(key)
        checks = {
            "editing_policy_version": EDITING_POLICY_VERSION,
            "editing_policy_sha256": editing_policy_sha256(),
            "editing_status_after": row["editing_status"],
            "semantic_status_after": row["semantic_status"],
            "index_sha256": row["row_index_sha256"],
        }
        for column, expected in checks.items():
            if str(row[column]) != str(expected):
                errors.append(
                    f"{row['relative_path']}: policy application {column} mismatch"
                )
        if int(row["model_run_count_before"]) != int(row["model_run_count_after"]):
            errors.append(f"{row['relative_path']}: v9 policy application changed model run count")
        actual_run_count = _attempt_run_count(
            connection,
            str(row["attempt_id"]),
        )
        if int(row["model_run_count_after"]) != actual_run_count:
            errors.append(
                f"{row['relative_path']}: v9 policy application run count "
                "does not match the attempt"
            )
        if row["parsed_outputs_sha256_before"] != row["parsed_outputs_sha256_after"]:
            errors.append(f"{row['relative_path']}: v9 policy application changed parsed output hash")
        chunks = connection.execute(
            """
            SELECT *
            FROM native_video_chunks
            WHERE attempt_id=?
            ORDER BY chunk_index
            """,
            (row["attempt_id"],),
        ).fetchall()
        actual_parsed_sha = _current_pointer_parsed_outputs_sha256(
            connection,
            list(chunks),
        )
        if row["parsed_outputs_sha256_after"] != actual_parsed_sha:
            errors.append(
                f"{row['relative_path']}: v9 parsed output binding "
                "does not match current role pointers"
            )
        if row["source_sha256"] != row["index_source_sha256"]:
            errors.append(
                f"{row['relative_path']}: v9 policy source SHA mismatch"
            )
        expected_application_id = json_sha256(
            {
                "clip_id": row["clip_id"],
                "attempt_id": row["attempt_id"],
                "policy": editing_policy_sha256(),
                "index_sha256": row["row_index_sha256"],
            }
        )
        if row["application_id"] != expected_application_id:
            errors.append(
                f"{row['relative_path']}: v9 application_id mismatch"
            )
        try:
            validation = strict_json_loads(row["validation_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(f"{row['relative_path']}: validation_json is invalid")
            continue
        if validation.get("validation_errors"):
            errors.append(f"{row['relative_path']}: v9 validation errors are recorded")
        if row["editing_status"] != "technical_failure" and validation.get("technical_failures"):
            errors.append(f"{row['relative_path']}: non-failure v9 index recorded technical failures")
    missing_apps = connection.execute(
        """
        SELECT i.clip_id,i.attempt_id,i.index_sha256
        FROM native_video_editing_indexes i
        LEFT JOIN native_video_editing_policy_applications p
          ON p.clip_id=i.clip_id AND p.attempt_id=i.attempt_id
        WHERE i.is_current=1 AND p.application_id IS NULL
        """
    ).fetchall()
    for row in missing_apps:
        errors.append(f"{row['clip_id']}: missing v9 policy application")
    return errors


def _is_absolute_path_text(value: str) -> bool:
    try:
        return (
            PureWindowsPath(value).is_absolute()
            or PurePosixPath(value).is_absolute()
        )
    except (OSError, ValueError):
        return False


def _ffmpeg_argv_portability_errors(
    connection: sqlite3.Connection,
) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT run_id,relative_path,role,raw_output_json
        FROM native_video_runs
        ORDER BY relative_path,run_id
        """
    ).fetchall()
    for row in rows:
        try:
            raw_output = strict_json_loads(row["raw_output_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(
                f"{row['relative_path']} {row['role']} run {row['run_id']}: "
                "raw output JSON is invalid"
            )
            continue
        if not isinstance(raw_output, dict):
            errors.append(
                f"{row['relative_path']} {row['role']} run {row['run_id']}: "
                "raw output must be an object"
            )
            continue
        argv = raw_output.get("ffmpeg_argv")
        if argv is None:
            continue
        if not isinstance(argv, list):
            errors.append(
                f"{row['relative_path']} {row['role']} run {row['run_id']}: "
                "ffmpeg_argv must be an array"
            )
            continue
        invalid_values = [
            value
            for value in argv
            if not isinstance(value, str) or _is_absolute_path_text(value)
        ]
        if invalid_values:
            errors.append(
                f"{row['relative_path']} {row['role']} run {row['run_id']}: "
                "ffmpeg_argv contains a non-string or absolute path"
            )
    return errors


def _latest_attempt_errors(connection: sqlite3.Connection) -> list[str]:
    """Require each clip's newest attempt to be the completed current report."""
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT a.clip_id,a.attempt_id,a.relative_path,a.status,a.created_at,
               r.attempt_id AS current_attempt_id
        FROM native_video_attempts a
        LEFT JOIN native_video_reports r
          ON r.clip_id=a.clip_id AND r.is_current=1
        ORDER BY a.clip_id,a.created_at DESC,a.attempt_id DESC
        """
    ).fetchall()
    seen: set[str] = set()
    for row in rows:
        clip_id = str(row["clip_id"])
        if clip_id in seen:
            continue
        seen.add(clip_id)
        if str(row["status"]) != "completed":
            errors.append(
                f"{row['relative_path']}: latest attempt {row['attempt_id']} "
                f"has status {row['status']!r}"
            )
        if str(row["current_attempt_id"] or "") != str(row["attempt_id"]):
            errors.append(
                f"{row['relative_path']}: latest attempt {row['attempt_id']} "
                "is not the current report attempt"
            )
    return errors


def _current_attempt_errors(
    connection: sqlite3.Connection,
) -> tuple[
    list[str],
    list[str],
    list[str],
    list[str],
    list[str],
    list[str],
]:
    connection.row_factory = sqlite3.Row
    plan_errors: list[str] = []
    pointer_errors: list[str] = []
    receipt_errors: list[str] = []
    parsed_errors: list[str] = []
    policy_errors: list[str] = []
    review_errors: list[str] = []
    rows = connection.execute(
        """
        SELECT a.*,
               r.clip_id AS report_clip_id,
               r.attempt_id AS report_attempt_id,
               r.source_sha256 AS report_source_sha256,
               r.relative_path AS report_relative_path,
               r.generator_run_id AS report_generator_run_id,
               r.reviewer_run_id AS report_reviewer_run_id,
               r.adjudication_run_id AS report_adjudication_run_id,
               r.final_status AS current_final_status,
               r.final_report_json AS current_final_report_json
        FROM native_video_reports r
        JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
        WHERE r.is_current=1
        ORDER BY r.relative_path
        """
    ).fetchall()
    for attempt in rows:
        report_identity_checks = {
            "clip_id": (attempt["report_clip_id"], attempt["clip_id"]),
            "attempt_id": (attempt["report_attempt_id"], attempt["attempt_id"]),
            "source_sha256": (
                attempt["report_source_sha256"],
                attempt["source_sha256"],
            ),
            "relative_path": (
                attempt["report_relative_path"],
                attempt["relative_path"],
            ),
        }
        for field, (actual, expected) in report_identity_checks.items():
            if str(actual) != str(expected):
                pointer_errors.append(
                    f"{attempt['relative_path']}: current report {field} mismatch "
                    f"({actual!r} != {expected!r})"
                )
        chunks = connection.execute(
            "SELECT * FROM native_video_chunks WHERE attempt_id=? ORDER BY chunk_index",
            (attempt["attempt_id"],),
        ).fetchall()
        plan_errors.extend(
            f"{attempt['relative_path']}: {error}"
            for error in _attempt_chunk_plan_errors(attempt, chunks)
        )
        review_mode = _attempt_review_mode(connection, attempt, chunks)
        local_pointer_errors, run_ids = _current_role_pointer_errors(
            connection,
            attempt,
            chunks,
            review_mode=review_mode,
        )
        pointer_errors.extend(f"{attempt['relative_path']}: {error}" for error in local_pointer_errors)
        if chunks:
            first = chunks[0]
            report_pointer_checks = {
                "generator_run_id": (
                    attempt["report_generator_run_id"],
                    first["generator_run_id"],
                ),
                "reviewer_run_id": (
                    attempt["report_reviewer_run_id"],
                    first["reviewer_run_id"],
                ),
                "adjudication_run_id": (
                    attempt["report_adjudication_run_id"],
                    first["adjudicator_run_id"],
                ),
            }
            for field, (actual, expected) in report_pointer_checks.items():
                if str(actual) != str(expected):
                    pointer_errors.append(
                        f"{attempt['relative_path']}: report {field} is not the "
                        "first current chunk pointer"
                    )
        try:
            identity = ClipIdentity(
                clip_id=attempt["clip_id"],
                source_sha256=attempt["source_sha256"],
                source_size=int(attempt["source_size"]),
                duration_seconds=float(attempt["source_duration"]),
                relative_path=attempt["relative_path"],
                source_root_id=attempt["source_root_id"],
            )
        except (TypeError, ValueError):
            pointer_errors.append(
                f"{attempt['relative_path']}: attempt source identity is invalid"
            )
            continue
        receipt_errors.extend(
            f"{attempt['relative_path']}: {detail}"
            for _chunk_id, detail in _sample_receipt_errors(
                connection,
                identity=identity,
                chunks=chunks,
                run_ids=run_ids,
                review_mode=review_mode,
            )
        )
        parsed_errors.extend(_current_pointer_contract_errors(connection, attempt, chunks))
        policy_errors.extend(
            f"{attempt['relative_path']}: {error}"
            for error in _policy_application_integrity_errors(
                connection,
                attempt=attempt,
                identity=identity,
                chunks=chunks,
                current_status=str(attempt["current_final_status"]),
            )
        )
        (
            recomputed_status,
            recomputed_conflicts,
            recompute_errors,
            recomputed_report,
        ) = _recompute_current_review(connection, attempt, chunks)
        if recompute_errors:
            review_errors.extend(f"{attempt['relative_path']}: {error}" for error in recompute_errors[:3])
        if recomputed_status != str(attempt["current_final_status"]):
            review_errors.append(
                f"{attempt['relative_path']}: recomputed status {recomputed_status!r} != current {attempt['current_final_status']!r}"
            )
        if _conflict_fingerprint(recomputed_conflicts) != _conflict_fingerprint(_stored_conflicts(connection, attempt["attempt_id"])):
            review_errors.append(f"{attempt['relative_path']}: stored conflicts do not match recomputed current A/B conflicts")
        try:
            stored_report = (
                strict_json_loads(attempt["current_final_report_json"])
                if attempt["current_final_report_json"]
                else None
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            stored_report = None
            review_errors.append(
                f"{attempt['relative_path']}: current final_report_json is invalid"
            )
        if stored_report != recomputed_report:
            review_errors.append(
                f"{attempt['relative_path']}: final report does not match current adjudicator aggregate"
            )
    return (
        plan_errors,
        pointer_errors,
        receipt_errors,
        parsed_errors,
        policy_errors,
        review_errors,
    )


def _current_pointer_contract_errors(connection: sqlite3.Connection, attempt: sqlite3.Row, chunks: list[sqlite3.Row]) -> list[str]:
    errors: list[str] = []
    for chunk in chunks:
        for role, column in (
            ("generator", "generator_run_id"),
            ("blind_reviewer", "reviewer_run_id"),
            ("adjudicator", "adjudicator_run_id"),
        ):
            run_id = chunk[column]
            if not run_id:
                continue
            row = connection.execute(
                """
                SELECT parsed_output_json,raw_output_json,runtime_config_json
                FROM native_video_runs
                WHERE run_id=? AND status='parsed'
                """,
                (run_id,),
            ).fetchone()
            if row is None or not row["parsed_output_json"]:
                errors.append(f"{attempt['relative_path']} chunk {chunk['chunk_index']} {role}: parsed JSON missing")
                continue
            try:
                report = strict_json_loads(row["parsed_output_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                errors.append(f"{attempt['relative_path']} chunk {chunk['chunk_index']} {role}: parsed JSON invalid")
                continue
            try:
                duration = (
                    float(chunk["end_seconds"])
                    - float(chunk["start_seconds"])
                )
                runtime_value = strict_json_loads(row["runtime_config_json"] or "{}")
                if not isinstance(runtime_value, dict):
                    raise TypeError("runtime config must be an object")
                context = _prompt_context_from_runtime(runtime_value)
            except (TypeError, ValueError, json.JSONDecodeError):
                errors.append(
                    f"{attempt['relative_path']} chunk {chunk['chunk_index']} "
                    f"{role}: chunk duration or prompt context is invalid"
                )
                continue
            try:
                raw_output = strict_json_loads(row["raw_output_json"] or "{}")
                if not isinstance(raw_output, dict):
                    raise TypeError("raw output must be an object")
                reparsed_raw = parse_response(str(raw_output["stdout"])).report
                reparsed, raw_canonicalization = canonicalize_role_report(
                    reparsed_raw,
                    frame_ids=context.frame_ids,
                    duration_seconds=duration,
                )
            except (
                ContractError,
                KeyError,
                TypeError,
                ValueError,
                json.JSONDecodeError,
            ):
                errors.append(
                    f"{attempt['relative_path']} chunk {chunk['chunk_index']} "
                    f"{role}: raw stdout cannot reproduce parsed JSON"
                )
                continue
            try:
                runtime_value = strict_json_loads(row["runtime_config_json"] or "{}")
                if not isinstance(runtime_value, dict):
                    raise TypeError("runtime config must be an object")
                canonicalization = runtime_value.get("canonicalization")
                if raw_canonicalization:
                    if not canonicalization_provenance_matches(
                        canonicalization,
                        raw_canonicalization,
                    ):
                        raise ValueError("canonicalization provenance does not match raw output")
                elif canonicalization is not None:
                    raise ValueError("unexpected canonicalization provenance")
            except (TypeError, ValueError, json.JSONDecodeError):
                errors.append(
                    f"{attempt['relative_path']} chunk {chunk['chunk_index']} "
                    f"{role}: canonicalization provenance is invalid"
                )
                continue
            if reparsed != report:
                errors.append(
                    f"{attempt['relative_path']} chunk {chunk['chunk_index']} "
                    f"{role}: parsed JSON differs from reparsed raw stdout"
                )
                continue
            for error in validate_role_report(
                report,
                duration,
                frame_ids=context.frame_ids,
                deterministic_canvas_layout=context.canvas_layout,
            ):
                errors.append(f"{attempt['relative_path']} chunk {chunk['chunk_index']} {role}: {error}")
                break
    return errors


if __name__ == "__main__":
    raise SystemExit(main())
