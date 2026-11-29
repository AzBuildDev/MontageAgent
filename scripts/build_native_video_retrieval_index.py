"""Build a frozen Retrieval v1 index on a closed copy of a v9-r2 database.

Phase one deliberately supports deterministic structural-test vectors only.
Those vectors exercise the complete schema, receipt, resume, and audit path,
but the SQLite build is finalized as ``failed`` and can never be accepted as a
production retrieval delivery.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Callable, Mapping, Sequence

try:
    from scripts.native_video_editing_contract import EDITING_POLICY_VERSION, editing_policy_sha256
    from scripts.native_video_migrations import backup_closed_database, sha256_file
    from scripts.native_video_retrieval_contract import (
        BASE_TABLES,
        EXPECTED_RETRIEVAL_COLUMNS,
        RETRIEVAL_CONTRACT_VERSION,
        RETRIEVAL_INDEX_NAME,
        SHA256_RE,
        VECTOR_DTYPE,
        VECTOR_POOLING,
        base_content_sha256,
        build_receipt_sha256,
        canonical_json,
        encode_float16_le,
        freeze_model_contract,
        json_sha256,
        migrate_retrieval_schema,
        parsed_outputs_sha256,
        strict_json_object,
        utc_now,
        validate_model_contract,
        validate_vector_blob,
        vector_sha256,
        verify_retrieval_schema,
    )
except ModuleNotFoundError:
    from native_video_editing_contract import EDITING_POLICY_VERSION, editing_policy_sha256
    from native_video_migrations import backup_closed_database, sha256_file
    from native_video_retrieval_contract import (
        BASE_TABLES,
        EXPECTED_RETRIEVAL_COLUMNS,
        RETRIEVAL_CONTRACT_VERSION,
        RETRIEVAL_INDEX_NAME,
        SHA256_RE,
        VECTOR_DTYPE,
        VECTOR_POOLING,
        base_content_sha256,
        build_receipt_sha256,
        canonical_json,
        encode_float16_le,
        freeze_model_contract,
        json_sha256,
        migrate_retrieval_schema,
        parsed_outputs_sha256,
        strict_json_object,
        utc_now,
        validate_model_contract,
        validate_vector_blob,
        vector_sha256,
        verify_retrieval_schema,
    )


VectorProvider = Callable[[Mapping[str, Any], Mapping[str, Any]], Sequence[float]]
RETRIEVAL_TABLES = frozenset(EXPECTED_RETRIEVAL_COLUMNS)
FROZEN_VALIDATION_GATES: dict[str, Any] = {
    "automatic_verified_count": 0,
    "foreign_key_errors": 0,
    "integrity_check": "ok",
    "source_video_mismatch_count": 0,
    "stale_embedding_count": 0,
    "technical_failure_embedding_count": 0,
    "vector_validation_errors": 0,
}
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-journal", "-shm")
RETRIEVAL_NAMESPACE_PREFIXES = (
    "native_video_retrieval",
    "native_video_segment_embedding",
)


def validation_value_is_exact(actual: Any, expected: Any) -> bool:
    """Compare JSON gate scalars without Python's bool/int equivalence."""

    return type(actual) is type(expected) and actual == expected


def fake_model_contract(embedding_dim: int = 8) -> dict[str, Any]:
    """Return a frozen fake contract suitable only for structural tests."""

    return freeze_model_contract(
        {
            "model_id": "test/fake-visual-text",
            "model_revision": "contract-tests-only",
            "processor_sha256": hashlib.sha256(
                b"native-video-retrieval-fake-processor-v1"
            ).hexdigest(),
            "embedding_dim": embedding_dim,
            "dtype": VECTOR_DTYPE,
            "pooling": VECTOR_POOLING,
            "l2_normalized": True,
            "language_profile": "zh-en",
            "similarity": "cosine",
        }
    )


def deterministic_fake_vector(
    segment: Mapping[str, Any],
    contract: Mapping[str, Any],
) -> list[float]:
    """Create a normalized identity vector for tests, never for production."""

    dimension = int(contract["embedding_dim"])
    identity = canonical_json(
        {
            "clip_id": segment["clip_id"],
            "attempt_id": segment["attempt_id"],
            "segment_index": segment["segment_index"],
            "source_sha256": segment["source_sha256"],
            "sample_plan_sha256": segment["sample_plan_sha256"],
            "sample_count": segment["sample_count"],
        }
    ).encode("utf-8")
    values: list[float] = []
    counter = 0
    while len(values) < dimension:
        digest = hashlib.sha256(identity + counter.to_bytes(4, "little")).digest()
        for byte in digest:
            values.append((float(byte) - 127.5) / 127.5)
            if len(values) == dimension:
                break
        counter += 1
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


def _remove_output_database(path: Path) -> None:
    path.unlink(missing_ok=True)
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        Path(str(path) + suffix).unlink(missing_ok=True)


def _require_closed_database(path: Path, *, label: str) -> None:
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size > 0:
            raise ValueError(f"{label} database has a non-empty {suffix} sidecar")


def _same_file(first: Path, second: Path) -> bool:
    if first == second:
        return True
    if first.exists() and second.exists():
        try:
            return os.path.samefile(first, second)
        except OSError:
            return False
    return False


