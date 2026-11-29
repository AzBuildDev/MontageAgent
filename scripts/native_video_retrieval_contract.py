"""Frozen contract helpers for Native Video retrieval v1.

The cross-platform authority for this module is
``docs/native-video-v9-r2/RETRIEVAL_V1_SCHEMA.sql`` together with the frozen
contract beside it.  In particular, the additive DDL is never re-derived in
Python and the v9-r2 ``schema_migrations`` table is not changed.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence


RETRIEVAL_SCHEMA_VERSION = "native-video-retrieval-v1-contract"
RETRIEVAL_CONTRACT_VERSION = "native-video-retrieval-contract-1"
VECTOR_DTYPE = "float16-le"
VECTOR_POOLING = "frame_l2_mean_then_l2"
VECTOR_LANGUAGE_PROFILE = "zh-en"
VECTOR_SIMILARITY = "cosine"
VECTOR_NORM_MIN = 0.98
VECTOR_NORM_MAX = 1.02
# Kept for callers from the phase-1 implementation.  Validation below uses
# the frozen inclusive bounds rather than floating-point subtraction.
VECTOR_NORM_TOLERANCE = 0.02
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

RETRIEVAL_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "native-video-v9-r2"
    / "RETRIEVAL_V1_SCHEMA.sql"
)
RETRIEVAL_SCHEMA_SHA256 = (
    "caf7b82da7a31430e674dfafa1aaec93ccd6f7e4c9ef87a5239daca9b2b7fb20"
)
_retrieval_schema_bytes = RETRIEVAL_SCHEMA_PATH.read_bytes()
_retrieval_schema_actual_sha256 = hashlib.sha256(
    _retrieval_schema_bytes
).hexdigest()
if _retrieval_schema_actual_sha256 != RETRIEVAL_SCHEMA_SHA256:
    raise RuntimeError(
        "frozen RETRIEVAL_V1_SCHEMA.sql SHA-256 mismatch: "
        f"expected {RETRIEVAL_SCHEMA_SHA256}, "
        f"got {_retrieval_schema_actual_sha256}"
    )
RETRIEVAL_SCHEMA_SQL = _retrieval_schema_bytes.decode("utf-8")
# Backward-compatible name.  The single item is deliberately the authoritative
# file verbatim; callers must not execute a reconstructed list of statements.
RETRIEVAL_SCHEMA_STATEMENTS = (RETRIEVAL_SCHEMA_SQL,)

MODEL_CONTRACT_FIELDS = (
    "model_id",
    "model_revision",
    "processor_sha256",
    "embedding_dim",
    "dtype",
    "pooling",
    "l2_normalized",
    "language_profile",
    "similarity",
)
MODEL_CONTRACT_AUXILIARY_FIELDS = (
    "model_key",
    "contract_sha256",
    "contract_json",
)

BASE_TABLES = (
    "native_video_attempts",
    "native_video_chunks",
    "native_video_conflicts",
    "native_video_editing_evidence",
    "native_video_editing_indexes",
    "native_video_editing_policy_applications",
    "native_video_editing_segments",
    "native_video_policy_applications",
    "native_video_reports",
    "native_video_runs",
    "native_video_segments",
    "schema_migrations",
    "source_roots",
)

EXPECTED_RETRIEVAL_COLUMNS = {
    "native_video_retrieval_models": (
        "model_key",
        "model_id",
        "model_revision",
        "processor_sha256",
        "embedding_dim",
        "dtype",
        "pooling",
        "l2_normalized",
        "language_profile",
        "similarity",
        "contract_json",
        "contract_sha256",
        "created_at",
    ),
    "native_video_retrieval_builds": (
        "build_id",
        "contract_version",
        "source_database_sha256_before",
        "source_database_sha256_after",
        "base_content_sha256_before",
        "base_content_sha256_after",
        "model_key",
        "model_contract_sha256",
        "expected_segment_count",
        "embedded_segment_count",
        "failed_segment_count",
        "model_run_count_before",
        "model_run_count_after",
        "parsed_outputs_sha256_before",
        "parsed_outputs_sha256_after",
        "validation_json",
        "status",
        "receipt_sha256",
        "created_at",
        "finished_at",
    ),
    "native_video_segment_embeddings": (
        "clip_id",
        "attempt_id",
        "segment_index",
        "model_key",
        "build_id",
        "source_sha256",
        "sample_plan_sha256",
        "sample_count",
        "vector_blob",
        "vector_sha256",
        "created_at",
    ),
}
# The Mac validator calls this mapping EXPECTED_COLUMNS.  Keep the alias so
# cross-platform tests can use either spelling without duplicating the schema.
EXPECTED_COLUMNS = EXPECTED_RETRIEVAL_COLUMNS
RETRIEVAL_TABLES = tuple(EXPECTED_RETRIEVAL_COLUMNS)
RETRIEVAL_INDEX_NAME = "native_video_segment_embeddings_model"
RETRIEVAL_INDEX_COLUMNS = (
    "model_key",
    "clip_id",
    "attempt_id",
    "segment_index",
)


class RetrievalContractError(ValueError):
    """A value or database does not satisfy the frozen retrieval contract."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json_bytes(value: Any) -> bytes:
    """Return the exact UTF-8 canonical JSON representation used by Mac."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_json(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def strict_json_loads(value: str | bytes | bytearray, *, label: str = "JSON") -> Any:
    """Decode JSON while rejecting duplicate keys and non-standard numbers."""

    if not isinstance(value, (str, bytes, bytearray)):
        raise RetrievalContractError(f"{label} must be JSON text")

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise RetrievalContractError(
                    f"{label} contains duplicate JSON key: {key}"
                )
            result[key] = item
        return result

    def reject_constant(constant: str) -> None:
        raise RetrievalContractError(
            f"{label} contains non-standard JSON number: {constant}"
        )

    try:
        return json.loads(
            value,
            object_pairs_hook=no_duplicates,
            parse_constant=reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RetrievalContractError(f"{label} is invalid JSON") from exc


def strict_json_object(
    value: str | bytes | bytearray,
    *,
    label: str = "JSON",
) -> dict[str, Any]:
    decoded = strict_json_loads(value, label=label)
    if not isinstance(decoded, dict):
        raise RetrievalContractError(f"{label} must be a JSON object")
    return decoded


def json_sha256(value: Any) -> str:
    """Backward-compatible alias for :func:`canonical_sha256`."""

    return canonical_sha256(value)


def _model_payload_errors(contract: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    allowed = set(MODEL_CONTRACT_FIELDS) | set(MODEL_CONTRACT_AUXILIARY_FIELDS)
    unexpected = sorted(set(contract) - allowed)
    if unexpected:
        errors.append(
            "unexpected model contract fields: " + ", ".join(unexpected)
        )
    for field in MODEL_CONTRACT_FIELDS:
        if field not in contract:
            errors.append(f"missing model contract field: {field}")
    if any(field not in contract for field in MODEL_CONTRACT_FIELDS):
        return errors

    for field in ("model_id", "model_revision"):
        if not isinstance(contract[field], str) or not contract[field].strip():
            errors.append(f"{field} must be a non-empty string")
    processor_sha256 = contract["processor_sha256"]
    if (
        not isinstance(processor_sha256, str)
        or SHA256_RE.fullmatch(processor_sha256) is None
    ):
        errors.append("processor_sha256 must be lowercase SHA-256")
    embedding_dim = contract["embedding_dim"]
    if (
        isinstance(embedding_dim, bool)
        or not isinstance(embedding_dim, int)
        or embedding_dim <= 0
    ):
        errors.append("embedding_dim must be a positive integer")
    if contract["dtype"] != VECTOR_DTYPE:
        errors.append(f"dtype must be {VECTOR_DTYPE}")
    if contract["pooling"] != VECTOR_POOLING:
        errors.append(f"pooling must be {VECTOR_POOLING}")
    if contract["l2_normalized"] is not True:
        errors.append("l2_normalized must be true")
    if contract["language_profile"] != VECTOR_LANGUAGE_PROFILE:
        errors.append(f"language_profile must be {VECTOR_LANGUAGE_PROFILE}")
    if contract["similarity"] != VECTOR_SIMILARITY:
        errors.append(f"similarity must be {VECTOR_SIMILARITY}")
    return errors


def model_contract_payload(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Extract the exact nine-key object stored in ``contract_json``."""

    if not isinstance(contract, Mapping):
        raise RetrievalContractError("model contract must be a mapping")
    errors = _model_payload_errors(contract)
    if errors:
        raise RetrievalContractError("invalid retrieval model contract: " + "; ".join(errors))
    return {field: contract[field] for field in MODEL_CONTRACT_FIELDS}


