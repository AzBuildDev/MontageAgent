#!/usr/bin/env python3
"""Read-only natural-language vector search for the Retrieval v2 contract.

The production path is deliberately narrower than the generic encoder API:
it accepts only the checksum-bound SigLIP2 contract and verifies the exact
local bundle before loading any Transformers runtime.  The ``encoder``
argument is a test-only injection seam for numerical tests; it never makes a
synthetic fixture production-ready.

This module only performs recall.  It does not write SQLite, slots, editing
decisions, Resolve state, or media.  MMR and other diversity policies are not
implemented because Retrieval v2 does not define them.
"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
import sys
from typing import Any, Iterator, Mapping, Protocol, Sequence, runtime_checkable
import uuid

import numpy as np

try:
    from scripts.native_video_retrieval_encoder import (
        MODEL_CONTRACT_FIELDS,
        RetrievalEncoderError,
        model_contract_payload,
        normalize_query_embedding_float32,
    )
    from scripts.native_video_retrieval_processor import (
        SIGLIP2_BUNDLE_SHA256,
        SIGLIP2_EMBEDDING_DIM,
        SIGLIP2_MODEL_ID,
        SIGLIP2_MODEL_REVISION,
        SIGLIP2_PROCESSOR_PATHS,
        SIGLIP2_PROCESSOR_SHA256,
    )
    from scripts.native_video_retrieval_v2 import (
        RetrievalV2ContractError,
        RetrievalV2DeliveryError,
        FLOAT16_L2_NORM_TOLERANCE,
        external_model_document,
        load_retrieval_v2_contract,
        sha256_file,
        validate_retrieval_v2_contract_document,
        validate_retrieval_v2_database_readonly,
    )
except ModuleNotFoundError:  # Direct ``python scripts/search_...py``.
    from native_video_retrieval_encoder import (
        MODEL_CONTRACT_FIELDS,
        RetrievalEncoderError,
        model_contract_payload,
        normalize_query_embedding_float32,
    )
    from native_video_retrieval_processor import (
        SIGLIP2_BUNDLE_SHA256,
        SIGLIP2_EMBEDDING_DIM,
        SIGLIP2_MODEL_ID,
        SIGLIP2_MODEL_REVISION,
        SIGLIP2_PROCESSOR_PATHS,
        SIGLIP2_PROCESSOR_SHA256,
    )
    from native_video_retrieval_v2 import (
        RetrievalV2ContractError,
        RetrievalV2DeliveryError,
        FLOAT16_L2_NORM_TOLERANCE,
        external_model_document,
        load_retrieval_v2_contract,
        sha256_file,
        validate_retrieval_v2_contract_document,
        validate_retrieval_v2_database_readonly,
    )


SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
MAX_TOP_K = 1000
SEARCH_ARTIFACT = "NATIVE_VIDEO_RETRIEVAL_V2_READONLY_SEARCH"


try:
    from scripts.retrieval_v2_semantic_readback import RetrievalV2SearchError, _open_immutable, _segment_conflicts
except ModuleNotFoundError:
    from retrieval_v2_semantic_readback import RetrievalV2SearchError, _open_immutable, _segment_conflicts


# Compatibility spelling for callers that used the Windows v1 search entry.
RetrievalSearchError = RetrievalV2SearchError


@runtime_checkable
class TextEmbeddingEncoder(Protocol):
    """The deliberately small test seam used by numerical search tests."""

    model_contract: Mapping[str, Any]

    def encode_text(self, text: str) -> Sequence[float]: ...


def _is_regular_file(path: Path, *, label: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise RetrievalV2SearchError(f"{label} must be a regular file")


def _require_no_sidecars(path: Path, *, label: str) -> None:
    present = [
        str(Path(str(path) + suffix))
        for suffix in SQLITE_SIDECAR_SUFFIXES
        if Path(str(path) + suffix).exists()
        or Path(str(path) + suffix).is_symlink()
    ]
    if present:
        raise RetrievalV2SearchError(
            f"{label} must have no SQLite sidecars: {', '.join(present)}"
        )


def _resolve_database(path_value: str | Path) -> Path:
    supplied = Path(path_value).expanduser()
    if supplied.is_symlink():
        raise RetrievalV2SearchError("v2 database must not be a symlink")
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as exc:
        raise RetrievalV2SearchError("v2 database path does not exist") from exc
    _is_regular_file(resolved, label="v2 database")
    _require_no_sidecars(resolved, label="v2 database")
    return resolved



def _load_external_contract(
    contract: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    try:
        if isinstance(contract, Mapping):
            return validate_retrieval_v2_contract_document(contract)
        return load_retrieval_v2_contract(contract)
    except (RetrievalV2ContractError, OSError, TypeError, ValueError) as exc:
        if isinstance(exc, RetrievalV2ContractError):
            raise RetrievalV2SearchError(str(exc)) from exc
        raise RetrievalV2SearchError("external v2 contract could not be loaded") from exc


def _approved_siglip2_model_document() -> dict[str, Any]:
    return external_model_document(
        {
            "model_id": SIGLIP2_MODEL_ID,
            "model_revision": SIGLIP2_MODEL_REVISION,
            "processor_sha256": SIGLIP2_PROCESSOR_SHA256,
            "embedding_dim": SIGLIP2_EMBEDDING_DIM,
            "dtype": "float16-le",
            "pooling": "frame_l2_mean_then_l2",
            "l2_normalized": True,
            "language_profile": "zh-en",
            "similarity": "cosine",
        }
    )


def _require_exact_siglip2_contract(external: Mapping[str, Any]) -> None:
    """Apply the production-only model gate after broad v2 validation."""

    if external.get("model") != _approved_siglip2_model_document():
        raise RetrievalV2SearchError(
            "production v2 search requires the exact approved SigLIP2 model contract"
        )


def _validate_fast_boundary(external: Mapping[str, Any]) -> None:
    capabilities = external["capabilities"]
    if external["review_mode"] == "fast":
        if (
            capabilities["index_status"] != "index_limited"
            or capabilities["auto_edit"] is not False
        ):
            raise RetrievalV2SearchError(
                "fast v2 search requires index_limited and auto_edit=false"
            )
        for segment in external["coverage"]["segments"]:
            if (
                segment["editing_status"] != "index_limited"
                or segment["auto_edit_eligible"] is not False
            ):
                raise RetrievalV2SearchError(
                    "fast v2 segment is not index_limited/auto_edit=false"
                )


def _validate_encoder_identity(
    encoder: TextEmbeddingEncoder,
    expected_model: Mapping[str, Any],
) -> None:
    if not isinstance(encoder, TextEmbeddingEncoder):
        raise RetrievalV2SearchError(
            "encoder does not implement the text encoder protocol"
        )
    try:
        actual = model_contract_payload(encoder.model_contract)
    except (TypeError, ValueError) as exc:
        raise RetrievalV2SearchError("encoder model contract is invalid") from exc
    expected = {field: expected_model[field] for field in MODEL_CONTRACT_FIELDS}
    if actual != expected:
        raise RetrievalV2SearchError(
            "encoder model contract does not match the v2 database contract"
        )


def _load_local_siglip2_encoder(
    lock_path_value: str | Path,
    expected_model: Mapping[str, Any],
    *,
    device: str,
    dtype: str | None,
    expected_bundle_sha256: str | None,
) -> TextEmbeddingEncoder:
    """Verify the exact SigLIP2 lock before touching Transformers.

    The shared public loader now performs the single exact SigLIP2 lock
    verification before runtime loading.  This entry independently checks the
    v2 contract and passes only the approved identity; a test seam is never an
    acceptance route here.
    """

    supplied = Path(lock_path_value).expanduser()
    if not supplied.name:
        raise RetrievalV2SearchError("model bundle lock path must name a file")
    approved_model = _approved_siglip2_model_document()
    if {
        field: expected_model[field] for field in MODEL_CONTRACT_FIELDS
    } != {
        field: approved_model[field] for field in MODEL_CONTRACT_FIELDS
    }:
        raise RetrievalV2SearchError(
            "production v2 search requires the exact approved SigLIP2 model contract"
        )
    if expected_bundle_sha256 not in (None, SIGLIP2_BUNDLE_SHA256):
        raise RetrievalV2SearchError(
            "expected bundle SHA-256 does not match approved SigLIP2"
        )
    try:
        from scripts.native_video_retrieval_encoder import (
            LocalTransformersVisionTextEncoder,
        )
    except ModuleNotFoundError:
        from native_video_retrieval_encoder import LocalTransformersVisionTextEncoder

    try:
        encoder = LocalTransformersVisionTextEncoder.from_bundle_lock(
            supplied,
            device=device,
            dtype=dtype,
            expected_model_contract=dict(expected_model),
            expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
            expected_bundle_sha256=SIGLIP2_BUNDLE_SHA256,
        )
    except Exception as exc:
        raise RetrievalV2SearchError(
            f"approved local SigLIP2 lock/encoder could not be loaded: {exc}"
        ) from exc
    return encoder


def _normalise_query(
    encoder: TextEmbeddingEncoder,
    query: str,
    *,
    embedding_dim: int,
) -> np.ndarray:
    if not isinstance(query, str) or not query.strip():
        raise RetrievalV2SearchError("query must contain non-whitespace text")
    try:
        raw = encoder.encode_text(query)
    except Exception as exc:
        raise RetrievalV2SearchError(f"text encoder rejected query: {exc}") from exc
    try:
        return normalize_query_embedding_float32(
            raw,
            expected_dim=embedding_dim,
        )
    except RetrievalEncoderError as exc:
        raise RetrievalV2SearchError(f"text encoder output is invalid: {exc}") from exc


def _decode_stored_vector(
    blob_value: Any,
    expected_sha256: Any,
    *,
    embedding_dim: int,
    identity: str,
) -> tuple[np.ndarray, float]:
    if isinstance(blob_value, memoryview):
        blob = blob_value.tobytes()
    elif isinstance(blob_value, bytes):
        blob = blob_value
    else:
        raise RetrievalV2SearchError(f"{identity}: vector BLOB is not bytes")
    if len(blob) != embedding_dim * 2:
        raise RetrievalV2SearchError(
            f"{identity}: vector BLOB length does not match embedding_dim"
        )
    if expected_sha256 != hashlib.sha256(blob).hexdigest():
        raise RetrievalV2SearchError(f"{identity}: vector BLOB SHA-256 mismatch")
    try:
        values = np.asarray(
            struct.unpack(f"<{embedding_dim}e", blob),
            dtype=np.float32,
        )
    except struct.error as exc:
        raise RetrievalV2SearchError(
            f"{identity}: vector BLOB is not float16-le"
        ) from exc
    if not np.isfinite(values).all():
        raise RetrievalV2SearchError(f"{identity}: vector contains NaN or Inf")
    values64 = values.astype(np.float64, copy=False)
    norm = float(np.sqrt(np.dot(values64, values64)))
    if not math.isfinite(norm) or norm <= 0.0:
        raise RetrievalV2SearchError(f"{identity}: vector norm is invalid")
    if not (
        1.0 - FLOAT16_L2_NORM_TOLERANCE
        <= norm
        <= 1.0 + FLOAT16_L2_NORM_TOLERANCE
    ):
        raise RetrievalV2SearchError(
            f"{identity}: vector L2 norm is outside bounds: {norm}"
        )
    return values, norm


def _candidate_rows(
    connection: sqlite3.Connection,
    *,
    model_key: str,
    build_id: str,
) -> Iterator[sqlite3.Row]:
    try:
        return connection.execute(
            """
            SELECT
                e.clip_id,
                e.attempt_id,
                e.segment_index,
                e.model_key,
                e.build_id,
                e.source_sha256,
                e.sample_plan_sha256,
                e.sample_count,
                e.vector_blob,
                e.vector_sha256,
                segment.start_seconds,
                segment.end_seconds,
                idx.source_sha256 AS index_source_sha256,
                idx.editing_status,
                idx.semantic_status,
                attempt.relative_path,
                attempt.source_duration
            FROM native_video_segment_embeddings AS e
            JOIN native_video_editing_segments AS segment
              ON segment.clip_id=e.clip_id
             AND segment.attempt_id=e.attempt_id
             AND segment.segment_index=e.segment_index
            JOIN native_video_editing_indexes AS idx
              ON idx.clip_id=e.clip_id
             AND idx.attempt_id=e.attempt_id
            JOIN native_video_attempts AS attempt
              ON attempt.clip_id=e.clip_id
             AND attempt.attempt_id=e.attempt_id
            WHERE e.model_key=?
              AND e.build_id=?
              AND idx.is_current=1
              AND idx.editing_status!='technical_failure'
            """,
            (model_key, build_id),
        )
    except sqlite3.Error as exc:
        raise RetrievalV2SearchError("v2 candidate query failed") from exc



def _finite_seconds(value: Any, *, label: str, minimum: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise RetrievalV2SearchError(f"{label} is not a number") from exc
    if not math.isfinite(result) or (minimum is not None and result < minimum):
        raise RetrievalV2SearchError(f"{label} is not finite or is out of range")
    return result


def _identity_metadata(
    external: Mapping[str, Any],
    database_result: Mapping[str, Any],
    database: Path,
    *,
    production_ready: bool,
    test_only: bool,
    build_row: sqlite3.Row | None = None,
) -> dict[str, Any]:
    build_source: Mapping[str, Any] = (
        build_row if build_row is not None else external["build"]
    )
    if build_row is None:
        model_contract_sha256 = str(external["model"]["contract_sha256"])
    else:
        model_contract_sha256 = str(build_source["model_contract_sha256"])
    build = {
        "build_id": str(external["build_id"]),
        "status": str(build_source["status"]),
        "model_contract_sha256": model_contract_sha256,
        "expected_segment_count": int(build_source["expected_segment_count"]),
        "embedded_segment_count": int(build_source["embedded_segment_count"]),
        "failed_segment_count": int(build_source["failed_segment_count"]),
    }
    if build_row is not None:
        build["receipt_sha256"] = str(build_row["receipt_sha256"])
    identity = {
        "model": dict(external["model"]),
        "model_key": str(external["model"]["model_key"]),
        "contract": {
            "schema_version": int(external["schema_version"]),
            "format": str(external["format"]),
            "retrieval_contract_sha256": str(
                external["retrieval_contract_sha256"]
            ),
        },
        "contract_sha256": str(external["retrieval_contract_sha256"]),
        "retrieval_contract_sha256": str(external["retrieval_contract_sha256"]),
        "database": {
            "path": str(database),
            "file": str(external["database_file"]),
            "sha256": str(database_result["database_sha256"]),
            "base_database_sha256": str(external["base_database_sha256"]),
        },
        "database_sha256": str(database_result["database_sha256"]),
        "database_file": str(external["database_file"]),
        "build": build,
        "build_id": str(external["build_id"]),
        "review_mode": str(external["review_mode"]),
        "index_status": str(external["capabilities"]["index_status"]),
        "producer_auto_edit": bool(external["capabilities"]["auto_edit"]),
        "producer_auto_edit_eligible": bool(external["capabilities"]["auto_edit"]),
        "test_only": test_only,
        "recall_only": True,
        "editing_authorized": False,
        "auto_edit": False,
        "production_ready": production_ready,
    }
    if build_row is not None:
        identity["build_receipt_sha256"] = str(build_row["receipt_sha256"])
    return identity


def _candidate_source_fields(row: Mapping[str, Any]) -> tuple[float, float, float, str]:
    """Check every source, including candidates that will not enter top-k."""
    start = _finite_seconds(row["start_seconds"], label="source start_seconds", minimum=0.0)
    end = _finite_seconds(row["end_seconds"], label="source end_seconds", minimum=0.0)
    if end < start:
        raise RetrievalV2SearchError("source end_seconds precedes start_seconds")
    source_duration = _finite_seconds(
        row["source_duration"],
        label="source_duration",
        minimum=0.0,
    )
    if end > source_duration + 1e-6:
        raise RetrievalV2SearchError("source segment extends beyond source duration")
    relative_path = str(row["relative_path"])
    if not relative_path:
        raise RetrievalV2SearchError("source relative_path is empty")
    if row["source_sha256"] != row["index_source_sha256"]:
        raise RetrievalV2SearchError("candidate source SHA does not match current index")
    return start, end, source_duration, relative_path


def _result_row(
    row: sqlite3.Row,
    *,
    similarity: float,
    coverage_segment: Mapping[str, Any],
    identity: Mapping[str, Any],
    conflicts: list[dict[str, Any]],
) -> dict[str, Any]:
    start, end, source_duration, relative_path = _candidate_source_fields(row)
    # The delivery validator reconstructs and checks status per segment.
    # The joined index row is a clip aggregate and can legitimately differ.

    producer_status = {
        "review_mode": identity["review_mode"],
        "semantic_status": str(coverage_segment["semantic_status"]),
        "editing_status": str(coverage_segment["editing_status"]),
        "auto_edit_eligible": bool(coverage_segment["auto_edit_eligible"]),
        "conflict_count": int(coverage_segment["conflict_count"]),
        "adjudication_reasons": list(coverage_segment["adjudication_reasons"]),
        "index_status": (
            "index_limited"
            if coverage_segment["editing_status"] == "index_limited"
            else "index_ready"
        ),
    }
    source = {
        "relative_path": relative_path,
        "source_sha256": str(row["source_sha256"]),
        "start_seconds": start,
        "end_seconds": end,
        "duration_seconds": end - start,
        "source_duration_seconds": source_duration,
        "sample_plan_sha256": str(row["sample_plan_sha256"]),
        "sample_count": int(row["sample_count"]),
    }
    contract = dict(identity["contract"])
    database = dict(identity["database"])
    build = dict(identity["build"])
    return {
        "rank": 0,
        "clip_id": str(row["clip_id"]),
        "attempt_id": str(row["attempt_id"]),
        "segment_index": int(row["segment_index"]),
        "similarity": float(similarity),
        "source": source,
        "source_time": {
            "start_seconds": start,
            "end_seconds": end,
        },
        "source_range": {
            "start_seconds": start,
            "end_seconds": end,
        },
        "start_seconds": start,
        "end_seconds": end,
        "model": dict(identity["model"]),
        "model_key": str(identity["model_key"]),
        "contract": contract,
        "contract_sha256": str(identity["contract_sha256"]),
        "retrieval_contract_sha256": str(identity["retrieval_contract_sha256"]),
        "database": database,
        "database_sha256": str(identity["database_sha256"]),
        "database_file": str(identity["database_file"]),
        "build": build,
        "build_id": str(identity["build_id"]),
        "build_receipt_sha256": identity.get("build_receipt_sha256"),
        "review_mode": str(identity["review_mode"]),
        "index_status": str(identity["index_status"]),
        "producer_status": producer_status,
        "conflict_count": producer_status["conflict_count"],
        "adjudication_reasons": producer_status["adjudication_reasons"],
        "conflicts": conflicts,
        "semantic_status": producer_status["semantic_status"],
        "editing_status": producer_status["editing_status"],
        "producer_auto_edit_eligible": producer_status["auto_edit_eligible"],
        "producer_auto_edit": bool(identity["producer_auto_edit"]),
        "recall_only": True,
        "editing_authorized": False,
        "auto_edit": False,
        "production_ready": bool(identity["production_ready"]),
        "test_only": bool(identity["test_only"]),
    }


def _scored_candidates(
    rows: Iterator[sqlite3.Row],
    query_vector: np.ndarray,
    coverage: dict[tuple[str, str, int], Mapping[str, Any]],
    *,
    embedding_dim: int,
) -> Iterator[tuple[tuple[float, str, str, int], sqlite3.Row, Mapping[str, Any]]]:
    """Consume a private coverage map, retaining no vectors from earlier rows."""
    query64 = query_vector.astype(np.float64, copy=False)
    query_norm = float(np.sqrt(np.dot(query64, query64)))
    if not math.isfinite(query_norm) or query_norm <= 0.0:
        raise RetrievalV2SearchError("query vector norm is invalid")
    for row in rows:
        key = (str(row["clip_id"]), str(row["attempt_id"]), int(row["segment_index"]))
        segment = coverage.pop(key, None)
        if segment is None:
            raise RetrievalV2SearchError("search candidates do not exactly match validated v2 coverage")
        _candidate_source_fields(row)
        stored, stored_norm = _decode_stored_vector(
            row["vector_blob"], row["vector_sha256"], embedding_dim=embedding_dim,
            identity=":".join((key[0], key[1], str(key[2]))),
        )
        stored64 = stored.astype(np.float64, copy=False)
        similarity = float(np.dot(query64, stored64) / (query_norm * stored_norm))
        if not math.isfinite(similarity):
            raise RetrievalV2SearchError(":".join(map(str, key)) + ": cosine similarity is not finite")
        similarity = min(1.0, max(-1.0, similarity))
        yield (-similarity, *key), row, segment
    if coverage:
        raise RetrievalV2SearchError("search candidates do not exactly match validated v2 coverage")


def _validate_conflict_indices(connection: sqlite3.Connection) -> None:
    # Frozen coverage already checks every current conflict's kind/field/detail
    # and count. Preserve index conversion and the nonnegative check for
    # non-winners too, without an N+1 detail query or result expansion.
    rows = connection.execute("""
        SELECT conflict.conflict_index
        FROM native_video_conflicts AS conflict
        JOIN native_video_chunks AS chunk
          ON chunk.clip_id=conflict.clip_id AND chunk.attempt_id=conflict.attempt_id
         AND chunk.chunk_id=conflict.chunk_id
        JOIN native_video_editing_segments AS segment
          ON segment.clip_id=chunk.clip_id AND segment.attempt_id=chunk.attempt_id
         AND segment.segment_index=chunk.chunk_index
        JOIN native_video_editing_indexes AS idx
          ON idx.clip_id=segment.clip_id AND idx.attempt_id=segment.attempt_id
        WHERE idx.is_current=1 AND idx.editing_status!='technical_failure'
          AND conflict.kind IN ('hard','soft')
        """)
    for row in rows:
        try:
            index = int(row[0])
        except (TypeError, ValueError, OverflowError) as exc:
            raise RetrievalV2SearchError("v2 persisted conflict detail is invalid") from exc
        if index < 0:
            raise RetrievalV2SearchError("v2 persisted conflict detail is invalid")


def _top_candidates(
    rows: Iterator[sqlite3.Row],
    query_vector: np.ndarray,
    coverage: dict[tuple[str, str, int], Mapping[str, Any]],
    *,
    embedding_dim: int,
    top_k: int,
) -> list[tuple[tuple[float, str, str, int], sqlite3.Row, Mapping[str, Any]]]:
    return heapq.nsmallest(top_k, _scored_candidates(
        rows, query_vector, coverage, embedding_dim=embedding_dim,
    ), key=lambda candidate: candidate[0])


def _validate_top_k(top_k: int) -> None:
    if (
        isinstance(top_k, bool)
        or not isinstance(top_k, int)
        or not 1 <= top_k <= MAX_TOP_K
    ):
        raise RetrievalV2SearchError(f"top_k must be in [1,{MAX_TOP_K}]")


def search_retrieval_v2_readonly(
    database: str | Path,
    *,
    contract: str | Path | Mapping[str, Any],
    query: str,
    top_k: int = 10,
    encoder: TextEmbeddingEncoder | None = None,
    model_bundle_lock: str | Path | None = None,
    device: str = "cpu",
    dtype: str | None = None,
    expected_bundle_sha256: str | None = SIGLIP2_BUNDLE_SHA256,
) -> dict[str, Any]:
    """Search one accepted v2 database without writing any input bytes.

    Production calls omit ``encoder`` and provide ``model_bundle_lock``.  In
    that path the contract must be exact SigLIP2 and the local bundle is
    verified before the query is encoded.  Supplying ``encoder`` is an
    explicit synthetic-test seam and is marked ``production_ready=false``.
    """

    _validate_top_k(top_k)
    if encoder is not None and model_bundle_lock is not None:
        raise RetrievalV2SearchError(
            "provide either a test encoder or a local model bundle, not both"
        )
    if encoder is None and model_bundle_lock is None:
        raise RetrievalV2SearchError(
            "production v2 search requires an exact local SigLIP2 bundle lock"
        )

    path = _resolve_database(database)
    external = _load_external_contract(contract)
    try:
        if encoder is not None:
            # This is the only path allowed to use the v2 validator's explicit
            # synthetic-fixture seam.  Production calls omit this keyword and
            # therefore retain the exact SigLIP2 validator gate.
            database_result = validate_retrieval_v2_database_readonly(
                path,
                contract=external,
                test_only_allow_synthetic_fixture=True,
            )
        else:
            database_result = validate_retrieval_v2_database_readonly(
                path,
                contract=external,
            )
    except RetrievalV2SearchError:
        raise
    except (RetrievalV2DeliveryError, RetrievalV2ContractError, OSError, ValueError) as exc:
        raise RetrievalV2SearchError(str(exc)) from exc
    _validate_fast_boundary(external)
    # The validator has already checked the file hash before and after its
    # immutable inspection.  Reuse that accepted hash as the search baseline;
    # only the final post-search hash below is an additional full pass.
    try:
        before_size = path.stat().st_size
        before_sha = str(database_result["database_sha256"])
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise RetrievalV2SearchError(
            "validated v2 database identity is missing its file SHA"
        ) from exc

    owned_encoder = False
    active_encoder = encoder
    test_only = encoder is not None
    production_ready = False
    result: dict[str, Any] | None = None
    connection: sqlite3.Connection | None = None
    try:
        if active_encoder is None:
            _require_exact_siglip2_contract(external)
            expected_model = {
                field: external["model"][field] for field in MODEL_CONTRACT_FIELDS
            }
            active_encoder = _load_local_siglip2_encoder(
                model_bundle_lock,
                expected_model,
                device=device,
                dtype=dtype,
                expected_bundle_sha256=expected_bundle_sha256,
            )
            owned_encoder = True
            production_ready = True

        assert active_encoder is not None
        _validate_encoder_identity(active_encoder, external["model"])
        query_vector = _normalise_query(
            active_encoder,
            query,
            embedding_dim=int(external["model"]["embedding_dim"]),
        )

        coverage_by_identity = {
            (
                str(segment["clip_id"]),
                str(segment["attempt_id"]),
                int(segment["segment_index"]),
            ): segment
            for segment in external["coverage"]["segments"]
        }
        connection = _open_immutable(path)
        rows = _candidate_rows(
            connection,
            model_key=str(external["model"]["model_key"]),
            build_id=str(external["build_id"]),
        )
        build_row = connection.execute(
            "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
            (str(external["build_id"]),),
        ).fetchone()
        if build_row is None:
            raise RetrievalV2SearchError("validated v2 build row is missing")
        identity = _identity_metadata(
            external,
            database_result,
            path,
            production_ready=production_ready,
            test_only=test_only,
            build_row=build_row,
        )
        winners = _top_candidates(
            rows, query_vector, coverage_by_identity,
            embedding_dim=int(external["model"]["embedding_dim"]), top_k=top_k,
        )
        _validate_conflict_indices(connection)
        ranked: list[dict[str, Any]] = []
        for index, (key, row, coverage_segment) in enumerate(winners, start=1):
            conflicts = _segment_conflicts(
                connection,
                clip_id=key[1],
                attempt_id=key[2],
                segment_index=key[3],
                expected_count=int(coverage_segment["conflict_count"]),
            )
            item = _result_row(
                row, similarity=-key[0], coverage_segment=coverage_segment,
                identity=identity, conflicts=conflicts,
            )
            item["rank"] = index
            ranked.append(item)

        result = {
            "artifact": SEARCH_ARTIFACT,
            "format": str(external["format"]),
            "schema_version": int(external["schema_version"]),
            "query_text_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
            "result_count": len(ranked),
            "results": ranked,
            **identity,
        }
    finally:
        if connection is not None:
            connection.close()
        if owned_encoder and active_encoder is not None:
            close = getattr(active_encoder, "close", None)
            if callable(close):
                close()
        _require_no_sidecars(path, label="v2 database after search")
        after_size = path.stat().st_size
        after_sha = sha256_file(path)
        if (before_size, before_sha) != (after_size, after_sha):
            raise RetrievalV2SearchError("read-only v2 search changed the database")

    assert result is not None
    result["database_sha256_before"] = before_sha
    result["database_sha256_after"] = after_sha
    result["database"]["sha256_before"] = before_sha
    result["database"]["sha256_after"] = after_sha
    for item in result["results"]:
        item["database_sha256_before"] = before_sha
        item["database_sha256_after"] = after_sha
        item["database"]["sha256_before"] = before_sha
        item["database"]["sha256_after"] = after_sha
    return result


# Descriptive aliases for integrations that use the filename as the API name.
search_native_video_retrieval_v2 = search_retrieval_v2_readonly
search_native_video_retrieval_v2_readonly = search_retrieval_v2_readonly


def _same_file(first: Path, second: Path) -> bool:
    if first == second:
        return True
    if not first.exists() or not second.exists():
        return False
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _validate_output_path(
    output: Path,
    *,
    database: Path,
    contract: Path,
    bundle_lock: Path,
) -> None:
    protected = [database, contract, bundle_lock]
    protected.extend(
        Path(str(database) + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES
    )
    if any(_same_file(output, path) for path in protected):
        raise RetrievalV2SearchError("output JSON must differ from every input file")
    try:
        output.relative_to(bundle_lock.parent.resolve())
    except ValueError:
        pass
    else:
        raise RetrievalV2SearchError("output JSON must not be written inside model bundle")
    if output.exists() or output.is_symlink():
        raise RetrievalV2SearchError("output JSON already exists (no-clobber)")


def _write_text_exclusive(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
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
        raise RetrievalV2SearchError("output JSON publication left an unsafe hardlink")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--model-bundle-lock", type=Path, required=True)
    parser.add_argument(
        "--expected-bundle-sha256",
        default=SIGLIP2_BUNDLE_SHA256,
    )
    parser.add_argument("--device", choices=("cuda", "cpu", "mps"), default="cpu")
    parser.add_argument("--dtype", choices=("float32", "float16", "bfloat16"))
    parser.add_argument("--query", required=True)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--output-json", type=Path)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    database = args.database.expanduser().resolve()
    contract = args.contract.expanduser().resolve()
    bundle_lock = args.model_bundle_lock.expanduser().resolve()
    if args.output_json is not None:
        output = args.output_json.expanduser().resolve()
        try:
            _validate_output_path(
                output,
                database=database,
                contract=contract,
                bundle_lock=bundle_lock,
            )
        except RetrievalV2SearchError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    try:
        result = search_retrieval_v2_readonly(
            database,
            contract=contract,
            query=args.query,
            top_k=args.top_k,
            model_bundle_lock=bundle_lock,
            device=args.device,
            dtype=args.dtype,
            expected_bundle_sha256=args.expected_bundle_sha256,
        )
        rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output_json is None:
            sys.stdout.write(rendered)
        else:
            _write_text_exclusive(output, rendered)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