def _database_family(path: Path) -> tuple[Path, ...]:
    return (path,) + tuple(
        Path(str(path) + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES
    )


def _database_families_overlap(first: Path, second: Path) -> bool:
    return any(
        _same_file(first_member, second_member)
        for first_member in _database_family(first)
        for second_member in _database_family(second)
    )


def _path_overlaps_database_family(path: Path, database: Path) -> bool:
    return any(_same_file(path, member) for member in _database_family(database))


def _write_text_exclusive(path: Path, text: str) -> None:
    """Atomically publish a complete text file without replacing a target."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"output JSON already exists: {path}")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        # Same-volume hard-link publication is atomic and create-new on both
        # Windows and POSIX, so a target that appears during the build wins.
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _open_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro&immutable=1",
        uri=True,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _is_retrieval_namespace_name(value: str) -> bool:
    return value.casefold().startswith(RETRIEVAL_NAMESPACE_PREFIXES)


def _schema_object_inventory(
    connection: sqlite3.Connection,
    *,
    include_retrieval: bool = True,
) -> tuple[tuple[str, str, str, str], ...]:
    """Return user-declared schema objects, excluding SQLite internals.

    Autoindexes have ``sql IS NULL`` and are derivable from the authoritative
    table definitions, so ``verify_retrieval_schema`` remains responsible for
    checking them.  This inventory is for proving that a fresh migration adds
    only the three declared tables and one declared index.
    """

    objects: list[tuple[str, str, str, str]] = []
    for row in connection.execute(
        """
        SELECT type,name,tbl_name,sql
        FROM sqlite_master
        WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'
        ORDER BY type,name,tbl_name
        """
    ):
        item = tuple(str(value) for value in row)
        if not include_retrieval and (
            _is_retrieval_namespace_name(item[1])
            or _is_retrieval_namespace_name(item[2])
        ):
            continue
        objects.append(item)
    return tuple(objects)


def _retrieval_namespace_conflicts(
    connection: sqlite3.Connection,
    *,
    allow_authoritative: bool,
) -> list[str]:
    conflicts: list[str] = []
    for row in connection.execute(
        """
        SELECT type,name,tbl_name
        FROM sqlite_master
        ORDER BY type,name,tbl_name
        """
    ):
        object_type, name, table_name = (str(value) for value in row)
        if not (
            _is_retrieval_namespace_name(name)
            or _is_retrieval_namespace_name(table_name)
        ):
            continue
        if allow_authoritative:
            if object_type == "table" and name in RETRIEVAL_TABLES:
                continue
            if object_type == "index" and (
                name == RETRIEVAL_INDEX_NAME
                or (
                    name.startswith("sqlite_autoindex_")
                    and table_name in RETRIEVAL_TABLES
                )
            ):
                continue
        conflicts.append(f"{object_type}:{name}")
    return conflicts


def _quoted_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _extension_content_sha256(connection: sqlite3.Connection) -> str:
    """Hash future-compatible tables outside the frozen/retrieval namespaces."""

    digest = hashlib.sha256()
    extra_tables = sorted(
        table
        for table in _table_names(connection)
        if not table.startswith("sqlite_")
        and table not in BASE_TABLES
        and not _is_retrieval_namespace_name(table)
    )
    for table in extra_tables:
        columns = [
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_xinfo({_quoted_identifier(table)})"
            )
        ]
        if not columns:
            raise RuntimeError(
                f"future-compatible table has no inspectable columns: {table}"
            )
        digest.update(
            canonical_json({"table": table, "columns": columns}).encode("utf-8")
            + b"\n"
        )
        selected = ",".join(_quoted_identifier(column) for column in columns)
        encoded_rows: list[bytes] = []
        for row in connection.execute(
            f"SELECT {selected} FROM {_quoted_identifier(table)}"
        ):
            encoded_values: list[Any] = []
            for value in row:
                if isinstance(value, bytes):
                    encoded_values.append({"$blob": value.hex()})
                elif isinstance(value, float) and not math.isfinite(value):
                    if math.isnan(value):
                        label = "nan"
                    elif value > 0:
                        label = "+inf"
                    else:
                        label = "-inf"
                    encoded_values.append({"$float": label})
                else:
                    encoded_values.append(value)
            encoded_rows.append(canonical_json(encoded_values).encode("utf-8"))
        for encoded in sorted(encoded_rows):
            digest.update(encoded + b"\n")
    return digest.hexdigest()


def _verify_fresh_migration_delta(
    before: tuple[tuple[str, str, str, str], ...],
    after: tuple[tuple[str, str, str, str], ...],
) -> None:
    before_map = {(item[0], item[1], item[2]): item[3] for item in before}
    after_map = {(item[0], item[1], item[2]): item[3] for item in after}
    expected_added = {
        *(('table', table, table) for table in RETRIEVAL_TABLES),
        (
            "index",
            RETRIEVAL_INDEX_NAME,
            "native_video_segment_embeddings",
        ),
    }
    added = set(after_map) - set(before_map)
    removed = set(before_map) - set(after_map)
    modified = {
        key
        for key in set(before_map) & set(after_map)
        if before_map[key] != after_map[key]
    }
    if added != expected_added or removed or modified:
        details = {
            "added": sorted(added),
            "expected_added": sorted(expected_added),
            "modified": sorted(modified),
            "removed": sorted(removed),
        }
        raise RuntimeError(
            "fresh retrieval migration schema delta mismatch: "
            + canonical_json(details)
        )


def _retrieval_schema_errors(connection: sqlite3.Connection) -> list[str]:
    errors: list[str] = []
    try:
        verify_retrieval_schema(connection)
    except (ValueError, sqlite3.Error) as exc:
        errors.append(str(exc))
    namespace_conflicts = _retrieval_namespace_conflicts(
        connection,
        allow_authoritative=True,
    )
    if namespace_conflicts:
        errors.append(
            "unexpected retrieval namespace objects: "
            + ", ".join(namespace_conflicts)
        )
    tables = _table_names(connection)
    missing = sorted(RETRIEVAL_TABLES - tables)
    if missing:
        errors.append("missing retrieval tables: " + ", ".join(missing))
        return errors
    for table, expected_columns in EXPECTED_RETRIEVAL_COLUMNS.items():
        actual_columns = tuple(
            str(row[1])
            for row in connection.execute(f'PRAGMA table_info("{table}")')
        )
        if actual_columns != tuple(expected_columns):
            errors.append(f"{table} columns do not match frozen v1 contract")
    index_columns = tuple(
        str(row[2])
        for row in connection.execute(
            f"PRAGMA index_info({_quoted_identifier(RETRIEVAL_INDEX_NAME)})"
        )
    )
    if index_columns != ("model_key", "clip_id", "attempt_id", "segment_index"):
        errors.append("retrieval v1 index is missing or malformed")
    return errors


def _validate_source_database(path: Path) -> None:
    _require_closed_database(path, label="source")
    with closing(_open_readonly(path)) as connection:
        tables = _table_names(connection)
        missing = sorted(set(BASE_TABLES) - tables)
        if missing:
            raise ValueError(
                "source must be an accepted v9-r2 editing database; missing: "
                + ", ".join(missing)
            )
        present = sorted(RETRIEVAL_TABLES & tables)
        if present:
            raise ValueError(
                "source database already contains retrieval tables: "
                + ", ".join(present)
            )
        namespace_conflicts = _retrieval_namespace_conflicts(
            connection,
            allow_authoritative=False,
        )
        if namespace_conflicts:
            raise ValueError(
                "source contains retrieval namespace objects: "
                + ", ".join(namespace_conflicts)
            )
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or foreign_keys:
            raise ValueError(
                "source database failed SQLite validation: "
                f"integrity={integrity}, foreign_keys={len(foreign_keys)}"
            )
    _require_closed_database(path, label="source")


def _database_snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    return {
        "base_content_sha256": base_content_sha256(connection),
        "model_run_count": int(
            connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        ),
        "parsed_outputs_sha256": parsed_outputs_sha256(connection),
    }


def _strict_expected_segment_count(connection: sqlite3.Connection) -> int:
    return int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_segments AS segment
            JOIN native_video_editing_indexes AS idx
              ON idx.clip_id=segment.clip_id
             AND idx.attempt_id=segment.attempt_id
            WHERE idx.is_current=1
              AND idx.editing_status!='technical_failure'
            """
        ).fetchone()[0]
    )


