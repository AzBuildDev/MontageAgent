#!/usr/bin/env python3
"""Strict, read-only acceptance helpers for the Mac Retrieval v2 contract.

Retrieval v2 is an external delivery contract.  The SQLite storage marker stays
the frozen v1 marker, but this module never imports the v1 validator and never
uses v1 acceptance as a substitute for the v2 gates.  The delivery validator
opens a candidate database through an immutable SQLite URI and returns
recall-only metadata for a later importer or searcher.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
from typing import Any, Iterable

try:
    from scripts.contract_schema import ContractSchemaError, validate_schema
except ModuleNotFoundError:  # Direct ``python scripts/native_video_retrieval_v2.py``.
    from contract_schema import ContractSchemaError, validate_schema


ROOT = Path(__file__).resolve().parents[1]
RETRIEVAL_V2_CONTRACT_VERSION = "native-video-retrieval-contract-2"
RETRIEVAL_V2_SCHEMA_VERSION = 2
RETRIEVAL_V2_DATABASE_CONTRACT = "native-video-v9-r2"
RETRIEVAL_V2_DATABASE_FILE = "semantic-index.sqlite"
RETRIEVAL_V2_MODES = ("fast", "standard", "conflict_review")
RETRIEVAL_V2_ROLE_ORDER = ("generator", "blind_reviewer", "adjudicator")
ADJUDICATION_REASON_ORDER = (
    "hard_conflict",
    "soft_conflict",
    "role_completeness",
    "report_completeness",
    "structured_list_asymmetry",
)
ADJUDICATION_REASON_SET = frozenset(ADJUDICATION_REASON_ORDER)
STRUCTURED_LIST_COMPLETENESS_FIELDS = (
    "subjects",
    "actions",
    "visible_text",
    "quality_issues",
)
REPORT_SUBJECT_ALIASES = {
    "town_or_residential": (
        "town",
        "village",
        "residential",
        "built up",
        "neighborhood",
        "commercial structures",
    ),
    "industrial_site": (
        "industrial",
        "yard",
        "port",
        "factory",
        "warehouse",
        "storage facility",
        "complex",
        "containers",
    ),
    "rural_or_farmland": (
        "rural",
        "farmland",
        "field",
        "fields",
        "agricultural",
        "countryside",
        "farm",
    ),
    "mountain_or_hill": (
        "mountain",
        "mountains",
        "hill",
        "hills",
        "valley",
        "range",
    ),
    "road_or_highway": (
        "road",
        "roads",
        "street",
        "streets",
        "highway",
        "lane",
    ),
    "snow": ("snow", "snowy", "snow-covered", "frozen", "winter"),
    "fields": ("field", "fields", "farmland"),
    "roads": ("road", "roads", "street", "streets", "highway"),
    "mountains": ("mountain", "mountains", "hill", "hills", "range"),
    "buildings": ("building", "buildings", "houses", "structures"),
    "water_or_lake": ("lake", "water", "river", "frozen lake"),
}
SEMANTIC_SUBJECT_LABELS = frozenset(
    {
        "vehicle",
        "animal",
        "snow",
        "fields",
        "roads",
        "mountains",
        "buildings",
        "water_or_lake",
        "vegetation",
        "food_or_drink",
        "screen_or_device",
    }
)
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
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FROZEN_VALIDATION_GATES = {
    "automatic_verified_count": 0,
    "foreign_key_errors": 0,
    "integrity_check": "ok",
    "source_video_mismatch_count": 0,
    "stale_embedding_count": 0,
    "technical_failure_embedding_count": 0,
    "vector_validation_errors": 0,
}

# The broad v2 contract parser intentionally accepts a model-shaped identity so
# low-level contract and fixture tests remain reusable.  Production delivery is
# narrower: only this locked SigLIP2 profile may be accepted by the read-only
# delivery boundary.  Keep the approved values sourced from the authority lock;
# embedding_dim is part of the production vector contract, not the bundle lock.
APPROVED_SIGLIP2_EMBEDDING_DIM = 768
APPROVED_SIGLIP2_MODEL_FIELDS = (
    "model_id",
    "model_revision",
    "processor_sha256",
    "embedding_dim",
)

# Current Windows/Mac v2 role reports use the frame-grounded closed-claims
# shape.  This is deliberately local to the delivery reader: it does not make
# the external contract parser depend on one producer's model report schema.
ROLE_REPORT_CLAIM_VALUE_ENUMS = {
    "visual_content_presence": ("present", "absent", "unknown"),
    "indoor_outdoor": ("indoor", "outdoor", "mixed", "unknown"),
    "day_night": ("day", "night", "mixed", "unknown"),
    "people_presence": ("present", "absent", "unknown"),
    "camera_motion": ("static", "moving", "mixed", "unknown"),
    "subject_motion": ("static", "moving", "mixed", "unknown"),
    "canvas_layout": (
        "full_frame",
        "portrait_insert",
        "other_matted",
        "mixed",
        "unknown",
    ),
    "burned_in_text": ("present", "absent", "unknown"),
    "severe_quality_issue": ("present", "absent", "unknown"),
}
ROLE_REPORT_CLAIM_FIELDS = tuple(ROLE_REPORT_CLAIM_VALUE_ENUMS)
ROLE_REPORT_SCENE_KEYS = ("setting", "indoor_outdoor", "day_night", "weather")
ROLE_REPORT_COMPOSITION_KEYS = ("shot_scale", "camera_angle", "framing", "depth")
ROLE_REPORT_MOVEMENT_KEYS = (
    "type",
    "start_seconds",
    "end_seconds",
    "direction",
    "evidence",
    "confidence",
)
ROLE_REPORT_NARRATIVE_KEYS = (
    "summary",
    "subjects",
    "actions",
    "scene",
    "temporal_segments",
    "composition",
    "camera_movement",
    "lighting",
    "visible_text",
    "quality_issues",
    "best_moments",
    "editorial_uses",
    "audio_status",
    "uncertainties",
)
ROLE_REPORT_REQUIRED_KEYS = (
    "frame_reads",
    "claims",
    "claim_evidence",
    "semantic_labels",
    *ROLE_REPORT_NARRATIVE_KEYS,
)
ROLE_REPORT_SEMANTIC_LABELS = frozenset(
    {
        "town_or_residential",
        "industrial_site",
        "rural_or_farmland",
        "mountain_or_hill",
        "road_or_highway",
        "vehicle",
        "animal",
        "snow",
        "fields",
        "roads",
        "mountains",
        "buildings",
        "water_or_lake",
        "vegetation",
        "food_or_drink",
        "screen_or_device",
        "clear",
        "overcast",
        "rain",
        "snowfall",
        "fog_or_haze",
        "wide",
        "medium",
        "close_up",
        "detail",
    }
)
ROLE_REPORT_PLACEHOLDER_VALUES = frozenset({"short", "event", "placeholder"})

# A unit float16 round-trip of a float32 unit vector introduces sub-per-mille
# L2 drift on the locked 768-D path.  1e-3 leaves room for that quantisation
# while rejecting the old 0.98..1.02 window, which admitted visibly unnormalised
# vectors such as 0.99 and 1.01.
FLOAT16_L2_NORM_TOLERANCE = 1e-3

RETRIEVAL_V2_SCHEMA_PATH = ROOT / "contracts" / "retrieval_v2_contract.schema.json"
RETRIEVAL_V2_SCHEMA_SHA256 = (
    "3fa308e41683da2fd5dcf97feb511b738f08738e01c291e6c55c2548ee622caf"
)
AUTHORITY_INPUT_SHA256 = {
    "contracts/MODE_SEMANTICS.json": (
        "2a203b4fffb5e53439d2fce5777627d75cc793ca5a16f8c1db93751011b46910"
    ),
    "contracts/REASON_SYNTHESIS.json": (
        "1ea1c4571c4484e988ed1509c5ec6b21a3c33dfc3788f0b0ea90e20746e90ae8"
    ),
    "contracts/retrieval_v2_contract.schema.json": RETRIEVAL_V2_SCHEMA_SHA256,
    "contracts/siglip2_model_lock_metadata.json": (
        "62e048dfd36155ccdee5b976ee3fc2c674e9b95e01a3396ee37d36203dfeca84"
    ),
}
AUTHORITY_MANIFEST_PATH = ROOT / "contracts" / "retrieval_v2_authority_manifest.json"


class RetrievalV2ContractError(ValueError):
    """A v2 contract is malformed or fails a closed identity gate."""


class RetrievalV2DeliveryError(RetrievalV2ContractError):
    """A v2 delivery path or immutable database fails a closed gate."""


# These names keep the boundary convenient for callers that also have a
# read-only search stage.  They remain v2-only aliases; no v1 module is loaded.
RetrievalV2ValidationError = RetrievalV2DeliveryError
RetrievalV2SearchError = RetrievalV2DeliveryError
RetrievalV2Error = RetrievalV2ContractError


def _reject_constant(constant: str, *, label: str) -> None:
    raise RetrievalV2ContractError(
        f"{label} contains non-standard JSON number: {constant}"
    )


def strict_json_loads(
    value: str | bytes | bytearray,
    *,
    label: str = "Retrieval v2 JSON",
) -> Any:
    """Decode JSON with strict UTF-8, duplicate-key, and finite-number rules."""

    if not isinstance(value, (str, bytes, bytearray)):
        raise RetrievalV2ContractError(f"{label} must be JSON text")
    if isinstance(value, (bytes, bytearray)):
        try:
            text = bytes(value).decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise RetrievalV2ContractError(f"{label} is not strict UTF-8") from exc
    else:
        text = value

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise RetrievalV2ContractError(
                    f"{label} contains duplicate JSON key: {key}"
                )
            result[key] = item
        return result

    def finite_float(number: str) -> float:
        parsed = float(number)
        if not math.isfinite(parsed):
            raise RetrievalV2ContractError(
                f"{label} contains non-finite JSON number: {number}"
            )
        return parsed

    try:
        return json.loads(
            text,
            object_pairs_hook=no_duplicates,
            parse_float=finite_float,
            parse_constant=lambda constant: _reject_constant(
                constant, label=label
            ),
        )
    except RetrievalV2ContractError:
        raise
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise RetrievalV2ContractError(f"{label} is invalid JSON") from exc


def strict_json_object(
    value: str | bytes | bytearray,
    *,
    label: str = "Retrieval v2 JSON",
) -> dict[str, Any]:
    decoded = strict_json_loads(value, label=label)
    if not isinstance(decoded, dict):
        raise RetrievalV2ContractError(f"{label} must be a JSON object")
    return decoded


def _assert_json_tree(value: Any, *, path: str = "$") -> None:
    """Reject values that cannot have one deterministic JSON representation."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RetrievalV2ContractError(
                    f"{path} contains a non-string JSON object key"
                )
            _assert_json_tree(item, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _assert_json_tree(item, path=f"{path}[{index}]")
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise RetrievalV2ContractError(f"{path} contains a non-finite number")
    if value is None or isinstance(value, (str, int, float, bool)):
        return
    raise RetrievalV2ContractError(
        f"{path} contains a value that is not JSON serializable"
    )


def canonical_json_bytes(value: Any) -> bytes:
    _assert_json_tree(value)
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise RetrievalV2ContractError("value cannot be canonically encoded") from exc


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _require_sha256(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise RetrievalV2ContractError(
            f"{label} must be 64 lowercase hexadecimal characters"
        )
    return value


def _authority_json(relative_path: str) -> dict[str, Any]:
    path = ROOT / relative_path
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"missing Retrieval v2 authority input: {relative_path}") from exc
    expected = AUTHORITY_INPUT_SHA256[relative_path]
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected:
        raise RuntimeError(
            f"Retrieval v2 authority SHA mismatch for {relative_path}: "
            f"expected {expected}, got {actual}"
        )
    try:
        return strict_json_object(raw, label=f"Retrieval v2 authority {relative_path}")
    except RetrievalV2ContractError as exc:
        raise RuntimeError(f"invalid Retrieval v2 authority input: {relative_path}") from exc


def _load_authority_manifest() -> dict[str, Any]:
    try:
        raw = AUTHORITY_MANIFEST_PATH.read_bytes()
    except OSError as exc:
        raise RuntimeError("missing Retrieval v2 authority manifest") from exc
    try:
        manifest = strict_json_object(raw, label="Retrieval v2 authority manifest")
    except RetrievalV2ContractError as exc:
        raise RuntimeError("Retrieval v2 authority manifest is invalid") from exc
    if manifest.get("format") != "native-video-retrieval-v2-authority-manifest-1":
        raise RuntimeError("unsupported Retrieval v2 authority manifest")
    expected_files = [
        {"path": path, "sha256": digest}
        for path, digest in AUTHORITY_INPUT_SHA256.items()
    ]
    if manifest.get("files") != expected_files:
        raise RuntimeError("Retrieval v2 authority manifest does not bind its inputs")
    if manifest.get("schema_sha256") != RETRIEVAL_V2_SCHEMA_SHA256:
        raise RuntimeError("Retrieval v2 authority manifest schema SHA mismatch")
    if manifest.get("authority_revision") != "2026-09-26-segment-status-1":
        raise RuntimeError("Retrieval v2 authority manifest revision is invalid")
    if manifest.get("storage_boundary") != {
        "external_contract": RETRIEVAL_V2_CONTRACT_VERSION,
        "frozen_retrieval_v1_compatible": False,
        "storage_contract_version": "native-video-retrieval-contract-1",
    }:
        raise RuntimeError("Retrieval v2 authority manifest storage boundary is invalid")
    return manifest


def _load_authority_schema() -> dict[str, Any]:
    schema = _authority_json("contracts/retrieval_v2_contract.schema.json")
    if not isinstance(schema, dict):  # pragma: no cover - guarded by loader
        raise RuntimeError("Retrieval v2 authority schema must be an object")
    return schema


V2_CONTRACT_SCHEMA = _load_authority_schema()
MODE_SEMANTICS = _authority_json("contracts/MODE_SEMANTICS.json")
REASON_SYNTHESIS = _authority_json("contracts/REASON_SYNTHESIS.json")
SIGLIP2_MODEL_LOCK_METADATA = _authority_json(
    "contracts/siglip2_model_lock_metadata.json"
)
AUTHORITY_MANIFEST = _load_authority_manifest()

if MODE_SEMANTICS.get("reason_order") != list(ADJUDICATION_REASON_ORDER):
    raise RuntimeError("Retrieval v2 mode semantics reason order is not authoritative")
if REASON_SYNTHESIS.get("canonical_order") != list(ADJUDICATION_REASON_ORDER):
    raise RuntimeError("Retrieval v2 reason synthesis order is not authoritative")
if MODE_SEMANTICS.get("segment_status_derivation", {}).get("authority_revision") != AUTHORITY_MANIFEST["authority_revision"]:
    raise RuntimeError("Retrieval v2 segment status authority revision is inconsistent")
if REASON_SYNTHESIS.get("report_completeness_policy", {}).get("summary_subject_aliases") != {
    category: list(aliases) for category, aliases in REPORT_SUBJECT_ALIASES.items()
}:
    raise RuntimeError("Retrieval v2 report completeness aliases are inconsistent")
if REASON_SYNTHESIS.get("report_completeness_policy", {}).get("structured_subject_labels") != sorted(SEMANTIC_SUBJECT_LABELS):
    raise RuntimeError("Retrieval v2 report completeness structured labels are inconsistent")
if (
    SIGLIP2_MODEL_LOCK_METADATA.get("model_id")
    != "google/siglip2-base-patch16-224"
    or SIGLIP2_MODEL_LOCK_METADATA.get("model_revision")
    != "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2"
    or SIGLIP2_MODEL_LOCK_METADATA.get("processor_sha256")
    != "18c0c09c274c3424cb0a81175399c2f1294b3cae750939c8690d63fb2ba25b5b"
):
    raise RuntimeError("SigLIP2 authority lock metadata is inconsistent")


def _validate_schema(payload: Mapping[str, Any]) -> None:
    try:
        validate_schema(dict(payload), V2_CONTRACT_SCHEMA)
    except ContractSchemaError as exc:
        raise RetrievalV2ContractError(
            f"RETRIEVAL_V2_CONTRACT schema error: {exc}"
        ) from exc


def _normalise_model_contract(model_contract: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(model_contract, Mapping):
        raise RetrievalV2ContractError("v2 model contract must be an object")
    actual = dict(model_contract)
    if set(actual) == set(MODEL_CONTRACT_FIELDS):
        base = {field: actual[field] for field in MODEL_CONTRACT_FIELDS}
    elif set(actual) == set(MODEL_CONTRACT_FIELDS) | {"model_key", "contract_sha256"}:
        base = {field: actual[field] for field in MODEL_CONTRACT_FIELDS}
        expected = canonical_sha256(base)
        if actual["model_key"] != expected or actual["contract_sha256"] != expected:
            raise RetrievalV2ContractError("v2 model contract identity is invalid")
    else:
        raise RetrievalV2ContractError("v2 model contract fields are not exact")

    if not isinstance(base["model_id"], str) or not base["model_id"]:
        raise RetrievalV2ContractError("v2 model_id is empty")
    if not isinstance(base["model_revision"], str) or not base["model_revision"]:
        raise RetrievalV2ContractError("v2 model_revision is empty")
    _require_sha256(base["processor_sha256"], label="v2 processor_sha256")
    if type(base["embedding_dim"]) is not int or base["embedding_dim"] < 1:
        raise RetrievalV2ContractError("v2 embedding_dim is invalid")
    expected_constants = {
        "dtype": "float16-le",
        "pooling": "frame_l2_mean_then_l2",
        "l2_normalized": True,
        "language_profile": "zh-en",
        "similarity": "cosine",
    }
    for field, expected in expected_constants.items():
        if base[field] != expected or (
            field == "l2_normalized" and type(base[field]) is not bool
        ):
            raise RetrievalV2ContractError(f"v2 model {field} is not authoritative")
    expected_key = canonical_sha256(base)
    if set(actual) == set(MODEL_CONTRACT_FIELDS) | {"model_key", "contract_sha256"}:
        if actual["model_key"] != expected_key or actual["contract_sha256"] != expected_key:
            raise RetrievalV2ContractError("v2 model contract SHA/model_key mismatch")
    return base


def external_model_document(model_contract: Mapping[str, Any]) -> dict[str, Any]:
    base = _normalise_model_contract(model_contract)
    key = canonical_sha256(base)
    return {"model_key": key, **base, "contract_sha256": key}


def _approved_siglip2_model_contract() -> dict[str, Any]:
    return {
        "model_id": SIGLIP2_MODEL_LOCK_METADATA["model_id"],
        "model_revision": SIGLIP2_MODEL_LOCK_METADATA["model_revision"],
        "processor_sha256": SIGLIP2_MODEL_LOCK_METADATA["processor_sha256"],
        "embedding_dim": APPROVED_SIGLIP2_EMBEDDING_DIM,
        "dtype": "float16-le",
        "pooling": "frame_l2_mean_then_l2",
        "l2_normalized": True,
        "language_profile": "zh-en",
        "similarity": "cosine",
    }


def _validate_delivery_model_gate(
    external: Mapping[str, Any],
    *,
    test_only_allow_synthetic_fixture: bool,
) -> None:
    """Apply the production-only model gate after broad contract parsing."""

    if type(test_only_allow_synthetic_fixture) is not bool:
        raise RetrievalV2DeliveryError(
            "test_only_allow_synthetic_fixture must be a boolean"
        )
    if test_only_allow_synthetic_fixture:
        return
    try:
        actual = external_model_document(external["model"])
        expected = external_model_document(_approved_siglip2_model_contract())
    except (KeyError, TypeError, ValueError, RetrievalV2ContractError) as exc:
        raise RetrievalV2DeliveryError(
            "production v2 delivery requires the exact approved SigLIP2 model contract"
        ) from exc
    if actual != expected:
        raise RetrievalV2DeliveryError(
            "production v2 delivery requires the exact approved SigLIP2 model contract"
        )


def freeze_model_contract(model_contract: Mapping[str, Any]) -> dict[str, Any]:
    """Return the nine-field model identity used by the v2 external contract."""

    return _normalise_model_contract(model_contract)


def _conflict_value(conflict: Any, field: str) -> str:
    if isinstance(conflict, Mapping):
        value = conflict.get(field, "")
    else:
        value = getattr(conflict, field, "")
    return str(value)


def structured_list_asymmetry(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
) -> bool:
    """Return whether one reviewed side has a non-empty closed list alone."""

    if not isinstance(generator, Mapping) or not isinstance(reviewer, Mapping):
        return False
    return any(
        isinstance(generator.get(field), list)
        and isinstance(reviewer.get(field), list)
        and bool(generator[field]) != bool(reviewer[field])
        for field in STRUCTURED_LIST_COMPLETENESS_FIELDS
    )


def _report_completeness_dispute(report: Mapping[str, Any] | None) -> bool:
    """Match the producer's closed subject/report completeness rule."""

    if not isinstance(report, Mapping):
        return False
    subjects = report.get("subjects")
    if isinstance(subjects, list) and subjects:
        return False
    normalized = re.sub(
        r"\s+",
        " ",
        str(report.get("summary", "") or "")
        .strip()
        .lower()
        .replace("_", " ")
        .replace("-", " "),
    )
    summary_categories = {
        category
        for category, aliases in REPORT_SUBJECT_ALIASES.items()
        if any(alias in normalized for alias in aliases)
    }
    claims = report.get("claims")
    structured_categories: set[str] = set()
    if isinstance(claims, Mapping) and claims.get("people_presence") == "present":
        structured_categories.add("person")
    labels = report.get("semantic_labels")
    if isinstance(labels, list):
        for item in labels:
            if isinstance(item, Mapping) and str(item.get("label", "")) in SEMANTIC_SUBJECT_LABELS:
                structured_categories.add(str(item["label"]))
    return bool(summary_categories - structured_categories)


def report_completeness_dispute(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
) -> bool:
    """Return whether a report summary names a subject omitted structurally."""

    return _report_completeness_dispute(generator) or _report_completeness_dispute(
        reviewer
    )


def canonical_adjudication_reasons(
    *,
    review_mode: str | None = None,
    conflicts: Sequence[Any] = (),
    generator: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Derive the closed, stable reason list from persisted evidence."""

    if review_mode is not None and review_mode not in RETRIEVAL_V2_MODES:
        raise RetrievalV2ContractError(f"unsupported Retrieval v2 review mode: {review_mode}")
    found: set[str] = set()
    for conflict in conflicts:
        kind = _conflict_value(conflict, "kind")
        field = _conflict_value(conflict, "field")
        if kind == "hard":
            found.add("hard_conflict")
        elif kind == "soft":
            found.add("soft_conflict")
        elif kind == "provenance" and (
            field == "role_completeness" or field.startswith("role_completeness.")
        ):
            found.add("role_completeness")
        elif kind == "provenance" and (
            field == "report_completeness" or field.startswith("report_completeness.")
        ):
            found.add("report_completeness")
    if structured_list_asymmetry(generator, reviewer):
        found.add("structured_list_asymmetry")
    if report_completeness_dispute(generator, reviewer):
        found.add("report_completeness")
    return tuple(reason for reason in ADJUDICATION_REASON_ORDER if reason in found)


def segment_status_from_evidence(
    *,
    review_mode: str,
    reasons: Sequence[str],
    clip_semantic_status: str,
    clip_editing_status: str,
) -> tuple[str, str]:
    """Reconstruct a segment's status without copying a clip's aggregate verdict.

    The v1 SQLite index has only a clip-level status.  A reason-bearing v2
    segment has its own closed status rule; a clean segment retains the stored
    clip status because the v1 schema has no finer evidence for that case.
    """

    reason_set = set(reasons)
    if review_mode == "fast":
        return "unverified", "index_limited"
    if "hard_conflict" in reason_set:
        return "rejected_machine_conflict", "index_limited"
    if "soft_conflict" in reason_set:
        return "needs_review", "index_limited"
    if {"role_completeness", "report_completeness"} & reason_set:
        return "unverified", "index_limited"
    if "structured_list_asymmetry" in reason_set:
        semantic_status = (
            clip_semantic_status
            if clip_semantic_status in {"unverified", "needs_review"}
            else "needs_review"
        )
        return semantic_status, "index_limited"
    return clip_semantic_status, clip_editing_status


def _validate_coverage(payload: Mapping[str, Any]) -> None:
    coverage = payload["coverage"]
    segments = coverage["segments"]
    review_mode = payload["review_mode"]
    if coverage["required_segment_count"] != len(segments):
        raise RetrievalV2ContractError(
            "v2 required_segment_count does not match coverage segments"
        )
    if coverage["completed_segment_count"] != len(segments):
        raise RetrievalV2ContractError(
            "v2 completed_segment_count does not match coverage segments"
        )
    base_roles = (
        ("generator",)
        if review_mode == "fast"
        else ("generator", "blind_reviewer")
    )
    role_order = {role: index for index, role in enumerate(RETRIEVAL_V2_ROLE_ORDER)}
    reason_order = {
        reason: index for index, reason in enumerate(ADJUDICATION_REASON_ORDER)
    }
    identities: list[tuple[str, str, int]] = []
    seen_run_ids: set[str] = set()
    role_identity_by_role: dict[str, tuple[str, str]] = {}

    for index, segment in enumerate(segments):
        identity = (
            segment["clip_id"],
            segment["attempt_id"],
            segment["segment_index"],
        )
        if identity in identities:
            raise RetrievalV2ContractError(f"v2 coverage segment {index} is duplicated")
        identities.append(identity)
        required = list(segment["required_roles"])
        completed = list(segment["completed_roles"])
        if required != sorted(required, key=role_order.__getitem__):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} required_roles is not canonical"
            )
        if completed != sorted(completed, key=role_order.__getitem__):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} completed_roles is not canonical"
            )
        if required != completed:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} has incomplete roles"
            )
        reasons = list(segment["adjudication_reasons"])
        if reasons != sorted(reasons, key=reason_order.__getitem__):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudication_reasons is not canonical"
            )
        reason_set = set(reasons)
        expected_adjudicator = review_mode == "conflict_review" and bool(reasons)
        if segment["adjudicator_required"] is not expected_adjudicator:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudicator flag disagrees with reasons"
            )
        expected_roles = list(base_roles)
        if expected_adjudicator:
            expected_roles.append("adjudicator")
        if required != expected_roles:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} roles do not match review_mode"
            )

        run_ids = segment["run_ids"]
        role_models = segment["role_models"]
        if set(run_ids) != set(completed):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} run_ids do not match completed_roles"
            )
        if set(role_models) != set(completed):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} role_models do not match completed_roles"
            )
        for role in completed:
            run_id = run_ids[role]
            if not isinstance(run_id, str) or not run_id:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} lacks {role} run id"
                )
            if run_id in seen_run_ids:
                raise RetrievalV2ContractError(
                    f"v2 coverage reuses run id {run_id}"
                )
            seen_run_ids.add(run_id)
            role_model = role_models[role]
            if not isinstance(role_model, Mapping):  # schema normally catches this
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} {role} model is not an object"
                )
            role_identity = (role_model["model_id"], role_model["model_revision"])
            previous = role_identity_by_role.setdefault(role, role_identity)
            if previous != role_identity:
                raise RetrievalV2ContractError(
                    f"v2 coverage role {role} changes model identity across segments"
                )

        conflict_count = segment["conflict_count"]
        has_hard = "hard_conflict" in reason_set
        has_soft = "soft_conflict" in reason_set
        if (has_hard or has_soft) and conflict_count < 1:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} conflict reason has no persisted conflict"
            )
        if conflict_count > 0 and not (has_hard or has_soft):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} persisted conflict lacks a reason"
            )
        if review_mode == "fast":
            if reasons or conflict_count != 0:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} fast mode cannot emit review reasons"
                )
            if (
                segment["semantic_status"] != "unverified"
                or segment["editing_status"] != "index_limited"
                or segment["auto_edit_eligible"] is not False
            ):
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} fast mode must remain unverified/index_limited"
                )
        if segment["editing_status"] == "technical_failure":
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} cannot publish technical_failure"
            )
        if segment["semantic_status"] == "verified":
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} cannot publish verified facts"
            )
        if reasons and segment["editing_status"] != "index_limited":
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} reason-bearing status must be index_limited"
            )
        if has_hard and (
            segment["semantic_status"] != "rejected_machine_conflict"
            or segment["editing_status"] != "index_limited"
        ):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} hard conflicts must remain rejected_machine_conflict/index_limited"
            )
        if has_soft and not has_hard and (
            segment["semantic_status"] != "needs_review"
            or segment["editing_status"] != "index_limited"
        ):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} soft conflicts must remain needs_review/index_limited"
            )
        if not (has_hard or has_soft):
            if {"role_completeness", "report_completeness"} & reason_set and (
                segment["semantic_status"] != "unverified"
            ):
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} completeness reasons must remain unverified"
                )
            if (
                "structured_list_asymmetry" in reason_set
                and segment["semantic_status"] not in {"unverified", "needs_review"}
            ):
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} structured-list asymmetry status is invalid"
                )
        if review_mode in {"standard", "conflict_review"}:
            generator_identity = (
                role_models["generator"]["model_id"],
                role_models["generator"]["model_revision"],
            )
            reviewer_identity = (
                role_models["blind_reviewer"]["model_id"],
                role_models["blind_reviewer"]["model_revision"],
            )
            if generator_identity == reviewer_identity:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} generator and blind_reviewer model identities must differ"
                )
        if segment["adjudicator_required"]:
            if role_models["adjudicator"] != role_models["blind_reviewer"]:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} adjudicator must reuse blind_reviewer identity"
                )

        expected_auto_edit = (
            review_mode != "fast"
            and segment["semantic_status"] == "machine_reviewed"
            and segment["editing_status"] == "index_ready"
            and conflict_count == 0
            and not reasons
        )
        if segment["auto_edit_eligible"] is not expected_auto_edit:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} auto_edit_eligible fails closed status gates"
            )

    if identities != sorted(identities):
        raise RetrievalV2ContractError("v2 coverage segments are not canonical")
    expected_auto_edit = (
        review_mode != "fast"
        and bool(segments)
        and all(segment["auto_edit_eligible"] is True for segment in segments)
    )
    capabilities = payload["capabilities"]
    if capabilities["auto_edit"] is not expected_auto_edit:
        raise RetrievalV2ContractError(
            "v2 capabilities.auto_edit does not match coverage eligibility"
        )
    expected_index_status = "index_ready" if expected_auto_edit else "index_limited"
    if capabilities["index_status"] != expected_index_status:
        raise RetrievalV2ContractError(
            "v2 capabilities.index_status does not match coverage eligibility"
        )
    if review_mode == "fast" and (
        capabilities["auto_edit"] is not False
        or capabilities["index_status"] != "index_limited"
    ):
        raise RetrievalV2ContractError("fast v2 delivery cannot auto-edit")


def _validate_build_receipt(payload: Mapping[str, Any]) -> None:
    build = payload["build"]
    coverage = payload["coverage"]
    if build["status"] != "accepted":
        raise RetrievalV2ContractError("v2 build receipt is not accepted")
    if not (
        build["source_database_sha256_before"]
        == build["source_database_sha256_after"]
        == payload["base_database_sha256"]
    ):
        raise RetrievalV2ContractError("v2 build source database receipt is not stable")
    if build["base_content_sha256_before"] != build["base_content_sha256_after"]:
        raise RetrievalV2ContractError("v2 build base content receipt changed")
    if build["model_run_count_before"] != build["model_run_count_after"]:
        raise RetrievalV2ContractError("v2 build model-run receipt changed")
    if build["parsed_outputs_sha256_before"] != build["parsed_outputs_sha256_after"]:
        raise RetrievalV2ContractError("v2 build parsed-output receipt changed")
    if build["expected_segment_count"] != build["embedded_segment_count"]:
        raise RetrievalV2ContractError("v2 build segment counts do not match")
    if build["expected_segment_count"] != coverage["required_segment_count"]:
        raise RetrievalV2ContractError("v2 build count does not match required coverage")
    if build["embedded_segment_count"] != coverage["completed_segment_count"]:
        raise RetrievalV2ContractError("v2 build count does not match completed coverage")
    if build["failed_segment_count"] != 0:
        raise RetrievalV2ContractError("v2 build receipt contains failed segments")
    validation = build["validation"]
    _assert_json_tree(validation, path="$.build.validation")
    required_markers = {
        "accepted": True,
        "v2_accepted": True,
        "fake_vectors": False,
        "non_production": False,
        "production_vectors": True,
        "pixel_replay_verified": True,
        "structural_pass": True,
        "frozen_retrieval_v1_compatible": False,
    }
    for key, expected in required_markers.items():
        if validation.get(key) is not expected:
            raise RetrievalV2ContractError(
                f"v2 build validation marker {key} is not {expected!r}"
            )
    if "errors" in validation and validation["errors"] != []:
        raise RetrievalV2ContractError("v2 build validation reports errors")
    for key, expected in FROZEN_VALIDATION_GATES.items():
        if key in validation and validation[key] != expected:
            raise RetrievalV2ContractError(
                f"v2 build validation gate {key} is not {expected!r}"
            )
    if "review_mode" in validation and validation["review_mode"] != payload["review_mode"]:
        raise RetrievalV2ContractError("v2 build validation review_mode mismatch")
    count_fields = {
        "expected_segment_count": build["expected_segment_count"],
        "embedded_segment_count": build["embedded_segment_count"],
        "coverage_segment_count": coverage["completed_segment_count"],
    }
    for key, expected in count_fields.items():
        if key in validation and validation[key] != expected:
            raise RetrievalV2ContractError(
                f"v2 build validation count {key} does not match receipt"
            )


def build_retrieval_v2_contract_document(
    *,
    base_database_sha256: str,
    database_sha256: str,
    build_id: str,
    review_mode: str,
    model_contract: Mapping[str, Any],
    coverage: Mapping[str, Any],
    build: Mapping[str, Any],
    capabilities: Mapping[str, Any],
) -> dict[str, Any]:
    """Build and immediately validate a deterministic v2 contract document."""

    _require_sha256(base_database_sha256, label="base_database_sha256")
    _require_sha256(database_sha256, label="database_sha256")
    if not isinstance(build_id, str) or not build_id:
        raise RetrievalV2ContractError("build_id must be non-empty")
    if review_mode not in RETRIEVAL_V2_MODES:
        raise RetrievalV2ContractError("review_mode is not a v2 mode")
    payload: dict[str, Any] = {
        "schema_version": RETRIEVAL_V2_SCHEMA_VERSION,
        "format": RETRIEVAL_V2_CONTRACT_VERSION,
        "base_database_contract": RETRIEVAL_V2_DATABASE_CONTRACT,
        "base_database_sha256": base_database_sha256,
        "database_file": RETRIEVAL_V2_DATABASE_FILE,
        "database_sha256": database_sha256,
        "build_id": build_id,
        "review_mode": review_mode,
        "model": external_model_document(model_contract),
        "coverage": dict(coverage),
        "build": dict(build),
        "capabilities": dict(capabilities),
        "retrieval_contract_sha256": "0" * 64,
    }
    _assert_json_tree(payload)
    _validate_schema(payload)
    _validate_coverage(payload)
    _validate_build_receipt(payload)
    payload["retrieval_contract_sha256"] = canonical_sha256(
        {key: value for key, value in payload.items() if key != "retrieval_contract_sha256"}
    )
    return validate_retrieval_v2_contract_document(payload)


def validate_retrieval_v2_contract_document(
    payload: Mapping[str, Any],
    *,
    expected_base_database_sha256: str | None = None,
    expected_database_sha256: str | None = None,
    expected_build_id: str | None = None,
    expected_review_mode: str | None = None,
    expected_model_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one already-decoded v2 external contract object."""

    if not isinstance(payload, Mapping):
        raise RetrievalV2ContractError("v2 contract must be an object")
    try:
        value = dict(payload)
        _assert_json_tree(value)
        _validate_schema(value)
        if type(value["schema_version"]) is not int:
            raise RetrievalV2ContractError("v2 schema_version must be an integer")
        capabilities = value["capabilities"]
        if type(capabilities["candidate_search"]) is not bool:
            raise RetrievalV2ContractError("v2 candidate_search must be boolean")
        if type(capabilities["frozen_retrieval_v1_compatible"]) is not bool:
            raise RetrievalV2ContractError(
                "v2 frozen_retrieval_v1_compatible must be boolean"
            )
        unsigned = dict(value)
        claimed = unsigned.pop("retrieval_contract_sha256")
        if canonical_sha256(unsigned) != claimed:
            raise RetrievalV2ContractError("v2 contract content SHA mismatch")
        _normalise_model_contract(value["model"])
        _validate_coverage(value)
        _validate_build_receipt(value)
        if expected_base_database_sha256 is not None:
            _require_sha256(
                expected_base_database_sha256,
                label="expected_base_database_sha256",
            )
            if value["base_database_sha256"] != expected_base_database_sha256:
                raise RetrievalV2ContractError("v2 contract base database SHA mismatch")
        if expected_database_sha256 is not None:
            _require_sha256(expected_database_sha256, label="expected_database_sha256")
            if value["database_sha256"] != expected_database_sha256:
                raise RetrievalV2ContractError("v2 contract database SHA mismatch")
        if expected_build_id is not None and value["build_id"] != expected_build_id:
            raise RetrievalV2ContractError("v2 contract build_id mismatch")
        if expected_review_mode is not None and value["review_mode"] != expected_review_mode:
            raise RetrievalV2ContractError("v2 contract review_mode mismatch")
        if expected_model_contract is not None:
            if external_model_document(expected_model_contract) != value["model"]:
                raise RetrievalV2ContractError("v2 contract model mismatch")
    except RetrievalV2ContractError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise RetrievalV2ContractError("v2 contract cross-field validation failed") from exc
    return value


def validate_retrieval_v2_contract(
    payload: Mapping[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    """Stable short name for :func:`validate_retrieval_v2_contract_document`."""

    return validate_retrieval_v2_contract_document(payload, **kwargs)


def read_json_object(path: str | Path) -> dict[str, Any]:
    resolved = Path(path).expanduser()
    try:
        resolved = resolved.resolve(strict=True)
        return strict_json_object(resolved.read_bytes(), label=f"v2 JSON {resolved.name}")
    except OSError as exc:
        raise RetrievalV2ContractError(f"cannot read v2 JSON: {resolved}") from exc


def load_retrieval_v2_contract(path: str | Path) -> dict[str, Any]:
    """Load a contract through the strict byte decoder, then validate it."""

    return validate_retrieval_v2_contract_document(read_json_object(path))


def v2_build_id(
    *,
    base_database_sha256: str,
    model_contract: Mapping[str, Any],
    review_mode: str,
) -> str:
    _require_sha256(base_database_sha256, label="base_database_sha256")
    if review_mode not in RETRIEVAL_V2_MODES:
        raise RetrievalV2ContractError("review_mode is not a v2 mode")
    frozen = freeze_model_contract(model_contract)
    return canonical_sha256(
        {
            "kind": RETRIEVAL_V2_CONTRACT_VERSION,
            "base_database_sha256": base_database_sha256,
            "model_contract_sha256": canonical_sha256(frozen),
            "review_mode": review_mode,
        }
    )


# The following constants describe the frozen storage layout without importing
# its v1 validator.  They are used only to inspect a candidate copy read-only.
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
RETRIEVAL_TABLE_COLUMNS = {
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
RETRIEVAL_BUILD_RECEIPT_COLUMNS = RETRIEVAL_TABLE_COLUMNS[
    "native_video_retrieval_builds"
]
REQUIRED_STORAGE_TABLES = set(BASE_TABLES) | set(RETRIEVAL_TABLE_COLUMNS)


def _quoted_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _open_immutable(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _require_regular_file(path: Path, *, label: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise RetrievalV2DeliveryError(f"{label} must be a regular file")


def _require_no_sqlite_sidecars(path: Path, *, label: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if os.path.lexists(sidecar):
            raise RetrievalV2DeliveryError(f"{label} has an unexpected SQLite sidecar")


def _encoded_sqlite_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$blob": bytes(value).hex()}
    if isinstance(value, float) and not math.isfinite(value):
        raise RetrievalV2DeliveryError("SQLite base table contains non-finite REAL")
    return value


def base_content_sha256(connection: sqlite3.Connection) -> str:
    """Hash the frozen v9-r2 logical tables, independent of row order."""

    digest = hashlib.sha256()
    for table in sorted(BASE_TABLES):
        columns = [
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quoted_identifier(table)})"
            )
        ]
        if not columns:
            raise RetrievalV2DeliveryError(f"missing base table: {table}")
        digest.update(
            canonical_json_bytes({"table": table, "columns": columns}) + b"\n"
        )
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
    digest = hashlib.sha256()
    for row in connection.execute(
        "SELECT run_id, parsed_output_json FROM native_video_runs ORDER BY run_id"
    ):
        digest.update(canonical_json_bytes([row[0], row[1]]) + b"\n")
    return digest.hexdigest()


def _verify_storage_schema(connection: sqlite3.Connection) -> None:
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing = sorted(REQUIRED_STORAGE_TABLES - tables)
    if missing:
        raise RetrievalV2DeliveryError(
            "v2 storage schema is missing tables: " + ", ".join(missing)
        )
    for table, expected in RETRIEVAL_TABLE_COLUMNS.items():
        actual = tuple(
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quoted_identifier(table)})"
            )
        )
        if actual != expected:
            raise RetrievalV2DeliveryError(
                f"{table} columns do not match frozen retrieval storage"
            )
    index_columns = tuple(
        str(row[2])
        for row in connection.execute(
            "PRAGMA index_info(native_video_segment_embeddings_model)"
        )
    )
    if index_columns != ("model_key", "clip_id", "attempt_id", "segment_index"):
        raise RetrievalV2DeliveryError("v2 storage retrieval index is malformed")


def _model_contract_from_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        raw = strict_json_object(
            row["contract_json"], label="v2 storage model contract_json"
        )
        base = _normalise_model_contract(raw)
    except (RetrievalV2ContractError, TypeError, ValueError) as exc:
        raise RetrievalV2DeliveryError("v2 storage model contract is invalid") from exc
    mirrored = {
        field: (bool(row[field]) if field == "l2_normalized" else row[field])
        for field in MODEL_CONTRACT_FIELDS
    }
    if raw != mirrored:
        raise RetrievalV2DeliveryError("v2 storage model contract_json does not mirror its row")
    key = canonical_sha256(base)
    if row["model_key"] != key or row["contract_sha256"] != key:
        raise RetrievalV2DeliveryError("v2 storage model key/contract SHA mismatch")
    return base


def _build_receipt_payload(row: sqlite3.Row) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for column in RETRIEVAL_BUILD_RECEIPT_COLUMNS:
        if column == "receipt_sha256":
            continue
        value = row[column]
        if column == "validation_json":
            value = strict_json_object(value, label="v2 storage validation_json")
        payload[column] = value
    return payload


def _validate_vector(blob: Any, expected_sha256: Any, dimension: int) -> float:
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    if not isinstance(blob, bytes) or len(blob) != dimension * 2:
        raise RetrievalV2DeliveryError("v2 vector BLOB length does not match embedding_dim")
    if expected_sha256 != hashlib.sha256(blob).hexdigest():
        raise RetrievalV2DeliveryError("v2 vector BLOB SHA-256 mismatch")
    try:
        values = struct.unpack(f"<{dimension}e", blob)
    except struct.error as exc:
        raise RetrievalV2DeliveryError("v2 vector BLOB is not float16-le") from exc
    if not all(math.isfinite(value) for value in values):
        raise RetrievalV2DeliveryError("v2 vector contains NaN or Inf")
    norm = math.sqrt(sum(float(value) * float(value) for value in values))
    if not 1.0 - FLOAT16_L2_NORM_TOLERANCE <= norm <= 1.0 + FLOAT16_L2_NORM_TOLERANCE:
        raise RetrievalV2DeliveryError(f"v2 vector L2 norm is outside bounds: {norm}")
    return norm


def _role_report_schema(sample_count: int) -> dict[str, Any]:
    if type(sample_count) is not int or not 1 <= sample_count <= 32:
        raise RetrievalV2DeliveryError("v2 role report sample_count is invalid")
    frame_ids = [f"f{index:03d}" for index in range(sample_count)]
    short_string = {"type": "string", "maxLength": 80}
    event_string = {"type": "string", "maxLength": 120}
    narrative = {
        "summary": {"type": "string", "maxLength": 140},
        "subjects": {"type": "array", "maxItems": 5, "items": short_string},
        "actions": {"type": "array", "maxItems": 5, "items": short_string},
        "scene": {
            "type": "object",
            "properties": {
                "setting": short_string,
                "indoor_outdoor": {
                    "type": "string",
                    "enum": list(ROLE_REPORT_CLAIM_VALUE_ENUMS["indoor_outdoor"]),
                },
                "day_night": {
                    "type": "string",
                    "enum": list(ROLE_REPORT_CLAIM_VALUE_ENUMS["day_night"]),
                },
                "weather": short_string,
            },
            "required": list(ROLE_REPORT_SCENE_KEYS),
            "additionalProperties": False,
        },
        "temporal_segments": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "visible_event": event_string,
                    "subjects": {
                        "type": "array",
                        "maxItems": 5,
                        "items": short_string,
                    },
                    "actions": {
                        "type": "array",
                        "maxItems": 5,
                        "items": short_string,
                    },
                    "confidence": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                    },
                },
                "required": [
                    "start_seconds",
                    "end_seconds",
                    "visible_event",
                    "subjects",
                    "actions",
                    "confidence",
                ],
                "additionalProperties": False,
            },
        },
        "composition": {
            "type": "object",
            "properties": {
                key: short_string for key in ROLE_REPORT_COMPOSITION_KEYS
            },
            "required": list(ROLE_REPORT_COMPOSITION_KEYS),
            "additionalProperties": False,
        },
        "camera_movement": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "properties": {
                    "type": short_string,
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "direction": short_string,
                    "evidence": event_string,
                    "confidence": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                    },
                },
                "required": list(ROLE_REPORT_MOVEMENT_KEYS),
                "additionalProperties": False,
            },
        },
        "lighting": {"type": "array", "maxItems": 5, "items": short_string},
        "visible_text": {"type": "array", "maxItems": 5, "items": short_string},
        "quality_issues": {"type": "array", "maxItems": 5, "items": short_string},
        "best_moments": {"type": "array", "maxItems": 5, "items": short_string},
        "editorial_uses": {"type": "array", "maxItems": 5, "items": short_string},
        "audio_status": {"type": "string", "enum": ["audio_not_reviewed"]},
        "uncertainties": {"type": "array", "maxItems": 5, "items": short_string},
    }
    return {
        "type": "object",
        "properties": {
            "frame_reads": {
                "type": "array",
                "minItems": sample_count,
                "maxItems": sample_count,
                "items": {
                    "type": "object",
                    "properties": {
                        "frame_id": {"type": "string", "enum": frame_ids},
                        "observation": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 120,
                        },
                    },
                    "required": ["frame_id", "observation"],
                    "additionalProperties": False,
                },
            },
            "claims": {
                "type": "object",
                "properties": {
                    field: {"type": "string", "enum": list(values)}
                    for field, values in ROLE_REPORT_CLAIM_VALUE_ENUMS.items()
                },
                "required": list(ROLE_REPORT_CLAIM_FIELDS),
                "additionalProperties": False,
            },
            "claim_evidence": {
                "type": "object",
                "properties": {
                    field: {
                        "type": "array",
                        "uniqueItems": True,
                        "items": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": sample_count - 1,
                        },
                    }
                    for field in ROLE_REPORT_CLAIM_FIELDS
                },
                "required": list(ROLE_REPORT_CLAIM_FIELDS),
                "additionalProperties": False,
            },
            "semantic_labels": {
                "type": "array",
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {
                            "type": "string",
                            "enum": sorted(ROLE_REPORT_SEMANTIC_LABELS),
                        },
                        "sample_indices": {
                            "type": "array",
                            "minItems": 1,
                            "uniqueItems": True,
                            "items": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": sample_count - 1,
                            },
                        },
                    },
                    "required": ["label", "sample_indices"],
                    "additionalProperties": False,
                },
            },
            **narrative,
        },
        "required": list(ROLE_REPORT_REQUIRED_KEYS),
        "additionalProperties": False,
    }


