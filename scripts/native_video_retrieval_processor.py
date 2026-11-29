"""Strict local model-bundle and processor-manifest helpers.

Retrieval v1 identifies a processor by the SHA-256 of a canonical JSON list.
Every list item has exactly ``path``, ``bytes``, and ``sha256``; paths are
sorted POSIX-relative paths.  The bundle lock extends the same inventory to
every local model file.  Nothing in this module downloads or imports a model.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat as stat_module
from typing import Any, Iterable
import uuid


BUNDLE_LOCK_FILENAME = "RETRIEVAL_MODEL_BUNDLE_LOCK.json"
BUNDLE_LOCK_FORMAT = "native-video-retrieval-model-bundle-lock-1"
BUNDLE_LOCK_SCHEMA_VERSION = 1

# The only production embedding bundle approved for this Mac receiver.  These
# values are copied from the checksum-bound FinalRepair Kit metadata; the Kit
# intentionally contains no model weights.  Keep the generic helpers below
# useful for small synthetic test bundles, while ``verify_siglip2_bundle``
# applies this fixed production identity.
SIGLIP2_MODEL_ID = "google/siglip2-base-patch16-224"
SIGLIP2_MODEL_REVISION = "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2"
SIGLIP2_PROCESSOR_PATHS = (
    "preprocessor_config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer.model",
    "tokenizer_config.json",
)
SIGLIP2_BUNDLE_PATHS = (
    "config.json",
    "model.safetensors",
    *SIGLIP2_PROCESSOR_PATHS,
)
SIGLIP2_PROCESSOR_SHA256 = (
    "18c0c09c274c3424cb0a81175399c2f1294b3cae750939c8690d63fb2ba25b5b"
)
SIGLIP2_BUNDLE_SHA256 = (
    "843d6913a229ef8af05d8eb4215cb364b46917593427466c1f3e6fa52c3ed4ea"
)
SIGLIP2_EMBEDDING_DIM = 768
# Short aliases make the lock identity convenient to consume without making
# callers reconstruct it from a report or a model-cache path.
SIGLIP2_REVISION = SIGLIP2_MODEL_REVISION
SIGLIP2_PROCESSOR_SHA = SIGLIP2_PROCESSOR_SHA256
SIGLIP2_BUNDLE_SHA = SIGLIP2_BUNDLE_SHA256
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
IMMUTABLE_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
FILE_ENTRY_FIELDS = frozenset({"path", "bytes", "sha256"})
BUNDLE_LOCK_FIELDS = frozenset(
    {
        "schema_version",
        "format",
        "model_id",
        "model_revision",
        "files",
        "processor_paths",
        "processor_sha256",
        "bundle_sha256",
    }
)
UNSAFE_PICKLE_WEIGHT_SUFFIXES = (
    ".bin",
    ".ckpt",
    ".pickle",
    ".pkl",
    ".pt",
    ".pth",
)


class RetrievalBundleError(ValueError):
    """A processor manifest or local model bundle is not strictly valid."""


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


@dataclass(frozen=True)
class BundleFileEntry:
    """One immutable file-inventory entry."""

    path: str
    bytes: int
    sha256: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "bytes": self.bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class VerifiedModelBundle:
    """Identity returned only after the full bundle has been verified."""

    root: Path
    model_id: str
    model_revision: str
    files: tuple[BundleFileEntry, ...]
    processor_paths: tuple[str, ...]
    processor_sha256: str
    bundle_sha256: str


def canonical_json_bytes(value: Any) -> bytes:
    """Return the frozen UTF-8 canonical JSON representation."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def validate_bundle_relative_path(value: Any) -> str:
    """Validate and return one canonical cross-platform relative path."""

    if not isinstance(value, str) or not value:
        raise RetrievalBundleError("bundle path must be a non-empty string")
    if "\x00" in value:
        raise RetrievalBundleError("bundle path contains NUL")
    if "\\" in value:
        raise RetrievalBundleError("bundle path must use POSIX separators")
    posix_path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if posix_path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
        raise RetrievalBundleError(f"absolute bundle path is forbidden: {value!r}")
    if any(part in {"", ".", ".."} for part in posix_path.parts):
        raise RetrievalBundleError(f"non-canonical bundle path is forbidden: {value!r}")
    if posix_path.as_posix() != value:
        raise RetrievalBundleError(f"non-canonical bundle path is forbidden: {value!r}")
    return value


