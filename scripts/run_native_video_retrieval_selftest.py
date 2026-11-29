"""Run real bilingual, read-only Retrieval v1 canaries and emit the frozen receipt."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

try:
    from scripts.native_video_migrations import sha256_file
    from scripts.native_video_retrieval_documents import (
        build_retrieval_selftest_document,
        load_retrieval_contract_document,
        read_json_object,
    )
    from scripts.search_native_video_retrieval import (
        MAX_TOP_K,
        RetrievalSearchError,
        TextEmbeddingEncoder,
        _load_local_encoder,
        _validate_cli_output_path,
        _write_text_exclusive,
        search_retrieval_index_readonly,
    )
except ModuleNotFoundError:
    from native_video_migrations import sha256_file
    from native_video_retrieval_documents import (
        build_retrieval_selftest_document,
        load_retrieval_contract_document,
        read_json_object,
    )
    from search_native_video_retrieval import (
        MAX_TOP_K,
        RetrievalSearchError,
        TextEmbeddingEncoder,
        _load_local_encoder,
        _validate_cli_output_path,
        _write_text_exclusive,
        search_retrieval_index_readonly,
    )


CANARY_FORMAT = "native-video-retrieval-canaries-1"
SAFE_INPUT_QUERY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class RetrievalSelftestError(RuntimeError):
    """A canary input or real read-only recall result is invalid."""


def _validate_segment(value: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "clip_id",
        "attempt_id",
        "segment_index",
    }:
        raise RetrievalSelftestError(f"{label} must be an exact segment identity")
    clip_id = value["clip_id"]
    attempt_id = value["attempt_id"]
    segment_index = value["segment_index"]
    if not isinstance(clip_id, str) or not clip_id:
        raise RetrievalSelftestError(f"{label}.clip_id must be non-empty")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise RetrievalSelftestError(f"{label}.attempt_id must be non-empty")
    if isinstance(segment_index, bool) or not isinstance(segment_index, int) or segment_index < 0:
        raise RetrievalSelftestError(
            f"{label}.segment_index must be non-negative"
        )
    return {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "segment_index": segment_index,
    }


def validate_canary_spec(value: Mapping[str, Any]) -> list[dict[str, Any]]:
    if set(value) != {"schema_version", "format", "cases"}:
        raise RetrievalSelftestError("canary spec root fields are not exact")
    if (
        isinstance(value["schema_version"], bool)
        or not isinstance(value["schema_version"], int)
        or value["schema_version"] != 1
        or value["format"] != CANARY_FORMAT
    ):
        raise RetrievalSelftestError("unsupported canary spec format")
    raw_cases = value["cases"]
    if not isinstance(raw_cases, list) or len(raw_cases) < 2:
        raise RetrievalSelftestError("canary spec requires at least two cases")
    output: list[dict[str, Any]] = []
    query_ids: set[str] = set()
    for index, raw in enumerate(raw_cases):
        if not isinstance(raw, dict) or set(raw) != {
            "query_id",
            "language",
            "query_text",
            "expected_segment",
            "top_k",
        }:
            raise RetrievalSelftestError(f"canary case {index} fields are not exact")
        query_id = raw["query_id"]
        if (
            not isinstance(query_id, str)
            or SAFE_INPUT_QUERY_ID_RE.fullmatch(query_id) is None
            or query_id in query_ids
        ):
            raise RetrievalSelftestError(
                "canary query_id must be a unique, safe ASCII identifier"
            )
        query_ids.add(query_id)
        language = raw["language"]
        if language not in {"zh", "en"}:
            raise RetrievalSelftestError("canary language must be zh or en")
        query_text = raw["query_text"]
        if not isinstance(query_text, str) or not query_text.strip():
            raise RetrievalSelftestError("canary query_text must be non-whitespace")
        top_k = raw["top_k"]
        if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= MAX_TOP_K:
            raise RetrievalSelftestError(f"canary top_k must be in [1,{MAX_TOP_K}]")
        output.append(
            {
                "query_id": query_id,
                "language": language,
                "query_text": query_text,
                "expected_segment": _validate_segment(
                    raw["expected_segment"],
                    label=f"cases[{index}].expected_segment",
                ),
                "top_k": top_k,
            }
        )
    if {item["language"] for item in output} != {"zh", "en"}:
        raise RetrievalSelftestError("canary spec must cover exactly Chinese and English")
    targets = {
        language: {
            (
                str(item["expected_segment"]["clip_id"]),
                str(item["expected_segment"]["attempt_id"]),
                int(item["expected_segment"]["segment_index"]),
            )
            for item in output
            if item["language"] == language
        }
        for language in ("zh", "en")
    }
    if not targets["zh"].intersection(targets["en"]):
        raise RetrievalSelftestError(
            "Chinese and English canaries must target the same known segment"
        )
    return output


def load_canary_spec(path: str | Path) -> list[dict[str, Any]]:
    try:
        payload = read_json_object(path, label="canary spec")
    except (OSError, ValueError) as exc:
        raise RetrievalSelftestError("canary spec is not valid JSON") from exc
    return validate_canary_spec(payload)


def _identity(row: Mapping[str, Any]) -> tuple[str, str, int]:
    return (
        str(row["clip_id"]),
        str(row["attempt_id"]),
        int(row["segment_index"]),
    )


def run_retrieval_selftest_readonly(
    database: str | Path,
    *,
    contract: str | Path | Mapping[str, Any],
    encoder: TextEmbeddingEncoder,
    canaries: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    path = Path(database).expanduser().resolve(strict=True)
    if isinstance(canaries, Mapping):
        cases = validate_canary_spec(canaries)
    else:
        cases = [dict(item) for item in canaries]
        cases = validate_canary_spec(
            {"schema_version": 1, "format": CANARY_FORMAT, "cases": cases}
        )
    if isinstance(contract, Mapping):
        external_contract = dict(contract)
    else:
        external_contract = load_retrieval_contract_document(contract)
    database_sha_before = sha256_file(path)
    output_cases: list[dict[str, Any]] = []
    for case_index, case in enumerate(cases, start=1):
        public_query_id = f"canary-{case_index:03d}-{case['language']}"
        first = search_retrieval_index_readonly(
            path,
            contract=external_contract,
            encoder=encoder,
            query=str(case["query_text"]),
            top_k=int(case["top_k"]),
        )
        second = search_retrieval_index_readonly(
            path,
            contract=external_contract,
            encoder=encoder,
            query=str(case["query_text"]),
            top_k=int(case["top_k"]),
        )
        first_order = [_identity(row) for row in first["results"]]
        second_order = [_identity(row) for row in second["results"]]
        if first_order != second_order:
            raise RetrievalSelftestError(
                f"canary {case_index} returned unstable ordering"
            )
        target = _identity(case["expected_segment"])
        if target not in set(first_order):
            raise RetrievalSelftestError(
                f"canary {case_index} did not recall its expected segment"
            )
        output_cases.append(
            {
                "query_id": public_query_id,
                "language": str(case["language"]),
                "query_text_sha256": str(first["query_text_sha256"]),
                "expected_segment": dict(case["expected_segment"]),
                "results": [dict(row) for row in first["results"]],
                "passed": True,
            }
        )
    database_sha_after = sha256_file(path)
    if database_sha_after != database_sha_before:
        raise RetrievalSelftestError("self-test changed the retrieval database")
    return build_retrieval_selftest_document(
        build_id=str(external_contract["build_id"]),
        model_key=str(external_contract["model"]["model_key"]),
        database_sha256_before=database_sha_before,
        database_sha256_after=database_sha_after,
        cases=output_cases,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--canaries", type=Path, required=True)
    parser.add_argument("--model-bundle-lock", type=Path, required=True)
    parser.add_argument("--expected-bundle-sha256", required=True)
    parser.add_argument("--device", choices=("cuda", "cpu", "mps"), required=True)
    parser.add_argument("--dtype", choices=("float32", "float16", "bfloat16"))
    parser.add_argument("--output-json", type=Path, required=True)
    args = parser.parse_args()

    database = args.database.expanduser().resolve()
    output = args.output_json.expanduser().resolve()
    contract_path = args.contract.expanduser().resolve()
    canaries_path = args.canaries.expanduser().resolve()
    bundle_lock = args.model_bundle_lock.expanduser().resolve()
    try:
        _validate_cli_output_path(
            output,
            database=database,
            protected_files=(contract_path, canaries_path, bundle_lock),
            model_bundle_lock=bundle_lock,
        )
    except RetrievalSearchError as exc:
        parser.error(str(exc))
    try:
        external_contract = load_retrieval_contract_document(args.contract)
        cases = load_canary_spec(args.canaries)
        encoder = _load_local_encoder(args, external_contract)
        try:
            payload = run_retrieval_selftest_readonly(
                database,
                contract=external_contract,
                encoder=encoder,
                canaries=cases,
            )
        finally:
            close = getattr(encoder, "close", None)
            if callable(close):
                close()
        _write_text_exclusive(
            output,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
    except (OSError, ValueError, RetrievalSearchError, RetrievalSelftestError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