def model_contract_json(contract: Mapping[str, Any]) -> str:
    return canonical_json(model_contract_payload(contract))


def model_contract_sha256(contract: Mapping[str, Any]) -> str:
    return canonical_sha256(model_contract_payload(contract))


def validate_model_contract(contract: Mapping[str, Any]) -> list[str]:
    """Validate either a nine-key payload or its frozen convenience envelope."""

    if not isinstance(contract, Mapping):
        return ["model contract must be a mapping"]
    errors = _model_payload_errors(contract)
    if any(field not in contract for field in MODEL_CONTRACT_FIELDS):
        return errors
    if errors:
        # Field semantics can be invalid while still JSON-serializable.  Hash
        # checks are useful diagnostics, so continue unless canonicalization
        # itself fails below.
        pass
    payload = {field: contract[field] for field in MODEL_CONTRACT_FIELDS}
    try:
        expected_sha256 = canonical_sha256(payload)
    except (TypeError, ValueError) as exc:
        errors.append(f"model contract is not canonical JSON: {exc}")
        return errors

    if "model_key" in contract and contract["model_key"] != expected_sha256:
        errors.append("model_key must equal contract_sha256")
    if (
        "contract_sha256" in contract
        and contract["contract_sha256"] != expected_sha256
    ):
        errors.append("contract_sha256 mismatch")
    if "contract_json" in contract:
        raw_contract_json = contract["contract_json"]
        if not isinstance(raw_contract_json, str):
            errors.append("contract_json must be a JSON string")
        else:
            try:
                decoded = json.loads(raw_contract_json)
            except json.JSONDecodeError:
                errors.append("contract_json is invalid JSON")
            else:
                if not isinstance(decoded, dict) or set(decoded) != set(
                    MODEL_CONTRACT_FIELDS
                ):
                    errors.append("contract_json keys do not match frozen v1")
                elif decoded != payload:
                    errors.append("contract_json does not mirror model contract")
                elif raw_contract_json != canonical_json(payload):
                    errors.append("contract_json must use canonical JSON encoding")
    return errors


