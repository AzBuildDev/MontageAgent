#!/usr/bin/env python3
"""Strict read-only acceptance validator for Native Video Retrieval v1."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import struct
import sys
from typing import Any, Iterable

try:
    from scripts.contract_schema import ContractSchemaError, validate_schema
    from scripts.native_video_v9_readonly import open_readonly, sha256_file
except ModuleNotFoundError:
    from contract_schema import ContractSchemaError, validate_schema
    from native_video_v9_readonly import open_readonly, sha256_file


CONTRACT_VERSION = "native-video-retrieval-contract-1"
MODEL_FIELDS = (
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
EXPECTED_COLUMNS = {
    "native_video_retrieval_models": (
        "model_key", "model_id", "model_revision", "processor_sha256",
        "embedding_dim", "dtype", "pooling", "l2_normalized",
        "language_profile", "similarity", "contract_json",
        "contract_sha256", "created_at",
    ),
    "native_video_retrieval_builds": (
        "build_id", "contract_version", "source_database_sha256_before",
        "source_database_sha256_after", "base_content_sha256_before",
        "base_content_sha256_after", "model_key", "model_contract_sha256",
        "expected_segment_count", "embedded_segment_count",
        "failed_segment_count", "model_run_count_before",
        "model_run_count_after", "parsed_outputs_sha256_before",
        "parsed_outputs_sha256_after", "validation_json", "status",
        "receipt_sha256", "created_at", "finished_at",
    ),
    "native_video_segment_embeddings": (
        "clip_id", "attempt_id", "segment_index", "model_key", "build_id",
        "source_sha256", "sample_plan_sha256", "sample_count", "vector_blob",
        "vector_sha256", "created_at",
    ),
}
VALIDATION_GATES = {
    "automatic_verified_count": 0,
    "foreign_key_errors": 0,
    "integrity_check": "ok",
    "source_video_mismatch_count": 0,
    "stale_embedding_count": 0,
    "technical_failure_embedding_count": 0,
    "vector_validation_errors": 0,
}


class RetrievalValidationError(RuntimeError):
    pass


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _encoded_sqlite_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$blob": value.hex()}
    if isinstance(value, float) and not math.isfinite(value):
        raise RetrievalValidationError("base table contains non-finite REAL")
    return value


def _quoted_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def base_content_sha256(connection: sqlite3.Connection) -> str:
    """Hash only the frozen v9-r2 logical tables, independent of row order."""
    digest = hashlib.sha256()
    for table in sorted(BASE_TABLES):
        columns = [
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quoted_identifier(table)})"
            )
        ]
        if not columns:
            raise RetrievalValidationError(f"missing base table: {table}")
        header = {"table": table, "columns": columns}
        digest.update(canonical_json_bytes(header) + b"\n")
        selected = ",".join(_quoted_identifier(column) for column in columns)
        encoded_rows = []
        for row in connection.execute(
            f"SELECT {selected} FROM {_quoted_identifier(table)}"
        ):
            encoded_rows.append(
                canonical_json_bytes([_encoded_sqlite_value(value) for value in row])
            )
        for encoded in sorted(encoded_rows):
            digest.update(encoded + b"\n")
    return digest.hexdigest()


def parsed_outputs_sha256(connection: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    for row in connection.execute(
        "SELECT run_id, parsed_output_json FROM native_video_runs ORDER BY run_id"
    ):
        digest.update(canonical_json_bytes([row[0], row[1]]) + b"\n")
    return digest.hexdigest()


def _read_object(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise RetrievalValidationError(f"{path.name} must contain a JSON object")
    return payload


def _verify_exact_columns(connection: sqlite3.Connection) -> None:
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing_base = sorted(set(BASE_TABLES) - tables)
    missing_retrieval = sorted(set(EXPECTED_COLUMNS) - tables)
    if missing_base:
        raise RetrievalValidationError(f"missing v9-r2 tables: {missing_base}")
    if missing_retrieval:
        raise RetrievalValidationError(
            f"missing retrieval v1 tables: {missing_retrieval}"
        )
    for table, expected in EXPECTED_COLUMNS.items():
        actual = tuple(
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quoted_identifier(table)})"
            )
        )
        if actual != expected:
            raise RetrievalValidationError(
                f"{table} columns do not match frozen v1 contract"
            )
    index_columns = tuple(
        str(row[2])
        for row in connection.execute(
            "PRAGMA index_info(native_video_segment_embeddings_model)"
        )
    )
    if index_columns != ("model_key", "clip_id", "attempt_id", "segment_index"):
        raise RetrievalValidationError("retrieval v1 index is missing or malformed")


def _model_contract(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["contract_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise RetrievalValidationError("model contract_json is invalid") from exc
    if not isinstance(payload, dict) or set(payload) != set(MODEL_FIELDS):
        raise RetrievalValidationError("model contract_json keys do not match v1")
    mirrored = {
        field: bool(row[field]) if field == "l2_normalized" else row[field]
        for field in MODEL_FIELDS
    }
    if payload != mirrored:
        raise RetrievalValidationError("model contract_json does not mirror its row")
    digest = canonical_sha256(payload)
    if digest != row["contract_sha256"] or digest != row["model_key"]:
        raise RetrievalValidationError("model contract SHA/model_key mismatch")
    return payload


def _build_receipt_payload(row: sqlite3.Row, columns: Iterable[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for column in columns:
        if column == "receipt_sha256":
            continue
        value = row[column]
        if column == "validation_json":
            try:
                value = json.loads(value)
            except (TypeError, json.JSONDecodeError) as exc:
                raise RetrievalValidationError("build validation_json is invalid") from exc
        payload[column] = value
    return payload


def _expected_segments(connection: sqlite3.Connection) -> dict[tuple[str, str, int], sqlite3.Row]:
    rows = connection.execute(
        """
        SELECT
            s.clip_id, s.attempt_id, s.segment_index, s.provenance_json,
            i.source_sha256, i.editing_status
        FROM native_video_editing_segments AS s
        JOIN native_video_editing_indexes AS i
          ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
        WHERE i.is_current=1 AND i.editing_status!='technical_failure'
        ORDER BY s.clip_id, s.attempt_id, s.segment_index
        """
    ).fetchall()
    return {
        (str(row["clip_id"]), str(row["attempt_id"]), int(row["segment_index"])): row
        for row in rows
    }


def _recorded_sample_binding(
    connection: sqlite3.Connection,
    segment: sqlite3.Row,
) -> tuple[str, int]:
    try:
        provenance = json.loads(segment["provenance_json"])
        chunk_id = provenance["chunk_id"]
    except (TypeError, KeyError, json.JSONDecodeError) as exc:
        raise RetrievalValidationError("segment provenance lacks chunk_id") from exc
    bindings = {
        (str(row[0]), int(row[1]))
        for row in connection.execute(
            """
            SELECT sample_plan_sha256, sample_count
            FROM native_video_runs
            WHERE chunk_id=?
              AND sample_plan_sha256 IS NOT NULL
              AND sample_count IS NOT NULL
            """,
            (chunk_id,),
        )
    }
    if len(bindings) != 1:
        raise RetrievalValidationError(
            f"segment chunk {chunk_id} has no unique recorded sample binding"
        )
    return next(iter(bindings))


def _validate_vector(blob: bytes, expected_sha256: str, dimension: int) -> float:
    if not isinstance(blob, bytes) or len(blob) != dimension * 2:
        raise RetrievalValidationError("vector BLOB length does not match embedding_dim")
    if hashlib.sha256(blob).hexdigest() != expected_sha256:
        raise RetrievalValidationError("vector BLOB SHA-256 mismatch")
    try:
        values = struct.unpack(f"<{dimension}e", blob)
    except struct.error as exc:
        raise RetrievalValidationError("vector BLOB is not float16-le") from exc
    if not all(math.isfinite(value) for value in values):
        raise RetrievalValidationError("vector contains NaN or Inf")
    norm = math.sqrt(sum(float(value) * float(value) for value in values))
    if not 0.98 <= norm <= 1.02:
        raise RetrievalValidationError(f"vector L2 norm is outside v1 bounds: {norm}")
    return norm


def _validate_external_contract(
    contract: dict[str, Any],
    schema: dict[str, Any],
    build: sqlite3.Row,
    model: sqlite3.Row,
) -> None:
    try:
        validate_schema(contract, schema)
    except ContractSchemaError as exc:
        raise RetrievalValidationError(f"RETRIEVAL_CONTRACT schema error: {exc}") from exc
    unsigned = dict(contract)
    claimed = unsigned.pop("retrieval_contract_sha256")
    if canonical_sha256(unsigned) != claimed:
        raise RetrievalValidationError("RETRIEVAL_CONTRACT content SHA mismatch")
    if contract["build_id"] != build["build_id"]:
        raise RetrievalValidationError("RETRIEVAL_CONTRACT build_id mismatch")
    if contract["base_database_sha256"] != build["source_database_sha256_before"]:
        raise RetrievalValidationError("RETRIEVAL_CONTRACT base database mismatch")
    expected_model = {
        "model_key": model["model_key"],
        **{
            field: bool(model[field]) if field == "l2_normalized" else model[field]
            for field in MODEL_FIELDS
        },
        "contract_sha256": model["contract_sha256"],
    }
    if contract["model"] != expected_model:
        raise RetrievalValidationError("RETRIEVAL_CONTRACT model mismatch")


def validate_retrieval_selftest(
    selftest_path: Path,
    *,
    database_sha256: str,
    build_id: str,
    model_key: str,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    selftest_path = selftest_path.expanduser().resolve(strict=True)
    payload = _read_object(selftest_path)
    if schema_path is None:
        schema_path = (
            Path(__file__).resolve().parents[1]
            / "contracts"
            / "retrieval_selftest.schema.json"
        )
    schema = _read_object(schema_path.expanduser().resolve(strict=True))
    try:
        validate_schema(payload, schema)
    except ContractSchemaError as exc:
        raise RetrievalValidationError(f"RETRIEVAL_SELFTEST schema error: {exc}") from exc
    unsigned = dict(payload)
    claimed = unsigned.pop("selftest_sha256")
    if canonical_sha256(unsigned) != claimed:
        raise RetrievalValidationError("RETRIEVAL_SELFTEST content SHA mismatch")
    if payload["build_id"] != build_id or payload["model_key"] != model_key:
        raise RetrievalValidationError("RETRIEVAL_SELFTEST build/model mismatch")
    if (
        payload["database_sha256_before"] != database_sha256
        or payload["database_sha256_after"] != database_sha256
    ):
        raise RetrievalValidationError("RETRIEVAL_SELFTEST modified or mismatched database")
    languages = {case["language"] for case in payload["cases"]}
    if languages != {"zh", "en"}:
        raise RetrievalValidationError("RETRIEVAL_SELFTEST must cover Chinese and English")
    for case in payload["cases"]:
        results = case["results"]
        if [row["rank"] for row in results] != list(range(1, len(results) + 1)):
            raise RetrievalValidationError("RETRIEVAL_SELFTEST ranks are not contiguous")
        expected_order = sorted(
            results,
            key=lambda row: (
                -float(row["similarity"]),
                row["clip_id"],
                row["attempt_id"],
                int(row["segment_index"]),
            ),
        )
        if results != expected_order:
            raise RetrievalValidationError("RETRIEVAL_SELFTEST result ordering is unstable")
        target = case["expected_segment"]
        target_identity = (
            target["clip_id"],
            target["attempt_id"],
            int(target["segment_index"]),
        )
        returned = {
            (row["clip_id"], row["attempt_id"], int(row["segment_index"]))
            for row in results
        }
        if target_identity not in returned:
            raise RetrievalValidationError("RETRIEVAL_SELFTEST expected segment was not recalled")
    return payload


def validate_retrieval_database(
    database: Path,
    *,
    source_database: Path | None = None,
    contract_path: Path | None = None,
    expected_database_sha256: str | None = None,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    database = database.expanduser().resolve(strict=True)
    database_sha = sha256_file(database)
    if expected_database_sha256 and database_sha != expected_database_sha256.lower():
        raise RetrievalValidationError("output database SHA-256 mismatch")

    contract = _read_object(contract_path.expanduser().resolve(strict=True)) if contract_path else None
    with closing(open_readonly(database)) as connection:
        connection.row_factory = sqlite3.Row
        _verify_exact_columns(connection)
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_errors = len(connection.execute("PRAGMA foreign_key_check").fetchall())
        if integrity != "ok" or foreign_key_errors:
            raise RetrievalValidationError("SQLite integrity or foreign-key check failed")

        builds = connection.execute(
            "SELECT * FROM native_video_retrieval_builds WHERE status='accepted'"
        ).fetchall()
        if contract is not None:
            builds = [row for row in builds if row["build_id"] == contract["build_id"]]
        if len(builds) != 1:
            raise RetrievalValidationError("delivery must identify exactly one accepted build")
        build = builds[0]
        if build["contract_version"] != CONTRACT_VERSION:
            raise RetrievalValidationError("unsupported retrieval contract version")

        model = connection.execute(
            "SELECT * FROM native_video_retrieval_models WHERE model_key=?",
            (build["model_key"],),
        ).fetchone()
        if model is None:
            raise RetrievalValidationError("accepted build model row is missing")
        model_contract = _model_contract(model)
        if build["model_contract_sha256"] != model["contract_sha256"]:
            raise RetrievalValidationError("build/model contract SHA mismatch")

        expected = _expected_segments(connection)
        embeddings = connection.execute(
            """
            SELECT * FROM native_video_segment_embeddings
            WHERE model_key=?
            ORDER BY clip_id, attempt_id, segment_index
            """,
            (model["model_key"],),
        ).fetchall()
        actual_identities = {
            (str(row["clip_id"]), str(row["attempt_id"]), int(row["segment_index"]))
            for row in embeddings
        }
        if actual_identities != set(expected) or len(embeddings) != len(expected):
            raise RetrievalValidationError("embeddings do not exactly cover current segments")

        norms: list[float] = []
        for embedding in embeddings:
            identity = (
                str(embedding["clip_id"]),
                str(embedding["attempt_id"]),
                int(embedding["segment_index"]),
            )
            segment = expected[identity]
            if embedding["build_id"] != build["build_id"]:
                raise RetrievalValidationError("embedding build_id mismatch")
            if embedding["source_sha256"] != segment["source_sha256"]:
                raise RetrievalValidationError("embedding source SHA mismatch")
            sample_plan_sha, sample_count = _recorded_sample_binding(connection, segment)
            if (
                embedding["sample_plan_sha256"] != sample_plan_sha
                or int(embedding["sample_count"]) != sample_count
            ):
                raise RetrievalValidationError("embedding sample receipt mismatch")
            norms.append(
                _validate_vector(
                    embedding["vector_blob"],
                    str(embedding["vector_sha256"]),
                    int(model_contract["embedding_dim"]),
                )
            )

        model_run_count = int(
            connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        )
        parsed_sha = parsed_outputs_sha256(connection)
        base_sha = base_content_sha256(connection)
        if not (
            int(build["expected_segment_count"]) == len(expected)
            and int(build["embedded_segment_count"]) == len(embeddings)
            and int(build["failed_segment_count"]) == 0
            and int(build["model_run_count_before"]) == model_run_count
            and int(build["model_run_count_after"]) == model_run_count
            and build["parsed_outputs_sha256_before"] == parsed_sha
            and build["parsed_outputs_sha256_after"] == parsed_sha
            and build["base_content_sha256_before"] == base_sha
            and build["base_content_sha256_after"] == base_sha
            and build["source_database_sha256_before"]
                == build["source_database_sha256_after"]
        ):
            raise RetrievalValidationError("accepted build receipts do not match database")

        try:
            validation = json.loads(build["validation_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise RetrievalValidationError("build validation_json is invalid") from exc
        if not isinstance(validation, dict) or any(
            validation.get(key) != value for key, value in VALIDATION_GATES.items()
        ):
            raise RetrievalValidationError("accepted build validation gates are incomplete")
        if validation["integrity_check"] != integrity or validation["foreign_key_errors"] != foreign_key_errors:
            raise RetrievalValidationError("build SQLite validation receipt mismatch")

        build_columns = EXPECTED_COLUMNS["native_video_retrieval_builds"]
        if canonical_sha256(_build_receipt_payload(build, build_columns)) != build["receipt_sha256"]:
            raise RetrievalValidationError("accepted build receipt SHA mismatch")

        if source_database is not None:
            source_database = source_database.expanduser().resolve(strict=True)
            source_sha = sha256_file(source_database)
            if source_sha != build["source_database_sha256_before"]:
                raise RetrievalValidationError("source database file SHA mismatch")
            with closing(open_readonly(source_database)) as source_connection:
                source_connection.row_factory = sqlite3.Row
                if base_content_sha256(source_connection) != base_sha:
                    raise RetrievalValidationError("source/output v9-r2 content mismatch")

        if contract is not None:
            if schema_path is None:
                schema_path = (
                    Path(__file__).resolve().parents[1]
                    / "contracts"
                    / "retrieval_contract.schema.json"
                )
            schema = _read_object(schema_path.expanduser().resolve(strict=True))
            _validate_external_contract(contract, schema, build, model)

        return {
            "status": "accepted",
            "contract_version": CONTRACT_VERSION,
            "database_sha256": database_sha,
            "source_database_sha256": build["source_database_sha256_before"],
            "base_content_sha256": base_sha,
            "build_id": build["build_id"],
            "model_key": model["model_key"],
            "model_id": model["model_id"],
            "model_revision": model["model_revision"],
            "embedding_dim": model["embedding_dim"],
            "dtype": model["dtype"],
            "expected_segment_count": len(expected),
            "embedded_segment_count": len(embeddings),
            "vector_norm_min": min(norms) if norms else None,
            "vector_norm_max": max(norms) if norms else None,
            "model_run_count": model_run_count,
            "parsed_outputs_sha256": parsed_sha,
            "integrity_check": integrity,
            "foreign_key_errors": foreign_key_errors,
        }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--source-database", type=Path)
    parser.add_argument("--contract", type=Path)
    parser.add_argument("--contract-schema", type=Path)
    parser.add_argument("--expected-database-sha256")
    parser.add_argument("--output", type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        result = validate_retrieval_database(
            args.database,
            source_database=args.source_database,
            contract_path=args.contract,
            expected_database_sha256=args.expected_database_sha256,
            schema_path=args.contract_schema,
        )
        rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
    except (OSError, sqlite3.Error, json.JSONDecodeError, RetrievalValidationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
