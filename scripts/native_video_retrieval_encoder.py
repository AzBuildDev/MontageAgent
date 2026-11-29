"""Weight-free interfaces and a strict offline visual-text encoder adapter.

The numerical helpers are intentionally independent of Transformers.  The
runtime adapter imports Torch, Pillow, and Transformers only after a complete
local bundle lock has been verified, and it never resolves a remote model ID.
"""

from __future__ import annotations

from dataclasses import dataclass
import gc
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat as stat_module
import tempfile
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

import numpy as np

try:
    from scripts.native_video_retrieval_processor import (
        BUNDLE_LOCK_FILENAME,
        SIGLIP2_BUNDLE_SHA256,
        SIGLIP2_PROCESSOR_SHA256,
        SIGLIP2_PROCESSOR_PATHS,
        SIGLIP2_MODEL_ID,
        SIGLIP2_MODEL_REVISION,
        VerifiedModelBundle,
        canonical_json_bytes,
        canonical_sha256,
        validate_bundle_relative_path,
        verify_local_model_bundle,
        verify_siglip2_bundle,
    )
except ModuleNotFoundError:
    from native_video_retrieval_processor import (
        BUNDLE_LOCK_FILENAME,
        SIGLIP2_BUNDLE_SHA256,
        SIGLIP2_PROCESSOR_SHA256,
        SIGLIP2_PROCESSOR_PATHS,
        SIGLIP2_MODEL_ID,
        SIGLIP2_MODEL_REVISION,
        VerifiedModelBundle,
        canonical_json_bytes,
        canonical_sha256,
        validate_bundle_relative_path,
        verify_local_model_bundle,
        verify_siglip2_bundle,
    )


VECTOR_DTYPE = "float16-le"
VECTOR_POOLING = "frame_l2_mean_then_l2"
VECTOR_LANGUAGE_PROFILE = "zh-en"
VECTOR_SIMILARITY = "cosine"
SIGLIP2_EMBEDDING_DIM = 768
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
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")


