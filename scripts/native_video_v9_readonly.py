#!/usr/bin/env python3
"""Read-only inspection and export utility for Native Video v9 editing indexes."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any


REQUIRED_TABLES = {
    "native_video_attempts",
    "native_video_editing_evidence",
    "native_video_editing_indexes",
    "native_video_editing_policy_applications",
    "native_video_editing_segments",
    "native_video_runs",
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def open_readonly(path: Path) -> sqlite3.Connection:
    resolved = path.expanduser().resolve(strict=True)
    connection = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro&immutable=1",
        uri=True,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def json_value(value: str) -> Any:
    return json.loads(value)


def verify_schema(connection: sqlite3.Connection) -> None:
    present = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing = sorted(REQUIRED_TABLES - present)
    if missing:
        raise RuntimeError(f"missing required tables: {', '.join(missing)}")


def build_summary(database: Path, expected_sha256: str | None) -> dict[str, Any]:
    actual_sha256 = sha256_file(database)
    if expected_sha256 and actual_sha256 != expected_sha256.lower():
        raise RuntimeError(
            f"database SHA-256 mismatch: expected {expected_sha256.lower()}, "
            f"got {actual_sha256}"
        )

    with closing(open_readonly(database)) as connection:
        verify_schema(connection)
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_errors = len(
            connection.execute("PRAGMA foreign_key_check").fetchall()
        )
        status_rows = connection.execute(
            """
            SELECT editing_status, semantic_status, COUNT(*) AS count
            FROM native_video_editing_indexes
            WHERE is_current=1
            GROUP BY editing_status, semantic_status
            ORDER BY editing_status, semantic_status
            """
        ).fetchall()
        clips = connection.execute(
            """
            SELECT
                json_extract(index_json, '$.relative_path') AS relative_path,
                clip_id,
                attempt_id,
                editing_status,
                semantic_status,
                source_sha256,
                index_sha256
            FROM native_video_editing_indexes
            WHERE is_current=1
            ORDER BY relative_path
            """
        ).fetchall()

        return {
            "database_sha256": actual_sha256,
            "integrity_check": integrity,
            "foreign_key_errors": foreign_key_errors,
            "current_index_count": len(clips),
            "current_segment_count": connection.execute(
                """
                SELECT COUNT(*)
                FROM native_video_editing_segments AS s
                JOIN native_video_editing_indexes AS i
                  ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
                WHERE i.is_current=1
                """
            ).fetchone()[0],
            "model_run_count": connection.execute(
                "SELECT COUNT(*) FROM native_video_runs"
            ).fetchone()[0],
            "status_counts": [dict(row) for row in status_rows],
            "clips": [dict(row) for row in clips],
        }


def export_index(database: Path) -> dict[str, Any]:
    with closing(open_readonly(database)) as connection:
        verify_schema(connection)
        rows = connection.execute(
            """
            SELECT index_json
            FROM native_video_editing_indexes
            WHERE is_current=1
            ORDER BY json_extract(index_json, '$.relative_path')
            """
        ).fetchall()
        return {
            "format": "native-video-v9-r2-current-editing-index-export-1",
            "database_sha256": sha256_file(database),
            "indexes": [json_value(row["index_json"]) for row in rows],
        }


def write_json(payload: Any, output: Path | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if output is None:
        sys.stdout.write(text)
        return
    output = output.expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    print(f"wrote {output}")
    print(f"sha256={sha256_file(output)}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    summary = subparsers.add_parser("summary")
    summary.add_argument("database", type=Path)
    summary.add_argument("--expected-sha256")
    summary.add_argument("--output", type=Path)

    export = subparsers.add_parser("export-index")
    export.add_argument("database", type=Path)
    export.add_argument("--output", required=True, type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.command == "summary":
            payload = build_summary(args.database, args.expected_sha256)
            write_json(payload, args.output)
        elif args.command == "export-index":
            payload = export_index(args.database)
            write_json(payload, args.output)
        else:
            raise RuntimeError(f"unsupported command: {args.command}")
    except (OSError, RuntimeError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
