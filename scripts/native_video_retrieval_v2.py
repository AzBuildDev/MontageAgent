"""Independent Retrieval v2 contract helpers.

Retrieval v2 is an additive delivery format for review modes that do not
produce the frozen v1 three-role receipt on every chunk.  It reuses the v1
SQLite vector-table definitions, but its external contract, validator, and
search entry point are deliberately separate.  No v1 gate is weakened here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator

try:
    from scripts.native_video_retrieval_contract import (
        MODEL_CONTRACT_FIELDS,
        canonical_sha256,
        freeze_model_contract,
    )
    from scripts.native_video_retrieval_documents import external_model_document
    from scripts.native_video_editing_policy import (
        adjudication_status_rule,
        canonical_adjudication_reasons as _policy_canonical_adjudication_reasons,
        structured_list_asymmetry as _policy_structured_list_asymmetry,
    )
except ModuleNotFoundError:
    from native_video_retrieval_contract import (
        MODEL_CONTRACT_FIELDS,
        canonical_sha256,
        freeze_model_contract,
    )
    from native_video_retrieval_documents import external_model_document
    from native_video_editing_policy import (
        adjudication_status_rule,
        canonical_adjudication_reasons as _policy_canonical_adjudication_reasons,
        structured_list_asymmetry as _policy_structured_list_asymmetry,
    )


RETRIEVAL_V2_CONTRACT_VERSION = "native-video-retrieval-contract-2"
RETRIEVAL_V2_SCHEMA_VERSION = 2
RETRIEVAL_V2_DATABASE_CONTRACT = "native-video-v9-r2"
RETRIEVAL_V2_DATABASE_FILE = "semantic-index.sqlite"
RETRIEVAL_V2_MODES = ("fast", "standard", "conflict_review")
RETRIEVAL_V2_ROLE_ORDER = ("generator", "blind_reviewer", "adjudicator")
# This vocabulary is part of the v2 wire contract.  Keep the order stable so
# coverage records are deterministic across Windows and the Mac receiver.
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
RETRIEVAL_V2_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "retrieval_v2_contract.schema.json"
)
RETRIEVAL_V2_SCHEMA_SHA256 = "3fa308e41683da2fd5dcf97feb511b738f08738e01c291e6c55c2548ee622caf"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class RetrievalV2ContractError(ValueError):
    """A v2 external contract is malformed or fails its identity checks."""


def strict_json_loads(
    value: str | bytes | bytearray,
    *,
    label: str = "Retrieval v2 JSON",
) -> Any:
    """Decode JSON with one strict duplicate-key/non-finite-number policy.

    Every v2 boundary (CLI, builder, searcher, and Desktop Bridge) calls this
    helper.  ``json.loads`` otherwise silently keeps the last duplicate key,
    which would make the bytes audited by one entry point differ from the
    object inspected by another.
    """

    if not isinstance(value, (str, bytes, bytearray)):
        raise RetrievalV2ContractError(f"{label} must be JSON text")
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise RetrievalV2ContractError(f"{label} is not strict UTF-8") from exc

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise RetrievalV2ContractError(
                    f"{label} contains duplicate JSON key: {key}"
                )
            result[key] = item
        return result

    def reject_constant(constant: str) -> None:
        raise RetrievalV2ContractError(
            f"{label} contains non-standard JSON number: {constant}"
        )

    try:
        return json.loads(
            value,
            object_pairs_hook=no_duplicates,
            parse_constant=reject_constant,
        )
    except RetrievalV2ContractError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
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


def structured_list_asymmetry(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
) -> bool:
    """Return whether a closed structured list is empty on only one side."""

    return _policy_structured_list_asymmetry(generator, reviewer)


def canonical_adjudication_reasons(
    *,
    review_mode: str,
    conflicts: Sequence[Any] = (),
    generator: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Derive the closed, ordered reasons that require a v2 adjudicator.

    Only persisted hard/soft conflicts are used for the conflict count by
    callers.  Completeness reasons deliberately do not inflate that count.
    """

    # The mode controls whether an adjudicator role is expected, not whether
    # a closed policy reason exists.  Standard runs have two model reports
    # and must carry completeness reasons into v2 even though no third model
    # was requested.  Fast runs have no reviewer, so the shared policy simply
    # returns whatever can be proven from the generator-only evidence.
    return _policy_canonical_adjudication_reasons(
        conflicts=conflicts,
        generator=generator,
        reviewer=reviewer,
    )