def _validated_root(bundle_root: str | Path) -> Path:
    supplied = Path(bundle_root).expanduser()
    if _is_reparse_path(supplied):
        raise RetrievalBundleError("model bundle root must not be a symlink or junction")
    try:
        root = supplied.resolve(strict=True)
    except OSError as exc:
        raise RetrievalBundleError(f"model bundle root is missing: {supplied}") from exc
    if not root.is_dir():
        raise RetrievalBundleError(f"model bundle root is not a directory: {root}")
    return root


def _normalize_paths(
    values: Iterable[Any],
    *,
    label: str,
    require_sorted: bool,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise RetrievalBundleError(f"{label} must be an array of paths")
    try:
        paths = tuple(validate_bundle_relative_path(value) for value in values)
    except TypeError as exc:
        raise RetrievalBundleError(f"{label} must be an array of paths") from exc
    if not paths:
        raise RetrievalBundleError(f"{label} must not be empty")
    if len(paths) != len(set(paths)):
        raise RetrievalBundleError(f"{label} contains duplicate paths")
    folded: dict[str, str] = {}
    for path in paths:
        previous = folded.setdefault(path.casefold(), path)
        if previous != path:
            raise RetrievalBundleError(
                f"{label} contains case-colliding paths: {previous!r}, {path!r}"
            )
    ordered = tuple(sorted(paths))
    if require_sorted and paths != ordered:
        raise RetrievalBundleError(f"{label} must be sorted by POSIX relative path")
    return ordered


def _resolve_bundle_file(root: Path, relative: str) -> Path:
    current = root
    for part in PurePosixPath(relative).parts:
        if _is_reparse_path(current):
            raise RetrievalBundleError(
                f"bundle path traverses a symlink or junction: {relative}"
            )
        try:
            matches = [
                child
                for child in current.iterdir()
                if child.name.casefold() == part.casefold()
            ]
        except OSError as exc:
            raise RetrievalBundleError(f"bundle path is unreadable: {relative}") from exc
        if not matches:
            raise RetrievalBundleError(f"bundle file is missing: {relative}")
        if len(matches) != 1:
            raise RetrievalBundleError(f"bundle path has a case collision: {relative}")
        child = matches[0]
        if child.name != part:
            raise RetrievalBundleError(
                f"bundle path case does not match the filesystem: {relative}"
            )
        if _is_reparse_path(child):
            raise RetrievalBundleError(
                f"bundle symlink or junction is forbidden: {relative}"
            )
        current = child
    if not current.exists():
        raise RetrievalBundleError(f"bundle file is missing: {relative}")
    if not current.is_file():
        raise RetrievalBundleError(f"bundle manifest path is not a file: {relative}")
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise RetrievalBundleError(f"bundle path escapes its root: {relative}") from exc
    if current.stat().st_nlink != 1:
        raise RetrievalBundleError(f"bundle hardlink is forbidden: {relative}")
    return current


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    try:
        final = path.lstat()
    except OSError as exc:
        raise RetrievalBundleError(f"bundle file changed while hashing: {path.name}") from exc
    if _is_reparse_path(path) or not stat_module.S_ISREG(final.st_mode):
        raise RetrievalBundleError(f"bundle file changed while hashing: {path.name}")
    identity_before = (
        before.st_dev,
        before.st_ino,
        before.st_mode,
        before.st_nlink,
    )
    identity_after = (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_nlink,
    )
    identity_final = (
        final.st_dev,
        final.st_ino,
        final.st_mode,
        final.st_nlink,
    )
    if (
        identity_before != identity_after
        or identity_before != identity_final
        or (before.st_size, before.st_mtime_ns)
        != (after.st_size, after.st_mtime_ns)
        or (before.st_size, before.st_mtime_ns)
        != (final.st_size, final.st_mtime_ns)
    ):
        raise RetrievalBundleError(f"bundle file changed while hashing: {path.name}")
    return before.st_size, digest.hexdigest()


def _file_entry(root: Path, relative: str) -> BundleFileEntry:
    path = _resolve_bundle_file(root, relative)
    size, digest = _sha256_file(path)
    return BundleFileEntry(path=relative, bytes=size, sha256=digest)


def _parse_file_entries(
    value: Any,
    *,
    label: str,
    require_sorted: bool = True,
) -> tuple[BundleFileEntry, ...]:
    if not isinstance(value, list) or not value:
        raise RetrievalBundleError(f"{label} must be a non-empty array")
    entries: list[BundleFileEntry] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict) or set(item) != FILE_ENTRY_FIELDS:
            raise RetrievalBundleError(
                f"{label}[{index}] must contain exactly path, bytes, sha256"
            )
        path = validate_bundle_relative_path(item["path"])
        size = item["bytes"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise RetrievalBundleError(f"{label}[{index}].bytes must be >= 0")
        digest = item["sha256"]
        if not isinstance(digest, str) or SHA256_RE.fullmatch(digest) is None:
            raise RetrievalBundleError(
                f"{label}[{index}].sha256 must be lowercase SHA-256"
            )
        entries.append(BundleFileEntry(path=path, bytes=size, sha256=digest))
    ordered_paths = _normalize_paths(
        [entry.path for entry in entries],
        label=f"{label} paths",
        require_sorted=require_sorted,
    )
    by_path = {entry.path: entry for entry in entries}
    return tuple(by_path[path] for path in ordered_paths)


def build_processor_manifest(
    bundle_root: str | Path,
    processor_paths: Iterable[str],
) -> list[dict[str, Any]]:
    """Build the exact sorted processor manifest from an explicit allowlist."""

    root = _validated_root(bundle_root)
    paths = _normalize_paths(
        processor_paths,
        label="processor allowlist",
        require_sorted=False,
    )
    return [_file_entry(root, path).as_dict() for path in paths]


def processor_manifest_sha256(manifest: Any) -> str:
    """Validate a manifest's shape/order and hash its canonical JSON list."""

    entries = _parse_file_entries(manifest, label="processor manifest")
    return canonical_sha256([entry.as_dict() for entry in entries])


def verify_processor_manifest(
    bundle_root: str | Path,
    manifest: Any,
    *,
    expected_paths: Iterable[str],
    expected_sha256: str | None = None,
) -> str:
    """Verify manifest allowlist, file lengths/hashes, and optional digest."""

    root = _validated_root(bundle_root)
    entries = _parse_file_entries(manifest, label="processor manifest")
    allowed = _normalize_paths(
        expected_paths,
        label="expected processor allowlist",
        require_sorted=False,
    )
    actual_paths = tuple(entry.path for entry in entries)
    if actual_paths != allowed:
        missing = sorted(set(allowed) - set(actual_paths))
        unexpected = sorted(set(actual_paths) - set(allowed))
        raise RetrievalBundleError(
            "processor allowlist mismatch: "
            f"missing={missing}, unexpected={unexpected}"
        )
    for entry in entries:
        actual = _file_entry(root, entry.path)
        if actual.bytes != entry.bytes:
            raise RetrievalBundleError(
                f"processor file byte length mismatch: {entry.path}"
            )
        if actual.sha256 != entry.sha256:
            raise RetrievalBundleError(f"processor file SHA-256 mismatch: {entry.path}")
    digest = canonical_sha256([entry.as_dict() for entry in entries])
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or SHA256_RE.fullmatch(
            expected_sha256
        ) is None:
            raise RetrievalBundleError(
                "expected processor SHA-256 must be lowercase SHA-256"
            )
        if digest != expected_sha256:
            raise RetrievalBundleError("processor manifest SHA-256 mismatch")
    return digest


def _enumerate_bundle_files(
    root: Path,
    *,
    lock_filename: str,
) -> tuple[BundleFileEntry, ...]:
    relative_paths: list[str] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            raise RetrievalBundleError(f"bundle directory is unreadable: {directory}") from exc
        for path in children:
            relative = validate_bundle_relative_path(path.relative_to(root).as_posix())
            if _is_reparse_path(path):
                raise RetrievalBundleError(
                    f"bundle symlink or junction is forbidden: {relative}"
                )
            if path.is_dir():
                pending.append(path)
                continue
            if not path.is_file():
                raise RetrievalBundleError(f"unsupported bundle entry: {relative}")
            if relative == lock_filename:
                continue
            relative_paths.append(relative)
    ordered = _normalize_paths(
        relative_paths,
        label="bundle file inventory",
        require_sorted=False,
    )
    return tuple(_file_entry(root, path) for path in ordered)


def _validate_safe_weight_inventory(files: Iterable[BundleFileEntry]) -> None:
    paths = tuple(entry.path for entry in files)
    unsafe = sorted(
        path
        for path in paths
        if path.casefold().endswith(UNSAFE_PICKLE_WEIGHT_SUFFIXES)
    )
    if unsafe:
        raise RetrievalBundleError(
            f"pickle-backed model weight files are forbidden: {unsafe}"
        )
    if not any(path.casefold().endswith(".safetensors") for path in paths):
        raise RetrievalBundleError("model bundle must contain safetensors weights")


def _validate_model_identity(model_id: Any, model_revision: Any) -> tuple[str, str]:
    if (
        not isinstance(model_id, str)
        or not model_id
        or model_id != model_id.strip()
    ):
        raise RetrievalBundleError("model_id must be a non-empty exact string")
    if (
        not isinstance(model_revision, str)
        or IMMUTABLE_REVISION_RE.fullmatch(model_revision) is None
    ):
        raise RetrievalBundleError(
            "model_revision must be an immutable 40-character lowercase commit SHA"
        )
    return model_id, model_revision


def _validate_lock_filename(value: str) -> str:
    value = validate_bundle_relative_path(value)
    if len(PurePosixPath(value).parts) != 1:
        raise RetrievalBundleError("bundle lock must be in the bundle root")
    return value


def build_bundle_lock(
    bundle_root: str | Path,
    *,
    model_id: str,
    model_revision: str,
    processor_paths: Iterable[str],
    lock_filename: str = BUNDLE_LOCK_FILENAME,
) -> dict[str, Any]:
    """Build, but do not write, a canonical lock for every bundle file."""

    root = _validated_root(bundle_root)
    model_id, model_revision = _validate_model_identity(model_id, model_revision)
    lock_filename = _validate_lock_filename(lock_filename)
    paths = _normalize_paths(
        processor_paths,
        label="processor allowlist",
        require_sorted=False,
    )
    files = _enumerate_bundle_files(root, lock_filename=lock_filename)
    if not files:
        raise RetrievalBundleError("model bundle contains no model files")
    _validate_safe_weight_inventory(files)
    by_path = {entry.path: entry for entry in files}
    missing = sorted(set(paths) - set(by_path))
    if missing:
        raise RetrievalBundleError(f"processor bundle files are missing: {missing}")
    processor_manifest = [by_path[path].as_dict() for path in paths]
    unsigned = {
        "schema_version": BUNDLE_LOCK_SCHEMA_VERSION,
        "format": BUNDLE_LOCK_FORMAT,
        "model_id": model_id,
        "model_revision": model_revision,
        "files": [entry.as_dict() for entry in files],
        "processor_paths": list(paths),
        "processor_sha256": canonical_sha256(processor_manifest),
    }
    return {**unsigned, "bundle_sha256": canonical_sha256(unsigned)}


def write_bundle_lock(
    bundle_root: str | Path,
    *,
    model_id: str,
    model_revision: str,
    processor_paths: Iterable[str],
    lock_filename: str = BUNDLE_LOCK_FILENAME,
) -> dict[str, Any]:
    """Atomically create a newly calculated local bundle lock.

    The lock is immutable once published.  A hard-link publish gives us
    create-if-absent semantics on Windows, so a concurrent writer cannot be
    silently overwritten between the existence check and publication.
    """

    root = _validated_root(bundle_root)
    lock_filename = _validate_lock_filename(lock_filename)
    lock_path = root / lock_filename
    if os.path.lexists(lock_path) or _is_reparse_path(lock_path):
        raise RetrievalBundleError(f"bundle lock already exists: {lock_path}")
    payload = build_bundle_lock(
        root,
        model_id=model_id,
        model_revision=model_revision,
        processor_paths=processor_paths,
        lock_filename=lock_filename,
    )
    temporary = root / f".{lock_filename}.{uuid.uuid4().hex}.tmp"
    try:
        encoded = (
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            ).encode("utf-8")
            + b"\n"
        )
        with temporary.open("xb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, lock_path)
        except FileExistsError as exc:
            raise RetrievalBundleError(
                f"bundle lock already exists: {lock_path}"
            ) from exc
    finally:
        if os.path.lexists(temporary):
            temporary.unlink()
    return payload


def _strict_json_object(raw: bytes, *, label: str) -> dict[str, Any]:
    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise RetrievalBundleError(f"{label} contains duplicate JSON key: {key}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise RetrievalBundleError(
            f"{label} contains non-standard JSON number: {value}"
        )

    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=no_duplicates,
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RetrievalBundleError(f"{label} is not strict UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise RetrievalBundleError(f"{label} must contain a JSON object")
    return value


def verify_local_model_bundle(
    bundle_root: str | Path,
    *,
    expected_model_id: str | None = None,
    expected_model_revision: str | None = None,
    expected_processor_sha256: str | None = None,
    expected_processor_paths: Iterable[str] | None = None,
    expected_file_paths: Iterable[str] | None = None,
    expected_bundle_sha256: str | None = None,
    lock_filename: str = BUNDLE_LOCK_FILENAME,
) -> VerifiedModelBundle:
    """Verify the lock, exact inventory, identity, and every local file."""

    root = _validated_root(bundle_root)
    if expected_model_id is not None and (
        not isinstance(expected_model_id, str)
        or not expected_model_id
        or expected_model_id != expected_model_id.strip()
    ):
        raise RetrievalBundleError("expected model_id must be a non-empty exact string")
    if expected_model_revision is not None and (
        not isinstance(expected_model_revision, str)
        or IMMUTABLE_REVISION_RE.fullmatch(expected_model_revision) is None
    ):
        raise RetrievalBundleError(
            "expected model_revision must be an immutable 40-character lowercase commit SHA"
        )
    if expected_processor_sha256 is not None and (
        not isinstance(expected_processor_sha256, str)
        or SHA256_RE.fullmatch(expected_processor_sha256) is None
    ):
        raise RetrievalBundleError(
            "expected processor SHA-256 must be lowercase SHA-256"
        )
    if expected_bundle_sha256 is not None and (
        not isinstance(expected_bundle_sha256, str)
        or SHA256_RE.fullmatch(expected_bundle_sha256) is None
    ):
        raise RetrievalBundleError("expected bundle SHA-256 must be lowercase SHA-256")
    lock_filename = _validate_lock_filename(lock_filename)
    lock_path = _resolve_bundle_file(root, lock_filename)
    payload = _strict_json_object(lock_path.read_bytes(), label="bundle lock")
    if set(payload) != BUNDLE_LOCK_FIELDS:
        missing = sorted(BUNDLE_LOCK_FIELDS - set(payload))
        unexpected = sorted(set(payload) - BUNDLE_LOCK_FIELDS)
        raise RetrievalBundleError(
            f"bundle lock fields mismatch: missing={missing}, unexpected={unexpected}"
        )
    if (
        isinstance(payload["schema_version"], bool)
        or not isinstance(payload["schema_version"], int)
        or payload["schema_version"] != BUNDLE_LOCK_SCHEMA_VERSION
    ):
        raise RetrievalBundleError("unsupported bundle lock schema_version")
    if payload["format"] != BUNDLE_LOCK_FORMAT:
        raise RetrievalBundleError("unsupported bundle lock format")
    model_id, model_revision = _validate_model_identity(
        payload["model_id"], payload["model_revision"]
    )
    if expected_model_id is not None and model_id != expected_model_id:
        raise RetrievalBundleError("bundle model_id mismatch")
    if expected_model_revision is not None and model_revision != expected_model_revision:
        raise RetrievalBundleError("bundle model_revision mismatch")

    files = _parse_file_entries(payload["files"], label="bundle lock files")
    _validate_safe_weight_inventory(files)
    if lock_filename in {entry.path for entry in files}:
        raise RetrievalBundleError("bundle lock must not inventory itself")
    processor_paths = _normalize_paths(
        payload["processor_paths"],
        label="bundle processor_paths",
        require_sorted=True,
    )
    file_by_path = {entry.path: entry for entry in files}
    missing_processor_files = sorted(set(processor_paths) - set(file_by_path))
    if missing_processor_files:
        raise RetrievalBundleError(
            f"bundle processor files are missing: {missing_processor_files}"
        )
    if expected_processor_paths is not None:
        expected_paths = _normalize_paths(
            expected_processor_paths,
            label="expected processor allowlist",
            require_sorted=False,
        )
        if processor_paths != expected_paths:
            missing = sorted(set(expected_paths) - set(processor_paths))
            unexpected = sorted(set(processor_paths) - set(expected_paths))
            raise RetrievalBundleError(
                "processor allowlist mismatch: "
                f"missing={missing}, unexpected={unexpected}"
            )
    processor_manifest = [file_by_path[path].as_dict() for path in processor_paths]
    processor_sha256 = canonical_sha256(processor_manifest)
    if payload["processor_sha256"] != processor_sha256:
        raise RetrievalBundleError("bundle processor manifest SHA-256 mismatch")
    if (
        expected_processor_sha256 is not None
        and processor_sha256 != expected_processor_sha256
    ):
        raise RetrievalBundleError("bundle processor SHA-256 does not match contract")

    unsigned = {key: value for key, value in payload.items() if key != "bundle_sha256"}
    bundle_sha256 = canonical_sha256(unsigned)
    if payload["bundle_sha256"] != bundle_sha256:
        raise RetrievalBundleError("bundle lock canonical SHA-256 mismatch")
    if expected_bundle_sha256 is not None and bundle_sha256 != expected_bundle_sha256:
        raise RetrievalBundleError("bundle SHA-256 does not match expected lock")

    actual_entries = _enumerate_bundle_files(root, lock_filename=lock_filename)
    actual_paths = {entry.path for entry in actual_entries}
    locked_paths = set(file_by_path)
    if actual_paths != locked_paths:
        missing = sorted(locked_paths - actual_paths)
        unexpected = sorted(actual_paths - locked_paths)
        raise RetrievalBundleError(
            f"bundle file inventory mismatch: missing={missing}, unexpected={unexpected}"
        )
    if expected_file_paths is not None:
        expected_files = _normalize_paths(
            expected_file_paths,
            label="expected bundle file allowlist",
            require_sorted=False,
        )
        if tuple(sorted(actual_paths)) != expected_files:
            missing = sorted(set(expected_files) - actual_paths)
            unexpected = sorted(actual_paths - set(expected_files))
            raise RetrievalBundleError(
                "bundle file allowlist mismatch: "
                f"missing={missing}, unexpected={unexpected}"
            )
    actual_by_path = {entry.path: entry for entry in actual_entries}
    for entry in files:
        actual = actual_by_path[entry.path]
        if actual.bytes != entry.bytes:
            raise RetrievalBundleError(f"bundle file byte length mismatch: {entry.path}")
        if actual.sha256 != entry.sha256:
            raise RetrievalBundleError(f"bundle file SHA-256 mismatch: {entry.path}")

    return VerifiedModelBundle(
        root=root,
        model_id=model_id,
        model_revision=model_revision,
        files=files,
        processor_paths=processor_paths,
        processor_sha256=processor_sha256,
        bundle_sha256=bundle_sha256,
    )


def verify_siglip2_bundle(
    bundle_root: str | Path,
    *,
    lock_filename: str = BUNDLE_LOCK_FILENAME,
) -> VerifiedModelBundle:
    """Verify the approved SigLIP2 bundle using its fixed Kit identity.

    ``bundle_root`` is deliberately the only path accepted here.  Callers
    cannot point the loader at a cache, a model id, or a revision fallback;
    the lock and every byte must be present below this explicit local root.
    """

    return verify_local_model_bundle(
        bundle_root,
        expected_model_id=SIGLIP2_MODEL_ID,
        expected_model_revision=SIGLIP2_MODEL_REVISION,
        expected_processor_sha256=SIGLIP2_PROCESSOR_SHA256,
        expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
        expected_file_paths=SIGLIP2_BUNDLE_PATHS,
        expected_bundle_sha256=SIGLIP2_BUNDLE_SHA256,
        lock_filename=lock_filename,
    )


# Descriptive aliases retained for integrations that spell out the model
# family in the function name.
verify_siglip2_model_bundle = verify_siglip2_bundle
verify_local_siglip2_bundle = verify_siglip2_bundle