def _technical_failure_segment_keys(
    connection: sqlite3.Connection,
) -> set[tuple[str, str, int]]:
    return {
        (str(row[0]), str(row[1]), int(row[2]))
        for row in connection.execute(
            """
            SELECT segment.clip_id,segment.attempt_id,segment.segment_index
            FROM native_video_editing_segments AS segment
            JOIN native_video_editing_indexes AS idx
              ON idx.clip_id=segment.clip_id
             AND idx.attempt_id=segment.attempt_id
            WHERE idx.is_current=1
              AND idx.editing_status='technical_failure'
            """
        )
    }


def _recorded_sample_binding(
    connection: sqlite3.Connection,
    provenance_json: Any,
    *,
    identity: str,
) -> tuple[str, int, str]:
    try:
        provenance = json.loads(provenance_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{identity}: segment provenance_json is invalid") from exc
    if not isinstance(provenance, dict) or "chunk_id" not in provenance:
        raise RuntimeError(f"{identity}: segment provenance lacks chunk_id")
    chunk_id = provenance["chunk_id"]
    if chunk_id is None or (isinstance(chunk_id, str) and not chunk_id):
        raise RuntimeError(f"{identity}: segment provenance has invalid chunk_id")
    bindings = {
        (str(row[0]), int(row[1]))
        for row in connection.execute(
            """
            SELECT DISTINCT sample_plan_sha256,sample_count
            FROM native_video_runs
            WHERE chunk_id=?
              AND sample_plan_sha256 IS NOT NULL
              AND sample_count IS NOT NULL
            """,
            (chunk_id,),
        )
    }
    if len(bindings) != 1:
        raise RuntimeError(
            f"{identity}: chunk {chunk_id} has no unique recorded sample binding"
        )
    sample_plan_sha256, sample_count = next(iter(bindings))
    if SHA256_RE.fullmatch(sample_plan_sha256) is None:
        raise RuntimeError(f"{identity}: invalid sample plan SHA-256")
    if sample_count <= 0:
        raise RuntimeError(f"{identity}: invalid sample count")
    return sample_plan_sha256, sample_count, str(chunk_id)


def _current_segment_rows(
    connection: sqlite3.Connection,
    *,
    require_current_editing_policy: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return exactly the frozen eligible segment cohort and its bindings."""

    rows = connection.execute(
        """
        SELECT
            segment.clip_id,
            segment.attempt_id,
            segment.segment_index,
            segment.start_seconds,
            segment.end_seconds,
            segment.provenance_json,
            idx.source_sha256,
            idx.editing_status,
            idx.editing_policy_version,
            idx.editing_policy_sha256,
            report.attempt_id AS report_attempt_id
        FROM native_video_editing_segments AS segment
        JOIN native_video_editing_indexes AS idx
          ON idx.clip_id=segment.clip_id
         AND idx.attempt_id=segment.attempt_id
        JOIN native_video_reports AS report
          ON report.clip_id=idx.clip_id
         AND report.attempt_id=idx.attempt_id
         AND report.is_current=1
        WHERE idx.is_current=1
          AND idx.editing_status!='technical_failure'
        ORDER BY segment.clip_id,segment.attempt_id,segment.segment_index
        """
    ).fetchall()
    output: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for row in rows:
        key = (str(row["clip_id"]), str(row["attempt_id"]), int(row["segment_index"]))
        identity = f"{key[0]}:{key[1]}:{key[2]}"
        if key in seen:
            raise RuntimeError(f"{identity}: duplicate current segment identity")
        seen.add(key)
        source_sha256 = str(row["source_sha256"])
        if SHA256_RE.fullmatch(source_sha256) is None:
            raise RuntimeError(f"{identity}: invalid source SHA-256")
        if str(row["report_attempt_id"]) != key[1]:
            raise RuntimeError(
                f"{identity}: stale or non-current report cohort"
            )
        if require_current_editing_policy and (
            str(row["editing_policy_version"]) != EDITING_POLICY_VERSION
            or str(row["editing_policy_sha256"]) != editing_policy_sha256()
        ):
            raise RuntimeError(f"{identity}: mixed/stale editing policy cohort")
        sample_plan_sha256, sample_count, chunk_id = _recorded_sample_binding(
            connection,
            row["provenance_json"],
            identity=identity,
        )
        output.append(
            {
                "clip_id": key[0],
                "attempt_id": key[1],
                "segment_index": key[2],
                "start_seconds": float(row["start_seconds"]),
                "end_seconds": float(row["end_seconds"]),
                "source_sha256": source_sha256,
                "sample_plan_sha256": sample_plan_sha256,
                "sample_count": sample_count,
                "chunk_id": chunk_id,
            }
        )

    total_segment_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM native_video_editing_segments"
        ).fetchone()[0]
    )
    current_segment_count = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_segments AS segment
            JOIN native_video_editing_indexes AS idx
              ON idx.clip_id=segment.clip_id
             AND idx.attempt_id=segment.attempt_id
            WHERE idx.is_current=1
            """
        ).fetchone()[0]
    )
    technical_count = len(_technical_failure_segment_keys(connection))
    noncurrent_count = total_segment_count - current_segment_count
    return output, {
        "current_segment_count": current_segment_count,
        "eligible_segment_count": len(output),
        "stale_segment_excluded_count": noncurrent_count,
        "technical_failure_excluded_count": technical_count,
        "noncurrent_attempt_excluded_count": noncurrent_count,
    }


def _model_row_matches(row: sqlite3.Row, contract: Mapping[str, Any]) -> bool:
    expected = {
        "model_key": contract["model_key"],
        "model_id": contract["model_id"],
        "model_revision": contract["model_revision"],
        "processor_sha256": contract["processor_sha256"],
        "embedding_dim": int(contract["embedding_dim"]),
        "dtype": contract["dtype"],
        "pooling": contract["pooling"],
        "l2_normalized": 1,
        "language_profile": contract["language_profile"],
        "similarity": contract["similarity"],
        "contract_json": contract["contract_json"],
        "contract_sha256": contract["contract_sha256"],
    }
    return all(row[key] == value for key, value in expected.items())


