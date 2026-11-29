"""Safe additive migration of copied v6 semantic databases for native-video v8."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import uuid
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


def _require_closed_database(path: Path) -> None:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size > 0:
            raise ValueError(
                f"source database has a non-empty {suffix} sidecar; "
                "create a closed snapshot before copying"
            )


def _file_fingerprint(path: Path) -> tuple[int, int, int, int]:
    status = path.stat()
    return (
        int(status.st_dev),
        int(status.st_ino),
        int(status.st_size),
        int(status.st_mtime_ns),
    )


def _remove_database_copy(path: Path) -> None:
    path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def backup_closed_database(source: Path, destination: Path) -> None:
    """Create a new SQLite copy without writing or checkpointing the source."""
    source = source.expanduser().resolve()
    destination = destination.expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"source database does not exist: {source}")
    if source == destination:
        raise ValueError("destination must differ from the source database")
    _require_closed_database(source)
    source_fingerprint_before = _file_fingerprint(source)
    source_sha256_before = sha256_file(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(destination) + suffix)
        if sidecar.exists():
            raise FileExistsError(
                f"destination sidecar already exists: {sidecar}"
            )
    descriptor = os.open(
        destination,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    os.close(descriptor)
    temporary = destination.with_name(
        f".{destination.name}.{uuid.uuid4().hex}.backup.tmp"
    )
    try:
        source_connection = sqlite3.connect(
            source.as_uri() + "?mode=ro&immutable=1",
            uri=True,
            timeout=30,
        )
        destination_connection = sqlite3.connect(temporary)
        try:
            source_connection.execute("PRAGMA query_only=ON")
            source_connection.backup(destination_connection)
            destination_connection.commit()
        finally:
            destination_connection.close()
            source_connection.close()
        os.replace(temporary, destination)
        _require_closed_database(source)
        source_fingerprint_after = _file_fingerprint(source)
        source_sha256_after = sha256_file(source)
        _require_closed_database(source)
        if (
            source_fingerprint_after != source_fingerprint_before
            or source_sha256_after != source_sha256_before
        ):
            raise RuntimeError("source database changed while it was copied")
    except Exception:
        temporary.unlink(missing_ok=True)
        _remove_database_copy(destination)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(temporary) + suffix).unlink(missing_ok=True)
        raise


def migrate_copy(source: str | Path, destination: str | Path) -> dict[str, object]:
    source_path = Path(source).expanduser().resolve()
    destination_path = Path(destination).expanduser().resolve()
    if not source_path.is_file():
        raise ValueError(f"source database does not exist: {source_path}")
    if source_path == destination_path:
        raise ValueError("migration destination must be a copy, not the source database")
    source_sha = sha256_file(source_path)
    backup_closed_database(source_path, destination_path)
    before_sha = sha256_file(destination_path)
    try:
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
    except Exception:
        _remove_database_copy(destination_path)
        raise
    if sha256_file(source_path) != source_sha:
        _remove_database_copy(destination_path)
        raise RuntimeError("source database changed during migration")
    return {
        "source": str(source_path), "destination": str(destination_path), "source_sha256": source_sha,
        "copy_sha256_before": before_sha, "copy_sha256_after": sha256_file(destination_path),
        "applied": applied, "native_video_tables_present": sorted(name for name in tables if name.startswith("native_video_") or name == "source_roots"),
        "original_unchanged": True,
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
