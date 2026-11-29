"""Rejudge cached native-video reports with the v8 deterministic review policy."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

try:
    from scripts.native_video_contract import json_sha256, strict_json_loads
    from scripts.native_video_pipeline import (
        ClipIdentity,
        DEFAULT_MAX_TOKENS,
        PROMPT_SHA256,
        _attempt_schema_bundle,
        _current_role_pointer_errors,
        _is_absolute_path_text,
        _publish_report,
        _recompute_current_review,
        review_policy_sha256,
        current_generation_freshness_errors,
    )
    from scripts.native_video_migrations import (
        _remove_database_copy,
        backup_closed_database,
        sha256_file,
    )
    from scripts.native_video_store import create_schema
except ModuleNotFoundError:
    from native_video_contract import json_sha256, strict_json_loads
    from native_video_pipeline import (
        ClipIdentity,
        DEFAULT_MAX_TOKENS,
        PROMPT_SHA256,
        _attempt_schema_bundle,
        _current_role_pointer_errors,
        _is_absolute_path_text,
        _publish_report,
        _recompute_current_review,
        review_policy_sha256,
        current_generation_freshness_errors,
    )
    from native_video_migrations import (
        _remove_database_copy,
        backup_closed_database,
        sha256_file,
    )
    from native_video_store import create_schema

def _rejudge_eligibility(path: Path) -> list[str]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        # Keep rejudge and the standalone v2 builder on one immutable
        # generation-identity gate.  The helper reconstructs dynamic schema
        # with the persisted review mode and validates the complete run
        # profile in addition to prompt/schema/max_tokens.
        errors = current_generation_freshness_errors(connection)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT a.*
            FROM native_video_reports r
            JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
            WHERE r.is_current=1
            ORDER BY a.relative_path
            """
        ).fetchall()
        for row in rows:
            chunks = connection.execute(
                "SELECT * FROM native_video_chunks WHERE attempt_id=? ORDER BY chunk_index",
                (row["attempt_id"],),
            ).fetchall()
            try:
                _status, _conflicts, recompute_errors, final_report = (
                    _recompute_current_review(connection, row, list(chunks))
                )
            except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                recompute_errors = [f"current role contract cannot be replayed: {exc}"]
                final_report = None
            errors.extend(f"{row['relative_path']}: {detail}" for detail in recompute_errors)
            if final_report is None and not recompute_errors:
                errors.append(
                    f"{row['relative_path']}: current role contract has no valid aggregate report"
                )
        return list(dict.fromkeys(errors))
    finally:
        connection.close()


def rejudge_database(path: Path) -> dict[str, Any]:
    """Rejudge an already isolated writable database copy in place."""
    eligibility_errors = _rejudge_eligibility(path)
    if eligibility_errors:
        return {
            "database": str(path),
            "status": "requires_fresh_inference",
            "eligibility_errors": eligibility_errors,
            "added_model_runs": 0,
        }
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    create_schema(connection)
    before_runs = connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
    sanitized_ffmpeg_argv_rows = 0
    before = [
        dict(row)
        for row in connection.execute(
            """
            SELECT relative_path,final_status,attempt_id
            FROM native_video_reports
            WHERE is_current=1
            ORDER BY relative_path
            """
        )
    ]
    rows = connection.execute(
        """
        SELECT a.*,r.final_status AS current_final_status
        FROM native_video_reports r
        JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
        WHERE r.is_current=1
        ORDER BY r.relative_path
        """
    ).fetchall()
    after: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    total_conflicts = {"hard": 0, "soft": 0, "motion_state_soft": 0, "motion_direction_hard": 0}
    for row in rows:
        identity = ClipIdentity(
            clip_id=row["clip_id"],
            source_sha256=row["source_sha256"],
            source_size=int(row["source_size"]),
            duration_seconds=float(row["source_duration"]),
            relative_path=row["relative_path"],
            source_root_id=row["source_root_id"],
        )
        chunks = connection.execute(
            "SELECT * FROM native_video_chunks WHERE attempt_id=? ORDER BY chunk_index",
            (row["attempt_id"],),
        ).fetchall()
        pointer_errors, run_ids = _current_role_pointer_errors(
            connection,
            row,
            list(chunks),
        )
        (
            final_status,
            conflicts,
            _recompute_errors,
            final_report,
        ) = _recompute_current_review(
            connection,
            row,
            list(chunks),
        )
        if pointer_errors:
            final_status = "unverified"
            final_report = None
        for _chunk_id, conflict in conflicts:
            if conflict.kind in total_conflicts:
                total_conflicts[conflict.kind] += 1
            if conflict.field == "camera_movement.state":
                total_conflicts["motion_state_soft"] += 1
            if conflict.field == "camera_movement.direction":
                total_conflicts["motion_direction_hard"] += 1
        _publish_report(
            connection,
            identity=identity,
            attempt_id=row["attempt_id"],
            run_ids=run_ids,
            final_status=final_status,
            final_report=final_report,
            conflicts=conflicts,
            update_attempt=False,
            application_kind="cached_rejudge",
        )
        item = {
            "relative_path": row["relative_path"],
            "before_status": row["current_final_status"],
            "after_status": final_status,
            "hard_conflicts": sum(1 for _, conflict in conflicts if conflict.kind == "hard"),
            "soft_conflicts": sum(1 for _, conflict in conflicts if conflict.kind == "soft"),
            "motion_state_conflicts": sum(1 for _, conflict in conflicts if conflict.field == "camera_movement.state"),
        }
        after.append(item)
        if item["before_status"] != item["after_status"]:
            changed.append(item)
    after_runs = connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
    status_counts = {
        row[0]: row[1]
        for row in connection.execute(
            "SELECT final_status,COUNT(*) FROM native_video_reports WHERE is_current=1 GROUP BY final_status"
        )
    }
    connection.commit()
    connection.close()
    return {
        "database": str(path),
        "review_policy_sha256": review_policy_sha256(),
        "before": before,
        "after": after,
        "changed": changed,
        "status_counts": status_counts,
        "conflict_counts": total_conflicts,
        "before_run_count": before_runs,
        "after_run_count": after_runs,
        "added_model_runs": after_runs - before_runs,
        "sanitized_ffmpeg_argv_rows": sanitized_ffmpeg_argv_rows,
        "status": "rejudged",
    }