def _upsert_model_contract(
    connection: sqlite3.Connection,
    contract: Mapping[str, Any],
) -> None:
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_models WHERE model_key=?",
        (contract["model_key"],),
    ).fetchone()
    if row is not None:
        if not _model_row_matches(row, contract):
            raise RuntimeError(
                "model_key already exists with a different retrieval contract"
            )
        return
    connection.execute(
        """
        INSERT INTO native_video_retrieval_models(
            model_key,model_id,model_revision,processor_sha256,
            embedding_dim,dtype,pooling,l2_normalized,language_profile,
            similarity,contract_json,contract_sha256,created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            contract["model_key"],
            contract["model_id"],
            contract["model_revision"],
            contract["processor_sha256"],
            int(contract["embedding_dim"]),
            contract["dtype"],
            contract["pooling"],
            1,
            contract["language_profile"],
            contract["similarity"],
            contract["contract_json"],
            contract["contract_sha256"],
            utc_now(),
        ),
    )


def _build_id(source_sha256: str, contract_sha256: str) -> str:
    return json_sha256(
        {
            "kind": "native-video-retrieval-build",
            "contract_version": RETRIEVAL_CONTRACT_VERSION,
            "source_database_sha256": source_sha256,
            "model_contract_sha256": contract_sha256,
        }
    )


def _parse_validation_json(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = strict_json_object(
            row["validation_json"],
            label="build validation_json",
        )
    except (TypeError, ValueError) as exc:
        raise RuntimeError("build validation_json is invalid") from exc
    return value


def _receipt_is_valid(row: sqlite3.Row) -> bool:
    receipt = row["receipt_sha256"]
    if not (
        isinstance(receipt, str)
        and SHA256_RE.fullmatch(receipt) is not None
        and row["finished_at"] is not None
    ):
        return False
    try:
        return build_receipt_sha256(row) == receipt
    except (TypeError, ValueError):
        return False


def _check_resume_identity(
    row: sqlite3.Row,
    *,
    build_id: str,
    source_sha256: str,
    source_snapshot: Mapping[str, Any],
    output_snapshot: Mapping[str, Any],
    contract: Mapping[str, Any],
    expected_segment_count: int,
) -> None:
    if row["build_id"] != build_id:
        raise RuntimeError("resume build identity does not match source database")
    if row["contract_version"] != RETRIEVAL_CONTRACT_VERSION:
        raise RuntimeError("resume retrieval contract version mismatch")
    if (
        row["source_database_sha256_before"] != source_sha256
        or row["source_database_sha256_after"] != source_sha256
    ):
        raise RuntimeError("resume source database SHA identity mismatch")
    if (
        row["model_key"] != contract["model_key"]
        or row["model_contract_sha256"] != contract["contract_sha256"]
    ):
        raise RuntimeError("resume model contract identity mismatch")
    if int(row["expected_segment_count"]) != expected_segment_count:
        raise RuntimeError("resume current segment cohort identity mismatch")
    if (
        output_snapshot["parsed_outputs_sha256"]
        != source_snapshot["parsed_outputs_sha256"]
        or row["parsed_outputs_sha256_before"]
        != source_snapshot["parsed_outputs_sha256"]
        or row["parsed_outputs_sha256_after"]
        != source_snapshot["parsed_outputs_sha256"]
    ):
        raise RuntimeError("resume parsed outputs do not match the source database")
    if (
        output_snapshot["model_run_count"] != source_snapshot["model_run_count"]
        or int(row["model_run_count_before"]) != source_snapshot["model_run_count"]
        or int(row["model_run_count_after"]) != source_snapshot["model_run_count"]
    ):
        raise RuntimeError("resume model run count does not match the source database")
    if (
        output_snapshot["base_content_sha256"]
        != source_snapshot["base_content_sha256"]
        or row["base_content_sha256_before"]
        != source_snapshot["base_content_sha256"]
        or row["base_content_sha256_after"]
        != source_snapshot["base_content_sha256"]
    ):
        raise RuntimeError("resume base content does not match the source database")
    if row["status"] != "building" and not _receipt_is_valid(row):
        raise RuntimeError("resume failed build has an invalid receipt")


def _check_resume_row_scope(
    connection: sqlite3.Connection,
    *,
    contract: Mapping[str, Any],
    build_id: str,
) -> None:
    model_rows = connection.execute(
        "SELECT model_key FROM native_video_retrieval_models"
    ).fetchall()
    if len(model_rows) != 1 or str(model_rows[0][0]) != contract["model_key"]:
        raise RuntimeError("resume output contains an extra or unknown model row")
    build_rows = connection.execute(
        "SELECT build_id FROM native_video_retrieval_builds"
    ).fetchall()
    if len(build_rows) != 1 or str(build_rows[0][0]) != build_id:
        raise RuntimeError("resume output contains an extra or unknown build row")
    other_model_embeddings = int(
        connection.execute(
            """
            SELECT COUNT(*) FROM native_video_segment_embeddings
            WHERE model_key!=?
            """,
            (contract["model_key"],),
        ).fetchone()[0]
    )
    if other_model_embeddings:
        raise RuntimeError("resume output contains embeddings for an unknown model")
    audit = audit_retrieval_index(
        connection,
        contract=contract,
        build_id=build_id,
    )
    if int(audit["build_identity_mismatch_count"]):
        raise RuntimeError("resume output contains an embedding from another build")
    if int(audit["stale_embedding_count"]):
        raise RuntimeError("resume output contains stale or non-current embeddings")
    if int(audit["technical_failure_embedding_count"]):
        raise RuntimeError("resume output contains technical_failure embeddings")


def _embedding_reusable(
    connection: sqlite3.Connection,
    segment: Mapping[str, Any],
    contract: Mapping[str, Any],
    *,
    build_id: str,
) -> bool:
    row = connection.execute(
        """
        SELECT * FROM native_video_segment_embeddings
        WHERE clip_id=? AND attempt_id=? AND segment_index=? AND model_key=?
        """,
        (
            segment["clip_id"],
            segment["attempt_id"],
            segment["segment_index"],
            contract["model_key"],
        ),
    ).fetchone()
    if row is None:
        return False
    if (
        row["build_id"] != build_id
        or row["source_sha256"] != segment["source_sha256"]
        or row["sample_plan_sha256"] != segment["sample_plan_sha256"]
        or int(row["sample_count"]) != int(segment["sample_count"])
    ):
        return False
    return not validate_vector_blob(
        bytes(row["vector_blob"]),
        embedding_dim=int(contract["embedding_dim"]),
        expected_sha256=str(row["vector_sha256"]),
    )


def audit_retrieval_index(
    connection: sqlite3.Connection,
    *,
    contract: Mapping[str, Any],
    build_id: str | None = None,
) -> dict[str, Any]:
    """Audit all embeddings for one model and return the frozen gate values."""

    connection.row_factory = sqlite3.Row
    frozen_contract = freeze_model_contract(contract)
    errors = list(validate_model_contract(frozen_contract))
    errors.extend(_retrieval_schema_errors(connection))

    try:
        segments, exclusions = _current_segment_rows(connection)
    except Exception as exc:
        segments = []
        exclusions = {
            "current_segment_count": 0,
            "eligible_segment_count": _strict_expected_segment_count(connection),
            "stale_segment_excluded_count": 0,
            "technical_failure_excluded_count": len(
                _technical_failure_segment_keys(connection)
            ),
            "noncurrent_attempt_excluded_count": 0,
        }
        errors.append(str(exc))
    segment_keys = {
        (item["clip_id"], item["attempt_id"], int(item["segment_index"])): item
        for item in segments
    }
    technical_keys = _technical_failure_segment_keys(connection)

    model_row = connection.execute(
        "SELECT * FROM native_video_retrieval_models WHERE model_key=?",
        (frozen_contract["model_key"],),
    ).fetchone()
    if model_row is None:
        errors.append("retrieval model row is missing")
    elif not _model_row_matches(model_row, frozen_contract):
        errors.append("retrieval model row does not mirror the frozen contract")

    if build_id is None:
        build_ids = {
            str(row[0])
            for row in connection.execute(
                """
                SELECT DISTINCT build_id FROM native_video_segment_embeddings
                WHERE model_key=?
                """,
                (frozen_contract["model_key"],),
            )
        }
        if len(build_ids) == 1:
            build_id = next(iter(build_ids))
        else:
            build_rows = connection.execute(
                """
                SELECT build_id FROM native_video_retrieval_builds
                WHERE model_key=?
                """,
                (frozen_contract["model_key"],),
            ).fetchall()
            if len(build_rows) == 1:
                build_id = str(build_rows[0][0])
            elif build_ids:
                errors.append("embedding build identity is ambiguous")

    embedding_rows = connection.execute(
        """
        SELECT * FROM native_video_segment_embeddings
        WHERE model_key=?
        ORDER BY clip_id,attempt_id,segment_index
        """,
        (frozen_contract["model_key"],),
    ).fetchall()
    seen: set[tuple[str, str, int]] = set()
    failed_keys: set[tuple[str, str, int]] = set()
    source_mismatch_count = 0
    sample_binding_mismatch_count = 0
    build_identity_mismatch_count = 0
    stale_embedding_count = 0
    technical_embedding_count = 0
    vector_validation_errors = 0
    for row in embedding_rows:
        key = (str(row["clip_id"]), str(row["attempt_id"]), int(row["segment_index"]))
        identity = f"{key[0]}:{key[1]}:{key[2]}"
        vector_errors = validate_vector_blob(
            bytes(row["vector_blob"]),
            embedding_dim=int(frozen_contract["embedding_dim"]),
            expected_sha256=str(row["vector_sha256"]),
        )
        if vector_errors:
            vector_validation_errors += 1
            failed_keys.add(key)
            errors.extend(f"{identity}: {error}" for error in vector_errors)
        segment = segment_keys.get(key)
        if segment is None:
            if key in technical_keys:
                technical_embedding_count += 1
                errors.append(f"{identity}: technical_failure embedding is forbidden")
            else:
                stale_embedding_count += 1
                errors.append(f"{identity}: stale or non-current embedding is forbidden")
            continue
        seen.add(key)
        if build_id is None or row["build_id"] != build_id:
            build_identity_mismatch_count += 1
            failed_keys.add(key)
            errors.append(f"{identity}: build_id mismatch")
        if row["source_sha256"] != segment["source_sha256"]:
            source_mismatch_count += 1
            failed_keys.add(key)
            errors.append(f"{identity}: source_sha256 mismatch")
        if (
            row["sample_plan_sha256"] != segment["sample_plan_sha256"]
            or int(row["sample_count"]) != int(segment["sample_count"])
        ):
            sample_binding_mismatch_count += 1
            failed_keys.add(key)
            errors.append(f"{identity}: recorded sample binding mismatch")

    missing = sorted(set(segment_keys) - seen)
    failed_keys.update(missing)
    errors.extend(
        f"{key[0]}:{key[1]}:{key[2]}: missing embedding" for key in missing
    )

    integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    foreign_key_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
    if integrity != "ok":
        errors.append(f"integrity_check={integrity}")
    errors.extend(f"foreign_key_check={tuple(row)}" for row in foreign_key_rows)
    automatic_verified_count = int(
        connection.execute(
            """
            SELECT COUNT(*) FROM native_video_editing_indexes
            WHERE is_current=1 AND semantic_status='verified'
            """
        ).fetchone()[0]
    ) + int(
        connection.execute(
            """
            SELECT COUNT(*) FROM native_video_reports
            WHERE is_current=1 AND final_status='verified'
            """
        ).fetchone()[0]
    )
    if automatic_verified_count:
        errors.append("automatic verified status is forbidden")

    gates = {
        "automatic_verified_count": automatic_verified_count,
        "foreign_key_errors": len(foreign_key_rows),
        "integrity_check": integrity,
        "source_video_mismatch_count": source_mismatch_count,
        "stale_embedding_count": stale_embedding_count,
        "technical_failure_embedding_count": technical_embedding_count,
        "vector_validation_errors": vector_validation_errors,
    }
    gates_passed = all(
        gates[key] == expected for key, expected in FROZEN_VALIDATION_GATES.items()
    )
    return {
        "valid": not errors and gates_passed,
        "errors": errors,
        "expected_segment_count": len(segment_keys),
        "embedded_segment_count": len(seen),
        "actual_embedding_count": len(embedding_rows),
        "failed_segment_count": len(failed_keys),
        "sample_binding_mismatch_count": sample_binding_mismatch_count,
        "build_identity_mismatch_count": build_identity_mismatch_count,
        "foreign_key_error_count": len(foreign_key_rows),
        **gates,
        **exclusions,
    }


def _insert_build_row(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source_sha256: str,
    base_sha256: str,
    contract: Mapping[str, Any],
    expected_segment_count: int,
    run_count: int,
    parsed_sha256: str,
) -> None:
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
        (
            build_id,
            RETRIEVAL_CONTRACT_VERSION,
            source_sha256,
            source_sha256,
            base_sha256,
            base_sha256,
            contract["model_key"],
            contract["contract_sha256"],
            expected_segment_count,
            0,
            0,
            run_count,
            run_count,
            parsed_sha256,
            parsed_sha256,
            canonical_json(
                {
                    "accepted": False,
                    "non_production": True,
                    "phase": "embedding",
                    "structural_pass": False,
                }
            ),
            "building",
            None,
            utc_now(),
            None,
        ),
    )


def _set_build_building(connection: sqlite3.Connection, build_id: str) -> None:
    connection.execute(
        """
        UPDATE native_video_retrieval_builds
        SET status='building',receipt_sha256=NULL,finished_at=NULL,
            validation_json=?
        WHERE build_id=?
        """,
        (
            canonical_json(
                {
                    "accepted": False,
                    "non_production": True,
                    "phase": "resume_embedding",
                    "structural_pass": False,
                }
            ),
            build_id,
        ),
    )


def _finalize_build_row(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source_sha256_after: str,
    base_sha256_after: str,
    embedded_segment_count: int,
    failed_segment_count: int,
    run_count_after: int,
    parsed_sha256_after: str,
    validation: Mapping[str, Any],
) -> sqlite3.Row:
    """Atomically finalize a non-accepted row with its canonical receipt."""

    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("retrieval build row is missing during finalization")
    finished_at = utc_now()
    validation_json = canonical_json(dict(validation))
    candidate = dict(row)
    candidate.update(
        {
            "source_database_sha256_after": source_sha256_after,
            "base_content_sha256_after": base_sha256_after,
            "embedded_segment_count": embedded_segment_count,
            "failed_segment_count": failed_segment_count,
            "model_run_count_after": run_count_after,
            "parsed_outputs_sha256_after": parsed_sha256_after,
            "validation_json": validation_json,
            "status": "failed",
            "receipt_sha256": None,
            "finished_at": finished_at,
        }
    )
    receipt = build_receipt_sha256(candidate)
    connection.execute(
        """
        UPDATE native_video_retrieval_builds
        SET source_database_sha256_after=?,base_content_sha256_after=?,
            embedded_segment_count=?,failed_segment_count=?,
            model_run_count_after=?,parsed_outputs_sha256_after=?,
            validation_json=?,status='failed',receipt_sha256=?,finished_at=?
        WHERE build_id=?
        """,
        (
            source_sha256_after,
            base_sha256_after,
            embedded_segment_count,
            failed_segment_count,
            run_count_after,
            parsed_sha256_after,
            validation_json,
            receipt,
            finished_at,
            build_id,
        ),
    )
    finalized = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if finalized is None or not _receipt_is_valid(finalized):
        raise RuntimeError("failed to write a valid retrieval build receipt")
    return finalized


def _failure_gate_defaults(connection: sqlite3.Connection) -> dict[str, Any]:
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    except sqlite3.Error:
        integrity = "error"
    try:
        foreign_keys = len(connection.execute("PRAGMA foreign_key_check").fetchall())
    except sqlite3.Error:
        foreign_keys = 1
    return {
        **FROZEN_VALIDATION_GATES,
        "integrity_check": integrity,
        "foreign_key_errors": foreign_keys,
    }


def _record_failed_build(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source: Path,
    source_sha256_before: str,
    contract: Mapping[str, Any],
    error: BaseException,
) -> None:
    connection.rollback()
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        return
    try:
        audit = audit_retrieval_index(
            connection,
            contract=contract,
            build_id=build_id,
        )
    except Exception as audit_error:
        audit = {
            **_failure_gate_defaults(connection),
            "valid": False,
            "errors": [f"failure audit error: {audit_error}"],
            "embedded_segment_count": int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM native_video_segment_embeddings
                    WHERE model_key=? AND build_id=?
                    """,
                    (contract["model_key"], build_id),
                ).fetchone()[0]
            ),
            "failed_segment_count": max(int(row["expected_segment_count"]), 1),
        }
    try:
        snapshot = _database_snapshot(connection)
    except Exception:
        snapshot = {
            "base_content_sha256": str(row["base_content_sha256_after"]),
            "model_run_count": int(row["model_run_count_after"]),
            "parsed_outputs_sha256": str(row["parsed_outputs_sha256_after"]),
        }
    try:
        source_after = sha256_file(source)
    except OSError:
        source_after = source_sha256_before
    validation = {
        **audit,
        "accepted": False,
        "non_production": True,
        "production_vectors": False,
        "structural_pass": False,
        "error_type": type(error).__name__,
        "error": str(error),
    }
    embedded = int(audit.get("embedded_segment_count", 0))
    failed = max(int(audit.get("failed_segment_count", 0)), 1)
    with connection:
        _finalize_build_row(
            connection,
            build_id=build_id,
            source_sha256_after=source_after,
            base_sha256_after=str(snapshot["base_content_sha256"]),
            embedded_segment_count=embedded,
            failed_segment_count=failed,
            run_count_after=int(snapshot["model_run_count"]),
            parsed_sha256_after=str(snapshot["parsed_outputs_sha256"]),
            validation=validation,
        )