def _report_string_length(value: Any, *, path: str, maximum: int) -> None:
    if not isinstance(value, str) or len(value) > maximum:
        raise RetrievalV2DeliveryError(
            f"v2 role report {path} must be a string of at most {maximum} characters"
        )


def _report_indices(
    value: Any,
    *,
    path: str,
    sample_count: int,
) -> list[int]:
    if not isinstance(value, list) or any(
        type(item) is not int for item in value
    ):
        raise RetrievalV2DeliveryError(f"v2 role report {path} must be integer indices")
    if value != sorted(set(value)):
        raise RetrievalV2DeliveryError(
            f"v2 role report {path} must be sorted and unique"
        )
    if any(item < 0 or item >= sample_count for item in value):
        raise RetrievalV2DeliveryError(f"v2 role report {path} contains an out-of-range index")
    return value


def _validate_role_report(
    row: sqlite3.Row,
    report: Mapping[str, Any],
    *,
    role: str,
    duration: float,
) -> None:
    sample_count = row["sample_count"]
    if type(sample_count) is not int or not 1 <= sample_count <= 32:
        raise RetrievalV2DeliveryError(
            f"v2 {role} run sample receipt is invalid"
        )
    try:
        validate_schema(dict(report), _role_report_schema(sample_count))
    except ContractSchemaError as exc:
        raise RetrievalV2DeliveryError(
            f"v2 {role} parsed report does not satisfy the role schema"
        ) from exc

    frame_ids = tuple(f"f{index:03d}" for index in range(sample_count))
    actual_frame_ids = tuple(item["frame_id"] for item in report["frame_reads"])
    if actual_frame_ids != frame_ids:
        raise RetrievalV2DeliveryError(
            f"v2 {role} parsed report frame_ids are not exact and ordered"
        )
    _report_string_length(report["summary"], path="summary", maximum=140)
    if not report["summary"].strip() or report["summary"].strip().lower() in ROLE_REPORT_PLACEHOLDER_VALUES:
        raise RetrievalV2DeliveryError(f"v2 {role} parsed report summary is incomplete")

    for index, item in enumerate(report["frame_reads"]):
        _report_string_length(
            item["observation"],
            path=f"frame_reads[{index}].observation",
            maximum=120,
        )
        if not item["observation"].strip():
            raise RetrievalV2DeliveryError(
                f"v2 {role} parsed report frame observation is empty"
            )

    for key in (
        "subjects",
        "actions",
        "lighting",
        "visible_text",
        "quality_issues",
        "best_moments",
        "editorial_uses",
        "uncertainties",
    ):
        for index, value in enumerate(report[key]):
            _report_string_length(value, path=f"{key}[{index}]", maximum=80)

    for key in ROLE_REPORT_SCENE_KEYS:
        _report_string_length(report["scene"][key], path=f"scene.{key}", maximum=80)
    for key in ROLE_REPORT_COMPOSITION_KEYS:
        _report_string_length(
            report["composition"][key],
            path=f"composition.{key}",
            maximum=80,
        )
        if (
            not report["composition"][key].strip()
            or report["composition"][key].strip().lower()
            in ROLE_REPORT_PLACEHOLDER_VALUES
        ):
            raise RetrievalV2DeliveryError(
                f"v2 {role} parsed report composition.{key} is incomplete"
            )

    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        raise RetrievalV2DeliveryError(f"v2 {role} run duration is invalid")
    duration = float(duration)
    if not math.isfinite(duration) or duration <= 0:
        raise RetrievalV2DeliveryError(f"v2 {role} run duration is invalid")
    ranges: list[tuple[float, float]] = []
    for index, segment in enumerate(report["temporal_segments"]):
        start = segment["start_seconds"]
        end = segment["end_seconds"]
        if (
            isinstance(start, bool)
            or not isinstance(start, (int, float))
            or not math.isfinite(start)
            or isinstance(end, bool)
            or not isinstance(end, (int, float))
            or not math.isfinite(end)
            or start < 0
            or end < 0
            or start > end
            or end > duration + 1e-6
            or end <= start + 1e-6
        ):
            raise RetrievalV2DeliveryError(
                f"v2 {role} temporal_segments[{index}] has an invalid range"
            )
        _report_string_length(
            segment["visible_event"],
            path=f"temporal_segments[{index}].visible_event",
            maximum=120,
        )
        ranges.append((float(start), float(end)))
    if abs(ranges[0][0]) > 1e-4 or abs(ranges[-1][1] - duration) > 1e-4:
        raise RetrievalV2DeliveryError(
            f"v2 {role} temporal_segments do not cover the run duration"
        )
    for index in range(1, len(ranges)):
        if ranges[index][0] < ranges[index - 1][1] - 1e-4:
            raise RetrievalV2DeliveryError(
                f"v2 {role} temporal_segments overlap"
            )
        if ranges[index][0] > ranges[index - 1][1] + 1e-4:
            raise RetrievalV2DeliveryError(
                f"v2 {role} temporal_segments contain a gap"
            )
    for index, movement in enumerate(report["camera_movement"]):
        _report_string_length(
            movement["type"],
            path=f"camera_movement[{index}].type",
            maximum=80,
        )
        _report_string_length(
            movement["direction"],
            path=f"camera_movement[{index}].direction",
            maximum=80,
        )
        _report_string_length(
            movement["evidence"],
            path=f"camera_movement[{index}].evidence",
            maximum=120,
        )
        if not movement["evidence"].strip():
            raise RetrievalV2DeliveryError(
                f"v2 {role} camera movement evidence is empty"
            )
        start = movement["start_seconds"]
        end = movement["end_seconds"]
        if (
            isinstance(start, bool)
            or not isinstance(start, (int, float))
            or not math.isfinite(start)
            or isinstance(end, bool)
            or not isinstance(end, (int, float))
            or not math.isfinite(end)
            or start < 0
            or end < 0
            or start > end
            or end > duration + 1e-6
        ):
            raise RetrievalV2DeliveryError(
                f"v2 {role} camera movement range is invalid"
            )

    claims = report["claims"]
    evidence = report["claim_evidence"]
    all_indices = list(range(sample_count))
    for field in ROLE_REPORT_CLAIM_FIELDS:
        value = claims[field]
        indices = _report_indices(
            evidence[field],
            path=f"claim_evidence.{field}",
            sample_count=sample_count,
        )
        if value == "unknown" and indices:
            raise RetrievalV2DeliveryError(
                f"v2 {role} claim evidence is non-empty for unknown {field}"
            )
        if value in {"absent", "static"} and indices != all_indices:
            raise RetrievalV2DeliveryError(
                f"v2 {role} claim evidence does not cover {field}"
            )
        if value in {"moving", "mixed"} and len(indices) < 2:
            raise RetrievalV2DeliveryError(
                f"v2 {role} claim evidence is insufficient for {field}"
            )
        if value not in {"unknown", "absent", "static", "moving", "mixed"} and not indices:
            raise RetrievalV2DeliveryError(
                f"v2 {role} claim evidence is missing for {field}"
            )

    labels = report["semantic_labels"]
    label_names = [item["label"] for item in labels]
    if label_names != sorted(set(label_names)):
        raise RetrievalV2DeliveryError(
            f"v2 {role} semantic_labels are not sorted and unique"
        )
    for index, item in enumerate(labels):
        _report_indices(
            item["sample_indices"],
            path=f"semantic_labels[{index}].sample_indices",
            sample_count=sample_count,
        )

    if report["scene"]["indoor_outdoor"] != claims["indoor_outdoor"]:
        raise RetrievalV2DeliveryError(
            f"v2 {role} scene.indoor_outdoor is not bound to claims"
        )
    if report["scene"]["day_night"] != claims["day_night"]:
        raise RetrievalV2DeliveryError(
            f"v2 {role} scene.day_night is not bound to claims"
        )
    if claims["burned_in_text"] == "present" and not report["visible_text"]:
        raise RetrievalV2DeliveryError(
            f"v2 {role} burned_in_text=present lacks visible_text"
        )
    if claims["severe_quality_issue"] == "present" and not report["quality_issues"]:
        raise RetrievalV2DeliveryError(
            f"v2 {role} severe_quality_issue=present lacks quality_issues"
        )
    if claims["people_presence"] == "present" and claims["visual_content_presence"] != "present":
        raise RetrievalV2DeliveryError(
            f"v2 {role} people_presence is not grounded in visual content"
        )
    if claims["burned_in_text"] == "present" and claims["visual_content_presence"] != "present":
        raise RetrievalV2DeliveryError(
            f"v2 {role} burned_in_text is not grounded in visual content"
        )
    if claims["visual_content_presence"] == "absent":
        if claims["people_presence"] != "absent" or claims["burned_in_text"] != "absent":
            raise RetrievalV2DeliveryError(
                f"v2 {role} absent visual content has contradictory claims"
            )
        if any(
            report[key]
            for key in (
                "subjects",
                "actions",
                "semantic_labels",
                "visible_text",
                "lighting",
                "best_moments",
                "editorial_uses",
            )
        ):
            raise RetrievalV2DeliveryError(
                f"v2 {role} absent visual content has narrative claims"
            )
    if report["audio_status"] != "audio_not_reviewed":
        raise RetrievalV2DeliveryError(
            f"v2 {role} audio_status is not audio_not_reviewed"
        )