def rejudge_copy(source: Path, destination: Path) -> dict[str, Any]:
    source = source.expanduser().resolve()
    destination = destination.expanduser().resolve()
    source_sha256_before = sha256_file(source)
    eligibility_errors = _rejudge_eligibility(source)
    if eligibility_errors:
        return {
            "source_database": str(source),
            "database": str(destination),
            "status": "requires_fresh_inference",
            "eligibility_errors": eligibility_errors,
            "source_sha256_before": source_sha256_before,
            "source_sha256_after": sha256_file(source),
            "source_unchanged": True,
            "destination_created": False,
            "added_model_runs": 0,
        }
    backup_closed_database(source, destination)
    try:
        summary = rejudge_database(destination)
    except Exception:
        _remove_database_copy(destination)
        raise
    source_sha256_after = sha256_file(source)
    summary.update({
        "source_database": str(source),
        "database": str(destination),
        "source_sha256_before": source_sha256_before,
        "source_sha256_after": source_sha256_after,
        "source_unchanged": source_sha256_before == source_sha256_after,
    })
    if not summary["source_unchanged"]:
        _remove_database_copy(destination)
        raise RuntimeError("source database changed during cached rejudge copy")
    return summary


def _sanitize_existing_ffmpeg_argv(connection: sqlite3.Connection) -> int:
    connection.row_factory = sqlite3.Row
    changed = 0
    rows = connection.execute(
        """
        SELECT run_id,relative_path,raw_output_json
        FROM native_video_runs
        WHERE raw_output_json IS NOT NULL
        """
    ).fetchall()
    for row in rows:
        try:
            raw = strict_json_loads(row["raw_output_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        argv = raw.get("ffmpeg_argv")
        if not isinstance(argv, list):
            continue
        placeholder = "{source_root}/" + str(row["relative_path"]).replace("\\", "/")
        sanitized = []
        replaced = False
        for index, value in enumerate(argv):
            text = str(value)
            if _is_absolute_path_text(text):
                windows = PureWindowsPath(text)
                posix = PurePosixPath(text)
                leaf = windows.name if windows.is_absolute() else posix.name
                if index == 0 and leaf.casefold() in {
                    "ffmpeg",
                    "ffmpeg.exe",
                    "ffprobe",
                    "ffprobe.exe",
                }:
                    sanitized.append(leaf)
                else:
                    sanitized.append(placeholder)
                replaced = True
            else:
                sanitized.append(text)
        if replaced:
            raw["ffmpeg_argv"] = sanitized
            connection.execute(
                "UPDATE native_video_runs SET raw_output_json=? WHERE run_id=?",
                (json.dumps(raw, ensure_ascii=False), row["run_id"]),
            )
            changed += 1
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Closed read-only source database")
    parser.add_argument(
        "--output-database",
        required=True,
        help="New database copy to create and rejudge; must not already exist",
    )
    parser.add_argument("--output-json")
    args = parser.parse_args()
    summary = rejudge_copy(
        Path(args.database),
        Path(args.output_database),
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.output_json:
        Path(args.output_json).expanduser().resolve().write_text(text + "\n", encoding="utf-8")
    if summary.get("status") == "requires_fresh_inference":
        return 3
    return 0 if summary["added_model_runs"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