def _is_completed_structural_build(row: sqlite3.Row) -> bool:
    if row["status"] != "failed" or not _receipt_is_valid(row):
        return False
    validation = _parse_validation_json(row)
    return (
        validation.get("structural_pass") is True
        and validation.get("non_production") is True
        and validation.get("accepted") is False
        and int(row["expected_segment_count"]) == int(row["embedded_segment_count"])
        and int(row["failed_segment_count"]) == 0
        and all(
            validation_value_is_exact(validation.get(key), expected)
            for key, expected in FROZEN_VALIDATION_GATES.items()
        )
    )


def _summary(
    *,
    source: Path,
    destination: Path,
    source_sha256: str,
    build_id: str,
    contract: Mapping[str, Any],
    source_snapshot: Mapping[str, Any],
    validation: Mapping[str, Any],
    exclusions: Mapping[str, Any],
    built_count: int,
    reused_count: int,
    resume_noop: bool,
) -> dict[str, Any]:
    return {
        "artifact": "NATIVE_VIDEO_RETRIEVAL_V1_BUILD",
        "build_id": build_id,
        "status": "contract_test_passed",
        "sqlite_build_status": "failed",
        "production_accepted": False,
        "source_database": str(source),
        "output_database": str(destination),
        "source_database_sha256_before": source_sha256,
        "source_database_sha256_after": source_sha256,
        "source_database_unchanged": True,
        "output_database_sha256": sha256_file(destination),
        "base_content_sha256_before": source_snapshot["base_content_sha256"],
        "base_content_sha256_after": source_snapshot["base_content_sha256"],
        "model_contract": dict(contract),
        "expected_segment_count": int(validation["expected_segment_count"]),
        "embedded_segment_count": int(validation["embedded_segment_count"]),
        "failed_segment_count": 0,
        "reused_segment_count": reused_count,
        "built_segment_count": built_count,
        "model_run_count_before": int(source_snapshot["model_run_count"]),
        "model_run_count_after": int(source_snapshot["model_run_count"]),
        "parsed_outputs_sha256_before": source_snapshot["parsed_outputs_sha256"],
        "parsed_outputs_sha256_after": source_snapshot["parsed_outputs_sha256"],
        "validation": {**dict(validation), **dict(exclusions)},
        "resume_noop": resume_noop,
    }


