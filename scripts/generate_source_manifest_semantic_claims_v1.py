"""Generate or verify the deterministic semantic-claims source inventory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Any, Iterator


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_NAME = "SOURCE_MANIFEST_SEMANTIC_CLAIMS_V1.json"
MANIFEST_FORMAT = "native-video-semantic-claims-source-manifest-1"
MAX_FILE_BYTES = 16 * 1024 * 1024

EXCLUDED_DIRECTORIES = frozenset({
    ".git", ".pytest_cache", ".ruff_cache", ".venv", "__pycache__",
    "_handoff_build43", "artifacts", "benchmarks", "diagnostics", "dist",
    "logs", "models", "node_modules", "results", "venv", "worktrees",
})
EXCLUDED_SUFFIXES = frozenset({
    ".3gp", ".7z", ".aac", ".avi", ".bin", ".bmp", ".ckpt", ".db",
    ".env", ".exe", ".flac", ".gif", ".gguf", ".jpeg", ".jpg", ".key",
    ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4", ".npy", ".npz",
    ".onnx", ".pem", ".pfx", ".png", ".pt", ".pth", ".safetensors",
    ".sqlite", ".sqlite3", ".tar", ".tif", ".tiff", ".wav", ".webm",
    ".webp", ".weights", ".zip",
})
SECRET_NAMES = frozenset({
    ".env", "credentials", "credentials.json", "id_dsa", "id_ed25519",
    "id_rsa", "secrets.json",
})
SECRET_PARTS = ("api-key", "api_key", "credential", "private-key", "private_key", "secret", "token")


class SourceManifestError(RuntimeError):
    pass


def _is_reparse(path: Path) -> bool:
    metadata = path.lstat()
    flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return path.is_symlink() or bool(int(getattr(metadata, "st_file_attributes", 0)) & flag)


def _excluded_file(relative: str) -> bool:
    name = PurePosixPath(relative).name.casefold()
    suffix = PurePosixPath(relative).suffix.casefold()
    return (
        relative == MANIFEST_NAME
        # These two derived inventories contain hashes of the source tree;
        # excluding them keeps the semantic manifest self-contained and
        # avoids a hash cycle between the inventories.
        or relative in {"SOURCE_MANIFEST.json", "SHA256SUMS.txt"}
        or suffix == ".log"
        or suffix in EXCLUDED_SUFFIXES
        or name.endswith(("-journal", "-shm", "-wal"))
        or name in SECRET_NAMES
        or name.startswith(".env.")
        or any(part in name for part in SECRET_PARTS)
    )


def _walk(root: Path) -> Iterator[tuple[str, Path, int]]:
    folded: set[str] = set()
    for directory, names, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(directory)
        if _is_reparse(base):
            raise SourceManifestError(f"reparse directory is forbidden: {base}")
        names[:] = sorted(
            name for name in names
            if name.casefold() not in EXCLUDED_DIRECTORIES
            and not name.casefold().startswith(("audit-", "audit_", "planning-", "planning_"))
        )
        for name in sorted(filenames):
            path = base / name
            relative = path.relative_to(root).as_posix()
            if _is_reparse(path):
                raise SourceManifestError(f"reparse file is forbidden: {relative}")
            if _excluded_file(relative):
                continue
            metadata = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise SourceManifestError(f"non-regular or hardlinked file is forbidden: {relative}")
            if metadata.st_size > MAX_FILE_BYTES:
                raise SourceManifestError(f"oversized unclassified file is forbidden: {relative}")
            key = relative.casefold()
            if key in folded:
                raise SourceManifestError(f"case-colliding path: {relative}")
            folded.add(key)
            yield relative, path, int(metadata.st_size)


def _sha256(path: Path, expected_size: int) -> str:
    before = path.stat(follow_symlinks=False)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    after = path.stat(follow_symlinks=False)
    if (before.st_dev, before.st_ino, before.st_size) != (after.st_dev, after.st_ino, after.st_size) or after.st_size != expected_size:
        raise SourceManifestError(f"source changed while hashing: {path}")
    return digest.hexdigest()


def build_manifest(root: Path) -> dict[str, Any]:
    root = root.resolve(strict=True)
    files = [
        {"path": relative, "bytes": size, "sha256": _sha256(path, size)}
        for relative, path, size in _walk(root)
    ]
    return {"format": MANIFEST_FORMAT, "files": sorted(files, key=lambda item: item["path"])}


def render_manifest(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_manifest(root: Path) -> Path:
    output = root.resolve() / MANIFEST_NAME
    if os.path.lexists(output):
        raise SourceManifestError(f"manifest exists; use --verify: {output}")
    payload = render_manifest(build_manifest(root))
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        output.unlink(missing_ok=True)
        raise
    if output.read_bytes() != payload:
        raise SourceManifestError("published manifest bytes changed")
    return output


def verify_manifest(root: Path) -> Path:
    output = root.resolve() / MANIFEST_NAME
    if output.read_bytes() != render_manifest(build_manifest(root)):
        raise SourceManifestError("manifest does not match the current source tree")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    print(verify_manifest(args.root) if args.verify else write_manifest(args.root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