def freeze_model_contract(value: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize and hash a retrieval model contract.

    The returned convenience mapping contains the nine payload values plus
    ``model_key``, ``contract_sha256`` and canonical ``contract_json``.  Only
    the decoded ``contract_json`` object participates in the digest.
    """

    if not isinstance(value, Mapping):
        raise RetrievalContractError("model contract must be a mapping")
    contract = dict(value)
    contract.setdefault("dtype", VECTOR_DTYPE)
    contract.setdefault("pooling", VECTOR_POOLING)
    contract.setdefault("l2_normalized", True)
    contract.setdefault("language_profile", VECTOR_LANGUAGE_PROFILE)
    contract.setdefault("similarity", VECTOR_SIMILARITY)

    payload_errors = _model_payload_errors(contract)
    if payload_errors:
        raise RetrievalContractError(
            "invalid retrieval model contract: " + "; ".join(payload_errors)
        )
    payload = {field: contract[field] for field in MODEL_CONTRACT_FIELDS}
    try:
        canonical_contract_json = canonical_json(payload)
    except (TypeError, ValueError) as exc:
        raise RetrievalContractError(
            f"invalid retrieval model contract: not canonical JSON: {exc}"
        ) from exc
    digest = hashlib.sha256(canonical_contract_json.encode("utf-8")).hexdigest()

    supplied_model_key = contract.get("model_key")
    if supplied_model_key is not None and supplied_model_key != digest:
        raise RetrievalContractError(
            "invalid retrieval model contract: model_key must equal contract_sha256"
        )
    supplied_sha256 = contract.get("contract_sha256")
    if supplied_sha256 is not None and supplied_sha256 != digest:
        raise RetrievalContractError(
            "invalid retrieval model contract: contract_sha256 mismatch"
        )
    supplied_json = contract.get("contract_json")
    if supplied_json is not None:
        if not isinstance(supplied_json, str):
            raise RetrievalContractError(
                "invalid retrieval model contract: contract_json must be a JSON string"
            )
        try:
            decoded = json.loads(supplied_json)
        except json.JSONDecodeError as exc:
            raise RetrievalContractError(
                "invalid retrieval model contract: contract_json is invalid JSON"
            ) from exc
        if (
            not isinstance(decoded, dict)
            or set(decoded) != set(MODEL_CONTRACT_FIELDS)
            or decoded != payload
        ):
            raise RetrievalContractError(
                "invalid retrieval model contract: contract_json does not mirror "
                "the exact nine-key payload"
            )
        if supplied_json != canonical_contract_json:
            raise RetrievalContractError(
                "invalid retrieval model contract: contract_json must use "
                "canonical JSON encoding"
            )

    frozen = {
        **payload,
        "model_key": digest,
        "contract_sha256": digest,
        "contract_json": canonical_contract_json,
    }
    errors = validate_model_contract(frozen)
    if errors:
        raise RetrievalContractError(
            "invalid retrieval model contract: " + "; ".join(errors)
        )
    return frozen


def encode_float16_le(values: Sequence[float]) -> bytes:
    """Encode headerless IEEE-754 binary16 values in little-endian order."""

    try:
        converted = [float(value) for value in values]
        return struct.pack(f"<{len(converted)}e", *converted)
    except (TypeError, ValueError, OverflowError, struct.error) as exc:
        raise RetrievalContractError(
            f"vector cannot be encoded as float16-le: {exc}"
        ) from exc


def decode_float16_le(blob: bytes) -> tuple[float, ...]:
    if not isinstance(blob, bytes):
        raise RetrievalContractError("float16 BLOB must be bytes")
    if len(blob) % 2:
        raise RetrievalContractError(
            "float16 BLOB length must be divisible by two"
        )
    if not blob:
        return ()
    try:
        return struct.unpack(f"<{len(blob) // 2}e", blob)
    except struct.error as exc:
        raise RetrievalContractError("vector BLOB is not float16-le") from exc


def vector_sha256(blob: bytes) -> str:
    if not isinstance(blob, bytes):
        raise RetrievalContractError("vector BLOB must be bytes")
    return hashlib.sha256(blob).hexdigest()


def validate_vector_blob(
    blob: bytes,
    *,
    embedding_dim: int,
    expected_sha256: str,
    norm_tolerance: float = VECTOR_NORM_TOLERANCE,
) -> list[str]:
    """Validate a frozen float16-le vector without raising on bad content."""

    errors: list[str] = []
    if not isinstance(blob, bytes):
        return ["vector_blob must be bytes"]
    if (
        isinstance(embedding_dim, bool)
        or not isinstance(embedding_dim, int)
        or embedding_dim <= 0
    ):
        return ["embedding_dim must be a positive integer"]

    expected_bytes = embedding_dim * 2
    dimension_matches = len(blob) == expected_bytes
    if not dimension_matches:
        errors.append(
            f"vector_blob length mismatch: expected {expected_bytes}, got {len(blob)}"
        )
    if (
        not isinstance(expected_sha256, str)
        or SHA256_RE.fullmatch(expected_sha256) is None
    ):
        errors.append("vector_sha256 must be lowercase SHA-256")
    elif hashlib.sha256(blob).hexdigest() != expected_sha256:
        errors.append("vector_sha256 mismatch")
    if not dimension_matches:
        return errors

    try:
        values = struct.unpack(f"<{embedding_dim}e", blob)
    except struct.error:
        errors.append("vector BLOB is not float16-le")
        return errors
    if any(not math.isfinite(value) for value in values):
        errors.append("vector contains non-finite values (NaN or Inf)")
        return errors
    norm = math.sqrt(sum(float(value) * float(value) for value in values))
    if norm == 0.0:
        errors.append("vector must not be zero")
        return errors

    # The argument remains for API compatibility.  The default maps exactly to
    # the frozen inclusive [0.98, 1.02] gate; explicitly supplied tolerances
    # retain the old helper's useful test behavior without changing production.
    if norm_tolerance == VECTOR_NORM_TOLERANCE:
        norm_min = VECTOR_NORM_MIN
        norm_max = VECTOR_NORM_MAX
    else:
        if (
            isinstance(norm_tolerance, bool)
            or not isinstance(norm_tolerance, (int, float))
            or not math.isfinite(float(norm_tolerance))
            or norm_tolerance < 0
        ):
            errors.append("norm_tolerance must be a finite non-negative number")
            return errors
        norm_min = 1.0 - float(norm_tolerance)
        norm_max = 1.0 + float(norm_tolerance)
    if not norm_min <= norm <= norm_max:
        errors.append(
            "vector L2 norm mismatch: expected within "
            f"[{norm_min:.2f}, {norm_max:.2f}], got {norm:.8f}"
        )
    return errors


def _encoded_sqlite_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$blob": value.hex()}
    if isinstance(value, float) and not math.isfinite(value):
        raise RetrievalContractError("base table contains non-finite REAL")
    return value


def _quoted_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def base_content_sha256(connection: sqlite3.Connection) -> str:
    """Hash the 13 frozen v9-r2 logical tables exactly as the Mac validator."""

    digest = hashlib.sha256()
    for table in sorted(BASE_TABLES):
        columns = [
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quoted_identifier(table)})"
            )
        ]
        if not columns:
            raise RetrievalContractError(f"missing base table: {table}")
        header = {"table": table, "columns": columns}
        digest.update(canonical_json_bytes(header) + b"\n")
        selected = ",".join(_quoted_identifier(column) for column in columns)
        encoded_rows = []
        for row in connection.execute(
            f"SELECT {selected} FROM {_quoted_identifier(table)}"
        ):
            encoded_rows.append(
                canonical_json_bytes(
                    [_encoded_sqlite_value(value) for value in row]
                )
            )
        for encoded in sorted(encoded_rows):
            digest.update(encoded + b"\n")
    return digest.hexdigest()


def parsed_outputs_sha256(connection: sqlite3.Connection) -> str:
    """Hash raw parsed-output receipts in run_id order, preserving SQL NULL."""

    digest = hashlib.sha256()
    for row in connection.execute(
        "SELECT run_id, parsed_output_json FROM native_video_runs ORDER BY run_id"
    ):
        digest.update(canonical_json_bytes([row[0], row[1]]) + b"\n")
    return digest.hexdigest()


def build_receipt_payload(
    row: Mapping[str, Any] | sqlite3.Row,
    columns: Iterable[str] = EXPECTED_RETRIEVAL_COLUMNS[
        "native_video_retrieval_builds"
    ],
) -> dict[str, Any]:
    """Return the build row payload hashed by the Mac acceptance validator."""

    payload: dict[str, Any] = {}
    for column in columns:
        if column == "receipt_sha256":
            continue
        value = row[column]
        if column == "validation_json":
            value = strict_json_object(
                value,
                label="build validation_json",
            )
        payload[column] = value
    return payload


def build_receipt_sha256(
    row: Mapping[str, Any] | sqlite3.Row,
    columns: Iterable[str] = EXPECTED_RETRIEVAL_COLUMNS[
        "native_video_retrieval_builds"
    ],
) -> str:
    return canonical_sha256(build_receipt_payload(row, columns))


# Compatibility with the private helper name used by the acceptance reference.
_build_receipt_payload = build_receipt_payload


def _schema_objects(connection: sqlite3.Connection) -> tuple[tuple[Any, ...], ...]:
    placeholders = ",".join("?" for _ in RETRIEVAL_TABLES)
    return tuple(
        tuple(row)
        for row in connection.execute(
            f"""
            SELECT type,name,tbl_name,sql
            FROM sqlite_master
            WHERE tbl_name IN ({placeholders}) OR name=?
            ORDER BY type,name,tbl_name
            """,
            (*RETRIEVAL_TABLES, RETRIEVAL_INDEX_NAME),
        )
    )


def _expected_schema_objects() -> tuple[tuple[Any, ...], ...]:
    with closing(sqlite3.connect(":memory:")) as expected:
        expected.executescript(RETRIEVAL_SCHEMA_SQL)
        return _schema_objects(expected)


def verify_retrieval_schema(connection: sqlite3.Connection) -> None:
    """Reject anything other than the verbatim frozen tables and index."""

    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing_base = sorted(set(BASE_TABLES) - tables)
    if missing_base:
        raise RetrievalContractError(
            "retrieval migration requires an accepted v9-r2 database; "
            f"missing: {', '.join(missing_base)}"
        )
    missing_retrieval = sorted(set(RETRIEVAL_TABLES) - tables)
    if missing_retrieval:
        raise RetrievalContractError(
            "partial retrieval v1 schema; missing tables: "
            + ", ".join(missing_retrieval)
        )

    for table, expected in EXPECTED_RETRIEVAL_COLUMNS.items():
        actual = tuple(
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quoted_identifier(table)})"
            )
        )
        if actual != expected:
            raise RetrievalContractError(
                f"{table} columns do not match frozen v1 contract"
            )

    index_columns = tuple(
        str(row[2])
        for row in connection.execute(
            f"PRAGMA index_info({_quoted_identifier(RETRIEVAL_INDEX_NAME)})"
        )
    )
    if index_columns != RETRIEVAL_INDEX_COLUMNS:
        raise RetrievalContractError(
            "retrieval v1 index is missing or malformed"
        )

    actual_objects = _schema_objects(connection)
    expected_objects = _expected_schema_objects()
    if actual_objects != expected_objects:
        actual_explicit_indexes = {
            row[1]
            for row in actual_objects
            if row[0] == "index" and row[3] is not None
        }
        if actual_explicit_indexes != {RETRIEVAL_INDEX_NAME}:
            raise RetrievalContractError(
                "retrieval v1 indexes do not match frozen v1 contract"
            )
        raise RetrievalContractError(
            "retrieval v1 schema definition does not match verbatim frozen DDL"
        )


def _schema_migrations_snapshot(
    connection: sqlite3.Connection,
) -> tuple[bytes, ...]:
    columns = [
        str(row[1])
        for row in connection.execute('PRAGMA table_info("schema_migrations")')
    ]
    if not columns:
        raise RetrievalContractError("missing base table: schema_migrations")
    selected = ",".join(_quoted_identifier(column) for column in columns)
    return tuple(
        sorted(
            canonical_json_bytes(
                [_encoded_sqlite_value(value) for value in row]
            )
            for row in connection.execute(
                f'SELECT {selected} FROM "schema_migrations"'
            )
        )
    )


def migrate_retrieval_schema(
    connection: sqlite3.Connection,
    *,
    applied_at: str | None = None,
) -> list[str]:
    """Apply frozen Retrieval v1 DDL once, or strictly validate a resume.

    ``applied_at`` remains accepted for source compatibility but is purposely
    ignored: Retrieval v1 must not add a row to the frozen v9-r2
    ``schema_migrations`` table.
    """

    del applied_at
    if connection.in_transaction:
        raise RetrievalContractError(
            "retrieval migration requires no active transaction"
        )

    # Foreign-key enforcement cannot be enabled while a transaction is
    # active.  Refusing an existing transaction above also ensures this PRAGMA
    # takes effect instead of being silently ignored by SQLite.
    connection.execute("PRAGMA foreign_keys=ON")
    foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()
    if foreign_keys is None or int(foreign_keys[0]) != 1:
        raise RetrievalContractError(
            "retrieval migration requires foreign_keys=ON"
        )

    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing_base = sorted(set(BASE_TABLES) - tables)
    if missing_base:
        raise RetrievalContractError(
            "retrieval migration requires an accepted v9-r2 database; "
            f"missing: {', '.join(missing_base)}"
        )

    named_objects = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            f"""
            SELECT name,type FROM sqlite_master
            WHERE name IN ({','.join('?' for _ in (*RETRIEVAL_TABLES, RETRIEVAL_INDEX_NAME))})
            """,
            (*RETRIEVAL_TABLES, RETRIEVAL_INDEX_NAME),
        )
    }
    retrieval_tables_present = set(RETRIEVAL_TABLES) & set(named_objects)
    index_present = RETRIEVAL_INDEX_NAME in named_objects

    if retrieval_tables_present or index_present:
        if retrieval_tables_present != set(RETRIEVAL_TABLES):
            missing = sorted(set(RETRIEVAL_TABLES) - retrieval_tables_present)
            raise RetrievalContractError(
                "partial retrieval v1 schema; missing tables: "
                + ", ".join(missing)
            )
        verify_retrieval_schema(connection)
        return []

    migrations_before = _schema_migrations_snapshot(connection)
    try:
        # Keep the authority file byte-for-byte intact inside one explicit
        # transaction.  ``executescript`` otherwise commits before running a
        # script, so BEGIN must be part of the same script invocation.
        connection.executescript("BEGIN IMMEDIATE;\n" + RETRIEVAL_SCHEMA_SQL)
        verify_retrieval_schema(connection)
        migrations_after = _schema_migrations_snapshot(connection)
        if migrations_after != migrations_before:
            raise RetrievalContractError(
                "retrieval migration must not modify schema_migrations"
            )
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()
        if foreign_keys is None or int(foreign_keys[0]) != 1:
            raise RetrievalContractError(
                "retrieval migration did not preserve foreign_keys=ON"
            )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    return [RETRIEVAL_SCHEMA_VERSION]
