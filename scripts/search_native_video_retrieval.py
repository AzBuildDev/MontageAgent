"""Read-only cosine search for an accepted Native Video Retrieval v1 database."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat as stat_module
import sys
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable
import uuid

import numpy as np

try:
    from scripts.build_native_video_retrieval_index import (
        FROZEN_VALIDATION_GATES,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from scripts.native_video_migrations import sha256_file
    from scripts.native_video_retrieval_contract import (
        base_content_sha256,
        parsed_outputs_sha256,
    )
except (ImportError, ModuleNotFoundError):
    from build_native_video_retrieval_index import (
        FROZEN_VALIDATION_GATES,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from native_video_migrations import sha256_file
    from native_video_retrieval_contract import (
        base_content_sha256,
        parsed_outputs_sha256,
    )

try:
    from scripts.native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        build_receipt_sha256,
        decode_float16_le,
        freeze_model_contract,
        strict_json_object,
        validate_vector_blob,
        verify_retrieval_schema,
    )
    from scripts.native_video_retrieval_documents import (
        external_model_document,
        load_retrieval_contract_document,
        validate_retrieval_contract_document,
    )
except ModuleNotFoundError:
    from native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        build_receipt_sha256,
        decode_float16_le,
        freeze_model_contract,
        strict_json_object,
        validate_vector_blob,
        verify_retrieval_schema,
    )
    from native_video_retrieval_documents import (
        external_model_document,
        load_retrieval_contract_document,
        validate_retrieval_contract_document,
    )

try:
    from scripts.native_video_retrieval_encoder import (
        RetrievalEncoderError,
        normalize_query_embedding_float32,
    )
except ModuleNotFoundError:
    from native_video_retrieval_encoder import (
        RetrievalEncoderError,
        normalize_query_embedding_float32,
    )


SQLITE_SIDECAR_SUFFIXES = ("-wal", "-journal", "-shm")
MAX_TOP_K = 1000


class RetrievalSearchError(RuntimeError):
    """The database, model, query, or read-only invariant is invalid."""


def _is_reparse_path(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    try:
        attributes = int(getattr(path.lstat(), "st_file_attributes", 0))
    except OSError:
        return False
    reparse_flag = int(getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    return bool(reparse_flag and attributes & reparse_flag)


@runtime_checkable
class TextEmbeddingEncoder(Protocol):
    model_contract: Mapping[str, Any]

    def encode_text(self, text: str) -> Sequence[float]: ...


def _database_family(path: Path) -> tuple[Path, ...]:
    return (path,) + tuple(Path(str(path) + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)


def _same_file(first: Path, second: Path) -> bool:
    if first == second:
        return True
    if first.exists() and second.exists():
        try:
            return os.path.samefile(first, second)
        except OSError:
            return False
    return False


def _path_overlaps_database_family(path: Path, database: Path) -> bool:
    return any(_same_file(path, member) for member in _database_family(database))


def _path_overlaps_any(path: Path, protected: Sequence[Path]) -> bool:
    return any(_same_file(path, candidate) for candidate in protected)


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _validate_cli_output_path(
    output: Path,
    *,
    database: Path,
    protected_files: Sequence[Path],
    model_bundle_lock: Path,
) -> None:
    """Reject all input collisions and no-clobber violations before model load."""

    if _path_overlaps_database_family(output, database):
        raise RetrievalSearchError(
            "output JSON must differ from the database and its sidecars"
        )
    if _path_overlaps_any(output, protected_files):
        raise RetrievalSearchError("output JSON must differ from every input file")
    bundle_root = model_bundle_lock.parent
    if _is_within(output, bundle_root):
        raise RetrievalSearchError("output JSON must not be written inside the model bundle")
    if output.exists() or output.is_symlink():
        raise RetrievalSearchError("output JSON already exists (no-clobber)")


def _write_text_exclusive(path: Path, text: str) -> None:
    """Atomically publish one complete output without replacing any path."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            descriptor = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary.exists():
            temporary.unlink()
    if path.stat().st_nlink != 1:
        raise RetrievalSearchError("output JSON publication left an unsafe hardlink")


def _require_no_sidecars(path: Path, *, label: str) -> None:
    present = [
        str(member)
        for member in _database_family(path)[1:]
        if member.exists() or _is_reparse_path(member)
    ]
    if present:
        raise RetrievalSearchError(
            f"{label} must be closed and have no SQLite sidecars: {present}"
        )