def _load_authority_schema() -> dict[str, Any]:
    raw = RETRIEVAL_V2_SCHEMA_PATH.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if (
        actual != RETRIEVAL_V2_SCHEMA_SHA256
    ):
        raise RuntimeError(
            "frozen Retrieval v2 schema SHA-256 mismatch: "
            f"expected {RETRIEVAL_V2_SCHEMA_SHA256}, got {actual}"
        )
    value = strict_json_loads(raw, label="Retrieval v2 authority schema")
    if not isinstance(value, dict):
        raise RuntimeError("Retrieval v2 schema must contain an object")
    Draft202012Validator.check_schema(value)
    return value


V2_CONTRACT_SCHEMA = _load_authority_schema()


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


def _require_sha256(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise RetrievalV2ContractError(
            f"{label} must be 64 lowercase hexadecimal characters"
        )
    return value


def _validate_schema(payload: Mapping[str, Any]) -> None:
    errors = sorted(
        Draft202012Validator(V2_CONTRACT_SCHEMA).iter_errors(dict(payload)),
        key=lambda item: tuple(str(part) for part in item.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        raise RetrievalV2ContractError(
            f"RETRIEVAL_V2_CONTRACT schema error at {location}: {error.message}"
        )


def _validate_model_document(model: Mapping[str, Any]) -> dict[str, Any]:
    try:
        frozen = freeze_model_contract(
            {field: model[field] for field in MODEL_CONTRACT_FIELDS}
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RetrievalV2ContractError("v2 model contract is invalid") from exc
    if external_model_document(frozen) != dict(model):
        raise RetrievalV2ContractError("v2 model contract identity is invalid")
    return frozen


def _validate_coverage(payload: Mapping[str, Any]) -> None:
    coverage = payload["coverage"]
    segments = coverage["segments"]
    review_mode = payload.get("review_mode")
    if review_mode == "fast":
        base_roles = ("generator",)
    elif review_mode in {"standard", "conflict_review"}:
        base_roles = ("generator", "blind_reviewer")
    else:
        raise RetrievalV2ContractError("v2 coverage cannot bind an unknown review mode")
    if coverage["required_segment_count"] != len(segments):
        raise RetrievalV2ContractError(
            "v2 required_segment_count does not match coverage segments"
        )
    if coverage["completed_segment_count"] != len(segments):
        raise RetrievalV2ContractError(
            "v2 completed_segment_count does not match coverage segments"
        )
    identities: list[tuple[str, str, int]] = []
    role_order = {role: index for index, role in enumerate(RETRIEVAL_V2_ROLE_ORDER)}
    reason_order = {
        reason: index for index, reason in enumerate(ADJUDICATION_REASON_ORDER)
    }
    for index, segment in enumerate(segments):
        identity = (
            str(segment["clip_id"]),
            str(segment["attempt_id"]),
            int(segment["segment_index"]),
        )
        if identity in identities:
            raise RetrievalV2ContractError("v2 coverage contains duplicate segment")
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
        if set(required) != set(completed):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} has incomplete roles"
            )
        adjudication_reasons = list(segment["adjudication_reasons"])
        if adjudication_reasons != sorted(
            adjudication_reasons,
            key=reason_order.__getitem__,
        ):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudication_reasons is not canonical"
            )
        adjudicator_required = bool(segment["adjudicator_required"])
        expected_roles = list(base_roles)
        expected_adjudicator = (
            review_mode == "conflict_review" and bool(adjudication_reasons)
        )
        if adjudicator_required != expected_adjudicator:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudicator flag does not agree with reasons"
            )
        if expected_adjudicator:
            expected_roles.append("adjudicator")
        if required != expected_roles:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} roles do not match review_mode"
            )
        run_ids = segment["run_ids"]
        role_models = segment["role_models"]
        unexpected_run_roles = set(run_ids) - set(completed)
        if unexpected_run_roles:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} has run id for an incomplete role"
            )
        for role in completed:
            if not isinstance(run_ids.get(role), str) or not run_ids[role]:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} lacks {role} run id"
                )
            model = role_models.get(role)
            if not isinstance(model, Mapping):
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} lacks {role} model identity"
                )
            if not isinstance(model.get("model_id"), str) or not model["model_id"]:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} lacks {role} model id"
                )
            if not isinstance(model.get("model_revision"), str) or not model["model_revision"]:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} lacks {role} model revision"
                )
        unexpected_model_roles = set(role_models) - set(completed)
        if unexpected_model_roles:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} has model identity for an incomplete role"
            )
        if adjudicator_required != ("adjudicator" in required):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudicator flag mismatch"
            )
        if "hard_conflict" in adjudication_reasons and segment["conflict_count"] < 1:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} hard_conflict reason has no persisted conflict"
            )
        if "soft_conflict" in adjudication_reasons and segment["conflict_count"] < 1:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} soft_conflict reason has no persisted conflict"
            )
        if review_mode == "conflict_review" and segment["conflict_count"] > 0 and not (
            {"hard_conflict", "soft_conflict"} & set(adjudication_reasons)
        ):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} persisted conflict is missing its adjudication reason"
            )
        if review_mode == "fast" and (
            segment["semantic_status"] != "unverified"
            or segment["editing_status"] != "index_limited"
            or segment["auto_edit_eligible"] is not False
        ):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} fast mode must remain unverified/index_limited/candidate-only"
            )
        if segment["editing_status"] == "technical_failure":
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} cannot publish a technical_failure segment"
            )
        if segment["semantic_status"] == "verified":
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} cannot publish an automatically verified fact"
            )
        status_rule = adjudication_status_rule(
            review_mode=str(review_mode),
            adjudication_reasons=adjudication_reasons,
        )
        if status_rule is not None:
            if segment["semantic_status"] not in status_rule.allowed_semantic_statuses:
                if status_rule.priority == "completeness":
                    detail = "completeness reasons must remain unverified"
                else:
                    detail = (
                        f"{status_rule.priority} requires semantic_status in "
                        + "/".join(status_rule.allowed_semantic_statuses)
                    )
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} {detail}"
                )
            if segment["editing_status"] != status_rule.editing_status:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} reason-bearing status must remain index_limited"
                )
            if segment["auto_edit_eligible"] is not status_rule.auto_edit_eligible:
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} reason-bearing status cannot enable auto-edit"
                )
        expected_segment_auto_edit = (
            review_mode != "fast"
            and segment["semantic_status"] == "machine_reviewed"
            and segment["editing_status"] == "index_ready"
            and segment["conflict_count"] == 0
            and not adjudication_reasons
        )
        if segment["auto_edit_eligible"] is not expected_segment_auto_edit:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} auto_edit_eligible does not match its closed status gates"
            )
        if adjudicator_required and "adjudicator" not in required:
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudicator is required but absent"
            )
        if "adjudicator" in role_models and role_models["adjudicator"] != role_models.get(
            "blind_reviewer"
        ):
            raise RetrievalV2ContractError(
                f"v2 coverage segment {index} adjudicator must reuse the review model identity"
            )
        if review_mode in {"standard", "conflict_review"}:
            generator_model = role_models.get("generator")
            reviewer_model = role_models.get("blind_reviewer")
            if (
                isinstance(generator_model, Mapping)
                and isinstance(reviewer_model, Mapping)
                and (
                    generator_model.get("model_id"),
                    generator_model.get("model_revision"),
                )
                == (
                    reviewer_model.get("model_id"),
                    reviewer_model.get("model_revision"),
                )
            ):
                raise RetrievalV2ContractError(
                    f"v2 coverage segment {index} generator and blind_reviewer model identities must differ"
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
            "v2 capabilities.auto_edit does not match per-segment closed status gates"
        )
    expected_index_status = "index_ready" if expected_auto_edit else "index_limited"
    if capabilities["index_status"] != expected_index_status:
        raise RetrievalV2ContractError(
            "v2 capabilities.index_status does not match auto_edit eligibility"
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
    _require_sha256(base_database_sha256, label="base_database_sha256")
    _require_sha256(database_sha256, label="database_sha256")
    if not isinstance(build_id, str) or not build_id:
        raise RetrievalV2ContractError("build_id must be non-empty")
    if review_mode not in RETRIEVAL_V2_MODES:
        raise RetrievalV2ContractError("review_mode is not a v2 mode")
    frozen_model = freeze_model_contract(model_contract)
    payload: dict[str, Any] = {
        "schema_version": RETRIEVAL_V2_SCHEMA_VERSION,
        "format": RETRIEVAL_V2_CONTRACT_VERSION,
        "base_database_contract": RETRIEVAL_V2_DATABASE_CONTRACT,
        "base_database_sha256": base_database_sha256,
        "database_file": RETRIEVAL_V2_DATABASE_FILE,
        "database_sha256": database_sha256,
        "build_id": build_id,
        "review_mode": review_mode,
        "model": external_model_document(frozen_model),
        "coverage": dict(coverage),
        "build": dict(build),
        "capabilities": dict(capabilities),
        # The contract hash is self-referential.  Use a schema-valid
        # placeholder for the unsigned shape check, then replace it with the
        # canonical hash before the final strict validation below.
        "retrieval_contract_sha256": "0" * 64,
    }
    _validate_schema(payload)
    _validate_coverage(payload)
    payload["retrieval_contract_sha256"] = canonical_sha256(
        {key: value for key, value in payload.items() if key != "retrieval_contract_sha256"}
    )
    validate_retrieval_v2_contract_document(payload)
    return payload


def validate_retrieval_v2_contract_document(
    payload: Mapping[str, Any],
    *,
    expected_base_database_sha256: str | None = None,
    expected_database_sha256: str | None = None,
    expected_build_id: str | None = None,
    expected_review_mode: str | None = None,
    expected_model_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise RetrievalV2ContractError("v2 contract must be an object")
    value = dict(payload)
    _validate_schema(value)
    claimed = value["retrieval_contract_sha256"]
    unsigned = dict(value)
    unsigned.pop("retrieval_contract_sha256", None)
    if canonical_sha256(unsigned) != claimed:
        raise RetrievalV2ContractError("v2 contract content SHA mismatch")
    _validate_coverage(value)
    _validate_model_document(value["model"])
    if (
        expected_base_database_sha256 is not None
        and value["base_database_sha256"] != expected_base_database_sha256
    ):
        raise RetrievalV2ContractError("v2 contract base database SHA mismatch")
    if (
        expected_database_sha256 is not None
        and value["database_sha256"] != expected_database_sha256
    ):
        raise RetrievalV2ContractError("v2 contract database SHA mismatch")
    if expected_build_id is not None and value["build_id"] != expected_build_id:
        raise RetrievalV2ContractError("v2 contract build_id mismatch")
    if expected_review_mode is not None and value["review_mode"] != expected_review_mode:
        raise RetrievalV2ContractError("v2 contract review_mode mismatch")
    if expected_model_contract is not None:
        expected_model = external_model_document(freeze_model_contract(expected_model_contract))
        if value["model"] != expected_model:
            raise RetrievalV2ContractError("v2 contract model mismatch")
    build = value["build"]
    if not (
        build["status"] == "accepted"
        and build["source_database_sha256_before"]
        == build["source_database_sha256_after"]
        == value["base_database_sha256"]
        and build["base_content_sha256_before"]
        == build["base_content_sha256_after"]
        and build["model_run_count_before"] == build["model_run_count_after"]
        and build["parsed_outputs_sha256_before"]
        == build["parsed_outputs_sha256_after"]
        and build["expected_segment_count"]
        == build["embedded_segment_count"]
        and build["failed_segment_count"] == 0
    ):
        raise RetrievalV2ContractError("v2 build metadata does not pass closed gates")
    if value["capabilities"]["frozen_retrieval_v1_compatible"] is not False:
        raise RetrievalV2ContractError("v2 delivery cannot claim v1 compatibility")
    if value["review_mode"] == "fast" and (
        value["capabilities"]["auto_edit"] is not False
        or value["capabilities"]["index_status"] != "index_limited"
    ):
        raise RetrievalV2ContractError(
            "fast v2 delivery must be unverified/index_limited and cannot auto-edit"
        )
    return value


def read_json_object(path: str | Path) -> dict[str, Any]:
    resolved = Path(path).expanduser().resolve(strict=True)
    try:
        value = strict_json_loads(resolved.read_bytes(), label="v2 contract")
    except (OSError, UnicodeError, json.JSONDecodeError, RetrievalV2ContractError) as exc:
        raise RetrievalV2ContractError("v2 contract is not valid JSON") from exc
    if not isinstance(value, dict):
        raise RetrievalV2ContractError("v2 contract must contain an object")
    return value


def load_retrieval_v2_contract(path: str | Path) -> dict[str, Any]:
    return validate_retrieval_v2_contract_document(read_json_object(path))


def v2_build_id(
    *,
    base_database_sha256: str,
    model_contract: Mapping[str, Any],
    review_mode: str,
) -> str:
    frozen = freeze_model_contract(model_contract)
    return canonical_sha256(
        {
            "kind": RETRIEVAL_V2_CONTRACT_VERSION,
            "base_database_sha256": base_database_sha256,
            "model_contract_sha256": frozen["contract_sha256"],
            "review_mode": review_mode,
        }
    )