def _error_json_is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip() or value.strip() in {"null", "{}", "[]"}
    return False


def _validate_runtime_binding(
    row: sqlite3.Row,
    runtime: Mapping[str, Any],
    *,
    role: str,
    review_mode: str,
) -> None:
    schema_sha = row["schema_sha256"]
    _require_sha256(schema_sha, label=f"v2 {role} schema_sha256")
    # Current Windows v9 stores the generation config directly in
    # runtime_config_json.  Also accept the wrapped form used by older
    # receiver fixtures, but bind the same identity fields in either form.
    nested_config = runtime.get("config")
    if nested_config is None:
        config = runtime
        if "schema_sha256" in runtime and runtime["schema_sha256"] != schema_sha:
            raise RetrievalV2DeliveryError(f"v2 {role} runtime schema hash is not bound")
    elif isinstance(nested_config, Mapping):
        config = nested_config
        if runtime.get("schema_sha256") != schema_sha:
            raise RetrievalV2DeliveryError(f"v2 {role} runtime schema hash is not bound")
    else:
        raise RetrievalV2DeliveryError(f"v2 {role} runtime config is invalid")
    if config.get("role_schema_sha256") != schema_sha:
        raise RetrievalV2DeliveryError(f"v2 {role} nested schema hash is not bound")
    for field in ("role", "model_id", "model_revision"):
        expected = role if field == "role" else row[field]
        if str(config.get(field)) != str(expected):
            raise RetrievalV2DeliveryError(
                f"v2 {role} runtime config {field} is not bound"
            )
    if config.get("segment_plan_sha256") != row["segment_plan_sha256"]:
        raise RetrievalV2DeliveryError(
            f"v2 {role} runtime segment plan is not bound"
        )
    if "review_mode" in runtime and "review_mode" in config:
        if runtime["review_mode"] != config["review_mode"]:
            raise RetrievalV2DeliveryError(
                f"v2 {role} runtime review_mode fields disagree"
            )
    if "review_mode" in runtime and runtime["review_mode"] != review_mode:
        raise RetrievalV2DeliveryError(f"v2 {role} review_mode does not match contract")
    if "review_mode" in config and config["review_mode"] != review_mode:
        raise RetrievalV2DeliveryError(f"v2 {role} nested review_mode does not match contract")