def model_contract_payload(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Return and validate the exact nine-key Retrieval model contract."""

    if not isinstance(contract, Mapping):
        raise ValueError("model contract must be a mapping")
    allowed = set(MODEL_CONTRACT_FIELDS) | set(MODEL_CONTRACT_AUXILIARY_FIELDS)
    unexpected = sorted(set(contract) - allowed)
    if unexpected:
        raise ValueError(
            "unexpected model contract fields: " + ", ".join(unexpected)
        )
    missing = [field for field in MODEL_CONTRACT_FIELDS if field not in contract]
    if missing:
        raise ValueError(
            "missing model contract fields: " + ", ".join(missing)
        )
    model_id = contract["model_id"]
    if not isinstance(model_id, str) or not model_id or model_id != model_id.strip():
        raise ValueError("model_id must be a non-empty exact string")
    revision = contract["model_revision"]
    if not isinstance(revision, str) or _REVISION_RE.fullmatch(revision) is None:
        raise ValueError("model_revision must be an immutable 40-character commit SHA")
    processor_sha = contract["processor_sha256"]
    if not isinstance(processor_sha, str) or _SHA256_RE.fullmatch(processor_sha) is None:
        raise ValueError("processor_sha256 must be lowercase SHA-256")
    dimension = contract["embedding_dim"]
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        raise ValueError("embedding_dim must be a positive integer")
    expected_values = {
        "dtype": VECTOR_DTYPE,
        "pooling": VECTOR_POOLING,
        "l2_normalized": True,
        "language_profile": VECTOR_LANGUAGE_PROFILE,
        "similarity": VECTOR_SIMILARITY,
    }
    for field, expected in expected_values.items():
        if contract[field] != expected:
            raise ValueError(f"{field} must be {expected!r}")
    payload = {field: contract[field] for field in MODEL_CONTRACT_FIELDS}
    digest = canonical_sha256(payload)
    if "model_key" in contract and contract["model_key"] != digest:
        raise ValueError("model_key must equal contract_sha256")
    if "contract_sha256" in contract and contract["contract_sha256"] != digest:
        raise ValueError("contract_sha256 mismatch")
    if "contract_json" in contract:
        encoded = contract["contract_json"]
        if not isinstance(encoded, str):
            raise ValueError("contract_json must be a JSON string")
        try:
            decoded = json.loads(
                encoded,
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=_reject_nonstandard_json_number,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("contract_json is invalid JSON") from exc
        if decoded != payload or encoded != canonical_json_bytes(payload).decode("utf-8"):
            raise ValueError("contract_json does not mirror canonical model contract")
    return payload


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_nonstandard_json_number(value: str) -> None:
    raise ValueError(f"non-standard JSON number: {value}")


def freeze_model_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Return the nine-key contract plus deterministic identity fields."""

    if not isinstance(contract, Mapping):
        raise ValueError("model contract must be a mapping")
    value = dict(contract)
    value.setdefault("dtype", VECTOR_DTYPE)
    value.setdefault("pooling", VECTOR_POOLING)
    value.setdefault("l2_normalized", True)
    value.setdefault("language_profile", VECTOR_LANGUAGE_PROFILE)
    value.setdefault("similarity", VECTOR_SIMILARITY)
    payload = model_contract_payload(value)
    encoded = canonical_json_bytes(payload).decode("utf-8")
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return {
        **payload,
        "model_key": digest,
        "contract_sha256": digest,
        "contract_json": encoded,
    }


def model_contract_sha256(contract: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        canonical_json_bytes(model_contract_payload(contract))
    ).hexdigest()


def build_model_contract_receipt(
    contract: Mapping[str, Any],
    *,
    bundle: VerifiedModelBundle | None = None,
) -> dict[str, Any]:
    """Build a hash-bound receipt for one verified encoder contract.

    The receipt is intentionally metadata-only.  It records no media, model
    bytes, or cache path and therefore is safe to persist alongside a local
    retrieval run.
    """

    frozen = freeze_model_contract(contract)
    if bundle is not None:
        if not isinstance(bundle, VerifiedModelBundle):
            raise ValueError("bundle must be a VerifiedModelBundle")
        if (
            bundle.model_id != frozen["model_id"]
            or bundle.model_revision != frozen["model_revision"]
            or bundle.processor_sha256 != frozen["processor_sha256"]
        ):
            raise ValueError("model contract does not match verified bundle identity")
    unsigned: dict[str, Any] = {
        "format": "native-video-retrieval-model-contract-receipt-1",
        "model_contract": frozen,
        "verified_bundle": bundle is not None,
    }
    if bundle is not None:
        unsigned["bundle_sha256"] = bundle.bundle_sha256
        unsigned["processor_sha256"] = bundle.processor_sha256
        unsigned["model_id"] = bundle.model_id
        unsigned["model_revision"] = bundle.model_revision
    return {**unsigned, "receipt_sha256": canonical_sha256(unsigned)}


_ALLOWED_RUNTIME_DTYPES = frozenset({"float32", "float16", "bfloat16"})
_TEST_ONLY_BUNDLE_CAPABILITY = object()


class RetrievalEncoderError(ValueError):
    """A query, embedding, model output, or local runtime is invalid."""


@runtime_checkable
class VisionTextEncoder(Protocol):
    """One shared model instance capable of both retrieval tower operations."""

    model_id: str
    model_revision: str
    processor_sha256: str
    embedding_dim: int

    @property
    def model_contract(self) -> Mapping[str, Any]: ...

    def encode_images(self, frames: Any) -> np.ndarray: ...

    def encode_text(self, text: str) -> np.ndarray: ...


def _checked_expected_dim(expected_dim: int | None) -> int | None:
    if expected_dim is None:
        return None
    if isinstance(expected_dim, bool) or not isinstance(expected_dim, int):
        raise RetrievalEncoderError("expected embedding dimension must be an integer")
    if expected_dim <= 0:
        raise RetrievalEncoderError("expected embedding dimension must be positive")
    return expected_dim


def _float32_array(value: Any, *, label: str) -> np.ndarray:
    try:
        untyped = np.asarray(value)
    except (TypeError, ValueError) as exc:
        raise RetrievalEncoderError(f"{label} is not a rectangular numeric array") from exc
    if np.iscomplexobj(untyped):
        raise RetrievalEncoderError(f"{label} must not contain complex values")
    try:
        with np.errstate(over="ignore", invalid="ignore"):
            array = np.asarray(untyped, dtype=np.float32)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RetrievalEncoderError(f"{label} is not float32-compatible") from exc
    return np.ascontiguousarray(array, dtype=np.float32)


def l2_normalize_float32(
    vector: Any,
    *,
    expected_dim: int | None = None,
    label: str = "embedding",
) -> np.ndarray:
    """Strictly L2-normalize one vector with float32 arithmetic."""

    expected_dim = _checked_expected_dim(expected_dim)
    array = _float32_array(vector, label=label)
    if array.ndim != 1 or array.size == 0:
        raise RetrievalEncoderError(f"{label} must be a non-empty rank-1 vector")
    if expected_dim is not None and array.shape[0] != expected_dim:
        raise RetrievalEncoderError(
            f"{label} dimension mismatch: expected {expected_dim}, got {array.shape[0]}"
        )
    if not np.isfinite(array).all():
        raise RetrievalEncoderError(f"{label} contains NaN or Inf")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        squared_norm = np.sum(array * array, dtype=np.float32)
        norm = np.sqrt(squared_norm, dtype=np.float32)
    if not bool(np.isfinite(norm)) or float(norm) <= 0.0:
        raise RetrievalEncoderError(f"{label} must have a finite non-zero L2 norm")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        normalized = np.asarray(array / norm, dtype=np.float32)
    if not np.isfinite(normalized).all() or not bool(np.any(normalized != 0.0)):
        raise RetrievalEncoderError(f"{label} normalization produced an invalid vector")
    return np.ascontiguousarray(normalized, dtype=np.float32)


def pool_frame_embeddings_float32(
    frame_embeddings: Any,
    *,
    expected_dim: int | None = None,
) -> np.ndarray:
    """Per-frame L2, arithmetic mean, then pooled L2, all in float32."""

    expected_dim = _checked_expected_dim(expected_dim)
    array = _float32_array(frame_embeddings, label="frame embeddings")
    if array.ndim != 2 or array.shape[0] <= 0 or array.shape[1] <= 0:
        raise RetrievalEncoderError(
            "frame embeddings must be a non-empty rank-2 matrix"
        )
    if expected_dim is not None and array.shape[1] != expected_dim:
        raise RetrievalEncoderError(
            "frame embedding dimension mismatch: "
            f"expected {expected_dim}, got {array.shape[1]}"
        )
    if not np.isfinite(array).all():
        raise RetrievalEncoderError("frame embeddings contain NaN or Inf")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        norms = np.sqrt(
            np.sum(array * array, axis=1, dtype=np.float32),
            dtype=np.float32,
        )
    if not np.isfinite(norms).all() or bool(np.any(norms <= 0.0)):
        raise RetrievalEncoderError(
            "every frame embedding must have a finite non-zero L2 norm"
        )
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        normalized_frames = np.asarray(array / norms[:, None], dtype=np.float32)
        pooled = np.mean(normalized_frames, axis=0, dtype=np.float32)
    return l2_normalize_float32(
        pooled,
        expected_dim=expected_dim or int(array.shape[1]),
        label="pooled frame embedding",
    )


def normalize_query_embedding_float32(
    query_embedding: Any,
    *,
    expected_dim: int | None = None,
) -> np.ndarray:
    """Strictly normalize the text tower output in float32."""

    return l2_normalize_float32(
        query_embedding,
        expected_dim=expected_dim,
        label="query embedding",
    )


def cosine_similarity_float32(
    left: Any,
    right: Any,
    *,
    expected_dim: int | None = None,
) -> float:
    """Return finite cosine similarity using the shared float32 contract."""

    left_normalized = l2_normalize_float32(
        left,
        expected_dim=expected_dim,
        label="left embedding",
    )
    right_normalized = l2_normalize_float32(
        right,
        expected_dim=expected_dim,
        label="right embedding",
    )
    if left_normalized.shape != right_normalized.shape:
        raise RetrievalEncoderError(
            "embedding dimension mismatch: cosine operands have different shapes"
        )
    with np.errstate(over="ignore", invalid="ignore"):
        score = np.sum(left_normalized * right_normalized, dtype=np.float32)
    if not bool(np.isfinite(score)):
        raise RetrievalEncoderError("cosine similarity is not finite")
    return float(score)


# Short name for callers that already know the retrieval similarity contract.
cosine_similarity = cosine_similarity_float32


@dataclass(frozen=True)
class _RuntimeDependencies:
    torch: Any
    auto_model: Any
    auto_processor: Any
    image: Any


def _load_runtime_dependencies() -> _RuntimeDependencies:
    try:
        import torch
        from PIL import Image
        from transformers import AutoModel, AutoProcessor
    except ImportError as exc:
        raise RetrievalEncoderError(
            "Torch, Pillow, and Transformers are required for local encoding"
        ) from exc
    return _RuntimeDependencies(
        torch=torch,
        auto_model=AutoModel,
        auto_processor=AutoProcessor,
        image=Image,
    )


def _positive_config_integer(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _nested_config_value(config: Any, *names: str) -> Any:
    current = config
    for name in names:
        if current is None:
            return None
        current = getattr(current, name, None)
    return current


def _embedding_dimension(config: Any, expected: int | None) -> int:
    expected = _checked_expected_dim(expected)
    text_hidden = _positive_config_integer(
        _nested_config_value(config, "text_config", "hidden_size")
    )
    vision_hidden = _positive_config_integer(
        _nested_config_value(config, "vision_config", "hidden_size")
    )
    candidates = {
        value
        for value in (
            _positive_config_integer(getattr(config, "projection_dim", None)),
            _positive_config_integer(
                _nested_config_value(config, "text_config", "projection_dim")
            ),
            _positive_config_integer(
                _nested_config_value(config, "text_config", "projection_size")
            ),
            _positive_config_integer(
                _nested_config_value(config, "vision_config", "projection_dim")
            ),
            text_hidden if text_hidden == vision_hidden else None,
        )
        if value is not None
    }
    if expected is not None:
        if candidates and expected not in candidates:
            raise RetrievalEncoderError(
                "model config projection dimension does not match the contract"
            )
        return expected
    if len(candidates) != 1:
        raise RetrievalEncoderError(
            "model projection dimension is ambiguous; provide expected_model_contract"
        )
    return next(iter(candidates))


def _text_token_limit(config: Any, tokenizer: Any) -> int:
    candidates = [
        _positive_config_integer(
            _nested_config_value(config, "text_config", "max_position_embeddings")
        ),
        _positive_config_integer(getattr(config, "max_position_embeddings", None)),
    ]
    tokenizer_limit = _positive_config_integer(
        getattr(tokenizer, "model_max_length", None)
    )
    # Tokenizers use very large sentinel values for "unknown".  Such values do
    # not define a safe model limit and therefore cannot be accepted alone.
    if tokenizer_limit is not None and tokenizer_limit <= 1_000_000:
        candidates.append(tokenizer_limit)
    bounded = [value for value in candidates if value is not None]
    if not bounded:
        raise RetrievalEncoderError("model/tokenizer does not expose a finite text limit")
    return min(bounded)


def _token_count(encoded: Any) -> int:
    try:
        input_ids = encoded["input_ids"]
    except (KeyError, TypeError) as exc:
        raise RetrievalEncoderError("tokenizer output lacks input_ids") from exc
    shape = getattr(input_ids, "shape", None)
    if shape is not None:
        dimensions = tuple(int(value) for value in shape)
        if len(dimensions) == 1:
            count = dimensions[0]
        elif len(dimensions) == 2 and dimensions[0] == 1:
            count = dimensions[1]
        else:
            raise RetrievalEncoderError("tokenizer returned an unexpected input_ids shape")
    elif isinstance(input_ids, (list, tuple)):
        if len(input_ids) == 1 and isinstance(input_ids[0], (list, tuple)):
            count = len(input_ids[0])
        elif all(isinstance(value, int) and not isinstance(value, bool) for value in input_ids):
            count = len(input_ids)
        else:
            raise RetrievalEncoderError("tokenizer returned invalid input_ids")
    else:
        raise RetrievalEncoderError("tokenizer returned invalid input_ids")
    if count <= 0:
        raise RetrievalEncoderError("tokenizer returned an empty token sequence")
    return count


def _move_inputs_to_device(inputs: Any, device: Any) -> dict[str, Any]:
    if not isinstance(inputs, Mapping) or not inputs:
        raise RetrievalEncoderError("processor returned no tensor inputs")
    moved: dict[str, Any] = {}
    for key, value in inputs.items():
        mover = getattr(value, "to", None)
        moved[str(key)] = mover(device) if callable(mover) else value
    return moved


def _feature_matrix(value: Any, *, label: str) -> np.ndarray:
    pooled = getattr(value, "pooler_output", None)
    feature_value = pooled if pooled is not None else value
    detach = getattr(feature_value, "detach", None)
    if callable(detach):
        feature_value = detach()
        float_method = getattr(feature_value, "float", None)
        if not callable(float_method):
            raise RetrievalEncoderError(f"{label} cannot be converted to float32")
        feature_value = float_method()
        cpu_method = getattr(feature_value, "cpu", None)
        if not callable(cpu_method):
            raise RetrievalEncoderError(f"{label} cannot be moved to CPU")
        feature_value = cpu_method()
        numpy_method = getattr(feature_value, "numpy", None)
        if not callable(numpy_method):
            raise RetrievalEncoderError(f"{label} cannot be converted to numpy")
        feature_value = numpy_method()
    array = _float32_array(feature_value, label=label)
    if array.ndim != 2 or array.shape[0] <= 0 or array.shape[1] <= 0:
        raise RetrievalEncoderError(f"{label} must be a non-empty rank-2 matrix")
    if not np.isfinite(array).all():
        raise RetrievalEncoderError(f"{label} contains NaN or Inf")
    return array


def _same_locked_bundle(
    actual: VerifiedModelBundle,
    expected: VerifiedModelBundle,
) -> bool:
    return (
        actual.model_id == expected.model_id
        and actual.model_revision == expected.model_revision
        and actual.files == expected.files
        and actual.processor_paths == expected.processor_paths
        and actual.processor_sha256 == expected.processor_sha256
        and actual.bundle_sha256 == expected.bundle_sha256
    )


def _approved_siglip2_contract_matches(
    contract: Mapping[str, Any] | None,
) -> bool:
    """Return whether a parsed contract names the one production model."""

    return contract is None or (
        contract["model_id"] == SIGLIP2_MODEL_ID
        and contract["model_revision"] == SIGLIP2_MODEL_REVISION
        and contract["processor_sha256"] == SIGLIP2_PROCESSOR_SHA256
        and contract["embedding_dim"] == SIGLIP2_EMBEDDING_DIM
    )


def _approved_siglip2_bundle_matches(bundle: VerifiedModelBundle) -> bool:
    """Return whether a verified bundle has the fixed production identity."""

    return (
        bundle.model_id == SIGLIP2_MODEL_ID
        and bundle.model_revision == SIGLIP2_MODEL_REVISION
        and bundle.processor_sha256 == SIGLIP2_PROCESSOR_SHA256
        and bundle.bundle_sha256 == SIGLIP2_BUNDLE_SHA256
    )


def _require_approved_siglip2_request(
    expected_payload: Mapping[str, Any] | None,
    *,
    expected_processor_paths: tuple[str, ...] | None,
    expected_bundle_sha256: str | None,
) -> None:
    """Reject generic model requests before any runtime dependency import."""

    if not _approved_siglip2_contract_matches(expected_payload):
        raise RetrievalEncoderError(
            "production encoder accepts only the approved SigLIP2 model contract"
        )
    if (
        expected_bundle_sha256 is not None
        and expected_bundle_sha256 != SIGLIP2_BUNDLE_SHA256
    ):
        raise RetrievalEncoderError(
            "expected bundle SHA-256 does not match approved SigLIP2"
        )
    if (
        expected_processor_paths is not None
        and expected_processor_paths != tuple(sorted(SIGLIP2_PROCESSOR_PATHS))
    ):
        raise RetrievalEncoderError(
            "expected processor allowlist does not match approved SigLIP2"
        )


def _reverify_locked_bundle(
    expected: VerifiedModelBundle,
    *,
    root: Path,
    lock_filename: str,
    stage: str,
) -> VerifiedModelBundle:
    """Fully revalidate one root against an already verified identity."""

    try:
        actual = verify_local_model_bundle(
            root,
            expected_model_id=expected.model_id,
            expected_model_revision=expected.model_revision,
            expected_processor_sha256=expected.processor_sha256,
            expected_processor_paths=expected.processor_paths,
            expected_bundle_sha256=expected.bundle_sha256,
            lock_filename=lock_filename,
        )
    except ValueError as exc:
        raise RetrievalEncoderError(f"{stage} validation failed: {exc}") from exc
    if not _same_locked_bundle(actual, expected):
        raise RetrievalEncoderError(f"{stage} identity changed")
    return actual


def _stat_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        int(value.st_dev),
        int(value.st_ino),
        int(value.st_mode),
        int(value.st_nlink),
        int(value.st_size),
        int(value.st_mtime_ns),
    )


def _copy_snapshot_file(
    source_root: Path,
    snapshot_root: Path,
    relative: str,
    *,
    expected_size: int | None,
    expected_sha256: str | None,
) -> tuple[int, str]:
    """Stream one regular, single-link source file into a new private file."""

    try:
        relative = validate_bundle_relative_path(relative)
    except ValueError as exc:
        raise RetrievalEncoderError(f"invalid snapshot path: {relative!r}") from exc
    parts = PurePosixPath(relative).parts
    source = source_root.joinpath(*parts)
    destination = snapshot_root.joinpath(*parts)
    try:
        path_before = source.lstat()
    except OSError as exc:
        raise RetrievalEncoderError(
            f"model bundle changed while snapshotting: {relative}"
        ) from exc
    if not stat_module.S_ISREG(path_before.st_mode) or path_before.st_nlink != 1:
        raise RetrievalEncoderError(
            f"model bundle file is no longer a regular single-link file: {relative}"
        )

    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256()
    copied = 0
    try:
        with source.open("rb") as source_handle, destination.open("xb") as target:
            opened_before = os.fstat(source_handle.fileno())
            if (
                not stat_module.S_ISREG(opened_before.st_mode)
                or opened_before.st_nlink != 1
                or not os.path.samestat(path_before, opened_before)
            ):
                raise RetrievalEncoderError(
                    f"model bundle file identity changed before copy: {relative}"
                )
            for chunk in iter(lambda: source_handle.read(1024 * 1024), b""):
                target.write(chunk)
                digest.update(chunk)
                copied += len(chunk)
            opened_after = os.fstat(source_handle.fileno())
            target.flush()
            os.fsync(target.fileno())
            target_stat = os.fstat(target.fileno())
        path_after = source.lstat()
    except RetrievalEncoderError:
        raise
    except (OSError, ValueError) as exc:
        raise RetrievalEncoderError(
            f"model bundle changed while snapshotting: {relative}"
        ) from exc

    if (
        _stat_identity(path_before) != _stat_identity(opened_before)
        or _stat_identity(opened_before) != _stat_identity(opened_after)
        or _stat_identity(opened_before) != _stat_identity(path_after)
    ):
        raise RetrievalEncoderError(
            f"model bundle file changed during copy: {relative}"
        )
    actual_sha256 = digest.hexdigest()
    if expected_size is not None and copied != expected_size:
        raise RetrievalEncoderError(
            f"model bundle file byte length changed during copy: {relative}"
        )
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise RetrievalEncoderError(
            f"model bundle file SHA-256 changed during copy: {relative}"
        )
    if (
        not stat_module.S_ISREG(target_stat.st_mode)
        or target_stat.st_nlink != 1
        or target_stat.st_size != copied
    ):
        raise RetrievalEncoderError(f"invalid private snapshot file: {relative}")
    return copied, actual_sha256


def _create_verified_bundle_snapshot(
    bundle: VerifiedModelBundle,
    *,
    lock_filename: str,
) -> tuple[tempfile.TemporaryDirectory[str], VerifiedModelBundle]:
    """Create and independently verify a full private copy of a locked bundle."""

    try:
        lock_filename = validate_bundle_relative_path(lock_filename)
    except ValueError as exc:
        raise RetrievalEncoderError("invalid model bundle lock filename") from exc
    if len(PurePosixPath(lock_filename).parts) != 1:
        raise RetrievalEncoderError("model bundle lock must be in the bundle root")
    temporary = tempfile.TemporaryDirectory(
        prefix="native-video-retrieval-model-snapshot-"
    )
    try:
        container = Path(temporary.name).resolve(strict=True)
        try:
            os.chmod(container, 0o700)
        except OSError as exc:
            raise RetrievalEncoderError(
                "could not make the model snapshot directory private"
            ) from exc
        snapshot_root = container / "bundle"
        snapshot_root.mkdir(mode=0o700)
        _copy_snapshot_file(
            bundle.root,
            snapshot_root,
            lock_filename,
            expected_size=None,
            expected_sha256=None,
        )
        for entry in bundle.files:
            _copy_snapshot_file(
                bundle.root,
                snapshot_root,
                entry.path,
                expected_size=entry.bytes,
                expected_sha256=entry.sha256,
            )
        snapshot_bundle = _reverify_locked_bundle(
            bundle,
            root=snapshot_root,
            lock_filename=lock_filename,
            stage="private model snapshot before runtime loading",
        )
        return temporary, snapshot_bundle
    except Exception:
        temporary.cleanup()
        raise


def _close_runtime_objects(*objects: Any) -> list[Exception]:
    errors: list[Exception] = []
    seen: set[int] = set()
    for value in objects:
        if value is None or id(value) in seen:
            continue
        seen.add(id(value))
        closer = getattr(value, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as exc:  # pragma: no cover - defensive adapter cleanup
                errors.append(exc)
    return errors


class LocalTransformersVisionTextEncoder:
    """One verified, offline Transformers model used for image and text."""

    def __init__(
        self,
        bundle: VerifiedModelBundle,
        *,
        device: str = "cpu",
        dtype: str | None = None,
        expected_model_contract: Mapping[str, Any] | None = None,
        _lock_filename: str = BUNDLE_LOCK_FILENAME,
        _initial_verification_complete: bool = False,
        _test_only_capability: object | None = None,
    ) -> None:
        self._snapshot_directory: tempfile.TemporaryDirectory[str] | None = None
        self._snapshot_bundle: VerifiedModelBundle | None = None
        self._closed = True
        self._dependencies: _RuntimeDependencies | None = None
        self._processor: Any = None
        self._tokenizer: Any = None
        self._model: Any = None
        if not isinstance(bundle, VerifiedModelBundle):
            raise RetrievalEncoderError("bundle must be a VerifiedModelBundle")
        if not isinstance(device, str) or not device.strip():
            raise RetrievalEncoderError("device must be a non-empty string")
        if dtype is not None and dtype not in _ALLOWED_RUNTIME_DTYPES:
            raise RetrievalEncoderError(
                "dtype must be one of float32, float16, bfloat16, or None"
            )
        expected_payload = None
        if expected_model_contract is not None:
            try:
                expected_payload = model_contract_payload(expected_model_contract)
            except ValueError as exc:
                raise RetrievalEncoderError(f"invalid expected model contract: {exc}") from exc
        allow_test_bundle = _test_only_capability is _TEST_ONLY_BUNDLE_CAPABILITY
        if not allow_test_bundle:
            if not _approved_siglip2_contract_matches(expected_payload):
                raise RetrievalEncoderError(
                    "production encoder accepts only the approved SigLIP2 model contract"
                )
            if not _approved_siglip2_bundle_matches(bundle):
                raise RetrievalEncoderError(
                    "verified bundle does not match the approved SigLIP2 contract"
                )

        snapshot_directory: tempfile.TemporaryDirectory[str] | None = None
        processor: Any = None
        model: Any = None
        try:
            if not _initial_verification_complete:
                _reverify_locked_bundle(
                    bundle,
                    root=bundle.root,
                    lock_filename=_lock_filename,
                    stage="source model bundle before snapshot",
                )
            snapshot_directory, snapshot_bundle = _create_verified_bundle_snapshot(
                bundle,
                lock_filename=_lock_filename,
            )

            # These variables are process-wide because the Transformers import
            # can otherwise initialize network-aware hub helpers first.
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            dependencies = _load_runtime_dependencies()
            torch = dependencies.torch
            try:
                runtime_device = torch.device(device)
            except (TypeError, ValueError, RuntimeError) as exc:
                raise RetrievalEncoderError(f"invalid Torch device: {device}") from exc
            load_kwargs: dict[str, Any] = {
                "local_files_only": True,
                "trust_remote_code": False,
                "use_safetensors": True,
            }
            if dtype is not None:
                torch_dtype = getattr(torch, dtype, None)
                if torch_dtype is None:
                    raise RetrievalEncoderError(f"Torch does not provide dtype {dtype}")
                load_kwargs["dtype"] = torch_dtype
            snapshot_path = str(snapshot_bundle.root)
            try:
                processor = dependencies.auto_processor.from_pretrained(
                    snapshot_path,
                    local_files_only=True,
                    trust_remote_code=False,
                )
                model = dependencies.auto_model.from_pretrained(
                    snapshot_path,
                    **load_kwargs,
                )
            except Exception as exc:
                raise RetrievalEncoderError(
                    "failed to load verified local visual-text model: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc

            model = model.to(runtime_device)
            model.eval()
            tokenizer = getattr(processor, "tokenizer", None)
            if tokenizer is None or not callable(tokenizer):
                raise RetrievalEncoderError(
                    "processor does not expose a callable tokenizer"
                )
            image_method = getattr(model, "get_image_features", None)
            text_method = getattr(model, "get_text_features", None)
            if not callable(image_method) or not callable(text_method):
                raise RetrievalEncoderError(
                    "one local model must expose both get_image_features and "
                    "get_text_features"
                )

            expected_dim = (
                int(expected_payload["embedding_dim"])
                if expected_payload is not None
                else None
            )
            embedding_dim = _embedding_dimension(model.config, expected_dim)
            if not allow_test_bundle:
                if (
                    bundle.model_id != SIGLIP2_MODEL_ID
                    or bundle.model_revision != SIGLIP2_MODEL_REVISION
                    or bundle.processor_sha256 != SIGLIP2_PROCESSOR_SHA256
                    or bundle.bundle_sha256 != SIGLIP2_BUNDLE_SHA256
                    or embedding_dim != SIGLIP2_EMBEDDING_DIM
                ):
                    raise RetrievalEncoderError(
                        "verified bundle does not match the approved SigLIP2 contract"
                    )
            model_contract = model_contract_payload(
                {
                    "model_id": bundle.model_id,
                    "model_revision": bundle.model_revision,
                    "processor_sha256": bundle.processor_sha256,
                    "embedding_dim": embedding_dim,
                    "dtype": VECTOR_DTYPE,
                    "pooling": VECTOR_POOLING,
                    "l2_normalized": True,
                    "language_profile": VECTOR_LANGUAGE_PROFILE,
                    "similarity": VECTOR_SIMILARITY,
                }
            )
            if expected_payload is not None and model_contract != expected_payload:
                raise RetrievalEncoderError(
                    "loaded model does not match expected model contract"
                )
            max_text_tokens = _text_token_limit(model.config, tokenizer)
        except Exception as exc:
            cleanup_errors = _close_runtime_objects(model, processor)
            model = None
            processor = None
            gc.collect()
            if snapshot_directory is not None:
                try:
                    snapshot_directory.cleanup()
                except Exception as cleanup_exc:
                    raise RetrievalEncoderError(
                        "model loading failed and the private snapshot could not be "
                        f"removed: {type(cleanup_exc).__name__}: {cleanup_exc}"
                    ) from exc
            if cleanup_errors:
                cleanup_exc = cleanup_errors[0]
                raise RetrievalEncoderError(
                    "model loading failed and a runtime object could not be closed: "
                    f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                ) from exc
            if isinstance(exc, RetrievalEncoderError):
                raise
            raise RetrievalEncoderError(
                "failed to initialize the verified local visual-text model: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

        self.model_id = bundle.model_id
        self.model_revision = bundle.model_revision
        self.processor_sha256 = bundle.processor_sha256
        self.bundle_sha256 = bundle.bundle_sha256
        self.embedding_dim = embedding_dim
        self.bundle = bundle
        self.device = device
        self.dtype = dtype
        self.max_text_tokens = max_text_tokens
        self._model_contract = model_contract
        self.model_contract_sha256 = model_contract_sha256(model_contract)
        self._model_contract_receipt = build_model_contract_receipt(
            model_contract,
            bundle=bundle,
        )
        self._dependencies = dependencies
        self._runtime_device = runtime_device
        self._processor = processor
        self._tokenizer = tokenizer
        self._model = model
        self._snapshot_directory = snapshot_directory
        self._snapshot_bundle = snapshot_bundle
        self._closed = False

    @classmethod
    def from_bundle_lock(
        cls,
        lock_path: str | Path,
        *,
        device: str = "cpu",
        dtype: str | None = None,
        expected_model_contract: Mapping[str, Any] | None = None,
        expected_processor_paths: Iterable[str] | None = None,
        expected_bundle_sha256: str | None = None,
    ) -> "LocalTransformersVisionTextEncoder":
        """Load only the fixed approved SigLIP2 bundle, fully offline."""

        return cls._from_bundle_lock_impl(
            lock_path,
            device=device,
            dtype=dtype,
            expected_model_contract=expected_model_contract,
            expected_processor_paths=expected_processor_paths,
            expected_bundle_sha256=expected_bundle_sha256,
            _allow_test_bundle=False,
        )

    @classmethod
    def _from_bundle_lock_for_test(
        cls,
        lock_path: str | Path,
        *,
        device: str = "cpu",
        dtype: str | None = None,
        expected_model_contract: Mapping[str, Any] | None = None,
        expected_processor_paths: Iterable[str] | None = None,
        expected_bundle_sha256: str | None = None,
    ) -> "LocalTransformersVisionTextEncoder":
        """Private synthetic-bundle seam; never use this for production search."""

        if expected_model_contract is None:
            raise RetrievalEncoderError(
                "test-only bundle loader requires an expected model contract"
            )
        return cls._from_bundle_lock_impl(
            lock_path,
            device=device,
            dtype=dtype,
            expected_model_contract=expected_model_contract,
            expected_processor_paths=expected_processor_paths,
            expected_bundle_sha256=expected_bundle_sha256,
            _allow_test_bundle=True,
        )

    @classmethod
    def _from_bundle_lock_impl(
        cls,
        lock_path: str | Path,
        *,
        device: str,
        dtype: str | None,
        expected_model_contract: Mapping[str, Any] | None,
        expected_processor_paths: Iterable[str] | None,
        expected_bundle_sha256: str | None,
        _allow_test_bundle: bool,
    ) -> "LocalTransformersVisionTextEncoder":
        """Shared lock loader with an explicit private synthetic-test switch."""

        supplied = Path(lock_path).expanduser()
        if not supplied.name:
            raise RetrievalEncoderError("bundle lock path must name a file")
        expected_payload = None
        if expected_model_contract is not None:
            try:
                expected_payload = model_contract_payload(expected_model_contract)
            except ValueError as exc:
                raise RetrievalEncoderError(f"invalid expected model contract: {exc}") from exc
        requested_processor_paths = None
        if expected_processor_paths is not None:
            try:
                requested_processor_paths = tuple(expected_processor_paths)
            except TypeError as exc:
                raise RetrievalEncoderError(
                    "expected processor allowlist must be iterable"
                ) from exc
        approved_processor_paths = None
        if requested_processor_paths is not None:
            try:
                approved_processor_paths = tuple(sorted(requested_processor_paths))
            except TypeError as exc:
                raise RetrievalEncoderError(
                    "expected processor allowlist must contain sortable paths"
                ) from exc
        try:
            if _allow_test_bundle:
                if expected_payload is None:
                    raise RetrievalEncoderError(
                        "test-only bundle loader requires an expected model contract"
                    )
                bundle = verify_local_model_bundle(
                    supplied.parent,
                    expected_model_id=str(expected_payload["model_id"]),
                    expected_model_revision=str(expected_payload["model_revision"]),
                    expected_processor_sha256=str(expected_payload["processor_sha256"]),
                    expected_processor_paths=requested_processor_paths,
                    expected_bundle_sha256=expected_bundle_sha256,
                    lock_filename=supplied.name,
                )
            else:
                _require_approved_siglip2_request(
                    expected_payload,
                    expected_processor_paths=approved_processor_paths,
                    expected_bundle_sha256=expected_bundle_sha256,
                )
                bundle = verify_siglip2_bundle(
                    supplied.parent,
                    lock_filename=supplied.name,
                )
        except RetrievalEncoderError:
            raise
        except ValueError as exc:
            raise RetrievalEncoderError(f"local model bundle validation failed: {exc}") from exc
        return cls(
            bundle,
            device=device,
            dtype=dtype,
            expected_model_contract=expected_payload,
            _lock_filename=supplied.name,
            _initial_verification_complete=True,
            _test_only_capability=(
                _TEST_ONLY_BUNDLE_CAPABILITY if _allow_test_bundle else None
            ),
        )

    @property
    def model_contract(self) -> Mapping[str, Any]:
        return dict(self._model_contract)

    @property
    def model_contract_receipt(self) -> Mapping[str, Any]:
        """Return the metadata-only identity receipt for the loaded model."""

        return dict(self._model_contract_receipt)

    @property
    def contract_receipt(self) -> Mapping[str, Any]:
        """Compatibility alias for :attr:`model_contract_receipt`."""

        return self.model_contract_receipt

    def _ensure_open(self) -> None:
        if (
            self._closed
            or self._dependencies is None
            or self._processor is None
            or self._tokenizer is None
            or self._model is None
        ):
            raise RetrievalEncoderError("local encoder is closed")

    def close(self) -> None:
        """Release runtime objects and remove the private model snapshot."""

        runtime_objects = (self._model, self._processor)
        self._closed = True
        self._model = None
        self._processor = None
        self._tokenizer = None
        self._dependencies = None
        errors = _close_runtime_objects(*runtime_objects)
        runtime_objects = (None, None)
        gc.collect()

        snapshot_directory = self._snapshot_directory
        if snapshot_directory is not None:
            try:
                snapshot_directory.cleanup()
            except Exception as exc:
                errors.append(exc)
            else:
                self._snapshot_directory = None
                self._snapshot_bundle = None
        if errors:
            error = errors[0]
            raise RetrievalEncoderError(
                "failed to close the local encoder completely: "
                f"{type(error).__name__}: {error}"
            ) from error

    def __enter__(self) -> "LocalTransformersVisionTextEncoder":
        self._ensure_open()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def encode_images(self, frames: Any) -> np.ndarray:
        """Encode NCHW uint8 RGB frames and apply the frozen pooling rule."""

        self._ensure_open()
        array = np.asarray(frames)
        if (
            array.dtype != np.uint8
            or array.ndim != 4
            or array.shape[0] <= 0
            or array.shape[1] != 3
            or array.shape[2] <= 0
            or array.shape[3] <= 0
        ):
            raise RetrievalEncoderError(
                "frames must be a non-empty NCHW uint8 RGB array with three channels"
            )
        images = []
        for frame in array:
            rgb = np.ascontiguousarray(np.transpose(frame, (1, 2, 0)))
            image = self._dependencies.image.fromarray(rgb)
            if getattr(image, "mode", "RGB") != "RGB":
                image = image.convert("RGB")
            images.append(image)
        try:
            inputs = self._processor(images=images, return_tensors="pt")
        except Exception as exc:
            raise RetrievalEncoderError(
                f"image processor failed: {type(exc).__name__}: {exc}"
            ) from exc
        moved = _move_inputs_to_device(inputs, self._runtime_device)
        with self._dependencies.torch.inference_mode():
            result = self._model.get_image_features(**moved)
        matrix = _feature_matrix(result, label="image feature output")
        if matrix.shape[0] != array.shape[0]:
            raise RetrievalEncoderError(
                "image model returned a different number of frame embeddings"
            )
        return pool_frame_embeddings_float32(
            matrix,
            expected_dim=self.embedding_dim,
        )

    def _validate_query(self, text: str) -> None:
        self._ensure_open()
        if not isinstance(text, str):
            raise RetrievalEncoderError("query text must be a string")
        if not text.strip():
            raise RetrievalEncoderError("query text must not be empty or whitespace")
        try:
            encoded = self._tokenizer(
                text,
                add_special_tokens=True,
                padding=False,
                truncation=False,
                return_attention_mask=False,
                return_token_type_ids=False,
            )
        except Exception as exc:
            raise RetrievalEncoderError(
                f"query tokenization failed: {type(exc).__name__}: {exc}"
            ) from exc
        count = _token_count(encoded)
        if count > self.max_text_tokens:
            raise RetrievalEncoderError(
                "query text exceeds the model token limit: "
                f"{count} > {self.max_text_tokens}"
            )

    def encode_text(self, text: str) -> np.ndarray:
        """Encode one bounded query without tokenizer truncation."""

        self._validate_query(text)
        try:
            inputs = self._processor(
                text=[text],
                add_special_tokens=True,
                padding="max_length",
                max_length=self.max_text_tokens,
                truncation=False,
                return_tensors="pt",
            )
        except Exception as exc:
            raise RetrievalEncoderError(
                f"text processor failed: {type(exc).__name__}: {exc}"
            ) from exc
        moved = _move_inputs_to_device(inputs, self._runtime_device)
        with self._dependencies.torch.inference_mode():
            result = self._model.get_text_features(**moved)
        matrix = _feature_matrix(result, label="text feature output")
        if matrix.shape[0] != 1:
            raise RetrievalEncoderError("text model must return exactly one query embedding")
        return normalize_query_embedding_float32(
            matrix[0],
            expected_dim=self.embedding_dim,
        )