def build_retrieval_index_copy(
    source_database: str | Path,
    output_database: str | Path,
    *,
    model_contract: Mapping[str, Any],
    vector_provider: VectorProvider,
    resume: bool = False,
    production_vectors: bool = False,
) -> dict[str, Any]:
    """Build fake structural vectors on a safe copy and return an external summary."""

    if production_vectors:
        raise ValueError(
            "phase 1 cannot create an accepted production retrieval build; "
            "a separately approved real pixel-embedding backend is required"
        )
    source = Path(source_database).expanduser().resolve()
    destination = Path(output_database).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"source database does not exist: {source}")
    if _database_families_overlap(source, destination):
        raise ValueError(
            "output database and SQLite sidecars must differ from the source "
            "database and SQLite sidecars"
        )
    if destination.exists() and not resume:
        raise FileExistsError(f"output database already exists: {destination}")

    contract = freeze_model_contract(model_contract)
    _validate_source_database(source)
    source_sha_before = sha256_file(source)
    with closing(_open_readonly(source)) as source_connection:
        source_snapshot = _database_snapshot(source_connection)
        source_non_retrieval_schema = _schema_object_inventory(
            source_connection,
            include_retrieval=False,
        )
        source_extension_sha256 = _extension_content_sha256(source_connection)
    if sha256_file(source) != source_sha_before:
        raise RuntimeError("source database changed while it was inspected")

    copied = False
    if not destination.exists():
        backup_closed_database(source, destination)
        copied = True
    else:
        _require_closed_database(destination, label="output")
    if _database_families_overlap(source, destination):
        if copied:
            _remove_output_database(destination)
        raise ValueError(
            "output database and SQLite sidecars must differ from the source "
            "database and SQLite sidecars"
        )
    if sha256_file(source) != source_sha_before:
        if copied:
            _remove_output_database(destination)
        raise RuntimeError("source database changed while preparing its closed copy")

    build_id = _build_id(source_sha_before, str(contract["contract_sha256"]))
    output_preflight_sha = sha256_file(destination)
    existing_build: sqlite3.Row | None = None
    with closing(_open_readonly(destination)) as probe:
        output_snapshot = _database_snapshot(probe)
        if (
            _schema_object_inventory(probe, include_retrieval=False)
            != source_non_retrieval_schema
        ):
            raise RuntimeError(
                "output non-retrieval schema does not match the source database"
            )
        if _extension_content_sha256(probe) != source_extension_sha256:
            raise RuntimeError(
                "output future-compatible table content does not match the source database"
            )
        tables = _table_names(probe)
        retrieval_present = RETRIEVAL_TABLES & tables
        if retrieval_present and retrieval_present != RETRIEVAL_TABLES:
            raise RuntimeError("output contains a partial retrieval v1 schema")
        if retrieval_present:
            schema_errors = _retrieval_schema_errors(probe)
            if schema_errors:
                raise RuntimeError("; ".join(schema_errors))
            model_row = probe.execute(
                "SELECT * FROM native_video_retrieval_models WHERE model_key=?",
                (contract["model_key"],),
            ).fetchone()
            if model_row is None or not _model_row_matches(model_row, contract):
                raise RuntimeError("resume model contract identity mismatch")
            existing_build = probe.execute(
                "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
                (build_id,),
            ).fetchone()
            if existing_build is None:
                any_build = probe.execute(
                    "SELECT * FROM native_video_retrieval_builds ORDER BY created_at LIMIT 1"
                ).fetchone()
                if any_build is not None and (
                    any_build["source_database_sha256_before"] != source_sha_before
                    or any_build["source_database_sha256_after"] != source_sha_before
                ):
                    raise RuntimeError("resume source database SHA identity mismatch")
                raise RuntimeError("resume build identity does not match source or model")
            expected_count = _strict_expected_segment_count(probe)
            _check_resume_identity(
                existing_build,
                build_id=build_id,
                source_sha256=source_sha_before,
                source_snapshot=source_snapshot,
                output_snapshot=output_snapshot,
                contract=contract,
                expected_segment_count=expected_count,
            )
            _check_resume_row_scope(
                probe,
                contract=contract,
                build_id=build_id,
            )
            if existing_build["status"] == "accepted":
                raise RuntimeError(
                    "phase-one builder cannot resume an accepted production build"
                )
            if _is_completed_structural_build(existing_build):
                validation = audit_retrieval_index(
                    probe,
                    contract=contract,
                    build_id=build_id,
                )
                if not validation["valid"]:
                    raise RuntimeError(
                        "completed retrieval build failed resume validation: "
                        + "; ".join(validation["errors"][:10])
                    )
                segments, exclusions = _current_segment_rows(probe)
                del segments
                stored_validation = _parse_validation_json(existing_build)
                resume_validation = {**validation, **stored_validation}
                if sha256_file(source) != source_sha_before:
                    raise RuntimeError("source database changed during read-only resume")
                if sha256_file(destination) != output_preflight_sha:
                    raise RuntimeError("read-only resume changed the output database")
                probe.close()
                _require_closed_database(destination, label="output")
                return _summary(
                    source=source,
                    destination=destination,
                    source_sha256=source_sha_before,
                    build_id=build_id,
                    contract=contract,
                    source_snapshot=source_snapshot,
                    validation=resume_validation,
                    exclusions=exclusions,
                    built_count=0,
                    reused_count=int(validation["expected_segment_count"]),
                    resume_noop=True,
                )
        else:
            if output_snapshot != source_snapshot:
                raise RuntimeError("closed output copy does not match source base content")

    connection = sqlite3.connect(destination, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    build_row_committed = False
    try:
        tables = _table_names(connection)
        fresh_migration = not (RETRIEVAL_TABLES & tables)
        schema_before_migration = _schema_object_inventory(connection)
        if fresh_migration:
            # The contract migration uses executescript and therefore must run
            # before an explicit build transaction.
            migrate_retrieval_schema(connection)
        else:
            migrate_retrieval_schema(connection)
        if fresh_migration:
            _verify_fresh_migration_delta(
                schema_before_migration,
                _schema_object_inventory(connection),
            )
        if _retrieval_schema_errors(connection):
            raise RuntimeError("retrieval schema does not match frozen v1")
        if (
            _schema_object_inventory(connection, include_retrieval=False)
            != source_non_retrieval_schema
        ):
            raise RuntimeError(
                "retrieval migration changed the non-retrieval schema"
            )
        if _extension_content_sha256(connection) != source_extension_sha256:
            raise RuntimeError(
                "retrieval migration changed future-compatible table content"
            )
        migrated_snapshot = _database_snapshot(connection)
        if migrated_snapshot != source_snapshot:
            raise RuntimeError("retrieval migration changed frozen base content")

        connection.execute("BEGIN IMMEDIATE")
        _upsert_model_contract(connection, contract)
        expected_count = _strict_expected_segment_count(connection)
        row = connection.execute(
            "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
            (build_id,),
        ).fetchone()
        if row is None:
            _insert_build_row(
                connection,
                build_id=build_id,
                source_sha256=source_sha_before,
                base_sha256=str(source_snapshot["base_content_sha256"]),
                contract=contract,
                expected_segment_count=expected_count,
                run_count=int(source_snapshot["model_run_count"]),
                parsed_sha256=str(source_snapshot["parsed_outputs_sha256"]),
            )
        else:
            _set_build_building(connection, build_id)
        connection.commit()
        build_row_committed = True

        segments, exclusions = _current_segment_rows(
            connection,
            require_current_editing_policy=True,
        )
        if len(segments) != expected_count:
            raise RuntimeError("eligible segment cohort changed during retrieval build")
        built_count = 0
        reused_count = 0
        for segment in segments:
            if resume and _embedding_reusable(
                connection,
                segment,
                contract,
                build_id=build_id,
            ):
                reused_count += 1
                continue
            values = vector_provider(segment, contract)
            if len(values) != int(contract["embedding_dim"]):
                raise ValueError(
                    f"{segment['clip_id']}:{segment['attempt_id']}:"
                    f"{segment['segment_index']}: vector dimension mismatch"
                )
            blob = encode_float16_le(values)
            digest = vector_sha256(blob)
            vector_errors = validate_vector_blob(
                blob,
                embedding_dim=int(contract["embedding_dim"]),
                expected_sha256=digest,
            )
            if vector_errors:
                raise ValueError(
                    f"{segment['clip_id']}:{segment['attempt_id']}:"
                    f"{segment['segment_index']}: " + "; ".join(vector_errors)
                )
            with connection:
                connection.execute(
                    """
                    INSERT INTO native_video_segment_embeddings(
                        clip_id,attempt_id,segment_index,model_key,build_id,
                        source_sha256,sample_plan_sha256,sample_count,
                        vector_blob,vector_sha256,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(clip_id,attempt_id,segment_index,model_key)
                    DO UPDATE SET
                        build_id=excluded.build_id,
                        source_sha256=excluded.source_sha256,
                        sample_plan_sha256=excluded.sample_plan_sha256,
                        sample_count=excluded.sample_count,
                        vector_blob=excluded.vector_blob,
                        vector_sha256=excluded.vector_sha256,
                        created_at=excluded.created_at
                    """,
                    (
                        segment["clip_id"],
                        segment["attempt_id"],
                        segment["segment_index"],
                        contract["model_key"],
                        build_id,
                        segment["source_sha256"],
                        segment["sample_plan_sha256"],
                        segment["sample_count"],
                        sqlite3.Binary(blob),
                        digest,
                        utc_now(),
                    ),
                )
            built_count += 1

        validation = audit_retrieval_index(
            connection,
            contract=contract,
            build_id=build_id,
        )
        after_snapshot = _database_snapshot(connection)
        source_sha_after = sha256_file(source)
        if source_sha_after != source_sha_before:
            raise RuntimeError("source database changed during retrieval build")
        if after_snapshot["parsed_outputs_sha256"] != source_snapshot["parsed_outputs_sha256"]:
            raise RuntimeError("retrieval build changed parsed outputs")
        if after_snapshot["model_run_count"] != source_snapshot["model_run_count"]:
            raise RuntimeError("retrieval build changed Qwen/Gemma model run count")
        if after_snapshot["base_content_sha256"] != source_snapshot["base_content_sha256"]:
            raise RuntimeError("retrieval build changed frozen base content")
        if (
            _schema_object_inventory(connection, include_retrieval=False)
            != source_non_retrieval_schema
        ):
            raise RuntimeError("retrieval build changed the non-retrieval schema")
        if _extension_content_sha256(connection) != source_extension_sha256:
            raise RuntimeError(
                "retrieval build changed future-compatible table content"
            )
        if not validation["valid"]:
            raise RuntimeError(
                "retrieval validation failed: "
                + "; ".join(validation["errors"][:10])
            )

        validation_receipt = {
            **validation,
            **exclusions,
            "accepted": False,
            "fake_vectors": True,
            "non_production": True,
            "production_vectors": False,
            "structural_pass": True,
        }
        with connection:
            _finalize_build_row(
                connection,
                build_id=build_id,
                source_sha256_after=source_sha_after,
                base_sha256_after=str(after_snapshot["base_content_sha256"]),
                embedded_segment_count=int(validation["embedded_segment_count"]),
                failed_segment_count=0,
                run_count_after=int(after_snapshot["model_run_count"]),
                parsed_sha256_after=str(after_snapshot["parsed_outputs_sha256"]),
                validation=validation_receipt,
            )
    except Exception as exc:
        receipt_error: Exception | None = None
        if build_row_committed:
            try:
                _record_failed_build(
                    connection,
                    build_id=build_id,
                    source=source,
                    source_sha256_before=source_sha_before,
                    contract=contract,
                    error=exc,
                )
            except Exception as failure_receipt_error:
                receipt_error = failure_receipt_error
        connection.close()
        _require_closed_database(destination, label="output")
        if receipt_error is not None:
            raise RuntimeError(
                "retrieval build failed and its failed receipt could not be written"
            ) from receipt_error
        raise
    finally:
        connection.close()

    _require_closed_database(destination, label="output")
    final_source_sha = sha256_file(source)
    _require_closed_database(source, label="source")
    if final_source_sha != source_sha_before:
        final_error = RuntimeError(
            "source database changed after final retrieval build receipt"
        )
        failure_connection = sqlite3.connect(destination, timeout=30)
        failure_connection.row_factory = sqlite3.Row
        failure_connection.execute("PRAGMA foreign_keys=ON")
        try:
            _record_failed_build(
                failure_connection,
                build_id=build_id,
                source=source,
                source_sha256_before=source_sha_before,
                contract=contract,
                error=final_error,
            )
        finally:
            failure_connection.close()
        raise final_error

    with closing(_open_readonly(destination)) as final_output:
        if (
            _schema_object_inventory(final_output, include_retrieval=False)
            != source_non_retrieval_schema
            or _extension_content_sha256(final_output)
            != source_extension_sha256
        ):
            raise RuntimeError(
                "final output did not preserve source-compatible extensions"
            )

    return _summary(
        source=source,
        destination=destination,
        source_sha256=source_sha_before,
        build_id=build_id,
        contract=contract,
        source_snapshot=source_snapshot,
        validation=validation_receipt,
        exclusions=exclusions,
        built_count=built_count,
        reused_count=reused_count,
        resume_noop=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Closed accepted v9-r2 database")
    parser.add_argument("--output-database", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--fake-vectors-for-testing",
        action="store_true",
        help=(
            "Build contract-test vectors only; the SQLite build remains failed "
            "and is never production accepted"
        ),
    )
    parser.add_argument("--fake-embedding-dim", type=int, default=8)
    parser.add_argument("--output-json")
    args = parser.parse_args()

    source = Path(args.database).expanduser().resolve()
    output_database = Path(args.output_database).expanduser().resolve()
    if _database_families_overlap(source, output_database):
        parser.error(
            "--output-database and its SQLite sidecars must differ from the "
            "source database and its SQLite sidecars"
        )
    if args.output_json:
        output_json = Path(args.output_json).expanduser().resolve()
        if _path_overlaps_database_family(output_json, source):
            parser.error(
                "--output-json must differ from the source database and its "
                "SQLite sidecars"
            )
        if _path_overlaps_database_family(output_json, output_database):
            parser.error(
                "--output-json must differ from the output database and its "
                "SQLite sidecars"
            )
        if output_json.exists():
            parser.error(f"--output-json already exists: {output_json}")
    if not args.fake_vectors_for_testing:
        parser.error(
            "phase 1 implements contract tests only; select and approve a real "
            "pixel embedding backend before production embedding"
        )
    summary = build_retrieval_index_copy(
        source,
        output_database,
        model_contract=fake_model_contract(args.fake_embedding_dim),
        vector_provider=deterministic_fake_vector,
        resume=args.resume,
        production_vectors=False,
    )
    rendered = json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True)
    print(rendered)
    if args.output_json:
        _write_text_exclusive(output_json, rendered + "\n")
    return 0 if summary["status"] == "contract_test_passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
