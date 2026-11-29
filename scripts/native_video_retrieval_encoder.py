"""Weight-free interfaces and a strict offline visual-text encoder adapter.

The numerical helpers are intentionally independent of Transformers.  The
runtime adapter imports Torch, Pillow, and Transformers only after a complete
local bundle lock has been verified, and it never resolves a remote model ID.
"""

from __future__ import annotations

from dataclasses import dataclass
import gc
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat as stat_module
import tempfile
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

import numpy as np

try:
    from scripts.native_video_retrieval_contract import (
        VECTOR_DTYPE,
        VECTOR_LANGUAGE_PROFILE,
        VECTOR_POOLING,
        VECTOR_SIMILARITY,
        model_contract_payload,
    )
    from scripts.native_video_retrieval_processor import (
        BUNDLE_LOCK_FILENAME,
        VerifiedModelBundle,
        validate_bundle_relative_path,
        verify_local_model_bundle,
    )
except ModuleNotFoundError:
    from native_video_retrieval_contract import (
        VECTOR_DTYPE,
        VECTOR_LANGUAGE_PROFILE,
        VECTOR_POOLING,
        VECTOR_SIMILARITY,
        model_contract_payload,
    )
    from native_video_retrieval_processor import (
        BUNDLE_LOCK_FILENAME,
        VerifiedModelBundle,
        validate_bundle_relative_path,
        verify_local_model_bundle,
    )


_ALLOWED_RUNTIME_DTYPES = frozenset({"float32", "float16", "bfloat16"})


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
        _reverify_locked_bundle(
            bundle,
            root=bundle.root,
            lock_filename=lock_filename,
            stage="source model bundle before runtime loading",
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

            # Transformers never receives the source path.  Nevertheless, a
            # source mutation during dependency/model loading is a hard failure,
            # and the private bytes are checked again before they remain live.
            _reverify_locked_bundle(
                snapshot_bundle,
                root=snapshot_bundle.root,
                lock_filename=_lock_filename,
                stage="private model snapshot after runtime loading",
            )
            _reverify_locked_bundle(
                bundle,
                root=bundle.root,
                lock_filename=_lock_filename,
                stage="source model bundle after runtime loading",
            )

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
        self.embedding_dim = embedding_dim
        self.bundle = bundle
        self.device = device
        self.dtype = dtype
        self.max_text_tokens = max_text_tokens
        self._model_contract = model_contract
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
        """Verify a lock and load its local model without any network fallback."""

        supplied = Path(lock_path).expanduser()
        if not supplied.name:
            raise RetrievalEncoderError("bundle lock path must name a file")
        expected_payload = None
        if expected_model_contract is not None:
            try:
                expected_payload = model_contract_payload(expected_model_contract)
            except ValueError as exc:
                raise RetrievalEncoderError(f"invalid expected model contract: {exc}") from exc
        try:
            bundle = verify_local_model_bundle(
                supplied.parent,
                expected_model_id=(
                    str(expected_payload["model_id"])
                    if expected_payload is not None
                    else None
                ),
                expected_model_revision=(
                    str(expected_payload["model_revision"])
                    if expected_payload is not None
                    else None
                ),
                expected_processor_sha256=(
                    str(expected_payload["processor_sha256"])
                    if expected_payload is not None
                    else None
                ),
                expected_processor_paths=expected_processor_paths,
                expected_bundle_sha256=expected_bundle_sha256,
                lock_filename=supplied.name,
            )
        except ValueError as exc:
            raise RetrievalEncoderError(f"local model bundle validation failed: {exc}") from exc
        return cls(
            bundle,
            device=device,
            dtype=dtype,
            expected_model_contract=expected_payload,
            _lock_filename=supplied.name,
            _initial_verification_complete=True,
        )

    @property
    def model_contract(self) -> Mapping[str, Any]:
        return dict(self._model_contract)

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
