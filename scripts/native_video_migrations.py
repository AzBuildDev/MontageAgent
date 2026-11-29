"""Safe additive migration of copied v6 semantic databases for native-video v7."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

try:
    from scripts.native_video_store import migrate_additive, table_names
except ModuleNotFoundError:
    from native_video_store import migrate_additive, table_names


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def migrate_copy(source: str | Path, destination: str | Path) -> dict[str, object]:
    source_path = Path(source).expanduser().resolve()
    destination_path = Path(destination).expanduser().resolve()
    if not source_path.is_file():
        raise ValueError(f"source database does not exist: {source_path}")
    if source_path == destination_path:
        raise ValueError("migration destination must be a copy, not the source database")
    source_sha = sha256_file(source_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(destination_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    shutil.copy2(source_path, destination_path)
    before_sha = sha256_file(destination_path)
    connection = sqlite3.connect(destination_path)
    try:
        schema_row = connection.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
        if schema_row is None or str(schema_row[0]) not in {"4", "5"}:
            raise ValueError(f"expected copied v6 schema 4/5, got {schema_row[0] if schema_row else 'missing'}")
        applied = migrate_additive(connection, applied_at="native-video-v7-phase2")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or foreign_keys:
            raise RuntimeError(f"migration validation failed: integrity={integrity!r}, foreign_keys={foreign_keys!r}")
        tables = table_names(connection)
        connection.commit()
    finally:
        connection.close()
    return {
        "source": str(source_path), "destination": str(destination_path), "source_sha256": source_sha,
        "copy_sha256_before": before_sha, "copy_sha256_after": sha256_file(destination_path),
        "applied": applied, "native_video_tables_present": sorted(name for name in tables if name.startswith("native_video_") or name == "source_roots"),
        "original_unchanged": sha256_file(source_path) == source_sha,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", required=True)
    args = parser.parse_args()
    print(json.dumps(migrate_copy(args.source, args.destination), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
