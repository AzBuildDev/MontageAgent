"""Create an allowlisted public-source ZIP with no runtime or user artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import zipfile


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_ROOT = "Windows-Retrieval"
ALLOWED_DIRECTORIES = frozenset({
    ".github", "config", "contracts", "docs", "launcher", "scripts", "tests", "workbench",
})
ALLOWED_ROOT_FILES = frozenset({
    ".env.example", ".gitattributes", ".gitignore", "CLAUDE.md", "CONTRIBUTING.md",
    "BUILD_OUTPUT.txt", "CURRENT_WINDOWS_HANDOFF.md", "HANDOFF_REPORT.md", "LICENSE",
    "NATIVE_VIDEO_V7_CROSS_PLATFORM_PROTOCOL.md", "README.md", "SECURITY.md",
    "SHA256SUMS.txt", "SHARED_RETRIEVAL_AUTHORITY_MANIFEST.json", "SOURCE_MANIFEST.json",
    "SOURCE_MANIFEST_SEMANTIC_CLAIMS_V1.json", "THIRD_PARTY_NOTICES.md",
    "SOURCE_TREE.txt", "TEST_RESULTS.txt",
    "WINDOWS_CLAUDE_VIDEO_AGENT_RULES.md", "WINDOWS_CODEX_MASTER_DEPLOYMENT_PLAN.md",
    "WINDOWS_RTX5080_NATIVE_VIDEO_V7_DEPLOYMENT.md", "requirements-test.txt",
    "requirements-windows.txt",
    "start_native_video_workbench.ps1", "start_video_semantic_agent.ps1",
})
FORBIDDEN_PARTS = frozenset({
    ".git", ".pytest_cache", ".ruff_cache", ".venv", "__pycache__", "artifacts",
    "benchmarks", "diagnostics", "dist", "logs", "models", "node_modules", "results",
    "venv", "worktrees", "_handoff_build43",
})
FORBIDDEN_SUFFIXES = frozenset({
    ".3gp", ".7z", ".aac", ".avi", ".bin", ".bmp", ".ckpt", ".db", ".env",
    ".exe", ".flac", ".gif", ".gguf", ".ico", ".jpeg", ".jpg", ".key", ".m4a",
    ".m4v", ".mkv", ".mov", ".mp3", ".mp4", ".npy", ".npz", ".onnx", ".pem",
    ".pfx", ".png", ".pt", ".pth", ".safetensors", ".sqlite", ".sqlite3", ".tar",
    ".tif", ".tiff", ".wav", ".webm", ".webp", ".weights", ".zip",
})
SECRET_NAME_PARTS = ("api_key", "api-key", "credential", "private_key", "private-key", "secret", "token")
MAX_FILE_BYTES = 16 * 1024 * 1024
INVENTORY_NAMES = frozenset({"SHA256SUMS.txt", "SOURCE_MANIFEST.json"})


class PublicExportError(RuntimeError):
    pass


def _is_link(path: Path) -> bool:
    metadata = path.lstat()
    reparse = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return path.is_symlink() or bool(int(getattr(metadata, "st_file_attributes", 0)) & reparse)


def _file_allowed(relative: str) -> bool:
    value = PurePosixPath(relative)
    folded_parts = tuple(part.casefold() for part in value.parts)
    name = value.name.casefold()
    if any(part in FORBIDDEN_PARTS for part in folded_parts):
        return False
    if value.suffix.casefold() in FORBIDDEN_SUFFIXES or name.endswith(("-journal", "-shm", "-wal")):
        return False
    if name.startswith(".env") and relative != ".env.example":
        return False
    if name.endswith((".pyc", ".pyo")):
        return False
    if any(part in name for part in SECRET_NAME_PARTS):
        return False
    return (len(value.parts) == 1 and relative in ALLOWED_ROOT_FILES) or value.parts[0] in ALLOWED_DIRECTORIES


def iter_export_files(root: Path):
    root = root.resolve(strict=True)
    seen: set[str] = set()
    for directory, names, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(directory)
        relative_dir = base.relative_to(root)
        if _is_link(base):
            raise PublicExportError(f"linked directory is forbidden: {relative_dir.as_posix()}")
        names[:] = sorted(name for name in names if name.casefold() not in FORBIDDEN_PARTS)
        for name in sorted(filenames):
            path = base / name
            relative = path.relative_to(root).as_posix()
            if not _file_allowed(relative):
                continue
            if _is_link(path):
                raise PublicExportError(f"linked file is forbidden: {relative}")
            metadata = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise PublicExportError(f"non-regular or hardlinked file is forbidden: {relative}")
            if metadata.st_size > MAX_FILE_BYTES:
                raise PublicExportError(f"oversized file is forbidden: {relative}")
            folded = relative.casefold()
            if folded in seen:
                raise PublicExportError(f"case-colliding path: {relative}")
            seen.add(folded)
            yield relative, path, int(metadata.st_size)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def build_inventory_payloads(
    files: list[tuple[str, Path, int]],
) -> dict[str, bytes]:
    """Build both inventories from the exact non-recursive export payload."""

    entries = [
        {"path": relative, "bytes": size, "sha256": sha256_file(path)}
        for relative, path, size in files
        if relative not in INVENTORY_NAMES
    ]
    manifest = {
        "format": "windows-retrieval-v2-public-source-manifest-1",
        "excluded_from_manifest": sorted(INVENTORY_NAMES),
        "files": entries,
    }
    manifest_payload = (
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    checksum_lines = [
        "# SHA-256 checksums; excludes SOURCE_MANIFEST.json and SHA256SUMS.txt to avoid recursive hashing."
    ]
    checksum_lines.extend(f"{entry['sha256']}  {entry['path']}" for entry in entries)
    checksum_payload = ("\n".join(checksum_lines) + "\n").encode("utf-8")
    return {
        "SOURCE_MANIFEST.json": manifest_payload,
        "SHA256SUMS.txt": checksum_payload,
    }


def export(root: Path, output: Path) -> dict[str, object]:
    files = list(iter_export_files(root))
    inventories = build_inventory_payloads(files)
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for relative, path, _ in files:
            if relative in inventories:
                archive.writestr(f"{ARCHIVE_ROOT}/{relative}", inventories[relative])
            else:
                archive.write(path, f"{ARCHIVE_ROOT}/{relative}")
    return {
        "archive": str(output),
        "bytes": output.stat().st_size,
        "sha256": sha256_file(output),
        "file_count": len(files),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(export(args.root, args.output), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
