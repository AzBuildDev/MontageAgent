"""Frozen external JSON documents for Native Video Retrieval v1.

The JSON Schemas in ``contracts/`` are authoritative.  This module only
provides deterministic builders and stricter executable semantic checks; it
does not add fields to either frozen document.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator

try:
    from scripts.native_video_retrieval_contract import (
        MODEL_CONTRACT_FIELDS,
        RETRIEVAL_CONTRACT_VERSION,
        SHA256_RE,
        canonical_sha256,
        freeze_model_contract,
    )
except ModuleNotFoundError:
    from native_video_retrieval_contract import (
        MODEL_CONTRACT_FIELDS,
        RETRIEVAL_CONTRACT_VERSION,
        SHA256_RE,
        canonical_sha256,
        freeze_model_contract,
    )


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_SCHEMA_PATH = PROJECT_ROOT / "contracts" / "retrieval_contract.schema.json"
SELFTEST_SCHEMA_PATH = PROJECT_ROOT / "contracts" / "retrieval_selftest.schema.json"
CONTRACT_SCHEMA_SHA256 = (
    "d5f9989c35881693bc8edaf380b36e186270bd40c5fcc40c41f6cc2c8bb6f64c"
)
SELFTEST_SCHEMA_SHA256 = (
    "f0619f693248410652b16db8de3b5efbec928e863d4b104f7031ea27cfba9afe"
)
RETRIEVAL_SELFTEST_FORMAT = "native-video-retrieval-selftest-1"
PUBLIC_QUERY_ID_RE = re.compile(r"^canary-[0-9]{3}-(?:zh|en)$")


class RetrievalDocumentError(ValueError):
    """An external Retrieval v1 JSON document is invalid."""


def _authority_schema(path: Path, expected_sha256: str) -> dict[str, Any]:
    raw = path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha256:
        raise RuntimeError(
            f"frozen {path.name} SHA-256 mismatch: expected "
            f"{expected_sha256}, got {actual}"
        )
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"frozen {path.name} must contain a JSON object")
    Draft202012Validator.check_schema(payload)
    return payload


CONTRACT_SCHEMA = _authority_schema(CONTRACT_SCHEMA_PATH, CONTRACT_SCHEMA_SHA256)
SELFTEST_SCHEMA = _authority_schema(SELFTEST_SCHEMA_PATH, SELFTEST_SCHEMA_SHA256)


def _validate_schema(
    payload: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    label: str,
) -> None:
    errors = sorted(
        Draft202012Validator(schema).iter_errors(dict(payload)),
        key=lambda item: tuple(str(part) for part in item.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        raise RetrievalDocumentError(f"{label} schema error at {location}: {error.message}")


def _require_sha256(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise RetrievalDocumentError(f"{label} must be 64 lowercase hexadecimal")
    return value


def read_json_object(path: str | Path, *, label: str) -> dict[str, Any]:
    resolved = Path(path).expanduser().resolve(strict=True)

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        output: dict[str, Any] = {}
        for key, value in pairs:
            if key in output:
                raise RetrievalDocumentError(f"{label} contains duplicate key: {key}")
            output[key] = value
        return output

    def reject_constant(value: str) -> None:
        raise RetrievalDocumentError(f"{label} contains non-standard number: {value}")

    try:
        payload = json.loads(
            resolved.read_text(encoding="utf-8-sig"),
            object_pairs_hook=no_duplicates,
            parse_constant=reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RetrievalDocumentError(f"{label} is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise RetrievalDocumentError(f"{label} must contain a JSON object")
    return payload


def external_model_document(model_contract: Mapping[str, Any]) -> dict[str, Any]:
    frozen = freeze_model_contract(model_contract)
    return {
        "model_key": frozen["model_key"],
        **{field: frozen[field] for field in MODEL_CONTRACT_FIELDS},
        "contract_sha256": frozen["contract_sha256"],
    }


def build_retrieval_contract_document(
    *,
    base_database_sha256: str,
    build_id: str,
    model_contract: Mapping[str, Any],
) -> dict[str, Any]:
    base_sha = _require_sha256(
        base_database_sha256,
        label="base_database_sha256",
    )
    if not isinstance(build_id, str) or not build_id:
        raise RetrievalDocumentError("build_id must be non-empty")
    payload: dict[str, Any] = {
        "schema_version": 1,
        "format": RETRIEVAL_CONTRACT_VERSION,
        "base_database_contract": "native-video-v9-r2",
        "base_database_sha256": base_sha,
        "database_file": "semantic-index.sqlite",
        "build_id": build_id,
        "model": external_model_document(model_contract),
    }
    payload["retrieval_contract_sha256"] = canonical_sha256(payload)
    validate_retrieval_contract_document(payload)
    return payload


def validate_retrieval_contract_document(
    payload: Mapping[str, Any],
    *,
    expected_base_database_sha256: str | None = None,
    expected_build_id: str | None = None,
    expected_model_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    value = dict(payload)
    _validate_schema(value, CONTRACT_SCHEMA, label="RETRIEVAL_CONTRACT")
    unsigned = dict(value)
    claimed = unsigned.pop("retrieval_contract_sha256")
    if canonical_sha256(unsigned) != claimed:
        raise RetrievalDocumentError("RETRIEVAL_CONTRACT content SHA mismatch")
    if (
        expected_base_database_sha256 is not None
        and value["base_database_sha256"] != expected_base_database_sha256
    ):
        raise RetrievalDocumentError("RETRIEVAL_CONTRACT base database mismatch")
    if expected_build_id is not None and value["build_id"] != expected_build_id:
        raise RetrievalDocumentError("RETRIEVAL_CONTRACT build_id mismatch")
    if expected_model_contract is not None:
        expected_model = external_model_document(expected_model_contract)
        if value["model"] != expected_model:
            raise RetrievalDocumentError("RETRIEVAL_CONTRACT model mismatch")
    return value


def load_retrieval_contract_document(path: str | Path) -> dict[str, Any]:
    return validate_retrieval_contract_document(
        read_json_object(path, label="RETRIEVAL_CONTRACT")
    )


def _segment_identity(value: Mapping[str, Any], *, label: str) -> tuple[str, str, int]:
    try:
        clip_id = value["clip_id"]
        attempt_id = value["attempt_id"]
        segment_index = value["segment_index"]
    except KeyError as exc:
        raise RetrievalDocumentError(f"{label} is missing {exc.args[0]}") from exc
    if not isinstance(clip_id, str) or not clip_id:
        raise RetrievalDocumentError(f"{label}.clip_id must be non-empty")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise RetrievalDocumentError(f"{label}.attempt_id must be non-empty")
    if isinstance(segment_index, bool) or not isinstance(segment_index, int) or segment_index < 0:
        raise RetrievalDocumentError(f"{label}.segment_index must be non-negative")
    return clip_id, attempt_id, segment_index


def validate_retrieval_selftest_document(
    payload: Mapping[str, Any],
    *,
    expected_database_sha256: str | None = None,
    expected_build_id: str | None = None,
    expected_model_key: str | None = None,
) -> dict[str, Any]:
    value = dict(payload)
    _validate_schema(value, SELFTEST_SCHEMA, label="RETRIEVAL_SELFTEST")
    unsigned = dict(value)
    claimed = unsigned.pop("selftest_sha256")
    if canonical_sha256(unsigned) != claimed:
        raise RetrievalDocumentError("RETRIEVAL_SELFTEST content SHA mismatch")
    if value["database_sha256_before"] != value["database_sha256_after"]:
        raise RetrievalDocumentError("RETRIEVAL_SELFTEST modified the database")
    if (
        expected_database_sha256 is not None
        and value["database_sha256_before"] != expected_database_sha256
    ):
        raise RetrievalDocumentError("RETRIEVAL_SELFTEST database SHA mismatch")
    if expected_build_id is not None and value["build_id"] != expected_build_id:
        raise RetrievalDocumentError("RETRIEVAL_SELFTEST build_id mismatch")
    if expected_model_key is not None and value["model_key"] != expected_model_key:
        raise RetrievalDocumentError("RETRIEVAL_SELFTEST model_key mismatch")
    languages = {case["language"] for case in value["cases"]}
    if languages != {"zh", "en"}:
        raise RetrievalDocumentError("RETRIEVAL_SELFTEST must cover Chinese and English")
    query_ids: set[str] = set()
    targets_by_language: dict[str, set[tuple[str, str, int]]] = {
        "zh": set(),
        "en": set(),
    }
    for case_index, case in enumerate(value["cases"]):
        query_id = str(case["query_id"])
        if (
            query_id in query_ids
            or PUBLIC_QUERY_ID_RE.fullmatch(query_id) is None
            or not query_id.endswith(f"-{case['language']}")
        ):
            raise RetrievalDocumentError(
                "RETRIEVAL_SELFTEST query_id values must be unique opaque IDs"
            )
        query_ids.add(query_id)
        results = case["results"]
        ranks = [row["rank"] for row in results]
        if ranks != list(range(1, len(results) + 1)):
            raise RetrievalDocumentError("RETRIEVAL_SELFTEST ranks are not contiguous")
        for row in results:
            similarity = float(row["similarity"])
            if not math.isfinite(similarity) or not -1.0 <= similarity <= 1.0:
                raise RetrievalDocumentError(
                    "RETRIEVAL_SELFTEST similarity must be finite and in [-1,1]"
                )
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
            raise RetrievalDocumentError(
                "RETRIEVAL_SELFTEST result ordering is unstable"
            )
        target = _segment_identity(
            case["expected_segment"],
            label=f"cases[{case_index}].expected_segment",
        )
        targets_by_language[str(case["language"])].add(target)
        returned = {
            _segment_identity(
                row,
                label=f"cases[{case_index}].results",
            )
            for row in results
        }
        if target not in returned:
            raise RetrievalDocumentError(
                "RETRIEVAL_SELFTEST expected segment was not recalled"
            )
    if not targets_by_language["zh"].intersection(targets_by_language["en"]):
        raise RetrievalDocumentError(
            "RETRIEVAL_SELFTEST Chinese and English cases must target the same segment"
        )
    return value


def build_retrieval_selftest_document(
    *,
    build_id: str,
    model_key: str,
    database_sha256_before: str,
    database_sha256_after: str,
    cases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    if not isinstance(build_id, str) or not build_id:
        raise RetrievalDocumentError("build_id must be non-empty")
    _require_sha256(model_key, label="model_key")
    _require_sha256(database_sha256_before, label="database_sha256_before")
    _require_sha256(database_sha256_after, label="database_sha256_after")
    payload: dict[str, Any] = {
        "schema_version": 1,
        "format": RETRIEVAL_SELFTEST_FORMAT,
        "build_id": build_id,
        "model_key": model_key,
        "database_sha256_before": database_sha256_before,
        "database_sha256_after": database_sha256_after,
        "status": "accepted",
        "cases": [dict(case) for case in cases],
    }
    payload["selftest_sha256"] = canonical_sha256(payload)
    validate_retrieval_selftest_document(payload)
    return payload


def load_retrieval_selftest_document(path: str | Path) -> dict[str, Any]:
    return validate_retrieval_selftest_document(
        read_json_object(path, label="RETRIEVAL_SELFTEST")
    )