def _run_model_and_report(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    role: str,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    review_mode: str,
    test_only_allow_synthetic_fixture: bool,
) -> tuple[sqlite3.Row, dict[str, Any]]:
    row = connection.execute(
        "SELECT * FROM native_video_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if row is None:
        raise RetrievalV2DeliveryError(f"v2 coverage run is missing: {run_id}")
    if (
        row["role"] != role
        or row["clip_id"] != clip_id
        or row["attempt_id"] != attempt_id
        or row["chunk_id"] != chunk_id
    ):
        raise RetrievalV2DeliveryError(f"v2 coverage run identity mismatch: {run_id}")
    if row["status"] != "parsed":
        raise RetrievalV2DeliveryError(
            f"v2 {role} required run is not successfully parsed"
        )
    if not _error_json_is_empty(row["error_json"]):
        raise RetrievalV2DeliveryError(f"v2 {role} required run contains an error")
    try:
        report = strict_json_object(
            row["parsed_output_json"], label=f"v2 {role} parsed report"
        )
        runtime = strict_json_object(
            row["runtime_config_json"], label=f"v2 {role} runtime config"
        )
    except (RetrievalV2ContractError, TypeError, ValueError) as exc:
        raise RetrievalV2DeliveryError(f"v2 {role} report/runtime is invalid") from exc
    top_mode = runtime.get("review_mode")
    nested_config = runtime.get("config")
    nested_mode = (
        nested_config.get("review_mode")
        if isinstance(nested_config, Mapping)
        else None
    )
    if top_mode is not None and nested_mode is not None and top_mode != nested_mode:
        raise RetrievalV2DeliveryError(f"v2 {role} runtime review_mode fields disagree")
    stored_mode = top_mode if top_mode is not None else nested_mode
    if stored_mode is not None and stored_mode != review_mode:
        raise RetrievalV2DeliveryError(f"v2 {role} review_mode does not match contract")
    if not isinstance(row["model_id"], str) or not row["model_id"]:
        raise RetrievalV2DeliveryError(f"v2 {role} model_id is empty")
    if not isinstance(row["model_revision"], str) or not row["model_revision"]:
        raise RetrievalV2DeliveryError(f"v2 {role} model_revision is empty")
    chunk = connection.execute(
        "SELECT start_seconds, end_seconds FROM native_video_chunks WHERE chunk_id=?",
        (chunk_id,),
    ).fetchone()
    if chunk is None:
        raise RetrievalV2DeliveryError(f"v2 {role} run chunk is missing")
    try:
        chunk_duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
    except (TypeError, ValueError) as exc:
        raise RetrievalV2DeliveryError(f"v2 {role} run chunk duration is invalid") from exc
    _validate_role_report(row, report, role=role, duration=chunk_duration)
    if not test_only_allow_synthetic_fixture:
        _validate_runtime_binding(
            row,
            runtime,
            role=role,
            review_mode=review_mode,
        )
    return row, report


def _persisted_conflicts(
    connection: sqlite3.Connection,
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
) -> list[dict[str, str]]:
    rows = connection.execute(
        """
        SELECT kind, field, detail
        FROM native_video_conflicts
        WHERE clip_id=? AND attempt_id=? AND chunk_id=?
        ORDER BY conflict_index
        """,
        (clip_id, attempt_id, chunk_id),
    ).fetchall()
    conflicts: list[dict[str, str]] = []
    for row in rows:
        kind = str(row["kind"])
        field = str(row["field"])
        detail = str(row["detail"])
        if kind not in {"hard", "soft", "provenance"} or not field or not detail:
            raise RetrievalV2DeliveryError("v2 persisted conflict identity is invalid")
        conflicts.append({"kind": kind, "field": field, "detail": detail})
    return conflicts


def _database_coverage(
    connection: sqlite3.Connection,
    *,
    review_mode: str,
    test_only_allow_synthetic_fixture: bool,
) -> tuple[dict[str, Any], dict[tuple[str, str, int], sqlite3.Row]]:
    rows = connection.execute(
        """
        SELECT
            s.clip_id, s.attempt_id, s.segment_index, s.provenance_json,
            i.source_sha256 AS index_source_sha256,
            i.editing_status, i.semantic_status
        FROM native_video_editing_segments AS s
        JOIN native_video_editing_indexes AS i
          ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
        WHERE i.is_current=1 AND i.editing_status!='technical_failure'
        ORDER BY s.clip_id, s.attempt_id, s.segment_index
        """
    ).fetchall()
    if review_mode == "fast":
        base_roles = ("generator",)
    else:
        base_roles = ("generator", "blind_reviewer")
    coverage_segments: list[dict[str, Any]] = []
    segment_rows: dict[tuple[str, str, int], sqlite3.Row] = {}
    for segment in rows:
        clip_id = str(segment["clip_id"])
        attempt_id = str(segment["attempt_id"])
        segment_index = int(segment["segment_index"])
        identity = (clip_id, attempt_id, segment_index)
        segment_rows[identity] = segment
        attempt = connection.execute(
            "SELECT * FROM native_video_attempts WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if attempt is None or attempt["clip_id"] != clip_id:
            raise RetrievalV2DeliveryError(f"v2 coverage attempt is missing: {identity}")
        chunk = connection.execute(
            """
            SELECT * FROM native_video_chunks
            WHERE clip_id=? AND attempt_id=? AND chunk_index=?
            """,
            (clip_id, attempt_id, segment_index),
        ).fetchone()
        if chunk is None:
            raise RetrievalV2DeliveryError(f"v2 coverage chunk is missing: {identity}")
        pointers = {
            "generator": chunk["generator_run_id"],
            "blind_reviewer": chunk["reviewer_run_id"],
            "adjudicator": chunk["adjudicator_run_id"],
        }
        if review_mode == "fast" and any(pointers[role] for role in ("blind_reviewer", "adjudicator")):
            raise RetrievalV2DeliveryError("fast v2 storage contains an unexpected review run")
        if review_mode == "standard" and pointers["adjudicator"]:
            raise RetrievalV2DeliveryError("standard v2 storage contains an adjudicator run")
        role_models: dict[str, dict[str, str]] = {}
        reports: dict[str, dict[str, Any]] = {}
        run_ids: dict[str, str] = {}
        for role in base_roles:
            run_id = pointers[role]
            if not isinstance(run_id, str) or not run_id:
                raise RetrievalV2DeliveryError(f"v2 coverage lacks required role: {identity}:{role}")
            row, report = _run_model_and_report(
                connection,
                run_id,
                role=role,
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=str(chunk["chunk_id"]),
                review_mode=review_mode,
                test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
            )
            run_ids[role] = run_id
            reports[role] = report
            role_models[role] = {
                "model_id": str(row["model_id"]),
                "model_revision": str(row["model_revision"]),
            }
        conflicts = _persisted_conflicts(
            connection,
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=str(chunk["chunk_id"]),
        )
        reasons = canonical_adjudication_reasons(
            review_mode=review_mode,
            conflicts=conflicts,
            generator=reports.get("generator"),
            reviewer=reports.get("blind_reviewer"),
        )
        adjudicator_required = review_mode == "conflict_review" and bool(reasons)
        if adjudicator_required:
            run_id = pointers["adjudicator"]
            if not isinstance(run_id, str) or not run_id:
                raise RetrievalV2DeliveryError("conflict_review lacks required adjudicator")
            row, _report = _run_model_and_report(
                connection,
                run_id,
                role="adjudicator",
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=str(chunk["chunk_id"]),
                review_mode=review_mode,
                test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
            )
            run_ids["adjudicator"] = run_id
            role_models["adjudicator"] = {
                "model_id": str(row["model_id"]),
                "model_revision": str(row["model_revision"]),
            }
        elif pointers["adjudicator"]:
            raise RetrievalV2DeliveryError("v2 storage has an unnecessary adjudicator")
        observed_roles = {
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT role FROM native_video_runs WHERE attempt_id=? AND chunk_id=?",
                (attempt_id, str(chunk["chunk_id"])),
            )
        }
        if observed_roles != set(run_ids):
            raise RetrievalV2DeliveryError("v2 storage observed roles do not match mode coverage")
        conflict_count = sum(1 for conflict in conflicts if conflict["kind"] in {"hard", "soft"})
        semantic_status, editing_status = segment_status_from_evidence(
            review_mode=review_mode,
            reasons=reasons,
            clip_semantic_status=str(segment["semantic_status"]),
            clip_editing_status=str(segment["editing_status"]),
        )
        auto_edit_eligible = (
            review_mode != "fast"
            and semantic_status == "machine_reviewed"
            and editing_status == "index_ready"
            and conflict_count == 0
            and not reasons
        )
        coverage_segments.append(
            {
                "clip_id": clip_id,
                "attempt_id": attempt_id,
                "segment_index": segment_index,
                "required_roles": list(run_ids),
                "completed_roles": list(run_ids),
                "run_ids": run_ids,
                "role_models": role_models,
                "conflict_count": conflict_count,
                "adjudication_reasons": list(reasons),
                "adjudicator_required": adjudicator_required,
                "auto_edit_eligible": auto_edit_eligible,
                "semantic_status": semantic_status,
                "editing_status": editing_status,
            }
        )
    return {
        "required_segment_count": len(coverage_segments),
        "completed_segment_count": len(coverage_segments),
        "segments": coverage_segments,
    }, segment_rows


def _validate_database_contents(
    path: Path,
    external: Mapping[str, Any],
    *,
    test_only_allow_synthetic_fixture: bool,
) -> dict[str, Any]:
    before_size = path.stat().st_size
    before_sha = sha256_file(path)
    if before_sha != external["database_sha256"]:
        raise RetrievalV2DeliveryError(
            "v2 external contract database SHA does not match file"
        )
    _require_no_sqlite_sidecars(path, label="v2 database")
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_immutable(path)
        _verify_storage_schema(connection)
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or foreign_keys:
            raise RetrievalV2DeliveryError("v2 SQLite integrity or foreign-key check failed")

        builds = connection.execute(
            "SELECT * FROM native_video_retrieval_builds"
        ).fetchall()
        accepted_builds = [row for row in builds if row["status"] == "accepted"]
        if len(builds) != 1 or len(accepted_builds) != 1:
            raise RetrievalV2DeliveryError(
                "v2 database must contain exactly one accepted build"
            )
        build = accepted_builds[0]
        if build["contract_version"] != "native-video-retrieval-contract-1":
            raise RetrievalV2DeliveryError(
                "v2 storage row must retain the frozen v1 storage marker"
            )
        if build["build_id"] != external["build_id"]:
            raise RetrievalV2DeliveryError("v2 build_id does not match database")
        if not isinstance(build["receipt_sha256"], str) or not SHA256_RE.fullmatch(
            build["receipt_sha256"]
        ):
            raise RetrievalV2DeliveryError("v2 accepted build receipt SHA is invalid")
        try:
            validation = strict_json_object(
                build["validation_json"], label="v2 accepted build validation_json"
            )
        except (RetrievalV2ContractError, TypeError, ValueError) as exc:
            raise RetrievalV2DeliveryError("v2 accepted build validation_json is invalid") from exc
        if canonical_sha256(_build_receipt_payload(build)) != build["receipt_sha256"]:
            raise RetrievalV2DeliveryError("v2 accepted build receipt SHA mismatch")

        model_rows = connection.execute(
            "SELECT * FROM native_video_retrieval_models"
        ).fetchall()
        if len(model_rows) != 1:
            raise RetrievalV2DeliveryError("v2 database must contain exactly one model row")
        model_row = model_rows[0]
        model_contract = _model_contract_from_row(model_row)
        external_model = external_model_document(model_contract)
        if external_model != external["model"]:
            raise RetrievalV2DeliveryError("v2 external model contract does not match database")
        if build["model_key"] != model_row["model_key"]:
            raise RetrievalV2DeliveryError("v2 build/model key mismatch")
        if build["model_contract_sha256"] != canonical_sha256(model_contract):
            raise RetrievalV2DeliveryError("v2 build/model contract SHA mismatch")

        coverage, segment_rows = _database_coverage(
            connection,
            review_mode=str(external["review_mode"]),
            test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
        )
        if coverage != external["coverage"]:
            raise RetrievalV2DeliveryError("v2 external coverage does not match database")
        expected_identities = set(segment_rows)
        embedding_rows = connection.execute(
            """
            SELECT * FROM native_video_segment_embeddings
            ORDER BY clip_id, attempt_id, segment_index, model_key
            """
        ).fetchall()
        actual_identities = {
            (str(row["clip_id"]), str(row["attempt_id"]), int(row["segment_index"]))
            for row in embedding_rows
        }
        if len(embedding_rows) != len(expected_identities) or actual_identities != expected_identities:
            raise RetrievalV2DeliveryError("v2 embeddings do not exactly cover current segments")
        norms: list[float] = []
        for embedding in embedding_rows:
            identity = (
                str(embedding["clip_id"]),
                str(embedding["attempt_id"]),
                int(embedding["segment_index"]),
            )
            segment = segment_rows[identity]
            if embedding["model_key"] != model_row["model_key"]:
                raise RetrievalV2DeliveryError("v2 embedding model_key mismatch")
            if embedding["build_id"] != build["build_id"]:
                raise RetrievalV2DeliveryError("v2 embedding build_id mismatch")
            if embedding["source_sha256"] != segment["index_source_sha256"]:
                raise RetrievalV2DeliveryError("v2 embedding source SHA mismatch")
            norms.append(
                _validate_vector(
                    embedding["vector_blob"],
                    embedding["vector_sha256"],
                    int(model_contract["embedding_dim"]),
                )
            )
            try:
                provenance = strict_json_object(
                    segment["provenance_json"], label="v2 segment provenance"
                )
            except (RetrievalV2ContractError, TypeError, ValueError) as exc:
                raise RetrievalV2DeliveryError("v2 segment provenance is invalid") from exc
            chunk_id = provenance.get("chunk_id")
            if not isinstance(chunk_id, str) or not chunk_id:
                raise RetrievalV2DeliveryError("v2 segment provenance lacks chunk_id")
            sample_rows = connection.execute(
                """
                SELECT sample_plan_sha256, sample_count
                FROM native_video_runs
                WHERE attempt_id=? AND chunk_id=?
                  AND sample_plan_sha256 IS NOT NULL AND sample_count IS NOT NULL
                """,
                (identity[1], chunk_id),
            ).fetchall()
            bindings = {
                (str(row[0]), int(row[1])) for row in sample_rows
            }
            if len(bindings) != 1:
                raise RetrievalV2DeliveryError("v2 segment has no unique sample receipt")
            sample_plan, sample_count = next(iter(bindings))
            if (
                embedding["sample_plan_sha256"] != sample_plan
                or int(embedding["sample_count"]) != sample_count
            ):
                raise RetrievalV2DeliveryError("v2 embedding sample receipt mismatch")

        run_count = int(
            connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        )
        actual_base = base_content_sha256(connection)
        actual_parsed = parsed_outputs_sha256(connection)
        if not (
            build["source_database_sha256_before"]
            == build["source_database_sha256_after"]
            == external["base_database_sha256"]
            and build["base_content_sha256_before"]
            == build["base_content_sha256_after"]
            == actual_base
            and build["model_run_count_before"]
            == build["model_run_count_after"]
            == run_count
            and build["parsed_outputs_sha256_before"]
            == build["parsed_outputs_sha256_after"]
            == actual_parsed
            and int(build["expected_segment_count"]) == len(expected_identities)
            and int(build["embedded_segment_count"]) == len(embedding_rows)
            and int(build["failed_segment_count"]) == 0
        ):
            raise RetrievalV2DeliveryError("v2 accepted build receipt does not match database")

        # The database receipt is the source of truth for the detailed markers;
        # the external receipt must carry the same closed production claims.
        required_markers = {
            "accepted": True,
            "v2_accepted": True,
            "fake_vectors": False,
            "non_production": False,
            "production_vectors": True,
            "pixel_replay_verified": True,
            "structural_pass": True,
            "frozen_retrieval_v1_compatible": False,
        }
        for key, expected in required_markers.items():
            if validation.get(key) is not expected:
                raise RetrievalV2DeliveryError(
                    f"v2 database validation marker {key} is not {expected!r}"
                )
        for key, expected in FROZEN_VALIDATION_GATES.items():
            if key in validation and validation[key] != expected:
                raise RetrievalV2DeliveryError(
                    f"v2 database validation gate {key} is not {expected!r}"
                )
        if validation.get("review_mode", external["review_mode"]) != external["review_mode"]:
            raise RetrievalV2DeliveryError("v2 database validation review_mode mismatch")
        if validation.get("actual_embedding_count", len(embedding_rows)) != len(embedding_rows):
            raise RetrievalV2DeliveryError("v2 database validation embedding count mismatch")
        if validation.get("coverage_segment_count", len(expected_identities)) != len(expected_identities):
            raise RetrievalV2DeliveryError("v2 database validation coverage count mismatch")
        build_metadata = external["build"]
        for key in (
            "status",
            "source_database_sha256_before",
            "source_database_sha256_after",
            "base_content_sha256_before",
            "base_content_sha256_after",
            "model_run_count_before",
            "model_run_count_after",
            "parsed_outputs_sha256_before",
            "parsed_outputs_sha256_after",
            "expected_segment_count",
            "embedded_segment_count",
            "failed_segment_count",
        ):
            expected = build[key]
            if build_metadata[key] != expected:
                raise RetrievalV2DeliveryError(
                    f"v2 external build metadata does not match database: {key}"
                )
        return {
            "database_sha256": before_sha,
            "database_size": before_size,
            "base_content_sha256": actual_base,
            "parsed_outputs_sha256": actual_parsed,
            "model_run_count": run_count,
            "expected_segment_count": len(expected_identities),
            "embedded_segment_count": len(embedding_rows),
            "vector_norm_min": min(norms) if norms else None,
            "vector_norm_max": max(norms) if norms else None,
            "integrity_check": integrity,
            "foreign_key_errors": len(foreign_keys),
            "coverage": coverage,
            "build": build,
            "model_contract": external_model,
        }
    except RetrievalV2DeliveryError:
        raise
    except (OSError, sqlite3.Error, RetrievalV2ContractError, TypeError, ValueError) as exc:
        raise RetrievalV2DeliveryError("v2 immutable database validation failed") from exc
    finally:
        if connection is not None:
            connection.close()
        try:
            _require_no_sqlite_sidecars(path, label="v2 database after validation")
            after_size = path.stat().st_size
            after_sha = sha256_file(path)
        except (OSError, RetrievalV2DeliveryError):
            raise
        if (before_size, before_sha) != (after_size, after_sha):
            raise RetrievalV2DeliveryError("v2 read-only validation changed the database")


def _contract_source(
    root: Path,
    *,
    contract: str | Path | Mapping[str, Any] | None,
    closed_delivery: bool,
) -> dict[str, Any]:
    try:
        if contract is not None:
            if isinstance(contract, Mapping):
                return validate_retrieval_v2_contract_document(contract)
            candidate = Path(contract).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            if closed_delivery:
                resolved_candidate = candidate.resolve(strict=False)
                if not _path_within(resolved_candidate, root):
                    raise RetrievalV2DeliveryError(
                        "v2 delivery contract must be inside the delivery path"
                    )
            _require_regular_file(candidate, label="v2 delivery contract")
            return load_retrieval_v2_contract(candidate)
        candidates = (
            root / "RETRIEVAL_V2_CONTRACT.json",
            root / "retrieval_v2_contract.json",
            root / "contract.json",
        )
        present: list[Path] = []
        present_keys: set[tuple[int, int]] = set()
        for candidate in candidates:
            if candidate.is_symlink() or os.path.lexists(candidate):
                if candidate.is_symlink():
                    raise RetrievalV2DeliveryError(
                        "v2 delivery contract must be a regular non-symlink file"
                    )
                identity = candidate.stat()
                present_key = (int(identity.st_dev), int(identity.st_ino))
                if present_key not in present_keys:
                    present_keys.add(present_key)
                    present.append(candidate)
        if len(present) > 1:
            raise RetrievalV2DeliveryError(
                "v2 delivery contains multiple contract files"
            )
        if present:
            _require_regular_file(present[0], label="v2 delivery contract")
            return load_retrieval_v2_contract(present[0])
    except RetrievalV2DeliveryError:
        raise
    except RetrievalV2ContractError as exc:
        raise RetrievalV2DeliveryError(
            f"v2 delivery contract is invalid: {exc}"
        ) from exc
    raise RetrievalV2DeliveryError("v2 delivery contract file is missing")


def _path_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _validate_source_database(source_database: str | Path, external: Mapping[str, Any]) -> None:
    supplied = Path(source_database).expanduser()
    _require_regular_file(supplied, label="v2 source database")
    source = supplied.resolve(strict=True)
    _require_regular_file(source, label="v2 source database")
    _require_no_sqlite_sidecars(source, label="v2 source database")
    before_size = source.stat().st_size
    source_sha = sha256_file(source)
    if source_sha != external["base_database_sha256"]:
        raise RetrievalV2DeliveryError("v2 source database SHA does not match contract")
    with closing(_open_immutable(source)) as source_connection:
        if base_content_sha256(source_connection) != external["build"]["base_content_sha256_before"]:
            raise RetrievalV2DeliveryError("v2 source/database base content differs")
    _require_no_sqlite_sidecars(source, label="v2 source database after validation")
    after_size = source.stat().st_size
    after_sha = sha256_file(source)
    if (before_size, source_sha) != (after_size, after_sha):
        raise RetrievalV2DeliveryError(
            "v2 source database changed during read-only validation"
        )


def _acceptance_metadata(
    external: Mapping[str, Any],
    database: Path,
    database_result: Mapping[str, Any],
    *,
    test_only_allow_synthetic_fixture: bool,
) -> dict[str, Any]:
    capabilities = external["capabilities"]
    coverage = external["coverage"]
    test_only = bool(test_only_allow_synthetic_fixture)
    auto_edit = bool(capabilities["auto_edit"]) and not test_only
    index_status = "index_limited" if test_only else capabilities["index_status"]
    receipt_status = "test_only" if test_only else "accepted"
    receipt_state = "test_only" if test_only else "ready"
    return {
        "status": receipt_status,
        "state": receipt_state,
        "format": RETRIEVAL_V2_CONTRACT_VERSION,
        "test_only": test_only,
        "production_ready": not test_only,
        "recall_only": True,
        "candidate_search": True,
        "auto_edit": auto_edit,
        "auto_edit_eligible": auto_edit,
        "editing_authorized": False,
        "frozen_retrieval_v1_compatible": False,
        "index_status": index_status,
        "producer_capabilities": dict(capabilities),
        "review_mode": external["review_mode"],
        "database_file": external["database_file"],
        "database_path": str(database),
        "database_sha256": database_result["database_sha256"],
        "base_database_sha256": external["base_database_sha256"],
        "build_id": external["build_id"],
        "model": external["model"],
        "coverage": coverage,
        "required_segment_count": coverage["required_segment_count"],
        "embedded_segment_count": coverage["completed_segment_count"],
        "integrity_check": database_result["integrity_check"],
        "foreign_key_errors": database_result["foreign_key_errors"],
        "acceptance": {
            "status": receipt_status,
            "state": receipt_state,
            "test_only": test_only,
            "production_ready": not test_only,
            "producer_capabilities": dict(capabilities),
            "recall_only": True,
            "candidate_search": True,
            "auto_edit_eligible": auto_edit,
            "editing_authorized": False,
        },
    }


def validate_retrieval_v2_delivery_path(
    delivery_path: str | Path,
    *,
    contract: str | Path | Mapping[str, Any] | None = None,
    contract_path: str | Path | None = None,
    database_path: str | Path | None = None,
    source_database: str | Path | None = None,
    expected_database_sha256: str | None = None,
    test_only_allow_synthetic_fixture: bool = False,
) -> dict[str, Any]:
    """Validate a v2 delivery directory and return recall-only acceptance data.

    Contract bytes are loaded and validated before the database path is
    inspected.  The database is never opened writable, never migrated, and is
    checked for byte/size stability after validation.
    """

    requested_input = Path(delivery_path).expanduser()
    if requested_input.is_symlink():
        raise RetrievalV2DeliveryError("v2 delivery path must not be a symlink")
    requested = requested_input.resolve()
    if requested.is_dir():
        root = requested
        requested_file: Path | None = None
    elif requested.is_file():
        root = requested.parent
        requested_file = requested
    else:
        raise RetrievalV2DeliveryError("v2 delivery path does not exist")
    if contract is not None and contract_path is not None:
        raise RetrievalV2DeliveryError("provide contract or contract_path, not both")
    contract_source: str | Path | Mapping[str, Any] | None = contract
    if contract_source is None and contract_path is not None:
        contract_source = contract_path
    if contract_source is None and requested_file is not None:
        if requested_file.name.lower().endswith(".json"):
            contract_source = requested_file
    if isinstance(contract_source, (str, Path)):
        contract_candidate = Path(contract_source).expanduser()
        if not contract_candidate.is_absolute():
            contract_source = root / contract_candidate
    external = _contract_source(
        root,
        contract=contract_source,
        closed_delivery=True,
    )
    _validate_delivery_model_gate(
        external,
        test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
    )

    if database_path is None:
        if requested_file is not None and requested_file.name == external["database_file"]:
            database = requested_file
        else:
            database = root / external["database_file"]
    else:
        database_candidate = Path(database_path).expanduser()
        if not database_candidate.is_absolute():
            database_candidate = root / database_candidate
        database = database_candidate
    if database.name != external["database_file"]:
        raise RetrievalV2DeliveryError("v2 database filename is not authoritative")
    resolved_database = database.resolve(strict=False)
    if not _path_within(resolved_database, root):
        raise RetrievalV2DeliveryError("v2 database must be inside the delivery path")
    _require_regular_file(database, label="v2 database")
    database = resolved_database
    if expected_database_sha256 is not None:
        _require_sha256(expected_database_sha256, label="expected_database_sha256")
        if sha256_file(database) != expected_database_sha256:
            raise RetrievalV2DeliveryError("expected v2 database SHA-256 does not match")
    database_result = _validate_database_contents(
        database,
        external,
        test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
    )

    if source_database is not None:
        _validate_source_database(source_database, external)
    return _acceptance_metadata(
        external,
        database,
        database_result,
        test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
    )


def validate_retrieval_v2_delivery(
    delivery_path: str | Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Stable short name for :func:`validate_retrieval_v2_delivery_path`."""

    return validate_retrieval_v2_delivery_path(delivery_path, **kwargs)


def validate_retrieval_v2_database_readonly(
    database: str | Path,
    *,
    contract: str | Path | Mapping[str, Any],
    source_database: str | Path | None = None,
    expected_database_sha256: str | None = None,
    test_only_allow_synthetic_fixture: bool = False,
) -> dict[str, Any]:
    """Validate one database read-only without imposing a delivery filename."""

    requested_path = Path(database).expanduser()
    root = requested_path.parent.resolve()
    contract_source: str | Path | Mapping[str, Any] = contract
    if isinstance(contract_source, (str, Path)):
        contract_candidate = Path(contract_source).expanduser()
        if not contract_candidate.is_absolute():
            contract_source = root / contract_candidate
    external = _contract_source(
        root,
        contract=contract_source,
        closed_delivery=False,
    )
    _validate_delivery_model_gate(
        external,
        test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
    )
    _require_regular_file(requested_path, label="v2 database")
    path = requested_path.resolve(strict=True)
    _require_regular_file(path, label="v2 database")
    if expected_database_sha256 is not None:
        _require_sha256(expected_database_sha256, label="expected_database_sha256")
        if sha256_file(path) != expected_database_sha256:
            raise RetrievalV2DeliveryError("expected v2 database SHA-256 does not match")
    database_result = _validate_database_contents(
        path,
        external,
        test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
    )
    if source_database is not None:
        _validate_source_database(source_database, external)
    return _acceptance_metadata(
        external,
        path,
        database_result,
        test_only_allow_synthetic_fixture=test_only_allow_synthetic_fixture,
    )


def verify_delivery(
    delivery_path: str | Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Compatibility spelling for importer callers; this remains v2-only."""

    return validate_retrieval_v2_delivery_path(delivery_path, **kwargs)


def validate_delivery_path(
    delivery_path: str | Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Short stable alias used by lightweight importer integrations."""

    return validate_retrieval_v2_delivery_path(delivery_path, **kwargs)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("delivery_path", type=Path)
    parser.add_argument("--contract", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--source-database", type=Path)
    parser.add_argument("--expected-database-sha256")
    parser.add_argument("--output", type=Path)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        result = validate_retrieval_v2_delivery_path(
            args.delivery_path,
            contract_path=args.contract,
            database_path=args.database,
            source_database=args.source_database,
            expected_database_sha256=args.expected_database_sha256,
        )
        rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output is None:
            sys.stdout.write(rendered)
        else:
            args.output.expanduser().write_text(rendered, encoding="utf-8")
    except (OSError, sqlite3.Error, RetrievalV2ContractError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