def _open_immutable(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{path.as_uri()}?mode=ro&immutable=1",
        uri=True,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _load_contract(value: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return validate_retrieval_contract_document(value)
    return load_retrieval_contract_document(value)


def _normalized_query_vector(
    encoder: TextEmbeddingEncoder,
    query: str,
    *,
    embedding_dim: int,
) -> np.ndarray:
    if not isinstance(query, str) or not query.strip():
        raise RetrievalSearchError("query must contain non-whitespace text")
    try:
        raw = encoder.encode_text(query)
    except Exception as exc:
        raise RetrievalSearchError(f"text encoder rejected query: {exc}") from exc
    try:
        return normalize_query_embedding_float32(
            raw,
            expected_dim=embedding_dim,
        )
    except RetrievalEncoderError as exc:
        raise RetrievalSearchError(f"text encoder output is invalid: {exc}") from exc


def _accepted_build_and_model(
    connection: sqlite3.Connection,
    contract: Mapping[str, Any],
) -> tuple[sqlite3.Row, sqlite3.Row, dict[str, Any]]:
    verify_retrieval_schema(connection)
    accepted = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE status='accepted'"
    ).fetchall()
    if len(accepted) != 1:
        raise RetrievalSearchError("database must contain exactly one accepted build")
    build = accepted[0]
    if build["build_id"] != contract["build_id"]:
        raise RetrievalSearchError("external contract build_id does not match database")
    if not (
        build["source_database_sha256_before"]
        == build["source_database_sha256_after"]
        == contract["base_database_sha256"]
    ):
        raise RetrievalSearchError(
            "external contract base database SHA does not match accepted build"
        )
    if build["contract_version"] != RETRIEVAL_CONTRACT_VERSION:
        raise RetrievalSearchError("accepted build contract version is unsupported")
    try:
        receipt_valid = (
            isinstance(build["receipt_sha256"], str)
            and build["finished_at"] is not None
            and build_receipt_sha256(build) == build["receipt_sha256"]
        )
    except (TypeError, ValueError):
        receipt_valid = False
    if not receipt_valid:
        raise RetrievalSearchError("accepted build receipt SHA-256 is invalid")

    model_rows = connection.execute(
        "SELECT * FROM native_video_retrieval_models"
    ).fetchall()
    build_rows = connection.execute(
        "SELECT build_id FROM native_video_retrieval_builds"
    ).fetchall()
    if len(model_rows) != 1 or len(build_rows) != 1:
        raise RetrievalSearchError("database contains an extra model or build row")
    model = model_rows[0]
    if model["model_key"] != build["model_key"]:
        raise RetrievalSearchError("accepted build model_key is inconsistent")
    try:
        model_contract = freeze_model_contract(
            strict_json_object(
                model["contract_json"],
                label="database model contract_json",
            )
        )
    except (TypeError, ValueError) as exc:
        raise RetrievalSearchError("database model contract is invalid") from exc
    if external_model_document(model_contract) != contract["model"]:
        raise RetrievalSearchError("external model contract does not match database")
    if build["model_contract_sha256"] != model_contract["contract_sha256"]:
        raise RetrievalSearchError("accepted build/model contract SHA mismatch")
    if str(model_contract["model_id"]) == "test/fake-visual-text" or str(
        model_contract["model_revision"]
    ) == "contract-tests-only":
        raise RetrievalSearchError("fake-vector model contract is forbidden")

    try:
        validation = strict_json_object(
            build["validation_json"],
            label="accepted build validation_json",
        )
    except (TypeError, ValueError) as exc:
        raise RetrievalSearchError("accepted build validation_json is invalid") from exc
    if not isinstance(validation, dict) or any(
        not validation_value_is_exact(validation.get(key), expected)
        for key, expected in FROZEN_VALIDATION_GATES.items()
    ):
        raise RetrievalSearchError("accepted build validation gates are incomplete")
    production_markers = {
        "accepted": True,
        "fake_vectors": False,
        "non_production": False,
        "pixel_replay_verified": True,
        "production_vectors": True,
        "structural_pass": True,
    }
    if any(
        validation.get(key) is not expected
        for key, expected in production_markers.items()
    ):
        raise RetrievalSearchError("accepted build lacks strict production pixel markers")
    audit = audit_retrieval_index(
        connection,
        contract=model_contract,
        build_id=str(build["build_id"]),
    )
    if not audit["valid"]:
        raise RetrievalSearchError(
            "retrieval database audit failed: " + "; ".join(audit["errors"][:10])
        )
    if not (
        int(build["expected_segment_count"]) == int(audit["expected_segment_count"])
        and int(build["embedded_segment_count"]) == int(audit["embedded_segment_count"])
        and int(build["failed_segment_count"]) == 0
    ):
        raise RetrievalSearchError("accepted build counts do not match current database")

    actual_parsed_outputs_sha256 = parsed_outputs_sha256(connection)
    if not (
        build["parsed_outputs_sha256_before"]
        == build["parsed_outputs_sha256_after"]
        == actual_parsed_outputs_sha256
    ):
        raise RetrievalSearchError(
            "accepted build parsed-output SHA does not match current database"
        )
    actual_model_run_count = int(
        connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
    )
    if not (
        int(build["model_run_count_before"])
        == int(build["model_run_count_after"])
        == actual_model_run_count
    ):
        raise RetrievalSearchError(
            "accepted build model-run count does not match current database"
        )
    actual_base_content_sha256 = base_content_sha256(connection)
    if not (
        build["base_content_sha256_before"]
        == build["base_content_sha256_after"]
        == actual_base_content_sha256
    ):
        raise RetrievalSearchError(
            "accepted build base content SHA does not match current database"
        )
    return build, model, model_contract


def _validate_encoder_identity(
    encoder: TextEmbeddingEncoder,
    expected_model_contract: Mapping[str, Any],
) -> None:
    if not isinstance(encoder, TextEmbeddingEncoder):
        raise RetrievalSearchError("encoder does not implement the text encoder protocol")
    try:
        actual = freeze_model_contract(encoder.model_contract)
    except (TypeError, ValueError) as exc:
        raise RetrievalSearchError("encoder model contract is invalid") from exc
    if actual != dict(expected_model_contract):
        raise RetrievalSearchError("encoder model contract does not match database")


def _candidate_rows(
    connection: sqlite3.Connection,
    *,
    model_key: str,
    build_id: str,
) -> list[sqlite3.Row]:
    rows = connection.execute(
        """
        SELECT e.clip_id,e.attempt_id,e.segment_index,
               e.vector_blob,e.vector_sha256
        FROM native_video_segment_embeddings AS e
        JOIN native_video_editing_segments AS segment
          ON segment.clip_id=e.clip_id
         AND segment.attempt_id=e.attempt_id
         AND segment.segment_index=e.segment_index
        JOIN native_video_editing_indexes AS idx
          ON idx.clip_id=e.clip_id
         AND idx.attempt_id=e.attempt_id
        WHERE e.model_key=?
          AND e.build_id=?
          AND idx.is_current=1
          AND idx.editing_status!='technical_failure'
        ORDER BY e.clip_id,e.attempt_id,e.segment_index
        """,
        (model_key, build_id),
    ).fetchall()
    if not rows:
        raise RetrievalSearchError("accepted retrieval build has no searchable segments")
    return rows


def search_retrieval_index_readonly(
    database: str | Path,
    *,
    contract: str | Path | Mapping[str, Any],
    encoder: TextEmbeddingEncoder,
    query: str,
    top_k: int = 10,
) -> dict[str, Any]:
    """Search an accepted build without changing one byte or creating sidecars."""

    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= MAX_TOP_K:
        raise RetrievalSearchError(f"top_k must be in [1,{MAX_TOP_K}]")
    path = Path(database).expanduser().resolve(strict=True)
    if not path.is_file():
        raise RetrievalSearchError("database path must be a regular file")
    _require_no_sidecars(path, label="database")
    before_size = path.stat().st_size
    before_sha = sha256_file(path)
    external_contract = _load_contract(contract)
    connection: sqlite3.Connection | None = None
    result: dict[str, Any] | None = None
    try:
        connection = _open_immutable(path)
        build, _model, model_contract = _accepted_build_and_model(
            connection,
            external_contract,
        )
        _validate_encoder_identity(encoder, model_contract)
        dimension = int(model_contract["embedding_dim"])
        query_vector = _normalized_query_vector(
            encoder,
            query,
            embedding_dim=dimension,
        )
        scored: list[dict[str, Any]] = []
        for row in _candidate_rows(
            connection,
            model_key=str(model_contract["model_key"]),
            build_id=str(build["build_id"]),
        ):
            blob = bytes(row["vector_blob"])
            vector_errors = validate_vector_blob(
                blob,
                embedding_dim=dimension,
                expected_sha256=str(row["vector_sha256"]),
            )
            if vector_errors:
                identity = (
                    f"{row['clip_id']}:{row['attempt_id']}:{row['segment_index']}"
                )
                raise RetrievalSearchError(
                    f"{identity}: " + "; ".join(vector_errors)
                )
            stored = np.asarray(decode_float16_le(blob), dtype=np.float32)
            stored_norm = float(np.linalg.norm(stored.astype(np.float64)))
            denominator = float(np.linalg.norm(query_vector.astype(np.float64))) * stored_norm
            if not math.isfinite(denominator) or denominator <= 0.0:
                raise RetrievalSearchError("stored vector has an invalid cosine norm")
            similarity = float(
                np.dot(query_vector.astype(np.float64), stored.astype(np.float64))
                / denominator
            )
            if not math.isfinite(similarity):
                raise RetrievalSearchError("cosine similarity is not finite")
            similarity = min(1.0, max(-1.0, similarity))
            scored.append(
                {
                    "clip_id": str(row["clip_id"]),
                    "attempt_id": str(row["attempt_id"]),
                    "segment_index": int(row["segment_index"]),
                    "similarity": similarity,
                }
            )
        scored.sort(
            key=lambda row: (
                -float(row["similarity"]),
                row["clip_id"],
                row["attempt_id"],
                int(row["segment_index"]),
            )
        )
        ranked = [
            {"rank": index, **row}
            for index, row in enumerate(scored[:top_k], start=1)
        ]
        result = {
            "artifact": "NATIVE_VIDEO_RETRIEVAL_V1_READONLY_SEARCH",
            "format": RETRIEVAL_CONTRACT_VERSION,
            "build_id": str(build["build_id"]),
            "model_key": str(model_contract["model_key"]),
            "query_text_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
            "database_sha256_before": before_sha,
            "database_sha256_after": before_sha,
            "result_count": len(ranked),
            "results": ranked,
        }
    finally:
        if connection is not None:
            connection.close()
        _require_no_sidecars(path, label="database after query")
        after_size = path.stat().st_size
        after_sha = sha256_file(path)
        if before_size != after_size or before_sha != after_sha:
            raise RetrievalSearchError("read-only search changed the database")
    assert result is not None
    result["database_sha256_after"] = after_sha
    return result


def _load_local_encoder(args: argparse.Namespace, contract: Mapping[str, Any]) -> Any:
    try:
        from scripts.native_video_retrieval_encoder import (
            LocalTransformersVisionTextEncoder,
        )
    except ModuleNotFoundError:
        from native_video_retrieval_encoder import LocalTransformersVisionTextEncoder

    return LocalTransformersVisionTextEncoder.from_bundle_lock(
        args.model_bundle_lock,
        device=args.device,
        dtype=args.dtype,
        expected_model_contract={
            key: contract["model"][key]
            for key in (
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
        },
        expected_bundle_sha256=args.expected_bundle_sha256,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--model-bundle-lock", type=Path, required=True)
    parser.add_argument("--expected-bundle-sha256", required=True)
    parser.add_argument("--device", choices=("cuda", "cpu", "mps"), required=True)
    parser.add_argument("--dtype", choices=("float32", "float16", "bfloat16"))
    parser.add_argument("--query", required=True)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()

    database = args.database.expanduser().resolve()
    if args.output_json:
        output = args.output_json.expanduser().resolve()
        contract_path = args.contract.expanduser().resolve()
        bundle_lock = args.model_bundle_lock.expanduser().resolve()
        try:
            _validate_cli_output_path(
                output,
                database=database,
                protected_files=(contract_path, bundle_lock),
                model_bundle_lock=bundle_lock,
            )
        except RetrievalSearchError as exc:
            parser.error(str(exc))
    try:
        external_contract = load_retrieval_contract_document(args.contract)
        encoder = _load_local_encoder(args, external_contract)
        try:
            result = search_retrieval_index_readonly(
                database,
                contract=external_contract,
                encoder=encoder,
                query=args.query,
                top_k=args.top_k,
            )
        finally:
            close = getattr(encoder, "close", None)
            if callable(close):
                close()
        rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output_json:
            _write_text_exclusive(output, rendered)
        else:
            sys.stdout.write(rendered)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
