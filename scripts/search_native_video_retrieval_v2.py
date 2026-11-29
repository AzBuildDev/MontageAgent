"""Read-only search and database validation for the Retrieval v2 delivery.

Retrieval v2 deliberately has a separate acceptance path from the frozen v1
search.  The SQLite tables and vector encoding are reused, but the external
contract and the role-coverage gate are v2-only.  This module never writes to
the database and refuses a v1 artifact or a v2 artifact whose mode/roles/model
identity no longer match the accepted v9-r2 source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping

import numpy as np

try:
    from scripts.build_native_video_retrieval_index import (
        FROZEN_VALIDATION_GATES,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from scripts.native_video_migrations import sha256_file
    from scripts.native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        base_content_sha256,
        build_receipt_sha256,
        decode_float16_le,
        freeze_model_contract,
        parsed_outputs_sha256,
        validate_vector_blob,
        verify_retrieval_schema,
    )
    from scripts.native_video_retrieval_documents import external_model_document
    from scripts.native_video_retrieval_v2 import (
        RETRIEVAL_V2_CONTRACT_VERSION,
        RetrievalV2ContractError,
        load_retrieval_v2_contract,
        strict_json_object,
        validate_retrieval_v2_contract_document,
    )
    from scripts.search_native_video_retrieval import (
        MAX_TOP_K,
        TextEmbeddingEncoder,
        RetrievalSearchError,
        _candidate_rows,
        _normalized_query_vector,
        _open_immutable,
        _require_no_sidecars,
        _validate_cli_output_path,
        _validate_encoder_identity,
        _write_text_exclusive,
    )
except ModuleNotFoundError:
    from build_native_video_retrieval_index import (
        FROZEN_VALIDATION_GATES,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from native_video_migrations import sha256_file
    from native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        base_content_sha256,
        build_receipt_sha256,
        decode_float16_le,
        freeze_model_contract,
        parsed_outputs_sha256,
        validate_vector_blob,
        verify_retrieval_schema,
    )
    from native_video_retrieval_documents import external_model_document
    from native_video_retrieval_v2 import (
        RETRIEVAL_V2_CONTRACT_VERSION,
        RetrievalV2ContractError,
        load_retrieval_v2_contract,
        strict_json_object,
        validate_retrieval_v2_contract_document,
    )
    from search_native_video_retrieval import (
        MAX_TOP_K,
        TextEmbeddingEncoder,
        RetrievalSearchError,
        _candidate_rows,
        _normalized_query_vector,
        _open_immutable,
        _require_no_sidecars,
        _validate_cli_output_path,
        _validate_encoder_identity,
        _write_text_exclusive,
    )


class RetrievalV2SearchError(RetrievalSearchError):
    """The v2 database, contract, encoder, or read-only invariant is invalid."""


V2_PRODUCTION_MARKERS = {
    "accepted": True,
    "v2_accepted": True,
    "fake_vectors": False,
    "non_production": False,
    "production_vectors": True,
    "pixel_replay_verified": True,
    "structural_pass": True,
    "frozen_retrieval_v1_compatible": False,
}


def _v2_build_and_model(
    connection: sqlite3.Connection,
    contract: Mapping[str, Any],
) -> tuple[sqlite3.Row, sqlite3.Row, dict[str, Any], dict[str, Any]]:
    """Validate all database-local v2 gates and return accepted rows."""

    try:
        external = validate_retrieval_v2_contract_document(contract)
    except (RetrievalV2ContractError, KeyError, TypeError, ValueError) as exc:
        raise RetrievalV2SearchError("Retrieval v2 external contract is invalid") from exc
    if external["format"] != RETRIEVAL_V2_CONTRACT_VERSION:
        raise RetrievalV2SearchError("database requires the Retrieval v2 contract")

    try:
        verify_retrieval_schema(connection)
    except Exception as exc:
        raise RetrievalV2SearchError(f"retrieval storage schema is invalid: {exc}") from exc
    accepted = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE status='accepted'"
    ).fetchall()
    all_builds = connection.execute("SELECT * FROM native_video_retrieval_builds").fetchall()
    if len(accepted) != 1 or len(all_builds) != 1:
        raise RetrievalV2SearchError(
            "v2 database must contain exactly one accepted build and no other build"
        )
    build = accepted[0]
    if str(build["contract_version"]) != RETRIEVAL_CONTRACT_VERSION:
        raise RetrievalV2SearchError(
            "accepted v2 storage row does not use the frozen retrieval storage marker"
        )
    if str(build["build_id"]) != str(external["build_id"]):
        raise RetrievalV2SearchError("external contract build_id does not match database")
    if not (
        str(build["source_database_sha256_before"])
        == str(build["source_database_sha256_after"])
        == str(external["base_database_sha256"])
    ):
        raise RetrievalV2SearchError("v2 base database SHA does not match accepted build")
    try:
        receipt_valid = (
            isinstance(build["receipt_sha256"], str)
            and build["finished_at"] is not None
            and build_receipt_sha256(build) == build["receipt_sha256"]
        )
    except (TypeError, ValueError):
        receipt_valid = False
    if not receipt_valid:
        raise RetrievalV2SearchError("accepted v2 build receipt SHA-256 is invalid")

    model_rows = connection.execute(
        "SELECT * FROM native_video_retrieval_models"
    ).fetchall()
    if len(model_rows) != 1:
        raise RetrievalV2SearchError("v2 database contains an extra or missing model row")
    model = model_rows[0]
    if str(model["model_key"]) != str(build["model_key"]):
        raise RetrievalV2SearchError("v2 build/model key is inconsistent")
    try:
        model_contract = freeze_model_contract(
            strict_json_object(model["contract_json"], label="v2 database model contract_json")
        )
    except (TypeError, ValueError) as exc:
        raise RetrievalV2SearchError("v2 database model contract is invalid") from exc
    if external_model_document(model_contract) != external["model"]:
        raise RetrievalV2SearchError("v2 external model contract does not match database")
    if str(build["model_contract_sha256"]) != str(model_contract["contract_sha256"]):
        raise RetrievalV2SearchError("v2 build/model contract SHA mismatch")
    if str(model_contract["model_id"]) == "test/fake-visual-text" or str(
        model_contract["model_revision"]
    ) == "contract-tests-only":
        raise RetrievalV2SearchError("fake-vector model contract is forbidden")

    try:
        validation = strict_json_object(
            build["validation_json"], label="accepted v2 build validation_json"
        )
    except (TypeError, ValueError) as exc:
        raise RetrievalV2SearchError("accepted v2 validation_json is invalid") from exc
    if any(
        validation_value_is_exact(validation.get(key), expected)
        is False
        for key, expected in V2_PRODUCTION_MARKERS.items()
    ):
        raise RetrievalV2SearchError("accepted v2 build lacks production markers")
    for key, expected in FROZEN_VALIDATION_GATES.items():
        if key in validation and not validation_value_is_exact(validation[key], expected):
            raise RetrievalV2SearchError(f"v2 frozen gate failed: {key}")

    audit = audit_retrieval_index(
        connection,
        contract=model_contract,
        build_id=str(build["build_id"]),
    )
    if not audit["valid"]:
        raise RetrievalV2SearchError(
            "v2 retrieval database audit failed: " + "; ".join(audit["errors"][:10])
        )
    if not (
        int(build["expected_segment_count"]) == int(audit["expected_segment_count"])
        and int(build["embedded_segment_count"]) == int(audit["embedded_segment_count"])
        and int(build["failed_segment_count"]) == 0
    ):
        raise RetrievalV2SearchError("v2 accepted build counts do not match current database")

    actual_runs = int(
        connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
    )
    actual_parsed = parsed_outputs_sha256(connection)
    actual_base = base_content_sha256(connection)
    if not (
        int(build["model_run_count_before"])
        == int(build["model_run_count_after"])
        == actual_runs
        and str(build["parsed_outputs_sha256_before"])
        == str(build["parsed_outputs_sha256_after"])
        == actual_parsed
        and str(build["base_content_sha256_before"])
        == str(build["base_content_sha256_after"])
        == actual_base
    ):
        raise RetrievalV2SearchError("v2 accepted build immutable content hashes do not match")

    # The role coverage is derived again from the immutable database.  This
    # catches a mode/role/model/revision mutation even when the external JSON
    # hash was recomputed by an attacker.
    try:
        from scripts.build_native_video_retrieval_v2 import collect_v2_coverage
    except ModuleNotFoundError:
        from build_native_video_retrieval_v2 import collect_v2_coverage
    try:
        actual_coverage, _segments = collect_v2_coverage(
            connection,
            review_mode=str(external["review_mode"]),
        )
    except Exception as exc:
        raise RetrievalV2SearchError(f"v2 role coverage cannot be recomputed: {exc}") from exc
    if actual_coverage != external["coverage"]:
        raise RetrievalV2SearchError("v2 external role coverage does not match database")
    build_metadata = external["build"]
    expected_build_values = {
        "status": "accepted",
        "source_database_sha256_before": str(build["source_database_sha256_before"]),
        "source_database_sha256_after": str(build["source_database_sha256_after"]),
        "base_content_sha256_before": str(build["base_content_sha256_before"]),
        "base_content_sha256_after": str(build["base_content_sha256_after"]),
        "model_run_count_before": int(build["model_run_count_before"]),
        "model_run_count_after": int(build["model_run_count_after"]),
        "parsed_outputs_sha256_before": str(build["parsed_outputs_sha256_before"]),
        "parsed_outputs_sha256_after": str(build["parsed_outputs_sha256_after"]),
        "expected_segment_count": int(build["expected_segment_count"]),
        "embedded_segment_count": int(build["embedded_segment_count"]),
        "failed_segment_count": int(build["failed_segment_count"]),
    }
    if any(build_metadata[key] != value for key, value in expected_build_values.items()):
        raise RetrievalV2SearchError("v2 external build metadata does not match database")
    return build, model, model_contract, actual_coverage


def validate_retrieval_v2_database_readonly(
    database: str | Path,
    *,
    contract: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    """Validate an accepted v2 database through an immutable SQLite handle."""

    try:
        external = (
            validate_retrieval_v2_contract_document(contract)
            if isinstance(contract, Mapping)
            else load_retrieval_v2_contract(contract)
        )
    except (RetrievalV2ContractError, OSError, TypeError, ValueError) as exc:
        raise RetrievalV2SearchError("Retrieval v2 external contract is invalid") from exc
    # Parse and validate the external contract before touching the database.
    # In particular, duplicate JSON keys must fail closed before even the
    # read-only hash/SQLite inspection can observe a candidate artifact.
    path = Path(database).expanduser().resolve(strict=True)
    if not path.is_file():
        raise RetrievalV2SearchError("v2 database path must be a regular file")
    _require_no_sidecars(path, label="v2 database")
    before_size = path.stat().st_size
    before_sha = sha256_file(path)
    if before_sha != external["database_sha256"]:
        raise RetrievalV2SearchError("v2 external contract database SHA does not match file")
    connection = _open_immutable(path)
    try:
        build, model, model_contract, coverage = _v2_build_and_model(connection, external)
        segment_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM native_video_segment_embeddings "
                "WHERE build_id=? AND model_key=?",
                (external["build_id"], model_contract["model_key"]),
            ).fetchone()[0]
        )
        video_count = int(
            connection.execute(
                "SELECT COUNT(DISTINCT a.relative_path) "
                "FROM native_video_segment_embeddings e "
                "JOIN native_video_attempts a ON a.attempt_id=e.attempt_id "
                "WHERE e.build_id=? AND e.model_key=?",
                (external["build_id"], model_contract["model_key"]),
            ).fetchone()[0]
        )
    finally:
        connection.close()
    _require_no_sidecars(path, label="v2 database after validation")
    after_size = path.stat().st_size
    after_sha = sha256_file(path)
    if (before_size, before_sha) != (after_size, after_sha):
        raise RetrievalV2SearchError("v2 read-only validation changed the database")
    return {
        "state": "ready",
        "format": RETRIEVAL_V2_CONTRACT_VERSION,
        "review_mode": str(external["review_mode"]),
        "index_status": str(external["capabilities"]["index_status"]),
        "auto_edit": bool(external["capabilities"]["auto_edit"]),
        "candidate_search": True,
        "frozen_retrieval_v1_compatible": False,
        "video_count": video_count,
        "segment_count": segment_count,
        "database_sha256": before_sha,
        "build_id": str(build["build_id"]),
        "model_id": str(model["model_id"]),
        "model_revision": str(model["model_revision"]),
        "language_profile": str(model_contract["language_profile"]),
        "coverage": coverage,
    }


def search_retrieval_v2_index_readonly(
    database: str | Path,
    *,
    contract: str | Path | Mapping[str, Any],
    encoder: TextEmbeddingEncoder,
    query: str,
    top_k: int = 10,
) -> dict[str, Any]:
    """Search v2 vectors without changing one byte or creating SQLite sidecars."""

    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= MAX_TOP_K:
        raise RetrievalV2SearchError(f"top_k must be in [1,{MAX_TOP_K}]")
    try:
        external = (
            validate_retrieval_v2_contract_document(contract)
            if isinstance(contract, Mapping)
            else load_retrieval_v2_contract(contract)
        )
    except (RetrievalV2ContractError, OSError, TypeError, ValueError) as exc:
        raise RetrievalV2SearchError("Retrieval v2 external contract is invalid") from exc
    # Keep the same strict-load-before-database-inspection ordering as the
    # validator entry point.  This is part of the v2 boundary contract.
    path = Path(database).expanduser().resolve(strict=True)
    if not path.is_file():
        raise RetrievalV2SearchError("v2 database path must be a regular file")
    _require_no_sidecars(path, label="v2 database")
    before_size = path.stat().st_size
    before_sha = sha256_file(path)
    if before_sha != external["database_sha256"]:
        raise RetrievalV2SearchError("v2 contract database SHA does not match file")
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_immutable(path)
        build, _model, model_contract, _coverage = _v2_build_and_model(connection, external)
        _validate_encoder_identity(encoder, model_contract)
        query_vector = _normalized_query_vector(
            encoder,
            query,
            embedding_dim=int(model_contract["embedding_dim"]),
        )
        scored: list[dict[str, Any]] = []
        for row in _candidate_rows(
            connection,
            model_key=str(model_contract["model_key"]),
            build_id=str(build["build_id"]),
        ):
            blob = bytes(row["vector_blob"])
            errors = validate_vector_blob(
                blob,
                embedding_dim=int(model_contract["embedding_dim"]),
                expected_sha256=str(row["vector_sha256"]),
            )
            if errors:
                identity = f"{row['clip_id']}:{row['attempt_id']}:{row['segment_index']}"
                raise RetrievalV2SearchError(f"{identity}: " + "; ".join(errors))
            stored = np.asarray(decode_float16_le(blob), dtype=np.float32)
            denominator = float(np.linalg.norm(query_vector.astype(np.float64))) * float(
                np.linalg.norm(stored.astype(np.float64))
            )
            if not math.isfinite(denominator) or denominator <= 0.0:
                raise RetrievalV2SearchError("stored vector has an invalid cosine norm")
            similarity = float(
                np.dot(query_vector.astype(np.float64), stored.astype(np.float64))
                / denominator
            )
            if not math.isfinite(similarity):
                raise RetrievalV2SearchError("cosine similarity is not finite")
            scored.append(
                {
                    "clip_id": str(row["clip_id"]),
                    "attempt_id": str(row["attempt_id"]),
                    "segment_index": int(row["segment_index"]),
                    "similarity": min(1.0, max(-1.0, similarity)),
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
        ranked = [{"rank": index, **row} for index, row in enumerate(scored[:top_k], 1)]
        result = {
            "artifact": "NATIVE_VIDEO_RETRIEVAL_V2_READONLY_SEARCH",
            "format": RETRIEVAL_V2_CONTRACT_VERSION,
            "review_mode": str(external["review_mode"]),
            "index_status": str(external["capabilities"]["index_status"]),
            "auto_edit": bool(external["capabilities"]["auto_edit"]),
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
        _require_no_sidecars(path, label="v2 database after query")
        after_size = path.stat().st_size
        after_sha = sha256_file(path)
        if (before_size, before_sha) != (after_size, after_sha):
            raise RetrievalV2SearchError("v2 read-only search changed the database")
    result["database_sha256_after"] = after_sha
    return result


def _load_local_encoder(args: argparse.Namespace, contract: Mapping[str, Any]) -> Any:
    try:
        from scripts.native_video_retrieval_encoder import LocalTransformersVisionTextEncoder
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
        try:
            _validate_cli_output_path(
                args.output_json.expanduser().resolve(),
                database=database,
                protected_files=(args.contract.expanduser().resolve(), args.model_bundle_lock.expanduser().resolve()),
                model_bundle_lock=args.model_bundle_lock.expanduser().resolve(),
            )
        except RetrievalSearchError as exc:
            parser.error(str(exc))
    try:
        external_contract = load_retrieval_v2_contract(args.contract)
        encoder = _load_local_encoder(args, external_contract)
        try:
            result = search_retrieval_v2_index_readonly(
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
            _write_text_exclusive(args.output_json.expanduser().resolve(), rendered)
        else:
            sys.stdout.write(rendered)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
